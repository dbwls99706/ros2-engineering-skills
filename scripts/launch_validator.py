#!/usr/bin/env python3
"""Static analysis for ROS 2 Python launch files (*.launch.py, *_launch.py).

XML (.launch.xml) and YAML (.launch.yaml) launch files are not supported.
One that is given as the path is an error, those in a directory are left out.
Check XML markup with xmllint or ament_xmllint (well-formedness only), load
and parse any format with `ros2 launch <pkg> <file> --show-args` or
`--print` (structural only), and add this static validator for Python.

Usage:
    python launch_validator.py path/to/launch_dir/
    python launch_validator.py path/to/specific.launch.py

Checks performed:
- Syntax errors, also those that Python finds only when it compiles the file
- An entry point that the launch loader cannot call to get a LaunchDescription
- Missing package references (FindPackageShare with non-existent packages)
- Duplicate node names in the same namespace
- Common launch file anti-patterns
- Missing config/URDF file references
- Deprecated patterns
- ComposableNode / ComposableNodeContainer validation
- IncludeLaunchDescription file existence checking
- Suppression via a comment: # noqa (also with codes) or # launch-validator: disable
"""

import argparse
import ast
import bisect
import builtins
import errno
import functools
import itertools
import os
import re
import shlex
import stat
import sys
import warnings
from collections import ChainMap
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, MutableMapping, Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from source_encoding import comment_spans, compile_failure, decode_source
except ImportError:  # pragma: no cover - ships next to this file
    from importlib.util import decode_source  # type: ignore[assignment]

    def compile_failure(source, tree, filename):  # type: ignore[misc]
        return None

    def comment_spans(text):  # type: ignore[misc]
        return [(n, line.index("#"), len(line)) for n, line in enumerate(text.split("\n"), 1) if "#" in line]
finally:
    sys.path.pop(0)

__version__ = "0.3.0"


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


_DIRECTIVES = ("# noqa", "# launch-validator: disable")


@functools.lru_cache(maxsize=4)
def _source_lines(source: str) -> tuple:
    """The lines of *source*, split once however many lines are asked about.

    Split where Python counts a line: str.splitlines() also splits at a form
    feed or U+2028, and every line number below one would be wrong.
    """
    return tuple(re.split(r"\r\n|\r|\n", source))


@functools.lru_cache(maxsize=4)
def _comments(source: str) -> dict:
    """line -> the column where its comment starts."""
    return {line: start for line, start, _end in comment_spans("\n".join(_source_lines(source)))}


def _is_silenced(text: str) -> bool:
    return any(directive in text for directive in _DIRECTIVES)


def _line_has_suppression(source: str, lineno: int) -> bool:
    """Check if the comment of a source line is a suppression; the same words in a string are none."""
    lines = _source_lines(source)
    if lineno < 1 or lineno > len(lines) or not _is_silenced(lines[lineno - 1]):
        return False  # without the words, the file need not be read as tokens
    start = _comments(source).get(lineno)
    return start is not None and _is_silenced(lines[lineno - 1][start:])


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
        self._found: dict = {}  # dotted name -> its outcomes()
        self._kinds: dict = {}  # dotted name -> the kind() of a call of it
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
        if depth:
            return self._outcomes_of(parts, depth)
        spelling = ".".join(parts)
        if spelling not in self._found:
            self._found[spelling] = self._outcomes_of(parts, depth)
        return self._found[spelling]

    def _outcomes_of(self, parts: list, depth: int) -> set:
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
        spelling = tuple(_dotted(call.func) or ())
        if spelling not in self._kinds:
            self._kinds[spelling] = self._kind_of(call)
        return self._kinds[spelling]

    def _kind_of(self, call: ast.Call) -> Optional[str]:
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

    def role(self, call: ast.Call) -> str:
        """The launch name of a call that starts, or watches, actions it is given; '' for any other."""
        if self.kind(call) == "group_action":
            return "GroupAction"
        spelling = (_dotted(call.func) or [""])[-1]
        known = (spelling in ("LaunchDescription", "TimerAction", "RegisterEventHandler", "matches_action")
                 or re.fullmatch(r"On[A-Z]\w*", spelling))
        return spelling if known and not self.foreign(call) else ""

    def action(self, call: ast.Call) -> str:
        """The name that launch gives the class of *call*, whatever the file calls it; '' when it is not launch's."""
        exported = self.exported(call)
        name = exported[1] if exported else (_dotted(call.func) or [""])[-1]
        return name if self.of_launch(call) else ""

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

    def bound(self, name: str) -> int:
        """How often the file binds *name*, in any scope."""
        return len(self._bindings.get(name, ()))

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
    "include": (("launch_description_source",), ("launch_description_source",)),
    "push_ros_namespace": (("namespace",), ("namespace",)),
    "if_condition": (("predicate_expression",), ("predicate_expression",)),
    "unless_condition": (("predicate_expression",), ("predicate_expression",)),
    "opaque_function": ((), ("function",)),
}
# Keywords that a constructor passes to its base itself, beside its **kwargs.
_OWN_KEYWORDS = {
    "node": ("cmd", "process_description"),
    "lifecycle_node": ("cmd", "process_description"),
    "composable_node_container": ("cmd", "process_description"),
    "execute_process": ("process_description",),
}
# Wording kept from before the signatures were tabled; every other missing
# argument reads "<spelling>() missing required '<argument>' argument".
_MISSING_WORDING = {
    ("execute_process", "cmd"): "{0}() missing 'cmd' argument",
    ("composable_node", "plugin"): "{0}() missing required 'plugin' argument.",
    ("composable_node", "package"): "{0}() missing required 'package' argument.",
    ("group_action", "actions"): ("{0}() has no 'actions' argument; GroupAction requires it, "
                                  "so building the launch description raises TypeError."),
    ("push_ros_namespace", "namespace"): "{0}() called without a namespace argument.",
    ("if_condition", "predicate_expression"): "{0}() called without a condition argument.",
    ("unless_condition", "predicate_expression"): "{0}() called without a condition argument.",
}
# Classes of which launch_file_path is the first parameter; the base class
# LaunchDescriptionSource takes a description there. Any reads by the file name.
_PYTHON_SOURCES = frozenset(("AnyLaunchDescriptionSource", "PythonLaunchDescriptionSource"))
_FILE_SOURCES = _PYTHON_SOURCES | {f"{kind}LaunchDescriptionSource" for kind in ("Frontend", "XML", "YAML")}
_NODE_KINDS = ("node", "lifecycle_node", "composable_node_container")
_STRUCTURAL = ("flow", "reach")
_PUSHES = ("PushRosNamespace", "PushROSNamespace")
_NEVER = ("never", "")  # among the conditions of what launch does not start
_MOST_WAYS = 16         # namespaces that one node may get from pushes with conditions


def _opposite(condition: tuple) -> tuple:
    """The condition that holds when this one, of _condition_fingerprint() or _unsure_at(), does not."""
    kind, value = condition
    if kind in ("if", "unless"):
        return ("unless" if kind == "if" else "if"), value
    return value if kind == "not" else ("not", condition)


def _outcomes(guard: tuple) -> list:
    """[(all conditions of *guard* hold, what that takes for granted)] for each way in which they may come out."""
    if _NEVER in guard:
        return [(False, ())]
    return [(True, guard)] + [(False, (*guard[:index], _opposite(one))) for index, one in enumerate(guard)]


def _unknown_at(node: Any) -> str:
    """What stands for the namespace that *node* may set: two nodes behind it share it, whatever it is."""
    return f"/<set at {node.lineno}:{node.col_offset}>"


def _from_root(namespace: Optional[str]) -> Optional[str]:
    """The namespace that a value of the launch configuration ros_namespace gives."""
    return None if namespace is None else "/" + namespace.lstrip("/")


def _literal(node: Optional[ast.AST]) -> Optional[str]:
    """The text of a string literal, None for anything else."""
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _written_path(node: Optional[ast.AST]) -> Optional[str]:
    """The path that is written out: a text, or a list or tuple of texts, which launch joins."""
    if isinstance(node, (ast.List, ast.Tuple)):
        parts = [_literal(part) for part in node.elts]
        return None if None in parts else "".join(parts)  # type: ignore[arg-type]
    return _literal(node)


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
                 reach: Optional[dict] = None, tree: Optional[ast.Module] = None):
        self.filepath = filepath
        self.source = source
        self.names = names if names is not None else ImportNames()
        # id(def) -> ('reach', key) for functions that are not shown to run
        # together with the entry point (see _reach_markers).
        self._reach = reach or {}
        self._reach_stack: list = []
        self.tree = tree if tree is not None else ast.Module(body=[], type_ignores=[])
        self._built: Optional[dict] = None  # see _always_built(); most files need it not
        self.issues: list[Issue] = []
        # (name, namespace, place in *written*, condition fingerprints)
        self.node_names: list[tuple[str, str, int, tuple]] = []
        # (name, call, namespace or None when it is dynamic, conditions) of
        # every node whose name is read, as it is written; pushes is whether
        # the file pushes a namespace at all (see _PlaceVisitor).
        self.written: list[tuple[str, ast.Call, Optional[str], tuple]] = []
        self.pushes = "ros_namespace" in source
        self.paths: Any = None  # a _Meetings; without one, nodes under the same conditions are built together
        # place in *written* -> those of its name, namespace and conditions, by _Hands.of()
        self._alike: dict = {}
        # Enclosing function definitions, so `return` statements can be
        # attributed to the function they leave.
        self._function_stack: list[str] = []
        # What the launch configuration ros_namespace has gone through where the
        # visitor stands, as (conditions, namespace): it holds only when they
        # all do; the namespace is None when the file does not show it. See
        # visit_List() and _namespaces().
        self._group_namespace_stack: list[Any] = []
        self._leaves: dict = {}  # id(list or call) -> what it leaves there for the actions behind it
        self._pushing_functions: dict = {}  # id(function) -> [what in it may push], see _runs_a_push()
        self._starts = ""        # "event" or "timer": started later, by an event handler or a TimerAction
        self._started_at = 0     # ... in which the pushes begin here in the stack
        self._restarts: dict = {}  # place in *written* -> id(call) of the action after whose end it starts, or 0
        self._ended: Any = None  # that id for the event handler around
        self._open = 0           # lists, scoped groups and event handlers around
        self._waiting: list = []  # (place in *written*, namespace of the call, pushes before it): see _close()
        # place in *written* -> entries of node_names, for the nodes that a TimerAction starts on Humble
        self._on_humble: dict = {}
        self._variables: Any = None  # a _Variables, once a condition needs it
        self._settings: Any = None   # a _Settings, too, in a file that may set a launch configuration
        self._sets = _SETS.search(source) is not None
        # Fingerprints of condition= arguments on enclosing actions.
        self._condition_stack: list[tuple] = []
        self._composable_nodes: list[tuple[str, int]] = []  # (plugin, line)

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
        self.pushes |= kind == "push_ros_namespace" or spelling in _PUSHES

        if kind in ("node", "lifecycle_node"):
            self._check_node_call(node, spelling, kind)

        elif kind in ("execute_process", "opaque_function"):
            self._check_signature(node, kind, spelling)

        elif kind == "declare_launch_argument":
            self._check_declare_argument(node, spelling)

        elif kind == "composable_node_container":
            self._check_composable_node_container(node, spelling)

        elif kind == "composable_node":
            self._check_composable_node(node, spelling)

        elif kind == "include":
            if self._check_signature(node, kind, spelling):
                self._check_include_launch_description(node)

        elif kind == "group_action":
            self._check_group_action(node, spelling)
            self._visit_group_scope(node)
            return  # children already visited with scope applied

        elif kind in ("if_condition", "unless_condition"):
            self._check_condition(node, spelling, kind)

        elif kind == "push_ros_namespace":
            self._check_push_ros_namespace(node, spelling)

        self._visit_given(node, kind)

    def _visit_given(self, node: ast.Call, kind: Optional[str]) -> None:
        """Visit what is given to a call; an event handler or a timer starts its actions later."""
        role, guards, before = self.names.role(node), len(self._condition_stack), (self._starts, self._started_at)
        if not self._starts:
            self._started_at = len(self._group_namespace_stack)
        if kind not in _NODE_KINDS and self.names.known(node):
            self._condition_stack += self._guard(node)
        if role.startswith("On"):
            self._starts = "event"
            self._open += 1
            outer, self._ended = self._ended, self._ended_by(node, role)
            self.generic_visit(node)
            self._ended = outer
            self._close()
        else:
            self._starts = self._starts or ("timer" if role == "TimerAction" else "")
            self.generic_visit(node)
            if role == "LaunchDescription":
                given = node.args[0] if node.args else self._get_keyword_value(node, "initial_entities")
                self._leaves[id(node)] = self._leaves.get(id(given), [])
        self._starts, self._started_at = before
        del self._condition_stack[guards:]

    def _check_signature(self, node: ast.Call, kind: str, spelling: str) -> bool:
        """Report the arguments the constructor's signature makes a TypeError.

        A positional argument beyond what the signature takes positionally, or
        a parameter that gets two values, raises TypeError whatever `*args` and
        `**kwargs` hold: one error, and no finding about absent arguments for
        this call (False is returned). Not covered: a list written behind `*`,
        and a keyword that the constructor does not know.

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
        twice = self._given_twice(node, positional, kind)
        if twice is not None:
            reason = "the class sets it itself" if twice in _OWN_KEYWORDS.get(kind, ()) else "it is given twice"
            self._add(node, "error",
                      f"{spelling}() gets two values for '{twice}' ({reason}); this raises "
                      f"TypeError when the launch description is built.")
            return False
        for name in required:
            if _absent(node, name, positional):
                wording = _MISSING_WORDING.get((kind, name), "{0}() missing required '{1}' argument")
                self._add(node, "error", wording.format(spelling, name))
        return True

    def _keys(self, given: Optional[ast.AST]) -> set:
        """The keywords that `**given` certainly passes: those of a dict that is written in the call."""
        found: set = set()
        if isinstance(given, ast.Dict):
            for key, value in zip(given.keys, given.values):
                found |= self._keys(value) if key is None else {_literal(key)} - {None}
        elif isinstance(given, ast.Call) and _dotted(given.func) == ["dict"] and not self.names.bound("dict"):
            for kw in given.keywords:
                found |= self._keys(kw.value) if kw.arg is None else {kw.arg}
        return found

    def _given_twice(self, call: ast.Call, positional: tuple, kind: str) -> Optional[str]:
        """A parameter that certainly gets two values in *call*.

        The plain positional arguments fill at least the first parameters,
        whatever `*args` holds. Two written keywords of one name are left out:
        Python refuses such a file before anything runs.
        """
        filled = set(positional[:sum(not isinstance(arg, ast.Starred) for arg in call.args)])
        filled.update(_OWN_KEYWORDS.get(kind, ()))
        written = {kw.arg for kw in call.keywords if kw.arg is not None}
        for keys in [written] + [self._keys(kw.value) for kw in call.keywords if kw.arg is None]:
            if filled & keys:
                return min(filled & keys)
            filled |= keys
        return None

    def _ended_by(self, handler: ast.Call, role: str) -> Any:
        """For a handler that waits for an end: id() of the call that makes the action, 0 when that is not shown."""
        if role not in ("OnProcessExit", "OnShutdown"):
            return self._ended
        target = self._value(self._get_keyword_value(handler, "target_action"))
        return id(target) if isinstance(target, ast.Call) and self.names.role(target) != "matches_action" else 0

    def _visit_group_scope(self, node: ast.Call) -> None:
        """Visit a GroupAction, and note what it leaves for the actions behind it.

        A scoped group, the default, gives back the launch configurations that
        it found. With forwarding=False it starts without any of them. What an
        unscoped group sets or pushes stays.
        """
        stack = self._group_namespace_stack
        before = len(stack)
        scoped, forwarding, unsure = self._flag(node, "scoped"), self._flag(node, "forwarding"), self._unsure_at(node)
        given = self._given(node, "launch_configurations")
        sets = self._configured(given, unsure)
        if scoped is not False and forwarding is not True and not self._keeps_namespace(given):
            stack.append((() if scoped and forwarding is False else unsure, "/"))
        stack += sets
        self._open += 1
        guard = self._guard(node)
        self._condition_stack += guard
        self.generic_visit(node)
        del self._condition_stack[len(self._condition_stack) - len(guard):]
        del stack[before:]
        actions = node.args[0] if node.args else self._get_keyword_value(node, "actions")
        if scoped is not True:
            guard += () if scoped is False else unsure
            left = [*sets, *self._leaves.get(id(actions), [])]
            self._leaves[id(node)] = [(guard + conds, namespace) for conds, namespace in left]
        self._close()

    def _close(self) -> None:
        """A list, group or event handler ends. Behind the outermost one, place what is started later.

        Then the pushes of all the groups are gone, and those at the top of
        the launch description have been made. On Humble that is so for the
        actions of a timer, too; later distributions give them the namespace
        in which the timer stands.
        """
        self._open -= 1
        if not self._open:
            for index, own, inside, timer in self._waiting:
                self._record(index, own, self._group_namespace_stack + inside, timer)
            self._waiting = []

    def _guard(self, node: ast.Call) -> tuple:
        """The conditions of an action: () when it always runs, _NEVER in it when it never does."""
        cond = self._given(node, "condition")
        if cond is None:
            target = self._value(self._get_keyword_value(node, "target_action"))  # of an event handler
            return (_NEVER,) if isinstance(target, ast.Call) and _NEVER in self._guard(target) else ()
        test = self._value(cond)
        kind = self._kind(test) if isinstance(test, ast.Call) else None
        if isinstance(test, ast.Call) and kind in ("if_condition", "unless_condition"):
            given = [*test.args, *(kw.value for kw in test.keywords)]
            text = (_literal(self._value(given[0])) or "").strip().lower() if len(given) == 1 else ""
            if text in ("true", "1", "false", "0"):
                return () if (text in ("true", "1")) == (kind == "if_condition") else (_NEVER,)
        return (self._condition_fingerprint(cond),)

    def _flag(self, node: ast.Call, name: str) -> Optional[bool]:
        """A True or False argument that is True by default; None when the file does not show it."""
        value = self._get_keyword_value(node, name)
        if value is None:
            return True if _absent(node, name) else None
        value = self._value(value)
        return bool(value.value) if isinstance(value, ast.Constant) else None

    def _value(self, node: Any) -> Any:
        """The expression that *node* stands for; the first reading follows no variables."""
        return node

    def _condition_fingerprint(self, cond: ast.AST) -> tuple:
        """What two condition= expressions have in common when they have one value.

        IfCondition/UnlessCondition are distinguished by kind so that an
        If/Unless pair over the same expression can be proven mutually
        exclusive. ast.dump gives structural (not object) identity, which
        is what launch semantics need: two IfCondition(LaunchConfiguration
        ('x')) calls evaluate identically at runtime, unless something sets x
        between them. The names in the expression have to stand for one value.
        """
        kind, read = self._condition_parts(cond)
        if read is None:
            return kind, "<unknown>"
        text = ast.dump(read)
        names = [node for node in ast.walk(read) if isinstance(node, (ast.Name, ast.Attribute)) and any(
            origin != "launch" for origin, _ in self.names.outcomes(node))]
        if not names and not self._sets:
            return kind, text
        if self._variables is None:
            self._variables = _Variables(self.tree, self.names)
        if self._sets and self._settings is None:
            self._settings = _Settings(self, self._variables)
        return kind, (text, tuple(self._variables.identity(node) for node in names),
                      self._settings.at(cond, self._variables.meaning(read)[1]) if self._sets else ())

    def _condition_parts(self, cond: ast.AST) -> tuple:
        """("if", "unless" or "other", the expression that decides it)."""
        call_kind = self._kind(cond) if isinstance(cond, ast.Call) else None
        if not isinstance(cond, ast.Call) or call_kind not in ("if_condition", "unless_condition"):
            return "other", cond
        given = [*cond.args, *(kw.value for kw in cond.keywords)]
        return "if" if call_kind == "if_condition" else "unless", given[0] if given else None

    def visit_List(self, node: Any) -> None:
        """Visit actions in the order in which launch runs them.

        What one of them does to the namespace holds for those behind it in
        the list, and it is kept for a group or a description that gets the
        list. A list in a variable is read where it is written.
        """
        stack = self._group_namespace_stack
        before = len(stack)
        self._open += 1
        for element in node.elts:
            self.visit(element)
            stack += self._left_by(element)
        self._leaves[id(node)] = stack[before:]
        self._close()
        del stack[before:]

    visit_Tuple = visit_List

    def visit_BinOp(self, node: ast.BinOp) -> None:
        """`[...] + [...]` is one list of actions."""
        self.visit(node.left)
        left = self._left_by(node.left)
        self._group_namespace_stack += left
        self.visit(node.right)
        del self._group_namespace_stack[len(self._group_namespace_stack) - len(left):]
        self._leaves[id(node)] = [*left, *self._left_by(node.right)]

    def _left_by(self, item: ast.AST) -> list:
        """What an action that has been visited does to the namespace of those behind it (see __init__)."""
        if isinstance(item, ast.Starred):
            item = item.value
        if id(item) in self._leaves or not isinstance(item, ast.Call):
            return self._leaves.get(id(item), [])
        name, guard, unsure = self.names.action(item), self._guard(item), self._unsure_at(item)
        if self._get_call_name(item) in _PUSHES or name in _PUSHES:
            if name not in _PUSHES:
                return [((), None)]  # a wrapper from another module: what it pushes is unknown
            given = item.args[0] if item.args else self._get_keyword_value(item, "namespace")
            return [] if _absent(item, "namespace", ("namespace",)) else [
                (guard, _unknown_at(item) if _literal(given) is None else _literal(given))]
        if name in _WRITERS:
            key = _literal(item.args[0] if item.args else self._get_keyword_value(item, "name"))
            value = item.args[1] if len(item.args) > 1 else self._get_keyword_value(item, "value")
            if key != "ros_namespace":
                return [] if key is not None else [(guard + unsure, _unknown_at(item))]
            return [(guard, "/" if name != "SetLaunchConfiguration"
                     else _unknown_at(item) if _literal(value) is None else _from_root(_literal(value)))]
        given = item.args[0] if item.args else self._get_keyword_value(item, "launch_configurations")
        if name == "ResetLaunchConfigurations":
            sets = [((), "/"), *self._configured(given, unsure)]
            return [] if self._keeps_namespace(given) else [(guard + conds, one) for conds, one in sets]
        if name == "IncludeLaunchDescription":
            sets = self._configured(self._get_keyword_value(item, "launch_arguments"), None)
            return [(guard + conds, one) for conds, one in sets]
        if name == "PopLaunchConfigurations" or self._runs_a_push(item):
            return [(guard + unsure, _unknown_at(item))]
        return []

    @staticmethod
    def _unsure_at(node: Any) -> tuple:
        """A condition that no other place of the file has: whether *node* changes the namespace."""
        return (("may", f"{node.lineno}:{node.col_offset}"),)

    def _runs_a_push(self, call: ast.Call) -> bool:
        """A function of this file, called here or by an OpaqueFunction, may push or set a namespace."""
        function: Any = call.func
        if self._kind(call) == "opaque_function":
            function = self._get_keyword_value(call, "function")
        if isinstance(function, ast.Name):
            function = self.names.unique_def(function.id)
        if not isinstance(function, _SCOPES):
            return False
        if id(function) not in self._pushing_functions:
            self._pushing_functions[id(function)] = []  # for a function that calls itself
            waiting: list = [function]
            while waiting and not self._pushing_functions[id(function)]:
                node = waiting.pop()
                if isinstance(node, ast.Call):
                    if self._kind(node) == "group_action" and self._flag(node, "scoped"):
                        continue  # it takes back what is pushed in it
                    if self._get_call_name(node) in _PUSHES or self._runs_a_push(node):
                        self._pushing_functions[id(function)] = [node]
                elif _literal(node) == "ros_namespace":
                    self._pushing_functions[id(function)] = [node]
                waiting.extend(ast.iter_child_nodes(node))
        return bool(self._pushing_functions[id(function)])

    def _pairs(self, node: Any) -> Optional[list]:
        """[(name, value)] of {'name': value}, its items() or a list of pairs; None when it is not written out."""
        if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "items":
            node = node.func.value  # type: ignore[attr-defined]
        node = self._value(node)
        if isinstance(node, ast.Dict):
            return list(zip(node.keys, node.values))
        if isinstance(node, (ast.List, ast.Tuple)):
            return [tuple(one.elts) if isinstance(one, (ast.List, ast.Tuple)) and len(one.elts) == 2 else (None, one)
                    for one in node.elts]
        return None

    def _configured(self, given: Optional[ast.AST], unsure: Optional[tuple]) -> list:
        """What launch configurations that are given to an action do to the namespace.

        *unsure*: the condition for those that are not written out, None to
        take for granted that the namespace is not among them.
        """
        if given is None:
            return []
        pairs = self._pairs(given)
        found: list = [] if pairs is not None or unsure is None else [(unsure, _unknown_at(given))]
        for name, value in pairs or ():
            if _literal(name) == "ros_namespace":
                found.append(((), _unknown_at(value) if _literal(value) is None else _from_root(_literal(value))))
            elif _literal(name) is None and unsure is not None:
                found.append((unsure, _unknown_at(given)))
        return [] if self._keeps_namespace(given) else found

    def _keeps_namespace(self, given: Optional[ast.AST]) -> bool:
        """{'ros_namespace': LaunchConfiguration('ros_namespace')} is among the launch *given* configurations."""
        return any(_literal(name) == "ros_namespace" and self._is_configuration(value, "ros_namespace")
                   for name, value in (self._pairs(given) if given is not None else None) or ())

    def _is_configuration(self, node: Any, name: str) -> bool:
        """LaunchConfiguration('name'), without a default."""
        node = self._value(node)
        return (isinstance(node, ast.Call) and self._get_call_name(node) == "LaunchConfiguration"
                and len(node.args) == 1 and not node.keywords and _literal(node.args[0]) == name)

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

    def _given(self, node: ast.Call, keyword: str) -> Optional[ast.AST]:
        """An argument for which None is the default: None when it is missing or a written None."""
        value = self._get_keyword_value(node, keyword)
        return None if isinstance(value, ast.Constant) and value.value is None else value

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
        if exec_node is None or not _absent(node, "package") and not (
                self._get_keyword_value(node, "package") is not None and self._given(node, "package") is None):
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

        self._track_name(node)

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

    def _track_name(self, node: ast.Call) -> None:
        """Keep a named Node, or a subclass of it such as a component container, for check_duplicates().

        A node with a dynamic namespace= is not compared. The names of the
        components in a container are not kept.
        """
        # Resolve both legacy aliases together when reviewing a migration.
        # Treating node_name as a name but dropping node_namespace invents
        # root-namespace collisions. _check_node_call() reports both.
        name = _literal(self._get_keyword_value(node, "name") or self._get_keyword_value(node, "node_name"))
        given = self._given(node, "namespace") or self._given(node, "node_namespace")
        namespace = "" if given is None else _literal(given)
        # **kwargs can pass namespace= or condition=, both keyword-only: such a
        # node is compared only when the call names both itself, or when the
        # dict is written in the file without them.
        named = {kw.arg for kw in node.keywords}
        if not {"namespace", "condition"} <= named and not all(
                self.names.options(kw.value).isdisjoint(_PLACING) for kw in node.keywords if kw.arg is None):
            namespace = None
        if name:
            self._note_node(node, name, namespace, self._conditions() + self._guard(node))

    def _note_node(self, node: ast.Call, name: str, own: Optional[str], conds: tuple) -> None:
        """Keep a named node for check_duplicates(); *own* is None for a dynamic namespace= argument."""
        index = len(self.written)
        self.written.append((name, node, None, conds))
        if self._ended is not None:
            self._restarts[index] = self._ended
        if own is None or _NEVER in conds:
            return
        if self._starts:
            inside = self._group_namespace_stack[self._started_at:]
            self._waiting.append((index, own, inside, self._starts == "timer"))
        if self._starts != "event":
            self._record(index, own, self._group_namespace_stack)

    def _record(self, index: int, own: str, pushes: list, timer: bool = False) -> None:
        """Note the namespaces that a node of *written* gets behind these *pushes*."""
        name, node, _, conds = self.written[index]
        found = self._namespaces(pushes, own, conds)
        entries = [(name, namespace, index, taken) for namespace, taken in found if namespace is not None]
        if timer:
            self._on_humble[index] = entries
            return
        self.node_names += entries
        if len(found) == 1:
            self.written[index] = (name, node, found[0][0], conds)

    def _check_declare_argument(self, node: ast.Call, spelling: str) -> None:
        if not self._check_signature(node, "declare_launch_argument", spelling):
            return
        self._check_choices(node, spelling)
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

    def _check_choices(self, node: ast.Call, spelling: str) -> None:
        """Report a default_value or choices= that the constructor refuses.

        Only what the call writes out is judged. The constructor compares a
        text with the choices, and leaves a list or a substitution alone.
        """
        default = self._get_keyword_value(node, "default_value")
        if default is not None and _literal(default) is None and self._is_no_text(default) and not (
                isinstance(default, ast.Constant) and default.value is None):
            self._add(node, "error",
                      f"{spelling}() takes a text or a substitution as 'default_value', and this value is neither. "
                      f"This raises TypeError when the launch description is built. Use a text such as 'true' or '1'.")
            return
        given = self._get_keyword_value(node, "choices")
        text = _literal(default)
        try:
            choices = ast.literal_eval(given) if given is not None else None
            if choices is None or not hasattr(choices, "__len__"):
                return
            missing = text is not None and text not in choices
        except (ValueError, TypeError, RecursionError, MemoryError):  # computed, or no value that Python builds
            return
        if not len(choices):
            self._add(node, "error",
                      f"{spelling}() has an empty 'choices'; this raises RuntimeError when the launch "
                      f"description is built. Leave 'choices' out to allow any value.")
        elif missing:
            self._add(node, "error",
                      f"{spelling}() has the default_value {text!r}, which is not one of its 'choices'; "
                      f"this raises RuntimeError when the launch description is built.")

    def _check_composable_node_container(self, node: ast.Call, spelling: str) -> None:
        """Check ComposableNodeContainer for required arguments; launch_ros makes it a Node."""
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

        self._track_name(node)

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
        """Check the path that IncludeLaunchDescription is given, when it is written out."""
        if node.args:
            first_arg: Optional[ast.AST] = node.args[0]
        else:
            first_arg = self._get_keyword_value(
                node, "launch_description_source")
        if first_arg is None:
            return

        sources = self._file_sources(first_arg)
        if sources and isinstance(first_arg, ast.Call):
            first_arg = first_arg.args[0] if first_arg.args else self._get_keyword_value(first_arg, "launch_file_path")
        launch_path = _written_path(first_arg)
        if launch_path is None:
            return
        shown = f"IncludeLaunchDescription references '{launch_path}'"
        if not launch_path:
            self._add(node, "warning", "IncludeLaunchDescription references an empty path; the include fails.")
        elif _never_a_file(launch_path):
            self._add(node, "warning",
                      f"IncludeLaunchDescription references {ascii(launch_path)}, which holds a "
                      f"character no file name can have; the include fails.")
        elif not os.path.isabs(launch_path):
            # The working directory of this check says nothing about that of the launch.
            beside = os.path.normpath(os.path.join(os.path.dirname(self.filepath), launch_path))
            missing = "" if os.path.exists(beside) else f" It was not found next to this file ('{beside}')."
            self._add(node, "warning",
                      f"{shown}, a relative path: launch opens it from its current working directory, normally "
                      f"the one ros2 launch is started in.{missing} Use a package share path "
                      f"(get_package_share_directory) or ThisLaunchFileDir().")
        else:
            self._check_included_file(node, launch_path, shown, sources)

    def _check_included_file(self, node: ast.Call, path: str, shown: str, sources: set) -> None:
        """Look at the file that an absolute *path* names, following links; it is not opened."""
        try:
            found = os.stat(path)
            is_this = os.path.samestat(found, os.stat(self.filepath))
        except (FileNotFoundError, NotADirectoryError):
            self._add(node, "warning", f"{shown} but the file was not found.")
            return
        except OSError as e:
            self._add(node, "warning", f"{shown}, which cannot be read here: {e.strerror}.")
            return
        if not stat.S_ISREG(found.st_mode):
            kind = "a directory" if stat.S_ISDIR(found.st_mode) else "not a regular file"
            self._add(node, "warning", f"{shown}, which is {kind}; the include fails.")
        elif is_this and not sources <= _PYTHON_SOURCES:
            self._add(node, "warning",
                      f"{shown}, which is this Python launch file. {' or '.join(sorted(sources))} "
                      f"reads another format; the include fails.")
        elif is_this:
            if self._built is None:
                self._built = _always_built(self.tree, self.names, self._reach)
            if id(node) in self._built:
                guarded = " The condition= does not stop that." if self._built[id(node)] else ""
                self._add(node, "error",
                          f"Circular include detected: '{path}' is this file, so it includes itself each "
                          f"time it is loaded.{guarded}")
            else:
                self._add(node, "warning",
                          f"Circular include: '{path}' is this file, so it includes itself. The launch "
                          f"ends only if this code stops building the include at some point.")

    def _file_sources(self, source: ast.AST) -> set:
        """The launch classes that *source* may make, when each takes a path first; a bare path is read by Any."""
        if not isinstance(source, ast.Call):
            return {"AnyLaunchDescriptionSource"}
        found = set()
        for origin, path in self.names.outcomes(source.func):
            package, name = path.partition(".")[0], path.rpartition(".")[2]
            if name not in _FILE_SOURCES or origin != "unbound" and package not in _LAUNCH_PACKAGES:
                return set()
            found.add(name)
        return found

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

    def _check_condition(self, node: ast.Call, func_name: str, kind: str) -> None:
        """Check IfCondition/UnlessCondition (as the file spells them) for proper usage."""
        if any("predicate" in ((kw.arg,) if kw.arg else self._keys(kw.value)) for kw in node.keywords):
            self._add(node, "error",
                      f"{func_name}() has no parameter 'predicate', so this raises TypeError when the "
                      f"launch description is built. The name is 'predicate_expression'.")
            return
        if not self._check_signature(node, kind, func_name):
            return

        cond = node.args[0] if node.args else self._get_keyword_value(node, "predicate_expression")
        if cond is None:
            return
        if self._is_no_text(cond):
            self._add(node, "error",
                      f"{func_name}() takes a text or a substitution, and this value is neither. It raises "
                      f"TypeError when the condition is built. Use 'true' or 'false', LaunchConfiguration('arg_name'), "
                      f"or PythonExpression([...]) for a comparison.")
            return

        # Check if condition is a raw string literal instead of LaunchConfiguration
        given = self._get_string_value(cond)
        if given is None:
            return
        text = given.strip()  # as launch reads it, before it compares the lower-case text
        if text.lower() in ("true", "false", "1", "0"):
            met = (text.lower() in ("true", "1")) == (kind == "if_condition")
            self._add(node, "warning",
                      f"{func_name}({given!r}): using a hardcoded string makes this condition always "
                      f"{'true, so the action always runs' if met else 'false, so the action never runs'}. "
                      f"Use LaunchConfiguration('arg_name') for dynamic conditions.")
        elif re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", text):
            # A bare word is passed as it stands. It is not the value of
            # the launch argument with that name, and it is not a boolean.
            self._add(node, "error",
                      f"{func_name}({given!r}) is given the text '{text}' "
                      f"itself, not the value of a launch argument. It is not 'true' or "
                      f"'false', so launch fails when the condition is evaluated. "
                      f"Use {func_name}(LaunchConfiguration('{text}')).")

    def _is_no_text(self, value: ast.AST) -> bool:
        """*value* is a number, a bool or None, which launch refuses where it takes a text or substitutions.

        `not x` is a bool whatever x is. A comparison is one when a substitution
        of launch stands on one side; other objects may define their own `==`.
        """
        if isinstance(value, ast.Constant):
            return value.value is None or isinstance(value.value, (bool, int, float))
        if isinstance(value, ast.Compare) and len(value.ops) == 1:
            return any(isinstance(side, ast.Call) and all(
                origin == "launch" and ".substitutions." in path for origin, path in self.names.outcomes(side.func))
                for side in (value.left, value.comparators[0]))
        return isinstance(value, ast.UnaryOp) and isinstance(value.op, ast.Not)

    def _check_push_ros_namespace(self, node: ast.Call, spelling: str) -> None:
        """Check PushRosNamespace (either spelling) for common issues."""
        if not self._check_signature(node, "push_ros_namespace", spelling):
            return
        ns_arg = node.args[0] if node.args else self._get_keyword_value(
            node, "namespace")
        if ns_arg is not None:
            ns_str = self._get_string_value(ns_arg)
            if ns_str is not None and ns_str == "":
                self._add(node, "warning",
                          f"{spelling}(''): empty namespace has no effect.")

    def _namespaces(self, pushes: list, own: str, conds: tuple) -> list:
        """[(namespace or None, conditions)]: what a node under *conds* with the namespace *own* may get.

        As in launch_ros, an absolute namespace replaces what stands before
        it, and a relative one is added to that. A push that depends on a
        condition gives one namespace for each outcome; those outcomes are
        added to the conditions of the node.
        """
        ways: dict = {((), ()): None}  # (outcomes, parts of the namespace) as an ordered set
        for guard, pushed in [*pushes, ((), own)]:
            found: dict = {}
            for (taken, parts), (holds, outcome) in itertools.product(ways, _outcomes(guard)):
                taken += tuple(one for one in outcome if one not in taken)
                if outcome and self._conditions_mutually_exclusive(taken, taken + conds):
                    continue
                if holds and pushed is None:
                    parts = (None,)
                elif holds and pushed is not None:
                    parts = (() if pushed.startswith("/") else parts) + tuple(filter(None, pushed.split("/")))
                # Behind an absolute namespace it no longer matters what the pushes before it did.
                absolute = holds and pushed is not None and pushed.startswith("/")
                found[tuple(outcome) if absolute else taken, parts] = None
            ways = found if len(found) <= _MOST_WAYS else {((), (None,)): None}
        names = [(None if None in parts else "/".join(parts), taken) for taken, parts in ways]
        if len({name for name, _ in names}) < 2:
            return [(name, conds) for name, _ in names[:1]]
        return [(name, conds + tuple(one for one in taken if one not in conds)) for name, taken in names]

    @staticmethod
    def _conditions_mutually_exclusive(a: tuple, b: tuple) -> bool:
        """Provably exclusive: an IfCondition(X) on one side paired with an
        UnlessCondition(X) over a structurally identical X on the other."""
        return any(_opposite(one) in b for one in a if one[0] not in _STRUCTURAL)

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
        - both unconditional, or both guarded by conditions written alike
          and the same control flow, in one function or in functions the
          entry point runs together -> error (they always coexist when
          launched)
        - If/Unless pair over the same expression -> provably exclusive,
          no issue
        - for both of these, the names in the expression stand for one value
          (see _Variables.identity()), and no action sets a launch
          configuration that it reads between the nodes (see _Settings)
        - a call site or the body of a loop counts once
        - in functions the file does not show running in one launch (helpers
          called under a condition, through a table or a method) -> warning
        - in different branches of one `if` or in different `return`
          statements of one function -> warning: only one side is built
          per evaluation, but the file does not prove which
        - otherwise (differing or unknown conditions) -> warning: they
          collide only if the conditions are true simultaneously
        A node behind a push with a condition has a namespace for each
        outcome (see _namespaces()): error when it collides in all of them,
        warning when in some. So has a node that a TimerAction starts, which
        gets another namespace on Humble than on later distributions.

        Every earlier definition is compared, not only the first: a pair
        inside one return list collides even when an earlier definition
        sits in another branch.
        """
        found = self._duplicates(self.node_names)
        if self._on_humble:
            others = [entry for entry in self.node_names if entry[2] not in self._on_humble]
            found = self._agree(found, self._duplicates(others + list(itertools.chain(*self._on_humble.values()))))
        for node, (name, ns, *verdict) in sorted(found.items()):
            if verdict[1] == "error" or "<set at" not in ns:  # only a certain one where launch sets the namespace
                self._add_duplicate(name, ns, node, *verdict)

    def _duplicates(self, entries: list) -> dict:
        """{node: (name, namespace, earlier node, severity, remark)} for entries like those of node_names.

        A node that pushes with conditions give several namespaces is an error
        only when it meets another one in each of them.
        """
        # Per name, the first node of each distinct condition fingerprint, in
        # order. Definitions under the same conditions decide the same way, so
        # comparing with the first of them is comparing with every one.
        seen: dict[str, dict[tuple, int]] = {}
        found: dict = {}
        for node, ways in itertools.groupby(sorted(entries, key=lambda entry: entry[2]), key=lambda entry: entry[2]):
            verdicts = []
            for name, ns, _, conds in ways:
                earlier = seen.setdefault(f"{ns}/{name}", {})
                verdict = self._beside(earlier, conds)
                earlier.setdefault(conds, node)
                verdicts.append((name, ns, *verdict) if verdict else None)
            given = [one for one in verdicts if one is not None]
            if given:
                found[node] = next((one for one in given if one[3] != "error"), given[0])
                if len(verdicts) > 1 and found[node][3] == "error":  # its remark is about the conditions of the pushes
                    sure = len(given) == len(verdicts)
                    remark = _APART if self._remark(iter([()]), conds) == _APART else _SOMETIMES
                    found[node] = (*given[0][:3], "error", "") if sure else (*given[0][:3], "warning", remark)
        return found

    @staticmethod
    def _agree(later: dict, humble: dict) -> dict:
        """An error needs both readings of the timers: that of Jazzy and *later*, and that of *humble*."""
        found = {}
        for node in {**later, **humble}:
            both = [one[node] for one in (later, humble) if node in one]
            found[node] = next((one for one in both if one[3] != "error"), both[0])
            if len(both) == 1:
                found[node] = (*both[0][:3], "warning", _LATER if node in later else _TIMER)
        return found

    def _beside(self, earlier: dict, conds: tuple) -> Optional[tuple]:
        """What _verdict() says of a node under *conds* and those in *earlier* that do not exclude it, if any.

        One under the same conditions settles it alone. Without one, no more
        of them are looked at than the remark needs. Conditions can exclude
        themselves (an If and an Unless of one expression): then no node under
        them is built.
        """
        same = earlier.get(conds)
        if same is not None and not self._conditions_mutually_exclusive(conds, conds):
            return self._verdict([(same, conds)], conds)
        beside = ((node, others) for others, node in earlier.items()
                  if not self._conditions_mutually_exclusive(others, conds))
        first = next(beside, None)
        if first is None:
            return None
        return first[0], "warning", self._remark(
            itertools.chain((first[1],), (others for _node, others in beside)), conds)

    def _add_duplicate(self, name: str, ns: str, node: int, first: int, severity: str, extra: str) -> None:
        """Report *node* beside the *first* one, each a place in *written*."""
        ends = [self._restarts.get(one) for one in (first, node)]
        if None in ends and severity == "error" and (0 in ends or id(self.written[first][1]) == ends[1]
                                                     or id(self.written[node][1]) == ends[0]):
            severity, extra = "warning", " (an event handler may start one of them after the other has ended)"
        if severity == "error":  # as written; the paths of the function may keep the two apart
            hands = self.paths.hands
            alike = self._alike.setdefault(first, {hands.of(self.written[first][1]): [first]})
            self._alike[node] = alike
            near = alike.setdefault(hands.of(self.written[node][1]), [])
            first, severity, extra = self.paths.judge(near, node, extra) if near else (first, "warning", _GIVEN)
            near.append(node)
            if severity != "error" and "<set at" in ns:  # see check_duplicates()
                return
        line, first_line = (self.written[one][1].lineno for one in (node, first))
        ns = re.sub(r"<set at (\d+):\d+>", r"<set at line \1>", ns)
        if not _line_has_suppression(self.source, line):
            self.issues.append(Issue(
                self.filepath, line, severity,
                f"Duplicate node name '{name}' in namespace '{ns}' "
                f"(first defined at line {first_line}){extra}"))

    def _verdict(self, candidates: list, conds: tuple) -> tuple:
        """(the earlier node, severity, remark) for a node under *conds*
        and the (node, conditions) of the earlier nodes that share its name."""
        same = [first for first, first_conds in candidates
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
        if any(kind == "may" or kind == "not" and value[0] == "may" for kind, value in conds):
            return _APART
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
_SETS = re.compile(r"etLaunchConfiguration|LaunchConfigurations|launch_configurations|forwarding")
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
    "If", "IfExp", "For", "AsyncFor", "While", "Try", "TryStar", "With", "AsyncWith", "ExceptHandler", "match_case")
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
_SOMETIMES = " (only for some values of the conditions that decide the namespace)"
_GIVEN = " (the check cannot tell whether launch gets both of them in one namespace)"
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
        self.times: list = []        # how many uses of any variable stand before each binding
        self.around: set = set()     # id(block) of those that a binding stands in
        self.nested = False          # a function binds it with `global` or `nonlocal`
        self.scope: Any = None


def _block_ids(blocks: tuple) -> list:
    return [block[0] if isinstance(block, tuple) else block for block in blocks]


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
        self._changes: list = []       # (what, uses before it, scopes, blocks) for each of these changes
        self._changed_at: Any = None   # see _change()
        self._index: dict = {}         # id(use) -> its place in _uses
        self._early: Optional[bool] = None  # see _runs_early()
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
        for index, (use, scopes, blocks, placed) in enumerate(self._uses):
            self._index[id(use)] = index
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
        return self._names.role(call)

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

    def identity(self, node: Any) -> Any:
        """Equal for two uses of a name or an attribute, written alike, only when both read one value.

        The bindings and changes in place before each use are counted, in the
        order of the file. What a loop holds counts once, and so does a
        function that is called twice. A change by another name of a dict is
        not seen.
        """
        if isinstance(node, ast.Attribute):
            return self._change(node)
        variable = self._of.get(id(node))
        if variable is None:
            return id(node) if node.id == "next" else ""
        index = self._index[id(node)]
        scopes, blocks = self._uses[index][1:3]
        owner = next((id(scope) for scope in reversed(scopes) if scope.is_class), None)
        if node.id == "self" and owner:  # of any method
            return owner
        bindings = variable.bindings
        passed = len(bindings)
        if self._function(scopes, variable.scope) is variable.scope:
            passed = bisect.bisect_right(variable.times, index)
        elif len(bindings) > 1 and (variable.scope is not scopes[0] or self._runs_early()
                                    or variable.nested):
            return id(node)  # it has the value of the time at which the function runs
        value, home = bindings[passed - 1] if passed else (None, ())
        loops = self._loops_of(blocks, variable.around)
        found: Any = (id(variable), passed, loops)
        if value is not None and (len(bindings) == 1 or not loops and not isinstance((home or [0])[-1], tuple)):
            key, _, steady = self.meaning(value)  # the last binding, in no branch, gives the value for sure
            found = key if steady else (key, loops)
        return found, self._change(node)

    def _change(self, node: Any) -> Any:
        """Equal for two uses only when nothing changes the object in place between them."""
        if (node.id if isinstance(node, ast.Name) else node.attr) not in self._changed:
            return ""
        if self._changed_at is None:
            self._changed_at = {}
            for changed, time, scopes, blocks in self._changes:
                times, homes, around = self._changed_at.setdefault(self._object(changed), ([], {}, set()))
                times.append(time)
                homes[id(self._function(scopes))] = len(scopes)
                around.update(_block_ids(blocks))
        if self._object(node) not in self._changed_at:
            return ""
        times, homes, around = self._changed_at[self._object(node)]
        head: Any = node
        while isinstance(head, (ast.Attribute, ast.Subscript)):
            head = head.value
        index = self._index.get(id(head))
        if index is None:
            return id(node)
        scopes, blocks = self._uses[index][1:3]
        if list(homes) == [id(self._function(scopes))]:
            return bisect.bisect_right(times, index), self._loops_of(blocks, around)
        return "module" if list(homes.values()) == [1] and not self._runs_early() else id(node)

    def _object(self, node: Any) -> Any:
        """What a change in place is known by: the variable, or the name of the attribute."""
        return self._of.get(id(node)) or node.id if isinstance(node, ast.Name) else getattr(node, "attr", "")

    @staticmethod
    def _function(scopes: tuple, scope: Any = None) -> Any:
        """The innermost of the scopes that is no comprehension, or that is *scope*."""
        return next(one for one in reversed(scopes) if not one.is_comprehension or one is scope)

    def _loops_of(self, blocks: tuple, around: set) -> tuple:
        """The loops among the blocks of a use that also hold a binding."""
        return tuple(one for one in _block_ids(blocks) if one in self._loops and one in around)

    def _runs_early(self) -> bool:
        """The module calls or passes on one of its functions while it is loaded."""
        if self._early is None:
            self._early = any(len(scopes) == 1 and use.id in self.functions for use, scopes, *_ in self._uses)
        return self._early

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
        found = scope[name]
        found.bindings.append((None if scope.is_class else value, blocks))
        found.times.append(len(self._uses))
        found.around.update(_block_ids(blocks))
        found.nested |= found.scope is not None and len(blocks) > sum(isinstance(block, tuple) for block in blocks)
        found.scope = scope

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
        if isinstance(node, ast.Constant):
            return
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
                if scope.is_class:
                    self.in_class.add(id(node.value))
                self._walk(node.value, scopes, blocks, True, function)
                self._bind(scope, targets[0].id, node.value, blocks)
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
        elif isinstance(node, ast.IfExp):  # launch gets one of the two
            here = {id(node.body): placed, id(node.orelse): placed}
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
            changes = len(self._changes)
            here = self._part(node, getattr(function, "name", "") == "__init__")
            self._changes[changes:] = [(one, len(self._uses), scopes, blocks) for one in self._changes[changes:]]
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
            if starts and node.attr not in self._attributes:
                self._attributes.add(node.attr)
            else:
                self._changed.add(node.attr)
                self._changes.append(node)
        elif isinstance(node, ast.Subscript) and not isinstance(node.ctx, ast.Load) or (
                getattr(node, "attr", "") in _CHANGES):
            changed = node.value
            while isinstance(changed, ast.Subscript):  # config['front']['ns'] = 'x' changes config
                changed = changed.value
            self._changed.add((_dotted(changed) or [""])[-1])
            self._changes.append(changed)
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


class _Settings:
    """Where the file sets launch configurations while launch runs, for the conditions that read them.

    The actions are read in the order in which launch runs them, with those in
    a variable at the place where launch takes them. Each action that sets a
    launch configuration gives it another version. launch_arguments= of an
    included file are left out: they mostly pass on the same values.
    """

    def __init__(self, first: LaunchFileVisitor, variables: _Variables):
        self._first, self._names, self._variables = first, first.names, variables
        self._now: dict = {name: 0 for name in ("", None)}  # name -> version, "": of the others, None: the latest
        self._places: dict = {}     # id(condition=) -> the versions there
        self._set: set = set()      # the names that the file sets, None for any
        self._stray: set = set()    # ... in a variable that is not followed
        self._held = False          # in such a variable
        self._setting: dict = {}    # name of a function -> it may set one
        self._writes = "launch_configurations" in variables._changed  # context.launch_configurations['x'] = ...
        self._visit(first.tree)

    def at(self, cond: ast.AST, reads: Optional[frozenset]) -> Any:
        """Equal for two conditions that read these launch configurations when they have one value there."""
        names = {None} if reads is None else {name for name in reads if not name.endswith("=")}
        if not names or not self._set or None not in self._set | names and self._set.isdisjoint(names):
            return ()
        now = self._places.get(id(cond))
        if now is None or None in self._stray or self._stray and (None in names or not self._stray.isdisjoint(names)):
            return id(cond)
        return tuple(now.get(name, now[""]) for name in sorted(names, key=str))

    def _change(self, names: Iterable, version: Any) -> None:
        for name in names:
            self._set.add(name)
            if self._held:
                self._stray.add(name)
            self._now = {"": version, None: version} if name is None else {**self._now, name: version, None: version}

    def _visit(self, node: Any) -> None:
        now, held = self._now, self._held
        if isinstance(node, ast.Name) and id(node) in self._variables.followed:
            self._visit(self._variables.values[id(node)])
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            if id(node.value) not in self._variables.moved:
                self._held = held or id(node.value) not in self._variables.top
                self._visit_parts(node)
                self._held = held
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            self._now = {"": id(node), None: id(node)}  # it is not known when it runs
            self._visit_parts(node)
            self._now = now
        elif isinstance(node, ast.Call):
            self._visit_call(node)
        elif not (isinstance(node, ast.AugAssign) and id(node.target) in self._variables.joined):
            self._visit_parts(node)

    def _visit_parts(self, node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            self._visit(child)

    def _visit_call(self, node: ast.Call) -> None:
        action, role, now, held = self._names.action(node), self._names.role(node), self._now, self._held
        cond = self._first._get_keyword_value(node, "condition")
        if cond is not None and not held:
            self._places[id(cond)] = now
        if role == "TimerAction" or role.startswith("On"):  # its actions run later
            self._now = {"": id(node), None: id(node)}
            self._visit_parts(node)
            self._now = now
        elif getattr(node.func, "attr", "") in _ADDS and id(getattr(node.func, "value")) not in self._variables.roots:
            # The place of a list is that of its variable; _Variables reads a joined one there.
            if id(getattr(node.func, "value")) not in self._variables.joined:
                self._held = True
                self._visit_parts(node)
                self._held = held
        elif role == "GroupAction":
            given = self._first._given(node, "launch_configurations")
            pairs = [] if given is None else self._first._pairs(given)
            self._change([None] if pairs is None or self._first._flag(node, "forwarding") is not True else [
                _literal(name) for name, value in pairs
                if not self._first._is_configuration(value, _literal(name) or "")], id(node))
            self._visit_parts(node)
            if self._first._flag(node, "scoped") is True:
                self._now = now
        else:
            self._visit_parts(node)
            if action in _WRITERS:
                self._change([_literal(node.args[0] if node.args else self._first._get_keyword_value(node, "name"))],
                             id(node))
            elif action in _HIDDEN or self._sets(self._called(node, action)):
                self._change([None], id(node))

    def _called(self, node: ast.Call, action: str) -> str:
        """The function of this file that a call, or an OpaqueFunction, runs."""
        called = self._first._get_keyword_value(node, "function") if action == "OpaqueFunction" else node.func
        return getattr(called, "id", "") or getattr(called, "attr", "")

    def _sets(self, name: str) -> bool:
        """A function of this file, or one that it calls, may set a launch configuration."""
        if name not in self._setting:
            self._setting[name] = False
            for one in (part for function in self._variables.functions.get(name, ()) for part in ast.walk(function)):
                action = self._names.action(one) if isinstance(one, ast.Call) else ""
                if (self._writes and getattr(one, "attr", "") == "launch_configurations"
                        or action in _WRITERS or action in _HIDDEN
                        or isinstance(one, ast.Call) and self._sets(self._called(one, action))):
                    self._setting[name] = True
                    break
        return self._setting[name]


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
    top: bool = False           # nothing but the pushes in *place* stands between it and the function around it,
    #                             and no conditional expression chooses it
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
    absolute: bool = False      # its own namespace starts with a slash, which `written` does not keep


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
    run again or may change. One thing is taken for granted: an included file,
    and a call into another module, leave the launch configurations of this
    file alone. launch does not see to that: what an included file pushes
    outside of a scoped group stays for the actions behind the include.
    """

    def __init__(self, first: LaunchFileVisitor, tree: ast.AST):
        super().__init__(first.filepath, first.source, first.names, first._reach)
        self._first = {id(call): (index, namespace, conds)
                       for index, (_, call, namespace, conds) in enumerate(first.written)}
        self._seen = first._leaves       # what the first reading knows of the pushes that an action leaves
        self._never: set = set()         # nodes that launch does not start, by their place in *written*
        self._variables: Any = first._variables or _Variables(tree, first.names)
        self._functions: list = []       # names of the enclosing defs
        self._frame: Any = None          # see _Placed; "each": the nodes here may be placed one by one
        self._held: Any = None           # id(value) of the variable around, or id(element) of a push in one
        self._timer: Any = None          # (id, namespaces pushed around it) of the innermost TimerAction
        self._late = False
        self._chosen = False             # in an arm of a conditional expression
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
        self._built_at: dict = {}        # (entry point, function) -> {id(name) where it calls that for a node: name}
        self._loose = False              # something changes a namespace in a way that is not read
        self._root_push = bool(self._variables.leaking)  # a push that no group ends, or what may be one
        self._added: dict = {}           # description -> what add_action() has pushed to it
        self._pushers: dict = {}         # see _pushes_inside() and _adds_a_push()
        self._read_before: set = set()   # id(name) of a function that _visit_call() read before what it is given
        self._possible: dict = {}  # index of a node -> the first of the namespaces that the first reading gives it
        self._placed_by: list = []       # (description, _turn, the nodes) of an add_action() call
        self._turn = 0                   # goes up with each such call that may change the namespace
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
        if id(node) in self._read_before:
            return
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
        if placed == "top" and free and not self._loop and not self._late and isinstance(node, ast.Name):
            self._built_at.setdefault((self._owner(), name), {})[id(node)] = node
        if name in _WRITERS and id(node) not in self._reads:
            self._writes.add(None)

    def visit_IfExp(self, node: ast.IfExp) -> None:
        self.visit(node.test)
        for arm in (node.body, node.orelse):
            self._inside(self.visit, arm, _chosen=True)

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
            return self._variables.unlike(node) if self._get_call_name(node) in _PUSHES else None
        given = node.args + [kw.value for kw in node.keywords if kw.arg == "namespace"]
        if len(given) != 1 or any(kw.arg not in ("namespace", "condition") for kw in node.keywords):
            return self._variables.unlike(node)  # none, or `**kwargs`
        text, guard = self._get_string_value(self._value(given[0])), self._guard(node)
        if _NEVER in guard:
            return None
        if text is not None and not guard:
            return text
        key, reads, steady = self._variables.meaning(given[0])
        for kind, (test, more, same) in guard:  # one push for all that push the same under the same condition
            key, steady = (kind, test, key), steady and same
            reads = None if reads is None or more is None else reads | more
        return key, reads, steady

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
        if _NEVER in self._guard(value):
            return False
        if id(value) in self._variables.leaking:
            return True
        given = value.args + [kw.value for kw in value.keywords if kw.arg != "condition"]
        if role == "LaunchDescription":
            return any(self._list_pushes(one) for one in [*given, *self._variables.additions.get(id(value), ())])
        if role == "GroupAction":
            return not self._flag(value, "scoped") and any(self._list_pushes(one) for one in given)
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
        # In a list that is filled line by line the first reading does not see that a push moves what follows it.
        seen = isinstance(element, ast.Call) and held not in self._variables.built
        through = self._passed_on(self._value(element))
        if through is not None:
            seen = seen and len(self._seen.get(id(element), ())) == len(through)
            return [(pushed, held if seen else id(element)) for pushed in through]
        pushed = self._element(element)
        return [] if pushed is None else [(pushed, held if seen else id(element))]

    def _passed_on(self, value: Any) -> Optional[list]:
        """What the actions of an unscoped group push, or None for anything that is not known to be such a group."""
        if (not isinstance(value, ast.Call) or self._variables.role(value) != "GroupAction" or self._guard(value)
                or self._flag(value, "scoped") is not False or self._given(value, "launch_configurations") is not None):
            return None
        actions = value.args[0] if value.args else self._get_keyword_value(value, "actions")
        return [pushed for element, held in self._items(actions, None) for pushed, _ in self._pushed_by(element, held)]

    # ------------------------------------------------------ calls

    def visit_Call(self, node: ast.Call) -> None:
        role = self._variables.role(node)
        plain = role == "GroupAction" and self._flag(node, "scoped") is True and all(
            kw.arg in ("actions", "condition", "scoped", "forwarding") for kw in node.keywords)
        around = self._condition_stack
        if self._kind(node) not in _NODE_KINDS and self.names.known(node):
            around = [*around, *self._guard(node)]
        self._inside(lambda call: self._visit_call(call, role), node, _scoped=plain, _condition_stack=around)

    def _visit_call(self, node: ast.Call, role: str) -> None:
        self._note_writes(node)
        if self._adds_a_push(node.func):  # what is added after this call may stand in that namespace
            self._loose = True
            self._turn += 1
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
                         _base=None, _timer=None, _late=True, _ended=self._ended_by(node, role))
        elif role == "GroupAction":
            self._loose |= self._may_push(node) and self._passed_on(node) is None
            state: dict = {"_group": self._group or id(node)}
            scoped, forwarding = self._flag(node, "scoped"), self._flag(node, "forwarding")
            if (any(kw.arg not in ("actions", "condition", "scoped", "forwarding") for kw in node.keywords)
                    or forwarding is None and scoped is not False or scoped is None and not forwarding):
                # launch_configurations=..., forwarding=<variable>: it may drop or set a namespace.
                state.update(_frame=id(node), _group_namespace_stack=[], _timer=None, _base=0)
            elif scoped and not forwarding:
                state.update(_group_namespace_stack=["/"], _base=0)
            elif self._base is None:
                state.update(_base=len(self._group_namespace_stack))
            self._inside(self.generic_visit, node, **state)
        elif self._pushes_inside(node.func):  # the actions it is given may come to stand below that push
            self.visit(node.func)  # but the function itself is called here
            self._read_before.add(id(node.func))
            self._inside(super().visit_Call, node, _held=id(node), _frame=("given", id(node)),
                         _group_namespace_stack=[], _base=0)
        else:
            super().visit_Call(node)

    def _adds_a_push(self, function: ast.AST) -> bool:
        """It is a function or a lambda of the file that adds the push of a namespace to some description."""
        if not isinstance(function, ast.Name):
            return False
        found = self._variables.only(function.id) or self._value(function)
        if not isinstance(found, (ast.FunctionDef, ast.Lambda)):
            return False
        if ("adds", id(found)) not in self._pushers:
            self._pushers["adds", id(found)] = any(
                isinstance(one, ast.Call) and isinstance(one.func, ast.Attribute) and one.func.attr == "add_action"
                and any(self._push(value) is not None or self._passed_on(value) for value in map(self._value, one.args))
                for one in ast.walk(found))
        return self._pushers["adds", id(found)]

    def _pushes_inside(self, function: ast.AST) -> bool:
        """It is a function of the file that has parameters and pushes a namespace."""
        found = self._variables.only(function.id) if isinstance(function, ast.Name) else None
        if not isinstance(found, ast.FunctionDef) or not any(isinstance(one, ast.arg) for one in ast.walk(found.args)):
            return False
        if id(found) not in self._pushers:
            self._pushers[id(found)] = any(isinstance(one, ast.Call) and self._push(one) is not None
                                           for one in ast.walk(found))
        return self._pushers[id(found)]

    def _visit_given(self, node: ast.Call, kind: Optional[str]) -> None:
        self.generic_visit(node)  # visit_Call() has the conditions, and _visit_call() what is started later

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
        start = len(self.nodes)
        plain = not node.keywords and all(isinstance(one, ast.Call) and self._kind(one) in _NODE_KINDS
                                          for one in map(self._value, node.args))
        self._turn += not plain  # nodes that are added one after the other have one namespace
        for given in [*node.args, *(kw.value for kw in node.keywords)]:
            self._inside(lambda one: self._visit_item(one, self._held, [], self._added[variable]), given,
                         _dead=id(value) in self._variables.unused)
        self._placed_by.append((variable, self._turn, self.nodes[start:]))
        self._turn += not plain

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
        pairs = self._pairs(node)
        if pairs is None or self._variables.meaning(node)[0][0] == "one" or self._variables.shared(node):
            return {None}
        names = [(_literal(key), given) for key, given in pairs]
        return {name for name, given in names if name is None or not self._is_configuration(given, name)}

    def _condition_fingerprint(self, cond: ast.AST) -> tuple:
        cond = self._value(cond)
        kind, _ = self._condition_parts(cond)
        if kind != "other" and isinstance(cond, ast.Call) and len(cond.args) + len(cond.keywords) == 1:
            return kind, self._variables.meaning(cond.args[0] if cond.args else cond.keywords[0].value)
        return "other", self._variables.meaning(cond)

    def _note_node(self, node: ast.Call, name: str, own: Optional[str], conds: tuple) -> None:
        index, written, written_conds = self._first[id(node)]
        if self._ended is not None:
            self._restarts[index] = self._ended
        if _NEVER in conds:
            self._never.add(index)
            return
        if own is None:  # not compared, but nothing shows another node apart from it
            self.nodes.append(_Placed(index, name, node.lineno, None, written_conds, conds))
            return
        each = self._frame == "each"
        found = _Placed(index, name, node.lineno, written, written_conds, conds,
                        held=id(node) if each else self._held,
                        shown=own.startswith("/") or id(node) in self._variables.shown and not each,
                        timer=self._timer is not None, late=self._late, loop=self._loop,
                        top=self._frame is None and not self._chosen,
                        owner=self._owner(), group=self._group, absolute=own.startswith("/"))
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
        for variable, turn, nodes in self._placed_by:
            if self._added[variable] or self._loose:  # the first reading does not see what moves these nodes
                for node in nodes:
                    node.held = node.held or (variable, turn, node.place)
        by_name: dict = {}
        settled = {node.index for node in self.nodes} | self._never
        for index, (name, call, written, conds) in enumerate(first.written):
            if index not in settled and written is not None:  # in a list that holds only itself
                by_name.setdefault(name, []).append(
                    _Placed(index, name, call.lineno, written, conds, _without_reach(conds), id(call)))
        for node in self.nodes:
            self._settle(node)
            by_name.setdefault(node.name, []).append(node)
        held = [name for name, nodes in by_name.items() if any(node.held is not None for node in nodes)]
        before = first.node_names
        self._possible = {index: text for _, text, index, _ in reversed(first.node_names) if not text.startswith("<")}
        first.node_names = [entry for entry in first.node_names
                            if entry[0] not in held and entry[2] not in self._never]
        first._on_humble = {index: entries for index, entries in first._on_humble.items()
                            if first.written[index][0] not in held and index not in self._never}
        for name in held:
            nodes = sorted(by_name[name], key=lambda node: node.index)
            if first.pushes:
                self._compare(first, nodes)
            elif any(len(node.conds) != len(node.written_conds) for node in nodes):
                self._compare_conditions(first, nodes)
            else:
                first.node_names += [(name, node.written, node.index, node.written_conds)
                                     for node in nodes if node.written is not None]
                several = {node.index for node in nodes if node.written is None}  # they may get one of several
                first.node_names += [entry for entry in before if entry[2] in several]

    def compare_calls(self, first: LaunchFileVisitor, tree: ast.Module) -> None:
        """Add to *first* a node that an entry point gets from two calls of the same function.

        Only what is certain: the function has no decorator and ends with its
        only `return`, the node has a literal name and namespace and no
        condition, and launch takes both of them in the same namespace.
        """
        if self._loose or self._root_push:
            return
        nodes = {id(call): (name, namespace) for name, call, namespace, conds in first.written
                 if namespace is not None and all(kind in _STRUCTURAL for kind, _ in conds)}
        for (entry, name), places in self._built_at.items():
            made, scope = self._variables.only(name), self._variables.only(entry)
            if (len(places) < 2 or entry not in _ENTRY_NAMES or made not in tree.body or scope not in tree.body
                    or not isinstance(made, ast.FunctionDef) or made.decorator_list
                    or self._variables.exits.get(id(made)) != 1 or not isinstance(made.body[-1], ast.Return)):
                continue
            node = nodes.get(id(self._value(made.body[-1].value)))
            calls = [one for one in ast.walk(scope) if isinstance(one, ast.Call) and id(one.func) in places]
            calls.sort(key=lambda call: (call.lineno, call.col_offset))
            hands = first.paths.hands
            pair = next((pair for pair in zip(calls, calls[1:]) if node and hands.of(pair[0]) == hands.of(pair[1])
                         and first.paths.both(scope, *pair)), None)
            if node and pair and not _line_has_suppression(first.source, pair[1].lineno):
                first.issues.append(Issue(
                    first.filepath, pair[1].lineno, "error",
                    f"Duplicate node name '{node[0]}' in namespace '{node[1]}' "
                    f"(first defined at line {pair[0].lineno}; each call of {name}() builds this node)"))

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
        elif node.owner in self._apart or node.owner in self._below:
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
        seen: dict = {}  # namespace -> {(conditions as written, conditions, branches): node}
        for node in nodes:
            if node.written is None:
                continue
            earlier = seen.setdefault(node.written, {})
            together, apart = [], []  # apart: placed in two branches or returns
            for (written, conds, branches), other in earlier.items():
                if self._conditions_mutually_exclusive(written, node.written_conds):
                    continue
                if branches and node.branches and self._flows_mutually_exclusive(branches, node.branches):
                    apart.append((other, conds))
                elif not self._conditions_mutually_exclusive(conds, node.conds):
                    together.append((other, written))
            found = (self._decide(together, node.written_conds, node.written)
                     or self._decide(apart, node.conds, node.written))
            for severity, other, namespace, remark in found:
                first._add_duplicate(node.name, namespace, node.index, other, severity, remark)
            earlier.setdefault((node.written_conds, node.conds, node.branches), node.index)

    def _compare(self, first: LaunchFileVisitor, nodes: list) -> None:
        # Of nodes that decide the same way only the first of two variables are
        # kept, so a file with thousands of nodes of one name stays (nearly) linear.
        by_text: dict = {}   # (variable, namespace as written, it is absolute) -> {conditions as written: node}
        by_place: dict = {}  # place -> {what decides: nodes}
        by_humble: dict = {}
        written: dict = {}   # namespace as written, or one it may have -> {conditions as written: the first node}
        ends = _Ends()
        dropped: list = []   # (node, earlier node) of which the finding goes away
        lines: set = set()   # with a finding
        for node in nodes:
            found: list = []  # (severity, the earlier node, namespace, remark)
            text, beside = node.written, None
            near = self._possible.get(node.index) if text is None else text
            if near is not None and "<set at" in near:
                near = None
            if near is not None:
                before = written.setdefault(near, {})
                beside = next((other for conds, other in before.items()
                               if not self._conditions_mutually_exclusive(conds, node.written_conds)), None)
                node.noted = beside is not None
                before.setdefault(node.written_conds, node)
            if text is not None:
                earlier = by_text.setdefault((node.held, text, node.absolute), {})
                found += [one for one in self._decide(
                    [(one, conds) for conds, one in earlier.items()], node.written_conds, text)
                    if one[0] == "error" or "<set at" not in text]
                earlier.setdefault(node.written_conds, node.index)
            if node.shown:
                own = (text, node.conds, node.written_conds, node.late, node.timer, node.certain, node.owner,
                       node.group, node.dead)
                kept = [table.setdefault(self._key(place), {})
                        for table, place in ((by_place, node.place), (by_humble, node.humble))]
                moved: dict = {True: [], False: []}  # as on Humble: the others
                for other in self._moved(node, kept[0]):
                    moved[self._key(node.humble) == self._key(other.humble)].append(other)
                found += self._together(node, moved[True])
                found += [] if found else self._first_of(node, moved[False], _APART if self._root_push else _LATER)
                timers = [other for other in self._moved(node, kept[1]) if node.timer or other.timer]
                found += [] if found else self._first_of(node, timers, _TIMER)
                for there in kept:
                    _keep(node, there, own)
            if node.noted and not found:  # it stays, unless the node is apart from every other one
                found = [("warning", other.index, text or "", remark) for other, remark in self._unsure(node, ends)]
            if found:
                severity, earlier_one, namespace, remark = min(found, key=lambda one: one[0])
                first._add_duplicate(node.name, namespace, node.index, earlier_one, severity, remark)
                lines.add(node.line)
            elif node.noted:
                dropped.append((node, beside))
            ends.add(node)
        for pair in dropped:  # a later node, or one that check_duplicates() does not compare, may be the duplicate
            for one, (other, remark) in ((one, near) for one in pair for near in self._unsure(one, ends)):
                before, later = sorted((one, other), key=lambda node: node.index)
                if later.line not in lines:
                    first._add_duplicate(one.name, later.written or "", later.index, before.index, "warning", remark)
                    lines.add(later.line)
                break

    @staticmethod
    def _key(place: tuple) -> tuple:
        frame, head, tail = place
        return frame, tuple(part[0] for part in head), tail

    def _moved(self, node: _Placed, kept: dict) -> list:
        """The earlier nodes that by_text does not compare with *node*, because a variable moves them apart or its
        namespace is not written out, and that may be reported beside it: for a finding of check_duplicates(),
        or for sure."""
        return [other for nodes in kept.values() for other in nodes
                if (node.written is None
                    or (other.held, other.written, other.absolute) != (node.held, node.written, node.absolute))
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
            if (other is node or node.written is not None and other.held == node.held and other.written == node.written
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
        candidates = [(node, _as_written(earlier)) for node, earlier in candidates
                      if not self._conditions_mutually_exclusive(earlier, conds)]
        if not candidates:
            return []
        first, severity, remark = self._verdict(candidates, _as_written(conds))
        return [(severity, first, namespace, remark)]

    def _together(self, node: _Placed, others: list) -> list:
        """The verdict for the earlier nodes in the same place."""
        candidates = []
        for other in others if not self._loose else []:
            conds = other.conds
            if (node.written, node.written_conds) != (other.written, other.written_conds) and not self._proven(
                    node, other):
                conds += (("event", None),)  # check_duplicates() gives no error, so this is none either
            candidates.append((other.index, conds))
        _, head, tail = node.place
        head = "<set at launch>" if any(part[0][0] != "after" for part in head) else ""
        return self._decide(candidates, node.conds, "/".join(filter(None, (head, tail))))

    def _first_of(self, node: _Placed, others: list, remark: str) -> list:
        for other in others:
            if not self._conditions_mutually_exclusive(other.conds, node.conds):
                return [("warning", other.index, node.written or "", remark)]
        return []


def _as_written(conds: tuple) -> tuple:
    """The conditions without the mark on those that may change."""
    if not any(kind.endswith(_MAY_CHANGE) for kind, _ in conds):
        return conds
    return tuple((kind.replace(_MAY_CHANGE, ""), value) for kind, value in conds)


class _InRunOrder:
    """Reads a list of actions that is filled statement by statement as the list literal that it comes to.

    launch runs the actions in the order of the list, and some of them set the
    namespace of those behind them. So `actions = [a]; actions.append(b);
    return LaunchDescription(actions)` has to be read like
    `return LaunchDescription([a, b])`, which the tree then holds. This is done
    only where it says the same: the list, or the description, is bound once
    in its function, every use but the last one is a statement of the same
    block that adds to it, the last one takes the list as it is, and nothing that
    the moved expressions read is bound or changed between the two places. An action in a variable is moved into
    the list in the same way when nothing else uses it. Everything else stays
    as it is, and the other readings decide it with care.
    """

    ADDS = {"append": 1, "extend": 1, "insert": 2, "add_action": 1, "add_entity": 1}
    MOST_STEPS = 200_000  # expressions that are looked at in one file; lists in lists are read again at each level

    def __init__(self, tree: ast.Module, names: ImportNames, every: bool):
        self.names = names
        self.every = every     # False: only the lists that _PlaceVisitor does not follow, such as _unusual() ones
        self._steps = 0
        self.swaps: dict = {}  # id(name) -> the expression that comes in its place
        self._gone: set = set()  # id(statement) that is not needed any more
        for scope in [one for one in ast.walk(tree) if isinstance(one, (ast.Module, ast.FunctionDef))]:
            self._read(scope, self._gone)

    def write(self, tree: ast.Module) -> None:
        """Change the tree that was read; until then it stays as it is."""
        waiting: list = [tree] if self.swaps else []
        while waiting:
            node = waiting.pop()
            for attribute, value in ast.iter_fields(node):
                if isinstance(value, list):
                    value[:] = [self._swapped(one) for one in value if id(one) not in self._gone]
                elif id(value) in self.swaps:
                    setattr(node, attribute, self._swapped(value))
            waiting += ast.iter_child_nodes(node)

    def _swapped(self, node: Any) -> Any:
        while id(node) in self.swaps:
            node = self.swaps[id(node)]
        return node

    def _read(self, scope: Any, gone: set) -> None:
        self._uses: dict = {}       # name -> [name node that reads it]
        self._bindings: dict = {}   # name -> [name node that binds it]
        self._foreign: set = set()  # names that another scope sees
        self._parent: dict = {}
        blocks: list = []
        waiting: list = [(scope, False)]
        while waiting:
            node, inner = waiting.pop()
            if not inner:
                blocks += [value for _, value in ast.iter_fields(node)
                           if isinstance(value, list) and len(value) > 1 and isinstance(value[0], ast.stmt)]
            for child in ast.iter_child_nodes(node):
                self._parent[id(child)] = node
                if isinstance(child, ast.Name):
                    found = self._uses if isinstance(child.ctx, ast.Load) else self._bindings
                    found.setdefault(child.id, []).append(child)
                    self._foreign.update({child.id} if inner else ())
                elif isinstance(child, ast.arg):
                    self._foreign.add(child.arg)
                elif isinstance(child, (ast.Global, ast.Nonlocal)):
                    self._foreign.update(child.names)
                waiting.append((child, inner or isinstance(child, _NEW_SCOPES)))
        for block in blocks:
            self._at = {id(statement): index for index, statement in enumerate(block)}
            self._touched: dict = {}  # name -> [index of a statement that binds it or may change its value]
            for index, statement in enumerate(block):
                for name in self._changes(statement):
                    self._touched.setdefault(name, []).append(index)
            assigned = [(statement, *self._assigned(statement)) for statement in block]
            for statement, name, value in assigned:
                if self.every and self._is_action(value) and self._moves_alone(statement, name, value):
                    gone.add(id(statement))
            for statement, name, value in assigned:
                gone.update(self._filled(block, statement, name, value))

    def _assigned(self, statement: ast.stmt) -> tuple:
        """(name, value) of a statement that binds one plain name, ("", None) for any other one."""
        target = statement.targets[0] if isinstance(statement, ast.Assign) and len(statement.targets) == 1 else (
            statement.target if isinstance(statement, ast.AnnAssign) else None)
        if not isinstance(target, ast.Name) or target.id in self._foreign:
            return "", None
        return target.id, statement.value  # type: ignore[attr-defined]

    def _is_action(self, value: Any) -> bool:
        return isinstance(value, ast.Call) and self.names.known(value) and self.names.role(value) != "LaunchDescription"

    def _moves_alone(self, statement: ast.stmt, name: str, value: ast.Call) -> bool:
        """Move an action that only its variable holds into the list that takes it."""
        uses = self._uses.get(name, ())
        if len(uses) != 1 or len(self._bindings[name]) != 1:
            return False
        around = self._parent[id(uses[0])]
        taken = isinstance(around, (ast.List, ast.Tuple)) or (
            isinstance(around, ast.Call) and getattr(around.func, "attr", "") in self.ADDS and uses[0] in around.args)
        return taken and self._move([(self._at[id(statement)], value)], uses[0], value)

    def _filled(self, block: list, statement: ast.stmt, name: str, value: Any) -> set:
        """Move a list or a description to its last use, with all that is added to it; the statements that go."""
        described = isinstance(value, ast.Call) and self.names.role(value) == "LaunchDescription"
        if not (described or isinstance(value, ast.List)):
            return set()
        elements = self._initial(value) if described else list(value.elts)
        if elements is None:
            return set()
        home = self._at[id(statement)]
        moved = [(home, one) for one in elements]
        named = [*self._uses.get(name, ()), *self._bindings[name]]
        places = sorted({self._place(one) for one in named})
        if not places or places[0] != home or len(places) < 3 and described:
            return set()
        if not self.every and not any(self._unusual(block[index]) for index in places[1:-1]) and not any(
                map(_changes_namespace, elements)):
            return set()
        for index in places[1:-1]:
            added = self._added(block[index], name, described, elements)
            if added is None:
                return set()
            more, count = added
            moved += [(index, one) for one in more]
            named = named[count:]  # only how many are left is asked
        uses = [one for one in self._uses.get(name, ()) if self._place(one) == places[-1]]
        if len(named) != 2 or len(uses) != 1 or not self._takes_all(uses[0]):  # the first binding, and the last use
            return set()
        new: Any = ast.copy_location(ast.List(elements, ast.Load()), value)
        self._parent.update((id(one), new) for one in elements)
        if described:
            new = ast.copy_location(ast.Call(value.func, [new], []), value)
            self._parent[id(new.args[0])] = new
        return {id(block[index]) for index in places[:-1]} if self._move(moved, uses[0], new) else set()

    def _takes_all(self, use: ast.Name) -> bool:
        """The list goes on with all its elements in their order, and not through `reversed(actions)` or a slice."""
        around = self._parent[id(use)]
        while isinstance(around, (ast.List, ast.Tuple, ast.Starred, ast.keyword)) or (
                isinstance(around, ast.BinOp) and isinstance(around.op, ast.Add)):
            around = self._parent[id(around)]
        return isinstance(around, (ast.Return, ast.Assign, ast.AnnAssign, ast.AugAssign)) or (
            isinstance(around, ast.Call) and (self.names.known(around) or (
                isinstance(around.func, ast.Attribute) and around.func.attr in self.ADDS
                and isinstance(around.func.value, ast.Name))))

    @staticmethod
    def _unusual(statement: Any) -> bool:
        """`actions.insert(0, a)` or `actions = actions + [a]`."""
        return isinstance(statement, ast.Assign) or getattr(getattr(statement, "value", None), "func", None) is not (
            None) and getattr(statement.value.func, "attr", "") == "insert"

    def _place(self, node: Any) -> int:
        """Which statement of the block it stands in; -1 for none, or when that is not shown to run it once."""
        while id(node) not in self._at:
            node = self._parent.get(id(node))
            if node is None or isinstance(node, (*_NEW_SCOPES, *_BLOCKS)):
                return -1
        return self._at[id(node)] if isinstance(
            node, (ast.Return, ast.Assign, ast.AnnAssign, ast.Expr, ast.AugAssign)) else -1

    @staticmethod
    def _initial(call: ast.Call) -> Optional[list]:
        """The elements of LaunchDescription([...]), None when they are not all that it is given."""
        given = [*call.args, *(kw.value for kw in call.keywords if kw.arg == "initial_entities")]
        if len(given) != len(call.args) + len(call.keywords) or len(given) > 1:
            return None
        return [] if not given or isinstance(given[0], ast.Constant) and given[0].value is None else _spread(given[0])

    def _added(self, statement: Any, name: str, described: bool, elements: list) -> Optional[tuple]:
        """Add to *elements* what a statement adds to the list; (that, how often the statement has its name)."""
        def is_it(node: Any) -> bool:
            return isinstance(node, ast.Name) and node.id == name

        value = statement.value
        grown = isinstance(statement, ast.AugAssign) and isinstance(statement.op, ast.Add)
        again = (isinstance(statement, ast.Assign) and isinstance(value, ast.BinOp) and isinstance(value.op, ast.Add)
                 and is_it(value.left))
        if grown or again:
            target = statement.target if grown else statement.targets[0]
            more = _spread(value if grown else value.right)
            if described or not is_it(target) or again and len(statement.targets) != 1:
                return None
            elements += more
            return more, 1 + again
        if not (isinstance(statement, ast.Expr) and isinstance(value, ast.Call)
                and isinstance(value.func, ast.Attribute) and is_it(value.func.value)):
            return None
        method, given = value.func.attr, value.args
        if (value.keywords or len(given) != self.ADDS.get(method) or described != method.startswith("add_")
                or any(isinstance(one, ast.Starred) for one in given)):
            return None
        if method == "insert":
            place = getattr(given[0], "value", None)
            if type(place) is not int or place and any(isinstance(one, ast.Starred) for one in elements):
                return None
            elements.insert(place, given[1])
            return [given[1]], 1
        more = _spread(given[0]) if method == "extend" else [given[0]]
        elements += more
        return more, 1

    def _move(self, moved: list, use: ast.Name, new: ast.expr) -> bool:
        """Put *new* in place of *use*, when the (place, expression) pairs of *moved* mean the same there."""
        end = self._place(use)
        for start, expression in moved:
            waiting = [expression]
            while waiting:
                one = self._swapped(waiting.pop())
                self._steps += 1
                if self._steps > self.MOST_STEPS or isinstance(
                        one, (ast.NamedExpr, ast.Await, ast.Yield, ast.YieldFrom)):
                    return False
                if isinstance(one, ast.Name):
                    touched = self._touched.get(one.id, [])
                    after = bisect.bisect_right(touched, start)
                    if after < len(touched) and touched[after] < end:
                        return False
                waiting += ast.iter_child_nodes(one)
            if start >= end:
                return False
        self._parent[id(new)] = self._parent[id(use)]
        self.swaps[id(use)] = new
        return end >= 0

    @staticmethod
    def _changes(statement: ast.stmt) -> set:
        """The names that a statement binds, or of which it may change the value."""
        found = set()
        for one in ast.walk(statement):
            target: Any = None
            if isinstance(one, ast.Name) and not isinstance(one.ctx, ast.Load):
                found.add(one.id)
            elif isinstance(one, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                found.add(one.name)
            elif isinstance(one, ast.alias):
                found.add((one.asname or one.name).partition(".")[0])
            elif isinstance(one, ast.Call) and isinstance(one.func, ast.Attribute) and one.func.attr in (
                    *_CHANGES, *_ADDS):
                target = one.func.value
            elif isinstance(one, (ast.Attribute, ast.Subscript)) and not isinstance(one.ctx, ast.Load):
                target = one.value
            while isinstance(target, (ast.Attribute, ast.Subscript)):
                target = target.value
            found.update({target.id} if isinstance(target, ast.Name) else ())
        return found


def _spread(node: Any) -> list:
    """What a list gets that is extended by *node*."""
    return list(node.elts) if isinstance(node, (ast.List, ast.Tuple)) else [
        ast.copy_location(ast.Starred(node, ast.Load()), node)]


_PUSHES_OR_SETS = re.compile(r"Push(Ros|ROS)Namespace|ros_namespace|ResetLaunchConfigurations")


def _in_run_order(source: str, tree: ast.Module, names: ImportNames) -> ast.Module:
    """The tree to read the actions from: that of the file, or a copy with its lists written out (see _InRunOrder)."""
    if not _PUSHES_OR_SETS.search(source) or not any(map(_changes_namespace, ast.walk(tree))):
        return tree  # the order does not matter
    sets = re.search("ros_namespace|ResetLaunch", source) and _sets_namespace(tree)
    if not sets and not (any(map(_needs_order, _statements(tree))) and _InRunOrder(tree, names, False).swaps):
        return tree
    ordered = ast.parse(source)  # when one list needs it, all are written out
    written = _InRunOrder(ordered, import_names(ordered), True)
    written.write(ordered)
    return ordered if written.swaps else tree


def _statements(tree: ast.AST) -> Iterator[ast.AST]:
    """All statements below *tree*, without a look at their expressions."""
    waiting = [tree]
    while waiting:
        node = waiting.pop()
        yield node
        for name in ("body", "orelse", "finalbody", "handlers", "cases"):
            below = getattr(node, name, None)
            waiting += below if isinstance(below, list) else ()


def _needs_order(node: ast.AST) -> bool:
    """A statement as _InRunOrder looks for it without *every*; a quick look, which may say yes too often."""
    value: Any = getattr(node, "value", None)
    if isinstance(node, ast.Expr):
        return isinstance(value, ast.Call) and getattr(value.func, "attr", "") == "insert"
    if not isinstance(node, (ast.Assign, ast.AnnAssign)):
        return False
    given = [value, *value.args, *(kw.value for kw in value.keywords)] if isinstance(value, ast.Call) else [value]
    return isinstance(value, ast.BinOp) or any(
        _changes_namespace(one) for part in given if isinstance(part, (ast.List, ast.Tuple)) for one in part.elts)


def _sets_namespace(tree: ast.Module) -> bool:
    """An action of the file gives the launch configuration ros_namespace another value, and is no push."""
    return any(_changes_namespace(node, pushes=False) for node in ast.walk(tree))


def _changes_namespace(node: ast.AST, pushes: bool = True) -> bool:
    """A call that makes an action of this kind, or with *pushes* a push."""
    if not isinstance(node, ast.Call):
        return False
    name = (_dotted(node.func) or [""])[-1]
    given = [*node.args[:1], *(kw.value for kw in node.keywords if kw.arg == "name")] if name in _WRITERS else [
        kw.value for kw in node.keywords if kw.arg == "launch_configurations"]
    return name == "ResetLaunchConfigurations" or pushes and bool(re.fullmatch("Push(Ros|ROS)Namespace", name)) or any(
        _literal(one) == "ros_namespace" for value in given for one in ast.walk(value))


def _beside_setters(visitor: LaunchFileVisitor, tree: ast.Module) -> None:
    """Warn of a name that two nodes may share because an action of an unread list sets the namespace of the later one.

    _InRunOrder writes out the lists of which it knows the order. In the others such an action stays in a call like
    `actions.append(...)`, and nothing shows which nodes it is for.
    """
    setters = []  # (line, the namespace it sets or None)
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call) or getattr(call.func, "attr", "") not in _InRunOrder.ADDS:
            continue
        for one in [one for given in call.args for one in getattr(given, "elts", [given])]:
            if isinstance(one, ast.Call) and (_dotted(one.func) or [""])[-1] == "SetLaunchConfiguration":
                name, value = (_literal(one.args[at] if at < len(one.args) else visitor._get_keyword_value(one, key))
                               for at, key in enumerate(("name", "value")))
                setters += [(one.lineno, value)] if name == "ros_namespace" else []
    if not setters:
        return
    reported = {issue.line for issue in visitor.issues if issue.message.startswith("Duplicate node name")}
    by_name: dict = {}
    for index, (name, call, written, conds) in enumerate(visitor.written):
        namespace = visitor._get_keyword_value(call, "namespace")
        own = "" if namespace is None else _literal(namespace)
        absolute = own is not None and own.startswith("/")
        places = {own} | ({None if None in (own, value) else f"{value}/{own}" for line, value in setters
                           if line <= call.lineno} if not absolute else set())
        places |= {written} if written else set()  # with what is pushed around it
        places = {None if place is None else "/".join(filter(None, place.split("/"))) for place in places}
        for earlier, others, its_conds, its_own in by_name.get(name, ()):
            if its_own != own and (None in places | others or places & others) and call.lineno not in reported and not (
                    visitor._conditions_mutually_exclusive(its_conds, conds)):
                visitor._add_duplicate(name, own or "", index, earlier, "warning", _APART)
                reported.add(call.lineno)
        by_name.setdefault(name, []).append((index, places, conds, own))


def _compare_by_place(visitor: LaunchFileVisitor, tree: ast.Module) -> None:
    """Decide the duplicates among nodes in variables and functions; check_duplicates() decides the rest."""
    written = {name for name, *_ in visitor.written}
    twice = len(written) < len(visitor.written)
    if not twice and not (written and _calls_again(tree)):
        return
    visitor.paths = _Meetings(tree, visitor.names, [call for _, call, *_ in visitor.written])
    try:
        places = _PlaceVisitor(visitor, tree)
    except RecursionError:
        return  # every node keeps the place it is written in
    visitor._restarts = places._restarts  # it also knows the action when a variable holds it
    if twice:
        places.compare(visitor)
    places.compare_calls(visitor, tree)


def _calls_again(tree: ast.Module) -> bool:
    """A function of the file that ends with a `return` is called in two places."""
    names = {one.name for one in tree.body if isinstance(one, ast.FunctionDef) and isinstance(one.body[-1], ast.Return)}
    names -= set(_ENTRY_NAMES)
    called = [one.func.id for one in ast.walk(tree) if isinstance(one, ast.Call) and isinstance(one.func, ast.Name)
              and one.func.id in names] if names else []
    return len(set(called)) < len(called)


# ------------------------------------------------- the paths of a function

_WAYS = tuple(getattr(ast, name) for name in ("Try", "TryStar", "Match", "IfExp", "BoolOp", "Subscript")
              if hasattr(ast, name))
_GROW = ("append", "add_action", "insert", "add", "appendleft", "extend", "update")
_SPREAD = ("extend", "update")  # those of them that take the elements out of a list
_SHRINK = ("pop", "remove", "popitem", "discard", "popleft")
_COPYING = frozenset(("list", "tuple", "set", "dict", "sorted", "reversed", "iter", "enumerate", "zip", "filter",
                      "copy", "values", "items", "keys", "get"))
_READING = frozenset(("print", "len", "str", "repr", "bool", "isinstance", "type", "id", "range",
                      "sort", "reverse", "index", "count", "suppress"))
_OPPOSITE = {ast.NotEq: ast.Eq, ast.IsNot: ast.Is, ast.NotIn: ast.In}
_OUT, _RESULT = "$out", "$result"  # stand beside the names of variables
_NOTHING: frozenset = frozenset()
_MOST_STATES = 200   # at one place of a function
_MOST_STEPS = 30000  # statements and expressions that are read in one file
_MOST_PAIRS = 8      # earlier nodes that are looked at one by one, to name the first that a node meets


class _TooMany(Exception):
    """The paths of a function are not followed to their end."""


def _variable(node: ast.AST) -> str:
    """The name of a variable or of an attribute of one, '' for anything else."""
    return ".".join(_dotted(node) or ())


def _targets(target: Any) -> set:
    """The variables that an assignment to *target* binds or changes."""
    if isinstance(target, (ast.Tuple, ast.List)):
        return set().union(*map(_targets, target.elts))
    while isinstance(target, (ast.Subscript, ast.Starred)):
        target = target.value
    return {_variable(target)} - {""}


def _question(test: Any) -> tuple:
    """(text of a condition, whether it is meant as written): `x != 1` asks for `x == 1` and means the opposite."""
    meant = True
    while isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        test, meant = test.operand, not meant
    if isinstance(test, ast.Compare) and len(test.ops) == 1 and type(test.ops[0]) in _OPPOSITE:
        test = ast.Compare(test.left, [_OPPOSITE[type(test.ops[0])]()], test.comparators)
        meant = not meant
    return ast.dump(test), meant


def _turns(loop: Any) -> Optional[int]:
    """How often a `for` loop turns when that is written down; 3 stands for more."""
    given = getattr(loop, "iter", None)
    if isinstance(given, (ast.List, ast.Tuple)) and not any(isinstance(one, ast.Starred) for one in given.elts):
        return min(len(given.elts), 3)
    if isinstance(given, ast.Call) and _dotted(given.func) == ["range"] and len(given.args) == 1:
        count = getattr(given.args[0], "value", None)
        return max(0, min(count, 3)) if isinstance(count, int) else None
    return None


def _joined(*parts: dict) -> dict:
    """The exits of several blocks as those of one, see _Paths._block()."""
    found: dict = {}
    for exits in parts:
        for way, states in exits.items():
            found.setdefault(way, set()).update(states)
    return found


class _Function:
    """What does not depend on the nodes that _Paths follows through the body of a def, or of the module."""

    def __init__(self, scope: ast.AST, names: ImportNames, classes: dict):
        self.scope = scope
        self.names = names
        self.classes = classes        # name -> the class of the file
        self.uses: dict = {}          # variable -> where it is named
        self.shared: set = set()      # variables that other functions see
        self.asked: dict = {}         # text of a condition, or of the subject of a match -> how often it is asked for
        self._parent: dict = {}       # id(node) -> the node around it
        self._feeds: dict = {}        # variable, or id(call) -> the variables that get its value, or a list with it
        self._bound: dict = {}        # variable -> how often it gets a value; more than once in a loop
        self._emptied: set = set()    # variables of which elements are taken out or replaced
        self._chosen: dict = {}       # see chosen(), for a variable
        self._returned: list = []     # the variables that each `return` of a value names, in a function called once
        self._once = getattr(scope, "name", "") in _ENTRY_NAMES
        self._fails: dict = {}
        self._jumps: dict = {}
        stack = [(one, False) for one in ast.iter_child_nodes(scope)]
        while stack:
            node, loop = stack.pop()
            if isinstance(node, _SCOPES):
                self.shared.update(one.id for one in ast.walk(node) if isinstance(one, ast.Name))
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self._bound[node.name] = self._bound.get(node.name, 0) + 1
                continue
            loop = loop or isinstance(node, _LOOPS)
            self._look_at(node, loop)
            for child in ast.iter_child_nodes(node):
                if not isinstance(child, (ast.Constant, ast.expr_context)):  # half of all, and nothing to note
                    self._parent[id(child)] = node
                    stack.append((child, loop))

    def _look_at(self, node: Any, loop: bool) -> None:
        text = None
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            self.shared.update(node.names)
        elif isinstance(node, (ast.Name, ast.Attribute)):
            name = _variable(node)
            self.uses.setdefault(name, []).append(node)
            if not isinstance(node.ctx, ast.Load):
                self._bound[name] = self._bound.get(name, 0) + 1 + loop
            elif isinstance(node, ast.Attribute) and node.attr in ("clear", *_SHRINK):
                self._emptied.add(_variable(node.value))
        elif isinstance(node, ast.Subscript) and not isinstance(node.ctx, ast.Load):
            self._emptied.add(_variable(node.value))
        elif isinstance(node, ast.Return) and node.value is not None and self._once:
            self._returned.append({_variable(one) for one in ast.walk(node.value)
                                   if isinstance(one, (ast.Name, ast.Attribute))})
        elif isinstance(node, (ast.If, ast.IfExp)):
            text = _question(node.test)[0]
        elif type(node).__name__ == "Match":
            text = ast.dump(node.subject)
        if text is not None:
            self.asked[text] = self.asked.get(text, 0) + 1

    def _feed(self, node: Any, source: Any) -> None:
        """Note which variables get *node*, or something that holds it."""
        found = self._feeds[source]
        if not isinstance(getattr(node, "ctx", None), (ast.Store, ast.Del)):
            for around, child in self.around(node):
                if isinstance(around, ast.Call) and isinstance(around.func, ast.Attribute) and child is not around.func:
                    found.add(_variable(around.func.value))
                elif isinstance(around, ast.NamedExpr):
                    found.add(around.target.id)
                elif isinstance(around, (ast.comprehension, ast.For, ast.AsyncFor)) and child is around.iter:
                    found |= _targets(around.target)
                elif isinstance(around, ast.withitem) and around.optional_vars is not None:
                    found |= _targets(around.optional_vars)
                elif isinstance(around, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                    for target in around.targets if isinstance(around, ast.Assign) else [around.target]:
                        found |= _targets(target)
                if isinstance(around, ast.stmt):
                    break
            found.discard("")

    def reached(self, calls: list) -> set:
        """The variables that may come to hold one of *calls*."""
        found: set = set()
        waiting: list = [(id(call), [call]) for call in calls]
        while waiting:
            source, uses = waiting.pop()
            if source not in self._feeds:
                self._feeds[source] = set()
                for use in uses:
                    self._feed(use, source)
            more = self._feeds[source] - found
            found |= more
            waiting.extend((name, self.uses.get(name, ())) for name in more)
        return found

    def replaced(self, call: ast.Call) -> bool:
        """A variable that holds *call* gets another value too, or it is a list that something is taken out of."""
        return any(self._bound.get(name, 0) > 1 or name in self._emptied for name in self.reached([call]))

    def chosen(self, call: ast.Call) -> bool:
        """A variable that holds *call* is used in a branch, or not returned everywhere, so a path may leave it out."""
        names = self.reached([call])
        returned = [names.isdisjoint(found) for found in self._returned]
        if True in returned and False in returned:
            return True
        for name in names:
            if name not in self._chosen:
                self._chosen[name] = any(self.inside(use, _WAYS) for use in self.uses.get(name, ())
                                         if isinstance(use.ctx, ast.Load))
        return any(self._chosen[name] for name in names)

    def inside(self, node: ast.AST, kinds: tuple) -> bool:
        return any(isinstance(around, kinds) for around, _ in self.around(node))

    def around(self, node: ast.AST) -> Iterator[tuple]:
        """(node around, the child of it that leads to *node*), from the inside out."""
        above = self._parent.get(id(node))
        while above is not None:
            yield above, node
            node, above = above, self._parent.get(id(above))

    def jumps(self, node: ast.AST) -> bool:
        """A statement that may leave the block it stands in, by more than an exception out of an expression."""
        if id(node) not in self._jumps:
            self._jumps[id(node)] = isinstance(node, (ast.Return, ast.Raise, ast.Break, ast.Continue)) or (
                not isinstance(node, (ast.expr, *_SCOPES)) and any(map(self.jumps, ast.iter_child_nodes(node))))
        return self._jumps[id(node)]

    def fails(self, node: ast.AST) -> bool:
        """It, or something in it, may raise an exception, see fails_itself()."""
        if id(node) not in self._fails:
            parts: list = list(ast.iter_child_nodes(node))
            if isinstance(node, ast.Call) and not self.fails_itself(node):  # the lookup of append in nodes.append()
                looked_up = () if self.names.known(node) else ast.iter_child_nodes(node.func)
                parts = [*looked_up, *node.args, *node.keywords]
            self._fails[id(node)] = not isinstance(node, _SCOPES) and (
                self.fails_itself(node) or any(map(self.fails, parts)))
        return self._fails[id(node)]

    def fails_itself(self, node: ast.AST) -> bool:
        """An import, and what looks something up or calls something that is not read.

        A constructor of launch and the methods of a list are left out: nobody
        writes an exception handler for them.
        """
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", "") or getattr(node.func, "id", "")
            return not (name in _READING or name in _COPYING or self.names.known(node)
                        or isinstance(node.func, ast.Attribute) and name in ("clear", *_GROW))
        if isinstance(node, ast.BinOp):
            return isinstance(node.op, (ast.Div, ast.FloorDiv, ast.Mod))
        return (isinstance(node, (ast.Import, ast.ImportFrom, ast.Raise, ast.Assert, ast.Await))
                or isinstance(node, (ast.Attribute, ast.Subscript)) and isinstance(node.ctx, ast.Load))

    def steady(self, test: ast.AST) -> bool:
        """It is the same each time the function asks for it, and it is asked for more than once."""
        return self.asked.get(_question(test)[0], 0) > 1 and all(
            isinstance(one, (ast.Constant, ast.Compare, ast.BoolOp, ast.UnaryOp, ast.expr_context, ast.cmpop,
                             ast.boolop, ast.unaryop))
            or isinstance(one, (ast.Name, ast.Attribute)) and self._bound.get(_variable(one), 0) < 2
            and _variable(one) not in self.shared for one in ast.walk(test))

    def is_builtin(self, name: str) -> bool:
        return not self.names.bound(name) and isinstance(getattr(builtins, name, None), type)


class _Paths:
    """Which nodes of one function are started together, over the paths that Python may take through it.

    The nodes are on two sides, 0 and 1. Nothing is run: it is worked out
    which variables and lists hold a node of which side after each statement,
    once for each way that leads there with another result. These ways are the
    arms of a branch, the statement of a `try` that fails and the handlers
    that may take the exception, `else` and `finally`, and no, one or more
    turns of a loop. What is not modelled keeps a node: a call that is not
    read is taken to pass on what it is given.

    A state is a set of (key, what is held there). A key is the name of a
    variable, (list, place in it) for a list, dict, group or description, _OUT
    for what other code has got, or "?" and a condition that this path has
    answered. Held are ("node", side, copy) and ("list", where it is made, copy).
    """

    def __init__(self, function: _Function, sides: tuple, spend: Any, any_call: bool = False):
        self._function = function
        self._side = {id(call): side for side, calls in enumerate(sides) for call in calls}
        self._spend = spend
        self._any_call = any_call   # a constructor of launch may fail too
        self._handled: list = []    # the exceptions of the handlers around
        calls = [call for side in sides for call in side]
        reached = function.reached(calls)
        self._marked: set = set()   # id() of the code around these nodes and around the variables that may hold them
        for one in [*calls, *(use for name in reached for use in function.uses.get(name, ()))]:
            if id(one) not in self._marked:
                self._marked.add(id(one))
                for around, _ in function.around(one):
                    if id(around) in self._marked:
                        break
                    self._marked.add(id(around))
        self._shared = {name for name in reached if name in function.shared or "." in name
                        or isinstance(function.scope, ast.Module)}

    def outcomes(self) -> set:
        """{the (side, copy) that are started}, one member for each result of a path that ends well."""
        exits = self._block(getattr(self._function.scope, "body"), {_NOTHING})
        found = set()
        for state in exits["next"] | exits.get("return", set()):
            store = dict(state)
            held = _NOTHING.union(*(store.get(key, _NOTHING) for key in (_OUT, _RESULT, *self._shared)))
            found.add(frozenset(one[1:] for one in self._within(held, store) if one[0] == "node"))
        return found

    # ------------------------------------------------------ what is held where

    @staticmethod
    def _within(held: frozenset, store: dict) -> set:
        """*held* and all that is in its lists."""
        places: dict = {}
        for key, inside in store.items():
            places.setdefault(key[0], []).append(inside)
        found: set = set()
        waiting = list(held)
        while waiting:
            one = waiting.pop()
            if one not in found:
                found.add(one)
                waiting.extend(inner for inside in places.get(one, ()) for inner in inside)
        return found

    @staticmethod
    def _elements(held: frozenset, store: dict) -> frozenset:
        """*held* with its lists taken apart, one level deep."""
        return frozenset(one for one in held if one[0] != "list").union(
            *(inside for key, inside in store.items() if key[0] in held))

    @staticmethod
    def _list(site: ast.AST, held: frozenset, store: dict, places: Optional[dict] = None) -> tuple:
        """(the list that is made at *site*, the store with it). A site has two at most, so that a loop ends."""
        made = ("list", id(site), 1)
        if any(made in inside for inside in (held, *store.values())):
            made = ("list", id(site), 2)
        if not any(made in inside for inside in store.values()):
            store = {key: inside for key, inside in store.items() if key[0] != made}
        for place, inside in {None: held, **(places or {})}.items():
            if inside:
                store = {**store, (made, place): store.get((made, place), _NOTHING) | inside}
        return frozenset((made,)), store

    def _frozen(self, store: dict) -> frozenset:
        """The state of *store*, without the lists that nothing holds any more."""
        self._spend()
        held = self._within(_NOTHING.union(*(inside for key, inside in store.items() if isinstance(key, str))), store)
        return frozenset((key, inside) for key, inside in store.items() if isinstance(key, str) or key[0] in held)

    @staticmethod
    def _put(store: dict, name: str, held: frozenset) -> dict:
        store = {key: inside for key, inside in store.items() if key != name}
        return {**store, name: held} if held else store

    @staticmethod
    def _add(store: dict, to: frozenset, held: frozenset, place: Optional[str] = None) -> dict:
        """Put *held* into the lists among *to*. Without one, code that is not read has got it."""
        keys: list = [(one, place) for one in to if one[0] == "list"] or [_OUT]
        return {**store, **{key: store.get(key, _NOTHING) | held for key in keys}} if held else store

    def _take_out(self, on: frozenset, store: dict, place: Optional[str] = None) -> list:
        """[(element, store without it)] for pop(), remove() and del: which one goes is not said, and maybe none.

        Except for one that is stored under the key *place*.
        """
        if place is not None and any(key[1] == place for key in store if key[0] in on):
            return [(inside, {key: one for key, one in store.items() if key[0] not in on or key[1] != place})
                    for inside in [_NOTHING.union(*(store.get((one, place), _NOTHING) for one in on))]]
        return [(_NOTHING, store), *(
            (frozenset((one,)), {key: inside - {one} if key[0] in on else inside for key, inside in store.items()})
            for one in self._elements(on, store))]

    # ------------------------------------------------------ expressions

    def _fail(self, exits: dict, store: dict) -> None:
        exits.setdefault(("raise", None), set()).add(self._frozen(store))

    @staticmethod
    def _distinct(ways: list) -> list:
        if len(ways) < 2:
            return ways
        found = {(held, frozenset(store.items())): (held, store) for held, store in ways}
        if len(found) > _MOST_STATES:
            raise _TooMany
        return list(found.values())

    def _read(self, node: Any, store: dict, exits: dict) -> list:
        """[(what the value of *node* holds, the store after it)] for each result; adds to *exits* if it may fail."""
        self._spend()
        if node is None or id(node) not in self._marked:
            if node is not None and self._function.fails(node):
                self._fail(exits, store)
            return [(_NOTHING, store)]
        read = getattr(self, "_read_" + type(node).__name__, self._read_other)
        return self._distinct(read(node, store, exits))

    def _read_all(self, nodes: Any, store: dict, exits: dict) -> list:
        """[(what *nodes* hold together, store)]"""
        ways = [(_NOTHING, store)]
        for node in nodes:
            ways = self._distinct([(before | held, after) for before, store in ways
                                   for held, after in self._read(node, store, exits)])
        return ways

    def _read_other(self, node: Any, store: dict, exits: dict) -> list:
        ways = self._read_all(ast.iter_child_nodes(node), store, exits)
        if self._function.fails_itself(node):
            for _, after in ways:
                self._fail(exits, after)
        nothing = isinstance(node, (ast.Compare, ast.UnaryOp, ast.JoinedStr))
        return [(_NOTHING if nothing else held, after) for held, after in ways]

    def _read_Name(self, node: Any, store: dict, exits: dict) -> list:
        return [(store.get(node.id, _NOTHING), store)]

    def _read_Attribute(self, node: Any, store: dict, exits: dict) -> list:
        self._fail(exits, store)
        name = _variable(node)
        return [(store[name], store)] if name in store else self._read(node.value, store, exits)

    def _read_Subscript(self, node: Any, store: dict, exits: dict) -> list:
        """One element: that of the key where it is written, else each of them may be meant."""
        found = []
        place = _literal(node.slice)
        for held, before in self._read(node.value, store, exits):
            for _, after in self._read(node.slice, before, exits):
                self._fail(exits, after)
                each = self._stored(held, place, after) or [_NOTHING]
                found += [(one, after) for one in ([held] if isinstance(node.slice, ast.Slice) else each)]
        return found

    @staticmethod
    def _stored(held: frozenset, place: Optional[str], store: dict) -> list:
        """What the key *place* of these tables may stand for, or any key when the file does not show it."""
        return [frozenset((one,)) for one in _NOTHING.union(*(
            values for key, values in store.items() if key[0] in held and (place is None or key[1] in (None, place))))]

    def _read_List(self, node: Any, store: dict, exits: dict) -> list:
        return [self._list(node, held, after) for held, after in self._read_all(node.elts, store, exits)]

    _read_Tuple = _read_Set = _read_List

    def _read_Starred(self, node: Any, store: dict, exits: dict) -> list:
        return [(self._elements(held, after), after) for held, after in self._read(node.value, store, exits)]

    def _read_Dict(self, node: Any, store: dict, exits: dict) -> list:
        ways: list = [({}, store)]
        for key, value in zip(node.keys, node.values):
            place = _literal(key)
            read = [(places, held if key is not None else self._elements(held, after), after)
                    for places, before in ways for held, after in self._read(value, before, exits)]
            ways = [({**places, place: held | (places.get(None, _NOTHING) if place is None else _NOTHING)}, after)
                    for places, held, after in read]
            if len(ways) > _MOST_STATES:
                raise _TooMany
        return [self._list(node, _NOTHING, after, places) for places, after in ways]

    def _read_BinOp(self, node: Any, store: dict, exits: dict) -> list:
        return [self._list(node, self._elements(held, after), after)
                for held, after in self._read_other(node, store, exits)]

    def _read_BoolOp(self, node: Any, store: dict, exits: dict) -> list:
        early, late = self._read_parts(node, store, exits)
        return early + late

    def _read_parts(self, node: Any, store: dict, exits: dict) -> tuple:
        """(_read() for the values that end `and` or `or` early, _read() for its last value)."""
        ends = isinstance(node.op, ast.Or)  # the truth with which it ends early
        early: list = []
        waiting = [(_NOTHING, store)]
        for value in node.values[:-1]:
            there, waiting = waiting, []
            for _, before in there:
                if isinstance(value, ast.BoolOp) and type(value.op) is not type(node.op):
                    decided, ways = self._read_parts(value, before, exits)
                    waiting += decided  # `flag and node` in `flag and node or other`: it is false when it ends early
                else:
                    ways = self._read(value, before, exits)
                # A node is true; for anything else either may be.
                early += [(held if ends else _NOTHING, after) for held, after in ways
                          if ends or not self._is_node(held)]
                waiting += [way for way in ways if not ends or not self._is_node(way[0])]
            waiting = self._distinct(waiting)
        return early, [way for _, before in waiting for way in self._read(node.values[-1], before, exits)]

    @staticmethod
    def _is_node(held: frozenset) -> bool:
        return bool(held) and all(one[0] == "node" for one in held)

    def _read_IfExp(self, node: Any, store: dict, exits: dict) -> list:
        return [way for _, before in self._read(node.test, store, exits)
                for taken, after in self._answers(node.test, before)
                for way in self._read(node.body if taken else node.orelse, after, exits)]

    def _answers(self, test: ast.AST, store: dict) -> list:
        """[(whether *test* holds, the store that knows it)], one of them when the path has answered it before."""
        if isinstance(test, ast.Constant):
            return [(bool(test.value), store)]
        if not self._function.steady(test):
            return [(True, store), (False, store)]
        text, meant = _question(test)
        return [(true == meant, self._put(store, "?" + text, frozenset((("known", true),)))) for true in (True, False)
                if ("known", not true) not in store.get("?" + text, _NOTHING)]

    def _read_NamedExpr(self, node: Any, store: dict, exits: dict) -> list:
        return [(held, self._put(after, node.target.id, held))
                for held, after in self._made(node.value, store, exits)]

    def _read_ListComp(self, node: Any, store: dict, exits: dict) -> list:
        """What it holds after one turn and after two; only one of them where the number of turns is written down."""
        targets = set().union(*(_targets(one.target) for one in node.generators))
        value = node.value if isinstance(node, ast.DictComp) else node.elt
        so_far = f"in {id(node)}"  # what the first turn has left, among the variables until it ends
        ways = [(_NOTHING, store)]
        turns: Optional[int] = 1
        for one in node.generators:
            ways = [(_NOTHING, self._bind(one.target, self._elements(held, after), after))
                    for _, before in ways for held, after in self._read(one.iter, before, exits)]
            ways = [way for _, before in ways for way in self._read_all(one.ifs, before, exits)]
            count = None if one.ifs else _turns(one)
            turns = None if turns is None or count is None else turns * count
        ways = self._distinct([(held, self._put(after, so_far, held))
                               for _, before in ways for held, after in self._read(value, before, exits)])
        if id(value) in self._marked and (turns is None or turns > 1):
            again = [(before.get(so_far, _NOTHING) | held, after)
                     for _, before in ways for held, after in self._read(value, before, exits)]
            ways = again if turns else ways + again
        left = {*targets, so_far}
        kept = {name: store[name] for name in targets if name in store}  # the names are its own
        return [self._list(node, held, {**{key: one for key, one in after.items() if key not in left}, **kept})
                for held, after in ways]

    _read_SetComp = _read_DictComp = _read_GeneratorExp = _read_ListComp

    def _read_Lambda(self, node: Any, store: dict, exits: dict) -> list:
        return self._read(node.body, store, {})  # it gives launch the actions of an event handler

    def _read_Yield(self, node: Any, store: dict, exits: dict) -> list:
        return [(_NOTHING, self._add(after, _NOTHING, held)) for held, after in self._read(node.value, store, exits)]

    _read_YieldFrom = _read_Yield

    def _read_Call(self, node: ast.Call, store: dict, exits: dict) -> list:
        launch = self._function.names.known(node)
        name = getattr(node.func, "attr", "") or getattr(node.func, "id", "")
        receiver = None if launch else getattr(node.func, "value", None)
        # An event handler watches its target and does not start it.
        given = [*node.args, *(kw.value for kw in node.keywords
                               if not (launch and (kw.arg or "").startswith("target")))]
        found = []
        for on, before in self._read(receiver, store, exits):
            for held, after in self._read_all(given, before, exits):
                if self._function.fails_itself(node) or self._any_call and launch:
                    self._fail(exits, after)
                found += self._called(node, name, launch, on if receiver is not None else None, held, after)
        return found

    def _called(self, node: ast.Call, name: str, launch: bool, on: Any, held: frozenset, store: dict) -> list:
        """[(the value of the call, the store after it)] for a call on *on*, None for a function, with *held* given."""
        if id(node) in self._side:
            made = ("node", self._side[id(node)], 1)
            if any(made in inside for inside in store.values()):
                made = ("node", made[1], 2)  # beside another one, or that of the turn of a loop before
            return [(frozenset((made,)), store)]
        if launch:  # a description copies the list that it is given, a group keeps it
            return [self._list(node, self._elements(held, store) if name == "LaunchDescription" else held, store)]
        if on is not None and name in _GROW:
            return [(_NOTHING, self._add(store, on, self._elements(held, store) if name in _SPREAD else held))]
        if on is not None and name == "clear":
            return [(_NOTHING, {key: inside for key, inside in store.items() if len(on) > 1 or key[0] not in on})]
        if on is not None and name in _SHRINK:
            return self._take_out(on, store, _literal(node.args[0]) if name == "pop" and node.args else None)
        if name in _READING:
            return [(_NOTHING, store)]
        if on is not None and name == "get" and node.args:
            place = _literal(node.args[0])
            inside = self._stored(on, place, store)
            return [(one, store) for one in inside + ([] if inside and place is not None else [held])]
        held |= on or _NOTHING
        return [self._list(node, self._elements(held, store) if name in _COPYING else held, store)]

    # ------------------------------------------------------ statements

    def _bind(self, target: Any, held: frozenset, store: dict) -> dict:
        if isinstance(target, (ast.Tuple, ast.List)):
            for one in target.elts:
                store = self._bind(one, self._elements(held, store), store)
            return store
        if isinstance(target, ast.Starred):
            made, store = self._list(target, held, store)
            return self._bind(target.value, made, store)
        return self._put(store, _variable(target), held)

    def _made(self, node: ast.AST, store: dict, exits: dict) -> list:
        """_read() for a variable: a list in which there is no node yet is a list too."""
        ways = self._read(node, store, exits)
        if id(node) in self._marked or isinstance(node, ast.Constant):
            return ways
        return [self._list(node, held, after) for held, after in ways]

    def _assigned(self, target: Any, held: frozenset, store: dict, exits: dict) -> list:
        """The stores after `target = value`."""
        if not isinstance(target, ast.Subscript):
            return [self._bind(target, held, store)]
        place = _literal(target.slice)
        found = []
        for on, after in self._read(target.value, store, exits):
            if place is not None:  # table['driver'] = node
                stores = [{key: inside for key, inside in after.items() if key[0] not in on or key[1] != place}]
            else:  # nodes[0] = node: which one it replaces is not said
                stores = [kept for _, kept in self._take_out(on, after)]
            found += [self._add(one, on, held, place) for one in stores]
        return found

    def _block(self, statements: list, states: set) -> dict:
        """{how the block is left: {state}}: "next", "return", "break", "continue" or ("raise", see _raised())."""
        exits: dict = {}
        for statement in statements:
            self._spend()
            if not states:
                break
            if id(statement) not in self._marked and not self._function.jumps(statement):
                if self._function.fails(statement):
                    exits.setdefault(("raise", None), set()).update(states)
                continue
            found = getattr(self, "_do_" + type(statement).__name__, self._do_other)(statement, states)
            states = found.pop("next", set())
            exits = _joined(exits, found)
            if len(states) > _MOST_STATES:
                raise _TooMany
        return _joined(exits, {"next": states})

    def _each(self, states: set, does: Any) -> dict:
        """The exits of a simple statement: *does*(store, exits) gives the stores after it."""
        exits: dict = {}
        after = {self._frozen(store) for state in states for store in does(dict(state), exits)}
        return _joined(exits, {"next": after})

    def _do_other(self, node: Any, states: set) -> dict:
        found = self._each(states, lambda store, exits: [after for _, after in self._read_all(
            [one for one in ast.iter_child_nodes(node) if isinstance(one, ast.expr)], store, exits)])
        return _joined(found, {("raise", None): states}) if self._function.fails_itself(node) else found

    def _do_Expr(self, node: ast.Expr, states: set) -> dict:
        value = node.value
        # What a call is given stays with it when nothing takes its result.
        keeps = (isinstance(value, ast.Call) and id(value) not in self._side
                 and getattr(value.func, "attr", "") not in _SHRINK and not self._function.names.known(value))
        return self._each(states, lambda store, exits: [
            self._add(after, _NOTHING, held) if keeps else after for held, after in self._read(value, store, exits)])

    def _do_Assign(self, node: Any, states: set) -> dict:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        value = node.value
        if value is None:
            return {"next": states}
        if (len(targets) == 1 and isinstance(targets[0], ast.Tuple) and isinstance(value, ast.Tuple)
                and len(targets[0].elts) == len(value.elts)
                and not any(isinstance(one, ast.Starred) for one in [*targets[0].elts, *value.elts])):
            pairs = [([one], given) for one, given in zip(targets[0].elts, value.elts)]  # a, b = first, second
        else:
            pairs = [(targets, value)]

        def does(store: dict, exits: dict) -> list:
            ways: list = [((), store)]
            for _, one in pairs:
                ways = [((*before, held), after) for before, there in ways
                        for held, after in self._made(one, there, exits)]
            stores = []
            for parts, after in ways:
                found = [after]
                for (names, _), held in zip(pairs, parts):
                    for name in names:
                        found = [last for there in found for last in self._assigned(name, held, there, exits)]
                stores += found
            return stores
        return self._each(states, does)

    _do_AnnAssign = _do_Assign

    def _do_AugAssign(self, node: ast.AugAssign, states: set) -> dict:
        name = _variable(node.target)

        def does(store: dict, exits: dict) -> list:
            return [self._add(after, after.get(name, _NOTHING), self._elements(held, after))
                    for held, after in self._read(node.value, store, exits)]
        return self._each(states, does)

    def _do_Delete(self, node: ast.Delete, states: set) -> dict:
        def does(store: dict, exits: dict) -> list:
            stores = [store]
            for target in node.targets:
                if isinstance(target, ast.Subscript):
                    stores = [after for one in stores for on, before in self._read(target.value, one, exits)
                              for _, after in self._take_out(on, before, _literal(target.slice))]
                else:
                    stores = [self._put(one, _variable(target), _NOTHING) for one in stores]
            return stores
        return self._each(states, does)

    def _do_Return(self, node: ast.Return, states: set) -> dict:
        found = self._each(states, lambda store, exits: [
            self._put(after, _RESULT, held) for held, after in self._read(node.value, store, exits)])
        found["return"] = found.pop("next")
        return found

    def _do_Raise(self, node: ast.Raise, states: set) -> dict:
        if node.exc is None:
            return {("raise", self._handled[-1] if self._handled else None): states}
        given = node.exc.args if isinstance(node.exc, ast.Call) else []
        exits = {("raise", self._raised(node.exc)): states}
        return _joined(exits, {("raise", None): states}) if any(map(self._function.fails, given)) else exits

    def _do_Break(self, node: ast.stmt, states: set) -> dict:
        return {type(node).__name__.lower(): states}

    _do_Continue = _do_Break

    def _do_If(self, node: ast.If, states: set) -> dict:
        exits: dict = {}
        sides: dict = {True: set(), False: set()}
        for state in states:
            for _, store in self._read(node.test, dict(state), exits):
                for taken, after in self._answers(node.test, store):
                    sides[taken].add(self._frozen(after))
        return _joined(exits, self._block(node.body, sides[True]), self._block(node.orelse, sides[False]))

    def _do_For(self, node: Any, states: set) -> dict:
        turns = _turns(node)
        endless = isinstance(node, ast.While) and _is_truthy_literal(node.test)
        items = f"for {id(node)}"  # what the loop goes through, among the variables until it ends
        exits = self._each(states, lambda store, exits: [
            self._put(after, items, held) for held, after in self._read(getattr(node, "iter", None), store, exits)])

        def turn(store: dict, exits: dict) -> list:
            if isinstance(node, ast.While):
                return [after for _, after in self._read(node.test, store, exits)]
            return [self._bind(node.target, self._elements(store.get(items, _NOTHING), store), store)]
        before, seen, ended = exits.pop("next"), set(), set()  # type: set, set, set
        count = 0
        while before and count != turns:
            ended |= before if turns is None and not endless else set()
            seen |= before
            begun = self._each(before, turn)
            left = self._block(node.body, begun.pop("next"))
            before = left.pop("next") | left.pop("continue", set())
            before = before - seen if turns is None else before
            exits = _joined(exits, begun, left)
            count += 1
        ended |= before
        broken = exits.pop("break", set())
        exits = _joined(exits, self._block(node.orelse, ended), {"next": broken})
        return {way: {self._frozen(self._put(dict(state), items, _NOTHING)) for state in there}
                for way, there in exits.items()}

    _do_AsyncFor = _do_While = _do_For

    def _do_With(self, node: Any, states: set) -> dict:
        def does(store: dict, exits: dict) -> list:
            stores = [store]
            for item in node.items:
                stores = [self._bind(item.optional_vars, held, after) if item.optional_vars is not None else after
                          for one in stores for held, after in self._read(item.context_expr, one, exits)]
            return stores
        begun = self._each(states, does)
        left = self._block(node.body, begun.pop("next"))
        for item in node.items:
            if _names_suppress(item.context_expr):
                handler = ast.ExceptHandler(ast.Tuple(getattr(item.context_expr, "args", []), ast.Load()), None, [])
                failed = {way: left.pop(way) for way in list(left) if way[0] == "raise"}
                left = _joined(left, *(self._take_one([handler], way[1], there) for way, there in failed.items()))
        return _joined(begun, left)

    _do_AsyncWith = _do_With

    def _do_Match(self, node: Any, states: set) -> dict:
        """One case at most. A subject that stays the same is matched the same way when it is asked for again."""
        exits = self._do_other(node, states)
        waiting = exits.pop("next")
        for case in node.cases:
            steady = case.guard is None and self._function.steady(node.subject)
            known = f"?{ast.dump(node.subject)} {ast.dump(case.pattern)}" if steady else ""
            taken: dict = {True: set(), False: set()}
            for state in waiting:
                for true in (True, False):
                    if (true or not _always_matches(case)) and (known, frozenset((("known", not true),))) not in state:
                        answer = self._put(dict(state), known, frozenset((("known", true),))) if known else dict(state)
                        taken[true].add(self._frozen(answer))
            guarded = self._each(taken[True], lambda store, exits: [
                after for _, after in self._read(case.guard, store, exits)])
            matched = guarded.pop("next")
            waiting = taken[False] | (matched if case.guard is not None else set())
            exits = _joined(exits, guarded, self._block(case.body, matched))
        return _joined(exits, {"next": waiting})

    # ------------------------------------------------------ exceptions

    def _do_Try(self, node: Any, states: set) -> dict:
        exits = self._block(node.body, states)
        failed = {way: exits.pop(way) for way in list(exits) if way[0] == "raise"}
        exits = _joined(exits, self._block(node.orelse, exits.pop("next")))
        takes = self._take_group if type(node).__name__ == "TryStar" else self._take_one
        exits = _joined(exits, *(takes(node.handlers, way[1], there) for way, there in failed.items()))
        if not node.finalbody:
            return exits
        found: dict = {}
        for way, there in exits.items():
            left = self._block(node.finalbody, there)
            found = _joined(found, {way: left.pop("next")}, left)  # after it, what was under way goes on
        return found

    _do_TryStar = _do_Try

    def _handle(self, handler: Any, error: Any, states: set) -> dict:
        self._handled.append(error)
        exits = self._block(handler.body, states)
        self._handled.pop()
        return exits

    def _take_one(self, handlers: list, error: Any, states: set) -> dict:
        """The first handler that fits takes the exception."""
        exits: dict = {}
        for handler in handlers:
            caught = self._catches(handler.type, error)
            if caught is not False:
                exits = _joined(exits, self._handle(handler, error, states))
            if caught:
                return exits
        return _joined(exits, {("raise", error): states})

    def _take_group(self, handlers: list, error: Any, states: set) -> dict:
        """except*: each handler takes its part of a group, so more than one of them may run."""
        # (the errors of the group that no handler has taken, None for any; a handler has raised one) -> states
        ways: dict = {((error,) if isinstance(error, str) else error, False): states}
        for handler in handlers:
            after: dict = {}
            for (left, again), there in ways.items():
                caught = {one: self._catches(handler.type, one) for one in ((None,) if left is None else left)}
                if any(one is not False for one in caught.values()):
                    done = self._handle(handler, None, there)
                    rests: list = [()] if left is None else [tuple(one for one in left if caught[one] is not True)]
                    rests += [None] if left is None and not caught[None] else []
                    for rest in rests:
                        after = _joined(after, {(rest, again): done["next"], (rest, True): set().union(
                            *(more for way, more in done.items() if way != "next"))})
                if True not in caught.values():
                    after = _joined(after, {(left, again): there})
            ways = after
        return _joined(*({"next" if left == () and not again else ("raise", None): there}
                         for (left, again), there in ways.items()))

    def _catches(self, types: Any, error: Any) -> Optional[bool]:
        """Whether a handler of *types* takes *error*, see _raised(); None when the file does not say."""
        if isinstance(types, ast.Tuple):
            found = [self._catches(one, error) for one in types.elts]
            return True if True in found else None if None in found else False
        name = "BaseException" if types is None else _variable(types)
        if name in ("Exception", "BaseException"):
            return True
        return None if error is None else self._is_a(error if isinstance(error, str) else "ExceptionGroup", name)

    def _is_a(self, error: str, name: str) -> Optional[bool]:
        """Whether the exception class *error* is a *name*."""
        builtin, classes = self._function.is_builtin, self._function.classes
        if error == name:
            return True
        if builtin(error):
            return (issubclass(getattr(builtins, error), getattr(builtins, name)) if builtin(name)
                    else False if name in classes else None)
        if error not in classes:
            return None
        found = [self._is_a(_variable(base), name) for base in classes[error].bases]
        return True if True in found else None if None in found else False

    def _raised(self, node: Any) -> Any:
        """The class name of the exception that `raise` *node* raises, a tuple of them for a group; None: any."""
        name = _variable(node.func if isinstance(node, ast.Call) else node)
        if name == "ExceptionGroup" and self._function.is_builtin(name):
            found = tuple(self._raised(one) for one in getattr(node.args[-1], "elts", ())) if getattr(
                node, "args", None) else ()
            return tuple(dict.fromkeys(found)) if found and all(isinstance(one, str) for one in found) else None
        return name if self._function.is_builtin(name) or name in self._function.classes else None


class _Hands:
    """What the file gives a node to before launch gets it, as far as this check does not know what that does.

    A function of another module, a method or a dict may leave an action out,
    or put it into a group with a namespace or a condition of its own. Two
    nodes are certain to meet only when they went through the same hands.
    """

    def __init__(self, tree: ast.AST, names: ImportNames):
        self._names = names
        self._around: dict = {}     # id(node) -> the node around it
        self._loads: dict = {}      # (id(function or module), name) -> its uses there and in what stands in it
        self._functions: dict = {}  # name -> the defs of that name
        self._found: dict = {}      # id(node) or key of _loads -> what of() gives, while it is looked for: nothing
        self._plain: dict = {}      # id(def) -> see _hands_on()
        self._takers: dict = {}     # id(expression) -> itself, for each that takes one value out of a table
        self._tree = tree
        stack: list = [(tree, (id(tree),))]
        while stack:
            node, scopes = stack.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self._functions.setdefault(node.name, []).append(node)
                scopes += (id(node),)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                for scope in scopes:
                    self._loads.setdefault((scope, node.id), []).append(node)
            for child in ast.iter_child_nodes(node):
                if not isinstance(child, (ast.Constant, ast.expr_context)):
                    self._around[id(child)] = node
                    stack.append((child, scopes))

    def of(self, node: ast.AST) -> frozenset:
        """The calls that take it. Two nodes of which this is equal went through the same hands."""
        try:
            found = self._from(node)
        except RecursionError:
            return frozenset()
        if not any(one[0] == "call" for one in found):
            return frozenset()
        hands = frozenset(one for one in found if one[0] in ("call", "bound"))
        return hands | {("turn", id(node))} if any(one[0] == "turn" for one in found) else hands

    def picked(self, node: ast.AST) -> frozenset:
        """The dicts, tables and variables from which it may never be taken: _Paths does not follow all of them."""
        try:
            return frozenset(one for one in self._from(node) if one[0] == "held")
        except RecursionError:
            return frozenset()

    def one_of(self, first: ast.AST, second: ast.AST) -> bool:
        """They are two values of one dict or table, and another function than theirs takes one out of it."""
        values = {who: what for _, who, what in self.picked(first)}
        both = self.picked(second)
        return any(values.get(who, what) != what for _, who, what in both) and any(
            who in self._takers and self._scope(self._takers[who]) is not self._scope(second) for _, who, _ in both)

    def _from(self, node: ast.AST) -> frozenset:
        """{(kind, who takes it, id(what is taken))}: "call", "held", "bound" for one of the values
        of a variable, or "turn" for a loop that takes one a turn."""
        if id(node) in self._found:
            return self._found[id(node)]
        self._found[id(node)] = frozenset()
        found: set = set()
        child, parent = node, self._around.get(id(node))
        while isinstance(parent, (ast.expr, ast.keyword, ast.comprehension)):
            if isinstance(parent, ast.Call) and child is not parent.func:
                name = parent.func.attr if isinstance(parent.func, ast.Attribute) else getattr(parent.func, "id", "")
                if name in _READING:
                    break
                if name in _GROW and isinstance(parent.func, ast.Attribute) and name not in self._functions:
                    if isinstance(parent.func.value, ast.Name):
                        found |= self._uses(parent, parent.func.value.id)
                elif not self._passes(parent, name):
                    found.add(("call", self._same(parent, child), 0))
            elif isinstance(parent, ast.Dict) or isinstance(parent, ast.BinOp) and not isinstance(parent.op, ast.Add):
                found.add(("held", id(parent), id(child)))
            elif isinstance(parent, (ast.List, ast.Tuple)):
                if isinstance(self._around.get(id(parent)), (ast.List, ast.Tuple)):  # a row of a table
                    found.add(("held", id(parent), id(child)))
            elif isinstance(parent, ast.Subscript) and child is parent.value:
                self._takers[id(parent)] = parent
                found |= {("held", id(parent), id(node)), ("turn", id(parent), 0)}
            elif isinstance(parent, ast.Attribute) and parent.attr == "get":
                self._takers[id(parent)] = parent
                found.add(("held", id(parent), id(node)))
            elif isinstance(parent, ast.NamedExpr):
                found |= self._uses(parent, parent.target.id)
            elif isinstance(parent, ast.comprehension) and child is parent.iter:
                found |= self._turns(parent, parent.target)
                if parent.ifs:
                    found.add(("held", id(parent), id(node)))
            child, parent = parent, self._around.get(id(parent))
        if isinstance(parent, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    found |= self._uses(parent, target.id)
                    if self._names.bound(target.id) > 1:  # each use has one of its values
                        found.add(("bound", id(parent), 0))
                    if (len(targets) == 1 and not self._loads_of(parent, target.id)
                            and not isinstance(self._around[id(parent)], ast.ClassDef)):
                        found.add(("held", id(parent), 0))  # nothing takes it from there
                elif isinstance(target, ast.Subscript):
                    found.add(("held", id(parent), 0))
        elif isinstance(parent, (ast.For, ast.AsyncFor)) and child is parent.iter:
            found |= self._turns(parent, parent.target)
        elif isinstance(parent, ast.Return):
            function = self._scope(parent)
            if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)) and function.name not in _ENTRY_NAMES:
                found |= self._uses(function, function.name)
        self._found[id(node)] = frozenset(found)
        return self._found[id(node)]

    def _scope(self, node: Any) -> ast.AST:
        while node is not self._tree:
            node = self._around[id(node)]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                break
        return node

    def _loads_of(self, node: ast.AST, name: str) -> list:
        return self._loads.get((id(self._scope(node)), name), [])

    def _uses(self, node: ast.AST, name: str) -> frozenset:
        """_from() for all uses of a variable that *node* binds or fills."""
        key = (id(self._scope(node)), name)
        if key not in self._found:
            self._found[key] = frozenset()
            self._found[key] = frozenset().union(*map(self._from, self._loads.get(key, ())))
        return self._found[key]

    def _turns(self, loop: Any, target: ast.AST) -> frozenset:
        names = {one.id for one in ast.walk(target) if isinstance(one, ast.Name)}
        return frozenset({("turn", id(loop), 0)}).union(*(self._uses(loop, name) for name in names))

    def _passes(self, call: ast.Call, name: str) -> bool:
        """What *call* gets goes on to launch as it is, or into an action of launch that this check reads."""
        if name in _COPYING or name in ("partial", "chain") or self._names.of_launch(call):
            return True
        made: Any = self._functions.get(name, ()) if isinstance(call.func, ast.Name) else ()
        return len(made) == 1 and self._names.bound(name) == 1 and self._hands_on(made[0])

    def _same(self, call: ast.Call, given: ast.AST) -> Any:
        """Equal for two calls that are written alike but for what is *given*."""
        others = [*call.args, *call.keywords]
        if any(self._names.bound(one.id) > 1 for one in ast.walk(call) if isinstance(one, ast.Name)
               and id(one) not in {id(inner) for inner in ast.walk(given)}):
            return id(call), id(given)
        return (ast.dump(call.func), *("given" if one is given else ast.dump(one) for one in others))

    def _hands_on(self, function: Any) -> bool:
        """The function of the file has one way, sets no condition, and changes no namespace."""
        if id(function) not in self._plain:
            self._plain[id(function)] = False  # for one that calls itself
            inside = [one for statement in function.body for one in ast.walk(statement)]
            self._plain[id(function)] = not function.decorator_list and not any(
                isinstance(one, (ast.If, ast.While) + _WAYS) or isinstance(one, ast.comprehension) and one.ifs
                or isinstance(one, ast.keyword) and one.arg in ("condition", "launch_configurations", None)
                or isinstance(one, ast.Call) and not self._is_known(one) for one in inside)
        return self._plain[id(function)]

    def _is_known(self, call: ast.Call) -> bool:
        name = call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", "")
        action = self._names.action(call)
        return name in _GROW or name in _READING or self._passes(call, name) and action not in _PUSHES and (
            "LaunchConfiguration" not in action or action == "LaunchConfiguration")


class _Meetings:
    """Whether nodes that are written under the same conditions are started together."""

    _BRANCH = " (in different branches or return statements; only one of them is built per evaluation)"
    _ONE = " (only one of them is started: it takes the place of the other one, or they are built on different paths)"
    _SOME = " (conditional; collides on the paths of the function that place both)"

    def __init__(self, tree: ast.AST, names: ImportNames, calls: list):
        self._tree = tree
        self._names = names
        self._calls = calls
        self._handed: Optional[_Hands] = None
        self._scopes: dict = {}     # id(node) -> the def around it, or the module
        self._functions: dict = {}  # id(scope) -> _Function
        self._classes: dict = {}    # name -> class, for the exceptions of the file
        self._plain: dict = {}      # place -> nothing in its function keeps the node apart from another one
        self._staying: dict = {}    # place -> see _stays()
        self._steps = 0

    @property
    def hands(self) -> _Hands:
        if self._handed is None:
            self._handed = _Hands(self._tree, self._names)
        return self._handed

    def _find_scopes(self) -> None:
        """Fill in what the walk over the file finds; most files have no pair to judge and need none."""
        names = self._names
        wanted = {id(call) for call in self._calls}
        stack = [(self._tree, self._tree)]
        while stack:
            node, scope = stack.pop()
            if id(node) in wanted:
                self._scopes[id(node)] = scope
            if isinstance(node, ast.ClassDef) and names.bound(node.name) == 1:
                self._classes[node.name] = node
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                scope = node
            stack.extend((child, scope) for child in ast.iter_child_nodes(node)
                         if not isinstance(child, (ast.Constant, ast.expr_context)))

    def judge(self, earlier: list, node: int, remark: str) -> tuple:
        """(the earlier node, severity, remark) for *node* beside *earlier* ones of the same conditions."""
        if not self._scopes:
            self._find_scopes()
        together = self._together(earlier, node)
        if together is False:
            apart = all(self._in_two_arms(first, node) for first in earlier[:_MOST_PAIRS])
            return earlier[0], "warning", self._BRANCH if apart else self._ONE
        if together and all(self.hands.one_of(self._calls[first], self._calls[node])
                            for first in earlier[:_MOST_PAIRS]):
            together = None
        severity, remark = ("error", remark) if together else ("warning", self._SOME)
        pairs = earlier[:_MOST_PAIRS] if len(earlier) > 1 and not self._is_plain(node) else []
        met = next((first for first in pairs if self._together([first], node) is not False), earlier[0])
        return met, severity, remark

    def both(self, scope: ast.AST, first: ast.Call, second: ast.Call) -> bool:
        """Launch never gets what one of these calls in *scope* returns without that of the other one."""
        if not self._scopes:
            self._find_scopes()
        try:
            ways = _Paths(self._function(scope), ([first], [second]), self._spend).outcomes()
        except (_TooMany, RecursionError):
            return False
        return bool(self._meet(ways, False))

    def _function_of(self, node: int) -> _Function:
        return self._function(self._scopes[id(self._calls[node])])

    def _function(self, scope: ast.AST) -> _Function:
        if id(scope) not in self._functions:
            self._functions[id(scope)] = _Function(scope, self._names, self._classes)
        return self._functions[id(scope)]

    def _spend(self) -> None:
        self._steps += 1
        if self._steps > _MOST_STEPS:
            raise _TooMany

    def _stays(self, node: int) -> bool:
        """It is written outside of any branch but an `if`, and nothing takes its place."""
        if node not in self._staying:
            function, call = self._function_of(node), self._calls[node]
            self._staying[node] = not function.inside(call, _WAYS) and not function.replaced(call)
        return self._staying[node]

    def _is_plain(self, node: int) -> bool:
        if node not in self._plain:
            self._plain[node] = (self._stays(node) and not self._function_of(node).chosen(self._calls[node])
                                 and not self.hands.picked(self._calls[node]))
        return self._plain[node]

    def _together(self, earlier: list, node: int) -> Optional[bool]:
        """Whether *node* is started beside one of *earlier* each time that it, or each time that one of them, is.

        False when that never happens, None when it happens on some paths or when the check cannot tell.
        """
        if self._is_plain(node) and any(map(self._is_plain, earlier)):
            return True
        function, scope = self._function_of(node), self._scopes[id(self._calls[node])]
        here: list = []
        there: list = []
        for first in earlier:
            (here if self._scopes[id(self._calls[first])] is scope else there).append(first)
        found = [self._meet(self._ways(function, here, [node]), len(here) > 1)] if here else []
        if there:  # the functions run one after the other, so any way through one goes with any through the other
            own = self._ways(function, [], [node])
            for first in there:
                other = self._ways(self._function_of(first), [], [first])
                if own is None or other is None:
                    found.append(None)
                elif not any(own) or not any(other):
                    found.append(False)
                else:
                    found.append(all(own) or all(other) or None)
        return True if True in found else None if None in found else False

    @staticmethod
    def _meet(ways: Optional[set], several: bool) -> Optional[bool]:
        """See _together(). *several* nodes of side 0 may well meet each other: that has been reported before."""
        if ways is None:
            return None
        both = [way for way in ways if len(way) > 1 and not (several and way == {(0, 1), (0, 2)})]
        if not both:
            return False
        return any(all(way in both for way in ways if side in {one for one, _ in way}) for side in (0, 1)) or None

    def _ways(self, function: _Function, *sides: list) -> Optional[set]:
        """_Paths.outcomes() for the nodes of the two sides; None when it takes too long to tell."""
        calls = tuple([self._calls[node] for node in side] for side in sides)
        wanted = {side for side, nodes in enumerate(sides) if nodes}
        nodes = [node for side in sides for node in side]
        together = {frozenset((side, 1) for side in wanted)}
        if all(map(self._is_plain, nodes)):
            return together
        try:
            self._spend()
            ways = _Paths(function, calls, self._spend).outcomes()
            if {side for way in ways for side, _ in way} == wanted:
                return ways
            # One is in a handler, and nothing but a constructor can fail before it; or a branch leaves it out.
            ways = _Paths(function, calls, self._spend, any_call=True).outcomes()
        except (_TooMany, RecursionError):
            return together if all(any(map(self._stays, side)) for side in sides if side) else None
        if {side for way in ways for side, _ in way} != wanted and not any(
                function.inside(self._calls[node], _WAYS) or function.replaced(self._calls[node]) for node in nodes):
            if len({self.hands.picked(self._calls[node]) for node in nodes}) > 1:
                return None
            return together  # this check has lost sight of it
        # Not for sure, so each may also start alone.
        return ways | {frozenset((one,)) for way in ways for one in way} | {_NOTHING}

    def _in_two_arms(self, first: int, second: int) -> bool:
        """They are written in two arms of one expression, two cases, or two of the handlers and `else` of a try."""
        chains = [dict((id(around), (around, child)) for around, child in self._function_of(node).around(
            self._calls[node])) for node in (first, second)]
        for key, (around, child) in chains[1].items():
            if key in chains[0]:
                body = getattr(around, "body", ())
                return isinstance(around, _WAYS) and not (
                    isinstance(body, list) and any(one in body for one in (child, chains[0][key][1])))
        return False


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


def _call_edges(body: list, names: ImportNames, includes: Optional[dict] = None) -> list:
    """(callee def, unconditional) for the calls a function body makes to defs of this file.

    An edge is a direct call of a name bound only to one def, or
    OpaqueFunction(function=<such a name>) (launch calls it once when the
    action runs; function is keyword-only). It is unconditional when it sits
    in a top-level statement of the body (`with` blocks count as top level),
    after no statement that may return or raise, with no branch, loop, try,
    match, comprehension, lambda, conditional expression, `and`/`or` or
    chained comparison around it; for OpaqueFunction, also with no condition=
    on it or on any call that encloses it. *includes* gets each
    IncludeLaunchDescription that is built whenever the body runs: its id ->
    a condition= stands on it or on a call around it.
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
                if includes is not None and not conditional and names.kind(node) == "include":
                    includes[id(node)] = guarded or any(kw.arg in ("condition", None) for kw in node.keywords)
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


def _always_built(tree: ast.Module, names: ImportNames, reach: dict) -> dict:
    """The IncludeLaunchDescription calls that launch gets each time the file is loaded: id -> under a condition=.

    A condition= does not leave one out: launch loads every included file to
    look for its arguments. It looks into no OpaqueFunction, though, so there
    the condition decides.
    """
    functions = [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
    opaque = [names.unique_def(kw.value.id) for call in ast.walk(tree)
              if isinstance(call, ast.Call) and names.kind(call) == "opaque_function"
              for kw in call.keywords if kw.arg == "function" and isinstance(kw.value, ast.Name)]
    later: set = set()  # id(def) of the functions that run when an OpaqueFunction does
    while opaque:
        function: Any = opaque.pop()
        if function is not None and id(function) not in later:
            later.add(id(function))
            opaque += [target for target, _ in _call_edges(function.body, names)]
    bodies: list = [(0, tree.body)] + [(id(one), one.body) for one in functions if id(one) not in reach]
    bodies += [(0, [ast.Expr(node.value.body)]) for node in tree.body
               if isinstance(node, ast.Assign) and isinstance(node.value, ast.Lambda)
               and any(isinstance(target, ast.Name) and target.id in _ENTRY_NAMES for target in node.targets)]
    found: dict = {}
    for key, body in bodies:
        includes: dict = {}
        _call_edges(body, names, includes)
        found.update((call, guarded) for call, guarded in includes.items() if not guarded or key not in later)
    return found


def _reach_markers(tree: ast.Module, names: ImportNames, symbols: Mapping) -> dict:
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
    if not any(_is_bound(symbols, name) for name in _ENTRY_NAMES):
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


_FILE_PATH = re.compile(r'["\'][/~][\w/\-\.]+\.(yaml|urdf|xacro|rviz)')
_EXECUTABLE_PATH = re.compile(r'executable\s*=\s*["\']\/[\w/\-\.]+["\']')
_CALLED = re.compile(r"\btime\.sleep\b|\bos\.system\b|\bsubprocess\.(?:call|run|Popen)\b")
_SHARES = ("FindPackageShare", "PathJoinSubstitution")


def _names_by_line(tree: ast.AST) -> dict:
    """line -> the dotted names in its code, and the last part of each."""
    found: dict = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Name, ast.Attribute)):
            parts = _dotted(node)
            if parts:
                found.setdefault(node.lineno, set()).add(".".join(parts))
                found.setdefault(node.end_lineno, set()).add(parts[-1])
    return found


def _without_docstrings(lines: tuple, tree: ast.AST) -> list:
    """*lines* with a space for each byte of a docstring."""
    left = list(lines)
    for owner in ast.walk(tree):
        if not isinstance(owner, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        first = owner.body[0] if owner.body else None
        if not isinstance(first, ast.Expr) or _literal(first.value) is None:
            continue
        for row in range(first.lineno, (first.end_lineno or first.lineno) + 1):
            line = left[row - 1].encode()  # the columns of a tree count bytes
            start = first.col_offset if row == first.lineno else 0
            end = (first.end_col_offset or 0) if row == first.end_lineno else len(line)
            left[row - 1] = (line[:start] + b" " * (end - start) + line[end:]).decode()
    return left


def check_raw_patterns(filepath: str, source: str, tree: Optional[ast.AST] = None) -> list[Issue]:
    """Check for patterns that are easier to find in the text of a line than in the syntax tree.

    The tree, when there is one, says which text is code: a comment, a docstring
    or a word in a string is no call and does not hide a path. A fragment that
    does not parse is judged by its lines as they stand.
    """
    lines = _source_lines(source)
    hits = [n for n, line in enumerate(lines, 1)
            if any(pattern.search(line) for pattern in (_FILE_PATH, _EXECUTABLE_PATH, _CALLED))]
    if not hits:
        return []
    if tree is None:
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            pass
    names: dict = {}
    if tree is not None:
        names = _names_by_line(tree)
        comments = _comments(source)
        lines = tuple(line[:comments.get(n)] for n, line in enumerate(_without_docstrings(lines, tree), 1))

    issues = []
    for i in hits:
        line = lines[i - 1]
        if _is_silenced(line) if tree is None else _line_has_suppression(source, i):
            continue
        used = set(_CALLED.findall(line)) if tree is None else names.get(i, set())
        beside_share = any(name in (line if tree is None else used) for name in _SHARES)

        # Check for hardcoded file paths (config/urdf/xacro/rviz)
        if _FILE_PATH.search(line) and not beside_share:
            issues.append(Issue(
                filepath, i, "warning",
                "Hardcoded file path detected. Use FindPackageShare + "
                "PathJoinSubstitution for portable paths."))

        # Check for hardcoded absolute executable/binary paths
        if _EXECUTABLE_PATH.search(line):
            issues.append(Issue(
                filepath, i, "warning",
                "Hardcoded absolute executable path detected. Give package= and the "
                "bare executable name so launch finds it under lib/<package>."))

        # Check for sleep/time.sleep in launch files
        if "time.sleep" in used:
            issues.append(Issue(
                filepath, i, "warning",
                "time.sleep() in launch file. "
                "Use TimerAction for delayed starts."))

        # Check for os.system or subprocess calls
        if not used.isdisjoint(("os.system", "subprocess.call", "subprocess.run", "subprocess.Popen")):
            issues.append(Issue(
                filepath, i, "warning",
                "Shell command in launch file. "
                "Use ExecuteProcess action instead."))

    return issues


# What a module-scope name is bound to once the module has run. The launch
# loader imports the file and calls the attribute afterwards, so the final
# binding decides. These states and the rules down to _entry_state are the same
# code as in skill_stop_hook.py; a test compares the two.
_MISSING = "missing"
_SYNC = "sync"                  # callable without arguments, and not a coroutine function
_ASYNC = "async"                # calling it returns a coroutine
_NON_CALLABLE = "non_callable"  # None, a literal, a container or a module
_ARGUMENTS = "arguments"        # it cannot be called without arguments
_GENERATOR = "generator"        # calling it returns a generator
_NO_RESULT = "nothing"          # calling it returns None, on every path
_UNEVALUATED = "unevaluated"    # an expression this check does not evaluate
_UNSEEN = "unseen"              # a star import of another module may have bound it
# What the states of several execution paths come to (_entry_state).
_FAILS = "fails"                # no path binds something the loader can use
_UNSET = "unset"                # some path leaves the name unbound
_PARTLY = "partly"              # always bound, but not on every path to something the loader can use
_MODULE = "."                   # among the names of a module, what no name is: [its tree, its _descriptions()]
_TRIES = tuple(getattr(ast, name) for name in ("Try", "TryStar") if hasattr(ast, name))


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


def _descriptions(tree: ast.AST) -> tuple:
    """(how the file spells the class LaunchDescription of launch, the names that only hold objects of it).

    A name counts only when each of its bindings in the file, in any scope,
    says so. The star import of another package may bind any name.
    """
    bound: dict = {}
    read: set = set()  # id(target) of the assignments that are read as a whole
    for node in ast.walk(tree):
        names: list = []
        what: Any = None
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*" and (node.level or (node.module or "").partition(".")[0] not in _LAUNCH_PACKAGES):
                    return set(), set()
                same = not node.level and node.module in ("launch", "launch.launch_description")
                bound.setdefault(alias.asname or alias.name, []).append(
                    "class" if same and alias.name == "LaunchDescription" else None)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                module = alias.name if alias.asname else alias.name.partition(".")[0]
                bound.setdefault(alias.asname or module, []).append("module" if module == "launch" else None)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Call):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names, what = [one.id for one in targets if isinstance(one, ast.Name)], node.value.func
            read.update(id(one) for one in targets)
        elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load) and id(node) not in read:
            names = [node.id]
        elif isinstance(node, ast.arg):
            names = [node.arg]
        elif not isinstance(node, ast.alias):  # a def, a class, `except ... as name`, and what `case` captures
            names = [name for name in (getattr(node, "name", ""), getattr(node, "rest", "")) if name]
        for name in names:
            bound.setdefault(name, []).append(what)
    classes = {name if found[0] == "class" else f"{name}.LaunchDescription" for name, found in bound.items()
               if found[0] in ("class", "module") and found.count(found[0]) == len(found)}
    return classes, {name for name, found in bound.items()
                     if all(isinstance(what, ast.AST) and ast.unparse(what) in classes for what in found)}


def _gives_none(value: Optional[ast.AST], symbols: Mapping) -> bool:
    """*value* is None whatever happens: written so, or what a LaunchDescription gives back when it is added to."""
    if value is None or isinstance(value, ast.Constant):
        return value is None or value.value is None
    if isinstance(value, ast.IfExp):
        return _gives_none(value.body, symbols) and _gives_none(value.orelse, symbols)
    if not (isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute)
            and value.func.attr in ("add_action", "add_entity") and _MODULE in symbols):
        return False
    file = symbols[_MODULE]
    if len(file) == 1:
        file.append(_descriptions(file[0]))  # only for a file that needs it, and once
    classes, held = file[1]
    ld = value.func.value
    return isinstance(ld, ast.Name) and ld.id in held or isinstance(ld, ast.Call) and ast.unparse(ld.func) in classes


def _always_fails(body: list) -> bool:
    """*body* gives up on every path, on purpose: a function like this is not one that forgets its `return`."""
    for node in body:
        if isinstance(node, ast.If) and _always_fails(node.body) and _always_fails(node.orelse):
            return True
        if isinstance(node, ast.With) and _always_fails(node.body):
            return True
        if isinstance(node, _TRIES) and (_always_fails(node.finalbody) or all(
                _always_fails(part) for part in [node.body + node.orelse, *(one.body for one in node.handlers)])):
            return True
        if isinstance(node, ast.While) and _is_truthy_literal(node.test) and not any(
                isinstance(inner, (ast.Break, ast.Return)) for inner in ast.walk(node)):
            return True
    return _gives_up(body)


def _call_outcome(node: Any, symbols: Mapping) -> str:
    """What the loader's call of the def or lambda *node*, without arguments, comes to."""
    given = node.args
    if len(given.posonlyargs) + len(given.args) > len(given.defaults) or None in given.kw_defaults:
        return _ARGUMENTS
    body = node.body if isinstance(node.body, list) else [ast.Return(node.body)]
    given_back = []
    stack = list(body)
    while stack:
        inner = stack.pop()
        if isinstance(inner, (ast.Yield, ast.YieldFrom)):
            return _GENERATOR
        if isinstance(inner, ast.Return):
            given_back.append(inner.value)
        if isinstance(inner, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            # Its body is its own; its defaults and decorators are evaluated out here.
            stack.extend(inner.args.defaults + [one for one in inner.args.kw_defaults if one is not None])
            stack.extend(getattr(inner, "decorator_list", ()))
        elif isinstance(inner, ast.ClassDef):
            stack.extend(inner.bases + [keyword.value for keyword in inner.keywords] + inner.decorator_list)
        else:
            stack.extend(ast.iter_child_nodes(inner))
    if all(_gives_none(value, symbols) for value in given_back) and not _always_fails(body):
        return _NO_RESULT
    return _SYNC


def _bound_to(symbols: Mapping, name: str) -> frozenset:
    """The outcomes of *name* in *symbols*; a name nothing binds may still come from a star import."""
    return symbols.get(name, symbols.get("*", frozenset((_MISSING,))))


def _is_bound(symbols: Mapping, name: str) -> bool:
    """The statements of the module bind *name*, on some path at least."""
    return not _bound_to(symbols, name) <= {_MISSING, _UNSEEN}


def _classify_value(value: Optional[ast.AST], symbols: Mapping) -> frozenset:
    """The outcomes that assigning *value* leaves the target with; None is a value the file does not show."""
    if isinstance(value, ast.Lambda):
        return frozenset((_call_outcome(value, symbols),))
    if isinstance(value, (ast.Constant, ast.Dict, ast.List, ast.Tuple,
                          ast.Set, ast.JoinedStr)):
        return frozenset((_NON_CALLABLE,))
    if isinstance(value, ast.Name):
        # An alias is only as good as its target; a name this module never
        # bound (a star import) is assumed to be the callable it was meant to be.
        return symbols.get(value.id, frozenset((_SYNC,)))
    if isinstance(value, ast.IfExp):
        return _classify_value(value.body, symbols) | _classify_value(value.orelse, symbols)
    if isinstance(value, ast.NamedExpr):
        return _classify_value(value.value, symbols)
    if value is None or isinstance(value, (ast.Attribute, ast.Call, ast.Subscript)):
        return frozenset((_SYNC,))  # cannot resolve statically; assume a callable
    return frozenset((_UNEVALUATED,))


def _bind(target: ast.AST, value: Optional[ast.AST], symbols: MutableMapping) -> None:
    """Bind the names of the assignment target *target* to the parts of *value*."""
    bound = {}
    stack: list = [(target, value)]
    while stack:
        target, value = stack.pop()
        if isinstance(target, ast.Name):
            bound[target.id] = _classify_value(value, symbols)
        elif isinstance(target, ast.Starred):
            stack.append((target.value, ast.List(elts=[], ctx=ast.Load())))  # it collects a list
        elif isinstance(target, (ast.Tuple, ast.List)):
            values: list = [None] * len(target.elts)
            if isinstance(value, (ast.Tuple, ast.List)) and len(value.elts) == len(values) and not any(
                    isinstance(one, ast.Starred) for one in target.elts + value.elts):
                values = list(value.elts)
            stack.extend(reversed(list(zip(target.elts, values))))  # bound from left to right
    symbols.update(bound)  # at once: `a, b = b, a`


def _bind_inside(statement: ast.AST, symbols: MutableMapping) -> None:
    """Bind the `:=` names in the expressions that *statement* itself evaluates."""
    stack: list = [(child, False) for child in ast.iter_child_nodes(statement)
                   if isinstance(child, (ast.expr, ast.withitem))][::-1]  # evaluated from left to right
    while stack:
        node, maybe = stack.pop()
        if isinstance(node, ast.Lambda):
            continue  # evaluated when it is called, in a scope of its own
        if isinstance(node, ast.NamedExpr):
            outcomes = _classify_value(node.value, symbols)
            symbols[node.target.id] = outcomes | _bound_to(symbols, node.target.id) if maybe else outcomes
        children = list(ast.iter_child_nodes(node))
        sure = len(children)  # so many of them, from the first, are evaluated whenever *node* is
        if isinstance(node, ast.BoolOp):
            sure = 2  # the operator and the first operand
        elif isinstance(node, ast.IfExp):
            sure = 1  # the condition
        elif isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            sure = 0
        stack.extend(reversed([(child, maybe or index >= sure) for index, child in enumerate(children)]))


def _always_matches(case: ast.match_case) -> bool:
    """`case _:` or `case name:`, also as the last alternative: no later case is tried."""
    pattern: Any = case.pattern
    while isinstance(pattern, ast.MatchOr) or isinstance(pattern, ast.MatchAs) and pattern.pattern is not None:
        pattern = pattern.patterns[-1] if isinstance(pattern, ast.MatchOr) else pattern.pattern
    return case.guard is None and isinstance(pattern, ast.MatchAs)


def _gives_up(body: list) -> bool:
    """*body* ends in `raise` or `sys.exit()`: the module is not loaded on this path, on purpose."""
    return any(isinstance(node, ast.Raise) or isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
               and isinstance(node.value.func, ast.Attribute) and node.value.func.attr == "exit"
               and isinstance(node.value.func.value, ast.Name) and node.value.func.value.id == "sys"
               for node in body)


def _merge_paths(symbols: MutableMapping, paths: list) -> None:
    """Bind in *symbols* what the *paths* [(body, its bindings)] leave, with every outcome of each name."""
    kept = [found for body, found in paths if not _gives_up(body)] or [found for _body, found in paths]
    symbols.update({name: frozenset().union(*(_bound_to(found, name) for found in kept))
                    for name in set().union(*(found.maps[0] for _body, found in paths))})


def _in_steps(body: list, symbols: ChainMap) -> tuple:
    """(what *body* binds, what is bound when it is left on the way: by an exception, `break` or `continue`)."""
    done, partly = symbols.new_child(), symbols.new_child()
    for statement in body:
        step = _module_symbols([statement], done.new_child()).maps[0]
        partly.update({name: _bound_to(partly, name) | outcomes for name, outcomes in step.items()})
        done.update(step)
    return done, partly


def _module_symbols(body: list, symbols: Optional[ChainMap] = None) -> ChainMap:
    """Map every module-scope name to what it may be bound to after *body*, a set of the states above.

    Later bindings overwrite earlier ones, as the interpreter does. A def
    nested in a function or class binds nothing at module scope; a re-export
    (`from pkg.common import generate_launch_description`) or an alias does.
    `if`, `match`, `try` and loops bind only on some execution paths: a loop
    may run zero times and its `else` is skipped after `break`, while a loop
    over an empty literal provably never runs its body. Each path keeps only
    what it binds itself, in a map of its own over the names bound before it.
    """
    symbols = ChainMap({}) if symbols is None else symbols
    for node in body:
        _bind_inside(node, symbols)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.decorator_list:
                state = _SYNC  # what a decorator returns cannot be told; assume a callable
            else:
                state = _ASYNC if isinstance(node, ast.AsyncFunctionDef) else _call_outcome(node, symbols)
            symbols[node.name] = frozenset((state,))
        elif isinstance(node, ast.ClassDef):
            symbols[node.name] = frozenset((_SYNC,))
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    symbols[alias.asname or alias.name] = frozenset((_SYNC,))
                elif _may_export_an_entry(node):
                    symbols["*"] = frozenset((_UNSEEN,))
                    for name in _ENTRY_NAMES:
                        if name in symbols:
                            symbols[name] |= {_UNSEEN}
        elif isinstance(node, ast.Import):
            for alias in node.names:
                # `import pkg as name` binds a module, which is not callable.
                symbols[alias.asname or alias.name.split(".")[0]] = frozenset((_NON_CALLABLE,))
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                _bind(target, node.value, symbols)
        elif isinstance(node, ast.AnnAssign):
            if node.value is not None:  # a bare annotation binds nothing
                _bind(node.target, node.value, symbols)
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    symbols[target.id] = frozenset((_MISSING,))
        elif isinstance(node, ast.If):
            if _is_falsy_literal(node.test):
                _module_symbols(node.orelse, symbols)
            elif _is_truthy_literal(node.test):
                _module_symbols(node.body, symbols)
            else:
                paths = []  # no comprehension: up to Python 3.11 it takes a frame more for each `elif`
                for branch in (node.body, node.orelse):
                    paths.append((branch, _module_symbols(branch, symbols.new_child())))
                _merge_paths(symbols, paths)
        elif isinstance(node, ast.Match):
            paths = []
            for case in node.cases:
                found = symbols.new_child()
                for pattern in ast.walk(case.pattern):
                    captured = getattr(pattern, "rest", None) or getattr(pattern, "name", None)
                    if captured:  # `*rest` and `**rest` collect a list and a dict
                        found[captured] = frozenset((_SYNC if isinstance(pattern, ast.MatchAs) else _NON_CALLABLE,))
                paths.append((case.body, _module_symbols(case.body, found)))
            if not _always_matches(node.cases[-1]):
                paths.append(([], symbols.new_child()))
            _merge_paths(symbols, paths)
        elif isinstance(node, _TRIES):
            done, failed = _in_steps(node.body, symbols)
            paths = [(node.body + node.orelse, _module_symbols(node.orelse, done))]
            for handler in node.handlers:
                found = failed.new_child()
                if handler.name:
                    found[handler.name] = frozenset((_NON_CALLABLE,))
                _module_symbols(handler.body, found)
                if handler.name:  # deleted when the handler is left
                    found[handler.name] = frozenset((_MISSING,))
                paths.append((handler.body, found))
            _merge_paths(symbols, paths)
            _module_symbols(node.finalbody, symbols)
        elif isinstance(node, ast.With):
            for item in node.items:
                if item.optional_vars is not None:
                    _bind(item.optional_vars, None, symbols)
            _module_symbols(node.body, symbols)
        elif isinstance(node, (ast.For, ast.While)):
            if _loop_never_runs(node):
                _module_symbols(node.orelse, symbols)
            else:
                turn = symbols.new_child()
                if isinstance(node, ast.For):
                    _bind(node.target, None, turn)
                done, left = _in_steps(node.body, turn)
                turn.update(done.maps[0])
                paths = [(node.body, turn)]
                if any(isinstance(inner, (ast.Break, ast.Continue)) for inner in ast.walk(node)):
                    paths.append(([], left))
                ended = symbols.new_child()  # after zero or more turns, without a break
                _merge_paths(ended, [([], symbols.new_child())] + paths)
                _module_symbols(node.orelse, ended)
                _merge_paths(symbols, [(node.orelse, ended)] + paths)
    return symbols


def _may_export_an_entry(star: ast.ImportFrom) -> bool:
    """The star import may bring an entry point: not from launch or the standard library.

    Nor from a relative module: the loader runs the file outside any package,
    where that import fails.
    """
    top = (star.module or "").partition(".")[0]
    return not star.level and top not in _LAUNCH_PACKAGES and top not in sys.stdlib_module_names


def _bound_unseen(tree: ast.AST, name: str) -> bool:
    """The module may bind *name* while it runs in a way that its statements do not show.

    `global` in a function, exec() at module level, or a write to globals()
    under this name or one that is not a literal.
    """
    def namespace(node: ast.AST, inside: bool) -> bool:
        return (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.args
                and node.func.id in (("globals",) if inside else ("globals", "locals", "vars")))

    stack: list = [(tree, False)]
    while stack:
        node, inside = stack.pop()
        if isinstance(node, ast.Global) and name in node.names:
            return True
        if (isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store) and namespace(node.value, inside)
                and (not isinstance(node.slice, ast.Constant) or node.slice.value == name)):
            return True
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr in ("update", "setdefault", "__setitem__"):
                if namespace(node.func.value, inside):
                    return True
            elif isinstance(node.func, ast.Name) and node.func.id == "exec":
                if not inside or any(namespace(argument, inside) for argument in node.args[1:]):
                    return True
        inside = inside or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
        stack.extend((child, inside) for child in ast.iter_child_nodes(node))
    return False


def _entry_state(tree: ast.Module, symbols: Mapping) -> str:
    """What the loader finds under generate_launch_description once it has run the module *tree*.

    One of the states above. _SYNC also stands for what the file does not
    tell: no finding is made of that. States that differ from path to path are
    _FAILS when no path gives the loader what it needs, _UNSET when one leaves
    the name unbound, and _PARTLY otherwise.
    """
    name = _ENTRY_NAMES[0]
    found = _bound_to(symbols, name)
    if found == {_SYNC} or _UNSEEN in found:
        return _SYNC
    if _MISSING in found and _is_bound(symbols, "__getattr__") or _bound_unseen(tree, name):
        return _SYNC  # a module-level __getattr__ answers for a name that is not bound
    if len(found) == 1 and _UNEVALUATED not in found:
        return next(iter(found))
    if not found & {_SYNC, _UNEVALUATED}:
        return _FAILS
    return _UNSET if _MISSING in found else _PARTLY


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
    return _is_bound(_module_symbols(tree.body), "generate_launch_description")


_ENTRY_FINDINGS = {
    _MISSING: ("error",
               "Missing generate_launch_description() function. "
               "Every ROS 2 launch file must define this function."),
    _ASYNC: ("error",
             "generate_launch_description resolves to a coroutine function; the "
             "launch loader calls it directly and gets a coroutine, not a "
             "LaunchDescription."),
    _NON_CALLABLE: ("error",
                    "generate_launch_description is bound to something that is not "
                    "callable (None, a literal, a container or a module); the launch "
                    "loader calls whatever the module exports under that name."),
    _ARGUMENTS: ("error",
                 "generate_launch_description requires arguments; the launch loader "
                 "calls it without any. Read launch arguments with LaunchConfiguration, "
                 "or in a function given to OpaqueFunction."),
    _GENERATOR: ("error",
                 "generate_launch_description contains yield; the launch loader calls "
                 "it directly and gets a generator, not a LaunchDescription."),
    _NO_RESULT: ("error",
                 "generate_launch_description returns None on every path; the launch loader "
                 "needs the LaunchDescription. End the function with `return ld`: add_action() "
                 "and add_entity() return None."),
    _FAILS: ("error",
             "generate_launch_description is not a function that the launch loader can "
             "call without arguments to get a LaunchDescription, on any execution path."),
    _UNSET: ("warning",
             "generate_launch_description() is bound only on some execution "
             "paths; the launch loader fails on any path that leaves it unset."),
    _PARTLY: ("warning",
              "generate_launch_description is not shown to be a function that the launch "
              "loader can call without arguments to get a LaunchDescription on every "
              "execution path."),
}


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
    failure = compile_failure(source, tree, filepath)
    if isinstance(failure, SyntaxError):  # `await` in a plain def, `break` outside a loop
        return [Issue(filepath, failure.lineno or 0, "error", f"Syntax error: {failure.msg}")]
    if isinstance(failure, ValueError):
        return [Issue(filepath, 0, "error", f"Syntax error: {failure}")]

    # AST-based checks
    try:
        names = import_names(tree)
        symbols = _module_symbols(tree.body, ChainMap({_MODULE: [tree]}))
        ordered = _in_run_order(source, tree, names)
        actions, order = names if ordered is tree else import_names(ordered), symbols if ordered is tree else (
            _module_symbols(ordered.body, ChainMap({_MODULE: [ordered]})))
        visitor = LaunchFileVisitor(filepath, source, actions, _reach_markers(ordered, actions, order), ordered)
        visitor.visit(ordered)
        _compare_by_place(visitor, ordered)
        visitor.check_duplicates()
        if "ros_namespace" in source:
            _beside_setters(visitor, ordered)
    except RecursionError:
        # Python reads it; this check's walk of the tree is not that deep.
        return [Issue(filepath, 0, "info",
                      "Not checked: an expression is nested too deeply for this check")]

    if failure is not None:
        issues.append(Issue(filepath, 0, "info",
                            f"Not checked: whether Python compiles this file ({str(failure) or 'out of memory'})"))
    entry = _entry_state(tree, symbols)
    # launch_testing modules export generate_test_description instead.
    if entry in _ENTRY_FINDINGS and not (entry == _MISSING and _is_bound(symbols, "generate_test_description")):
        issues.append(Issue(filepath, 0, *_ENTRY_FINDINGS[entry]))

    issues.extend(visitor.issues)

    # Regex-based checks. The AST pass already reports hardcoded absolute
    # executables inside Node() calls; drop the regex duplicate for those
    # lines so a single defect is not counted twice.
    ast_hardcoded_lines = {i.line for i in visitor.issues
                           if "Hardcoded absolute path" in i.message}
    issues.extend(
        i for i in check_raw_patterns(filepath, source, tree)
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

    def not_listed(error: OSError) -> None:
        # Without this the files below would look checked. One that is gone or replaced by now holds none.
        if not isinstance(error, (FileNotFoundError, NotADirectoryError)):
            result.issues.append(Issue(
                error.filename or dirpath, 0, "error",
                f"Cannot list directory: {error.strerror or error}; the launch files below it were not checked"))

    for root, dirs, files in os.walk(dirpath, onerror=not_listed):
        dirs[:] = sorted(d for d in dirs
                         if not d.startswith(".") and d not in _SKIP_DIRS)
        for f in sorted(files):
            filepath = os.path.join(root, f)
            if _is_launch_candidate(filepath, f):
                issues = validate_file(filepath)
                result.issues.extend(issues)
                result.files_checked += 1

    return result


def _is_other_format(path: Path) -> bool:
    """An XML or YAML launch file. Read as Python it would give misleading syntax errors."""
    if path.suffix.lower() in (".xml", ".yaml", ".yml"):
        return True
    if path.suffix.lower() == ".py":
        return False
    try:  # robot.launch, as in ROS 1, or no suffix at all
        source = decode_source(path.read_bytes())
        ast.parse(source)
    except (SyntaxError, UnicodeError, ValueError):
        with open(path, encoding="utf-8-sig", errors="replace") as file:
            return file.read().lstrip().startswith("<")
    except (OSError, LookupError, RecursionError, MemoryError):
        pass
    return False


def main():
    warnings.filterwarnings("ignore", category=SyntaxWarning)  # what Python says about the files under check
    parser = argparse.ArgumentParser(
        description="Static analysis for ROS 2 Python launch files "
                    "(*.launch.py and *_launch.py; XML/YAML launch files "
                    "are rejected)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
Examples:
  %(prog)s src/my_robot_bringup/launch/
  %(prog)s src/my_robot_bringup/launch/robot.launch.py
  %(prog)s .  # Check all *.launch.py / *_launch.py files recursively

Note: Only Python launch files (*.launch.py, *_launch.py) are validated.
      An XML (.launch.xml) or YAML (.launch.yaml) file is an error when it
      is given as the path, and is left out in a directory.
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

    if not args.path:  # Path('') is the current directory
        print("Error: the path is empty (use . for the current directory)", file=sys.stderr)
        sys.exit(1)
    path = Path(args.path)
    try:
        is_file = stat.S_ISREG(os.stat(path).st_mode)
    except ValueError:  # a NUL in it
        print(f"Error: Path does not exist: {args.path}", file=sys.stderr)
        sys.exit(1)
    except OSError as e:
        if e.errno in (errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG):
            print(f"Error: Path does not exist: {args.path}", file=sys.stderr)
        else:  # below a directory that may not be entered, or a loop of links
            print(f"Error: Path cannot be read: {args.path}: {e.strerror or e}", file=sys.stderr)
        sys.exit(1)

    if is_file and _is_other_format(path):
        print(f"Error: XML and YAML launch files are not supported: {args.path}. "
              f"Check them with ros2 launch {shlex.quote(args.path)} --show-args", file=sys.stderr)
        sys.exit(1)
    if is_file:
        issues = validate_file(str(path))
        result = ValidationResult(issues=issues, files_checked=1)
    else:
        result = validate_directory(str(path))

    # Filter by severity
    filtered = [i for i in result.issues
                if severity_order[i.severity] >= min_severity]

    # Print results
    if result.files_checked == 0 and not result.issues:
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
