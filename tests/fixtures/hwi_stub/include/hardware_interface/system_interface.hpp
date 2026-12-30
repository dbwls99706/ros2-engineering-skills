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
// - export_unlisted_*_interface_descriptions() and on_export_*_interfaces():
//   4.50.0 L189-225 (hardware_component_interface.cpp L208-320), 6.14.0 L148-179;
//   the 4.50.0 export_*_interfaces() overrides are deprecated and left out here.
// - read() (4.50.0 L292) and write() (system_interface.hpp L69) are pure virtual.
// - =2 is Humble 2.54.4 (system_interface.hpp L84-222): on_init(const HardwareInfo &),
//   pure virtual export_*_interfaces(), no handle accessors, no get_logger().
// on_init() fills only the description maps, in URDF order; set
// hwi_stub::reverse_insertion() to insert them in reverse order instead. The handles exist
// after on_export_*_interfaces(), as in upstream: a lookup in on_init() throws.
// A name that occurs twice keeps the first interface, as in upstream.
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

#if HWI_STUB_ROS2_CONTROL < 4
class SystemInterface
{
public:
  virtual ~SystemInterface() = default;
  virtual CallbackReturn on_init(const HardwareInfo & hardware_info)
  {
    info_ = hardware_info;
    return CallbackReturn::SUCCESS;
  }
  virtual std::vector<StateInterface> export_state_interfaces() = 0;
  virtual std::vector<CommandInterface> export_command_interfaces() = 0;
  virtual CallbackReturn on_configure(const rclcpp_lifecycle::State &) { return CallbackReturn::SUCCESS; }
  virtual CallbackReturn on_cleanup(const rclcpp_lifecycle::State &) { return CallbackReturn::SUCCESS; }
  virtual CallbackReturn on_shutdown(const rclcpp_lifecycle::State &) { return CallbackReturn::SUCCESS; }
  virtual CallbackReturn on_activate(const rclcpp_lifecycle::State &) { return CallbackReturn::SUCCESS; }
  virtual CallbackReturn on_deactivate(const rclcpp_lifecycle::State &) { return CallbackReturn::SUCCESS; }
  virtual CallbackReturn on_error(const rclcpp_lifecycle::State &) { return CallbackReturn::SUCCESS; }
  virtual return_type read(const rclcpp::Time & time, const rclcpp::Duration & period) = 0;
  virtual return_type write(const rclcpp::Time & time, const rclcpp::Duration & period) = 0;

protected:
  HardwareInfo info_;
};
#else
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

  virtual std::vector<InterfaceDescription> export_unlisted_state_interface_descriptions() { return {}; }
  virtual std::vector<InterfaceDescription> export_unlisted_command_interface_descriptions() { return {}; }
  virtual std::vector<StateInterface::ConstSharedPtr> on_export_state_interfaces()
  {
    for (const auto & description : export_unlisted_state_interface_descriptions()) {
      states_.insert({description.get_name(), std::make_shared<StateInterface>(description)});
    }
    for (const auto * listed : {&joint_state_interfaces_, &sensor_state_interfaces_, &gpio_state_interfaces_}) {
      for (const auto & item : *listed) {
        states_.insert({item.first, std::make_shared<StateInterface>(item.second)});
      }
    }
    std::vector<StateInterface::ConstSharedPtr> exported;
    for (const auto & item : states_) {
      exported.push_back(item.second);
    }
    return exported;
  }
  virtual std::vector<CommandInterface::SharedPtr> on_export_command_interfaces()
  {
    for (const auto & description : export_unlisted_command_interface_descriptions()) {
      commands_.insert({description.get_name(), std::make_shared<CommandInterface>(description)});
    }
    for (const auto * listed : {&joint_command_interfaces_, &gpio_command_interfaces_}) {
      for (const auto & item : *listed) {
        commands_.insert({item.first, std::make_shared<CommandInterface>(item.second)});
      }
    }
    std::vector<CommandInterface::SharedPtr> exported;
    for (const auto & item : commands_) {
      exported.push_back(item.second);
    }
    return exported;
  }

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
  std::unordered_map<std::string, InterfaceDescription> gpio_state_interfaces_;
  std::unordered_map<std::string, InterfaceDescription> gpio_command_interfaces_;

private:
  void stub_parse(const HardwareInfo & hardware_info)
  {
    info_ = hardware_info;
    stub_create(info_.joints, joint_state_interfaces_, joint_command_interfaces_);
    stub_create(info_.sensors, sensor_state_interfaces_, unused_);
    stub_create(info_.gpios, gpio_state_interfaces_, gpio_command_interfaces_);
  }

  using Descriptions = std::unordered_map<std::string, InterfaceDescription>;
  void stub_create(std::vector<ComponentInfo> components, Descriptions & states, Descriptions & commands)
  {
    if (hwi_stub::reverse_insertion()) {
      std::reverse(components.begin(), components.end());
    }
    for (const auto & component : components) {
      for (const auto & info : component.state_interfaces) {
        InterfaceDescription description(component.name, info);
        states.insert({description.get_name(), description});
      }
      for (const auto & info : component.command_interfaces) {
        InterfaceDescription description(component.name, info);
        commands.insert({description.get_name(), description});
      }
    }
  }

  Descriptions unused_;
  std::unordered_map<std::string, StateInterface::SharedPtr> states_;
  std::unordered_map<std::string, CommandInterface::SharedPtr> commands_;
  rclcpp::Clock::SharedPtr clock_ = std::make_shared<rclcpp::Clock>();
};
#endif
}  // namespace hardware_interface
