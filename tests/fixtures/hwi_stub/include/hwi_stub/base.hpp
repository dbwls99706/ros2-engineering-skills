// Minimal stand-ins for the rclcpp / rclcpp_lifecycle types that the
// ros2_control reference examples use. Only signatures are modelled; there is
// no middleware. Select the ros2_control API generation with
// -DHWI_STUB_ROS2_CONTROL=2 (2.54.4, Humble; hardware components only), =4
// (4.50.0, Jazzy) or =6 (6.14.0, Lyrical/Rolling). Sources: docs/sources.json entries ros2-control-hci-*.
#pragma once

#include <cstdarg>
#include <cstdint>
#include <cstdio>
#include <memory>
#include <string>
#include <vector>

#ifndef HWI_STUB_ROS2_CONTROL
#error "define HWI_STUB_ROS2_CONTROL=2 (ros2_control 2.54.4), 4 (4.50.0) or 6 (6.14.0)"
#endif

namespace hwi_stub
{
inline std::vector<std::string> & log_lines()
{
  static std::vector<std::string> lines;
  return lines;
}

__attribute__((format(printf, 2, 3))) inline void log_message(const char * level, const char * fmt, ...)
{
  char buffer[512];
  va_list args;
  va_start(args, fmt);
  std::vsnprintf(buffer, sizeof(buffer), fmt, args);
  va_end(args);
  log_lines().push_back(std::string(level) + ": " + buffer);
}
}  // namespace hwi_stub

#define HWI_STUB_LOG(level, logger, ...) \
  do { (void)(logger); ::hwi_stub::log_message(level, __VA_ARGS__); } while (0)
#define RCLCPP_DEBUG(logger, ...) HWI_STUB_LOG("DEBUG", logger, __VA_ARGS__)
#define RCLCPP_INFO(logger, ...) HWI_STUB_LOG("INFO", logger, __VA_ARGS__)
#define RCLCPP_WARN(logger, ...) HWI_STUB_LOG("WARN", logger, __VA_ARGS__)
#define RCLCPP_ERROR(logger, ...) HWI_STUB_LOG("ERROR", logger, __VA_ARGS__)
#define RCLCPP_FATAL(logger, ...) HWI_STUB_LOG("FATAL", logger, __VA_ARGS__)
#define HWI_STUB_LOG_THROTTLE(level, logger, clock, ms, ...) \
  do { (void)(clock); (void)(ms); HWI_STUB_LOG(level, logger, __VA_ARGS__); } while (0)
#define RCLCPP_INFO_THROTTLE(logger, clock, ms, ...) \
  HWI_STUB_LOG_THROTTLE("INFO", logger, clock, ms, __VA_ARGS__)
#define RCLCPP_WARN_THROTTLE(logger, clock, ms, ...) \
  HWI_STUB_LOG_THROTTLE("WARN", logger, clock, ms, __VA_ARGS__)
#define RCLCPP_ERROR_THROTTLE(logger, clock, ms, ...) \
  HWI_STUB_LOG_THROTTLE("ERROR", logger, clock, ms, __VA_ARGS__)

namespace rclcpp
{
struct Logger
{
};
inline Logger get_logger(const std::string &) { return Logger(); }

class Clock
{
public:
  using SharedPtr = std::shared_ptr<Clock>;
};

class Duration
{
public:
  explicit Duration(int64_t nanoseconds = 0) : ns_(nanoseconds) {}
  static Duration from_seconds(double seconds) { return Duration(static_cast<int64_t>(seconds * 1e9)); }
  double seconds() const { return static_cast<double>(ns_) * 1e-9; }
  int64_t nanoseconds() const { return ns_; }

private:
  int64_t ns_;
};

class Time
{
public:
  Time() = default;
};
}  // namespace rclcpp

namespace lifecycle_msgs
{
namespace msg
{
struct State
{
  static constexpr uint8_t PRIMARY_STATE_UNKNOWN = 0;
  static constexpr uint8_t PRIMARY_STATE_UNCONFIGURED = 1;
  static constexpr uint8_t PRIMARY_STATE_INACTIVE = 2;
  static constexpr uint8_t PRIMARY_STATE_ACTIVE = 3;
  static constexpr uint8_t PRIMARY_STATE_FINALIZED = 4;
};
}  // namespace msg
}  // namespace lifecycle_msgs

namespace rclcpp_lifecycle
{
class State
{
public:
  State(uint8_t id = 0, const std::string & label = "unknown") : id_(id), label_(label) {}
  uint8_t id() const { return id_; }
  const std::string & label() const { return label_; }

private:
  uint8_t id_;
  std::string label_;
};

namespace node_interfaces
{
class LifecycleNodeInterface
{
public:
  enum class CallbackReturn : uint8_t { SUCCESS = 97, FAILURE = 98, ERROR = 99 };
};
}  // namespace node_interfaces
}  // namespace rclcpp_lifecycle
