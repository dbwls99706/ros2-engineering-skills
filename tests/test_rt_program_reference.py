"""Compile and run the real-time program of references/realtime.md, sections 3 to 5.

The blocks are taken out of the document unchanged. rclcpp is the stub in
tests/fixtures/rclcpp_async_stub/ (its header names the modelled releases); setting a
priority, a CPU and, for the whole program, the memory lock are fakes, because they
need privileges. The memory scenarios use the real Linux calls. The order of the RT
thread and of the thread that ends it is fixed with events. Gate 5a-graph runs the
executor scenarios with the installed rclcpp. A skip (no g++) is not a pass.
"""

import signal

import pytest

from tests.check_5a_reference import RT_SCENARIOS, example, rt_executor_fences, rt_program_fences
from tests.cpp_examples import build, failed, mutate, play, requires_gxx, scenarios

CANCEL_SCENARIOS = [f'{end}_{which}_cancel_fails' for end in ('normal', 'control_fails')
                    for which in ('first', 'second', 'every')]
PROGRAM_SCENARIOS = {'normal', 'lock_fails', 'priority_fails', 'control_fails', 'control_throws_no_exception_class',
                     *CANCEL_SCENARIOS}
MEMORY_SCENARIOS = {'a_node_keeps_the_locks_of_others', 'a_refused_lock_is_an_error'}


def memory_fences():
    return '\n'.join(example('realtime.md', name) for name in ('class RTController', 'void lock_process_memory'))


@requires_gxx
@pytest.mark.parametrize('fences, driver, expected', [
    (rt_executor_fences, 'driver_executor.cpp', RT_SCENARIOS),
    (rt_program_fences, 'driver_program.cpp', PROGRAM_SCENARIOS),
    (memory_fences, 'driver_memory.cpp', MEMORY_SCENARIOS),
], ids=['executor', 'program', 'memory'])
def test_every_scenario_passes(tmp_path, fences, driver, expected):
    binary = build(fences(), driver, tmp_path)
    assert set(scenarios(binary)) == expected
    assert failed(binary, sorted(expected)) == {}


@pytest.fixture(scope='module')
def program(tmp_path_factory):
    return build(rt_program_fences(), 'driver_program.cpp', tmp_path_factory.mktemp('program'))


@requires_gxx
@pytest.mark.parametrize('scenario, message', [
    ('control_fails', 'bad joint state'), ('control_fails_every_cancel_fails', 'bad joint state'),
    ('control_throws_no_exception_class', 'unknown exception')])
def test_the_program_names_the_error_of_the_control_callback(program, scenario, message):
    code, out = play(program, scenario)
    assert code == 0 and [line for line in out.splitlines() if 'Control stopped' in line] == [
        line for line in out.splitlines() if 'Control stopped: ' + message in line] != [], out


STOP = 'stop_ = true;\n'
CANCEL = (STOP, STOP + '    if (executor_) {\n      executor_->cancel();\n    }\n')
LOOP = '''while (!stop_ && rclcpp::ok()) {
          executor_->spin_once(std::chrono::milliseconds(100));
        }'''

# Each counterexample takes one rule out of the class; the scenario has to notice it.
EXECUTOR_COUNTEREXAMPLES = {
    'cancel_alone': ('stop_just_before_spinning', None, (LOOP, 'executor_->spin();'), CANCEL),
    'cancel_alone_in_setup': ('stop_during_setup', None, (LOOP, 'executor_->spin();'), CANCEL),
    'flag_checked_once': ('stop_just_before_spinning', None, (LOOP, 'if (!stop_) {executor_->spin();}'), CANCEL),
    'cancel_in_stop': ('stop_when_cancel_fails', 'abort', CANCEL),
    'cancel_in_a_destructor': ('destroyed_by_an_exception', 'abort', CANCEL),
    'exception_leaves_the_thread': ('callback_throws', 'abort', (
        'error_ = std::current_exception();\n        failed_ = true;', 'throw;')),
    'second_run_replaces_the_thread': ('second_run', 'abort', ('if (stop_ || executor_)', 'if (stop_)')),
    'run_after_stop': ('stop_before_run', 1, ('if (stop_ || executor_)', 'if (executor_)')),
    'node_not_kept': ('owner_drops_the_node', 1, ('node_ = node;', '')),
}


@requires_gxx
@pytest.mark.parametrize('name', EXECUTOR_COUNTEREXAMPLES)
def test_executor_counterexample_is_caught(tmp_path, name):
    scenario, result, *edits = EXECUTOR_COUNTEREXAMPLES[name]
    binary = build(mutate(rt_executor_fences(), *edits), 'driver_executor.cpp', tmp_path)
    code, out = play(binary, scenario, timeout=3 if result is None else 20)
    if result == 'abort':
        assert code is not None and code < 0, (code, out)  # std::terminate
    else:
        assert code == result, (code, out)


@requires_gxx
def test_a_program_that_cancels_is_caught(tmp_path):
    """stop() and main() of an earlier version: a cancel() that fails or a thrown int ends the process."""
    handler = ('} catch (...) {  // the RT thread hands on whatever a callback throws\n'
               '    RCLCPP_FATAL(rclcpp::get_logger("rt_control"), "Control stopped: unknown exception");\n'
               '    exit_code = EXIT_FAILURE;\n  }')
    binary = build(mutate(rt_program_fences(), CANCEL, (handler, '}')), 'driver_program.cpp', tmp_path)
    codes = {scenario: play(binary, scenario)[0] for scenario in PROGRAM_SCENARIOS - {'lock_fails', 'priority_fails'}}
    aborted = {scenario for scenario, code in codes.items() if code == -signal.SIGABRT}
    assert aborted == {scenario for scenario in CANCEL_SCENARIOS if 'first' not in scenario} | {
        'control_throws_no_exception_class'}, codes
    assert codes['normal_first_cancel_fails'] == 1  # a normal end gives the exit code of a failure


@requires_gxx
def test_a_node_that_unlocks_the_process_is_caught(tmp_path):
    """The destructor of v1.13.1, with and without "only if my own mlockall() succeeded"."""
    code = mutate(memory_fences(), ('\nprivate:\n  static constexpr size_t NUM_JOINTS', '''
  ~RTController() override {munlockall();}

private:
  static constexpr size_t NUM_JOINTS'''))
    result, out = play(build(code, 'driver_memory.cpp', tmp_path), 'a_node_keeps_the_locks_of_others')
    assert result == 1 and 'FAIL the lock of the other part is still there without the node' in out
