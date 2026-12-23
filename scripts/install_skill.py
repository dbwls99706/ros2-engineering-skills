#!/usr/bin/env python3
"""Copy a knowledge-only skill into a client discovery directory.

Does not install Claude plugin hooks, grant permissions, or edit client settings.
For the full Claude plugin use the marketplace instructions in README.md.

Every installation records INSTALL_PROVENANCE.json: the source version and
commit, the installer version, and a SHA-256 digest of each installed file.
An installation is clean when that manifest is a valid schema-1 manifest of
this skill and every installed file matches it. Replacing an installation that
differs from its manifest, has an invalid manifest, or has none requires
--force --discard-local-changes. The manifest is a snapshot for detecting
accidental or local drift; it is not a signed attestation.
"""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import reprlib
import shutil
import stat
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import validate_skill as vs  # noqa: E402

INSTALLER_VERSION = '0.3.0'
NAME = 'ros2-engineering-skills'
PROVENANCE = 'INSTALL_PROVENANCE.json'
PROVENANCE_SCHEMA = 1
HASH_ALGORITHM = 'sha256'
CLIENT_DIRS = {'portable': '.agents', 'codex': '.agents', 'claude': '.claude',
               'cursor': '.cursor', 'gemini': '.gemini'}
BUNDLE = ('SKILL.md', 'LICENSE', 'README.md', 'requirements.txt',
          'references', 'scripts', 'agents', 'docs', 'evals', 'examples',
          'CONTRIBUTING.md', 'SECURITY.md', 'ROADMAP.md', 'CHANGELOG.md')
# One rule for what is copied, recorded in the manifest, counted as a dirty
# source and compared by --verify: editor backups and the output of running
# tools or tests (the names the repository's .gitignore treats as generated).
# A generated file that is copied and recorded but never compared would turn
# every such installation into drift.
IGNORES = ('__pycache__', '*.pyc', '.pytest_cache', '.coverage', '.DS_Store',
           '*.swp', '*.swo', '*~', '.mypy_cache', '.hypothesis', 'coverage.xml', 'htmlcov')
# Former names of the same rule.
COPY_IGNORES = DRIFT_IGNORES = IGNORES
DISCARD_HINT = 're-run with --force --discard-local-changes to replace it'
# Seconds for importing every staged script and starting each CLI with --help.
RUNTIME_CHECK_TIMEOUT = 20


def destination(client, project=None, home=None):
    base = Path(project) if project is not None else Path(home or Path.home())
    return base / CLIENT_DIRS[client] / 'skills' / NAME


def _identity(path):
    """(device, inode) of what path leads to, or None when nothing is there.

    A bind mount or another letter case gives one directory two names that no
    link explains; this pair is the same under each of them.
    """
    try:
        info = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return (info.st_dev, info.st_ino) if info.st_ino else None  # 0: a file system without inodes


def _linked_repository(source):
    """The directory that the .git file of a linked worktree names or a .git link leads to, or None.

    It holds the history, and it can lie in a target that the source is not in.
    Up to Python 3.13 Path.is_file() raises for a path in a directory that cannot
    be entered; os.path.isfile() says no.
    """
    entry = source / '.git'
    if os.path.isfile(entry):
        entry = source / os.fsdecode(entry.read_bytes()).split('\n', 1)[0].removeprefix('gitdir: ')
    elif not entry.is_symlink():
        return None
    repository = Path(os.path.realpath(entry))
    try:
        return repository if stat.S_ISDIR(os.stat(repository).st_mode) else None
    except PermissionError:
        return repository  # in a directory that cannot be entered; its path still says where
    except OSError:
        return None


def check_separate(source, target):
    """Refuse a target that is the source, lies inside it or contains it, under any name."""
    if '\n' in str(target):  # as in install.sh, where a shell would drop it at the end of a name
        raise ValueError('A target path with a newline in it is not supported')
    wrong = 'Target must be a separate skill directory named ' + NAME
    resolved = Path(os.path.realpath(target))  # Path.resolve() raises on a link loop up to Python 3.12
    if (target.name != NAME or resolved == source
            or resolved.is_relative_to(source) or source.is_relative_to(resolved)):
        raise ValueError(wrong)
    if target.is_symlink():
        return  # check_target refuses it, and a link to itself leads to nothing that can be compared
    here, there = _identity(source), _identity(resolved)
    if here is not None and here in map(_identity, (resolved, *resolved.parents)):
        raise ValueError(wrong + ': it is the source under another name, or lies inside it')
    if there is not None and there in map(_identity, source.parents):
        raise ValueError(wrong + ': it contains the source under another name')


def check_target(target, force):
    """Rechecked under the installer lock, before changing an existing target."""
    if target.is_symlink():
        raise ValueError('Refusing to replace a symlink; remove it explicitly first')
    if os.path.lexists(target / '.git'):  # a directory, or the file of a linked worktree
        raise ValueError('Refusing to replace the target: it holds a .git entry, so it is a Git checkout; '
                         'update that checkout with git pull or choose another target')
    if target.exists():
        if not force:
            raise ValueError('Target exists; use --force to replace a skill installation')
        if not target.is_dir() or not (target / 'SKILL.md').is_file():
            raise ValueError('Refusing to replace a target that is not a skill installation')


@contextmanager
def install_lock(parent):
    lock = parent / ('.' + NAME + '.install-lock')
    try:
        lock.mkdir(mode=0o700)
    except FileExistsError as exc:
        raise ValueError('Another installation or stale lock exists: ' + str(lock)) from exc
    try:
        yield
    finally:
        lock.rmdir()


# ------------------------------------------------------------------ provenance

def ignored(parts, patterns):
    return any(fnmatch.fnmatch(part, pattern) for part in parts for pattern in patterns)


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b''):
            digest.update(chunk)
    return digest.hexdigest()


def file_digests(root, patterns):
    """Hash regular files under root without following symlinks.

    Returns (digests, symlinks, other). A symlink is listed and never opened, so
    a link added to an installation cannot make this scanner read files outside
    it. Sockets, FIFOs, and devices are listed under ``other``.
    """
    root = Path(root)
    digests, symlinks, other = {}, [], []

    def walk(directory):
        with os.scandir(directory) as entries:
            listing = sorted(entries, key=lambda entry: entry.name)
        for entry in listing:
            path = Path(entry.path)
            parts = path.relative_to(root).parts
            relative = '/'.join(parts)
            if relative == PROVENANCE:
                continue
            # A symlink is drift even under an ignored name; check it first.
            if entry.is_symlink():
                symlinks.append(relative)
                continue
            if ignored(parts, patterns):
                continue
            mode = entry.stat(follow_symlinks=False).st_mode
            if stat.S_ISDIR(mode):
                walk(path)
            elif stat.S_ISREG(mode):
                digests[relative] = sha256_file(path)
            else:
                other.append(relative)

    walk(root)
    return dict(sorted(digests.items())), symlinks, other


def source_version(source):
    try:
        meta = vs.skill_frontmatter(Path(source) / 'SKILL.md')
    except ValueError as exc:
        raise ValueError('Source bundle failed validation: ' + str(exc)) from exc
    custom = meta.get('metadata')
    version = custom.get('version') if isinstance(custom, dict) else None
    if not isinstance(version, str) or not version.strip():
        raise ValueError('Source bundle has no version')
    return version


def copied_changes(porcelain):
    """Porcelain lines that describe bytes the installer would copy.

    ``git status --ignored`` lists ignored files too, so a regenerated
    ``evals/history/*.jsonl`` counts as dirty; an entry excluded by IGNORES
    (``__pycache__``, an editor backup, ``coverage.xml``) does not.
    """
    changes = []
    for line in str(porcelain).splitlines():
        if len(line) < 4:
            continue
        path = line[3:].split(' -> ')[-1].strip().strip('"').rstrip('/')
        if path and not ignored(path.split('/'), IGNORES):
            changes.append(line)
    return changes


def source_commit(source):
    """Return (commit, dirty) for a Git checkout, or (None, None) when unknown.

    ``dirty`` means the bytes the installer copies may differ from HEAD: it
    covers modified, untracked, and ignored files under the installed paths
    (BUNDLE), minus IGNORES, and ignores tests or CI configuration.
    """
    try:
        head = subprocess.run(['git', '-C', str(source), 'rev-parse', 'HEAD'],
                              capture_output=True, text=True, timeout=20)
        if head.returncode != 0:
            return None, None
        status = subprocess.run(['git', '-C', str(source), 'status', '--porcelain',
                                 '--ignored=matching', '--', *BUNDLE],
                                capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None, None
    commit = str(head.stdout).strip()
    if len(commit) != 40 or status.returncode != 0:
        return None, None
    return commit, bool(copied_changes(status.stdout))


def write_provenance(staging, source):
    digests, symlinks, other = file_digests(staging, IGNORES)
    if symlinks or other:
        raise ValueError('Staged bundle contains symlinks or special files: '
                         + ', '.join(symlinks + other))
    commit, dirty = source_commit(source)
    manifest = {
        'schema_version': PROVENANCE_SCHEMA,
        'hash_algorithm': HASH_ALGORITHM,
        'skill_name': NAME,
        'source_version': source_version(source),
        'source_commit': commit,
        'source_dirty': dirty,
        'installer': 'scripts/install_skill.py',
        'installer_version': INSTALLER_VERSION,
        'layout': 'knowledge-only',
        'installed_at': datetime.now(timezone.utc).replace(microsecond=0)
        .isoformat().replace('+00:00', 'Z'),
        'files': digests,
    }
    (Path(staging) / PROVENANCE).write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    return manifest


# ------------------------------------------------------------- manifest checks
#
# The manifest is part of the verdict, not only the files it lists. Every
# schema-1 manifest so far (installer 0.2.0 in releases 1.7.0 to 1.12.1, and
# 0.3.0) was written by write_provenance with the keys and value ranges checked
# below. Unknown keys are ignored, so a later writer may add fields.

SHA256_HEX = re.compile(r'[0-9a-f]{64}')
# Every value shown in a diagnostic is rendered through this bounded repr, so a
# manifest holding a multi-megabyte value still gives a short reason.
_SHOW = reprlib.Repr()
_SHOW.maxlevel = 2
_SHOW.maxstring = _SHOW.maxother = _SHOW.maxlong = 60
_SHOW.maxdict = _SHOW.maxlist = _SHOW.maxtuple = 3
SHOW_LIMIT = 80


def _show(value):
    text = _SHOW.repr(value)
    return text if len(text) <= SHOW_LIMIT else text[:SHOW_LIMIT - 3] + '...'


def _kind(value):
    """JSON type name. bool is a subclass of int, so it is tested first."""
    if value is None:
        return 'null'
    for name, types in (('boolean', bool), ('integer', int), ('number', float),
                        ('string', str), ('array', list), ('object', dict)):
        if isinstance(value, types):
            return name
    return type(value).__name__


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def identity_errors(manifest):
    """Problems that mean the manifest is not a schema-1 manifest of this skill.

    The one identity rule: --verify applies it first, install.sh imports it and
    install.ps1 mirrors it. bool is a subclass of int, so the version is
    compared by exact type and JSON true, 1.0 or "1" never count as schema 1.
    The name is compared exactly, without case folding or trimming.
    """
    if not isinstance(manifest, dict):
        return ['provenance manifest is not an object']
    errors = []
    if 'schema_version' not in manifest:
        errors.append('unsupported provenance schema: schema_version is missing')
    else:
        version = manifest['schema_version']
        if type(version) is not int or version != PROVENANCE_SCHEMA:
            errors.append('unsupported provenance schema: %s (%s; expected integer %d)'
                          % (_show(version), _kind(version), PROVENANCE_SCHEMA))
    if 'skill_name' not in manifest:
        errors.append('skill_name is missing')
    else:
        name = manifest['skill_name']
        if not isinstance(name, str) or name != NAME:
            errors.append('skill_name is %s (%s); expected %r' % (_show(name), _kind(name), NAME))
    return errors


_SCHEMA1_FIELDS = (
    ('source_version', _text, 'a non-empty string'),
    ('source_commit', lambda value: value is None or (isinstance(value, str) and len(value) == 40),
     'null or a 40-character commit'),
    ('source_dirty', lambda value: value is None or isinstance(value, bool), 'null or a boolean'),
    ('installer', _text, 'a non-empty string'),
    ('installer_version', _text, 'a non-empty string'),
    ('layout', lambda value: value == 'knowledge-only', "'knowledge-only'"),
    ('installed_at', _text, 'a non-empty string'),
)


def _file_table_errors(files):
    """At most two aggregated lines, so a large broken table stays readable."""
    if not isinstance(files, dict):
        return ['provenance file table is malformed: files is %s (%s); expected an object'
                % (_show(files), _kind(files))]
    bad_path, bad_digest = [], []
    for key, value in files.items():
        if (key == PROVENANCE or '\x00' in key
                or any(part in ('', '.', '..') for part in key.split('/'))):
            bad_path.append(key)
        if not isinstance(value, str) or not SHA256_HEX.fullmatch(value):
            bad_digest.append(key)
    errors = []
    for label, keys in (('an invalid path', bad_path), ('an invalid sha256 digest', bad_digest)):
        if keys:
            errors.append('provenance file table is malformed: %d %s with %s (first: %s)'
                          % (len(keys), 'entry' if len(keys) == 1 else 'entries', label,
                             _show(keys[0])))
    return errors


def manifest_errors(manifest):
    """Every problem of a manifest; [] means a valid schema-1 manifest of this skill.

    Identity comes first. When it fails, no other field is judged: only a
    schema-1 manifest of this skill defines them.
    """
    errors = identity_errors(manifest)
    if errors:
        return errors
    algorithm = manifest.get('hash_algorithm')
    if 'hash_algorithm' not in manifest:
        errors.append('unsupported hash algorithm: hash_algorithm is missing')
    elif algorithm != HASH_ALGORITHM:
        errors.append('unsupported hash algorithm: %s (%s; expected %r)'
                      % (_show(algorithm), _kind(algorithm), HASH_ALGORITHM))
    for key, valid, expected in _SCHEMA1_FIELDS:
        if key not in manifest:
            errors.append(key + ' is missing')
        elif not valid(manifest[key]):
            errors.append('%s is %s (%s); expected %s'
                          % (key, _show(manifest[key]), _kind(manifest[key]), expected))
    if 'files' not in manifest:
        errors.append('provenance file table is malformed: files is missing')
    else:
        errors.extend(_file_table_errors(manifest['files']))
    return errors


def foreign_skill(manifest):
    """The other skill that an otherwise valid schema-1 manifest names, else None.

    Only a well-formed record of another skill qualifies: every check passes
    except skill_name, and that name follows the skill naming rule that
    validate_skill enforces (1-64 lowercase kebab-case characters, from the
    Agent Skills specification). An empty, blank or newline-terminated name,
    or this skill's name in other letter case, is damage to this skill's own
    manifest instead.
    """
    if not isinstance(manifest, dict):
        return None
    name = manifest.get('skill_name')
    if (not isinstance(name, str) or name == NAME or not 1 <= len(name) <= 64
            or not vs.NAME.fullmatch(name)):
        return None
    return name if not manifest_errors(dict(manifest, skill_name=NAME)) else None


def _fold(key):
    # Character-wise simple upper-casing, as .NET OrdinalIgnoreCase compares.
    return ''.join(char.upper() if len(char.upper()) == 1 else char for char in key)


def _top_level_key_errors(pairs):
    errors = []
    if any(key == '' for key, _ in pairs):
        errors.append('provenance manifest has an empty key')
    seen = {}
    for key, _ in pairs:
        first = seen.setdefault(_fold(key), key)
        if first != key:
            errors.append('provenance manifest has keys that differ only in case: %s and %s'
                          % (_show(first), _show(key)))
            break
    return errors


def read_manifest(path):
    """Return (manifest, errors) for the manifest file at path.

    manifest is None when the file cannot be read as JSON at all: a symlink
    (never followed), anything but a regular file (a FIFO is never opened),
    undecodable or too deeply nested JSON (RecursionError, not a traceback), or
    a top-level object with an empty key or with keys that differ only in
    letter case. No writer emits such keys and PowerShell's ConvertFrom-Json
    refuses them, so --verify, install.sh and install.ps1 all refuse them.
    An exactly repeated key keeps its last value, as in PowerShell. Otherwise
    errors are manifest_errors(manifest).
    """
    path = Path(path)
    if path.is_symlink():
        return None, ['provenance manifest is a symlink']
    if not path.is_file():
        return None, ['provenance manifest is not a regular file']
    objects = []

    def keep_pairs(pairs):
        value = dict(pairs)
        objects.append((value, pairs))
        return value

    try:
        manifest = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=keep_pairs)
    except (OSError, ValueError, RecursionError) as exc:
        detail = str(exc) or type(exc).__name__
        if len(detail) > 200:
            detail = detail[:197] + '...'
        return None, ['unreadable provenance manifest: ' + detail]
    # The decoder completes the outermost object last.
    if isinstance(manifest, dict) and objects and objects[-1][0] is manifest:
        problems = _top_level_key_errors(objects[-1][1])
        if problems:
            return None, problems
    return manifest, manifest_errors(manifest)


def load_provenance(target):
    """Return (manifest, None, []) or (None, reason, manifest_errors).

    manifest_errors is empty only when there is no manifest at all, so a caller
    can tell a broken manifest from an installation without one.
    """
    path = Path(target) / PROVENANCE
    if not os.path.lexists(path):
        return None, 'no provenance manifest', []
    manifest, errors = read_manifest(path)
    if errors:
        return None, '; '.join(errors), errors
    return manifest, None, []


def drift_report(target):
    """Compare an installation with its manifest. Never follows symlinks.

    'clean' needs a valid schema-1 manifest of this skill and matching files.
    'drifted' means file changes under a valid manifest. 'unverified' covers a
    missing or invalid manifest (the latter listed in manifest_errors, with the
    files left uncompared) and a target that is absent or a symlink.
    """
    target = Path(target)
    report = {'target': str(target)}
    if target.is_symlink():
        # Never verified through the link: name the real directory so the
        # caller can re-run against it (a ~/.claude/skills alias is common).
        try:
            resolved = str(target.resolve(strict=True))
        except (OSError, RuntimeError):  # RuntimeError: a link loop, up to Python 3.12
            resolved = None
        report.update(status='unverified', reason='target is a symlink', resolved=resolved,
                      hint='re-run --verify with the resolved path')
        return report
    if not target.is_dir():
        report.update(status='unverified', reason='target does not exist')
        return report
    manifest, reason, errors = load_provenance(target)
    if manifest is None:
        # An invalid manifest is never compared with the files: its table is
        # not trusted, and its problems are not local file changes.
        report.update(status='unverified', reason=reason)
        if errors:
            report['manifest_errors'] = errors
        return report
    digests, symlinks, other = file_digests(target, IGNORES)
    # The recorded table is read through the same rule, so a generated file
    # that an older installer copied and recorded is not reported missing.
    recorded = {path: digest for path, digest in manifest['files'].items()
                if not ignored(path.split('/'), IGNORES)}
    modified = sorted(p for p in recorded if p in digests and digests[p] != recorded[p])
    missing = sorted(p for p in recorded if p not in digests)
    added = sorted(p for p in digests if p not in recorded)
    drifted = bool(modified or missing or added or symlinks or other)
    report.update(
        status='drifted' if drifted else 'clean',
        source_version=manifest.get('source_version'),
        source_commit=manifest.get('source_commit'),
        source_dirty=manifest.get('source_dirty'),
        installer_version=manifest.get('installer_version'),
        installed_at=manifest.get('installed_at'),
        modified=modified, missing=missing, added=added, symlinks=symlinks, other=other,
    )
    return report


def refuse_drift(target, discard):
    """Refuse to replace an installation unless it is clean or discard is set.

    A manifest that is a valid record of another skill is refused even with
    discard: like install.sh and install.ps1, this installer replaces only its
    own skill, so that directory has to be removed by hand.
    """
    report = drift_report(target)
    if report['status'] == 'clean':
        return report
    if report.get('manifest_errors'):
        manifest, _ = read_manifest(Path(target) / PROVENANCE)
        other = foreign_skill(manifest)
        if other is not None:
            raise ValueError('Provenance manifest names another skill (' + _show(other)
                             + '); refusing to replace it even with --discard-local-changes; '
                             'remove it explicitly')
        if discard:
            return report
        raise ValueError('Installed skill has an invalid provenance manifest (' + report['reason']
                         + '); its files were not compared; ' + DISCARD_HINT)
    if discard:
        return report
    if report['status'] == 'unverified':
        raise ValueError('Installed skill cannot be verified (' + report['reason']
                         + '); local edits may be lost; ' + DISCARD_HINT)
    details = '; '.join(key + ': ' + ', '.join(report[key])
                        for key in ('modified', 'missing', 'added', 'symlinks', 'other')
                        if report[key])
    raise ValueError('Installed skill differs from its provenance manifest ('
                     + details + '); ' + DISCARD_HINT)


# ---------------------------------------------------------------- runtime check

# Run in a fresh interpreter with -c, so the installer's own scripts directory
# is not on sys.path and cannot mask a module missing from the staged copy.
# Imports every staged script; a script that has a __main__ guard and builds
# an argparse.ArgumentParser is also started with --help and must exit 0.
# Hooks read stdin and take no --help, so they are imported only; an import
# wrapped in "except ImportError" is optional and never forced. Standard
# streams point at os.devnull; the JSON list of failures goes to a duplicate
# of the original stdout.
RUNTIME_CHECK = r'''
import ast
import json
import os
import runpy
import sys

scripts = sys.argv[1]
report = os.fdopen(os.dup(1), "w", encoding="utf-8")
null = os.open(os.devnull, os.O_RDWR)
for fd in (0, 1, 2):
    os.dup2(null, fd)
sys.path.insert(0, scripts)
failures = []


def fail(name, text):
    failures.append("scripts/%s: %s" % (name, text if len(text) <= 300 else text[:297] + "..."))


def describe(exc):
    return "%s: %s" % (type(exc).__name__, exc)


def is_main_guard(node):
    if not (isinstance(node, ast.If) and isinstance(node.test, ast.Compare)):
        return False
    test = node.test
    if len(test.ops) != 1 or not isinstance(test.ops[0], ast.Eq):
        return False
    sides = [test.left, test.comparators[0]]
    return (any(isinstance(s, ast.Name) and s.id == "__name__" for s in sides)
            and any(isinstance(s, ast.Constant) and s.value == "__main__" for s in sides))


def is_cli(tree):
    if not any(is_main_guard(node) for node in tree.body):
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if ((isinstance(func, ast.Attribute) and func.attr == "ArgumentParser")
                    or (isinstance(func, ast.Name) and func.id == "ArgumentParser")):
                return True
    return False


for name in sorted(os.listdir(scripts)):
    path = os.path.join(scripts, name)
    if not name.endswith(".py") or not os.path.isfile(path):
        continue
    try:
        with open(path, "rb") as handle:
            tree = ast.parse(handle.read(), path)
        __import__(name[:-3])
    except BaseException as exc:
        fail(name, describe(exc))
        continue
    if not is_cli(tree):
        continue
    sys.argv = [path, "--help"]
    try:
        runpy.run_path(path, run_name="__main__")
    except SystemExit as exc:
        if exc.code not in (0, None):
            fail(name, "--help exited with %r" % (exc.code,))
    except BaseException as exc:
        fail(name, "--help: " + describe(exc))
    else:
        fail(name, "--help returned without exiting")

report.write(json.dumps(failures))
report.flush()
'''


def check_runtime(stage, timeout=RUNTIME_CHECK_TIMEOUT):
    """Failures of importing the staged scripts and starting their CLIs.

    Returns a list of one-line failures; [] passes. A bundle without scripts/
    has nothing to run. A check that cannot run, times out, or gives no
    usable report fails, so an unchecked bundle is never accepted.
    """
    scripts = Path(stage) / 'scripts'
    if not scripts.is_dir():
        return []
    with tempfile.TemporaryDirectory(prefix='skill-runtime-check-') as neutral:
        try:
            result = subprocess.run(
                [sys.executable, '-B', '-E', '-c', RUNTIME_CHECK, str(scripts)],
                cwd=neutral, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return ['the runtime check did not finish within %d s' % timeout]
        except OSError as exc:
            return ['the runtime check could not run: ' + str(exc)]
    try:
        failures = json.loads(result.stdout)
    except (TypeError, ValueError):
        failures = None
    if (result.returncode != 0 or not isinstance(failures, list)
            or not all(isinstance(item, str) for item in failures)):
        detail = str(result.stderr or '').strip()[-300:]
        return ['the runtime check gave no usable report' + (': ' + detail if detail else '')]
    return failures


# --------------------------------------------------------------------- install

def install(source, target, force=False, dry_run=False, discard_local_changes=False):
    source = Path(source).resolve()
    target = Path(target).expanduser().absolute()

    def guard():
        check_separate(source, target)
        check_target(target, force)
        if force and target.exists():
            # The source or its repository can be mounted somewhere below the target, where
            # no parent of it shows that; deleting the old skill would go through.
            below = {_identity(folder) for folder, _, _ in os.walk(target)} - {None}
            if _identity(source) in below:
                raise ValueError('Refusing to replace the target: the source is mounted inside it')
            repository = _linked_repository(source)
            if repository is not None and (
                    repository.is_relative_to(os.path.realpath(target))
                    or not below.isdisjoint(map(_identity, filter(os.path.isdir, (repository, *repository.parents))))):
                raise ValueError('Refusing to replace the target: it contains the repository of the source, '
                                 + str(repository))
            refuse_drift(target, discard_local_changes)

    guard()
    for relative in BUNDLE:
        entry = source / relative
        if not entry.exists():
            raise ValueError('Incomplete source bundle: ' + relative)
        candidates = [entry, *entry.rglob('*')] if entry.is_dir() else [entry]
        if any(item.is_symlink() for item in candidates):
            raise ValueError('Copy installation requires a bundle without nested symlinks')
    if dry_run:
        return {'status': 'dry-run', 'target': str(target), 'layout': 'knowledge-only',
                'files': list(BUNDLE), 'provenance': PROVENANCE}
    target.parent.mkdir(parents=True, exist_ok=True)
    # Validate in a sibling staging directory before touching an existing install.
    # Backup rename allows restoration if the final rename fails.
    with install_lock(target.parent), tempfile.TemporaryDirectory(prefix='.skill-install-', dir=target.parent) as tmp:
        guard()
        staging = Path(tmp) / NAME
        staging.mkdir()
        for relative in BUNDLE:
            entry, dest = source / relative, staging / relative
            if entry.is_dir():
                shutil.copytree(entry, dest, ignore=shutil.ignore_patterns(*IGNORES))
            else:
                shutil.copy2(entry, dest)
        # The manifest is part of the installation, so the validator sees the
        # final staged tree including it.
        manifest = write_provenance(staging, source)
        # The reader must accept what the writer wrote.
        _, problems = read_manifest(staging / PROVENANCE)
        if problems:
            raise ValueError('Written provenance manifest is invalid: ' + '; '.join(problems))
        validator = source / 'scripts/validate_skill.py'
        result = subprocess.run(
            [sys.executable, str(validator), '--root', str(staging), '--installed', '--portable'],
            text=True, capture_output=True, timeout=20,
        )
        if result.returncode != 0:
            raise ValueError('Staged skill failed validation: ' + result.stdout + result.stderr)
        report = json.loads(result.stdout)
        if not isinstance(report, dict) or report.get('status') != 'pass':
            raise ValueError('Staged skill failed validation: unrecognized report')
        # The validator checks the files SKILL.md names; this starts the code.
        failures = check_runtime(staging)
        if failures:
            raise ValueError('Staged skill failed runtime check: ' + '; '.join(failures))
        guard()  # again, because building the copy took a while
        # Keep the backup OUTSIDE TemporaryDirectory. If final rename and
        # rollback both fail, automatic staging cleanup must never erase it.
        backup_root = None
        backup = None
        if force and target.exists():
            backup_root = Path(tempfile.mkdtemp(prefix='.skill-backup-', dir=target.parent))
            backup = backup_root / 'previous'
            try:
                target.rename(backup)
            except OSError:
                backup_root.rmdir()
                raise
        try:
            staging.rename(target)
        except OSError as install_error:
            if backup is not None:
                try:
                    backup.rename(target)
                except OSError as restore_error:
                    raise OSError('Installation and rollback failed; previous installation '
                                  f'preserved at {backup}: {restore_error}') from install_error
                backup_root.rmdir()
            raise
        retained_backup = None
        if backup_root is not None:
            try:
                shutil.rmtree(backup_root)
            except OSError:
                # Installation succeeded; a cleanup failure is not a rollback.
                retained_backup = str(backup_root)
    report = {'status': 'installed', 'target': str(target), 'layout': 'knowledge-only',
              'hooks_installed': False, 'provenance': PROVENANCE,
              'source_version': manifest['source_version'],
              'source_commit': manifest['source_commit'],
              'installer_version': INSTALLER_VERSION}
    if retained_backup is not None:
        report['backup_retained'] = retained_backup
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--version', action='version', version=INSTALLER_VERSION)
    parser.add_argument('--client', choices=tuple(CLIENT_DIRS), default='portable')
    parser.add_argument('--project', type=Path, help='project root; omitted means user scope')
    parser.add_argument('--target', type=Path, help='explicit final skill directory')
    parser.add_argument('--force', action='store_true')
    parser.add_argument('--discard-local-changes', action='store_true',
                        help='with --force: replace an installation that differs from its '
                             'provenance manifest or has none')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--verify', action='store_true',
                        help='report whether an installation has a valid provenance manifest '
                             'of this skill and matches it; exit 0 only when clean')
    parser.add_argument('--check-runtime', type=Path, metavar='PATH',
                        help='import every script of the bundle at PATH and start each '
                             'command-line tool with --help; exit 0 only when all start '
                             '(install.sh and install.ps1 run this on their staged copy)')
    args = parser.parse_args(argv)
    if args.target and args.project:
        parser.error('--target and --project are mutually exclusive')
    if args.discard_local_changes and not args.force:
        parser.error('--discard-local-changes requires --force')
    if args.verify and (args.force or args.dry_run or args.discard_local_changes):
        parser.error('--verify cannot be combined with --force, --dry-run, or --discard-local-changes')
    if args.check_runtime is not None and (args.verify or args.force or args.dry_run
                                           or args.target or args.project):
        parser.error('--check-runtime cannot be combined with --verify, --force, --dry-run, '
                     '--target, or --project')
    if args.check_runtime is not None:
        bundle = args.check_runtime.expanduser().absolute()
        try:
            found = stat.S_ISDIR(os.stat(bundle / 'scripts').st_mode)
        except (FileNotFoundError, NotADirectoryError):
            found = False
        except OSError as exc:  # a directory that cannot be opened was not checked
            print(json.dumps({'status': 'error', 'target': str(bundle), 'error': str(exc)}, indent=2))
            return 1
        if not found:
            print(json.dumps({'status': 'skipped', 'target': str(bundle),
                              'reason': 'no scripts/ directory'}, indent=2))
            return 0
        failures = check_runtime(bundle)
        print(json.dumps({'status': 'fail' if failures else 'pass', 'target': str(bundle),
                          'failures': failures}, indent=2))
        return int(bool(failures))
    target = args.target or destination(args.client, args.project)
    try:
        if args.verify:
            result = drift_report(Path(target).expanduser().absolute())
            print(json.dumps(result, indent=2))
            return int(result['status'] != 'clean')
        result = install(Path(__file__).resolve().parents[1], target, args.force, args.dry_run,
                         args.discard_local_changes)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(json.dumps({'status': 'error', 'error': str(exc)}))
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
