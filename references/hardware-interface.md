# Hardware Interface (ros2_control)

## Table of contents

1. ros2_control architecture
2. Writing a hardware interface plugin
3. Controller types and selection
4. Controller chaining and cascade control
5. Hardware modularization
6. GPIO interface
7. Serial, CAN, and EtherCAT communication patterns
8. Configuration and parameter loading
9. Real hardware bring-up workflow
10. Hardware error recovery patterns
11. Common failures and fixes

---

## 1. ros2_control architecture

```text
                  ┌──────────────────────┐
                  │   Controller Manager  │
                  │  (reads/writes at     │
                  │   fixed frequency)    │
                  └───────┬──────────────┘
                          │
              ┌───────────┼───────────────┐
              ▼           ▼               ▼
     ┌──────────────┐ ┌──────────┐ ┌──────────────┐
     │ Controller A  │ │ Ctrl B   │ │ Controller C  │
     │ (JointTraj)   │ │ (Diff)   │ │ (Gripper)     │
     └──────┬───────┘ └────┬─────┘ └──────┬───────┘
            │              │              │
            ▼              ▼              ▼
     ┌─────────────────────────────────────────┐
     │           Hardware Interface             │
     │  (your plugin: reads sensors,            │
     │   writes actuator commands)              │
     └─────────────────────────────────────────┘
            │              │              │
            ▼              ▼              ▼
     ┌──────────┐  ┌──────────┐  ┌──────────┐
     │  Motor 1  │  │  Motor 2  │  │  Gripper  │
     │ (serial)  │  │ (CAN)    │  │ (GPIO)    │
     └──────────┘  └──────────┘  └──────────┘
```

**Key concept:** The hardware interface is the bridge between ros2_control's
abstract command/state model and physical hardware communication. Controllers
never talk to hardware directly.

### Actuator vs. System vs. Sensor

When creating a `<ros2_control>` tag, you must specify the `type`:

| Type | Use Case | Characteristics |
|---|---|---|
| **System** | Multi-joint mechanisms (Robot arms, mobile bases) | Read/writes to multiple joints simultaneously. Best for buses (CAN/EtherCAT) where one frame contains all joint data. |
| **Actuator** | One drive with its own device (a smart motor, a simple gripper) | Meant for one degree of freedom. One `<ros2_control>` tag is one component and one plugin object: the manager does not create one per joint, so six actuators are six tags. |
| **Sensor** | Read-only hardware (IMUs, force-torque sensors) | Only exports StateInterfaces. Cannot accept commands. |

**When to use which?** Decide by the bus, by who owns the device, and by what must start and stop separately:

- Use **System** when several joints share one bus, port or frame. One plugin then owns the connection; six
  plugins that open the same serial port or CAN interface have to coordinate the access themselves.
- Use **Actuator** when a drive has its own connection and you want to configure, activate or replace it on its own.
- Use **Sensor** for a measurement device that takes no commands and does not belong to a component above.

### ros2_control API: distro comparison

Read from the sources of Humble 2.54.4, Jazzy 4.50.0, Kilted 5.21.0, Lyrical 6.14.0
and Rolling 6.15.0. "Deprecated" still compiles; "removed" does not.

| Feature | Humble (2.x) | Jazzy (4.x), Kilted (5.x) | Lyrical, Rolling (6.x) |
|---|---|---|---|
| Interface export | Override `export_state_interfaces()` / `export_command_interfaces()` | **Auto-generated** from the `<ros2_control>` URDF tag; override `on_export_*_interfaces()` only for extras. Old overrides deprecated | Auto-generated; old overrides removed |
| Interface memory | Your own `std::vector<double>` | Framework-managed; `set_state()` / `get_state()` / `set_command()` / `get_command()` | Framework-managed |
| Interface data types | `double` | `double`, `float32`, `bool`, `int8/16/32`, `uint8/16/32` | Also `int64`, `uint64` |
| Interface maps | None | `joint_state_interfaces_`, `joint_command_interfaces_`, `sensor_state_interfaces_`, `gpio_state_interfaces_`, `gpio_command_interfaces_` | Same maps |
| Hardware `on_init(...)` | `on_init(const HardwareInfo &)` | `on_init(const HardwareComponentInterfaceParams &)`, with the `HardwareInfo` in `params.hardware_info`. Old form deprecated | Params form only; old form removed |
| Controller constructor | No arguments | No arguments | No arguments |
| Controller `init(...)` | `init(name, namespace, options)`; only the name is required | `init(const ControllerInterfaceParams &)`. Form with five arguments (name, URDF, update rate, namespace, options) deprecated | Same; the form with five arguments is still only deprecated |
| Lifecycle state methods | `get_state()` / `set_state()` | **Renamed**: `get_lifecycle_state()` / `set_lifecycle_state()` | Renamed |
| Handle value access | `get_value()` / `set_value()` | `get_optional()` returns `std::optional<T>`; `set_value()` returns `bool` | Same |
| Async hardware (`scheduling_policy`) | Not available | `synchronized`, `detached` | `synchronized`, `detached` |
| Hardware-layer joint limiters (`enforce_command_limits`) | Not available | Available (Jazzy 4.28+). Default: `false` on Jazzy, `true` on Kilted | Default: `true` |
| Gripper controller | `gripper_controllers` | `parallel_gripper_controller`. The old package is deprecated on Jazzy and gone on Kilted | `parallel_gripper_controller` |

**Constructor, `init()` and `on_init()` are three different things:**

- The C++ constructor of a controller takes no arguments on every distro above. No migration changes it.
- `ControllerInterfaceBase::init(...)` is called by the controller manager, or by your
  unit test. Only its callers have to follow the new arguments. Your own setup code
  stays in the controller's `on_init()`, which takes no arguments.
- `on_init(...)` of a hardware plugin is a method that you override. Its argument changed (table).

A build without warnings does not prove that you have migrated: GCC does not report an
override of a deprecated method, and Jazzy marks the old controller `init()` as
deprecated only in a comment.

**Copying and moving handles** (compiled on Jazzy, Kilted, Lyrical and Rolling, same result):

| Type | Copy constructor | Move constructor | Copy or move assignment |
|---|---|---|---|
| `Handle` | Yes | Yes | Yes |
| `StateInterface` | Yes | Yes | No |
| `CommandInterface` | No | Yes | No |
| `LoanedStateInterface` | No | Yes | No |
| `LoanedCommandInterface` | No | Yes | No |

Use the framework's handles through a reference or a shared pointer. A copied
`StateInterface` has its own value and does not follow the original.

**Asynchronous hardware:** with `is_async="true"` on `<ros2_control>`, `read()` and
`write()` run in a worker thread. `synchronized` (the default) means that the controller
manager triggers each cycle; `detached` means that the thread keeps its own timing. Set
the policy with `<properties><async scheduling_policy="detached" thread_priority="50"/></properties>`.
A `thread_priority` directly on `<ros2_control>` is still read, but the one in `<async>`
wins. Rolling 6.15.0 also documents `self_paced`, where a blocking `read()` sets the pace.
Do not use it with the example class; section 2 says why.

**Migration path:**

- **Humble → Jazzy**: Remove `export_*_interfaces()` overrides, delete manual `std::vector<double>` members, switch to `set_state()`/`get_command()` helpers, rename `get_state()`→`get_lifecycle_state()` for lifecycle methods, and override `on_init()` with `HardwareComponentInterfaceParams`
- **Jazzy → Kilted**: Replace `get_value()` without arguments with `get_optional()`. In C++, read `info.async_params.thread_priority` instead of `info.thread_priority`, which is gone in 6.x
- **Kilted → ros2_control 6.12+ (Lyrical, Rolling)**: code that still uses what the table lists as removed no longer compiles (see the 6.12 note in section 2)

## 2. Writing a hardware interface plugin

### System interface (Jazzy 4.x API)

Written against Jazzy 4.50.0; the same signatures compile on Kilted 5.21.0,
Lyrical 6.14.0 and Rolling 6.15.0.

**ros2_control 6.12 (2026-10-07; part of Lyrical and Rolling):**
ros-controls/ros2_control #3610 removed the old export overrides and the
`Handle(prefix, interface, double*)` constructor. Code that still overrides them fails to
compile (`marked 'override', but does not override`). When one package must build on
Humble and on 6.x, detect the API at configure time (compile a probe that overrides
`on_export_state_interfaces()`) rather than comparing version numbers;
`scripts/create_package.py --type hardware_interface` does this.

The example is one device header and one plugin class per API generation. The header
checks the URDF data and keeps every access to the device in one place; the Jazzy and
the Humble class below both use it. The code is compiled against the headers of each
distribution and exercised with a test double of the device library; it has not run on
ROS or on hardware.

**Synchronous components only.** Do not set `is_async="true"` for `MyRobotHardware`. An async
component reports the stored result of an earlier `read()` or `write()`. The worker can
therefore retry a failed `write()`, and an OK then replaces the ERROR before the
controller manager reads it: the component stays ACTIVE and `on_error()` never runs. After
an error, the stored `read()` ERROR is cleared only on activation, so the first cycle after
a new `on_configure()` can close the healthy device again.

```cpp
// include/my_robot_driver/robot_device.hpp
#pragma once

#include <charconv>
#include <cmath>
#include <limits>
#include <set>
#include <string>
#include <system_error>
#include <vector>

#include <hardware_interface/hardware_info.hpp>
#include <hardware_interface/types/hardware_interface_type_values.hpp>
// Your device protocol library. The example relies on this contract; it cannot
// check all of it. Value i of a frame always belongs to info_.joints[i].
// - open_serial(port, baud) refuses a baud rate that the device does not support.
// - read_encoders(port, positions, velocities) returns true only for one complete
//   frame of the current cycle with a value for every joint, never for a partial
//   frame or an old buffer. The example itself notices only values that are missing
//   or not finite.
// - send_commands(port, targets) returns true when the whole frame was handed over.
//   After false, a partial write or an exception, the device may hold any mix of
//   old and new targets.
// - send_stop_request(port): this device holds its last target, so it needs a stop
//   request; one may be sent in any state and more than once. true means handed
//   over, not that the joints stand still.
// - SerialPort::is_open() does not throw and stays true until close() released the
//   port, also when the cable is gone. close() may throw.
// - Only open_serial() may block. The other calls run in the control loop.
#include "my_robot_driver/serial_protocol.hpp"

namespace my_robot_driver
{

struct DeviceConfig
{
  std::string port;
  int baud{0};
  size_t joints{0};
};

// Checks the URDF data without touching the device. Returns what is wrong, or "".
inline std::string parse_config(
  const hardware_interface::HardwareInfo & info, DeviceConfig & config)
{
  const auto port = info.hardware_parameters.find("serial_port");
  const auto baud = info.hardware_parameters.find("baud_rate");
  if (port == info.hardware_parameters.end() || port->second.empty() ||
      baud == info.hardware_parameters.end()) {
    return "missing or empty <param>: serial_port, baud_rate";
  }
  // The whole text must be one positive int: no space, '+' or suffix
  const std::string & text = baud->second;
  const char * text_end = text.data() + text.size();
  const auto parsed = std::from_chars(text.data(), text_end, config.baud);
  if (parsed.ec != std::errc() || parsed.ptr != text_end || config.baud <= 0) {
    return "baud_rate '" + text + "' is not a positive integer";
  }

  // This device takes positions and reports positions and velocities, all double
  const auto is_double = [](const hardware_interface::InterfaceInfo & interface, const char * name) {
      return interface.name == name && interface.data_type == "double";
    };
  if (info.joints.empty()) {
    return "no <joint> configured";
  }
  for (const auto & joint : info.joints) {
    if (joint.name.empty() || joint.command_interfaces.size() != 1 ||
        !is_double(joint.command_interfaces[0], hardware_interface::HW_IF_POSITION) ||
        joint.state_interfaces.size() != 2 ||
        !is_double(joint.state_interfaces[0], hardware_interface::HW_IF_POSITION) ||
        !is_double(joint.state_interfaces[1], hardware_interface::HW_IF_VELOCITY)) {
      return "joint '" + joint.name + "' needs a name, a position command and position, "
             "velocity states of type double";
    }
  }
  // Handles are looked up by full name: with a duplicate, two joints share one handle
  std::set<std::string> commands, states;
  for (const auto * components : {&info.joints, &info.sensors, &info.gpios}) {
    for (const auto & component : *components) {
      for (const auto & interface : component.command_interfaces) {
        if (!commands.insert(component.name + "/" + interface.name).second) {
          return "duplicate command interface " + component.name + "/" + interface.name;
        }
      }
      for (const auto & interface : component.state_interfaces) {
        if (!states.insert(component.name + "/" + interface.name).second) {
          return "duplicate state interface " + component.name + "/" + interface.name;
        }
      }
    }
  }
  config.port = port->second;
  config.joints = info.joints.size();
  return "";
}

// The open device. No function throws; false means "do not rely on it".
class RobotDevice
{
public:
  RobotDevice() = default;
  RobotDevice(const RobotDevice &) = delete;
  RobotDevice & operator=(const RobotDevice &) = delete;
  // Best effort only, NOT a crash safety net (section 10)
  ~RobotDevice() { release(); }

  bool open(const DeviceConfig & config)
  {
    joints_ = config.joints;
    positions_.assign(joints_, 0.0);
    velocities_.assign(joints_, 0.0);
    stop_accepted_ = true;
    try {
      if (!port_.is_open()) {
        port_ = open_serial(config.port, config.baud);
      }
    } catch (...) {
      return false;
    }
    return port_.is_open();
  }

  // One measurement of all joints. positions() and velocities() hold it only after true.
  bool read() noexcept
  {
    // A value that the driver did not write stays NaN and is rejected below
    positions_.assign(joints_, std::numeric_limits<double>::quiet_NaN());
    velocities_.assign(joints_, std::numeric_limits<double>::quiet_NaN());
    try {
      return read_encoders(port_, positions_, velocities_) &&
             complete(positions_) && complete(velocities_);
    } catch (...) {
      return false;
    }
  }
  const std::vector<double> & positions() const { return positions_; }
  const std::vector<double> & velocities() const { return velocities_; }

  bool send(const std::vector<double> & targets) noexcept
  {
    try {
      return send_commands(port_, targets);
    } catch (...) {
      return false;
    }
  }

  bool request_stop() noexcept
  {
    try {
      stop_accepted_ = send_stop_request(port_);
    } catch (...) {
      stop_accepted_ = false;
    }
    return stop_accepted_;
  }

  // The only way to give up the device: stop request first, then close, whatever
  // the stop request returned. A repeated call does not touch a closed port, and
  // does not turn an earlier failed stop request into a success.
  bool release() noexcept
  {
    if (port_.is_open()) {
      request_stop();
      try {
        port_.close();
      } catch (...) {
        // is_open() below tells whether the port was released
      }
    }
    return stop_accepted_ && !port_.is_open();
  }

private:
  bool complete(const std::vector<double> & values) const
  {
    if (values.size() != joints_) {
      return false;
    }
    for (const double value : values) {
      if (!std::isfinite(value)) {
        return false;
      }
    }
    return true;
  }

  SerialPort port_;
  size_t joints_{0};
  bool stop_accepted_{true};
  std::vector<double> positions_, velocities_;
};

}  // namespace my_robot_driver
```

```cpp
// src/my_robot_hardware.cpp
#include <cmath>
#include <string>
#include <vector>

#include <hardware_interface/system_interface.hpp>
#include <hardware_interface/types/hardware_interface_type_values.hpp>
#include "my_robot_driver/robot_device.hpp"
#include "rclcpp/rclcpp.hpp"

namespace my_robot_driver
{

class MyRobotHardware : public hardware_interface::SystemInterface
{
public:
  // Called once at startup: check the URDF data. No device access here.
  hardware_interface::CallbackReturn on_init(
    const hardware_interface::HardwareComponentInterfaceParams & params) override
  {
    if (hardware_interface::SystemInterface::on_init(params) !=
        hardware_interface::CallbackReturn::SUCCESS)
    {
      return hardware_interface::CallbackReturn::ERROR;
    }
    // The base class filled info_ (params.hardware_info) and the interface maps
    const std::string problem = parse_config(info_, config_);
    if (!problem.empty()) {
      RCLCPP_FATAL(get_logger(), "%s", problem.c_str());
      return hardware_interface::CallbackReturn::ERROR;
    }
    return hardware_interface::CallbackReturn::SUCCESS;
  }

  // Cache the interface handles and open the device. It stays open until cleanup,
  // because read() also runs while INACTIVE.
  hardware_interface::CallbackReturn on_configure(
    const rclcpp_lifecycle::State &) override
  {
    // joint_*_interfaces_ are unordered_maps: never derive device order from
    // them. Handles are cached in URDF (info_.joints) order, and the device
    // protocol takes one value per joint in that same order. If your protocol
    // uses another slot order, build a joint-name -> slot table here.
    position_states_.clear();
    velocity_states_.clear();
    position_commands_.clear();
    for (const auto & joint : info_.joints) {
      position_states_.push_back(
        get_state_interface_handle(joint.name + "/" + hardware_interface::HW_IF_POSITION));
      velocity_states_.push_back(
        get_state_interface_handle(joint.name + "/" + hardware_interface::HW_IF_VELOCITY));
      position_commands_.push_back(
        get_command_interface_handle(joint.name + "/" + hardware_interface::HW_IF_POSITION));
    }
    motion_enabled_ = false;
    feedback_ok_ = false;
    stale_cycles_ = 0;  // a new connection starts its own count

    // Last step, so that no failure path here leaves the port open
    if (!device_.open(config_)) {
      RCLCPP_ERROR(get_logger(), "Cannot open %s", config_.port.c_str());
      return hardware_interface::CallbackReturn::FAILURE;  // stays UNCONFIGURED
    }
    return hardware_interface::CallbackReturn::SUCCESS;
  }

  // Enable motion, starting from a fresh measurement
  hardware_interface::CallbackReturn on_activate(
    const rclcpp_lifecycle::State &) override
  {
    // Targets start at the measured positions, never at 0 or NaN, to prevent
    // jumps on activation. No valid measurement -> FAILURE: the component
    // stays INACTIVE and activation can be retried.
    if (!device_.read()) {
      RCLCPP_ERROR(get_logger(), "No complete, finite measurement: not activating");
      return hardware_interface::CallbackReturn::FAILURE;
    }
    // Not the real-time path: waiting for the handle locks is allowed here
    targets_ = device_.positions();
    bool written = publish_state(true);
    for (size_t i = 0; i < targets_.size(); i++) {
      written = set_command(position_commands_[i], targets_[i], true) && written;
    }
    if (!written) {
      return hardware_interface::CallbackReturn::ERROR;
    }
    feedback_ok_ = true;
    stale_cycles_ = 0;
    motion_enabled_ = true;
    return hardware_interface::CallbackReturn::SUCCESS;
  }

  // Stop, but keep the device open: read() still runs while INACTIVE
  hardware_interface::CallbackReturn on_deactivate(
    const rclcpp_lifecycle::State &) override
  {
    motion_enabled_ = false;
    if (!device_.request_stop()) {
      RCLCPP_ERROR(get_logger(), "The stop request failed");
      return hardware_interface::CallbackReturn::ERROR;  // on_error() tries again and closes
    }
    return hardware_interface::CallbackReturn::SUCCESS;
  }

  // Shutdown and errors do not pass through on_cleanup(): all three give up the device
  hardware_interface::CallbackReturn on_cleanup(const rclcpp_lifecycle::State &) override
  {
    return release_device();
  }
  hardware_interface::CallbackReturn on_shutdown(const rclcpp_lifecycle::State &) override
  {
    return release_device();
  }
  // Never sleep or reconnect here; the next on_configure() opens the device again
  hardware_interface::CallbackReturn on_error(const rclcpp_lifecycle::State &) override
  {
    return release_device();
  }

  // READ from hardware, in ACTIVE and INACTIVE
  hardware_interface::return_type read(
    const rclcpp::Time &, const rclcpp::Duration &) override
  {
    if (!device_.read()) {
      feedback_ok_ = false;
      RCLCPP_ERROR(get_logger(), "No complete, finite encoder frame");
      return hardware_interface::return_type::ERROR;
    }
    return finish_read(publish_state(false));
  }

  // WRITE to hardware, in ACTIVE
  hardware_interface::return_type write(
    const rclcpp::Time &, const rclcpp::Duration &) override
  {
    // Without fresh feedback the controllers computed their commands from old
    // state: send nothing in this cycle. That is not a stop; the device keeps its
    // last target until its own command timeout.
    if (!motion_enabled_ || !feedback_ok_) {
      return hardware_interface::return_type::OK;
    }
    for (size_t i = 0; i < targets_.size(); i++) {
      double command = 0.0;
      // Busy handle or non-finite command: this joint keeps its last valid target
      if (get_command(position_commands_[i], command, false) && std::isfinite(command)) {
        targets_[i] = command;
      }
    }
    if (!device_.send(targets_)) {
      RCLCPP_ERROR(get_logger(), "Failed to send commands to hardware");
      return hardware_interface::return_type::ERROR;
    }
    return hardware_interface::return_type::OK;
  }

protected:
  // Cycles in a row that may end without fresh feedback for the controllers before
  // read() returns ERROR. A per-system decision; 0 fails on the first one (section 10).
  static constexpr int kMaxStaleCycles = 2;
  int stale_cycles_{0};

  RobotDevice device_;

  // Hands the measurement to the controllers. With wait = false a busy handle keeps
  // its old value: false then means that at least one joint shows old state, while
  // others may already show the new one.
  bool publish_state(bool wait)
  {
    bool published = true;
    for (size_t i = 0; i < position_states_.size(); i++) {
      published = set_state(position_states_[i], device_.positions()[i], wait) && published;
      published = set_state(velocity_states_[i], device_.velocities()[i], wait) && published;
    }
    return published;
  }

  // Counts cycles without fresh feedback in the handles, whatever the reason
  hardware_interface::return_type finish_read(bool fresh)
  {
    feedback_ok_ = fresh;
    if (fresh) {
      stale_cycles_ = 0;
      return hardware_interface::return_type::OK;
    }
    ++stale_cycles_;
    if (stale_cycles_ <= kMaxStaleCycles) {
      RCLCPP_WARN_THROTTLE(get_logger(), *get_clock(), 1000,
                           "No fresh feedback (%d/%d): nothing is sent in this cycle",
                           stale_cycles_, kMaxStaleCycles);
      return hardware_interface::return_type::OK;
    }
    RCLCPP_ERROR(get_logger(), "No fresh feedback in %d cycles", stale_cycles_);
    return hardware_interface::return_type::ERROR;
  }

private:
  hardware_interface::CallbackReturn release_device()
  {
    motion_enabled_ = false;
    feedback_ok_ = false;
    if (!device_.release()) {
      RCLCPP_ERROR(get_logger(), "Stop request or close failed: the device may still move");
      return hardware_interface::CallbackReturn::ERROR;
    }
    return hardware_interface::CallbackReturn::SUCCESS;
  }

  DeviceConfig config_;
  bool motion_enabled_{false};
  bool feedback_ok_{false};
  std::vector<hardware_interface::StateInterface::SharedPtr> position_states_;
  std::vector<hardware_interface::StateInterface::SharedPtr> velocity_states_;
  std::vector<hardware_interface::CommandInterface::SharedPtr> position_commands_;
  std::vector<double> targets_;  // last valid target of each joint
};

}  // namespace my_robot_driver

#include <pluginlib/class_list_macros.hpp>
PLUGINLIB_EXPORT_CLASS(my_robot_driver::MyRobotHardware,
                       hardware_interface::SystemInterface)
```

**What the example checks, and what it does not:**

- **Configuration.** `on_init()` rejects an unusable URDF before any device access:
  no joint, an empty or repeated name, another interface set or `data_type`, an empty
  port, a `baud_rate` that is not one positive integer. Other hardware may well use
  other types; this device's frames are `double`. Which baud rates exist is up to the
  device and the serial library.
- **Measurements.** Activation and `read()` accept a frame only when every joint has a
  finite value; `0.0` is a valid position. A driver that repeats an old frame and
  returns true is not detected here: that is part of the driver contract.
- **State handles.** `set_state(name, value)` and `get_command(name)` look the handle
  up by name and are documented upstream as not real-time safe, so `read()` and
  `write()` use cached handles with `wait = false`. A handle can be busy when another
  thread uses it, for example an async controller. Such a cycle counts as stale,
  `write()` sends nothing in it, and more than `kMaxStaleCycles` in a row are an ERROR.
  Handles are updated one by one, so a controller can see new state for one joint and
  old state for another.
- **Commands.** The framework creates a command interface as NaN (unless the URDF gives
  an `initial_value`); `on_activate()` then sets it to the measured position. From then on
  `write()` sends a frame in every cycle with fresh feedback, also when no controller
  wrote anything: each joint without a new finite command repeats its last target.
  These repeated frames also feed a communication watchdog in the device. It notices
  a dead process or link, not a controller that stopped updating its target; if that
  matters, monitor the age of the target separately. The device timeout must also
  tolerate `kMaxStaleCycles` missing frames.

**Lifecycle of the example.** `read()` runs in INACTIVE and ACTIVE; `write()` runs in
ACTIVE, on Humble in INACTIVE too. Every callback that closes the port sends a stop request
first; `on_deactivate()` sends one and keeps the port open. If your device needs no stop
request, or a different one per control mode, change `request_stop()`; do not replace it by
a zero command, which is a target position for this device. An accepted request does not
prove that the joints stopped.

What follows when a callback returns ERROR (`on_error()` means that it is called):

| ERROR from | Humble | Jazzy and later |
|---|---|---|
| `on_init()` | FINALIZED | FINALIZED |
| `on_configure()` | `on_error()` | UNCONFIGURED: `on_configure()` has to clean up itself |
| `on_activate()`, `on_deactivate()`, `on_cleanup()`, `read()`, `write()` | `on_error()` | `on_error()` |
| `on_shutdown()` | `on_error()` | `on_error()` |
| `on_shutdown()` from UNCONFIGURED | `on_error()` | UNCONFIGURED |
| `on_error()` | FINALIZED | FINALIZED |

When `on_error()` returns SUCCESS the component goes to UNCONFIGURED without
`on_cleanup()` and stays there until something configures it. Controllers can still be
active and hold an old command (section 10). A FINALIZED component can only be destroyed,
so the controller manager has to be restarted. The example chooses that when the stop
request or the close failed, for example after a lost cable, because nobody knows then
what the device is doing. Jazzy 4.50.0 can call `on_error()` a second time for the same
failed cycle, also from FINALIZED; `release()` therefore remembers a failed stop request.

### Adding an interface that the URDF does not list

Override `export_unlisted_state_interface_descriptions()` (Jazzy and later). The framework
creates the handle and owns its value; the interfaces from the URDF stay. The same
works for a temperature or a bus voltage that your driver reads:

```cpp
// src/my_robot_hardware.cpp, after MyRobotHardware
#include <tuple>

namespace my_robot_driver
{

// Adds the state interface <component name>/stale_cycles
class MyRobotHardwareWithDiagnostics : public MyRobotHardware
{
public:
  std::vector<hardware_interface::InterfaceDescription>
  export_unlisted_state_interface_descriptions() override
  {
    hardware_interface::InterfaceInfo stale_cycles;
    stale_cycles.name = "stale_cycles";
    stale_cycles.data_type = "double";
    return {hardware_interface::InterfaceDescription(info_.name, stale_cycles)};
  }

  hardware_interface::CallbackReturn on_configure(
    const rclcpp_lifecycle::State & state) override
  {
    stale_cycles_state_ = get_state_interface_handle(info_.name + "/stale_cycles");
    return MyRobotHardware::on_configure(state);
  }

  hardware_interface::return_type read(
    const rclcpp::Time & time, const rclcpp::Duration & period) override
  {
    const auto result = MyRobotHardware::read(time, period);
    // For display only: a busy handle keeps its old value until the next cycle
    std::ignore = set_state(stale_cycles_state_, static_cast<double>(stale_cycles_), false);
    return result;
  }

private:
  hardware_interface::StateInterface::SharedPtr stale_cycles_state_;
};

}  // namespace my_robot_driver

PLUGINLIB_EXPORT_CLASS(my_robot_driver::MyRobotHardwareWithDiagnostics,
                       hardware_interface::SystemInterface)
```

### Humble (2.x) compatibility

On Humble the class itself exports the interfaces and owns their memory. The resource
manager calls both export functions right after `on_init()`, before `on_configure()`, and
keeps the addresses. Allocate in `on_init()` and never resize afterwards:

```cpp
// src/my_robot_hardware_humble.cpp: ros2_control 2.x only
#include <algorithm>
#include <cmath>
#include <limits>
#include <string>
#include <vector>

#include <hardware_interface/system_interface.hpp>
#include <hardware_interface/types/hardware_interface_type_values.hpp>
#include "my_robot_driver/robot_device.hpp"
#include "rclcpp/rclcpp.hpp"

namespace my_robot_driver
{

class MyRobotHardwareHumble : public hardware_interface::SystemInterface
{
public:
  hardware_interface::CallbackReturn on_init(
    const hardware_interface::HardwareInfo & info) override
  {
    if (hardware_interface::SystemInterface::on_init(info) !=
        hardware_interface::CallbackReturn::SUCCESS)
    {
      return hardware_interface::CallbackReturn::ERROR;
    }
    const std::string problem = parse_config(info_, config_);
    if (!problem.empty()) {
      RCLCPP_FATAL(logger_, "%s", problem.c_str());
      return hardware_interface::CallbackReturn::ERROR;
    }
    // The exported interfaces point into these vectors: this is their only resize
    const double unknown = std::numeric_limits<double>::quiet_NaN();
    hw_positions_.assign(config_.joints, unknown);
    hw_velocities_.assign(config_.joints, unknown);
    hw_commands_.assign(config_.joints, unknown);
    return hardware_interface::CallbackReturn::SUCCESS;
  }

  std::vector<hardware_interface::StateInterface> export_state_interfaces() override
  {
    std::vector<hardware_interface::StateInterface> interfaces;
    for (size_t i = 0; i < info_.joints.size(); i++) {
      interfaces.emplace_back(
        info_.joints[i].name, hardware_interface::HW_IF_POSITION, &hw_positions_[i]);
      interfaces.emplace_back(
        info_.joints[i].name, hardware_interface::HW_IF_VELOCITY, &hw_velocities_[i]);
    }
    return interfaces;
  }

  std::vector<hardware_interface::CommandInterface> export_command_interfaces() override
  {
    std::vector<hardware_interface::CommandInterface> interfaces;
    for (size_t i = 0; i < info_.joints.size(); i++) {
      interfaces.emplace_back(
        info_.joints[i].name, hardware_interface::HW_IF_POSITION, &hw_commands_[i]);
    }
    return interfaces;
  }

  hardware_interface::CallbackReturn on_configure(const rclcpp_lifecycle::State &) override
  {
    motion_enabled_ = false;
    if (!device_.open(config_)) {
      RCLCPP_ERROR(logger_, "Cannot open %s", config_.port.c_str());
      return hardware_interface::CallbackReturn::FAILURE;
    }
    return hardware_interface::CallbackReturn::SUCCESS;
  }

  hardware_interface::CallbackReturn on_activate(const rclcpp_lifecycle::State &) override
  {
    if (!device_.read()) {
      RCLCPP_ERROR(logger_, "No complete, finite measurement: not activating");
      return hardware_interface::CallbackReturn::FAILURE;
    }
    publish_state();
    targets_ = device_.positions();
    std::copy(targets_.begin(), targets_.end(), hw_commands_.begin());
    motion_enabled_ = true;
    return hardware_interface::CallbackReturn::SUCCESS;
  }

  hardware_interface::CallbackReturn on_deactivate(const rclcpp_lifecycle::State &) override
  {
    motion_enabled_ = false;
    return device_.request_stop() ? hardware_interface::CallbackReturn::SUCCESS
                                  : hardware_interface::CallbackReturn::ERROR;
  }

  hardware_interface::CallbackReturn on_cleanup(const rclcpp_lifecycle::State &) override
  {
    return release_device();
  }
  hardware_interface::CallbackReturn on_shutdown(const rclcpp_lifecycle::State &) override
  {
    return release_device();
  }
  hardware_interface::CallbackReturn on_error(const rclcpp_lifecycle::State &) override
  {
    return release_device();
  }

  hardware_interface::return_type read(
    const rclcpp::Time &, const rclcpp::Duration &) override
  {
    if (!device_.read()) {
      RCLCPP_ERROR(logger_, "No complete, finite encoder frame");
      return hardware_interface::return_type::ERROR;
    }
    publish_state();
    return hardware_interface::return_type::OK;
  }

  // Humble also calls write() while INACTIVE
  hardware_interface::return_type write(
    const rclcpp::Time &, const rclcpp::Duration &) override
  {
    if (!motion_enabled_) {
      return hardware_interface::return_type::OK;
    }
    for (size_t i = 0; i < targets_.size(); i++) {
      if (std::isfinite(hw_commands_[i])) {
        targets_[i] = hw_commands_[i];
      }
    }
    if (!device_.send(targets_)) {
      RCLCPP_ERROR(logger_, "Failed to send commands to hardware");
      return hardware_interface::return_type::ERROR;
    }
    return hardware_interface::return_type::OK;
  }

private:
  // Copies values, so the exported addresses stay valid
  void publish_state()
  {
    std::copy(device_.positions().begin(), device_.positions().end(), hw_positions_.begin());
    std::copy(device_.velocities().begin(), device_.velocities().end(), hw_velocities_.begin());
  }

  hardware_interface::CallbackReturn release_device()
  {
    motion_enabled_ = false;
    if (!device_.release()) {
      RCLCPP_ERROR(logger_, "Stop request or close failed: the device may still move");
      return hardware_interface::CallbackReturn::ERROR;
    }
    return hardware_interface::CallbackReturn::SUCCESS;
  }

  rclcpp::Logger logger_{rclcpp::get_logger("MyRobotHardware")};
  DeviceConfig config_;
  RobotDevice device_;
  bool motion_enabled_{false};
  std::vector<double> hw_positions_, hw_velocities_, hw_commands_;  // exported
  std::vector<double> targets_;  // last valid target of each joint
};

}  // namespace my_robot_driver

#include <pluginlib/class_list_macros.hpp>
PLUGINLIB_EXPORT_CLASS(my_robot_driver::MyRobotHardwareHumble,
                       hardware_interface::SystemInterface)
```

### Plugin registration (CMakeLists.txt addition)

```cmake
pluginlib_export_plugin_description_file(
  hardware_interface my_robot_hardware_plugin.xml)
```

### Plugin descriptor (my_robot_hardware_plugin.xml)

```xml
<library path="my_robot_driver">
  <class name="my_robot_driver/MyRobotHardware"
         type="my_robot_driver::MyRobotHardware"
         base_class_type="hardware_interface::SystemInterface">
    <description>Hardware interface for My Robot</description>
  </class>
</library>
```

`type` must be a class that the library exports. On Humble, build only the Humble source
file and set `type="my_robot_driver::MyRobotHardwareHumble"`; the `name` stays, and so does
the URDF. `MyRobotHardwareWithDiagnostics` needs its own `<class>` entry, and its name in the URDF.

**Hardware-layer joint limiters (not on Humble):** the controller manager can clamp joint
commands when a controller writes them and again in its update loop, before `write()`. The
read-only `controller_manager` parameter `enforce_command_limits` turns this on. Its default
is `false` on Jazzy (4.50.0) and `true` on Kilted (5.21.0), Lyrical (6.14.0) and Rolling
(6.15.0).

Not every command is limited:

- Only the `position`, `velocity`, `effort` and `acceleration` command interfaces of a
  joint are checked, and only against limits that you configured. GPIO commands and
  custom interface names pass through unchanged.
- The pass in the update loop covers only interfaces that a controller has claimed. It is
  skipped in a cycle where the limiter lock is taken.

The limits come from places that are easy to mix up:

- **URDF `<joint><limit>`** (the kinematic model) gives velocity and effort limits,
  and a position range only for `revolute` and `prismatic` joints. A `continuous`
  joint has no position range there.
- **`<param name="min">` / `<param name="max">` on a ros2_control command
  interface** are merged on top, taking the more restrictive value. This applies to
  continuous joints too: a continuous joint *with* position min/max gets a position
  clamp, one *without* them gets none (its velocity and effort limits still apply).
- **URDF `<safety_controller>`** adds soft limits. That joint then gets a soft limiter
  instead of the saturation limiter.
- **`<limits enable="false"/>`** inside a ros2_control `<joint>` (or one of its
  interfaces) drops that joint (or interface) from limiting; the default is enabled.

Check what is actually active in the startup log. The controller manager first prints
`Enforcing command limits is enabled...`, or `Enforcing command limits is disabled.
Command limits from URDF will be ignored.` Only if it is enabled, one of these lines
follows for each joint:

- `Using JointLimiter for joint '<name>'`: saturation limiter
- `Using SoftJointLimiter for joint '<name>'`: soft limiter
- `Joint limits are disabled for joint '<name>'`: no limiter

The first two also print the limits; a limit shown as `false` is not applied. The
limiter is software in the same process and only shapes commands; it is not an
independent safety device and does not replace drive limits, an e-stop or STO
(`references/safety-estop.md`).

```xml
<!-- URDF kinematic model: physical limits -->
<joint name="joint_1" type="revolute">
  <limit effort="100.0" velocity="2.0" lower="-3.2" upper="3.2"/>
  <!-- parent, child, axis ... -->
</joint>

<ros2_control name="MyRobotSystem" type="system">
  <hardware>
    <plugin>my_robot_driver/MyRobotHardware</plugin>
  </hardware>
  <joint name="joint_1">
    <command_interface name="position">
      <!-- merged with the URDF range; the more restrictive value wins -->
      <param name="min">-3.14</param>
      <param name="max">3.14</param>
    </command_interface>
    <state_interface name="position"/>
    <state_interface name="velocity"/>
    <!-- optional; enable="false" exempts this joint from the limiter -->
    <limits enable="true"/>
  </joint>
  <!-- hardware parameters and joint_2: see section 6 -->
</ros2_control>
```

## 3. Controller types and selection

The command interfaces below are common choices, not every valid one. The controller's
own documentation lists the valid combinations:
[JTC](https://control.ros.org/jazzy/doc/ros2_controllers/joint_trajectory_controller/doc/userdoc.html),
[PID](https://control.ros.org/jazzy/doc/ros2_controllers/pid_controller/doc/userdoc.html),
[admittance](https://control.ros.org/jazzy/doc/ros2_controllers/admittance_controller/doc/userdoc.html).

| Controller | Common command interfaces | Use case |
|---|---|---|
| `joint_trajectory_controller` | position, velocity or effort; also position with velocity | Smooth multi-joint trajectories |
| `forward_command_controller` | The one in `interface_name`, such as position, velocity or effort | Direct pass-through, simple control |
| `diff_drive_controller` | velocity | Differential drive mobile base |
| `joint_state_broadcaster` | (none — reads only) | Publish joint states for TF/visualization |
| `parallel_gripper_action_controller` | position, plus optional maximum velocity and effort | Parallel gripper, `control_msgs/action/ParallelGripperCommand` action (Jazzy+; replaces `gripper_action_controller`, see the migration below) |
| `pid_controller` | The one in `command_interface`, such as effort or velocity | PID control of joints or axes |
| `admittance_controller` | position, velocity or acceleration | Force-compliant manipulation |
| `mecanum_drive_controller` | velocity | Mecanum-wheel omnidirectional base (released since Humble) |
| `ackermann_steering_controller` | position/velocity | Ackermann-steered vehicles (released since Humble) |
| `bicycle_steering_controller` | position/velocity | Bicycle-model steered robots (released since Humble) |
| `tricycle_steering_controller` | position/velocity | Tricycle-steered mobile bases (released since Humble) |

### Controller configuration (YAML)

This file belongs to the robot of sections 2, 6 and 8: joints `joint_1` and `joint_2`, component `MyRobotSystem`.

```yaml
# my_robot_control/config/controllers.yaml
controller_manager:
  ros__parameters:
    update_rate: 500  # Hz — must match or exceed your control loop needs

    # Load the component, but do not configure or activate it (section 9).
    # The name is the one in <ros2_control name="...">. A component that is not
    # listed here, or is misspelled here, is activated at startup.
    hardware_components_initial_state:
      unconfigured:
        - MyRobotSystem

    joint_state_broadcaster:
      type: joint_state_broadcaster/JointStateBroadcaster

    arm_controller:
      type: joint_trajectory_controller/JointTrajectoryController

arm_controller:
  ros__parameters:
    joints:
      - joint_1
      - joint_2
    command_interfaces:
      - position
    state_interfaces:
      - position
      - velocity
    action_monitor_rate: 20.0
    allow_partial_joints_goal: false
    constraints:
      stopped_velocity_tolerance: 0.01
      goal_time: 1.0  # seconds, example value; 0.0 and negative values depend on the version
```

`goal_time` is how long the joints may take after the last trajectory point to come
within the goal tolerances; then the goal is aborted. Choose it from the settling time of
your robot. Two settings change their meaning with the `ros2_controllers` version:

| `goal_time` | Humble 2.54.1, Jazzy 4.43.1, Kilted 5.19.0 | Lyrical and Rolling 6.11.1 |
|---|---|---|
| `0.0` | waits without limit (the default) | no extra time (the default is `10.0`) |
| negative | rejected | waits without limit |

A positive `goal_time_tolerance` in an action goal overrides the parameter for that goal;
`-1` there is stored as `0.0`, with the meaning of `0.0` above. Any other negative value
is an error, and the goal then uses only the default tolerances. `cmd_timeout` is a
separate limit from the last point on: it makes the controller hold position, and is
ignored unless it is greater than `goal_time`, so always with a negative `goal_time` on
6.11.1. `action_execution_timeout` (Jazzy and Kilted here) counts from the start of the
trajectory. These limits end a command in software; none of them is a safety stop
(`references/safety-estop.md`).

#### Migration: gripper_action_controller to parallel_gripper_action_controller (Jazzy)

The table in section 1 shows which distro has which package. The old types are `position_controllers/GripperActionController` and `effort_controllers/GripperActionController`.

- The action type changes from `control_msgs/action/GripperCommand` to `control_msgs/action/ParallelGripperCommand`; action clients must be updated
- YAML change: `type: position_controllers/GripperActionController` -> `type: parallel_gripper_action_controller/GripperActionController`
- The new controller always requires the command interface `<joint>/position`. It also requires position and velocity **state** interfaces, which are its default
- `max_velocity_interface` and `max_effort_interface` are optional. Each names one more command interface that carries a limit next to the position command. The values come from the action goal, or from `max_velocity` and `max_effort`
- If your hardware has only an effort command interface, changing the controller type is not enough: the new controller cannot be activated without the position command. Check what your hardware exports before you migrate

## 4. Controller chaining and cascade control

Controller chaining lets one controller write into another, for example for cascade control. The inner controller derives from `ChainableControllerInterface` and exports **reference interfaces** that other controllers can write to. Humble has chaining too, but with a different API: `on_export_reference_interfaces()` over a `reference_interfaces_` vector, and `update_reference_from_subscribers()` without arguments. The example below does not compile there unchanged.

Example: a velocity PID controller that accepts references from a
joint_trajectory_controller. It is separate from the robot in the other sections, whose
joints take position commands: this one needs an `effort` command and a `velocity` state
interface per joint. Written against Jazzy 4.50.0 (control_toolbox 4.11.1);
the same calls compile on Kilted 5.21.0 (control_toolbox 5.11.1), Lyrical 6.14.0
(control_toolbox 6.5.0) and Rolling 6.15.0 (control_toolbox 6.6.0). That is a compile
check: the plugin was not loaded by pluginlib or run on a robot. Since 6.15.0 `auto_declare()` is deprecated;
`declare_parameter()` replaces it but throws when the parameter is already declared.

Name the anti-windup strategy: a default-constructed
`AntiWindupStrategy` is `UNDEFINED` in 4.11.1, so `Pid` rejects those gains and
`compute_command()` throws; from 5.11.1 on the default is `NONE`.

```cpp
#include <cmath>
#include <limits>
#include <memory>
#include <set>
#include <string>
#include <vector>

#include <control_toolbox/pid.hpp>
#include <controller_interface/chainable_controller_interface.hpp>
#include <hardware_interface/types/hardware_interface_type_values.hpp>
#include <pluginlib/class_list_macros.hpp>

namespace my_controllers
{

class VelocityPidController : public controller_interface::ChainableControllerInterface
{
public:
  controller_interface::CallbackReturn on_init() override
  {
    // Declare the parameter if needed, applying any supplied override.
    // An already-declared parameter must not be declared again.
    if (!get_node()->has_parameter("joints")) {
      get_node()->declare_parameter("joints", std::vector<std::string>());
    }
    return controller_interface::CallbackReturn::SUCCESS;
  }

  controller_interface::CallbackReturn on_configure(const rclcpp_lifecycle::State &) override
  {
    joint_names_.clear();
    pid_controllers_.clear();
    const auto joints = get_node()->get_parameter("joints").as_string_array();
    const std::set<std::string> unique(joints.begin(), joints.end());
    if (joints.empty() || unique.count("") != 0 || unique.size() != joints.size()) {
      RCLCPP_ERROR(get_node()->get_logger(),
                   "'joints' must name at least one joint, without empty or repeated names");
      return controller_interface::CallbackReturn::FAILURE;
    }
    joint_names_ = joints;
    // Explicit type: the default is UNDEFINED in control_toolbox 4.11.1 (Jazzy).
    control_toolbox::AntiWindupStrategy antiwindup;
    antiwindup.type = control_toolbox::AntiWindupStrategy::NONE;
    // Gains are hard-coded for brevity; load them from parameters in real code.
    for (size_t i = 0; i < joint_names_.size(); ++i) {
      pid_controllers_.emplace_back(2.0, 0.0, 0.0, 10.0, -10.0, antiwindup);
    }
    return controller_interface::CallbackReturn::SUCCESS;
  }

  // Reference values survive a deactivation, and controller_manager restarts an active
  // controller to change its chained mode: forget old references and PID history here.
  controller_interface::CallbackReturn on_activate(const rclcpp_lifecycle::State &) override
  {
    for (const auto & reference : ordered_exported_reference_interfaces_) {
      if (!reference->set_value(std::numeric_limits<double>::quiet_NaN())) {
        return controller_interface::CallbackReturn::FAILURE;  // an old reference may remain
      }
    }
    for (auto & pid : pid_controllers_) {
      pid.reset();
    }
    return controller_interface::CallbackReturn::SUCCESS;
  }

  // Reference interfaces: what upstream controllers write TO this controller.
  // Exported as "<this controller>/<joint>/velocity", e.g. "velocity_pid/joint_1/velocity";
  // the framework keeps them in ordered_exported_reference_interfaces_ in this order.
  // Values start as NaN, meaning "no reference yet".
  std::vector<hardware_interface::CommandInterface::SharedPtr>
  on_export_reference_interfaces_list() override
  {
    std::vector<hardware_interface::CommandInterface::SharedPtr> refs;
    for (const auto & joint : joint_names_) {
      refs.push_back(std::make_shared<hardware_interface::CommandInterface>(
        std::string(get_node()->get_name()) + "/" + joint, hardware_interface::HW_IF_VELOCITY));
    }
    return refs;
  }

  // State interfaces: what this controller reads (e.g., current velocity)
  controller_interface::InterfaceConfiguration state_interface_configuration() const override
  {
    controller_interface::InterfaceConfiguration config;
    config.type = controller_interface::interface_configuration_type::INDIVIDUAL;
    for (const auto & joint : joint_names_) {
      config.names.push_back(joint + "/velocity");
    }
    return config;
  }

  // Command interfaces: what this controller writes (e.g., effort to hardware)
  controller_interface::InterfaceConfiguration command_interface_configuration() const override
  {
    controller_interface::InterfaceConfiguration config;
    config.type = controller_interface::interface_configuration_type::INDIVIDUAL;
    for (const auto & joint : joint_names_) {
      config.names.push_back(joint + "/effort");
    }
    return config;
  }

  // References arrive only through the chain; there is no topic input
  controller_interface::return_type update_reference_from_subscribers(
    const rclcpp::Time &, const rclcpp::Duration &) override
  {
    return controller_interface::return_type::OK;
  }

  controller_interface::return_type update_and_write_commands(
    const rclcpp::Time &, const rclcpp::Duration & period) override
  {
    // Outside chained mode nobody supplies a reference. The PID needs a positive time
    // step: it repeats its last command for 0 and throws for a negative one.
    if (!is_in_chained_mode() || period.nanoseconds() <= 0) {
      return controller_interface::return_type::OK;  // write nothing
    }
    for (size_t i = 0; i < joint_names_.size(); ++i) {
      const auto ref = ordered_exported_reference_interfaces_[i]->get_optional<double>();
      const auto vel = state_interfaces_[i].get_optional<double>();
      if (!ref || !vel) {
        continue;  // not readable this cycle: write nothing for this joint
      }
      // Not finite when the reference or the state is not, or when the difference overflows
      const double error = *ref - *vel;
      if (!std::isfinite(error)) {
        continue;
      }
      // The Duration overload; the old computeCommand(error, uint64_t dt) took
      // nanoseconds and is deprecated in control_toolbox 4.x, removed in 5.x
      const double effort = pid_controllers_[i].compute_command(error, period);
      if (!std::isfinite(effort)) {  // e.g. the derivative of the error overflowed
        RCLCPP_WARN_THROTTLE(get_node()->get_logger(), *get_node()->get_clock(), 1000,
                             "PID output for %s is not finite, not written", joint_names_[i].c_str());
        continue;
      }
      if (!command_interfaces_[i].set_value(effort)) {
        RCLCPP_WARN_THROTTLE(get_node()->get_logger(), *get_node()->get_clock(), 1000,
                             "Command for %s not written this cycle", joint_names_[i].c_str());
      }
    }
    return controller_interface::return_type::OK;
  }

private:
  std::vector<std::string> joint_names_;
  std::vector<control_toolbox::Pid> pid_controllers_;
};

}  // namespace my_controllers

PLUGINLIB_EXPORT_CLASS(my_controllers::VelocityPidController,
                       controller_interface::ChainableControllerInterface)
```

> **Writing nothing is not a stop.** When this example skips a write, the previous
> effort stays in the command interface, and the hardware component gets it again on the
> next `write()`. That also happens when the upstream controller is deactivated and this
> one is no longer chained. Skipping does not clear the command, stop the joint or reach
> a safe state. Real hardware needs its own policy for that: how old a command may be, a
> watchdog, the safe state of the device and how errors are reported. Neither a zero
> effort nor an `ERROR` return is right for every robot, so the example picks none.
> With an integral gain, also decide when to reset the `Pid`: an integral that overflowed
> stays until `reset()`, which this example calls only on activation.

The class is only the core of a controller package. `controller_manager` finds it through
pluginlib, so the macro above needs a matching description file, exported for the
`controller_interface` package:

```xml
<library path="my_controllers">
  <class name="my_controllers/VelocityPidController"
         type="my_controllers::VelocityPidController"
         base_class_type="controller_interface::ChainableControllerInterface">
    <description>Velocity PID with chained references and effort output</description>
  </class>
</library>
```

```cmake
add_library(my_controllers SHARED src/velocity_pid_controller.cpp)
target_link_libraries(my_controllers PUBLIC
  control_toolbox::control_toolbox controller_interface::controller_interface
  hardware_interface::hardware_interface pluginlib::pluginlib)
pluginlib_export_plugin_description_file(controller_interface my_controllers.xml)
install(TARGETS my_controllers DESTINATION lib)
```

YAML configuration for chaining; `type` is the `name` in the description file:

```yaml
controller_manager:
  ros__parameters:
    update_rate: 1000

    velocity_pid:
      type: my_controllers/VelocityPidController

    trajectory_controller:
      type: joint_trajectory_controller/JointTrajectoryController

velocity_pid:
  ros__parameters:
    joints: [joint_1, joint_2]

trajectory_controller:
  ros__parameters:
    joints: [joint_1, joint_2]          # state interfaces are read from these joints
    # Chained command targets: claims velocity_pid/joint_1/velocity, ...
    command_joints: [velocity_pid/joint_1, velocity_pid/joint_2]
    command_interfaces: [velocity]      # an interface type, never a full interface path
    state_interfaces: [position, velocity]
    # Velocity-only commands go through the JTC PID: with every gain and
    # ff_velocity_scale at 0 (the default) the output is zero velocity.
    gains:
      joint_1: {p: 0.0, ff_velocity_scale: 1.0}
      joint_2: {p: 0.0, ff_velocity_scale: 1.0}
```

Activation order matters: activate the downstream controller (velocity_pid) before the upstream (trajectory_controller).
On its own, velocity_pid is active but not chained and writes nothing.

## 5. Hardware modularization

Split a robot into several `<ros2_control>` tags when subsystems use different devices or must be configured and activated separately.

```xml
<!-- Another robot: arm, mobile base and gripper on three devices (joint contents shortened) -->
<ros2_control name="ArmSystem" type="system">
  <hardware>
    <plugin>my_robot_driver/ArmHardware</plugin>
    <param name="can_interface">can0</param>
  </hardware>
  <joint name="shoulder">...</joint>
  <joint name="elbow">...</joint>
</ros2_control>

<ros2_control name="BaseSystem" type="system">
  <hardware>
    <plugin>my_robot_driver/BaseHardware</plugin>
    <param name="serial_port">/dev/ttyUSB0</param>
  </hardware>
  <joint name="left_wheel">...</joint>
  <joint name="right_wheel">...</joint>
</ros2_control>

<ros2_control name="GripperSystem" type="actuator">
  <hardware>
    <plugin>my_robot_driver/GripperHardware</plugin>
  </hardware>
  <joint name="gripper_finger">
    <command_interface name="position"/>
    <state_interface name="position"/>
  </joint>
</ros2_control>
```

Each component has its own lifecycle, and the controller manager calls `read()` and `write()` for each one. That is
separate management, not fault isolation. What still runs after one component fails depends on the configuration:

- **Controllers:** from Jazzy on, every controller that uses an interface of the failed component is deactivated as a
  whole, also for its joints on healthy components. On Humble it stays active (section 10).
- **Hardware groups** (Jazzy and later): components with the same `<group>` in `<hardware>` fail together. An error in
  one puts the others into error handling too. Humble has no groups.
- **The loop:** by default all components run one after another in the same control loop, so one slow `read()` delays
  all of them.
- **Transitions:** while one component is configured or activated, the controller manager reads and writes none of them;
  only a `detached` one (section 1) goes on by itself. Humble blocks the control loop; Jazzy and later skip these cycles
  while the controllers go on. A trajectory on another component then jumps ahead when the writes come back. Stop the
  motion of all components before you change the state of one.
- **The device:** a shared bus, power supply or e-stop circuit is shared whatever the URDF says.

Whether the arm may go on moving without the gripper is a decision for that robot. Test it for that configuration.

## 6. GPIO interface

This is a separate component for a digital I/O board, written for Jazzy and later like section 2. It looks up its
handles once in `on_configure()`; `read()` and `write()` then use them without waiting for a lock.

```cpp
#include <cmath>
#include <limits>

#include <hardware_interface/system_interface.hpp>
#include "rclcpp/rclcpp.hpp"

namespace my_robot_driver
{

// From your board library. Both return at once; false: the board did not answer.
bool read_inputs(bool & estop_active, bool & limit_switch_1);
bool write_outputs(bool led_red, bool led_green);

class GpioHardware : public hardware_interface::SystemInterface
{
public:
  hardware_interface::CallbackReturn on_configure(
    const rclcpp_lifecycle::State &) override
  {
    // <gpio name>/<interface name>, exactly as in the URDF below
    if (!has_state("digital_io/estop_active") || !has_state("digital_io/limit_switch_1") ||
        !has_command("digital_io/led_red") || !has_command("digital_io/led_green")) {
      RCLCPP_ERROR(get_logger(), "The <gpio> tag lacks an interface that this class uses");
      return hardware_interface::CallbackReturn::FAILURE;  // stays UNCONFIGURED
    }
    estop_active_ = get_state_interface_handle("digital_io/estop_active");
    limit_switch_1_ = get_state_interface_handle("digital_io/limit_switch_1");
    led_red_ = get_command_interface_handle("digital_io/led_red");
    led_green_ = get_command_interface_handle("digital_io/led_green");
    return hardware_interface::CallbackReturn::SUCCESS;
  }

  // ros2_control keeps the last command while the component is stopped. Forget it, so that
  // the outputs start off until a controller writes. Waiting is allowed here.
  hardware_interface::CallbackReturn on_activate(
    const rclcpp_lifecycle::State &) override
  {
    const double none = std::numeric_limits<double>::quiet_NaN();
    red_on_ = green_on_ = false;
    const bool cleared = set_command(led_red_, none, true) && set_command(led_green_, none, true);
    return cleared ? hardware_interface::CallbackReturn::SUCCESS
                   : hardware_interface::CallbackReturn::ERROR;
  }

  hardware_interface::return_type read(
    const rclcpp::Time &, const rclcpp::Duration &) override
  {
    bool estop = false;
    bool limit = false;
    const bool ok = read_inputs(estop, limit);
    // No answer: publish NaN ("unknown"), never a guessed 0.0
    const double unknown = std::numeric_limits<double>::quiet_NaN();
    const bool estop_set = set_state(estop_active_, ok ? (estop ? 1.0 : 0.0) : unknown, false);
    const bool limit_set = set_state(limit_switch_1_, ok ? (limit ? 1.0 : 0.0) : unknown, false);
    if (!estop_set || !limit_set) {
      // A handle was busy. It keeps its old value until a later read() succeeds.
      RCLCPP_WARN_THROTTLE(get_logger(), *get_clock(), 1000, "GPIO state not updated this cycle");
    }
    return ok ? hardware_interface::return_type::OK : hardware_interface::return_type::ERROR;
  }

  hardware_interface::return_type write(
    const rclcpp::Time &, const rclcpp::Duration &) override
  {
    update_output(led_red_, red_on_);
    update_output(led_green_, green_on_);
    return write_outputs(red_on_, green_on_) ? hardware_interface::return_type::OK
                                             : hardware_interface::return_type::ERROR;
  }

private:
  // A busy handle, or NaN because no controller has written since the activation: keep the last output.
  void update_output(
    const hardware_interface::CommandInterface::SharedPtr & handle, bool & on) const
  {
    double command = 0.0;
    if (get_command(handle, command, false) && std::isfinite(command)) {
      on = command > 0.5;
    }
  }

  hardware_interface::StateInterface::SharedPtr estop_active_, limit_switch_1_;
  hardware_interface::CommandInterface::SharedPtr led_red_, led_green_;
  bool red_on_{false}, green_on_{false};
};

}  // namespace my_robot_driver

#include <pluginlib/class_list_macros.hpp>
PLUGINLIB_EXPORT_CLASS(my_robot_driver::GpioHardware, hardware_interface::SystemInterface)
```

The matching tag. The class also needs its own `<class>` entry in the plugin descriptor of section 2. If you add the tag
to the robot of section 3, also list `GPIOSystem` under `hardware_components_initial_state`. Otherwise it is activated at
startup and writes to the board, also with `use_mock_hardware:=true`: that switch does not cover this tag.

```xml
<ros2_control name="GPIOSystem" type="system">
  <hardware>
    <plugin>my_robot_driver/GpioHardware</plugin>
  </hardware>
  <gpio name="digital_io">
    <command_interface name="led_red"/>
    <command_interface name="led_green"/>
    <state_interface name="estop_active"/>
    <state_interface name="limit_switch_1"/>
  </gpio>
</ros2_control>
```

- **States:** treat NaN as unknown, not as "released". A comparison such as `value > 0.5` is false for NaN. A state
  interface also does not say how old its value is, for example after a busy handle or after the component failed.
- **Read error:** subscribers of `~/gpio_states` (below) do not see that NaN. `read()` also returns ERROR, so the
  controller manager deactivates the controller before its next update: the topic stops, and its last message can still
  say "released". A subscriber needs its own limit on the age of the message. The component goes to UNCONFIGURED, because
  the default `on_error()` returns SUCCESS, and stays there until something configures it (section 10).
- **Outputs:** every activation starts with both outputs off. A controller that is still active writes its old command
  again (section 10). This class does not switch the outputs off when the component is deactivated or the process
  dies. What they do then is up to the board, so an output that can move or energize something needs a safe default and
  a timeout there.
- **E-stop:** `estop_active` only reports the button to software. It does not stop anything. The stop itself must work
  in hardware without this code (`references/safety-estop.md`).

To use the pins from ROS, load `gpio_command_controller` from the package `gpio_controllers`. It has topics and no
service: it subscribes to `~/commands` and publishes `~/gpio_states`, both `control_msgs/msg/DynamicInterfaceGroupValues`.

```yaml
controller_manager:
  ros__parameters:
    gpio_command_controller:
      type: gpio_controllers/GpioCommandController

gpio_command_controller:
  ros__parameters:
    gpios: [digital_io]
    command_interfaces:
      digital_io:
        interfaces: [led_red, led_green]
    state_interfaces:
      digital_io:
        interfaces: [estop_active, limit_switch_1]
```

### URDF integration

This is a fragment, not a robot model. Put it inside the `<robot>` element of your existing xacro file. That model must
already define the links and the joints `joint_1` and `joint_2`, with the same names and not of type `fixed`. From Jazzy
on, loading fails with `Joint '...' not found in URDF` if one is missing; Humble does not check this.

```xml
<!-- Inside <robot xmlns:xacro="http://www.ros.org/wiki/xacro" ...> of robot.urdf.xacro -->
<xacro:arg name="use_mock_hardware" default="true"/>

<ros2_control name="MyRobotSystem" type="system">
  <hardware>
    <xacro:if value="$(arg use_mock_hardware)">
      <plugin>mock_components/GenericSystem</plugin>
    </xacro:if>
    <xacro:unless value="$(arg use_mock_hardware)">
      <plugin>my_robot_driver/MyRobotHardware</plugin>
      <param name="serial_port">/dev/ttyUSB0</param>
      <param name="baud_rate">115200</param>
    </xacro:unless>
  </hardware>

  <joint name="joint_1">
    <command_interface name="position">
      <param name="min">-3.14</param>
      <param name="max">3.14</param>
    </command_interface>
    <state_interface name="position"/>
    <state_interface name="velocity"/>
  </joint>

  <joint name="joint_2">
    <command_interface name="position">
      <param name="min">-1.57</param>
      <param name="max">1.57</param>
    </command_interface>
    <state_interface name="position"/>
    <state_interface name="velocity"/>
  </joint>
</ros2_control>
```

Four names are easy to confuse: `MyRobotSystem` is the component (used in `ros2 control` commands and in the manager
parameters), `my_robot_driver/MyRobotHardware` the plugin, `my_robot_driver::MyRobotHardware` the C++ class, and
`arm_controller` a controller.

## 7. Serial, CAN, and EtherCAT communication patterns

These are driver sketches. They show how to report a failure and how not to take old
data for new. They do not replace the device manual, and none of them stops a robot
safely: that needs a device watchdog or a safety circuit (`references/safety-estop.md`).

### Serial protocol best practices

`Serial`, `FrameParser`, `Protocol` and `Frame` stand for your device code. The class
relies on this contract:

- `Serial::read_byte()` returns at once, with `std::nullopt` when no byte is waiting.
- `Serial::write()` returns the number of bytes the driver accepted, or a negative value.
- `encode_position_commands()` returns `std::nullopt` when it cannot encode the commands.
- The parser checks the checksum, and the device copies the request's sequence number
  into its answer.

```cpp
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <optional>
#include <thread>
#include <vector>

class SerialTransport
{
public:
  enum class WriteResult { kAccepted, kEncodeFailed, kWriteFailed, kPartialWrite };

  // Bounded synchronous polling: the calling thread waits here for up to about `timeout`.
  // Only the answer to `sequence` is returned.
  std::optional<Frame> read_reply(std::uint8_t sequence, std::chrono::microseconds timeout)
  {
    const auto deadline = std::chrono::steady_clock::now() + timeout;
    while (std::chrono::steady_clock::now() < deadline) {
      if (const auto byte = serial_.read_byte()) {
        parser_.feed(*byte);
        if (parser_.has_frame()) {
          Frame frame = parser_.extract_frame();
          if (frame.sequence == sequence) {
            return frame;
          }
          // The late answer to an earlier request: drop it and keep waiting
        }
      } else {
        std::this_thread::sleep_for(std::chrono::microseconds(100));  // Avoid a busy wait
      }
    }
    return std::nullopt;  // No answer to this request in time
  }

  // All joint commands in one frame
  WriteResult write_commands(const std::vector<double> & commands, std::uint8_t sequence)
  {
    const auto frame = protocol_.encode_position_commands(commands, sequence);
    if (!frame || frame->empty()) {
      return WriteResult::kEncodeFailed;  // Nothing was sent
    }
    const std::ptrdiff_t accepted = serial_.write(frame->data(), frame->size());
    if (accepted <= 0) {
      return WriteResult::kWriteFailed;  // No byte was accepted
    }
    return static_cast<std::size_t>(accepted) == frame->size() ?
      WriteResult::kAccepted : WriteResult::kPartialWrite;
  }

private:
  Serial serial_;
  FrameParser parser_;
  Protocol protocol_;
};
```

**Results:**

- `kAccepted` means that the driver took the bytes, not that the device received or
  executed the command.
- After `kPartialWrite` the device may hold half a frame. Do not simply send the frame
  again from the start: the device can read the new bytes as the rest of the old frame.
  Resynchronize as the protocol defines, for example with an idle gap or a break.

**Old answers:** a complete frame with a correct checksum can still be old.

- *Request and answer:* after a timeout, the rest of the old answer can arrive during the
  next call. The sequence number is what rejects it. Clearing the parser is not enough,
  because old bytes can also wait in the driver or on the wire. An 8-bit number repeats
  after 256 requests. A protocol without such a number cannot tell an old answer from a
  new one; keep that limit in the driver's documentation.
- *Continuous stream:* there is no request to match. Store the arrival time of each
  sample, read to the newest complete frame, and reject a sample older than the maximum
  age you allow. After an error, skip to the next frame start with a valid checksum.
- An answer that matches can still hold NaN or an impossible value. Check values separately.

**Timing discipline:**

- `read_byte()` does not block, but `read_reply()` does. The controller manager calls
  `read()` and `write()` once per cycle, so a 10 ms timeout can miss ten cycles at 1 kHz. The
  timeout is not a hard limit either: the sleep and the scheduler can end later.
- For a real-time loop, do the serial I/O in a separate non-real-time thread and hand over
  the newest sample (`references/realtime.md`). `read()` then never waits, but it still
  has to check the age of the sample and notice when the thread stops.
- A higher baud rate, shorter messages, or a lower update rate reduce the time per cycle.

### CAN bus pattern (SocketCAN)

Linux only, and classical CAN only: up to 8 data bytes. CAN FD needs `canfd_frame` and the
`CAN_RAW_FD_FRAMES` socket option.

```cpp
#include <linux/can.h>
#include <linux/can/raw.h>
#include <net/if.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <unistd.h>

#include <cerrno>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <string>

class CanBus
{
public:
  enum class ReadResult { kFrame, kNoData, kError };

  CanBus() = default;
  ~CanBus() { close(); }
  // One object owns the socket. Without this, a copy would close it a second time.
  CanBus(const CanBus &) = delete;
  CanBus & operator=(const CanBus &) = delete;

  // A second call closes the first socket
  bool init(const std::string & interface)
  {
    close();
    if (interface.empty() || interface.size() >= IFNAMSIZ) {
      return false;  // A shortened name could be another interface
    }
    sock_ = ::socket(PF_CAN, SOCK_RAW | SOCK_NONBLOCK | SOCK_CLOEXEC, CAN_RAW);
    if (sock_ < 0) {
      return false;
    }
    ifreq request{};
    std::memcpy(request.ifr_name, interface.c_str(), interface.size() + 1);
    sockaddr_can address{};
    address.can_family = AF_CAN;
    if (::ioctl(sock_, SIOCGIFINDEX, &request) < 0) {
      close();
      return false;
    }
    address.can_ifindex = request.ifr_ifindex;
    if (::bind(sock_, reinterpret_cast<const sockaddr *>(&address), sizeof(address)) < 0) {
      close();
      return false;
    }
    return true;
  }

  // length 0 sends a frame without data. A 29-bit id needs CAN_EFF_FLAG.
  // true: the frame was queued. It does not mean that a device received it.
  bool send(std::uint32_t id, const std::uint8_t * data, std::size_t length)
  {
    // size_t: with a uint8_t parameter, a length of 256 would arrive here as 0
    if (length > CAN_MAX_DLEN || (length > 0 && data == nullptr)) {
      return false;
    }
    can_frame frame{};
    frame.can_id = id;
    frame.can_dlc = static_cast<__u8>(length);
    if (length > 0) {
      std::memcpy(frame.data, data, length);
    }
    return ::write(sock_, &frame, sizeof(frame)) == static_cast<ssize_t>(sizeof(frame));
  }

  // `frame` changes only for kFrame
  ReadResult receive(can_frame & frame)
  {
    can_frame received{};
    const ssize_t count = ::read(sock_, &received, sizeof(received));
    if (count == static_cast<ssize_t>(sizeof(received))) {
      frame = received;
      return ReadResult::kFrame;
    }
    return count < 0 && errno == EAGAIN ? ReadResult::kNoData : ReadResult::kError;
  }

  void close()
  {
    if (sock_ >= 0) {
      ::close(sock_);
      sock_ = -1;
    }
  }

private:
  int sock_ = -1;
};
```

- `kNoData` is normal between frames. `kError` is not: the interface can be down or the
  socket closed.
- Linux reports an interface that is down only once. After that `receive()` returns
  `kNoData`, as on a quiet bus. `init()` also succeeds while the interface is down. So store
  the arrival time of the last frame of each `can_id`, and reject a value older than the
  maximum age you allow.
- The kernel queues frames, so one `receive()` returns the oldest. Read until `kNoData` to
  reach the newest, with a limit per cycle, and check `can_id` and `can_dlc` before you
  use the data.

### EtherCAT pattern (SOEM)

This example is for SOEM 2.0.0, a fixed line of slaves, and PDO data that starts and ends
on a byte boundary. Hot Connect, distributed clocks, mailbox (SDO) setup, overlapped and
packed mapping, and recovery of a lost slave are left out. SOEM 1.4.0 is different: its
header is `soem/ethercat.h`, `ecx_config_init()` has a second argument, and the global
`ec_*` functions and `ec_slave[]`, removed in 2.0.0, are the usual API. Do not mix the two.

```cpp
#include <net/if.h>
#include <soem/soem.h>  // SOEM 2.0.0

#include <cstddef>
#include <cstdint>
#include <cstring>
#include <optional>
#include <string>
#include <type_traits>
#include <utility>
#include <vector>

// EtherCAT process data is little-endian, and the code below copies the bytes unchanged
static_assert(__BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__, "add byte swapping for this host");

// One entry per slave in bus order, from the ESI file and the PDO assignment you use
struct ExpectedSlave
{
  std::uint32_t vendor_id;
  std::uint32_t product_code;
  std::uint32_t revision;
  std::uint32_t output_bytes;  // Master to slave, 0 = none
  std::uint32_t input_bytes;   // Slave to master, 0 = none
};

class EtherCATBus
{
public:
  enum class Exchange { kOk, kSendFailed, kNoFrame, kWrongWorkingCounter };

  explicit EtherCATBus(std::vector<ExpectedSlave> expected) : expected_(std::move(expected)) {}
  ~EtherCATBus() { close(); }
  EtherCATBus(const EtherCATBus &) = delete;
  EtherCATBus & operator=(const EtherCATBus &) = delete;

  // Ends in SAFE_OP: inputs are valid, and the slaves do not apply outputs yet
  bool init(const std::string & ifname)
  {
    close();
    if (expected_.empty() || ifname.empty() || ifname.size() >= IFNAMSIZ) {
      return false;
    }
    if (ecx_init(&context_, ifname.c_str()) <= 0) {
      ecx_close(&context_);  // A failed ecx_init() can leave its socket open
      return false;
    }
    open_ = true;
    if (!slaves_match() || !mapping_matches() || !reached(EC_STATE_SAFE_OP, 4 * EC_TIMEOUTSTATE)) {
      close();
      return false;
    }
    return true;
  }

  // First write outputs from a fresh measurement: they take effect in OP.
  // Can block for about two seconds.
  bool enter_operational()
  {
    // Slaves can refuse OP until they have received process data
    const Exchange first = exchange();
    if (first == Exchange::kSendFailed || first == Exchange::kNoFrame) {
      close();
      return false;
    }
    context_.slavelist[0].state = EC_STATE_OPERATIONAL;
    ecx_writestate(&context_, 0);
    for (int i = 0; i < 40; ++i) {
      exchange();
      if (reached(EC_STATE_OPERATIONAL, 50000)) {
        if (exchange() == Exchange::kOk) {
          return true;
        }
        break;
      }
    }
    close();
    return false;
  }

  // One send and one receive. Call it once per control cycle.
  Exchange exchange(int timeout_us = EC_TIMEOUTRET)
  {
    inputs_valid_ = false;
    if (!open_ || ecx_send_processdata(&context_) <= 0) {
      return Exchange::kSendFailed;
    }
    const int working_counter = ecx_receive_processdata(&context_, timeout_us);
    if (working_counter < 0) {
      return Exchange::kNoFrame;
    }
    if (working_counter != expected_working_counter_) {
      return Exchange::kWrongWorkingCounter;
    }
    inputs_valid_ = true;
    return Exchange::kOk;
  }

  // Slaves count from 1. Empty after a failed exchange or outside the slave's inputs.
  template<typename T>
  std::optional<T> read_input(std::size_t slave, std::size_t offset) const
  {
    if (!inputs_valid_ || slave < 1 || slave > expected_.size()) {
      return std::nullopt;
    }
    const ec_slavet & s = context_.slavelist[slave];
    if (!fits<T>(s.Ibytes, offset)) {
      return std::nullopt;
    }
    T value;
    std::memcpy(&value, s.inputs + offset, sizeof(T));  // The address may be unaligned
    return value;
  }

  // Changes the local copy only; the next exchange() sends it
  template<typename T>
  bool write_output(std::size_t slave, std::size_t offset, T value)
  {
    if (!open_ || slave < 1 || slave > expected_.size()) {
      return false;
    }
    const ec_slavet & s = context_.slavelist[slave];
    if (!fits<T>(s.Obytes, offset)) {
      return false;
    }
    std::memcpy(s.outputs + offset, &value, sizeof(T));
    return true;
  }

  // Requests INIT, so the slaves leave OP. This is not a stop: stop the drives first.
  void close()
  {
    if (open_) {
      context_.slavelist[0].state = EC_STATE_INIT;
      ecx_writestate(&context_, 0);
      ecx_close(&context_);
    }
    open_ = false;
    inputs_valid_ = false;
  }

private:
  template<typename T>
  static bool fits(std::size_t available, std::size_t offset)
  {
    static_assert(std::is_arithmetic_v<T> && !std::is_same_v<T, bool>, "use a plain number type");
    return offset <= available && sizeof(T) <= available - offset;  // offset + size could overflow
  }

  // Exact number, identity and order, checked before any process data is sent
  bool slaves_match()
  {
    if (ecx_config_init(&context_) <= 0 ||
      static_cast<std::size_t>(context_.slavecount) != expected_.size())
    {
      return false;
    }
    for (std::size_t i = 0; i < expected_.size(); ++i) {
      const ec_slavet & s = context_.slavelist[i + 1];  // Entry 0 stands for all slaves
      if (s.eep_man != expected_[i].vendor_id || s.eep_id != expected_[i].product_code ||
        s.eep_rev != expected_[i].revision)
      {
        return false;
      }
    }
    return true;
  }

  bool mapping_matches()
  {
    // Outputs, inputs, and at most one mailbox status byte per slave
    std::size_t capacity = expected_.size();
    for (const ExpectedSlave & e : expected_) {
      capacity += static_cast<std::size_t>(e.output_bytes) + e.input_bytes;
    }
    io_map_.assign(capacity, 0);
    const int mapped = ecx_config_map_group(&context_, io_map_.data(), 0);
    if (mapped <= 0 || static_cast<std::size_t>(mapped) > capacity) {
      return false;
    }
    for (std::size_t i = 0; i < expected_.size(); ++i) {
      const ec_slavet & s = context_.slavelist[i + 1];
      if (!region_matches(s.outputs, s.Obits, s.Ostartbit, expected_[i].output_bytes) ||
        !region_matches(s.inputs, s.Ibits, s.Istartbit, expected_[i].input_bytes))
      {
        return false;
      }
    }
    const ec_groupt & group = context_.grouplist[0];
    expected_working_counter_ = 2 * group.outputsWKC + group.inputsWKC;
    return expected_working_counter_ > 0;
  }

  // Whole bytes, the expected size, and inside io_map_
  bool region_matches(
    const std::uint8_t * start, std::uint32_t bits, std::uint8_t start_bit,
    std::uint32_t bytes) const
  {
    if (bits % 8 != 0 || bits / 8 != bytes) {
      return false;
    }
    if (bytes == 0) {
      return true;
    }
    const std::uint8_t * end = io_map_.data() + io_map_.size();
    return start_bit == 0 && start >= io_map_.data() && start < end &&
           bytes <= static_cast<std::size_t>(end - start);
  }

  bool reached(ec_state state, int timeout_us)
  {
    ecx_statecheck(&context_, 0, state, timeout_us);
    return context_.slavelist[0].state == state;  // Unlike the return value, has the error flag
  }

  std::vector<ExpectedSlave> expected_;
  std::vector<std::uint8_t> io_map_;
  ecx_contextt context_{};  // Large: do not put this object on the stack
  int expected_working_counter_ = 0;
  bool open_ = false;
  bool inputs_valid_ = false;
};
```

**IO map size:** `ecx_config_map_group()` takes a pointer but no size, and returns the size
only after mapping. A big fixed buffer is a guess. Here the size comes from the expected
slaves. In the 2.0.0 source the call computes addresses and does not access the buffer, so
a check before the first exchange is in time. This is how that version works, not a
documented promise. Check it again when you change the version.

**What the checks do not prove:**

- Two slaves of the same model, swapped on the cable, look equal. Give each one an alias
  address or compare serial numbers, and confirm on the machine which axis each one moves.
- Equal PDO sizes can hide a different PDO content. Compare the PDO assignment too, for
  example over SDO.
- A correct working counter means that the expected number of reads and writes took place.
  It does not prove which device answered, that a slave measured a new value, or that the
  machine is safe. Many devices offer a status word or a counter for this.
- `kOk` does not prove that the slaves are still in OP. In SAFE_OP the counter can be right
  while the outputs have no effect. Check the status word of the device in every cycle.
- `ecx_send_processdata()` does not report a broken link. It shows up as `kNoFrame` if no
  frame comes back, or as `kWrongWorkingCounter` if the break is further down the line.

**Integration with ros2_control:**

- `on_configure()`: call `init()`, then `exchange()` to check the inputs. The slaves stay in
  SAFE_OP. If a device does not count its outputs before OP, `exchange()` returns
  `kWrongWorkingCounter` here and the example gives no inputs; adapt that check to the device.
- `on_activate()`: call `exchange()` again, because the joints can have moved. Without `kOk`
  and a finite position for every joint, return `FAILURE`. Set the command interfaces and the
  outputs to these positions, and only then call `enter_operational()`. Zeros, or the command
  or outputs of an earlier activation, can be a real command. If the drive has an enable
  command, give it after OP is reached, and set both again from a new measurement just before
  it. Set `motion_enabled_`
  last. If `enter_operational()` or a later step fails, return `ERROR`, not `FAILURE`: the
  bus is closed or the slaves are in OP, so the component must be configured again.
- `on_deactivate()`: set `motion_enabled_` to false, write the stop outputs, and call
  `exchange()` until the status word confirms the stop. Set a time limit, and return `ERROR`
  when it ends. The device and its mode decide what a stop is: often a control word, or zero
  velocity in a velocity mode. In a position mode, 0 is a target. Not calling `write()` stops
  nothing: `read()` also runs while INACTIVE and sends the last outputs again. For the
  watchdog of the slave, that is normal traffic.
- `on_cleanup()`, `on_shutdown()`, `on_error()`: if the bus is open, stop in the same way, but
  in `on_error()` with one `exchange()` and no waiting. Then call `close()`, also when the
  stop failed, and report that failure (section 2). `close()` only requests INIT; what the
  drive does when it leaves OP depends on the device.
- `read()`: call `exchange()` once, then `read_input()`. If the result is not `kOk`,
  `read_input()` returns nothing, because the map can hold old or partly new data. Do not
  publish the last values as new; return `ERROR` or count the failure (section 10).
- `write()`: call only `write_output()`, only while `motion_enabled_` is true, and only with
  finite commands (section 2). The next
  `read()` sends the values, one cycle later. A second `exchange()` in `write()` would double
  the bus traffic.
- `init()` and `enter_operational()` can block for seconds: keep them out of `read()` and
  `write()`. In a transition they also hold up `read()` and `write()` of the other components
  (section 5), which does not stop their motion. They return only `false` and close the bus. To find the cause, log the step that
  failed, and before `close()` call `ecx_readstate()` and log `state` and `ALstatuscode` of
  each slave.
- `timeout_us` applies to each frame. A large map, or a slave without LRW support, needs
  several frames. The number of frames times `timeout_us` must stay below the control period.
  The default `EC_TIMEOUTRET` is 2 ms, which is two cycles at 1 kHz.
- In OP, keep the exchange running, or the watchdog of the slave can end OP. This needs
  steady timing; see `references/realtime.md` for PREEMPT_RT and CPU isolation.

## 8. Configuration and parameter loading

### Launch file for ros2_control

**Know what a start does.** As soon as `ros2_control_node` has the robot description, it loads every component and, by
default, configures and activates it. With a real plugin that opens the device and enables motion. This example starts
nothing on its own: it uses the mock plugin unless you say otherwise, `controllers.yaml` (section 3) keeps
`MyRobotSystem` unconfigured, and the spawner loads the controllers without activating them (`--inactive`).

```python
# my_robot_control/launch/control.launch.py
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch.substitutions import Command, LaunchConfiguration, PathJoinSubstitution
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterValue
from launch_ros.substitutions import FindPackageShare


def generate_launch_description():
    # value_type=str: otherwise launch tries to read the XML text as YAML
    robot_description = ParameterValue(
        Command([
            'xacro ',
            PathJoinSubstitution([
                FindPackageShare('my_robot_description'), 'urdf', 'robot.urdf.xacro']),
            ' use_mock_hardware:=', LaunchConfiguration('use_mock_hardware'),
        ]),
        value_type=str)

    controller_params = PathJoinSubstitution([
        FindPackageShare('my_robot_control'), 'config', 'controllers.yaml'])

    return LaunchDescription([
        # false selects the real plugin: read section 9 first
        DeclareLaunchArgument('use_mock_hardware', default_value='true'),
        # Publishes the URDF on the topic robot_description
        Node(
            package='robot_state_publisher',
            executable='robot_state_publisher',
            parameters=[{'robot_description': robot_description}],
            output='screen',
        ),
        Node(
            package='controller_manager',
            executable='ros2_control_node',
            parameters=[controller_params],
            # Humble subscribes to ~/robot_description; no effect on Jazzy and later
            remappings=[('~/robot_description', 'robot_description')],
            output='screen',
        ),
        Node(
            package='controller_manager',
            executable='spawner',
            arguments=['joint_state_broadcaster', 'arm_controller',
                       '--inactive',
                       '--controller-manager', 'controller_manager',
                       '--param-file', controller_params],
            output='screen',
        ),
    ])
```

How the controller manager gets the URDF:

| Distro (`ros2_control`) | Topic it subscribes to | `robot_description` as a parameter of `ros2_control_node` |
|---|---|---|
| Humble (2.54.4) | `~/robot_description`, that is `/controller_manager/robot_description` | Works, deprecated |
| Jazzy (4.50.0), Kilted (5.21.0), Lyrical (6.14.0), Rolling (6.15.0) | `robot_description` | Not supported: the manager keeps waiting for the topic |

**Namespace:** the names in this launch file are relative, so give all three nodes the same `namespace=`. Then change
the YAML keys to `/**/controller_manager` and `/**/arm_controller`. With the plain key the parameters do not reach a
namespaced controller manager. It then does not see `hardware_components_initial_state` and activates the hardware.
Also add `-c /<namespace>/controller_manager` to every `ros2 control` command of sections 9 and 10: without it they
address `/controller_manager`, which may belong to another robot.

## 9. Real hardware bring-up workflow

1. **Start with mock hardware.** The launch file of section 8 does this by default. Go through the staged start below
   with it, and check controllers and TF before touching real hardware.

2. **Implement the callbacks one by one** and test each with a test double of the device, its
   failures too (section 2). Then use the staged start with the real device. Begin with small,
   slow movements and have an emergency stop within reach.

3. **Tune update rate** — start low (100 Hz), increase until you hit
   serial/CAN bandwidth limits or jitter thresholds.

### Staged start

With the parameters and the spawner option of sections 3 and 8, starting the launch file only loads the plugin and runs
`on_init()`. An operator then takes one step at a time and looks at the result before the next one:

| Step | Command | What it does with the real plugin | Check before the next step |
|---|---|---|---|
| 1 | `ros2 control list_hardware_components` | Reads the state only | `MyRobotSystem` is `unconfigured`. If it is `active`, the initial state did not apply: stop here |
| 2 | `ros2 control set_hardware_component_state MyRobotSystem inactive` | `on_configure()` opens the device. `read()` runs from now on; on Humble `write()` runs too | Nothing moves |
| 3 | `ros2 control switch_controllers --activate joint_state_broadcaster` | Publishes the measured state | The values match the real robot, with the right sign and unit |
| 4 | `ros2 control set_hardware_component_state MyRobotSystem active` | `on_activate()` enables motion | The robot holds its position |
| 5 | `ros2 control switch_controllers --activate arm_controller` | The controller writes commands | No client sends a goal before you want one |

INACTIVE is not "off": the device is open and data is exchanged. Before step 4, clear the area, and test the e-stop and
the device's own timeout. A successful activation means only that the callbacks returned SUCCESS. It is not a
permission to move, and it says nothing about the independent safety chain.

To let a commissioned robot start by itself, remove the component from `hardware_components_initial_state` and
`--inactive` from the spawner. That is a decision for whoever is responsible for the robot.

## 10. Hardware error recovery patterns

### Transient vs fatal errors

Not all hardware errors are equal. Distinguish between transient (retry-safe) and
fatal (requires operator intervention) errors in `read()` and `write()`. Both section 2
classes go to ERROR on the first bad frame. `MyRobotHardware` (Jazzy and later) tolerates
only busy state handles. This `read()` replaces the one in that class, not in the Humble
class, which has no such count. It counts a failed measurement and a busy handle against
the same limit, `kMaxStaleCycles`:

```cpp
  hardware_interface::return_type read(
    const rclcpp::Time &, const rclcpp::Duration &) override
  {
    // A failed measurement leaves the state handles at their last published values
    return finish_read(device_.read() && publish_state(false));
  }
```

- Up to N stale cycles return OK. The controllers keep running on old state, so
  `write()` sends nothing in those cycles.
- Stale cycle N + 1 returns ERROR and `on_error()` gives up the device.
- Only a complete measurement that reached all handles ends the count: in `read()`, or in
  a successful `on_activate()`. A failed activation does not. A new connection in
  `on_configure()` starts at zero.

The count is in `read()` calls of this component, not in controller manager cycles: with
an `rw_rate` (Jazzy and later) the component is read less often. For a synchronous
component that is called periodically, the third stale cycle in a row (N = 2) comes
nominally 3 ms after the last fresh one at 1 kHz, and 30 ms after it for a 100 Hz
component under a 1 kHz controller manager. Jitter and overruns add to that: N is a count,
not a limit on the age of the feedback. How much stale state is acceptable is a per-system
decision.

A failed `write()` is not retried (in a synchronous component, section 2): the device may
hold a part of the frame.

### on_error() recovery strategy

`on_error()` must return quickly: no sleep, no reconnect loop. What it does and which state
follows is in section 2. What the controller manager does about the failed component
differs by distro:

| After the error | Humble (2.54.4) | Jazzy (4.50.0) and later |
|---|---|---|
| Controllers that use the component | **Stay active** and keep computing commands from the last state values | Deactivated in the same cycle |
| `/joint_states` | The active broadcaster goes on publishing the last values with new time stamps | Stops if the broadcaster uses this component |
| Other components | Not affected by this error | Those in the same hardware `<group>` go into error handling too |

**The component and the controllers recover separately.** A component that is configured again says nothing about the
commands: a controller that is still active needs no new message to repeat its old one.

**Humble** removes the interfaces of the component from the available list. This only blocks new claims and controller
switches. An active controller keeps its loaned interfaces, its stored command and its goal, and goes on writing.
The new `on_activate()` sets the commands to the measured position, but the next controller update overwrites them, and
`write()` sends the old target. That can be in the cycle of the activation. If someone has moved the robot in the
meantime, it moves back. `ros2 control list_hardware_interfaces` does not show the problem: it prints `[unclaimed]` for
every unavailable interface, also if a controller still holds it.

**Jazzy and later** (the same in 4.50.0, 5.21.0, 6.14.0 and 6.15.0): after a failed `read()` the controllers are
deactivated before the controller update of that cycle, after a failed `write()` at its end. The controller manager does
not activate them again; a supervisor of your own might. Two cases are not covered, and the controller stays active with
its old command as on Humble:

- It does not claim an interface of the failed component itself, for example because it writes only to the references of
  another controller.
- The component left ACTIVE through `set_hardware_component_state`, not through an error in `read()` or `write()`.

**Is the old command gone?** Deactivating a controller does not reset everything, and each controller does it differently:

| Controller | `on_deactivate()` | What is left |
|---|---|---|
| `forward_command_controller` | Clears its command buffer; `on_activate()` clears it again | The last value in the command interface |
| `joint_trajectory_controller` | Aborts the goal, drops the trajectory, and writes 0 to velocity, acceleration and effort commands | The last position command. `on_activate()` can take it as the position to hold, instead of the measured one (`set_last_command_interface_value_as_state_on_activation`, on by default) |
| `VelocityPidController` (section 4) | Nothing | The last effort in the command interface. References and PID history go only in `on_activate()` |

So `on_activate()` of the hardware has to set every command from a fresh measurement, as both classes in section 2 do,
and it has to run before the controller is activated. For any other controller, read its `on_deactivate()` and
`on_activate()`. Cancelling a goal is not enough either: `joint_trajectory_controller` stays active and holds a position
from the last state it read, which can be the one from before the error.

First look at the state. These commands change nothing:

```bash
ros2 control list_hardware_components
ros2 control list_controllers
```

**Before you change any state**, check these points on the robot. Which stop or safe state is right depends on the
robot; ros2_control does not know it:

- An independent motion inhibit is on, for example STO or a drive enable that this process does not control, and it
  stays on during the whole recovery. A lifecycle state is not an inhibit.
- The robot has really stopped, with all its components (section 5, transitions). Look at the robot, not at
  `/joint_states`.
- The state of the downstream watchdog, drives and safety chain is known.
- The cause is found and removed.
- Which controllers are still active (`list_controllers`), also those that write to another controller.
- Goals are cancelled, and the clients and publishers that could send them again are stopped: a planner, a navigation
  stack, a script.
- It is clear who may send commands after the restart, and it is only one source.

Do not set the component from `unconfigured` to `active`: this configures and activates it in one call, with no time to
check or deactivate a controller in between. Where a restart is needed, stop `ros2_control_node` and use the whole staged
start of section 9, from the launch file on. For a `finalized` component this is the only way.

**Jazzy and later:** check with `list_controllers` that `arm_controller` and every other controller that commands the
component, directly or through another controller, is `inactive`. Deactivate the ones that are not. The controller manager
rejects this for a controller that writes to the references of a deactivated one, and for a controller that commands a
component which is `unconfigured`: then a restart is needed. Otherwise continue with steps 2 to 5 of the staged start,
one at a time.

**Humble:** `arm_controller` is still active, and you cannot deactivate it yet: while the component is unconfigured, its
command interfaces are not available, and the controller manager rejects
`ros2 control switch_controllers --deactivate arm_controller`. Choose one of these:

- Restart. This is the simpler way: the new process starts without the old controllers and goals. Clients can still send
  new ones.
- Without a restart, and only if your driver sends no motion command before `on_activate()` (Humble also calls `write()`
  while INACTIVE, and the active controller still writes its old command): take step 2, deactivate `arm_controller` and
  every other controller that commands the component, directly or through another controller (a chain in one call), check
  with `list_controllers` that all of them are `inactive`, then take steps 4 and 5.

**Before you release the motion inhibit**, all of this has to be true:

- There is a new valid measurement from after the restart, and it matches the real robot.
- The command equals that measurement. For `joint_trajectory_controller`, compare `reference` and `feedback` in
  `/arm_controller/controller_state`.
- An operator, or a supervisor that owns this decision, gives a new explicit approval for motion. An approval from before
  the error does not count.

If your device cannot be activated with the inhibit on, step 4 can already move the robot. Before it, check the new
measurement (step 3), check that every controller that commands the component is `inactive`, and get the approval.

This part comes from reading the ros2_control and ros2_controllers sources. The Humble case was also run with the
section 2 class, a fake device and a model of the controller, not with ROS or a robot.

### Resource leak prevention

The `RobotDevice` destructor of section 2 also calls `release()`, but it cannot report a
failure, so the lifecycle callbacks are the normal way out.

**What the destructor does and does not cover.** Sending a stop request before the
device is closed is good shutdown hygiene — it covers normal teardown and some
exceptional unwind paths. It is **not** a crash safety net:

- **SIGKILL and power loss:** the destructor does not run.
- **Segmentation faults and other abnormal terminations:** destructor
  execution is not guaranteed.
- Communication loss between the process and the hardware makes any
  process-side command moot.

Actual crash safety must live **downstream of the process**: a command
timeout in the motor controller or vendor firmware (no fresh command → stop),
a heartbeat/watchdog that gates motion (see `references/safety-estop.md` —
no heartbeat, no motion), a hardware failsafe/STO input, and a hardware
e-stop chain. Treat the process-side cleanup as hygiene, and verify the
downstream failsafe with a deliberate kill test: `kill -9` the control
process and confirm the actuators stop. **This test moves a real robot if
the failsafe is broken** — it is a commissioning test performed by an
operator, never an automated step for CI or an AI agent to run on hardware.
Validate the behavior in simulation/HIL first; on the real robot, put the
platform on a stand or in a cage (wheels/legs off the ground), apply speed
and torque limits, and keep the physical e-stop in hand.

## 11. Common failures and fixes

| Symptom | Cause | Fix |
|---|---|---|
| Controller manager fails to load HW interface | Plugin not registered or not installed | Check `pluginlib_export_plugin_description_file`, rebuild, `source install/setup.bash` |
| `command_interface not found` | Joint or interface name differs between URDF and controller parameters | Use exactly the same names in both; a joint in `<ros2_control>` must also be a joint of the robot model |
| Controller cannot be activated: its hardware is not active | Hardware component still UNCONFIGURED/INACTIVE (`hardware_components_initial_state`) or sent there by an error | Look with `ros2 control list_hardware_components`. After a start, continue with the staged start (section 9); after an error, go through the checks in section 10 first. Controller state commands do not change hardware state |
| Hardware is active right after the start | The component is missing or misspelled in `hardware_components_initial_state`, or the YAML key does not match a namespaced controller manager | Use the `<ros2_control name="...">` value; with a namespace use the key `/**/controller_manager` (section 8) |
| Controller manager waits for `robot_description` | No `robot_state_publisher`, another namespace, or the missing remapping on Humble | Compare with the launch file in section 8 |
| Jitter in control loop | `read()` or `write()` takes too long, or the update thread runs late | Measure first. From Jazzy on, the `controller_manager` diagnostics report the periodicity of the manager and the execution time of each hardware component. Humble 2.54.4 does not have them: time `read()` and `write()` yourself or trace (`references/debugging.md`). Then move slow I/O to a thread. `ros2 control list_hardware_interfaces` shows interfaces, not timing |
| Robot jumps on activation | Initial command is 0.0, NaN or an incomplete measurement, not the current position; or a controller that is still active writes its old command (section 10) | In `on_activate`, read one fresh frame, check that every joint has a finite value, then set each command and the driver's targets to it (section 2, both classes); no valid measurement -> return FAILURE |
| Emergency stop doesn't work | The stop depends on this process, or `write()` still repeats the last target | Neither `write()` nor `on_deactivate()` is an emergency stop: that needs its own hardware chain and a watchdog downstream of the process (`references/safety-estop.md`). In the driver, send nothing while `motion_enabled_` is false, and use the stop request that fits the device and its control mode; for a position interface 0 is a target position, not a stop |
| Permission denied on serial port | User not in dialout group | `sudo usermod -aG dialout $USER`, re-login |
| Controller chain activation fails | Downstream controller not activated before upstream | Activate in dependency order: hardware -> downstream controller -> upstream controller |
| EtherCAT slave not reaching OP state | No process data before the OP request, wrong PDO mapping, or a late cycle | Exchange process data before and during the request, log the AL status code of each slave before the example closes the bus (section 7), compare the PDO sizes with the ESI file, check the cycle timing |
| GPIO values not updating | Handle looked up with another name, or `set_state()` returned false | Use the exact URDF name `gpio_name/interface_name` (e.g. `digital_io/estop_active`) in `on_configure()`, and check the return value (section 6) |
