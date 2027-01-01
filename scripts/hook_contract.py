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
import sys
import threading
import time
import unicodedata
import xml.etree.ElementTree as ElementTree
from pathlib import Path

CONTRACT_VERSION = '1.11.0'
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
                 'further findings are not listed', 'so nothing was checked')
_SEMVER = re.compile(r'\d+\.\d+\.\d+')
_FRONTMATTER = re.compile(r'\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)', re.S)
# What _metadata_version() knows of YAML, which it reads without PyYAML: the
# start of a line, a key of a block mapping, the tag or anchor before a value,
# the parts of quoted text and flow collections, and a version.
_YAML_ENTRY = re.compile(r' *(?:- +)*')
_YAML_KEY = re.compile(r"""("(?:[^"\\\n]|\\.)*"|'(?:[^'\n]|'')*'"""
                       r"""|(?:[^\s"'#?:\[\]{},&*!|>%@`-]|[?:-](?=\S))(?:[^\s:]|:(?=\S)|[ \t]+(?=[^\s:#]))*)"""
                       r"""[ \t]*:(?=\s|\Z)""")
_YAML_PROPERTIES = re.compile(r'[ \t]*(?:[&!]\S*[ \t]+)*')
_YAML_FLOW_PART = re.compile(r"""(?<![^\s\[\]{},:])(?:"(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|\#[^\n]*)|[\[\]{}]""", re.S)
_YAML_VERSION = re.compile(r"""[ \t]+(["']?)(\d+\.\d+\.\d+)\1[ \t]*(?:[ \t]\#.*)?""")


def _indent(line):
    return len(line) - len(line.lstrip(' '))


def _line_end(text, start):
    end = text.find('\n', start)
    return len(text) if end < 0 else end


def _flow_end(text, start):
    """Where the quoted text or flow collection at *start* ends: its lines may begin in any column."""
    depth = 0
    for part in _YAML_FLOW_PART.finditer(text, start):
        depth += (part.group() in ('[', '{')) - (part.group() in (']', '}'))
        if depth <= 0:
            return part.end()
    return len(text)


def _metadata_version(text):
    """The version in the block mapping `metadata` of the front matter *text*, or None when it is not certain.

    It is read when `metadata` stands once in column 0 and `version` once in the
    column of its keys, with a version as its plain or quoted value on the same
    line. Any other form of the two (a flow mapping, a tag, an anchor, a value
    on the next line) gives None, and a line inside another value is no key.
    """
    blocks, versions = 0, []
    column = None  # of the keys of metadata: None outside of it, 0 until the first key
    at = 0
    while at < len(text):
        start, end = at, _line_end(text, at)
        first = _YAML_ENTRY.match(text, start, end).end()  # behind the dashes of a sequence
        line, at = text[first:end].strip(), end + 1
        if not line or line.startswith('#'):
            continue
        indent = _indent(text[start:end])
        direct = first - start == indent  # no entry of a sequence
        if column == 0 and indent:
            column = indent
        elif column is not None and indent < max(column, 1):
            column = None
        key = _YAML_KEY.match(text, first, end)
        name = key.group(1) if key else line[1:].strip() if line[:2] in ('?', '? ') else ''
        if name.startswith('"') and '\\' in name:
            return None  # an escaped letter: it may be any key
        name = name.strip('"\'')
        value = key.end() if key else first
        plain = _YAML_VERSION.fullmatch(text, value, end) if key else None
        if direct and name == 'version' and column and indent == column:
            versions.append(plain and plain.group(2))
        elif direct and name == 'metadata' and indent == 0:
            blocks += 1
            column = 0 if key and re.fullmatch(r'\s*(?:\s#.*)?', text[value:end]) else None
        value = _YAML_PROPERTIES.match(text, value, end).end()
        if text[value:value + 1] in ('"', "'", '[', '{') and value < end:
            at = _line_end(text, _flow_end(text, value)) + 1
        elif value < end and text[value] != '#':
            # Plain text and block scalars go on in the lines that are further in than their key.
            inner = first - start if key else indent
            while at < len(text):
                end = _line_end(text, at)
                more = text[at:end]
                if more.strip() and _indent(more) <= inner:
                    break
                if more.strip() and plain and not more.lstrip().startswith('#'):
                    return None  # the version goes on in this line
                at = end + 1
    return versions[0] if blocks == 1 and len(versions) == 1 else None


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
        found = _metadata_version(block.group(1)) if block else None
        if found:
            return found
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


def answer_arguments(arguments, usage):
    """The exit status of a report hook started with *arguments*, or None when there are none and it is to run.

    These hooks take no argument, and one that was dropped without a word would
    look like the directory that was checked. --help prints *usage*. Everything
    else is refused with 1, not with the 2 of a usage error: 2 is what a client
    takes from a Stop hook as the order to go on working.
    """
    if not arguments:
        return None
    if '--help' in arguments or '-h' in arguments:
        print(usage)
        return 0
    print('%s takes no arguments, got %s. Set SKILL_WORKSPACE to name the directory to check (see --help).'
          % (os.path.basename(sys.argv[0]), ' '.join(map(repr, arguments))), file=sys.stderr)
    return 1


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
# What catkin_pkg takes for a name without an error (1.1.1 package.py L246: letters, digits, _ and -, no hyphen or
# underscore first), and letters of other scripts. There is no longest name.
_PACKAGE_NAME = re.compile(r'[A-Za-z0-9][\w-]*')
# The directories a search leaves out on purpose (`left_out` in the workspace report, contract 1.11.0): excluded by
# ROS2_SKILL_WORKSPACE_EXCLUDE, ignored for a COLCON_IGNORE, AMENT_IGNORE or CATKIN_IGNORE file, or a link that is
# not followed. A record keeps those of the first two, up to these limits (paths, and characters of JSON text).
EXCLUDED, IGNORED, LINK = 'excluded', 'ignored', 'link'
MAX_RECORDED_LEFT_OUT = 1000
LEFT_OUT_ROOM = 64 * 1024
# The note of a workspace report made without PyYAML, and the checks that did not run then.
YAML_NOTE = 'parameter files: PyYAML is not installed'
YAML_CHECKS = ('parameter-name', 'parameter-section')


# A line number in the text of a finding: `at line 12`, `src/demo/demo/driver.py:12`.
_LINE_NUMBER = re.compile(r'(\blines? |\.[A-Za-z_]\w*:)\d+')


def finding_key(issue):
    """Identity of a finding across a session: its file and text, without line numbers.

    The line of a finding moves with every edit above it, and so does a line
    its text names, which may be in a file of another package.
    """
    message = issue.get('message')
    if isinstance(message, str):
        message = _LINE_NUMBER.sub(r'\1', message)
    text = repr((issue.get('file'), issue.get('check'), message))
    return hashlib.sha256(text.encode('utf-8')).hexdigest()[:24]


def finding_keys(issues):
    """The key of each of *issues*, the findings of one report, in their order.

    It is finding_key. Findings that differ only in a line their text names
    are not one finding (two publishers in a file that do not match the same
    subscription), so the second and each further one get a key of their own.
    """
    texts, keys = {}, []
    for issue in issues:
        key = finding_key(issue)
        numbers = texts.setdefault(key, {})
        number = numbers.setdefault(str(issue.get('message')), len(numbers))
        keys.append(hashlib.sha256(f'{key} {number}'.encode('ascii')).hexdigest()[:24] if number else key)
    return keys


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

    A package is followed by its path (package_path), whatever the length of
    the path and whatever its name: usable_name says whether that can be shown.
    Its tests directory is kept only when it lies directly inside the package
    (tests_path); otherwise tests is None and no test is asked for.
    """
    states = {}
    listed = report.get('package_state') if isinstance(report, dict) else None
    for item in listed if isinstance(listed, list) else []:
        if not isinstance(item, dict):
            continue
        name, path, fingerprint, tests = (item.get(key) for key in ('package', 'path', 'fingerprint', 'tests'))
        if isinstance(name, str) and package_path(path) and isinstance(fingerprint, str):
            states[path] = (name, fingerprint, tests if tests_path(path, tests) else None)
    return states


def usable_name(name):
    """True for a package name that may be shown to a model and put into a command."""
    return _PACKAGE_NAME.fullmatch(name) is not None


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


def recorded_left_out(report):
    """What a session record keeps of `left_out`: {EXCLUDED: [path], IGNORED: [path]}, or None.

    None when the report does not say it, or when it is too much to record.
    Links are not kept: what one leads to was no part of the workspace, so a
    directory that takes its place is work of the session.
    """
    listed = report.get('left_out')
    if not isinstance(listed, list):
        return None
    kept = {reason: sorted({str(item['path']) for item in listed
                            if isinstance(item, dict) and item.get('reason') == reason and 'path' in item})
            for reason in (EXCLUDED, IGNORED)}
    return kept if _left_out_sets(kept) is not None and len(json.dumps(kept)) <= LEFT_OUT_ROOM else None


def _left_out_sets(kept):
    """(excluded, ignored), the two sets of a recorded_left_out value, or None when it is no such value."""
    if not isinstance(kept, dict):
        return None
    lists = kept.get(EXCLUDED), kept.get(IGNORED)
    if (any(not isinstance(paths, list) or not all(isinstance(path, str) for path in paths) for paths in lists)
            or sum(map(len, lists)) > MAX_RECORDED_LEFT_OUT):
        return None
    return set(lists[0]), set(lists[1])


def _upward(path):
    """*path* and every directory above it, up to the workspace itself ('.')."""
    while path != '.':
        yield path
        path = path.rpartition('/')[0] or '.'
    yield path


def session_changes(start, report, unrecorded=None):
    """(changed, baseline): what the record *start* can be trusted for beside *report*, made now.

    *changed* are the packages the session changed (changed_packages, with its
    *unrecorded*). *baseline* are the keys of the findings that cannot be
    called new; None when none can be. Both ends must have looked at the same
    thing, and where they did not, a difference is no work of the session:

    - A package in a directory the start left out may have been there. It is
      not taken as made in the session.
    - A package with a directory in it that was excluded at one end only has
      two fingerprints that cover different files. They are not compared.
    - When a package is searched at one end only for such a reason, findings
      of other packages come and go with it, so no finding is called new.
    - Another release of the checks may find more or say it in other words.
      Then no finding is called new either, nor when a release is not known.
    - A finding of a check that did not run at the start (`not_run`) is not
      called new; the others are.

    What *start* holds beside `packages` and `packages_complete` may be
    absent, and is then not compared.
    """
    now, recorded = package_states(report), start['packages']
    baseline = start.get('baseline')
    before, after = _left_out_sets(start.get('left_out')), _left_out_sets(recorded_left_out(report))
    hidden = before[0] | before[1] if before else set()

    def beyond(path):
        return (unrecorded is not None and unrecorded(path)) or any(part in hidden for part in _upward(path))
    changed = changed_packages(recorded, now, start['packages_complete'], beyond)
    if before and after:
        around = {part for path in before[0] ^ after[0] for part in _upward(path) if part != path}
        changed -= around
        if baseline is not None and _search_moved(start, report, now, hidden, after[0] | after[1], around):
            baseline = None
    elif 'left_out' in start:
        baseline = None
    if 'bundle_version' in start and (start['bundle_version'] is None
                                      or start['bundle_version'] != report.get('bundle_version')):
        baseline = None
    if baseline is not None:
        missed, issues = start.get('not_run'), report.get('issues', [])
        baseline = set(baseline)
        if isinstance(missed, list) and missed:
            baseline |= {key for key, issue in zip(finding_keys(issues), issues) if issue.get('check') in missed}
    return changed, baseline


def _search_moved(start, report, now, before, after, around):
    """True when a package is, or may be, searched at one end only because of what was left out (*before*, *after*).

    A directory without a package makes no difference, such as another build
    directory of colcon, which marks it itself. *around* are the directories
    around those excluded at one end only.
    """
    opened, closed = before - after, after - before
    if not (opened or closed or around):
        return False
    if opened and report.get('packages') != len(now) or closed and not start['packages_complete']:
        return True  # not every package is known at the end that searched more
    here = {record_key(path) for path in now}
    paths = set(now)
    for key in start['packages']:
        if not key.startswith('/'):
            paths.add(key)
        elif closed and key not in here:
            return True  # recorded under a digest and gone now: its place is not known
    moved = opened | closed
    return any(path in around or any(part in moved for part in _upward(path)) for path in paths)


def unreadable_root(path):
    """The note for a directory to check that cannot be listed (missing, a file, closed), or None when it can."""
    try:
        with os.scandir(path):
            return None
    except (OSError, ValueError) as exc:
        reason = getattr(exc, 'strerror', None) or type(exc).__name__
    shown = repr(path) if len(path) <= 300 else repr(path[:300]) + ' ...'
    return (f'{shown}, the directory to check (SKILL_WORKSPACE when it is set), could not be read ({reason}), '
            'so nothing was checked')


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
