// A class of another package that extends the generated hardware class.
#pragma once

#include <algorithm>
#include <array>

#include <test_hw_pkg/test_hw_pkg_hardware.hpp>

namespace hw_consumer
{

enum class Fault { none, refuse_activation, fail_activation, fail_deactivation, fail_write };

// The next call of this kind fails, once.
extern Fault fault;

class FaultyHardware : public test_hw_pkg::TestHwPkgHardware
{
  using Callback = hardware_interface::CallbackReturn;

public:
  FaultyHardware() {own_.fill(42.0);}

  Callback on_activate(const rclcpp_lifecycle::State & previous) override;
  Callback on_deactivate(const rclcpp_lifecycle::State & previous) override;
  hardware_interface::return_type write(
    const rclcpp::Time & time, const rclcpp::Duration & period) override;

  // SUCCESS leads back to UNCONFIGURED, so that the hardware can be used again after a fault.
  Callback on_error(const rclcpp_lifecycle::State &) override {return Callback::SUCCESS;}

  // False when the library uses memory of this class, because it has another layout for its own.
  bool intact() const
  {
    return std::all_of(own_.begin(), own_.end(), [](double value) {return value == 42.0;});
  }

private:
  std::array<double, 32> own_;
};

}  // namespace hw_consumer
