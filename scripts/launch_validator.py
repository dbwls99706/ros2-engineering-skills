#!/usr/bin/env python3
"""Static analysis for ROS 2 Python launch files (*.launch.py, *_launch.py).

XML (.launch.xml) and YAML (.launch.yaml) launch files are not supported.
Check XML markup with xmllint or ament_xmllint (well-formedness only), load
and parse any format with `ros2 launch <pkg> <file> --show-args` or
`--print` (structural only), and add this static validator for Python.

Usage:
    python launch_validator.py path/to/launch_dir/
    python launch_validator.py path/to/specific.launch.py

Checks performed:
- Missing package references (FindPackageShare with non-existent packages)
- Duplicate node names in the same namespace
- Common launch file anti-patterns
- Missing config/URDF file references
- Deprecated patterns
- ComposableNode / ComposableNodeContainer validation
- IncludeLaunchDescription file existence checking
- Suppression via # noqa or # launch-validator: disable
"""

import argparse
import ast
import functools
import itertools
import os
import re
import sys
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from source_encoding import decode_source
except ImportError:  # pragma: no cover - ships next to this file
    from importlib.util import decode_source  # type: ignore[assignment]
finally:
    sys.path.pop(0)

__version__ = "0.2.0"


@dataclass
class Issue:
    file: str
    line: int
    severity: str  # "error", "warning", "info"
    message: str

    def __str__(self) -> str:
        return f"  [{self.severity.upper():7s}] {self.file}:{self.line}: {self.message}"


@dataclass
class ValidationResult:
    issues: list = field(default_factory=list)
    files_checked: int = 0

    @property
    def error_count(self) -> int:
        return sum(1 for i in self.issues if i.severity == "error")

    @property
    def warning_count(self) -> int:
        return sum(1 for i in self.issues if i.severity == "warning")


@functools.lru_cache(maxsize=4)
def _source_lines(source: str) -> tuple:
    """The lines of *source*, split once however many lines are asked about."""
    return tuple(source.splitlines())


def _line_has_suppression(source: str, lineno: int) -> bool:
    """Check if a source line contains a suppression comment."""
    lines = _source_lines(source)
    if lineno < 1 or lineno > len(lines):
        return False
    line = lines[lineno - 1]
    return "# noqa" in line or "# launch-validator: disable" in line


# ------------------------------------------------------------- launch names

# The launch and launch_ros constructors this checker models, keyed by
# (top-level package, exported name). Read from launch_ros
# actions/__init__.py and descriptions/__init__.py and from launch
# actions/__init__.py and conditions/__init__.py at the Humble to Rolling
# release tags (docs/sources.json). Humble exports PushRosNamespace only;
# Jazzy and later export PushROSNamespace and keep PushRosNamespace as an
# alias of it, so both spellings are one kind.
_LAUNCH_API = {
    ("launch_ros", "Node"): "node",
    ("launch_ros", "LifecycleNode"): "lifecycle_node",
    ("launch_ros", "ComposableNodeContainer"): "composable_node_container",
    ("launch_ros", "ComposableNode"): "composable_node",
    ("launch_ros", "PushRosNamespace"): "push_ros_namespace",
    ("launch_ros", "PushROSNamespace"): "push_ros_namespace",
    ("launch", "ExecuteProcess"): "execute_process",
    ("launch", "DeclareLaunchArgument"): "declare_launch_argument",
    ("launch", "GroupAction"): "group_action",
    ("launch", "IncludeLaunchDescription"): "include",
    ("launch", "IfCondition"): "if_condition",
    ("launch", "UnlessCondition"): "unless_condition",
    ("launch", "OpaqueFunction"): "opaque_function",
}
# A name the file never binds (a snippet, a star import) is taken for the
# launch export of that name, as it was before names were resolved.
_BARE_KINDS = {name: kind for (_package, name), kind in _LAUNCH_API.items()}
_LAUNCH_ROOTS = frozenset(("launch", "launch_ros"))
_PLACING = frozenset((None, "name", "node_name", "namespace", "node_namespace", "condition"))
_LAUNCH_PACKAGES = frozenset(("launch", "launch_ros", "launch_testing",
                              "launch_xml", "launch_yaml"))
_NAMED_PATTERNS = tuple(getattr(ast, name) for name in ("MatchAs", "MatchStar") if hasattr(ast, name))


def _dotted(expr: ast.AST) -> Optional[list]:
    """['a', 'b', 'c'] for the expression a.b.c; None for anything else."""
    parts = []
    while isinstance(expr, ast.Attribute):
        parts.append(expr.attr)
        expr = expr.value
    if not isinstance(expr, ast.Name):
        return None
    parts.append(expr.id)
    parts.reverse()
    return parts


class ImportNames:
    """What each name of a module is bound to, file-wide, to resolve the callee of a call.

    Imports anywhere in the file count, function bodies included. Any other
    binding of a name (a def or class, an assignment, a parameter, a loop,
    `with`, `except` or `match` target) is something this checker does not
    model, except that `x = a.b.c` is followed as an alias. A relative import
    is not launch. A name bound in several ways is decided only when every
    binding agrees; a function may rebind a name only in ways listed here.
    With *base*, the table of the file a code fragment goes into, the
    fragment's bindings are added to the file's.
    """

    _ALIAS_DEPTH = 4

    def __init__(self, tree: Optional[ast.AST] = None, base: Optional["ImportNames"] = None):
        self._bindings: dict = {name: list(found) for name, found in base._bindings.items()} if base else {}
        self.stars: set = set(base.stars) if base else set()  # packages of the star imports, "" for a relative one
        self._dicts: dict = {name: list(found) for name, found in base._dicts.items()} if base else {}  # name -> values
        self._shared: set = set(base._shared) if base else set()  # names of which the dict may be changed
        self._passed: dict = {}  # name -> its options()
        if tree is None:
            return
        aliased: set = set()
        methods: set = set()
        read: set = set()  # id(name) of a dict that is unpacked, or of which an item is read
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        self._bind(alias.asname, ("module", alias.name))
                    else:
                        top = alias.name.partition(".")[0]
                        self._bind(top, ("module", top))
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name == "*":  # the names stay unbound and are matched by name
                        self.stars.add("" if node.level else (node.module or "").partition(".")[0])
                        continue
                    if node.level or not node.module:
                        self._bind(alias.asname or alias.name, ("other",))
                    else:
                        self._bind(alias.asname or alias.name, ("module", f"{node.module}.{alias.name}"))
            elif isinstance(node, ast.ClassDef):
                self._bind(node.name, ("other",))
                methods.update(id(item) for item in node.body)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self._bind(node.name, ("other",) if id(node) in methods else ("def", node))
            elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and node.value.value is None:
                # `except ImportError: Node = None`: a call of it is a call of the other binding.
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        aliased.add(id(target))
                        self._bind(target.id, ("none",))
            elif isinstance(node, ast.Assign) and _dotted(node.value) is not None:
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        aliased.add(id(target))
                        self._bind(target.id, ("alias", node.value))
            elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
                if id(node) not in aliased:
                    self._bind(node.id, ("other",))
            elif isinstance(node, ast.arg):
                self._bind(node.arg, ("other",))
            elif isinstance(node, (ast.ExceptHandler,) + _NAMED_PATTERNS) and node.name:
                self._bind(node.name, ("other",))
            elif isinstance(getattr(node, "rest", None), str):  # MatchMapping **rest
                self._bind(getattr(node, "rest"), ("other",))
            elif isinstance(node, ast.keyword) and node.arg is None or isinstance(
                    node, ast.Subscript) and isinstance(node.ctx, ast.Load) or isinstance(
                    node, ast.Attribute) and node.attr in ("get", "items", "keys", "values"):
                read.add(id(node.value))
            elif isinstance(node, ast.Dict):
                read.update(id(value) for key, value in zip(node.keys, node.values) if key is None)
            elif isinstance(node, ast.Name) and id(node) not in read:
                self._shared.add(node.id)
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if len(targets) == 1 and isinstance(targets[0], ast.Name):  # not `front = rear = {}`: one dict
                    self._dicts.setdefault(targets[0].id, []).append(node.value)

    def _bind(self, name: str, binding: tuple) -> None:
        self._bindings.setdefault(name, []).append(binding)

    def outcomes(self, expr: ast.AST, depth: int = 0) -> set:
        """{(origin, path)} for what *expr* names.

        origin is 'launch' (path is a dotted name under launch or
        launch_ros), 'unbound' (path is a bare name nothing in the file
        binds), 'other' (bound to something else) or 'unknown' (not a dotted
        name, or an attribute of an unbound name that is not a launch package).
        """
        parts = _dotted(expr)
        if parts is None or depth > self._ALIAS_DEPTH:
            return {("unknown", "")}
        root, rest = parts[0], parts[1:]
        bindings = self._bindings.get(root)
        if not bindings:
            if not rest:
                return {("unbound", root)}
            return {("launch", ".".join(parts))} if root in _LAUNCH_ROOTS else {("unknown", "")}
        found = set()
        for binding in [one for one in bindings if one != ("none",)] or [("other",)]:
            if binding[0] == "module":
                path = ".".join([binding[1]] + rest)
                found.add(("launch" if path.partition(".")[0] in _LAUNCH_ROOTS else "other", path))
            elif binding[0] == "alias":
                for origin, path in self.outcomes(binding[1], depth + 1):
                    if not rest:
                        found.add((origin, path))
                    elif origin == "launch":
                        found.add((origin, ".".join([path] + rest)))
                    else:
                        found.add((origin if origin == "other" else "unknown", ""))
            else:
                found.add(("other", ""))
        return found

    def kind(self, call: ast.Call) -> Optional[str]:
        """The launch constructor *call* resolves to, or None when it is not one or not decided."""
        kinds = set()
        for origin, path in self.outcomes(call.func):
            if origin == "launch":
                kinds.add(_LAUNCH_API.get((path.partition(".")[0], path.rpartition(".")[2])))
            elif origin == "unbound":
                kinds.add(_BARE_KINDS.get(path))
            else:
                kinds.add(None)
        return kinds.pop() if len(kinds) == 1 else None

    def foreign(self, call: ast.Call) -> bool:
        """The callee is bound in this file, and not (only) to launch or launch_ros."""
        return any(origin == "other" for origin, _ in self.outcomes(call.func))

    def exported(self, call: ast.Call) -> Optional[tuple]:
        """(library, name) the callee of *call* is imported from, whatever the file calls it.

        `Node as RosNode` is ("launch_ros", "Node"). None when a binding of the
        callee is not an absolute import, or when two bindings disagree.
        """
        found = {(path.partition(".")[0], path.rpartition(".")[2]) if origin in ("launch", "other") and path else None
                 for origin, path in self.outcomes(call.func)}
        return found.pop() if len(found) == 1 else None

    def of_launch(self, call: ast.Call) -> bool:
        """The callee is a class of launch or launch_ros, or may be one from a star import."""
        return all(origin == "launch" or origin == "unbound" and path[:1].isupper()
                   for origin, path in self.outcomes(call.func))

    def options(self, given: Optional[ast.AST], depth: int = 0) -> set:
        """The keywords that `**given` may pass, with None among them when the file does not show them all.

        They are shown by a dict of the file that is written with its keys, and
        that is only read (d['x'], d.get('x'), d.items()) or unpacked when a variable holds it.
        """
        found: set = set()
        if isinstance(given, ast.Name):
            dicts = self._dicts.get(given.id, ())
            if (not dicts or len(dicts) != len(self._bindings[given.id]) or given.id in self._shared
                    or depth == self._ALIAS_DEPTH):
                return {None}
            if given.id not in self._passed:
                self._passed[given.id] = {None}  # for a dict that unpacks itself
                self._passed[given.id] = found.union(*(self.options(one, depth + 1) for one in dicts))
            return self._passed[given.id]
        if isinstance(given, ast.Dict):
            return found.union(*(self.options(value, depth) if key is None else {_literal(key)}
                                 for key, value in zip(given.keys, given.values)))
        if isinstance(given, ast.Call) and _dotted(given.func) == ["dict"] and not given.args:
            return found.union(*(self.options(kw.value, depth) if kw.arg is None else {kw.arg}
                                 for kw in given.keywords))
        return {None}

    def known(self, call: ast.Call) -> bool:
        """The callee is shown to come from a launch package, whatever it is."""
        return all(path.partition(".")[0] in _LAUNCH_PACKAGES
                   or origin == "unbound" and path[:1].isupper() and self.stars <= _LAUNCH_PACKAGES
                   for origin, path in self.outcomes(call.func))

    def unique_def(self, name: str) -> Optional[ast.AST]:
        """The def that is the only binding of *name* in the file (methods excluded)."""
        bindings = self._bindings.get(name, ())
        if len(bindings) == 1 and bindings[0][0] == "def":
            return bindings[0][1]
        return None


def import_names(tree: ast.AST, base: Optional[ImportNames] = None) -> ImportNames:
    """The name table that action_kind() resolves calls with; *base* is that of the file a fragment goes into."""
    return ImportNames(tree, base)


def action_kind(call: ast.Call, names: Optional[ImportNames]) -> Optional[str]:
    """The launch or launch_ros constructor *call* makes, as a kind ('node', 'group_action', ...).

    A kind is given only when the callee resolves to an export of launch or
    launch_ros (any spelling or alias the file imports), or is a bare name the
    file never binds. A callee bound to anything else (rclpy's Node, a local
    class, a wrapper from another module, a relative import) has no kind, and
    neither has one whose bindings disagree. *names* None resolves every bare
    name by its spelling.
    """
    return (names if names is not None else ImportNames()).kind(call)


# Constructor signatures, the same at the Humble to Rolling release tags
# (docs/sources.json): kind -> (parameters that may be given positionally,
# parameters without a default). Node and its subclasses, ExecuteProcess and
# ComposableNode take keywords only; LifecycleNode and ComposableNodeContainer
# add keyword-only name and namespace to Node's executable; package is
# Optional and without it launch runs the executable through PATH.
_SIGNATURES = {
    "node": ((), ("executable",)),
    "lifecycle_node": ((), ("executable", "name", "namespace")),
    "composable_node_container": ((), ("executable", "name", "namespace")),
    "execute_process": ((), ("cmd",)),
    "composable_node": ((), ("plugin", "package")),
    "declare_launch_argument": (("name",), ("name",)),
    "group_action": (("actions",), ("actions",)),
}
# Wording kept from before the signatures were tabled; every other missing
# argument reads "<spelling>() missing required '<argument>' argument".
_MISSING_WORDING = {
    ("execute_process", "cmd"): "{0}() missing 'cmd' argument",
    ("composable_node", "plugin"): "{0}() missing required 'plugin' argument.",
    ("composable_node", "package"): "{0}() missing required 'package' argument.",
    ("group_action", "actions"): ("{0}() has no 'actions' argument; GroupAction requires it, "
                                  "so building the launch description raises TypeError."),
}
_NODE_KINDS = ("node", "lifecycle_node", "composable_node_container")
_STRUCTURAL = ("flow", "reach")


def _literal(node: Optional[ast.AST]) -> Optional[str]:
    """The text of a string literal, None for anything else."""
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _absent(call: ast.Call, name: str, positional: tuple = ()) -> bool:
    """*name* is provably not passed to *call*.

    `**kwargs` may pass any argument, and `*args` any one that can be given
    positionally; a keyword-only argument cannot come from `*args`.
    """
    if any(kw.arg == name or kw.arg is None for kw in call.keywords):
        return False
    if name in positional:
        if any(isinstance(arg, ast.Starred) for arg in call.args):
            return False
        return positional.index(name) >= len(call.args)
    return True


class LaunchFileVisitor(ast.NodeVisitor):
    """AST visitor that checks launch file patterns."""

    def __init__(self, filepath: str, source: str, names: Optional[ImportNames] = None,
                 reach: Optional[dict] = None):
        self.filepath = filepath
        self.source = source
        self.names = names if names is not None else ImportNames()
        # id(def) -> ('reach', key) for functions that are not shown to run
        # together with the entry point (see _reach_markers).
        self._reach = reach or {}
        self._reach_stack: list = []
        self.issues: list[Issue] = []
        # (name, namespace, line, condition fingerprints)
        self.node_names: list[tuple[str, str, int, tuple]] = []
        # (name, call, namespace or None when it is dynamic, conditions) of
        # every node whose name is read, as it is written; pushes is whether
        # the file pushes a namespace at all (see _PlaceVisitor).
        self.written: list[tuple[str, ast.Call, Optional[str], tuple]] = []
        self.pushes = False
        # Enclosing function definitions, so `return` statements can be
        # attributed to the function they leave.
        self._function_stack: list[str] = []
        # Namespaces pushed by PushRosNamespace actions in enclosing action
        # lists (tracked at the list literal, so lists assigned to variables
        # and passed as GroupAction(actions=var) are scoped too). None means
        # the pushed namespace is dynamic (e.g. LaunchConfiguration) and
        # cannot be resolved statically.
        self._group_namespace_stack: list[Any] = []
        # Fingerprints of condition= arguments on enclosing GroupActions.
        self._condition_stack: list[tuple] = []
        self._composable_containers: list[tuple[str, int]] = []  # (name, line)
        self._composable_nodes: list[tuple[str, int]] = []  # (plugin, line)
        self._included_files: list[str] = []

    def _add(self, node: ast.AST, severity: str, message: str) -> None:
        lineno = getattr(node, 'lineno', 0)
        if _line_has_suppression(self.source, lineno):
            return
        self.issues.append(Issue(self.filepath, lineno, severity, message))

    def _kind(self, node: ast.Call) -> Optional[str]:
        return self.names.kind(node)

    def _visit_function(self, node: ast.AST) -> None:
        self._function_stack.append(f"{node.name}@{node.lineno}")  # type: ignore[attr-defined]
        self._reach_stack.append(self._reach.get(id(node)))
        self.generic_visit(node)
        self._reach_stack.pop()
        self._function_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def _conditions(self) -> tuple:
        """The markers a node built here carries: enclosing conditions and
        control flow, and the reach marker of the innermost function."""
        conds = tuple(self._condition_stack)
        if self._reach_stack and self._reach_stack[-1] is not None:
            conds += (self._reach_stack[-1],)
        return conds

    def _visit_flow(self, marker: tuple, statements: list) -> None:
        # Python control flow scopes like a launch condition: actions built
        # in the two branches of one `if`, or returned by two different
        # `return` statements of one function (an OpaqueFunction returns
        # once), are never launched together, so a shared name there is not
        # a provable collision.
        self._condition_stack.append(marker)
        for statement in statements:
            self.visit(statement)
        self._condition_stack.pop()

    def visit_If(self, node: ast.If) -> None:
        self.visit(node.test)
        where = f"{node.lineno}:{node.col_offset}"
        self._visit_flow(("flow", f"if-body@{where}"), node.body)
        self._visit_flow(("flow", f"if-else@{where}"), node.orelse)

    def visit_Return(self, node: ast.Return) -> None:
        if node.value is None:
            return
        owner = self._function_stack[-1] if self._function_stack else "module"
        marker = ("flow", f"return@{owner}@{node.lineno}:{node.col_offset}")
        self._visit_flow(marker, [node.value])

    def visit_Call(self, node: ast.Call) -> None:
        # The kind says what the callee is (import-resolved); messages name
        # it as the file spells it.
        kind = self._kind(node)
        spelling = self._get_call_name(node)
        self.pushes |= kind == "push_ros_namespace" or spelling in ("PushRosNamespace", "PushROSNamespace")

        if kind in ("node", "lifecycle_node"):
            self._check_node_call(node, spelling, kind)

        elif kind == "execute_process":
            self._check_signature(node, kind, spelling)

        elif kind == "declare_launch_argument":
            self._check_declare_argument(node, spelling)

        elif kind == "composable_node_container":
            self._check_composable_node_container(node, spelling)

        elif kind == "composable_node":
            self._check_composable_node(node, spelling)

        elif kind == "include":
            self._check_include_launch_description(node)

        elif kind == "group_action":
            self._check_group_action(node, spelling)
            self._visit_group_scope(node)
            return  # children already visited with scope applied

        elif kind in ("if_condition", "unless_condition"):
            self._check_condition(node, spelling)

        elif kind == "push_ros_namespace":
            self._check_push_ros_namespace(node, spelling)

        self.generic_visit(node)

    def _check_signature(self, node: ast.Call, kind: str, spelling: str) -> bool:
        """Report the arguments the constructor's signature makes a TypeError.

        A positional argument beyond what the signature takes positionally
        raises TypeError whatever `*args` and `**kwargs` hold: one error, and
        no finding about absent arguments for this call (False is returned).
        Otherwise each required argument that is provably not passed is an
        error; one that `**kwargs`, or `*args` where it may be positional,
        could pass is not decided.
        """
        positional, required = _SIGNATURES[kind]
        given = [arg for arg in node.args if not isinstance(arg, ast.Starred)]
        if len(given) > len(positional):
            if positional:
                message = (f"{spelling}() takes only '{positional[0]}' positionally; the extra "
                           f"positional argument(s) raise TypeError when the launch description is built.")
            else:
                message = (f"{spelling}() takes keyword arguments only; the positional argument(s) "
                           f"raise TypeError when the launch description is built. "
                           f"Name them (e.g. {required[0]}=...).")
            self._add(node, "error", message)
            return False
        for name in required:
            if _absent(node, name, positional):
                wording = _MISSING_WORDING.get((kind, name), "{0}() missing required '{1}' argument")
                self._add(node, "error", wording.format(spelling, name))
        return True

    def _visit_group_scope(self, node: ast.Call) -> None:
        """Visit a GroupAction's children tracking condition scope.

        Namespace pushes are handled at the action-list level (visit_List),
        so a list literal assigned to a variable and later passed as
        GroupAction(actions=var) gets the same namespace scoping as an
        inline list.
        """
        cond = self._get_keyword_value(node, "condition")
        if cond is not None:
            self._condition_stack.append(self._condition_fingerprint(cond))
        self.generic_visit(node)
        if cond is not None:
            self._condition_stack.pop()

    def _condition_fingerprint(self, cond: ast.AST) -> tuple:
        """Structural fingerprint of a condition= expression.

        IfCondition/UnlessCondition are distinguished by kind so that an
        If/Unless pair over the same expression can be proven mutually
        exclusive. ast.dump gives structural (not object) identity, which
        is what launch semantics need: two IfCondition(LaunchConfiguration
        ('x')) calls evaluate identically at runtime.
        """
        if isinstance(cond, ast.Call):
            call_kind = self._kind(cond)
            if call_kind in ("if_condition", "unless_condition"):
                kind = "if" if call_kind == "if_condition" else "unless"
                arg: Optional[ast.AST] = cond.args[0] if cond.args else None
                if arg is None and cond.keywords:
                    arg = cond.keywords[0].value
                return (kind, ast.dump(arg) if arg is not None else "<unknown>")
        return ("other", ast.dump(cond))

    def visit_List(self, node: ast.List) -> None:
        """Visit list elements applying PushRosNamespace scope.

        Mirrors launch runtime semantics: a PushRosNamespace action applies
        to the actions that follow it in the same list. The pushed namespace
        is popped when the list ends, so it never leaks to siblings. Either
        spelling (PushRosNamespace, PushROSNamespace) and any alias counts.
        """
        pushes = 0
        for elt in node.elts:
            if (isinstance(elt, ast.Call)
                    and self._kind(elt) == "push_ros_namespace"):
                self.visit(elt)
                ns_arg = elt.args[0] if elt.args else self._get_keyword_value(
                    elt, "namespace")
                if ns_arg is None and not _absent(elt, "namespace", ("namespace",)):
                    # PushROSNamespace(**k): the namespace comes from where
                    # the file does not show; dynamic, like a substitution.
                    self._group_namespace_stack.append(None)
                    pushes += 1
                elif ns_arg is not None:
                    # None entry = dynamic namespace, unresolvable statically
                    self._group_namespace_stack.append(
                        self._get_string_value(ns_arg))
                    pushes += 1
            elif (isinstance(elt, ast.Call)
                  and self._get_call_name(elt) in ("PushRosNamespace", "PushROSNamespace")):
                # A push spelling that is not launch_ros's (a wrapper from
                # another module): what it pushes is unknown, so the nodes
                # after it are not compared.
                self.visit(elt)
                self._group_namespace_stack.append(None)
                pushes += 1
            else:
                self.visit(elt)
        for _ in range(pushes):
            self._group_namespace_stack.pop()

    def _get_call_name(self, node: ast.Call) -> str:
        if isinstance(node.func, ast.Name):
            return node.func.id
        elif isinstance(node.func, ast.Attribute):
            return node.func.attr
        return ""

    def _get_keyword_value(self, node: ast.Call, keyword: str) -> Optional[ast.AST]:
        for kw in node.keywords:
            if kw.arg == keyword:
                return kw.value
        return None

    def _get_string_value(self, node: ast.AST) -> Optional[str]:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        return None

    def _check_package(self, node: ast.Call, spelling: str, exec_node: Optional[ast.AST]) -> None:
        """No package=: launch runs the executable by name through PATH (an info).

        Node's package is Optional; without it the command is [executable]
        and the operating system looks the name up on PATH, where
        lib/<package> is not. Not reported when the executable is missing
        (that is an error already) or is a path (see the absolute-path
        warning), or when **kwargs may pass a package.
        """
        if exec_node is None or not _absent(node, "package"):
            return
        exe = self._get_string_value(exec_node)
        if exe is not None and ("/" in exe or os.sep in exe):
            return
        shown = f"'{exe}'" if exe is not None else "the executable"
        self._add(node, "info",
                  f"{spelling}() has no 'package': launch runs {shown} through PATH; "
                  f"executables installed to lib/<package> are found only with package=.")

    def _check_node_call(self, node: ast.Call, spelling: str, kind: str) -> None:
        exec_node = self._get_keyword_value(node, "executable")
        name_node = self._get_keyword_value(node, "name")
        ns_node = self._get_keyword_value(node, "namespace")

        # PushRosNamespace affects execution context; it does not supply this
        # constructor's required keyword. **kwargs prevents a static conclusion.
        if self._check_signature(node, kind, spelling):
            # Check for missing output='screen' (common oversight)
            if _absent(node, "output"):
                self._add(node, "info",
                          f"{spelling}() has no 'output' argument. "
                          f"Add output='screen' to see node logs in terminal.")
            self._check_package(node, spelling, exec_node)

        # Check for hardcoded absolute path in executable (anchored at the
        # executable= line so the regex pass can recognise it as a duplicate)
        if exec_node is not None:
            exec_str = self._get_string_value(exec_node)
            if exec_str is not None and os.path.isabs(exec_str):
                if _absent(node, "package"):
                    self._add(exec_node, "warning",
                              f"Hardcoded absolute path '{exec_str}' in 'executable' and no "
                              f"'package': launch runs this path as written. For an installed "
                              f"executable give package= and the bare executable name.")
                else:
                    self._add(exec_node, "warning",
                              f"Hardcoded absolute path '{exec_str}' in 'executable'. "
                              f"Use just the executable name and let the package "
                              f"resolve the path.")

        # Track node names for duplicate detection
        # Also consider deprecated 'node_name' for duplicate tracking
        # Skip duplicate check if the namespace is dynamic (LaunchConfiguration
        # etc.), either on the node itself or pushed by an enclosing group.
        deprecated_name_node = self._get_keyword_value(node, "node_name")
        effective_name_node = name_node or deprecated_name_node
        # Resolve both legacy aliases together when reviewing a migration.
        # Treating node_name as a name but dropping node_namespace invents
        # root-namespace collisions. Constructor compatibility is checked above.
        effective_ns_node = ns_node if ns_node is not None else self._get_keyword_value(
            node, "node_namespace")
        name_str = self._get_string_value(effective_name_node) if effective_name_node else None
        ns_str = self._get_string_value(effective_ns_node) if effective_ns_node else ""
        ns_is_dynamic = effective_ns_node is not None and ns_str is None
        conds = self._conditions()
        own_cond = self._get_keyword_value(node, "condition")
        if own_cond is not None:
            conds = conds + (self._condition_fingerprint(own_cond),)
        # **kwargs can pass namespace= or condition=, both keyword-only: such a
        # node is compared only when the call names both itself, or when the
        # dict is written in the file without them.
        unread = (ns_node is None or own_cond is None) and not all(
            self.names.options(kw.value).isdisjoint(_PLACING) for kw in node.keywords if kw.arg is None)
        if name_str:
            self._note_node(node, name_str, None if ns_is_dynamic or unread else ns_str or "", conds)

        # Check for deprecated 'node_name' instead of 'name'
        if self._get_keyword_value(node, "node_name") is not None:
            self._add(node, "warning",
                      "'node_name' is deprecated. Use 'name' instead.")

        # Check for deprecated 'node_executable' instead of 'executable'
        if self._get_keyword_value(node, "node_executable") is not None:
            self._add(node, "warning",
                      "'node_executable' is deprecated. Use 'executable' instead.")

        # Check for deprecated 'node_namespace' instead of 'namespace'
        if self._get_keyword_value(node, "node_namespace") is not None:
            self._add(node, "warning",
                      "'node_namespace' is deprecated. Use 'namespace' instead.")

    def _note_node(self, node: ast.Call, name: str, own: Optional[str], conds: tuple) -> None:
        """Keep a named node for check_duplicates(); *own* is None for a dynamic namespace= argument."""
        namespace = None if own is None else self._effective_namespace(own)
        self.written.append((name, node, namespace, conds))
        if namespace is not None:
            self.node_names.append((name, namespace, node.lineno, conds))

    def _check_declare_argument(self, node: ast.Call, spelling: str) -> None:
        if not self._check_signature(node, "declare_launch_argument", spelling):
            return
        if _absent(node, "description"):
            # Get argument name for better error message
            name = ""
            if node.args:
                name_val = self._get_string_value(node.args[0])
                if name_val:
                    name = f" '{name_val}'"
            self._add(node, "warning",
                      f"{spelling}{name} has no 'description'. "
                      f"Add description for --show-args output.")

    def _check_composable_node_container(self, node: ast.Call, spelling: str) -> None:
        """Check ComposableNodeContainer for required arguments."""
        name_node = self._get_keyword_value(node, "name")
        comp_descs = self._get_keyword_value(node, "composable_node_descriptions")

        if self._check_signature(node, "composable_node_container", spelling):
            self._check_package(node, spelling, self._get_keyword_value(node, "executable"))
            if _absent(node, "output"):
                self._add(node, "warning",
                          f"{spelling}() has no 'output' argument. "
                          "Add output='screen' to see component logs in terminal.")
            if comp_descs is None and _absent(node, "composable_node_descriptions"):
                self._add(node, "info",
                          f"{spelling}() has no 'composable_node_descriptions'. "
                          "Components can be loaded dynamically via LoadComposableNodes.")

        # Track container name
        name_str = self._get_string_value(name_node) if name_node else None
        if name_str:
            self._composable_containers.append((name_str, node.lineno))

        # Check for empty composable_node_descriptions
        if isinstance(comp_descs, ast.List) and len(comp_descs.elts) == 0:
            self._add(node, "warning",
                      f"{spelling}() has empty "
                      "'composable_node_descriptions'. No components will be loaded.")

    def _check_composable_node(self, node: ast.Call, spelling: str) -> None:
        """Check ComposableNode for required arguments."""
        plugin_node = self._get_keyword_value(node, "plugin")

        if plugin_node is not None:
            # Validate plugin string format (should be 'namespace::ClassName')
            plugin_str = self._get_string_value(plugin_node)
            if plugin_str is not None:
                self._composable_nodes.append((plugin_str, node.lineno))
                if "::" not in plugin_str:
                    self._add(node, "warning",
                              f"ComposableNode plugin '{plugin_str}' does not contain "
                              f"'::'. Expected format: 'namespace::ClassName' "
                              f"(e.g., 'my_pkg::MyNode').")
        self._check_signature(node, "composable_node", spelling)

    def _check_include_launch_description(self, node: ast.Call) -> None:
        """Check IncludeLaunchDescription for file existence."""
        if node.args:
            first_arg: Optional[ast.AST] = node.args[0]
        else:
            first_arg = self._get_keyword_value(
                node, "launch_description_source")
        if first_arg is None:
            return

        launch_path = None
        if isinstance(first_arg, ast.Call):
            source_name = self._get_call_name(first_arg)
            if source_name.endswith("LaunchDescriptionSource"):
                if first_arg.args:
                    launch_path = self._get_string_value(first_arg.args[0])
        elif isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
            launch_path = first_arg.value

        if launch_path is not None:
            # Track for circular include detection
            self._included_files.append(launch_path)

        if launch_path is not None and _never_a_file(launch_path):
            self._add(node, "warning",
                      f"IncludeLaunchDescription references {ascii(launch_path)}, which holds a "
                      f"character no file name can have; the include fails.")
        elif launch_path is not None and not os.path.isabs(launch_path):
            base_dir = os.path.dirname(self.filepath)
            resolved = os.path.normpath(os.path.join(base_dir, launch_path))
            base_real = os.path.realpath(base_dir)
            resolved_real = os.path.realpath(resolved)
            try:
                escapes = os.path.commonpath(
                    [base_real, resolved_real]) != base_real
            except ValueError:
                escapes = True
            if escapes:
                self._add(node, "warning",
                          f"IncludeLaunchDescription references '{launch_path}' "
                          f"which resolves outside the launch directory "
                          f"('{resolved}'). Prefer a package share path "
                          f"(get_package_share_directory) for portability.")
            elif not os.path.exists(resolved):
                self._add(node, "warning",
                          f"IncludeLaunchDescription references '{launch_path}' "
                          f"but the file was not found at '{resolved}'.")
            elif os.path.abspath(resolved) == os.path.abspath(self.filepath):
                self._add(node, "error",
                          f"Circular include detected: '{launch_path}' "
                          f"includes itself.")
        elif launch_path is not None and os.path.isabs(launch_path):
            if not os.path.exists(launch_path):
                self._add(node, "warning",
                          f"IncludeLaunchDescription references '{launch_path}' "
                          f"but the file was not found.")
            elif os.path.abspath(launch_path) == os.path.abspath(self.filepath):
                self._add(node, "error",
                          f"Circular include detected: '{launch_path}' "
                          f"includes itself.")

    def _check_group_action(self, node: ast.Call, spelling: str) -> None:
        """Check GroupAction for common issues."""
        if not self._check_signature(node, "group_action", spelling):
            return
        if _absent(node, "actions", ("actions",)):
            return

        # Check for scoped=False with PushRosNamespace (common mistake)
        scoped_node = self._get_keyword_value(node, "scoped")
        if scoped_node is not None:
            if isinstance(scoped_node, ast.Constant) and scoped_node.value is False:
                # scoped=False means PushRosNamespace inside won't create
                # an isolated namespace scope — this is sometimes intentional
                # but often a mistake
                self._add(node, "info",
                          f"{spelling}(scoped=False): namespace push inside this "
                          "group will affect the parent scope. Use scoped=True "
                          "(default) for namespace isolation.")

    def _check_condition(self, node: ast.Call, func_name: str) -> None:
        """Check IfCondition/UnlessCondition (as the file spells them) for proper usage."""
        if not node.args and not node.keywords:
            self._add(node, "error",
                      f"{func_name}() called without a condition argument.")
            return

        # Get the condition argument (first positional or 'predicate' keyword)
        cond = node.args[0] if node.args else self._get_keyword_value(node, "predicate")
        if cond is None:
            return

        # Check if condition is a raw string literal instead of LaunchConfiguration
        if isinstance(cond, ast.Constant) and isinstance(cond.value, str):
            val = cond.value.lower()
            if val in ("true", "false", "1", "0"):
                self._add(node, "warning",
                          f"{func_name}('{cond.value}'): using a hardcoded string "
                          f"makes this condition always {'true' if val in ('true', '1') else 'false'}. "
                          f"Use LaunchConfiguration('arg_name') for dynamic conditions.")
            elif re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", cond.value):
                # A bare word is passed as it stands. It is not the value of
                # the launch argument with that name, and it is not a boolean.
                self._add(node, "error",
                          f"{func_name}('{cond.value}') is given the text '{cond.value}' "
                          f"itself, not the value of a launch argument. It is not 'true' or "
                          f"'false', so launch fails when the condition is evaluated. "
                          f"Use {func_name}(LaunchConfiguration('{cond.value}')).")

    def _check_push_ros_namespace(self, node: ast.Call, spelling: str) -> None:
        """Check PushRosNamespace (either spelling) for common issues."""
        if not node.args and not node.keywords:
            self._add(node, "error",
                      f"{spelling}() called without a namespace argument.")
            return

        ns_arg = node.args[0] if node.args else self._get_keyword_value(
            node, "namespace")
        if ns_arg is not None:
            ns_str = self._get_string_value(ns_arg)
            if ns_str is not None and ns_str == "":
                self._add(node, "warning",
                          f"{spelling}(''): empty namespace has no effect.")

    def _effective_namespace(self, node_ns: str) -> Optional[str]:
        """Combine group-pushed namespaces with the node's own namespace.

        Returns None when an enclosing group pushes a dynamic namespace,
        meaning the effective namespace cannot be determined statically.
        """
        if node_ns.startswith("/"):
            return node_ns
        if None in self._group_namespace_stack:
            return None
        parts = [ns for ns in self._group_namespace_stack if ns]
        if node_ns:
            parts.append(node_ns)
        return "/".join(p.strip("/") for p in parts if p.strip("/"))

    @staticmethod
    def _conditions_mutually_exclusive(a: tuple, b: tuple) -> bool:
        """Provably exclusive: an IfCondition(X) on one side paired with an
        UnlessCondition(X) over a structurally identical X on the other."""
        opposite = {"if": "unless", "unless": "if"}
        return any((opposite[kind], expr) in b
                   for kind, expr in a if kind in opposite)

    @staticmethod
    def _flows_mutually_exclusive(a: tuple, b: tuple) -> bool:
        """Different branches of one `if`, or different `return` statements
        of one function: at most one side runs per evaluation."""
        for kind_a, flow_a in a:
            if kind_a != "flow":
                continue
            for kind_b, flow_b in b:
                if kind_b != "flow" or flow_a == flow_b:
                    continue
                head_a, _, tail_a = flow_a.partition("@")
                head_b, _, tail_b = flow_b.partition("@")
                if head_a.startswith("if-") and head_b.startswith("if-") and tail_a == tail_b:
                    return True
                if (head_a == "return" and head_b == "return"
                        and tail_a.rsplit("@", 1)[0] == tail_b.rsplit("@", 1)[0]):
                    return True
        return False

    def check_duplicates(self) -> None:
        """Check for duplicate node names in the same effective namespace.

        launch_ros starts both processes and logs a warning when two nodes
        share a fully qualified name; this checker reports an error because
        two nodes then answer to one name. Severity depends on what can be
        proven statically:
        - both unconditional, or both guarded by structurally identical
          conditions and the same control flow, in one function or in
          functions the entry point runs together -> error (they always
          coexist when launched)
        - If/Unless pair over the same expression -> provably exclusive,
          no issue
        - in functions the file does not show running in one launch (helpers
          called under a condition, through a table or a method) -> warning
        - in different branches of one `if` or in different `return`
          statements of one function -> warning: only one side is built
          per evaluation, but the file does not prove which
        - otherwise (differing or unknown conditions) -> warning: they
          collide only if the conditions are true simultaneously

        Every earlier definition is compared, not only the first: a pair
        inside one return list collides even when an earlier definition
        sits in another branch.
        """
        # Per name, the first line of each distinct condition fingerprint, in
        # order. Definitions under the same conditions decide the same way, so
        # comparing with the first of them is comparing with every one.
        seen: dict[str, dict[tuple, int]] = {}
        for name, ns, line, conds in self.node_names:
            earlier = seen.setdefault(f"{ns}/{name}", {})
            verdict = self._beside(earlier, conds)
            earlier.setdefault(conds, line)
            if verdict:
                self._add_duplicate(name, ns, line, *verdict)

    def _beside(self, earlier: dict, conds: tuple) -> Optional[tuple]:
        """What _verdict() says of a node under *conds* and those in *earlier* that do not exclude it, if any.

        One under the same conditions settles it alone. Without one, no more
        of them are looked at than the remark needs. Conditions can exclude
        themselves (an If and an Unless of one expression): then no node under
        them is built.
        """
        same_line = earlier.get(conds)
        if same_line is not None and not self._conditions_mutually_exclusive(conds, conds):
            return self._verdict([(same_line, conds)], conds)
        beside = ((line, others) for others, line in earlier.items()
                  if not self._conditions_mutually_exclusive(others, conds))
        first = next(beside, None)
        if first is None:
            return None
        return first[0], "warning", self._remark(
            itertools.chain((first[1],), (others for _line, others in beside)), conds)

    def _add_duplicate(self, name: str, ns: str, line: int, first_line: int, severity: str, extra: str) -> None:
        if not _line_has_suppression(self.source, line):
            self.issues.append(Issue(
                self.filepath, line, severity,
                f"Duplicate node name '{name}' in namespace '{ns}' "
                f"(first defined at line {first_line}){extra}"))

    def _verdict(self, candidates: list, conds: tuple) -> tuple:
        """(line of the earlier node, severity, remark) for a node under *conds*
        and the (line, conditions) of the earlier nodes that share its name."""
        same = [first_line for first_line, first_conds in candidates
                if first_conds == conds]
        if same:
            extra = (" (both guarded by the same condition)"
                     if any(kind not in _STRUCTURAL for kind, _ in conds) else "")
            return same[0], "error", extra
        return candidates[0][0], "warning", self._remark((first_conds for _, first_conds in candidates), conds)

    def _remark(self, earlier: Iterator, conds: tuple) -> str:
        """The remark on a node under *conds* beside nodes under each of the *earlier* conditions, none the same.

        *earlier* is gone through once and only as far as the remark needs it:
        to hold two branches against each other can take long.
        """
        reached = _without_reach(conds)
        passed = []
        for first_conds in earlier:
            passed.append(first_conds)
            if _without_reach(first_conds) != reached:
                break
        else:
            return (" (in different functions; the file does not show "
                    "that both are used in one launch)")
        if all(self._flows_mutually_exclusive(first_conds, conds)
               for first_conds in itertools.chain(passed, earlier)):
            return (" (in different branches or return statements; "
                    "only one of them is built per evaluation)")
        return (" (conditional; collides if the conditions are "
                "true simultaneously)")


def _names_suppress(node: ast.AST) -> bool:
    return any("suppress" in (getattr(one, "id", ""), getattr(one, "attr", "")) for one in ast.walk(node))


def _is_true(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value is True


def _without_reach(conds: tuple) -> tuple:
    return tuple(marker for marker in conds if marker[0] != "reach")


# Statements and expressions that may skip what they contain: a call inside
# one is not shown to run whenever the enclosing function runs.
_BRANCHING = tuple(getattr(ast, name) for name in (
    "If", "IfExp", "BoolOp", "For", "AsyncFor", "While", "Try", "TryStar", "Match",
    "ListComp", "SetComp", "DictComp", "GeneratorExp") if hasattr(ast, name))
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
_ENTRY_NAMES = ("generate_launch_description", "generate_test_description")


_ENVIRONMENT = "$ENVIRONMENT"  # stands beside the names of launch configurations
_WRITERS = ("SetLaunchConfiguration", "UnsetLaunchConfiguration")
_NO_NODES = ("DeclareLaunchArgument", "EmitEvent", "LogInfo", "SetEnvironmentVariable", "Shutdown")
# What may change a namespace, a launch configuration or a variable behind the back of this check.
_HIDDEN = frozenset(("PushLaunchConfigurations", "PopLaunchConfigurations", "ResetLaunchConfigurations",
                     "exec", "eval", "globals", "locals", "vars", "setattr"))
_HIDDEN_TEXT = re.compile(r"ros_namespace|(.*:)?__(ns|node|name)|.*\b__(ns|node|name):=.*", re.DOTALL)
# Substitutions that give one value as long as the launch configurations in them stay.
_STEADY = frozenset(("LaunchConfiguration", "PythonExpression", "TextSubstitution", "EqualsSubstitution",
                     "NotEqualsSubstitution", "NotSubstitution", "AndSubstitution", "OrSubstitution"))
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_NEW_SCOPES = _SCOPES + _COMPREHENSIONS
_LOOPS = (ast.For, ast.AsyncFor, ast.While) + _COMPREHENSIONS
# Calls that give a text, which is then the same wherever the variable that holds it is used.
_TEXTS = ("perform", "getenv", "str", "join", "format", "lower", "upper", "strip", "replace", "environ.get",
          "perform_substitutions", "get_package_share_directory")
_MARKERS = ("pytest.mark.", "launch_testing.markers.")
_BLOCKS = tuple(getattr(ast, name) for name in (
    "If", "For", "AsyncFor", "While", "Try", "TryStar", "With", "AsyncWith", "ExceptHandler", "match_case")
    if hasattr(ast, name))
_GROUPS = ("GroupAction", "LaunchDescription")
_ADDS = ("append", "extend", "add_action")
_FILLS = ("append", "extend", "insert")
_CHANGES = _FILLS + ("pop", "remove", "clear", "update", "setdefault", "popitem", "sort", "reverse")
_MAIN = tuple(ast.dump(ast.parse(text, mode="eval").body) for text in (
    "__name__ == '__main__'", "'__main__' == __name__"))
_LONGEST = 80  # characters of a namespace that are compared, from its end
_MAY_CHANGE = " (may change)"  # behind "if" or "unless": two of these do not exclude each other
_APART = " (the check cannot tell whether both are placed in one namespace)"
_TIMER = " (on Humble, a TimerAction starts its actions outside of the group around it)"
_LATER = " (on Jazzy and later; on Humble, a TimerAction starts its actions outside of the group around it)"


class _Scope(dict):
    """name -> _Variable, for a module, function, class or comprehension."""

    is_class = False
    is_comprehension = False


class _Variable:
    """What one scope binds a name to, (value or None, blocks) each, and where it is used."""

    def __init__(self) -> None:
        self.bindings: list = []
        self.uses: list = []


class _Variables:
    """Which variables of a launch file are read as their value, and at which use.

    A variable that is bound once, and that is used once, where launch takes
    an action from (a list, GroupAction, LaunchDescription, add_action() ...),
    is read at that use as if its value were written there. The binding has
    to run whenever the use does, so it stands in the same block or in one
    around it. Watching a node (target_action=) is not a use.
    """

    def __init__(self, tree: ast.AST, names: ImportNames):
        self._names = names
        self.values: dict = {}         # id(use) -> value of a variable that is bound once
        self.followed: set = set()     # id(use) at which the value is read ...
        self.moved: set = set()        # ... and id(value), which is then not read where it is assigned
        self.shown: set = set()        # id(expression) written where launch takes an action from
        self.lists: dict = {}          # id(use), id(value) -> the list or description it is, placed as a whole
        self.roots: dict = {}          # id(use) -> (variable, value, runs with it) of a description that is returned
        self.top: set = set()          # id(value) of these descriptions
        self.in_class: set = set()     # id(value) assigned in a class body
        self.functions: dict = {}      # name -> the defs of that name
        self.methods: set = set()      # id(def) in a class
        self.additions: dict = {}      # id(value) -> what add_action() gives to such a description
        self.returned: dict = {}       # id(def) -> what its return and yield statements give
        self.exits: dict = {}          # id(def) -> how many of these statements it has
        self._giving: dict = {}        # ... and how many of them may give launch a node
        self._of: dict = {}            # id(use) -> _Variable
        self._attributes: set = set()  # names of the attributes that an __init__ assigns
        self._changed: set = set()     # names of what is changed in place
        self._meanings: dict = {}
        self._keys: dict = {}
        self._variables: list = []
        self._uses: list = []
        self.bound: dict = {}          # name -> how often the file binds it, in any scope
        self.defaults: set = set()     # launch configurations that are read with a default of their own
        self.whole: set = set()        # id(value) of the lists that nothing changes
        self.idle: set = set()         # id(value) from which launch takes no action by the variable's name
        self.unused: set = set()       # id(value) that only its variable holds, and nothing takes
        self.taken: dict = {}          # id(call) -> its arguments that launch takes actions from
        self.leaking: set = set()      # id(value) of the descriptions that code which is not read may add to
        self._loops: set = set()       # id(statement or comprehension)
        self._results: set = set()     # id(expression) that a function returns as the description
        self._added: dict = {}         # id(x) -> arguments, for each statement x.add_action(...)
        self._elements: dict = {}      # ... and as the elements of a list
        self.joined: set = set()       # id(x) of those that are read as written in the list they add to
        self.built: set = set()        # id(value) of the lists that are read with what is added to them
        self._walk(tree, (_Scope(),), (), False)
        for use, scopes, blocks, placed in self._uses:
            for depth, scope in enumerate(reversed(scopes)):
                if use.id in scope and not (depth and scope.is_class):
                    scope[use.id].uses.append((use, blocks, placed))
                    self._of.setdefault(id(use), scope[use.id])
                    if not scope.is_class:  # `robot = robot` in a class body reads the outer one
                        break
        for variable in self._variables:
            if len(variable.bindings) == 1 and variable.bindings[0][0] is not None:
                self._follow(variable, *variable.bindings[0])

    def _follow(self, variable: _Variable, value: ast.AST, home: tuple) -> None:
        self.values.update((id(use), value) for use, _, _ in variable.uses)
        uses = [use for use in variable.uses if use[2] not in (None, "grows", "read")]
        fills = [id(use[0]) for use in variable.uses if use[2] == "grows"]
        if (fills and isinstance(value, ast.List) and len(uses) == 1 and uses[0][2] and variable.uses[-1] is uses[0]
                and all(fill in self._added for fill in fills) and uses[0][1][:len(home)] == home
                and all(blocks == home for _, blocks, _ in variable.uses[:-1])
                and all(isinstance(block, tuple) for block in uses[0][1][len(home):])):
            # nodes = [a]; nodes.append(b); GroupAction(nodes): as if [a, b] were written there.
            self.joined.update(fills)
            value = ast.List([*value.elts, *(one for fill in fills for one in self._elements[fill])], ast.Load())
            self.values[id(uses[0][0])] = value
            self.shown.add(id(value))
            self.built.add(id(value))
            self.moved.add(id(variable.bindings[0][0]))
            fills = []
        self.idle.update(() if any(use[2] for use in uses) else {id(value)})
        self.unused.update(() if uses else {id(value)})
        self.whole.update({id(value)} if not fills and all(use[2] for use in uses) else ())
        if self.is_description(value) and not all(use[2] for use in uses):
            self.leaking.add(id(value))
        around = [block for block in home if not isinstance(block, tuple)]  # functions, the last one builds it
        if (self.is_description(value) and all(fill in self._added for fill in fills)
                and len(uses) == self._giving.get(around[-1] if around else None)  # no other one is returned
                and all(id(use) in self._results and blocks[:len(home)] == home  # in the function that builds it
                        and all(isinstance(block, tuple) for block in blocks[len(home):]) for use, blocks, _ in uses)):
            # `return ld` places nothing: what it holds is read where the file adds it.
            self.top.add(id(value))
            self.additions[id(value)] = [given for fill in fills for given in self._added[fill]]
            self.roots.update((id(use), (id(variable), value, blocks == home)) for use, blocks, _ in variable.uses)
        elif len(uses) == 1 and not fills and uses[0][2] and uses[0][1][:len(home)] == home:
            self.followed.add(id(uses[0][0]))
            self.moved.add(id(value))
        elif self.is_description(value) or isinstance(value, ast.List) and len(uses) == 1 and uses[0][2]:
            self.additions[id(value)] = [given for fill in fills for given in self._added.get(fill, ())]
            self.lists.update((id(one), ("list", id(variable))) for one in (value, *(u[0] for u in variable.uses)))

    def is_description(self, node: Optional[ast.AST]) -> bool:
        return isinstance(node, ast.Call) and self.role(node) == "LaunchDescription"

    def role(self, call: ast.Call) -> str:
        """The launch name of a call that starts, or watches, actions it is given; '' for any other."""
        if self._names.kind(call) == "group_action":
            return "GroupAction"
        spelling = (_dotted(call.func) or [""])[-1]
        known = (spelling in ("LaunchDescription", "TimerAction", "RegisterEventHandler", "matches_action")
                 or re.fullmatch(r"On[A-Z]\w*", spelling))
        return spelling if known and not self._names.foreign(call) else ""

    def meaning(self, node: ast.AST) -> tuple:
        """(key, launch configurations it reads, steady) of an expression.

        Expressions of one key are written alike and name the same variables.
        They have one value for sure when they are steady and the launch
        configurations (None stands for any of them) stay.
        """
        if id(node) not in self._meanings:
            self._meanings[id(node)] = self.unlike(node)  # for a variable that is its own value
            self._meanings[id(node)] = self._read(node)
        return self._meanings[id(node)]

    def unlike(self, node: ast.AST) -> tuple:
        """The meaning() of an expression that is like no other."""
        return ("one", id(node)), None, False

    def _read(self, node: ast.AST) -> tuple:
        reads: Optional[frozenset] = frozenset()
        steady = isinstance(node, (ast.Constant, ast.List, ast.Tuple, ast.JoinedStr, ast.FormattedValue,
                                   ast.BinOp, ast.keyword))
        if isinstance(node, ast.Name):
            variable = self._of.get(id(node))
            if variable is not None:
                if len(variable.bindings) > 1 or node.id in self._changed:
                    return self.unlike(node)
                value = self.values.get(id(node))
                if value is not None and self._is_text(value):
                    return ("one", id(value)), reads, True
                if value is not None:
                    key, reads, steady = self.meaning(value)
                    return key, reads, steady and not isinstance(value, ast.List)
                around = {block[0] if isinstance(block, tuple) else block for block in variable.bindings[0][1]}
                return ("variable", id(variable)), None, self._loops.isdisjoint(around)
        elif isinstance(node, ast.Call):
            if not self._names.of_launch(node):
                return self.unlike(node)
            spelling = (_dotted(node.func) or [""])[-1]
            steady = spelling in _STEADY and (spelling != "PythonExpression" or len(node.args + node.keywords) == 1)
            if spelling == "LaunchConfiguration":
                name = _literal(node.args[0] if node.args else next(
                    (kw.value for kw in node.keywords if kw.arg == "variable_name"), None))
                # With a default of its own, the value changes where the argument is declared.
                own = len(node.args) + len(node.keywords) > 1
                reads = None if name is None else frozenset((name, name + "=") if own else (name,))
            elif "Environment" in spelling:
                reads = frozenset((_ENVIRONMENT,))
        elif (isinstance(node, (ast.Lambda, ast.NamedExpr, ast.Await, ast.Yield, ast.YieldFrom))
                or isinstance(node, ast.Attribute) and node.attr in self._changed):
            return self.unlike(node)
        parts: list = [type(node).__name__]
        for name, value in ast.iter_fields(node):
            for child in value if isinstance(value, list) else [value]:
                if not isinstance(child, ast.AST):
                    parts.append(repr(child))
                elif not isinstance(child, (ast.expr_context, ast.operator)):
                    inner, more, same = self.meaning(child)
                    parts.append(inner)
                    more = more if name != "func" else frozenset()
                    reads = None if reads is None or more is None else reads | more
                    steady &= same or name == "func"
                else:
                    parts.append(type(child).__name__)
            parts.append(",")
        return ("same", self._keys.setdefault(tuple(parts), len(self._keys))), reads, steady

    @staticmethod
    def _is_text(node: ast.AST) -> bool:
        """It gives a text, and Python reads it once."""
        name = _dotted(node.func) if isinstance(node, ast.Call) else None
        if isinstance(node, ast.Call) and name is None:
            return getattr(node.func, "attr", "") in _TEXTS  # LaunchConfiguration('ns').perform(context)
        if isinstance(node, ast.Subscript):
            return (_dotted(node.value) or [""])[-1] == "environ"
        return isinstance(node, ast.JoinedStr) or name is not None and (
            name[-1] in _TEXTS or ".".join(name[-2:]) in _TEXTS)

    def shared(self, node: ast.AST) -> bool:
        """A variable that is used for more than its items()."""
        variable = self._of.get(id(node))
        return variable is not None and any(use[2] != "read" for use in variable.uses)

    def only(self, name: str) -> Any:
        """The def or class that alone has this name in the file."""
        found = self.functions.get(name, ())
        return found[0] if len(found) == 1 and self.bound.get(name) == 1 else None

    def _bind(self, scope: _Scope, name: str, value: Optional[ast.AST], blocks: tuple) -> None:
        self.bound[name] = self.bound.get(name, 0) + 1
        if name not in scope:
            scope[name] = _Variable()
            self._variables.append(scope[name])
        scope[name].bindings.append((None if scope.is_class else value, blocks))

    def _walk(self, node: Any, scopes: tuple, blocks: tuple, placed: Any, function: Any = None) -> None:
        """*placed*: launch takes an action from here (True) or not (False), or only compares it (None);
        "grows" is the list of an append(), "test" the (description, names) of a launch test."""
        scope = scopes[-1]
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load):
                self._uses.append((node, scopes, blocks, placed))
            else:
                self._bind(scope, node.id, None, blocks)
            return
        if placed is True:
            self.shown.add(id(node))
        here: dict = {}  # id(child) -> its *placed*, False when not listed
        outer: set = set()  # id(child) that is read
        if isinstance(node, _LOOPS):
            self._loops.add(id(node))
        if isinstance(node, _NEW_SCOPES):
            for part in self._outer_parts(node):  # read in the scope around, which has names of its own
                outer.add(id(part))
                self._walk(part, scopes, blocks, False, function)
            if hasattr(node, "name"):
                self._bind(scope, getattr(node, "name"), None, blocks)
                self.functions.setdefault(getattr(node, "name"), []).append(node)
                self.methods.update({id(node)} if scope.is_class else ())
            inner = _Scope()
            inner.is_class = isinstance(node, ast.ClassDef)
            inner.is_comprehension = isinstance(node, _COMPREHENSIONS)
            scopes, blocks, function = scopes + (inner,), blocks + (id(node),), node
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if len(targets) == 1 and isinstance(targets[0], ast.Name) and node.value is not None:
                self._bind(scope, targets[0].id, node.value, blocks)
                if scope.is_class:
                    self.in_class.add(id(node.value))
                self._walk(node.value, scopes, blocks, True, function)
                return
        elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
            self._walk_added(node, scopes, blocks, function)
            return
        elif isinstance(node, ast.NamedExpr):
            for one in reversed(scopes):  # in a comprehension it binds a name of the function around that
                self._bind(one, node.target.id, None, blocks)
                if not one.is_comprehension:
                    break
            outer.add(id(node.target))
        elif isinstance(node, ast.arg):
            self._bind(scope, node.arg, None, blocks)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                self._bind(scope, (alias.asname or alias.name).partition(".")[0], None, blocks)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            for name in node.names:
                for one in scopes:
                    self._bind(one, name, None, blocks)
        elif isinstance(node, (ast.ExceptHandler,) + _NAMED_PATTERNS) and node.name:
            self._bind(scope, node.name, None, blocks)
        elif isinstance(getattr(node, "rest", None), str):  # MatchMapping **rest
            self._bind(scope, node.rest, None, blocks)
        elif isinstance(node, (ast.Return, ast.Yield, ast.YieldFrom)):
            here = self._result(node, function)
        elif isinstance(node, (ast.List, ast.Tuple)) and placed:
            here = {id(element): None if placed == "test" and isinstance(element, ast.Dict) else True
                    for element in node.elts}
        elif isinstance(node, ast.Dict) and placed is None:
            here = {id(value): None for value in node.values}
        elif placed and (isinstance(node, ast.Starred)  # [a] + b, [a, *b]
                         or isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add)):
            here = {id(part): True for part in ast.iter_child_nodes(node)}
        elif isinstance(node, ast.Expr) and getattr(getattr(node.value, "func", None), "attr", "") in _ADDS:
            here = {id(node.value): True}
            call: Any = node.value
            given = [*call.args, *(kw.value for kw in call.keywords)]
            self._added[id(call.func.value)] = given
            self._elements[id(call.func.value)] = given if call.func.attr != "extend" else [
                ast.Starred(one, ast.Load()) for one in given]
        elif isinstance(node, ast.Call):
            here = self._arguments(node, bool(placed))
        elif isinstance(node, (ast.Attribute, ast.Subscript)):
            here = self._part(node, getattr(function, "name", "") == "__init__")
        elif isinstance(node, ast.keyword):
            here = {id(node.value): placed}
        for name, value in ast.iter_fields(node):
            inside = blocks + ((id(node), name),) if isinstance(node, _BLOCKS) else blocks
            for child in value if isinstance(value, list) else [value]:
                if isinstance(child, ast.AST) and id(child) not in outer:
                    self._walk(child, scopes, inside, here.get(id(child), False), function)

    @staticmethod
    def _outer_parts(node: Any) -> list:
        """What Python reads outside of the scope that *node* opens."""
        if isinstance(node, _COMPREHENSIONS):
            return [node.generators[0].iter]  # type: ignore[attr-defined]
        given = getattr(node, "args", None)
        parts = [*given.defaults, *(one for one in given.kw_defaults if one is not None)] if given is not None else []
        return parts + [part for name in ("decorator_list", "bases", "keywords") for part in getattr(node, name, ())]

    def _walk_added(self, node: ast.AugAssign, scopes: tuple, blocks: tuple, function: Any) -> None:
        """nodes += [a, b] adds to a list as extend() does; of anything else it makes another value."""
        target: Any = node.target
        self._uses.append((target, scopes, blocks, "grows"))
        if isinstance(node.op, ast.Add) and isinstance(node.value, ast.List):
            self._added[id(target)] = [node.value]
            self._elements[id(target)] = node.value.elts
        else:
            self._bind(scopes[-1], target.id, None, blocks)
        self._walk(node.value, scopes, blocks, isinstance(node.value, ast.List), function)

    def _result(self, node: Any, function: Any) -> dict:
        """The children of a return statement (or a yield), as in _walk()."""
        value = node.value if isinstance(node, ast.Return) else node
        self.exits[id(function)] = self.exits.get(id(function), 0) + 1
        # Launch gets one description of a file, so its nodes meet unless another exit gives some of them.
        idle = getattr(function, "name", "") in _ENTRY_NAMES and self._gives_none(value)
        self._giving[id(function)] = self._giving.get(id(function), 0) + (not idle)
        if value is not None:
            self.returned.setdefault(id(function), []).append(value)
        if not isinstance(node, ast.Return):
            return {}
        if getattr(function, "name", "") == "generate_test_description" and isinstance(value, ast.Tuple):
            # `return description, {'talker': talker}`: the dict names nodes for the tests.
            self._results.update(id(part) for part in value.elts[:1])
            return {id(value): "test"}
        self._results.add(id(value))
        return {id(value): True}

    def _gives_none(self, value: Any) -> bool:
        """It is written out, and no node is in it."""
        if isinstance(value, (ast.List, ast.Tuple)):
            return all(self._gives_none(one) for one in value.elts)
        if self.is_description(value):
            return all(self._gives_none(one) for one in [*value.args, *(kw.value for kw in value.keywords)])
        if isinstance(value, ast.Call):
            return (_dotted(value.func) or [""])[-1] in _NO_NODES and self._names.known(value)
        return value is None or isinstance(value, ast.Constant)

    def _part(self, node: Any, starts: bool) -> dict:
        """The children of an attribute or an item, as in _walk(); notes what the file changes in place."""
        if isinstance(node, ast.Attribute) and not isinstance(node.ctx, ast.Load):
            (self._attributes if starts and node.attr not in self._attributes else self._changed).add(node.attr)
        elif isinstance(node, ast.Subscript) and not isinstance(node.ctx, ast.Load) or (
                getattr(node, "attr", "") in _CHANGES):
            changed = node.value
            while isinstance(changed, ast.Subscript):  # config['front']['ns'] = 'x' changes config
                changed = changed.value
            self._changed.add((_dotted(changed) or [""])[-1])
        method = getattr(node, "attr", "")
        return {id(node.value): "grows" if method in _ADDS else "read"} if method in _ADDS + ("items",) else {}

    def _arguments(self, call: ast.Call, placed: bool) -> dict:
        """id(argument) -> True where launch takes actions from it, None where it only compares it."""
        role = self.role(call)
        given = {kw.arg or "": kw for kw in call.keywords}
        if len(given) + len(call.args) > 1 and (_dotted(call.func) or [""])[-1] == "LaunchConfiguration":
            name = call.args[0] if call.args else getattr(given.get("variable_name"), "value", None)
            self.defaults.add(_literal(name))
        if role == "matches_action":
            return {id(argument): None for argument in [*call.args, *call.keywords]}
        handler = role.startswith("On")
        found: dict = {id(kw): None for name, kw in given.items() if handler and name.startswith("target")}
        if placed and handler:
            found.update((id(kw), True) for name, kw in given.items() if name.startswith("on_"))
        elif placed and (role or getattr(call.func, "attr", "") in _ADDS):
            found.update((id(argument), True) for argument in call.args[:1])
            found.update((id(given[name]), True) for name in ("actions", "initial_entities", "event_handler", "action")
                         if name in given)
        self.taken[id(call)] = [getattr(argument, "value", argument) if isinstance(argument, ast.keyword) else argument
                                for argument in [*call.args, *call.keywords] if found.get(id(argument))]
        return found


@dataclass
class _Placed:
    """One named node as _PlaceVisitor finds it.

    A place is (frame, head, tail). The frame says what the namespace is
    relative to: None for the launch itself. The tail is the part that is
    written out, the head what stands before it and is not, () for nothing.
    """

    index: int
    name: str
    line: int
    written: Optional[str]      # its namespace where the call is written, None when dynamic
    written_conds: tuple
    conds: tuple
    held: Any = None            # the variable that holds it, or that moves it by a push; None when written in place
    shown: bool = False         # the file shows where it is placed
    place: Any = (None, (), "")
    humble: Any = (None, (), "")  # differs for the actions of a timer
    timer: bool = False
    late: bool = False          # an event handler starts it
    top: bool = False           # nothing but the pushes in *place* stands between it and the function around it
    loop: bool = False
    owner: str = ""             # the function around it, and the outermost group in that
    group: Any = None
    once: bool = False          # the code around it runs once in a launch
    branches: tuple = ()        # those of its conditions of which one run of that code takes one side
    under: Any = (0, 0)         # id of the last push above it that is not a text, for place and humble
    sure: tuple = (False, False)  # place, and humble, is known below that push
    certain: bool = False       # ... and it is started there, when its conditions hold
    dead: bool = False          # nothing takes the variable that holds it, or what takes the node is not read
    ends: tuple = ((False, ""), (False, ""))  # of place and humble: (this is all of it, what it ends with)
    inner: tuple = ((False, ""), (False, ""))  # ... when the lists around its outermost group are taken apart
    noted: bool = False         # check_duplicates() reports it beside some earlier node


def _keep(node: _Placed, kept: dict, key: Any) -> None:
    nodes = kept.setdefault(key, [])
    if len(nodes) < 2 and node.held not in [other.held for other in nodes]:
        nodes.append(node)


class _Ends:
    """Nodes of one name by what their namespaces end with, to find those that may share one with a node."""

    def __init__(self) -> None:
        self._at: dict = {}      # end -> {what decides: nodes}
        self._longer: dict = {}  # end -> the longer ones that end with it

    def add(self, node: _Placed) -> None:
        for text in dict.fromkeys(text[-_LONGEST:] for _, text in node.ends):
            if text not in self._at:
                self._at[text] = {}
                for start in range(1, len(text) + 1):
                    self._longer.setdefault(text[start:], []).append(text)
            _keep(node, self._at[text],
                  (node.conds, node.written_conds, node.written, node.sure, node.under, node.ends))

    def near(self, node: _Placed, every: bool) -> Iterator[_Placed]:
        if every:
            yield from (other for kept in self._at.values() for nodes in kept.values() for other in nodes)
        for text in dict.fromkeys(text[-_LONGEST:] for _, text in node.ends):
            for end in [*(text[start:] for start in range(len(text) + 1)), *self._longer.get(text, ())]:
                for nodes in self._at.get(end, {}).values():
                    yield from nodes


class _PlaceVisitor(LaunchFileVisitor):
    """Second reading of a launch file: where the nodes in variables are placed.

    A node held by a variable is written outside of the group it runs in, so
    the namespace around the call is not its own. This reading finds the
    value of a variable (see _Variables) at its use. Two nodes that no
    variable moves apart keep the verdict of check_duplicates(). For the
    others that verdict is the start, and both ways to leave it need a proof:
    - what it reports is dropped only when the node is apart from every other
      one of its name: their namespaces end differently, whatever is pushed
      around them; or both stand in code that runs once in a launch (see
      _run_once()) below the same pushes; or their conditions exclude each
      other there. Without a proof it is a warning;
    - what it does not report is added only when both nodes are certain to
      start in one place under the same conditions.
    Whatever the check does not know counts as something that may push, may
    run again or may change. Two things are taken for granted: an included
    file, and a call into another module, leave the launch configurations of
    this file alone, and an included file ends the namespaces it pushes.
    """

    def __init__(self, first: LaunchFileVisitor, tree: ast.AST):
        super().__init__(first.filepath, first.source, first.names, first._reach)
        self._first = {id(call): (index, namespace, conds)
                       for index, (_, call, namespace, conds) in enumerate(first.written)}
        self._variables = _Variables(tree, first.names)
        self._functions: list = []       # names of the enclosing defs
        self._frame: Any = None          # see _Placed; "each": the nodes here may be placed one by one
        self._held: Any = None           # id(value) of the variable around, or id(element) of a push in one
        self._timer: Any = None          # (id, namespaces pushed around it) of the innermost TimerAction
        self._late = False
        self._loop = False
        self._group: Any = None
        self._base: Any = None           # how many namespaces are pushed around the outermost group of _group
        self._idle = False               # launch takes no action from here
        self._dead = False               # nothing takes the variable that is read
        self._scoped = False             # in the list of a group that ends what is pushed in it
        self._callees: set = set()       # id(name) of a function of which the result is placed
        self._opaque_names: set = set()  # and its name
        self._opaque: set = set()        # id(name) of the function of an OpaqueFunction: its result stays together
        self._reads: set = set()         # id(launch_configurations) where it is only read
        self._names_used: dict = {}      # name -> [(function around the use, how its result is placed, in a loop,
        #                                  under no condition)]
        self._loose = False              # something changes a namespace in a way that is not read
        self._root_push = bool(self._variables.leaking)  # a push that no group ends, or what may be one
        self._added: dict = {}           # description -> what add_action() has pushed to it
        self._crooked = False            # add_action() in a branch, a loop or another function
        self._writes: set = set()        # launch configurations that the file sets, None for any
        self._declared: set = set()
        self._declared_in: list = []     # (function, launch configuration) of each DeclareLaunchArgument
        self._again = False              # the file includes itself
        self._pushed: dict = {}          # id(call) -> what it pushes
        self._written: dict = {}         # id(expression) -> see _written_end()
        self._pushing: dict = {}         # id(expression) -> it may push a namespace for what follows
        self.nodes: list = []
        self.visit(tree)
        self._loose |= self._crooked and any(self._added.values())
        self._scan(tree)

    def _scan(self, tree: ast.AST) -> None:
        """Look through the whole file for what the reading above does not follow."""
        used: dict = {}
        hidden = False
        self._main: set = set()  # id(name) below `if __name__ == '__main__'`, which launch does not run
        self._loose |= not self.names.stars <= _LAUNCH_PACKAGES
        for node in ast.walk(tree):
            if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load):
                name = node.id if isinstance(node, ast.Name) else node.attr
                hidden |= name in _HIDDEN
                used.setdefault(name, []).append(node)
            elif isinstance(node, ast.alias):
                name = node.name.rpartition(".")[2]
                hidden |= name in _HIDDEN
                if node.asname not in (None, name) and name.endswith(("LaunchConfiguration", "LaunchConfigurations")):
                    self._writes.update({None} if name != "LaunchConfiguration" else ())
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                self._loose |= _HIDDEN_TEXT.fullmatch(node.value) is not None
                self._again |= node.value.rpartition("/")[2] == os.path.basename(self.filepath)
            elif isinstance(node, ast.If) and ast.dump(node.test) in _MAIN:
                self._main.update(id(one) for part in node.body for one in ast.walk(part))
        hidden |= self._context_leaks()
        self._loose |= hidden
        self._writes.update({None} if hidden else ())
        self._used = used

    def _context_leaks(self) -> bool:
        """An OpaqueFunction hands its context to code that is not read, which may push or set anything."""
        functions = [self._variables.only(name) for name in self._opaque_names]
        given = [(function, function.args.args[0].arg) for function in functions
                 if isinstance(function, ast.FunctionDef) and function.args.args]
        seen = set()
        while given:
            function, context = given.pop()
            seen.add((id(function), context))
            for call in ast.walk(function):
                if not isinstance(call, ast.Call):
                    continue
                for index, value in enumerate([*call.args, *(kw.value for kw in call.keywords)]):
                    if getattr(value, "id", "") != context:
                        continue
                    name = getattr(call.func, "attr", "") or getattr(call.func, "id", "")
                    called = self._variables.only(name) if isinstance(call.func, ast.Name) else None
                    if isinstance(called, ast.FunctionDef) and index < min(len(call.args), len(called.args.args)):
                        if (id(called), called.args.args[index].arg) not in seen:
                            given.append((called, called.args.args[index].arg))
                    elif not name.startswith(("perform", "evaluate")) and not self.names.known(call):
                        return True
        return False

    def _add(self, node: ast.AST, severity: str, message: str) -> None:
        """The first reading reports."""

    def _inside(self, visit: Any, node: ast.AST, **state: Any) -> None:
        """Call *visit* for *node* with some of the state replaced."""
        before = {name: getattr(self, name) for name in state}
        vars(self).update(state)
        visit(node)
        vars(self).update(before)

    # ------------------------------------------------------ variables and functions

    def _visit_function(self, node: Any) -> None:
        self._functions.append(node.name)
        self._inside(super()._visit_function, node, _group=None, _base=None, _loop=False, _scoped=False)
        self._functions.pop()

    def visit_Return(self, node: ast.Return) -> None:
        function = self._variables.functions.get(self._owner(), [None])[-1]
        if self._variables.exits.get(id(function)) == 1:
            self.generic_visit(node)  # the only one: what the function builds, it returns here
        else:
            super().visit_Return(node)

    def visit_Assign(self, node: Any) -> None:
        value = node.value
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            if not isinstance(target, ast.Name):
                self.visit(target)
        if value is None or id(value) in self._variables.moved:
            return
        name = isinstance(targets[0], ast.Name)
        if name and self._push(value) is not None:
            return  # read where the name is used
        if id(value) in self._variables.top:
            self.visit(value)
            return
        # Where these are placed is not read. The actions of one group, or of one list, stay together.
        together = name and isinstance(value, ast.Call) and self._variables.role(value) in _GROUPS
        frame = id(value) if together else self._variables.lists.get(id(value), "each")
        frame = ("class",) if id(value) in self._variables.in_class else frame
        self._inside(lambda one: self._inside_value(one, frame), value,
                     _idle=self._idle or id(value) in self._variables.idle,
                     _dead=self._dead or id(value) in self._variables.unused)

    visit_AnnAssign = visit_Assign

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        self.visit(node.target)
        if id(node.target) in self._variables.joined:
            return
        if id(node.target) in self._variables.lists and isinstance(node.value, ast.List):
            self._fill(node, node.target, [element for element, _ in self._items(node.value, None)])
        else:
            self._inside_value(node.value, "each")

    def _inside_value(self, value: ast.AST, frame: Any) -> None:
        self._inside(self.visit, value, _frame=frame, _held=id(value))

    def _value(self, node: Any) -> Any:
        for _ in range(4):
            node = self._variables.values.get(id(node), node)
        return node

    def visit_Name(self, node: ast.Name) -> None:
        self._note_name(node, node.id)
        value = self._variables.values.get(id(node))
        if value is not None and self._push(value) is not None:
            self._loose = True
        elif id(node) in self._variables.followed:
            self._inside_value(value, self._frame)  # type: ignore[arg-type]

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self._note_name(node, node.attr)
        if node.attr == "get":
            self._reads.add(id(node.value))
        elif node.attr == "launch_configurations" and id(node) not in self._reads:
            self._writes.add(None)
            self._loose = True
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        if isinstance(node.ctx, ast.Load):
            self._reads.add(id(node.value))
        self.generic_visit(node)

    def _note_name(self, node: ast.AST, name: str) -> None:
        if id(node) in self._callees and self._frame is None and not self._group_namespace_stack:
            placed = "top" if self._timer is None else "timed"
        elif id(node) in self._opaque or id(node) in self._callees and self._frame != "each":
            placed = "below"
        else:
            placed = "apart"  # what it returns may be placed one by one
        free = not any(kind != "reach" for kind, _ in self._condition_stack)
        self._names_used.setdefault(name, []).append((self._owner(), placed, self._loop, free))
        if name in _WRITERS and id(node) not in self._reads:
            self._writes.add(None)

    def _visit_loop(self, node: ast.AST) -> None:
        self._inside(self.generic_visit, node, _loop=True)

    visit_For = visit_AsyncFor = visit_While = _visit_loop
    visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = visit_Lambda = _visit_loop

    def _may_suppress(self, manager: ast.AST) -> bool:
        """It may end an error: suppress(), or what this file writes so."""
        manager = self._value(manager)
        maker = getattr(manager, "func", manager)
        return (_names_suppress(manager) or any("suppress" in path for _, path in self.names.outcomes(maker))
                or any(self._ends_errors(one) for one in self._made_by(maker)))

    def _made_by(self, maker: ast.AST) -> list:
        """The classes and functions of this file that a call of *maker* may run."""
        return self._variables.functions.get((_dotted(maker) or [""])[-1], [])

    def _ends_errors(self, written: ast.AST) -> bool:
        if isinstance(written, ast.ClassDef):
            leave = [one for one in written.body if getattr(one, "name", "") in ("__exit__", "__aexit__")]
            return any(isinstance(one, ast.Return) and getattr(one.value, "value", one.value)
                       for method in leave for one in ast.walk(method)) or not leave and bool(written.bases)
        return _names_suppress(written) or any(
            isinstance(one, ast.ExceptHandler) and not isinstance(one.body[-1], ast.Raise)
            or isinstance(one, ast.Call) and any(isinstance(found, ast.ClassDef) and self._ends_errors(found)
                                                 for found in self._made_by(one.func))
            for one in ast.walk(written))

    def visit_With(self, node: Any) -> None:
        if any(self._may_suppress(item.context_expr) for item in node.items):  # what follows may lack it
            for item in node.items:
                self.visit(item)
            self._visit_flow(("flow", f"with@{node.lineno}:{node.col_offset}"), node.body)
        else:
            self.generic_visit(node)

    visit_AsyncWith = visit_With

    def _visit_parts(self, node: Any) -> None:
        """match and try: what stands in two parts of one is not shown to run together."""
        where = f"{node.lineno}:{node.col_offset}"
        for name, value in ast.iter_fields(node):
            if isinstance(value, ast.AST):
                self.visit(value)
            elif name == "cases":  # one of them runs, as for `if`
                for index, case in enumerate(value):
                    self._visit_flow(("flow", f"if-case{index}@{where}"), [case])
            elif name == "handlers":
                for index, handler in enumerate(value):
                    self._visit_flow(("flow", f"except{index}@{where}"), [handler])
            else:
                self._visit_flow(("flow", f"{name}@{where}"), value)

    visit_Match = visit_Try = visit_TryStar = _visit_parts

    def _owner(self) -> str:
        return self._functions[-1] if self._functions else ""

    def _with_callees(self, names: Any) -> set:
        """*names* and all that the functions of these names use."""
        used: dict = {}
        for name, places in self._names_used.items():
            for owner, *_ in places:
                used.setdefault(owner, []).append(name)
        found: set = set()
        names = list(names)
        while names:
            name = names.pop()
            if name not in found:
                found.add(name)
                names.extend(used.get(name, ()))
        return found - set(_ENTRY_NAMES)

    # ------------------------------------------------------ namespaces

    def _push(self, node: Any) -> Any:
        """The namespace that *node* pushes, a str or a meaning(); None when it is not a push."""
        if not isinstance(node, ast.Call):
            return None
        if id(node) not in self._pushed:
            self._pushed[id(node)] = self._read_push(node)
        return self._pushed[id(node)]

    def _read_push(self, node: ast.Call) -> Any:
        if self._kind(node) != "push_ros_namespace":
            foreign = self._get_call_name(node) in ("PushRosNamespace", "PushROSNamespace")
            return self._variables.unlike(node) if foreign else None
        given = node.args + [kw.value for kw in node.keywords if kw.arg == "namespace"]
        if len(given) != 1 or len(node.args) + len(node.keywords) != 1:
            return self._variables.unlike(node)  # none, `**kwargs`, or a condition
        text = self._get_string_value(self._value(given[0]))
        return text if text is not None else self._variables.meaning(given[0])

    def _element(self, node: ast.AST) -> Any:
        """The namespace for what follows *node* in its list: a str, or a meaning() and id(node); None when it stays."""
        value = self._value(node)
        pushed = self._push(value)
        if pushed is None and self._may_push(value):
            return ("after", id(node)), frozenset(), False, id(node), ""
        if pushed is None or isinstance(pushed, str):
            return pushed
        given = value.args + [kw.value for kw in value.keywords]
        known = len(given) == 1 and self._kind(value) == "push_ros_namespace"
        text, _ = self._written_end(given[0]) if known else ("", False)
        return (*pushed, id(node), "" if "//" in text or text.endswith("/") else text)

    def _written_end(self, node: Any) -> tuple:
        """(the text that the value of *node* ends with, it is all of it)."""
        if id(node) not in self._written:
            self._written[id(node)] = "", False  # for a variable that is its own value
            self._written[id(node)] = self._find_end(node)
        return self._written[id(node)]

    def _find_end(self, node: Any) -> tuple:
        value = self._variables.values.get(id(node))
        if isinstance(node, ast.Constant):
            return (node.value, True) if isinstance(node.value, str) else ("", False)
        if isinstance(node, ast.Call) and self._get_call_name(node) == "TextSubstitution" and not node.args:
            return self._written_end(node.keywords[0].value) if len(node.keywords) == 1 else ("", False)
        if value is not None and self._variables.meaning(node)[2]:
            return self._written_end(value)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            parts = [node.left, node.right]
        elif isinstance(node, (ast.List, ast.Tuple, ast.JoinedStr)):
            parts = node.values if isinstance(node, ast.JoinedStr) else node.elts
        else:
            return "", False
        end = ""
        for part in reversed(parts):
            text, whole = self._written_end(part)
            end = text + end
            if not whole or len(end) > _LONGEST:
                return end[-_LONGEST:], False
        return end, True

    def _may_push(self, value: ast.AST) -> bool:
        """It may push a namespace for what follows it: all but an action that is known not to."""
        if id(value) not in self._pushing:
            self._pushing[id(value)] = True  # for a function that calls itself
            self._pushing[id(value)] = self._find_push(value)
        return self._pushing[id(value)]

    def _find_push(self, value: ast.AST) -> bool:
        if id(value) in self._variables.whole and isinstance(value, ast.List):
            return self._list_pushes(value)
        if isinstance(value, ast.Lambda):  # of an event handler
            return self._list_pushes(value.body)
        if not isinstance(value, ast.Call):
            return not isinstance(value, ast.Constant)
        role = self._variables.role(value)
        if id(value) in self._variables.leaking:
            return True
        given = value.args + [kw.value for kw in value.keywords if kw.arg != "condition"]
        if role == "LaunchDescription":
            return any(self._list_pushes(one) for one in [*given, *self._variables.additions.get(id(value), ())])
        if role == "GroupAction":
            scoped = [kw.value for kw in value.keywords if kw.arg in ("scoped", None)]
            return (any(getattr(one, "value", None) is not True for one in scoped)
                    and any(self._list_pushes(one) for one in given))
        opaque = self._kind(value) == "opaque_function"
        if not opaque and self.names.known(value):
            return False
        function = self._get_keyword_value(value, "function") if opaque else value.func
        name = (_dotted(function) if function is not None else None) or [""]
        function = self._variables.only(name[-1]) if name[:-1] in ([], ["self"]) else None
        if function is None or isinstance(function, ast.ClassDef) or function.decorator_list:
            return True
        return any(self._list_pushes(one) for one in self._variables.returned.get(id(function), ()))

    def _list_pushes(self, node: ast.AST) -> bool:
        return any(self._element(element) is not None for element, _ in self._items(node, None))

    def _items(self, node: Any, held: Any) -> Iterator[tuple]:
        """(element, the variable that holds it) of a list, in order; a list that is not read is one element."""
        if isinstance(node, (ast.List, ast.Tuple)):
            for element in node.elts:
                if isinstance(element, ast.Starred):
                    yield from self._items(element.value, held)
                else:
                    yield element, held
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            yield from self._items(node.left, held)
            yield from self._items(node.right, held)
        elif id(node) in self._variables.followed and isinstance(
                self._variables.values[id(node)], (ast.List, ast.Tuple, ast.BinOp)):
            yield from self._items(self._variables.values[id(node)], id(self._variables.values[id(node)]))
        else:
            yield node, held

    def _visit_items(self, node: ast.AST) -> None:
        around, pushes = self._group_namespace_stack, []  # type: list, list
        before, self._idle = self._idle, self._idle or id(node) not in self._variables.shown
        for element, held in self._items(node, self._held):
            self._visit_item(element, held, around, pushes)
        self._idle = before

    visit_List = visit_Tuple = _visit_items  # type: ignore[assignment]

    def visit_BinOp(self, node: ast.BinOp) -> None:
        (self._visit_items if isinstance(node.op, ast.Add) else self.generic_visit)(node)

    def _visit_item(self, element: ast.AST, held: Any, around: list, pushes: list) -> None:
        """*pushes*: what the earlier items push, see _pushed_by(); adds what this one does."""
        value = self._value(element)
        if self._push(value) is None:
            # A push in a variable, or before one, moves what follows it.
            moved = next((place for _, place in reversed(pushes) if place != held), held)
            self._inside(self.visit, element, _held=held if moved == held else (moved, held),
                         _group_namespace_stack=around + [namespace for namespace, _ in pushes])
        found = self._pushed_by(element, held)
        self._root_push |= bool(found) and not self._scoped and not self._idle
        pushes.extend(found)

    def _pushed_by(self, element: ast.AST, held: Any) -> list:
        """[(namespace, the variable that holds the push)], [] for an element that pushes nothing."""
        pushed = self._element(element)
        # In a list that is filled line by line the first reading does not see that a push moves what follows it.
        seen = isinstance(element, ast.Call) and held not in self._variables.built
        return [] if pushed is None else [(pushed, held if seen else id(element))]

    # ------------------------------------------------------ calls

    def visit_Call(self, node: ast.Call) -> None:
        role = self._variables.role(node)
        plain = role == "GroupAction" and all(
            kw.arg in ("actions", "condition") or kw.arg in ("scoped", "forwarding") and _is_true(kw.value)
            for kw in node.keywords)
        cond = self._get_keyword_value(node, "condition")
        if cond is None or role == "GroupAction" or self._kind(node) in _NODE_KINDS or not self.names.known(node):
            around = self._condition_stack  # where the base class adds the condition
        else:
            around = [*self._condition_stack, self._condition_fingerprint(cond)]
        self._inside(lambda call: self._visit_call(call, role), node, _scoped=plain, _condition_stack=around)

    def _visit_call(self, node: ast.Call, role: str) -> None:
        self._note_writes(node)
        function = self._get_keyword_value(node, "function") if self._kind(node) == "opaque_function" else node.func
        if id(node) in self._variables.shown:
            self._callees.add(id(function))
        if function is not node.func:
            self._opaque.add(id(function))
            self._opaque_names.add(getattr(function, "id", ""))
        receiver, method = getattr(node.func, "value", None), getattr(node.func, "attr", "")
        if id(receiver) in self._variables.joined:
            self.visit(node.func)
        elif self._push(node) is not None:
            self._loose = True
        elif role == "LaunchDescription":
            self._note_root(node)
            self.generic_visit(node)
        elif role == "TimerAction":
            self._note_root(node)
            self._inside(self.generic_visit, node, _timer=(id(node), len(self._group_namespace_stack)))
        elif method == "add_action" and id(receiver) in self._variables.roots:
            self._add_to(node, *self._variables.roots[id(receiver)])
        elif method == "add_action" or method in _ADDS and id(receiver) in self._variables.lists:
            self.visit(node.func)
            given = [*node.args, *(kw.value for kw in node.keywords)]
            if method == "extend":
                given = [element for one in given for element, _ in self._items(one, None)]
            self._fill(node, receiver, given)
        elif method in _FILLS or method and id(receiver) in self._variables.lists:
            self._inside(self.generic_visit, node, _held=id(node),
                         _frame=self._variables.lists.get(id(receiver), "each"))
        elif role.startswith("On"):  # its actions start later, outside of the groups around it
            self._note_root(node)
            self._inside(self.generic_visit, node, _frame=("event", id(node)), _group_namespace_stack=[],
                         _base=None, _timer=None, _late=True)
        elif role == "GroupAction":
            self._loose |= self._may_push(node)
            state: dict = {"_group": self._group or id(node)}
            if any(kw.arg not in ("actions", "condition", "scoped")
                   and not (kw.arg == "forwarding" and _is_true(kw.value)) for kw in node.keywords):
                # forwarding=False, launch_configurations=...: it may drop or set a namespace.
                state.update(_frame=id(node), _group_namespace_stack=[], _timer=None, _base=0)
            elif self._base is None:
                state.update(_base=len(self._group_namespace_stack))
            self._inside(self._visit_group_scope, node, **state)
        else:
            super().visit_Call(node)

    def _note_root(self, node: ast.Call) -> None:
        """What a description, a timer or an event handler starts, and is not a list that is read, may push."""
        given = [id(value) for value in self._variables.taken.get(id(node), ())]
        for value in [*node.args, *(kw.value for kw in node.keywords)]:
            if id(value) in given and not isinstance(self._value(value), (ast.List, ast.Tuple)):
                self._root_push |= self._list_pushes(value) and not self._idle

    def _fill(self, node: ast.AST, receiver: Any, given: list) -> None:
        """Actions added to a list, a parameter, self.ld ...: one frame for each of them."""
        key = self._variables.meaning(receiver)[0]
        frame = self._variables.lists.get(id(receiver), ("into", key if key[0] != "one" else ast.dump(receiver)))
        if frame not in self._added:
            value = self._variables.values.get(id(receiver)) if id(receiver) in self._variables.lists else None
            first = [*value.args, *(kw.value for kw in value.keywords)] if isinstance(value, ast.Call) else [value]
            self._added[frame] = [push for one in first if one is not None for element, held in self._items(one, None)
                                  for push in self._pushed_by(element, held)]
        pushes = self._added[frame]
        held = self._held if id(receiver) not in self._variables.lists else id(node)
        for one in given:
            count = len(pushes)
            self._inside(lambda item: self._visit_item(item, held, [], pushes), one, _frame=frame)
            # The code around may run at another time than it is written, so what this pushes is not said.
            pushes[count:] = [((("after", id(one)), frozenset(), False, id(one), ""), place)
                              for _, place in pushes[count:]]

    def _add_to(self, node: ast.Call, variable: int, value: ast.Call, straight: bool) -> None:
        """ld.add_action(action): what an earlier action pushed stays for the ones after it."""
        if variable not in self._added:
            self._added[variable] = [push for given in [*value.args, *(kw.value for kw in value.keywords)]
                                     for element, held in self._items(given, None)
                                     for push in self._pushed_by(element, held)]
        self._crooked |= not straight
        self.visit(node.func)
        for given in [*node.args, *(kw.value for kw in node.keywords)]:
            self._inside(lambda one: self._visit_item(one, self._held, [], self._added[variable]), given,
                         _dead=id(value) in self._variables.unused)

    def _note_writes(self, node: ast.Call) -> None:
        """Which launch configurations a call sets, so that one name may stand for two values."""
        spelling = self._get_call_name(node)
        if spelling in _WRITERS:
            self._reads.add(id(node.func))
            name = _literal(node.args[0] if node.args else self._get_keyword_value(node, "name"))
            self._writes.add(name)
            self._loose |= name is None
        elif self._kind(node) == "declare_launch_argument":
            name = _literal(node.args[0] if node.args else self._get_keyword_value(node, "name"))
            if name is None or name in self._declared or self._loop:
                self._writes.add(name)
            self._writes.add(f"{name}=")
            self._declared.add(name)
            self._declared_in.append((self._owner(), name))
        elif "Environment" in spelling and spelling != "EnvironmentVariable":
            self._writes.add(_ENVIRONMENT)
        for kw in node.keywords:
            if kw.arg in ("launch_arguments", "launch_configurations"):
                self._writes.update(self._set_by(kw.value))
            elif kw.arg is None and self._kind(node) in ("include", "group_action"):
                self._writes.add(None)
            elif kw.arg == "forwarding" and not _is_true(kw.value):  # a default is used in it
                self._writes.update(f"{name}=" for name in self._variables.defaults)

    def _set_by(self, node: ast.AST) -> set:
        """The names in {'name': value}.items(), but for {'name': LaunchConfiguration('name')}."""
        if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "items":
            node = node.func.value  # type: ignore[attr-defined]
        if self._variables.meaning(node)[0][0] == "one" or self._variables.shared(node):
            return {None}
        value = self._value(node)
        if isinstance(value, ast.Dict):
            pairs = list(zip(value.keys, value.values))
        elif isinstance(value, (ast.List, ast.Tuple)):
            pairs = [tuple(getattr(one, "elts", ())) if len(getattr(one, "elts", ())) == 2 else (None, one)
                     for one in value.elts]
        else:
            return {None}
        found = set()
        for key, given in pairs:
            name, given = _literal(key), self._value(given)
            same = (isinstance(given, ast.Call) and self._get_call_name(given) == "LaunchConfiguration"
                    and len(given.args) == 1 and not given.keywords and _literal(given.args[0]) == name)
            if name is None or not same:
                found.add(name)
        return found

    def _condition_fingerprint(self, cond: ast.AST) -> tuple:
        cond = self._value(cond)
        kind, _ = super()._condition_fingerprint(cond)
        if kind != "other" and isinstance(cond, ast.Call) and len(cond.args) + len(cond.keywords) == 1:
            return kind, self._variables.meaning(cond.args[0] if cond.args else cond.keywords[0].value)
        return "other", self._variables.meaning(cond)

    def _note_node(self, node: ast.Call, name: str, own: Optional[str], conds: tuple) -> None:
        index, written, written_conds = self._first[id(node)]
        if own is None:  # not compared, but nothing shows another node apart from it
            self.nodes.append(_Placed(index, name, node.lineno, None, written_conds, conds))
            return
        each = self._frame == "each"
        found = _Placed(index, name, node.lineno, written, written_conds, conds,
                        held=id(node) if each else self._held,
                        shown=own.startswith("/") or id(node) in self._variables.shown and not each,
                        timer=self._timer is not None, late=self._late, top=self._frame is None, loop=self._loop,
                        owner=self._owner(), group=self._group)
        stack = [*self._group_namespace_stack, own]
        base = len(stack) - 1 if self._base is None else self._base
        found.place = found.humble = self._place(self._frame, stack)
        found.dead = self._dead or id(node) not in self._variables.shown
        around = 0
        if self._timer is not None:  # Humble: with what is pushed when it fires
            timer, around = self._timer
            found.humble = self._place(("event", timer), stack[around:])
        found.ends = self._end(stack), self._end(stack[around:])
        found.inner = self._end(stack[base:]), self._end(stack[max(base, around):])
        if each:
            found.ends = found.inner
        if not own.startswith("/") and id(node) not in self._variables.shown:
            found.ends = found.inner = _Placed.ends  # in a call that is not read
        self.nodes.append(found)

    @staticmethod
    def _end(namespaces: list) -> tuple:
        """See _Placed.ends."""
        whole, text = False, ""
        for part in namespaces:
            if not isinstance(part, str):
                whole, text = False, part[4]
                continue
            if part.startswith("/"):
                whole, text = True, ""  # an absolute namespace replaces what is around it
            text += "".join("/" + one for one in part.split("/") if one)
        return whole, text

    @staticmethod
    def _place(frame: Any, namespaces: list) -> Any:
        parts: list = []
        head = 0
        for part in namespaces:
            if isinstance(part, str):
                if part.startswith("/"):
                    frame, parts, head = "/", [], 0  # an absolute namespace replaces what is around it
                parts.extend(filter(None, part.split("/")))
            else:
                parts.append(part)
                head = len(parts)
        before = tuple((part, frozenset(), True, 0, "") if isinstance(part, str) else part for part in parts[:head])
        return frame, before, "/".join(parts[head:])

    # ------------------------------------------------------ comparison

    def compare(self, first: LaunchFileVisitor) -> None:
        """Add to *first* the findings for the names of which a variable holds a node."""
        self._settle_functions()
        by_name: dict = {}
        read = {node.index for node in self.nodes}
        for index, (name, call, written, conds) in enumerate(first.written):
            if index not in read and written is not None:  # in a list that holds only itself
                by_name.setdefault(name, []).append(
                    _Placed(index, name, call.lineno, written, conds, _without_reach(conds), id(call)))
        for node in self.nodes:
            self._settle(node)
            by_name.setdefault(node.name, []).append(node)
        held = [name for name, nodes in by_name.items() if any(node.held is not None for node in nodes)]
        first.node_names = [entry for entry in first.node_names if entry[0] not in held]
        for name in held:
            nodes = sorted(by_name[name], key=lambda node: node.index)
            if first.pushes:
                self._compare(first, nodes)
            elif any(len(node.conds) != len(node.written_conds) for node in nodes):
                self._compare_conditions(first, nodes)
            else:
                first.node_names += [(name, node.written, node.line, node.written_conds)
                                     for node in nodes if node.written is not None]

    def _settle_functions(self) -> None:
        """_below: functions of which the nodes may get a namespace that is pushed around a call.
        _apart: those of which the actions may be placed one by one. _once: see _run_once()."""
        if self._root_push:  # on Humble, a timer that fires after it starts its actions below it
            self._names_used = {name: [(one, "below" if placed == "timed" else placed, *more)
                                       for one, placed, *more in used] for name, used in self._names_used.items()}
        uses = self._names_used
        self._apart = self._with_callees(name for name, used in uses.items() if any(u[1] == "apart" for u in used))
        self._below = self._with_callees(name for name, used in uses.items() if any(u[1] == "below" for u in used))
        self._once = self._run_once(False)
        self._always = self._run_once(True)
        # In a function that runs again, or in a group of its own, an argument gets its default again.
        self._writes.update(name for owner, name in self._declared_in if owner and owner not in self._once)

    def _is_plain(self, function: Any) -> bool:
        """No decorator may call it again or change what it returns."""
        return function.name in _ENTRY_NAMES and all(
            ".".join(_dotted(getattr(one, "func", one)) or [""]).startswith(_MARKERS)
            for one in function.decorator_list) or not function.decorator_list

    def _run_once(self, always: bool) -> set:
        """The functions that run once in a launch, with what they return at the top of it.

        These are the entry points and what they call in one place of the
        file, where launch takes an action from: no method, no decorated
        function, and none that the file names a second time.
        With *always*, only those that no condition may leave out.
        """
        plain = {name for name, found in self._variables.functions.items()
                 if self._variables.only(name) and isinstance(found[0], ast.FunctionDef) and self._is_plain(found[0])
                 and id(found[0]) not in self._variables.methods}
        uses = {name: [node for node in self._used.get(name, ()) if id(node) not in self._main] for name in plain}
        once = {name for name in plain.intersection(_ENTRY_NAMES) if not uses[name] and not self._again}
        if always and len(once) > 1:
            once = {_ENTRY_NAMES[0]}  # launch_test calls the other one
        for _ in plain:
            more = {name for name in plain - once if len(uses[name]) == 1 and any(
                owner in once and placed in ("top", "timed") and not loop and (free or not always)
                for owner, placed, loop, free in self._names_used.get(name, ()))}
            if not more:
                break
            once |= more
        return once

    def _settle(self, node: _Placed) -> None:
        """What is known only after the whole file is read: what the frames, the names and the conditions stand for."""
        node.once = node.owner in self._once and not node.loop
        node.under = tuple(place[1][-1][3] if place[1] else 0 for place in (node.place, node.humble))
        node.place, node.humble = self._settled(node, node.place), self._settled(node, node.humble)
        places = (node.place, node.humble)
        node.sure = tuple(node.shown and node.once and not self._loose and place[0] is None for place in places)
        node.certain = (all(node.sure) and node.owner in self._always and node.top
                        and all(part[2] for place in places for part in place[1]))
        node.ends = tuple((whole or sure and not place[1], text) for (whole, text), sure, place in zip(
            node.inner if node.owner in self._apart else node.ends, node.sure, places))
        conds = []
        for kind, value in node.conds:
            if kind not in _STRUCTURAL:
                key, reads, steady = value
                sure = node.once and steady and not self._written_to(reads)
                kind, value = kind if sure else kind + _MAY_CHANGE, key
            conds.append((kind, value))
        node.conds = tuple(conds)
        # A return ends the loop around it, but each turn of a loop may take another branch of an `if`.
        node.branches = tuple(one for one in conds if one[0] == "flow" and node.owner in self._once
                              and (node.once or one[1].startswith("return@")))

    def _settled(self, node: _Placed, place: tuple) -> Any:
        frame, head, tail = place
        if isinstance(frame, tuple) and frame[0] == "event":
            frame = frame if self._root_push else None
        elif frame == "/":
            frame = None
        elif node.owner in self._apart and not (isinstance(frame, tuple) and frame[0] == "into"):
            frame = (node.owner, frame, node.group or node.index)
        elif node.owner in self._apart | self._below:
            frame = (node.owner, frame)
        # Two pushes of one expression may differ when the file sets what that reads. One push is one value.
        return frame, tuple((("one", part[3]), part[1], False, *part[3:]) if self._written_to(part[1]) else part
                            for part in head), tail

    def _written_to(self, reads: Optional[frozenset]) -> bool:
        """The file sets one of these launch configurations."""
        if reads is None or None in self._writes:
            return reads != frozenset() and any(name is None or not name.endswith("=")
                                                or name[:-1] in self._variables.defaults for name in self._writes)
        return not self._writes.isdisjoint(reads)

    def _compare_conditions(self, first: LaunchFileVisitor, nodes: list) -> None:
        """For a file that pushes no namespace: the verdict of check_duplicates(), without the
        pairs of which the conditions around the variables exclude one."""
        seen: dict = {}  # namespace -> {(conditions as written, conditions, branches): line}
        for node in nodes:
            if node.written is None:
                continue
            earlier = seen.setdefault(node.written, {})
            together, apart = [], []  # apart: placed in two branches or returns
            for (written, conds, branches), line in earlier.items():
                if self._conditions_mutually_exclusive(written, node.written_conds):
                    continue
                if branches and node.branches and self._flows_mutually_exclusive(branches, node.branches):
                    apart.append((line, conds))
                elif not self._conditions_mutually_exclusive(conds, node.conds):
                    together.append((line, written))
            found = (self._decide(together, node.written_conds, node.written)
                     or self._decide(apart, node.conds, node.written))
            for severity, line, namespace, remark in found:
                first._add_duplicate(node.name, namespace, node.line, line, severity, remark)
            earlier.setdefault((node.written_conds, node.conds, node.branches), node.line)

    def _compare(self, first: LaunchFileVisitor, nodes: list) -> None:
        # Of nodes that decide the same way only the first of two variables are
        # kept, so a file with thousands of nodes of one name stays (nearly) linear.
        by_text: dict = {}   # (variable, namespace as written) -> {conditions as written: line}
        by_place: dict = {}  # place -> {what decides: nodes}
        by_humble: dict = {}
        written: dict = {}   # namespace as written -> {conditions as written: the first node}
        ends = _Ends()
        dropped: list = []   # (node, earlier node) of which the finding goes away
        lines: set = set()   # with a finding
        for node in nodes:
            found: list = []  # (severity, line of the earlier node, namespace, remark)
            text, beside = node.written, None
            if text is not None:
                before = written.setdefault(text, {})
                beside = next((other for conds, other in before.items()
                               if not self._conditions_mutually_exclusive(conds, node.written_conds)), None)
                node.noted = beside is not None
                before.setdefault(node.written_conds, node)
                earlier = by_text.setdefault((node.held, text), {})
                found += self._decide([(line, conds) for conds, line in earlier.items()], node.written_conds, text)
                earlier.setdefault(node.written_conds, node.line)
            if node.shown:
                own = (text, node.conds, node.written_conds, node.late, node.timer, node.certain, node.owner,
                       node.group, node.dead)
                kept = [table.setdefault(self._key(place), {})
                        for table, place in ((by_place, node.place), (by_humble, node.humble))]
                moved: dict = {True: [], False: []}  # as on Humble: the others
                for other in self._moved(node, kept[0]):
                    moved[node.noted or self._key(node.humble) == self._key(other.humble)].append(other)
                found += self._together(node, moved[True])
                found += [] if found else self._first_of(node, moved[False], _APART if self._root_push else _LATER)
                timers = [other for other in self._moved(node, kept[1]) if node.timer or other.timer]
                found += [] if found else self._first_of(node, timers, _TIMER)
                for there in kept:
                    _keep(node, there, own)
            if node.noted and not found:  # it stays, unless the node is apart from every other one
                found = [("warning", other.line, text or "", remark) for other, remark in self._unsure(node, ends)]
            if found:
                severity, line, namespace, remark = min(found, key=lambda one: one[0])
                first._add_duplicate(node.name, namespace, node.line, line, severity, remark)
                lines.add(node.line)
            elif node.noted:
                dropped.append((node, beside))
            ends.add(node)
        for pair in dropped:  # a later node, or one that check_duplicates() does not compare, may be the duplicate
            for one, (other, remark) in ((one, near) for one in pair for near in self._unsure(one, ends)):
                before, later = sorted((one, other), key=lambda node: node.index)
                if later.line not in lines:
                    first._add_duplicate(one.name, later.written or "", later.line, before.line, "warning", remark)
                    lines.add(later.line)
                break

    @staticmethod
    def _key(place: tuple) -> tuple:
        frame, head, tail = place
        return frame, tuple(part[0] for part in head), tail

    def _moved(self, node: _Placed, kept: dict) -> list:
        """The earlier nodes that a variable moves apart from *node* (for the others by_text decides)
        and that may be reported beside it: for a finding of check_duplicates(), or for sure."""
        return [other for nodes in kept.values() for other in nodes
                if (other.held != node.held or other.written != node.written)
                and (node.noted or self._proven(node, other))]

    def _proven(self, node: _Placed, other: _Placed) -> bool:
        """These two of one place start together: for sure, or whenever the group does that both are in."""
        in_one_group = node.group is not None and not node.late and not other.late and (
            node.group, node.under) == (other.group, other.under)
        return (node.conds == other.conds and not any(kind.endswith(_MAY_CHANGE) for kind, _ in node.conds)
                and not self._loose and not node.dead and not other.dead
                and (node.certain and other.certain or in_one_group))

    def _unsure(self, node: _Placed, ends: _Ends) -> list:
        """[(node, remark)] with the first one that the file does not prove to be apart from *node*, or []."""
        for other in ends.near(node, self._loose):
            if (other is node or other.held == node.held and other.written == node.written
                    or self._conditions_mutually_exclusive(other.conds, node.conds)
                    or self._conditions_mutually_exclusive(other.written_conds, node.written_conds)):
                continue
            if self._loose or not self._differ(node, other, 0):
                return [(other, _APART)]
            if not self._differ(node, other, 1):
                return [(other, _TIMER)]
        return []

    @staticmethod
    def _differ(node: _Placed, other: _Placed, reading: int) -> bool:
        """Their namespaces are shown to differ. *reading*: 0 for place, 1 for humble."""
        if node.sure[reading] and other.sure[reading] and node.under[reading] == other.under[reading]:
            return (node.place, node.humble)[reading][2] != (other.place, other.humble)[reading][2]
        (whole, text), (short_whole, short) = sorted((node.ends[reading], other.ends[reading]),
                                                     key=lambda end: -len(end[1]))
        return not text.endswith(short) or text != short and short_whole

    def _decide(self, candidates: list, conds: tuple, namespace: Any) -> list:
        candidates = [(line, _as_written(earlier)) for line, earlier in candidates
                      if not self._conditions_mutually_exclusive(earlier, conds)]
        if not candidates:
            return []
        line, severity, remark = self._verdict(candidates, _as_written(conds))
        return [(severity, line, namespace, remark)]

    def _together(self, node: _Placed, others: list) -> list:
        """The verdict for the earlier nodes in the same place."""
        candidates = []
        for other in others if not self._loose else []:
            conds = other.conds
            if (node.written, node.written_conds) != (other.written, other.written_conds) and not self._proven(
                    node, other):
                conds += (("event", None),)  # check_duplicates() gives no error, so this is none either
            candidates.append((other.line, conds))
        _, head, tail = node.place
        head = "<set at launch>" if any(part[0][0] != "after" for part in head) else ""
        return self._decide(candidates, node.conds, "/".join(filter(None, (head, tail))))

    def _first_of(self, node: _Placed, others: list, remark: str) -> list:
        for other in others:
            if not self._conditions_mutually_exclusive(other.conds, node.conds):
                return [("warning", other.line, node.written or "", remark)]
        return []


def _as_written(conds: tuple) -> tuple:
    """The conditions without the mark on those that may change."""
    if not any(kind.endswith(_MAY_CHANGE) for kind, _ in conds):
        return conds
    return tuple((kind.replace(_MAY_CHANGE, ""), value) for kind, value in conds)


def _compare_by_place(visitor: LaunchFileVisitor, tree: ast.AST) -> None:
    """Decide the duplicates among nodes in variables; check_duplicates() decides the rest."""
    try:
        places = _PlaceVisitor(visitor, tree)
    except RecursionError:
        return  # every node keeps the place it is written in
    places.compare(visitor)


def _module_level_statements(body: list) -> list:
    """Statements that run in module scope: compound statement bodies, not defs or classes."""
    found, stack = [], list(reversed(body))
    while stack:
        statement = stack.pop()
        found.append(statement)
        if isinstance(statement, _SCOPES):
            continue
        nested: list = []
        for attribute in ("body", "orelse", "finalbody"):
            nested.extend(getattr(statement, attribute, None) or ())
        for handler in getattr(statement, "handlers", None) or ():
            nested.extend(handler.body)
        for case in getattr(statement, "cases", None) or ():
            nested.extend(case.body)
        stack.extend(reversed([n for n in nested if isinstance(n, ast.stmt)]))
    return found


def _call_edges(body: list, names: ImportNames) -> list:
    """(callee def, unconditional) for the calls a function body makes to defs of this file.

    An edge is a direct call of a name bound only to one def, or
    OpaqueFunction(function=<such a name>) (launch calls it once when the
    action runs; function is keyword-only). It is unconditional when it sits
    in a top-level statement of the body (`with` blocks count as top level),
    after no statement that may return or raise, with no branch, loop, try,
    match, comprehension, lambda, conditional expression, `and`/`or` or
    chained comparison around it; for OpaqueFunction, also with no condition=
    on it or on any call that encloses it.
    """
    units: list = []
    stack = list(reversed(body))
    while stack:
        statement = stack.pop()
        units.append(statement)
        if isinstance(statement, (ast.With, ast.AsyncWith)):
            units[-1] = ast.Tuple(elts=[item.context_expr for item in statement.items], ctx=ast.Load())
            stack.extend(reversed(statement.body))
    edges = []
    left = False  # an earlier statement may have returned or raised
    for unit in units:
        if isinstance(unit, _SCOPES):
            continue  # a def or class statement does not run the body it defines
        exits = False
        walk = [(unit, left, False)]
        while walk:
            node, conditional, guarded = walk.pop()
            if isinstance(node, (ast.Return, ast.Raise)):
                exits = True
            if isinstance(node, ast.Call):
                target = None
                if isinstance(node.func, ast.Name):
                    target = names.unique_def(node.func.id)
                    if target is not None:
                        edges.append((target, not conditional))
                if names.kind(node) == "opaque_function":
                    function = next((kw.value for kw in node.keywords if kw.arg == "function"), None)
                    if isinstance(function, ast.Name):
                        target = names.unique_def(function.id)
                        own = any(kw.arg in ("condition", None) for kw in node.keywords)
                        if target is not None:
                            edges.append((target, not (conditional or guarded or own)))
                guarded = guarded or any(kw.arg in ("condition", None) for kw in node.keywords)
            branching = isinstance(node, _BRANCHING) or (
                isinstance(node, ast.Compare) and len(node.ops) > 1)
            for child in ast.iter_child_nodes(node):
                if isinstance(child, _SCOPES):
                    continue
                walk.append((child, conditional or branching, guarded))
        left = left or exits
    return edges


def _reach_markers(tree: ast.Module, names: ImportNames) -> dict:
    """id(def) -> ('reach', key) for each def the entry point is not shown to run.

    The entry point is the module-level generate_launch_description or
    generate_test_description def (or a def such a name is assigned from),
    together with the module body. A def is run with it when an unconditional
    edge (see _call_edges) leads to it from there. Every other def gets the
    marker of the one root its unconditional callers all come from, or its
    own marker when they come from several roots or it has none, so nodes
    built by a helper and by the one function that always calls it compare
    as one function. A file that does not bind an entry point gets no
    markers, as before.
    """
    symbols = _module_symbols(tree.body)
    if all(symbols.get(name, _MISSING) == _MISSING for name in _ENTRY_NAMES):
        return {}
    module_statements = _module_level_statements(tree.body)
    entries: list = []
    for statement in module_statements:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)) and statement.name in _ENTRY_NAMES:
            entries.append(statement)
        elif (isinstance(statement, ast.Assign) and isinstance(statement.value, ast.Name)
              and any(isinstance(t, ast.Name) and t.id in _ENTRY_NAMES for t in statement.targets)):
            target = names.unique_def(statement.value.id)
            if target is not None:
                entries.append(target)
    functions = {id(node): node for node in ast.walk(tree)
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    # 0 stands for the module body, which runs whenever the file is loaded.
    callees: dict = {0: []}
    incoming: dict = {key: 0 for key in functions}
    for key, body in [(0, tree.body)] + [(key, fn.body) for key, fn in functions.items()]:
        targets = callees.setdefault(key, [])
        for target, unconditional in _call_edges(body, names):
            if unconditional and id(target) in functions:
                targets.append(id(target))
                incoming[id(target)] += 1
    reached: set = set()
    stack = [0] + [id(fn) for fn in entries]
    while stack:
        current = stack.pop()
        if current not in reached:
            reached.add(current)
            stack.extend(callees.get(current, ()))
    # Every unconditional caller of a def that is not reached is itself not
    # reached. Roots spread along those edges; two kept means "several", so
    # each def changes at most twice and the walk is linear.
    roots: dict = {}
    work = []
    for key in functions:
        if key not in reached and not incoming[key]:
            roots[key] = {key}
            work.append(key)
    while work:
        current = work.pop()
        for target in callees.get(current, ()):
            merged = roots.setdefault(target, set())
            before = len(merged)
            for root in roots[current]:
                if len(merged) < 2:
                    merged.add(root)
            if len(merged) != before:
                work.append(target)
    markers = {}
    for key, fn in functions.items():
        if key in reached:
            continue
        found = roots.get(key, ())
        root = functions[next(iter(found))] if len(found) == 1 else fn
        markers[key] = ("reach", f"{root.name}@{root.lineno}:{root.col_offset}")
    return markers


def check_raw_patterns(filepath: str, source: str) -> list[Issue]:
    """Check for patterns that are easier to find via regex than AST."""
    issues = []

    for i, line in enumerate(source.splitlines(), 1):
        # Check suppression for this line
        if "# noqa" in line or "# launch-validator: disable" in line:
            continue

        # Check for hardcoded file paths (config/urdf/xacro/rviz)
        if re.search(r'["\'][/~][\w/\-\.]+\.(yaml|urdf|xacro|rviz)', line):
            if "FindPackageShare" not in line and "PathJoinSubstitution" not in line:
                issues.append(Issue(
                    filepath, i, "warning",
                    "Hardcoded file path detected. Use FindPackageShare + "
                    "PathJoinSubstitution for portable paths."))

        # Check for hardcoded absolute executable/binary paths
        if re.search(r'executable\s*=\s*["\']\/[\w/\-\.]+["\']', line):
            issues.append(Issue(
                filepath, i, "warning",
                "Hardcoded absolute executable path detected. Give package= and the "
                "bare executable name so launch finds it under lib/<package>."))

        # Check for sleep/time.sleep in launch files
        if re.search(r'\btime\.sleep\b', line):
            issues.append(Issue(
                filepath, i, "warning",
                "time.sleep() in launch file. "
                "Use TimerAction for delayed starts."))

        # Check for os.system or subprocess calls
        if re.search(r'\bos\.system\b|\bsubprocess\.(call|run|Popen)\b', line):
            issues.append(Issue(
                filepath, i, "warning",
                "Shell command in launch file. "
                "Use ExecuteProcess action instead."))

    return issues


# What a module-scope name is bound to once the module has run. The launch
# loader imports the file and calls the attribute afterwards, so the final
# binding decides. These states and the rules below mirror
# skill_stop_hook._module_symbols; a test keeps the two verdicts identical.
_MISSING = "missing"
_SYNC = "sync"                  # callable and not a coroutine function
_ASYNC = "async"                # calling it returns a coroutine
_NON_CALLABLE = "non_callable"  # None, a literal, a container or a module
_UNKNOWN = "unknown"            # bound only on some execution paths


def _is_falsy_literal(test: ast.AST) -> bool:
    return isinstance(test, ast.Constant) and not test.value


def _is_truthy_literal(test: ast.AST) -> bool:
    return isinstance(test, ast.Constant) and bool(test.value)


def _loop_never_runs(node: ast.AST) -> bool:
    """`for _ in []:` / `while False:` — a body that provably cannot run."""
    if isinstance(node, ast.While):
        return _is_falsy_literal(node.test)
    assert isinstance(node, ast.For)
    it = node.iter
    if isinstance(it, (ast.List, ast.Tuple, ast.Set)):
        return not it.elts
    if isinstance(it, ast.Dict):
        return not it.keys
    return isinstance(it, ast.Constant) and it.value in ("", b"")


def _classify_value(value: ast.AST, symbols: dict) -> str:
    """State that assigning *value* leaves the target in."""
    if isinstance(value, ast.Lambda):
        return _SYNC
    if isinstance(value, (ast.Constant, ast.Dict, ast.List, ast.Tuple,
                          ast.Set, ast.JoinedStr)):
        return _NON_CALLABLE
    if isinstance(value, ast.Name):
        # An alias is only as good as its target; a name this module never
        # bound (a star-import) is assumed to be the callable it was meant to be.
        return symbols.get(value.id, _SYNC)
    if isinstance(value, (ast.Attribute, ast.Call, ast.Subscript)):
        return _SYNC  # cannot resolve statically; assume a callable
    return _UNKNOWN


def _merge_symbols(variants: list) -> dict:
    """Combine per-path symbol tables; disagreement means unknown."""
    merged: dict = {}
    for name in set().union(*(set(v) for v in variants)):
        states = {v.get(name, _MISSING) for v in variants}
        merged[name] = states.pop() if len(states) == 1 else _UNKNOWN
    return merged


def _module_symbols(body: list, symbols: Optional[dict] = None) -> dict:
    """Map every module-scope name to what it is bound to after *body*.

    Later bindings overwrite earlier ones, as the interpreter does. A def
    nested in a function or class binds nothing at module scope; a re-export
    (`from pkg.common import generate_launch_description`) or an alias does.
    `if`, `try` and loops bind only on some execution paths: a loop may run
    zero times and its `else` is skipped after `break`, while a loop over an
    empty literal provably never runs its body.
    """
    symbols = {} if symbols is None else symbols
    for node in body:
        if isinstance(node, ast.FunctionDef):
            symbols[node.name] = _SYNC
        elif isinstance(node, ast.AsyncFunctionDef):
            symbols[node.name] = _ASYNC
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                symbols[alias.asname or alias.name] = _SYNC
        elif isinstance(node, ast.Import):
            for alias in node.names:
                # `import pkg as name` binds a module, which is not callable.
                symbols[alias.asname or alias.name.split(".")[0]] = _NON_CALLABLE
        elif isinstance(node, ast.Assign):
            state = _classify_value(node.value, symbols)
            for target in node.targets:
                if isinstance(target, ast.Name):
                    symbols[target.id] = state
        elif isinstance(node, ast.AnnAssign):
            if node.value is not None and isinstance(node.target, ast.Name):
                symbols[node.target.id] = _classify_value(node.value, symbols)
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    symbols.pop(target.id, None)
        elif isinstance(node, ast.If):
            if _is_falsy_literal(node.test):
                _module_symbols(node.orelse, symbols)
            elif _is_truthy_literal(node.test):
                _module_symbols(node.body, symbols)
            else:
                variants = [_module_symbols(node.body, dict(symbols)),
                            _module_symbols(node.orelse, dict(symbols))]
                symbols.clear()
                symbols.update(_merge_symbols(variants))
        elif isinstance(node, ast.Try):
            variants = [_module_symbols(node.body + node.orelse, dict(symbols))]
            variants.extend(_module_symbols(handler.body, dict(symbols))
                            for handler in node.handlers)
            symbols.clear()
            symbols.update(_merge_symbols(variants))
            _module_symbols(node.finalbody, symbols)
        elif isinstance(node, ast.With):
            _module_symbols(node.body, symbols)
        elif isinstance(node, (ast.For, ast.While)):
            if _loop_never_runs(node):
                _module_symbols(node.orelse, symbols)
            else:
                variants = [_module_symbols(node.orelse, dict(symbols)),              # zero iterations
                            _module_symbols(node.body + node.orelse, dict(symbols)),  # ran, no break
                            _module_symbols(node.body, dict(symbols))]                # ran, break
                symbols.clear()
                symbols.update(_merge_symbols(variants))
    return symbols


def imports_launch(tree: ast.AST) -> bool:
    """True when the module imports a launch package anywhere, functions included."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name.split(".")[0] in _LAUNCH_PACKAGES for alias in node.names):
                return True
        elif (isinstance(node, ast.ImportFrom) and not node.level and node.module
              and node.module.split(".")[0] in _LAUNCH_PACKAGES):
            return True
    return False


def binds_entry_point(tree: ast.Module) -> bool:
    """The module binds generate_launch_description at module scope (on some path at least).

    What the launch loader looks up after it has run the module
    (python_launch_file_utilities.py, docs/sources.json): a def, an alias,
    a re-export or a conditional binding counts; a nested def, a method, or
    a mention in a comment, string or docstring does not.
    """
    return _module_symbols(tree.body).get("generate_launch_description", _MISSING) != _MISSING


def validate_file(filepath: str) -> list[Issue]:
    """Validate a single launch file."""
    issues = []

    try:
        # Decode as Python's import does (UTF-8 or a PEP 263 coding line),
        # not with the locale encoding: a cp949/cp1252 host misreads the
        # UTF-8 that every ROS 2 package ships.
        source = decode_source(Path(filepath).read_bytes())
    except (OSError, UnicodeError, LookupError) as e:
        return [Issue(filepath, 0, "error", f"Cannot read file: {e}")]
    except SyntaxError as e:
        return [Issue(filepath, e.lineno or 0, "error", f"Syntax error: {e.msg}")]

    # Parse AST
    try:
        tree = ast.parse(source, filename=filepath)
    except SyntaxError as e:
        return [Issue(filepath, e.lineno or 0, "error", f"Syntax error: {e.msg}")]
    except ValueError as e:  # a NUL byte, on Python before 3.12
        return [Issue(filepath, 0, "error", f"Syntax error: {e}")]
    except (RecursionError, MemoryError):
        return [Issue(filepath, 0, "error", "Syntax error: too deeply nested for Python to parse")]

    # AST-based checks
    try:
        names = import_names(tree)
        visitor = LaunchFileVisitor(filepath, source, names, _reach_markers(tree, names))
        visitor.visit(tree)
        if len({name for name, *_ in visitor.written}) < len(visitor.written):  # one of them occurs twice
            _compare_by_place(visitor, tree)
        visitor.check_duplicates()
    except RecursionError:
        # Python reads it; this check's walk of the tree is not that deep.
        return [Issue(filepath, 0, "info",
                      "Not checked: an expression is nested too deeply for this check")]

    symbols = _module_symbols(tree.body)
    entry = symbols.get("generate_launch_description", _MISSING)
    if entry == _MISSING:
        # launch_testing modules export generate_test_description instead.
        if symbols.get("generate_test_description", _MISSING) == _MISSING:
            issues.append(Issue(
                filepath, 0, "error",
                "Missing generate_launch_description() function. "
                "Every ROS 2 launch file must define this function."))
    elif entry == _ASYNC:
        issues.append(Issue(
            filepath, 0, "error",
            "generate_launch_description resolves to a coroutine function; the "
            "launch loader calls it directly and gets a coroutine, not a "
            "LaunchDescription."))
    elif entry == _NON_CALLABLE:
        issues.append(Issue(
            filepath, 0, "error",
            "generate_launch_description is bound to something that is not "
            "callable (None, a literal, a container or a module); the launch "
            "loader calls whatever the module exports under that name."))
    elif entry == _UNKNOWN:
        issues.append(Issue(
            filepath, 0, "warning",
            "generate_launch_description() is bound only on some execution "
            "paths; the launch loader fails on any path that leaves it unset."))

    issues.extend(visitor.issues)

    # Regex-based checks. The AST pass already reports hardcoded absolute
    # executables inside Node() calls; drop the regex duplicate for those
    # lines so a single defect is not counted twice.
    ast_hardcoded_lines = {i.line for i in visitor.issues
                           if "Hardcoded absolute path" in i.message}
    issues.extend(
        i for i in check_raw_patterns(filepath, source)
        if not ("Hardcoded absolute executable path" in i.message
                and i.line in ast_hardcoded_lines))

    return issues


# colcon output and tool caches hold copies of the sources (install/ share
# trees, build/ ament_python copies); scanning them repeats every finding.
_SKIP_DIRS = frozenset(("build", "install", "log", "__pycache__", "node_modules"))
# Raw-text fallback, only for files the parser rejects.
_LAUNCH_SOURCE_HINT = re.compile(
    r"^\s*(?:from|import)\s+launch(?:_ros|_testing|_xml|_yaml)?\b"
    r"|generate_launch_description", re.MULTILINE)


def _never_a_file(path: str) -> bool:
    """*path* holds a NUL ("launch\\0_base" as Windows would write it) or half a character."""
    try:
        return b"\0" in os.fsencode(path)
    except UnicodeEncodeError:
        return True


def _below_package(filepath: str) -> Path:
    """*filepath* as seen from the package it is in, or as given when it is in none.

    The package is the outermost directory with a package.xml: packages do not
    hold packages, and one further in is a fixture of its tests.
    """
    path = Path(os.path.abspath(filepath))
    for folder in reversed(path.parents):
        if os.path.isfile(folder / "package.xml"):
            return path.relative_to(folder)
    return Path(filepath)


def _is_test_module(filepath: str) -> bool:
    """pytest-style module: `test_*.py`, or anything under test/ or tests/ of its package."""
    path = _below_package(filepath)
    return path.name.startswith("test_") or any(
        part in ("test", "tests") for part in path.parts[:-1])


def _is_launch_candidate(filepath: str, name: str) -> bool:
    """`*.launch.py` always; `*_launch.py` only when it looks like launch code.

    The underscore suffix is also an ordinary module name ending (a pytest
    `test_http_launch.py`, a `fake_launch.py` process stub). Such a file
    counts only when its syntax tree binds the entry point at module scope,
    or imports a launch package outside a test module. A mention in a
    comment or docstring does neither. The raw text decides only when the
    file cannot be parsed, so a broken launch file is still reported. Same
    rule as the Stop hook's launch check.
    """
    if name.endswith(".launch.py"):
        return True
    if not name.endswith("_launch.py"):
        return False
    try:
        raw = Path(filepath).read_bytes()
    except OSError:
        return True  # let validate_file report the read error
    try:
        tree = ast.parse(decode_source(raw), filename=filepath)
    except (SyntaxError, UnicodeError, LookupError, ValueError, RecursionError, MemoryError):
        return bool(_LAUNCH_SOURCE_HINT.search(raw.decode("utf-8-sig", "replace")))
    if binds_entry_point(tree):
        return True
    return not _is_test_module(filepath) and imports_launch(tree)


def validate_directory(dirpath: str) -> ValidationResult:
    """Validate all launch files in a directory."""
    result = ValidationResult()

    for root, dirs, files in os.walk(dirpath):
        dirs[:] = sorted(d for d in dirs
                         if not d.startswith(".") and d not in _SKIP_DIRS)
        for f in sorted(files):
            filepath = os.path.join(root, f)
            if _is_launch_candidate(filepath, f):
                issues = validate_file(filepath)
                result.issues.extend(issues)
                result.files_checked += 1

    return result


def main():
    warnings.filterwarnings("ignore", category=SyntaxWarning)  # what Python says about the files under check
    parser = argparse.ArgumentParser(
        description="Static analysis for ROS 2 Python launch files "
                    "(*.launch.py and *_launch.py; XML/YAML launch files "
                    "are not supported)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
Examples:
  %(prog)s src/my_robot_bringup/launch/
  %(prog)s src/my_robot_bringup/launch/robot.launch.py
  %(prog)s .  # Check all *.launch.py / *_launch.py files recursively

Note: Only Python launch files (*.launch.py, *_launch.py) are validated.
      XML (.launch.xml) and YAML (.launch.yaml) files are not supported.
        """)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("path", help="Launch file or directory to validate")
    parser.add_argument("--severity", choices=["error", "warning", "info"],
                        default="info",
                        help="Minimum severity to report (default: info)")
    args = parser.parse_args()

    severity_order = {"error": 2, "warning": 1, "info": 0}
    min_severity = severity_order[args.severity]

    if hasattr(sys.stdout, "reconfigure"):  # a string of a launch file may hold what the terminal cannot show
        sys.stdout.reconfigure(errors="backslashreplace")

    path = Path(args.path)
    if not os.path.exists(path):  # Path.exists() raises up to Python 3.13 when it cannot be told
        print(f"Error: Path does not exist: {args.path}", file=sys.stderr)
        sys.exit(1)

    if path.is_file():
        issues = validate_file(str(path))
        result = ValidationResult(issues=issues, files_checked=1)
    else:
        result = validate_directory(str(path))

    # Filter by severity
    filtered = [i for i in result.issues
                if severity_order[i.severity] >= min_severity]

    # Print results
    if result.files_checked == 0:
        print("No *.launch.py or *_launch.py files found.")
        sys.exit(0)

    print(f"Checked {result.files_checked} launch file(s)")
    print()

    if filtered:
        for issue in filtered:
            print(issue)
        print()
        # Count what was displayed, not what the filter hid
        shown_errors = sum(1 for i in filtered if i.severity == "error")
        shown_warnings = sum(1 for i in filtered if i.severity == "warning")
        print(f"Found: {shown_errors} error(s), "
              f"{shown_warnings} warning(s), "
              f"{len(filtered) - shown_errors - shown_warnings} info(s)")
        hidden = len(result.issues) - len(filtered)
        if hidden:
            print(f"({hidden} lower-severity issue(s) hidden by "
                  f"--severity {args.severity})")
    elif result.issues:
        print(f"No issues at severity >= {args.severity} "
              f"({len(result.issues)} lower-severity issue(s) hidden).")
    else:
        print("No issues found.")

    sys.exit(1 if result.error_count > 0 else 0)


if __name__ == "__main__":
    main()
