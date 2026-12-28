#!/usr/bin/env python3
"""Statically audit QoS declarations across a ROS 2 package or workspace.

Scans rclpy (AST) and rclcpp (lexical) sources for create_publisher and
create_subscription calls, pairs endpoints by (topic, message type), and
evaluates offered/requested compatibility without executing any code.

Usage:
    python qos_audit.py path/to/package
    python qos_audit.py path/to/workspace/src --json
    python qos_audit.py path/to/package --strict

Boundary: this reads declarations only. Remapping, namespaces, launch
parameters, runtime QoS overrides, RMW defaults, and delivery quality are not
observed; confirm the running graph with `ros2 topic info -v` (L3+).
Values that cannot be determined statically are reported as unresolved,
never guessed.

A Python profile held in a variable is judged from its constructor only while
the object cannot have changed. Attribute assignments made by plain statements
of the same function body before the use are applied in statement order. Any
other change, and any alias or call that could change the object, makes the
endpoint unresolved.

A shared profile such as qos_profile_sensor_data is held to the same rule
across the module, under every name it has there: an import alias, a module
path, QoSPresetProfiles.SENSOR_DATA.value. A name imported more than once
stands for every profile it is bound to. The only uses that keep it trusted
are reading an attribute and passing it as the QoS of create_publisher or
create_subscription. rclpy endpoints, clients and services keep the profile
object they are given, and qos_overriding_options writes to it, so an endpoint
call with that option or with *args/**kwargs counts as a change for every
other user of the object, and a module that assigns through, aliases or passes
on some `.qos_profile` leaves every profile reached through a name unresolved.

Only the module being read is inspected: a change made in another module, or
through getattr, globals() or a decorator, is not seen.
"""

import argparse
import ast
import functools
import json
import os
import sys
import time
import warnings
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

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

__version__ = "0.2.0"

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

# Enum spellings: rclpy (ReliabilityPolicy.RELIABLE and the older
# RMW_QOS_POLICY_* members), rclcpp enum classes, and rmw C constants.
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
PY_POLICY_CLASSES = {
    "reliability": {"ReliabilityPolicy", "QoSReliabilityPolicy"},
    "durability": {"DurabilityPolicy", "QoSDurabilityPolicy"},
    "liveliness": {"LivelinessPolicy", "QoSLivelinessPolicy"},
    "history": {"HistoryPolicy", "QoSHistoryPolicy"},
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


class _Scope:
    """Single-assignment lookup for one function or module body."""

    def __init__(self, node: ast.AST, parent: Optional["_Scope"]):
        self.node = node
        self.parent = parent
        self.assign_counts: dict = {}
        self.simple: dict = {}  # name -> (value, line) for top-level single Assign
        self.params: set = set()
        self.declared: set = set()  # global / nonlocal
        # name -> [(target or None, line)] for imports that are direct body
        # statements; imports nested in if/try/for/with are conditional.
        self.direct_imports: dict = {}
        self.imports: dict = {}  # the same for every import of the scope, the conditional ones too
        # The calls and the nested scopes in the order of _scope_nodes(), kept
        # so that the scope is gone through once.
        self.calls: list = []
        self.nested: list = []
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            args = node.args
            for arg in args.posonlyargs + args.args + args.kwonlyargs:
                self.params.add(arg.arg)
            for extra in (args.vararg, args.kwarg):
                if extra is not None:
                    self.params.add(extra.arg)
        body = getattr(node, "body", [])
        if isinstance(body, list):
            for stmt in body:
                if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                        and isinstance(stmt.targets[0], ast.Name)):
                    self.simple.setdefault(stmt.targets[0].id, []).append((stmt.value, stmt.lineno))
                elif (isinstance(stmt, ast.AnnAssign) and stmt.value is not None
                        and isinstance(stmt.target, ast.Name)):
                    self.simple.setdefault(stmt.target.id, []).append((stmt.value, stmt.lineno))
                elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
                    for name, target in _import_bindings(stmt):
                        self.direct_imports.setdefault(name, []).append((target, stmt.lineno))
        for child in _scope_nodes(node):
            if isinstance(child, ast.Call):
                self.calls.append(child)
                continue
            if isinstance(child, _NESTED_SCOPES):
                self.nested.append(child)
            for name in _bound_names(child):
                self.assign_counts[name] = self.assign_counts.get(name, 0) + 1
            if isinstance(child, (ast.Global, ast.Nonlocal)):
                self.declared.update(child.names)
            elif isinstance(child, (ast.Import, ast.ImportFrom)):
                for name, target in _import_bindings(child):
                    self.imports.setdefault(name, []).append((target, child.lineno))

    def import_target(self, name: str, line: int) -> Optional[str]:
        """Return the module path a name is bound to by an import, or None.

        Imports are executed bindings: every binding of the name in the scope
        must be a direct (unconditional) import of the same target, placed
        before the use. Line order is required at module level too, because
        call order is not tracked.
        """
        if name in self.params or name in self.declared:
            return None
        count = self.assign_counts.get(name, 0)
        if count == 0:
            return self.parent.import_target(name, line) if self.parent is not None else None
        entries = self.direct_imports.get(name, ())
        if len(entries) != count:
            return None
        target, first_line = entries[0]  # in the order of the body, so the first is the earliest
        if first_line >= line or any(other != target for other, _line in entries):
            return None
        return target

    def rclpy_target(self, name: str, line: int) -> Optional[str]:
        """Return the rclpy path every import of a name binds it to, conditional ones too, or None.

        Whichever import runs, the name is then the same class: an import in a
        try may take it by its older name (QoSReliabilityPolicy, which rclpy
        keeps for ReliabilityPolicy) or from another module of rclpy.
        """
        if name in self.params or name in self.declared:
            return None
        count = self.assign_counts.get(name, 0)
        if count == 0:
            return self.parent.rclpy_target(name, line) if self.parent is not None else None
        targets = [target for target, import_line in self.imports.get(name, [])
                   if import_line < line and _from_rclpy(target or "")]
        classes = {target.split(".")[-1].removeprefix("QoS") for target in targets}
        return targets[0] if len(targets) == count and len(classes) == 1 else None

    def owner(self, name: str) -> "_Scope":
        """The scope whose binding lookup() returns for *name*."""
        if self.assign_counts.get(name, 0) == 0 and self.parent is not None:
            return self.parent.owner(name)
        return self

    def lookup(self, name: str, line: int) -> ast.AST:
        if name in self.params or name in self.declared:
            raise Unresolved(f"name '{name}' is a parameter or global/nonlocal")
        count = self.assign_counts.get(name, 0)
        if count == 0:
            if self.parent is None:
                raise Unresolved(f"name '{name}' is not assigned in scope")
            if not isinstance(self.parent.node, ast.Module):
                raise Unresolved(f"name '{name}' comes from an enclosing function (closure)")
            # Module constants are read when the function runs, so any single
            # top-level module assignment qualifies regardless of line order.
            return self.parent.lookup(name, line=10 ** 9)
        entries = self.simple.get(name, [])
        if count != 1 or len(entries) != 1:
            raise Unresolved(f"name '{name}' is reassigned or conditionally assigned")
        value, assigned_line = entries[0]
        if assigned_line >= line:
            raise Unresolved(f"name '{name}' is assigned after use")
        return value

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


_NESTED_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)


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


def _scope_nodes(scope: ast.AST):
    """Yield nodes lexically inside scope, not descending into nested scopes."""
    stack = _children(scope)
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, _NESTED_SCOPES):
            stack += _children(node)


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
    elif isinstance(node, ast.ExceptHandler) and node.name:
        yield node.name


# Position of the QoS argument in the endpoint factories.
_ENDPOINT_QOS_INDEX = {"create_publisher": 2, "create_subscription": 3}
# Profile attributes whose plain assignment is applied; anything else that
# changes the object makes it unresolved.
_APPLIED_FIELDS = ("reliability", "durability", "liveliness", "depth")


class PythonExtractor:
    def __init__(self, path: str, source: str):
        self.path = path
        self.tree = ast.parse(source, filename=path)
        self.endpoints: list = []
        self._parents: dict = {}
        self._uses: dict = {}
        # name -> every module path an import in this file binds it to
        self._imports: dict = {}
        reads: dict = {}  # name -> every read of it in the module
        self._stored: list = []  # every read of an attribute `qos_profile`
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
            elif isinstance(node, ast.Name):
                if isinstance(node.ctx, ast.Load):
                    reads.setdefault(node.id, []).append(node)
            elif isinstance(node, ast.Attribute) and node.attr == "qos_profile" and isinstance(node.ctx, ast.Load):
                self._stored.append(node)
        self._reads_below: dict = {id(self.tree): reads}  # id of the module or a function -> _reads() of it
        self._tainted: Optional[dict] = None
        self._stored_reached: Optional[bool] = None

    def run(self) -> list:
        self._visit(self.tree, None)
        return sorted(self.endpoints, key=lambda e: e.line)

    def _visit(self, node: ast.AST, parent: Optional[_Scope]) -> None:
        scope = _Scope(node, parent)
        self._scope_endpoints(scope)
        for child in scope.nested:
            if isinstance(child, ast.ClassDef):
                # Class bodies do not form closures for methods; methods see
                # the module scope directly.
                self._visit_class(child, scope)
            else:
                self._visit(child, scope)

    def _visit_class(self, node: ast.ClassDef, module_scope: _Scope) -> None:
        class_scope = _Scope(node, module_scope)
        self._scope_endpoints(class_scope)
        for child in class_scope.nested:
            if isinstance(child, ast.ClassDef):
                self._visit_class(child, module_scope)
            else:
                self._visit(child, module_scope)

    def _scope_endpoints(self, scope: _Scope) -> None:
        for call in scope.calls:
            self._maybe_endpoint(call, scope)
        if scope.node is not self.tree:
            # Its own calls are done, and little of what follows asks for its reads again.
            self._reads_below.pop(id(scope.node), None)

    def _resolve(self, node: ast.AST, scope: _Scope, line: int, depth: int = 0,
                 chain: Optional[list] = None) -> ast.AST:
        """Follow single assignments to a value; *chain* collects (name, owning scope)."""
        if isinstance(node, ast.Name) and scope.import_target(node.id, line) is None:
            if depth > 8:
                raise Unresolved(f"name '{node.id}' resolution is too deep")
            value = scope.lookup(node.id, line)
            if chain is not None:
                chain.append((node.id, scope.owner(node.id)))
            return self._resolve(value, scope, line, depth + 1, chain)
        return node

    # -- has the object changed since it was constructed? ---------------------

    def _endpoint_call(self, node: ast.AST) -> Optional[ast.Call]:
        """The endpoint factory call that receives *node* as its QoS, if any."""
        parent = self._parents.get(id(node))
        call = self._parents.get(id(parent)) if isinstance(parent, ast.keyword) else parent
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                and call.func.attr in _ENDPOINT_QOS_INDEX):
            return None
        if isinstance(parent, ast.keyword):
            return call if parent.arg == "qos_profile" else None
        index = _ENDPOINT_QOS_INDEX[call.func.attr]
        return call if len(call.args) > index and call.args[index] is node else None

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

    def _shared_keys(self, node: ast.AST) -> set:
        """Every ("profile" | "member", key) that *node* may name.

        qos_profile_sensor_data and QoSPresetProfiles.SENSOR_DATA.value are
        one object, and an import alias or a module path is another spelling
        of it; all of them map to the same key. "member" is the enum member
        without `.value`.

        A name can be imported more than once in a file, for example as the
        same alias for different profiles in two functions. Which import is
        in force at a given use is not worked out: every one of them counts,
        so a change made through the name is recorded for each profile the
        name may stand for.
        """
        keys: set = set()
        dotted = _dotted(node)
        if dotted is None:
            return keys
        head, _, rest = dotted.partition(".")
        for target in self._imports.get(head, ()):
            if not _from_rclpy(target):
                continue  # a module of the user's own: not one of rclpy's shared objects
            parts = (target + ("." + rest if rest else "")).split(".")
            if parts[-1] in PY_STANDARD_PROFILES:
                keys.add(("profile", PY_STANDARD_PROFILES[parts[-1]]))
            elif (len(parts) >= 3 and parts[-3] == "QoSPresetProfiles" and parts[-1] == "value"
                    and parts[-2] in PY_PRESET_KEYS):
                keys.add(("profile", PY_PRESET_KEYS[parts[-2]]))
            elif len(parts) >= 2 and parts[-2] == "QoSPresetProfiles" and parts[-1] in PY_PRESET_KEYS:
                keys.add(("member", PY_PRESET_KEYS[parts[-1]]))
        return keys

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
                if isinstance(node, (ast.Name, ast.Attribute)):
                    for kind, key in sorted(self._shared_keys(node)):
                        tainted.setdefault(key, []).extend(self._taints(node, kind))
            self._tainted = tainted
        return self._tainted

    def _taints(self, node: ast.AST, kind: str) -> list:
        """What one occurrence of a shared profile, or of its enum member, taints."""
        parent = self._parents.get(id(node))
        if not isinstance(getattr(node, "ctx", None), ast.Load):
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
        if use == "alias":
            target = detail.targets[0] if isinstance(detail, ast.Assign) else detail.target
            modified, escapes = self._object_uses(
                self._enclosing_function(detail),
                target.id if isinstance(target, ast.Name) else "")
            if modified or escapes or not isinstance(target, ast.Name):
                return [None]
        return []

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
            self._stored_reached = any(
                self._use(node)[0] in ("modified", "alias", "escapes") for node in self._stored)
        return self._stored_reached

    def _applied_changes(self, name: str, owner: _Scope, scope: _Scope,
                         call: Optional[ast.Call], fresh: bool) -> list:
        """Attribute assignments that have certainly run before this use.

        Returns [(attribute, value node)] in execution order, or raises
        Unresolved when the object may differ from what its constructor says.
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
                applied.append((index, target.attr, stmt.value))
        return [(attribute, value) for _index, attribute, value in sorted(
            applied, key=lambda item: item[0])]

    def _maybe_endpoint(self, call: ast.Call, scope: _Scope) -> None:
        if not isinstance(call.func, ast.Attribute):
            return
        name = call.func.attr
        if name not in ("create_publisher", "create_subscription"):
            return
        kind = "publisher" if name == "create_publisher" else "subscription"
        endpoint = Endpoint(kind, self.path, call.lineno, "python")
        self.endpoints.append(endpoint)
        if any(isinstance(a, ast.Starred) for a in call.args) or any(
                k.arg is None for k in call.keywords):
            endpoint.reasons.append("call uses *args/**kwargs")
            return
        order = (["msg_type", "topic", "qos_profile"] if kind == "publisher"
                 else ["msg_type", "topic", "callback", "qos_profile"])
        args: dict = dict(zip(order, call.args))
        for keyword in call.keywords:
            args[keyword.arg or ""] = keyword.value
        overriding = args.get("qos_overriding_options")
        if overriding is not None and not (isinstance(overriding, ast.Constant) and overriding.value is None):
            endpoint.override_reason = f"runtime QoS override enabled on {kind} {endpoint.location}"
            endpoint.override_kinds = self._override_kinds(overriding, scope, call.lineno)

        type_node = args.get("msg_type")
        endpoint.msg_type = self._msg_type(type_node, scope, call.lineno) if type_node is not None else None
        if endpoint.msg_type is None:
            endpoint.reasons.append("message type not statically resolvable")

        topic_node = args.get("topic")
        topic = None
        if topic_node is not None:
            try:
                resolved = self._resolve(topic_node, scope, call.lineno)
                if isinstance(resolved, ast.Constant) and isinstance(resolved.value, str):
                    topic = resolved.value
            except Unresolved:
                topic = None
        _set_topic(endpoint, topic)

        qos_node = args.get("qos_profile")
        if qos_node is None:
            endpoint.reasons.append("QoS argument missing")
            return
        try:
            endpoint.qos = self._qos(qos_node, scope, call.lineno, call)
        except Unresolved as exc:
            endpoint.reasons.append(f"QoS: {exc}")

    def _override_kinds(self, node: ast.AST, scope: _Scope, line: int) -> Optional[frozenset]:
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
        expanded = self._expand(written, scope, line)
        if not _from_rclpy(expanded):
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
            parts = self._expand(name, scope, line).split(".")
            if not _from_rclpy(parts[0]) or parts[-2] != "QoSPolicyKind":
                return None
            kinds.add(parts[-1])
        return frozenset(kinds)

    def _not_from_rclpy(self, written: str, expanded: str) -> str:
        """Why a name of rclpy's QoS vocabulary is not taken as rclpy's own.

        A name no import binds by name (a star import, or a definition in the
        module), or whose imports do not agree, has an origin this reading does
        not follow.
        """
        if written != expanded:
            return f"{expanded} is not imported from rclpy"
        if written.partition(".")[0] in self._imports:
            return f"which import binds {written} is not known"
        return f"{written} is not imported by name from rclpy"

    @staticmethod
    def _expand(dotted: str, scope: _Scope, line: int) -> str:
        """Replace an imported name at the head of a dotted name."""
        head, _, rest = dotted.partition(".")
        target = scope.import_target(head, line) or scope.rclpy_target(head, line)
        if target is None:
            return dotted
        return target + ("." + rest if rest else "")

    def _msg_type(self, node: ast.AST, scope: _Scope, line: int) -> Optional[str]:
        dotted = _dotted(node)
        if dotted is None or scope.import_target(dotted.partition(".")[0], line) is None:
            return None
        parts = self._expand(dotted, scope, line).split(".")
        if len(parts) == 3 and parts[1] == "msg":
            return f"{parts[0]}/msg/{parts[2]}"
        return None

    def _qos(self, node: ast.AST, scope: _Scope, line: int,
             call: Optional[ast.Call] = None) -> AuditProfile:
        chain: list = []
        node = self._resolve(node, scope, line, chain=chain)
        profile = self._profile(node, scope, line, call)
        if isinstance(node, ast.Constant):
            return profile  # an integer depth cannot be modified in place
        if (chain or _dotted(node) is not None) and self._stored_profile_reached():
            # A profile written in the call itself is shared with nothing else.
            raise Unresolved("a profile kept by an endpoint, client or service is modified or "
                             "passed on in this module (.qos_profile), so a profile reached "
                             "through a name may have changed")
        fresh = isinstance(node, ast.Call) and len(chain) == 1
        for name, owner in chain:
            for attribute, value in self._applied_changes(name, owner, scope, call, fresh):
                if attribute == "depth":
                    resolved = self._resolve(value, scope, line)
                    if not (isinstance(resolved, ast.Constant) and isinstance(resolved.value, int)
                            and not isinstance(resolved.value, bool)):
                        raise Unresolved(f"'{name}.depth' is not assigned a literal integer")
                    profile.depth = resolved.value
                else:
                    setattr(profile, attribute, self._policy(attribute, value, scope, line))
        return profile

    def _profile(self, node: ast.AST, scope: _Scope, line: int,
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
            written, dotted = dotted, self._expand(dotted, scope, line)
            last = dotted.split(".")[-1]
            parts = dotted.split(".")
            known = (last in PY_STANDARD_PROFILES or last == "qos_profile_best_available"
                     or (len(parts) >= 3 and parts[-3] == "QoSPresetProfiles"))
            if known and not _from_rclpy(dotted):
                raise Unresolved(self._not_from_rclpy(written, dotted))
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
            expanded = self._expand(written, scope, line)
            if expanded.split(".")[-1] == "QoSProfile":
                if not _from_rclpy(expanded):
                    raise Unresolved(self._not_from_rclpy(written, expanded))
                return self._qos_profile_call(node, scope, line)
        raise Unresolved("QoS expression is not statically resolvable")

    def _qos_profile_call(self, call: ast.Call, scope: _Scope, line: int) -> AuditProfile:
        if call.args or any(k.arg is None for k in call.keywords):
            raise Unresolved("QoSProfile uses positional or ** arguments")
        profile = _standard("default")
        profile.source = "QoSProfile"
        given = {k.arg: k.value for k in call.keywords}
        if "history" not in given and "depth" not in given:
            raise Unresolved("QoSProfile without history or depth")
        for key, value in given.items():
            if key in POLICY_VALUES:
                setattr(profile, key, self._policy(key, value, scope, line))
            elif key == "depth":
                resolved = self._resolve(value, scope, line)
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

    def _policy(self, policy: str, node: ast.AST, scope: _Scope, line: int) -> str:
        node = self._resolve(node, scope, line)
        dotted = _dotted(node)
        if dotted is None or "." not in dotted:
            raise Unresolved(f"{policy} is not an enum member")
        written, dotted = dotted, self._expand(dotted, scope, line)
        cls, member = dotted.split(".")[-2:]
        if cls not in PY_POLICY_CLASSES[policy]:
            raise Unresolved(f"{policy} uses {dotted}")
        if not _from_rclpy(dotted):
            raise Unresolved(f"{policy}: {self._not_from_rclpy(written, dotted)}")
        return _policy_member(policy, member)


# ---------------------------------------------------------------------------
# C++ extraction (lexical, no external parser)
# ---------------------------------------------------------------------------

@dataclass
class Token:
    kind: str  # ident, string, number, punct
    text: str
    line: int


def tokenize_cpp(source: str) -> list:
    tokens = []
    i, line, n = 0, 1, len(source)
    while i < n:
        ch = source[i]
        if ch == "\n":
            line += 1
            i += 1
        elif ch.isspace():
            i += 1
        elif source.startswith("//", i):
            end = source.find("\n", i)
            i = n if end < 0 else end
        elif source.startswith("/*", i):
            end = source.find("*/", i + 2)
            end = n if end < 0 else end + 2
            line += source.count("\n", i, end)
            i = end
        elif source.startswith('R"', i):
            open_paren = source.find("(", i + 2)
            if open_paren < 0:
                i += 2
                continue
            delim = source[i + 2:open_paren]
            close = source.find(")" + delim + '"', open_paren)
            end = n if close < 0 else close + len(delim) + 2
            tokens.append(Token("string", source[open_paren + 1:close if close >= 0 else n], line))
            line += source.count("\n", i, end)
            i = end
        elif ch in "\"'":
            j = i + 1
            while j < n and source[j] != ch and source[j] != "\n":
                j += 2 if source[j] == "\\" else 1
            if ch == '"':
                tokens.append(Token("string", source[i + 1:j], line))
            i = j + 1
        elif ch.isalpha() or ch == "_":
            j = i
            while j < n and (source[j].isalnum() or source[j] == "_"):
                j += 1
            tokens.append(Token("ident", source[i:j], line))
            i = j
        elif ch.isdigit():
            j = i
            while j < n and (source[j].isalnum() or source[j] in "._'"):
                j += 1
            tokens.append(Token("number", source[i:j], line))
            i = j
        elif source.startswith("::", i) or source.startswith("->", i):
            tokens.append(Token("punct", source[i:i + 2], line))
            i += 2
        else:
            tokens.append(Token("punct", ch, line))
            i += 1
    return tokens


def _is_string_literal(tokens: list) -> bool:
    return bool(tokens) and all(t.kind == "string" for t in tokens)


DEFAULT_OPTIONS_TYPES = {"PublisherOptions", "PublisherOptionsWithAllocator",
                         "SubscriptionOptions", "SubscriptionOptionsWithAllocator"}


def _is_default_options(tokens: list) -> bool:
    """True only for `{}` or a default-constructed rclcpp options type.

    Accepts an optional `rclcpp::` prefix and a balanced (possibly nested)
    template argument list, e.g. PublisherOptionsWithAllocator<std::allocator<void>>().
    """
    texts = [t.text for t in tokens]
    if texts == ["{", "}"]:
        return True
    pos = 2 if texts[:2] == ["rclcpp", "::"] else 0
    if pos >= len(texts) or texts[pos] not in DEFAULT_OPTIONS_TYPES:
        return False
    pos += 1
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
    return texts[pos:] == ["(", ")"]


def _int_literal(text: str) -> Optional[int]:
    digits = text.replace("'", "").rstrip("uUlLzZ")
    return int(digits) if digits.isdigit() else None


class CppExtractor:
    PAIRS = {"(": ")", "[": "]", "{": "}"}

    def __init__(self, path: str, source: str):
        self.path = path
        self.tokens = tokenize_cpp(source)

    def run(self) -> list:
        endpoints = []
        toks = self.tokens
        for i, tok in enumerate(toks):
            if tok.kind != "ident" or tok.text not in ("create_publisher", "create_subscription"):
                continue
            if i + 1 >= len(toks) or toks[i + 1].text != "<":
                continue
            template_end = self._match_angle(i + 1)
            if template_end is None or template_end + 1 >= len(toks) or toks[template_end + 1].text != "(":
                continue
            call_end = self._match(template_end + 1)
            if call_end is None:
                continue
            kind = "publisher" if tok.text == "create_publisher" else "subscription"
            endpoint = Endpoint(kind, self.path, tok.line, "cpp")
            endpoints.append(endpoint)
            free_function = i >= 2 and toks[i - 1].text == "::" and toks[i - 2].text == "rclcpp"
            args = self._split_args(template_end + 2, call_end)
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
            self._fill(endpoint, toks[i + 2:template_end], args)
            options_index = 2 if kind == "publisher" else 3
            if len(args) > options_index and not _is_default_options(args[options_index]):
                endpoint.override_reason = (f"{kind} {endpoint.location}: options not tracked; "
                                            "may carry qos_overriding_options")
        return endpoints

    def _match_angle(self, start: int) -> Optional[int]:
        depth = 0
        for j in range(start, len(self.tokens)):
            text = self.tokens[j].text
            if text == "<":
                depth += 1
            elif text == ">":
                depth -= 1
                if depth == 0:
                    return j
            elif text in (";", "{", "}"):
                return None
        return None

    def _match(self, start: int) -> Optional[int]:
        stack = []
        for j in range(start, len(self.tokens)):
            text = self.tokens[j].text
            if text in self.PAIRS:
                stack.append(self.PAIRS[text])
            elif stack and text == stack[-1]:
                stack.pop()
                if not stack:
                    return j
            elif text in (")", "]", "}"):
                return None
        return None

    def _split_args(self, start: int, end: int) -> list:
        args: list = []
        current: list = []
        depth = 0
        for tok in self.tokens[start:end]:
            if tok.text in self.PAIRS:
                depth += 1
            elif tok.text in (")", "]", "}"):
                depth -= 1
            if tok.text == "," and depth == 0:
                args.append(current)
                current = []
            else:
                current.append(tok)
        if current:
            args.append(current)
        return args

    def _fill(self, endpoint: Endpoint, type_tokens: list, args: list) -> None:
        endpoint.msg_type = self._msg_type(type_tokens)
        if endpoint.msg_type is None:
            endpoint.reasons.append("message type not statically resolvable")
        topic = None
        if args and _is_string_literal(args[0]):
            topic = "".join(t.text for t in args[0])
        _set_topic(endpoint, topic)
        if len(args) < 2:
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
        pos = 0
        texts = [t.text for t in tokens]
        if texts[:2] == ["rclcpp", "::"]:
            pos = 2
        if pos >= len(tokens) or tokens[pos].kind != "ident":
            raise Unresolved("QoS expression is not statically resolvable")
        ctor = tokens[pos].text
        if pos + 1 >= len(tokens) or texts[pos + 1] != "(":
            raise Unresolved(f"QoS from variable or expression '{ctor}' (C++ data-flow is not tracked)")
        close = self._local_match(tokens, pos + 1)
        ctor_args = self._local_split(tokens[pos + 2:close])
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
        if texts[:2] == ["rclcpp", "::"]:
            texts = texts[2:]
        if len(texts) == 4 and texts[0] == "KeepLast" and texts[1] == "(" and texts[3] == ")":
            depth = _int_literal(texts[2])
            if depth is None:
                raise Unresolved(f"KeepLast({texts[2]})")
            profile.history, profile.depth = KEEP_LAST, depth
            return
        if texts == ["KeepAll", "(", ")"]:
            profile.history, profile.depth = KEEP_ALL, None
            return
        raise Unresolved("QoS history initialization is not statically resolvable")

    SIMPLE_CHAIN = {
        "reliable": ("reliability", RELIABLE), "best_effort": ("reliability", BEST_EFFORT),
        "transient_local": ("durability", TRANSIENT_LOCAL),
        "durability_volatile": ("durability", VOLATILE),
    }
    POLICY_CHAIN = {"reliability": "reliability", "durability": "durability",
                    "liveliness": "liveliness"}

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
            elif method in self.POLICY_CHAIN and inner and inner[-1].kind == "ident":
                setattr(profile, method, _policy_member(method, inner_texts[-1]))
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
            if tokens[j].text in "([{":
                depth += 1
            elif tokens[j].text in ")]}":
                depth -= 1
                if depth == 0:
                    return j
        raise Unresolved("unbalanced QoS expression")

    @staticmethod
    def _local_split(tokens: list) -> list:
        args: list = []
        current: list = []
        depth = 0
        for tok in tokens:
            if tok.text in "([{":
                depth += 1
            elif tok.text in ")]}":
                depth -= 1
            if tok.text == "," and depth == 0:
                args.append(current)
                current = []
            else:
                current.append(tok)
        if current:
            args.append(current)
        return args


# ---------------------------------------------------------------------------
# YAML override candidates
# ---------------------------------------------------------------------------

# How many parts (mappings, sequences, scalars) of one YAML file the audit
# visits. An alias is a reference, so a few lines can stand for millions of
# parts once expanded; past this the file is skipped, not read for minutes.
YAML_VISIT_BUDGET = 200_000
_CANDIDATE = object()  # marks a found candidate among the parts still to walk


class YamlUnread(Exception):
    """A YAML file the audit could not read; str() is the reason it gives."""

    def __init__(self, reason: str, syntax: bool = False, line: Optional[int] = None):
        super().__init__(reason)
        self.syntax, self.line = syntax, line


def find_yaml_candidates(path: str, text: str) -> list:
    """List qos_overrides keys. They are candidates only: whether a launch file
    loads the file and the node allows the override is not established.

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
    candidates: list = []
    budget = [YAML_VISIT_BUDGET]

    def entry(trail: list, topic: Any, entity: Any, policies: dict) -> dict:
        found: dict = {}
        converted: dict = {}
        for key, value in policies.items():
            found[str(key)], types = source_encoding.json_value(value, budget)
            if types:
                converted[str(key)] = ", ".join(types)
        candidate = {"file": path, "node": ".".join(str(t) for t in trail) or None,
                     "topic": str(topic), "entity": str(entity), "policies": found}
        if converted:
            candidate["converted"] = converted
        return candidate

    def walk(document: Any) -> None:
        # Depth first in document order, as a recursive walk would go, without
        # the recursion: the ancestors of each part are known, so a value that
        # contains itself is found instead of followed for ever.
        stack: list = [(document, [], frozenset())]
        while stack:
            item = stack.pop()
            if item[0] is _CANDIDATE:
                candidates.append(entry(*item[1:]))
                continue
            node, trail, ancestors = item
            budget[0] -= 1
            if budget[0] < 0:
                raise source_encoding.ValueBudgetExceeded(
                    f"it has more than {YAML_VISIT_BUDGET} parts once its aliases are expanded")
            if not isinstance(node, (dict, list)):
                continue
            if id(node) in ancestors:
                raise source_encoding.ValueBudgetExceeded("a value refers to itself (a recursive alias)")
            inside = ancestors | {id(node)}
            later: list = []
            if isinstance(node, list):
                later = [(item, trail, inside) for item in node]
            else:
                for key, value in node.items():
                    if key == "qos_overrides" and isinstance(value, dict):
                        for topic, entities in value.items():
                            if not isinstance(entities, dict):
                                continue
                            for entity, policies in entities.items():
                                if isinstance(policies, dict):
                                    # Kept in its place among the keys: listed after what
                                    # the keys before it hold, as a recursive walk lists it.
                                    later.append((_CANDIDATE, trail, topic, entity, policies))
                    else:
                        later.append((value, trail + [key], inside))
            stack.extend(reversed(later))

    try:
        for document in documents:
            walk(document)
    except source_encoding.ValueBudgetExceeded as exc:
        raise YamlUnread(f"{source_encoding.YAML_VALUE_FAILURE}: {exc}") from exc
    return candidates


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
            if "create_publisher" not in text and "create_subscription" not in text:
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
            print(f"  {c['file']}: {c['topic']} {c['entity']} {c['policies']}")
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
