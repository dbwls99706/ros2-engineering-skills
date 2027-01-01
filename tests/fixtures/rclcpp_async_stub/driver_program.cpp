// Scenarios for the complete program of references/realtime.md: fence.inc holds the
// thread functions, lock_process_memory(), RTControlNode, RTExecutor and main(),
// unchanged and in the order of the document. The calls that need privileges are fakes.
#include <sys/mman.h>
#include <sys/resource.h>

#include <cerrno>
#include <stdexcept>

#include <rclcpp/rclcpp.hpp>
#include <sensor_msgs/msg/joint_state.hpp>

#include "events.hpp"

static int lock_calls = 0;
static bool lock_refused = false;
static int fake_mlockall(int flags)
{
  lock_calls += flags == (MCL_CURRENT | MCL_FUTURE);
  errno = lock_refused ? ENOMEM : 0;
  return lock_refused ? -1 : 0;
}

#define mlockall fake_mlockall
#define pthread_setschedparam fake::setschedparam
#define pthread_setaffinity_np fake::setaffinity
#define main documented_main
#include "fence.inc"
#undef main

using check::expect;

enum class Thrown {Nothing, Error, Number};
static Thrown thrown = Thrown::Nothing;
static std::atomic<int> control_steps{0};
static std::thread::id control_thread;
void RTControlNode::update_control(const JointState & state)
{
  control_thread = std::this_thread::get_id();
  ++control_steps;
  if (thrown == Thrown::Error) {
    throw std::runtime_error("bad joint state");
  }
  if (thrown == Thrown::Number) {
    throw 42;
  }
  expect(state.position.size() == 2, "the control step gets the joint state");
}
void RTControlNode::send_commands() {events::signal("commands sent");}

static int run_program()
{
  char name[] = "program";
  char * arguments[] = {name, nullptr};
  return documented_main(1, arguments);
}

// Sends one joint state as soon as the RT thread is set up, then does the last step.
static std::thread joint_state_source(std::function<void()> last_step = []() {})
{
  return std::thread([last_step]() {
             while (!fake::setup_done) {
               std::this_thread::sleep_for(std::chrono::milliseconds(1));
             }
             auto message = std::make_shared<sensor_msgs::msg::JointState>();
             message->position = {0.1, 0.2};
             if (auto subscription = rclcpp::stub::last_subscription<sensor_msgs::msg::JointState>().lock()) {
               subscription->receive(message);
             }
             last_step();
           });
}

static void normal()
{
  auto source = joint_state_source([]() {
        events::wait("commands sent");
        rclcpp::shutdown();
      });
  const int code = run_program();
  source.join();
  expect(code == 0, "a normal end gives exit code 0");
  expect(lock_calls == 1, "the program locks its memory once");
  expect(control_thread == fake::rt_thread, "the control callback runs on the RT thread");
  expect(control_thread != std::this_thread::get_id(), "and not on the main thread");
  expect(fake::priority == 70 && fake::cpu == 2, "priority and CPU of the RT thread");
}

static void lock_fails()
{
  lock_refused = true;
  expect(run_program() == 1, "exit code 1 without the memory lock");
  expect(!fake::setup_done, "the control thread was not started");
}

static void priority_fails()
{
  fake::priority_result = EPERM;
  expect(run_program() == 1, "exit code 1 without the priority");
}

static void control_fails()
{
  thrown = Thrown::Error;
  auto source = joint_state_source();
  expect(run_program() == 1, "exit code 1 after an exception in the control callback");
  source.join();
  expect(control_steps == 1, "no control step after the exception");
}

static void control_throws_no_exception_class()
{
  thrown = Thrown::Number;
  auto source = joint_state_source();
  expect(run_program() == 1, "exit code 1 whatever the control callback throws");
  source.join();
}

// *end* of the program while the calls of cancel() that *fails* names cannot wake the executor.
static std::function<void()> with_cancel(std::function<bool(int)> fails, void (*end)())
{
  return [fails, end]() {
           rclcpp::stub::cancel_fails = fails;
           end();
         };
}
static bool first(int call) {return call == 1;}
static bool second(int call) {return call == 2;}
static bool always(int) {return true;}

int main(int argc, char ** argv)
{
  return check::play(argc, argv, {
      {"normal", normal},
      {"lock_fails", lock_fails},
      {"priority_fails", priority_fails},
      {"control_fails", control_fails},
      {"control_throws_no_exception_class", control_throws_no_exception_class},
      {"normal_first_cancel_fails", with_cancel(first, normal)},
      {"normal_second_cancel_fails", with_cancel(second, normal)},
      {"normal_every_cancel_fails", with_cancel(always, normal)},
      {"control_fails_first_cancel_fails", with_cancel(first, control_fails)},
      {"control_fails_second_cancel_fails", with_cancel(second, control_fails)},
      {"control_fails_every_cancel_fails", with_cancel(always, control_fails)},
    });
}
