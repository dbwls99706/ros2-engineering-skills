"""One order of actions gives one verdict, whatever Python builds the list with.

launch runs the actions of a description in order, and some of them change the launch
configuration ros_namespace for those behind them. run() follows launch and launch_ros
(Humble to Rolling): SetLaunchConfiguration replaces the value, PushRosNamespace adds to
it (launch_ros/utilities/namespace_utils.py prefix_namespace()), and a scoped group gives
it back. An error is right when two nodes get one name in every launch, a warning when
they do in some of them.
"""

import ast
import itertools
import json
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.test_launch_namespaces import IMPORTS, launch_validator, severity
from tests.test_stop_end_to_end import git, session  # noqa: F401
from tests.test_workspace_checks import make_package
from tests.test_workspace_hook import run_hook

# An action: its source, and what it does as (kind, value) or (kind, value, scoped) for a group of one action.
ACTIONS = {
    'set absolute': ("SetLaunchConfiguration('ros_namespace', '/robot')", ('set', '/robot')),
    'set relative': ("SetLaunchConfiguration('ros_namespace', 'robot')", ('set', 'robot')),
    'set another': ("SetLaunchConfiguration('other', '/robot')", ('none', '')),
    'unset': ("UnsetLaunchConfiguration('ros_namespace')", ('set', None)),
    'reset': ('ResetLaunchConfigurations()', ('set', None)),
    'push relative': ("PushRosNamespace('robot')", ('push', 'robot')),
    'push absolute': ("PushRosNamespace('/robot')", ('push', '/robot')),
    'set in a scoped group': (
        "GroupAction([SetLaunchConfiguration('ros_namespace', '/robot')])", ('set', '/robot', True)),
    'set in an unscoped group': (
        "GroupAction([SetLaunchConfiguration('ros_namespace', '/robot')], scoped=False)", ('set', '/robot', False)),
    'push in a scoped group': ("GroupAction([PushRosNamespace('robot')], scoped=True)", ('push', 'robot', True)),
    'push in an unscoped group': ("GroupAction([PushRosNamespace('robot')], scoped=False)", ('push', 'robot', False)),
    'set, always': ("SetLaunchConfiguration('ros_namespace', '/robot', condition=IfCondition('true'))",
                    ('set', '/robot')),
    'set, never': ("SetLaunchConfiguration('ros_namespace', '/robot', condition=IfCondition('false'))", ('none', '')),
    'set, maybe': ("SetLaunchConfiguration('ros_namespace', '/robot', condition=IfCondition(LaunchConfiguration('m')))",
                   ('maybe', '/robot')),
}


def launch_file(text):
    """*text* below the imports that it needs; a class that is only imported can already make a file unclear."""
    used = [(module, [name for name in names.split() if re.search(rf'\b{name}\b', text)])
            for module, names in IMPORTS.items()]
    return ''.join(f"from {module} import {', '.join(names)}\n" for module, names in used if names) + '\n\n' + text


def node(namespace, kind='Node'):
    more = f", namespace='{namespace}'" if namespace else ''
    more += ', composable_node_descriptions=[]' if kind == 'ComposableNodeContainer' else ''
    return f"{kind}(package='demo', executable='driver', output='screen', name='foo'{more})"


def prefixed(base, namespace):
    if not namespace:
        return base
    return namespace if namespace.startswith('/') or base is None else base.rstrip('/') + '/' + namespace


def run(steps):
    """The severity that is right for *steps*: ('node', namespace) and what ACTIONS says."""
    verdicts = []
    for chosen in (True, False):
        current, names = None, []
        for kind, value, *scoped in steps:
            if kind == 'node':
                names.append('/' + (prefixed(current, value) or '').strip('/'))
            elif scoped != [True] and (kind == 'set' or kind == 'maybe' and chosen):
                current = value
            elif scoped != [True] and kind == 'push':
                current = prefixed(current, value)
        verdicts.append(len(set(names)) < len(names))
    return 'error' if all(verdicts) else 'warning' if any(verdicts) else None


def body(*lines):
    return 'def generate_launch_description():\n' + ''.join(f'    {line}\n' for line in lines)


def held(items):
    return [f'action{index} = {item}' for index, item in enumerate(items)], [
        f'action{index}' for index in range(len(items))]


def ways(items):
    """{name: the entry point} that gives launch *items* in this order."""
    first, rest = items[0], items[1:]
    bound, names = held(items)
    end, listed = 'return LaunchDescription(actions)', ', '.join
    return {
        'a list literal': body(f'return LaunchDescription([{listed(items)}])'),
        'append to an empty list': body('actions = []', *(f'actions.append({one})' for one in items), end),
        'append to a list with one': body(f'actions = [{first}]', *(f'actions.append({one})' for one in rest), end),
        'extend': body(f'actions = [{first}]', f'actions.extend([{listed(rest)}])', end),
        '+=': body(f'actions = [{first}]', *(f'actions += [{one}]' for one in rest), end),
        'a sum': body(f'actions = [{first}]', f'actions = actions + [{listed(rest)}]', end),
        'insert': body('actions = []', *(f'actions.insert(0, {one})' for one in reversed(items)), end),
        'variables in a literal': body(*bound, f'return LaunchDescription([{listed(names)}])'),
        'variables that are appended': body(*bound, 'actions = []', *(f'actions.append({one})' for one in names), end),
        'add_action': body('ld = LaunchDescription()', *(f'ld.add_action({one})' for one in items), 'return ld'),
        'add_action to one with a list': body(
            f'ld = LaunchDescription([{first}])', *(f'ld.add_action({one})' for one in rest), 'return ld'),
        'variables in add_action': body(
            *bound, 'ld = LaunchDescription()', *(f'ld.add_action({one})' for one in names), 'return ld'),
        'a description of an appended list': body(
            f'actions = [{first}]', *(f'actions.append({one})' for one in rest), 'ld = LaunchDescription(actions)',
            'return ld'),
        'an OpaqueFunction that appends': 'def setup(context):\n' + ''.join(f'    {line}\n' for line in (
            f'actions = [{first}]', *(f'actions.append({one})' for one in rest), 'return actions')) + '\n\n' + body(
                'return LaunchDescription([OpaqueFunction(function=setup)])'),
    }


NODES = [('', ''), ('/robot', ''), ('robot', ''), ('/robot', '/robot'), ('', 'arm'), ('/robot/arm', 'arm')]


@pytest.mark.parametrize('first, second', NODES)
@pytest.mark.parametrize('action', ACTIONS)
def test_every_way_to_build_the_list_gives_the_verdict_of_the_run(tmp_path, action, first, second):
    source, effect = ACTIONS[action]
    right = run([('node', first), effect, ('node', second)])
    found = {way: severity(tmp_path, launch_file(text))
             for way, text in ways([node(first), source, node(second)]).items()}
    assert found == dict.fromkeys(found, right)


@pytest.mark.parametrize('one, two', list(itertools.permutations(
    ['set absolute', 'set relative', 'unset', 'reset', 'push relative', 'push absolute', 'push in a scoped group'], 2)))
def test_two_changes_act_in_their_order(tmp_path, one, two):
    """A push adds to what is set before it, and a set replaces what was pushed."""
    (source, effect), (other, later) = ACTIONS[one], ACTIONS[two]
    for first in ('/robot', '/robot/robot', ''):
        right = run([('node', first), effect, later, ('node', '')])
        found = {way: severity(tmp_path, launch_file(text))
                 for way, text in ways([node(first), source, other, node('')]).items()}
        assert found == dict.fromkeys(found, right), first


@pytest.mark.parametrize('kinds', [('ComposableNodeContainer', 'Node'), ('Node', 'ComposableNodeContainer')])
@pytest.mark.parametrize('first, right', [('', None), ('/robot', 'error')])
def test_containers_are_nodes(tmp_path, kinds, first, right):
    items = [node(first, kinds[0]), ACTIONS['set absolute'][0], node('', kinds[1])]
    assert {severity(tmp_path, launch_file(text)) for text in ways(items).values()} == {right}


SET = ACTIONS['set absolute'][0]
# What a list gets here depends on a run or on code that the check does not follow: never an error for a file that may
# be right, and a warning for one that may not be.
OPEN = {
    'a setting in a branch': ['actions = [{first}]', 'if FLAG:', f'    actions.append({SET})',
                              'actions.append({second})', 'return LaunchDescription(actions)'],
    'a setting in a loop': ['actions = [{first}]', "for robot in ['/robot']:",
                            "    actions.append(SetLaunchConfiguration('ros_namespace', robot))",
                            'actions.append({second})', 'return LaunchDescription(actions)'],
    'a setting in a try': ['actions = [{first}]', 'try:', f'    actions.append({SET})', 'except ValueError:',
                           '    pass', 'actions.append({second})', 'return LaunchDescription(actions)'],
    'a list that is handed on': ['actions = [{first}]', f'actions.append({SET})', 'actions.append({second})',
                                 'print(actions)', 'return LaunchDescription(actions)'],
    'a function that fills it': ['ld = LaunchDescription([{first}])', 'fill(ld)', 'ld.add_action({second})',
                                 'return ld'],
}


# The last use does not take the list as it is. Each description has two different names.
TAKEN = {
    'reversed': 'list(reversed(actions))', 'backwards': 'actions[::-1]', 'without the last': 'actions[:2]',
    'without the first': 'actions[1:]', 'filtered': 'list(filter(keep, actions))', 'by a function': 'pick(actions)',
    'by a comprehension': '[one for one in actions if keep(one)]', 'sorted': 'sorted(actions, key=str)'}


@pytest.mark.parametrize('add', ['append', 'plus', 'insert'])
@pytest.mark.parametrize('effect', [SET, "PushRosNamespace('/robot')"])
@pytest.mark.parametrize('how', TAKEN)
def test_a_list_that_is_not_taken_as_it_is_gives_no_error(tmp_path, how, effect, add):
    adds = {'append': 'actions.append({0})', 'plus': 'actions = actions + [{0}]', 'insert': 'actions.insert(9, {0})'}
    text = body(f"actions = [{node('/robot')}]", *(adds[add].format(one) for one in (effect, node(''))),
                f'return LaunchDescription({TAKEN[how]})')
    helpers = 'def keep(one):\n    return one.condition is None\n\n\ndef pick(actions):\n    return actions[:2]\n\n\n'
    assert severity(tmp_path, launch_file(helpers + text)) != 'error'


@pytest.mark.parametrize('add', ["actions.append({})", "actions += [{}]", "actions.extend([{}])",
                                 "actions = actions + [{}]", "actions.insert(2, {})"])
@pytest.mark.parametrize('second, right', [('robot', None), ('/robot', 'error')])
def test_a_list_that_starts_with_a_push(tmp_path, add, second, right):
    text = body(f"actions = [PushRosNamespace('robot'), {node('')}]", add.format(node(second)),
                'return LaunchDescription(actions)')
    assert severity(tmp_path, launch_file(text)) == right


def test_a_list_without_a_push_that_goes_into_one_with_a_push(tmp_path):
    text = body(f"actions = [PushRosNamespace('a'), {node('')}]", f"more = [{node('b')}]",
                f"actions += [{node('b')}]", 'actions.extend(more)', 'return LaunchDescription(actions)')
    assert severity(tmp_path, launch_file(text)) == 'error'


@pytest.mark.parametrize('add', ['actions.insert(0, front)', 'actions = actions + [front]'])
def test_an_import_alone_changes_nothing(tmp_path, add):
    text = body(f"front = {node('/robot')}", f"actions = [{node('/robot')}]", add, 'return LaunchDescription(actions)')
    for more in ('', 'from launch_ros.actions import PushRosNamespace\n'):
        assert severity(tmp_path, more + launch_file(text)) == 'error'


@pytest.mark.parametrize('lines, count', [
    (['ld = LaunchDescription()', "ld.add_action(GroupAction([PushRosNamespace('a'), NODE]))", 'return ld'], 1),
    (['actions = [NODE]', "actions.insert(0, PushRosNamespace('a'))", 'return LaunchDescription(actions)'], 2)])
def test_a_file_is_parsed_again_only_for_a_list_that_needs_it(tmp_path, monkeypatch, lines, count):
    text = launch_file(body(*lines).replace('NODE', node('')))
    parsed, parse = [], ast.parse
    monkeypatch.setattr(launch_validator.ast, 'parse', lambda source, *args, **more: (
        parsed.append(source), parse(source, *args, **more))[1])
    assert severity(tmp_path, text) is None
    assert parsed.count(text) == count


@pytest.mark.no_cover
def test_lists_that_hold_the_list_before_take_no_noticeable_time(tmp_path):
    lines = [f'l0 = [{SET}]']
    for index in range(1000):
        other = node('').replace('driver', f'driver{index}')
        lines += [f'l{index + 1} = [{other}]', f'l{index + 1}.extend(l{index})']
    path = tmp_path / 'demo.launch.py'
    path.write_text(launch_file(body(*lines, 'return LaunchDescription(l1000)')))
    started = time.process_time()
    launch_validator.validate_file(str(path))
    assert time.process_time() - started < 5


@pytest.mark.parametrize('first', ['', '/robot'])
@pytest.mark.parametrize('shape', OPEN)
def test_a_list_that_is_not_followed_is_at_most_a_warning(tmp_path, shape, first):
    text = body(*OPEN[shape]).replace('{first}', node(first)).replace('{second}', node(''))
    text = f'FLAG = True\n\n\ndef fill(ld):\n    ld.add_action({SET})\n\n\n' + text
    assert severity(tmp_path, launch_file(text)) == 'warning'


def test_a_node_apart_from_every_setting_gets_no_warning(tmp_path):
    lines = ['actions = [{first}]', 'if FLAG:', f'    actions.append({SET})', 'actions.append({second})',
             'return LaunchDescription(actions)']
    text = body(*lines).replace('{first}', node('/other')).replace('{second}', node(''))
    assert severity(tmp_path, launch_file('FLAG = True\n\n\n' + text)) is None


CHANGED = {  # the list is not the literal it looks like
    'reversed': ['actions = [{first}]', f'actions.append({SET})', 'actions.append({second})', 'actions.reverse()',
                 'return LaunchDescription(actions)'],
    'bound again': ['actions = [{first}]', f'actions.append({SET})', 'actions = [{first}]',
                    'actions.append({second})', 'return LaunchDescription(actions)'],
}


@pytest.mark.parametrize('shape', CHANGED)
def test_a_list_that_changes_otherwise_is_not_taken_for_a_literal(tmp_path, shape):
    text = launch_file(body(*CHANGED[shape]).replace('{first}', node('')).replace('{second}', node('')))
    assert severity(tmp_path, text) in ('warning', 'error' if shape == 'bound again' else 'warning')


def test_exit_codes_of_the_command(tmp_path):
    script = str(Path(__file__).resolve().parent.parent / 'scripts' / 'launch_validator.py')
    for first, code in (('', 0), ('/robot', 1)):
        for text in ways([node(first), SET, node('')]).values():
            path = tmp_path / 'demo.launch.py'
            path.write_text(launch_file(text))
            assert subprocess.run([sys.executable, script, str(path)], capture_output=True).returncode == code


def appended(first, name='append to a list with one'):
    return launch_file(ways([node(first), SET, node('')])[name])


@pytest.mark.parametrize('first, status', [('', 'pass'), ('/robot', 'fail')])
def test_the_workspace_report(tmp_path, first, status):
    make_package(tmp_path / 'src', installed=('launch',), files={'launch/two.launch.py': appended(first)})
    report, _ = run_hook({'cwd': str(tmp_path)})
    assert report['status'] == status, json.dumps(report)


def test_a_session_that_adds_a_correct_file_may_stop(session):  # noqa: F811
    package = make_package(session.root / 'src', installed=('launch',), files={'launch/placeholder': ''})
    git(session.root, 'init', '-q')
    assert session('SessionStart') == {}
    path = package / 'launch' / 'two.launch.py'
    for way in ('append to a list with one', 'add_action', 'extend'):
        path.write_text(appended('', way))
        given = session('Stop')
        assert 'Duplicate node name' not in json.dumps(given), way
    path.write_text(appended('/robot'))  # a real duplicate is handed over
    given = session('Stop')
    assert given['decision'] == 'block' and "Duplicate node name 'foo'" in given['reason']
