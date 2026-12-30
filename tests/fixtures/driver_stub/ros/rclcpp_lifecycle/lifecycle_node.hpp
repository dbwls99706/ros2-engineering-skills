// Test double: the transitions of rcl_lifecycle/src/default_state_machine.c (the same in rcl
// 5.3.14, 9.2.12, 10.1.5, 10.4.7 and 10.6.3) and the order in which rclcpp_lifecycle calls the
// callbacks. As there, a transition with an invalid context ends before its callback.
#pragma once

#include <cstdint>
#include <memory>
#include <string>
#include "lifecycle_msgs/msg/state.hpp"
#include "rclcpp/rclcpp.hpp"

namespace rclcpp_lifecycle
{
class State
{
public:
  explicit State(uint8_t id = 1) : id_(id) {}
  uint8_t id() const { return id_; }

private:
  uint8_t id_;
};

namespace node_interfaces
{
struct LifecycleNodeInterface
{
  enum class CallbackReturn : uint8_t { SUCCESS = 97, FAILURE = 98, ERROR = 99 };
};
}  // namespace node_interfaces

class LifecycleNode : public node_interfaces::LifecycleNodeInterface
{
public:
  static inline LifecycleNode * latest = nullptr;  // for the test: the node that main() made
  explicit LifecycleNode(const std::string &) { latest = this; }
  virtual ~LifecycleNode() = default;
  virtual CallbackReturn on_configure(const State &) { return CallbackReturn::SUCCESS; }
  virtual CallbackReturn on_activate(const State &) { return CallbackReturn::SUCCESS; }
  virtual CallbackReturn on_deactivate(const State &) { return CallbackReturn::SUCCESS; }
  virtual CallbackReturn on_cleanup(const State &) { return CallbackReturn::SUCCESS; }
  virtual CallbackReturn on_shutdown(const State &) { return CallbackReturn::SUCCESS; }
  virtual CallbackReturn on_error(const State &) { return CallbackReturn::FAILURE; }

  const State & get_current_state() const { return state_; }
  const State & configure() { return change(1, 2, &LifecycleNode::on_configure); }
  const State & cleanup() { return change(2, 1, &LifecycleNode::on_cleanup); }
  const State & activate() { return change(2, 3, &LifecycleNode::on_activate); }
  const State & deactivate() { return change(3, 2, &LifecycleNode::on_deactivate); }
  const State & shutdown()
  {
    CallbackReturn result;
    return shutdown(result);
  }
  const State & shutdown(CallbackReturn & result)
  {
    return state_.id() == 4 ? state_ : change(state_.id(), 4, &LifecycleNode::on_shutdown, &result);
  }

  rclcpp::Logger get_logger() const { return {}; }
  std::shared_ptr<rclcpp::NodeBase> get_node_base_interface() { return base_; }
  template<typename Period, typename Callback>
  rclcpp::TimerBase::SharedPtr create_wall_timer(Period, Callback callback)
  {
    base_->timer = std::make_shared<rclcpp::TimerBase>(rclcpp::TimerBase{callback});
    return base_->timer;
  }

private:
  using Callback = CallbackReturn (LifecycleNode::*)(const State &);
  const State & change(uint8_t from, uint8_t to, Callback callback, CallbackReturn * out = nullptr)
  {
    if (state_.id() != from) {return state_;}
    if (!rclcpp::ok()) {
      state_ = State(0);  // a transition state that nothing ends
      return state_;
    }
    const CallbackReturn result = (this->*callback)(State(from));
    if (out) {*out = result;}
    if (result == CallbackReturn::ERROR) {
      state_ = State(on_error(State(from)) == CallbackReturn::SUCCESS ? 1 : 4);
    } else if (result == CallbackReturn::SUCCESS || to == 4) {
      state_ = State(to);
    }
    return state_;
  }

  State state_;
  std::shared_ptr<rclcpp::NodeBase> base_ = std::make_shared<rclcpp::NodeBase>();
};
}  // namespace rclcpp_lifecycle
