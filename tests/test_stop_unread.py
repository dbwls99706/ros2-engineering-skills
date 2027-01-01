"""What the changed-file check says of what it could not read, its arguments, and the changes far down or put aside."""

import builtins
import errno
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from tests.test_stop_scope import BROKEN, GOOD, _run_main, committed, git, package

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import skill_stop_hook as hook  # noqa: E402
import skill_workspace_hook as workspace_hook  # noqa: E402

STOP, WORKSPACE = 'skill_stop_hook.py', 'skill_workspace_hook.py'


@pytest.fixture(autouse=True)
def no_named_workspace(monkeypatch):
    for name in ('SKILL_WORKSPACE', 'CLAUDE_PROJECT_DIR', 'SKILL_RUNS_LOG', 'GIT_DIR', 'GIT_WORK_TREE'):
        monkeypatch.delenv(name, raising=False)


def deny(monkeypatch, *paths, code=errno.EACCES):
    """Let every open of one of *paths* fail; a directory in *paths* cannot be listed, nor its files looked at."""
    closed = {os.path.realpath(path) for path in paths}
    folders = tuple(path + os.sep for path in closed if os.path.isdir(path))
    real_open, real_stat, real_scandir = builtins.open, os.stat, os.scandir

    def refuse(path):
        if isinstance(path, (str, os.PathLike)):
            name = os.path.abspath(path)
            return name in closed or name.startswith(folders) if folders else name in closed
        return False

    def error(path):
        return OSError(code, os.strerror(code), os.fspath(path))

    def fake_open(path, *args, **kwargs):
        if refuse(path):
            raise error(path)
        return real_open(path, *args, **kwargs)

    def fake_stat(path, *args, **kwargs):
        if refuse(path) and os.path.abspath(path) not in closed:
            raise error(path)
        return real_stat(path, *args, **kwargs)

    def fake_scandir(path='.'):
        if refuse(path):
            raise error(path)
        return real_scandir(path)
    monkeypatch.setattr(builtins, 'open', fake_open)
    monkeypatch.setattr(os, 'stat', fake_stat)
    monkeypatch.setattr(os, 'scandir', fake_scandir)
    monkeypatch.setattr(os.path, 'isfile', lambda path: _is_file(path))


def _is_file(path):
    try:
        return os.path.stat.S_ISREG(os.stat(path).st_mode)
    except (OSError, ValueError):
        return False


NAV2 = 'controller_server:\n  ros__parameters:\n    controller_frequency: 20.0\n'


# --- a file that cannot be read ------------------------------------------------------------------------------------

@pytest.mark.parametrize('code', [errno.EACCES, errno.EIO])
@pytest.mark.parametrize('name', ['launch/one.launch.py', 'package.xml', 'config/nav2_params.yaml'])
def test_a_changed_file_that_cannot_be_read_is_said(tmp_path, monkeypatch, capsys, name, code):
    package(tmp_path / 'src/one', 'one')
    (tmp_path / 'src/one/config').mkdir()
    (tmp_path / 'src/one/config/nav2_params.yaml').write_text(NAV2)
    committed(tmp_path)
    path = tmp_path / 'src/one' / name
    path.write_text(path.read_text() + '\n')
    assert _run_main(tmp_path, monkeypatch, capsys)[1]['checks_skipped'] == []
    deny(monkeypatch, path, code=code)
    status, report = _run_main(tmp_path, monkeypatch, capsys)
    assert (status, report['status'], report['issues']) == (0, 'pass', [])
    assert report['checks_skipped'] == ['changed files: 1 file could not be read and was not checked (%s): src/one/%s'
                                        % (os.strerror(code), name)]


def test_files_with_one_reason_share_a_note_and_the_others_are_checked(tmp_path, monkeypatch, capsys):
    files = [package(tmp_path / 'src' / name, name, launch=BROKEN) for name in 'abc']
    git(tmp_path, 'init', '-q')
    deny(monkeypatch, *files[:2])
    status, report = _run_main(tmp_path, monkeypatch, capsys)
    assert status == 1 and [issue['file'] for issue in report['issues'] if issue['severity'] == 'error'] == [
        str(files[2])]
    assert report['checks_skipped'] == ['changed files: 2 files could not be read and were not checked '
                                        '(Permission denied): src/a/launch/a.launch.py, src/b/launch/b.launch.py']


def test_a_file_that_is_gone_is_no_note(tmp_path, monkeypatch, capsys):
    launch = package(tmp_path / 'src/one', 'one')
    committed(tmp_path)
    launch.write_text(BROKEN)
    monkeypatch.setenv('SKILL_WORKSPACE', str(tmp_path))
    for code in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
        with monkeypatch.context() as patch:
            deny(patch, launch, code=code)
            assert _run_main(tmp_path, patch, capsys)[1]['checks_skipped'] == []
    launch.unlink()
    assert _run_main(tmp_path, monkeypatch, capsys)[1]['checks_skipped'] == []


def test_a_file_that_was_not_read_is_not_counted_as_checked(tmp_path, monkeypatch, capsys):
    launch = package(tmp_path / 'one', 'one')
    git(tmp_path, 'init', '-q')
    log = tmp_path / 'log'
    deny(monkeypatch, launch)
    monkeypatch.setattr(hook, '_resolve_workspace', lambda: str(tmp_path))
    monkeypatch.setenv('SKILL_RUNS_LOG', str(log))
    with pytest.raises(SystemExit):
        hook.main()
    entry = json.loads(log.read_text())
    assert (entry['launch_files_checked'], entry['package_xmls_checked']) == (0, 1)
    assert entry['checks_skipped'] == json.loads(capsys.readouterr().out)['checks_skipped'] != []


# --- a directory that cannot be read -------------------------------------------------------------------------------

def closed_status(monkeypatch, *lines):
    """What git writes to stderr of a status when it runs without the right to read a directory."""
    ask = hook._git

    def answer(args, cwd, listing, *nested):
        done = ask(args, cwd, listing, *nested)
        if args[0] == 'status':
            done = subprocess.CompletedProcess(done.args, 0, b'', ('\n'.join(lines) + '\n').encode())
        return done
    monkeypatch.setattr(hook, '_git', answer)


def test_a_directory_git_cannot_open_is_said_once(tmp_path, monkeypatch, capsys):
    package(tmp_path / 'src/one', 'one')
    committed(tmp_path)
    closed_status(monkeypatch, "src/one/launch/one.launch.py: Permission denied",
                  "src/one/launch/README.md: Permission denied",
                  "warning: unable to access 'src/one/launch/.gitignore': Permission denied",
                  "warning: could not open directory 'src/one/launch/': Permission denied",
                  "warning: could not open directory 'build/': Permission denied")
    deny(monkeypatch, tmp_path / 'src/one/launch')
    status, report = _run_main(tmp_path, monkeypatch, capsys)
    assert (status, report['issues']) == (0, [])
    assert report['checks_skipped'] == ['changed files: 1 directory could not be listed, and what changed in it is '
                                        'not known (Permission denied): src/one/launch']


def test_a_directory_whose_files_git_cannot_look_at_names_the_files(tmp_path, monkeypatch, capsys):
    package(tmp_path / 'src/one', 'one')
    committed(tmp_path)
    closed_status(monkeypatch, 'src/one/launch/one.launch.py: Permission denied', 'src/one/notes.md: Permission denied')
    deny(monkeypatch, tmp_path / 'src/one/launch')
    assert _run_main(tmp_path, monkeypatch, capsys)[1]['checks_skipped'] == [
        'changed files: 1 file could not be read and was not checked (Permission denied): '
        'src/one/launch/one.launch.py']


def test_a_name_git_gives_from_inside_a_submodule_is_told_as_such(tmp_path, monkeypatch, capsys):
    package(tmp_path / 'src/one', 'one')
    committed(tmp_path)
    closed_status(monkeypatch, 'launch/lib.launch.py: Permission denied',
                  "warning: could not open directory 'launch/': Permission denied",
                  "warning: could not open directory 'build/x/': Permission denied")
    assert _run_main(tmp_path, monkeypatch, capsys)[1]['checks_skipped'] == [
        'changed files: 1 directory could not be listed, and what changed in it is not known '
        '(Permission denied, in a submodule): launch']


def test_a_directory_a_scan_cannot_open_is_said(tmp_path, monkeypatch, capsys):
    package(tmp_path / 'src/one', 'one')
    package(tmp_path / 'src/two', 'two')
    (tmp_path / 'src/build').mkdir()
    deny(monkeypatch, tmp_path / 'src/two', tmp_path / 'src/build')
    monkeypatch.setattr(hook, '_git_touched_paths', lambda *args: None)  # no git
    assert _run_main(tmp_path, monkeypatch, capsys)[1]['checks_skipped'][-1] == (
        'changed files: 1 directory could not be listed, and what changed in it is not known '
        '(Permission denied): src/two')


def test_a_web_project_hears_nothing_of_a_closed_data_directory(tmp_path, monkeypatch, capsys):
    (tmp_path / 'web').mkdir()
    (tmp_path / 'web/index.html').write_text('x')
    (tmp_path / 'data').mkdir()
    (tmp_path / 'data/compose.yaml').write_text('a: 1\n')
    deny(monkeypatch, tmp_path / 'data')
    monkeypatch.setattr(hook, '_git_touched_paths', lambda *args: None)
    assert _run_main(tmp_path, monkeypatch, capsys)[1]['checks_skipped'] == []
    monkeypatch.setenv('SKILL_WORKSPACE', str(tmp_path))
    assert len(_run_main(tmp_path, monkeypatch, capsys)[1]['checks_skipped']) == 1
    monkeypatch.delenv('SKILL_WORKSPACE')
    package(tmp_path / 'robot', 'robot')
    assert len(_run_main(tmp_path, monkeypatch, capsys)[1]['checks_skipped']) == 1


@pytest.mark.skipif(not hasattr(os, 'geteuid') or os.geteuid() == 0, reason='root reads every directory')
def test_the_words_of_the_installed_git_are_understood(tmp_path, monkeypatch, capsys):
    launch = package(tmp_path / 'src/one', 'one')
    committed(tmp_path)
    monkeypatch.setenv('LC_ALL', 'de_DE.UTF-8')
    launch.parent.chmod(0)
    try:
        notes = _run_main(tmp_path, monkeypatch, capsys)[1]['checks_skipped']
    finally:
        launch.parent.chmod(0o755)
    assert notes == ['changed files: 1 directory could not be listed, and what changed in it is not known '
                     '(Permission denied): src/one/launch']


def test_the_adapter_tells_a_closed_file_once():
    from scripts import claude_hook

    def items(note, unread, root='/ws', checked='/ws'):
        plan = {'changed': set(), 'view': {'recorded': False}, 'checked': checked,
                'report': {'checks_skipped': [unread]}}
        report = {'issues': [], 'issues_count': 0, 'status': 'pass', 'checks_skipped': [note, 'other note']}
        found = claude_hook._stop_items(report, plan, root)
        return [item for item in found if 'could not be' in item['text']]
    note = 'changed files: 2 files could not be read and were not checked (Permission denied): a/x.launch.py, b/y.yaml'
    both = ('2 files could not be read or parsed, so what they declare was not checked: '
            'a/x.launch.py (unreadable: Permission denied), b/y.yaml (unreadable: Permission denied)')
    assert items(note, both) == []
    assert len(items(note, both.replace('b/y.yaml', 'c/y.yaml'))) == 1
    assert len(items(note, 'nothing')) == 1
    assert len(items(note, both, root='/other')) == 1


# --- the workspace check -------------------------------------------------------------------------------------------

@pytest.mark.parametrize('name', ['launch/one.launch.py', 'test/one.launch.py', 'one.launch.py'])
def test_the_workspace_check_names_a_launch_file_it_cannot_read(tmp_path, monkeypatch, capsys, name):
    package(tmp_path / 'src/one', 'one')
    path = tmp_path / 'src/one' / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(GOOD)
    monkeypatch.setattr(workspace_hook, '_read_input', lambda: {'cwd': str(tmp_path)})
    deny(monkeypatch, path)
    workspace_hook.main()
    report = json.loads(capsys.readouterr().out)
    assert not [issue for issue in report['issues'] if 'ermission' in issue['message']]
    notes = [note for note in report['checks_skipped'] if 'could not be read' in note]
    assert len(notes) == 1 and 'src/one/%s (unreadable: Permission denied)' % name in notes[0]


# --- arguments -----------------------------------------------------------------------------------------------------

def start(script, *arguments, cwd, **env):
    """The hook as a person starts it, with a stdin that never ends."""
    reader, writer = os.pipe()
    try:
        done = subprocess.run([sys.executable, '-B', str(ROOT / 'scripts' / script), *arguments], cwd=cwd, text=True,
                              stdin=reader, capture_output=True, env={**os.environ, **env}, timeout=20)
    finally:
        os.close(reader)
        os.close(writer)
    return done.returncode, done.stdout, done.stderr


@pytest.mark.parametrize('script', [STOP, WORKSPACE])
@pytest.mark.parametrize('arguments', [('--help',), ('-h',), ('--workspace', 'x', '--help')])
def test_help_is_printed_and_nothing_is_checked(tmp_path, script, arguments):
    package(tmp_path / 'one', 'one', launch=BROKEN)
    code, out, err = start(script, *arguments, cwd=tmp_path, SKILL_RUNS_LOG='1')
    assert (code, err) == (0, '')
    assert out.startswith('usage: SKILL_WORKSPACE=DIRECTORY python3 ' + script) and 'issues_count' not in out
    assert sorted(path.name for path in tmp_path.iterdir()) == ['one']


@pytest.mark.parametrize('script', [STOP, WORKSPACE])
@pytest.mark.parametrize('arguments', [('--workspace', 'other'), ('other',), ('--bogus',), ('--json',), ('',)])
def test_an_argument_is_refused_and_never_with_2(tmp_path, script, arguments):
    code, out, err = start(script, *arguments, cwd=tmp_path, SKILL_RUNS_LOG='1')
    assert (code, out) == (1, '')
    assert ' '.join(map(repr, arguments)) in err and 'SKILL_WORKSPACE' in err and err.count('\n') == 1
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize('script,code', [(STOP, 1), (WORKSPACE, 0)])
def test_without_arguments_the_hook_reports(tmp_path, script, code):
    package(tmp_path / 'one', 'one', launch=BROKEN)
    done = subprocess.run([sys.executable, '-B', str(ROOT / 'scripts' / script)], capture_output=True, text=True,
                          input=json.dumps({'cwd': str(tmp_path)}), timeout=30)
    report = json.loads(done.stdout)
    assert done.returncode == code and report['status'] == 'fail'


# --- the log -------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('value', ['0', 'false', 'no', 'off', 'OFF', 'False', ' off ', 'No'])
def test_a_word_for_off_writes_no_log(tmp_path, monkeypatch, value):
    monkeypatch.setenv('SKILL_RUNS_LOG', value)
    assert hook._resolve_log_path(str(tmp_path)) is None


@pytest.mark.parametrize('value', ['./off', 'off.log', 'n', 'disabled', 'on', '00', 'logs/0'])
def test_any_other_word_stays_a_path(tmp_path, monkeypatch, value):
    monkeypatch.setenv('SKILL_RUNS_LOG', value)
    assert hook._resolve_log_path(str(tmp_path)) == os.path.join(str(tmp_path), value)


# --- an empty name or license --------------------------------------------------------------------------------------

EMPTY = [('<{0}/>', True), ('<{0}></{0}>', True), ('<{0}>  \n</{0}>', True), ('<{0}>\u00a0</{0}>', True),
         ('<{0}><!-- x --></{0}>', True), ('<{0}><b>x</b></{0}>', True), ('<{0}>x</{0}><{0}/>', True),
         ('<{0}>x</{0}>', False), ('<{0}><!-- c -->x</{0}>', False), ('<{0}><b/>x</{0}>', False)]


@pytest.mark.parametrize('space', ['', ' xmlns="http://example.com/x"'])
@pytest.mark.parametrize('form,empty', EMPTY)
def test_an_empty_name_or_license_is_reported(tmp_path, form, empty, space):
    path = tmp_path / 'package.xml'
    messages = {}
    for tag, other in (('name', 'license'), ('license', 'name')):
        path.write_text('<package format="3"%s>%s<%s>x</%s></package>' % (
            space, form.format(tag), other, other), encoding='utf-8')
        messages[tag] = [(issue['severity'], issue['message']) for issue in hook.validate_package_xml(str(path))]
    assert messages == {'name': [('error', 'package.xml has an empty <name> element')] * empty,
                        'license': [('warning', 'package.xml has an empty <license> element')] * empty}


def test_a_missing_name_keeps_its_message_and_a_foreign_one_is_none(tmp_path):
    path = tmp_path / 'package.xml'
    path.write_text('<package format="3" xmlns:x="urn:x"><x:name>a</x:name></package>')
    assert [issue['message'] for issue in hook.validate_package_xml(str(path))] == [
        'package.xml missing <name> element', 'package.xml missing <license> element']


def test_an_empty_name_of_another_kind_of_manifest_is_silent(tmp_path, monkeypatch, capsys):
    (tmp_path / 'package.xml').write_text('<package version="2.0" xmlns="http://pear.php.net/dtd/package-2.0"><name/>'
                                          '</package>')
    git(tmp_path, 'init', '-q')
    assert _run_main(tmp_path, monkeypatch, capsys)[1]['issues'] == []
    # A named workspace is checked without that selection, as docs/TOOLS.md says.
    monkeypatch.setenv('SKILL_WORKSPACE', str(tmp_path))
    status, report = _run_main(tmp_path, monkeypatch, capsys)
    assert status == 1 and 'package.xml has an empty <name> element' in [i['message'] for i in report['issues']]


def test_an_empty_name_in_an_older_format_gives_both_messages(tmp_path):
    path = tmp_path / 'package.xml'
    path.write_text('<package format="1"><name/><license>MIT</license></package>')
    assert [(issue['severity'], issue['message']) for issue in hook.validate_package_xml(str(path))] == [
        ('warning', 'package.xml uses format 1, recommend format 3'),
        ('error', 'package.xml has an empty <name> element')]


# --- a change far down ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize('nested', [False, True])
@pytest.mark.parametrize('levels', [7, 10])
def test_a_changed_file_is_checked_at_any_depth(tmp_path, monkeypatch, capsys, levels, nested):
    git(tmp_path, 'init', '-q')
    top = tmp_path / 'a/b/c' if nested else tmp_path
    folder = top.joinpath(*['d%d' % level for level in range(levels)])
    old, new = package(folder / 'old', 'old'), folder / 'new.launch.py'
    out = [package(folder / name / 'x', 'x') for name in ('build', 'vendor', '.hidden')]
    committed(top)
    for path in [old, new, *out]:
        path.write_text(BROKEN)
    report = _run_main(tmp_path, monkeypatch, capsys)[1]
    assert {issue['file'] for issue in report['issues'] if issue['severity'] == 'error'} == {str(old), str(new)}


def test_a_scan_keeps_its_depth(tmp_path):
    package(tmp_path / 'a/b/c/d', 'near')
    package(tmp_path / 'a/b/c/d/e/f/g', 'far')
    assert [Path(path).name for path in hook._validation_files(str(tmp_path))[0]] == ['near.launch.py']


def test_new_files_far_down_are_checked_after_the_others(tmp_path, monkeypatch):
    git(tmp_path, 'init', '-q')
    deep = tmp_path / 'a/b/c/d/e/f/g/h'
    deep.mkdir(parents=True)
    for number in range(3):
        (deep / ('%d.yaml' % number)).write_text('a: 1\n')
    (tmp_path / 'src').mkdir()
    near = tmp_path / 'src/nav2.yaml'
    near.write_text('a: 1\n')
    seen = []
    hook._validation_files(str(tmp_path), [], check=lambda kind, path: seen.append(path) or True)
    assert seen[0] == str(near) and len(seen) == 4


# --- directories with COLCON_IGNORE --------------------------------------------------------------------------------

def clone_in(top, folder, name='driver', launch=BROKEN):
    path = top / folder / name
    file = package(path, name)
    committed(path)
    file.write_text(launch)
    return file


def ignoring(top):
    git(top, 'init', '-q')
    (top / '.gitignore').write_text('/*/\n')
    git(top, 'add', '-A')
    git(top, 'commit', '-qm', 'top')


@pytest.mark.parametrize('marker', ['COLCON_IGNORE', 'AMENT_IGNORE', 'CATKIN_IGNORE'])
@pytest.mark.parametrize('where', ['src', 'src/driver'])
def test_a_marker_does_not_hide_a_change_in_a_clone(tmp_path, monkeypatch, capsys, marker, where):
    ignoring(tmp_path)
    changed = clone_in(tmp_path, 'src')
    clone_in(tmp_path, 'src', 'clean', launch=GOOD)
    (tmp_path / where / marker).write_text('')
    report = _run_main(tmp_path, monkeypatch, capsys)[1]
    assert [issue['file'] for issue in report['issues'] if issue['severity'] == 'error'] == [str(changed)]
    assert report['checks_skipped'] == []


@pytest.mark.parametrize('kind', ['.built_by', '.colcon_install_layout'])
def test_what_colcon_built_is_not_searched(tmp_path, kind):
    ignoring(tmp_path)
    clone_in(tmp_path, 'out')
    (tmp_path / 'out/COLCON_IGNORE').write_text('')
    (tmp_path / 'out' / kind).write_text('colcon')
    assert hook._validation_files(str(tmp_path)) == ([], [], [])


def test_a_colcon_log_directory_of_another_name_is_searched_like_any_other(tmp_path):
    """colcon puts only COLCON_IGNORE there, so nothing tells it from sources that were put aside."""
    ignoring(tmp_path)
    wanted = clone_in(tmp_path, 'my_log')
    (tmp_path / 'my_log/COLCON_IGNORE').write_text('')
    assert hook._validation_files(str(tmp_path))[0] == [str(wanted)]


def test_an_archive_of_clones_takes_no_place_from_the_sources(tmp_path, monkeypatch):
    monkeypatch.setattr(hook, '_MAX_REPOS', 4)
    ignoring(tmp_path)
    for number in range(6):
        clone_in(tmp_path, 'archive', 'r%d' % number)
    (tmp_path / 'archive/COLCON_IGNORE').write_text('')
    wanted = clone_in(tmp_path, 'src')
    seen, notes = [], []
    hook._validation_files(str(tmp_path), notes, check=lambda kind, path: seen.append(path) or True)
    assert seen[0] == str(wanted) and len(seen) == 5
    assert notes == ['changed files: more than 4 repositories, the changes in 2 of them '
                     '(archive/r4, archive/r5) were not listed']


def test_directories_put_aside_that_no_time_is_left_for_are_named(tmp_path, monkeypatch):
    ignoring(tmp_path)
    clone_in(tmp_path, 'archive')
    (tmp_path / 'archive/COLCON_IGNORE').write_text('')
    wanted = clone_in(tmp_path, 'src')
    seen, notes, clock = [], [], [0.0]
    monkeypatch.setattr(hook, 'time', type('Clock', (), {'monotonic': staticmethod(lambda: clock[0])}))

    def check(kind, path):
        seen.append(path)
        clock[0] = 8.5
        return True
    hook._validation_files(str(tmp_path), notes, 6.0, 8.0, check)
    assert seen == [str(wanted)]
    assert notes == ['time limit reached: repositories were not looked for in archive']


# --- a disk that does not answer -----------------------------------------------------------------------------------

SLOW = '''import builtins, time
opened = builtins.open
def slow_open(path, *args, **kwargs):
    if str(path).endswith({name!r}):
        time.sleep(60)
    return opened(path, *args, **kwargs)
builtins.open = slow_open
'''


def test_a_file_that_never_answers_costs_only_itself(tmp_path, monkeypatch):
    """The limits are those of the product: 9 seconds in the hook, 12 in the adapter that waits for it."""
    root = tmp_path / 'ws'
    for name in ('one', 'two'):
        package(root / 'src' / name, name, launch=BROKEN)
    git(root, 'init', '-q')
    site = tmp_path / 'site'
    site.mkdir()
    (site / 'sitecustomize.py').write_text(SLOW.format(name='two.launch.py'))
    done = subprocess.run([sys.executable, '-B', str(ROOT / 'scripts' / STOP)], capture_output=True, text=True,
                          input=json.dumps({'cwd': str(root)}), timeout=12, env={**os.environ, 'PYTHONPATH': str(site)})
    report = json.loads(done.stdout)
    assert done.returncode == 1
    assert [issue['file'] for issue in report['issues'] if issue['severity'] == 'error'] == [
        str(root / 'src/one/launch/one.launch.py')]
    assert report['checks_skipped'] == ['time limit reached: the check was stopped while it waited for the disk; '
                                        'what it had found is reported']
