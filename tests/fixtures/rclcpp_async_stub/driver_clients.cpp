// Scenarios for the service client and the action client of
// references/communication.md (fence.inc holds both classes, unchanged) and for the
// v1.13.1 examples (legacy_v1.13.1_clients.inc). The driver plays the servers: an
// answer comes when the scenario gives it, and the clocks of the examples only move
// when the scenario moves them.
#include <chrono>
#include <cinttypes>
#include <memory>
#include <string>
#include <vector>

#include <rclcpp/rclcpp.hpp>
#include <rclcpp_action/rclcpp_action.hpp>
#include <my_robot_interfaces/action/move_to_position.hpp>
#include <my_robot_interfaces/srv/set_mode.hpp>

#include "events.hpp"

static std::chrono::seconds clock_offset{0};

namespace std  // only so that the examples find the clocks below
{
namespace chrono
{
struct shifted_steady_clock
{
  using time_point = steady_clock::time_point;
  static time_point now() {return steady_clock::now() + clock_offset;}
};
struct shifted_system_clock
{
  static system_clock::time_point now() {return system_clock::now() + clock_offset;}
};
}  // namespace chrono
}  // namespace std

#define steady_clock shifted_steady_clock
#define system_clock shifted_system_clock
#include "fence.inc"
#undef steady_clock
#undef system_clock

using check::expect;
using State = MoveToPositionClient::State;
using rclcpp_action::ResultCode;

static void fire_timers(rclcpp::Node & node)
{
  for (const auto & callback : node.stub_timer_callbacks) {
    callback();
  }
}

// ---------------------------------------------------------------- service client

static std::shared_ptr<SetMode::Response> mode_response(bool success)
{
  auto response = std::make_shared<SetMode::Response>();
  response->success = success;
  response->message = "from the server";
  return response;
}

static std::shared_ptr<rclcpp::Client<SetMode>> service_client()
{
  return rclcpp::stub::last_client<SetMode>().lock();
}

static void service_answer_arrives()
{
  SetModeClient node;
  expect(node.request_mode("active"), "the request is sent");
  auto client = service_client();
  expect(client != nullptr, "the client is still there when the function has returned");
  if (!client) {return;}
  expect(client->sent.size() == 1 && client->sent[0]->mode == "active", "one request for the mode");
  expect(client->answer(1, mode_response(true)), "the callback gets the answer");
  clock_offset = std::chrono::seconds(100);
  fire_timers(node);
  expect(client->sent.size() == 1, "nothing is sent again");
}

static void service_refuses()
{
  SetModeClient node;
  node.request_mode("active");
  auto client = service_client();
  expect(client && client->answer(1, mode_response(false)), "the callback gets the refusal");
}

static void service_not_ready()
{
  rclcpp::stub::server_ready() = false;
  SetModeClient node;
  expect(!node.request_mode("active"), "false without a server");
  expect(service_client()->sent.empty(), "nothing is sent without a server");
}

static void service_answer_missing()
{
  SetModeClient node;
  node.request_mode("active");
  auto client = service_client();
  fire_timers(node);
  expect(client->pending_count() == 1, "a young request stays");
  clock_offset = std::chrono::seconds(3);
  fire_timers(node);
  expect(client->pending_count() == 0, "an old request is removed");
  expect(!client->answer(1, mode_response(true)), "a later answer finds nobody");
  expect(client->sent.size() == 1, "the request is not sent again");
}

// ---------------------------------------------------------------- action client

static std::shared_ptr<rclcpp_action::Client<MoveToPosition>> action_client()
{
  return rclcpp_action::last_client<MoveToPosition>().lock();
}

static MoveToPosition::Goal goal(double x)
{
  MoveToPosition::Goal result;
  result.target_position.x = x;
  return result;
}

static void ends_as(ResultCode code, State state)
{
  MoveToPositionClient node;
  expect(node.send_goal(goal(1.0)) && node.state() == State::Sent, "sent, not accepted yet");
  auto client = action_client();
  expect(client != nullptr, "the client is still there when the function has returned");
  if (!client) {return;}
  expect(!node.send_goal(goal(2.0)), "no second goal before the answer");
  client->respond(0, true);
  expect(node.state() == State::Accepted, "accepted is not finished");
  client->feedback(0, 50.0);
  expect(!node.send_goal(goal(2.0)), "no second goal while the first one runs");
  client->finish(0, code);
  expect(node.state() == state, "the result has its own state");
  expect(client->goals.size() == 1, "one goal was sent");
  const bool open = state == State::Unknown;
  expect(node.send_goal(goal(3.0)) != open, "a new goal only after a known end");
}

static void action_succeeds() {ends_as(ResultCode::SUCCEEDED, State::Succeeded);}
static void action_aborts() {ends_as(ResultCode::ABORTED, State::Aborted);}
static void action_canceled() {ends_as(ResultCode::CANCELED, State::Canceled);}
static void action_result_unknown() {ends_as(ResultCode::UNKNOWN, State::Unknown);}

static void action_rejected()
{
  MoveToPositionClient node;
  node.send_goal(goal(1.0));
  action_client()->respond(0, false);
  expect(node.state() == State::Rejected, "nullptr in goal_response_callback means rejected");
  clock_offset = std::chrono::seconds(100);
  fire_timers(node);
  expect(node.state() == State::Rejected, "the deadline does not change a known end");
  expect(node.send_goal(goal(2.0)), "a new goal can follow a rejected one");
}

static void action_server_not_ready()
{
  rclcpp::stub::server_ready() = false;
  MoveToPositionClient node;
  expect(!node.send_goal(goal(1.0)) && node.state() == State::Idle, "false and still idle");
  expect(action_client()->goals.empty(), "nothing is sent without a server");
}

static void action_response_missing()
{
  MoveToPositionClient node;
  node.send_goal(goal(1.0));
  fire_timers(node);
  expect(node.state() == State::Sent, "the deadline has not passed yet");
  clock_offset = std::chrono::seconds(3);
  fire_timers(node);
  expect(node.state() == State::Unknown, "no answer gives unknown");
  expect(!node.send_goal(goal(1.0)), "the goal is not sent again");
  auto client = action_client();
  expect(client->goals.size() == 1, "one goal was sent");
  client->respond(0, true);
  expect(node.state() == State::Accepted, "a late acceptance is used");
  client->finish(0, ResultCode::SUCCEEDED);
  expect(node.state() == State::Succeeded, "and so is the result");
}

static void action_result_missing()
{
  MoveToPositionClient node;
  node.send_goal(goal(1.0));
  action_client()->respond(0, true);
  clock_offset = std::chrono::seconds(30);
  fire_timers(node);
  expect(node.state() == State::Accepted, "a long motion is no failure");
  expect(action_client()->cancel_requests == 0, "and is not canceled");
  clock_offset = std::chrono::seconds(61);
  fire_timers(node);
  expect(node.state() == State::Unknown, "no result gives unknown");
  expect(action_client()->cancel_requests == 1, "the robot is asked once to end the goal");
  action_client()->finish(0, ResultCode::ABORTED);
  expect(node.state() == State::Aborted, "a late result is used");
}

static void action_cancel()
{
  MoveToPositionClient node;
  node.cancel_goal();
  expect(action_client()->cancel_requests == 0, "nothing to cancel");
  node.send_goal(goal(1.0));
  action_client()->respond(0, true);
  expect(action_client()->cancel_requests == 0, "a cancel from before the goal does not count");
  node.cancel_goal();
  expect(action_client()->cancel_requests == 1, "the cancel is sent");
  expect(node.state() == State::Accepted, "a request is not an end");
  expect(!node.send_goal(goal(2.0)), "no second goal before the server says how it ended");
  action_client()->finish(0, ResultCode::CANCELED);
  expect(node.state() == State::Canceled, "the result says that it ended");
  node.cancel_goal();
  expect(action_client()->refused_cancels == 0, "an ended goal is not canceled");
  node.send_goal(goal(2.0));
  action_client()->respond(1, true);
  expect(action_client()->cancel_requests == 1, "the cancel does not reach the next goal");
}

static void action_cancel_before_acceptance()
{
  MoveToPositionClient node;
  node.send_goal(goal(1.0));
  node.cancel_goal();
  expect(action_client()->cancel_requests == 0, "there is no handle yet");
  clock_offset = std::chrono::seconds(3);
  fire_timers(node);
  expect(node.state() == State::Unknown, "no answer gives unknown");
  action_client()->respond(0, true);
  expect(action_client()->cancel_requests == 1, "the cancel is not lost, also with a late acceptance");
}

static void action_cancel_unknown_result()
{
  MoveToPositionClient node;
  node.send_goal(goal(1.0));
  action_client()->respond(0, true);
  action_client()->finish(0, ResultCode::UNKNOWN);
  node.cancel_goal();
  expect(action_client()->refused_cancels == 0, "the server does not know the goal");
}

static void action_forget_unknown()
{
  MoveToPositionClient node;
  node.send_goal(goal(1.0));
  auto old_client = rclcpp_action::last_client<MoveToPosition>();
  node.forget_unknown_goal();
  expect(node.state() == State::Sent && !old_client.expired(), "an open goal is not forgotten");
  clock_offset = std::chrono::seconds(3);
  fire_timers(node);
  node.forget_unknown_goal();
  expect(node.state() == State::Idle, "idle after the check of the operator");
  expect(old_client.expired(), "the old client, and with it a late answer, is gone");
  expect(node.send_goal(goal(2.0)), "a new goal can be sent");
  expect(action_client()->goals.size() == 1, "through the new client");
}

// ---------------------------------------------------------------- v1.13.1 examples

#include "legacy_v1.13.1_clients.inc"

static void legacy_service_answer_is_lost()
{
  LegacyNode node;
  node.request_mode();
  expect(rclcpp::stub::last_client<SetMode>().expired(), "the client is gone before the answer");
}

static void legacy_action_answer_is_lost()
{
  LegacyNode node;
  node.send_goal();
  expect(rclcpp_action::last_client<MoveToPosition>().expired(), "the client is gone before the answer");
}

static void legacy_rejection_is_silent()
{
  LegacyNode node;
  node.keep = true;
  node.send_goal();
  const int before = rclcpp::stub::log_count();
  action_client()->respond(0, false);
  expect(rclcpp::stub::log_count() == before, "nothing in the example runs for a rejected goal");
}

int main(int argc, char ** argv)
{
  return check::play(argc, argv, {
      {"service_answer_arrives", service_answer_arrives},
      {"service_refuses", service_refuses},
      {"service_not_ready", service_not_ready},
      {"service_answer_missing", service_answer_missing},
      {"action_succeeds", action_succeeds},
      {"action_aborts", action_aborts},
      {"action_canceled", action_canceled},
      {"action_result_unknown", action_result_unknown},
      {"action_rejected", action_rejected},
      {"action_server_not_ready", action_server_not_ready},
      {"action_response_missing", action_response_missing},
      {"action_result_missing", action_result_missing},
      {"action_cancel", action_cancel},
      {"action_cancel_before_acceptance", action_cancel_before_acceptance},
      {"action_cancel_unknown_result", action_cancel_unknown_result},
      {"action_forget_unknown", action_forget_unknown},
      {"legacy_service_answer_is_lost", legacy_service_answer_is_lost},
      {"legacy_action_answer_is_lost", legacy_action_answer_is_lost},
      {"legacy_rejection_is_silent", legacy_rejection_is_silent},
    });
}
