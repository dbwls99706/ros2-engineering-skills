"""The limiter gate and the isolation check, with simulated time, messages and processes.

No ROS process, node or publisher is started here. The control gate runs its own code on a
stand-in rclpy and subprocess; what real middleware and ros2_control do is judged by the same
code in the ROS containers.
"""

import array
import io
import os
from pathlib import Path
import re
import runpy
import shlex
import struct
import subprocess
import sys
from types import ModuleType, SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests import check_reference_5b_control as control  # noqa: E402
from tests import gate_isolation as isolation  # noqa: E402

NAN = float('nan')
NAMES = tuple(control.JOINTS)
LIMITED = [1.0, 2.0, 1.0]  # from Kilted: the URDF limit and the interface maximum hold
EPOCH = 1_798_000_000  # ROS time at simulated second 0


def joint_state(at, positions=LIMITED, names=NAMES, velocity=None, effort=None):
    """A JointState stamped *at*; joint_state_broadcaster fills what it does not know with NaN."""
    seconds, fraction = divmod(at, 1.0)
    blank = [NAN] * len(names)
    return SimpleNamespace(
        header=SimpleNamespace(stamp=SimpleNamespace(sec=EPOCH + int(seconds), nanosec=round(fraction * 1e9))),
        name=list(names), position=array.array('d', positions),
        velocity=array.array('d', blank if velocity is None else velocity),
        effort=array.array('d', blank if effort is None else effort))


class Robot:
    """Simulated time, and the manager and broadcaster that the gate believes it started."""

    def __init__(self, monkeypatch, tmp_path, major=5, publish=joint_state, dies_at=None, mode=None):
        self.now, self.first_command, self.started = 0.0, None, []
        robot = self
        prefix = tmp_path / 'opt'
        manifest = prefix / 'share/controller_manager/package.xml'
        manifest.parent.mkdir(parents=True)
        manifest.write_text('<package><version>%d.0.0</version></package>' % major)
        mode = {4: 'disabled', 5: 'enabled'}.get(major) if mode is None else mode

        class Manager:
            pid, returncode = 0, None

            def __init__(self, argv, stdout, **_):
                robot.started.append(argv)
                stdout.write('Enforcing command limits is %s\n' % mode if mode else 'started\n')

            def poll(self):
                self.returncode = -11 if dies_at is not None and robot.now >= dies_at else None
                return self.returncode

            def wait(self, timeout=None):
                return 0

        class Node:
            def create_publisher(self, _type, topic, _qos):
                robot.started.append(topic)

                def publish(_message):
                    if topic.endswith('/commands') and robot.first_command is None:
                        robot.first_command = robot.now
                return SimpleNamespace(publish=publish)

            def create_subscription(self, _type, _topic, callback, _qos):
                self.callback = callback

            def get_clock(self):
                nanoseconds = EPOCH * 10**9 + round(robot.now * 1e9)
                return SimpleNamespace(now=lambda: SimpleNamespace(nanoseconds=nanoseconds))

            def destroy_node(self):
                pass

        def spin_once(node, timeout_sec):
            robot.now += 0.05
            message = publish(robot.now)
            if message is not None:
                node.callback(message)

        def run(argv, **_):
            robot.started.append(argv)
            return subprocess.CompletedProcess(argv, 0, '', '')

        for name, names in {
                'rclpy': dict(init=lambda: robot.started.append('rclpy.init'), shutdown=lambda: None,
                              create_node=lambda name: Node(), spin_once=spin_once),
                'rclpy.qos': dict(QoSProfile=SimpleNamespace, DurabilityPolicy=SimpleNamespace(TRANSIENT_LOCAL=1)),
                'sensor_msgs': {}, 'sensor_msgs.msg': dict(JointState=None),
                'std_msgs': {}, 'std_msgs.msg': dict(String=SimpleNamespace, Float64MultiArray=SimpleNamespace),
        }.items():
            module = ModuleType(name)
            vars(module).update(names)
            monkeypatch.setitem(sys.modules, name, module)
        monkeypatch.setattr(control, 'DISTRO', 'simulated')
        monkeypatch.setattr(control, 'PREFIX', prefix)
        monkeypatch.setattr(control, 'subprocess', SimpleNamespace(
            Popen=Manager, run=run, STDOUT=None, TimeoutExpired=subprocess.TimeoutExpired))
        monkeypatch.setattr(control, 'time', SimpleNamespace(monotonic=lambda: robot.now))
        monkeypatch.setattr(control.tempfile, 'mkdtemp', lambda prefix: str(tmp_path))
        monkeypatch.setattr(control.os, 'killpg', self.killpg)
        monkeypatch.setattr(control.os, 'environ', dict(control.os.environ))
        monkeypatch.setattr(isolation, 'problem', lambda domain=None: None)
        self.dies_at = dies_at

    def killpg(self, _pid, _signal):
        if self.dies_at is not None and self.now >= self.dies_at:
            raise ProcessLookupError


def in_turn(*messages):
    """One of these after the other, for ever."""
    calls = iter(range(10**6))

    def publish(at):
        positions, names = messages[next(calls) % len(messages)]
        return joint_state(at, positions, names)
    return publish


def until(end, publish=joint_state):
    return lambda at: publish(at) if at < end else None


# --- the limiter gate (check_reference_5b_control) ---

@pytest.mark.parametrize('major, positions, mode, code', [
    (2, [2.0, 2.0, 2.0], '', 0),
    (4, [2.0, 2.0, 2.0], 'disabled', 0),
    (5, LIMITED, 'enabled', 0),
    (2, LIMITED, '', 1),
    (4, LIMITED, 'disabled', 1),
    (5, [2.0, 2.0, 2.0], 'enabled', 1),
    (2, [2.0, 2.0, 2.0], 'disabled', 1),
    (4, [2.0, 2.0, 2.0], '', 1),
    (5, LIMITED, 'disabled', 1),
])
def test_limiter_values_and_log_line_per_ros2_control_major(monkeypatch, tmp_path, major, positions, mode, code):
    robot = Robot(monkeypatch, tmp_path, major, lambda at: joint_state(at, positions), mode=mode)
    assert control.main() == code
    assert robot.first_command is not None


@pytest.mark.parametrize('publish, reason', [
    (lambda at: None, 'no joint state from after the first command'),
    # Only old states, whenever they arrive: stamped before the command.
    (lambda at: joint_state(-0.01), 'no joint state from after the first command'),
    (in_turn(*(([value], [name]) for value, name in zip(LIMITED, NAMES))), 'no j_continuous'),
    (in_turn((LIMITED, NAMES), ([1.0], ['j_revolute'])), 'no j_continuous'),
    (lambda at: joint_state(at, [9.0, *LIMITED], ['j_revolute', *NAMES]), 'duplicate names'),
    (lambda at: joint_state(at, LIMITED[:2]), '2 positions for 3 names'),
    (lambda at: joint_state(at, [*LIMITED, 1.0]), '4 positions for 3 names'),
    (lambda at: joint_state(at, []), '0 positions for 3 names'),
    (lambda at: joint_state(at, velocity=[0.0]), '1 velocity values for 3 names'),
    (lambda at: joint_state(at, effort=[0.0] * 4), '4 effort values for 3 names'),
    (lambda at: joint_state(at, [1.0, NAN, 1.0]), 'not finite'),
    (lambda at: joint_state(at, [1.0, float('inf'), 1.0]), 'not finite'),
    (until(0.1), 'the last joint state is 4.0 s old'),
    (until(2.5), 'the last joint state is 1.6 s old'),
    # The right values, and then other ones.
    (lambda at: joint_state(at, LIMITED if at < 3.5 else [2.0, 2.0, 2.0]), 'the limiter let other values'),
], ids=['none', 'only-before-the-command', 'one-joint-per-message', 'partial-between-complete', 'duplicate-name',
        'short-position', 'long-position', 'empty-position', 'short-velocity', 'long-effort', 'nan', 'inf',
        'one-state-then-silence', 'silence-while-settling', 'changes-at-the-end'])
def test_limiter_gate_needs_complete_fresh_states_after_the_command(monkeypatch, tmp_path, capsys, publish, reason):
    Robot(monkeypatch, tmp_path, publish=publish)
    assert control.main() == 1
    assert reason in capsys.readouterr().out


@pytest.mark.parametrize('publish', [
    # The start values until the limiter has settled, joints in another order beside a fourth one,
    # no velocity or effort at all, and a short pause at the end.
    lambda at: joint_state(at, LIMITED if at > 1.0 else [0.0, 0.0, 0.0]),
    lambda at: joint_state(at, [1.0, NAN, 2.0, 1.0], ['j_continuous_bounded', 'gripper', *NAMES[1::-1]]),
    lambda at: joint_state(at, velocity=[], effort=[]),
    until(3.5),
], ids=['settles', 'other-order-and-joint', 'position-only', 'short-pause'])
def test_limiter_gate_accepts_what_a_broadcaster_may_send(monkeypatch, tmp_path, capsys, publish):
    Robot(monkeypatch, tmp_path, publish=publish)
    assert control.main() == 0, capsys.readouterr().out


@pytest.mark.parametrize('dies_at', [0.1, 3.9])
def test_limiter_gate_fails_when_the_manager_ends_early(monkeypatch, tmp_path, capsys, dies_at):
    Robot(monkeypatch, tmp_path, publish=joint_state, dies_at=dies_at)  # states keep coming
    assert control.main() == 1
    assert 'the controller_manager ended early (exit -11)' in capsys.readouterr().out


# --- the isolation check (gate_isolation) ---

def container(monkeypatch, tmp_path, up=(), mark=True, devices=(), udp=()):
    """What the check sees: interfaces, the container mark, device files and open UDP ports."""
    for name in (['mark'] if mark else []) + list(devices):
        (tmp_path / name).touch()
    (tmp_path / 'udp').write_text('  sl  local_address rem_address\n' + ''.join(
        '  %d: 0100007F:%04X 00000000:0000 07\n' % (row, port) for row, port in enumerate(udp)))
    monkeypatch.setattr(isolation, 'interfaces_up', lambda: list(up))
    monkeypatch.setattr(isolation, 'CONTAINER_MARKS', ('/nonexistent', str(tmp_path / 'mark')))
    monkeypatch.setattr(isolation, 'DEVICES', [
        str(tmp_path / os.path.basename(pattern)) for pattern in isolation.DEVICES])
    monkeypatch.setattr(isolation, 'UDP_TABLES', (str(tmp_path / 'udp'), '/nonexistent'))


@pytest.mark.parametrize('seen, reason', [
    ({}, None),
    ({'up': ['eth0']}, 'eth0'),
    ({'up': ['can0']}, 'can0'),
    ({'mark': False}, 'not a container'),
    ({'devices': ['ttyUSB0']}, 'ttyUSB0'),
    ({'devices': ['ttyS0']}, 'ttyS0'),
    ({'udp': [7400 + 250 * 61, 7410 + 250 * 61]}, 'domain 61 (UDP 22650, 22660)'),
    ({'udp': [7400 + 250 * 60 + 249, 7400 + 250 * 62, 45000]}, None),
], ids=['isolated', 'network', 'can', 'no-container', 'usb-serial', 'serial-port', 'same-domain', 'other-domains'])
def test_isolation_is_judged_by_what_the_process_can_see(monkeypatch, tmp_path, capsys, seen, reason):
    monkeypatch.setenv('ROS_LOCALHOST_ONLY', '1')  # and no variable changes the result
    container(monkeypatch, tmp_path, **seen)
    assert isolation.refused(61) is (reason is not None)
    printed = capsys.readouterr().out
    assert (reason in printed and 'would still be reachable' in printed) if reason else not printed


@pytest.mark.parametrize('suite', ['reference', 'core'])
def test_the_refusal_names_the_command_of_the_suite(monkeypatch, tmp_path, capsys, suite):
    container(monkeypatch, tmp_path, up=['eth0'])
    assert isolation.refused(suite=suite)
    assert f'Run it with: ROS_TEST_SUITE={suite} bash tests/run_ros2_tests.sh DISTRO ' in capsys.readouterr().out


def test_only_interfaces_that_are_up_count_and_loopback_does_not(monkeypatch):
    flags = {'lo': 0x49, 'eth0': 0x1043, 'can0': 0xc1, 'tunl0': 0x80, 'renamed-loopback': 0x9}
    monkeypatch.setattr(isolation.socket, 'if_nameindex', lambda: list(enumerate(flags, 1)))
    monkeypatch.setattr(isolation.fcntl, 'ioctl', lambda _socket, _request, name: name[:16] + struct.pack(
        'H22x', flags[name[:16].rstrip(b'\0').decode()]))
    assert isolation.interfaces_up() == ['eth0', 'can0']


def test_limiter_gate_starts_nothing_without_isolation(monkeypatch, tmp_path, capsys):
    robot = Robot(monkeypatch, tmp_path)
    asked = []
    monkeypatch.setattr(isolation, 'problem', lambda domain=None: asked.append(domain) or 'simulated')
    monkeypatch.setenv('GATE_DOMAIN_ID', '62')
    assert control.main() == 1
    assert robot.started == [] and robot.first_command is None and asked == [62]
    assert 'FAIL: not started, simulated.' in capsys.readouterr().out


def node_gates():
    """argv of every gate that the reference suite declares as one that creates a node."""
    found = []
    for path in sorted((ROOT / 'tests/reference_gates').glob('*.sh')):
        for _, command in re.findall(r'^gate_or_skip (\S+) node \d+ (.*)$', path.read_text(), re.M):
            words = shlex.split(command.replace('$ROOT/', ''))
            found.append(words[words.index('python3') + 1:])
    return found


@pytest.mark.parametrize('argv', node_gates(), ids=' '.join)
def test_every_node_gate_refuses_a_direct_run_before_it_starts_anything(monkeypatch, argv):
    def started(*args, **_):
        raise AssertionError('started %r' % (args,))
    monkeypatch.setattr(isolation, 'problem', lambda domain=None: 'simulated')
    monkeypatch.setattr(subprocess, 'Popen', started)  # run() and check_output() use it too
    monkeypatch.setitem(sys.modules, 'rclpy', None)  # an import fails
    monkeypatch.setattr(sys, 'argv', argv)
    monkeypatch.setenv('ROS_DISTRO', 'jazzy')
    # The packages a gate looks for before it starts count as installed.
    monkeypatch.setattr('os.path.exists', lambda path: True)
    output = io.StringIO()
    output.reconfigure = lambda **_: None
    monkeypatch.setattr(sys, 'stdout', output)
    with pytest.raises(SystemExit) as stopped:
        runpy.run_path(str(ROOT / argv[0]), run_name='__main__')
    assert stopped.value.code == 1 and 'FAIL: not started, simulated.' in output.getvalue()
