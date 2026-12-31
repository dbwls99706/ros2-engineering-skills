#!/usr/bin/env python3
"""Skills 2.0 PreToolUse Hook — Pre-execution validation for ros2-engineering-skills.

This hook runs before tool invocations during skill execution. It provides
context-aware warnings when the user's actions may conflict with ROS 2
engineering best practices defined in the skill.

Modes:

* **Event mode** (default, no arguments): consumes a Claude Code PreToolUse
  payload from stdin (or the ``TOOL_NAME``/``TOOL_INPUT`` env fallback) and
  checks the tool input. Without a payload there is nothing to check and the
  result is an empty pass — this mode is NOT a workspace scanner.
* **Manual mode** (``--file`` and/or ``--command``): for platforms without
  Claude Code hooks. ``--file`` checks the named source files for
  anti-patterns; ``--command`` inspects a shell command string for dangerous
  patterns. The command string is analyzed only — it is NEVER executed.
  Both options may be combined; all issues are aggregated into one report.

Scope and limits — read before relying on this:

* The Bash dangerous-command checks below are best-effort sanity guards
  intended to catch obvious accidents like a literal ``rm -rf /``. They are
  *not* a security boundary. Variable expansion (``rm -rf $X``), a path
  built by command substitution (``rm -rf $(echo /)``), aliasing, a
  ``git -c alias.x='!...'`` shell alias, and a script that is run later all
  get past them. Treat any code path that depends on these checks for
  safety as broken.
* For a POSIX shell command the patterns are refined by reading the command
  structure. Literal arguments of ``grep``, ``rg``, ``echo`` and ``printf``
  that stay on the terminal or go through plain filters are data, so
  ``grep 'rm -rf /' notes.md`` is not refused. A command that would run is
  refused wherever it sits: inside ``bash -c '...'``, ``ssh host '...'``,
  ``$(...)``, a subshell, after ``sudo`` or ``xargs``, or as the text a
  literal ``echo`` pipes into a shell or writes to a file. When the command
  cannot be read completely the pattern verdict stands unchanged.
* ROS 2 commands that can move hardware or change a motion gate
  (``ros2 topic pub /cmd_vel``, a navigation goal, a controller switch, an
  e-stop reset, a velocity limit) are reported as warnings with
  ``category: actuation``. They never block and are not a safety function:
  the check matches names, reads POSIX shell syntax only, and ignores any
  command that does not contain the literal text ``ros2``. Syntax it cannot
  interpret is listed in ``checks_skipped`` rather than treated as clean.
  ``ROS2_SKILL_ACTUATION=off`` disables it; ``ask`` is handled by the Claude
  adapter (``claude_hook.py``), not here.
* In event mode the anti-pattern checks run only for a file with confirmed
  ROS context (see ``_has_ros_context``); manual ``--file`` checks whatever
  it is given.
* The anti-pattern checks scan source for common ROS 2 mistakes. The
  ``global`` statement and the deprecated launch_ros keywords (``node_name=``
  and the like, launch files only) are read from the Python syntax tree,
  which leaves out docstrings, comments, strings, C/C++ files (``global`` is
  not a C or C++ keyword) and keywords passed to anything other than
  launch_ros's Node, LifecycleNode or ComposableNodeContainer (and, for
  ``node_name=`` and ``node_namespace=``, ComposableNode). For an Edit
  the file is rebuilt with the edit applied and only the lines the edit
  wrote are reported, for every pattern. Where no syntax tree can be had, a narrower
  one-line pattern decides; a judgement that cannot be made is not made.
  An edit fragment checked on its own shows no call around keywords it
  cuts out of one: ``node_name='x',`` parses as an assignment, and
  ``output=out, node_name=name`` as a chained one. A fragment whose tree is
  only such assignments, a comma after each but the last, is read as
  keywords of a call outside it. The calls a fragment does show are
  resolved with the imports of the file it goes into. Where that file has
  no syntax tree (it does not parse, is missing, too large or cannot be
  decoded), only what the fragment shows decides: the names it binds and
  launch spellings such as ``Node`` and ``launch_ros.actions.Node``. A call
  through an alias such as ``RosNode`` that such a file imports is then
  not reported.
  The other patterns are matched as text. They skip single-line comments
  (``#`` in Python, ``//`` in C/C++, both for unknown extensions) but do
  *not* skip Python triple-quoted strings, so a docstring mentioning
  ``time.sleep()`` will produce a warning.

Exit codes differ by mode, because the two modes answer to different
contracts:

* **Event mode** speaks Claude Code's hook protocol. Only exit code **2**
  blocks a tool call — the docs are explicit that "Claude Code treats exit
  code 1 as a non-blocking error and proceeds with the action". On exit 2
  the reason is written to **stderr**, which is the channel Claude Code
  reads, and nothing is written to stdout: this module's JSON report is
  its own shape rather than the documented hook-output schema, and pairing
  unrecognized JSON with a blocking exit is the combination that can be
  downgraded to non-blocking.

    0 — No blocking issues found (JSON report on stdout)
    2 — Blocking issue detected; the tool call is refused (reason on stderr)

* **Manual mode** is an ordinary CLI, where a non-zero exit means "issues
  found" in the usual Unix sense.

    0 — No blocking issues found
    1 — Blocking issue detected
"""

import argparse
import ast
import bisect
import functools
import json
import os
import re
import shlex
import sys
import textwrap
import time
import warnings
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import source_encoding
    try:
        # Resolves a call's callee through the file's imports, so that only
        # launch_ros's Node family counts for the deprecated keywords.
        import launch_validator
    except ImportError:  # pragma: no cover - ships next to this file
        launch_validator = None  # type: ignore[assignment]
finally:
    sys.path.pop(0)


# Patterns that indicate potential ROS 2 anti-patterns in code being written.
#
# Optional fields per entry:
#   pattern_flags  - extra `re` flags (e.g. re.MULTILINE). Default 0.
#   file_filter    - callable(filename) -> bool; if present, regex only runs
#                    when the filter returns True. Default: applies to all
#                    checkable files. Use to scope launch-only or
#                    ROS-specific patterns to where they are real signals.
#   distro_filter  - callable(ros_distro) -> bool, where ros_distro is the
#                    lower-cased ROS_DISTRO of the environment ('' when
#                    unset); if present, regex only runs when the filter
#                    returns True. Use for advice that is wrong on older
#                    distributions.
#   ast_check      - callable(_Code, context=None) -> [(first line, last
#                    line)] of the findings, or None when it cannot decide;
#                    the _Code holds the Python syntax tree as `tree`. Where the text parses as Python this
#                    decides instead of `pattern`, which then serves only
#                    text that does not. For an edit fragment, `context` is a
#                    callable that gives the import names of the file the
#                    fragment goes into, or None when that has no syntax tree.
#   ast_cut        - callable(Python syntax tree) -> [(first line, last
#                    line)] of the findings in an edit fragment that is only
#                    keyword arguments cut out of a call (_ast_cut_keyword),
#                    added to those of ast_check for a fragment.
#
# `message` is a string, or a callable(ros_distro) -> str for advice whose
# wording depends on whether the distribution is known.

# ROS_AUTOMATIC_DISCOVERY_RANGE arrived in Iron, which also deprecated
# ROS_LOCALHOST_ONLY. On the earlier distributions the deprecated variable is
# the only way to confine discovery, so recommending its replacement there
# would make a follower open the robot's DDS traffic to the network.
_LOCALHOST_ONLY_STATUS = {
    'foxy': 'current', 'galactic': 'current', 'humble': 'current',
    'iron': 'deprecated', 'jazzy': 'deprecated',
    'kilted': 'removed', 'lyrical': 'removed', 'rolling': 'removed'}
_LOCALHOST_ONLY = 'ROS_LOCALHOST_ONLY is deprecated since Iron'


def _localhost_only_message(distro):
    """The advice, which holds for each value: only 1 confined discovery, and a 0 is not judged by its text.

    An unset ROS_DISTRO is common in editors and CI, and telling a Humble or
    Foxy project to switch would open its discovery, so nothing is prescribed
    for a distribution that is not known.
    """
    status = _LOCALHOST_ONLY_STATUS.get(distro)
    if status == 'deprecated':
        return (_LOCALHOST_ONLY + ' but still read, and only 1 confines discovery: replace a 1 with '
                'ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST. Do not do that for a 0, which leaves discovery open '
                'and only cancels an inherited 1')
    if status == 'removed':
        return (_LOCALHOST_ONLY + ' and was removed in Kilted, so it has no effect. Where 1 was meant to confine '
                'discovery, set ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST. Do not do that for a 0, which left '
                'discovery open')
    return (_LOCALHOST_ONLY + ' in favor of ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST, but on Humble and earlier '
            'it is the only way to confine discovery. ROS_DISTRO '
            + ('names no distribution this check knows' if distro else 'is not set')
            + ': confirm the target distribution before changing it')


def _ros_distro():
    return os.environ.get('ROS_DISTRO', '').strip().lower()


ANTIPATTERN_CHECKS = [
    {
        'pattern': r'time\.sleep\s*\(',
        'message': ('time.sleep() inside a callback blocks its executor thread; '
                    'prefer a node timer there. A sleep outside callbacks, such as '
                    'in main() or a test, is not inherently an anti-pattern'),
        'severity': 'warning',
    },
    {
        'pattern': r'spin_until_future_complete\s*\(',
        'message': ('Calling spin_until_future_complete() inside a callback can '
                    'deadlock depending on executor and callback-group '
                    'configuration. Check the execution context; a call from '
                    'main() is not inherently an anti-pattern'),
        'severity': 'warning',
    },
    {
        # `global` is a Python statement (Python reference, "The global
        # statement"); it is not a C or C++ keyword. The syntax tree finds it;
        # text that does not parse falls back to a whole line in statement
        # form, so a docstring sentence ("global frame is map"), a block
        # comment or `global` followed by a line break is not taken for one.
        'pattern': (r'^[ \t]*global[ \t]+[^\W\d]\w*(?:[ \t]*,[ \t]*[^\W\d]\w*)*'
                    r'[ \t]*(?:[;#][^\n]*)?$'),
        'pattern_flags': re.MULTILINE,
        'ast_check': lambda code, context=None: _ast_globals(code),
        'message': 'Global variables break composition — store state as class members',
        'severity': 'warning',
        'file_filter': lambda fp: not _is_cpp_file(fp),
    },
    {
        'pattern': r'ROS_LOCALHOST_ONLY',
        'message': _localhost_only_message,
        'severity': 'warning',
        'distro_filter': lambda distro: _LOCALHOST_ONLY_STATUS.get(distro) != 'current',
    },
    {
        'pattern': r'(?<![\w.])node_executable[ \t]*=(?!=)',
        'ast_check': lambda code, context=None: _ast_node_keyword(code, 'node_executable', _NODE_KINDS, context),
        'ast_cut': lambda tree: _ast_cut_keyword(tree, 'node_executable'),
        'message': 'node_executable is deprecated — use executable instead',
        'severity': 'warning',
        # Deprecated launch_ros kwarg — only meaningful inside a launch file.
        # Other Python code may legitimately have an attribute/kwarg of the
        # same name (e.g. a dataclass `node_executable: str = ...`). In the
        # syntax tree only a keyword of a call that resolves to launch_ros's
        # Node, LifecycleNode or ComposableNodeContainer counts.
        'file_filter': lambda fp: _is_launch_file(fp),
    },
    {
        'pattern': r'(?<![\w.])node_name[ \t]*=(?!=)',
        'ast_check': lambda code, context=None: _ast_node_keyword(code, 'node_name', _NAMED_KINDS, context),
        'ast_cut': lambda tree: _ast_cut_keyword(tree, 'node_name'),
        'message': 'node_name is deprecated — use name instead',
        'severity': 'warning',
        'file_filter': lambda fp: _is_launch_file(fp),
    },
    {
        'pattern': r'(?<![\w.])node_namespace[ \t]*=(?!=)',
        'ast_check': lambda code, context=None: _ast_node_keyword(code, 'node_namespace', _NAMED_KINDS, context),
        'ast_cut': lambda tree: _ast_cut_keyword(tree, 'node_namespace'),
        'message': 'node_namespace is deprecated — use namespace instead',
        'severity': 'warning',
        'file_filter': lambda fp: _is_launch_file(fp),
    },
]
# The launch_ros actions that are Node or derive from it
# (docs/sources.json: launch-ros-actions-exports).
_NODE_KINDS: tuple[str, ...] = ('node', 'lifecycle_node', 'composable_node_container')
# ComposableNode takes name= and namespace= keyword-only with no **kwargs, so
# node_name= and node_namespace= raise TypeError there as well
# (docs/sources.json: launch-ros-composable-node-keywords-*).
_NAMED_KINDS: tuple[str, ...] = _NODE_KINDS + ('composable_node',)
_PARSE_ERRORS = (SyntaxError, ValueError, RecursionError, MemoryError)


class _Code:
    """A Python text under check, parsed when first asked and gone through once for all that read it.

    It lasts as long as the check. *dedent* is that of _python_tree.
    """

    def __init__(self, text, dedent=True):
        self.text = source_encoding.strip_bom(text)
        self._dedent = dedent

    @functools.cached_property
    def tree(self):
        """The syntax tree, None when the text does not parse."""
        return _python_tree(self.text, self._dedent)

    @functools.cached_property
    def statements(self):
        """Every `global` statement, call and import, in the order of ast.walk()."""
        return [node for node in ast.walk(self.tree)
                if isinstance(node, (ast.Global, ast.Call, ast.Import, ast.ImportFrom))]


def _ast_globals(code):
    """(first, last line) of every `global` statement."""
    return [(node.lineno, getattr(node, 'end_lineno', None) or node.lineno)
            for node in code.statements if isinstance(node, ast.Global)]


@functools.lru_cache(maxsize=1)
def _call_names(tree, context):
    """The import names that resolve the calls of *tree* (_ast_node_keyword), built once for all its keywords."""
    return launch_validator.import_names(tree, context() if context is not None else None)


def _ast_node_keyword(code, keyword, kinds, context=None):
    """(first, last line) of *keyword*= passed to a launch_ros action of *kinds*; None without the resolver.

    *context* is given when *code* is an edit fragment: a callable that gives
    the import names of the file the fragment goes into (_names_on_disk). With
    the fragment's own they resolve the fragment's calls; where it gives
    None, the fragment's own names and the launch spellings decide alone.
    """
    if launch_validator is None:
        return None
    calls = [(node, item) for node in code.statements if isinstance(node, ast.Call)
             for item in node.keywords if item.arg == keyword]
    if not calls:
        return []
    names = _call_names(code.tree, context)
    found = []
    for node, item in calls:
        if launch_validator.action_kind(node, names) in kinds:
            line = getattr(item, 'lineno', None) or node.lineno
            found.append((line, getattr(item, 'end_lineno', None) or line))
    return found


def _cut_keywords(node):
    """The keyword names (ast.Name) of a line of keyword arguments as Python parses it; None for any other statement.

    ``k1=v1`` parses as an assignment to the name k1. ``k1=v1, k2=v2`` parses
    as the chained assignment ``k1 = (v1, k2) = v2`` when v1 is a name, an
    attribute or a subscript: each target after the first is a pair, not
    starred and not in parentheses, that ends in the next keyword's name.
    """
    if not isinstance(node, ast.Assign) or not isinstance(node.targets[0], ast.Name):
        return None
    keywords = [node.targets[0]]
    for target in node.targets[1:]:
        if not (isinstance(target, ast.Tuple) and len(target.elts) == 2 and isinstance(target.elts[1], ast.Name)
                and not isinstance(target.elts[0], ast.Starred) and _ends_at(target, target.elts[1])):
            return None
        keywords.append(target.elts[1])
    return keywords


def _ends_at(outer, inner):
    """*outer* ends where *inner* does: a tuple that ends at its last name has no closing parenthesis."""
    return (getattr(outer, 'end_lineno', None), getattr(outer, 'end_col_offset', None)) == (
        getattr(inner, 'end_lineno', None), getattr(inner, 'end_col_offset', None))


def _ast_cut_keyword(tree, keyword):
    """(first, last line) of *keyword*= in a fragment that is only keyword arguments cut out of a call.

    Cut out of a call, lines such as ``package='x',`` and ``node_name=n,
    output=o`` parse as assignments (_cut_keywords), every one but the last
    of a one-element tuple (the comma between arguments). Any other statement
    makes the fragment code of its own, which ast_check has read: a function
    default, a lambda, a variable that the next statement uses.
    """
    body = tree.body
    found = []
    for index, node in enumerate(body):
        keywords = _cut_keywords(node)
        if keywords is None:
            return []
        if index < len(body) - 1 and not (isinstance(node.value, ast.Tuple) and len(node.value.elts) == 1):
            return []
        found.extend((name.lineno, getattr(name, 'end_lineno', None) or name.lineno)
                     for name in keywords if name.id == keyword)
    return found


def _python_tree(text, dedent=True):
    """The syntax tree of *text* (or of *text* dedented, for an indented fragment); None if neither parses."""
    for candidate in ((text, textwrap.dedent(text)) if dedent else (text,)):
        try:
            return ast.parse(candidate)
        except _PARSE_ERRORS:
            continue
    return None


def _is_launch_file(filepath):
    """Both official Python launch naming conventions."""
    return filepath.endswith('.launch.py') or filepath.endswith('_launch.py')


# File extensions that should be checked
CHECKABLE_EXTENSIONS = {'.py', '.cpp', '.hpp', '.h', '.cc', '.cxx'}


_CPP_EXTENSIONS = ('.cpp', '.hpp', '.h', '.cc', '.cxx')


def _is_cpp_file(filename):
    return filename.endswith(_CPP_EXTENSIONS)


def _comment_markers(filename):
    """Pick single-line comment markers appropriate for the file's language.

    Treating ``//`` as a comment in Python would make floor division
    (``total // 2``) suppress real matches later on the same line, so
    Python files only honour ``#``. C/C++ files only honour ``//``
    (``#`` starts a preprocessor directive there, which is code).
    Unknown extensions keep the conservative both-markers behaviour.
    """
    if filename.endswith('.py'):
        return ('#',)
    if filename.endswith(_CPP_EXTENSIONS):
        return ('//',)
    return ('#', '//')


def _is_in_comment(content, pos, markers=('#', '//')):
    """Heuristically check if a position falls inside a single-line comment.

    This reduces false positives from anti-pattern regex checks that match
    inside inline comments or docstring-style comment lines.  The heuristic
    is intentionally conservative: it only skips matches clearly inside
    single-line comments (see ``_comment_markers`` for which markers apply
    per language).  It does NOT skip string literals, because code like
    ``os.environ["ROS_LOCALHOST_ONLY"]`` is real usage even though the
    variable name appears adjacent to quotes.
    """
    line_start = content.rfind('\n', 0, pos) + 1

    # Single-line comment: if the first marker on the line is
    # before the match position, the match is in a comment.
    for marker in markers:
        idx = content.find(marker, line_start, pos + len(marker) - 1)
        if idx != -1:
            # Make sure the '#' isn't inside a string on that line
            # by checking that there's no odd number of quotes before it
            prefix = content[line_start:idx]
            in_str = False
            for q in ('"', "'"):
                if len(re.findall(r'(?<!\\)' + q, prefix)) % 2 == 1:
                    in_str = True
                    break
            if not in_str:
                return True

    return False


# --- ROS context -----------------------------------------------------------
#
# The plugin hook runs on every source file a session writes, in every
# project. The anti-pattern advice is only true of ROS 2 code, so event mode
# applies it only where ROS context is established by one of:
#
#   1. an unambiguous ROS import or include in the text being written (for an
#      Edit, in the lines it writes as the edited file has them);
#   2. a valid ROS package manifest in the file's directory or above it;
#   3. such an import or include in the first _CONTEXT_HEAD_BYTES of the file
#      already on disk (an Edit fragment rarely repeats the imports).
#
# The import statements of a Python file are read from its syntax tree: their
# order does not matter, and text in a docstring or a string is no import. Text
# that does not parse is read line by line, without its comments and strings.
#
# Anything else is skipped: an unconfirmed context gets no advice rather than
# advice that may be wrong. `from launch import ...` and names starting with
# `ament_` are deliberately not evidence on their own - neither is unique to
# ROS. A launch-named file may additionally use a `launch` import.
_ROS_PY_MODULES = frozenset(
    ('rclpy', 'launch_ros', 'ament_index_python', 'rcl_interfaces', 'rosbag2_py', 'rosidl_runtime_py'))
_LAUNCH_PY_MODULES = frozenset(('launch', 'launch_ros', 'launch_xml', 'launch_yaml', 'launch_testing'))
_INTERFACE_PACKAGE = re.compile(r'\w+_(?:msgs|interfaces)')
_INTERFACE_KINDS = frozenset(('msg', 'srv', 'action'))
# A text without one of these words has no such import, and is not parsed to find that out.
_ROS_PY_WORD = re.compile('|'.join(sorted(_ROS_PY_MODULES)) + r'|_(?:msgs|interfaces)\b')
# Comments and strings. One that is not closed ends with the text (triple quotes) or with its line.
_PY_NO_CODE = re.compile(
    r'#[^\n]*'
    r'|"""(?:[^"\\]|\\.|"(?!""))*(?:"""|\\?\Z)'
    r"|'''(?:[^'\\]|\\.|'(?!''))*(?:'''|\\?\Z)"
    r'|"(?:[^"\\\n]|\\.)*"?'
    r"|'(?:[^'\\\n]|\\.)*'?", re.DOTALL)
# An import at the start of a line, behind the header of a block on that line,
# or behind a semicolon. A line that continues another one starts nothing.
_PY_IMPORT = re.compile(
    r'(?:^(?<!\\\n)(?:[ \t\f]*(?:try|else|finally|if|elif|except|with)\b[^\n;]*?:)?|;)(?:[ \t\f]|\\\n)*'
    r'(?:import(?:[ \t\f]|\\\n)+(?P<modules>(?:[^\n;\\]|\\\n)*)'
    r'|from(?:[ \t\f]|\\\n)+(?P<package>\w[\w.]*)'
    r'(?:(?:[ \t\f]|\\\n)+import\b(?P<names>(?:[^\n;\\]|\\\n)*))?)', re.MULTILINE)
_PY_LISTED_NAME = re.compile(r'(?:^|,)[\s\\(]*([\w.]+)')
_ROS_CPP_MARKER = re.compile(
    r'^[ \t]*#[ \t]*include[ \t]*[<"]'
    r'(?:(?:rclcpp(?:_lifecycle|_action|_components)?|rclc(?:_lifecycle|_parameter)?'
    r'|rcl|rcutils|rmw|ament_index_cpp)/'
    r'|\w+_(?:msgs|interfaces)/(?:msg|srv|action)/)',
    re.MULTILINE)
_CONTEXT_HEAD_BYTES = 64 * 1024
_MANIFEST_MAX_BYTES = 256 * 1024
_ANCESTOR_LIMIT = 8


def _is_ros_module(module, names=(), launch=False):
    """Whether `import module`, or `from module import names`, is an unambiguous ROS 2 import.

    *launch* says that the file is named as a launch file.
    """
    package, _, rest = module.partition('.')
    if package in _ROS_PY_MODULES or (launch and package in _LAUNCH_PY_MODULES):
        return True
    kinds = [rest.partition('.')[0]] if rest else names
    return _INTERFACE_PACKAGE.fullmatch(package) is not None and not _INTERFACE_KINDS.isdisjoint(kinds)


def _python_imports(code):
    """(module, names, first line, last line) of each import; names is empty for `import module`.

    Relative imports are left out: they name no ROS 2 package.
    Without a syntax tree the import statements are found in the text.
    """
    if code.tree is not None:
        for node in code.statements:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    yield alias.name, (), node.lineno, node.end_lineno or node.lineno
            elif isinstance(node, ast.ImportFrom) and not node.level:
                names = [alias.name for alias in node.names]
                yield node.module or '', names, node.lineno, node.end_lineno or node.lineno
        return
    # What a comment or string leaves is its line breaks, so that each line keeps its number.
    text = _PY_NO_CODE.sub(lambda match: '\n' * match.group().count('\n') + '""', code.text)
    line, counted = 1, 0
    for match in _PY_IMPORT.finditer(text):
        line += text.count('\n', counted, match.start())
        counted = match.start()
        last = line + match.group().count('\n')
        if match.group('modules') is not None:
            for module in _PY_LISTED_NAME.findall(match.group('modules')):
                yield module, (), line, last
        else:
            yield match.group('package'), _PY_LISTED_NAME.findall(match.group('names') or ''), line, last


def _has_ros_marker(text, filename='', code=None, counts=None):
    """True when *text* carries an unambiguous ROS 2 import or include.

    *code* is the _Code of *text*, when the caller reads it too. *counts*, when
    given, is a callable(first line, last line) that says whether an import or
    include there counts.
    """
    if not text:
        return False
    text = source_encoding.strip_bom(text)  # a byte order mark is not part of the first line
    ext = os.path.splitext(filename)[1] if filename else ''
    if ext != '.py':
        line, counted = 1, 0
        for match in _ROS_CPP_MARKER.finditer(text):
            line += text.count('\n', counted, match.start())
            counted = match.start()
            if counts is None or counts(line, line):
                return True
        if ext in _CPP_EXTENSIONS:
            return False
    launch = _is_launch_file(filename)
    if not _ROS_PY_WORD.search(text) and not (launch and 'launch' in text):
        return False
    return any(_is_ros_module(module, names, launch) and (counts is None or counts(first, last))
               for module, names, first, last in _python_imports(code or _Code(text)))


def _is_ros_package_manifest(path):
    """True for a package.xml that declares an ament build, not merely the name."""
    try:
        if not os.path.isfile(path) or os.path.getsize(path) > _MANIFEST_MAX_BYTES:
            return False
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError, ValueError, LookupError):
        return False
    if root.tag.rsplit('}', 1)[-1] != 'package':
        return False
    # The names in the namespace of the root, as hook_contract.manifest_tag reads them.
    names = {space + tag for space in ('', root.tag[:-len('package')]) for tag in ('buildtool_depend', 'build_type')}
    declared = [node.text for node in root.iter() if node.tag in names]
    return any(isinstance(text, str) and text.strip().startswith('ament_')
               for text in declared)


def _ros_package_above(path, stop_dir=''):
    """True when the file sits in, or below, a valid ROS package directory.

    The manifest is looked up on disk from the file's own directory upwards,
    so it is found whether or not this session touched it. The walk ends at
    *stop_dir* when that is an ancestor, and after _ANCESTOR_LIMIT levels
    otherwise.
    """
    current = os.path.dirname(os.path.abspath(path))
    stop = os.path.abspath(stop_dir) if stop_dir else ''
    if stop:
        try:
            if os.path.commonpath([current, stop]) != stop:
                stop = ''
        except ValueError:  # different drives
            stop = ''
    for _ in range(_ANCESTOR_LIMIT):
        if _is_ros_package_manifest(os.path.join(current, 'package.xml')):
            return True
        parent = os.path.dirname(current)
        if current == stop or parent == current:
            break
        current = parent
    return False


def _read_head(path):
    """First _CONTEXT_HEAD_BYTES of an existing regular file, else ''."""
    try:
        if not os.path.isfile(path):
            return ''
        with open(path, 'rb') as handle:
            return handle.read(_CONTEXT_HEAD_BYTES).decode('utf-8-sig', errors='replace')
    except OSError:
        return ''


def _has_ros_context(filepath, content, cwd='', code=None, counts=None):
    """Decide whether automatic anti-pattern advice applies to this write.

    *content* is the new text of the file. *code* and *counts* are those of _has_ros_marker.
    """
    path = filepath
    if filepath and cwd and not os.path.isabs(path):
        path = os.path.join(cwd, path)
    # The manifest is asked first: it spares a file in a package the search for imports.
    if filepath and _ros_package_above(path, cwd):
        return True
    if _has_ros_marker(content, filepath, code, counts):
        return True
    return bool(filepath) and _has_ros_marker(_line_feeds(_read_head(path)), filepath)


# What a message means beyond its field list, for the types whose misuse the
# skill's reference documents (references/message-types.md). Shown once per
# session when code that uses the type is written: a model working at low
# effort does not open the reference, and these are the facts it gets wrong.
MESSAGE_CONVENTIONS = {
    ('sensor_msgs', 'LaserScan'): (
        'ranges holds +inf where nothing returned, -inf where a return was too close and NaN '
        'for a failed measurement (REP 117); only finite values within range_min..range_max '
        'are distances. Reading i is at angle_min + i * angle_increment, and angle 0 is '
        'straight ahead.'),
    ('sensor_msgs', 'Imu'): (
        'a covariance whose first element is -1 means that measurement is not provided: do '
        'not use orientation when orientation_covariance[0] == -1. linear_acceleration '
        'includes gravity, about +9.81 m/s^2 on z when level and at rest; angular_velocity is '
        'in rad/s.'),
    ('sensor_msgs', 'Image'): (
        'step is the full row length in bytes including padding, and data holds step x height '
        'bytes: index rows by step, not by width x channels. The encoding string defines the '
        'channel type and order.'),
    ('sensor_msgs', 'JointState'): (
        'position, velocity and effort are each empty or as long as name, and indexed like it. '
        'An empty array means not provided, not position 0: check the length first. Joint order '
        'differs between publishers: look a joint up by name, never by a fixed index.'),
    ('sensor_msgs', 'PointCloud2'): (
        'when is_dense is false, points can be NaN and must be checked before use. height 1 '
        'means an unorganized cloud; the byte layout is given by point_step, row_step and '
        'fields.'),
    ('nav_msgs', 'Odometry'): (
        'pose is the pose of child_frame_id in header.frame_id; twist is the velocity of '
        'child_frame_id expressed in child_frame_id (the body frame), not in the odom frame.'),
    ('nav_msgs', 'OccupancyGrid'): (
        'data is row-major from the origin (index = y * width + x). What a value means depends on '
        'the publisher: -1 is commonly unknown and 0 free; map servers use 0 to 100 with 100 '
        'occupied, on a Nav2 costmap topic 99 is inscribed and 100 lethal, and a binary grid may '
        'use 1 for occupied.'),
    ('geometry_msgs', 'Quaternion'): (
        'the field order is x, y, z, w and the quaternion must be normalized; identity is '
        'w = 1.0 with the rest 0, and a zero norm is invalid.'),
}
# The names in parentheses hold no parenthesis outside a comment: a list that is
# not closed is read up to the next `(`, not to the end of the file.
_PY_MSG_IMPORT = re.compile(
    r'^[ \t]*from[ \t]+(\w+)\.msg[ \t]+import[ \t]+'
    r'(\([^()#]*(?:#[^\n]*\n[^()#]*)*\)|[^\n]+)', re.MULTILINE)
_PY_MSG_NAME = re.compile(r'\b(\w+)\.msg\.([A-Z]\w*)')
_CPP_MSG_INCLUDE = re.compile(
    r'^[ \t]*#[ \t]*include[ \t]*[<"](\w+)/msg/(\w+)\.hpp[>"]', re.MULTILINE)


# The same for C++. An #include is read first: its name may stand in quotes.
_CPP_NO_CODE = re.compile(
    r'(?P<include>^[ \t]*#[ \t]*include[ \t]*[<"][^>"\n]*[>"])'
    r'|//(?:\\\r?\n|[^\n])*|/\*(?:.*?\*/|.*\Z)'
    r'|R"(?P<mark>[^()\\\s"]{0,16})\((?:.*?\)(?P=mark)"|.*\Z)'
    r'|"(?:\\.|[^"\\\n])*"?|' r"(?<![0-9A-Fa-f])'(?:\\.|[^'\\\n])*'?", re.DOTALL | re.MULTILINE)


def _blank_no_code(text, cpp):
    """*text* with spaces for its comments and strings, so that every other character keeps its place."""
    def blank(match):
        return match.group() if cpp and match.group('include') else re.sub(r'[^\n]', ' ', match.group())

    return (_CPP_NO_CODE if cpp else _PY_NO_CODE).sub(blank, text)


def message_conventions(text, filename='<input>', wanted=None):
    """One advisory per message type *text* imports that the skill has conventions for.

    *wanted*, when given, is a callable(start, end) that says whether what
    stands at text[start:end] counts; each type is named at its first place
    that does.
    """
    found = {}
    if '_msgs' not in text:
        return []
    cpp = _is_cpp_file(filename)
    code = _blank_no_code(text, cpp)

    def places(pattern):
        return (match for match in pattern.finditer(code) if wanted is None or wanted(match.start(), match.end()))

    for match in places(_PY_MSG_IMPORT):
        names = re.sub(r'#[^\n]*', '', match.group(2))  # a comment inside a parenthesized import
        for name in re.findall(r'[A-Za-z_]\w*', re.sub(r'\bas\s+\w+', '', names)):
            found.setdefault((match.group(1), name), match.start())
    for match in places(_PY_MSG_NAME):
        found.setdefault((match.group(1), match.group(2)), match.start())
    for match in places(_CPP_MSG_INCLUDE):
        camel = ''.join(part.capitalize() for part in match.group(2).split('_'))
        found.setdefault((match.group(1), camel), match.start())
    issues = []
    for key, position in sorted(found.items(), key=lambda item: item[1]):
        if key in MESSAGE_CONVENTIONS:
            issues.append({
                'file': filename, 'line': text.count('\n', 0, position) + 1, 'severity': 'info',
                'category': 'convention', 'key': '/'.join(key),
                'message': '%s/%s: %s' % (key[0], key[1], MESSAGE_CONVENTIONS[key])})
    return issues


def _report(check, filename, line, distro):
    message = check['message']
    return {'file': filename, 'line': line, 'severity': check['severity'],
            'message': message(distro) if callable(message) else message}


def check_content(content, filename='<input>', ast_entries=True, fragment=False, context=None,
                  text_entries=True, written=None, code=None):
    """Check content for ROS 2 anti-patterns.

    Entries with an ``ast_check`` (``global``, the deprecated launch_ros
    keywords) read the Python syntax tree of *content*, or of *content*
    dedented when it is an indented fragment; a C/C++ file is not parsed.
    When neither parses, or the check cannot decide, their narrower
    ``pattern`` is matched as text. *ast_entries* False leaves those entries
    out: the caller has checked the whole edited file (edit_antipatterns).
    *fragment* True says *content* is an edit's new text, not a whole file,
    which may be keyword arguments cut out of a call around it (``ast_cut``).
    *context*, for a fragment, is a callable that gives the import names of
    the file it goes into, or None (``ast_check``); without one only the
    fragment's own names decide.
    *text_entries* False leaves out the entries without an ``ast_check``: they
    were matched in the whole edited file. *written*, for that file, is its
    _WrittenLines: a text match on other lines is not reported.
    *code* is the _Code of *content*, when the caller has read it.
    Text matches inside single-line ``#``/``//`` comments are skipped.
    Patterns with a ``file_filter`` entry only run for files the filter
    approves — used to scope deprecated-launch-kwarg checks to launch files
    only, so that a regular Python module with an attribute named
    ``node_name`` is not flagged.
    """
    issues = []
    content = source_encoding.strip_bom(content)
    markers = _comment_markers(filename)
    distro = _ros_distro()
    if not ast_entries or _is_cpp_file(filename):
        code = None
    else:
        code = code or _Code(content)
    for check in ANTIPATTERN_CHECKS:
        file_filter = check.get('file_filter')
        if file_filter and not file_filter(filename):
            continue
        distro_filter = check.get('distro_filter')
        if distro_filter and not distro_filter(distro):
            continue
        ast_check = check.get('ast_check')
        if ast_check is not None:
            if not ast_entries:
                continue
            scope = (context or (lambda: None)) if fragment else None
            found = ast_check(code, scope) if code is not None and code.tree is not None else None
            if found is not None:
                cut = check.get('ast_cut')
                if fragment and cut is not None:
                    found = found + cut(code.tree)
                issues.extend(_report(check, filename, first, distro) for first, _last in found)
                continue
        elif not text_entries:
            continue
        flags = check.get('pattern_flags', 0)
        line_num, counted = 1, 0  # the line at *counted*; each pattern starts again at the top
        for match in re.finditer(check['pattern'], content, flags):
            line_num += content.count('\n', counted, match.start())
            counted = match.start()
            if written is not None and not written.meet(line_num, line_num + match.group().count('\n')):
                continue
            if _is_in_comment(content, match.start(), markers):
                continue
            issues.append(_report(check, filename, line_num, distro))
    return issues


def edit_antipatterns(path, applied, filename=None, written=None, code=None):
    """(issues, done): the syntax-tree anti-patterns an Edit or MultiEdit writes into *path*.

    The file with the edits applied (*applied*, of _apply_edits) is parsed whole,
    so a fragment that is not complete Python on its own is still read. Only
    findings on the lines the edits wrote (*written*, _WrittenLines) are reported,
    with the edited file's line numbers: a `global` the file already had is not
    reported again by an edit elsewhere in it, and replace_all is reported at
    each place it wrote. *done* is False when the file is not Python, cannot
    be rebuilt, does not parse, or a check cannot decide; check_content then
    checks the fragments for these entries instead. *code* is the _Code of the
    edited file, when the caller has read it.
    """
    if applied is None or os.path.splitext(path)[1] != '.py':
        return [], False
    text, _places, kept = applied
    code = code or _Code(text, dedent=False)
    if code.tree is None:
        return [], False
    written = written or _WrittenLines(text, kept)
    shown = filename or path
    distro = _ros_distro()
    issues = []
    for check in ANTIPATTERN_CHECKS:
        ast_check = check.get('ast_check')
        file_filter = check.get('file_filter')
        if ast_check is None or (file_filter and not file_filter(shown)):
            continue
        found = ast_check(code)
        if found is None:
            return [], False
        issues.extend(_report(check, shown, first, distro) for first, last in found if written.meet(first, last))
    return issues, True


def check_file(filepath):
    """Check a file for ROS 2 anti-patterns."""
    ext = os.path.splitext(filepath)[1]
    if ext not in CHECKABLE_EXTENSIONS:
        return []
    try:
        with open(filepath, 'rb') as fh:
            content = source_encoding.decode_path(filepath, fh.read())
    except (OSError,) + source_encoding.DECODE_ERRORS:
        return []  # a file that cannot be read as its kind of source has no patterns to report
    return check_content(content, filepath)


# Best-effort regex guards against common destructive commands.
# NOT a security boundary — see module docstring. These exist to catch
# accidental literal commands like `rm -rf /`, not to defend against an
# adversary or an LLM that knows about $IFS, $(...), or `eval`.
#
# Two kinds of pattern, marked by `position`:
#   'command'  - the dangerous word is a program name, so it only counts in
#                command position: start of the input or of a line, after a
#                shell separator / grouping character / `$(`, or right after
#                the opening quote of an argument (`bash -c '...'`,
#                `ssh host '...'`), optionally behind variable assignments and
#                wrappers (`sudo -u root`, `env A=1`, `xargs`, `timeout 5`).
#                The same word as a mere argument (`grep mkfs`, `man
#                mkfs.ext4`, a commit message, a sentence in a here-doc) is
#                data, and refusing it with the blocking exit code is a false
#                positive that stops read-only work.
#   'anywhere' - the pattern is a shell operator or a structure (`> /dev/sda`,
#                a fork bomb, `Remove-Item ... -Recurse -Force <root>`) that is
#                dangerous wherever it appears, so it keeps matching anywhere.
# `flags` carries `re` flags; an inline `(?i)` cannot follow the position prefix.
_ASSIGNMENTS = r'(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*'
_WRAPPER = (r'(?:(?:sudo|doas|exec|nohup|time|command|builtin|xargs|env|nice|ionice|stdbuf)'
            r'(?:\s+-\S+(?:\s+[^\s;&|-][^\s;&|]*)?)*'
            r'|timeout(?:\s+-\S+)*\s+\S+)\s+')
_CMD = (r'(?:^|(?<=[\n;&|(){}`])|(?<=\$\()|(?<=[\s=]["\']))\s*' + _ASSIGNMENTS
        + r'(?:' + _WRAPPER + _ASSIGNMENTS + r')*')

DANGEROUS_COMMAND_PATTERNS = [
    # `(?=\s|$|[;&|])` terminates a target path at whitespace, end of input,
    # or a shell separator, so compound commands (`rm -rf /; echo done`,
    # `rm -rf / && true`) are still caught, while longer paths under the
    # same root (`rm -rf /var/lib/apt/lists/*`) are not.
    {
        'pattern': _CMD + r'rm\s+(-[a-zA-Z]*f[a-zA-Z]*\s+|(-[a-zA-Z]+\s+)*)/(?=\s|$|[;&|])',
        'position': 'command',
        'message': 'Refusing to remove root filesystem (rm -rf /)',
    },
    {
        'pattern': _CMD + r'rm\s+(-[a-zA-Z]*f[a-zA-Z]*\s+|(-[a-zA-Z]+\s+)*)/\*',
        'position': 'command',
        'message': 'Refusing to remove all files from root (rm -rf /*)',
    },
    {
        'pattern': _CMD + r'rm\s+(-[a-zA-Z]*r[a-zA-Z]*\s+(-[a-zA-Z]+\s+)*)/opt/ros\b',
        'position': 'command',
        'message': 'Refusing to remove ROS installation directory',
    },
    {
        # Matches removal of the critical directory itself (optionally with
        # a trailing / or /*), NOT of arbitrary subpaths beneath it.
        'pattern': (_CMD + r'rm\s+(-[a-zA-Z]*r[a-zA-Z]*\s+(-[a-zA-Z]+\s+)*)'
                    r'/(usr|bin|sbin|etc|var|boot|lib|lib64)'
                    r'(?:/\*)?/?(?=\s|$|[;&|])'),
        'position': 'command',
        'message': 'Refusing to remove critical system directory',
    },
    {
        'pattern': (_CMD + r'rm\s+(-[a-zA-Z]*r[a-zA-Z]*\s+(-[a-zA-Z]+\s+)*)'
                    r'(~|\$HOME)/?(?=\s|$|[;&|])'),
        'position': 'command',
        'message': 'Refusing to remove home directory',
    },
    {
        'pattern': _CMD + r'mkfs\b',
        'position': 'command',
        'message': 'Refusing to format filesystem (mkfs)',
    },
    {
        'pattern': _CMD + r'dd\s+.*\bof\s*=\s*/dev/(sd|nvme|vd|hd)',
        'position': 'command',
        'message': 'Refusing to write directly to block device (dd)',
    },
    {
        # Only the filesystem root itself (`/` or `/*`), not any absolute path.
        'pattern': _CMD + r'chmod\s+(-[a-zA-Z]*R[a-zA-Z]*\s+)777\s+/\*?(?=\s|$|[;&|])',
        'position': 'command',
        'message': 'Refusing to recursively chmod 777 on root filesystem',
    },
    {
        'pattern': r':\s*\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:',
        'position': 'anywhere',
        'message': 'Refusing to execute fork bomb',
    },
    {
        'pattern': r'>\s*/dev/(sd|nvme|vd|hd)',
        'position': 'anywhere',
        'message': 'Refusing to overwrite block device',
    },
    # PowerShell / Windows equivalents. Maintainer works on Windows and the
    # harness may forward `pwsh`/`powershell` commands under TOOL_NAME=Bash
    # (the agent's logical tool name), so the bash branch can carry PS syntax.
    # Same best-effort caveat as above: these are not a security boundary.
    #
    # Implementation notes:
    #   * `flags: re.IGNORECASE` — PowerShell cmdlets are case-insensitive
    #     (`remove-item` == `Remove-Item`).
    #   * `\b` only attaches to alphanumeric ends; on a hyphen-prefixed flag
    #     like `-Recurse` the leading `\b` would fail (space → `-` is not a
    #     word boundary). Lookaheads avoid that trap and also let `-Recurse`
    #     and `-Force` appear in any order.
    #   * Drive-root regex requires `:` then `/` or `\` then nothing else
    #     meaningful, so `C:/Users/me/build` (a real subdir) does NOT match.
    {
        'pattern': (r'\bRemove-Item\b'
                    r'(?=[^;\n]*\s-Recurse\b)'
                    r'(?=[^;\n]*\s-Force\b)'
                    r'[^;\n]*[A-Za-z]:[\\/]\s*(?:["\']?\s*)?(?:[;\n]|$)'),
        'position': 'anywhere',
        'flags': re.IGNORECASE,
        'message': 'Refusing to recursively force-remove a drive root (Remove-Item)',
    },
    {
        'pattern': (r'\bRemove-Item\b'
                    r'(?=[^;\n]*\s-Recurse\b)'
                    r'(?=[^;\n]*\s-Force\b)'
                    r'[^;\n]*(?:\$HOME|\$env:USERPROFILE|~)\s*'
                    r'(?:["\']?\s*)?(?:[;\n]|$)'),
        'position': 'anywhere',
        'flags': re.IGNORECASE,
        'message': 'Refusing to recursively force-remove the home directory (Remove-Item)',
    },
    {
        'pattern': (r'\bRemove-Item\b'
                    r'(?=[^;\n]*\s-Recurse\b)'
                    r'(?=[^;\n]*\s-Force\b)'
                    r'[^;\n]*[A-Za-z]:[\\/](?:Windows|Program Files|Program Files \(x86\)|Users)\b'),
        'position': 'anywhere',
        'flags': re.IGNORECASE,
        'message': 'Refusing to recursively force-remove a critical Windows directory',
    },
    {
        'pattern': _CMD + r'Format-Volume\b',
        'position': 'command',
        'flags': re.IGNORECASE,
        'message': 'Refusing to format volume (Format-Volume)',
    },
    {
        'pattern': _CMD + r'Clear-Disk\b',
        'position': 'command',
        'flags': re.IGNORECASE,
        'message': 'Refusing to clear disk (Clear-Disk)',
    },
    {
        'pattern': _CMD + r'Remove-Partition\b',
        'position': 'command',
        'flags': re.IGNORECASE,
        'message': 'Refusing to remove partition (Remove-Partition)',
    },
    {
        'pattern': r'\brmdir\b\s+/s\s+/q\s+[A-Za-z]:[\\/]?\s*$',
        'position': 'anywhere',
        'flags': re.IGNORECASE,
        'message': 'Refusing to silently recursively remove drive root (rmdir /s /q)',
    },
]


def _match_dangerous(text):
    """Every destructive pattern that matches *text* as written."""
    # Every line can begin a command, and what is before a command may be any
    # white space: a run of blank lines costs the square of its length, and a
    # long one the whole time of the hook. No pattern counts them.
    text = re.sub(r'\n\s*\n', '\n\n', text)
    issues = []
    for check in DANGEROUS_COMMAND_PATTERNS:
        if re.search(check['pattern'], text, check.get('flags', 0)):
            issues.append({
                'file': '<bash>',
                'line': 0,
                'severity': 'error',
                'message': check['message'],
            })
    return issues


# The patterns above read the command as text, which errs both ways: quoted
# text handed to grep or echo is refused although nothing runs, and
# `bash -c 'rm -rf /'` passes because the pattern expects a separator, not a
# closing quote, after the path. For POSIX shell tools the quote-aware scanner
# further down (written for the actuation check) settles both, under one
# rule: a command that would run stays refused; only text confirmed to be
# data is let through.
#
#   * Data. The literal arguments of grep/egrep/fgrep, rg, echo and printf
#     are data when the command stands at the top level with nothing in front
#     of it, does not write to a file, and everything after it in the same
#     pipeline is a plain filter. Arguments that contain a substitution or a
#     variable are never treated as data, because that part runs first.
#     `printf -v` stores instead of printing and `rg --pre` runs a program, so
#     neither qualifies. If the scan is incomplete in any way nothing is
#     treated as data and the pattern verdict stands.
#   * Commands. Each program the scanner finds would run - inside `bash -c`,
#     `ssh host '...'`, `$(...)`, a subshell, after sudo or xargs - is checked
#     against the command-position patterns as program plus arguments.
#   * Echoed scripts. The output a literal echo or printf writes to a file,
#     or pipes into a shell, is rendered and checked as a complete script:
#     format reuse, %s, %b, echo options and escapes included.
#     `printf '%s' 'rm ' '-rf /' | sh` is one command, and
#     `printf '%s' 'never run ' 'rm -rf /' >> NOTES.md` is a sentence. bash,
#     dash and zsh read the same echo or printf differently, and which one
#     runs the command is not known, so each is rendered on its own and one
#     destructive result is enough to refuse. Output that a shell's rules do
#     not cover, or that would pass 64 KiB, is not rendered and not checked
#     in pieces; the pattern verdict of those arguments then stands.
#
# The analysis runs on every POSIX command, not only on those whose raw text
# names a destructive program: `r''m -rf /` and `echo -e '\x72m -rf /' | sh`
# name it only after quoting and escapes are resolved. If the analysis itself
# fails, the unrefined pattern verdict and everything found up to that point
# are returned, so a failure cannot turn a refusal into a pass.
#
# Not interpreted: `git -c alias.x='!...'` shell aliases, anything a variable
# expands to, printf conversions other than %s and %b, output joined from
# several commands, and shells other than bash, dash and zsh. Other tools
# (PowerShell, cmd) keep the pattern verdict.
_DATA_PROGRAMS = frozenset(('grep', 'egrep', 'fgrep', 'rg', 'echo', 'printf'))
_PIPE_FILTERS = frozenset(('head', 'tail', 'wc', 'sort', 'uniq', 'less', 'cat',
                           'grep', 'egrep', 'fgrep', 'rg'))
_REINTERPRETERS = frozenset(('eval', 'source', '.', 'xargs', 'parallel'))


def _plain_program(words):
    """Bare program name of a command with nothing in front of it.

    `./grep` and `/tmp/echo` are whatever file is there, so a path is not
    accepted as one of the known data programs or filters.
    """
    if not words or words[0][1] or '/' in words[0][0]:
        return ''
    return words[0][0]


def _unwrapped(words):
    """*words* without leading assignments and wrappers such as sudo or env."""
    args = list(words)
    while args and not args[0][1]:
        text = args[0][0]
        if _ASSIGNMENT.match(text):
            args.pop(0)
        elif os.path.basename(text) in _WRAPPERS:
            args = _strip_wrapper(os.path.basename(text), args[1:])
        else:
            break
    return args


def _runs_a_program(name, words):
    """Options that make an otherwise data-only program store or execute."""
    texts = [text for text, dynamic in words[1:] if not dynamic]
    if name == 'printf':
        return any(text.startswith('-v') for text in texts)
    if name == 'rg':
        return any(text.startswith(('--pre', '--hostname-bin')) for text in texts)
    if name == 'sort':
        return any(text.startswith(('-o', '--output')) for text in texts)
    if name == 'uniq':
        return len([text for text in texts if not text.startswith('-')]) > 1
    return False


# Long options that bash also takes with one dash, as whole words before its
# first short option (`bash --help` of 5.2.21, tried with `echo` as command).
_BASH_LONG_OPTIONS = frozenset((
    'debug', 'debugger', 'dump-po-strings', 'dump-strings', 'help', 'init-file', 'login', 'noediting',
    'noprofile', 'norc', 'posix', 'pretty-print', 'rcfile', 'restricted', 'verbose', 'version'))


def _shell_options(words, shell=None):
    """(index of the first operand, short option letters) among the arguments *words* of a shell.

    With a *shell* (its program name) the options are read as that shell reads
    them. bash and dash take one of the words that follow for each o or O
    (`-euo pipefail`); zsh and ksh take the rest of the word (`-opipefail`) or
    else the next word, and know no value of -O. Without one only `-o` and
    `-O` on their own take a value. See _Analysis.exact.
    """
    i, letters, short = 0, '', False
    while i < len(words):
        text, dynamic = words[i]
        if dynamic:
            break
        if text == '--' or (shell and text == '-'):
            i += 1
            break
        if (shell and shell not in ('zsh', 'ksh') and not short and text.startswith('-')
                and text[1:] in _BASH_LONG_OPTIONS):
            i += 2 if text in ('-rcfile', '-init-file') else 1
        elif text.startswith('--'):
            i += 2 if text in ('--rcfile', '--init-file') else 1
        elif re.fullmatch(r'[-+][A-Za-z]+', text):
            own, width, short = text[1:], 1, True
            if not shell:
                width += own in ('o', 'O')
            elif shell in ('zsh', 'ksh'):
                own, value, name = own.partition('o')
                width += bool(value) and not name
            else:
                width += own.count('o') + own.count('O')
            if text[0] == '-':
                letters += own
            i += width
        else:
            break
    return i, letters


def _reads_stdin_as_script(words, exact=False):
    """A shell with no command string and no script file: it runs its input."""
    words = _unwrapped(words)
    if not words or words[0][1] or os.path.basename(words[0][0]) not in _SHELLS:
        return False
    if exact:
        index, letters = _shell_options(words[1:], os.path.basename(words[0][0]))
        return index >= len(words) - 1 and 'c' not in letters
    return all(not dynamic and text.startswith('-') and (text.startswith('--') or 'c' not in text)
               for text, dynamic in words[1:])


def _top_level_pipelines(out):
    """Top-level commands grouped into pipelines, in source order."""
    pipelines, current = [], []
    for words, _heredocs, depth, meta in out.commands:
        if depth != 0:
            continue
        current.append((words, meta))
        if meta['sep'] != '|':
            pipelines.append(current)
            current = []
    if current:
        pipelines.append(current)
    return pipelines


def _mask_data_arguments(command, out):
    """*command* with confirmed data blanked out, or None when nothing is data."""
    if out.reasons or out.grouped or any(
            name in _REINTERPRETERS for name, _rest in out.executed):
        return None
    masked = list(command)
    for pipeline in _top_level_pipelines(out):
        for index, (words, meta) in enumerate(pipeline):
            name = _plain_program(words)
            if name not in _DATA_PROGRAMS or _runs_a_program(name, words):
                continue
            rest = pipeline[index + 1:]
            if (meta['redirect_out'] or any(
                    later['redirect_out'] or _plain_program(following) not in _PIPE_FILTERS
                    or _runs_a_program(_plain_program(following), following)
                    for following, later in rest)):
                # Kept, unless every shell's output is rendered: then those
                # strings are what gets checked, and the separate arguments
                # say nothing. One unrendered candidate keeps the pattern.
                candidates = _written_output(pipeline, index, out.exact)
                if candidates is None or None in candidates:
                    continue
            for (text, dynamic), (start, end) in zip(words[1:], meta['spans'][1:]):
                if not dynamic:
                    masked[start:end] = ' ' * (end - start)
    masked = ''.join(masked)
    return None if masked == command else masked


def _executed_issues(out):
    """Command-position patterns applied to each program that would run."""
    issues = []

    def refuse(message):
        issues.append({'file': '<bash>', 'line': 0, 'severity': 'error', 'message': message})

    for name, rest in out.executed:
        if name == 'rm':
            # The patterns read `rm <short options> /`. As arguments the
            # target is unambiguous whatever precedes it: `--`, a long
            # option such as --no-preserve-root, or another path.
            operands, options_done = [], False
            for word, dynamic in rest:
                if dynamic:
                    continue
                if not options_done and word == '--':
                    options_done = True
                elif options_done or not word.startswith('-'):
                    operands.append(word)
            if '/' in operands:
                refuse('Refusing to remove root filesystem (rm -rf /)')
            if '/*' in operands:
                refuse('Refusing to remove all files from root (rm -rf /*)')
        # An argument with whitespace in it is one argument, not several.
        text = ' '.join([name] + ['ARG' if re.search(r'\s', word) else word
                                  for word, _dynamic in rest])
        for check in DANGEROUS_COMMAND_PATTERNS:
            if (check['position'] == 'command' and re.match(
                    check['pattern'], text, check.get('flags', 0))
                    and all(check['message'] != known['message'] for known in issues)):
                refuse(check['message'])
    return issues


# How a backslash is read depends on the shell and on where the text stands.
# The hook does not know which shell will run the command, so the output of
# echo and printf is rendered once per shell and every result is checked.
# Reading more escapes is not the safer guess: turning \x22 into a quote can
# hide a command that dash, which leaves \x22 alone, would run.
#
# Measured with bash 5.2, dash 0.5.12 and zsh 5.9, harmless strings only:
#
#                      \123        \0123        \x41    \c            \" \' \?
#   bash  format       octal       \012 + "3"   A       kept          character
#         %b argument  octal       octal        A       output ends   kept
#         echo -e      kept        octal        A       output ends   kept
#   dash  format       octal       \012 + "3"   kept    kept          kept
#         %b argument  octal       octal        kept    output ends   kept
#         echo         octal       octal        kept    output ends   kept
#   zsh   format       octal       \012 + "3"   A       output ends   kept
#         %b argument  kept        octal        A       output ends   kept
#         echo         kept        octal        A       output ends   kept
#
# bash reads \E as escape, dash and zsh do not. `ansi_c` is the inside of
# bash's $'...'.
_LETTERS = {'a': '\a', 'b': '\b', 'e': '\x1b', 'f': '\f',
            'n': '\n', 'r': '\r', 't': '\t', 'v': '\v', '\\': '\\'}
_OCTAL = '01234567'
_HEX = '0123456789abcdefABCDEF'
_RENDER_MAX_CHARS = 64 * 1024
_DIALECTS = ('bash', 'dash', 'zsh')


def _rule(octal, stop, hexadecimal=True, quotes=False, capital_e=False, unknown='keep'):
    return {'octal': octal, 'stop': stop, 'hex': hexadecimal, 'quotes': quotes,
            'capital_e': capital_e, 'unknown': unknown}


# octal: 'any' is \NNN with one to three digits, 'zero' is \0 and up to three
# more, 'both' accepts either. stop: \c ends the output (True), is two
# characters (False), or is not modelled (None). unknown: what \x without a
# digit, \u and \U are - kept as written ('keep'), kept unless a digit
# follows ('digits'), or never modelled ('never').
_ESCAPE_RULES = {
    ('bash', 'format'): _rule('any', False, quotes=True, capital_e=True, unknown='digits'),
    ('bash', 'percent_b'): _rule('both', True, capital_e=True, unknown='digits'),
    ('bash', 'echo'): _rule('zero', True, capital_e=True, unknown='digits'),
    ('bash', 'ansi_c'): _rule('any', None, quotes=True, capital_e=True, unknown='digits'),
    ('dash', 'format'): _rule('any', False, hexadecimal=False),
    ('dash', 'percent_b'): _rule('both', True, hexadecimal=False),
    ('dash', 'echo'): _rule('both', True, hexadecimal=False),
    ('zsh', 'format'): _rule('any', True, unknown='never'),
    ('zsh', 'percent_b'): _rule('zero', True, unknown='never'),
    ('zsh', 'echo'): _rule('zero', True, unknown='never'),
}


def _decode_escapes(text, mode, dialect='bash'):
    r"""Backslash escapes as *dialect* reads them in *mode*: (text, stopped).

    Returns None when the result is not modelled: \u and \U where the shell
    reads them, a control character written \cX inside $'...', a NUL, or a
    byte above 0x7f, whose meaning depends on the locale. An escape the
    shell does not know keeps its backslash.
    """
    rule = _ESCAPE_RULES[(dialect, mode)]
    out, i, n = [], 0, len(text)
    while i < n:
        char = text[i]
        if char != '\\' or i + 1 >= n:
            out.append(char)
            i += 1
            continue
        nxt = text[i + 1]
        if nxt in _LETTERS or (nxt == 'E' and rule['capital_e']):
            out.append(_LETTERS.get(nxt, '\x1b'))
            i += 2
            continue
        if nxt in '\'"?':
            out.append(nxt if rule['quotes'] else '\\' + nxt)
            i += 2
            continue
        if nxt == 'c':
            if rule['stop'] is None:
                return None
            if rule['stop']:
                return ''.join(out), True
            out.append('\\c')
            i += 2
            continue
        digits = None
        if nxt in _OCTAL:
            start = i + 1
            if nxt == '0' and rule['octal'] in ('zero', 'both'):
                start += 1  # \0 and then up to three digits
            elif rule['octal'] == 'zero':
                start = -1  # an octal value is read only after \0
            if start >= 0:
                end = start
                while end < n and end - start < 3 and text[end] in _OCTAL:
                    end += 1
                digits, base, i = text[start:end] or '0', 8, end
        elif nxt == 'x' and rule['hex']:
            end = i + 2
            while end < n and end - (i + 2) < 2 and text[end] in _HEX:
                end += 1
            if end > i + 2:
                digits, base, i = text[i + 2:end], 16, end
            elif rule['unknown'] == 'never':
                return None
        elif nxt in 'uU' and rule['hex'] and (
                rule['unknown'] == 'never'
                or (rule['unknown'] == 'digits' and i + 2 < n and text[i + 2] in _HEX)):
            return None
        if digits is None:
            out.append('\\' + nxt)
            i += 2
            continue
        value = int(digits, base)
        if not 0 < value < 0x80:
            return None
        out.append(chr(value))
    return ''.join(out), False


class _Rendered:
    """Output under construction, refused before it passes the size limit.

    Every piece goes through add(): literal text, %%, converted arguments,
    padding, and each pass of a reused format. The size is checked before
    the piece is built, so a width of two thousand million costs nothing.
    """

    def __init__(self):
        self.parts, self.size = [], 0

    def add(self, text, width=0, left=False):
        size = max(len(text), width)
        if self.size + size > _RENDER_MAX_CHARS:
            return False
        self.size += size
        self.parts.append(text.ljust(width) if left else text.rjust(width))
        return True

    def text(self):
        return ''.join(self.parts)


_CONVERSION = re.compile(r'%(?:(%)|(-?)(\d*)(\.\d*)?([sb]))')


def _render_printf(args, dialect='bash'):
    """What `printf` writes for these literal arguments in *dialect*, or None.

    Modelled: literal text and its escapes, %%, %s with an optional `-`,
    width and precision, and %b with the escapes of its argument. The format
    is reused while arguments remain, the passes are joined with nothing in
    between, and a missing argument is empty. Anything else is None, never a
    guess: options, other conversions and flags, `*`, a sized %b, a width or
    precision of more than five digits, output past the size limit.
    """
    if args and args[0] == '--':
        args = args[1:]
    if not args or args[0].startswith('-'):
        return None
    template, tokens, conversions, pos = args[0], [], 0, 0
    while pos < len(template):
        end = template.find('%', pos)
        if end != pos:
            end = len(template) if end < 0 else end
            decoded = _decode_escapes(template[pos:end], 'format', dialect)
            if decoded is None:
                return None
            tokens.append(('text', decoded))
            pos = end
            continue
        match = _CONVERSION.match(template, pos)
        if not match:
            return None
        percent, left, width, precision, kind = match.groups()
        if percent:
            tokens.append(('text', ('%', False)))
        elif (width.startswith('0') or len(width) > 5 or len(precision or '') > 6
              or (kind == 'b' and (left or width or precision))):
            return None  # a 0 flag, a number too long to be a size, a sized %b
        else:
            tokens.append((kind, (left, int(width or 0),
                                  None if precision is None else int(precision[1:] or 0))))
            conversions += 1
        pos = match.end()
    values, out = list(args[1:]), _Rendered()
    while True:
        for kind, detail in tokens:
            if kind == 'text':
                text, stopped = detail
                if not out.add(text):
                    return None
                if stopped:
                    return out.text()
                continue
            value, stopped = (values.pop(0) if values else ''), False
            left, width, precision = detail
            if kind == 'b':
                decoded = _decode_escapes(value, 'percent_b', dialect)
                if decoded is None:
                    return None
                value, stopped = decoded
            elif (width or precision is not None) and not value.isascii():
                return None  # padding counts bytes or characters by locale
            elif precision is not None:
                value = value[:precision]
            if not out.add(value, width, bool(left)):
                return None
            if stopped:
                return out.text()
        if not conversions or not values:
            return out.text()


def _render_echo(args, dialect='bash'):
    """What `echo` writes for these literal arguments in *dialect*, or None.

    bash: leading arguments made of n, e and E are options, and the last of
          -e and -E decides whether escapes are read.
    dash: only a first argument that is exactly -n is an option; everything
          else, -e included, is text, and escapes are always read.
    zsh:  options as in bash, except that a lone `-` ends them without being
          written; escapes are read unless -E is given without -e.
    """
    args, newline = list(args), True
    if dialect == 'dash':
        if args and args[0] == '-n':
            newline = False
            args.pop(0)
        interpret = True
    else:
        enabled, disabled, last = False, False, None
        while args:
            if dialect == 'zsh' and args[0] == '-':
                args.pop(0)  # a lone dash ends the options and is not written
                break
            if not re.fullmatch(r'-[neE]+', args[0]):
                break
            for flag in args.pop(0)[1:]:
                if flag == 'n':
                    newline = False
                else:
                    last = flag
                    enabled, disabled = enabled or flag == 'e', disabled or flag == 'E'
        interpret = last == 'e' if dialect == 'bash' else (enabled or not disabled)
    text = ' '.join(args)
    out = _Rendered()
    if interpret:
        decoded = _decode_escapes(text, 'echo', dialect)
        if decoded is None:
            return None
        text, stopped = decoded
        if stopped:
            return text if out.add(text) else None
    return out.text() if out.add(text + ('\n' if newline else '')) else None


def _written_output(pipeline, index, exact=False):
    """Output of the literal echo or printf at *index* that is run or saved.

    Returns None when the command is something else, has an argument that is
    not literal, or its output only reaches the terminal or a filter.
    Otherwise one entry per shell in _DIALECTS: the text that shell writes,
    or None where it is not modelled.
    """
    words, meta = pipeline[index]
    name = _plain_program(words)
    if name not in ('echo', 'printf') or any(dynamic for _text, dynamic in words):
        return None
    runnable = meta['redirect_out']
    for following, later in pipeline[index + 1:]:
        # Piped into a shell, or saved with tee or a redirection.
        if (_reads_stdin_as_script(following, exact) or later['redirect_out']
                or _plain_program(_unwrapped(following)) == 'tee'):
            runnable = True
            break
        if _plain_program(following) != 'cat' or len(following) > 1:
            break
    if not runnable:
        return None
    args = [text for text, _dynamic in words[1:]]
    render = _render_echo if name == 'echo' else _render_printf
    return [render(args, dialect) for dialect in _DIALECTS]


def _echoed_scripts(out):
    """Text a literal echo or printf writes to a file or pipes into a shell.

    Yields each distinct output a shell could produce, complete, the way the
    reader of that output sees it. Output that cannot be rendered is left
    out rather than checked in pieces.
    """
    for pipeline in _top_level_pipelines(out):
        for index in range(len(pipeline)):
            seen = set()
            for rendered in _written_output(pipeline, index, out.exact) or ():
                if rendered and rendered not in seen:
                    seen.add(rendered)
                    yield rendered


def _command_shape(command, exact=False):
    """The scanned command, or None when it is too long or cannot be read."""
    if len(command) > _ACTUATION_MAX_CHARS:
        return None
    out = _Analysis(exact=exact)
    try:
        _traverse(command, out)
    except (_Unparsed, RecursionError):
        return None
    except Exception:  # noqa: BLE001 - the pattern verdict stands; the hook must live to give it
        return None
    return out


def _command_shapes(command):
    """The scanned command, and once more where its shells read their options in another way."""
    first = _command_shape(command)
    second = _command_shape(command, exact=True) if first is not None and first.reread else None
    return [shape for shape in (first, second) if shape is not None]


def _check_dangerous_commands(command, tool_name='bash'):
    """Check a shell command string for destructive commands.

    The patterns give the baseline. For a POSIX shell command that the
    scanner reads completely, text confirmed to be data is removed from that
    baseline and programs that would run are added to it.
    """
    baseline = _match_dangerous(command)
    family = tool_name.lower().rstrip('_').split('__')[-1]
    if family not in _POSIX_TOOLS:
        return baseline
    # No shortcut on the raw text: `printf '%s%s' r 'm -rf /' | sh` and
    # `r''m -rf /` name the program only once the words are put together.
    shapes = _command_shapes(command)
    if not shapes:
        return baseline
    issues, found, scripts = baseline, [], set()
    try:
        for out in shapes:
            found.extend(_executed_issues(out))
            for script in _echoed_scripts(out):
                if script in scripts:
                    continue  # judged with the first reading of the command
                scripts.add(script)
                found.extend(_match_dangerous(script))
                for inner in _command_shapes(script):
                    found.extend(_executed_issues(inner))
        # Last, so that nothing is removed before everything else is known.
        if baseline:
            masked = _mask_data_arguments(command, shapes[0])
            if masked is not None:
                issues = _match_dangerous(masked)
    except Exception:  # noqa: BLE001 - a failed refinement must not lift a refusal
        # The adapter reports a validator that exits abnormally as skipped,
        # which would let the command through. Keep the unrefined pattern
        # verdict and whatever was established before the failure.
        issues = baseline
    issues = list(issues)
    for issue in found:
        if all(issue['message'] != known['message'] for known in issues):
            issues.append(issue)
    return issues


# --- Actuation commands -----------------------------------------------------
#
# A `ros2` command that publishes a velocity, sends a motion goal, switches a
# controller, resets a stop or changes a limit is the moment the skill's
# guidance is about, so the hook says so. These findings are warnings: they
# never block (exit 2 is reserved for the destructive patterns above), and
# they are not a safety function. Names are matched, not behavior.
#
# The destructive patterns deliberately match inside quotes. That is wrong
# here: `grep "ros2 topic pub /cmd_vel" notes.md` moves nothing. So this
# analysis reads the command with a small quote-aware scanner and only judges
# what it can interpret:
#
#   * simple commands split on ; && || | & newlines and grouping;
#   * single quotes are data; double quotes and unquoted text execute `$(...)`
#     and backticks, which are scanned in turn;
#   * leading assignments, whose values may be dynamic, and wrappers (sudo,
#     env, timeout, nice, ...);
#   * strings handed to a shell or a remote shell: `bash -c`, `bash -lc`,
#     `bash --login -c`, `ssh host '...'`, `su -c`, `sg group [-c] '...'`,
#     `eval`, the action of `trap`, `watch`, and the tmux subcommands that
#     type or run a command;
#   * the program run by `docker|podman exec|run` (and compose), `kubectl
#     exec ... --`, `xargs`, and `find -exec`, located from each program's own
#     option table so that `docker exec c echo ros2 ...` stays data;
#   * here-documents: the body is a script when it feeds a shell, and
#     otherwise only its `$(...)` is executed, and only when the delimiter is
#     unquoted;
#   * `coproc`, `env -S` (its string split as GNU env splits it), and the
#     `ros2` options read by the ros2 parsers themselves (global options,
#     option abbreviations, `ros2 run --prefix`).
#
# What it cannot interpret is reported in `checks_skipped`, never as a pass:
# unbalanced quoting, an unterminated here-document, nesting beyond
# _ACTUATION_MAX_DEPTH, a command name that is a variable or substitution
# (which covers `bash -c "$CMD"`, `ssh host "$CMD"`, `trap "$CMD" EXIT` and
# `env -S "$CMD"`), an `env -S` string with a backslash, `$`, an open quote or
# whitespace other than space and tab, a dynamic `eval`, a dynamic word where
# `sg` decides its command, a shell reading commands from a pipe, a `ros2` target
# that is not literal and matches no known pattern, an option of docker,
# kubectl, xargs, watch or tmux outside the table, the arguments of parallel,
# script, flock, chroot and screen, and a `ros2` command in the arguments of
# any other program (`unbuffer`, `xterm -e`, `systemd-run`, ...), whose own
# syntax is not modelled. There a command is looked for from a literal word
# that names a program this analysis follows (ros2, a wrapper, a shell, ssh,
# sg, ...: `strace -f env -S '...'`, `xterm -e ssh robot '...'`), and in the
# value of -c, -e, -x, --command, --exec or --execute; any other word is read
# as data, so `prog "ros2 topic pub ..."` and `gdb -ex 'shell ros2 ...'` are
# not seen. A path names a program there only if it leads into a bin directory
# (`src/ros2` and `docs/ssh` are files). A word named ros2 is a command there
# only when a ros2 verb or a dynamic word follows and no option of another
# program after it (`conda create -n ros2 -y`, `search ros2 control --limit 5`),
# and what cannot be read there is reported only when such a command stands in
# it, so `git add script ros2_control.yaml` and `rsync -e ssh ros2_ws/ "$HOST:"`
# are data. Elsewhere in the call an unrelated dynamic command is reported
# too: an unread command is not assumed to be harmless. A command without the
# literal text `ros2` is not analyzed at all, so `$CMD /cmd_vel`, an alias, or
# a script that publishes is not detected. A job that `at` or `batch` reads
# from standard input is not followed. PowerShell and cmd are not parsed.
#
# Reasons recorded by the scanner and the 1.12 judgement (`_Analysis.skip`)
# are also read by the destructive check (`_mask_data_arguments`), so they
# stay as they were. Everything added since is actuation-only: it runs only in
# the analysis built by analyze_actuation, and what it cannot judge goes to
# `_Analysis.notes`, which the destructive check never reads.
ACTUATION_ENV = 'ROS2_SKILL_ACTUATION'
ACTUATION_MODES = ('advise', 'ask', 'off')
_ACTUATION_MAX_CHARS = 64 * 1024
_ACTUATION_MAX_DEPTH = 3
_POSIX_TOOLS = frozenset(('bash', 'shell', 'command', 'terminal'))
_SHELLS = frozenset(('bash', 'sh', 'zsh', 'dash', 'ksh'))
_RESERVED = frozenset(('if', 'then', 'elif', 'else', 'fi', 'do', 'done', 'while',
                       'until', '{', '}', '!'))
_ASSIGNMENT = re.compile(r'[A-Za-z_][A-Za-z0-9_]*\+?=')
_VARIABLE = re.compile(r'[A-Za-z_][A-Za-z0-9_]*|[0-9@*#?$!-]')
# Options that consume the following word, per wrapper; `positionals` are
# dropped after the options (the duration of `timeout`, the mask of taskset).
_WRAPPERS = {
    'sudo': (('-u', '-g', '-h', '-p', '-C', '-D', '-R', '-T', '-U', '-r', '-t',
              '--user', '--group', '--host', '--prompt', '--chdir', '--role', '--type'), 0),
    'doas': (('-u', '-C'), 0),
    'env': (('-u', '--unset', '-C', '--chdir', '-S', '--split-string'), 0),
    'nice': (('-n', '--adjustment'), 0),
    'ionice': (('-c', '-n', '--class', '--classdata'), 0),
    'timeout': (('-s', '--signal', '-k', '--kill-after'), 1),
    'stdbuf': (('-i', '-o', '-e', '--input', '--output', '--error'), 0),
    'chrt': ((), 1),
    'taskset': ((), 1),
    'nohup': ((), 0), 'setsid': ((), 0), 'time': ((), 0),
    'exec': (('-a',), 0), 'command': ((), 0), 'builtin': ((), 0),
}
_SSH_VALUE_OPTIONS = frozenset(
    '-' + letter for letter in 'BbcDEeFIiJLlmOopQRSWw')
# Programs that run another program given as arguments. The executed argv is
# located from each program's own option table: (options that take a value,
# flags, letters that may be bundled as `-it`). An option outside the table
# is never guessed at - see _skip_options.
_CONTAINER_TOOLS = frozenset(('docker', 'podman', 'nerdctl', 'docker-compose'))
_DOCKER_GLOBAL = (('--context', '-c', '-H', '--host', '--config', '-l', '--log-level'),
                  ('-D', '--debug', '--tls', '--tlsverify'), '')
_COMPOSE_GLOBAL = (('-f', '--file', '-p', '--project-name', '--profile', '--env-file',
                    '--project-directory', '--ansi', '--progress', '--parallel'),
                   ('--compatibility', '--dry-run'), '')
_CONTAINER_VERBS = {
    'exec': (('-e', '--env', '--env-file', '-u', '--user', '-w', '--workdir',
              '--detach-keys'),
             ('-i', '-t', '-d', '--interactive', '--tty', '--detach', '--privileged'), 'itd'),
    'run': (('-e', '--env', '--env-file', '-v', '--volume', '--mount', '-p', '--publish',
             '-w', '--workdir', '-u', '--user', '--name', '--network', '--net', '-h',
             '--hostname', '-l', '--label', '--gpus', '--ipc', '--pid', '--cap-add',
             '--cap-drop', '--device', '--add-host', '--restart', '--runtime',
             '--shm-size', '-m', '--memory', '--cpus', '--ulimit', '--security-opt',
             '--platform', '--pull', '--entrypoint'),
            ('--rm', '-i', '-t', '-d', '--interactive', '--tty', '--detach',
             '--privileged', '--init', '--read-only', '-P', '--publish-all'), 'itdP'),
    'compose exec': (('-e', '--env', '-u', '--user', '-w', '--workdir', '--index'),
                     ('-T', '--no-TTY', '-d', '--detach', '--privileged'), 'Td'),
    'compose run': (('-e', '--env', '-u', '--user', '-w', '--workdir', '-v', '--volume',
                     '-p', '--publish', '--name', '--entrypoint', '-l', '--label',
                     '--cap-add', '--cap-drop', '--pull'),
                    ('--rm', '-T', '--no-TTY', '-d', '--detach', '--no-deps',
                     '--service-ports', '--use-aliases', '--build', '--quiet-pull',
                     '-i', '--interactive', '-t', '--tty'), 'Tdit'),
}
_XARGS_OPTIONS = (('-I', '-n', '-P', '-L', '-d', '-E', '-s', '-a', '--max-args',
                   '--max-procs', '--max-lines', '--delimiter', '--arg-file',
                   '--max-chars'),
                  ('-0', '--null', '-r', '--no-run-if-empty', '-t', '--verbose', '-p',
                   '--interactive', '-x', '--exit', '-o', '--open-tty', '--replace'),
                  '0rtpxo')
_WATCH_OPTIONS = (('-n', '--interval'),
                  ('-d', '--differences', '-t', '--no-title', '-b', '--beep', '-e',
                   '--errexit', '-g', '--chgexit', '-c', '--color', '-x', '--exec',
                   '-p', '--precise', '-w', '--no-wrap'), 'dtbegcxpw')
_TMUX_GLOBAL = (('-L', '-S', '-f', '-c', '-T'), ('-2', '-u', '-v', '-C', '-D', '-l', '-N'),
                '2uvCDlN')
# tmux subcommands whose arguments are typed into, or run by, a shell.
_TMUX_COMMAND_VERBS = frozenset((
    'send-keys', 'send', 'new-session', 'new', 'new-window', 'neww', 'split-window',
    'splitw', 'respawn-pane', 'respawnp', 'respawn-window', 'respawnw', 'run-shell',
    'run', 'display-popup', 'popup'))
_TMUX_VALUE_OPTIONS = frozenset(('-t', '-s', '-n', '-c', '-e', '-F', '-x', '-y'))
_FIND_EXEC = frozenset(('-exec', '-execdir', '-ok', '-okdir'))
_LAUNCHERS = _CONTAINER_TOOLS | frozenset(('kubectl', 'xargs', 'watch', 'find', 'tmux'))
# Programs that also run their arguments but are not interpreted here.
_UNREAD_LAUNCHERS = frozenset(('parallel', 'script', 'flock', 'chroot', 'screen'))
_TUTORIAL_PACKAGES = frozenset(('example_interfaces', 'action_tutorials_interfaces',
                                'turtlesim', 'test_msgs'))
_TURTLE_SEGMENT = re.compile(r'turtle\d*\Z')
_MOTION_TOPIC = re.compile(
    r'(?:cmd_vel\w*|\w+_cmd_vel|cmd_ackermann|ackermann_cmd\w*|joint_trajectory'
    r'|joint_commands?|joint_jog|(?:position|velocity|effort)_commands?'
    r'|delta_twist_cmds|delta_joint_cmds)\Z')
_MOTION_MESSAGES = frozenset(('Twist', 'TwistStamped', 'JointTrajectory',
                              'MultiDOFJointTrajectory', 'AckermannDrive',
                              'AckermannDriveStamped', 'JointJog'))
# What a ros2_controllers controller subscribes to in its own namespace (docs/sources.json:
# ros2-controllers-*). A name that ends in `controller` settles it; a controller of another
# name is told by the pair of topic and message type.
_CONTROLLER_TOPICS = frozenset(('commands', 'command', 'reference', 'joint_references', 'wrench_reference'))
_CONTROLLER_COMMANDS = frozenset((('commands', 'std_msgs', 'Float64MultiArray'),
                                  ('commands', 'control_msgs', 'DynamicInterfaceGroupValues'),
                                  ('reference', 'control_msgs', 'MultiDOFCommand')))
# The programs of the package controller_manager: they load, start or stop controllers and
# hardware components, or run them all (docs/sources.json: controller-manager-programs-*).
_CONTROLLER_PROGRAMS = frozenset(('spawner', 'unspawner', 'hardware_spawner', 'ros2_control_node'))
_MOTION_ACTIONS = frozenset((
    'NavigateToPose', 'NavigateThroughPoses', 'FollowPath', 'FollowWaypoints',
    'FollowGPSWaypoints', 'Spin', 'BackUp', 'DriveOnHeading', 'AssistedTeleop',
    'FollowJointTrajectory', 'MoveGroup', 'MoveGroupSequence', 'ExecuteTrajectory',
    'GripperCommand', 'ParallelGripperCommand', 'DockRobot', 'UndockRobot'))
_MOTION_ACTION_NAME = re.compile(
    r'(?:navigate_to_pose|navigate_through_poses|follow_path|follow_waypoints|spin'
    r'|backup|drive_on_heading|follow_joint_trajectory|move_action|execute_trajectory'
    r'|gripper_cmd|gripper_action|dock_robot|undock_robot)\Z')
_STOP_PATH_SERVICE = re.compile(
    r'e_?stop|emergency|clear_faults?|clear_errors?|reset_faults?|reset_errors?'
    r'|brake|motor|torque|servo|actuator|arming|disarm|takeoff'
    r'|(?<![a-z])arm(?![a-z])|(?<![a-z])land(?![a-z])')
_CONTROLLER_SERVICE = re.compile(
    r'(?:switch_controller|load_controller|unload_controller|configure_controller'
    r'|set_hardware_component_state)\Z')
# The types of those services (docs/sources.json
# `controller-manager-msgs-srv-rolling`). Each changes a controller or a
# hardware component, so a call is a finding whatever the service is called,
# except turtlesim names.
_CONTROLLER_TYPES = frozenset((
    'SwitchController', 'LoadController', 'UnloadController', 'ConfigureController',
    'CleanupController', 'SetHardwareComponentState'))
# The verbs of `ros2 control` that do the same whatever their options.
_CONTROLLER_VERBS = frozenset((
    'switch_controllers', 'set_controller_state', 'set_hardware_component_state',
    'cleanup_controller', 'unload_controller'))
_GATE_PARAMETER = re.compile(
    r'(?:max|min)[_.]?\w*(?:vel|speed|acc|decel|jerk|effort|torque|current)'
    r'|limit|timeout|watchdog|deadman|safety|e_?stop|collision', re.IGNORECASE)
# _GATE_PARAMETER.search backtracks over the word characters after every max
# and min, which is quadratic in the length of a name; _gate_parameter gives
# the same answer from these parts in one pass.
_GATE_WORD = re.compile(r'limit|timeout|watchdog|deadman|safety|e_?stop|collision',
                        re.IGNORECASE)
_GATE_BOUND = re.compile(r'max|min', re.IGNORECASE)
_GATE_QUANTITY = re.compile(r'(?=vel|speed|acc|decel|jerk|effort|torque|current)',
                            re.IGNORECASE)
_WORD_RUN = re.compile(r'\w*')
_TOPIC_PUB_VALUE_OPTIONS = frozenset((
    '-r', '--rate', '-p', '--print', '-t', '--times', '-w',
    '--wait-matching-subscriptions', '--keep-alive', '-n', '--node-name',
    '--max-wait-time-secs', '--yaml-file', '--spin-time'))
_SEND_GOAL_VALUE_OPTIONS = frozenset(('-t', '--timeout', '--spin-time'))
_SERVICE_CALL_VALUE_OPTIONS = frozenset(('-r', '--rate', '--timeout', '--spin-time'))
_CONTROL_VALUE_OPTIONS = frozenset((
    '-c', '--controller-manager', '--activate', '--deactivate', '--start', '--stop',
    '--set-state', '--switch-timeout', '--spin-time', '--param-file', '-p'))
_ACTUATION_ADVICE = (
    ' Not blocked. Confirm explicit authorization, an operator, and an independent '
    'stop path before running it; see references/safety-estop.md and '
    'references/evidence-progression.md section 2')

# Budget of the actuation-only work, shared by everything one input causes:
# embedded commands analyzed on their own (at most _ACTUATION_CANDIDATES, and
# their text plus parsed request payloads within the character budget) and
# one deadline per process, well inside the PreToolUse time limit. A report
# waits for the bundle version no longer than that either. The clock and the
# start time are module attributes so that tests can move them.
_ACTUATION_CANDIDATES = 8
_ACTUATION_SECONDS = 4.0
_PAYLOAD_MAX_CHARS = 4096
_clock = time.monotonic
_PROCESS_START = _clock()
_TOO_MANY = 'too many embedded commands are not inspected'
_TOO_MUCH_TEXT = 'embedded text beyond the analysis budget is not inspected'
_OUT_OF_TIME = 'the analysis stopped at its time budget'
_BUDGET_NOTES = (_TOO_MANY, _TOO_MUCH_TEXT, _OUT_OF_TIME)

# Options of the ros2 command-line parsers, as (options that take a value,
# flags, whether an option looks like a negative number). Each table is the
# union of the releases Humble ros2cli 0.18.21, Jazzy 0.32.14, Kilted 0.38.6,
# Lyrical 0.40.11 and Rolling 0.43.0 (docs/sources.json `ros2run-run-*`,
# `ros2cli-*`, `ros2topic-pub-rolling`, `ros2service-call-*`, `ros2param-*`,
# `ros2lifecycle-set-rolling`, `ros2action-send-goal-rolling`). An
# option missing from one release only makes that release reject the
# command, so the union never hides a command that runs.
#   ros2cli/cli.py: --use-python-default-buffering (all), --color (Rolling).
_ROS2_GLOBAL_FLAGS = frozenset(('--use-python-default-buffering', '--color'))
#   ros2topic/command/topic.py and ros2service/command/service.py (all);
#   ros2controlcli/command/control.py adds no option of its own (ros2_control
#   2.54.4 to 6.14.0, docs/sources.json `ros2controlcli-command-rolling`).
_ROS2_COMMAND_FLAGS = {'topic': frozenset(('--include-hidden-topics',)),
                       'service': frozenset(('--include-hidden-services',)),
                       'param': frozenset(), 'action': frozenset(),
                       'lifecycle': frozenset(), 'control': frozenset()}
#   ros2cli/node/direct.py add_arguments (humble L90-97, jazzy and kilted
#   L96-103, lyrical and rolling L93-100) and node/strategy.py --no-daemon
#   (humble L74-80, lyrical and rolling L81-87).
_DIRECT_VALUES = ('--spin-time',)
_DIRECT_FLAGS = ('-s', '--use-sim-time')
_STRATEGY_FLAGS = _DIRECT_FLAGS + ('--no-daemon',)
#   add_qos_arguments: ros2topic/api (Jazzy, Kilted), ros2cli/qos.py (Lyrical,
#   Rolling); Humble pub.py declares the first five itself.
_QOS_VALUES = ('--qos-profile', '--qos-depth', '--qos-history', '--qos-reliability',
               '--qos-durability', '--qos-liveliness',
               '--qos-liveliness-lease-duration-seconds')
_VERB_OPTIONS = {
    # ros2topic/verb/pub.py: --stdin (Jazzy on), --yaml-file (Kilted on).
    ('topic', 'pub'): (
        frozenset(('-r', '--rate', '-p', '--print', '-t', '--times', '-w',
                   '--wait-matching-subscriptions', '--max-wait-time-secs',
                   '--keep-alive', '-n', '--node-name', '--yaml-file')
                  + _QOS_VALUES + _DIRECT_VALUES),
        frozenset(('-1', '--once', '--stdin') + _DIRECT_FLAGS), True),
    # ros2service/verb/call.py: --stdin (Jazzy on), QoS (Kilted on),
    # --timeout (Lyrical on). No node options.
    ('service', 'call'): (frozenset(('-r', '--rate', '--timeout') + _QOS_VALUES),
                          frozenset(('--stdin',)), False),
    # ros2action/verb/send_goal.py: --stdin (Jazzy on).
    ('action', 'send_goal'): (frozenset(('-t', '--timeout')),
                              frozenset(('-f', '--feedback', '--stdin')), False),
    # ros2param/verb/set.py: --timeout (Jazzy on); params_and_values nargs='+',
    # --atomic and --service-timeout (Lyrical on).
    ('param', 'set'): (frozenset(('--timeout', '--service-timeout') + _DIRECT_VALUES),
                       frozenset(('--include-hidden-nodes', '--atomic') + _STRATEGY_FLAGS),
                       False),
    # ros2param/verb/load.py: --timeout (Jazzy on), --service-timeout (Lyrical
    # on).
    ('param', 'load'): (frozenset(('--timeout', '--service-timeout') + _DIRECT_VALUES),
                        frozenset(('--include-hidden-nodes', '--no-use-wildcard')
                                  + _STRATEGY_FLAGS), False),
    # ros2lifecycle/verb/set.py: --timeout (Lyrical on).
    ('lifecycle', 'set'): (frozenset(('--timeout',) + _DIRECT_VALUES),
                           frozenset(('--include-hidden-nodes',) + _STRATEGY_FLAGS), False),
    # ros2controlcli/verb/load_controller.py of ros2_control 2.54.4 (Humble),
    # 4.50.0 (Jazzy), 5.21.0 (Kilted) and 6.14.0 (Lyrical, Rolling): the direct
    # node options, --set-state and api add_controller_mgr_parsers (-c,
    # --include-hidden-nodes, and from 4.50.0 --ros-args, an
    # argparse.REMAINDER, which this table reads as taking one word:
    # _ros2_control also reads the words before it on their own).
    # docs/sources.json `ros2controlcli-load-controller-*` and
    # `ros2controlcli-api-*`.
    ('control', 'load_controller'): (
        frozenset(('--set-state', '-c', '--controller-manager', '--ros-args')
                  + _DIRECT_VALUES),
        frozenset(('--include-hidden-nodes',) + _DIRECT_FLAGS), False),
    # ros2controlcli/verb/reload_controller_libraries.py of the same releases.
    # Humble has no --ros-args and refuses it. From 4.50.0 on it takes every
    # word after it: _own_words ends the options there, so that this table
    # only reads `--ros-args=word`, which takes that one word.
    ('control', 'reload_controller_libraries'): (
        frozenset(('-c', '--controller-manager', '--ros-args') + _DIRECT_VALUES),
        frozenset(('--force-kill', '--include-hidden-nodes') + _DIRECT_FLAGS), False),
}
# argparse treats a word like `-5` or `-.5` as a positional unless the parser
# has an option that looks like a negative number (CPython Lib/argparse.py,
# _negative_number_matcher in 3.10 to 3.13). Python 3.14 matches only the
# start (`-\.?\d`), so a word such as `-1e5` that it alone reads as a number
# is noted here as an unknown option: not read, never clean.
_NEGATIVE_NUMBER = re.compile(r'^-\d+$|^-\d*\.\d+$')

# Vocabulary of service and topic names (heuristic). The verbs come from
# drivers whose services switch power, execution or motion: the Universal
# Robots dashboard client (power_on, play, resume, brake_release,
# unlock_protective_stop) and spot_ros2 (power_on, stand, sit, undock), see
# docs/sources.json `ur-dashboard-client-services` and `spot-ros2-services`.
# A name outside it (`resend_robot_program`, Spot `claim`) is not detected.
_ENERGIZE = frozenset(('enable', 'power', 'energize', 'engage', 'unlock', 'release'))
_EXECUTE = frozenset(('play', 'resume', 'continue', 'unpause', 'start'))
_MOTION_VERBS = frozenset(('stand', 'sit', 'dock', 'undock', 'move', 'jog', 'homing'))
_HARDWARE = frozenset(('motor', 'drive', 'servo', 'actuator', 'joint', 'wheel', 'axis',
                       'brake', 'torque', 'robot', 'base', 'arm', 'manipulator', 'leg',
                       'gripper'))
_QUERY = frozenset(('get', 'list', 'describe', 'is', 'has', 'query', 'read', 'count'))
# A status or state noun after the verb names a reading (`power_status`);
# heuristic as well.
_STATE_NOUNS = frozenset(('status', 'state'))
_PARTICLES = frozenset(('on', 'up'))
_ACTION_VERBS = _ENERGIZE | _EXECUTE | _MOTION_VERBS
_VOCABULARY = _ACTION_VERBS | _HARDWARE | _QUERY | _STATE_NOUNS | _PARTICLES
# std_srvs/srv/SetBool.srv L1 and example_interfaces/srv/SetBool.srv: "bool
# data # e.g. for hardware enabling / disabling" (all five releases). Bool
# messages carry no such meaning (std_msgs/msg/Bool.msg L1-4 is a deprecated
# example type), so a Bool topic is never more than unread.
_SET_BOOL_PACKAGES = frozenset(('std_srvs', 'example_interfaces', ''))
_BOOL_PACKAGES = frozenset(('std_msgs', 'example_interfaces', ''))
# rcl_interfaces/srv/SetParameters[Atomically]: rclpy parameter_service.py
# sets every entry of `parameters` (humble L145-171, rolling L133-167).
_PARAMETER_SERVICES = frozenset(('SetParameters', 'SetParametersAtomically'))
# lifecycle_msgs/msg/Transition.msg L22: TRANSITION_ACTIVATE = 3. The
# lifecycle node matches the label first and the id only when the label is
# empty (rclpy lifecycle/node.py humble L352-358; rclcpp humble
# lifecycle_node_interface_impl.hpp L234-235, rolling .cpp L236-237).
_TRANSITION_ACTIVATE = 3


class _Unparsed(Exception):
    """The scanner met shell syntax it does not interpret."""


class _Budget:
    """Actuation-only work allowed for one input (see _ACTUATION_CANDIDATES)."""

    def __init__(self):
        self.candidates_left = _ACTUATION_CANDIDATES
        self.chars_left = (_ACTUATION_MAX_DEPTH + 1) * _ACTUATION_MAX_CHARS

    @staticmethod
    def expired():
        return _clock() - _PROCESS_START > _ACTUATION_SECONDS

    def spend(self, chars, out, candidate=True):
        """Take *chars* characters (and one candidate); False after a note when over budget."""
        if self.expired():
            out.abstain(_OUT_OF_TIME)
            return False
        if candidate and self.candidates_left <= 0:
            out.abstain(_TOO_MANY)
            return False
        if chars > self.chars_left:
            out.abstain(_TOO_MUCH_TEXT)
            return False
        self.candidates_left -= 1 if candidate else 0
        self.chars_left -= chars
        return True


class _Analysis:
    def __init__(self, actuation=False, budget=None, embedded=False, fed=False, exact=False):
        # (words, here-documents, depth, meta); a word is (text, dynamic) and
        # meta holds the word spans in the scanned text, whether the command
        # redirects its output to a file, the separator that ended it, and
        # `fed` and `last` as below.
        self.commands = []
        # (number of commands before it, mark, depth): where a subshell opens
        # `(` and closes `)`, where the commands of a substitution begin `$(`
        # and end `$)`, and the separator (`&&`, `||`, `;`, ...) that follows
        # a subshell or an empty command. Read by claude_hook.test_runs only.
        self.marks = []
        self.executed = []  # (program, arguments) of every command that would run
        self.grouped = False  # a subshell or brace group appears at the top level
        self.issues = []
        self.reasons = []
        # Actuation-only: the analysis built by analyze_actuation. Its own
        # abstentions go to notes, never to reasons (see the comment above).
        self.actuation = actuation
        self.budget = budget
        self.notes = []
        self._noted = set()
        self.unread_ros2 = False  # a ros2 command here could not be judged
        # Actuation-only: a command guessed in the arguments of a program
        # outside the tables (see _inspect_other and _mentions_ros2).
        self.embedded = embedded
        # Of the command being inspected, read by _inspect_shell only: a pipe,
        # a redirection or a here-document gives it input, and no command
        # follows it in its text, outside any group or compound command.
        self.fed = fed
        self.last = True
        # How the options of a shell are read (see _shell_options). The first
        # analysis of a text takes only `-o` and `-O` on their own to have a
        # value. Where the shell itself reads the options in another way it
        # sets `reread`, and the text is analyzed once more, exactly. What
        # either analysis finds counts, so the second only adds to the first.
        self.exact = exact
        self.reread = False

    def skip(self, reason):
        if reason not in self.reasons:
            self.reasons.append(reason)

    def abstain(self, reason):
        if reason not in self._noted:
            self._noted.add(reason)
            self.notes.append(reason)

    def add(self, confidence, what):
        message = (('Actuation command: ' if confidence == 'high' else 'Possible actuation: ')
                   + what[:200] + ' can move hardware or change a motion gate.'
                   + _ACTUATION_ADVICE)
        if not any(issue['message'] == message for issue in self.issues):
            self.issues.append({'file': '<bash>', 'line': 0, 'severity': 'warning',
                                'message': message, 'category': 'actuation',
                                'confidence': confidence})


def _balanced(text, start):
    """Index just past the parenthesis matching the one at *start*."""
    depth, i, n = 0, start, len(text)
    while i < n:
        char = text[i]
        if char == '\\':
            i += 2
            continue
        if char == "'":
            end = text.find("'", i + 1)
            if end < 0:
                break
            i = end + 1
            continue
        if char == '"':
            i += 1
            while i < n and text[i] != '"':
                if text[i] == '\\':
                    i += 1
                elif text.startswith('$(', i):
                    i = _balanced(text, i + 1) - 1
                i += 1
            if i >= n:
                break
            i += 1
            continue
        if char == '(':
            depth += 1
        elif char == ')':
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise _Unparsed('unbalanced quote or parenthesis')


def _scan_commands(text, depth, out):
    """Split shell text into simple commands, keeping what quoting meant."""
    if depth > _ACTUATION_MAX_DEPTH:
        out.skip('command nesting is deeper than the analysis follows')
        return
    n = len(text)
    words, heredocs, pending, spans = [], [], [], []
    state = {'buf': [], 'word': False, 'dynamic': False, 'skip': False,
             'delimiter': None, 'quoted': False, 'pos': 0, 'start': 0,
             'redirect': '', 'to_file': False, 'fed': out.fed}
    final = None  # the meta of the last command, unless a parenthesis follows it

    def literal(chunk):
        if not state['word']:
            state['start'] = state['pos']
        state['buf'].append(chunk)
        state['word'] = True

    def end_word():
        if not state['word']:
            return
        value = ''.join(state['buf'])
        if state['delimiter'] is not None:
            doc = {'delimiter': value, 'strip_tabs': state['delimiter'],
                   'quoted': state['quoted'], 'body': None}
            heredocs.append(doc)
            pending.append(doc)
            state['delimiter'] = None
        elif state['skip']:
            state['skip'] = False
            if state['redirect'] == 'out' and value != '/dev/null':
                state['to_file'] = True
        else:
            words.append((value, state['dynamic']))
            spans.append((state['start'], state['pos']))
        state.update(buf=[], word=False, dynamic=False, quoted=False)

    def end_command(separator):
        nonlocal words, heredocs, spans, final
        end_word()
        if words or heredocs:
            final = {'spans': spans, 'redirect_out': state['to_file'], 'sep': separator,
                     'fed': state['fed'], 'last': False}
            out.commands.append((words, heredocs, depth, final))
            state['fed'] = out.fed
            if depth == 0 and any(text in ('{', '}') and not dynamic
                                  for text, dynamic in words):
                out.grouped = True
        elif separator not in ('end', '(', ')'):
            out.marks.append((len(out.commands), separator, depth))
        words, heredocs, spans = [], [], []
        state.update(skip=False, delimiter=None, to_file=False)
        if separator == '|':
            state['fed'] = True
        elif separator in ('(', ')'):
            final = None

    def substitution(start, placeholder):
        """`$(`, `<(` or `>(` at *start*: its commands run; return the next index."""
        end = _balanced(text, start + 1)
        out.marks.append((len(out.commands), '$(', depth + 1))
        _scan_commands(text[start + 2:end - 1], depth + 1, out)
        out.marks.append((len(out.commands), '$)', depth + 1))
        literal(placeholder)
        state['dynamic'] = True
        return end

    def dollar(i, in_double):
        if text.startswith('$((', i):
            end = _balanced(text, i + 1)
            literal(text[i:end])
            state['dynamic'] = True
            return end
        if text.startswith('$(', i):
            return substitution(i, '$()')
        if text.startswith('${', i):
            end = text.find('}', i)
            if end < 0:
                raise _Unparsed('unbalanced parameter expansion')
            literal(text[i:end + 1])
            state['dynamic'] = True
            return end + 1
        if not in_double and text.startswith("$'", i):
            j = i + 2
            while j < n and text[j] != "'":
                j += 2 if text[j] == '\\' else 1
            if j >= n:
                raise _Unparsed('unbalanced quote')
            decoded = _decode_escapes(text[i + 2:j], 'ansi_c')
            if decoded is None:
                # An escape this does not model: the word is not known text.
                literal(text[i + 2:j])
                state['dynamic'] = True
            else:
                literal(decoded[0])
            return j + 1
        match = _VARIABLE.match(text, i + 1)
        if not match:
            literal('$')
            return i + 1
        literal(text[i:match.end()])
        state['dynamic'] = True
        return match.end()

    def backtick(i):
        j, inner = i + 1, []
        while j < n and text[j] != '`':
            if text[j] == '\\' and j + 1 < n:
                j += 1
            inner.append(text[j])
            j += 1
        if j >= n:
            raise _Unparsed('unbalanced backtick')
        out.marks.append((len(out.commands), '$(', depth + 1))
        _scan_commands(''.join(inner), depth + 1, out)
        out.marks.append((len(out.commands), '$)', depth + 1))
        literal('$()')
        state['dynamic'] = True
        return j + 1

    def heredoc_bodies(i):
        for doc in pending:
            lines = []
            while True:
                if i >= n:
                    out.skip('a here-document is not terminated')
                    del pending[:]
                    return n
                end = text.find('\n', i)
                end = n if end < 0 else end
                line = text[i:end]
                i = min(end + 1, n)
                if (line.lstrip('\t') if doc['strip_tabs'] else line) == doc['delimiter']:
                    break
                lines.append(line)
            doc['body'] = '\n'.join(lines)
        del pending[:]
        return i

    i = 0
    while i < n:
        char = text[i]
        state['pos'] = i
        if char == '\\':
            if text.startswith('\\\n', i):
                i += 2
                continue
            literal(text[i + 1:i + 2])
            if state['delimiter'] is not None:
                state['quoted'] = True
            i += 2
        elif char == "'":
            end = text.find("'", i + 1)
            if end < 0:
                raise _Unparsed('unbalanced quote')
            literal(text[i + 1:end])
            if state['delimiter'] is not None:
                state['quoted'] = True
            i = end + 1
        elif char == '"':
            literal('')
            if state['delimiter'] is not None:
                state['quoted'] = True
            i += 1
            while i < n and text[i] != '"':
                if text[i] == '\\' and i + 1 < n:
                    if text[i + 1] == '\n':
                        i += 2
                    elif text[i + 1] in '"\\$`':
                        literal(text[i + 1])
                        i += 2
                    else:
                        literal('\\')
                        i += 1
                elif text[i] == '$':
                    i = dollar(i, True)
                elif text[i] == '`':
                    i = backtick(i)
                else:
                    literal(text[i])
                    i += 1
            if i >= n:
                raise _Unparsed('unbalanced quote')
            i += 1
        elif char == '$':
            i = dollar(i, False)
        elif char == '`':
            i = backtick(i)
        elif char in ' \t\r':
            end_word()
            i += 1
        elif char == '\n':
            end_command('\n')
            i = heredoc_bodies(i + 1) if pending else i + 1
        elif char == ';':
            end_command(';')
            i += 1
        elif char == '&':
            if text.startswith('&&', i):
                end_command('&&')
                i += 2
            elif text.startswith('&>', i):
                end_word()
                i += 3 if text.startswith('&>>', i) else 2
                state.update(skip=True, redirect='out')
            else:
                end_command('&')
                i += 1
        elif char == '|':
            # `|` and `|&` connect a pipeline; `||` separates commands.
            end_command('||' if text.startswith('||', i) else '|')
            i += 2 if text[i + 1:i + 2] in ('|', '&') else 1
        elif char in '()':
            end_command(char)
            out.marks.append((len(out.commands), char, depth))
            if depth == 0:
                out.grouped = True
            i += 1
        elif char in '<>':
            if text.startswith(char + '(', i):
                i = substitution(i, char + '()')
                continue
            if state['word'] and ''.join(state['buf']).isdigit() and not state['dynamic']:
                state.update(buf=[], word=False)  # a file descriptor, not a word
            else:
                end_word()
            state['fed'] = state['fed'] or char == '<'
            if text.startswith('<<<', i):
                i += 3
                state.update(skip=True, redirect='in')
            elif text.startswith('<<', i):
                i += 2
                strip = text[i:i + 1] == '-'
                i += 1 if strip else 0
                state['delimiter'] = strip
            else:
                kind = 'out' if char == '>' else 'in'
                i += 1
                if text[i:i + 1] in ('>', '|'):
                    i += 1
                if text[i:i + 1] == '&':
                    i += 1
                    kind = 'dup'  # `>&2`, `2>&1`: a descriptor, not a file
                state.update(skip=True, redirect=kind)
        elif char == '#' and not state['word']:
            end = text.find('\n', i)
            i = n if end < 0 else end
        else:
            literal(char)
            i += 1
    state['pos'] = n
    end_command('end')
    if final is not None:
        final['last'] = True
    if pending:
        out.skip('a here-document is not terminated')


def _scan_heredoc_substitutions(body, depth, out):
    """An unquoted here-document expands `$(...)` and backticks before use."""
    i, n = 0, len(body)
    while i < n:
        if body[i] == '\\':
            i += 2
        elif body.startswith('$((', i):
            i = _balanced(body, i + 1)
        elif body.startswith('$(', i):
            end = _balanced(body, i + 1)
            _scan_commands(body[i + 2:end - 1], depth + 1, out)
            i = end
        elif body[i] == '`':
            end = body.find('`', i + 1)
            if end < 0:
                raise _Unparsed('unbalanced backtick')
            _scan_commands(body[i + 1:end], depth + 1, out)
            i = end + 1
        else:
            i += 1


def _strip_wrapper(name, rest):
    """Words after a wrapper's own options: `sudo -u $USER`, `timeout $T`."""
    value_options, positionals = _WRAPPERS[name]
    i = 0
    while i < len(rest):
        text = rest[i][0]
        if text == '--':
            i += 1
            break
        if name == 'env' and _ASSIGNMENT.match(text):
            i += 1
        elif text.startswith('-') and len(text) > 1:
            # A value is consumed whether or not it is literal.
            i += 2 if text in value_options else 1
        else:
            break
    return rest[i + positionals:]


def _skip_options(words, value_options, flags, bundle=''):
    """Index of the first word that is not an option, or None.

    None means an option outside the table was met. Whether it takes a value
    cannot be known, so the position of the executed program is unknown too;
    the caller reports that instead of assuming either answer.
    """
    i = 0
    while i < len(words):
        text, dynamic = words[i]
        if dynamic or not text.startswith('-') or len(text) == 1:
            return i
        if text == '--':
            return i + 1
        if text in value_options:
            i += 2
        elif (text in flags or (text.startswith('--') and '=' in text)
              or (not text.startswith('--') and text[:2] in value_options)  # -eA=1
              or (bundle and re.fullmatch('-[' + bundle + ']+', text))):
            i += 1
        else:
            return None
    return i


# The words of a string that may be a command: `bash -c 'cd x && ros2 ...'`.
_STRING_WORD_SEPARATORS = re.compile(r'[\s;&|()<>`\'"=]+')
# A command string glued to its option: `script -qc'ros2 ...'`.
_GLUED_COMMAND_OPTION = re.compile(r'^-[A-Za-z]*c(?=ros2$)')


def _is_program_name(word):
    """Whether a word among the arguments of another program may name a program.

    A bare name, a path into a bin directory, where ros2 and the programs of
    _COMMAND_STARTS are installed, or one that starts with a variable. Any
    other path is a file or a part of an expression there: `src/ros2`,
    `docs/ssh`, `s/ros2 topic/$NEW/`.
    """
    return '/' not in word or word[0] == '$' or os.path.dirname(word).endswith('bin')


def _names_ros2(word):
    """Whether a word of a command string is ros2."""
    word = _GLUED_COMMAND_OPTION.sub('', word)
    return os.path.basename(word) == 'ros2' and _is_program_name(word)


def _is_ros2_command(words, start):
    """Whether the words from *start* on, after a word named ros2, make it a command.

    Used where the words may be data, and a word named ros2 a directory
    (`--from-paths src/ros2 -y`), a unit or a repository (`-R ros2/ros2 12`).
    A ros2 command goes on with a verb this analysis judges, or a dynamic
    word in its place, and one more word, which is no option but one of that
    verb (`search ros2 control --limit 10`, `-n ros2 "$PKG" --yes`). A dynamic
    word after an option ros2 does not have is the value of it (`-u ros2
    --since $DAY -f`), and one with a slash is a path (`cp ros2 "$WS/x" y`).

    An option that is itself named ros2 (`-cros2`) ends the options: the
    caller looks at it too, so that a run of them is read once.
    """
    verb, own = start, True
    while (verb < len(words) and words[verb][0].startswith('-')
           and not _names_ros2(words[verb][0])):
        own = own and (words[verb][0] == '--' or words[verb][0] in _ROS2_GLOBAL_FLAGS)
        verb += 1
    if verb + 1 >= len(words):
        return False
    (text, dynamic), (following, _dynamic) = words[verb:verb + 2]
    if dynamic:
        return own and '/' not in text and not following.startswith('-')
    options = ('--prefix',) if text == 'run' else _ROS2_COMMAND_FLAGS.get(text)
    return options is not None and (not following.startswith('-') or following == '--'
                                    or bool(_match_long(following, options)))


def _mentions_ros2(words, out):
    """Whether a command whose arguments are not read may run ros2.

    Any word that contains `ros2` or names a shell may. In a command guessed
    in the arguments of a program outside the tables (out.embedded), whose
    words may all be data, only a ros2 command counts, in words of its own or
    in a string. `git add script ros2_control.yaml` names no ros2 command;
    `unbuffer screen -dmS x ros2 topic list` does.
    """
    if out.embedded:
        parts = [(part, '$' in part) for text, _dynamic in words
                 for part in _STRING_WORD_SEPARATORS.split(text.replace('\\', '')) if part]
        return any(_names_ros2(part) and _is_ros2_command(parts, index + 1)
                   for index, (part, _dynamic) in enumerate(parts))
    return any(not dynamic and ('ros2' in text or os.path.basename(text) in _SHELLS)
               for text, dynamic in words)


def _launched_argv(name, rest):
    """The argv a launcher runs: a list (possibly empty), or None when unknown."""
    if name in _CONTAINER_TOOLS:
        verb, args = '', rest
        if name != 'docker-compose':
            i = _skip_options(rest, *_DOCKER_GLOBAL)
            if i is None:
                return None
            if i >= len(rest) or rest[i][1]:
                return []
            verb, args = rest[i][0], rest[i + 1:]
        if name == 'docker-compose' or verb == 'compose':
            i = _skip_options(args, *_COMPOSE_GLOBAL)
            if i is None:
                return None
            if i >= len(args) or args[i][1]:
                return []
            verb, args = 'compose ' + args[i][0], args[i + 1:]
        if verb not in _CONTAINER_VERBS:
            return []  # logs, ps, build, ...: nothing is executed
        i = _skip_options(args, *_CONTAINER_VERBS[verb])
        if i is None:
            return None
        argv = args[i + 1:]  # after the container, image or service name
        options = [text for text, _dynamic in args[:i]]
        for index, text in enumerate(options):
            # The image arguments become the arguments of the entry point.
            if text == '--entrypoint' and index + 1 < i:
                return [args[index + 1]] + argv
            if text.startswith('--entrypoint='):
                return [(text.split('=', 1)[1], args[index][1])] + argv
        return argv
    if name == 'kubectl':
        texts = [text for text, dynamic in rest if not dynamic]
        if 'exec' not in texts:
            return []
        for index, (text, dynamic) in enumerate(rest):
            if text == '--' and not dynamic:
                return rest[index + 1:]
        return None  # `kubectl exec pod cmd` without `--`: the split is ambiguous
    if name == 'xargs':
        i = _skip_options(rest, *_XARGS_OPTIONS)
        return None if i is None else rest[i:]
    return []


def _inspect_launcher(name, rest, heredocs, depth, out):
    """A program that runs other programs; True when here-documents were consumed."""
    if name == 'find':
        for index, (text, dynamic) in enumerate(rest):
            if not dynamic and text in _FIND_EXEC:
                argv = []
                for word in rest[index + 1:]:
                    if not word[1] and word[0] in (';', '+'):
                        break
                    argv.append(word)
                _inspect_command(argv, [], depth, out)
        return False
    if name == 'watch':
        i = _skip_options(rest, *_WATCH_OPTIONS)
        if i is None:
            if _mentions_ros2(rest, out):
                out.skip('an unrecognized watch option hides the command position')
        elif i < len(rest):
            # watch hands its arguments, joined, to `sh -c`.
            _scan_commands(' '.join(text for text, _dynamic in rest[i:]), depth + 1, out)
        return False
    if name == 'tmux':
        i = _skip_options(rest, *_TMUX_GLOBAL)
        if i is None:
            if _mentions_ros2(rest, out):
                out.skip('an unrecognized tmux option hides the command position')
            return False
        if i >= len(rest) or rest[i][1] or rest[i][0] not in _TMUX_COMMAND_VERBS:
            return False
        args, index = rest[i + 1:], 0
        while index < len(args):
            text, dynamic = args[index]
            if not dynamic and text in _TMUX_VALUE_OPTIONS:
                index += 2  # `-t "$PANE"`: a target, not a command
                continue
            if dynamic:
                out.skip('a command string built at run time is not inspected')
            elif text == 'ros2':
                _scan_commands(' '.join(word for word, _dynamic in args[index:]),
                               depth + 1, out)
                break
            elif 'ros2' in text:
                _scan_commands(text, depth + 1, out)
            index += 1
        return False
    argv = _launched_argv(name, rest)
    if argv is None:
        if _mentions_ros2(rest, out):
            out.skip('an unrecognized ' + name + ' option hides the command position')
        return False
    return _inspect_command(argv, heredocs, depth, out)


def _positionals(args, value_options):
    """Positional words of a ros2 verb, skipping options and their values."""
    result, i = [], 0
    while i < len(args):
        text, dynamic = args[i]
        if not dynamic and text.startswith('-') and len(text) > 1:
            takes_value = '=' not in text and (
                text in value_options or text.startswith('--qos-'))
            i += 2 if takes_value else 1
            continue
        result.append(args[i])
        i += 1
    return result


def _segments(name):
    return [part for part in name.lower().strip('/').split('/') if part]


def _interface(type_name):
    """('pkg', 'Name') from pkg/msg/Name, pkg/Name or a bare Name."""
    parts = [part for part in type_name.split('/') if part]
    return (parts[0] if len(parts) > 1 else '', parts[-1] if parts else '')


def _is_tutorial(name, type_name):
    return (_interface(type_name)[0] in _TUTORIAL_PACKAGES
            or any(_TURTLE_SEGMENT.match(part) for part in _segments(name)))


def _gate_parameter(name):
    """Whether _GATE_PARAMETER.search(name) matches, in time linear in the name.

    After max or min, and one optional `_` or `.`, the pattern needs a
    quantity (vel, acc, ...) within the same run of word characters. Each run
    is searched once for its last quantity, and every max or min in the run is
    compared with that position.
    """
    if _GATE_WORD.search(name):
        return True
    run_end = last = -1
    for bound in _GATE_BOUND.finditer(name):
        start, end = bound.span()
        if start >= run_end:
            run_end, last = _WORD_RUN.match(name, start).end(), -1
            for quantity in _GATE_QUANTITY.finditer(name, start, run_end):
                last = quantity.start()
        if end < run_end:
            if last >= end:
                return True
        elif name[end:end + 1] == '.':
            # `max.vel`: the quantity is in the run after the dot.
            after = _WORD_RUN.match(name, end + 1).end()
            if _GATE_QUANTITY.search(name, end + 1, after):
                return True
    return False


def _classify_ros2_legacy(args, out):
    """The 1.12 judgement of one `ros2 ...` invocation.

    The destructive check reads the reasons recorded here (an unread command
    keeps its pattern verdict), so this stays as it was; its findings are not
    used. _classify_ros2 is the actuation judgement.
    """
    if len(args) < 2:
        return
    if args[0][1] or args[1][1]:
        out.skip('ros2 verb is not literal')
        return
    verb, sub, rest = args[0][0], args[1][0], args[2:]

    def named(words, count):
        """(texts, any dynamic) of the first *count* positionals; missing ones are ''."""
        chosen = list(words[:count])
        return ([text for text, _dynamic in chosen] + [''] * (count - len(chosen)),
                any(dynamic for _text, dynamic in chosen))

    # In every branch the literal part is classified first: `/$NS/cmd_vel` ends
    # in a motion topic whatever the namespace expands to. Only when nothing
    # matches and a name is not literal is the command reported as unread.
    if (verb, sub) == ('topic', 'pub'):
        (topic, type_name), dynamic = named(_positionals(rest, _TOPIC_PUB_VALUE_OPTIONS), 2)
        if _is_tutorial(topic, type_name):
            return
        parts = _segments(topic)
        controller_command = (len(parts) >= 2 and parts[-2].endswith('controller')
                              and parts[-1] in ('commands', 'command', 'reference'))
        if (controller_command or (parts and _MOTION_TOPIC.match(parts[-1]))
                or _interface(type_name)[1] in _MOTION_MESSAGES):
            out.add('high', '`ros2 topic pub` to ' + (topic or 'a ' + type_name + ' topic'))
        elif dynamic:
            # A harmless-looking type does not settle it: controller command
            # topics carry plain std_msgs arrays.
            out.skip('ros2 topic pub target is not literal')
    elif (verb, sub) == ('action', 'send_goal'):
        (name, type_name), dynamic = named(_positionals(rest, _SEND_GOAL_VALUE_OPTIONS), 2)
        if _is_tutorial(name, type_name):
            return
        parts = _segments(name)
        if (_interface(type_name)[1] in _MOTION_ACTIONS
                or (parts and _MOTION_ACTION_NAME.match(parts[-1]))):
            out.add('high', '`ros2 action send_goal` to ' + (name or type_name))
        elif dynamic:
            out.skip('ros2 action send_goal target is not literal')
        else:
            out.add('low', '`ros2 action send_goal` to ' + (name or 'an action')
                    + ' may command motion, and if it does it')
    elif (verb, sub) == ('service', 'call'):
        (name, type_name), dynamic = named(_positionals(rest, _SERVICE_CALL_VALUE_OPTIONS), 2)
        if _is_tutorial(name, type_name):
            return
        parts = _segments(name)
        if (_STOP_PATH_SERVICE.search(name.lower())
                or (parts and _CONTROLLER_SERVICE.match(parts[-1]))):
            out.add('high', '`ros2 service call` to ' + name)
        elif dynamic:
            out.skip('ros2 service call target is not literal')
    elif verb == 'control':
        if sub in ('switch_controllers', 'set_controller_state',
                   'set_hardware_component_state'):
            out.add('high', '`ros2 control ' + sub + '`')
        elif sub == 'load_controller':
            texts = [text for text, _dynamic in rest]
            if any(text in ('--set-state=active', '--set-state=start') for text in texts) or any(
                    text == '--set-state' and following in ('active', 'start')
                    for text, following in zip(texts, texts[1:])):
                out.add('high', '`ros2 control load_controller --set-state active`')
    elif (verb, sub) == ('lifecycle', 'set'):
        (node, transition), dynamic = named(
            _positionals(rest, frozenset(('--spin-time',))), 2)
        if dynamic:
            out.skip('ros2 lifecycle set target is not literal')
        elif transition == 'activate':
            out.add('low', '`ros2 lifecycle set ' + node + ' activate` may enable '
                    'a driver or controller, and if it does it')
    elif (verb, sub) == ('param', 'set'):
        (node, parameter), dynamic = named(
            _positionals(rest, frozenset(('--spin-time',))), 2)
        if _gate_parameter(parameter):
            out.add('high', '`ros2 param set` of ' + parameter + ' on ' + node)
        elif dynamic:
            out.skip('ros2 param set target is not literal')
    elif verb == 'run':
        words = [sub] + [text for text, dynamic in rest[:1] if not dynamic]
        if any('teleop' in word.lower() for word in words):
            out.add('high', '`ros2 run` of a teleoperation node')


def _tokens(text):
    """Lower-case tokens of a name segment or type: snake_case and camelCase.

    A plural folds to its singular only when the singular is vocabulary, so
    `motors` is `motor` and `status` stays `status`.
    """
    tokens = []
    for token in re.split(r'[^a-z0-9]+', re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', text).lower()):
        if not token:
            continue
        if token not in _VOCABULARY and token.endswith('s') and token[:-1] in _VOCABULARY:
            token = token[:-1]
        tokens.append(token)
    return tokens


def _name_tokens(text, dynamic):
    """(tokens of the last segment or None when unknown, tokens of the namespace)."""
    segments = [part for part in text.strip('/').split('/') if part]
    if not segments:
        return None, []
    known = [not (dynamic and '$' in part) for part in segments]
    last = _tokens(segments[-1]) if known[-1] else None
    space = [token for part, ok in zip(segments[:-1], known) if ok for token in _tokens(part)]
    return last, space


def _action_verb(tokens):
    """The vocabulary verb in action position of *tokens*, or None.

    Action position: the only token; the first token followed only by
    hardware nouns or a particle (`enable_robot`, `power_on`); or the last
    token after only hardware nouns (`robot_enable`).
    """
    for index, token in enumerate(tokens):
        if token not in _ACTION_VERBS:
            continue
        if (len(tokens) == 1
                or (index == 0 and all(t in _HARDWARE or t in _PARTICLES for t in tokens[1:]))
                or (index == len(tokens) - 1 and all(t in _HARDWARE for t in tokens[:-1]))):
            return token
    return None


def _match_long(text, options):
    """Options of *options* that a long option word names: exact or a unique prefix."""
    name = text.partition('=')[0]
    if name in options:
        return [name]
    return [option for option in options if option.startswith(name)]


def _leading_options(args, flags, where, out):
    """Index of the first positional after the options of a ros2 (sub)parser.

    None when -h/--help is among them: argparse prints help and nothing runs.
    An option outside the table is passed over, and noted when a word follows
    the options: `ros2 --version` alone names no verb, so nothing can run.
    """
    longs = sorted(option for option in flags if option.startswith('--')) + ['--help']
    unknown, start = '', len(args)
    for index, (text, dynamic) in enumerate(args):
        if dynamic or not text.startswith('-') or text == '-':
            start = index
            break
        if text == '--':
            start = index + 1
            break
        matches = _match_long(text, longs) if text.startswith('--') else (
            [text] if text in flags or text == '-h' else [])
        if matches in (['-h'], ['--help']):
            return None
        if len(matches) != 1:
            unknown = unknown or text
    if unknown and start < len(args):
        out.abstain('unrecognized option ' + unknown.partition('=')[0][:20] + ' of ' + where)
    return start


def _verb_options(args, verb, out):
    """(positional words, {option: value word or None for a flag}) of a ros2 verb.

    The words are split as the verb's argparse parser splits them.

    None when -h/--help is consumed as an option: argparse prints help and
    nothing runs. Accepted forms: `--opt=value`, a unique prefix of a long
    option (argparse allow_abbrev), `-r10`, bundled flags, and `--` before
    positionals. A value option takes the next word whatever it is, so
    `-r --help` is not help (argparse would refuse it; reading on is the
    conservative side). An option outside the table, or an ambiguous prefix,
    is noted and read as a flag.
    """
    value_options, flags, negative = _VERB_OPTIONS[verb]
    where = 'ros2 ' + ' '.join(verb)
    longs = sorted(option for option in value_options | flags if option.startswith('--'))
    longs.append('--help')
    positionals, values, i = [], {}, 0
    unknowns = []

    def unknown(text):
        if not unknowns:  # the first one says enough
            out.abstain('unrecognized option ' + text.partition('=')[0][:20] + ' of ' + where)
        unknowns.append(text)

    while i < len(args):
        text, dynamic = args[i]
        i += 1
        if (dynamic or not text.startswith('-') or text == '-'
                or (not negative and _NEGATIVE_NUMBER.match(text))):
            positionals.append((text, dynamic))
            continue
        if text == '--':
            positionals.extend(args[i:])
            break
        if text.startswith('--'):
            matches = _match_long(text, longs)
            if len(matches) != 1:
                if not matches and ' ' in text:
                    positionals.append((text, dynamic))
                else:
                    unknown(text)
                continue
            option = matches[0]
            if option == '--help':
                return None
            if option in flags:
                values[option] = None
            elif '=' in text:
                values[option] = (text.partition('=')[2], False)
            elif i < len(args):
                values[option] = args[i]
                i += 1
            continue
        if '-' + text[1] not in value_options | flags | {'-h'}:
            if ' ' in text:
                positionals.append((text, dynamic))
            else:
                unknown(text)
            continue
        for index in range(1, len(text)):
            option = '-' + text[index]
            if option == '-h':
                return None
            if option in value_options:
                attached = text[index + 1:]
                if attached.startswith('='):
                    attached = attached[1:]
                if attached:
                    values[option] = (attached, False)
                elif i < len(args):
                    values[option] = args[i]
                    i += 1
                break
            if option not in flags:
                unknown(text)
                break
            values[option] = None
    return positionals, values


def _padded(words, count):
    """The first *count* words; missing ones are empty literals."""
    words = list(words[:count])
    return words + [('', False)] * (count - len(words))


def _turtle(name):
    return any(_TURTLE_SEGMENT.match(part) for part in _segments(name))


class _HelpRequested(Exception):
    """argparse would print help and exit: nothing runs."""


class _ParserExit(Exception):
    """argparse would print an error and exit: nothing runs."""


class _HelpAction(argparse.Action):
    """-h/--help of an upstream parser, raised when argparse consumes it."""

    def __init__(self, option_strings, dest, **_kwargs):
        super().__init__(option_strings, dest, nargs=0, default=argparse.SUPPRESS)

    def __call__(self, parser, namespace, values, option_string=None):
        raise _HelpRequested()


class _QuietParser(argparse.ArgumentParser):
    """argparse calls error() for a usage error; it would print and exit."""

    def error(self, message):
        raise _ParserExit(message)


_RUN_PARSERS: dict = {}
# Words read to find the package and the executable of `ros2 run`. argparse of
# Python 3.10 to 3.12 needs a time that grows with the square of the options
# before them; what follows the executable is passed on as it stands.
_RUN_WORDS = 200
_RUN_NOT_READ = 'the arguments of ros2 run could not be read'


def _run_parser(optional):
    """The parser of `ros2 run` (ros2run/command/run.py), built once per signature.

    Humble, Jazzy and Kilted (L31-53): package_name and executable_name are
    required. Lyrical and Rolling (L40-60): both are nargs='?' and a missing
    executable is chosen interactively. Both take --prefix and pass the
    rest (argparse.REMAINDER) to the executable, whose `--help` is its own.
    """
    if optional not in _RUN_PARSERS:
        parser = _QuietParser(prog='ros2 run', add_help=False)
        parser.add_argument('-h', '--help', action=_HelpAction)
        parser.add_argument('--prefix')
        nargs = '?' if optional else None
        parser.add_argument('package_name', nargs=nargs)
        parser.add_argument('executable_name', nargs=nargs)
        parser.add_argument('argv', nargs=argparse.REMAINDER)
        _RUN_PARSERS[optional] = parser
    return _RUN_PARSERS[optional]


def _one_word(value):
    """The word of a nargs='?' argument: argparse up to Python 3.12 gives a list when a second `--` is by it."""
    if isinstance(value, list):
        return next((text for text in value if text != '--'), None)
    return value


def _ros2_run(rest, depth, out):
    """`ros2 run`, read with both upstream signatures; findings of either count.

    The distro the command will run on is not known here (the hook's own
    environment does not prove it), so the union is the conservative answer.
    """
    texts = ['\0%d' % index if dynamic else text for index, (text, dynamic) in enumerate(rest)]

    def word(value):
        """The word a parsed value came from; a dynamic word is a placeholder."""
        if value.startswith('\0') and value[1:].isdigit() and int(value[1:]) < len(rest):
            return rest[int(value[1:])]
        return value, False

    later = texts[_RUN_WORDS:]
    for optional in (False, True):
        try:
            parsed = _run_parser(optional).parse_args(texts[:_RUN_WORDS])
        except _HelpRequested:
            continue  # nothing runs in this signature
        except _ParserExit:
            if later:  # the words left out may complete the command
                out.abstain(_RUN_NOT_READ)
            continue  # an argparse error: nothing runs in this signature
        except Exception:  # noqa: BLE001 - an emulation failure is not a pass
            out.abstain(_RUN_NOT_READ)
            continue
        package, executable = (_one_word(value) for value in (parsed.package_name, parsed.executable_name))
        if later and executable is None and not parsed.argv:
            out.abstain(_RUN_NOT_READ)
        prefix = []
        if parsed.prefix is not None:
            text, dynamic = word(parsed.prefix)
            try:
                prefix = [(part, dynamic and '$' in part) for part in shlex.split(text)]
            except ValueError:
                if not dynamic:
                    continue  # ros2run's own shlex.split (L69, L109) fails: nothing runs
                prefix = [(text, True)]
        named = [word(value) for value in (package, executable) if value is not None]
        if any('teleop' in text.lower() for text, dynamic in named if not dynamic):
            out.add('high', '`ros2 run` of a teleoperation node')
        if len(named) == 2 and named[0] == ('controller_manager', False):
            program, dynamic = named[1]
            if dynamic:
                out.abstain('the program of controller_manager that ros2 run starts is not literal')
            elif program in _CONTROLLER_PROGRAMS:
                out.add('high', '`ros2 run controller_manager ' + program + '`')
        if not prefix or executable is None:
            continue  # an interactive choice is not followed
        if prefix[0][1]:
            out.abstain('the command name is a variable or substitution')
            continue
        if depth >= _ACTUATION_MAX_DEPTH:
            out.abstain('command nesting is deeper than the analysis follows')
            continue
        # ros2run: shlex.split(prefix) + [executable path] + argv.
        _inspect_command(prefix + [word(executable)] + [word(value) for value in parsed.argv + later],
                         [], depth + 1, out)


def _request(payload, stdin, service, out):
    """The parsed request of a service call, or None after a note.

    ros2service call reads the request with yaml.safe_load (humble L80,
    rolling L102); without one the request is '{}'.
    """
    if payload is None and not stdin:
        return {}
    why = _unreadable_request(payload, stdin, out)
    if why is None:
        data, why = _load_yaml(payload[0])
        if why is None:
            if data is None:
                return {}
            if isinstance(data, dict):
                return data
            why = _WRONG_FIELDS
    if why:
        out.abstain('the request to ' + service[:40] + ' is not read: ' + why)
    return None


_WRONG_FIELDS = 'it does not have the fields of the request'


def _unreadable_request(payload, stdin, out):
    """Why a request payload is not parsed: a reason, '' when the budget noted it, or None."""
    if stdin:
        return 'it comes from standard input'
    text, dynamic = payload
    if dynamic:
        return 'it is not literal'
    if len(text) > _PAYLOAD_MAX_CHARS:
        return 'it is longer than the analysis reads'
    if not out.budget.spend(len(text), out, candidate=False):
        return ''
    return None


def _load_yaml(text):
    """(data, None) as yaml.safe_load reads *text*, or (None, why it was not read).

    PyYAML is imported on first use (as scripts/eval_runner.py _import_yaml
    does), so a command without a request payload never loads it; the C
    loader is used when PyYAML has one.
    """
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError:
        return None, 'PyYAML is not available'
    try:
        loader = getattr(yaml, 'CSafeLoader', yaml.SafeLoader)
        # Without an alias no pair is merged twice.
        if '*' in text and tuple(map(int, re.findall(r'\d+', yaml.__version__)[:3])) < (6, 0, 5):
            loader = _merging_once(loader)
        return yaml.load(text, Loader=loader), None
    except yaml.YAMLError:
        return None, 'it is not valid YAML'
    except Exception:  # noqa: BLE001 - whatever stops the parser is not a pass
        return None, 'it could not be parsed'


def _merging_once(loader):
    """*loader* of PyYAML before 6.0.5, with at most two copies of each pair that `<<` merges more than once.

    Up to 6.0.3 every copy is kept, so nested merges of one anchor multiply:
    450 characters become millions of pairs, and the hook runs into its time
    limit. In 6.0.4 only the merges of an anchor into itself still add up. A
    dict keeps the last copy of a pair and 6.0.4 merges the first one, so both
    stay where their order differs, and the data stays the same.
    """
    class MergingOnce(loader):
        def flatten_mapping(self, node):
            super().flatten_mapping(node)
            first = list(dict.fromkeys(node.value))
            last = list(dict.fromkeys(reversed(node.value)))[::-1]
            node.value = last if first == last else first + last

    return MergingOnce


def _parameter_names(data):
    """Names set by a SetParameters request, or None when the shape is unexpected."""
    entries = data.get('parameters', [])
    if not isinstance(entries, list):
        return None
    names = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get('name', ''), str):
            return None
        names.append(entry.get('name', ''))
    return names


def _activates(data):
    """Whether a ChangeState request asks for activate; None when the shape is unexpected."""
    transition = data.get('transition', {})
    if not isinstance(transition, dict):
        return None
    label, ident = transition.get('label', ''), transition.get('id', 0)
    if not isinstance(label, str) or isinstance(ident, bool) or not isinstance(ident, int):
        return None
    return label == 'activate' if label else ident == _TRANSITION_ACTIVATE


def _forces_reload(data):
    """Whether a ReloadControllerLibraries request forces the reload; None when that is not told.

    Only a bool is an answer. ros2cli hands bool() any other value, so the text
    "false" would force it, and in Python 1 == True and 0 == False.
    """
    force = data.get('force_kill', False)
    return force if isinstance(force, bool) else None


def _typed_request(package, interface, payload, stdin, name, name_dynamic, out):
    """Judge a call by a type that says what it changes; None for any other type.

    'high': a high-confidence finding was added. 'noted': a low-confidence
    finding or an unread request was recorded. 'open': nothing was recorded,
    since the request changes no gate or its node is not known. A reload that
    is not forced is None as well: the name of the service decides.
    """
    if interface in _CONTROLLER_TYPES and package in ('controller_manager_msgs', ''):
        out.add('high', '`ros2 service call` ' + interface + ' on ' + name[:40])
        return 'high'
    if interface == 'ReloadControllerLibraries' and package in ('controller_manager_msgs', ''):
        return _reload_request(interface, payload, stdin, name, out)
    sets = interface in _PARAMETER_SERVICES and package in ('rcl_interfaces', '')
    if not sets and not (interface == 'ChangeState' and package in ('lifecycle_msgs', '')):
        return None
    if not sets and name_dynamic:
        return 'open'  # as `ros2 lifecycle set` with a node that is not literal
    data = _request(payload, stdin, name, out)
    if data is None:
        return 'noted'
    found = _parameter_names(data) if sets else _activates(data)
    if found is None:
        out.abstain('the request to ' + name[:40] + ' is not read: ' + _WRONG_FIELDS)
        return 'noted'
    if sets:
        gates = [entry for entry in found if _gate_parameter(entry)]
        for entry in gates:
            out.add('high', '`ros2 service call` ' + interface + ' of ' + entry[:40]
                    + ' on ' + name[:40])
        return 'high' if gates else 'open'
    if found:
        out.add('low', '`ros2 service call ' + name[:40] + '` ChangeState activate may '
                'enable a driver or controller, and if it does it')
    return 'noted' if found else 'open'


def _reload_request(interface, payload, stdin, name, out):
    """_typed_request for a reload of the controller libraries.

    With force_kill the controller manager stops every active controller;
    without it, it refuses while one is active. A reload that is not forced
    leaves the verdict to the name of the service (None).
    """
    data = _request(payload, stdin, name, out)
    if data is None:
        return 'noted'
    forces = _forces_reload(data)
    if forces is None:
        out.abstain('the request to ' + name[:40] + ' is not read: ' + _WRONG_FIELDS)
        return 'noted'
    if not forces:
        return None
    out.add('high', '`ros2 service call` ' + interface + ' with force_kill on ' + name[:40])
    return 'high'


def _ros2_service_call(rest, out):
    split = _verb_options(rest, ('service', 'call'), out)
    if split is None:
        return
    positionals, values = split
    (name, name_dynamic), (type_name, type_dynamic) = _padded(positionals, 2)
    if _turtle(name):
        return
    literal = not name_dynamic and not type_dynamic
    package, interface = _interface(type_name)
    type_tokens = [] if type_dynamic else _tokens(interface)
    # A literal query type changes nothing, even under a hardware namespace.
    if literal and type_tokens and type_tokens[0] in _QUERY:
        return
    parts = _segments(name)
    if (_STOP_PATH_SERVICE.search(name.lower())
            or (parts and _CONTROLLER_SERVICE.match(parts[-1]))):
        out.add('high', '`ros2 service call` to ' + name)
        return
    last, space = _name_tokens(name, name_dynamic)
    verb = _action_verb(last or [])
    if verb in _MOTION_VERBS or (verb and any(t in _HARDWARE for t in last + space)):
        out.add('high', '`ros2 service call` to ' + name)
        return
    # A service can be remapped to any name (docs/sources.json
    # `rcl-service-name-remap-rolling`), so a type that says what the call does
    # is judged before a name that reports nothing or cannot be judged.
    request = None if type_dynamic else _typed_request(
        package, interface, positionals[2] if len(positionals) > 2 else None,
        '--stdin' in values, name, name_dynamic, out)
    if (request is None and interface == 'ReloadControllerLibraries' and not type_dynamic
            and package in ('controller_manager_msgs', '')
            and sum(dynamic for _text, dynamic in rest) > name_dynamic):
        # A word other than the name, such as an option value, may be several
        # words, a request or --stdin among them (RATE='1 --stdin'): see
        # _ros2_control_reload.
        out.abstain('the request to ' + name[:40] + ' is not read: an argument is not literal')
        request = 'noted'
    if request == 'high':
        return
    unread = ('whether `ros2 service call ' + name[:40] + '` enables, powers or starts '
              'hardware cannot be told from its name and type')
    if verb:
        # Also beside a low-confidence finding: `ask` asks because of this note.
        out.abstain(unread)
        return
    if request:
        if request == 'open' and name_dynamic:
            out.skip('ros2 service call target is not literal')
        return
    if literal and last and last[0] in _QUERY:
        return
    if (interface == 'SetBool' and package in _SET_BOOL_PACKAGES and last
            and all(t in _HARDWARE for t in last)):
        out.add('high', '`ros2 service call` to ' + name)
        return
    if last and any(t in _ACTION_VERBS for t in last):
        if not (literal and last[-1] in _STATE_NOUNS and all(t in _VOCABULARY for t in last)):
            out.abstain(unread)
        return
    if package in _TUTORIAL_PACKAGES and interface != 'SetBool':
        return
    if name_dynamic or type_dynamic:
        out.skip('ros2 service call target is not literal')


def _ros2_topic_pub(rest, out):
    split = _verb_options(rest, ('topic', 'pub'), out)
    if split is None:
        return
    (topic, topic_dynamic), (type_name, type_dynamic) = _padded(split[0], 2)
    if _turtle(topic):
        return
    package, interface = _interface(type_name)
    parts = _segments(topic)
    controller_command = len(parts) >= 2 and (
        parts[-2].endswith('controller') and parts[-1] in _CONTROLLER_TOPICS
        or (parts[-1], package, interface) in _CONTROLLER_COMMANDS)
    if (controller_command or (parts and _MOTION_TOPIC.match(parts[-1]))
            or interface in _MOTION_MESSAGES):
        out.add('high', '`ros2 topic pub` to ' + (topic or 'a ' + type_name + ' topic'))
        return
    last = _name_tokens(topic, topic_dynamic)[0]
    if (not type_dynamic and interface == 'Bool' and package in _BOOL_PACKAGES
            and _action_verb(last or [])):
        out.abstain('whether publishing Bool to ' + topic[:40] + ' enables hardware cannot be '
                    'told from its name and type')
        return
    if (topic_dynamic or type_dynamic) and (package not in _TUTORIAL_PACKAGES
                                            or interface == 'Bool'):
        # A harmless-looking type does not settle it: controller command
        # topics carry plain std_msgs arrays.
        out.skip('ros2 topic pub target is not literal')


def _ros2_send_goal(rest, out):
    split = _verb_options(rest, ('action', 'send_goal'), out)
    if split is None:
        return
    (name, name_dynamic), (type_name, type_dynamic) = _padded(split[0], 2)
    if _turtle(name):
        return
    package, interface = _interface(type_name)
    parts = _segments(name)
    if interface in _MOTION_ACTIONS or (parts and _MOTION_ACTION_NAME.match(parts[-1])):
        out.add('high', '`ros2 action send_goal` to ' + (name or type_name))
    elif package in _TUTORIAL_PACKAGES:
        return
    elif name_dynamic or type_dynamic:
        out.skip('ros2 action send_goal target is not literal')
    else:
        out.add('low', '`ros2 action send_goal` to ' + (name or 'an action')
                + ' may command motion, and if it does it')


def _ros2_param(sub, rest, out):
    split = _verb_options(rest, ('param', sub), out)
    if split is None:
        return
    positionals, values = split
    if sub == 'load':
        # ros2param load hands the file to SetParameters; the file is not
        # opened here, so what it sets is unknown.
        if len(positionals) > 1:
            out.abstain('parameters loaded from ' + positionals[1][0][:40] + ' are not read')
        return
    # Humble to Kilted: node, name, value. Lyrical and Rolling: node and
    # name/value pairs (params_and_values nargs='+'). Every name is checked.
    node = _padded(positionals, 1)[0]
    names = positionals[1::2] or [('', False)]
    gates = [text for text, _dynamic in names if _gate_parameter(text)]
    for parameter in gates:
        out.add('high', '`ros2 param set` of ' + parameter + ' on ' + node[0])
    if not gates and any(dynamic for _text, dynamic in [node] + names):
        out.skip('ros2 param set target is not literal')


def _ros2_lifecycle_set(rest, out):
    split = _verb_options(rest, ('lifecycle', 'set'), out)
    if split is None:
        return
    (node, node_dynamic), (transition, transition_dynamic) = _padded(split[0], 2)
    if node_dynamic or transition_dynamic:
        out.skip('ros2 lifecycle set target is not literal')
    elif transition in ('activate', str(_TRANSITION_ACTIVATE)):
        # ros2lifecycle set compares the label, then str(id) (humble L62-75).
        out.add('low', '`ros2 lifecycle set ' + node + ' ' + transition + '` may enable '
                'a driver or controller, and if it does it')


def _asks_for_help(rest):
    """Whether -h or --help is an option among *rest*: argparse prints help.

    For the verbs of ros2 control that are findings whatever their options.
    After `--` it is an argument, and so it is after --ros-args, an
    argparse.REMAINDER (api add_controller_mgr_parsers, which these verbs use
    as load_controller does; see _VERB_OPTIONS). -h may be bundled with -s,
    the only short flag of these verbs (`-sh`).
    """
    for text, _dynamic in rest:
        if text == '--':
            return False
        option = _match_long(text, ['--help', '--ros-args']) if text.startswith('--') else [text]
        if option == ['--ros-args'] and '=' not in text:
            return False
        if option == ['--help'] or re.fullmatch('-s*h[sh]*', text):
            return True
    return False


def _own_words(rest, sub):
    """The words that the parser of `ros2 control` *sub* reads as its own options.

    --ros-args is an argparse.REMAINDER: the words after it are arguments of
    the node, a --help or --force-kill among them included. `--ros-args=word`
    takes that word only.
    """
    values, flags, _negative = _VERB_OPTIONS['control', sub]
    longs = sorted(option for option in values | flags if option.startswith('--')) + ['--help']
    for index, (text, dynamic) in enumerate(rest):
        if dynamic or not text.startswith('--'):
            continue
        if text == '--':
            break
        if '=' not in text and _match_long(text, longs) == ['--ros-args']:
            return rest[:index]
    return rest


def _ros2_control_reload(rest, out):
    """`ros2 control reload_controller_libraries`: a finding with --force-kill.

    A word with an expansion may become several words when it is not quoted
    (CM='cm --force-kill'), and a word does not say whether it was. So any such
    word leaves the command unread, a --help after it included, unless a
    literal --force-kill already decides. A --help before the first such word
    prints help whatever follows.
    """
    verb = ('control', 'reload_controller_libraries')
    words = _own_words(rest, verb[1])
    split = _verb_options(words, verb, out)
    if split is not None and '--force-kill' in split[1]:
        out.add('high', '`ros2 control reload_controller_libraries --force-kill`')
        return
    literal = next((index for index, (_text, dynamic) in enumerate(words) if dynamic), None)
    if literal is not None and _verb_options(words[:literal], verb, out) is not None:
        out.skip('whether `ros2 control reload_controller_libraries` forces the reload cannot be '
                 'told: an argument is not literal')


def _ros2_control_load(words, out):
    """`ros2 control load_controller`: a finding with --set-state active.

    Read as the verb's parser reads it: `--set active` and `--set-s=active`
    are unique prefixes of --set-state.
    """
    split = _verb_options(words, ('control', 'load_controller'), out)
    if split is None:
        return
    positionals, values = split
    state = values.get('--set-state')
    if state is not None and not state[1] and state[0] in ('active', 'start'):
        out.add('high', '`ros2 control load_controller --set-state active`')
    elif (state is not None and state[1]) or any(
            dynamic and text.startswith('-') for text, dynamic in positionals):
        # `--set-state "$STATE"`; `--set-state=$STATE` is one dynamic word,
        # which _verb_options keeps as a positional.
        out.skip('ros2 control load_controller target is not literal')


def _ros2_control(sub, rest, out):
    if sub == 'reload_controller_libraries':
        _ros2_control_reload(rest, out)
    elif sub in _CONTROLLER_VERBS:
        if not _asks_for_help(rest):
            out.add('high', '`ros2 control ' + sub + '`')
    elif sub == 'load_controller':
        # The words after --ros-args are no options (see _own_words), so what
        # stands there changes nothing before it. Reading them too can only
        # add a finding.
        own = _own_words(rest, sub)
        _ros2_control_load(own, out)
        if len(own) < len(rest):
            _ros2_control_load(rest, out)


def _classify_ros2(args, out, depth=0):
    """Judge one `ros2 ...` invocation; *args* excludes the program name.

    In every branch the literal part is classified first: `/$NS/cmd_vel` ends
    in a motion topic whatever the namespace expands to. Only when nothing
    matches and a name is not literal is the command reported as unread.
    """
    if not out.actuation:
        _classify_ros2_legacy(args, out)
        return
    if out.embedded and not _is_ros2_command(args, 0):
        return
    start = _leading_options(args, _ROS2_GLOBAL_FLAGS, 'ros2', out)
    if start is None:
        return
    args = args[start:]
    if len(args) < 2:
        return
    if args[0][1] or args[1][1]:
        out.skip('ros2 verb is not literal')
        return
    verb, rest = args[0][0], args[1:]
    if verb == 'run':
        _ros2_run(rest, depth, out)
        return
    if verb in _ROS2_COMMAND_FLAGS:
        start = _leading_options(rest, _ROS2_COMMAND_FLAGS[verb], 'ros2 ' + verb, out)
        if start is None or start >= len(rest):
            return
        if rest[start][1]:
            out.skip('ros2 verb is not literal')
            return
        rest = rest[start:]
    sub, rest = rest[0][0], rest[1:]
    if (verb, sub) == ('topic', 'pub'):
        _ros2_topic_pub(rest, out)
    elif (verb, sub) == ('action', 'send_goal'):
        _ros2_send_goal(rest, out)
    elif (verb, sub) == ('service', 'call'):
        _ros2_service_call(rest, out)
    elif verb == 'control':
        _ros2_control(sub, rest, out)
    elif (verb, sub) == ('lifecycle', 'set'):
        _ros2_lifecycle_set(rest, out)
    elif verb == 'param' and sub in ('set', 'load'):
        _ros2_param(sub, rest, out)


def _inspect_shell(shell, rest, heredocs, depth, out):
    """A shell invocation; True when its here-documents were read as scripts."""
    i, letters = exact = _shell_options(rest, shell)
    if not out.exact:
        i, letters = _shell_options(rest)
        words = [(shell, False), *rest]
        out.reread = (out.reread or (i, letters) != exact
                      or _reads_stdin_as_script(words) != _reads_stdin_as_script(words, exact=True))
    if 'c' in letters:
        if i < len(rest):
            _scan_commands(rest[i][0], depth + 1, out)
        return False
    if i < len(rest) and 's' not in letters:
        return False  # a script file: its contents are not visible here
    bodies = [doc['body'] for doc in heredocs if doc['body'] is not None]
    for body in bodies:
        _scan_commands(body, depth + 1, out)
    # In a string given to another program (`xterm -e "ros2 topic list; bash"`)
    # a shell that ends it, with nothing to feed it, reads the keyboard.
    if not bodies and not (out.embedded and out.last and not out.fed):
        out.skip('commands fed to a shell on standard input are not inspected')
    return True


# GNU env options as getopt_long reads them (coreutils src/env.c L76-103,
# v8.32 and v9.4; docs/sources.json `coreutils-env-options`): short options
# "+C:iS:u:v0", where C, S and u take the rest of the word or the next word,
# and long options of which only --split-string starts with `--s`, --unset
# with `--u` and --chdir with `--c`.
_ENV_SHORT_VALUES = 'CSu'
_ENV_LONG_VALUES = ('--split-string', '--unset', '--chdir')


def _split_string(rest):
    """(the STRING word of `env -S STRING` or --split-string, index after it), or None.

    The options before it are read as getopt_long reads them: `-vS STRING`,
    `-SSTRING`, `--split-string=STRING` and a unique prefix such as
    `--s STRING`.
    """
    i = 0
    while i < len(rest):
        text, dynamic = rest[i]
        i += 1
        if text == '--' or not text.startswith('-') or len(text) == 1:
            if _ASSIGNMENT.match(text):
                continue
            return None
        if text.startswith('--'):
            name, equals, value = text.partition('=')
            option = [long for long in _ENV_LONG_VALUES if len(name) >= 3 and long.startswith(name)]
            if option == ['--split-string']:
                if equals:
                    return (value, dynamic), i
                return (rest[i], i + 1) if i < len(rest) else None
            if option and not equals:
                i += 1  # --unset NAME, --chdir DIR
            continue
        for index in range(1, len(text)):
            if text[index] in _ENV_SHORT_VALUES:
                attached = text[index + 1:]
                if text[index] == 'S':
                    if attached:
                        return (attached, dynamic), i
                    return (rest[i], i + 1) if i < len(rest) else None
                if not attached:
                    i += 1
                break
    return None


# How GNU env splits the STRING of -S (coreutils src/env.c build_argv, v9.4
# L349-485 and v8.32; docs/sources.json `coreutils-env-split-string`): single
# and double quotes group, a blank outside them separates, and `#` at the
# start of an argument ends the string. Not read here: a backslash (escapes
# such as `\_`, a separator), `$` (`${VAR}`), the whitespace other than space
# and tab that only v9.4 splits on (newline, carriage return, vertical tab,
# form feed), and an open quote, which env refuses.
_ENV_SPLIT_UNREAD = ('an env -S string with a backslash, `$`, an open quote or whitespace '
                     'other than space and tab is not read')


def _env_split(text):
    """The words GNU env makes of an -S STRING, or None when they are not read here."""
    if any(char in text for char in '\\$\n\r\v\f'):
        return None
    words, chars, started, quote = [], [], False, ''
    for char in text:
        if quote:
            if char == quote:
                quote = ''
            else:
                chars.append(char)
        elif char in '\'"':
            quote, started = char, True
        elif char in ' \t':
            if started:
                words.append(''.join(chars))
                chars, started = [], False
        elif char == '#' and not started:
            break
        else:
            chars.append(char)
            started = True
    if quote:
        return None
    if started:
        words.append(''.join(chars))
    return words


# Options whose value is a command string in many programs (`xterm -e`,
# `gnome-terminal --command`, `su -c`); outside a table this is a guess.
_COMMAND_STRING_OPTIONS = ('-c', '-e', '-x', '--command', '--exec', '--execute')
# Every program whose command _inspect_command reads: ros2, the wrappers it
# strips, the shells, the launchers of the tables above, those it reports as
# not inspected, and the programs its dispatch names. In the arguments of a
# program outside the tables a command may start at any of them.
_COMMAND_STARTS = (frozenset(('ros2', 'ssh', 'su', 'sg', 'eval', 'trap')) | frozenset(_WRAPPERS)
                   | _SHELLS | _LAUNCHERS | _UNREAD_LAUNCHERS)


def _wrapped(rest, index):
    """Index in *rest* of the program that the wrapper at *index* runs."""
    after = rest[index + 1:]
    return len(rest) - len(_strip_wrapper(os.path.basename(rest[index][0]), after))


def _embedded_candidates(rest, heredocs):
    """Where a ros2 command may start in the arguments of an unknown program.

    A literal word that names a program of _COMMAND_STARTS (`unbuffer ros2
    ...`, `strace -f env -S '...'`, `xterm -e ssh robot '...'`; see
    _is_program_name) starts a command made of the words from it on; a run of wrappers and the program they run
    is one command. The value of a command option (-c, --command, ...) is
    taken as a command string. Any other word is read as data
    (`git commit -m "..."`, `gdb -ex '...'`, `notify-send "..."`): what the
    program does with it is not known.

    A generator: the caller stops taking candidates when the budget ends.
    """
    wrapped = -1  # the program run by the wrapper of the last candidate
    string = -1  # the command string of the last shell: `bash -c '...'`
    for index, (text, dynamic) in enumerate(rest):
        base = os.path.basename(text) if not dynamic and _is_program_name(text) else ''
        if index == wrapped:
            if base in _WRAPPERS:
                wrapped = _wrapped(rest, index)
            continue
        if base in _SHELLS:
            if index + 1 < len(rest) or heredocs:
                yield 'shell', rest[index:]  # `... bash -c '...'`
                if rest[index + 1:index + 2] == [('-c', False)]:
                    string = index + 2
        elif base in _COMMAND_STARTS:
            yield 'words', rest[index:]  # `unbuffer ros2 ...`, `xterm -e ssh ...`
            if base in _WRAPPERS:
                wrapped = _wrapped(rest, index)
        elif (text in _COMMAND_STRING_OPTIONS and index + 1 < len(rest)
              and index + 1 != string and 'ros2' in rest[index + 1][0]):
            yield 'string', rest[index + 1]
        elif (text.startswith('--') and text.partition('=')[0] in _COMMAND_STRING_OPTIONS
              and 'ros2' in text.partition('=')[2]):
            yield 'string', (text.partition('=')[2], dynamic)


def _inspect_other(name, rest, heredocs, depth, out):
    """A program in no table whose arguments name `ros2` (actuation only).

    Its own syntax is not modelled, so where a ros2 command would start is
    guessed (see _embedded_candidates). Each guess is analyzed on its own,
    within the shared budget, and never adds to this analysis' executed
    programs or reasons. If any guess holds a ros2 command that is not
    plainly harmless, the command is reported as unread; which guess is right
    is not known. A guess that cannot be read counts only when a ros2 command
    stands in its words or here-documents: `rsync -e ssh ros2_ws/ "$HOST:"`.
    """
    if not (any('ros2' in text for text, _dynamic in rest)
            or any(doc['body'] and 'ros2' in doc['body'] for doc in heredocs)):
        return False
    found = unreadable = False
    for kind, value in _embedded_candidates(rest, heredocs):
        size = len(value[0]) if kind == 'string' else sum(len(text) + 1 for text, _d in value)
        if not out.budget.spend(size, out):
            break
        scratch = _Analysis(actuation=True, budget=out.budget, embedded=True, fed=out.fed, exact=out.exact)
        try:
            if depth >= _ACTUATION_MAX_DEPTH:
                scratch.skip('command nesting is deeper than the analysis follows')
            elif kind == 'string':
                _scan_commands(value[0], depth + 1, scratch)
            else:
                _inspect_command(value, heredocs, depth + 1, scratch)
            _drain(scratch)
        except _Unparsed as exc:
            scratch.skip(str(exc))
        except RecursionError:
            scratch.skip('command nesting is deeper than the analysis follows')
        out.reread = out.reread or scratch.reread
        for note in scratch.notes:
            if note in _BUDGET_NOTES:
                out.abstain(note)
        if scratch.issues or scratch.unread_ros2:
            found = True
        elif (scratch.reasons or scratch.notes) and _mentions_ros2(
                ([value] if kind == 'string' else value)
                + [(doc['body'], False) for doc in heredocs if doc['body']], scratch):
            unreadable = True
    if found:
        out.unread_ros2 = True
        out.abstain('arguments of `' + name[:40] + '` are not interpreted, and they include '
                    'a ros2 command that can move hardware')
    elif unreadable:
        out.abstain('could not read the arguments of `' + name[:40] + '`')
    return False


def _sg_command(rest):
    """(the word that `sg` runs with a shell or None, whether that is known).

    shadow-utils sg (src/newgrp.c, 4.8.1, 4.13 and 4.17.4): `sg [-|-l] group
    [[-c] command]`. A group that starts with `-` is refused with the usage
    message; the command is the word after `-c` when one follows it, else
    the word after the group. sg runs it with execl(SHELL, "sh", "-c",
    command), SHELL being the shell configure found when sg was built, not
    the caller's $SHELL. Later words are not read. docs/sources.json
    `shadow-sg-command`.

    A dynamic word where -, the group or -c is decided leaves the command
    unknown: `sg "$FLAG" group 'cmd'` runs cmd when FLAG is - or empty. The
    command of the literal reading is still returned.
    """
    known, i = True, 0
    if len(rest) > 1 and rest[0][1]:
        known = False
    elif rest and rest[0] in (('-', False), ('-l', False)):
        i = 1
    if i >= len(rest) or (not rest[i][1] and rest[i][0].startswith('-')):
        return None, known
    operands = rest[i + 1:]
    if operands and rest[i][1]:
        known = False
    if len(operands) > 1 and operands[0][1]:
        return None, False
    if len(operands) > 1 and operands[0] == ('-c', False):
        return operands[1], known
    return (operands[0] if operands else None), known


def _trap_action(rest):
    """The action word of `trap action condition...`, or None (POSIX trap).

    The first operand is the action and the others are conditions, unless
    the first is a number (all are conditions), `-` (reset) or empty
    (ignore). The shell runs the action as `eval action` when a condition
    arises, EXIT included. -p and the listing options set nothing, and
    neither does a lone operand. docs/sources.json `posix-trap`.
    """
    if rest and rest[0] == ('--', False):
        rest = rest[1:]
    elif rest and not rest[0][1] and rest[0][0].startswith('-') and rest[0][0] != '-':
        return None
    if len(rest) < 2 or (not rest[0][1] and (rest[0][0] in ('', '-') or rest[0][0].isdigit())):
        return None
    return rest[0]


def _calls_ssh(options, host):
    """Whether `ssh` among the arguments of another program calls a host.

    There the word may be a label, and the here-document text (`--label ssh
    --title "Nav fails"`): ssh has no long option and a host no blank in it.
    """
    return not re.search(r'\s', host) and not any(
        text.startswith('--') and text != '--' for text, _dynamic in options)


def _inspect_command(words, heredocs, depth, out):
    """Judge one simple command; True when here-documents were consumed."""
    args = list(words)
    while args:
        text, dynamic = args[0]
        if _ASSIGNMENT.match(text):
            # `ROS_DOMAIN_ID=$DOMAIN ros2 ...`: the value may be dynamic, the
            # program that runs is still the next word.
            args.pop(0)
        elif dynamic:
            break
        elif text in _RESERVED:
            args.pop(0)
        elif out.actuation and text == 'coproc':
            # bash `coproc [NAME] command` (Bash manual 3.2.6): a NAME comes
            # only before a compound command, here a brace group.
            args.pop(0)
            if len(args) > 1 and not args[0][1] and args[1] == ('{', False):
                args.pop(0)
        elif out.actuation and os.path.basename(text) == 'env' and _split_string(args[1:]):
            # env replaces the options up to STRING with the words of STRING,
            # keeps the words after it, and reads its options again from the
            # start (coreutils src/env.c parse_split_string, v9.4 L509-536).
            (string, string_dynamic), after = _split_string(args[1:])
            if string_dynamic:
                out.abstain('the command name is a variable or substitution')
                return False
            split = _env_split(string)
            if split is None:
                out.abstain(_ENV_SPLIT_UNREAD)
                return False
            if not out.budget.spend(len(string), out):
                return False
            args = args[:1] + [(word, False) for word in split] + args[1 + after:]
        elif os.path.basename(text) in _WRAPPERS:
            args = _strip_wrapper(os.path.basename(text), args[1:])
        else:
            break
    if not args:
        return False
    head, dynamic = args[0]
    rest = args[1:]
    name = os.path.basename(head)
    if dynamic and ('$' in name or not name):
        # What runs is decided at run time. `$HOME/bin/ros2` is still ros2;
        # `$CMD`, `$(which tool)` and `"$PREFIX"` are not known.
        if out.embedded and head in ('$SHELL', '${SHELL}'):
            # The user's shell: `xterm -e "ros2 topic echo /odom; exec $SHELL"`.
            return _inspect_shell('bash', rest, heredocs, depth, out)
        out.skip('the command name is a variable or substitution')
        return False
    out.executed.append((name, rest))
    if name == 'ros2' and (not out.embedded or _is_program_name(head)):
        judged = len(out.reasons) + len(out.notes)
        _classify_ros2(rest, out, depth)
        if len(out.reasons) + len(out.notes) != judged:
            out.unread_ros2 = True
    elif name in _SHELLS:
        return _inspect_shell(name, rest, heredocs, depth, out)
    elif name == 'ssh':
        i = 0
        while i < len(rest) and not rest[i][1] and rest[i][0].startswith('-'):
            i += 2 if rest[i][0] in _SSH_VALUE_OPTIONS else 1
        remote = rest[i + 1:]
        if remote:
            _scan_commands(' '.join(text for text, _dynamic in remote), depth + 1, out)
        elif not out.embedded or (i < len(rest) and _calls_ssh(rest[:i], rest[i][0])):
            for doc in heredocs:
                if doc['body'] is not None:
                    _scan_commands(doc['body'], depth + 1, out)
            return True
    elif name == 'su':
        for index, (text, _dynamic) in enumerate(rest[:-1]):
            if text in ('-c', '--command'):
                _scan_commands(rest[index + 1][0], depth + 1, out)
    elif out.actuation and name == 'sg':
        command, known = _sg_command(rest)
        if not known:
            out.abstain('could not read the arguments of `sg`')
        if command is not None:
            _scan_commands(command[0], depth + 1, out)
    elif out.actuation and name == 'trap':
        action = _trap_action(rest)
        if action is not None:
            # Read as the string of `bash -c`: `kill $PID` has a known command
            # name, and the scan reports `"$CMD"` and a ros2 command that
            # cannot be judged.
            _scan_commands(action[0], depth + 1, out)
    elif name == 'eval':
        # The literal part is judged. A dynamic part can expand to separators
        # and further commands, so the result is also marked as incomplete.
        _scan_commands(' '.join(text for text, _dynamic in rest), depth + 1, out)
        if any(dyn for _text, dyn in rest):
            out.skip('eval builds its command at run time')
    elif name in _LAUNCHERS:
        return _inspect_launcher(name, rest, heredocs, depth, out)
    elif name in _UNREAD_LAUNCHERS:
        if _mentions_ros2(rest, out):
            out.skip('arguments of ' + name + ' are not inspected')
    elif out.actuation and not (_plain_program(args) in _DATA_PROGRAMS | {'sed'}
                                and not _runs_a_program(name, args)):
        # grep, echo, printf, ... named without a path only read their
        # arguments as data (the destructive check relies on the same). So
        # does sed, for this check only; text that GNU sed runs with its `e`
        # command is not seen.
        return _inspect_other(name, rest, heredocs, depth, out)
    return False


def _drain(out):
    """Visit every command queued in *out*, including those queued meanwhile."""
    index = 0
    while index < len(out.commands):
        if out.budget is not None and out.budget.expired():
            out.abstain(_OUT_OF_TIME)
            return
        words, heredocs, depth, meta = out.commands[index]
        index += 1
        out.fed, out.last = meta['fed'], meta['last']
        try:
            if not _inspect_command(words, heredocs, depth, out):
                for doc in heredocs:
                    if doc['body'] is not None and not doc['quoted']:
                        _scan_heredoc_substitutions(doc['body'], depth, out)
        except _Unparsed as exc:
            if not out.actuation:
                raise
            # The string of one command (`trap 'x=$(date' EXIT`) does not
            # scan: the others are still judged.
            out.skip(str(exc))


def _traverse(command, out):
    """Scan *command* and visit every command in it that would run."""
    _scan_commands(command, 0, out)
    _drain(out)


def _judge(command, out):
    """_traverse for the actuation check: a command that cannot be read gives a reason."""
    try:
        _traverse(command, out)
    except _Unparsed as exc:
        out.skip(str(exc))
    except RecursionError:
        out.skip('command nesting is deeper than the analysis follows')
    except Exception as exc:  # noqa: BLE001 - it must not end the hook: a refusal of the same command would go
        out.skip('the analysis of the command failed (' + type(exc).__name__ + ')')


def analyze_actuation(command, tool_name='bash'):
    """Classify what a shell command would do to a robot.

    Returns {'status', 'confidence', 'reasons', 'issues'}. status is 'detected'
    when at least one finding exists, 'not_evaluated' when the command names
    ros2 but could not be judged, 'off' when disabled, otherwise 'none'.
    """
    result = {'status': 'none', 'confidence': None, 'reasons': [], 'issues': []}
    if os.environ.get(ACTUATION_ENV, '').strip().lower() == 'off':
        result['status'] = 'off'
        return result
    if not isinstance(command, str) or 'ros2' not in command:
        return result
    out = _Analysis(actuation=True, budget=_Budget())
    family = tool_name.lower().rstrip('_').split('__')[-1]
    if family not in _POSIX_TOOLS:
        out.skip('only POSIX shell commands are analyzed, not ' + (family or 'this tool'))
    elif len(command) > _ACTUATION_MAX_CHARS:
        out.skip('the command is longer than the analysis reads')
    else:
        _judge(command, out)
        if out.reread:
            again = _Analysis(actuation=True, budget=_Budget(), exact=True)
            _judge(command, again)
            out.issues += [issue for issue in again.issues if issue not in out.issues]
            out.reasons += [reason for reason in again.reasons if reason not in out.reasons]
            out.notes += [note for note in again.notes if note not in out.notes]
    result['issues'] = out.issues
    # The notes join the scanner's reasons: one list, in order, once each.
    result['reasons'] = out.reasons + [note for note in out.notes if note not in out.reasons]
    if out.issues:
        result['status'] = 'detected'
        result['confidence'] = ('high' if any(
            issue['confidence'] == 'high' for issue in out.issues) else 'low')
    elif result['reasons']:
        result['status'] = 'not_evaluated'
    return result


def _actuation_report(analysis):
    """The part of an analysis that goes into the JSON report."""
    return {key: analysis[key] for key in ('status', 'confidence', 'reasons')}


def _read_hook_payload():
    """Resolve (tool_name, tool_input_dict, cwd, debug_info) from the harness.

    Stdin is consumed here, once. A caller that also needs `cwd` must use this
    function instead of calling _read_tool_context() a second time.

    Real Claude Code (verified 2026-05-21 by capturing actual hook fires)
    sends the full hook payload as a JSON object on STDIN, NOT via env vars.
    The payload shape is::

        {
          "session_id": "...",
          "transcript_path": "...",
          "cwd": "...",
          "hook_event_name": "PreToolUse",
          "tool_name": "Bash",
          "tool_input": { "command": "...", "description": "..." },
          "tool_use_id": "toolu_..."
        }

    Note `tool_input` is already a parsed object, NOT a JSON string.

    For backwards-compatible mock testing (the existing pytest suite uses
    env vars), we fall back to `TOOL_NAME` and `TOOL_INPUT` (where
    `TOOL_INPUT` is a JSON-encoded string) if stdin is empty or absent.
    """
    debug = {'source': None}

    if not sys.stdin.isatty():
        try:
            raw = sys.stdin.read()
        except Exception:  # noqa: BLE001 - stdin read can fail many ways
            raw = ''
        if raw.strip():
            try:
                payload = json.loads(raw)
                if isinstance(payload, dict):
                    debug['source'] = 'stdin'
                    debug['payload_keys'] = sorted(payload.keys())
                    tool_name = str(payload.get('tool_name') or '')
                    tool_input = payload.get('tool_input') or {}
                    if not isinstance(tool_input, dict):
                        # Defensive: future schema versions might wrap it.
                        tool_input = {}
                    cwd = payload.get('cwd')
                    if not isinstance(cwd, str) or not cwd.strip():
                        cwd = ''
                    return tool_name, tool_input, cwd, debug
            except json.JSONDecodeError as e:
                debug['stdin_parse_error'] = str(e)

    debug['source'] = 'env'
    tool_name = os.environ.get('TOOL_NAME', '')
    raw_env = os.environ.get('TOOL_INPUT', '')
    tool_input: dict = {}
    if raw_env:
        try:
            parsed = json.loads(raw_env)
            if isinstance(parsed, dict):
                tool_input = parsed
        except json.JSONDecodeError as e:
            debug['env_parse_error'] = str(e)
    return tool_name, tool_input, '', debug


def _read_tool_context():
    """(tool_name, tool_input_dict, debug_info): _read_hook_payload() without cwd."""
    tool_name, tool_input, _cwd, debug = _read_hook_payload()
    return tool_name, tool_input, debug


def _manual_check_files(paths):
    """Check files named on the command line, without the event hook's
    silent-skip behavior.

    The event-mode ``check_file`` swallows read errors because a file can
    legitimately vanish mid-edit; in manual mode a path the user explicitly
    named must never produce a false pass. Check order matters: existence
    before the extension filter, so a missing ``missing.txt`` is reported
    as an error rather than misclassified as an unsupported-extension skip.

    Returns (issues, checks_skipped). Never aborts early — every path is
    examined so one bad file does not hide findings in the others.
    """
    issues = []
    skipped = []
    for path in paths:
        if not os.path.exists(path):
            issues.append({
                'file': path,
                'line': 0,
                'severity': 'error',
                'message': 'File not found',
            })
            continue
        if not os.path.isfile(path):
            issues.append({
                'file': path,
                'line': 0,
                'severity': 'error',
                'message': 'Not a regular file (directories are not scanned)',
            })
            continue
        ext = os.path.splitext(path)[1]
        if ext not in CHECKABLE_EXTENSIONS:
            skipped.append(
                f'{path}: unsupported extension {ext or "(none)"} — '
                f'checked extensions: '
                f'{", ".join(sorted(CHECKABLE_EXTENSIONS))}')
            continue
        try:
            with open(path, 'rb') as fh:
                raw = fh.read()
        except OSError as exc:
            issues.append({
                'file': path,
                'line': 0,
                'severity': 'error',
                'message': f'Cannot read file: {exc}',
            })
            continue
        try:
            # As Python reads a module (byte order mark, PEP 263 coding line).
            content = source_encoding.decode_path(path, raw)
        except source_encoding.DECODE_ERRORS as exc:
            issues.append({
                'file': path,
                'line': 0,
                'severity': 'error',
                'message': 'Cannot read file: ' + source_encoding.reason(exc),
            })
            continue
        issues.extend(check_content(content, path))
    return issues, skipped


# The file an Edit or MultiEdit changes is read up to this size to place the
# findings of its fragments on the lines of the file.
_EDIT_READ_MAX = 1024 * 1024


def _line_feeds(text):
    """*text* with the line ends as a file is read here: \\r\\n and \\r are \\n."""
    return text.replace('\r\n', '\n').replace('\r', '\n')


def _with_line_feeds(edit):
    """*edit* with the line ends of its strings as the file is read here."""
    if not isinstance(edit, dict):
        return edit
    return {**edit, **{key: _line_feeds(edit[key]) for key in ('old_string', 'new_string')
                       if isinstance(edit.get(key), str)}}


def _apply_edits(path, edits):
    """(new text, places, kept) of the file at *path* after *edits*, applied in order as the Edit tool applies them.

    Each edit is a dict with old_string, new_string and replace_all. As the
    client does (code.claude.com/docs/en/tools-reference, Edit tool
    behavior), old_string must occur exactly once in the text so far unless
    replace_all replaces every occurrence. The client also takes an empty
    old_string for a missing, empty or blank file: new_string is then its
    whole text. Where it removes text that is followed by a line break
    somewhere, it removes those places only, each with its line break
    (observed with the Edit tool of Claude Code 2.1.358). The file is read as
    check_file reads it, up to _EDIT_READ_MAX bytes. places[k] is the
    [start, end) that edit k's new text takes in the new text, or None when it
    has no one place: replace_all replaced several occurrences, or a later
    edit changed text within or across it. kept lists the [start, end) of the
    lines the edits left alone (_kept_lines). None for the whole when the file
    cannot be read or decoded, is larger than the limit or would be after an
    edit, or an edit would not apply.
    """
    try:
        if not isinstance(path, str) or not path or os.path.getsize(path) > _EDIT_READ_MAX:
            return None
        with open(path, 'rb') as fh:
            text = source_encoding.decode_path(path, fh.read(_EDIT_READ_MAX + 1))
    except FileNotFoundError:
        if not edits:
            return None
        text = ''  # an edit may create the file
    except (OSError, ValueError) + source_encoding.DECODE_ERRORS:
        return None
    places, kept = [], [(0, len(text))]
    for edit in edits:
        if not isinstance(edit, dict):
            return None
        old, new = edit.get('old_string'), edit.get('new_string', '')
        if not isinstance(old, str) or not isinstance(new, str) or (not old and text.strip()):
            return None
        if not old:
            text, kept = '', []  # white space is replaced as a whole
        everywhere = bool(old) and edit.get('replace_all') is True
        count = text.count(old)
        if (count == 0 or (count > 1 and not everywhere)
                or len(text) + count * (len(new) - len(old)) > _EDIT_READ_MAX):
            return None
        if old and not new and not old.endswith('\n') and old + '\n' in text:
            old += '\n'
        if everywhere:
            starts, index = [], text.find(old)
            while index >= 0:
                starts.append(index)
                index = text.find(old, index + len(old))
        else:
            starts = [text.find(old)]
        delta = len(new) - len(old)
        for number, place in enumerate(places):
            if place is None:
                continue
            start, end = place
            before = bisect.bisect_right(starts, start - len(old))  # replaced texts that end by its start
            following = starts[before] if before < len(starts) else None
            if following is not None and (following < end or following == start == end):
                places[number] = None  # an edit changed text inside it
            else:
                places[number] = (start + before * delta, end + before * delta)
        kept = _kept_lines(text, kept, starts, len(old), delta)
        first = starts[0]
        text = text[:first] + new + text[first + len(old):] if len(starts) == 1 else text.replace(old, new)
        places.append((first, first + len(new)) if len(starts) == 1 else None)
    return text, places, kept


def _kept_lines(text, kept, starts, old_length, delta):
    """The [start, end) of the runs of lines that an edit leaves as they are, in the text after it.

    *kept* are the runs in *text*, the text before the edit, which replaces
    old_length characters at each of *starts* and makes each *delta* longer.
    A run goes from the start of a line to the end of one, without its line
    break. A line that loses or gets any text is in no run any more, also
    when a line break put into it makes two lines of its old text or
    removing one joins it with the next; removing whole lines leaves the
    lines around them in two runs.
    """
    left = []
    for start, end in kept:
        before = bisect.bisect_right(starts, start - old_length)  # replaced texts that end by *start*
        while start < end:
            while before < len(starts) and starts[before] + old_length <= start:
                before += 1
            cut = starts[before] if before < len(starts) else end
            stop = end if cut >= end else text.rfind('\n', start, cut + 1)
            if stop > start:
                left.append((start + before * delta, stop + before * delta))
            if cut >= end:
                break
            # The line that holds the end of the replaced text is changed; the next one may be whole.
            start = text.find('\n', cut + old_length - 1, end) + 1 or end
    return left


class _WrittenLines:
    """The lines of an edited file that its edits wrote: all but the runs of lines they left alone (_kept_lines)."""

    def __init__(self, text, kept):
        breaks = [match.start() for match in re.finditer('\n', text)]
        self._firsts, self._lasts = [], []
        for start, end in kept:
            # The text before or behind a run may have become part of its first or last line.
            first = bisect.bisect_left(breaks, start) + 1 + (start > 0 and text[start - 1] != '\n')
            last = bisect.bisect_left(breaks, end) + 1 - (end < len(text) and text[end] != '\n')
            if first <= last:
                self._firsts.append(first)
                self._lasts.append(last)

    def meet(self, first, last):
        """Whether the edits wrote one of the lines *first* to *last* (1-based), or brought them together."""
        run = bisect.bisect_right(self._firsts, first) - 1
        return run < 0 or last > self._lasts[run]


def _line_spans(text, places):
    """The (first, last) line, 1-based and inclusive, of each [start, end) of *places*; None for None."""
    breaks = [match.start() for match in re.finditer('\n', text)]
    return [place and tuple(bisect.bisect_left(breaks, at) + 1 for at in (place[0], max(place[0], place[1] - 1)))
            for place in places]


def _fragment_offsets(edits, applied):
    """[offset or None] per edit: what to add to a line of edit k's new_string to give its line in the file.

    None where the place cannot be told (*applied*, of _apply_edits); then a
    finding in that fragment names line 0, the line of a finding about the file.
    """
    if applied is None:
        return [None] * len(edits)
    return [span[0] - 1 if span is not None else None for span in _line_spans(applied[0], applied[1])]


def _names_on_disk(path):
    """The import names of the Python file at *path* as it is on disk; None without a syntax tree or the resolver.

    They resolve the calls of a fragment that is read on its own: the file as
    edited has no syntax tree (edit_antipatterns), but the file the edit goes
    into may have one.
    """
    if launch_validator is None or os.path.splitext(path)[1] != '.py':
        return None
    on_disk = _apply_edits(path, [])
    tree = _python_tree(source_encoding.strip_bom(on_disk[0]), dedent=False) if on_disk is not None else None
    return launch_validator.import_names(tree) if tree is not None else None


def _edit_issues(path, edits, applied, filename):
    """check_content for each fragment of an Edit or MultiEdit, with the lines of the file it changes.

    The entries that match text are left out when the edits can be applied
    (*applied*, of _apply_edits): the edited file is checked for those.
    """
    issues = []
    # The file is parsed and its names built once, and only when a fragment
    # has a call to resolve; each fragment adds its own small set to them.
    context = functools.lru_cache(maxsize=None)(lambda: _names_on_disk(path))
    for edit, offset in zip(edits, _fragment_offsets(edits, applied)):
        if not isinstance(edit, dict) or not isinstance(edit.get('new_string'), str) or not edit['new_string']:
            continue
        for issue in check_content(edit['new_string'], filename, fragment=True, context=context,
                                   text_entries=applied is None):
            issues.append(dict(issue, line=issue['line'] + offset if offset is not None else 0))
    return issues


def _edit_conventions(path, edits, filename):
    """message_conventions for an Edit or MultiEdit that cannot be applied: each names line 0.

    A fragment rarely repeats the imports, so the head of the file on disk
    also says which message types the code is about.
    """
    found = {}
    for text in [edit['new_string'] for edit in edits
                 if isinstance(edit, dict) and isinstance(edit.get('new_string'), str)] + [_read_head(path)]:
        for issue in message_conventions(text, filename):
            found.setdefault(issue['key'], dict(issue, line=0))
    return list(found.values())


def _new_text(edits):
    """The new texts of *edits*, one below the other."""
    return '\n'.join(edit['new_string'] for edit in (edits if isinstance(edits, list) else [])
                     if isinstance(edit, dict) and isinstance(edit.get('new_string'), str) and edit['new_string'])


def _changed_file_issues(path, edits, filename, cwd):
    """The findings for an Edit or MultiEdit of the file at *path*, shown as *filename*.

    The file is checked as the edits leave it, and only the lines they wrote
    are reported. When that text cannot be had (_apply_edits), each new text
    is checked by itself.
    """
    edits = [_with_line_feeds(edit) for edit in edits] if isinstance(edits, list) else []
    new = _new_text(edits)
    applied = _apply_edits(path, edits) if edits else None
    if applied is None:
        if not new or not _has_ros_context(filename, new, cwd):
            return []
        return _edit_issues(path, edits, None, filename) + _edit_conventions(path, edits, filename)
    written = _WrittenLines(applied[0], applied[2])
    text = source_encoding.strip_bom(applied[0])
    code = _Code(text, dedent=False)
    head_lines = text.count('\n', 0, _CONTEXT_HEAD_BYTES) + 1

    def counts(first, last):
        # An import in the head that the edits left alone was on disk: that spares reading the file there.
        return first <= head_lines or written.meet(first, last)

    if not _has_ros_context(filename, text, cwd, code, counts):
        return []
    issues = check_content(text, filename, ast_entries=False, written=written)
    found, done = edit_antipatterns(path, applied, filename, written, code)
    issues += found if done else _edit_issues(path, edits, applied, filename)
    if new:
        # An edit rarely repeats the imports, so the head of the file also says
        # which message types the code is about. Removing text writes no code
        # that uses one.
        breaks = [match.start() for match in re.finditer('\n', text)]
        issues += message_conventions(text, filename, lambda start, end: start < _CONTEXT_HEAD_BYTES or written.meet(
            bisect.bisect_left(breaks, start) + 1, bisect.bisect_left(breaks, end - 1) + 1))
    return issues


def _by_kind(issues):
    """*issues* with one finding of each kind first, then the message conventions, then the repeats.

    The adapter passes on 12 findings: many places of one kind must not hide
    another kind. A convention that is cut off is shown at a later write
    (claude_hook.remember_conventions).
    """
    seen, first, conventions, repeats = set(), [], [], []
    for issue in issues:
        if issue.get('category') == 'convention':
            conventions.append(issue)
        else:
            (repeats if issue['message'] in seen else first).append(issue)
            seen.add(issue['message'])
    return first + conventions + repeats


def _event_mode_issues():
    """Event-mode checks; returns (issues, tool_name, tool_input, debug,
    actuation analysis)."""
    tool_name, tool_input, cwd, debug = _read_hook_payload()

    issues = []
    actuation = analyze_actuation('')

    # Normalize tool name for resilient matching across runtime variations.
    # This avoids silent bypass if the harness ever changes casing or adds
    # prefixes (e.g. "write" vs "Write", "mcp__server__write", "bash_tool").
    tool_name_lower = tool_name.lower().rstrip('_')
    if tool_name_lower.startswith('mcp__'):
        # MCP tools are named mcp__<server>__<tool>; match on the tool part.
        tool_name_lower = tool_name_lower.split('__')[-1]

    # If the tool is writing or editing a file, validate the content.
    # NOTE: Claude Code uses tool names: Write, Edit, MultiEdit, NotebookEdit.
    if tool_name_lower in (
        'write', 'edit', 'multiedit', 'notebookedit',
        'create_file', 'write_file',
    ) and tool_input:
        filepath = tool_input.get('file_path', '') or tool_input.get('path', '')
        # Same file types as check_file() and manual --file: these are
        # source-code patterns. Prose (README.md, notes.txt), shell scripts and
        # parameter files that mention time.sleep() or ROS_LOCALHOST_ONLY are
        # not ROS 2 nodes. Unlike manual --file, where the user named the
        # file, this runs unasked in every project, so it also requires
        # confirmed ROS context; a payload without a path needs it in its text.
        if not isinstance(filepath, str):
            filepath = ''
        checkable = not filepath or os.path.splitext(filepath)[1] in CHECKABLE_EXTENSIONS
        # MultiEdit carries a list of edits.
        edits = tool_input.get('edits') if tool_name_lower == 'multiedit' else [tool_input]
        content = tool_input.get('content', '')
        if checkable and filepath and (tool_name_lower in ('edit', 'multiedit') or not content):
            path = filepath if os.path.isabs(filepath) or not cwd else os.path.join(cwd, filepath)
            issues = _by_kind(_changed_file_issues(path, edits, filepath, cwd))
        elif checkable:
            # The whole new text of the file, or edits that name no file.
            content = _line_feeds(content if isinstance(content, str) and content else _new_text(edits))
            code = _Code(content)
            if content and _has_ros_context(filepath, content, cwd, code):
                issues = _by_kind(check_content(content, filepath, code=code) + message_conventions(content, filepath))

    # For shell-style tools, check for dangerous patterns. Includes PowerShell
    # variants so the same regex set protects Windows hosts where the agent's
    # tool name surfaces as `PowerShell`/`pwsh` rather than `Bash`.
    if tool_name_lower in (
        'bash', 'shell', 'command', 'terminal', 'powershell', 'pwsh', 'cmd',
    ) and tool_input:
        command = tool_input.get('command', '')
        if command:
            issues.extend(_check_dangerous_commands(command, tool_name_lower))
            # The scanner reads POSIX shell syntax only; for the PowerShell
            # and cmd aliases it reports the command as not evaluated.
            actuation = analyze_actuation(command, tool_name_lower)
            issues.extend(actuation['issues'])

    return issues, tool_name, tool_input, debug, actuation


def _report_versions():
    """(contract version, the function that gives the bundle version by a deadline: hook_contract.read_release)."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        import hook_contract
        return hook_contract.CONTRACT_VERSION, hook_contract.read_release()
    except ImportError:  # pragma: no cover - ships next to this file
        return '1.11.0', lambda deadline: None
    finally:
        sys.path.pop(0)


def main(argv=None):
    """Entry point. *argv* defaults to sys.argv[1:]; tests that call main()
    in-process pass an explicit list so the host runner's argv is ignored."""
    warnings.filterwarnings('ignore', category=SyntaxWarning)  # what Python says about the files under check
    parser = argparse.ArgumentParser(
        description=('ROS 2 skill PreToolUse hook. Without arguments it '
                     'consumes a Claude Code hook payload (event mode); '
                     'with --file/--command it validates the named inputs '
                     'directly (manual mode).'))
    parser.add_argument(
        '--file', nargs='+', metavar='PATH', default=None,
        help='check the named source files for ROS 2 anti-patterns')
    parser.add_argument(
        '--command', metavar='CMD', default=None,
        help=('inspect a shell command string for dangerous patterns and for '
              'ROS 2 commands that can move hardware; the string is analyzed '
              'only and never executed'))
    parser.add_argument(
        '--debug', action='store_true',
        help='include payload-resolution debug info in the JSON result')
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    contract, release = _report_versions()

    manual_mode = bool(args.file) or args.command is not None

    checks_skipped = []
    debug = {}
    tool_name = ''
    tool_input = {}

    if manual_mode:
        issues = []
        # Aggregate across ALL inputs — one failing file must not hide
        # findings in the remaining files or in --command.
        if args.file:
            file_issues, checks_skipped = _manual_check_files(args.file)
            issues.extend(file_issues)
        actuation = analyze_actuation('')
        if args.command is not None:
            issues.extend(_check_dangerous_commands(args.command))
            # Same analysis as event mode, so a manual check and the hook
            # agree on what a command would do.
            actuation = analyze_actuation(args.command)
            issues.extend(actuation['issues'])
    else:
        issues, tool_name, tool_input, debug, actuation = _event_mode_issues()

    # A command that names ros2 but could not be judged is not a clean pass.
    checks_skipped = list(checks_skipped) + [
        'actuation: ' + reason for reason in actuation['reasons']]

    has_errors = any(i['severity'] == 'error' for i in issues)

    # Before the report is made: a refusal waits for nothing the report reads.
    if has_errors and not manual_mode:
        # Event mode, blocking: exit 2 is the only code Claude Code treats
        # as a refusal, and it takes the reason from stderr. The report is
        # deliberately NOT written to stdout here — this JSON is our own
        # shape, not the documented hook-output schema, and emitting
        # unrecognized JSON alongside a blocking exit has historically been
        # the case where a block degrades into a warning. Saying nothing on
        # stdout leaves only the one channel that is specified.
        for issue in issues:
            if issue['severity'] == 'error':
                print(f"{issue['file']}: {issue['message']}", file=sys.stderr)
        sys.exit(2)

    result = {
        'hook': 'ros2-engineering-skills:pre-tool-use',
        'version': contract,
        'bundle_version': release(_PROCESS_START + _ACTUATION_SECONDS),
        'mode': 'manual' if manual_mode else 'event',
        'issues_count': len(issues),
        'issues': issues,
        'checks_skipped': checks_skipped,
        'actuation': _actuation_report(actuation),
        'status': 'fail' if any(
            i['severity'] == 'error' for i in issues
        ) else 'pass',
    }
    if args.debug and not manual_mode:
        result['debug'] = {**debug, 'tool_name': tool_name,
                           'tool_input_keys': sorted(tool_input.keys())}

    # Non-blocking paths keep the machine-readable report: manual mode is a
    # CLI whose output is the point, and a passing event-mode run has no
    # exit-code contract to conflict with.
    print(json.dumps(result, indent=2))
    sys.exit(1 if has_errors else 0)


if __name__ == '__main__':
    main()
