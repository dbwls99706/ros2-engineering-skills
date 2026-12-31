"""Tests for the portable checkout installers."""

import atexit
import functools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from tests.doc_markdown import prose, read

ROOT = Path(__file__).resolve().parents[1]
INSTALL_SH = ROOT / 'install.sh'
INSTALL_PS1 = ROOT / 'install.ps1'
# Shared with tests/test_portable_installer.py and the windows-installer job.
IDENTITY_CASES = json.loads((ROOT / 'tests/provenance_identity_cases.json')
                            .read_text(encoding='utf-8'))['cases']
PWSH = shutil.which('pwsh')
needs_pwsh = pytest.mark.skipif(PWSH is None, reason='requires PowerShell 7 (pwsh)')


CHECKOUT_IGNORES = shutil.ignore_patterns('.git', '.venv', 'venv', '__pycache__', '.pytest_cache',
                                          '.mypy_cache', '.coverage*', '.hypothesis', 'htmlcov')


@functools.lru_cache(maxsize=None)
def _source():
    """A copy of this checkout that the installers are run from.

    Test files run in several processes, and tar fails on a file or directory
    that another one changes while it is read (`.hypothesis`, `.pytest_cache`).
    """
    parent = tempfile.mkdtemp(prefix='installer-source-')
    atexit.register(shutil.rmtree, parent, ignore_errors=True)
    copy = Path(parent).resolve() / 'checkout'
    shutil.copytree(ROOT, copy, ignore=CHECKOUT_IGNORES)
    return copy


def _run(*args, script=None, env=None, cwd=None):
    return subprocess.run(
        ['bash', str(script or _source() / 'install.sh'), *map(str, args)],
        capture_output=True,
        text=True,
        env=env,
        cwd=cwd,
    )


def test_help():
    result = _run('--help')
    assert result.returncode == 0
    assert '--target PATH' in result.stdout
    assert '--dry-run' in result.stdout


def test_dry_run_does_not_create_target(tmp_path):
    target = tmp_path / 'skill'
    result = _run('--target', target, '--dry-run')
    assert result.returncode == 0
    assert 'mode=copy' in result.stdout
    assert not target.exists()


def test_copy_install(tmp_path):
    target = tmp_path / 'skill'
    result = _run('--target', target)
    assert result.returncode == 0, result.stderr
    assert (target / 'SKILL.md').is_file()
    assert (target / 'references').is_dir()
    assert not (target / '.git').exists()


def test_existing_target_requires_force(tmp_path):
    target = tmp_path / 'skill'
    target.mkdir()
    result = _run('--target', target)
    assert result.returncode == 1
    assert 'target already exists' in result.stderr


def _fake_install(target, name='ros2-engineering-skills', references=True):
    """A previous installation: SKILL.md naming the skill plus references/."""
    target.mkdir(parents=True, exist_ok=True)
    (target / 'SKILL.md').write_text(f'---\nname: {name}\n---\n', encoding='utf-8')
    if references:
        (target / 'references').mkdir(exist_ok=True)
    stale = target / 'stale.txt'
    stale.write_text('stale', encoding='utf-8')
    return stale


def test_force_replaces_existing_target(tmp_path):
    # A custom directory name stays supported: the structure is what counts.
    target = tmp_path / 'skill'
    stale = _fake_install(target)
    result = _run('--target', target, '--force')
    assert result.returncode == 0, result.stderr
    assert not stale.exists()
    assert (target / 'SKILL.md').is_file()


def test_force_replaces_a_knowledge_only_install_with_provenance(tmp_path):
    target = tmp_path / 'ros2-engineering-skills'
    stale = _fake_install(target)
    (target / 'INSTALL_PROVENANCE.json').write_text(
        '{"schema_version": 1, "skill_name": "ros2-engineering-skills"}', encoding='utf-8')
    result = _run('--target', target, '--force')
    assert result.returncode == 0, result.stderr
    assert not stale.exists()


REFUSED = 'refusing to replace'


def _assert_refused(result, reason):
    assert result.returncode == 1, result.stdout
    assert REFUSED in result.stderr and reason in result.stderr


def test_force_never_deletes_client_configuration_directories(tmp_path):
    # ~/.claude, ~/.claude/skills and friends are protected even when empty or
    # when a stray SKILL.md would otherwise make them look like an install.
    home = tmp_path / 'home'
    env = {**os.environ, 'HOME': str(home)}
    (home / '.claude' / 'skills' / 'other').mkdir(parents=True)
    (home / '.claude' / 'skills' / 'other' / 'SKILL.md').write_text(
        '---\nname: other\n---\n', encoding='utf-8')
    (home / '.claude' / 'settings.json').write_text('{}', encoding='utf-8')
    (home / '.codex' / 'skills').mkdir(parents=True)  # empty skills parent
    (tmp_path / 'skills').mkdir()  # a skills/ parent outside HOME, also empty
    _fake_install(home / '.claude')  # even a SKILL.md there must not help
    for target in (home / '.claude', home / '.claude' / 'skills', home / '.codex' / 'skills',
                   home / '.codex', tmp_path / 'skills'):
        for extra in ((), ('--dry-run',)):
            result = subprocess.run(['bash', str(_source() / 'install.sh'), '--target', str(target), '--force', *extra],
                                    capture_output=True, text=True, env=env)
            _assert_refused(result, 'client configuration directory')
    assert (home / '.claude' / 'settings.json').read_text(encoding='utf-8') == '{}'
    assert (home / '.claude' / 'skills' / 'other' / 'SKILL.md').is_file()
    assert (home / '.codex' / 'skills').is_dir()


def test_force_never_deletes_a_directory_that_is_not_this_skill(tmp_path):
    other = tmp_path / 'other'
    _fake_install(other, name='other')
    empty = tmp_path / 'ros2-engineering-skills'
    empty.mkdir()
    no_refs = tmp_path / 'norefs'
    _fake_install(no_refs, references=False)
    afile = tmp_path / 'notes.txt'
    afile.write_text('keep', encoding='utf-8')
    for target in (other, empty, no_refs, afile):
        for extra in ((), ('--dry-run',)):
            _assert_refused(_run('--target', target, '--force', *extra),
                            'not an existing ros2-engineering-skills installation')
    assert (other / 'SKILL.md').is_file() and (other / 'stale.txt').is_file()
    assert empty.is_dir() and (no_refs / 'stale.txt').is_file()
    assert afile.read_text(encoding='utf-8') == 'keep'


# Manifests that must never authorise deleting the directory: another skill,
# an unsupported or mistyped schema version (a string "1" or JSON true equals
# 1 under loose comparison), a top level that is not one object (PowerShell's
# ConvertFrom-Json unrolls a one-element array into its object), and identity
# keys in other letter case. The table is shared with install.ps1's job.
REFUSED_MANIFESTS = tuple(case['text'] for case in IDENTITY_CASES
                          if 'text' in case and not case['accept'])


def test_shared_case_table_keeps_every_earlier_refusal():
    # The ten manifests this file listed before the table existed.
    earlier = (
        '{"schema_version": 1, "skill_name": "other"}',
        '{"skill_name": "ros2-engineering-skills"}',
        '{"schema_version": 2, "skill_name": "ros2-engineering-skills"}',
        '{"schema_version": "1", "skill_name": "ros2-engineering-skills"}',
        '{"schema_version": true, "skill_name": "ros2-engineering-skills"}',
        '{"schema_version": 1.0, "skill_name": "ros2-engineering-skills"}',
        '[{"schema_version": 1, "skill_name": "ros2-engineering-skills"}]',
        '[]',
        '{not json',
        '',
    )
    assert set(earlier) <= set(REFUSED_MANIFESTS)
    kinds = {case.get('kind', 'text') for case in IDENTITY_CASES}
    assert kinds == {'text', 'directory', 'symlink', 'dangling-symlink', 'junction'}


def test_force_refuses_a_provenance_manifest_for_another_skill(tmp_path):
    target = tmp_path / 'ros2-engineering-skills'
    _fake_install(target)
    for manifest in REFUSED_MANIFESTS:
        (target / 'INSTALL_PROVENANCE.json').write_text(manifest, encoding='utf-8')
        for extra in ((), ('--dry-run',)):
            result = _run('--target', target, '--force', *extra)
            assert result.returncode == 1, (manifest, extra, result.stdout)
            assert 'provenance manifest' in result.stderr, manifest
    assert (target / 'stale.txt').is_file()


def test_powershell_installer_pins_the_same_provenance_schema():
    # install.ps1 cannot import install_skill.py; keep its constant in step.
    import re
    import sys
    sys.path.insert(0, str(ROOT / 'scripts'))
    try:
        import install_skill
    finally:
        sys.path.pop(0)
    match = re.search(r'^\s*\$ProvenanceSchema\s*=\s*(\d+)\s*$',
                      INSTALL_PS1.read_text(encoding='utf-8'), re.MULTILINE)
    assert match, 'install.ps1 must declare $ProvenanceSchema'
    assert int(match.group(1)) == install_skill.PROVENANCE_SCHEMA


def test_powershell_installer_needs_the_python_the_readme_requires():
    import re
    needed = re.search(r'^\s*\$MinimumPython\s*=\s*\'(\d+\.\d+)\'\s*$',
                       INSTALL_PS1.read_text(encoding='utf-8'), re.MULTILINE)
    assert needed, 'install.ps1 must declare $MinimumPython'
    assert re.search(r'Python (\d+\.\d+)\+ is required', prose(read('README.md'))).group(1) == needed.group(1)


def test_shell_installer_needs_the_python_the_readme_requires():
    import re
    needed = re.search(r'^MINIMUM_PYTHON="(\d+\.\d+)"$',
                       INSTALL_SH.read_text(encoding='utf-8'), re.MULTILINE)
    assert needed, 'install.sh must declare MINIMUM_PYTHON'
    assert re.search(r'Python (\d+\.\d+)\+ is required', prose(read('README.md'))).group(1) == needed.group(1)


def test_link_install(tmp_path):
    target = tmp_path / 'skill'
    result = _run('--target', target, '--link')
    assert result.returncode == 0, result.stderr
    assert target.is_symlink()
    assert target.resolve() == _source()


def test_unsafe_target_is_rejected():
    result = _run('--target', '/')
    assert result.returncode == 2
    assert 'refusing unsafe target' in result.stderr


def test_target_inside_checkout_is_rejected():
    target = _source() / 'nested-install-target'
    result = _run('--target', target)
    assert result.returncode == 2
    assert 'refusing unsafe target' in result.stderr
    assert not target.exists()


def test_unknown_option_is_rejected():
    result = _run('--unknown')
    assert result.returncode == 2
    assert 'unknown option' in result.stderr


def test_symlink_target_is_never_replaced(tmp_path):
    real = tmp_path / 'real'
    real.mkdir()
    (real / 'marker.txt').write_text('keep', encoding='utf-8')
    link = tmp_path / 'link'
    link.symlink_to(real, target_is_directory=True)
    for args in (('--force',), (), ('--link', '--force'), ('--force', '--dry-run')):
        result = _run('--target', link, *args)
        assert result.returncode == 1, args
        assert 'symbolic link' in result.stderr
        assert str(real.resolve()) in result.stderr
        assert link.is_symlink()
        assert (real / 'marker.txt').read_text(encoding='utf-8') == 'keep'
    assert 'never replaced' in _run('--help').stdout


def test_link_install_explains_possible_hook_registration(tmp_path):
    target = tmp_path / 'skill'
    result = _run('--target', target, '--link')
    assert result.returncode == 0, result.stderr
    assert 'may register its SessionStart, PreToolUse and Stop' in result.stdout
    assert 'does not configure hooks' in result.stdout
    assert 'may register' not in _run('--target', tmp_path / 'copy').stdout


def test_bundled_scripts_with_a_shebang_are_executable():
    # SKILL.md tells agents to call the tools by absolute path.
    for script in sorted((ROOT / 'scripts').glob('*.py')):
        if script.read_text(encoding='utf-8').startswith('#!'):
            assert os.access(script, os.X_OK), script.name


def test_install_files_are_present_and_documented():
    assert os.access(INSTALL_SH, os.X_OK)
    powershell = INSTALL_PS1.read_text(encoding='utf-8')
    required = ('[CmdletBinding()]', '$Target', '$Link', '$Force', '$DryRun', 'ReparsePoint')
    for token in required:
        assert token in powershell


def test_missing_target_argument_is_rejected():
    result = _run('--target')
    assert result.returncode == 2
    assert 'requires a path' in result.stderr


def test_source_frontmatter_value_that_cannot_build_is_rejected_without_traceback(tmp_path):
    # A SKILL.md value PyYAML fails to build (KeyError for `!!bool maybe`) is a
    # validation failure of the source bundle, reported as JSON, not a traceback.
    source = tmp_path / 'source'
    for name in ('LICENSE', 'README.md', 'requirements.txt', 'CONTRIBUTING.md', 'SECURITY.md',
                 'ROADMAP.md', 'CHANGELOG.md'):
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_text('# fixture\n', encoding='utf-8')
    for name in ('references', 'agents', 'docs', 'evals', 'examples'):
        (source / name).mkdir()
        (source / name / 'fixture.md').write_text('# fixture\n', encoding='utf-8')
    (source / 'scripts').mkdir()
    for name in ('install_skill.py', 'validate_skill.py'):
        shutil.copy(ROOT / 'scripts' / name, source / 'scripts' / name)
    (source / 'SKILL.md').write_text(
        '---\nname: ros2-engineering-skills\nmetadata:\n  version: !!bool maybe\n---\nbody\n', encoding='utf-8')
    done = subprocess.run(
        [sys.executable, '-B', str(source / 'scripts' / 'install_skill.py'),
         '--target', str(tmp_path / 'out' / 'ros2-engineering-skills')],
        capture_output=True, text=True, timeout=60)
    assert done.returncode == 1 and 'Traceback' not in done.stderr
    assert done.stdout.strip().startswith('{')
    assert json.loads(done.stdout) == {
        'status': 'error',
        'error': 'Source bundle failed validation: YAML value that cannot be read: KeyError'}


# ------------------------------------------------- staged replacement (install.sh)

LOCK_NAME = '.ros2-engineering-skills.install-lock'


def _leftovers(parent):
    """Staging, backup and lock entries an installer left next to the target."""
    return sorted(p.name for p in parent.iterdir()
                  if p.name.startswith(('.skill-install-', '.skill-backup-', '.skill-lock-'))
                  or p.name == LOCK_NAME)


def _checkout_copy(tmp_path, drop=()):
    """A copy of this checkout to install from, without the given files."""
    copy = tmp_path / 'checkout'
    shutil.copytree(ROOT, copy, ignore=CHECKOUT_IGNORES)
    for relative in drop:
        (copy / relative).unlink()
    return copy


def _shim_env(tmp_path, name, fails_when):
    """PATH with a wrapper for `name` that fails when the shell test holds.

    The test sees the arguments as "$@"; the wrapper decides on the source
    argument, never on the destination.
    """
    real = shutil.which(name)
    shims = tmp_path / 'shims'
    shims.mkdir(exist_ok=True)
    wrapper = shims / name
    wrapper.write_text('#!/bin/sh\n' + fails_when + '\nexec ' + real + ' "$@"\n', encoding='utf-8')
    wrapper.chmod(0o755)
    return {**os.environ, 'PATH': str(shims) + os.pathsep + os.environ['PATH']}


# The first argument that is not an option or "--" is the moved source.
FIRST_OPERAND = ('src=""\nfor a in "$@"; do case "$a" in -*) ;; *) src="$a"; break;; esac; done\n')
FAIL_STAGED_MOVE = FIRST_OPERAND + 'case "$src" in */.skill-install-*) exit 1;; esac'
FAIL_STAGED_MOVE_AND_ROLLBACK = FIRST_OPERAND + (
    'case "$src" in */.skill-install-*|*/previous) exit 1;; esac')


def _assert_previous_kept(target, stale):
    assert stale.read_text(encoding='utf-8') == 'stale'
    assert target.is_dir() and not target.is_symlink()
    assert (target / 'SKILL.md').is_file()
    assert _leftovers(target.parent) == []


def test_force_failed_verification_keeps_previous_install(tmp_path):
    source = tmp_path / 'source'
    source.mkdir()
    for name in ('install.sh', 'SKILL.md'):  # no references/
        shutil.copy2(ROOT / name, source / name)
    target = tmp_path / 'ros2-engineering-skills'
    stale = _fake_install(target)
    result = _run('--target', target, '--force', script=source / 'install.sh')
    assert result.returncode == 1
    _assert_previous_kept(target, stale)
    assert 'references/ was not installed' in result.stderr
    assert 'left unchanged' in result.stderr


def test_force_copy_failure_keeps_previous_install(tmp_path):
    target = tmp_path / 'ros2-engineering-skills'
    stale = _fake_install(target)
    env = _shim_env(tmp_path, 'tar', 'for a in "$@"; do case "$a" in --*) ;; -*x*) exit 1;; esac; done')
    result = _run('--target', target, '--force', env=env)
    assert result.returncode == 1
    _assert_previous_kept(target, stale)
    assert 'copying' in result.stderr and 'failed' in result.stderr


def test_force_missing_runtime_module_keeps_previous_install(tmp_path):
    source = _checkout_copy(tmp_path, drop=('scripts/source_encoding.py',))
    target = tmp_path / 'ros2-engineering-skills'
    stale = _fake_install(target)
    result = _run('--target', target, '--force', script=source / 'install.sh')
    assert result.returncode == 1
    _assert_previous_kept(target, stale)
    assert 'runtime check' in result.stderr
    assert "No module named 'source_encoding'" in result.stderr
    assert 'Traceback' not in result.stderr


def test_force_swap_failure_rolls_back(tmp_path):
    target = tmp_path / 'ros2-engineering-skills'
    stale = _fake_install(target)
    result = _run('--target', target, '--force', env=_shim_env(tmp_path, 'mv', FAIL_STAGED_MOVE))
    assert result.returncode == 1
    assert 'previous installation was restored' in result.stderr
    _assert_previous_kept(target, stale)


def test_force_swap_and_rollback_failure_names_backup(tmp_path):
    target = tmp_path / 'ros2-engineering-skills'
    _fake_install(target)
    env = _shim_env(tmp_path, 'mv', FAIL_STAGED_MOVE_AND_ROLLBACK)
    result = _run('--target', target, '--force', env=env)
    assert result.returncode == 1
    backups = list(tmp_path.glob('.skill-backup-*/previous'))
    assert len(backups) == 1
    assert str(backups[0]) in result.stderr and 'preserved at' in result.stderr
    assert (backups[0] / 'stale.txt').read_text(encoding='utf-8') == 'stale'
    # The backup is never deleted; the staging directory and the lock are.
    assert not target.exists()
    assert not list(tmp_path.glob('.skill-install-*')) and not (tmp_path / LOCK_NAME).exists()


@pytest.mark.parametrize('tool,fails_when', [('ln', 'exit 1'), ('mv', FAIL_STAGED_MOVE)])
def test_link_force_failure_keeps_previous_install(tmp_path, tool, fails_when):
    target = tmp_path / 'ros2-engineering-skills'
    stale = _fake_install(target)
    result = _run('--target', target, '--force', '--link', env=_shim_env(tmp_path, tool, fails_when))
    assert result.returncode == 1
    _assert_previous_kept(target, stale)
    assert 'error:' in result.stderr
    assert (_source() / 'SKILL.md').is_file()  # removing the staged link never reaches the checkout


def test_stale_lock_refuses_and_changes_nothing(tmp_path):
    target = tmp_path / 'ros2-engineering-skills'
    stale = _fake_install(target)
    lock = tmp_path / LOCK_NAME
    lock.mkdir()
    fresh = tmp_path / 'fresh' / 'ros2-engineering-skills'
    (fresh.parent / LOCK_NAME).mkdir(parents=True)
    for args in (('--target', target, '--force'), ('--target', target, '--force', '--link'),
                 ('--target', fresh)):
        result = _run(*args)
        assert result.returncode == 1, args
        assert 'stale lock exists' in result.stderr and LOCK_NAME in result.stderr
    assert stale.read_text(encoding='utf-8') == 'stale' and lock.is_dir()
    assert not fresh.exists() and (fresh.parent / LOCK_NAME).is_dir()
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
        [LOCK_NAME, 'ros2-engineering-skills', 'fresh'])
    # A rehearsal changes nothing and takes no lock.
    assert _run('--target', target, '--force', '--dry-run').returncode == 0


def test_successful_force_leaves_no_staging_backup_or_lock(tmp_path):
    for mode in ((), ('--link',)):
        parent = tmp_path / ('link' if mode else 'copy')
        target = parent / 'ros2-engineering-skills'
        assert _run('--target', target).returncode == 0
        result = _run('--target', target, '--force', *mode)
        assert result.returncode == 0, result.stderr
        assert result.stderr == ''
        assert sorted(p.name for p in parent.iterdir()) == ['ros2-engineering-skills']
        assert target.is_symlink() if mode else (target / 'scripts').is_dir()


# ------------------------------------------------- provenance identity (install.sh)

def _legacy(tmp_path):
    """An older checkout copy: SKILL.md naming this skill plus references/."""
    dst = tmp_path / 'legacy' / 'ros2-engineering-skills'
    _fake_install(dst)
    return dst


def _place_manifest(dst, case, tmp_path):
    """Create the case at dst/INSTALL_PROVENANCE.json; False when not possible here."""
    path = dst / 'INSTALL_PROVENANCE.json'
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        path.rmdir()
    kind = case.get('kind', 'text')
    if kind == 'text':
        path.write_text(case['text'], encoding='utf-8')
    elif kind == 'directory':
        path.mkdir()
    elif kind == 'symlink':
        real = tmp_path / 'real-manifest.json'
        real.write_text('{"schema_version": 1, "skill_name": "ros2-engineering-skills"}',
                        encoding='utf-8')
        path.symlink_to(real)
    elif kind == 'dangling-symlink':
        path.symlink_to(tmp_path / 'no-such-manifest.json')
    else:
        return False  # a junction exists only on Windows
    return True


def test_install_sh_follows_the_shared_identity_cases(tmp_path):
    dst = _legacy(tmp_path)
    results = []
    for case in IDENTITY_CASES:
        if _place_manifest(dst, case, tmp_path):
            results.append((case, _run('--target', dst, '--force', '--dry-run')))
    assert [case for case, result in results if (result.returncode == 0) is not case['accept']] == []
    for case, result in results:
        assert 'Traceback' not in result.stderr, case
        if not case['accept']:
            assert 'provenance manifest does not describe this skill (' in result.stderr, case
    assert (dst / 'stale.txt').is_file()


def test_install_sh_refuses_a_symlinked_or_dangling_manifest(tmp_path):
    dst = _legacy(tmp_path)
    real = tmp_path / 'real.json'
    real.write_text('{"schema_version": 1, "skill_name": "ros2-engineering-skills"}', encoding='utf-8')
    (dst / 'INSTALL_PROVENANCE.json').symlink_to(real)
    for _ in range(2):
        for extra in ((), ('--dry-run',)):
            result = _run('--target', dst, '--force', *extra)
            assert result.returncode == 1 and 'provenance manifest is a symlink' in result.stderr
        real.unlink(missing_ok=True)  # second round: a dangling link
    assert (dst / 'stale.txt').is_file()


def test_install_sh_names_the_problem_without_a_traceback(tmp_path):
    dst = _legacy(tmp_path)
    for text, needle in (('[' * 100000, 'unreadable provenance manifest'),
                         ('{"schema_version": 1, "skill_name": "other"}', "skill_name is 'other'"),
                         ('{"schema_version": true, "skill_name": "ros2-engineering-skills"}',
                          'unsupported provenance schema: True (boolean; expected integer 1)')):
        (dst / 'INSTALL_PROVENANCE.json').write_text(text, encoding='utf-8')
        result = _run('--target', dst, '--force', '--dry-run')
        assert result.returncode == 1 and needle in result.stderr, result.stderr
        assert 'Traceback' not in result.stderr


def _elsewhere(tmp_path, place, directory):
    """Options of a run that finds the Python modules in directory by PYTHONPATH, in its current directory, or
    installed for the python3 of a virtual environment."""
    env = {name: value for name, value in os.environ.items() if name != 'PYTHONPATH'}
    if place == 'site-packages':
        environment = tmp_path / 'environment'
        subprocess.run([sys.executable, '-m', 'venv', '--without-pip', environment], check=True, timeout=60)
        site, = environment.glob('lib/python*/site-packages')
        (site / 'modules.pth').write_text(f'{directory}\n', encoding='utf-8')
        env['PATH'] = f"{environment / 'bin'}{os.pathsep}{env['PATH']}"
    if place == 'PYTHONPATH':
        env['PYTHONPATH'] = str(directory)
    return {'env': env, 'cwd': directory if place == 'current-directory' else tmp_path}


@pytest.mark.parametrize('place', ['nowhere', 'PYTHONPATH', 'current-directory', 'site-packages'])
@pytest.mark.parametrize('other,present', [('checkout', None), ('accepts-everything', None),
                                           ('checkout', 'install_skill.py'), ('checkout', 'validate_skill.py')])
def test_install_sh_fails_closed_when_the_manifest_cannot_be_checked(tmp_path, place, other, present):
    # Without scripts/install_skill.py and the module it needs beside it, the check cannot run.
    # A module of that name from another place, such as another checkout, says nothing.
    source = tmp_path / 'source'
    source.mkdir()
    for name in ('install.sh', 'SKILL.md'):
        shutil.copy2(ROOT / name, source / name)
    if present:
        (source / 'scripts').mkdir()
        shutil.copy2(ROOT / 'scripts' / present, source / 'scripts')
    modules = _source() / 'scripts'
    if other == 'accepts-everything':
        modules = tmp_path / 'modules'
        modules.mkdir()
        (modules / 'install_skill.py').write_text(
            'def read_manifest(path):\n    return {}, []\n\n\ndef identity_errors(manifest):\n    return []\n',
            encoding='utf-8')
    dst = _legacy(tmp_path)
    for name in ('ros2-engineering-skills', 'another-skill'):
        (dst / 'INSTALL_PROVENANCE.json').write_text(
            json.dumps({'schema_version': 1, 'skill_name': name}), encoding='utf-8')
        result = _run('--target', dst, '--force', '--dry-run', script=source / 'install.sh',
                      **_elsewhere(tmp_path, place, modules))
        assert result.returncode == 1, result.stdout
        assert 'the manifest could not be checked' in result.stderr


@pytest.mark.parametrize('place', ['nowhere', 'PYTHONPATH', 'current-directory'])
def test_install_sh_runs_no_module_from_another_place(tmp_path, place):
    # Such as the json.py of a project that the terminal happens to be in.
    modules, ran = tmp_path / 'modules', tmp_path / 'ran'
    modules.mkdir()
    for name in ('json', 'argparse', 'install_skill', 'validate_skill'):
        (modules / f'{name}.py').write_text(f'open({str(ran)!r}, "a").write("{name} ")\n', encoding='utf-8')
    dst = _legacy(tmp_path)
    manifest = {'schema_version': 1, 'skill_name': 'ros2-engineering-skills', 'layout': 'knowledge-only'}
    (dst / 'INSTALL_PROVENANCE.json').write_text(json.dumps(manifest), encoding='utf-8')
    for flags in (('--dry-run',), ()):
        result = _run('--target', dst, '--force', *flags, **_elsewhere(tmp_path, place, modules))
        assert result.returncode == 0, result.stderr
        assert 'the previous installation is a hook-free copy' in result.stderr
        assert not ran.exists(), ran.read_text(encoding='utf-8')
    assert (dst / 'LEGACY_INSTALL.json').is_file()


# ------------------------------------------------------ install.ps1 twins (pwsh)

def _pwsh(*args, script=None, env=None):
    return subprocess.run([PWSH, '-NoProfile', '-NonInteractive', '-File', str(script or _source() / 'install.ps1'),
                           *map(str, args)], capture_output=True, text=True, timeout=120, env=env)


@needs_pwsh
def test_ps1_failed_verification_keeps_previous_install(tmp_path):
    source = tmp_path / 'source'
    source.mkdir()
    for name in ('install.ps1', 'SKILL.md'):  # no references/
        shutil.copy2(ROOT / name, source / name)
    target = tmp_path / 'ros2-engineering-skills'
    stale = _fake_install(target)
    result = _pwsh('-Target', target, '-Force', script=source / 'install.ps1')
    assert result.returncode != 0
    assert 'references/ was not installed' in result.stdout + result.stderr
    _assert_previous_kept(target, stale)


@needs_pwsh
def test_ps1_refuses_shared_manifest_cases(tmp_path):
    dst = _legacy(tmp_path)
    results = []
    for case in IDENTITY_CASES:
        if _place_manifest(dst, case, tmp_path):
            result = _pwsh('-Target', dst, '-Force', '-DryRun')
            results.append((case, case.get('ps1_accept', case['accept']), result.stdout + result.stderr,
                            result.returncode))
    assert [case for case, expected, _, code in results if (code == 0) is not expected] == []
    for case, expected, output, _ in results:
        if not expected:
            assert 'provenance manifest does not describe this skill (' in output, case
    assert (dst / 'stale.txt').is_file()


@needs_pwsh
def test_ps1_stale_lock_refuses_and_successful_force_leaves_nothing(tmp_path):
    target = tmp_path / 'ros2-engineering-skills'
    stale = _fake_install(target)
    lock = tmp_path / LOCK_NAME
    lock.mkdir()
    result = _pwsh('-Target', target, '-Force')
    assert result.returncode != 0 and 'stale lock exists' in result.stdout + result.stderr
    assert stale.read_text(encoding='utf-8') == 'stale' and lock.is_dir()
    lock.rmdir()
    shutil.rmtree(target)
    for flags in ((), ('-Force',)):
        result = _pwsh('-Target', target, *flags)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (target / 'SKILL.md').is_file() and _leftovers(tmp_path) == []


# An interpreter older than the bundle needs (README: Python 3.10+). It runs
# `-c` code and a script read from standard input reporting itself as 3.8, and
# every bundled script fails on it the way 3.8 fails on a `list[str]`
# annotation. NOTICE becomes a line a wrapper prints before anything else.
OLD_PYTHON = """#!REAL -I
import collections
import sys

NOTICE
args = sys.argv[1:]
while args and args[0] in ('-B', '-E', '-I', '-s', '-S', '-u'):
    args.pop(0)
if args[:1] == ['-'] or (args[:1] == ['-c'] and len(args) > 1):
    code = sys.stdin.read() if args[0] == '-' else args.pop(1)
    version = collections.namedtuple('version_info', 'major minor micro releaselevel serial')
    sys.version_info = version(3, 8, 20, 'final', 0)
    sys.hexversion = 0x030814F0
    sys.version = '3.8.20'
    sys.argv = args
    exec(compile(code, '<string>', 'exec'), {'__name__': '__main__'})
    sys.exit(0)
sys.stderr.write("TypeError: 'type' object is not subscriptable\\n")
sys.exit(1)
"""
# The Microsoft Store alias stub: it only prints a hint and fails.
STORE_STUB = ('#!/bin/sh\n'
              'echo "Python was not found; run without arguments to install from the Microsoft Store" >&2\n'
              'exit 49\n')


def _write_python(path, kind):
    if kind == 'new':
        path.symlink_to(sys.executable)
        return
    if kind == 'stub':
        path.write_text(STORE_STUB, encoding='utf-8')
    else:
        notice = "print('pyenv: a notice from the wrapper')" if kind == 'old-notice' else ''
        path.write_text(OLD_PYTHON.replace('REAL', sys.executable, 1).replace('NOTICE', notice, 1), encoding='utf-8')
    path.chmod(0o755)


def _python_shims(tmp_path, python3, python='old'):
    """A directory with `python3` and `python` of the given kinds ('new', 'old', 'old-notice', 'stub' or None)."""
    shims = tmp_path / 'python-shims'
    shims.mkdir()
    for name, kind in (('python3', 'new' if python3 is True else python3), ('python', python)):
        if kind:
            _write_python(shims / name, kind)
    return shims


@needs_pwsh
def test_ps1_runtime_check_skips_a_python_older_than_the_bundle_needs(tmp_path):
    # The hooks and install.sh run python3; an older `python` first on PATH must
    # neither decide the check nor refuse a copy that python3 runs.
    shims = _python_shims(tmp_path, python3=True)
    env = {**os.environ, 'PATH': str(shims) + os.pathsep + os.environ['PATH']}
    target = tmp_path / 'ros2-engineering-skills'
    result = _pwsh('-Target', target, env=env)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert (target / 'SKILL.md').is_file() and 'without the runtime check' not in output


@needs_pwsh
def test_ps1_without_a_new_enough_python_warns_with_the_requirement(tmp_path):
    shims = _python_shims(tmp_path, python3=False)
    target = tmp_path / 'ros2-engineering-skills'
    result = _pwsh('-Target', target, env={**os.environ, 'PATH': str(shims)})
    output = ' '.join((result.stdout + result.stderr).split())
    assert result.returncode == 0, output
    assert (target / 'SKILL.md').is_file()
    assert 'without the runtime check' in output and '3.10' in output
    assert str(shims / 'python') in output and '3.8.20' in output


@needs_pwsh
def test_ps1_success_leaves_no_exit_code_of_a_python_that_did_not_run(tmp_path):
    # GitHub Actions ends a pwsh step with $LASTEXITCODE; the Store stub sets it.
    shims = _python_shims(tmp_path, 'stub', python='stub')
    target = tmp_path / 'ros2-engineering-skills'
    result = subprocess.run(
        [PWSH, '-NoProfile', '-NonInteractive', '-Command',
         f"& '{_source() / 'install.ps1'}' -Target '{target}'; exit $LASTEXITCODE"],
        capture_output=True, text=True, timeout=120, env={**os.environ, 'PATH': str(shims)})
    output = ' '.join((result.stdout + result.stderr).split())
    assert (target / 'SKILL.md').is_file() and 'without the runtime check' in output, output
    assert result.returncode == 0, output


# The hooks run python3 (hooks/hooks.json), so the runtime check does too, and
# both installers decide alike. The source copy lacks a module, so a check that
# runs refuses it, and a copy that is installed was not checked. Each case:
# (python3, python, installers, checked, words of the warning or None).
NO_PYTHON3 = ['python3 was not found or did not run', 'the hooks of this skill run python3']
# Not "the hooks will not run": on 3.9 the PreToolUse and Stop checks still act
# and only the workspace check is skipped; on 3.8 every check is.
SKIPPED_CHECKS = 'hooks skip some or all of their checks with it'
INTERPRETER_CASES = {
    'python3-new': ('new', 'old', ('sh', 'ps1'), True, None),
    'python3-old': ('old', 'new', ('sh', 'ps1'), False,
                    ['{shims}/python3', '3.8.20', 'older than Python 3.10', 'not supported', SKIPPED_CHECKS,
                     'without the runtime check']),
    'python3-old-behind-a-notice': ('old-notice', 'new', ('ps1',), False,
                                    ['{shims}/python3', '3.8.20', 'not supported', SKIPPED_CHECKS]),
    'python3-missing': (None, 'new', ('ps1',), True, NO_PYTHON3 + ['checked with {shims}/python']),
    'python3-store-stub': ('stub', 'new', ('ps1',), True, NO_PYTHON3 + ['checked with {shims}/python']),
    'only-an-old-python': (None, 'old', ('ps1',), False,
                           NO_PYTHON3 + ['{shims}/python, 3.8.20', 'without the runtime check']),
}


# install.sh needs a python3 that runs before it gets to the check, and a
# notice on standard output would already be part of the paths it reads.
@pytest.mark.parametrize('case,installer', [(case, installer) for case in sorted(INTERPRETER_CASES)
                                            for installer in INTERPRETER_CASES[case][2]])
def test_both_installers_check_with_the_python3_the_hooks_run(tmp_path, case, installer):
    python3, python, _installers, checked, words = INTERPRETER_CASES[case]
    if installer == 'ps1' and PWSH is None:
        pytest.skip('requires PowerShell 7 (pwsh)')
    source = _checkout_copy(tmp_path, drop=('scripts/source_encoding.py',))
    shims = _python_shims(tmp_path, python3, python)
    # pwsh needs nothing else on PATH; bash needs its tools.
    path = str(shims) + (os.pathsep + os.environ['PATH'] if installer == 'sh' or python3 else '')
    env = {**os.environ, 'PATH': path}
    target = tmp_path / 'ros2-engineering-skills'
    if installer == 'sh':
        result = _run('--target', target, script=source / 'install.sh', env=env)
    else:
        result = _pwsh('-Target', target, script=source / 'install.ps1', env=env)
    output = ' '.join((result.stdout + result.stderr).split())
    if checked:
        assert result.returncode != 0 and "No module named 'source_encoding'" in output, output
        assert not target.exists()
    else:
        assert result.returncode == 0 and (target / 'SKILL.md').is_file(), output
    for word in words or ():
        assert word.format(shims=shims) in output, (word, output)
    if words is None:
        assert 'warning' not in output.lower(), output


def _ordinal_upper(char):
    """One character as .NET OrdinalIgnoreCase compares it: its simple uppercase mapping.

    str.upper() gives the full mapping. Where that is longer than one character
    (ß -> SS), the simple mapping is the single titlecase letter (U+1F80 ->
    U+1F88) or the character itself. .NET never maps a character outside ASCII
    into it (dotless i, long s). Case folding is a different relation: it joins
    ß with SS and the Kelvin sign with k, which ConvertFrom-Json keeps apart.
    """
    upper = char.upper()
    if len(upper) != 1:
        title = char.title()
        upper = title if len(title) == 1 else char
    if not char.isascii() and upper.isascii():
        return char
    return upper


def _key_problems(text):
    """{(nested, problem)} for JSON objects with an empty key or keys that differ only in letter case."""
    objects = []  # the problems of each object, innermost first: the top level is built last

    def hook(pairs):
        keys = [key for key, _value in pairs]
        problems = set()
        if '' in keys:
            problems.add('empty')
        if len({''.join(map(_ordinal_upper, key)) for key in keys}) < len(set(keys)):
            problems.add('case')
        objects.append(problems)
        return dict(pairs)

    if not isinstance(json.loads(text, object_pairs_hook=hook), dict):
        objects.append(set())  # no top-level object: every object is nested
    *nested, top = objects
    return {(False, problem) for problem in top} | {(True, problem) for found in nested for problem in found}


def test_identity_cases_cover_every_key_that_convertfrom_json_refuses():
    # install.ps1 refuses what ConvertFrom-Json cannot read: an object, at any
    # depth, with an empty key or with keys that differ only in letter case.
    # install.sh and --verify refuse those keys only at the top level, so below
    # it the installers differ, and the shared table has to show each case.
    covered = set()
    for case in IDENTITY_CASES:
        if case.get('kind', 'text') != 'text':
            continue
        try:
            problems = _key_problems(case['text'])
        except ValueError:
            continue
        covered |= problems
        if (False, 'empty') in problems or (False, 'case') in problems:
            assert case['accept'] is False, case
        elif problems:
            assert case.get('ps1_accept', case['accept']) is False, case
    assert covered == {(nested, problem) for nested in (False, True) for problem in ('empty', 'case')}


# ---------------------------------------- the checkout itself, and other checkouts

PS1_FLAGS = {'--force': '-Force', '--link': '-Link', '--dry-run': '-DryRun',
             '--discard-local-changes': '-DiscardLocalChanges'}
SHELL_INSTALLERS = ['sh', pytest.param('ps1', marks=needs_pwsh)]
GIT_ENV = {**{key: value for key, value in os.environ.items() if not key.startswith('GIT_')},
           'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1',
           # A recent git goes on in the background after a commit, and its lock comes and goes in
           # a repository that the tests compare entry by entry.
           'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'maintenance.auto', 'GIT_CONFIG_VALUE_0': 'false',
           'GIT_AUTHOR_NAME': 'test', 'GIT_AUTHOR_EMAIL': 'test@example.invalid',
           'GIT_COMMITTER_NAME': 'test', 'GIT_COMMITTER_EMAIL': 'test@example.invalid'}


def _git(cwd, *args):
    subprocess.run(['git', *map(str, args)], cwd=cwd, env=GIT_ENV, capture_output=True, text=True, check=True)


def _repository(path):
    """A disposable Git checkout of a small skill with both shell installers.

    It holds one commit and an uncommitted file. Without scripts/ no runtime
    check gets in the way.
    """
    _fake_install(path)
    (path / 'references/note.md').write_text('note\n', encoding='utf-8')
    for script in (INSTALL_SH, INSTALL_PS1):
        shutil.copy2(script, path / script.name)
    _git(path, 'init', '--quiet', '--template=')
    _git(path, 'add', '.')
    _git(path, 'commit', '--quiet', '-m', 'only commit')
    (path / 'uncommitted.txt').write_text('not in any commit', encoding='utf-8')
    return path


def _with_scripts(checkout):
    """Add what the installers need to check a copy and to compare it with an earlier one."""
    (checkout / 'scripts').mkdir()
    for name in ('install_skill.py', 'validate_skill.py'):
        shutil.copy2(ROOT / 'scripts' / name, checkout / 'scripts' / name)
    return checkout


def _tree(root):
    """Every entry below root with its inode, mode and content, so that any change shows."""
    found = {}
    for folder, directories, files in os.walk(root):
        for path in [Path(folder), *(Path(folder, name) for name in directories + files)]:
            info = os.lstat(path)
            content = (os.readlink(path) if path.is_symlink() else
                       path.read_bytes() if path.is_file() else None)
            found[str(path.relative_to(root))] = (info.st_ino, info.st_mode, content)
    return found


def _command(installer, source, target, *flags):
    if installer == 'sh':
        return ['bash', str(source / 'install.sh'), '--target', str(target), *flags]
    return [PWSH, '-NoProfile', '-NonInteractive', '-File', str(source / 'install.ps1'),
            '-Target', str(target), *(PS1_FLAGS[flag] for flag in flags)]


def _with_home(tmp_path, home):
    """The environment with another HOME; PowerShell would keep its caches there."""
    return {**os.environ, 'HOME': str(home),
            **{name: str(tmp_path / 'pwsh') for name in ('XDG_CACHE_HOME', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME')}}


def _generated_names():
    """One name for each pattern of the rule that install_skill.py follows."""
    code = 'import json, install_skill; print(json.dumps(install_skill.IGNORES))'
    shown = subprocess.run([sys.executable, '-B', '-c', code], cwd=ROOT / 'scripts',
                           capture_output=True, text=True, check=True)
    return [pattern.replace('*', 'note.md') for pattern in json.loads(shown.stdout)]


@pytest.mark.parametrize('installer', SHELL_INSTALLERS)
def test_what_tools_and_tests_generate_is_not_copied(tmp_path, installer):
    source = _repository(tmp_path / 'checkout')
    kept = {'references/hypothesis.md', 'references/coverage.xml.md', 'references/deep/er/swp', 'references/pyc.md',
            'references/.hidden', 'references/[a] b.md'}
    for name in kept:
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_text('part of the skill\n', encoding='utf-8')
    expected = {str(path.relative_to(source)) for path in source.rglob('*')
                if path.relative_to(source).parts[0] != '.git'}
    assert kept < expected
    for folder in ('.', 'references', 'references/deep/er'):
        for number, name in enumerate(_generated_names()):
            if number % 2:  # as a file, and as a directory with something in it
                (source / folder / name).write_text('generated', encoding='utf-8')
            else:
                (source / folder / name).mkdir()
                (source / folder / name / 'inside').write_text('generated', encoding='utf-8')
    target = tmp_path / 'installed'
    result = subprocess.run(_command(installer, source, target), capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    assert {str(path.relative_to(target)) for path in target.rglob('*')} == expected


def _start(command, **kwargs):
    result = subprocess.run(command, capture_output=True, text=True, timeout=120, **kwargs)
    # PowerShell colours a message, wraps it and starts each line of it with a bar.
    output = re.sub(r'\x1b\[[0-9;]*m', '', result.stdout + result.stderr)
    return result.returncode, ' '.join(output.replace('|', ' ').split())


def _install(installer, source, target, *flags, **kwargs):
    return _start(_command(installer, source, target, *flags), **kwargs)


def _assert_unsafe(installer, outcome, reason):
    code, output = outcome
    assert code == (2 if installer == 'sh' else 1), output
    assert 'refusing unsafe target' in output.lower() and reason in output, output


FORCED = [('--force', '--dry-run'), ('--force',), ('--link', '--force', '--dry-run'), ('--link', '--force')]


@pytest.mark.parametrize('flags', FORCED, ids=' '.join)
@pytest.mark.parametrize('installer,alias', [
    ('sh', 'linked-parent'), ('sh', 'started-through-the-link'), ('sh', 'double-slash'),
    pytest.param('ps1', 'linked-parent', marks=needs_pwsh),
    pytest.param('ps1', 'started-through-the-link', marks=needs_pwsh)])
def test_the_checkout_is_not_replaced_under_another_name(tmp_path, installer, alias, flags):
    checkout = _repository(tmp_path / 'real/checkout')
    (tmp_path / 'workspace').symlink_to(tmp_path / 'real', target_is_directory=True)
    linked = tmp_path / 'workspace/checkout'
    source, target = {'linked-parent': (checkout, linked), 'started-through-the-link': (linked, checkout),
                      'double-slash': (checkout, '/' + str(checkout))}[alias]
    before = _tree(tmp_path)
    outcome = _install(installer, source, target, *flags)
    assert _tree(tmp_path) == before, outcome
    _assert_unsafe(installer, outcome, 'it is this checkout, or lies inside it')


@pytest.mark.parametrize('flags', FORCED, ids=' '.join)
@pytest.mark.parametrize('linked', [False, True], ids=['direct', 'linked-parent'])
@pytest.mark.parametrize('installer', SHELL_INSTALLERS)
def test_a_target_that_contains_the_checkout_is_refused(tmp_path, installer, linked, flags):
    outer = tmp_path / 'real/ros2-engineering-skills'
    _fake_install(outer)
    checkout = _repository(outer / 'nested/checkout')
    (tmp_path / 'workspace').symlink_to(tmp_path / 'real', target_is_directory=True)
    target = tmp_path / 'workspace/ros2-engineering-skills' if linked else outer
    before = _tree(tmp_path)
    outcome = _install(installer, checkout, target, *flags)
    assert _tree(tmp_path) == before, outcome
    _assert_unsafe(installer, outcome, 'it contains this checkout')


@pytest.mark.parametrize('leads_to,below', [('.', 'nested'), ('references', '.')], ids=['checkout', 'inside-it'])
@pytest.mark.parametrize('installer', SHELL_INSTALLERS)
def test_nothing_is_created_inside_the_checkout_through_a_link(tmp_path, installer, leads_to, below):
    # Only the real parents of a directory inside the checkout lead to it, not those the path spells.
    checkout = _repository(tmp_path / 'checkout')
    (tmp_path / 'workspace').symlink_to(checkout / leads_to, target_is_directory=True)
    target = tmp_path / 'workspace' / below / 'ros2-engineering-skills'
    before = _tree(tmp_path)
    # The rehearsal stays first: an installer that lets it pass would next copy
    # its own staging directory into itself.
    for flags in (('--dry-run',), (), ('--link',), ('--force',)):
        outcome = _install(installer, checkout, target, *flags)
        assert _tree(tmp_path) == before, (flags, outcome)
        _assert_unsafe(installer, outcome, 'it is this checkout, or lies inside it')


@pytest.mark.parametrize('installer', SHELL_INSTALLERS)
def test_a_target_that_holds_the_repository_of_a_linked_worktree_is_refused(tmp_path, installer):
    # The worktree lies elsewhere; its commits are in the checkout below the old installation.
    target = tmp_path / 'installed/ros2-engineering-skills'
    _fake_install(target)
    main = _repository(target / 'main')
    worktree = tmp_path / 'worktree'
    _git(main, 'worktree', 'add', '--quiet', '-b', 'side', worktree)
    named = (worktree / '.git').read_text(encoding='utf-8')
    for relative in (False, True):  # as `git worktree add` writes it by default and with --relative-paths
        if relative:
            (worktree / '.git').write_text(named.replace(str(tmp_path), '..'), encoding='utf-8')
        before = _tree(tmp_path)
        for flags in FORCED:
            outcome = _install(installer, worktree, target, *flags)
            assert _tree(tmp_path) == before, (flags, outcome)
            _assert_unsafe(installer, outcome, 'it contains the repository of this checkout')
    # An installation that does not hold it is replaced, and so is one that no longer does.
    code, output = _install(installer, worktree, _fake_install(tmp_path / 'plain').parent, '--force')
    assert code == 0 and (main / '.git/worktrees/worktree/HEAD').is_file(), output
    (worktree / '.git').write_text('gitdir: ' + str(target / 'moved-away'), encoding='utf-8')
    code, output = _install(installer, worktree, target, '--force', '--dry-run')
    assert code == 0, output


@pytest.mark.parametrize('installer', SHELL_INSTALLERS)
def test_a_target_that_holds_the_repository_a_git_link_leads_to_is_refused(tmp_path, installer):
    checkout = _repository(tmp_path / 'checkout')
    target = tmp_path / 'installed/ros2-engineering-skills'
    _fake_install(target)
    history = (checkout / '.git').rename(target / 'history')
    (checkout / '.git').symlink_to(history, target_is_directory=True)
    before = _tree(tmp_path)
    for flags in FORCED:
        outcome = _install(installer, checkout, target, *flags)
        assert _tree(tmp_path) == before, (flags, outcome)
        _assert_unsafe(installer, outcome, 'it contains the repository of this checkout')
    # Elsewhere it is in nobody's way, and neither is a link that leads nowhere.
    history.rename(tmp_path / 'history')
    for nowhere in (history, checkout / '.git'):
        (checkout / '.git').unlink()
        (checkout / '.git').symlink_to(nowhere, target_is_directory=True)
        code, output = _install(installer, checkout, target, '--force', '--dry-run')
        assert code == 0, (nowhere, output)
    (checkout / '.git').unlink()
    (checkout / '.git').symlink_to(tmp_path / 'history', target_is_directory=True)
    code, output = _install(installer, checkout, target, '--force')
    assert code == 0 and (tmp_path / 'history/HEAD').is_file(), output


# What another program does while the new copy is being built: the parent of the
# target, a link to an empty directory so far, now leads to the checkout. The
# staging directory and the lock move along, so that every later step can work.
REPOINT = """import os
import sys

workspace, other, real = sys.argv[1:4]
for name in os.listdir(other):
    os.rename(os.path.join(other, name), os.path.join(real, name))
os.remove(workspace)
os.symlink(real, workspace)
"""


@pytest.mark.parametrize('installer,flags', [
    ('sh', ('--force',)), ('sh', ('--link', '--force')),
    pytest.param('ps1', ('--force',), marks=needs_pwsh)], ids=['sh-copy', 'sh-link', 'ps1-copy'])
def test_target_and_checkout_are_compared_again_right_before_the_swap(tmp_path, installer, flags):
    checkout = _repository(tmp_path / 'real/checkout')
    workspace, other = tmp_path / 'workspace', tmp_path / 'other'
    other.mkdir()
    workspace.symlink_to(other, target_is_directory=True)
    repoint = tmp_path / 'repoint.py'
    repoint.write_text(REPOINT, encoding='utf-8')
    names = [str(repoint), str(workspace), str(other), str(tmp_path / 'real')]
    env = dict(os.environ)
    if '--link' in flags:
        env = _shim_env(tmp_path, 'ln', "'%s' '%s' '%s' '%s' '%s'" % (sys.executable, *names))
    else:  # the runtime check of the staged copy runs this file of the checkout
        (checkout / 'scripts').mkdir()
        (checkout / 'scripts/install_skill.py').write_text(
            'import runpy\nimport sys\n\nsys.argv = %r\nrunpy.run_path(sys.argv[0])\n' % names, encoding='utf-8')
    before = _tree(checkout)
    outcome = _install(installer, checkout, workspace / 'checkout', *flags, env=env)
    assert os.readlink(workspace) == str(tmp_path / 'real'), outcome
    assert _tree(checkout) == before, outcome
    _assert_unsafe(installer, outcome, 'it is this checkout, or lies inside it')
    assert _leftovers(tmp_path / 'real') == _leftovers(other) == []


@pytest.mark.parametrize('installer', SHELL_INSTALLERS)
def test_a_sibling_of_the_checkout_still_installs_through_a_linked_parent(tmp_path, installer):
    checkout = _with_scripts(_repository(tmp_path / 'real/checkout'))
    (tmp_path / 'workspace').symlink_to(tmp_path / 'real', target_is_directory=True)
    before = _tree(checkout)
    for name in ('ros2-engineering-skills', 'checkout-2'):  # the second starts like the checkout's own name
        target = tmp_path / 'workspace' / name
        for flags in ((), ('--force', '--dry-run'), ('--force',), ('--link', '--force')):
            code, output = _install(installer, checkout, target, *flags)
            assert code == 0, (name, flags, output)
        assert target.is_symlink() and target.resolve() == checkout.resolve()
    assert _tree(checkout) == before and _leftovers(tmp_path / 'real') == []


# ------------------------------------------- when the comparison is not possible

def _without_privilege(command):
    """Take the right from root to enter a directory whose mode does not allow it; no other user has it."""
    if os.geteuid() != 0 or not sys.platform.startswith('linux'):
        return command
    return [sys.executable, '-c', 'import ctypes, os, sys\n'
            'for capability in (1, 2):  # CAP_DAC_OVERRIDE and CAP_DAC_READ_SEARCH\n'
            '    assert ctypes.CDLL(None).prctl(24, capability, 0, 0, 0) == 0  # PR_CAPBSET_DROP\n'
            'os.execvp(sys.argv[1], sys.argv[1:])', *command]


@pytest.mark.parametrize('installer', SHELL_INSTALLERS)
def test_a_target_that_cannot_be_entered_is_not_called_the_checkout(tmp_path, installer):
    checkout = _repository(tmp_path / 'checkout')
    parent, installed = tmp_path / 'closed', tmp_path / 'installed'
    parent.mkdir()
    _fake_install(installed)
    before = _tree(tmp_path)
    for directory, target in ((parent, parent / 'skill'), (installed, installed)):
        for flags in (('--force', '--dry-run'), ('--force',)):
            directory.chmod(0o600)
            try:
                outcome = _start(_without_privilege(_command(installer, checkout, target, *flags)))
            finally:
                directory.chmod(before[directory.name][1] & 0o777)
            assert _tree(tmp_path) == before, (flags, outcome)
            _assert_unsafe(installer, outcome, 'it cannot be compared with this checkout')
            assert 'lies inside it' not in outcome[1], outcome
    # A home directory that cannot be entered does not hold a target that can be.
    parent.chmod(0)
    try:
        code, output = _start(_without_privilege(_command(installer, checkout, installed, '--force', '--dry-run')),
                              env=_with_home(tmp_path, parent))
    finally:
        parent.chmod(0o755)
    assert code == 0, output


# Whether the directory above the repository is closed or the repository itself.
CLOSED_REPOSITORIES = ('worktree-parent', 'worktree-itself', 'link-parent', 'link-itself')


def _move_repository(checkout, kind, place):
    """Put the Git directory of checkout below place, as kind says; returns the directory to close."""
    (place / 'private').mkdir()
    if kind.startswith('worktree'):
        main = checkout.rename(place / 'private/main')
        _git(main, 'worktree', 'add', '--quiet', '-b', 'side', checkout)
        repository = main / '.git/worktrees' / checkout.name
    else:
        repository = (checkout / '.git').rename(place / 'private/history')
        (checkout / '.git').symlink_to(repository, target_is_directory=True)
    return repository if kind.endswith('itself') else place / 'private'


def _start_closed(path, command, start=_start):
    """Run command where nobody can enter the directory path or read the file path."""
    handle = os.open(path, os.O_RDONLY)  # leads to it also when the installer has moved it
    mode = os.fstat(handle).st_mode & 0o7777
    os.fchmod(handle, 0)
    try:
        return start(_without_privilege(command))
    finally:
        os.fchmod(handle, mode)
        os.close(handle)


@pytest.mark.parametrize('kind', [*CLOSED_REPOSITORIES, 'git-directory'])
@pytest.mark.parametrize('installer', SHELL_INSTALLERS)
def test_a_repository_that_cannot_be_entered_does_not_stop_an_update(tmp_path, installer, kind):
    # As in a container that got the worktree alone, or whose user is another one.
    checkout = _repository(tmp_path / 'checkout')
    closed = checkout / '.git' if kind == 'git-directory' else _move_repository(checkout, kind, tmp_path)
    target = tmp_path / 'installed/ros2-engineering-skills'
    _fake_install(target)
    code, output = _start_closed(closed, _command(installer, checkout, target, '--force'))
    assert code == 0 and (target / 'references/note.md').is_file(), output


@pytest.mark.parametrize('kind', CLOSED_REPOSITORIES)
@pytest.mark.parametrize('installer', SHELL_INSTALLERS)
def test_a_target_that_holds_a_repository_that_cannot_be_entered_is_refused(tmp_path, installer, kind):
    checkout, target = _repository(tmp_path / 'checkout'), tmp_path / 'installed/ros2-engineering-skills'
    _fake_install(target)
    closed = _move_repository(checkout, kind, target)
    before = _tree(tmp_path)
    outcome = _start_closed(closed, _command(installer, checkout, target, '--force'))
    assert _tree(tmp_path) == before, outcome
    _assert_unsafe(installer, outcome, 'it contains the repository of this checkout')


@pytest.mark.parametrize('linked', [False, True], ids=['git-file', 'link-to-a-git-file'])
@pytest.mark.parametrize('installer', SHELL_INSTALLERS)
def test_a_git_file_that_cannot_be_read_does_not_count_as_none(tmp_path, installer, linked):
    checkout, target = _repository(tmp_path / 'checkout'), tmp_path / 'installed/ros2-engineering-skills'
    _fake_install(target)
    history = (checkout / '.git').rename(target / 'history')
    entry = tmp_path / 'entry' if linked else checkout / '.git'
    entry.write_text(f'gitdir: {history}\n', encoding='utf-8')
    if linked:
        (checkout / '.git').symlink_to(entry)
    before = _tree(tmp_path)
    outcome = _start_closed(entry, _command(installer, checkout, target, '--force'))
    assert _tree(tmp_path) == before, outcome
    _assert_unsafe(installer, outcome, 'it cannot be compared with this checkout')


# A find that does not know the expression, as a small one may not.
NO_SAMEFILE = 'case " $* " in *" -samefile "*) echo "find: unrecognized: -samefile" >&2; exit 1;; esac'


@pytest.mark.parametrize('mounted', [False, True], ids=['plain', 'checkout-mounted-below'])
@pytest.mark.parametrize('installer', SHELL_INSTALLERS)
def test_nothing_is_deleted_when_find_cannot_look_for_the_checkout(tmp_path, installer, mounted):
    checkout = _repository(tmp_path / 'checkout')
    target = tmp_path / 'installed/ros2-engineering-skills'
    _fake_install(target)
    (target / 'mounted').mkdir()
    env = _shim_env(tmp_path, 'find', NO_SAMEFILE)
    before = _tree(tmp_path)
    command = _command(installer, checkout, target, '--force')
    outcome = (_mounted(checkout, target / 'mounted', ['env', 'PATH=' + env['PATH'], *command]) if mounted
               else _start(command, env=env))
    assert _tree(tmp_path) == before, outcome
    _assert_unsafe(installer, outcome, 'it cannot be compared with this checkout')


# ----------------------------------------------------- mounts and letter case

def _mounted(directory, place, command):
    """Run command where directory is also mounted at place, as a container or an fstab entry does it.

    The mount lives in a namespace of its own and ends with the command.
    """
    mount = ['unshare', '-rm', 'sh', '-c', 'mount --bind -- "$1" "$2" && shift 2 && exec "$@"', 'sh',
             str(directory), str(place)]
    try:
        allowed = subprocess.run([*mount, 'true'], capture_output=True, timeout=60).returncode == 0
    except FileNotFoundError:
        allowed = False
    if not allowed:
        pytest.skip('a bind mount in a namespace of its own is not permitted here (not tested, not passed)')
    return _start([*mount, *command])


@pytest.mark.parametrize('flags', FORCED, ids=' '.join)
@pytest.mark.parametrize('installer', SHELL_INSTALLERS)
def test_the_checkout_is_not_replaced_through_a_bind_mounted_parent(tmp_path, installer, flags):
    checkout = _repository(tmp_path / 'real/checkout')
    (tmp_path / 'workspace').mkdir()
    before = _tree(tmp_path)
    outcome = _mounted(tmp_path / 'real', tmp_path / 'workspace',
                       _command(installer, checkout, tmp_path / 'workspace/checkout', *flags))
    assert _tree(tmp_path) == before, outcome
    _assert_unsafe(installer, outcome, 'it is this checkout, or lies inside it')


@pytest.mark.parametrize('installer', SHELL_INSTALLERS)
def test_a_target_with_the_checkout_mounted_below_it_is_refused(tmp_path, installer):
    # Deleting the previous installation would go on through the mount.
    checkout = _repository(tmp_path / 'checkout')
    target = tmp_path / 'installed/ros2-engineering-skills'
    _fake_install(target)
    (target / 'mounted').mkdir()
    before = _tree(tmp_path)
    outcome = _mounted(checkout, target / 'mounted', _command(installer, checkout, target, '--force'))
    assert _tree(tmp_path) == before, outcome
    _assert_unsafe(installer, outcome, 'it contains this checkout')


MOUNTED_REPOSITORIES = ('main-checkout', 'worktree-entry', 'elsewhere')


def _add_worktree(main, worktree, target, mounted):
    """Give main a linked worktree; returns (directory, place) of the one mount that shows its repository in target."""
    place = target / 'mounted'
    if mounted == 'elsewhere':  # main lies in the target, and the worktree names it by the mount outside
        place, main = main, main.rename(target / 'main')
    place.mkdir()
    _git(main, 'worktree', 'add', '--quiet', '-b', 'side', worktree)
    entry = '.git/worktrees/' + worktree.name
    if mounted == 'elsewhere':
        (worktree / '.git').write_text(f'gitdir: {place / entry}\n', encoding='utf-8')
    return main / entry if mounted == 'worktree-entry' else main, place


@pytest.mark.parametrize('mounted', MOUNTED_REPOSITORIES)
@pytest.mark.parametrize('installer', SHELL_INSTALLERS)
def test_a_target_that_holds_the_repository_only_through_a_mount_is_refused(tmp_path, installer, mounted):
    target, worktree = tmp_path / 'installed/ros2-engineering-skills', tmp_path / 'worktree'
    _fake_install(target)
    directory, place = _add_worktree(_repository(tmp_path / 'main'), worktree, target, mounted)
    before = _tree(tmp_path)
    outcome = _mounted(directory, place, _command(installer, worktree, target, '--force'))
    assert _tree(tmp_path) == before, outcome
    _assert_unsafe(installer, outcome, 'it contains the repository of this checkout')


@pytest.mark.parametrize('installer', SHELL_INSTALLERS)
def test_a_mount_does_not_hide_a_repository_that_cannot_be_entered(tmp_path, installer):
    target, worktree = tmp_path / 'installed/ros2-engineering-skills', tmp_path / 'worktree'
    _fake_install(target)
    entry, place = _add_worktree(_repository(tmp_path / 'main'), worktree, target, 'worktree-entry')
    before = _tree(tmp_path)
    outcome = _start_closed(entry, _command(installer, worktree, target, '--force'),
                            lambda command: _mounted(entry, place, command))
    assert _tree(tmp_path) == before, outcome
    _assert_unsafe(installer, outcome, 'it contains the repository of this checkout')


@pytest.mark.parametrize('flags', FORCED, ids=' '.join)
def test_the_checkout_is_not_replaced_under_another_letter_case(tmp_path, flags):
    checkout = _repository(tmp_path / 'real/checkout')
    command = _command('sh', checkout, tmp_path / 'REAL/checkout', *flags)
    if (tmp_path / 'REAL').exists():  # a file system that ignores letter case
        before = _tree(tmp_path)
        outcome = _start(command)
    else:
        (tmp_path / 'REAL').mkdir()
        before = _tree(tmp_path)
        outcome = _mounted(tmp_path / 'real', tmp_path / 'REAL', command)
    assert _tree(tmp_path) == before, outcome
    _assert_unsafe('sh', outcome, 'it is this checkout, or lies inside it')


# --------------------------------------------------- targets that are checkouts

def _other_checkout(tmp_path, kind):
    """(source, target): two checkouts of which neither contains the other."""
    source = _repository(tmp_path / 'source/checkout')
    target = tmp_path / 'skills/ros2-engineering-skills'
    if kind == 'clone':  # .git is a directory
        _git(tmp_path, 'clone', '--quiet', source, target)
    elif kind == 'link-that-leads-nowhere':
        _fake_install(target)
        (target / '.git').symlink_to(tmp_path / 'moved-away')
    else:  # .git of a linked worktree is a file; its data lies in the main checkout
        _git(source, 'worktree', 'add', '--quiet', '-b', 'side', target)
        if kind == 'main-checkout-of-a-worktree':
            source, target = target, source
    return source, target


@pytest.mark.parametrize('kind', ['clone', 'linked-worktree', 'main-checkout-of-a-worktree', 'link-that-leads-nowhere'])
@pytest.mark.parametrize('installer', SHELL_INSTALLERS)
def test_a_target_that_is_a_git_checkout_is_refused_even_with_force(tmp_path, installer, kind):
    source, target = _other_checkout(tmp_path, kind)
    before = _tree(tmp_path)
    for flags in (*FORCED, ()):
        code, output = _install(installer, source, target, *flags)
        assert _tree(tmp_path) == before, (flags, output)
        assert code == 1 and 'refusing to replace' in output.lower(), (flags, output)
        assert 'it holds a .git entry' in output, (flags, output)
        assert 'update that checkout with git pull or choose another target' in output, (flags, output)


@pytest.mark.parametrize('installer', SHELL_INSTALLERS)
def test_a_target_that_becomes_a_git_checkout_during_the_build_is_refused(tmp_path, installer):
    checkout = _repository(tmp_path / 'checkout')
    target = tmp_path / 'installed/ros2-engineering-skills'
    stale = _fake_install(target)
    (checkout / 'scripts').mkdir()
    (checkout / 'scripts/install_skill.py').write_text(
        'import os\n\nos.mkdir(%r)\n' % str(target / '.git'), encoding='utf-8')
    code, output = _install(installer, checkout, target, '--force')
    assert code == 1 and 'it holds a .git entry' in output, output
    assert (target / '.git').is_dir()
    _assert_previous_kept(target, stale)


@pytest.mark.parametrize('installer', SHELL_INSTALLERS)
def test_a_link_to_a_checkout_is_not_answered_with_a_command_that_is_refused(tmp_path, installer):
    checkout = _repository(tmp_path / 'checkout')
    other = _repository(tmp_path / 'other')
    download = tmp_path / 'download'  # a ZIP file from the web page has no .git
    shutil.copytree(checkout, download, ignore=shutil.ignore_patterns('.git'))
    copy = _fake_install(tmp_path / 'copy').parent
    places = {'this': (checkout, checkout), 'another': (checkout, other), 'this-download': (download, download),
              'a-copy': (checkout, copy), 'nothing': (checkout, tmp_path / 'moved-away')}
    before = [_tree(path) for path in (checkout, other, download, copy)]
    for name, (source, leads_to) in places.items():
        target = tmp_path / name
        target.symlink_to(leads_to, target_is_directory=True)
        code, output = _install(installer, source, target, '--force')
        assert code == 1 and 'symbolic link' in output and str(leads_to.resolve()) in output, output
        advice = 'Re-run with' if name in ('a-copy', 'nothing') else 'git pull'
        assert [text for text in ('Re-run with', 'git pull') if text in output] == [advice], (name, output)
        assert target.is_symlink()
    assert [_tree(path) for path in (checkout, other, download, copy)] == before


@pytest.mark.parametrize('installer', SHELL_INSTALLERS)
def test_the_home_directory_is_not_replaced_under_another_name(tmp_path, installer):
    checkout = _repository(tmp_path / 'checkout')
    home = tmp_path / 'data/me'
    _fake_install(home)
    (tmp_path / 'home').symlink_to(home, target_is_directory=True)
    env = _with_home(tmp_path, tmp_path / 'home')
    for flags in (('--force', '--dry-run'), ('--force',)):
        outcome = _install(installer, checkout, home, *flags, env=env)
        assert (home / 'stale.txt').is_file(), outcome
        _assert_unsafe(installer, outcome, 'it is the home directory')
    # The default target lies in it and is still installed and replaced.
    target = tmp_path / 'home/.agents/skills/ros2-engineering-skills'
    for flags in ((), ('--force',)):
        code, output = _install(installer, checkout, target, *flags, env=env)
        assert code == 0 and (target / 'SKILL.md').is_file(), (flags, output)


# --------------------------------------------- names that a shell can misread

@pytest.mark.parametrize('installer', SHELL_INSTALLERS)
def test_a_target_path_with_a_newline_is_refused(tmp_path, installer):
    checkout = _repository(tmp_path / 'checkout')
    start = tmp_path / 'start\n'
    start.mkdir()
    before = _tree(tmp_path)
    # A relative target gets the newline only from the current directory.
    for target, cwd in ((str(tmp_path / 'skill') + '\n', tmp_path), ('skill', start), ('.', start),
                        (tmp_path / 'a\nb/skill', tmp_path)):
        for flags in (('--dry-run',), ()) if installer == 'sh' else ((),):
            code, output = _install(installer, checkout, target, *flags, cwd=cwd)
            assert _tree(tmp_path) == before, (target, flags, output)
            assert code == (2 if installer == 'sh' else 1), (target, flags, output)
            assert 'a target path with a newline in it is not supported' in output, output


def test_install_sh_in_a_directory_whose_name_ends_in_a_newline_is_refused(tmp_path):
    # Without its newline the name is that of another checkout.
    checkout = _repository(tmp_path / 'checkout\n')
    other = _repository(tmp_path / 'checkout')
    before = _tree(tmp_path)
    for target in (tmp_path / 'skill', checkout.parent / 'checkout'):
        code, output = _install('sh', checkout, target, '--force', '--dry-run')
        assert code == 2 and 'cannot tell the directory of this checkout' in output, output
    assert _tree(tmp_path) == before and other.is_dir()


@pytest.mark.parametrize('how', ['standard-input', 'argument'])
def test_install_sh_without_a_file_name_installs_the_current_directory(tmp_path, how):
    # Read from standard input or given to `bash -c`, the script has no name of its own.
    checkout = _repository(tmp_path / 'checkout')
    text = INSTALL_SH.read_text(encoding='utf-8')
    command, given = (['bash', '-s', '--'], text) if how == 'standard-input' else (['bash', '-c', text, 'sh'], None)
    before = _tree(checkout)
    code, output = _start([*command, '--target', str(tmp_path / 'skill')], cwd=checkout, input=given)
    assert code == 0 and (tmp_path / 'skill/references/note.md').is_file(), output
    outcome = _start([*command, '--target', str(checkout), '--force'], cwd=checkout, input=given)
    _assert_unsafe('sh', outcome, str(checkout))
    assert _tree(checkout) == before


@pytest.mark.parametrize('found', ['here', 'elsewhere'])
def test_install_sh_ignores_cdpath(tmp_path, found):
    # With CDPATH set, `cd` may enter another directory of the same name, and it prints where it went.
    checkout = _repository(tmp_path / 'real/checkout')
    other = _repository(tmp_path / 'elsewhere/checkout')
    env = {**os.environ, 'CDPATH': str(tmp_path / ('real' if found == 'here' else 'elsewhere'))}
    before = _tree(tmp_path)
    command = ['bash', 'checkout/install.sh', '--target']
    done = subprocess.run([*command, str(tmp_path / 'skill'), '--dry-run'], cwd=tmp_path / 'real', env=env,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[:3] == ['mode=copy', f'source={checkout}', f'target={tmp_path / "skill"}']
    outcome = _start([*command, str(checkout), '--force', '--dry-run'], cwd=tmp_path / 'real', env=env)
    _assert_unsafe('sh', outcome, str(checkout))
    assert _tree(tmp_path) == before and other.is_dir()


@needs_pwsh
def test_the_check_of_the_windows_job_runs_here_too(tmp_path):
    result = subprocess.run([PWSH, '-NoProfile', '-NonInteractive', '-File',
                             str(ROOT / 'tests/installer_alias_check.ps1')], capture_output=True, text=True,
                            timeout=120, env={**GIT_ENV, 'RUNNER_TEMP': str(tmp_path)})
    assert result.returncode == 0 and '11 targets refused' in result.stdout, result.stdout + result.stderr


@needs_pwsh
def test_the_class_that_only_windows_uses_compiles_as_csharp_5(tmp_path):
    # Windows PowerShell 5.1 hands it to the C# 5 compiler of the .NET Framework.
    text = INSTALL_PS1.read_text(encoding='utf-8')
    source = text.split("$FinalPathSource = @'\n", 1)[1].split("\n'@\n", 1)[0]
    (tmp_path / 'final.cs').write_text(source, encoding='utf-8')
    result = subprocess.run(
        [PWSH, '-NoProfile', '-NonInteractive', '-Command',
         f"Add-Type -TypeDefinition (Get-Content -Raw -LiteralPath '{tmp_path / 'final.cs'}') "
         "-CompilerOptions '-langversion:5'; [Ros2SkillInstaller.FinalPath].GetMethod('Of').ReturnType.Name"],
        capture_output=True, text=True, timeout=120)
    assert (result.returncode, result.stdout.strip()) == (0, 'String'), result.stdout + result.stderr
