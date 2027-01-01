// Stand-in for the parts of rclcpp, pluginlib and ros2_control that the generated hardware
// package uses, so that the whole package can be compiled and run without ROS. With the two API
// macros it has the interface of ros2_control 4 and newer, without them that of Humble.
// The real libraries are used by tests/hardware_consumer in the ROS jobs.
#pragma once

#include <cmath>
#include <cstddef>
#include <cstdio>
#include <cstdlib>
#include <limits>
#include <map>
#include <memory>
#include <stdexcept>
#include <string>
#include <unordered_map>
#include <utility>
#include <vector>

class Rig;  // main.cpp

inline int warnings = 0;
#define RCLCPP_INFO(logger, ...) (static_cast<void>(logger), std::snprintf(nullptr, 0, __VA_ARGS__))
#define RCLCPP_WARN(logger, ...) (++warnings, RCLCPP_INFO(logger, __VA_ARGS__))
#define RCLCPP_ERROR(logger, ...) RCLCPP_WARN(logger, __VA_ARGS__)
#define RCLCPP_SHARED_PTR_DEFINITIONS(...)
#define PLUGINLIB_EXPORT_CLASS(Class, Base) static_assert(std::is_base_of<Base, Class>::value, "");

namespace rclcpp
{
struct Time {};
struct Duration {};
inline int get_logger(const char *) {return 0;}
}  // namespace rclcpp

namespace rclcpp_lifecycle
{
struct State {};
}  // namespace rclcpp_lifecycle

namespace hardware_interface
{

constexpr char HW_IF_POSITION[] = "position";
constexpr char HW_IF_VELOCITY[] = "velocity";
enum class return_type { OK, ERROR };
enum class CallbackReturn { SUCCESS, FAILURE, ERROR };

struct InterfaceInfo
{
  std::string name, initial_value;
};
struct ComponentInfo
{
  std::string name;
  std::vector<InterfaceInfo> command_interfaces, state_interfaces;
};
struct HardwareInfo
{
  std::vector<ComponentInfo> joints;
};
struct HardwareComponentInterfaceParams
{
  HardwareInfo hardware_info;
};

// Throws like lexical_casts.cpp. That of Humble does not check for inf and nan, so they pass here.
inline double stod(const std::string & text)
{
  char * end = nullptr;
  const double result = std::strtod(text.c_str(), &end);
  if (text.empty() || *end != '\0') {
    throw std::invalid_argument("Failed converting string to real number");
  }
  return result;
}

#ifdef HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES
struct Handle
{
  double value = std::numeric_limits<double>::quiet_NaN();
};
#else
struct Handle
{
  Handle(const std::string & joint, const std::string & interface, double * memory)
  : name(joint + "/" + interface), value(*memory) {}
  std::string name;
  double & value;
};
#endif
struct StateInterface : Handle
{
  using Handle::Handle;
  using SharedPtr = std::shared_ptr<StateInterface>;
};
struct CommandInterface : Handle
{
  using Handle::Handle;
  using SharedPtr = std::shared_ptr<CommandInterface>;
};

class SystemInterface
{
public:
#ifdef HARDWARE_INTERFACE_HAS_PARAMS_API
  using InitArg = HardwareComponentInterfaceParams;
  static const HardwareInfo & info(const InitArg & arg) {return arg.hardware_info;}
#else
  using InitArg = HardwareInfo;
  static const HardwareInfo & info(const InitArg & arg) {return arg;}
#endif
  virtual ~SystemInterface() = default;
  virtual CallbackReturn on_init(const InitArg & arg)
  {
    info_ = info(arg);
    return CallbackReturn::SUCCESS;
  }
  virtual CallbackReturn on_configure(const rclcpp_lifecycle::State &) = 0;
  virtual CallbackReturn on_activate(const rclcpp_lifecycle::State &) = 0;
  virtual CallbackReturn on_deactivate(const rclcpp_lifecycle::State &) = 0;
  virtual CallbackReturn on_cleanup(const rclcpp_lifecycle::State &) = 0;
  virtual CallbackReturn on_error(const rclcpp_lifecycle::State &) {return CallbackReturn::ERROR;}
  virtual return_type read(const rclcpp::Time &, const rclcpp::Duration &) = 0;
  virtual return_type write(const rclcpp::Time &, const rclcpp::Duration &) = 0;

#ifdef HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES
  std::map<std::string, StateInterface::SharedPtr> states_;
  std::map<std::string, CommandInterface::SharedPtr> commands_;
#else
  virtual std::vector<StateInterface> export_state_interfaces() = 0;
  virtual std::vector<CommandInterface> export_command_interfaces() = 0;
#endif

protected:
  HardwareInfo info_;
#ifdef HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES
  std::unordered_map<std::string, int> joint_state_interfaces_, joint_command_interfaces_;
  const StateInterface::SharedPtr & get_state_interface_handle(const std::string & name)
  {
    return states_.at(name);
  }
  const CommandInterface::SharedPtr & get_command_interface_handle(const std::string & name)
  {
    return commands_.at(name);
  }
  bool set_state(const StateInterface::SharedPtr & handle, double value, bool)
  {
    handle->value = value;
    return true;
  }
  bool set_command(const CommandInterface::SharedPtr & handle, double value, bool)
  {
    handle->value = value;
    return true;
  }
  bool get_command(const CommandInterface::SharedPtr & handle, double & value, bool) const
  {
    value = handle->value;
    return true;
  }
  friend class ::Rig;
#endif
};

}  // namespace hardware_interface
