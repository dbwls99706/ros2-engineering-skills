#!/usr/bin/env python3
"""Tier B checks for the Nav2, TF, sensor, MoveIt and micro-ROS references.

Run in the reference image with ROS sourced; the first argument selects the check:
  nav2     node gate: configure controller_server (DWB) and collision_monitor from
           the navigation.md blocks for this distro, compare the cmd_vel types
           between them, and confirm that a DWB entry without critics is refused
           for the missing critics.
  tf       node gate: run the tf2-urdf.md frame-listing commands against a
           broadcaster process and compare the parent -> child pairs.
  compile  tool gate: check the tf2_ros and apriltag_msgs Python names the
           references use, then compile reference C/C++ blocks against the
           installed headers with deprecations as errors; the form a distro does
           not have must fail at the call it shows.
Only an isolated graph on this container's loopback is used: no devices, no
hardware. A required package that is not installed exits 77 with
"SKIP: unreleased <apt-package>"; the gate library accepts that only when the
image build recorded the package as having no apt candidate. Configure success
shows that parameters load and topics exist, not that a robot is driven safely.
"""

import glob
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from tests.doc_fences import fences, join_continuations  # noqa: E402
from tests.stubs_5c import FIXTURE  # noqa: E402

DISTRO = os.environ.get('ROS_DISTRO', '')
PREFIX = '/opt/ros/%s' % DISTRO


def require(packages):
    """SKIP (exit 77, first stdout line) when a ROS package this check needs is not installed."""
    for package in packages:
        if not os.path.exists(os.path.join(PREFIX, 'share', package, 'package.xml')):
            print('SKIP: unreleased ros-%s-%s' % (DISTRO, package.replace('_', '-')))
            sys.exit(77)


def _one(name, lang, marker):
    found = [f for f in fences(lang, [name]) if marker in f.code]
    if len(found) != 1:
        sys.exit('%s: expected one %s block containing %r, found %d' % (name, lang, marker, len(found)))
    return found[0]


def _isolate():
    os.environ.setdefault('ROS_DOMAIN_ID', str(random.randint(20, 90)))


def _stop(procs):
    for proc in procs:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGINT)
    for proc in procs:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()


# nav2 ------------------------------------------------------------------------

def _label_applies(code):
    first = code.lstrip().splitlines()[0].lower()
    if not first.startswith('#'):
        return True
    if 'and later' in first:
        return DISTRO != 'humble'
    return DISTRO in first


def _nav2_params():
    collision, dwb = [], []
    for block in fences('yaml', ['navigation.md']):
        data = yaml.safe_load(block.code)
        if not isinstance(data, dict):
            continue
        if 'collision_monitor' in data and _label_applies(block.code):
            collision.append(data)
        params = data.get('controller_server', {}).get('ros__parameters', {})
        if 'FollowPath' in params:
            dwb.append(data)
    if len(collision) != 1 or len(dwb) != 1:
        sys.exit('navigation.md: %d collision_monitor blocks for %s and %d DWB blocks (want 1 and 1)'
                 % (len(collision), DISTRO, len(dwb)))
    return collision[0], dwb[0]


# What navigation.md says controller_server prints for a DWB entry without critics.
_NO_CRITICS = re.compile(r'No critics defined for FollowPath|Parameter FollowPath\.critics not in overrides')


class _Graph:
    def __init__(self):
        import rclpy
        from rclpy.node import Node
        self.rclpy = rclpy
        rclpy.init()
        self.node = Node('reference_5c_probe')
        self.procs = []
        self.files = []

    def start(self, package, executable, params):
        """Start the node with these parameters; return the path of the file its output goes to."""
        with tempfile.NamedTemporaryFile('w', suffix='.yaml', delete=False) as handle:
            yaml.safe_dump(params, handle)
        log = handle.name + '.log'
        self.files += [handle.name, log]
        with open(log, 'w', encoding='utf-8') as output:
            self.procs.append(subprocess.Popen(
                ['ros2', 'run', package, executable, '--ros-args', '--params-file', handle.name],
                stdout=output, stderr=subprocess.STDOUT, start_new_session=True))
        return log

    def configure(self, name):
        """True/False as the node answered CONFIGURE, None when it gave no answer."""
        from lifecycle_msgs.msg import Transition
        from lifecycle_msgs.srv import ChangeState
        client = self.node.create_client(ChangeState, '/%s/change_state' % name)
        if not client.wait_for_service(timeout_sec=20.0):
            return None
        request = ChangeState.Request()
        request.transition.id = Transition.TRANSITION_CONFIGURE
        future = client.call_async(request)
        self.rclpy.spin_until_future_complete(self.node, future, timeout_sec=30.0)
        response = future.result() if future.done() else None
        return None if response is None else bool(response.success)

    def types(self, topic, publishers):
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            infos = (self.node.get_publishers_info_by_topic(topic) if publishers
                     else self.node.get_subscriptions_info_by_topic(topic))
            if infos:
                return {info.topic_type for info in infos}
            self.rclpy.spin_once(self.node, timeout_sec=0.2)
        return set()

    def stop(self):
        _stop(self.procs)
        self.procs = []

    def wait_gone(self, name):
        """Wait until the graph has dropped a stopped node, so that a request for the next node
        of that name does not go to it. One that had to be killed stays for its 20 s lease."""
        deadline = time.monotonic() + 25.0
        while name in self.node.get_node_names() and time.monotonic() < deadline:
            self.rclpy.spin_once(self.node, timeout_sec=0.1)

    def close(self):
        self.stop()
        for path in self.files:
            os.unlink(path)
        self.node.destroy_node()
        self.rclpy.shutdown()


def _control_failure(outcome, output):
    """Why the DWB entry without critics was not shown to be refused for that; None when it was.
    No answer, or a refusal for another reason, says nothing about the critics."""
    if outcome is None:
        return 'control: controller_server without critics did not answer change_state\n' + output[-3000:]
    if outcome:
        return 'control: controller_server configured without critics'
    reason = _NO_CRITICS.search(output)
    if reason is None:
        return 'control: controller_server refused, but not for the missing critics\n' + output[-3000:]
    print('control: controller_server without critics refused: %s' % reason.group(0))
    return None


def check_nav2():
    require(['nav2_controller', 'nav2_collision_monitor', 'dwb_core', 'dwb_critics', 'dwb_plugins'])
    _isolate()
    collision, dwb = _nav2_params()
    cm = collision['collision_monitor']['ros__parameters']
    graph = _Graph()
    failures = []
    try:
        graph.start('nav2_controller', 'controller_server', dwb)
        if graph.configure('controller_server') is not True:
            failures.append('controller_server did not configure with the documented DWB block')
        controller_out = graph.types('/cmd_vel', publishers=True)
        graph.start('nav2_collision_monitor', 'collision_monitor', collision)
        if graph.configure('collision_monitor') is not True:
            failures.append('collision_monitor did not configure with the %s block' % DISTRO)
        cm_in = graph.types('/' + cm['cmd_vel_in_topic'], publishers=False)
        print('controller_server publishes /cmd_vel as %s; collision_monitor reads /%s as %s'
              % (sorted(controller_out), cm['cmd_vel_in_topic'], sorted(cm_in)))
        if not controller_out or controller_out != cm_in:
            failures.append('cmd_vel types differ between controller_server and collision_monitor')
        graph.stop()
        graph.wait_gone('controller_server')

        broken = yaml.safe_load(yaml.safe_dump(dwb))
        broken['controller_server']['ros__parameters']['FollowPath'].pop('critics')
        log = graph.start('nav2_controller', 'controller_server', broken)
        outcome = graph.configure('controller_server')
        graph.stop()  # everything it printed is in the log now
        with open(log, encoding='utf-8', errors='replace') as handle:
            failure = _control_failure(outcome, handle.read())
        if failure:
            failures.append(failure)
    finally:
        graph.close()
    print('NOT EXECUTED: multi-robot namespace launch (needs nav2_bringup); Tier A model only')
    return failures


# tf --------------------------------------------------------------------------

_BROADCASTER = '''
import rclpy
from geometry_msgs.msg import TransformStamped
from rclpy.node import Node
from tf2_ros import StaticTransformBroadcaster, TransformBroadcaster


def make(node, parent, child):
    t = TransformStamped()
    t.header.stamp = node.get_clock().now().to_msg()
    t.header.frame_id = parent
    t.child_frame_id = child
    t.transform.rotation.w = 1.0
    return t


rclpy.init()
node = Node('reference_5c_tf')
static = StaticTransformBroadcaster(node)
static.sendTransform([make(node, 'base_link', 'laser'), make(node, 'base_link', 'camera_link')])
dynamic = TransformBroadcaster(node)
node.create_timer(0.05, lambda: dynamic.sendTransform([make(node, 'map', 'odom'), make(node, 'odom', 'base_link')]))
try:
    rclpy.spin(node)
except BaseException:
    pass
'''

_EXPECTED_PAIRS = {'/tf': ['map -> odom', 'odom -> base_link'],
                   '/tf_static': ['base_link -> camera_link', 'base_link -> laser']}


def check_tf():
    require(['tf2_ros', 'ros2topic'])
    _isolate()
    block = _one('tf2-urdf.md', 'bash', 'ros2 topic echo /tf')
    commands = [c for c in join_continuations(block.code).splitlines()
                if 'ros2 topic echo /tf' in c and not c.lstrip().startswith('#')]
    if len(commands) != 2:
        return ['%s: expected the /tf and /tf_static listing commands, found %d' % (block.where, len(commands))]
    broadcaster = subprocess.Popen([sys.executable, '-c', _BROADCASTER], start_new_session=True)
    failures = []
    try:
        deadline = time.monotonic() + 20.0
        topics = set()
        while time.monotonic() < deadline and not {'/tf', '/tf_static'} <= topics:
            listed = subprocess.run(['ros2', 'topic', 'list'], capture_output=True, text=True, timeout=15)
            topics = set(listed.stdout.split())
            time.sleep(0.5)
        if not {'/tf', '/tf_static'} <= topics:
            return ['broadcaster topics never appeared: %s' % sorted(topics)]
        for command in commands:
            topic = '/tf_static' if '/tf_static' in command else '/tf'
            pairs = []
            # Nothing listed says that `ros2 topic echo` was not up in time: it gives discovery 0.5 s
            # and the command ends it after 5 s. A busy runner gets further tries, a wrong listing none.
            while not pairs:
                run = subprocess.run(['bash', '-c', command], capture_output=True, text=True, timeout=30)
                pairs = sorted(line.strip() for line in run.stdout.splitlines() if line.strip())
                print('%s: %r -> %r' % (block.where, command, pairs))
                if time.monotonic() > deadline + 8.0:
                    break
            if pairs != _EXPECTED_PAIRS[topic]:
                failures.append('%s: %s listing printed %r, want %r (stderr: %s)'
                                % (block.where, topic, pairs, _EXPECTED_PAIRS[topic], run.stderr[-500:]))
    finally:
        _stop([broadcaster])
    return failures


# compile ---------------------------------------------------------------------

_COMPILE_PACKAGES = ['message_filters', 'tf2_ros', 'tf2_sensor_msgs', 'cv_bridge', 'diagnostic_updater',
                     'moveit_core', 'moveit_ros_planning_interface', 'rclc', 'apriltag_msgs']

_MGI_INCLUDES = '''#if __has_include(<moveit/move_group_interface/move_group_interface.hpp>)
#include <moveit/move_group_interface/move_group_interface.hpp>
#else
#include <moveit/move_group_interface/move_group_interface.h>
#endif
'''
_PSI_INCLUDES = '''#if __has_include(<moveit/planning_scene_interface/planning_scene_interface.hpp>)
#include <moveit/planning_scene_interface/planning_scene_interface.hpp>
#else
#include <moveit/planning_scene_interface/planning_scene_interface.h>
#endif
'''


def _python_names():
    """Module import first: on Rolling an import failure is the only allowed SKIP for a tool gate."""
    try:
        import tf2_ros
        from apriltag_msgs.msg import AprilTagDetection, AprilTagDetectionArray
    except ImportError as error:
        print('SKIP: import %s' % (error.name or 'tf2_ros'))
        sys.exit(77)
    failures = []
    missing = [n for n in FIXTURE['tf2_ros_py_exports']['names'] if not hasattr(tf2_ros, n)]
    if missing:
        failures.append('tf2_ros (Python) lacks %s' % missing)
    if hasattr(tf2_ros, 'MessageFilter'):
        failures.append('tf2_ros (Python) has MessageFilter; the references say it does not')
    fields = sorted(AprilTagDetection.get_fields_and_field_types())
    if fields != sorted(FIXTURE['apriltag']['detection_fields']):
        failures.append('AprilTagDetection fields %s differ from the fixture' % fields)
    if not {'header', 'detections'} <= set(AprilTagDetectionArray.get_fields_and_field_types()):
        failures.append('AprilTagDetectionArray lacks header/detections')
    return failures


def _system_include_dirs():
    """The compiler's own header search path (g++ -v)."""
    result = subprocess.run(['g++', '-x', 'c++', '-E', '-v', '-'], input='', capture_output=True,
                            text=True, timeout=60)
    lines = result.stderr.splitlines()
    try:
        start = lines.index('#include <...> search starts here:') + 1
        end = lines.index('End of search list.')
    except ValueError:
        return []
    return [line.strip() for line in lines[start:end]]


def _shadows_a_system_header(directory, system_dirs):
    """True when a header at the top of *directory* has the name of a system header.

    Added with -isystem, such a directory would hide that header: CycloneDDS installs
    include/idl/string.h and include/dds/features.h, so <cstring> then lacks strlen.
    Those headers are reached from include/ instead."""
    names = [entry for entry in os.listdir(directory) if os.path.isfile(os.path.join(directory, entry))]
    return any(os.path.isfile(os.path.join(system, name)) for name in names for system in system_dirs)


def _include_flags():
    system_dirs = _system_include_dirs()
    dirs = sorted(d for d in glob.glob(os.path.join(PREFIX, 'include', '*'))
                  if os.path.isdir(d) and not _shadows_a_system_header(d, system_dirs))
    dirs.append(os.path.join(PREFIX, 'include'))
    dirs += [d for d in ('/usr/include/eigen3', '/usr/include/opencv4', '/usr/include/bullet')
             if os.path.isdir(d)]
    flags = []
    for directory in dirs:
        flags += ['-isystem', directory]
    return flags


def _cartesian_body():
    block = _one('manipulation.md', 'cpp', 'Plan a Cartesian (straight-line) path')
    code = block.code
    humble_call = re.search(r'//.*?(computeCartesianPath\([^)]*\))', code)
    start = code.index('move_group.computeCartesianPath(')
    end = code.index(');', start) + 2
    humble = code[:start] + 'move_group.' + humble_call.group(1) + ';' + code[end:]
    wrap = ('%s\nvoid plan(moveit::planning_interface::MoveGroupInterface & move_group,\n'
            '          const geometry_msgs::msg::Pose & current_pose) {\n%%s\n}\n' % _MGI_INCLUDES)
    return block, wrap % code, wrap % humble


def _cpp_units():
    """(name, where, language, source, expect) for this distro. expect is True for a unit that
    compiles, else the text its compile error has to name."""
    units = []
    for name, file, marker in (('cloud_to_map', 'sensor-integration.md', 'class CloudToMap'),
                               ('rgbd', 'perception.md', 'class RGBDProcessor')):
        block = _one(file, 'cpp', marker)
        units.append((name, block.where, 'c++', block.code, True))

    block = _one('communication.md', 'cpp', 'message_filters::Subscriber<Image>')
    includes = [line for line in block.code.splitlines() if line.startswith('#include')]
    body = [line for line in block.code.splitlines() if not line.startswith('#include')]
    units.append(('communication', block.where, 'c++', '\n'.join(
        ['#include <rclcpp/rclcpp.hpp>', '#include <sensor_msgs/msg/image.hpp>',
         '#include <sensor_msgs/msg/camera_info.hpp>'] + includes
        + ['using sensor_msgs::msg::Image;', 'using sensor_msgs::msg::CameraInfo;',
           'struct MyNode : rclcpp::Node {', '  MyNode();',
           '  void synced_callback(const Image::ConstSharedPtr &, const CameraInfo::ConstSharedPtr &) {}',
           '};', 'MyNode::MyNode() : rclcpp::Node("n") {'] + body + ['}']), True))

    block = _one('sensor-integration.md', 'cpp', 'diagnostic_updater')
    units.append(('diagnostics', block.where, 'c++', '#include <rclcpp/rclcpp.hpp>\n'
                  '#include <sensor_msgs/msg/laser_scan.hpp>\n' + block.code, True))

    block = _one('message-types.md', 'cpp', 'joint_1')
    units.append(('joint_state', block.where, 'c++',
                  '#include <rclcpp/rclcpp.hpp>\n#include <sensor_msgs/msg/joint_state.hpp>\n'
                  'struct Harness : rclcpp::Node {\n  Harness() : rclcpp::Node("h") {}\n'
                  '  void on_joint_state(const sensor_msgs::msg::JointState::ConstSharedPtr msg) {\n%s\n  }\n};\n'
                  % block.code.split('// BAD')[0], True))

    block = _one('manipulation.md', 'cpp', 'TimeOptimalTrajectoryGeneration')
    includes = '\n'.join(line for line in block.code.splitlines() if line.startswith('#include'))
    body = '\n'.join(line for line in block.code.splitlines() if not line.startswith('#include'))
    units.append(('time_parameterization', block.where, 'c++', '%s\n%s\nvoid f(\n'
                  '  moveit::planning_interface::MoveGroupInterface & move_group,\n'
                  '  moveit_msgs::msg::RobotTrajectory & trajectory, double path_tolerance,\n'
                  '  double max_velocity_scaling, double max_acceleration_scaling) {\n%s\n}\n'
                  % (includes, _MGI_INCLUDES, body), True))

    block, current, humble = _cartesian_body()
    if DISTRO == 'humble':
        # The block is the Jazzy+ form; Humble must reject it and accept the form its comment gives.
        units.append(('cartesian_jazzy_form_on_humble', block.where, 'c++', current, 'computeCartesianPath'))
        units.append(('cartesian_humble_form', block.where, 'c++', humble, True))
    else:
        units.append(('cartesian', block.where, 'c++', current, True))
        block = _one('manipulation.md', 'cpp', 'void pick(')
        units.append(('pick', block.where, 'c++', _MGI_INCLUDES + _PSI_INCLUDES
                      + 'extern geometry_msgs::msg::Pose object_pose;\n'
                      'extern moveit::planning_interface::PlanningSceneInterface psi;\n'
                      'extern moveit_msgs::msg::AttachedCollisionObject attached_object;\n' + block.code, True))

    imu = _one('micro-ros.md', 'c', 'define RCSOFTCHECK')
    checks = [line for line in join_continuations(imu.code).splitlines() if line.startswith('#define RC')]
    twist = _one('micro-ros.md', 'c', 'void enforce_cmd_timeout')
    setup = _one('micro-ros.md', 'c', 'rclc_executor_add_subscription')
    units.append(('micro_ros_subscriber', setup.where, 'c', '\n'.join(
        ['#include <stdio.h>', '#include <rcl/rcl.h>', '#include <rcl/error_handling.h>',
         '#include <rclc/rclc.h>', '#include <rclc/executor.h>',
         '#include <stdint.h>', '#define pdMS_TO_TICKS(ms) (ms)', 'void vTaskDelay(uint32_t ticks);',
         'void set_motor_speeds(double linear, double angular);',
         'static void error_loop(void) { for (;;) { } }'] + checks
        + [twist.code, 'void setup(rcl_node_t node, rclc_support_t support, rcl_allocator_t allocator)',
           '{', setup.code, '}']), True))
    return units


def _error_naming(text, stderr):
    """The compile error that names *text*; None when the compiler failed for anything else."""
    return next((line for line in stderr.splitlines() if re.search(r'\berror: .*' + re.escape(text), line)), None)


def _compile(unit, flags, workdir):
    name, where, language, source, expect = unit
    path = os.path.join(workdir, name + ('.c' if language == 'c' else '.cpp'))
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write(source)
    if language == 'c':
        command = ['gcc', '-std=gnu11']
    else:
        command = ['g++', '-std=c++20' if DISTRO in ('lyrical', 'rolling') else '-std=c++17']
    command += ['-fsyntax-only', '-Werror=deprecated-declarations'] + flags + [path]
    start = time.monotonic()
    result = subprocess.run(command, capture_output=True, text=True, timeout=120)
    ok = result.returncode == 0
    print('%-32s %-28s %s in %.1fs' % (name, where, 'compiled' if ok else 'rejected', time.monotonic() - start))
    if ok and expect is True:
        return None
    reason = None if ok or expect is True else _error_naming(expect, result.stderr)
    if reason is None:
        return '%s (%s): expected %s on %s\n%s' % (
            name, where, 'success' if expect is True else 'a compile error that names %s' % expect, DISTRO,
            result.stderr[-3000:])
    print('%-32s %s' % (name, reason))
    return None


def check_compile():
    require(_COMPILE_PACKAGES)
    failures = _python_names()
    for tool in ('gcc', 'g++'):
        if shutil.which(tool) is None:
            failures.append('%s is not installed in the reference image' % tool)
            return failures
    flags = _include_flags()
    workdir = tempfile.mkdtemp(prefix='reference_5c_')
    try:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(4, os.cpu_count() or 1)) as pool:
            results = list(pool.map(lambda unit: _compile(unit, flags, workdir), _cpp_units()))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return failures + [r for r in results if r]


CHECKS = {'nav2': check_nav2, 'tf': check_tf, 'compile': check_compile}


def main(argv):
    if len(argv) != 2 or argv[1] not in CHECKS:
        sys.exit('usage: check_reference_5c.py {%s}' % '|'.join(sorted(CHECKS)))
    if not DISTRO:
        sys.exit('ROS_DISTRO is not set')
    failures = CHECKS[argv[1]]()
    for failure in failures:
        print('FAIL: ' + failure)
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
