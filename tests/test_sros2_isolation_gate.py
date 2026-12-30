"""Drive the 5b and SROS2 gates with injected process results: only the expected reason passes.

The gates' own judging code runs here; the processes they start are replaced. No ROS and no
DDS claim: the real middleware is judged by the same code in the ROS containers. The
refusals for a missing allow rule and for a deny rule are worded as the containers print
them; the other reasons follow the Fast DDS and rcl sources named in sros2_evidence.py.
The remaining errors stand for failures that are no refusal, whatever words they hold.
"""

import io
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import time
from types import ModuleType, SimpleNamespace

import pytest

from tests import check_generated_sros2 as generated
from tests import check_reference_5b_safety as safety
from tests import check_reference_5b_static as static

ENCLAVE = 'ROS_SECURITY_ENCLAVE_OVERRIDE'
PERMISSIONS = './src/cpp/security/accesscontrol/Permissions.cpp:1192'
CREATE_FAILED = ('Failed to create publisher: create_publisher() could not create data writer, '
                 'at ./src/publisher.cpp:275, at ./src/rcl/publisher.c:117\n')
NO_FILES = "couldn't find all security files!, at ./src/participant.cpp:360, at ./src/rcl/node.c:252"


def fast_dds(message, function):
    """One Fast DDS error with its colour codes, as it reaches a pipe."""
    return ('\x1b[37;1m2026-12-23 01:34:43.294 \x1b[31;1m[\x1b[37;1mSECURITY\x1b[31;1m Error] \x1b[37m%s\n'
            '\x1b[34;1m -> Function \x1b[36m%s\x1b[m\n' % (message, function))


def endpoint_refused(reason, endpoint='writer'):
    return fast_dds('Error checking creation of local %s  (%s (%s))' % (endpoint, reason, PERMISSIONS),
                    'get_data%s_sec_attributes' % endpoint)


REFUSED = endpoint_refused('rt/test/motion_permit topic not found in allow rule.')


def done(rc, stdout='', stderr=''):
    return subprocess.CompletedProcess([], rc, stdout, stderr)


def found(env, enclave=None):
    """rcl's line for the enclave of env, or for another one."""
    return ('[INFO] [1797989682.729865195] [rcl]: Found security directory: %s/enclaves%s\n'
            % (env['ROS_SECURITY_KEYSTORE'], enclave or env[ENCLAVE]))


# --- the documented isolation probe (check_reference_5b_safety.check_sros2_denial) ---

class Observer:
    """The background `ros2 topic echo`; deliver() returns when the gate holds the lines."""

    pid = 0

    def __init__(self, *_, **__):
        self.lines = queue.Queue()
        self.stdout = iter(self)

    def __iter__(self):
        for line in iter(self.lines.get, None):
            yield line
            self.lines.task_done()  # the reader came back for the next line

    def deliver(self, text='data: false\n---\n'):
        for line in text.splitlines(True):
            self.lines.put(line)
        self.lines.join()

    def wait(self, timeout=None):
        return 0


def refused(env):
    return done(1, REFUSED, found(env) + CREATE_FAILED)


def published(env):
    return done(0, 'publisher: beginning loop\npublishing #1: std_msgs.msg.Bool(data=False)\n\n', found(env))


@pytest.fixture
def judge(monkeypatch, tmp_path, capsys):
    """judge(probe, ...) runs the gate and returns (its result, what it printed).

    probe, control and identity return the result of one command from its environment.
    identity is the probe enclave on the topic its policy allows.
    """
    _, (control_env, control_argv, _), (probe_env, _, _) = safety.documented_isolation()
    topic = control_argv[control_argv.index('-w') + 2]
    # The fence itself runs in bash, with a ros2 that makes no keystore.
    tools = tmp_path / 'bin'
    tools.mkdir()
    (tools / 'ros2').write_text('#!/bin/sh\n')
    (tools / 'ros2').chmod(0o755)
    monkeypatch.setenv('PATH', '%s%s%s' % (tools, os.pathsep, os.environ['PATH']))
    monkeypatch.setenv('TMPDIR', str(tmp_path))
    real_run = subprocess.run

    def check(probe=refused, control=published, identity=published, probe_delivers=False,
              control_delivers=True, observer_output=''):
        observer = Observer()

        def run(argv, **kwargs):
            env = kwargs['env']
            if 'pub' not in argv:
                return real_run(argv, **kwargs)
            if env[ENCLAVE] == control_env[ENCLAVE]:
                observer.deliver(observer_output)
                if control_delivers:
                    observer.deliver()
                return control(env)
            assert env[ENCLAVE] == probe_env[ENCLAVE]
            if topic not in argv:
                return identity(env)
            if probe_delivers:
                observer.deliver()
            return probe(env)

        monkeypatch.setattr(safety, 'subprocess', SimpleNamespace(
            run=run, Popen=lambda *_, **__: observer, PIPE=subprocess.PIPE, STDOUT=subprocess.STDOUT,
            TimeoutExpired=subprocess.TimeoutExpired))
        monkeypatch.setattr(safety, 'time', SimpleNamespace(sleep=lambda seconds: None))
        monkeypatch.setattr(safety.os, 'killpg', lambda pid, sig: observer.lines.put(None))
        capsys.readouterr()
        try:
            return safety.check_sros2_denial(tmp_path), capsys.readouterr().out
        finally:
            observer.lines.put(None)
    return check


NOT_A_REFUSAL = {
    'timeout': lambda env: done(124, 'Waiting for at least 1 matching subscription(s)...\n', found(env)),
    'nothing-received': published,
    'no-security-directory': lambda env: done(1, '', 'failed to find security directory\n'),
    'permission-denied-on-a-file': lambda env: done(
        1, '', found(env) + "Permission denied opening file '/ks/enclaves/teleop/key.pem'\n"),
    'rcl-security-error': lambda env: done(
        1, '', "SECURITY ERROR: directory '/ks/enclaves/teleop' does not exist., at ./src/rcl/security.c:203\n"),
    'missing-security-file': lambda env: done(1, '', found(env) + 'error creating node: ' + NO_FILES + '\n'),
    'any-exception': lambda env: done(1, '', found(env) + 'RuntimeError: unrelated\n'),
    'writer-failed-without-a-reason': lambda env: done(
        1, fast_dds('Problem creating associated Writer', 'enable'), found(env) + CREATE_FAILED),
    'refusal-of-another-topic': lambda env: done(
        1, endpoint_refused('rt/rosout topic not found in allow rule.'), found(env) + CREATE_FAILED),
    'refusal-of-a-longer-topic': lambda env: done(
        1, endpoint_refused('rt/test/motion_permit_x topic not found in allow rule.'), found(env) + CREATE_FAILED),
    'refusal-of-a-reader': lambda env: done(
        1, endpoint_refused('rt/test/motion_permit topic not found in allow rule.', 'reader'),
        found(env) + CREATE_FAILED),
    'governance-has-no-rule': lambda env: done(
        1, endpoint_refused('Not found topic access rule for topic rt/test/motion_permit'),
        found(env) + CREATE_FAILED),
    'expired-grant': lambda env: done(
        1, endpoint_refused('Grant is not valid at this time'), found(env) + CREATE_FAILED),
    'partition': lambda env: done(
        1, endpoint_refused('<empty> partition not found in rule.'), found(env) + CREATE_FAILED),
    'refusal-but-exit-0': lambda env: done(0, REFUSED, found(env)),
    'refusal-but-timeout': lambda env: done(124, REFUSED, found(env)),
    'refusal-but-crash': lambda env: done(-11, REFUSED, found(env)),
    'refusal-in-another-enclave': lambda env: done(1, REFUSED, found(env, '/estop_gate') + CREATE_FAILED),
    'refusal-without-an-enclave': lambda env: done(1, REFUSED, CREATE_FAILED),
}


@pytest.mark.parametrize('probe', NOT_A_REFUSAL.values(), ids=NOT_A_REFUSAL)
def test_isolation_gate_fails_without_the_middlewares_own_refusal(judge, probe):
    ok, output = judge(probe)
    assert ok is False, output
    assert 'verdict=INCONCLUSIVE' in output


@pytest.mark.parametrize('identity', [
    lambda env: done(1, '', found(env) + 'RuntimeError: no participant\n'),
    lambda env: done(124, '', found(env)),
    lambda env: done(0, '', found(env)),
    lambda env: done(1, published(env).stdout, found(env)),
    lambda env: done(124, published(env).stdout, found(env)),
    lambda env: published(dict(env, **{ENCLAVE: '/safety_supervisor'})),
], ids=['fails', 'times-out', 'publishes-nothing', 'publishes-but-fails', 'publishes-but-times-out',
        'in-another-enclave'])
def test_isolation_gate_needs_the_probe_enclave_to_work_by_itself(judge, identity):
    # The control's exit code says nothing about the enclave the probe runs in.
    ok, output = judge(identity=identity)
    assert ok is False, output
    assert 'verdict=INCONCLUSIVE' in output


@pytest.mark.parametrize('variables, options', [
    ({'ROS_DOMAIN_ID': '74'}, []), ({}, ['--qos-reliability', 'best_effort']),
], ids=['other-domain', 'other-qos'])
def test_isolation_gate_compares_the_environments_of_probe_and_control(judge, monkeypatch, variables, options):
    observer, control, (env, argv, background) = safety.documented_isolation()
    monkeypatch.setattr(safety, 'documented_isolation', lambda: (
        observer, control, (dict(env, **variables), argv + options, background)))
    ok, output = judge()
    assert ok is False, output
    assert 'verdict=INCONCLUSIVE' in output


@pytest.mark.parametrize('variable', ['ROS_SECURITY_STRATEGY=Permissive', 'ROS_SECURITY_ENABLE=false'])
def test_isolation_gate_needs_the_fence_to_enforce_security(judge, monkeypatch, variable):
    setup = safety.isolation_setup()
    monkeypatch.setattr(safety, 'isolation_setup', lambda: '%s\nexport %s\n' % (setup, variable))
    ok, output = judge()
    assert ok is False, output
    assert 'verdict=INCONCLUSIVE' in output


def test_isolation_gate_prints_the_refusal_wherever_it_stands(judge):
    ok, output = judge(lambda env: done(1, REFUSED + 'deprecated\n' * 500, found(env) + CREATE_FAILED))
    assert ok is True, output
    assert 'rt/test/motion_permit topic not found in allow rule' in output


def test_isolation_gate_prints_complete_outputs_when_it_fails(judge):
    ok, output = judge(control=lambda env: done(1, 'control starts\n' + 'x' * 3000, found(env)),
                       control_delivers=False, observer_output='observer starts\n' + 'y' * 3000 + '\n')
    assert ok is False, output
    assert 'control starts' in output and 'observer starts' in output


@pytest.mark.parametrize('probe', [
    refused,
    lambda env: done(1, '', found(env) + REFUSED + CREATE_FAILED),
    lambda env: done(1, endpoint_refused('rt/test/motion_permit topic denied by deny rule.'),
                     found(env) + CREATE_FAILED),
], ids=['on-stdout', 'on-stderr', 'deny-rule'])
def test_isolation_gate_accepts_the_middlewares_own_refusal(judge, probe):
    ok, output = judge(probe)
    assert ok is True, output
    assert 'verdict=DENIED' in output


def test_isolation_gate_fails_when_the_probe_is_delivered(judge):
    ok, output = judge(published, probe_delivers=True)
    assert ok is False, output
    assert 'verdict=DELIVERED' in output


@pytest.mark.parametrize('control, delivers', [
    (lambda env: done(1, '', found(env)), False),
    (published, False),
    (lambda env: done(1, '', found(env)), True),
], ids=['fails', 'exits-0-undelivered', 'delivered-but-fails'])
def test_isolation_gate_fails_without_a_delivered_control(judge, control, delivers):
    ok, output = judge(control=control, control_delivers=delivers)
    assert ok is False, output
    assert 'verdict=INCONCLUSIVE' in output


def test_isolation_gate_runs_no_third_command_after_a_hung_control(judge):
    # The step limit has room for two hung commands, and nothing is DENIED without the control.
    started = []
    ok, output = judge(probe=lambda env: done(124, '', found(env)), control=lambda env: done(124, '', found(env)),
                       identity=lambda env: started.append(env) or published(env), control_delivers=False)
    assert ok is False, output
    assert 'verdict=INCONCLUSIVE' in output and not started


def test_isolation_gate_does_not_survive_an_unexpected_exception(judge):
    def crash(env):
        raise RuntimeError('unexpected')
    with pytest.raises(RuntimeError, match='unexpected'):
        judge(crash)


def test_isolation_gate_judges_and_prints_a_command_that_never_ends(judge):
    def hang(env):
        raise subprocess.TimeoutExpired('ros2', 30, output=REFUSED.encode(), stderr=found(env).encode())
    ok, output = judge(hang)
    assert ok is False, output
    assert 'verdict=INCONCLUSIVE' in output and 'topic not found in allow rule' in output


def wait_for(path):
    deadline = time.monotonic() + 30
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.05)


def test_gate_killed_at_its_step_limit_keeps_what_it_printed(tmp_path):
    # gate_or_skip sends the output to a file and ends a slow gate with SIGTERM.
    for package in ('diagnostic_aggregator', 'sros2'):
        (tmp_path / 'share' / package).mkdir(parents=True)
    env = dict(os.environ, TMPDIR=str(tmp_path))
    env.pop('PYTHONUNBUFFERED', None)
    with open(tmp_path / 'output', 'wb') as output:
        process = subprocess.Popen([sys.executable, '-c', r'''
import pathlib, sys, time
from tests import check_reference_5b_safety as gate

def hang(work):
    (gate.PREFIX / 'hanging').touch()
    time.sleep(60)

gate.DISTRO, gate.PREFIX = 'jazzy', pathlib.Path(sys.argv[1])
gate.refused = lambda: False
gate.check_deadline_events = lambda: print('the first check printed this')
gate.check_health_poll = hang
gate.main()
''', str(tmp_path)], stdout=output, stderr=subprocess.STDOUT, env=env, cwd=safety.ROOT)
        try:
            wait_for(tmp_path / 'hanging')
        finally:
            process.terminate()
            process.wait()
    assert (tmp_path / 'hanging').exists(), (tmp_path / 'output').read_text()
    assert 'the first check printed this' in (tmp_path / 'output').read_text()


# --- the other checks of check_reference_5b_safety and check_reference_5b_static ---

def run_deadline_probe(monkeypatch, delivers=10**9, pending=0, publish_takes=0.0, misses=True, stall=0.0):
    """check_deadline_events() with the real probe on a stand-in rclpy, in simulated time.

    The subscription gets the first *delivers* samples. *pending* events are ready while the
    probe publishes; with *stall* the executor reaches them only that long after the last
    publication. With *misses*, DDS reports a deadline missed every 0.2 s after the last sample.
    """
    clock, callbacks, queue, sent, state = [100.0], {}, [], [], {}

    def spin_once(node, timeout_sec):
        stopped, state['seen'] = state['seen'] == len(sent), len(sent)
        if queue:
            clock[0] += 0.01
            queue.pop()
            state['due'] = clock[0] + 0.2
            return callbacks['sample'](None)
        if sent and state['pending'] and (stopped or not stall):
            clock[0] += stall
            state['pending'] -= 1
            return callbacks['event'](None)
        clock[0] += timeout_sec
        if misses and state['due'] is not None and clock[0] >= state['due']:
            state['due'] += 0.2
            callbacks['event'](None)

    def publish(message):
        clock[0] += publish_takes
        sent.append(clock[0])
        if len(sent) <= delivers:
            queue.append(message)

    node = SimpleNamespace(
        create_subscription=lambda _type, _topic, callback, _qos, event_callbacks: callbacks.update(sample=callback),
        create_publisher=lambda *_: SimpleNamespace(publish=publish))

    def module(name, **names):
        monkeypatch.setitem(sys.modules, name, ModuleType(name))
        vars(sys.modules[name]).update(names)

    compat = SimpleNamespace(ERROR=SimpleNamespace(name='ERROR'))
    module('rclpy', init=lambda: None, create_node=lambda name: node, spin_once=spin_once)
    module('rclpy.duration', Duration=lambda **_: None)
    module('rclpy.qos', QoSProfile=lambda **_: None, ReliabilityPolicy=SimpleNamespace(RELIABLE=1),
           QoSCompatibility=compat, qos_check_compatible=lambda *_: (compat.ERROR, ''))
    module('rclpy.event_handler', SubscriptionEventCallbacks=lambda deadline: callbacks.update(event=deadline))
    module('std_msgs', msg=None)
    module('std_msgs.msg', Empty=lambda: None)

    def run(argv, **_):
        clock[0] = 100.0
        del queue[:], sent[:]
        state.update(pending=pending, due=None, seen=0)
        output = io.StringIO()
        with monkeypatch.context() as patch:
            patch.setitem(sys.modules, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
            patch.setattr(sys, 'argv', argv[2:])
            patch.setattr(sys, 'stdout', output)
            exec(compile(argv[2], 'DEADLINE_PROBE', 'exec'), {'__name__': '__main__'})
        return done(0, output.getvalue())
    monkeypatch.setattr(safety, 'subprocess', SimpleNamespace(run=run))
    return safety.check_deadline_events()


@pytest.mark.parametrize('world, reason', [
    ({}, None),
    ({'pending': 3}, 'an event came while samples arrived in time'),
    ({'pending': 3, 'publish_takes': 0.25}, None),
    ({'delivers': 0}, 'received nothing'),
    ({'delivers': 0, 'pending': 3, 'publish_takes': 0.25}, 'received nothing'),
    ({'delivers': 1}, 'an event came while samples arrived in time'),
    ({'misses': False}, 'no new event'),
    ({'misses': False, 'pending': 1, 'stall': 0.3}, 'no new event'),
    ({'misses': False, 'pending': 1, 'stall': 1.3}, 'never idle'),
    ({'pending': 1, 'stall': 0.3}, None),
], ids=['on-time', 'events-without-a-gap', 'events-after-a-stall', 'no-sample', 'no-sample-but-events',
        'delivery-stops-early', 'no-event-after-the-stop', 'only-an-old-event-handled-late',
        'executor-stalled-after-the-stop', 'old-event-then-new-ones'])
def test_deadline_events_count_only_after_a_missed_deadline(monkeypatch, capsys, world, reason):
    assert run_deadline_probe(monkeypatch, **world) is (reason is None), capsys.readouterr().out
    printed = capsys.readouterr().out
    assert all(rmw in printed for rmw in safety.DDS_RMWS)
    assert reason is None or printed.count(reason) == len(safety.DDS_RMWS), printed


def deadline_record(**changes):
    """What the probe prints on a healthy run: five samples, idle, then two missed deadlines."""
    return {'log': [['sample', 10.0 + i / 10] for i in range(5)] + [['idle', 10.4], ['event', 10.6], ['event', 10.8]],
            'sent': [10.0 + i / 10 for i in range(5)], 'started': 9.9, 'stopped': 10.45,
            'compatibility': 'ERROR', **changes}


@pytest.mark.parametrize('changes, reason', [
    ({}, None),
    ({'log': [['event', 9.5]] + deadline_record()['log']}, 'before the first sample'),
    # Pending since before the stop, and handled late: the executor was busy all the time.
    ({'log': [e for e in deadline_record()['log'] if e[0] != 'idle']}, 'never idle'),
    # Handled after an idle wait, but before a deadline can have passed since the last sample.
    ({'log': deadline_record()['log'][:6] + [['event', 10.5]]}, 'no new event'),
    # The samples came only after the stop.
    ({'started': 9.0, 'sent': [9.1], 'stopped': 9.2}, 'received nothing'),
    ({'compatibility': 'OK'}, 'default publisher'),
], ids=['healthy', 'event-first', 'no-idle-wait', 'event-too-early', 'samples-too-late', 'qos-compatible'])
def test_deadline_record_is_judged_by_its_times(changes, reason):
    wrong, _ = safety.judge_deadline(deadline_record(**changes))
    assert wrong is None if reason is None else reason in wrong


ECHO = ('header:\n  frame_id: \'\'\nstatus:\n- level: "\\x03"\n  name: /robot/sensors\n  message: Stale\n'
        '- level: "\\x0%d"\n  name: \'/robot/sensors/lidar_driver: scan\'\n  message: no scan\n---\n')
POLLED = 'ERROR/STALE: /robot/sensors, /robot/sensors/lidar_driver: scan, /robot\n'


@pytest.mark.parametrize('level, judged, expected', [
    (3, done(1, POLLED), True),
    (3, done(1, '', "ModuleNotFoundError: No module named 'diagnostic_msgs'\n"), False),
    (3, done(1, 'ERROR/STALE: /robot/sensors, /robot\n'), False),
    (0, done(1, POLLED), False),
    (3, done(0, POLLED), False),
], ids=['stale', 'poll-crashed', 'only-the-group', 'item-is-ok', 'poll-exits-0'])
def test_health_poll_must_judge_the_stale_item(monkeypatch, tmp_path, level, judged, expected):
    process = SimpleNamespace(pid=0, wait=lambda timeout: 0)
    monkeypatch.setattr(safety, 'subprocess', SimpleNamespace(
        run=lambda argv, **_: done(0, ECHO % level) if 'echo' in argv else judged,
        Popen=lambda *_, **__: process, DEVNULL=None, TimeoutExpired=subprocess.TimeoutExpired))
    monkeypatch.setattr(safety, 'time', SimpleNamespace(sleep=lambda seconds: None))
    monkeypatch.setattr(safety.os, 'killpg', lambda pid, sig: None)
    assert safety.check_health_poll(tmp_path) is expected


@pytest.mark.parametrize('names, expected', [
    ('lidar_driver: scan', True),
    ('/robot/sensors/lidar_driver: scan', True),
    ('/robot, /robot/sensors/lidar_driver: scanner, /robot/sensors/lidar_driver: scan', True),
    ('/robot/sensors/lidar_driver: scanner', False),
    ('/robot/sensors/front_lidar_driver: scan', False),
    ('/robot/sensors/lidar_driver: scan/raw', False),
    ('/robot, /robot/sensors/lidar_driver: scanner, /robot/motors/motor_driver: status', False),
    ('other', False),
])
def test_health_poll_item_is_a_whole_name(names, expected):
    assert safety.poll_failed('ERROR/STALE: %s\n' % names, 'lidar_driver: scan') is expected


REFUSED_COPY = 'rclpy._rclpy_pybind11.RCLError: error creating node: %s\n' % NO_FILES


def fake_keystore(argv):
    """What `ros2 security` leaves behind: an enclave whose shared files are links."""
    if argv[:3] == ['ros2', 'security', 'create_enclave']:
        enclave = Path(argv[3] + '/enclaves' + argv[4])
        enclave.mkdir(parents=True)
        (enclave / 'key.pem').touch()
        for name in ('identity_ca.cert.pem', 'permissions_ca.cert.pem', 'governance.p7s'):
            (enclave / name).symlink_to('../missing/' + name)
    return done(0)


@pytest.mark.parametrize('result, expected', [
    (done(1, '', REFUSED_COPY), True),
    # Humble reports the reason first and ends with an unrelated line.
    (done(1, '', "  'couldn't find all security files!, at ./src/participant.cpp:274'\n"
                 "RCLError: error creating node: rcl node's rmw handle is invalid, at ./src/rcl/node.c:415\n"), True),
    (done(1, '', 'OSError: [Errno 28] No space left on device\n'), False),
    (done(1, '', "SECURITY ERROR: directory '/x' does not exist., at ./src/rcl/security.c:203\n"), False),
    (done(-11), False),
    (done(0, '', REFUSED_COPY), False),
], ids=['missing-files', 'missing-files-on-humble', 'no-space', 'wrong-directory', 'crash', 'starts-anyway'])
def test_enclave_only_copy_must_fail_for_its_missing_files(monkeypatch, tmp_path, result, expected):
    def run(argv, **kwargs):
        if argv[0] == sys.executable and 'enclave-only' in kwargs['env']['ROS_SECURITY_KEYSTORE']:
            return result
        return fake_keystore(argv)
    monkeypatch.setattr(safety, 'subprocess', SimpleNamespace(run=run))
    assert safety.check_bundle_enforce(tmp_path) is expected


def test_rotation_bundle_itself_must_start(monkeypatch, tmp_path):
    monkeypatch.setattr(safety, 'subprocess', SimpleNamespace(
        run=lambda argv, **_: done(1, '', REFUSED_COPY) if argv[0] == sys.executable else fake_keystore(argv)))
    assert safety.check_bundle_enforce(tmp_path) is False


@pytest.mark.parametrize('stderr, expected', [
    ('/fleet/robot_a/driver: missing identity_ca.cert.pem\n', True),
    ('bash: line 40: stat: command not found\n', False),
    ('/fleet/robot_a/driver: key.pem not 0600\n', False),
], ids=['missing-link-target', 'missing-tool', 'wrong-mode'])
def test_rotation_check_must_reject_the_copy_for_its_links(monkeypatch, tmp_path, stderr, expected):
    def run(argv, **_):
        if argv[0] == 'bash' and 'old-a' in argv[2].splitlines()[-1]:
            return done(1, '', stderr)
        if argv[0] == 'bash':
            key = Path(argv[2].splitlines()[-1].split()[1]) / 'enclaves/fleet/robot_a/driver/key.pem'
            key.parent.mkdir(parents=True)
            key.touch()
        return fake_keystore(argv)
    monkeypatch.setattr(static, 'subprocess', SimpleNamespace(run=run))
    monkeypatch.setattr(static.tempfile, 'mkdtemp', lambda prefix: str(tmp_path))
    assert static.check_rotation_bundle() is expected


# --- the generated enclaves (check_generated_sros2) ---

TARGET = '/robot_1/sros2_probe_robot_1'
CLIENT_FAILED = ('RCLError: failed to create client: create_client() failed to create response DataReader, '
                 'at ./src/rmw_client.cpp:334, at ./src/rcl/client.c:146')


def client_refused(service, topic='rr%sReply', endpoint='reader'):
    return endpoint_refused((topic + ' topic not found in allow rule.') % service, endpoint)


def observer_process(result, stdout='', rc=0):
    """A finished observer: what it logged to stdout, then its JSON line."""
    text = stdout + (json.dumps(result) + '\n' if result is not None else '')
    return SimpleNamespace(pid=0, returncode=rc, communicate=lambda timeout=None: (text.encode(), None))


@pytest.fixture
def run_generated_gate(monkeypatch, tmp_path):
    """The whole gate with a real generated package; ROS processes are replaced."""
    package = generated.PACKAGE
    robots = ['/%s/robot_%d' % (package, i) for i in (1, 2)]
    targets = ['/robot_%d/%s_robot_%d' % (i, package, i) for i in (1, 2)]
    real_run = generated.run
    logs = {'fleet.launch.py': ('', ''), 'bringup.launch.py': ('', '')}

    def run(command, env, timeout, cwd=None):
        if command[0] == sys.executable:
            return real_run(command, env, timeout, cwd)
        if 'generate_artifacts' in command:
            keystore = Path(command[command.index('-k') + 1])
            for robot in robots:
                (keystore / 'enclaves' / robot.lstrip('/')).mkdir(parents=True)
                (keystore / 'enclaves' / robot.lstrip('/') / 'permissions.p7s').touch()
        return None

    def gate(change_state, stdout='', stderr='', state_after=generated.ACTIVE):
        def start_observer(work, env, config, name):
            log = io.BytesIO(b'')
            if name == 'measure':
                return observer_process({'endpoints': {
                    'publish': ['/rosout'], 'subscribe': [], 'reply': ['/observer/get_parameters'],
                    'request': []}}), log
            result = {'states': dict.fromkeys(config['ready'], generated.ACTIVE),
                      'logged': [t.strip('/').replace('/', '.') for t in targets]}
            if 'deny' in config:
                result.update(change_state=change_state, state_after=state_after)
                return observer_process(result, stdout), io.BytesIO(stderr.encode())
            if name == 'observe_missing':
                died = ('[ERROR] [node-1]: process has died [pid 2, exit code 1, cmd \'node --enclave %s \']\n'
                        "[node-1] error creating node: %s\n" % (robots[0], NO_FILES))
                logs['fleet.launch.py'] = (died, died)
            return observer_process(result), log

        monkeypatch.setattr(generated, 'run', run)
        monkeypatch.setattr(generated, 'sourced_env', lambda setup, base: dict(base))
        monkeypatch.setattr(generated, 'start_observer', start_observer)
        monkeypatch.setattr(generated, 'proc_environ', lambda pid: {})
        monkeypatch.setattr(generated, 'proc_cmdline', lambda pid: ['--enclave', generated.OBSERVER])
        monkeypatch.setattr(generated, 'start_launch', lambda work, env, commands, launch_file, case: (
            SimpleNamespace(pid=0), launch_file, {}))
        monkeypatch.setattr(generated, 'stop_launch', lambda process, log: logs[log])
        monkeypatch.setattr(generated, 'check_process_enclaves', lambda pid, assignments, expected: expected)
        monkeypatch.setattr(generated, 'launched', lambda pid, count: [1] * count)
        monkeypatch.setattr(generated.subprocess, 'run', lambda argv, **kwargs: (
            done(1, '', NO_FILES) if argv[:2] == ['ros2', 'run'] else subprocess_run(argv, **kwargs)))
        return generated.gate(tmp_path)

    subprocess_run = subprocess.run
    return gate


NOT_CREATED = {
    'rcl-error-without-a-reason': ('RCLError: could not create client', ''),
    'response-reader-without-a-reason': (CLIENT_FAILED, ''),
    'refusal-of-another-robot': (
        CLIENT_FAILED, client_refused('/robot_2/sros2_probe_robot_2/change_state')),
    'refusal-of-get-state': (CLIENT_FAILED, client_refused(TARGET + '/get_state')),
    'memory-error': ('MemoryError: ', ''),
    'type-error': ("TypeError: create_client() missing 1 required positional argument: 'srv_name'", ''),
    'runtime-error': ('RuntimeError: unrelated', client_refused(TARGET + '/change_state')),
    'wrong-service-name': ('InvalidServiceNameException: Invalid service name', ''),
}


@pytest.mark.parametrize('error, stdout', NOT_CREATED.values(), ids=NOT_CREATED)
def test_generated_gate_fails_when_the_client_was_not_refused(run_generated_gate, error, stdout):
    with pytest.raises(generated.GateFailure) as failure:
        run_generated_gate({'created': False, 'error': error}, stdout)
    assert error.split(':', 1)[0] in str(failure.value)


@pytest.mark.parametrize('stdout, stderr', [
    (client_refused(TARGET + '/change_state'), ''),
    ('', client_refused(TARGET + '/change_state')),
    (client_refused(TARGET + '/change_state', 'rq%sRequest', 'writer'), ''),
], ids=['reader-on-stdout', 'reader-on-stderr', 'request-writer'])
def test_generated_gate_accepts_the_middlewares_own_refusal(run_generated_gate, stdout, stderr):
    report = run_generated_gate({'created': False, 'error': CLIENT_FAILED}, stdout, stderr)
    assert report['cases']['positive_fleet']['change_state'] == 'DENIED'


def test_generated_gate_needs_the_allowed_operation_to_answer(run_generated_gate):
    refusal = client_refused(TARGET + '/change_state')
    with pytest.raises(generated.GateFailure):
        run_generated_gate({'created': False, 'error': CLIENT_FAILED}, refusal, state_after=None)


@pytest.mark.parametrize('attempt', [
    {'created': True, 'service_ready': True, 'response': None},
    {'created': True, 'service_ready': True, 'response': True},
], ids=['no-answer', 'delivered'])
def test_generated_gate_fails_when_the_client_was_created(run_generated_gate, attempt):
    with pytest.raises(generated.GateFailure):
        run_generated_gate(attempt)


def test_observer_output_keeps_what_fast_dds_prints_on_stdout():
    refusal = client_refused(TARGET + '/change_state')
    result, output = generated.finish_observer(
        observer_process({'pid': 1}, refusal), io.BytesIO(b'[rcl]: Found security directory: /ks\n'), 1)
    assert result == {'pid': 1}
    assert 'Error checking creation of local reader' in output and 'Found security directory' in output


def test_failed_observer_reports_both_streams():
    # Node creation is refused: the observer exits before it prints its JSON line.
    refusal = endpoint_refused('rt/rosout topic not found in allow rule.')
    with pytest.raises(generated.GateFailure) as failure:
        generated.finish_observer(observer_process(None, refusal, rc=1), io.BytesIO(b'Traceback\n'), 1)
    assert 'rt/rosout topic not found in allow rule' in str(failure.value) and 'Traceback' in str(failure.value)


def test_unfinished_observer_reports_both_streams(monkeypatch, tmp_path):
    # main() puts tests/ on the path for this import.
    monkeypatch.syspath_prepend(str(Path(generated.__file__).parent))
    process = subprocess.Popen(
        [sys.executable, '-c', 'import sys, time; print("refused on stdout", flush=True); '
         'open(sys.argv[1], "w").close(); time.sleep(60)', str(tmp_path / 'printed')],
        stdout=subprocess.PIPE, start_new_session=True)
    try:
        wait_for(tmp_path / 'printed')
        with pytest.raises(generated.GateFailure) as failure:
            generated.finish_observer(process, io.BytesIO(b'refused on stderr\n'), 0.2)
    finally:
        process.kill()
        process.wait()
    assert 'refused on stdout' in str(failure.value) and 'refused on stderr' in str(failure.value)


class RCLError(RuntimeError):
    """The class of rclpy's C extension; it derives from RuntimeError on every distribution."""


@pytest.mark.parametrize('raised, recorded', [
    (RCLError('failed to create client'), True), (MemoryError(), False),
    (TypeError('unexpected keyword'), False), (RuntimeError('unrelated'), False),
], ids=['rcl-error', 'memory-error', 'type-error', 'runtime-error'])
def test_observer_records_only_the_error_of_a_refused_client(monkeypatch, tmp_path, raised, recorded):
    class Node:
        def __init__(self, name):
            pass

        def create_client(self, kind, name):
            if name.endswith('/change_state'):
                raise raised
            future = SimpleNamespace(done=lambda: True, result=lambda: SimpleNamespace(
                current_state=SimpleNamespace(id=generated.ACTIVE)))
            return SimpleNamespace(service_is_ready=lambda: True, call_async=lambda request: future)

        def create_subscription(self, *_):
            pass

        def destroy_node(self):
            pass

    def module(name, **names):
        monkeypatch.setitem(sys.modules, name, ModuleType(name))
        vars(sys.modules[name]).update(names)

    def ignore(*_, **__):
        pass

    module('rclpy', init=ignore, spin_once=ignore, spin_until_future_complete=ignore, try_shutdown=ignore)
    module('rclpy.impl')
    module('rclpy.impl.implementation_singleton', rclpy_implementation=SimpleNamespace(RCLError=RCLError))
    module('rclpy.node', Node=Node)
    module('rclpy.qos', QoSProfile=ignore, DurabilityPolicy=SimpleNamespace(TRANSIENT_LOCAL=1),
           ReliabilityPolicy=SimpleNamespace(RELIABLE=1))
    module('lifecycle_msgs')
    module('lifecycle_msgs.srv', ChangeState=SimpleNamespace(Request=ignore), GetState=SimpleNamespace(Request=ignore))
    module('rcl_interfaces')
    module('rcl_interfaces.msg', Log=None)
    clock = iter(range(1000))
    monkeypatch.setattr(generated, 'time', SimpleNamespace(monotonic=lambda: next(clock)))
    config = tmp_path / 'observe.json'
    config.write_text(json.dumps({'mode': 'observe', 'targets': [TARGET], 'ready': [TARGET],
                                  'ready_timeout': 10.0, 'deny': TARGET}), encoding='utf-8')
    if recorded:
        result = generated.observer_main(str(config))
        assert result['change_state'] == {'created': False, 'error': 'RCLError: failed to create client'}
    else:
        with pytest.raises(type(raised)):
            generated.observer_main(str(config))
