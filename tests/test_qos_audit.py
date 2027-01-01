"""Tests for qos_audit.py - static QoS declaration audit."""

import ast
import contextlib
import io
import itertools
import enum
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import types
from pathlib import Path

import pytest
import yaml

from tests.timing import cpu_clock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "qos_audit.py"

sys.path.insert(0, str(ROOT / "scripts"))
import qos_audit  # noqa: E402
from qos_audit import (  # noqa: E402
    AuditProfile, COMPATIBLE, INCOMPATIBLE, INDETERMINATE, evaluate,
    project_to_checker, scan, tokenize_cpp,
)

PY_HEADER = """\
from rclpy.node import Node
from rclpy.qos import (QoSProfile, ReliabilityPolicy, DurabilityPolicy,
                       LivelinessPolicy, HistoryPolicy, qos_profile_sensor_data,
                       qos_profile_system_default)
from sensor_msgs.msg import Image, LaserScan
from std_msgs.msg import String
"""


def write(tmp_path: Path, name: str, body: str, header: str = "") -> Path:
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(header + textwrap.dedent(body))
    return path


def audit(path: Path, *args: str) -> tuple:
    """Run the CLI in-process so coverage includes the audit logic."""
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = qos_audit.main([str(path), "--json", *args])
    return code, json.loads(buffer.getvalue())


def pairs(data: dict, relation: str = "confirmed") -> list:
    return [p for p in data["pairs"] if p["relation"] == relation]


def py_node(pub_qos: str, sub_qos: str, topic: str = "/image", pub_type: str = "Image",
            sub_type: str = "Image") -> str:
    return f"""
class CameraNode(Node):
    def __init__(self):
        super().__init__('camera')
        pub_qos = {pub_qos}
        sub_qos = {sub_qos}
        self.pub = self.create_publisher({pub_type}, '{topic}', pub_qos)
        self.sub = self.create_subscription({sub_type}, '{topic}', self.cb, sub_qos)
"""


EXPLICIT = ("QoSProfile(depth=5, reliability=ReliabilityPolicy.{rel}, "
            "durability=DurabilityPolicy.{dur}, liveliness=LivelinessPolicy.AUTOMATIC)")


def explicit(rel: str = "RELIABLE", dur: str = "VOLATILE") -> str:
    return EXPLICIT.format(rel=rel, dur=dur)


# ---------------------------------------------------------------------------
# Evaluator semantics (Humble rmw_dds_common)
# ---------------------------------------------------------------------------

def concrete(**kwargs) -> AuditProfile:
    base = dict(history="keep_last", depth=10, reliability="reliable",
                durability="volatile", liveliness="automatic")
    base.update(kwargs)
    return AuditProfile(**base)


class TestEvaluator:
    def test_fully_concrete_compatible_uses_checker(self):
        result = evaluate(concrete(), concrete())
        assert result.status == COMPATIBLE

    def test_fully_concrete_incompatible(self):
        result = evaluate(concrete(reliability="best_effort"), concrete())
        assert result.status == INCOMPATIBLE
        assert "RELIABILITY" in result.issues[0]

    def test_checker_warnings_are_carried(self):
        result = evaluate(concrete(depth=10), concrete(depth=1))
        assert result.status == COMPATIBLE
        assert any("depth" in w.lower() for w in result.warnings)

    @pytest.mark.parametrize("pub,sub,expected", [
        ("unknown", "reliable", INDETERMINATE),
        ("best_effort", "unknown", INDETERMINATE),
        ("unknown", "best_effort", COMPATIBLE),
        ("reliable", "system_default", COMPATIBLE),
        ("system_default", "system_default", INDETERMINATE),
    ])
    def test_reliability_direction(self, pub, sub, expected):
        assert evaluate(concrete(reliability=pub), concrete(reliability=sub)).status == expected

    @pytest.mark.parametrize("pub,sub,expected", [
        ("system_default", "transient_local", INDETERMINATE),
        ("volatile", "unknown", INDETERMINATE),
        ("unknown", "volatile", COMPATIBLE),
        ("transient_local", "system_default", COMPATIBLE),
    ])
    def test_durability_direction(self, pub, sub, expected):
        assert evaluate(concrete(durability=pub), concrete(durability=sub)).status == expected

    @pytest.mark.parametrize("pub,sub,expected", [
        ("system_default", "manual_by_topic", INDETERMINATE),
        ("automatic", "system_default", INDETERMINATE),
        ("system_default", "automatic", COMPATIBLE),
        ("manual_by_topic", "unknown", COMPATIBLE),
        ("automatic", "manual_by_topic", INCOMPATIBLE),
    ])
    def test_liveliness_direction(self, pub, sub, expected):
        assert evaluate(concrete(liveliness=pub), concrete(liveliness=sub)).status == expected

    def test_unspecified_deadline_offered_against_requested_is_incompatible(self):
        result = evaluate(concrete(), concrete(deadline_ms=100))
        assert result.status == INCOMPATIBLE

    def test_both_unspecified_deadline_is_not_a_reason(self):
        result = evaluate(concrete(), concrete())
        assert result.status == COMPATIBLE and not result.reasons

    def test_offered_deadline_longer_than_requested(self):
        assert evaluate(concrete(deadline_ms=200), concrete(deadline_ms=100)).status == INCOMPATIBLE
        assert evaluate(concrete(deadline_ms=50), concrete(deadline_ms=100)).status == COMPATIBLE

    def test_lease_follows_deadline_rules(self):
        assert evaluate(concrete(), concrete(liveliness_lease_ms=100)).status == INCOMPATIBLE
        assert evaluate(concrete(liveliness_lease_ms=200),
                        concrete(liveliness_lease_ms=100)).status == INCOMPATIBLE

    def test_lifespan_does_not_affect_compatibility(self):
        assert evaluate(concrete(lifespan_ms=5), concrete()).status == COMPATIBLE
        partial = evaluate(concrete(liveliness="system_default", lifespan_ms=5),
                           concrete(liveliness="system_default"))
        assert all("lifespan" not in r for r in partial.reasons)

    def test_known_incompatibility_wins_over_undetermined(self):
        result = evaluate(concrete(reliability="best_effort", liveliness="system_default"),
                          concrete(liveliness="system_default"))
        assert result.status == INCOMPATIBLE


# rclpy's policy classes as rclpy/qos.py has them on Rolling, and the deprecated names that Humble, Jazzy
# and Kilted add: class -> (members, {deprecated name: member}).
RCLPY_POLICIES = {
    "ReliabilityPolicy": ("SYSTEM_DEFAULT RELIABLE BEST_EFFORT UNKNOWN BEST_AVAILABLE", {}),
    "DurabilityPolicy": ("SYSTEM_DEFAULT TRANSIENT_LOCAL VOLATILE UNKNOWN BEST_AVAILABLE", {}),
    "HistoryPolicy": ("SYSTEM_DEFAULT KEEP_LAST KEEP_ALL UNKNOWN", {}),
    # The name of UNKNOWN is a slip of rclpy: there is no RMW_QOS_POLICY_LIVELINESS_UNKNOWN.
    "LivelinessPolicy": ("SYSTEM_DEFAULT AUTOMATIC MANUAL_BY_TOPIC UNKNOWN BEST_AVAILABLE",
                         {"RMW_QOS_POLICY_DURABILITY_UNKNOWN": "UNKNOWN"}),
}


def policy_names(cls: str) -> dict:
    """{name that rclpy defines on a policy class: the member it is}."""
    members, extra = RCLPY_POLICIES[cls]
    old = f"RMW_QOS_POLICY_{cls[:-6].upper()}_"
    known = {member: member for member in members.split()}
    known.update({old + member: member for member in known
                  if member != "BEST_AVAILABLE" and not (extra and member == "UNKNOWN")}, **extra)
    return known


def policy_spellings(cls: str) -> list:
    """The names of a class and ways to misspell them: other letter cases, no underscore, another class."""
    known = policy_names(cls)
    old = f"RMW_QOS_POLICY_{cls[:-6].upper()}_"
    tried = set(known) | {name.lower() for name in known} | {name.title() for name in known}
    tried |= {name.replace("_", "") for name in known} | {name.title().replace("_", "") for name in known}
    tried |= {old + "BEST_AVAILABLE", old + "UNKNOWN", old + "BESTEFFORT", "FAST", "NOT_RELIABLE", "BEST_AVAILABLE"}
    for other in RCLPY_POLICIES:
        tried |= set(policy_names(other))
    return sorted(tried)


class TestPolicyMemberNames:
    """Python looks a member up in its exact spelling; any other name raises AttributeError."""

    @staticmethod
    def profile(tmp_path, cls: str, member: str, imports: str = "", owner: str = ""):
        field_name = cls[:-6].lower()
        path = write(tmp_path, "node.py", py_node(f"QoSProfile(depth=1, {field_name}={owner or cls}.{member})", "10"),
                     PY_HEADER + imports)
        endpoint = scan(path).endpoints[0]
        return endpoint, getattr(endpoint.qos, field_name, None)

    @pytest.mark.parametrize("cls", list(RCLPY_POLICIES))
    def test_only_the_names_of_rclpy_are_taken(self, tmp_path, cls):
        known = policy_names(cls)
        for spelling in policy_spellings(cls):
            endpoint, value = self.profile(tmp_path, cls, spelling)
            member = known.get(spelling)
            if member is None:
                assert endpoint.reasons == [f"QoS: unsupported {cls[:-6].lower()} value {spelling}"], spelling
            elif member == "BEST_AVAILABLE":
                assert value is None and qos_audit.DISTRO_SENSITIVE in endpoint.reasons[0]
            else:
                assert value == member.lower(), spelling

    @pytest.mark.parametrize("imports,owner", [
        ("from rclpy.qos import QoSReliabilityPolicy\n", "QoSReliabilityPolicy"),
        ("from rclpy.qos import ReliabilityPolicy as RP\n", "RP"),
        ("import rclpy.qos as q\n", "q.QoSReliabilityPolicy"), ("import rclpy.qos\n", "rclpy.qos.ReliabilityPolicy")])
    def test_the_class_may_have_another_name(self, tmp_path, imports, owner):
        for member, value in (("RELIABLE", "reliable"), ("BEST_EFFORT", "best_effort"), ("reliable", None),
                              ("BESTEFFORT", None), ("Best_Effort", None)):
            assert self.profile(tmp_path, "ReliabilityPolicy", member, imports, owner)[1] == value

    @pytest.mark.parametrize("member,compatibility,codes", [
        ("RELIABLE", COMPATIBLE, (0, 0)), ("BEST_EFFORT", INCOMPATIBLE, (1, 1)),
        ("RMW_QOS_POLICY_RELIABILITY_RELIABLE", COMPATIBLE, (0, 0)),
        ("reliable", None, (0, 1)), ("Reliable", None, (0, 1)), ("best_effort", None, (0, 1)),
        ("BESTEFFORT", None, (0, 1)), ("NOT_RELIABLE", None, (0, 1))])
    @pytest.mark.parametrize("assigned", [False, True])
    def test_a_misspelt_policy_gives_no_verdict(self, tmp_path, member, compatibility, codes, assigned):
        given = "RELIABLE" if assigned else member
        change = f"\n        pub_qos.reliability = ReliabilityPolicy.{member}" if assigned else ""
        body = py_node(explicit(given), explicit()).replace("\n        sub_qos", f"{change}\n        sub_qos")
        path = write(tmp_path, "node.py", body, PY_HEADER)
        for strict, expected in zip(((), ("--strict",)), codes):
            code, data = audit(path, *strict)
            pair, = pairs(data)
            assert (code, pair["compatibility"]) == (expected, compatibility)


# create_publisher() and create_subscription() of rclpy.node.Node, by the first rclpy that has the option.
RCLPY_OPTIONS = {
    "publisher": {"callback_group": "Humble", "event_callbacks": "Humble", "qos_overriding_options": "Humble",
                  "publisher_class": "Humble"},
    "subscription": {"callback_group": "Humble", "event_callbacks": "Humble", "qos_overriding_options": "Humble",
                     "raw": "Humble", "content_filter_options": "Jazzy", "acceptable_buffer_backends": "Lyrical",
                     "subscription_class": "Rolling"},
}
GOOD, BAD = explicit("RELIABLE"), explicit("BEST_EFFORT")
CALLABLE = {
    "publisher": ["String, '/data', G", "String, '/data', qos_profile=G", "String, topic='/data', qos_profile=G",
                  "qos_profile=G, topic='/data', msg_type=String", "String, '/data', G, callback_group=None"],
    "subscription": ["String, '/data', cb, G", "String, '/data', cb, qos_profile=G",
                     "String, '/data', qos_profile=G, callback=cb", "String, '/data', cb, G, raw=True"],
}
# rclpy calls a publisher_class or subscription_class, which None does not allow.
CALLABLE = {kind: calls + [f"{calls[0]}, {name}={'Custom' if name.endswith('_class') else 'None'}"
                           for name in RCLPY_OPTIONS[kind]]
            for kind, calls in CALLABLE.items()}
NOT_CALLABLE = {
    "publisher": [
        ("String, '/data', B, qos_profile=G", "'qos_profile' is given twice"),
        ("String, '/data', G, qos_profile=B", "'qos_profile' is given twice"),
        ("String, '/data', 10, qos_profile=B", "'qos_profile' is given twice"),
        ("String, '/data', qos_profile=G, qos_profile=B", "'qos_profile' is given twice"),
        ("String, '/data', G, msg_type=String", "'msg_type' is given twice"),
        ("String, '/data', G, topic='/other'", "'topic' is given twice"),
        ("String, '/data', G, 1", "4 positional arguments instead of at most 3"),
        ("String, '/data', G, foo=1", "it has no argument 'foo'"),
        ("String, '/data', G, raw=True", "it has no argument 'raw'"),
        ("String, '/data', G, callback=cb", "it has no argument 'callback'"),
        ("String, '/data', G, 1, foo=1, qos_profile=G",
         "'qos_profile' is given twice, 4 positional arguments instead of at most 3, it has no argument 'foo'"),
    ],
    "subscription": [
        ("String, '/data', qos_profile=G", "'callback' is missing"),
        ("String, '/data', cb, G, foo=1", "it has no argument 'foo'"),
        ("String, '/data', cb, G, publisher_class=None", "it has no argument 'publisher_class'"),
        ("String, '/data', cb, G, 1", "5 positional arguments instead of at most 4"),
        ("String, '/data', cb, G, callback=cb", "'callback' is given twice"),
        ("String, '/data', cb, B, qos_profile=G", "'qos_profile' is given twice"),
    ],
}


def rclpy_accepts(kind: str, arguments: str) -> bool:
    """Whether a function with the signature of rclpy takes the arguments. The call is one of this file."""
    first = "msg_type, topic, qos_profile" if kind == "publisher" else "msg_type, topic, callback, qos_profile"
    names = {}
    exec(f"def create({first}, *, {', '.join(f'{name}=None' for name in RCLPY_OPTIONS[kind])}): pass", names)
    try:
        eval(f"create({arguments})", dict.fromkeys(("String", "cb", "G", "B", "Custom")) | names)
    except (TypeError, SyntaxError):  # SyntaxError: the same keyword twice
        return False
    return True


class TestArgumentsOfAnEndpointCall:
    """A call that rclpy cannot take makes no endpoint, so it has no certain QoS."""

    @staticmethod
    def pair_of(kind: str, arguments: str) -> str:
        calls = {"publisher": "String, '/data', G", "subscription": "String, '/data', cb, G"}
        calls[kind] = arguments
        return f"def run(node, cb):\n    G = {GOOD}\n    B = {BAD}\n" + "".join(
            f"    node.create_{name}({given})\n" for name, given in calls.items())

    @pytest.mark.parametrize("kind,arguments", [(kind, given) for kind, calls in CALLABLE.items() for given in calls])
    def test_a_call_that_fits_is_judged(self, tmp_path, kind, arguments):
        assert rclpy_accepts(kind, arguments)
        code, data = audit(write(tmp_path, "node.py", self.pair_of(kind, arguments), PY_HEADER), "--strict")
        pair, = pairs(data)
        assert (code, pair["compatibility"], data["unresolved"]) == (0, COMPATIBLE, [])

    @pytest.mark.parametrize("kind,arguments,said",
                             [(kind, *case) for kind, cases in NOT_CALLABLE.items() for case in cases])
    def test_a_call_that_does_not_fit_gives_no_verdict(self, tmp_path, capsys, kind, arguments, said):
        assert not rclpy_accepts(kind, arguments)
        path = write(tmp_path, "node.py", self.pair_of(kind, arguments), PY_HEADER)
        assert audit(path, "--strict")[0] == 1
        code, data = audit(path)
        assert code == 0
        endpoint, = data["unresolved"]
        reason = f"the arguments do not fit rclpy's create_{kind}(): {said}"
        assert (endpoint["kind"], endpoint["topic"], endpoint["qos"], endpoint["unresolved"]) == (
            kind, "/data", None, [reason])
        pair, = pairs(data)
        assert pair["compatibility"] is None and reason in pair["reasons"][0]
        assert data["summary"]["not_evaluated_pairs"] == 1
        assert data["summary"]["confirmed_compatible"] == data["summary"]["confirmed_incompatible"] == 0
        assert qos_audit.main([str(path)]) == 0 and reason in capsys.readouterr().out

    def test_unpacked_arguments_and_a_missing_profile_keep_their_reasons(self, tmp_path):
        for arguments, reason in (("*given", "call uses *args/**kwargs"), ("String, '/data', G, **given",
                                  "call uses *args/**kwargs"), ("String, '/data'", "QoS argument missing")):
            path = write(tmp_path, "node.py", self.pair_of("publisher", arguments), PY_HEADER)
            assert [e.reasons for e in scan(path).endpoints if e.kind == "publisher"] == [[reason]]

    @pytest.mark.parametrize("arguments", ["", "String", "topic='/data', qos_profile=G"])
    def test_a_missing_type_or_topic_is_named(self, tmp_path, arguments):
        path = write(tmp_path, "node.py", self.pair_of("publisher", arguments), PY_HEADER)
        endpoint = next(e for e in scan(path).endpoints if e.kind == "publisher")
        assert endpoint.qos is None and "is missing" in endpoint.reasons[0]

    def test_a_method_with_more_arguments_of_its_own(self, tmp_path):
        # The object is not known; the call may be right for its class.
        path = write(tmp_path, "node.py", self.pair_of("publisher", "String, '/data', G, 'left'"), PY_HEADER)
        assert audit(path)[0] == 0 and audit(path, "--strict")[0] == 1

    @pytest.mark.parametrize("given", ["reliability=ReliabilityPolicy.BEST_EFFORT, depth=5",
                                       "depth=5, reliability=ReliabilityPolicy.BEST_EFFORT"])
    def test_an_argument_twice_in_the_profile(self, tmp_path, given):
        # Python refuses the file: "keyword argument repeated".
        for extra, status in (("", INCOMPATIBLE), (", reliability=ReliabilityPolicy.RELIABLE", None)):
            profile = f"QoSProfile({given}, liveliness=LivelinessPolicy.AUTOMATIC{extra})"
            path = write(tmp_path, "node.py", self.pair_of("publisher", f"String, '/data', {profile}"), PY_HEADER)
            code, data = audit(path)
            pair, = pairs(data)
            assert (code, pair["compatibility"]) == (int(status is not None), status)


def test_the_note_on_the_last_sample_names_both_sides(tmp_path, capsys):
    # The audit shows the warnings of the checker without its suggestions, so the warning has to be right alone.
    profile = explicit("BEST_EFFORT", "TRANSIENT_LOCAL")
    path = write(tmp_path, "cam.py", py_node(profile, profile), PY_HEADER)
    code, data = cli_json(path)
    pair, = pairs(data)
    assert code == 0 and pair["compatibility"] == COMPATIBLE
    note, = [text for text in pair["warnings"] if "last sample" in text]
    said = "the publisher has to offer RELIABLE and the subscriber has to request it"
    assert qos_audit.main([str(path)]) == 0
    assert said in note and said in capsys.readouterr().out


class TestProjectionGuard:
    def test_concrete_projects(self):
        assert project_to_checker(concrete()) is not None

    @pytest.mark.parametrize("field_name", ["reliability", "durability", "liveliness", "history"])
    def test_undetermined_policy_is_not_projected(self, field_name):
        assert project_to_checker(concrete(**{field_name: "system_default"})) is None

    def test_unknown_depth_is_not_projected(self):
        assert project_to_checker(concrete(depth=None)) is None


# ---------------------------------------------------------------------------
# Python extraction
# ---------------------------------------------------------------------------

class TestPythonExtraction:
    def test_positive_control_literal_mismatch(self, tmp_path):
        write(tmp_path, "node.py", py_node(explicit("BEST_EFFORT"), explicit("RELIABLE")), PY_HEADER)
        code, data = audit(tmp_path)
        assert code == 1
        [pair] = pairs(data)
        assert pair["compatibility"] == INCOMPATIBLE
        assert pair["msg_type"] == "sensor_msgs/msg/Image"

    def test_explicit_compatible_pair(self, tmp_path):
        write(tmp_path, "node.py", py_node(explicit(), explicit()), PY_HEADER)
        code, data = audit(tmp_path, "--strict")
        assert code == 0
        assert pairs(data)[0]["compatibility"] == COMPATIBLE

    def test_default_durations_do_not_make_explicit_policies_indeterminate(self, tmp_path):
        write(tmp_path, "node.py", py_node(explicit("RELIABLE", "TRANSIENT_LOCAL"),
                                           explicit("RELIABLE", "TRANSIENT_LOCAL")), PY_HEADER)
        _, data = audit(tmp_path)
        assert pairs(data)[0]["compatibility"] == COMPATIBLE

    def test_durability_mismatch(self, tmp_path):
        write(tmp_path, "node.py", py_node(explicit(dur="VOLATILE"), explicit(dur="TRANSIENT_LOCAL")),
              PY_HEADER)
        code, data = audit(tmp_path)
        assert code == 1 and "DURABILITY" in pairs(data)[0]["issues"][0]

    def test_partial_profile_is_indeterminate_due_to_liveliness(self, tmp_path):
        qos = "QoSProfile(depth=5, reliability=ReliabilityPolicy.BEST_EFFORT)"
        write(tmp_path, "node.py", py_node(qos, qos), PY_HEADER)
        code, data = audit(tmp_path)
        pair = pairs(data)[0]
        assert code == 0 and pair["compatibility"] == INDETERMINATE
        assert any("liveliness" in r for r in pair["reasons"])
        assert not any("deadline" in r or "lifespan" in r for r in pair["reasons"])
        assert audit(tmp_path, "--strict")[0] == 1

    def test_sensor_data_pair_is_indeterminate_not_unresolved(self, tmp_path):
        write(tmp_path, "node.py", py_node("qos_profile_sensor_data", "qos_profile_sensor_data"), PY_HEADER)
        code, data = audit(tmp_path)
        pair = pairs(data)[0]
        assert pair["compatibility"] == INDETERMINATE
        assert data["unresolved"] == []
        assert any("liveliness" in r for r in pair["reasons"])
        assert code == 0 and audit(tmp_path, "--strict")[0] == 1

    def test_sensor_data_against_reliable_is_incompatible(self, tmp_path):
        write(tmp_path, "node.py", py_node("qos_profile_sensor_data", "10"), PY_HEADER)
        code, data = audit(tmp_path)
        assert code == 1 and pairs(data)[0]["compatibility"] == INCOMPATIBLE

    def test_system_default_preserved_and_indeterminate(self, tmp_path):
        write(tmp_path, "node.py", py_node("qos_profile_system_default", "qos_profile_system_default"),
              PY_HEADER)
        code, data = audit(tmp_path)
        assert code == 0 and pairs(data)[0]["compatibility"] == INDETERMINATE
        report = scan(tmp_path)
        profile = report.endpoints[0].qos
        assert profile.reliability == "system_default" and profile.durability == "system_default"
        assert profile.deadline_ms is None
        assert audit(tmp_path, "--strict")[0] == 1

    def test_preset_enum_value(self, tmp_path):
        header = PY_HEADER + "from rclpy.qos import QoSPresetProfiles\n"
        write(tmp_path, "node.py", py_node("QoSPresetProfiles.SENSOR_DATA.value", "10"), header)
        assert audit(tmp_path)[0] == 1

    def test_best_available_is_distro_sensitive(self, tmp_path):
        qos = "QoSProfile(depth=5, reliability=ReliabilityPolicy.BEST_AVAILABLE)"
        write(tmp_path, "node.py", py_node(qos, "10"), PY_HEADER)
        code, data = audit(tmp_path)
        assert code == 0
        [pair] = pairs(data)
        assert pair["compatibility"] is None
        assert "distro-sensitive QoS policy" in pair["reasons"][0]
        assert audit(tmp_path, "--strict")[0] == 1

    def test_best_available_profile_is_distro_sensitive(self, tmp_path):
        write(tmp_path, "node.py", py_node("qos_profile_best_available", "10"),
              PY_HEADER + "from rclpy.qos import qos_profile_best_available\n")
        _, data = audit(tmp_path)
        assert "distro-sensitive" in pairs(data)[0]["reasons"][0]

    @pytest.mark.parametrize("qos,field_name,value", [
        ("QoSProfile(depth=1, reliability=ReliabilityPolicy.SYSTEM_DEFAULT)", "reliability", "system_default"),
        ("QoSProfile(depth=1, durability=DurabilityPolicy.UNKNOWN)", "durability", "unknown"),
        ("QoSProfile(depth=1, reliability=QoSReliabilityPolicy.RMW_QOS_POLICY_RELIABILITY_BEST_EFFORT)",
         "reliability", "best_effort"),
        ("QoSProfile(history=HistoryPolicy.KEEP_ALL)", "history", "keep_all"),
        ("QoSProfile(depth=1, liveliness=RP.MANUAL_BY_TOPIC)", "liveliness", "manual_by_topic"),
    ])
    def test_policy_spellings(self, tmp_path, qos, field_name, value):
        header = PY_HEADER + ("from rclpy.qos import QoSReliabilityPolicy\n"
                              "from rclpy.qos import LivelinessPolicy as RP\n")
        write(tmp_path, "node.py", py_node(qos, "10"), header)
        profile = scan(tmp_path).endpoints[0].qos
        assert getattr(profile, field_name) == value

    @pytest.mark.parametrize("qos,reason", [
        ("QoSProfile(depth=1, reliability=DurabilityPolicy.VOLATILE)", "reliability uses"),
        ("QoSProfile(depth=1, reliability=ReliabilityPolicy.FAST)", "unsupported reliability"),
        ("QoSProfile(depth=1, reliability='reliable')", "not an enum member"),
        ("QoSProfile(reliability=ReliabilityPolicy.RELIABLE)", "without history or depth"),
        ("QoSProfile(10)", "positional"),
        ("QoSProfile(depth=n)", "not assigned in scope"),
        ("QoSProfile(depth=1.5)", "depth is not a literal"),
        ("make_qos()", "not statically resolvable"),
        ("rclpy.qos.custom_profile", "unrecognized QoS expression"),
    ])
    def test_unsupported_python_qos(self, tmp_path, qos, reason):
        write(tmp_path, "node.py", py_node(qos, "10"), PY_HEADER + "import rclpy.qos\n")
        endpoint = scan(tmp_path).endpoints[0]
        assert endpoint.qos is None and reason in endpoint.reasons[0]

    def test_fake_calls_in_comments_and_strings_are_ignored(self, tmp_path):
        write(tmp_path, "node.py", """
# self.create_publisher(Image, '/image', 10)
DOC = "self.create_subscription(Image, '/image', cb, 10)"
""", PY_HEADER)
        _, data = audit(tmp_path)
        assert data["summary"]["unresolved_endpoints"] == 0 and data["pairs"] == []
        assert data["unpaired"] == []

    def test_multiline_call(self, tmp_path):
        write(tmp_path, "node.py", """
class N(Node):
    def __init__(self):
        self.pub = self.create_publisher(
            Image,
            '/image',
            QoSProfile(
                depth=5,
                reliability=ReliabilityPolicy.BEST_EFFORT,
            ),
        )
        self.sub = self.create_subscription(
            msg_type=Image, topic='/image', callback=self.cb, qos_profile=10)
""", PY_HEADER)
        code, data = audit(tmp_path)
        assert code == 1 and pairs(data)[0]["compatibility"] == INCOMPATIBLE

    def test_absolute_and_relative_names_are_not_merged(self, tmp_path):
        write(tmp_path, "node.py", """
class N(Node):
    def __init__(self):
        self.create_publisher(LaserScan, '/scan', qos_profile_sensor_data)
        self.create_subscription(LaserScan, 'scan', self.cb, 10)
""", PY_HEADER)
        code, data = audit(tmp_path, "--strict")
        assert data["pairs"] == []
        assert sorted(e["topic"] for e in data["unpaired"]) == ["/scan", "scan"]
        assert code == 0

    def test_relative_and_private_same_literal_are_potential(self, tmp_path):
        write(tmp_path, "node.py", """
class N(Node):
    def __init__(self):
        self.create_publisher(LaserScan, 'scan', qos_profile_sensor_data)
        self.create_subscription(LaserScan, 'scan', self.cb, 10)
        self.create_publisher(String, '~/status', 10)
        self.create_subscription(String, '~/status', self.cb, 10)
""", PY_HEADER)
        code, data = audit(tmp_path)
        potential = pairs(data, "potential")
        assert {p["topic"] for p in potential} == {"scan", "~/status"}
        scan_pair = next(p for p in potential if p["topic"] == "scan")
        assert scan_pair["compatibility"] == INCOMPATIBLE
        assert code == 0
        assert audit(tmp_path, "--strict")[0] == 1

    def test_dynamic_topic_variable(self, tmp_path):
        write(tmp_path, "node.py", """
class N(Node):
    def __init__(self, name):
        self.create_publisher(String, name, 10)
        self.create_publisher(String, f'/{name}/out', 10)
        self.create_publisher(String, '/{node}/out', 10)
""", PY_HEADER)
        _, data = audit(tmp_path)
        assert len(data["unresolved"]) == 3
        assert all(e["topic_kind"] == "dynamic" for e in data["unresolved"])

    def test_local_single_assignment_resolves(self, tmp_path):
        write(tmp_path, "node.py", """
TOPIC = '/image'

class CameraNode(Node):
    def __init__(self):
        qos = QoSProfile(
            depth=5,
            reliability=ReliabilityPolicy.BEST_EFFORT,
        )
        self.pub = self.create_publisher(Image, TOPIC, qos)
        self.sub = self.create_subscription(Image, TOPIC, self.cb, 10)
""", PY_HEADER)
        code, data = audit(tmp_path)
        assert code == 1 and pairs(data)[0]["topic"] == "/image"

    @pytest.mark.parametrize("body", [
        # reassignment
        "qos = 10\n        qos = qos_profile_sensor_data\n        self.create_publisher(Image, '/i', qos)",
        # conditional assignment
        "if x:\n            qos = 10\n        self.create_publisher(Image, '/i', qos)",
        # loop
        "for qos in (1, 2):\n            self.create_publisher(Image, '/i', qos)",
        # assigned after use
        "self.create_publisher(Image, '/i', qos)\n        qos = 10",
        # parameter
        "self.create_publisher(Image, '/i', x)",
    ])
    def test_ambiguous_names_are_unresolved(self, tmp_path, body):
        write(tmp_path, "node.py", f"""
class N(Node):
    def __init__(self, x):
        {body}
""", PY_HEADER)
        _, data = audit(tmp_path)
        endpoint = data["unresolved"][0] if data["unresolved"] else None
        if endpoint is None:
            endpoint = data["unpaired"][0]
            assert endpoint["qos"] is None and endpoint["unresolved"]
        else:
            assert endpoint["unresolved"]

    def test_closure_is_unresolved(self, tmp_path):
        write(tmp_path, "node.py", """
def outer(node):
    qos = 10
    def inner():
        node.create_publisher(Image, '/i', qos)
    return inner
""", PY_HEADER)
        report = scan(tmp_path)
        assert report.endpoints[0].qos is None
        assert "closure" in report.endpoints[0].reasons[0]

    def test_import_alias_resolves_type(self, tmp_path):
        write(tmp_path, "node.py", """
import sensor_msgs.msg as smsg
from sensor_msgs import msg
from sensor_msgs.msg import Image as Img

class N(Node):
    def __init__(self):
        self.create_publisher(Img, '/a', 10)
        self.create_subscription(smsg.Image, '/a', self.cb, 10)
        self.create_subscription(msg.Image, '/a', self.cb, 10)
""", "from rclpy.node import Node\n")
        _, data = audit(tmp_path)
        assert {p["msg_type"] for p in data["pairs"]} == {"sensor_msgs/msg/Image"}
        assert len(data["pairs"]) == 2

    def test_unresolved_type(self, tmp_path):
        write(tmp_path, "node.py", """
class N(Node):
    def __init__(self, msg_cls):
        self.create_publisher(msg_cls, '/a', 10)
        self.create_publisher(UndefinedType, '/a', 10)
""", PY_HEADER)
        _, data = audit(tmp_path)
        assert len(data["unresolved"]) == 2
        assert all("message type" in e["unresolved"][0] for e in data["unresolved"])

    def test_type_conflict_without_common_type_fails(self, tmp_path):
        write(tmp_path, "node.py", py_node("10", "10", topic="/camera", sub_type="LaserScan"), PY_HEADER)
        code, data = audit(tmp_path)
        assert code == 1
        [conflict] = data["type_conflicts"]
        assert conflict["relation"] == "confirmed"
        assert "no matching type" in conflict["detail"]
        assert data["pairs"] == []

    def test_multi_type_topic_warns_only(self, tmp_path):
        write(tmp_path, "node.py", """
from debug_msgs.msg import DebugImage

class N(Node):
    def __init__(self):
        self.create_publisher(Image, '/image', qos_profile_sensor_data)
        self.create_publisher(DebugImage, '/image', 10)
        self.create_subscription(Image, '/image', self.cb, qos_profile_sensor_data)
""", PY_HEADER)
        code, data = audit(tmp_path)
        assert code == 0
        assert data["type_conflicts"] == []
        [multi] = data["multi_type_topics"]
        assert "RMW" in multi["detail"]
        [pair] = pairs(data)
        assert pair["msg_type"] == "sensor_msgs/msg/Image"
        assert [e["msg_type"] for e in data["unpaired"]] == ["debug_msgs/msg/DebugImage"]

    def test_qos_overriding_options_is_noted(self, tmp_path):
        write(tmp_path, "node.py", """
class N(Node):
    def __init__(self):
        self.create_publisher(String, '/a', 10, qos_overriding_options=opts)
""", PY_HEADER)
        report = scan(tmp_path)
        assert report.endpoints[0].override_reason.startswith("runtime QoS override enabled")

    def test_unparsed_duration_argument_is_unresolved(self, tmp_path):
        write(tmp_path, "node.py", py_node("QoSProfile(depth=1, deadline=Duration(seconds=1))", "10"),
              PY_HEADER)
        _, data = audit(tmp_path)
        assert "deadline" in pairs(data)[0]["reasons"][0]

    def test_syntax_error_is_skipped(self, tmp_path):
        write(tmp_path, "bad.py", "def broken(:\n    self.create_publisher(\n")
        code, data = audit(tmp_path)
        assert code == 0 and "parse error" in data["skipped_files"][0]["reason"]
        assert data["summary"]["incomplete_files"] == 1
        assert audit(tmp_path, "--strict")[0] == 1


# ---------------------------------------------------------------------------
# C++ extraction
# ---------------------------------------------------------------------------

class TestCppExtraction:
    def test_tokenizer_skips_comments_and_keeps_strings(self):
        tokens = tokenize_cpp('// create_publisher<a::msg::B>("x", 1)\n/* x */ auto s = "y"; R"(raw)";')
        texts = [t.text for t in tokens]
        assert "create_publisher" not in texts
        assert [(t.text, t.value) for t in tokens if t.kind == "string"] == [('"y"', "y"), ('R"(raw)"', "raw")]

    def test_chain_and_standard_profile(self, tmp_path):
        write(tmp_path, "node.cpp", """
#include <rclcpp/rclcpp.hpp>
// pub_ = create_publisher<sensor_msgs::msg::Image>("/image", rclcpp::QoS(1));
void f() {
  pub_ = this->create_publisher<sensor_msgs::msg::Image>(
      "/image", rclcpp::SensorDataQoS().keep_last(1));
  sub_ = node->create_subscription<sensor_msgs::msg::Image>(
      "/image", rclcpp::QoS(rclcpp::KeepLast(10)).reliable().durability_volatile(),
      [this](const sensor_msgs::msg::Image::SharedPtr msg) { (void)msg; });
}
""")
        code, data = audit(tmp_path)
        assert code == 1
        [pair] = pairs(data)
        assert pair["compatibility"] == INCOMPATIBLE
        assert data["summary"]["unresolved_endpoints"] == 0

    def test_explicit_policies_and_rmw_base(self, tmp_path):
        write(tmp_path, "node.cpp", """
void f() {
  auto a = create_publisher<std_msgs::msg::String>("/s",
      rclcpp::QoS(10, rmw_qos_profile_sensor_data).liveliness(RMW_QOS_POLICY_LIVELINESS_AUTOMATIC));
  auto b = create_subscription<std_msgs::msg::String>("/s",
      rclcpp::QoS(5).best_effort().liveliness(rclcpp::LivelinessPolicy::Automatic), cb);
  auto c = rclcpp::create_publisher<std_msgs::msg::String>(node, "/t", rclcpp::QoS(rclcpp::KeepAll()));
}
""")
        code, data = audit(tmp_path)
        pair = next(p for p in data["pairs"] if p["topic"] == "/s")
        assert pair["compatibility"] == COMPATIBLE
        assert any(e["topic"] == "/t" for e in data["unpaired"])
        assert code == 0

    def test_system_defaults_qos(self, tmp_path):
        write(tmp_path, "node.cpp", """
void f() {
  create_publisher<std_msgs::msg::String>("/s", rclcpp::SystemDefaultsQoS());
  create_subscription<std_msgs::msg::String>("/s", rclcpp::SystemDefaultsQoS(), cb);
}
""")
        code, data = audit(tmp_path)
        assert code == 0 and pairs(data)[0]["compatibility"] == INDETERMINATE
        assert audit(tmp_path, "--strict")[0] == 1

    @pytest.mark.parametrize("qos,reason", [
        ("qos", "data-flow"),
        ("rclcpp::BestAvailableQoS()", "distro-sensitive"),
        ("rclcpp::QoS(1).reliability(rclcpp::ReliabilityPolicy::BestAvailable)", "distro-sensitive"),
        ("rclcpp::QoS(1).reliability_best_available()", "distro-sensitive"),
        ("rclcpp::QoS(1).deadline(std::chrono::milliseconds(10))", "not parsed"),
        ("rclcpp::RosoutQoS()", "unrecognized"),
        ("rclcpp::QoS(depth)", "history initialization"),
    ])
    def test_unresolved_qos(self, tmp_path, qos, reason):
        write(tmp_path, "node.cpp", f"""
void f() {{
  create_publisher<std_msgs::msg::String>("/s", {qos});
}}
""")
        code, data = audit(tmp_path)
        assert reason in data["unpaired"][0]["unresolved"][0]
        assert data["summary"]["unresolved_endpoints"] == 1
        assert code == 0
        assert audit(tmp_path, "--strict")[0] == 1

    def test_dynamic_topic_and_alias_type(self, tmp_path):
        write(tmp_path, "node.hpp", """
using Msg = std_msgs::msg::String;
void f() {
  create_publisher<std_msgs::msg::String>(topic_name, 10);
  create_publisher<Msg>("/s", 10);
}
""")
        _, data = audit(tmp_path)
        reasons = [e["unresolved"][0] for e in data["unresolved"]]
        assert reasons == ["dynamic topic", "message type not statically resolvable"]

    def test_cross_language_pair(self, tmp_path):
        write(tmp_path, "pkg/src/talker.cpp", """
void f() { create_publisher<std_msgs::msg::String>("/chatter", rclcpp::QoS(10).best_effort()); }
""")
        write(tmp_path, "pkg/pkg/listener.py", """
class L(Node):
    def __init__(self):
        self.create_subscription(String, '/chatter', self.cb, 10)
""", PY_HEADER)
        code, data = audit(tmp_path)
        [pair] = pairs(data)
        assert pair["publisher"].endswith("talker.cpp:2")
        assert pair["subscription"].endswith("listener.py:10")
        assert pair["compatibility"] == INCOMPATIBLE and code == 1


# ---------------------------------------------------------------------------
# YAML candidates, scanning scope, CLI
# ---------------------------------------------------------------------------

class TestScopeAndCli:
    def test_yaml_override_is_candidate_only(self, tmp_path):
        write(tmp_path, "node.py", py_node("qos_profile_sensor_data", "10"), PY_HEADER)
        write(tmp_path, "config/qos.yaml", """
camera:
  ros__parameters:
    qos_overrides:
      /image:
        publisher:
          reliability: reliable
""")
        code, data = audit(tmp_path)
        [candidate] = data["yaml_override_candidates"]
        assert candidate["topic"] == "/image" and candidate["entity"] == "publisher"
        assert candidate["node"] == "camera.ros__parameters"
        assert pairs(data)[0]["compatibility"] == INCOMPATIBLE and code == 1

    @pytest.mark.parametrize("extra", [[], ["--json"], ["--strict"]])
    def test_an_empty_path_is_not_the_current_directory(self, tmp_path, monkeypatch, capsys, extra):
        write(tmp_path, "node.py", py_node("qos_profile_sensor_data", "10"), PY_HEADER)
        monkeypatch.chdir(tmp_path)
        assert qos_audit.main(["", *extra]) == 2
        assert capsys.readouterr() == ("", "Error: the path is empty\n")
        assert qos_audit.main([".", *extra]) == 1

    def test_yaml_candidate_alone_does_not_fail_strict(self, tmp_path):
        write(tmp_path, "qos.yaml", "n:\n  ros__parameters:\n    qos_overrides:\n      /a:\n"
                                    "        subscription:\n          depth: 3\n")
        code, data = audit(tmp_path, "--strict")
        assert code == 0 and len(data["yaml_override_candidates"]) == 1

    def test_broken_override_yaml_is_incomplete(self, tmp_path):
        write(tmp_path, "broken.yaml", "qos_overrides: [unclosed\n")
        write(tmp_path, "unrelated.yaml", "other: [unclosed\n")
        code, data = audit(tmp_path)
        [skipped] = data["skipped_files"]
        assert skipped["file"] == "broken.yaml" and "YAML parse error" in skipped["reason"]
        assert code == 0 and audit(tmp_path, "--strict")[0] == 1

    def test_missing_pyyaml_is_incomplete(self, tmp_path, monkeypatch):
        write(tmp_path, "qos.yaml", "n:\n  qos_overrides:\n    /a:\n      publisher:\n        depth: 1\n")
        monkeypatch.setattr(qos_audit, "HAS_YAML", False)
        code, data = audit(tmp_path)
        assert data["summary"]["incomplete_files"] == 1
        assert "PyYAML" in data["skipped_files"][0]["reason"]
        assert code == 0 and audit(tmp_path, "--strict")[0] == 1

    def test_excluded_dirs_and_size_limit(self, tmp_path, monkeypatch):
        body = py_node(explicit("BEST_EFFORT"), explicit())
        write(tmp_path, "build/node.py", body, PY_HEADER)
        write(tmp_path, "install/node.py", body, PY_HEADER)
        write(tmp_path, "big.py", body, PY_HEADER)
        monkeypatch.setattr(qos_audit, "MAX_FILE_BYTES", 10)
        report = scan(tmp_path)
        assert report.endpoints == []
        assert report.skipped[0]["file"] == "big.py"

    def test_single_file_input(self, tmp_path):
        path = write(tmp_path, "node.py", py_node(explicit("BEST_EFFORT"), explicit()), PY_HEADER)
        code, data = audit(path)
        assert code == 1 and pairs(data)[0]["publisher"].startswith("node.py:")

    @pytest.mark.parametrize("name", ["nope", "a" * 300], ids=["missing", "longer-than-a-file-name"])
    def test_missing_path_exit_2(self, tmp_path, name):
        proc = subprocess.run([sys.executable, str(SCRIPT), str(tmp_path / name)],
                              capture_output=True, text=True)
        assert proc.returncode == 2 and "not found" in proc.stderr

    def test_usage_error_exit_2(self):
        proc = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True)
        assert proc.returncode == 2

    def test_subprocess_json_matches_in_process(self, tmp_path):
        write(tmp_path, "node.py", py_node(explicit("BEST_EFFORT"), explicit()), PY_HEADER)
        proc = subprocess.run([sys.executable, str(SCRIPT), str(tmp_path), "--json"],
                              capture_output=True, text=True)
        assert proc.returncode == 1
        assert json.loads(proc.stdout)["summary"] == audit(tmp_path)[1]["summary"]

    def test_version(self):
        proc = subprocess.run([sys.executable, str(SCRIPT), "--version"], capture_output=True, text=True)
        assert proc.stdout.strip().endswith(qos_audit.__version__)

    def test_text_output_sections(self, tmp_path, capsys):
        write(tmp_path, "node.py", py_node("qos_profile_sensor_data", "10"), PY_HEADER)
        write(tmp_path, "other.py", """
class N(Node):
    def __init__(self, t):
        self.create_publisher(String, t, 10, qos_overriding_options=o)
        self.create_publisher(String, 'rel', 10)
        self.create_subscription(String, 'rel', self.cb, 10)
        self.create_publisher(Image, '/x', 10)
        self.create_subscription(LaserScan, '/x', self.cb, 10)
        self.create_publisher(Image, '/y', 10)
""", PY_HEADER)
        write(tmp_path, "c.yaml", "n:\n  qos_overrides:\n    /a:\n      publisher:\n        depth: 1\n")
        big = write(tmp_path, "big.py", "x = 1\n")
        os.truncate(big, qos_audit.MAX_FILE_BYTES + 1)
        code = qos_audit.main([str(tmp_path)])
        out = capsys.readouterr().out
        for heading in ("Confirmed pairs", "Potential pairs", "Type conflicts", "Unpaired endpoints",
                        "Unresolved endpoints", "Notes", "YAML QoS override candidates",
                        "Skipped files", "Boundary:"):
            assert heading in out
        assert code == 1

    def test_main_json_strict(self, tmp_path, capsys):
        write(tmp_path, "node.py", py_node("10", "10"), PY_HEADER)
        code = qos_audit.main([str(tmp_path), "--json", "--strict"])
        data = json.loads(capsys.readouterr().out)
        assert data["strict"] is True and data["exit_code"] == code == 1


class TestReviewRegressions:
    """Contracts: incomplete scans and unresolved endpoints fail only --strict;
    only a definite type conflict fails the default run."""

    def test_skipped_file_is_default_zero_strict_one(self, tmp_path, monkeypatch):
        write(tmp_path, "node.py", py_node(explicit(), explicit()), PY_HEADER)
        write(tmp_path, "big.py", "x = 1\n" * 10)
        monkeypatch.setattr(qos_audit, "MAX_FILE_BYTES", 40)
        code, data = audit(tmp_path)
        assert data["summary"]["incomplete_files"] >= 1
        assert code == 0 and audit(tmp_path, "--strict")[0] == 1

    def test_non_utf8_source_is_incomplete(self, tmp_path):
        (tmp_path / "latin.py").write_bytes(b"# caf\xe9\nself.create_publisher(Image, '/a', 10)\n")
        code, data = audit(tmp_path)
        assert data["skipped_files"][0]["reason"] == "not valid UTF-8"
        assert code == 0 and audit(tmp_path, "--strict")[0] == 1

    def test_unreadable_single_file_root_is_exit_2(self, tmp_path, monkeypatch, capsys):
        path = write(tmp_path, "node.py", py_node("10", "10"), PY_HEADER)
        monkeypatch.setattr(qos_audit.os, "access", lambda *_: False)
        assert qos_audit.main([str(path)]) == 2
        assert "not readable" in capsys.readouterr().err

    def test_unpaired_endpoint_with_unresolved_qos_fails_strict(self, tmp_path):
        write(tmp_path, "node.cpp", """
void f() { create_publisher<std_msgs::msg::String>("/s", qos); }
""")
        code, data = audit(tmp_path)
        [endpoint] = data["unpaired"]
        assert data["unresolved"] == [endpoint]
        assert code == 0 and audit(tmp_path, "--strict")[0] == 1

    def test_paired_endpoint_with_unresolved_qos_stays_in_topology(self, tmp_path):
        write(tmp_path, "node.cpp", """
void f() {
  create_publisher<std_msgs::msg::String>("/s", qos);
  create_subscription<std_msgs::msg::String>("/s", 10, cb);
}
""")
        _, data = audit(tmp_path)
        [pair] = pairs(data)
        assert pair["compatibility"] is None
        assert data["summary"]["unresolved_endpoints"] == 1

    def test_complete_type_sets_conflict_is_definite(self, tmp_path):
        write(tmp_path, "node.py", py_node("10", "10", topic="/camera", sub_type="LaserScan"), PY_HEADER)
        code, data = audit(tmp_path)
        assert data["type_conflicts"][0]["status"] == "definite"
        assert code == 1

    def test_unresolved_type_blocks_definite_conflict(self, tmp_path):
        write(tmp_path, "node.py", """
class N(Node):
    def __init__(self, msg_cls):
        self.create_publisher(Image, '/camera', 10)
        self.create_subscription(LaserScan, '/camera', self.cb, 10)
        self.create_subscription(msg_cls, '/camera', self.cb, 10)
""", PY_HEADER)
        code, data = audit(tmp_path)
        [conflict] = data["type_conflicts"]
        assert conflict["status"] == "unresolved"
        assert "unresolved type" in conflict["detail"]
        assert data["summary"]["confirmed_type_conflicts"] == 0
        assert code == 0 and audit(tmp_path, "--strict")[0] == 1

    def test_dynamic_endpoint_downgrades_conflict_intended_false_negative(self, tmp_path):
        write(tmp_path, "node.py", """
class N(Node):
    def __init__(self, name):
        self.create_publisher(Image, '/camera', 10)
        self.create_subscription(LaserScan, '/camera', self.cb, 10)
        self.create_subscription(Image, name, self.cb, 10)
""", PY_HEADER)
        code, data = audit(tmp_path)
        assert data["type_conflicts"][0]["status"] == "unresolved"
        assert "dynamic-topic" in data["type_conflicts"][0]["detail"]
        assert code == 0

    def test_dynamic_endpoint_of_unrelated_type_keeps_conflict_definite(self, tmp_path):
        write(tmp_path, "node.py", """
class N(Node):
    def __init__(self, name):
        self.create_publisher(Image, '/camera', 10)
        self.create_subscription(LaserScan, '/camera', self.cb, 10)
        self.create_subscription(String, name, self.cb, 10)
""", PY_HEADER)
        code, data = audit(tmp_path)
        assert data["type_conflicts"][0]["status"] == "definite" and code == 1

    def test_parameter_events_is_keep_last_1000(self, tmp_path):
        write(tmp_path, "node.py", """
from rclpy.qos import qos_profile_parameter_events

class N(Node):
    def __init__(self):
        self.create_publisher(String, '/py', qos_profile_parameter_events)
""", PY_HEADER)
        write(tmp_path, "node.cpp", """
void f() { create_publisher<std_msgs::msg::String>("/cpp", rclcpp::ParameterEventsQoS()); }
""")
        report = scan(tmp_path)
        for endpoint in report.endpoints:
            assert (endpoint.qos.history, endpoint.qos.depth) == ("keep_last", 1000)

    def test_keep_last_without_depth_is_invalid(self, tmp_path):
        write(tmp_path, "node.py", py_node("QoSProfile(history=HistoryPolicy.KEEP_LAST)", "10"), PY_HEADER)
        endpoint = scan(tmp_path).endpoints[0]
        assert endpoint.qos is None
        assert "KEEP_LAST without depth" in endpoint.reasons[0]

    def test_keep_all_without_depth_keeps_default_and_projects(self, tmp_path):
        qos = ("QoSProfile(history=HistoryPolicy.KEEP_ALL, reliability=ReliabilityPolicy.RELIABLE, "
               "durability=DurabilityPolicy.VOLATILE, liveliness=LivelinessPolicy.AUTOMATIC)")
        write(tmp_path, "node.py", py_node(qos, qos), PY_HEADER)
        _, data = audit(tmp_path)
        assert scan(tmp_path).endpoints[0].qos.depth == 10
        assert pairs(data)[0]["compatibility"] == COMPATIBLE

    def test_keep_all_depth_sentinel_does_not_change_result(self):
        unknown_depth = concrete(history="keep_all", depth=None)
        assert project_to_checker(unknown_depth).depth == 0
        for depth in (None, 0, 1, 1000):
            pub = concrete(history="keep_all", depth=depth)
            assert evaluate(pub, concrete()).status == COMPATIBLE
            assert evaluate(pub, concrete(durability="transient_local")).status == INCOMPATIBLE


OVERRIDE_HEADER = PY_HEADER + "from rclpy.qos_overriding_options import QoSOverridingOptions\n"


class TestSecondReviewRegressions:
    """Overrides, hidden subtrees, rclcpp overloads, and import scope never
    produce a confirmed result from something the audit cannot see."""

    def _override_node(self, value: str) -> str:
        return f"""
class N(Node):
    def __init__(self):
        self.create_publisher(Image, '/image', qos_profile_sensor_data, qos_overriding_options={value})
        self.create_subscription(Image, '/image', self.cb, 10)
"""

    def test_python_override_makes_pair_indeterminate_with_baseline(self, tmp_path):
        write(tmp_path, "node.py", self._override_node("QoSOverridingOptions.with_default_policies()"),
              OVERRIDE_HEADER)
        code, data = audit(tmp_path)
        [pair] = pairs(data)
        assert pair["compatibility"] == INDETERMINATE
        assert pair["reasons"] == ["runtime QoS override enabled on publisher node.py:11"]
        baseline = pair["declared_baseline"]
        assert baseline["status"] == INCOMPATIBLE and "RELIABILITY" in baseline["issues"][0]
        assert set(baseline) == {"status", "issues", "warnings", "reasons"}
        assert code == 0 and audit(tmp_path, "--strict")[0] == 1

    def test_python_override_none_keeps_confirmed_result(self, tmp_path):
        write(tmp_path, "node.py", self._override_node("None"), OVERRIDE_HEADER)
        code, data = audit(tmp_path)
        assert pairs(data)[0]["compatibility"] == INCOMPATIBLE
        assert pairs(data)[0]["declared_baseline"] is None
        assert code == 1

    def test_indeterminate_baseline_keeps_its_reasons(self, tmp_path):
        write(tmp_path, "node.py", """
class N(Node):
    def __init__(self):
        self.create_publisher(Image, '/image', qos_profile_system_default, qos_overriding_options=o)
        self.create_subscription(Image, '/image', self.cb, 10)
""", PY_HEADER)
        _, data = audit(tmp_path)
        baseline = pairs(data)[0]["declared_baseline"]
        assert baseline["status"] == INDETERMINATE and baseline["reasons"]

    def test_unresolved_qos_outranks_override(self, tmp_path):
        write(tmp_path, "node.cpp", """
void f() {
  create_publisher<std_msgs::msg::String>("/a", qos_variable, options);
  create_subscription<std_msgs::msg::String>("/a", 10, cb);
}
""")
        _, data = audit(tmp_path)
        [pair] = pairs(data)
        assert pair["compatibility"] is None and pair["declared_baseline"] is None
        assert any("options not tracked" in r for r in pair["reasons"])

    @pytest.mark.parametrize("options,overridable", [
        ("options", True),
        ("make_options()", True),
        ("flag ? a : b", True),
        ("rclcpp::PublisherOptions()", False),
        ("rclcpp::PublisherOptionsWithAllocator<std::allocator<void>>()", False),
        ("PublisherOptions()", True),  # nothing in the file shows that it is rclcpp's
        ("{}", False),
    ])
    def test_cpp_options_argument(self, tmp_path, options, overridable):
        write(tmp_path, "node.cpp", f"""
void f() {{
  create_publisher<std_msgs::msg::String>("/a", rclcpp::QoS(1).best_effort(), {options});
  create_subscription<std_msgs::msg::String>("/a", rclcpp::QoS(1).reliable(), cb,
      rclcpp::SubscriptionOptionsWithAllocator<std::allocator<void>>());
}}
""")
        code, data = audit(tmp_path)
        [pair] = pairs(data)
        if overridable:
            assert pair["compatibility"] == INDETERMINATE
            assert pair["reasons"][0].endswith("options not tracked; may carry qos_overriding_options")
            assert pair["declared_baseline"]["status"] == INCOMPATIBLE and code == 0
        else:
            assert pair["compatibility"] == INCOMPATIBLE and code == 1

    def test_override_text_output(self, tmp_path, capsys):
        write(tmp_path, "node.py", self._override_node("o"), OVERRIDE_HEADER)
        qos_audit.main([str(tmp_path)])
        out = capsys.readouterr().out
        assert "[INDETERMINATE] /image" in out
        assert "reason: runtime QoS override enabled on publisher" in out
        assert "declared baseline: INCOMPATIBLE" in out
        assert "issue: INCOMPATIBLE RELIABILITY" in out

    def test_unreadable_subdirectory_is_incomplete(self, tmp_path, monkeypatch):
        write(tmp_path, "ok/node.py", py_node(explicit(), explicit()), PY_HEADER)
        write(tmp_path, "hidden/node.py", py_node(explicit("BEST_EFFORT"), explicit()), PY_HEADER)
        real_walk = os.walk

        def walk(top, onerror=None, **kwargs):
            for dirpath, dirnames, filenames in real_walk(top, onerror=onerror, **kwargs):
                if "hidden" in dirnames:
                    dirnames.remove("hidden")
                    onerror(PermissionError(13, "Permission denied", os.path.join(dirpath, "hidden")))
                yield dirpath, dirnames, filenames

        monkeypatch.setattr(qos_audit.os, "walk", walk)
        code, data = audit(tmp_path)
        assert data["skipped_files"] == [{"file": "hidden", "reason": "unreadable directory: Permission denied"}]
        assert code == 0 and audit(tmp_path, "--strict")[0] == 1

    def test_walk_error_without_filename(self, tmp_path, monkeypatch):
        write(tmp_path, "node.py", py_node("10", "10"), PY_HEADER)

        def walk(top, onerror=None, **kwargs):
            onerror(OSError("listing failed"))
            return iter(())

        monkeypatch.setattr(qos_audit.os, "walk", walk)
        _, data = audit(tmp_path)
        assert data["skipped_files"][0]["file"] == "<unknown directory>"

    def test_two_interface_free_function_overload(self, tmp_path):
        write(tmp_path, "sub.hpp", """
void f() {
  sub_ = rclcpp::create_subscription<sensor_msgs::msg::Image>(
      parameters_interface, topics_interface, "/image", rclcpp::SensorDataQoS(), cb);
  pub_ = rclcpp::create_publisher<sensor_msgs::msg::Image>(node, "/image", rclcpp::QoS(1).reliable());
}
""")
        _, data = audit(tmp_path)
        [pair] = pairs(data)
        assert pair["topic"] == "/image" and data["unresolved"] == []
        # Both sides leave liveliness at SYSTEM_DEFAULT, so the pair is indeterminate.
        assert pair["compatibility"] == INDETERMINATE

    def test_free_function_with_dynamic_topic_is_ambiguous(self, tmp_path):
        write(tmp_path, "sub.hpp", """
void f() { rclcpp::create_subscription<sensor_msgs::msg::Image>(a, b, topic, qos, cb); }
""")
        _, data = audit(tmp_path)
        [endpoint] = data["unresolved"]
        assert endpoint["msg_type"] == "sensor_msgs/msg/Image"
        assert endpoint["unresolved"] == ["dynamic topic",
                                          "rclcpp free-function overload ambiguous (topic not a literal)"]

    def _camera_conflict_with_ambiguous(self, tmp_path, ambiguous_type):
        write(tmp_path, "node.cpp", f"""
void f() {{
  create_publisher<sensor_msgs::msg::Image>("/camera", 10);
  create_subscription<sensor_msgs::msg::LaserScan>("/camera", 10, cb);
  rclcpp::create_subscription<{ambiguous_type}>(node, topic_name, rclcpp::QoS(10), cb);
}}
""")

    def test_ambiguous_cpp_dynamic_unrelated_type_keeps_conflict_definite(self, tmp_path):
        self._camera_conflict_with_ambiguous(tmp_path, "std_msgs::msg::String")
        code, data = audit(tmp_path)
        assert data["type_conflicts"][0]["status"] == "definite"
        assert code == 1

    def test_ambiguous_cpp_dynamic_matching_type_downgrades_conflict(self, tmp_path):
        self._camera_conflict_with_ambiguous(tmp_path, "sensor_msgs::msg::Image")
        code, data = audit(tmp_path)
        [conflict] = data["type_conflicts"]
        assert conflict["status"] == "unresolved" and "dynamic-topic subscription" in conflict["detail"]
        assert code == 0 and audit(tmp_path, "--strict")[0] == 1

    def test_parameter_shadowing_import_is_unresolved(self, tmp_path):
        write(tmp_path, "node.py", """
class N(Node):
    def __init__(self, Image):
        self.create_subscription(Image, '/image', self.cb, 10)
        self.create_publisher(LaserScan, '/image', 10)
""", PY_HEADER)
        code, data = audit(tmp_path)
        shadowed = next(e for e in data["unresolved"] if e["kind"] == "subscription")
        assert shadowed["msg_type"] is None
        assert data["summary"]["confirmed_type_conflicts"] == 0
        assert code == 0

    def test_import_in_other_function_is_unresolved(self, tmp_path):
        write(tmp_path, "node.py", """
def a(node):
    from sensor_msgs.msg import Image
    node.create_publisher(Image, '/a', 10)

def b(node):
    node.create_publisher(Image, '/b', 10)
""")
        report = scan(tmp_path)
        types = {e.topic: e.msg_type for e in report.endpoints}
        assert types == {"/a": "sensor_msgs/msg/Image", "/b": None}

    def test_module_import_in_nested_function_resolves(self, tmp_path):
        write(tmp_path, "node.py", """
from sensor_msgs.msg import Image

def outer(node):
    def inner():
        node.create_publisher(Image, '/a', 10)
    return inner
""")
        assert scan(tmp_path).endpoints[0].msg_type == "sensor_msgs/msg/Image"

    def test_enclosing_local_binding_is_not_bypassed(self, tmp_path):
        write(tmp_path, "node.py", """
from sensor_msgs.msg import Image

def outer(node, Image):
    def inner():
        node.create_publisher(Image, '/a', 10)
    return inner
""")
        assert scan(tmp_path).endpoints[0].msg_type is None

    def test_try_except_import_is_unresolved(self, tmp_path):
        write(tmp_path, "node.py", """
try:
    from fast_msgs.msg import Image
except ImportError:
    from sensor_msgs.msg import Image

def f(node):
    node.create_publisher(Image, '/a', 10)
""")
        assert scan(tmp_path).endpoints[0].msg_type is None

    def test_conditional_import_is_unresolved(self, tmp_path):
        write(tmp_path, "node.py", """
def f(node, use_sensor):
    if use_sensor:
        from sensor_msgs.msg import Image
    node.create_publisher(Image, '/image', 10)
""")
        assert scan(tmp_path).endpoints[0].msg_type is None

    def test_function_import_after_use_is_unresolved(self, tmp_path):
        write(tmp_path, "node.py", """
def f(node):
    node.create_publisher(Image, '/image', 10)
    from sensor_msgs.msg import Image
""")
        assert scan(tmp_path).endpoints[0].msg_type is None

    def test_module_call_before_import_is_unresolved(self, tmp_path):
        write(tmp_path, "node.py", """
node.create_publisher(Image, '/image', 10)
from sensor_msgs.msg import Image
""")
        assert scan(tmp_path).endpoints[0].msg_type is None

    def test_function_called_before_later_module_import_is_unresolved(self, tmp_path):
        write(tmp_path, "node.py", """
def f():
    node.create_publisher(Image, '/image', 10)

f()
from sensor_msgs.msg import Image
""")
        assert scan(tmp_path).endpoints[0].msg_type is None

    def test_module_import_before_function_resolves(self, tmp_path):
        write(tmp_path, "node.py", """
from sensor_msgs.msg import Image
import rclpy.qos as q

def f(node):
    node.create_publisher(Image, '/image', q.qos_profile_sensor_data)
""")
        endpoint = scan(tmp_path).endpoints[0]
        assert endpoint.msg_type == "sensor_msgs/msg/Image" and endpoint.qos.source == "sensor_data"

    def test_conditional_qos_profile_import_is_unresolved(self, tmp_path):
        write(tmp_path, "node.py", """
from sensor_msgs.msg import Image
if flag:
    from rclpy.qos import qos_profile_sensor_data

def f(node):
    node.create_publisher(Image, '/image', qos_profile_sensor_data)
""")
        assert scan(tmp_path).endpoints[0].qos is None


class TestRepositoryControls:
    def test_qos_roundtrip_dynamic_topic_is_not_inferred(self):
        code, data = audit(ROOT / "examples" / "qos_roundtrip.py")
        assert code == 0
        assert data["pairs"] == [] and data["type_conflicts"] == []
        assert len(data["unresolved"]) == 4
        assert all("dynamic topic" in e["unresolved"] for e in data["unresolved"])

    def test_generated_packages_do_not_crash(self, tmp_path):
        for pkg_type in ("cpp", "python"):
            subprocess.run([sys.executable, str(ROOT / "scripts" / "create_package.py"),
                            f"pkg_{pkg_type}", "--type", pkg_type, "--dest", str(tmp_path)],
                           check=True, capture_output=True, text=True)
        code, data = audit(tmp_path, "--strict")
        assert code == 0
        assert [e["topic"] for e in data["unpaired"]] == ["managed_probe"]
        assert data["unpaired"][0]["msg_type"] == "std_msgs/msg/String"


class TestEmptyScan:
    def test_zero_scanned_files_is_never_a_strict_pass(self, tmp_path, capsys):
        # A symlinked package tree scanned zero files and exited 0; nothing
        # had been audited.
        empty = tmp_path / "pkg"
        empty.mkdir()
        code, data = audit(empty)
        assert code == 0 and data["scanned_files"] == 0 and data["empty_scan"] is True
        assert "no files scanned" in capsys.readouterr().err
        code, data = audit(empty, "--strict")
        assert code == 1 and data["exit_code"] == 1

    def test_text_report_warns_about_an_empty_scan(self, tmp_path, capsys):
        empty = tmp_path / "pkg"
        empty.mkdir()
        assert qos_audit.main([str(empty)]) == 0
        out = capsys.readouterr()
        assert "WARNING: no files were scanned" in out.out
        assert "no files scanned" in out.err

    def test_a_real_scan_is_not_empty(self, tmp_path):
        write(tmp_path, "node.py", py_node(explicit(), explicit()))
        code, data = audit(tmp_path, "--strict")
        assert data["empty_scan"] is False and data["scanned_files"] == 1


# ---------------------------------------------------------------------------
# A profile object that changes after it is constructed
# ---------------------------------------------------------------------------

RELIABLE_Q = ("QoSProfile(depth=10, reliability=ReliabilityPolicy.RELIABLE, "
              "liveliness=LivelinessPolicy.AUTOMATIC)")
BEST_EFFORT_Q = RELIABLE_Q.replace("RELIABLE", "BEST_EFFORT")
MUTATION_SUB = f"""
class Listener(Node):
    def __init__(self):
        self.create_subscription(String, '/data', self.cb, {RELIABLE_Q})
"""


def mutation_case(tmp_path: Path, publisher: str) -> tuple:
    write(tmp_path, "node.py", textwrap.dedent(publisher) + MUTATION_SUB, PY_HEADER)
    code, data = audit(tmp_path, "--strict")
    return code, data, data["summary"]


def publisher_reasons(data: dict) -> list:
    return [reason for endpoint in data["unresolved"] if endpoint["kind"] == "publisher"
            for reason in endpoint["unresolved"]]


class TestProfileModifiedAfterConstruction:
    """The constructor arguments describe the object only until it changes."""

    def test_constructor_value_is_the_baseline(self, tmp_path):
        code, _, summary = mutation_case(tmp_path, f"""
            def publish(node):
                q = {BEST_EFFORT_Q}
                node.create_publisher(String, '/data', q)
            """)
        assert code == 1 and summary["confirmed_incompatible"] == 1

    def test_unchanged_profile_is_still_confirmed(self, tmp_path):
        code, data, summary = mutation_case(tmp_path, f"""
            def publish(node):
                q = {RELIABLE_Q}
                print(q.depth, q.reliability)
                node.create_publisher(String, '/data', q)
            """)
        assert code == 0 and summary["confirmed_compatible"] == 1 and not data["unresolved"]

    @pytest.mark.parametrize("label,publisher,reason", [
        ("alias", """
            def publish(node):
                q = {q}
                r = q
                r.reliability = ReliabilityPolicy.BEST_EFFORT
                node.create_publisher(String, '/data', q)
            """, "aliased or passed"),
        ("passed to a function", """
            def tune(profile):
                profile.reliability = ReliabilityPolicy.BEST_EFFORT

            def publish(node):
                q = {q}
                tune(q)
                node.create_publisher(String, '/data', q)
            """, "aliased or passed"),
        ("setattr", """
            def publish(node):
                q = {q}
                setattr(q, 'reliability', ReliabilityPolicy.BEST_EFFORT)
                node.create_publisher(String, '/data', q)
            """, "aliased or passed"),
        ("method call", """
            def publish(node):
                q = {q}
                q.update(reliability=ReliabilityPolicy.BEST_EFFORT)
                node.create_publisher(String, '/data', q)
            """, "aliased or passed"),
        ("stored on self", """
            class Talker(Node):
                def __init__(self):
                    q = {q}
                    self.qos = q
                    self.qos.reliability = ReliabilityPolicy.BEST_EFFORT
                    self.create_publisher(String, '/data', q)
            """, "aliased or passed"),
        ("module object changed by another function", """
            QOS = {q}

            def configure():
                QOS.reliability = ReliabilityPolicy.BEST_EFFORT

            def publish(node):
                node.create_publisher(String, '/data', QOS)
            """, "modified after construction"),
        ("changed inside a branch", """
            def publish(node, lossy):
                q = {q}
                if lossy:
                    q.reliability = ReliabilityPolicy.BEST_EFFORT
                node.create_publisher(String, '/data', q)
            """, "modified after construction"),
        ("changed inside a loop", """
            def publish(node):
                q = {q}
                for topic in ('/data', '/other'):
                    node.create_publisher(String, topic, q)
                    q.reliability = ReliabilityPolicy.BEST_EFFORT
            """, "modified after construction"),
        ("changed by a nested function", """
            def publish(node):
                q = {q}

                def degrade():
                    q.reliability = ReliabilityPolicy.BEST_EFFORT
                degrade()
                node.create_publisher(String, '/data', q)
            """, "modified after construction"),
        ("augmented assignment", """
            def publish(node):
                q = {q}
                q.depth += 1
                node.create_publisher(String, '/data', q)
            """, "modified after construction"),
        ("attribute deleted", """
            def publish(node):
                q = {q}
                del q.reliability
                node.create_publisher(String, '/data', q)
            """, "modified after construction"),
        ("history changed", """
            def publish(node):
                q = {q}
                q.history = HistoryPolicy.KEEP_ALL
                node.create_publisher(String, '/data', q)
            """, "modified after construction"),
        ("value is not a literal member", """
            def publish(node, wanted):
                q = {q}
                q.reliability = wanted
                node.create_publisher(String, '/data', q)
            """, "is a parameter"),
        ("lazy generator runs after the change", """
            def publish(node):
                q = {q}
                pending = (node.create_publisher(String, '/data', q) for _ in range(1))
                q.reliability = ReliabilityPolicy.BEST_EFFORT
                list(pending)
            """, "modified after construction"),
    ])
    def test_a_changed_or_escaped_profile_is_never_confirmed(self, tmp_path, label, publisher,
                                                             reason):
        code, data, summary = mutation_case(tmp_path, publisher.format(q=RELIABLE_Q))
        assert summary["confirmed_compatible"] == 0, label
        assert summary["confirmed_incompatible"] == 0, label
        assert code == 1 and summary["unresolved_endpoints"] >= 1, label
        assert any(reason in text for text in publisher_reasons(data)), publisher_reasons(data)

    @pytest.mark.parametrize("publisher,expected", [
        # The reported case: a straight-line change before the use is applied.
        ("""
            def publish(node):
                q = {q}
                q.reliability = ReliabilityPolicy.BEST_EFFORT
                node.create_publisher(String, '/data', q)
            """, "confirmed_incompatible"),
        # Statement order, not line number, decides.
        ("""
            def publish(node):
                q = {q}
                q.reliability = ReliabilityPolicy.BEST_EFFORT; node.create_publisher(String, '/data', q)
            """, "confirmed_incompatible"),
        ("""
            def publish(node):
                q = {q}
                node.create_publisher(String, '/data', q); q.reliability = ReliabilityPolicy.BEST_EFFORT
            """, "confirmed_compatible"),
        # A later change does not reach back to a use that already ran.
        ("""
            def publish(node):
                q = {q}
                node.create_publisher(String, '/data', q)
                q.reliability = ReliabilityPolicy.BEST_EFFORT
            """, "confirmed_compatible"),
        ("""
            def publish(node, topics):
                q = {q}
                for topic in topics:
                    node.create_publisher(String, '/data', q)
                q.reliability = ReliabilityPolicy.BEST_EFFORT
            """, "confirmed_compatible"),
        # The last change before the use wins.
        ("""
            def publish(node):
                q = {q}
                q.reliability = ReliabilityPolicy.BEST_EFFORT
                q.reliability = ReliabilityPolicy.RELIABLE
                q.depth = 3
                node.create_publisher(String, '/data', q)
            """, "confirmed_compatible"),
    ])
    def test_straight_line_changes_are_applied_in_statement_order(self, tmp_path, publisher,
                                                                  expected):
        code, data, summary = mutation_case(tmp_path, publisher.format(q=RELIABLE_Q))
        assert summary[expected] == 1, summary
        assert not data["unresolved"]
        assert code == (1 if expected == "confirmed_incompatible" else 0)

    def test_one_profile_used_before_and_after_a_change(self, tmp_path):
        write(tmp_path, "node.py", f"""
def publish(node):
    q = {RELIABLE_Q}
    node.create_publisher(String, '/before', q)
    q.reliability = ReliabilityPolicy.BEST_EFFORT
    node.create_publisher(String, '/after', q)

def listen(node):
    node.create_subscription(String, '/before', node.cb, {RELIABLE_Q})
    node.create_subscription(String, '/after', node.cb, {RELIABLE_Q})
""", PY_HEADER)
        code, data = audit(tmp_path, "--strict")
        verdict = {pair["topic"]: pair["compatibility"] for pair in pairs(data)}
        assert verdict == {"/before": COMPATIBLE, "/after": INCOMPATIBLE} and code == 1

    @pytest.mark.parametrize("publisher", [
        # The alias is changed, so the shared object is too.
        """
            def publish(node):
                q = qos_profile_sensor_data
                q.reliability = ReliabilityPolicy.RELIABLE
                node.create_publisher(String, '/data', q)
            """,
        # Another endpoint in the module reads the same shared object.
        """
            def tune():
                q = qos_profile_sensor_data
                q.reliability = ReliabilityPolicy.RELIABLE

            def publish(node):
                node.create_publisher(String, '/data', qos_profile_sensor_data)
            """,
        """
            def tune():
                qos_profile_sensor_data.reliability = ReliabilityPolicy.RELIABLE

            def publish(node):
                node.create_publisher(String, '/data', qos_profile_sensor_data)
            """,
        """
            from rclpy.qos import QoSPresetProfiles

            def tune():
                QoSPresetProfiles.SENSOR_DATA.value.reliability = ReliabilityPolicy.RELIABLE

            def publish(node):
                node.create_publisher(String, '/data', QoSPresetProfiles.SENSOR_DATA.value)
            """,
    ])
    def test_shared_standard_profile_changed_in_the_module_is_unresolved(self, tmp_path, publisher):
        code, data, summary = mutation_case(tmp_path, publisher)
        assert summary["confirmed_compatible"] == 0 and summary["confirmed_incompatible"] == 0
        assert code == 1 and publisher_reasons(data)

    def test_alias_of_a_shared_profile_that_is_never_changed_still_resolves(self, tmp_path):
        code, data, summary = mutation_case(tmp_path, """
            def publish(node):
                q = qos_profile_sensor_data
                node.create_publisher(String, '/data', q)
            """)
        # sensor data is best effort against a reliable subscription
        assert summary["confirmed_incompatible"] == 1 and not data["unresolved"]


# ---------------------------------------------------------------------------
# Shared standard profiles and profiles kept by the objects they were given to
# ---------------------------------------------------------------------------

SHARED_HEADER = PY_HEADER + """\
from rclpy.qos import QoSPresetProfiles
from rclpy.qos import qos_profile_services_default
from rclpy.qos import qos_profile_services_default as svc_qos
import rclpy.qos
import rclpy.qos as rq
"""
BEST = "ReliabilityPolicy.BEST_EFFORT"
# Every way the reviewed module reaches the same shared object ...
SHARED_SPELLINGS = {
    "name": "qos_profile_services_default",
    "import alias": "svc_qos",
    "module path": "rclpy.qos.qos_profile_services_default",
    "module alias": "rq.qos_profile_services_default",
    "preset value": "QoSPresetProfiles.SERVICES_DEFAULT.value",
}
# ... and every way it changes or hands it on.
SHARED_CHANGES = {
    "attribute assignment": "{p}.reliability = {best}",
    "setattr": "setattr({p}, 'reliability', {best})",
    "passed to a function": "tune({p})",
    "method call": "{p}.update(reliability={best})",
    "stored on an object": "node.qos = {p}\n    node.qos.reliability = {best}",
    "put in a container": "profiles = [{p}]\n    profiles[0].reliability = {best}",
    "variable alias": "alias = {p}\n    alias.reliability = {best}",
    "given to a client": "node.create_client(Empty, 'srv', qos_profile={p})",
    "given to a service": "node.create_service(Empty, 'srv', node.cb, qos_profile={p})",
    "given to a message filter": "Subscriber(node, String, '/data', qos_profile={p})",
}


def shared_case(tmp_path: Path, publisher: str) -> tuple:
    write(tmp_path, "node.py", textwrap.dedent(publisher) + MUTATION_SUB, SHARED_HEADER)
    code, data = audit(tmp_path, "--strict")
    return code, data, data["summary"]


class TestSharedProfiles:
    @pytest.mark.parametrize("change", sorted(SHARED_CHANGES))
    @pytest.mark.parametrize("spelling", sorted(SHARED_SPELLINGS))
    def test_changed_or_passed_on_under_any_spelling_is_never_confirmed(self, tmp_path, change,
                                                                        spelling):
        # The change uses one spelling; the endpoint always uses the plain name.
        statement = SHARED_CHANGES[change].format(p=SHARED_SPELLINGS[spelling], best=BEST)
        code, data, summary = shared_case(tmp_path, f"""
def tune(profile):
    profile.reliability = {BEST}

def publish(node):
    {statement}
    node.create_publisher(String, '/data', qos_profile_services_default)
""")
        assert summary["confirmed_compatible"] == 0 and summary["confirmed_incompatible"] == 0
        assert code == 1 and publisher_reasons(data), (change, spelling)

    @pytest.mark.parametrize("spelling", sorted(SHARED_SPELLINGS))
    def test_endpoint_spelling_does_not_matter_either(self, tmp_path, spelling):
        code, data, summary = shared_case(tmp_path, f"""
def publish(node):
    setattr(qos_profile_services_default, 'reliability', {BEST})
    node.create_publisher(String, '/data', {SHARED_SPELLINGS[spelling]})
""")
        assert summary["confirmed_compatible"] == 0 and code == 1 and publisher_reasons(data)

    @pytest.mark.parametrize("publisher", [
        # Only read.
        """
def publish(node):
    print(qos_profile_services_default.depth, svc_qos.reliability)
    node.create_publisher(String, '/data', qos_profile_services_default)
""",
        # A variable alias that nothing changes.
        """
def publish(node):
    q = rq.qos_profile_services_default
    node.create_publisher(String, '/data', q)
""",
        # Used by two endpoints.
        """
def publish(node):
    node.create_publisher(String, '/other', svc_qos)
    node.create_publisher(String, '/data', QoSPresetProfiles.SERVICES_DEFAULT.value)
""",
        # A different shared profile is changed; this one is not.
        """
def publish(node):
    qos_profile_sensor_data.depth = 1
    setattr(qos_profile_system_default, 'depth', 2)
    node.create_publisher(String, '/data', qos_profile_services_default)
""",
    ])
    def test_an_untouched_shared_profile_still_resolves(self, tmp_path, publisher):
        code, data, summary = shared_case(tmp_path, publisher)
        # services_default is reliable, like the subscription
        assert not publisher_reasons(data)
        assert summary["confirmed_incompatible"] == 0 and summary["not_evaluated_pairs"] == 0

    def test_enum_member_passed_on_without_value(self, tmp_path):
        code, data, summary = shared_case(tmp_path, f"""
def publish(node):
    member = QoSPresetProfiles.SERVICES_DEFAULT
    member.value.reliability = {BEST}
    node.create_publisher(String, '/data', qos_profile_services_default)
""")
        assert summary["confirmed_compatible"] == 0 and code == 1 and publisher_reasons(data)

    @pytest.mark.parametrize("label,statement", [
        ("import inside a function",
         f"from rclpy.qos import qos_profile_services_default as local\n    local.reliability = {BEST}"),
        ("loop variable",
         f"for each in (qos_profile_services_default,):\n        each.reliability = {BEST}"),
        ("inside a lambda", f"later = lambda: setattr(svc_qos, 'reliability', {BEST})"),
        ("assignment expression",
         f"if (found := qos_profile_services_default):\n        found.reliability = {BEST}"),
        ("augmented assignment", "svc_qos.depth += 1"),
        ("deleted attribute", "del rq.qos_profile_services_default.reliability"),
    ])
    def test_less_common_ways_to_reach_it(self, tmp_path, label, statement):
        code, data, summary = shared_case(tmp_path, f"""
def publish(node):
    {statement}
    node.create_publisher(String, '/data', qos_profile_services_default)
""")
        assert summary["confirmed_compatible"] == 0 and summary["confirmed_incompatible"] == 0
        assert code == 1 and publisher_reasons(data), label

    @pytest.mark.parametrize("label,statement", [
        ("another shared profile is changed", "rclpy.qos.qos_profile_sensor_data.depth = 1"),
        ("only the member name is read", "print(QoSPresetProfiles.SERVICES_DEFAULT.name)"),
        ("an unchanged variable alias",
         "alias = svc_qos\n    node.create_publisher(String, '/other', alias)"),
    ])
    def test_unrelated_code_does_not_cost_the_verdict(self, tmp_path, label, statement):
        code, data, summary = shared_case(tmp_path, f"""
def publish(node):
    {statement}
    node.create_publisher(String, '/data', qos_profile_services_default)
""")
        assert code == 0 and not publisher_reasons(data), label
        assert summary["confirmed_compatible"] == 1

    # One alias for different profiles: every profile the name may stand for
    # is treated as changed. The change always goes through `profile`.
    AMBIGUOUS_ALIAS = {
        "second import in an uncalled function": f"""
def publish(node):
    from rclpy.qos import qos_profile_services_default as profile
    profile.reliability = {BEST}
    node.create_publisher(String, '/data', qos_profile_services_default)

def unrelated():
    from rclpy.qos import qos_profile_sensor_data as profile
    print(profile.depth)
""",
        "the other import comes first": f"""
def unrelated():
    from rclpy.qos import qos_profile_sensor_data as profile
    print(profile.depth)

def publish(node):
    from rclpy.qos import qos_profile_services_default as profile
    profile.reliability = {BEST}
    node.create_publisher(String, '/data', qos_profile_services_default)
""",
        "three imports under one alias": f"""
def first():
    from rclpy.qos import qos_profile_parameters as profile
    return profile.depth

def second():
    from rclpy.qos import qos_profile_sensor_data as profile
    return profile.depth

def publish(node):
    from rclpy.qos import qos_profile_services_default as profile
    setattr(profile, 'reliability', {BEST})
    node.create_publisher(String, '/data', qos_profile_services_default)
""",
        "module alias reused by a function import": f"""
from rclpy.qos import qos_profile_sensor_data as profile

def publish(node):
    from rclpy.qos import qos_profile_services_default as profile
    profile.reliability = {BEST}
    node.create_publisher(String, '/data', qos_profile_services_default)
""",
        "alias for the preset enum and for the module": f"""
def publish(node):
    from rclpy.qos import QoSPresetProfiles as P
    setattr(P.SERVICES_DEFAULT.value, 'reliability', {BEST})
    node.create_publisher(String, '/data', qos_profile_services_default)

def unrelated():
    from rclpy import qos as P
    print(P.qos_profile_sensor_data.depth)
""",
        "enum member handed on under a reused alias": f"""
def publish(node):
    from rclpy.qos import QoSPresetProfiles as P
    tune(P.SERVICES_DEFAULT)
    node.create_publisher(String, '/data', qos_profile_services_default)

def tune(member):
    member.value.reliability = {BEST}

def unrelated():
    import rclpy.qos as P
    print(P.qos_profile_sensor_data.depth)
""",
    }

    @pytest.mark.parametrize("label", sorted(AMBIGUOUS_ALIAS))
    def test_an_alias_bound_to_several_profiles(self, tmp_path, label):
        code, data, summary = shared_case(tmp_path, self.AMBIGUOUS_ALIAS[label])
        assert summary["confirmed_compatible"] == 0 and summary["confirmed_incompatible"] == 0
        assert code == 1 and publisher_reasons(data), label

    def test_an_unrelated_function_does_not_change_the_verdict(self, tmp_path):
        with_it = self.AMBIGUOUS_ALIAS["second import in an uncalled function"]
        without = with_it.split("def unrelated")[0]
        first = shared_case(tmp_path / "a", without)
        second = shared_case(tmp_path / "b", with_it)
        assert first[0] == second[0] == 1
        assert first[2]["unresolved_endpoints"] == second[2]["unresolved_endpoints"] == 1

    def test_an_alias_bound_once_keeps_its_precision(self, tmp_path):
        code, data, summary = shared_case(tmp_path, """
def publish(node):
    from rclpy.qos import qos_profile_services_default as profile
    node.create_publisher(String, '/data', profile)

def unrelated():
    from rclpy.qos import qos_profile_sensor_data as other
    other.depth = 1
""")
        assert code == 0 and not publisher_reasons(data)
        assert summary["confirmed_compatible"] == 1


def rclpy_presets(first_default: str) -> types.ModuleType:
    """The profiles and the enum of rclpy.qos. Its members compare by value, so equal profiles are one member."""
    def profile(depth, reliability="RELIABLE"):
        return types.SimpleNamespace(depth=depth, reliability=reliability)

    class ShortKeys(enum.Enum):
        @classmethod
        def short_keys(cls):
            return [name.lower() for name in cls.__members__]

        @classmethod
        def get_from_short_key(cls, name):
            return cls[name.upper()].value

    qos = types.ModuleType("rclpy.qos")
    constants = {"default": profile(10), "sensor_data": profile(5, "BEST_EFFORT"), "services_default": profile(10),
                 "parameters": profile(1000), "parameter_events": profile(1000)}
    vars(qos).update({f"qos_profile_{name}": value for name, value in constants.items()},
                     ReliabilityPolicy=types.SimpleNamespace(RELIABLE="RELIABLE", BEST_EFFORT="BEST_EFFORT"))
    if first_default == "services_default":  # Humble has no default profile
        del qos.qos_profile_default, constants["default"]
    qos.QoSPresetProfiles = ShortKeys("QoSPresetProfiles", {name.upper(): value for name, value in constants.items()})
    return qos


# The profile that is changed, and the profile of the publisher, where rclpy has one object for both.
PRESET_IN_WORDS = {
    "get_from_short_key": "QoSPresetProfiles.get_from_short_key('{key}')",
    "in upper case": "QoSPresetProfiles.get_from_short_key('{KEY}')",
    "as a keyword": "QoSPresetProfiles.get_from_short_key(name='{key}')",
    "by an import alias": "Presets.get_from_short_key('{key}')",
    "by the module": "rclpy.qos.QoSPresetProfiles.get_from_short_key('{key}')",
    "by a module alias": "rq.QoSPresetProfiles.get_from_short_key('{key}')",
    "by the module from the package": "qos.QoSPresetProfiles.get_from_short_key('{key}')",
    "subscript": "QoSPresetProfiles['{KEY}'].value",
    "subscript of an import alias": "Presets['{KEY}'].value",
    "subscript by a module alias": "rq.QoSPresetProfiles['{KEY}'].value",
    "computed short key": "QoSPresetProfiles.get_from_short_key(''.join(['{key}']))",
    "computed subscript": "QoSPresetProfiles[f'{KEY}'].value",
    "unpacked short key": "QoSPresetProfiles.get_from_short_key(**{{'name': '{key}'}})",
    "getattr": "getattr(QoSPresetProfiles, '{KEY}').value",
    "getattr of the module": "getattr(rclpy.qos, 'qos_profile_{key}')",
    "computed getattr": "getattr(QoSPresetProfiles, '{key}'.upper()).value",
    "members": "QoSPresetProfiles.__members__['{KEY}'].value",
    "of the constant": "QoSPresetProfiles(qos_profile_{key}).value",
}
PRESET_CHANGES = {
    **{label: f"{words}.reliability = '{{other}}'" for label, words in PRESET_IN_WORDS.items()},
    "variable": "q = QoSPresetProfiles.get_from_short_key('{key}')\nq.reliability = '{other}'",
    "member in a variable": "member = QoSPresetProfiles['{KEY}']\nmember.value.reliability = '{other}'",
    "setattr": "setattr(QoSPresetProfiles['{KEY}'].value, 'reliability', '{other}')",
    "method in a variable": "read = QoSPresetProfiles.get_from_short_key\nread('{key}').reliability = '{other}'",
    "enum in a variable": "E = QoSPresetProfiles\nE.{KEY}.value.reliability = '{other}'",
    "enum in a function": "def tune(presets):\n    presets['{KEY}'].value.reliability = '{other}'\n"
                          "tune(QoSPresetProfiles)",
    "module in a variable": "m = rclpy.qos\nm.qos_profile_{key}.reliability = '{other}'",
    "every member": "for member in QoSPresetProfiles:\n    member.value.reliability = '{other}'",
    "helper": "def pick(name):\n    return QoSPresetProfiles.get_from_short_key(name)\n"
              "pick('{key}').reliability = '{other}'",
    "class attribute": "class Own:\n    qos = QoSPresetProfiles['{KEY}'].value\nOwn.qos.reliability = '{other}'",
}
PRESETS_ONLY_READ = {
    "nothing": "pass",
    "depth of a preset": "print(QoSPresetProfiles.get_from_short_key('{key}').depth, QoSPresetProfiles['{KEY}'].name)",
    "variable that is read": "q = QoSPresetProfiles['{KEY}'].value\nprint(q.depth)",
    "computed preset that is read": "print(QoSPresetProfiles.get_from_short_key(''.join(['{key}'])).depth)",
    "short keys": "print(QoSPresetProfiles.short_keys())",
    "number of presets": "print(len(QoSPresetProfiles))",
    "name in the enum": "print('{KEY}' in QoSPresetProfiles.__members__)",
    "names of the classes": "print(QoSPresetProfiles.__name__, rclpy.qos.__name__)",
    "hasattr of the enum": "if hasattr(QoSPresetProfiles, 'DEFAULT'):\n    pass",
    "hasattr of the module": "print(hasattr(rclpy.qos, 'qos_profile_default'))",
    "annotations": "def f(a: QoSPresetProfiles) -> QoSPresetProfiles:\n    c: QoSPresetProfiles\n    return a",
    "annotation in brackets": "from typing import Optional\ndef f(a: Optional[QoSPresetProfiles] = None):\n    pass",
    "type test": "print(isinstance(1, QoSPresetProfiles))",
    "truth test": "if QoSPresetProfiles and QoSPresetProfiles is not None:\n    pass",
    "import that may fail": "try:\n    from rclpy.qos import QoSPresetProfiles\nexcept ImportError:\n"
                            "    QoSPresetProfiles = None",
    "missing attribute": "print(getattr(rclpy.qos, 'qos_profile_new', None))",
    "variable that has the name of the module": "def f(qos):\n    return [qos]",
}
PRESET_HEADER = """import rclpy.qos
import rclpy.qos as rq
from rclpy.qos import (LivelinessPolicy, QoSPresetProfiles, QoSPresetProfiles as Presets, QoSProfile, ReliabilityPolicy,
                       qos_profile_default, qos_profile_parameter_events, qos_profile_parameters,
                       qos_profile_sensor_data, qos_profile_services_default)
from std_msgs.msg import String
"""


class TestPresetNamedByAString:
    """One profile object has many spellings, and members of the enum with equal profiles are one member."""

    @staticmethod
    def check(tmp_path, change: str, used: str, certain: bool, workspace: bool = False) -> None:
        """The stand-in for rclpy says whether *change* reaches the profile *used*, and so has the audit."""
        reached = []
        for first_default in ("services_default", "default"):
            qos = rclpy_presets(first_default)
            modules = {"rclpy": types.ModuleType("rclpy"), "rclpy.qos": qos}
            modules["rclpy"].qos = qos
            names = {"rclpy": modules["rclpy"], "rq": qos, "qos": qos, "Presets": qos.QoSPresetProfiles,
                     "print": lambda *_: None, **vars(qos)}
            with pytest.MonkeyPatch.context() as patch:
                for name, module in modules.items():
                    patch.setitem(sys.modules, name, module)
                before = eval(used, names).reliability
                try:
                    exec(change, names)
                except (AttributeError, KeyError):  # Humble has no default profile
                    assert first_default == "services_default"
            reached.append(eval(used, names).reliability != before)
        assert any(reached) is not certain
        peer = f"QoSProfile(depth=10, reliability=ReliabilityPolicy.{before}, liveliness=LivelinessPolicy.AUTOMATIC)"
        header = PRESET_HEADER + ("from rclpy import qos\n" if " qos." in f" {change}" else "")
        path = write(tmp_path, "node.py", f"{change}\ndef run(node, cb):\n"
                                          f"    node.create_publisher(String, '/data', {used})\n"
                                          f"    node.create_subscription(String, '/data', cb, {peer})\n", header)
        code, data = audit(path, "--strict")
        pair, = pairs(data)
        assert (pair["compatibility"], code) == ((COMPATIBLE, 0) if certain else (None, 1)), pair["reasons"]
        assert [(end["kind"], "shared" in end["unresolved"][0]) for end in data["unresolved"]] == (
            [] if certain else [("publisher", True)])
        assert data["summary"]["confirmed_compatible"] == int(certain)
        assert data["summary"]["confirmed_incompatible"] == 0

    @pytest.mark.parametrize("key,other", [("sensor_data", "RELIABLE"), ("parameters", "BEST_EFFORT")])
    @pytest.mark.parametrize("label", PRESET_CHANGES)
    def test_a_change_is_seen_in_every_spelling(self, tmp_path, label, key, other):
        change = PRESET_CHANGES[label].format(key=key, KEY=key.upper(), other=other)
        self.check(tmp_path, change, f"qos_profile_{key}", False)

    @pytest.mark.parametrize("label", PRESETS_ONLY_READ)
    def test_a_profile_that_is_only_read_stays_certain(self, tmp_path, label):
        self.check(tmp_path, PRESETS_ONLY_READ[label].format(key="parameters", KEY="PARAMETERS"),
                   "qos_profile_parameters", True)

    @pytest.mark.parametrize("changed,used,certain", [
        ("QoSPresetProfiles.PARAMETER_EVENTS.value", "qos_profile_parameters", False),
        ("QoSPresetProfiles.PARAMETER_EVENTS.value", "QoSPresetProfiles.PARAMETERS.value", False),
        ("QoSPresetProfiles.get_from_short_key('parameter_events')", "qos_profile_parameters", False),
        ("qos_profile_parameters", "QoSPresetProfiles.PARAMETER_EVENTS.value", False),
        ("QoSPresetProfiles.PARAMETER_EVENTS.value", "qos_profile_parameter_events", True),
        ("qos_profile_parameters", "qos_profile_parameter_events", True),
        ("qos_profile_parameter_events", "QoSPresetProfiles.PARAMETER_EVENTS.value", True),
        # SERVICES_DEFAULT is a member of its own on Humble, and DEFAULT from Jazzy on.
        ("QoSPresetProfiles.DEFAULT.value", "QoSPresetProfiles.SERVICES_DEFAULT.value", False),
        ("rclpy.qos.qos_profile_default", "QoSPresetProfiles.SERVICES_DEFAULT.value", False),
        ("QoSPresetProfiles.SERVICES_DEFAULT.value", "qos_profile_services_default", False),
        ("qos_profile_services_default", "QoSPresetProfiles.SERVICES_DEFAULT.value", False),
        ("QoSPresetProfiles['DEFAULT'].value", "qos_profile_services_default", True),
        ("QoSPresetProfiles.SENSOR_DATA.value", "qos_profile_services_default", True),
        ("QoSPresetProfiles.get_from_short_key('sensor_data')", "QoSPresetProfiles.PARAMETERS.value", True),
    ])
    def test_members_that_are_one_object(self, tmp_path, changed, used, certain):
        self.check(tmp_path, f"{changed}.reliability = 'BEST_EFFORT'\n{changed}.reliability = 'OTHER'", used, certain)

    @pytest.mark.parametrize("use,certain", [
        ("node.create_publisher(String, '/other', {preset})", True),
        ("node.create_client(Empty, 'srv', qos_profile={preset})", False),
        ("node.create_publisher(String, '/other', {preset}, qos_overriding_options=options)", False),
        ("tune({preset})", False),
    ])
    @pytest.mark.parametrize("preset", ["QoSPresetProfiles['SERVICES_DEFAULT'].value",
                                        "QoSPresetProfiles.get_from_short_key('services_default')"])
    def test_a_preset_given_to_another_object(self, tmp_path, preset, use, certain):
        _code, data, summary = shared_case(tmp_path, f"""
def publish(node, options):
    {use.format(preset=preset)}
    node.create_publisher(String, '/data', qos_profile_services_default)
""")
        assert summary["confirmed_compatible"] == int(certain)

    def test_a_variable_with_a_name_that_the_package_exports(self, tmp_path):
        # `from rclpy import *` does bring in the module `qos`; the variable is not it.
        path = write(tmp_path, "node.py", """from rclpy import *
from rclpy.qos import QoSProfile, qos_profile_parameters, LivelinessPolicy
from std_msgs.msg import String
def run(node, cb, extra):
    qos = QoSProfile(depth=1)
    extra(qos)
    node.create_publisher(String, '/data', qos_profile_parameters)
    node.create_subscription(String, '/data', cb, QoSProfile(depth=1, liveliness=LivelinessPolicy.AUTOMATIC))
""", "")
        assert [pair["compatibility"] for pair in pairs(audit(path)[1])] == [COMPATIBLE]


class TestProfileKeptByAnotherObject:
    """Publishers, subscriptions, clients and services keep the profile object."""

    @pytest.mark.parametrize("label,publisher", [
        ("through a client", f"""
def publish(node):
    q = {RELIABLE_Q}
    client = node.create_client(Empty, 'srv', qos_profile=q)
    client.qos_profile.reliability = {BEST}
    node.create_publisher(String, '/data', q)
"""),
        ("through an earlier publisher", f"""
def publish(node):
    q = {RELIABLE_Q}
    first = node.create_publisher(String, '/other', q)
    first.qos_profile.reliability = {BEST}
    node.create_publisher(String, '/data', q)
"""),
        ("through a publisher of a shared profile", f"""
def publish(node):
    first = node.create_publisher(String, '/other', qos_profile_services_default)
    setattr(first.qos_profile, 'reliability', {BEST})
    node.create_publisher(String, '/data', qos_profile_services_default)
"""),
        ("stored profile aliased", f"""
def publish(node):
    q = {RELIABLE_Q}
    first = node.create_publisher(String, '/other', q)
    kept = first.qos_profile
    kept.reliability = {BEST}
    node.create_publisher(String, '/data', q)
"""),
        ("override on another endpoint of the same object", f"""
def publish(node, options):
    q = {RELIABLE_Q}
    node.create_publisher(String, '/other', q, qos_overriding_options=options)
    node.create_publisher(String, '/data', q)
"""),
        ("override on another endpoint of a shared profile", """
def publish(node, options):
    node.create_subscription(String, '/other', node.cb, svc_qos,
                             qos_overriding_options=options)
    node.create_publisher(String, '/data', qos_profile_services_default)
"""),
        ("unreadable call on another endpoint", f"""
def publish(node, extra):
    q = {RELIABLE_Q}
    node.create_publisher(String, '/other', q, **extra)
    node.create_publisher(String, '/data', q)
"""),
        ("given to a client", f"""
def publish(node):
    q = {RELIABLE_Q}
    node.create_client(Empty, 'srv', qos_profile=q)
    node.create_publisher(String, '/data', q)
"""),
    ])
    def test_profile_reachable_through_another_object_is_never_confirmed(self, tmp_path, label,
                                                                         publisher):
        code, data, summary = shared_case(tmp_path, publisher)
        assert summary["confirmed_compatible"] == 0 and summary["confirmed_incompatible"] == 0
        assert code == 1 and publisher_reasons(data), label

    @pytest.mark.parametrize("publisher", [
        # Reading the stored profile changes nothing.
        f"""
def publish(node):
    q = {RELIABLE_Q}
    first = node.create_publisher(String, '/other', q)
    print(first.qos_profile.depth)
    node.create_publisher(String, '/data', q)
""",
        # A profile written in the call is shared with no other endpoint.
        f"""
def publish(node):
    first = node.create_publisher(String, '/other', 10)
    first.qos_profile.reliability = {BEST}
    node.create_publisher(String, '/data', {RELIABLE_Q})
""",
        # The overriding endpoint keeps its own declared baseline.
        f"""
def publish(node, options):
    q = {RELIABLE_Q}
    node.create_publisher(String, '/data', q, qos_overriding_options=options)
""",
    ])
    def test_cases_that_stay_resolved(self, tmp_path, publisher):
        code, data, summary = shared_case(tmp_path, publisher)
        assert not publisher_reasons(data)
        assert summary["confirmed_incompatible"] == 0 and summary["not_evaluated_pairs"] == 0


# ---------------------------------------------------------------------------
# qos_overrides files read as rcl reads a parameter file; strict JSON output
# ---------------------------------------------------------------------------

def strict_json(text: str):
    """json.loads that rejects the non-standard constants Infinity, -Infinity and NaN."""
    def reject(constant):
        raise ValueError(f"not strict JSON: {constant}")
    return json.loads(text, parse_constant=reject)


def cli_json(path: Path, *args: str) -> tuple:
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = qos_audit.main([str(path), "--json", *args])
    return code, strict_json(buffer.getvalue())


def override(value: str, topic: str = "/a", node: str = "n") -> str:
    return (f"{node}:\n  ros__parameters:\n    qos_overrides:\n      {topic}:\n        publisher:\n"
            f"          deadline: {value}\n")


class TestOverrideYaml:
    def test_override_value_unquoted_date_is_string(self, tmp_path):
        write(tmp_path, "qos.yaml", override("2026-12-19"))
        code, data = cli_json(tmp_path)
        candidate, = data["yaml_override_candidates"]
        assert candidate["policies"] == {"deadline": "2026-12-19"} and "converted" not in candidate
        assert code == 0 and data["skipped_files"] == []

    def test_override_invalid_date_reads_as_string(self, tmp_path):
        write(tmp_path, "qos.yaml", override("2026-02-30"))
        code, data = cli_json(tmp_path)
        candidate, = data["yaml_override_candidates"]
        assert candidate["policies"] == {"deadline": "2026-02-30"} and code == 0

    @pytest.mark.parametrize("value,expected,yaml_type", [
        ("!!timestamp 2026-12-19", "2026-12-19", "timestamp"),
        ("!!binary aGk=", "aGk=", "binary"),
        ("!!set {b: null, a: null}", ["a", "b"], "set"),
        (".inf", ".inf", "float"),
        (".nan", ".nan", "float"),
    ])
    def test_override_values_not_json_are_converted(self, tmp_path, value, expected, yaml_type):
        write(tmp_path, "qos.yaml", override(value))
        code, data = cli_json(tmp_path)
        candidate, = data["yaml_override_candidates"]
        assert candidate["policies"] == {"deadline": expected}
        assert candidate["converted"] == {"deadline": yaml_type} and code == 0

    def test_quoted_and_integer_values_are_unchanged(self, tmp_path):
        write(tmp_path, "qos.yaml", override("'2026-12-19'") + "          depth: 100\n")
        code, data = cli_json(tmp_path)
        candidate, = data["yaml_override_candidates"]
        assert candidate == {"file": "qos.yaml", "node": "n.ros__parameters", "topic": "/a",
                             "entity": "publisher", "policies": {"deadline": "2026-12-19", "depth": 100}}

    @pytest.mark.parametrize("value,error", [("!!bool maybe", "KeyError"), ("!!int abc", "ValueError")])
    def test_override_value_cannot_build_is_skipped(self, tmp_path, value, error):
        write(tmp_path, "qos.yaml", override(value))
        write(tmp_path, "good.yaml", override("100", topic="/b"))
        code, data = cli_json(tmp_path)
        skipped, = data["skipped_files"]
        assert skipped == {"file": "qos.yaml", "reason": f"YAML value that cannot be read (line 6): {error}"}
        assert [c["topic"] for c in data["yaml_override_candidates"]] == ["/b"]
        assert code == 0 and cli_json(tmp_path, "--strict")[0] == 1

    def test_override_recursive_alias_is_skipped_not_crash(self, tmp_path):
        write(tmp_path, "qos.yaml", override("100") + "    loop: &x [1, *x]\n")
        code, data = cli_json(tmp_path)
        skipped, = data["skipped_files"]
        assert skipped["reason"] == "YAML value that cannot be read: a value refers to itself (a recursive alias)"
        assert data["yaml_override_candidates"] == [] and code == 0

    def test_override_recursive_alias_in_a_policy_is_skipped(self, tmp_path):
        write(tmp_path, "qos.yaml", override("&x [1, *x]"))
        code, data = cli_json(tmp_path)
        assert "recursive alias" in data["skipped_files"][0]["reason"] and code == 0

    @pytest.mark.no_cover
    def test_override_alias_expansion_is_skipped_quickly(self, tmp_path):
        levels = ["    l0: &l0 [a, a, a, a, a, a, a, a, a, a]"]
        for level in range(1, 9):
            levels.append(f"    l{level}: &l{level} [" + ", ".join([f"*l{level - 1}"] * 10) + "]")
        write(tmp_path, "qos.yaml", override("100") + "\n".join(levels) + "\n")
        used = cpu_clock()
        code, data = cli_json(tmp_path)
        assert used() < 5
        skipped, = data["skipped_files"]
        assert skipped["reason"].startswith("YAML value that cannot be read: it has more than")
        assert code == 0

    def test_override_nested_deeper_than_json_output_holds_is_skipped(self, tmp_path):
        # Aliases nest the value far deeper than json.dumps can write out. The anchors sit under a
        # topic that is a list, which the audit does not walk, so the budget is not what stops it.
        anchors = ["        - &d0 " + "[" * 150 + "1" + "]" * 150]
        anchors += [f"        - &d{index} " + "[" * 150 + f"*d{index - 1}" + "]" * 150 for index in range(1, 100)]
        write(tmp_path, "qos.yaml", "n:\n  ros__parameters:\n    qos_overrides:\n      /defs:\n" + "\n".join(anchors)
              + "\n      /a:\n        publisher:\n          deadline: *d99\n")
        code, data = cli_json(tmp_path)
        limit = qos_audit.source_encoding.JSON_DEPTH_LIMIT
        assert data["skipped_files"] == [{"file": "qos.yaml", "reason": (
            f"YAML value that cannot be read: value is nested more than {limit} containers deep")}]
        assert data["yaml_override_candidates"] == [] and code == 0

    def test_override_nonrecursive_alias_keeps_candidates(self, tmp_path):
        text = ("common: &common\n  publisher:\n    depth: 5\n"
                "n:\n  ros__parameters:\n    qos_overrides:\n      /a: *common\n      /b: *common\n")
        write(tmp_path, "qos.yaml", text)
        code, data = cli_json(tmp_path)
        assert [(c["topic"], c["policies"]) for c in data["yaml_override_candidates"]] == [
            ("/a", {"depth": 5}), ("/b", {"depth": 5})]
        assert data["skipped_files"] == [] and code == 0

    def test_yaml_bool_and_null_keys_are_text(self, tmp_path):
        write(tmp_path, "qos.yaml", override("100", topic="yes", node="on"))
        _code, data = cli_json(tmp_path)
        candidate, = data["yaml_override_candidates"]
        assert (candidate["node"], candidate["topic"]) == ("on.ros__parameters", "yes")

    def test_quoted_keys_are_unchanged(self, tmp_path):
        write(tmp_path, "qos.yaml", override("100", topic="'/scan'", node="'on'"))
        _code, data = cli_json(tmp_path)
        candidate, = data["yaml_override_candidates"]
        assert (candidate["node"], candidate["topic"]) == ("on.ros__parameters", "/scan")


def candidates_of(text: str) -> list:
    return qos_audit.find_yaml_candidates("qos.yaml", text)


def parameter_names(value, above: str = "") -> list:
    """The names of the parameters of a section, joined as rcl and rclpy join them."""
    if not isinstance(value, dict):
        return [above]
    return [name for key, below in value.items() for name in parameter_names(below, f"{above}.{key}" if above else key)]


def spelled(parts: tuple, dots: tuple, value: str) -> str:
    """One parameter as YAML: *dots* says for each border between two parts whether it is a dot or a new level."""
    keys = [parts[0]]
    for part, dot in zip(parts[1:], dots):
        if dot:
            keys[-1] += "." + part
        else:
            keys.append(part)
    return "".join("  " * (depth + 2) + key + ":\n" for depth, key in enumerate(keys))[:-1] + f" {value}\n"


NODE = "controller:\n  ros__parameters:\n"
SPELLINGS = list(itertools.product((False, True), repeat=3))


class TestOverrideSpelling:
    """`a: {b: 1}` and `a.b: 1` are one parameter for rcl, so they are one candidate."""

    @pytest.mark.parametrize("dots", SPELLINGS, ids=lambda dots: "".join(".:"[not dot] for dot in dots))
    @pytest.mark.parametrize("entity", ["publisher", "subscription_lidar"])
    @pytest.mark.parametrize("topic", ["/scan", "/robot_1/camera/image"])
    def test_every_spelling_gives_the_same_candidate(self, topic, entity, dots):
        text = NODE + spelled(("qos_overrides", topic, entity, "reliability"), dots, "reliable")
        section = yaml.safe_load(text)["controller"]["ros__parameters"]
        assert parameter_names(section) == [f"qos_overrides.{topic}.{entity}.reliability"]
        assert candidates_of(text) == [{"file": "qos.yaml", "node": "controller.ros__parameters", "topic": topic,
                                        "entity": entity, "policies": {"reliability": "reliable"}}]

    @pytest.mark.parametrize("first,second", list(itertools.product(SPELLINGS, repeat=2)))
    def test_policies_written_in_two_ways_are_one_candidate(self, first, second):
        def parts(policy):
            return ("qos_overrides", "/scan", "publisher", policy)
        text = NODE + spelled(parts("reliability"), first, "reliable") + spelled(parts("depth"), second, "5")
        candidate, = candidates_of(text)
        assert candidate["policies"] == {"reliability": "reliable", "depth": 5} and "repeated" not in candidate

    def test_all_policies_nodes_and_ids(self):
        text = """
/**:
  ros__parameters:
    qos_overrides./tf.subscription: {durability: volatile, history: keep_all}
robot_1:
  lidar:
    ros__parameters:
      frame: base
      qos_overrides:
        /scan:
          publisher: {reliability: best_effort, depth: 5}
          publisher_raw.durability: transient_local
        /scan.subscription_a.b.history: keep_last
      qos_overrides./scan.publisher.history: keep_last
      qos_overrides./scan.subscription_a.b: {depth: 7}
      qos_overrides./scan.subscription_a: {b.durability: volatile}
/robot_2/lidar:
  ros__parameters:
    qos_overrides./scan.publisher.depth: 9
---
/robot_2/lidar:
  ros__parameters:
    qos_overrides./scan.publisher.depth: 8
    qos_overrides./scan.publisher_a.publisher_b.depth: 6
"""
        assert [(c["node"], c["topic"], c["entity"], c["policies"]) for c in candidates_of(text)] == [
            ("/**.ros__parameters", "/tf", "subscription", {"durability": "volatile", "history": "keep_all"}),
            ("robot_1.lidar.ros__parameters", "/scan", "publisher",
             {"reliability": "best_effort", "depth": 5, "history": "keep_last"}),
            ("robot_1.lidar.ros__parameters", "/scan", "publisher_raw", {"durability": "transient_local"}),
            ("robot_1.lidar.ros__parameters", "/scan", "subscription_a.b",
             {"history": "keep_last", "depth": 7, "durability": "volatile"}),
            ("/robot_2/lidar.ros__parameters", "/scan", "publisher", {"depth": 9}),
            ("/robot_2/lidar.ros__parameters", "/scan", "publisher", {"depth": 8}),
            ("/robot_2/lidar.ros__parameters", "/scan", "publisher_a.publisher_b", {"depth": 6})]

    @pytest.mark.parametrize("line", [
        "qos_overrides.enabled: true", "qos_overrides./scan.depth: 5", "qos_overrides./scan.publisher: 5",
        "qos_overrides./scan.publishers.depth: 5", "qos_overrides.: 5", "qos_overrides./scan.publisher.: 5",
        "qos_overrides: true", "qos_overrides.publisher.depth: 5", "qos_overrides: {publisher.depth: 5}",
        "qos_overrides_old./scan.publisher.depth: 5", "driver.qos_overrides./scan.publisher.depth: 5",
        "controller.publisher.depth: 5", "limits.publisher: {depth: 5}",
    ])
    def test_a_dotted_key_that_names_no_override_is_no_candidate(self, tmp_path, line):
        write(tmp_path, "qos.yaml", NODE + f"    {line}\n    qos_overrides./a.publisher.depth: 1\n")
        code, data = cli_json(tmp_path, "--strict")
        assert [(c["topic"], c["policies"]) for c in data["yaml_override_candidates"]] == [("/a", {"depth": 1})]
        assert code == 0 and data["skipped_files"] == []

    @pytest.mark.parametrize("dots", SPELLINGS, ids=lambda dots: "".join(".:"[not dot] for dot in dots))
    def test_a_policy_that_holds_a_mapping_is_no_endpoint(self, dots):
        text = NODE + spelled(("qos_overrides", "/scan", "publisher", "reliability"), dots, "{a: 1}")
        candidate, = candidates_of(text)
        assert (candidate["entity"], candidate["policies"]) == ("publisher", {"reliability": {"a": 1}})

    @pytest.mark.parametrize("dots", SPELLINGS, ids=lambda dots: "".join(".:"[not dot] for dot in dots))
    def test_a_dot_in_the_id_belongs_to_the_endpoint(self, dots):
        text = NODE + spelled(("qos_overrides", "/scan", "publisher_a.b", "depth"), dots, "5")
        candidate, = candidates_of(text)
        assert (candidate["entity"], candidate["policies"]) == ("publisher_a.b", {"depth": 5})

    def test_a_nested_file_is_listed_as_before(self):
        text = """
n:
  qos_overrides:
    /a.b: {publisher: {depth: 1}, other: {depth: 2}, skipped: 3}
    /c: {publisher: {}, subscription: {deadline: {sec: 1, nsec: 0}, reliability.x: 4}}
    skipped: [1]
  list:
    - qos_overrides: {/d: {publisher: {depth: 1}}}
    - qos_overrides: {/d: {publisher: {depth: 2}}}
"""
        assert [(c["node"], c["topic"], c["entity"], c["policies"]) for c in candidates_of(text)] == [
            ("n", "/a.b", "publisher", {"depth": 1}), ("n", "/a.b", "other", {"depth": 2}),
            ("n", "/c", "publisher", {}),
            ("n", "/c", "subscription", {"deadline": {"sec": 1, "nsec": 0}, "reliability.x": 4}),
            ("n.list", "/d", "publisher", {"depth": 1}), ("n.list", "/d", "publisher", {"depth": 2})]

    @pytest.mark.parametrize("first,second", list(itertools.permutations(SPELLINGS, 2)))
    def test_a_policy_given_twice_is_not_chosen(self, first, second):
        def text(one, two):
            parts = ("qos_overrides", "/scan", "publisher", "reliability")
            return (NODE + spelled(parts, first, one) + "    qos_overrides./scan.publisher.depth: 5\n"
                    + spelled(parts, second, two))
        candidate, = candidates_of(text("reliable", "best_effort"))
        assert candidate["policies"] == {"depth": 5}
        assert candidate["repeated"] == {"reliability": ["reliable", "best_effort"]}
        candidate, = candidates_of(text("reliable", "reliable"))
        assert candidate["policies"] == {"reliability": "reliable", "depth": 5} and "repeated" not in candidate

    @pytest.mark.parametrize("text", [
        NODE + "    qos_overrides:\n      /scan:\n        publisher: {depth: 5, depth: 7, depth: 5}\n",
        NODE + "    qos_overrides: {/scan: {publisher: {depth: 5}, publisher: {depth: 7}}}\n",
        NODE + "    qos_overrides: {/scan: {publisher: {depth: 5}}, /scan: {publisher: {depth: 7}}}\n",
        NODE + "    qos_overrides: {/scan: {publisher: {depth: 5}}}\n"
        + "    qos_overrides: {/scan: {publisher: {depth: 7}}}\n",
        (NODE + "    qos_overrides./scan.publisher.depth: {}\n").format(5)
        + (NODE + "    qos_overrides./scan.publisher.depth: {}\n").format(7),
        NODE + "    qos_overrides./scan.publisher.depth: 5\n    qos_overrides./scan.publisher.depth: 7\n",
    ], ids=["policy", "entity", "topic", "overrides", "node", "dotted"])
    def test_a_key_written_twice_hides_no_value(self, text):
        assert [c.get("repeated") for c in candidates_of(text)] == [{"depth": [5, 7]}]

    def test_a_key_written_twice_adds_what_only_one_copy_has(self):
        text = (NODE + "    qos_overrides: {/scan: {publisher: {depth: 5}}}\n"
                + NODE + "    qos_overrides: {/scan: {publisher: {history: keep_last}}}\n"
                "    qos_overrides: {/map: {publisher: {depth: 1}}}\n")
        assert [(c["topic"], c["policies"]) for c in candidates_of(text)] == [
            ("/scan", {"depth": 5, "history": "keep_last"}), ("/map", {"depth": 1})]

    def test_a_key_that_overrides_a_merged_one_is_written_once(self):
        text = ("base: &base {depth: 5, history: keep_last}\n" + NODE
                + "    qos_overrides./scan.publisher: {<<: *base, depth: 7}\n")
        candidate, = candidates_of(text)
        assert candidate["policies"] == {"depth": 7, "history": "keep_last"} and "repeated" not in candidate

    def test_values_of_two_types_are_two_values(self, tmp_path):
        write(tmp_path, "qos.yaml", NODE + "    qos_overrides./a.publisher.depth: 1\n"
              "    qos_overrides: {/a: {publisher: {depth: true, lifespan: .inf}}}\n"
              "    qos_overrides./a.publisher.lifespan: !!timestamp 2026-12-19\n")
        code, data = cli_json(tmp_path, "--strict")
        candidate, = data["yaml_override_candidates"]
        assert candidate == {"file": "qos.yaml", "node": "controller.ros__parameters", "topic": "/a",
                             "entity": "publisher", "policies": {},
                             "repeated": {"depth": [1, True], "lifespan": [".inf", "2026-12-19"]},
                             "converted": {"lifespan": "float, timestamp"}}
        assert code == 0
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            assert qos_audit.main([str(tmp_path)]) == 0
        assert "qos.yaml: /a publisher {}; given more than once, none chosen: {'depth': [1, True]," in buffer.getvalue()

    def test_a_candidate_never_changes_a_verdict(self, tmp_path):
        write(tmp_path, "node.py", py_node("qos_profile_sensor_data", "10"), PY_HEADER)
        before = audit(tmp_path)
        write(tmp_path, "qos.yaml", NODE + "    qos_overrides./image.publisher.reliability: reliable\n")
        after = audit(tmp_path)
        assert len(after[1].pop("yaml_override_candidates")) == 1 and before[1].pop("yaml_override_candidates") == []
        assert after[0] == before[0] == 1 and pairs(after[1]) == pairs(before[1])

    @pytest.mark.parametrize("value,reason", [
        ("&x [1, *x]", "value refers to itself"), ("!!bool maybe", "KeyError")])
    def test_a_dotted_value_that_cannot_be_read_skips_the_file(self, tmp_path, value, reason):
        write(tmp_path, "qos.yaml", NODE + f"    qos_overrides./a.publisher.depth: {value}\n")
        code, data = cli_json(tmp_path)
        assert reason in data["skipped_files"][0]["reason"] and data["yaml_override_candidates"] == []
        assert code == 0 and cli_json(tmp_path, "--strict")[0] == 1

    @pytest.mark.no_cover
    @pytest.mark.parametrize("overrides", [
        "qos_overrides: {%s}", "x: {qos_overrides: {%s}}",
    ])
    @pytest.mark.parametrize("held", ["{}", "{depth: 1}", "1"])
    def test_endpoints_that_aliases_repeat_count_as_parts(self, overrides, held):
        # 1000 topics that share 1000 endpoints: 30 KB of YAML, a million candidates.
        shared = ", ".join(f"publisher_{index}.depth: {held}" if held == "1" else f"publisher_{index}: {held}"
                           for index in range(1000))
        text = (f"shared: &shared {{{shared}}}\n" + NODE
                + "    " + overrides % ", ".join(f"/t{index}: *shared" for index in range(1000)) + "\n")
        used = cpu_clock()
        with pytest.raises(qos_audit.YamlUnread, match="more than 200000 parts"):
            candidates_of(text)
        assert used() < 5

    def test_topics_that_aliases_repeat_count_as_parts(self):
        topics = ", ".join(f"/t{index}: 1" for index in range(1000))
        text = f"shared: &shared {{{topics}}}\n" + "".join(
            f"n{index}: {{ros__parameters: {{qos_overrides: *shared}}}}\n" for index in range(300))
        with pytest.raises(qos_audit.YamlUnread, match="more than 200000 parts"):
            candidates_of(text)


# ---------------------------------------------------------------------------
# Standard profiles, presets, QoSProfile and policy classes come from rclpy
# ---------------------------------------------------------------------------

RCLPY_PAIR = """
from std_msgs.msg import String
{imports}


def publish(node):
    node.create_publisher(String, '/data', {publisher})


def subscribe(node):
    node.create_subscription(String, '/data', print, {subscription})
"""
OWN_PROFILES = ("from rclpy.qos import QoSProfile as RclpyProfile, ReliabilityPolicy as RclpyReliability\n"
                "from rclpy.qos import HistoryPolicy, DurabilityPolicy\n"
                "qos_profile_sensor_data = RclpyProfile(depth=5, reliability=RclpyReliability.RELIABLE)\n"
                "class QoSPresetProfiles:\n    pass\n"
                "class QoSProfile:\n    def __init__(self, **kw):\n        pass\n"
                "class ReliabilityPolicy:\n    RELIABLE = 2\n    BEST_EFFORT = 1\n")
RELIABLE_SUB = "QoSProfile(depth=10, reliability=ReliabilityPolicy.RELIABLE)"


def rclpy_pair(tmp_path: Path, imports: str, publisher: str, subscription: str = RELIABLE_SUB,
               extra: str = "") -> tuple:
    write(tmp_path, "demo/__init__.py", "")
    write(tmp_path, "demo/profiles.py", OWN_PROFILES)
    write(tmp_path, "demo/node.py", RCLPY_PAIR.format(imports=imports, publisher=publisher,
                                                      subscription=subscription) + extra)
    report = scan(tmp_path)
    publisher_endpoint, = [e for e in report.endpoints if e.kind == "publisher"]
    return report, publisher_endpoint


SUB_IMPORTS = "from rclpy.qos import QoSProfile, ReliabilityPolicy\n"
BEST_EFFORT_STATE = qos_audit.BEST_EFFORT


def test_user_module_profile_named_like_rclpy_is_unresolved(tmp_path):
    report, pub = rclpy_pair(tmp_path, SUB_IMPORTS + "from demo.profiles import qos_profile_sensor_data",
                             "qos_profile_sensor_data")
    assert pub.qos is None
    assert pub.reasons == ["QoS: demo.profiles.qos_profile_sensor_data is not imported from rclpy"]
    assert [p for p in report.pairs if p["compatibility"] == INCOMPATIBLE] == []


class TestRclpyOrigin:
    @pytest.mark.parametrize("imports,publisher", [
        ("import demo.profiles as profiles", "profiles.qos_profile_sensor_data"),
        ("from demo.profiles import QoSPresetProfiles", "QoSPresetProfiles.SENSOR_DATA.value"),
        ("from demo import profiles", "profiles.QoSProfile(depth=1)"),
        ("from demo.profiles import ReliabilityPolicy as Mine\nfrom rclpy.qos import QoSProfile as Q",
         "Q(depth=1, reliability=Mine.BEST_EFFORT)"),
    ])
    def test_own_module_names_are_unresolved(self, tmp_path, imports, publisher):
        _report, pub = rclpy_pair(tmp_path, SUB_IMPORTS + imports, publisher)
        assert pub.qos is None and any("not imported from rclpy" in r for r in pub.reasons)

    def test_changing_an_own_profile_leaves_rclpys_profile_resolved(self, tmp_path):
        imports = (SUB_IMPORTS + "from rclpy.qos import qos_profile_sensor_data\n"
                   "from demo.profiles import qos_profile_sensor_data as mine")
        extra = "\n\ndef tune():\n    mine.depth = 1\n"
        report, pub = rclpy_pair(tmp_path, imports, "qos_profile_sensor_data", extra=extra)
        assert pub.reasons == [] and pub.qos.reliability == BEST_EFFORT_STATE
        assert [p["compatibility"] for p in report.pairs] == [INCOMPATIBLE]

    @pytest.mark.parametrize("imports,publisher", [
        ("from rclpy.qos import qos_profile_sensor_data as SD", "SD"),
        ("import rclpy.qos as q", "q.qos_profile_sensor_data"),
        ("import rclpy.qos", "rclpy.qos.qos_profile_sensor_data"),
        ("from rclpy import qos", "qos.qos_profile_sensor_data"),
        ("from rclpy.qos import QoSPresetProfiles", "QoSPresetProfiles.SENSOR_DATA.value"),
        ("import rclpy", "rclpy.QoSProfile(depth=5, reliability=ReliabilityPolicy.BEST_EFFORT)"),
        ("from rclpy import QoSProfile as P", "P(depth=5, reliability=ReliabilityPolicy.BEST_EFFORT)"),
        ("from rclpy.node import QoSProfile as P", "P(depth=5, reliability=ReliabilityPolicy.BEST_EFFORT)"),
    ])
    def test_rclpy_spellings_still_resolve(self, tmp_path, imports, publisher):
        report, pub = rclpy_pair(tmp_path, SUB_IMPORTS + imports, publisher)
        assert pub.reasons == [] and pub.qos.reliability == BEST_EFFORT_STATE
        assert [p["compatibility"] for p in report.pairs] == [INCOMPATIBLE]

    def test_services_default_reexported_by_rclpy_node_resolves(self, tmp_path):
        imports = SUB_IMPORTS + "from rclpy.node import qos_profile_services_default"
        _report, pub = rclpy_pair(tmp_path, imports, "qos_profile_services_default")
        assert pub.reasons == [] and pub.qos.reliability == qos_audit.RELIABLE

    @pytest.mark.parametrize("imports", ["from rclpy.qos import *", "from demo.profiles import *"])
    def test_names_a_star_import_brings_are_not_followed(self, tmp_path, imports):
        report, pub = rclpy_pair(tmp_path, imports, "QoSProfile(depth=5, reliability=ReliabilityPolicy.BEST_EFFORT)",
                                 subscription="qos_profile_sensor_data")
        assert pub.reasons == ["QoS: QoSProfile is not imported by name from rclpy"]
        assert [p["compatibility"] for p in report.pairs] == [None]

    # A name that several imports bind is the class of rclpy when each of them imports it from rclpy: which of them
    # runs does not matter then.

    BEST_EFFORT_PUB = "QoSProfile(depth=5, reliability=ReliabilityPolicy.BEST_EFFORT)"
    PROFILE = "from rclpy.qos import QoSProfile\n"

    @pytest.mark.parametrize("imports", [
        PROFILE + "try:\n    from rclpy.qos import ReliabilityPolicy\nexcept ImportError:\n"
        "    from rclpy.qos import QoSReliabilityPolicy as ReliabilityPolicy\n",
        PROFILE + "try:\n    from rclpy.qos import ReliabilityPolicy\nexcept ImportError:\n    raise\n",
        "try:\n    from rclpy.qos import QoSProfile, ReliabilityPolicy\nexcept ImportError:\n    pass\n",
        PROFILE + "import os\nif os.environ['ROS_DISTRO'] == 'foxy':\n"
        "    from rclpy.qos import QoSReliabilityPolicy as ReliabilityPolicy\n"
        "else:\n    from rclpy.qos import ReliabilityPolicy\n",
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from rclpy.qos import QoSProfile\n" + SUB_IMPORTS,
        "try:\n    from rclpy.qos import QoSProfile, ReliabilityPolicy\nexcept ImportError:\n"
        "    from rclpy.node import QoSProfile\n    from rclpy.qos import ReliabilityPolicy\n",
    ], ids=["older-name", "raise", "pass", "distro", "type-checking", "another-module"])
    def test_a_name_that_each_import_takes_from_rclpy_resolves(self, tmp_path, imports):
        report, pub = rclpy_pair(tmp_path, imports, self.BEST_EFFORT_PUB)
        assert pub.reasons == [] and pub.qos.reliability == BEST_EFFORT_STATE
        assert [p["compatibility"] for p in report.pairs] == [INCOMPATIBLE]

    @pytest.mark.parametrize("fallback,name", [
        ("from demo.profiles import QoSProfile, ReliabilityPolicy", "QoSProfile"),
        ("from rclpy.qos import QoSProfile, DurabilityPolicy as ReliabilityPolicy", "ReliabilityPolicy"),
        ("from rclpy.qos import QoSProfile\n    from demo.profiles import ReliabilityPolicy", "ReliabilityPolicy"),
    ], ids=["own-module", "another-class", "own-policy"])
    def test_a_name_an_import_may_take_from_elsewhere_is_unresolved(self, tmp_path, fallback, name):
        imports = ("try:\n    from rclpy.qos import QoSProfile, ReliabilityPolicy\n"
                   f"except ImportError:\n    {fallback}\n")
        report, pub = rclpy_pair(tmp_path, imports, self.BEST_EFFORT_PUB)
        assert pub.qos is None and any(f"which import binds {name}" in reason for reason in pub.reasons)
        assert INCOMPATIBLE not in [p["compatibility"] for p in report.pairs]

    @pytest.mark.parametrize("change", [
        "    ReliabilityPolicy = None\n", "    class ReliabilityPolicy:\n        BEST_EFFORT = 1\n"],
        ids=["assigned", "class"])
    def test_a_name_that_is_bound_without_an_import_too_is_unresolved(self, tmp_path, change):
        imports = self.PROFILE + "try:\n    from rclpy.qos import ReliabilityPolicy\nexcept ImportError:\n" + change
        _report, pub = rclpy_pair(tmp_path, imports, self.BEST_EFFORT_PUB)
        assert pub.qos is None or pub.qos.reliability == qos_audit.UNKNOWN

    def test_a_name_that_is_imported_after_its_use_is_unresolved(self, tmp_path):
        write(tmp_path, "demo/node.py", """
from rclpy.qos import QoSProfile
from std_msgs.msg import String


def publish(node):
    node.create_publisher(String, '/data', QoSProfile(depth=5, reliability=ReliabilityPolicy.BEST_EFFORT))
    try:
        from rclpy.qos import ReliabilityPolicy
    except ImportError:
        from rclpy.qos import QoSReliabilityPolicy as ReliabilityPolicy
""")
        endpoint, = scan(tmp_path).endpoints
        assert endpoint.qos is None or endpoint.qos.reliability == qos_audit.UNKNOWN


# ---------------------------------------------------------------------------
# The policy kinds runtime overrides may replace, when the call states them
# ---------------------------------------------------------------------------

OVERRIDE_KINDS = """
from rclpy.qos import QoSPolicyKind
from rclpy.qos import QoSPolicyKind as Kind
from rclpy.qos_overriding_options import QoSOverridingOptions
from rclpy.node import QoSOverridingOptions as NodeOptions
from demo.options import QoSOverridingOptions as OwnOptions
from demo.options import QoSPolicyKind as OwnKind
from std_msgs.msg import String


def setup(node, options, check):
    node.create_publisher(String, '/data', 10, qos_overriding_options={options})
"""


@pytest.mark.parametrize("options,kinds", [
    ("QoSOverridingOptions.with_default_policies()", {"HISTORY", "DEPTH", "RELIABILITY"}),
    ("NodeOptions.with_default_policies()", {"HISTORY", "DEPTH", "RELIABILITY"}),
    ("QoSOverridingOptions(policy_kinds=[QoSPolicyKind.DURABILITY])", {"DURABILITY"}),
    ("QoSOverridingOptions((Kind.HISTORY, QoSPolicyKind.DEPTH))", {"HISTORY", "DEPTH"}),
    ("QoSOverridingOptions({QoSPolicyKind.LIFESPAN})", {"LIFESPAN"}),
    ("QoSOverridingOptions([])", set()),
    ("QoSOverridingOptions.with_default_policies(callback=check)", None),
    ("QoSOverridingOptions.with_default_policies(entity_id='a')", None),
    ("QoSOverridingOptions([QoSPolicyKind.HISTORY], callback=check)", None),
    ("QoSOverridingOptions(policy_kinds=[QoSPolicyKind.HISTORY], entity_id='a')", None),
    ("QoSOverridingOptions(**check)", None),
    ("QoSOverridingOptions(*check)", None),
    ("QoSOverridingOptions(check)", None),
    ("QoSOverridingOptions([*check])", None),
    ("QoSOverridingOptions([check])", None),
    ("QoSOverridingOptions([OwnKind.HISTORY])", None),
    ("QoSOverridingOptions([QoSPolicyKind.HISTORY.value])", None),
    ("OwnOptions.with_default_policies()", None),
    ("OwnOptions([QoSPolicyKind.HISTORY])", None),
    ("options", None),
    ("options.copy()", None),
    ("make()()", None),
])
def test_override_kinds_are_read_only_from_rclpy_options_written_in_the_call(tmp_path, options, kinds):
    write(tmp_path, "demo/node.py", OVERRIDE_KINDS.format(options=options))
    endpoint, = scan(tmp_path).endpoints
    assert endpoint.override_reason == "runtime QoS override enabled on publisher demo/node.py:12"
    assert endpoint.override_kinds == (None if kinds is None else frozenset(kinds))
    assert "override_kinds" not in endpoint.to_dict() and "override_kinds" not in repr(endpoint)


def test_options_none_sets_no_override(tmp_path):
    write(tmp_path, "demo/node.py", OVERRIDE_KINDS.format(options="None"))
    endpoint, = scan(tmp_path).endpoints
    assert (endpoint.override_reason, endpoint.override_kinds) == (None, None)


SYNTAX = """
import os, sys as system
from rclpy.qos import qos_profile_sensor_data as sensor, QoSProfile
from . import local
@decorator(lambda x, *, y=1: (x, y))
class Talker(Base, metaclass=Meta):
    field: int = 3
    async def run(self, /, a, *args, b=[z for z in range(3) if z], **kwargs):
        global counter
        async with self.lock as held, other:
            total = await self.read() if a else {k: v for k, v in b}
        try:
            del total[1:2], held.x
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"{exc!r:>{a}}") from exc
        finally:
            (walrus := a @ b), a < b <= 3, not a, a and b, -a
        match a:
            case {"k": [1, *rest], **others} | Point(x=0) if rest:
                yield from rest
            case _:
                return
"""


@pytest.mark.parametrize("source", [SYNTAX, SCRIPT.read_text(encoding="utf-8")], ids=["syntax", "qos_audit.py"])
def test_one_traversal_gives_the_parents_and_children_that_ast_gives(source):
    extractor = qos_audit.PythonExtractor("node.py", source)
    nodes = list(ast.walk(extractor.tree))
    leaves = (ast.Name, ast.Constant)  # all a name has below it is its context
    assert all(qos_audit._children(node) == ([] if isinstance(node, leaves) else list(ast.iter_child_nodes(node)))
               for node in nodes)
    parents = {id(child): parent for parent in nodes if not isinstance(parent, leaves)
               for child in ast.iter_child_nodes(parent)}
    assert extractor._parents == parents


class TestAFileIsNotGoneThroughAgainForEachName:
    """A file with several hundred profile variables used up the time of the workspace check."""

    @staticmethod
    def visits(monkeypatch, tmp_path, body: str) -> float:
        """How many times scan() looks at what is below a node, for each node of the file."""
        path = write(tmp_path, "node.py", body, header=PY_HEADER)
        nodes, seen = sum(1 for _ in ast.walk(ast.parse(path.read_text(encoding="utf-8")))), []
        with monkeypatch.context() as patch:
            for owner, name in ((qos_audit.ast, "iter_child_nodes"), (qos_audit, "_children")):
                patch.setattr(owner, name, lambda node, real=getattr(owner, name): seen.append(1) or real(node))
            report = scan(tmp_path)
        assert [pair["compatibility"] for pair in report.pairs] == [INCOMPATIBLE] * (len(report.endpoints) // 2)
        return len(seen) / nodes

    @staticmethod
    def module_profiles(count: int) -> str:
        profiles = "".join(f"PUB{k} = {explicit('BEST_EFFORT')}\nSUB{k} = {explicit()}\n" for k in range(count))
        return profiles + "def setup(node):\n" + "".join(
            f"    node.create_publisher(String, '/t{k}', PUB{k})\n"
            f"    node.create_subscription(String, '/t{k}', print, SUB{k})\n" for k in range(count))

    @staticmethod
    def changed_profiles(count: int) -> str:
        return "def setup(node):\n" + "".join(
            f"    pub{k} = {explicit()}\n    pub{k}.reliability = ReliabilityPolicy.BEST_EFFORT\n"
            f"    node.create_publisher(String, '/t{k}', pub{k})\n"
            f"    node.create_subscription(String, '/t{k}', print, {explicit()})\n" for k in range(count))

    @staticmethod
    def shared_profile(count: int) -> str:
        return f"PUB = {explicit('BEST_EFFORT')}\nSUB = {explicit()}\ndef setup(node):\n" + "".join(
            f"    node.create_publisher(String, '/t{k}', PUB)\n"
            f"    node.create_subscription(String, '/t{k}', print, SUB)\n" for k in range(count))

    @pytest.mark.parametrize("body, most", [
        ("module_profiles", 2), ("changed_profiles", 3), ("shared_profile", 2)])
    def test_the_nodes_visited_do_not_grow_with_the_names(self, monkeypatch, tmp_path, body, most):
        few, many = (self.visits(monkeypatch, tmp_path, getattr(self, body)(count)) for count in (4, 80))
        assert many <= few + 0.1 and many <= most, (few, many)

    def test_the_statements_of_a_body_are_numbered_once(self, tmp_path, monkeypatch):
        write(tmp_path, "node.py", "def setup(node):\n    qos = QoSProfile(depth=1)\n"
              "    qos.reliability = ReliabilityPolicy.BEST_EFFORT\n"
              + "".join(f"    node.create_publisher(String, '/t{k}', qos)\n" for k in range(50)), header=PY_HEADER)
        numbered, real = [], enumerate
        monkeypatch.setattr(qos_audit, "enumerate", lambda items: numbered.append(items) or real(items), raising=False)
        assert {endpoint.qos.reliability for endpoint in scan(tmp_path).endpoints} == {qos_audit.BEST_EFFORT}
        assert len([items for items in numbered if items and isinstance(items[0], ast.stmt)]) <= 2

    def test_the_reads_of_one_function_at_a_time_are_kept(self):
        # Whether an alias of a shared profile is changed is asked of every function, all of them at once.
        depth = 12
        source = PY_HEADER + "".join(
            "    " * k + f"def f{k}(node):\n" + "    " * (k + 1) + f"a{k} = qos_profile_sensor_data\n"
            for k in range(depth))
        source += "    " * depth + "node.create_publisher(String, '/t', qos_profile_sensor_data)\n"
        extractor = qos_audit.PythonExtractor("node.py", source)
        kept, real = [], extractor._reads
        extractor._reads = lambda root: (real(root), kept.append(len(extractor._reads_below)))[0]
        assert len(extractor.run()) == 1 and len(kept) == depth and max(kept) == 2

    @pytest.mark.parametrize("order", [1, -1], ids=["rclpy first", "rclpy last"])
    def test_one_name_imported_from_two_modules_is_not_resolved(self, tmp_path, order):
        imports = [f"from {module} import qos_profile_sensor_data as sensor\n" for module in (
            "rclpy.qos", "my_robot.qos")][::order]
        write(tmp_path, "node.py", "".join(imports) + "def setup(node):\n"
              "    node.create_publisher(String, '/t', sensor)\n", header=PY_HEADER)
        endpoint, = scan(tmp_path).endpoints
        assert endpoint.qos is None and "name 'sensor' is reassigned" in endpoint.reasons[0]

    def test_two_endpoints_of_one_line_keep_their_order(self, tmp_path):
        write(tmp_path, "node.py", "def setup(node):\n    node.create_publisher(String, '/b', 1), "
                                   "node.create_publisher(String, '/a', 1)\n"
                                   "    return [node.create_publisher(String, '/d', node.create_publisher("
                                   "String, '/c', 1))]\n", header=PY_HEADER)
        assert [endpoint.topic for endpoint in scan(tmp_path).endpoints] == ["/a", "/b", "/d", "/c"]

    def test_the_reads_of_a_function_are_let_go_after_it(self):
        body = "".join("    " * depth + f"def f{depth}(node):\n" for depth in range(12))
        source = PY_HEADER + body + "    " * 12 + f"qos = {explicit()}\n" + "    " * 12 + (
            "node.create_publisher(String, '/t', qos)\n")
        extractor = qos_audit.PythonExtractor("node.py", source)
        assert len(extractor.run()) == 1 and list(extractor._reads_below) == [id(extractor.tree)]

    def test_a_name_used_in_several_functions_is_judged_in_each(self, tmp_path):
        # Reads are collected for each function: a change in one says nothing about the other.
        body = "".join(f"def setup{k}(node):\n    qos = {explicit()}\n{change}"
                       f"    node.create_publisher(String, '/t{k}', qos)\n"
                       for k, change in enumerate(("", "    qos.reliability = ReliabilityPolicy.BEST_EFFORT\n",
                                                   "    change(qos)\n")))
        write(tmp_path, "node.py", body, header=PY_HEADER)
        plain, changed, passed_on = scan(tmp_path).endpoints
        assert (plain.qos.reliability, changed.qos.reliability) == (qos_audit.RELIABLE, qos_audit.BEST_EFFORT)
        assert passed_on.qos is None and "passed to another call" in passed_on.reasons[0]


class TestPairsThatACallerAsksFor:
    """The workspace check reports only the incompatible pairs: a topic with hundreds of nodes has many others."""

    BODY = ("def setup(node, unknown):\n"
            + "".join(f"    node.create_publisher(String, '/t', {qos})\n" for qos in (
                explicit(), explicit("BEST_EFFORT"), "unknown", "qos_profile_system_default"))
            + f"    node.create_publisher(Image, '/t', {explicit('BEST_EFFORT')})\n"
            + "".join(f"    node.create_subscription({kind}, '/t', print, {qos})\n" for kind, qos in (
                ("String", explicit()), ("Image", explicit()), ("String", explicit("BEST_EFFORT")),
                ("String", explicit("RELIABLE", "TRANSIENT_LOCAL")), ("LaserScan", explicit())))
            + "    node.create_publisher(String, '/o', 1, qos_overriding_options=unknown)\n"
            + f"    node.create_subscription(String, '/o', print, {explicit()})\n"
            + "    node.create_publisher(String, '/alone', 1)\n    node.create_publisher(String, unknown, 1)\n")

    @pytest.mark.parametrize("kept", [INCOMPATIBLE, COMPATIBLE, INDETERMINATE])
    def test_every_pair_is_judged_and_the_rest_of_the_report_is_whole(self, tmp_path, kept):
        write(tmp_path, "node.py", self.BODY, header=PY_HEADER)
        whole, part = scan(tmp_path), qos_audit.scan(tmp_path, pairs_kept=kept)
        expected = [pair for pair in whole.pairs if pair["compatibility"] == kept]
        assert part.pairs == expected and 0 < len(expected) < len(whole.pairs)
        for name in ("endpoints", "unpaired", "unresolved", "type_conflicts", "multi_type_topics", "skipped",
                     "scanned_files", "cut_short"):
            assert getattr(part, name) == getattr(whole, name), name

    @pytest.mark.parametrize("use", [
        qos_audit.AuditReport.counts, lambda report: report.exit_code(False), lambda report: report.exit_code(True),
        lambda report: qos_audit.report_to_dict(report, False), lambda report: qos_audit.print_report(report, False)],
        ids=["counts", "exit code", "strict exit code", "json", "text"])
    def test_such_a_report_is_not_taken_for_the_whole_one(self, tmp_path, capsys, use):
        write(tmp_path, "node.py", self.BODY, header=PY_HEADER)
        use(scan(tmp_path))
        capsys.readouterr()
        with pytest.raises(ValueError, match=f"only the {INCOMPATIBLE} pairs"):
            use(qos_audit.scan(tmp_path, pairs_kept=INCOMPATIBLE))
        assert capsys.readouterr().out == ""

    def test_the_time_limit_holds_for_pairs_that_are_not_kept(self, tmp_path, monkeypatch):
        write(tmp_path, "node.py", "def setup(node):\n"
              + f"    node.create_publisher(String, '/t', {explicit()})\n" * 20
              + f"    node.create_subscription(String, '/t', print, {explicit()})\n" * 20, header=PY_HEADER)
        judged, real = [], qos_audit._pair
        monkeypatch.setattr(qos_audit, "_pair", lambda *args: judged.append(1) or real(*args))
        monkeypatch.setattr(qos_audit, "_expired", lambda deadline: len(judged) > 100)
        report = qos_audit.scan(tmp_path, pairs_kept=INCOMPATIBLE)
        assert report.cut_short and len(judged) == 127 and report.pairs == []

    def test_a_publisher_is_held_against_the_subscriptions_of_its_type(self, tmp_path, monkeypatch):
        body = "from my_msgs import msg\ndef setup(node):\n" + "".join(
            f"    node.create_publisher(msg.T{k}, '/t', 1)\n    node.create_subscription(msg.T{k}, '/t', print, 1)\n"
            for k in range(60))
        write(tmp_path, "node.py", body, header=PY_HEADER)
        looks = []
        monkeypatch.setattr(qos_audit, "_expired", lambda deadline: looks.append(1) and False)
        assert len(scan(tmp_path).pairs) == 60
        assert len(looks) < 10  # it looks at the clock once for 64 comparisons: 3600 would be 56 times


# ---------------------------------------------------------------------------
# Names are read where Python reads them
# ---------------------------------------------------------------------------

NAMES_HEADER = """\
import rclpy
import rclpy.qos
from rclpy.qos import QoSPresetProfiles, QoSProfile, ReliabilityPolicy as R, qos_profile_sensor_data
from std_msgs.msg import Int32, String
"""


class FakeProfile:
    """rclpy's QoSProfile as far as these programs use it."""

    def __init__(self, depth=10, reliability="RELIABLE", history="KEEP_LAST", liveliness="SYSTEM_DEFAULT"):
        self.depth, self.reliability, self.history, self.liveliness = depth, reliability, history, liveliness


class FakeNode:
    """Keeps what each publisher call of a program is really given, by line."""

    def __init__(self):
        self.given = {}

    def create_publisher(self, msg_type, topic, qos_profile, **_options):
        depth, reliability = (qos_profile, "RELIABLE") if isinstance(qos_profile, int) else (
            qos_profile.depth, qos_profile.reliability)
        self.given.setdefault(sys._getframe(1).f_lineno, set()).add(
            (msg_type.__name__, topic, depth, reliability.lower()))


def fake_modules() -> dict:
    """Modules that stand in for ROS 2, so that a program of this file runs anywhere."""
    def module(name, **members):
        made = types.ModuleType(name)
        vars(made).update(members)
        return made

    sensor_data = FakeProfile(5, "BEST_EFFORT")
    policy = types.SimpleNamespace(RELIABLE="RELIABLE", BEST_EFFORT="BEST_EFFORT")
    names = dict(QoSProfile=FakeProfile, ReliabilityPolicy=policy, QoSReliabilityPolicy=policy,
                 LivelinessPolicy=types.SimpleNamespace(AUTOMATIC="AUTOMATIC"),
                 qos_profile_sensor_data=sensor_data, qos_profile_system_default=FakeProfile(1, "SYSTEM_DEFAULT"),
                 QoSPresetProfiles=types.SimpleNamespace(SENSOR_DATA=types.SimpleNamespace(value=sensor_data)))
    qos = module("rclpy.qos", **names)
    msg = module("std_msgs.msg", String=type("String", (), {}), Int32=type("Int32", (), {}))
    # A module of the user's own with the names of rclpy and other values.
    own_names = dict(names, qos_profile_sensor_data=FakeProfile(7, "RELIABLE"),
                     QoSPresetProfiles=types.SimpleNamespace(
                         SENSOR_DATA=types.SimpleNamespace(value=FakeProfile(7, "RELIABLE"))),
                     QoSProfile=lambda **_given: FakeProfile(7, "RELIABLE"),
                     ReliabilityPolicy=types.SimpleNamespace(RELIABLE="BEST_EFFORT", BEST_EFFORT="RELIABLE"))
    node = module("rclpy.node", Node=FakeNode)
    return {"rclpy": module("rclpy", qos=qos, node=node, __path__=[]), "rclpy.qos": qos, "rclpy.node": node,
            "std_msgs": module("std_msgs", msg=msg, __path__=[]), "std_msgs.msg": msg,
            "vendor": module("vendor", qos=module("vendor.qos", **own_names), **own_names)}


def audited_and_run(tmp_path, monkeypatch, body: str, header: str = NAMES_HEADER) -> tuple:
    """(the publishers the audit reads in a program, what Python really gives to each of them).

    The program is written in this file. Its run(node), when it has one, is
    called after the module body.
    """
    path = write(tmp_path, "program.py", body, header)
    publishers = [endpoint for endpoint in scan(path).endpoints if endpoint.kind == "publisher"]
    for name, module in fake_modules().items():
        monkeypatch.setitem(sys.modules, name, module)
    node = FakeNode()
    program = {"node": node, "adapter": sys.modules["vendor"], "__name__": "program"}
    exec(compile(path.read_text(encoding="utf-8"), str(path), "exec"), program)
    if "run" in program:
        program["run"](node)
    assert publishers and {endpoint.line for endpoint in publishers} == set(node.given)
    return publishers, node.given


def check_against_python(tmp_path, monkeypatch, body: str, certain: bool, header: str = NAMES_HEADER) -> None:
    """Whatever the audit states has to be what Python uses, and it has to state it when *certain*."""
    publishers, given = audited_and_run(tmp_path, monkeypatch, body, header)
    for endpoint in publishers:
        used = given[endpoint.line]
        if endpoint.msg_type is not None:
            assert {f"std_msgs/msg/{msg_type}" for msg_type, *_ in used} == {endpoint.msg_type}
        if endpoint.topic is not None:
            assert {topic for _type, topic, *_ in used} == {endpoint.topic}
        if endpoint.qos is not None:
            assert {(depth, reliability) for *_, depth, reliability in used} == {
                (endpoint.qos.depth, endpoint.qos.reliability)}
    assert [endpoint.reasons == [] for endpoint in publishers] == [certain] * len(publishers), [
        endpoint.reasons for endpoint in publishers]


# A value made in the module is used where its inner names mean something else.
VALUES_OF_ANOTHER_SCOPE = {
    "policy": """
        policy = R.BEST_EFFORT
        Q = QoSProfile(depth=10, reliability=policy)
        def run(node):
            policy = R.RELIABLE
            node.create_publisher(String, '/demo', Q)
        """,
    "policy, the other way round": """
        policy = R.RELIABLE
        Q = QoSProfile(depth=10, reliability=policy)
        def run(node):
            policy = R.BEST_EFFORT
            node.create_publisher(String, '/demo', Q)
        """,
    "profile over several lines": """
        policy = R.BEST_EFFORT
        Q = QoSProfile(
            depth=10,
            reliability=policy,
        )
        def run(node):
            policy = R.RELIABLE
            node.create_publisher(String, '/demo', Q)
        """,
    "topic": """
        channel = '/demo'
        TOPIC = channel
        def run(node):
            channel = '/other'
            node.create_publisher(String, TOPIC, 10)
        """,
    "chain of three topics": """
        a = '/demo'
        b = a
        c = b
        def run(node):
            a = '/one'
            b = '/two'
            node.create_publisher(String, c, 10)
        """,
    "depth": """
        depth = 3
        Q = QoSProfile(depth=depth)
        def run(node):
            depth = 4
            node.create_publisher(String, '/demo', Q)
        """,
    "integer QoS": """
        depth = 3
        Q = depth
        def run(node):
            depth = 4
            node.create_publisher(String, '/demo', Q)
        """,
    "method": """
        policy = R.BEST_EFFORT
        Q = QoSProfile(depth=10, reliability=policy)
        class Talker:
            def start(self, node):
                policy = R.RELIABLE
                node.create_publisher(String, '/demo', Q)
        def run(node):
            Talker().start(node)
        """,
    "async function": """
        policy = R.BEST_EFFORT
        Q = QoSProfile(depth=10, reliability=policy)
        async def start(node):
            policy = R.RELIABLE
            node.create_publisher(String, '/demo', Q)
        def run(node):
            try:
                start(node).send(None)
            except StopIteration:
                pass
        """,
    "class body": """
        policy = R.BEST_EFFORT
        Q = QoSProfile(depth=10, reliability=policy)
        class Talker:
            policy = R.RELIABLE
            node.create_publisher(String, '/demo', Q)
        """,
    "local import of another profile": """
        Q = qos_profile_sensor_data
        def run(node):
            from vendor import qos_profile_sensor_data
            node.create_publisher(String, '/demo', Q)
        """,
    "local import of another enum": """
        Q = QoSProfile(depth=10, reliability=R.BEST_EFFORT)
        def run(node):
            from vendor import ReliabilityPolicy as R
            node.create_publisher(String, '/demo', Q)
        """,
    "local import of another class": """
        Q = QoSProfile(depth=10, reliability=R.BEST_EFFORT)
        def run(node):
            from vendor import QoSProfile
            node.create_publisher(String, '/demo', Q)
        """,
    "local import of another enum, and a module policy": """
        policy = R.BEST_EFFORT
        def run(node):
            from vendor import ReliabilityPolicy as R
            Q = QoSProfile(depth=10, reliability=policy)
            node.create_publisher(String, '/demo', Q)
        """,
    "attribute set to a module name": """
        p = R.BEST_EFFORT
        q = p
        def run(node):
            p = R.RELIABLE
            Q = QoSProfile(depth=10)
            Q.reliability = q
            node.create_publisher(String, '/demo', Q)
        """,
    "depth set to a module name": """
        p = 3
        q = p
        def run(node):
            p = 4
            Q = QoSProfile(depth=10)
            Q.depth = q
            node.create_publisher(String, '/demo', Q)
        """,
    "parameter of the caller": """
        policy = R.BEST_EFFORT
        Q = QoSProfile(depth=10, reliability=policy)
        def start(node, policy, R, QoSProfile):
            node.create_publisher(String, '/demo', Q)
        def run(node):
            start(node, 1, 2, 3)
        """,
    "loop variable of the caller": """
        policy = R.BEST_EFFORT
        Q = QoSProfile(depth=10, reliability=policy)
        def run(node):
            for policy in (R.RELIABLE,):
                node.create_publisher(String, '/demo', Q)
        """,
    "import between the function and the value": """
        def run(node):
            node.create_publisher(String, '/demo', Q)
        from rclpy.qos import ReliabilityPolicy as Late
        Q = QoSProfile(depth=10, reliability=Late.BEST_EFFORT)
        """,
    "enum class from a try, and a local of that name": """
        try:
            from rclpy.qos import ReliabilityPolicy as Known
        except ImportError:
            from rclpy.qos import QoSReliabilityPolicy as Known
        Q = QoSProfile(depth=10, reliability=Known.BEST_EFFORT)
        def run(node):
            Known = 1
            node.create_publisher(String, '/demo', Q)
        """,
    "value assigned earlier on the line": """
        def run(node):
            topic = '/demo'; node.create_publisher(String, topic, 10)
        """,
    "call in the default value of a function that has the name": """
        topic = '/demo'
        def run(node):
            def helper(topic, made=node.create_publisher(String, topic, 10)):
                pass
        """,
    "module constant in a nested function": """
        TOPIC = '/demo'
        def run(node):
            def inner():
                node.create_publisher(String, TOPIC, 10)
            inner()
        """,
}

# What was read correctly before has to stay certain.
VALUES_THAT_STAY = {
    "no local name": """
        policy = R.BEST_EFFORT
        Q = QoSProfile(depth=10, reliability=policy)
        def run(node):
            node.create_publisher(String, '/demo', Q)
        """,
    "local profile from a module policy": """
        policy = R.BEST_EFFORT
        def run(node):
            Q = QoSProfile(depth=10, reliability=policy)
            node.create_publisher(String, '/demo', Q)
        """,
    "local chain": """
        def run(node):
            policy = R.BEST_EFFORT
            chosen = policy
            Q = QoSProfile(depth=10, reliability=chosen)
            node.create_publisher(String, '/demo', Q)
        """,
    "constants below the function": """
        def run(node):
            node.create_publisher(String, TOPIC, Q)
        TOPIC = '/demo'
        policy = R.BEST_EFFORT
        Q = QoSProfile(depth=10, reliability=policy)
        """,
    "two assignments of one line in the module": """
        policy = R.BEST_EFFORT; Q = QoSProfile(depth=10, reliability=policy)
        def run(node):
            node.create_publisher(String, '/demo', Q)
        """,
    "two assignments of one line in a function": """
        def run(node):
            policy = R.BEST_EFFORT; Q = QoSProfile(depth=10, reliability=policy)
            node.create_publisher(String, '/demo', Q)
        """,
    "import and use on one line": """
        from rclpy.qos import ReliabilityPolicy as Mine; Q = QoSProfile(depth=10, reliability=Mine.BEST_EFFORT)
        def run(node):
            node.create_publisher(String, '/demo', Q)
        """,
    "attribute changed by a plain statement": """
        def run(node):
            Q = QoSProfile(depth=10)
            Q.reliability = R.BEST_EFFORT
            node.create_publisher(String, '/demo', Q)
        """,
    "attribute values made after the profile": """
        def run(node):
            Q = QoSProfile(depth=10)
            chosen = R.BEST_EFFORT
            depth = 3
            Q.reliability = chosen
            Q.depth = depth
            node.create_publisher(String, '/demo', Q)
        """,
    "alias of a shared profile": """
        Q = qos_profile_sensor_data
        def run(node):
            node.create_publisher(String, '/demo', Q)
        """,
    "enum class from a try": """
        try:
            from rclpy.qos import ReliabilityPolicy as Known
        except ImportError:
            from rclpy.qos import QoSReliabilityPolicy as Known
        Q = QoSProfile(depth=10, reliability=Known.BEST_EFFORT)
        def run(node):
            node.create_publisher(String, '/demo', Q)
        """,
}

# Python has a value here that this reading does not follow. Another one must not take its place.
VALUES_NOT_FOLLOWED = {
    "later class value on a line of its own": """
        policy = R.BEST_EFFORT
        class Talker:
            Q = QoSProfile(depth=10, reliability=policy)
            policy = R.RELIABLE
            node.create_publisher(String, '/demo', Q)
        """,
    "later class value on the same line": """
        policy = R.BEST_EFFORT
        class Talker:
            Q = QoSProfile(depth=1, reliability=policy); policy = R.RELIABLE
            node.create_publisher(String, '/demo', Q)
        """,
    "later class topic on the same line": """
        p = '/demo'
        class Talker:
            t = p; p = '/other'
            node.create_publisher(String, t, 10)
        """,
    "closure": """
        def run(node):
            topic = '/demo'
            def inner():
                node.create_publisher(String, topic, 10)
            inner()
        """,
    "closure that hides a module constant": """
        topic = '/other'
        def run(node, topic='/demo'):
            def inner():
                node.create_publisher(String, topic, 10)
            inner()
        """,
    "comprehension variable": """
        topic = '/other'
        def run(node):
            [node.create_publisher(String, topic, 10) for topic in ['/demo']]
        """,
    # What stands in the header of a nested function or class is evaluated around it.
    "walrus in a default value": """
        def run(node):
            topic = '/other'
            def helper(first, *, second=(topic := '/demo')):
                pass
            node.create_publisher(String, topic, 10)
        """,
    "walrus in the default value of a lambda": """
        topic = '/other'
        helper = lambda first=(topic := '/demo'): first
        node.create_publisher(String, topic, 10)
        """,
    "walrus in a decorator": """
        def run(node):
            topic = '/other'
            @[topic := '/demo', staticmethod][1]
            def helper():
                pass
            node.create_publisher(String, topic, 10)
        """,
    "walrus in the bases of a class": """
        def run(node):
            topic = '/other'
            class Helper(*[object, topic := '/demo'][:1], metaclass=type):
                pass
            node.create_publisher(String, topic, 10)
        """,
}

# A comprehension or a lambda in a class body does not see the names of the class.
CLASS_BODY_SCOPES = {
    "comprehension": """
        topic = '/demo'
        class Talker:
            topic = '/other'
            made = [node.create_publisher(String, topic, 10) for _ in range(1)]
        """,
    "nested comprehension": """
        topic = '/demo'
        class Talker:
            topic = '/other'
            made = {i: [node.create_publisher(String, topic, 10) for _ in range(1)] for i in range(1)}
        """,
    "generator": """
        topic = '/demo'
        class Talker:
            topic = '/other'
            made = list(node.create_publisher(String, topic, 10) for _ in range(1))
        """,
    "lambda": """
        topic = '/demo'
        class Talker:
            topic = '/other'
            make = lambda: node.create_publisher(String, topic, 10)
            make()
        """,
    "the first iterable is read in the class": """
        topic = '/other'
        class Talker:
            topic = '/demo'
            made = [each for each in (node.create_publisher(String, topic, 10),)]
        """,
}


@pytest.mark.parametrize("body", [pytest.param(body, id=f"{group}: {label}") for group, cases in (
    ("another scope", VALUES_OF_ANOTHER_SCOPE), ("unchanged", VALUES_THAT_STAY), ("class body", CLASS_BODY_SCOPES),
) for label, body in cases.items()])
def test_a_value_is_read_with_the_names_of_the_place_it_was_made(tmp_path, monkeypatch, body):
    check_against_python(tmp_path, monkeypatch, body, certain=True)


@pytest.mark.parametrize("body", VALUES_NOT_FOLLOWED.values(), ids=VALUES_NOT_FOLLOWED)
def test_a_name_that_is_not_followed_gets_no_other_value(tmp_path, monkeypatch, body):
    check_against_python(tmp_path, monkeypatch, body, certain=False)


# Where a class body reads its own names: (the lines of the class, whether Python takes the names of the class).
CALLS_IN_A_CLASS_BODY = {
    "default value": ("def make(self, pub={call}): pass", True),
    "keyword-only default value": ("def make(self, *, pub={call}): pass", True),
    "default value of an async method": ("async def make(self, pub={call}): pass", True),
    "default value below a condition": ("if True:\n        def make(self, pub={call}): pass", True),
    "decorator": ("@[{call}, staticmethod][1]\n    def make(): pass", True),
    "default value of a lambda": ("make = lambda pub={call}: pub", True),
    "first iterable in a default value": ("def make(self, pub=[each for each in ({call},)]): pass", True),
    "statement": ("pub = {call}", True),
    "comprehension in a default value": ("def make(self, pub=[{call} for _ in range(1)]): pass", False),
    "method": ("def make(self): return {call}\n    make(None)", False),
    "body of a lambda": ("make = lambda: {call}\n    make()", False),
}
PLACES_OF_A_CLASS = {
    "module": "{}",
    "class": "class Outer:\n{}",
    "function": "def build():\n{}\nbuild()\n",
}


@pytest.mark.parametrize("place", PLACES_OF_A_CLASS)
@pytest.mark.parametrize("case", CALLS_IN_A_CLASS_BODY)
def test_a_default_value_or_decorator_is_read_with_the_names_of_the_class(tmp_path, monkeypatch, case, place):
    lines, of_the_class = CALLS_IN_A_CLASS_BODY[case]
    profile = "QoSProfile(depth=10, reliability=P, liveliness=LivelinessPolicy.AUTOMATIC)"
    call = f"node.create_publisher(String, TOPIC, {profile})"
    driver = "class Driver:\n    TOPIC = {!r}\n    P = R.{}\n    "
    for ours, others, code in ((("/demo", "BEST_EFFORT"), ("/other", "RELIABLE"), 1),
                               (("/demo", "RELIABLE"), ("/demo", "BEST_EFFORT"), 0)):
        module, inside = (others, ours) if of_the_class else (ours, others)
        body = "TOPIC = {!r}\nP = R.{}\n".format(*module) + PLACES_OF_A_CLASS[place].format(
            textwrap.indent(driver.format(*inside) + lines.format(call=call), "" if place == "module" else "    "))
        folder = tmp_path / str(code)
        header = NAMES_HEADER + "from rclpy.qos import LivelinessPolicy\n"
        check_against_python(folder, monkeypatch, body, certain=True, header=header)
        write(folder, "listener.py", "def run(node):\n    node.create_subscription(String, '/demo', print, "
              + profile.replace("P,", "R.RELIABLE,") + ")\n", header)
        assert audit(folder)[0] == audit(folder, "--strict")[0] == code


# The names a pattern binds are plain strings in the syntax tree.
PATTERNS = ['{"topic": topic}', "{**topic}", "[_, *topic]", "str() as topic", "[topic, _]",
            "SimpleNamespace(topic=topic)", '("/a" | "/demo") as topic', "topic"]


@pytest.mark.parametrize("pattern", PATTERNS)
@pytest.mark.parametrize("place", ["function", "module"])
def test_a_name_that_a_pattern_binds_loses_its_value(tmp_path, pattern, place):
    body = f"topic = '/other'\nmatch data:\n    case {pattern}:\n        pass\n"
    if place == "function":
        body = "def f(node, data):\n" + textwrap.indent(body, "    ") + "    "
    write(tmp_path, "node.py", f"from types import SimpleNamespace\n{NAMES_HEADER}{body}"
          f"node.create_publisher(String, topic, 10)\n")
    endpoint, = scan(tmp_path).endpoints
    assert (endpoint.topic, endpoint.reasons) == (None, ["dynamic topic"])
    assert audit(tmp_path)[0] == 0 and audit(tmp_path, "--strict")[0] == 1


MATCH = """
def f(node, data):
    match data:
        case {{"found": {name}}}:
            pass
    node.create_publisher({msg}, '/demo', {qos})
"""


@pytest.mark.parametrize("name,msg,qos,reason", [
    ("Q", "String", "Q", "'Q' is reassigned"),
    ("String", "String", "10", "message type"),
    ("R", "String", "QoSProfile(depth=1, reliability=R.BEST_EFFORT)", "reliability uses R.BEST_EFFORT"),
    ("QoSProfile", "String", "QoSProfile(depth=1)", "'QoSProfile'"),
    ("qos_profile_sensor_data", "String", "qos_profile_sensor_data", "'qos_profile_sensor_data' is reassigned"),
    ("rclpy", "String", "rclpy.qos.qos_profile_sensor_data", "'rclpy' in rclpy.qos"),
])
def test_a_pattern_can_replace_every_kind_of_name(tmp_path, name, msg, qos, reason):
    body = ("    Q = QoSProfile(depth=1)\n" if name == "Q" else "")
    text = MATCH.format(name=name, msg=msg, qos=qos).replace("    match", body + "    match", 1)
    write(tmp_path, "node.py", NAMES_HEADER + text)
    endpoint, = scan(tmp_path).endpoints
    assert len(endpoint.reasons) == 1 and reason in endpoint.reasons[0]


@pytest.mark.parametrize("case", ["case str() as other", "case topic.x", "case {'topic': _}"])
def test_a_pattern_that_binds_another_name_keeps_the_value(tmp_path, case):
    write(tmp_path, "node.py", f"""
def f(node, data):
    topic = '/demo'
    match data:
        {case}:
            pass
    node.create_publisher(String, topic, 10)

def g(data):
    match data:
        case topic:
            return topic
""", NAMES_HEADER)
    endpoint, = scan(tmp_path).endpoints
    assert (endpoint.topic, endpoint.reasons) == ("/demo", [])


@pytest.mark.parametrize("later", [
    "for topic in data:\n        pass", "match data:\n        case topic:\n            pass"], ids=["for", "match"])
def test_a_later_binding_counts_too(tmp_path, later):
    # Whether the use runs again after it is not followed, for a loop and a pattern alike.
    write(tmp_path, "node.py", f"def f(node, data):\n    topic = '/demo'\n"
          f"    node.create_publisher(String, topic, 10)\n    {later}\n", NAMES_HEADER)
    assert scan(tmp_path).endpoints[0].topic is None


if sys.version_info >= (3, 12):
    @pytest.mark.parametrize("body,certain", [
        ("def run(node):\n    def make[topic]():\n        node.create_publisher(String, topic, 10)\n"
         "    make()\n", False),
        ("class Make[topic]:\n    def start(self):\n        node.create_publisher(String, topic, 10)\n"
         "Make().start()\n", False),
        ("class Make[topic]:\n    class Inner:\n        node.create_publisher(String, topic, 10)\n", False),
        ("class Make[other]:\n    def start(self):\n        node.create_publisher(String, topic, 10)\n"
         "Make().start()\n", True),
        ("def run(node):\n    def make[topic]():\n        pass\n    node.create_publisher(String, topic, 10)\n", True),
    ])
    def test_a_type_parameter_hides_a_name(tmp_path, monkeypatch, body, certain):
        path = write(tmp_path, "program.py", "topic = '/demo'\n" + body, NAMES_HEADER)
        endpoint, = scan(path).endpoints
        assert endpoint.topic == ("/demo" if certain else None)


# One scope sets a name of another one through global or nonlocal.
REBOUND_ELSEWHERE = {
    "profile": """
        Q = QoSProfile(depth=10, reliability=R.RELIABLE)
        def switch():
            global Q
            Q = QoSProfile(depth=10, reliability=R.BEST_EFFORT)
        def run(node):
            switch()
            node.create_publisher(String, '/demo', Q)
        """,
    "topic": """
        TOPIC = '/other'
        def switch():
            global TOPIC
            TOPIC = '/demo'
        def run(node):
            switch()
            node.create_publisher(String, TOPIC, 10)
        """,
    "policy inside a profile": """
        policy = R.RELIABLE
        def switch():
            global policy
            policy = R.BEST_EFFORT
        def run(node):
            switch()
            q = QoSProfile(depth=10, reliability=policy)
            node.create_publisher(String, '/demo', q)
        """,
    "depth inside a profile": """
        depth = 1
        def switch():
            global depth
            depth = 2
        def run(node):
            switch()
            node.create_publisher(String, '/demo', QoSProfile(depth=depth))
        """,
    "message type": """
        def switch():
            global String
            from std_msgs.msg import Int32 as String
        def run(node):
            switch()
            node.create_publisher(String, '/demo', 10)
        """,
    "method": """
        TOPIC = '/other'
        class Switch:
            def __init__(self):
                global TOPIC
                TOPIC = '/demo'
        def run(node):
            Switch()
            node.create_publisher(String, TOPIC, 10)
        """,
    "class body": """
        TOPIC = '/other'
        class Switch:
            global TOPIC
            TOPIC = '/demo'
        def run(node):
            node.create_publisher(String, TOPIC, 10)
        """,
    "nested function": """
        TOPIC = '/other'
        def outer():
            def inner():
                global TOPIC
                TOPIC = '/demo'
            inner()
        def run(node):
            outer()
            node.create_publisher(String, TOPIC, 10)
        """,
    "the function that declares it": """
        TOPIC = '/other'
        def run(node):
            global TOPIC
            TOPIC = '/demo'
            node.create_publisher(String, TOPIC, 10)
        """,
    "nonlocal profile": """
        def run(node):
            q = QoSProfile(depth=10, reliability=R.RELIABLE)
            def switch():
                nonlocal q
                q = QoSProfile(depth=10, reliability=R.BEST_EFFORT)
            switch()
            node.create_publisher(String, '/demo', q)
        """,
    "nonlocal import": """
        def run(node):
            from vendor import QoSProfile as P
            from std_msgs.msg import Int32 as T
            def switch():
                nonlocal T
                from std_msgs.msg import String as T
            switch()
            node.create_publisher(T, '/demo', 10)
        """,
    "nonlocal two levels down": """
        def run(node):
            topic = '/other'
            def outer():
                def inner():
                    nonlocal topic
                    topic = '/demo'
                inner()
            outer()
            node.create_publisher(String, topic, 10)
        """,
    "two nonlocal declarations": """
        def run(node):
            topic = '/other'
            def outer():
                nonlocal topic
                def inner():
                    nonlocal topic
                    topic = '/demo'
                inner()
            outer()
            node.create_publisher(String, topic, 10)
        """,
    "nonlocal in a class body": """
        def run(node):
            topic = '/other'
            class Switch:
                nonlocal topic
                topic = '/demo'
            node.create_publisher(String, topic, 10)
        """,
    "nonlocal in a method": """
        def run(node):
            topic = '/other'
            class Switch:
                def __init__(self):
                    nonlocal topic
                    topic = '/demo'
            Switch()
            node.create_publisher(String, topic, 10)
        """,
}
# Every other statement that binds a name, with the topic it leaves in it.
GLOBAL_BINDINGS = {
    "for": "for T in ['/demo']:\n        pass",
    "with": "with nullcontext('/demo') as T:\n        pass",
    "walrus": "if (T := '/demo'):\n        pass",
    "walrus in a comprehension": "[(T := each) for each in ['/demo']]",
    "walrus in a default value": "def g(x=(T := '/demo')):\n        pass",
    "walrus in a decorator": "@(T := print)\n    def g():\n        pass",
    "walrus in the bases of a class": "class C(*[] if (T := '/demo') else []):\n        pass",
    "unpacking": "T, other = '/demo', 1",
    "starred unpacking": "*other, T = 1, '/demo'",
    "augmented": "T += 'x'",
    "def": "def T():\n        pass",
    "class": "class T:\n        pass",
    "import": "import types as T",
    "except": "try:\n        raise ValueError\n    except ValueError as T:\n        pass",
    "del": "del T",
    "match": "match '/demo':\n        case T:\n            pass",
    "match mapping": "match {}:\n        case {**T}:\n            pass",
    "match star": "match ['/demo']:\n        case [*T]:\n            pass",
}


@pytest.mark.parametrize("body", REBOUND_ELSEWHERE.values(), ids=REBOUND_ELSEWHERE)
def test_a_name_another_scope_rebinds_has_no_certain_value(tmp_path, monkeypatch, body):
    check_against_python(tmp_path, monkeypatch, body, certain=False)


@pytest.mark.parametrize("statement", GLOBAL_BINDINGS.values(), ids=GLOBAL_BINDINGS)
@pytest.mark.parametrize("kind", ["global", "nonlocal"])
def test_every_binding_of_a_declared_name_counts(tmp_path, kind, statement):
    switch = f"def switch():\n    {kind} T\n    {statement}\n"
    use = "node.create_publisher(String, T, 10)\n"
    body = "T = '/other'\n" + switch + (f"def run(node):\n    {use}" if kind == "global" else f"switch()\n{use}")
    if kind == "nonlocal":
        body = "def run(node):\n" + textwrap.indent(body, "    ")
    write(tmp_path, "node.py", "from contextlib import nullcontext\n" + NAMES_HEADER + body)
    endpoint, = scan(tmp_path).endpoints
    assert (endpoint.topic, endpoint.reasons) == (None, ["dynamic topic"])


NOT_REBOUND = {
    "global that only reads": """
        TOPIC = '/demo'
        def show():
            global TOPIC
            print(TOPIC)
        def run(node):
            global TOPIC
            node.create_publisher(String, TOPIC, 10)
        """,
    "nonlocal that only reads": """
        def run(node):
            topic = '/demo'
            def show():
                nonlocal topic
                return topic
            show()
            node.create_publisher(String, topic, 10)
        """,
    "local variable of another function": """
        Q = QoSProfile(depth=10, reliability=R.BEST_EFFORT)
        def other():
            Q = QoSProfile(depth=10, reliability=R.RELIABLE)
        def run(node):
            other()
            node.create_publisher(String, '/demo', Q)
        """,
    "nonlocal of a nearer function": """
        def run(node):
            topic = '/demo'
            def outer():
                topic = '/other'
                def inner():
                    nonlocal topic
                    topic = '/third'
                inner()
            outer()
            node.create_publisher(String, topic, 10)
        """,
    "nonlocal of a parameter of a nearer function": """
        def run(node):
            topic = '/demo'
            def outer(topic):
                def inner():
                    nonlocal topic
                    topic = '/third'
                inner()
            outer(1)
            node.create_publisher(String, topic, 10)
        """,
    "another constant is rebound": """
        TOPIC, OTHER = '/other', 1
        KEPT = '/demo'
        def switch():
            global TOPIC, KEPT
            TOPIC = '/third'
        def run(node):
            switch()
            node.create_publisher(String, KEPT, 10)
        """,
    "comprehension variable": """
        TOPIC = '/demo'
        def switch():
            global TOPIC
            return [1 for TOPIC in ('/a', '/b')]
        def run(node):
            switch()
            node.create_publisher(String, TOPIC, 10)
        """,
    "the same class of rclpy imported again": """
        def load():
            global R, QoSProfile
            from rclpy.qos import ReliabilityPolicy as R
            from rclpy.qos import QoSProfile
        def run(node):
            load()
            node.create_publisher(String, '/demo', QoSProfile(depth=10, reliability=R.BEST_EFFORT))
        """,
}


@pytest.mark.parametrize("body", NOT_REBOUND.values(), ids=NOT_REBOUND)
def test_a_name_that_is_only_declared_keeps_its_value(tmp_path, monkeypatch, body):
    check_against_python(tmp_path, monkeypatch, body, certain=True)


def test_a_comprehension_variable_is_not_the_declared_name(tmp_path, monkeypatch):
    check_against_python(tmp_path, monkeypatch, """
        TOPIC = '/other'
        def run(node):
            global TOPIC
            [node.create_publisher(String, TOPIC, 10) for TOPIC in ['/demo']]
        """, certain=False)


def test_the_message_type_that_another_function_imports_again_is_unresolved(tmp_path, monkeypatch):
    # The same class, but which import runs is only told apart for the names of rclpy.
    check_against_python(tmp_path, monkeypatch, """
        def load():
            global String
            from std_msgs.msg import String
        def run(node):
            load()
            node.create_publisher(String, '/demo', 10)
        """, certain=False)


# A shared profile gets a second name in one place and is changed through it in another.
SHARED_ALIASES = {
    "global": """
        def keep():
            global q
            q = qos_profile_sensor_data
        def tune():
            q.reliability = R.RELIABLE
        """,
    "global with setattr": """
        def keep():
            global q
            q = qos_profile_sensor_data
        def tune():
            setattr(q, 'reliability', R.RELIABLE)
        """,
    "global in a class body": """
        def keep():
            class Keeper:
                global q
                q = qos_profile_sensor_data
        def tune():
            q.reliability = R.RELIABLE
        """,
    "global of a preset": """
        def keep():
            global q
            q = QoSPresetProfiles.SENSOR_DATA.value
        def tune():
            q.depth = 99
        """,
    "nonlocal": """
        def change():
            q = None
            def keep():
                nonlocal q
                q = qos_profile_sensor_data
            keep()
            q.reliability = R.RELIABLE
        def keep():
            pass
        tune = change
        """,
    "nonlocal of a parameter": """
        def change(q):
            def keep():
                nonlocal q
                q = qos_profile_sensor_data
            keep()
            q.reliability = R.RELIABLE
        def keep():
            pass
        def tune():
            change(1)
        """,
    "nonlocal of an outer function": """
        def change():
            q = None
            def middle():
                def keep():
                    nonlocal q
                    q = qos_profile_sensor_data
                keep()
            middle()
            q.reliability = R.RELIABLE
        def keep():
            pass
        tune = change
        """,
    "class attribute through self": """
        class Keeper:
            q = qos_profile_sensor_data
            def tune(self):
                self.q.reliability = R.RELIABLE
        def keep():
            pass
        def tune():
            Keeper().tune()
        """,
    "class attribute through the class": """
        class Keeper:
            q: object = qos_profile_sensor_data
        def keep():
            pass
        def tune():
            Keeper.q.reliability = R.RELIABLE
        """,
    "class attribute through a subclass": """
        class Keeper:
            q = qos_profile_sensor_data
        class Child(Keeper):
            def tune(self):
                self.q.reliability = R.RELIABLE
        def keep():
            pass
        def tune():
            Child().tune()
        """,
    "attribute of a class in a function": """
        def keep():
            class Keeper:
                q = qos_profile_sensor_data
            Keeper.q.reliability = R.RELIABLE
        def tune():
            pass
        """,
    "class attribute given to a helper": """
        class Keeper:
            q = qos_profile_sensor_data
        def change(profile):
            profile.reliability = R.RELIABLE
        def keep():
            pass
        def tune():
            change(Keeper.q)
        """,
    "class attribute given to a variable that is changed": """
        class Keeper:
            q = qos_profile_sensor_data
        def keep():
            pass
        def tune():
            mine = Keeper.q
            mine.reliability = R.RELIABLE
        """,
    "class attribute given to another class": """
        class Keeper:
            q = qos_profile_sensor_data
        class Second:
            r = Keeper.q
        def keep():
            pass
        def tune():
            Second.r.reliability = R.RELIABLE
        """,
    "bare name in the class body": """
        class Keeper:
            q = qos_profile_sensor_data
            q.reliability = R.RELIABLE
        def keep():
            pass
        tune = keep
        """,
}
UNCHANGED_ALIASES = {
    "global that is read": """
        def keep():
            global q
            q = qos_profile_sensor_data
        def tune():
            print(q.depth)
        """,
    "global given to an endpoint": """
        def keep():
            global q
            q = qos_profile_sensor_data
        def tune():
            node.create_subscription(String, '/other', print, q)
        """,
    "class attribute that is read": """
        class Keeper:
            QOS = qos_profile_sensor_data
            def show(self):
                return self.QOS.depth
        def keep():
            Keeper().show()
        tune = keep
        """,
    "class attribute given to an endpoint": """
        class Keeper:
            QOS = qos_profile_sensor_data
            def start(self):
                node.create_subscription(String, '/other', print, self.QOS)
        def keep():
            Keeper().start()
        tune = keep
        """,
    "class attribute given to a variable for an endpoint": """
        class Keeper:
            QOS = qos_profile_sensor_data
            def start(self):
                qos = self.QOS
                node.create_subscription(String, '/other', print, qos)
        def keep():
            Keeper().start()
        tune = keep
        """,
    "attribute of another name is changed": """
        class Keeper:
            QOS = qos_profile_sensor_data
            own = QoSProfile(depth=1)
        def keep():
            Keeper.own.depth = 2
        tune = keep
        """,
}
SHARED_USE = """
def run(node):
    keep()
    tune()
    node.create_publisher(String, '/demo', qos_profile_sensor_data)
"""


@pytest.mark.parametrize("changes,certain", [
    *(pytest.param(body, False, id=f"changed: {label}") for label, body in SHARED_ALIASES.items()),
    *(pytest.param(body, True, id=f"unchanged: {label}") for label, body in UNCHANGED_ALIASES.items())])
def test_a_shared_profile_with_a_name_in_another_scope(tmp_path, monkeypatch, changes, certain):
    monkeypatch.setattr(FakeNode, "create_subscription", lambda *_args: None, raising=False)
    check_against_python(tmp_path, monkeypatch, textwrap.dedent(changes) + SHARED_USE, certain)


@pytest.mark.parametrize("module,body,certain", [
    ("rclpy.qos", "qos_profile_sensor_data.depth = 1", False),
    ("rclpy.qos", "QoSPresetProfiles.SENSOR_DATA.value.depth = 1", False),
    ("rclpy.qos", "print(qos_profile_sensor_data.depth)", True),
    ("rclpy.qos", "qos_profile_system_default.depth = 1", True),
    ("vendor", "qos_profile_sensor_data.depth = 1", True),
])
def test_a_shared_profile_changed_under_a_name_of_a_star_import(tmp_path, monkeypatch, module, body, certain):
    use = "node.create_publisher(String, '/demo', rclpy.qos.qos_profile_sensor_data)"
    check_against_python(tmp_path, monkeypatch, f"def run(node):\n    {body}\n    {use}\n", certain,
                         header=f"from {module} import *\nimport rclpy.qos\nfrom std_msgs.msg import String\n")


# `rclpy` is a name like any other: only an import makes it the package.
RCLPY_USES = ["rclpy.qos.qos_profile_sensor_data", "rclpy.qos.QoSPresetProfiles.SENSOR_DATA.value",
              "rclpy.qos.QoSProfile(depth=3)", "P(depth=3, reliability=rclpy.qos.ReliabilityPolicy.BEST_EFFORT)"]
OTHER_RCLPY = {
    "parameter": "def start(node, rclpy):\n    {use}\ndef run(node):\n    start(node, adapter)\n",
    "parameter after an import": "import rclpy.qos\ndef start(node, rclpy):\n    {use}\n"
                                 "def run(node):\n    start(node, adapter)\n",
    "keyword-only parameter": "import rclpy\ndef run(node, *, rclpy=adapter):\n    {use}\n",
    "lambda parameter": "import rclpy\nrun = lambda node, rclpy=adapter: {use}\n",
    "parameter of the function around it": "import rclpy\ndef run(node, rclpy=adapter):\n    def inner():\n"
                                           "        {use}\n    inner()\n",
    "local variable": "import rclpy\ndef run(node):\n    rclpy = adapter\n    {use}\n",
    "module variable": "rclpy = adapter\ndef run(node):\n    {use}\n",
    "import from another module": "from sys import modules as rclpy\nrclpy = adapter\ndef run(node):\n    {use}\n",
    "class": "class rclpy:\n    qos = adapter.qos\ndef run(node):\n    {use}\n",
    "loop variable": "import rclpy\ndef run(node):\n    for rclpy in [adapter]:\n        {use}\n",
    "with": "import rclpy\nfrom contextlib import nullcontext\ndef run(node):\n"
            "    with nullcontext(adapter) as rclpy:\n        {use}\n",
    "except": "import rclpy\nclass Error(Exception):\n    qos = adapter.qos\ndef run(node):\n    try:\n"
              "        raise Error\n    except Error as rclpy:\n        {use}\n",
    "walrus": "import rclpy\ndef run(node):\n    if (rclpy := adapter):\n        {use}\n",
    "global in another function": "import rclpy\ndef switch():\n    global rclpy\n    rclpy = adapter\n"
                                 "def run(node):\n    switch()\n    {use}\n",
    "match": "import rclpy\ndef run(node):\n    match adapter:\n        case rclpy:\n            {use}\n",
    "star import": "from vendor import *\nrclpy = adapter\ndef run(node):\n    {use}\n",
    "another fallback than None": "try:\n    import rclpy\n    raise ImportError\nexcept ImportError:\n"
                                  "    rclpy = adapter\ndef run(node):\n    {use}\n",
}
REAL_RCLPY = {
    "import": "import rclpy\ndef run(node):\n    {use}\n",
    "submodule": "import rclpy.qos\ndef run(node):\n    {use}\n",
    "two imports": "import rclpy\nimport rclpy.qos\ndef run(node):\n    {use}\n",
    "import in the function": "def run(node):\n    import rclpy\n    {use}\n",
    "import below the function": "def run(node):\n    {use}\nimport rclpy\n",
    "import under a condition below the function": "def run(node):\n    {use}\nif __name__:\n    import rclpy\n",
    "None when it is missing": "try:\n    import rclpy\nexcept ImportError:\n    rclpy = None\n"
                               "def run(node):\n    {use}\n",
    "annotated None": "try:\n    import rclpy\nexcept ImportError:\n    rclpy: object = None\n"
                      "def run(node):\n    {use}\n",
    "None in a tuple": "try:\n    import rclpy\n    from rclpy import qos\nexcept ImportError:\n"
                       "    rclpy, qos = None, object\ndef run(node):\n    {use}\n",
    "only annotated": "rclpy: object\ntry:\n    import rclpy\nexcept ImportError:\n    pass\n"
                      "def run(node):\n    {use}\n",
    "loaded by another function": "rclpy = None\ndef load():\n    global rclpy\n    import rclpy\n"
                                  "def unload():\n    global rclpy\n    rclpy = None\n"
                                  "def run(node):\n    load()\n    {use}\n",
    "loaded by the function itself": "def run(node):\n    global rclpy\n    import rclpy\n    {use}\n",
    "module profile and a parameter": "import rclpy\nQ = {value}\ndef run(node, rclpy=adapter):\n"
                                      "    node.create_publisher(String, '/demo', Q)\n",
    "alias": "import rclpy as rq\ndef run(node):\n    {use_rq}\n",
    "alias below the function": "def run(node):\n    {use_rq}\nimport rclpy as rq\n",
    "alias that is None when it is missing": "try:\n    import rclpy as rq\nexcept ImportError:\n    rq = None\n"
                                             "def run(node):\n    {use_rq}\n",
}
ONLY_MESSAGES = "from std_msgs.msg import String\nfrom rclpy.qos import QoSProfile as P\n"


@pytest.mark.parametrize("value", RCLPY_USES)
@pytest.mark.parametrize("body,certain", [
    *(pytest.param(body, False, id=f"other: {label}") for label, body in OTHER_RCLPY.items()),
    *(pytest.param(body, True, id=f"real: {label}") for label, body in REAL_RCLPY.items())])
def test_the_name_rclpy_is_the_package_only_through_an_import(tmp_path, monkeypatch, body, certain, value):
    use = f"node.create_publisher(String, '/demo', {value})"
    check_against_python(tmp_path, monkeypatch, body.format(use=use, use_rq=use.replace("rclpy", "rq"), value=value),
                         certain, header=ONLY_MESSAGES)


@pytest.mark.parametrize("imports,signature,reason", [
    ("", "node", "is not imported by name from rclpy"),
    ("from vendor import *\n", "node", "is not imported by name from rclpy"),
    ("from . import rclpy\n", "node", "is not imported by name from rclpy"),
    ("import vendor.rclpy as rclpy\n", "node", "vendor.rclpy.qos.qos_profile_sensor_data is not imported from rclpy"),
    ("import rclpy\n", "node, rclpy", "'rclpy' in rclpy.qos.qos_profile_sensor_data is a parameter, not an import"),
    ("import rclpy as rclpy\nrclpy = adapter\n", "node", "which import binds rclpy.qos"),
    ("class rclpy:\n    pass\n", "node", "'rclpy' in rclpy.qos.qos_profile_sensor_data is bound without an import"),
])
def test_why_rclpy_is_not_taken_for_the_package(tmp_path, imports, signature, reason):
    write(tmp_path, "node.py", ONLY_MESSAGES + imports + f"def run({signature}):\n"
          "    node.create_publisher(String, '/demo', rclpy.qos.qos_profile_sensor_data)\n")
    endpoint, = scan(tmp_path).endpoints
    assert endpoint.qos is None and len(endpoint.reasons) == 1 and reason in endpoint.reasons[0], endpoint.reasons


@pytest.mark.parametrize("options,kinds", [
    ("rclpy.qos_overriding_options.QoSOverridingOptions.with_default_policies()",
     {"HISTORY", "DEPTH", "RELIABILITY"}),
    ("Options([rclpy.qos.QoSPolicyKind.DURABILITY])", {"DURABILITY"}),
])
@pytest.mark.parametrize("signature", ["node", "node, rclpy"])
def test_the_override_kinds_of_another_rclpy_are_not_known(tmp_path, options, kinds, signature):
    write(tmp_path, "node.py", "import rclpy\n"
          "from rclpy.qos_overriding_options import QoSOverridingOptions as Options\n"
          f"from std_msgs.msg import String\ndef run({signature}):\n"
          f"    node.create_publisher(String, '/demo', 10, qos_overriding_options={options})\n")
    endpoint, = scan(tmp_path).endpoints
    assert endpoint.override_reason and endpoint.override_kinds == (kinds if signature == "node" else None)


class TestVerdictsFollowTheScopeOfAName:
    """The pairs, counts and exit codes that come of it."""

    SUB = "\ndef listen(node):\n    node.create_subscription(String, '/demo', print, {qos})\n"
    PROFILE = "QoSProfile(depth=10, reliability={}, liveliness=LivelinessPolicy.AUTOMATIC)"
    RELIABLE = PROFILE.format("R.RELIABLE")
    HEADER = NAMES_HEADER + "from rclpy.qos import LivelinessPolicy\n"
    LOCAL = """
def run(node):
    policy = R.{other}
    node.create_publisher(String, '/demo', Q)
"""

    @pytest.mark.parametrize("policy,other,key,code", [
        ("BEST_EFFORT", "RELIABLE", "confirmed_incompatible", 1),
        ("RELIABLE", "BEST_EFFORT", "confirmed_compatible", 0),
    ])
    def test_a_local_name_does_not_change_a_module_profile(self, tmp_path, capsys, policy, other, key, code):
        write(tmp_path, "node.py", f"policy = R.{policy}\nQ = {self.PROFILE.format('policy')}\n"
              + self.LOCAL.format(other=other) + self.SUB.format(qos=self.RELIABLE), self.HEADER)
        for arguments in ((), ("--strict",)):
            returned, data = audit(tmp_path, *arguments)
            assert returned == code and data["unresolved"] == []
            assert {name: data["summary"][name] for name in (
                "confirmed_compatible", "confirmed_incompatible", "unresolved_endpoints", "not_evaluated_pairs")} == {
                "confirmed_compatible": 0, "confirmed_incompatible": 0, "unresolved_endpoints": 0,
                "not_evaluated_pairs": 0, key: 1}
            pair, = pairs(data)
            assert (pair["publisher"], pair["subscription"]) == ("node.py:11", "node.py:14")
        assert qos_audit.main([str(tmp_path)]) == code
        assert ("INCOMPATIBLE RELIABILITY" in capsys.readouterr().out) == (code == 1)

    @pytest.mark.parametrize("before,after,rebind", [
        ("RELIABLE", "BEST_EFFORT", "switch()"), ("RELIABLE", "BEST_EFFORT", "pass"),
        ("BEST_EFFORT", "RELIABLE", "switch()")], ids=["called", "not called", "the other way round"])
    def test_a_rebound_profile_is_unresolved_in_every_output(self, tmp_path, capsys, before, after, rebind):
        write(tmp_path, "node.py", f"""
Q = {self.PROFILE.format("R." + before)}
def switch():
    global Q
    Q = {self.PROFILE.format("R." + after)}
def run(node):
    {rebind}
    node.create_publisher(String, '/demo', Q)
""" + self.SUB.format(qos=self.RELIABLE), self.HEADER)
        code, data = audit(tmp_path)
        summary = data["summary"]
        assert (code, summary["confirmed_compatible"], summary["confirmed_incompatible"]) == (0, 0, 0)
        assert (summary["unresolved_endpoints"], summary["not_evaluated_pairs"]) == (1, 1)
        endpoint, = data["unresolved"]
        assert endpoint["location"] == "node.py:13"
        assert endpoint["unresolved"] == ["QoS: name 'Q' is rebound through global or nonlocal"]
        assert audit(tmp_path, "--strict")[0] == 1
        assert qos_audit.main([str(tmp_path)]) == 0
        assert "is rebound through global or nonlocal" in capsys.readouterr().out


class TestManyDeclaredNames:
    """The names that other scopes rebind are collected once for a file."""

    @staticmethod
    def visits(source: str, monkeypatch) -> float:
        seen, real = [], qos_audit._children
        with monkeypatch.context() as patch:
            patch.setattr(qos_audit, "_children", lambda node: seen.append(1) or real(node))
            qos_audit.PythonExtractor("node.py", source).run()
        return len(seen) / sum(1 for _ in ast.walk(ast.parse(source)))

    @pytest.mark.parametrize("make", [
        lambda n: "T = 1\n" + "".join(f"def f{k}():\n    global T\n    T = {k}\n" for k in range(n)),
        lambda n: "def f():\n    T = 1\n" + "".join(
            f"    def f{k}():\n        nonlocal T\n        T = {k}\n" for k in range(n)),
        lambda n: "def f():\n    global " + ", ".join(f"T{k}" for k in range(n)) + "\n"
                  + "".join(f"    T{k} = {k}\n" for k in range(n)),
        lambda n: "Q = qos_profile_sensor_data\n" + "".join(
            f"class C{k}:\n    q = qos_profile_sensor_data\n    def f(self):\n        print(self.q.depth)\n"
            for k in range(n)),
    ], ids=["global", "nonlocal", "one statement", "class attributes"])
    def test_the_nodes_visited_do_not_grow_with_the_declarations(self, monkeypatch, make):
        few, many = (self.visits(NAMES_HEADER + make(count), monkeypatch) for count in (100, 400))
        assert many <= few + 0.1 and many <= 4, (few, many)


# ---------------------------------------------------------------------------
# Which calls are endpoints of an rclpy node
# ---------------------------------------------------------------------------

LIFECYCLE_CALLS = {
    "incompatible": ("String, '/data', {best_effort}", {"confirmed_incompatible": 1}, 1),
    "compatible": ("String, '/data', {reliable}", {"confirmed_compatible": 1}, 0),
    "every argument by keyword": (
        "qos_profile={best_effort}, topic='/data', msg_type=String", {"confirmed_incompatible": 1}, 1),
    "another type": ("Image, '/data', {reliable}", {"confirmed_type_conflicts": 1}, 1),
    "unpacked arguments": ("*arguments", {"unresolved_endpoints": 1}, 0),
    "computed topic": ("String, prefix + '/data', {best_effort}", {"unresolved_endpoints": 1}, 0),
    "without a QoS": ("String, '/data'", {"unresolved_endpoints": 1, "not_evaluated_pairs": 1}, 0),
    "overriding options": (
        "String, '/data', {best_effort}, qos_overriding_options=options", {"confirmed_indeterminate": 1}, 0),
}


class TestLifecyclePublisher:
    """LifecycleNode.create_lifecycle_publisher() is create_publisher() with a publisher that can be switched off."""

    NODE = """
class Driver(LifecycleNode):
    def on_configure(self, state, arguments=(), prefix='', options=None):
        self.{name}({arguments})
"""
    LISTENER = """
class Listener(Node):
    def __init__(self):
        super().__init__('listener')
        self.create_subscription(String, '/data', print, {reliable})
"""

    @staticmethod
    def profiles(text: str, **more) -> str:
        return text.format(best_effort=explicit("BEST_EFFORT"), reliable=explicit(), **more)

    @pytest.mark.parametrize("name", ["create_publisher", "create_lifecycle_publisher"])
    @pytest.mark.parametrize("case", LIFECYCLE_CALLS)
    def test_it_is_judged_like_create_publisher(self, tmp_path, name, case):
        arguments, counted, code = LIFECYCLE_CALLS[case]
        # The file holds no other endpoint, so its name alone has to make the audit read it.
        write(tmp_path, "driver.py", self.NODE.format(name=name, arguments=self.profiles(arguments)),
              PY_HEADER + "from rclpy.lifecycle import LifecycleNode\n")
        write(tmp_path, "listener.py", self.profiles(self.LISTENER), PY_HEADER)
        returned, data = audit(tmp_path)
        summary = data["summary"]
        assert returned == code
        assert {key: count for key, count in summary.items() if count and key not in (
            "scanned_files", "unpaired_endpoints")} == counted
        assert audit(tmp_path, "--strict")[0] == (case != "compatible")

    @pytest.mark.parametrize("name", ["create_publisher", "create_lifecycle_publisher"])
    def test_it_keeps_a_shared_profile_that_it_is_given(self, tmp_path, name):
        write(tmp_path, "driver.py", f"""
def run(node):
    node.{name}(String, '/other', qos_profile_sensor_data)
    node.create_publisher(String, '/data', qos_profile_sensor_data)
""", PY_HEADER)
        write(tmp_path, "listener.py", self.profiles(self.LISTENER), PY_HEADER)
        code, data = audit(tmp_path)
        assert code == 1 and data["unresolved"] == []


class TestPublisherClass:
    """create_lifecycle_publisher() refuses a publisher_class in every distribution (rclpy/lifecycle/node.py).

    Humble and Jazzy refuse the keyword, Kilted and later any true value; there None makes a publisher.
    """

    NODE = """
NONE = None


class Own(Publisher):
    pass


class Driver(LifecycleNode):
    def __init__(self, given=None):
        super().__init__('driver')
        alias = Publisher
        self.tx = {receiver}.{create}(String, '/state', {profile}{more})
        self.rx = self.create_subscription(String, '/state', print, {reliable})
"""
    HEADER = PY_HEADER + ("import rclpy.publisher\nfrom rclpy.lifecycle import LifecycleNode\n"
                          "from rclpy.publisher import Publisher\n")
    CLASSES = ["Publisher", "rclpy.publisher.Publisher", "alias", "Own", "Publisher if given else None", "given",
               "make_class()", "True"]

    def check(self, tmp_path, create, more, policy="RELIABLE", receiver="self"):
        """(exit code, exit code with --strict, compatibility of the pair, unresolved endpoints)."""
        source = self.NODE.format(create=create, more=more and ", " + more, profile=explicit(policy),
                                  reliable=explicit(), receiver=receiver)
        path = write(tmp_path, "driver.py", source, self.HEADER)
        (code, data), (strict, _) = audit(path), audit(path, "--strict")
        pair, = pairs(data)
        assert data["summary"]["unresolved_endpoints"] == len(data["unresolved"])
        return code, strict, pair["compatibility"], data["unresolved"]

    @pytest.mark.parametrize("policy", ["RELIABLE", "BEST_EFFORT"])
    @pytest.mark.parametrize("value", CLASSES)
    @pytest.mark.parametrize("receiver", ["self", "super()"])
    def test_an_endpoint_that_rclpy_does_not_make_gets_no_verdict(self, tmp_path, value, policy, receiver):
        code, strict, compatibility, unresolved = self.check(
            tmp_path, "create_lifecycle_publisher", f"publisher_class={value}", policy, receiver)
        assert (code, strict, compatibility) == (0, 1, None)
        assert "'publisher_class' is not shown to be None" in json.dumps(unresolved)

    @pytest.mark.parametrize("policy, code, compatibility", [
        ("RELIABLE", 0, COMPATIBLE), ("BEST_EFFORT", 1, INCOMPATIBLE)])
    @pytest.mark.parametrize("create, more", [
        ("create_lifecycle_publisher", ""), ("create_lifecycle_publisher", "callback_group=None"),
        ("create_lifecycle_publisher", "publisher_class=None"), ("create_lifecycle_publisher", "publisher_class=NONE"),
        *(("create_publisher", f"publisher_class={value}") for value in CLASSES[:-1])])
    def test_the_others_are_judged(self, tmp_path, create, more, policy, code, compatibility):
        assert self.check(tmp_path, create, more, policy) == (code, code, compatibility, [])

    @pytest.mark.parametrize("value", ["None", "NONE", "True"])
    def test_what_rclpy_cannot_call_is_no_class(self, tmp_path, value):
        code, strict, compatibility, unresolved = self.check(
            tmp_path, "create_publisher", f"publisher_class={value}")
        assert (code, strict, compatibility) == (0, 1, None)
        assert "'publisher_class' is no class" in json.dumps(unresolved)

    def test_a_method_of_the_file_takes_what_it_says(self, tmp_path):
        source = self.NODE.format(create="create_lifecycle_publisher", more=", publisher_class=Publisher",
                                  profile=explicit(), reliable=explicit(), receiver="self")
        source += """
    def create_lifecycle_publisher(self, kind, name, profile, publisher_class=None):
        return None
"""
        code, data = audit(write(tmp_path, "driver.py", source, self.HEADER))
        assert code == 0 and "publisher_class" not in json.dumps(data)
        assert "create_lifecycle_publisher is defined by class Driver" in json.dumps(data["unresolved"])


HAND_ON = "return super().create_publisher(kind, name, profile)"
# (the classes, how the call is written, whether rclpy gets the arguments of the call: None when nothing gets there)
METHODS_OF_THE_FILE = {
    "none": ("class Driver(Node):\n    quiet = True", True),
    "makes no publisher": ("class Driver(Node):\n    def create_publisher(self, kind, name, profile): pass", None),
    "another profile": ("""class Driver(Node):
    def create_publisher(self, kind, name, profile):
        profile = QoSProfile(depth=1)
        return super().create_publisher(kind, name, profile)""", False),
    "a changed profile among unpacked arguments": ("""class Driver(Node):
    def create_publisher(self, *args):
        args[2].reliability = R.RELIABLE
        return super().create_publisher(*args)""", False),
    "a profile that is changed": ("""class Driver(Node):
    def create_publisher(self, kind, name, profile):
        profile.reliability = R.RELIABLE
        return super().create_publisher(kind, name, profile)""", False),
    "another topic": ("""class Driver(Node):
    def create_publisher(self, kind, name, profile):
        return super().create_publisher(kind, '/prefix' + name, profile)""", False),
    "arguments in another order": ("""class Driver(Node):
    def create_publisher(self, name, kind, profile):
        return super().create_publisher(kind, name, profile)
    def start(self):
        self.create_publisher('/demo', String, Q)""", False),
    "a fixed profile": ("""class Driver(Node):
    def create_publisher(self, kind, name, *_unused):
        return super().create_publisher(kind, name, 10)""", False),
    "changed keywords": ("""class Driver(Node):
    def create_publisher(self, *args, **options):
        options['qos_profile'] = 10
        return super().create_publisher(*args[:2], **options)""", False),
    "unpacked arguments that are not its own": ("""class Driver(Node):
    def create_publisher(self, *args, **options):
        args = (*args[:2], 10)
        return super().create_publisher(*args, **options)""", False),
    "decorated": ("""def reliable(method):
    return lambda self, kind, name, _profile: method(self, kind, name, 10)
class Driver(Node):
    @reliable
    def create_publisher(self, kind, name, profile):
        return super().create_publisher(kind, name, profile)""", False),
    "assigned in the class": (
        "class Driver(Node):\n    create_publisher = lambda self, kind, name, profile: None", None),
    "inherited": ("""class Base(Node):
    def create_publisher(self, kind, name, profile): pass
class Driver(Base):
    quiet = True""", None),
    "inherited from the class behind": ("""class Base(Node):
    def create_publisher(self, kind, name, profile): pass
class Driver(Base):
    def create_publisher(self, kind, name, profile):
        return super().create_publisher(kind, name, profile)""", None),
    "a class between two that share a base": ("""class Base(Node): pass
class Left(Base): pass
class Right(Base):
    def create_publisher(self, kind, name, profile): pass
class Driver(Left, Right):
    quiet = True""", None),
    "of no node": ("class Driver:\n    def create_publisher(self, kind, name, profile): pass", None),
    "called through super": ("""class Base(Node):
    def create_publisher(self, kind, name, profile): pass
class Driver(Base):
    def start(self):
        super().create_publisher(String, '/demo', Q)""", None),
    "called through super past its own": ("""class Driver(Node):
    def create_publisher(self, kind, name, profile): pass
    def start(self):
        super().create_publisher(String, '/demo', Q)""", True),
    "called in a nested function": ("""class Driver(Node):
    def create_publisher(self, kind, name, profile): pass
    def start(self):
        def later():
            self.create_publisher(String, '/demo', Q)
        later()""", None),
    "handed on": (
        f"class Driver(Node):\n    def create_publisher(self, kind, name, profile):\n        {HAND_ON}", True),
    "handed on with more": ("""class Driver(Node):
    def create_publisher(self, msg_type, topic, qos_profile, **options):
        made = super(Driver, self).create_publisher(msg_type, topic, qos_profile=qos_profile, **options)
        self.names = [topic, qos_profile.depth]
        return made""", True),
    "handed on unpacked": ("""class Driver(Node):
    def create_publisher(self, *args, **options):
        return super().create_publisher(*args, **options)""", True),
    "handed on in part unpacked": ("""class Driver(Node):
    def create_publisher(self, kind, *args):
        return super().create_publisher(kind, *args)""", True),
    "handed on twice": (f"""class Base(Node):
    def create_publisher(self, kind, name, profile):
        {HAND_ON}
class Driver(Base):
    def create_publisher(self, kind, name, profile):
        {HAND_ON}""", True),
    "a class behind rclpy's": ("""class Other:
    def create_publisher(self, kind, name, profile): pass
class Driver(Node, Other):
    quiet = True""", True),
    "of another class": ("""class Other:
    def create_publisher(self, kind, name, profile): pass
class Driver(Node):
    quiet = True""", True),
    "a static method with the name in its place": ("""class Driver(Node):
    def start(self): self.make(node)
    @staticmethod
    def make(self): self.create_publisher(String, '/demo', Q)
    def create_publisher(self, kind, name, profile): pass""", True),
}


class TestCallsThatReachAMethodOfTheFile:
    START = "\n    def start(self):\n        self.create_publisher(String, '/demo', Q)"
    RUN = "\ndef run(node):\n    driver = Driver()\n    driver.given = node.given\n    driver.start()\n"
    HEADER = NAMES_HEADER + """from rclpy.node import Node
from rclpy.qos import LivelinessPolicy
Q = QoSProfile(depth=10, reliability=R.BEST_EFFORT, liveliness=LivelinessPolicy.AUTOMATIC)
"""

    @pytest.mark.parametrize("case", METHODS_OF_THE_FILE)
    def test_the_endpoint_is_read_only_when_rclpy_gets_the_arguments(self, tmp_path, monkeypatch, case):
        classes, unchanged = METHODS_OF_THE_FILE[case]
        start = "" if "def start(" in classes else self.START
        path = write(tmp_path, "driver.py", classes + start + self.RUN, self.HEADER)
        for name, module in fake_modules().items():
            monkeypatch.setitem(sys.modules, name, module)
        node = FakeNode()
        program = {"node": node, "__name__": "program"}
        exec(compile(path.read_text(encoding="utf-8"), str(path), "exec"), program)
        program["run"](node)
        given = set().union(*node.given.values())
        if unchanged is None:
            assert given == set()
        elif case != "arguments in another order":  # rclpy gets them right there, but the call does not name them so
            assert (given == {("String", "/demo", 10, "best_effort")}) == unchanged

        line = next(number for number, text in enumerate(path.read_text().splitlines(), 1) if text.lstrip().startswith(
            ("self.create_publisher(", "super().create_publisher(String", "def make(self): self.")))
        write(tmp_path, "listener.py", "def run(node):\n    node.create_subscription(String, '/demo', print, "
              + "QoSProfile(depth=10, reliability=R.RELIABLE, liveliness=LivelinessPolicy.AUTOMATIC))\n", self.HEADER)
        code, data = audit(tmp_path)
        confirmed = [pair["publisher"] for pair in pairs(data)]
        assert (code, confirmed) == ((1, [f"driver.py:{line}"]) if unchanged else (0, []))
        reasons = {item["location"]: item["unresolved"] for item in data["unresolved"]}.get(f"driver.py:{line}")
        if unchanged:
            assert reasons is None
        else:
            reason, = reasons
            assert re.fullmatch(r"create_publisher is defined by class \w+ of this file \(line \d+\)", reason)
        assert audit(tmp_path, "--strict")[0] == 1

    OWN = """
class Maker:
    def {name}(self, *_arguments): pass
"""

    @pytest.mark.parametrize("name", qos_audit.ENDPOINT_FACTORIES)
    @pytest.mark.parametrize("call,certain", [
        ("def f():\n    maker = Maker()\n    maker.{call}", False),
        ("maker = Maker()\ndef f():\n    maker.{call}", False),
        ("def f():\n    maker = Maker()\n    return lambda: maker.{call}", False),
        ("Maker().{call}", False),
        ("def f(maker=Maker()):\n    maker.{call}", True),
        ("def f(maker):\n    maker.{call}", True),
        ("maker = Maker()\ndef f(maker=maker.{call}): pass", False),
        ("class Uses(Maker):\n    def f(self, other):\n        other.{call}", True),
        ("def f(node, use_ros):\n    maker = Maker()\n    if use_ros:\n        maker = node\n    maker.{call}", True),
        ("maker = Maker()\ndef f(node):\n    global maker\n    maker = node\n    maker.{call}", True),
        ("maker = Maker()\ndef f(nodes):\n    return [maker.{call} for maker in nodes]", True),
        ("class Uses:\n    def __init__(self, node):\n        self.node = node\n        self.node.{call}", True),
        ("class Uses(Node):\n    def __init__(self):\n        self.{call}", True),
        ("from vendor import Maker as Other\nmaker = Other()\nmaker.{call}", True),
        ("def f(Maker):\n    maker = Maker()\n    maker.{call}", True),
        ("class Uses(Node):\n    class Maker(Node): pass\n    def f(self):\n        maker = Maker()\n"
         "        maker.{call}", False),
        ("class Uses(Maker):\n    class Maker(Node): pass\n    def f(self):\n        self.{call}", False),
        ("class Uses(Maker, Uses): pass\nUses().{call}", False),
        ("class A(B): pass\nclass B(A): pass\nA().{call}", True),
    ])
    def test_only_what_the_file_shows_to_be_such_an_object_counts(self, tmp_path, name, call, certain):
        arguments = "String, '/demo', print, Q" if name == "create_subscription" else "String, '/demo', Q"
        path = write(tmp_path, "node.py", self.OWN.format(name=name) + call.format(call=f"{name}({arguments})") + "\n",
                     self.HEADER)
        endpoint, = scan(path).endpoints
        assert endpoint.kind == ("subscription" if name == "create_subscription" else "publisher")
        assert (endpoint.reasons == [], endpoint.topic) == ((True, "/demo") if certain else (False, None))

    @pytest.mark.parametrize("method,given,certain", [
        ("create_subscription(self, kind, name, callback, profile):\n        "
         "super().create_subscription(kind, name, print, profile)", "'/demo', print, Q", True),
        ("create_subscription(self, kind, name, callback, *args):\n        "
         "super().create_subscription(kind, name, callback, *args)", "'/demo', print, Q", True),
        # rclpy gets Q, the call has 10 in its place.
        ("create_subscription(self, kind, name, *args):\n        "
         "super().create_subscription(kind, name, print, *args)", "'/demo', Q, 10", False),
        ("create_publisher(self, kind, name, *, qos_profile):\n        "
         "super().create_publisher(kind, name, qos_profile)", "'/demo', qos_profile=Q", True),
        ("create_publisher(self, kind, name, profile, qos_overriding_options=None):\n        super().create_publisher("
         "kind, name, profile, qos_overriding_options=qos_overriding_options)", "'/demo', Q", True),
        ("create_publisher(self, kind, name, profile, qos_overriding_options=None):\n        super().create_publisher("
         "kind, name, profile, qos_overriding_options=OPTIONS)", "'/demo', Q", False),
    ])
    def test_a_method_may_add_only_what_is_not_compared(self, tmp_path, method, given, certain):
        name = method.partition("(")[0]
        path = write(tmp_path, "node.py", f"class Driver(Node):\n    def {method}\n"
                     f"    def start(self):\n        self.{name}(String, {given})\n", self.HEADER)
        endpoint, = [item for item in scan(path).endpoints if item.topic == "/demo" or "defined by" in item.reasons[0]]
        assert (endpoint.reasons == []) == certain

    @pytest.mark.parametrize("body,certain", [
        ("profile.depth = 1", False), ("pass", False),
        ("return super().create_publisher(kind, name, profile)", True),
    ])
    def test_a_shared_profile_given_to_such_a_method_may_change(self, tmp_path, body, certain):
        path = write(tmp_path, "node.py", f"""
class Driver(Node):
    def create_publisher(self, kind, name, profile):
        {body}
    def start(self):
        self.create_publisher(String, '/own', qos_profile_sensor_data)
def run(node):
    node.create_publisher(String, '/demo', qos_profile_sensor_data)
""", self.HEADER)
        endpoint = next(item for item in scan(path).endpoints if item.topic == "/demo")
        assert (endpoint.reasons == []) == certain

    @pytest.mark.no_cover
    @pytest.mark.parametrize("make", [
        lambda count: "class C0:\n    pass\n" + "".join(
            f"class C{k}(C{k - 1}):\n    def f(self):\n        self.create_publisher(String, '/a', 10)\n"
            for k in range(1, count)),
        lambda count: "".join(f"class C{k}(Node):\n    def create_publisher(self, a, b, c):\n        "
                              "super().create_publisher(a, b, c)\n        self.create_publisher(a, b, c)\n"
                              for k in range(count)),
    ], ids=["a long line of bases", "many classes"])
    def test_a_large_file_is_read_in_time(self, make):
        source = self.HEADER + "class Other:\n    def create_publisher(self): pass\n" + make(6000)
        clock = cpu_clock()
        assert len(qos_audit.PythonExtractor("node.py", source).run()) > 5000
        assert clock() < 12


# ---------------------------------------------------------------------------
# C++ as the preprocessor and the compiler read it
# ---------------------------------------------------------------------------

requires_gxx = pytest.mark.skipif(shutil.which("g++") is None, reason="g++ is not installed")

PUB = 'node->create_publisher<std_msgs::msg::String>("/demo", rclcpp::QoS(10).best_effort());\n'
SUB = 'node->create_subscription<std_msgs::msg::String>("/demo", 5, cb);\n'
P, S = "publisher", "subscription"


def cpp_endpoints(source: str) -> list:
    return qos_audit.CppExtractor("node.cpp", source).run()


def gcc(tmp_path: Path, source: str, *options: str) -> str:
    """What g++ prints for *source*, a short program of this file."""
    path = tmp_path / "node.cpp"
    path.write_bytes(source.encode())
    done = subprocess.run(["g++", "-std=c++17", "-w", *options, str(path)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout


def gcc_endpoints(tmp_path: Path, source: str) -> list:
    """(kind, line) of each endpoint that is left after the preprocessor."""
    found, line, here = [], 0, False
    for text in gcc(tmp_path, source, "-E").split("\n"):
        marker = re.match(r'# (\d+) "([^"]*)"', text)
        if marker:
            line, here = int(marker[1]), marker[2].endswith("node.cpp")
            continue
        found += [(kind, line) for kind in re.findall(r"create_(publisher|subscription)\s*<", text) if here]
        line += 1
    return found


# Source, and the endpoints that the compiler sees, with their lines.
PREPROCESSED = {
    "plain": (PUB + SUB, [(P, 1), (S, 2)]),
    "comments": ("// " + PUB + "/* " + PUB + "*/ " + SUB, [(S, 3)]),
    "a comment goes on after a backslash": ("// off \\\n" + PUB + SUB, [(S, 3)]),
    "blanks after the backslash": ("// off \\ \t\n" + PUB + SUB, [(S, 3)]),
    "many blanks after the backslash": ("// off \\" + " " * 40 + "\n" + PUB + SUB, [(S, 3)]),
    "a comment over three lines": ("// off \\\n and \\\n" + PUB + SUB, [(S, 4)]),
    "CRLF": (("// off \\\n" + PUB + SUB).replace("\n", "\r\n"), [(S, 3)]),
    "a backslash inside a line comment": ("// C:\\dir\n" + PUB + SUB, [(P, 2), (S, 3)]),
    "an empty line after the backslash": ("// off \\\n\n" + PUB + SUB, [(P, 3), (S, 4)]),
    "the start of a comment is split": ("/\\\n* " + PUB + "*/" + SUB, [(S, 3)]),
    "the end of a comment is split": ("/* off *\\\n/ " + PUB + SUB, [(P, 2), (S, 3)]),
    "the name is split": (PUB.replace("publisher", "pub\\\nlisher") + SUB, [(P, 1), (S, 3)]),
    "the topic is split": (PUB.replace("/demo", "/de\\\nmo") + SUB, [(P, 1), (S, 3)]),
    "a number is split": (PUB.replace("10", "1\\\n0") + SUB, [(P, 1), (S, 3)]),
    "if 0": ("#if 0\n" + PUB + "#endif\n" + SUB, [(S, 4)]),
    "if 1 else": ("#if 1\n" + PUB + "#else\n" + PUB + "#endif\n" + SUB, [(P, 2), (S, 6)]),
    "if 0 else": ("#if 0\n" + PUB + "#else\n" + PUB + "#endif\n" + SUB, [(P, 4), (S, 6)]),
    "elif": ("#if 0\n" + PUB + "#elif 0\n" + PUB + "#elif 1\n" + PUB + "#elif 1\n" + PUB + "#else\n" + PUB
             + "#endif\n" + SUB, [(P, 6), (S, 12)]),
    "nested": ("#if 0\n#if 1\n" + PUB + "#else\n" + PUB + "#endif\n" + PUB + "#else\n#if 0\n#elif 1\n" + PUB
               + "#endif\n#endif\n" + SUB, [(P, 11), (S, 14)]),
    "a nested condition that is not known": ("#if 0\n#ifdef A\n" + PUB + "#elif B\n#else\n" + PUB
                                             + "#endif\n" + PUB + "#endif\n" + SUB, [(S, 10)]),
    "comments around the directives": ("/* c */ # /* c */ if 0 // c\n" + PUB + "/* c */ #endif // c\n" + SUB, [(S, 4)]),
    "a comment before the directive over two lines": ("/* a\n */ #if 0\n" + PUB + "#endif\n" + SUB, [(S, 5)]),
    "a comment after the condition over two lines": ("#if 0 /* a\n b */\n" + PUB + "#endif\n" + SUB, [(S, 5)]),
    "a split directive": ("#i\\\nf 0\n" + PUB + "#end\\\nif\n" + SUB, [(S, 6)]),
    "a digraph": ("%:if 0\n" + PUB + "%:endif\n" + SUB, [(S, 4)]),
    "not the first token of the line": ("int a; /*\n*/ PRAGMA(#if 0)\n" + PUB + SUB, [(P, 3), (S, 4)]),
    "endif in a comment": ("#if 0\n/*\n#endif\n*/\n" + PUB + "#endif\n" + SUB, [(S, 7)]),
    "endif in a raw string": ('#if 0\nR"(\n#endif\n)"\n' + PUB + "#endif\n" + SUB, [(S, 7)]),
    "a comment in a raw string": ('#if 0\nR"(\n/* )"\n' + PUB + "#endif\n" + SUB, [(S, 6)]),
    "an apostrophe in a removed group": ("#if 0\nI don't /* mind\n" + PUB + "#endif\n" + SUB, [(S, 5)]),
    "an apostrophe before a condition": ("#pragma don't\n#if 0\n" + PUB + "#endif\n" + SUB, [(S, 5)]),
    "an unknown directive in a removed group": ("#if 0\n#nothing 'x\n#\n" + PUB + "#endif\n" + SUB, [(S, 6)]),
    "lines of a raw string": ('auto a = R"(\\\n"\n)"; ' + PUB + SUB, [(P, 3), (S, 4)]),
    "a raw string keeps its backslash": ('auto a = R"(x)\\\n" )"; ' + PUB + SUB, [(P, 2), (S, 3)]),
    "a join directly after a raw string": ('auto a = R"(\\\n)"\\\n; ' + PUB + SUB, [(P, 3), (S, 4)]),
}
for _condition in ("0", "(0)", "((0))", "0L", "0u", "00", "0x0", "0b0", "false", "(false)"):
    PREPROCESSED["not compiled: " + _condition] = (
        f"#if {_condition}\n" + PUB + "#else\n" + SUB + "#endif\n", [(S, 4)])
for _condition in ("1", "(1)", "1L", "2", "0x1", "1'0", "true", "( true )"):
    PREPROCESSED["compiled: " + _condition] = (
        f"#if {_condition}\n" + PUB + "#else\n" + SUB + "#endif\n", [(P, 2)])


@pytest.mark.parametrize("case", PREPROCESSED)
def test_cpp_code_that_is_not_compiled_has_no_endpoint(case):
    source, expected = PREPROCESSED[case]
    endpoints = cpp_endpoints(source)
    assert [(e.kind, e.line) for e in endpoints] == expected
    assert all(e.topic == "/demo" and e.qos and e.qos.depth in (5, 10) and not e.reasons for e in endpoints)


@requires_gxx
@pytest.mark.parametrize("case", PREPROCESSED)
def test_the_expected_endpoints_are_those_of_the_preprocessor(tmp_path, case):
    source, expected = PREPROCESSED[case]
    assert gcc_endpoints(tmp_path, source) == expected


@pytest.mark.parametrize("head", ["#ifdef A", "#ifndef A", "#if A", "#if defined(A)", "#if 0 && A", "#if 1 || A",
                                  "#if !1", "#if (0) || (1)", "#if", "#if ()", "#if 08", "#if 'a'"])
def test_every_group_of_a_condition_that_is_not_a_literal_is_read(tmp_path, head):
    write(tmp_path, "node.cpp", head + "\n" + PUB + "#else\n" + SUB + "#endif\n")
    code, data = audit(tmp_path)
    assert code == 1 and data["unresolved"] == []
    pair, = pairs(data)
    assert (pair["publisher"], pair["subscription"]) == ("node.cpp:2", "node.cpp:4")


@pytest.mark.parametrize("source,expected", [
    # The groups up to the first one that is compiled for certain can all be the one.
    ("#if A\n" + PUB + "#elif 0\n" + PUB + "#elif 1\n" + PUB + "#elif B\n" + PUB + "#else\n" + PUB + "#endif\n",
     [2, 6]),
    ("#if 0\n" + PUB + "#elif A\n" + PUB + "#else\n" + PUB + "#endif\n", [4, 6]),
    ("#if 1\n" + PUB + "#elif A\n" + PUB + "#endif\n", [2]),
    ("#ifdef A\n#if 0\n" + PUB + "#endif\n" + PUB + "#endif\n", [5]),
])
def test_literal_and_other_conditions_together(source, expected):
    assert [e.line for e in cpp_endpoints(source)] == expected


@pytest.mark.parametrize("source,texts", [
    ("#if 0\na\n#elif 1\nb\n#else\nc\n#endif\nd", "b d"),
    ("#if A\na\n#elif 0\nb\n#else\nc\n#endif\nd", "# if A a # elif 0 # else c # endif d"),
    ("#if 0\na\n#elif A\nb\n#endif\nd", "# elif A b # endif d"),
    ("#if 0\n#ifdef A\na\n#endif\n#endif\n#define X 1\nd", "# define X 1 d"),
])
def test_the_directives_of_an_open_condition_stay_among_the_tokens(source, texts):
    # They keep the values of two groups from being read as one.
    assert " ".join(t.text for t in tokenize_cpp(source)) == texts


@pytest.mark.parametrize("quote", ['"', "'"])
def test_a_quote_without_its_partner_ends_with_the_line(quote):
    tokens = tokenize_cpp(quote + "/demo\nx" + quote + "\n")
    assert [(t.text, t.line, t.value) for t in tokens] == [(quote + "/demo", 1, None), ("x", 2, None), (quote, 2, None)]


@pytest.mark.parametrize("source", [
    "#if 0\n" + PUB + SUB,
    "#if 1\n" + PUB + "#else\n" + SUB,
    "#ifndef NODE_HPP\n#if 0\n" + PUB + "#endif\n" + SUB,
    "#if 0\n" + PUB + "/* #endif */\n" + SUB,
])
def test_code_after_a_conditional_without_an_end_is_not_dropped(tmp_path, source):
    write(tmp_path, "node.cpp", source)
    code, data = audit(tmp_path)
    assert code == 1 and len(pairs(data)) == 1


@pytest.mark.parametrize("qos,resolved", [
    ("rclcpp::QoS(1)\n#if 0\n.best_effort()\n#endif\n.transient_local()", ("reliable", "transient_local")),
    ("rclcpp::QoS(1)\n#if 0\n.best_effort()\n#else\n.durability_volatile()\n#endif\n", ("reliable", "volatile")),
    ("rclcpp::QoS(1)\n#ifdef FAST\n.best_effort()\n#endif\n", None),
    ("rclcpp::QoS(1)\n#if 0\n#elif FAST\n.best_effort()\n#endif\n", None),
    ("\n#ifdef FAST\n1\n#else\n2\n#endif\n", None),
])
def test_a_condition_inside_a_call(qos, resolved):
    endpoint, = cpp_endpoints(PUB.replace("rclcpp::QoS(10).best_effort()", qos))
    assert endpoint.topic == "/demo"
    if resolved is None:
        assert endpoint.qos is None and endpoint.reasons
    else:
        assert (endpoint.qos.reliability, endpoint.qos.durability) == resolved and not endpoint.reasons


# What a callback may hold without a change to the call around it.
CALLBACK_LITERALS = [
    '"ok"', '""', '"()"', '")"', '"("', '"}"', '"{"', '"]"', '"["', '"<"', '">"', '";"', '","', '"\\")"', '"\\\\"',
    "'('", "')'", "'\"'", "'\\''", '"/*"', '"//"', "1'000",
    'R"x(")")x"', 'R"x()" ( )x"', 'R"-(])-"', 'u8R"(")"', 'uR"(")"', 'UR"q(")q"', 'LR"(")"', 'LR"x()" { )x"',
    'u8R"(\n")\n)"', 'LR"(\\)"', 'FOO_R"(x)"', 'u8")"', 'L")"', 'u")"', "U'('",
]


@pytest.mark.parametrize("literal", CALLBACK_LITERALS)
def test_a_literal_in_the_callback_does_not_change_the_result(tmp_path, literal):
    write(tmp_path, "node.cpp", PUB + SUB.replace("cb", "[](auto) { print(" + literal + "); }") + PUB)
    for arguments in ((), ("--strict",)):
        code, data = audit(tmp_path, *arguments)
        assert code == 1 and data["unresolved"] == []
        assert data["summary"]["confirmed_incompatible"] == 2
    last = 3 + literal.count("\n")
    assert [(p["publisher"], p["subscription"]) for p in pairs(data)] == [
        ("node.cpp:1", "node.cpp:2"), (f"node.cpp:{last}", "node.cpp:2")]


TEMPLATE_CALLBACKS = [
    "&on_msg<int, double>", "on_msg<int, double>", "(&on_msg<int, double>)", "&Two<int, double>::cb",
    "&on_msg<One<int>, std::map<int, One<int>>>", "&on_msg<One<int> , One<std::map<int, One<int> > > >",
    "flag ? &on_msg<int, double> : &on_msg<double, int>", "&on_msg<int[2], unsigned long>",
    "&on_msg<void(int, int), int>", "&on_number<int, 3>", "&on_number<int, -1>", "&on_number<int, (3 > 2)>",
    "&on_number<int, sizeof(int) + 1>", "Two<int, double>()", "Two<int, double>{}", "make_cb<int, double>(1, 2)",
    "std::bind(&on_msg<int, double>)", "std::function<void()>(cb)", "static_cast<void (*)()>(cb)",
    "[] { return std::map<int, double>().size(); }", "[](int a, int b) { return a < b, b > a; }",
    "[]() -> std::map<int, double> { return {}; }", "cb",
]
# What stands in front of a comma that separates two arguments; the number of arguments.
COMPARISONS = [("i < 3, j > 4, cb", 3), ("i < j ? cb : cb, j > i ? so : so", 2), ("i << 1, j >> 1", 2),
               ("i <= 3, j >= 4", 2), ("i < 3, j > 1 ? 4 : 5", 2), ("i < 3, (j > 4)", 2), ("i < 3, j > -1", 2),
               ("i <= 3, j > (4)", 2), ("i << 3, j > (4)", 2), ("3 < i, j > (4)", 2), ("(i) < 3, j > (4)", 2),
               ("i < 3, &Two<int, double>::cb, j > 4", 3), ("i < 3, j > 4, &on_msg<int, double>", 3),
               ("p->n < 3, p->n > 4", 2), ("i < 3, 4 >> 1", 2), ("i, make_cb<int, double>(1, 2), so", 3)]


@pytest.mark.parametrize("callback", TEMPLATE_CALLBACKS)
def test_a_comma_between_template_arguments_does_not_end_the_callback(tmp_path, callback):
    for options, code, key in (
            ("", 1, "confirmed_incompatible"), (", rclcpp::SubscriptionOptions()", 1, "confirmed_incompatible"),
            (", so", 0, "confirmed_indeterminate"), (", make_opts<int, double>()", 0, "confirmed_indeterminate")):
        write(tmp_path, "node.cpp", PUB + SUB.replace("cb", callback + options))
        returned, data = audit(tmp_path)
        assert (returned, data["summary"][key], data["unresolved"]) == (code, 1, []), options
        assert audit(tmp_path, "--strict")[0] == 1


@pytest.mark.parametrize("arguments", ["i < j ? cb : cb, j > i ? so : so", "cb, make_opts<int, double>()"])
def test_options_behind_a_comparison_or_a_template_are_seen(tmp_path, arguments):
    write(tmp_path, "node.cpp", PUB + SUB.replace("cb", arguments))
    code, data = audit(tmp_path)
    assert code == 0 and data["summary"]["confirmed_indeterminate"] == 1
    write(tmp_path, "node.cpp", PUB.replace("best_effort()", "best_effort(), pub_opts<int, double>()") + SUB)
    code, data = audit(tmp_path)
    assert code == 0 and data["summary"]["confirmed_indeterminate"] == 1


def argument_count(text: str) -> int:
    return len(qos_audit._split_args(tokenize_cpp(text)))


@pytest.mark.parametrize("text,count", COMPARISONS)
def test_a_comma_between_comparisons_separates_arguments(text, count):
    assert argument_count(text) == count


def test_a_name_that_may_be_a_template_is_read_as_one():
    # Two arguments when i is a number, one when it is a template: that needs the declaration of i.
    assert argument_count("i<3, j>(4)") == 1


@requires_gxx
def test_the_expected_arguments_are_those_of_the_compiler(tmp_path):
    expected = [(text, 1) for text in TEMPLATE_CALLBACKS] + COMPARISONS
    source = """
#include <cstdio>
#include <functional>
#include <map>
template<class T> struct One {};
template<class T, class U> struct Two { static void cb() {} };
template<class T, class U> void on_msg() {}
template<class T, int N> void on_number() {}
template<class T, class U> int make_cb(int, int) { return 0; }
void cb() {}
struct { int n = 0; } thing, * p = &thing;
int i = 0, j = 0, so = 0;
bool flag = false;
template<class... A> void count(A &&...) { std::printf("%zu\\n", sizeof...(A)); }
int main() {
""" + "".join(f"count({text});\n" for text, _count in expected) + "}\n"
    program = tmp_path / "arguments"
    gcc(tmp_path, source, "-o", str(program))
    printed = subprocess.run([str(program)], capture_output=True, text=True, timeout=60).stdout
    assert [int(line) for line in printed.split()] == [count for _text, count in expected]


OPTIONS_NAMES = [f"{prefix}{kind}Options{template}" for kind in ("Publisher", "Subscription")
                 for prefix in ("", "rclcpp::", "::rclcpp::", "rclcpp\n  :: ")
                 for template in ("", "WithAllocator<std::allocator<void>>")]


def with_options(options: str) -> str:
    """A publisher and a subscription that do not connect; the one that the options belong to gets them."""
    publisher = "PublisherOptions" in options
    return PUB.replace("best_effort()", "best_effort(), " + options if publisher else "best_effort()") + SUB.replace(
        "cb", "cb" if publisher else "cb, " + options)


class TestSpellingsOfOneObject:
    """`T()` and `T{}`, with `rclcpp::` or `::rclcpp::`, make the same object."""

    @pytest.mark.parametrize("made", ["()", "{}", " { }"])
    @pytest.mark.parametrize("name", OPTIONS_NAMES)
    def test_default_options_hold_no_override(self, tmp_path, name, made):
        write(tmp_path, "node.cpp", "using namespace rclcpp;\n" + with_options(name + made))
        for arguments in ((), ("--strict",)):
            code, data = audit(tmp_path, *arguments)
            assert (code, data["summary"]["confirmed_incompatible"]) == (1, 1)

    @pytest.mark.parametrize("options", [
        "options", "{options}", "make_options()", "flag ? options : rclcpp::SubscriptionOptions{}",
        "rclcpp::SubscriptionOptions(base)", "rclcpp::SubscriptionOptions{base}", "rclcpp::PublisherOptions{base}",
        "other::SubscriptionOptions()", "other::SubscriptionOptions{}", "my::rclcpp::SubscriptionOptions{}",
        "::SubscriptionOptions{}", "rclcpp::other::SubscriptionOptions{}", "rclcpp::SubscriptionOptions",
        "rclcpp::SubscriptionOptions{}.other",
    ])
    def test_other_options_may_hold_one(self, tmp_path, options):
        write(tmp_path, "node.cpp", with_options(options))
        code, data = audit(tmp_path)
        assert (code, data["summary"]["confirmed_indeterminate"]) == (0, 1)
        assert audit(tmp_path, "--strict")[0] == 1

    def test_the_free_function(self, tmp_path):
        write(tmp_path, "node.cpp", with_options("rclcpp::SubscriptionOptions{}").replace(
            "node->create_subscription<std_msgs::msg::String>(",
            "::rclcpp::create_subscription<std_msgs::msg::String>(node, "))
        code, data = audit(tmp_path)
        assert (code, data["summary"]["confirmed_incompatible"]) == (1, 1)

    @pytest.mark.parametrize("spellings", [
        ["rclcpp::QoS(10)", "rclcpp::QoS{10}", "::rclcpp::QoS(10)", "::rclcpp::QoS{10}", "QoS{10}",
         "rclcpp::QoS(rclcpp::KeepLast(10))", "rclcpp::QoS{rclcpp::KeepLast(10)}", "rclcpp::QoS(rclcpp::KeepLast{10})",
         "rclcpp::QoS{::rclcpp::KeepLast{10}}", "rclcpp::QoS(::rclcpp::KeepLast(10))", "rclcpp::QoS(KeepLast{10})"],
        ["rclcpp::QoS(rclcpp::KeepAll())", "rclcpp::QoS{rclcpp::KeepAll{}}", "::rclcpp::QoS(::rclcpp::KeepAll())"],
        ["rclcpp::SensorDataQoS()", "rclcpp::SensorDataQoS{}", "::rclcpp::SensorDataQoS()", "SensorDataQoS{}"],
        ["rclcpp::SensorDataQoS(rclcpp::KeepLast(1))", "rclcpp::SensorDataQoS{rclcpp::KeepLast{1}}"],
        ["rclcpp::QoS(rclcpp::KeepLast(7), rmw_qos_profile_sensor_data)",
         "rclcpp::QoS{rclcpp::KeepLast(7), rmw_qos_profile_sensor_data}"],
        ["rclcpp::QoS(3).best_effort().transient_local()", "::rclcpp::QoS{3}.best_effort().transient_local()"],
    ], ids=lambda spellings: spellings[0])
    def test_one_profile_however_it_is_written(self, spellings):
        endpoints = [cpp_endpoints("using namespace rclcpp;\n" + SUB.replace("5", qos))[0] for qos in spellings]
        assert [endpoint.reasons for endpoint in endpoints] == [[]] * len(spellings)
        assert all(endpoint.qos == endpoints[0].qos for endpoint in endpoints)

    @pytest.mark.parametrize("qos,reason", [
        ("rclcpp::QoS{}", "unsupported arguments"), ("rclcpp::QoS{10, x}", "base profile x"),
        ("rclcpp::QoS{n}", "history initialization"), ("rclcpp::QoS{{10}}", "history initialization"),
        ("rclcpp::QoS({10})", "history initialization"), ("rclcpp::QoS{rclcpp::KeepLast{n}}", "KeepLast(n)"),
        ("rclcpp::QoS{rclcpp::KeepLast{1, 2}}", "history initialization"),
        ("my::rclcpp::QoS{10}", "'my'"), ("::QoS{10}", "not statically resolvable"),
        ("rclcpp::QoS{10}.keep_last{5}", "unsupported QoS expression"), ("rclcpp::OtherQoS{}", "unrecognized"),
    ])
    def test_a_profile_that_is_not_written_out_stays_unresolved(self, qos, reason):
        endpoint, = cpp_endpoints(SUB.replace("5", qos))
        assert endpoint.qos is None and reason in endpoint.reasons[0]


# USE stands for a subscription with the QoS `SensorDataQoS()`. The second value is the class of rclcpp that C++
# finds there; with None the name is something else, or the file does not show what it is.
CPP_NAME_SHOWN = {
    "using declaration": ("using rclcpp::SensorDataQoS;\nvoid run() { USE }", "SensorDataQoS"),
    "using declaration from the global scope": ("using ::rclcpp::SensorDataQoS;\nvoid run() { USE }", "SensorDataQoS"),
    "using declaration of two names": ("using rclcpp::QoS, rclcpp::SensorDataQoS;\nvoid run() { USE }",
                                       "SensorDataQoS"),
    "using declaration in the function": ("void run() { using rclcpp::SensorDataQoS; USE }", "SensorDataQoS"),
    "using namespace": ("using namespace rclcpp;\nvoid run() { USE }", "SensorDataQoS"),
    "using namespace in the function": ("void run() { using namespace ::rclcpp; USE }", "SensorDataQoS"),
    "in the namespace of rclcpp": ("namespace rclcpp { void run() { USE } }", "SensorDataQoS"),
    "alias of the same name": ("using SensorDataQoS = rclcpp::SensorDataQoS;\nvoid run() { USE }", "SensorDataQoS"),
    "alias of another class": ("using SensorDataQoS = rclcpp::ServicesQoS;\nvoid run() { USE }", "ServicesQoS"),
    "alias over an alias": ("using rclcpp::ServicesQoS;\nusing SensorDataQoS = ServicesQoS;\nvoid run() { USE }",
                            "ServicesQoS"),
    "typedef": ("typedef ::rclcpp::ServicesQoS SensorDataQoS;\nvoid run() { USE }", "ServicesQoS"),
    "alias in the function": ("using rclcpp::SensorDataQoS;\n"
                              "void run() { using SensorDataQoS = rclcpp::ServicesQoS; USE }", "ServicesQoS"),
    "the inner alias of two": ("using SensorDataQoS = rclcpp::ServicesQoS;\n"
                               "void run() { { using rclcpp::SensorDataQoS; { USE } } }", "SensorDataQoS"),
    "alias of a namespace opened again": ("namespace demo { using SensorDataQoS = rclcpp::ServicesQoS; }\n"
                                          "using rclcpp::SensorDataQoS;\nnamespace demo { void run() { USE } }",
                                          "ServicesQoS"),
    "alias of a nested namespace": ("namespace demo::inner { using rclcpp::SensorDataQoS; void run() { USE } }",
                                    "SensorDataQoS"),
    "alias in a namespace without a name": ("namespace { using rclcpp::SensorDataQoS; }\nvoid run() { USE }",
                                            "SensorDataQoS"),
    "function of a namespace defined outside of it": (
        "namespace demo { using rclcpp::SensorDataQoS; void run(); }\nvoid demo::run() { USE }", "SensorDataQoS"),
    "variable of another function": ("using rclcpp::SensorDataQoS;\nvoid other() { auto SensorDataQoS = 1; }\n"
                                     "void run() { USE }", "SensorDataQoS"),
    "parameter of another function": ("using rclcpp::SensorDataQoS;\nvoid other(int SensorDataQoS) { }\n"
                                      "void run() { USE }", "SensorDataQoS"),
    "parameter of a declared function": ("using rclcpp::SensorDataQoS;\nvoid other(int SensorDataQoS);\n"
                                         "void run() { USE }", "SensorDataQoS"),
    "variable of a block that is over": ("using rclcpp::SensorDataQoS;\nvoid run() { { int SensorDataQoS = 1; } USE }",
                                         "SensorDataQoS"),
    "variable below the call": ("using rclcpp::SensorDataQoS;\nvoid run() { USE int SensorDataQoS = 1; }",
                                "SensorDataQoS"),
    "function of another namespace": ("using rclcpp::SensorDataQoS;\n"
                                      "namespace other { rclcpp::QoS SensorDataQoS() { return rclcpp::QoS(1); } }\n"
                                      "void run() { USE }", "SensorDataQoS"),
    "parameter of a lambda beside it": ("using rclcpp::SensorDataQoS;\nvoid run() { auto f = [](int SensorDataQoS) "
                                        "{ return SensorDataQoS; }; USE }", "SensorDataQoS"),
    "other uses of the class": ("using rclcpp::SensorDataQoS;\nstatic const SensorDataQoS kept = SensorDataQoS();\n"
                                "SensorDataQoS make(const SensorDataQoS & q) { return q; }\nvoid run() { USE }",
                                "SensorDataQoS"),
}
CPP_NAME_NOT_SHOWN = {
    "nothing": "void run() { USE }",
    "using declaration below it": "void run() { USE }\nusing rclcpp::SensorDataQoS;",
    "using declaration in another function": "void other() { using rclcpp::SensorDataQoS; }\nvoid run() { USE }",
    "using namespace in another block": "void run() { { using namespace rclcpp; } USE }",
    "using namespace of another": "using namespace vendor;\nvoid run() { USE }",
    "using declaration from another namespace": "using vendor::SensorDataQoS;\nvoid run() { USE }",
    "alias of a type of another namespace": "using SensorDataQoS = vendor::SensorDataQoS;\nvoid run() { USE }",
    "alias of a template": "using SensorDataQoS = Adapter<rclcpp::ServicesQoS>;\nvoid run() { USE }",
    "typedef of another type": "typedef vendor::SensorDataQoS SensorDataQoS;\nvoid run() { USE }",
    "function": "static rclcpp::QoS SensorDataQoS() { return rclcpp::QoS(5).reliable(); }\nvoid run() { USE }",
    "function that returns auto": "auto SensorDataQoS() { return rclcpp::QoS(5).reliable(); }\nvoid run() { USE }",
    "function of a template type": "std::optional<rclcpp::QoS> SensorDataQoS();\nvoid run() { USE }",
    "function that returns a reference": "const rclcpp::QoS & SensorDataQoS();\nvoid run() { USE }",
    "own class": "class SensorDataQoS : public rclcpp::QoS { };\nvoid run() { USE }",
    "own struct": "struct SensorDataQoS final { operator rclcpp::QoS() const; };\nvoid run() { USE }",
    "function of the same namespace": "using rclcpp::SensorDataQoS;\n"
                                      "namespace demo { rclcpp::QoS SensorDataQoS(); void run() { USE } }",
    "function of a namespace that is used": "namespace vendor { rclcpp::QoS SensorDataQoS(); }\n"
                                            "using namespace vendor;\nvoid run() { USE }",
    "two aliases": "#ifdef FAST\nusing SensorDataQoS = rclcpp::SensorDataQoS;\n#else\n"
                   "using SensorDataQoS = rclcpp::ServicesQoS;\n#endif\nvoid run() { USE }",
    "macro": "using rclcpp::SensorDataQoS;\n#define SensorDataQoS rclcpp::ServicesQoS\nvoid run() { USE }",
    # Each of these has `using rclcpp::SensorDataQoS;` in front.
    "lambda": "void run() { auto SensorDataQoS = []() { return rclcpp::QoS(5).reliable(); }; USE }",
    "variable": "void run() { const std::function<rclcpp::QoS()> SensorDataQoS{make}; USE }",
    "second variable": "void run() { Maker other = make, SensorDataQoS = make; USE }",
    "pointer to a function": "void run() { rclcpp::QoS (*SensorDataQoS)() = make; USE }",
    "structured binding": "void run() { auto & [other, SensorDataQoS] = makers; USE }",
    "variable captured with a value": "void run() { [SensorDataQoS = make]() { USE }(); }",
    "parameter": "void run(rclcpp::QoS (*other)(), Maker SensorDataQoS) { USE }",
    "parameter of the second function that has it": "void other(Maker SensorDataQoS) { SensorDataQoS(); }\n"
                                                    "void run(Maker SensorDataQoS) { USE }",
    "parameter that is a reference": "void run(const Maker & SensorDataQoS) const noexcept { { USE } }",
    "parameter of a lambda": "void run() { auto start = [](Maker SensorDataQoS) -> void { USE }; }",
    "parameter of a template": "template <class SensorDataQoS> void run() { USE }",
    "parameter in the initializers": "struct Demo { Demo(Maker SensorDataQoS) : a_{1}, sub_(CALL) { } };",
    "parameter after the initializers": "struct Demo { Demo(Maker SensorDataQoS) : a_{1}, b_(2) { USE } };",
    "loop variable": "void run() { for (auto & SensorDataQoS : makers) USE }",
    "loop variable of a block": "void run() { for (auto SensorDataQoS : makers) { USE } }",
    "variable of an else": "void run() { if (Maker SensorDataQoS = make; ready) { } else { USE } }",
    "method above": "class Demo { rclcpp::QoS SensorDataQoS(); void run() { USE } };",
    "method below": "class Demo { void run() { USE } rclcpp::QoS SensorDataQoS(); };",
    "method, and a call outside of the class": "struct Demo { rclcpp::QoS SensorDataQoS(); void run(); };\n"
                                               "void Demo::run() { USE }",
    "method that is defined here": "rclcpp::QoS Demo::SensorDataQoS() { return make(); }\nvoid Demo::run() { USE }",
    "alias in the class": "class Demo { using SensorDataQoS = vendor::QoS; void run() { USE } };",
}
AFTER_USING = list(CPP_NAME_NOT_SHOWN)[list(CPP_NAME_NOT_SHOWN).index("lambda"):]


class TestCppNamesWithoutTheNamespace:
    """`SensorDataQoS()` is the profile of rclcpp only where the file shows that C++ finds that class."""

    CALL = 'node.create_subscription<std_msgs::msg::String>("/scan", {qos}, callback)'

    @classmethod
    def source(cls, code: str, qos: str = "SensorDataQoS()") -> str:
        call = cls.CALL.format(qos=qos)
        return code.replace("USE", call + ";").replace("CALL", call) + "\n"

    @pytest.mark.parametrize("label", CPP_NAME_SHOWN)
    def test_the_class_that_is_meant(self, label):
        code, meant = CPP_NAME_SHOWN[label]
        endpoint, = cpp_endpoints(self.source(code))
        expected, = cpp_endpoints(self.source("void run() { USE }", f"rclcpp::{meant}()"))
        assert endpoint.reasons == [] and endpoint.qos == expected.qos

    @pytest.mark.parametrize("label", CPP_NAME_NOT_SHOWN)
    def test_another_thing_of_that_name(self, label):
        code = ("using rclcpp::SensorDataQoS;\n" if label in AFTER_USING else "") + CPP_NAME_NOT_SHOWN[label]
        endpoint, = cpp_endpoints(self.source(code))
        assert endpoint.qos is None and "without rclcpp::" in endpoint.reasons[0]
        written_out, = cpp_endpoints(self.source(code, "::rclcpp::SensorDataQoS()"))
        assert written_out.reasons == [] and written_out.qos.reliability == qos_audit.BEST_EFFORT

    @pytest.mark.parametrize("name,given", [
        ("QoS", "QoS(5)"), ("SensorDataQoS", "SensorDataQoS{}"), ("ServicesQoS", "ServicesQoS().keep_last(3)"),
        ("ParametersQoS", "ParametersQoS()"), ("ParameterEventsQoS", "ParameterEventsQoS()"),
        ("SystemDefaultsQoS", "SystemDefaultsQoS()"), ("KeepLast", "rclcpp::QoS(KeepLast(3))"),
        ("KeepLast", "rclcpp::QoS{KeepLast{3}}"), ("KeepLast", "rclcpp::SensorDataQoS(KeepLast(3))"),
        ("KeepAll", "rclcpp::QoS(KeepAll())")])
    def test_every_name_of_a_profile(self, name, given):
        certain, = cpp_endpoints(self.source(f"using rclcpp::{name};\nvoid run() {{ USE }}", given))
        assert certain.reasons == [] and certain.qos is not None
        for before in ("", f"using vendor::{name};\n", f"rclcpp::QoS {name}(int);\n"):
            other, = cpp_endpoints(self.source(before + "void run() { USE }", given))
            assert other.qos is None and other.reasons

    @pytest.mark.parametrize("before,overridable", [
        ("", True), ("using rclcpp::PublisherOptions;", False), ("using namespace rclcpp;", False),
        ("rclcpp::PublisherOptions PublisherOptions();", True)])
    def test_options(self, tmp_path, before, overridable):
        write(tmp_path, "node.cpp", f"""{before}
void run() {{
  node.create_publisher<std_msgs::msg::String>("/scan", rclcpp::ServicesQoS(), PublisherOptions());
}}
""")
        endpoint, = scan(tmp_path).endpoints
        assert endpoint.qos is not None and (endpoint.override_reason is not None) is overridable

    # The alias makes the one side RELIABLE and leaves the other one BEST_EFFORT.
    PAIR = """{before}
void attach(rclcpp::Node & node)
{{
  {inside}
  auto pub = node.create_publisher<std_msgs::msg::String>(
    "/scan", {pub}().liveliness(RMW_QOS_POLICY_LIVELINESS_AUTOMATIC));
  auto sub = node.create_subscription<std_msgs::msg::String>(
    "/scan", {sub}().liveliness(RMW_QOS_POLICY_LIVELINESS_AUTOMATIC), [](std_msgs::msg::String::SharedPtr) {{}});
}}
"""

    @pytest.mark.parametrize("before,inside,pub,sub,status", [
        ("using SensorDataQoS = rclcpp::ServicesQoS;", "", "rclcpp::SensorDataQoS", "SensorDataQoS", INCOMPATIBLE),
        ("using ServicesQoS = rclcpp::SensorDataQoS;", "", "ServicesQoS", "rclcpp::ServicesQoS", INCOMPATIBLE),
        ("using ServicesQoS = rclcpp::SensorDataQoS;", "", "rclcpp::ServicesQoS", "ServicesQoS", COMPATIBLE),
        ("", "auto SensorDataQoS = []() { return rclcpp::QoS(5).reliable(); };", "rclcpp::SensorDataQoS",
         "SensorDataQoS", None),
        ("", "auto ServicesQoS = []() { return rclcpp::QoS(5).best_effort(); };", "ServicesQoS",
         "rclcpp::ServicesQoS", None),
        ("", "", "rclcpp::SensorDataQoS", "rclcpp::ServicesQoS", INCOMPATIBLE),
        ("", "", "rclcpp::ServicesQoS", "::rclcpp::SensorDataQoS", COMPATIBLE),
    ])
    def test_the_verdict_on_a_pair(self, tmp_path, before, inside, pub, sub, status):
        path = write(tmp_path, "node.cpp", self.PAIR.format(before=before, inside=inside, pub=pub, sub=sub))
        code, data = audit(path)
        pair, = pairs(data)
        assert (pair["compatibility"], code) == (status, int(status == INCOMPATIBLE))
        assert audit(path, "--strict")[0] == int(status != COMPATIBLE)
        assert len(data["unresolved"]) == int(status is None)


@pytest.mark.parametrize("prefix", ["", "u8", "u", "U", "L"])
@pytest.mark.parametrize("delimiter,content", [
    (delimiter, content) for delimiter in ("", "x-+", '"a')
    for content in ('"', "(", ")", "\\n", "a\n  b", "/* ' */ //", "")] + [("x-+", ')"x-+'), ('"a', ')"')])
def test_a_raw_string_is_one_token(prefix, delimiter, content):
    literal = f'{prefix}R"{delimiter}({content}){delimiter}"'
    before, token, after = tokenize_cpp("a\n" + literal + "\nb")
    assert (before.line, token.line, after.line) == (1, 2, 3 + content.count("\n"))
    assert (token.kind, token.text, token.value) == ("string", literal, content)


# Spelling, and the topic a std::string made of it holds; None: not certain.
TOPIC_LITERALS = [
    ('"/demo"', "/demo"), ('"/de" "mo"', "/demo"), ('"/de"\n  /* " */ "mo"', "/demo"), ('"" "/demo"', "/demo"),
    (r'"\057demo"', "/demo"), (r'"\57demo"', "/demo"), (r'"\x2f" "demo"', "/demo"), (r'"\u002fdemo"', "/demo"),
    (r'"\U0000002fdemo"', "/demo"), (r'"/\144emo"', "/demo"), (r'"/\1444"', "/d4"), ('"/de\\\nmo"', "/demo"),
    ('"\\\n/demo"', "/demo"), ('"/dem\\  \no"', "/demo"), ('R"(/demo)"', "/demo"), ('R"x(/demo)x"', "/demo"),
    ('u8"/demo"', "/demo"), ('u8R"(/demo)"', "/demo"), ('"/d" R"(emo)"', "/demo"), ('R"(/)" "d\\145mo"', "/demo"),
    (r'R"(\057demo)"', r"\057demo"), (r'R"(\\x)"', r"\\x"), (r'"a\"b"', 'a"b'), (r'"a\\b"', r"a\b"),
    (r'"\?\t"', "?\t"),
    (r'"/demo\0x"', None), (r'"/demo\x00"', None), (r'"/\x64emo"', None), (r'"/\xff"', None), (r'"/\377"', None),
    (r'"/\u00e9"', None), (r'"/\qdemo"', None), (r'"/de" "mo\0"', None),
]


@pytest.mark.parametrize("literal,topic", TOPIC_LITERALS)
def test_the_topic_is_the_value_of_the_literal(tmp_path, literal, topic):
    write(tmp_path, "node.cpp", PUB.replace('"/demo"', literal) + SUB)
    endpoint, after = scan(tmp_path).endpoints
    assert endpoint.topic == topic and after.line == 2 + literal.count("\n")
    code, data = audit(tmp_path)
    if topic is None:
        assert endpoint.reasons[0] == "dynamic topic" and endpoint.reasons[1].endswith("not certain: " + literal)
        assert code == 0 and data["pairs"] == [] and audit(tmp_path, "--strict")[0] == 1
    else:
        assert not endpoint.reasons and code == (topic == "/demo")


@requires_gxx
def test_the_expected_topics_are_those_of_the_compiler(tmp_path):
    known = [(literal, topic) for literal, topic in TOPIC_LITERALS if topic is not None]
    source = "#include <cstdio>\n#include <string>\nint main() {\n" + "".join(
        f"std::puts(std::string(\n{literal}\n).c_str());\n" for literal, _ in known) + "}\n"
    program = tmp_path / "topics"
    gcc(tmp_path, source, "-o", str(program))
    printed = subprocess.run([str(program)], capture_output=True, text=True, timeout=60).stdout
    assert printed.splitlines() == [topic for _, topic in known]


DEPTHS = [("0", 0), ("8", 8), ("10", 10), ("1'0", 10), ("10u", 10), ("10UL", 10), ("10ull", 10), ("010", 8),
          ("0'10", 8), ("012", 10), ("0x0A", 10), ("0X1f", 31), ("0x1'0", 16), ("0b1010", 10), ("0B11u", 3),
          ("18446744073709551615u", 2 ** 64 - 1)]
NOT_DEPTHS = ["08", "0x", "0b2", "1.0", "1e1", "10f", "0x1p3", "18446744073709551616", "9" * 5000, "0" * 5000 + "1",
              "\u0661\u0660", "1\u00b2", "\u00b2", '"10"', "'\\n'", "-1", "depth"]
DEPTH_PLACES = ["{}", "rclcpp::QoS({})", "rclcpp::QoS(rclcpp::KeepLast({}))", "rclcpp::QoS(1).keep_last({})",
                "rclcpp::SensorDataQoS(rclcpp::KeepLast({}))"]


@pytest.mark.parametrize("place", DEPTH_PLACES)
def test_the_depth_is_the_value_of_the_literal(place):
    for literal, depth in DEPTHS:
        endpoint, = cpp_endpoints(PUB.replace("rclcpp::QoS(10).best_effort()", place.format(literal)))
        assert not endpoint.reasons and endpoint.qos.depth == depth, literal
    for literal in NOT_DEPTHS:
        endpoint, = cpp_endpoints(PUB.replace("rclcpp::QoS(10).best_effort()", place.format(literal)))
        assert endpoint.qos is None and endpoint.reasons, literal


@requires_gxx
def test_the_expected_depths_are_those_of_the_compiler(tmp_path):
    checks = "".join(f"static_assert({literal} == {depth}u);\n" for literal, depth in DEPTHS)
    gcc(tmp_path, checks, "-fsyntax-only")


def test_the_depth_of_an_octal_literal_decides_the_depth_warning(tmp_path):
    # 010 is 8: fewer than the 9 of the publisher.
    profile = "rclcpp::QoS({}).liveliness(rclcpp::LivelinessPolicy::Automatic)"
    write(tmp_path, "node.cpp", PUB.replace("rclcpp::QoS(10).best_effort()", profile.format(9))
          + SUB.replace("5", profile.format("010")))
    _, data = audit(tmp_path)
    pair, = pairs(data)
    assert any("depth" in line.lower() and "8" in line for line in pair["warnings"]), pair


POLICIES = [
    ("reliability", "Reliability", ("RELIABLE", "Reliable", "reliable"), ("BEST_EFFORT", "BestEffort", "best_effort")),
    ("durability", "Durability", ("TRANSIENT_LOCAL", "TransientLocal", "transient_local"),
     ("VOLATILE", "Volatile", "volatile")),
    ("liveliness", "Liveliness", ("MANUAL_BY_TOPIC", "ManualByTopic", "manual_by_topic"),
     ("AUTOMATIC", "Automatic", "automatic")),
]


def policy_pair(tmp_path: Path, method: str, argument: str, requested: str) -> Path:
    """A publisher with *argument* for the policy, and a subscription that needs *requested* of it."""
    return write(tmp_path, "node.cpp", PUB.replace("best_effort()", f"{method}({argument})")
                 + SUB.replace("5", f"rclcpp::QoS(10).{method}({requested})"))


class TestCppNamesThatTheFileGivesAnotherMeaning:
    """An rmw profile or a policy name without `::` or `rclcpp::` is the one of ROS only where the file declares no
    other thing of that name. That a local variable, a parameter, an enumerator, an alias and a type of the namespace
    hide it, and that `::` passes a local variable by, was checked with rclcpp of Humble, Jazzy and Rolling."""

    FILE = """{outside}
void attach({parameter}rclcpp::Node& n) {{
  {inside}
  auto p = n.create_publisher<std_msgs::msg::String>("/scan",
    rclcpp::QoS({given}).liveliness(rclcpp::LivelinessPolicy::Automatic){chain});
  auto s = n.create_subscription<std_msgs::msg::String>("/scan",
    rclcpp::QoS(10).reliable().liveliness(rclcpp::LivelinessPolicy::Automatic),
    [](std_msgs::msg::String::SharedPtr){{}});
}}
{after}
"""
    DEFAULT = "rclcpp::KeepLast(10), rmw_qos_profile_default"
    LOCAL = "rmw_qos_profile_default.reliability = RMW_QOS_POLICY_RELIABILITY_BEST_EFFORT;"

    def source(self, given=DEFAULT, chain="", **parts):
        text = self.FILE.format(given=given, chain=chain, **{
            "outside": "", "parameter": "", "inside": "", "after": "", **parts})
        return text.replace("auto p", "}\nvoid site::Node::attach() {\n  auto p") if "after" in parts else text

    def check(self, tmp_path, source, compatible):
        code, data = audit(write(tmp_path, "sample.cpp", source))
        strict, _ = audit(write(tmp_path, "sample.cpp", source), "--strict")
        found = data["summary"]["confirmed_compatible"], data["summary"]["confirmed_incompatible"]
        assert (found, code, strict) == (((1, 0), 0, 0) if compatible else ((0, 0), 0, 1)), data

    @pytest.mark.parametrize("parts", [
        {"inside": "auto rmw_qos_profile_default = ::rmw_qos_profile_default;\n  " + LOCAL},
        {"inside": "auto const rmw_qos_profile_default = other();"},
        {"inside": "const rmw_qos_profile_t rmw_qos_profile_default = other();"},
        {"inside": "const rmw_qos_profile_t & rmw_qos_profile_default = other();"},
        {"inside": "const auto & rmw_qos_profile_default{other()};"},
        {"inside": "static rmw_qos_profile_t rmw_qos_profile_default;"},
        {"inside": "decltype(other()) rmw_qos_profile_default = other();"},
        {"inside": "std::decay_t<Profile> rmw_qos_profile_default = other();"},
        {"inside": "rmw_qos_profile_t other_one, rmw_qos_profile_default;"},
        {"inside": "rmw_qos_profile_t other_one = {1, 2}, rmw_qos_profile_default, last;"},
        {"inside": "auto [a, rmw_qos_profile_default] = both();"},
        {"inside": "auto [rmw_qos_profile_default, a] = both();"},
        {"inside": "using site::rmw_qos_profile_default;"},
        {"inside": "if (true) {} auto rmw_qos_profile_default = other();"},
        {"inside": "auto && rmw_qos_profile_default = other();"},
        {"inside": "std::vector<int> x{1}; std::decay_t<Profile> & rmw_qos_profile_default = other();"},
        {"parameter": "rmw_qos_profile_t rmw_qos_profile_default, "},
        {"parameter": "const rmw_qos_profile_t & rmw_qos_profile_default, "},
        {"parameter": "rmw_qos_profile_t && rmw_qos_profile_default, "},
        {"outside": "template<const rmw_qos_profile_t & rmw_qos_profile_default>"},
        {"outside": "namespace site { extern rmw_qos_profile_t rmw_qos_profile_default; }\nusing namespace site;"},
        {"outside": "namespace site { rmw_qos_profile_t rmw_qos_profile_default; }\nnamespace site {", "after": "}"},
        {"outside": "#define rmw_qos_profile_default other()\n"},
        {"outside": "namespace site { struct Node { rmw_qos_profile_t rmw_qos_profile_default; void attach(); }; }",
         "after": ""},
    ], ids=lambda parts: " ".join(parts.values()).replace("\n", " ")[:90])
    def test_an_rmw_profile(self, tmp_path, parts):
        self.check(tmp_path, self.source(**parts), False)
        # The name of the global scope is not hidden by any of them; a macro replaces that too.
        if "#define" not in parts.get("outside", ""):
            self.check(tmp_path, self.source("rclcpp::KeepLast(10), ::rmw_qos_profile_default", **parts), True)

    @pytest.mark.parametrize("parts", [
        {"outside": "void other() { rmw_qos_profile_t rmw_qos_profile_default; }"},
        {"outside": "void other(rmw_qos_profile_t rmw_qos_profile_default);"},
        {"outside": "namespace site { extern const rmw_qos_profile_t rmw_qos_profile_default; }"},
        {"inside": "{ auto rmw_qos_profile_default = other(); }"},
        {"inside": "auto f = [](rmw_qos_profile_t rmw_qos_profile_default) { return rmw_qos_profile_default; };"},
        {"inside": "using ::rmw_qos_profile_default;"},
        {"inside": "const rmw_qos_profile_t * chosen = &rmw_qos_profile_default;"},
        {"inside": "subscriber.subscribe(&n, \"/image\", &rmw_qos_profile_default);"},
        {"inside": "const rmw_qos_profile_t & chosen = rmw_qos_profile_default;"},
        {"inside": "std::vector<Profile> all = {rmw_qos_profile_default, rmw_qos_profile_default, other()};"},
        {"inside": "auto all = list(first, rmw_qos_profile_default, rmw_qos_profile_default);"},
        {"inside": "auto chosen = flag ? rmw_qos_profile_default : rmw_qos_profile_sensor_data;"},
        {"inside": "auto f = [chosen = rmw_qos_profile_default]() {};"},
        {"inside": "auto size = sizeof rmw_qos_profile_default;"},
        {"inside": "if (flag) return use(rmw_qos_profile_default);"},
        {"outside": "#define PROFILE rmw_qos_profile_default\n"},
        {"outside": "const rmw_qos_profile_t mine = {RMW_QOS_POLICY_HISTORY_KEEP_LAST, 10, "
                    "RMW_QOS_POLICY_RELIABILITY_RELIABLE, RMW_QOS_POLICY_DURABILITY_VOLATILE, false};"},
        {"outside": "using namespace rclcpp;"},
        *({"inside": text.replace("X", name)}
          for name in ("rmw_qos_profile_default", "RMW_QOS_POLICY_RELIABILITY_RELIABLE")
          for text in ("bool b = strict && X;", "bool b = given > X;", "const bool b{strict && X == given};",
                       "if (strict && X == given) { use(); }", "if (given & X) { use(); }",
                       "while (given > X) { use(); }", "if (strict && X >= given) use();", "b = a * X;",
                       "EXPECT_TRUE(strict && X);", "return a && b && X;")),
    ], ids=lambda parts: " ".join(parts.values())[:90])
    def test_what_does_not_hide_it(self, tmp_path, parts):
        self.check(tmp_path, self.source(**parts), True)
        self.check(tmp_path, self.source("10", ".reliability(RMW_QOS_POLICY_RELIABILITY_RELIABLE)", **parts), True)

    @pytest.mark.parametrize("head", ["if (strict && X == given)", "if (given > X)", "while (given & X)"])
    def test_a_mismatch_behind_a_comparison_is_found(self, tmp_path, head):
        name = "RMW_QOS_POLICY_RELIABILITY_BEST_EFFORT"
        source = self.source("10", f".reliability({name})")
        source = source.replace("  auto p", f"  {head.replace('X', name)} {{\n  auto p")
        code, data = audit(write(tmp_path, "sample.cpp", source.replace("{});\n}", "{});\n}\n}")))
        assert code == 1 and data["summary"]["confirmed_incompatible"] == 1, data

    @pytest.mark.parametrize("head", ["if (auto * X = other())", "if (const auto & X = other(); X)",
                                      "for (const auto & X : all)", "for (auto X = first; X; ++X)"])
    def test_a_name_that_a_condition_declares(self, tmp_path, head):
        name = "RMW_QOS_POLICY_RELIABILITY_RELIABLE"
        source = self.source("10", f".reliability({name})")
        source = source.replace("  auto p", f"  {head.replace('X', name)} {{\n  auto p")
        self.check(tmp_path, source.replace("{});\n}", "{});\n}\n}"), False)

    ENUM = "enum class ReliabilityPolicy { Reliable };"
    RMW = "RMW_QOS_POLICY_RELIABILITY_RELIABLE"

    @pytest.mark.parametrize("value, parts", [
        ("ReliabilityPolicy::Reliable", {"outside": f"namespace site {{ {ENUM}", "after": "}"}),
        ("ReliabilityPolicy::Reliable", {"outside": f"namespace site {{ {ENUM} }}\nusing namespace site;"}),
        ("ReliabilityPolicy::Reliable", {"outside": "using ReliabilityPolicy = site::Reliability;"}),
        ("ReliabilityPolicy::Reliable", {"outside": "typedef site::Reliability ReliabilityPolicy;"}),
        ("ReliabilityPolicy::Reliable", {"outside": "namespace ReliabilityPolicy { extern rmw_t Reliable; }"}),
        ("ReliabilityPolicy::Reliable", {"outside": "using site::ReliabilityPolicy;"}),
        ("ReliabilityPolicy::Reliable", {"inside": "struct ReliabilityPolicy { static rmw_t Reliable; };"}),
        ("ReliabilityPolicy::Reliable", {"inside": "using ReliabilityPolicy = site::Reliability;"}),
        ("ReliabilityPolicy::Reliable", {"outside": f"struct Other {{ {ENUM} }};"}),
        (RMW, {"inside": f"const auto {RMW} = RMW_QOS_POLICY_RELIABILITY_BEST_EFFORT;"}),
        (RMW, {"inside": f"constexpr auto {RMW} = ::RMW_QOS_POLICY_RELIABILITY_BEST_EFFORT;"}),
        (RMW, {"parameter": f"rmw_qos_reliability_policy_t {RMW}, "}),
        (RMW, {"inside": f"enum Mine {{ {RMW} = 2 }};"}),
        (RMW, {"inside": f"enum Mine : int {{ First, {RMW}, Last }};"}),
        (RMW, {"outside": f"namespace site {{ enum {{ First = 1, {RMW} }};", "after": "}"}),
        (RMW, {"outside": f"#define {RMW} RMW_QOS_POLICY_RELIABILITY_BEST_EFFORT\n"}),
        (f"rmw_qos_reliability_policy_t::{RMW}", {"inside": f"enum rmw_qos_reliability_policy_t {{ {RMW} = 2 }};"}),
    ])
    def test_a_policy(self, tmp_path, value, parts):
        self.check(tmp_path, self.source("10", f".reliability({value})", **parts), False)
        if "#define" not in parts.get("outside", ""):
            named = "rclcpp::" + value if value.startswith("Rel") else "::" + value
            self.check(tmp_path, self.source("10", f".reliability({named})", **parts), True)

    @pytest.mark.parametrize("parts", [
        {"outside": "using rclcpp::ReliabilityPolicy;"},
        {"outside": "using ReliabilityPolicy = rclcpp::ReliabilityPolicy;"},
        {"outside": "typedef rclcpp::ReliabilityPolicy ReliabilityPolicy;"},
        {"outside": "using namespace rclcpp;"},
        {"outside": f"namespace site {{ {ENUM} }}"},
        {"outside": "void set(ReliabilityPolicy policy, const ReliabilityPolicy & other);"},
        {"inside": "auto policy = static_cast<ReliabilityPolicy>(1);"},
        {"inside": "ReliabilityPolicy policy{ReliabilityPolicy::Reliable};"},
    ], ids=lambda parts: " ".join(parts.values())[:90])
    def test_a_policy_type_that_is_the_one_of_rclcpp(self, tmp_path, parts):
        self.check(tmp_path, self.source("10", ".reliability(ReliabilityPolicy::Reliable)", **parts), True)

    def test_an_alias_of_another_policy_type(self, tmp_path):
        self.check(tmp_path, self.source("10", ".reliability(ReliabilityPolicy::Reliable)",
                                         outside="using ReliabilityPolicy = rclcpp::DurabilityPolicy;"), False)

    def test_the_global_sensor_profile_is_still_a_mismatch(self, tmp_path):
        local = "auto rmw_qos_profile_sensor_data = other();"
        for name, inside in (("rmw_qos_profile_sensor_data", ""), ("::rmw_qos_profile_sensor_data", local)):
            path = write(tmp_path, "sample.cpp", self.source(f"rclcpp::KeepLast(10), {name}", inside=inside))
            code, data = audit(path, "--strict")
            assert code == 1 and data["summary"]["confirmed_incompatible"] == 1, data
        path = write(tmp_path, "sample.cpp", self.source("rclcpp::KeepLast(10), rmw_qos_profile_sensor_data",
                                                         inside=local))
        assert audit(path)[1]["summary"]["confirmed_incompatible"] == 0


@pytest.mark.parametrize("method,name,strong,weak", POLICIES, ids=[p[0] for p in POLICIES])
class TestCppPolicyArguments:
    @pytest.mark.parametrize("spelling", ["RMW_QOS_POLICY_{upper}_{0}", "::RMW_QOS_POLICY_{upper}_{0}",
                                          "rmw_qos_{lower}_policy_t::RMW_QOS_POLICY_{upper}_{0}",
                                          "rclcpp::{name}Policy::{1}", "::rclcpp::{name}Policy::{1}",
                                          "{name}Policy::{1}", "rclcpp:: /* c */ {name}Policy\n::{1}"])
    def test_an_enumerator_is_read(self, tmp_path, method, name, strong, weak, spelling):
        for value, status, code in ((strong, COMPATIBLE, 0), (weak, INCOMPATIBLE, 1)):
            argument = spelling.format(*value, name=name, upper=name.upper(), lower=method)
            policy_pair(tmp_path, method, argument, f"rclcpp::{name}Policy::{strong[1]}")
            endpoint = scan(tmp_path).endpoints[0]
            assert getattr(endpoint.qos, method) == value[2] and not endpoint.reasons
            returned, data = audit(tmp_path)
            pair, = pairs(data)
            # Without a liveliness the pair depends on the middleware, unless another policy already fails.
            assert returned == code and pair["compatibility"] == (
                status if method == "liveliness" or status == INCOMPATIBLE else INDETERMINATE)

    @pytest.mark.parametrize("argument", [
        "sensor ? {s} : {w}", "!sensor ? {w} : {s}", "sensor ? {w} : {s}", "sensor ? {s} : {s}", "{lower_s}",
        "{upper_s}", "{lower_w}", "cfg.{lower_s}", "cfg->{lower_w}", "cfg::{lower_s}", "site::{cs}", "{cs}", "{cw}",
        "site::{name}Policy::{cw}", "r::{name}Policy::{cs}", "rclcpp::{other}Policy::{cs}",
        "rclcpp::{name}Policy::{lower_s}", "site::{w}", "({s})", "(rmw_qos_{method}_policy_t){w}",
        "static_cast<rclcpp::{name}Policy>({w})", "pick({s})",
        "{w}, {s}", "{name}Policy({s})", "\"{upper_s}\"", "RMW_QOS_POLICY_{upper}_{lower_s}",
        "{name}Policy::{cs} /* or */ | 0",
    ])
    def test_any_other_argument_is_unresolved(self, tmp_path, capsys, method, name, strong, weak, argument):
        upper = f"RMW_QOS_POLICY_{name.upper()}_"
        argument = argument.format(
            s=upper + strong[0], w=upper + weak[0], cs=strong[1], cw=weak[1], lower_s=strong[2], lower_w=weak[2],
            upper_s=strong[0], upper=name.upper(), name=name, method=method,
            other="Durability" if name == "Reliability" else "Reliability")
        policy_pair(tmp_path, method, argument, f"rclcpp::{name}Policy::{strong[1]}")
        code, data = audit(tmp_path)
        pair, = pairs(data)
        assert code == 0 and pair["compatibility"] is None
        assert (data["summary"]["unresolved_endpoints"], data["summary"]["not_evaluated_pairs"]) == (1, 1)
        endpoint, = data["unresolved"]
        assert endpoint["location"] == "node.cpp:1" and endpoint["topic"] == "/demo"
        assert endpoint["unresolved"][0].startswith(f"QoS: {method} from variable or expression")
        assert audit(tmp_path, "--strict")[0] == 1
        assert qos_audit.main([str(tmp_path)]) == 0
        assert "[NOT EVALUATED] /demo" in capsys.readouterr().out

    def test_the_constant_of_another_policy_is_unresolved(self, method, name, strong, weak):
        for other, _, value, _ in POLICIES:
            if other != method:
                endpoint, = cpp_endpoints(PUB.replace(
                    "best_effort()", f"{method}(RMW_QOS_POLICY_{other.upper()}_{value[0]})"))
                assert endpoint.qos is None and endpoint.reasons


BROKEN_CALLS = {
    "both groups open the block": (
        SUB.replace("cb", "[](auto) {\n#ifdef A\nif (a) {\n#else\nif (b) {\n#endif\nx(); } }"), "/demo", 5),
    "the file ends in the arguments": (SUB.split(", cb")[0] + ",", "/demo", 5),
    "the file ends in the callback": (SUB.replace("cb);\n", "[](auto) { x();"), "/demo", 5),
    "the file ends after the topic": (SUB.split(" 5")[0], "/demo", None),
    "the file ends in the topic": (SUB.split(",")[0], None, None),
    "the QoS may go on": (SUB.split(", cb")[0], "/demo", None),
    "a wrong bracket in the callback": (SUB.replace("cb", "f( }"), "/demo", 5),
    "the file ends in the QoS": (SUB.split(" 5")[0] + " rclcpp::QoS(5, x", "/demo", None),
    "two heads and one tail": (
        "#ifdef A\n" + SUB.split(" 5")[0] + "\n#else\nx(\n#endif\n5, cb);\ny(), z;\n", "/demo", None),
    "the block ends before the call": (SUB.split(",")[0] + ", 5 } , z", "/demo", None),
}


class TestCallsWithoutAnEnd:
    @pytest.mark.parametrize("case", BROKEN_CALLS)
    def test_the_endpoint_is_listed_with_what_is_certain(self, tmp_path, capsys, case):
        text, topic, depth = BROKEN_CALLS[case]
        write(tmp_path, "node.cpp", PUB + "void f() {\n" + text)
        code, data = audit(tmp_path)
        line = 4 if case.startswith("two heads") else 3
        endpoint, = data["unresolved"]
        assert (endpoint["location"], endpoint["topic"], endpoint["msg_type"]) == (
            f"node.cpp:{line}", topic, "std_msgs/msg/String")
        assert endpoint["unresolved"][0].startswith("end of the call not found")
        assert (endpoint["qos"] or {}).get("depth") == depth and endpoint["overridable"]
        assert len(endpoint["unresolved"]) == (2 if topic is None else 1)  # nothing from the code behind it
        # What follows the arguments may hold options that change the profile: never confirmed.
        assert code == 0 and audit(tmp_path, "--strict")[0] == 1
        assert [p["compatibility"] for p in pairs(data)] == (
            [] if topic is None else [None] if depth is None else [INDETERMINATE])
        assert qos_audit.main([str(tmp_path)]) == 0
        assert f"subscription at node.cpp:{line}: end of the call not found" in capsys.readouterr().out

    def test_a_template_list_without_an_end(self, tmp_path):
        write(tmp_path, "node.cpp", "void f() { node->create_publisher<std_msgs::msg::String; a > (b); }\n")
        code, data = audit(tmp_path)
        endpoint, = data["unresolved"]
        assert endpoint["unresolved"] == ["dynamic topic", "end of the template arguments not found"]
        assert code == 0 and audit(tmp_path, "--strict")[0] == 1

    @pytest.mark.parametrize("arguments", ["Foo<(1>0)>", "Foo<(1<2)>", "Foo<N{1}>", "Foo<(a->b)>", "Foo<x[1>0]>"])
    def test_brackets_in_the_template_arguments(self, arguments):
        endpoint, = cpp_endpoints(PUB.replace("std_msgs::msg::String", arguments))
        assert endpoint.topic == "/demo" and endpoint.qos.depth == 10
        assert endpoint.reasons == ["message type not statically resolvable"]

    CONFLICT = ('node->create_publisher<std_msgs::msg::String>("/other", 10);\n'
                'node->create_subscription<std_msgs::msg::Int32>("/other", 10, cb);\n')

    @pytest.mark.parametrize("text,code", [
        ("", 1),
        (SUB.replace("cb);", "[] {"), 1),  # another topic: the conflict stays certain
        (SUB.replace('"/demo"', "topic").replace("cb);", "[] {"), 0),  # it may be the String subscription
        ("#define SUB(T, name) node->create_subscription<T>( \\\n  name, 10, cb)\n", 0),
        ("#define SUB(T) node->create_subscription<T>(\n", 0),
        ("#define SUB node->create_subscription<std_msgs::msg::Float64>(\n", 1),
    ], ids=["alone", "literal topic", "variable topic", "macro", "open macro", "open macro of another type"])
    def test_a_type_conflict_beside_it(self, tmp_path, text, code):
        write(tmp_path, "node.cpp", self.CONFLICT + text)
        returned, data = audit(tmp_path)
        conflict, = data["type_conflicts"]
        assert (returned, conflict["status"]) == (code, "definite" if code else "unresolved")
        assert audit(tmp_path, "--strict")[0] == 1 and len(data["unresolved"]) == bool(text)

    def test_a_free_function(self):
        endpoint, = cpp_endpoints('rclcpp::create_subscription<std_msgs::msg::String>(node, "/demo", 010, [] {')
        assert (endpoint.topic, endpoint.qos.depth, len(endpoint.reasons)) == ("/demo", 8, 1)
        endpoint, = cpp_endpoints('rclcpp::create_subscription<std_msgs::msg::String>(node, "/demo"')
        assert endpoint.topic is None and endpoint.msg_type == "std_msgs/msg/String" and len(endpoint.reasons) == 3


@pytest.mark.no_cover
@pytest.mark.parametrize("make", [
    lambda: "#if 0 " + "/* " * 300_000 + "*/\n" + PUB + "#endif\n" + SUB,
    lambda: "#if " + "(" * 400_000 + "0" + ")" * 400_000 + "\n" + PUB + "#endif\n" + SUB,
    lambda: "#if 0\n" * 80_000 + "#endif\n" * 80_000 + SUB,
    lambda: "// x \\\n" * 130_000 + "\n" + SUB,
    lambda: 'R"(\\\n)";' * 100_000 + SUB,
    lambda: '"' + "\\\n" * 400_000 + '";' + SUB,
    lambda: "'\n" * 400_000 + SUB,
    lambda: "f(" * 400_000 + "\n" + SUB,
    lambda: "node->create_publisher<std_msgs::msg::String>(" * 20_000 + "}" + SUB,
    lambda: "create_publisher<" * 50_000 + ";" + SUB,
    lambda: SUB.replace("cb", "a<b," * 200_000 + "cb") + SUB,
    lambda: "using rclcpp::QoS;" + "{" * 200_000 + SUB.replace("5", "QoS(5)") * 5_000,
    lambda: "namespace " + "a::" * 200_000 + "b {" + SUB.replace("5", "QoS(5)") * 5_000,
    lambda: "f(A QoS) " * 100_000 + SUB.replace("5", "QoS(5)"),
], ids=["comments", "parentheses", "nested", "joined lines", "raw strings", "a long string", "apostrophes",
        "open calls", "open endpoints", "open templates", "comparisons", "names in many scopes",
        "names in a long namespace", "parameters"])
def test_a_large_file_is_read_in_time(make):
    source = make()
    assert 100_000 < len(source) <= qos_audit.MAX_FILE_BYTES
    clock = cpu_clock()
    assert cpp_endpoints(source)[-1].topic == "/demo"
    assert clock() < 12


class TestEveryRuleTogether:
    """One package that needs all of the above, in both languages: every state in every output."""

    CPP = r'''
#include <rclcpp/rclcpp.hpp>
#if 0
auto off = node->create_publisher<std_msgs::msg::String>("/bad", rclcpp::QoS(1).best_effort());
/* #endif */ don't
#endif
// was: \
node->create_publisher<std_msgs::msg::String>("/bad", rclcpp::QoS(1).best_effort());
void f() {
  node->create_publisher<std_msgs::msg::String>("\057good", rclcpp::QoS(010)
#if (0)
    .best_effort()
#else
    .reliable()
#endif
    .liveliness(rclcpp::LivelinessPolicy::Automatic));
  node->create_subscription<std_msgs::msg::String>("/b\
ad", rclcpp::QoS(5), [](auto) { puts(")"); puts(u8R"x(")x"); });
  node->create_publisher<std_msgs::msg::String>("/any" "/cond", rclcpp::QoS(5).reliability(
    fast ? RMW_QOS_POLICY_RELIABILITY_BEST_EFFORT : RMW_QOS_POLICY_RELIABILITY_RELIABLE));
  node->create_publisher<std_msgs::msg::String>("near", 0x0A);
  node->create_publisher<std_msgs::msg::String>(R"(/open)", rclcpp::QoS(1).best_effort(), {});
  node->create_subscription<std_msgs::msg::String>("/py_first", 0'12, cb);
  node->create_subscription<std_msgs::msg::String>("/py_global", 10, cb);
  node->create_publisher<std_msgs::msg::String>("/type", 10);
  node->create_subscription<std_msgs::msg::Int32>("/type", 10, cb);
  node->create_subscription<std_msgs::msg::String>("/open", 10, [](auto) {
'''
    PYTHON = """
policy = R.RELIABLE
GOOD = QoSProfile(depth=8, reliability=policy, liveliness=LivelinessPolicy.AUTOMATIC)
FIRST = QoSProfile(depth=8, reliability=R.BEST_EFFORT)
LATER = QoSProfile(depth=8, reliability=R.BEST_EFFORT)
def rebind():
    global LATER
    LATER = 10
def run(node):
    policy = R.BEST_EFFORT
    node.create_subscription(String, '/good', print, GOOD)
    node.create_publisher(String, '/bad', qos_profile_sensor_data)
    node.create_subscription(String, '/any/cond', print, 10)
    node.create_subscription(String, 'near', print, 10)
    node.create_publisher(String, '/py_first', FIRST)
    node.create_publisher(String, '/py_global', LATER)
def other(node):
    match node:
        case [GOOD]:
            node.create_publisher(String, '/py_match', GOOD)
class Tuned:
    qos = qos_profile_services_default
    def tune(self):
        self.qos.reliability = R.BEST_EFFORT
def users(node, rclpy):
    node.create_publisher(String, '/py_shared', qos_profile_services_default)
    node.create_publisher(String, '/py_rclpy', rclpy.qos.qos_profile_sensor_data)
"""
    MORE = """
void g() {
  node->create_subscription<std_msgs::msg::String>("/py_shared", 10, cb);
  node->create_subscription<std_msgs::msg::String>("/py_rclpy", 10, cb);
}
"""
    PAIRS = [
        ("/any/cond", "node.cpp:19", "node.py:18", None),
        ("/bad", "node.py:17", "node.cpp:17", INCOMPATIBLE),
        ("/good", "node.cpp:10", "node.py:16", COMPATIBLE),
        ("/open", "node.cpp:22", "node.cpp:27", INDETERMINATE),
        ("/py_first", "node.py:20", "node.cpp:23", INCOMPATIBLE),
        ("/py_global", "node.py:21", "node.cpp:24", None),
        ("/py_rclpy", "node.py:32", "more.cpp:4", None),
        ("/py_shared", "node.py:31", "more.cpp:3", None),
    ]

    def test_every_output(self, tmp_path, capsys):
        write(tmp_path, "node.py", self.PYTHON, NAMES_HEADER
              + "from rclpy.qos import LivelinessPolicy, qos_profile_services_default\n")
        (tmp_path / "node.cpp").write_text(self.CPP)
        (tmp_path / "more.cpp").write_text(self.MORE)
        for arguments in ((), ("--strict",)):
            code, data = audit(tmp_path, *arguments)
            assert code == data["exit_code"] == 1
            assert [(p["topic"], p["publisher"], p["subscription"], p["compatibility"])
                    for p in pairs(data)] == self.PAIRS
            near, = pairs(data, "potential")
            assert (near["topic"], near["publisher"], near["subscription"]) == ("near", "node.cpp:21", "node.py:19")
            assert {key: value for key, value in data["summary"].items() if value} == {
                "confirmed_compatible": 1, "confirmed_incompatible": 2, "confirmed_indeterminate": 1,
                "potential_pairs": 1, "not_evaluated_pairs": 4, "confirmed_type_conflicts": 1,
                "unresolved_endpoints": 6}
            assert [e["location"] for e in data["unpaired"]] == ["node.py:25"]
            conflict, = data["type_conflicts"]
            assert (conflict["status"], conflict["locations"]) == ("definite", ["node.cpp:25", "node.cpp:26"])
            assert [e["location"] for e in data["unresolved"]] == [
                "node.cpp:19", "node.cpp:27", "node.py:21", "node.py:25", "node.py:31", "node.py:32"]
        baseline = next(p for p in data["pairs"] if p["topic"] == "/open")["declared_baseline"]
        assert baseline["status"] == INCOMPATIBLE
        assert qos_audit.main([str(tmp_path)]) == 1
        printed = capsys.readouterr().out
        for topic, publisher, subscription, status in self.PAIRS:
            assert (f"  [{(status or 'not evaluated').upper()}] {topic} (std_msgs/msg/String)\n"
                    f"      pub {publisher}  ->  sub {subscription}\n") in printed
        assert "Exit: 1" in printed

    @pytest.mark.parametrize("line,code,strict", [
        ("", 0, 0),
        ("node->create_subscription<std_msgs::msg::String>(\"/x\", 010, [](auto) { puts(\")\"); });", 0, 0),
        ("node->create_subscription<std_msgs::msg::String>(\"/x\", 010, [](auto) {", 0, 1),
        ("node->create_publisher<std_msgs::msg::String>(\"/x\\0\", 010);", 0, 1),
        ("#if 0\nnode->create_publisher<std_msgs::msg::String>(topic, 010);\n#endif", 0, 0),
        ("#if A\nnode->create_publisher<std_msgs::msg::String>(topic, 010);\n#endif", 0, 1),
        ("node->create_publisher<std_msgs::msg::String>(\"/x\", rclcpp::QoS(1).reliability(reliable));", 0, 1),
        ("node->create_subscription<std_msgs::msg::String>(\"\\057good\", rclcpp::QoS(1).transient_local(), cb);",
         1, 1),
    ])
    def test_the_exit_codes_that_one_line_makes(self, tmp_path, line, code, strict):
        good = "rclcpp::QoS(1).liveliness(RMW_QOS_POLICY_LIVELINESS_AUTOMATIC)"
        write(tmp_path, "node.cpp", PUB.replace("/demo", "/good").replace("rclcpp::QoS(10).best_effort()", good)
              + SUB.replace("/demo", "/good").replace("5", good) + line + "\n")
        assert (audit(tmp_path)[0], audit(tmp_path, "--strict")[0]) == (code, strict)


@requires_gxx
def test_the_lines_of_the_whole_example_are_those_of_the_preprocessor(tmp_path):
    source = TestEveryRuleTogether.CPP.replace("#include <rclcpp/rclcpp.hpp>", "")
    assert gcc_endpoints(tmp_path, source) == [(e.kind, e.line) for e in cpp_endpoints(source)]


@pytest.mark.parametrize("header,profile,elsewhere", [
    ("from rclpy import qos", "qos.qos_profile_sensor_data",
     "def add(node, name, qos):\n    return node.create_publisher(String, name, qos)"),
    ("import rclpy.qos as qos", "qos.qos_profile_sensor_data",
     "def add(node, make):\n    qos = QoSProfile(depth=1)\n    return make(qos)"),
    ("import rclpy.qos as rq", "rq.qos_profile_sensor_data", "def add(rq, make):\n    make(rq)"),
    ("from rclpy import qos", "qos.QoSPresetProfiles.SENSOR_DATA.value", "add = lambda make, qos: make(qos)"),
])
def test_a_variable_with_the_name_of_the_qos_module_changes_no_shared_profile(tmp_path, header, profile, elsewhere):
    path = write(tmp_path, "node.py", py_node(profile, "10", pub_type="String", sub_type="String"),
                 "from rclpy.node import Node\nfrom rclpy.qos import QoSProfile\nfrom std_msgs.msg import String\n"
                 f"{header}\n\n\n{elsewhere}\n")
    code, data = audit(path)
    assert code == 1 and [pair["compatibility"] for pair in pairs(data)] == [INCOMPATIBLE]


@pytest.mark.parametrize("elsewhere", [
    "make(qos)", "def add(make):\n    make(qos)", "def add(make):\n    from rclpy import qos\n    make(qos)"])
def test_the_qos_module_that_is_handed_on_may_change_a_shared_profile(tmp_path, elsewhere):
    node = py_node("qos.qos_profile_sensor_data", "10", pub_type="String", sub_type="String")
    path = write(tmp_path, "node.py", node,
                 f"from rclpy import qos\nfrom rclpy.node import Node\nfrom std_msgs.msg import String\n{elsewhere}\n")
    code, data = audit(path)
    assert code == 0 and not data["summary"]["confirmed_incompatible"]


CLASS_ALIAS = """#include <rclcpp/rclcpp.hpp>
class Talker : public rclcpp::Node {
 public:
  %s
  Talker();
};
%s
Talker::Talker() : Node("talker") {
  pub_ = create_publisher<std_msgs::msg::String>("/chat", QoS(10).best_effort());
  sub_ = create_subscription<std_msgs::msg::String>("/chat", QoS(10).reliable(), cb);
}
"""


@pytest.mark.parametrize("member,other,known", [
    ("using QoS = rclcpp::QoS;", "", True),
    ("typedef rclcpp::QoS QoS;", "", True),
    ("using QoS = rclcpp::QoS;", "class Other { using QoS = ::rclcpp::QoS; };", True),
    ("using QoS = rclcpp::QoS;", "using namespace rclcpp;", True),
    ("using QoS = my::QoS;", "", False),
    ("using QoS = rclcpp::QoS;", "class Other { using QoS = my::QoS; };", False),
    ("using QoS = rclcpp::QoS;", "class Other { int QoS(int depth); };", False),
    ("using QoS = rclcpp::QoS;", "#define QoS my::QoS", False),
    ("using QoS = rclcpp::QoS;", "using QoS = my::QoS;", False),
])
def test_an_alias_in_a_class_counts_when_every_class_means_the_same(tmp_path, member, other, known):
    code, data = audit(write(tmp_path, "node.cpp", CLASS_ALIAS % (member, other)))
    assert (code, [pair["compatibility"] for pair in pairs(data)]) == (int(known), [INCOMPATIBLE] if known else [None])
