// Scenarios for the RTExecutor of references/realtime.md section 5 (fence.inc holds
// this class and the two thread functions of section 3, unchanged). The driver uses
// only API that rclcpp has as well, so it also builds against a ROS installation.
// Events fix the order of the two threads; no scenario depends on a sleep.
#include <cerrno>
#include <cstring>
#include <exception>
#include <iostream>
#include <memory>
#include <stdexcept>
#include <system_error>
#include <type_traits>
#include <utility>

#include <rclcpp/rclcpp.hpp>

#include "events.hpp"

using namespace std::chrono_literals;

// The executor of the example, with an event where the RT thread enters it.
static std::function<void()> on_enter;  // set before the RT thread starts
static bool cancel_fails = false;  // as when the guard condition cannot be triggered

namespace rclcpp
{
namespace executors
{
class ObservedExecutor : public SingleThreadedExecutor
{
public:
  void spin()
  {
    if (on_enter) {on_enter();}
    SingleThreadedExecutor::spin();
  }
  void spin_once(std::chrono::nanoseconds timeout)
  {
    if (on_enter) {on_enter();}
    SingleThreadedExecutor::spin_once(timeout);
  }
  void cancel()
  {
    SingleThreadedExecutor::cancel();
    if (cancel_fails) {throw std::runtime_error("Failed to trigger guard condition in cancel");}
  }
};
}  // namespace executors
}  // namespace rclcpp

namespace std  // only so that the example finds the class below
{
// A thread with an event where another one starts to wait for its end: the stop is requested by then.
class observed_thread : public thread
{
public:
  using thread::thread;
  void join()
  {
    events::signal("stopping");
    thread::join();
  }
};
}  // namespace std

#define SingleThreadedExecutor ObservedExecutor
#define thread observed_thread
#define pthread_setschedparam fake::setschedparam
#define pthread_setaffinity_np fake::setaffinity
#include "fence.inc"
#undef SingleThreadedExecutor
#undef thread
#undef pthread_setschedparam
#undef pthread_setaffinity_np

using check::expect;

// So that a class without these members fails its scenario instead of the build.
template<typename T, typename = void>
struct HasStop : std::false_type {};
template<typename T>
struct HasStop<T, std::void_t<decltype(std::declval<T &>().stop())>> : std::true_type {};
template<typename T, typename = void>
struct HasError : std::false_type {};
template<typename T>
struct HasError<T, std::void_t<decltype(std::declval<T &>().error())>> : std::true_type {};

template<typename T>
bool stop(T & executor)
{
  if constexpr (HasStop<T>::value) {
    executor.stop();
    return true;
  }
  return false;
}

template<typename T>
std::exception_ptr error_of(const T & executor)
{
  if constexpr (HasError<T>::value) {
    return executor.error();
  }
  return nullptr;
}

class ControlNode : public rclcpp::Node
{
public:
  explicit ControlNode(std::function<void()> callback)
  : Node("rt_executor_test")
  {
    group = create_callback_group(rclcpp::CallbackGroupType::MutuallyExclusive, false);
    timer = create_wall_timer(2ms, [this, callback]() {
          callback();
          if (++calls == 5) {events::signal("five calls");}
        }, group);
  }

  std::atomic<int> calls{0};
  rclcpp::CallbackGroup::SharedPtr group;
  rclcpp::TimerBase::SharedPtr timer;
};

static std::shared_ptr<ControlNode> make_node(std::function<void()> callback = []() {})
{
  return std::make_shared<ControlNode>(std::move(callback));
}

static void normal()
{
  std::atomic<bool> other_thread{false};
  auto node = make_node([&other_thread]() {
        if (!fake::setup_done || std::this_thread::get_id() != fake::rt_thread) {other_thread = true;}
      });
  {
    RTExecutor executor;
    executor.run(node, node->group, 70, 2);
    events::wait("five calls");
    expect(!error_of(executor), "no error is reported while the thread runs");
  }
  const int calls = node->calls;
  expect(!other_thread, "the callbacks run on the thread that got the priority");
  expect(fake::priority == 70 && fake::cpu == 2, "the thread got priority 70 and CPU 2");
  std::this_thread::sleep_for(20ms);
  expect(node->calls == calls, "no callback runs after the destructor");
}

static void stop_before_run()
{
  auto node = make_node();
  RTExecutor executor;
  expect(stop(executor), "the executor has stop()");
  bool refused = false;
  try {
    executor.run(node, node->group, 70, 2);
  } catch (const std::logic_error &) {
    refused = true;
  }
  expect(refused, "run() after stop() is refused");
  expect(!fake::setup_done, "no thread was started");
}

// The stop comes while the thread still sets its priority.
static void stop_during_setup()
{
  fake::during_setup = []() {
      events::signal("in setup");
      events::wait("stopping");
    };
  auto node = make_node();
  {
    RTExecutor executor;
    executor.run(node, node->group, 70, 2);
    events::wait("in setup");
  }
  expect(node->calls == 0, "no callback runs after the stop");
}

// The stop comes after the last look at any flag and before spinning is set.
static void stop_just_before_spinning()
{
  on_enter = []() {
      events::signal("entering");
      events::wait("stopping");
    };
  auto node = make_node();
  RTExecutor executor;
  executor.run(node, node->group, 70, 2);
  events::wait("entering");
}

static void stop_during_a_callback()
{
  std::atomic<bool> finished{false};
  auto node = make_node([&finished]() {
        events::signal("in callback");
        events::wait("stopping");
        finished = true;
      });
  {
    RTExecutor executor;
    executor.run(node, node->group, 70, 2);
    events::wait("in callback");
  }
  expect(finished, "the stop waits for the callback that is running");
  expect(node->calls == 1, "no other callback runs after the stop");
}

static void stop_more_than_once()
{
  auto node = make_node();
  RTExecutor executor;
  executor.run(node, node->group, 70, 2);
  events::wait("five calls");
  std::thread other([&executor]() {stop(executor);});
  stop(executor);
  const int calls = node->calls;
  stop(executor);
  other.join();
  expect(!error_of(executor), "a stop is not an error");
  expect(node->calls == calls, "no callback runs after the first stop");
}

// cancel() cannot wake the thread: the stop and the destructor have to get to the join without it.
static void stop_when_cancel_fails()
{
  cancel_fails = true;
  auto node = make_node();
  {
    RTExecutor executor;
    executor.run(node, node->group, 70, 2);
    events::wait("five calls");
    stop(executor);
  }
  const int calls = node->calls;
  std::this_thread::sleep_for(20ms);
  expect(node->calls == calls, "no callback runs after the stop");
}

static void stop_against_run()
{
  for (int i = 0; i < 50; ++i) {
    auto node = make_node();
    RTExecutor executor;
    std::thread other([&executor]() {stop(executor);});
    try {
      executor.run(node, node->group, 70, 2);
    } catch (const std::logic_error &) {
    }
    other.join();
    const int calls = node->calls;
    std::this_thread::sleep_for(3ms);
    expect(node->calls == calls, "the thread ends whichever comes first");
  }
}

static void destroyed_by_an_exception()
{
  cancel_fails = true;
  auto node = make_node();
  std::string what;
  try {
    RTExecutor executor;
    executor.run(node, node->group, 70, 2);
    events::wait("five calls");
    throw std::runtime_error("of the main thread");
  } catch (const std::runtime_error & error) {
    what = error.what();
  }
  expect(what == "of the main thread", "the first exception is the one that arrives");
  const int calls = node->calls;
  std::this_thread::sleep_for(20ms);
  expect(node->calls == calls, "the thread has ended");
}

static void start_and_stop_many_times()
{
  auto node = make_node();
  for (int i = 0; i < 100; ++i) {
    RTExecutor executor;
    executor.run(node, node->group, 70, 2);
  }
}

static void second_run()
{
  auto node = make_node();
  auto other = make_node();
  RTExecutor executor;
  executor.run(node, node->group, 70, 2);
  bool refused = false;
  try {
    executor.run(other, other->group, 60, 3);
  } catch (const std::logic_error &) {
    refused = true;
  }
  expect(refused, "the second run() is refused");
  events::wait("five calls");
  expect(node->calls >= 5 && other->calls == 0, "the first run goes on");
}

static void wait_for_error(const RTExecutor & executor)
{
  while (HasError<RTExecutor>::value && !error_of(executor)) {
    std::this_thread::sleep_for(1ms);
  }
}

static void callback_throws()
{
  auto node = make_node([]() {throw std::runtime_error("bad state");});
  RTExecutor executor;
  executor.run(node, node->group, 70, 2);
  wait_for_error(executor);
  std::string what;
  try {
    if (error_of(executor)) {std::rethrow_exception(error_of(executor));}
  } catch (const std::runtime_error & error) {
    what = error.what();
  }
  expect(what == "bad state", "error() gives the exception of the callback");
}

static void callback_throws_no_exception_class()
{
  auto node = make_node([]() {throw 42;});
  RTExecutor executor;
  executor.run(node, node->group, 70, 2);
  wait_for_error(executor);
  int thrown = 0;
  try {
    if (error_of(executor)) {std::rethrow_exception(error_of(executor));}
  } catch (int value) {
    thrown = value;
  }
  expect(thrown == 42, "error() gives what the callback has thrown");
}

static void refused(int code)
{
  auto node = make_node();
  RTExecutor executor;
  executor.run(node, node->group, 70, 2);
  if (!HasError<RTExecutor>::value) {
    events::wait("five calls");
  }
  wait_for_error(executor);
  int reported = 0;
  try {
    if (error_of(executor)) {std::rethrow_exception(error_of(executor));}
  } catch (const std::system_error & error) {
    reported = error.code().value();
  }
  expect(reported == code, "error() gives the error number of the refused call");
  expect(node->calls == 0, "no control callback runs without the priority and the CPU");
}

static void priority_refused()
{
  fake::priority_result = EPERM;
  refused(EPERM);
}

static void cpu_refused()
{
  fake::affinity_result = EINVAL;
  refused(EINVAL);
}

static void owner_drops_the_node()
{
  auto node = make_node();
  std::weak_ptr<ControlNode> alive = node;
  {
    RTExecutor executor;
    executor.run(node, node->group, 70, 2);
    node.reset();
    expect(!alive.expired(), "the node lives as long as the thread");
    if (!alive.expired()) {events::wait("five calls");}
  }
  expect(alive.expired(), "the node goes with the executor");
}

static void context_shutdown()
{
  auto node = make_node();
  RTExecutor executor;
  executor.run(node, node->group, 70, 2);
  events::wait("five calls");
  rclcpp::shutdown();
  expect(stop(executor), "the executor has stop()");
  expect(!error_of(executor), "a shutdown is not an error");
}

int main(int argc, char ** argv)
{
  rclcpp::init(0, nullptr);
  const int code = check::play(argc, argv, {
      {"normal", normal},
      {"stop_before_run", stop_before_run},
      {"stop_during_setup", stop_during_setup},
      {"stop_just_before_spinning", stop_just_before_spinning},
      {"stop_during_a_callback", stop_during_a_callback},
      {"stop_more_than_once", stop_more_than_once},
      {"stop_when_cancel_fails", stop_when_cancel_fails},
      {"stop_against_run", stop_against_run},
      {"destroyed_by_an_exception", destroyed_by_an_exception},
      {"callback_throws_no_exception_class", callback_throws_no_exception_class},
      {"start_and_stop_many_times", start_and_stop_many_times},
      {"second_run", second_run},
      {"callback_throws", callback_throws},
      {"priority_refused", priority_refused},
      {"cpu_refused", cpu_refused},
      {"owner_drops_the_node", owner_drops_the_node},
      {"context_shutdown", context_shutdown},
    });
  rclcpp::shutdown();
  return code;
}
