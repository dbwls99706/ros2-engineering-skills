// Minimal rclcpp stand-ins for compiling realtime.md snippets against the
// realtime_tools signature stubs. No middleware.
#pragma once

#include <memory>
#include <string>

namespace rclcpp
{
class Time
{
};

class QoS
{
public:
  explicit QoS(size_t depth) : depth_(depth) {}

private:
  size_t depth_;
};

template <typename MessageT>
class Publisher
{
public:
  using SharedPtr = std::shared_ptr<Publisher<MessageT>>;
  void publish(const MessageT &) {}
};

class Node
{
public:
  template <typename MessageT>
  typename Publisher<MessageT>::SharedPtr create_publisher(const std::string &, size_t)
  {
    return std::make_shared<Publisher<MessageT>>();
  }
};
}  // namespace rclcpp
