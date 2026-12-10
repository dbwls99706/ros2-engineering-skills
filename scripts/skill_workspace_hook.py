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
status is always 0: this is a report, never a gate.

Nothing is built, imported or run. A workspace without a package.xml, a home
directory and the filesystem root produce an empty report.
"""

import hashlib
import json
import os
import sys
import threading
import time
from pathlib import Path

HOOK = 'ros2-engineering-skills:workspace'
VERSION = '1.8.0'  # the hook-report contract; hook_contract.CONTRACT_VERSION when it loads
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
GRACE = 2.0
# Test files that every generated package carries and that say nothing about its code.
LINT_TESTS = {'test_copyright.py', 'test_flake8.py', 'test_pep257.py', 'test_xmllint.py',
              'test_mypy.py'}
MAX_PACKAGE_STATES = 200


def _resolve_workspace():
    """SKILL_WORKSPACE, then the payload's cwd, then CLAUDE_PROJECT_DIR, then cwd."""
    explicit = os.environ.get('SKILL_WORKSPACE')
    if explicit:
        return explicit
    if not sys.stdin.isatty():
        try:
            raw = sys.stdin.read()
            payload = json.loads(raw) if raw.strip() else None
        except (OSError, ValueError, RecursionError):
            payload = None
        if isinstance(payload, dict):
            cwd = payload.get('cwd')
            if isinstance(cwd, str) and os.path.isdir(cwd):
                return cwd
    project_dir = os.environ.get('CLAUDE_PROJECT_DIR')
    if project_dir and os.path.isdir(project_dir):
        return project_dir
    return os.getcwd()


def _too_broad(workspace):
    """A home directory or the filesystem root is not a workspace to walk."""
    real = os.path.realpath(workspace)
    return real in (os.path.realpath(os.path.expanduser('~')), os.path.abspath(os.sep))


def _is_launch_description(path):
    """A file named *.launch.py, or one that mentions generate_launch_description.

    A directory called launch also holds helper modules, node scripts and
    Python packages of that name. Those are not launch descriptions, and
    "generate_launch_description is missing" would be a guess about them.
    """
    if path.name.endswith('.launch.py'):
        return True
    try:
        return 'generate_launch_description' in path.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        return False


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


def _launch_issues(packages, workspace_checks, launch_validator, deadline=None, progress=None):
    """(issues, complete). *complete* is False when the time limit cut the loop short.

    *progress*, when given, is called with the issues found so far after each
    launch file.
    """
    issues = []
    for package in packages:
        for path in workspace_checks.launch_files(package):
            if deadline is not None and time.monotonic() >= deadline:
                return issues, False
            try:
                too_large = path.stat().st_size > workspace_checks.MAX_FILE_BYTES
            except OSError:
                continue
            # The per-file limit holds here too; the report already names the file as not read.
            if too_large or not _is_launch_description(path):
                continue
            for issue in launch_validator.validate_file(str(path)):
                if issue.severity not in LAUNCH_SEVERITIES:
                    continue
                issues.append({
                    'file': workspace_checks._shown(package, path), 'line': issue.line,
                    'severity': issue.severity, 'check': 'launch', 'message': issue.message})
            if progress is not None:
                progress(issues)
    return issues, True


def _recordable(packages):
    """The packages that can have a state: all their files were listed."""
    return [package for package in packages
            if not (package.truncated or package.unlisted or getattr(package, 'cut_short', False))
            ][:MAX_PACKAGE_STATES]


def _states(packages, workspace, deadline=None, progress=None):
    """(states, packages left out for time) for packages whose files were all listed.

    A package with more files than the limit, a directory that could not be
    listed, or files the time limit left unlisted, has no state: its
    fingerprint would not cover it, and a change in what was not listed would
    go unseen. *progress*, when given, is called with the states so far after
    each package.
    """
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
        states.append({'package': package.name,
                       'path': Path(os.path.relpath(package.root, workspace)).as_posix(),
                       'fingerprint': digest.hexdigest()[:24], 'tests': tests})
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
    if packages is None:
        workspace_checks = _modules()[0]
        packages = workspace_checks._discover(Path(workspace), exclude=exclusions())[0]
    return _states(packages, workspace, deadline)[0]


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
    issues, skipped, packages = workspace_checks.check_workspace(workspace, deadline, exclusions(), scope=scope)
    if not packages:
        # Nothing is claimed about a directory with no package in it, but a
        # search that was cut short is still recorded as cut short.
        return [], skipped, []
    if record is not None:
        record.publish(issues=list(issues), skipped=list(skipped), stage='validating launch files',
                       waiting=len(_recordable(packages)))
    checked = issues
    found, complete = _launch_issues(
        packages, workspace_checks, launch_validator, deadline,
        None if record is None else (lambda found: record.publish(issues=checked + found)))
    issues = issues + found
    if not complete:
        skipped = skipped + ['time limit reached: not every launch file was validated']
    order = {'error': 0, 'warning': 1, 'info': 2}
    issues.sort(key=lambda issue: (order.get(issue['severity'], 3), issue['file'], issue['line']))
    return issues, skipped, packages


class _Record:
    """What the run has finished, as snapshots: what the report holds if a later step stalls.

    Each value is replaced whole, never changed in place, and only under the
    lock; nothing is read, parsed or sorted while the lock is held.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._values = {'issues': [], 'skipped': [], 'packages': 0, 'states': [], 'waiting': 0,
                        'stage': 'looking for packages'}

    def publish(self, **values):
        with self._lock:
            self._values.update(values)

    def snapshot(self):
        with self._lock:
            return dict(self._values)


def _collect(workspace, deadline, record):
    """The work of main(), published into *record* step by step."""
    workspace_checks = _modules()[0]
    scope = workspace_checks.Scope(defer_count=True)
    root = Path(workspace).resolve()

    def checked(issues, skipped, packages):
        # Runs on this thread, the one that changes scope.unread: copying is safe.
        note = workspace_checks._unread_note(dict(scope.unread), root)
        record.publish(issues=list(issues), skipped=list(skipped) + ([note] if note else []),
                       packages=len(packages), waiting=len(_recordable(packages)), stage='checking packages')

    scope.progress = checked
    issues, skipped, packages = _survey(workspace, deadline, scope, record)
    record.publish(issues=list(issues), skipped=list(skipped), packages=len(packages),
                   stage='recording package states', waiting=len(_recordable(packages)))
    # The state of a package is its fingerprint at this moment; a package left
    # out (too many files, a directory not listed, no time left) is neither
    # changed nor unchanged for the adapter, and no test is asked for it.
    waiting = len(_recordable(packages))
    states, left = (_states(packages, os.path.realpath(workspace), deadline,
                            lambda states: record.publish(states=list(states), waiting=waiting - len(states)))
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


def main():
    """Print the report. True when a step had stalled and was left running (see run)."""
    workspace = _resolve_workspace()
    deadline = time.monotonic() + TIME_LIMIT
    workspace_checks = _modules()[0]
    record = _Record()
    finished = workspace_checks.leave_at(deadline + GRACE, lambda: _collect(workspace, deadline, record),
                                         'workspace check')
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
        order = {'error': 0, 'warning': 1, 'info': 2}
        issues = sorted(issues, key=lambda issue: (order.get(issue['severity'], 3), issue['file'], issue['line']))
    if len(issues) > MAX_ISSUES:
        skipped = skipped + [f'{len(issues) - MAX_ISSUES} further findings are not listed']
        issues = issues[:MAX_ISSUES]
    contract = _modules()[2]
    print(json.dumps({
        'hook': HOOK,
        'version': contract.CONTRACT_VERSION if contract else VERSION,
        'bundle_version': contract.bundle_version() if contract else None,
        'packages': report['packages'],
        'issues_count': len(issues),
        'issues': issues,
        'checks_skipped': skipped,
        'package_state': report['states'],
        'status': 'fail' if any(issue['severity'] == 'error' for issue in issues) else 'pass',
    }, indent=2))
    return not finished


def run():
    """The command: the report, then out, even past a step that is still waiting on the disk."""
    stalled = main()
    sys.stdout.flush()
    sys.stderr.flush()
    if stalled:
        os._exit(0)  # a thread left waiting must not hold the process open


if __name__ == '__main__':
    run()
