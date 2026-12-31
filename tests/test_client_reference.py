"""Compile and run the service client and the action client of references/communication.md.

Both blocks are taken out of the document unchanged and run with the stub clients in
tests/fixtures/rclcpp_async_stub/: the driver plays the servers, so every answer comes,
fails to come or comes late when the scenario says so, and the clocks of the examples
move only with the scenario. Gate 5a-graph runs both against the installed rclcpp and
real servers. A skip (no g++) is not a pass.
"""

import pytest

from tests.check_5a_reference import client_fences
from tests.cpp_examples import build, failed, mutate, play, requires_gxx, scenarios

SCENARIOS = {
    'service_answer_arrives', 'service_refuses', 'service_not_ready', 'service_answer_missing',
    'action_succeeds', 'action_aborts', 'action_canceled', 'action_result_unknown', 'action_rejected',
    'action_server_not_ready', 'action_response_missing', 'action_result_missing', 'action_forget_unknown',
    'action_cancel', 'action_cancel_before_acceptance', 'action_cancel_unknown_result'}
# What the examples of v1.13.1 did, under the same stub.
LEGACY = {'legacy_service_answer_is_lost', 'legacy_action_answer_is_lost', 'legacy_rejection_is_silent'}


@requires_gxx
def test_every_scenario_passes(tmp_path):
    binary = build(client_fences(), 'driver_clients.cpp', tmp_path)
    assert set(scenarios(binary)) == SCENARIOS | LEGACY
    assert failed(binary, sorted(SCENARIOS | LEGACY)) == {}


# Each counterexample takes one rule out of a class; the scenario has to notice it.
COUNTEREXAMPLES = {
    'service_client_in_a_local_variable': ('service_answer_arrives', (
        'client_ = create_client<SetMode>("set_mode");',
        'auto client = create_client<SetMode>("set_mode");\n    '
        'client_ = std::make_shared<rclcpp::Client<SetMode>>();')),
    'requests_never_removed': ('service_answer_missing', (
        'client_->prune_requests_older_than(std::chrono::system_clock::now() - kTimeout, &dropped);', '')),
    'rejection_ignored': ('action_rejected', ('if (!handle) {', 'if (false) {')),
    'unknown_goal_sent_again': ('action_response_missing', (' || state_ == State::Unknown) {', ') {')),
    'no_deadline': ('action_result_missing', ('std::chrono::steady_clock::now() > deadline_', 'false')),
    'cancel_lost_before_the_acceptance': ('action_cancel_before_acceptance', (
        '    if (cancel_wanted_) {', '    if (false) {')),
    'cancel_kept_for_the_next_goal': ('action_cancel', ('    cancel_wanted_ = false;\n', '')),
    'handle_kept_after_the_end': ('action_cancel_unknown_result', ('    handle_.reset();  // ended\n', '')),
    'late_goal_left_running': ('action_result_missing', (
        'state_ = State::Unknown;\n      cancel_goal();\n', 'state_ = State::Unknown;\n')),
    'unknown_result_taken_for_an_end': ('action_result_unknown', (
        'cannot tell how the goal ended");\n        state_ = State::Unknown;',
        'cannot tell how the goal ended");\n        state_ = State::Aborted;')),
}


@requires_gxx
@pytest.mark.parametrize('name', COUNTEREXAMPLES)
def test_counterexample_is_caught(tmp_path, name):
    scenario, edit = COUNTEREXAMPLES[name]
    binary = build(mutate(client_fences(), edit), 'driver_clients.cpp', tmp_path)
    code, out = play(binary, scenario)
    assert code == 1 and 'DONE %s FAIL' % scenario in out, (code, out)
