#!/usr/bin/env python3
"""Tier B node gate for 5b: command-limit defaults on mock hardware (no device).

references/hardware-interface.md says that the controller_manager limiter is off by
default on Jazzy (enforce_command_limits: false), on by default from Kilted, absent on
Humble; that it uses the URDF <limit> of revolute joints; and that a continuous joint
is bounded only by command interface min/max. This runs mock_components/GenericSystem
with three position joints and commands 2.0 rad to each:

  j_revolute            URDF revolute, <limit lower=-1 upper=1>
  j_continuous          URDF continuous, no interface min/max
  j_continuous_bounded  URDF continuous, command interface min -1 / max 1

GenericSystem mirrors the (limited) command into the position state, so
/joint_states shows what the limiter let through.
"""

import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

DISTRO = os.environ.get('ROS_DISTRO', '')
PREFIX = Path('/opt/ros') / DISTRO
UNRELEASED = Path(os.environ.get('GATE_UNRELEASED', '/opt/ros2-test-unreleased.txt'))
JOINTS = ['j_revolute', 'j_continuous', 'j_continuous_bounded']
COMMAND = 2.0

URDF = '''<?xml version="1.0"?>
<robot name="limits_probe">
  <link name="base"/><link name="l1"/><link name="l2"/><link name="l3"/>
  <joint name="j_revolute" type="revolute">
    <parent link="base"/><child link="l1"/><axis xyz="0 0 1"/>
    <limit lower="-1.0" upper="1.0" velocity="1000.0" effort="10.0"/>
  </joint>
  <joint name="j_continuous" type="continuous">
    <parent link="base"/><child link="l2"/><axis xyz="0 0 1"/>
    <limit velocity="1000.0" effort="10.0"/>
  </joint>
  <joint name="j_continuous_bounded" type="continuous">
    <parent link="base"/><child link="l3"/><axis xyz="0 0 1"/>
    <limit velocity="1000.0" effort="10.0"/>
  </joint>
  <ros2_control name="limits_probe" type="system">
    <hardware><plugin>mock_components/GenericSystem</plugin></hardware>
    <joint name="j_revolute">
      <command_interface name="position"/>
      <state_interface name="position"><param name="initial_value">0.0</param></state_interface>
    </joint>
    <joint name="j_continuous">
      <command_interface name="position"/>
      <state_interface name="position"><param name="initial_value">0.0</param></state_interface>
    </joint>
    <joint name="j_continuous_bounded">
      <command_interface name="position">
        <param name="min">-1.0</param>
        <param name="max">1.0</param>
      </command_interface>
      <state_interface name="position"><param name="initial_value">0.0</param></state_interface>
    </joint>
  </ros2_control>
</robot>
'''

PARAMS = '''controller_manager:
  ros__parameters:
    update_rate: 100
    joint_state_broadcaster:
      type: joint_state_broadcaster/JointStateBroadcaster
    forward_position_controller:
      type: forward_command_controller/ForwardCommandController
forward_position_controller:
  ros__parameters:
    joints: [j_revolute, j_continuous, j_continuous_bounded]
    interface_name: position
'''


def ros2_control_major():
    manifest = PREFIX / 'share/controller_manager/package.xml'
    if not manifest.is_file():
        for package in ('controller-manager', 'forward-command-controller', 'joint-state-broadcaster'):
            apt = 'ros-%s-%s' % (DISTRO, package)
            if UNRELEASED.is_file() and apt in UNRELEASED.read_text().split():
                print('SKIP: unreleased %s' % apt)
                sys.exit(77)
        print('FAIL: controller_manager is not installed and not recorded as unreleased')
        sys.exit(1)
    version = ET.parse(manifest).getroot().findtext('version')
    print('controller_manager %s' % version)
    return int(version.split('.')[0])


def expected(major):
    """Values reaching the mock hardware, per the reference's limiter table."""
    if major < 4:          # Humble: no controller_manager limiter
        return {'j_revolute': 2.0, 'j_continuous': 2.0, 'j_continuous_bounded': 2.0}, None
    if major == 4:         # Jazzy: limiter available, enforce_command_limits false
        return ({'j_revolute': 2.0, 'j_continuous': 2.0, 'j_continuous_bounded': 2.0},
                'Enforcing command limits is disabled')
    return ({'j_revolute': 1.0, 'j_continuous': 2.0, 'j_continuous_bounded': 1.0},
            'Enforcing command limits is enabled')


def main():
    if not DISTRO or not PREFIX.is_dir():
        print('FAIL: source a ROS distribution first')
        return 1
    major = ros2_control_major()
    want, log_line = expected(major)
    import rclpy
    from rclpy.qos import DurabilityPolicy, QoSProfile
    from sensor_msgs.msg import JointState
    from std_msgs.msg import Float64MultiArray, String

    work = Path(tempfile.mkdtemp(prefix='5b-control-'))
    (work / 'params.yaml').write_text(PARAMS)
    # Cyclone DDS: in the Lyrical test image the pre-baked service_msgs Fast DDS
    # typesupport predates the released controller_manager_msgs, and the spawner
    # aborts with an undefined has_buffer_fields_* symbol. The limiter under test
    # does not depend on the middleware.
    env = dict(os.environ, ROS_DOMAIN_ID=os.environ.get('GATE_DOMAIN_ID', '61'),
               RMW_IMPLEMENTATION='rmw_cyclonedds_cpp')
    os.environ.update(ROS_DOMAIN_ID=env['ROS_DOMAIN_ID'], RMW_IMPLEMENTATION=env['RMW_IMPLEMENTATION'])
    log = open(work / 'cm.log', 'w+')
    manager = subprocess.Popen(
        ['ros2', 'run', 'controller_manager', 'ros2_control_node', '--ros-args',
         '--params-file', str(work / 'params.yaml')],
        stdout=log, stderr=subprocess.STDOUT, env=env, start_new_session=True)
    rclpy.init()
    node = rclpy.create_node('limits_probe_driver')
    latched = QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL)
    description = String(data=URDF)
    # Humble subscribes to ~/robot_description, Jazzy and later to /robot_description.
    for topic in ('/robot_description', '/controller_manager/robot_description'):
        node.create_publisher(String, topic, latched).publish(description)
    states = {}

    def on_state(message):
        states.update(zip(message.name, message.position))

    node.create_subscription(JointState, '/joint_states', on_state, 10)
    command = node.create_publisher(Float64MultiArray, '/forward_position_controller/commands', 10)
    try:
        for controller in ('joint_state_broadcaster', 'forward_position_controller'):
            spawned = subprocess.run(
                ['ros2', 'run', 'controller_manager', 'spawner', controller,
                 '--controller-manager', '/controller_manager',
                 '--controller-manager-timeout', '15',
                 '--param-file', str(work / 'params.yaml')],
                capture_output=True, text=True, timeout=30, env=env)
            print(spawned.stdout[-500:] + spawned.stderr[-500:])
            if spawned.returncode != 0:
                print('FAIL: spawner %s exited %d' % (controller, spawned.returncode))
                log.flush()
                log.seek(0)
                print(log.read()[-3000:])
                return 1
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:   # settle: the limiter may step per cycle
            command.publish(Float64MultiArray(data=[COMMAND] * len(JOINTS)))
            rclpy.spin_once(node, timeout_sec=0.1)
        got = {j: states.get(j) for j in JOINTS}
        print('commanded %.1f, joint_states %r, expected %r' % (COMMAND, got, want))
        ok = all(got[j] is not None and abs(got[j] - want[j]) < 1e-6 for j in JOINTS)
        log.flush()
        log.seek(0)
        text = log.read()
        if log_line is not None and log_line not in text:
            print('FAIL: controller_manager did not log %r' % log_line)
            ok = False
        if log_line is None and 'Enforcing command limits' in text:
            print('FAIL: Humble controller_manager logged a command-limit mode')
            ok = False
        if not ok:
            print(text[-3000:])
        return 0 if ok else 1
    finally:
        node.destroy_node()
        rclpy.shutdown()
        os.killpg(manager.pid, signal.SIGINT)
        try:
            manager.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(manager.pid, signal.SIGKILL)
        log.close()


if __name__ == '__main__':
    sys.exit(main())
