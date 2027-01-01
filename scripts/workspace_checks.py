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
import itertools
import json
import os
import posixpath
import re
import shlex
import stat
import string
import sys
import threading
import time
import tokenize
import warnings
import xml.etree.ElementTree as ElementTree
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator, Optional, Tuple, Union

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import source_encoding
    try:
        import hook_contract
        _is_external = hook_contract.is_external
        _EXTERNAL_NAMES = hook_contract.EXTERNAL_DIRS
        _manifest_tag = hook_contract.manifest_tag
    except ImportError:  # pragma: no cover - ships next to this file
        def _is_external(_file) -> bool:
            return False
        _EXTERNAL_NAMES = frozenset()

        def _manifest_tag(element, _root) -> str:
            return element.tag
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

__version__ = "0.6.0"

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
# Python modules of ROS 1 packages that no ROS 2 distribution holds (rosdistro, humble to rolling).
ROS_1_MODULES = {"rospy", "roslib", "actionlib", "tf", "dynamic_reconfigure", "rostest", "rosbag", "roslaunch",
                 "rosgraph", "rosnode", "rosparam", "rostopic", "rosservice", "rosmsg", "rosmaster", "rosunit"}
# A test dependency is still a declaration: the package says it knows the name, and
# rosdep installs every kind but doc by default.
DEPEND_TAGS = ("depend", "exec_depend", "build_depend", "build_export_depend", "run_depend",
               "test_depend")
# Interface packages rclpy itself depends on. A package that declares rclpy
# gets them with it, so importing them is not an undeclared dependency.
WITH_RCLPY = {"rcl_interfaces", "builtin_interfaces", "action_msgs", "unique_identifier_msgs",
              "rosgraph_msgs", "lifecycle_msgs", "service_msgs", "type_description_interfaces"}
# Third-party modules and the rosdep key that installs them (rosdistro,
# rosdep/python.yaml). The second item is what provides the module: its
# distribution names, as _provider writes them, and the packages that bring it.
# libopencv-dev holds no Python module; it is accepted for cv2 all the same.
ROSDEP_KEYS = {
    "yaml": ("python3-yaml", {"yaml", "pyyaml"}),
    "numpy": ("python3-numpy", {"numpy"}),
    "cv2": ("python3-opencv", {"opencv", "opencv-python", "opencv-python-headless", "opencv-contrib-python",
                               "opencv-contrib-python-headless", "libopencv-dev", "cv-bridge", "vision-opencv"}),
    "scipy": ("python3-scipy", {"scipy"}),
    "serial": ("python3-serial", {"serial", "pyserial"}),
    "requests": ("python3-requests", {"requests"}),
    "matplotlib": ("python3-matplotlib", {"matplotlib"}),
    "PIL": ("python3-pil", {"pil", "pil-imagetk", "pillow", "imaging"}),
    "psutil": ("python3-psutil", {"psutil"}),
    "transforms3d": ("python3-transforms3d", {"transforms3d", "tf-transformations"}),
    "lxml": ("python3-lxml", {"lxml"}),
    "netifaces": ("python3-netifaces", {"netifaces"}),
    "pydot": ("python3-pydot", {"pydot"}),
    "smbus": ("python3-smbus", {"smbus"}),
    "zmq": ("python3-zmq", {"zmq", "pyzmq"}),
    "websockets": ("python3-websockets", {"websockets"}),
    "pandas": ("python3-pandas", {"pandas"}),
    "shapely": ("python3-shapely", {"shapely"}),
    "sklearn": ("python3-sklearn", {"sklearn", "scikit-learn"}),
    "skimage": ("python3-skimage", {"skimage", "scikit-image"}),
    "jinja2": ("python3-jinja2", {"jinja2", "jinja"}),
    "h5py": ("python3-h5py", {"h5py"}),
    "pexpect": ("python3-pexpect", {"pexpect"}),
}
# What a package that declares rclpy gets with it: rclpy depends on
# python3-yaml, and the generated Python messages depend on python3-numpy.
KEYS_WITH_RCLPY = {"yaml", "numpy"}
# Parameters every node has without declaring them in its own source.
IMPLICIT_PARAMETERS = {"use_sim_time", "qos_overrides", "start_type_description_service"}
# Words that tell that a launch file manages a lifecycle node (see _manages_lifecycle).
LIFECYCLE_MARKERS = ("LifecycleNode", "lifecycle_manager", "ChangeState", "lifecycle_msgs",
                     "change_state", "autostart")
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
# LifecycleNode.create_lifecycle_publisher() hands all of them to create_publisher but publisher_class: it refuses
# one on Humble and Jazzy, and one that is not false from Kilted on (see _refused_class).
PUBLISHERS = ("create_publisher", "create_lifecycle_publisher")
RCLPY_KEYWORDS["create_lifecycle_publisher"] = RCLPY_KEYWORDS["create_publisher"]
# How many positional arguments rclpy passes to a callback, as (fewest, most)
# over the supported distributions. A subscription callback may take the
# message info from Jazzy on; a signature that only some distributions accept
# is not judged. A timer callback is called without arguments, except that
# from Kilted on a parameter annotated TimerInfo is filled in by keyword and
# the EventsExecutor passes a TimerInfo to any callback with a parameter.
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
ENDPOINTS["create_lifecycle_publisher"] = ENDPOINTS["create_publisher"]
# Members every generated message class has besides its fields. Request, Goal and the like belong to the class of
# the service or action, which no callback is given an instance of.
INTERFACE_MEMBERS = {"get_fields_and_field_types", "SLOT_TYPES"}
CPP_SUFFIXES = {".cpp", ".cc", ".cxx", ".hpp", ".hh", ".hxx", ".h"}
TEXT_SUFFIXES = {".py", ".cpp", ".cc", ".cxx", ".hpp", ".hh", ".hxx", ".h", ".yaml", ".yml", ".xml", ".json"}


@dataclass
class Package:
    root: Path
    name: str
    depends: set = field(default_factory=set)
    ros_1_depends: set = field(default_factory=set)  # declared under a condition that holds for ROS 1 only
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
    # a file -> what its star imports may bind, looked up once in a run (see _star_names)
    stars: dict = field(default_factory=dict, init=False, repr=False, compare=False)
    # where a module of another package is found in a run (see _python_roots, _resolve_module)
    roots: tuple = field(default=((), ()), init=False, repr=False, compare=False)
    # whether its code names rclpy's EventsExecutor, looked up once in a run (see _names_events_executor)
    events_executor: Optional[bool] = field(default=None, init=False, repr=False, compare=False)
    # what its build file installs below share/<package>, read once in a run (see _share_rules)
    share_rules: Optional[list] = field(default=None, init=False, repr=False, compare=False)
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
    parameters: list  # (entry, the path it gives as _LaunchText reads it) for each item of parameters=
    remappings: list
    lifecycle_action: bool
    names: Optional[object] = None  # the import table of the launch file (_launch_names)
    pushed: Optional[frozenset] = frozenset()  # namespaces the launch files push, as tokens; None: not all known
    name_open: bool = False  # another rule at the node may give it another name
    namespace_open: bool = False  # or another namespace
    inline: bool = False  # parameters= also holds values written in the launch file
    name_rules: tuple = ()  # the node names that rules for the name are for, None: for any (_LaunchText)
    namespace_rules: tuple = ()  # the same for the namespace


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
_Function = Union[ast.FunctionDef, ast.AsyncFunctionDef]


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
    # name -> {what an import, def, class or `name = value` binds it to (see _held): the nodes that do}. The
    # other bindings (a parameter, a loop) have no value to read and are only in *count*.
    sources: dict = field(default_factory=dict)
    # Of the module: id(name that is read) -> the scope that evaluates it.
    readers: dict = field(default_factory=dict)
    # name -> what _follow found out about it, read once however often it is used.
    followed: dict = field(default_factory=dict)
    # Names a scope that is not judged declares global or nonlocal here.
    unresolvable: set = field(default_factory=set)

    def bind(self, name: str, value: bool = True) -> None:
        self.local.add(name)
        self.count[name] = self.count.get(name, 0) + 1
        if value:
            self.value_bound.add(name)

    def add_source(self, name: str, held, node: ast.AST) -> None:
        self.sources.setdefault(name, {}).setdefault(held, []).append(node)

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
            scope.add_source(node.name, node, node)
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
                continue
            imported = alias.asname or alias.name.split(".")[0]
            held = alias.name if alias.asname else imported
            if isinstance(node, ast.ImportFrom):
                held = "." * node.level + (f"{node.module}." if node.module else "") + alias.name
            scope.bind(imported)
            scope.add_source(imported, held, node)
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
    if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
        for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
            if isinstance(target, ast.Name):
                scope.add_source(target.id, node.value, node)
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
        if isinstance(node, ast.Name):
            module.readers[id(node)] = scope
        if isinstance(node, ast.NamedExpr):
            scopes[id(node.target)] = _walrus_scope(scope)
    for scope in list(records.values()):
        for name in scope.global_decl | scope.nonlocal_decl:
            target = module if name in scope.global_decl else _enclosing_function(scope, name)
            if target is None or target is scope:  # `global` at module level changes nothing
                continue
            if scope.unknown:
                target.unresolvable.add(name)
            if name in scope.local:
                target.bind(name, name in scope.value_bound)
                target.count[name] += scope.count.get(name, 1) - 1
                for held, nodes in scope.sources.pop(name, {}).items():
                    target.sources.setdefault(name, {}).setdefault(held, []).extend(nodes)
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


def _reader(tree: ast.AST, name: ast.AST) -> Optional[_Bindings]:
    """The scope the name *name* is read from, looked up where it is evaluated.

    A comprehension and a class body evaluate names in a scope of their own,
    which _scope_of passes over. None as _resolve gives it.
    """
    scope = _scope_bindings(tree)[id(tree)].readers.get(id(name))
    return _resolve(scope, name.id) if scope is not None and isinstance(name, ast.Name) else None


NAMES_FOLLOWED = 16  # names (`a = b`) that are read for one expression, and values that one name may have


def _follow(tree: ast.AST, node: Optional[ast.AST]) -> tuple:
    """(what _held says of *node*, the (scope, name) pairs that were read for it)."""
    if isinstance(node, ast.Name):
        owner = _reader(tree, node)
        if owner is not None:
            if node.id not in owner.followed:
                owner.followed[node.id] = _follow_names(tree, node)
            return owner.followed[node.id]
    return _follow_names(tree, node)


def _follow_names(tree: ast.AST, node: Optional[ast.AST]) -> tuple:
    found: dict = {}
    read: dict = {}  # (scope, name) -> the attributes asked of what it holds
    pending: list = [(node, "")]
    while pending:
        expression, attributes = pending.pop()
        root: Optional[ast.AST] = expression
        followed = bool(attributes)
        while isinstance(root, ast.Attribute):
            attributes = f".{root.attr}{attributes}"
            root = root.value
        name = root.id if isinstance(root, ast.Name) else None
        owner = _reader(tree, root) if root is not None and name is not None else None
        if owner is None or name is None:
            if root is None or followed or attributes and name is None:
                return None, read  # an attribute of a value that is not read
            found[expression] = None
            continue
        asked = read.setdefault((owner, name), set())
        if attributes in asked:
            continue  # `a = b` and `b = a` add nothing to each other
        asked.add(attributes)
        sources = owner.sources.get(name, {})
        if max(len(read), len(asked), len(sources)) > NAMES_FOLLOWED or sum(
                map(len, sources.values())) != owner.count[name]:
            return None, read
        for held in sources:
            if isinstance(held, str):
                found[held + attributes] = None
            elif isinstance(held, ast.expr):
                pending.append((held, attributes))
            elif attributes:
                return None, read
            else:
                found[held] = None
    return list(found) or None, read


def _held(tree: ast.AST, node: Optional[ast.AST]) -> Optional[list]:
    """All that the expression *node* may hold where it is read; None when part of that is not known.

    An item is the dotted name an import gives (`.types.Speed` for a relative
    one), a def, a class, or an expression. Names are read from the scope
    that evaluates them, and every binding of a name there counts: which of
    them is in force is not worked out. Another name for a value (`a = b`) is
    followed. Not known are a name with a binding that has no value to read (a
    parameter, a loop, `with`, `except` or `match` target, `:=`, `del`) and an
    attribute of anything but an import. A name that nothing in the file binds
    is an item itself.
    """
    return _follow(tree, node)[0]


@functools.lru_cache(maxsize=1024)
def _module_order(tree: ast.AST) -> tuple:
    """(id(statement of the module body) -> its place, [(place, star import)])."""
    places = {id(node): place for place, node in enumerate(getattr(tree, "body", []))}
    stars = [node for node in _nodes(tree) if isinstance(node, ast.ImportFrom)
             and any(alias.name == "*" for alias in node.names)]
    return places, [(_module_place(tree, places, star), star) for star in stars]


def _module_place(tree: ast.AST, places: dict, node: ast.AST) -> int:
    """The place in the module body of the statement that holds *node*, -1 for one inside a def: it runs at any time."""
    parents = _parents(tree)
    current = node
    while id(current) not in places:
        current = parents[id(current)]
        if isinstance(current, _FUNCTIONS):
            return -1
    return places[id(current)]


def _bound_at(tree: ast.AST, read: dict) -> list:
    """(name, place in the module body of the first statement that binds it) for the module's names in *read*."""
    places = _module_order(tree)[0]
    return [(name, min(_module_place(tree, places, node) for nodes in owner.sources[name].values() for node in nodes))
            for owner, name in read if owner.kind == "module"]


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


def _for_ros_1(element: ElementTree.Element) -> bool:
    """Whether the condition of a manifest element, as written, never holds for ROS 2."""
    return _ROS_1_ONLY.fullmatch(element.get("condition", "")) is not None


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
    children = [(_manifest_tag(element, tree), element) for element in tree]
    name = next(((element.text or "").strip() for tag, element in children if tag == "name"), "")
    if not name:
        _unread(root / "package.xml", "package.xml without a name")
        return None
    package = Package(root=root, name=name, base=base)
    # Only a child of <package> is a dependency (catkin_pkg 1.1.1 package.py L793-794, L847-854), and one
    # whose condition is false counts as not there (REP 149).
    for tag, element in children:
        declared = (element.text or "").strip()
        if tag in DEPEND_TAGS and declared:
            (package.ros_1_depends if _for_ros_1(element) else package.depends).add(declared)
    package.ros_1_depends -= package.depends
    build_types = [element for tag, export in children if tag == "export"
                   for element in export if _manifest_tag(element, tree) == "build_type"]
    used = [(element.text or "").strip() for element in build_types if not _for_ros_1(element)]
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


def _setup_names(tree: ast.AST, setup: ast.Call, exact: bool = False) -> dict:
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
    With *exact* the names are read as without entry_points.
    """
    names, parents, texts = _assignments(tree), _parents(tree), {}
    has_entry_points = not exact and _keyword(setup, "entry_points") is not None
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
        if isinstance(item, ast.Attribute) and not {id(item)} & (called | owners) and _dotted_name(item) != "os.sep":
            return None  # what an object of this file or of another module holds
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


@functools.lru_cache(maxsize=1024)
def _constant_nodes(tree: ast.AST) -> tuple:
    """The string constants of a file, without its docstrings and other strings that stand alone."""
    alone = {id(node.value) for node in _nodes(tree) if isinstance(node, ast.Expr)}
    return tuple(node for node in _nodes(tree) if id(node) not in alone and _text(node) is not None)


@functools.lru_cache(maxsize=1024)
def _constants(tree: ast.AST) -> tuple:
    return tuple(node.value for node in _constant_nodes(tree))


# What a computed data_files list reads the source tree with, and what else setup.py may call without
# adding to the list anything its text does not name.
_TREE_READERS = {"glob", "iglob", "rglob", "walk", "fwalk", "listdir", "scandir", "iterdir"}
_SETUP_CALLS = (set(dir(builtins)) - {"open", "eval", "exec", "input", "__import__"}) | {
    "setup", "find_packages", "find_namespace_packages", "append", "extend", "insert", "update", "setdefault", "get",
    "items", "keys", "values", "copy", "sort", "join", "split", "rsplit", "strip", "lstrip", "rstrip", "replace",
    "startswith", "endswith", "lower", "upper", "splitext", "basename", "dirname", "abspath", "realpath", "normpath",
    "relpath", "exists", "isfile", "isdir", "Path", "PurePath", "resolve", "as_posix", "joinpath", "relative_to",
    "with_suffix", "is_file", "is_dir", "getcwd", "cwd", "defaultdict", "chain", "from_iterable", "match", "fnmatch"}


class _SetupPaths:
    """Where setup.py looks in the source tree, read from its assignments, loops and calls.

    A place is given as the first directory of a path below the package, or as
    a pattern for it (`*.yaml` in glob('*.yaml')). "*" is any directory: the
    path starts at the package itself, or what it starts with is not known.
    """

    def __init__(self, tree: ast.AST, names: dict):
        self.names = names
        self.functions: dict = {}  # name -> its parameters
        self.defined: dict = {}  # name of a function -> its definitions
        self.called: dict = {}  # name of a function -> the calls of it
        self.scopes: dict = {}  # id(node) -> the scope it is evaluated in
        # The other tables are by the scope that binds a name and the name, as key() gives them.
        self.given: dict = {}  # a loop variable or a parameter -> [(expression, whether it is given its items)]
        self.bound: dict = {}  # -> how often the scope binds it
        self.values: dict = {}  # -> the values, definitions and calls that bind it
        self.uses: dict = {}  # -> the calls that may change it
        self.known: dict = {}  # -> what expressions() found
        self.starts: dict = {}  # -> what first() found
        self.imported = {(alias.asname or alias.name).split(".")[0] for node in _nodes(tree)
                         if isinstance(node, (ast.Import, ast.ImportFrom)) for alias in node.names} - {"*"}
        for node in _nodes(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                parameters = [item.arg for item in node.args.posonlyargs + node.args.args]
                self.functions[node.name] = parameters if parameters[:1] not in (["self"], ["cls"]) else []
                self.defined.setdefault(node.name, []).append(node)
        for node in _nodes(tree):
            if isinstance(node, ast.Call) and _call_name(node) in self.functions:
                self.called.setdefault(_call_name(node), []).append(node)
        records = _scope_bindings(tree)
        for scope in records.values():
            for name, count in scope.count.items():
                self.bound[id(scope), name] = count
        outside: dict = {}  # the first list of a comprehension is read in the scope around it
        stack: list = [(tree, records[id(tree)])]
        while stack:
            node, scope = stack.pop()
            scope = outside.pop(id(node), scope)
            self.scopes[id(node)] = scope
            inner = records.get(id(node), scope)
            if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
                outside[id(node.generators[0].iter)] = scope
            self._record(node, scope, inner)
            stack.extend((child, inner) for child in ast.iter_child_nodes(node))

    def _record(self, node: ast.AST, scope: _Bindings, inner: _Bindings) -> None:
        """Note what *node* gives a name, or may do to one."""
        def note(table: dict, target: ast.AST, value) -> None:
            for item in ast.walk(target):
                if isinstance(item, ast.Name):
                    owner = _resolve(scope, item.id)
                    if owner is not None:
                        table.setdefault((id(owner), item.id), []).append(value)

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            note(self.values, ast.Name(id=node.name), node)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            calls, parameters = self.called.get(node.name, []), self.functions[node.name]
            for name, default in zip(reversed(parameters), reversed(node.args.defaults)):
                self.given.setdefault((id(inner), name), []).append((default, False))
            for call in calls:
                for name, value in [*zip(parameters, call.args), *((item.arg, item.value) for item in call.keywords)]:
                    self.given.setdefault((id(inner), name), []).append((value, False))
            for item in ast.walk(node.args):
                if isinstance(item, ast.arg):
                    self.values[id(inner), item.arg] = calls
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                note(self.values, target, node.value)
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign, ast.NamedExpr)):
            if node.value is not None:
                note(self.values, node.target, node.value)
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            note(self.values, node.target, node.iter)
            if isinstance(node.target, ast.Name):
                note(self.given, node.target, (node.iter, True))
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            note(self.values, node.optional_vars, node.context_expr)
        elif isinstance(node, ast.Call):
            changed = [node.func.value] if isinstance(node.func, ast.Attribute) else []
            if _call_name(node) not in _SETUP_CALLS or _call_name(node) in self.functions:
                changed += [*node.args, *(item.value for item in node.keywords)]
            for item in changed:
                while isinstance(item, (ast.Attribute, ast.Subscript, ast.Starred)):
                    item = item.value
                if isinstance(item, ast.Name):
                    note(self.uses, item, node)

    def key(self, name: ast.Name) -> Optional[tuple]:
        """The scope that binds *name* and the name itself; None for a builtin or a name the file does not bind."""
        owner = _resolve(self.scopes[id(name)], name.id)
        return None if owner is None else (id(owner), name.id)

    def expressions(self, node: ast.Name, depth: int = 8) -> Optional[list]:
        """What an assignment, the loops or the calls of the file give the name *node*; None when that is not known."""
        if node.id in self.names:
            return [self.names[node.id]]
        key = self.key(node)
        if key not in self.known:
            self.known[key] = None  # so that a name built from itself is not known
            self.known[key] = self._expressions(key, depth - 1) if depth and key is not None else None
        return self.known[key]

    def _expressions(self, key: tuple, depth: int) -> Optional[list]:
        given = self.given.get(key, [])
        if self.bound.get(key) != max(1, sum(items for _value, items in given)):
            return None  # another statement binds it too
        found: list = []
        for value, items in given:
            values = self.expressions(value, depth) if isinstance(value, ast.Name) else [value]
            if values is not None and items:
                if not all(isinstance(item, (ast.List, ast.Tuple, ast.Set)) for item in values):
                    return None
                values = [element for item in values for element in item.elts]
            if values is None or len(found) + len(values) > 1000:
                return None
            found += values
        return found or None

    def first(self, node: Optional[ast.AST], depth: int = 8) -> set:
        """The places where the path *node* builds may start."""
        if node is None or not depth:
            return {"*"}
        first = _first_component(node, self.names)
        if first is not None:
            return {"*" if first in ("", ".") else first}
        if isinstance(node, ast.Name):
            key = node.id if node.id in self.names else self.key(node)
            if key not in self.starts:
                self.starts[key] = {"*"}  # for a name built from itself
                values = self.expressions(node)
                if values is not None:
                    self.starts[key] = set().union(*(self.first(value, depth - 1) for value in values))
            return self.starts[key]
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return self.first(_added(node)[0], depth - 1)
        if isinstance(node, ast.JoinedStr) and node.values and isinstance(node.values[0], ast.FormattedValue):
            return self.first(node.values[0].value, depth - 1)
        return self.first(_path_start(node), depth - 1)

    def read(self, call: ast.Call) -> set:
        """The places a call may take files from; empty for a call that reads no directory and is known."""
        name, dotted = _call_name(call), _dotted_name(call.func)
        if name not in _TREE_READERS:
            return set() if name in _SETUP_CALLS or name in self.functions else {"*"}
        if _opaque(call) or _keyword(call, "root_dir") is not None:
            return {"*"}
        if dotted in (name, f"os.{name}", f"glob.{name}"):
            return self.first(call.args[0] if call.args else None)
        return self.first(call.func.value) if isinstance(call.func, ast.Attribute) else {"*"}  # Path('config').glob()

    def reaching(self, node: ast.AST) -> Optional[list]:
        """Every node of *node* and of all that may add to it; None when a name in it gets its value elsewhere."""
        found: list = []
        seen: set = set()  # nodes, names and functions
        pending = [node]
        while pending:
            for item in ast.walk(pending.pop()):
                if id(item) in seen:
                    continue
                seen.add(id(item))
                found.append(item)
                if isinstance(item, ast.Attribute) and item.attr in self.defined and item.attr not in seen:
                    seen.add(item.attr)
                    pending += self.defined[item.attr]
                if not isinstance(item, ast.Name) or item.id in self.imported:
                    continue
                key = self.key(item)
                if key is None and not hasattr(builtins, item.id):
                    return None  # from exec() or `import *`
                if key is not None and key not in seen:
                    seen.add(key)
                    values = self.values.get(key, [])
                    pending += values
                    if not values or any(_text(value) is None for value in values):  # no code adds to a string
                        pending += self.uses.get(key, [])
        return found

    def read_by(self, nodes: list) -> set:
        """The places the calls among *nodes* may take files from."""
        return set().union(*(self.read(node) for node in nodes if isinstance(node, ast.Call)))


def _reached(nodes: list, names: dict) -> list:
    """Every node of the expressions *nodes* and of the values *names* gives the names in them."""
    found, seen, pending = [], set(), list(nodes)
    while pending:
        for node in ast.walk(pending.pop()):
            found.append(node)
            if isinstance(node, ast.Name) and node.id in names and node.id not in seen:
                seen.add(node.id)
                pending.append(names[node.id])
    return found


def _from_import(tree: ast.AST, nodes: list) -> bool:
    """Whether one of *nodes* is a value another module holds: a name or an attribute, not a call or os.sep."""
    imported = {(alias.asname or alias.name).split(".")[0] for node in _nodes(tree)
                if isinstance(node, (ast.Import, ast.ImportFrom)) for alias in node.names} - {"os"}
    parents = _parents(tree)
    for node in nodes:
        if isinstance(node, ast.Name) and node.id in imported:
            while isinstance(parents.get(id(node)), ast.Attribute):
                node = parents[id(node)]
            parent = parents.get(id(node))
            if not (isinstance(parent, ast.Call) and parent.func is node):
                return True
    return False


def _setup_rules(setup_text: str) -> tuple:
    """(text, places): what says which directories setup.py installs.

    *text* holds the strings of a `data_files` list that is written out, in
    the call to `setup()` or in a name; it is empty when nothing gives a list.
    For a list that is computed it holds every string of the file, comments and
    docstrings left out. *places* are the directories glob(), os.walk() and the
    like may add without naming them (see _SetupPaths).
    """
    tree = _parse(setup_text)
    if tree is None:
        return setup_text, set()
    text = "\n".join(_constants(tree))
    setups = [node for node in _nodes(tree) if isinstance(node, ast.Call) and _call_name(node) == "setup"]
    if len(setups) != 1:
        return text, {"*"}  # which call installs the package is not read here
    setup = setups[0]
    listed, names = _keyword(setup, "data_files"), _setup_names(tree, setup, exact=True)
    paths = _SetupPaths(tree, names)
    # Set in another way: in a mapping, or on the distribution by a command of the package's own.
    elsewhere = _opaque(setup) or "data_files" in _constants(tree) or any(
        isinstance(node, ast.Attribute) and node.attr == "data_files"
        or isinstance(node, ast.keyword) and node.arg == "data_files" and node.value is not listed
        for node in _nodes(tree))
    if listed is None and not elsewhere and _keyword(setup, "cmdclass") is None:
        return "", set()
    strings = _literal_strings(listed, names) if listed is not None and not elsewhere else None
    if strings is not None:
        return "\n".join(strings), paths.read_by(_reached([listed], names))
    if listed is not None and not elsewhere and _keyword(setup, "cmdclass") is None:
        reaching = paths.reaching(listed)
        places = {"*"} if reaching is None else paths.read_by([node for node in reaching if node is not setup])
    else:
        # What the other keywords of setup() are given adds nothing to the list.
        others = {id(node) for item in setup.keywords if item.arg not in (None, "data_files", "cmdclass")
                  for node in ast.walk(item.value)}
        places = paths.read_by([node for node in _nodes(tree) if id(node) not in others])
    given = [item.value for item in setup.keywords if item.arg in (None, "data_files")] + setup.args
    return text, places | ({"*"} if _from_import(tree, _reached(given, names)) else set())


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


# Signs a text read from a launch file holds: a part that is not known, and, in
# front of the name of a package, the directory the package is installed in.
_UNKNOWN, _PREFIX = "\ue000", "\ue001"
_LONGEST_PATH = 4096  # PATH_MAX of Linux; a few lines can build a text of any length
_PERCENT = re.compile(r"%(?:%|[-#0 +]*\d*(?:\.\d+)?[A-Za-z])")
# The first half of a rule for the name or the namespace of a node (rcl lexer.c, arguments.c; docs/sources.json).
_NODE_RULE = re.compile(r"(?:(?P<node>[^:/~]*):)?__(?P<given>ns|node|name)")
_MAY_BE_A_RULE = re.compile(rf"[\w:{_UNKNOWN}]*")
# The options of rcl that take the next argument, whatever it is (arguments.c). -r and --remap take a rule.
_ROS_OPTIONS = {"-p", "--param", "--params-file", "--log-level", "--log-config-file", "--log-file-name", "-e",
                "--enclave"}


def _plain_path(text: str) -> str:
    """*text* as normpath() gives it. `..` behind a part that is not known leads to a place that is not known."""
    parts: list = []
    for part in text.split("/"):
        if part != "..":
            parts += [part] if part not in ("", ".") else []
        elif not parts or parts[-1] == "..":
            parts += [] if text.startswith("/") else [part]
        elif _UNKNOWN not in parts[-1]:
            parts.pop()
    return "/" * text.startswith("/") + "/".join(parts)


def _directory(text: Optional[str]) -> str:
    """The directory of the file *text* names, as dirname() gives it."""
    if text is None:
        return _UNKNOWN
    above, slash, last = text.rpartition("/")
    return text[:text.rindex(_UNKNOWN) + 1] if _UNKNOWN in last else above or slash


class _LaunchText:
    """What the expressions of one launch file give, as far as the file shows it.

    A path keeps where it starts: the share directory of a package is a text of
    its own, so another package, an absolute path or the home directory is told
    apart from the package the launch file is in. Names bound once, and the
    defaults of launch arguments, are followed; nothing is run.
    """

    def __init__(self, package: Package, path: Path, tree: ast.AST):
        self.package = package
        self.tree = tree
        self.names = _launch_names(tree)
        self.defaults = _argument_defaults(tree)
        above, name = path.relative_to(package.root).parent.parts, path.name
        # A launch file further down may be installed there or in launch/ itself.
        place = "".join(f"/{part}" for part in above) if len(above) < 2 else _UNKNOWN
        self.file = f"{self.share(package.name)}{place}/{name}"
        self._read: dict = {}
        self._changed: Optional[set] = None

    @staticmethod
    def share(package: str) -> str:
        return f"/{_PREFIX}{package}/share/{package}"

    def scope(self, node: ast.AST) -> Optional[_Bindings]:
        return _scope_of(self.tree, node)

    def value(self, node: Optional[ast.AST], scope: Optional[_Bindings], depth: int = 6) -> tuple:
        """(expression, scope) behind a name that is bound once; the name itself when it is not."""
        while isinstance(node, ast.Name) and depth:
            owner = _resolve(scope, node.id) if scope is not None else None
            value = owner.single_value(node.id) if owner is not None else None
            if value is None:
                break
            node, scope, depth = value, owner, depth - 1
        return node, scope

    def text(self, node: Optional[ast.AST], scope: Optional[_Bindings], depth: int = 6) -> Optional[str]:
        """The text *node* gives, with _UNKNOWN for each part that is not known.

        None when code that is not read here makes it, or a part of it: that may
        be another file (RewrittenYaml), or one next to it.
        """
        key = (id(node), id(scope), depth)
        if key not in self._read:  # a few lines can name one value many times over
            try:
                text = self._text(node, scope, depth) if depth else None
            except RecursionError:
                text = None
            if text is not None and len(text) > _LONGEST_PATH:
                text = _UNKNOWN + text[-_LONGEST_PATH:]
            self._read[key] = text, node  # with the node, so that no other gets its id
        return self._read[key][0]

    def _texts(self, nodes, scope: Optional[_Bindings], depth: int) -> Optional[list]:
        found = [self.text(node, scope, depth) for node in nodes]
        return None if None in found else found

    def _text(self, node: Optional[ast.AST], scope: Optional[_Bindings], depth: int) -> Optional[str]:
        if isinstance(node, ast.Constant):
            return node.value if isinstance(node.value, str) else _UNKNOWN
        if isinstance(node, ast.Name):
            value, owner = self.value(node, scope, 1)
            if value is not node:
                return self.text(value, owner, depth - 1)
            return self.file if node.id == "__file__" else _UNKNOWN
        if isinstance(node, (ast.List, ast.Tuple)):  # launch joins the items of a list
            return self._joined(self._texts(node.elts, scope, depth))
        if isinstance(node, ast.JoinedStr):
            return self._joined(self._texts(node.values, scope, depth))
        if isinstance(node, ast.FormattedValue):
            plain = node.conversion in (-1, ord("s")) and node.format_spec is None
            return self.text(node.value, scope, depth) if plain else _UNKNOWN
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Div)):
            texts = self._texts(_operands(node), scope, depth)
            return self._joined(texts) if isinstance(node.op, ast.Add) else self._path(texts)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
            given, owner = self.value(node.right, scope)
            items = given.elts if isinstance(given, ast.Tuple) else [given]
            return self._filled(self.text(node.left, scope, depth), self._texts(items, owner, depth))
        if isinstance(node, ast.Attribute):
            if node.attr == "parent":
                return _directory(self.text(node.value, scope, depth))
            return "/" if _dotted_name(node) in ("os.sep", "os.path.sep") else None
        if isinstance(node, ast.Subscript):  # Path(...).parents[1]
            if not isinstance(node.value, ast.Attribute) or node.value.attr != "parents":
                return None
            above = node.slice.value if isinstance(node.slice, ast.Constant) else None
            text = self.text(node.value.value, scope, depth)
            for _ in range(above + 1 if type(above) is int and 0 <= above < 64 else 0):
                text = _directory(text)
            return text if type(above) is int and 0 <= above < 64 else _UNKNOWN
        return self._called(node, scope, depth) if isinstance(node, ast.Call) and not _opaque(node) else None

    def _called(self, call: ast.Call, scope: Optional[_Bindings], depth: int) -> Optional[str]:
        argument = _configuration(call, self.names)
        if argument is not None:
            # The default= of the substitution itself is for an argument the file neither declares nor sets.
            default = self.defaults.get(argument, _keyword(call, "default"))
            return self.text(default, self.scope(default), depth - 1) if default is not None else _UNKNOWN
        given = call.args + [keyword.value for keyword in call.keywords]
        first = self.text(given[0], scope, depth) if given else _UNKNOWN
        if _call_name(call) == "dirname":
            return _directory(first)
        builder = _path_builder(call, self.names, self.package)
        base = None  # what a method is called on, a function of a module (os.path.join) is not one
        if isinstance(call.func, ast.Attribute) and (
                builder in _PATH_METHODS or builder == "expanduser" and not given
                or builder == "join" and _text(self.value(call.func.value, scope)[0]) is not None):
            base = call.func.value
        if builder in ("get_package_share_directory", "get_package_share_path", "get_package_prefix",
                       "FindPackageShare", "find"):
            name = self.text(_argument(call, 0, "package" if builder == "FindPackageShare" else "package_name"),
                             scope, depth)
            if not name or _UNKNOWN in name:
                return None  # any package
            return f"/{_PREFIX}{name}" if builder == "get_package_prefix" else self.share(name)
        if builder == "ThisLaunchFileDir":
            return _directory(self.file)
        if builder == "ParameterFile":
            rewritten = _keyword(call, "allow_substs")
            if rewritten is not None and not (isinstance(rewritten, ast.Constant) and rewritten.value is False):
                return None  # with substitutions, before rcl reads it
            return self.text(_argument(call, 0, "param_file"), scope, depth)
        if builder == "format":
            return self._formatted(self.text(base, scope, depth), call, scope, depth)
        if builder == "PathJoinSubstitution" or builder == "join" and base is not None:
            items, owner = self.value(given[0] if given else None, scope)
            texts = self._texts(items.elts, owner, depth) if isinstance(items, (ast.List, ast.Tuple)) else None
            if base is None:
                return self._path(texts)
            between = self.text(base, scope, depth)
            return None if between is None or texts is None else between.join(texts)
        if builder in ("join", "Path", "joinpath"):
            return self._path(self._texts(([base] if base is not None else []) + given, scope, depth))
        text = self.text(base, scope, depth) if base is not None else first
        if builder == "expanduser" and text is not None and text.startswith("~"):
            return f"/{_PREFIX}{text}"  # under a home directory
        if builder in ("abspath", "normpath", "realpath", "resolve", "absolute"):
            return _plain_path(text) if text is not None else None
        return text if builder else None

    @staticmethod
    def _joined(texts: Optional[list]) -> Optional[str]:
        return None if texts is None else "".join(texts)

    @staticmethod
    def _path(texts: Optional[list]) -> Optional[str]:
        """os.path.join() and the / of pathlib: an absolute part starts the path anew."""
        return None if texts is None else posixpath.join(*texts) if texts else ""

    @staticmethod
    def _filled(template: Optional[str], values: Optional[list]) -> Optional[str]:
        """*template* % *values*; None when they do not go together."""
        if template is None or values is None:
            return None
        used = [match[0] for match in _PERCENT.finditer(template) if match[0] != "%%"]
        if len(used) != len(values) or "%(" in template:
            return None
        rest = iter(text if form == "%s" else _UNKNOWN for form, text in zip(used, values))
        return _PERCENT.sub(lambda match: "%" if match[0] == "%%" else next(rest), template)

    def _formatted(self, template: Optional[str], call: ast.Call, scope: Optional[_Bindings],
                   depth: int) -> Optional[str]:
        """*template*.format(...); None when the arguments do not go with it."""
        if template is None:
            return None
        found, count = [], 0
        try:
            for literal, name, spec, conversion in string.Formatter().parse(template):
                found.append(literal)
                if name is None:
                    continue
                key = re.split(r"[.\[]", name)[0]
                index = int(key or count) if (key or "0").isdecimal() else -1
                count += not key
                given = _keyword(call, key) if index < 0 else call.args[index] if index < len(call.args) else None
                if given is None:
                    return None
                plain = key == name and not spec and conversion in (None, "s")
                text = self.text(given, scope, depth) if plain else _UNKNOWN
                if text is None:
                    return None
                found.append(text)
        except ValueError:
            return None
        return "".join(found)

    def entries(self, node: Optional[ast.AST], scope: Optional[_Bindings]) -> list:
        """(expression, scope) of each item of the list *node* gives, through names, `+` and starred lists.

        A part of it that is not written out is one ast.Starred: any number of items.
        """
        found: list = []
        pending: list = [(node, scope, True)]
        seen: set = set()  # a list may be starred in itself, or many times over
        while pending:
            item, within, whole = pending.pop()  # whole: a list, and not an item of one
            if not whole and not isinstance(item, ast.Starred):
                found.append((item, within))
                continue
            given, owner = self.value(item if whole else item.value, within)
            if given is None or isinstance(given, ast.Constant) and given.value is None or id(given) in seen:
                continue
            if isinstance(given, (ast.List, ast.Tuple)):
                seen.add(id(given))
                pending.extend((element, owner, False) for element in reversed(given.elts))
            elif isinstance(given, ast.BinOp) and isinstance(given.op, ast.Add):
                seen.add(id(given))
                pending.extend((operand, owner, True) for operand in reversed(_operands(given)))
            else:
                found.append((ast.Starred(value=given), owner))
        return found

    def inline(self, node: Optional[ast.AST], scope: Optional[_Bindings]) -> bool:
        """Whether parameters= holds, or may hold, values written in the launch file and not only files."""
        pending, seen = [(node, scope)], set()
        while pending:
            item, within = self.value(*pending.pop())
            if item is None or id(item) in seen:
                continue
            seen.add(id(item))
            below: list = []
            if id(item) in self.changed() or isinstance(item, (ast.Dict, ast.DictComp)) or isinstance(
                    item, ast.Call) and (
                    _dotted_name(item.func) == "dict" or _launch_action_name(item, self.names) == "Parameter"):
                return True
            if isinstance(item, ast.BinOp) and isinstance(item.op, (ast.BitOr, ast.Add)):
                below = _operands(item)
            elif isinstance(item, ast.IfExp):
                below = [item.body, item.orelse]
            elif isinstance(item, ast.Starred):
                below = [item.value]
            elif isinstance(item, (ast.ListComp, ast.GeneratorExp)):
                below = [item.elt]
            elif isinstance(item, (ast.List, ast.Tuple)):
                below = item.elts
            pending.extend((inner, within) for inner in below)
        return False

    def changed(self) -> set:
        """id() of each list written in the file that other code may change: ps.append(), ps[0:0] = ..., f(ps)."""
        if self._changed is None:
            self._changed, parents = set(), _parents(self.tree)
            for name in _nodes(self.tree):
                if not isinstance(name, ast.Name):
                    continue
                use = parents.get(id(name))
                if isinstance(use, ast.Attribute):
                    changes = use.attr not in ("copy", "count", "index", "sort", "reverse")
                elif isinstance(use, ast.Subscript):
                    changes = use.value is name and not isinstance(use.ctx, ast.Load)
                else:
                    changes = isinstance(use, ast.Call) and name in use.args and _call_name(use) not in dir(builtins)
                value = self.value(name, self.scope(name))[0] if changes else None
                if isinstance(value, (ast.List, ast.ListComp, ast.BinOp)):
                    self._changed.add(id(value))
        return self._changed

    def _rule(self, first_half: str) -> list:
        """(name or namespace, node name or None for any) for the first half of a remap rule that may be one for it."""
        exact = _NODE_RULE.fullmatch(first_half)
        if exact is None and (_UNKNOWN not in first_half or not _MAY_BE_A_RULE.fullmatch(first_half)):
            return []
        if exact is not None and _UNKNOWN not in first_half:
            return [("namespace" if exact["given"] == "ns" else "name", exact["node"])]
        last = first_half.rpartition(_UNKNOWN)[2]
        return [(given, None) for given, rules in (("name", ("__node", "__name")), ("namespace", ("__ns",)))
                if any(rule.endswith(last) or last.endswith(rule) for rule in rules)]

    def argument_rules(self, node: Optional[ast.AST], scope: Optional[_Bindings], ros: bool) -> list:
        """What the arguments= (or, with *ros*, the ros_arguments=) of a node may say about its name, as _rule() does.

        Read argument by argument as rcl_parse_arguments does (arguments.c). A
        value that is not known counts only where a rule stands: a log level or
        a port is none. Outside --ros-args a bare rule works up to Lyrical.
        """
        found: list = []
        before = ""
        for item, within in self.entries(node, scope):
            if isinstance(item, ast.Starred):
                return found + [("name", None), ("namespace", None)]
            text = self.text(item, within)
            text = _UNKNOWN if text is None else text
            if ros and before in _ROS_OPTIONS:
                before = ""
                continue
            rule = ros and before in ("-r", "--remap")
            before = "" if rule else text
            if not rule and text in ("--ros-args", "--"):
                ros = text == "--ros-args"
            elif rule or ":=" in text:
                found += self._rule(text.partition(":=")[0])
        return found

    def remapping_rules(self, node: Optional[ast.AST], scope: Optional[_Bindings]) -> list:
        """The same for the remappings= of a node."""
        found: list = []
        for item, within in self.entries(node, scope):
            pair, within = self.value(item, within)
            known = isinstance(pair, (ast.List, ast.Tuple)) and len(pair.elts) == 2
            first = self.text(pair.elts[0], within) if known else None
            found += self._rule(_UNKNOWN if first is None else first)
        return found


def _operands(node: ast.BinOp) -> list:
    """The operands of a chain of one operator (`a / b / c`), left to right, read without recursion."""
    found: list = []
    item: ast.AST = node
    while isinstance(item, ast.BinOp) and isinstance(item.op, type(node.op)):
        found.append(item.right)
        item = item.left
    return [item] + found[::-1]


def _below_package(path: str, package: str) -> bool:
    """Whether an absolute path that is written out leads into *package*, installed or in a workspace.

    /etc/<package> holds the settings of a machine, not files of the package.
    """
    return f"/{package}/" in path and not path.startswith("/etc/")


def _elsewhere_path(text: Optional[str], package: str) -> bool:
    """Whether *text* is a path that starts in another package, at an absolute directory or at home."""
    if not text:
        return False
    path = _plain_path(text) + "/"
    return path.startswith(("/", "~/")) and not (
        path.startswith(f"/{_PREFIX}{package}/") or _below_package(path, package))


def _share_rules(package: Package) -> list:
    """[(directory below share/<package>, path or pattern in the package, it is a directory)] of what is installed.

    Only rules that are written out: the lists and glob() calls in the
    data_files of setup.py, and install(FILES|DIRECTORY) of CMake. A directory
    ends with a slash when only what is in it is installed.
    """
    if package.share_rules is not None:
        return package.share_rules
    rules: list = []
    if package.cmake_text is not None and package.build_type != "ament_python":
        rules += _CMakeRules(package).placed()
    tree = _parse(package.setup_text or "") if package.build_type not in ("ament_cmake", "cmake") else None
    call = _setup_call(tree) if tree is not None else None
    if tree is not None and call is not None:
        names = _setup_names(tree, call, exact=True)
        for entry in _list_items(_keyword(call, "data_files"), names):
            if isinstance(entry, (ast.Tuple, ast.List)) and len(entry.elts) == 2:
                target = _static_path(entry.elts[0], names)
                for item in _list_items(entry.elts[1], names) if target is not None else ():
                    found = isinstance(item, ast.Call) and _call_name(item) in ("glob", "iglob") and item.args
                    path = _static_path(item.args[0] if found else item, names)
                    if path is not None:
                        rules.append((target, posixpath.normpath(path), False))
    below = f"share/{package.name}/"
    package.share_rules = [(_destination(target)[len(below):], path, whole) for target, path, whole in rules
                           if (_destination(target) + "/").startswith(below)]
    return package.share_rules


def _list_items(node: Optional[ast.AST], names: dict, depth: int = 4) -> list:
    """The items of a list that is written out, through names, `+` and `*`; a call in it stands for itself."""
    if isinstance(node, ast.Name) and depth and node.id in names:
        return _list_items(names[node.id], names, depth - 1)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add) and _static_path(node, names) is None:
        return [item for part in _added(node) for item in _list_items(part, names, depth)]
    if isinstance(node, (ast.List, ast.Tuple)):
        return [item for part in node.elts for item in (
            _list_items(part.value, names, depth) if isinstance(part, ast.Starred) else [part])]
    return [node] if isinstance(node, ast.Call) else []


def _places_in_share(package: Package, relative: str) -> set:
    """Where below share/<package> the build file installs the file *relative* of the package."""
    places = set()
    for target, path, whole in _share_rules(package):
        if whole:
            directory = posixpath.normpath(path)
            start = "" if directory == "." else directory + "/"
            if relative.startswith(start):
                name = "" if path.endswith("/") or not start else posixpath.basename(directory)
                places.add(posixpath.join(target, name, relative[len(start):]))
        elif fnmatch.fnmatchcase(relative, path) and ("**" in path or relative.count("/") == path.count("/")):
            places.add(posixpath.join(target, posixpath.basename(relative)))
    return places


def _is_file_of(text: str, package: Package, file: Path) -> bool:
    """Whether the path *text* is the *file* of *package*, as far as it is written out.

    A path that starts at a place that is not known, or a relative one, is that
    file when every directory written in it is one the file has.
    """
    relative = file.relative_to(package.root).as_posix()
    path = _plain_path(text)
    if path == file.as_posix():
        return True
    if not path.startswith("/"):
        path = _UNKNOWN + "/" + re.sub(r"^(?:\.\./)+", "", path)
    parts = path.split(_UNKNOWN)
    installed = f"{_LaunchText.share(package.name)}/{relative}"
    end = f"/{package.name}/{relative}" if "/" in relative else f"/share/{package.name}/{relative}"
    if parts[-1].endswith(end) and (not parts[0] or _below_package(path, package.name)):
        return True
    if len(parts) == 1:
        # install(DIRECTORY bringup/config DESTINATION share/...) keeps the last name of a directory only.
        below = path.removeprefix(_LaunchText.share(package.name) + "/")
        return path == installed or below != path and (
            "/" in below and relative.endswith("/" + below) or below in _places_in_share(package, relative))
    if not installed.startswith(parts[0]) or not installed.endswith(parts[-1]):
        return False
    at, last = len(parts[0]), len(installed) - len(parts[-1])
    for part in parts[1:-1]:
        at = installed.find(part, at, last) + len(part)
        if at < len(part):
            return False
    return at <= last


# A rule for the name or the namespace of a node: an argument (__ns:=/r1), or the first half of a remapping.
_NAME_RULE = re.compile(r"(?:^|[\s:])__(?:ns|node|name)(?::=|$)")


def _may_rename(arguments: Optional[ast.AST]) -> bool:
    """Whether the arguments= or ros_arguments= of a node hold, or may hold, a rule for its name or namespace."""
    if arguments is None or isinstance(arguments, ast.Constant) and arguments.value is None:
        return False
    texts = [_text(item) for item in arguments.elts] if isinstance(arguments, (ast.List, ast.Tuple)) else [None]
    return any(text is None or _NAME_RULE.search(text) is not None for text in texts)


def _pushed_namespaces(trees: list) -> Optional[frozenset]:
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
            pushed.append(tuple(token for token in text.split("/") if token))
    return frozenset(pushed)


def _set_remap_rules(readers: list) -> list:
    """What SetRemap() in the launch files says about the name or the namespace of nodes, as _LaunchText reads it."""
    found = []
    for reader in readers:
        for call in _nodes(reader.tree):
            if isinstance(call, ast.Call) and _launch_action_name(call, reader.names) == "SetRemap":
                origin = None if _opaque(call) else reader.text(_argument(call, 0, "src"), reader.scope(call))
                found += reader._rule(_UNKNOWN if origin is None else origin)
    return found


def launch_nodes(package: Package) -> list:
    """Every Node(...) action written in the package's launch files."""
    nodes = []
    trees = [(path, tree) for path, tree in ((path, _source_tree(path)[1]) for path in launch_files(package))
             if tree is not None]
    pushed = _pushed_namespaces([tree for _path, tree in trees])
    readers = [_LaunchText(package, path, tree) for path, tree in trees]
    for_all = _set_remap_rules(readers)
    for (path, tree), reader in zip(trees, readers):
        launch_names = reader.names
        for call in _nodes(tree):
            action = _launch_action_name(call, launch_names) if isinstance(call, ast.Call) else ""
            if action not in ("Node", "LifecycleNode") or _opaque(call):
                continue
            name = _keyword(call, "name")
            namespace = _keyword(call, "namespace")
            if isinstance(namespace, ast.Constant) and namespace.value is None:
                namespace = None  # launch_ros takes None for no namespace, as if the argument were not given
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
            scope = reader.scope(call)
            entries = reader.entries(parameters, scope)
            first = (reader.argument_rules(_keyword(call, "arguments"), scope, False)
                     + reader.argument_rules(_keyword(call, "ros_arguments"), scope, True))
            last = for_all + reader.remapping_rules(remappings, scope)
            nodes.append(LaunchNode(
                file=path, line=call.lineno,
                package=_text(_keyword(call, "package") or ast.Constant(None)),
                executable=_text(_keyword(call, "executable") or ast.Constant(None)),
                name=_text(name) if name is not None else None,
                name_given=name is not None,
                namespace=_text(namespace) if namespace is not None else None,
                parameters=[(reader.value(entry, within)[0], reader.text(entry, within)) for entry, within in entries],
                remappings=pairs, lifecycle_action=action == "LifecycleNode", names=launch_names, pushed=pushed,
                name_open=before or name is None and after,
                namespace_open=before or namespace is None and after,
                inline=reader.inline(parameters, scope),
                name_rules=tuple(node for given, node in first + last * (name is None) if given == "name"),
                namespace_rules=tuple(
                    node for given, node in first + last * (namespace is None) if given == "namespace")))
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
    if package.setup_text is None:
        # ament_python_install_package() copies the whole directory; without a build file the code runs where it lies.
        return True if package.cmake_text is None or any(
            command == "ament_python_install_package" for command, _given in _cmake_commands(package.cmake_text) or ()
        ) else None
    tree = _parse(package.setup_text)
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


# One token of a CMake file (cmake-language(7)): a comment, an argument or a parenthesis.
_CMAKE_TOKEN = re.compile(r"""
    \s+ | (?P<open>\() | (?P<close>\)) | \#\[(?P<comment>=*)\[ | \#[^\n]* | \[(?P<bracket>=*)\[
    | "(?P<quoted>[^"\\]*(?:\\.[^"\\]*)*)" | (?P<word>(?:\\.|[^\s()#"\\]|"(?:\\.|[^\s()#"\\]|[ \t])*")+)
    """, re.VERBOSE | re.DOTALL)
# Commands whose arguments install no directory and name none for a later install().
_CMAKE_NO_RULE = re.compile(
    r"message|option|project|include|cmake_minimum_required|cmake_policy|find_package|enable_testing|enable_language"
    r"|add_(?:executable|library|test|launch_test|dependencies|definitions|compile_options|compile_definitions"
    r"|link_options)|(?:include|link)_directories|link_libraries|target_(?:sources|link_libraries|link_directories"
    r"|link_options|include_directories|compile_definitions|compile_options|compile_features|precompile_headers)"
    r"|ament_(?:package|auto_add_\w+|target_dependencies|export_\w+|add_\w*(?:test|gmock)\w*)|rosidl_\w+"
    r"|rclcpp_components_\w+")
_CMAKE_VARIABLE = re.compile(r"\$\{([\w.+/-]+)\}")
_CMAKE_SOURCE_DIRS = re.compile(r"\$\{(CMAKE_CURRENT_LIST|\w+_SOURCE)_DIR\}")
_CMAKE_INCLUDE_DIR = re.compile(r"(?:include|\$\{CMAKE_INSTALL_INCLUDEDIR\})(?:/|\Z)")
_CMAKE_CONTROL = {"if", "elseif", "else", "endif", "while", "endwhile", "endforeach", "endfunction", "endmacro",
                  "return", "unset", "mark_as_advanced", "add_custom_command", "add_custom_target", "set_property",
                  "set_target_properties"}
# What list() does to a variable without adding to it.
_CMAKE_LIST_CHANGES = {"REMOVE_ITEM", "REMOVE_AT", "REMOVE_DUPLICATES", "FILTER", "SORT", "REVERSE"}
# The words that end the list of files or directories in install().
_CMAKE_INSTALL_OPTIONS = {
    "DESTINATION", "TYPE", "PERMISSIONS", "FILE_PERMISSIONS", "DIRECTORY_PERMISSIONS", "USE_SOURCE_PERMISSIONS",
    "CONFIGURATIONS", "COMPONENT", "RENAME", "OPTIONAL", "EXCLUDE_FROM_ALL", "FILES_MATCHING", "PATTERN", "REGEX",
    "MESSAGE_NEVER"}
# How many files, and how many values of variables, are read for the rules of one package.
CMAKE_FILES, CMAKE_VALUES = 64, 20000


def _cmake_commands(text: str) -> Optional[list]:
    """[(command in lower case, its arguments)] of a CMake file; None when a quote, bracket or parenthesis is open."""
    commands: list = []
    name: Optional[str] = None
    arguments: list = []
    depth = at = 0
    while at < len(text):
        token = _CMAKE_TOKEN.match(text, at)
        if token is None:
            return None
        at, kind = token.end(), token.lastgroup
        if kind is None:
            continue
        value = token.group(kind)
        if kind in ("comment", "bracket"):
            close = f"]{value}]"
            end = text.find(close, at)
            if end < 0:
                return None
            value, at = text[at:end], end + len(close)
            if kind == "comment":
                continue
        if not depth:
            if kind == "word" and name is None:
                name = value.lower()
            elif kind == "open" and name is not None:
                depth = 1
            else:
                return None
        elif kind in ("open", "close"):
            depth += 1 if kind == "open" else -1
            if not depth:
                commands.append((name, arguments))
                name, arguments = None, []
        else:
            arguments.append(value)
    return None if depth else commands


class _CMakeRules:
    """What the CMake files of a package say about the directories they install.

    *text* holds the arguments of every command that may install a directory
    or carry its name to one that does; a comment and the commands in
    _CMAKE_NO_RULE are left out. *places* are the first directories of what
    install() is given, read through the variables of the files, as patterns:
    "*" for the whole source directory and for a value that is computed. The
    files that include(), add_subdirectory() and install(SCRIPT) name in the
    package are read too; *whole* is False when one of them could not be.
    *python* are the calls that install Python modules (see _OwnModules). A
    path from the package starts with a NUL here.
    """

    def __init__(self, package: Package):
        self.package = package
        self.words: list = []
        self.places: set = set()
        self.values: dict = {}  # variable -> {a text it may hold: None}
        self.functions: dict = {}  # function or macro -> what its calls are given
        self.parameters: set = set()
        self.prefixes: tuple = ()  # of cmake_parse_arguments()
        self.installed: list = []  # (directory of the CMake file, path)
        self.shares: list = []  # (DESTINATION, path, it is a directory, directory of the CMake file)
        self.configured: list = []  # the arguments of configure_file()
        self.python: list = []  # (command, its arguments, directory they start from)
        self.seen: set = set()
        self.steps = 0
        self.whole = True
        self.read("CMakeLists.txt", "")
        self.whole = self.whole and "*" not in self.places
        for base, path in self.installed:
            self.places |= self.first(path, base)
        if any("_BINARY_DIR}" in path for _base, path in self.installed):
            self.words += self.configured  # what it writes may be installed from the build directory
        self.text = "\n".join(self.words)

    def read(self, file: str, base: str, optional: bool = False) -> None:
        """Read *file* (from the package) as a file CMake runs in the source directory *base*."""
        if (file, base) in self.seen:
            return
        self.seen.add((file, base))
        path = self.package.root / file
        text = self.package.cmake_text if file == "CMakeLists.txt" else (
            _read(path) if len(self.seen) <= CMAKE_FILES and not _expired(_deadline()) and _is_file(path) else None)
        if text is None:
            if not optional or _is_file(path):
                self.places.add("*")
            return
        commands = _cmake_commands(text)
        if commands is None:
            self.words.append(text)
            self.whole = False
            return
        folders = {"CMAKE_CURRENT_SOURCE": "\0" + base, "CMAKE_CURRENT_LIST": "\0" + posixpath.dirname(file),
                   "CMAKE_SOURCE": "\0", "PROJECT_SOURCE": "\0"}
        for name, arguments in commands:
            if name == "project" and arguments:
                folders.setdefault(f"{arguments[0]}_SOURCE", "\0" + base)
            given = [_CMAKE_SOURCE_DIRS.sub(lambda found: folders.get(found[1], found[0]), argument)
                     for argument in arguments]
            if name in ("ament_python_install_package", "ament_python_install_module") and given:
                self.python.append((name, given, posixpath.dirname(file)))
            self.command(name, given, base)

    def command(self, name: str, given: list, base: str) -> None:
        kind = given[0].upper() if given else ""
        if name in ("include", "add_subdirectory") and given:
            self.follow(name, given, base)
        elif name == "install":
            self.install(kind, given, base)
            return
        elif name == "project" and given:
            self.keep("PROJECT_NAME", given[:1])
            self.keep("CMAKE_PROJECT_NAME", given[:1])
        elif name == "configure_file":
            self.configured += given
            return
        elif name in ("function", "macro") and given:
            self.functions.setdefault(given[0].lower(), [])
            self.parameters.update(given[1:])
        elif name in ("set", "foreach") and given:
            self.keep(given[0], self.items(given[1:]))
        elif name == "list" and kind in ("APPEND", "PREPEND", "INSERT"):
            self.keep(given[1] if len(given) > 1 else "", given[2:])
        elif name == "file" and kind in ("GLOB", "GLOB_RECURSE") and len(given) > 1:
            self.keep(given[1], self.globbed(given[2:], base, kind == "GLOB_RECURSE"))
        elif name == "cmake_parse_arguments" and given:
            self.prefixes += (given[2 if kind == "PARSE_ARGV" and len(given) > 2 else 0] + "_",)
        elif not _CMAKE_NO_RULE.fullmatch(name) and name not in _CMAKE_CONTROL and not (
                name == "list" and kind in _CMAKE_LIST_CHANGES):
            if name in self.functions:
                self.functions[name] += given
            for argument in given:  # an argument may be the variable a command puts its result in
                self.keep(argument, ["\0*"])
        if not _CMAKE_NO_RULE.fullmatch(name):
            self.words += given

    def keep(self, variable: str, values: list) -> None:
        self.values.setdefault(variable, {}).update(dict.fromkeys(values))

    @staticmethod
    def items(given: list) -> list:
        """What set() and foreach() give their variable."""
        if given[:1] == ["IN"]:
            lists, items = False, []
            for argument in given[1:]:
                if argument in ("LISTS", "ITEMS", "ZIP_LISTS"):
                    lists = argument != "ITEMS"
                else:
                    items.append("${%s}" % argument if lists else argument)
            return items
        return given[:given.index("CACHE")] if "CACHE" in given else [item for item in given if item != "PARENT_SCOPE"]

    @staticmethod
    def globbed(given: list, base: str, recursive: bool) -> list:
        """The paths file(GLOB) may give, as patterns."""
        patterns = [item for item in given if item != "CONFIGURE_DEPENDS"]
        relative = None
        for option in ("LIST_DIRECTORIES", "RELATIVE"):
            if option in patterns:
                at = patterns.index(option)
                relative = patterns[at + 1:at + 2] if option == "RELATIVE" else None
                del patterns[at:at + 2]
        if relative is not None and relative[0:1] not in (["\0" + base], ["\0" + base + "/"]):
            return ["*"]  # paths from another directory
        full = [item if item.startswith(("\0", "/", "$")) else f"\0{base}/{item}" for item in patterns]
        return [item.rpartition("/")[0] + "/*" if recursive else item for item in full]

    def install(self, kind: str, given: list, base: str) -> None:
        if kind in ("TARGETS", "EXPORT", "IMPORTED_RUNTIME_ARTIFACTS", "RUNTIME_DEPENDENCY_SET"):
            return  # what was built
        if kind in ("SCRIPT", "CODE"):
            for option, value in zip(given, given[1:]):
                if option == "SCRIPT":
                    self.follow(option, [value], base)
        elif kind in ("FILES", "PROGRAMS", "DIRECTORY"):
            targets = [value for option, value in zip(given, given[1:]) if option == "DESTINATION"]
            if targets and all(_CMAKE_INCLUDE_DIR.match(target) for target in targets):
                return  # headers: nothing a launch file looks for
            end = next((at for at, item in enumerate(given) if item in _CMAKE_INSTALL_OPTIONS), len(given))
            self.installed += [(base, item) for item in given[1:end]]
            if kind != "PROGRAMS" and "RENAME" not in given:
                self.shares += [(target, item, kind == "DIRECTORY", base)
                                for target in targets for item in given[1:end]]
            if not any(target.startswith("share/") for target in targets):
                self.python.append((kind, given[1:end], base))
        self.words += given

    def follow(self, name: str, given: list, base: str) -> None:
        """Read the file a command names. One that is not known, or not in the package, leaves the rules open."""
        optional = "OPTIONAL" in given
        for text in self.expand(given[0]):
            if name == "include" and "/" not in text and not text.endswith(".cmake"):
                # A module: one of the package's own (CMAKE_MODULE_PATH), else CMake's or another package's.
                for path in self.package.files:
                    if path.name == f"{text}.cmake":
                        self.read(path.relative_to(self.package.root).as_posix(), base)
                continue
            if text.startswith("$"):
                continue  # below the directory of another package
            path = self.place(text, base)
            if path is None or path.startswith("..") or "*" in path:
                self.places.add("*")
            elif name == "add_subdirectory":
                self.read(posixpath.join(path, "CMakeLists.txt"), "" if path == "." else path)
            else:
                self.read(path, base, optional)

    @staticmethod
    def place(text: str, base: str) -> Optional[str]:
        """The path *text* names, from the package; None for one that does not start in the source tree."""
        if text.startswith("\0"):
            return posixpath.normpath(text.replace("\0", "").lstrip("/") or ".")
        if text.startswith(("/", "$", "~")):
            return None
        return posixpath.normpath(posixpath.join(base, text.replace("\0", "")))

    def expand(self, text: str) -> list:
        """The texts *text* may stand for: a variable no file of the package sets is left as it is."""
        found: list = []
        pending: list = [(text, frozenset())]
        while pending:
            text, used = pending.pop()
            if self.steps > CMAKE_VALUES or len(text) > 4096:  # longer than a path can be
                return ["\0*"]
            for variable in _CMAKE_VARIABLE.finditer(text):
                name = variable.group(1)
                values = None if name in used else self.held(name)
                if values is not None:
                    self.steps += len(values) + 1
                    pending += [(text[:variable.start()] + value + text[variable.end():], used | {name})
                                for value in values]
                    break
            else:
                found += text.split(";")
        return found

    def held(self, name: str):
        """The texts a variable may hold, or None when no file of the package sets it."""
        if name in self.parameters or name.startswith(("ARGN", "ARGV")) or (
                self.prefixes and name.startswith(self.prefixes)):
            return [value for given in self.functions.values() for value in given]
        return self.values.get(name)

    def placed(self) -> list:
        """[(destination, path or pattern in the package, it is a directory)] of install(FILES|DIRECTORY)."""
        found = []
        for target, item, whole, base in self.shares:
            targets = self.expand(target)
            for text in self.expand(item) if any(one.startswith("share/") for one in targets) else ():
                path = self.place(text, base) if text else None
                if path is not None:
                    found += [(one, path + "/" * (whole and text.endswith("/")), whole) for one in targets]
        return found

    def first(self, text: str, base: str) -> set:
        """The first directories of the paths install() is given."""
        places = {self.place(item, base) for item in self.expand(text) if item}
        return {"*" if place == "." else place.split("/")[0] for place in places if place is not None}


def _needed_file(package: Package, directory: str, members: list, needing: list) -> str:
    """The file of *directory* that the launch files need: one they are, or name, else the first file in it."""
    launched = {path for path, _texts in needing}
    texts = {text.strip("'\"/") for _path, found in needing for text in found}

    def named(path: Path) -> int:
        if directory == "launch":
            return path in launched
        parts = path.relative_to(package.root).parts
        size = next((size for size in range(len(parts), 0, -1) if "/".join(parts[-size:]) in texts), 0)
        return 2 * size + all(part in texts for part in parts[1:-1]) if size else 0

    return max(members, key=named).relative_to(package.root).as_posix()


def _mentions(directory: str, texts) -> bool:
    """Whether one of the string constants *texts* is *directory* or a path in it, alone or quoted in a text."""
    return any(re.search(r"""(?:\A|['"])%s(?:['"/]|\Z)""" % directory, text) for text in texts)


def _own_constants(package: Package, path: Path, tree: ast.AST, directories: list) -> tuple:
    """The string constants of a launch file, without those of a path that starts outside of the package.

    The paths are read only for a file that names one of *directories*.
    """
    if not any(_mentions(directory, _constants(tree)) for directory in directories):
        return _constants(tree)
    reader = _LaunchText(package, path, tree)
    out: set = set()  # the ids of the constants in such paths
    named: dict = {}  # id of the constant a name is bound to -> how often such a path uses the name
    pending: list = [tree]
    while pending:
        node = pending.pop()
        chain = isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Div))
        path_like = chain or isinstance(node, (ast.JoinedStr, ast.BinOp)) or (
            isinstance(node, ast.Call) and _path_builder(node, reader.names, package) != "")
        if isinstance(node, (ast.List, ast.Tuple)):
            # [FindPackageShare('other'), '/config/a.yaml'] is one path; a list of paths is not.
            path_like = len(node.elts) > 1 and (_text(node.elts[1]) or "").startswith("/") and None not in map(
                _text, node.elts[1:])
        if path_like and _elsewhere_path(reader.text(node, reader.scope(node)), package.name):
            for item in ast.walk(node):
                out.add(id(item))
                value = reader.value(item, reader.scope(item))[0] if isinstance(item, ast.Name) else None
                if value is not None and _text(value) is not None:
                    named[id(value)] = named.get(id(value), 0) + 1
            continue
        pending.extend(_operands(node) if chain else ast.iter_child_nodes(node))
    for item in _nodes(tree) if named else ():
        if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Load) and id(item) not in out:
            named.pop(id(reader.value(item, reader.scope(item))[0]), None)  # the package's own paths may use it too
    return tuple(node.value for node in _constant_nodes(tree) if id(node) not in out and id(node) not in named)


def _installer_rules(package: Package) -> Optional[tuple]:
    """(build files, text, places) of what installs the package (see _setup_rules, _CMakeRules); None: not judged."""
    python = package.build_type == "ament_python" or (package.build_type is None and package.cmake_text is None)
    cmake = package.build_type in ("ament_cmake", "cmake") or (
        package.build_type is None and package.setup_text is None)
    if not python and cmake and package.cmake_text is not None:
        rules = _CMakeRules(package)
        return ["CMakeLists.txt"], rules.text, rules.places
    if not python or package.setup_text is None:
        return None
    files = ["setup.py"]
    text, places = _setup_rules(package.setup_text)
    (config_read, config), (project_read, project) = _setup_cfg(package), _pyproject(package)
    data = _toml_table(project, "tool", "setuptools", "data-files") if project is not None else {}
    if not (config_read and project_read) or data is None:
        return None  # a setup file that cannot be read may install it
    if config is not None:
        files.append("setup.cfg")
        try:
            listed = config.items("options.data_files") if config.has_section("options.data_files") else []
        except configparser.InterpolationError:
            return None  # setuptools stops at it too
        text += "".join(f"\n{key} {value}" for key, value in listed)
        places |= {_destination(item).split("/")[0] for _key, value in listed for item in _cfg_list(value)}
    if project is not None:
        files.append("pyproject.toml")
        text += "\n" + json.dumps(data, default=str)  # a TOML date or time as text
        places |= {_destination(str(item)).split("/")[0] for value in data.values() if isinstance(value, list)
                   for item in value}
    return files, text, places


def check_install_rules(package: Package) -> list:
    """A directory a launch file needs is never installed.

    What installs it is the build tool <build_type> names (colcon-ros): setup.py
    with setup.cfg and pyproject.toml for ament_python, CMakeLists.txt for
    ament_cmake and cmake. Without a build_type the one build file present decides;
    with both present, or another build type, nothing is judged.
    """
    rules = _installer_rules(package)
    if rules is None:
        return []
    files, text, places = rules
    says = f"{files[0]} has" if len(files) == 1 else f"{', '.join(files[:-1])} and {files[-1]} have"
    named = {directory for place in places if place in RESOURCE_DIRS or set(place) & set("*?[")
             for directory in RESOURCE_DIRS if fnmatch.fnmatchcase(directory, place)}
    missing = []  # (directory, the files in it)
    for directory in RESOURCE_DIRS:
        prefix = str(package.root / directory) + os.sep
        members = [path for path in package.files if str(path).startswith(prefix)]
        if members and directory not in named and not re.search(r"\b%s\b" % directory, text):
            missing.append((directory, members))
    asked = [directory for directory, _members in missing if directory != "launch"]
    launched = []  # the string constants of each launch file; the whole text of one that does not parse
    for path in launch_files(package) if missing else ():
        source = _read(path) or ""
        tree = _parse(source)
        launched.append((path, _own_constants(package, path, tree, asked) if tree is not None else (source,)))
    issues = []
    for directory, members in missing:
        needing = launched if directory == "launch" else [
            item for item in launched if _mentions(directory, item[1])]
        if not needing:
            continue
        example = _needed_file(package, directory, members, needing)
        issues.append(_issue(
            package, package.root / files[0], 1, "warning", "install-rules",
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
    def moves(name: Optional[str], place: Optional[str]) -> bool:
        return name is None or place is None or posixpath.normpath(place) != (name.replace(".", "/") or ".")

    tree = _parse(package.setup_text or "")
    call = _setup_call(tree) if tree is not None else None
    given = _keyword(call, "package_dir") if call is not None else None
    if tree is not None and given is not None:
        names = _assignments(tree)
        given = names.get(given.id, given) if isinstance(given, ast.Name) else given
        if not isinstance(given, ast.Dict) or any(
                key is None or moves(_static_path(key, names), _static_path(value, names))
                for key, value in zip(given.keys, given.values)):
            return True
    _readable, config = _setup_cfg(package)
    if config is not None:
        pairs = [item.partition("=")[::2] for item in _cfg_list(_cfg_option(config, "options", "package_dir") or "")]
        where = _cfg_option(config, "options.packages.find", "where")
        if any(moves(name.strip(), place.strip()) for name, place in pairs) or where and moves("", where.strip()):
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


class _Sections:
    """The node sections of one parameter file, looked up for every node that is given the file."""

    def __init__(self, values: dict):
        self.values = values  # section -> {parameter: line}
        # A substitution in a section name is resolved when the launch runs.
        self.decided = bool(self.values) and not any("$(" in key for key in self.values)
        # The last token of a section stands for the last of the node's path,
        # which is its name: last token -> [(place in the file, section)].
        self._by_last: dict = {}
        for place, key in enumerate(self.values):
            last = key.rstrip("/").rpartition("/")[2]
            self._by_last.setdefault("*" if last == "**" else last, []).append((place, key))

    def matching(self, name: str, namespace: Optional[str]) -> list:
        """The sections that can apply to the node, in the order of the file."""
        places = self._by_last.get(name, []) + (self._by_last.get("*", []) if name != "*" else [])
        return [key for _place, key in sorted(places) if _section_matches(key, name, namespace)]

    @functools.cached_property
    def listed(self) -> str:
        return ", ".join(sorted(self.values))


# A name or a namespace that no section spells: only `*` and `**` stand for it.
_ANY_NAME = "\0"


def _program_rules(package: Package, program: Optional["_Program"]) -> tuple:
    """(whether the program ignores the arguments of the launch file, what its cli_args= say about the name)."""
    if program is None:
        return False, []
    rules: list = []
    for path, _source, tree in program.files:
        calls = [call for call in program.constructors
                 if id(call) in _parents(tree) and _keyword(call, "cli_args") is not None]
        if calls:
            reader = _LaunchText(package, path, tree)
            for call in calls:
                rules += reader.argument_rules(_keyword(call, "cli_args"), reader.scope(call), False)
    return _own_arguments(program), rules


def check_parameter_files(package: Package, nodes: list) -> tuple:
    """A parameter file must have a section for the node it is given to."""
    issues, skipped = [], []
    by_name: dict = {}
    for path in package.files:
        if path.suffix in (".yaml", ".yml"):
            by_name.setdefault(path.name, []).append(path)
    loaded: dict = {}  # path -> _Sections, or None for a file that holds none
    declared_by: dict = {}  # entry module -> _Declared
    names: dict = {}  # entry module -> the name its node gives itself
    own_rules: dict = {}  # entry module -> _program_rules()
    for node in nodes:
        source_path = node_source(package, node)
        if source_path not in names:
            _source, tree = _source_tree(source_path)
            names[source_path] = _own_name(package, source_path, tree) if (
                source_path is not None and tree is not None) else None
        own = names[source_path]
        name = node.name if node.name_given else own
        if name is None:
            continue
        if node.inline:
            # The node is also configured inline. A shared file with no
            # section for it is then a normal arrangement, not an oversight.
            continue
        for element, text in node.parameters:
            basename = os.path.basename(text or "")
            candidates = by_name.get(basename, []) if basename.endswith((".yaml", ".yml")) else []
            if len(candidates) != 1 or not _is_file_of(text, package, candidates[0]):
                continue
            path = candidates[0]
            if not HAS_YAML:
                skipped.append("parameter files: PyYAML is not installed")
                continue
            if path not in loaded:
                values = _parameter_file(path)
                loaded[path] = _Sections(values) if values is not None else None
            sections = loaded[path]
            if sections is None or not sections.decided:
                continue
            program = _node_program(package, source_path)
            if source_path not in own_rules:
                own_rules[source_path] = _program_rules(package, program)
            ignores_launch, rules = own_rules[source_path]
            if ignores_launch:
                continue  # the program does not see the file
            # rcl compares the node name of a rule for the name with the one the constructor gives, and that
            # of a rule for the namespace with the name the node has then (rcl_node_init in node.c).
            renamed = [rule for given, rule in rules if given == "name"] + list(node.name_rules)
            name_open = any(rule is None or own is None or rule == own for rule in renamed)
            moved = [rule for given, rule in rules if given == "namespace"] + list(node.namespace_rules)
            namespace_open = any(rule is None or name_open or rule == name for rule in moved)
            called = _ANY_NAME if name_open else name
            namespace = None if namespace_open else node.namespace
            matching = sections.matching(called, namespace)
            if not matching:
                if name_open:
                    continue
                argument = _configuration(element, node.names)
                origin = f" (the default of the launch argument '{argument}')" if argument else ""
                issues.append(_issue(
                    package, node.file, node.line, "warning", "parameter-section",
                    f"node '{name}' is given {path.relative_to(package.root)}{origin}, which has no "
                    f"section for that name (sections: {sections.listed}); the file sets no "
                    "parameter of this node."))
                continue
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
            # held against this node. With a namespace that is not known, only a
            # section for every namespace is one that applies.
            for key in matching:
                if not _section_matches(key, called, namespace, 0) or namespace_open and not _section_matches(
                        key, called, _ANY_NAME, 0):
                    continue
                values = sections.values[key]
                for param in sorted(param for param in values if not declared.holds(param)):
                    issues.append(_issue(
                        package, path, values[param], "warning", "parameter-name",
                        f"section '{key}' sets '{param}', which {readers}: "
                        f"{declared.listed}); the value is ignored."))
    return issues, sorted(set(skipped))


def _parameter_file(path: Path) -> Optional[dict]:
    """The sections of a parameter file as rcl reads it (source_encoding.parameter_sections), else None.

    rcl_yaml_param_parser takes a key as the scalar it is written as and has
    no timestamp type (parse.c parse_key and get_value): `on:` is the key
    'on' and an unquoted 2026-02-30 is a string, not a date PyYAML fails to
    build. A file that is not YAML, or holds a value that cannot be built
    (an explicit tag such as `!!bool maybe`), is recorded as unread.
    """
    text = _read(path)
    if text is None:
        return None
    sections, failure = source_encoding.parameter_sections(text)
    if failure is not None:
        _unread(path, "YAML that does not parse" if failure.syntax else str(failure))
    return sections


def _covered(pattern, path: list) -> Iterator[set]:
    """How many tokens of *path* the pattern may stand for, after each of its tokens; it ends where none is left.

    Read token by token with every length it may have covered so far, so that
    a name with many `**`, or a very long one, takes no more than their product.
    """
    covered = {0}
    for head in pattern:
        if head == "**":
            covered = set(range(min(covered), len(path) + 1))
        else:
            covered = {count + 1 for count in covered
                       if count < len(path) and (head == "*" or path[count] in (None, head))}
        yield covered
        if not covered:
            return


def _tokens_match(pattern: list, path: list) -> bool:
    """A parameter file node name against a node path: `*` is one token, `**` any number, None one not known."""
    covered = {0}
    for covered in _covered(pattern, path):
        pass
    return len(path) in covered


def _section_matches(key: str, name: str, namespace: Optional[str] = None,
                     pushed: Optional[int] = None) -> bool:
    """Whether the section *key* can apply to the node *name* in *namespace*.

    A section applies to a node whose fully qualified name it matches: `demo`
    is `/demo` and does not apply to `/robot1/demo`. A namespace written with a
    leading slash is the whole namespace. A relative one, or none, may be
    preceded by namespaces pushed around the node, which a launch file does
    not show at the node: *pushed* is how many such tokens to assume, and None
    any number. What the launch files of the package push (LaunchNode.pushed)
    is not used: a launch file that includes this one may push more.
    """
    pattern = [token for token in key.split("/") if token]
    tail = [token for token in (namespace or "").split("/") if token] + [name]
    if (namespace or "").startswith("/"):
        return _tokens_match(pattern, tail)
    if pushed is not None:
        return _tokens_match(pattern, [None] * pushed + tail)
    # Read from the end: whatever is left of the pattern in front stands for some namespace.
    return any(len(tail) in covered for covered in _covered(reversed(pattern), tail[::-1]))


def _is_test(path: Path) -> bool:
    """A test module or anything under a test directory."""
    name = path.name.rpartition(":")[0] or path.name
    return bool({"test", "tests"} & set(path.parts)) or name.startswith("test") or name.endswith(
        "_test.py")


def _entry_files(package: Package) -> frozenset:
    """The modules that the console scripts of the package run: installed programs, whatever their names say."""
    return frozenset(_module_file(package, target[0]) for target in (package.console_scripts or {}).values() if target)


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


def _bound_by(node: ast.AST) -> set:
    """The names the import, def or class *node* binds."""
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return {(alias.asname or alias.name).split(".")[0] for alias in node.names}
    return {node.name} if isinstance(node, _FUNCTIONS + (ast.ClassDef,)) else set()


def _given(nodes: list) -> list:
    """[(target, value)] of the assignments among *nodes*, item by item where both sides of one are written out."""
    pairs: list = []
    for node in nodes:
        if isinstance(node, ast.Assign):
            pairs += [(target, node.value) for target in node.targets]
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            pairs.append((node.target, node.value))
    found: list = []
    while pairs:
        target, value = pairs.pop()
        if isinstance(target, (ast.Tuple, ast.List)):
            values = value.elts if isinstance(value, (ast.Tuple, ast.List)) else []
            exact = len(values) == len(target.elts) and not any(
                isinstance(item, ast.Starred) for item in target.elts + values)
            pairs += zip(target.elts, values if exact else [value] * len(target.elts))
        else:
            found.append((target, value))
    return found


@functools.lru_cache(maxsize=1024)
def _tested(tree: ast.AST) -> set:
    """The names *tree* tests by themselves in a condition, as in `if HAVE and not self.off:`."""
    found: set = set()
    pending = [node.test for node in _nodes(tree) if isinstance(node, (ast.If, ast.IfExp, ast.While))]
    while pending:
        test = pending.pop()
        if isinstance(test, ast.BoolOp):
            pending += test.values
        elif isinstance(test, ast.UnaryOp):
            pending.append(test.operand)
        else:
            found.add(_dotted_name(test))
    return found


def _handled(handler: ast.ExceptHandler, tried: list, tested: set) -> tuple:
    """(what an except branch does with a failed import, the names it gives a value), *tried* being what may fail.

    'raise' when it raises again, 'exit' when it raises something else or
    ends the process, 'fallback' when it sets a flag or leaves the function or
    loop (the feature is turned off), 'none' when it only passes, logs, or
    gives values. A flag is a name set to None, True or False, one the `try`
    gives a value too, or one in *tested* (see _tested). A name the `try`
    imports is none, as it says nothing of the others, and neither is a module
    it imports from.
    """
    nodes, tried = _statements(handler.body), _statements(tried)
    for node in nodes:
        if isinstance(node, ast.Raise) and node.exc is not None:
            return "exit", set()
        if isinstance(node, ast.Call) and _call_name(node) in _EXITS:
            return "exit", set()
    if any(isinstance(node, ast.Raise) for node in nodes):
        return "raise", set()
    if any(isinstance(node, (ast.Return, ast.Continue, ast.Break)) for node in nodes):
        return "fallback", set()
    imports = [node for node in tried if isinstance(node, (ast.Import, ast.ImportFrom))]
    imported = set().union(*map(_bound_by, imports), (
        name.split(".")[0] for node in imports for names in _imported(node) for name in names))
    flags = ({_dotted_name(target) for target, _value in _given(tried)} | tested - imported) - {None}
    flags = flags.union(*(_bound_by(node) for node in tried if node not in imports))
    replaced = set().union(*map(_bound_by, nodes))
    for target, value in _given(nodes):
        root = target
        while isinstance(root, (ast.Attribute, ast.Subscript, ast.Starred)):
            root = root.value
        name = root.id if isinstance(root, ast.Name) else None
        if _dotted_name(target) in flags or name not in imported and isinstance(value, ast.Constant) and (
                value.value is None or isinstance(value.value, bool)):
            return "fallback", set()
        if root is target:
            replaced.add(name)
    return "fallback" if flags & replaced else "none", replaced


def _name_owner(tree: ast.AST, node: ast.AST, name: str) -> Optional[_Bindings]:
    """The scope the statement *node*, or an expression in it, reads or binds *name* in; None as _resolve gives it."""
    parents = _parents(tree)
    while id(node) in parents and not isinstance(node, _FUNCTIONS + (ast.ClassDef,)):
        node = parents[id(node)]
    return _resolve(_scope_bindings(tree)[id(node)], name)


@functools.lru_cache(maxsize=1024)
def _written_bindings(tree: ast.AST) -> dict:
    """(scope, name) -> what each import, `name = value`, bare annotation and `del` gives the name there.

    That is the name an import takes, an expression, or None for no value.
    """
    found: dict = {}
    for node in _nodes(tree):
        given: list = []
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            given = [(alias.asname or alias.name.split(".")[0], alias.name) for alias in node.names]
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.Delete)):
            targets = [node.target] if isinstance(node, ast.AnnAssign) else node.targets
            given = [(target.id, getattr(node, "value", None)) for target in targets if isinstance(target, ast.Name)]
        for name, value in given:
            found.setdefault((_name_owner(tree, node, name), name), []).append(value)
    return found


_NAMES_FOLLOWED = 16  # names (`a = b`) that are read for one condition, and values that one name may have


def _is_type_checking(test: ast.AST, tree: ast.AST) -> bool:
    """Whether *test* reads TYPE_CHECKING, which only a type checker takes for true.

    The spelling is enough, also as an attribute, unless the file binds the
    name, or what it is an attribute of, to a value of its own. Another name
    counts when the file binds it to TYPE_CHECKING. A false constant beside it
    is what the name gets where typing has none.
    """
    pending, seen = [test], set()  # type: ignore[var-annotated]
    proved = isinstance(test, ast.Name) and test.id == "TYPE_CHECKING"
    while pending:
        item = pending.pop()
        if isinstance(item, ast.Constant) and not item.value:
            continue
        name: Optional[ast.AST] = None  # what the attribute is read from, or the name itself
        if isinstance(item, ast.Attribute) and item.attr == "TYPE_CHECKING":
            name = item.value
        elif isinstance(item, ast.Call) and _call_name(item) == "getattr" and len(item.args) > 1 and _text(
                item.args[1]) == "TYPE_CHECKING":
            name = item.args[0]
        elif isinstance(item, ast.Name):
            name = item
        while isinstance(name, (ast.Attribute, ast.Call, ast.Subscript)):
            name = name.func if isinstance(name, ast.Call) else name.value
        if not isinstance(name, ast.Name):
            return False
        scope = _name_owner(tree, name, name.id)
        if scope is None:  # nothing in the file binds it: a star import may
            if name is item and name.id != "TYPE_CHECKING":
                return False
            proved = True
            continue
        if (scope, name.id) in seen:
            continue
        given = _written_bindings(tree).get((scope, name.id), [])
        if len(given) != scope.count.get(name.id) or max(len(given), len(seen)) > _NAMES_FOLLOWED:
            return False  # a parameter, a loop, a def: a value of the file
        if name is not item:
            if any(isinstance(value, ast.AST) and not isinstance(value, ast.Constant) for value in given):
                return False  # an object of the file
            proved = True
            continue
        seen.add((scope, name.id))
        if any(isinstance(value, str) and value != "TYPE_CHECKING" for value in given):
            return False
        proved = proved or "TYPE_CHECKING" in given
        pending += [value for value in given if isinstance(value, ast.AST)]
    return proved


def _at_runtime(test: ast.AST, tree: ast.AST) -> Optional[bool]:
    """What the condition *test* is when the program runs, where TYPE_CHECKING is False; None when not known."""
    if isinstance(test, ast.Constant):
        return bool(test.value)
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        value = _at_runtime(test.operand, tree)
        return None if value is None else not value
    if isinstance(test, ast.BoolOp):
        values = [_at_runtime(item, tree) for item in test.values]
        decides = isinstance(test.op, ast.Or)
        return decides if decides in values else None if None in values else not decides
    return False if _is_type_checking(test, tree) else None


def _imported(node: ast.AST) -> list:
    """The modules an absolute import statement names, each as the dotted names it needs; [] for another node."""
    if isinstance(node, ast.Import):
        return [(alias.name,) for alias in node.names]
    if isinstance(node, ast.ImportFrom) and node.module and not node.level:
        return [tuple(f"{node.module}.{alias.name}" for alias in node.names)]
    return []


def _runtime_imports(tree: ast.AST) -> list:
    """[(names, kind)] for every module an absolute import of *tree* names (see _imported).

    kind is 'required', 'optional' (an except branch that catches ImportError
    gives a replacement or turns the feature off), 'unsure' (the branch only
    passes or logs, so later code may still need the module) or 'typing'
    (in a branch that never runs, as under `if TYPE_CHECKING:`). A broad
    `except` makes no import optional, and a `try` around a function does not
    guard an import inside it.
    """
    parents: dict = {}
    for node in _nodes(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    found: list = []
    tests: dict = {}  # id(the test of an `if`) -> _at_runtime()
    branches: dict = {}  # id(except branch) -> _handled()
    for node in _nodes(tree):
        modules = _imported(node)
        if not modules:
            continue
        kind, child, parent = "required", node, parents.get(node)
        replaced: set = set()
        while parent is not None:
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                break
            if isinstance(parent, ast.If):
                if id(parent.test) not in tests:
                    tests[id(parent.test)] = _at_runtime(parent.test, tree)
                runs = tests[id(parent.test)]
                if runs is not None and runs == (child in parent.orelse):
                    kind = "typing"
                    break
            if isinstance(parent, _TRY) and child in parent.body:
                handler = next((item for item in parent.handlers if _caught(item)), None)
                if handler is not None:
                    if id(handler) not in branches:
                        branches[id(handler)] = ("exit", set()) if _caught(handler) == "broad" else _handled(
                            handler, parent.body + parent.orelse, _tested(tree))
                    outcome, replaced = branches[id(handler)]
                    if outcome != "raise":
                        kind = {"exit": "required", "fallback": "optional", "none": "unsure"}[outcome]
                        break
            child, parent = parent, parents.get(parent)
        # Each module of `import a, b` has a name of its own, all that `from a import b, c` names come from one.
        bound = [{(alias.asname or alias.name).split(".")[0]} for alias in node.names  # type: ignore[attr-defined]
                 ] if isinstance(node, ast.Import) else [_bound_by(node)]
        found.extend((names, "optional" if kind == "unsure" and own <= replaced else kind)
                     for names, own in zip(modules, bound))
    return found


def _written_list(node: Optional[ast.AST], names: dict) -> Optional[list]:
    """The strings of a list that is written out, also in parts joined by + or in names; None for another one."""
    if node is None or isinstance(node, ast.Constant) and node.value is None:
        return []
    found: list = []
    for part in _added(node):
        for _step in range(3):
            part = names.get(part.id, part) if isinstance(part, ast.Name) else part
        if not isinstance(part, (ast.List, ast.Tuple)):
            return None
        found += [_static_path(item, names) for item in part.elts]
    return None if None in found else found


class _OwnModules:
    """The modules a package ships: what `import` finds of it once it is installed.

    A file or folder that only has the name of a module is none. The build
    files are read when the root of the package does not hold the module.
    *roots* are the directories setup.py takes top-level modules from,
    *modules* the single files among them, or None when that is not known:
    each one there then counts, as in *folders*, which CMake installs whole.
    *placed* are the (dotted name, its file or folder; None: made by the
    build) that lie elsewhere. Where the places are computed (*open*), a
    module anywhere in the package counts.
    """

    def __init__(self, package: Package):
        self.package = package
        self.read = self.open = False
        self.roots: list = [package.root]
        self.folders: list = []
        self.placed: list = []
        self.modules: Optional[set] = None
        self.answers: dict = {}  # names of an import -> what was found before
        self.listed: dict = {}  # directory -> its entries
        self.around: dict = {}  # name -> the directories of the package that hold something of that name

    def provide(self, names: tuple) -> bool:
        """Whether the package ships what an import needs, given by its dotted names (see _imported)."""
        if names not in self.answers:
            self.answers[names] = all(self.provides(name.split(".")) for name in names)
        return self.answers[names]

    def provides(self, parts: list) -> bool:
        top, root = parts[0], self.package.root
        if top == self.package.name or self.holds(root / top, parts[1:]):  # by its name: generated interfaces too
            return True
        if not self.read:
            self.read = True
            self.read_build_files()
        if self.open and (self.package.truncated or self.package.cut_short or self.package.unlisted):
            return True  # it may lie among the files that were not listed
        for folder in self.folders + self.roots + (self.named(top) if self.open else []):
            if self.holds(folder / top, parts[1:]) or self.is_module(folder, top) and (
                    self.modules is None or top in self.modules or folder in self.folders):
                return True
        for name, place in self.placed:
            own = name.split(".")
            if parts[:len(own)] == own and (
                    place is None or (_is_file(place) if place.suffix == ".py" else self.holds(
                        place, parts[len(own):]))):
                return True
        return False

    def is_module(self, folder: Path, name: str) -> bool:
        """Whether *folder* holds the module *name*, as Python, a stub or compiled, or may: it cannot be listed."""
        if folder not in self.listed:
            try:
                self.listed[folder] = os.listdir(folder)
            except (OSError, ValueError) as exc:
                absent = isinstance(exc, ValueError) or exc.errno in _ABSENT
                self.listed[folder] = [] if absent else None
        entries = self.listed[folder]
        return entries is None or any(
            entry in (f"{name}.py", f"{name}.pyi") or entry.startswith(f"{name}.") and entry.endswith((".so", ".pyd"))
            for entry in entries)

    def holds(self, folder: Path, parts: list) -> bool:
        """Whether *folder* is a package, or a folder without __init__ in which the module *parts* lead to exists."""
        for part in parts:
            if self.is_module(folder, "__init__") or self.is_module(folder, part):
                return True
            folder = folder / part
        return self.is_module(folder, "__init__")

    def named(self, top: str) -> list:
        """The directories of the package that hold something called *top*."""
        if not self.around:
            for path in self.package.files:
                parts = path.relative_to(self.package.root).parts
                for at, part in enumerate(parts):
                    self.around.setdefault(part.partition(".")[0], {})[parts[:at]] = None
        return [self.package.root.joinpath(*parts) for parts in self.around.get(top, ())]

    def read_build_files(self) -> None:
        package = self.package
        if package.setup_text is not None:
            self.open = not self.read_setup(package.setup_text)
        if package.cmake_text is not None and package.build_type != "ament_python":
            self.read_cmake(_CMakeRules(package))
            if package.setup_text is None and not self.open:
                self.modules = set()  # install() names every file

    def read_setup(self, setup_text: str) -> bool:
        """Read setup.py, setup.cfg and pyproject.toml; False when where the modules lie is not written out."""
        package = self.package
        tree = _parse(setup_text)
        setups = [node for node in _nodes(tree) if isinstance(node, ast.Call) and _call_name(node) == "setup"
                  ] if tree is not None else []
        (config_read, config), (project_read, project) = _setup_cfg(package), _pyproject(package)
        tool = _toml_table(project or {}, "tool", "setuptools")
        if len(setups) != 1 or _opaque(setups[0]) or not (config_read and project_read) or tool is None:
            return False
        setup, names = setups[0], _setup_names(tree, setups[0], exact=True)  # type: ignore[arg-type]

        def texts(table: dict, key: str) -> list:
            return [str(item) for item in table[key]] if isinstance(table.get(key), list) else []

        def option(section: str, key: str) -> list:
            return _cfg_list(_cfg_option(config, section, key) or "") if config is not None else []

        try:
            modules, folders = option("options", "py_modules"), option("options", "package_dir")
            packages, where = option("options", "packages"), option("options.packages.find", "where")
        except configparser.InterpolationError:
            return False  # setuptools stops at it too
        # setup.cfg fills in what setup.py leaves empty, and pyproject.toml comes before both (setuptools v68.1.2
        # setupcfg.py ConfigHandler.__setitem__, _apply_pyprojecttoml.py). The directory packages are looked for in
        # is their place without a package_dir (expand.py find_packages, from v61 on).
        listed = _written_list(_keyword(setup, "py_modules"), names)
        self.modules = None if listed is None else set(texts(tool, "py-modules") or listed or modules)
        mapping = _keyword(setup, "package_dir")
        if isinstance(mapping, ast.Name):
            mapping = names.get(mapping.id, mapping)
        places: dict = {}
        if isinstance(mapping, ast.Dict):
            known, opaque = _literal_mapping(mapping, names)
            places = {str(name): _static_path(value, names) for name, value in known.items()}
            if opaque or None in places.values():
                return False
        elif mapping is not None and not (isinstance(mapping, ast.Constant) and mapping.value is None):
            return False
        places = places or {name.strip(): place.strip() for name, _equals, place in (
            item.partition("=") for item in folders)}
        find = _toml_table(tool, "packages", "find") or {}
        where = where[:1] + texts(find, "where")
        if not (modules or packages or {"py-modules", "packages"} & set(tool) or any(
                _keyword(setup, key) is not None for key in ("packages", "py_modules", "ext_modules"))):
            self.modules, where = None, ["src"]  # setuptools takes all it finds there (discovery.py)
        places.update(_toml_table(tool, "package-dir") or {})
        if "" in places or where:
            self.roots = [package.root / str(item) for item in ([places.pop("")] if "" in places else where)]
        self.placed = [(name, package.root / str(place)) for name, place in places.items()]
        # The scripts lie in one directory, which is where Python looks first for what one of them imports.
        self.placed += [(name[:-3], None) for names in (_installed_executables(package) or {}).values()
                        for name in names if name.endswith(".py")]
        return True

    def read_cmake(self, rules: _CMakeRules) -> None:
        """Read what ament_python_install_package(), ament_python_install_module() and install() are given."""
        root = self.package.root
        self.open = self.open or not rules.whole
        for command, given, base in rules.python:
            options = dict(zip(given[1:], given[2:]))
            if command == "ament_python_install_package":
                for name in rules.expand(given[0]):
                    self.open = self.open or not set("$*").isdisjoint(name)
                    for text in rules.expand(options.get("PACKAGE_DIR", name)):
                        place = rules.place(text, base)
                        self.placed.append((name, None if place is None or "*" in place else root / place))
                continue
            for item in given if command != "ament_python_install_module" else given[:1]:
                for text in rules.expand(item):
                    place = rules.place(text, base)
                    if place is None:
                        continue  # what the build made, or a file of another package
                    fixed = place.partition("*")[0]
                    if place == "*":
                        self.open = True  # a computed list
                    elif fixed != place:
                        self.folders.append(root / posixpath.dirname(fixed))
                    elif command == "DIRECTORY" and text.endswith("/"):
                        self.folders.append(root / place)
                    else:
                        name = posixpath.basename(place).removesuffix(".py")
                        suffix = options.get("DESTINATION_SUFFIX", "").strip("/").replace("/", ".")
                        self.placed.append((f"{suffix}.{name}" if suffix else name, root / place))


def _provider(dependency: str) -> str:
    """The name ROSDEP_KEYS knows a dependency by: python3-serial is serial, and python3-pyserial-pip pyserial."""
    name = dependency.lower().replace("_", "-")
    return re.sub(r"\Apython3?-|-pip\Z", "", name)


def _is_ros_1_code(top_level: set, imported: set, ros_1_depends: set) -> bool:
    """Whether a file of a package for both ROS versions runs under ROS 1 only, by the modules it imports.

    *top_level* holds those it imports unconditionally. A file that imports
    rclpy somewhere runs under ROS 2 too, unless it cannot start there.
    """
    if top_level & ROS_1_MODULES:
        return True
    if "rclpy" in imported:
        return False
    return bool(imported & ROS_1_MODULES) or len(imported & ros_1_depends) > 1


def check_dependencies(package: Package) -> list:
    """ROS packages the code imports must be declared in package.xml.

    An import whose failure the code handles is not a dependency: package.xml
    cannot say "optional". Where the except branch neither replaces the name
    nor turns anything off, the import is reported as a question, not as a
    missing dependency. A package declared for ROS 1 only is reported where
    ROS 2 code imports it unconditionally at module level, and nowhere else.
    """
    required: set = set()
    unsure: set = set()
    top_level: set = set()  # imported unconditionally, at module level
    for_ros_2: set = set()  # those of them in a file that ROS 2 runs
    own = _OwnModules(package)

    def named(module: str, depends: set) -> bool:
        if module in ROSDEP_KEYS:
            return not ROSDEP_KEYS[module][1].isdisjoint(map(_provider, depends))
        return not PROVIDED_BY.get(module, {module}).isdisjoint(depends)

    def judged(module: str) -> bool:
        return module in ROSDEP_KEYS or module in ROS_IMPORTS or module.endswith(INTERFACE_SUFFIXES)

    def outside(names: tuple) -> Optional[str]:
        """The top-level module an import needs; None for one the package ships itself, which is no dependency."""
        module = names[0].split(".")[0]
        asked = module in ROS_1_MODULES or (
            judged(module) or module in package.ros_1_depends) and not named(module, package.depends)
        return None if asked and own.provide(names) else module
    entries = _entry_files(package)
    for path in package.files:
        relative = path.relative_to(package.root)
        if (path.suffix != ".py" or path.name == "setup.py" or relative.parts[0] == "launch"
                or _is_test(relative) and path not in entries):
            continue
        _source, tree = _source_tree(path)
        if tree is None:
            continue
        first = {name for node in getattr(tree, "body", []) for name in map(outside, _imported(node)) if name}
        imports = [(name, kind) for name, kind in (
            (outside(names), kind) for names, kind in _runtime_imports(tree)) if name]
        top_level |= first
        if not _is_ros_1_code(first, {name for name, _kind in imports}, package.ros_1_depends):
            for_ros_2 |= first
        for name, kind in imports:
            if kind == "required":
                required.add(name)
            elif kind == "unsure":
                unsure.add(name)

    def undeclared(imported: set) -> list:
        return sorted(name for name in imported if not named(name, package.depends))

    def ros_packages(imported: set) -> set:
        needed = {name for name in imported if judged(name) and name not in ROSDEP_KEYS}
        return needed - WITH_RCLPY if "rclpy" in package.depends else needed

    third_party = top_level & set(ROSDEP_KEYS) if package.setup_text is not None else set()
    if "rclpy" in package.depends:
        third_party -= KEYS_WITH_RCLPY
    ros_1_only = {name for name in undeclared(ros_packages(required | unsure) | third_party)
                  if named(name, package.ros_1_depends)}
    missing = undeclared(ros_packages(required) - ros_1_only)
    questioned = undeclared(ros_packages(unsure - required) - ros_1_only)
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

    def with_key(modules) -> list:
        return [f"{name} (rosdep key {ROSDEP_KEYS[name][0]})" if name in ROSDEP_KEYS else name for name in modules]

    keys = with_key(undeclared(third_party - ros_1_only))
    if keys:
        them = "it" if len(keys) == 1 else "them"
        issues.append(_issue(
            package, package.root / "package.xml", 1, "warning", "dependencies",
            f"the code imports {', '.join(keys)}, but package.xml declares no dependency that "
            f"provides {them}. Unless another dependency brings {them} in, rosdep does not "
            f"install {them} and a clean machine fails at import."))
    ros_1 = with_key(sorted(ros_1_only & for_ros_2))
    if ros_1:
        them = "it" if len(ros_1) == 1 else "them"
        issues.append(_issue(
            package, package.root / "package.xml", 1, "warning", "dependencies",
            f"the code imports {', '.join(ros_1)}, but package.xml declares {them} only for ROS 1 (its "
            f"condition on $ROS_VERSION is false for ROS 2). Unless another dependency brings {them} in, "
            f"rosdep does not install {them} for ROS 2 and a clean machine fails at import."))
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


@dataclass(eq=False)
class _Words:
    """What the code of a file names. A comment, a docstring and a string that nothing uses are not code."""
    names: frozenset  # every identifier but the names of keyword arguments, modules that are imported included
    read: frozenset  # those that are read; for an import whose name is read, its module and original name too
    asked: frozenset  # those that are read or imported: what another module of the program may hold
    keywords: dict  # name of a keyword argument -> [(value, call)]
    strings: tuple  # the string constants that code uses
    # (names, strings): the strings of an assignment to names that this file never reads
    unread: tuple

    def used(self, asked: frozenset = frozenset()) -> list:
        """The string constants in use, with those of the names that another file has *asked* for."""
        return [*self.strings, *(node for bound, held in self.unread if not asked.isdisjoint(bound) for node in held)]

    def named(self, pattern: re.Pattern, asked: frozenset = frozenset()) -> bool:
        """*pattern* is in an identifier that is read, or in a string that may be a name: one without white space."""
        return any(map(pattern.search, self.read)) or any(
            pattern.search(node.value) and not re.search(r"\s", node.value) for node in self.used(asked))


@functools.lru_cache(maxsize=1024)
def _words(tree: ast.AST) -> _Words:
    names: set = set()
    read: set = set()
    keywords: dict = {}
    imported: list = []  # (name it binds, or None for a star import, what it names)
    assigned: list = []
    alone: set = set()  # docstrings and other strings that are a statement of their own
    for node in _nodes(tree):
        if isinstance(node, (ast.Name, ast.Attribute)):
            word = node.id if isinstance(node, ast.Name) else node.attr
            (read if isinstance(node.ctx, ast.Load) else names).add(word)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, _FUNCTIONS + (ast.ClassDef,)):
            names.add(node.name)
        elif isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg is not None:
                    keywords.setdefault(keyword.arg, []).append((keyword.value, node))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            module = getattr(node, "module", None)
            for alias in node.names:
                bound = None if alias.name == "*" else alias.asname or alias.name.split(".")[0]
                words = {word for word in (module, alias.name, alias.asname) if word}
                imported.append((bound, words))
                names |= words
        elif isinstance(node, ast.Expr):
            whole = node.value.values if isinstance(node.value, ast.JoinedStr) else [node.value]
            alone.update(id(item) for item in whole)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            assigned.append((node.targets if isinstance(node, ast.Assign) else [node.target], node.value))
    if read & {"globals", "locals", "vars", "exec", "eval"}:
        assigned = []  # any name may be read
    unread = []
    for targets, value in assigned:
        items = [item for target in targets for item in (
            target.elts if isinstance(target, (ast.Tuple, ast.List)) else [target])]
        bound_names = {item.id for item in items if isinstance(item, ast.Name)}
        if not all(isinstance(item, ast.Name) for item in items) or bound_names & read:
            continue
        held, pending = [], [value]
        while pending:
            node = pending.pop()
            if _text(node) is not None:
                held.append(node)
            elif not isinstance(node, ast.Call):  # a call may use what it is given
                pending.extend(ast.iter_child_nodes(node))
        unread.append((frozenset(bound_names), tuple(held)))
        alone.update(map(id, held))
    for bound, words in imported:
        if bound is None or bound in read:
            read |= words
    asked = read.union(*(words for _bound, words in imported))
    return _Words(frozenset(names | read), frozenset(read), frozenset(asked), keywords, tuple(
        node for node in _nodes(tree) if _text(node) is not None and id(node) not in alone), tuple(unread))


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


def _star_names(package: Package, path: Path, tree: ast.AST) -> tuple:
    """({name: the place of the last star import that may bring it}, that of the last whose module is not read).

    The places are those of _module_order. A star import binds a name again
    only when it stands below the statement that binds it, or in the same
    compound statement, where the order is not told.
    """
    if path not in package.stars:
        names: dict = {}
        unread = -1
        modules: dict = {}  # a module that is named many times is read once, at its last place
        for place, star in _module_order(tree)[1]:
            level, module = star.level, star.module
            if (level, module) not in modules or modules[level, module][0] < place:
                modules[level, module] = place, star
        for place, star in modules.values():
            inside, target = _imported_file(package, path, star)
            if not inside:
                target = _resolve_module(package.roots, star.module or "")
            brought = _module_names(target) if target is not None else None
            if brought is None:
                unread = max(unread, place)
            for name in brought or ():
                names[name] = max(names.get(name, -1), place)
        package.stars[path] = names, unread
    return package.stars[path]


def _function_named(package: Package, path: Path, tree: ast.AST, name: ast.AST) -> Optional[_Function]:
    """The def that the name *name* holds where it is read, when nothing else may be bound to it.

    A module that writes its own namespace, and a star import below the def
    of a module that has the name or cannot be read, may bind it again.
    """
    held, read = _follow(tree, name)
    if held is None or len(held) != 1 or not isinstance(held[0], _FUNCTIONS):
        return None
    if any(owner.dynamic_namespace for owner, _name in read):
        return None
    brought, unread = _star_names(package, path, tree)
    if _module_order(tree)[1] and any(max(unread, brought.get(bound, -2)) >= place
                                      for bound, place in _bound_at(tree, read)):
        return None
    return held[0]


def _self_class(tree: ast.AST, name: ast.AST) -> Optional[ast.AST]:
    """The class whose code binds the name *name* (`self`) that is read here: a class nested in it has its own."""
    scope = _reader(tree, name)
    while scope is not None and scope.kind != "class":
        scope = scope.parent
    return scope.node if scope is not None else None


def _statement(tree: ast.AST, node: ast.AST) -> Optional[ast.AST]:
    """The statement that evaluates *node* when it runs; None for a lambda or a generator, which do so later."""
    parents = _parents(tree)
    while not isinstance(node, ast.stmt):
        node = parents[id(node)]
        if isinstance(node, (ast.Lambda, ast.GeneratorExp)):
            return None
    return node


@functools.lru_cache(maxsize=4096)
def _stored_attributes(tree: ast.AST, cls: ast.AST) -> dict:
    """name -> the statements that store it as an attribute of an instance of *cls*, or of *cls* itself.

    A store counts when its object is the first parameter of a method of
    *cls*, whatever that is called. A store from outside the class is not seen.
    """
    stored: dict = {}
    for node in ast.walk(cls):
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
            target, name = node.value, node.attr
        elif isinstance(node, ast.Call) and _call_name(node) == "setattr" and len(node.args) == 3:
            target, name = node.args[0], _text(node.args[1]) or ""
        else:
            continue
        owner = _reader(tree, target)
        method = owner.node if owner is not None and owner.parent is not None and owner.parent.node is cls else None
        if not isinstance(method, _FUNCTIONS) or any(
                _dotted_name(item) == "staticmethod" for item in method.decorator_list):
            continue
        first = (method.args.posonlyargs + method.args.args)[:1]
        statement = _statement(tree, node)
        if first and first[0].arg == target.id and not (  # type: ignore[attr-defined]
                isinstance(statement, ast.AnnAssign) and statement.value is None):
            stored.setdefault(name, set()).add(statement)
    return stored


def _method_named(tree: ast.AST, cls, attribute, call: ast.Call) -> Optional[_Function]:
    """The def that `self.<name>`, *attribute*, is when it is handed to *call* in a method of *cls*.

    None when the class body or a method binds the name to anything else. The
    statement that stores what *call* makes does not count: `self.tick =
    self.create_timer(1.0, self.tick)` reads the method first.
    """
    name = _self_attribute(attribute)
    holder = _self_class(tree, attribute.value) if name is not None else None
    if name is None or holder is None or holder is not cls:
        return None
    body = _bindings(tree, cls)
    if body is None or body.count.get(name) != 1 or name in body.unresolvable:
        return None
    method = next(iter(body.sources.get(name, ())), None)
    if not isinstance(method, _FUNCTIONS) or _parents(tree)[id(method)] is not cls:
        return None
    stored = _stored_attributes(tree, cls).get(name)
    return method if stored is None or stored == {_statement(tree, call)} else None


def _acts_as_node(cls: ast.ClassDef) -> bool:
    """*cls*, whose base is not found, uses itself as an rclpy node: it calls a node method it does not
    define (but those whose signature is in question), hands itself to an action class or a spin function,
    or names its node."""
    methods = (_NODE_METHODS | {"get_clock", "add_on_set_parameters_callback"}) - {
        *PUBLISHERS, "create_subscription"} - {item.name for item in cls.body if isinstance(item, _FUNCTIONS)}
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
    elif isinstance(receiver, ast.Name):
        scope = _bindings(tree, function if function is not None else tree)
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
_NODE_METHODS = {*PUBLISHERS, "create_subscription", "create_client", "create_service", "create_timer",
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


# The arguments of a node that let it have parameters it does not declare; both are off by default.
_ANY_PARAMETER = ("automatically_declare_parameters_from_overrides", "allow_undeclared_parameters")


def _takes_any_parameter(trees: list) -> bool:
    """Whether the code of *trees* may turn one of _ANY_PARAMETER on: it names one other than to pass False."""
    read = [_words(tree) for tree in trees]
    asked = frozenset().union(*(words.asked for words in read))  # a module may hold the arguments for another
    return any(
        any(flag in name for flag in _ANY_PARAMETER for name in words.names)
        or any(not (isinstance(value, ast.Constant) and value.value is False)
               for flag in _ANY_PARAMETER for value, _call in words.keywords.get(flag, ()))
        or any(node.value in _ANY_PARAMETER for node in words.used(asked)) for words in read)


def _program_parameters(program: _Program) -> Optional[set]:
    """Parameter names the program declares, or None when that cannot be read off its files.

    declare_parameters(namespace, ...) declares 'namespace.name'; Humble looks
    the override up by the bare name, later distributions by the full one
    (rclpy node.py, docs/sources.json), so both are taken as declared. A
    namespace that is not written out is kept as '*' (any namespace).
    """
    if _takes_any_parameter([tree for _path, _source, tree in program.files]):
        return None
    declared: set = set()
    for _path, _source, tree in program.files:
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
        """*key* names one of them, or a QoS override; '*.name' stands for name under any namespace."""
        # rclpy declares `qos_overrides.<topic>.publisher.<policy>` itself, and a file may write the name in one.
        return key in self._accepted or key.startswith("qos_overrides.") or key.endswith(self._any_namespace)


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


_GROUPS = re.compile(r"MultiThreadedExecutor|CallbackGroup|callback_group")


def _base_kinds(tree: ast.AST, cls: ast.ClassDef, package: Package, path: Path) -> set:
    """The _rclpy_class of each base of *cls*; "async" for rclpy's experimental AsyncNode, whose client.call() is a
    coroutine function."""
    return {"async" if any(isinstance(item, str) and item.startswith("rclpy.") and item.endswith(".AsyncNode")
                           for item in _held(tree, base) or ())
            else _rclpy_class(tree, base, package, path) for base in cls.bases}


# Calls that hand a function to the executor of the node, which runs it as it runs the callback they are in.
_TO_EXECUTOR = {"add_done_callback", "create_subscription", "create_timer", "create_service"}


def _callback_nodes(method: ast.AST) -> list:
    """What the executor that calls *method* runs of its code.

    A function inside it is part of that when it is called there by its name
    or handed to the executor. One handed to something else may run in a
    thread of its own (`Thread(target=ask)`).
    """
    found: list = []
    inner: dict = {}
    run: set = set()
    pending: list = [method]
    while pending:
        for node in _own_nodes(pending.pop()):
            found.append(node)
            if isinstance(node, _FUNCTIONS):
                inner.setdefault(node.name, []).append(node)
            elif isinstance(node, ast.Call):
                handed = [node.func]
                if _call_name(node) in _TO_EXECUTOR:
                    handed += node.args + [keyword.value for keyword in node.keywords]
                run.update(item.id for item in handed if isinstance(item, ast.Name))
                pending.extend(item for item in handed if isinstance(item, ast.Lambda))
        for name in run & inner.keys():
            pending.extend(inner.pop(name))
    return found


def _refused_class(call: ast.Call, tree: ast.AST) -> bool:
    """create_lifecycle_publisher() is given a publisher_class that is certainly a class, or a true constant."""
    given = _keyword(call, "publisher_class") if _call_name(call) == "create_lifecycle_publisher" else None
    held = _held(tree, given) if given is not None else None
    return bool(held) and all(
        isinstance(one, ast.ClassDef) or isinstance(one, str) and one.startswith("rclpy.")
        or isinstance(one, ast.Constant) and bool(one.value) for one in held or ())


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
        allowed = RCLPY_KEYWORDS[_call_name(call)]
        wrong = [keyword for keyword in call.keywords if keyword.arg not in allowed]
        if wrong and not _local_receiver(call, tree, package, path):  # a class of another library may be called Node
            for keyword in wrong:
                add(call, "error", "keyword-argument",
                    f"{_call_name(call)}() has no parameter '{keyword.arg}' (its parameters "
                    f"are: {', '.join(sorted(allowed))}); rclpy raises TypeError when this "
                    "line runs.")
        if _refused_class(call, tree) and not _local_receiver(call, tree, package, path):
            add(call, "error", "keyword-argument",
                "create_lifecycle_publisher() takes no publisher_class: it makes a LifecyclePublisher, and rclpy "
                "raises TypeError when this line runs. Leave the argument out, or call create_publisher().")
    for call in _nodes(tree):
        if not isinstance(call, ast.Call) or _opaque(call):
            continue
        name = _call_name(call)
        if name == "create_subscription" and len(call.args) < 4 and _keyword(call, "qos_profile") is None:
            if not _local_receiver(call, tree, package, path):
                add(call, "error", "missing-qos",
                    "create_subscription() is called without a QoS profile or depth; rclpy raises "
                    "TypeError when the node is constructed.")
        elif name in PUBLISHERS and len(call.args) < 3 and _keyword(call, "qos_profile") is None:
            if _local_receiver(call, tree, package, path):
                continue
            add(call, "error", "missing-qos",
                f"{name}() is called without a QoS profile or depth; rclpy raises "
                "TypeError when the node is constructed.")
        elif name == "create_timer" and call.args:
            period = call.args[0]
            if isinstance(period, ast.Constant) and isinstance(period.value, (int, float)) and not isinstance(
                    period.value, bool):
                if comments is None:
                    comments = _comments(source)
                issue = _timer_period(call, period.value, comments)
                if issue:
                    add(call, "warning", "timer-period", issue)

    issues.extend(_callback_signatures(package, path, tree))
    issues.extend(_methods_without_self(package, path, tree))
    # Whether a blocking call inside a callback deadlocks depends on the
    # executor and the callback groups. With either in play it is not decided.
    words = _words(tree)
    if any(map(_GROUPS.search, itertools.chain(words.names, words.keywords))) or words.named(_GROUPS):
        return issues
    for cls in _nodes(tree):
        if not isinstance(cls, ast.ClassDef):
            continue
        callbacks: set = set()
        clients: set = set()
        for node in ast.walk(cls):
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Call) and _call_name(
                    node.value) == "create_client":
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                clients.update(filter(None, (_self_attribute(target) for target in targets)))
            if not isinstance(node, ast.Call) or _opaque(node):
                continue
            position = {"create_subscription": 2, "create_timer": 1, "create_service": 2}.get(
                _call_name(node))
            if position is not None:
                callback = _self_attribute(_argument(node, position, "callback"))
                if callback:
                    callbacks.add(callback)
        if not callbacks:
            continue
        bases = _base_kinds(tree, cls, package, path)
        if "async" in bases:
            continue
        for method in cls.body:
            if not isinstance(method, _FUNCTIONS) or method.name not in callbacks:
                continue
            # The same names may be coroutine functions in a base that is not known.
            if isinstance(method, ast.AsyncFunctionDef) and not (
                    bases & RCLPY_NODE_CLASSES and bases <= RCLPY_NODE_CLASSES | {"own"}):
                continue
            nodes = _callback_nodes(method)
            awaited = {id(node.value) for node in nodes if isinstance(node, ast.Await)}
            for call in nodes:
                if (not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute)
                        or id(call) in awaited):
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


_PLAIN_TYPES = {"bool", "bytes", "float", "int", "str"}  # nothing can change such an object


def _steady(func: Union[ast.FunctionDef, ast.AsyncFunctionDef], loop: ast.While, name: str) -> bool:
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
    if not bound and any(arg.arg == name and isinstance(arg.annotation, ast.Name) and arg.annotation.id in _PLAIN_TYPES
                         for arg in (*func.args.posonlyargs, *func.args.args, *func.args.kwonlyargs)):
        return True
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


def _reads_environment(package: Package, path: Path, tree: ast.AST, function: ast.AST) -> bool:
    """*function* is os.getenv or os.environ.get, under whatever name the file imports it or gives it.

    A star import below that brings a name of its own puts it in their place.
    """
    held, read = _follow(tree, function)
    brought = _star_names(package, path, tree)[0]
    if held == [function]:  # bound nowhere in the file: a star import of os brings both
        name = _dotted_name(function) or ""
        return name in ("getenv", "environ.get") and any(
            star.module == "os" and not star.level and place > brought.get(name.partition(".")[0], -2)
            for place, star in _module_order(tree)[1])
    return bool(held) and all(item in ("os.getenv", "os.environ.get") for item in held or ()) and not any(
        brought.get(name, -2) >= place for name, place in _bound_at(tree, read))


def _environment_numbers(package: Package, path: Path, tree: ast.AST) -> list:
    """int() or float() of a ROS environment variable that has a default but may be empty."""
    issues = []
    for call in _nodes(tree):
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                and call.func.id in ("int", "float") and len(call.args) == 1 and not call.keywords):
            continue
        inner = call.args[0]
        if not isinstance(inner, ast.Call) or _opaque(inner) or len(inner.args) + len(inner.keywords) != 2:
            continue
        name, given = _argument(inner, 0, "key"), _argument(inner, 1, "default")
        key = _text(name) if name is not None else None
        if key is None or given is None or not key.startswith(("ROS_", "RMW_")):
            continue
        if not _reads_environment(package, path, tree, inner.func) or _reader(tree, call.func) is not None:
            continue  # a function, or an int, of the file's own
        target, default = ast.unparse(inner.func), ast.unparse(given)
        issues.append(_issue(
            package, path, call.lineno, "warning", "environment-number",
            f"{call.func.id}({ast.unparse(inner)}) uses the default only when {key} is "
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


def _workspace_sources(root: Path, base: Path) -> tuple:
    """The files an import of the module at *base*, in the package at *root*, may read: none, one or two.

    Two are a package and a .py file of the same name. Python takes the
    package where both are there (importlib FileFinder.find_spec), as in the
    source tree and in a symlink install; a build that leaves the package out
    has the .py file only.
    """
    here = tuple(path for path in (base / "__init__.py", base.with_name(base.name + ".py")) if _is_file(path))
    if len(here) < 2:
        return here
    if not any(map(os.path.isfile, here)):
        return here[1:]  # in a folder that cannot be searched: one answers for it, and it cannot be read
    package = Package(root, "", setup_text=_read(root / "setup.py"), cmake_text=_read(root / "CMakeLists.txt"))
    return here[:1] if _installs_package(package, base.relative_to(root).parts) else here


@functools.lru_cache(maxsize=8192)
def _resolve_module(roots: tuple, module: str) -> Optional[Path]:
    """The one file *module* names (see _find_sources); None when there is none, or more than one."""
    sources = _find_sources(roots, module)
    return sources[0] if len(sources) == 1 else None


def _find_sources(roots: tuple, module: str) -> tuple:
    """The file that *module* names, or both it may be (see _workspace_sources); () when it cannot be read here.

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
    found: list = []
    for root in () if top in _NOT_MODULES else workspace:
        if top and not _may_hold(root, top, f"{top}.py"):
            continue
        found.append(_workspace_sources(root, root.joinpath(*module.split("."))))
    found = [sources for sources in found if sources]
    if not found and top not in _NOT_MODULES and (top in names or any(
            _may_hold(root, folder) and _is_dir(root / folder / top)
            for root in workspace for folder in ("python", "src"))):
        return ()
    for root in () if found else installed:
        base = root.joinpath(*module.split("."))
        if _is_file(base / "__init__.py"):  # looked up before a .py file of the same name
            found.append((base / "__init__.py",))
        elif _is_file(base.with_suffix(".py")):
            found.append((base.with_suffix(".py"),))
        elif (_is_dir(base) or _has_entry(base.parent, base.name + ".", ".so")
              or _is_file(base.with_suffix(".pyi"))):
            return ()  # a namespace package or a compiled module: not readable here
    unique = {tuple(str(path.resolve()) for path in sources) for sources in found}
    return found[0] if len(unique) == 1 else ()


_module_sources = functools.lru_cache(maxsize=8192)(_find_sources)  # for check_imports()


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
    module_level = {id(node) for node in getattr(tree, "body", [])}
    # Only a def or an assignment can give a name such a function: most calls name an import and are not looked up.
    named = {node.name if isinstance(node, _FUNCTIONS) else node.id for node in _nodes(tree)
             if isinstance(node, _FUNCTIONS) or isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)}
    issues = []
    for call in _nodes(tree):
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.keywords
                and call.func.id in named) or _opaque(call):
            continue
        function = _function_named(package, path, tree, call.func)
        if (not isinstance(function, _FUNCTIONS) or id(function) not in module_level or function.decorator_list
                or function.args.kwarg is not None):
            continue
        spec = function.args
        accepted = {arg.arg for arg in spec.args + spec.kwonlyargs}
        for keyword in call.keywords:
            if keyword.arg not in accepted:
                close = sorted(name for name in accepted if _distance(name, keyword.arg or "") <= 2)
                hint = f" It takes `{close[0]}`." if len(close) == 1 else ""
                issues.append(_issue(
                    package, path, call.lineno, "error", "keyword-argument",
                    f"{function.name}() is defined at line {function.lineno} of this "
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


def _truth(test: ast.AST) -> Optional[bool]:
    """Whether a test that does not depend on any name holds; None for every other test."""
    if isinstance(test, ast.Constant):
        return bool(test.value)
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        odd = False
        while isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):  # any number of them, without brackets
            test, odd = test.operand, not odd
        value = _truth(test)
        return None if value is None else value is not odd
    if isinstance(test, ast.BoolOp):
        decides = isinstance(test.op, ast.Or)  # one true part decides an `or`, one false part an `and`
        values = [_truth(part) for part in test.values]
        return decides if decides in values else None if None in values else not decides
    if (isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], (ast.Eq, ast.NotEq))
            and isinstance(test.left, ast.Constant) and isinstance(test.comparators[0], ast.Constant)):
        return (test.left.value == test.comparators[0].value) is isinstance(test.ops[0], ast.Eq)
    return None


def _names_in(node: ast.AST) -> set:
    return {item.id if isinstance(item, ast.Name) else item.attr for item in ast.walk(node)
            if isinstance(item, (ast.Name, ast.Attribute))}


class _Ways:
    """The ways through the body of a method: the returns it can come to, and whether it can come to its end.

    A number says how sure it is that a place is reached: 0 on every call that
    comes to the statement before it, 1 when one test on the object must turn
    out one way, UNSURE when that is not known. None is a place that is never
    reached. Two tests may depend on each other (`if a: return`, `if not a:
    return`), and what follows a loop, a `with` or a call may never run.
    """
    UNSURE = 2

    def __init__(self, method: ast.FunctionDef):
        first = (method.args.posonlyargs + method.args.args)[:1]
        self.itself = first[0].arg if first else None  # what the method calls `self`
        self.returns: list = []
        self.breaks = False  # a break of the loop that is read was come to
        self.touched: set = set()  # names and attributes that may have another value than at the start
        self.end = self._body(method.body, 0)

    def _body(self, body: list, reached: Optional[int]) -> Optional[int]:
        for statement in body:
            if reached is None:
                break
            reached = self._after(statement, reached)
        return reached

    def _tested(self, test: ast.AST, reached: int) -> int:
        """How sure either result of *test* is: the test must be the first, and on the object as it was given."""
        names = _names_in(test) if reached == 0 else set()
        return 1 if self.itself in names and not names & self.touched else self.UNSURE

    def _touch(self, statement: ast.AST) -> None:
        """Note what a simple statement may change: what it assigns, and the object when a method of it is called."""
        for node in ast.walk(statement):
            if isinstance(node, ast.Call):
                changed = [node.func.value] if isinstance(node.func, ast.Attribute) else []
                if not isinstance(node.func, ast.Name) or node.func.id not in _BUILTIN_NAMES:
                    changed += node.args + [keyword.value for keyword in node.keywords]
                if any((_dotted_name(item) or "").split(".")[0] == self.itself for item in changed):
                    self.touched.add(self.itself)
            elif isinstance(node, (ast.Name, ast.Attribute, ast.Subscript)) and not isinstance(node.ctx, ast.Load):
                self.touched |= {node.id} if isinstance(node, ast.Name) else _names_in(node) - {self.itself}

    def _after(self, node: ast.stmt, reached: int) -> Optional[int]:
        """How sure the end of the statement *node* is, which is itself *reached*."""
        unsure = self.UNSURE
        if isinstance(node, ast.Return):
            self.returns.append(node)
            return None
        if isinstance(node, (ast.Raise, ast.Break, ast.Continue)):
            self.breaks = self.breaks or isinstance(node, ast.Break)
            return None
        if isinstance(node, ast.If):
            return self._branches(node, reached)
        if isinstance(node, ast.Assert):
            truth = _truth(node.test)
            return self._tested(node.test, reached) if truth is None else reached if truth else None
        if isinstance(node, (ast.While, ast.For, ast.AsyncFor)):
            truth = _truth(node.test) if isinstance(node, ast.While) else None
            if truth is False:
                return self._body(node.orelse, reached)
            outer, self.breaks = self.breaks, False
            self._body(node.body, unsure)
            broken, self.breaks = self.breaks, outer
            if truth:
                return unsure if broken else None
            self._body(node.orelse, unsure)
            return unsure
        if isinstance(node, _TRY):
            return self._try(node)
        if isinstance(node, (ast.With, ast.AsyncWith)):
            self._body(node.body, unsure)
            return unsure
        if isinstance(node, ast.Match):
            ends = [self._body(case.body, unsure) for case in node.cases]
            last = node.cases[-1]
            every = last.guard is None and isinstance(last.pattern, ast.MatchAs) and last.pattern.pattern is None
            return None if every and not any(ends) else unsure
        if isinstance(node, ast.Expr) and isinstance(node.value, (ast.Call, ast.Await)):
            return unsure  # it may not come back: self.fail()
        if not _known_syntax(node):
            return unsure
        self._touch(node)
        return reached

    def _branches(self, node: ast.If, reached: int) -> Optional[int]:
        ends: list = []
        while True:  # an elif chain can be longer than Python can recurse
            truth = _truth(node.test)
            if truth is None:
                reached = self._tested(node.test, reached)
            if truth is not False:
                ends.append(self._body(node.body, reached))
            if truth is True:
                break
            if len(node.orelse) != 1 or not isinstance(node.orelse[0], ast.If):
                ends.append(self._body(node.orelse, reached))
                break
            node = node.orelse[0]
        return min((end for end in ends if end is not None), default=None)

    def _try(self, node) -> Optional[int]:
        unsure = self.UNSURE
        outer, breaks = self.returns, self.breaks
        self.returns = []
        ends = [self._body(node.body, unsure)]
        if ends[0] is not None:
            ends = [self._body(node.orelse, unsure)]
        ends += [self._body(handler.body, unsure) for handler in node.handlers]
        before, broken = self.returns, self.breaks
        self.returns, self.breaks = outer, breaks
        if self._body(node.finalbody, unsure) is None:
            return None  # a finally that leaves takes the place of every return, break and exception before it
        self.returns += before
        self.breaks = self.breaks or broken
        return unsure if any(ends) else None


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
            ways = _Ways(method)
            line = min((node.lineno for node in ways.returns if node.value is None
                        or isinstance(node.value, ast.Constant) and node.value.value is None), default=0)
            told = f"{cls.name}.{method.name}() returns None here"
            if not line:
                # A body of only a docstring, `pass` or `...` is a stub, and a generator does not return None.
                if ways.end not in (0, 1) or all(
                        isinstance(node, ast.Pass) or isinstance(node, ast.Expr) and isinstance(
                            node.value, ast.Constant) for node in method.body) or any(
                        isinstance(node, (ast.Yield, ast.YieldFrom)) for node in _own_nodes(method)):
                    continue
                line = method.lineno
                told = f"{cls.name}.{method.name}() has a path to its end without a return, so it returns None"
            shown = "str()" if method.name == "__str__" else "repr()"
            issues.append(_issue(
                package, path, line, "error", "returns-none",
                f"{told}; {shown}, print() and "
                f"string formatting raise TypeError ({method.name} returned non-string)."))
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
    issues: dict = {}  # id(assigned attribute) -> the finding; a function inside another one is read twice
    for function in _nodes(tree):
        if not isinstance(function, _FUNCTIONS):
            continue
        instances: dict = {}  # name of the class -> the first statement that makes one
        # Only what this function makes itself: a helper inside it may make one after the class was changed.
        for node in sorted(_own_nodes(function), key=lambda item: getattr(item, "lineno", 0)):
            if (isinstance(node, ast.Assign) and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name) and isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Name) and node.value.func.id in imported
                    and not node.value.args and not node.value.keywords):
                instances.setdefault(node.value.func.id, node)
        for node in ast.walk(function) if instances else ():
            if not (isinstance(node, (ast.Assign, ast.AugAssign))):
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if not (isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name)):
                    continue
                cls = target.value.id
                if cls not in instances or not cls[:1].isupper() or instances[cls].lineno > node.lineno:
                    continue
                made = instances[cls]
                held = _held(tree, target.value)
                if held is None or len(held) != 1 or not isinstance(held[0], str) or (
                        _held(tree, made.value.func) != held):
                    continue  # not the imported class in both places
                name, line = made.targets[0].id, made.lineno
                generated = held[0].split(".")[1:-1] in (["msg"], ["srv"])
                issues[id(target)] = _issue(
                    package, path, node.lineno, "warning", "class-attribute",
                    f"{cls}.{target.attr} is assigned on the class, while `{name} = {cls}()` at "
                    f"line {line} made the instance this function goes on to use. The attribute is set on "
                    f"the class and not on `{name}`, so it is changed for every instance." + (
                        " On a class generated from an interface this replaces the field: setting it on an "
                        "instance and making a new one raise AttributeError from then on." if generated else ""))
    return list(issues.values())


_SCAN_LIMITS = re.compile(r"range_min(?!ut)|range_max")  # not range_minutes
_SCAN_GUARDS = re.compile(r"isfinite|isinf|isnan|\binf(?:inity)?\b|\bnan\b", re.I)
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


def _reads_scan_limits(tree: ast.AST) -> bool:
    """The code reads something called range_min or range_max, or hands it to anything but a new LaserScan."""
    words = _words(tree)
    return words.named(_SCAN_LIMITS) or any(
        "sensor_msgs.msg.LaserScan" not in (_held(tree, call.func) or ())
        for name, given in words.keywords.items() if _SCAN_LIMITS.search(name) for _value, call in given)


def _place_read(node: ast.AST) -> Optional[tuple]:
    """What a name, an attribute or an item with a plain index reads, to tell two of them apart; else None."""
    if not isinstance(node, ast.Subscript):
        dotted = _dotted_name(node)
        return None if dotted is None else (dotted,)
    base, index = _dotted_name(node.value), node.slice
    at = repr(index.value) if isinstance(index, ast.Constant) else _dotted_name(index)
    return None if base is None or at is None else (base, at)


def _excludes_nan_or_inf(tree: ast.AST) -> bool:
    """The code names isfinite, inf, nan or the like, or compares a value with itself: only NaN differs."""
    words = _words(tree)
    if words.named(_SCAN_GUARDS) or any(map(_SCAN_GUARDS.search, words.keywords)):
        return True
    for node in _nodes(tree):
        if isinstance(node, ast.Compare):
            for left, operation, right in zip([node.left] + node.comparators, node.ops, node.comparators):
                place = _place_read(left) if isinstance(operation, (ast.Eq, ast.NotEq)) else None
                if place is not None and place == _place_read(right):
                    return True
    return False


def _scan_ranges(package: Package, path: Path, tree: ast.AST) -> list:
    """LaserScan ranges are read as distances in a file that never excludes invalid readings."""
    imports_scan = any(isinstance(node, ast.ImportFrom) and node.module == "sensor_msgs.msg"
                       and any(alias.name == "LaserScan" for alias in node.names)
                       for node in _nodes(tree))
    if not imports_scan or _reads_scan_limits(tree):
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
            if _excludes_nan_or_inf(tree):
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


# What follows the name of a module that Python can import, or that a build makes one of: compiled, a stub of a
# compiled one, bytecode, and the source or the template of either.
_MODULE_FILE = re.compile(
    r"(?:\.[\w-]+)?\.(?:so|pyd)|\.(?:pyc|c|cc|cpp|cxx|f|f90|rs)|\.(?:py|pyi|pyx)(?:\.(?:in|em|j2))?")
# A path that ends in a Python file, or in the template of one.
_PYTHON_PATH = re.compile(r"(?:.*[/\\])?([^/\\]+)\.(?:py|pyx)(?:\.(?:in|em|j2))?")
# How setup.cfg and pyproject.toml bring commands of their own into the build, and how they name a module it makes.
_BUILD_COMMANDS = re.compile(r"^[ \t]*cmdclass\b|^\[(?:options|tool\.setuptools)\.cmdclass\]", re.MULTILINE)
_BUILT_MODULE = re.compile(
    r"\b(?:write_to|version_file|version-file|module-name|name)\s*=\s*[\"']([^\"'\n]*[./][^\"'\n]*)")
# CMake commands of pybind11, nanobind, SWIG, Cython, FindPython and generate_parameter_library.
_CMAKE_MODULE = re.compile(
    r"\w*(?:pybind|nanobind|cython|swig|python)\w*_(?:module|library|target)|generate_parameter_module")
_CMAKE_WRITES = {"configure_file", "add_custom_command", "file"}
_CMAKE_PYTHON_DIR = re.compile(r"(?i)\$\{\w*(?:python|site)\w*\}|(?:site|dist)-packages")
_CMAKE_SOURCES = re.compile(r"\$\{(CMAKE_CURRENT_(?:LIST|SOURCE)|\w+_SOURCE)_DIR\}")
_SETUP_LIBRARIES = sys.stdlib_module_names | {"setuptools", "distutils"}
CMAKE_LISTS = 64  # how many CMake files of a package are read for the modules it makes


def _python_file(text: str, folder: Path) -> set:
    """The module of the Python file the path *text* names, and its directories; none when it is in the sources."""
    path = _PYTHON_PATH.fullmatch(text)
    if path is None or _is_file(folder / text):
        return set()
    return {path[1], *_directories(text.removeprefix(f"{folder}/")[:path.start(1)])}


def _directories(path: str) -> set:
    """The names in *path* that a package may have: a directory made by the build is one, also without __init__.py."""
    return {name for name in re.split(r"[/\\]", path) if name.isidentifier()}


def _built_by_setup(root: Path) -> Optional[set]:
    """The modules setup.py, setup.cfg and pyproject.toml say they make; None when that is not written out.

    Read are paths of Python files that are not there yet (setuptools_scm,
    a version file) and what an Extension, or a function that is neither of
    setuptools nor of the standard library, is given: parameter_cmdclass()
    of generate_parameter_library, cythonize(). Any other word in setup.py,
    such as the name of an installed directory, says nothing about a module.
    """
    project, config = (re.sub(r"#.*", "", _read(root / name) or "") for name in ("pyproject.toml", "setup.cfg"))
    if _BUILD_COMMANDS.search(project) or _BUILD_COMMANDS.search(config):
        return None
    found = set()
    for text in _BUILT_MODULE.findall(project):
        found |= _python_file(text, root) or {text}
    tree = _parse(_read(root / "setup.py"))
    setup = _setup_call(tree) if tree is not None else None
    if tree is None or setup is None:
        return found
    names, command, moved = _assignments(tree), _keyword(setup, "cmdclass"), _keyword(setup, "package_dir")
    if isinstance(command, ast.Name):
        command = names.get(command.id, command)
    if _opaque(setup) or _keyword(setup, "cffi_modules") is not None or not (
            command is None or isinstance(command, ast.Dict) and not command.keys
            or isinstance(command, ast.Call) and any(map(_text, command.args))):
        return None  # a command of its own may write any file
    for node in _nodes(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and not isinstance(
                _parents(tree)[id(node)], ast.Expr):
            found |= _python_file(node.value, root)
        elif isinstance(node, ast.Call) and node is not setup:
            extension = _call_name(node).endswith("Extension")
            if extension or any(isinstance(item, str) and item.split(".")[0] not in _SETUP_LIBRARIES
                                for item in _held(tree, node.func) or ()):
                given = node.args + [keyword.value for keyword in node.keywords]
                if extension and (not node.args or _static_path(node.args[0], names) is None) and (
                        _static_path(_keyword(node, "name") or node, names) is None):
                    return None
                found.update(_static_path(part, names) for item in given for part in ast.walk(item)
                             if isinstance(part, (ast.Constant, ast.JoinedStr, ast.BinOp, ast.Name)))
    if isinstance(moved, ast.Dict):
        found.update(_text(key) for key in moved.keys if key is not None)
    return found - {None}


def _built_by_cmake(root: Path) -> Optional[set]:
    """The modules CMakeLists.txt, with the files it includes, makes; None when a name of one is computed."""
    found: set = set()
    project = "${PROJECT_NAME}"
    targets: dict = {}  # target -> the file name set for it
    plain: set = set()  # the targets without the prefix "lib"
    python_dirs: dict = {}  # variable -> the path in the Python directory of the install space that it holds
    seen = {root / "CMakeLists.txt"}  # the files read or to be read
    pending = [(root / "CMakeLists.txt", root)]  # with the directory its paths are relative to
    while pending:
        path, folder = pending.pop()
        text = _read(path) if _is_file(path) else ""
        commands = _cmake_commands(text) if text is not None else None
        if commands is None or len(seen) > CMAKE_LISTS:
            return None
        for command, given in commands:
            if command == "project" and given:
                project = given[0]
            given = [_CMAKE_SOURCES.sub(lambda place: str(folder if "CURRENT" in place[1] else root), item).replace(
                "${PROJECT_NAME}", project) for item in given]
            given = [re.sub(r"\$\{(\w+)\}", lambda place: python_dirs.get(place[1], place[0]), item) for item in given]
            goals = [goal for word, goal in zip(given, given[1:])
                     if word == "DESTINATION" and _CMAKE_PYTHON_DIR.search(goal)]
            into_python = command == "ament_python_install_module" or command == "install" and bool(goals)
            more = None
            if command == "ament_get_python_install_dir" and given:
                python_dirs[given[0]] = "${PYTHON_INSTALL_DIR}"
            elif command == "set" and len(given) > 1 and _CMAKE_PYTHON_DIR.search(given[1]) and len(given[1]) < 1000:
                python_dirs[given[0]] = given[1]
            if command == "add_subdirectory" and given:
                more = (folder / given[0] / "CMakeLists.txt", folder / given[0])
            elif command == "include" and given and given[0].endswith(".cmake"):
                more = (folder / given[0], folder)
            elif command == "rosidl_generate_interfaces":
                found.update(f"{project}.{kind}" for kind in ("msg", "srv", "action"))
            elif command == "ament_python_install_package" and "PACKAGE_DIR" in given[:-1]:
                into_python, given = True, ["DIRECTORY", given[given.index("PACKAGE_DIR") + 1] + "/"]
            elif command == "set_target_properties" and "PROPERTIES" in given:
                at = given.index("PROPERTIES")
                properties = dict(zip(given[at + 1::2], given[at + 2::2]))
                if "OUTPUT_NAME" in properties:
                    targets.update(dict.fromkeys(given[:at], properties["OUTPUT_NAME"]))
                plain.update(given[:at] if properties.get("PREFIX") == "" else ())
            elif command != "ament_python_install_module" and _CMAKE_MODULE.fullmatch(command) and given:
                plain.add(given[0])
            if more is not None:
                if "$" in str(more[0]) and command == "add_subdirectory":
                    return None
                if more[0] not in seen:
                    seen.add(more[0])
                    pending.append(more)
            if into_python:
                found.update(*map(_directories, goals))
            if into_python and "TARGETS" in given:
                plain.update(itertools.takewhile(lambda item: not re.fullmatch("[A-Z_]{5,}", item), given[1:]))
            elif into_python and "DIRECTORY" in given:
                for item in itertools.takewhile(lambda item: item != "DESTINATION", given[1:]):
                    if "$" in item:
                        return None  # a directory the build fills
                    found |= _directories(item.rpartition("/")[2])  # without a last slash it is installed itself
                    found.update(entry.partition(".")[0] for entry in _entries(folder / item) if _MODULE_FILE.fullmatch(
                        entry, len(entry.partition(".")[0])) or _is_dir(folder / item / entry))
            elif into_python:
                for item in itertools.takewhile(lambda item: item not in ("DESTINATION", "DESTINATION_SUFFIX"), given):
                    name = item.rpartition("/")[2]
                    if "$" in name:
                        return None  # files that a variable holds
                    stem = name.partition(".")[0]
                    found |= {stem} if _MODULE_FILE.fullmatch(name, len(stem)) else set()
            for item in given:
                made = _PYTHON_PATH.fullmatch(item)
                if made is not None and "$" in made[1] and (into_python or command in _CMAKE_WRITES):
                    return None
                found |= {made[1]} if made is not None and into_python else _python_file(item, folder)
    found.update(targets.get(target, target) for target in plain)
    return None if any("$" in target for target in plain) else found


def _entries(folder: Path) -> list:
    try:
        return os.listdir(folder)
    except (OSError, ValueError):
        return []


@functools.lru_cache(maxsize=1024)
def _built_modules(root: Path) -> Optional[frozenset]:
    """The modules, with or without the package they are in, that the build of the package at *root* makes.

    None when that is not written out. No build file is run.
    """
    made = _built_by_setup(root), _built_by_cmake(root)
    if made[0] is None or made[1] is None:
        return None
    # Of a module `demo.gen.core` the package `demo.gen` is made as well.
    return frozenset(".".join(parts[:end]) for parts in (name.split(".") for name in made[0] | made[1])
                     for end in range(len(parts), 0, -1))


@functools.lru_cache(maxsize=1024)
def _changes_its_path(init: Path) -> bool:
    """Whether the package looks for its modules in other directories too: its __init__.py changes __path__."""
    tree = _parse(_read(init))
    if tree is None:
        return False
    parents = _parents(tree)
    for node in _nodes(tree):
        if isinstance(node, ast.Call) and _call_name(node) == "declare_namespace":
            return True
        if isinstance(node, ast.Name) and node.id == "__path__":
            parent = parents[id(node)]
            read = isinstance(node.ctx, ast.Load) and (
                isinstance(parent, ast.Subscript) and isinstance(parent.ctx, ast.Load)
                or isinstance(parent, (ast.For, ast.comprehension, ast.Compare, ast.FormattedValue))
                or isinstance(parent, ast.Attribute) and parent.attr in ("copy", "count", "index")
                or isinstance(parent, ast.Call) and _call_name(parent) in (
                    _LOOKING_BUILTINS | {"list", "tuple", "iter_modules", "walk_packages"}))
            if not read:
                return True
    return False


def _may_be_module(roots: tuple, package: Package, folder: Path, name: str) -> bool:
    """Whether an import may find the module *name* in the package at *folder*, though it has no source there.

    It may be a directory (a namespace package), a file that is not read here
    (see _MODULE_FILE), or be made by the build of the package that holds
    *folder*. A file of data with the name of the module is none.
    """
    if _is_dir(folder / name) or name.endswith(("_pb2", "_pb2_grpc")) or _changes_its_path(folder / "__init__.py"):
        return True
    try:
        entries = os.listdir(folder)
    except ValueError:
        return False
    except OSError as exc:
        return exc.errno not in _ABSENT
    if any(entry.startswith(name) and _MODULE_FILE.fullmatch(entry, len(name)) for entry in entries):
        return True
    owners = [root for root in {*roots[0], package.root} if root in (folder, *folder.parents)]
    if not owners:
        return False
    owner = max(owners, key=lambda root: len(root.parts))
    made, directories = _built_modules(owner), folder.relative_to(owner).parts
    # The build may call the package by another name than its directory (package_dir=, PACKAGE_DIR).
    return made is None or name in made or any(
        f".{item}".endswith(f".{folder.name}.{name}" if item.split(".")[0] in directories else f".{name}")
        for item in made)


def _suppressed(tree: ast.AST) -> dict:
    """id(import) -> the names of the errors that the `with suppress(...)` around it takes."""
    taken: dict = {}
    for block in _nodes(tree):
        if isinstance(block, (ast.With, ast.AsyncWith)):
            errors = {_dotted_name(kind) for item in block.items if isinstance(item.context_expr, ast.Call)
                      and _call_name(item.context_expr) == "suppress" for kind in item.context_expr.args}
            for node in _own_nodes(block) if errors else ():
                taken.setdefault(id(node), set()).update(errors)
    return taken


def check_imports(roots: tuple, package: Package, path: Path, seen: Optional[dict] = None) -> list:
    """`from module import name` where the module's own source defines no such name.

    A module read from an installed distribution may be of another release
    than the one the code is written for. Such a finding is a warning that
    says so, and it is made once per package: *seen* carries what has been
    said from one file of the package to the next.

    Where two files may be the module (see _workspace_sources), neither
    defines a name that is reported. A relative import that leaves the
    package, or starts in a directory without an __init__.py, is only judged
    by the names of a module that is there.
    """
    _source, tree = _source_tree(path)
    if tree is None:
        return []
    imports = [node for node in _nodes(tree) if isinstance(node, ast.ImportFrom)]
    if not imports:
        return []
    guarded = {id(node) for block in _nodes(tree) if isinstance(block, (ast.Try, ast.If))
               for node in ast.walk(block) if isinstance(node, ast.ImportFrom)}
    suppressed = _suppressed(tree)
    loaded = {id(node) for node in getattr(tree, "body", [])}
    own = seen is None
    seen = {} if seen is None else seen
    issues = []

    def report(node: ast.ImportFrom, target: Path, key: str, workspace: str, installed: str, error: str) -> None:
        if suppressed.get(id(node), set()) & {error, "ImportError", "Exception", "BaseException"}:
            return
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
        if id(node) in guarded:
            continue  # inside try or if: an optional import is the author's choice
        parent_name, _, leaf = (node.module or "").rpartition(".")
        if node.level:
            base = path.parent
            for _ in range(node.level - 1):
                base = base.parent
            if package.root not in (base, *base.parents):
                continue
            init = (base / "__init__.py",) if base != package.root and _is_file(base / "__init__.py") else ()
            targets, above = (_workspace_sources(package.root, base.joinpath(*name.split("."))) if name else init
                              for name in (node.module, parent_name))
        else:
            targets = _module_sources(roots, node.module or "")
            above = _module_sources(roots, parent_name) if parent_name else ()
        if not targets and above:
            # The parent package can be read and has no such submodule.
            parent = above[0]
            names = _module_names(parent) if parent.name == "__init__.py" else None
            if names is not None and leaf not in names and not _may_be_module(roots, package, parent.parent, leaf):
                shown = f"`from {'.' * node.level}{node.module} import ...`"
                holder = parent_name or parent.parent.name
                report(node, parent, "", f"{shown}: the package {holder} has no module `{leaf}`",
                       f"{shown}: the installed {{release}} has no module `{leaf}`"
                       + ("" if "." not in parent_name else f" in {parent_name}"),
                       "ModuleNotFoundError")
        if not targets or path.resolve() in [target.resolve() for target in targets]:
            continue
        known = [_module_names(target) for target in targets]
        if None in known:
            continue
        defined = frozenset().union(*known)  # type: ignore[arg-type]
        target = targets[0]
        module_file = " and ".join(file.name if file.name != "__init__.py" else file.parent.name + "/__init__.py"
                                   for file in targets)
        for alias in node.names:
            if alias.name == "*" or alias.name in defined:
                continue
            if target.name == "__init__.py" and _may_be_module(roots, package, target.parent, alias.name):
                continue  # a submodule
            shown = f"`from {'.' * node.level}{node.module or ''} import {alias.name}`"
            verb = "defines" if len(targets) == 1 else "define"
            report(node, target, alias.name, f"{shown}: {module_file} {verb} no `{alias.name}`",
                   f"{shown}: {module_file} of the installed {{release}} defines no `{alias.name}`",
                   "ImportError")
    if own:
        _note_repeats(seen)
    return issues


def _node_calls(tree: ast.AST) -> list:
    """Calls with keywords of a method in RCLPY_KEYWORDS whose receiver is known to be an rclpy node.

    Either self inside a class that derives only from Node or LifecycleNode and
    does not define the method itself, or a name that holds nothing but the
    result of one rclpy.create_node(...), Node(...) or LifecycleNode(...) where
    the call reads it. A parameter of a function may hold any object.
    """
    def judged(nodes) -> list:
        return [node for node in nodes if isinstance(node, ast.Call) and node.keywords and isinstance(
            node.func, ast.Attribute) and node.func.attr in RCLPY_KEYWORDS and not _opaque(node)]

    calls = []
    for cls in _node_classes(tree):
        overridden = {node.name for node in cls.body
                      if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        for call in judged(ast.walk(cls)):
            if (_self_attribute(call.func) is not None and _call_name(call) not in overridden
                    and _self_class(tree, call.func.value) is cls):
                calls.append(call)
    for call in judged(_nodes(tree)):
        if not isinstance(call.func.value, ast.Name):
            continue
        held = _held(tree, call.func.value) or [None]
        if len(held) == 1 and isinstance(held[0], ast.Call) and _call_name(held[0]) in (
                "create_node", "Node", "LifecycleNode"):
            calls.append(call)
    return calls


def _arity(function: ast.AST, method: bool) -> Optional[tuple]:
    """(required, accepted) positional arguments and the names of the keyword-only parameters without a
    default, or None when it cannot be read."""
    if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)) or function.decorator_list:
        return None
    spec = function.args
    positional = spec.posonlyargs + spec.args
    if method:
        if not positional:
            return None
        positional = positional[1:]
    required = len(positional) - len(spec.defaults)
    return max(required, 0), (float("inf") if spec.vararg else len(positional)), [
        arg.arg for arg, default in zip(spec.kwonlyargs, spec.kw_defaults) if default is None]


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


def _timer_info_parameters(function: _Function, tree: ast.AST, package: Package, path: Path) -> list:
    """The parameters of the callback that are annotated with what may be rclpy's TimerInfo.

    Its name in this file may be an alias, an assignment or a re-export of the
    package's own modules. A name that a class body or a function around the
    callback binds may be one.
    """
    spec = function.args
    found = []
    for arg in spec.posonlyargs + spec.args + spec.kwonlyargs + [spec.vararg, spec.kwarg]:
        if arg is None or arg.annotation is None:
            continue
        owners = [_reader(tree, node) for node in ast.walk(arg.annotation)]
        if any(owner is not None and owner.kind != "module" for owner in owners) or _annotation_may_be_timer_info(
                arg.annotation, tree, package, path):
            found.append(arg)
    return found


def _names_events_executor(package: Package) -> bool:
    """The code of the package names rclpy's EventsExecutor, in whichever file: another one may spin the node."""
    if package.events_executor is None:
        package.events_executor = any(
            tree is not None and any("EventsExecutor" in name for name in _words(tree).names | _words(tree).read)
            for path in package.files if path.suffix == ".py" and "EventsExecutor" in (_read(path) or "")
            for _source, tree in [_source_tree(path)])
    return package.events_executor


def _may_run_timer(function: _Function, arity: tuple, tree: ast.AST, package: Package, path: Path) -> bool:
    """Whether some executor can call the timer callback, whose _arity() is *arity*.

    Every distribution has executors that call it with no argument. From
    Kilted on they pass a TimerInfo by keyword to the parameter annotated with
    that class (executors.py, check_argument_type), and the EventsExecutor
    passes one by position whenever there is a parameter
    (events_executor.cpp, HandleTimerReady). That last way counts when the
    callback asks for a TimerInfo, in whichever spelling, or the package names
    that executor: any other parameter is a mistake with all the rest.
    """
    required, _accepted, named = arity
    if not required and not named:
        return True
    if required + len(named) > 1:
        return False
    asked = _timer_info_parameters(function, tree, package, path)
    if named:
        return any(arg.arg in named for arg in asked)
    return bool(asked) or _names_events_executor(package)


def _callback_signatures(package: Package, path: Path, tree: ast.AST) -> list:
    """A callback whose signature no supported distribution can call."""
    issues = []
    for cls in _node_classes(tree):
        for call in ast.walk(cls):
            if not isinstance(call, ast.Call) or _opaque(call) or _self_attribute(call.func) is None:
                continue
            made_by = _call_name(call)
            spec = CALLBACK_ARGUMENTS.get(made_by)
            if spec is None or cls is not _self_class(tree, call.func.value):  # type: ignore[attr-defined]
                continue
            index, keyword, fewest, most, given = spec
            callback = _argument(call, index, keyword)
            method = _self_attribute(callback)
            function = None
            if method is not None:
                function = _method_named(tree, cls, callback, call)
            elif isinstance(callback, ast.Name):
                function = _function_named(package, path, tree, callback)
            arity = _arity(function, method is not None) if function is not None else None
            if function is None or arity is None:
                continue
            required, accepted, named = arity
            counted = required <= most and accepted >= fewest
            if counted and not named or made_by == "create_timer" and _may_run_timer(
                    function, arity, tree, package, path) or _local_receiver(call, tree, package, path):
                continue
            shown = f"self.{method}" if method is not None else callback.id  # type: ignore[union-attr]
            if counted:
                takes = f"requires the keyword-only argument{'s' if len(named) != 1 else ''} {', '.join(named)}"
            else:
                takes = ("takes no positional argument" if named else "takes no argument") if accepted == 0 else (
                    f"takes {required} required argument{'s' if required != 1 else ''}")
                takes += " besides self" if method is not None else ""
            if made_by == "create_timer":
                given += (" (only an EventsExecutor passes a TimerInfo to it)" if required == 1 and not named else
                          ", or from Kilted on with one TimerInfo")
            issues.append(_issue(
                package, path, function.lineno, "error", "callback-signature",
                f"{shown} is the callback of {made_by}() at line {call.lineno} and {takes}; rclpy calls it with "
                f"{given}, so " + (
                    "create_subscription() raises RuntimeError from Jazzy on, and the first message raises TypeError "
                    "on Humble." if made_by == "create_subscription" else "it raises TypeError.")))
    return issues


# A rate or a period in a comment: what stands before the unit, from where a number begins. It is a rate only when
# all of it is a number: `1,500 ms`, `1.5.2 Hz` and `2x50 Hz` are not read, and `imu200Hz` begins no number.
_RATE = re.compile(r"(?<![\w.,])([0-9.,](?:[eE][+-](?=[0-9])|[\w.,]){0,40}?)\s*(hz|ms)\b", re.I)
_AMOUNT = r"(?:[0-9]+(?:_[0-9]+)*(?:\.(?:[0-9]+(?:_[0-9]+)*)?)?|\.[0-9]+(?:_[0-9]+)*)(?:[eE][+-]?[0-9]+)?"
_DASHES = "-\u2212\u2013\u2014"
_RANGE = rf"[{_DASHES}~\u00b1]|\.\.+|\+/?-|\bto\b"
# What makes a rate the end of a range, a tolerance or a part of a product or a fraction: what stands before it, and
# what goes on behind it.
_JOINED = re.compile(rf"(?:(?<![\w.#-])([0-9](?:[0-9_.,]*[0-9])?)\s*(?:{_RANGE}|[/*x\u00d7]|\bor\b|\band\b)?"
                     rf"|\bbetween)\s*$|[{_DASHES}+\u00b1]$", re.I)
_GOES_ON = re.compile(rf"\s*(?:{_RANGE})\s*{_AMOUNT}(?:\s*(hz|ms)\b|(?!\s*\w))", re.I)


def _seconds(amount: str, unit: str) -> Optional[float]:
    """The period that *amount* of *unit* is; None for what is not a number above 0."""
    value = float(amount) if re.fullmatch(_AMOUNT, amount) else 0.0
    if not 0 < value < float("inf"):
        return None
    return 1.0 / value if unit.lower() == "hz" else value / 1000.0


def _timer_period(call: ast.Call, written: Union[int, float], comments: dict) -> Optional[str]:
    """A period that contradicts the rate written next to it, in the _comments() on the lines of the call.

    The first rate of the comment decides. Nothing is said when it is part of
    a range or the like, or when a later one agrees: `was 10 Hz, now 50 Hz`.
    """
    last = getattr(call, "end_lineno", call.lineno) or call.lineno
    comment = " ".join(text for line in range(call.lineno, last + 1) for text in comments.get(line, ()))
    try:
        period = float(written)
    except OverflowError:  # an integer of more than 308 digits
        return None
    said: Optional[tuple] = None  # (number, unit, period) of the first rate
    for match in _RATE.finditer(comment):
        amount, unit = match.groups()
        expected = _seconds(amount, unit)
        joined = _JOINED.search(comment, max(0, match.start() - 40), match.start())
        ongoing = _GOES_ON.match(comment, match.end())
        ranged = joined is not None or ongoing is not None and (ongoing.group(1) or unit).lower() == unit.lower()
        if said is None:
            if ranged or expected is None:
                return None
            said = amount, unit, expected
        if expected is None:
            continue
        ends = [expected]
        if joined is not None and joined.group(1):
            ends.append(_seconds(joined.group(1), unit) or expected)
        if 0.95 * min(ends) <= period <= 1.05 * max(ends):
            return None
    if said is None:
        return None
    amount, unit, expected = said
    return (f"create_timer({period:g}, ...) is a period of {period:g} seconds, but the comment "
            f"says {amount} {unit}, which is {expected:g} s. The period "
            "argument is in seconds.")


def _names_used(tree: ast.AST) -> Optional[set]:
    """(kind, name) of the topics, services and actions the module creates, or None if a name is computed."""
    used = set()
    for call in _program_nodes(tree):
        if not isinstance(call, ast.Call) or _call_name(call) not in ENDPOINTS:
            continue
        if _opaque(call):
            return None
        index, keyword, _type_at, _type_key, kind, _role = ENDPOINTS[_call_name(call)]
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


@functools.lru_cache(maxsize=4096)
def _pushed_starts(name: str, pushed: frozenset) -> frozenset:
    """The starts of the full name *name* that namespaces of *pushed* make up, in any order and number."""
    tokens, starts = tuple(token for token in name.split("/") if token) if name.startswith("/") else (), {0}
    for start in range(len(tokens)):
        if start in starts:
            starts |= {end for end in range(start + 1, len(tokens) + 1) if tokens[start:end] in pushed}
    return frozenset(_slashed("/".join(tokens[:end])) for end in starts)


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
        others |= {start + written for start in _pushed_starts(name, node.pushed)}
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


_TRIGGERS = re.compile(r"trigger_configure|trigger_activate")
_SHUTDOWN_EVENT = {"launch.events.Shutdown", "launch.events.shutdown.Shutdown"}


def _configures_itself(trees: list) -> bool:
    """The code of a node calls trigger_configure() or trigger_activate(), or may."""
    read = [_words(tree) for tree in trees]
    asked = frozenset().union(*(words.asked for words in read))
    return any(words.named(_TRIGGERS, asked) for words in read)


def _shuts_down(tree: ast.AST, event: Optional[ast.AST]) -> bool:
    """*event* is launch's Shutdown event, whatever name the file gives it."""
    held = _held(tree, event) if event is not None else None
    return held is not None and all(
        isinstance(item, ast.Call) and set(_held(tree, item.func) or ("",)) <= _SHUTDOWN_EVENT for item in held)


@functools.lru_cache(maxsize=1024)
def _manages_lifecycle(tree: ast.AST) -> bool:
    """Whether something in a launch file may configure and activate a lifecycle node.

    Which node it is for is not worked out. The text of a LogInfo and the
    description of a launch argument are only shown; every other string that
    is used may be the name of a manager, a service or a command.
    """
    names, words = _launch_names(tree), _words(tree)
    if any(marker in word for word in itertools.chain(words.read, words.keywords) for marker in LIFECYCLE_MARKERS):
        return True
    shown: set = set()
    for call in _nodes(tree):  # an outer call comes before those in it
        if not isinstance(call, ast.Call) or id(call) in shown:
            continue
        action = _launch_action_name(call, names)
        if "EmitEvent" in (action, _call_name(call)) and not _shuts_down(tree, _keyword(call, "event")):
            return True
        for text in [call] if action == "LogInfo" else [
                item.value for item in call.keywords
                if item.arg == "description" and action == "DeclareLaunchArgument"]:
            shown.update(id(item) for item in ast.walk(text))
    texts = [node.value for node in sorted(words.strings, key=lambda node: (node.lineno, node.col_offset))
             if id(node) not in shown]
    if any(marker in text for text in texts for marker in LIFECYCLE_MARKERS):
        return True
    # `ros2 lifecycle set`, in one string or in the items of a list. A verb that is not written out may be `set`.
    told = " ".join(texts).split()
    return any(word == "lifecycle" and (after == "set" or before.endswith("ros2") and after not in (
        "get", "list", "nodes")) for before, word, after in zip([""] + told, told, told[1:] + [""]))


def check_launch_against_source(package: Package, nodes: list) -> list:
    """What a launch file assumes about a node of this package, against its source."""
    issues = []
    launch_tree = {path: _source_tree(path)[1] for path in {node.file for node in nodes}}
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
        started_by = launch_tree[node.file]
        if (lifecycle and not node.lifecycle_action and started_by is not None
                and not _configures_itself([tree] + [module for _path, _source, module in (
                    program.files if program is not None else [])])
                and not _manages_lifecycle(started_by)):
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


def _imported_types(tree: ast.AST, held: Optional[list]) -> set:
    """The dotted names of the imports in *held* (see _held), when the rest only stands in for one of them.

    None is no type an endpoint can be made with, and what an `except` branch
    binds is there for a machine on which the import fails. Beside anything
    else the type is not known, and nothing is returned.
    """
    imports = {item for item in held or () if isinstance(item, str)}
    return imports if all(isinstance(item, str) or isinstance(item, ast.Constant) and item.value is None
                          or _enclosing(tree, item, (ast.ExceptHandler,)) is not None for item in held or ()) else set()


def _endpoint_type(tree: ast.AST, node: Optional[ast.AST]) -> tuple:
    """(the name of the class *node* where it is defined, else None; whether the file imports or defines it).

    A name that nothing in the file binds (a star import may bring it) is
    taken by its spelling.
    """
    held = _held(tree, node)
    names = {item.rpartition(".")[2] for item in _imported_types(tree, held)}
    if len(names) == 1:
        return names.pop(), True
    if held is not None and len(held) == 1 and not names:
        if isinstance(held[0], ast.ClassDef):
            return held[0].name, True
        if held[0] is node:
            return _type_name(node), False
    return None, False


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
    have: one of an unknown type is a candidate that is never named. Past
    *deadline* nothing is reported, and *skipped* says so: a pair not yet
    compared could be the one counterpart that rules a finding out.
    """
    endpoints = []
    unread: set = set()  # (kind, type or None) of the offers under a computed name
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
                kind_of, defined = _endpoint_type(tree, type_node)  # modules may import it under other names
                if text is None:
                    if role == "offer":
                        unread.add((kind, kind_of if defined else None))
                    continue
                endpoints.append((kind, role, _plain(text), text, kind_of, package, path, call.lineno))
    pairs = []  # an endpoint without a counterpart, and the one it may be meant for
    created_in: dict = {}  # (kind, role, plain name) -> the files that create it
    for entry in endpoints:
        created_in.setdefault(entry[:3], set()).add(entry[6])
    for kind in ("topic", "service", "action"):
        offered = _Offers(entry for entry in endpoints if entry[0] == kind and entry[1] == "offer")
        lone_uses = [e for e in endpoints if e[0] == kind and e[1] == "use" and e[4] and e[2] not in offered.names]
        for use in lone_uses:
            if _expired(deadline):
                return cut()
            near = offered.near(use, deadline)
            if near is None:
                return cut()
            if len(near) != 1 or near[0][4] is None:
                continue  # none, more than one candidate, or one of another type perhaps: not decided
            if (kind, use[4]) in unread or (kind, None) in unread:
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
        # type (None: not known) -> length -> name without its digits -> {name: the first endpoint that offers it}
        self._laid_out: dict = {}
        for entry in entries:
            plain = entry[2]
            self.names.add(plain)
            if len(plain) >= 5:
                self._laid_out.setdefault(entry[4], {}).setdefault(len(plain), {}).setdefault(
                    re.sub(r"\d", "", plain), {}).setdefault(plain, entry)

    def near(self, use: tuple, deadline: Optional[float]) -> Optional[list]:
        """The first endpoint of each name that *use* may be a typing error of, of two names at most.

        Those of an unknown type are among them.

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
        for type_name, length in itertools.product((use[4], None), range(len(plain) - 2, len(plain) + 3)):
            for digitless, names in self._laid_out.get(type_name, {}).get(length, {}).items():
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


# What the comments of a C++ file are told from: text that may hold `//` or `/*`. The quote of 1'000 opens nothing.
_CPP_TOKEN = re.compile(r"""//|/\*|(?<!\w)[0-9](?:'?[0-9A-Za-z_.])*|(?<!\w)(?:u8|[uUL])?R"([^()\\\s"]{0,16})\(|["']""")
_CPP_LITERAL = {quote: re.compile(rf"{quote}(?:[^{quote}\\\n]|\\.)*", re.S) for quote in "\"'"}  # up to its end


def _cpp_code(text: str) -> str:
    """The C++ source *text* without its comments, and a raw string without quotation marks as an ordinary one.

    Where a comment or a raw string has no end, the rest is left as it is.
    """
    kept: list = []
    at = start = 0
    while True:
        token = _CPP_TOKEN.search(text, at)
        if token is None:
            break
        opened, at = token.group(), token.end()
        if opened == "//":
            end = text.find("\n", at)
            while end > 0 and text[end - 1] == "\\":  # the comment goes on in the next line
                end = text.find("\n", end + 1)
            at = len(text) if end < 0 else end
        elif opened == "/*":
            end = text.find("*/", at)
            if end < 0:
                break
            at = end + 2
        elif opened in _CPP_LITERAL:
            literal = _CPP_LITERAL[opened].match(text, token.start())
            at = literal.end() if literal else at
            at += text.startswith(opened, at)
            continue  # one that is not closed goes to the end of its line
        elif opened.endswith("("):
            closing = f'){token.group(1)}"'
            end = text.find(closing, at)
            if end < 0:
                break
            content, at = text[at:end], end + len(closing)
            if re.search(r"""["'\\\n]""", content):
                continue
            kept += [text[start:token.start()], f'"{content}"']
            start = at
            continue
        else:
            continue  # a number
        kept += [text[start:token.start()], " "]
        start = at
    return "".join(kept) + text[start:]


def _python_code(text: str) -> str:
    """The Python source *text* without its comments."""
    lines = text.split("\n")
    for line, start, end in reversed(source_encoding.comment_spans(text)):
        lines[line - 1] = lines[line - 1][:start] + lines[line - 1][end:]
    return "\n".join(lines)


def _code_of(path, text: str) -> str:
    """*text* of the file *path* without comments, for C++ and Python; another file as it is."""
    suffix = os.path.splitext(str(path))[1].lower()
    return _python_code(text) if suffix == ".py" else _cpp_code(text) if suffix in CPP_SUFFIXES else text


@dataclass
class _Searched:
    """A file that may quote the name of an endpoint."""

    path: Path
    text: Optional[str] = None  # None until the first name needs it
    code: Optional[str] = None  # the same without comments (see _code_of), None until a name is in the text
    times: int = 0
    quoted: Optional[frozenset] = None  # the spellings that it quotes, once it was taken apart


class _Quotes:
    """Which of the *names* asked about stand between quotation marks in the files *paths*, comments left out.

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

    @staticmethod
    def _code(file: _Searched) -> str:
        if file.code is None:
            file.code = _code_of(file.path, file.text or "")
        return file.code

    def _quoted(self, text: str) -> frozenset:
        return self._ways.intersection(re.split("['\"]", text)[1:-1])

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
                    if plain in file.text and (pattern.search(file.text) or 'R"' in file.text) and pattern.search(
                            self._code(file)):
                        return True
                    continue
                file.quoted = self._quoted(file.text)
                # Without its comments a file quotes no other name, but for a raw string: R"(name)".
                if (file.quoted or 'R"' in file.text) and self._code(file) != file.text:
                    file.quoted = self._quoted(self._code(file))
            if file.quoted and not file.quoted.isdisjoint(ways) and file.path not in own:
                return True
        return False


class _Section(set):
    """The names of the fields and constants of one section of an interface definition."""

    def __init__(self) -> None:
        super().__init__()
        self.fixed: set = set()  # what an instance can only read: constants and <FIELD>__DEFAULT


def _interface_fields(definition: str) -> list:
    """The _Section of each part of a .msg, .srv or .action file."""
    sections: list = [_Section()]
    for line in definition.splitlines():
        line = line.split("#", 1)[0].strip()
        if line.startswith("---"):
            sections.append(_Section())
            continue
        if line.startswith("@optional"):  # of Lyrical and later; rosidl_adapter cuts it off in the same way
            line = line[len("@optional"):]
        kind_and_rest = line.split(None, 1)
        if len(kind_and_rest) < 2:
            continue
        name, *rest = kind_and_rest[1].split("=", 1)[0].split()[:2] or [""]
        sections[-1].add(name)
        if "=" in kind_and_rest[1]:
            sections[-1].fixed.add(name)
        elif rest:
            sections[-1].fixed.add(f"{name.upper()}__DEFAULT")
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


def _asked_attribute(call: ast.AST, function: str, parameter: str) -> Optional[str]:
    """The attribute that hasattr(parameter, 'x') or getattr(parameter, 'x', None) asks for, *function* being which."""
    if not isinstance(call, ast.Call) or call.keywords or _dotted_name(call.func) != function:
        return None
    given = call.args[2:]
    if len(call.args) < 2 or _dotted_name(call.args[0]) != parameter or (
            len(given) != 1 or not _is_none(given[0]) if function == "getattr" else given):
        return None
    return _text(call.args[1])


def _is_none(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _shown_fields(test: ast.AST, parameter: str, known: dict, absent: bool = False) -> frozenset:
    """The attributes without which *test* is certainly false (true with *absent*).

    Read are, of *parameter*, hasattr(), getattr() with None as the default,
    `in` on the names that get_fields_and_field_types() gives, and `not`,
    `and`, `or` of them. *known* keeps what was read.
    """
    while isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        test, absent = test.operand, not absent
    if (id(test), absent) in known:
        return known[id(test), absent]
    names: set = set()
    if isinstance(test, ast.BoolOp):
        if isinstance(test.op, ast.Or if absent else ast.And):
            names.update(*(_shown_fields(value, parameter, known, absent) for value in test.values))
    elif isinstance(test, ast.Compare) and len(test.ops) == 1:
        operation, other = test.ops[0], test.comparators[0]
        if _is_none(other) and isinstance(operation, ast.Is if absent else ast.IsNot):
            names.add(_asked_attribute(test.left, "getattr", parameter))
        elif isinstance(operation, ast.NotIn if absent else ast.In) and isinstance(other, ast.Call) and (
                _dotted_name(other.func) == f"{parameter}.get_fields_and_field_types"):
            names.add(_text(test.left))
    elif not absent:
        names.update(_asked_attribute(test, function, parameter) for function in ("hasattr", "getattr"))
    known[id(test), absent] = frozenset(names - {None})
    return known[id(test), absent]


def _takes_attribute_error(statement: ast.AST) -> bool:
    """A `try` whose handler for AttributeError names it and goes on, or `with suppress(AttributeError)`.

    A broad `except` is no such handler: it hides a mistyped name as well.
    """
    def names(kind: Optional[ast.AST]) -> set:
        return {_dotted_name(item) for item in (kind.elts if isinstance(kind, ast.Tuple) else [kind]) if item}

    if isinstance(statement, _TRY):
        handler = next((item for item in statement.handlers if item.type is None or names(item.type) & (
            _BROAD_ERRORS | {"AttributeError"})), None)
        return handler is not None and "AttributeError" in names(handler.type) and not any(
            isinstance(node, ast.Raise) for node in handler.body)
    return isinstance(statement, ast.With) and any(
        isinstance(item.context_expr, ast.Call) and _call_name(item.context_expr) == "suppress"
        and any("AttributeError" in names(kind) for kind in item.context_expr.args) for item in statement.items)


@dataclass(frozen=True)
class _FieldUse:
    node: ast.Attribute  # parameter.attribute
    tested: bool  # a test for the attribute keeps an object without it from coming here
    caught: bool  # the code around it handles the AttributeError


def _field_uses(function: ast.AST, parameter: str, tree: ast.AST) -> Optional[list]:
    """The _FieldUse of each parameter.attribute that reads, sets or deletes an attribute of the callback's parameter.

    The scopes nested in the callback are read as Python binds names: a
    lambda, def, class or comprehension that binds a name of its own of
    that spelling hides the parameter in its body, while its defaults,
    decorators, bases and first iterable are read where they are written.
    Annotations are never evaluated as code here, nor is the attribute of a
    bare `msg.note: str`. None when the parameter is bound again in the
    callback, or a scope in it holds syntax the binder does not read.
    """
    records = _scope_bindings(tree)
    own = records.get(id(function))
    if own is None or own.unknown or own.count.get(parameter, 0) != 1 or parameter in own.unresolvable:
        return None
    uses: list = []
    tested: Counter = Counter()  # attribute -> the tests for it that hold where the walk is
    caught = False
    known: dict = {}
    # Nodes in the order they run, and between them what changes: (attributes, 1 or -1), or the next value of *caught*.
    stack: list = []

    def under(attributes: frozenset, parts: list) -> list:
        return [(attributes, 1), *parts, (attributes, -1)] if attributes else parts

    def block(statements: list) -> list:
        """The statements; below `if not hasattr(msg, 'x'): return` the field is there."""
        steps: list = []
        shown: list = []
        for statement in statements:
            steps.append(statement)
            if isinstance(statement, ast.If) and isinstance(statement.body[-1], (
                    ast.Return, ast.Raise, ast.Continue, ast.Break)):
                shown.append(_shown_fields(statement.test, parameter, known, True))
                steps.append((shown[-1], 1))
        return steps + [(attributes, -1) for attributes in shown]

    def parts_of(node: ast.AST) -> list:
        """What *node* evaluates in the scope it is in."""
        if isinstance(node, (ast.If, ast.IfExp, ast.While)):
            holds = _shown_fields(node.test, parameter, known)
            fails = frozenset() if isinstance(node, ast.While) else _shown_fields(node.test, parameter, known, True)
            if isinstance(node, ast.IfExp):
                return [node.test, *under(holds, [node.body]), *under(fails, [node.orelse])]
            return [node.test, *under(holds, block(node.body)), *under(fails, block(node.orelse))]
        if isinstance(node, ast.BoolOp):
            steps: list = []
            shown = [_shown_fields(value, parameter, known, isinstance(node.op, ast.Or)) for value in node.values]
            for value, attributes in zip(node.values, shown):
                steps += [value, (attributes, 1)]
            return steps + [(attributes, -1) for attributes in shown]
        if isinstance(node, ast.AnnAssign):
            return [node.target, node.value] if node.value is not None else list(ast.iter_child_nodes(node.target))
        steps = []
        for name, value in ast.iter_fields(node):
            items = value if isinstance(value, list) else [value]
            items = block(items) if items and isinstance(items[0], ast.stmt) else [
                item for item in items if isinstance(item, ast.AST)]
            if name == "body" and not caught and _takes_attribute_error(node):
                items = [True, *items, False]
            steps += items
        return steps

    stack.extend(reversed(block(getattr(function, "body", []))))
    while stack:
        node = stack.pop()
        if isinstance(node, bool):
            caught = node
            continue
        if isinstance(node, tuple):
            for attribute in node[0]:
                tested[attribute] += node[1]
            continue
        inner = records.get(id(node)) if node is not function else None
        if inner is not None:
            if inner.unknown:
                return None
            if isinstance(node, ast.Lambda) or isinstance(node, _FUNCTIONS):
                outside = node.args.defaults + [item for item in node.args.kw_defaults if item is not None]
                body = [node.body] if isinstance(node, ast.Lambda) else block(node.body)
                outside += [] if isinstance(node, ast.Lambda) else node.decorator_list
            elif isinstance(node, ast.ClassDef):
                outside = [*node.decorator_list, *node.bases]
                outside.extend(keyword.value for keyword in node.keywords)
                body = block(node.body)
            else:
                first = node.generators[0]
                outside = [first.iter]
                body = [first.target] + first.ifs + [part for generator in node.generators[1:] for part in (
                    [generator.target, generator.iter] + generator.ifs)]
                shown = frozenset().union(*(_shown_fields(test, parameter, known) for generator in node.generators
                                            for test in generator.ifs))
                body += under(shown, [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt])
            if caught and isinstance(node, _FUNCTIONS + (ast.Lambda, ast.GeneratorExp)):
                body = [False, *body, True]  # its body runs later, where the `try` does not guard it
            stack.extend(reversed(outside + (body if parameter not in inner.local else [])))
            continue
        if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                and node.value.id == parameter):
            uses.append(_FieldUse(node, tested[node.attr] > 0, caught))
        stack.extend(reversed(parts_of(node)))
    return sorted(uses, key=lambda use: (use.node.lineno, use.node.col_offset))


def check_interface_fields(packages: list, package: Package, path: Path, names: frozenset = frozenset(),
                           unit: Optional[Path] = None, workspaces: tuple = ()) -> list:
    """What a callback reads, sets or deletes on its message although the generated class does not allow it.

    *packages* are those of the package's workspace; *names*, *unit* and
    *workspaces* are passed on to _find_interface.
    """
    source, tree = _source_tree(path)
    if tree is None or source is None or "rclpy" not in source:
        return []
    issues = []

    # Many subscriptions of a file may share a callback and a type: each is read once.
    @functools.lru_cache(maxsize=None)
    def interface(package_name: str, kind: str, name: str) -> tuple:
        return _find_interface(packages, package_name, kind, name, names, unit, workspaces)

    @functools.lru_cache(maxsize=None)
    def field_uses(function: ast.AST, parameter: str) -> Optional[list]:
        return _field_uses(function, parameter, tree)

    @functools.lru_cache(maxsize=None)
    def interface_stars(kind: str) -> dict:
        """package -> the place of `from <package>.<kind> import *` in the module body."""
        return {star.module.partition(".")[0]: place for place, star in _module_order(tree)[1]
                if not star.level and star.module and star.module.partition(".")[2] == kind}

    def interface_type(node: Optional[ast.AST], kind: str) -> Optional[tuple]:
        """(package, name) of the one message or service type *node* holds, else None."""
        held, read = _follow(tree, node)
        imports = _imported_types(tree, held)
        parts = imports.pop().split(".") if len(imports) == 1 else []
        if len(parts) != 3 or parts[1] != kind or not parts[0]:
            return None
        brought, _unread = _star_names(package, path, tree)
        others = interface_stars(kind)
        for name, bound in _bound_at(tree, read) if brought or others else ():
            if brought.get(name, -2) >= bound or len(others) > NAMES_FOLLOWED or any(
                    place >= bound and interface(other, kind, name)[0] is not None for other, place in others.items()):
                return None  # a star import below it has a type of that name too
        return parts[0], parts[2]

    for cls in _nodes(tree):
        if not isinstance(cls, ast.ClassDef):
            continue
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
            known = interface_type(type_node, kind)
            if known is None:
                continue
            method = _method_named(tree, cls, _argument(call, 2, "callback"), call)
            if not isinstance(method, _FUNCTIONS) or method.decorator_list or method.args.vararg:
                continue
            sections, origin = interface(known[0], kind, known[1])
            parameters = [arg.arg for arg in method.args.posonlyargs + method.args.args][1:]
            if sections is None or len(sections) != (1 if kind == "msg" else 2) or len(
                    parameters) < len(sections):
                continue
            for parameter, fields, part in zip(parameters, sections, ("request", "response")):
                uses = field_uses(method, parameter)
                for use in uses or []:
                    attribute, context = use.node.attr, use.node.ctx
                    if attribute.startswith("_"):
                        continue
                    fixed = attribute in fields.fixed or attribute in INTERFACE_MEMBERS
                    exists = fixed or attribute in fields
                    if use.caught or (not isinstance(context, ast.Del) and (
                            not fixed or isinstance(context, ast.Load)) if exists else use.tested):
                        continue
                    what = (f"{known[0]}/{kind}/{known[1]}" if kind == "msg"
                            else f"the {part} of {known[0]}/{kind}/{known[1]}")
                    told = (f"{what} has no field '{attribute}' (it has: {', '.join(sorted(fields)) or 'none'})"
                            if not exists else
                            f"'{attribute}' belongs to the class of {what}, and an instance can only read it"
                            if fixed else f"a field of {what} cannot be deleted")
                    issues.append(_issue(
                        package, path, use.node.lineno, "error", "interface-field",
                        f"'{parameter}.{attribute}': {told}; this line raises "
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
    _module_sources.cache_clear()
    _module_names.cache_clear()
    _built_modules.cache_clear()
    _changes_its_path.cache_clear()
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
        entries = _entry_files(package)
        for path in package.files:
            if _expired(deadline):
                break
            # A *_launch.py file of another directory is also a module of the package, and may hold a node.
            if path.suffix == ".py" and path.name != "setup.py" and not _launch_by_place(
                    path.relative_to(package.root)):
                issues.extend(check_node_source(package, path))
                issues.extend(check_interface_fields(members, package, path, every, unit, workspaces))
            if path.suffix == ".py" and path.name != "setup.py" and (
                    path in entries or not _is_test(path.relative_to(package.root))):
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
    if hasattr(sys.stdout, "reconfigure"):  # a name in the workspace may hold what the terminal cannot show
        sys.stdout.reconfigure(errors="backslashreplace")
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
