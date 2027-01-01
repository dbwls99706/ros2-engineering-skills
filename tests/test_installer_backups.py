"""What install.sh and install.ps1 do with the files of the installation that they replace."""

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from scripts import install_skill
from tests.test_installers import (FIRST_OPERAND, PWSH, ROOT, SHELL_INSTALLERS, _command, _fake_install, _install,
                                   _leftovers, _mounted, _repository, _shim_env, _start, _tree, _with_scripts,
                                   _without_privilege, needs_pwsh)

NAME = 'ros2-engineering-skills'
RECORD = 'LEGACY_INSTALL.json'
installers = pytest.mark.parametrize('installer', SHELL_INSTALLERS)


def _checkout(tmp_path):
    """A small checkout with uncommitted work, a plugin manifest and hooks."""
    checkout = _with_scripts(_repository(tmp_path / 'checkout'))
    for name in ('.claude-plugin/plugin.json', 'hooks/hooks.json'):
        (checkout / name).parent.mkdir()
        (checkout / name).write_text('{}', encoding='utf-8')
    return checkout


def _installed(tmp_path, installer, source, parent='home/.agents/skills'):
    target = tmp_path / parent / NAME
    code, output = _install(installer, source, target)
    assert code == 0 and (target / RECORD).is_file(), output
    return target


def _edit(target):
    """Changes that a user made in an installation; returns its files as they are now."""
    outside = target.parents[1] / 'private.txt'
    outside.write_text('not part of the skill', encoding='utf-8')
    (target / 'SKILL.md').write_text('---\nname: ros2-engineering-skills\n---\nmy rule\n', encoding='utf-8')
    (target / 'SKILL.md').chmod(0o600)
    (target / 'references/내 메모 [1] $x\'s.md').write_text('mine', encoding='utf-8')
    (target / 'mine/deep').mkdir(parents=True)
    os.link(outside, target / 'mine/deep/hard-link.txt')
    (target / 'mine/link').symlink_to(outside)
    (target / 'mine/link-to-a-directory').symlink_to(target.parents[1], target_is_directory=True)
    (target / 'references/note.md').unlink()
    return _tree(target)


def _update(installer, source, target, *flags, **kwargs):
    """Replace target; returns the output and every backup that is now above it."""
    code, output = _install(installer, source, target, '--force', *flags, **kwargs)
    assert code == 0, output
    assert (target / 'SKILL.md').is_file(), output
    return output, _backups(target)


def _backups(target):
    found = [*target.parent.glob('.skill-backup-*'),
             *(path for above in target.parents[1:4] for path in above.glob(f'.{NAME}-backup-*'))]
    assert _leftovers(target.parent) == [path.name for path in found if path.parent == target.parent]
    return found


def _assert_named(output, backup):
    # PowerShell may break a long path in its output.
    assert str(backup / 'previous').replace(' ', '') in output.replace(' ', ''), output


# ------------------------------------------------------------- kept and deleted

@pytest.mark.parametrize('mode', [(), ('--link',)], ids=['copy', 'link'])
@installers
def test_changed_and_added_files_are_kept_outside_the_skills_directory(tmp_path, installer, mode):
    source = _checkout(tmp_path)
    target = _installed(tmp_path, installer, source)
    mine = _edit(target)
    before = _tree(source)
    output, backups = _update(installer, source, target, *mode)
    assert [path.parent for path in backups] == [target.parents[1]], output
    assert _tree(backups[0] / 'previous') == mine
    assert (target.parents[1] / 'private.txt').read_text(encoding='utf-8') == 'not part of the skill'
    _assert_named(output, backups[0])
    assert 'changed or added there: SKILL.md, ' in output and '내 메모 [1]' in output
    assert not (target / 'mine').exists() and _tree(source) == before
    if not mode:  # the next update finds the new copy as it was installed
        _output, again = _update(installer, source, target)
        assert again == backups and _tree(backups[0] / 'previous') == mine


@installers
def test_an_installation_without_local_files_is_deleted(tmp_path, installer):
    # The checkout goes on: neither its uncommitted work nor what was reverted in it is a change of the user.
    source = _checkout(tmp_path)
    (source / 'references/link.md').symlink_to('note.md')
    target = _installed(tmp_path, installer, source)
    for number in range(2):
        (source / 'uncommitted.txt').write_text(f'later {number}', encoding='utf-8')
        (source / 'evals/history').mkdir(parents=True, exist_ok=True)
        (source / 'evals/history/2026-12.jsonl').write_text('{}\n' * number, encoding='utf-8')
        (source / 'references/link.md').unlink()
        (source / 'references/link.md').symlink_to(('../SKILL.md', 'note.md')[number])
        for generated in ('scripts/__pycache__/a.pyc', '.pytest_cache/x', 'htmlcov/index.html', 'coverage.xml'):
            (target / generated).parent.mkdir(parents=True, exist_ok=True)
            (target / generated).write_text('generated', encoding='utf-8')
        (target / 'references/note.md').unlink()  # nothing is lost with a file that is gone already
        output, backups = _update(installer, source, target)
        assert backups == [] and 'warning' not in output.lower(), output
    assert (target / 'uncommitted.txt').read_text(encoding='utf-8') == 'later 1'


@pytest.mark.parametrize('name', ['references/note.md~', '.SKILL.md.swp', 'x.swo'])
@installers
def test_what_an_editor_saved_is_kept(tmp_path, installer, name):
    # A swap file can hold the only copy of an edit; the installers do not copy such names themselves.
    source = _checkout(tmp_path)
    (source / 'references/other.md~').write_text('of the checkout', encoding='utf-8')
    target = _installed(tmp_path, installer, source)
    assert not (target / 'references/other.md~').exists()
    (target / name).write_text('unsaved', encoding='utf-8')
    output, backups = _update(installer, source, target)
    assert len(backups) == 1 and name in output, output
    assert (backups[0] / 'previous' / name).read_text(encoding='utf-8') == 'unsaved'


@installers
def test_a_copy_without_a_record_is_deleted_only_when_the_new_copy_has_all_of_it(tmp_path, installer):
    # As installed by 1.13.1 or earlier.
    source = _checkout(tmp_path)
    target = _installed(tmp_path, installer, source)
    (target / RECORD).unlink()
    assert _update(installer, source, target)[1] == []
    (target / RECORD).unlink()
    (source / 'uncommitted.txt').write_text('later', encoding='utf-8')
    output, backups = _update(installer, source, target)
    assert len(backups) == 1 and 'it has no record of the files it was installed with' in output, output
    assert (backups[0] / 'previous/uncommitted.txt').read_text(encoding='utf-8') == 'not in any commit'
    assert _update(installer, source, target)[1] == backups  # once


@installers
def test_local_files_are_deleted_only_on_request(tmp_path, installer):
    source = _checkout(tmp_path)
    target = _installed(tmp_path, installer, source)
    mine = _edit(target)
    outside = target.parents[1] / 'private.txt'
    code, output = _install(installer, source, target, '--discard-local-changes')
    assert code == (2 if installer == 'sh' else 1) and 'requires' in output, output
    assert _tree(target) == mine
    output, backups = _update(installer, source, target, '--discard-local-changes')
    assert backups == [] and 'kept' not in output, output
    assert outside.read_text(encoding='utf-8') == 'not part of the skill'
    assert not (target / 'mine').exists()


@installers
def test_a_rehearsal_says_what_happens_to_the_previous_installation(tmp_path, installer):
    source = _checkout(tmp_path)
    target = _installed(tmp_path, installer, source)
    _code, output = _install(installer, source, tmp_path / 'new' / NAME, '--force', '--dry-run')
    assert 'previous=' not in output
    for name, expected in ((None, 'previous=deleted (no local files)'),
                           ('mine.md', 'previous=kept in a backup (changed or added there: mine.md)')):
        if name:
            (target / name).write_text('mine', encoding='utf-8')
        before = _tree(tmp_path)
        code, output = _install(installer, source, target, '--force', '--dry-run')
        assert code == 0 and expected in output and _tree(tmp_path) == before, output
    code, output = _install(installer, source, target, '--force', '--dry-run', '--discard-local-changes')
    assert 'previous=deleted, local files included (changed or added there: mine.md)' in output
    assert code == 0 and _tree(tmp_path) == before, output


# ------------------------------------------- over a copy of install_skill.py

HOOK_FREE = 'The previous installation is a hook-free copy'


@installers
def test_a_hook_free_installation_that_gets_hooks_is_named(tmp_path, installer):
    source, target = _checkout(tmp_path), tmp_path / 'home/.agents/skills' / NAME
    for name in install_skill.BUNDLE:
        if '.' in name or name == 'LICENSE':
            (source / name).exists() or (source / name).write_text('x\n', encoding='utf-8')
        elif not (source / name).is_dir():
            (source / name).mkdir()
    (source / 'SKILL.md').write_text('---\nname: ros2-engineering-skills\ndescription: x\nmetadata:\n'
                                     '  version: 1.2.3\n---\nbody\n', encoding='utf-8')

    def install_hook_free():
        shutil.rmtree(target, ignore_errors=True)
        target.mkdir(parents=True)
        for name in install_skill.BUNDLE:
            (shutil.copytree if (source / name).is_dir() else shutil.copy2)(source / name, target / name)
        install_skill.write_provenance(target, source)
        assert install_skill.drift_report(target)['status'] == 'clean'

    install_hook_free()
    code, output = _install(installer, source, target, '--force', '--dry-run')
    assert code == 0 and HOOK_FREE.lower() in output.lower() and 'previous=deleted' in output, output
    output, backups = _update(installer, source, target)
    assert HOOK_FREE.lower() in output.lower() and backups == [], output
    assert (target / 'hooks/hooks.json').is_file() and not (target / 'INSTALL_PROVENANCE.json').exists()
    output, backups = _update(installer, source, target)  # now over a full copy
    assert HOOK_FREE.lower() not in output.lower() and backups == [], output
    install_hook_free()
    (target / 'README.md').write_text('mine', encoding='utf-8')
    output, backups = _update(installer, source, target)
    assert HOOK_FREE.lower() in output.lower() and 'changed or added there: README.md' in output, output
    assert (backups[0] / 'previous/README.md').read_text(encoding='utf-8') == 'mine'


@installers
def test_a_copy_below_a_claude_skills_directory_gets_the_note_about_hooks(tmp_path, installer):
    source = _checkout(tmp_path)
    for parent, noted in (('project/.claude/skills', True), ('home/.agents/skills', False), ('skills', False)):
        code, output = _install(installer, source, tmp_path / parent / NAME)
        assert code == 0 and ('note: the copy contains .claude-plugin/plugin.json' in output) is noted, output


# ------------------------------------------------- when it cannot be compared

@pytest.mark.parametrize('script', [
    'raise SystemExit(0)', 'raise RuntimeError("broken")', 'print("something else"); sys.exit(0)',
    'print("no local files, or so"); sys.exit(1)', None])
@installers
def test_a_comparison_without_an_answer_keeps_the_previous_installation(tmp_path, installer, script):
    source = _checkout(tmp_path)
    target = _installed(tmp_path, installer, source)
    before = _tree(target)
    if script is None:  # this checkout has no scripts at all
        shutil.rmtree(source / 'scripts')
    else:
        original = (source / 'scripts/install_skill.py').read_text(encoding='utf-8')
        (source / 'scripts/install_skill.py').write_text(
            'import sys\nif "--local-files" in sys.argv:\n    ' + script + '\n' + original.split('"""', 2)[2],
            encoding='utf-8')
    code, output = _install(installer, source, target, '--force', '--dry-run')
    assert code == 0 and 'previous=kept in a backup' in output, output
    output, backups = _update(installer, source, target)
    assert len(backups) == 1 and _tree(backups[0] / 'previous') == before, output
    _assert_named(output, backups[0])


@needs_pwsh
def test_ps1_without_python_keeps_the_previous_installation(tmp_path):
    source = _checkout(tmp_path)
    target = _installed(tmp_path, 'ps1', source)
    before = _tree(target)
    (tmp_path / 'tools').mkdir()
    (tmp_path / 'tools/find').symlink_to(shutil.which('find'))
    output, backups = _update('ps1', source, target, env={**os.environ, 'PATH': str(tmp_path / 'tools')})
    assert len(backups) == 1 and _tree(backups[0] / 'previous') == before, output
    assert 'without Python 3.10 or later' in output, output


@pytest.mark.parametrize('name', ['references/closed.md', 'references/closed'])
@installers
def test_a_file_that_cannot_be_read_keeps_the_previous_installation(tmp_path, installer, name):
    source = _checkout(tmp_path)
    target = _installed(tmp_path, installer, source)
    closed = target / name
    if name.endswith('.md'):
        closed.write_text('mine', encoding='utf-8')
    else:
        closed.mkdir()
        (closed / 'mine.md').write_text('mine', encoding='utf-8')
    closed.chmod(0)
    code, output = _start(_without_privilege(_command(installer, source, target, '--force')))
    backups = _backups(target)
    assert code == 0 and len(backups) == 1 and 'its files could not be read' in output, output
    kept = backups[0] / 'previous' / name
    assert kept.stat().st_mode & 0o777 == 0
    kept.chmod(0o755)
    assert (kept if kept.is_file() else kept / 'mine.md').read_text(encoding='utf-8') == 'mine'


@installers
def test_a_copy_that_cannot_be_recorded_is_installed_with_a_warning(tmp_path, installer):
    source = _checkout(tmp_path)
    script = source / 'scripts/install_skill.py'
    script.write_text(script.read_text(encoding='utf-8').replace(
        'def record_copy(root):\n', 'def record_copy(root):\n    raise OSError("No space left on device")\n', 1),
        encoding='utf-8')
    target = tmp_path / 'home/.agents/skills' / NAME
    code, output = _install(installer, source, target)
    assert code == 0 and 'could not be recorded' in output and 'No space left on device' in output, output
    assert (target / 'SKILL.md').is_file() and not (target / RECORD).exists()


# ------------------------------------------------------- where the backup goes

@installers
def test_a_backup_that_cannot_leave_the_file_system_stays_next_to_the_target(tmp_path, installer):
    # As with a volume mounted at ~/.claude/skills: only a copy could leave it, and a copy can fail halfway.
    source, volume = _checkout(tmp_path), tmp_path / 'volume'
    volume.mkdir()
    place = tmp_path / 'home/.claude/skills'
    place.mkdir(parents=True)
    target = _installed(tmp_path, installer, source, 'volume')
    (target / 'mine.md').write_text('mine', encoding='utf-8')
    before = _tree(target)
    code, output = _mounted(volume, place, _command(installer, source, place / NAME, '--force'))
    backups = list(volume.glob('.skill-backup-*'))
    assert code == 0 and len(backups) == 1 and _tree(backups[0] / 'previous') == before, output
    _assert_named(output, place / backups[0].name)
    assert 'could not be moved out of' in output and list(place.parent.iterdir()) == [place], output


@installers
def test_a_backup_goes_no_further_than_its_user_may_write(tmp_path, installer):
    source = _checkout(tmp_path)
    parent = 'shared/skills/team/.claude/skills'
    target = _installed(tmp_path, installer, source, parent)
    (target / 'mine.md').write_text('mine', encoding='utf-8')
    (tmp_path / 'shared').chmod(0o555)
    command = _without_privilege(_command(installer, source, target, '--force'))
    code, output = _start(command)
    first = list((tmp_path / 'shared/skills/team/.claude').glob('.*-backup-*'))
    assert code == 0 and len(first) == 1 and (first[0] / 'previous/mine.md').is_file(), output
    (tmp_path / 'shared/skills/team/.claude').chmod(0o555)
    (target / 'mine.md').write_text('mine too', encoding='utf-8')
    code, output = _start(command)
    second = list(target.parent.glob('.skill-backup-*'))
    assert code == 0 and (second[0] / 'previous/mine.md').read_text(encoding='utf-8') == 'mine too', output
    assert 'could not be moved out of' in output, output
    (tmp_path / 'shared/skills/team/.claude').chmod(0o755)
    (tmp_path / 'shared').chmod(0o755)
    (target / 'mine.md').write_text('mine again', encoding='utf-8')
    _output, _found = _update(installer, source, target)
    outermost = list((tmp_path / 'shared').glob('.*-backup-*'))
    assert (outermost[0] / 'previous/mine.md').read_text(encoding='utf-8') == 'mine again'


@installers
def test_outside_a_skills_directory_the_backup_stays_next_to_the_target(tmp_path, installer):
    source = _checkout(tmp_path)
    target = _installed(tmp_path, installer, source, "my tools/로봇 [a] $b's")
    (target / 'mine.md').write_text('mine', encoding='utf-8')
    output, backups = _update(installer, source, target)
    assert [path.parent for path in backups] == [target.parent] and 'could not be moved' not in output, output
    assert (backups[0] / 'previous/mine.md').is_file()
    _assert_named(output, backups[0])


# ----------------------------------------------------- failures and interruptions

def test_a_backup_directory_that_cannot_be_created_changes_nothing(tmp_path):
    source = _checkout(tmp_path)
    target = _installed(tmp_path, 'sh', source)
    mine = _edit(target)
    env = _shim_env(tmp_path, 'mktemp', 'case "$*" in *.skill-backup-*) echo "mktemp: no space" >&2; exit 1;; esac')
    code, output = _install('sh', source, target, '--force', env=env)
    assert code == 1 and 'was left unchanged' in output, output
    assert _tree(target) == mine and _leftovers(target.parent) == []


def test_a_move_aside_that_fails_halfway_deletes_nothing(tmp_path):
    # mv copies a directory that the kernel does not rename, and a full disk stops it.
    source = _checkout(tmp_path)
    target = _installed(tmp_path, 'sh', source)
    mine = _edit(target)
    env = _shim_env(tmp_path, 'mv', FIRST_OPERAND + 'case "$src" in */' + NAME + ') for a in "$@"; do last="$a"; done; '
                    'mkdir "$last"; cp "$src/SKILL.md" "$last"; exit 1;; esac')
    code, output = _install('sh', source, target, '--force', env=env)
    backups = _backups(target)
    assert code == 1 and len(backups) == 1 and _tree(target) == mine, output
    assert 'was not moved aside completely' in output and str(backups[0] / 'previous') in output, output
    assert 'installed ' + NAME not in output


def test_a_failed_swap_restores_the_changed_files(tmp_path):
    source = _checkout(tmp_path)
    target = _installed(tmp_path, 'sh', source)
    mine = _edit(target)
    env = _shim_env(tmp_path, 'mv', FIRST_OPERAND + 'case "$src" in */.skill-install-*) exit 1;; esac')
    code, output = _install('sh', source, target, '--force', env=env)
    assert code == 1 and 'the previous installation was restored' in output, output
    assert _tree(target) == mine and _backups(target) == []


def _content(root):
    """What a user would miss: every file and link below root with its mode and content, without the inodes."""
    return {name: entry[1:] for name, entry in _tree(root).items()}


@pytest.mark.parametrize('free', [0, 4, 48, 120, 400], ids='{}KiB'.format)
@installers
def test_a_full_disk_never_costs_the_previous_installation(tmp_path, installer, free):
    """A real file system of 4 MiB with this much space left; how far the installer gets differs."""
    source = _checkout(tmp_path)
    mine = tmp_path / 'mine/.agents/skills'
    target = _installed(tmp_path, installer, source, 'mine/.agents/skills')
    (target / 'SKILL.md').write_text('---\nname: ros2-engineering-skills\n---\nmy rule\n', encoding='utf-8')
    (target / 'references/mine.md').write_text('mine' * 5000, encoding='utf-8')
    expected = _content(target)
    disk, after = tmp_path / 'disk', tmp_path / 'after'
    disk.mkdir()
    after.mkdir()
    script = """
        disk="$1" mine="$2" after="$3" free="$4"; shift 4
        mount -t tmpfs -o size=4m,mode=755 tmpfs "$disk" || exit 77
        cp -a "$mine/." "$disk/" && : >"$disk/filler" && echo mounted
        head -c 8m /dev/zero >"$disk/filler" 2>/dev/null
        truncate -s "-${free}K" "$disk/filler" || exit 77
        "$@"; status=$?
        rm "$disk/filler"
        cp -a "$disk/." "$after/" || exit 77
        exit "$status"
    """
    env = {**os.environ, 'HOME': str(tmp_path / 'home'), 'XDG_CACHE_HOME': str(tmp_path / 'cache')}
    code, output = _start(['unshare', '-rm', 'sh', '-c', script, 'sh', str(disk), str(mine.parents[1]), str(after),
                           str(free), *_command(installer, source, disk / '.agents/skills' / NAME, '--force')], env=env)
    if not output.startswith('mounted'):
        pytest.skip('a mount in a namespace of its own is not permitted here (not tested, not passed)')
    assert code != 77, output
    place = after / '.agents/skills' / NAME
    if code:
        assert _content(place) == expected and _leftovers(place.parent) == [], output
        assert list(after.glob('**/.*-backup-*')) == [] and 'installed ' + NAME not in output, output
    else:
        backups = _backups(place)
        assert len(backups) == 1 and _content(backups[0] / 'previous') == expected, output
        assert (place / 'references/note.md').read_text(encoding='utf-8') == 'note\n'
    assert (code == 0) is (free == 400), output


@pytest.mark.parametrize('second', [*SHELL_INSTALLERS, 'py'])
def test_an_installer_that_comes_while_another_one_works_changes_nothing(tmp_path, second):
    source = _checkout(tmp_path)
    target = _installed(tmp_path, 'sh', source)
    mine = _edit(target)
    ready, go = tmp_path / 'ready', tmp_path / 'go'
    os.mkfifo(ready)
    os.mkfifo(go)
    env = _shim_env(tmp_path, 'tar', f'case "$*" in *" -cf "*) echo >"{ready}"; read -r _ <"{go}";; esac')
    first = subprocess.Popen(_command('sh', source, target, '--force'), env=env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True)
    try:
        ready.read_bytes()  # returns when the first one holds the lock and is about to copy
        before = _tree(target.parent)
        command = (_command(second, source, target, '--force') if second != 'py' else
                   [sys.executable, '-B', str(ROOT / 'scripts/install_skill.py'), '--target', str(target), '--force',
                    '--discard-local-changes'])
        code, output = _start(command)
        assert code == 1 and 'another installation or stale lock exists' in output.lower(), output
        assert _tree(target.parent) == before and _tree(target) == mine
        go.write_text('go\n', encoding='utf-8')
        output, _ = first.communicate(timeout=60)
    finally:
        if first.poll() is None:
            first.kill()
            first.wait()
    backups = _backups(target)
    assert first.returncode == 0 and len(backups) == 1 and _tree(backups[0] / 'previous') == mine, output


@pytest.mark.parametrize('sent', ['INT', 'TERM', 'HUP'])
@pytest.mark.parametrize('again', [False, True], ids=['once', 'twice'])
@pytest.mark.parametrize('output', [os.devnull, '/dev/full'])
def test_an_interrupted_swap_is_undone_to_the_end(tmp_path, sent, again, output):
    """Also when the signal comes again, and when nobody can take the messages, as after a terminal was closed."""
    if not os.path.exists(output):
        pytest.skip(f'no {output} here')
    source = _checkout(tmp_path)
    target = _installed(tmp_path, 'sh', source)
    mine = _edit(target)
    env = _shim_env(tmp_path, 'mv', FIRST_OPERAND + 'case "$src" in\n'
                    f'*/.skill-install-*) kill -s {sent} $PPID; exit 1;;\n'
                    f'*/previous) {f"kill -s {sent} $PPID" if again else ":"};;\nesac')
    with open(output, 'w') as sink:
        code = subprocess.run(_command('sh', source, target, '--force'), env=env, stdin=subprocess.DEVNULL,
                              stdout=sink, stderr=sink, timeout=120).returncode
    assert code == 128 + getattr(signal, 'SIG' + sent)
    assert _tree(target) == mine and _backups(target) == []


# Sourced by bash before install.sh. After the first signal, or the first failure, it sends the signal again just before
# the command with the given number, wherever that is, so that no timing decides where the second one arrives.
SECOND_SIGNAL = """
set -T; COUNT=0
again() {
  [[ -e "$FIRST" && ! -e "$FIRST.sent" && "$BASHPID" == "$$" ]] || return 0
  COUNT=$((COUNT + 1))
  if [[ "$COUNT" -eq "$NUMBER" ]]; then
    : >"$FIRST.sent"
    kill -s "$SENT" "$$"
  fi
}
trap again DEBUG
"""


@pytest.mark.parametrize('number', range(1, 9))
@pytest.mark.parametrize('failure', [False, True], ids=['after-a-signal', 'after-a-failure'])
@pytest.mark.parametrize('sent', ['INT', 'TERM', 'HUP'])
def test_a_signal_cannot_stop_the_cleanup(tmp_path, sent, failure, number):
    """A closed terminal sends SIGHUP twice, and so does bash when it hits a command substitution."""
    source = _checkout(tmp_path)
    target = _installed(tmp_path, 'sh', source)
    mine = _edit(target)
    first, startup = tmp_path / 'first', tmp_path / 'startup.bash'
    startup.write_text(SECOND_SIGNAL, encoding='utf-8')
    env = _shim_env(tmp_path, 'mv', FIRST_OPERAND + 'case "$src" in */.skill-install-*)\n'
                    f': >"{first}"; {":" if failure else f"kill -s {sent} $PPID"}; exit 1;;\nesac')
    env.update(BASH_ENV=str(startup), FIRST=str(first), SENT=sent, NUMBER=str(number))
    code, output = _start(_command('sh', source, target, '--force'), env=env)
    assert (tmp_path / 'first.sent').exists(), output
    assert code == 128 + getattr(signal, 'SIG' + sent), output
    assert _tree(target) == mine and _backups(target) == [], output
    restored = output.count('the previous installation was restored')
    assert restored == 1 or failure and restored == 0, output  # the signal can come just before the message


@pytest.mark.parametrize('installer,sent', [
    ('sh', signal.SIGINT), ('sh', signal.SIGTERM), ('sh', signal.SIGHUP),
    # PowerShell runs no finally block when it is terminated, so that only Ctrl-C can be tested.
    pytest.param('ps1', signal.SIGINT, marks=needs_pwsh)])
def test_an_interruption_of_the_comparison_names_the_backup(tmp_path, installer, sent):
    source = _checkout(tmp_path)
    target = _installed(tmp_path, installer, source)
    mine = _edit(target)
    ready = tmp_path / 'ready'
    script = source / 'scripts/install_skill.py'
    script.write_text(script.read_text(encoding='utf-8').replace(
        'def local_files(previous, new_copy):\n', 'def local_files(previous, new_copy):\n'
        f'    import time; open({str(ready)!r}, "w").close(); time.sleep(3)\n', 1), encoding='utf-8')
    process = subprocess.Popen(_command(installer, source, target, '--force'), stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True, start_new_session=True)
    try:
        deadline = time.monotonic() + 60
        while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready.exists(), process.communicate()
        os.killpg(process.pid, sent)  # as a terminal does it
        output, _ = process.communicate(timeout=60)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
    backups = _backups(target)
    assert len(backups) == 1, output
    if installer == 'sh':  # PowerShell itself chooses the exit code after an interruption
        assert process.returncode == 128 + sent
    assert _tree(backups[0] / 'previous') == mine and (target / 'SKILL.md').is_file(), output
    _assert_named(' '.join(output.replace('|', ' ').split()), backups[0])
    assert not (target.parent / f'.{NAME}.install-lock').exists()


# -------------------------------------------------------- the comparison itself

def _copy(tmp_path, name='copy'):
    root = tmp_path / name
    (root / 'references').mkdir(parents=True)
    (root / 'references/a.md').write_text('a', encoding='utf-8')
    (root / 'link').symlink_to('references/a.md')
    install_skill.record_copy(root)
    return root


def _answer(capsys, *arguments):
    code = install_skill.main(['--local-files', *map(str, arguments)])
    return code, capsys.readouterr().out


def test_a_recorded_copy_has_no_local_files(tmp_path, capsys):
    root = _copy(tmp_path)
    record = json.loads((root / RECORD).read_text(encoding='utf-8'))
    assert set(record['files']) == {'references/a.md'} and record['links'] == {'link': 'references/a.md'}
    assert _answer(capsys, root, tmp_path / 'nowhere') == (0, 'no local files\n')
    assert install_skill.main(['--record-copy', str(root)]) == 0  # the record does not record itself
    assert json.loads((root / RECORD).read_text(encoding='utf-8'))['files'] == record['files']


@pytest.mark.parametrize('change,named', [
    (lambda root: (root / 'references/a.md').write_text('b', encoding='utf-8'), 'references/a.md'),
    (lambda root: (root / 'link').unlink() or (root / 'link').symlink_to('elsewhere'), 'link'),
    (lambda root: (root / 'link').unlink() or (root / 'link').write_text('a', encoding='utf-8'), 'link'),
    (lambda root: os.mkfifo(root / 'pipe'), 'pipe'),
    (lambda root: (root / '__pycache__').symlink_to('/'), '__pycache__'),
    (lambda root: (root / 'a\nb\x1b[31m.md').write_text('x', encoding='utf-8'), "'a\\nb\\x1b[31m.md'"),
    (lambda root: Path(os.fsdecode(os.fsencode(root) + b'/caf\xe9.md')).write_text('x'), "'caf\\udce9.md'"),
    (lambda root: [(root / f'{number}.md').write_text('x') for number in range(7)],
     '0.md, 1.md, 2.md, 3.md, 4.md and 2 more')], ids=[
         'changed', 'link-elsewhere', 'file-for-a-link', 'pipe', 'link-named-like-a-cache', 'control-characters',
         'undecodable', 'many'])
def test_the_answer_names_what_is_not_recorded(tmp_path, capsys, change, named):
    root = _copy(tmp_path)
    change(root)
    assert _answer(capsys, root, tmp_path / 'nowhere') == (1, f'changed or added there: {named}\n')


@pytest.mark.parametrize('text', ['', '{', '[]', '[' * 100000, '{"schema_version": 1}',
                                  '{"schema_version": 1, "skill_name": "ros2-engineering-skills"}',
                                  '{"schema_version": 1, "skill_name": "ros2-engineering-skills", '
                                  '"hash_algorithm": "sha256", "files": [], "links": {}}', b'\xff'])
def test_an_unusable_record_is_no_record(tmp_path, capsys, text):
    root, same = _copy(tmp_path), _copy(tmp_path, 'same')
    (root / RECORD).write_bytes(text if isinstance(text, bytes) else text.encode())
    code, answer = _answer(capsys, root, tmp_path / 'nowhere')
    assert code == 1 and 'it has no record' in answer
    assert _answer(capsys, root, same)[0] == 0  # nothing is lost with files that the new copy holds


def test_a_record_that_is_a_link_is_not_followed(tmp_path, capsys):
    root = _copy(tmp_path)
    (root / RECORD).rename(tmp_path / RECORD)
    (root / RECORD).symlink_to(tmp_path / RECORD)
    code, answer = _answer(capsys, root, tmp_path / 'nowhere')
    assert code == 1 and 'it has no record' in answer


def test_what_is_never_copied_is_not_found_in_the_checkout(tmp_path, capsys):
    # A rehearsal and a link compare with the checkout, which can hold a virtual environment.
    root, checkout = _copy(tmp_path), _copy(tmp_path, 'checkout')
    for place in (root, checkout):
        (place / 'venv').mkdir()
        (place / 'venv/pyvenv.cfg').write_text('x', encoding='utf-8')
    assert _answer(capsys, root, checkout) == (1, 'changed or added there: venv/pyvenv.cfg\n')


def test_an_installation_that_is_not_there_is_not_called_empty(tmp_path, capsys):
    code, answer = _answer(capsys, tmp_path / 'missing', tmp_path)
    assert code == 1 and answer.startswith('its files could not be read: ')


def test_a_windows_junction_is_a_link(monkeypatch):
    # Python calls it a directory; what it leads to is not part of the installation.
    monkeypatch.setattr(install_skill.stat, 'IO_REPARSE_TAG_MOUNT_POINT', 0xA0000003, raising=False)
    cloud_file = 0x9000001A  # a placeholder of OneDrive, whose content can be read
    for fields, expected in (({'st_reparse_tag': 0xA0000003}, True), ({'st_reparse_tag': cloud_file}, False),
                             ({'st_reparse_tag': 0}, False), ({}, False)):
        info = SimpleNamespace(**fields)
        assert install_skill.is_junction(SimpleNamespace(stat=lambda *, follow_symlinks: info)) is expected


@pytest.mark.parametrize('extra', [['--verify'], ['--force'], ['--target', 'x'], ['--record-copy', 'x']])
def test_the_options_for_the_installers_stand_alone(capsys, extra):
    with pytest.raises(SystemExit) as error:
        install_skill.main(['--local-files', 'a', 'b', *extra])
    assert error.value.code == 2 and 'cannot be combined' in capsys.readouterr().err


@needs_pwsh
def test_the_backup_check_of_the_windows_job_runs_here_too(tmp_path):
    result = subprocess.run([PWSH, '-NoProfile', '-NonInteractive', '-File',
                             str(ROOT / 'tests/installer_backup_check.ps1')], capture_output=True, text=True,
                            timeout=120, env={**os.environ, 'RUNNER_TEMP': str(tmp_path)})
    assert result.returncode == 0 and 'cases passed' in result.stdout, result.stdout + result.stderr


def test_a_fixture_without_a_record_is_what_an_old_copy_looks_like(tmp_path):
    stale = _fake_install(tmp_path / NAME)
    assert install_skill.local_files(stale.parent, tmp_path / 'nowhere').startswith('it has no record')
