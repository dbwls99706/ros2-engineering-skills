"""The adapter as Claude Code runs it, over real workspaces: what one session is handed at Stop."""

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import claude_hook as hook
from tests.test_workspace_checks import LAUNCH, make_package

SCRIPT = Path(hook.__file__).resolve()
BROKEN_LAUNCH = LAUNCH.replace("executable='driver'", "executable='other'")
SYNTAX_ERROR = 'from launch import LaunchDescription\ndef generate_launch_description(:\n'


def git(root, *args):
    subprocess.run(['git', '-C', str(root), '-c', 'commit.gpgsign=false', '-c', 'user.name=Test',
                    '-c', 'user.email=test@example.invalid', *args],
                   check=True, capture_output=True)


def committed(root):
    git(root, 'init', '-q')
    git(root, 'add', '-A')
    git(root, 'commit', '-qm', 'baseline')


@pytest.fixture
def session(tmp_path):
    """run(event, **payload) for one session in *root*, with a private cache."""
    env = {key: value for key, value in os.environ.items()
           if key not in (hook.DISABLE_ENV, hook.WORKSPACE_ENV, 'SKILL_WORKSPACE', 'CLAUDE_PROJECT_DIR')}
    env['XDG_CACHE_HOME'] = str(tmp_path / 'cache')
    root = tmp_path / 'ws'
    root.mkdir()

    def run(event, mode=None, **extra):
        payload = {'hook_event_name': event, 'cwd': str(root), 'session_id': 'end-to-end', **extra}
        if event == 'SessionStart':
            payload.setdefault('source', 'startup')
        done = subprocess.run([sys.executable, '-B', str(SCRIPT), event], capture_output=True, text=True,
                              env=dict(env, **({hook.WORKSPACE_ENV: mode} if mode else {})),
                              input=json.dumps(payload), timeout=60)
        assert done.returncode == 0 and 'Traceback' not in done.stderr, done.stderr
        return json.loads(done.stdout)
    run.root, run.env = root, env
    return run


def test_a_new_warning_of_the_session_is_handed_over_beside_41_external_errors(session):
    # 41 packages taken from elsewhere, each with a launch error, fill the limit on listed findings.
    for number in range(41):
        make_package(session.root / 'src' / 'third_party', name=f'tp{number:02d}', installed=('launch',),
                     files={'launch/x.launch.py': BROKEN_LAUNCH.replace("'demo'", f"'tp{number:02d}'"),
                            'launch/placeholder': ''})
    mine = make_package(session.root / 'src', name='mine')
    committed(session.root)
    assert session('SessionStart') == {}
    driver = mine / 'mine' / 'driver.py'
    driver.write_text('import serial\n' + driver.read_text())
    output = session('Stop')
    assert output['decision'] == 'block' and 'serial' in output['reason']


@pytest.mark.parametrize('count', [41, 65])
def test_every_finding_of_a_changed_package_is_handed_over_in_turn(session, count):
    mine = make_package(session.root / 'src', name='mine', installed=('launch',), files={'launch/placeholder': ''})
    assert session('SessionStart') == {}
    for number in range(count):
        (mine / 'launch' / f'n{number:02d}.launch.py').write_text(
            BROKEN_LAUNCH.replace("'demo'", "'mine'").replace("'other'", f"'missing{number:02d}'"))
    given = set()
    for _stop in range(count):
        output = session('Stop')
        if 'decision' not in output:
            break
        now = set(re.findall(r"executable 'missing(\d\d)'", output['reason'])) - given
        assert now  # every Stop hands over something not given before
        given |= now
    assert given == {f'{number:02d}' for number in range(count)}


def test_a_clean_clone_is_never_named_when_only_its_neighbour_changed(session):
    # The workspace is no repository; its packages are separate clones. The clean one holds
    # a Nav2 parameter file only the changed-file check reads.
    pytest.importorskip('yaml')
    demo = make_package(session.root / 'src', name='demo')
    clean = make_package(session.root / 'src', name='clean',
                         files={'config/nav2_params.yaml': 'amcl:\n  ros__parameters: [unclosed\n'})
    committed(demo)
    committed(clean)
    assert session('SessionStart') == {}
    assert session('Stop') == {}
    (demo / 'launch').mkdir(exist_ok=True)
    (demo / 'launch' / 'demo.launch.py').write_text(SYNTAX_ERROR)
    output = session('Stop')
    assert output['decision'] == 'block' and 'src/demo/launch/demo.launch.py' in output['reason']
    assert 'src/clean' not in json.dumps(output)


def test_the_first_package_of_an_empty_workspace_is_asked_for_its_tests(session):
    assert session('SessionStart') == {}
    make_package(session.root / 'src', name='demo', files={'test/test_driver.py': 'def test_it():\n    pass\n'})
    output = session('Stop')
    assert output['decision'] == 'block'
    assert 'demo: `cd src/demo && python3 -m pytest test -q`' in output['reason']


@pytest.mark.skipif(os.sep != '/', reason='POSIX file names')
@pytest.mark.parametrize('mode', [None, 'off'])
def test_a_launch_file_whose_name_is_not_utf8_is_reported(session, mode):
    package = make_package(session.root / 'src', name='demo')
    (package / 'launch').mkdir(exist_ok=True)
    name = os.fsencode(str(package / 'launch')) + b'/caf\xe9.launch.py'
    with open(name, 'w') as handle:
        handle.write(SYNTAX_ERROR)
    assert session('SessionStart', mode=mode) == {}
    output = session('Stop', mode=mode)
    assert set(output) == {'systemMessage'} and 'launch.py:2: Syntax error' in output['systemMessage']
    if mode == 'off':  # the changed-file check alone: its report names the file as display_path shows it
        assert str(package / 'launch' / 'caf\\xe9.launch.py:2: Syntax error') in output['systemMessage']
        json.loads(json.dumps(output, ensure_ascii=False).encode('utf-8'))  # no lone surrogate


PECL_2 = ('<?xml version="1.0" encoding="UTF-8"?>\n'
          '<package packagerversion="1.10.13" version="2.0" xmlns="http://pear.php.net/dtd/package-2.0">\n'
          ' <name>apcu</name>\n <channel>pecl.php.net</channel>\n <summary>APCu</summary>\n</package>\n')
PEAR_1 = ('<?xml version="1.0" encoding="UTF-8"?>\n<package version="1.0">\n <name>Foo</name>\n'
          ' <summary>Foo</summary>\n <release><version>1.0</version></release>\n</package>\n')


@pytest.mark.parametrize('mode', [None, 'advise', 'off'])
def test_php_package_manifests_bring_no_ros_2_message(session, mode):
    (session.root / 'README').write_text('php\n')
    committed(session.root)
    assert session('SessionStart', mode=mode) == {}
    for name, manifest in (('pecl', PECL_2), ('pear', PEAR_1)):
        (session.root / name).mkdir()
        (session.root / name / 'package.xml').write_text(manifest)
    assert session('Stop', mode=mode) == {}


CLOSED = '''import builtins
opened = builtins.open
def closed(path, *args, **kwargs):
    if str(path).endswith('x.launch.py'):
        raise PermissionError(13, 'Permission denied', str(path))
    return opened(path, *args, **kwargs)
builtins.open = closed
'''


def test_a_launch_file_that_cannot_be_read_is_told_once_and_is_no_finding(session, tmp_path):
    mine = make_package(session.root / 'src', name='mine', installed=('launch',), files={'launch/x.launch.py': LAUNCH})
    committed(session.root)
    assert session('SessionStart') == {}
    (mine / 'launch' / 'x.launch.py').write_text(SYNTAX_ERROR)
    site = tmp_path / 'site'
    site.mkdir()
    (site / 'sitecustomize.py').write_text(CLOSED)
    session.env['PYTHONPATH'] = str(site)
    output = session('Stop')
    assert 'decision' not in output and output['systemMessage'].count('x.launch.py') == 1
    del session.env['PYTHONPATH']
    assert 'syntax' in json.dumps(session('Stop'))  # what was not read is not taken for told


# --- what was not checked --------------------------------------------------------------------------------------------

@pytest.mark.parametrize('count', [11, 12, 14])
@pytest.mark.parametrize('mode', [None, 'off'])
def test_a_missing_pyyaml_is_said_first_beside_many_files_that_were_not_checked(session, tmp_path, mode, count):
    git(session.root, 'init', '-q')
    for number in range(count):  # manifests that do not tell whether they are of ROS
        folder = session.root / 'data' / f'p{number:02d}'
        folder.mkdir(parents=True)
        (folder / 'package.xml').write_text('<package>\n  <name>x</name>\n')
    (session.root / 'nav2_params.yaml').write_text('amcl:\n  ros__parameters: [unclosed\n')
    blocked = tmp_path / 'blocked'
    blocked.mkdir()
    (blocked / 'yaml.py').write_text("raise ImportError('no PyYAML here')\n")
    session.env['PYTHONPATH'] = str(blocked)
    text = session('Stop', mode=mode)['systemMessage']
    assert 'Skipped: nav2_yaml: PyYAML is not installed' in text
    seen = {name for name in re.findall(r'data/(p\d\d)/package.xml: not checked', text)}
    while 'systemMessage' in (output := session('Stop', mode=mode)):
        now = set(re.findall(r'data/(p\d\d)/package.xml: not checked', output['systemMessage']))
        assert now and not now & seen and 'PyYAML' not in output['systemMessage']
        seen |= now
    assert seen == {f'p{number:02d}' for number in range(count)}


def test_a_nav2_file_is_checked_beside_many_files_that_were_not(session):
    pytest.importorskip('yaml')
    git(session.root, 'init', '-q')
    for number in range(14):
        folder = session.root / 'data' / f'p{number:02d}'
        folder.mkdir(parents=True)
        (folder / 'package.xml').write_text('<package>\n  <name>x</name>\n')
    (session.root / 'nav2_params.yaml').write_text('amcl:\n  ros__parameters: [unclosed\n')
    text = session('Stop')['systemMessage']
    assert 'YAML syntax error' in text and 'PyYAML' not in text


# --- a pytest run whose tests a configuration file chooses -----------------------------------------------------------

@pytest.mark.parametrize('options,ran,asked', [
    ('', True, False),
    ('-c /dev/null', True, False),
    ('-c only.ini', False, True),
    ('-c only.ini src/demo', False, True),
    ('-c other.ini', False, True),
    ('--config-file=other.ini', False, True),
    ('-qc other.ini', False, True),
    ('-c=other.ini', False, True),
    ('-c files.ini', False, True),
    ('-o=addopts=--co', False, True),
    ('-o python_files=check_*.py', False, True),
    ('--collect-only', False, True),
    ('-c pytest.ini', True, True),  # what the file holds is not read
])
def test_a_run_whose_tests_a_configuration_file_chooses_is_asked_for_once(session, tmp_path, options, ran, asked):
    marker = tmp_path / 'ran'
    demo = make_package(session.root / 'src', name='demo', files={
        'test/test_one.py': 'def test_it():\n    open(%r, "a").close()\n' % str(marker)})
    (session.root / 'elsewhere').mkdir()
    (session.root / 'elsewhere' / 'test_two.py').write_text('def test_other():\n    pass\n')
    for name, text in (('only.ini', 'addopts = --collect-only'), ('other.ini', 'testpaths = elsewhere'),
                       ('files.ini', 'python_files = check_*.py'), ('pytest.ini', '')):
        (session.root / name).write_text('[pytest]\n' + text + '\n')
    assert session('SessionStart') == {}
    (demo / 'demo' / 'driver.py').write_text((demo / 'demo' / 'driver.py').read_text() + '# changed\n')
    command = ('python3 -m pytest -q ' + options).strip()
    session('PreToolUse', tool_name='Bash', tool_input={'command': command})
    env = {key: value for key, value in session.env.items() if key not in ('PYTEST_ADDOPTS', 'PYTEST_PLUGINS')}
    subprocess.run([sys.executable, '-B', '-m', 'pytest', '-p', 'no:cacheprovider', *shlex.split(command)[3:]],
                   cwd=session.root, env=env, capture_output=True, timeout=120)
    assert marker.exists() == ran
    output = session('Stop')
    assert ('decision' in output) == asked
    assert ('demo: `cd src/demo && python3 -m pytest test -q`' in output.get('reason', '')) == asked
    assert session('Stop') == {}
