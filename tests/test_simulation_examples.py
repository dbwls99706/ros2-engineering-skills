"""Gazebo and sim-to-real examples of simulation.md, taken out of the document and run or parsed.

Gazebo itself is not started here: subprocess.run is replaced where a block calls it, and the
topics, systems and options of the released versions come from tests/fixtures/upstream_gazebo.json.
"""
import json
import random
import re
import shlex
import subprocess
import xml.etree.ElementTree as ET

import pytest

from tests.doc_fences import REFERENCES, ROOT, fences

GAZEBO = json.loads((ROOT / 'tests/fixtures/upstream_gazebo.json').read_text(encoding='utf-8'))


def _block(marker, lang='python'):
    found = [f for f in fences(lang, ['simulation.md']) if marker in f.code]
    assert len(found) == 1, 'expected one %s block containing %r, found %d' % (lang, marker, len(found))
    return found[0]


def _run_block(marker):
    block, names = _block(marker), {}
    exec(compile(block.code, block.where, 'exec'), names)  # noqa: S102 - trusted repository example
    return names


def _elements(tag):
    """Every element with this name in the XML blocks. A '...' of the document is text for the parser."""
    return [(f.where, element) for f in fences('xml', ['simulation.md'])
            for element in _parsed(f.code).iter(tag)]


def _parsed(code):
    try:
        return ET.fromstring('<fragment>%s</fragment>' % code)
    except ET.ParseError:
        return ET.Element('fragment')  # xacro and URDF fragments with an undeclared prefix


def test_gazebo_fixture_sources_are_registered():
    registry = json.loads((ROOT / 'docs/sources.json').read_text(encoding='utf-8'))
    assert sorted(set(GAZEBO['sources']) - {entry['id'] for entry in registry['sources']}) == []


# actuator model --------------------------------------------------------------

def _actuator(**options):
    values = dict(deadband_rad=0.0, backlash_rad=0.0, vel_limit=1000.0)
    values.update(options)
    return _run_block('class ActuatorModel')['ActuatorModel'](**values)


@pytest.mark.parametrize('steps', [0, 1, 2, 3, 7])
def test_the_actuator_delays_by_exactly_the_given_steps(steps):
    model = _run_block('class ActuatorModel')['ActuatorModel']
    impulse, step = model(delay_steps=steps, vel_limit=1000.0), model(delay_steps=steps, vel_limit=1000.0)
    assert [impulse.apply(1.0 if i == 0 else 0.0) > 0.5 for i in range(10)] == [i == steps for i in range(10)]
    assert [step.apply(1.0) > 0.5 for _ in range(10)] == [i >= steps for i in range(10)]


def test_the_actuator_refuses_a_negative_delay_and_an_invalid_step():
    with pytest.raises(ValueError):
        _actuator(delay_steps=-1)
    for dt in (0.0, -0.01, float('nan'), float('inf')):
        with pytest.raises(ValueError):
            _actuator().apply(1.0, dt=dt)


@pytest.mark.parametrize('option', [
    {'vel_limit': 0.0}, {'vel_limit': -1.0}, {'backlash_rad': -0.1}, {'deadband_rad': -0.1}])
def test_the_actuator_refuses_limits_without_a_meaning(option):
    with pytest.raises(ValueError):
        _actuator(**option)


def test_the_actuator_rests_at_its_start_and_passes_commands_without_limits():
    model = _run_block('class ActuatorModel')['ActuatorModel']
    assert [model(initial_pos=1.0).apply(1.0) for _ in range(5)] == [1.0] * 5
    resting = model(delay_steps=3, initial_pos=1.0)
    assert [resting.apply(0.0) for _ in range(3)] == [1.0] * 3  # the old position until the delay is over
    ideal = _actuator(delay_steps=0)
    assert [ideal.apply(cmd) for cmd in (0.001, 0.3, -0.2, 0.0)] == [0.001, 0.3, -0.2, 0.0]


def test_the_actuator_limits_are_positions_and_speeds():
    deadband = _actuator(delay_steps=0, deadband_rad=0.01)
    assert deadband.apply(0.009) == 0.0
    assert deadband.apply(0.02) == 0.02
    slow = _actuator(delay_steps=0, vel_limit=2.0)
    assert [round(slow.apply(1.0, dt=0.01), 9) for _ in range(3)] == [0.02, 0.04, 0.06]
    geared = _actuator(delay_steps=0, backlash_rad=0.1)
    assert geared.apply(1.0) == pytest.approx(0.95)
    assert geared.apply(0.92) == pytest.approx(0.95)  # reversal inside the play: the load rests
    assert geared.apply(0.5) == pytest.approx(0.55)


# randomized physics ----------------------------------------------------------

WORLD = '''<sdf version="1.9"><world name="w"><gravity>0 0 -9.8</gravity><model name="m">
<link name="l"><inertial><mass>2.0</mass><inertia><ixx>0.4</ixx><iyy>0.5</iyy><izz>0.6</izz></inertia></inertial>
<collision name="with"><surface><friction><ode><mu>1.0</mu><mu2>1.0</mu2></ode></friction></surface></collision>
<collision name="without"/></link>
<joint name="j" type="revolute"><axis><xyz>0 0 1</xyz></axis></joint></model>
<include><uri>model://ball</uri><pose>0 0 1 0 0 0</pose></include></world></sdf>'''


class _Gazebo:
    """Stands in for the subprocess module and keeps each world that gz sim is given.

    Every other gz command fails, as gz sdf --check does for a world with an <include> that gz sim loads.
    """

    CalledProcessError = subprocess.CalledProcessError
    PIPE, STDOUT, DEVNULL = subprocess.PIPE, subprocess.STDOUT, subprocess.DEVNULL

    def __init__(self, output='', returncode=0, missing=False):
        self.output, self.returncode, self.missing, self.calls = output, returncode, missing, []

    def run(self, command, check=False, stdout=None, stderr=None, capture_output=False, text=False):
        if self.missing:
            raise FileNotFoundError(command[0])
        code, output = self.returncode, self.output
        if command[:2] == ['gz', 'sim']:
            world = next(word for word in command if word.endswith('.sdf'))
            self.calls.append((command, ET.parse(world).getroot()))
        else:
            code, output = 255, 'Error Code 14: Msg: Unable to find uri[model://ball]\n'
        if check and code:
            raise subprocess.CalledProcessError(code, command)
        # The simulator writes its errors to stderr: only a caller that reads it can see them.
        merged = stdout == self.PIPE and stderr == self.STDOUT
        return subprocess.CompletedProcess(command, code, stdout=output if merged else None,
                                           stderr=output if capture_output or stderr == self.PIPE else None)


def _launch(tmp_path, gazebo, extra=None):
    names = _run_block('def launch_with_randomized_physics')
    names['subprocess'] = gazebo
    params = _run_block('def randomize_physics')['randomize_physics'](random.Random(1))
    params.update(extra or {})
    base = tmp_path / 'world.sdf'
    base.write_text(WORLD, encoding='utf-8')
    try:
        names['launch_with_randomized_physics'](str(base), params, 200, 7)
    finally:
        assert [path.name for path in tmp_path.iterdir()] == ['world.sdf'], 'a temporary world is left over'
        assert base.read_text(encoding='utf-8') == WORLD
    return params


def test_every_randomized_value_reaches_the_simulated_world(tmp_path):
    gazebo = _Gazebo()
    params = _launch(tmp_path, gazebo)
    command, world = gazebo.calls[-1]
    assert command[:2] == ['gz', 'sim']

    def values(path):
        return [float(element.text) for element in world.findall('.//' + path)]
    scale = params['mass_scale']
    assert values('mass') == pytest.approx([2.0 * scale])
    assert values('ixx') + values('iyy') + values('izz') == pytest.approx([0.4 * scale, 0.5 * scale, 0.6 * scale])
    assert values('mu') == values('mu2') == pytest.approx([params['friction']] * 2)
    assert values('axis/dynamics/damping') == pytest.approx([params['damping']])
    assert [float(v) for v in world.find('.//gravity').text.split()] == pytest.approx([0, 0, params['gravity_z']])
    assert [(child.tag, child.text) for child in world.find('.//include')] == [
        ('uri', 'model://ball'), ('pose', '0 0 1 0 0 0')]


def test_the_randomized_run_ends_and_names_its_seed(tmp_path):
    gazebo = _Gazebo()
    _launch(tmp_path, gazebo)
    command = gazebo.calls[-1][0]
    assert '-r' in command
    assert command[command.index('--iterations') + 1] == '200'
    assert command[command.index('--seed') + 1] == '7'


@pytest.mark.parametrize('gazebo,error', [
    (_Gazebo(returncode=1), (RuntimeError, subprocess.CalledProcessError)),
    # The released simulators exit with 0 for a world that they cannot load
    (_Gazebo(output='Error Code 14: Msg: Unable to find uri[model://gone]\n'), RuntimeError),
    (_Gazebo(missing=True), FileNotFoundError)], ids=['simulation fails', 'world does not load', 'no gz'])
def test_a_failed_run_reaches_the_caller_and_leaves_no_file(gazebo, error, tmp_path):
    with pytest.raises(error):
        _launch(tmp_path, gazebo)


def test_a_value_that_nothing_applies_is_an_error(tmp_path):
    gazebo = _Gazebo()
    with pytest.raises(ValueError, match='wind'):
        _launch(tmp_path, gazebo, {'wind': 1.0})
    assert gazebo.calls == []


# SDF, topics and options -----------------------------------------------------

def test_sensor_blocks_follow_the_sdf_schema():
    sensors = _elements('sensor')
    assert len(sensors) >= 7
    for where, sensor in sensors:
        assert set(sensor.attrib) == {'name', 'type'}, where
        assert float(sensor.findtext('update_rate')) > 0, where
    assert [where for where, noise in _elements('noise') if noise.find('seed') is not None] == []


def _published(sensor):
    topic = '/' + sensor.findtext('topic')
    names = {'topic': topic, 'folder': topic.rsplit('/', 1)[0]}
    return {name.format(**names): kind for name, kind in GAZEBO['sensors'][sensor.get('type')]['topics'].items()}


def test_every_bridge_entry_of_a_sensor_section_has_a_publisher():
    text = (REFERENCES / 'simulation.md').read_text(encoding='utf-8')
    section = text[text.index('## 5. Gazebo sensor plugins'):text.index('## 6. ')]
    checked = 0
    for part in section.split('\n### ')[1:]:
        sensor, = _parsed(re.search(r'```xml\n(.*?)```', part, re.S).group(1)).iter('sensor')
        entries = re.findall(r'(/[\w/]+)@sensor_msgs/msg/\w+\[(gz\.msgs\.\w+)', part)
        assert entries, part.splitlines()[0]
        for topic, kind in entries:
            assert _published(sensor).get(topic) == kind, '%s: nothing publishes %s' % (sensor.get('type'), topic)
            checked += 1
    assert checked >= 7


def test_the_two_depth_sensors_publish_on_different_topics():
    def sensor(kind):
        return ET.fromstring('<sensor name="s" type="%s"><topic>depth_camera</topic></sensor>' % kind)
    assert _published(sensor('rgbd_camera'))['/depth_camera/depth_image'] == 'gz.msgs.Image'
    assert '/depth_camera/depth_image' not in _published(sensor('depth_camera'))
    assert _published(sensor('depth_camera'))['/camera_info'] == 'gz.msgs.CameraInfo'


def test_the_text_on_systems_covers_every_version_and_the_table_names_them():
    text = (REFERENCES / 'simulation.md').read_text(encoding='utf-8')
    intro = ' '.join(re.search(r'\n## 5\. .*?```', text, re.S).group().split())
    assert 'only to a world without' not in intro  # true for Fortress and Harmonic, not for Ionic and Jetty
    assert 'Fortress and Harmonic' in intro and 'Ionic and Jetty' in intro
    assert '<spherical_coordinates>' in _block('gz::sim::systems::NavSat', 'xml').code
    row, = re.findall(r'^\| No sensor data in ROS 2 \|.*', text, re.M)
    assert 'system' in row and 'gz topic -l' in row


def test_the_listed_systems_serve_every_documented_sensor():
    listed = {plugin.get('name').rsplit('::', 1)[1]: plugin.get('filename')
              for plugin in _parsed(_block('gz::sim::systems::Sensors', 'xml').code).iter('plugin')}
    needed = {GAZEBO['sensors'][sensor.get('type')]['system'] for _, sensor in _elements('sensor')}
    assert listed == {name: GAZEBO['systems'][name] for name in needed | set(GAZEBO['default_systems'])}


def test_simulator_commands_use_options_of_their_version():
    commands = [shlex.split(line, comments=True) for f in fences('bash', ['simulation.md'])
                for line in f.code.splitlines() if line.startswith(('gz sim ', 'ign gazebo '))]
    limited = set()
    for command in commands:
        tool = ' '.join(command[:2])
        given = {word for word in command if word.startswith('-')}
        assert given <= set(GAZEBO['options'][tool]), command
        if '--iterations' in given:
            assert '-r' in given, command  # without it the world waits, paused
            limited.add(tool)
    assert limited == set(GAZEBO['options'])


def test_the_text_agrees_with_the_options_and_with_the_physics_element():
    text = (REFERENCES / 'simulation.md').read_text(encoding='utf-8')
    assert re.findall(r'(?i)[^.\n]*(?:no|without an?|not have an?) `?--iterations[^.\n]*', text) == []
    assert '--headless-rendering' in text
    physics = _block('name="fixed_step"', 'xml').code
    assert 'no random seed and no number of threads' in physics
    # gz sdf refuses worlds that gz sim loads and accepts some that it does not: no block may use it as a gate
    assert [f.where for lang in ('bash', 'python', 'yaml') for f in fences(lang, ['simulation.md'])
            if re.search(r'sdf\W+--check', f.code)] == []
