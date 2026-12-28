// Scenario driver for the multi-goal action server of
// references/nodes-executors.md (MultiGoalActionServer). The test writes that
// fence to fence.inc; the driver supplies advance() as a mock:
//   driver_multi <scenario> <humble-kilted|lyrical-rolling>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstddef>
#include <cstdio>
#include <deque>
#include <memory>
#include <mutex>
#include <set>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

#include <rclcpp/rclcpp.hpp>
#include <rclcpp_action/rclcpp_action.hpp>
#include <my_robot_interfaces/action/move_to_position.hpp>

#include "scenario.hpp"

#define private public
#include "fence.inc"
#undef private

namespace mock
{
std::atomic<float> progress{0.25f};
std::atomic<bool> advance_throws{false};
std::atomic<int> advance_calls{0};
std::mutex seen_mutex;
std::set<const void *> running;  // jobs advanced at least once
std::size_t max_running{0};
}  // namespace mock

float MultiGoalActionServer::advance(const Job & job)
{
  ++mock::advance_calls;
  {
    std::lock_guard<std::mutex> lock(mock::seen_mutex);
    mock::running.insert(&job);
    mock::max_running = std::max(mock::max_running, mock::running.size());
  }
  if (mock::advance_throws.exchange(false)) {
    throw std::runtime_error("injected motion-layer failure");
  }
  return mock::progress.load();
}

namespace
{
using scenario::expect;
using scenario::has_terminal;
using scenario::terminal;
using scenario::wait_until;
using Action = my_robot_interfaces::action::MoveToPosition;
using rclcpp_action::CancelResponse;

std::unique_ptr<MultiGoalActionServer> node;
std::vector<int> accepted;

rclcpp_action::Server<Action> & server()
{
  return *rclcpp_action::stub::last_server<Action>();
}

int send()
{
  const int id = server().send_goal(Action::Goal{});
  if (id > 0) {
    accepted.push_back(id);
  }
  return id;
}

std::size_t in_flight()
{
  std::lock_guard<std::mutex> lock(node->mutex_);
  return node->in_flight_;
}

bool is(int id, const char * state)
{
  const auto states = terminal(id);
  return states.size() == 1 && states[0] == state;
}

void both_running()
{
  wait_until([] {
      std::lock_guard<std::mutex> lock(mock::seen_mutex);
      return mock::max_running >= 2;
    });
}

// Two goals execute at the same time and both succeed.
void concurrent_two()
{
  const int a = send();
  const int b = send();
  expect(a > 0 && b > 0, "a goal was rejected");
  both_running();
  {
    std::lock_guard<std::mutex> lock(mock::seen_mutex);
    expect(mock::max_running >= 2, "the two goals never executed at the same time");
  }
  mock::progress = 1.0f;
  expect(wait_until([&] {return has_terminal(a) && has_terminal(b);}), "no terminal state");
  expect(is(a, "SUCCEEDED") && is(b, "SUCCEEDED"), "a goal did not succeed");
}

// With kMaxGoals in flight, the next goal is rejected.
void third_rejected()
{
  const int a = send();
  const int b = send();
  expect(server().send_goal(Action::Goal{}) == -1, "goal beyond kMaxGoals accepted");
  mock::progress = 1.0f;
  expect(wait_until([&] {return has_terminal(a) && has_terminal(b);}), "no terminal state");
  expect(wait_until([] {return in_flight() == 0;}), "in_flight_ not released");
  const int c = send();
  expect(c > 0, "goal after the first two finished was rejected");
  expect(wait_until([&] {return has_terminal(c);}), "third goal: no terminal state");
}

// Cancel one of two running goals.
void cancel_one()
{
  const int a = send();
  const int b = send();
  both_running();
  expect(server().cancel_goal(a) == CancelResponse::ACCEPT, "cancel not accepted");
  expect(wait_until([&] {return has_terminal(a);}), "canceled goal: no terminal state");
  mock::progress = 1.0f;
  expect(wait_until([&] {return has_terminal(b);}), "other goal: no terminal state");
  expect(is(a, "CANCELED"), "canceled goal not CANCELED");
  expect(is(b, "SUCCEEDED"), "other goal disturbed by the cancel");
}

// Cancel accepted, work completes before CANCELING: an accepted cancel wins.
void cancel_then_done_before_canceling()
{
  const int a = send();
  expect(wait_until([] {return mock::advance_calls >= 1;}), "worker never ran");
  const auto response = server().cancel_goal(
    a, [] {
      mock::progress = 1.0f;
      const int seen = mock::advance_calls;
      wait_until([seen] {return mock::advance_calls >= seen + 2;});
    });
  expect(response == CancelResponse::ACCEPT, "cancel not accepted");
  expect(wait_until([&] {return has_terminal(a);}), "no terminal state");
  expect(is(a, "CANCELED"), "accepted cancel did not end CANCELED");
}

// A cancel after the decision is rejected.
void cancel_after_decision()
{
  std::atomic<int> response{0};
  rclcpp_action::stub::hooks().before_terminal = [&](int id, const char * status) {
      if (std::string(status) == "SUCCEEDED" && response == 0) {
        response = static_cast<int>(server().cancel_goal(id));
      }
    };
  mock::progress = 1.0f;
  const int a = send();
  expect(wait_until([&] {return has_terminal(a);}), "no terminal state");
  expect(response == static_cast<int>(CancelResponse::REJECT), "late cancel was accepted");
  expect(is(a, "SUCCEEDED"), "goal did not succeed");
}

// Context shut down -> every running goal ABORTED.
void shutdown_before_done()
{
  const int a = send();
  const int b = send();
  both_running();
  rclcpp::stub::ok_flag() = false;
  expect(wait_until([&] {return has_terminal(a) && has_terminal(b);}), "no terminal state");
  expect(is(a, "ABORTED") && is(b, "ABORTED"), "goals not aborted on shutdown");
}

// Destroying the node aborts running goals itself and joins in time.
void destroy_running()
{
  const int a = send();
  const int b = send();
  both_running();
  const auto start = std::chrono::steady_clock::now();
  node.reset();
  expect(scenario::elapsed_ms(start) < 2000, "destructor did not return within 2 s");
  expect(is(a, "ABORTED") && is(b, "ABORTED"), "running goals not aborted by the destructor");
}

// The motion layer throws for one goal -> ABORTED, its slot is released.
void advance_throws()
{
  mock::advance_throws = true;
  const int a = send();
  expect(wait_until([&] {return has_terminal(a);}), "no terminal state");
  expect(is(a, "ABORTED"), "goal not aborted after a motion-layer failure");
  expect(wait_until([] {return in_flight() == 0;}), "in_flight_ not released");
  mock::progress = 1.0f;
  const int b = send();
  expect(b > 0, "next goal rejected");
  expect(wait_until([&] {return has_terminal(b);}), "next goal: no terminal state");
}

// The terminal call fails before the transition -> ABORTED, slot released.
void terminal_call_throws()
{
  std::atomic<bool> thrown{false};
  rclcpp_action::stub::hooks().before_terminal = [&](int, const char * status) {
      if (std::string(status) == "SUCCEEDED" && !thrown.exchange(true)) {
        throw rclcpp::exceptions::RCLError("injected transition failure");
      }
    };
  mock::progress = 1.0f;
  const int a = send();
  expect(wait_until([&] {return has_terminal(a);}), "no terminal state");
  expect(is(a, "ABORTED"), "goal not aborted after a failed terminal call");
  expect(wait_until([] {return in_flight() == 0;}), "in_flight_ not released");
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
    {"concurrent_two", concurrent_two},
    {"third_rejected", third_rejected},
    {"cancel_one", cancel_one},
    {"cancel_then_done_before_canceling", cancel_then_done_before_canceling},
    {"cancel_after_decision", cancel_after_decision},
    {"shutdown_before_done", shutdown_before_done},
    {"destroy_running", destroy_running},
    {"advance_throws", advance_throws},
    {"terminal_call_throws", terminal_call_throws},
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
  node = std::make_unique<MultiGoalActionServer>();
  found->second();
  rclcpp::stub::ok_flag() = true;
  node.reset();
  scenario::check_invariants(accepted);
  return scenario::report(argv[1]);
}
