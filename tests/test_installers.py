"""Tests for the portable checkout installers."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INSTALL_SH = ROOT / 'install.sh'
INSTALL_PS1 = ROOT / 'install.ps1'
# Shared with tests/test_portable_installer.py and the windows-installer job.
IDENTITY_CASES = json.loads((ROOT / 'tests/provenance_identity_cases.json')
                            .read_text(encoding='utf-8'))['cases']
PWSH = shutil.which('pwsh')
needs_pwsh = pytest.mark.skipif(PWSH is None, reason='requires PowerShell 7 (pwsh)')


def _run(*args, script=INSTALL_SH, env=None):
    return subprocess.run(
        ['bash', str(script), *map(str, args)],
        capture_output=True,
        text=True,
        env=env,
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
            result = subprocess.run(['bash', str(INSTALL_SH), '--target', str(target), '--force', *extra],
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
    assert re.search(r'Python (\d+\.\d+)\+ is required',
                     (ROOT / 'README.md').read_text(encoding='utf-8')).group(1) == needed.group(1)


def test_shell_installer_needs_the_python_the_readme_requires():
    import re
    needed = re.search(r'^MINIMUM_PYTHON="(\d+\.\d+)"$',
                       INSTALL_SH.read_text(encoding='utf-8'), re.MULTILINE)
    assert needed, 'install.sh must declare MINIMUM_PYTHON'
    assert re.search(r'Python (\d+\.\d+)\+ is required',
                     (ROOT / 'README.md').read_text(encoding='utf-8')).group(1) == needed.group(1)


def test_link_install(tmp_path):
    target = tmp_path / 'skill'
    result = _run('--target', target, '--link')
    assert result.returncode == 0, result.stderr
    assert target.is_symlink()
    assert target.resolve() == ROOT.resolve()


def test_unsafe_target_is_rejected():
    result = _run('--target', '/')
    assert result.returncode == 2
    assert 'refusing unsafe target' in result.stderr


def test_target_inside_checkout_is_rejected():
    target = ROOT / 'nested-install-target'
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
CHECKOUT_IGNORES = shutil.ignore_patterns('.git', '.venv', 'venv', '__pycache__', '.pytest_cache',
                                          '.mypy_cache', '.coverage', '.hypothesis', 'htmlcov')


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
    assert (ROOT / 'SKILL.md').is_file()  # removing the staged link never reaches the checkout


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
        _fake_install(target)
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


def test_install_sh_fails_closed_when_the_manifest_cannot_be_checked(tmp_path):
    # Without scripts/install_skill.py beside it, the check cannot run.
    source = tmp_path / 'source'
    source.mkdir()
    for name in ('install.sh', 'SKILL.md'):
        shutil.copy2(ROOT / name, source / name)
    dst = _legacy(tmp_path)
    (dst / 'INSTALL_PROVENANCE.json').write_text(
        '{"schema_version": 1, "skill_name": "ros2-engineering-skills"}', encoding='utf-8')
    result = _run('--target', dst, '--force', '--dry-run', script=source / 'install.sh')
    assert result.returncode == 1
    assert 'the manifest could not be checked' in result.stderr


# ------------------------------------------------------ install.ps1 twins (pwsh)

def _pwsh(*args, script=INSTALL_PS1, env=None):
    return subprocess.run([PWSH, '-NoProfile', '-NonInteractive', '-File', str(script),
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
    result = _pwsh('-Target', target, '-Force')
    assert result.returncode == 0, result.stdout + result.stderr
    assert not stale.exists() and _leftovers(tmp_path) == []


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
         f"& '{INSTALL_PS1}' -Target '{target}'; exit $LASTEXITCODE"],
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
