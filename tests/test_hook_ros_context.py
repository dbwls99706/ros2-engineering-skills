"""Automatic hook advice applies only where ROS context is confirmed.

The plugin hooks run in every project a session works in. These tests pin
which evidence establishes ROS context, per file, and that the validation
functions themselves are unchanged for explicit use.
"""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from tests.test_discovery_reference import LOCALHOST_ONLY

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import skill_stop_hook as stop  # noqa: E402
import skill_validate_hook as pre  # noqa: E402

AMENT_CMAKE = ('<?xml version="1.0"?>\n<package format="3">\n  <name>robot</name>\n'
               '  <license>Apache-2.0</license>\n'
               '  <buildtool_depend>ament_cmake</buildtool_depend>\n</package>\n')
AMENT_PYTHON = ('<?xml version="1.0"?>\n<package format="3">\n  <name>robot</name>\n'
                '  <license>Apache-2.0</license>\n'
                '  <export><build_type>ament_python</build_type></export>\n</package>\n')
MANIFESTS = {
    'ament_cmake': (AMENT_CMAKE, True),
    'ament_python': (AMENT_PYTHON, True),
    'catkin': (AMENT_CMAKE.replace('ament_cmake', 'catkin'), False),
    'no build declaration': ('<package><name>x</name></package>', False),
    'other root element': ('<project><buildtool_depend>ament_cmake</buildtool_depend></project>',
                           False),
    'default namespace': (AMENT_PYTHON.replace('format="3"', 'format="3" xmlns="http://example.org/package"'), True),
    'build declaration of another namespace': (
        '<package xmlns:x="http://example.org/x"><x:build_type>ament_cmake</x:build_type></package>', False),
    'PECL': ('<package packagerversion="1.10.13" version="2.0" xmlns="http://pear.php.net/dtd/package-2.0">'
             '<name>apcu</name></package>', False),
    'not xml': ('{"name": "web"}', False),
    'empty': ('', False),
}


def _event(tool_input, cwd=None, tool='Write', env=None):
    payload = {'hook_event_name': 'PreToolUse', 'tool_name': tool, 'tool_input': tool_input}
    if cwd is not None:
        payload['cwd'] = str(cwd)
    environ = {key: value for key, value in os.environ.items() if key != 'ROS_DISTRO'}
    environ.update(env or {})
    result = subprocess.run(
        [sys.executable, '-B', str(ROOT / 'scripts/skill_validate_hook.py')],
        input=json.dumps(payload), capture_output=True, text=True, timeout=15,
        cwd=str(ROOT), env=environ)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize('name', sorted(MANIFESTS))
def test_both_hooks_agree_on_what_a_ros_package_manifest_is(tmp_path, name):
    text, expected = MANIFESTS[name]
    path = tmp_path / 'package.xml'
    path.write_text(text, encoding='utf-8')
    assert pre._is_ros_package_manifest(str(path)) is expected
    assert stop._is_ros_package_manifest(str(path)) is expected
    source = tmp_path / 'src' / 'node.py'
    assert pre._ros_package_above(str(source), str(tmp_path)) is expected
    assert stop._ros_package_above(str(source), str(tmp_path)) is expected


def test_manifest_lookup_ignores_missing_oversized_and_non_regular_files(tmp_path):
    assert not pre._is_ros_package_manifest(str(tmp_path / 'package.xml'))
    (tmp_path / 'package.xml').mkdir()
    assert not pre._is_ros_package_manifest(str(tmp_path / 'package.xml'))
    assert not stop._is_ros_package_manifest(str(tmp_path / 'package.xml'))
    big = tmp_path / 'big' / 'package.xml'
    big.parent.mkdir()
    big.write_text(AMENT_CMAKE + '<!--' + 'x' * pre._MANIFEST_MAX_BYTES + '-->', encoding='utf-8')
    assert not pre._is_ros_package_manifest(str(big))
    assert not stop._is_ros_package_manifest(str(big))


def test_manifest_walk_stops_at_the_workspace_and_at_its_depth_limit(tmp_path):
    (tmp_path / 'package.xml').write_text(AMENT_CMAKE, encoding='utf-8')
    workspace = tmp_path / 'ws'
    deep = workspace.joinpath(*['d'] * (pre._ANCESTOR_LIMIT + 1)) / 'node.py'
    for module in (pre, stop):
        # A manifest above the workspace is outside the task.
        assert not module._ros_package_above(str(workspace / 'src' / 'node.py'), str(workspace))
        # Without a usable stop directory the walk is bounded by depth.
        assert module._ros_package_above(str(workspace / 'src' / 'node.py'), '')
        assert not module._ros_package_above(str(deep), '')
        # A stop directory that is not an ancestor is ignored, not trusted.
        assert module._ros_package_above(str(workspace / 'node.py'), str(tmp_path / 'other'))


@pytest.mark.parametrize('path,content', [
    ('/srv/webapp/retry.py', 'import time\n\ndef retry():\n    global counter\n    time.sleep(2)\n'),
    ('/srv/webapp/tasks.py', 'from launch import rocket\nimport time\ntime.sleep(1)\n'),
    ('/srv/webapp/build.py', 'ament_like = 1\nfrom ament_tools import x\ntime.sleep(1)\n'),
    ('/srv/app/main.cpp', '#include <chrono>\n#include "launch/config.h"\nvoid f() { time.sleep(1); }\n'),
    ('/srv/app/legacy.cpp', '#include <sensor_msgs/Image.h>\nvoid f() { time.sleep(1); }\n'),
    ('', 'import time\ntime.sleep(1)\n'),
])
def test_sources_without_confirmed_ros_context_get_no_advice(path, content):
    report = _event({'file_path': path, 'content': content}, cwd='/srv')
    assert report['issues'] == [] and report['status'] == 'pass'


@pytest.mark.parametrize('path,content', [
    ('/w/node.py', 'import rclpy\ntime.sleep(1)\n'),
    ('/w/node.py', 'from rclpy.node import Node\ntime.sleep(1)\n'),
    ('/w/node.py', 'from sensor_msgs.msg import Image\ntime.sleep(1)\n'),
    ('/w/node.py', 'from my_interfaces.srv import Arm\ntime.sleep(1)\n'),
    ('/w/node.py', '    from launch_ros.actions import Node\ntime.sleep(1)\n'),
    ('/w/node.cpp', '#include <rclcpp/rclcpp.hpp>\nvoid f() { time.sleep(1); }\n'),
    ('/w/node.hpp', '#include "rclcpp_lifecycle/lifecycle_node.hpp"\nvoid f() { time.sleep(1); }\n'),
    ('/w/node.cpp', '#include <sensor_msgs/msg/image.hpp>\nvoid f() { time.sleep(1); }\n'),
    ('', 'import rclpy\ntime.sleep(1)\n'),
    ('', '#include <rclcpp/rclcpp.hpp>\nvoid f() { time.sleep(1); }\n'),
])
def test_an_unambiguous_ros_import_or_include_is_enough(path, content):
    report = _event({'file_path': path, 'content': content})
    assert [issue['message'] for issue in report['issues'] if 'time.sleep' in issue['message']]


SLEEP = 'time.sleep(1)\n'
BROKEN = 'def broken(:\n'  # Python cannot parse a file with this line
IMPORTS = {
    'second of a list': 'import time, rclpy\n',
    'second of a list, aliased': 'import time as t, rclpy.node as n\n',
    'second statement of the line': 'import time; import rclpy\n',
    'on the line of a try': 'try: import rclpy\nexcept ImportError: pass\n',
    'message module': 'import sensor_msgs.msg\n',
    'message module, aliased': 'import time, sensor_msgs.msg as m\n',
    'message module from its package': 'from sensor_msgs import msg\n',
    'a file of the message module': 'import geometry_msgs.msg._twist\n',
    'continued line': 'import time, \\\n    rclpy\n',
    'form feed': '\f\timport time, rclpy\n',
    'byte order mark': '\ufeffimport time, rclpy\n',
    'windows line ends': 'import time, rclpy\r\nx = 1\r\n',
    'old mac line ends': 'import time\rimport rclpy\r',
}
NO_IMPORTS = {
    'docstring': '"""\nimport rclpy\n"""\nimport time\n',
    'string': "x = '''\nfrom sensor_msgs.msg import Image\n'''\nimport time\n",
    'comment': '# import rclpy\nimport time\n',
    'comment after a colon': '# note: import rclpy first\nimport time\n',
    'string after a colon': "x = 'usage: import rclpy'\n",
    'string after a semicolon': "x = 'a; import rclpy'\n",
    'dict value': "x = {'usage': 'import rclpy', 'more': 'try: import rclpy'}\n",
    'module of the package': 'from .rclpy import x\nfrom . import rclpy\n',
    'other packages': 'import rclpy_like, my_msgs_tool.msg\nfrom a.sensor_msgs.msg import x\n',
    'alias only': 'import time as rclpy\n',
    'package without its messages': 'import sensor_msgs, tf2_ros\nfrom sensor_msgs import tools\n',
}


def _sleeps(tool_input, tool='Write', cwd=None):
    """The lines at which the hook warns about time.sleep()."""
    issues = _event(tool_input, tool=tool, cwd=cwd)['issues']
    return [issue['line'] for issue in issues if 'time.sleep' in issue['message']]


def _adapter_text(tool_input, tool, tmp_path):
    """What claude_hook.py passes on to the model for the same event."""
    result = subprocess.run(
        [sys.executable, '-B', str(ROOT / 'scripts/claude_hook.py'), 'PreToolUse'],
        input=json.dumps({'session_id': 'context', 'cwd': str(tmp_path), 'hook_event_name': 'PreToolUse',
                          'tool_name': tool, 'tool_input': tool_input}),
        capture_output=True, text=True, timeout=15, env={**os.environ, 'XDG_CACHE_HOME': str(tmp_path / 'cache')})
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout).get('hookSpecificOutput', {}).get('additionalContext', '')


@pytest.mark.parametrize('rest', ['', BROKEN], ids=['parses', 'does not parse'])
@pytest.mark.parametrize('name', sorted(IMPORTS) + sorted(NO_IMPORTS))
def test_the_import_statements_of_a_python_file_decide(tmp_path, name, rest):
    text = {**IMPORTS, **NO_IMPORTS}[name] + rest + SLEEP
    line = len(text.lstrip('\ufeff').splitlines()) if '\f' not in text else 2 + bool(rest)
    expected = [line] if name in IMPORTS else []
    path = tmp_path / 'node.py'
    assert _sleeps({'file_path': str(path), 'content': text}) == expected
    # The same import in the file on disk, and an edit that writes only the call.
    path.write_bytes((text + 'end = 1\n').encode('utf-8'))
    edit = {'file_path': str(path), 'old_string': 'end = 1', 'new_string': 'time.sleep(2)'}
    assert _sleeps(edit, tool='Edit') == [at + 1 for at in expected]
    # Text of an unnamed file is read the same way.
    assert _sleeps({'file_path': '', 'content': text}) == expected


@pytest.mark.parametrize('name', ['second of a list', 'message module', 'docstring'])
def test_the_adapter_passes_on_the_same_judgement(tmp_path, name):
    text = {**IMPORTS, **NO_IMPORTS}[name] + SLEEP
    path = tmp_path / 'node.py'
    written = _adapter_text({'file_path': str(path), 'content': text}, 'Write', tmp_path)
    path.write_text(text.replace(SLEEP, 'end = 1\n'), encoding='utf-8')
    edits = [{'old_string': 'end = 1', 'new_string': SLEEP}]
    edited = _adapter_text({'file_path': str(path), 'edits': edits}, 'MultiEdit', tmp_path)
    assert ('time.sleep' in written) is ('time.sleep' in edited) is (name in IMPORTS)


@pytest.mark.parametrize('broken', ['', BROKEN], ids=['parses', 'does not parse'])
def test_an_import_typed_into_a_docstring_is_no_context(tmp_path, broken):
    path = tmp_path / 'tool.py'
    path.write_text('"""Tool.\n\nusage\n"""\nimport time\nend = 1\n' + broken, encoding='utf-8')
    typed = {'old_string': 'usage', 'new_string': 'import rclpy'}
    sleep = {'old_string': 'end = 1', 'new_string': 'time.sleep(1)'}
    both = {'file_path': str(path), 'edits': [typed, sleep]}
    assert _sleeps(both, tool='MultiEdit') == []
    both['edits'] = [{'old_string': 'import time', 'new_string': 'import time, rclpy'}, typed, sleep]
    assert _sleeps(both, tool='MultiEdit') == [6]


@pytest.mark.parametrize('size', [pre._CONTEXT_HEAD_BYTES, pre._EDIT_READ_MAX], ids=['rebuilt', 'too large to rebuild'])
def test_the_head_of_a_large_file_on_disk_may_end_inside_a_string(tmp_path, size):
    tail = "import time\ntext = '''" + 'x y\n' * (size // 4) + "'''\nend = 1\n"
    edit = {'old_string': 'end = 1', 'new_string': 'time.sleep(1)'}
    for number, (head, found) in enumerate([
            ('import os, rclpy\n', True), ('"""\nimport rclpy\n"""\n', False),
            ('"""\nimport rclpy\n' + 'x y\n' * (size // 4) + '"""\n', False)]):  # the docstring goes on behind the head
        path = tmp_path / f'node{number}.py'
        path.write_text(head + tail, encoding='utf-8')
        assert bool(_sleeps({'file_path': str(path), **edit}, tool='Edit')) is found


def test_an_import_below_the_head_of_the_file_counts_only_when_it_is_written(tmp_path):
    path = tmp_path / 'node.py'
    path.write_text('import time\n' + '# pad\n' * (pre._CONTEXT_HEAD_BYTES // 6)
                    + 'import os, rclpy\nend = 1\n', encoding='utf-8')
    sleep = {'old_string': 'end = 1', 'new_string': 'time.sleep(1)'}
    assert _sleeps({'file_path': str(path), **sleep}, tool='Edit') == []
    written = {'old_string': 'import os', 'new_string': 'import sys'}
    assert len(_sleeps({'file_path': str(path), 'edits': [written, sleep]}, tool='MultiEdit')) == 1


@pytest.mark.parametrize('statement, expected', [
    ('import os, launch', True), ('import os; from launch import LaunchDescription', True),
    ('import launch_testing.actions as a', True), ('import os, launchpad', False),
    ('"""\nfrom launch import LaunchDescription\n"""', False)])
def test_the_launch_modules_of_a_launch_named_file_are_read_from_its_statements(tmp_path, statement, expected):
    for rest in ('', BROKEN):
        text = statement + '\n' + rest + SLEEP
        assert bool(_sleeps({'file_path': '/w/robot.launch.py', 'content': text})) is expected
        assert _sleeps({'file_path': '/w/robot.py', 'content': text}) == []


@pytest.mark.parametrize('text', [
    '    import os, rclpy\n    time.sleep(1)\n',  # indented, as cut out of a function
    'if x: import rclpy\n    )\ntime.sleep(1)\n',
    'from rclpy.\ntime.sleep(1)\n',  # still being typed
    "x = 'open\nimport rclpy\ntime.sleep(1)\n",
    '"""doc""" "\nimport rclpy\ntime.sleep(1)\n',
])
def test_incomplete_python_is_read_line_by_line(text):
    assert len(_sleeps({'file_path': '/w/node.py', 'content': text})) == 1


def test_text_and_syntax_tree_give_the_same_imports():
    """What is read from text that does not parse, held against the tree of the Python files of this repository."""
    seen = 0
    for path in sorted(path for folder in ('scripts', 'tests', 'examples') for path in (ROOT / folder).rglob('*.py')):
        text = path.read_text(encoding='utf-8')
        tree, plain = pre._Code(text), pre._Code(text)
        plain.__dict__['tree'] = None
        expected, found = [sorted((module, first, list(names)) for module, names, first, _last in imports)
                           for imports in map(pre._python_imports, (tree, plain))]
        assert [item[:2] for item in found] == [item[:2] for item in expected], path
        # The names of `from x import (` that stand on the next lines are not read from text.
        assert all(names == whole[:len(names)] for (*_, names), (*_, whole) in zip(found, expected)), path
        seen += len(expected)
    assert seen > 300


def test_launch_import_counts_only_in_a_launch_named_file():
    content = ('from launch import LaunchDescription\n'
               'x = Node(node_executable="talker")\n')
    assert _event({'file_path': '/w/tool.py', 'content': content})['issues'] == []
    issues = _event({'file_path': '/w/bringup.launch.py', 'content': content})['issues']
    assert any('node_executable' in issue['message'] for issue in issues)
    # A Node from another library is not launch_ros's: no judgement is made.
    shim = content.replace('x = Node', 'from other import Node\nx = Node')
    assert _event({'file_path': '/w/bringup.launch.py', 'content': shim})['issues'] == []


def test_valid_package_above_the_file_is_enough_for_a_fragment(tmp_path):
    (tmp_path / 'robot' / 'robot').mkdir(parents=True)
    (tmp_path / 'robot' / 'package.xml').write_text(AMENT_PYTHON, encoding='utf-8')
    (tmp_path / 'webapp').mkdir()
    fragment = {'old_string': 'pass', 'new_string': 'time.sleep(1)\n'}
    inside = _event({'file_path': str(tmp_path / 'robot/robot/node.py'), **fragment},
                    cwd=tmp_path, tool='Edit')
    assert inside['issues_count'] == 1
    # A ROS package elsewhere in the repository says nothing about this file.
    outside = _event({'file_path': str(tmp_path / 'webapp/retry.py'), **fragment},
                     cwd=tmp_path, tool='Edit')
    assert outside['issues'] == []


def test_a_file_merely_named_package_xml_is_not_evidence(tmp_path):
    (tmp_path / 'package.xml').write_text('<project><name>web</name></project>', encoding='utf-8')
    report = _event({'file_path': str(tmp_path / 'retry.py'), 'content': 'time.sleep(1)\n'},
                    cwd=tmp_path)
    assert report['issues'] == []


def test_cwd_and_tool_input_are_read_from_one_payload(tmp_path):
    # The relative path only resolves to the ROS package through the payload
    # cwd; the hook process itself runs elsewhere. Both fields come from the
    # single read of stdin.
    (tmp_path / 'src').mkdir()
    (tmp_path / 'package.xml').write_text(AMENT_CMAKE, encoding='utf-8')
    tool_input = {'file_path': 'src/node.py', 'content': 'time.sleep(1)\n'}
    assert _event(tool_input, cwd=tmp_path)['issues_count'] == 1
    assert _event(tool_input)['issues'] == []
    assert _event(tool_input, cwd='   ')['issues'] == []


def test_read_tool_context_keeps_its_three_values(monkeypatch):
    class Payload:
        def isatty(self):
            return False

        def read(self):
            return json.dumps({'tool_name': 'Write', 'cwd': '/w',
                               'tool_input': {'file_path': 'a.py'}})
    monkeypatch.setattr(sys, 'stdin', Payload())
    assert pre._read_hook_payload()[:3] == ('Write', {'file_path': 'a.py'}, '/w')
    name, tool_input, debug = pre._read_tool_context()
    assert (name, tool_input, debug['source']) == ('Write', {'file_path': 'a.py'}, 'stdin')


def test_existing_file_supplies_context_for_an_edit_fragment(tmp_path):
    node = tmp_path / 'node.py'
    node.write_text('import rclpy\n\n\ndef main():\n    pass\n', encoding='utf-8')
    plain = tmp_path / 'retry.py'
    plain.write_text('import time\n\n\ndef main():\n    pass\n', encoding='utf-8')
    fragment = {'old_string': 'pass', 'new_string': 'time.sleep(1)\n'}
    assert _event({'file_path': str(node), **fragment}, tool='Edit')['issues_count'] == 1
    assert _event({'file_path': str(plain), **fragment}, tool='Edit')['issues'] == []


def test_existing_file_is_read_only_up_to_its_documented_limit(tmp_path):
    # Known limit: an import that first appears after the head is not seen.
    late = tmp_path / 'late.py'
    late.write_text('#' + 'x' * pre._CONTEXT_HEAD_BYTES + '\nimport rclpy\n', encoding='utf-8')
    early = tmp_path / 'early.py'
    early.write_text('import rclpy\n#' + 'x' * pre._CONTEXT_HEAD_BYTES + '\n', encoding='utf-8')
    fragment = {'old_string': 'pass', 'new_string': 'time.sleep(1)\n'}
    assert _event({'file_path': str(late), **fragment}, tool='Edit')['issues'] == []
    assert _event({'file_path': str(early), **fragment}, tool='Edit')['issues_count'] == 1


def test_manual_file_check_is_not_scoped(tmp_path):
    # The user named the file, so the explicit check keeps its full reach.
    plain = tmp_path / 'retry.py'
    plain.write_text('import time\ntime.sleep(1)\n', encoding='utf-8')
    result = subprocess.run(
        [sys.executable, '-B', str(ROOT / 'scripts/skill_validate_hook.py'), '--file', str(plain)],
        capture_output=True, text=True, timeout=15)
    assert result.returncode == 0 and json.loads(result.stdout)['issues_count'] == 1
    assert pre.check_content('time.sleep(1)\n', 'retry.py')


@pytest.mark.parametrize('distro,fragment', [
    (None, 'ROS_DISTRO is not set'), ('', 'ROS_DISTRO is not set'),
    # A name this check does not know is no reason to prescribe the replacement either.
    ('unknown', 'ROS_DISTRO names no distribution'), ('humbel', 'ROS_DISTRO names no distribution'),
    ('eloquent', 'ROS_DISTRO names no distribution'), ('noetic', 'ROS_DISTRO names no distribution'),
    ('jazzy', 'replace a 1 with ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST'),
    ('rolling', 'Where 1 was meant to confine discovery, set ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST')])
def test_localhost_only_advice_is_conditional_when_the_distro_is_unknown(monkeypatch, distro, fragment):
    if distro is None:
        monkeypatch.delenv('ROS_DISTRO', raising=False)
    else:
        monkeypatch.setenv('ROS_DISTRO', distro)
    messages = [issue['message'] for issue in
                pre.check_content('export ROS_LOCALHOST_ONLY=1\n', 'bringup.py')]
    assert len(messages) == 1 and fragment in messages[0] and 'since Iron' in messages[0]
    # An unknown distribution must not be told to switch variables outright.
    assert ('Humble and earlier' in messages[0]) is (distro not in ('jazzy', 'rolling'))


@pytest.mark.parametrize('distro', ['iron', 'jazzy', 'kilted', 'lyrical', 'rolling'])
@pytest.mark.parametrize('name, line', [
    ('n.py', 'os.environ["ROS_LOCALHOST_ONLY"] = "1"'), ('n.py', 'os.environ["ROS_LOCALHOST_ONLY"] = "0"'),
    ('n.py', 'x = os.getenv("ROS_LOCALHOST_ONLY")'), ('n.py', 'os.environ.pop("ROS_LOCALHOST_ONLY", None)'),
    ('n.py', 'os.environ["ROS_LOCALHOST_ONLY"] = str(int(alone))'),
    ('n.cpp', 'setenv("ROS_LOCALHOST_ONLY", "0", 1);')])
def test_localhost_only_advice_holds_for_every_value(monkeypatch, distro, name, line):
    """0 leaves discovery open (rcl): LOCALHOST in its place would cut the robot off."""
    monkeypatch.setenv('ROS_DISTRO', distro)
    message, = [issue['message'] for issue in pre.check_content(line + '\n', name) if 'LOCALHOST' in issue['message']]
    removed = distro not in ('iron', 'jazzy')
    assert ('removed in Kilted' in message) is removed and ('still read' in message) is not removed
    assert ' 1 ' in message and 'for a 0' in message
    # An inherited 1 is cancelled by the 0 as long as the variable is read, so the 0 must not simply go.
    assert 'remove it' not in message and ('cancels an inherited 1' in message) is not removed
    assert 'instead' not in message


@pytest.mark.parametrize('distro', ['foxy', 'galactic', 'humble'])
def test_localhost_only_is_the_right_variable_before_iron(monkeypatch, distro):
    monkeypatch.setenv('ROS_DISTRO', distro)
    assert pre.check_content('os.environ["ROS_LOCALHOST_ONLY"] = "0"\n', 'n.py') == []


def test_the_new_variable_alone_gets_no_advice(monkeypatch):
    monkeypatch.setenv('ROS_DISTRO', 'jazzy')
    assert pre.check_content('os.environ["ROS_AUTOMATIC_DISCOVERY_RANGE"] = "SUBNET"\n', 'n.py') == []


@pytest.mark.parametrize('distro, status', sorted(LOCALHOST_ONLY.items()))
def test_the_advice_and_the_references_agree_on_each_distribution(monkeypatch, distro, status):
    monkeypatch.setenv('ROS_DISTRO', distro)
    text = ''.join(issue['message'] for issue in pre.check_content('x = "ROS_LOCALHOST_ONLY"\n', 'n.py'))
    assert ('still read' in text, 'removed in Kilted' in text) == (status == 'deprecated', status == 'removed')


def test_advice_wording_does_not_overstate_the_defect():
    spin = pre.check_content('rclpy.spin_until_future_complete(node, future)\n', 'node.py')
    assert 'can deadlock depending on executor and callback-group' in spin[0]['message']
    assert 'main() is not inherently an anti-pattern' in spin[0]['message']
    sleep = pre.check_content('time.sleep(1)\n', 'node.py')
    assert 'inside a callback' in sleep[0]['message']
    assert 'create_wall_timer() instead' not in sleep[0]['message']


# --- Stop: which launch-named files an automatic run validates ----------------

MISSING_ENTRY = 'def generate_description():\n    return None\n'


def _stop_main(workspace, monkeypatch, capsys, explicit=False):
    if explicit:
        monkeypatch.setenv('SKILL_WORKSPACE', str(workspace))
    else:
        monkeypatch.delenv('SKILL_WORKSPACE', raising=False)
    monkeypatch.setattr(stop, '_resolve_workspace', lambda: str(workspace))
    monkeypatch.setattr(stop, '_resolve_log_path', lambda workspace: None)
    with pytest.raises(SystemExit):
        stop.main()
    return json.loads(capsys.readouterr().out)['issues']


def _write(root, relative, text):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    return path


def test_validation_function_stays_strict_for_everything_it_is_given(tmp_path):
    path = _write(tmp_path, 'launch/robot.launch.py', MISSING_ENTRY)
    issues = stop.validate_launch_file_syntax(str(path))
    assert len(issues) == 1 and 'Missing' in issues[0]['message']
    broken = _write(tmp_path, 'deploy.launch.py', 'def deploy(:\n')
    assert 'Syntax error' in stop.validate_launch_file_syntax(str(broken))[0]['message']


def test_automatic_run_validates_per_file_not_per_workspace(tmp_path, monkeypatch, capsys):
    _write(tmp_path, 'robot/package.xml', AMENT_CMAKE)
    _write(tmp_path, 'robot/launch/bringup.launch.py', MISSING_ENTRY)
    _write(tmp_path, 'webapp/deploy.launch.py', 'from django.core import management\n')
    _write(tmp_path, 'webapp/broken.launch.py', 'def deploy(:\n')
    issues = _stop_main(tmp_path, monkeypatch, capsys)
    assert [Path(issue['file']).name for issue in issues] == ['bringup.launch.py']
    assert 'Missing' in issues[0]['message']


def test_explicit_workspace_validates_every_launch_named_file(tmp_path, monkeypatch, capsys):
    _write(tmp_path, 'webapp/deploy.launch.py', MISSING_ENTRY)
    _write(tmp_path, 'webapp/broken.launch.py', 'def deploy(:\n')
    assert _stop_main(tmp_path, monkeypatch, capsys) == []
    issues = _stop_main(tmp_path, monkeypatch, capsys, explicit=True)
    assert sorted(Path(issue['file']).name for issue in issues) == [
        'broken.launch.py', 'deploy.launch.py']


@pytest.mark.parametrize('text,expected', [
    # A launch import or the entry-point name in the file is ROS launch code.
    ('from launch import LaunchDescription\ndef generate_launch_description(:\n', 'Syntax error'),
    ('generate_launch_description = None\n', 'not'),
    ('import launch_ros\nvalue = 1\n', 'Missing'),
    # Nothing ties this file to ROS launch.
    (MISSING_ENTRY, None),
    ('def deploy(:\n', None),
])
def test_launch_code_in_the_file_is_enough_without_a_package(tmp_path, monkeypatch, capsys,
                                                             text, expected):
    _write(tmp_path, 'tools/robot.launch.py', text)
    issues = _stop_main(tmp_path, monkeypatch, capsys)
    if expected is None:
        assert issues == []
    else:
        assert len(issues) == 1 and expected in issues[0]['message']


def test_committed_manifest_scopes_a_newly_added_launch_file(tmp_path, monkeypatch, capsys):
    def git(*args):
        subprocess.run(['git', *args], cwd=tmp_path, check=True, capture_output=True,
                       env={**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t',
                            'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t',
                            'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_SYSTEM': os.devnull})
    git('init', '-q')
    _write(tmp_path, 'robot/package.xml', AMENT_CMAKE)
    git('add', '-A')
    git('commit', '-q', '-m', 'package')
    _write(tmp_path, 'robot/launch/new.launch.py', MISSING_ENTRY)
    _write(tmp_path, 'notes/deploy.launch.py', MISSING_ENTRY)
    # The manifest is unchanged, so it is not among the changed candidates...
    launch_files, package_xmls, _ = stop._validation_files(str(tmp_path))
    assert package_xmls == [] and len(launch_files) == 2
    # ...and the new launch file beside it is still recognized and reported.
    issues = _stop_main(tmp_path, monkeypatch, capsys)
    assert [Path(issue['file']).name for issue in issues] == ['new.launch.py']


def test_the_changed_file_check_is_not_narrowed_by_ignore_markers_or_exclusions(tmp_path, monkeypatch, capsys):
    # Markers and ROS2_SKILL_WORKSPACE_EXCLUDE narrow the workspace report only:
    # a launch file the session broke under an ignored directory is still checked.
    _write(tmp_path, 'artifacts/COLCON_IGNORE', '')
    _write(tmp_path, 'artifacts/robot/package.xml', AMENT_CMAKE)
    _write(tmp_path, 'artifacts/robot/launch/bringup.launch.py', MISSING_ENTRY)
    monkeypatch.setenv('ROS2_SKILL_WORKSPACE_EXCLUDE', 'artifacts')
    issues = _stop_main(tmp_path, monkeypatch, capsys)
    assert [Path(issue['file']).name for issue in issues] == ['bringup.launch.py']
