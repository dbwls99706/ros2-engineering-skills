// Signatures transplanted from control_toolbox include/control_toolbox/pid.hpp:
// 4.11.1 (Jazzy; HWI_STUB_ROS2_CONTROL=4) and 6.6.0 (Lyrical/Rolling; =6).
// - Pid(p, i, d, u_max, u_min, AntiWindupStrategy): 4.11.1 L468, 6.6.0 L351.
// - compute_command(double error, const rclcpp::Duration & dt): 4.11.1 L775, 6.6.0 L503.
// - computeCommand(double error, uint64_t dt) takes nanoseconds and is
//   [[deprecated]] in 4.11.1 (L750-751); 6.6.0 has no computeCommand.
// - AntiWindupStrategy() sets type UNDEFINED in 4.11.1 (L83-84) and NONE in 6.6.0
//   (L73-74). Gains with an UNDEFINED type are rejected and skipped (pid.cpp 4.11.1
//   L235-242, 6.6.0 L146-153), so the Pid keeps its default gains, whose strategy is
//   AntiWindupStrategy() (pid.hpp 4.11.1 L921-927, 6.6.0 L612-618); compute_command
//   throws std::runtime_error while that strategy is UNDEFINED (pid.cpp 4.11.1
//   L362-366, 6.6.0 L273-277).
// The stub computes a P term only.
#pragma once

#include <cstdint>
#include <cstdio>
#include <limits>
#include <stdexcept>

#include "hwi_stub/base.hpp"

namespace control_toolbox
{
struct AntiWindupStrategy
{
#if HWI_STUB_ROS2_CONTROL < 5
  enum Value : int8_t { UNDEFINED = -1, NONE, LEGACY, BACK_CALCULATION, CONDITIONAL_INTEGRATION };
  AntiWindupStrategy() : type(UNDEFINED) {}
#else
  enum Value : int8_t { UNDEFINED = -1, NONE, BACK_CALCULATION, CONDITIONAL_INTEGRATION };
  AntiWindupStrategy() : type(NONE) {}
#endif
  Value type;
};

class Pid
{
public:
  Pid(double p, double i, double d, double u_max, double u_min, const AntiWindupStrategy & antiwindup_strat)
  {
    (void)i;
    (void)d;
    if (u_min >= u_max) {
      throw std::invalid_argument("received u_min >= u_max");
    }
    if (antiwindup_strat.type == AntiWindupStrategy::UNDEFINED) {
      std::fprintf(stderr, "PID: Invalid gains: AntiWindupStrategy is UNDEFINED. Please set a valid type. "
                           "Skipping new gains.\n");
      return;
    }
    p_ = p;
    u_max_ = u_max;
    u_min_ = u_min;
    type_ = antiwindup_strat.type;
  }

  [[nodiscard]] double compute_command(double error, const rclcpp::Duration & dt)
  {
    if (dt.nanoseconds() <= 0) {
      return 0.0;
    }
    if (type_ == AntiWindupStrategy::UNDEFINED) {
      throw std::runtime_error(
        "PID: Antiwindup strategy cannot be UNDEFINED. Please set a valid antiwindup strategy.");
    }
    const double u = p_ * error;
    return u > u_max_ ? u_max_ : (u < u_min_ ? u_min_ : u);
  }

#if HWI_STUB_ROS2_CONTROL < 6
  [[deprecated("Use compute_command() instead")]] [[nodiscard]] double computeCommand(double error, uint64_t dt)
  {
    return compute_command(error, rclcpp::Duration(static_cast<int64_t>(dt)));
  }
#endif

private:
  // The default gains: P 0, unbounded output, AntiWindupStrategy().
  double p_ = 0.0;
  double u_max_ = std::numeric_limits<double>::infinity();
  double u_min_ = -std::numeric_limits<double>::infinity();
  AntiWindupStrategy::Value type_ = AntiWindupStrategy().type;
};
}  // namespace control_toolbox
