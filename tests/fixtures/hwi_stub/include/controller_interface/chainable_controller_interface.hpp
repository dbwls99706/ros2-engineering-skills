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
// - Lifecycle: update() asks update_reference_from_subscribers() only outside chained mode
//   (chainable_controller_interface.cpp 4.50.0 L33-51, same in 6.14.0); set_chained_mode() is
//   refused while active (4.50.0 L299-323, 6.14.0 L181-205). The stub_configure/activate/
//   deactivate hooks follow controller_manager.cpp 4.50.0: export after configure (L1709-1748),
//   release and leave chained mode after deactivate (L2570-2580). Command and reference
//   values survive all of that.
// - Parameters: an override (YAML file) is not a declaration. controller_interface_base.hpp
//   enables automatically_declare_parameters_from_overrides only for rclcpp older than 21
//   (4.50.0 L277-282, 6.14.0 L280-285); the supported distributions have 28 and later.
//   declare_parameter() returns the override when there is one and throws for a declared
//   name (rclcpp 28.1.21 node_parameters.cpp L452-455, L519-522).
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
namespace exceptions
{
class ParameterAlreadyDeclaredException : public std::runtime_error
{
  using std::runtime_error::runtime_error;
};
class ParameterNotDeclaredException : public std::runtime_error
{
  using std::runtime_error::runtime_error;
};
}  // namespace exceptions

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
    if (has_parameter(name)) {
      throw rclcpp::exceptions::ParameterAlreadyDeclaredException(
        "parameter '" + name + "' has already been declared");
    }
    const auto override_value = overrides_.find(name);
    return parameters_[name] = override_value == overrides_.end() ? default_value : override_value->second;
  }
  rclcpp::Parameter get_parameter(const std::string & name) const
  {
    if (!has_parameter(name)) {
      throw rclcpp::exceptions::ParameterNotDeclaredException(name);
    }
    return rclcpp::Parameter(parameters_.at(name));
  }

  void stub_set_override(const std::string & name, const std::vector<std::string> & value)
  {
    overrides_[name] = value;
  }
  void stub_set_declared(const std::string & name, const std::vector<std::string> & value)
  {
    parameters_[name] = value;
  }

private:
  std::map<std::string, std::vector<std::string>> overrides_;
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
  explicit LoanedCommandInterface(
    CommandInterface::SharedPtr command_interface, std::shared_ptr<int> stub_writes = std::make_shared<int>(0))
  : command_interface_(std::move(command_interface)), writes_(std::move(stub_writes))
  {
  }
  const std::string & get_name() const { return command_interface_->get_name(); }
  template <typename T>
  [[nodiscard]] bool set_value(const T & value, unsigned int max_tries = 10)
  {
    (void)max_tries;
    ++*writes_;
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

private:
  CommandInterface::SharedPtr command_interface_;
  std::shared_ptr<int> writes_;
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
  // From rclcpp_lifecycle's LifecycleNodeInterface; each returns SUCCESS by default.
  virtual CallbackReturn on_configure(const rclcpp_lifecycle::State &) { return CallbackReturn::SUCCESS; }
  virtual CallbackReturn on_activate(const rclcpp_lifecycle::State &) { return CallbackReturn::SUCCESS; }
  virtual CallbackReturn on_deactivate(const rclcpp_lifecycle::State &) { return CallbackReturn::SUCCESS; }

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

  void stub_name(const std::string & name) { node_ = std::make_shared<rclcpp_lifecycle::LifecycleNode>(name); }
  // The hardware side of the interfaces: one per configured name, in order.
  hardware_interface::StateInterface & stub_state(size_t i) { return *stub_states_.at(i); }
  hardware_interface::CommandInterface & stub_command(size_t i) { return *stub_commands_.at(i); }
  int stub_writes(size_t i) const { return *stub_writes_.at(i); }
  size_t stub_commands() const { return stub_commands_.size(); }

protected:
  std::vector<hardware_interface::LoanedCommandInterface> command_interfaces_;
  std::vector<hardware_interface::LoanedStateInterface> state_interfaces_;

  template <typename InterfaceT>
  static std::shared_ptr<InterfaceT> stub_interface(const std::string & name)
  {
    const auto slash = name.rfind('/');
    return std::make_shared<InterfaceT>(name.substr(0, slash), name.substr(slash + 1));
  }
  void stub_create_hardware()
  {
    stub_states_.clear();
    stub_commands_.clear();
    stub_writes_.clear();
    for (const auto & name : state_interface_configuration().names) {
      stub_states_.push_back(stub_interface<hardware_interface::StateInterface>(name));
    }
    for (const auto & name : command_interface_configuration().names) {
      stub_commands_.push_back(stub_interface<hardware_interface::CommandInterface>(name));
      stub_writes_.push_back(std::make_shared<int>(0));
    }
  }
  void stub_loan_interfaces()
  {
    for (const auto & state : stub_states_) {
      state_interfaces_.emplace_back(state);
    }
    for (size_t i = 0; i < stub_commands_.size(); ++i) {
      command_interfaces_.emplace_back(stub_commands_[i], stub_writes_[i]);
    }
  }
  void stub_release_interfaces()
  {
    state_interfaces_.clear();
    command_interfaces_.clear();
  }

private:
  std::shared_ptr<rclcpp_lifecycle::LifecycleNode> node_ =
    std::make_shared<rclcpp_lifecycle::LifecycleNode>("stub_controller");
  std::vector<hardware_interface::StateInterface::SharedPtr> stub_states_;
  std::vector<hardware_interface::CommandInterface::SharedPtr> stub_commands_;
  std::vector<std::shared_ptr<int>> stub_writes_;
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

  bool is_in_chained_mode() const { return in_chained_mode_; }
  bool set_chained_mode(bool chained_mode)
  {
    if (stub_active_ || !on_set_chained_mode(chained_mode)) {
      return false;
    }
    in_chained_mode_ = chained_mode;
    return true;
  }
  return_type update(const rclcpp::Time & time, const rclcpp::Duration & period)
  {
    if (!is_in_chained_mode()) {
      const auto result = update_reference_from_subscribers(time, period);
      if (result != return_type::OK) {
        return result;
      }
    }
    return update_and_write_commands(time, period);
  }

  // 1: configured, 0: refused by the controller, -1: refused because it exports nothing.
  int stub_configure()
  {
    if (on_configure(rclcpp_lifecycle::State()) != CallbackReturn::SUCCESS) {
      return 0;
    }
    ordered_exported_reference_interfaces_ = on_export_reference_interfaces_list();
    stub_create_hardware();
    return !ordered_exported_reference_interfaces_.empty() && set_chained_mode(false) ? 1 : -1;
  }
  bool stub_activate()
  {
    stub_loan_interfaces();
    stub_active_ = on_activate(rclcpp_lifecycle::State()) == CallbackReturn::SUCCESS;
    if (!stub_active_) {
      stub_release_interfaces();
    }
    return stub_active_;
  }
  bool stub_deactivate()
  {
    const bool done = on_deactivate(rclcpp_lifecycle::State()) == CallbackReturn::SUCCESS;
    stub_active_ = false;
    stub_release_interfaces();
    return set_chained_mode(false) && done;
  }
  const std::vector<hardware_interface::CommandInterface::SharedPtr> & stub_references() const
  {
    return ordered_exported_reference_interfaces_;
  }

protected:
  virtual bool on_set_chained_mode(bool) { return true; }
  std::vector<hardware_interface::CommandInterface::SharedPtr> ordered_exported_reference_interfaces_;

private:
  bool in_chained_mode_ = false;
  bool stub_active_ = false;
};
}  // namespace controller_interface
