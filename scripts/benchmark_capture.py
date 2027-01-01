#!/usr/bin/env python3
"""Orchestrate a preregistered plugin-on/off capture and its blinded grading.

This helper does not run a model, grade an answer, or validate a bundle by
itself. It fills the schema 2 manifest that ``verify_eval_capture.py`` checks,
fixes the run order before any session starts, builds blinded grading sheets
for completed answers, and turns human verdicts into paired outcomes.

Subcommands:
    init         Create an experiment directory with a manifest skeleton and order
    add-run      Record one finished session (output, trace, status) into a slot
    status       Show filled slots and the next runs in the frozen run order
    grade-sheet  Write blinded sheets and a grades.json template for reviewers
    score        Combine grades and the manifest into per-pair, per-criterion outcomes

The treatment is the whole plugin (skill body plus its hooks) being available
and enabled; ``skill_loaded`` is a per-session diagnostic of whether the skill
itself was observed to activate. ``skill_revision`` is the skill source revision
contained in the evaluated plugin bundle. Failed, timed-out, and contaminated
runs stay in the inventory and are never re-run silently. Every command after
``init`` refuses to run from a harness checkout that is dirty or differs from
the recorded ``harness_revision``.
"""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import fnmatch
import hashlib
import json
import math
import os
import platform
import random
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
from pathlib import Path, PurePosixPath
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_eval_capture as vec  # noqa: E402  (sibling script, no package)

if sys.platform == 'win32':
    import msvcrt

    def try_lock(fd):
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
else:
    import fcntl

    def try_lock(fd):
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

__version__ = "0.2.0"

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SUITE = ROOT / 'evals' / 'benchmark_suite.json'
CONDITIONS = ('on', 'off')
STATUSES = ('completed', 'failed', 'timed_out')
GRADES = ('pass', 'fail', 'abstain')
# Files grade-sheet writes into its output directory; --force replaces only these.
GENERATED_OUTPUTS = ('sheet-*.md', 'grades.json', 'key.json')
# The place in the output directory where grade-sheet prepares them and keeps the old ones until
# all new ones are in place.
SHEET_WORK = '.grade-sheet-'
SHEET_DONE = SHEET_WORK + 'done-'  # mkdtemp() puts no '-' into a name
# Version of the payload behind grading_sha256 in grades.json and key.json. 2 added the prompts.
BINDING_SCHEMA = 2
CRITERION_LABEL = re.compile(r'C([1-9][0-9]*)\Z')
ORDER_ALGORITHM = ('Shuffle the (case, trial) blocks with the seed; inside each block '
                   'assign on-first or off-first from a seeded, balanced list so the '
                   'counts differ by at most one; run each pair adjacently.')
SCORE_NOTE = ('plugin ON/OFF paired benchmark; blinded human grading; single experiment; '
              'a case study, not a general performance estimate')
BINDINGS = ('verified_checkout', 'asserted')
PLUGIN_NAME = 'ros2-engineering'
MARKETPLACE_NAME = 'ros2-engineering-skills'
LOCK_NAME = 'capture.lock'
LOCK_WAIT_SECONDS = 10
# What the system reports while another process holds the lock.
LOCK_HELD = (errno.EAGAIN, errno.EACCES, errno.EDEADLK)
# Names that Windows keeps for devices, with any extension.
WINDOWS_DEVICE = re.compile(r'(con|prn|aux|nul|conin\$|conout\$|(com|lpt)[0-9\u00b9\u00b2\u00b3]) *\.', re.IGNORECASE)
MAX_NAME = 255
# Git prefers these variables, which a hook can set for its own repository, to the directory it is
# called for. Settings such as GIT_CONFIG_COUNT stay.
GIT_LOCATION = ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_IMPLICIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_COMMON_DIR',
                'GIT_PREFIX', 'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_SHALLOW_FILE',
                'GIT_GRAFT_FILE')


class UsageError(ValueError):
    """A caller mistake that maps to exit code 2."""


def fail(message):
    raise UsageError(message)


def utc_now():
    return datetime.now(timezone.utc)


def iso_utc(moment):
    return moment.replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def git_output(repo, *args, stdin=b'', accepted=(0,)):
    environment = {name: value for name, value in os.environ.items() if name.upper() not in GIT_LOCATION}
    result = subprocess.run(['git', '-C', str(repo), *args], input=stdin, capture_output=True,
                            check=False, timeout=30, env=environment)
    if result.returncode not in accepted:
        fail('git ' + ' '.join(args) + ' failed in ' + str(repo) + ': '
             + result.stderr.decode('utf-8', 'replace').strip())
    return result.stdout.decode('utf-8', 'replace')


def git_head(repo):
    return git_output(repo, 'rev-parse', 'HEAD').strip()


def git_is_dirty(repo):
    """Whether the files differ from HEAD, whatever the settings of the user say.

    Only the .gitignore files of the checkout decide which other files do not count:
    status.showUntrackedFiles, core.excludesFile and .git/info/exclude are personal.
    """
    # Not empty in a copy that lies inside the work tree of another repository. Its own changes
    # would not count there, for example when that repository ignores the directory.
    if git_output(repo, 'rev-parse', '--show-cdup').strip():
        fail('%s is not the root of a Git checkout' % repo)
    return bool(git_output(repo, 'status', '--porcelain', '--untracked-files=no', '--ignore-submodules=none')
                or git_output(repo, 'ls-files', '--others', '--exclude-per-directory=.gitignore'))


def refuse_dirtying(checkout, kind, directory, names):
    """Refuse a *directory* where the files called *names* would make the *checkout* dirty.

    The command itself would succeed, and every later one would refuse the checkout.
    """
    checkout, directory = Path(checkout).resolve(), Path(directory).resolve()
    if not directory.is_relative_to(checkout):
        return
    inside = directory.relative_to(checkout)
    if inside.parts[:1] == ('.git',):
        return
    paths = b''.join(os.fsencode((inside / name).as_posix()) + b'\0' for name in names)
    # Four fields for each path that a pattern matches: file, line, pattern, path. As in
    # git_is_dirty() only a .gitignore counts. Exit code 1 means that nothing matches.
    fields = git_output(checkout, '-c', 'core.excludesFile=/dev/null', 'check-ignore', '--verbose', '-z', '--stdin',
                        stdin=paths, accepted=(0, 1)).split('\0')
    ignored = sum(PurePosixPath(source).name == '.gitignore' and not pattern.startswith('!')
                  for source, pattern in zip(fields[0::4], fields[2::4]))
    # verify_skill_checkout() does not accept skills/ although .gitignore names it.
    if ignored < len(names) or (kind == 'skill' and inside.parts[:1] == ('skills',)):
        fail('%s is inside the %s checkout %s and its files would make that checkout dirty, so that a later '
             'command refuses it; use a directory outside the checkout' % (directory, kind, checkout))


def checked(check, *args):
    """Run a check of the final verifier; what it refuses is a mistake of the caller here."""
    try:
        return check(*args)
    except ValueError as exc:
        raise UsageError(str(exc)) from exc


def file_name_problem(case_id, trials, windows=os.name == 'nt'):
    """Say why add-run could not use *case_id* in the name of a file, or return None.

    Everything else is allowed: spaces and letters of any script work.
    """
    if any(char in case_id for char in '/\\:'):
        return 'has a character that cannot be part of a file name (/, \\ or :)'
    if any(unicodedata.category(char) == 'Cc' for char in case_id):
        return 'has a control character'
    if windows and (any(char in case_id for char in '<>"|?*') or WINDOWS_DEVICE.match(case_id)):
        return 'cannot be part of a file name on Windows'
    longest = artifact_names(case_id, trials, 'off')[1]
    length = len(longest.encode('utf-16-le')) // 2 if windows else len(os.fsencode(longest))
    if length > MAX_NAME:
        return 'is too long for a file name'
    return None


def load_suite(path, recorded_sha=None):
    """Read a suite and refuse one that the final verifier or a later command would refuse."""
    data = vec.read_regular_bytes(path)
    if recorded_sha is not None and sha256_bytes(data) != recorded_sha:
        fail('Suite file changed since init: ' + str(path))
    suite = vec.parse_object(data)
    checked(vec.check_suite_schema, suite)
    checked(vec.check_suite_size, suite)
    known, names = set(), {}
    for case in suite['cases']:
        checked(vec.check_case, case, known)
        case_id = case['id']
        known.add(case_id)
        try:
            ''.join([case_id, *case['criteria']]).encode('utf-8')
        except UnicodeEncodeError:
            fail('The id or a criterion of case %r is not valid Unicode text' % case_id)
        problem = file_name_problem(case_id, suite['trials'])
        if problem:
            fail('Case id %r %s' % (case_id, problem))
        # Some file systems take these for one name, so that two cases would share their files.
        same = names.setdefault(unicodedata.normalize('NFC', case_id).lower(), case_id)
        if same != case_id:
            fail('Case ids %r and %r differ only in letter case or in Unicode form' % (same, case_id))
    return suite, data


def prompt_digests(suite, suite_path):
    """Return the SHA-256 of each prompt file as it is now, by case id."""
    digests = {}
    for case in suite['cases']:
        try:
            digests[case['id']] = vec.prompt_digest(suite_path.parent, case)
        except (OSError, ValueError) as exc:
            fail('Prompt of case %s cannot be used: %s' % (case['id'], exc))
    return digests


def critical_labels(case):
    """Return the preregistered critical criterion labels for a case."""
    if 'critical_criteria' not in case:
        fail('Case %s has no preregistered critical_criteria field' % case['id'])
    labels = case['critical_criteria']
    count = len(case['criteria'])
    if not isinstance(labels, list):
        fail('critical_criteria must be a list: ' + case['id'])
    for label in labels:
        match = CRITERION_LABEL.fullmatch(label) if isinstance(label, str) else None
        if not match or int(match.group(1)) > count:
            fail('critical_criteria label out of range for %s: %r' % (case['id'], label))
    if len(set(labels)) != len(labels):
        fail('critical_criteria must be a list without duplicates: ' + case['id'])
    return list(labels)


def build_order(suite, seed):
    rng = random.Random(seed)
    blocks = [(case['id'], trial) for case in suite['cases']
              for trial in range(1, suite['trials'] + 1)]
    rng.shuffle(blocks)
    half = len(blocks) // 2
    first = ['on'] * half + ['off'] * half
    if len(blocks) % 2:
        first.append(rng.choice(CONDITIONS))
    rng.shuffle(first)
    sequence = []
    for (case_id, trial), lead in zip(blocks, first):
        for condition in (lead, 'off' if lead == 'on' else 'on'):
            sequence.append({'sequence': len(sequence) + 1, 'case_id': case_id,
                             'trial': trial, 'condition': condition})
    return sequence


def manifest_path(exp_dir):
    return Path(exp_dir) / 'capture.json'


def load_manifest(exp_dir):
    path = manifest_path(exp_dir)
    if not path.is_file():
        fail('No capture.json in %s; run init first. If an init was interrupted there and runs/ is '
             'empty, remove what it left before that' % exp_dir)
    return vec.parse_object(vec.read_regular_bytes(path))


@contextmanager
def experiment_lock(exp_dir):
    """Let one add-run at a time read, check and replace capture.json.

    The system frees the lock when the process ends, also after a kill, so the
    file itself means nothing and stays: to delete it would let two processes
    lock two different files.
    """
    path = Path(exp_dir) / LOCK_NAME
    if path.is_symlink():
        fail('Lock file must not be a symbolic link: ' + str(path))
    flags = (os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
             | getattr(os, 'O_BINARY', 0))
    fd = os.open(path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            fail('Lock file must be a regular file: ' + str(path))
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while True:
            try:
                try_lock(fd)
                break
            except OSError as exc:
                if exc.errno not in LOCK_HELD:
                    fail('Cannot lock %s (%s); keep the experiment on a file system with file locks'
                         % (path, exc))
            if time.monotonic() >= deadline:
                fail('Another add-run is using this experiment; nothing was recorded, try again: '
                     + str(exp_dir))
            time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def remove_created(paths):
    """Undo a failed write: remove what this call made, the last one first."""
    for path in reversed(paths):
        try:
            path.rmdir() if path.is_dir() and not path.is_symlink() else path.unlink()
        except OSError:
            pass


def save_json(path, data):
    """Write JSON through an unpredictable temporary name, then rename it into place.

    mkstemp creates a fresh regular file exclusively, so a symbolic link planted
    at a guessable name such as ``grades.json.tmp`` is never followed; the
    target is only ever replaced by a complete file. The file keeps mkstemp's
    owner-only default mode; no POSIX-only call is used, so this also runs on
    Windows (os.fchmod exists there only from Python 3.13).
    """
    path = Path(path)
    text = json.dumps(data, indent=2, sort_keys=False) + '\n'
    if len(text) > vec.MAX_FILE_BYTES:
        fail('%s would be larger than 20 MiB, which no command reads back' % path.name)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + '.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def suite_for(manifest):
    """Return the suite, its path and its prompt digests, unchanged since init."""
    for field in ('suite_file', 'suite_sha256'):
        checked(vec.nonempty, manifest.get(field), field)
    suite_path = Path(manifest['suite_file'])
    suite, _ = load_suite(suite_path, manifest['suite_sha256'])
    # verify_harness() has shown that this very revision wrote the manifest, so a
    # manifest without the digests is not an older one.
    if 'prompts' not in manifest:
        fail('capture.json has no prompts field, which init always records; the file was edited')
    digests = prompt_digests(suite, suite_path)
    try:
        vec.check_prompts(manifest, digests)
    except ValueError as exc:
        fail('%s. If a prompt file in %s was changed, restore it; a session that ran with another '
             'prompt keeps its slot with --contaminated' % (exc, suite_path.parent))
    return suite, suite_path, digests


def load_experiment(exp_dir):
    """Read an experiment and check what the final verifier checks, apart from the artifacts."""
    manifest = load_manifest(exp_dir)
    verify_harness(manifest)
    if manifest.get('schema_version') != 2:
        fail('capture.json must have schema_version 2')
    checked(vec.check_identity, manifest)
    suite, suite_path, digests = suite_for(manifest)
    runs = manifest.get('runs')
    if not isinstance(runs, list):
        fail('capture.json runs must be a list')
    expected, observed, sessions = vec.slots(suite), set(), set()
    for run in runs:
        checked(vec.check_run, run, 2, expected, digests, observed, sessions)
    order = load_order(exp_dir, manifest, suite)
    return manifest, suite, suite_path, digests, order


def slot_key(run):
    return (run['case_id'], run['trial'], run['condition'])


def verify_harness(manifest):
    """The running helper must be the clean checkout recorded at init."""
    if git_is_dirty(ROOT):
        fail('Harness checkout is dirty (untracked files count); restore it before continuing: '
             + str(ROOT))
    head = git_head(ROOT)
    if head != manifest.get('harness_revision'):
        fail('Harness HEAD %s differs from capture.json.harness_revision %s; check out the '
             'recorded revision to continue this experiment' % (head, manifest.get('harness_revision')))


def load_order(exp_dir, manifest, suite):
    """Re-derive the order from the seed and refuse an edited order.json."""
    path = Path(exp_dir) / 'order.json'
    if type(manifest.get('order_seed')) is not int:
        fail('capture.json order_seed must be an integer')
    if not path.is_file():
        fail('No order.json in ' + str(exp_dir))
    recorded = vec.parse_object(vec.read_regular_bytes(path))
    expected = {'seed': manifest['order_seed'], 'algorithm': ORDER_ALGORITHM,
                'sequence': build_order(suite, manifest['order_seed'])}
    if recorded != expected:
        fail('order.json does not match the order derived from the recorded seed; '
             'the frozen run order was edited')
    return expected['sequence']


def next_pending(order, manifest):
    done = {slot_key(run) for run in manifest['runs']}
    for entry in order:
        if (entry['case_id'], entry['trial'], entry['condition']) not in done:
            return entry
    return None


def verify_skill_checkout(path, expected_revision=None):
    """Bind skill_revision to a clean checkout whose manifests name this plugin."""
    checkout = Path(path).resolve()
    if git_is_dirty(checkout):
        fail('Skill checkout is dirty; restore it before recording its revision: ' + str(checkout))
    # .gitignore names skills/, but a client loads it, and then not the SKILL.md of the root.
    if (os.path.lexists(checkout / 'skills')
            and git_output(checkout, 'ls-files', '--others', '--directory', '--', 'skills')):
        fail('Skill checkout has files under skills/ that are not in its revision; a client would load '
             'them: ' + str(checkout / 'skills'))
    head = git_head(checkout)
    if expected_revision is not None and expected_revision != head:
        fail('--skill-revision %s does not match the checkout HEAD %s' % (expected_revision, head))
    marketplace = vec.parse_object(vec.read_regular_bytes(checkout / '.claude-plugin' / 'marketplace.json'))
    plugin = vec.parse_object(vec.read_regular_bytes(checkout / '.claude-plugin' / 'plugin.json'))
    entries = marketplace.get('plugins') if isinstance(marketplace.get('plugins'), list) else []
    listed = next((e for e in entries if isinstance(e, dict) and e.get('name') == PLUGIN_NAME), None)
    if marketplace.get('name') != MARKETPLACE_NAME or listed is None or listed.get('source') != './':
        fail('Checkout marketplace.json must name marketplace %s with plugin %s from source "./"'
             % (MARKETPLACE_NAME, PLUGIN_NAME))
    if plugin.get('name') != PLUGIN_NAME:
        fail('Checkout plugin.json must name plugin ' + PLUGIN_NAME)
    return head


# --------------------------------------------------------------------------- init

def refuse_used_directory(exp_dir):
    if exp_dir.exists():
        found = sorted(path.name for path in exp_dir.iterdir())
        if found:
            interrupted = 'runs' in found and 'capture.json' not in found
            fail('Experiment directory must be empty or absent: %s has %s%s%s'
                 % (exp_dir, ', '.join(found[:5]), ' and more' if len(found) > 5 else '',
                    '. If they are left from an interrupted init and runs/ is empty, remove them and '
                    'try again' if interrupted else ''))


def cmd_init(args):
    exp_dir = Path(args.exp_dir)
    refuse_used_directory(exp_dir)
    suite_path = Path(args.suite).resolve()
    suite, suite_bytes = load_suite(suite_path)
    for case in suite['cases']:
        critical_labels(case)
    prompts = prompt_digests(suite, suite_path)
    if git_is_dirty(ROOT):
        fail('Harness checkout is dirty (untracked files count); commit or stash before starting '
             'an experiment: ' + str(ROOT))
    names = ['capture.json', 'order.json', 'README.md', LOCK_NAME]
    names += ['runs/' + name for slot in sorted(vec.slots(suite)) for name in artifact_names(*slot)]
    refuse_dirtying(ROOT, 'harness', exp_dir, names)
    harness_revision = git_head(ROOT)
    if args.skill_revision is not None and not vec.REVISION.fullmatch(args.skill_revision):
        fail('skill_revision must be a full 40-character commit SHA')
    if args.skill_checkout is not None:
        skill_revision = verify_skill_checkout(args.skill_checkout, args.skill_revision)
        refuse_dirtying(args.skill_checkout, 'skill', exp_dir, names)
        binding = 'verified_checkout'
    else:
        skill_revision = harness_revision if args.skill_revision is None else args.skill_revision
        binding = 'asserted'
    environment = {'os': args.os, 'ros_distro': args.ros_distro, 'rmw': args.rmw,
                   'workspace_revision': args.workspace_revision,
                   'tool_permissions': args.tool_permissions}
    manifest = {
        'schema_version': 2,
        'skill_revision': skill_revision,
        'skill_revision_binding': binding,
        'harness_revision': harness_revision,
        'harness_version': __version__,
        'suite_file': str(suite_path),
        'suite_sha256': sha256_bytes(suite_bytes),
        'prompts': prompts,
        'client': args.client,
        'client_version': args.client_version,
        'model': args.model,
        'generation_parameters': {},
        'environment': environment,
        'order_seed': args.seed,
        'created_at': iso_utc(utc_now()),
        'runs': [],
    }
    checked(vec.check_identity, manifest)
    order = {'seed': args.seed, 'algorithm': ORDER_ALGORITHM,
             'sequence': build_order(suite, args.seed)}
    readme = (
        '# Benchmark experiment (in progress)\n\n'
        'This directory is an incomplete plugin ON/OFF capture. It holds no results until\n'
        'every slot in `order.json` is filled and `verify_eval_capture.py` reports\n'
        '`integrity_valid`. Integrity is not answer quality; see docs/BENCHMARK_RUNBOOK.md.\n\n'
        '- skill_revision (skill source in the evaluated plugin bundle): ' + skill_revision + '\n'
        '- skill_revision_binding: ' + binding
        + ('\n' if binding == 'verified_checkout' else
           ' (not bound to an installed checkout; not for an exact-revision comparison claim)\n')
        + '- harness_revision (benchmark tooling): ' + harness_revision + '\n'
        '- suite_sha256: ' + manifest['suite_sha256'] + '\n')
    created = [] if exp_dir.exists() else [exp_dir]
    exp_dir.mkdir(parents=True, exist_ok=True)
    try:
        try:
            (exp_dir / 'runs').mkdir()
        except FileExistsError:
            # Another init made it after the check above.
            refuse_used_directory(exp_dir)
            raise
        # capture.json comes last: an experiment that has it is complete.
        created += [exp_dir / 'runs', exp_dir / 'order.json', exp_dir / 'README.md']
        save_json(exp_dir / 'order.json', order)
        (exp_dir / 'README.md').write_text(readme, encoding='utf-8')
        save_json(manifest_path(exp_dir), manifest)
    except BaseException:
        if not manifest_path(exp_dir).exists():
            remove_created(created)
        raise
    print(json.dumps({'experiment': str(exp_dir), 'slots': len(vec.slots(suite)),
                      'skill_revision': skill_revision, 'skill_revision_binding': binding,
                      'harness_revision': harness_revision,
                      'suite_sha256': manifest['suite_sha256']}, indent=2))
    return 0


# ------------------------------------------------------------------------ add-run

def parse_loaded(value):
    return {'true': True, 'false': False, 'unknown': None}[value]


def artifact_names(case_id, trial, condition):
    """Return the names of the trace and the output of a slot."""
    stem = '%s-t%d-%s' % (case_id, trial, condition)
    return stem + '.trace.txt', stem + '.output.md'


def prepare_artifact(exp_dir, source, destination, allow_empty):
    """Read and validate an artifact without writing anything.

    Returns (destination, data, manifest_entry). Every input check for a run
    happens before any file is copied, so a validation refusal leaves runs/ and
    the manifest unchanged.
    """
    if destination.parent != exp_dir / 'runs':
        fail('Artifact would be written outside runs/: ' + str(destination))
    data = vec.read_regular_bytes(Path(source))
    text = data.decode('utf-8')
    if not allow_empty and vec.is_blank(text):
        fail('Artifact must not be blank: ' + str(source))
    entry = {'path': destination.relative_to(exp_dir).as_posix(), 'sha256': sha256_bytes(data)}
    return destination, data, entry


def left_behind(pending, slot_files):
    """Whether the files of this unrecorded slot are in runs/ already, exactly as they would be written.

    An add-run that was killed leaves them. Other files under these names can be
    the only copy of a session, so they are never replaced, completed or removed.
    """
    found = [path for path in slot_files if os.path.lexists(path)]
    if not found:
        return False
    if (found == [destination for destination, _, _ in pending]
            and all(not path.is_symlink() and path.is_file() and path.stat().st_size == len(data)
                    and vec.read_regular_bytes(path) == data for path, data, _ in pending)):
        return True
    fail('capture.json does not refer to %s, and the files of this run are not the same. They can be '
         'left from an interrupted add-run: compare them with your files, move them out of runs/, '
         'then run add-run again' % ', '.join(str(path) for path in found))


def write_run(exp_dir, manifest, run, pending, slot_files):
    """Write the artifacts of *run* and then the manifest that refers to them, or leave both as they were."""
    created = []
    try:
        if not left_behind(pending, slot_files):
            moves = []
            for destination, data, _ in pending:
                # A short name of its own: one made from the destination could be too long.
                temporary = destination.with_name('.' + uuid.uuid4().hex + '.tmp')
                created.append(temporary)
                with open(temporary, 'xb') as handle:
                    handle.write(data)
                moves.append((temporary, destination))
            for temporary, destination in moves:
                created.append(destination)
                os.replace(temporary, destination)
        save_json(manifest_path(exp_dir), dict(manifest, runs=[*manifest['runs'], run]))
    except BaseException:
        # An interrupt can also arrive just after the manifest was replaced. The files stay too
        # when the manifest cannot be read back.
        try:
            unrecorded = run not in load_manifest(exp_dir)['runs']
        except (OSError, ValueError, KeyError):
            unrecorded = False
        if unrecorded:
            remove_created(created)
        raise


def cmd_add_run(args):
    exp_dir = Path(args.exp_dir).resolve()
    if not manifest_path(exp_dir).is_file():
        load_manifest(exp_dir)
    with experiment_lock(exp_dir):
        return add_run(args, exp_dir)


def add_run(args, exp_dir):
    manifest, suite, _, digests, order = load_experiment(exp_dir)
    case = next((c for c in suite['cases'] if c['id'] == args.case), None)
    if case is None:
        fail('Unknown case id: ' + args.case)
    if not 1 <= args.trial <= suite['trials']:
        fail('trial must be between 1 and %d' % suite['trials'])
    key = (args.case, args.trial, args.condition)
    if any(slot_key(run) == key for run in manifest['runs']):
        fail('Slot already recorded: ' + str(key))
    loaded = parse_loaded(args.skill_loaded)
    if args.condition == 'off' and loaded is True:
        fail('A control (off) run cannot report skill_loaded=true')
    if args.status == 'completed':
        if args.output is None:
            fail('--output is required for a completed run')
        if args.error is not None:
            fail('--error is only for failed or timed_out runs')
    else:
        if args.error is None:
            fail('--error is required for a failed or timed_out run')
    if args.duration is not None and not (math.isfinite(args.duration) and args.duration >= 0):
        fail('--duration must be a finite nonnegative number')
    session_id = str(uuid.uuid4()) if args.session_id is None else args.session_id
    if any(run['session_id'] == session_id for run in manifest['runs']):
        fail('session_id already used; each run needs a fresh session')
    out_of_order = None if args.out_of_order is None else args.out_of_order.strip()
    contaminated = None if args.contaminated is None else args.contaminated.strip()
    expected = next_pending(order, manifest)
    expected_key = (expected['case_id'], expected['trial'], expected['condition']) if expected else None
    if expected_key != key and out_of_order is None:
        fail('Out of frozen run order: next slot is %s, got %s. Record a deliberate deviation '
             'with --out-of-order <reason>; it is kept as protocol contamination'
             % (expected_key, key))
    if expected_key == key and out_of_order is not None:
        fail('--out-of-order given but %s is the next slot in order' % (key,))
    runs_dir = exp_dir / 'runs'
    if not runs_dir.is_dir() or runs_dir.resolve() != runs_dir:
        fail('runs/ must be a directory of the experiment: ' + str(runs_dir))
    trace_name, output_name = artifact_names(*key)
    slot_files = [runs_dir / trace_name, runs_dir / output_name]
    pending = [prepare_artifact(exp_dir, args.trace, slot_files[0], allow_empty=False)]
    if args.output is not None:
        pending.append(prepare_artifact(exp_dir, args.output, slot_files[1], allow_empty=True))
        # The copies in runs/ are two files in any case, so nothing after this can notice it.
        if vec.file_identity(Path(args.trace).resolve()) == vec.file_identity(Path(args.output).resolve()):
            fail('--trace and --output are the same file; the output goes on the blinded sheet, so save '
                 'the final answer in a file of its own')
    trace = pending[0][2]
    output = pending[1][2] if len(pending) == 2 else None
    run = {
        'case_id': args.case, 'trial': args.trial, 'condition': args.condition,
        'session_id': session_id, 'skill_loaded': loaded,
        'execution_status': args.status, 'captured_at': iso_utc(utc_now()),
        'prompt_sha256': digests[args.case],
        'output': output, 'trace': trace,
    }
    if args.status != 'completed':
        run['error'] = args.error.strip()
    if args.duration is not None:
        run['duration_seconds'] = args.duration
    reasons = []
    if out_of_order is not None:
        reasons.append('out-of-order: ' + out_of_order)
    if contaminated is not None:
        reasons.append(contaminated)
    if reasons:
        run['protocol_contamination'] = '; '.join(reasons)
    checked(vec.check_run, run, 2, vec.slots(suite), digests, set(), set())
    write_run(exp_dir, manifest, run, pending, slot_files)
    if output is not None:
        traces = [recorded.get('trace') for recorded in [*manifest['runs'], run]]
        if any(isinstance(entry, dict) and entry.get('sha256') == output['sha256'] for entry in traces):
            print('note: the run is recorded, but its output is equal to a recorded trace; check that %s is '
                  'the final answer and not a transcript' % args.output, file=sys.stderr)
    remaining = len(vec.slots(suite)) - len(manifest['runs']) - 1
    print(json.dumps({'recorded': list(key), 'session_id': session_id,
                      'execution_status': args.status, 'skill_loaded': loaded,
                      'protocol_contamination': run.get('protocol_contamination'),
                      'remaining_slots': remaining}, indent=2))
    return 0


# ------------------------------------------------------------------------- status

def unreferenced_files(exp_dir, manifest):
    """List the files that no run refers to: the rest of an interrupted add-run, or of one still running."""
    known = {run[kind]['path'] for run in manifest['runs'] for kind in ('trace', 'output')
             if isinstance(run.get(kind), dict)}
    found = ['runs/' + path.name for path in (exp_dir / 'runs').glob('*')]
    found += [path.name for path in exp_dir.glob('capture.json.*.tmp')]
    return sorted(set(found) - known)


def status_report(exp_dir):
    exp_dir = Path(exp_dir).resolve()
    manifest, suite, _, _, order = load_experiment(exp_dir)
    done = {slot_key(run) for run in manifest['runs']}
    pending = [entry for entry in order
               if (entry['case_id'], entry['trial'], entry['condition']) not in done]
    outcomes = {status: 0 for status in STATUSES}
    contaminated = 0
    for run in manifest['runs']:
        outcomes[run['execution_status']] += 1
        contaminated += int('protocol_contamination' in run)
    return {'recorded': len(done), 'total': len(vec.slots(suite)),
            'remaining': len(pending), 'execution_outcomes': outcomes,
            'contaminated_runs': contaminated, 'next': pending[:5],
            'unreferenced_files': unreferenced_files(exp_dir, manifest),
            'note': 'Integrity and quality are checked separately; see verify_eval_capture.py.'}


def cmd_status(args):
    print(json.dumps(status_report(args.exp_dir), indent=2))
    return 0


# -------------------------------------------------------------------- grade-sheet

def gradable(run):
    return (run['execution_status'] == 'completed' and run.get('output') is not None
            and 'protocol_contamination' not in run)


def blind_assignments(manifest, suite):
    """Map every gradable run to a blinded id; the order is seeded and case-local."""
    key, counter = {}, 0
    for case in suite['cases']:
        runs = [run for run in manifest['runs'] if run['case_id'] == case['id'] and gradable(run)]
        rng = random.Random('%s:%s:%s' % (manifest['order_seed'], manifest['suite_sha256'], case['id']))
        rng.shuffle(runs)
        for run in runs:
            counter += 1
            key['R%03d' % counter] = run
    return key


def verified_capture(exp_dir, suite_path):
    """Refuse to grade or score anything the integrity verifier does not accept.

    The verifier checks that every artifact path stays inside the experiment,
    that every artifact is a regular file whose SHA-256 matches the manifest,
    and that every preregistered slot is present.
    """
    report = vec.validate(manifest_path(exp_dir), suite_path)
    if report['status'] != 'integrity_valid':
        fail('Capture failed integrity verification: ' + '; '.join(report['errors']))
    return report


def key_entries(key):
    return {rid: {'case_id': run['case_id'], 'trial': run['trial'],
                  'condition': run['condition'], 'session_id': run['session_id']}
            for rid, run in key.items()}


def grading_entries(key):
    """key_entries plus the hash of the answer shown under each blinded id."""
    entries = key_entries(key)
    for rid, run in key.items():
        entries[rid]['output_sha256'] = run['output']['sha256']
    return entries


def grading_digest(manifest, key):
    """Digest binding a grades file to the questions and one exact blinded answer set.

    The payload has the suite (criteria), the bytes of every prompt, the
    assignments with their session ids and the bytes of every answer, so grades
    given for another question, criterion or answer never match. Model, client
    and skill revision are not in it: they do not change what was graded. One
    SHA-256 reveals nothing about which arm produced an answer.
    """
    payload = {'binding_schema': BINDING_SCHEMA, 'suite_sha256': manifest['suite_sha256'],
               'prompts': manifest['prompts'], 'assignments': grading_entries(key)}
    return sha256_bytes(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf-8'))


def generated_outputs(out):
    """List the generated files in ``out``; refuse before touching anything if one is not a regular file.

    A symbolic link or directory under a generated name would otherwise be
    skipped by the cleanup and then followed by the write that comes after it.
    """
    found = []
    with os.scandir(out) as entries:
        for entry in sorted(entries, key=lambda e: e.name):
            if not any(fnmatch.fnmatchcase(entry.name, pattern) for pattern in GENERATED_OUTPUTS):
                continue
            if entry.is_symlink() or not stat.S_ISREG(entry.stat(follow_symlinks=False).st_mode):
                fail('Refusing to replace generated output %s: it is a symbolic link or not a '
                     'regular file; remove it manually' % entry.name)
            found.append(Path(entry.path))
    return found


def shown_answer(body):
    """Return the lines of a sheet that show *body* as it is, whatever Markdown it has.

    In a code block no fence, comment or heading of one answer can change how the next one looks.
    The fence is longer than every run of backticks in the answer, so nothing in it closes the block.
    """
    if not body.strip():
        return ['(blank answer)' if body else '(empty answer)']
    fence = '`' * max(3, 1 + max(map(len, re.findall('`+', body)), default=0))
    return [fence + 'text', body.removesuffix('\n'), fence]


def put_back(out, work, names, reason):
    """Undo a replacement that stopped in the middle; the place of every file shows how far it came."""
    new, old = work / 'new', work / 'old'
    try:
        for name in names:
            if not (new / name).exists() and not (old / name).exists():
                (out / name).unlink(missing_ok=True)
        for path in sorted(old.iterdir()) if old.is_dir() else ():
            os.replace(path, out / path.name)
    except BaseException as exc:
        steps = recovery(out, work)
        if steps:
            raise OSError('%s; the files that were replaced could not be put back either (%s). %s'
                          % (reason, exc or type(exc).__name__, steps)) from exc


def recovery(out, work):
    """How a person gets the earlier files back from *work*, or '' when all of them are in *out* again."""
    old = work / 'old'
    try:
        found = sorted(path.name for path in old.iterdir()) if old.is_dir() else []
    except OSError as exc:
        found = ['not readable: %s' % exc]
    try:
        before = set(json.loads((work / 'before.json').read_text(encoding='utf-8')))
        added = [path.name for path in generated_outputs(out) if path.name not in before]
        rest = 'delete %s, which the earlier run did not have' % ', '.join(added) if added else ''
    except (OSError, ValueError, TypeError, UsageError):  # made by an earlier version, or damaged
        rest = 'check whether a generated file is there that the earlier run did not have' if found else ''
    if not found:
        return 'The earlier files are back in %s: %s' % (out, rest) if rest else ''
    return ('The earlier files, with the grades in them, are in %s (%s). Keep a copy of %s, then move them back to it '
            'over what is there%s. Only then delete %s' % (old, ', '.join(found), out, ', and ' + rest if rest else '',
                                                           work))


def write_outputs(out, sheets, documents, stale):
    """Write the generated files into *out* in place of those in *stale*, or leave *out* as it was.

    All files are finished before the first old one is moved, and the work directory gets another name when the last
    new one is in place. Only that name says that the replacement is complete: a rollback that fails can leave the
    directories as they are then. This covers errors and interrupts. After a kill the old files can be in the work
    directory, where interrupted_outputs() finds them.
    """
    existed = out.is_dir()
    out.mkdir(parents=True, exist_ok=True)
    work, done, names = None, None, []
    try:
        # Inside *out*, so that every move is a rename in one file system.
        work = Path(tempfile.mkdtemp(dir=out, prefix=SHEET_WORK))
        done = out / (SHEET_DONE + work.name[len(SHEET_WORK):])
        new, old = work / 'new', work / 'old'
        new.mkdir()
        old.mkdir()
        for name, text in sheets.items():
            (new / name).write_text(text, encoding='utf-8')
        for name, document in documents.items():
            save_json(new / name, document)
        save_json(work / 'before.json', [path.name for path in stale])
        names = [*sheets, *documents]
        for path in stale:
            os.replace(path, old / path.name)
        for name in names:
            os.replace(new / name, out / name)
        os.rename(work, done)
    except BaseException as exc:
        if done is not None and done.is_dir():  # interrupted behind the last step: there is nothing to undo
            remove_work(done)
            print('note: all new files were in place before the interrupt', file=sys.stderr)
            raise
        if work is not None:
            put_back(out, work, names, exc)
            shutil.rmtree(work, ignore_errors=True)
        if not existed:
            remove_created([out])
        raise
    remove_work(done)


def remove_work(done):
    """Delete the old files of a complete replacement; the name of the directory stays until all are gone."""
    shutil.rmtree(done, ignore_errors=True)
    if done.exists():
        print('note: the old files could not be deleted: ' + str(done), file=sys.stderr)


def interrupted_outputs(out):
    """(complete, message) for each work directory of an earlier grade-sheet --force that holds files it replaced."""
    for old in sorted(out.glob(SHEET_WORK + '*/old')):
        work = old.parent
        if not any(old.iterdir()):
            continue
        if work.name.startswith(SHEET_DONE):
            yield True, ('An earlier grade-sheet was interrupted while it deleted the old files. The new files are '
                         'complete. Some old ones are left in %s: delete that directory' % work)
        else:
            yield False, ('An earlier grade-sheet --force did not finish, and nothing proves that the files in %s '
                          'belong together. %s' % (out, recovery(out, work)))


def cmd_grade_sheet(args):
    exp_dir = Path(args.exp_dir).resolve()
    manifest, suite, suite_path, _, _ = load_experiment(exp_dir)
    verified_capture(exp_dir, suite_path)
    out = Path(args.out)
    if out.is_symlink():
        fail('Output directory must not be a symbolic link: ' + str(out))
    if out.exists() and not out.is_dir():
        fail('Output path must be a directory: ' + str(out))
    refuse_dirtying(ROOT, 'harness', out,
                    ['grades.json', 'key.json', *('sheet-' + case['id'] + '.md' for case in suite['cases'])])
    stale = []
    if out.is_dir() and any(out.iterdir()):
        for _, message in interrupted_outputs(out):
            fail(message)
        if not args.force:
            fail('Output directory is not empty: %s. Re-running would overwrite the sheets and any '
                 'grades already recorded in grades.json; pass --force to replace them' % out)
        # Every generated path is checked before any is replaced; unrelated files stay.
        stale = generated_outputs(out)
    key = blind_assignments(manifest, suite)
    binding = grading_digest(manifest, key)
    sheets = {}
    grades = {'schema_version': 1, 'grading_sha256': binding, 'values': list(GRADES), 'cases': {}}
    for case in suite['cases']:
        ids = [rid for rid, run in key.items() if run['case_id'] == case['id']]
        labels = ['C%d' % (i + 1) for i in range(len(case['criteria']))]
        lines = ['# Blind grading sheet: ' + case['id'], '',
                 'Grade each answer on every criterion as pass, fail, or abstain in',
                 '`grades.json`. Do not guess which arm produced an answer. Abstain when',
                 'the answer does not let you decide.', '', '## Criteria', '']
        lines += ['- %s: %s' % (label, text) for label, text in zip(labels, case['criteria'])]
        lines += ['', '## Answers', '']
        for rid in ids:
            # Re-verify path containment and the recorded hash at read time.
            body = vec.artifact(exp_dir, key[rid]['output'], allow_empty=True).read_text(encoding='utf-8')
            lines += ['### ' + rid, '', *shown_answer(body), '', '---', '']
        sheets['sheet-' + case['id'] + '.md'] = '\n'.join(lines)
        grades['cases'][case['id']] = {rid: {label: None for label in labels} for rid in ids}
    write_outputs(out, sheets, {'grades.json': grades, 'key.json': {
        'warning': 'Do not give this file to graders; it unblinds the sheets.',
        'grading_sha256': binding,
        'assignments': key_entries(key)}}, stale)
    excluded = [slot_key(run) for run in manifest['runs'] if not gradable(run)]
    print(json.dumps({'sheets': len(suite['cases']), 'gradable_runs': len(key),
                      'excluded_runs': [list(k) for k in excluded],
                      'note': 'Excluded runs are execution failures or contaminated sessions; '
                              'score reports them separately.'}, indent=2))
    return 0


# -------------------------------------------------------------------------- score

def criterion_outcome(on_grade, off_grade):
    if on_grade == 'pass' and off_grade == 'fail':
        return 'on_better'
    if on_grade == 'fail' and off_grade == 'pass':
        return 'off_better'
    if on_grade in ('pass', 'fail') and on_grade == off_grade:
        return 'tie'
    return 'unknown'


def critical_failure(grade_row, critical):
    """True after one recorded fail, which no missing grade can undo; else None while a grade is missing or abstain."""
    if grade_row is None:
        return None
    verdicts = [grade_row.get(label) for label in critical]
    if 'fail' in verdicts:
        return True
    return None if any(v != 'pass' for v in verdicts) else False


def set_mismatch(kind, found, expected):
    """Describe a set difference for a structural refusal, or return None when equal."""
    found, expected = set(found), set(expected)
    if found == expected:
        return None
    parts = []
    if expected - found:
        parts.append('missing: ' + ', '.join(sorted(expected - found)))
    if found - expected:
        parts.append('unexpected: ' + ', '.join(sorted(found - expected)))
    return '%s (%s)' % (kind, '; '.join(parts))


def validate_grades(grades, suite, derived):
    """Refuse a grades file whose shape does not match the suite and the blinded ids.

    Every suite case, every blinded id of that case, and every criterion label
    must be present; a value is pass, fail, abstain, or null. A deleted row or
    criterion is a structural error, never a silent unknown, so ungraded cells
    are counted exactly.
    """
    if grades.get('values') != list(GRADES):
        fail('grades.json values must be %s' % json.dumps(list(GRADES)))
    cases = grades.get('cases')
    if not isinstance(cases, dict):
        fail('grades.json cases must be an object keyed by case id')
    problem = set_mismatch('grades.json cases do not match the suite', cases, [c['id'] for c in suite['cases']])
    if problem:
        fail(problem)
    for case in suite['cases']:
        rows = cases[case['id']]
        if not isinstance(rows, dict):
            fail('grades.json rows for %s must be an object keyed by blinded id' % case['id'])
        rids = [rid for rid, run in derived.items() if run['case_id'] == case['id']]
        problem = set_mismatch('grades.json rows for %s do not match its blinded ids' % case['id'], rows, rids)
        if problem:
            fail(problem + '; keep every row and leave an ungraded cell null instead of deleting it')
        labels = ['C%d' % (i + 1) for i in range(len(case['criteria']))]
        for rid, row in rows.items():
            if not isinstance(row, dict):
                fail('grades.json row %s/%s must be an object keyed by criterion label' % (case['id'], rid))
            problem = set_mismatch('grades.json criteria for %s/%s do not match the suite' % (case['id'], rid),
                                   row, labels)
            if problem:
                fail(problem)
            for label, value in row.items():
                if value is not None and value not in GRADES:
                    fail('Invalid grade %r for %s/%s' % (value, rid, label))


def cmd_score(args):
    exp_dir = Path(args.exp_dir).resolve()
    manifest, suite, suite_path, _, _ = load_experiment(exp_dir)
    verified_capture(exp_dir, suite_path)
    grades_path = Path(args.grades)
    grades = vec.parse_object(vec.read_regular_bytes(grades_path))
    if grades.get('schema_version') != 1:
        fail('grades.json schema_version must be 1')
    key_path = grades_path.with_name('key.json') if args.key is None else Path(args.key)
    for complete, message in interrupted_outputs(grades_path.parent):
        if not complete:  # the grades that count can be the ones in there
            print('warning: ' + message, file=sys.stderr)
    key_document = vec.parse_object(vec.read_regular_bytes(key_path))
    key = key_document.get('assignments')
    # The key is never trusted: it must equal the assignments re-derived from
    # this experiment's manifest and seed, so a swapped or foreign key cannot
    # flip ON and OFF.
    derived = blind_assignments(manifest, suite)
    if key != key_entries(derived):
        fail('key.json does not match the blinded assignments derived from this experiment; '
             'regenerate it with grade-sheet or pass the original with --key')
    # The grades are bound to the suite, its prompts and the exact answers the grader saw,
    # so grades for another question or answer are refused even with a valid key.
    expected = grading_digest(manifest, derived)
    if grades.get('grading_sha256') != expected:
        fail("grades.json does not belong to this experiment: its grading_sha256 "
             "does not match the blinded answer set derived here; "
             "grade this experiment's own sheets")
    if key_document.get('grading_sha256') != expected:
        fail('key.json grading_sha256 does not match this experiment; regenerate it with grade-sheet')
    validate_grades(grades, suite, derived)
    by_slot = {slot_key(run): run for run in manifest['runs']}
    rid_by_slot = {(a['case_id'], a['trial'], a['condition']): rid for rid, a in key.items()}
    pairs = []
    totals = {'on_better': 0, 'off_better': 0, 'tie': 0, 'unknown': 0}
    execution_failures = {'on': 0, 'off': 0}
    contaminated = {'on': 0, 'off': 0}
    ungraded_cells = 0
    for case in suite['cases']:
        critical = critical_labels(case)
        labels = ['C%d' % (i + 1) for i in range(len(case['criteria']))]
        case_grades = grades['cases'][case['id']]
        for trial in range(1, suite['trials'] + 1):
            entry = {'case_id': case['id'], 'trial': trial, 'criteria': {},
                     'execution_status': {}, 'protocol_contamination': {},
                     'critical_failure': {}}
            rows = {}
            for condition in CONDITIONS:
                run = by_slot.get((case['id'], trial, condition))
                if run is None:
                    entry['execution_status'][condition] = 'missing'
                    entry['protocol_contamination'][condition] = None
                    rows[condition] = None
                    continue
                entry['execution_status'][condition] = run['execution_status']
                entry['protocol_contamination'][condition] = run.get('protocol_contamination')
                if run['execution_status'] != 'completed':
                    execution_failures[condition] += 1
                if 'protocol_contamination' in run:
                    contaminated[condition] += 1
                rid = rid_by_slot.get((case['id'], trial, condition))
                # validate_grades guaranteed a complete row for every gradable run.
                row = case_grades[rid] if rid and gradable(run) else None
                if row is not None:
                    ungraded_cells += sum(row[label] is None for label in labels)
                rows[condition] = row
            for label in labels:
                on_grade = rows['on'].get(label) if rows['on'] else None
                off_grade = rows['off'].get(label) if rows['off'] else None
                outcome = criterion_outcome(on_grade, off_grade)
                entry['criteria'][label] = outcome
                totals[outcome] += 1
            for condition in CONDITIONS:
                entry['critical_failure'][condition] = critical_failure(rows[condition], critical)
            pairs.append(entry)
    report = {'note': SCORE_NOTE, 'skill_revision': manifest['skill_revision'],
              'skill_revision_binding': manifest.get('skill_revision_binding', 'asserted'),
              'harness_revision': manifest.get('harness_revision'),
              'suite_sha256': manifest['suite_sha256'],
              'summary': {'pairs': len(pairs), 'criterion_outcomes': totals,
                          'execution_failures': execution_failures,
                          'contaminated_runs': contaminated, 'ungraded_cells': ungraded_cells},
              'pairs': pairs}
    print(json.dumps(report, indent=2))
    return 0


# ---------------------------------------------------------------------------- CLI

def build_parser():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--version', action='version', version=__version__)
    sub = parser.add_subparsers(dest='command', required=True)

    init = sub.add_parser('init', help='create an experiment directory')
    init.add_argument('exp_dir')
    init.add_argument('--suite', default=str(DEFAULT_SUITE))
    init.add_argument('--client', required=True)
    init.add_argument('--client-version', required=True)
    init.add_argument('--model', required=True)
    init.add_argument('--seed', type=int, required=True)
    init.add_argument('--workspace-revision', required=True,
                      help='identifier of the neutral workspace used by both arms')
    init.add_argument('--tool-permissions', required=True,
                      help='tool permission mode shared by both arms')
    init.add_argument('--skill-revision', default=None,
                      help='40-char SHA of the skill source in the evaluated plugin bundle; '
                           'without --skill-checkout it is recorded as asserted')
    init.add_argument('--skill-checkout', default=None,
                      help='clean checkout that the ON arm installs as a local marketplace; '
                           'its HEAD becomes skill_revision (binding: verified_checkout)')
    init.add_argument('--os', default=platform.platform())
    init.add_argument('--ros-distro', default=os.environ.get('ROS_DISTRO') or 'not installed')
    init.add_argument('--rmw', default=os.environ.get('RMW_IMPLEMENTATION') or 'not installed')
    init.set_defaults(func=cmd_init)

    add = sub.add_parser('add-run', help='record one finished session')
    add.add_argument('exp_dir')
    add.add_argument('--case', required=True)
    add.add_argument('--trial', type=int, required=True)
    add.add_argument('--condition', choices=CONDITIONS, required=True)
    add.add_argument('--trace', required=True, help='transcript/tool log; always required')
    add.add_argument('--output', default=None, help='final answer; required when completed')
    add.add_argument('--status', choices=STATUSES, default='completed')
    add.add_argument('--error', default=None)
    add.add_argument('--duration', type=float, default=None)
    add.add_argument('--skill-loaded', choices=('true', 'false', 'unknown'), default='unknown')
    add.add_argument('--session-id', default=None)
    add.add_argument('--contaminated', default=None,
                     help='reason the session broke protocol (e.g. read the rubric)')
    add.add_argument('--out-of-order', default=None,
                     help='reason this slot is recorded ahead of the frozen seeded order; '
                          'kept as protocol contamination')
    add.set_defaults(func=cmd_add_run)

    status = sub.add_parser('status', help='show progress and the next runs')
    status.add_argument('exp_dir')
    status.set_defaults(func=cmd_status)

    sheet = sub.add_parser('grade-sheet', help='write blinded grading sheets')
    sheet.add_argument('exp_dir')
    sheet.add_argument('--out', required=True)
    sheet.add_argument('--force', action='store_true',
                       help='replace the generated files (sheet-*.md, grades.json, key.json) in a '
                            'non-empty output directory, discarding recorded grades; unrelated '
                            'files are left in place')
    sheet.set_defaults(func=cmd_grade_sheet)

    score = sub.add_parser('score', help='combine grades into paired outcomes')
    score.add_argument('exp_dir')
    score.add_argument('--grades', required=True)
    score.add_argument('--key', default=None, help='defaults to key.json beside grades')
    score.set_defaults(func=cmd_score)
    return parser


def refuse_blank_values(args):
    """An unset shell variable gives an empty value; it must not count as an option that was left out."""
    for name, value in vars(args).items():
        if isinstance(value, str) and not value.strip():
            fail('%s must not be empty' % (name if name == 'exp_dir' else '--' + name.replace('_', '-')))


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        refuse_blank_values(args)
        return args.func(args)
    except UsageError as exc:
        print('error: ' + str(exc), file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, RecursionError, subprocess.SubprocessError) as exc:
        print('error: ' + str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
