#!/usr/bin/env python3
"""What the three hook reports share: the contract version and the bundle version.

`version` in a hook report is the version of the report contract. It changes
only when the report changes. `bundle_version` is the release of this skill
that produced the report, read from SKILL.md, so a report says which installed
copy wrote it. Neither read can make a hook fail: a value that cannot be read
is None.

The workspace report also says, in `checks_skipped`, when it does not cover
the whole workspace. PARTIAL_NOTES are the words of those notes, so that the
adapter can tell a partial report from a whole one without a new field.
"""

import hashlib
import json
import os
import re
import threading
import time
import unicodedata
import xml.etree.ElementTree as ElementTree
from pathlib import Path

CONTRACT_VERSION = '1.10.0'
# Claude Code tools whose PreToolUse calls the hook must see: the shell tools
# Bash and PowerShell (tools-reference: "Match `Bash|PowerShell` in hooks
# that inspect shell commands"; PowerShell is on by default on Windows for
# claude.ai and Console accounts and opt-in on Linux, macOS and WSL) and the
# file tools whose content is checked. MultiEdit, pwsh and cmd in
# hooks/hooks.json are compatibility aliases, not required.
# docs/sources.json `claude-tools-reference`, `claude-hooks-matcher`.
PRE_TOOL_USE_TOOLS = ('Bash', 'Edit', 'Write', 'NotebookEdit', 'PowerShell')
# A note in checks_skipped that contains one of these says the result is partial.
PARTIAL_NOTES = ('time limit reached', 'more than ', 'could not be read or parsed',
                 'further findings are not listed')
_SEMVER = re.compile(r'\d+\.\d+\.\d+')
_FRONTMATTER = re.compile(r'\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)', re.S)
_METADATA_VERSION = re.compile(
    r'^metadata:[ \t]*\r?\n(?:[ \t]+.*\r?\n)*?[ \t]+version:[ \t]*["\']?([^"\'\s#]+)["\']?[ \t]*(?:#.*)?$', re.M)


def bundle_version(root=None):
    """The release in SKILL.md metadata, else in .claude-plugin/plugin.json, else None.

    *root* is the skill directory, by default the one this file is in. PyYAML
    is not needed: the hooks run without it.
    """
    root = Path(root) if root is not None else Path(__file__).resolve().parents[1]
    try:
        with open(root / 'SKILL.md', encoding='utf-8') as handle:
            text = handle.read(64 * 1024)
        block = _FRONTMATTER.match(text)
        found = _METADATA_VERSION.search(block.group(1) + '\n') if block else None
        if found and _SEMVER.fullmatch(found.group(1)):
            return found.group(1)
    except (OSError, UnicodeDecodeError, ValueError):
        pass
    try:
        value = json.loads((root / '.claude-plugin' / 'plugin.json').read_text(encoding='utf-8'))['version']
        if isinstance(value, str) and _SEMVER.fullmatch(value):
            return value
    except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError):
        pass
    return None


def beside(work, name):
    """*work* started on a thread of its own, which is left to itself when a slow disk keeps it past the deadline."""
    thread = threading.Thread(target=work, name=name, daemon=True)
    thread.start()
    return thread


def read_release():
    """Starts to read bundle_version() beside the caller's work; returns the function that gives it.

    That function takes a time.monotonic() deadline and waits no longer: a
    SKILL.md on a slow disk costs a report its bundle version (None), never
    its findings.
    """
    found = []
    try:
        thread = beside(lambda: found.append(bundle_version()), 'skill release')
    except RuntimeError:  # the system allows no further thread
        return lambda deadline: None

    def release(deadline):
        thread.join(max(deadline - time.monotonic(), 0.0))
        return found[0] if found else None
    return release


# A directory of one of these names holds code a workspace takes from
# elsewhere (vendored libraries, imported dependencies). Its findings are
# still reported, apart from the workspace's own, and a limit on how many
# findings are listed leaves them out first.
EXTERNAL_DIRS = frozenset(('third_party', 'thirdparty', 'third-party', '3rdparty', '3rd_party', 'vendor',
                           'vendored', 'external', 'externals', 'extern', 'deps'))


def is_external(file):
    """True when the workspace-relative *file* lies in a directory EXTERNAL_DIRS names."""
    if not isinstance(file, str):
        return False
    return any(part.lower() in EXTERNAL_DIRS for part in file.replace('\\', '/').split('/')[:-1])


def is_partial(notes, ignore=()):
    """True when a note of a workspace report says that the report does not cover everything.

    A note that holds one of the words in *ignore* is not counted: with
    ignore=(FINDINGS_LIMIT_NOTE,) the answer is whether every package was
    read, whatever the limit on how many findings are listed left out.
    """
    return any(isinstance(note, str) and not any(word in note for word in ignore)
               and any(word in note for word in PARTIAL_NOTES) for note in notes)


# --- what the adapter and the workspace hook decide the same way -------------------------------------------------
# claude_hook.py (the adapter) and skill_workspace_hook.py read one session
# record and one report. Which package a finding is in, the key of a finding,
# whether a report is whole and how a path is shown are decided here, once.

# The words of the note the limit on listed findings (MAX_ISSUES) leaves; one of PARTIAL_NOTES.
FINDINGS_LIMIT_NOTE = 'further findings are not listed'
# A session record keeps at most this many package fingerprints; with more,
# the record does not say that every package was recorded.
MAX_RECORDED_PACKAGES = 200
# The longest key, in characters of its JSON text, under which a record keeps
# a package path; a longer path is kept under a digest of the whole path.
RECORD_PATH_ROOM = 200
_PACKAGE_NAME = re.compile(r'[A-Za-z][\w]{0,80}')


def finding_key(issue):
    """Identity of a finding across a session: its line number may move, its file and text may not."""
    text = repr((issue.get('file'), issue.get('check'), issue.get('message')))
    return hashlib.sha256(text.encode('utf-8')).hexdigest()[:24]


def can_be_path(text):
    """True for a text the file system can hold as a path: no NUL, and only characters os.fsencode takes.

    os.path.realpath() raises ValueError for any other text, which a damaged
    record or a client may name as a path all the same.
    """
    try:
        return isinstance(text, str) and b'\0' not in os.fsencode(text)
    except UnicodeError:
        return False


def package_path(text):
    """True for a package path a report may name, whatever its length.

    '.' (a workspace that is one package), or a path relative to the checked
    root in one spelling only: no leading /, no backslash, no drive, no empty,
    . or .. part, no control character, and characters the file system can
    hold (os.fsencode; a byte that is not UTF-8 is read as os.fsdecode reads
    it). Whether a command can be built from it is another question
    (claude_hook._relative_path).
    """
    if not isinstance(text, str) or not text:
        return False
    if text == '.':
        return True
    if text.startswith('/') or '\\' in text or re.match(r'[A-Za-z]:', text):
        return False
    if any(part in ('', '.', '..') for part in text.split('/')):
        return False
    if any(unicodedata.category(char) == 'Cc' for char in text):
        return False
    return can_be_path(text)


def tests_path(path, tests):
    """True when *tests* names a directory directly inside the package at *path* (`<path>/test`)."""
    if not isinstance(tests, str) or not package_path(tests) or tests == '.':
        return False
    inside = tests if path == '.' else (tests[len(path) + 1:] if tests.startswith(path + '/') else '')
    return bool(inside) and '/' not in inside


def record_key(path):
    """The key under which a session record keeps package *path*.

    The path itself when its JSON text holds at most RECORD_PATH_ROOM
    characters, as 1.12.1 kept every path it followed; else '/sha256/' and a
    digest of the whole path, which no package path can equal (it starts
    with /) and no two paths share.
    """
    if len(json.dumps(path)) - 2 <= RECORD_PATH_ROOM:
        return path
    return '/sha256/' + hashlib.sha256(path.encode('utf-8', 'surrogatepass')).hexdigest()


def lookup(before, path):
    """What a record (*before*, keyed by record_key) holds for package *path*, or None."""
    for key in (path, record_key(path)):
        if key in before:
            return before[key]
    return None


def package_states(report):
    """{path: (name, fingerprint, tests)} from a workspace report; malformed entries are dropped.

    A package is followed by its path whatever the path's length (package_path).
    Its tests directory is kept only when it lies directly inside the package
    (tests_path); otherwise tests is None and no test is asked for.
    """
    states = {}
    listed = report.get('package_state') if isinstance(report, dict) else None
    for item in listed if isinstance(listed, list) else []:
        if not isinstance(item, dict):
            continue
        name, path, fingerprint, tests = (item.get(key) for key in ('package', 'path', 'fingerprint', 'tests'))
        if (isinstance(name, str) and _PACKAGE_NAME.fullmatch(name) and package_path(path)
                and isinstance(fingerprint, str)):
            states[path] = (name, fingerprint, tests if tests_path(path, tests) else None)
    return states


def refused_packages(report):
    """How many package states name a path package_path refuses (not followed, said to the user once)."""
    listed = report.get('package_state') if isinstance(report, dict) else None
    return sum(1 for item in (listed if isinstance(listed, list) else [])
               if isinstance(item, dict) and isinstance(item.get('path'), str) and not package_path(item['path']))


def package_of(file, paths):
    """The package path in *paths* that holds *file*: the longest that is a prefix of it, else None.

    A path of '.' is a workspace that is itself one package: it holds every file.
    """
    if not isinstance(file, str):
        return None
    found = None
    for path in paths:
        if (path == '.' or file == path or file.startswith(path + '/')) and (
                found is None or found == '.' or len(path) > len(found)):
            found = path
    return found


def changed_packages(before, now, packages_complete, unrecorded=None):
    """Paths in *now* (package_states) of the packages a session changed, as far as that can be told.

    *before* is the record made when the session started ({record_key: fingerprint}),
    or None when there is none. A package counts when its fingerprint differs
    from the recorded one. A package the record does not hold counts only when
    the record holds every package there was (*packages_complete*), and not
    when *unrecorded* (a test of a path) says the record could not have held
    it. A package the record holds that has no state now is neither.
    """
    if before is None:
        return set()
    changed = set()
    for path, (_name, fingerprint, _tests) in now.items():
        old = lookup(before, path)
        if old is not None:
            if old != fingerprint:
                changed.add(path)
        elif packages_complete and not (unrecorded is not None and unrecorded(path)):
            changed.add(path)
    return changed


def too_broad(workspace, real=None):
    """A home directory or the filesystem root is not a workspace to walk. *real* is it resolved, when known."""
    real = os.path.realpath(workspace) if real is None else real
    return real in (os.path.realpath(os.path.expanduser('~')), os.path.abspath(os.sep))


def display_path(path):
    """*path* as a report shows it, a text that names exactly one path.

    On POSIX a name may hold a backslash, and a byte that is not UTF-8 is read
    as a surrogate (os.fsdecode, PEP 383), which no JSON text can carry. Only a
    path with either is changed: a backslash is written twice and such a byte
    as \\xNN (any other surrogate as \\uNNNN). Every other path is shown as it
    is. On Windows nothing is changed: a backslash separates the parts there,
    and a name holds no surrogate (PEP 529). from_display gives the path back.
    """
    if os.sep == '\\' or not isinstance(path, str):
        return path
    if '\\' not in path and not any('\ud800' <= char <= '\udfff' for char in path):
        return path
    shown = []
    for char in path:
        if char == '\\':
            shown.append('\\\\')
        elif '\udc80' <= char <= '\udcff':
            shown.append('\\x%02x' % (ord(char) - 0xdc00))
        elif '\ud800' <= char <= '\udfff':
            shown.append('\\u%04x' % ord(char))
        else:
            shown.append(char)
    return ''.join(shown)


def from_display(text):
    """The path a display_path text names."""
    if os.sep == '\\' or not isinstance(text, str) or '\\' not in text:
        return text
    path, index = [], 0
    while index < len(text):
        char = text[index]
        if char == '\\':
            if text[index + 1:index + 2] == '\\':
                path.append('\\')
                index += 2
                continue
            if text[index + 1:index + 2] == 'x' and re.fullmatch(r'[0-9a-f]{2}', text[index + 2:index + 4]):
                path.append(chr(0xdc00 + int(text[index + 2:index + 4], 16)))
                index += 4
                continue
            if text[index + 1:index + 2] == 'u' and re.fullmatch(r'[0-9a-f]{4}', text[index + 2:index + 6]):
                path.append(chr(int(text[index + 2:index + 6], 16)))
                index += 6
                continue
        path.append(char)
        index += 1
    return ''.join(path)


# The root of a ROS package manifest and its one attribute: catkin_pkg
# (ros-infrastructure/catkin_pkg 1.1.1, src/catkin_pkg/package.py) parses
# package.xml with a single `package` root (L615-620), reads `format` with a
# default of 1 and accepts 1, 2 and 3 (L622-627; REP 127, 140 and 149 define
# them), and refuses any other attribute of the root that has no namespace
# prefix (_check_known_attributes L587-594, applied at L730). PEAR and PECL
# manifests, also named package.xml, carry `version` and `packagerversion`.
_MANIFEST_MAX_BYTES = 256 * 1024
_ROS_FORMATS = ('1', '2', '3')


def manifest_tag(element, root):
    """The name of *element* as the package.xml with this *root* writes it.

    catkin_pkg compares names as they are written and lets `xmlns` stand on any
    tag (1.1.1 package.py L587-594), so a namespace of the root, which its
    children inherit, is no part of a name. Another namespace is: `<x:depend>`
    is not a <depend>, and its name is returned with the namespace.
    """
    tag = element.tag if isinstance(element.tag, str) else ''
    space = root.tag.rpartition('}')[0]
    return tag[len(space) + 1:] if space and tag.startswith(space + '}') else tag


def ros_manifest_shape(path):
    """Whether the package.xml at *path* has the shape of a ROS package manifest.

    True: a `package` root whose only attribute without a namespace is
    `format`, with a format of 1 to 3, or without the attribute and with a
    buildtool_depend or build_type of ament_* or catkin. False: another kind
    of package.xml (another root, or another root attribute, as PEAR and PECL
    write). None: it cannot be told from the file alone, because it cannot be
    read, does not parse, names another format, or is a bare <package>;
    other signs of a ROS package then decide.
    """
    try:
        if os.path.getsize(path) > _MANIFEST_MAX_BYTES:
            return None
        root = ElementTree.parse(path).getroot()
    except (OSError, ElementTree.ParseError, ValueError, LookupError, RecursionError):
        return None
    if root.tag.rsplit('}', 1)[-1] != 'package':
        return False
    if any(not name.startswith('{') and name != 'format' for name in root.attrib):
        return False
    fmt = root.attrib.get('format')
    if fmt is not None:
        return True if fmt.strip() in _ROS_FORMATS else None
    declared = [node.text for node in root.iter() if manifest_tag(node, root) in ('buildtool_depend', 'build_type')]
    if any(isinstance(text, str) and text.strip().startswith(('ament_', 'catkin')) for text in declared):
        return True
    return None
