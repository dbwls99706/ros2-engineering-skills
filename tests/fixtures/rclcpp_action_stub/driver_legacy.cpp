// Plays the 94ff52c action server example (legacy_94ff52c_server.inc) through
// the scenarios its replacement passes, and prints what happened:
//   driver_legacy <scenario> <humble-kilted|lyrical-rolling>
#include <atomic>
#include <chrono>
#include <cstdio>
#include <memory>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

#include <rclcpp/rclcpp.hpp>
#include <rclcpp_action/rclcpp_action.hpp>
#include <my_robot_interfaces/action/move_to_position.hpp>

#include "scenario.hpp"

using MoveToPosition = my_robot_interfaces::action::MoveToPosition;
using GoalHandle = rclcpp_action::ServerGoalHandle<MoveToPosition>;

#include "legacy_94ff52c_server.inc"

namespace mock
{
std::atomic<bool> reached{false};
std::atomic<int> at_target_calls{0};
}  // namespace mock

bool LegacyMoveToPositionServer::at_target()
{
  ++mock::at_target_calls;
  return mock::reached.load();
}

double LegacyMoveToPositionServer::compute_progress()
{
  return 0.5;
}

namespace
{
using scenario::has_terminal;
using scenario::wait_until;

std::unique_ptr<LegacyMoveToPositionServer> node;

rclcpp_action::Server<MoveToPosition> & server()
{
  return *rclcpp_action::stub::last_server<MoveToPosition>();
}

int send()
{
  MoveToPosition::Goal goal;
  goal.target_position.z = 0.5;
  return server().send_goal(goal);
}

// Shutdown before the target is reached.
void shutdown_before_target()
{
  const int id = send();
  wait_until([] {return mock::at_target_calls >= 1;});
  rclcpp::stub::ok_flag() = false;
  wait_until([&] {return has_terminal(id);});
}

// The result publication fails after SUCCEEDED was reached.
void terminal_callback_throws()
{
  rclcpp_action::stub::hooks().on_terminal_state = [](int, const char *) {
      throw std::runtime_error("injected result publication failure");
    };
  mock::reached = true;
  const int id = send();
  wait_until([&] {return has_terminal(id);});
  std::this_thread::sleep_for(std::chrono::milliseconds(200));
}

// The node is destroyed while a goal runs and the context is still valid.
void destroy_running()
{
  send();
  wait_until([] {return mock::at_target_calls >= 1;});
  std::printf("DESTROYING\n");
  std::fflush(stdout);
  node.reset();
}
}  // namespace

int main(int argc, char ** argv)
{
  if (argc != 3) {
    return 2;
  }
  scenario::set_mode(argv[2]);
  const std::string name = argv[1];
  node = std::make_unique<LegacyMoveToPositionServer>();
  if (name == "shutdown_before_target") {
    shutdown_before_target();
  } else if (name == "terminal_callback_throws") {
    terminal_callback_throws();
  } else if (name == "destroy_running") {
    destroy_running();
  } else {
    return 2;
  }
  rclcpp::stub::ok_flag() = true;
  node.reset();
  return scenario::report(argv[1]);
}
