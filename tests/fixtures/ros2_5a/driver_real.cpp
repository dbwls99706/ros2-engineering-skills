// Runtime gate N for the single-goal action server of references/communication.md
// ("### Server (C++)"), against the installed rclcpp_action. The gate writes the
// fence, unchanged, to fence.inc; this driver supplies the motion layer
// (at_target, compute_progress) and plays one scenario per process:
//   p05_driver --list
//   p05_driver <scenario>
// A real action client in the same process sends goals and cancels. Exit 0 and a
// final "DONE <scenario> PASS" line mean the scenario held.
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdio>
#include <cstring>
#include <functional>
#include <future>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#include <rclcpp/rclcpp.hpp>
#include <rclcpp_action/rclcpp_action.hpp>
#include <my_robot_interfaces/action/move_to_position.hpp>

// The scenarios read the example's private state (mutex_, stopping_, busy_,
// active_) to place events inside one decision cycle.
#define private public
#include "fence.inc"
#undef private

namespace mock
{
std::atomic<int> calls{0};
std::function<bool(int)> hook = [](int) {return false;};
}  // namespace mock

bool MoveToPositionServer::at_target()
{
  return mock::hook(++mock::calls);
}

double MoveToPositionServer::compute_progress()
{
  return 0.5;
}

namespace
{
using Clock = std::chrono::steady_clock;
using ClientGoalHandle = rclcpp_action::ClientGoalHandle<MoveToPosition>;
using ResultFuture = std::shared_future<ClientGoalHandle::WrappedResult>;

std::vector<std::string> failures;
std::mutex failures_mutex;

void expect(bool condition, const std::string & what)
{
  if (!condition) {
    std::lock_guard<std::mutex> lock(failures_mutex);
    failures.push_back(what);
  }
}

bool wait_until(const std::function<bool()> & pred, int timeout_ms = 3000)
{
  const auto deadline = Clock::now() + std::chrono::milliseconds(timeout_ms);
  while (!pred()) {
    if (Clock::now() > deadline) {
      return false;
    }
    std::this_thread::sleep_for(std::chrono::milliseconds(2));
  }
  return true;
}

struct Harness
{
  std::shared_ptr<MoveToPositionServer> server;
  rclcpp::Node::SharedPtr client_node;
  rclcpp_action::Client<MoveToPosition>::SharedPtr client;
  rclcpp::executors::MultiThreadedExecutor executor;
  std::thread spinner;

  Harness()
  {
    server = std::make_shared<MoveToPositionServer>();
    client_node = std::make_shared<rclcpp::Node>("p05_gate_client");
    client = rclcpp_action::create_client<MoveToPosition>(client_node, "move_to_position");
    executor.add_node(server);
    executor.add_node(client_node);
    spinner = std::thread([this]() {executor.spin();});
    expect(client->wait_for_action_server(std::chrono::seconds(10)), "action server not discovered");
  }

  ~Harness()
  {
    executor.cancel();
    if (spinner.joinable()) {
      spinner.join();
    }
    server.reset();  // the destructor's stop() joins the worker; must not hang
  }

  ClientGoalHandle::SharedPtr send()
  {
    MoveToPosition::Goal goal;
    goal.target_position.x = 1.0;
    goal.target_position.z = 0.5;
    auto future = client->async_send_goal(goal);
    if (future.wait_for(std::chrono::seconds(5)) != std::future_status::ready) {
      expect(false, "goal response timed out");
      return nullptr;
    }
    return future.get();
  }

  ResultFuture result(const ClientGoalHandle::SharedPtr & handle)
  {
    return client->async_get_result(handle);
  }

  bool stopping()
  {
    std::lock_guard<std::mutex> lock(server->mutex_);
    return server->stopping_;
  }

  bool busy()
  {
    std::lock_guard<std::mutex> lock(server->mutex_);
    return server->busy_;
  }

  std::shared_ptr<GoalHandle> active_handle()
  {
    std::lock_guard<std::mutex> lock(server->mutex_);
    return server->active_ ? server->active_->handle : nullptr;
  }

  bool cancel_accepted_by_example()
  {
    std::lock_guard<std::mutex> lock(server->mutex_);
    return server->active_ && server->active_->cancel_requested;
  }
};

std::string code(const ResultFuture & future, int timeout_ms = 5000)
{
  if (future.wait_for(std::chrono::milliseconds(timeout_ms)) != std::future_status::ready) {
    return "TIMEOUT";
  }
  switch (future.get().code) {
    case rclcpp_action::ResultCode::SUCCEEDED: return "SUCCEEDED";
    case rclcpp_action::ResultCode::CANCELED: return "CANCELED";
    case rclcpp_action::ResultCode::ABORTED: return "ABORTED";
    default: return "UNKNOWN";
  }
}

// Target reached on the second cycle -> SUCCEEDED.
void succeed()
{
  mock::hook = [](int call) {return call >= 2;};
  Harness h;
  auto goal = h.send();
  expect(goal != nullptr, "goal rejected");
  if (goal) {
    const auto outcome = code(h.result(goal));
    expect(outcome == "SUCCEEDED", "expected SUCCEEDED, got " + outcome);
  }
}

// stop() and the target are observed in the same cycle: the goal is aborted,
// never reported as succeeded during shutdown.
void stop_and_target_same_cycle()
{
  std::atomic<MoveToPositionServer *> server{nullptr};
  mock::hook = [&server](int call) {
      MoveToPositionServer * node = server.load();
      if (call == 2 && node) {
        std::lock_guard<std::mutex> lock(node->mutex_);
        node->stopping_ = true;
      }
      return call >= 2;
    };
  Harness h;
  server = h.server.get();
  auto goal = h.send();
  expect(goal != nullptr, "goal rejected");
  if (goal) {
    const auto outcome = code(h.result(goal));
    expect(outcome == "ABORTED", "stop and target in one cycle: expected ABORTED, got " + outcome);
  }
}

// A cancel the example accepted races with reaching the target: the goal ends
// CANCELED, never SUCCEEDED.
void cancel_vs_completion()
{
  std::atomic<Harness *> harness{nullptr};
  mock::hook = [&harness](int call) {
      Harness * h = harness.load();
      if (call == 2 && h) {
        wait_until([h]() {return h->cancel_accepted_by_example();});
      }
      return call >= 2;
    };
  Harness h;
  harness = &h;
  auto goal = h.send();
  expect(goal != nullptr, "goal rejected");
  if (goal) {
    auto result = h.result(goal);
    expect(wait_until([]() {return mock::calls.load() >= 1;}), "worker did not start");
    auto cancel = h.client->async_cancel_goal(goal);
    expect(
      cancel.wait_for(std::chrono::seconds(5)) == std::future_status::ready &&
      cancel.get()->return_code == action_msgs::srv::CancelGoal::Response::ERROR_NONE,
      "cancel before the decision was not accepted");
    const auto outcome = code(result);
    expect(outcome == "CANCELED", "accepted cancel raced with completion: got " + outcome);
  }
  harness = nullptr;
  mock::hook = [](int) {return false;};
}

// Deactivate (stop()) right after the goal was accepted: the goal is aborted,
// stop() returns, and a new goal is rejected.
void deactivate_after_accepted()
{
  mock::hook = [](int) {return false;};
  Harness h;
  auto goal = h.send();
  expect(goal != nullptr, "goal rejected");
  if (goal) {
    auto result = h.result(goal);
    h.server->stop();
    const auto outcome = code(result);
    expect(outcome == "ABORTED", "stop right after accept: expected ABORTED, got " + outcome);
    expect(h.send() == nullptr, "goal accepted after stop()");
  }
}

// A new goal arrives while the worker is stopping: it is rejected and the
// running goal is aborted.
void new_goal_while_stopping()
{
  std::atomic<bool> in_cycle{false};
  mock::hook = [&in_cycle](int call) {
      if (call == 2) {
        in_cycle = true;
        std::this_thread::sleep_for(std::chrono::milliseconds(600));
      }
      return false;
    };
  Harness h;
  auto goal = h.send();
  expect(goal != nullptr, "goal rejected");
  if (goal) {
    auto result = h.result(goal);
    expect(wait_until([&in_cycle]() {return in_cycle.load();}), "worker did not reach cycle 2");
    std::thread stopper([&h]() {h.server->stop();});
    expect(wait_until([&h]() {return h.stopping();}), "stop() did not set stopping");
    expect(h.send() == nullptr, "goal accepted while the worker was stopping");
    stopper.join();
    const auto outcome = code(result);
    expect(outcome == "ABORTED", "running goal during stop: expected ABORTED, got " + outcome);
  }
}

// The terminal call throws (the goal was already ended behind the example's
// back): busy_ is released and the next goal is accepted and succeeds.
void terminal_exception_releases_busy()
{
  std::atomic<Harness *> harness{nullptr};
  std::atomic<bool> sabotaged{false};
  mock::hook = [&harness, &sabotaged](int call) {
      Harness * h = harness.load();
      if (call == 2 && h && !sabotaged.exchange(true)) {
        auto handle = h->active_handle();
        if (handle) {
          handle->abort(std::make_shared<MoveToPosition::Result>());
        }
      }
      return call >= 2;
    };
  Harness h;
  harness = &h;
  auto first = h.send();
  expect(first != nullptr, "first goal rejected");
  if (first) {
    const auto outcome = code(h.result(first));
    expect(outcome == "ABORTED", "sabotaged goal: expected ABORTED, got " + outcome);
    expect(wait_until([&h]() {return !h.busy();}), "busy_ not released after the terminal call threw");
    auto second = h.send();
    expect(second != nullptr, "goal after a failed terminal call was rejected");
    if (second) {
      const auto next = code(h.result(second));
      expect(next == "SUCCEEDED", "goal after a failed terminal call: got " + next);
    }
  }
  harness = nullptr;
  mock::hook = [](int) {return false;};
}

// The node is destroyed while a goal runs: no hang, the destructor ends the goal itself, and
// a result that still reaches the client is ABORTED.
void destroy_running()
{
  mock::hook = [](int) {return false;};
  Harness h;
  auto goal = h.send();
  expect(goal != nullptr, "goal rejected");
  if (goal) {
    auto result = h.result(goal);
    expect(wait_until([]() {return mock::calls.load() >= 1;}), "worker did not start");
    auto server_goal = h.active_handle();
    h.server.reset();
    expect(server_goal && !server_goal->is_active(), "the destructor left the goal active");
    const auto outcome = code(result, 2000);
    expect(outcome == "ABORTED" || outcome == "TIMEOUT", "destroyed while running: got " + outcome);
    std::printf("INFO destroy_running result %s\n", outcome.c_str());
  }
}

struct Scenario
{
  const char * name;
  void (* run)();
};

const Scenario kScenarios[] = {
  {"succeed", succeed},
  {"stop_and_target_same_cycle", stop_and_target_same_cycle},
  {"cancel_vs_completion", cancel_vs_completion},
  {"deactivate_after_accepted", deactivate_after_accepted},
  {"new_goal_while_stopping", new_goal_while_stopping},
  {"terminal_exception_releases_busy", terminal_exception_releases_busy},
  {"destroy_running", destroy_running},
};
}  // namespace

int main(int argc, char ** argv)
{
  if (argc == 2 && std::strcmp(argv[1], "--list") == 0) {
    for (const auto & scenario : kScenarios) {
      std::printf("%s\n", scenario.name);
    }
    return 0;
  }
  if (argc != 2) {
    std::fprintf(stderr, "usage: p05_driver --list | <scenario>\n");
    return 2;
  }
  for (const auto & scenario : kScenarios) {
    if (std::strcmp(argv[1], scenario.name) == 0) {
      rclcpp::init(1, argv);
      scenario.run();
      rclcpp::shutdown();
      for (const auto & failure : failures) {
        std::printf("FAIL %s: %s\n", scenario.name, failure.c_str());
      }
      std::printf("DONE %s %s\n", scenario.name, failures.empty() ? "PASS" : "FAIL");
      std::fflush(stdout);
      return failures.empty() ? 0 : 1;
    }
  }
  std::fprintf(stderr, "unknown scenario %s\n", argv[1]);
  return 2;
}
