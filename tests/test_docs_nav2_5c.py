"""Nav2 reference blocks (collision monitor, DWB, multi-robot launch, map_server) run through
models of the tag-pinned Nav2 sources (tests/fixtures/upstream_5c.json)."""

import ast
import re
import shlex

import pytest
import yaml

from tests import stubs_5c
from tests.doc_fences import fences, join_continuations

FACTS = stubs_5c.FIXTURE
NAV = 'navigation.md'
NAV2_DISTROS = ('humble', 'jazzy', 'kilted', 'lyrical')
_ORDER = ('humble', 'jazzy', 'kilted', 'lyrical', 'rolling')


def _label_distros(code):
    """Distros a block applies to, from its first comment line; unlabelled blocks apply to all."""
    first = code.lstrip().splitlines()[0].lower()
    if not first.startswith('#'):
        return set(NAV2_DISTROS)
    if 'and later' in first:
        start = next(d for d in _ORDER if d in first)
        return set(NAV2_DISTROS[NAV2_DISTROS.index(start):])
    return {d for d in NAV2_DISTROS if d in first} or set(NAV2_DISTROS)


def _collision_blocks():
    found = []
    for block in fences('yaml', [NAV]):
        data = yaml.safe_load(block.code)
        if isinstance(data, dict) and 'collision_monitor' in data:
            found.append((block, _label_distros(block.code), data['collision_monitor']['ros__parameters']))
    assert found, 'no collision_monitor block'
    return found


def _block_for(distro):
    matching = [(b, p) for b, d, p in _collision_blocks() if distro in d]
    assert len(matching) == 1, '%s: %d collision_monitor blocks apply' % (distro, len(matching))
    return matching[0]


def _polygon_threshold(distro, polygon):
    """Number of points that triggers STOP/SLOWDOWN, as the distro's node computes it.

    Humble: collision_monitor_node.cpp 1.1.20 L411 `points > max_points` (polygon.cpp
    L187 `>=` is the APPROACH path). Jazzy+: polygon.cpp `>= min_points`; a declared
    max_points is deprecated and read as max_points + 1.
    """
    model = FACTS['collision_monitor'][distro]
    if model['threshold_key'] == 'max_points':
        if 'min_points' in polygon:
            raise ValueError('min_points is not a Humble parameter')
        return polygon.get('max_points', model['threshold_default']) + 1
    if 'max_points' in polygon:
        raise ValueError('max_points is deprecated on %s (read as min_points - 1)' % distro)
    return polygon.get('min_points', model['threshold_default'])


def _load_polygon(distro, polygon):
    """Configure-time checks of polygon.cpp: parameter types per distro."""
    model = FACTS['collision_monitor'][distro]
    if polygon['type'] == 'polygon':
        points = polygon['points']
        if model['points'] == 'double_array':
            if not (isinstance(points, list) and len(points) >= 6 and len(points) % 2 == 0):
                raise TypeError('points must be a flat double array on %s' % distro)
        else:
            if not isinstance(points, str):
                raise TypeError('points is a string parameter on %s (got %s)' % (distro, type(points).__name__))
            pairs = yaml.safe_load(points)
            if not (isinstance(pairs, list) and len(pairs) >= 3 and all(len(p) == 2 for p in pairs)):
                raise TypeError('points string must be [[x, y], ...]')
    return _polygon_threshold(distro, polygon)


@pytest.mark.parametrize('distro', NAV2_DISTROS)
def test_collision_monitor_block_configures_on_its_distro(distro):
    block, params = _block_for(distro)
    model = FACTS['collision_monitor'][distro]
    for name in params['polygons']:
        _load_polygon(distro, params[name])
    for source in params['observation_sources']:
        if not model['per_source_timeout']:
            assert 'source_timeout' not in params[source], (
                '%s: per-source source_timeout does not exist on %s' % (block.where, distro))
    assert params.get('cmd_vel_in_topic') == model['cmd_vel_in_default'], block.where


@pytest.mark.parametrize('distro', NAV2_DISTROS)
@pytest.mark.parametrize('inside,acts', [(3, False), (4, True)])
def test_collision_monitor_acts_at_the_same_point_count_on_every_distro(distro, inside, acts):
    _, params = _block_for(distro)
    for name in params['polygons']:
        polygon = params[name]
        if polygon['action_type'] in ('stop', 'slowdown'):
            assert (inside >= _load_polygon(distro, polygon)) is acts, (distro, name, inside)


def test_collision_monitor_model_matches_node_boundary():
    """Control for the model: Humble max_points 3 and Jazzy+ min_points 4 act from 4 points."""
    assert _polygon_threshold('humble', {'max_points': 3}) == 4
    assert _polygon_threshold('jazzy', {'min_points': 4}) == 4
    with pytest.raises(ValueError):
        _polygon_threshold('jazzy', {'max_points': 3})


def test_cmd_vel_chain_uses_one_message_type():
    """Every Jazzy+ node in the documented cmd_vel chain sets the same enable_stamped_cmd_vel."""
    values = {}
    for block in fences('yaml', [NAV]):
        data = yaml.safe_load(block.code)
        if not isinstance(data, dict):
            continue
        for node in ('controller_server', 'collision_monitor', 'velocity_smoother'):
            params = (data.get(node) or {}).get('ros__parameters') or {}
            if 'enable_stamped_cmd_vel' in params:
                values[(node, block.where)] = params['enable_stamped_cmd_vel']
    nodes = {node for node, _ in values}
    assert {'controller_server', 'collision_monitor'} <= nodes, values
    assert len(set(values.values())) == 1, values


def _dwb_block():
    found = []
    for block in fences('yaml', [NAV]):
        data = yaml.safe_load(block.code)
        if not isinstance(data, dict) or 'controller_server' not in data:
            continue
        params = data['controller_server']['ros__parameters']
        for name in params.get('controller_plugins', []):
            if params.get(name, {}).get('plugin') == 'dwb_core::DWBLocalPlanner':
                found.append((block, params[name]))
    assert len(found) == 1, found
    return found[0]


def _configure_dwb(plugin, distro):
    """dwb_local_planner.cpp loadCritics(): throw without critics (Lyrical: nav2_ros_common
    declare_or_get_parameter throws first), resolve <Name>Critic in dwb_critics."""
    dwb = FACTS['dwb']
    critics = plugin.get('critics')
    if not critics:
        raise RuntimeError(dwb['missing_critics_error'][distro])
    for name in critics:
        cls = name if name.endswith('Critic') else name + 'Critic'
        if cls not in dwb['critic_classes']:
            raise RuntimeError('unknown critic ' + name)
    return critics


@pytest.mark.parametrize('distro', NAV2_DISTROS)
def test_dwb_block_configures(distro):
    block, plugin = _dwb_block()
    critics = _configure_dwb(plugin, distro)
    assert critics == FACTS['dwb']['reference_critics'], block.where


@pytest.mark.parametrize('distro', NAV2_DISTROS)
def test_dwb_model_rejects_a_block_without_critics(distro):
    with pytest.raises(RuntimeError, match=re.escape(FACTS['dwb']['missing_critics_error'][distro])):
        _configure_dwb({'plugin': 'dwb_core::DWBLocalPlanner'}, distro)


# R23 -------------------------------------------------------------------------

def _namespace_block():
    found = [b for b in fences('python', [NAV]) if 'IncludeLaunchDescription' in b.code and 'robot_id' in b.code]
    assert len(found) == 1
    return found[0]


def _call_name(node):
    func = node.func
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, 'id', None)


def _registered(tree):
    """GroupAction calls that reach a LaunchDescription (add_action, the list or a returned list)."""
    registered = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _call_name(node) in ('add_action', 'LaunchDescription', 'append'):
            for arg in node.args:
                for inner in ast.walk(arg):
                    if isinstance(inner, ast.Call) and _call_name(inner) == 'GroupAction':
                        registered.add(id(inner))
    return registered


def _effective_namespace(tree, distro):
    group = next(n for n in ast.walk(tree) if isinstance(n, ast.Call) and _call_name(n) == 'GroupAction')
    outer = sum(1 for n in ast.walk(group) if isinstance(n, ast.Call) and _call_name(n) in
                ('PushRosNamespace', 'PushROSNamespace'))
    target = next(c.value for c in ast.walk(tree) if isinstance(c, ast.Constant)
                  and isinstance(c.value, str) and c.value.endswith('_launch.py'))
    include = next(n for n in ast.walk(group)
                   if isinstance(n, ast.Call) and _call_name(n) == 'IncludeLaunchDescription')
    args = {}
    for kw in include.keywords:
        if kw.arg == 'launch_arguments':
            mapping = kw.value.func.value if isinstance(kw.value, ast.Call) else kw.value
            args = {k.value: (v.value if isinstance(v, ast.Constant) else ast.unparse(v))
                    for k, v in zip(mapping.keys, mapping.values) if isinstance(k, ast.Constant)}
    rule = FACTS['bringup_namespace'][target][distro]
    inner = {'push_if_use_namespace': args.get('use_namespace') == 'true', 'push_always': True,
             'node_namespace': True, 'none': False}[rule]
    levels = outer + (1 if inner and 'namespace' in args else 0)
    return target, '/' + '/'.join(['robot_1'] * levels)


def test_multi_robot_groups_are_registered():
    block = _namespace_block()
    tree = ast.parse(block.code)
    groups = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and _call_name(n) == 'GroupAction']
    assert groups and all(id(g) in _registered(tree) for g in groups), '%s: GroupAction never added' % block.where


@pytest.mark.parametrize('distro', NAV2_DISTROS)
def test_multi_robot_namespace_is_applied_once(distro):
    block = _namespace_block()
    target, namespace = _effective_namespace(ast.parse(block.code), distro)
    assert target in FACTS['bringup_namespace'], target
    assert namespace == '/robot_1', '%s on %s: %s' % (block.where, distro, namespace)


# D09 -------------------------------------------------------------------------

def _shell_words():
    for block in fences(('bash', 'sh'), [NAV]):
        for line in join_continuations(block.code).splitlines():
            if line.lstrip().startswith('#'):
                continue
            try:
                words = shlex.split(line, comments=True)
            except ValueError:
                continue
            yield block, line, words


def test_shell_blocks_do_not_rely_on_tilde_after_colon_equals():
    bad = [(b.where, w) for b, _, words in _shell_words() for w in words if re.search(r':=~', w)]
    assert bad == []


def test_map_server_example_activates_and_verifies():
    lines = [(b, line, words) for b, line, words in _shell_words()]
    starts = [i for i, (_, _, w) in enumerate(lines) if w[:4] == ['ros2', 'run', 'nav2_map_server', 'map_server']]
    assert len(starts) == 1
    after = [w for _, _, w in lines[starts[0] + 1:]]
    transitions = [w[4] for w in after if w[:3] == ['ros2', 'lifecycle', 'set'] and w[3] == '/map_server']
    assert transitions[:2] == ['configure', 'activate']
    echo = next(w for w in after if w[:3] == ['ros2', 'topic', 'echo'] and '/map' in w)
    durability = echo[echo.index('--qos-durability') + 1]
    assert durability == FACTS['map_server']['durability']
