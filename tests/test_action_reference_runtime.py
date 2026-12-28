"""Compile and run the action server examples of the references.

The single-goal server of references/communication.md ("### Server (C++)") and
the multi-goal server of references/nodes-executors.md are extracted from their
fences unchanged and compiled against the ROS-free stub headers in
tests/fixtures/rclcpp_action_stub/ (goal state machine of rcl 10.4.6, goal
handle and server behaviour of rclcpp 28.1.24, destructor behaviour of both
release families; see the header comments). Each scenario of the drivers runs in
its own process with both destructor models, so a crash or a hang is a failure
of that scenario. A skipped test (no g++) is never a pass.

Counterexamples derived from the same fence show that the scenarios detect the
defects they are named after, and the 94ff52c example, kept as a fixed fixture,
shows the defects the current example removes.
"""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import subprocess

import pytest

from tests.doc_fences import fences

STUB = Path(__file__).resolve().parent / 'fixtures' / 'rclcpp_action_stub'
MODES = ('humble-kilted', 'lyrical-rolling')
SCENARIO_TIMEOUT = 20

requires_gxx = pytest.mark.skipif(shutil.which('g++') is None, reason='g++ is not installed')


def server_fence(md_name, class_name):
    """The one cpp fence of a reference that defines `class_name`."""
    found = [fence for fence in fences('cpp', files=[md_name]) if 'class %s' % class_name in fence.code]
    assert len(found) == 1, '%s must contain exactly one complete %s example, found %d' % (
        md_name, class_name, len(found))
    return found[0]


def build(code, driver, workdir):
    """Compile `driver` with `code` as fence.inc; returns the binary path."""
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / 'fence.inc').write_text(code, encoding='utf-8')
    binary = workdir / 'driver'
    result = subprocess.run(
        ['g++', '-std=c++17', '-pthread', '-Wall', '-Wextra', '-I', str(STUB), '-I', str(workdir),
         str(STUB / driver), '-o', str(binary)],
        capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, 'the example does not compile:\n' + result.stderr[-4000:]
    return binary


def scenarios(binary):
    listed = subprocess.run([str(binary), '--list', MODES[0]], capture_output=True, text=True,
                            timeout=SCENARIO_TIMEOUT, check=True)
    return listed.stdout.split()


def play(binary, scenario, mode):
    """(returncode, stdout); returncode None when the scenario hung."""
    try:
        result = subprocess.run([str(binary), scenario, mode], capture_output=True, text=True,
                                timeout=SCENARIO_TIMEOUT)
    except subprocess.TimeoutExpired as expired:
        out = expired.stdout or b''
        return None, out.decode() if isinstance(out, bytes) else out
    return result.returncode, result.stdout


def terminal_lines(stdout):
    return sorted(line for line in stdout.splitlines() if line.startswith('TERMINAL '))


def run_all(binary):
    """{(scenario, mode): (returncode, stdout)} for every scenario and destructor model."""
    jobs = [(name, mode) for name in scenarios(binary) for mode in MODES]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda job: play(binary, *job), jobs))
    return dict(zip(jobs, results))


@pytest.fixture(scope='module')
def single(tmp_path_factory):
    if shutil.which('g++') is None:
        pytest.skip('g++ is not installed')
    fence = server_fence('communication.md', 'MoveToPositionServer')
    return fence, build(fence.code, 'driver_single.cpp', tmp_path_factory.mktemp('single'))


@pytest.fixture(scope='module')
def multi(tmp_path_factory):
    if shutil.which('g++') is None:
        pytest.skip('g++ is not installed')
    fence = server_fence('nodes-executors.md', 'MultiGoalActionServer')
    return fence, build(fence.code, 'driver_multi.cpp', tmp_path_factory.mktemp('multi'))


EXPECTED_SINGLE = {
    'succeed', 'cancel', 'cancel_then_reached_before_canceling', 'cancel_after_decision',
    'shutdown_before_target', 'stop_and_reached_same_cycle', 'stop_before_accepted',
    'stop_after_accepted', 'goal_while_stopping', 'terminal_callback_throws',
    'terminal_call_throws', 'progress_throws', 'busy_rejects_second', 'goal_right_after_result',
    'restart', 'destroy_running'}
EXPECTED_MULTI = {
    'concurrent_two', 'third_rejected', 'cancel_one', 'cancel_then_done_before_canceling',
    'cancel_after_decision', 'shutdown_before_done', 'destroy_running', 'advance_throws',
    'terminal_call_throws'}


def assert_all_pass(results):
    problems = {}
    for key, (code, out) in results.items():
        lines = out.splitlines()
        if code != 0 or not lines or lines[-1] != 'DONE %s PASS' % key[0]:
            problems[key] = (code, [line for line in lines if line.startswith(('FAIL', 'DONE'))])
    assert not problems, 'scenarios failed: %r' % problems


def assert_same_outcome_in_both_models(results):
    for name in {key[0] for key in results}:
        outcomes = {mode: terminal_lines(results[(name, mode)][1]) for mode in MODES}
        assert outcomes[MODES[0]] == outcomes[MODES[1]], (
            '%s depends on the ServerGoalHandle destructor: %r' % (name, outcomes))


@requires_gxx
class TestSingleGoalServer:
    """communication.md section 4: one goal at a time, the worker owns the
    terminal call, accepted cancel > stop/shutdown > completion."""

    def test_every_scenario_passes_with_both_destructor_models(self, single):
        _fence, binary = single
        assert set(scenarios(binary)) == EXPECTED_SINGLE
        results = run_all(binary)
        assert_all_pass(results)
        assert_same_outcome_in_both_models(results)


@requires_gxx
class TestMultiGoalServer:
    """nodes-executors.md: goals execute inside worker threads, kMaxGoals at a
    time, with the same terminal-state policy."""

    def test_every_scenario_passes_with_both_destructor_models(self, multi):
        _fence, binary = multi
        assert set(scenarios(binary)) == EXPECTED_MULTI
        results = run_all(binary)
        assert_all_pass(results)
        assert_same_outcome_in_both_models(results)


def mutate(code, old, new):
    assert code.count(old) == 1, 'counterexample anchor not found once: %r' % old
    return code.replace(old, new)


# Each counterexample removes one rule of the policy; the named scenario must catch it.
COUNTEREXAMPLES = [
    # F04: completion checked before stop -> SUCCEEDED while stopping
    ('reached_before_stop', 'stop_and_reached_same_cycle',
     [('} else if (stopping_ || !rclcpp::ok()) {\n      outcome = Outcome::Aborted;\n'
       '    } else if (job.cancel_requested) {\n      outcome = Outcome::Running;'
       '  // CANCELING follows once handle_cancel returns\n    } else if (reached) {\n'
       '      outcome = Outcome::Succeeded;\n    }',
       '} else if (reached) {\n      outcome = Outcome::Succeeded;\n'
       '    } else if (stopping_ || !rclcpp::ok()) {\n      outcome = Outcome::Aborted;\n'
       '    } else if (job.cancel_requested) {\n      outcome = Outcome::Running;\n    }')]),
    # cancel accepted after the decision
    ('cancel_ignores_decision', 'cancel_after_decision',
     [('if (job && job->handle == goal_handle && !job->decided) {',
       'if (job && job->handle == goal_handle) {')]),
    # busy_ kept after an exception
    ('busy_kept_after_exception', 'progress_throws',
     [('if (!job.decided) {\n          job.decided = true;\n          busy_ = false;\n        }',
       'job.decided = true;')]),
    # stop() leaves a pending goal to the ServerGoalHandle destructor
    ('pending_goal_left_to_destructor', 'stop_after_accepted',
     [('cv_.wait(lock, [this]() {return stopping_ || pending_ != nullptr;});\n'
       '      if (!pending_) {',
       'cv_.wait(lock, [this]() {return stopping_ || pending_ != nullptr;});\n'
       '      if (stopping_ || !pending_) {')]),
]


@pytest.fixture(scope='module')
def counterexamples(single, tmp_path_factory):
    fence, _binary = single
    workdir = tmp_path_factory.mktemp('counterexamples')

    def build_one(case):
        name, _scenario, edits = case
        code = fence.code
        for old, new in edits:
            code = mutate(code, old, new)
        return name, build(code, 'driver_single.cpp', workdir / name)

    with ThreadPoolExecutor(max_workers=4) as pool:
        return dict(pool.map(build_one, COUNTEREXAMPLES))


@requires_gxx
@pytest.mark.parametrize('name, scenario, edits', COUNTEREXAMPLES, ids=[c[0] for c in COUNTEREXAMPLES])
def test_counterexample_is_caught(counterexamples, name, scenario, edits):
    caught = [play(counterexamples[name], scenario, mode) for mode in MODES]
    assert all(code != 0 for code, _out in caught), (
        '%s was not caught by %s: %r' % (name, scenario, caught))


@pytest.fixture(scope='module')
def legacy(tmp_path_factory):
    if shutil.which('g++') is None:
        pytest.skip('g++ is not installed')
    workdir = tmp_path_factory.mktemp('legacy')
    binary = workdir / 'driver'
    result = subprocess.run(
        ['g++', '-std=c++17', '-pthread', '-I', str(STUB), str(STUB / 'driver_legacy.cpp'),
         '-o', str(binary)], capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stderr[-4000:]
    return binary


def play_short(binary, scenario, mode, timeout=4):
    try:
        result = subprocess.run([str(binary), scenario, mode], capture_output=True, text=True,
                                timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, ''
    return result.returncode, result.stdout


@requires_gxx
class TestLegacyExampleDefects:
    """The 94ff52c example under the same stub: what the fixed example removes."""

    @pytest.mark.parametrize('mode', MODES)
    def test_shutdown_reports_success_without_reaching_the_target(self, legacy, mode):
        code, out = play_short(legacy, 'shutdown_before_target', mode)
        assert code == 0 and 'TERMINAL 1 SUCCEEDED' in out

    @pytest.mark.parametrize('mode', MODES)
    def test_failed_result_publication_aborts_a_terminal_goal_and_kills_the_process(self, legacy, mode):
        code, _out = play_short(legacy, 'terminal_callback_throws', mode)
        assert code is not None and code < 0  # std::terminate -> SIGABRT

    def test_destructor_waits_forever_for_a_running_goal(self, legacy):
        # the destructor model does not matter: the join never returns
        code, _out = play_short(legacy, 'destroy_running', MODES[0], timeout=2)
        assert code is None


def test_server_fence_must_be_one_complete_example(tmp_path):
    (tmp_path / 'x.md').write_text('```cpp\nauto server = create_server();\n```\n', encoding='utf-8')
    found = [f for f in fences('cpp', references=tmp_path) if 'class MoveToPositionServer' in f.code]
    assert found == []
    with pytest.raises(AssertionError):
        server_fence('communication.md', 'NoSuchServer')
