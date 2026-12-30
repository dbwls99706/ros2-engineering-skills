// Test double: a context, a timer and an executor that runs it, nothing of ROS.
#pragma once

#include <chrono>
#include <functional>
#include <memory>

#define RCLCPP_ERROR(...) static_cast<void>(0)

namespace rclcpp
{
struct InitOptions {};
enum class SignalHandlerOptions { All, SigInt, SigTerm, None };
struct Logger {};

inline bool context_valid = false;
inline bool own_signal_handler = true;
inline void init(
  int, char **, const InitOptions & = {}, SignalHandlerOptions options = SignalHandlerOptions::All)
{
  context_valid = true;
  own_signal_handler = options != SignalHandlerOptions::None;
}
inline bool ok() { return context_valid; }
inline bool shutdown() { return !(context_valid = false); }

struct TimerBase
{
  using SharedPtr = std::shared_ptr<TimerBase>;
  std::function<void()> callback;
};

struct NodeBase
{
  TimerBase::SharedPtr timer;
};

inline std::function<void(int)> on_spin;  // the test's script: called with the number of the spin

namespace executors
{
struct SingleThreadedExecutor
{
  std::shared_ptr<NodeBase> node;
  int spins = 0;
  void add_node(std::shared_ptr<NodeBase> added) { node = added; }
  void spin_once(std::chrono::nanoseconds)
  {
    if (node->timer) {node->timer->callback();}
    if (on_spin) {on_spin(++spins);}
  }
};
}  // namespace executors
}  // namespace rclcpp
