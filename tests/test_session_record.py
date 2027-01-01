"""What a session record is trusted for when the start and the Stop did not look at the same thing."""

import ast
import errno
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from scripts import claude_hook as hook
from scripts import hook_contract as contract
from scripts import skill_stop_hook as stop_hook
from scripts import skill_workspace_hook as workspace_hook
from tests.test_stop_end_to_end import BROKEN_LAUNCH, SYNTAX_ERROR, committed, session  # noqa: F401 - a fixture
from tests.test_workspace_checks import NODE, launch, make_package

EXCLUDE = workspace_hook.EXCLUDE_ENV
NEW = hook.HANDOVER_NEW
TESTS = {'test/test_driver.py': 'def test_it():\n    pass\n'}


def tested(root, name, path=None, files=None):
    """A package with tests in *root*/src, its name in package.xml changed to *name* when it has a *path* of its own."""
    package = make_package(root / 'src', name=path or name, files={**TESTS, **(files or {})})
    if path:
        manifest = package / 'package.xml'
        manifest.write_text(manifest.read_text().replace(f'<name>{path}</name>', f'<name>{name}</name>'))
    return package


def known(root, name='known'):
    """A package with tests and one old finding."""
    return tested(root, name, files={f'{name}/extra.py': 'import serial\n'})


def edit(package):
    driver = package / package.name / 'driver.py'
    driver.write_text(driver.read_text() + '\n\nRATE = 5\n')


def record(run):
    stored, = Path(run.env['XDG_CACHE_HOME']).rglob('workspace/*.json')
    return json.loads(stored.read_text())


def rewrite(run, **changes):
    """Change the stored record; a value of None takes the key out."""
    stored, = Path(run.env['XDG_CACHE_HOME']).rglob('workspace/*.json')
    kept = {**json.loads(stored.read_text()), **changes}
    stored.write_text(json.dumps({key: value for key, value in kept.items() if value is not None}))


def for_the_user_only(output, finding='serial'):
    """The old finding is shown once, not called new, and the turn is not continued."""
    return set(output) == {'systemMessage'} and finding in output['systemMessage'] and NEW not in str(output)


# --- a name that cannot be shown does not cost the package, nor the others ------------------------------------------

NAMES = ['a' * 81, 'a' * 82, 'a' * 200, 'motor-base', '3d_cam', 'motor_\u00e9', 'Motor_Base', 'motor__base']


@pytest.mark.parametrize('name', NAMES, ids=[name[:6] + str(len(name)) for name in NAMES])
def test_a_package_is_followed_whatever_its_name(session, name):  # noqa: F811
    package = tested(session.root, name, path='odd')
    assert session('SessionStart') == {}
    stored = record(session)
    assert stored['packages_complete'] and stored['baseline_complete'] and list(stored['packages']) == ['src/odd']
    tested(session.root, 'new_demo')
    (package / 'test' / 'test_more.py').write_text('def test_more():\n    pass\n')
    output = session('Stop')
    assert output['decision'] == 'block'
    assert '`cd src/odd && python3 -m pytest test -q`' in output['reason']
    assert 'new_demo: `cd src/new_demo && python3 -m pytest test -q`' in output['reason']
    # The command that selects by name is given only with the whole name.
    assert (f'colcon test --packages-select {name}`' in output['reason']) is (len(name) <= hook.NAME_SHOWN)
    assert name in output['reason'] or name[:hook.NAME_SHOWN] + '...: `cd src/odd' in output['reason']


def test_a_very_long_name_leaves_every_field_within_its_limit(session):  # noqa: F811
    package = tested(session.root, 'a' * 5000, path='odd')
    assert session('SessionStart') == {}
    edit(package)
    output = session('Stop')
    assert output['decision'] == 'block' and 'a' * (hook.NAME_SHOWN + 1) not in str(output)
    assert '`cd src/odd && python3 -m pytest test -q`' in output['reason']
    assert len(output['reason']) <= hook.HANDOVER_FEEDBACK + len(hook.HANDOVER_PREFACE)


@pytest.mark.parametrize('name', ['motor-base', 'a b'])
def test_a_new_finding_in_the_only_package_is_handed_over_whatever_its_name(session, name):  # noqa: F811
    package = tested(session.root, name, path='odd')
    assert session('SessionStart') == {}
    (package / 'odd' / 'extra.py').write_text('import serial\n')
    output = session('Stop')
    assert output['decision'] == 'block' and 'serial' in output['reason'] and NEW in output['reason']


@pytest.mark.parametrize('name', ['motor arm', '-motor', 'demo; touch x', '`id`'])
def test_a_name_no_command_is_built_from_is_said_once_without_it(session, name):  # noqa: F811
    package = tested(session.root, name, path='odd')
    committed(session.root)
    assert session('SessionStart') == {}
    assert record(session)['packages_complete'] and session('Stop') == {}  # an unchanged one is not mentioned
    edit(package)
    output = session('Stop')
    assert set(output) == {'systemMessage'} and name not in output['systemMessage']
    assert output['systemMessage'].count('Note: ' + hook.UNNAMED_NOTE % 1) == 1
    assert session('Stop') == {}
    tested(session.root, 'new_demo')
    output = session('Stop')
    assert output['decision'] == 'block' and 'new_demo: `cd src/new_demo' in output['reason']
    assert name not in str(output)


# --- a directory that is left out at one end only -------------------------------------------------------------------

@pytest.mark.parametrize('marker', [None, 'COLCON_IGNORE', 'AMENT_IGNORE', 'CATKIN_IGNORE'])
def test_searching_a_directory_again_is_no_work_of_the_session(session, marker):  # noqa: F811
    package = known(session.root)
    tested(session.root, 'other')
    committed(session.root)
    if marker:
        (package / marker).write_text('')
    else:
        session.env[EXCLUDE] = 'src/known'
    assert session('SessionStart') == {}
    stored = record(session)
    assert stored['packages_complete'] and stored['baseline_complete'] and list(stored['packages']) == ['src/other']
    if marker:
        (package / marker).unlink()
    else:
        del session.env[EXCLUDE]
    assert session('SessionStart', source='resume') == {}  # keeps the record
    assert for_the_user_only(session('Stop'))
    assert session('Stop') == {}
    tested(session.root, 'new_demo')
    output = session('Stop')
    assert output['decision'] == 'block' and 'new_demo: `' in output['reason'] and 'known' not in output['reason']
    edit(session.root / 'src' / 'other')
    output = session('Stop')
    assert output['decision'] == 'block' and 'other: `' in output['reason']


@pytest.mark.parametrize('start,stop', [(True, True), (False, True), (False, False)])
def test_an_exclusion_at_both_ends_or_added_later_stays_quiet(session, start, stop):  # noqa: F811
    known(session.root)
    tested(session.root, 'other')
    committed(session.root)
    session.env[EXCLUDE] = 'src/known' if start else ''
    assert session('SessionStart') == {}
    session.env[EXCLUDE] = 'src/known' if stop else ''
    output = session('Stop')
    assert output == {} if stop else for_the_user_only(output)


@pytest.mark.parametrize('marker', [None, 'COLCON_IGNORE'])
@pytest.mark.parametrize('left_out_at', ['start', 'stop'])
def test_findings_between_packages_are_not_new_when_one_is_left_out(session, left_out_at, marker):  # noqa: F811
    # Seen at one end only, `helper` brings findings to `user`, which is searched at both.
    helper = tested(session.root, 'helper', files={'helper/util.py': 'def there():\n    pass\n', 'helper/talk.py': (
        NODE.replace("'status'", "'speed'").replace("'command'", "'halt'"))})
    tested(session.root, 'user', files={
        'user/uses.py': 'from helper.util import missing\n',
        'user/listen.py': NODE.replace("'status'", "'halt'").replace("'command'", "'/spede'")})
    manifest = session.root / 'src' / 'user' / 'package.xml'
    manifest.write_text(manifest.read_text().replace('</package>', '  <depend>helper</depend>\n</package>'))
    committed(session.root)

    def leave_out(now):
        if marker is None:
            session.env[EXCLUDE] = 'src/helper' if now else ''
        elif now:
            (helper / marker).write_text('')
        elif (helper / marker).exists():
            (helper / marker).unlink()
    leave_out(left_out_at == 'start')
    assert session('SessionStart') == {}
    leave_out(left_out_at == 'stop')
    output = session('Stop')
    assert 'decision' not in output and NEW not in str(output)
    if left_out_at == 'start':
        assert 'defines no `missing`' in output['systemMessage']


def test_a_marker_taken_from_the_workspace_itself_makes_nothing_new(session):  # noqa: F811
    known(session.root)
    marker = session.root / 'COLCON_IGNORE'
    marker.write_text('')
    assert session('SessionStart') == {}
    assert record(session)['left_out'] == {'excluded': [], 'ignored': ['.']}
    marker.unlink()
    assert for_the_user_only(session('Stop'))


@pytest.mark.parametrize('start,stop,changed,asked', [
    ('src/known/data', '', False, False), ('', 'src/known/data', False, False),
    ('src/known/data', 'src/known/data', True, True), ('src/known/data', 'src/known/data', False, False)])
def test_an_exclusion_inside_a_package_at_one_end_is_no_change(session, start, stop, changed, asked):  # noqa: F811
    package = known(session.root)
    (package / 'data').mkdir()
    (package / 'data' / 'map.txt').write_text('map')
    tested(session.root, 'other')
    session.env[EXCLUDE] = start
    assert session('SessionStart') == {}
    session.env[EXCLUDE] = stop
    if changed:
        edit(package)
    output = session('Stop')
    assert ('decision' in output) is asked and 'serial' in str(output)
    assert ('known: `' in output.get('reason', '')) is asked


@pytest.mark.skipif(os.name == 'nt', reason='symbolic links')
def test_a_link_that_leads_outside_does_not_hide_an_edit_beside_it(session, tmp_path):  # noqa: F811
    package = tested(session.root, 'demo')
    assert session('SessionStart') == {}
    (tmp_path / 'meshes').mkdir()
    (package / 'meshes').symlink_to(tmp_path / 'meshes')
    (package / 'demo' / 'extra.py').write_text('import serial\n')
    output = session('Stop')
    assert output['decision'] == 'block' and 'demo: `cd src/demo' in output['reason'] and NEW in output['reason']


def test_a_marked_directory_without_a_package_changes_nothing(session):  # noqa: F811
    # colcon marks the build directory it makes. `user` breaks although only `helper` changed: that is new.
    helper = tested(session.root, 'helper', files={'helper/util.py': 'def there():\n    pass\n'})
    tested(session.root, 'user', files={'user/uses.py': 'from helper.util import there\n'})
    assert session('SessionStart') == {}
    (session.root / 'build_debug').mkdir()
    (session.root / 'build_debug' / 'COLCON_IGNORE').write_text('')
    (helper / 'helper' / 'util.py').write_text('def moved():\n    pass\n')
    output = session('Stop')
    line, = [line for line in output['reason'].splitlines() if 'src/user/user/uses.py' in line]
    assert line.endswith(NEW)


def left_out(*excluded, ignored=()):
    return [{'path': path, 'reason': 'excluded'} for path in excluded] + [
        {'path': path, 'reason': 'ignored'} for path in ignored] + [{'path': 'src/link', 'reason': 'link'}]


def compared(start, now, **report):
    """session_changes of two sets of {path: fingerprint}, with every package known at both ends."""
    states = [{'package': 'p', 'path': path, 'fingerprint': value, 'tests': None} for path, value in now.items()]
    start = {'packages_complete': True, 'baseline': ['k'], 'left_out': {'excluded': [], 'ignored': []}, **start}
    start['packages'] = {contract.record_key(path): value for path, value in start['packages'].items()}
    return contract.session_changes(start, {'packages': len(now), 'package_state': states, 'issues': [],
                                            'left_out': left_out(), **report})


LONG = 'src/' + 'x' * 250


@pytest.mark.parametrize('start,now,report,changed,trusted', [
    # The same directories at both ends.
    ({'packages': {'a': '1'}}, {'a': '2', 'b': '1'}, {}, {'a', 'b'}, True),
    # A name that only begins like the directory left out.
    ({'packages': {}, 'left_out': {'excluded': [], 'ignored': ['src/a']}}, {'src/ab': '1'}, {}, {'src/ab'}, True),
    ({'packages': {}, 'left_out': {'excluded': [], 'ignored': ['src/a']}}, {'src/a/b': '1'}, {}, set(), False),
    # Left out later: the package recorded there is gone, also when its path is recorded as a digest.
    ({'packages': {'src/a/b': '1'}}, {}, {'left_out': left_out(ignored=['src/a'])}, set(), False),
    ({'packages': {LONG: '1'}}, {}, {'left_out': left_out(ignored=['src'])}, set(), False),
    ({'packages': {LONG: '1'}}, {LONG: '1'}, {'left_out': left_out(ignored=['build_debug'])}, set(), True),
    # Not every package is known at the end that searched more.
    ({'packages': {}, 'packages_complete': False}, {}, {'left_out': left_out(ignored=['x'])}, set(), False),
    ({'packages': {}, 'left_out': {'excluded': [], 'ignored': ['x']}}, {}, {'packages': 1}, set(), False),
    # An exclusion inside a package, and one inside a workspace that is one package.
    ({'packages': {'a': '1', 'b': '1'}}, {'a': '2', 'b': '2'}, {'left_out': left_out('a/data')}, {'b'}, False),
    ({'packages': {'.': '1'}}, {'.': '2'}, {'left_out': left_out('data')}, set(), False),
    # What the start did not say, or could not hold.
    ({'packages': {'a': '1'}, 'left_out': None}, {'a': '2'}, {}, {'a'}, False),
    ({'packages': {'a': '1'}, 'left_out': {'excluded': 'x', 'ignored': []}}, {'a': '2'}, {}, {'a'}, False),
    ({'packages': {'a': '1'}}, {'a': '2'}, {'left_out': None}, {'a'}, False),
    # Another release of the checks, or one that is not known.
    ({'packages': {'a': '1'}, 'bundle_version': '1.0.0'}, {'a': '2'}, {'bundle_version': '1.0.0'}, {'a'}, True),
    ({'packages': {'a': '1'}, 'bundle_version': '1.0.0'}, {'a': '2'}, {'bundle_version': '1.0.1'}, {'a'}, False),
    ({'packages': {'a': '1'}, 'bundle_version': None}, {'a': '2'}, {'bundle_version': None}, {'a'}, False),
])
def test_what_the_two_ends_of_a_session_are_compared_for(start, now, report, changed, trusted):
    assert compared(start, now, **report) == (changed, {'k'} if trusted else None)


def test_the_directories_left_out_are_recorded_within_a_limit():
    few = left_out('src/caf\u00e9', ignored=['.', 'src/\udce9', 'src/' + 'x' * 4000])
    assert contract.recorded_left_out({'left_out': few}) == {
        'excluded': ['src/caf\u00e9'], 'ignored': ['.', 'src/' + 'x' * 4000, 'src/\udce9']}
    most = [f'a/{number}' for number in range(contract.MAX_RECORDED_LEFT_OUT)]
    assert len(contract.recorded_left_out({'left_out': left_out(ignored=most)})['ignored']) == len(most)
    assert contract.recorded_left_out({'left_out': left_out('one more', ignored=most)}) is None
    assert contract.recorded_left_out({'left_out': left_out(*('\u65e5' * 1000 + str(n) for n in range(11)))}) is None
    assert contract.recorded_left_out({}) is None


def test_with_too_many_directories_left_out_no_package_and_no_finding_is_called_new(session, monkeypatch):  # noqa: F811
    known(session.root)
    for number in range(contract.MAX_RECORDED_LEFT_OUT + 1):
        (session.root / 'archive' / str(number)).mkdir(parents=True)
        (session.root / 'archive' / str(number) / 'COLCON_IGNORE').write_text('')
    other = tested(session.root, 'other')
    assert session('SessionStart') == {}
    stored = record(session)
    assert stored['left_out'] is None and stored['baseline_complete'] and not stored['packages_complete']
    (session.root / 'archive' / '0' / 'COLCON_IGNORE').unlink()
    known(session.root / 'archive' / '0', 'opened')
    edit(other)
    output = session('Stop')
    assert output['decision'] == 'block' and 'other: `' in output['reason'] and 'opened' not in output['reason']
    assert 'serial' in output['systemMessage'] and NEW not in str(output)


def test_the_report_names_what_was_left_out_and_why(tmp_path, monkeypatch, capsys):
    for name in ('kept', 'marked', 'named', 'odd/ (excluded)'):
        make_package(tmp_path / 'src', name='p').rename(tmp_path / 'src' / name.replace('/', '_'))
    (tmp_path / 'src' / 'marked' / 'AMENT_IGNORE').write_text('')
    (tmp_path / 'src' / 'kept' / 'data').mkdir()
    (tmp_path / 'src' / 'link').symlink_to(os.path.dirname(tmp_path))
    monkeypatch.setenv('SKILL_WORKSPACE', str(tmp_path))
    monkeypatch.setenv(EXCLUDE, os.pathsep.join(['./src/named/', 'src/kept/data', 'not/there']))
    workspace_hook.main()
    report = json.loads(capsys.readouterr().out)
    assert report['left_out'] == [
        {'path': 'not/there', 'reason': 'excluded'}, {'path': 'src/kept/data', 'reason': 'excluded'},
        {'path': 'src/link', 'reason': 'link'}, {'path': 'src/marked', 'reason': 'ignored'},
        {'path': 'src/named', 'reason': 'excluded'}]
    assert sorted(report['not_searched']) == ['src/kept/data', 'src/link', 'src/named']


# --- a check that did not run at the start --------------------------------------------------------------------------

@pytest.fixture
def without_yaml(tmp_path):
    """The PYTHONPATH of an interpreter that has no PyYAML."""
    (tmp_path / 'no_yaml').mkdir()
    (tmp_path / 'no_yaml' / 'yaml.py').write_text("raise ImportError('no PyYAML here')\n")
    return str(tmp_path / 'no_yaml')


def with_parameters(root, name='known'):
    """A package that gives its node a parameter file without a section for it."""
    node = f"Node(package='{name}', executable='driver', name='driver', parameters=['config/driver.yaml'])"
    return tested(root, name, files={
        'launch/x.launch.py': launch(node), 'launch/placeholder': '', 'config/placeholder': '',
        'config/driver.yaml': 'pilot:\n  ros__parameters:\n    rate: 5.0\n'})


def test_a_check_that_first_runs_later_finds_nothing_new(session, without_yaml):  # noqa: F811
    pytest.importorskip('yaml')
    package = with_parameters(session.root)
    tested(session.root, 'other')
    committed(session.root)
    session.env['PYTHONPATH'] = without_yaml
    assert session('SessionStart') == {}
    stored = record(session)
    assert stored['not_run'] == list(contract.YAML_CHECKS)  # as the workspace check itself says it
    assert stored['packages_complete'] and stored['baseline_complete']
    del session.env['PYTHONPATH']
    assert for_the_user_only(session('Stop'), 'has no section for that name')
    # The other checks did run, and so does the package that is edited later.
    (session.root / 'src' / 'other' / 'other' / 'extra.py').write_text('import serial\n')
    tested(session.root, 'new_demo')
    output = session('Stop')
    assert output['decision'] == 'block' and 'new_demo: `' in output['reason']
    assert [line.endswith(NEW) for line in output['reason'].splitlines() if 'serial' in line] == [True]
    edit(package)
    output = session('Stop')
    line, = [line for line in output['reason'].splitlines() if 'has no section for that name' in line]
    assert output['decision'] == 'block' and not line.endswith(NEW)


def test_a_check_that_stops_running_is_only_said(session, without_yaml):  # noqa: F811
    pytest.importorskip('yaml')
    with_parameters(session.root)
    assert session('SessionStart') == {} and record(session)['not_run'] == []
    session.env['PYTHONPATH'] = without_yaml
    output = session('Stop')
    assert set(output) == {'systemMessage'} and contract.YAML_NOTE in output['systemMessage']


def test_a_skipped_check_a_lifted_exclusion_and_an_edit_at_once(session, without_yaml):  # noqa: F811
    pytest.importorskip('yaml')
    with_parameters(session.root)
    known(session.root, 'hidden')
    mine = tested(session.root, 'mine')
    committed(session.root)
    session.env.update({'PYTHONPATH': without_yaml, EXCLUDE: 'src/hidden'})
    assert session('SessionStart') == {}
    del session.env['PYTHONPATH'], session.env[EXCLUDE]
    (mine / 'mine' / 'extra.py').write_text('import serial\n')
    output = session('Stop')
    assert output['decision'] == 'block'
    assert 'src/mine/package.xml' in output['reason'] and 'mine: `' in output['reason']
    assert 'hidden' not in output['reason'] and 'src/known' not in output['reason']
    assert 'src/hidden/package.xml' in output['systemMessage'] and 'src/known/' in output['systemMessage']


def test_every_check_of_parameter_files_is_one_that_needs_pyyaml():
    source = Path(workspace_hook.__file__).with_name('workspace_checks.py').read_text(encoding='utf-8')
    body = source.split('\ndef check_parameter_files(', 1)[1].split('\ndef ', 1)[0]
    names = {node.value for node in ast.walk(ast.parse('def check_parameter_files(' + body))
             if isinstance(node, ast.Constant) and str(node.value).startswith('parameter-')}
    assert names == set(contract.YAML_CHECKS)


# --- a record made by another release --------------------------------------------------------------------------------

@pytest.mark.parametrize('version', ['1.0.0', None])
def test_what_another_release_listed_makes_no_finding_new(session, version):  # noqa: F811
    package = known(session.root)
    known(session.root, 'other')
    committed(session.root)
    assert session('SessionStart') == {}
    assert record(session)['bundle_version'] == contract.bundle_version()
    # As if this release had put a finding of the start in other words, or had only now learnt to find it.
    rewrite(session, bundle_version=version, baseline=[], **({} if version else {'left_out': None, 'not_run': None}))
    assert for_the_user_only(session('Stop'))
    edit(package)
    tested(session.root, 'new_demo')
    output = session('Stop')
    assert output['decision'] == 'block' and 'known: `' in output['reason'] and 'new_demo: `' in output['reason']
    assert 'src/known/package.xml' in output['reason'] and 'src/other' not in output['reason']
    assert NEW not in str(output)


# --- a line that moves is no new finding ----------------------------------------------------------------------------

def shifted(source):
    source.write_text('# One line more.\n' + source.read_text())


def test_a_line_that_moves_in_another_package_makes_no_old_finding_new(session):  # noqa: F811
    # The text of the finding in `user` names the line of the publisher in `talker`.
    talker = tested(session.root, 'talker', files={'talker/talk.py': NODE.replace(
        "String, 'status', 10", "String, '/speed', QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT)"
        ).replace('import rclpy\n', 'import rclpy\nfrom rclpy.qos import QoSProfile, ReliabilityPolicy\n')})
    tested(session.root, 'user', files={'user/listen.py': NODE.replace("'command'", "'/speed'")})
    committed(session.root)
    assert session('SessionStart') == {}
    shifted(talker / 'talker' / 'talk.py')
    output = session('Stop')
    assert output['decision'] == 'block' and 'talker: `' in output['reason']  # the package that was edited
    assert "'/speed'" not in output['reason'] and "topic '/speed'" in output['systemMessage']
    assert NEW not in str(output)


def test_a_second_publisher_that_does_not_match_is_a_finding_of_its_own(session):  # noqa: F811
    # The two findings lie in `user`, at one line, and differ only in the line of the publisher they name.
    talker = tested(session.root, 'talker', files={'talker/talk.py': NODE.replace(
        "String, 'status', 10", "String, '/speed', QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT)"
        ).replace('import rclpy\n', 'import rclpy\nfrom rclpy.qos import QoSProfile, ReliabilityPolicy\n')})
    tested(session.root, 'user', files={'user/listen.py': NODE.replace("'command'", "'/speed'")})
    source = talker / 'talker' / 'talk.py'
    first, = [number for number, text in enumerate(source.read_text().splitlines(), 1) if "'/speed'" in text]
    assert session('SessionStart') == {}
    assert f'talk.py:{first} ' in session('Stop')['systemMessage']  # given to the user, as an old one
    lines = source.read_text().splitlines()
    source.write_text('\n'.join(lines[:first] + [lines[first - 1].replace('self.', 'self.other_', 1)] + lines[first:]))
    output = session('Stop')
    given, = [line for line in output['reason'].splitlines() if "topic '/speed'" in line]
    assert f'talk.py:{first + 1} ' in given and given.endswith(NEW)
    shifted(source)
    assert session('Stop') == {}


def test_findings_that_differ_in_a_named_line_are_kept_together_under_the_limit():
    def named(line):
        return {'file': 'src/b/x.py', 'line': 5, 'severity': 'warning', 'check': 'c',
                'message': f'see src/a/a.py:{line}'}
    old = [{'file': f'src/b/{number}.py', 'line': 1, 'severity': 'warning', 'check': 'c', 'message': 'w'}
           for number in range(40)]
    start = {'packages': {}, 'packages_complete': True, 'shown': [],
             'baseline': contract.finding_keys(old + [named(3)])}
    kept = workspace_hook._kept(old + [named(4), named(9)], list(range(42)), start, [], contract)
    assert kept == [40, 41] + list(range(38))
    # Read again from the report, which holds only these, the second one is still the one that is new.
    left = [(old + [named(4), named(9)])[number] for number in sorted(kept)]
    new = [issue for key, issue in zip(contract.finding_keys(left), left) if key not in start['baseline']]
    assert new == [named(9)]
    start['shown'] = contract.finding_keys([named(3), named(9)])
    assert workspace_hook._kept(old + [named(4), named(9)], list(range(42)), start, [], contract) == list(range(40))


def test_a_finding_whose_lines_move_is_handed_over_once(session):  # noqa: F811
    package = make_package(session.root / 'src', name='demo')
    assert session('SessionStart') == {}
    driver = package / 'demo' / 'driver.py'
    driver.write_text(driver.read_text().replace('def on_command(self, msg)', 'def on_command(msg)'))
    output = session('Stop')
    assert output['decision'] == 'block' and 'uses self at line 14' in output['reason']
    shifted(driver)
    assert session('Stop') == {}


@pytest.mark.parametrize('first,second,same', [
    ('at line 3 of', 'at line 14 of', True), ('see src/a/b.py:3 and', 'see src/a/b.py:41 and', True),
    ('src/a/b.py:3', 'src/a/c.py:3', False), ('on port 11311', 'on port 11312', False),
    ('depth 10', 'depth 20', False), ('rate 0.5:1', 'rate 0.5:2', False)])
def test_a_key_leaves_line_numbers_out_and_nothing_else(first, second, same):
    issue = {'file': 'src/x.py', 'check': 'c', 'line': 1}
    keys = {contract.finding_key(dict(issue, message=text)) for text in (first, second)}
    assert (len(keys) == 1) is same


def test_what_a_record_of_1_13_1_says_was_given_is_not_given_again(session):  # noqa: F811
    package = known(session.root)
    assert session('SessionStart') == {}
    (package / 'known' / 'more.py').write_text('import can\n')
    assert 'serial' in session('Stop')['reason']
    rewrite(session, key_version=2, bundle_version=None, left_out=None, not_run=None)
    edit(package)
    assert session('Stop') == {}


# --- a directory to check that is not there -------------------------------------------------------------------------

def unusable(tmp_path, case):
    path = tmp_path / 'wrong'
    if case == 'file':
        path.write_text('')
    elif case == 'dangling link':
        path.symlink_to(tmp_path / 'nowhere')
    elif case == 'link loop':
        path.symlink_to(path)
    return {'relative': 'no/such/ws', 'blank': ' ', 'home': '~/no_such_ws', 'newline': str(tmp_path) + '\n',
            'long': '/' + 'x' * 5000}.get(case, str(path))


CASES = ['missing', 'file', 'dangling link', 'link loop', 'relative', 'blank', 'home', 'newline', 'long']


@pytest.mark.parametrize('case', CASES)
@pytest.mark.parametrize('script', ['skill_workspace_hook.py', 'skill_stop_hook.py'])
def test_a_directory_that_cannot_be_checked_is_named_as_it_was_written(tmp_path, script, case):
    named = unusable(tmp_path, case)
    done = subprocess.run([sys.executable, '-B', str(Path(hook.__file__).with_name(script))], cwd=tmp_path,
                          env=dict(os.environ, SKILL_WORKSPACE=named), input='{}', capture_output=True, text=True,
                          timeout=60)
    report = json.loads(done.stdout)
    note, = report['checks_skipped']
    assert done.returncode == 0 and report['status'] == 'pass' and report['issues'] == []
    assert note.startswith(repr(named[:300])) and note.endswith('so nothing was checked') and len(note) < 500
    assert contract.is_partial([note]) and 'SKILL_WORKSPACE' in note


@pytest.mark.parametrize('module', [workspace_hook, stop_hook])
def test_a_directory_that_is_closed_is_named_too(tmp_path, monkeypatch, capsys, module):
    real = os.scandir

    def closed(path='.'):
        if os.fspath(path) == str(tmp_path):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))
        return real(path)
    monkeypatch.setattr(os, 'scandir', closed)
    monkeypatch.setenv('SKILL_WORKSPACE', str(tmp_path))
    try:
        module.main()
    except SystemExit as done:
        assert done.code == 0
    note, = json.loads(capsys.readouterr().out)['checks_skipped']
    assert note.startswith(repr(str(tmp_path))) and 'Permission denied' in note


def test_an_empty_directory_and_one_named_from_here_are_checked(tmp_path):
    (tmp_path / 'ws').mkdir()
    for script in ('skill_workspace_hook.py', 'skill_stop_hook.py'):
        done = subprocess.run([sys.executable, '-B', str(Path(hook.__file__).with_name(script))], cwd=tmp_path,
                              env=dict(os.environ, SKILL_WORKSPACE='ws'), input='{}', capture_output=True, text=True,
                              timeout=60)
        assert done.returncode == 0 and json.loads(done.stdout)['checks_skipped'] == []


@pytest.mark.parametrize('case', CASES)
def test_a_start_that_checked_nothing_records_nothing_as_known(session, tmp_path, case):  # noqa: F811
    known(session.root)
    committed(session.root)
    session.env['SKILL_WORKSPACE'] = unusable(tmp_path, case)
    assert session('SessionStart') == {}
    stored = record(session)
    assert stored['packages'] == {} and not stored['packages_complete'] and not stored['baseline_complete']
    del session.env['SKILL_WORKSPACE']
    assert for_the_user_only(session('Stop'))


def test_a_directory_that_stays_wrong_is_said_once(session, tmp_path):  # noqa: F811
    package = tested(session.root, 'demo', files={'launch/x.launch.py': SYNTAX_ERROR})
    session.env['SKILL_WORKSPACE'] = str(tmp_path / 'wrong')
    assert session('SessionStart') == {}
    edit(package)
    output = session('Stop')
    assert set(output) == {'systemMessage'} and output['systemMessage'].count(str(tmp_path / 'wrong')) == 1
    assert session('Stop') == {}


def test_a_client_directory_that_is_gone_is_not_mentioned(session):  # noqa: F811
    session.root.rmdir()
    assert session('SessionStart') == {}
    assert not record(session)['packages_complete'] and session('Stop') == {}
    session.root.mkdir()
    known(session.root)
    assert for_the_user_only(session('Stop'))


# --- the report keeps, under its limit, what the adapter hands over -------------------------------------------------

def crowded(root, count=41):
    """*count* packages from elsewhere with an error each, and an own one that imports what it does not name."""
    for number in range(count):
        name = f'tp{number:02d}'
        make_package(root / 'src' / 'third_party', name=name, installed=('launch',), files={
            'launch/x.launch.py': BROKEN_LAUNCH.replace("'demo'", f"'{name}'"), 'launch/placeholder': ''})
    return tested(root, 'mine')


@pytest.mark.parametrize('lifted', [None, 'src/third_party', 'src/third_party/tp00'])
def test_what_a_lifted_exclusion_brings_takes_no_place_from_the_session(session, lifted):  # noqa: F811
    mine = crowded(session.root)
    committed(session.root)
    session.env[EXCLUDE] = lifted or ''
    assert session('SessionStart') == {}
    session.env[EXCLUDE] = ''
    (mine / 'mine' / 'extra.py').write_text('import serial\n')
    output = session('Stop')
    assert output['decision'] == 'block' and 'serial' in output['reason']
    assert 'third_party' not in output['reason'] and 'mine: `' in output['reason']


@pytest.mark.parametrize('changes,all_new', [
    ({}, True), ({'not_run': 5}, True), ({'not_run': ['parameter-name']}, False), ({'left_out': None}, False),
    ({'left_out': 5}, False), ({'left_out': {'excluded': ['src/b'], 'ignored': []}}, False),
    ({'bundle_version': '0.9.0'}, False), ({'bundle_version': None}, False)])
def test_the_limit_prefers_no_finding_that_the_adapter_does_not_call_new(changes, all_new):
    # 40 warnings of `b` that no start listed stand before the one of `a`, the package the session changed.
    issues = [{'file': f'src/b/{number}.yaml', 'line': 1, 'severity': 'warning', 'check': 'parameter-name',
               'message': 'w'} for number in range(40)]
    issues += [{'file': 'src/a/x.py', 'line': 1, 'severity': 'warning', 'check': 'c', 'message': 'w'}]
    states = [{'package': name, 'path': f'src/{name}', 'fingerprint': 'now', 'tests': None} for name in 'ab']
    start = {'packages': {'src/a': 'then', 'src/b': 'now'}, 'packages_complete': True, 'shown': [], 'not_run': [],
             'baseline': [], 'left_out': {'excluded': [], 'ignored': []}, 'bundle_version': '1.0.0', **changes}
    report = {'packages': 2, 'left_out': [], 'bundle_version': '1.0.0'}
    kept = workspace_hook._kept(issues, list(range(41)), start, states, contract, report)
    assert kept == (list(range(40)) if all_new else [40] + list(range(39)))
    changed, baseline = hook.session_changes(dict(start, whole=True), dict(report, package_state=states, issues=issues))
    assert changed == {'src/a'}
    new = [issue for issue in issues if baseline is not None and contract.finding_key(issue) not in baseline]
    assert len(new) == (41 if all_new else 1 if changes.get('not_run') else 0)


def test_the_largest_record_reaches_the_workspace_check(tmp_path):
    # In bytes, as sent: a full record beside the largest input a client can send, of two-byte characters.
    packages = {('\u65e5' * 32 + '%03d') % number: 'f' * 24 for number in range(contract.MAX_RECORDED_PACKAGES)}
    assert all(contract.record_key(path) == path for path in packages)
    wide = contract.recorded_left_out({'left_out': left_out(ignored=['\u65e5' * 1000 + str(n) for n in range(10)])})
    keys = ['%024x' % number for number in range(hook.MAX_SCOPE_SHOWN)]
    root = str(tmp_path)
    view = {'packages': packages, 'packages_complete': True, 'whole': True, 'baseline': set(keys[:40]),
            'left_out': wide, 'bundle_version': '1.0.0', 'not_run': list(contract.YAML_CHECKS), 'shown': set(keys)}
    scope = hook.session_scope(view, {'checked_root': root})
    payload = {'cwd': root, 'last': ''}
    payload['last'] = '\u00e9' * ((hook.MAX_INPUT - len(json.dumps(payload))) // 2)
    sent = json.dumps(dict(payload, **{hook.SCOPE_KEY: scope}))
    assert len(json.dumps(payload, ensure_ascii=False).encode('utf-8')) > hook.MAX_INPUT - 10
    assert len(sent.encode('utf-8')) <= workspace_hook.MAX_INPUT
    assert workspace_hook._session_scope(json.loads(sent), root, contract) == json.loads(json.dumps(scope))


@pytest.mark.skipif(os.name == 'nt', reason='a directory in use cannot be removed')
def test_a_stop_in_a_directory_that_was_removed_under_it_says_nothing(session, tmp_path):  # noqa: F811
    # A deleted worktree: the directory is gone for the client and for the hook's own process.
    gone = tmp_path / 'worktree'
    gone.mkdir()
    done = subprocess.run(
        ['sh', '-c', 'cd "$1" && rmdir "$1" && exec "$2" -B "$3" Stop', 'sh', str(gone), sys.executable,
         str(Path(hook.__file__).resolve())], env=session.env, capture_output=True, text=True, timeout=60,
        input=json.dumps({'hook_event_name': 'Stop', 'cwd': str(gone), 'session_id': 'gone'}))
    assert (done.returncode, json.loads(done.stdout)) == (0, {})
