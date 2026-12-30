"""The documented velocity chain from navigation and teleop to the driver topic.

The topics come from the YAML, remaps, policy and tables of the references. What Nav2's own
launch file connects comes from tests/fixtures/upstream_5c.json. No ROS graph is started.
"""

import ast
import re

import pytest
import yaml

from tests import stubs_5c
from tests.doc_fences import REFERENCES
from tests.doc_markdown import commands, fences, inline_code, needs, read
from tests.test_safety_reference import allowed_enclaves, safety_policy

FACTS = stubs_5c.FIXTURE['cmd_vel_chain']
DISTROS = ('humble', 'jazzy', 'kilted', 'lyrical')
DRIVER = '/cmd_vel'
SAFETY = read('safety-estop.md', REFERENCES)
NAVIGATION = read('navigation.md', REFERENCES)


def full(topic):
    return '/' + topic.lstrip('/')


def names(topics):
    return frozenset(map(full, topics))


def remapped(topics, rules):
    """The first rule that matches a name is used, and rules are not chained (rcl remap.c)."""
    return frozenset(next((full(new) for old, new in rules if full(old) == topic), topic) for topic in names(topics))


def params(text, node):
    """The parameters of a node. A later YAML block changes keys and topics of an earlier one."""
    blocks = [yaml.safe_load(code) for language, code in fences(text) if language == 'yaml']
    found = [data[node]['ros__parameters'] for data in blocks if isinstance(data, dict) and node in data]
    assert found, node
    topics = {name: source for block in found for name, source in block.get('topics', {}).items()}
    return {**{key: value for block in found for key, value in block.items()}, 'topics': topics}


def group_rules(text):
    """The SetRemap rules before nav2_launch in its group. They come before the rules of a node.

    A rule after the include or outside the group does not apply. An include that is used a second
    time runs without the rules there, so none count.
    """
    nodes = [node for language, code in fences(text) if language == 'python' for node in ast.walk(ast.parse(code))]
    uses = [node for node in nodes
            if isinstance(node, ast.Name) and node.id == 'nav2_launch' and isinstance(node.ctx, ast.Load)]
    groups = [node for node in nodes if isinstance(node, ast.Call) and getattr(node.func, 'id', '') == 'GroupAction']
    lists = [inner.elts for group in groups for inner in ast.walk(group)
             if isinstance(inner, ast.List) and uses and uses[0] in inner.elts]
    if len(uses) != 1 or not lists:
        return []
    rules = []
    for call in lists[0][:lists[0].index(uses[0])]:
        if getattr(getattr(call, 'func', None), 'id', '') == 'SetRemap':
            values = {**dict(zip(('src', 'dst'), call.args)), **{word.arg: word.value for word in call.keywords}}
            rules.append((ast.literal_eval(values['src']), ast.literal_eval(values['dst'])))
    return rules


def monitor_blocks(distro=''):
    """The parameters of the stand-alone monitor blocks whose first line names the distro."""
    return [data['collision_monitor']['ros__parameters'] for language, code in fences(NAVIGATION)
            if language == 'yaml' and distro in code.splitlines()[0].lower()
            for data in [yaml.safe_load(code)] if 'collision_monitor' in (data or {})]


def table(text, header):
    """The cells of the one table with these words in its header."""
    found = [block for block in re.findall(r'(?:^\|.*\n)+', text, re.M)
             if all(word in block.splitlines()[0] for word in header)]
    assert len(found) == 1, (header, len(found))
    return [[cell.strip() for cell in row.strip('|').split('|')] for row in found[0].splitlines()[2:]]


def declared(text):
    """{node: (reads, publishes)} of the table of the integrated chain."""
    return {node: (names(inline_code(reads)), names(inline_code(publishes)))
            for first, reads, publishes in table(text, ('Node', 'Reads', 'Publishes'))
            for node in inline_code(first)}


def nav2(distro, rules=()):
    """{node: (reads, publishes)} of Nav2's launch file, with the rules of a group around it."""
    return {node: tuple(remapped(facts[key], [*rules, *facts['remaps']]) for key in ('reads', 'publishes'))
            for node, facts in FACTS[distro].items()}


def integrated(distro, text):
    """The chain that the YAML and the remaps build. Only teleop and the gate have no file of their own."""
    mux, monitor = params(text, 'twist_mux'), params(text, 'collision_monitor')
    out = [word.partition(':=')[2] for words in commands(text) for word in words if word.startswith('cmd_vel_out:=')]
    rules = group_rules(text)
    chain = nav2(distro, rules)
    # From Jazzy on the monitor is a node of Nav2's launch file; on Humble it is started next to it.
    inside = rules if 'collision_monitor' in chain else []
    chain['collision_monitor'] = (remapped([monitor['cmd_vel_in_topic']], inside),
                                  remapped([monitor['cmd_vel_out_topic']], inside))
    if 'assisted_teleop' in params(text, 'behavior_server')['behavior_plugins']:
        chain['behavior_server'] = (names(FACTS['assisted_teleop_reads']), chain['behavior_server'][1])
    chain['twist_mux'] = (names(source['topic'] for source in mux['topics'].values()), names(out))
    return {**chain, **{node: declared(text)[node] for node in ('teleop', 'estop_gate')}}


def problems(chain, last='estop_gate', check='collision_monitor'):
    """What is wrong with the paths from the nodes that only publish to the driver topic."""
    def writers(topic):
        return {node for node, (_reads, publishes) in chain.items() if topic in publishes}

    def reaches(node, without=None):
        seen, waiting = {without}, [node]
        while waiting:
            current = waiting.pop()
            if current in seen:
                continue
            seen.add(current)
            if DRIVER in chain[current][1]:
                return True
            waiting += [other for other, (reads, _publishes) in chain.items() if reads & chain[current][1]]
        return False

    found = {f'{node} publishes {DRIVER}' for node in writers(DRIVER) - {last}}
    read = [topic for reads, _publishes in chain.values() for topic in reads]
    found |= {f'{topic} has several readers' for topic in read if read.count(topic) > 1}
    for node, (reads, _publishes) in chain.items():
        found |= {f'{node} reads {topic}, which nothing publishes' for topic in reads if not writers(topic)}
        if not reads:
            found |= {f'{node} does not reach {DRIVER}'} if not reaches(node) else set()
            found |= {f'{node} passes no {check}'} if reaches(node, without=check) else set()
    return found


@pytest.mark.parametrize('distro', DISTROS)
def test_integrated_chain_checks_every_command_and_has_one_final_publisher(distro):
    chain = integrated(distro, SAFETY)
    assert problems(chain) == set()
    table_rows = declared(SAFETY)
    assert chain == {node: table_rows[node] for node in chain}


def test_integrated_table_names_no_unknown_node():
    assert set(declared(SAFETY)) == set().union(*(integrated(distro, SAFETY) for distro in DISTROS))


def edited(old, new):
    needs(re.search(old, SAFETY), old)
    return re.sub(old, new, SAFETY)


GATE_ROW = r'(\| `estop_gate` \| )(`/\w+`)'


@pytest.mark.parametrize('distro, old, new, expected', [
    ('jazzy', GATE_ROW, r'\1\2, `/cmd_vel_teleop`', {
        'teleop passes no collision_monitor', '/cmd_vel_teleop has several readers'}),
    ('jazzy', GATE_ROW, r'\1\2, `/cmd_vel_nav`', {
        node + ' passes no collision_monitor' for node in ('controller_server', 'behavior_server', 'docking_server')}
        | {'/cmd_vel_nav has several readers'}),
    ('jazzy', r'"spin", ', '"spin", "assisted_teleop", ', {'/cmd_vel_teleop has several readers'}),
    ('humble', r'cmd_vel_out_topic: "\w+"', 'cmd_vel_out_topic: "cmd_vel"', {
        'collision_monitor publishes /cmd_vel', 'estop_gate reads {collision_monitor}, which nothing publishes'}),
    ('jazzy', r"\n +SetRemap\('cmd_vel',.*", '', {
        'docking_server publishes /cmd_vel', 'docking_server passes no collision_monitor'}),
    ('lyrical', r"\n +SetRemap\('cmd_vel',.*", '', {
        node + end for node in ('docking_server', 'following_server')
        for end in (' publishes /cmd_vel', ' passes no collision_monitor')}),
    ('humble', r"\n +SetRemap\('cmd_vel',.*", '', {
        'behavior_server publishes /cmd_vel', 'behavior_server passes no collision_monitor'}),
    ('humble', r"\n +SetRemap\('cmd_vel_smoothed',.*", '', {
        'velocity_smoother publishes /cmd_vel', 'controller_server passes no collision_monitor',
        'behavior_server passes no collision_monitor',
        'twist_mux reads {velocity_smoother}, which nothing publishes'}),
    ('humble', r'cmd_vel_in_topic: "\w+"', 'cmd_vel_in_topic: "cmd_vel_raw"', {
        'collision_monitor reads /cmd_vel_raw, which nothing publishes',
        *(node + ' does not reach /cmd_vel' for node in ('controller_server', 'behavior_server', 'teleop'))}),
])
def test_a_wrong_connection_is_found(distro, old, new, expected):
    topics = {node: min(publishes) for node, (_reads, publishes) in declared(SAFETY).items()}
    assert problems(integrated(distro, edited(old, new))) == {line.format(**topics) for line in expected}


RULES = r"(?s)(nav2 = GroupAction\(\[[^\n]*\n)(.*?)( +nav2_launch,\n)\]\)"


@pytest.mark.parametrize('new', [
    r'\1\3\2])',                                      # the include before the rules
    r'\1\2])\nld.add_action(nav2_launch)',            # outside the group
    r'\1\2\3])\nld.add_action(nav2_launch)',          # a second time outside the group
    r'\1\2    other_launch,\n])',                     # not included
])
def test_rules_apply_only_to_an_include_after_them_in_the_group(new):
    assert group_rules(edited(RULES, new)) == []
    assert 'docking_server publishes /cmd_vel' in problems(integrated('jazzy', edited(RULES, new)))


@pytest.mark.parametrize('distro', DISTROS)
@pytest.mark.parametrize('old, new', [
    (r"SetRemap\('(\w+)', '(\w+)'\)", r"SetRemap(dst='\2', src='\1')"),
    (r'GroupAction\(\[', 'GroupAction(actions=['),
    (r'\ncollision_monitor:\n', '\n```\n\nThe monitor:\n\n```yaml\ncollision_monitor:\n'),
    (r'\bcmd_vel_monitored\b', 'cmd_vel_checked'),
    (r'\bcmd_vel_selected\b', 'mux/cmd_vel'),
    (r'cmd_vel_in_topic: "(\w+)"', r'cmd_vel_in_topic: "/\1"'),
])
def test_consistent_other_names_pass(distro, old, new):
    text = edited(old, new)
    chain = integrated(distro, text)
    assert problems(chain) == set()
    assert chain.items() <= declared(text).items()


@pytest.mark.parametrize('distro, expected', [
    # The smoother and the behavior server drive the robot; the added monitor gets no input.
    ('humble', {'collision_monitor reads /cmd_vel_raw, which nothing publishes',
                'velocity_smoother publishes /cmd_vel', 'behavior_server publishes /cmd_vel',
                'controller_server passes no collision_monitor', 'behavior_server passes no collision_monitor'}),
    ('jazzy', {'docking_server publishes /cmd_vel', 'docking_server passes no collision_monitor'}),
])
def test_stand_alone_monitor_block_next_to_the_default_launch(distro, expected):
    """The limits that navigation.md states for its stand-alone blocks."""
    blocks = monitor_blocks(distro)
    assert len(blocks) == 1
    chain = nav2(distro)
    chain['collision_monitor'] = (names([blocks[0]['cmd_vel_in_topic']]), names([blocks[0]['cmd_vel_out_topic']]))
    assert problems(chain, last='collision_monitor') == expected


@pytest.mark.parametrize('distro', DISTROS)
def test_table_of_the_default_launch(distro):
    chain, stated = nav2(distro), {}
    for first, humble, later in table(NAVIGATION, ('Node', 'Humble 1.', 'Jazzy 1.')):
        cell = humble if distro == 'humble' else later
        topics = [full(topic) for topic in inline_code(cell)]
        reads = topics[:1] if ' to ' in cell else []
        for node in inline_code(first) if topics else []:
            stated[node] = (frozenset(reads), frozenset(topics[len(reads):]))
    assert set(stated) - set(chain) <= {'following_server'}
    assert {node: stated.get(node) for node in chain} == chain


def message_types(distro, text):
    """The type each stage uses: Nav2 with the documented key, the mux and the monitor with theirs."""
    if FACTS['twist_mux_use_stamped_default'][distro] is None:
        return {'Twist'}
    mux, monitor = params(text, 'twist_mux'), params(text, 'collision_monitor')
    default = stubs_5c.FIXTURE['collision_monitor'][distro]['enable_stamped_default']
    stamped = {mux.get('use_stamped', FACTS['twist_mux_use_stamped_default'][distro]),
               monitor.get('enable_stamped_cmd_vel', default)}
    return {'TwistStamped' if value else 'Twist' for value in stamped}


@pytest.mark.parametrize('distro', DISTROS)
def test_integrated_chain_uses_one_message_type(distro):
    assert len(message_types(distro, SAFETY)) == 1


def test_the_defaults_on_jazzy_do_not_match():
    unset = re.sub(r'\n +(?:use_stamped|enable_stamped_cmd_vel): .*', '', SAFETY)
    assert [len(message_types(distro, unset)) for distro in DISTROS] == [1, 2, 1, 1]


def policy_topics(policy, node, operation):
    chain = declared(SAFETY)
    topics = frozenset().union(*(part for parts in chain.values() for part in parts))
    return {topic for topic in topics if '/' + node in allowed_enclaves(policy, 'topics', operation, topic)}


@pytest.mark.parametrize('node', ['twist_mux', 'collision_monitor', 'estop_gate'])
def test_policy_grants_match_the_integrated_chain(node):
    reads, publishes = declared(SAFETY)[node]
    assert policy_topics(safety_policy(), node, 'subscribe') == reads
    assert policy_topics(safety_policy(), node, 'publish') == publishes


def test_policy_lets_only_the_chain_write_its_topics():
    """A grant to another enclave of the policy, also a wildcard, is a path around the monitor."""
    for node, (_reads, publishes) in declared(SAFETY).items():
        for topic in publishes:
            assert allowed_enclaves(safety_policy(), 'topics', 'publish', topic) <= {'/' + node}, topic


def test_policy_lets_the_monitor_read_its_sensors_and_nobody_switch_it_off():
    policy = safety_policy()
    sensors = {block[source]['topic'] for block in monitor_blocks() for source in block['observation_sources']}
    assert sensors
    for topic in sensors | {'/tf', '/tf_static'}:
        assert '/collision_monitor' in allowed_enclaves(policy, 'topics', 'subscribe', topic), topic
    assert allowed_enclaves(policy, 'services', 'request', '/collision_monitor/toggle') == set()
