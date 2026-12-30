#!/usr/bin/env python3
"""Tier B node gate for the deployment, testing, rosbag2 and simulation references.

Runs the documented examples on real ROS 2 against isolated mock graphs only:
a relay node fed from a bag, mock_components hardware, a mock odometry node and
a mock lifecycle node. No device, no simulator, no real robot. Software timeouts
here bound the test run; they are not a hardware safety mechanism.

Every step runs in its own process group with its own limit (STEPS). On a
timeout the group gets SIGTERM, then SIGKILL after STEP_GRACE_S. The gate limit
in tests/reference_gates/5d-deploy-testing.sh covers the sum of the step limits
and graces plus process start-up (pinned in tests/test_ros2_ci.py).
"""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests.doc_fences import fences  # noqa: E402
from tests.gate_isolation import refused  # noqa: E402

STEP_GRACE_S = 3
# (name, limit seconds). Literal values: tests/test_ros2_ci.py reads them.
STEPS = (
    ('bag_regression_block', 30),
    ('bag_regression_recorder_killed', 25),
    ('controller_loading_root', 20),
    ('controller_loading_namespaced', 20),
    ('sim_motion_mock_odometry', 24),
    ('health_monitor_sim_time', 15),
    ('lifecycle_get_and_list', 15),
    ('bag_files_offline', 12),
)


def _fence(name, lang, *needles):
    found = [f for f in fences(lang, files=[name]) if all(n in f.code for n in needles)]
    if len(found) != 1:
        raise SystemExit(f'{name}: expected one {lang} fence with {needles}, found {len(found)}')
    return found[0].code


def _spawn(cmd, **kwargs):
    """A child in this step's process group, so the step's group kill also reaches it."""
    return subprocess.Popen(cmd, **kwargs)


def _stop(proc, grace=2.0):
    """Stop a child this step started, by its own PID, bounded; reaped exactly once."""
    if proc.poll() is None:
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


# One name per message, in the order they are written: a lost, a repeated and a moved
# message can be told apart. No more of them than the queue depth of play, relay and
# recorder (10), so that a stalled process does not make a KEEP_LAST queue drop one.
INPUT_PAYLOADS = tuple(f'sample {i}' for i in range(10))


def _write_input_bag(path, topic='/input_topic', payloads=INPUT_PAYLOADS):
    """A bag with std_msgs/String on topic, written without offered QoS (plays RELIABLE)."""
    import rosbag2_py
    from rclpy.serialization import serialize_message
    from std_msgs.msg import String
    writer = rosbag2_py.SequentialWriter()
    writer.open(rosbag2_py.StorageOptions(uri=str(path)),
                rosbag2_py.ConverterOptions(input_serialization_format='cdr', output_serialization_format='cdr'))
    try:
        meta = rosbag2_py.TopicMetadata(name=topic, type='std_msgs/msg/String', serialization_format='cdr')
    except TypeError:
        meta = rosbag2_py.TopicMetadata(id=0, name=topic, type='std_msgs/msg/String', serialization_format='cdr')
    writer.create_topic(meta)
    for i, payload in enumerate(payloads):
        msg = String()
        msg.data = payload
        writer.write(topic, serialize_message(msg), 1_000_000_000 + i * 100_000_000)
    del writer


def _read_payloads(path, topic):
    """The std_msgs/String payloads of topic in a bag, in the order the bag returns them."""
    import rosbag2_py
    from rclpy.serialization import deserialize_message
    from std_msgs.msg import String
    reader = rosbag2_py.SequentialReader()
    reader.open(rosbag2_py.StorageOptions(uri=str(path)),
                rosbag2_py.ConverterOptions(input_serialization_format='cdr', output_serialization_format='cdr'))
    read = getattr(reader, 'read_next_ext', None) or reader.read_next
    payloads = []
    while reader.has_next():
        name, data = read()[:2]
        if name == topic:
            payloads.append(deserialize_message(data, String).data)
    return payloads


def payload_difference(sent, received):
    """How received differs from sent (distinct payloads), in words; '' only when count and order are the same."""
    sent, received = list(sent), list(received)
    if received == sent:
        return ''
    counts = Counter(received)
    parts = [f'{len(received)} messages for {len(sent)} sent']
    for word, payloads in (('lost', [p for p in sent if p not in counts]),
                           ('repeated', [p for p in sent if counts[p] > 1]),
                           ('never sent', [p for p in counts if p not in sent])):
        if payloads:
            parts.append(f'{word}: ' + ', '.join(map(repr, payloads)))
    first_seen = [p for p in counts if p in sent]  # a Counter keeps the order of first occurrence
    for wanted, found in zip([p for p in sent if p in counts], first_seen):
        if wanted != found:
            parts.append(f'order changed: {found!r} came before {wanted!r}')
            break
    return '; '.join(parts)


# The input is subscribed before the output is advertised: the block starts play once its
# recorder has found /output_topic, and by then the relay's subscription exists.
RELAY = textwrap.dedent('''
    import rclpy
    from std_msgs.msg import String
    rclpy.init()
    node = rclpy.create_node('relay_under_test')
    node.create_subscription(String, '/input_topic', lambda msg: pub.publish(msg), 10)
    pub = node.create_publisher(String, '/output_topic', 10)
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
''')


def _bag_block_run(work, extra_path=None):
    """Start the testing.md CI block in work/ beside decoys and a relay; return (block, decoys, relay)."""
    code = _fence('testing.md', 'bash', 'ros2 bag record', 'ros2 bag play')
    (work / 'block.sh').write_text(code)
    _write_input_bag(work / 'input_bag')
    decoys = [_spawn([sys.executable, '-c', 'import time; time.sleep(120)', 'ros2', 'bag', 'record',
                      '--node-name', name]) for name in ('regression_recorder_ci_old', 'regression_recorder_ci')]
    relay = _spawn([sys.executable, '-c', RELAY])
    env = dict(os.environ, OUTPUT_DRAIN_S='1')
    if extra_path:
        env['PATH'] = f'{extra_path}{os.pathsep}{env["PATH"]}'
    try:
        block = _spawn(['bash', str(work / 'block.sh')], cwd=work, env=env)
        return block, decoys, relay
    except Exception:
        for p in decoys + [relay]:
            _stop(p)
        raise


def step_bag_regression_block():
    work = Path(tempfile.mkdtemp(prefix='c5d-bag-'))
    block, decoys, relay = _bag_block_run(work)
    try:
        rc = block.wait()
        alive = [p.poll() is None for p in decoys]
    finally:
        _stop(block)
        for p in decoys + [relay]:
            _stop(p)
    assert rc == 0, f'block exited {rc}'
    assert all(alive), 'the block stopped a process it did not start'
    assert (work / 'test_output' / 'metadata.yaml').is_file(), 'no finalized output bag'
    difference = payload_difference(INPUT_PAYLOADS, _read_payloads(work / 'test_output', '/output_topic'))
    assert not difference, f'/output_topic is not /input_topic: {difference}'
    print(f'bag_regression_block: rc 0, {len(INPUT_PAYLOADS)} output messages in input order, decoys untouched')


SHIM = '''#!/bin/bash
# Records the recorder PID and play start, then runs the real ros2.
if [[ "$1 $2" == "bag record" ]]; then echo $$ > "$C5D_STATE/recorder.pid"; fi
if [[ "$1 $2" == "bag play" ]]; then touch "$C5D_STATE/play.started"; fi
exec "$C5D_REAL_ROS2" "$@"
'''


def step_bag_regression_recorder_killed():
    work = Path(tempfile.mkdtemp(prefix='c5d-bagkill-'))
    bindir = work / 'bin'
    bindir.mkdir()
    (bindir / 'ros2').write_text(SHIM)
    (bindir / 'ros2').chmod(0o755)
    os.environ['C5D_STATE'] = str(work)
    os.environ['C5D_REAL_ROS2'] = shutil.which('ros2')
    block, decoys, relay = _bag_block_run(work, extra_path=bindir)
    try:
        deadline = time.monotonic() + 15
        while not (work / 'play.started').exists() and block.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (work / 'play.started').exists(), f'play never started (block rc {block.poll()})'
        recorder = int((work / 'recorder.pid').read_text())
        os.kill(recorder, signal.SIGKILL)  # the recorder this run started, by its own PID
        rc = block.wait(timeout=15)
        alive = [p.poll() is None for p in decoys]
    finally:
        _stop(block)
        for p in decoys + [relay]:
            _stop(p)
    assert rc == 137, f'a recorder killed mid-run must fail the block with 137, got {rc}'
    assert all(alive), 'the block stopped a process it did not start'
    print('bag_regression_recorder_killed: rc 137 preserved, decoys untouched')


URDF = '''<?xml version="1.0"?>
<robot name="mock_robot">
  <link name="base_link"/>
  <link name="wheel"/>
  <joint name="joint1" type="continuous">
    <parent link="base_link"/><child link="wheel"/><axis xyz="0 0 1"/>
  </joint>
  <ros2_control name="MockSystem" type="system">
    <hardware><plugin>mock_components/GenericSystem</plugin></hardware>
    <joint name="joint1">
      <command_interface name="velocity"/>
      <state_interface name="position"/>
      <state_interface name="velocity"/>
    </joint>
  </ros2_control>
</robot>
'''
CONTROLLERS = '''/**/controller_manager:
  ros__parameters:
    update_rate: 50
    joint_state_broadcaster:
      type: joint_state_broadcaster/JointStateBroadcaster
'''


def _judge_launch_test(returncode, out, report):
    """launch_test exits 0 for a skipped test and for no test at all: its JUnit report has to hold
    the documented test once, and hold it as passed. Two launches give two cases of one name. A
    skipped subTest leaves no mark on its case, only in the counters of the suite."""
    assert returncode == 0, out[-3000:]
    try:
        root = ET.parse(report).getroot()
    except (OSError, ET.ParseError) as error:
        raise AssertionError(f'no readable report of launch_test: {error}\n{out[-3000:]}') from error
    cases = [(case.get('name'), [child.tag for child in case]) for case in root.iter('testcase')]
    counters = {kind: suite.get(kind) for suite in root.iter('testsuite')
                for kind in ('failures', 'errors', 'skipped') if suite.get(kind) != '0'}
    assert cases == [('test_joint_state_broadcaster_active', [])] and not counters, \
        f'launch_test ran {cases} {counters}\n{out[-3000:]}'


def _controller_loading(namespace):
    code = _fence('testing.md', 'python', 'test_joint_state_broadcaster_active')
    assert "NAMESPACE = ''" in code
    work = Path(tempfile.mkdtemp(prefix='c5d-ctl-'))
    (work / 'mock_robot.urdf.xacro').write_text(URDF)
    (work / 'test_controllers.yaml').write_text(CONTROLLERS)
    (work / 'test_controller_loading.launch.py').write_text(
        code.replace("NAMESPACE = ''", f'NAMESPACE = {namespace!r}', 1))
    report = work / 'junit.xml'
    proc = _spawn(['launch_test', '--junit-xml', str(report), str(work / 'test_controller_loading.launch.py')],
                  cwd=work, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        out, _ = proc.communicate()
    finally:
        _stop(proc)
    _judge_launch_test(proc.returncode, out, report)
    print(f'controller_loading namespace={namespace!r}: launch_test ran its test and passed')


def step_controller_loading_root():
    _controller_loading('')


def step_controller_loading_namespaced():
    _controller_loading('robot_1')


MOCK_ODOM = textwrap.dedent('''
    import math, sys
    import rclpy
    from geometry_msgs.msg import Twist
    from nav_msgs.msg import Odometry
    x, yaw, moves = 2.0, math.pi, sys.argv[1] == 'moves'
    rclpy.init()
    node = rclpy.create_node('mock_odometry')
    pub = node.create_publisher(Odometry, '/odom', 10)
    cmd = [0.0]
    node.create_subscription(Twist, '/cmd_vel', lambda m: cmd.__setitem__(0, m.linear.x), 10)
    def tick():
        global x
        if moves:
            x += cmd[0] * 0.05 * math.cos(yaw)
        msg = Odometry()
        msg.header.stamp = node.get_clock().now().to_msg()
        msg.pose.pose.position.x = x
        msg.pose.pose.orientation.z = math.sin(yaw / 2)
        msg.pose.pose.orientation.w = math.cos(yaw / 2)
        pub.publish(msg)
    node.create_timer(0.05, tick)
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
''')


def _sim_motion(moves):
    import unittest
    code = _fence('simulation.md', 'python', 'class TestSimulation')
    ns = {'__name__': 'sim_motion_example'}
    exec(compile(code, 'simulation.md', 'exec'), ns)  # noqa: S102 - trusted repository example
    ns['BASELINE_TIMEOUT_S'], ns['COMMAND_TIMEOUT_S'] = 5.0, 4.0
    odom = _spawn([sys.executable, '-c', MOCK_ODOM, 'moves' if moves else 'still'])
    try:
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(ns['TestSimulation'])
        result = unittest.TestResult()
        suite.run(result)
    finally:
        _stop(odom)
    return result


def _judge_sim_motion(moving, still):
    """The one test runs both times: it passes when the robot moves, and fails for the missing
    motion when it stands still. An empty or skipped run is successful for unittest, and lost
    odometry or an error is a failure that says nothing about the motion."""
    assert moving.testsRun == 1 and not moving.skipped and moving.wasSuccessful(), \
        f'moving: ran {moving.testsRun}, {moving.skipped + moving.failures + moving.errors}'
    reasons = [text.rstrip() for _, text in still.failures]
    assert still.testsRun == 1 and not still.errors and len(reasons) == 1 \
        and reasons[0].endswith('robot did not move forward'), \
        f'still: ran {still.testsRun}, {still.skipped + still.failures + still.errors}'


def step_sim_motion_mock_odometry():
    _judge_sim_motion(_sim_motion(moves=True), _sim_motion(moves=False))
    print('sim_motion: heading pi from x0=2.0 passes when moving, fails when still')


SENSORS = textwrap.dedent('''
    import rclpy
    from rclpy.qos import qos_profile_sensor_data
    from rosgraph_msgs.msg import Clock
    from sensor_msgs.msg import JointState, LaserScan
    rclpy.init()
    node = rclpy.create_node('mock_sensors')
    clock = node.create_publisher(Clock, '/clock', 10)
    joints = node.create_publisher(JointState, '/joint_states', 10)
    scan = node.create_publisher(LaserScan, '/scan', qos_profile_sensor_data)
    def tick():
        clock.publish(Clock())  # simulation paused at t = 0
        joints.publish(JointState())
        scan.publish(LaserScan())
    node.create_timer(0.05, tick)
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
''')


def step_health_monitor_sim_time():
    import rclpy
    from rclpy.executors import SingleThreadedExecutor
    from std_srvs.srv import Trigger
    code = _fence('deployment.md', 'python', 'class HealthMonitor')
    ns = {'__name__': 'health_monitor_example'}
    exec(compile(code, 'deployment.md', 'exec'), ns)  # noqa: S102 - trusted repository example
    rclpy.init(args=['--ros-args', '-p', 'use_sim_time:=true'])
    sensors = _spawn([sys.executable, '-c', SENSORS])
    monitor = ns['HealthMonitor']()
    client_node = rclpy.create_node('health_client')
    client = client_node.create_client(Trigger, 'health_check')
    executor = SingleThreadedExecutor()
    executor.add_node(monitor)
    executor.add_node(client_node)

    def call():
        assert client.wait_for_service(timeout_sec=3.0), 'health_check service missing'
        future = client.call_async(Trigger.Request())
        executor.spin_until_future_complete(future, timeout_sec=3.0)
        return future.result()

    try:
        deadline = time.monotonic() + 8.0  # discovery of the mock sensors, then fresh data
        healthy = call()
        while not healthy.success and time.monotonic() < deadline:
            end = time.monotonic() + 0.5
            while time.monotonic() < end:
                executor.spin_once(timeout_sec=0.05)
            healthy = call()
        _stop(sensors)
        end = time.monotonic() + 2.5
        while time.monotonic() < end:
            executor.spin_once(timeout_sec=0.05)
        stale = call()
    finally:
        _stop(sensors)
        executor.shutdown()
        rclpy.shutdown()
    assert healthy.success, healthy.message
    assert not stale.success and '/joint_states: timeout' in stale.message and '/scan: timeout' in stale.message, \
        stale.message
    print('health_monitor: healthy while publishing, timeouts reported while /clock is paused')


LIFECYCLE_NODE = textwrap.dedent('''
    import rclpy
    from rclpy.lifecycle import Node
    rclpy.init()
    node = Node('c5d_lifecycle_probe')
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
''')


def _ros2(*args, timeout=8):
    return subprocess.run(['ros2', *args], capture_output=True, text=True, timeout=timeout)


# Seconds of discovery for each attempt. ros2 waits 0.5 s by default, which is enough unless
# the first announcements get lost: Fast DDS repeats them after 3 s, so the second attempt
# waits longer than that. A verb discovers twice, once for the names and once for the answer.
DISCOVERY_S = ('0.5', '3.5')


def _answers(query):
    """Ask ros2 until the running node gives the expected answer, or the attempts are used up."""
    argv, expected = query
    for wait in DISCOVERY_S:
        got = _ros2(*argv, '--spin-time', wait, timeout=12)
        if got.returncode == 0 and re.search(expected, got.stdout, re.M):
            return
    raise AssertionError((argv, got.returncode, got.stdout + got.stderr))


def step_lifecycle_get_and_list():
    node = _spawn([sys.executable, '-c', LIFECYCLE_NODE])
    # Each --no-daemon call starts a fresh participant that has to discover the probe again.
    queries = [
        (('lifecycle', 'get', '--no-daemon'), r'^/c5d_lifecycle_probe: unconfigured \[1\]$'),
        (('lifecycle', 'list', '/c5d_lifecycle_probe', '--no-daemon'), r'^- configure \[1\]$'),
    ]
    try:
        # Both at once, so that a second attempt of each still fits the limit of the step.
        with ThreadPoolExecutor(len(queries)) as pool:
            list(pool.map(_answers, queries))
    finally:
        _stop(node)
    print('lifecycle: get without a node lists every lifecycle node; list <node> lists transitions')


def step_bag_files_offline():
    # Writing and reading bags loads the middleware (serialization), which does not
    # load on Rolling here: like the node steps, this runs where the gate runs.
    from tests import check_reference_tools_5d as tools
    tools.check_bags(Path(tempfile.mkdtemp(prefix='c5d-bags-')))


def run_step(name):
    globals()['step_' + name]()


def main():
    if refused():
        return 1
    if len(sys.argv) == 3 and sys.argv[1] == '--step':
        run_step(sys.argv[2])
        return 0
    if not shutil.which('ros2') or subprocess.run(['ros2', 'pkg', 'prefix', 'joint_state_broadcaster'],
                                                  capture_output=True).returncode != 0:
        print(f'SKIP: unreleased ros-{os.environ.get("ROS_DISTRO", "")}-joint-state-broadcaster')
        return 77  # accepted only when the image build recorded it as unreleased
    failed = []
    timings = {}
    current = []

    def on_term(signum, frame):
        # The outer gate timeout ends this checker: take the running step's group with it.
        for proc in current:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        os._exit(124)

    signal.signal(signal.SIGTERM, on_term)
    for name, limit in STEPS:
        start = time.monotonic()
        proc = subprocess.Popen([sys.executable, __file__, '--step', name], start_new_session=True)
        current[:] = [proc]
        try:
            rc = proc.wait(timeout=limit)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                rc = proc.wait(timeout=STEP_GRACE_S)
            except subprocess.TimeoutExpired:
                rc = 'timeout'
            rc = f'timed out after {limit}s ({rc})'
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
        timings[name] = round(time.monotonic() - start, 1)
        if rc != 0:
            failed.append(f'{name}: {rc}')
    print(json.dumps({'step_seconds': timings}))
    if failed:
        print('FAILED: ' + '; '.join(failed))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
