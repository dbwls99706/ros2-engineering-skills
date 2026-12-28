// Scenario driver for the single-goal action server of
// references/communication.md ("### Server (C++)"). The test writes that fence
// to fence.inc; the driver supplies the motion layer (at_target,
// compute_progress) as a mock and plays one scenario:
//   driver_single <scenario> <humble-kilted|lyrical-rolling>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdio>
#include <deque>
#include <memory>
#include <mutex>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

#include <rclcpp/rclcpp.hpp>
#include <rclcpp_action/rclcpp_action.hpp>
#include <my_robot_interfaces/action/move_to_position.hpp>

#include "scenario.hpp"

// The scenarios read the example's private state (stopping_, busy_) to place
// events inside one decision cycle; the example itself is compiled unchanged.
#define private public
#include "fence.inc"
#undef private

namespace mock
{
std::atomic<bool> reached{false};
std::atomic<bool> progress_throws{false};
std::atomic<int> at_target_calls{0};
std::function<void(int)> at_target_hook;  // set before the first goal
}  // namespace mock

bool MoveToPositionServer::at_target()
{
  const int call = ++mock::at_target_calls;
  if (mock::at_target_hook) {
    mock::at_target_hook(call);
  }
  return mock::reached.load();
}

double MoveToPositionServer::compute_progress()
{
  if (mock::progress_throws.load()) {
    throw std::runtime_error("injected motion-layer failure");
  }
  return 0.5;
}

namespace
{
using scenario::expect;
using scenario::has_terminal;
using scenario::terminal;
using scenario::wait_until;
using Clock = std::chrono::steady_clock;
using Action = my_robot_interfaces::action::MoveToPosition;
using rclcpp_action::CancelResponse;

std::unique_ptr<MoveToPositionServer> node;
std::vector<int> accepted;

rclcpp_action::Server<Action> & server()
{
  return *rclcpp_action::stub::last_server<Action>();
}

Action::Goal goal()
{
  Action::Goal g;
  g.target_position.x = 1.0;
  g.target_position.z = 0.5;
  return g;
}

int send(const std::function<void(int)> & between = nullptr)
{
  const int id = server().send_goal(goal(), between);
  if (id > 0) {
    accepted.push_back(id);
  }
  return id;
}

bool stopping()
{
  std::lock_guard<std::mutex> lock(node->mutex_);
  return node->stopping_;
}

bool busy()
{
  std::lock_guard<std::mutex> lock(node->mutex_);
  return node->busy_;
}

bool is(int id, const char * state)
{
  const auto states = terminal(id);
  return states.size() == 1 && states[0] == state;
}

void finish()
{
  rclcpp::stub::ok_flag() = true;
  node.reset();
}

// Target reached after two cycles -> SUCCEEDED; callbacks return at once.
void succeed()
{
  mock::at_target_hook = [](int call) {if (call >= 2) {mock::reached = true;}};
  const auto start = Clock::now();
  const int id = send();
  expect(scenario::elapsed_ms(start) < 100, "goal and accepted callbacks returned late");
  expect(id > 0, "goal rejected");
  expect(wait_until([&] {return has_terminal(id);}), "no terminal state");
  expect(is(id, "SUCCEEDED"), "goal did not succeed");
}

// Cancel during execution -> CANCELED; the cancel callback returns at once.
void cancel()
{
  const int id = send();
  expect(wait_until([] {return mock::at_target_calls >= 1;}), "worker never ran");
  const auto start = Clock::now();
  expect(server().cancel_goal(id) == CancelResponse::ACCEPT, "cancel not accepted");
  expect(scenario::elapsed_ms(start) < 100, "cancel callback returned late");
  expect(wait_until([&] {return has_terminal(id);}), "no terminal state");
  expect(is(id, "CANCELED"), "goal not canceled");
}

// The cancel is accepted, the target is reached, and only then does rclcpp
// move the goal to CANCELING: an accepted cancel wins, never SUCCEEDED.
void cancel_then_reached_before_canceling()
{
  const int id = send();
  expect(wait_until([] {return mock::at_target_calls >= 1;}), "worker never ran");
  const auto response = server().cancel_goal(
    id, [] {
      mock::reached = true;
      const int seen = mock::at_target_calls;
      // two full cycles with cancel_requested, target reached, not yet CANCELING
      wait_until([seen] {return mock::at_target_calls >= seen + 2;});
    });
  expect(response == CancelResponse::ACCEPT, "cancel not accepted");
  expect(wait_until([&] {return has_terminal(id);}), "no terminal state");
  expect(is(id, "CANCELED"), "accepted cancel did not end CANCELED");
}

// A cancel that arrives after the worker decided SUCCEEDED is rejected.
void cancel_after_decision()
{
  std::atomic<int> response{0};
  rclcpp_action::stub::hooks().before_terminal = [&](int id, const char * status) {
      if (std::string(status) == "SUCCEEDED" && response == 0) {
        response = static_cast<int>(server().cancel_goal(id));
      }
    };
  mock::reached = true;
  const int id = send();
  expect(wait_until([&] {return has_terminal(id);}), "no terminal state");
  expect(response == static_cast<int>(CancelResponse::REJECT), "late cancel was accepted");
  expect(is(id, "SUCCEEDED"), "goal did not succeed");
}

// Context shut down before the target is reached -> ABORTED, never SUCCEEDED.
void shutdown_before_target()
{
  const int id = send();
  expect(wait_until([] {return mock::at_target_calls >= 1;}), "worker never ran");
  rclcpp::stub::ok_flag() = false;
  expect(wait_until([&] {return has_terminal(id);}), "no terminal state");
  expect(is(id, "ABORTED"), "goal not aborted on shutdown");
}

// stop() and the target are observed in the same cycle -> ABORTED.
void stop_and_reached_same_cycle()
{
  std::atomic<bool> in_cycle{false};
  mock::at_target_hook = [&](int call) {
      if (call == 2) {
        mock::reached = true;
        in_cycle = true;
        wait_until([] {return stopping();});
      }
    };
  const int id = send();
  expect(wait_until([&] {return in_cycle.load();}), "cycle never reached");
  std::thread stopper([] {node->stop();});
  stopper.join();
  expect(is(id, "ABORTED"), "stop during the reaching cycle did not abort");
}

// stop() between handle_goal and handle_accepted: handle_accepted aborts,
// busy_ is released, and a restarted server accepts the next goal.
void stop_before_accepted()
{
  const int first = send([](int) {node->stop();});
  expect(first > 0, "goal rejected before stop");
  expect(is(first, "ABORTED"), "goal accepted during stop() was not aborted");
  expect(!busy(), "busy_ still set after the abort");
  node->start();
  mock::reached = true;
  const int second = send();
  expect(second > 0, "goal after restart rejected");
  expect(wait_until([&] {return has_terminal(second);}), "no terminal state");
  expect(is(second, "SUCCEEDED"), "goal after restart did not succeed");
}

// stop() right after the goal was accepted (deactivate), before the worker woke
// up for it -> ABORTED. Which of the two is first is up to the scheduler, so the
// worker is started only when the goal is pending and stopping_ is set.
void stop_after_accepted()
{
  node->stop();
  {
    std::lock_guard<std::mutex> lock(node->mutex_);
    node->stopping_ = false;
  }
  const int id = send();
  expect(id > 0, "goal rejected before stop()");
  {
    std::lock_guard<std::mutex> lock(node->mutex_);
    expect(node->pending_ != nullptr, "the accepted goal is not pending");
    node->stopping_ = true;
  }
  node->worker_ = std::thread([] {node->worker_loop();});
  node->stop();
  expect(is(id, "ABORTED"), "pending goal not aborted by stop()");
  expect(!busy(), "busy_ still set after stop()");
}

// A goal sent while stop() is in progress is rejected.
void goal_while_stopping()
{
  std::atomic<bool> in_cycle{false};
  std::atomic<bool> release{false};
  mock::at_target_hook = [&](int call) {
      if (call == 2) {
        in_cycle = true;
        wait_until([&] {return release.load();});
      }
    };
  const int first = send();
  expect(wait_until([&] {return in_cycle.load();}), "cycle never reached");
  std::thread stopper([] {node->stop();});
  expect(wait_until([] {return stopping();}), "stop() did not start");
  const int second = server().send_goal(goal());
  expect(second == -1, "goal accepted while stopping");
  release = true;
  stopper.join();
  expect(is(first, "ABORTED"), "running goal not aborted by stop()");
}

// on_terminal_state_ throws after the SUCCEEDED transition: no second terminal
// call, busy_ is released, the next goal is accepted.
void terminal_callback_throws()
{
  std::atomic<bool> thrown{false};
  rclcpp_action::stub::hooks().on_terminal_state = [&](int, const char *) {
      if (!thrown.exchange(true)) {
        throw std::runtime_error("injected result publication failure");
      }
    };
  mock::reached = true;
  const int first = send();
  expect(wait_until([&] {return has_terminal(first);}), "no terminal state");
  expect(is(first, "SUCCEEDED"), "goal state changed after a failed result publication");
  expect(wait_until([] {return !busy();}), "busy_ not released");
  const int second = send();
  expect(second > 0, "next goal rejected");
  expect(wait_until([&] {return has_terminal(second);}), "next goal: no terminal state");
}

// The terminal call itself fails before the transition: the goal is aborted
// instead, and busy_ is released.
void terminal_call_throws()
{
  std::atomic<bool> thrown{false};
  rclcpp_action::stub::hooks().before_terminal = [&](int, const char * status) {
      if (std::string(status) == "SUCCEEDED" && !thrown.exchange(true)) {
        throw rclcpp::exceptions::RCLError("injected transition failure");
      }
    };
  mock::reached = true;
  const int first = send();
  expect(wait_until([&] {return has_terminal(first);}), "no terminal state");
  expect(is(first, "ABORTED"), "goal not aborted after a failed terminal call");
  expect(wait_until([] {return !busy();}), "busy_ not released");
  const int second = send();
  expect(second > 0, "next goal rejected");
  expect(wait_until([&] {return has_terminal(second);}), "next goal: no terminal state");
}

// The motion layer throws -> ABORTED, busy_ released.
void progress_throws()
{
  mock::progress_throws = true;
  const int first = send();
  expect(wait_until([&] {return has_terminal(first);}), "no terminal state");
  expect(is(first, "ABORTED"), "goal not aborted after a motion-layer failure");
  mock::progress_throws = false;
  mock::reached = true;
  if (!wait_until([] {return !busy();}, 1000)) {
    expect(false, "busy_ not released");
    return;
  }
  const int second = send();
  expect(second > 0, "next goal rejected");
  expect(wait_until([&] {return has_terminal(second);}), "next goal: no terminal state");
}

// One goal at a time: a second goal is rejected, the first is unaffected.
void busy_rejects_second()
{
  const int first = send();
  expect(wait_until([] {return mock::at_target_calls >= 1;}), "worker never ran");
  expect(server().send_goal(goal()) == -1, "second goal accepted while busy");
  mock::reached = true;
  expect(wait_until([&] {return has_terminal(first);}), "no terminal state");
  expect(is(first, "SUCCEEDED"), "first goal disturbed by the rejected one");
}

// A client that sends the next goal as soon as it gets the result is accepted.
void goal_right_after_result()
{
  std::atomic<int> next{0};
  rclcpp_action::stub::hooks().on_terminal_state = [&](int, const char *) {
      if (next == 0) {
        next = -2;
        next = send();
      }
    };
  mock::reached = true;
  const int first = send();
  expect(wait_until([&] {return next != 0 && next != -2;}), "no follow-up goal sent");
  expect(next > 0, "follow-up goal rejected");
  expect(wait_until([&] {return next > 0 && has_terminal(next);}), "follow-up: no terminal state");
  expect(is(first, "SUCCEEDED"), "first goal did not succeed");
}

// LifecycleNode pattern: stop() in on_deactivate, start() in on_activate.
void restart()
{
  node->stop();
  expect(server().send_goal(goal()) == -1, "goal accepted while stopped");
  node->start();
  mock::reached = true;
  const int id = send();
  expect(id > 0, "goal rejected after start()");
  expect(wait_until([&] {return has_terminal(id);}), "no terminal state");
  expect(is(id, "SUCCEEDED"), "goal after restart did not succeed");
}

// Destroying the node with a running goal: the example aborts it itself, so
// the result does not depend on the release's ServerGoalHandle destructor.
void destroy_running()
{
  const int id = send();
  expect(wait_until([] {return mock::at_target_calls >= 1;}), "worker never ran");
  const auto start = Clock::now();
  node.reset();
  expect(scenario::elapsed_ms(start) < 2000, "destructor did not return within 2 s");
  expect(is(id, "ABORTED"), "running goal not aborted by the destructor");
}
}  // namespace

int main(int argc, char ** argv)
{
  if (argc != 3) {
    std::fprintf(stderr, "usage: %s <scenario> <humble-kilted|lyrical-rolling>\n", argv[0]);
    return 2;
  }
  scenario::set_mode(argv[2]);
  const std::map<std::string, void (*)()> scenarios = {
    {"succeed", succeed},
    {"cancel", cancel},
    {"cancel_then_reached_before_canceling", cancel_then_reached_before_canceling},
    {"cancel_after_decision", cancel_after_decision},
    {"shutdown_before_target", shutdown_before_target},
    {"stop_and_reached_same_cycle", stop_and_reached_same_cycle},
    {"stop_before_accepted", stop_before_accepted},
    {"stop_after_accepted", stop_after_accepted},
    {"goal_while_stopping", goal_while_stopping},
    {"terminal_callback_throws", terminal_callback_throws},
    {"terminal_call_throws", terminal_call_throws},
    {"progress_throws", progress_throws},
    {"busy_rejects_second", busy_rejects_second},
    {"goal_right_after_result", goal_right_after_result},
    {"restart", restart},
    {"destroy_running", destroy_running},
  };
  if (std::string(argv[1]) == "--list") {
    for (const auto & entry : scenarios) {
      std::printf("%s\n", entry.first.c_str());
    }
    return 0;
  }
  auto found = scenarios.find(argv[1]);
  if (found == scenarios.end()) {
    std::fprintf(stderr, "unknown scenario %s\n", argv[1]);
    return 2;
  }
  node = std::make_unique<MoveToPositionServer>();
  found->second();
  finish();
  scenario::check_invariants(accepted);
  return scenario::report(argv[1]);
}
