#!/usr/bin/env python3
"""Workspace report: where the files of a ROS 2 workspace disagree.

The PreToolUse hook sees what is about to be written and the changed-file Stop
check sees what was changed. Neither looks at the workspace as a whole. This
script reads it and reports where its files disagree. The adapter runs it
twice: when a conversation starts, to remember what was already there, and
when the model is about to finish, to hand over what is still reported.

Input: the hook payload on stdin (`cwd`), or SKILL_WORKSPACE.
ROS2_SKILL_WORKSPACE_EXCLUDE lists directories, relative to the workspace and
separated like PATH, that this check does not search; a directory with a
COLCON_IGNORE, AMENT_IGNORE or CATKIN_IGNORE file is not searched either. Both
apply to this check only: the check of the files a session changed is not
narrowed by them.
Output: one JSON report on stdout, in the schema of the other hooks. The exit
status of a report is always 0: it is never a gate. The hook takes no argument
but --help; any other one is refused with 1, and there is no report.

Nothing is built, imported or run. A workspace without a package.xml, a home
directory and the filesystem root produce an empty report.
"""

import ast
import hashlib
import json
import os
import re
import sys
import threading
import time
import warnings
from pathlib import Path

HOOK = 'ros2-engineering-skills:workspace'
USAGE = """usage: SKILL_WORKSPACE=DIRECTORY python3 skill_workspace_hook.py

Compares the files of a ROS 2 workspace with each other and prints one JSON report. Nothing is built or run.
The directory is SKILL_WORKSPACE, else `cwd` of the hook event on stdin, else CLAUDE_PROJECT_DIR, else the
current directory. ROS2_SKILL_WORKSPACE_EXCLUDE lists directories in it that are left out.
The report is limited in time, packages and findings, and says so when it is partial.
workspace_checks.py DIRECTORY is the command for manual use; its --full lifts the limits on packages and files.
Exit status: 0 with a report, also one with errors; 1 for an argument it does not take."""
VERSION = '1.11.0'  # the hook-report contract; hook_contract.CONTRACT_VERSION when it loads
EXCLUDE_ENV = 'ROS2_SKILL_WORKSPACE_EXCLUDE'
MAX_ISSUES = 40
# The launch validator's warnings are mostly style advice (a missing argument
# description, a missing output= setting). Only what fails is reported here.
LAUNCH_SEVERITIES = ('error',)
# The adapter runs this hook as a subprocess with 12 seconds, inside the 15 the
# client gives SessionStart and the 30 it gives Stop (where the changed-file
# check takes another 12). Past this limit the checks that have not started are
# skipped and the report says so.
TIME_LIMIT = 8.0
# Every step keeps to TIME_LIMIT, but one call that a slow disk keeps waiting
# cannot be cut short from inside. GRACE seconds after it, the report is made
# from what was finished, so that it is written well within the adapter's 12.
# Nothing is read from the disk after that: no limit would hold such a read.
GRACE = 2.0
# Test files that every generated package carries and that say nothing about its code.
LINT_TESTS = {'test_copyright.py', 'test_flake8.py', 'test_pep257.py', 'test_xmllint.py',
              'test_mypy.py'}
MAX_PACKAGE_STATES = 200
# Other directories of one package name that a state lists; with more, which
# of them a colcon run reaches is not told (same_name is None).
SAME_NAME_LIMIT = 20


# The adapter sends the session's scope in the hook input, and says so with
# this variable; only then is the input read when SKILL_WORKSPACE is set, so
# that a manual run with an open terminal or pipe never waits for it.
SCOPE_ENV = 'ROS2_SKILL_SCOPE'
SCOPE_KEY = 'ros2_skill_scope'
MAX_INPUT = 4 * 1024 * 1024


def _read_input():
    """The hook input as an object, read once and bounded in bytes; None when there is none."""
    if sys.stdin is None or sys.stdin.isatty():
        return None
    try:
        stream = getattr(sys.stdin, 'buffer', None)
        raw = stream.read(MAX_INPUT + 1) if stream is not None else sys.stdin.read(MAX_INPUT + 1).encode('utf-8')
        payload = json.loads(raw.decode('utf-8')) if raw.strip() and len(raw) <= MAX_INPUT else None
    except (OSError, ValueError, RecursionError):
        payload = None
    return payload if isinstance(payload, dict) else None


def _resolve_workspace(payload=False):
    """SKILL_WORKSPACE, then the payload's cwd, then CLAUDE_PROJECT_DIR, then cwd.

    *payload* is the hook input when it was read already; by default it is read here.
    """
    explicit = os.environ.get('SKILL_WORKSPACE')
    if explicit:
        return explicit
    if payload is False:
        payload = _read_input()
    if isinstance(payload, dict):
        cwd = payload.get('cwd')
        if isinstance(cwd, str) and os.path.isdir(cwd):
            return cwd
    project_dir = os.environ.get('CLAUDE_PROJECT_DIR')
    if project_dir and os.path.isdir(project_dir):
        return project_dir
    return os.getcwd()


def _too_broad(workspace):
    """A home directory or the filesystem root is not a workspace to walk (hook_contract.too_broad)."""
    contract = _modules()[2]
    if contract is not None:
        return contract.too_broad(workspace)
    real = os.path.realpath(workspace)  # pragma: no cover - hook_contract ships next to this file
    return real in (os.path.realpath(os.path.expanduser('~')), os.path.abspath(os.sep))


ENTRY_POINT = 'generate_launch_description'


def _identifiers(tree):
    """Every name the syntax tree spells: defs, classes, names, attributes, imports, parameters."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield node.name
        elif isinstance(node, ast.Name):
            yield node.id
        elif isinstance(node, ast.Attribute):
            yield node.attr
        elif isinstance(node, ast.alias):
            yield node.name
            if node.asname:
                yield node.asname
        elif isinstance(node, ast.arg):
            yield node.arg


def _is_launch_description(path, rel=None):
    """A file named *.launch.py, or Python the launch check is meant for.

    A directory called launch also holds helper modules, node scripts and
    Python packages of that name. Those are not launch descriptions, and
    "generate_launch_description is missing" would be a guess about them.
    The syntax tree decides, as the launch loader looks the name up once the
    module has run: a module-level binding of generate_launch_description
    counts; so does, in a `*_launch.py` file that imports launch and is not a
    test (*rel*, the path relative to the package, decides; the file name
    when not given), the name spelt in code, such as a nested or misspelt
    def. A mention in a comment, string or docstring does not. Only a file
    that cannot be decoded or parsed is judged by its text.
    """
    if path.name.endswith('.launch.py'):
        return True
    try:
        raw = path.read_bytes()
    except OSError:
        return False
    encoding = _encoding()
    try:
        source = encoding.decode(raw, True)
    except encoding.DECODE_ERRORS:
        # A coding line Python rejects: the launch check says so, as it did
        # before files were decoded the way Python decodes them.
        return ENTRY_POINT in raw.decode('utf-8-sig', 'replace')
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return ENTRY_POINT in source  # broken launch code is reported, as before
    workspace_checks, launch_validator, _contract = _modules()
    if launch_validator.binds_entry_point(tree):
        return True
    if not path.name.endswith('_launch.py') or workspace_checks._is_test(
            Path(rel) if rel is not None else Path(path.name)):
        return False
    return launch_validator.imports_launch(tree) and any(ENTRY_POINT in name for name in _identifiers(tree))


def _encoding():
    """The source_encoding module that ships next to this file."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        import source_encoding
        return source_encoding
    finally:
        sys.path.pop(0)


def _modules():
    """(workspace_checks, launch_validator, hook_contract or None), imported from this directory."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        import launch_validator
        import workspace_checks
        try:
            import hook_contract
        except ImportError:  # pragma: no cover - ships next to this file
            hook_contract = None
    finally:
        sys.path.pop(0)
    return workspace_checks, launch_validator, hook_contract


def exclusions():
    """The directories ROS2_SKILL_WORKSPACE_EXCLUDE names, relative to the workspace."""
    return [part for part in os.environ.get(EXCLUDE_ENV, '').split(os.pathsep) if part.strip()]


def _launch_issues(packages, workspace_checks, launch_validator, deadline=None, progress=None, unread=None):
    """(issues, complete). *complete* is False when the time limit cut the loop short.

    *progress*, when given, is called with the issues found so far after each
    launch file. A file that cannot be read is no finding: *unread* (Scope.unread)
    gets the reason when no other check has met it.
    """
    issues = []
    for package in packages:
        # The deadline is passed on: check_workspace has ended, and with it
        # the limit the selection would otherwise read. No file is read for
        # the selection once it has passed (complete is then False).
        paths, complete = workspace_checks.launch_selection(package, deadline)
        for path in paths:
            if deadline is not None and time.monotonic() >= deadline:
                return issues, False
            try:
                too_large = path.stat().st_size > workspace_checks.MAX_FILE_BYTES
                with open(path, 'rb'):
                    pass
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError as exc:
                if unread is not None:
                    unread.setdefault(str(path), f'unreadable: {exc.strerror or type(exc).__name__}')
                continue
            # The per-file limit holds here too; the report already names the file as not read.
            if too_large or not _is_launch_description(path, path.relative_to(package.root)):
                continue
            for issue in launch_validator.validate_file(str(path)):
                if issue.severity not in LAUNCH_SEVERITIES:
                    continue
                issues.append({
                    'file': workspace_checks._shown(package, path), 'line': issue.line,
                    'severity': issue.severity, 'check': 'launch', 'message': issue.message})
            if progress is not None:
                progress(issues)
        if not complete:
            return issues, False
    return issues, True


def _recordable(packages):
    """The packages that can have a state: all their files were listed."""
    return [package for package in packages
            if not (package.truncated or package.unlisted or getattr(package, 'cut_short', False))
            ][:MAX_PACKAGE_STATES]


def _states(packages, workspace, deadline=None, progress=None, complete=True):
    """(states, packages left out for time) for packages whose files were all listed.

    A package with more files than the limit, a directory that could not be
    listed, or files the time limit left unlisted, has no state: its
    fingerprint would not cover it, and a change in what was not listed would
    go unseen. *progress*, when given, is called with the states so far after
    each package.

    A state also says which workspace of the tree the package belongs to
    (`workspace`, see workspace_checks.workspace_unit) and which other
    directories use its name (`same_name`), counting every package found,
    also those without a state. That is what tells whether a colcon run
    started in some directory reaches this package by its name. When the
    search did not reach every package (*complete* False), same_name is None:
    an unreached copy cannot be ruled out.
    """
    workspace_checks = _modules()[0]

    def shown(directory):
        return Path(os.path.relpath(directory, workspace)).as_posix()

    places = {}
    for package in packages:
        places.setdefault(package.name, []).append(shown(package.root))
    states, left = [], 0
    for package in packages:
        if (package.truncated or package.unlisted or getattr(package, 'cut_short', False)
                or len(states) >= MAX_PACKAGE_STATES):
            continue
        if deadline is not None and time.monotonic() >= deadline:
            left += 1
            continue
        digest = hashlib.sha256()
        tests = None
        for path in package.files:
            try:
                stat = path.stat()
            except OSError:
                continue
            relative = path.relative_to(package.root)
            digest.update(repr((relative.as_posix(), stat.st_size, stat.st_mtime_ns)).encode('utf-8'))
            if (tests is None and len(relative.parts) == 2 and relative.parts[0] in ('test', 'tests')
                    and path.suffix == '.py' and path.name not in LINT_TESTS
                    and (path.name.startswith('test_') or path.name.endswith('_test.py'))):
                tests = Path(os.path.relpath(path.parent, workspace)).as_posix()
        place = shown(package.root)
        others = [other for other in places[package.name] if other != place]
        states.append({'package': package.name, 'path': place,
                       'fingerprint': digest.hexdigest()[:24], 'tests': tests,
                       'workspace': shown(workspace_checks.unit_of(package)),
                       'same_name': others if complete and len(others) <= SAME_NAME_LIMIT else None})
        if progress is not None:
            progress(states)
    return states, left


def package_states(workspace, packages=None, deadline=None):
    """What the adapter needs to tell which packages a session changed and how to test them.

    A fingerprint of the files (path, size, modification time; nothing is
    read) and the directory of the package's own tests, relative to the
    workspace, or None when it has none besides the lint tests. *packages*
    are the ones a survey found; without them the workspace is searched.
    """
    if _too_broad(workspace):
        return []
    workspace = os.path.realpath(workspace)
    complete = True
    if packages is None:
        workspace_checks = _modules()[0]
        packages, notes = workspace_checks._discover(Path(workspace), exclude=exclusions())
        complete = not workspace_checks.search_cut(notes)
    return _states(packages, workspace, deadline, complete=complete)[0]


_LEFT_OUT = re.compile(r'(.*)/ \((?:(excluded)|(COLCON_IGNORE|AMENT_IGNORE|CATKIN_IGNORE)|a link to .*)\)', re.S)


def _left_out(pruned):
    """[(directory, reason)] of the entries of Scope.pruned (`src/x/ (COLCON_IGNORE)`), in their order."""
    found = []
    for entry in pruned:
        said = _LEFT_OUT.fullmatch(str(entry))
        if said is not None:
            found.append((said[1], 'excluded' if said[2] else 'ignored' if said[3] else 'link'))
    return found


def left_out(pruned):
    """[{path, reason}] of every directory, relative to the workspace, that the search leaves out on purpose.

    An excluded directory is listed whether or not it is there: that is the
    setting, which tells two reports apart that were made with different ones.
    """
    reasons = dict.fromkeys(_modules()[0]._normalized(exclusions()), 'excluded')
    for directory, reason in _left_out(pruned):
        reasons.setdefault(directory, reason)
    return [{'path': path, 'reason': reasons[path]} for path in sorted(reasons)]


def not_searched(pruned):
    """The directories, relative to the workspace, that the search left out and colcon would not.

    colcon skips a directory with an ignore marker too, so those are not
    listed: an exclusion (ROS2_SKILL_WORKSPACE_EXCLUDE) and a link that leads
    outside the workspace are. A same-name package may sit in one of them.
    """
    return [directory for directory, reason in _left_out(pruned) if reason != 'ignored']


def collect(workspace, deadline=None):
    """(issues, checks_skipped, package count) for *workspace*.

    *deadline* is a time.monotonic() value; None means no limit.
    """
    issues, skipped, names = survey(workspace, deadline)
    return issues, skipped, len(names)


def survey(workspace, deadline=None):
    """(issues, checks_skipped, package directory names) for *workspace*."""
    issues, skipped, packages = _survey(workspace, deadline)
    return issues, skipped, [package.root.name for package in packages]


def _survey(workspace, deadline=None, scope=None, record=None):
    """(issues, checks_skipped, packages) for *workspace*.

    *scope*, a workspace_checks.Scope, defers the count of what the package
    limit kept out of the search to the caller (see main). *record*, a
    _Record, receives what is finished as it is finished.
    """
    if _too_broad(workspace):
        return [], [], []
    workspace_checks, launch_validator, _contract = _modules()
    scope = scope if scope is not None else workspace_checks.Scope()
    issues, skipped, packages = workspace_checks.check_workspace(workspace, deadline, exclusions(), scope=scope)
    if not packages:
        # Nothing is claimed about a directory with no package in it, but a
        # search that was cut short is still recorded as cut short.
        return [], skipped, []
    if record is not None:
        record.publish(issues=list(issues), skipped=list(skipped), stage='validating launch files',
                       waiting=len(_recordable(packages)))
    checked, unread = issues, dict(scope.unread)
    found, complete = _launch_issues(
        packages, workspace_checks, launch_validator, deadline,
        None if record is None else (lambda found: record.publish(issues=checked + found)), scope.unread)
    issues = issues + found
    if len(scope.unread) > len(unread):  # the note was made before these files were met
        root = Path(os.path.realpath(workspace))
        skipped = [note for note in skipped if note != workspace_checks._unread_note(unread, root)] + [
            workspace_checks._unread_note(scope.unread, root)]
    if not complete:
        skipped = skipped + ['time limit reached: not every launch file was validated']
    external = workspace_checks.external_test(packages)
    issues.sort(key=lambda issue: workspace_checks.finding_order(issue, external))  # the workspace's own first
    return issues, skipped, packages


class _Record:
    """What the run has finished, as snapshots: what the report holds if a later step stalls.

    Each value is replaced whole, never changed in place, and only under the
    lock; nothing is read, parsed or sorted while the lock is held. *payload*,
    the hook input that may carry the session's scope, is only read.
    """

    def __init__(self, payload=None):
        self.payload = payload
        self._lock = threading.Lock()
        self._values = {'issues': [], 'skipped': [], 'packages': 0, 'states': [], 'waiting': 0,
                        'stage': 'looking for packages', 'notes': [], 'workspaces': [], 'not_searched': [],
                        'left_out': [], 'root': None, 'external': None, 'session': None, 'bundle_version': None}

    def publish(self, **values):
        with self._lock:
            self._values.update(values)

    def snapshot(self):
        with self._lock:
            return dict(self._values)


def _collect(workspace, deadline, record):
    """The work of main(), published into *record* step by step; main() reads nothing from the disk after it."""
    workspace_checks, _launch_validator, contract = _modules()
    # The two reads that are not of the workspace, and may wait on another
    # disk, start first and each publish their own result, so that they have
    # the whole run to arrive and no finding waits for them.
    release = contract and contract.beside(
        lambda: record.publish(bundle_version=contract.bundle_version()), 'skill release')
    scope = workspace_checks.Scope(defer_count=True)
    root = Path(os.path.realpath(workspace))  # Path.resolve() raises on a link loop up to Python 3.12
    real = str(root)
    session = _session_scope(record.payload, real, contract)
    record.publish(root=real, session=session, left_out=left_out([]))
    closed = contract and os.environ.get('SKILL_WORKSPACE') and contract.unreadable_root(workspace)
    if closed:
        record.publish(skipped=[closed])
        release.join(max(deadline - time.monotonic(), 0.0))
        return
    respelled = None if session is not None else _respelled_scope(record, real, contract)

    placed = {}  # what follows from the packages, or the directories left out, alone: worked out once for each

    def found(packages):
        # What the finished search established: the same in every later snapshot.
        if placed.get('packages') != tuple(packages):
            placed.update(packages=tuple(packages), external=workspace_checks.external_test(packages),
                          workspaces=sorted({Path(os.path.relpath(unit, real)).as_posix()
                                             for unit in workspace_checks.units(packages)}))
        if placed.get('pruned') != tuple(scope.pruned):
            placed.update(pruned=tuple(scope.pruned), not_searched=not_searched(list(scope.pruned)),
                          left_out=left_out(list(scope.pruned)))
        return {'notes': list(scope.info), 'not_searched': list(placed['not_searched']),
                'left_out': list(placed['left_out']),
                'workspaces': list(placed['workspaces']), 'external': placed['external']}

    def checked(issues, skipped, packages):
        # Runs on this thread, the one that changes scope.unread: copying is safe.
        note = workspace_checks._unread_note(dict(scope.unread), root)
        record.publish(issues=list(issues), skipped=list(skipped) + ([note] if note else []),
                       packages=len(packages), waiting=len(_recordable(packages)), stage='checking packages',
                       **found(packages))

    scope.progress = checked
    issues, skipped, packages = _survey(workspace, deadline, scope, record)
    record.publish(issues=list(issues), skipped=list(skipped), packages=len(packages),
                   stage='recording package states', waiting=len(_recordable(packages)), **found(packages))
    # The state of a package is its fingerprint at this moment; a package left
    # out (too many files, a directory not listed, no time left) is neither
    # changed nor unchanged for the adapter, and no test is asked for it.
    waiting = len(_recordable(packages))
    states, left = (_states(packages, real, deadline,
                            lambda states: record.publish(states=list(states), waiting=waiting - len(states)),
                            complete=not workspace_checks.search_cut(skipped))
                    if packages else ([], 0))
    if left:
        skipped = skipped + [f'time limit reached: the file state of {left} packages was not recorded']
    record.publish(skipped=list(skipped), states=list(states), waiting=0,
                   stage='counting what the package limit left out')
    # Last, and only with the time that is left: the package.xml files the
    # package limit kept out of the search are counted, so that counting an
    # archive never costs the findings or the states of the sources. The count
    # itself ends at the deadline.
    skipped = list(skipped)
    workspace_checks.count_unsearched(workspace, scope, skipped, deadline)
    record.publish(skipped=skipped, stage=None)
    # The scope matters only when the report has no room for every finding.
    for thread in (release, respelled if len(issues) > MAX_ISSUES else None):
        if thread is not None:
            thread.join(max(deadline - time.monotonic(), 0.0))


_HEX_KEY = re.compile(r'[0-9a-f]{24}')
_DIGEST_KEY = re.compile(r'/sha256/[0-9a-f]{64}')


def _session_scope(payload, root, contract):
    """The session's scope from the adapter (SCOPE_KEY), or None when it is absent, malformed or of another root.

    {version: 1, root, packages: {record key: fingerprint}, packages_complete,
    baseline: [key] or None, shown: [key]}, and what hook_contract.session_changes
    compares besides, which reads it as unknown when it is malformed. The form
    and the root are checked; who sent it is not: it only changes which findings the limit
    on listed findings keeps first (_kept). *root* is compared as text, the
    adapter sends it with its links resolved: nothing is read from the disk
    here, and no input raises. _respelled_scope reads another spelling.
    """
    scope = payload.get(SCOPE_KEY) if isinstance(payload, dict) else None
    if (not isinstance(scope, dict) or contract is None or type(scope.get('version')) is not int
            or scope['version'] != 1):
        return None
    packages, baseline, shown = scope.get('packages'), scope.get('baseline'), scope.get('shown')
    if not (isinstance(scope.get('root'), str) and scope['root'] == root
            and isinstance(packages, dict) and len(packages) <= contract.MAX_RECORDED_PACKAGES
            and all((contract.package_path(key) or _DIGEST_KEY.fullmatch(key)) and isinstance(value, str)
                    and len(value) <= 128 for key, value in packages.items())
            and isinstance(scope.get('packages_complete'), bool)
            and (baseline is None or (isinstance(baseline, list) and len(baseline) <= 4000
                                      and all(isinstance(key, str) and _HEX_KEY.fullmatch(key) for key in baseline)))
            and isinstance(shown, list) and len(shown) <= 4000
            and all(isinstance(key, str) and _HEX_KEY.fullmatch(key) for key in shown)):
        return None
    return scope


def _respelled_scope(record, root, contract):
    """The thread that publishes the scope when its root is *root* in another spelling, or None without such a scope.

    A workspace moved and linked since the start is still the session's. The
    path is the scope's, so it may lie on another, slower disk (hook_contract.beside).
    """
    scope = record.payload.get(SCOPE_KEY) if isinstance(record.payload, dict) else None
    named = scope.get('root') if isinstance(scope, dict) else None
    if (not contract or not contract.can_be_path(named) or not os.path.isabs(named)
            or _session_scope(record.payload, named, contract) is None):
        return None

    def resolve():
        if os.path.realpath(named) == root:
            record.publish(session=scope)
    return contract.beside(resolve, 'scope root')


def _kept(issues, ranked, scope, states, contract, report=None):
    """The numbers of the findings the limit keeps, MAX_ISSUES of them.

    Without a scope, the first of *ranked* (errors first, of one severity the
    workspace's own first). With one, first the findings the session can be
    held to and has not been given, by the rule the adapter hands them over by
    (hook_contract.session_changes; *report* holds what that compares besides
    *states* and *issues*): in a package it changed since the start, or not
    reported at the start. All places of one finding are kept or left together,
    but the first such finding is kept in part rather than not at all. The rest
    are filled in the order of *ranked*.
    """
    if scope is None:
        return ranked[:MAX_ISSUES]
    report = dict(report or {}, package_state=states, issues=issues)
    now = contract.package_states(report)
    changed, baseline = contract.session_changes(scope, report)
    shown = set(scope['shown'])
    inside = {}  # file -> whether it lies in a changed package

    def in_changed(file):
        if not changed or not isinstance(file, str):
            return False
        if file not in inside:
            inside[file] = contract.package_of(file, now) in changed
        return inside[file]

    # Grouped without the lines their text names: kept in part, such findings would be numbered in another way when
    # the adapter reads the report (hook_contract.finding_keys).
    keys, groups = contract.finding_keys(issues), {}
    for number in ranked:
        groups.setdefault(contract.finding_key(issues[number]), []).append(number)
    kept = []
    for numbers in groups.values():
        room = MAX_ISSUES - len(kept)
        if room <= 0:
            break
        waiting = {keys[number] for number in numbers} - shown
        if not waiting or not (baseline is not None and waiting - baseline
                               or in_changed(issues[numbers[0]].get('file'))):
            continue
        if len(numbers) <= room:
            kept.extend(numbers)
        elif not kept:
            kept.extend(numbers[:room])
    taken = set(kept)
    return kept + [number for number in ranked if number not in taken][:MAX_ISSUES - len(kept)]


def main():
    """Print the report. True when a step had stalled and was left running (see run)."""
    warnings.filterwarnings('ignore', category=SyntaxWarning)  # what Python says about the files under check
    scoped = os.environ.get(SCOPE_ENV) == 'stdin'
    payload = _read_input() if scoped or not os.environ.get('SKILL_WORKSPACE') else None
    deadline = time.monotonic() + TIME_LIMIT
    workspace = _resolve_workspace(payload)
    named = os.path.abspath(workspace)  # for a run stopped before it resolved the root
    workspace_checks, _launch_validator, contract = _modules()
    record = _Record(payload if scoped else None)
    finished = workspace_checks.leave_at(deadline + GRACE, lambda: _collect(workspace, deadline, record),
                                         'workspace check')
    # From here on nothing is read from the disk and no path is resolved: a disk that is still slow would keep
    # the whole report past the 12 seconds the adapter waits for it.
    report = record.snapshot()
    issues, skipped = report['issues'], report['skipped']
    if not finished:
        skipped = list(dict.fromkeys(skipped))  # a note each package repeats is said once, as at the end
        # A step kept a slow disk waiting past every limit: what was finished
        # is reported, and the report says it is partial.
        if report['waiting']:
            skipped = skipped + [f"time limit reached: the file state of {report['waiting']} packages was "
                                 "not recorded"]
        skipped = skipped + [f"time limit reached: the run was stopped while {report['stage']}; what it had "
                             "found is reported"]
    # Which findings are in external code, as the run decided it (a package
    # checked by itself is not external by its own name); before the search
    # finished, by the path alone.
    external = report['external'] or (contract.is_external if contract else (lambda _file: False))
    # In the order of a finished run also when a step stalled: the workspace's own first.
    issues = sorted(issues, key=lambda issue: workspace_checks.finding_order(issue, external))
    # Decided on every finding, also those the limit below leaves out.
    status = 'fail' if any(issue['severity'] == 'error' for issue in issues) else 'pass'
    if len(issues) > MAX_ISSUES:
        # What is kept: errors before warnings, wherever their code comes from;
        # of one severity, the workspace's own before code taken from elsewhere
        # (third_party, vendor, ...). With the session's scope, what it can be
        # held to and was not given yet goes first (_kept). What is kept stays
        # in the order above, and an error is always among it when there is one.
        order = workspace_checks.SEVERITY_ORDER
        ranked = sorted(range(len(issues)), key=lambda number: (
            order.get(issues[number]['severity'], 3), bool(external(issues[number].get('file'))), number))
        kept = _kept(issues, ranked, report['session'], report['states'], contract, report)
        if status == 'fail' and not any(issues[number]['severity'] == 'error' for number in kept):
            kept = sorted(kept, key=ranked.index)[:-1] + [ranked[0]]
        kept = set(kept)
        outside = sum(1 for number in range(len(issues)) if number not in kept
                      and external(issues[number].get('file')))
        skipped = skipped + [f'{len(issues) - MAX_ISSUES} further findings are not listed'
                             + (f' ({outside} of them in external code)' if outside else '')]
        issues = [issue for number, issue in enumerate(issues) if number in kept]
    # Said for each finding, so that a reader needs neither the rule nor the package states.
    issues = [dict(issue, external=bool(external(issue.get('file')))) for issue in issues]
    print(json.dumps({
        'hook': HOOK,
        'version': contract.CONTRACT_VERSION if contract else VERSION,
        'bundle_version': report['bundle_version'],
        'root': report['root'] or named,
        'packages': report['packages'],
        'issues_count': len(issues),
        'issues': issues,
        'checks_skipped': skipped,
        'notes': report['notes'],
        'workspaces': report['workspaces'],
        'not_searched': report['not_searched'],
        'left_out': report['left_out'],
        'package_state': report['states'],
        'status': status,
    }, indent=2))
    return not finished


def run():
    """The command: the report, then out, even past a step that is still waiting on the disk."""
    contract = _modules()[2]
    status = contract.answer_arguments(sys.argv[1:], USAGE) if contract else None
    if status is not None:
        sys.exit(status)
    stalled = main()
    sys.stdout.flush()
    sys.stderr.flush()
    if stalled:
        os._exit(0)  # a thread left waiting must not hold the process open


if __name__ == '__main__':
    run()
