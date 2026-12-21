// Signatures transplanted from ros2_control hardware_component_interface.hpp
// (SystemInterface derives from it): 4.50.0 (HWI_STUB_ROS2_CONTROL=4) and
// 6.14.0 (=6).
// - joint_state_interfaces_ / joint_command_interfaces_ are std::unordered_map
//   (4.50.0 L620-621, 6.14.0 L564-565).
// - on_init(const HardwareInfo &) is [[deprecated]] in 4.50.0 (L143-144) and
//   absent in 6.14.0; on_init(const HardwareComponentInterfaceParams &) exists in
//   both (4.50.0 L156-157, 6.14.0 L132-133). In 4.50.0 the params overload
//   forwards to the deprecated one (hardware_component_interface.cpp L179-186).
// - Handle accessors: 4.50.0 L365-561, 6.14.0 L309-508.
// Interfaces are created at on_init in URDF order; set
// hwi_stub::reverse_insertion() to insert them in reverse order instead.
#pragma once

#include <algorithm>
#include <memory>
#include <stdexcept>
#include <string>
#include <tuple>
#include <unordered_map>
#include <vector>

#include "hardware_interface/handle.hpp"
#include "hardware_interface/types/hardware_interface_type_values.hpp"
#include "hwi_stub/base.hpp"
#include "rclcpp_lifecycle/state.hpp"

namespace hwi_stub
{
inline bool & reverse_insertion()
{
  static bool reverse = false;
  return reverse;
}
}  // namespace hwi_stub

namespace hardware_interface
{
using CallbackReturn = rclcpp_lifecycle::node_interfaces::LifecycleNodeInterface::CallbackReturn;

enum class return_type : std::uint8_t { OK = 0, ERROR = 1, DEACTIVATE = 2 };

class SystemInterface
{
public:
  virtual ~SystemInterface() = default;

#if HWI_STUB_ROS2_CONTROL < 6
  [[deprecated("Use on_init(const HardwareComponentInterfaceParams & params) instead.")]]
  virtual CallbackReturn on_init(const HardwareInfo & hardware_info)
  {
    stub_parse(hardware_info);
    return CallbackReturn::SUCCESS;
  }

  virtual CallbackReturn on_init(const HardwareComponentInterfaceParams & params)
  {
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wdeprecated-declarations"
    return on_init(params.hardware_info);
#pragma GCC diagnostic pop
  }
#else
  virtual CallbackReturn on_init(const HardwareComponentInterfaceParams & params)
  {
    stub_parse(params.hardware_info);
    return CallbackReturn::SUCCESS;
  }
#endif

  virtual CallbackReturn on_configure(const rclcpp_lifecycle::State &) { return CallbackReturn::SUCCESS; }
  virtual CallbackReturn on_cleanup(const rclcpp_lifecycle::State &) { return CallbackReturn::SUCCESS; }
  virtual CallbackReturn on_shutdown(const rclcpp_lifecycle::State &) { return CallbackReturn::SUCCESS; }
  virtual CallbackReturn on_activate(const rclcpp_lifecycle::State &) { return CallbackReturn::SUCCESS; }
  virtual CallbackReturn on_deactivate(const rclcpp_lifecycle::State &) { return CallbackReturn::SUCCESS; }
  virtual CallbackReturn on_error(const rclcpp_lifecycle::State &) { return CallbackReturn::SUCCESS; }

  virtual return_type read(const rclcpp::Time & time, const rclcpp::Duration & period) = 0;
  virtual return_type write(const rclcpp::Time & time, const rclcpp::Duration & period) = 0;

  virtual bool has_state(const std::string & interface_name) const
  {
    return states_.find(interface_name) != states_.end();
  }

  virtual const StateInterface::SharedPtr & get_state_interface_handle(
    const std::string & interface_name) const
  {
    auto it = states_.find(interface_name);
    if (it == states_.end()) {
      throw std::runtime_error("no state interface " + interface_name);
    }
    return it->second;
  }

  template <typename T>
  bool set_state(const StateInterface::SharedPtr & interface_handle, const T & value, bool wait_until_set)
  {
    if (!interface_handle) {
      throw std::runtime_error("State interface handle is null");
    }
    return interface_handle->set_value(value, wait_until_set);
  }

  template <typename T>
  void set_state(const std::string & interface_name, const T & value)
  {
    std::ignore = set_state(get_state_interface_handle(interface_name), value, true);
  }

  template <typename T>
  bool get_state(const StateInterface::SharedPtr & interface_handle, T & state, bool wait_until_get) const
  {
    if (!interface_handle) {
      throw std::runtime_error("State interface handle is null");
    }
    return interface_handle->get_value(state, wait_until_get);
  }

  template <typename T = double>
  T get_state(const std::string & interface_name) const
  {
    T state;
    std::ignore = get_state<T>(get_state_interface_handle(interface_name), state, true);
    return state;
  }

  virtual bool has_command(const std::string & interface_name) const
  {
    return commands_.find(interface_name) != commands_.end();
  }

  virtual const CommandInterface::SharedPtr & get_command_interface_handle(
    const std::string & interface_name) const
  {
    auto it = commands_.find(interface_name);
    if (it == commands_.end()) {
      throw std::runtime_error("no command interface " + interface_name);
    }
    return it->second;
  }

  template <typename T>
  bool set_command(const CommandInterface::SharedPtr & interface_handle, const T & value, bool wait_until_set)
  {
    if (!interface_handle) {
      throw std::runtime_error("Command interface handle is null");
    }
    return interface_handle->set_value(value, wait_until_set);
  }

  template <typename T>
  void set_command(const std::string & interface_name, const T & value)
  {
    std::ignore = set_command(get_command_interface_handle(interface_name), value, true);
  }

  template <typename T>
  bool get_command(const CommandInterface::SharedPtr & interface_handle, T & command, bool wait_until_get) const
  {
    if (!interface_handle) {
      throw std::runtime_error("Command interface handle is null");
    }
    return interface_handle->get_value(command, wait_until_get);
  }

  template <typename T = double>
  T get_command(const std::string & interface_name) const
  {
    T command;
    std::ignore = get_command<T>(get_command_interface_handle(interface_name), command, true);
    return command;
  }

  virtual rclcpp::Logger get_logger() const { return rclcpp::Logger(); }
  virtual rclcpp::Clock::SharedPtr get_clock() const { return clock_; }

protected:
  HardwareInfo info_;
  std::unordered_map<std::string, InterfaceDescription> joint_state_interfaces_;
  std::unordered_map<std::string, InterfaceDescription> joint_command_interfaces_;
  std::unordered_map<std::string, InterfaceDescription> sensor_state_interfaces_;
  std::unordered_map<std::string, InterfaceDescription> gpio_command_interfaces_;

private:
  void stub_parse(const HardwareInfo & hardware_info)
  {
    info_ = hardware_info;
    std::vector<const ComponentInfo *> joints;
    for (const auto & joint : info_.joints) {
      joints.push_back(&joint);
    }
    if (hwi_stub::reverse_insertion()) {
      std::reverse(joints.begin(), joints.end());
    }
    for (const auto * joint : joints) {
      for (const auto & info : joint->state_interfaces) {
        InterfaceDescription description(joint->name, info);
        joint_state_interfaces_.insert({description.get_name(), description});
        states_[description.get_name()] = std::make_shared<StateInterface>(description);
      }
      for (const auto & info : joint->command_interfaces) {
        InterfaceDescription description(joint->name, info);
        joint_command_interfaces_.insert({description.get_name(), description});
        commands_[description.get_name()] = std::make_shared<CommandInterface>(description);
      }
    }
  }

  std::unordered_map<std::string, StateInterface::SharedPtr> states_;
  std::unordered_map<std::string, CommandInterface::SharedPtr> commands_;
  rclcpp::Clock::SharedPtr clock_ = std::make_shared<rclcpp::Clock>();
};
}  // namespace hardware_interface
