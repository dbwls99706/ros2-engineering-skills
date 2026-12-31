#include "faulty_hardware.hpp"

#include <pluginlib/class_list_macros.hpp>

namespace hw_consumer
{

Fault fault = Fault::none;

namespace
{
bool now(Fault kind)
{
  const bool asked = fault == kind;
  if (asked) {
    fault = Fault::none;
  }
  return asked;
}
}  // namespace

using hardware_interface::CallbackReturn;
using hardware_interface::return_type;
using test_hw_pkg::TestHwPkgHardware;

CallbackReturn FaultyHardware::on_activate(const rclcpp_lifecycle::State & previous)
{
  if (now(Fault::refuse_activation)) {
    return CallbackReturn::FAILURE;
  }
  const auto result = TestHwPkgHardware::on_activate(previous);
  return now(Fault::fail_activation) ? CallbackReturn::ERROR : result;
}

CallbackReturn FaultyHardware::on_deactivate(const rclcpp_lifecycle::State & previous)
{
  // The driver fails before the generated code runs.
  return now(Fault::fail_deactivation) ? CallbackReturn::ERROR :
         TestHwPkgHardware::on_deactivate(previous);
}

return_type FaultyHardware::write(const rclcpp::Time & time, const rclcpp::Duration & period)
{
  const auto result = TestHwPkgHardware::write(time, period);
  return now(Fault::fail_write) ? return_type::ERROR : result;
}

}  // namespace hw_consumer

PLUGINLIB_EXPORT_CLASS(hw_consumer::FaultyHardware, hardware_interface::SystemInterface)
