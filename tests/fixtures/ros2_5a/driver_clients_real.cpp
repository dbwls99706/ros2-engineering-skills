// Runtime gate for the service client and the action client of
// references/communication.md, against the installed rclcpp and rclcpp_action. The
// gate writes both fences, unchanged, to fence.inc; this driver plays the servers
// in the same process, one scenario per process:
//   clients_driver --list
//   clients_driver <scenario>
#include <chrono>
#include <cstdio>
#include <functional>
#include <map>
#include <memory>
#include <string>
#include <thread>
#include <vector>

#include "fence.inc"

using namespace std::chrono_literals;
using State = MoveToPositionClient::State;
using ServerGoalHandle = rclcpp_action::ServerGoalHandle<MoveToPosition>;

static std::vector<std::string> failures;
static void expect(bool condition, const std::string & what)
{
  if (!condition) {
    failures.push_back(what);
  }
}

// Never asks again after the first true: some conditions send something.
static bool spin_until(
  rclcpp::executors::SingleThreadedExecutor & executor, const std::function<bool()> & done, std::chrono::seconds limit = 8s)
{
  const auto end = std::chrono::steady_clock::now() + limit;
  while (!done()) {
    if (std::chrono::steady_clock::now() > end) {
      return false;
    }
    executor.spin_once(20ms);
  }
  return true;
}

// Answers a request when the scenario says so.
struct ModeServer
{
  explicit ModeServer(rclcpp::executors::SingleThreadedExecutor & executor)
  : node(std::make_shared<rclcpp::Node>("mode_server"))
  {
    service = node->create_service<SetMode>("set_mode",
      [this](std::shared_ptr<rclcpp::Service<SetMode>>, std::shared_ptr<rmw_request_id_t> header,
      std::shared_ptr<SetMode::Request>) {headers.push_back(header);});
    executor.add_node(node);
  }

  void answer(std::size_t index)
  {
    SetMode::Response response;
    response.success = true;
    service->send_response(*headers.at(index), response);
  }

  rclcpp::Node::SharedPtr node;
  std::vector<std::shared_ptr<rmw_request_id_t>> headers;
  rclcpp::Service<SetMode>::SharedPtr service;
};

static int log_lines = 0;
static std::string last_line;
static void count_log(
  const rcutils_log_location_t *, int, const char *, rcutils_time_point_value_t, const char * format, va_list * args)
{
  char text[512];
  std::vsnprintf(text, sizeof(text), format, *args);
  ++log_lines;
  last_line = text;
  std::printf("LOG %s\n", text);
}

static void service_answered()
{
  rclcpp::executors::SingleThreadedExecutor executor;
  ModeServer server(executor);
  auto node = std::make_shared<SetModeClient>();
  executor.add_node(node);
  expect(spin_until(executor, [&]() {return node->request_mode("active");}), "the server is found");
  expect(spin_until(executor, [&]() {return server.headers.size() == 1;}), "the request arrives");
  server.answer(0);
  expect(spin_until(executor, []() {return last_line.find("Mode active") == 0;}), "the callback runs");
}

static void service_unanswered()
{
  rclcpp::executors::SingleThreadedExecutor executor;
  ModeServer server(executor);
  auto node = std::make_shared<SetModeClient>();
  executor.add_node(node);
  expect(spin_until(executor, [&]() {return node->request_mode("active");}), "the server is found");
  expect(spin_until(executor, []() {return last_line.find("no answer") != std::string::npos;}),
    "the request is given up");
  const int before = log_lines;
  server.answer(0);
  spin_until(executor, []() {return false;}, 1s);
  expect(log_lines == before, "a late answer calls no callback");
  expect(server.headers.size() == 1, "the request was sent once");
}

// Accepts targets with x >= 0, finishes when the scenario says so.
struct MotionServer
{
  MotionServer()
  : node(std::make_shared<rclcpp::Node>("motion_server"))
  {
    server = rclcpp_action::create_server<MoveToPosition>(node, "move_to_position",
      [](const rclcpp_action::GoalUUID &, std::shared_ptr<const MoveToPosition::Goal> goal) {
        return goal->target_position.x < 0.0 ?
               rclcpp_action::GoalResponse::REJECT : rclcpp_action::GoalResponse::ACCEPT_AND_EXECUTE;
      },
      [](const std::shared_ptr<ServerGoalHandle>) {return rclcpp_action::CancelResponse::ACCEPT;},
      [this](const std::shared_ptr<ServerGoalHandle> handle) {goals.push_back(handle);});
    executor.add_node(node);
  }

  rclcpp::Node::SharedPtr node;
  std::vector<std::shared_ptr<ServerGoalHandle>> goals;
  rclcpp_action::Server<MoveToPosition>::SharedPtr server;
  rclcpp::executors::SingleThreadedExecutor executor;  // of its own: a server can be silent
};

struct Motion
{
  Motion() {executor.add_node(client);}

  bool send(double x)
  {
    MoveToPosition::Goal goal;
    goal.target_position.x = x;
    return spin_until(executor, [&]() {return client->send_goal(goal);});
  }

  bool reaches(State state, bool server_runs = true)
  {
    return spin_until(executor, [&]() {
               if (server_runs) {server.executor.spin_some();}
               return client->state() == state;
             });
  }

  MotionServer server;
  std::shared_ptr<MoveToPositionClient> client = std::make_shared<MoveToPositionClient>();
  rclcpp::executors::SingleThreadedExecutor executor;
};

static void action_ends()
{
  Motion motion;
  auto result = std::make_shared<MoveToPosition::Result>();
  expect(motion.send(1.0) && motion.reaches(State::Accepted), "accepted");
  motion.server.goals.at(0)->succeed(result);
  expect(motion.reaches(State::Succeeded), "succeeded");
  expect(motion.send(1.0) && motion.reaches(State::Accepted), "a second goal is accepted");
  motion.server.goals.at(1)->abort(result);
  expect(motion.reaches(State::Aborted), "aborted");
}

static void action_rejected()
{
  Motion motion;
  expect(motion.send(-1.0) && motion.reaches(State::Rejected), "rejected");
  expect(motion.server.goals.empty(), "the server runs nothing");
}

static void action_silent_server()
{
  Motion motion;
  expect(motion.send(1.0) && motion.reaches(State::Unknown, false), "no answer gives unknown");
  expect(motion.reaches(State::Accepted), "a late acceptance is used");
  motion.server.goals.at(0)->succeed(std::make_shared<MoveToPosition::Result>());
  expect(motion.reaches(State::Succeeded), "and so is the result");
}

static void action_canceled()
{
  Motion motion;
  expect(motion.send(1.0), "sent");
  motion.client->cancel_goal();  // before the acceptance: sent from goal_response_callback
  auto & goals = motion.server.goals;
  expect(spin_until(motion.executor, [&]() {
      motion.server.executor.spin_some();
      return goals.size() == 1 && goals.at(0)->is_canceling();
    }), "the server gets the cancel");
  goals.at(0)->canceled(std::make_shared<MoveToPosition::Result>());
  expect(motion.reaches(State::Canceled), "canceled");
}

static void action_forgotten()
{
  Motion motion;
  expect(motion.send(1.0) && motion.reaches(State::Unknown, false), "no answer gives unknown");
  // The server answers, but the client does not look before it forgets the goal.
  expect(spin_until(motion.server.executor, [&]() {return motion.server.goals.size() == 1;}), "accepted late");
  motion.client->forget_unknown_goal();
  spin_until(motion.executor, [&]() {motion.server.executor.spin_some(); return false;}, 1s);
  expect(motion.client->state() == State::Idle, "its answer does not reach the new client");
  expect(motion.send(1.0) && motion.reaches(State::Accepted), "a new goal is accepted");
}

// The reason for the member: what a client in a local variable gets.
static void local_client_hears_nothing()
{
  rclcpp::executors::SingleThreadedExecutor executor;
  ModeServer server(executor);
  auto node = std::make_shared<rclcpp::Node>("local_client");
  executor.add_node(node);
  bool answered = false;
  {
    auto client = node->create_client<SetMode>("set_mode");
    expect(client->wait_for_service(8s), "the server is found");
    client->async_send_request(std::make_shared<SetMode::Request>(),
      [&answered](rclcpp::Client<SetMode>::SharedFuture) {answered = true;});
    expect(spin_until(executor, [&]() {return server.headers.size() == 1;}), "the request arrives");
  }
  server.answer(0);
  spin_until(executor, []() {return false;}, 1s);
  expect(!answered, "the callback of a client that is gone never runs");
}

int main(int argc, char ** argv)
{
  const std::map<std::string, std::function<void()>> scenarios = {
    {"service_answered", service_answered},
    {"service_unanswered", service_unanswered},
    {"action_ends", action_ends},
    {"action_rejected", action_rejected},
    {"action_silent_server", action_silent_server},
    {"action_canceled", action_canceled},
    {"action_forgotten", action_forgotten},
    {"local_client_hears_nothing", local_client_hears_nothing},
  };
  if (argc != 2 || std::string(argv[1]) == "--list") {
    for (const auto & entry : scenarios) {
      std::printf("%s\n", entry.first.c_str());
    }
    return argc == 2 ? 0 : 2;
  }
  rclcpp::init(1, argv);
  rcutils_logging_set_output_handler(count_log);
  scenarios.at(argv[1])();
  rclcpp::shutdown();
  for (const auto & failure : failures) {
    std::printf("FAIL %s: %s\n", argv[1], failure.c_str());
  }
  std::printf("DONE %s %s\n", argv[1], failures.empty() ? "PASS" : "FAIL");
  std::fflush(stdout);
  return failures.empty() ? 0 : 1;
}
