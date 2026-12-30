"""The URDF, YAML, launch and command examples in references/hardware-interface.md describe one robot.

The examples are read, never executed: XML and YAML are parsed, the launch file is only parsed with ast,
and ros2 commands are compared as text. No ROS package is needed, and nothing here shows that the
examples work on ROS or on hardware. The C++ classes are compiled by tests/test_hardware_reference_examples.py.
"""
import ast
import re
import xml.etree.ElementTree as ET

import pytest
import yaml

from tests.doc_fences import ROOT, fences, strip_cpp
from tests.test_reference_examples_5d import _CM_SUB, _expand, _remapped

DOC = 'hardware-interface.md'
XACRO = 'http://www.ros.org/wiki/xacro'
JTC = 'joint_trajectory_controller/JointTrajectoryController'


def _document():
    return (ROOT / 'references' / DOC).read_text(encoding='utf-8')


def _names(parent, tag):
    return [child.get('name') for child in parent.findall(tag)]


def _launch(code):
    """(node keywords by executable, launch argument defaults, xacro arguments, is the URDF passed as str, path).

    path(node) joins the text constants of an expression, in the order of the source: package/folder/file.
    """
    tree = ast.parse(code)
    values = {target.id: node.value for node in ast.walk(tree) if isinstance(node, ast.Assign)
              for target in node.targets if isinstance(target, ast.Name)}

    def calls(name, inside=tree):
        return [n for n in ast.walk(inside) if isinstance(n, ast.Call) and getattr(n.func, 'id', '') == name]

    def path(value):
        constants = [n for n in ast.walk(values.get(getattr(value, 'id', None), value)) if isinstance(n, ast.Constant)]
        return '/'.join(str(n.value) for n in sorted(constants, key=lambda n: (n.lineno, n.col_offset)))

    nodes = {}
    for call in calls('Node'):
        keywords = {keyword.arg: keyword.value for keyword in call.keywords}
        nodes.setdefault(ast.literal_eval(keywords['executable']), []).append(keywords)
    defaults = {call.args[0].value: next(k.value.value for k in call.keywords if k.arg == 'default_value')
                for call in calls('DeclareLaunchArgument')}
    xacro, as_text = set(), False
    for keywords in nodes.get('robot_state_publisher', []):
        for table in (n for n in ast.walk(keywords.get('parameters', ast.List([]))) if isinstance(n, ast.Dict)):
            for key, value in zip(table.keys, table.values):
                if key.value == 'robot_description':
                    value = values.get(getattr(value, 'id', None), value)
                    as_text = any(k.arg == 'value_type' and getattr(k.value, 'id', '') == 'str'
                                  for call in calls('ParameterValue', value) for k in call.keywords)
                    xacro = {name for n in ast.walk(value) if isinstance(n, ast.Constant)
                             for name in re.findall(r'(\w+):=', str(n.value))}
    return nodes, defaults, xacro, as_text, path


def problems(text, folder):
    """What does not fit together in a version of the document, as short lines."""
    (folder / DOC).write_text(text, encoding='utf-8')
    code = {lang: [f.code for f in fences(lang, files=[DOC], references=folder)]
            for lang in ('cpp', 'xml', 'yaml', 'python', 'bash')}
    found = []

    def need(condition, problem):
        if not condition:
            found.append(problem)

    xml = [ET.fromstring('<file xmlns:xacro="%s">%s</file>' % (XACRO, block)) for block in code['xml']]
    components = [tag for block in xml for tag in block.iter('ros2_control')]
    exported = set(re.findall(r'PLUGINLIB_EXPORT_CLASS\(\s*([\w:]+)', '\n'.join(map(strip_cpp, code['cpp']))))
    described = {tag.get('name'): tag.get('type') for block in xml for tag in block.iter('class')}

    # The names of the plugin: C++ class, descriptor and URDF
    need(set(described.values()) <= exported, 'plugin: the descriptor names a class that is not exported')
    robot = [tag for tag in components if any(plugin.text in described for plugin in tag.iter('plugin'))]
    names = {tag.get('name') for tag in robot}
    if not robot:
        return found + ['plugin: no component uses the one in the descriptor']
    need(len(names) == 1, 'component: the URDF examples name it differently')
    component = robot[-1]
    provided = {joint.get('name'): (set(_names(joint, 'command_interface')), set(_names(joint, 'state_interface')))
                for tag in robot for joint in tag.findall('joint')}
    need(set(provided) == set(_names(component, 'joint')), 'joints: the URDF examples differ')

    # A <robot> is a whole model, so it must define the joints that it controls. A fragment is not one.
    for block in xml:
        for model in block.iter('robot'):
            controlled = {name for tag in model.iter('ros2_control') for name in _names(tag, 'joint')}
            need(controlled <= set(_names(model, 'joint')), 'model: a <robot> without the joints it controls')

    # The launch file
    launch = [block for block in code['python'] if 'ros2_control_node' in block]
    nodes, defaults, xacro, as_text, path = _launch(launch[0])
    need(len(launch) == 1 and len(nodes.get('ros2_control_node', [])) == 1, 'launch: not one ros2_control_node')
    manager = nodes['ros2_control_node'][0]
    need('robot_state_publisher' in nodes, 'launch: nothing publishes robot_description')
    need(as_text, 'launch: robot_description is not passed as text')
    need("'robot_description'" not in ast.unparse(manager['parameters']), 'launch: robot_description as a parameter')
    rules = ast.literal_eval(manager['remappings']) if 'remappings' in manager else []
    for distro, topic in _CM_SUB.items():
        for namespace in ('/', '/robot_1'):
            need(all(_remapped(topic, namespace, 'controller_manager', rules) == _remapped(
                     'robot_description', namespace, 'robot_state_publisher',
                     ast.literal_eval(keywords['remappings']) if 'remappings' in keywords else [])
                     for keywords in nodes.get('robot_state_publisher', [])),
                 'launch: robot_description does not arrive on %s in %s' % (distro, namespace))

    # Mock hardware unless the reader asks for the real plugin
    switches = {tag.get('name'): tag.get('default') for block in xml for tag in block.iter('{%s}arg' % XACRO)}
    need(xacro and xacro <= set(switches) and xacro <= set(defaults), 'mock: the switch has another name')
    need(all(switches.get(name) == defaults.get(name) == 'true' for name in xacro), 'mock: it is not the default')
    for branch, plugins in (('if', {'mock_components/GenericSystem'}), ('unless', set(described))):
        chosen = {plugin.text for tag in component.iter('{%s}%s' % (XACRO, branch))
                  if any(name in tag.get('value') for name in xacro) for plugin in tag.iter('plugin')}
        need(chosen and chosen <= plugins, 'mock: <xacro:%s> selects another plugin' % branch)

    # Controllers: launch, parameters and hardware
    spawned, inactive, spawner_files = set(), True, []
    for keywords in nodes.get('spawner', []):
        arguments = [getattr(item, 'value', None) for item in keywords['arguments'].elts]
        options = [i for i, item in enumerate(arguments) if str(item).startswith('-')]
        spawner_files += [path(keywords['arguments'].elts[i + 1]) for i in options if arguments[i] == '--param-file']
        spawned |= set(arguments[:options[0]] if options else arguments)
        inactive &= bool({'--inactive', '--load-only'} & set(arguments))
        need('--controller-manager' not in arguments or _expand(
            arguments[arguments.index('--controller-manager') + 1], '/robot_1', 'spawner')
            == '/robot_1/controller_manager', 'launch: the spawner does not follow a namespace')
    files = [yaml.safe_load(block) for block in code['yaml']]
    managers = [data['controller_manager']['ros__parameters'] for data in files if 'controller_manager' in data]
    declared = [{name for name, value in data.items() if isinstance(value, dict) and 'type' in value}
                for data in managers]
    settings = [data for data, controllers in zip(managers, declared) if controllers & spawned]
    if len(settings) != 1:
        return found + ['controllers: not one parameter file for the launch file']
    data = next(data for data in files if data.get('controller_manager', {}).get('ros__parameters') is settings[0])
    controllers = declared[managers.index(settings[0])]
    need(controllers == spawned, 'controllers: the launch file and the parameters differ')
    for controller in controllers:
        if settings[0][controller]['type'] == JTC:
            wanted = data.get(controller, {}).get('ros__parameters', {})
            need(sorted(wanted.get('joints', [])) == sorted(provided), 'joints: %s and the URDF differ' % controller)
            for commands, states in provided.values():
                need(set(wanted.get('command_interfaces', ['?'])) <= commands
                     and set(wanted.get('state_interfaces', ['?'])) <= states,
                     'interfaces: %s asks for one that the hardware does not have' % controller)

    # The first line of the parameter file names it. A manager without that file activates the hardware.
    named = re.match(r'#\s*(\S+\.yaml)\b', code['yaml'][files.index(data)])
    given = [path(item) for item in getattr(manager.get('parameters'), 'elts', [])]
    need(named and named.group(1) in given, 'parameters: ros2_control_node does not get the file')
    need(named and set(spawner_files) <= {named.group(1)}, 'parameters: the spawner gets another file')

    # A component that is not listed is activated at startup, an inactive one opens its device
    held = set(settings[0].get('hardware_components_initial_state', {}).get('unconfigured', []))
    need(names <= held <= {tag.get('name') for tag in components},
         'start: the component is not held back, so starting opens or activates it')
    need(inactive, 'start: the spawner activates controllers while the hardware is not active')

    # Commands in the text and in code blocks
    for name in re.findall(r'ros2 control set_hardware_component_state (\S+)', text):
        need({name} == names, 'command: unknown component')
    states = re.findall(r'ros2 control set_hardware_component_state \S+ (\w+)', text)
    need(states[:1] == ['inactive'] and 'active' in states, 'command: the first state to set is not inactive')
    for options in re.findall(r'ros2 control switch_controllers ([^`\n|#]+)', text):
        need({word for word in options.split() if not word.startswith('-')} <= set().union(*declared),
             'command: unknown controller')
    need(not any('set_hardware_component_state' in block for block in code['bash']),
         'command: a block to copy changes the hardware state')

    # GPIO: a component, class and controller of its own
    gpio_tag = next(tag for tag in components if tag.find('gpio') is not None)
    gpio = gpio_tag.find('gpio')
    gpio_code = next((block for block in code['cpp'] if 'class GpioHardware' in block), '')
    need(gpio_tag.find('hardware/plugin').text.replace('/', '::') in exported, 'gpio: the plugin is not the class')
    gpio_data = next((data for data in files if gpio.get('name') in str(data)), None)
    if gpio_data is None:
        return found + ['gpio: no parameters for a controller']
    controller = next(name for name in gpio_data if name != 'controller_manager')
    gpio_type = gpio_data['controller_manager']['ros__parameters'].get(controller, {}).get('type')
    need(gpio_type == 'gpio_controllers/GpioCommandController', 'gpio: another controller type')
    wanted = gpio_data[controller]['ros__parameters']
    need(wanted['gpios'] == [gpio.get('name')], 'gpio: the parameters name another gpio')
    for kind in ('state', 'command'):
        urdf = set(_names(gpio, kind + '_interface'))
        used = set(re.findall(r'get_%s_interface_handle\("([^"]+)"\)' % kind, gpio_code))
        need(used == {'%s/%s' % (gpio.get('name'), name) for name in urdf}, 'gpio: the class uses other names')
        need(set(wanted[kind + '_interfaces'].get(gpio.get('name'), {}).get('interfaces', ['?'])) <= urdf,
             'gpio: the controller asks for another interface')
    return found


def test_the_configuration_examples_fit_together(tmp_path):
    assert problems(_document(), tmp_path) == []


def _edit(text, old, new, count=1):
    assert old in text, old
    return text.replace(old, new, count) if count else text.replace(old, new)


SPAWNED = "arguments=['joint_state_broadcaster', 'arm_controller',"
FRAGMENT = '<xacro:arg name="use_mock_hardware" default="true"/>'


@pytest.mark.parametrize('old, new, count, problem', [
    ('      - joint_2\n', '      - joint_2\n      - joint_3\n', 1, 'joints: arm_controller'),
    ('      - joint_2\n', '      - joint_b\n', 1, 'joints: arm_controller'),
    ('      - joint_2\n', '', 1, 'joints: arm_controller'),
    ('    command_interfaces:\n      - position\n', '    command_interfaces:\n      - effort\n', 1, 'interfaces:'),
    ('        - MyRobotSystem\n', '        - my_robot_hardware\n', 1, 'start: the component is not held back'),
    ('    hardware_components_initial_state:\n      unconfigured:\n        - MyRobotSystem\n', '', 1,
     'start: the component is not held back'),
    ('      unconfigured:\n', '      inactive:\n', 1, 'start: the component is not held back'),
    ('parameters=[controller_params]', 'parameters=[]', 1, 'parameters: ros2_control_node does not get the file'),
    ("'config', 'controllers.yaml'", "'config', 'arm.yaml'", 1, 'parameters: ros2_control_node does not get the file'),
    ("'--param-file', controller_params", "'--param-file', 'other.yaml'", 1, 'parameters: the spawner gets another'),
    ('_component_state MyRobotSystem inactive', '_component_state MyRobotSystem active', 1, 'command: the first state'),
    ("                       '--inactive',\n", '', 1, 'start: the spawner activates'),
    (SPAWNED, "arguments=['joint_state_broadcaster', 'arm_control',", 1, 'controllers: the launch file'),
    ("executable='robot_state_publisher'", "executable='joint_state_publisher'", 1, 'launch: nothing publishes'),
    ("remappings=[('~/robot_description', 'robot_description')],", '', 1, 'launch: robot_description does not arrive'),
    ("('~/robot_description', 'robot_description')", "('~/robot_description', '/robot_description')", 1,
     'launch: robot_description does not arrive'),
    ("('~/robot_description', 'robot_description')", "('robot_description', 'urdf')", 1,
     'launch: robot_description does not arrive on jazzy'),
    ('        value_type=str)', '        value_type=None)', 1, 'launch: robot_description is not passed as text'),
    ('parameters=[controller_params]', "parameters=[{'robot_description': robot_description}, controller_params]", 1,
     'launch: robot_description as a parameter'),
    ("'--controller-manager', 'controller_manager'", "'--controller-manager', '/controller_manager'", 1,
     'launch: the spawner does not follow'),
    ("default_value='true'", "default_value='false'", 1, 'mock: it is not the default'),
    ("' use_mock_hardware:='", "' use_mock:='", 1, 'mock: the switch has another name'),
    ('<plugin>mock_components/GenericSystem</plugin>', '<plugin>my_robot_driver/MyRobotHardware</plugin>', 1,
     'mock: <xacro:if>'),
    ('_component_state MyRobotSystem inactive', '_component_state my_robot_hardware inactive', 1,
     'command: unknown component'),
    ('--deactivate arm_controller', '--deactivate arm_control', 1, 'command: unknown controller'),
    ('ros2 control list_hardware_components\nros2',
     'ros2 control set_hardware_component_state MyRobotSystem active\nros2', 1, 'command: a block to copy'),
    ('type="my_robot_driver::MyRobotHardware"', 'type="my_robot_driver::MyRobotSystem"', 1, 'plugin: the descriptor'),
    ('<class name="my_robot_driver/MyRobotHardware"', '<class name="my_robot_driver/MyRobot"', 1,
     'plugin: no component'),
    ('<ros2_control name="MyRobotSystem"', '<ros2_control name="MyRobot"', 1, 'component: the URDF examples'),
    ('<joint name="joint_1">', '<joint name="joint_a">', 1, 'joints: the URDF examples differ'),
    ("executable='spawner'", "executable='ros2_control_node'", 1, 'launch: not one ros2_control_node'),
    ('<plugin>my_robot_driver/GpioHardware</plugin>', '<plugin>my_robot_driver/GPIOHardware</plugin>', 1,
     'gpio: the plugin'),
    ('<state_interface name="limit_switch_1"/>', '<state_interface name="limit_1"/>', 1, 'gpio: the class uses'),
    ('type: gpio_controllers/GpioCommandController', 'type: gpio_controllers/GpioController', 1, 'gpio: another'),
    ('gpios: [digital_io]', 'gpios: [digital_ios]', 1, 'gpio: the parameters name'),
    ('interfaces: [led_red, led_green]', 'interfaces: [led_red, led_blue]', 1, 'gpio: the controller asks'),
])
def test_an_edit_in_one_place_is_found(tmp_path, old, new, count, problem):
    text = _edit(_document(), old, new, count)
    found = problems(text, tmp_path)
    assert any(line.startswith(problem) for line in found), found


@pytest.mark.parametrize('names', [
    {'joint_1': 'shoulder_pan', 'joint_2': 'shoulder_lift'},
    {'MyRobotSystem': 'LeftArm'},
    {'arm_controller': 'left_arm_controller'},
    {'MyRobotHardware': 'ArmDriver'},
    {'digital_io': 'io_board', 'led_red': 'lamp'},
    {'use_mock_hardware': 'mock'},
    {'A successful activation': 'An activation without an error'},
    {'controllers.yaml': 'arm.yaml'},
    {"PathJoinSubstitution([\n        FindPackageShare('my_robot_control'), 'config', 'controllers.yaml'])":
     "os.path.join(get_package_share_directory('my_robot_control'), 'config/controllers.yaml')"},
    {'        - MyRobotSystem\n': '        - MyRobotSystem\n        - GPIOSystem\n'},
])
def test_a_name_may_change_everywhere(tmp_path, names):
    text = _document()
    for old, new in names.items():
        text = _edit(text, old, new, 0)
    assert problems(text, tmp_path) == []


@pytest.mark.parametrize('joints, expected', [
    ('', ['model: a <robot> without the joints it controls']),
    ('<joint name="joint_1"/>', ['model: a <robot> without the joints it controls']),
    ('<joint name="joint_1"/><joint name="joint_2"/>', []),
])
def test_a_whole_robot_model_must_define_its_joints(tmp_path, joints, expected):
    text = _document()
    start = text.index(FRAGMENT)
    end = text.index('```', start)
    model = '<robot name="my_robot">%s%s</robot>\n' % (joints, text[start:end])
    assert problems(text[:start] + model + text[end:], tmp_path) == expected


def test_another_order_of_nodes_and_joints_is_fine(tmp_path):
    text = _edit(_document(), '      - joint_1\n      - joint_2\n', '      - joint_2\n      - joint_1\n')
    first, last = text.index('        Node(\n            package=\'robot_state'), text.index(
        '        Node(\n            package=\'controller_manager\',\n            executable=\'ros2_control_node\'')
    text = _edit(text[:first] + text[last:], '    ])\n```', text[first:last] + '    ])\n```')
    assert problems(text, tmp_path) == []
