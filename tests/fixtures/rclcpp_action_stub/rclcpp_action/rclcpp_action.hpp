// ROS-free model of the rclcpp_action server side, for compiling and running
// the action server examples of the references under a controllable schedule.
//
// Modelled on upstream (release tags):
//   * goal state transitions: rcl 10.4.6
//     rcl_action/src/rcl_action/goal_state_machine.c L83-98 (ACCEPTED:
//     EXECUTE, CANCEL_GOAL; EXECUTING: CANCEL_GOAL, SUCCEED, ABORT; CANCELING:
//     SUCCEED, ABORT, CANCELED). Any other event fails, and rclcpp turns the
//     failure into rclcpp::exceptions::RCLError.
//   * ServerGoalHandle::succeed/abort/canceled: rclcpp 28.1.24
//     rclcpp_action/include/rclcpp_action/server_goal_handle.hpp L167-215:
//     transition first, then on_terminal_state_ (which may throw).
//   * ACCEPT_AND_EXECUTE moves the goal to EXECUTING before the accepted
//     callback runs: rclcpp 28.1.24 rclcpp_action/src/server.cpp L601-612.
//   * Cancel: handle_cancel_ is called first and _cancel_goal() only after it
//     returned ACCEPT; an RCLError there turns the answer into REJECT:
//     rclcpp 28.1.24 rclcpp_action/include/rclcpp_action/server.hpp L449-461.
//   * The server keeps only weak references to goal handles (server.hpp L443-446, L525).
//   * ~ServerGoalHandle of a goal that never reached a terminal state:
//     Humble 16.0.23 / Jazzy 28.1.24 / Kilted 29.5.12 L244-251 cancel it
//     (try_canceling) and do not catch; Lyrical 32.0.7 / Rolling 33.2.2
//     L261-279 abort it when executing or canceling, else cancel it, and catch
//     every exception. stub::dtor_mode() selects which one is modelled.
#pragma once

#include <array>
#include <cstdint>
#include <functional>
#include <map>
#include <memory>
#include <mutex>
#include <sstream>
#include <string>
#include <utility>
#include <vector>

#include <rclcpp/rclcpp.hpp>

namespace rclcpp_action
{
using GoalUUID = std::array<uint8_t, 16>;

enum class GoalResponse { REJECT = 1, ACCEPT_AND_EXECUTE = 2, ACCEPT_AND_DEFER = 3 };
enum class CancelResponse { REJECT = 1, ACCEPT = 2 };

namespace stub
{
enum class State { Accepted, Executing, Canceling, Succeeded, Canceled, Aborted };
enum class Event { Execute, CancelGoal, Succeed, Abort, Canceled };
enum class DtorMode { CancelUncaught, AbortFirstCaught };

inline const char * name(State state)
{
  switch (state) {
    case State::Accepted: return "ACCEPTED";
    case State::Executing: return "EXECUTING";
    case State::Canceling: return "CANCELING";
    case State::Succeeded: return "SUCCEEDED";
    case State::Canceled: return "CANCELED";
    default: return "ABORTED";
  }
}

inline const char * name(Event event)
{
  switch (event) {
    case Event::Execute: return "EXECUTE";
    case Event::CancelGoal: return "CANCEL_GOAL";
    case Event::Succeed: return "SUCCEED";
    case Event::Abort: return "ABORT";
    default: return "CANCELED";
  }
}

// rcl goal_state_machine.c transition table; false = no handler (an error).
inline bool transition(State from, Event event, State * to)
{
  switch (from) {
    case State::Accepted:
      if (event == Event::Execute) {*to = State::Executing; return true;}
      if (event == Event::CancelGoal) {*to = State::Canceling; return true;}
      return false;
    case State::Executing:
      if (event == Event::CancelGoal) {*to = State::Canceling; return true;}
      if (event == Event::Succeed) {*to = State::Succeeded; return true;}
      if (event == Event::Abort) {*to = State::Aborted; return true;}
      return false;
    case State::Canceling:
      if (event == Event::Succeed) {*to = State::Succeeded; return true;}
      if (event == Event::Abort) {*to = State::Aborted; return true;}
      if (event == Event::Canceled) {*to = State::Canceled; return true;}
      return false;
    default:
      return false;
  }
}

inline bool is_active(State state)
{
  return state == State::Accepted || state == State::Executing || state == State::Canceling;
}

// Everything a scenario observes, in order.
struct Recorder
{
  std::mutex mutex;
  std::vector<std::string> lines;
  std::map<int, std::vector<std::string>> terminal;  // goal id -> terminal states reported
  int rejected_terminal_calls{0};  // terminal calls the state machine refused (user code)

  void add(const std::string & line)
  {
    std::lock_guard<std::mutex> lock(mutex);
    lines.push_back(line);
  }
};

inline Recorder & recorder()
{
  static Recorder instance;
  return instance;
}

inline DtorMode & dtor_mode()
{
  static DtorMode mode = DtorMode::CancelUncaught;
  return mode;
}

// Hooks a scenario installs; each receives the goal id.
struct Hooks
{
  std::function<void(int, const char *)> before_terminal;  // before the transition
  std::function<void(int, const char *)> on_terminal_state;  // after it; may throw
  std::function<void(int)> on_feedback;  // may throw
};

inline Hooks & hooks()
{
  static Hooks instance;
  return instance;
}
}  // namespace stub

template<typename ActionT>
class ServerGoalHandle
{
public:
  ServerGoalHandle(int id, GoalUUID uuid)
  : id_(id), uuid_(uuid) {}

  ServerGoalHandle(const ServerGoalHandle &) = delete;
  ServerGoalHandle & operator=(const ServerGoalHandle &) = delete;

  virtual ~ServerGoalHandle()
  {
    if (stub::dtor_mode() == stub::DtorMode::CancelUncaught) {
      // Humble, Jazzy, Kilted: try_canceling() and report CANCELED, no catch.
      if (try_canceling()) {
        terminal_reported("CANCELED(destructor)");
        call_on_terminal("CANCELED");
      }
      return;
    }
    // Lyrical, Rolling: abort if executing or canceling, else cancel; catch all.
    try {
      if (try_event(stub::Event::Abort)) {
        terminal_reported("ABORTED(destructor)");
        call_on_terminal("ABORTED");
      } else if (try_canceling()) {
        terminal_reported("CANCELED(destructor)");
        call_on_terminal("CANCELED");
      }
    } catch (const std::exception &) {
    }
  }

  bool is_canceling() const
  {
    std::lock_guard<std::mutex> lock(mutex_);
    return state_ == stub::State::Canceling;
  }

  bool is_active() const
  {
    std::lock_guard<std::mutex> lock(mutex_);
    return stub::is_active(state_);
  }

  bool is_executing() const
  {
    std::lock_guard<std::mutex> lock(mutex_);
    return state_ == stub::State::Executing;
  }

  const GoalUUID & get_goal_id() const
  {
    return uuid_;
  }

  void publish_feedback(std::shared_ptr<typename ActionT::Feedback> feedback)
  {
    (void)feedback;
    if (stub::hooks().on_feedback) {
      stub::hooks().on_feedback(id_);
    }
  }

  void succeed(std::shared_ptr<typename ActionT::Result> result)
  {
    (void)result;
    terminal_call(stub::Event::Succeed, "SUCCEEDED");
  }

  void abort(std::shared_ptr<typename ActionT::Result> result)
  {
    (void)result;
    terminal_call(stub::Event::Abort, "ABORTED");
  }

  void canceled(std::shared_ptr<typename ActionT::Result> result)
  {
    (void)result;
    terminal_call(stub::Event::Canceled, "CANCELED");
  }

  // \internal, called by the server.
  void _execute()
  {
    update(stub::Event::Execute);
  }

  void _cancel_goal()
  {
    update(stub::Event::CancelGoal);
  }

  int stub_id() const
  {
    return id_;
  }

  stub::State stub_state() const
  {
    std::lock_guard<std::mutex> lock(mutex_);
    return state_;
  }

private:
  void update(stub::Event event)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    stub::State next;
    if (!stub::transition(state_, event, &next)) {
      std::ostringstream what;
      what << "goal " << id_ << ": event " << stub::name(event) << " in state " <<
        stub::name(state_);
      throw rclcpp::exceptions::RCLError(what.str());
    }
    state_ = next;
  }

  bool try_event(stub::Event event)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    stub::State next;
    if (!stub::transition(state_, event, &next)) {
      return false;
    }
    state_ = next;
    return true;
  }

  // try_canceling(): CANCEL_GOAL if cancelable, then CANCELED if canceling.
  bool try_canceling()
  {
    std::lock_guard<std::mutex> lock(mutex_);
    stub::State next;
    if (stub::transition(state_, stub::Event::CancelGoal, &next)) {
      state_ = next;
    }
    if (state_ == stub::State::Canceling) {
      state_ = stub::State::Canceled;
      return true;
    }
    return false;
  }

  void terminal_call(stub::Event event, const char * status)
  {
    if (stub::hooks().before_terminal) {
      stub::hooks().before_terminal(id_, status);
    }
    try {
      update(event);
    } catch (const rclcpp::exceptions::RCLError &) {
      auto & rec = stub::recorder();
      {
        std::lock_guard<std::mutex> lock(rec.mutex);
        ++rec.rejected_terminal_calls;
      }
      rec.add("goal " + std::to_string(id_) + " refused " + status);
      throw;
    }
    terminal_reported(status);
    call_on_terminal(status);
  }

  void terminal_reported(const std::string & status)
  {
    auto & rec = stub::recorder();
    {
      std::lock_guard<std::mutex> lock(rec.mutex);
      rec.terminal[id_].push_back(status);
    }
    rec.add("goal " + std::to_string(id_) + " " + status);
  }

  void call_on_terminal(const char * status)
  {
    if (stub::hooks().on_terminal_state) {
      stub::hooks().on_terminal_state(id_, status);
    }
  }

  const int id_;
  const GoalUUID uuid_;
  mutable std::mutex mutex_;
  stub::State state_{stub::State::Accepted};
};

template<typename ActionT>
class Server
{
public:
  using SharedPtr = std::shared_ptr<Server<ActionT>>;
  using GoalHandleT = ServerGoalHandle<ActionT>;
  using GoalCallback = std::function<GoalResponse(
        const GoalUUID &, std::shared_ptr<const typename ActionT::Goal>)>;
  using CancelCallback = std::function<CancelResponse(std::shared_ptr<GoalHandleT>)>;
  using AcceptedCallback = std::function<void(std::shared_ptr<GoalHandleT>)>;

  Server(GoalCallback goal, CancelCallback cancel, AcceptedCallback accepted)
  : handle_goal_(std::move(goal)), handle_cancel_(std::move(cancel)),
    handle_accepted_(std::move(accepted)) {}

  // Test API. Returns the goal id, or -1 when the goal was rejected. `between`
  // runs after the goal callback accepted and the goal moved to EXECUTING, and
  // before the accepted callback, as in rclcpp's server.cpp.
  int send_goal(
    const typename ActionT::Goal & goal,
    const std::function<void(int)> & between = nullptr)
  {
    const int id = next_id_++;
    GoalUUID uuid{};
    uuid[0] = static_cast<uint8_t>(id);
    const GoalResponse response = handle_goal_(
      uuid, std::make_shared<const typename ActionT::Goal>(goal));
    if (response == GoalResponse::REJECT) {
      stub::recorder().add("goal " + std::to_string(id) + " rejected");
      return -1;
    }
    auto handle = std::make_shared<GoalHandleT>(id, uuid);
    {
      std::lock_guard<std::mutex> lock(mutex_);
      goals_[id] = handle;
    }
    if (response == GoalResponse::ACCEPT_AND_EXECUTE) {
      handle->_execute();
    }
    stub::recorder().add("goal " + std::to_string(id) + " accepted");
    if (between) {
      between(id);
    }
    handle_accepted_(handle);
    return id;
  }

  // Test API: a client cancel request for one goal. `between` runs after
  // handle_cancel returned ACCEPT and before the goal moves to CANCELING.
  CancelResponse cancel_goal(int id, const std::function<void()> & between = nullptr)
  {
    std::shared_ptr<GoalHandleT> handle;
    {
      std::lock_guard<std::mutex> lock(mutex_);
      auto found = goals_.find(id);
      if (found != goals_.end()) {
        handle = found->second.lock();
      }
    }
    CancelResponse response = CancelResponse::REJECT;
    if (handle) {
      response = handle_cancel_(handle);
      if (response == CancelResponse::ACCEPT) {
        if (between) {
          between();
        }
        try {
          handle->_cancel_goal();
        } catch (const rclcpp::exceptions::RCLError &) {
          response = CancelResponse::REJECT;
        }
      }
    }
    stub::recorder().add(
      "cancel " + std::to_string(id) +
      (response == CancelResponse::ACCEPT ? " ACCEPT" : " REJECT"));
    return response;
  }

  bool goal_alive(int id)
  {
    std::lock_guard<std::mutex> lock(mutex_);
    auto found = goals_.find(id);
    return found != goals_.end() && !found->second.expired();
  }

private:
  GoalCallback handle_goal_;
  CancelCallback handle_cancel_;
  AcceptedCallback handle_accepted_;
  std::mutex mutex_;
  std::map<int, std::weak_ptr<GoalHandleT>> goals_;
  int next_id_{1};
};

namespace stub
{
template<typename ActionT>
typename Server<ActionT>::SharedPtr & last_server()
{
  static typename Server<ActionT>::SharedPtr server;
  return server;
}
}  // namespace stub

template<typename ActionT, typename NodeT, typename GoalCb, typename CancelCb, typename AcceptedCb>
typename Server<ActionT>::SharedPtr create_server(
  NodeT node, const std::string & name, GoalCb && goal, CancelCb && cancel,
  AcceptedCb && accepted)
{
  (void)node;
  (void)name;
  auto server = std::make_shared<Server<ActionT>>(
    std::forward<GoalCb>(goal), std::forward<CancelCb>(cancel),
    std::forward<AcceptedCb>(accepted));
  stub::last_server<ActionT>() = server;
  return server;
}
}  // namespace rclcpp_action
