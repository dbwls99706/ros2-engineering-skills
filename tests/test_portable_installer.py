"""Portable installs never register hooks or replace unrelated files."""

import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from unittest.mock import Mock

import pytest

from scripts import install_skill as installer
from tests.test_installers import (CLOSED_REPOSITORIES, GIT_ENV, MOUNTED_REPOSITORIES, _add_worktree, _git,
                                   _mounted, _move_repository, _start_closed, _tree)
from tests.test_skill_contract import bundle as contract_bundle  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def source(request):
    bundle = request.getfixturevalue('contract_bundle')
    (bundle / 'README.md').write_text('# Test fixture\n')
    (bundle / 'requirements.txt').write_text('PyYAML>=6,<7\n')
    for folder in ('evals', 'examples'):
        (bundle / folder).mkdir()
    for name in ('CONTRIBUTING.md', 'SECURITY.md', 'ROADMAP.md', 'CHANGELOG.md'):
        (bundle / name).write_text('# Synthetic fixture\n')
    shutil.copy2(ROOT / 'scripts/validate_skill.py', bundle / 'scripts/validate_skill.py')
    return bundle


def target(source):
    return source.parent / 'installed' / installer.NAME


def test_copy_is_knowledge_only(source):
    out = installer.install(source, target(source))
    assert out['hooks_installed'] is False
    assert (target(source) / 'agents/openai.yaml').is_file()
    assert not (target(source) / '.claude-plugin').exists()
    assert not (target(source) / 'hooks').exists()


def test_dry_run_changes_nothing(source):
    assert installer.install(source, target(source), dry_run=True)['status'] == 'dry-run'
    assert not target(source).parent.exists()


def _rewrite(name, old, new):
    def edit(source):
        path = source / name
        text = path.read_text(encoding='utf-8')
        assert old in text
        path.write_text(text.replace(old, new), encoding='utf-8')
    return edit


def _link_to(name):
    def edit(source):
        (source / name).parent.mkdir(exist_ok=True)
        (source / name).exists() or (source / name).write_text('{}', encoding='utf-8')
        _rewrite('SKILL.md', 'Read `', f'[See]({name}). Read `')(source)
    return edit


@pytest.mark.parametrize('edit,reason', [
    (lambda source: None, None),
    (_link_to('docs/sources.json'), None),
    (_rewrite('SKILL.md', 'metadata:\n  version: "1.3.0"\n', ''), 'version'),
    (_rewrite('SKILL.md', '"1.3.0"', '" "'), 'version'),
    (_rewrite('SKILL.md', 'license: Apache-2.0', 'license: 3'), 'license must be a nonempty string'),
    (_rewrite('SKILL.md', 'license: Apache-2.0', 'license: !!timestamp x'), 'YAML value that cannot be read'),
    # The checkout may have any name, the installation only the one of this skill.
    (_rewrite('SKILL.md', 'name: ros2-engineering-skills', 'name: other-skill'), 'Installed directory name must match'),
    (_rewrite('agents/openai.yaml', 'engineering-skills for', 'engineering-skills-old for'), 'Codex default_prompt'),
    (lambda source: (source / 'references/test.md').unlink(), 'Missing or escaping bundle file: references/test.md'),
    (lambda source: (source / 'scripts/validate_skill.py').unlink(), 'validate_skill.py'),
    # In the repository, but no installer of this layout copies them.
    (_link_to('hooks/hooks.json'), 'Missing or escaping bundle file: hooks/hooks.json'),
    (_link_to('tests/run_unit_tests.py'), 'Missing or escaping bundle file: tests/run_unit_tests.py'),
    (_link_to('references/draft.md~'), 'Missing or escaping bundle file: references/draft.md~')])
def test_a_dry_run_judges_the_source_as_the_installation_does(source, edit, reason):
    edit(source)
    before = _tree(source)
    for dry_run in (True, False):
        if reason is None:
            report = installer.install(source, target(source), dry_run=dry_run)
            assert report['status'] == ('dry-run' if dry_run else 'installed')
            assert not dry_run or report['metadata_checked'] is True
        else:
            with pytest.raises(ValueError, match=re.escape(reason)):
                installer.install(source, target(source), dry_run=dry_run)
        assert target(source).exists() is (reason is None and not dry_run)
        assert not dry_run or not target(source).parent.exists()
    assert _tree(source) == before


def test_a_dry_run_leaves_no_copy_behind_and_no_trace_in_git(source, git, tmp_path_factory, monkeypatch):
    temporary = tmp_path_factory.mktemp('temporary')
    monkeypatch.setattr(installer.tempfile, 'tempdir', str(temporary))
    git(source, 'init', '--quiet', '--template=')
    git(source, 'add', '.')
    git(source, 'commit', '--quiet', '-m', 'only commit')
    os.utime(source / 'SKILL.md')  # Git would like to look at the file again and to note that in its index
    before = _tree(source)
    installer.install(source, target(source), dry_run=True)
    (source / 'references/test.md').unlink()
    with pytest.raises(ValueError):
        installer.install(source, target(source), dry_run=True)
    after = {name: entry for name, entry in _tree(source).items() if name != 'references/test.md'}
    assert after == {name: entry for name, entry in before.items() if name != 'references/test.md'}
    assert list(temporary.iterdir()) == []


@pytest.mark.parametrize('module', [
    'raise ImportError("a library is missing")\n', '', None], ids=['cannot-start', 'empty', 'plain-directory'])
def test_a_dry_run_without_pyyaml_says_what_it_did_not_check(source, module):
    # Absent, broken, or only a directory of that name, which Python imports as well.
    modules = source.parent / 'modules'
    (modules / 'yaml').mkdir(parents=True)
    if module is not None:
        (modules / 'yaml/__init__.py').write_text(module, encoding='utf-8')
    shutil.copy2(ROOT / 'scripts/install_skill.py', source / 'scripts/install_skill.py')
    # -S: without the installed packages, where a real PyYAML would come first.
    command = [sys.executable, '-B', *(['-S'] if module is None else []), str(source / 'scripts/install_skill.py'),
               '--target', str(target(source))]
    env = {**os.environ, 'PYTHONPATH': str(modules)}
    done = subprocess.run([*command, '--dry-run'], capture_output=True, text=True, timeout=60, env=env)
    assert done.returncode == 0 and done.stderr == '', done.stdout + done.stderr
    assert json.loads(done.stdout)['metadata_checked'] is False
    done = subprocess.run(command, capture_output=True, text=True, timeout=60, env=env)
    assert done.returncode == 1 and done.stderr == ''
    assert 'PyYAML is required' in json.loads(done.stdout)['error']
    assert not target(source).exists()


def test_a_dry_run_does_not_start_the_scripts(source):
    # docs/CLIENT_COMPATIBILITY.md says so: only an installation runs them.
    (source / 'scripts/broken.py').write_text('def broken(:\n', encoding='utf-8')
    assert installer.install(source, target(source), dry_run=True)['metadata_checked'] is True
    with pytest.raises(ValueError, match='runtime check: scripts/broken.py'):
        installer.install(source, target(source))
    assert not target(source).exists()


def test_existing_install_needs_force(source):
    installer.install(source, target(source))
    with pytest.raises(ValueError, match='--force'):
        installer.install(source, target(source))


def test_force_replaces_only_skill(source):
    dst = target(source)
    installer.install(source, dst)
    (dst / 'stale.txt').write_text('stale')
    sibling = dst.parent / 'keep.txt'
    sibling.write_text('keep')
    installer.install(source, dst, force=True, discard_local_changes=True)
    assert not (dst / 'stale.txt').exists()
    assert sibling.read_text() == 'keep'


def test_force_alone_refuses_a_drifted_install(source):
    dst = target(source)
    installer.install(source, dst)
    (dst / 'stale.txt').write_text('stale')
    with pytest.raises(ValueError, match='added: stale.txt'):
        installer.install(source, dst, force=True)
    assert (dst / 'stale.txt').read_text() == 'stale'


def test_validation_failure_preserves_previous_install(source):
    dst = target(source)
    installer.install(source, dst)
    previous = (dst / 'SKILL.md').read_text()
    (source / 'SKILL.md').write_text('broken')
    with pytest.raises(ValueError, match='failed validation'):
        installer.install(source, dst, force=True)
    assert (dst / 'SKILL.md').read_text() == previous


@pytest.mark.parametrize('dry_run', [True, False])
def test_a_full_disk_leaves_the_previous_install(source, monkeypatch, dry_run):
    dst = target(source)
    installer.install(source, dst)
    (dst / 'mine.txt').write_text('mine')
    before = _tree(dst.parent)
    copy = shutil.copy2

    def fails_later(entry, to, **options):
        if Path(entry).name == 'CHANGELOG.md':  # after the directories
            raise OSError(errno.ENOSPC, 'No space left on device')
        return copy(entry, to, **options)

    monkeypatch.setattr(shutil, 'copy2', fails_later)
    with pytest.raises(OSError, match='No space left on device'):
        installer.install(source, dst, force=True, discard_local_changes=True, dry_run=dry_run)
    after = _tree(dst.parent)
    assert after == before


def test_rename_failure_restores_previous_install(source, monkeypatch):
    dst = target(source)
    installer.install(source, dst)
    (dst / 'keep.txt').write_text('previous')
    rename = Path.rename

    def fail_final(path, to):
        if '.skill-install-' in str(path) and path.name == installer.NAME:
            raise OSError('cannot rename staging')
        return rename(path, to)

    monkeypatch.setattr(Path, 'rename', fail_final)
    with pytest.raises(OSError, match='cannot rename'):
        installer.install(source, dst, force=True, discard_local_changes=True)
    assert (dst / 'keep.txt').read_text() == 'previous'


@pytest.mark.parametrize('place', ['source', 'inside', 'parent', 'wrong-name'])
def test_unsafe_destinations(source, place):
    dst = {'source': source, 'inside': source / 'nested' / installer.NAME,
           'parent': source.parent, 'wrong-name': source.parent / 'wrong'}[place]
    with pytest.raises(ValueError):
        installer.install(source, dst, force=True)


def test_force_does_not_replace_unrelated_directory(source):
    dst = target(source)
    dst.mkdir(parents=True)
    (dst / 'private.txt').write_text('preserve')
    with pytest.raises(ValueError, match='not a skill'):
        installer.install(source, dst, force=True)
    assert (dst / 'private.txt').read_text() == 'preserve'


def test_target_symlink_is_never_followed(source):
    dst = target(source)
    dst.parent.mkdir()
    other = source.parent / 'other'
    other.mkdir()
    dst.symlink_to(other, target_is_directory=True)
    with pytest.raises(ValueError, match='symlink'):
        installer.install(source, dst, force=True)
    assert dst.is_symlink() and other.is_dir()


def test_nested_symlinks_rejected(source):
    (source / 'references/link').symlink_to(source / 'SKILL.md')
    with pytest.raises(ValueError, match='symlinks'):
        installer.install(source, target(source))


def test_incomplete_bundle_rejected(source):
    (source / 'requirements.txt').unlink()
    with pytest.raises(ValueError, match='Incomplete'):
        installer.install(source, target(source))


def test_bytecode_excluded(source):
    (source / 'scripts/__pycache__').mkdir()
    (source / 'scripts/__pycache__/temp.pyc').write_bytes(b'test')
    installer.install(source, target(source))
    assert not (target(source) / 'scripts/__pycache__').exists()


@pytest.mark.parametrize('client,directory', list(installer.CLIENT_DIRS.items()))
def test_discovery_paths(tmp_path, client, directory):
    expected = tmp_path / directory / 'skills' / installer.NAME
    assert installer.destination(client, home=tmp_path) == expected
    assert installer.destination(client, project=tmp_path) == expected


def test_cli_target_and_project_conflict():
    with pytest.raises(SystemExit) as exc:
        installer.main(['--project', '/project', '--target', '/target'])
    assert exc.value.code == 2


def test_cli_returns_install_report(monkeypatch, capsys, tmp_path):
    run = Mock(return_value={'status': 'dry-run'})
    monkeypatch.setattr(installer, 'install', run)
    assert installer.main(['--client', 'codex', '--project', str(tmp_path), '--dry-run']) == 0
    assert run.call_args.args[1] == installer.destination('codex', project=tmp_path)
    assert json.loads(capsys.readouterr().out)['status'] == 'dry-run'


@pytest.mark.parametrize('exc', [ValueError('bad'), OSError('no access'),
                                 subprocess.TimeoutExpired('validator', 20)])
def test_cli_reports_failure(monkeypatch, capsys, exc):
    monkeypatch.setattr(installer, 'install', Mock(side_effect=exc))
    assert installer.main(['--target', '/tmp/ros2-engineering-skills']) == 1
    assert json.loads(capsys.readouterr().out)['status'] == 'error'


def test_zero_exit_without_valid_report_is_not_installed(source, monkeypatch):
    monkeypatch.setattr(installer.subprocess, 'run',
                        lambda *_, **options: Mock(returncode=0, stdout='{}' if options.get('text') else b'{}'))
    with pytest.raises(ValueError, match='unrecognized report'):
        installer.install(source, target(source))
    assert not target(source).exists()


def test_double_rename_failure_preserves_recoverable_backup(source, monkeypatch):
    dst = target(source)
    installer.install(source, dst)
    (dst / 'keep.txt').write_text('original must survive')
    rename = Path.rename

    def fail_swap_and_restore(path, to):
        if '.skill-install-' in str(path) or path.name == 'previous':
            raise OSError('simulated rename failure')
        return rename(path, to)

    monkeypatch.setattr(Path, 'rename', fail_swap_and_restore)
    with pytest.raises(OSError, match='preserved at') as error:
        installer.install(source, dst, force=True, discard_local_changes=True)
    backups = list(dst.parent.glob('.skill-backup-*/previous'))
    assert len(backups) == 1
    assert str(backups[0]) in str(error.value)
    assert (backups[0] / 'keep.txt').read_text() == 'original must survive'
    assert not list(dst.parent.glob('.skill-install-*'))
    assert not (dst.parent / ('.' + installer.NAME + '.install-lock')).exists()


def test_backup_rename_failure_leaves_original(source, monkeypatch):
    dst = target(source)
    installer.install(source, dst)
    (dst / 'keep.txt').write_text('original')
    rename = Path.rename

    def refuse_backup(path, to):
        if path == dst:
            raise OSError('cannot move original')
        return rename(path, to)

    monkeypatch.setattr(Path, 'rename', refuse_backup)
    with pytest.raises(OSError, match='cannot move original'):
        installer.install(source, dst, force=True, discard_local_changes=True)
    assert (dst / 'keep.txt').read_text() == 'original'
    assert not list(dst.parent.glob('.skill-backup-*'))


@pytest.mark.parametrize('moment', ['before-aside', 'after-aside', 'before-swap', 'after-swap'])
def test_an_interruption_of_the_swap_loses_nothing(source, monkeypatch, capsys, moment):
    dst = target(source)
    installer.install(source, dst)
    (dst / 'keep.txt').write_text('mine')
    before = _tree(dst)
    rename = Path.rename

    def interrupted(path, to):
        step = 'aside' if path == dst else 'swap' if '.skill-install-' in str(path) else 'restore'
        if moment == 'before-' + step:
            raise KeyboardInterrupt
        result = rename(path, to)
        if moment == 'after-' + step:
            raise KeyboardInterrupt
        return result

    monkeypatch.setattr(Path, 'rename', interrupted)
    with pytest.raises(KeyboardInterrupt):
        installer.install(source, dst, force=True, discard_local_changes=True)
    backups = list(dst.parent.glob('.skill-backup-*/previous'))
    if moment == 'after-swap':
        assert len(backups) == 1 and _tree(backups[0]) == before
        assert str(backups[0]) in capsys.readouterr().err and not (dst / 'keep.txt').exists()
    else:
        assert _tree(dst) == before and not list(dst.parent.glob('.skill-backup-*'))
    assert not list(dst.parent.glob('.skill-install-*'))
    assert not (dst.parent / ('.' + installer.NAME + '.install-lock')).exists()


def test_backup_cleanup_failure_is_reported_without_rollback(source, monkeypatch):
    dst = target(source)
    installer.install(source, dst)
    rmtree = shutil.rmtree

    def refuse_backup_cleanup(path, *args, **kwargs):
        if Path(path).name.startswith('.skill-backup-'):
            raise OSError('backup cleanup refused')
        return rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, 'rmtree', refuse_backup_cleanup)
    report = installer.install(source, dst, force=True)
    assert report['status'] == 'installed'
    assert Path(report['backup_retained']).is_dir()
    assert (dst / 'SKILL.md').is_file()


def test_installer_lock_refuses_concurrent_writer(source):
    dst = target(source)
    dst.parent.mkdir()
    lock = dst.parent / ('.' + installer.NAME + '.install-lock')
    lock.mkdir()
    with pytest.raises(ValueError, match='lock exists'):
        installer.install(source, dst)
    assert lock.is_dir()
    assert not dst.exists()


def test_target_rechecked_after_lock_is_acquired(source, monkeypatch):
    dst = target(source)
    dst.parent.mkdir()
    check_target = installer.check_target
    calls = []

    def race(target_path, force):
        calls.append(target_path)
        if len(calls) == 2:
            dst.mkdir()
            (dst / 'private.txt').write_text('unrelated concurrent creator')
        check_target(target_path, force)

    monkeypatch.setattr(installer, 'check_target', race)
    with pytest.raises(ValueError, match='not a skill'):
        installer.install(source, dst, force=True)
    assert (dst / 'private.txt').read_text() == 'unrelated concurrent creator'


# ------------------------------------------------------------------ provenance

def manifest_of(dst):
    return json.loads((dst / installer.PROVENANCE).read_text(encoding='utf-8'))


def verify(dst, capsys):
    code = installer.main(['--verify', '--target', str(dst)])
    return code, json.loads(capsys.readouterr().out)


@pytest.fixture
def git(monkeypatch):
    """Git without the settings of this computer; returns the function that runs it."""
    for name in [name for name in os.environ if name.startswith('GIT_')]:
        monkeypatch.delenv(name)
    for name, value in GIT_ENV.items():
        monkeypatch.setenv(name, value)
    return _git


def test_manifest_records_every_installed_file(source):
    dst = target(source)
    report = installer.install(source, dst)
    manifest = manifest_of(dst)
    assert manifest['schema_version'] == installer.PROVENANCE_SCHEMA
    assert manifest['hash_algorithm'] == 'sha256'
    assert manifest['skill_name'] == installer.NAME
    assert manifest['source_version'] == '1.3.0'
    assert manifest['installer'] == 'scripts/install_skill.py'
    assert manifest['installer_version'] == installer.INSTALLER_VERSION
    assert manifest['layout'] == 'knowledge-only'
    assert manifest['installed_at'].endswith('Z')
    assert report['provenance'] == installer.PROVENANCE
    assert report['source_version'] == '1.3.0'
    assert report['installer_version'] == installer.INSTALLER_VERSION
    assert installer.PROVENANCE not in manifest['files']
    on_disk = {p.relative_to(dst).as_posix() for p in dst.rglob('*') if p.is_file()}
    assert set(manifest['files']) == on_disk - {installer.PROVENANCE}
    for relative, digest in manifest['files'].items():
        assert installer.sha256_file(dst / relative) == digest


@pytest.mark.parametrize('version', ['"1.3.0"', "'1.3.0'", '1.3.0', '"1.3.0"   # released', "\n    '1.3.0'"])
def test_the_hooks_of_an_installed_copy_name_the_version_of_its_record(source, version):
    skill = source / 'SKILL.md'
    text = skill.read_text(encoding='utf-8')
    assert 'version: "1.3.0"' in text
    skill.write_text(text.replace('version: "1.3.0"', 'version: ' + version), encoding='utf-8')
    for path in (ROOT / 'scripts').glob('*.py'):
        shutil.copy2(path, source / 'scripts')
    dst = target(source)
    recorded = installer.install(source, dst)['source_version']
    # The copy has no plugin.json to fall back on. What stands on a line of its own the hooks do not read.
    expected = None if '\n' in version else recorded
    env = dict(os.environ, SKILL_WORKSPACE=str(source.parent / 'ws'))
    (source.parent / 'ws').mkdir()
    for script, payload in (('skill_validate_hook.py', {'tool_name': 'Write', 'tool_input': {
            'file_path': 'a.py', 'content': ''}}), ('skill_stop_hook.py', {}), ('skill_workspace_hook.py', {})):
        done = subprocess.run([sys.executable, '-B', str(dst / 'scripts' / script)], input=json.dumps(payload),
                              capture_output=True, text=True, env=env, timeout=30)
        assert (recorded, json.loads(done.stdout)['bundle_version']) == ('1.3.0', expected), script


def test_manifest_excludes_bytecode(source):
    (source / 'scripts/__pycache__').mkdir()
    (source / 'scripts/__pycache__/temp.pyc').write_bytes(b'test')
    installer.install(source, target(source))
    assert not any(p.startswith('scripts/__pycache__') for p in manifest_of(target(source))['files'])


def test_dry_run_names_the_manifest_without_writing_it(source):
    report = installer.install(source, target(source), dry_run=True)
    assert report['provenance'] == installer.PROVENANCE
    assert not target(source).parent.exists()


def test_source_commit_is_unknown_outside_a_checkout(source):
    assert installer.source_commit(source) == (None, None)
    installer.install(source, target(source))
    manifest = manifest_of(target(source))
    assert manifest['source_commit'] is None and manifest['source_dirty'] is None


def head_of(checkout):
    return subprocess.run(['git', '-C', str(checkout), 'rev-parse', 'HEAD'], env=GIT_ENV,
                          capture_output=True, text=True, check=True).stdout.strip()


def committed(checkout):
    """Make the bundle a checkout whose installed paths are as in its one commit."""
    repository(checkout)


def write(root, *names):
    for name in names:
        path = Path(os.fsdecode(os.fsencode(root) + b'/' + os.fsencode(name)))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('new\n', encoding='utf-8')


def test_the_commit_and_the_state_of_the_source_are_recorded(source, git):
    committed(source)
    installer.install(source, target(source))
    manifest = manifest_of(target(source))
    assert (manifest['source_commit'], manifest['source_dirty']) == (head_of(source), False)
    write(source, 'references/test.md')
    installer.install(source, target(source), force=True)
    assert manifest_of(target(source))['source_dirty'] is True


# What is done to a clean checkout, and whether the copied files then differ from its commit.
CHANGES = {
    'nothing': (lambda root: None, False),
    'touched': (lambda root: os.utime(root / 'README.md', (1, 1)), False),
    'modified': (lambda root: write(root, 'README.md'), True),
    'untracked': (lambda root: write(root, 'references/local-note.md'), True),
    'ignored-by-git-but-copied': (lambda root: write(root, 'evals/history/2026-10.jsonl'), True),
    'outside-the-bundle': (lambda root: write(root, 'tests/test_new.py', 'notes.md'), False),
    'generated': (lambda root: write(root, 'scripts/__pycache__/a.pyc', 'references/test.md.swp', 'docs/notes.md~',
                                     'scripts/coverage.xml', 'docs/htmlcov/index.html'), False),
    'deleted': (lambda root: (root / 'references/test.md').unlink(), True),
    'git-rm': (lambda root: _git(root, 'rm', '--quiet', 'references/test.md'), True),
    'no-longer-tracked': (lambda root: _git(root, 'rm', '--quiet', '--cached', 'references/test.md'), True),
    'renamed': (lambda root: _git(root, 'mv', 'references/test.md', 'references/other.md'), True),
    'moved': (lambda root: (root / 'references/test.md').rename(root / 'references/other.md'), True),
    'renamed-to-a-backup': (lambda root: _git(root, 'mv', 'references/test.md', 'references/test.md~'), True),
    'renamed-into-a-generated-directory': (lambda root: (
        (root / 'references/htmlcov').mkdir(),
        _git(root, 'mv', 'references/test.md', 'references/htmlcov/test.md')), True),
    'renamed-from-a-backup': (lambda root: (
        write(root, 'docs/a~'), _git(root, 'add', '-f', 'docs/a~'), _git(root, 'commit', '--quiet', '-m', 'backup'),
        _git(root, 'mv', 'docs/a~', 'docs/a.md')), True),
    'arrow-and-a-generated-name': (lambda root: write(root, 'docs/x -> htmlcov/note.md'), True),
    'arrow-in-a-file-name': (lambda root: write(root, 'docs/a -> b.swp.md'), True),
    'arrow-in-a-backup-name': (lambda root: write(root, 'docs/a -> b.swp'), False),
    'quotes-spaces-and-hangul': (lambda root: write(root, 'docs/"a"  \ubcf4\uace0\uc11c.md'), True),
    'the-same-as-a-backup': (lambda root: write(root, 'docs/"a"  \ubcf4\uace0\uc11c.md~'), False),
    'staged-and-reverted': (lambda root: (
        write(root, 'README.md'), _git(root, 'add', 'README.md'),
        (root / 'README.md').write_text('# Test fixture\n')), False),
    'intent-to-add': (lambda root: (
        write(root, 'docs/new.md'), _git(root, 'add', '-N', 'docs/new.md')), True),
    'a-repository-below-with-only-a-backup': (lambda root: (
        write(root, 'docs/sub/x~'), _git(root / 'docs/sub', 'init', '--quiet')), True),
}
# Personal settings that change what `git status` or `git diff` prints, or whether they work at all.
GIT_SETTINGS = (
    '', '[status]\nshowUntrackedFiles = no\n', '[status]\nshowUntrackedFiles = all\n',
    '[diff]\norderFile = /no/such/file\n',
    '[core]\nquotePath = false\n[diff]\nrenames = copies\nautoRefreshIndex = false\nrelative = false\n')


def states(source, monkeypatch):
    """What source_commit() says about source under each of GIT_SETTINGS."""
    found = []
    settings = source.parent / 'gitconfig'
    for text in GIT_SETTINGS:
        settings.write_text(text, encoding='utf-8')
        with monkeypatch.context() as patch:
            patch.setenv('GIT_CONFIG_GLOBAL', str(settings))
            found.append(installer.source_commit(source))
    return found


@pytest.mark.parametrize('change', CHANGES)
def test_the_state_of_the_source_follows_the_files_that_get_copied(source, git, monkeypatch, change):
    committed(source)
    write(source, '.git/info/exclude')
    (source / '.git/info/exclude').write_text('*.jsonl\n', encoding='utf-8')
    act, dirty = CHANGES[change]
    act(source)
    assert states(source, monkeypatch) == [(head_of(source), dirty)] * len(GIT_SETTINGS)


@pytest.mark.parametrize('ignored', [False, True], ids=['new', 'ignored-as-a-whole'])
def test_a_new_directory_without_a_file_to_copy_is_no_change(source, git, monkeypatch, ignored):
    committed(source)
    if ignored:
        write(source, '.git/info/exclude')
        (source / '.git/info/exclude').write_text('/docs/new/\n', encoding='utf-8')
    write(source, 'docs/new/x~', 'docs/new/__pycache__/x.pyc')
    assert states(source, monkeypatch) == [(head_of(source), False)] * len(GIT_SETTINGS)
    write(source, 'docs/new/x.md')
    assert states(source, monkeypatch) == [(head_of(source), True)] * len(GIT_SETTINGS)


def test_line_endings_count_only_where_git_does_not_convert_them(source, git):
    committed(source)
    text = (source / 'README.md').read_bytes()
    (source / 'README.md').write_bytes(text.replace(b'\n', b'\r\n'))
    assert installer.source_commit(source) == (head_of(source), True)
    _git(source, 'config', 'core.autocrlf', 'true')
    assert installer.source_commit(source) == (head_of(source), False)


def test_a_merge_conflict_is_a_change(source, git):
    committed(source)
    for where in (('-b', 'side'), ('-',)):
        _git(source, 'checkout', '--quiet', *where)
        (source / 'README.md').write_text(where[0], encoding='utf-8')
        _git(source, 'commit', '--quiet', '-a', '-m', 'edit')
    with pytest.raises(subprocess.CalledProcessError):
        _git(source, 'merge', '--quiet', 'side')
    assert installer.source_commit(source) == (head_of(source), True)


@pytest.mark.parametrize('place', ['htmlcov/bundle', 'old~/bundle', 'vendor/bundle', 'x -> htmlcov/bundle'])
def test_a_name_above_the_bundle_does_not_hide_a_change(source, git, place):
    outer = source.parent / 'outer'
    nested = outer / place
    nested.parent.mkdir(parents=True)
    source.rename(nested)
    for folder in ('evals', 'examples'):
        write(nested, folder + '/note.md')
    _git(outer, 'init', '--quiet', '--template=')
    _git(outer, 'add', '-f', '.')
    _git(outer, 'commit', '--quiet', '-m', 'vendored')
    assert installer.source_commit(nested) == (head_of(outer), False)
    write(nested, 'README.md')
    assert installer.source_commit(nested) == (head_of(outer), True)


# Python's UTF-8 decoder refuses both; Latin-1 names come from old archives.
@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='the file system refuses a name that is not UTF-8')
@pytest.mark.parametrize('name,dirty', [(b'references/caf\xe9.md', True), (b'references/caf\xe9~', False)])
def test_a_name_that_cannot_be_decoded_does_not_stop_the_installation(source, git, name, dirty):
    committed(source)
    _git(source, 'config', 'core.quotePath', 'false')
    write(source, os.fsdecode(name))
    installer.install(source, target(source))
    manifest = manifest_of(target(source))
    assert (manifest['source_commit'], manifest['source_dirty']) == (head_of(source), dirty)
    assert installer.drift_report(target(source))['status'] == 'clean'


def test_a_locale_that_cannot_show_a_name_does_not_stop_the_installation(source, git):
    # A name of a Korean user where Python decodes with the locale, as with a Windows code page.
    committed(source)
    _git(source, 'config', 'core.quotePath', 'false')
    write(source, 'references/\ubcf4\uace0\uc11c.md')
    run = subprocess.run(
        [sys.executable, '-B', '-c', 'import json, sys; sys.path.insert(0, sys.argv[1]); import install_skill as i; '
         'print(json.dumps(i.source_commit(sys.argv[2])))', str(ROOT / 'scripts'), str(source)],
        capture_output=True, text=True, env={**GIT_ENV, 'LC_ALL': 'C', 'PYTHONUTF8': '0', 'PYTHONCOERCECLOCALE': '0'})
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == [head_of(source), True]


def test_the_git_directory_of_another_repository_is_not_read(source, git, monkeypatch):
    # A hook that Git runs in a linked worktree, for example, has GIT_DIR set.
    committed(source)
    other = source.parent / 'other'
    write(other, 'README.md')
    _git(other, 'init', '--quiet')
    _git(other, 'add', '.')
    _git(other, 'commit', '--quiet', '-m', 'other')
    expected = (head_of(source), False)
    assert expected[0] != head_of(other)
    plain = source.parent / 'plain'
    plain.mkdir()
    for variables in ({'GIT_DIR': str(other / '.git')}, {'GIT_INDEX_FILE': str(other / 'missing')},
                      {'GIT_DIR': str(other / '.git'), 'GIT_WORK_TREE': str(other)},
                      {'GIT_COMMON_DIR': str(other / '.git')}, {'GIT_OBJECT_DIRECTORY': str(other / '.git/objects')},
                      {'GIT_DIR': str(other / '.git'), 'GIT_PREFIX': 'docs/'}):
        with monkeypatch.context() as patch:
            for name, value in variables.items():
                patch.setenv(name, value)
            assert installer.source_commit(source) == expected, variables
            assert installer.source_commit(plain) == (None, None), variables


@pytest.mark.skipif(not hasattr(os, 'geteuid') or os.geteuid() != 0, reason='needs a source of another user')
def test_a_setting_from_the_environment_still_counts(source, git, monkeypatch):
    # Git reads the repository of another user only when safe.directory names it.
    committed(source)
    commit = head_of(source)
    for folder, _directories, files in os.walk(source):
        for path in (folder, *(os.path.join(folder, name) for name in files)):
            os.chown(path, 12345, 12345)
    assert installer.source_commit(source) == (None, None)
    monkeypatch.setenv('GIT_CONFIG_COUNT', '1')
    monkeypatch.setenv('GIT_CONFIG_KEY_0', 'safe.directory')
    monkeypatch.setenv('GIT_CONFIG_VALUE_0', str(source))
    assert installer.source_commit(source) == (commit, False)


@pytest.mark.parametrize('failure', [
    subprocess.TimeoutExpired('git', 20), OSError('no memory'), Mock(returncode=128, stdout=b'', stderr=b'fatal')],
    ids=['timeout', 'error', 'exit-code'])
@pytest.mark.parametrize('query', ['diff', 'ls-files'])
def test_changes_that_cannot_be_read_leave_the_commit(source, git, monkeypatch, capsys, query, failure):
    committed(source)
    real_run = subprocess.run

    def run(argv, **kwargs):
        if argv[0] == 'git' and query in argv:
            if isinstance(failure, Exception):
                raise failure
            return failure
        return real_run(argv, **kwargs)

    monkeypatch.setattr(installer.subprocess, 'run', run)
    installer.install(source, target(source))
    code, report = verify(target(source), capsys)
    assert code == 0 and report['status'] == 'clean'
    assert (report['source_commit'], report['source_dirty']) == (head_of(source), None)


def test_editor_backups_are_not_installed(source):
    (source / 'references/test.md~').write_text('backup')
    (source / 'references/.test.md.swp').write_text('swap')
    installer.install(source, target(source))
    assert not (target(source) / 'references/test.md~').exists()
    assert not (target(source) / 'references/.test.md.swp').exists()
    assert 'references/test.md~' not in manifest_of(target(source))['files']


def test_symlink_under_an_ignored_name_is_still_drift(source, capsys):
    dst = target(source)
    installer.install(source, dst)
    outside = source.parent / 'cache_outside'
    outside.mkdir()
    (dst / '.mypy_cache').symlink_to(outside, target_is_directory=True)
    code, report = verify(dst, capsys)
    assert code == 1 and report['symlinks'] == ['.mypy_cache']


@pytest.mark.parametrize('head,returncode', [(b'a' * 40, 1), (b'short', 0), (b'\xff' * 40, 0)],
                         ids=['failed', 'too-short', 'not-a-commit'])
def test_source_commit_rejects_unusable_git_output(source, monkeypatch, head, returncode):
    monkeypatch.setattr(installer.subprocess, 'run',
                        Mock(return_value=Mock(returncode=returncode, stdout=head + b'\n', stderr=b'')))
    assert installer.source_commit(source) == (None, None)


def test_source_commit_tolerates_missing_git(source, monkeypatch):
    monkeypatch.setattr(installer.subprocess, 'run', Mock(side_effect=FileNotFoundError('git')))
    assert installer.source_commit(source) == (None, None)


def test_source_version_requires_metadata_version(source):
    (source / 'SKILL.md').write_text('---\nname: ros2-engineering-skills\n---\nbody\n')
    with pytest.raises(ValueError, match='no version'):
        installer.source_version(source)
    (source / 'SKILL.md').write_text('broken')
    with pytest.raises(ValueError, match='failed validation'):
        installer.source_version(source)


def test_staged_symlink_is_never_recorded(source):
    stage = source.parent / 'stage'
    stage.mkdir()
    (stage / 'link').symlink_to(source / 'SKILL.md')
    with pytest.raises(ValueError, match='symlinks or special files'):
        installer.write_provenance(stage, source)


def test_verify_is_clean_after_install(source, capsys):
    dst = target(source)
    installer.install(source, dst)
    code, report = verify(dst, capsys)
    assert code == 0 and report['status'] == 'clean'
    assert report['source_version'] == '1.3.0'
    assert report['installer_version'] == installer.INSTALLER_VERSION
    assert not any(report[key] for key in ('modified', 'missing', 'added', 'symlinks', 'other'))


def test_verify_reports_modified_missing_and_added(source, capsys):
    dst = target(source)
    installer.install(source, dst)
    (dst / 'README.md').write_text('edited locally\n')
    (dst / 'LICENSE').unlink()
    (dst / 'notes.md').write_text('local note\n')
    code, report = verify(dst, capsys)
    assert code == 1 and report['status'] == 'drifted'
    assert report['modified'] == ['README.md']
    assert report['missing'] == ['LICENSE']
    assert report['added'] == ['notes.md']


def test_generated_caches_are_not_drift(source, capsys):
    dst = target(source)
    installer.install(source, dst)
    for relative in ('.mypy_cache/x', 'htmlcov/index.html', 'coverage.xml', '.hypothesis/y',
                     'scripts/__pycache__/a.pyc', '.pytest_cache/v'):
        path = dst / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('generated')
    code, report = verify(dst, capsys)
    assert code == 0 and report['status'] == 'clean', report


def test_symlink_inside_install_is_drift_and_is_never_opened(source, capsys, monkeypatch):
    dst = target(source)
    installer.install(source, dst)
    outside = source.parent / 'outside.txt'
    outside.write_text('secret')
    outside_dir = source.parent / 'outside_dir'
    outside_dir.mkdir()
    (outside_dir / 'inner.txt').write_text('secret')
    (dst / 'leak').symlink_to(outside)
    (dst / 'leakdir').symlink_to(outside_dir, target_is_directory=True)
    hashed = []
    real_sha256 = installer.sha256_file

    def recording_sha256(path):
        hashed.append(Path(path).resolve())
        return real_sha256(path)

    monkeypatch.setattr(installer, 'sha256_file', recording_sha256)
    code, report = verify(dst, capsys)
    assert code == 1 and report['status'] == 'drifted'
    assert report['symlinks'] == ['leak', 'leakdir']
    assert not any(p.startswith('leakdir') for p in report['added'])
    assert outside.resolve() not in hashed
    assert (outside_dir / 'inner.txt').resolve() not in hashed


@pytest.mark.skipif(not hasattr(os, 'mkfifo'), reason='requires POSIX named pipes')
def test_special_files_are_drift_and_are_never_opened(source, capsys):
    dst = target(source)
    installer.install(source, dst)
    os.mkfifo(dst / 'pipe')
    code, report = verify(dst, capsys)
    assert code == 1 and report['other'] == ['pipe']


@pytest.mark.parametrize('mutate,reason', [
    (lambda m: m.update(hash_algorithm='md5'), 'unsupported hash algorithm'),
    (lambda m: m.update(schema_version=2), 'unsupported provenance schema'),
    (lambda m: m.update(files=['SKILL.md']), 'malformed'),
])
def test_unusable_manifest_is_unverified(source, capsys, mutate, reason):
    dst = target(source)
    installer.install(source, dst)
    manifest = manifest_of(dst)
    mutate(manifest)
    (dst / installer.PROVENANCE).write_text(json.dumps(manifest))
    code, report = verify(dst, capsys)
    assert code == 1 and report['status'] == 'unverified' and reason in report['reason']


def test_broken_or_missing_manifest_is_unverified(source, capsys):
    dst = target(source)
    installer.install(source, dst)
    (dst / installer.PROVENANCE).write_text('{not json')
    assert verify(dst, capsys)[1]['reason'].startswith('unreadable provenance manifest')
    (dst / installer.PROVENANCE).write_text('[]')
    assert verify(dst, capsys)[1]['reason'] == 'provenance manifest is not an object'
    (dst / installer.PROVENANCE).unlink()
    assert verify(dst, capsys)[1]['reason'] == 'no provenance manifest'
    (dst / installer.PROVENANCE).symlink_to(source / 'SKILL.md')
    assert verify(dst, capsys)[1]['reason'] == 'provenance manifest is a symlink'


def test_verify_never_follows_a_target_symlink(source, capsys):
    dst = target(source)
    installer.install(source, dst)
    link = dst.parent / 'alias'
    link.symlink_to(dst, target_is_directory=True)
    code, report = installer.main(['--verify', '--target', str(link)]), json.loads(capsys.readouterr().out)
    assert code == 1 and report['reason'] == 'target is a symlink'
    # The real directory is named so the caller can verify it directly.
    assert report['resolved'] == str(dst.resolve()) and 'resolved path' in report['hint']
    assert verify(Path(report['resolved']), capsys)[0] == 0
    assert verify(dst.parent / 'absent', capsys)[1]['reason'] == 'target does not exist'


def test_force_refuses_a_drifted_install_and_changes_nothing(source):
    dst = target(source)
    installer.install(source, dst)
    (dst / 'README.md').write_text('edited locally\n')
    before = {p: p.read_bytes() for p in dst.rglob('*') if p.is_file()}
    with pytest.raises(ValueError, match='differs from its provenance manifest .*modified: README.md'):
        installer.install(source, dst, force=True)
    assert {p: p.read_bytes() for p in dst.rglob('*') if p.is_file()} == before


def test_force_with_discard_replaces_a_drifted_install(source):
    dst = target(source)
    installer.install(source, dst)
    old_manifest = manifest_of(dst)
    (dst / 'README.md').write_text('edited locally\n')
    report = installer.install(source, dst, force=True, discard_local_changes=True)
    assert report['status'] == 'installed'
    assert (dst / 'README.md').read_text() == '# Test fixture\n'
    assert manifest_of(dst)['files'] == old_manifest['files']
    assert installer.drift_report(dst)['status'] == 'clean'


def test_install_without_manifest_needs_discard(source):
    dst = target(source)
    installer.install(source, dst)
    (dst / installer.PROVENANCE).unlink()
    with pytest.raises(ValueError, match='cannot be verified .*no provenance manifest'):
        installer.install(source, dst, force=True)
    assert not (dst / installer.PROVENANCE).exists()
    installer.install(source, dst, force=True, discard_local_changes=True)
    assert manifest_of(dst)['schema_version'] == installer.PROVENANCE_SCHEMA


def test_cli_discard_requires_force(capsys):
    with pytest.raises(SystemExit) as exc:
        installer.main(['--discard-local-changes', '--target', '/tmp/ros2-engineering-skills'])
    assert exc.value.code == 2
    assert 'requires --force' in capsys.readouterr().err


@pytest.mark.parametrize('extra', [['--force'], ['--dry-run'], ['--force', '--discard-local-changes']])
def test_cli_verify_is_exclusive(capsys, extra):
    with pytest.raises(SystemExit) as exc:
        installer.main(['--verify', '--target', '/tmp/ros2-engineering-skills', *extra])
    assert exc.value.code == 2


def test_cli_verify_reports_errors(monkeypatch, capsys):
    monkeypatch.setattr(installer, 'drift_report', Mock(side_effect=OSError('unreadable')))
    assert installer.main(['--verify', '--target', '/tmp/ros2-engineering-skills']) == 1
    assert json.loads(capsys.readouterr().out)['status'] == 'error'


def test_cli_version(capsys):
    with pytest.raises(SystemExit) as exc:
        installer.main(['--version'])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == installer.INSTALLER_VERSION


# ----------------------------------------------- one ignore rule (I02)

GENERATED = ('scripts/coverage.xml', 'evals/htmlcov/index.html',
             'references/.hypothesis/examples', 'scripts/.mypy_cache/x.json')


def add_generated(root):
    for relative in GENERATED:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('generated by a local tool run\n')


def test_generated_files_in_source_are_neither_installed_nor_recorded(source):
    add_generated(source)
    dst = target(source)
    installer.install(source, dst)
    assert [relative for relative in GENERATED if (dst / relative).exists()] == []
    recorded = manifest_of(dst)['files']
    assert [relative for relative in GENERATED if relative in recorded] == []
    assert 'SKILL.md' in recorded


def test_force_reinstall_with_generated_source_files_needs_no_discard(source):
    add_generated(source)
    dst = target(source)
    installer.install(source, dst)
    assert installer.drift_report(dst)['status'] == 'clean'
    assert installer.install(source, dst, force=True)['status'] == 'installed'


@pytest.mark.parametrize('present', [True, False])
def test_manifest_that_already_records_a_generated_file_is_clean(source, capsys, present):
    # An earlier installer copied and recorded generated files.
    dst = target(source)
    installer.install(source, dst)
    manifest = manifest_of(dst)
    manifest['files']['scripts/coverage.xml'] = hashlib.sha256(b'old\n').hexdigest()
    (dst / installer.PROVENANCE).write_text(json.dumps(manifest))
    if present:
        (dst / 'scripts/coverage.xml').write_text('rewritten by a later run\n')
    code, report = verify(dst, capsys)
    assert code == 0 and report['status'] == 'clean', report


# ------------------------------------------- manifest validity (I03)

FILE_KEYS = ('modified', 'missing', 'added', 'symlinks', 'other')
IDENTITY_CASES = json.loads((ROOT / 'tests/provenance_identity_cases.json')
                            .read_text(encoding='utf-8'))['cases']


def installed(source):
    dst = target(source)
    installer.install(source, dst)
    return dst


def rewrite(dst, mutate):
    manifest = manifest_of(dst)
    mutate(manifest)
    (dst / installer.PROVENANCE).write_text(json.dumps(manifest))


def drop(key):
    return lambda manifest: manifest.pop(key)


def snapshot(root):
    return {p: p.read_bytes() for p in root.rglob('*') if p.is_file() and not p.is_symlink()}


@pytest.mark.parametrize('mutate,needle', [
    (lambda m: m.update(schema_version=True), 'unsupported provenance schema: True (boolean'),
    (lambda m: m.update(schema_version=1.0), 'unsupported provenance schema: 1.0 (number'),
    (lambda m: m.update(skill_name='other'), "skill_name is 'other' (string)"),
    (lambda m: m.update(skill_name='ROS2-Engineering-Skills'), "skill_name is 'ROS2-Engineering-Skills'"),
    (lambda m: m.update(skill_name=None), 'skill_name is None (null)'),
    (drop('skill_name'), 'skill_name is missing'),
])
def test_identity_errors_are_never_clean(source, capsys, mutate, needle):
    dst = installed(source)
    rewrite(dst, mutate)
    code, report = verify(dst, capsys)
    assert code == 1 and report['status'] == 'unverified', report
    assert any(needle in error for error in report['manifest_errors']), report
    # The files are not compared under a manifest that is not trusted.
    assert not any(key in report for key in FILE_KEYS)


@pytest.mark.parametrize('mutate,needle', [
    (drop('source_version'), 'source_version is missing'),
    (drop('installed_at'), 'installed_at is missing'),
    (lambda m: m.update(layout='plugin'), "layout is 'plugin' (string); expected 'knowledge-only'"),
    (lambda m: m.update(source_dirty='yes'), "source_dirty is 'yes' (string)"),
    (lambda m: m.update(source_commit=5), 'source_commit is 5 (integer'),
    (lambda m: m.update(installer_version=2), 'installer_version is 2 (integer'),
])
def test_missing_or_mistyped_schema1_fields_are_never_clean(source, capsys, mutate, needle):
    dst = installed(source)
    rewrite(dst, mutate)
    code, report = verify(dst, capsys)
    assert code == 1 and report['status'] == 'unverified'
    assert any(needle in error for error in report['manifest_errors']), report


@pytest.mark.parametrize('mutate,needle', [
    (lambda m: m['files'].update({'../outside': '0' * 64}), "1 entry with an invalid path (first: '../outside')"),
    (lambda m: m['files'].update({'SKILL.md': 'zz'}), "invalid sha256 digest (first: 'SKILL.md')"),
    (lambda m: m['files'].update({installer.PROVENANCE: '0' * 64}), 'invalid path'),
])
def test_a_broken_file_table_is_a_manifest_error_not_drift(source, capsys, mutate, needle):
    dst = installed(source)
    rewrite(dst, mutate)
    code, report = verify(dst, capsys)
    assert code == 1 and report['status'] == 'unverified', report
    assert any(needle in error and 'file table is malformed' in error
               for error in report['manifest_errors']), report
    assert not any(key in report for key in FILE_KEYS)


def test_a_broken_file_table_is_summarised_in_two_lines(source, capsys):
    dst = installed(source)
    rewrite(dst, lambda m: m.update(files={'../x%d' % i: 'z' for i in range(500)}))
    errors = verify(dst, capsys)[1]['manifest_errors']
    assert errors == ["provenance file table is malformed: 500 entries with an invalid path (first: '../x0')",
                      "provenance file table is malformed: 500 entries with an invalid sha256 digest "
                      "(first: '../x0')"]


def test_a_deeply_nested_manifest_is_reported_not_raised(source, capsys):
    dst = installed(source)
    (dst / installer.PROVENANCE).write_text('[' * 100000)
    code, report = verify(dst, capsys)
    assert code == 1 and report['status'] == 'unverified'
    assert report['reason'].startswith('unreadable provenance manifest')
    with pytest.raises(ValueError, match='invalid provenance manifest .*unreadable'):
        installer.install(source, dst, force=True)


@pytest.mark.skipif(not hasattr(os, 'mkfifo'), reason='requires POSIX named pipes')
def test_a_manifest_that_is_not_a_regular_file_is_a_manifest_error(source, capsys):
    # Not reported as a missing manifest: something occupies its name.
    dst = installed(source)
    (dst / installer.PROVENANCE).unlink()
    (dst / installer.PROVENANCE).mkdir()
    report = verify(dst, capsys)[1]
    assert report['reason'] == 'provenance manifest is not a regular file'
    assert report['manifest_errors'] == ['provenance manifest is not a regular file']
    (dst / installer.PROVENANCE).rmdir()
    os.mkfifo(dst / installer.PROVENANCE)  # opening it would block
    report = verify(dst, capsys)[1]
    assert report['reason'] == 'provenance manifest is not a regular file'
    assert report['manifest_errors'] == ['provenance manifest is not a regular file']


def test_force_alone_refuses_an_invalid_manifest_and_names_it(source):
    dst = installed(source)
    rewrite(dst, lambda m: m.update(schema_version=True))
    (dst / 'stale.txt').write_text('stale')
    before = snapshot(dst)
    with pytest.raises(ValueError, match='invalid provenance manifest .*schema.*files were not compared'):
        installer.install(source, dst, force=True)
    assert snapshot(dst) == before
    installer.install(source, dst, force=True, discard_local_changes=True)
    assert installer.drift_report(dst)['status'] == 'clean'
    assert not (dst / 'stale.txt').exists()


def test_discard_never_replaces_a_valid_manifest_of_another_skill(source):
    dst = installed(source)
    rewrite(dst, lambda m: m.update(skill_name='other-skill'))
    before = snapshot(dst)
    with pytest.raises(ValueError, match="names another skill \\('other-skill'\\)"):
        installer.install(source, dst, force=True, discard_local_changes=True)
    assert snapshot(dst) == before


@pytest.mark.parametrize('extra', [{'': 1}, {'Skill_Name': 'ros2-engineering-skills'},
                                   {'SCHEMA_VERSION': 1}])
def test_top_level_empty_or_case_colliding_keys_are_manifest_errors(source, capsys, extra):
    # PowerShell ConvertFrom-Json refuses such an object, so every installer does.
    dst = installed(source)
    rewrite(dst, lambda m: m.update(extra))
    code, report = verify(dst, capsys)
    assert code == 1 and report['status'] == 'unverified', report
    assert report['manifest_errors'][0] in (
        'provenance manifest has an empty key',
        "provenance manifest has keys that differ only in case: 'skill_name' and 'Skill_Name'",
        "provenance manifest has keys that differ only in case: 'schema_version' and 'SCHEMA_VERSION'")


def test_case_colliding_keys_inside_the_file_table_are_valid(source, capsys):
    # File names that differ only in case are distinct files on POSIX.
    dst = installed(source)
    (dst / 'references/Test.md').write_text('# Other case\n')
    rewrite(dst, lambda m: m['files'].update({
        'references/Test.md': hashlib.sha256(b'# Other case\n').hexdigest()}))
    assert verify(dst, capsys)[1]['status'] == 'clean'


@pytest.mark.parametrize('field', ['schema_version', 'skill_name'])
def test_huge_values_give_a_bounded_reason(source, capsys, field):
    dst = installed(source)
    rewrite(dst, lambda m: m.update({field: 'x' * (5 * 1024 * 1024)}))
    code, report = verify(dst, capsys)
    assert code == 1 and report['status'] == 'unverified'
    assert len(report['reason']) < 1000 and len(json.dumps(report['manifest_errors'])) < 1000
    result = subprocess.run(['bash', str(ROOT / 'install.sh'), '--target', str(dst), '--force',
                             '--dry-run'], capture_output=True, text=True)
    assert result.returncode == 1 and 'provenance manifest' in result.stderr
    assert len(result.stderr) < 1000


def test_one_identity_rule_for_install_sh_and_verify(tmp_path, source, capsys):
    # install.sh imports identity_errors and read_manifest; --verify applies
    # the same rule first, so no case accepted by one is refused by the other.
    dst = installed(source)
    full = manifest_of(dst)
    legacy = tmp_path / 'legacy' / installer.NAME
    (legacy / 'references').mkdir(parents=True)
    (legacy / 'SKILL.md').write_text('---\nname: ros2-engineering-skills\n---\n')
    for case in IDENTITY_CASES:
        if case.get('kind', 'text') != 'text':
            continue
        (legacy / installer.PROVENANCE).write_text(case['text'], encoding='utf-8')
        result = subprocess.run(['bash', str(ROOT / 'install.sh'), '--target', str(legacy),
                                 '--force', '--dry-run'], capture_output=True, text=True)
        assert (result.returncode == 0) is case['accept'], (case, result.stderr)
        try:
            manifest = json.loads(case['text'])
        except ValueError:
            continue
        if not isinstance(manifest, dict):
            continue
        # The same identity fields on an otherwise complete manifest.
        merged = {key: value for key, value in full.items()
                  if key not in ('schema_version', 'skill_name')}
        # Spliced as text, so repeated and case-variant keys survive.
        (dst / installer.PROVENANCE).write_text(
            case['text'].rstrip()[:-1] + ', ' + json.dumps(merged)[1:], encoding='utf-8')
        status = verify(dst, capsys)[1]['status']
        if not case['accept']:
            assert status != 'clean', case
        elif set(manifest) <= {'schema_version', 'skill_name'}:
            assert status == 'clean', case


# Nested objects that ConvertFrom-Json cannot read, beyond the shared cases:
# an object where --verify expects a string, and one where it expects a digest.
NESTED_KEY_FIELDS = ({'installer': {'': 1}}, {'files': {'SKILL.md': {'': 1}}})


def test_verify_judges_the_nested_keys_that_install_ps1_refuses(source, capsys):
    # The shared cases that only install.ps1 refuses, each on an otherwise
    # complete manifest: merged into the field they name, never spliced in as
    # a second key of that name. A field the installer does not write is not
    # judged; the file table and the recorded fields are.
    dst = installed(source)
    full = manifest_of(dst)
    cases = [{key: value for key, value in json.loads(case['text']).items()
              if key not in ('schema_version', 'skill_name')}
             for case in IDENTITY_CASES
             if case.get('kind', 'text') == 'text' and case.get('ps1_accept', case['accept']) != case['accept']]
    assert {'files', 'meta'} <= {key for fields in cases for key in fields}
    for fields in cases + list(NESTED_KEY_FIELDS):
        manifest = dict(full)
        for key, value in fields.items():
            manifest[key] = dict(full[key], **value) if isinstance(full.get(key), dict) else value
        (dst / installer.PROVENANCE).write_text(json.dumps(manifest), encoding='utf-8')
        code, report = verify(dst, capsys)
        assert code == int(report['status'] != 'clean'), (fields, report)
        if not set(fields) & set(full):
            assert report['status'] == 'clean', (fields, report)
            continue
        assert report['status'] != 'clean', (fields, report)
        errors = ' | '.join(report.get('manifest_errors', ()))
        if '' in fields.get('files', {}):
            assert "1 entry with an invalid path (first: '')" in errors, report
        if 'installer' in fields:
            assert "installer is {'': 1} (object); expected a non-empty string" in errors, report
        if any(isinstance(value, dict) for value in fields.get('files', {}).values()):
            assert 'an invalid sha256 digest' in errors, report


@pytest.mark.parametrize('commit,dirty', [(None, None), ('a' * 40, False), ('b' * 40, True)])
def test_manifests_written_since_1_7_0_stay_clean(source, capsys, commit, dirty):
    dst = installed(source)
    rewrite(dst, lambda m: m.update(source_commit=commit, source_dirty=dirty,
                                    installer_version='0.2.0', source_version='1.12.1'))
    code, report = verify(dst, capsys)
    assert code == 0 and report['status'] == 'clean'


def test_file_changes_under_a_valid_manifest_stay_drift(source, capsys):
    dst = installed(source)
    (dst / 'README.md').write_text('edited\n')
    code, report = verify(dst, capsys)
    assert code == 1 and report['status'] == 'drifted' and report['modified'] == ['README.md']
    assert 'manifest_errors' not in report
    with pytest.raises(ValueError, match='differs from its provenance manifest'):
        installer.install(source, dst, force=True)


def test_absent_manifest_stays_overridable(source, capsys):
    dst = installed(source)
    (dst / installer.PROVENANCE).unlink()
    code, report = verify(dst, capsys)
    assert report['reason'] == 'no provenance manifest' and 'manifest_errors' not in report
    installer.install(source, dst, force=True, discard_local_changes=True)
    assert installer.drift_report(dst)['status'] == 'clean'


@pytest.mark.parametrize('name', ['', ' ', 'ros2-engineering-skills\n'])
def test_corrupted_own_skill_name_is_overridable_with_discard(source, name):
    # Damage to this skill's own record, not a record of another skill.
    dst = installed(source)
    rewrite(dst, lambda m: m.update(skill_name=name))
    installer.install(source, dst, force=True, discard_local_changes=True)
    assert installer.drift_report(dst)['status'] == 'clean'


def test_a_manifest_the_reader_rejects_is_never_installed(source, monkeypatch):
    monkeypatch.setattr(installer, 'INSTALLER_VERSION', '')
    dst = target(source)
    with pytest.raises(ValueError, match='Written provenance manifest is invalid: installer_version'):
        installer.install(source, dst)
    assert not dst.exists()


# --------------------------------------------------- runtime check (I04)

def leftovers(parent):
    return sorted(p.name for p in parent.iterdir() if p.name != installer.NAME)


def test_unguarded_sibling_import_missing_blocks_install(source):
    (source / 'scripts/report_tool.py').write_text('from report_helpers import render\n')
    dst = target(source)
    with pytest.raises(ValueError, match='Staged skill failed runtime check: scripts/report_tool.py: '
                                         'ModuleNotFoundError: No module named .report_helpers.'):
        installer.install(source, dst)
    assert not dst.exists() and leftovers(dst.parent) == []


def test_missing_module_keeps_previous_install(source):
    dst = installed(source)
    before = snapshot(dst)
    (source / 'scripts/report_tool.py').write_text('import report_helpers\n')
    with pytest.raises(ValueError, match='failed runtime check'):
        installer.install(source, dst, force=True)
    assert snapshot(dst) == before and leftovers(dst.parent) == []


def _real_bundle(tmp_path):
    copy = tmp_path / 'checkout'
    copy.mkdir()
    for relative in installer.BUNDLE:
        entry = ROOT / relative
        if entry.is_dir():
            shutil.copytree(entry, copy / relative, ignore=shutil.ignore_patterns(
                '__pycache__', '*.pyc', '.pytest_cache', '.mypy_cache', '.hypothesis'))
        else:
            shutil.copy2(entry, copy / relative)
    return copy


def test_real_bundle_without_source_encoding_is_refused(tmp_path):
    copy = _real_bundle(tmp_path)
    (copy / 'scripts/source_encoding.py').unlink()
    dst = tmp_path / 'installed' / installer.NAME
    with pytest.raises(ValueError, match="failed runtime check: .*No module named 'source_encoding'"):
        installer.install(copy, dst)
    assert not dst.exists()


def test_cli_help_failure_blocks_install(source):
    (source / 'scripts/report_tool.py').write_text(
        'import argparse\n\n\ndef main():\n    import report_backend  # noqa: F401\n'
        '    argparse.ArgumentParser().parse_args()\n\n\n'
        "if __name__ == '__main__':\n    main()\n")
    with pytest.raises(ValueError, match='scripts/report_tool.py: --help: ModuleNotFoundError'):
        installer.install(source, target(source))


def test_guarded_optional_import_missing_still_installs(source):
    (source / 'scripts/report_tool.py').write_text(
        'try:\n    import report_backend\nexcept ImportError:\n    report_backend = None\n')
    assert installer.install(source, target(source))['status'] == 'installed'


def test_stdin_hook_without_argparse_is_not_executed(source):
    # A hook reads its event from stdin and takes no --help; it is only imported.
    (source / 'scripts/event_hook.py').write_text(
        "import sys\n\nif __name__ == '__main__':\n    sys.exit('hook ran: ' + sys.stdin.read())\n")
    assert installer.install(source, target(source))['status'] == 'installed'


def test_real_bundle_installs_and_installed_clis_start(tmp_path):
    # Checked independently of check_runtime: every installed script imports
    # in a fresh interpreter, and every argparse CLI answers --help.
    dst = tmp_path / 'installed' / installer.NAME
    assert installer.install(ROOT, dst)['status'] == 'installed'
    scripts = sorted((dst / 'scripts').glob('*.py'))
    names = [path.stem for path in scripts]
    imported = subprocess.run(
        [sys.executable, '-B', '-E', '-c', 'import sys; sys.path.insert(0, sys.argv[1]); '
         '[__import__(name) for name in sys.argv[2:]]', str(dst / 'scripts'), *names],
        capture_output=True, text=True, cwd=tmp_path, stdin=subprocess.DEVNULL)
    assert imported.returncode == 0, imported.stderr
    clis = [path for path in scripts if 'ArgumentParser(' in path.read_text(encoding='utf-8')
            and "__name__ == '__main__'" in path.read_text(encoding='utf-8')]
    assert len(clis) >= 2
    for path in clis:
        result = subprocess.run([sys.executable, '-B', '-E', str(path), '--help'], capture_output=True,
                                text=True, cwd=tmp_path, stdin=subprocess.DEVNULL)
        assert result.returncode == 0, (path.name, result.stderr)


def test_runtime_check_reports_scripts_that_exit_or_return(tmp_path):
    scripts = tmp_path / 'scripts'
    scripts.mkdir()
    cli = 'import argparse\nimport sys\n\nparser = argparse.ArgumentParser()\n'
    (scripts / 'exits.py').write_text(cli + "if __name__ == '__main__':\n    sys.exit(3)\n")
    (scripts / 'returns.py').write_text(cli + "if __name__ == '__main__':\n    pass\n")
    (scripts / 'raises_on_import.py').write_text("raise RuntimeError('x' * 1000)\n")
    (scripts / 'notes.txt').write_text('not a script\n')
    failures = installer.check_runtime(tmp_path)
    assert failures[0] == 'scripts/exits.py: --help exited with 3'
    assert failures[1].startswith('scripts/raises_on_import.py: RuntimeError: xxx')
    assert failures[1].endswith('...') and len(failures[1]) == len('scripts/raises_on_import.py: ') + 300
    assert failures[2] == 'scripts/returns.py: --help returned without exiting'
    assert installer.check_runtime(tmp_path / 'absent') == []


@pytest.mark.parametrize('outcome,message', [
    (subprocess.TimeoutExpired('python', 20), 'the runtime check did not finish within 20 s'),
    (OSError('no interpreter'), 'the runtime check could not run: no interpreter'),
    (Mock(returncode=0, stdout='{}', stderr=''), 'the runtime check gave no usable report'),
    (Mock(returncode=0, stdout='[1]', stderr=''), 'the runtime check gave no usable report'),
    (Mock(returncode=1, stdout='', stderr='Fatal Python error\n'),
     'the runtime check gave no usable report: Fatal Python error'),
])
def test_a_runtime_check_that_cannot_report_fails_closed(tmp_path, monkeypatch, outcome, message):
    (tmp_path / 'scripts').mkdir()
    effect = {'side_effect': outcome} if isinstance(outcome, Exception) else {'return_value': outcome}
    monkeypatch.setattr(installer.subprocess, 'run', Mock(**effect))
    assert installer.check_runtime(tmp_path) == [message]


def test_cli_check_runtime(tmp_path, capsys):
    assert installer.main(['--check-runtime', str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'skipped'
    (tmp_path / 'scripts').mkdir()
    (tmp_path / 'scripts/ok.py').write_text('VALUE = 1\n')
    assert installer.main(['--check-runtime', str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out) == {'status': 'pass', 'target': str(tmp_path),
                                                   'failures': []}
    (tmp_path / 'scripts/broken.py').write_text('import missing_helper\n')
    assert installer.main(['--check-runtime', str(tmp_path)]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report['status'] == 'fail' and report['failures'][0].startswith('scripts/broken.py: ')


def test_cli_check_runtime_of_a_bundle_that_cannot_be_looked_up(tmp_path, capsys):
    assert installer.main(['--check-runtime', str(tmp_path / ('a' * 300))]) == 1
    assert json.loads(capsys.readouterr().out)['status'] == 'error'


def test_a_target_that_is_a_link_to_itself_is_refused(tmp_path, capsys):
    target = tmp_path / installer.NAME
    target.symlink_to(target.name)
    assert installer.main(['--target', str(target)]) == 1
    assert 'Refusing to replace a symlink' in json.loads(capsys.readouterr().out)['error']
    assert installer.main(['--target', str(target), '--verify']) == 1
    report = json.loads(capsys.readouterr().out)
    assert (report['status'], report['reason'], report['resolved']) == ('unverified', 'target is a symlink', None)


@pytest.mark.parametrize('extra', [['--verify'], ['--force'], ['--dry-run'], ['--target', '/tmp/x'],
                                   ['--project', '/tmp']])
def test_cli_check_runtime_is_exclusive(capsys, extra):
    with pytest.raises(SystemExit) as exc:
        installer.main(['--check-runtime', '/tmp', *extra])
    assert exc.value.code == 2


# ------------------------------------- the source itself, and Git checkouts

SEPARATE = 'separate skill directory'
FORCED = {'force': True, 'discard_local_changes': True}


def forced(source, dst):
    """The command that replaces dst, for a run of its own in another namespace or with fewer rights."""
    return [sys.executable, '-B', '-c',
            'import sys; sys.path.insert(0, sys.argv.pop(1)); from scripts import install_skill as i; '
            'i.install(*sys.argv[1:], force=True, discard_local_changes=True)', str(ROOT), str(source), str(dst)]


def repository(bundle):
    """Make the bundle a disposable Git checkout with one commit and an uncommitted file."""
    for folder in ('evals', 'examples'):  # Git keeps no empty directory
        (bundle / folder / 'note.md').write_text('note')
    _git(bundle, 'init', '--quiet', '--template=')
    _git(bundle, 'add', '.')
    _git(bundle, 'commit', '--quiet', '-m', 'only commit')
    (bundle / 'uncommitted.txt').write_text('not in any commit')
    return bundle


def related(source, place):
    """(source, target spelled through a linked parent) for a target that is, is in or contains the source."""
    top = source.parent
    if place == 'contains':
        outer = top / 'outer' / installer.NAME
        outer.mkdir(parents=True)
        shutil.copy2(source / 'SKILL.md', outer / 'SKILL.md')
        source = source.rename(outer / 'checkout')
        (top / 'linked').symlink_to(top / 'outer', target_is_directory=True)
        return source, top / 'linked' / installer.NAME
    (top / 'linked').symlink_to(top, target_is_directory=True)
    target_path = top / 'linked' / installer.NAME
    return source, target_path / 'nested' / installer.NAME if place == 'inside' else target_path


@pytest.mark.parametrize('options', [{'dry_run': True, **FORCED}, FORCED], ids=['rehearsal', 'forced'])
@pytest.mark.parametrize('place', ['source', 'inside', 'contains'])
@pytest.mark.parametrize('explained', [True, False], ids=['by-a-link', 'by-no-link'])
def test_the_source_is_not_replaced_under_another_name(source, monkeypatch, explained, place, options):
    # Without realpath the two names look as under a bind mount or in another
    # letter case: no link explains them, only device and inode are the same.
    # With it this is a control: a link never hid the source.
    source, dst = related(repository(source), place)
    if not explained:
        monkeypatch.setattr(installer.os.path, 'realpath', lambda path, **_: os.path.abspath(path))
    top = next(folder for folder in source.parents if (folder / 'linked').is_symlink())
    before = _tree(top)
    with pytest.raises(ValueError, match=SEPARATE):
        installer.install(source, dst, **options)
    assert _tree(top) == before


@pytest.mark.parametrize('place', ['parent', 'letter-case', 'below'])
def test_the_source_is_not_replaced_through_a_mount(source, place):
    source = repository(source)
    top = source.parent
    if place == 'below':  # deleting the previous installation would go on through the mount
        dst = installed(source)
        directory, mount = source, dst / 'mounted'
    else:
        directory, mount = top, top.parent / {'parent': 'workspace', 'letter-case': top.name.upper()}[place]
        dst = mount / installer.NAME
    mount.mkdir()
    before = _tree(top)
    code, output = _mounted(directory, mount, forced(source, dst))
    assert _tree(top) == before, output
    assert code == 1 and ('the source is mounted inside it' if place == 'below' else SEPARATE) in output, output


@pytest.mark.parametrize('mounted', MOUNTED_REPOSITORIES)
def test_a_target_that_holds_the_repository_only_through_a_mount_is_refused(source, mounted):
    dst, worktree = installed(source), source.parent / 'worktree'
    directory, place = _add_worktree(repository(source), worktree, dst, mounted)
    before = _tree(source.parent)
    code, output = _mounted(directory, place, forced(worktree, dst))
    assert _tree(source.parent) == before, output
    assert code == 1 and 'it contains the repository of the source' in output, output


@pytest.mark.parametrize('mounted,message', [
    ('.', 'the source is mounted inside it'), ('.git/worktrees/worktree', 'it contains the repository of the source')],
    ids=['source', 'repository'])
def test_what_is_mounted_below_the_target_is_recognised_by_its_identity(source, monkeypatch, mounted, message):
    # The same cases where no mount is permitted: the directory answers as the mounted one does.
    dst, worktree = installed(source), source.parent / 'worktree'
    _git(repository(source), 'worktree', 'add', '--quiet', '-b', 'side', worktree)
    (dst / 'mounted').mkdir()
    stat = os.stat
    monkeypatch.setattr(installer.os, 'stat', lambda path, *args, **kwargs: stat(
        source / mounted if str(path) == str(dst / 'mounted') else path, *args, **kwargs))
    before = _tree(dst)
    with pytest.raises(ValueError, match=message):
        installer.install(source if mounted == '.' else worktree, dst, **FORCED)
    assert _tree(dst) == before


@pytest.mark.parametrize('known_by', ['path', 'identity'])
@pytest.mark.parametrize('relative', [False, True], ids=['absolute', 'relative'])
def test_a_target_that_holds_the_repository_of_a_linked_worktree_is_refused(source, monkeypatch, relative, known_by):
    # The worktree lies elsewhere; its commits are in the checkout below the old installation.
    dst = installed(source)
    main = repository(source).rename(dst / 'main')
    worktree = source.parent / 'worktree'
    _git(main, 'worktree', 'add', '--quiet', '-b', 'side', worktree)
    if relative:  # as `git worktree add --relative-paths` writes it
        named = (worktree / '.git').read_text()
        (worktree / '.git').write_text(named.replace(str(source.parent), '..'))
    (source.parent / 'linked').symlink_to(dst.parent, target_is_directory=True)
    before = _tree(source.parent)
    if known_by == 'path':  # a file system without inodes
        monkeypatch.setattr(installer, '_identity', lambda path: None, raising=False)
    else:  # as under a bind mount, where only device and inode are the same
        monkeypatch.setattr(installer.os.path, 'realpath', lambda path, **_: os.path.abspath(path))
    for options in ({'dry_run': True, **FORCED}, FORCED):
        with pytest.raises(ValueError, match='it contains the repository of the source'):
            installer.install(worktree, source.parent / 'linked' / installer.NAME, **options)
        assert _tree(source.parent) == before
    # An installation that does not hold it is replaced, and so is one that no longer does.
    installer.install(worktree, source.parent / 'plain' / installer.NAME)
    installer.install(worktree, source.parent / 'plain' / installer.NAME, **FORCED)
    (worktree / '.git').write_text('gitdir: ' + str(dst / 'moved-away'))
    assert installer.install(worktree, dst, dry_run=True, **FORCED)['status'] == 'dry-run'


def test_a_target_that_holds_the_repository_a_git_link_leads_to_is_refused(source):
    dst = installed(repository(source))
    history = (source / '.git').rename(dst / 'history')
    (source / '.git').symlink_to(history, target_is_directory=True)
    before = _tree(source.parent)
    for options in ({'dry_run': True, **FORCED}, FORCED):
        with pytest.raises(ValueError, match='it contains the repository of the source'):
            installer.install(source, dst, **options)
        assert _tree(source.parent) == before
    # Elsewhere it is in nobody's way, and neither is a link that leads nowhere.
    history.rename(source.parent / 'history')
    assert installer.install(source, dst, dry_run=True, **FORCED)['status'] == 'dry-run'
    (source / '.git').unlink()
    (source / '.git').symlink_to(source.parent / 'history', target_is_directory=True)
    installer.install(source, dst, **FORCED)
    assert (source.parent / 'history/HEAD').is_file()


@pytest.mark.parametrize('kind', [*CLOSED_REPOSITORIES, 'git-directory'])
def test_a_repository_that_cannot_be_entered_does_not_stop_an_update(source, kind):
    # Up to Python 3.13 Path.is_dir() raises below a closed directory; from 3.14 on it does not.
    dst = installed(repository(source))
    closed = source / '.git' if kind == 'git-directory' else _move_repository(source, kind, source.parent)
    code, output = _start_closed(closed, forced(source, dst))
    assert code == 0 and json.loads((dst / installer.PROVENANCE).read_text())['source_commit'] is None, output


@pytest.mark.parametrize('kind', CLOSED_REPOSITORIES)
def test_a_target_that_holds_a_repository_that_cannot_be_entered_is_refused(source, kind):
    dst = installed(repository(source))
    closed = _move_repository(source, kind, dst)
    before = _tree(source.parent)
    code, output = _start_closed(closed, forced(source, dst))
    assert _tree(source.parent) == before, output
    assert code == 1 and 'it contains the repository of the source' in output, output


def test_a_sibling_of_the_source_still_installs_through_a_linked_parent(source):
    source = repository(source)
    (source.parent / 'real').mkdir()
    (source.parent / 'linked').symlink_to(source.parent / 'real', target_is_directory=True)
    before = _tree(source)
    dst = source.parent / 'linked' / installer.NAME
    for options in ({'dry_run': True}, {}, {'force': True}, FORCED):
        installer.install(source, dst, **options)
    assert (dst / 'SKILL.md').is_file() and leftovers(dst.parent) == []
    # git status, run for the manifest, may refresh the index.
    after = _tree(source)
    assert {name for name in {**before, **after} if before.get(name) != after.get(name)} <= {'.git', '.git/index'}


@pytest.mark.parametrize('kind', ['clone', 'linked-worktree', 'link-that-leads-nowhere'])
def test_a_target_that_is_a_git_checkout_is_refused_even_with_force(source, kind):
    source = repository(source)
    dst = target(source)
    if kind == 'linked-worktree':  # .git is a file; its data lies in the main checkout
        _git(source, 'worktree', 'add', '--quiet', '-b', 'side', dst)
    else:
        installer.install(source, dst)
        if kind == 'clone':
            repository(dst)
        else:
            (dst / '.git').symlink_to(source.parent / 'moved-away')
    before = _tree(source.parent)
    for options in ({'dry_run': True, **FORCED}, FORCED, {'force': True}, {}):
        with pytest.raises(ValueError, match='it holds a .git entry.*update that checkout with git pull '
                                             'or choose another target'):
            installer.install(source, dst, **options)
        assert _tree(source.parent) == before, options


def test_target_and_source_are_compared_again_right_before_the_swap(source, monkeypatch):
    # While the copy is built, another program lets the parent of the target
    # lead to the source; the staging directory and the lock move along.
    source = repository(source)
    top = source.parent
    (top / 'other').mkdir()
    linked = top / 'linked'
    linked.symlink_to(top / 'other', target_is_directory=True)

    def repoint(_stage):
        for entry in list((top / 'other').iterdir()):
            entry.rename(top / entry.name)
        linked.unlink()
        linked.symlink_to(top, target_is_directory=True)
        return []

    monkeypatch.setattr(installer, 'check_runtime', repoint)
    monkeypatch.setattr(installer, 'source_commit', lambda _source: (None, None))  # git would refresh the index
    before = _tree(source)
    with pytest.raises(ValueError, match=SEPARATE):
        installer.install(source, linked / installer.NAME, **FORCED)
    assert _tree(source) == before
    assert sorted(entry.name for entry in top.iterdir()) == ['linked', 'other', installer.NAME]


@pytest.mark.parametrize('options,message', [({}, 'Target exists'), ({'force': True}, 'not a skill installation')])
def test_a_target_that_appears_during_the_build_is_not_moved_aside(source, monkeypatch, options, message):
    dst = target(source)

    def appear(_stage):
        dst.mkdir()
        (dst / 'private.txt').write_text('of another program')
        return []

    monkeypatch.setattr(installer, 'check_runtime', appear)
    with pytest.raises(ValueError, match=message):
        installer.install(source, dst, **options)
    assert (dst / 'private.txt').read_text() == 'of another program' and leftovers(dst.parent) == []


def test_a_target_path_with_a_newline_is_refused(source, monkeypatch):
    start = source.parent / 'start\n'
    start.mkdir()
    monkeypatch.chdir(start)  # a relative target gets the newline only from here
    for dst in (source.parent / 'a\nb' / installer.NAME, installer.NAME):
        for options in ({'dry_run': True}, {}):
            with pytest.raises(ValueError, match='newline'):
                installer.install(source, dst, **options)
    assert list(start.iterdir()) == [] and not (source.parent / 'a\nb').exists()
