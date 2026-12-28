"""Tests for qos_audit.py - static QoS declaration audit."""

import ast
import contextlib
import io
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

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
        assert "y" in texts and "raw" in texts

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
        ("PublisherOptions()", False),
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
