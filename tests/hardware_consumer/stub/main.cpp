// Runs the scenarios on the generated hardware without ROS (see ros2_control.hpp), and checks
// what needs its private members. The rig calls the hardware as the ResourceManager does:
// Humble also calls write() while INACTIVE, later versions only while ACTIVE.
#include "ros2_control.hpp"

#include <cstdlib>
#include <new>

// The standard headers come first, so this opens only the generated class.
#define private public
#include <test_hw_pkg/test_hw_pkg_hardware.hpp>
#undef private

#include "scenarios.hpp"

using hw_consumer::check;
using hw_consumer::NaN;
using hw_consumer::INF;
using hardware_interface::CallbackReturn;
using hardware_interface::return_type;
using Hardware = test_hw_pkg::TestHwPkgHardware;

static std::size_t allocations = 0;
void * operator new(std::size_t size)
{
  ++allocations;
  if (void * memory = std::malloc(size)) {
    return memory;
  }
  throw std::bad_alloc();
}
void operator delete(void * memory) noexcept {std::free(memory);}
void operator delete(void * memory, std::size_t) noexcept {std::free(memory);}

static hardware_interface::HardwareInfo robot(const std::string & first_initial_value)
{
  hardware_interface::HardwareInfo info;
  info.joints = {
    {"joint1", {{"position", ""}}, {{"position", first_initial_value}, {"velocity", "7.0"}}},
    {"joint2", {{"position", ""}}, {{"velocity", ""}, {"position", "-1.25"}}},
    {"joint3", {{"position", ""}}, {{"position", ""}}}};
  return info;
}

class Rig
{
  using State = hw_consumer::StateId;

public:
  explicit Rig(Hardware & hardware, const std::string & first_initial_value = "0.25")
  : hardware_(hardware)
  {
    Hardware::InitArg arg;
#ifdef HARDWARE_INTERFACE_HAS_PARAMS_API
    arg.hardware_info = robot(first_initial_value);
#else
    arg = robot(first_initial_value);
#endif
    check(hardware.on_init(arg) == CallbackReturn::SUCCESS, "on_init()");
#ifdef HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES
    hardware_interface::SystemInterface & base = hardware;
    for (const auto & joint : Hardware::info(arg).joints) {
      for (const auto & state : joint.state_interfaces) {
        const std::string name = joint.name + "/" + state.name;
        base.joint_state_interfaces_[name] = 1;
        base.states_[name] = std::make_shared<hardware_interface::StateInterface>();
      }
      base.joint_command_interfaces_[joint.name + "/position"] = 1;
      base.commands_[joint.name + "/position"] =
        std::make_shared<hardware_interface::CommandInterface>();
    }
#else
    states_ = hardware.export_state_interfaces();
    commands_ = hardware.export_command_interfaces();
#endif
  }

  int to(int target)
  {
    const rclcpp_lifecycle::State none;
    if (target == State::ACTIVE && state_ == State::INACTIVE) {
      finish(hardware_.on_activate(none), State::ACTIVE);
    } else if (target == State::UNCONFIGURED && state_ == State::INACTIVE) {
      finish(hardware_.on_cleanup(none), State::UNCONFIGURED);
    } else if (target == State::INACTIVE && state_ == State::ACTIVE) {
      finish(hardware_.on_deactivate(none), State::INACTIVE);
    } else if (target == State::INACTIVE && state_ == State::UNCONFIGURED) {
      finish(hardware_.on_configure(none), State::INACTIVE);
    } else {
      check(false, "a transition the scenarios do not use");
    }
    return state_;
  }

  void cycle()
  {
    const std::size_t before = allocations;
#ifdef HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES
    const bool writes = state_ == State::ACTIVE;
#else
    const bool writes = state_ != State::UNCONFIGURED;
#endif
    return_type result = return_type::OK;
    if (writes) {
      result = hardware_.write(rclcpp::Time(), rclcpp::Duration());
    }
    if (result == return_type::OK) {
      result = hardware_.read(rclcpp::Time(), rclcpp::Duration());
    }
    check(allocations == before, "read() and write() allocate no memory");
    if (result == return_type::ERROR) {
      finish(CallbackReturn::ERROR, state_);
    }
  }

#ifdef HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES
  double position(std::size_t joint) {return hardware_.states_.at(name(joint))->value;}
  double command(std::size_t joint) {return hardware_.commands_.at(name(joint))->value;}
  void set_command(std::size_t joint, double value) {hardware_.commands_.at(name(joint))->value = value;}
#else
  double position(std::size_t joint) {return named(states_, name(joint)).value;}
  double command(std::size_t joint) {return named(commands_, name(joint)).value;}
  void set_command(std::size_t joint, double value) {named(commands_, name(joint)).value = value;}
#endif

private:
  void finish(CallbackReturn result, State reached)
  {
    if (result == CallbackReturn::SUCCESS) {
      state_ = reached;
    } else if (result == CallbackReturn::ERROR) {
      check(hardware_.on_error(rclcpp_lifecycle::State()) == CallbackReturn::SUCCESS, "on_error()");
      state_ = State::UNCONFIGURED;
    }
  }

  static std::string name(std::size_t joint) {return "joint" + std::to_string(joint + 1) + "/position";}

  template<class Interfaces>
  static typename Interfaces::value_type & named(Interfaces & interfaces, const std::string & name)
  {
    for (auto & interface : interfaces) {
      if (interface.name == name) {
        return interface;
      }
    }
    throw std::runtime_error("not exported: " + name);
  }

  Hardware & hardware_;
  State state_ = State::UNCONFIGURED;
  std::vector<hardware_interface::StateInterface> states_;
  std::vector<hardware_interface::CommandInterface> commands_;
};

static void check_initial_values()
{
  for (const char * text : {"abc", "nan", "inf", "-inf", "1.5 rad", "1e999", "0,5"}) {
    Hardware hardware;
    Rig rig(hardware, text);
    warnings = 0;
    rig.to(hw_consumer::INACTIVE);
    check(warnings == 1, "one warning for an initial_value that is not a finite number");
    hw_consumer::Scenario<Rig>(rig).activation(text, {0.0, -1.25, 0.0});
  }
  Hardware hardware;
  Rig rig(hardware, "");
  warnings = 0;
  rig.to(hw_consumer::INACTIVE);
  check(warnings == 0, "no warning without an initial_value");
  rig.cycle();
  hw_consumer::Scenario<Rig>(rig).positions("no initial_value", {0.0, -1.25, 0.0});
}

// read() of a user can store what an encoder reports before its first measurement.
static void check_measurements()
{
  for (const double unknown : {NaN, INF, -INF}) {
    Hardware hardware;
    Rig rig(hardware);
    hw_consumer::Scenario<Rig> run(rig);
    rig.to(hw_consumer::INACTIVE);
    hardware.hw_positions_[1] = unknown;
    run.go("activation without a measurement", hw_consumer::ACTIVE, hw_consumer::INACTIVE);
    run.activation("after the measurement", hw_consumer::INITIAL);
  }
  // Moved by hand while inactive: the first target is where the joints are now.
  Hardware hardware;
  Rig rig(hardware);
  rig.to(hw_consumer::INACTIVE);
  hardware.hw_positions_ = {0.7, -0.7, 0.1};
  rig.to(hw_consumer::ACTIVE);
  hw_consumer::Scenario<Rig> run(rig);
  run.commands("moved by hand", {0.7, -0.7, 0.1});
  rig.cycle();
  run.positions("moved by hand", {0.7, -0.7, 0.1});
}

static void check_addresses()
{
  Hardware hardware;
  Rig rig(hardware);
  const std::vector<const double *> exported{
    hardware.hw_positions_.data(), hardware.hw_velocities_.data(),
#ifndef HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES
    hardware.command_interface_values_.data(),
#endif
  };
  hw_consumer::check_commands(rig);
  check(exported[0] == hardware.hw_positions_.data(), "the position buffer stays in place");
  check(exported[1] == hardware.hw_velocities_.data(), "the velocity buffer stays in place");
#ifndef HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES
  check(
    exported[2] == hardware.command_interface_values_.data(), "the command buffer stays in place");
#endif
}

int main()
{
  {
    Hardware hardware;
    Rig rig(hardware);
    hw_consumer::check_commands(rig);
  }
  {
    hw_consumer::FaultyHardware hardware;
    Rig rig(hardware);
    hw_consumer::check_faults(rig);
    check(hardware.intact(), "the derived class keeps its own memory");
  }
  check_initial_values();
  check_measurements();
  check_addresses();
  std::printf("%d failed\n", hw_consumer::failures);
  return hw_consumer::failures != 0;
}
