"""Compile and run the real-time program of references/realtime.md, sections 3 to 5.

The blocks are taken out of the document unchanged. rclcpp is the stub in
tests/fixtures/rclcpp_async_stub/ (its header names the modelled releases); setting a
priority, a CPU and, for the whole program, the memory lock are fakes, because they
need privileges. The memory scenarios use the real Linux calls. The order of the RT
thread and of the thread that ends it is fixed with events. Gate 5a-graph runs the
executor scenarios with the installed rclcpp. A skip (no g++) is not a pass.
"""

import pytest

from tests.check_5a_reference import RT_SCENARIOS, example, rt_executor_fences, rt_program_fences
from tests.cpp_examples import build, failed, mutate, play, requires_gxx, scenarios

PROGRAM_SCENARIOS = {'normal', 'lock_fails', 'priority_fails', 'control_fails'}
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


LOOP = '''while (!stop_ && rclcpp::ok()) {
          executor_->spin_once(std::chrono::milliseconds(100));
        }'''

# Each counterexample takes one rule out of the class; the scenario has to notice it.
EXECUTOR_COUNTEREXAMPLES = {
    'cancel_alone': ('stop_just_before_spinning', None, (LOOP, 'executor_->spin();')),
    'cancel_alone_in_setup': ('stop_during_setup', None, (LOOP, 'executor_->spin();')),
    'flag_checked_once': ('stop_just_before_spinning', None, (LOOP, 'if (!stop_) {executor_->spin();}')),
    'exception_leaves_the_thread': ('callback_throws', 'abort', (
        'error_ = std::current_exception();\n        failed_ = true;', 'throw;')),
    'second_run_replaces_the_thread': ('second_run', 'abort', ('if (stop_ || executor_)', 'if (stop_)')),
    'run_after_stop': ('stop_before_run', 1, ('if (stop_ || executor_)', 'if (executor_)')),
    'node_not_kept': ('owner_drops_the_node', 1, ('node_ = node;', '')),
}


@requires_gxx
@pytest.mark.parametrize('name', EXECUTOR_COUNTEREXAMPLES)
def test_executor_counterexample_is_caught(tmp_path, name):
    scenario, result, edit = EXECUTOR_COUNTEREXAMPLES[name]
    binary = build(mutate(rt_executor_fences(), edit), 'driver_executor.cpp', tmp_path)
    code, out = play(binary, scenario, timeout=3 if result is None else 20)
    if result == 'abort':
        assert code is not None and code < 0, (code, out)  # std::terminate
    else:
        assert code == result, (code, out)


@requires_gxx
def test_a_node_that_unlocks_the_process_is_caught(tmp_path):
    """The destructor of v1.13.1, with and without "only if my own mlockall() succeeded"."""
    code = mutate(memory_fences(), ('\nprivate:\n  static constexpr size_t NUM_JOINTS', '''
  ~RTController() override {munlockall();}

private:
  static constexpr size_t NUM_JOINTS'''))
    result, out = play(build(code, 'driver_memory.cpp', tmp_path), 'a_node_keeps_the_locks_of_others')
    assert result == 1 and 'FAIL the lock of the other part is still there without the node' in out
