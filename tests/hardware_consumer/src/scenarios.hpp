// What the generated hardware does with commands, the same on every distribution. A Rig drives it:
// the ResourceManager of the installed ros2_control (consumer.cpp), or a stub (stub/main.cpp).
#pragma once

#include <array>
#include <cmath>
#include <cstdio>
#include <functional>
#include <limits>

#include "faulty_hardware.hpp"

namespace hw_consumer
{

enum StateId { UNCONFIGURED = 1, INACTIVE = 2, ACTIVE = 3 };  // as in lifecycle_msgs/msg/State

constexpr std::size_t JOINTS = 3;
using Values = std::array<double, JOINTS>;
constexpr double NaN = std::numeric_limits<double>::quiet_NaN();
constexpr double INF = std::numeric_limits<double>::infinity();

// The joints of the URDF: the second lists velocity before position, the last has no initial_value.
constexpr Values INITIAL{0.25, -1.25, 0.0};

inline int failures = 0;

inline void check(bool right, const char * what)
{
  if (!right) {
    ++failures;
    std::printf("FAIL: %s\n", what);
  }
}

template<class Rig>
class Scenario
{
public:
  explicit Scenario(Rig & rig)
  : rig_(rig) {}

  void positions(const char * step, const Values & expected)
  {
    compare(step, "position", expected, [this](std::size_t joint) {return rig_.position(joint);});
  }

  void commands(const char * step, const Values & expected)
  {
    compare(step, "command", expected, [this](std::size_t joint) {return rig_.command(joint);});
  }

  void go(const char * step, StateId target, StateId expected)
  {
    const int reached = rig_.to(target);
    if (reached != expected) {
      ++failures;
      std::printf("FAIL: %s: state %d instead of %d\n", step, reached, expected);
    }
  }

  // Each joint gets a command, then one control cycle runs.
  void cycle(const char * step, const Values & input, const Values & expected)
  {
    for (std::size_t joint = 0; joint < JOINTS; ++joint) {
      rig_.set_command(joint, input[joint]);
    }
    rig_.cycle();
    positions(step, expected);
  }

  // From INACTIVE on: nothing that was commanded before is a target, new commands are.
  void activation(const char * step, const Values & measured)
  {
    cycle(step, {9.0, NaN, -INF}, measured);
    go(step, ACTIVE, ACTIVE);
    commands(step, measured);
    positions(step, measured);
    rig_.cycle();
    positions(step, measured);
    cycle(step, {1.0, 2.0, 3.0}, {1.0, 2.0, 3.0});
  }

private:
  void compare(
    const char * step, const char * what, const Values & expected,
    const std::function<double(std::size_t)> & value)
  {
    for (std::size_t joint = 0; joint < JOINTS; ++joint) {
      if (value(joint) != expected[joint]) {
        ++failures;
        std::printf(
          "FAIL: %s: %s of joint %zu is %g instead of %g\n",
          step, what, joint + 1, value(joint), expected[joint]);
      }
    }
  }

  Rig & rig_;
};

template<class Rig>
void check_commands(Rig & rig)
{
  Scenario<Rig> run(rig);
  run.go("configure", INACTIVE, INACTIVE);
  rig.cycle();
  run.positions("initial_value", INITIAL);
  run.activation("first activation", INITIAL);

  run.cycle("finite", {0.3, 0.4, 0.5}, {0.3, 0.4, 0.5});
  run.cycle("NaN for one joint", {NaN, 1.5, 0.6}, {0.3, 1.5, 0.6});
  run.cycle("infinite for two joints", {INF, -INF, 1.0}, {0.3, 1.5, 1.0});
  run.cycle("one joint recovers", {-0.5, NaN, INF}, {-0.5, 1.5, 1.0});
  run.cycle("none is valid", {NaN, INF, -INF}, {-0.5, 1.5, 1.0});
  run.cycle("all recover", {0.4, -0.6, 0.0}, {0.4, -0.6, 0.0});

  for (const double shift : {0.0, 1.0, 2.0}) {
    const Values held{0.4 + shift, -0.6 - shift, shift};
    run.cycle("before deactivation", held, held);
    run.go("deactivate", INACTIVE, INACTIVE);
    run.commands("deactivated", held);
    run.positions("deactivated", held);
    run.activation("reactivation", held);
  }
  for (int round = 0; round < 2; ++round) {
    run.go("deactivate", INACTIVE, INACTIVE);
    run.cycle("before cleanup", {8.0, 8.0, NaN}, {1.0, 2.0, 3.0});
    run.go("cleanup", UNCONFIGURED, UNCONFIGURED);
    run.go("configure again", INACTIVE, INACTIVE);
    run.activation("activation after cleanup", INITIAL);
  }
}

// The rig has to load FaultyHardware.
template<class Rig>
void check_faults(Rig & rig)
{
  Scenario<Rig> run(rig);
  run.go("configure", INACTIVE, INACTIVE);
  fault = Fault::refuse_activation;
  run.go("refused activation", ACTIVE, INACTIVE);
  run.activation("after a refused activation", INITIAL);

  fault = Fault::fail_write;
  rig.cycle();
  run.go("write() failed, configure", INACTIVE, INACTIVE);
  run.activation("after a failed write()", INITIAL);

  fault = Fault::fail_deactivation;
  run.go("failed deactivation", INACTIVE, UNCONFIGURED);
  run.go("configure", INACTIVE, INACTIVE);
  fault = Fault::fail_activation;
  run.go("failed activation", ACTIVE, UNCONFIGURED);
  run.go("configure", INACTIVE, INACTIVE);
  run.activation("after a failed deactivation and activation", INITIAL);
  check(fault == Fault::none, "every fault happened");
}

}  // namespace hw_consumer
