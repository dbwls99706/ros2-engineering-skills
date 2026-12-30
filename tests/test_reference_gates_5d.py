"""The verdicts of tests/check_reference_runtime_5d.py, driven with outcomes that must not pass.

ROS is not needed: the steps are the real ones, and only what they observe (the processes
they start and the bag they read) is replaced. The gate itself runs on real ROS 2.
"""

from pathlib import Path
import re
import sys
from types import ModuleType, SimpleNamespace
import unittest

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests import check_reference_runtime_5d as gate  # noqa: E402

SENT = ['sample %d' % i for i in range(10)]


def install(monkeypatch, modules):
    """Stand-in modules {dotted name: attributes}, each parent package included."""
    for name, attributes in modules.items():
        module = ModuleType(name)
        module.__path__ = []
        for key, value in attributes.items():
            setattr(module, key, value)
        monkeypatch.setitem(sys.modules, name, module)
        if '.' in name:
            parent, child = name.rsplit('.', 1)
            setattr(sys.modules[parent], child, module)


# The bag regression step -------------------------------------------------------

class BagRun:
    """What the step sees of its run: the exit status, the decoys and the recorded bag.

    The processes are not started; the bag holds *output* on /output_topic."""

    def __init__(self, monkeypatch, tmp_path):
        self.output, self.block_rc, self.decoys_alive, self.finalized = list(SENT), 0, True, True
        self.block = self.block_env = None
        run = self

        class Reader:
            def open(self, storage, _converter):
                assert storage.uri.endswith('/test_output')
                self.left = [('/other_topic', 'noise')] + [('/output_topic', payload) for payload in run.output]

            def has_next(self):
                return bool(self.left)

            def read_next(self):
                return (*self.left.pop(0), 0)

        install(monkeypatch, {
            'rosbag2_py': {'SequentialReader': Reader, 'StorageOptions': SimpleNamespace,
                           'ConverterOptions': SimpleNamespace},
            'rclpy': {}, 'rclpy.serialization': {'deserialize_message': lambda data, kind: kind(data=data)},
            'std_msgs': {}, 'std_msgs.msg': {'String': SimpleNamespace}})
        monkeypatch.setattr(gate, '_spawn', self.spawn)
        monkeypatch.setattr(gate, '_stop', lambda _process: None)
        monkeypatch.setattr(gate, '_write_input_bag', lambda _path: None)
        monkeypatch.setattr(gate.tempfile, 'tempdir', str(tmp_path))

    def spawn(self, cmd, cwd=None, env=None):
        if cmd[0] != 'bash':
            return SimpleNamespace(poll=lambda: None if self.decoys_alive else -15)
        self.block, self.block_env = Path(cmd[1]).read_text(), env
        (cwd / 'test_output').mkdir()
        if self.finalized:
            (cwd / 'test_output' / 'metadata.yaml').touch()
        return SimpleNamespace(wait=lambda: self.block_rc)


@pytest.fixture
def bag_run(monkeypatch, tmp_path):
    return BagRun(monkeypatch, tmp_path)


@pytest.mark.parametrize('received,difference', [
    pytest.param(SENT[:1], '1 messages for 10 sent; lost: ' + ', '.join(map(repr, SENT[1:])), id='one-of-ten'),
    pytest.param(SENT[1:], "9 messages for 10 sent; lost: 'sample 0'", id='first-lost'),
    pytest.param(SENT[:-1], "9 messages for 10 sent; lost: 'sample 9'", id='last-lost'),
    pytest.param(SENT + SENT[-1:], "11 messages for 10 sent; repeated: 'sample 9'", id='last-repeated'),
    pytest.param(SENT[:5] + SENT[4:], "11 messages for 10 sent; repeated: 'sample 4'", id='middle-repeated'),
    pytest.param(SENT[:4] + [SENT[5], SENT[4]] + SENT[6:],
                 "10 messages for 10 sent; order changed: 'sample 5' came before 'sample 4'", id='two-swapped'),
    pytest.param(SENT[::-1], "10 messages for 10 sent; order changed: 'sample 9' came before 'sample 0'",
                 id='reversed'),
    pytest.param(SENT[:-1] + SENT[-2:-1], "10 messages for 10 sent; lost: 'sample 9'; repeated: 'sample 8'",
                 id='lost-and-repeated-same-count'),
    pytest.param(SENT[:-1] + ['sample X'], "10 messages for 10 sent; lost: 'sample 9'; never sent: 'sample X'",
                 id='foreign-payload'),
])
def test_bag_step_rejects_an_output_that_is_not_the_input(bag_run, received, difference):
    bag_run.output = received
    with pytest.raises(AssertionError) as error:
        gate.step_bag_regression_block()
    assert str(error.value).endswith(': ' + difference)


def test_bag_step_accepts_the_input_unchanged(bag_run):
    gate.step_bag_regression_block()


@pytest.mark.parametrize('field,value,reason', [
    ('output', [], 'message'),
    ('block_rc', 1, 'block exited 1'),
    ('decoys_alive', False, 'the block stopped a process it did not start'),
    ('finalized', False, 'no finalized output bag'),
], ids=['empty-output', 'block-rc-1', 'decoy-signalled', 'bag-not-finalized'])
def test_bag_step_keeps_its_process_checks(bag_run, field, value, reason):
    setattr(bag_run, field, value)
    with pytest.raises(AssertionError, match=reason):
        gate.step_bag_regression_block()


def test_bag_step_runs_the_block_with_the_delay_it_documents(monkeypatch, bag_run):
    # Fast DDS announces a participant in a burst of half a second and then every 3 s. A run that
    # misses the burst loses what play sends before that: with 2 s it was up to all ten messages.
    monkeypatch.delenv('PLAY_DELAY_S', raising=False)
    gate.step_bag_regression_block()
    assert 'PLAY_DELAY_S' not in bag_run.block_env
    assert float(re.search(r'--delay "\$\{PLAY_DELAY_S:-(\d+)\}"', bag_run.block).group(1)) > 3.5


def test_the_relay_subscribes_before_it_advertises_and_changes_nothing(monkeypatch):
    # The block starts play once the output topic exists: by then the relay has to listen.
    published, endpoints, callbacks = [], [], []

    def create_publisher(_type, topic, _depth):
        endpoints.append(topic)
        return SimpleNamespace(publish=lambda msg: published.append(msg.data))

    def create_subscription(_type, topic, callback, _depth):
        endpoints.append(topic)
        callbacks.append(callback)

    def spin(_node):
        for payload in SENT:
            callbacks[0](SimpleNamespace(data=payload))

    node = SimpleNamespace(create_publisher=create_publisher, create_subscription=create_subscription)
    install(monkeypatch, {'rclpy': {'init': lambda: None, 'create_node': lambda _name: node, 'spin': spin},
                          'std_msgs': {}, 'std_msgs.msg': {'String': SimpleNamespace}})
    exec(compile(gate.RELAY, 'relay', 'exec'), {})
    assert published == SENT == [f'sample {i}' for i in range(10)]
    assert endpoints == ['/input_topic', '/output_topic']


# The motion example --------------------------------------------------------------

def unittest_result(outcome):
    """What unittest records for one test with this outcome, or for no test at all."""
    class Motion(unittest.TestCase):
        @classmethod
        def setUpClass(cls):
            if outcome == 'setup-error':
                raise RuntimeError('Context.init() must only be called once')

        def test_robot_moves(self):
            if outcome == 'skipped':
                self.skipTest('no simulator')
            if outcome == 'crash':
                raise RuntimeError('rcl node is invalid')
            self.assertTrue(outcome != 'no-odometry', 'no odometry before the command')
            self.assertGreater(0.0 if outcome.startswith('still') else 0.2, 0.1, 'robot did not move forward')

        def tearDown(self):
            if outcome == 'still-then-crash':
                raise RuntimeError('rcl node is invalid')

    result = unittest.TestResult()
    if outcome != 'no-test':
        unittest.defaultTestLoader.loadTestsFromTestCase(Motion).run(result)
    return result


def run_motion_step(monkeypatch, moving, still):
    monkeypatch.setattr(gate, '_sim_motion', lambda moves: unittest_result(moving if moves else still))
    gate.step_sim_motion_mock_odometry()


@pytest.mark.parametrize('moving,still', [
    ('moves', 'no-odometry'), ('moves', 'crash'), ('moves', 'setup-error'),
    ('no-test', 'still'), ('skipped', 'still'), ('still', 'still'), ('crash', 'still'),
    ('moves', 'still-then-crash'), ('moves', 'skipped'), ('moves', 'moves'),
])
def test_motion_step_needs_the_missing_motion_as_the_reason(monkeypatch, moving, still):
    with pytest.raises(AssertionError):
        run_motion_step(monkeypatch, moving, still)


def test_motion_step_accepts_a_moving_and_a_stationary_robot(monkeypatch):
    run_motion_step(monkeypatch, 'moves', 'still')


# The controller loading example --------------------------------------------------

CASE = '<testcase classname="t" name="test_joint_state_broadcaster_active" time="1.0">%s</testcase>'
SKIP, FAILURE, ERROR = (CASE % f'<{tag} message="no" />' for tag in ('skipped', 'failure', 'error'))


def launch_report(*runs):
    """What launch_testing/junitxml.py writes (the same file from Humble to Rolling): a suite for each launch."""
    return '<testsuites name="n">%s</testsuites>' % ''.join(
        '<testsuite name="launch_tests" tests="%d" failures="%d" errors="%d" skipped="%d">%s</testsuite>' % (
            *(cases.count(tag) for tag in ('<testcase', '<failure', '<error', '<skipped')), cases) for cases in runs)


def run_controller_step(monkeypatch, tmp_path, report, returncode=0):
    """The step with a launch_test that writes this report (None: none) and exits with this status."""
    def spawn(cmd, **_kwargs):
        if '--junit-xml' in cmd and report is not None:
            Path(cmd[cmd.index('--junit-xml') + 1]).write_text(report)
        return SimpleNamespace(communicate=lambda: ('output of launch_test', None), returncode=returncode,
                               poll=lambda: returncode)

    monkeypatch.setattr(gate, '_spawn', spawn)
    monkeypatch.setattr(gate.tempfile, 'tempdir', str(tmp_path))
    gate.step_controller_loading_root()


@pytest.mark.parametrize('report,reason', [
    (launch_report(''), 'launch_test ran'),
    (launch_report(), 'launch_test ran'),
    (launch_report(CASE.replace('broadcaster_active', 'other') % ''), 'launch_test ran'),
    (launch_report(SKIP), 'launch_test ran'),
    (launch_report(FAILURE), 'launch_test ran'),
    (launch_report(ERROR), 'launch_test ran'),
    (launch_report(SKIP, CASE % ''), 'launch_test ran'),
    (launch_report(FAILURE + CASE % ''), 'launch_test ran'),
    (launch_report(CASE % '', CASE % ''), 'launch_test ran'),
    (launch_report(CASE % '').replace('skipped="0"', 'skipped="1"'), "launch_test ran .*'skipped': '1'"),
    (launch_report(CASE % '')[:-5], 'no readable report'),
    ('', 'no readable report'),
    (None, 'no readable report'),
], ids=['no-test', 'no-suite', 'other-test', 'skipped', 'failure', 'error', 'skipped-then-passed',
        'failed-then-passed', 'passed-twice', 'skipped-subtest', 'cut-off', 'empty-file', 'no-file'])
def test_controller_step_needs_the_documented_test_to_have_passed_once(monkeypatch, tmp_path, report, reason):
    with pytest.raises(AssertionError, match=reason):
        run_controller_step(monkeypatch, tmp_path, report)


def test_controller_step_accepts_the_passed_test_only_with_exit_0(monkeypatch, tmp_path):
    run_controller_step(monkeypatch, tmp_path, launch_report(CASE % ''))
    with pytest.raises(AssertionError, match='output of launch_test'):
        run_controller_step(monkeypatch, tmp_path, launch_report(CASE % ''), returncode=1)


# The lifecycle step ------------------------------------------------------------

LIFECYCLE_ANSWERS = {'get': '/c5d_lifecycle_probe: unconfigured [1]\n',
                     'list': '- configure [1]\n\tStart: unconfigured\n\tGoal: configuring\n'}


def run_lifecycle_step(monkeypatch, answer):
    """The step with *answer*(verb, seconds of discovery) -> (exit status, output) in place of ros2.

    A call takes the time that ros2 needs, on a clock of its own."""
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(gate, 'time', SimpleNamespace(
        monotonic=lambda: clock.now, sleep=lambda s: setattr(clock, 'now', clock.now + s)))
    monkeypatch.setattr(gate, '_spawn', lambda *_args, **_kwargs: None)
    monkeypatch.setattr(gate, '_stop', lambda _node: None)
    asked = []

    def ros2(group, verb, *args, **_kwargs):
        assert group == 'lifecycle' and '--no-daemon' in args
        spin = float(args[args.index('--spin-time') + 1]) if '--spin-time' in args else 0.5
        clock.now += 1 + spin
        asked.append((verb, spin))
        code, out = answer(verb, spin)
        return SimpleNamespace(returncode=code, stdout=out, stderr='')

    monkeypatch.setattr(gate, '_ros2', ros2)
    gate.step_lifecycle_get_and_list()
    return asked


def test_lifecycle_step_outlasts_a_lost_first_announcement(monkeypatch):
    # Fast DDS announces a participant again after 3 s. A query that waits less can miss a
    # running node each time it is asked.
    asked = run_lifecycle_step(monkeypatch, lambda verb, spin: (
        (0, LIFECYCLE_ANSWERS[verb]) if spin > 3 else (1, 'Node not found\n')))
    assert {verb for verb, _ in asked} == {'get', 'list'}


@pytest.mark.parametrize('verb', ['get', 'list'])
@pytest.mark.parametrize('answer', [(1, 'Node not found\n'), (0, ''), (0, '/c5d_lifecycle_probe: active [3]\n'),
                                    (1, LIFECYCLE_ANSWERS['get'] + LIFECYCLE_ANSWERS['list'])],
                         ids=['not-found', 'nothing', 'another-state', 'exit-1'])
def test_lifecycle_step_needs_both_answers(monkeypatch, verb, answer):
    with pytest.raises(AssertionError, match=verb):
        run_lifecycle_step(monkeypatch, lambda asked, _spin: (
            answer if asked == verb else (0, LIFECYCLE_ANSWERS[asked])))


def test_lifecycle_step_asks_once_when_the_node_is_found(monkeypatch):
    asked = run_lifecycle_step(monkeypatch, lambda verb, _spin: (0, LIFECYCLE_ANSWERS[verb]))
    assert sorted(verb for verb, _ in asked) == ['get', 'list']


# The list of steps ---------------------------------------------------------------

# What each step has to do first, written down apart from the gate: {step: (helper, what tells it apart)}.
STEP_ACTIONS = {
    'bag_regression_block': ('_bag_block_run', 'real ros2'),
    'bag_regression_recorder_killed': ('_bag_block_run', 'ros2 shim'),
    'controller_loading_root': ('_controller_loading', ''),
    'controller_loading_namespaced': ('_controller_loading', 'robot_1'),
    'sim_motion_mock_odometry': ('_sim_motion', True),
    'health_monitor_sim_time': ('_fence', 'class HealthMonitor'),
    'lifecycle_get_and_list': ('_spawn', gate.LIFECYCLE_NODE),
    'bag_files_offline': ('check_bags', None),
}


class Reached(Exception):
    """A step came to the helper that does its work."""


def steps_of_the_gate(monkeypatch, tmp_path, failing=(), hanging=()):
    """(exit status of the gate, [(step, its first action)]); a step in *failing* exits 1,
    one in *hanging* does not end.

    main() runs as it is, and its children run in this process up to their first action."""
    started = []

    def reach(module, name, detail):
        def helper(*args, **kwargs):
            raise Reached(name, detail(*args, **kwargs))
        monkeypatch.setattr(module, name, helper)

    def child(command, **_kwargs):
        assert Path(command[1]) == Path(gate.__file__)
        status = 1
        with monkeypatch.context() as patch:
            patch.setattr(sys, 'argv', command[1:])
            try:
                gate.main()
            except Reached as reached:
                started.append((command[-1], reached.args))
                status = int(command[-1] in failing)
            except (KeyError, AssertionError) as error:
                started.append((command[-1], repr(error)))

        def wait(timeout=None):
            if command[-1] in hanging and timeout is not None:
                raise TimeoutError
            return status
        return SimpleNamespace(pid=None, wait=wait)

    from tests import check_reference_tools_5d as tools
    reach(gate, '_bag_block_run', lambda _work, extra_path=None: 'ros2 shim' if extra_path else 'real ros2')
    reach(gate, '_controller_loading', lambda namespace: namespace)
    reach(gate, '_sim_motion', lambda moves: moves)
    reach(gate, '_fence', lambda _name, _lang, *needles: needles[0])
    reach(gate, '_spawn', lambda command: command[-1])
    reach(tools, 'check_bags', lambda _path: None)
    install(monkeypatch, {'rclpy': {}, 'rclpy.executors': {'SingleThreadedExecutor': None},
                          'std_srvs': {}, 'std_srvs.srv': {'Trigger': None}})
    for name in ('C5D_STATE', 'C5D_REAL_ROS2'):
        monkeypatch.setenv(name, '')  # the step sets them: restored after the test
    monkeypatch.setattr(gate, 'refused', lambda: False)
    monkeypatch.setattr(gate.shutil, 'which', lambda name: name)
    monkeypatch.setattr(gate.tempfile, 'tempdir', str(tmp_path))
    monkeypatch.setattr(gate, 'signal', SimpleNamespace(signal=lambda *_args: None, SIGTERM=None, SIGKILL=None))
    monkeypatch.setattr(gate.os, 'killpg', lambda *_args: None)
    monkeypatch.setattr(gate, 'subprocess', SimpleNamespace(
        Popen=child, run=lambda *_args, **_kwargs: SimpleNamespace(returncode=0), TimeoutExpired=TimeoutError))
    monkeypatch.setattr(sys, 'argv', [gate.__file__])
    return gate.main(), started


def test_the_gate_runs_each_step_once_and_as_what_it_is_named_for(monkeypatch, tmp_path):
    status, started = steps_of_the_gate(monkeypatch, tmp_path)
    assert status == 0 and sorted(started, key=str) == sorted(STEP_ACTIONS.items(), key=str)


@pytest.mark.parametrize('step', STEP_ACTIONS)
def test_one_failed_step_fails_the_gate(monkeypatch, tmp_path, capsys, step):
    status, started = steps_of_the_gate(monkeypatch, tmp_path, failing=(step,))
    assert status == 1 and len(started) == len(STEP_ACTIONS)
    assert f'FAILED: {step}: 1\n' in capsys.readouterr().out


def test_a_step_that_does_not_end_fails_the_gate(monkeypatch, tmp_path, capsys):
    step = gate.STEPS[0][0]
    status, started = steps_of_the_gate(monkeypatch, tmp_path, hanging=(step,))
    assert status == 1 and len(started) == len(STEP_ACTIONS)
    assert f'FAILED: {step}: timed out after' in capsys.readouterr().out


@pytest.mark.parametrize('edit', [
    lambda patch: patch.setattr(gate, 'STEPS', gate.STEPS[-1:]),
    lambda patch: patch.setattr(gate, 'STEPS', gate.STEPS[1:]),
    lambda patch: patch.setattr(gate, 'STEPS', gate.STEPS + gate.STEPS[:1]),
    lambda patch: patch.setattr(gate, 'STEPS', gate.STEPS[:-1] + (('bag_files', 12),)),
    lambda patch: patch.setattr(gate, 'step_health_monitor_sim_time', gate.step_lifecycle_get_and_list),
    lambda patch: patch.setattr(gate, 'step_controller_loading_namespaced', gate.step_controller_loading_root),
    lambda patch: patch.setattr(gate, 'step_bag_files_offline', lambda: None),
], ids=['only-the-last', 'one-gone', 'twice', 'wrong-name', 'another-step', 'root-for-namespaced', 'empty-step'])
def test_a_changed_list_of_steps_is_noticed(monkeypatch, tmp_path, edit):
    edit(monkeypatch)
    assert sorted(steps_of_the_gate(monkeypatch, tmp_path)[1], key=str) != sorted(STEP_ACTIONS.items(), key=str)
