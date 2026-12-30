// Signatures transplanted from ros2_control controller_interface 4.50.0
// (HWI_STUB_ROS2_CONTROL=4) and 6.14.0 (=6):
// - controller_interface_base.hpp: on_init() = 0 (4.50.0 L196, 6.14.0 L199),
//   auto_declare (4.50.0 L294, 6.14.0 L297; [[deprecated]] in 6.15.0 L317), command_interfaces_ / state_interfaces_
//   (4.50.0 L408/L423, 6.14.0 L411/L426).
// - chainable_controller_interface.hpp: on_export_reference_interfaces() is
//   [[deprecated]] in 4.50.0 (L101-104) and absent in 6.14.0;
//   on_export_reference_interfaces_list() is virtual in 4.50.0 (L116-117) and
//   pure virtual in 6.14.0 (L87-88); ordered_exported_reference_interfaces_
//   (4.50.0 L181, 6.14.0 L147).
// - loaned_*_interface.hpp: get_optional<T>(max_tries) and [[nodiscard]]
//   set_value(value, max_tries); get_value() deprecated in 4.50.0, absent in 6.14.0.
// - The node declares every parameter that is set from outside (controller_interface_base.hpp,
//   automatically_declare_parameters_from_overrides), and rclcpp throws when a parameter is
//   declared twice.
// stub_* members are test hooks, not upstream API.
#pragma once

#include <cstdint>
#include <map>
#include <memory>
#include <optional>
#include <stdexcept>
#include <string>
#include <vector>

#include "hardware_interface/handle.hpp"
#include "hwi_stub/base.hpp"

namespace rclcpp
{
class Parameter
{
public:
  explicit Parameter(const std::vector<std::string> & value) : value_(value) {}
  std::vector<std::string> as_string_array() const { return value_; }

private:
  std::vector<std::string> value_;
};
}  // namespace rclcpp

namespace rclcpp_lifecycle
{
class LifecycleNode
{
public:
  explicit LifecycleNode(const std::string & name) : name_(name) {}
  const char * get_name() const { return name_.c_str(); }
  rclcpp::Logger get_logger() const { return rclcpp::Logger(); }
  rclcpp::Clock::SharedPtr get_clock() const { return clock_; }

  bool has_parameter(const std::string & name) const { return parameters_.count(name) != 0; }
  std::vector<std::string> declare_parameter(
    const std::string & name, const std::vector<std::string> & default_value)
  {
    if (!parameters_.emplace(name, default_value).second) {
      throw std::runtime_error("parameter '" + name + "' has already been declared");
    }
    return default_value;
  }
  rclcpp::Parameter get_parameter(const std::string & name) const
  {
    return rclcpp::Parameter(parameters_.at(name));
  }

private:
  std::map<std::string, std::vector<std::string>> parameters_;
  std::string name_;
  rclcpp::Clock::SharedPtr clock_ = std::make_shared<rclcpp::Clock>();
};
}  // namespace rclcpp_lifecycle

namespace hardware_interface
{
class LoanedStateInterface
{
public:
  explicit LoanedStateInterface(StateInterface::SharedPtr state_interface)
  : state_interface_(std::move(state_interface))
  {
  }
  const std::string & get_name() const { return state_interface_->get_name(); }
#if HWI_STUB_ROS2_CONTROL < 6
  [[deprecated("Use std::optional<T> get_optional() instead to retrieve the value.")]]
  double get_value() const
  {
    return get_optional().value_or(std::numeric_limits<double>::quiet_NaN());
  }
#endif
  template <typename T = double>
  [[nodiscard]] std::optional<T> get_optional(unsigned int max_tries = 10) const
  {
    (void)max_tries;
    return state_interface_->get_optional<T>();
  }
  void stub_set(double value) { (void)state_interface_->set_value(value, true); }

private:
  StateInterface::SharedPtr state_interface_;
};

class LoanedCommandInterface
{
public:
  explicit LoanedCommandInterface(CommandInterface::SharedPtr command_interface)
  : command_interface_(std::move(command_interface))
  {
  }
  const std::string & get_name() const { return command_interface_->get_name(); }
  template <typename T>
  [[nodiscard]] bool set_value(const T & value, unsigned int max_tries = 10)
  {
    (void)max_tries;
    ++writes_;
    return command_interface_->set_value(value);
  }
#if HWI_STUB_ROS2_CONTROL < 6
  [[deprecated("Use std::optional<T> get_optional() instead to retrieve the value.")]]
  double get_value() const
  {
    return get_optional().value_or(std::numeric_limits<double>::quiet_NaN());
  }
#endif
  template <typename T = double>
  [[nodiscard]] std::optional<T> get_optional(unsigned int max_tries = 10) const
  {
    (void)max_tries;
    return command_interface_->get_optional<T>();
  }
  int stub_writes() const { return writes_; }

private:
  CommandInterface::SharedPtr command_interface_;
  int writes_ = 0;
};
}  // namespace hardware_interface

namespace controller_interface
{
using CallbackReturn = rclcpp_lifecycle::node_interfaces::LifecycleNodeInterface::CallbackReturn;

enum class return_type : std::uint8_t { OK = 0, ERROR = 1 };

enum class interface_configuration_type : std::uint8_t { ALL = 0, INDIVIDUAL = 1, NONE = 2 };

struct InterfaceConfiguration
{
  interface_configuration_type type;
  std::vector<std::string> names = {};
};

class ControllerInterfaceBase
{
public:
  virtual ~ControllerInterfaceBase() = default;
  virtual CallbackReturn on_init() = 0;
  virtual InterfaceConfiguration command_interface_configuration() const = 0;
  virtual InterfaceConfiguration state_interface_configuration() const = 0;

  std::shared_ptr<rclcpp_lifecycle::LifecycleNode> get_node() { return node_; }
  std::shared_ptr<const rclcpp_lifecycle::LifecycleNode> get_node() const { return node_; }

  template <typename ParameterT>
#if HWI_STUB_ROS2_CONTROL >= 6
  [[deprecated("Declare parameters with generate_parameter_library or get_node()->declare_parameter() instead.")]]
#endif
  auto auto_declare(const std::string & name, const ParameterT & default_value)
  {
    return node_->has_parameter(name) ? ParameterT(node_->get_parameter(name).as_string_array())
                                      : ParameterT(node_->declare_parameter(name, default_value));
  }

  void stub_set_parameter(const std::string & name, const std::vector<std::string> & value)
  {
    node_->declare_parameter(name, value);
  }

  // Loans one state and one command interface per configured name, in order.
  void stub_loan_interfaces()
  {
    for (const auto & name : state_interface_configuration().names) {
      const auto slash = name.rfind('/');
      stub_states_.push_back(std::make_shared<hardware_interface::StateInterface>(
        name.substr(0, slash), name.substr(slash + 1)));
      state_interfaces_.emplace_back(stub_states_.back());
    }
    for (const auto & name : command_interface_configuration().names) {
      const auto slash = name.rfind('/');
      stub_commands_.push_back(std::make_shared<hardware_interface::CommandInterface>(
        name.substr(0, slash), name.substr(slash + 1)));
      command_interfaces_.emplace_back(stub_commands_.back());
    }
  }
  hardware_interface::LoanedStateInterface & stub_state(size_t i) { return state_interfaces_.at(i); }
  int stub_command_writes() const
  {
    int writes = 0;
    for (const auto & command : command_interfaces_) {
      writes += command.stub_writes();
    }
    return writes;
  }
  double stub_command(size_t i) const { return stub_commands_.at(i)->stub_raw(); }

protected:
  std::vector<hardware_interface::LoanedCommandInterface> command_interfaces_;
  std::vector<hardware_interface::LoanedStateInterface> state_interfaces_;

private:
  std::shared_ptr<rclcpp_lifecycle::LifecycleNode> node_ =
    std::make_shared<rclcpp_lifecycle::LifecycleNode>("velocity_pid");
  std::vector<hardware_interface::StateInterface::SharedPtr> stub_states_;
  std::vector<hardware_interface::CommandInterface::SharedPtr> stub_commands_;
};

class ChainableControllerInterface : public ControllerInterfaceBase
{
public:
#if HWI_STUB_ROS2_CONTROL < 6
  [[deprecated(
    "Replaced by std::vector<hardware_interface::CommandInterface::SharedPtr> "
    "on_export_reference_interfaces_list() method.")]]
  virtual std::vector<hardware_interface::CommandInterface> on_export_reference_interfaces()
  {
    return {};
  }
  virtual std::vector<hardware_interface::CommandInterface::SharedPtr> on_export_reference_interfaces_list()
  {
    return {};
  }
#else
  virtual std::vector<hardware_interface::CommandInterface::SharedPtr>
  on_export_reference_interfaces_list() = 0;
#endif

  virtual return_type update_reference_from_subscribers(
    const rclcpp::Time & time, const rclcpp::Duration & period) = 0;
  virtual return_type update_and_write_commands(
    const rclcpp::Time & time, const rclcpp::Duration & period) = 0;

  void stub_export_references() { ordered_exported_reference_interfaces_ = on_export_reference_interfaces_list(); }
  void stub_set_reference(size_t i, double value)
  {
    (void)ordered_exported_reference_interfaces_.at(i)->set_value(value, true);
  }

protected:
  std::vector<hardware_interface::CommandInterface::SharedPtr> ordered_exported_reference_interfaces_;
};
}  // namespace controller_interface
