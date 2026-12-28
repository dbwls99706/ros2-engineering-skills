"""Synthetic checks of the C++ shutdown stress harness; live trials are a separate ROS gate."""

import json
import shutil
import signal
import subprocess
import sys
from types import SimpleNamespace

import pytest

from tests import check_generated_cpp_shutdown as stress
from tests import check_generated_fleet as fleet
from tests.test_fleet_service_probes import PENDING, Endpoint


def record(trial, sig, outcome, scenario='settled'):
    return {'trial': trial, 'scenario': scenario, 'signal': sig, 'returncode': 0, 'outcome': outcome}


def test_plan_alternates_sigint_timings_and_ends_with_one_sigterm():
    trials = stress.plan(4)
    assert trials[:4] == [('immediate', signal.SIGINT), ('settled', signal.SIGINT),
                          ('immediate', signal.SIGINT), ('settled', signal.SIGINT)]
    assert trials[-1] == ('settled', signal.SIGTERM)
    with pytest.raises(ValueError):
        stress.plan(0)


@pytest.mark.parametrize('code, outcome', [(0, 'clean'), (-11, 'signal:SIGSEGV'),
                                           (-6, 'signal:SIGABRT'), (1, 'exit:1'), (-200, 'signal:200')])
def test_exit_status_is_reported_not_reinterpreted(code, outcome):
    assert stress.classify(code) == outcome


def test_any_unclean_sigint_trial_fails_the_gate():
    records = [record(1, 'SIGINT', 'clean'), record(2, 'SIGINT', 'signal:SIGSEGV'),
               record(3, 'SIGTERM', 'clean')]
    summary = stress.summarize(records, require_sigterm=False)
    assert summary['status'] == 'fail'
    assert summary['sigint_trials'] == 2 and summary['sigint_clean'] == 1
    assert summary['failures'] == [{'trial': 2, 'scenario': 'settled', 'signal': 'SIGINT',
                                    'outcome': 'signal:SIGSEGV'}]


def test_sigterm_is_recorded_until_required():
    records = [record(1, 'SIGINT', 'clean'), record(2, 'SIGTERM', 'exit:1')]
    recorded = stress.summarize(records, require_sigterm=False)
    assert recorded['status'] == 'pass'
    assert recorded['sigterm_outcome'] == 'exit:1'
    assert recorded['recorded_only'][0]['signal'] == 'SIGTERM'
    assert stress.summarize(records, require_sigterm=True)['status'] == 'fail'


def test_missing_compiler_drops_only_the_backtrace(tmp_path):
    assert stress.build_shim(tmp_path, compiler='/nonexistent/cc') is None


@pytest.mark.skipif(shutil.which('cc') is None, reason='no C compiler')
def test_shim_preserves_the_original_fatal_signal(tmp_path):
    shim = stress.build_shim(tmp_path)
    assert shim is not None
    victim = tmp_path / 'victim.c'
    victim.write_text('int main(void) { volatile int *p = 0; return *p; }\n', encoding='utf-8')
    subprocess.run(['cc', '-O0', '-o', str(tmp_path / 'victim'), str(victim)], check=True, timeout=60)
    result = subprocess.run([str(tmp_path / 'victim')], capture_output=True, text=True, timeout=10,
                            env={'LD_PRELOAD': str(shim)})
    assert result.returncode == -signal.SIGSEGV
    assert '[segv_backtrace] fatal signal' in result.stderr


def test_demangle_falls_back_to_raw_text(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError('c++filt')
    monkeypatch.setattr(stress.subprocess, 'run', missing)
    assert stress.demangle('_ZN6rclcpp8shutdownEv') == '_ZN6rclcpp8shutdownEv'


class LifecycleNode:
    """A node that makes each requested transition except those in `stuck`.

    Requests in `lost` get no answer, those in `rejected` a refusal and those in `broken` a
    service error, whatever state the node is in. With `unread` no state request is answered.
    """

    TRANSITIONS = {1: (2, 'inactive'), 3: (3, 'active')}  # configure and activate

    def __init__(self, lost=(), rejected=(), broken=(), stuck=(), unread=False, exits=0):
        self.lost, self.rejected, self.broken, self.stuck = lost, rejected, broken, stuck
        self.unread, self.exits = unread, exits
        self.current = SimpleNamespace(id=1, label='unconfigured')
        self.requested, self.signalled, self.terminated = [], [], False
        self.pid = 4242

    def change(self, request):
        transition = request.transition.id
        self.requested.append(transition)
        if transition not in self.stuck:
            self.current = SimpleNamespace(**dict(zip(('id', 'label'), self.TRANSITIONS[transition])))
        if transition in self.lost:
            return PENDING
        if transition in self.broken:
            return RuntimeError('server error')
        return SimpleNamespace(success=transition not in self.rejected)

    def read(self, request):
        return PENDING if self.unread else SimpleNamespace(current_state=self.current)

    def poll(self):
        return self.exits if self.signalled or self.terminated else None

    def wait(self, timeout):
        if self.exits is None:
            raise subprocess.TimeoutExpired('node', timeout)
        return self.exits


@pytest.fixture
def trial(monkeypatch):
    """Run one trial of the harness against a LifecycleNode, on a clock that only spinning moves."""
    clock = SimpleNamespace(now=0.0)

    def run(node, scenario='settled', signum=signal.SIGINT):
        def start(command, stdout, **options):
            stdout.write(b'node: Configuring...\n')
            stdout.flush()
            return node

        def client(kind, name):
            endpoint = Endpoint([])
            endpoint.srv_name, endpoint.service_is_ready = name, lambda: True
            answer = node.change if name.endswith('/change_state') else node.read
            send = endpoint.call_async
            endpoint.call_async = lambda request: (endpoint.outcomes.append(answer(request)), send(request))[1]
            return endpoint

        def spin_once(timeout_sec):
            clock.now += timeout_sec

        request = SimpleNamespace(Request=lambda: SimpleNamespace(transition=SimpleNamespace(id=0)))
        interfaces = (request, request, SimpleNamespace(TRANSITION_CONFIGURE=1, TRANSITION_ACTIVATE=3),
                      SimpleNamespace(PRIMARY_STATE_INACTIVE=2, PRIMARY_STATE_ACTIVE=3))
        monkeypatch.setitem(sys.modules, 'check_generated_fleet', fleet)
        monkeypatch.setitem(sys.modules, 'smoke_test_nodes', SimpleNamespace(
            terminate_group=lambda process: setattr(process, 'terminated', True)))
        monkeypatch.setattr(stress.subprocess, 'Popen', start)
        monkeypatch.setattr(stress.os, 'kill', lambda pid, number: node.signalled.append((pid, number)))
        monkeypatch.setattr(stress.time, 'monotonic', lambda: clock.now)
        monkeypatch.setattr(stress.time, 'sleep', lambda seconds: None)
        observer = SimpleNamespace(create_client=client, destroy_client=lambda endpoint: None)
        return stress.run_trial('node', None, scenario, signum, SimpleNamespace(spin_once=spin_once),
                                observer, interfaces)

    return run


@pytest.mark.parametrize('scenario', stress.SCENARIOS)
@pytest.mark.parametrize('lost', [(), (1,), (3,), (1, 3)])
def test_lost_response_of_a_made_transition_is_counted_and_not_requested_again(trial, lost, scenario):
    node = LifecycleNode(lost=lost)
    returncode, log, unanswered = trial(node, scenario)
    assert returncode == 0 and 'Configuring' in log
    assert unanswered == len(lost)
    assert node.requested == [1, 3]
    assert node.signalled == [(node.pid, signal.SIGINT)] and not node.terminated


@pytest.mark.parametrize('node, message', [
    # No answer and the state did not follow: the transition was not made.
    (dict(lost=(1,), stuck=(1,)), 'transition 1 was not answered and left the node unconfigured'),
    (dict(lost=(3,), stuck=(3,)), 'transition 3 was not answered and left the node inactive'),
    # The node does not answer the state requests either.
    (dict(lost=(1,), unread=True), 'did not respond after 3 attempts'),
    # An answer that arrived is never overruled by the state, here always the goal.
    (dict(rejected=(1,)), 'transition 1 was rejected'),
    (dict(rejected=(3,)), 'transition 3 was rejected'),
    (dict(broken=(1,)), 'service failed'),
    # An accepted activate that leaves the node inactive.
    (dict(stuck=(3,)), 'Node is not Active before signalling: inactive'),
])
def test_transition_that_was_not_made_fails_the_trial_and_shows_the_node_log(trial, capsys, node, message):
    node = LifecycleNode(**node)
    with pytest.raises(RuntimeError, match=message):
        trial(node)
    assert node.signalled == [] and node.terminated
    assert 'node: Configuring...' in capsys.readouterr().out


def test_node_that_ignores_the_signal_shows_its_log(trial, capsys):
    node = LifecycleNode(exits=None)
    with pytest.raises(subprocess.TimeoutExpired):
        trial(node)
    assert node.signalled and node.terminated
    assert 'node: Configuring...' in capsys.readouterr().out


def test_finished_trial_returns_the_exit_status_and_prints_no_log(trial, capsys):
    node = LifecycleNode(lost=(1,), exits=-11)
    assert trial(node, signum=signal.SIGTERM)[0] == -11
    assert node.signalled == [(node.pid, signal.SIGTERM)]
    assert capsys.readouterr().out == ''


def test_summary_adds_up_the_lost_responses(monkeypatch, tmp_path, capsys):
    executable = tmp_path / 'test_cpp_pkg' / 'lib' / 'test_cpp_pkg' / 'test_cpp_pkg_node'
    executable.parent.mkdir(parents=True)
    executable.touch()

    def anything(*args, **kwargs):
        return SimpleNamespace(add_node=anything, shutdown=anything, destroy_node=anything, try_shutdown=anything)

    for module, names in {'rclpy': 'init', 'rclpy.context': 'Context', 'rclpy.node': 'Node',
                          'rclpy.executors': 'SingleThreadedExecutor', 'lifecycle_msgs': '',
                          'lifecycle_msgs.msg': 'State Transition',
                          'lifecycle_msgs.srv': 'ChangeState GetState'}.items():
        monkeypatch.setitem(sys.modules, module, SimpleNamespace(**{name: anything for name in names.split()}))
    monkeypatch.setattr(stress, 'build_shim', lambda scratch: None)
    lost = iter([1, 0, 2])
    monkeypatch.setattr(stress, 'run_trial', lambda *args: (0, '', next(lost)))
    assert stress.main([str(tmp_path), '--iterations', '2']) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary['status'] == 'pass' and summary['trials'] == 3
    assert summary['lost_responses'] == 3
