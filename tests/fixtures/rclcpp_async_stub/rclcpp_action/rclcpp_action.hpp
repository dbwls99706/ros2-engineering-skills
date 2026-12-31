// ROS-free stand-in for the rclcpp_action client, for the client example of
// references/communication.md. Modelled on client.hpp and client.cpp of
// rclcpp_action 16.0.23 to 33.2.2: a rejected goal calls goal_response_callback
// with nullptr and nothing else, the result is requested after the acceptance,
// and every open answer goes away with the client.
#pragma once

#include <cstddef>
#include <functional>
#include <memory>
#include <stdexcept>
#include <string>
#include <vector>

#include "rclcpp/rclcpp.hpp"

namespace rclcpp_action
{
enum class ResultCode : int8_t {UNKNOWN = 0, SUCCEEDED = 4, CANCELED = 5, ABORTED = 6};

template<typename ActionT>
class ClientGoalHandle
{
public:
  using SharedPtr = std::shared_ptr<ClientGoalHandle<ActionT>>;
  struct WrappedResult
  {
    ResultCode code;
    std::shared_ptr<typename ActionT::Result> result;
  };
  bool ended{false};
};

template<typename ActionT>
class Client
{
public:
  using SharedPtr = std::shared_ptr<Client<ActionT>>;
  using GoalHandle = ClientGoalHandle<ActionT>;
  using WrappedResult = typename GoalHandle::WrappedResult;
  struct SendGoalOptions
  {
    std::function<void(typename GoalHandle::SharedPtr)> goal_response_callback;
    std::function<void(typename GoalHandle::SharedPtr,
      const std::shared_ptr<const typename ActionT::Feedback>)> feedback_callback;
    std::function<void(const WrappedResult &)> result_callback;
  };

  bool action_server_is_ready() const {return rclcpp::stub::server_ready();}

  void async_send_goal(const typename ActionT::Goal & goal, const SendGoalOptions & options = {})
  {
    if (inside_goal_response_) {  // goal_requests_mutex is a plain std::mutex up to 28.1.24
      throw std::logic_error("deadlock: a goal sent from goal_response_callback");
    }
    goals.push_back(goal);
    options_.push_back(options);
  }

  // rclcpp_action throws UnknownGoalHandleError when the result has arrived already.
  template<typename CallbackT = std::nullptr_t>
  void async_cancel_goal(typename GoalHandle::SharedPtr handle, CallbackT = nullptr)
  {
    if (handle->ended) {
      ++refused_cancels;
    } else {
      ++cancel_requests;
    }
  }

  void respond(std::size_t index, bool accepted)
  {
    inside_goal_response_ = true;
    handles_.resize(goals.size());
    handles_.at(index) = accepted ? std::make_shared<GoalHandle>() : nullptr;
    if (options_.at(index).goal_response_callback) {
      options_.at(index).goal_response_callback(handles_.at(index));
    }
    inside_goal_response_ = false;
  }

  void feedback(std::size_t index, double progress)
  {
    auto message = std::make_shared<typename ActionT::Feedback>();
    message->progress = progress;
    options_.at(index).feedback_callback(std::make_shared<GoalHandle>(), message);
  }

  void finish(std::size_t index, ResultCode code)
  {
    handles_.at(index)->ended = true;
    options_.at(index).result_callback(WrappedResult{code, std::make_shared<typename ActionT::Result>()});
  }

  std::vector<typename ActionT::Goal> goals;
  int cancel_requests{0};
  int refused_cancels{0};

private:
  std::vector<SendGoalOptions> options_;
  std::vector<typename GoalHandle::SharedPtr> handles_;
  bool inside_goal_response_{false};
};

template<typename ActionT>
std::weak_ptr<Client<ActionT>> & last_client()
{
  static std::weak_ptr<Client<ActionT>> client;
  return client;
}

template<typename ActionT>
typename Client<ActionT>::SharedPtr create_client(rclcpp::Node *, const std::string &)
{
  auto client = std::make_shared<Client<ActionT>>();
  last_client<ActionT>() = client;
  return client;
}
}  // namespace rclcpp_action
