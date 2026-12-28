"""TF, sensor and message_filters reference blocks checked against upstream facts.

Facts: tests/fixtures/upstream_5c.json (each group names its docs/sources.json ids).
C++ blocks are compiled with -fsyntax-only against per-distro stub include trees
(tests/stubs_5c.py); without g++ those tests are skipped, never passed.
"""

import ast
import json
import os
import re
import shutil
import signal
import subprocess
import textwrap

import pytest

from tests import stubs_5c
from tests.doc_fences import ROOT, fences, join_continuations, strip_cpp

FACTS = stubs_5c.FIXTURE
SENSOR = 'sensor-integration.md'
PERCEPTION = 'perception.md'
COMMUNICATION = 'communication.md'
TF2_URDF = 'tf2-urdf.md'
GXX = shutil.which('g++')
needs_gxx = pytest.mark.skipif(GXX is None, reason='g++ not available (skipped, not passed)')


def _fence(name, lang, marker):
    found = [f for f in fences(lang, [name]) if marker in f.code]
    assert len(found) == 1, '%s: expected one %s block containing %r, found %d' % (name, lang, marker, len(found))
    return found[0]


def _syntax_check(code, include_dir, tmp_path, tag):
    src = tmp_path / ('%s.cpp' % tag)
    src.write_text(code, encoding='utf-8')
    return subprocess.run(
        [GXX, '-std=c++17', '-fsyntax-only', '-Werror=deprecated-declarations', '-I', str(include_dir), str(src)],
        capture_output=True, text=True, timeout=120)


def test_fixture_sources_are_registered():
    registry = json.loads((ROOT / 'docs' / 'sources.json').read_text(encoding='utf-8'))
    ids = {entry['id'] for entry in registry['sources']}
    cited = set()
    for group in FACTS.values():
        if isinstance(group, dict):
            cited.update(group.get('sources', []))
    assert cited, 'fixture cites no sources'
    assert sorted(cited - ids) == []


# R25 -------------------------------------------------------------------------

# Like `ros2 topic echo`, a Python process whose stdout is a pipe: output is block-buffered
# and written out on a normal exit (Ctrl-C/SIGINT ends the loop), not when SIGTERM kills it.
# /tf_static delivers its stored message once (a few hundred bytes); /tf keeps streaming.
_MOCK_ROS2 = '''#!/usr/bin/env python3
import sys, time
static = '/tf_static' in sys.argv
pairs = ([('base_link', 'laser'), ('base_link', 'camera_link')] if static
         else [('map', 'odom'), ('odom', 'base_link')])
sent = False
try:
    while True:
        if static and sent:
            time.sleep(0.05)
            continue
        sent = True
        out = ['transforms:']
        for parent, child in pairs:
            out += ['- header:', '    stamp:', '      sec: 1', '      nanosec: 0', '    frame_id: ' + parent,
                    '  child_frame_id: ' + child, '  transform:', '    translation:', '      x: 0.0',
                    '    rotation:', '      w: 1.0']
        out.append('---')
        sys.stdout.write('\\n'.join(out) + '\\n')
        time.sleep(0.05)
except KeyboardInterrupt:
    pass
'''


def _run_listing(command, tmp_path):
    mock_dir = tmp_path / 'bin'
    mock_dir.mkdir(exist_ok=True)
    mock = mock_dir / 'ros2'
    mock.write_text(_MOCK_ROS2, encoding='utf-8')
    mock.chmod(0o755)
    command = re.sub(r'^(timeout(?:\s+-s\s+\S+|\s+--signal=\S+)?)\s+\d+\b', r'\1 1', command)
    env = dict(os.environ, PATH='%s%s%s' % (mock_dir, os.pathsep, os.environ.get('PATH', '')))
    env.pop('PYTHONUNBUFFERED', None)  # a user's shell, not this test runner's
    proc = subprocess.Popen(['bash', '-o', 'pipefail', '-c', command], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, env=env, start_new_session=True)
    try:
        out, _ = proc.communicate(timeout=8)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        return None
    return sorted(line for line in out.splitlines() if line.strip())


@pytest.mark.skipif(not all(shutil.which(t) for t in ('bash', 'timeout', 'awk', 'sort')),
                    reason='bash/coreutils/awk not available (skipped, not passed)')
def test_frame_listing_commands_finish_and_report_every_parent_child_pair(tmp_path):
    block = _fence(TF2_URDF, 'bash', 'ros2 topic echo /tf')
    commands = [c for c in join_continuations(block.code).splitlines()
                if 'ros2 topic echo /tf' in c and not c.lstrip().startswith('#')]
    assert len(commands) == 2, block.where
    expected = {'/tf': ['map -> odom', 'odom -> base_link'],
                '/tf_static': ['base_link -> camera_link', 'base_link -> laser']}
    for command in commands:
        topic = '/tf_static' if '/tf_static' in command else '/tf'
        listed = _run_listing(command, tmp_path)
        assert listed is not None, '%s: %r never finishes on an endless stream' % (block.where, command)
        assert listed == expected[topic], '%s: %r printed %r' % (block.where, command, listed)


# R26 -------------------------------------------------------------------------

def _tf2_ros_names(code):
    tree = ast.parse(code)
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == 'tf2_ros':
            names.add(node.attr)
        if isinstance(node, ast.ImportFrom) and node.module == 'tf2_ros':
            names.update(alias.name for alias in node.names)
    return names


def _inline_code(path):
    text = (ROOT / 'references' / path).read_text(encoding='utf-8')
    text = re.sub(r'^```.*?^```', '', text, flags=re.S | re.M)
    return re.findall(r'`([^`\n]+)`', text)


def test_python_tf2_ros_usage_exists_in_the_package():
    exported = set(FACTS['tf2_ros_py_exports']['names'])
    used = {}
    for name in (SENSOR, PERCEPTION):
        for block in fences('python', [name]):
            for attr in _tf2_ros_names(block.code):
                used.setdefault(attr, block.where)
        for span in _inline_code(name):
            if 'tf2_ros' not in span:
                continue
            try:
                attrs = _tf2_ros_names(span)
            except SyntaxError:
                continue
            for attr in attrs:
                used.setdefault(attr, '%s inline `%s`' % (name, span))
    missing = {attr: where for attr, where in used.items() if attr not in exported}
    assert missing == {}


# R27 -------------------------------------------------------------------------

def _diag_block():
    return _fence(SENSOR, 'cpp', 'diagnostic_updater')


def test_frequency_alarm_bounds_in_the_comment_match_the_status_formula():
    block = _diag_block()
    code = strip_cpp(block.code)
    minimum = float(re.search(r'min_freq_\{([\d.]+)\}', code).group(1))
    maximum = float(re.search(r'max_freq_\{([\d.]+)\}', code).group(1))
    args = re.search(r'freq_param_\(([^)]*)\)', code).group(1).split(',')
    tolerance = float(args[2])
    low, high = minimum * (1 - tolerance), maximum * (1 + tolerance)
    claim = re.search(r'below ([\d.]+) Hz or above ([\d.]+) Hz', block.code)
    assert claim, '%s: the comment does not state the alarm bounds' % block.where
    assert (float(claim.group(1)), float(claim.group(2))) == pytest.approx((low, high))


@needs_gxx
def test_topic_diagnostic_block_compiles_against_the_upstream_signatures(tmp_path):
    block = _diag_block()
    tree = stubs_5c.build_ros_tree('jazzy', tmp_path / 'inc')
    prelude = '#include <rclcpp/rclcpp.hpp>\n#include <sensor_msgs/msg/laser_scan.hpp>\n'
    result = _syntax_check(prelude + block.code, tree, tmp_path, 'diag')
    assert result.returncode == 0, '%s:\n%s' % (block.where, result.stderr[-3000:])


# R29 -------------------------------------------------------------------------

def _communication_unit():
    block = _fence(COMMUNICATION, 'cpp', 'message_filters::Subscriber<Image>')
    includes = [line for line in block.code.splitlines() if line.startswith('#include')]
    body = [line for line in block.code.splitlines() if not line.startswith('#include')]
    unit = '\n'.join(['#include <rclcpp/rclcpp.hpp>', '#include <sensor_msgs/msg/image.hpp>',
                      '#include <sensor_msgs/msg/camera_info.hpp>'] + includes + [
        'using sensor_msgs::msg::Image;', 'using sensor_msgs::msg::CameraInfo;',
        'struct MyNode : rclcpp::Node {', '  MyNode();',
        '  void synced_callback(const Image::ConstSharedPtr &, const CameraInfo::ConstSharedPtr &) {}', '};',
        'MyNode::MyNode() : rclcpp::Node("n") {'] + body + ['}'])
    return block, unit


_UNITS = {
    'cloud_to_map': lambda: (_fence(SENSOR, 'cpp', 'class CloudToMap'),) * 2,
    'rgbd': lambda: (_fence(PERCEPTION, 'cpp', 'class RGBDProcessor'),) * 2,
    'communication': _communication_unit,
}


@needs_gxx
@pytest.mark.parametrize('distro', stubs_5c.DISTROS)
@pytest.mark.parametrize('unit', sorted(_UNITS))
def test_message_filters_and_tf2_blocks_compile_on_every_distro(unit, distro, tmp_path):
    block, code = _UNITS[unit]()
    code = code if isinstance(code, str) else code.code
    tree = stubs_5c.build_ros_tree(distro, tmp_path / 'inc')
    result = _syntax_check(code, tree, tmp_path, unit)
    assert result.returncode == 0, '%s on %s:\n%s' % (block.where, distro, result.stderr[-3000:])


def _cv_bridge_include_groups(code):
    lines = code.splitlines()
    groups, i = [], 0
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith('#if') and 'cv_bridge/' in line:
            j = i
            while not lines[j].strip().startswith('#endif'):
                j += 1
            groups.append('\n'.join(lines[i:j + 1]))
            i = j + 1
            continue
        if line.startswith('#include') and 'cv_bridge/' in line:
            groups.append(line)
        i += 1
    return groups


@needs_gxx
@pytest.mark.parametrize('distro', stubs_5c.DISTROS)
def test_cv_bridge_includes_resolve_on_every_distro(distro, tmp_path):
    tree = stubs_5c.build_ros_tree(distro, tmp_path / 'inc')
    checked = 0
    for block in fences('cpp', [PERCEPTION]):
        for group in _cv_bridge_include_groups(block.code):
            checked += 1
            src = tmp_path / 'inc_check.cpp'
            src.write_text(group + '\nint main() { return 0; }\n', encoding='utf-8')
            result = subprocess.run([GXX, '-std=c++17', '-fsyntax-only', '-I', str(tree), str(src)],
                                    capture_output=True, text=True, timeout=60)
            assert result.returncode == 0, '%s on %s:\n%s' % (block.where, distro, result.stderr[-1500:])
    assert checked >= 4


@needs_gxx
def test_stub_trees_reject_what_upstream_rejects(tmp_path):
    """Control: the stubs are strict where it matters (2-arg subscribe, old headers, rmw QoS)."""
    probes = {
        ('lyrical', 'two_arg'): '#include <message_filters/subscriber.hpp>\n#include <sensor_msgs/msg/image.hpp>\n'
                                'struct N : rclcpp::Node { N() : Node("n") { s.subscribe(this, "t"); }\n'
                                '  message_filters::Subscriber<sensor_msgs::msg::Image> s; };\n',
        ('rolling', 'old_header'): '#include <tf2_ros/buffer.h>\n',
        ('lyrical', 'sync_inputs_first'): '#include <message_filters/time_synchronizer.hpp>\n'
                                          '#include <sensor_msgs/msg/image.hpp>\n'
                                          'using sensor_msgs::msg::Image;\n'
                                          'struct N : rclcpp::Node { N() : Node("n") {\n'
                                          '  message_filters::TimeSynchronizer<Image, Image> t(a, b, 10); }\n'
                                          '  message_filters::Subscriber<Image> a, b; };\n',
        ('humble', 'sync_queue_and_inputs'): '#include <message_filters/time_synchronizer.hpp>\n'
                                             '#include <sensor_msgs/msg/image.hpp>\n'
                                             'using sensor_msgs::msg::Image;\n'
                                             'struct N : rclcpp::Node { N() : Node("n") {\n'
                                             '  message_filters::TimeSynchronizer<Image, Image> t(10, a, b); }\n'
                                             '  message_filters::Subscriber<Image> a, b; };\n',
        ('humble', 'cv_bridge_hpp'): '#include <cv_bridge/cv_bridge.hpp>\n',
        ('kilted', 'rmw_qos'): '#include <message_filters/subscriber.hpp>\n#include <sensor_msgs/msg/image.hpp>\n'
                               'struct N : rclcpp::Node { N() : Node("n") {\n'
                               '  s.subscribe(this, "t", rmw_qos_profile_sensor_data); }\n'
                               '  message_filters::Subscriber<sensor_msgs::msg::Image> s; };\n',
    }
    for (distro, tag), code in probes.items():
        tree = stubs_5c.build_ros_tree(distro, tmp_path / distro)
        result = _syntax_check(textwrap.dedent(code), tree, tmp_path, tag)
        assert result.returncode != 0, '%s probe %s compiled' % (distro, tag)
