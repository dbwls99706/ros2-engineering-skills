#!/usr/bin/env python3
"""Cross-file static checks of ROS 2 Python packages.

The other validators read one file at a time. The defects that survive a build
and stop a robot at bring-up usually sit between files: a launch file that
starts an executable setup.py does not define, a parameter file whose section
is named after another node, a remapping of a name the node never uses, a
directory that is never installed. This module reads a workspace and reports
those.

Usage:
    python workspace_checks.py path/to/workspace
    python workspace_checks.py path/to/package --json
    python workspace_checks.py path/to/workspace --exclude artifacts --full

The packages are found the way colcon finds them: a directory that holds a
COLCON_IGNORE, AMENT_IGNORE or CATKIN_IGNORE file is skipped with everything
under it, and a symbolic link is followed when it points inside the workspace.

Boundary: declarations only. Nothing is imported, built or run. A finding
means "these two files disagree as written", and each one says which files.
What cannot be decided from literals (a computed name, a class with an unknown
base, a callback group) is left alone, never guessed: silence is not a pass.
"""

import argparse
import ast
import builtins
import configparser
import errno
import fnmatch
import functools
import io
import json
import os
import posixpath
import re
import shlex
import stat
import sys
import threading
import time
import tokenize
import warnings
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import source_encoding
    try:
        import hook_contract
        _is_external = hook_contract.is_external
        _EXTERNAL_NAMES = hook_contract.EXTERNAL_DIRS
    except ImportError:  # pragma: no cover - ships next to this file
        def _is_external(_file) -> bool:
            return False
        _EXTERNAL_NAMES = frozenset()
finally:
    sys.path.pop(0)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    # Resolves launch actions through the file's imports and tells which
    # *_launch.py files bind the launch entry point. Without it the launch
    # files are chosen and their actions named as before (by spelling).
    import launch_validator
except ImportError:  # pragma: no cover - ships next to this file
    launch_validator = None  # type: ignore[assignment]
finally:
    sys.path.pop(0)

try:
    import yaml  # type: ignore[import-untyped]  # noqa: F401 - read through source_encoding.load_yaml
    HAS_YAML = True
except ImportError:  # pragma: no cover - PyYAML is a declared runtime dependency
    HAS_YAML = False

__version__ = "0.5.0"

SKIP_DIRS = {"build", "install", "log", ".git", "__pycache__", "node_modules", ".venv", "venv",
             ".tox", ".pytest_cache", ".mypy_cache"}
# The limits of a run with a deadline, such as the hooks'. --full lifts the first two;
# the size limit of one file always holds.
MAX_PACKAGES = 200
MAX_FILES_PER_PACKAGE = 300
MAX_FILE_BYTES = 512 * 1024
# Files that make colcon skip their directory and everything under it, and how
# colcon tests for each: colcon-core takes a COLCON_IGNORE that is a broken
# link too, colcon-ros follows links for the other two.
IGNORE_MARKERS = (("COLCON_IGNORE", os.path.lexists), ("AMENT_IGNORE", os.path.exists),
                  ("CATKIN_IGNORE", os.path.exists))
# Unreadable files and copies of one package named in a note; the CLI lists every unreadable file.
UNREAD_SHOWN = 5
DUPLICATES_SHOWN = 5
# The share of a deadline the search for packages may use; the checks get the rest.
SEARCH_SHARE = 0.5
# Directories a launch file commonly loads from the installed share directory.
RESOURCE_DIRS = ("launch", "config", "params", "rviz", "urdf", "maps", "worlds", "meshes",
                 "description")
# Imports that are ROS packages by name. Interface packages follow a naming
# rule; the rest is a short list of libraries that are always separate packages.
ROS_IMPORTS = {"rclpy", "tf2_ros", "tf2_geometry_msgs", "cv_bridge", "message_filters",
               "image_transport", "rclpy_action"}
INTERFACE_SUFFIXES = ("_msgs", "_srvs", "_interfaces")
# Python modules whose ROS package has another name.
PROVIDED_BY = {"tf2_ros": {"tf2_ros", "tf2_ros_py"}}
# A test dependency is still a declaration: the package says it knows the name.
DEPEND_TAGS = ("depend", "exec_depend", "build_depend", "build_export_depend", "run_depend",
               "test_depend")
# Interface packages rclpy itself depends on. A package that declares rclpy
# gets them with it, so importing them is not an undeclared dependency.
WITH_RCLPY = {"rcl_interfaces", "builtin_interfaces", "action_msgs", "unique_identifier_msgs",
              "rosgraph_msgs", "lifecycle_msgs", "service_msgs", "type_description_interfaces"}
# Parameters every node has without declaring them in its own source.
# Third-party modules and the rosdep key that installs them (rosdistro,
# rosdep/python.yaml). The second item is what a declared dependency contains
# when it provides the module under another key.
ROSDEP_KEYS = {
    "yaml": ("python3-yaml", ("yaml",)),
    "numpy": ("python3-numpy", ("numpy",)),
    "cv2": ("python3-opencv", ("opencv", "cv_bridge")),
    "scipy": ("python3-scipy", ("scipy",)),
    "serial": ("python3-serial", ("serial",)),
    "requests": ("python3-requests", ("requests",)),
    "matplotlib": ("python3-matplotlib", ("matplotlib",)),
    "PIL": ("python3-pil", ("pil", "pillow", "imaging")),
    "psutil": ("python3-psutil", ("psutil",)),
    "transforms3d": ("python3-transforms3d", ("transforms3d", "tf_transformations")),
    "lxml": ("python3-lxml", ("lxml",)),
    "netifaces": ("python3-netifaces", ("netifaces",)),
    "pydot": ("python3-pydot", ("pydot",)),
    "smbus": ("python3-smbus", ("smbus",)),
    "zmq": ("python3-zmq", ("zmq",)),
    "websockets": ("python3-websockets", ("websockets",)),
    "pandas": ("python3-pandas", ("pandas",)),
    "shapely": ("python3-shapely", ("shapely",)),
    "sklearn": ("python3-sklearn", ("sklearn", "scikit")),
    "skimage": ("python3-skimage", ("skimage", "scikit")),
    "jinja2": ("python3-jinja2", ("jinja",)),
    "h5py": ("python3-h5py", ("h5py",)),
    "pexpect": ("python3-pexpect", ("pexpect",)),
}
# What a package that declares rclpy gets with it: rclpy depends on
# python3-yaml, and the generated Python messages depend on python3-numpy.
KEYS_WITH_RCLPY = {"yaml", "numpy"}
IMPLICIT_PARAMETERS = {"use_sim_time", "qos_overrides", "start_type_description_service"}
LIFECYCLE_MARKERS = ("LifecycleNode", "lifecycle_manager", "ChangeState", "lifecycle_msgs",
                     "change_state", "EmitEvent", "autostart")
SPIN_CALLS = {"spin", "spin_once", "spin_until_future_complete"}
# Parameter names of rclpy.node.Node methods: the union over Humble, Jazzy,
# Kilted, Lyrical and Rolling. A keyword outside the set exists in none of them.
RCLPY_KEYWORDS = {
    "create_timer": {"timer_period_sec", "callback", "callback_group", "clock", "autostart",
                     "timer_class"},
    "create_publisher": {"msg_type", "topic", "qos_profile", "callback_group", "event_callbacks",
                         "qos_overriding_options", "publisher_class"},
    "create_subscription": {"msg_type", "topic", "callback", "qos_profile", "callback_group",
                            "event_callbacks", "qos_overriding_options", "raw",
                            "content_filter_options", "subscription_class",
                            "acceptable_buffer_backends"},
    "create_service": {"srv_type", "srv_name", "callback", "qos_profile", "callback_group",
                       "service_class"},
    "create_client": {"srv_type", "srv_name", "qos_profile", "callback_group", "client_class"},
    "declare_parameter": {"name", "value", "descriptor", "ignore_override"},
}
# How many positional arguments rclpy passes to a callback, as (fewest, most)
# over the supported distributions. A subscription callback may take the
# message info from Jazzy on; a signature that only some distributions accept
# is not judged. A timer callback is called without arguments, except that
# from Kilted on a parameter annotated TimerInfo is filled in by keyword.
CALLBACK_ARGUMENTS = {
    "create_subscription": (2, "callback", 1, 2, "the message"),
    "create_timer": (1, "callback", 0, 0, "no argument"),
    "create_service": (2, "callback", 2, 2, "the request and the response"),
}
# Endpoint constructors: (index of the name, keyword of the name, index of the
# type, keyword of the type, kind, role).
ENDPOINTS = {
    "create_publisher": (1, "topic", 0, "msg_type", "topic", "offer"),
    "create_subscription": (1, "topic", 0, "msg_type", "topic", "use"),
    "create_service": (1, "srv_name", 0, "srv_type", "service", "offer"),
    "create_client": (1, "srv_name", 0, "srv_type", "service", "use"),
    "ActionServer": (2, "action_name", 1, "action_type", "action", "offer"),
    "ActionClient": (2, "action_name", 1, "action_type", "action", "use"),
}
# Members every generated interface class has besides its fields.
INTERFACE_MEMBERS = {"get_fields_and_field_types", "SLOT_TYPES", "Request", "Response", "Goal",
                     "Result", "Feedback", "Impl", "Event"}
TEXT_SUFFIXES = {".py", ".cpp", ".cc", ".cxx", ".hpp", ".hh", ".hxx", ".h", ".yaml", ".yml", ".xml", ".json"}


@dataclass
class Package:
    root: Path
    name: str
    depends: set = field(default_factory=set)
    setup_text: Optional[str] = None
    console_scripts: Optional[dict] = None  # None: not known; {}: known to be none
    entry_points_line: int = 1
    cmake_text: Optional[str] = None
    files: list = field(default_factory=list)
    truncated: bool = False  # more files than MAX_FILES_PER_PACKAGE: not all were read
    unlisted: bool = False  # a directory of the package could not be listed
    cut_short: bool = False  # the time ran out while its files were listed
    base: Optional[Path] = None  # the directory that was searched; paths are shown relative to it
    unit: Optional[Path] = None  # the workspace of the tree it belongs to (see unit_of)
    # (len(files), launch files) once every candidate was read (see launch_selection)
    launch_paths: Optional[tuple] = field(default=None, repr=False, compare=False)
    # entry module -> the code a launched node runs, read once in a run (see _node_program)
    programs: dict = field(default_factory=dict, init=False, repr=False, compare=False)
    # an import statement of a file -> the package files it reads, looked up once in a run (see _import_targets)
    imports: dict = field(default_factory=dict, init=False, repr=False, compare=False)
    # where a module of another package is found in a run (see _python_roots, _resolve_module)
    roots: tuple = field(default=((), ()), init=False, repr=False, compare=False)
    # <export><build_type> of package.xml: None when it names none, "" when those that ROS 2 may use are not
    # exactly one. colcon-ros builds by it (package_identification/ros.py); catkin_pkg leaves out one whose
    # condition is false, reads none as 'catkin' and more than one as invalid (package.py get_build_type).
    # Without one, the build file present decides here.
    build_type: Optional[str] = None


@dataclass
class Scope:
    """What a run left out, beyond its findings: for the CLI, which lists all of it.

    *pruned* names directories skipped on purpose (an ignore marker, --exclude,
    a link that leads outside the workspace); *unread* maps a file that could
    not be read or parsed to the reason.
    """
    pruned: list = field(default_factory=list)
    unread: dict = field(default_factory=dict)
    # What the package limit kept out of the search, to be counted later (see
    # count_unsearched). With defer_count, check_workspace() leaves the count
    # to its caller, which has work of its own to finish first.
    rest: list = field(default_factory=list)
    defer_count: bool = False
    # Called as progress(issues, skipped, packages) once the search is done and
    # after each package is checked, so that a caller can keep what was
    # finished if a later step stalls. It must copy what it keeps.
    progress: Optional[Callable] = None
    # folder -> the names in it (see _may_hold), listed once in a run.
    listed: dict = field(default_factory=dict, repr=False, compare=False)
    # What the run tells besides its findings and gaps: that the tree holds
    # several workspaces, how to check without the limits. Nothing in it
    # makes the result partial.
    info: list = field(default_factory=list)


# The Scope and the deadline a thread uses outside check_workspace(), which
# keeps its own per thread (see _LOCAL). Past the deadline no further file is
# parsed, so a check that reads many files ends near it, whichever check it is.
_SCOPE: Optional[Scope] = None
_DEADLINE: Optional[float] = None


@dataclass
class LaunchNode:
    file: Path
    line: int
    package: Optional[str]
    executable: Optional[str]
    name: Optional[str]
    name_given: bool
    namespace: Optional[str]
    parameters: list
    remappings: list
    lifecycle_action: bool
    names: Optional[object] = None  # the import table of the launch file (_launch_names)
    pushed: Optional[tuple] = ()  # the namespaces launch files of the package push, as tokens; None: not all are known
    name_open: bool = False  # another rule at the node may give it another name
    namespace_open: bool = False  # or another namespace


# A search under a deadline runs in a thread of its own (see _discover), which
# records into a Scope of its own: once the deadline has passed, what it still
# does cannot change what the run reports.
_LOCAL = threading.local()
_MISSING = object()


def _scope() -> Optional[Scope]:
    """The Scope this thread records into."""
    return getattr(_LOCAL, "scope", _SCOPE)


def _deadline() -> Optional[float]:
    """The deadline of the run this thread is in."""
    return getattr(_LOCAL, "deadline", _DEADLINE)


def _unread(path: Path, reason: str) -> None:
    """Record that *path* was looked at and could not be used, so a result is not taken as whole."""
    scope = _scope()
    if scope is not None:
        scope.unread.setdefault(str(path), reason)


def _read(path: Path) -> Optional[str]:
    """The text of *path*; None when it is missing, too large or unreadable (the last two are recorded)."""
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            _unread(path, f"larger than {MAX_FILE_BYTES // 1024} KiB" if MAX_FILE_BYTES >= 1024
                    else f"larger than {MAX_FILE_BYTES} bytes")
            return None
        raw = path.read_bytes()
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
        return None
    except OSError as exc:
        _unread(path, f"unreadable: {exc.strerror or type(exc).__name__}")
        return None
    try:
        # As Python reads a module (byte order mark, PEP 263 coding line) and
        # as ROS 2 reads the other files (UTF-8, a byte order mark is not text).
        return source_encoding.decode_path(path, raw)
    except source_encoding.DECODE_ERRORS as exc:
        _unread(path, source_encoding.reason(exc))
        return None


# What the system answers when nothing of a name is there or could be: a name
# in the source can be longer than a file name can be (EINVAL is Windows, for
# a character no file name has). Any other failure (a directory this user may
# not search) leaves open what is there.
_ABSENT = frozenset({errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENAMETOOLONG, errno.EINVAL})


def _found(path: Path, test: Callable[[int], bool] = lambda _mode: True) -> bool:
    """Whether *path* leads to something of the kind *test* asks for, or may.

    True as well when it cannot be told: the file is then read next, which
    records why it cannot be, or nothing is said about it. Path.is_file() and
    the like raise for both cases up to Python 3.13 and answer False for both
    from 3.14 on.
    """
    try:
        return test(os.stat(path).st_mode)
    except ValueError:  # a NUL or a character the file system cannot encode
        return False
    except OSError as exc:
        return exc.errno not in _ABSENT


def _real_path(path) -> Path:
    """Path(path).resolve(), which raises on a link that leads to itself up to Python 3.12."""
    return Path(os.path.realpath(path))


def _is_file(path: Path) -> bool:
    return _found(path, stat.S_ISREG)


def _is_dir(path: Path) -> bool:
    return _found(path, stat.S_ISDIR)


def _has_entry(folder: Path, start: str, end: str = "") -> bool:
    """Whether *folder* holds a name that begins with *start* and ends with *end*, or may."""
    try:
        names = os.listdir(folder)
    except ValueError:
        return False
    except OSError as exc:
        return exc.errno not in _ABSENT
    return any(name.startswith(start) and name[len(start):].endswith(end) for name in names)


def _source_tree(path: Optional[Path]) -> tuple:
    """(source, tree) of a Python file; a file that does not parse is recorded as unread."""
    if path is None or _expired(_deadline()):
        return None, None
    source = _read(path)
    tree = _parse(source)
    if source is not None and tree is None:
        _unread(path, "Python that does not parse")
    return source, tree


@functools.lru_cache(maxsize=4096)
def _parse(source: Optional[str]) -> Optional[ast.AST]:
    """The syntax tree of *source*. Cached by content: several checks read the same file."""
    if source is None:
        return None
    try:
        return ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):  # MemoryError: too deeply nested
        return None


@functools.lru_cache(maxsize=4096)
def _nodes(tree: ast.AST) -> tuple:
    """Every node of *tree*, walked once however many checks ask."""
    return tuple(ast.walk(tree))


def _text(value: ast.AST) -> Optional[str]:
    return value.value if isinstance(value, ast.Constant) and isinstance(value.value, str) else None


def _call_name(call: ast.Call) -> str:
    func = call.func
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def _keyword(call: ast.Call, name: str) -> Optional[ast.AST]:
    return next((kw.value for kw in call.keywords if kw.arg == name), None)


def _argument(call: ast.Call, index: int, name: str) -> Optional[ast.AST]:
    if len(call.args) > index:
        return call.args[index]
    return _keyword(call, name)


def _opaque(call: ast.Call) -> bool:
    """The call has *args or **kwargs, so its arguments cannot be read."""
    return (any(isinstance(arg, ast.Starred) for arg in call.args)
            or any(kw.arg is None for kw in call.keywords))


# ---------------------------------------------------------------- name binding

# The syntax this reading knows, by node class, with the fields it reads
# (Python Language Reference, "Execution model", "Binding of names", 3.10 to
# 3.14; PEP 572, 634, 695, 709). A node of a class that is not listed, or one
# whose field outside its list holds something, is syntax a later Python may
# bind names with: the scope it is in is not judged.
_BINDER_GRAMMAR = {
    "Module": ("body", "type_ignores"),
    "FunctionDef": ("name", "args", "body", "decorator_list", "returns", "type_comment", "type_params"),
    "AsyncFunctionDef": ("name", "args", "body", "decorator_list", "returns", "type_comment", "type_params"),
    "ClassDef": ("name", "bases", "keywords", "body", "decorator_list", "type_params"),
    "Return": ("value",), "Delete": ("targets",), "Assign": ("targets", "value", "type_comment"),
    "TypeAlias": ("name", "type_params", "value"), "AugAssign": ("target", "op", "value"),
    "AnnAssign": ("target", "annotation", "value", "simple"),
    "For": ("target", "iter", "body", "orelse", "type_comment"),
    "AsyncFor": ("target", "iter", "body", "orelse", "type_comment"),
    "While": ("test", "body", "orelse"), "If": ("test", "body", "orelse"),
    "With": ("items", "body", "type_comment"), "AsyncWith": ("items", "body", "type_comment"),
    "Match": ("subject", "cases"), "Raise": ("exc", "cause"),
    "Try": ("body", "handlers", "orelse", "finalbody"), "TryStar": ("body", "handlers", "orelse", "finalbody"),
    "Assert": ("test", "msg"), "Import": ("names",), "ImportFrom": ("module", "names", "level"),
    "Global": ("names",), "Nonlocal": ("names",), "Expr": ("value",), "Pass": (), "Break": (), "Continue": (),
    "BoolOp": ("op", "values"), "NamedExpr": ("target", "value"), "BinOp": ("left", "op", "right"),
    "UnaryOp": ("op", "operand"), "Lambda": ("args", "body"), "IfExp": ("test", "body", "orelse"),
    "Dict": ("keys", "values"), "Set": ("elts",), "ListComp": ("elt", "generators"),
    "SetComp": ("elt", "generators"), "DictComp": ("key", "value", "generators"),
    "GeneratorExp": ("elt", "generators"), "Await": ("value",), "Yield": ("value",), "YieldFrom": ("value",),
    "Compare": ("left", "ops", "comparators"), "Call": ("func", "args", "keywords"),
    "FormattedValue": ("value", "conversion", "format_spec"), "JoinedStr": ("values",),
    "Interpolation": ("value", "str", "conversion", "format_spec"), "TemplateStr": ("values",),
    "Constant": ("value", "kind"), "Attribute": ("value", "attr", "ctx"), "Subscript": ("value", "slice", "ctx"),
    "Starred": ("value", "ctx"), "Name": ("id", "ctx"), "List": ("elts", "ctx"), "Tuple": ("elts", "ctx"),
    "Slice": ("lower", "upper", "step"),
    "Load": (), "Store": (), "Del": (), "And": (), "Or": (),
    "Add": (), "Sub": (), "Mult": (), "MatMult": (), "Div": (), "Mod": (), "Pow": (), "LShift": (),
    "RShift": (), "BitOr": (), "BitXor": (), "BitAnd": (), "FloorDiv": (),
    "Invert": (), "Not": (), "UAdd": (), "USub": (),
    "Eq": (), "NotEq": (), "Lt": (), "LtE": (), "Gt": (), "GtE": (), "Is": (), "IsNot": (), "In": (), "NotIn": (),
    "comprehension": ("target", "iter", "ifs", "is_async"), "ExceptHandler": ("type", "name", "body"),
    "arguments": ("posonlyargs", "args", "vararg", "kwonlyargs", "kw_defaults", "kwarg", "defaults"),
    "arg": ("arg", "annotation", "type_comment"), "keyword": ("arg", "value"), "alias": ("name", "asname"),
    "withitem": ("context_expr", "optional_vars"), "match_case": ("pattern", "guard", "body"),
    "MatchValue": ("value",), "MatchSingleton": ("value",), "MatchSequence": ("patterns",),
    "MatchMapping": ("keys", "patterns", "rest"), "MatchClass": ("cls", "patterns", "kwd_attrs", "kwd_patterns"),
    "MatchStar": ("name",), "MatchAs": ("pattern", "name"), "MatchOr": ("patterns",),
    "TypeIgnore": ("lineno", "tag"), "TypeVar": ("name", "bound", "default_value"),
    "ParamSpec": ("name", "default_value"), "TypeVarTuple": ("name", "default_value"),
}
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _known_syntax(node: ast.AST) -> bool:
    """*node* is of a class the binder reads, with nothing in a field it does not read."""
    fields = _BINDER_GRAMMAR.get(type(node).__name__)
    return fields is not None and all(
        name in fields or getattr(node, name, None) in (None, [], ()) for name in node._fields)


@dataclass(eq=False)
class _Bindings:
    """The names one scope binds (Python Reference, "Binding of names").

    *local* holds every name bound in the scope, *value_bound* those bound
    to a value (not only annotated or deleted). *unknown* is set when the
    scope holds syntax the binder does not read: nothing about it is judged.
    """
    node: ast.AST
    kind: str  # module, function, lambda, class, comprehension
    parent: Optional["_Bindings"] = None
    params: set = field(default_factory=set)
    local: set = field(default_factory=set)
    value_bound: set = field(default_factory=set)
    global_decl: set = field(default_factory=set)
    nonlocal_decl: set = field(default_factory=set)
    star_import: bool = False
    dynamic_namespace: bool = False
    unknown: bool = False
    count: dict = field(default_factory=dict)
    assigned: dict = field(default_factory=dict)
    # Names a scope that is not judged declares global or nonlocal here.
    unresolvable: set = field(default_factory=set)

    def bind(self, name: str, value: bool = True) -> None:
        self.local.add(name)
        self.count[name] = self.count.get(name, 0) + 1
        if value:
            self.value_bound.add(name)

    def single_value(self, name: str) -> Optional[ast.AST]:
        """The value of the one `name = value` that binds *name* here, when nothing else binds it."""
        values = self.assigned.get(name, [])
        if self.unknown or name in self.unresolvable or self.count.get(name) != 1 or len(values) != 1:
            return None
        return values[0]


def _bind_parameters(arguments: ast.arguments, scope: _Bindings, outer: _Bindings, stack: list) -> None:
    for item in [arguments] + arguments.posonlyargs + arguments.args + arguments.kwonlyargs + [
            item for item in (arguments.vararg, arguments.kwarg) if item is not None]:
        if not _known_syntax(item):
            scope.unknown = outer.unknown = True
    for item in arguments.posonlyargs + arguments.args + arguments.kwonlyargs + [
            item for item in (arguments.vararg, arguments.kwarg) if item is not None]:
        scope.params.add(item.arg)
        scope.bind(item.arg)
        if item.annotation is not None:
            stack.append((item.annotation, outer))
    stack.extend((item, outer) for item in arguments.defaults + arguments.kw_defaults if item is not None)


def _bind_type_params(node: ast.AST, scope: _Bindings, stack: list) -> None:
    for item in getattr(node, "type_params", None) or []:
        if not _known_syntax(item):
            scope.unknown = True
        scope.params.add(item.name)
        scope.bind(item.name)
        stack.extend((child, scope) for child in ast.iter_child_nodes(item))


def _walrus_scope(scope: _Bindings) -> _Bindings:
    while scope.kind == "comprehension" and scope.parent is not None:
        scope = scope.parent
    return scope


def _visit_binding(node: ast.AST, scope: _Bindings, records: dict, stack: list) -> None:
    """Record what *node* binds in *scope* and queue its parts with the scope each is evaluated in."""
    if isinstance(node, ast.Name):
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            scope.bind(node.id, isinstance(node.ctx, ast.Store))
        return
    if isinstance(node, (_FUNCTIONS + (ast.ClassDef, ast.Lambda))):
        kind = "class" if isinstance(node, ast.ClassDef) else (
            "lambda" if isinstance(node, ast.Lambda) else "function")
        inner = records[id(node)] = _Bindings(node, kind, scope)
        if not isinstance(node, ast.Lambda):
            scope.bind(node.name)
            stack.extend((item, scope) for item in node.decorator_list)
            _bind_type_params(node, inner, stack)
        if isinstance(node, ast.ClassDef):
            stack.extend((item, scope) for item in node.bases + node.keywords)
        else:
            _bind_parameters(node.args, inner, scope, stack)
            if not isinstance(node, ast.Lambda) and node.returns is not None:
                stack.append((node.returns, scope))
        body = [node.body] if isinstance(node, ast.Lambda) else node.body
        stack.extend((item, inner) for item in body)
        return
    if isinstance(node, _COMPREHENSIONS):
        inner = records[id(node)] = _Bindings(node, "comprehension", scope)
        for index, generator in enumerate(node.generators):
            if not _known_syntax(generator):
                inner.unknown = True
            stack.append((generator.iter, scope if index == 0 else inner))
            stack.extend((item, inner) for item in [generator.target] + generator.ifs)
        parts = [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
        stack.extend((item, inner) for item in parts)
        return
    if isinstance(node, ast.NamedExpr):
        if isinstance(node.target, ast.Name):
            _walrus_scope(scope).bind(node.target.id)
        stack.append((node.value, scope))
        return
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        for alias in node.names:
            if not _known_syntax(alias):
                scope.unknown = True
            if alias.name == "*":
                scope.star_import = True
            else:
                scope.bind(alias.asname or alias.name.split(".")[0])
        return
    if isinstance(node, ast.Global):
        scope.global_decl.update(node.names)
        return
    if isinstance(node, ast.Nonlocal):
        scope.nonlocal_decl.update(node.names)
        return
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is None:
        scope.bind(node.target.id, value=False)  # a bare annotation makes the name local, bound to nothing
        stack.append((node.annotation, scope))
        return
    if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
        scope.assigned.setdefault(node.targets[0].id, []).append(node.value)
    name = getattr(node, "name", None) if isinstance(node, (
        ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) else getattr(node, "rest", None) if isinstance(
        node, ast.MatchMapping) else None
    if isinstance(name, str):
        scope.bind(name)
    stack.extend((child, scope) for child in ast.iter_child_nodes(node))


def _enclosing_function(scope: _Bindings, name: str) -> Optional[_Bindings]:
    """The scope a `nonlocal name` in *scope* refers to."""
    outer = scope.parent
    while outer is not None and outer.kind != "module":
        if outer.kind != "class" and name in outer.local - outer.global_decl - outer.nonlocal_decl:
            return outer
        outer = outer.parent
    return None


@functools.lru_cache(maxsize=4096)
def _scope_bindings(tree: ast.AST) -> dict:
    """id(scope node) -> _Bindings for the module and every scope in it."""
    module = _Bindings(tree, "module")
    records = {id(tree): module}
    scopes: dict = {}  # id(node) -> the scope it is evaluated in
    stack: list = [(item, module) for item in getattr(tree, "body", [])]
    if not _known_syntax(tree):
        module.unknown = True
    while stack:
        node, scope = stack.pop()
        if not _known_syntax(node):
            scope.unknown = True
        _visit_binding(node, scope, records, stack)
        scopes[id(node)] = scope
        if isinstance(node, ast.NamedExpr):
            scopes[id(node.target)] = _walrus_scope(scope)
    for scope in list(records.values()):
        for name in scope.global_decl | scope.nonlocal_decl:
            target = module if name in scope.global_decl else _enclosing_function(scope, name)
            if target is None:
                continue
            if scope.unknown:
                target.unresolvable.add(name)
            if name in scope.local:
                target.bind(name, name in scope.value_bound)
                target.count[name] += scope.count.get(name, 1) - 1
            scope.local.discard(name)
            scope.value_bound.discard(name)
    for scope in list(records.values()):
        if scope.unknown and scope.kind == "comprehension":
            # A walrus binds in the function or module around it.
            _walrus_scope(scope).unknown = True
    module.dynamic_namespace = _dynamic_namespace(tree, records, scopes)
    return records


def _bindings(tree: ast.AST, node: ast.AST) -> Optional[_Bindings]:
    """The names the scope of *node* (a module, def, class, lambda or comprehension) binds, None when not judged."""
    record = _scope_bindings(tree).get(id(node))
    return None if record is None or record.unknown else record


def _resolve(scope: _Bindings, name: str) -> Optional[_Bindings]:
    """The scope a use of *name* in *scope* reads it from (LEGB), else None.

    None also when a scope the lookup passes through is not judged, or the
    name is bound nowhere (a builtin, or undefined).
    """
    start = scope
    current: Optional[_Bindings] = scope
    while current is not None:
        if current.unknown or name in current.unresolvable:
            return None
        if name in current.global_decl:
            current = start
            while current.parent is not None:
                current = current.parent
            return None if current.unknown or name in current.unresolvable else (
                current if name in current.local else None)
        if name in current.nonlocal_decl:
            return _enclosing_function(current, name)
        if name in current.local and (current is start or current.kind != "class"):
            return current
        current = current.parent
    return None


# Where a value is in what an expression yields is a tuple of steps, outermost first: () is the
# value itself, (1,) the second item of a tuple, (None, 1) the second item of some item. These
# calls of a container's method, or of a builtin given a container, take off the first step and
# put these in its place.
_ITEM_METHODS: dict = {"copy": (None,), "get": (), "items": (None, 1), "pop": (), "popitem": (1,),
                       "setdefault": (), "values": (None,)}
_ITEM_BUILTINS: dict = {"dict": (None,), "enumerate": (None, 1), "filter": (None,), "iter": (None,), "list": (None,),
                        "next": (), "reversed": (None,), "set": (None,), "sorted": (None,), "tuple": (None,)}
_FOLLOWED_STEPS = 4  # deeper containers are not followed


def _followed(tree: ast.AST, records: dict, scopes: dict, sources: list) -> set:
    """The ids of the expressions that may yield the very value one of *sources* yields.

    The value is followed into names (each in the scope that binds it),
    attributes (by their name, of any object), containers and loops, and
    through the parameters and return values of the file's own defs. Which
    of several bindings of a name in one scope is in force is not worked
    out. An attribute or an item of the value, a copy, or what other code
    makes of it, is something else.
    """
    if not sources:
        return set()
    parents = _parents(tree)
    loads: dict = {}  # variable -> the expressions that read it
    functions: dict = {}  # name -> the defs a call of it runs
    position: dict = {}  # id(expression) -> its index in a tuple, a list or the arguments of a call
    found: dict = {}  # id(expression), variable or argument -> the places (see above) the value may have in it
    pending: list = [(node, ()) for node in sources]

    def variable(name: str, scope: Optional[_Bindings]) -> tuple:
        return id(_resolve(scope, name) if scope is not None else None), name

    def place_of(key, place: tuple) -> Optional[tuple]:
        """*place*, recorded for *key*; None when it is known or too deep. Of many places only the depth is kept."""
        known = found.setdefault(key, set())
        if len(known) > 2 * _FOLLOWED_STEPS:
            place = (None,) * len(place)
        if place in known or len(place) > _FOLLOWED_STEPS:
            return None
        known.add(place)
        return place

    def keep(key, where: tuple) -> None:
        place = place_of(key, where)
        if place is not None:
            pending.extend((node, place) for node in loads.get(key, ()))

    def store(target: ast.AST, place: tuple) -> None:
        if isinstance(target, (ast.Tuple, ast.List)):
            if place:
                exact = place[0] is not None and not any(isinstance(item, ast.Starred) for item in target.elts)
                for item in target.elts[place[0]:place[0] + 1] if exact else target.elts:
                    store(item, place[1:])
            return
        while isinstance(target, (ast.Subscript, ast.Starred, ast.Call)):
            place = place if isinstance(target, ast.Call) else (None,) + place
            target = target.func if isinstance(target, ast.Call) else target.value
        if isinstance(target, ast.Attribute):
            keep(target.attr, place)
        elif isinstance(target, ast.Name):
            scope = scopes.get(id(target))
            keep(variable(target.id, scope), place)
            if scope is not None and scope.kind == "class":
                keep(target.id, place)

    def hand(call: ast.Call, argument, place: tuple) -> None:
        """*call* gets the value, at *place*, in the argument *argument*: an index, a keyword or None (not known)."""
        name = _call_name(call)
        if name == "cast":
            pending.append((call, place))
        elif isinstance(call.func, ast.Attribute) and name in ("add", "append", "appendleft", "insert", "setdefault"):
            store(call.func.value, (None,) + place)
        elif place and isinstance(call.func, ast.Attribute) and name in ("extend", "update"):
            store(call.func.value, (None,) + place[1:])
        elif place and name in _ITEM_BUILTINS:
            pending.append((call, _ITEM_BUILTINS[name] + place[1:]))
        elif place and name == "zip":
            pending.append((call, (None, argument) + place[1:]))
        called = isinstance(call.func, ast.Attribute), name, argument
        if place_of(called, place) is None:
            return  # these defs were given it there already
        for function in functions.get(name, ()):
            method = isinstance(parents[id(function)], ast.ClassDef) and (called[0] or function.name != name)
            parameter = _parameter_at(function, argument, method)
            if parameter is not None:
                keep(variable(parameter, records[id(function)]), place)

    for node in _nodes(tree):
        if isinstance(node, (ast.Name, ast.Attribute)):
            if isinstance(node.ctx, ast.Load) or isinstance(parents.get(id(node)), ast.AugAssign):
                loads.setdefault(node.attr if isinstance(node, ast.Attribute) else variable(
                    node.id, scopes.get(id(node))), []).append(node)
        elif isinstance(node, _FUNCTIONS):
            functions.setdefault(node.name, []).append(node)
        elif isinstance(node, ast.ClassDef):  # a call of the class runs its __init__
            functions.setdefault(node.name, []).extend(
                item for item in node.body if isinstance(item, _FUNCTIONS) and item.name == "__init__")
        elif isinstance(node, (ast.Tuple, ast.List, ast.Call)):
            items = node.args if isinstance(node, ast.Call) else node.elts
            if not any(isinstance(item, ast.Starred) for item in items):
                position.update((id(item), index) for index, item in enumerate(items))
    while pending:
        node, place = pending.pop()
        place = place_of(id(node), place)
        parent = parents.get(id(node))
        if place is None or parent is None:
            continue
        if isinstance(parent, _COMPREHENSIONS + (ast.Tuple, ast.List, ast.Set, ast.Dict)):
            pending.append((parent, (position.get(id(node)),) + place))
        elif isinstance(parent, (ast.IfExp, ast.BoolOp, ast.Lambda, ast.Await)) or (
                isinstance(parent, ast.Call) and parent.func is node):  # what a def of this name returns
            pending.append((parent, place))
        elif isinstance(parent, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and parent.value is node:
            for target in parent.targets if isinstance(parent, ast.Assign) else [parent.target]:
                store(target, place)
            if isinstance(parent, ast.NamedExpr):
                pending.append((parent, place))
        elif isinstance(parent, (ast.Return, ast.Yield)):
            function = _enclosing(tree, parent, _FUNCTIONS)
            if function is not None:
                place = place if isinstance(parent, ast.Return) else (None,) + place
                keep(variable(function.name, scopes.get(id(function))), place)  # type: ignore[attr-defined]
                keep(function.name, place)  # type: ignore[attr-defined]
        elif isinstance(parent, ast.Call):
            hand(parent, position.get(id(node)), place)
        elif isinstance(parent, ast.keyword) and isinstance(parents[id(parent)], ast.Call):
            hand(parents[id(parent)], parent.arg, place)
        elif not place:
            continue  # an attribute or an item of the value
        elif isinstance(parent, ast.Starred):
            pending.append((parent, place[1:]))
        elif isinstance(parent, (ast.For, ast.AsyncFor, ast.comprehension)) and parent.iter is node:
            store(parent.target, place[1:])
        elif isinstance(parent, ast.withitem) and parent.optional_vars is not None:  # a def that yields it
            store(parent.optional_vars, place[1:])
        elif isinstance(parent, ast.Subscript) and parent.value is node:
            index = parent.slice.value if isinstance(parent.slice, ast.Constant) else None
            if isinstance(parent.slice, ast.Slice):
                pending.append((parent, (None,) + place[1:]))
            elif None in (index, place[0]) or index == place[0]:
                pending.append((parent, place[1:]))
        elif isinstance(parent, ast.Attribute) and parent.attr in _ITEM_METHODS:
            call = parents[id(parent)]
            if isinstance(call, ast.Call) and call.func is parent:
                pending.append((call, _ITEM_METHODS[parent.attr] + place[1:]))
    return {key for key, places in found.items() if isinstance(key, int) and () in places}


_NAMESPACE_WRITES = {"update", "setdefault", "__setitem__", "pop", "popitem", "clear", "__delitem__", "__ior__"}


def _dynamic_namespace(tree: ast.AST, records: dict, scopes: dict) -> bool:
    """The module's names can be written by code (exec, globals(), sys.modules, setattr on a module, __getattr__).

    What such code adds is not on any line of the file, so the names the
    module defines are not known from it. The rule is syntactic and follows
    no binding, but for one case below. An expression that yields the
    module's namespace or the module object makes the names unknown unless it
    stands where it can only be read. Such expressions are globals(),
    sys.modules, an item or .get() of it (`sys` and `modules` under any
    import name), importlib.import_module() or __import__() of __name__, a
    frame's f_globals, and the __dict__ or vars() of a module among them. A
    place that only reads is an item or attribute that is loaded, but not a
    method that writes; `in` or another comparison; iteration; `*` and `**`;
    a test; an f-string or `%` formatting; an argument of a builtin that
    cannot write what it is handed (print, len, dict, sorted, getattr,
    hasattr, ...). Stored, returned, put in a container or handed to other
    code, the value counts as written, whatever is done with it later:
    `this = sys.modules[__name__]` followed by reads only, or
    `typing.get_type_hints(cls, globals())`, leaves the names unknown. This
    release withholds the findings that need the names of such a module
    rather than judge what the code does with them.

    A module imported by a computed name is most often another one (a plugin),
    and inspect.getmodule() may yield any: storing it or handing it on does not
    count, writing it on the spot does.

    Module-level vars() and locals() without arguments count only when written
    on the spot: an item stored or deleted, or a method that writes called on
    it. The __dict__ or vars() of what may be a module counts when written on
    the spot or through what holds it (_followed). setattr() on what may be a
    module counts too: the module may import itself by its own dotted name
    (`from pkg import mod` in pkg/mod.py), which the file alone does not tell.
    What may be a module is a name an import binds, a name bound nowhere, a call
    that yields one (imports_module) and what holds it (_followed); setattr() on
    another object (self, a message) writes no name of the module.
    """
    module = records[id(tree)]
    if "__getattr__" in module.value_bound:
        return True  # PEP 562: any attribute may exist

    def builtin(node: ast.AST, wanted) -> bool:
        if isinstance(node, ast.Attribute):  # builtins.exec
            return node.attr in wanted and isinstance(node.value, ast.Name) and node.value.id in names["builtins"]
        return isinstance(node, ast.Name) and node.id in wanted and node.id not in module.local

    def own_dictionary(node: Optional[ast.AST]) -> bool:
        """A dictionary the file makes: a display, a dict() call, or a name whose one value is one."""
        if isinstance(node, ast.Name):
            scope = _resolve(scopes[id(node)], node.id) if id(node) in scopes else None
            node = scope.single_value(node.id) if scope is not None else None
        return isinstance(node, ast.Dict) or isinstance(node, ast.Call) and builtin(node.func, ("dict",))

    def imports_module(node: ast.AST) -> bool:
        """A call of importlib.import_module(), __import__() or inspect.getmodule()."""
        if not isinstance(node, ast.Call):
            return False
        func = node.func
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and any(
                func.value.id in names[owner] and func.attr == name
                for owner, name in (("importlib", "import_module"), ("inspect", "getmodule"))):
            return True
        return builtin(func, ("__import__",)) or isinstance(func, ast.Name) and (
            func.id in names["importlib.import_module"] or func.id in names["inspect.getmodule"])

    def may_be_module(node: ast.AST) -> bool:
        # A name an import binds in any scope, or a name bound nowhere in the
        # file (a builtin, or what a star import brings), or what holds a module.
        return isinstance(node, ast.Name) and (node.id in imported or node.id not in bound) or (
            imports_module(node) or id(node) in held)

    def takes(kind: str, attr: str) -> bool:
        """Taking the attribute *attr* of a value of *kind* writes it, or hands on what may."""
        if kind in ("module", "computed"):
            return attr in ("__setattr__", "__delattr__")
        if kind == "modules":  # every other method of sys.modules hands on modules
            return attr not in ("keys", "__contains__", "__len__", "__iter__")
        return attr in _NAMESPACE_WRITES

    def module_level(node: ast.AST) -> bool:
        """No def, class or lambda holds *node*; worked out once per node however many ask."""
        path = []
        while id(node) not in level:
            path.append(node)
            node = parents[id(node)]
        for item in reversed(path):
            level[id(item)] = level[id(node)] and not isinstance(node, _FUNCTIONS + (ast.ClassDef, ast.Lambda))
            node = item
        return level[id(node)]

    def written(node: ast.AST, kind: str) -> bool:
        """The value of *node*, of *kind*, is written where it stands or goes where it may be."""
        if kind == "vars()" and not module_level(node):
            return False  # the names of a function or a class
        parent = parents.get(id(node))
        if isinstance(parent, ast.Subscript) and parent.value is node:
            return not isinstance(parent.ctx, ast.Load)
        if isinstance(parent, ast.Attribute):
            return not isinstance(parent.ctx, ast.Load) or takes(kind, parent.attr)
        if isinstance(parent, ast.AugAssign) and parent.target is node:
            return True  # names |= {...}
        if isinstance(parent, ast.Call) and builtin(parent.func, ("getattr",)) and len(parent.args) > 1 and (
                parent.args[0] is node and _text(parent.args[1]) is not None):
            return takes(kind, _text(parent.args[1]) or "")
        if kind in ("written", "vars()", "computed"):
            return False
        if isinstance(parent, ast.keyword):
            if parent.arg is None:
                return False  # **: a copy
            parent = parents.get(id(parent))  # the call it is handed to
        elif id(node) in unpacked or isinstance(parent, (
                ast.Compare, ast.Expr, ast.FormattedValue, ast.If, ast.While, ast.Assert)) or (
                isinstance(parent, ast.Starred) and isinstance(parent.ctx, ast.Load)) or (
                isinstance(parent, (ast.For, ast.AsyncFor, ast.comprehension)) and parent.iter is node) or (
                isinstance(parent, ast.IfExp) and parent.test is node) or (
                isinstance(parent, ast.UnaryOp) and isinstance(parent.op, ast.Not)) or (
                isinstance(parent, ast.BinOp) and kind == "namespace"):  # `text % globals()`, a new value
            return False
        return not (isinstance(parent, ast.Call) and (parent.func is node or builtin(parent.func, looking)))

    nodes = _nodes(tree)
    bound = {name for scope in records.values() for name in scope.local | scope.global_decl}
    # Builtins that write nothing of what they are handed: they look at it, or copy it.
    looking = _LOOKING_BUILTINS | {"vars", "dir", "__import__", "dict", "list", "tuple", "set", "frozenset",
                                   "sorted", "iter"}
    imported: set = set()  # the names imports bind, in any scope
    # The names these modules, sys.modules, importlib.import_module and inspect.getmodule go by in the file.
    names: dict = {"sys": {"sys"}, "sys.modules": set(), "importlib": {"importlib"}, "importlib.import_module": set(),
                   "inspect": {"inspect"}, "inspect.getmodule": set(), "builtins": {"builtins"}}
    writes = False  # the file calls setattr() or vars(), or takes a __dict__, of whatever object
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.asname or alias.name.split(".")[0])
                if alias.name in names and alias.asname:
                    names[alias.name].add(alias.asname)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                imported.add(alias.asname or alias.name)
                if node.module and not node.level and f"{node.module}.{alias.name}" in names:
                    names[f"{node.module}.{alias.name}"].add(alias.asname or alias.name)
        elif isinstance(node, ast.Attribute) and node.attr == "__dict__" or (
                isinstance(node, ast.Call) and node.args and _call_name(node) in ("setattr", "vars", "getattr")):
            writes = True
    held = _followed(tree, records, scopes, [node for node in nodes if writes and imports_module(node)])
    # id(expression) -> what it yields: "namespace" (a dict that is the module's names),
    # "modules" (sys.modules), "module" (the module object, or may be), "computed" (a module
    # imported by a computed name), "written" (the names of what may be a module: counts when
    # written), "vars()" (vars() or locals(): on the spot at module level, else not the module's)
    kinds: dict = {}
    found: list = []  # (expression, kind) in kinds
    taken: set = set()  # expressions another of these is taken from (`sys.modules` of `sys.modules[name]`)
    unpacked: set = set()  # values a dict display unpacks with **
    for node in reversed(nodes):  # the parts of an expression come before it
        kind, base = None, None
        if isinstance(node, ast.Dict):
            unpacked.update(id(value) for key, value in zip(node.keys, node.values) if key is None)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in names["sys.modules"]:
            kind = "modules"
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
            if node.attr == "modules" and isinstance(node.value, ast.Name) and node.value.id in names["sys"]:
                kind = "modules"
            elif node.attr == "f_globals":
                kind = "namespace"
            elif node.attr == "__dict__" and kinds.get(id(node.value)) == "module":
                kind, base = "namespace", node.value
            elif node.attr == "__dict__" and may_be_module(node.value):
                kind = "written"
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load) and (
                kinds.get(id(node.value)) == "modules"):
            kind, base = "module", node.value
        elif isinstance(node, ast.Call):
            func = node.func
            first = node.args[0] if node.args else next(
                (keyword.value for keyword in node.keywords if keyword.arg == "name"), None)
            if builtin(func, ("setattr",)) and node.args and may_be_module(node.args[0]):
                return True
            if builtin(func, ("exec",)):  # it writes the names it is given, else those of the module
                local_names = _argument(node, 2, "locals")
                if _opaque(node) or not own_dictionary(_argument(node, 1, "globals")) or (
                        local_names is not None and not own_dictionary(local_names)):
                    return True
            if builtin(func, ("globals",)) and not node.args and not node.keywords:
                kind = "namespace"
            elif builtin(func, ("vars", "locals")) and not node.args and not node.keywords:
                kind = "vars()"
            elif isinstance(func, ast.Attribute) and func.attr in ("get", "__getitem__") and (
                    kinds.get(id(func.value)) == "modules"):
                kind, base = "module", func.value
            elif first is not None and (builtin(func, ("vars",)) and len(node.args) == 1 or builtin(
                    func, ("getattr",)) and len(node.args) > 1 and _text(node.args[1]) == "__dict__"):
                if kinds.get(id(first)) == "module":
                    kind, base = "namespace", first
                elif may_be_module(first):
                    kind = "written"
            elif first is not None and _text(first) is None and imports_module(node):
                kind = "module" if isinstance(first, ast.Name) and first.id == "__name__" else "computed"
        if kind is not None:
            kinds[id(node)] = kind
            found.append((node, kind))
            if base is not None:
                taken.add(id(base))
    if not found:
        return False
    parents = _parents(tree)
    level = {id(tree): True}  # id(node) -> module_level(node)
    holding = _followed(tree, records, scopes, [node for node, kind in found if kind == "written"])
    found += [(node, "written") for node in nodes if id(node) in holding]
    return any(id(node) not in taken and written(node, kind) for node, kind in found)


def _dotted_name(node: ast.AST) -> Optional[str]:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return ".".join(reversed(parts))


# ---------------------------------------------------------------- discovery

def _expired(deadline: Optional[float]) -> bool:
    """*deadline* is a time.monotonic() value; None means no limit."""
    return deadline is not None and time.monotonic() >= deadline


def find_packages(root: Path) -> list:
    """ROS packages under *root*: directories that hold a package.xml."""
    return _discover(root)[0]


def _ignore_marker(directory: str) -> Optional[str]:
    """The colcon ignore file *directory* holds, if any."""
    for marker, exists in IGNORE_MARKERS:
        if exists(os.path.join(directory, marker)):
            return marker
    return None


def _normalized(paths) -> frozenset:
    """Exclusions as POSIX paths relative to the searched directory, without ./ or a trailing /."""
    found = set()
    for item in paths or ():
        text = str(item).replace("\\", "/").strip().strip("/")
        while text.startswith("./"):
            text = text[2:]
        if text and text != "." and ".." not in text.split("/"):
            found.add(text)
    return frozenset(found)


def _walk(root: Path, exclude: frozenset = frozenset(), pruned: Optional[list] = None):
    """Directories under *root* as (path, subdirectories, file names), parents first, like colcon.

    The caller may empty the subdirectory list to stop the descent. A directory
    that holds an ignore marker, is excluded by path or is a link that leads
    outside *root* is not entered, and *pruned* says so. A link inside *root* is
    followed once; each directory is entered once, however many links lead to
    it. At the top, src/ comes first: where a limit stops the search, the
    sources are what was searched. A directory that cannot be listed is recorded.
    """
    top = str(root)
    pruned = pruned if pruned is not None else []
    marker = _ignore_marker(top)
    if marker:
        pruned.append(f"./ ({marker})")
        return
    real_top = os.path.realpath(top)
    try:
        status = os.stat(top)
    except OSError:
        return
    seen = {(status.st_dev, status.st_ino)}
    stack = [top]
    while stack:
        current = stack.pop()
        try:
            device = os.stat(current).st_dev
            with os.scandir(current) as listing:
                entries = sorted(listing, key=lambda entry: entry.name)
        except OSError as exc:
            _unread(Path(current), f"directory that cannot be listed: {exc.strerror or type(exc).__name__}")
            continue
        dirs, names, kinds = [], [], {}
        for entry in entries:
            try:
                is_dir = entry.is_dir()
            except OSError:
                is_dir = False
            if not is_dir:
                names.append(entry.name)
            elif entry.name not in SKIP_DIRS and not entry.name.startswith("."):
                dirs.append(entry.name)
                kinds[entry.name] = entry
        if current == top and "src" in dirs:
            dirs.remove("src")
            dirs.insert(0, "src")
            if os.path.islink(os.path.join(top, "src")):
                # src/ leads to another directory here: that one is searched
                # first, under its own path.
                real = os.path.realpath(os.path.join(top, "src"))
                same = [name for name in dirs[1:] if os.path.realpath(os.path.join(top, name)) == real
                        and not os.path.islink(os.path.join(top, name))]
                if same:
                    dirs.remove(same[0])
                    dirs.insert(0, same[0])
        yield current, dirs, names
        children = {}

        def linked(name: str) -> bool:
            try:
                return kinds[name].is_symlink()
            except OSError:
                return False

        # Real directories first: a link that leads to one of them is the
        # second way there, and the directory keeps its own path.
        for name in sorted(dirs, key=linked):  # a stable sort: the order of the rest is kept
            path = os.path.join(current, name)
            relative = os.path.relpath(path, top).replace(os.sep, "/")
            if relative in exclude:
                pruned.append(f"{relative}/ (excluded)")
                continue
            marker = _ignore_marker(path)
            if marker:
                pruned.append(f"{relative}/ ({marker})")
                continue
            entry = kinds[name]
            try:
                if entry.is_symlink():
                    real = os.path.realpath(path)
                    if real != real_top and not real.startswith(real_top.rstrip(os.sep) + os.sep):
                        pruned.append(f"{relative}/ (a link to {real}, outside the workspace: not followed)")
                        continue
                    target = os.stat(path)
                    key = (target.st_dev, target.st_ino)
                else:
                    key = (device, entry.inode())
            except OSError:
                continue
            if key in seen:
                continue  # reached already through a link, or a loop
            seen.add(key)
            children[name] = path
        stack.extend(reversed([children[name] for name in dirs if name in children]))


def _discover(root: Path, deadline: Optional[float] = None, exclude=(), full: bool = False,
              pruned: Optional[list] = None, rest: Optional[list] = None) -> tuple:
    """(packages, notes). A note says where the search stopped short of the whole tree.

    Without *full* the search stops at MAX_PACKAGES. *rest*, when given, then
    receives what is needed to count, later and only while time is left, the
    package.xml files the search did not reach (see count_unsearched).

    With a *deadline* the search runs in a thread of its own and is left at the
    deadline, even while one listing of a slow disk keeps it waiting: the
    packages found by then are returned, and the one being listed is named as
    listed in part.
    """
    root = Path(root)
    exclude = _normalized(exclude)
    if deadline is None:
        packages: list = []
        notes: list = []
        _search(root, None, exclude, full, pruned, rest, packages, notes, {})
        return packages, _with_duplicates(packages, notes)
    own = Scope()
    found: list = []
    said: list = []
    left: list = []
    progress: dict = {"stop": False, "loading": None}

    def run() -> None:
        _LOCAL.scope = own
        _search(root, deadline, exclude, full, own.pruned, left, found, said, progress)

    progress["stop"] = not leave_at(deadline, run, "package search")
    packages, notes, loading = list(found), list(said), progress["loading"]
    scope = _scope()
    if scope is not None:
        for line in list(own.pruned):
            scope.pruned.append(line)
        for path, reason in dict(own.unread).items():
            scope.unread.setdefault(path, reason)
    if progress["stop"]:
        if loading is not None:
            shown = os.path.relpath(loading, root).replace(os.sep, "/")
            notes.append(f"time limit reached: the files of {root.name if shown == '.' else shown} were "
                         "only partly listed, and the package was not checked")
        cut = ("time limit reached while looking for packages: the directory tree was only partly searched")
        if cut not in notes:
            notes.append(cut)
    elif rest is not None and left:
        # The count resumes the search later: what it leaves out goes to the
        # thread's list, and from there to the run's.
        rest[:] = left + [own.pruned, len(own.pruned)]
    return packages, _with_duplicates(packages, notes)


def leave_at(deadline: float, work: Callable[[], None], name: str) -> bool:
    """Run *work* in a thread of its own until *deadline*; True when it finished.

    One call that keeps a slow disk waiting cannot be cut short from inside,
    so past the deadline the thread is left to itself (it holds nothing the
    caller reads afterwards without copying). An error *work* raises in time
    is raised here, as it would have been without the thread.
    """
    errors: list = []

    def run() -> None:
        try:
            work()
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=run, name=name, daemon=True)
    worker.start()
    worker.join(max(deadline - time.monotonic(), 0.0))
    if errors:
        raise errors[0]
    return not worker.is_alive()


def _search(root: Path, deadline: Optional[float], exclude: frozenset, full: bool, pruned: Optional[list],
            rest: Optional[list], packages: list, notes: list, progress: dict) -> None:
    """The search of _discover(), into *packages* and *notes*; it stops when progress["stop"] is set."""
    walker = _walk(root, exclude, pruned)
    for current, dirs, names in walker:
        if _expired(deadline) or progress.get("stop"):
            if not progress.get("stop"):
                notes.append("time limit reached while looking for packages: the directory tree was "
                             "only partly searched")
            break
        if "package.xml" not in names:
            continue
        if not full and len(packages) >= MAX_PACKAGES:
            notes.append(f"more than {MAX_PACKAGES} packages: only the first {MAX_PACKAGES} "
                         "were checked")
            _note_full_run(root, exclude, notes)
            if rest is not None:
                rest[:] = [walker, current, dirs]
            break
        progress["loading"] = current
        package = _load_package(Path(current), full=full, exclude=exclude, base=root, deadline=deadline)
        if progress.get("stop"):
            return  # left at the deadline: the caller has named this package
        progress["loading"] = None
        if package is None:
            continue
        dirs[:] = []  # a package does not contain packages
        if package.cut_short:
            # Checked against part of its files, a package would be held to
            # files it has: it is named as left out instead.
            notes.append(f"time limit reached: the files of {_shown(package, package.root)} were only "
                         "partly listed, and the package was not checked")
            notes.append("time limit reached while looking for packages: the directory tree was "
                         "only partly searched")
            break
        unit_of(package)
        packages.append(package)
        if package.truncated:
            notes.append(f"{_shown(package, package.root)}: more than {MAX_FILES_PER_PACKAGE} files; "
                         f"file discovery stopped at {MAX_FILES_PER_PACKAGE}, and the rest were not read")
            _note_full_run(root, exclude, notes)


def workspace_unit(base: Path, package_root: Path) -> Path:
    """The workspace a package belongs to, as far as a static check can tell.

    colcon builds what it finds below the directory it is started in, and a
    ROS 2 workspace keeps its packages in src/. A folder that holds several
    workspaces (worktrees side by side, each with its own src/) is not one
    workspace: the packages of each are compared only with each other. The
    unit is the first directory, from *base* down to the package, that has a
    src/ directory in it: *base* itself when it has one. A src/ further down
    (a repository with a src/ of its own, imported into a workspace) does not
    start another workspace. Without a src/ on the way the unit is *base*.
    This is an inference from the layout, not something colcon records.
    """
    try:
        parts = package_root.relative_to(base).parts
    except ValueError:
        return base
    for depth in range(len(parts)):  # the package directory itself is not looked at: its src/ holds sources
        candidate = base.joinpath(*parts[:depth])
        if os.path.isdir(candidate / "src"):
            return candidate
    return base


def unit_of(package: Package) -> Path:
    """workspace_unit() of a package found by a search; a package read alone is its own unit.

    Worked out once, when the package is found, so that every check of a run
    sees the same workspaces.
    """
    if package.unit is None:
        package.unit = workspace_unit(package.base if package.base is not None else package.root, package.root)
    return package.unit


def units(packages: list) -> dict:
    """{unit: [package, ...]}, in the order the packages were found."""
    grouped: dict = {}
    for package in packages:
        grouped.setdefault(unit_of(package), []).append(package)
    return grouped


UNITS_SHOWN = 6


def units_note(root: Path, packages: list) -> Optional[str]:
    """What to tell when the packages under *root* form more than one workspace; None for one.

    Information, not a gap: every package was still checked.
    """
    found = [Path(os.path.relpath(unit, root)).as_posix() for unit in units(packages)]
    if len(found) < 2:
        return None
    # The checked folder is a workspace of its own only with a src/; without one
    # it holds the packages that have no src/ on their path.
    loose = "." in found and not os.path.isdir(root / "src")
    named = [unit + "/" for unit in found if unit != "."] if loose else [
        "./" if unit == "." else unit + "/" for unit in found]
    listed = ", ".join(named[:UNITS_SHOWN]) + (
        f" and {len(named) - UNITS_SHOWN} others" if len(named) > UNITS_SHOWN else "")
    rest = ", and one for the packages outside them (./)" if loose else ""
    return (f"checked as {len(found)} separate workspaces, one for each folder with its own src/ ({listed}){rest}: "
            "package names, imports, interfaces and QoS are compared within each")


# The notes of a search that did not reach every package: a name that looks
# unique may have a second copy in what was not reached.
_SEARCH_CUT = re.compile(r"while looking for packages|^more than \d+ packages|were only partly listed")


def search_cut(notes: list) -> bool:
    """True when *notes* say the package search did not cover the whole tree."""
    return any(isinstance(note, str) and _SEARCH_CUT.search(note) is not None for note in notes)


def full_run_command(root: Path, exclude=()) -> str:
    """The command that checks *root* without the package and file-count limits, ready to paste."""
    words = ["python3", str(Path(__file__).resolve()), str(root)]
    for name in sorted(exclude):
        words += ["--exclude", name]
    return " ".join(shlex.quote(word) for word in words + ["--full"])


_FULL_RUN = "to check without the package and file-count limits"


# Past this, a command would not be shown whole: the exclusions are then named by their number.
FULL_RUN_ROOM = 600


def _note_full_run(root: Path, exclude, notes: list) -> None:
    """Once per run: how to check what a package or file-count limit left out (moved to Scope.info)."""
    command = full_run_command(root, exclude)
    if len(command) > FULL_RUN_ROOM and exclude and len(full_run_command(root)) <= FULL_RUN_ROOM:
        command = (f"{full_run_command(root)}, with --exclude DIR added for each of the {len(set(exclude))} "
                   "directories excluded now")
    note = (f"{_FULL_RUN} (the per-file size limit, ignore markers and exclusions still hold), run: "
            f"{command}")
    if note not in notes:
        notes.append(note)


def _with_duplicates(packages: list, notes: list) -> list:
    """*notes*, with a line for each package name that more than one directory of one workspace uses."""
    places_of: dict = {}
    for package in packages:
        places_of.setdefault((str(unit_of(package)), package.name), []).append(_shown(package, package.root))
    for (_unit, name), places in sorted(places_of.items(), key=lambda item: (item[0][1], item[0][0])):
        if len(places) > 1:
            listed = ", ".join(places[:DUPLICATES_SHOWN]) + (
                f" and {len(places) - DUPLICATES_SHOWN} others" if len(places) > DUPLICATES_SHOWN else "")
            notes.append(f"package name '{name}' is used by {len(places)} directories of one workspace "
                         f"({listed}): colcon cannot build or test them together; Python imports and "
                         "interface definitions that could come from any of the copies were not checked, the "
                         "other checks ran")
    return notes


def count_unsearched(root, scope: Scope, notes: list, deadline: Optional[float]) -> None:
    """Name, in the note of the package limit, the package.xml files the search did not reach.

    The files are counted, not read, so they are candidates; where the time
    runs out first, the count is a lower bound. Only time that is left is used:
    call this after everything else the run has to do. It counts once.
    """
    rest, scope.rest = scope.rest, []
    _count_rest(_real_path(root), rest[:3], notes, deadline)
    if len(rest) == 5:  # searched in a thread: its record of what was left out
        sink, copied = rest[3], rest[4]
        scope.pruned.extend(sink[copied:])


def _count_rest(root: Path, rest: list, notes: list, deadline: Optional[float]) -> None:
    head = f"more than {MAX_PACKAGES} packages:"
    index = next((number for number, note in enumerate(notes) if note.startswith(head)), None)
    if not rest or deadline is None or index is None:
        return
    walker, first, first_dirs = rest
    counts: dict = {}
    complete = True

    def top_of(path: str) -> str:
        return os.path.relpath(path, root).replace(os.sep, "/").split("/")[0]

    counts[top_of(first)] = 1
    first_dirs[:] = []
    state = {"stop": False}

    def count() -> None:
        nonlocal complete
        # The time is looked at after each directory is read; one read that
        # keeps a slow disk waiting is left at the deadline by leave_at().
        for current, dirs, names in walker:
            if state["stop"] or _expired(deadline):
                complete = False
                return
            if "package.xml" in names:
                counts[top_of(current)] = counts.get(top_of(current), 0) + 1
                dirs[:] = []

    if not leave_at(deadline, count, "package count"):
        state["stop"] = True
        complete = False
    finished = complete  # a thread left behind may still change complete; the note uses this
    tally = dict(counts)  # what was counted by the deadline; a thread left behind still adds to counts
    listed = ", ".join(f"{'' if finished else 'at least '}{count} in {name}/"
                       for name, count in sorted(tally.items(), key=lambda item: (-item[1], item[0])))
    notes[index] += (f"; not checked: {listed} (package.xml files counted, not read"
                     f"{'' if finished else '; the count stopped at the time limit'}). colcon skips a "
                     "directory that holds a COLCON_IGNORE file")


# The condition (REP 149) by which a manifest shared with ROS 1 keeps an element from ROS 2.
_ROS_1_ONLY = re.compile(r"""\s*\$ROS_VERSION\s*(?:==\s*["']?1["']?|!=\s*["']?2["']?)\s*""")


def _load_package(root: Path, full: bool = False, exclude: frozenset = frozenset(),
                  base: Optional[Path] = None, deadline: Optional[float] = None) -> Optional[Package]:
    """The package in *root*, or None. Past *deadline* its files are listed no further (cut_short)."""
    manifest = _read(root / "package.xml")
    if manifest is None:
        return None
    try:
        tree = ElementTree.fromstring(manifest)
    except ElementTree.ParseError:
        _unread(root / "package.xml", "XML that does not parse")
        return None
    if tree.tag.rsplit("}", 1)[-1] != "package" or any(
            not key.startswith("{") and key != "format" for key in tree.attrib):
        # Another kind of package.xml (PEAR and PECL write version= and
        # packagerversion= on <package>; catkin_pkg 1.1.1 package.py L587-594,
        # L730 refuses any root attribute but format): not a ROS package, and
        # nothing was left unread.
        return None
    name = (tree.findtext("name") or "").strip()
    if not name:
        _unread(root / "package.xml", "package.xml without a name")
        return None
    package = Package(root=root, name=name, base=base)
    for tag in DEPEND_TAGS:
        package.depends.update((item.text or "").strip() for item in tree.iter(tag))
    build_types = tree.findall("export/build_type")
    used = [(element.text or "").strip() for element in build_types
            if not _ROS_1_ONLY.fullmatch(element.get("condition", ""))]
    package.build_type = used[0] if len(used) == 1 else ("" if build_types else None)
    package.cmake_text = _read(root / "CMakeLists.txt")
    package.setup_text = _read(root / "setup.py")
    if package.setup_text is not None:
        package.console_scripts, package.entry_points_line = _console_scripts(package.setup_text)

    def unlisted(path: str, exc: OSError) -> None:
        package.unlisted = True
        _unread(Path(exc.filename or path), f"directory that cannot be listed: {exc.strerror or exc}")

    # A link to a directory is followed when it stays inside the workspace, as
    # the search follows it and colcon installs what it holds; each directory
    # is listed once, however many links lead to it. The links are followed
    # after the directories of the package itself, so a directory keeps its own
    # path, and a link to the package, to a directory that holds it or to
    # another package is not followed: their files are not this package's.
    top = os.path.realpath(base or root)
    own = os.path.realpath(root)
    scope = _scope()
    try:
        status = os.stat(root)
        seen = {(status.st_dev, status.st_ino)}
    except OSError:
        seen = set()
    stack: list = [str(root)]
    links: list = []
    while stack or links:
        if not stack:
            path, key = links.pop(0)
            if key not in seen:
                seen.add(key)
                stack.append(path)
            continue
        current = stack.pop()
        # A package of many directories on a slow disk must not use up the
        # time of the search, and with it the checks of the packages found first.
        if _expired(deadline):
            package.cut_short = True
            return package
        try:
            with os.scandir(current) as listing:
                entries = sorted(listing, key=lambda entry: entry.name)
        except OSError as exc:
            unlisted(current, exc)
            continue
        names, children = [], []
        for entry in entries:
            try:
                is_dir = entry.is_dir()
            except OSError:
                is_dir = False
            if not is_dir:
                names.append(entry.name)
                continue
            if entry.name in SKIP_DIRS or entry.name.startswith("."):
                continue
            path = os.path.join(current, entry.name)
            relative = os.path.relpath(path, base or root).replace(os.sep, "/")
            if relative in exclude:
                if scope is not None:
                    scope.pruned.append(f"{relative}/ (excluded)")
                continue
            try:
                if entry.is_symlink():
                    real = os.path.realpath(path)
                    if real != top and not real.startswith(top.rstrip(os.sep) + os.sep):
                        reason = "outside the workspace"
                    elif real == own or own.startswith(real.rstrip(os.sep) + os.sep):
                        reason = "which holds this package"
                    elif os.path.isfile(os.path.join(real, "package.xml")):
                        reason = "another package"
                    else:
                        target = os.stat(path)
                        links.append((path, (target.st_dev, target.st_ino)))
                        continue
                    if scope is not None:
                        scope.pruned.append(f"{relative}/ (a link to {real}, {reason}: not followed)")
                    continue
                key = (entry.stat(follow_symlinks=False).st_dev, entry.inode())
            except OSError:
                continue
            if key not in seen:
                seen.add(key)
                children.append(path)
        for name in names:
            # Counted per file: one directory may hold more than the whole limit.
            if not full and len(package.files) >= MAX_FILES_PER_PACKAGE:
                package.truncated = True
                return package
            package.files.append(Path(current) / name)
        stack.extend(reversed(children))
    return package


def _setup_call(tree: ast.AST) -> Optional[ast.Call]:
    return next((call for call in _nodes(tree) if isinstance(call, ast.Call) and _call_name(call) == "setup"), None)


def _literal_mapping(node: ast.Dict, names: Optional[dict] = None, depth: int = 3,
                     read: Optional[dict] = None) -> tuple:
    """({key: value node}, opaque) for a dict display, read as Python builds it.

    Items are read left to right and a later key replaces an earlier one; a
    `**` operand that is a dict display, or a name *names* gives one for, is
    read in place. A `**` operand of any other kind, or a key that is not a
    literal and may be a script group, may set any key: what was known before
    it is dropped and it is put in the set *opaque*, while the literal keys
    after it are known again (Python Reference, "Dictionary displays").
    *read* keeps what each dict gave: few lines can name one many times over.
    """
    known: dict = {}
    opaque: set = set()
    read = {} if read is None else read
    for key, value in zip(node.keys, node.values):
        if key is None:
            left = depth
            if isinstance(value, ast.Name) and depth:
                named = (names or {}).get(value.id)
                value, left = (named, depth - 1) if isinstance(named, ast.Dict) else (value, depth)
            if isinstance(value, ast.Dict):
                if (id(value), left) not in read:
                    read[id(value), left] = _literal_mapping(value, names, left, read)
                inner, unread = read[id(value), left]
                if unread:
                    known, opaque = {}, opaque | unread
                known.update(inner)
            else:
                known, opaque = {}, opaque | {value}
        elif isinstance(key, ast.Constant):
            if isinstance(key.value, str):
                known[key.value] = value
        elif not _holds_a_dot(key):
            known, opaque = {}, opaque | {key}
    return known, opaque


def _holds_a_dot(key: ast.AST) -> bool:
    """Whether a computed key has a "." written in it, as f'{package_name}.plugins' does: no script group has one."""
    pieces = [piece for part in _added(key) for piece in (part.values if isinstance(part, ast.JoinedStr) else [part])]
    return any("." in (_text(piece) or "") for piece in pieces)


def _script_entries(value: ast.AST) -> Optional[dict]:
    """{name: (module, function)} of a literal list of 'name = module:function', else None."""
    if not isinstance(value, (ast.List, ast.Tuple)):
        return None
    scripts = {}
    for item in value.elts:
        match = re.fullmatch(r"\s*([\w.-]+)\s*=\s*([\w.]+)\s*:\s*(\w+)\s*", _text(item) or "")
        if match is None:
            return None
        scripts[match.group(1)] = (match.group(2), match.group(3))
    return scripts


# The keywords of setup() that are known to leave the installed scripts as the setup files say (setuptools v59.6.0 and
# v84.2.1, dist.py and _distutils/core.py). A keyword that is not here may change them: a plugin reads it (the
# distutils.setup_keywords entry points: pbr=, rust_extensions=), or it replaces a part of setuptools (distclass=).
SETUP_KEYWORDS = frozenset("""
    author author_email classifiers contact contact_email data_files dependency_links description download_url
    eager_resources exclude_package_data ext_modules ext_package extras_require headers include_dirs
    include_package_data install_requires keywords libraries license license_expression license_file license_files
    long_description long_description_content_type maintainer maintainer_email name namespace_packages obsoletes
    options package_data package_dir packages platforms project_urls provides py_modules python_requires requires
    script_name scripts setup_requires test_loader test_runner test_suite tests_require url version zip_safe""".split())
# What setup_requires and [build-system] requires may name without a doubt about who installs the scripts. Another
# distribution may be a plugin of setuptools, which needs no keyword (setuptools.finalize_distribution_options).
_BUILD_TOOLS = frozenset(("setuptools", "wheel"))


def _only_build_tools(requirements: list) -> bool:
    """Whether each of *requirements* (PEP 508 texts) names setuptools or wheel."""
    names = [re.match(r"\s*([\w.-]+)", item) for item in requirements if item.strip()]
    return all(name is not None and name.group(1).lower() in _BUILD_TOOLS for name in names)


def _declares_no_entry_points(tree: ast.AST, call: ast.Call) -> bool:
    """Whether setup.py, whose setup() has no entry_points keyword, is known to declare none.

    It is when *call* is the only setup() of the file, every import that binds
    the name it is called by is of setuptools or distutils, and every argument
    is one of SETUP_KEYWORDS. What another setup() (skbuild's, a local one, a
    second one for another ROS version), `**kwargs`, cmdclass= or the keyword
    of a plugin installs is not known.
    """
    calls = [node for node in _nodes(tree) if isinstance(node, ast.Call) and _call_name(node) == "setup"]
    if len(calls) != 1 or call.args or any(keyword.arg not in SETUP_KEYWORDS for keyword in call.keywords):
        return False
    needs = _keyword(call, "setup_requires")
    if needs is not None:
        items = needs.elts if isinstance(needs, (ast.List, ast.Tuple)) else [needs]
        texts = [text for text in map(_text, items) if text is not None]
        if len(texts) != len(items) or not _only_build_tools([line for text in texts for line in text.splitlines()]):
            return False
    head, _, rest = (_dotted_name(call.func) or "").partition(".")
    sources = []
    for node in _nodes(tree):
        if isinstance(node, ast.Import):
            sources += [alias.name if alias.asname else head for alias in node.names
                        if (alias.asname or alias.name.split(".")[0]) == head]
        elif isinstance(node, ast.ImportFrom):
            sources += [f"{'.' * node.level}{node.module}.{alias.name}" for alias in node.names
                        if (alias.asname or alias.name) == head]
    module = _bindings(tree, tree)
    return (module is not None and not module.star_import and module.count.get(head) == len(sources) > 0
            and {f"{source}.{rest}".rstrip(".") for source in sources} <= {"setuptools.setup", "distutils.core.setup"})


def _console_scripts(setup_text: str) -> tuple:
    """({name: (module, function)}, line) that setup.py declares; None in place of the dict when that is not known.

    A literal entry_points is read. Without the keyword setup.py declares none,
    and what setup.cfg, pyproject.toml and scripts= add is read with it (see
    _installed_executables).
    """
    tree = _parse(setup_text)
    call = _setup_call(tree) if tree is not None else None
    if tree is None or call is None:
        return None, 1
    entry = _keyword(call, "entry_points")
    if entry is None:
        return ({} if _declares_no_entry_points(tree, call) else None), call.lineno
    if not isinstance(entry, ast.Dict):
        return None, 1
    known, opaque = _literal_mapping(entry)
    value = known.get("console_scripts")
    if value is None:
        return (None, entry.lineno) if opaque else ({}, entry.lineno)
    return _script_entries(value), entry.lineno


def _added(node: ast.AST) -> list:
    """The operands of a chain of + (`a + b + c`), left to right.

    Read without recursion: Python builds a chain longer than its own
    recursion limit, and so does setup.py.
    """
    operands: list = []
    pending = [node]
    while pending:
        item = pending.pop()
        if isinstance(item, ast.BinOp) and isinstance(item.op, ast.Add):
            pending += [item.right, item.left]
        else:
            operands.append(item)
    return operands


def _static_path(node: ast.AST, names: dict, depth: int = 3) -> Optional[str]:
    """The path an expression writes out: literals joined by +, f-strings and os.path.join, through names."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name) and depth and node.id in names:
        return _static_path(names[node.id], names, depth - 1)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        parts = [_static_path(operand, names, depth) for operand in _added(node)]
        return None if None in parts else "".join(part or "" for part in parts)
    if isinstance(node, ast.JoinedStr):
        parts = [_static_path(value.value if isinstance(value, ast.FormattedValue) and value.conversion == -1
                              and value.format_spec is None else value, names, depth) for value in node.values]
        return None if None in parts else "".join(part or "" for part in parts)
    if isinstance(node, ast.Call) and _dotted_name(node.func) in ("os.path.join", "path.join", "join") and (
            node.args and not node.keywords and not _opaque(node)):
        parts = [_static_path(arg, names, depth) for arg in node.args]
        return None if None in parts else "/".join(part.strip("/") for part in parts if part)
    return None


def _destination(path: str) -> str:
    """An install destination as it is below the prefix: "./lib/demo/" is lib/demo."""
    return posixpath.normpath(path).strip("/")


def _first_directory(start: Optional[str]) -> Optional[str]:
    """The first directory of a path whose text begins with *start*; None when what follows may still decide it."""
    first = posixpath.normpath(start).split("/")[0] if start and "/" in start else "."
    return None if first == "." else first


def _path_start(node: ast.AST) -> Optional[ast.AST]:
    """The expression a built path begins with: `a` in Path(a) / b, str(a), os.path.join(a, b) or '/'.join([a, b])."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        while isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            node = node.left
        return node
    if not isinstance(node, ast.Call) or not node.args:
        return None
    first = node.args[0]
    if _dotted_name(node.func) in ("os.path.join", "path.join", "join", "os.path.normpath", "str", "Path",
                                   "pathlib.Path"):
        return first
    joined = isinstance(node.func, ast.Attribute) and node.func.attr == "join" and _text(node.func.value) == "/"
    return first.elts[0] if joined and isinstance(first, (ast.List, ast.Tuple)) and first.elts else None


def _first_component(node: ast.AST, names: dict, depth: int = 3) -> Optional[str]:
    """The first directory of an install destination, when it is written out even if the rest is not."""
    whole = _static_path(node, names)
    if whole is not None:
        return _destination(whole).split("/")[0]
    if isinstance(node, ast.Name) and depth and node.id in names:
        return _first_component(names[node.id], names, depth - 1)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        # `a + b + c` is `(a + b) + c`: the longest start of the chain that is
        # written out, read from its first operand on without recursion.
        rights = []
        while isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            rights.append(node.right)
            node = node.left
        head = _static_path(node, names)
        if head is None:
            return _first_component(node, names, depth)
        for right in reversed(rights):
            part = _static_path(right, names)
            if part is None:
                break
            head += part
        first = _destination(head).split("/")[0]
        return None if first == "." else first  # "./" + rest: the first directory is in the rest
    if isinstance(node, ast.JoinedStr) and node.values:
        return _first_directory(_static_path(node.values[0], names))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        return _first_directory((_static_path(node.left, names) or "").split("%")[0])
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
        return _first_directory((_static_path(node.func.value, names) or "").split("{")[0])
    start = _path_start(node)
    begun = _first_component(start, names, depth) if start is not None else None
    return None if begun == "." else begun


def _added_items(method: str, given: list) -> Optional[ast.expr]:
    """What append(), extend() or insert() adds to a list, as a list expression; None for another method."""
    if method == "extend":
        return given[0]
    return ast.List(elts=[given[-1]], ctx=ast.Load()) if method in ("append", "insert") else None


def _bound_once(tree: ast.AST, setup: ast.Call, names: dict) -> dict:
    """Those of *names*, as _assignments gives them, that hold their value and what += adds to it where *setup* is."""
    scope = _scope_of(tree, setup)
    binders: dict = {}  # name -> how many plain assignments and += it is given
    for node in _nodes(tree):
        if isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
            binders[node.target.id] = binders.get(node.target.id, 1) + 1
    kept = {}
    for name, value in names.items():
        owner = _resolve(scope, name) if scope is not None else None
        if owner is not None and owner.assigned.get(name) == [value] and owner.count[name] == binders.get(name, 1):
            kept[name] = value
    return kept


def _setup_names(tree: ast.AST, setup: ast.Call) -> dict:
    """_assignments(tree), with what setup.py adds later to a list it names.

    What +=, append(), extend() or insert() adds is read as if the value ended
    in `+ [...]`, whichever branch or loop adds it: a list may then hold more
    than on a given run, never less. A name changed in another way (an item
    stored, another method), or a list handed to other code than setup() and
    the builtins that only look at it, is left out: what it holds is not known.

    Without entry_points the lists often are what installs the scripts. A name
    that another statement binds too (an import, a loop, a with block), or a
    list that is put into another one, is left out then as well. With
    entry_points such a list counts with the value assigned to it. A path that
    is not written out whole always needs a name of its own: a loop, a
    comprehension or a parameter of the same name may hold another destination.
    """
    names, parents, texts = _assignments(tree), _parents(tree), {}
    has_entry_points = _keyword(setup, "entry_points") is not None
    if not has_entry_points:
        names = _bound_once(tree, setup, names)
    for node in _nodes(tree):
        if not (isinstance(node, ast.Name) and node.id in names):
            continue
        parent = parents[id(node)]
        added: Optional[ast.expr] = None
        if isinstance(parent, ast.AugAssign) and parent.target is node:
            added = parent.value if isinstance(parent.op, ast.Add) else None
        elif isinstance(parent, ast.Attribute):
            if parent.attr in ("copy", "count", "index", "sort", "reverse", "remove", "pop", "clear"):
                continue  # adds nothing
            use = parents[id(parent)]
            if isinstance(use, ast.Call) and use.func is parent and use.args and not _opaque(use):
                added = _added_items(parent.attr, use.args)
        elif isinstance(parent, (ast.Call, ast.keyword)):
            use = parents[id(parent)] if isinstance(parent, ast.keyword) else parent
            if isinstance(use, ast.Call) and len(use.args) > 1 and use.args[0] is node and (
                    _dotted_name(use.func) in ("list.append", "list.extend", "list.insert") and not _opaque(use)):
                added = _added_items(_call_name(use), use.args[1:])
            elif use is setup or isinstance(use, ast.Call) and _call_name(use) in (
                    _LOOKING_BUILTINS | ({"append", "extend", "insert"} if has_entry_points else set())):
                continue
        elif not (isinstance(parent, ast.Subscript) and parent.value is node):
            if has_entry_points or not isinstance(node.ctx, ast.Load) or isinstance(
                    parent, (ast.BinOp, ast.Starred)):
                continue
            # A second name for the list, or a loop over its entries, may add to it.
        if node.id not in texts:
            texts[node.id] = _static_path(names[node.id], names) is not None
        if texts[node.id] and not isinstance(parent, ast.AugAssign):
            continue  # a string: it is not changed in place
        if added is None or texts[node.id]:
            del names[node.id]
        else:
            names[node.id] = ast.BinOp(left=names[node.id], op=ast.Add(), right=added)
    bindings: dict = {}  # name -> how often the scopes of the file bind it
    for scope in _scope_bindings(tree).values():
        for name, count in scope.count.items():
            bindings[name] = bindings.get(name, 0) + count
    return {name: value for name, value in names.items() if bindings.get(name) == 1
            or _static_path(value, names) is not None or _first_component(value, names) is None}


def _data_files_in_lib(listed: ast.AST, names: dict, package: str, depth: int = 3) -> Optional[list]:
    """The files data_files installs into lib/<package>, or None when that is not written out.

    An entry whose destination starts with a directory other than lib adds
    nothing, even when the rest of it is computed.
    """
    if isinstance(listed, ast.Name) and depth and listed.id in names:
        return _data_files_in_lib(names[listed.id], names, package, depth - 1)
    if isinstance(listed, ast.BinOp) and isinstance(listed.op, ast.Add):
        joined: list = []
        for operand in _added(listed):
            part = _data_files_in_lib(operand, names, package, depth)
            if part is None:
                return None
            joined += part
        return joined
    if isinstance(listed, (ast.ListComp, ast.GeneratorExp)):
        element = listed.elt
        if isinstance(element, (ast.Tuple, ast.List)) and len(element.elts) == 2:
            first = _first_component(element.elts[0], names)
            if first is not None and first != "lib":
                return []
        return None
    if not isinstance(listed, (ast.List, ast.Tuple)):
        return None
    found: list = []
    for entry in listed.elts:
        if isinstance(entry, ast.Starred):
            inner = _data_files_in_lib(entry.value, names, package, depth)
            if inner is None:
                return None
            found += inner
            continue
        if not (isinstance(entry, (ast.Tuple, ast.List)) and len(entry.elts) == 2):
            return None
        first = _first_component(entry.elts[0], names)
        if first is None:
            return None
        if first != "lib":
            continue
        destination = _static_path(entry.elts[0], names)
        if destination is None:
            return None
        if _destination(destination) != f"lib/{package}":
            continue
        files = entry.elts[1]
        if not isinstance(files, (ast.List, ast.Tuple)):
            return None
        paths = [_static_path(item, names) for item in files.elts]
        if None in paths:
            return None
        found += [os.path.basename(path or "") for path in paths]
    return found


class _BoundedInterpolation(configparser.BasicInterpolation):
    """%(name)s as setuptools expands it, and an error once a file stands for far more text than it holds.

    configparser limits how deep values name each other, not how often: with
    eight names in each of nine lines the last one stands for 8 ** 9 values.
    """

    expanded = 0

    def before_get(self, parser, section, option, value, defaults):
        sizes: dict = {}  # (name, levels left below it) -> how much text it stands for

        def size(text: str, levels: int) -> int:
            total = len(text)
            # Read back from the ")s": a regular expression would look for the end of each "%(" anew.
            for piece in text.split(")s")[:-1] if levels else ():
                name = piece.rpartition(")")[2].partition("%(")[2]
                key = (parser.optionxform(name), levels)
                if key not in sizes:
                    sizes[key] = size(defaults.get(key[0], ""), levels - 1)
                total += sizes[key]
            return total

        self.expanded += size(value, configparser.MAX_INTERPOLATION_DEPTH)
        if self.expanded > MAX_FILE_BYTES:  # more than any file that is read holds
            raise configparser.InterpolationDepthError(option, section, value)
        return super().before_get(parser, section, option, value, defaults)


def _setup_cfg(package: Package) -> Tuple[bool, Optional[configparser.ConfigParser]]:
    """(readable, setup.cfg as setuptools reads it); the parser is None when there is no setup.cfg."""
    path = package.root / "setup.cfg"
    text = _read(path)
    if text is None:
        return not _found(path), None
    parser = configparser.ConfigParser(interpolation=_BoundedInterpolation())
    parser.optionxform = str  # type: ignore[assignment,method-assign]  # setuptools keeps the case of keys
    try:
        parser.read_string(text)
    except configparser.Error as exc:
        _unread(path, f"setup.cfg that does not parse: {type(exc).__name__}")
        return False, None
    return True, parser


# A line that may begin, or be in, a table setuptools reads: [project], [tool.setuptools...],
# or either written as dotted keys or an inline table. [build-system] and [tool.black] are not.
_SETUPTOOLS_TABLE = re.compile(
    r"""^[ \t\[]*["']?(?:project\b|tool["']?[ \t]*(?:[\]=]|\.[ \t]*["']?setuptools\b))""", re.MULTILINE)


def _pyproject(package: Package) -> Tuple[bool, Optional[dict]]:
    """(readable, pyproject.toml as a dict); the dict is None when there is no pyproject.toml."""
    path = package.root / "pyproject.toml"
    text = _read(path)
    if text is None:
        return not _found(path), None
    try:
        import tomllib  # Python 3.11+
    except ImportError:
        if not _SETUPTOOLS_TABLE.search(text):
            return True, {}  # it cannot say anything about scripts or data files
        _unread(path, "reading it needs Python 3.11 or newer")
        return False, None
    try:
        return True, tomllib.loads(text)
    except (tomllib.TOMLDecodeError, ValueError) as exc:
        _unread(path, f"pyproject.toml that does not parse: {type(exc).__name__}")
        return False, None


def _toml_table(document: dict, *keys: str) -> Optional[dict]:
    """The table at *keys* ({} when a key is absent); None when a value on the way is not a table."""
    table = document
    for key in keys:
        table = table.get(key, {})
        if not isinstance(table, dict):
            return None
    return table


# setuptools reads setup.cfg lists one item per line, or split at commas when the value is one line, and
# expands glob characters in [options.data_files] (setuptools v59.6.0 config.py _parse_list, _parse_list_glob).
GLOB_CHARACTERS = ("*", "?", "[", "]", "{", "}")


def _cfg_list(value: str) -> list:
    return [item.strip() for item in (value.splitlines() if "\n" in value else value.split(",")) if item.strip()]


def _cfg_option(config: configparser.ConfigParser, section: str, key: str) -> Optional[str]:
    """The value of *key*, also when it is spelled with dashes, or None.

    The setuptools of Humble and Jazzy reads console-scripts as console_scripts,
    and the last of two spellings (v59.6.0 and v68.1.2 dist.py, _parse_config_files
    and warn_dash_deprecation). A key with capitals is another one.
    """
    names = [name for name in (config.options(section) if config.has_section(section) else ())
             if name.replace("-", "_") == key]
    return config.get(section, names[-1]) if names else None


# pyproject.toml read as text, since Python 3.10 has no tomllib: a build backend that is not setuptools' own (that
# tool may build the package without setup.py, PEP 517), and the list of what the build requires.
_OTHER_BACKEND = re.compile(r"""build-backend["']?[ \t]*=[ \t]*["'](?!setuptools\.)""")
_TOML_TEXTS = re.compile(r"""\#[^\n]*|"([^"\n]*)"|'([^'\n]*)'""")
_BUILD_REQUIRES = re.compile(
    r"""\brequires["']?[ \t]*=[ \t]*(\[(?:[\s,]|\#[^\n]*\n|"[^"\n]*"|'[^'\n]*')*\])?""")


def _built_by_setuptools(pyproject: Optional[str]) -> bool:
    """Whether the text of pyproject.toml names nothing but setuptools and wheel to build the package with."""
    if pyproject is None:
        return True
    lists = [match.group(1) for match in _BUILD_REQUIRES.finditer(pyproject)]
    return _OTHER_BACKEND.search(pyproject) is None and None not in lists and _only_build_tools(
        [double or single for text in lists for double, single in _TOML_TEXTS.findall(text)])


def _cfg_executables(package: Package, config: configparser.ConfigParser, alone: bool) -> Optional[set]:
    """The names setup.cfg installs into lib/<package>, or None when that cannot be known.

    *alone*: setup.py passes no entry_points of its own.
    """
    if _cfg_option(config, "options", "entry_points") is not None:
        return None  # entry points read from another file
    if _cfg_option(config, "options", "cmdclass") is not None:
        return None  # commands of the package's own, as setup(cmdclass=) gives them
    if alone and not _only_build_tools(re.split(r"[;\n]", _cfg_option(config, "options", "setup_requires") or "")):
        return None
    installed: set = set()
    for section, key in (("options.entry_points", "console_scripts"), ("options.entry_points", "gui_scripts"),
                         ("options", "scripts")):
        value = _cfg_option(config, section, key) or ""
        if "file:" in value or "attr:" in value:
            return None
        installed.update(item.split("=")[0].strip() if section == "options.entry_points" else os.path.basename(item)
                         for item in _cfg_list(value))
    for destination, value in config.items("options.data_files") if config.has_section("options.data_files") else ():
        if _destination(destination) == f"lib/{package.name}":
            items = _cfg_list(value)
            if "file:" in value or any(char in item for item in items for char in GLOB_CHARACTERS):
                return None
            installed.update(os.path.basename(item) for item in items)
    return installed


def _installed_executables(package: Package) -> Optional[dict]:
    """{installer file: names it installs into lib/<package>}, or None when that cannot be known.

    colcon builds a package by its <build_type> (ament_python runs setuptools,
    which reads setup.py, setup.cfg and pyproject.toml); launch_ros runs an
    executable it finds in lib/<package> (executable_in_package.py). Without a
    build_type a package with only a setup.py is read as ament_python, as before.
    """
    if package.build_type not in (None, "ament_python") or package.setup_text is None:
        return None
    if package.build_type is None and package.cmake_text is not None:
        return None  # a package with both files: which one builds it is not read here
    tree = _parse(package.setup_text)
    if tree is None:
        return None
    call = _setup_call(tree)
    if call is None or _opaque(call) or _keyword(call, "cmdclass") is not None or package.console_scripts is None:
        return None
    names = _setup_names(tree, call)
    # setuptools writes a script for each entry of both groups (v59.6.0 easy_install.py ScriptWriter.get_args).
    entry_points = _keyword(call, "entry_points")
    if entry_points is None and not _built_by_setuptools(_read(package.root / "pyproject.toml")):
        return None
    groups, unread = _literal_mapping(entry_points, names) if isinstance(entry_points, ast.Dict) else ({}, set())
    if "gui_scripts" not in groups and not all(_bound_nowhere(tree, item) for item in unread):
        return None  # `**groups` may hold it; at a name that nothing binds setup.py stops with a NameError
    gui_scripts = _script_entries(groups.get("gui_scripts", ast.List(elts=[], ctx=ast.Load())))
    if gui_scripts is None:
        return None
    installed = {"setup.py": set(package.console_scripts) | set(gui_scripts)}
    scripts = _keyword(call, "scripts")
    if scripts is not None:
        paths = [_static_path(item, names) for item in scripts.elts] if isinstance(
            scripts, (ast.List, ast.Tuple)) else [None]
        if None in paths:
            return None
        installed["setup.py"].update(os.path.basename(path or "") for path in paths)
    data_files = _keyword(call, "data_files")
    if data_files is not None:
        in_lib = _data_files_in_lib(data_files, names, package.name)
        if in_lib is None:
            return None
        installed["setup.py"].update(in_lib)
    readable, config = _setup_cfg(package)
    if not readable:
        return None
    if config is not None:
        try:
            cfg = _cfg_executables(package, config, entry_points is None)
        except configparser.InterpolationError:
            return None  # setuptools stops at it too
        if cfg is None:
            return None
        if cfg:
            installed["setup.cfg"] = cfg
    readable, project = _pyproject(package)
    if not readable:
        return None
    if project is not None:
        # PEP 621 [project] scripts and gui-scripts, and the setuptools keys script-files and data-files (setuptools
        # v61.0.0 docs/userguide/pyproject_config.rst). setuptools also takes the two script groups below
        # [project.entry-points], where PEP 621 forbids them (v68.1.2 _apply_pyprojecttoml.py _unify_entry_points).
        table, tool = _toml_table(project, "project"), _toml_table(project, "tool", "setuptools")
        script_tables = [_toml_table(project, "project", *keys) for keys in (
            ("scripts",), ("gui-scripts",), ("entry-points", "console_scripts"), ("entry-points", "gui_scripts"))]
        data = _toml_table(project, "tool", "setuptools", "data-files")
        if table is None or tool is None or data is None or None in script_tables or "cmdclass" in tool:
            return None  # cmdclass: commands of the package's own, as setup(cmdclass=) gives them
        dynamic, script_files = table.get("dynamic", []), tool.get("script-files", [])
        if not isinstance(dynamic, list) or not isinstance(script_files, list):
            return None
        if {"scripts", "entry-points", "gui-scripts"} & set(map(str, dynamic)):
            return None
        names_installed = {os.path.basename(str(item)) for item in script_files}.union(*filter(None, script_tables))
        for destination, files in data.items():
            if _destination(str(destination)) == f"lib/{package.name}":
                if not isinstance(files, list) or any(char in str(item) for item in files for char in GLOB_CHARACTERS):
                    return None
                names_installed.update(os.path.basename(str(item)) for item in files)
        if names_installed:
            installed["pyproject.toml"] = names_installed
    return installed


def _literal_strings(node: ast.AST, names: dict, depth: int = 4) -> Optional[list]:
    """Every string *node* is built from, or None when part of it is not written out."""
    called = {id(item.func) for item in ast.walk(node) if isinstance(item, ast.Call)}
    owners = {id(item.value) for item in ast.walk(node) if isinstance(item, ast.Attribute)}
    found = []
    for item in ast.walk(node):
        if isinstance(item, (ast.Starred, ast.ListComp, ast.GeneratorExp, ast.IfExp, ast.Lambda)):
            return None
        if isinstance(item, ast.Call) and (_call_name(item) not in ("glob", "iglob", "join") or _opaque(item)):
            return None
        if isinstance(item, ast.Name) and id(item) not in called and id(item) not in owners:
            if item.id not in names or not depth:
                return None
            inner = _literal_strings(names[item.id], names, depth - 1)
            if inner is None:
                return None
            found.extend(inner)
        text = _text(item)
        if text is not None:
            found.append(text)
    return found


def _installed_text(setup_text: str) -> str:
    """The text that says what setup.py installs.

    The strings of `data_files` when it is a list written out in the call to
    `setup()` and the file mentions `data_files` nowhere else; the whole file
    otherwise, so that a list built elsewhere is never read as empty.
    """
    tree = _parse(setup_text)
    if tree is None or len(re.findall(r"\bdata_files\b", setup_text)) != 1:
        return setup_text
    for call in _nodes(tree):
        if not (isinstance(call, ast.Call) and _call_name(call) == "setup") or _opaque(call):
            continue
        listed = _keyword(call, "data_files")
        if not isinstance(listed, (ast.List, ast.Tuple)):
            return setup_text
        strings = _literal_strings(listed, _assignments(tree))
        return setup_text if strings is None else "\n".join(strings)
    return setup_text


def _launch_by_place(relative: Path) -> bool:
    """Whether the path of a file in its package makes it a launch file, whatever it holds."""
    return relative.name.endswith(".launch.py") or (relative.suffix == ".py" and "launch" in relative.parts[:-1])


def launch_selection(package: Package, deadline: Optional[float] = None) -> tuple:
    """(launch files of *package*, complete).

    A launch file is a `*.launch.py` file or a `.py` file under a directory
    called launch, as before; and, anywhere else, a `*_launch.py` file that
    is not a test (_is_test) and binds generate_launch_description at module
    scope, the name the launch loader calls (python_launch_file_utilities.py
    in docs/sources.json). That binding is read from the syntax tree: nothing
    is imported or run. Each such candidate is read only while *deadline*
    (else the run's) has not passed; once it has, the rest are not taken for
    launch files and complete is False. A complete answer is kept on the
    package, whose files do not change after discovery.
    """
    memo = package.launch_paths
    if memo is not None and memo[0] == len(package.files):
        return list(memo[1]), True
    limit = deadline if deadline is not None else _deadline()
    paths, complete = [], True
    for path in package.files:
        relative = path.relative_to(package.root)
        if _launch_by_place(relative):
            paths.append(path)
        elif (complete and launch_validator is not None and path.name.endswith("_launch.py")
              and not _is_test(relative)):
            if _expired(limit) or _expired(_deadline()):
                complete = False
                continue
            _source, tree = _source_tree(path)
            if isinstance(tree, ast.Module) and launch_validator.binds_entry_point(tree):
                paths.append(path)
    if complete:
        package.launch_paths = (len(package.files), tuple(paths))
    return paths, complete


def launch_files(package: Package) -> list:
    return launch_selection(package)[0]


@functools.lru_cache(maxsize=1024)
def _launch_names(tree: ast.AST):
    """The import table of a launch file, or None without launch_validator."""
    return launch_validator.import_names(tree) if launch_validator is not None else None


def _launch_action_name(call: ast.Call, names) -> str:
    """The name launch or launch_ros exports the callee under, or "" when the file binds it to something else.

    For the launch actions and substitutions of a launch file only: `Node as
    RosNode` is Node, and `from rclpy.node import Node` or a wrapper from
    another module is not. What the imports do not settle (a star import, two
    launch names under one) is taken by its spelling, as before.
    """
    if names is None:
        return _call_name(call)
    if names.foreign(call):
        return ""
    exported = names.exported(call)
    return _call_name(call) if exported is None else exported[1]


def _assignments(tree: ast.AST) -> dict:
    """name -> value for names assigned exactly once anywhere in the file."""
    seen: dict = {}
    for node in _nodes(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(
                node.targets[0], ast.Name):
            seen.setdefault(node.targets[0].id, []).append(node.value)
    return {name: values[0] for name, values in seen.items() if len(values) == 1}


def _configuration(node: ast.AST, names=None) -> Optional[str]:
    """The launch argument a `LaunchConfiguration('name')` reads, else None."""
    if (isinstance(node, ast.Call) and _launch_action_name(node, names) == "LaunchConfiguration"
            and not _opaque(node)):
        name = _argument(node, 0, "variable_name")
        return _text(name) if name is not None else None
    return None


def _argument_defaults(tree: ast.AST) -> dict:
    """name -> default value for each launch argument the file declares or sets, None unless it declares it once."""
    seen: dict = {}
    launch_names = _launch_names(tree)
    for call in _nodes(tree):
        action = _launch_action_name(call, launch_names) if isinstance(call, ast.Call) else ""
        if action not in ("DeclareLaunchArgument", "SetLaunchConfiguration"):
            continue
        name = _argument(call, 0, "name")
        text = _text(name) if name is not None else None
        if text is not None:
            values = seen.setdefault(text, [])
            if action == "DeclareLaunchArgument" and not _opaque(call):
                values.append(_keyword(call, "default_value"))
    return {name: values[0] if len(values) == 1 else None for name, values in seen.items()}


# Calls that build a parameter file path from their arguments and nothing
# else (os.path, pathlib, ament_index_python packages.py, launch
# path_join_substitution.py, launch_ros find_package.py and
# parameter_descriptions.py; docs/sources.json), the methods also from what
# they are called on. Any other call may make a file of its own, which is not
# judged: nav2_common's RewrittenYaml re-reads the file with PyYAML and may
# nest it under root_key (rewritten_yaml.py).
_PATH_METHODS = {"find", "joinpath", "resolve", "absolute", "as_posix", "format"}
_PATH_BUILDERS = _PATH_METHODS | {
    "join", "abspath", "normpath", "realpath", "expanduser", "fspath", "PathJoinSubstitution", "PathSubstitution",
    "get_package_share_directory", "get_package_share_path", "get_package_prefix", "FindPackageShare",
    "ThisLaunchFileDir", "Path", "str", "TextSubstitution", "ParameterFile"}
_LAUNCH_PATH_BUILDERS = {"PathJoinSubstitution", "PathSubstitution", "FindPackageShare", "TextSubstitution",
                         "ParameterFile", "ThisLaunchFileDir"}


def _path_builder(call: ast.Call, names=None, package: Optional[Package] = None) -> str:
    """The one of _PATH_BUILDERS *call* is, or "".

    launch's own are found under any name the file imports them by, and a class
    of another library is none of them, however it is spelled. One that has a
    fallback import, or that *package* hands on from a module of its own, may
    still be launch's: it is taken by its spelling, as the other builders are.
    """
    spelled = _call_name(call)
    library, name = (names.exported(call) if names is not None else None) or ("", "")
    if library in ("launch", "launch_ros"):
        return name if name in _LAUNCH_PATH_BUILDERS else ""
    if library and spelled in _LAUNCH_PATH_BUILDERS and not (package is not None and _has_module(package, library)):
        return ""
    return spelled if spelled in _PATH_BUILDERS else ""


def _has_module(package: Package, name: str) -> bool:
    """Whether a file of *package* may be the module or the Python package *name*, wherever it is installed."""
    return name == package.name or any(
        path.suffix == ".py" and name in path.relative_to(package.root).with_suffix("").parts for path in package.files)


def _scope_of(tree: ast.AST, node: ast.AST) -> Optional[_Bindings]:
    """The bindings of the innermost def, lambda or module *node* is written in."""
    parents = _parents(tree)
    current = node
    while id(current) in parents:
        current = parents[id(current)]
        if isinstance(current, _FUNCTIONS + (ast.Lambda,)):
            return _bindings(tree, current)
    return _bindings(tree, tree)


def _bound_value(scope: Optional[_Bindings], name: str) -> Optional[ast.AST]:
    """The value of the one `name = value` a use of *name* in *scope* reads (LEGB), else None."""
    owner = _resolve(scope, name) if scope is not None else None
    return owner.single_value(name) if owner is not None else None


# A template that puts its last value behind a part of a file name: '%s_%s' % (robot, 'params.yaml'). Right behind
# another value ('%s%s') it may be a path of its own.
_COMPLETES_A_NAME = re.compile(r"[^/}](?<!%s)(?:%s|\{[^{}]*\})$")


def _parameter_strings(element: ast.AST, defaults: dict, scope: Optional[_Bindings], names=None,
                       package: Optional[Package] = None) -> list:
    """The strings a parameters entry is built from, through names bound once and launch argument
    defaults; [] when part of it is made by code not read here (the file is then not judged)."""
    found: list = []
    pending = [(element, 6)]
    read: set = set()  # a few lines can name one value many times over
    while pending:
        node, depth = pending.pop()
        if not depth:
            return []
        if (id(node), depth) in read:
            continue
        read.add((id(node), depth))
        if isinstance(node, ast.Constant):
            if isinstance(node.value, str):
                if _COMPLETES_A_NAME.search(node.value):
                    return []
                found.append(node.value)
        elif isinstance(node, ast.Name):
            value = _bound_value(scope, node.id)
            if value is not None:  # a name not bound once adds nothing: as before, only literals are read
                pending.append((value, depth - 1))
        elif isinstance(node, (ast.List, ast.Tuple)):
            pending.extend((item, depth) for item in node.elts)
        elif isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Div, ast.Mod)):
            pending.extend([(node.left, depth), (node.right, depth)])
        elif isinstance(node, ast.JoinedStr):
            pending.extend((item.value if isinstance(item, ast.FormattedValue) else item, depth)
                           for item in node.values)
        elif isinstance(node, ast.Call) and not _opaque(node) and _configuration(node, names) is not None:
            # The default= of the substitution itself is for an argument the file neither declares nor sets.
            default = defaults.get(_configuration(node, names), _keyword(node, "default"))
            if default is not None:
                pending.append((default, depth - 1))
        elif isinstance(node, ast.Call) and not _opaque(node) and _path_builder(node, names, package):
            if _path_builder(node, names, package) == "ParameterFile":
                substitutions = _keyword(node, "allow_substs")
                if substitutions is not None and not (
                        isinstance(substitutions, ast.Constant) and substitutions.value is False):
                    return []  # the file is rewritten with substitutions before rcl reads it
                pending.extend((item, depth) for item in node.args[:1] + [
                    keyword.value for keyword in node.keywords if keyword.arg == "param_file"])
                continue
            if isinstance(node.func, ast.Attribute) and node.func.attr in _PATH_METHODS:
                pending.append((node.func.value, depth))
            pending.extend((item, depth) for item in node.args + [keyword.value for keyword in node.keywords])
        elif not (isinstance(node, ast.Attribute) and _dotted_name(node) in ("os.sep", "os.path.sep")
                  or _is_parent_directory(node)):
            return []
    return found


def _is_parent_directory(node: ast.AST) -> bool:
    """Whether *node* is dirname(...), .parent or .parents[n]: the file it is taken from is not the one given."""
    if isinstance(node, ast.Call):
        return _call_name(node) == "dirname"
    if isinstance(node, ast.Subscript):
        return isinstance(node.value, ast.Attribute) and node.value.attr == "parents"
    return isinstance(node, ast.Attribute) and node.attr == "parent"


def _parameter_entries(parameters: Optional[ast.AST], defaults: dict, tree: ast.AST, call: ast.Call,
                       names=None, package: Optional[Package] = None) -> list:
    """(entry, strings) for each item of a Node's parameters list; a name bound once is read as its value."""
    if not isinstance(parameters, (ast.List, ast.Tuple)):
        return []
    scope = _scope_of(tree, call)
    entries = []
    for element in parameters.elts:
        value = _bound_value(scope, element.id) if isinstance(element, ast.Name) else None
        inline = value is not None and (isinstance(value, ast.Dict) or _configuration(value, names))
        entry = value if inline else element
        entries.append((entry, _parameter_strings(element, defaults, scope, names, package)))
    return entries


# A rule for the name or the namespace of a node: an argument (__ns:=/r1), or the first half of a remapping.
_NAME_RULE = re.compile(r"(?:^|[\s:])__(?:ns|node|name)(?::=|$)")


def _may_rename(arguments: Optional[ast.AST]) -> bool:
    """Whether the arguments= or ros_arguments= of a node hold, or may hold, a rule for its name or namespace."""
    if arguments is None or isinstance(arguments, ast.Constant) and arguments.value is None:
        return False
    texts = [_text(item) for item in arguments.elts] if isinstance(arguments, (ast.List, ast.Tuple)) else [None]
    return any(text is None or _NAME_RULE.search(text) is not None for text in texts)


def _pushed_namespaces(trees: list) -> Optional[tuple]:
    """The namespaces the launch files *trees* push around nodes, as lists of tokens; None when one is computed.

    One set by SetRemap('__ns', ...) counts as pushed. None too when a file
    names ros_namespace, the launch configuration that holds what is pushed
    (push_ros_namespace.py; docs/sources.json).
    """
    pushed = []
    for tree in trees:
        names = _launch_names(tree)
        for node in _nodes(tree):
            if _text(node) == "ros_namespace":
                return None
            action = _launch_action_name(node, names) if isinstance(node, ast.Call) else ""
            origin = _text(_argument(node, 0, "src") or node) if action == "SetRemap" else ""
            if action in ("PushRosNamespace", "PushROSNamespace"):
                value = _argument(node, 0, "namespace")
            elif origin is None or origin.endswith("__ns"):  # a computed one may be the rule for the namespace
                value = _argument(node, 1, "dst")
            else:
                continue
            if isinstance(value, ast.Name):
                value = _bound_value(_scope_of(tree, node), value.id)
            text = _text(value) if value is not None else None
            if text is None:
                return None
            pushed.append([token for token in text.split("/") if token])
    return tuple(pushed)


def launch_nodes(package: Package) -> list:
    """Every Node(...) action written in the package's launch files."""
    nodes = []
    trees = [(path, tree) for path, tree in ((path, _source_tree(path)[1]) for path in launch_files(package))
             if tree is not None]
    pushed = _pushed_namespaces([tree for _path, tree in trees])
    for path, tree in trees:
        defaults = _argument_defaults(tree)
        launch_names = _launch_names(tree)
        for call in _nodes(tree):
            action = _launch_action_name(call, launch_names) if isinstance(call, ast.Call) else ""
            if action not in ("Node", "LifecycleNode") or _opaque(call):
                continue
            name = _keyword(call, "name")
            namespace = _keyword(call, "namespace")
            if namespace is not None and _text(namespace) is None:
                continue  # a computed namespace: the full name is not known
            parameters = _keyword(call, "parameters")
            remappings = _keyword(call, "remappings")
            rules = remappings.elts if isinstance(remappings, (ast.List, ast.Tuple)) else []
            pairs = [tuple(_text(part) for part in rule.elts) for rule in rules
                     if isinstance(rule, (ast.Tuple, ast.List)) and len(rule.elts) == 2]
            # launch_ros passes arguments, ros_arguments, the name and the namespace given here and then the
            # remappings, and rcl takes the first rule that applies (node.py, remap.c; docs/sources.json).
            before = _may_rename(_keyword(call, "arguments")) or _may_rename(_keyword(call, "ros_arguments"))
            after = len(pairs) < len(rules) or any(
                origin is None or _NAME_RULE.search(origin) is not None for origin, _target in pairs)
            nodes.append(LaunchNode(
                file=path, line=call.lineno,
                package=_text(_keyword(call, "package") or ast.Constant(None)),
                executable=_text(_keyword(call, "executable") or ast.Constant(None)),
                name=_text(name) if name is not None else None,
                name_given=name is not None,
                namespace=_text(namespace) if namespace is not None else None,
                parameters=_parameter_entries(parameters, defaults, tree, call, launch_names, package),
                remappings=pairs, lifecycle_action=action == "LifecycleNode", names=launch_names, pushed=pushed,
                name_open=before or name is None and after,
                namespace_open=before or namespace is None and after))
    return nodes


def node_source(package: Package, node: LaunchNode) -> Optional[Path]:
    """The module a launch Node of this package runs, when setup.py says so."""
    if node.package != package.name or not package.console_scripts or not node.executable:
        return None
    target = package.console_scripts.get(node.executable)
    return _module_file(package, target[0]) if target else None


def _module_files(package: Package, base: Path) -> list:
    """The file Python reads for the module at *base*, a path below the package without a suffix.

    A directory with an __init__.py is looked up before a .py file of the same
    name (importlib FileFinder.find_spec). Where both are there, the package
    counts when setup.py installs it and the .py file when it does not; both
    are returned when that is not known, and [] when there is neither.
    """
    regular, plain = base / "__init__.py", base.with_name(base.name + ".py")
    found = [path for path in (regular, plain) if _is_file(path)]
    if len(found) == 2:
        try:
            installed = _installs_package(package, base.relative_to(package.root).parts)
        except ValueError:
            installed = None
        found = found if installed is None else [regular if installed else plain]
    return found


def _module_file(package: Package, module: str) -> Optional[Path]:
    """The one file of *module*; None when there is none, or two of which either may be the installed one."""
    files = _module_files(package, package.root.joinpath(*module.split(".")))
    return files[0] if len(files) == 1 else None


def _installs_package(package: Package, parts: tuple) -> Optional[bool]:
    """Whether setup.py installs the Python package at *parts*, or None when that is not written out.

    Read is `packages=` as a list of names, or setuptools' own find_packages()
    with a literal include= and exclude=. What another keyword, setup.cfg or
    pyproject.toml may install or move elsewhere is not known.
    """
    tree = _parse(package.setup_text) if package.setup_text is not None else None
    call = _setup_call(tree) if tree is not None else None
    if tree is None or call is None or _opaque(call) or call.args or any(_keyword(call, name) is not None for name in (
            "package_dir", "cmdclass", "distclass", "ext_modules", "py_modules", "include_package_data")):
        return None
    if _SETUPTOOLS_TABLE.search(_read(package.root / "pyproject.toml") or "") or re.search(
            r"^[ \t]*(?:package[_-]dir|py[_-]modules|include[_-]package[_-]data|cmdclass)\b|^\[options\.package",
            _read(package.root / "setup.cfg") or "", re.MULTILINE):
        return None
    names, value = _setup_names(tree, call), _keyword(call, "packages")
    value = names.get(value.id) if isinstance(value, ast.Name) else value
    if isinstance(value, (ast.List, ast.Tuple)):
        listed = [_static_path(item, names) for item in value.elts]
        if None in listed:
            return None
        installed = ".".join(parts) in {(name or "").strip("/").replace("/", ".") for name in listed}
    elif isinstance(value, ast.Call) and _setuptools_name(tree, value.func) == "find_packages" and (
            [_text(item) for item in value.args] in ([], ["."])
            and {keyword.arg for keyword in value.keywords} <= {"include", "exclude"}):
        patterns = {}
        for keyword in value.keywords:
            given = keyword.value
            texts = [_text(item) for item in given.elts] if isinstance(given, (ast.List, ast.Tuple)) else [None]
            if None in texts:
                return None
            patterns[keyword.arg] = [text or "" for text in texts]
        name = ".".join(parts)
        installed = all(_is_file(package.root.joinpath(*parts[:depth], "__init__.py"))
                        for depth in range(1, len(parts) + 1)) and (
            any(fnmatch.fnmatchcase(name, item) for item in patterns.get("include", ["*"]))
            and not any(fnmatch.fnmatchcase(name, item) for item in patterns.get("exclude", [])))
    else:
        return None
    data = _keyword(call, "package_data")
    if not installed and data is not None:
        # files of data are copied as they are: a pattern may bring the code of a package that is not listed
        texts = [_text(item) for value in data.values if isinstance(value, (ast.List, ast.Tuple))
                 for item in value.elts] if isinstance(data, ast.Dict) and all(
                     isinstance(value, (ast.List, ast.Tuple)) for value in data.values) else [None]
        if any(text is None or text.endswith(".py") or set(text) & set(GLOB_CHARACTERS) for text in texts):
            return None
    return installed


def _setuptools_name(tree: ast.AST, function: ast.AST) -> Optional[str]:
    """The name in setuptools that *function* is, when one import of the module binds it and nothing else does."""
    head, _, rest = (_dotted_name(function) or "").partition(".")
    module, bound = _bindings(tree, tree), _module_binding(tree, head)
    if module is None or module.star_import or module.count.get(head) != 1:
        return None
    if isinstance(bound, ast.ImportFrom) and bound.module == "setuptools" and not bound.level and not rest:
        return next((alias.name for alias in bound.names if (alias.asname or alias.name) == head), None)
    if isinstance(bound, ast.Import) and any(alias.name == "setuptools" and (
            alias.asname or alias.name) == head for alias in bound.names):
        return rest
    return None


# ------------------------------------------------------------------- checks

def _shown(package: Package, path: Path) -> str:
    """*path* as a finding names it: relative to the searched directory, with / between parts.

    Two copies of a package then never name the same file. When the searched
    directory is the package itself, the package directory's name is kept in
    front, so that a finding still says which package it is about.
    """
    base = package.base if package.base is not None and package.base != package.root else package.root.parent
    try:
        return path.relative_to(base).as_posix()
    except ValueError:
        return path.as_posix()


def _issue(package: Package, path: Path, line: int, severity: str, check: str, message: str) -> dict:
    return {"file": _shown(package, path), "line": line, "severity": severity, "check": check,
            "message": message}


def check_install_rules(package: Package) -> list:
    """A directory a launch file needs is never installed.

    What installs it is the build tool <build_type> names (colcon-ros): setup.py
    with setup.cfg and pyproject.toml for ament_python, CMakeLists.txt for
    ament_cmake and cmake. Without a build_type the one build file present decides;
    with both present, or another build type, nothing is judged.
    """
    python = package.build_type == "ament_python" or (package.build_type is None and package.cmake_text is None)
    cmake = package.build_type in ("ament_cmake", "cmake") or (
        package.build_type is None and package.setup_text is None)
    readers = []
    if python and package.setup_text is not None:
        installer, text = package.root / "setup.py", _installed_text(package.setup_text)
        (config_read, config), (project_read, project) = _setup_cfg(package), _pyproject(package)
        data = _toml_table(project, "tool", "setuptools", "data-files") if project is not None else {}
        if not (config_read and project_read) or data is None:
            return []  # a setup file that cannot be read may install it
        if config is not None:
            readers.append("setup.cfg")
            try:
                listed = config.items("options.data_files") if config.has_section("options.data_files") else []
            except configparser.InterpolationError:
                return []  # setuptools stops at it too
            text += "".join(f"\n{key} {value}" for key, value in listed)
        if project is not None:
            readers.append("pyproject.toml")
            text += "\n" + json.dumps(data, default=str)  # a TOML date or time as text
    elif cmake and package.cmake_text is not None:
        installer, text = package.root / "CMakeLists.txt", package.cmake_text
    else:
        return []
    files = [installer.name] + readers
    says = f"{files[0]} has" if len(files) == 1 else f"{', '.join(files[:-1])} and {files[-1]} have"
    sources = [(path, _read(path) or "") for path in launch_files(package)]
    issues = []
    for directory in RESOURCE_DIRS:
        prefix = str(package.root / directory) + os.sep
        members = [path for path in package.files if str(path).startswith(prefix)]
        if not members or re.search(r"\b%s\b" % directory, text):
            continue
        if directory == "launch":
            needed = bool(sources)
        else:
            needed = any(re.search(r"""['"]%s['"/]""" % directory, source) for _path, source in sources)
        if not needed:
            continue
        example = members[0].relative_to(package.root)
        issues.append(_issue(
            package, installer, 1, "warning", "install-rules",
            f"{directory}/ is not installed: {says} no entry for it, so {example} "
            f"is missing from the installed package and `ros2 launch {package.name} ...` "
            "cannot find it."))
    return issues


def check_executables(package: Package, nodes: list) -> list:
    """Launch files and the setup files must agree on what can be run."""
    scripts = package.console_scripts
    if scripts is None:
        return []
    issues = []
    installed = _installed_executables(package) or {}
    for node in nodes if installed else []:
        if node.package == package.name and node.executable and not any(
                node.executable in names for names in installed.values()):
            defined = ", ".join(sorted(scripts)) or "none"
            more = installed["setup.py"] - set(scripts)
            others = ([f"setup.py installs: {', '.join(sorted(more))}"] if more else []) + [
                f"{name} installs: {', '.join(sorted(names))}" for name, names in installed.items()
                if name != "setup.py"]
            issues.append(_issue(
                package, node.file, node.line, "error", "launch-executable",
                f"executable '{node.executable}' is not a console script of {package.name} "
                f"(setup.py defines: {defined}{''.join('; ' + other for other in others)}); the launch "
                "fails when it starts this node."))
    setup = package.root / "setup.py"
    declared = [(setup, package.entry_points_line, name, module, function)
                for name, (module, function) in sorted(scripts.items())]
    if not declared and installed:
        declared = _other_console_scripts(package)
    elsewhere = bool(declared) and _maps_directories(package)
    for file, line, name, module, function in declared:
        if elsewhere or not _is_dir(package.root / module.split(".")[0]):
            continue  # points outside this package, or the module comes from another directory: not checked
        paths = _module_files(package, package.root.joinpath(*module.split(".")))
        if not paths:
            issues.append(_issue(
                package, file, line, "error", "entry-point",
                f"console script '{name}' points at module {module}, which does not exist in "
                "this package; the executable fails with ModuleNotFoundError."))
            continue
        trees = [_source_tree(path)[1] for path in paths]
        if any(tree is None or _defines(tree, function) for tree in trees):
            continue
        shown = " and ".join(str(path.relative_to(package.root)) for path in paths)
        issues.append(_issue(
            package, file, line, "error", "entry-point",
            f"console script '{name}' calls {module}:{function}, but "
            f"{shown} {'defines' if len(paths) == 1 else 'define'} no '{function}'."))
    return issues + (_check_script_directory(package) if declared else [])


def _maps_directories(package: Package) -> bool:
    """The setup files take packages from a directory of another name (package_dir), or look for them in one."""
    tree = _parse(package.setup_text or "")
    call = _setup_call(tree) if tree is not None else None
    if call is not None and _keyword(call, "package_dir") is not None:
        return True
    _readable, config = _setup_cfg(package)
    if config is not None and (_cfg_option(config, "options", "package_dir")
                               or _cfg_option(config, "options.packages.find", "where")):
        return True
    _readable, project = _pyproject(package)
    options = _toml_table(project or {}, "tool", "setuptools") or {}
    return "package-dir" in options or "where" in (_toml_table(options, "packages", "find") or {})


def _other_console_scripts(package: Package) -> list:
    """[(file, line, name, module, function)] of the console scripts of setup.cfg or pyproject.toml.

    For a package whose executables can be read and whose setup.py declares no
    console script. A script counts when nothing else decides it: setuptools
    leaves the entry points of setup.cfg out when setup.py has some, and newer
    releases leave out both when pyproject.toml has a [project] table. An
    entry of another form than module:function is left alone.
    """
    tree = _parse(package.setup_text or "")
    call = _setup_call(tree) if tree is not None else None
    entry = _keyword(call, "entry_points") if call is not None else None
    if call is None or entry is not None and not (isinstance(entry, ast.Dict) and not entry.keys):
        return []
    entries = {}
    _readable, config = _setup_cfg(package)
    if config is not None:
        for item in _cfg_list(_cfg_option(config, "options.entry_points", "console_scripts") or ""):
            name, _, target = item.partition("=")
            entries[name.strip()] = target
    _readable, project = _pyproject(package)
    file = package.root / "setup.cfg"
    if project and "project" in project:
        tables = [_toml_table(project, "project", *keys) or {} for keys in (
            ("scripts",), ("entry-points", "console_scripts"))]
        if entries or all(tables):
            return []
        file, entries = package.root / "pyproject.toml", {**tables[0], **tables[1]}
    lines = (_read(file) or "").splitlines() if entries else []
    found = []
    for name, target in sorted(entries.items()):
        match = re.fullmatch(r"\s*([\w.]+)\s*:\s*(\w+)(?:\.\w+)*\s*(?:\[[^][]*\]\s*)?", str(target))
        if match is not None:
            start = re.compile(r"""[^#;]*(?<![\w.-])["']?%s["']?\s*=""" % re.escape(name))
            line = next((number for number, text in enumerate(lines, 1) if start.match(text)), 1)
            found.append((file, line, name, match.group(1), match.group(2)))
    return found


# A directory of scripts that surely is lib/<one name> of the install prefix, as `ros2 pkg create` writes it.
_LIB_DIRECTORY = re.compile(r"\$base/+lib/+([\w.-]+)/*")


def _check_script_directory(package: Package) -> list:
    """The console scripts go to lib/<another package>, where neither ros2 run nor launch looks for them.

    setup.cfg names the directory: install_scripts of [install] for a normal
    build, script_dir of [develop] for one where setuptools develops the
    package (colcon build --symlink-install). Judged is only $base/lib/<name>.
    """
    tree = _parse(package.setup_text or "")
    call = _setup_call(tree) if tree is not None else None
    readable, config = _setup_cfg(package)
    if call is None or _opaque(call) or not readable or config is None or any(
            _keyword(call, name) is not None for name in ("cmdclass", "distclass")) or (
            package.build_type != "ament_python" and (package.build_type or package.cmake_text is not None)):
        return []
    path, wrong = package.root / "setup.cfg", {}
    lines = (_read(path) or "").splitlines()
    try:
        if _cfg_option(config, "options", "cmdclass") is not None:
            return []
        for section, key in (("install", "install_scripts"), ("develop", "script_dir")):
            match = _LIB_DIRECTORY.fullmatch((_cfg_option(config, section, key) or "").strip())
            if match is not None and match.group(1) != package.name:
                spelled = re.compile(r"\s*%s\s*[=:]" % key.replace("_", "[_-]"))
                line = max((number for number, text in enumerate(lines, 1) if spelled.match(text)), default=1)
                wrong[key] = (line, match.group(1))
    except configparser.InterpolationError:
        return []  # setuptools stops at it too
    looks = f"ros2 run and launch_ros look in lib/{package.name}"
    if "install_scripts" in wrong:
        line, name = wrong["install_scripts"]
        also = " script_dir of [develop] is wrong as well." if "script_dir" in wrong else ""
        return [_issue(package, path, line, "error", "entry-point",
                       f"install_scripts puts the console scripts into lib/{name}, but {looks}; the executables "
                       f"are not found.{also}")]
    if "script_dir" in wrong:
        line, name = wrong["script_dir"]
        return [_issue(package, path, line, "warning", "entry-point",
                       f"script_dir puts the console scripts into lib/{name}, but {looks}; they are not found after "
                       "colcon build --symlink-install, where it uses setuptools develop.")]
    return []


def _defines(tree: ast.AST, name: str) -> bool:
    """True when the module binds *name* to a value, or what it binds cannot be told from the file.

    Any binding at module level counts (an assignment of any form, a def, a
    class, an import, a `global` write from a function); an annotation alone
    or a `del` does not bind a value. A star import, or code that writes the
    module's namespace, leaves the names open.
    """
    module = _bindings(tree, tree)
    if module is None or module.star_import or module.dynamic_namespace or name in module.unresolvable:
        return True
    return name in module.value_bound


def _own_name(package: Package, path: Path, tree: ast.AST) -> Optional[str]:
    """The name a node gives itself: the literal passed to super().__init__.

    Once the file has a class known to be a node, one known to be none does not
    count: an exception passes its base a message, which names no node.
    """
    kinds = {cls: {_rclpy_class(tree, base, package, path) for base in cls.bases}
             for cls in _program_nodes(tree) if isinstance(cls, ast.ClassDef)}
    parts: list = [tree]
    if any(kind & RCLPY_NODE_CLASSES for kind in kinds.values()):
        parts = [cls for cls, kind in kinds.items() if kind - {"own"}]
    names = set()
    for call in (node for part in parts for node in _nodes(part)):
        if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                and call.func.attr == "__init__" and call.args):
            text = _text(call.args[0])
            if text is not None:
                names.add(text)
    name = names.pop() if len(names) == 1 else None
    return name if name is not None and " " not in name else None  # a text with a space is a message too


def _line_of(text: str, key: str) -> int:
    match = re.search(r"^[ \t]*%s[ \t]*:" % re.escape(key), text, re.M)
    return text.count("\n", 0, match.start()) + 1 if match else 1


def _key_lines(text: str) -> dict:
    """key -> the first line of *text* on which it is a key, as _line_of() finds it, for all the keys at once."""
    lines: dict = {}
    for number, line in enumerate(text.split("\n"), 1):
        head, colon, _rest = line.partition(":")
        if colon:
            lines.setdefault(head.strip(" \t"), number)
    return lines


class _Sections:
    """The node sections of one parameter file, looked up for every node that is given the file."""

    def __init__(self, text: Optional[str], data: dict):
        self.text = text or ""
        self.values = _sections(data)
        # A substitution in a section name is resolved when the launch runs.
        self.decided = bool(self.values) and not any("$(" in key for key in self.values)
        # The last token of a section stands for the last of the node's path,
        # which is its name: last token -> [(place in the file, section)].
        self._by_last: dict = {}
        for place, key in enumerate(self.values):
            last = key.rstrip("/").rpartition("/")[2]
            self._by_last.setdefault("*" if last == "**" else last, []).append((place, key))
        self._lines: Optional[dict] = None

    def matching(self, name: str, namespace: Optional[str]) -> list:
        """The sections that can apply to the node, in the order of the file."""
        places = self._by_last.get(name, []) + (self._by_last.get("*", []) if name != "*" else [])
        return [key for _place, key in sorted(places) if _section_matches(key, name, namespace)]

    @functools.cached_property
    def listed(self) -> str:
        return ", ".join(sorted(self.values))

    def line_of(self, key: str) -> int:
        if ":" in key or "\n" in key or key != key.strip(" \t"):
            return _line_of(self.text, key)
        if self._lines is None:
            self._lines = _key_lines(self.text)
        return self._lines.get(key, 1)


def check_parameter_files(package: Package, nodes: list) -> tuple:
    """A parameter file must have a section for the node it is given to."""
    issues, skipped = [], []
    by_name: dict = {}
    for path in package.files:
        if path.suffix in (".yaml", ".yml"):
            by_name.setdefault(path.name, []).append(path)
    loaded: dict = {}  # path -> _Sections, or None for a file that holds none
    declared_by: dict = {}  # entry module -> _Declared
    for node in nodes:
        source_path = node_source(package, node)
        source, tree = _source_tree(source_path)
        name = node.name if node.name_given else (
            _own_name(package, source_path, tree) if source_path is not None and tree is not None else None)
        if name is None:
            continue
        if any(isinstance(element, ast.Dict) for element, _constants in node.parameters):
            # The node is also configured inline. A shared file with no
            # section for it is then a normal arrangement, not an oversight.
            continue
        for element, constants in node.parameters:
            for basename in {os.path.basename(text) for text in constants
                             if text.endswith((".yaml", ".yml"))}:
                candidates = by_name.get(basename, [])
                if len(candidates) != 1:
                    continue
                path = candidates[0]
                if not HAS_YAML:
                    skipped.append("parameter files: PyYAML is not installed")
                    continue
                if path not in loaded:
                    text, data = _parameter_file(path)
                    loaded[path] = _Sections(text, data) if isinstance(data, dict) else None
                sections = loaded[path]
                if sections is None or not sections.decided:
                    continue
                matching = sections.matching(name, node.namespace)
                if not matching:
                    argument = _configuration(element, node.names)
                    origin = f" (the default of the launch argument '{argument}')" if argument else ""
                    issues.append(_issue(
                        package, node.file, node.line, "warning", "parameter-section",
                        f"node '{name}' is given {path.relative_to(package.root)}{origin}, which has no "
                        f"section for that name (sections: {sections.listed}); its "
                        "parameters stay at the defaults in the code."))
                    continue
                program = _node_program(package, source_path)
                if program is None or program.escapes or not program.constructors:
                    continue
                declared = declared_by.get(source_path)
                if declared is None or declared.program is not program:  # past the deadline each is read anew
                    declared = declared_by[source_path] = _Declared(program)
                if declared.names is None:
                    continue
                read = [str(path.relative_to(package.root)) for path, _text, _tree in program.files]
                shown = read[:3] + ([f"{len(read) - 3} more"] if len(read) > 3 else [])
                readers = (f"{read[0]} does not declare (it declares" if len(read) == 1 else
                           f"{', '.join(shown[:-1])} and {shown[-1]} do not declare (they declare")
                # A section that applies only under a pushed namespace may belong to
                # another robot that runs a node of this name: its parameters are not
                # held against this node.
                for key in [key for key in matching if _section_matches(key, name, node.namespace, 0)]:
                    values = sections.values[key]["ros__parameters"]
                    if not isinstance(values, dict):
                        continue
                    unknown = sorted(str(param) for param, value in values.items()
                                     if not declared.holds(str(param)) and not isinstance(value, dict))
                    for param in unknown:
                        issues.append(_issue(
                            package, path, sections.line_of(param), "warning",
                            "parameter-name",
                            f"section '{key}' sets '{param}', which {readers}: "
                            f"{declared.listed}); the value is ignored."))
    return issues, sorted(set(skipped))


def _parameter_file(path: Path) -> tuple:
    """(text, data) of a parameter file as rcl reads it; data is None when it cannot be read.

    rcl_yaml_param_parser takes a key as the scalar it is written as and has
    no timestamp type (parse.c parse_key and get_value): `on:` is the key
    'on' and an unquoted 2026-02-30 is a string, not a date PyYAML fails to
    build. A file that is not YAML, or holds a value that cannot be built
    (an explicit tag such as `!!bool maybe`), is recorded as unread.
    """
    text = _read(path)
    if text is None:
        return None, None
    data, failure = source_encoding.load_yaml(text, "ros_params", single=True)
    if failure is not None:
        _unread(path, "YAML that does not parse" if failure.syntax else str(failure))
        return text, None
    return text, data


def _sections(data: dict, prefix: str = "", depth: int = 4) -> dict:
    """Node sections of a parameter file: {"namespace/name": {"ros__parameters": ...}}.

    A section may sit under a namespace key instead of at the top level.
    """
    found = {}
    for key, value in data.items():
        if not isinstance(value, dict):
            continue
        name = f"{prefix}/{str(key).strip('/')}" if prefix else str(key)
        if "ros__parameters" in value:
            found[name] = value
        elif depth:
            found.update(_sections(value, name, depth - 1))
    return found


def _tokens_match(pattern: list, path: list) -> bool:
    """A parameter file node name against a node path: `*` is one token, `**` any number, None one not known.

    Read token by token with every length it may have covered so far, so that
    a name with many `**`, or a very long one, takes no more than their product.
    """
    covered = {0}  # how many tokens of path the pattern read so far may stand for
    for head in pattern:
        if head == "**":
            covered = set(range(min(covered), len(path) + 1))
        else:
            covered = {count + 1 for count in covered
                       if count < len(path) and (head == "*" or path[count] in (None, head))}
        if not covered:
            return False
    return len(path) in covered


def _section_matches(key: str, name: str, namespace: Optional[str] = None,
                     pushed: Optional[int] = None) -> bool:
    """Whether the section *key* can apply to the node *name* in *namespace*.

    A section applies to a node whose fully qualified name it matches: `demo`
    is `/demo` and does not apply to `/robot1/demo`. A namespace written with a
    leading slash is the whole namespace. A relative one, or none, may be
    preceded by namespaces pushed around the node, which a launch file does
    not show at the node: *pushed* is how many such tokens to assume, and None
    tries none to six.
    """
    pattern = [token for token in key.split("/") if token]
    tail = [token for token in (namespace or "").split("/") if token] + [name]
    if namespace is not None and namespace.startswith("/"):
        return _tokens_match(pattern, tail)
    counts = range(7) if pushed is None else (pushed,)
    return any(_tokens_match(pattern, [None] * count + tail) for count in counts)


def _is_test(path: Path) -> bool:
    """A test module or anything under a test directory."""
    name = path.name.rpartition(":")[0] or path.name
    return bool({"test", "tests"} & set(path.parts)) or name.startswith("test") or name.endswith(
        "_test.py")


_IMPORT_ERRORS = {"ImportError", "ModuleNotFoundError"}
_BROAD_ERRORS = {"Exception", "BaseException"}
_EXITS = {"exit", "_exit", "abort", "quit"}
_TRY = (ast.Try,) + ((ast.TryStar,) if hasattr(ast, "TryStar") else ())


def _caught(handler: ast.ExceptHandler) -> Optional[str]:
    """'import' when the handler names ImportError, 'broad' when it catches everything, else None."""
    if handler.type is None:
        return "broad"
    types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    names = set()
    for item in types:
        if isinstance(item, ast.Name):
            names.add(item.id)
        elif isinstance(item, ast.Attribute) and isinstance(item.value, ast.Name) and item.value.id == "builtins":
            names.add(item.attr)
    if names & _IMPORT_ERRORS:
        return "import"
    return "broad" if names & _BROAD_ERRORS else None


def _statements(body: list) -> list:
    """The nodes of *body*, without the bodies of functions and classes defined in it."""
    found: list = []
    stack = list(body)
    while stack:
        node = stack.pop()
        found.append(node)
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            stack.extend(ast.iter_child_nodes(node))
    return found


def _handled(handler: ast.ExceptHandler, imported: set) -> str:
    """What an except branch does with a failed import.

    'raise' when it raises again, 'exit' when it raises something else or
    ends the process, 'fallback' when it gives a replacement for an imported
    name, sets a flag or leaves the function or loop (the feature is turned
    off), 'none' when it only passes or logs.
    """
    nodes = _statements(handler.body)
    for node in nodes:
        if isinstance(node, ast.Raise) and node.exc is not None:
            return "exit"
        if isinstance(node, ast.Call) and _call_name(node) in _EXITS:
            return "exit"
    if any(isinstance(node, ast.Raise) for node in nodes):
        return "raise"
    for node in nodes:
        if isinstance(node, (ast.Return, ast.Continue, ast.Break)):
            return "fallback"
        if isinstance(node, (ast.Import, ast.ImportFrom)) and {
                (alias.asname or alias.name).split(".")[0] for alias in node.names} & imported:
            return "fallback"
        targets = (node.targets if isinstance(node, ast.Assign)
                   else [node.target] if isinstance(node, (ast.AnnAssign, ast.AugAssign)) else [])
        for target in targets:
            for item in ast.walk(target):
                if not isinstance(item, ast.Name):
                    continue
                value = getattr(node, "value", None)
                if item.id in imported or (isinstance(value, ast.Constant) and value.value in (None, True, False)):
                    return "fallback"
    return "none"


def _type_checking(test: ast.AST) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")


def _runtime_imports(tree: ast.AST) -> list:
    """[(top-level module, kind)] for every absolute import of *tree*.

    kind is 'required', 'optional' (an except branch that catches ImportError
    gives a replacement or turns the feature off), 'unsure' (the branch only
    passes or logs, so later code may still need the module) or 'typing'
    (under `if TYPE_CHECKING:`). A broad `except` makes no import optional, and
    a `try` around a function does not guard an import inside it.
    """
    parents: dict = {}
    for node in _nodes(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    found: list = []
    for node in _nodes(tree):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
            bound = {(alias.asname or alias.name).split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            modules = [node.module]
            bound = {alias.asname or alias.name for alias in node.names}
        else:
            continue
        kind, child, parent = "required", node, parents.get(node)
        while parent is not None:
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                break
            if isinstance(parent, ast.If) and _type_checking(parent.test) and child in parent.body:
                kind = "typing"
                break
            if isinstance(parent, _TRY) and child in parent.body:
                handler = next((item for item in parent.handlers if _caught(item)), None)
                if handler is not None:
                    outcome = "exit" if _caught(handler) == "broad" else _handled(handler, bound)
                    if outcome != "raise":
                        kind = {"exit": "required", "fallback": "optional", "none": "unsure"}[outcome]
                        break
            child, parent = parent, parents.get(parent)
        found.extend((module.split(".")[0], kind) for module in modules)
    return found


def check_dependencies(package: Package) -> list:
    """ROS packages the code imports must be declared in package.xml.

    An import whose failure the code handles is not a dependency: package.xml
    cannot say "optional". Where the except branch neither replaces the name
    nor turns anything off, the import is reported as a question, not as a
    missing dependency.
    """
    required: set = set()
    unsure: set = set()
    top_level: set = set()  # imported unconditionally, at module level
    for path in package.files:
        relative = path.relative_to(package.root)
        if (path.suffix != ".py" or path.name == "setup.py" or relative.parts[0] == "launch"
                or _is_test(relative)):
            continue
        _source, tree = _source_tree(path)
        if tree is None:
            continue
        for node in getattr(tree, "body", []):
            if isinstance(node, ast.Import):
                top_level.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                top_level.add(node.module.split(".")[0])
        for name, kind in _runtime_imports(tree):
            if kind == "required":
                required.add(name)
            elif kind == "unsure":
                unsure.add(name)
    # A module the package ships itself is not a dependency.
    own = {path.name for path in package.root.iterdir()} | {package.name}

    def undeclared(imported: set) -> list:
        needed = {name for name in imported if name in ROS_IMPORTS or name.endswith(INTERFACE_SUFFIXES)}
        if "rclpy" in package.depends:
            needed -= WITH_RCLPY
        return sorted(name for name in needed - own if not PROVIDED_BY.get(name, {name}) & package.depends)

    missing = undeclared(required)
    questioned = undeclared(unsure - required)
    issues = []
    if missing:
        them = "it" if len(missing) == 1 else "them"
        issues.append(_issue(
            package, package.root / "package.xml", 1, "warning", "dependencies",
            f"the code imports {', '.join(missing)}, but package.xml declares no dependency on "
            f"{them}. Unless another dependency brings {them} in, rosdep does not install {them} "
            "and a clean machine fails at import."))
    if questioned:
        them = "it" if len(questioned) == 1 else "them"
        issues.append(_issue(
            package, package.root / "package.xml", 1, "info", "dependencies",
            f"the code imports {', '.join(questioned)} inside `try/except ImportError`, and the except "
            f"branch neither replaces the name nor turns the feature off, so later code may still need "
            f"{them}; package.xml declares no dependency on {them}. If the package needs {them}, declare "
            f"{them}; if {them} {'is' if them == 'it' else 'are'} optional, give the except branch a "
            "fallback."))
    declared = " ".join(sorted(package.depends)).lower()
    third_party = top_level - own if package.setup_text is not None else set()
    if "rclpy" in package.depends:
        third_party -= KEYS_WITH_RCLPY
    keys = sorted(f"{name} (rosdep key {ROSDEP_KEYS[name][0]})" for name in third_party
                  if name in ROSDEP_KEYS and not any(part in declared for part in ROSDEP_KEYS[name][1]))
    if keys:
        them = "it" if len(keys) == 1 else "them"
        issues.append(_issue(
            package, package.root / "package.xml", 1, "warning", "dependencies",
            f"the code imports {', '.join(keys)}, but package.xml declares no dependency that "
            f"provides {them}. Unless another dependency brings {them} in, rosdep does not "
            f"install {them} and a clean machine fails at import."))
    return issues


def _comments(source: str) -> dict:
    """line (1-based) -> the comments on it; none at all when the source cannot be read as tokens.

    A line can hold two: the tokenizer counts lines by their line feeds, and a
    lone carriage return ends a comment too.
    """
    found: dict = {}
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.COMMENT:
                found.setdefault(token.start[0], []).append(token.string)
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return {}
    return found


def _self_attribute(node: Optional[ast.AST]) -> Optional[str]:
    if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
            and node.value.id == "self"):
        return node.attr
    return None


RE_EXPORT_DEPTH = 4  # imports followed through the package's own modules to find where a name comes from
_BUILTIN_NAMES = frozenset(dir(builtins))


def _module_level(tree: ast.AST):
    """The nodes of *tree* that run at module level: not inside a def, a class or a lambda."""
    pending = list(getattr(tree, "body", []))
    while pending:
        node = pending.pop()
        yield node
        if not isinstance(node, _FUNCTIONS + (ast.ClassDef, ast.Lambda)):
            pending.extend(ast.iter_child_nodes(node))


def _imported_file(package: Package, path: Path, node: ast.ImportFrom) -> tuple:
    """(inside, file): whether *node* imports from the package's own code, and the file it reads."""
    parts = node.module.split(".") if node.module else []
    if node.level:
        base = path.parent
        for _ in range(node.level - 1):
            base = base.parent
    elif parts and _is_dir(package.root / parts[0]):
        base = package.root
    else:
        return False, None
    target = base.joinpath(*parts)
    files = _module_files(package, target) if parts else [target / "__init__.py"]
    return True, files[0] if files and _is_file(files[0]) else None


RCLPY_NODE_CLASSES = {"Node", "LifecycleNode"}  # rclpy.node.Node, rclpy.lifecycle.LifecycleNode


@functools.lru_cache(maxsize=256)
def _parents(tree: ast.AST) -> dict:
    """id(node) -> the node it is written in."""
    return {id(child): node for node in _nodes(tree) for child in ast.iter_child_nodes(node)}


def _bound_nowhere(tree: ast.AST, node: ast.AST) -> bool:
    """Whether *node* is a name that no scope of the file, and no builtin, gives a value."""
    return isinstance(node, ast.Name) and not hasattr(builtins, node.id) and not any(
        scope.unknown or scope.star_import or scope.dynamic_namespace or node.id in scope.local
        for scope in _scope_bindings(tree).values())


@functools.lru_cache(maxsize=4096)
def _module_level_binders(tree: ast.AST) -> dict:
    """name -> the first import, def or class of the module level (in _module_level order) that binds it.

    Gathered in one walk of the module: a node's code asks for the names of
    its calls one by one.
    """
    found: dict = {}
    for node in _module_level(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                found.setdefault(alias.asname or alias.name.split(".")[0], node)
        elif isinstance(node, _FUNCTIONS + (ast.ClassDef,)):
            found.setdefault(node.name, node)
    return found


@functools.lru_cache(maxsize=4096)
def _module_binding(tree: ast.AST, name: str) -> Optional[ast.AST]:
    """The one module-level statement or value that binds *name*: an ImportFrom, Import, def,
    class or the value of `name = value`; None when there is not exactly one.

    Names that code adds to the module's namespace (_dynamic_namespace) do not
    hide the binding that is written: they matter only where a name is said
    not to exist.
    """
    module = _bindings(tree, tree)
    if (module is None or name not in module.local
            or module.count.get(name) != 1 or name in module.unresolvable):
        return None
    node = _module_level_binders(tree).get(name)
    return node if node is not None else module.single_value(name)


def _acts_as_node(cls: ast.ClassDef) -> bool:
    """*cls*, whose base is not found, uses itself as an rclpy node: it calls a node method it does not
    define (but the two whose signature is in question), hands itself to an action class or a spin function,
    or names its node."""
    methods = (_NODE_METHODS | {"get_clock", "add_on_set_parameters_callback"}) - {
        "create_publisher", "create_subscription"} - {item.name for item in cls.body if isinstance(item, _FUNCTIONS)}
    takers = _NODE_ACTIONS | {"spin", "spin_once", "spin_until_future_complete"}
    for call in ast.walk(cls):
        if not isinstance(call, ast.Call):
            continue
        if _self_attribute(call.func) in methods:
            return True
        if _call_name(call) in takers and call.args and _dotted_name(call.args[0]) == "self":
            return True
        if _call_name(call) == "__init__" and (any(keyword.arg == "node_name" for keyword in call.keywords) or any(
                (_text(value) or "").isidentifier() for value in call.args[:2])):
            return True  # super().__init__('name') or Base.__init__(self, 'name')
    return False


def _inherited_kind(tree: ast.AST, cls: ast.ClassDef, method: str, package: Package, path: Path,
                    depth: int = 2 * RE_EXPORT_DEPTH) -> str:
    """What the bases of *cls* offer as *method*: the _class_kind of the first, in MRO order, that has it or may.

    A base that is not found may be an rclpy node, or define the method with
    other parameters. The class is taken for a node when a later base is one,
    or when it acts as one.
    """
    kinds = [kind for kind in (_class_kind(tree, base, method, package, path, depth - 1) for base in cls.bases)
             if kind != "own"]
    if not kinds:
        return "unknown" if cls.keywords else "own"
    if kinds[0] != "external":
        return kinds[0]
    return next((kind for kind in kinds if kind in ("rclpy", "defines")),
                "rclpy" if _acts_as_node(cls) else "external")


def _class_kind(tree: ast.AST, expression: ast.AST, method: str, package: Package, path: Path,
                depth: int = 2 * RE_EXPORT_DEPTH) -> str:
    """What the class *expression* names offers as *method*.

    "rclpy": rclpy's Node or LifecycleNode, or a class that inherits the
    method from them; "defines": a class that defines the method before any
    rclpy class in its bases (in MRO order); "own": a class that derives from
    no rclpy class; "external": a class of another distribution that is not
    found where import-name looks (see _resolve_module) or cannot be read
    whole; "unknown" otherwise. A base and the import that brings it are a
    step each.
    """
    dotted = _dotted_name(expression)
    if dotted is None or not depth:
        return "unknown"
    head, _, rest = dotted.partition(".")
    if head == "rclpy":
        return "rclpy" if dotted.split(".")[-1] in RCLPY_NODE_CLASSES else "unknown"
    bound = _module_binding(tree, head)
    if isinstance(bound, ast.ClassDef) and not rest:
        if any(isinstance(node, _FUNCTIONS) and node.name == method for node in bound.body):
            return "defines"
        return _inherited_kind(tree, bound, method, package, path, depth)
    if isinstance(bound, ast.ImportFrom) and not rest:
        alias = next(alias for alias in bound.names if (alias.asname or alias.name) == head)
        if (bound.module or "").split(".")[0] == "rclpy" and not bound.level:
            return "rclpy" if alias.name in RCLPY_NODE_CLASSES else "unknown"
        inside, target = _imported_file(package, path, bound)
        if not inside:
            target = _resolve_module(package.roots, bound.module or "")
        other = _parse(_read(target)) if target is not None else None
        kind = "unknown" if target is None or other is None else _class_kind(
            other, ast.Name(id=alias.name, ctx=ast.Load()), method, package, target, depth - 1)
        return "external" if kind == "unknown" and not inside else kind
    return "unknown"


def _created_kind(tree: ast.AST, value: Optional[ast.AST], method: str, package: Package, path: Path) -> str:
    """_class_kind of the class whose call makes *value*; rclpy.create_node() makes an rclpy Node."""
    if not isinstance(value, ast.Call):
        return "unknown"
    if _call_name(value) == "create_node" and (_dotted_name(value.func) or "").split(".")[0] in (
            "rclpy", "create_node"):
        return "rclpy"
    return _class_kind(tree, value.func, method, package, path)


def _local_receiver(call: ast.Call, tree: ast.AST, package: Package, path: Path) -> bool:
    """The object *call* is made on is known not to be an rclpy node: its class defines the method (or
    derives from no rclpy class), or comes from another distribution and is not found.

    A receiver that cannot be read stays an rclpy node, as before.
    """
    if not isinstance(call.func, ast.Attribute):
        return False
    method, receiver = call.func.attr, call.func.value
    parents = _parents(tree)
    function: Optional[ast.AST] = None
    cls: Optional[ast.ClassDef] = None
    current: ast.AST = call
    while id(current) in parents:
        current = parents[id(current)]
        if function is None and isinstance(current, _FUNCTIONS + (ast.Lambda,)):
            function = current
        if isinstance(current, ast.ClassDef):
            cls = current
            break
    kinds: list = []
    if isinstance(receiver, ast.Call) and _call_name(receiver) == "super" and cls is not None:
        kinds = [_inherited_kind(tree, cls, method, package, path)] if cls.bases else []
    elif isinstance(receiver, ast.Name) and receiver.id == "self" and cls is not None:
        kinds = [_class_kind(tree, ast.Name(id=cls.name, ctx=ast.Load()), method, package, path)]
    elif isinstance(receiver, ast.Call):
        kinds = [_created_kind(tree, receiver, method, package, path)]
    elif isinstance(receiver, ast.Name) and function is not None:
        scope = _bindings(tree, function)
        owner = _resolve(scope, receiver.id) if scope is not None else None
        if owner is not None and receiver.id in owner.params and isinstance(owner.node, _FUNCTIONS):
            spec = owner.node.args
            arg = next((arg for arg in spec.posonlyargs + spec.args + spec.kwonlyargs if arg.arg == receiver.id),
                       None)
            if arg is not None and arg.annotation is not None:
                kinds = [_class_kind(tree, arg.annotation, method, package, path)]
        elif owner is not None:
            kinds = [_created_kind(tree, owner.single_value(receiver.id), method, package, path)]
    elif (isinstance(receiver, ast.Attribute) and isinstance(receiver.value, ast.Name)
          and receiver.value.id == "self" and cls is not None):
        values: list = []
        for node in ast.walk(cls):
            targets = node.targets if isinstance(node, ast.Assign) else (
                [node.target] if isinstance(node, (ast.AnnAssign, ast.AugAssign)) else [])
            for target in targets:
                for item in ast.walk(target):
                    if (isinstance(item, ast.Attribute) and item.attr == receiver.attr
                            and isinstance(item.ctx, ast.Store)):
                        values.append(node.value if target is item and isinstance(node, (
                            ast.Assign, ast.AnnAssign)) else None)
        kinds = [_created_kind(tree, value, method, package, path) for value in values]
    return bool(kinds) and all(kind in ("defines", "own", "external") for kind in kinds)


# ----------------------------------------------------------- node programs
#
# What a launched node declares and which names it uses is read from its
# entry module and the package modules that module imports, as long as the
# node object stays inside that code: handed to a library (tf2_ros,
# diagnostic_updater, message_filters, wait_for_message, a thread), it may
# declare parameters and create endpoints this file cannot see, and nothing
# is judged.

MAX_PROGRAM_FILES = 64  # modules read for one node, the entry module among them
# Calls that take the node and create no endpoint nor declare a parameter: rclpy's
# spin functions add it to an executor and take it out again (rclpy __init__.py
# spin, spin_once, spin_until_future_complete; executors.py add_node, remove_node).
_NODE_KEEPERS = {"spin", "spin_once", "spin_until_future_complete", "add_node", "remove_node", "destroy_node"}
# rclpy.action classes take the node to create the endpoints _names_used reads.
_NODE_ACTIONS = {"ActionServer", "ActionClient"}
# Builtins that look at an object and keep nothing of it.
_LOOKING_BUILTINS = {"print", "str", "repr", "format", "id", "hash", "type", "isinstance", "issubclass",
                     "hasattr", "getattr", "len", "bool"}
# Node methods that show a class of unknown origin acts as a node.
_NODE_METHODS = {"create_publisher", "create_subscription", "create_client", "create_service", "create_timer",
                 "declare_parameter", "declare_parameters", "get_parameter", "get_parameters", "get_logger"}


@dataclass
class _Program:
    files: list  # (path, source, tree): the entry module first, then the package modules it imports
    constructors: list  # the calls that create an rclpy node: super().__init__, Node(), create_node()
    # True: every node the program makes is a LifecycleNode; False: none is; None: some are
    lifecycle: Optional[bool]
    escapes: bool  # the node is handed to code outside the program


def _import_targets(package: Package, path: Path, node: ast.AST) -> Optional[list]:
    """Package files an import statement reads; None when it imports package code that cannot be found.

    Looked up once in a run for each statement of a file: the code a node runs
    asks again for every call it follows.
    """
    key = (path, type(node).__name__, getattr(node, "module", None), getattr(node, "level", None),
           tuple(alias.name for alias in getattr(node, "names", ())))
    if key not in package.imports:
        package.imports[key] = _find_import_targets(package, path, node)
    targets = package.imports[key]
    return None if targets is None else list(targets)


def _find_import_targets(package: Package, path: Path, node: ast.AST) -> Optional[list]:
    targets: list = []
    if isinstance(node, ast.ImportFrom):
        parts = node.module.split(".") if node.module else []
        if node.level:
            base = path.parent
            for _ in range(node.level - 1):
                base = base.parent
        elif parts and (_is_file(package.root / parts[0] / "__init__.py")
                        or _is_file(package.root / f"{parts[0]}.py")):
            base = package.root
        else:
            return []
        directory = base.joinpath(*parts)
        targets = _module_files(package, directory) if parts else [
            path for path in (directory / "__init__.py",) if _is_file(path)]
        for alias in node.names:
            targets += _module_files(package, directory / alias.name)
        return targets or None
    if isinstance(node, ast.Import):
        for alias in node.names:
            first = alias.name.split(".")[0]
            if not (_is_file(package.root / first / "__init__.py") or _is_file(package.root / f"{first}.py")):
                continue
            files = _module_files(package, package.root.joinpath(*alias.name.split(".")))
            if not files:
                return None
            targets += files
    return targets


def _rclpy_name(tree: ast.AST, dotted: str) -> str:
    """*dotted* with a first name that is imported from rclpy written out: `rn.Node` may be rclpy.node.Node."""
    head, _, rest = dotted.partition(".")
    bound = _module_binding(tree, head) if rest else None
    if not isinstance(bound, (ast.Import, ast.ImportFrom)):
        return dotted
    alias = next(alias for alias in bound.names if (alias.asname or alias.name.split(".")[0]) == head)
    if isinstance(bound, ast.ImportFrom):
        module = f"{'.' * bound.level}{bound.module}.{alias.name}"
    else:
        module = alias.name if alias.asname else head
    return f"{module}.{rest}" if module.split(".")[0] == "rclpy" else dotted


def _rclpy_class(tree: ast.AST, expression: ast.AST, package: Package, path: Path,
                 depth: int = RE_EXPORT_DEPTH) -> str:
    """What a base class expression is: "Node" or "LifecycleNode" (rclpy's, or a package class
    deriving from it), "own" (a builtin, or a package class deriving from neither), "external"
    (a class of another distribution) or "unknown"."""
    dotted = _dotted_name(expression)
    if dotted is None or not depth:
        return "unknown"
    dotted = _rclpy_name(tree, dotted)
    head, _, rest = dotted.partition(".")
    last = dotted.split(".")[-1]
    if head == "rclpy":
        return last if last in RCLPY_NODE_CLASSES else "external"
    bound = _module_binding(tree, head)
    if bound is None and dotted in _BUILTIN_NAMES:
        return "own"
    if isinstance(bound, ast.ClassDef) and not rest:
        if bound.keywords:
            return "unknown"
        kinds = [_rclpy_class(tree, base, package, path, depth - 1) for base in bound.bases]
        for kind in ("LifecycleNode", "Node", "unknown", "external"):
            if kind in kinds:
                return kind
        return "own"
    if isinstance(bound, ast.ImportFrom) and not rest:
        alias = next(alias for alias in bound.names if (alias.asname or alias.name) == head)
        if (bound.module or "").split(".")[0] == "rclpy" and not bound.level:
            return alias.name if alias.name in RCLPY_NODE_CLASSES else "external"
        targets = _import_targets(package, path, bound)
        if targets == []:
            return "external"
        modules = [item for item in targets or [] if item.stem != alias.name and not (
            item.name == "__init__.py" and item.parent.name == alias.name)]
        if not modules:
            return "unknown"  # not found, or a module rather than a class
        _source, other = _source_tree(modules[0])
        if other is None:
            return "unknown"
        return _rclpy_class(other, ast.Name(id=alias.name, ctx=ast.Load()), package, modules[0], depth - 1)
    if isinstance(bound, ast.Import) and rest:
        return "external" if not _is_dir(package.root / head) else "unknown"
    return "unknown"


@functools.lru_cache(maxsize=65536)
def _rclpy_callable(tree: ast.AST, expression: ast.AST) -> bool:
    """*expression* names rclpy.create_node or rclpy's own Node or LifecycleNode class."""
    dotted = _dotted_name(expression)
    if dotted is None:
        return False
    dotted = _rclpy_name(tree, dotted)
    head, _, rest = dotted.partition(".")
    if head == "rclpy":
        return dotted.split(".")[-1] in RCLPY_NODE_CLASSES | {"create_node"}
    bound = _module_binding(tree, head)
    if isinstance(bound, ast.ImportFrom) and not rest and not bound.level and (
            bound.module or "").split(".")[0] == "rclpy":
        alias = next(alias for alias in bound.names if (alias.asname or alias.name) == head)
        return alias.name in RCLPY_NODE_CLASSES | {"create_node"}
    return False


def _arguments(call: ast.Call) -> list:
    """(position, expression) for what *call* passes; position is an index, a keyword name, or None
    for a value inside a container or a starred argument."""
    found: list = []
    pending: list = [(index, arg) for index, arg in enumerate(call.args)]
    pending += [(keyword.arg, keyword.value) for keyword in call.keywords]
    while pending:
        position, item = pending.pop()
        if isinstance(item, ast.Starred):
            pending.append((None, item.value))
        elif isinstance(item, (ast.Tuple, ast.List, ast.Set)):
            pending.extend((None, element) for element in item.elts)
        elif isinstance(item, ast.Dict):
            pending.extend((None, element) for element in item.values + item.keys if element is not None)
        else:
            found.append((position, item))
    return found


@functools.lru_cache(maxsize=65536)
def _enclosing(tree: ast.AST, node: ast.AST, kinds: tuple) -> Optional[ast.AST]:
    parents = _parents(tree)
    current = node
    while id(current) in parents:
        current = parents[id(current)]
        if isinstance(current, kinds):
            return current
    return None


def _callee(tree: ast.AST, call: ast.Call, files: dict, package: Package, path: Path) -> tuple:
    """(kind, function) for a call given the node: ("keeps", None) when it only spins the node or
    is an rclpy action, ("inside", def) for a def of the program, ("builtin", None) for a builtin,
    and ("outside", None) otherwise. super(Class, node) gives the node's own methods, vars() its own
    attributes, and setattr() stores in it (or hands it on, see _node_escapes)."""
    name = _call_name(call)
    func = call.func
    if name in _NODE_KEEPERS or name in _NODE_ACTIONS:
        return "keeps", None
    if name == "__init__":
        return "keeps", None  # super().__init__ or a base __init__: the node constructing itself
    owner: Optional[ast.AST] = None
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "self":
        owner = _enclosing(tree, call, (ast.ClassDef,))
        name_in_owner = func.attr
        method = next((item for item in getattr(owner, "body", []) if isinstance(item, _FUNCTIONS)
                       and item.name == name_in_owner), None)
        return ("inside", method) if method is not None else ("outside", None)
    if not isinstance(func, ast.Name):
        return "outside", None
    bound = _module_binding(tree, func.id)
    if bound is None:
        module = _bindings(tree, tree)
        builtin = (module is not None and func.id in _LOOKING_BUILTINS | {"super", "vars", "setattr"}
                   and func.id not in module.local)
        return ("builtin", None) if builtin else ("outside", None)
    if isinstance(bound, ast.ImportFrom):
        targets = _import_targets(package, path, bound) or []
        alias = next(alias for alias in bound.names if (alias.asname or alias.name) == func.id)
        for target in targets:
            if target in files:
                found = _module_binding(files[target], alias.name)
                if isinstance(found, _FUNCTIONS + (ast.ClassDef,)):
                    bound = found
                    break
    if isinstance(bound, _FUNCTIONS):
        return "inside", bound
    if isinstance(bound, ast.ClassDef):
        init = next((item for item in bound.body if isinstance(item, _FUNCTIONS) and item.name == "__init__"), None)
        return ("inside", init) if init is not None else ("outside", None)
    return "outside", None


def _parameter_at(function: ast.AST, position, method: bool) -> Optional[str]:
    """The parameter of *function* an argument at *position* binds; None when it cannot be told."""
    spec = function.args  # type: ignore[attr-defined]
    if isinstance(position, int):
        ordered = [arg.arg for arg in spec.posonlyargs + spec.args][1 if method else 0:]
        return ordered[position] if position < len(ordered) else None
    if isinstance(position, str):
        names = {arg.arg for arg in spec.args + spec.kwonlyargs}
        return position if position in names else None
    return None


def _node_program(package: Package, path: Optional[Path]) -> Optional[_Program]:
    """The code a launched node runs, or None when it cannot be read whole.

    Read once in a run for each entry module, however many launched nodes
    run it and whichever check asks; an answer the time limit cut short is
    not kept. The package's files do not change during a run.
    """
    if path is None:
        return None
    if path in package.programs:
        return package.programs[path]
    program = _read_node_program(package, path)
    if not _expired(_deadline()):
        package.programs[path] = program
    return program


@functools.lru_cache(maxsize=4096)
def _program_nodes(tree: ast.AST) -> tuple:
    """The nodes of *tree* that tell what a program does, picked once for all the launched nodes that share it."""
    return tuple(node for node in _nodes(tree) if isinstance(node, (
        ast.Import, ast.ImportFrom, ast.ClassDef, ast.Call, ast.Return, ast.Assign, ast.AnnAssign, ast.NamedExpr)))


def _imported_by_name(call: ast.Call) -> Optional[ast.Import]:
    """The import statement that does what this import_module() call does; None when its name does not tell.

    `package + '.msg'` and f'{package}.msg' (.srv, .action) name the module of
    a generated interface package: it holds classes, no node, and reads as a
    statement that imports nothing.
    """
    name = _argument(call, 0, "name") if _call_name(call) == "import_module" else None
    text = _text(name) if name is not None else None
    if text is not None:
        return None if text.startswith(".") else ast.Import(names=[ast.alias(name=text)])
    last = name.right if isinstance(name, ast.BinOp) and isinstance(name.op, ast.Add) else (
        name.values[-1] if isinstance(name, ast.JoinedStr) and name.values else None)
    message = last is not None and (_text(last) or "").endswith((".msg", ".srv", ".action"))
    return ast.Import(names=[]) if message else None


def _read_node_program(package: Package, path: Path) -> Optional[_Program]:
    files: dict = {}
    sources: list = []
    queue, seen = [path], {path}
    while queue:
        current = queue.pop(0)
        source, tree = _source_tree(current)
        if tree is None or source is None:
            return None
        files[current] = tree
        sources.append((current, source, tree))
        for node in _program_nodes(tree):
            if isinstance(node, ast.Call) and _call_name(node) in ("import_module", "__import__"):
                node = _imported_by_name(node)
                if node is None:
                    return None  # imports a module by a name computed at run time
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            targets = _import_targets(package, current, node)
            if targets is None:
                return None
            for target in targets:
                if target not in seen:
                    seen.add(target)
                    queue.append(target)
        if len(seen) > MAX_PROGRAM_FILES:
            return None
    constructors: list = []
    kinds_made: set = set()
    node_classes: set = set()
    for current, _source, tree in sources:
        if _expired(_deadline()):
            return None
        for cls in _program_nodes(tree):
            if not isinstance(cls, ast.ClassDef):
                continue
            kinds = {_rclpy_class(tree, base, package, current) for base in cls.bases}
            if kinds & RCLPY_NODE_CLASSES:
                if kinds & {"unknown", "external"} or cls.keywords:
                    return None  # another base may declare parameters or create endpoints
                node_classes.add(id(cls))
                kinds_made.add("LifecycleNode" if "LifecycleNode" in kinds else "Node")
                if any(_rclpy_callable(tree, base) for base in cls.bases):
                    constructors += [
                        call for call in ast.walk(cls) if isinstance(call, ast.Call)
                        and isinstance(call.func, ast.Attribute) and call.func.attr == "__init__"
                        and (isinstance(call.func.value, ast.Call) and _call_name(call.func.value) == "super"
                             or _rclpy_callable(tree, call.func.value))]
            elif kinds & {"unknown", "external"} and any(
                    isinstance(call, ast.Call) and _self_attribute(call.func) in _NODE_METHODS
                    for call in ast.walk(cls)):
                return None  # a class of unknown origin that acts as a node
        for call in _program_nodes(tree):
            if isinstance(call, ast.Call) and _rclpy_callable(tree, call.func):
                constructors.append(call)
                kinds_made.add("LifecycleNode" if _call_name(call) == "LifecycleNode" else "Node")
    escapes = _node_escapes(sources, files, node_classes, package)
    lifecycle = None if len(kinds_made) > 1 else kinds_made == {"LifecycleNode"}
    return _Program(files=sources, constructors=constructors, lifecycle=lifecycle, escapes=escapes)


def _node_escapes(sources: list, files: dict, node_classes: set, package: Package) -> bool:
    """The node object reaches code outside the program: a call of another distribution is given
    it, or a def of the program is given it in a way the parameters do not show."""
    names: set = set()  # (id(scope that binds it), name) bound to the node
    attributes: set = set()  # attribute names the node is stored in
    parameters: set = set()  # (id(def), name)
    returners: set = set()  # id(def) of defs that return the node

    def variable(tree: ast.AST, item: ast.Name) -> tuple:
        """The variable *item* is: a name in another function is another one, `self` is one in a whole class."""
        cls = _enclosing(tree, item, (ast.ClassDef,)) if item.id == "self" else None
        if cls is not None:
            return id(cls), item.id
        scope = _scope_of(tree, item)
        owner = _resolve(scope, item.id) if scope is not None else None
        return id(owner.node if owner is not None else tree), item.id

    def is_node(tree: ast.AST, current: Path, item: ast.AST) -> bool:
        if isinstance(item, ast.Name):
            if variable(tree, item) in names:
                return True
            cls = _enclosing(tree, item, (ast.ClassDef,))
            if item.id == "self" and cls is not None and id(cls) in node_classes:
                return True
            function = _enclosing(tree, item, _FUNCTIONS)
            return function is not None and (id(function), item.id) in parameters
        if isinstance(item, ast.Attribute):
            return item.attr in attributes
        if isinstance(item, ast.Call):
            if _rclpy_callable(tree, item.func) or _rclpy_class(
                    tree, item.func, package, current) in RCLPY_NODE_CLASSES:
                return True
            kind, function = _callee(tree, item, files, package, current)
            return kind == "inside" and id(function) in returners
        return False

    for _round in range(8):
        before = (len(names), len(attributes), len(parameters), len(returners))
        for current, _source, tree in sources:
            if _expired(_deadline()):
                return True
            for node in _program_nodes(tree):
                if isinstance(node, ast.Return) and node.value is not None and is_node(tree, current, node.value):
                    function = _enclosing(tree, node, _FUNCTIONS)
                    if function is not None:
                        returners.add(id(function))
                if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and node.value is not None \
                        and is_node(tree, current, node.value):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    for target in targets:
                        for item in ast.walk(target):
                            if isinstance(item, ast.Name):
                                names.add(variable(tree, item))
                            elif isinstance(item, ast.Attribute):
                                attributes.add(item.attr)
                if not isinstance(node, ast.Call):
                    continue
                given = [position for position, item in _arguments(node) if is_node(tree, current, item)]
                if not given:
                    continue
                kind, function = _callee(tree, node, files, package, current)
                if kind == "keeps" or kind == "builtin" and (_call_name(node) != "setattr" or given == [0]):
                    continue
                if kind == "outside" or function is None:
                    return True
                method = _enclosing_class_def(files, function)
                for position in given:
                    parameter = _parameter_at(function, position, method)
                    if parameter is None:
                        return True
                    parameters.add((id(function), parameter))
        if (len(names), len(attributes), len(parameters), len(returners)) == before:
            return False
    return True


def _enclosing_class_def(files: dict, function: ast.AST) -> bool:
    """*function* is written directly in a class body and is no staticmethod, so its first parameter
    is the instance (or the class)."""
    if any(_dotted_name(decorator) == "staticmethod" for decorator in getattr(function, "decorator_list", [])):
        return False
    for tree in files.values():
        parent = _parents(tree).get(id(function))
        if parent is not None:
            return isinstance(parent, ast.ClassDef)
    return False


def _program_parameters(program: _Program) -> Optional[set]:
    """Parameter names the program declares, or None when that cannot be read off its files.

    declare_parameters(namespace, ...) declares 'namespace.name'; Humble looks
    the override up by the bare name, later distributions by the full one
    (rclpy node.py, docs/sources.json), so both are taken as declared. A
    namespace that is not written out is kept as '*' (any namespace).
    """
    declared: set = set()
    for _path, source, tree in program.files:
        if "automatically_declare_parameters_from_overrides" in source or (
                "allow_undeclared_parameters" in source):
            return None
        for call in _program_nodes(tree):
            if not isinstance(call, ast.Call) or _call_name(call) not in ("declare_parameter", "declare_parameters"):
                continue
            if _opaque(call):
                return None  # *args or **kwargs: the declared name is not written here
            if _call_name(call) == "declare_parameter":
                name = _text(_argument(call, 0, "name") or ast.Constant(None))
                if name is None:
                    return None
                declared.add(name)
                continue
            namespace = _text(_argument(call, 0, "namespace") or ast.Constant(None))
            if namespace is None:
                namespace = "*"
            listed = _argument(call, 1, "parameters")
            if not isinstance(listed, (ast.List, ast.Tuple)):
                return None
            for item in listed.elts:
                first = item.elts[0] if isinstance(item, (ast.Tuple, ast.List)) and item.elts else None
                name = _text(first) if first is not None else None
                if name is None:
                    return None
                declared.add(name)
                if namespace:
                    declared.add(f"{namespace}.{name}")
    return declared


class _Declared:
    """The parameters one program declares (None: not known), read once for all the nodes that run it."""

    def __init__(self, program: _Program):
        self.program = program
        self.names = _program_parameters(program)
        accepted = (self.names or set()) | IMPLICIT_PARAMETERS
        self._accepted = accepted
        self._any_namespace = tuple(entry[1:] for entry in accepted if entry.startswith("*."))

    @functools.cached_property
    def listed(self) -> str:
        return ", ".join(sorted(self.names or ())) or "nothing"

    def holds(self, key: str) -> bool:
        """*key* names one of them; '*.name' stands for name under any namespace."""
        return key in self._accepted or key.endswith(self._any_namespace)


# Endpoints rclpy and rcl create for every node, with the constructor flag that
# turns each off and its default (rclpy node.py, lifecycle/node.py,
# parameter_service.py, logging_service.py, type_description_service.py,
# time_source.py; rcl logging_rosout.c, rcl_lifecycle com_interface.c; cited in
# docs/sources.json). "maybe": present or not depending on what runs.
# (kind, name, flag or "maybe" or None for always, default, first distribution, lifecycle only)
_INTRINSIC_ENDPOINTS = (
    ("topic", "/parameter_events", None, True, "humble", False),
    ("topic", "/rosout", "enable_rosout", True, "humble", False),
    ("service", "~/describe_parameters", "start_parameter_services", True, "humble", False),
    ("service", "~/get_parameter_types", "start_parameter_services", True, "humble", False),
    ("service", "~/get_parameters", "start_parameter_services", True, "humble", False),
    ("service", "~/list_parameters", "start_parameter_services", True, "humble", False),
    ("service", "~/set_parameters", "start_parameter_services", True, "humble", False),
    ("service", "~/set_parameters_atomically", "start_parameter_services", True, "humble", False),
    ("service", "~/get_logger_levels", "enable_logger_service", False, "jazzy", False),
    ("service", "~/set_logger_levels", "enable_logger_service", False, "jazzy", False),
    ("service", "~/get_type_description", "maybe", True, "jazzy", False),  # parameter start_type_description_service
    ("topic", "/clock", "maybe", True, "humble", False),  # subscribed while use_sim_time is true
    ("service", "~/change_state", "enable_communication_interface", True, "humble", True),
    ("service", "~/get_state", "enable_communication_interface", True, "humble", True),
    ("service", "~/get_available_states", "enable_communication_interface", True, "humble", True),
    ("service", "~/get_available_transitions", "enable_communication_interface", True, "humble", True),
    ("service", "~/get_transition_graph", "enable_communication_interface", True, "humble", True),
    ("topic", "~/transition_event", "enable_communication_interface", True, "humble", True),
)


def _flag(program: _Program, flag: str, default: bool) -> Optional[bool]:
    """The value the node's one constructor gives *flag*; None when it cannot be read."""
    if len(program.constructors) != 1:
        return None
    call = program.constructors[0]
    if _opaque(call):
        return None
    value = _keyword(call, flag)
    if value is None:
        return default
    return value.value if isinstance(value, ast.Constant) and isinstance(value.value, bool) else None


def _intrinsic_state(program: _Program, reached: Callable) -> tuple:
    """("present" | "maybe" | "absent" | "none", reason) for the endpoint rclpy itself would create
    that a remap rule applies to (*reached* of its kind and name); "none" when there is no such endpoint."""
    states = []
    for kind, name, flag, default, since, lifecycle_only in _INTRINSIC_ENDPOINTS:
        if not reached([(kind, name)]):
            continue
        if lifecycle_only and program.lifecycle is not True:
            if program.lifecycle is None:
                states.append(("maybe", ""))
            continue
        if flag is None:
            states.append(("present", ""))
        elif flag == "maybe":
            states.append(("maybe", ""))
        else:
            value = _flag(program, flag, default)
            if value is None:
                states.append(("maybe", ""))
            elif value:
                states.append(("present", ""))
            elif since == "humble":
                states.append(("absent", f"the node is created with {flag}=False"))
            else:
                states.append(("absent", f"this service exists only from {since.capitalize()} on, and only "
                               f"when the node is created with {flag}=True"))
    if not states:
        return "none", ""
    for state in ("present", "maybe"):
        if any(item[0] == state for item in states):
            return state, ""
    return "absent", states[0][1]


def check_node_source(package: Package, path: Path) -> list:
    """rclpy calls that are wrong as written, whatever the rest of the system does."""
    source, tree = _source_tree(path)
    if tree is None or source is None or "rclpy" not in source:
        return []
    issues = []
    comments: Optional[dict] = None  # of the whole file, read for its first timer

    def add(node, severity, check, message):
        issues.append(_issue(package, path, node.lineno, severity, check, message))

    for call in _node_calls(tree):
        allowed = RCLPY_KEYWORDS.get(_call_name(call))
        if allowed is None:
            continue
        for keyword in call.keywords:
            if keyword.arg not in allowed:
                add(call, "error", "keyword-argument",
                    f"{_call_name(call)}() has no parameter '{keyword.arg}' (its parameters "
                    f"are: {', '.join(sorted(allowed))}); rclpy raises TypeError when this "
                    "line runs.")
    for call in _nodes(tree):
        if not isinstance(call, ast.Call) or _opaque(call):
            continue
        name = _call_name(call)
        if name == "create_subscription" and len(call.args) < 4 and _keyword(call, "qos_profile") is None:
            if not _local_receiver(call, tree, package, path):
                add(call, "error", "missing-qos",
                    "create_subscription() is called without a QoS profile or depth; rclpy raises "
                    "TypeError when the node is constructed.")
        elif name == "create_publisher" and len(call.args) < 3 and _keyword(call, "qos_profile") is None:
            if _local_receiver(call, tree, package, path):
                continue
            add(call, "error", "missing-qos",
                "create_publisher() is called without a QoS profile or depth; rclpy raises "
                "TypeError when the node is constructed.")
        elif name == "create_timer" and call.args:
            period = call.args[0]
            if isinstance(period, ast.Constant) and isinstance(period.value, (int, float)) and not isinstance(
                    period.value, bool):
                if comments is None:
                    comments = _comments(source)
                issue = _timer_period(call, float(period.value), comments)
                if issue:
                    add(call, "warning", "timer-period", issue)

    issues.extend(_callback_signatures(package, path, tree))
    issues.extend(_methods_without_self(package, path, tree))
    # Whether a blocking call inside a callback deadlocks depends on the
    # executor and the callback groups. With either in play it is not decided.
    if re.search(r"MultiThreadedExecutor|CallbackGroup|callback_group", source):
        return issues
    for cls in _nodes(tree):
        if not isinstance(cls, ast.ClassDef):
            continue
        callbacks: set = set()
        clients: set = set()
        for node in ast.walk(cls):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) and _call_name(
                    node.value) == "create_client":
                clients.update(filter(None, (_self_attribute(target) for target in node.targets)))
            if not isinstance(node, ast.Call) or _opaque(node):
                continue
            position = {"create_subscription": 2, "create_timer": 1, "create_service": 2}.get(
                _call_name(node))
            if position is not None:
                callback = _self_attribute(_argument(node, position, "callback"))
                if callback:
                    callbacks.add(callback)
        for method in cls.body:
            if not isinstance(method, ast.FunctionDef) or method.name not in callbacks:
                continue
            for call in ast.walk(method):
                if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                    continue
                func = call.func
                if func.attr == "call" and _self_attribute(func.value) in clients:
                    add(call, "warning", "blocking-call",
                        f"synchronous service call inside the callback {method.name}(): the "
                        "executor running this callback is the one that must deliver the "
                        "response, so with the default single-threaded executor the call never "
                        "returns. Use call_async() and handle the future.")
                elif func.attr in SPIN_CALLS and isinstance(func.value, ast.Name) and (
                        func.value.id == "rclpy"):
                    add(call, "warning", "blocking-call",
                        f"rclpy.{func.attr}() inside the callback {method.name}(): the node is "
                        "already being spun by the executor that called this callback. Use "
                        "call_async() with add_done_callback(), or a separate callback group "
                        "and executor.")
    return issues


def _node_classes(tree: ast.AST) -> list:
    """Classes whose only bases are rclpy's Node or LifecycleNode, by name.

    Another base may define methods with the same names and other parameters
    (rclpy's experimental AsyncNode does), so such a class is not judged.
    """
    found = []
    for cls in _nodes(tree):
        if isinstance(cls, ast.ClassDef) and cls.bases and all(
                getattr(base, "attr", getattr(base, "id", "")) in ("Node", "LifecycleNode")
                for base in cls.bases):
            found.append(cls)
    return found


def _methods_without_self(package: Package, path: Path, tree: ast.AST) -> list:
    """A method that uses self and does not take it: NameError the first time it runs."""
    issues = []
    module_names = {target.id for node in getattr(tree, "body", []) if isinstance(node, ast.Assign)
                    for target in node.targets if isinstance(target, ast.Name)}
    for cls in _nodes(tree):
        if not isinstance(cls, ast.ClassDef):
            continue
        for method in cls.body:
            if not isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)) or method.decorator_list:
                continue
            spec = method.args
            parameters = {arg.arg for arg in spec.posonlyargs + spec.args + spec.kwonlyargs}
            if "self" in parameters or "self" in module_names or spec.vararg or spec.kwarg:
                continue
            bound = {node.id for node in ast.walk(method)
                     if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)}
            nested = any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda,
                                           ast.Global, ast.Nonlocal))
                         for node in ast.walk(method) if node is not method)
            uses = [node for node in ast.walk(method)
                    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                    and node.value.id == "self"]
            if not uses or "self" in bound or nested:
                continue
            issues.append(_issue(
                package, path, method.lineno, "error", "missing-self",
                f"{cls.name}.{method.name}() uses self at line {uses[0].lineno} but does not "
                "take it as a parameter; when it is called as a method the first argument is "
                "bound to the wrong name and the body raises NameError or TypeError."))
    return issues


# Calls that read a container without keeping or changing it.
_READERS = {"len", "sorted", "list", "tuple", "set", "frozenset", "any", "all", "enumerate",
            "print", "str", "repr", "min", "max", "sum", "reversed", "iter", "bool", "isinstance"}
_FRESH = {"list", "dict", "set", "sorted", "tuple", "frozenset"}


def _fresh_local(func: ast.AST, name: str) -> bool:
    """*name* is bound once in *func* to a new container and nothing else can reach it.

    Then only a statement that names it can change it: it is never passed to a
    call that might keep it, never given another name and never stored.
    """
    bound = 0
    for node in ast.walk(func):
        if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == name for target in node.targets):
            value = node.value
            fresh = isinstance(value, (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.SetComp,
                                       ast.DictComp)) or (
                isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
                and value.func.id in _FRESH)
            if not fresh or len(node.targets) != 1:
                return False
            bound += 1
        elif isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, (ast.Store, ast.Del)):
            parent_ok = False  # every other binding (loop target, with, augmented, import) is not fresh
            if not parent_ok and not any(
                    isinstance(a, ast.Assign) and node in a.targets for a in ast.walk(func)):
                return False
    if bound != 1:
        return False
    for node in ast.walk(func):
        if isinstance(node, ast.Call):
            reader = isinstance(node.func, ast.Name) and node.func.id in _READERS
            passed = list(node.args) + [keyword.value for keyword in node.keywords]
            if not reader and any(isinstance(item, ast.Name) and item.id == name
                                  for arg in passed for item in ast.walk(arg)):
                return False
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Return, ast.Yield,
                               ast.YieldFrom)) and node.value is not None:
            if any(isinstance(item, ast.Name) and item.id == name for item in ast.walk(node.value)):
                if not (isinstance(node, ast.Assign) and isinstance(node.value, ast.Compare)):
                    return False
    return not _named_again(func, name)


def _named_again(func: ast.AST, name: str) -> bool:
    """`:=`, a match, a with statement or a loop over something that holds *name* gives it another name."""
    def names(*parts: ast.AST) -> bool:
        return any(isinstance(item, ast.Name) and item.id == name for part in parts for item in ast.walk(part))

    for node in ast.walk(func):
        if isinstance(node, ast.NamedExpr) and names(node.value) or (
                isinstance(node, ast.Match) and names(node.subject)) or (
                isinstance(node, ast.withitem) and names(node.context_expr)):
            return True
        if not isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            continue
        for part in ast.walk(node.iter):  # a loop over the container itself gives its items a name, not it
            if isinstance(part, (ast.List, ast.Tuple, ast.Set, ast.Dict)) and names(part) or (
                    isinstance(part, (ast.ListComp, ast.SetComp, ast.GeneratorExp)) and names(part.elt)) or (
                    isinstance(part, ast.DictComp) and names(part.key, part.value)) or (
                    isinstance(part, ast.Call) and _call_name(part) in ("max", "min") and names(part)):
                return True
    return False


# What these do to a container changes that container only.
_CONTAINER_CALLS = {"add", "append", "count", "discard", "index", "insert", "remove"}


def _steady(func: ast.AST, loop: ast.While, name: str) -> bool:
    """*name*, which the body of *loop* never binds, has the same value and state on every pass.

    A name of the module is not steady, because another function or file may
    set it. For a local whose value is not known it depends on what the
    condition asks of it and on what the body calls.
    """
    values: list = []
    bound = sum(isinstance(node, ast.Name) and node.id == name and not isinstance(node.ctx, ast.Load)
                for node in ast.walk(func))
    for node in ast.walk(func):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            values += [node.value for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
                       if isinstance(target, ast.Name) and target.id == name]
        elif isinstance(node, ast.comprehension):  # its names are its own
            bound -= sum(isinstance(item, ast.Name) and item.id == name for item in ast.walk(node.target))
    parameter = any(isinstance(node, ast.arg) and node.arg == name for node in ast.walk(func))
    if not parameter and not bound:
        return False
    known = not parameter and bound == len(values)
    if known and all(isinstance(value, (ast.Constant, ast.JoinedStr, ast.Compare)) for value in values):
        return True
    body = [node for statement in loop.body for node in ast.walk(statement)]
    if known and any(isinstance(value, (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.SetComp, ast.DictComp))
                     or isinstance(value, ast.Call) and _call_name(value) in _FRESH for value in values):
        return _fresh_local(func, name) and not any(isinstance(node, ast.Name) and node.id == name for node in body)
    items, compared = [], []
    for node in ast.walk(loop.test):
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            if isinstance(node.ops[0], (ast.Is, ast.IsNot)):
                compared += [node.left, node.comparators[0]]
            elif isinstance(node.ops[0], (ast.In, ast.NotIn)):
                items.append(node.left)
    asked = [node for node in ast.walk(loop.test) if isinstance(node, ast.Name) and node.id == name]
    if all(any(node is part for part in compared) for node in asked):
        return True  # which object it is, whatever that object holds
    if not all(any(node is part for part in items + compared) for node in asked):
        return False
    # The item is compared by its value, and it may have another holder: then a call may change it.
    held = any(isinstance(value, (ast.Name, ast.Attribute, ast.Subscript)) for value in values)
    return not any(isinstance(node, ast.Call) and (held or not (
        isinstance(node.func, ast.Attribute) and node.func.attr in _CONTAINER_CALLS
        and isinstance(node.func.value, ast.Name))) for node in body)


def _invariant_loops(package: Package, path: Path, tree: ast.AST) -> list:
    """A while loop whose condition has the same value on every pass.

    Reported only when that can be read off the function: the condition is
    made of plain names, the body has no way out and never rebinds them, the
    container being tested is a new local that nothing in the body names, and
    nothing can change what the other names hold.
    """
    issues = []
    for func in _nodes(tree):
        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        # A nested function, lambda or class can change a name of the enclosing
        # function from elsewhere; the names it mentions are not judged.
        inner = {item.id for node in ast.walk(func) if node is not func and isinstance(
                     node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef))
                 for item in ast.walk(node) if isinstance(item, ast.Name)}
        if any(isinstance(node, (ast.Global, ast.Nonlocal)) for node in ast.walk(func)):
            continue
        for loop in ast.walk(func):
            if not isinstance(loop, ast.While) or loop.orelse:
                continue
            test = loop.test
            if any(not isinstance(node, (ast.Name, ast.Compare, ast.BoolOp, ast.UnaryOp, ast.Constant,
                                         ast.And, ast.Or, ast.Not, ast.In, ast.NotIn, ast.Eq, ast.NotEq,
                                         ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.Is, ast.IsNot, ast.Load))
                   for node in ast.walk(test)):
                continue  # a call, an attribute or an index can change between passes
            names = {node.id for node in ast.walk(test) if isinstance(node, ast.Name)}
            containers = {node.comparators[0].id for node in ast.walk(test)
                          if isinstance(node, ast.Compare) and len(node.ops) == 1
                          and isinstance(node.ops[0], (ast.In, ast.NotIn))
                          and isinstance(node.comparators[0], ast.Name)}
            if not names or not containers or names & inner:
                continue  # only membership in a container is judged
            body = [node for statement in loop.body for node in ast.walk(statement)]
            if any(isinstance(node, (ast.Break, ast.Return, ast.Raise, ast.Yield, ast.YieldFrom,
                                     ast.Await, ast.Try, ast.With, ast.AsyncWith)) for node in body):
                continue
            touched = False
            for node in body:
                if isinstance(node, ast.Name) and node.id in names and isinstance(node.ctx, (ast.Store, ast.Del)):
                    touched = True
                elif isinstance(node, ast.Name) and node.id in containers:
                    touched = True  # the container is named in the body: it may change
                elif isinstance(node, (ast.Attribute, ast.Subscript)) and isinstance(
                        node.value, ast.Name) and node.value.id in names:
                    touched = True
            if touched or not all(_fresh_local(func, name) for name in containers) or (
                    not all(_steady(func, loop, name) for name in names - containers)):
                continue
            shown = ", ".join(sorted(names))
            issues.append(_issue(
                package, path, loop.lineno, "warning", "invariant-loop",
                f"the condition of this while loop reads {shown}, and the loop body neither "
                f"rebinds them nor names {', '.join(sorted(containers))}, which is a container "
                "created in this function that nothing else holds. The condition has the same "
                "value on every pass: the loop never runs or never ends, unless it ends in an "
                "exception. A `for` over the container may have been meant."))
    return issues


def _environment_numbers(package: Package, path: Path, tree: ast.AST) -> list:
    """int() or float() of a ROS environment variable that has a default but may be empty."""
    issues = []
    for call in _nodes(tree):
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                and call.func.id in ("int", "float") and len(call.args) == 1 and not call.keywords):
            continue
        inner = call.args[0]
        if not isinstance(inner, ast.Call) or _opaque(inner) or len(inner.args) != 2:
            continue
        target = ast.unparse(inner.func)
        if target not in ("os.environ.get", "os.getenv", "environ.get", "getenv"):
            continue
        key = _text(inner.args[0])
        if key is None or not key.startswith(("ROS_", "RMW_")):
            continue
        default = ast.unparse(inner.args[1])
        issues.append(_issue(
            package, path, call.lineno, "warning", "environment-number",
            f"{call.func.id}({target}('{key}', {default})) uses the default only when {key} is "
            f"unset. When it is set but empty (`{key}=` in a shell or a compose file) the call "
            f"raises ValueError. `{call.func.id}({target}('{key}') or {default})` covers both."))
    return issues


# Attributes a module loaded from a source file has without binding them (Python Language Reference, "Data
# model", "Modules": import-related and other writable attributes, module dictionaries; "Execution model" for
# __builtins__). __cached__ goes in 3.15 and __annotate__ came in 3.14: which Python runs the file is not
# known here. Only a package has __path__.
_MODULE_ATTRIBUTES = frozenset((
    "__name__", "__spec__", "__package__", "__loader__", "__file__", "__cached__", "__doc__", "__annotations__",
    "__annotate__", "__dict__", "__builtins__"))


@functools.lru_cache(maxsize=4096)
def _module_names(path: Path) -> Optional[frozenset]:
    """Names a module may define at import time, or None when that cannot be read off the file.

    Every name the module binds to a value anywhere at its level, and every
    name a `global` statement in it declares, with the attributes every module
    has: more than it defines on a given run, never less. A star import or
    code that writes the module's namespace (see _dynamic_namespace) leaves
    the names open.
    """
    tree = _parse(_read(path))
    module = _bindings(tree, tree) if tree is not None else None
    if module is None or module.star_import or module.dynamic_namespace:
        return None
    declared = {name for scope in _scope_bindings(tree).values() for name in scope.global_decl}
    given = _MODULE_ATTRIBUTES | ({"__path__"} if path.name == "__init__.py" else set())
    return frozenset(module.value_bound | declared | module.unresolvable | given)


def _forms(path) -> tuple:
    """*path* as written (made absolute) and with its links resolved.

    colcon records an install space as it was sourced, through a link where
    there is one: a link to another disk leaves the written form inside its
    workspace and the resolved one outside.
    """
    written = Path(os.path.abspath(path))
    try:
        real = Path(os.path.realpath(path))
    except (OSError, ValueError):
        return (written,)
    return (written,) if real == written else (written, real)


@functools.lru_cache(maxsize=4096)
def _owner(path: Path, found: tuple) -> Optional[Path]:
    """The deepest of the workspace units *found* that holds *path*; None when none does.

    A unit above another holds the other's directory too: an install/ of
    ws_a/ belongs to ws_a, not to the folder that holds ws_a and ws_b. A path
    is held when it lies in the unit as written or with links resolved,
    either side. Worked out once per path in a run (see _check_workspace).
    """
    try:
        forms = _forms(path)
    except (OSError, ValueError):
        return None
    owner, depth = None, -1
    for unit in found:
        for base in _forms(unit):
            if any(form == base or base in form.parents for form in forms) and len(Path(unit).parts) > depth:
                owner, depth = unit, len(Path(unit).parts)
    return owner


def _usable(path: Path, unit: Optional[Path], found: tuple) -> bool:
    """Whether an installed *path* may be read for the packages of *unit*.

    An install space inside another workspace of the tree is that
    workspace's: sourcing it says nothing about this one. An underlay outside
    the tree (/opt/ros) serves every workspace.
    """
    if unit is None or len(found) < 2:
        return True
    owner = _owner(path, found)
    return owner is None or owner == unit


@functools.lru_cache(maxsize=256)
def _prefixes(value: str, unit: Optional[Path], found: tuple) -> tuple:
    return tuple(Path(prefix) for prefix in value.split(os.pathsep)
                 if prefix and _usable(Path(prefix), unit, found))


def _open_to_user(folder: Path) -> bool:
    """Whether this user can look up files in *folder*.

    Python and the ament index pass over an entry of their search path that
    cannot be read and take the next one, so it is not a source here either.
    """
    return os.access(folder, os.R_OK | os.X_OK)


def _installed_prefixes(unit: Optional[Path] = None, found: tuple = ()) -> list:
    """The AMENT_PREFIX_PATH entries the packages of *unit* may be read against."""
    return [prefix for prefix in _prefixes(os.environ.get("AMENT_PREFIX_PATH", ""), unit, found)
            if _open_to_user(prefix)]


def _python_roots(packages: list, every: Optional[list] = None, unit: Optional[Path] = None,
                  found: tuple = ()) -> tuple:
    """(package roots, installed roots, package names): where a top-level import can resolve.

    *packages* are those of one workspace; *every* are those of the whole
    tree, whose names an installed copy is not taken for (see
    _resolve_module). *unit* and *found* (every unit of the tree) leave out
    an install space of another workspace.
    """
    installed = []
    for entry in os.environ.get("PYTHONPATH", "").split(os.pathsep):
        if entry and os.path.isdir(entry) and _usable(Path(entry), unit, found):
            installed.append(Path(entry))
    for prefix in _installed_prefixes(unit, found):
        installed.extend(sorted(prefix.glob("lib/python3*/site-packages")))
        installed.extend(sorted(prefix.glob("local/lib/python3*/dist-packages")))
    return (tuple(package.root for package in packages), tuple(filter(_open_to_user, installed)),
            frozenset(package.name for package in (packages if every is None else every)))


# Directories of a package that are installed as data or run as tests. A
# launch/ directory with an __init__.py is not the module `launch`.
_NOT_MODULES = set(RESOURCE_DIRS) | {"test", "tests", "scripts", "doc", "docs", "resource"}


def _may_hold(folder: Path, *names: str) -> bool:
    """Whether *folder* holds one of *names*, or may: False only when each is certain to be absent.

    A folder is listed once in a run, instead of asked for every name. The
    listing shows no absence where a name in the folder could not be asked
    for: a folder can be listed without the right to search it. The case of a
    name is left aside, and a name that is not ASCII leaves it open, since a
    file system may take another spelling for the same name.
    """
    scope = _scope()
    if scope is None or not all(name.isascii() for name in names):
        return True
    if folder not in scope.listed:
        try:
            os.stat(os.path.join(folder, "."))  # asks for the right to search; a Path would drop the dot
            entries = os.listdir(folder)
        except (OSError, ValueError):
            entries = None
        scope.listed[folder] = None if entries is None or not all(entry.isascii() for entry in entries) else (
            frozenset(entry.lower() for entry in entries))
    listed = scope.listed[folder]
    return listed is None or any(name.lower() in listed for name in names)


@functools.lru_cache(maxsize=8192)
def _resolve_module(roots: tuple, module: str) -> Optional[Path]:
    """The one file *module* names; None when there is none or it cannot be read here.

    *roots* is (package roots, installed roots, names of the workspace
    packages). Under a package root only a real module directory counts, not a
    data directory that happens to share the name of an installed module.

    A module the workspace provides is read from the workspace, also when an
    installed distribution has one of the same name: packages of an overlay
    override those of the underlay. A package of the workspace whose Python
    is generated at build time, or kept where it cannot be found from the
    package root, is not judged by an installed copy of another release.
    """
    workspace, installed = roots[0], roots[1]
    names = roots[2] if len(roots) > 2 else frozenset()
    top = module.split(".")[0]
    found = []
    for root in () if top in _NOT_MODULES else workspace:
        if top and not _may_hold(root, top, f"{top}.py"):
            continue
        base = root.joinpath(*module.split("."))
        # both a package and a .py file of that name: which one is installed is not read here
        here = [path for path in (base / "__init__.py", base.with_suffix(".py")) if _is_file(path)]
        # A folder that cannot be searched may hold either: one answers for it, and it cannot be read.
        found += here if len(here) < 2 or any(map(os.path.isfile, here)) else here[1:]
    if not found and top not in _NOT_MODULES and (top in names or any(
            _may_hold(root, folder) and _is_dir(root / folder / top)
            for root in workspace for folder in ("python", "src"))):
        return None
    for root in () if found else installed:
        base = root.joinpath(*module.split("."))
        if _is_file(base / "__init__.py"):  # looked up before a .py file of the same name
            found.append(base / "__init__.py")
        elif _is_file(base.with_suffix(".py")):
            found.append(base.with_suffix(".py"))
        elif (_is_dir(base) or _has_entry(base.parent, base.name + ".", ".so")
              or _is_file(base.with_suffix(".pyi"))):
            return None  # a namespace package or a compiled module: not readable here
    unique = {str(path.resolve()) for path in found}
    return found[0] if len(unique) == 1 else None


def _installed_release(roots: tuple, target: Path, top: str) -> Optional[str]:
    """'name version (prefix)' when *target* lies in an installed root; None inside the workspace."""
    for root in roots[1]:
        if root not in target.parents:
            continue
        for prefix in list(root.parents)[1:4]:
            manifest = _read(prefix / "share" / top / "package.xml") or ""
            version = re.search(r"<version>\s*([^<\s]+)\s*</version>", manifest)
            if version:
                return f"{top} {version.group(1)} ({prefix})"
        return f"{top} ({root})"
    return None


_OTHER_RELEASE = (" Either the name is wrong here or this code is written for another release of "
                  "{top}; in the second case it is the installation that differs, not this file.")


def _binds_at_top(target: Path, module: str, name: str) -> bool:
    """True when the file at *target* binds *name* at its top level whichever branch is taken.

    A name bound under `if TYPE_CHECKING:`, in a `try`, a loop or a `with`
    need not exist once the module is imported, and one imported from
    *module* fails together with the import that is being reported.
    """
    bound = False
    for node in getattr(_parse(_read(target)), "body", []):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names = {node.name}
        elif isinstance(node, ast.Assign) or (isinstance(node, ast.AnnAssign) and node.value is not None):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = {item.id for target_node in targets for item in ast.walk(target_node)
                     if isinstance(item, ast.Name)}
        elif isinstance(node, ast.Import):
            names = {(alias.asname or alias.name).split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and not (node.module == module and not node.level):
            names = {alias.asname or alias.name for alias in node.names}
        elif isinstance(node, ast.Delete):
            if any(isinstance(item, ast.Name) and item.id == name for item in node.targets):
                bound = False
            continue
        else:
            continue
        bound = bound or name in names
    return bound


def _defined_elsewhere(roots: tuple, package: Package, tree: ast.AST, module: str, name: str) -> list:
    """Where *name* is defined instead: the modules of the same path under other packages in use.

    `from launch_ros.substitutions import FileContent` names a class that
    launch.substitutions defines. Only packages this file imports or the
    package declares are looked at, and only the module of the same path, so
    what is said is a fact that was read, not a search for a similar name.
    Every such module is returned: which of several is meant is not known.
    """
    top, _, rest = module.partition(".")
    tops = set(package.depends)
    for node in _nodes(tree):
        if isinstance(node, ast.Import):
            tops.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            tops.add(node.module.split(".")[0])
    places = []
    for other in sorted(tops - {top}):
        sibling = other + ("." + rest if rest else "")
        target = _resolve_module(roots, sibling)
        if target is not None and _module_names(target) is not None and _binds_at_top(target, module, name):
            release = _installed_release(roots, target, other)
            places.append(f"`{sibling}` of {'the installed ' + release if release else 'this workspace'}")
    return places


def _elsewhere(places: list, name: str, top: Optional[str] = None) -> str:
    """The sentence that says where *name* is defined; with *top*, for a module of an installation."""
    listed = places[0] if len(places) == 1 else ", ".join(places[:-1]) + " and " + places[-1]
    text = f" {listed} {'defines' if len(places) == 1 else 'each define'} `{name}`"
    if top is None:
        return text + "."
    return (f"{text}: unless this code is written for a release of {top} that has the name, import it "
            f"from {'there' if len(places) == 1 else 'the one of them that is meant'}.")


def _note_repeats(seen: dict) -> None:
    """Finish the one finding kept for an installed module from all the imports of the package.

    Where the name is defined is taken from every file that repeats the
    import, not only from the first, and the number of repeats is said.
    """
    for entry in seen.values():
        places = sorted(entry["places"])
        entry["issue"]["message"] = entry["base"] + (
            _elsewhere(places, entry["name"], entry["top"]) if places else _OTHER_RELEASE.format(top=entry["top"]))
        if entry["repeats"]:
            entry["issue"]["message"] += (f" The same import is in {entry['repeats']} more "
                                          f"place{'s' if entry['repeats'] > 1 else ''} of this package.")
    seen.clear()


def check_python(roots: tuple, package: Package, path: Path, seen: Optional[dict] = None) -> list:
    """Defects of plain Python that can be read off one file and stop a node at run time."""
    _source, tree = _source_tree(path)
    if tree is None:
        return []
    return (_invariant_loops(package, path, tree) + _environment_numbers(package, path, tree)
            + check_imports(roots, package, path, seen) + _string_methods(package, path, tree)
            + _other_clients(package, path, tree) + _class_attributes(package, path, tree)
            + _scan_ranges(package, path, tree) + _local_keywords(package, path, tree))


def _local_keywords(package: Package, path: Path, tree: ast.AST) -> list:
    """A function of this module is called with a keyword it does not take: TypeError at the call."""
    body = getattr(tree, "body", [])
    bound: dict = {}
    for node in _nodes(tree):
        names = []
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names = [node.name]
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [(alias.asname or alias.name).split(".")[0] for alias in node.names]
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names = [node.id]
        elif isinstance(node, ast.arg):
            names = [node.arg]
        for name in names:
            bound[name] = bound.get(name, 0) + 1
    functions = {node.name: node for node in body
                 if isinstance(node, ast.FunctionDef) and not node.decorator_list
                 and bound.get(node.name) == 1 and node.args.kwarg is None}
    issues = []
    for call in _nodes(tree):
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                and call.func.id in functions) or _opaque(call):
            continue
        spec = functions[call.func.id].args
        accepted = {arg.arg for arg in spec.args + spec.kwonlyargs}
        for keyword in call.keywords:
            if keyword.arg not in accepted:
                close = sorted(name for name in accepted if _distance(name, keyword.arg or "") <= 2)
                hint = f" It takes `{close[0]}`." if len(close) == 1 else ""
                issues.append(_issue(
                    package, path, call.lineno, "error", "keyword-argument",
                    f"{call.func.id}() is defined at line {functions[call.func.id].lineno} of this "
                    f"file and has no parameter `{keyword.arg}`; the call raises TypeError "
                    f"(unexpected keyword argument).{hint}"))
    return issues


def _own_nodes(function: ast.AST) -> list:
    """Nodes of *function* that are not inside a function or class nested in it."""
    found, stack = [], list(ast.iter_child_nodes(function))
    while stack:
        node = stack.pop()
        found.append(node)
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            stack.extend(ast.iter_child_nodes(node))
    return found


def _string_methods(package: Package, path: Path, tree: ast.AST) -> list:
    """`__str__` or `__repr__` with a path that returns None: str() and print() raise TypeError."""
    issues = []
    for cls in _nodes(tree):
        if not isinstance(cls, ast.ClassDef):
            continue
        for method in cls.body:
            if (not isinstance(method, ast.FunctionDef) or method.name not in ("__str__", "__repr__")
                    or method.decorator_list):
                continue
            for node in sorted(_own_nodes(method), key=lambda item: getattr(item, "lineno", 0)):
                if isinstance(node, ast.Return) and (
                        node.value is None
                        or (isinstance(node.value, ast.Constant) and node.value.value is None)):
                    shown = "str()" if method.name == "__str__" else "repr()"
                    issues.append(_issue(
                        package, path, node.lineno, "error", "returns-none",
                        f"{cls.name}.{method.name}() returns None here; {shown}, print() and "
                        f"string formatting raise TypeError ({method.name} returned non-string)."))
                    break
    return issues


_WAITS = {"wait_for_server", "wait_for_service"}
_REQUESTS = {"send_goal_async", "send_goal", "call_async", "call"}


_READY = {"server_is_ready", "service_is_ready"}


def _waits(node: ast.AST) -> list:
    """What the calls in *node* wait for or ask for its server: `client` in client.wait_for_service()."""
    return [call.func.value for call in ast.walk(node) if isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute) and call.func.attr in _WAITS | _READY]


def _two_clients(tree: ast.AST, function: ast.AST, waited: str, asked: str) -> bool:
    """The class of *function* gives self.*waited* and self.*asked* two clients, and leaves the second one alone.

    Alone means that the class never asks for its server, hands it to nothing
    that could do so, does not go through the clients of the node to do so, and
    makes it with no function of this file that waits.
    """
    parents = _parents(tree)
    cls = _enclosing(tree, function, (ast.ClassDef,))
    if cls is None:
        return False
    given: dict = {waited: [], asked: []}
    stored = 0
    for node in ast.walk(cls):
        if isinstance(node, _FUNCTIONS) and node.name in given:
            return False  # a property, or a method of that name
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if _self_attribute(target) in given:
                    given[_self_attribute(target)].append(node.value)
        if not isinstance(node, ast.Attribute) or _self_attribute(node) not in given:
            continue
        if not isinstance(node.ctx, ast.Load):
            stored += 1
        elif _self_attribute(node) == asked:
            use = parents.get(id(node))
            if isinstance(use, ast.Attribute):
                if use.attr in _WAITS | _READY:
                    return False
            elif not (isinstance(use, ast.Call) and _call_name(use) == "destroy_client"):
                return False
    if stored != sum(map(len, given.values())):
        return False  # one is unpacked, deleted or a loop variable: what it gets is not read
    made: list = []
    for values in given.values():
        clients = [value for value in values if not (isinstance(value, ast.Constant) and value.value is None)]
        if not clients or not all(isinstance(value, ast.Call) or isinstance(value, ast.Attribute)
                                  and _self_attribute(value) is None for value in clients):
            return False  # another name of a client that is already there
        # Two equal calls make two clients only when they are known to make one each.
        made.append({(ast.dump(value), id(value) if isinstance(value, ast.Call) and _call_name(value) in (
            "create_client", "ActionClient") else 0) for value in clients})
    if made[0] & made[1]:
        return False
    if (any(isinstance(node, ast.Attribute) and _self_attribute(node) == "clients" for node in ast.walk(cls))
            and any(_self_attribute(client) is None for client in _waits(cls))):
        return False
    makers = {_call_name(value) for value in given[asked] if isinstance(value, ast.Call)}
    return not any(isinstance(node, _FUNCTIONS) and node.name in makers and _waits(node) for node in _nodes(tree))


def _other_clients(package: Package, path: Path, tree: ast.AST) -> list:
    """A function waits for one client and sends its request through another."""
    issues = []
    for function in _nodes(tree):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        waited: dict = {}
        asked: dict = {}
        other = False
        for node in _own_nodes(function):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            name = _self_attribute(node.func.value)
            if node.func.attr in _WAITS | _REQUESTS and name is None:
                other = True  # a client that is not a plain attribute of self
            elif node.func.attr in _WAITS:
                waited.setdefault(name, node.lineno)
            elif node.func.attr in _REQUESTS:
                asked.setdefault(name, node.lineno)
        if other or len(waited) != 1 or len(asked) != 1 or set(waited) == set(asked):
            continue
        (wait_name, wait_line), (ask_name, ask_line) = *waited.items(), *asked.items()
        rebound = any(isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store)
                      and _self_attribute(node) in (wait_name, ask_name) for node in ast.walk(function))
        if rebound or not _two_clients(tree, function, wait_name, ask_name):
            continue
        issues.append(_issue(
            package, path, ask_line, "warning", "other-client",
            f"{function.name}() waits for self.{wait_name} at line {wait_line} and sends its "
            f"request through self.{ask_name}, which it never waits for; the request can go out "
            "before that server is available."))
    return issues


def _class_attributes(package: Package, path: Path, tree: ast.AST) -> list:
    """An attribute is set on an imported class in a function that has just made an instance of it."""
    imported = {alias.asname or alias.name for node in getattr(tree, "body", [])
                if isinstance(node, ast.ImportFrom) for alias in node.names}
    defined = {node.name for node in _nodes(tree) if isinstance(node, ast.ClassDef)}
    issues = []
    for function in _nodes(tree):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        instances: dict = {}
        for node in ast.walk(function):
            if (isinstance(node, ast.Assign) and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name) and isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Name) and not node.value.args
                    and not node.value.keywords):
                instances.setdefault(node.value.func.id, (node.targets[0].id, node.lineno))
        for node in ast.walk(function):
            if not (isinstance(node, (ast.Assign, ast.AugAssign))):
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if not (isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name)):
                    continue
                cls = target.value.id
                if (cls not in instances or cls not in imported or cls in defined
                        or not cls[:1].isupper() or instances[cls][1] > node.lineno):
                    continue
                name, line = instances[cls]
                issues.append(_issue(
                    package, path, node.lineno, "warning", "class-attribute",
                    f"{cls}.{target.attr} is assigned on the class, while `{name} = {cls}()` at "
                    f"line {line} made the instance this function goes on to use; {name}."
                    f"{target.attr} keeps its default and the class is changed for every other user."))
    return issues


_SCAN_LIMITS = re.compile(r"range_min|range_max")
_SCAN_GUARDS = re.compile(r"isfinite|isinf|isnan|\binf\b|\bnan\b", re.I)
_REDUCERS = {"min", "max", "sum", "sorted", "mean", "median", "array", "asarray", "amin", "amax",
             "argmin", "argmax", "any", "all", "filter", "map", "enumerate", "zip", "list", "tuple"}


def _measured(node: ast.AST, parents: dict) -> bool:
    """*node* is indexed, iterated or reduced: its elements are read one by one."""
    parent = parents.get(node)
    if isinstance(parent, ast.Call) and node in parent.args and _call_name(parent) == "enumerate":
        node, parent = parent, parents.get(parent)
    return ((isinstance(parent, ast.Subscript) and parent.value is node)
            or (isinstance(parent, (ast.For, ast.comprehension)) and parent.iter is node)
            or (isinstance(parent, ast.Call) and node in parent.args
                and _call_name(parent) in _REDUCERS))


def _measured_by_helper(node: ast.AST, parents: dict, tree: ast.AST) -> bool:
    """*node* is passed by position to a function of this file that reads that parameter's elements."""
    call = parents.get(node)
    if not (isinstance(call, ast.Call) and node in call.args) or _opaque(call):
        return False
    name = call.func.id if isinstance(call.func, ast.Name) else _self_attribute(call.func)
    helpers = [item for item in _nodes(tree)
               if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name]
    if name is None or len(helpers) != 1 or helpers[0].args.vararg:
        return False
    spec = helpers[0].args
    names = [arg.arg for arg in spec.posonlyargs + spec.args]
    if names[:1] == ["self"] and not isinstance(call.func, ast.Name):
        names = names[1:]
    index = call.args.index(node)
    if index >= len(names):
        return False
    return any(isinstance(item, ast.Name) and item.id == names[index] and isinstance(item.ctx, ast.Load)
               and _measured(item, parents) for item in ast.walk(helpers[0]))


def _scan_ranges(package: Package, path: Path, tree: ast.AST) -> list:
    """LaserScan ranges are read as distances in a file that never excludes invalid readings."""
    source = _read(path) or ""
    imports_scan = any(isinstance(node, ast.ImportFrom) and node.module == "sensor_msgs.msg"
                       and any(alias.name == "LaserScan" for alias in node.names)
                       for node in _nodes(tree))
    if not imports_scan or _SCAN_LIMITS.search(source):
        return []
    parents = {child: parent for parent in _nodes(tree) for child in ast.iter_child_nodes(parent)}
    for function in _nodes(tree):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        spec = function.args
        parameters = {arg.arg for arg in spec.posonlyargs + spec.args + spec.kwonlyargs} - {"self"}
        for node in sorted(ast.walk(function), key=lambda item: getattr(item, "lineno", 0)):
            if not (isinstance(node, ast.Attribute) and node.attr == "ranges"
                    and isinstance(node.ctx, ast.Load) and isinstance(node.value, ast.Name)
                    and node.value.id in parameters):
                continue
            if not (_measured(node, parents) or _measured_by_helper(node, parents, tree)):
                continue
            if _SCAN_GUARDS.search(source):
                return [_issue(
                    package, path, node.lineno, "warning", "scan-ranges",
                    f"{node.value.id}.ranges is read as distances and this file never reads "
                    "range_min or range_max. A value outside range_min..range_max is not a "
                    "distance (REP 117): a driver that reports 0.0 for no return would be read "
                    "as an obstacle at zero distance. Use only values within "
                    f"{node.value.id}.range_min..{node.value.id}.range_max.")]
            return [_issue(
                package, path, node.lineno, "warning", "scan-ranges",
                f"{node.value.id}.ranges is read as distances and this file never excludes "
                "invalid readings. A LaserScan holds +inf where nothing returned, -inf where a "
                "return was too close and NaN for a failed measurement, and a value outside "
                "range_min..range_max is not a distance (REP 117): use only finite values "
                "within range_min..range_max.")]
    return []


def check_imports(roots: tuple, package: Package, path: Path, seen: Optional[dict] = None) -> list:
    """`from module import name` where the module's own source defines no such name.

    A module read from an installed distribution may be of another release
    than the one the code is written for. Such a finding is a warning that
    says so, and it is made once per package: *seen* carries what has been
    said from one file of the package to the next.
    """
    _source, tree = _source_tree(path)
    if tree is None:
        return []
    imports = [node for node in _nodes(tree) if isinstance(node, ast.ImportFrom)]
    if not imports:
        return []
    guarded = {id(node) for block in _nodes(tree) if isinstance(block, (ast.Try, ast.If))
               for node in ast.walk(block) if isinstance(node, ast.ImportFrom)}
    loaded = {id(node) for node in getattr(tree, "body", [])}
    own = seen is None
    seen = {} if seen is None else seen
    issues = []

    def report(node: ast.ImportFrom, target: Path, key: str, workspace: str, installed: str, error: str) -> None:
        when = "when this file is loaded" if id(node) in loaded else "when this line runs"
        top = (node.module or "").split(".")[0]
        release = None if node.level else _installed_release(roots, target, top)
        places = (_defined_elsewhere(roots, package, tree, node.module, key)
                  if key and node.module and not node.level else [])
        if release is None:
            issues.append(_issue(package, path, node.lineno, "error", "import-name",
                                 f"{workspace}; the import raises {error} {when}."
                                 + (_elsewhere(places, key) if places else "")))
            return
        if (node.module, key) in seen:
            seen[(node.module, key)]["repeats"] += 1
            seen[(node.module, key)]["places"].update(places)
            return
        base = installed.format(release=release) + f"; under that installation the import raises {error} {when}."
        issue = _issue(package, path, node.lineno, "warning", "import-name", base)
        seen[(node.module, key)] = {"issue": issue, "repeats": 0, "base": base, "top": top, "name": key,
                                    "places": set(places)}
        issues.append(issue)

    for node in imports:
        if id(node) in guarded or not node.module:
            continue  # inside try or if: an optional import is the author's choice
        if node.level:
            base = path.parent
            for _ in range(node.level - 1):
                base = base.parent
            target = _resolve_module(((), (base,)), node.module)
        else:
            target = _resolve_module(roots, node.module)
        if target is None and not node.level and "." in node.module:
            # The parent package can be read and has no such submodule.
            parent_name, _, leaf = node.module.rpartition(".")
            parent = _resolve_module(roots, parent_name)
            if (parent is not None and parent.name == "__init__.py" and _module_names(parent) is not None
                    and leaf not in (_module_names(parent) or ())
                    and not _found(parent.parent / leaf) and not _has_entry(parent.parent, leaf + ".")):
                shown = f"`from {node.module} import ...`"
                report(node, parent, "", f"{shown}: the package {parent_name} has no module `{leaf}`",
                       f"{shown}: the installed {{release}} has no module `{leaf}`"
                       + ("" if "." not in parent_name else f" in {parent_name}"),
                       "ModuleNotFoundError")
            continue
        if target is None or target.resolve() == path.resolve():
            continue
        defined = _module_names(target)
        if defined is None:
            continue
        for alias in node.names:
            if alias.name == "*" or alias.name in defined:
                continue
            folder = target.parent if target.name == "__init__.py" else None
            if folder is not None and (_is_dir(folder / alias.name) or _has_entry(folder, alias.name + ".")):
                continue  # a submodule
            shown = f"`from {'.' * node.level}{node.module} import {alias.name}`"
            module_file = target.name if target.name != "__init__.py" else target.parent.name + "/__init__.py"
            report(node, target, alias.name, f"{shown}: {module_file} defines no `{alias.name}`",
                   f"{shown}: {module_file} of the installed {{release}} defines no `{alias.name}`",
                   "ImportError")
    if own:
        _note_repeats(seen)
    return issues


def _node_calls(tree: ast.AST) -> list:
    """Method calls whose receiver is known to be an rclpy node.

    Either self inside a class that derives only from Node or LifecycleNode and
    does not define the method itself, or a name bound exactly once in the
    file to rclpy.create_node(...), Node(...) or LifecycleNode(...).
    """
    calls = []
    for cls in _node_classes(tree):
        overridden = {node.name for node in cls.body
                      if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        for call in ast.walk(cls):
            if (isinstance(call, ast.Call) and not _opaque(call)
                    and _self_attribute(call.func) is not None
                    and _call_name(call) not in overridden):
                calls.append(call)
    nodes = {name for name, value in _assignments(tree).items()
             if isinstance(value, ast.Call) and _call_name(value) in (
                 "create_node", "Node", "LifecycleNode")}
    for call in _nodes(tree):
        if (isinstance(call, ast.Call) and not _opaque(call)
                and isinstance(call.func, ast.Attribute)
                and isinstance(call.func.value, ast.Name) and call.func.value.id in nodes):
            calls.append(call)
    return calls


def _arity(function: ast.AST, method: bool) -> Optional[tuple]:
    """(required, accepted) positional arguments, or None when it cannot be read."""
    if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)) or function.decorator_list:
        return None
    spec = function.args
    if any(default is None for default in spec.kw_defaults):
        return None  # a keyword-only parameter without a default: not a plain callback
    positional = spec.posonlyargs + spec.args
    if method:
        if not positional:
            return None
        positional = positional[1:]
    required = len(positional) - len(spec.defaults)
    return max(required, 0), (float("inf") if spec.vararg else len(positional))


def _may_be_timer_info(tree: ast.AST, name: str, package: Package, path: Path, depth: int,
                       way: dict) -> object:
    """*name*, read at module level of *tree*: True when it may be rclpy's TimerInfo (or that cannot
    be told), False when it is not, else the next step, as _annotation_may_be_timer_info takes one.

    *way* holds the files and the (file, name) pairs on the way from the
    annotation to *name*: names bound to each other (`A = B` and `B = A`) are
    not followed for ever, and what they hold cannot be told.
    """
    if (path, name) in way:
        return True
    module = _bindings(tree, tree)
    if module is None:
        return True
    if name not in module.local:
        # One that a class body binds may be another name for it; one that no scope of the file binds is not.
        return module.star_import or name == "TimerInfo" or not (
            name in _BUILTIN_NAMES or _bound_nowhere(tree, ast.Name(id=name)))
    if module.count.get(name) != 1 or name in module.unresolvable:
        return True
    node = _module_level_binders(tree).get(name)  # the one statement that binds it, looked up once a file
    if isinstance(node, ast.ImportFrom):
        alias = next(alias for alias in node.names if (alias.asname or alias.name) == name)
        if alias.name == "TimerInfo":
            return True
        inside, target = _imported_file(package, path, node)
        if not inside:
            return False  # a name of another distribution under another name
        if target is None or not depth or target in way:
            return True
        _source, other = _source_tree(target)
        return other is None or (None, alias.name, other, target, depth - 1, target)
    if node is not None:
        return False  # an import of a module, a def or a class
    value = module.single_value(name)
    return value is None or (value, None, tree, path, depth, (path, name))


def _annotation_may_be_timer_info(annotation: ast.AST, tree: ast.AST, package: Package, path: Path,
                                  depth: int = RE_EXPORT_DEPTH) -> bool:
    """An annotation that may name rclpy's TimerInfo: by its own name, an alias, a re-export or a string.

    Its names are followed with a stack of their own, not by recursion: a
    chain of names may be longer than Python's recursion limit.
    """
    way: dict = {}  # file or (file, name) -> how many steps on the way to the current one hold it
    done = object()  # (done, ..., added): the steps after the one that added *added* are read
    # (annotation, or None for a name; the name; tree; file; re-exports left; what it adds to the way)
    stack: list = [(annotation, None, tree, path, depth, None)]
    while stack:
        annotation, name, tree, path, depth, added = stack.pop()
        if annotation is done:
            way[added] -= 1
            if not way[added]:
                del way[added]
            continue
        if added is not None:
            way[added] = way.get(added, 0) + 1
            stack.append((done, None, None, None, None, added))  # below the steps it leads to
        if annotation is None:
            outcome = _may_be_timer_info(tree, name, package, path, depth, way)
            if outcome is True:
                return True
            if outcome is not False:
                stack.append(outcome)
            continue
        for node in ast.walk(annotation):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and "TimerInfo" in node.value:
                return True
            if isinstance(node, ast.Attribute) and node.attr == "TimerInfo":
                return True
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                stack.append((None, node.id, tree, path, depth, path))
    return False


def _may_take_timer_info(function: ast.FunctionDef, tree: ast.AST, package: Package, path: Path) -> bool:
    """A parameter of the callback is annotated with what may be rclpy's TimerInfo.

    From Kilted on, rclpy passes a TimerInfo to the parameter annotated with
    that class (executors.py, check_argument_type); its name in this file may
    be an alias, an assignment or a re-export of the package's own modules.
    """
    spec = function.args
    for arg in spec.posonlyargs + spec.args + spec.kwonlyargs + [spec.vararg, spec.kwarg]:
        if arg is not None and arg.annotation is not None and _annotation_may_be_timer_info(
                arg.annotation, tree, package, path):
            return True
    return False


def _callback_signatures(package: Package, path: Path, tree: ast.AST) -> list:
    """A callback whose signature no supported distribution can call."""
    issues = []
    module_functions: dict = {}
    for node in getattr(tree, "body", []):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            module_functions.setdefault(node.name, []).append(node)
    for cls in _node_classes(tree):
        methods: dict = {}
        for node in cls.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                methods.setdefault(node.name, []).append(node)
        for call in ast.walk(cls):
            if not isinstance(call, ast.Call) or _opaque(call) or _self_attribute(call.func) is None:
                continue
            spec = CALLBACK_ARGUMENTS.get(_call_name(call))
            if spec is None:
                continue
            index, keyword, fewest, most, given = spec
            callback = _argument(call, index, keyword)
            attribute = _self_attribute(callback)
            if attribute is not None:
                found, method, shown = methods.get(attribute, []), True, f"self.{attribute}"
            elif isinstance(callback, ast.Name):
                found, method, shown = module_functions.get(callback.id, []), False, callback.id
            else:
                continue
            arity = _arity(found[0], method) if len(found) == 1 else None
            if arity is None:
                continue
            if _call_name(call) == "create_timer" and _may_take_timer_info(found[0], tree, package, path):
                continue  # filled in by keyword from Kilted on: depends on the distribution
            required, accepted = arity
            if required <= most and accepted >= fewest:
                continue
            takes = "no argument" if accepted == 0 else (
                f"{required} required argument{'s' if required != 1 else ''}")
            issues.append(_issue(
                package, path, found[0].lineno, "error", "callback-signature",
                f"{shown} is the callback of {_call_name(call)}() at line {call.lineno} and "
                f"takes {takes} besides self; rclpy calls it with {given}, so it raises "
                "TypeError."
                if method else
                f"{shown} is the callback of {_call_name(call)}() at line {call.lineno} and "
                f"takes {takes}; rclpy calls it with {given}, so it raises TypeError."))
    return issues


def _timer_period(call: ast.Call, period: float, comments: dict) -> Optional[str]:
    """A period that contradicts the rate written next to it, in the _comments() on the lines of the call."""
    last = getattr(call, "end_lineno", call.lineno) or call.lineno
    comment = " ".join(text for line in range(call.lineno, last + 1) for text in comments.get(line, ()))
    match = re.search(r"(\d+(?:\.\d+)?)\s*(hz|ms)\b", comment, re.I)
    if match is None:
        return None
    value, unit = float(match.group(1)), match.group(2).lower()
    if value <= 0:
        return None
    expected = 1.0 / value if unit == "hz" else value / 1000.0
    if abs(period - expected) <= 0.05 * expected:
        return None
    return (f"create_timer({period:g}, ...) is a period of {period:g} seconds, but the comment "
            f"says {match.group(1)} {match.group(2)}, which is {expected:g} s. The period "
            "argument is in seconds.")


def _names_used(tree: ast.AST) -> Optional[set]:
    """(kind, name) of the topics, services and actions the module creates, or None if a name is computed."""
    used = set()
    positions = {"create_subscription": (1, "topic", "topic"), "create_publisher": (1, "topic", "topic"),
                 "create_client": (1, "srv_name", "service"), "create_service": (1, "srv_name", "service"),
                 "ActionClient": (2, "action_name", "action"), "ActionServer": (2, "action_name", "action")}
    for call in _program_nodes(tree):
        if not isinstance(call, ast.Call) or _call_name(call) not in positions:
            continue
        if _opaque(call):
            return None
        index, keyword, kind = positions[_call_name(call)]
        value = _argument(call, index, keyword)
        text = _text(value) if value is not None else None
        if text is None:
            return None
        used.add((kind, text))
    return used


def _plain(name: str) -> str:
    return re.sub(r"^(~/|/)", "", name)


# The first half of a remap rule for topics and services as rcl reads it (lexer.c, arguments.c; docs/sources.json):
# a node name with a colon and rostopic:// or rosservice://, each optional, then a name. The wildcards of the design
# article are not implemented. A process that is given any other rule stops at rclpy.init().
_NAME_TOKEN = r"(?:_|[A-Za-z]_?)(?:[0-9A-Za-z]_?)*"
_REMAP_RULE = re.compile(rf"(?:(?P<node>{_NAME_TOKEN}):)?(?:ros(?P<kind>topic|service)://)?"
                         rf"(?P<match>(?:~?/)?{_NAME_TOKEN}(?:/{_NAME_TOKEN})*)")
_OWN_NAME_RULE = re.compile(rf"(?:{_NAME_TOKEN}:)?__(ns|node|name)")
# The other half, the new name: wildcards, backreferences, {node} and rostopic:// are not accepted in it. A namespace
# starts with a slash and may end with one, and the name of a node is one token (arguments.c, docs/sources.json).
_NEW_NAMES = {
    None: ("name", re.compile(rf"(?:~?/)?{_NAME_TOKEN}(?:/{_NAME_TOKEN})*")),
    "ns": ("namespace", re.compile(rf"/(?:{_NAME_TOKEN}/)*(?:{_NAME_TOKEN})?")),
    "node": ("node name", re.compile(_NAME_TOKEN)), "name": ("node name", re.compile(_NAME_TOKEN))}
# An action is five endpoints, and a rule applies to each by its own name (rcl_action names.c). From Jazzy on the name
# of the action is remapped too, by the rules for topics (rcl_action action_client.c, action_server.c).
_ACTION_ENDPOINTS = (("topic", ""), ("service", "/_action/send_goal"), ("service", "/_action/cancel_goal"),
                     ("service", "/_action/get_result"), ("topic", "/_action/feedback"), ("topic", "/_action/status"))


def _slashed(namespace: str) -> str:
    """*namespace* with a slash in front of each part, and "" for the root."""
    return "".join(f"/{token}" for token in namespace.split("/") if token)


@functools.lru_cache(maxsize=4096)
def _full_name(name: str, node_name: Optional[str], namespace: str) -> Optional[tuple]:
    """The tokens of the fully qualified name rcl makes of *name* (expand_topic_name.c); None when it refuses it.

    *namespace* is "" for the root. In it `**` stands for any number of tokens,
    and `*` for the name of a node that is not known: no name holds either.
    """
    node = node_name or "*"
    if name.startswith("~"):
        name = f"{namespace}/{node}{name[1:]}"
    for written, meant in (("{node}", node), ("{ns}", namespace), ("{namespace}", namespace)):
        name = name.replace(written, meant)
    if "{" in name:
        return None
    return tuple(token for token in (name if name.startswith("/") else f"{namespace}/{name}").split("/") if token)


def _one_name(first: tuple, second: tuple) -> bool:
    """Whether two full names of one node are, or may be, the same: what is not known is the same in both."""
    if first and second and first[-1] != second[-1] and "*" not in first[-1] + second[-1]:
        return False  # the usual case, without a search
    same = next((index for index, pair in enumerate(zip(first, second)) if pair[0] != pair[1]),
                min(len(first), len(second)))
    first, second = first[same:], second[same:]
    if "**" in second:
        first, second = second, first
    return "**" in second or _tokens_match(["*" if "*" in token and token != "**" else token for token in first],
                                           [None if "*" in token else token for token in second])


@functools.lru_cache(maxsize=4096)
def _last_token(name: str) -> Optional[str]:
    """The last token of _full_name(name, ...), or None when the namespace or the name of the node may decide it."""
    last = name.rstrip("/").rpartition("/")[2]
    return None if not last or set(last) & set("~{*") else last


def _rule_reaches(rule: re.Match, node_names: list, namespaces: list, endpoints: list) -> bool:
    """Whether the remap rule applies, or may apply, to one of *endpoints*, each a (kind, name).

    As rcl decides it (remap.c): the rule is for the node, and both names,
    made fully qualified, are the same. *node_names* and *namespaces* are what
    the node may be called; None is a name that is not known.
    """
    last = _last_token(rule["match"])
    names = [name for kind, name in endpoints if rule["kind"] in (None, kind) and _last_token(name) in (None, last)]
    if not names:
        return False  # the usual case, without a look at the namespaces
    for node_name in node_names:
        if None not in (rule["node"], node_name) and rule["node"] != node_name:
            continue
        for namespace in namespaces:
            match = _full_name(rule["match"], node_name, namespace) or ()
            if any(full is not None and _one_name(match, full) for full in (
                    _full_name(name, node_name, namespace) for name in names)):
                return True
    return False


def _is_command_line(tree: ast.AST, call: ast.Call, given: ast.AST) -> bool:
    """Whether *given*, in *call*, is None or sys.argv: written so, or a parameter or a name that is set to it."""
    scope = _scope_of(tree, call)
    if isinstance(given, ast.Name) and scope is not None:
        parameters = getattr(scope.node, "args", None)
        defaults: dict = {}
        if isinstance(parameters, ast.arguments):
            named = [item.arg for item in parameters.posonlyargs + parameters.args]
            defaults = dict(zip(named[len(named) - len(parameters.defaults):], parameters.defaults))
            defaults.update(zip([item.arg for item in parameters.kwonlyargs], parameters.kw_defaults))
        given = defaults.get(given.id) or _bound_value(scope, given.id) or given
    if isinstance(given, ast.Subscript):
        given = given.value
    return isinstance(given, ast.Constant) and given.value is None or _dotted_name(given) in ("sys.argv", "argv")


def _own_arguments(program: _Program) -> bool:
    """Whether the program may give rclpy.init() other arguments than those it is started with."""
    for _path, _source, tree in program.files:
        for call in _program_nodes(tree):
            if isinstance(call, ast.Call) and _call_name(call) == "init" and (
                    _dotted_name(call.func) in ("rclpy.init", "init") or _keyword(call, "args") is not None):
                given = _argument(call, 0, "args")
                if _opaque(call) or given is not None and not _is_command_line(tree, call, given):
                    return True
    return False


def _namespaces(node: LaunchNode, program: _Program, names: list) -> list:
    """The namespaces *node* may be in, as _full_name takes them, as far as they matter to *names*.

    A namespace the launch file gives with a leading slash is the whole one.
    In front of another, or of none, stand those that launch files of the
    package push, in any order and number, and where it gives none the
    constructor may. The first item is what the launch file gives.
    """
    written = _slashed(node.namespace or "")
    if (node.namespace or "").startswith("/"):
        return [written]
    own = [(_opaque(call), _keyword(call, "namespace")) for call in program.constructors] if (
        node.namespace is None) else []
    if node.pushed is None or any(opaque or value is not None and _text(value) is None for opaque, value in own):
        return [f"/**{written}"]
    others = {_slashed(_text(value) or "") for _opaque_call, value in own if value is not None}
    for name in names:
        tokens, starts = [token for token in name.split("/") if token] if name.startswith("/") else [], {0}
        for start in range(len(tokens)):
            if start in starts:
                starts |= {start + len(push) for push in node.pushed if push == tokens[start:start + len(push)]}
        others |= {_slashed("/".join(tokens[:end])) + written for end in starts}
    return [written] + sorted(others - {written})


def _refused_half(origin: str, target: Optional[str]) -> Optional[str]:
    """What rcl does not accept in the remap rule *origin* := *target*, or None; a computed target (None) is unknown."""
    own = _OWN_NAME_RULE.fullmatch(origin)
    if own is None and _REMAP_RULE.fullmatch(origin) is None:
        return f"'{origin}' as the name in a remap rule"
    what, accepted = _NEW_NAMES[own.group(1) if own is not None else None]
    if target is None or accepted.fullmatch(target) is not None:
        return None
    return f"'{target}' as the new {what} in a remap rule"


def _refused_remappings(package: Package, node: LaunchNode, program: _Program) -> list:
    """The remap rules of *node* that rcl refuses, whatever names the node uses: rclpy.init() fails on them."""
    after = None
    issues = []
    for origin, target in node.remappings:
        refused = _refused_half(origin, target) if origin is not None else None
        if refused is not None:
            after = after or ("; the remapping has no effect." if _own_arguments(program)
                              else ", so the node does not start.")
            issues.append(_issue(package, node.file, node.line, "warning", "remapping",
                                 f"remaps '{origin}' to '{target}', but rcl does not accept {refused}{after}"))
    return issues


def _check_remappings(package: Package, node: LaunchNode, program: _Program, used: set) -> list:
    """The remap rules of *node* that apply to none of its topics, services and actions, the (kind, name) in *used*."""
    path, _source, tree = program.files[0]
    reader = str(path.relative_to(package.root)) + (
        f" (with the {len(program.files) - 1} package module{'s' if len(program.files) > 2 else ''} "
        "it imports)" if len(program.files) > 1 else "")
    listed = sorted({name for _kind, name in used})
    endpoints = [(kind, name + part) for used_as, name in used for kind, part in (
        _ACTION_ENDPOINTS if used_as == "action" else ((used_as, ""),))]
    known = [name for _kind, name in endpoints] + [entry[1] for entry in _INTRINSIC_ENDPOINTS]
    # The launch file names every node of the program; without that each has the name in its constructor.
    node_names = [node.name] if node.name_given else [
        _text(_argument(call, 0, "node_name") or call) for call in program.constructors]
    if node_names == [None] and not node.name_given:
        node_names = [_own_name(package, path, tree)]  # a class of the program passes the name on to its base
    own_arguments = bool(node.remappings) and _own_arguments(program)
    # A node looks at its cli_args= before it looks at the arguments of the launch file.
    names_itself = own_arguments or any(_may_rename(_keyword(call, "cli_args")) for call in program.constructors)
    if node.name_open or names_itself:
        node_names = [None]
    issues: list = []
    unknown_namespace = node.namespace_open or names_itself
    places = ["/**"] if unknown_namespace else _namespaces(node, program, known)

    def add(message: str) -> None:
        issues.append(_issue(package, node.file, node.line, "warning", "remapping", message))

    for origin, target in node.remappings:
        if _expired(_deadline()):
            break
        if origin is None or _OWN_NAME_RULE.fullmatch(origin):
            continue
        if origin.startswith("~/") and origin[2:] in listed:
            continue  # rcl does not apply ~/x to a relative x: a known limit of this check
        rule = _REMAP_RULE.fullmatch(origin)
        if rule is None or _refused_half(origin, target) is not None:
            continue  # see _refused_remappings
        namespaces = places if unknown_namespace else places + [
            place for place in _namespaces(node, program, [rule["match"]]) if place not in places]
        if _rule_reaches(rule, node_names, namespaces, endpoints):
            continue
        state, reason = _intrinsic_state(program, functools.partial(_rule_reaches, rule, node_names, namespaces))
        if state in ("present", "maybe"):
            continue
        reason = reason or _why_unreached(rule, node, program, node_names, namespaces, endpoints, known)
        add(f"remaps '{origin}' to '{target}', but {reader} creates no topic, service or action with that name "
            f"(it uses: {', '.join(listed)}){f' ({reason})' if reason else ''}; the remapping has no effect.")
    return issues


def _why_unreached(rule: re.Match, node: LaunchNode, program: _Program, node_names: list, namespaces: list,
                   endpoints: list, known: list) -> str:
    """Why a rule that looks like one for an endpoint of *node* is not, as far as the package shows, or ""."""
    if rule["node"] is not None and not {rule["node"], None} & set(node_names):
        return f"the rule is for a node named '{rule['node']}'"
    if not (node.namespace or "").startswith("/") and "**" not in namespaces[0]:
        reaches = functools.partial(_rule_reaches, rule, node_names, [f"/**{namespaces[0]}"])
        if reaches(endpoints) or _intrinsic_state(program, reaches)[0] in ("present", "maybe"):
            return ("no Python launch file of this package pushes a namespace that would make it match, nor does "
                    "the node's source set one")
    full = _full_name(rule["match"], node_names[0], namespaces[0]) or ("*",)
    if (len(namespaces) > 1 or len(node_names) > 1 or any("*" in token for token in full)
            or _plain(rule["match"]) not in map(_plain, known)):
        return ""
    return f"for this node the rule means the {rule['kind'] or 'name'} /{'/'.join(full)}"


def check_launch_against_source(package: Package, nodes: list) -> list:
    """What a launch file assumes about a node of this package, against its source."""
    issues = []
    launch_text = {path: _read(path) or "" for path in {node.file for node in nodes}}
    names_used = functools.lru_cache(maxsize=None)(_names_used)  # of each module, for all the nodes that run it
    for node in nodes:
        path = node_source(package, node)
        source, tree = _source_tree(path)
        if tree is None or path is None or source is None:
            continue
        program = _node_program(package, path)
        used: Optional[set] = None
        if node.remappings and program is not None and not program.escapes and program.constructors:
            issues.extend(_refused_remappings(package, node, program))
            used = set()
            for _path, _source, module in program.files:
                names = names_used(module)
                if names is None:
                    used = None
                    break
                used |= names
        if used:
            assert program is not None
            issues.extend(_check_remappings(package, node, program, used))
        lifecycle = any(
            isinstance(cls, ast.ClassDef) and any(
                getattr(base, "attr", getattr(base, "id", "")) == "LifecycleNode" for base in cls.bases)
            for cls in _nodes(tree)) or (program is not None and program.lifecycle is True)
        sources = [source] + [text for _path, text, _module in (program.files if program is not None else [])]
        if (lifecycle and not node.lifecycle_action
                and not any(re.search(r"trigger_configure|trigger_activate", text) for text in sources)
                and not any(marker in launch_text[node.file] for marker in LIFECYCLE_MARKERS)):
            issues.append(_issue(
                package, node.file, node.line, "warning", "lifecycle",
                f"'{node.executable}' is a lifecycle node, and nothing in this launch file "
                "configures and activates it. Unless something else manages it, it stays "
                "unconfigured and its publishers and timers never start."))
    return issues


def check_qos(root: Path, packages: Optional[list] = None, deadline: Optional[float] = None) -> tuple:
    """Publisher and subscription declarations that cannot work together.

    With *packages*, only their files are read (the files the other checks
    read: ignored, excluded and unreached directories stay out), and
    *deadline* bounds the reading and the pairing.
    """
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        import qos_audit
    except ImportError:  # pragma: no cover - the audit ships next to this file
        return [], ["qos: qos_audit.py is not available"]
    finally:
        sys.path.pop(0)
    paths = None if packages is None else [path for package in packages for path in package.files]
    # The QoS audit's own limit is larger; the limit of this check holds for
    # every file it reads, and only the files it reads are measured.
    # It judges every pair and keeps the ones reported below.
    report = qos_audit.scan(root, paths, deadline, max_bytes=MAX_FILE_BYTES, pairs_kept=qos_audit.INCOMPATIBLE)
    for item in report.skipped:
        reason = item["reason"]
        if reason.startswith("larger than ") and MAX_FILE_BYTES >= 1024:
            reason = f"larger than {MAX_FILE_BYTES // 1024} KiB"
        _unread(Path(root) / item["file"], reason)
    if report.cut_short:
        return [], ["time limit reached: QoS declarations were only partly compared, and none is reported"]
    issues = []

    @functools.lru_cache(maxsize=None)
    def shown_file(file: str) -> str:
        """A file of the audit, shown as the findings show theirs: worked out once, not for each finding."""
        return _relative(file, _real_path(root), packages or [])

    def place(location: str) -> str:
        """A file:line of the audit, shown as the findings show their files."""
        file, _, line = location.rpartition(":")
        return f"{shown_file(file)}:{line}" if packages and file else location

    package_roots = {package.root for package in packages or ()}

    @functools.lru_cache(maxsize=None)
    def in_test(file: str) -> bool:
        """*file*, as the audit names it, is test code of its package: a directory above the package does not count."""
        path = _real_path(root) / file
        home = next((folder for folder in path.parents if folder in package_roots), None)
        return _is_test(Path(file) if home is None else path.relative_to(home))

    for pair in report.pairs:
        if any(in_test(pair[side].rpartition(":")[0]) for side in ("publisher", "subscription")):
            continue  # tests build mismatched endpoints on purpose
        file, _, line = pair["subscription"].rpartition(":")
        scope = ("" if pair["relation"] == "confirmed"
                 else " if both are the same topic at runtime (namespaces and remapping are "
                      "not resolved)")
        issues.append({
            "file": file, "line": int(line) if line.isdigit() else 0, "severity": "warning",
            "check": "qos-incompatible",
            "message": f"topic '{pair['topic']}': {'; '.join(pair['issues'])}. The publisher at "
                       f"{place(pair['publisher'])} and this subscription do not connect{scope}, and "
                       "no data arrives. This is the rule of the DDS middlewares (Fast DDS, "
                       "Cyclone DDS, Connext); rmw_zenoh_cpp connects them."})
    # Publishers that keep their last sample, per topic and type, in report
    # order: looked up per subscription, not searched for each.
    retained: dict = {}
    for pub in report.endpoints:
        if (pub.kind == "publisher" and not pub.reasons and pub.qos is not None
                and pub.qos.durability == qos_audit.TRANSIENT_LOCAL and not in_test(pub.file)):
            retained.setdefault((pub.topic_kind, pub.topic, pub.msg_type), []).append(pub)
    compared = 0
    for sub in report.endpoints:
        if sub.kind != "subscription" or sub.reasons or sub.qos is None or sub.msg_type is None:
            continue
        if sub.topic_kind == "dynamic" or in_test(sub.file):
            continue  # a test sets up its endpoints in a known order
        if sub.qos.durability == qos_audit.VOLATILE:
            why = "is VOLATILE and does not ask for it"
            rests_on = {"DURABILITY"}
        elif (sub.qos.durability == qos_audit.TRANSIENT_LOCAL
              and sub.qos.reliability == qos_audit.BEST_EFFORT):
            # Measured on Fast DDS and Cyclone DDS; Fast DDS documents it for the DataReader.
            why = ("asks for it but is BEST_EFFORT, and Fast DDS and Cyclone DDS hand past "
                   "samples only to a RELIABLE subscription")
            rests_on = {"DURABILITY", "RELIABILITY"}
        else:
            continue
        if _overridable(sub, rests_on):
            continue  # a parameter may give it another profile at runtime
        cited = None
        for pub in retained.get((sub.topic_kind, sub.topic, sub.msg_type), ()):
            compared += 1
            if compared % 64 == 0 and _expired(deadline):
                return [], ["time limit reached: QoS declarations were only partly compared, and none is reported"]
            if _overridable(pub, rests_on):
                continue
            if qos_audit.evaluate(pub.qos, sub.qos).status != qos_audit.INCOMPATIBLE:
                cited = pub  # an incompatible pair is reported as such, not as a late joiner
                break
        if cited is None:
            continue
        # The advice to ask for the sample would otherwise lead to a pair that does not connect at all.
        weak = ("" if cited.qos.reliability != qos_audit.BEST_EFFORT or _overridable(cited, {"RELIABILITY"}) else
                " The publisher is BEST_EFFORT: over Fast DDS and Cyclone DDS it has to offer RELIABLE as well, "
                "and has to be changed first or together with this subscription.")
        when = ("If this subscription can start after the publish" if sub.topic_kind == "absolute"
                else "If both are the same topic at runtime (namespaces and remapping are not resolved) "
                     "and this subscription can start after the publish")
        issues.append({
            "file": sub.file, "line": sub.line, "severity": "info", "check": "qos-late-joiner",
            "message": f"topic '{sub.topic}': the publisher at {place(cited.location)} keeps its "
                       f"last sample for late joiners (TRANSIENT_LOCAL), but this "
                       f"subscription {why}. {when}, it never receives that sample, even once "
                       f"they connect.{weak}"})
    return issues, []


def _overridable(endpoint, kinds: set) -> bool:
    """True when runtime QoS overrides may replace a policy among *kinds*.

    Overrides whose policy kinds are not known may replace any of them.
    """
    if endpoint.override_reason is None:
        return False
    return endpoint.override_kinds is None or bool(endpoint.override_kinds & kinds)


def _type_name(node: Optional[ast.AST]) -> Optional[str]:
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else None


@functools.lru_cache(maxsize=1024)
def _imported_names(tree: ast.AST) -> dict:
    """name -> what it is called in the modules the module-level `from ... import` statements take it from."""
    found: dict = {}
    for node in _module_level(tree):
        for alias in node.names if isinstance(node, ast.ImportFrom) else ():
            found.setdefault(alias.asname or alias.name, set()).add(alias.name)
    return found


def _imported_type(tree: ast.AST, node: Optional[ast.AST]) -> Optional[str]:
    """The name of the class *node* where it is defined, when the module imports or defines it.

    None for another name, which may hold any type.
    """
    if isinstance(node, ast.Name) and node.id in _imported_names(tree):
        names = _imported_names(tree)[node.id]
        return next(iter(names)) if len(names) == 1 else None
    root = ((_dotted_name(node) if node is not None else None) or "").partition(".")[0]
    known = isinstance(_module_level_binders(tree).get(root), (ast.Import, ast.ImportFrom, ast.ClassDef))
    return _type_name(node) if known else None


def _node_modules(package: Package) -> list:
    """Python files of the package that are neither launch files, setup.py nor tests."""
    launch = set(launch_files(package))
    return [path for path in package.files
            if path.suffix == ".py" and path not in launch and path.name != "setup.py"
            and not _is_test(path.relative_to(package.root))]


def _close(first: str, second: str, edits: int = 2) -> bool:
    """Whether at most *edits* characters differ: _distance() of the two is no larger, told without working it out."""
    if abs(len(first) - len(second)) > edits:
        return False
    for at, (a, b) in enumerate(zip(first, second)):
        if a != b:
            # What follows the first difference is a changed, an extra or a missing character.
            return edits > 0 and (_close(first[at + 1:], second[at + 1:], edits - 1)
                                  or _close(first[at + 1:], second[at:], edits - 1)
                                  or _close(first[at:], second[at + 1:], edits - 1))
    return True


def _distance(first: str, second: str, limit: int = 2) -> int:
    """Edit distance, or limit + 1 once it is known to be larger."""
    if abs(len(first) - len(second)) > limit:
        return limit + 1
    row = list(range(len(second) + 1))
    for i, a in enumerate(first, 1):
        previous, row[0] = row[0], i
        for j, b in enumerate(second, 1):
            previous, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, previous + (a != b))
        if min(row) > limit:
            return limit + 1
    return row[-1]


def check_names(packages: list, deadline: Optional[float] = None, skipped: Optional[list] = None) -> list:
    """An endpoint with no counterpart whose name is one or two characters from one that has none.

    A client of 'add_two_int' next to a server of 'add_two_ints' is two halves
    of one connection with a typing error between them. Both sides must be
    without a counterpart anywhere in the workspace, have the same interface
    type, and the lone name must not be written in any other file: a C++ node,
    a parameter file or a remapping may be the real counterpart. So may an
    endpoint whose name or type is computed, for the names and types it can
    have. Past *deadline* nothing is reported, and *skipped* says so: a pair
    not yet compared could be the one counterpart that rules a finding out.
    """
    endpoints = []
    unread: set = set()  # (kind, plain name or None, type or None) of the offers that are not all written out
    texts: list = []  # the files that may hold a name

    def cut() -> list:
        if skipped is not None:
            skipped.append("time limit reached: endpoint names were only partly compared, and none is reported")
        return []

    for package in packages:
        if _expired(deadline):
            return cut()
        for path in package.files:
            if path.suffix.lower() in TEXT_SUFFIXES:  # as qos_audit.py reads them
                texts.append(path)
        for path in _node_modules(package):
            source, tree = _source_tree(path)
            if tree is None or source is None or "rclpy" not in source:
                continue
            for call in _nodes(tree):
                if not isinstance(call, ast.Call) or _call_name(call) not in ENDPOINTS:
                    continue
                name_at, name_key, type_at, type_key, kind, role = ENDPOINTS[_call_name(call)]
                name, type_node = (None, None) if _opaque(call) else (
                    _argument(call, name_at, name_key), _argument(call, type_at, type_key))
                text = _text(name) if name is not None else None
                defined_as = _imported_type(tree, type_node)  # modules may import it under other names
                kind_of = defined_as or _type_name(type_node)
                if text is None or kind_of is None:
                    if role == "offer":
                        unread.add((kind, None if text is None else _plain(text), defined_as))
                    continue
                endpoints.append((kind, role, _plain(text), text, kind_of, package, path, call.lineno))
    pairs = []  # an endpoint without a counterpart, and the one it may be meant for
    created_in: dict = {}  # (kind, role, plain name) -> the files that create it
    for entry in endpoints:
        created_in.setdefault(entry[:3], set()).add(entry[6])
    for kind in ("topic", "service", "action"):
        offered = _Offers(entry for entry in endpoints if entry[0] == kind and entry[1] == "offer")
        lone_uses = [e for e in endpoints if e[0] == kind and e[1] == "use" and e[2] not in offered.names]
        for use in lone_uses:
            if _expired(deadline):
                return cut()
            near = offered.near(use, deadline)
            if near is None:
                return cut()
            if len(near) != 1:
                continue  # none, or more than one candidate: not decided
            if any((kind, name, type_name) in unread for name in (use[2], None) for type_name in (use[4], None)):
                continue  # one that is not read may offer it
            pairs.append((use, near[0]))
    quotes = _Quotes(texts, [use[2] for use, _offer in pairs])
    issues = []
    for use, offer in pairs:
        elsewhere = quotes.elsewhere(use[2], created_in[use[:3]], deadline)
        if elsewhere is None or _expired(deadline):
            return cut()
        if elsewhere:
            continue
        kind = use[0]
        verb = {"topic": ("subscribes to", "publishes"), "service": ("calls", "offers"),
                "action": ("sends goals to", "serves")}[kind]
        where = f"{_shown(offer[5], offer[6])}:{offer[7]}"
        issues.append(_issue(
            use[5], use[6], use[7], "warning", "name-mismatch",
            f"this node {verb[0]} the {kind} '{use[3]}', which nothing in the workspace "
            f"{verb[1]}, while {where} {verb[1]} '{offer[3]}' with the same type "
            f"({use[4]}). If they are meant to be the same {kind}, the names differ and "
            "the two never connect."))
    return issues


class _Offers:
    """The endpoints of one kind that offer a name, laid out to find the names one or two characters away."""

    def __init__(self, entries):
        self.names: set = set()
        # type -> length -> name without its digits -> {name: the first endpoint that offers it}
        self._laid_out: dict = {}
        for entry in entries:
            plain = entry[2]
            self.names.add(plain)
            if len(plain) >= 5:
                self._laid_out.setdefault(entry[4], {}).setdefault(len(plain), {}).setdefault(
                    re.sub(r"\d", "", plain), {}).setdefault(plain, entry)

    def near(self, use: tuple, deadline: Optional[float]) -> Optional[list]:
        """The first endpoint of each name that *use* may be a typing error of, of two names at most.

        Names that differ in their digits only are numbered, not mistyped.
        Two edits leave one third of a name as it is, so most others are told
        apart without being compared; names that share a long beginning and
        end are not. None past *deadline*.
        """
        plain, bare = use[2], re.sub(r"\d", "", use[2])
        if len(plain) < 5:
            return []
        third = len(plain) // 3
        parts = (plain[:third], plain[third:2 * third], plain[2 * third:])
        near: list = []
        looked = 0
        for length in range(len(plain) - 2, len(plain) + 3):
            for digitless, names in self._laid_out.get(use[4], {}).get(length, {}).items():
                if digitless == bare:
                    continue
                for name, offer in names.items():
                    looked += 1
                    if looked % 256 == 0 and _expired(deadline):
                        return None
                    if (parts[0] in name or parts[1] in name or parts[2] in name) and _close(plain, name):
                        near.append(offer)
                        if len(near) == 2:
                            return near
        return near


@dataclass
class _Searched:
    """A file that may quote the name of an endpoint."""

    path: Path
    text: Optional[str] = None  # None until the first name needs it
    times: int = 0
    quoted: Optional[frozenset] = None  # the spellings that it quotes, once it was taken apart


class _Quotes:
    """Which of the *names* asked about stand between quotation marks in the files *paths*.

    A file is searched for a name as long as few are asked for, and taken
    apart at its quotation marks once they are many. Each file is read when
    the first name needs it.
    """
    FEW = 8

    def __init__(self, paths, names):
        self._files = [_Searched(path) for path in dict.fromkeys(paths)]
        self._ways = frozenset(way for name in names for way in self._spellings(name))

    @staticmethod
    def _spellings(name: str) -> tuple:
        return name, f"/{name}", f"~{name}", f"~/{name}"

    def elsewhere(self, plain: str, own: set, deadline: Optional[float] = None) -> Optional[bool]:
        """Whether a file other than *own*, the ones that create the name, quotes it. None past *deadline*."""
        ways = self._spellings(plain)
        pattern = re.compile(r"""['"]~?/?%s['"]""" % re.escape(plain))
        # A literal ends at the next quotation mark, so a name that holds one is always searched for.
        whole = "'" in plain or '"' in plain
        for file in self._files:
            if file.quoted is None or whole:
                if file.path in own:
                    continue
                if _expired(deadline):
                    return None
                if file.text is None:
                    file.text = _read(file.path) or ""
                file.times += 1
                if file.times <= self.FEW or whole:
                    if plain in file.text and pattern.search(file.text):
                        return True
                    continue
                file.quoted = self._ways.intersection(re.split("['\"]", file.text)[1:-1])
            if file.quoted and not file.quoted.isdisjoint(ways) and file.path not in own:
                return True
        return False


def _interface_fields(definition: str) -> list:
    """Field and constant names of each section of a .msg, .srv or .action file."""
    sections: list = [set()]
    for line in definition.splitlines():
        line = line.split("#", 1)[0].strip()
        if line.startswith("---"):
            sections.append(set())
            continue
        parts = line.split()
        if len(parts) >= 2:
            sections[-1].add(parts[1].split("=", 1)[0])
    return sections


def _find_interface(packages: list, package_name: str, kind: str, name: str, names: frozenset = frozenset(),
                    unit: Optional[Path] = None, workspaces: tuple = ()) -> tuple:
    """(sections of the interface definition, the installed file it was read from or None).

    *packages* are those of one workspace. A package of the workspace is read
    from the workspace only: an installed copy of it may be of another
    release. Two packages of that name in the workspace leave it undecided,
    and so does a package of that name in another workspace of the tree
    (*names*): which copy the code is built against is not known here. An
    install space of another workspace (*unit*, *workspaces*) is not read.
    """
    candidates = [(package.root / kind / f"{name}.{kind}", False) for package in packages
                  if package.name == package_name]
    if len(candidates) > 1 or (not candidates and package_name in names):
        return None, None
    for prefix in () if candidates else _installed_prefixes(unit, workspaces):
        candidates.append((prefix / "share" / package_name / kind / f"{name}.{kind}", True))
    for candidate, installed in candidates:
        if _is_file(candidate):
            text = _read(candidate)
            return (_interface_fields(text) if text is not None else None,
                    candidate if installed else None)
    return None, None


def _field_uses(function: ast.AST, parameter: str, tree: ast.AST) -> Optional[list]:
    """(attribute, line) for each parameter.attribute that reads the callback's parameter.

    The scopes nested in the callback are read as Python binds names: a
    lambda, def, class or comprehension that binds a name of its own of
    that spelling hides the parameter in its body, while its defaults,
    decorators, bases and first iterable are read where they are written.
    Annotations are never evaluated as code here. None when the parameter is
    bound again in the callback, or a scope in it holds syntax the binder
    does not read.
    """
    records = _scope_bindings(tree)
    own = records.get(id(function))
    if own is None or own.unknown or own.count.get(parameter, 0) != 1 or parameter in own.unresolvable:
        return None
    uses = []
    stack: list = list(getattr(function, "body", []))
    while stack:
        node = stack.pop()
        inner = records.get(id(node)) if node is not function else None
        if inner is not None:
            if inner.unknown:
                return None
            if isinstance(node, ast.Lambda) or isinstance(node, _FUNCTIONS):
                outside = node.args.defaults + [item for item in node.args.kw_defaults if item is not None]
                body = [node.body] if isinstance(node, ast.Lambda) else node.body
                outside += [] if isinstance(node, ast.Lambda) else node.decorator_list
            elif isinstance(node, ast.ClassDef):
                outside = [*node.decorator_list, *node.bases]
                outside.extend(keyword.value for keyword in node.keywords)
                body = node.body
            else:
                first = node.generators[0]
                outside = [first.iter]
                body = [first.target] + first.ifs + [part for generator in node.generators[1:] for part in (
                    [generator.target, generator.iter] + generator.ifs)]
                body += [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
            stack.extend(outside)
            if parameter not in inner.local:
                stack.extend(body)
            continue
        if isinstance(node, ast.AnnAssign):
            stack.extend(item for item in (node.target, node.value) if item is not None)
            continue
        if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                and node.value.id == parameter):
            uses.append((node.attr, node.lineno, node.col_offset))
        stack.extend(ast.iter_child_nodes(node))
    return [(attribute, line) for attribute, line, _column in sorted(uses, key=lambda use: use[1:])]


def check_interface_fields(packages: list, package: Package, path: Path, names: frozenset = frozenset(),
                           unit: Optional[Path] = None, workspaces: tuple = ()) -> list:
    """A field a callback reads or writes that the interface definition does not have.

    *packages* are those of the package's workspace; *names*, *unit* and
    *workspaces* are passed on to _find_interface.
    """
    source, tree = _source_tree(path)
    if tree is None or source is None or "rclpy" not in source:
        return []
    imported: dict = {}
    for node in _nodes(tree):
        if isinstance(node, ast.ImportFrom) and node.module and not node.level:
            parts = node.module.split(".")
            if len(parts) == 2 and parts[1] in ("msg", "srv"):
                for alias in node.names:
                    imported.setdefault(alias.asname or alias.name, []).append(
                        (parts[0], parts[1], alias.name))
    issues = []

    # Many subscriptions of a file may share a callback and a type: each is read once.
    @functools.lru_cache(maxsize=None)
    def interface(package_name: str, kind: str, name: str) -> tuple:
        return _find_interface(packages, package_name, kind, name, names, unit, workspaces)

    @functools.lru_cache(maxsize=None)
    def field_uses(function: ast.AST, parameter: str) -> Optional[list]:
        return _field_uses(function, parameter, tree)

    for cls in _nodes(tree):
        if not isinstance(cls, ast.ClassDef):
            continue
        methods: dict = {}
        for node in cls.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                methods.setdefault(node.name, []).append(node)
        for call in ast.walk(cls):
            if not isinstance(call, ast.Call) or _opaque(call) or _call_name(call) not in (
                    "create_subscription", "create_service"):
                continue
            kind = "msg" if _call_name(call) == "create_subscription" else "srv"
            if any(keyword.arg in (None, "raw") and not (
                    isinstance(keyword.value, ast.Constant) and keyword.value.value is False)
                   for keyword in call.keywords):
                continue  # a raw subscription hands the callback bytes, not the message
            type_node = _argument(call, 0, "msg_type" if kind == "msg" else "srv_type")
            known = imported.get(type_node.id, []) if isinstance(type_node, ast.Name) else []
            if len(known) != 1 or known[0][1] != kind:
                continue
            found = methods.get(_self_attribute(_argument(call, 2, "callback")) or "", [])
            if len(found) != 1 or found[0].decorator_list or found[0].args.vararg:
                continue
            sections, origin = interface(known[0][0], kind, known[0][2])
            parameters = [arg.arg for arg in found[0].args.posonlyargs + found[0].args.args][1:]
            if sections is None or len(sections) != (1 if kind == "msg" else 2) or len(
                    parameters) < len(sections):
                continue
            for parameter, fields, part in zip(parameters, sections, ("request", "response")):
                uses = field_uses(found[0], parameter)
                for attribute, line in uses or []:
                    if attribute in fields or attribute.startswith("_") or (
                            attribute in INTERFACE_MEMBERS):
                        continue
                    what = (f"{known[0][0]}/{kind}/{known[0][2]}" if kind == "msg"
                            else f"the {part} of {known[0][0]}/{kind}/{known[0][2]}")
                    issues.append(_issue(
                        package, path, line, "error", "interface-field",
                        f"'{parameter}.{attribute}': {what} has no field '{attribute}' "
                        f"(it has: {', '.join(sorted(fields)) or 'none'}); this line raises "
                        "AttributeError." + (f" The definition was read from {origin}." if origin else "")))
    return issues


def _unread_note(unread: dict, root: Path) -> Optional[str]:
    """One note for the files inside *root* that could not be read or parsed."""
    inside = []
    for name, reason in unread.items():
        try:
            inside.append((Path(name).relative_to(root).as_posix(), reason))
        except ValueError:
            continue
    if not inside:
        return None
    inside.sort()
    shown = ", ".join(f"{name} ({reason})" for name, reason in inside[:UNREAD_SHOWN])
    more = f" and {len(inside) - UNREAD_SHOWN} more" if len(inside) > UNREAD_SHOWN else ""
    many = len(inside) > 1
    return (f"{len(inside)} file{'s' if many else ''} could not be read or parsed, so what "
            f"{'they declare' if many else 'it declares'} was not checked: {shown}{more}")


def check_workspace(root, deadline: Optional[float] = None, exclude=(), full: bool = False,
                    scope: Optional[Scope] = None) -> tuple:
    """(issues, skipped, packages) for every ROS package found under *root*.

    *deadline* is a time.monotonic() value. Once it has passed, the checks that
    have not started are not run, and *skipped* says which: a partial result is
    labelled as partial, never returned as if it were the whole workspace.
    *exclude* lists directories, relative to *root*, that are not searched.
    *full* lifts the limits on packages and files per package. *scope*, when
    given, receives the directories left out on purpose and every file that
    could not be read.
    """
    scope = scope if scope is not None else Scope()
    # Kept per thread: a run that a stalled disk left behind (see leave_at)
    # must not read, or reset, what a later run in the same process uses.
    previous = {name: _LOCAL.__dict__.get(name, _MISSING) for name in ("scope", "deadline")}
    _LOCAL.scope, _LOCAL.deadline = scope, deadline
    try:
        return _check_workspace(_real_path(root), deadline, exclude, full, scope)
    finally:
        for name, value in previous.items():
            if value is _MISSING:
                _LOCAL.__dict__.pop(name, None)
            else:
                setattr(_LOCAL, name, value)


def _check_workspace(root: Path, deadline: Optional[float], exclude, full: bool, scope: Scope) -> tuple:
    issues: list = []
    # The search may use half of the time that is left: on a slow disk the
    # packages found first (src/ first) are then still checked.
    search_deadline = None if deadline is None else (
        time.monotonic() + max(deadline - time.monotonic(), 0.0) * SEARCH_SHARE)
    packages, notes = _discover(root, search_deadline, exclude, full, scope.pruned, scope.rest)
    skipped = [note for note in notes if not note.startswith(_FULL_RUN)]
    for note in [note for note in notes if note.startswith(_FULL_RUN)] + [units_note(root, packages)]:
        if note and note not in scope.info:
            scope.info.append(note)
    if scope.progress is not None:
        scope.progress(issues, skipped, packages)
    checked = 0
    # Each workspace of the tree is read on its own: its imports, interface
    # definitions and install space, not those of a worktree beside it.
    grouped = units(packages)
    workspaces = tuple(grouped)
    every = frozenset(package.name for package in packages)
    scope.listed.clear()  # files may have changed since the last run in this process
    _resolve_module.cache_clear()
    _module_names.cache_clear()
    _owner.cache_clear()
    _prefixes.cache_clear()
    roots_of = {unit: _python_roots(members, packages, unit, workspaces) for unit, members in grouped.items()}
    for package in packages:
        if _expired(deadline):
            break
        unit = unit_of(package)
        roots, members = roots_of[unit], grouped[unit]
        package.roots = roots
        nodes = launch_nodes(package)
        issues.extend(check_install_rules(package))
        issues.extend(check_executables(package, nodes))
        found, missed = check_parameter_files(package, nodes)
        issues.extend(found)
        skipped.extend(missed)
        issues.extend(check_dependencies(package))
        issues.extend(check_launch_against_source(package, nodes))
        seen: dict = {}
        for path in package.files:
            if _expired(deadline):
                break
            # A *_launch.py file of another directory is also a module of the package, and may hold a node.
            if path.suffix == ".py" and path.name != "setup.py" and not _launch_by_place(
                    path.relative_to(package.root)):
                issues.extend(check_node_source(package, path))
                issues.extend(check_interface_fields(members, package, path, every, unit, workspaces))
            if path.suffix == ".py" and path.name != "setup.py" and not _is_test(
                    path.relative_to(package.root)):
                issues.extend(check_python(roots, package, path, seen))
        _note_repeats(seen)
        if _expired(deadline):
            break  # cut short inside this package: it is not counted as checked
        checked += 1
        if scope.progress is not None:
            scope.progress(issues, skipped, packages)
    if checked < len(packages):
        skipped.append(f"time limit reached: {checked} of {len(packages)} packages were checked")
    elif packages and not _expired(deadline):
        named: list = []
        for members in grouped.values():  # endpoints of two workspaces are not counterparts
            before = len(skipped)
            named.extend(check_names(members, deadline, skipped))
            if len(skipped) > before:  # cut short: the note says none is reported, for the whole tree
                named = []
                break
        issues.extend(named)
    if packages and _expired(deadline):
        skipped.append("time limit reached: QoS declarations were not compared")
    elif packages:
        qos: list = []
        for members in grouped.values():
            compared, missed = check_qos(root, members, deadline)
            shown = {file: _relative(file, root, members) for file in {issue["file"] for issue in compared}}
            for issue in compared:
                issue["file"] = shown[issue["file"]]
            qos.extend(compared)
            if missed:
                # Cut short (the note says none is reported) or not available: one answer for the tree.
                skipped.extend(missed)
                qos = []
                break
        issues.extend(qos)
    # Only now, with the checks done, is time left over spent on what the
    # package limit kept out of the search; a caller with more to do counts later.
    if not scope.defer_count:
        count_unsearched(root, scope, skipped, deadline)
    note = _unread_note(scope.unread, root)
    if note:
        skipped.append(note)
    external = external_test(packages)
    issues.sort(key=lambda issue: finding_order(issue, external))
    return issues, sorted(set(skipped)), packages


SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}
EXTERNAL_HEAD = "In external code (third_party, vendor and similar directories):"


def finding_order(issue: dict, external: Optional[Callable[[object], bool]] = None) -> tuple:
    """The place of a finding in a report: the workspace's own code first, then
    code taken from elsewhere (third_party, vendor, ...); errors first in each.

    *external* is the test of a file, external_test() of the check; by default
    hook_contract.is_external.
    """
    external = _is_external if external is None else external
    return (external(issue.get("file")), SEVERITY_ORDER.get(str(issue.get("severity")), 3),
            str(issue.get("file")), issue.get("line") or 0)


def external_test(packages) -> Callable[[object], bool]:
    """hook_contract.is_external for the findings of one check that found *packages*.

    The directory of the package a finding is in, and a directory of the
    package's name directly in it (an ament_python package keeps its Python
    package there), are that package: their names do not count, so that a
    package named vendor or deps is not external code because of its name.
    The directories above it (ws/third_party/camera) and inside it
    (camera/third_party/lib) still count. Worked out from the paths alone: no
    file is read, so it is safe after a step stalled on the disk.
    """
    # Packages do not hold packages: only those with such a name change a result.
    places = {_shown(package, package.root): str(package.name) for package in packages
              if {package.root.name.lower(), str(package.name).lower()} & _EXTERNAL_NAMES}
    if not places:
        return _is_external

    def test(file) -> bool:
        if not isinstance(file, str):
            return False
        folders = file.replace("\\", "/").split("/")[:-1]
        for depth in range(len(folders), 0, -1):  # the deepest package that holds the file
            name = places.get("/".join(folders[:depth]))
            if name is not None:
                inner = folders[depth:depth + 1] if folders[depth:depth + 1] == [name] else []
                folders = folders[:depth - 1] + folders[depth + len(inner):]
                break
        return _is_external("/".join(folders + ["file"]))
    return test


def _relative(file: str, root: Path, packages: list) -> str:
    """A path from the QoS audit, shown as the other findings show theirs."""
    path = root / file if not os.path.isabs(file) else Path(file)
    for package in packages:
        if package.root == path or package.root in path.parents:
            return _shown(package, path)
    return Path(file).as_posix()


def main(argv: Optional[list] = None) -> int:
    warnings.filterwarnings("ignore", category=SyntaxWarning)  # what Python says about the files under check
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("path", help="workspace or package directory")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--exclude", action="append", default=[], metavar="DIR",
                        help="directory, relative to PATH, that is not searched (repeatable)")
    parser.add_argument("--full", action="store_true",
                        help=f"no limit on packages ({MAX_PACKAGES}) or files per package "
                             f"({MAX_FILES_PER_PACKAGE}); a file over {MAX_FILE_BYTES // 1024} KiB is "
                             "still not read")
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)
    if not os.path.isdir(args.path):
        print(f"not a directory: {args.path}", file=sys.stderr)
        return 2
    scope = Scope()
    issues, skipped, packages = check_workspace(args.path, exclude=args.exclude, full=args.full,
                                                scope=scope)
    root = _real_path(args.path)
    unread = sorted((_display(name, root), reason) for name, reason in scope.unread.items())
    external = external_test(packages)
    if args.json:
        print(json.dumps({"tool": "workspace_checks", "version": __version__,
                          "packages": [package.name for package in packages],
                          "issues": [dict(issue, external=external(issue["file"])) for issue in issues],
                          "checks_skipped": skipped,
                          "not_searched": scope.pruned,
                          "unread": [{"file": name, "reason": reason} for name, reason in unread],
                          "notes": scope.info},
                         indent=2))
    else:
        print(f"Checked {len(packages)} package(s)")
        headed = False
        for issue in issues:
            if not headed and external(issue["file"]):
                print(f"  {EXTERNAL_HEAD}")
                headed = True
            # Under the heading, indented, so that the notes below are not read as part of it.
            print(f"{'    ' if headed else '  '}[{issue['severity'].upper():7s}] {issue['file']}:"
                  f"{issue['line']}: {issue['message']}")
        for item in skipped:
            print(f"  [SKIPPED] {item}")
        for name, reason in unread:
            print(f"  [UNREAD] {name}: {reason}")
        for item in scope.pruned:
            print(f"  [NOT SEARCHED] {item}")
        for item in scope.info:
            print(f"  [NOTE] {item}")
        if not issues:
            print("No cross-file findings. This is not a pass: only literal declarations are read.")
    return 1 if any(issue["severity"] == "error" for issue in issues) else 0


def _display(name: str, root: Path) -> str:
    try:
        return Path(name).relative_to(root).as_posix()
    except ValueError:
        return name


if __name__ == "__main__":
    sys.exit(main())
