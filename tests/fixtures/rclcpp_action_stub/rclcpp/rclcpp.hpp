// ROS-free stand-in for the parts of rclcpp that the action server examples in
// references/communication.md and references/nodes-executors.md use. It exists
// so tests/test_action_reference_runtime.py can compile and run those examples
// without a ROS installation; behaviour that matters is modelled on rclcpp
// 28.1.24 (Jazzy), see rclcpp_action/rclcpp_action.hpp in this directory.
#pragma once

#include <atomic>
#include <cstdio>
#include <memory>
#include <stdexcept>
#include <string>

namespace rclcpp
{
namespace stub
{
inline std::atomic<bool> & ok_flag()
{
  static std::atomic<bool> flag{true};
  return flag;
}
}  // namespace stub

// rclcpp::ok(): false once the context is shut down. Tests flip it.
inline bool ok()
{
  return stub::ok_flag().load();
}

struct Logger
{
  std::string name;
};

class Node
{
public:
  using SharedPtr = std::shared_ptr<Node>;

  explicit Node(const std::string & name)
  : name_(name) {}

  virtual ~Node() = default;

  Logger get_logger() const
  {
    return Logger{name_};
  }

private:
  std::string name_;
};

namespace exceptions
{
// rclcpp throws RCLError when rcl rejects a goal state transition.
struct RCLError : std::runtime_error
{
  using std::runtime_error::runtime_error;
};
}  // namespace exceptions

namespace stub
{
template<typename ... Args>
void log(const char * level, const Logger & logger, const char * format, Args ... args)
{
  char text[512];
  std::snprintf(text, sizeof(text), format, args ...);
  std::fprintf(stderr, "[%s] [%s]: %s\n", level, logger.name.c_str(), text);
}
}  // namespace stub
}  // namespace rclcpp

#define RCLCPP_ERROR(logger, ...) ::rclcpp::stub::log("ERROR", (logger), __VA_ARGS__)
#define RCLCPP_WARN(logger, ...) ::rclcpp::stub::log("WARN", (logger), __VA_ARGS__)
#define RCLCPP_INFO(logger, ...) ::rclcpp::stub::log("INFO", (logger), __VA_ARGS__)
#define RCLCPP_DEBUG(logger, ...) ::rclcpp::stub::log("DEBUG", (logger), __VA_ARGS__)
