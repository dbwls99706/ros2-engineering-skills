#!/usr/bin/env python3
"""Reference gates for the communication, executor, build and migration references.

    check_5a_reference.py tools          gate 5a-tools: installed tools and libraries, no node
    check_5a_reference.py prepare WS     gate 5a-build: write the colcon workspace and probes
    check_5a_reference.py graph WS       gate 5a-graph: creates nodes (EXCLUDED on Rolling)

Each check compares what the installed ROS release does with the fact the
references state (and the Tier A tests model). The examples come from the
reference fences, unchanged. Exit 0: every check held. Exit 1: a check failed.
Exit 77 with a first line "SKIP: import <module>": a tool-gate import failed on
Rolling and no other check failed.
"""

import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

try:
    from tests.doc_fences import brace_body, fences, strip_cpp
    from tests.gate_isolation import refused
except ImportError:  # run as a script: python3 tests/check_5a_reference.py
    from doc_fences import brace_body, fences, strip_cpp
    from gate_isolation import refused

FIXTURES = Path(__file__).resolve().parent / 'fixtures' / 'ros2_5a'
ASYNC_STUB = FIXTURES.parent / 'rclcpp_async_stub'
DISTRO = os.environ.get('ROS_DISTRO', '')


# ---------------------------------------------------------------- facts shared with Tier A

def expected_containers(version):
    """rclcpp_components executables for an installed rclcpp_components version.

    Same facts as tests/test_executor_reference.py CONTAINERS (CMakeLists.txt
    install targets at 16.0.23, 28.1.19/28.1.20/28.1.24, 29.5.8/29.5.9/29.5.12,
    32.0.0/32.0.7 and 33.2.2).
    """
    base = {'component_container', 'component_container_mt', 'component_container_isolated'}
    major = version[0]
    if major >= 33:
        return {'component_container'}
    if major == 32:
        return base | {'component_container_event'}
    if major in (28, 29):
        first = (28, 1, 20) if major == 28 else (29, 5, 9)
        return base | ({'component_container_events_cbg'} if version >= first else set())
    return base


def events_cbg_available(version):
    """rclcpp/executors.hpp includes EventsCBGExecutor (28.1.20+, 29.5.9+, 32.0.0+)."""
    major = version[0]
    if major == 28:
        return version >= (28, 1, 20)
    if major == 29:
        return version >= (29, 5, 9)
    return major >= 32


def events_executor_available(version):
    """rclcpp::experimental::executors::EventsExecutor: Jazzy (28) and later; not Humble (16)."""
    return version[0] >= 28


# ---------------------------------------------------------------- fence extraction

def interface_definition(name):
    """The text fence of communication.md that defines this interface, e.g. srv/SetMode.srv."""
    found = [f for f in fences('text', files=['communication.md'])
             if f.code.startswith('# my_robot_interfaces/%s\n' % name)]
    assert len(found) == 1, 'expected one %s fence' % name
    return found[0].code


def example(document, definition):
    """The only cpp fence of a reference that defines this class or function."""
    found = [f for f in fences('cpp', files=[document])
             if re.search(r'^%s\b[^;]*?\{' % re.escape(definition), strip_cpp(f.code), re.M)]
    assert len(found) == 1, '%s: expected one fence with %s, found %d' % (document, definition, len(found))
    return found[0].code


def server_fence():
    return example('communication.md', 'class MoveToPositionServer')


def client_fences():
    return '\n'.join(example('communication.md', 'class ' + name)
                     for name in ('SetModeClient', 'MoveToPositionClient'))


THREAD_FUNCTIONS = ('void set_thread_rt_priority', 'void pin_thread_to_cpu')


def rt_executor_fences():
    """RTExecutor with the thread functions it calls."""
    return '\n'.join(example('realtime.md', name) for name in THREAD_FUNCTIONS + ('class RTExecutor',))


def rt_program_fences(*more):
    """The whole real-time program of realtime.md, in the order of the document."""
    return '\n'.join(example('realtime.md', name) for name in THREAD_FUNCTIONS + more + (
        'void lock_process_memory', 'class RTControlNode', 'class RTExecutor', 'int main'))


def waitset_fence():
    found = [f for f in fences('cpp', files=['nodes-executors.md']) if 'rclcpp::WaitSet wait_set' in f.code]
    assert len(found) == 1, 'expected one WaitSet fence'
    return found[0].code


def humble_variant(code):
    """The WaitSet fence with its timer block replaced by the Humble alternative in the comment."""
    alternative = re.search(r'//\s*Humble[^\n]*\n\s*//\s+(if \(timer->call\(\)\)[^\n]*)', code)
    if not alternative:
        raise ValueError('no Humble alternative in the WaitSet fence')
    stripped = strip_cpp(code)
    start = stripped.index('if (auto data = timer->call())')
    _, close = brace_body(stripped, start)
    return code[:start] + alternative.group(1) + code[close + 1:]


def zenoh_config_values():
    """Values the references assign to ZENOH_*_CONFIG_URI in shell fences."""
    values = []
    for fence in fences(('bash', 'sh'), files=['communication.md', 'multi-robot.md', 'deployment.md']):
        for match in re.finditer(r'^\s*export (ZENOH_(?:SESSION|ROUTER)_CONFIG_URI)=(.+)$', fence.code, re.M):
            values.append((fence.where, match.group(1), match.group(2).strip()))
    return values


# ---------------------------------------------------------------- reporting

class Report:
    def __init__(self):
        self.lines, self.failed, self.import_skip = [], [], None

    def ok(self, name, detail=''):
        self.lines.append('PASS %s%s' % (name, ': ' + detail if detail else ''))

    def fail(self, name, detail):
        self.failed.append(name)
        self.lines.append('FAIL %s: %s' % (name, detail))

    def note(self, name, detail):
        self.lines.append('NOTE %s: %s' % (name, detail))

    def check(self, name, condition, detail):
        (self.ok if condition else self.fail)(name, detail)

    def run(self, name, function, *args):
        try:
            function(self, *args)
        except ImportError as error:
            module = getattr(error, 'name', None) or str(error)
            if DISTRO == 'rolling':
                self.import_skip = self.import_skip or module
                self.note(name, 'import %s failed on Rolling' % module)
            else:
                self.fail(name, 'import failed: %s' % error)
        except Exception as error:  # noqa: BLE001 - every check reports, none aborts the gate
            self.fail(name, '%s: %s' % (type(error).__name__, error))

    def finish(self, allow_skip):
        if not self.failed and self.import_skip and allow_skip:
            print('SKIP: import %s' % self.import_skip)
            print('\n'.join(self.lines))
            return 77
        print('\n'.join(self.lines))
        print('5a %s: %d failed' % (DISTRO, len(self.failed)))
        return 1 if self.failed else 0


def unreleased(package):
    path = Path(os.environ.get('GATE_UNRELEASED', '/opt/ros2-test-unreleased.txt'))
    return path.exists() and package in path.read_text().split()


def package_version(name):
    from ament_index_python.packages import get_package_share_directory
    root = ET.parse(Path(get_package_share_directory(name)) / 'package.xml').getroot()
    return tuple(int(x) for x in root.findtext('version').split('.'))


# ---------------------------------------------------------------- gate 5a-tools

def check_daemon_port(report):
    # R15: ros2cli daemon/__init__.py get_port() = 11511 + ROS_DOMAIN_ID.
    from ros2cli.daemon import get_port
    saved = os.environ.get('ROS_DOMAIN_ID')
    try:
        ports = {}
        for domain in (0, 1, 42):
            os.environ['ROS_DOMAIN_ID'] = str(domain)
            ports[domain] = get_port()
    finally:
        if saved is None:
            os.environ.pop('ROS_DOMAIN_ID', None)
        else:
            os.environ['ROS_DOMAIN_ID'] = saved
    report.check('daemon-port', ports == {d: 11511 + d for d in ports}, str(ports))


def check_containers(report):
    # R32: installed rclcpp_components executables match the install targets for this version.
    from ament_index_python.packages import get_package_prefix
    version = package_version('rclcpp_components')
    lib = Path(get_package_prefix('rclcpp_components')) / 'lib' / 'rclcpp_components'
    installed = {p.name for p in lib.iterdir() if p.name.startswith('component_container')}
    expected = expected_containers(version)
    report.check('containers', installed == expected, 'rclcpp_components %s: %s (expected %s)' % (
        '.'.join(map(str, version)), sorted(installed), sorted(expected)))


def check_launch_command(report):
    # ADJ-3: Command joins list items without separators, then splits like a shell.
    from launch import LaunchContext
    from launch.substitutions import Command
    from launch.substitutions.substitution_failure import SubstitutionFailure
    output = Command(['echo', ' ', 'c5a-hello']).perform(LaunchContext())
    report.check('launch-command-spaced', output.strip() == 'c5a-hello', repr(output))
    try:
        joined = Command(['echo', 'c5a-hello']).perform(LaunchContext())
    except SubstitutionFailure as error:
        report.ok('launch-command-joined', 'echoc5a-hello fails: %s' % str(error).splitlines()[0])
    else:
        report.fail('launch-command-joined', 'expected "echoc5a-hello" to fail, got %r' % joined)


def _transform(parent, child, stamp, x):
    from geometry_msgs.msg import TransformStamped
    t = TransformStamped()
    t.header.frame_id, t.child_frame_id = parent, child
    t.header.stamp.sec, t.header.stamp.nanosec = int(stamp), int(round((stamp % 1) * 1e9))
    t.transform.translation.x = float(x)
    t.transform.rotation.w = 1.0
    return t


def _resolves(buffer, target, source):
    from rclpy.time import Time
    try:
        buffer.lookup_transform(target, source, Time())
        return True
    except Exception as error:  # noqa: BLE001 - tf2 raises its own exception types
        if 'Extrapolation' not in type(error).__name__:
            raise
        return False


def check_tf2_buffer(report):
    # B3 (D06/D07): duplicate stamps and freshness as the TF provenance sections describe.
    from rclpy.time import Time
    import tf2_ros
    buffer = tf2_ros.Buffer()  # default cache time 10 s
    for x in (1.0, 2.0, 2.0):
        buffer.set_transform(_transform('base', 'part', 1.0, x), 'c5a')
    latest = buffer.lookup_transform('base', 'part', Time()).transform.translation.x
    report.check('tf2-same-stamp-latest', latest == 2.0, 'time-0 lookup returned x=%s' % latest)

    def chain(live_until):
        chained = tf2_ros.Buffer()
        for tick in range(6):  # the stopped edge publishes 0..5 s
            chained.set_transform(_transform('world', 'a', float(tick), 0.0), 'stopped')
        for tick in range(live_until + 1):
            chained.set_transform(_transform('a', 'b', float(tick), 0.0), 'live')
        return _resolves(chained, 'world', 'a'), _resolves(chained, 'world', 'b')

    # "About the cache time": the exact edge depends on when a sample is pruned (on
    # humble, jazzy and lyrical, 1 Hz samples still resolve 11 s past the stopped edge
    # and fail at 12 s), so judge well inside (9 s) and well outside (15 s) the window.
    single, ok_at_14 = chain(14)
    _, ok_at_20 = chain(20)
    report.check('tf2-stopped-edge-resolves', single, 'single stopped edge at time 0')
    report.check('tf2-chain-ages-out', ok_at_14 and not ok_at_20,
                 'chain via stopped edge: live to 14 s %s, to 20 s %s' % (ok_at_14, ok_at_20))


def _ros2(*args, timeout=20):
    return subprocess.run(['ros2', *args], capture_output=True, text=True, timeout=timeout,
                          stdin=subprocess.DEVNULL)


def check_trace_cli(report):
    # R31: Humble ros2trace has no verbs; Jazzy and later need the session name for stop.
    if shutil.which('ros2') is None:
        raise ImportError('ros2cli', name='ros2cli')
    if unreleased('ros-%s-ros2trace' % DISTRO):
        report.note('trace-cli', 'ros2trace not released for %s' % DISTRO)
        return
    help_text = _ros2('trace', '--help')
    if help_text.returncode != 0:
        report.fail('trace-cli', 'ros2 trace --help failed: %s' % help_text.stderr[-300:])
        return
    has_verbs = re.search(r'\bstop\b', help_text.stdout) is not None
    if DISTRO == 'humble':
        start = _ros2('trace', 'start', 'c5a_trace')
        report.check('trace-cli', not has_verbs and start.returncode == 2,
                     'verbs listed: %s; "trace start NAME" exit %s' % (has_verbs, start.returncode))
        return
    stop_help = _ros2('trace', 'stop', '--help')
    bare_stop = _ros2('trace', 'stop')
    report.check('trace-cli', has_verbs and 'session_name' in stop_help.stdout and bare_stop.returncode == 2,
                 'stop --help mentions session_name: %s; bare "stop" exit %s' % (
                     'session_name' in stop_help.stdout, bare_stop.returncode))


def tools():
    report = Report()
    for name, function in (('daemon-port', check_daemon_port), ('containers', check_containers),
                           ('launch-command', check_launch_command), ('tf2-buffer', check_tf2_buffer),
                           ('trace-cli', check_trace_cli)):
        report.run(name, function)
    return report.finish(allow_skip=DISTRO == 'rolling')


# ---------------------------------------------------------------- gate 5a-build (prepare)

def prepare(ws):
    ws = Path(ws)
    interfaces = ws / 'src' / 'my_robot_interfaces'
    harness = ws / 'src' / 'p05_harness'
    for name in ('action/MoveToPosition.action', 'srv/SetMode.srv'):
        (interfaces / name).parent.mkdir(parents=True)
        (interfaces / name).write_text(interface_definition(name), encoding='utf-8')
    for name in ('clients', 'rt'):
        (harness / 'src' / name).mkdir(parents=True)
    shutil.copy(FIXTURES / 'interfaces_CMakeLists.txt.in', interfaces / 'CMakeLists.txt')
    shutil.copy(FIXTURES / 'interfaces_package.xml.in', interfaces / 'package.xml')
    shutil.copy(FIXTURES / 'harness_CMakeLists.txt.in', harness / 'CMakeLists.txt')
    shutil.copy(FIXTURES / 'harness_package.xml.in', harness / 'package.xml')
    shutil.copy(FIXTURES / 'driver_real.cpp', harness / 'src' / 'driver_real.cpp')
    (harness / 'src' / 'fence.inc').write_text(server_fence(), encoding='utf-8')
    shutil.copy(FIXTURES / 'driver_clients_real.cpp', harness / 'src' / 'clients')
    (harness / 'src' / 'clients' / 'fence.inc').write_text(client_fences(), encoding='utf-8')
    for name in ('driver_executor.cpp', 'events.hpp'):
        shutil.copy(ASYNC_STUB / name, harness / 'src' / 'rt')
    (harness / 'src' / 'rt' / 'fence.inc').write_text(rt_executor_fences(), encoding='utf-8')
    (harness / 'src' / 'rt_program.cpp').write_text(rt_program_fences('class RTController'), encoding='utf-8')
    waitset = waitset_fence()
    (harness / 'src' / 'waitset_example.cpp').write_text(
        humble_variant(waitset) if DISTRO == 'humble' else waitset, encoding='utf-8')
    version = package_version('rclcpp')
    probe = ['#include <rclcpp/rclcpp.hpp>']
    if events_executor_available(version):
        probe += ['#include <rclcpp/experimental/executors/events_executor/events_executor.hpp>',
                  'using EventsExecutor = rclcpp::experimental::executors::EventsExecutor;']
    if events_cbg_available(version):
        probe += ['using EventsCBG = rclcpp::executors::EventsCBGExecutor;']
    (harness / 'src' / 'executor_includes.cpp').write_text('\n'.join(probe) + '\n', encoding='utf-8')
    atd = ws / 'atd'
    atd.mkdir()
    shutil.copy(FIXTURES / 'atd_CMakeLists.txt.in', atd / 'CMakeLists.txt')
    (atd / 'probe.cpp').write_text('int c5a_probe() {return 0;}\n', encoding='utf-8')
    print('prepared %s for rclcpp %s: %s' % (ws, '.'.join(map(str, version)), ' | '.join(probe[1:])))
    return 0


# ---------------------------------------------------------------- gate 5a-graph

def _wait(predicate, seconds, step=0.05):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


P05_SCENARIOS = {'succeed', 'stop_and_target_same_cycle', 'cancel_vs_completion', 'deactivate_after_accepted',
                 'new_goal_while_stopping', 'terminal_exception_releases_busy', 'destroy_running'}


CLIENT_SCENARIOS = {'service_answered', 'service_unanswered', 'action_ends', 'action_rejected',
                    'action_silent_server', 'action_canceled', 'action_forgotten', 'local_client_hears_nothing'}
RT_SCENARIOS = {'normal', 'stop_before_run', 'stop_during_setup', 'stop_just_before_spinning',
                'stop_during_a_callback', 'start_and_stop_many_times', 'second_run', 'callback_throws',
                'priority_refused', 'cpu_refused', 'owner_drops_the_node', 'context_shutdown', 'stop_more_than_once',
                'stop_when_cancel_fails', 'stop_against_run', 'destroyed_by_an_exception',
                'callback_throws_no_exception_class'}


def check_p05(report, ws):
    # F04 / P05 runtime gate N: every scenario of the real-rclcpp driver passes.
    check_driver(report, ws, 'p05', 'p05_driver', P05_SCENARIOS)


def check_clients(report, ws):
    # The communication.md clients keep their answers and name a lost one unknown.
    check_driver(report, ws, 'clients', 'clients_driver', CLIENT_SCENARIOS)


def check_rt_executor(report, ws):
    # The realtime.md executor ends in every order of start, stop and failure.
    check_driver(report, ws, 'rt-executor', 'rt_executor_driver', RT_SCENARIOS)


def check_driver(report, ws, label, program, expected):
    """Every scenario of an installed driver of the harness passes, each in its own process."""
    from concurrent.futures import ThreadPoolExecutor
    binary = Path(ws) / 'install' / 'p05_harness' / 'lib' / 'p05_harness' / program
    setup = Path(ws) / 'install' / 'setup.bash'
    sourced = ['bash', '-c', 'source "$1" && exec "$2" "$3"', '_', str(setup), str(binary)]
    listed = subprocess.run(sourced + ['--list'], capture_output=True, text=True, timeout=10, check=True)
    names = listed.stdout.split()
    report.check('%s-scenarios' % label, set(names) == expected, 'the driver lists %s' % names)

    def play(item):
        index, scenario = item
        env = dict(os.environ, ROS_DOMAIN_ID=str(150 + index))
        try:
            done = subprocess.run(sourced + [scenario], capture_output=True, text=True, timeout=25, env=env)
        except subprocess.TimeoutExpired:
            return scenario, None, 'hung'
        return scenario, done.returncode, done.stdout[-1500:]

    with ThreadPoolExecutor(max_workers=3) as pool:
        for scenario, code, out in pool.map(play, enumerate(names)):
            shown = [line for line in out.splitlines() if line.startswith('INFO ')] + out.strip().splitlines()[-1:]
            report.check('%s-%s' % (label, scenario), code == 0, '; '.join(shown))
            if code != 0:
                report.note('%s-%s' % (label, scenario), out)


def _endpoint_pair(node, topic, pub_reliability, sub_reliability):
    from rclpy.qos import QoSProfile
    from std_msgs.msg import String
    received = []
    sub = node.create_subscription(String, topic, received.append,
                                   QoSProfile(depth=10, reliability=sub_reliability))
    pub = node.create_publisher(String, topic, QoSProfile(depth=10, reliability=pub_reliability))
    return pub, sub, received


def rate_ok(elapsed, longest):
    """Five sleeps of a 20 Hz rate: no sleep hangs, and together they last the five ticks (0.25 s)
    they wait for. The timer never fires early, so less means that sleep() did not wait."""
    return longest < 1.0 and elapsed >= 0.2


def rosout_seen(logs, name, token):
    """The Log message with *token* that node *name* logged arrived on /rosout."""
    return any(log.name == name and token in log.msg for log in logs)


def check_rclpy_graph(report):
    import threading
    import uuid
    import rclpy
    from rclpy.executors import SingleThreadedExecutor
    from rclpy.exceptions import ParameterNotDeclaredException
    from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
    from rcl_interfaces.msg import Log
    from std_msgs.msg import String
    rclpy.init()
    try:
        node = rclpy.create_node('c5a_graph')
        executor = SingleThreadedExecutor()
        executor.add_node(node)
        spinner = threading.Thread(target=executor.spin, daemon=True)
        # R12: BEST_EFFORT publisher + RELIABLE subscriber never connect; the reverse does.
        bad_pub, _, bad_rx = _endpoint_pair(node, '/c5a_qos_bad', ReliabilityPolicy.BEST_EFFORT,
                                            ReliabilityPolicy.RELIABLE)
        good_pub, _, good_rx = _endpoint_pair(node, '/c5a_qos_good', ReliabilityPolicy.RELIABLE,
                                              ReliabilityPolicy.BEST_EFFORT)
        spinner.start()

        def publish_both():
            bad_pub.publish(String(data='x'))
            good_pub.publish(String(data='x'))
            return bool(good_rx)
        _wait(publish_both, 4.0, 0.1)
        for _ in range(5):
            publish_both()
            time.sleep(0.05)
        report.check('qos-pair', good_rx and not bad_rx,
                     'RELIABLE->BEST_EFFORT received %d, BEST_EFFORT->RELIABLE received %d' % (
                         len(good_rx), len(bad_rx)))
        infos = node.get_publishers_info_by_topic('/c5a_qos_good')
        sizes = {len(info.endpoint_gid) for info in infos}
        report.check('gid-size', sizes == {24 if DISTRO == 'humble' else 16}, 'endpoint_gid sizes %s' % sizes)

        # R17: per-message publisher_gid in rclpy message info (rclpy 9.1.1+).
        quiet = rclpy.create_node('c5a_gid')  # not spun: messages stay for take_message()
        sub = quiet.create_subscription(String, '/c5a_gid', lambda msg: None, 10)
        pub = quiet.create_publisher(String, '/c5a_gid', 10)
        taken = []

        def take():
            pub.publish(String(data='gid'))
            with sub.handle:
                item = sub.handle.take_message(sub.msg_type, sub.raw)
            if item is not None:
                taken.append(item)
            return bool(taken)
        _wait(take, 4.0, 0.1)
        has_gid = bool(taken) and 'publisher_gid' in taken[0][1]
        expected = package_version('rclpy') >= (9, 1, 1)
        report.check('message-gid', bool(taken) and has_gid == expected,
                     'rclpy %s message info keys %s' % (
                         '.'.join(map(str, package_version('rclpy'))), sorted(taken[0][1]) if taken else None))

        # R35: Rate.sleep() from a thread other than the executor's returns; undeclared parameters
        # need allow_undeclared_parameters=True; the node logger publishes on /rosout.
        start = woke = time.monotonic()  # before the timer exists: its fifth tick is 0.25 s away
        rate = node.create_rate(20)
        longest = 0.0
        for _ in range(5):
            rate.sleep()
            longest, woke = max(longest, time.monotonic() - woke), time.monotonic()
        report.check('rate-sleep-thread', rate_ok(woke - start, longest),
                     'five sleeps at 20 Hz took %.3f s, the longest %.3f s' % (woke - start, longest))
        try:
            node.get_parameter('c5a_undeclared')
        except ParameterNotDeclaredException:
            report.ok('undeclared-default', 'ParameterNotDeclaredException')
        else:
            report.fail('undeclared-default', 'undeclared parameter read without error')
        loose = rclpy.create_node('c5a_loose', allow_undeclared_parameters=True)
        report.check('undeclared-allowed', loose.get_parameter('c5a_undeclared') is not None, 'returned')
        logs, token = [], uuid.uuid4().hex
        node.create_subscription(Log, '/rosout', logs.append, QoSProfile(
            depth=100, reliability=ReliabilityPolicy.RELIABLE, durability=DurabilityPolicy.TRANSIENT_LOCAL))
        quiet.get_logger().info('c5a rosout probe %s' % token)
        seen = _wait(lambda: rosout_seen(logs, 'c5a_gid', token), 4.0)
        report.check('rosout', seen, 'log line of c5a_gid on /rosout: %s, %d messages in all' % (
            'seen' if seen else 'missing', len(logs)))
        executor.shutdown()
        for extra in (quiet, loose, node):
            extra.destroy_node()
    finally:
        rclpy.shutdown()


def _python(code, env_extra, timeout=20):
    env = dict(os.environ, **env_extra)
    return subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, env=env,
                          timeout=timeout)


def check_localhost_only(report):
    # R14: Jazzy rcl warns that ROS_LOCALHOST_ONLY is deprecated but still honored; Kilted and
    # later removed it (rcl 10.1.5), Humble honours it without a warning. A missing warning fits
    # both, so the installed library decides whether rcl knows the variable at all.
    from ament_index_python.packages import get_package_prefix
    done = _python('import rclpy; rclpy.init(); rclpy.shutdown()', {'ROS_LOCALHOST_ONLY': '1'})
    warned = 'ROS_LOCALHOST_ONLY is deprecated' in done.stdout + done.stderr
    report.check('localhost-only', done.returncode == 0 and warned == (DISTRO == 'jazzy'),
                 'deprecation warning printed: %s' % warned)
    library = Path(get_package_prefix('rcl')) / 'lib' / 'librcl.so'
    known = b'ROS_LOCALHOST_ONLY' in library.read_bytes()
    report.check('localhost-only-known', known == (DISTRO in ('humble', 'jazzy')),
                 '%s reads ROS_LOCALHOST_ONLY: %s' % (library.name, known))


_CFT_PROBE = '''
import rclpy
from rclpy.subscription_content_filter_options import ContentFilterOptions
from std_msgs.msg import String
rclpy.init()
node = rclpy.create_node('c5a_cft')
sub = node.create_subscription(String, '/c5a_cft', lambda m: None, 10,
    content_filter_options=ContentFilterOptions(filter_expression="data = %0",
                                                expression_parameters=["'x'"]))
print('CFT', sub.is_cft_enabled)
rclpy.shutdown()
'''


def check_cft(report):
    # B6 (A5-1): is_cft_enabled per RMW, rclpy Jazzy and later (Humble rclpy has no
    # content_filter_options).
    if DISTRO == 'humble':
        report.note('cft', 'rclpy on Humble has no content_filter_options; rclcpp-only there')
        return
    # rmw_zenoh_cpp also reports False (rmw_zenoh.cpp L1004) but needs a router; not probed here.
    expected = {'rmw_fastrtps_cpp': 'True', 'rmw_cyclonedds_cpp': 'False'}
    for rmw, value in expected.items():
        done = _python(_CFT_PROBE, {'RMW_IMPLEMENTATION': rmw})
        found = re.search(r'^CFT (True|False)$', done.stdout, re.M)
        report.check('cft-%s' % rmw, found is not None and found.group(1) == value,
                     found.group(0) if found else (done.stderr or done.stdout)[-300:])


_ZENOH_TALKER = '''
import sys, time, rclpy
from std_msgs.msg import String
rclpy.init()
node = rclpy.create_node('c5a_zenoh_talker')
pub = node.create_publisher(String, sys.argv[2], 10)
end = time.monotonic() + float(sys.argv[1])
while time.monotonic() < end:
    pub.publish(String(data='c5a'))
    time.sleep(0.1)
rclpy.shutdown()
'''
_ZENOH_LISTENER = '''
import sys, time, rclpy
from std_msgs.msg import String
rclpy.init()
node = rclpy.create_node('c5a_zenoh_listener')
got = {topic: [] for topic in sys.argv[2:]}
for topic, messages in got.items():
    node.create_subscription(String, topic, messages.append, 10)
end = time.monotonic() + float(sys.argv[1])
while time.monotonic() < end and not all(got.values()):
    rclpy.spin_once(node, timeout_sec=0.1)
for topic, messages in got.items():
    print(topic, 'GOT' if messages else 'NONE')
rclpy.shutdown()
'''


def heard(listener_out):
    """{topic: 'GOT' or 'NONE'} as the listener printed it; empty when it never got that far."""
    return dict(re.findall(r'^(/\S+) (GOT|NONE)$', listener_out, re.M))


def set_endpoints(text, block, endpoints):
    """A shipped rmw_zenoh config with the top-level connect/listen endpoint list replaced."""
    pattern = re.compile(r'(^  %s: \{.*?^    endpoints: \[)(.*?)(^    \])' % block, re.S | re.M)
    body = ''.join('\n      "%s",' % endpoint for endpoint in endpoints) + '\n'
    new, count = pattern.subn(lambda m: m.group(1) + body + m.group(3), text, count=1)
    if count != 1:
        raise ValueError('no top-level %s endpoints in the shipped config' % block)
    return new


def doc_config_path(variable, directory, file_name):
    """Evaluate the reference's own `export VARIABLE=...` line in bash, in `directory`
    (also $HOME), with the file name replaced by `file_name`; returns the value."""
    for _, name, value in zenoh_config_values():
        if name != variable:
            continue
        original = re.search(r'([\w.-]+\.json5)', value).group(1)
        line = 'export %s=%s' % (name, value.replace(original, file_name))
        done = subprocess.run(['bash', '-c', 'cd "$1" && %s && printf %%s "$%s"' % (line, name), '_',
                               str(directory)], capture_output=True, text=True, timeout=10,
                              env=dict(os.environ, HOME=str(directory)))
        return done.stdout
    raise ValueError('no export %s line in the references' % variable)


def check_zenoh(report, ws):
    # R13 / F08: config URIs are plain file paths (spaces included) that rmw_zenoh loads;
    # a file:// value does not load; routers connect only through configured endpoints. The
    # file:// router has a port of its own: a lost bind would end it like a refused file.
    if unreleased('ros-%s-rmw-zenoh-cpp' % DISTRO):
        report.note('zenoh', 'rmw_zenoh_cpp not released for %s' % DISTRO)
        return
    from ament_index_python.packages import get_package_prefix, get_package_share_directory
    zenohd = Path(get_package_prefix('rmw_zenoh_cpp')) / 'lib' / 'rmw_zenoh_cpp' / 'rmw_zenohd'
    shipped = Path(get_package_share_directory('rmw_zenoh_cpp')) / 'config'
    router = (shipped / 'DEFAULT_RMW_ZENOH_ROUTER_CONFIG.json5').read_text(encoding='utf-8')
    session = (shipped / 'DEFAULT_RMW_ZENOH_SESSION_CONFIG.json5').read_text(encoding='utf-8')
    configs = Path(ws) / 'zenoh configs'
    configs.mkdir(parents=True, exist_ok=True)

    def router_config(port, connect):
        text = set_endpoints(router, 'listen', ['tcp/127.0.0.1:%d' % port])
        return set_endpoints(text, 'connect', ['tcp/127.0.0.1:%d' % p for p in connect])

    paths = {}
    for key, variable, file_name, text in (
            ('router a', 'ZENOH_ROUTER_CONFIG_URI', 'router a.json5', router_config(7461, [])),
            ('router b', 'ZENOH_ROUTER_CONFIG_URI', 'router b.json5', router_config(7462, [7461])),
            ('router c', 'ZENOH_ROUTER_CONFIG_URI', 'router c.json5', router_config(7463, [])),
            ('router d', 'ZENOH_ROUTER_CONFIG_URI', 'router d.json5', router_config(7464, [])),
            ('session a', 'ZENOH_SESSION_CONFIG_URI', 'session a.json5',
             set_endpoints(session, 'connect', ['tcp/127.0.0.1:7461'])),
            ('session b', 'ZENOH_SESSION_CONFIG_URI', 'session b.json5',
             set_endpoints(session, 'connect', ['tcp/127.0.0.1:7462'])),
            ('session c', 'ZENOH_SESSION_CONFIG_URI', 'session c.json5',
             set_endpoints(session, 'connect', ['tcp/127.0.0.1:7463']))):
        value = doc_config_path(variable, configs, file_name)
        Path(value).write_text(text, encoding='utf-8')
        paths[key] = value
    report.note('zenoh', 'config values from the reference export lines: %s' % sorted(paths.values()))
    base = dict(os.environ, RMW_IMPLEMENTATION='rmw_zenoh_cpp')
    bad = subprocess.Popen([str(zenohd)], env=dict(base, ZENOH_ROUTER_CONFIG_URI='file://' + paths['router d']),
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    routers = [subprocess.Popen([str(zenohd)], env=dict(base, ZENOH_ROUTER_CONFIG_URI=paths[name]),
                                stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
               for name in ('router a', 'router b', 'router c')]
    try:
        try:
            bad_out = bad.communicate(timeout=8)[0]
        except subprocess.TimeoutExpired:
            bad_out = ''
        wanted = 'Failed to read config from file://' + paths['router d']  # printed by the Zenoh loader
        refused = [line[line.index(wanted):] for line in bad_out.splitlines() if wanted in line]
        report.check('zenoh-file-uri', bad.poll() not in (None, 0) and bool(refused),
                     'rmw_zenohd with a file:// config exited %s: %s' % (
                         bad.poll(), refused[0] if refused else bad_out[-600:]))
        time.sleep(1.0)
        report.check('zenoh-routers-up', all(r.poll() is None for r in routers),
                     'routers from paths with spaces running: %s' % [r.poll() is None for r in routers])

        def session_env(name):
            return dict(base, ZENOH_SESSION_CONFIG_URI=paths[name])

        def talk(name, topic):
            return subprocess.Popen([sys.executable, '-c', _ZENOH_TALKER, '8', topic], env=session_env(name),
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def listen(name, *topics):
            return subprocess.Popen([sys.executable, '-c', _ZENOH_LISTENER, '6', *topics], env=session_env(name),
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        # Router c carries a topic of its own: a listener that reached no router hears nothing either.
        talkers = [talk('session a', '/c5a_zenoh'), talk('session c', '/c5a_zenoh_local')]
        bridged = listen('session b', '/c5a_zenoh')
        isolated = listen('session c', '/c5a_zenoh', '/c5a_zenoh_local')
        bridged_out = bridged.communicate(timeout=20)[0]
        isolated_out = isolated.communicate(timeout=20)[0]
        for talker in talkers:
            talker.wait(timeout=20)
        report.check('zenoh-bridged', heard(bridged_out) == {'/c5a_zenoh': 'GOT'},
                     'listener on router b: %s' % bridged_out[-200:])
        report.check('zenoh-isolated', heard(isolated_out) == {'/c5a_zenoh': 'NONE', '/c5a_zenoh_local': 'GOT'},
                     'listener on router c: %s' % isolated_out[-200:])
    finally:
        for process in routers + [bad]:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()


def graph(ws):
    report = Report()
    report.run('p05', check_p05, ws)
    report.run('clients', check_clients, ws)
    report.run('rt-executor', check_rt_executor, ws)
    report.run('rclpy-graph', check_rclpy_graph)
    report.run('localhost-only', check_localhost_only)
    report.run('cft', check_cft)
    report.run('zenoh', check_zenoh, ws)
    return report.finish(allow_skip=False)


def main(argv):
    if argv[:1] == ['tools']:
        return tools()
    if argv[:1] == ['prepare'] and len(argv) == 2:
        return prepare(argv[1])
    if argv[:1] == ['graph'] and len(argv) == 2:
        return 1 if refused() else graph(argv[1])
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
