#!/usr/bin/env python3
"""Statically audit QoS declarations across a ROS 2 package or workspace.

Scans rclpy (AST) and rclcpp (lexical) sources for create_publisher,
create_lifecycle_publisher (rclpy) and create_subscription calls, pairs
endpoints by (topic, message type), and evaluates offered/requested compatibility without executing any code.

Usage:
    python qos_audit.py path/to/package
    python qos_audit.py path/to/workspace/src --json
    python qos_audit.py path/to/package --strict

Boundary: this reads declarations only. Remapping, namespaces, launch
parameters, runtime QoS overrides, RMW defaults, and delivery quality are not
observed; confirm the running graph with `ros2 topic info -v` (L3+).
Values that cannot be determined statically are reported as unresolved,
never guessed.

A Python name is read in the scope where Python reads it, and the names inside
a value are those of the place where the value was made. A name that has more
than one binding is unresolved: a match pattern counts, and so does a function
that sets the name through global or nonlocal, whether or not a call to it is
seen. A name is rclpy's only through an import, also the name rclpy itself.

A Python profile held in a variable is judged from its constructor only while
the object cannot have changed. Attribute assignments made by plain statements
of the same function body before the use are applied in statement order. Any
other change, and any alias or call that could change the object, makes the
endpoint unresolved.

A shared profile such as qos_profile_sensor_data is held to the same rule
across the module, under every name it has there: an import alias, a module
path, QoSPresetProfiles.SENSOR_DATA.value, QoSPresetProfiles["SENSOR_DATA"].value
or QoSPresetProfiles.get_from_short_key("sensor_data"). A preset whose name is
computed stands for every shared profile, and so does the enum or the module
rclpy.qos when it is stored, passed on or iterated. A name imported more than
once stands for every profile it is bound to. The only uses that keep it trusted
are reading an attribute and passing it as the QoS of one of the calls named
above. rclpy endpoints, clients and services keep the profile
object they are given, and qos_overriding_options writes to it, so an endpoint
call with that option or with *args/**kwargs counts as a change for every
other user of the object, and a module that assigns through, aliases or passes
on some `.qos_profile` leaves every profile reached through a name unresolved.

A call counts as rclpy's whatever object it is made on. Only where the module
shows that it reaches a method of the same name written there (on self, or on a
name bound once to an instance of such a class) is the endpoint unresolved,
unless that method hands message type, topic and profile on to super() as given.

Only the module being read is inspected: a change made in another module, or
through getattr, globals() or a decorator, is not seen. Neither is one through
a name that Python spells differently inside a class (`__name`), or a star
import that replaces a name bound above it.

C++ is read as the preprocessor and the compiler do as far as that needs no
other file: joined lines, comments, literals, and conditions that are one
literal (#if 0). The groups of any other condition are all read, so two
endpoints that are never built together can be paired. Macros are not
expanded. A call whose end is not found is unresolved.
"""

import argparse
import ast
import functools
import itertools
import json
import os
import re
import sys
import time
import warnings
from bisect import bisect_left, bisect_right
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

try:
    import yaml  # type: ignore[import-untyped]  # noqa: F401 - read through source_encoding.load_yaml
    HAS_YAML = True
except ImportError:  # pragma: no cover - PyYAML is a declared runtime dependency
    HAS_YAML = False

# scripts/ is intentionally not a package; see rosbag2_qos_checker.py.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qos_checker import (  # noqa: E402
    Durability, History, Liveliness, QoSProfile, Reliability,
    check_compatibility,
)
import source_encoding  # noqa: E402

__version__ = "0.3.0"

MAX_FILE_BYTES = 1024 * 1024
EXCLUDED_DIRS = {"build", "install", "log", ".git", "__pycache__", "node_modules"}
PY_SUFFIXES = {".py"}
CPP_SUFFIXES = {".cpp", ".cc", ".cxx", ".hpp", ".hh", ".hxx", ".h"}
YAML_SUFFIXES = {".yaml", ".yml"}

# Policy states. Enum policies keep SYSTEM_DEFAULT/UNKNOWN as-is; they are
# never replaced with a concrete value.
RELIABLE = "reliable"
BEST_EFFORT = "best_effort"
VOLATILE = "volatile"
TRANSIENT_LOCAL = "transient_local"
AUTOMATIC = "automatic"
MANUAL_BY_TOPIC = "manual_by_topic"
KEEP_LAST = "keep_last"
KEEP_ALL = "keep_all"
SYSTEM_DEFAULT = "system_default"
UNKNOWN = "unknown"
UNDETERMINED = (SYSTEM_DEFAULT, UNKNOWN)

DISTRO_SENSITIVE = "distro-sensitive QoS policy"

COMPATIBLE = "compatible"
INCOMPATIBLE = "incompatible"
INDETERMINATE = "indeterminate"


class Unresolved(Exception):
    """A value that cannot be determined statically."""


@dataclass
class AuditProfile:
    """QoS profile with explicit undetermined states.

    Durations are milliseconds; None means RMW_DURATION_UNSPECIFIED, which is
    evaluated with the upstream default-sentinel semantics, not as a guess.
    """

    history: str = KEEP_LAST
    depth: Optional[int] = 10
    reliability: str = RELIABLE
    durability: str = VOLATILE
    liveliness: str = SYSTEM_DEFAULT
    deadline_ms: Optional[int] = None
    lifespan_ms: Optional[int] = None
    liveliness_lease_ms: Optional[int] = None
    source: str = ""

    def to_dict(self) -> dict:
        return {
            "history": self.history, "depth": self.depth,
            "reliability": self.reliability, "durability": self.durability,
            "liveliness": self.liveliness,
            "deadline_ms": _duration_str(self.deadline_ms),
            "lifespan_ms": _duration_str(self.lifespan_ms),
            "liveliness_lease_ms": _duration_str(self.liveliness_lease_ms),
            "source": self.source,
        }


def _duration_str(value: Optional[int]) -> Any:
    return "unspecified" if value is None else value


# Standard profiles as defined by rmw/qos_profiles.h (Humble through Rolling).
# Liveliness is SYSTEM_DEFAULT and durations are unspecified in every one of
# them; history/depth/reliability/durability are listed per profile.
def _standard(name: str) -> AuditProfile:
    table = {
        "default": (KEEP_LAST, 10, RELIABLE, VOLATILE),
        "sensor_data": (KEEP_LAST, 5, BEST_EFFORT, VOLATILE),
        "services_default": (KEEP_LAST, 10, RELIABLE, VOLATILE),
        "parameters": (KEEP_LAST, 1000, RELIABLE, VOLATILE),
        "parameter_events": (KEEP_LAST, 1000, RELIABLE, VOLATILE),
    }
    if name == "system_default":
        return AuditProfile(SYSTEM_DEFAULT, None, SYSTEM_DEFAULT, SYSTEM_DEFAULT,
                            SYSTEM_DEFAULT, source=name)
    history, depth, reliability, durability = table[name]
    return AuditProfile(history, depth, reliability, durability, SYSTEM_DEFAULT,
                        source=name)


PY_STANDARD_PROFILES = {
    "qos_profile_sensor_data": "sensor_data",
    "qos_profile_system_default": "system_default",
    "qos_profile_services_default": "services_default",
    "qos_profile_parameters": "parameters",
    "qos_profile_parameter_events": "parameter_events",
}
PY_PRESET_KEYS = {
    "SENSOR_DATA": "sensor_data", "SYSTEM_DEFAULT": "system_default",
    "SERVICES_DEFAULT": "services_default", "PARAMETERS": "parameters",
    "PARAMETER_EVENTS": "parameter_events",
}
# Which object a constant or an enum member is (`is` in rclpy, Humble to Rolling): a change of the object
# reaches every other name of it. Members with equal profiles are one member of the enum, the first, so
# PARAMETER_EVENTS holds qos_profile_parameters and, from Jazzy on, SERVICES_DEFAULT holds qos_profile_default.
PY_SHARED_OBJECTS = {**{name: {key} for name, key in PY_STANDARD_PROFILES.items()}, "qos_profile_default": {"default"}}
PY_PRESET_OBJECTS = {**{name: {key} for name, key in PY_PRESET_KEYS.items()}, "DEFAULT": {"default"},
                     "SERVICES_DEFAULT": {"services_default", "default"}, "PARAMETER_EVENTS": {"parameters"}}
EVERY_SHARED_OBJECT = frozenset().union(*PY_SHARED_OBJECTS.values())
CPP_STANDARD_PROFILES = {
    "SensorDataQoS": "sensor_data", "SystemDefaultsQoS": "system_default",
    "ServicesQoS": "services_default", "ParametersQoS": "parameters",
    "ParameterEventsQoS": "parameter_events",
}
CPP_RMW_PROFILES = {
    "rmw_qos_profile_default": "default",
    "rmw_qos_profile_sensor_data": "sensor_data",
    "rmw_qos_profile_system_default": "system_default",
    "rmw_qos_profile_services_default": "services_default",
    "rmw_qos_profile_parameters": "parameters",
    "rmw_qos_profile_parameter_events": "parameter_events",
}

# Enum spellings: rclpy's members, the rclcpp enum classes, and the rmw C constants.
POLICY_VALUES = {
    "reliability": {"RELIABLE": RELIABLE, "BEST_EFFORT": BEST_EFFORT,
                    "BESTEFFORT": BEST_EFFORT},
    "durability": {"VOLATILE": VOLATILE, "TRANSIENT_LOCAL": TRANSIENT_LOCAL,
                   "TRANSIENTLOCAL": TRANSIENT_LOCAL},
    "liveliness": {"AUTOMATIC": AUTOMATIC, "MANUAL_BY_TOPIC": MANUAL_BY_TOPIC,
                   "MANUALBYTOPIC": MANUAL_BY_TOPIC},
    "history": {"KEEP_LAST": KEEP_LAST, "KEEP_ALL": KEEP_ALL,
                "KEEPLAST": KEEP_LAST, "KEEPALL": KEEP_ALL},
}
# The enumerators of rclcpp's policy classes, as rclcpp/qos.hpp spells them (Humble through Rolling).
CPP_ENUMERATORS = {"Reliable", "BestEffort", "Volatile", "TransientLocal", "Automatic", "ManualByTopic",
                   "SystemDefault", "BestAvailable", "Unknown"}
PY_POLICY_CLASSES = {
    "reliability": {"ReliabilityPolicy", "QoSReliabilityPolicy"},
    "durability": {"DurabilityPolicy", "QoSDurabilityPolicy"},
    "liveliness": {"LivelinessPolicy", "QoSLivelinessPolicy"},
    "history": {"HistoryPolicy", "QoSHistoryPolicy"},
}
# The members of those classes, as rclpy/qos.py spells them (Humble through Rolling); Python looks
# them up in this exact spelling. BEST_AVAILABLE exists from Jazzy on.
PY_POLICY_MEMBERS = {
    "reliability": ("SYSTEM_DEFAULT", "UNKNOWN", "RELIABLE", "BEST_EFFORT", "BEST_AVAILABLE"),
    "durability": ("SYSTEM_DEFAULT", "UNKNOWN", "TRANSIENT_LOCAL", "VOLATILE", "BEST_AVAILABLE"),
    "liveliness": ("SYSTEM_DEFAULT", "UNKNOWN", "AUTOMATIC", "MANUAL_BY_TOPIC", "BEST_AVAILABLE"),
    "history": ("SYSTEM_DEFAULT", "UNKNOWN", "KEEP_LAST", "KEEP_ALL"),
}
# Their deprecated names on Humble, Jazzy and Kilted; Lyrical and Rolling have none. The odd one
# of LivelinessPolicy, RMW_QOS_POLICY_DURABILITY_UNKNOWN, is rclpy's own spelling.
PY_POLICY_ALIASES = {
    "reliability": {"RMW_QOS_POLICY_RELIABILITY_SYSTEM_DEFAULT": "SYSTEM_DEFAULT",
                    "RMW_QOS_POLICY_RELIABILITY_RELIABLE": "RELIABLE",
                    "RMW_QOS_POLICY_RELIABILITY_BEST_EFFORT": "BEST_EFFORT",
                    "RMW_QOS_POLICY_RELIABILITY_UNKNOWN": "UNKNOWN"},
    "durability": {"RMW_QOS_POLICY_DURABILITY_SYSTEM_DEFAULT": "SYSTEM_DEFAULT",
                   "RMW_QOS_POLICY_DURABILITY_TRANSIENT_LOCAL": "TRANSIENT_LOCAL",
                   "RMW_QOS_POLICY_DURABILITY_VOLATILE": "VOLATILE",
                   "RMW_QOS_POLICY_DURABILITY_UNKNOWN": "UNKNOWN"},
    "liveliness": {"RMW_QOS_POLICY_LIVELINESS_SYSTEM_DEFAULT": "SYSTEM_DEFAULT",
                   "RMW_QOS_POLICY_LIVELINESS_AUTOMATIC": "AUTOMATIC",
                   "RMW_QOS_POLICY_LIVELINESS_MANUAL_BY_TOPIC": "MANUAL_BY_TOPIC",
                   "RMW_QOS_POLICY_DURABILITY_UNKNOWN": "UNKNOWN"},
    "history": {"RMW_QOS_POLICY_HISTORY_SYSTEM_DEFAULT": "SYSTEM_DEFAULT",
                "RMW_QOS_POLICY_HISTORY_KEEP_LAST": "KEEP_LAST",
                "RMW_QOS_POLICY_HISTORY_KEEP_ALL": "KEEP_ALL",
                "RMW_QOS_POLICY_HISTORY_UNKNOWN": "UNKNOWN"},
}


def _policy_member(policy: str, member: str) -> str:
    """Map an enum member spelling to a policy state or raise Unresolved."""
    key = member.upper()
    prefix = f"RMW_QOS_POLICY_{policy.upper()}_"
    if key.startswith(prefix):
        key = key[len(prefix):]
    key = key.replace("SYSTEMDEFAULT", "SYSTEM_DEFAULT")
    if key == "SYSTEM_DEFAULT":
        return SYSTEM_DEFAULT
    if key == "UNKNOWN":
        return UNKNOWN
    if "BEST_AVAILABLE" in key or "BESTAVAILABLE" in key:
        raise Unresolved(f"{DISTRO_SENSITIVE}: {policy} {member}")
    if key in POLICY_VALUES[policy]:
        return POLICY_VALUES[policy][key]
    raise Unresolved(f"unsupported {policy} value {member}")


@dataclass
class Endpoint:
    kind: str  # "publisher" or "subscription"
    file: str
    line: int
    language: str
    topic: Optional[str] = None
    topic_kind: str = "dynamic"  # absolute, relative, private, dynamic
    msg_type: Optional[str] = None
    qos: Optional[AuditProfile] = None
    reasons: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    # Why runtime QoS overrides may replace the declared profile, if they may.
    override_reason: Optional[str] = None
    # The QoSPolicyKind names those overrides may replace, when the call
    # states them; None when they are not known. Not part of the report.
    override_kinds: Optional[frozenset] = field(default=None, repr=False, compare=False)

    @property
    def location(self) -> str:
        return f"{self.file}:{self.line}"

    def to_dict(self) -> dict:
        return {
            "kind": self.kind, "location": self.location,
            "language": self.language, "topic": self.topic,
            "topic_kind": self.topic_kind, "msg_type": self.msg_type,
            "qos": self.qos.to_dict() if self.qos else None,
            "unresolved": list(self.reasons), "notes": list(self.notes),
            "overridable": self.override_reason is not None,
            "override_reason": self.override_reason,
        }


def classify_topic(topic: Optional[str]) -> str:
    if not topic or "{" in topic:
        return "dynamic"
    if topic.startswith("~"):
        return "private"
    if topic.startswith("/"):
        return "absolute"
    return "relative"


def _set_topic(endpoint: Endpoint, topic: Optional[str]) -> None:
    endpoint.topic = topic
    endpoint.topic_kind = classify_topic(topic)
    if endpoint.topic_kind == "dynamic":
        endpoint.reasons.append("dynamic topic" if topic is None
                                else f"topic uses substitution: {topic}")


# ---------------------------------------------------------------------------
# Compatibility evaluation
# ---------------------------------------------------------------------------

@dataclass
class Evaluation:
    status: str
    issues: list
    warnings: list
    reasons: list  # why indeterminate


def project_to_checker(profile: AuditProfile, label: str = "") -> Optional[QoSProfile]:
    """Return a qos_checker profile only for a compatibility-preserving projection.

    Every enum policy must be concrete. Unspecified durations map to 0, which
    qos_checker and rmw_dds_common both treat as "no deadline/lease". A KEEP_ALL
    profile without a depth gets a 0 sentinel: the projection is not lossless,
    but KEEP_ALL depth never takes part in the compatibility decision.
    """
    if (profile.reliability in UNDETERMINED or profile.durability in UNDETERMINED
            or profile.liveliness in UNDETERMINED or profile.history in UNDETERMINED):
        return None
    depth = profile.depth
    if depth is None:
        if profile.history != KEEP_ALL:
            return None
        depth = 0
    return QoSProfile(
        reliability=Reliability(profile.reliability),
        durability=Durability(profile.durability),
        history=History(profile.history),
        depth=depth,
        label=label,
        deadline_ms=profile.deadline_ms or 0,
        lifespan_ms=profile.lifespan_ms or 0,
        liveliness=Liveliness(profile.liveliness),
        liveliness_lease_ms=profile.liveliness_lease_ms or 0,
    )


def _check_duration(name: str, pub: Optional[int], sub: Optional[int]) -> Optional[str]:
    # rmw_dds_common: an unspecified offered value against a specified
    # requested value is an error; two specified values need offered <= requested.
    if pub is None and sub is not None:
        return f"INCOMPATIBLE {name.upper()}: publisher has no {name} but subscription requests {sub}ms"
    if pub is not None and sub is not None and sub < pub:
        return f"INCOMPATIBLE {name.upper()}: offered {pub}ms exceeds requested {sub}ms"
    return None


def _undetermined_reason(policy: str, pub: str, sub: str, strong: str, weak: str) -> Optional[str]:
    """Mirror the rmw_dds_common warning cases for one request/offer policy."""
    pub_unknown = pub in UNDETERMINED
    sub_unknown = sub in UNDETERMINED
    if pub_unknown and sub_unknown:
        return f"{policy} is {pub} on the publisher and {sub} on the subscription"
    if pub_unknown and sub == strong:
        return f"publisher {policy} is {pub}; subscription requests {strong}"
    if pub == weak and sub_unknown:
        return f"subscription {policy} is {sub}; publisher offers {weak}"
    return None


def evaluate(pub: AuditProfile, sub: AuditProfile) -> Evaluation:
    """Tri-state compatibility following Humble rmw_dds_common semantics."""
    issues = []
    if pub.reliability == BEST_EFFORT and sub.reliability == RELIABLE:
        issues.append("INCOMPATIBLE RELIABILITY: publisher BEST_EFFORT, subscription RELIABLE")
    if pub.durability == VOLATILE and sub.durability == TRANSIENT_LOCAL:
        issues.append("INCOMPATIBLE DURABILITY: publisher VOLATILE, subscription TRANSIENT_LOCAL")
    if pub.liveliness == AUTOMATIC and sub.liveliness == MANUAL_BY_TOPIC:
        issues.append("INCOMPATIBLE LIVELINESS: publisher AUTOMATIC, subscription MANUAL_BY_TOPIC")
    for name, pub_value, sub_value in (
            ("deadline", pub.deadline_ms, sub.deadline_ms),
            ("liveliness lease", pub.liveliness_lease_ms, sub.liveliness_lease_ms)):
        issue = _check_duration(name, pub_value, sub_value)
        if issue:
            issues.append(issue)

    reasons = [r for r in (
        _undetermined_reason("reliability", pub.reliability, sub.reliability, RELIABLE, BEST_EFFORT),
        _undetermined_reason("durability", pub.durability, sub.durability, TRANSIENT_LOCAL, VOLATILE),
        _undetermined_reason("liveliness", pub.liveliness, sub.liveliness, MANUAL_BY_TOPIC, AUTOMATIC),
    ) if r]

    warnings: list = []
    pub_checker = project_to_checker(pub, "publisher")
    sub_checker = project_to_checker(sub, "subscription")
    if pub_checker is not None and sub_checker is not None:
        checked = check_compatibility(pub_checker, sub_checker)
        warnings = list(checked.warnings)
        if checked.compatible != (not issues):  # pragma: no cover - consistency guard
            raise AssertionError("qos_checker and audit evaluator disagree")
        if not checked.compatible:
            issues = list(checked.issues)

    if issues:
        return Evaluation(INCOMPATIBLE, issues, warnings, reasons)
    if reasons:
        return Evaluation(INDETERMINATE, [], warnings, reasons)
    return Evaluation(COMPATIBLE, [], warnings, [])


# ---------------------------------------------------------------------------
# Python extraction (ast)
# ---------------------------------------------------------------------------

def _from_rclpy(dotted: str) -> bool:
    """True when an expanded dotted name is reached through the rclpy package.

    A profile, preset or policy class is known by what rclpy defines under that
    name (rclpy qos.py, and its re-exports in rclpy/__init__.py and node.py); a
    module of the user's own may define the same name with other values.
    """
    return dotted.split(".")[0] == "rclpy"


def _dotted(node: ast.AST) -> Optional[str]:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def _position(node: ast.AST) -> tuple:
    """Where a statement or a call starts; two statements of one line are told apart too."""
    return getattr(node, "lineno", 0), getattr(node, "col_offset", 0)


# The position of a read that happens when a function runs: after every binding of the scopes around it.
_WHEN_CALLED = (sys.maxsize, 0)


class _Scope:
    """Single-assignment lookup for one function, class or module body.

    A name is looked up in the scope that Python takes it from (home()), and a
    value is handed on with that scope and the position of its assignment: the
    names inside the value are those of the place where it was made.
    """

    def __init__(self, node: ast.AST, parent: Optional["_Scope"], rebound: Any = (),
                 type_names: frozenset = frozenset()):
        self.node = node
        self.parent = parent
        self.root: "_Scope" = self if parent is None else parent.root
        self.assign_counts: dict = {}
        self.simple: dict = {}  # name -> [(value, position)] for top-level single Assign
        self.params: set = _parameters(node) | type_names  # with the type parameters of the classes around it
        self.declared: dict = {}  # name -> ast.Global or ast.Nonlocal
        # name -> [(target or None, position)] for imports that are direct body
        # statements; imports nested in if/try/for/with are conditional.
        self.direct_imports: dict = {}
        self.imports: dict = {}  # the same for every import of the scope, the conditional ones too
        self.modules: set = set()  # names bound by `import x`, so to a module
        self.placeholders: dict = {}  # name -> how many of its bindings give it no value, see _placeholders()
        self.loop_names: set = set()  # targets of comprehensions, which global and nonlocal do not reach
        self.rebound: set = set()  # names that another scope binds through global or nonlocal
        # The calls and the nested scopes in the order of _scope_nodes(), kept
        # so that the scope is gone through once.
        self.calls: list = []
        self.nested: list = []
        body = getattr(node, "body", [])
        if isinstance(body, list):
            for stmt in body:
                if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                        and isinstance(stmt.targets[0], ast.Name)):
                    self.simple.setdefault(stmt.targets[0].id, []).append((stmt.value, _position(stmt)))
                elif (isinstance(stmt, ast.AnnAssign) and stmt.value is not None
                        and isinstance(stmt.target, ast.Name)):
                    self.simple.setdefault(stmt.target.id, []).append((stmt.value, _position(stmt)))
                elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
                    for name, target in _import_bindings(stmt):
                        self.direct_imports.setdefault(name, []).append((target, _position(stmt)))
        nested = _nested_in(node)
        for child in _scope_nodes(node):
            if isinstance(child, ast.Call):
                self.calls.append(child)
                continue
            if isinstance(child, nested):
                self.nested.append(child)
            self._record(child)
            if isinstance(child, (ast.Global, ast.Nonlocal)):
                self.declared.update(dict.fromkeys(child.names, type(child)))
            elif isinstance(child, ast.comprehension):
                self.loop_names.update(name.id for name in _target_names(child))
        for child, names in rebound:
            self._record(child, names)
            self.rebound |= names

    def _record(self, node: ast.AST, only: Optional[set] = None) -> None:
        """Count what *node* binds in this scope: *only* these names, when it stands in another one."""
        for name in _bound_names(node):
            if only is None or name in only:
                self.assign_counts[name] = self.assign_counts.get(name, 0) + 1
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for name, target in _import_bindings(node):
                if only is None or name in only:
                    self.imports.setdefault(name, []).append((target, _position(node)))
                    if isinstance(node, ast.Import):
                        self.modules.add(name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            for name in _placeholders(node):
                if only is None or name in only:
                    self.placeholders[name] = self.placeholders.get(name, 0) + 1

    def home(self, name: str) -> "_Scope":
        """The scope whose binding a read of *name* here takes; the module when none binds it."""
        scope = self
        while scope.parent is not None:
            declared = None if name in scope.loop_names else scope.declared.get(name)
            if declared is ast.Global:
                return self.root
            if declared is None and (name in scope.params or name in scope.assign_counts):
                return scope
            scope = scope.parent
        return scope

    def import_target(self, name: str, at: tuple) -> Optional[str]:
        """Return the module path a name is bound to by an import, or None.

        Imports are executed bindings: every binding of the name in the scope
        must be a direct (unconditional) import of the same target, placed
        before the use. The order is required at module level too, because
        call order is not tracked.
        """
        home = self.home(name)
        entries = home.direct_imports.get(name, ())
        if name in home.params or not entries or len(entries) != home.assign_counts.get(name, 0):
            return None
        target, first = entries[0]  # in the order of the body, so the first is the earliest
        if first >= at or any(other != target for other, _at in entries):
            return None
        return target

    def rclpy_target(self, name: str, at: tuple) -> Optional[str]:
        """Return the rclpy path every import of a name binds it to, conditional ones too, or None.

        Whichever import runs, the name is then the same class: an import in a
        try may take it by its older name (QoSReliabilityPolicy, which rclpy
        keeps for ReliabilityPolicy) or from another module of rclpy. An import
        in a scope around this one may also stand below it: a call that comes
        too early fails and uses no other object. The same holds for a module
        that is None where it cannot be imported.
        """
        home = self.home(name)
        if name in home.params:
            return None
        if home is not self:
            at = _WHEN_CALLED
        count = home.assign_counts.get(name, 0)
        if name in home.modules:
            count -= home.placeholders.get(name, 0)
        targets = [target for target, position in home.imports.get(name, [])
                   if position < at and _from_rclpy(target or "")]
        classes = {target.split(".")[-1].removeprefix("QoS") for target in targets}
        return targets[0] if len(targets) == count and len(classes) == 1 else None

    def lookup(self, name: str, at: tuple) -> tuple:
        """(value, scope, position) of the one assignment that gives *name* its value for a read at *at*."""
        home = self.home(name)
        if home is not self:
            if home.parent is not None:
                raise Unresolved(f"name '{name}' comes from an enclosing function (closure)")
            # Module constants are read when the function runs, so any single
            # top-level module assignment qualifies regardless of its position.
            at = _WHEN_CALLED
        if name in home.params:
            raise Unresolved(f"name '{name}' is a parameter")
        if name in home.rebound:
            raise Unresolved(f"name '{name}' is rebound through global or nonlocal")
        count = home.assign_counts.get(name, 0)
        if count == 0:
            raise Unresolved(f"name '{name}' is not assigned in scope")
        entries = home.simple.get(name, [])
        if count != 1 or len(entries) != 1:
            raise Unresolved(f"name '{name}' is reassigned or conditionally assigned")
        value, assigned = entries[0]
        if assigned >= at:
            raise Unresolved(f"name '{name}' is assigned after use")
        return value, home, assigned

    @functools.cached_property
    def places(self) -> tuple:
        """({id of a body statement: its index}, {name: index of the first statement that assigns it}).

        Where the statements stand, not what a name holds at one of them.
        """
        body = getattr(self.node, "body", [])
        bound: dict = {}
        for index, stmt in enumerate(body):
            for target in stmt.targets if isinstance(stmt, ast.Assign) else (
                    [stmt.target] if isinstance(stmt, ast.AnnAssign) else []):
                if isinstance(target, ast.Name):
                    bound.setdefault(target.id, index)
        return {id(stmt): index for index, stmt in enumerate(body)}, bound


_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_NESTED_SCOPES = _FUNCTIONS + (ast.ClassDef,)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def _children(node: ast.AST) -> list:
    """What ast.iter_child_nodes() yields, without two generators for each node of a file.

    Most nodes are names and constants. A constant holds no node and a name
    only its context (load, store), which nothing here asks for as a node.
    """
    if isinstance(node, (ast.Name, ast.Constant)):
        return []
    children = []
    for name in node._fields:
        value = getattr(node, name, None)
        if isinstance(value, ast.AST):
            children.append(value)
        elif isinstance(value, list):
            children += [item for item in value if isinstance(item, ast.AST)]
    return children


def _evaluated_outside(node: ast.AST) -> list:
    """What a nested scope has evaluated in the scope around it: decorators, default values, base classes."""
    outside = list(getattr(node, "decorator_list", ()))
    if isinstance(node, ast.ClassDef):
        outside += node.bases + node.keywords
    elif isinstance(node, _FUNCTIONS):
        outside += node.args.defaults + [value for value in node.args.kw_defaults if value is not None]
    elif isinstance(node, _COMPREHENSIONS):
        outside.append(node.generators[0].iter)
    return outside


def _nested_in(scope: ast.AST) -> tuple:
    """The nodes that are scopes of their own inside *scope*.

    A comprehension counts as a part of the function around it, which leaves a
    name that both bind unresolved. In a class body it is a scope of its own,
    because it does not see the names of the class.
    """
    return _NESTED_SCOPES + _COMPREHENSIONS if isinstance(scope, ast.ClassDef) else _NESTED_SCOPES


def _scope_nodes(scope: ast.AST):
    """Yield the nodes evaluated in scope, not descending into nested scopes."""
    nested = _nested_in(scope)
    outside = {id(node) for node in _evaluated_outside(scope)}
    stack = [child for child in _children(scope) if id(child) not in outside]
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, nested):
            stack += _evaluated_outside(node)
        elif isinstance(node, (ast.arguments, ast.comprehension)):
            stack += [child for child in _children(node) if id(child) not in outside]
        else:
            stack += _children(node)


def _parameters(node: ast.AST) -> set:
    """The names a function takes as arguments, and the type parameters of a function or class."""
    names = {parameter.name for parameter in getattr(node, "type_params", ())}  # Python 3.12+
    if isinstance(node, _FUNCTIONS):
        args = node.args
        names |= {arg.arg for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg)
                  if arg is not None}
    return names


def _target_names(comprehension: ast.comprehension) -> list:
    """The names a comprehension binds. They live in the comprehension, unlike those of `:=` in it."""
    return [node for node in ast.walk(comprehension.target)
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)]


def _import_bindings(node: ast.AST):
    """Yield (bound name, dotted target or None) for an import statement."""
    if isinstance(node, ast.Import):
        for alias in node.names:
            if alias.asname:
                yield alias.asname, alias.name
            else:
                head = alias.name.split(".")[0]
                yield head, head
    elif isinstance(node, ast.ImportFrom):
        for alias in node.names:
            if alias.name == "*":
                continue
            known = node.module is not None and node.level == 0
            yield alias.asname or alias.name, f"{node.module}.{alias.name}" if known else None


def _bound_names(node: ast.AST):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        yield node.name
    elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
        yield node.id
    elif isinstance(node, (ast.Import, ast.ImportFrom)):
        for alias in node.names:
            yield (alias.asname or alias.name).split(".")[0]
    elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
        yield node.name
    elif isinstance(node, ast.MatchMapping) and node.rest:
        yield node.rest


def _placeholders(node: Any) -> list:
    """The names an assignment leaves without a value: `x = None`, `x, y = None, 1` or only `x: int`."""
    found = []
    for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
        pairs = [(target, node.value)]
        if isinstance(target, (ast.Tuple, ast.List)) and isinstance(node.value, (ast.Tuple, ast.List)):
            if len(target.elts) == len(node.value.elts) and not any(
                    isinstance(item, ast.Starred) for item in target.elts + node.value.elts):
                pairs = list(zip(target.elts, node.value.elts))
        found += [name.id for name, value in pairs if isinstance(name, ast.Name) and (
            value is None or isinstance(value, ast.Constant) and value.value is None)]
    return found


_PUBLISHER_ARGUMENTS = ("msg_type", "topic", "qos_profile")
_SUBSCRIPTION_ARGUMENTS = ("msg_type", "topic", "callback", "qos_profile")
# The endpoint factories of an rclpy node: what each makes, and its arguments up to the QoS.
# LifecycleNode.create_lifecycle_publisher() is create_publisher() with another publisher class, and takes no
# other one (see _no_such_class).
ENDPOINT_FACTORIES = {"create_publisher": ("publisher", _PUBLISHER_ARGUMENTS),
                      "create_lifecycle_publisher": ("publisher", _PUBLISHER_ARGUMENTS),
                      "create_subscription": ("subscription", _SUBSCRIPTION_ARGUMENTS)}
# The keyword-only options that some supported distribution has (rclpy/node.py, Humble to Rolling):
# content_filter_options from Jazzy on, acceptable_buffer_backends from Lyrical on, subscription_class on Rolling.
_COMMON_OPTIONS = ("callback_group", "event_callbacks", "qos_overriding_options")
ENDPOINT_OPTIONS = {"publisher": (*_COMMON_OPTIONS, "publisher_class"),
                    "subscription": (*_COMMON_OPTIONS, "raw", "content_filter_options",
                                     "acceptable_buffer_backends", "subscription_class")}
# Profile attributes whose plain assignment is applied; anything else that
# changes the object makes it unresolved.
_APPLIED_FIELDS = ("reliability", "durability", "liveliness", "depth")


def _is_super(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "super"


def _misfits(call: ast.Call, kind: str, order: tuple) -> list:
    """Why the arguments of an endpoint call cannot be bound to its parameters; without the QoS that is missing."""
    given = [*order[:len(call.args)], *(keyword.arg for keyword in call.keywords)]
    found = [f"'{name}' is given twice" for name in dict.fromkeys(given) if given.count(name) > 1]
    if len(call.args) > len(order):
        found.append(f"{len(call.args)} positional arguments instead of at most {len(order)}")
    found += [f"'{name}' is missing" for name in order[:-1] if name not in given]
    return found + [f"it has no argument '{name}'" for name in dict.fromkeys(given)
                    if name not in order and name not in ENDPOINT_OPTIONS[kind]]


class PythonExtractor:
    def __init__(self, path: str, source: str):
        self.path = path
        self.tree = ast.parse(source, filename=path)
        self.endpoints: list = []
        self._parents: dict = {}
        self._uses: dict = {}
        # name -> every module path an import in this file binds it to
        self._imports: dict = {}
        self._starred: set = set()  # the modules of rclpy that `import *` takes every name from
        reads: dict = {}  # name -> every read of it in the module
        self._attributes: dict = {}  # attribute name -> every read of an attribute of that name
        declarations: list = []  # the global and nonlocal statements
        self._defines_factory = False  # some function or variable has the name of an endpoint factory
        # One traversal for all of these, in the order of ast.walk(). What a
        # read does with the object (_use) can be told once every parent is known.
        pending = deque([self.tree])
        while pending:
            node = pending.popleft()
            children = _children(node)
            for child in children:
                self._parents[id(child)] = node
            pending += children
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for name, target in _import_bindings(node):
                    if target is not None:
                        self._imports.setdefault(name, set()).add(target)
                if isinstance(node, ast.ImportFrom) and node.names[0].name == "*" and node.level == 0 and _from_rclpy(
                        node.module or ""):
                    self._starred.add(node.module)
            elif isinstance(node, ast.Name):
                if isinstance(node.ctx, ast.Load):
                    reads.setdefault(node.id, []).append(node)
                elif node.id in ENDPOINT_FACTORIES:
                    self._defines_factory = True
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name in ENDPOINT_FACTORIES:
                    self._defines_factory = True
            elif isinstance(node, ast.Attribute):
                if isinstance(node.ctx, ast.Load):
                    self._attributes.setdefault(node.attr, []).append(node)
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                declarations.append(node)
        self._reads_below: dict = {id(self.tree): reads}  # id of the module or a function -> _reads() of it
        self._tainted: Optional[dict] = None
        self._stored_reached: Optional[bool] = None
        self._handed_on: dict = {}  # attribute name -> _attribute_handed_on()
        self._names: dict = {}  # id of a function -> the names it binds, its parameters included
        self._bound: dict = {}  # id of a scope -> _bindings() of it
        self._written: dict = {}  # id of an endpoint call -> _written_here() of it
        self._declared: dict = {}  # id of a scope -> {name: ast.Global or ast.Nonlocal}
        self._rebound = self._bindings_from_other_scopes(declarations)

    def run(self) -> list:
        self._visit(self.tree, None)
        return sorted(self.endpoints, key=lambda e: e.line)

    def _holder(self, node: ast.AST) -> ast.AST:
        """The scope a statement stands in: a function, a class or the module."""
        while not isinstance(node, (*_NESTED_SCOPES, ast.Module)):
            node = self._parents[id(node)]
        return node

    @staticmethod
    def _own_bindings(scope: ast.AST) -> list:
        """[(node, the names it binds in *scope*)], without the targets of comprehensions."""
        found: list = []
        targets: set = set()
        for node in _scope_nodes(scope):
            if isinstance(node, ast.comprehension):  # always comes before the names below it
                targets.update(id(name) for name in _target_names(node))
            elif id(node) not in targets:
                names = set(_bound_names(node))
                if isinstance(node, (ast.Assign, ast.AnnAssign)):
                    names.update(_placeholders(node))  # _record() looks at the statement for them
                if names:
                    found.append((node, names))
        return found

    def _owner(self, scope: ast.AST, name: str) -> ast.AST:
        """The scope whose name a binding of *name* in *scope* sets, following global and nonlocal."""
        kind = self._declared.get(id(scope), {}).get(name)
        while kind is ast.Nonlocal and scope is not self.tree:
            scope = self._enclosing_function(self._parents[id(scope)])
            kind = self._declared.get(id(scope), {}).get(name)
            if kind is None and name not in self._names_in(scope):
                kind = ast.Nonlocal
        return self.tree if kind is ast.Global else scope

    def _names_in(self, function: ast.AST) -> set:
        """The names a function binds, its parameters included."""
        if id(function) not in self._names:
            self._names[id(function)] = _parameters(function).union(
                *(names for _node, names in self._own_bindings(function)))
        return self._names[id(function)]

    def _bindings_from_other_scopes(self, declarations: list) -> dict:
        """id of a scope -> [(node, names)]: the nodes of other scopes that bind these names of it.

        A name that a function only declares is not among them. Whether the
        function is called, and when, is not tracked.
        """
        holders = {}
        for statement in declarations:
            holder = self._holder(statement)
            holders[id(holder)] = holder
            self._declared.setdefault(id(holder), {}).update(dict.fromkeys(statement.names, type(statement)))
        found: dict = {}
        for holder in holders.values():
            declared = self._declared[id(holder)]
            for node, names in self._own_bindings(holder):
                owners: dict = {}
                for name in names & declared.keys():
                    owner = self._owner(holder, name)
                    if owner is not holder:
                        owners.setdefault(id(owner), set()).add(name)
                for owner_id, moved in owners.items():
                    found.setdefault(owner_id, []).append((node, moved))
        return found

    def _scope(self, node: ast.AST, parent: Optional[_Scope], type_names: frozenset) -> _Scope:
        return _Scope(node, parent, self._rebound.get(id(node), ()), type_names)

    def _visit(self, node: ast.AST, parent: Optional[_Scope], type_names: frozenset = frozenset()) -> None:
        scope = self._scope(node, parent, type_names)
        self._scope_endpoints(scope)
        for child in scope.nested:
            if isinstance(child, ast.ClassDef):
                # Class bodies do not form closures for methods; methods see
                # the module scope directly.
                self._visit_class(child, scope)
            else:
                self._visit(child, scope)

    def _visit_class(self, node: ast.ClassDef, module_scope: _Scope, type_names: frozenset = frozenset()) -> None:
        class_scope = self._scope(node, module_scope, type_names)
        self._scope_endpoints(class_scope)
        # What stands in the class sees its type parameters, unlike the names of its body.
        type_names = type_names | _parameters(node)
        for child in class_scope.nested:
            if isinstance(child, ast.ClassDef):
                self._visit_class(child, module_scope, type_names)
            else:
                self._visit(child, module_scope, type_names)

    def _scope_endpoints(self, scope: _Scope) -> None:
        for call in scope.calls:
            self._maybe_endpoint(call, scope)
        if scope.node is not self.tree:
            # Its own calls are done, and little of what follows asks for its reads again.
            self._reads_below.pop(id(scope.node), None)

    def _resolve(self, node: ast.AST, scope: _Scope, at: tuple, depth: int = 0,
                 chain: Optional[list] = None) -> tuple:
        """Follow single assignments to (value, the scope its names belong to, the position it was made at).

        *chain* collects (name, owning scope).
        """
        if isinstance(node, ast.Name) and scope.import_target(node.id, at) is None:
            if depth > 8:
                raise Unresolved(f"name '{node.id}' resolution is too deep")
            value, owner, assigned = scope.lookup(node.id, at)
            if chain is not None:
                chain.append((node.id, owner))
            return self._resolve(value, owner, assigned, depth + 1, chain)
        return node, scope, at

    # -- does a call reach a method written in this file? ----------------------

    def _bindings(self, scope: ast.AST) -> dict:
        """name -> every node that binds it in *scope*: from another scope and in a comprehension too."""
        if id(scope) not in self._bound:
            found: dict = {}
            for node in _scope_nodes(scope):
                for name in _bound_names(node):
                    found.setdefault(name, []).append(node)
            for node, names in self._rebound.get(id(scope), ()):
                for name in names:
                    found.setdefault(name, []).append(node)
            self._bound[id(scope)] = found
        return self._bound[id(scope)]

    def _scope_of(self, node: ast.AST) -> ast.AST:
        """The scope that *node* is evaluated in. Unlike _holder() it knows what a nested scope leaves outside."""
        while node is not self.tree:
            above = self._parents[id(node)]
            if isinstance(above, ast.arguments):
                above = self._parents[id(above)]
            if isinstance(above, _NESTED_SCOPES) and not any(node is part for part in _evaluated_outside(above)):
                return above
            node = above
        return node

    def _only_binding(self, read: ast.Name) -> tuple:
        """(the scope a name is read from, the one node that binds it there or None when it is not one)."""
        name, scope = read.id, self._scope_of(read)
        while scope is not self.tree and not (name in self._declared.get(id(scope), ())
                                              or name in self._bindings(scope) or name in _parameters(scope)):
            scope = self._enclosing_function(self._parents[id(scope)])
        scope = self._owner(scope, name)
        bound = self._bindings(scope).get(name, [])
        return scope, bound[0] if len(bound) == 1 and name not in _parameters(scope) else None

    def _class_named(self, node: ast.AST) -> Optional[ast.ClassDef]:
        """The class statement of this file that a name stands for."""
        bound = self._only_binding(node)[1] if isinstance(node, ast.Name) else None
        return bound if isinstance(bound, ast.ClassDef) else None

    def _class_around(self, function: ast.AST) -> Optional[ast.ClassDef]:
        """The class whose method *function* is."""
        if function is self.tree:
            return None
        holder = self._holder(self._parents[id(function)])
        return holder if isinstance(holder, ast.ClassDef) else None

    def _class_of(self, receiver: ast.AST) -> Optional[ast.ClassDef]:
        """The class of this file that an object is an instance of: self, Class() or a name bound once to that."""
        if isinstance(receiver, ast.Name):
            scope, bound = self._only_binding(receiver)
            if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)) and not self._bindings(scope).get(
                    receiver.id):
                first = [arg.arg for arg in scope.args.posonlyargs + scope.args.args][:1]
                static = any(_dotted(decorator) == "staticmethod" for decorator in scope.decorator_list)
                return self._class_around(scope) if first == [receiver.id] and not static else None
            assign = self._parents.get(id(bound))
            if not (isinstance(assign, ast.Assign) and assign.targets == [bound]):
                return None
            receiver = assign.value
        return self._class_named(receiver.func) if isinstance(receiver, ast.Call) else None

    def _search_order(self, first: ast.ClassDef) -> list:
        """*first* and its bases as Python searches them. A class of another file is only a name here.

        Empty for more bases than a class of a robot has, which would be gone through for each call.
        """
        order: list = []
        seen: set = set()
        pending: list = [(first, False)]
        while pending:
            found, bases_done = pending.pop()
            key = id(found) if isinstance(found, ast.ClassDef) else found
            if bases_done:
                order.append(found)
            elif key not in seen:
                seen.add(key)
                if len(seen) > 50:
                    return []
                pending.append((found, True))
                if isinstance(found, ast.ClassDef):  # the last base first, so that a shared one comes after all
                    pending += [(self._class_named(base) or ast.dump(base), False) for base in found.bases]
        return order[::-1]

    def _written_here(self, call: ast.Call) -> Optional[str]:
        """Why an endpoint call makes no endpoint that can be read from its arguments, or None.

        Only when the file shows that the call reaches a method written in it.
        A method that hands the arguments on to the class behind it changes
        nothing. Any other receiver is taken for a node.
        """
        if not self._defines_factory:
            return None
        if id(call) not in self._written:
            self._written[id(call)] = None  # for classes that name each other as their base
            self._written[id(call)] = self._find_written(call)
        return self._written[id(call)]

    def _find_written(self, call: Any) -> Optional[str]:
        name, receiver = call.func.attr, call.func.value
        beyond = _is_super(receiver)
        if beyond:
            function = self._enclosing_function(call)
            while function is not self.tree and self._class_around(function) is None:
                function = self._enclosing_function(self._parents[id(function)])
            start = self._class_around(function)
        else:
            start = self._class_of(receiver)
        for found in self._search_order(start)[beyond:] if start is not None else ():
            if not isinstance(found, ast.ClassDef):
                return None  # it may have the method
            methods = self._bindings(found).get(name, ())
            if methods and not (len(methods) == 1 and self._hands_on(methods[0], name)):
                return f"{name} is defined by class {found.name} of this file (line {methods[0].lineno})"
        return None

    def _hands_on(self, method: Any, name: str) -> bool:
        """The method passes message type, topic and QoS to the same method of super() exactly as it gets them."""
        if not isinstance(method, ast.FunctionDef) or method.decorator_list:
            return False
        order = ENDPOINT_FACTORIES[name][1]
        # The method's own parameter for each argument of *order*; None: it can only be in *args or **kwargs.
        positional = [arg.arg for arg in method.args.posonlyargs + method.args.args][1:]
        named = {arg.arg for arg in method.args.kwonlyargs}
        given = [positional[index] if index < len(positional) else argument if argument in named else None
                 for index, argument in enumerate(order)]
        rest = [arg.arg if arg is not None else None for arg in (method.args.vararg, method.args.kwarg)]
        bound = self._bindings(method)

        def untouched(node: ast.AST, parameter: Optional[str]) -> bool:
            return isinstance(node, ast.Name) and node.id == parameter and parameter not in bound

        def passes_all(call: ast.Call) -> bool:
            passed = dict(zip(order, itertools.takewhile(lambda arg: not isinstance(arg, ast.Starred), call.args)))
            passed.update((keyword.arg, keyword.value) for keyword in call.keywords if keyword.arg)
            # *args and **kwargs have to be the method's own, and to be used for nothing else.
            unpacked = [arg.value for arg in call.args if isinstance(arg, ast.Starred)], [
                keyword.value for keyword in call.keywords if keyword.arg is None]
            for values, parameter in zip(unpacked, rest):
                if values and not (len(values) == 1 and untouched(values[0], parameter)
                                   and len(self._reads(method)[parameter]) == 1):
                    return False
            if unpacked[0] and (len(call.args) != len(positional) + 1 or not isinstance(call.args[-1], ast.Starred)):
                return False
            if "qos_overriding_options" in passed and not untouched(
                    passed["qos_overriding_options"], "qos_overriding_options"):
                return False
            for argument, parameter in zip(order, given):
                if argument == "callback":
                    continue
                if parameter is None:
                    if argument in passed or not any(unpacked):
                        return False
                elif argument not in passed or not untouched(passed[argument], parameter):
                    return False
            if given[-1] is None:
                return True
            modified, escapes = self._object_uses(method, given[-1])
            return not escapes and all(change is call for change in modified)

        return any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == name
                   and _is_super(node.func.value) and passes_all(node) for node in _scope_nodes(method))

    # -- has the object changed since it was constructed? ---------------------

    def _endpoint_call(self, node: ast.AST) -> Optional[ast.Call]:
        """The endpoint factory call that receives *node* as its QoS, if any."""
        parent = self._parents.get(id(node))
        call = self._parents.get(id(parent)) if isinstance(parent, ast.keyword) else parent
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                and call.func.attr in ENDPOINT_FACTORIES):
            return None
        index = len(ENDPOINT_FACTORIES[call.func.attr][1]) - 1
        if not (parent.arg == "qos_profile" if isinstance(parent, ast.keyword)
                else len(call.args) > index and call.args[index] is node):
            return None
        return call if self._written_here(call) is None else None

    @staticmethod
    def _call_may_modify_qos(call: ast.Call) -> bool:
        """The factory may write to the profile it is given, or cannot be read.

        rclpy applies `qos_overriding_options` with setattr on the profile
        object itself, so every other user of that object sees the result.
        *args and **kwargs can carry the same option unseen.
        """
        if any(isinstance(arg, ast.Starred) for arg in call.args):
            return True
        for keyword in call.keywords:
            if keyword.arg is None:
                return True
            if keyword.arg == "qos_overriding_options" and not (
                    isinstance(keyword.value, ast.Constant) and keyword.value.value is None):
                return True
        return False

    def _use(self, node: ast.AST) -> tuple:
        """Classify one read of an expression that denotes a profile object.

        ("read", None)      an attribute of it is read
        ("endpoint", call)  it is the QoS of an endpoint factory call
        ("modified", x)     an attribute is assigned, augmented or deleted (x is
                            that attribute), or the endpoint call may write to
                            it (x is the call)
        ("alias", assign)   `name = <it>`: the same object under a variable
        ("escapes", None)   anything else: an argument to another call
                            (setattr, a helper, create_client, a message
                            filter), a method call, a container, an attribute
                            of another object, a return value. Code this audit
                            does not follow can then modify it; clients and
                            services, like endpoints, keep the object.
        """
        parent = self._parents.get(id(node))
        if isinstance(parent, ast.Attribute) and parent.value is node:
            if isinstance(parent.ctx, (ast.Store, ast.Del)):
                return "modified", parent
            user = self._parents.get(id(parent))
            if isinstance(user, ast.Call) and user.func is parent:
                return "escapes", None
            return "read", None
        call = self._endpoint_call(node)
        if call is not None:
            return ("modified", call) if self._call_may_modify_qos(call) else ("endpoint", call)
        if isinstance(parent, ast.Assign) and parent.value is node and len(
                parent.targets) == 1 and isinstance(parent.targets[0], ast.Name):
            return "alias", parent
        if isinstance(parent, ast.AnnAssign) and parent.value is node and isinstance(
                parent.target, ast.Name):
            return "alias", parent
        return "escapes", None

    def _reads(self, root: ast.AST) -> dict:
        """name -> every read of it under *root*, collected once for all the names."""
        if id(root) not in self._reads_below:
            # Of the functions only the one asked for last is kept: each holds a part of the same
            # reads, and with the depth they would add up.
            module = id(self.tree)
            self._reads_below = {module: self._reads_below[module]}
            reads: dict = {}
            for node in ast.walk(root):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                    reads.setdefault(node.id, []).append(node)
            self._reads_below[id(root)] = reads
        return self._reads_below[id(root)]

    def _object_uses(self, root: ast.AST, name: str) -> tuple:
        """(what modifies the object, whether it escapes) for a variable.

        Every read of the name under *root* is classified with _use(), nested
        functions included. An alias of a variable counts as an escape: the
        alias is not followed.
        """
        key = (id(root), name)
        if key not in self._uses:
            modified, escapes = [], False
            for node in self._reads(root).get(name, ()):
                kind, detail = self._use(node)
                if kind == "modified":
                    modified.append(detail)
                elif kind in ("alias", "escapes"):
                    escapes = True
            self._uses[key] = (modified, escapes)
        return self._uses[key]

    def _enclosing_function(self, node: ast.AST) -> ast.AST:
        current: Optional[ast.AST] = node
        while current is not None and not isinstance(
                current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.Module)):
            current = self._parents.get(id(current))
        return current if current is not None else self.tree

    # -- shared standard profiles ----------------------------------------------

    def _rclpy_names(self, node: ast.AST) -> list:
        """Every name of rclpy that a dotted expression may stand for.

        A name can be imported more than once in a file, for example as the
        same alias for different profiles in two functions. Which import is
        in force at a given use is not worked out: every one of them counts,
        so a change made through the name is recorded for each profile the
        name may stand for. So does a star import of a module of rclpy.
        """
        dotted = _dotted(node)
        if dotted is None:
            return []
        head, _, rest = dotted.partition(".")
        # A module of the user's own holds none of rclpy's shared objects.
        return [target + ("." + rest if rest else "")
                for target in [*self._imports.get(head, ()), *(f"{module}.{head}" for module in self._starred)]
                if _from_rclpy(target)]

    def _is_presets(self, node: ast.AST) -> bool:
        """*node* is the enum QoSPresetProfiles."""
        return any(name.endswith(".QoSPresetProfiles") for name in self._rclpy_names(node))

    def _is_qos_module(self, node: ast.AST) -> bool:
        """*node* is the module rclpy.qos. A name that only `from rclpy import *` binds is more often a variable."""
        return "rclpy.qos" in self._rclpy_names(node) and not (
            isinstance(node, ast.Name) and not self._is_bound_by_import(node))

    def _is_bound_by_import(self, node: ast.Name) -> bool:
        """An import binds the name in the scope that it is read from."""
        scope = self._only_binding(node)[0]
        return any(isinstance(bound, (ast.Import, ast.ImportFrom)) for bound in self._bindings(scope).get(node.id, ()))

    def _shared_keys(self, node: Any) -> set:
        """Every ("profile" | "member", key) that *node* may name.

        qos_profile_sensor_data and QoSPresetProfiles.SENSOR_DATA.value are
        one object, and an import alias or a module path is another spelling
        of it; all of them map to the same key. "member" is the enum member
        without `.value`.
        """
        if isinstance(node, ast.Subscript):
            return self._preset("member", node.slice) if self._is_presets(node.value) else set()
        if isinstance(node, ast.Call):
            return self._shared_result(node)
        if isinstance(node, ast.Attribute) and isinstance(node.value, (ast.Subscript, ast.Call)):
            member = {key for kind, key in self._shared_keys(node.value) if kind == "member"}
            return {("profile", key) for key in member} if node.attr == "value" else set()
        keys: set = set()
        for name in self._rclpy_names(node):
            parts = name.split(".")
            if parts[-1] in PY_SHARED_OBJECTS:
                keys.update(("profile", key) for key in PY_SHARED_OBJECTS[parts[-1]])
            elif len(parts) >= 3 and parts[-3] == "QoSPresetProfiles" and parts[-1] == "value":
                keys.update(("profile", key) for key in PY_PRESET_OBJECTS.get(parts[-2], ()))
            elif len(parts) >= 2 and parts[-2] == "QoSPresetProfiles":
                keys.update(("member", key) for key in PY_PRESET_OBJECTS.get(parts[-1], ()))
        return keys

    def _shared_result(self, call: ast.Call) -> set:
        """What a call returns that asks the enum, or getattr(), for a shared profile."""
        if self._is_presets(call.func):  # the member that has the given profile
            return self._preset("member", None)
        if isinstance(call.func, ast.Attribute) and call.func.attr == "get_from_short_key" and self._is_presets(
                call.func.value):
            given = [*call.args, *(keyword.value for keyword in call.keywords if keyword.arg == "name")]
            return self._preset("profile", given[0] if given else None, str.upper)
        if self._reads_by_name(call):
            name: Any = call.args[1]
            if self._is_presets(call.args[0]):
                return self._preset("member", name)
            return {("profile", key) for key in PY_SHARED_OBJECTS.get(name.value, ())} if self._is_qos_module(
                call.args[0]) else set()
        return set()

    @staticmethod
    def _reads_by_name(call: ast.Call) -> bool:
        """getattr() with a literal name that is not the one of the enum: the same as that attribute."""
        return isinstance(call.func, ast.Name) and call.func.id == "getattr" and len(call.args) > 1 and isinstance(
            call.args[1], ast.Constant) and call.args[1].value != "QoSPresetProfiles"

    @staticmethod
    def _preset(kind: str, name: Any, spelled: Any = str) -> set:
        """The preset asked for by *name*: any of them unless the name is a literal."""
        keys: Iterable = EVERY_SHARED_OBJECT
        if isinstance(name, ast.Constant) and isinstance(name.value, str):
            keys = PY_PRESET_OBJECTS.get(spelled(name.value), ())
        return {(kind, key) for key in keys}

    def _gives_every_profile(self, node: ast.AST) -> bool:
        """The enum or the module rclpy.qos is used so that any shared profile may be reached through the result.

        A preset that _shared_keys() names is judged where it stands, and a test
        or an annotation reaches none.
        """
        if not isinstance(getattr(node, "ctx", None), ast.Load) or not (
                self._is_presets(node) or self._is_qos_module(node)):
            return False
        parent: Any = self._parents.get(id(node))
        user = self._parents.get(id(parent))
        if isinstance(parent, ast.Attribute):
            if parent.attr == "get_from_short_key":
                return not (isinstance(user, ast.Call) and user.func is parent)
            if parent.attr == "__members__":
                return not isinstance(user, ast.Compare)
            return parent.attr.startswith("__") and parent.attr not in ("__name__", "__doc__", "__module__")
        if isinstance(parent, ast.Subscript) and parent.value is node:
            return False
        if isinstance(parent, ast.Call) and (parent.func is node or isinstance(parent.func, ast.Name) and (
                parent.func.id in ("isinstance", "issubclass", "hasattr", "len") or self._reads_by_name(parent))):
            return False
        while isinstance(parent, ast.BoolOp):
            node, parent = parent, self._parents.get(id(parent))
        if isinstance(parent, (ast.Compare, ast.UnaryOp, ast.Expr)) or node is getattr(parent, "test", None):
            return False
        while isinstance(parent, ast.expr):  # Optional[QoSPresetProfiles]
            node, parent = parent, self._parents.get(id(parent))
        return not (isinstance(parent, ast.arg) or node is getattr(parent, "returns", None)
                    or node is getattr(parent, "annotation", None))

    def _shared_taint(self) -> dict:
        """key -> calls and other uses that may have changed that shared profile.

        One pass over the module, with the same classification as a variable.
        The value lists what taints the key: an endpoint call that may write
        to the profile (so that call itself can still be judged), or None for
        anything that taints every use.
        """
        if self._tainted is None:
            tainted: dict = {}
            for node in ast.walk(self.tree):
                if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript, ast.Call)):
                    for kind, key in sorted(self._shared_keys(node)):
                        tainted.setdefault(key, []).extend(self._taints(node, kind))
                    if self._gives_every_profile(node):
                        for key in EVERY_SHARED_OBJECT:
                            tainted.setdefault(key, []).append(None)
            self._tainted = tainted
        return self._tainted

    def _taints(self, node: ast.AST, kind: str) -> list:
        """What one occurrence of a shared profile, or of its enum member, taints."""
        parent = self._parents.get(id(node))
        if isinstance(getattr(node, "ctx", None), (ast.Store, ast.Del)):
            return [None]  # rebound or deleted
        if kind == "member":
            # `.value` is classified as the profile; reading another
            # attribute of the member, such as `.name`, is harmless.
            reads = isinstance(parent, ast.Attribute) and parent.value is node and isinstance(
                parent.ctx, ast.Load)
            user = self._parents.get(id(parent)) if reads else None
            if not reads or (isinstance(user, ast.Call) and user.func is parent):
                return [None]
            return []
        use, detail = self._use(node)
        if use == "modified":
            return [detail if isinstance(detail, ast.Call) else None]
        if use == "escapes":
            return [None]
        if use == "alias" and self._alias_handed_on(detail):
            return [None]
        return []

    def _alias_handed_on(self, assign: Any) -> bool:
        """Whether the object of `name = <object>` may be changed through that name.

        The name is searched in the scope it lives in, which global and
        nonlocal move. A class attribute is also read as `self.name`.
        """
        target: Any = assign.targets[0] if isinstance(assign, ast.Assign) else assign.target
        name = target.id
        owner = self._owner(self._holder(assign), name)
        if isinstance(owner, ast.ClassDef) and self._attribute_handed_on(name):
            return True
        modified, escapes = self._object_uses(self._enclosing_function(owner), name)
        return bool(modified or escapes)

    def _attribute_handed_on(self, name: str) -> bool:
        """Some `<object>.<name>` in this module is more than read or given to an endpoint.

        Which object it belongs to is not tracked. A variable that takes the
        attribute is followed, another class attribute is not.
        """
        if name not in self._handed_on:
            self._handed_on[name] = any(
                use in ("modified", "escapes") or use == "alias" and (
                    isinstance(self._holder(detail), ast.ClassDef) or self._alias_handed_on(detail))
                for use, detail in map(self._use, self._attributes.get(name, ())))
        return self._handed_on[name]

    def _stored_profile_reached(self) -> bool:
        """Some `<object>.qos_profile` in this module is more than read.

        Publishers, subscriptions, clients and services keep the profile they
        were created with, so `pub.qos_profile.reliability = ...` changes an
        object some variable or shared name also refers to. Which one is not
        tracked; the caller treats every profile reached through a name as
        unknown. Reading an attribute of it, or passing it on as an endpoint's
        QoS, changes nothing.
        """
        if self._stored_reached is None:
            self._stored_reached = any(self._use(node)[0] in ("modified", "alias", "escapes")
                                       for node in self._attributes.get("qos_profile", ()))
        return self._stored_reached

    def _applied_changes(self, name: str, owner: _Scope, scope: _Scope,
                         call: Optional[ast.Call], fresh: bool) -> list:
        """Attribute assignments that have certainly run before this use.

        Returns [(attribute, value node, its position)] in execution order, or
        raises Unresolved when the object may differ from what its constructor
        says.
        """
        root = self.tree if isinstance(owner.node, ast.Module) else owner.node
        modified, escapes = self._object_uses(root, name)
        # An endpoint whose own options may rewrite its profile keeps its
        # declared baseline; it is the other users of the object that cannot.
        modified = [item for item in modified if item is not call]
        if escapes:
            raise Unresolved(f"'{name}' is aliased or passed to another call, "
                             "so its QoS may have changed")
        if not modified:
            return []
        changed = Unresolved(f"'{name}' is modified after construction")
        body = getattr(owner.node, "body", None)
        if not (fresh and call is not None and owner is scope and isinstance(body, list)
                and isinstance(owner.node, (ast.FunctionDef, ast.AsyncFunctionDef))):
            # A module object can be changed by any function before this one
            # runs; a shared or aliased profile is not this function's alone.
            raise changed

        def position(node: ast.AST) -> Optional[int]:
            """Index of the body statement holding *node*, if it runs in place."""
            while True:
                parent = self._parents.get(id(node))
                if parent is None or isinstance(node, ast.GeneratorExp):
                    return None  # a generator body runs when it is consumed
                if parent is owner.node:
                    break
                node = parent
            return statements.get(id(node))

        statements, first_bound = owner.places
        use = position(call)
        bound = first_bound.get(name)
        if use is None or bound is None:
            raise changed
        applied = []
        for target in modified:
            stmt = self._parents.get(id(target))
            index = statements.get(id(stmt))
            # Only a plain `name.field = value` statement of this body is read.
            # Inside a branch, a loop or a nested function it may or may not
            # have run; an augmented assignment or a deletion is not a value,
            # and neither is another endpoint call that may write to it.
            if not (isinstance(target, ast.Attribute) and isinstance(stmt, ast.Assign)
                    and stmt.targets == [target]
                    and target.attr in _APPLIED_FIELDS and index is not None
                    and bound < index != use):
                raise changed
            if index < use:
                applied.append((index, target.attr, stmt.value, _position(stmt)))
        return [change for _index, *change in sorted(applied, key=lambda item: item[0])]

    def _maybe_endpoint(self, call: ast.Call, scope: _Scope) -> None:
        if not isinstance(call.func, ast.Attribute):
            return
        if call.func.attr not in ENDPOINT_FACTORIES:
            return
        kind, order = ENDPOINT_FACTORIES[call.func.attr]
        at = _position(call)
        endpoint = Endpoint(kind, self.path, call.lineno, "python")
        self.endpoints.append(endpoint)
        written_here = self._written_here(call)
        if written_here is not None:
            endpoint.reasons.append(written_here)
            return
        if any(isinstance(a, ast.Starred) for a in call.args) or any(
                k.arg is None for k in call.keywords):
            endpoint.reasons.append("call uses *args/**kwargs")
            return
        args: dict = dict(zip(order, call.args))
        for keyword in call.keywords:
            args.setdefault(keyword.arg or "", keyword.value)
        # Such a call raises an error, or it is one of another class: no profile is certain then.
        misfits = _misfits(call, kind, order)
        misfits += self._no_such_class(call.func.attr, args.get(f"{kind}_class"), scope, at)
        if misfits:
            endpoint.reasons.append(f"the arguments do not fit rclpy's {call.func.attr}(): {', '.join(misfits)}")
        overriding = args.get("qos_overriding_options")
        if overriding is not None and not (isinstance(overriding, ast.Constant) and overriding.value is None):
            endpoint.override_reason = f"runtime QoS override enabled on {kind} {endpoint.location}"
            endpoint.override_kinds = self._override_kinds(overriding, scope, at)

        type_node = args.get("msg_type")
        endpoint.msg_type = self._msg_type(type_node, scope, at) if type_node is not None else None
        if endpoint.msg_type is None:
            endpoint.reasons.append("message type not statically resolvable")

        topic_node = args.get("topic")
        topic = None
        if topic_node is not None:
            try:
                resolved = self._resolve(topic_node, scope, at)[0]
                if isinstance(resolved, ast.Constant) and isinstance(resolved.value, str):
                    topic = resolved.value
            except Unresolved:
                topic = None
        _set_topic(endpoint, topic)

        if misfits:
            return
        qos_node = args.get("qos_profile")
        if qos_node is None:
            endpoint.reasons.append("QoS argument missing")
            return
        try:
            endpoint.qos = self._qos(qos_node, scope, at, call)
        except Unresolved as exc:
            endpoint.reasons.append(f"QoS: {exc}")

    def _no_such_class(self, factory: str, given: Optional[ast.AST], scope: _Scope, at: tuple) -> list:
        """Why the publisher_class or subscription_class of an endpoint call makes rclpy raise TypeError.

        create_lifecycle_publisher() passes its own class on. It refuses the argument on Humble and Jazzy, and
        every value but a false one from Kilted on (rclpy/lifecycle/node.py), so a value that may be a class gives
        no endpoint anywhere. The other factories call what they are given, which a constant does not allow.
        """
        if given is None:
            return []
        try:
            value: Optional[ast.AST] = self._resolve(given, scope, at)[0]
        except Unresolved:
            value = None
        if factory == "create_lifecycle_publisher":
            return [] if isinstance(value, ast.Constant) and not value.value else [
                "'publisher_class' is not shown to be None, and rclpy refuses any class there"]
        option = "subscription_class" if factory == "create_subscription" else "publisher_class"
        return [f"'{option}' is no class"] if isinstance(value, ast.Constant) else []

    def _override_kinds(self, node: ast.AST, scope: _Scope, at: tuple) -> Optional[frozenset]:
        """The policy kinds an options object written in the call lets overrides replace.

        Only rclpy's QoSOverridingOptions written in the call, without a
        callback, states them: with_default_policies() declares HISTORY, DEPTH
        and RELIABILITY (rclpy qos_overriding_options.py, Humble to Rolling),
        and the constructor declares the kinds listed in policy_kinds. Any
        other options object leaves them unknown.
        """
        if not isinstance(node, ast.Call):
            return None
        written = _dotted(node.func)
        if written is None:
            return None
        expanded, from_rclpy = self._expand(written, scope, at)
        if not from_rclpy:
            return None
        if expanded.split(".")[-2:] == ["QoSOverridingOptions", "with_default_policies"]:
            return None if node.args or node.keywords else frozenset({"HISTORY", "DEPTH", "RELIABILITY"})
        if expanded.split(".")[-1] != "QoSOverridingOptions":
            return None
        given = list(node.args) + [k.value for k in node.keywords if k.arg == "policy_kinds"]
        if len(given) != 1 or len(node.args) + len(node.keywords) != 1:
            return None  # a callback, an entity id or ** arguments: not followed
        listed = given[0]
        if not isinstance(listed, (ast.List, ast.Tuple, ast.Set)):
            return None
        kinds = set()
        for element in listed.elts:
            name = _dotted(element)
            if name is None or "." not in name:
                return None
            expanded, from_rclpy = self._expand(name, scope, at)
            parts = expanded.split(".")
            if not from_rclpy or parts[-2] != "QoSPolicyKind":
                return None
            kinds.add(parts[-1])
        return frozenset(kinds)

    def _not_from_rclpy(self, written: str, expanded: str, scope: _Scope) -> str:
        """Why a name of rclpy's QoS vocabulary is not taken as rclpy's own.

        A name no import binds by name (a star import, or a definition in the
        module), or whose imports do not agree, has an origin this reading does
        not follow.
        """
        if written != expanded:
            return f"{expanded} is not imported from rclpy"
        head = written.partition(".")[0]
        home = scope.home(head)
        if head in home.params:
            return f"'{head}' in {written} is a parameter, not an import"
        if head in home.assign_counts and head not in home.imports:
            return f"'{head}' in {written} is bound without an import"
        if head in self._imports:
            return f"which import binds {written} is not known"
        return f"{written} is not imported by name from rclpy"

    @staticmethod
    def _expand(dotted: str, scope: _Scope, at: tuple) -> tuple:
        """(the name with an imported name at its head replaced, whether an import takes it from rclpy).

        The spelling alone does not tell: `rclpy` can also be a parameter, a
        variable or a module of the user's own package.
        """
        head, _, rest = dotted.partition(".")
        target = scope.import_target(head, at) or scope.rclpy_target(head, at)
        if target is None:
            return dotted, False
        return target + ("." + rest if rest else ""), _from_rclpy(target)

    def _msg_type(self, node: ast.AST, scope: _Scope, at: tuple) -> Optional[str]:
        dotted = _dotted(node)
        if dotted is None or scope.import_target(dotted.partition(".")[0], at) is None:
            return None
        parts = self._expand(dotted, scope, at)[0].split(".")
        if len(parts) == 3 and parts[1] == "msg":
            return f"{parts[0]}/msg/{parts[2]}"
        return None

    def _qos(self, node: ast.AST, scope: _Scope, at: tuple,
             call: Optional[ast.Call] = None) -> AuditProfile:
        chain: list = []
        node, made_in, made_at = self._resolve(node, scope, at, chain=chain)
        profile = self._profile(node, made_in, made_at, call)
        if isinstance(node, ast.Constant):
            return profile  # an integer depth cannot be modified in place
        if (chain or _dotted(node) is not None) and self._stored_profile_reached():
            # A profile written in the call itself is shared with nothing else.
            raise Unresolved("a profile kept by an endpoint, client or service is modified or "
                             "passed on in this module (.qos_profile), so a profile reached "
                             "through a name may have changed")
        fresh = isinstance(node, ast.Call) and len(chain) == 1
        for name, owner in chain:
            for attribute, value, changed_at in self._applied_changes(name, owner, scope, call, fresh):
                if attribute == "depth":
                    resolved = self._resolve(value, scope, changed_at)[0]
                    if not (isinstance(resolved, ast.Constant) and isinstance(resolved.value, int)
                            and not isinstance(resolved.value, bool)):
                        raise Unresolved(f"'{name}.depth' is not assigned a literal integer")
                    profile.depth = resolved.value
                else:
                    setattr(profile, attribute, self._policy(attribute, value, scope, changed_at))
        return profile

    def _profile(self, node: ast.AST, scope: _Scope, at: tuple,
                 call: Optional[ast.Call] = None) -> AuditProfile:
        """The profile an already resolved expression constructs or names."""
        if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool):
            profile = _standard("default")
            profile.depth = node.value
            profile.source = f"depth {node.value}"
            return profile
        dotted = _dotted(node)
        if dotted is not None:
            if any(source is not call
                   for _kind, key in self._shared_keys(node)
                   for source in self._shared_taint().get(key, ())):
                raise Unresolved(f"shared profile {dotted} is modified, aliased or passed to "
                                 "another call in this module")
            written = dotted
            dotted, from_rclpy = self._expand(written, scope, at)
            last = dotted.split(".")[-1]
            parts = dotted.split(".")
            known = (last in PY_STANDARD_PROFILES or last == "qos_profile_best_available"
                     or (len(parts) >= 3 and parts[-3] == "QoSPresetProfiles"))
            if known and not from_rclpy:
                raise Unresolved(self._not_from_rclpy(written, dotted, scope))
            if last in PY_STANDARD_PROFILES:
                return _standard(PY_STANDARD_PROFILES[last])
            if last == "qos_profile_best_available":
                raise Unresolved(f"{DISTRO_SENSITIVE}: {last}")
            if len(parts) >= 3 and parts[-3] == "QoSPresetProfiles" and parts[-1] == "value":
                if parts[-2] in PY_PRESET_KEYS:
                    return _standard(PY_PRESET_KEYS[parts[-2]])
                if "BEST_AVAILABLE" in parts[-2]:
                    raise Unresolved(f"{DISTRO_SENSITIVE}: QoSPresetProfiles.{parts[-2]}")
            raise Unresolved(f"unrecognized QoS expression {dotted}")
        if isinstance(node, ast.Call) and _dotted(node.func) is not None:
            written = _dotted(node.func) or ""
            expanded, from_rclpy = self._expand(written, scope, at)
            if expanded.split(".")[-1] == "QoSProfile":
                if not from_rclpy:
                    raise Unresolved(self._not_from_rclpy(written, expanded, scope))
                return self._qos_profile_call(node, scope, at)
        raise Unresolved("QoS expression is not statically resolvable")

    def _qos_profile_call(self, call: ast.Call, scope: _Scope, at: tuple) -> AuditProfile:
        if call.args or any(k.arg is None for k in call.keywords):
            raise Unresolved("QoSProfile uses positional or ** arguments")
        profile = _standard("default")
        profile.source = "QoSProfile"
        given = {k.arg: k.value for k in call.keywords}
        if len(given) < len(call.keywords):
            raise Unresolved("QoSProfile is given the same argument twice")
        if "history" not in given and "depth" not in given:
            raise Unresolved("QoSProfile without history or depth")
        for key, value in given.items():
            if key in POLICY_VALUES:
                setattr(profile, key, self._policy(key, value, scope, at))
            elif key == "depth":
                resolved = self._resolve(value, scope, at)[0]
                if not (isinstance(resolved, ast.Constant) and isinstance(resolved.value, int)
                        and not isinstance(resolved.value, bool)):
                    raise Unresolved("QoSProfile depth is not a literal integer")
                profile.depth = resolved.value
            else:
                # deadline, lifespan, liveliness_lease_duration and others are
                # not parsed in this version; never assume their values.
                raise Unresolved(f"QoSProfile argument '{key}' is not parsed")
        # rclpy (Humble+) raises InvalidQoSProfileException for an explicit
        # KEEP_LAST without depth; otherwise an omitted depth keeps the
        # rmw default, which KEEP_ALL ignores.
        if "history" in given and "depth" not in given and profile.history == KEEP_LAST:
            raise Unresolved("invalid QoSProfile: KEEP_LAST without depth "
                             "(rclpy raises InvalidQoSProfileException)")
        return profile

    def _policy(self, policy: str, node: ast.AST, scope: _Scope, at: tuple) -> str:
        node, scope, at = self._resolve(node, scope, at)
        dotted = _dotted(node)
        if dotted is None or "." not in dotted:
            raise Unresolved(f"{policy} is not an enum member")
        written = dotted
        dotted, from_rclpy = self._expand(written, scope, at)
        cls, member = dotted.split(".")[-2:]
        if cls not in PY_POLICY_CLASSES[policy]:
            raise Unresolved(f"{policy} uses {dotted}")
        if not from_rclpy:
            raise Unresolved(f"{policy}: {self._not_from_rclpy(written, dotted, scope)}")
        name = PY_POLICY_ALIASES[policy].get(member, member)
        if name not in PY_POLICY_MEMBERS[policy]:
            raise Unresolved(f"unsupported {policy} value {member}")
        return _policy_member(policy, name)


# ---------------------------------------------------------------------------
# C++ extraction (lexical, no external parser)
# ---------------------------------------------------------------------------

@dataclass
class Token:
    kind: str  # ident, string, char, number, punct
    text: str  # as written: the quotes of a literal keep its content from being taken for code
    line: int
    value: Optional[str] = None  # what a string stands for; None when that is not certain


# A backslash at the end of a line joins the next one, also with blanks after it (GCC, Clang, C++23).
_LINE_JOIN = re.compile(r"\\[ \t\f\v\r]*\n")
_CPP_TOKEN = re.compile(r"""
    (?P<skip>[^\S\n]+|//[^\n]*|/\*.*?(?:\*/|\Z))
  | (?P<newline>\n)
  | (?P<raw>(?:u8|[uUL])?R(?="))
  | (?P<string>(?:u8)?"(?:[^"\\\n]+|\\[^\n])*(?P<closed>")?)
  | (?P<char>'(?:[^'\\\n]+|\\[^\n])*'?)
  | (?P<ident>[^\W\d]\w*)
  | (?P<number>\d(?:[eEpP][+-]|'\w|[\w.])*)
  | (?P<punct>::|->|%:|.)
""", re.VERBOSE | re.DOTALL)
_RAW_STRING = re.compile(r'"([^\s()\\]{0,16})\(')
_ESCAPE = re.compile(r"\\(?:([0-7]{1,3})|(?:x([0-9a-fA-F]+)|u([0-9a-fA-F]{4})|U([0-9a-fA-F]{8}))|(.))")
_SIMPLE_ESCAPES = dict(zip("'\"?\\abfnrtv", "'\"?\\\a\b\f\n\r\t\v"))


def _string_value(body: str) -> Optional[str]:
    """The characters that the text between the quotes stands for.

    None for an escape that is not standard, for one outside ASCII, whose bytes
    depend on the compiler, and for a NUL: a topic name ends there.
    """
    def character(match: "re.Match") -> str:
        octal, simple = match[1], match[5]
        if simple:
            return _SIMPLE_ESCAPES.get(simple, "\0")
        code = int(octal, 8) if octal else int(match[2] or match[3] or match[4], 16)
        return chr(code) if code < 0x80 else "\0"

    value = _ESCAPE.sub(character, body)
    return None if "\0" in value else value


def _cpp_lines(source: str) -> list:
    """The tokens of each logical line, without comments.

    Positions are those of the joined text. A raw string is the exception: it
    keeps what it holds, so it is read from *source* itself.
    """
    parts: list = []
    joins: list = []    # where the joined text goes on after a join
    before: list = []   # the same place in *source*, at the start of what the join takes out
    removed = [0]       # how much the first n joins take out
    end = 0
    for join in _LINE_JOIN.finditer(source):
        parts.append(source[end:join.start()])
        before.append(join.start())
        joins.append(join.start() - removed[-1])
        end = join.end()
        removed.append(end - join.start() + removed[-1])
    text = "".join(parts) + source[end:]

    lines: list = [[]]
    pos, line, counted = 0, 1, 0
    while pos < len(text):
        match = _CPP_TOKEN.match(text, pos)
        assert match is not None  # the last alternative takes any character
        kind, start, pos = str(match.lastgroup), pos, match.end()
        if kind == "skip":
            continue
        if kind == "newline":
            if lines[-1]:
                lines.append([])
            continue
        origin = start + removed[bisect_right(joins, start)]
        line += source.count("\n", counted, origin)
        counted = origin
        written, value = match[0], None
        if kind == "raw":
            quote = pos + removed[bisect_right(joins, pos)]
            opening = _RAW_STRING.match(source, quote)
            if opening:
                kind = "string"
                close = source.find(")" + opening[1] + '"', opening.end())
                stop = len(source) if close < 0 else close + len(opening[1]) + 2
                written = source[origin:stop]
                if close >= 0 and "\0" not in written:
                    value = source[opening.end():close]
                pos = stop - removed[bisect_left(before, stop)]
            else:
                kind = "ident"
        elif kind == "string" and match["closed"]:
            value = _string_value(written[written.index('"') + 1:-1])
        lines[-1].append(Token(kind, written, line, value))
    return lines


def _condition(name: str, tokens: list) -> Optional[bool]:
    """Whether the group after this directive is compiled, as far as its condition alone says it."""
    if name == "else":
        return True
    middle = len(tokens) // 2
    texts = [t.text for t in tokens]
    if (name not in ("if", "elif") or not tokens
            or texts[:middle] != ["("] * middle or texts[middle + 1:] != [")"] * middle):
        return None
    if texts[middle] in ("true", "false"):
        return texts[middle] == "true"
    number = _int_literal(texts[middle])
    return None if number is None else number != 0


@dataclass
class _Conditional:
    """An #if whose #endif has not come yet."""
    off: bool = False      # the current group is not compiled
    chosen: bool = False   # a group is compiled for certain, so no later one is
    open: bool = False     # a condition is not known; its directives stay among the tokens


def tokenize_cpp(source: str) -> list:
    """Tokens of the code that the preprocessor leaves in, for conditions that are literals.

    The groups of any other condition are all kept, with their directives.
    When a conditional has no end, no condition of the file is judged: the
    code after it must not disappear unseen.
    """
    lines = _cpp_lines(source)
    tokens: list = []
    conditionals: list = []
    for line in lines:
        name = line[1].text if len(line) > 1 and line[0].text in ("#", "%:") else ""
        off = bool(conditionals) and conditionals[-1].off
        opens = name in ("if", "ifdef", "ifndef")
        if opens:
            conditionals.append(_Conditional(chosen=off))
        if not conditionals or not (opens or name in ("elif", "elifdef", "elifndef", "else", "endif")):
            if not off:
                tokens += line
            continue
        current = conditionals[-1]
        if name == "endif":
            conditionals.pop()
        elif current.chosen:
            current.off = True
        else:
            holds = _condition(name, line[2:])
            current.off, current.chosen = holds is False, bool(holds)
            current.open = current.open or holds is None
        if current.open:
            tokens += line
    return [t for line in lines for t in line] if conditionals else tokens


def _is_string_literal(tokens: list) -> bool:
    return bool(tokens) and all(t.kind == "string" for t in tokens)


DEFAULT_OPTIONS_TYPES = {"PublisherOptions", "PublisherOptionsWithAllocator",
                         "SubscriptionOptions", "SubscriptionOptionsWithAllocator"}


def _after_rclcpp(texts: list) -> int:
    """Where the name starts in an expression that may begin with `rclcpp::` or `::rclcpp::`."""
    start = 1 if texts[:1] == ["::"] else 0
    return start + 2 if texts[start:start + 2] == ["rclcpp", "::"] else 0


def _is_default_construction(texts: list) -> bool:
    """`()` or `{}` after the name of a type, which may have a balanced (possibly nested) template argument list."""
    pos = 0
    if pos < len(texts) and texts[pos] == "<":
        depth = 0
        while pos < len(texts):
            if texts[pos] == "<":
                depth += 1
            elif texts[pos] == ">":
                depth -= 1
                if depth == 0:
                    break
            pos += 1
        else:
            return False
        pos += 1
    return texts[pos:] in (["(", ")"], ["{", "}"])


_INTEGER_FORMS = ((16, re.compile(r"0[xX]([0-9a-fA-F]+)")), (2, re.compile(r"0[bB]([01]+)")),
                  (8, re.compile(r"(0[0-7]*)")), (10, re.compile(r"([1-9][0-9]*)")))


def _int_literal(text: str) -> Optional[int]:
    """Value of a C++ integer literal; None for anything else, also a value beyond 64 bits."""
    digits = text.replace("'", "").rstrip("uUlLzZ")
    if len(digits) > 66:  # more than any 64-bit value needs; Python refuses to convert very long ones
        return None
    for base, form in _INTEGER_FORMS:
        match = form.fullmatch(digits)
        if match:
            value = int(match[1], base)
            return value if value < 2 ** 64 else None
    return None


# No operand starts with one of these, so a ">" in front of it is no comparison. Only "(" can
# be both: `a<b, c>(d)` is read as a template, as C++ does when a names one.
_AFTER_TEMPLATE_LIST = {"", ",", ")", "]", "}", ":", "?", "::", "{", "("}


def _template_brackets(tokens: list) -> dict:
    """index -> 1 or -1 for the "<" and ">" around template arguments; of nested lists, the outer one at least.

    The first ">" in the same bracket ends the list after a name, or shows that
    its "<" is an operator. A list in front of anything else than the above is
    not recognised; its commas then separate arguments.
    """
    found: dict = {}
    still_open: list = [[]]  # the "<" of each bracket around the token
    for i, tok in enumerate(tokens):
        following = tokens[i + 1].text if i + 1 < len(tokens) else ""
        if tok.text in BRACKETS:
            still_open.append([])
        elif tok.text in CLOSING:
            if len(still_open) > 1:
                still_open.pop()
        elif tok.text == "<" and i and tokens[i - 1].kind == "ident" and following not in ("<", "="):
            still_open[-1].append(i)
        elif tok.text == ">" and still_open[-1]:
            start = still_open[-1].pop()
            if following in _AFTER_TEMPLATE_LIST:
                found[start], found[i] = 1, -1
    return found


def _split_args(tokens: list) -> list:
    """The arguments that commas outside any bracket separate."""
    args: list = []
    current: list = []
    depth = 0
    template = _template_brackets(tokens)
    for i, tok in enumerate(tokens):
        depth += template.get(i, 0)
        if tok.text in BRACKETS:
            depth += 1
        elif tok.text in CLOSING:
            depth -= 1
        if tok.text == "," and depth == 0:
            args.append(current)
            current = []
        else:
            current.append(tok)
    if current:
        args.append(current)
    return args


def _policy_argument(policy: str, tokens: list) -> str:
    """The policy that the argument of .reliability() and the like is.

    Only one enumerator of rmw or rclcpp, in its exact spelling: a variable, a
    condition or a name of another namespace has a value that is not read here.
    Whether the file gives the first name another meaning is for the caller to check.
    """
    name = "".join(t.text for t in tokens)
    member = tokens[-1].text
    qualifier = name[:-len(member)]
    if qualifier.startswith("::"):
        qualifier = qualifier[2:]
    if member.startswith(f"RMW_QOS_POLICY_{policy.upper()}_") and member == member.upper():
        known = qualifier in ("", f"rmw_qos_{policy}_policy_t::")
    else:
        known = member in CPP_ENUMERATORS and qualifier in (
            f"{policy.capitalize()}Policy::", f"rclcpp::{policy.capitalize()}Policy::")
    if not known:
        raise Unresolved(f"{policy} from variable or expression '{name}'")
    return _policy_member(policy, member)


BRACKETS = {"(": ")", "[": "]", "{": "}"}
CLOSING = set(BRACKETS.values())


class CppNames:
    """What the names of rclcpp mean where they stand without `rclcpp::`.

    A name counts as the one of rclcpp after `using rclcpp::QoS;`, after
    `using namespace rclcpp;`, and as an alias whose type is written out. A
    function, a variable, a parameter or a type of that name hides it. This is
    no parser: a declaration is told by the tokens on both sides of the name,
    and one that cannot be placed counts as another thing of that name. What
    an included header declares is not seen.
    """

    NAMES = {"QoS", "KeepLast", "KeepAll", *CPP_STANDARD_PROFILES, *DEFAULT_OPTIONS_TYPES}
    # These count without a `using` too, unless the file declares something of that name: those of rmw stand
    # outside of every namespace, and a policy type of rclcpp is taken for it as before.
    VALUES = set(CPP_RMW_PROFILES)  # and RMW_QOS_POLICY_...
    GIVEN = VALUES | {name for policy in ("reliability", "durability", "liveliness")
                      for name in (f"{policy.capitalize()}Policy", f"rmw_qos_{policy}_policy_t")}
    # A name after one of these words is used. After any other word, such as `auto` or a type, it is declared.
    BEFORE_USE = {"using", "typedef", "return", "co_return", "co_yield", "co_await", "throw", "else", "do", "case",
                  "new", "const", "constexpr", "static", "inline", "volatile", "mutable", "thread_local", "explicit",
                  "public", "private", "protected", "virtual", "and", "or", "not", "operator", "extern", "constinit"}
    TYPE_WORDS = {"class", "struct", "union", "enum", "namespace"}
    # The same for a name of a value: no type and no `const` can stand before its use.
    BEFORE_VALUE = BEFORE_USE - {"const", "constexpr", "static", "inline", "volatile", "mutable", "thread_local",
                                 "constinit"} | {"sizeof", "goto", "if", "elif", "ifdef", "ifndef", "defined", "undef"}
    AFTER_DECLARED = {"(", "{", "=", ";", ",", ")", "[", "]", ":", ">"}
    HEADER = 200  # tokens at most that are read back from a brace to see what it opens

    def __init__(self, tokens: list, partner: dict):
        self.tokens = tokens
        self.texts = [token.text for token in tokens] + [""]
        self.partner = partner
        self.index = {id(token): i for i, token in enumerate(tokens)}
        self.around: list = []  # the bracket around each token, None outside of all
        self.declared: dict = {}  # (name, scope) -> {what it is there: its first position}, None for not rclcpp's
        self.everywhere: dict = {}  # name of a class member or a macro -> what it is, None for not rclcpp's
        self.used_namespaces: set = set()
        self.hidden: set = set()  # names that a namespace of the file has, which a `using namespace` brings in
        self.outer: dict = {}
        self.reached: dict = {}
        self.classes: dict = {}
        still_open: list = []
        for i in range(len(tokens)):
            if still_open and partner[still_open[-1]] == i:
                still_open.pop()
            self.around.append(still_open[-1] if still_open else None)
            if i in partner:
                still_open.append(i)
        self._read()
        self.hidden = {name for name, scope in self.declared if scope in self.used_namespaces}

    def meaning(self, token: Any) -> Optional[str]:
        """The name in rclcpp that *token* stands for, None when the file does not show it."""
        return self._find(token.text, self.index[id(token)])

    def _find(self, name: str, use: int) -> Optional[str]:
        """Look from the inner scope out. What the scopes around a bracket show is the same for all that is in it."""
        inner: list = []  # (scope, whether `using namespace rclcpp;` stands there)
        at: Any = use
        found: Any = False  # or (what the name is,), or True for only `using namespace rclcpp;`
        while at is not None:
            if (name, at) in self.outer:
                found = self.outer[name, at]
                break
            scope = self.around[at]
            here = self._declared_in(name, scope, at)
            inner.append((at, here))
            if isinstance(here, tuple):
                break
            at = scope
        for at, here in reversed(inner):
            found = here if isinstance(here, tuple) else found or here
            if at != use:
                self.outer[name, at] = found
        if name in self.everywhere:
            # The class around a use is not looked up: every meaning in the file has to be the same.
            what = {*self.everywhere[name], *(found if isinstance(found, tuple) else ())}
            return what.pop() if len(what) == 1 and name not in self.hidden else None
        if isinstance(found, tuple):
            return found[0]
        return name if (found or self.is_given(name)) and name not in self.hidden else None

    @classmethod
    def is_value(cls, name: str) -> bool:
        return name in cls.VALUES or name.startswith("RMW_QOS_POLICY_")

    @classmethod
    def is_given(cls, name: str) -> bool:
        return name in cls.GIVEN or cls.is_value(name)

    def _declared_in(self, name: str, scope: Optional[int], use: int) -> Any:
        """What *scope* alone shows, as `found` above."""
        directive = False
        namespaces = self._namespaces(scope)
        for place in (scope, *((space,) for space in namespaces)):
            known = [what for what, first in self.declared.get((name, place), {}).items() if first < use]
            if known:
                return (known[0] if len(known) == 1 else None,)
            directive = directive or self.declared.get(("", place), {}).get("rclcpp", use) < use
        if scope is not None and namespaces == ["rclcpp"] and self.texts[scope - 2] == "namespace":
            return (name,)
        return directive

    def _namespaces(self, scope: Optional[int]) -> list:
        """The namespaces of `namespace a::b {`, and those (or the class) of `void a::b::run() {`."""
        if scope is None or self.texts[scope] != "{":
            return []
        end = scope
        for i in range(scope - 1, max(scope - self.HEADER, -1), -1):
            if self.texts[i] in ("{", "}", ";"):
                break
            if self.texts[i] == "namespace":
                return [text for text in self.texts[i + 1:scope] if text.isidentifier()]
            if self.texts[i] == "(" and self.around[i] == self.around[scope]:
                end = i  # the first one of the header comes last
        names = []
        while end > max(scope - self.HEADER, 2) and self.texts[end - 2] == "::" and (
                self.tokens[end - 3].kind == "ident"):
            names.append(self.texts[end - 3])
            end -= 2
        return names

    def _read(self) -> None:
        texts = self.texts
        typedef: Optional[int] = None
        using = False
        for i, token in enumerate(self.tokens):
            if token.text == ";":
                typedef, using = None, False
            elif token.text == "typedef":
                typedef = i
            elif token.text == "using":
                using = texts[i + 1] != "namespace"
                if not using:
                    end = i + 2
                    while texts[end] == "::" or self.tokens[min(end, len(self.tokens) - 1)].kind == "ident":
                        end += 1
                    space = [text for text in texts[i + 2:end] if text != "::"]
                    if space == ["rclcpp"]:
                        self._declare("", i, "rclcpp")
                    elif space:
                        self.used_namespaces.add((space[-1],))
            elif token.kind == "ident" and (token.text in self.NAMES or self.is_given(token.text)):
                self._occurrence(i, typedef, using)

    def _occurrence(self, i: int, typedef: Optional[int], using: bool) -> None:
        """Take the name at *i* down when it is declared there."""
        name, after = self.texts[i], self.texts[i + 1]
        start = i
        while start and self.texts[start - 1] == "::":
            if i - start > 20:  # no name is that long
                self._declare(name, i, None)
                return
            start -= 1
            if start and self.tokens[start - 1].kind == "ident" and self.texts[start - 1] not in self.BEFORE_USE:
                start -= 1
        qualifier = "".join(self.texts[start:i]).lstrip(":")
        before = self.texts[start - 1] if start else ""
        around = self.around[i]
        value = self.is_value(name)
        typed = bool(start) and self.tokens[start - 1].kind == "ident" and before not in (
            self.BEFORE_VALUE if value else self.BEFORE_USE)
        if value and (before in (">", "*", "&", "&&") and self._is_operand(i, start - 1) or (
                start > 1 and self.texts[start - 2] == "define")):
            pass  # f(&rmw_qos_profile_default); or #define PROFILE rmw_qos_profile_default
        elif before == "define":
            self.everywhere.setdefault(name, set()).add(None)
        elif after == "::":
            pass
        elif using:
            if before == "using" and after == "=":
                self._declare(name, i, self._aliased(i + 2, i))
            elif before in ("using", ",") and after in (";", ","):
                home = "" if value or name.startswith("rmw_") else "rclcpp::"
                self._declare(name, i, name if qualifier == home else None)
        elif qualifier == "rclcpp::":
            pass
        elif typedef is not None and after == ";":
            self._declare(name, i, self._aliased(typedef + 1, i))
        elif before in self.TYPE_WORDS:
            self._declare(name, i, None)
        elif value and around is not None and before in ("{", ",") and self._opens_enum(around):
            self._declare(name, around, None)  # an enumerator belongs to the scope around its enum
        elif value and typed or value and before == ")" and self._is_decltype(start - 1):
            self._declare(name, i, None)
        elif after not in self.AFTER_DECLARED:
            pass
        elif before in (">", "*", "&", "&&") or typed:
            self._declare(name, i, None)
        elif before == "," and (around is None or self.texts[around] == "{") and (  # int a, QoS = 1;
                not value or after == "=" or self._is_declaration(start - 1)):
            self._declare(name, i, None)
        elif before in ("[", ",") and around is not None and self.texts[around] == "[" and (
                after == "=" or "auto" in self.texts[max(around - 2, 0):around]):  # [QoS = 1]() {}, auto [a, QoS] = b;
            self._declare(name, i, None)

    def _is_operand(self, name: int, sign: int) -> bool:
        """The `>`, `*`, `&` or `&&` at *sign* before the name of a value is an operator, and not the end of a type."""
        around, after = self.around[sign], self.texts[name + 1:name + 3]
        if self.texts[sign] != ">" and not self._ends_type(sign) or after in (["=", "="], [">", "="]):
            return True
        if around is not None and around and self.texts[around - 1] in ("if", "while", "switch", "assert"):
            return after[:1] not in (["="], ["{"], ["("])  # if (T * name = f())
        for k in range(sign - 1, max(sign - self.HEADER, -1), -1):  # bool b = a && name;
            if self.texts[k] in ("=", "return") and self.around[k] == around:
                return True
            if k == around or self.around[k] == around and self.texts[k] in (";", "{", "}", ","):
                break
        return False

    def _ends_type(self, i: int) -> bool:
        """The `*` or `&` at *i* belongs to a type, not to an expression such as `&name`."""
        while i and self.texts[i] in ("*", "&", "&&"):
            i -= 1
        return self.texts[i] == ">" or self.tokens[i].kind == "ident" and self.texts[i] not in self.BEFORE_VALUE

    def _opens_enum(self, scope: int) -> bool:
        for i in range(scope - 1, max(scope - self.HEADER, -1), -1):
            if self.texts[i] in ("{", "}", ";", "("):
                return False
            if self.texts[i] == "enum":
                return True
        return False

    def _is_decltype(self, close: int) -> bool:
        return any(self.partner.get(i) == close and self.texts[i - 1] in ("decltype", "typeof", "__typeof__")
                   for i in range(close - 1, max(close - self.HEADER, 0), -1))

    def _is_declaration(self, i: int) -> bool:
        """The list that the comma at *i* is in starts with a type and a name, and not with a value."""
        around, known = self.around[i], False
        for k in range(i - 1, max(i - self.HEADER, 0), -1):
            if self.around[k] == around:
                if self.texts[k] == ";" or self.texts[k] == "}" and self.texts[k + 1] != ",":
                    break
                known = self.tokens[k].kind == "ident" and (self.tokens[k - 1].kind == "ident" or (
                    self.texts[k - 1] in (">", "*", "&"))) or known
            elif k == around:
                break
        return known

    def _aliased(self, start: int, end: int) -> Optional[str]:
        """The name in rclcpp that a type starting at *start* is; it ends at *end* or at the next `;`."""
        texts = self.texts[start:start + 5]
        texts = texts[:end - start] if end > start else texts[:texts.index(";")] if ";" in texts else []
        pos = _after_rclcpp(texts)
        if texts[:1] == ["::"] and len(texts) == 2 and texts[1].startswith("rmw_"):
            return texts[1]
        if len(texts) != pos + 1 or texts[pos] not in self.NAMES | self.GIVEN:
            return None
        return texts[pos] if pos else self._find(texts[0], start)

    def _declare(self, name: str, i: int, what: Optional[str]) -> None:
        scope = self.around[i]
        places: list = [scope]
        if scope is not None and self.texts[scope] == "(" and self.texts[scope + 1] in ("*", "&"):
            places = [self.around[scope]]  # QoS (*name)();
        elif scope is not None and self.texts[scope] != "{":
            if "auto" in self.texts[max(scope - 2, 0):scope]:
                places = [self.around[scope]]
            else:
                places = self._reach(name, scope)
        else:
            while scope is not None and self._is_transparent(scope):
                scope = self.around[scope]
            if scope is not None and self._is_class(scope):
                # It counts also in the methods and derived classes outside of the body.
                self.everywhere.setdefault(name, set()).add(what)
                return
            places = [scope]
            if scope is not None and "namespace" in self.texts[max(scope - 6, 0):scope]:
                places += [(space,) for space in self._namespaces(scope)[-1:]]
        for place in places:
            self.declared.setdefault((name, place), {}).setdefault(what, i)

    def _reach(self, name: str, scope: int) -> list:
        """The brackets in which a parameter counts: from its own to the body of the function."""
        found = [scope]
        i = self.partner[scope] + 1
        if i < self.reached.get((name, self.around[scope]), 0):
            return found  # a parameter of that name before it has all the others
        initializers = False
        while self.texts[i] not in ("", ";") and self.texts[i] not in CLOSING:
            text = self.texts[i]
            initializers = initializers or text == ":"
            if i in self.partner:
                found.append(i)
                i = self.partner[i]
                following = self.texts[i + 1]
                if text == "{" and following != "else" and not (initializers and following in ("{", ",")):
                    break
            i += 1
        self.reached[name, self.around[scope]] = i
        return found

    def _is_transparent(self, scope: int) -> bool:
        """What is declared in these braces belongs to the scope around them."""
        before = self.texts[max(scope - 3, 0):scope]
        return before[-1:] == ["namespace"] or before == ["inline", "namespace", self.texts[scope - 1]] or (
            before[-2:-1] == ["extern"] and self.tokens[scope - 1].kind == "string")

    def _is_class(self, scope: int) -> bool:
        if scope not in self.classes:
            self.classes[scope] = self._opens_class(scope)
        return self.classes[scope]

    def _opens_class(self, scope: int) -> bool:
        for i in range(scope - 1, max(scope - self.HEADER, -1), -1):
            if self.texts[i] in ("{", "}", ";"):
                return False
            if self.texts[i] in ("class", "struct", "union") and self.around[i] == self.around[scope]:
                return True
        return False


class CppExtractor:
    def __init__(self, path: str, source: str):
        self.path = path
        self.tokens = tokenize_cpp(source)
        self.partner = self._partners()
        self._names: Optional[CppNames] = None

    def run(self) -> list:
        endpoints = []
        toks = self.tokens
        for i, tok in enumerate(toks):
            if tok.kind != "ident" or tok.text not in ("create_publisher", "create_subscription"):
                continue
            if self._text(i + 1) != "<":
                continue
            kind = "publisher" if tok.text == "create_publisher" else "subscription"
            endpoint = Endpoint(kind, self.path, tok.line, "cpp")
            template_end = self.partner.get(i + 1)
            if template_end is None:
                _set_topic(endpoint, None)
                endpoint.reasons.append("end of the template arguments not found")
                endpoints.append(endpoint)
                continue
            if self._text(template_end + 1) != "(":
                continue
            endpoints.append(endpoint)
            ended = template_end + 1 in self.partner
            if not ended:
                endpoint.reasons.append("end of the call not found; only the arguments before it are read")
            free_function = i >= 2 and toks[i - 1].text == "::" and toks[i - 2].text == "rclcpp"
            args = self._call_args(template_end + 1)
            if free_function:
                # rclcpp offers (node, topic, ...) and (parameters_interface,
                # topics_interface, topic, ...); only a literal topic tells them apart.
                if len(args) > 1 and _is_string_literal(args[1]):
                    args = args[1:]
                elif len(args) > 2 and _is_string_literal(args[2]):
                    args = args[2:]
                else:
                    # Keep what is certain (the template message type) and drop
                    # only what depends on the unknown overload: topic, QoS, options.
                    endpoint.msg_type = self._msg_type(toks[i + 2:template_end])
                    if endpoint.msg_type is None:
                        endpoint.reasons.append("message type not statically resolvable")
                    _set_topic(endpoint, None)
                    endpoint.reasons.append("rclcpp free-function overload ambiguous (topic not a literal)")
                    continue
            self._fill(endpoint, toks[i + 2:template_end], args, ended)
            options_index = 2 if kind == "publisher" else 3
            if not ended or len(args) > options_index and not self._is_default_options(args[options_index]):
                endpoint.override_reason = (f"{kind} {endpoint.location}: options not tracked; "
                                            "may carry qos_overriding_options")
        return endpoints

    def _name(self, tokens: list) -> tuple:
        """The name in rclcpp that an expression starts with, and where in it. The name is None when `rclcpp::`
        is missing and the file does not show that it is meant; other names are given as they are."""
        pos = _after_rclcpp([t.text for t in tokens[:3]])
        if pos >= len(tokens) or pos or tokens[0].text not in CppNames.NAMES:
            return tokens[pos].text if pos < len(tokens) else "", pos
        if self._names is None:
            self._names = CppNames(self.tokens, self.partner)
        return self._names.meaning(tokens[0]), 0

    def _check_meaning(self, tokens: list) -> None:
        """Refuse an expression that starts with a name of rmw or rclcpp which the file gives another meaning."""
        if CppNames.is_given(tokens[0].text):
            if self._names is None:
                self._names = CppNames(self.tokens, self.partner)
            if self._names.meaning(tokens[0]) != tokens[0].text:
                raise Unresolved(f"'{tokens[0].text}' is declared in this file as something else")

    def _is_default_options(self, tokens: list) -> bool:
        """True only for `{}` or a default-constructed options type of rclcpp."""
        texts = [t.text for t in tokens]
        name, pos = self._name(tokens)
        return texts == ["{", "}"] or name in DEFAULT_OPTIONS_TYPES and _is_default_construction(texts[pos + 1:])

    def _text(self, index: int) -> str:
        return self.tokens[index].text if index < len(self.tokens) else ""

    def _partners(self) -> dict:
        """Where each opening bracket is closed, for those that are. A "<" counts
        as one when its ">" comes in the same bracket and statement."""
        partner: dict = {}
        still_open: list = []
        for i, tok in enumerate(self.tokens):
            text = tok.text
            if text in BRACKETS or text == "<":
                still_open.append(i)
            elif text == ">":
                if still_open and self._text(still_open[-1]) == "<":
                    partner[still_open.pop()] = i
            elif text == ";" or text in CLOSING:
                while still_open and self._text(still_open[-1]) == "<":
                    still_open.pop()
                if text == ";" or not still_open:
                    continue
                if BRACKETS[self._text(still_open[-1])] == text:
                    partner[still_open.pop()] = i
                else:
                    still_open.clear()  # nothing around a wrong bracket can be matched
        return partner

    def _call_args(self, start: int) -> list:
        """Arguments of the call that opens at *start*; without its end, those that a comma completes."""
        end = self.partner.get(start)
        if end is not None:
            return _split_args(self.tokens[start + 1:end])
        i = end = start + 1
        while i < len(self.tokens) and self._text(i) != ";" and self._text(i) not in CLOSING:
            if self._text(i) in BRACKETS:
                if i not in self.partner:
                    break
                i = self.partner[i]
            elif self._text(i) == ",":
                end = i
            i += 1
        return _split_args(self.tokens[start + 1:end])

    def _fill(self, endpoint: Endpoint, type_tokens: list, args: list, ended: bool) -> None:
        endpoint.msg_type = self._msg_type(type_tokens)
        if endpoint.msg_type is None:
            endpoint.reasons.append("message type not statically resolvable")
        topic = None
        if args and _is_string_literal(args[0]):
            values = [t.value for t in args[0]]
            topic = None if None in values else "".join(values)
        _set_topic(endpoint, topic)
        if topic is None and args and _is_string_literal(args[0]):
            endpoint.reasons.append("topic literal with a value that is not certain: "
                                    + " ".join(t.text for t in args[0]))
        if len(args) < 2:
            if ended:
                endpoint.reasons.append("QoS argument missing")
            return
        try:
            endpoint.qos = self._qos(args[1])
        except Unresolved as exc:
            endpoint.reasons.append(f"QoS: {exc}")

    @staticmethod
    def _msg_type(tokens: list) -> Optional[str]:
        texts = [t.text for t in tokens]
        if texts and texts[0] == "::":
            texts = texts[1:]
        if len(texts) == 5 and texts[1] == "::" and texts[2] == "msg" and texts[3] == "::":
            if tokens[-1].kind == "ident" and texts[0].isidentifier():
                return f"{texts[0]}/msg/{texts[4]}"
        return None

    def _qos(self, tokens: list) -> AuditProfile:
        if len(tokens) == 1 and tokens[0].kind == "number":
            depth = _int_literal(tokens[0].text)
            if depth is None:
                raise Unresolved(f"depth literal {tokens[0].text}")
            profile = _standard("default")
            profile.depth, profile.source = depth, f"depth {depth}"
            return profile
        texts = [t.text for t in tokens]
        ctor, pos = self._name(tokens)
        if pos >= len(tokens) or tokens[pos].kind != "ident":
            raise Unresolved("QoS expression is not statically resolvable")
        if ctor is None:
            raise Unresolved(f"{texts[0]} without rclcpp::, and nothing in this file shows that rclcpp's is meant")
        if pos + 1 >= len(tokens) or texts[pos + 1] not in ("(", "{"):
            raise Unresolved(f"QoS from variable or expression '{ctor}' (C++ data-flow is not tracked)")
        close = self._local_match(tokens, pos + 1)
        ctor_args = _split_args(tokens[pos + 2:close])
        if ctor == "QoS":
            profile = self._qos_ctor(ctor_args)
        elif ctor in CPP_STANDARD_PROFILES:
            profile = _standard(CPP_STANDARD_PROFILES[ctor])
            if ctor_args:
                self._apply_init(profile, ctor_args[0])
        elif ctor == "BestAvailableQoS":
            raise Unresolved(f"{DISTRO_SENSITIVE}: {ctor}")
        else:
            raise Unresolved(f"unrecognized QoS constructor {ctor}")
        profile.source = f"rclcpp::{ctor}"
        self._apply_chain(profile, tokens[close + 1:])
        return profile

    def _qos_ctor(self, args: list) -> AuditProfile:
        if len(args) not in (1, 2):
            raise Unresolved("rclcpp::QoS with unsupported arguments")
        base = "default"
        if len(args) == 2:
            name = "".join(t.text for t in args[1]).lstrip(":")
            if name not in CPP_RMW_PROFILES:
                raise Unresolved(f"rclcpp::QoS base profile {name}")
            self._check_meaning(args[1])
            base = CPP_RMW_PROFILES[name]
        profile = _standard(base)
        self._apply_init(profile, args[0])
        return profile

    def _apply_init(self, profile: AuditProfile, tokens: list) -> None:
        texts = [t.text for t in tokens]
        if len(tokens) == 1 and tokens[0].kind == "number":
            depth = _int_literal(texts[0])
            if depth is None:
                raise Unresolved(f"depth literal {texts[0]}")
            profile.history, profile.depth = KEEP_LAST, depth
            return
        name, pos = self._name(tokens)
        texts = texts[pos + 1:]
        if len(texts) == 3 and name == "KeepLast" and texts[0] in ("(", "{") and texts[2] == BRACKETS[texts[0]]:
            depth = _int_literal(texts[1])
            if depth is None:
                raise Unresolved(f"KeepLast({texts[1]})")
            profile.history, profile.depth = KEEP_LAST, depth
            return
        if name == "KeepAll" and texts in (["(", ")"], ["{", "}"]):
            profile.history, profile.depth = KEEP_ALL, None
            return
        raise Unresolved("QoS history initialization is not statically resolvable")

    SIMPLE_CHAIN = {
        "reliable": ("reliability", RELIABLE), "best_effort": ("reliability", BEST_EFFORT),
        "transient_local": ("durability", TRANSIENT_LOCAL),
        "durability_volatile": ("durability", VOLATILE),
    }
    POLICY_CHAIN = {"reliability", "durability", "liveliness"}

    def _apply_chain(self, profile: AuditProfile, tokens: list) -> None:
        pos = 0
        while pos < len(tokens):
            if (tokens[pos].text != "." or pos + 2 >= len(tokens)
                    or tokens[pos + 1].kind != "ident" or tokens[pos + 2].text != "("):
                raise Unresolved("unsupported QoS expression after constructor")
            method = tokens[pos + 1].text
            close = self._local_match(tokens, pos + 2)
            inner = tokens[pos + 3:close]
            inner_texts = [t.text for t in inner]
            if method in self.SIMPLE_CHAIN and not inner:
                policy, value = self.SIMPLE_CHAIN[method]
                setattr(profile, policy, value)
            elif method == "keep_last" and len(inner) == 1 and _int_literal(inner_texts[0]) is not None:
                profile.history, profile.depth = KEEP_LAST, _int_literal(inner_texts[0])
            elif method == "keep_all" and not inner:
                profile.history, profile.depth = KEEP_ALL, None
            elif method in self.POLICY_CHAIN and inner:
                value = _policy_argument(method, inner)
                self._check_meaning(inner)
                setattr(profile, method, value)
            elif "best_available" in method:
                raise Unresolved(f"{DISTRO_SENSITIVE}: .{method}()")
            else:
                # deadline, lifespan, liveliness_lease_duration and others are
                # not parsed in this version; never assume their values.
                raise Unresolved(f"QoS method .{method}() is not parsed")
            pos = close + 1

    @staticmethod
    def _local_match(tokens: list, start: int) -> int:
        depth = 0
        for j in range(start, len(tokens)):
            if tokens[j].text in BRACKETS:
                depth += 1
            elif tokens[j].text in CLOSING:
                depth -= 1
                if depth == 0:
                    return j
        raise Unresolved("unbalanced QoS expression")


# ---------------------------------------------------------------------------
# YAML override candidates
# ---------------------------------------------------------------------------

# How many parts (mappings, sequences, scalars) of one YAML file the audit
# visits. An alias is a reference, so a few lines can stand for millions of
# parts once expanded; past this the file is skipped, not read for minutes.
YAML_VISIT_BUDGET = 200_000
_CANDIDATE = object()  # marks a found candidate among the parts still to walk
# rcl joins nested keys with a dot, so a parameter file may write any part of
# qos_overrides.<topic>.<publisher|subscription>[_<id>].<policy> as one key
# (rclcpp detail/qos_parameters.hpp, rclpy qos_overriding_options.py). A topic
# name has no dot and a policy has none; an id may have one.
_OVERRIDES = "qos_overrides"
_TOPIC_ENTITY = re.compile(r"(.*?)\.((?:publisher|subscription)(?:[._].*)?)", re.DOTALL)
_ENTITY_POLICY = re.compile(r"((?:publisher|subscription)(?:_.*)?)\.([^.]+)", re.DOTALL)


class YamlUnread(Exception):
    """A YAML file the audit could not read; str() is the reason it gives."""

    def __init__(self, reason: str, syntax: bool = False, line: Optional[int] = None):
        super().__init__(reason)
        self.syntax, self.line = syntax, line


def find_yaml_candidates(path: str, text: str) -> list:
    """List qos_overrides keys. They are candidates only: whether a launch file
    loads the file and the node allows the override is not established.

    Nested keys, dotted keys and any mix of them that give the same parameter
    names give the same candidate. A policy that a document gives different
    values for one endpoint is not in "policies": no value is chosen (rcl keeps
    the last one or both, depending on how the keys are written), and "repeated"
    lists them all in the order of the file.

    The file is read as rcl reads a parameter file (keys as written, an
    unquoted date as text; source_encoding.load_yaml). A policy value JSON
    cannot hold (an explicit !!timestamp, !!binary or !!set, .inf, .nan) is
    converted, and the candidate names what was converted under "converted".
    Raises YamlUnread when the file does not parse, a value cannot be built,
    a value refers to itself or the file has more than YAML_VISIT_BUDGET parts.
    """
    documents, failure = source_encoding.load_yaml(text, "ros_params")
    if failure is not None:
        raise YamlUnread(failure, failure.syntax, failure.line)
    # (document, keys above, topic, entity) -> {policy: ({spelling: value}, converted types)}
    found: dict = {}
    budget = [YAML_VISIT_BUDGET]
    pairs = source_encoding.every_pair

    def spend() -> None:
        budget[0] -= 1
        if budget[0] < 0:
            raise source_encoding.ValueBudgetExceeded(
                f"it has more than {YAML_VISIT_BUDGET} parts once its aliases are expanded")

    def endpoints(name: Optional[str], held: Any) -> Iterator:
        """(topic, entity, policies) below one qos_overrides key; *name* is what follows its dot, if it has one."""
        for topic, below in pairs(held) if name is None else [(name, held)]:
            spend()
            entities: Iterable = pairs(below) if isinstance(below, dict) else ()
            dotted = _TOPIC_ENTITY.fullmatch(topic)
            if dotted:
                topic, entities = dotted[1], [(dotted[2], below)]
            for entity, policies in entities:
                spend()
                whole = _ENTITY_POLICY.fullmatch(entity)
                # publisher.depth: {a: 1} is a policy that holds a mapping. After publisher_a the dot can be in the id.
                if isinstance(policies, dict) and not entity.startswith(("publisher.", "subscription.")):
                    yield topic, entity, policies
                elif whole:
                    yield topic, whole[1], {whole[2]: policies}

    def add(place: tuple, topic: str, entity: str, policies: dict) -> None:
        if not policies:
            found.setdefault((*place, topic, entity), {})
        for policy, value in pairs(policies):
            dotted = _ENTITY_POLICY.fullmatch(f"{entity}.{policy}")
            of, name = dotted.groups() if dotted else (entity, policy)
            values, converted = found.setdefault((*place, topic, of), {}).setdefault(name, ({}, set()))
            plain, types = source_encoding.json_value(value, budget)
            values.setdefault(json.dumps(plain, sort_keys=True), plain)
            converted.update(types)

    def candidate(trail: tuple, topic: str, entity: str, policies: dict) -> dict:
        # The place of an item in a list is part of the trail, but not of the name.
        entry = {"file": path, "node": ".".join(key for key in trail if isinstance(key, str)) or None,
                 "topic": topic, "entity": entity,
                 "policies": {name: next(iter(values.values()))
                              for name, (values, _types) in policies.items() if len(values) == 1}}
        repeated = {name: list(values.values()) for name, (values, _types) in policies.items() if len(values) > 1}
        converted = {name: ", ".join(sorted(types)) for name, (_values, types) in policies.items() if types}
        if repeated:
            entry["repeated"] = repeated
        if converted:
            entry["converted"] = converted
        return entry

    def walk(number: int, document: Any) -> None:
        # Depth first in document order, as a recursive walk would go, without
        # the recursion: the ancestors of each part are known, so a value that
        # contains itself is found instead of followed for ever.
        stack: list = [(document, (), frozenset())]
        while stack:
            item = stack.pop()
            if item[0] is _CANDIDATE:
                add(*item[1:])
                continue
            node, trail, ancestors = item
            spend()
            if not isinstance(node, (dict, list)):
                continue
            if id(node) in ancestors:
                raise source_encoding.ValueBudgetExceeded("a value refers to itself (a recursive alias)")
            inside = ancestors | {id(node)}
            later: list = []
            if isinstance(node, list):
                later = [(item, (*trail, index), inside) for index, item in enumerate(node)]
            else:
                for key, value in pairs(node):
                    name = None if key == _OVERRIDES else key[len(_OVERRIDES) + 1:]
                    if key == _OVERRIDES and isinstance(value, dict) or key.startswith(_OVERRIDES + "."):
                        # Kept in its place among the keys: listed after what
                        # the keys before it hold, as a recursive walk lists it.
                        later.extend((_CANDIDATE, (number, trail), *endpoint)
                                     for endpoint in endpoints(name, value))
                    else:
                        later.append((value, (*trail, key), inside))
            stack.extend(reversed(later))

    try:
        for number, document in enumerate(documents):
            walk(number, document)
    except source_encoding.ValueBudgetExceeded as exc:
        raise YamlUnread(f"{source_encoding.YAML_VALUE_FAILURE}: {exc}") from exc
    return [candidate(trail, topic, entity, policies)
            for (_number, trail, topic, entity), policies in found.items()]


# ---------------------------------------------------------------------------
# Scanning and pairing
# ---------------------------------------------------------------------------

@dataclass
class AuditReport:
    root: str
    scanned_files: int = 0
    endpoints: list = field(default_factory=list)
    skipped: list = field(default_factory=list)
    yaml_candidates: list = field(default_factory=list)
    pairs: list = field(default_factory=list)
    type_conflicts: list = field(default_factory=list)
    multi_type_topics: list = field(default_factory=list)
    unpaired: list = field(default_factory=list)
    unresolved: list = field(default_factory=list)
    # True when a deadline stopped the scan or the pairing before the end.
    cut_short: bool = False
    # The one compatibility whose pairs are kept (see scan); None keeps every pair.
    pairs_kept: Optional[str] = None

    def counts(self) -> dict:
        """The numbers of the summary; the exit code and both outputs rest on them."""
        if self.pairs_kept is not None:
            raise ValueError(f"only the {self.pairs_kept} pairs of this audit were kept: it is no whole report")

        def pair_count(relation: str, status: Optional[str]) -> int:
            return sum(1 for p in self.pairs if p["relation"] == relation and p["compatibility"] == status)
        return {
            "confirmed_incompatible": pair_count("confirmed", INCOMPATIBLE),
            "confirmed_indeterminate": pair_count("confirmed", INDETERMINATE),
            "confirmed_compatible": pair_count("confirmed", COMPATIBLE),
            "potential_pairs": sum(1 for p in self.pairs if p["relation"] == "potential"),
            "not_evaluated_pairs": sum(1 for p in self.pairs if p["compatibility"] is None),
            "confirmed_type_conflicts": sum(1 for c in self.type_conflicts
                                            if c["relation"] == "confirmed" and c["status"] == "definite"),
            "possible_type_conflicts": sum(1 for c in self.type_conflicts
                                           if c["relation"] != "confirmed" or c["status"] != "definite"),
            "unresolved_endpoints": len(self.unresolved),
            "incomplete_files": len(self.skipped),
        }

    @property
    def empty(self) -> bool:
        """Nothing was scanned, so nothing was established: a symlinked
        package or a wrong path audits zero files and must not read as a pass."""
        return self.scanned_files == 0

    def exit_code(self, strict: bool) -> int:
        c = self.counts()
        if c["confirmed_incompatible"] or c["confirmed_type_conflicts"]:
            return 1
        # Anything the audit could not establish fails only in strict mode:
        # skipped or unparsed files, unresolved endpoints (paired or not),
        # potential or unevaluated pairs, indeterminate results, and a scan
        # that found no files at all.
        if strict and (c["confirmed_indeterminate"] or c["potential_pairs"] or c["not_evaluated_pairs"]
                       or c["possible_type_conflicts"] or c["unresolved_endpoints"]
                       or c["incomplete_files"] or self.empty):
            return 1
        return 0


def iter_files(root: Path, report: "AuditReport"):
    if root.is_file():
        yield root
        return

    def on_error(exc: OSError) -> None:
        # A subtree that cannot be listed is an incomplete scan, never silence.
        name = exc.filename
        try:
            shown = Path(name).relative_to(root).as_posix() if name else "<unknown directory>"
        except ValueError:
            shown = str(name)
        report.skipped.append({"file": shown, "reason": f"unreadable directory: {exc.strerror or exc}"})

    for dirpath, dirnames, filenames in os.walk(root, onerror=on_error):
        dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIRS)
        for name in sorted(filenames):
            yield Path(dirpath) / name


def _expired(deadline: Optional[float]) -> bool:
    return deadline is not None and time.monotonic() >= deadline


def scan(root: Path, paths=None, deadline: Optional[float] = None,
         max_bytes: Optional[int] = None, pairs_kept: Optional[str] = None) -> AuditReport:
    """Endpoints declared under *root*, paired.

    *paths*, when given, are the files to read instead of walking *root*;
    they are still shown relative to it. *deadline* is a time.monotonic()
    value: past it, reading and pairing stop and the report is cut_short.
    A file larger than *max_bytes* (MAX_FILE_BYTES when None) is not read,
    and the report says so. With *pairs_kept*, a compatibility such as
    INCOMPATIBLE, every pair is judged and only those are kept, for a caller
    that asks for no others: such a report has no counts, exit code or output.
    """
    limit = MAX_FILE_BYTES if max_bytes is None else max_bytes
    report = AuditReport(str(root), pairs_kept=pairs_kept)
    base = root if root.is_dir() else root.parent
    for path in iter_files(root, report) if paths is None else paths:
        if _expired(deadline):
            report.cut_short = True
            return report
        suffix = path.suffix.lower()
        if suffix not in PY_SUFFIXES | CPP_SUFFIXES | YAML_SUFFIXES:
            continue
        try:
            display = path.relative_to(base).as_posix() if path != base else path.name
        except ValueError:
            display = path.as_posix()
        try:
            if path.stat().st_size > limit:
                report.skipped.append({"file": display, "reason": f"larger than {limit} bytes"})
                continue
            # A byte order mark or a PEP 263 coding line is read as Python reads it.
            text = source_encoding.decode_path(path, path.read_bytes())
        except OSError as exc:
            report.skipped.append({"file": display, "reason": f"unreadable: {exc.strerror}"})
            continue
        except source_encoding.DECODE_ERRORS as exc:
            report.skipped.append({"file": display, "reason": source_encoding.reason(exc)})
            continue
        report.scanned_files += 1
        if suffix in PY_SUFFIXES:
            if not any(name in text for name in ENDPOINT_FACTORIES):
                continue
            try:
                report.endpoints.extend(PythonExtractor(display, text).run())
            except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:  # the last two: too deeply nested
                line = getattr(exc, "lineno", None)
                report.skipped.append({"file": display, "reason": f"Python parse error (line {line})"})
        elif suffix in CPP_SUFFIXES:
            if "create_publisher" in text or "create_subscription" in text:
                report.endpoints.extend(CppExtractor(display, text).run())
        elif "qos_overrides" in text:
            if not HAS_YAML:
                report.skipped.append({"file": display,
                                       "reason": "PyYAML not installed; qos_overrides not parsed"})
                continue
            try:
                report.yaml_candidates.extend(find_yaml_candidates(display, text))
            except YamlUnread as exc:
                # Not YAML: the parse error as before. A value that cannot be
                # built, refers to itself or is too large: said as such. Either
                # way the other files and their candidates are kept.
                reason = f"YAML parse error (line {exc.line})" if exc.syntax else str(exc)
                report.skipped.append({"file": display, "reason": reason})
    pair_endpoints(report, deadline)
    return report


def pair_endpoints(report: AuditReport, deadline: Optional[float] = None) -> None:
    # Unresolved is a state, not a bucket: an endpoint with any unresolved
    # field is listed there and still takes part in grouping and pairing.
    report.unresolved = [e for e in report.endpoints if e.reasons]
    dynamic = [e for e in report.endpoints if e.topic_kind == "dynamic"]
    groups: dict = {}
    for endpoint in report.endpoints:
        if endpoint.topic_kind != "dynamic":
            groups.setdefault((endpoint.topic_kind, endpoint.topic), []).append(endpoint)

    for (topic_kind, topic), group in sorted(groups.items()):
        if _expired(deadline):
            report.cut_short = True
            return
        relation = "confirmed" if topic_kind == "absolute" else "potential"
        members = [e for e in group if e.msg_type is not None]
        unknown_type = [e for e in group if e.msg_type is None]
        pubs = [e for e in members if e.kind == "publisher"]
        subs = [e for e in members if e.kind == "subscription"]
        pub_types = {e.msg_type for e in pubs}
        sub_types = {e.msg_type for e in subs}
        common = pub_types & sub_types
        if pubs and subs and not common:
            incomplete = _type_set_gaps(unknown_type, dynamic, pub_types, sub_types)
            report.type_conflicts.append({
                "relation": relation, "topic": topic,
                "status": "unresolved" if incomplete else "definite",
                "publisher_types": sorted(pub_types), "subscription_types": sorted(sub_types),
                "locations": [e.location for e in group],
                "detail": ("possible type conflict: type set incomplete (" + "; ".join(incomplete) + ")"
                           if incomplete else "type conflict: no matching type in scanned scope"),
            })
            continue
        if common and len(pub_types | sub_types) > 1:
            report.multi_type_topics.append({
                "relation": relation, "topic": topic,
                "types": sorted(pub_types | sub_types), "paired_types": sorted(common),
                "detail": "multi-type topic: support and behavior differ between RMW implementations",
            })
        for endpoint in members:
            has_counterpart = endpoint.msg_type in common
            if not has_counterpart:
                report.unpaired.append(endpoint)
        subs_of: dict = {}
        for sub in subs:
            subs_of.setdefault(sub.msg_type, []).append(sub)
        compared = 0
        for pub in pubs:
            for sub in subs_of.get(pub.msg_type, ()):
                # One topic can hold hundreds of endpoints on each side.
                compared += 1
                if compared % 64 == 0 and _expired(deadline):
                    report.cut_short = True
                    return
                pair = _pair(relation, topic, pub, sub, report.pairs_kept)
                if pair is not None:
                    report.pairs.append(pair)


def _type_set_gaps(unknown_type: list, dynamic: list, pub_types: set, sub_types: set) -> list:
    """Explain why an empty type intersection may not be final.

    An endpoint on this topic with an unresolved type, or a dynamic-topic
    endpoint whose type could complete the intersection, may be the missing
    match. Downgrading on any such dynamic endpoint is an intended
    false-negative tradeoff: a definite conflict must not rest on guesses.
    """
    gaps = [f"{e.kind} {e.location} has unresolved type" for e in unknown_type]
    for e in dynamic:
        could_match = (e.msg_type is None
                       or (e.kind == "publisher" and e.msg_type in sub_types)
                       or (e.kind == "subscription" and e.msg_type in pub_types))
        if could_match:
            gaps.append(f"dynamic-topic {e.kind} {e.location} may publish or subscribe here")
    return gaps


def _pair(relation: str, topic: str, pub: Endpoint, sub: Endpoint, kept: Optional[str] = None) -> Optional[dict]:
    """The pair as the report holds it; None when *kept* names another compatibility than it has."""
    overridden = pub.override_reason or sub.override_reason
    result = None if pub.qos is None or sub.qos is None else evaluate(pub.qos, sub.qos)
    compatibility = None if result is None else INDETERMINATE if overridden else result.status
    if kept is not None and compatibility != kept:
        return None
    pair: dict = {
        "relation": relation, "topic": topic, "msg_type": pub.msg_type,
        "publisher": pub.location, "subscription": sub.location,
        "compatibility": compatibility, "issues": [], "warnings": [], "reasons": [],
    }
    overrides = [e.override_reason for e in (pub, sub) if e.override_reason]
    if result is None:
        # An unparsed declared QoS is a stronger uncertainty than a possible
        # override; keep it as not evaluated and carry the override reason.
        missing = [e for e in (pub, sub) if e.qos is None]
        pair["reasons"] = [f"{e.kind} {e.location}: " + "; ".join(e.reasons) for e in missing] + overrides
        pair["declared_baseline"] = None
        return pair
    if overrides:
        # Runtime overrides may replace the declared profile, so the declared
        # result is kept as a baseline and never reported as confirmed.
        pair.update(reasons=overrides, declared_baseline={
            "status": result.status, "issues": result.issues,
            "warnings": result.warnings, "reasons": result.reasons,
        })
        return pair
    pair.update(issues=result.issues, warnings=result.warnings, reasons=result.reasons, declared_baseline=None)
    return pair


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

BOUNDARY = ("Static declarations only: remapping, namespaces, launch parameters, runtime "
            "QoS overrides, and RMW defaults are not observed. Endpoints that may accept "
            "QoS overrides are reported as indeterminate with their declared baseline. "
            "Confirm with `ros2 topic info -v`.")


def report_to_dict(report: AuditReport, strict: bool) -> dict:
    return {
        "tool": "qos_audit", "version": __version__, "root": report.root,
        "scanned_files": report.scanned_files, "skipped_files": report.skipped,
        "empty_scan": report.empty,
        "summary": report.counts(), "strict": strict, "exit_code": report.exit_code(strict),
        "pairs": report.pairs, "type_conflicts": report.type_conflicts,
        "multi_type_topics": report.multi_type_topics,
        "unpaired": [e.to_dict() for e in report.unpaired],
        "unresolved": [e.to_dict() for e in report.unresolved],
        "yaml_override_candidates": report.yaml_candidates,
        "boundary": BOUNDARY,
    }


def print_report(report: AuditReport, strict: bool) -> None:
    counts = report.counts()
    print(f"QoS audit of {report.root}: {report.scanned_files} files, "
          f"{len(report.endpoints)} endpoints")
    print("=" * 60)
    if report.empty:
        print("WARNING: no files were scanned; this audit established nothing. "
              "Check the path (symlinked packages are not followed).")

    for relation in ("confirmed", "potential"):
        pairs = [p for p in report.pairs if p["relation"] == relation]
        if not pairs:
            continue
        title = "Confirmed pairs" if relation == "confirmed" else \
            "Potential pairs (same relative/private name; namespace not resolved)"
        print(f"\n{title}:")
        for p in pairs:
            status = (p["compatibility"] or "not evaluated").upper()
            print(f"  [{status}] {p['topic']} ({p['msg_type']})")
            print(f"      pub {p['publisher']}  ->  sub {p['subscription']}")
            for line in p["issues"]:
                print(f"      issue: {line}")
            for line in p["reasons"]:
                print(f"      reason: {line}")
            for line in p["warnings"]:
                print(f"      warning: {line}")
            baseline = p.get("declared_baseline")
            if baseline:
                print(f"      declared baseline: {baseline['status'].upper()}")
                for key, label in (("issues", "issue"), ("reasons", "reason"), ("warnings", "warning")):
                    for line in baseline[key]:
                        print(f"        {label}: {line}")

    if report.type_conflicts:
        print("\nType conflicts:")
        for c in report.type_conflicts:
            print(f"  [{c['relation'].upper()}/{c['status'].upper()}] {c['topic']}: "
                  f"publishers {c['publisher_types']} "
                  f"vs subscriptions {c['subscription_types']}")
            print(f"      {c['detail']}; at {', '.join(c['locations'])}")
    if report.multi_type_topics:
        print("\nMulti-type topics (warning):")
        for m in report.multi_type_topics:
            print(f"  {m['topic']}: {m['types']} ({m['detail']})")
    if report.unpaired:
        print("\nUnpaired endpoints (counterpart may be outside the scanned scope):")
        for e in report.unpaired:
            print(f"  {e.kind} {e.topic} ({e.msg_type}) at {e.location}")
    if report.unresolved:
        print("\nUnresolved endpoints (not inferred):")
        for e in report.unresolved:
            print(f"  {e.kind} at {e.location}: {'; '.join(e.reasons)}")
    notes = [e for e in report.endpoints if e.notes or e.override_reason]
    if notes:
        print("\nNotes:")
        for e in notes:
            print(f"  {e.location}: {'; '.join(e.notes + ([e.override_reason] if e.override_reason else []))}")
    if report.yaml_candidates:
        print("\nYAML QoS override candidates (not applied; load and node acceptance unverified):")
        for c in report.yaml_candidates:
            print(f"  {c['file']}: {c['topic']} {c['entity']} {c['policies']}"
                  + (f"; given more than once, none chosen: {c['repeated']}" if "repeated" in c else ""))
    if report.skipped:
        print("\nSkipped files (incomplete scan):")
        for s in report.skipped:
            print(f"  {s['file']}: {s['reason']}")

    print("\nSummary: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    print(f"Boundary: {BOUNDARY}")
    print(f"Exit: {report.exit_code(strict)}" + (" (strict)" if strict else ""))


def main(argv: Optional[list] = None) -> int:
    warnings.filterwarnings("ignore", category=SyntaxWarning)  # what Python says about the files under check
    parser = argparse.ArgumentParser(
        description="Statically audit ROS 2 QoS declarations across a package or workspace",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
Exit codes:
  0  no confirmed QoS incompatibility and no confirmed type conflict
  1  confirmed QoS incompatibility or confirmed type conflict
     (with --strict: also potential pairs, unresolved endpoints, indeterminate results,
     possible type conflicts, skipped/unparsed files, or a scan that found no files)
  2  usage error or unreadable input path

Pairs are confirmed only for identical absolute topics with the same message
type. Relative (scan) and private (~/scan) names are matched only to the same
literal and reported as potential; /scan and scan are never merged.
Indeterminate means the result depends on SYSTEM_DEFAULT/UNKNOWN policies.
YAML qos_overrides are listed as candidates and never applied.
""")
    parser.add_argument("path", help="package, workspace, or source file to scan")
    parser.add_argument("--json", action="store_true", help="output JSON")
    parser.add_argument("--strict", action="store_true",
                        help="also fail on potential, unresolved, indeterminate, or incomplete-scan results")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):  # a name in the workspace may hold what the terminal cannot show
        sys.stdout.reconfigure(errors="backslashreplace")

    if not args.path:  # Path("") would be the current directory
        print("Error: the path is empty", file=sys.stderr)
        return 2
    root = Path(args.path)
    if not os.path.exists(root):  # Path.exists() raises up to Python 3.13 when it cannot be told
        print(f"Error: path not found: {args.path}", file=sys.stderr)
        return 2
    # The root the user named must be readable; only files found beneath a
    # directory root are reported as incomplete instead.
    needed = os.R_OK | os.X_OK if root.is_dir() else os.R_OK
    if not os.access(root, needed):
        print(f"Error: path not readable: {args.path}", file=sys.stderr)
        return 2

    report = scan(root)
    if report.empty:
        print(f"warning: no files scanned under {root}; the audit established nothing",
              file=sys.stderr)
    if args.json:
        # Strict JSON: a value JSON cannot hold was converted when it was read.
        print(json.dumps(report_to_dict(report, args.strict), indent=2, allow_nan=False))
    else:
        print_report(report, args.strict)
    return report.exit_code(args.strict)


if __name__ == "__main__":
    sys.exit(main())
