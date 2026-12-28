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


def run_controller_step(monkeypatch, tmp_path, cases, returncode=0):
    """The step with a launch_test that exits with this status after these test cases."""
    def spawn(cmd, **_kwargs):
        if '--junit-xml' in cmd:
            Path(cmd[cmd.index('--junit-xml') + 1]).write_text(
                '<testsuites><testsuite name="launch_tests">%s</testsuite></testsuites>' % cases)
        return SimpleNamespace(communicate=lambda: ('output of launch_test', None), returncode=returncode,
                               poll=lambda: returncode)

    monkeypatch.setattr(gate, '_spawn', spawn)
    monkeypatch.setattr(gate.tempfile, 'tempdir', str(tmp_path))
    gate.step_controller_loading_root()


@pytest.mark.parametrize('cases', [
    '', CASE % '<skipped message="no"/>', CASE.replace('broadcaster_active', 'other') % '',
], ids=['no-test', 'skipped', 'other-test'])
def test_controller_step_needs_the_documented_test_to_have_run(monkeypatch, tmp_path, cases):
    with pytest.raises(AssertionError, match='launch_test ran'):
        run_controller_step(monkeypatch, tmp_path, cases)


def test_controller_step_accepts_the_passed_test_only_with_exit_0(monkeypatch, tmp_path):
    run_controller_step(monkeypatch, tmp_path, CASE % '')
    with pytest.raises(AssertionError, match='output of launch_test'):
        run_controller_step(monkeypatch, tmp_path, CASE % '', returncode=1)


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
