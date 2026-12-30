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
| **Actuator** | Single-joint mechanisms (Smart motors, simple grippers) | Read/writes to a single joint. The manager will span an instance per joint. Best for independent motors (e.g., individual PWM/Dir pins). |
| **Sensor** | Read-only hardware (IMUs, force-torque sensors) | Only exports StateInterfaces. Cannot accept commands. |

**When to use which?**

- Use **System** for 95% of real-world robots. Even if you have 6 independent serial motors, mapping them as a single System plugin often reduces thread contention and simplifies port management compared to 6 Actuator plugins fighting for USB access.
- Use **Actuator** only if each motor is truly independent (e.g., driven by separate GPIO pins) and you want maximum modularity.
- Use **Sensor** for dedicated measurement devices that don't belong to a specific actuator.

### ros2_control API: distro comparison

| Feature | Humble (2.x) | Jazzy (4.x) | Kilted (5.x) |
|---|---|---|---|
| Interface export | Manual `export_state_interfaces()` / `export_command_interfaces()` override required | **Auto-generated** from `<ros2_control>` URDF tag; override `on_export_*_interfaces()` only for extras | Auto-generated (same as Jazzy) |
| Interface memory | Manual `std::vector<double>` allocation | Framework-managed; use `set_state()` / `get_state()` / `set_command()` / `get_command()` | Framework-managed (same as Jazzy) |
| Interface data types | `double` only | `double`, `bool` + `float32`, `uint8/16/32`, `int8/16/32` | Same expanded types as Jazzy |
| Interface maps | N/A (manual vectors) | `joint_state_interfaces_`, `joint_command_interfaces_`, `sensor_state_interfaces_`, `gpio_command_interfaces_` | Same maps |
| `on_init()` signature | `on_init(const HardwareInfo & info)` | Humble form deprecated (4.50.0); use `on_init(const HardwareComponentInterfaceParams & params)` | **Changed**: `on_init(const HardwareComponentInterfaceParams & params)` — access `HardwareInfo` via `params.hardware_info` |
| Controller `init()` | `init()` (no args) | `init(const ControllerInterfaceParams & params)` (Humble form deprecated) | `init(const ControllerInterfaceParams & params)` (Humble form removed) |
| Lifecycle state methods | `get_state()` / `set_state()` | **Renamed**: `get_lifecycle_state()` / `set_lifecycle_state()` | Same as Jazzy |
| Handle value access | `get_value()` / `set_value()` | `get_optional()` returns `std::optional<T>`; `set_value()` returns `bool` | Same as Jazzy |
| Gripper controller | `gripper_action_controller` | **Replaced**: `parallel_gripper_action_controller` | `gripper_controllers` package removed; use `parallel_gripper_action_controller` |
| Hardware-layer joint limiters | Not available | Available (4.28+), off by default (`enforce_command_limits: false`) | **On by default** (`enforce_command_limits: true`; also Lyrical/Rolling 6.14) |
| Async hardware scheduling | Not available | Not available | `synchronized` and `detached` policies |

**Migration path:**

- **Humble → Jazzy**: Remove `export_*_interfaces()` overrides, delete manual `std::vector<double>` members, switch to `set_state()`/`get_command()` helpers, rename `get_state()`→`get_lifecycle_state()` for lifecycle methods
- **Jazzy → Kilted**: Update `on_init()` to accept `HardwareComponentInterfaceParams`, replace `thread_priority` with `async_params`
- **Kilted → ros2_control 6.12+ (Lyrical at 6.14.0, Rolling at 6.15.0)**: the deprecated manual export overrides and the `double*` handle constructor are gone; code that still overrides them no longer compiles (see the 6.12 note below)

## 2. Writing a hardware interface plugin

### System interface (Jazzy 4.x API)

Written against Jazzy 4.50.0; the same signatures compile on Kilted 5.21.0 and
Lyrical/Rolling 6.14.0, where the `on_init(const HardwareInfo &)` overload is gone.

In Jazzy, Command-/StateInterfaces are **automatically created and exported** by the
framework based on the `<ros2_control>` URDF tag. You no longer need to override
`export_state_interfaces()` / `export_command_interfaces()` or manage memory manually.

The framework provides maps to access interfaces:

- `joint_state_interfaces_` / `joint_command_interfaces_` — keyed by fully qualified name;
  these are `std::unordered_map`s, so iterating them does not follow URDF joint order
- `sensor_state_interfaces_` / `gpio_command_interfaces_` — for sensors and GPIO

> **Kilted (5.x) changes to hardware/controller interfaces:**
>
> - **Struct-based controller constructors:** Controllers now receive a `ControllerInterfaceParams` struct instead of individual arguments. Custom controllers must update their constructors accordingly.
> - **Handle copy/move deleted:** `CommandInterface` and `StateInterface` handles can no longer be copied or moved. Store them by reference or pointer; passing by value will not compile.
> - **Multiple data type support:** Interfaces are no longer limited to `double`. The framework supports additional data types (e.g., `bool`, `int`), enabling richer GPIO and sensor modeling without encoding everything as a `double`.

**ros2_control 6.12 (2026-10-07; Lyrical ships 6.14.0, Rolling 6.15.0):**
ros-controls/ros2_control #3610 removed the deprecated `export_state_interfaces()` /
`export_command_interfaces()` overrides and the `Handle(prefix, interface, double*)`
constructor; 6.11 still carries them. Code that still overrides them fails to compile
(`marked 'override', but does not override`); Jazzy 4.49 and Kilted 5.19 still compile
them with deprecation warnings. When one package must build on Humble and on 6.x,
detect the API at configure time (compile a probe that overrides
`on_export_state_interfaces()`) rather than comparing version numbers;
`scripts/create_package.py --type hardware_interface` does this.

```cpp
#include <cmath>
#include <string>
#include <vector>

#include <hardware_interface/system_interface.hpp>
#include <hardware_interface/types/hardware_interface_type_values.hpp>
#include "rclcpp/rclcpp.hpp"
// Your device protocol library: SerialPort, open_serial(), read_encoders(),
// send_commands(), send_stop_request().
#include "my_robot_driver/serial_protocol.hpp"

namespace my_robot_driver
{

class MyRobotHardware : public hardware_interface::SystemInterface
{
public:
  // Called once at startup — parse URDF, validate config. No device access here.
  hardware_interface::CallbackReturn on_init(
    const hardware_interface::HardwareComponentInterfaceParams & params) override
  {
    if (hardware_interface::SystemInterface::on_init(params) !=
        hardware_interface::CallbackReturn::SUCCESS)
    {
      return hardware_interface::CallbackReturn::ERROR;
    }

    // Extract parameters from URDF <hardware><param>
    // The base class filled info_ (params.hardware_info) and the interface maps
    auto it_port = info_.hardware_parameters.find("serial_port");
    auto it_baud = info_.hardware_parameters.find("baud_rate");
    if (it_port == info_.hardware_parameters.end() ||
        it_baud == info_.hardware_parameters.end()) {
      RCLCPP_FATAL(get_logger(), "Missing required <param> in URDF: serial_port, baud_rate");
      return hardware_interface::CallbackReturn::ERROR;
    }
    port_ = it_port->second;
    try {
      baud_ = std::stoi(it_baud->second);
    } catch (const std::exception & e) {
      RCLCPP_FATAL(get_logger(), "Invalid baud_rate '%s': %s",
                   it_baud->second.c_str(), e.what());
      return hardware_interface::CallbackReturn::ERROR;
    }

    // Validate joint configuration from URDF
    for (const auto & joint : info_.joints) {
      if (joint.command_interfaces.size() != 1 ||
          joint.command_interfaces[0].name != hardware_interface::HW_IF_POSITION ||
          joint.state_interfaces.size() != 2 ||
          joint.state_interfaces[0].name != hardware_interface::HW_IF_POSITION ||
          joint.state_interfaces[1].name != hardware_interface::HW_IF_VELOCITY) {
        RCLCPP_FATAL(get_logger(),
                     "Joint '%s' needs a position command and position, velocity states",
                     joint.name.c_str());
        return hardware_interface::CallbackReturn::ERROR;
      }
    }

    // No need to allocate std::vector<double> for states/commands —
    // the framework manages interface memory in Jazzy 4.x

    return hardware_interface::CallbackReturn::SUCCESS;
  }

  // NOTE: export_state_interfaces() and export_command_interfaces() are
  // NO LONGER needed in Jazzy 4.x. The framework auto-generates them
  // from the <ros2_control> URDF tag.
  //
  // To ADD custom interfaces beyond what the URDF defines (e.g., internal
  // temperature, bus voltage), override on_export_state_interfaces():
  //
  //   std::vector<hardware_interface::StateInterface::ConstSharedPtr>
  //   on_export_state_interfaces() override {
  //     auto interfaces = SystemInterface::on_export_state_interfaces();
  //     interfaces.push_back(std::make_shared<StateInterface>(
  //         info_.joints[0].name, "temperature", &temperature_value_));
  //     return interfaces;
  //   }
  //
  // The base class implementation returns the auto-generated interfaces.
  // Your override should call the base and extend, not replace.

  // Open the device and cache interface handles. The device stays open from
  // configure to cleanup, because read() also runs while INACTIVE.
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
    hw_positions_.assign(info_.joints.size(), 0.0);
    hw_velocities_.assign(info_.joints.size(), 0.0);
    hw_commands_.assign(info_.joints.size(), 0.0);

    if (!serial_.is_open()) {
      serial_ = open_serial(port_, baud_);
    }
    if (!serial_.is_open()) {
      RCLCPP_ERROR(get_logger(), "Cannot open %s", port_.c_str());
      return hardware_interface::CallbackReturn::FAILURE;  // stays UNCONFIGURED
    }
    last_read_ok_ = false;
    motion_enabled_ = false;
    return hardware_interface::CallbackReturn::SUCCESS;
  }

  // Close the device. Shutdown does not pass through on_cleanup(), so
  // on_shutdown() closes it too.
  hardware_interface::CallbackReturn on_cleanup(
    const rclcpp_lifecycle::State &) override
  {
    motion_enabled_ = false;
    serial_.close();
    return hardware_interface::CallbackReturn::SUCCESS;
  }

  hardware_interface::CallbackReturn on_shutdown(
    const rclcpp_lifecycle::State &) override
  {
    motion_enabled_ = false;
    serial_.close();
    return hardware_interface::CallbackReturn::SUCCESS;
  }

  // Enable motion, starting from a fresh measurement
  hardware_interface::CallbackReturn on_activate(
    const rclcpp_lifecycle::State &) override
  {
    // Commands start at the measured position, never 0 or NaN, to prevent
    // jumps on activation. No valid measurement -> FAILURE: the component
    // stays INACTIVE and activation can be retried.
    if (!read_encoders(serial_, hw_positions_, hw_velocities_)) {
      RCLCPP_ERROR(get_logger(), "No valid measurement — not activating");
      return hardware_interface::CallbackReturn::FAILURE;
    }
    for (size_t i = 0; i < hw_commands_.size(); i++) {
      hw_commands_[i] = hw_positions_[i];
      // Not the real-time path: waiting for the handle lock is allowed here
      if (!set_command(position_commands_[i], hw_commands_[i], true) ||
          !set_state(position_states_[i], hw_positions_[i], true) ||
          !set_state(velocity_states_[i], hw_velocities_[i], true)) {
        return hardware_interface::CallbackReturn::ERROR;
      }
    }
    last_read_ok_ = true;
    motion_enabled_ = true;
    return hardware_interface::CallbackReturn::SUCCESS;
  }

  // Disable motion. The device stays open (read() keeps running while
  // INACTIVE). Whether the device also needs an explicit stop request here
  // depends on its protocol.
  hardware_interface::CallbackReturn on_deactivate(
    const rclcpp_lifecycle::State &) override
  {
    motion_enabled_ = false;
    return hardware_interface::CallbackReturn::SUCCESS;
  }

  // Called when read()/write() or a transition returned ERROR. SUCCESS goes
  // straight to UNCONFIGURED without on_cleanup(), so close the device here;
  // the next on_configure() opens it again. Never sleep or reconnect here.
  hardware_interface::CallbackReturn on_error(
    const rclcpp_lifecycle::State &) override
  {
    motion_enabled_ = false;
    last_read_ok_ = false;
    if (serial_.is_open()) {
      send_stop_request(serial_);  // non-blocking; the device's own timeout is the real stop
      serial_.close();
    }
    return hardware_interface::CallbackReturn::SUCCESS;
  }

  // Called at controller_manager frequency (ACTIVE and INACTIVE) — READ from hardware
  hardware_interface::return_type read(
    const rclcpp::Time &, const rclcpp::Duration &) override
  {
    // Read encoder data from serial/CAN/EtherCAT into preallocated buffers
    if (!read_encoders(serial_, hw_positions_, hw_velocities_)) {
      last_read_ok_ = false;
      RCLCPP_ERROR_THROTTLE(get_logger(), *get_clock(), 1000,
                            "Failed to read encoder data");
      return hardware_interface::return_type::ERROR;
    }
    last_read_ok_ = true;

    // Publish through the cached handles, in URDF order, without waiting.
    // A false return means the handle was busy this cycle and keeps its
    // previous value; it is not a hardware error.
    for (size_t i = 0; i < hw_positions_.size(); i++) {
      set_state(position_states_[i], hw_positions_[i], false);
      set_state(velocity_states_[i], hw_velocities_[i], false);
    }
    return hardware_interface::return_type::OK;
  }

  // Called at controller_manager frequency — WRITE to hardware
  hardware_interface::return_type write(
    const rclcpp::Time &, const rclcpp::Duration &) override
  {
    // Humble calls write() in INACTIVE too; Jazzy+ only in ACTIVE. Without
    // motion enabled or a valid measurement this cycle, send nothing.
    if (!motion_enabled_ || !last_read_ok_) {
      return hardware_interface::return_type::OK;
    }
    for (size_t i = 0; i < hw_commands_.size(); i++) {
      double command = 0.0;
      if (!get_command(position_commands_[i], command, false)) {
        continue;  // handle busy this cycle: keep the last valid command
      }
      if (!std::isfinite(command)) {
        continue;  // NaN until a controller writes: not a target
      }
      hw_commands_[i] = command;
    }
    // Slot i of the device frame is info_.joints[i]
    if (!send_commands(serial_, hw_commands_)) {
      RCLCPP_ERROR_THROTTLE(get_logger(), *get_clock(), 1000,
                            "Failed to send commands to hardware");
      return hardware_interface::return_type::ERROR;
    }
    return hardware_interface::return_type::OK;
  }

private:
  std::string port_;
  int baud_{0};
  SerialPort serial_;
  bool motion_enabled_{false};
  bool last_read_ok_{false};
  std::vector<hardware_interface::StateInterface::SharedPtr> position_states_;
  std::vector<hardware_interface::StateInterface::SharedPtr> velocity_states_;
  std::vector<hardware_interface::CommandInterface::SharedPtr> position_commands_;
  std::vector<double> hw_positions_, hw_velocities_, hw_commands_;
};

}  // namespace my_robot_driver

#include <pluginlib/class_list_macros.hpp>
PLUGINLIB_EXPORT_CLASS(my_robot_driver::MyRobotHardware,
                       hardware_interface::SystemInterface)
```

> **Lifecycle and real-time notes for the example above.** The device is opened
> in `on_configure()` and closed in `on_cleanup()` / `on_error()`, because Jazzy+
> calls `read()` in INACTIVE as well as ACTIVE (and Humble also calls `write()` in
> INACTIVE); `on_activate()` / `on_deactivate()` only switch motion on and off. The
> string helpers `set_state(name, value)` / `get_command(name)` look the handle up
> by name on every call and are documented upstream as not real-time safe, so
> `read()` / `write()` use the handles cached in `on_configure()` with
> `wait = false`; a `false` return means the value was not exchanged this cycle,
> not an error. Command interfaces start as NaN until a controller writes them:
> `write()` treats a non-finite command as "no target" and keeps the last valid
> one. When `on_error()` returns SUCCESS the component goes to UNCONFIGURED
> without `on_cleanup()`; it does not resume by itself (section 10).

### Humble (2.x) compatibility

If targeting Humble, you must still manually override `export_state_interfaces()` and
`export_command_interfaces()` and manage your own `std::vector<double>` for storage:

```cpp
// Humble 2.x — manual interface export (not needed in Jazzy 4.x)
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
// Also store: std::vector<double> hw_positions_, hw_velocities_, hw_commands_;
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

**Hardware-layer joint limiters (Jazzy 4.28+; on by default from Kilted):** the
controller manager can clamp every command in its update loop, before `write()`,
with a saturation limiter per joint. Whether it does is the read-only
`controller_manager` parameter `enforce_command_limits`: `false` by default on Jazzy
(4.50.0), `true` on Kilted (5.21.0) and Lyrical/Rolling (6.14.0); Humble has no
hardware-layer limiter. The limits come from three places that are easy to mix up:

- **URDF `<joint><limit>`** (the kinematic model) gives velocity and effort limits,
  and a position range only for `revolute` and `prismatic` joints. A `continuous`
  joint has no position range there.
- **`<param name="min">` / `<param name="max">` on a ros2_control command
  interface** are merged on top, taking the more restrictive value. This applies to
  continuous joints too: a continuous joint *with* position min/max gets a position
  clamp, one *without* them gets none (its velocity and effort limits still apply).
- **`<limits enable="false"/>`** inside a ros2_control `<joint>` (or one of its
  interfaces) drops that joint (or interface) from limiting; the default is enabled.

Check what is actually active in the startup log: `Enforcing command limits is
enabled...` (or `...is disabled. Command limits from URDF will be ignored.`) from the
controller manager, then `Using JointLimiter for joint '<name>'` or `Joint limits are
disabled for joint '<name>'` per joint. The limiter is software in the same process
and only shapes commands; it is not an independent safety device and does not
replace drive limits, an e-stop or STO (`references/safety-estop.md`).

```xml
<!-- URDF kinematic model: physical limits -->
<joint name="joint_1" type="revolute">
  <limit effort="100.0" velocity="2.0" lower="-3.14" upper="3.14"/>
  <!-- parent, child, axis ... -->
</joint>

<ros2_control name="MyRobot" type="system">
  <hardware>
    <plugin>my_robot_driver/MyRobotHardware</plugin>
  </hardware>
  <joint name="joint_1">
    <command_interface name="position">
      <!-- merged with the URDF range; the more restrictive value wins -->
      <param name="min">-3.0</param>
      <param name="max">3.0</param>
    </command_interface>
    <state_interface name="position"/>
    <state_interface name="velocity"/>
    <!-- optional; enable="false" exempts this joint from the limiter -->
    <limits enable="true"/>
  </joint>
</ros2_control>
```

## 3. Controller types and selection

| Controller | Command interface | Use case |
|---|---|---|
| `joint_trajectory_controller` | position/velocity | Smooth multi-joint trajectories |
| `forward_command_controller` | position/velocity/effort | Direct pass-through, simple control |
| `diff_drive_controller` | velocity | Differential drive mobile base |
| `joint_state_broadcaster` | (none — reads only) | Publish joint states for TF/visualization |
| `parallel_gripper_action_controller` | position | Parallel gripper, `control_msgs/action/ParallelGripperCommand` action (Jazzy+; replaces `gripper_action_controller`, deprecated in Jazzy and removed in Kilted) |
| `pid_controller` | effort | Low-level PID for torque control |
| `admittance_controller` | position | Force-compliant manipulation |
| `mecanum_drive_controller` | velocity | Mecanum-wheel omnidirectional base (released since Humble) |
| `ackermann_steering_controller` | position/velocity | Ackermann-steered vehicles (released since Humble) |
| `bicycle_steering_controller` | position/velocity | Bicycle-model steered robots (released since Humble) |
| `tricycle_steering_controller` | position/velocity | Tricycle-steered mobile bases (released since Humble) |

### Controller configuration (YAML)

```yaml
controller_manager:
  ros__parameters:
    update_rate: 500  # Hz — must match or exceed your control loop needs

    joint_state_broadcaster:
      type: joint_state_broadcaster/JointStateBroadcaster

    arm_controller:
      type: joint_trajectory_controller/JointTrajectoryController

arm_controller:
  ros__parameters:
    joints:
      - joint_1
      - joint_2
      - joint_3
      - joint_4
      - joint_5
      - joint_6
    command_interfaces:
      - position
    state_interfaces:
      - position
      - velocity
    action_monitor_rate: 20.0
    allow_partial_joints_goal: false
    constraints:
      stopped_velocity_tolerance: 0.01
      goal_time: 0.0
```

#### Migration: gripper_action_controller to parallel_gripper_action_controller (Jazzy)

The `gripper_controllers` package (`position_controllers/GripperActionController`, `effort_controllers/GripperActionController`) is deprecated in Jazzy and removed in Kilted. Replace it with the `parallel_gripper_controller` package:

- The action type changes from `control_msgs/action/GripperCommand` to `control_msgs/action/ParallelGripperCommand`; action clients must be updated
- YAML change: `type: position_controllers/GripperActionController` (or `effort_controllers/GripperActionController`) -> `type: parallel_gripper_action_controller/GripperActionController`
- The `parallel_gripper` supports both position and effort control modes

## 4. Controller chaining and cascade control

Controller chaining (Jazzy+) allows controllers to feed their output into other controllers, enabling cascade control architectures. A `ChainableController` exports **reference interfaces** that other controllers can write to.

Example: a velocity PID controller that accepts references from a
joint_trajectory_controller. Written against Jazzy 4.50.0 (control_toolbox 4.11.1);
the same calls compile on Kilted 5.21.0 (control_toolbox 5.11.1), Lyrical 6.14.0 and
Rolling 6.15.0 (both control_toolbox 6.6.0). Since 6.15.0 `auto_declare()` is deprecated;
`declare_parameter()` replaces it but throws when the parameter is already declared.

Name the anti-windup strategy: a default-constructed
`AntiWindupStrategy` is `UNDEFINED` in 4.11.1, so `Pid` rejects those gains and
`compute_command()` throws; 5.11.1 and 6.6.0 default to `NONE`. Humble's chaining API
differs and is not covered here.

```cpp
#include <cmath>
#include <memory>
#include <string>
#include <vector>

#include <control_toolbox/pid.hpp>
#include <controller_interface/chainable_controller_interface.hpp>
#include <hardware_interface/types/hardware_interface_type_values.hpp>

class VelocityPidController : public controller_interface::ChainableControllerInterface
{
public:
  controller_interface::CallbackReturn on_init() override
  {
    // Already declared when the controller's YAML file sets it: declaring it again throws.
    if (!get_node()->has_parameter("joints")) {
      get_node()->declare_parameter("joints", std::vector<std::string>());
    }
    joint_names_ = get_node()->get_parameter("joints").as_string_array();
    // Explicit type: the default is UNDEFINED in control_toolbox 4.11.1 (Jazzy).
    control_toolbox::AntiWindupStrategy antiwindup;
    antiwindup.type = control_toolbox::AntiWindupStrategy::NONE;
    // Gains are hard-coded for brevity; load them from parameters in real code.
    for (size_t i = 0; i < joint_names_.size(); ++i) {
      pid_controllers_.emplace_back(2.0, 0.0, 0.0, 10.0, -10.0, antiwindup);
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
    for (size_t i = 0; i < joint_names_.size(); ++i) {
      const auto ref = ordered_exported_reference_interfaces_[i]->get_optional<double>();
      const auto vel = state_interfaces_[i].get_optional<double>();
      if (!ref || !vel || !std::isfinite(*ref) || !std::isfinite(*vel)) {
        continue;  // no valid reference or state this cycle: write nothing
      }
      // The Duration overload; the old computeCommand(error, uint64_t dt) took
      // nanoseconds and is deprecated in control_toolbox 4.x, removed in 5.x
      const double effort = pid_controllers_[i].compute_command(*ref - *vel, period);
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
```

YAML configuration for chaining:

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

## 5. Hardware modularization

Split a robot into multiple independent `<ros2_control>` tags when subsystems have different update rates, failure modes, or lifecycle requirements.

```xml
<!-- Separate hardware interfaces for arm and mobile base -->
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

Benefits: Each subsystem can be activated/deactivated independently. If the gripper loses communication, the arm and base continue operating. Controller manager calls read()/write() for each hardware interface separately.

## 6. GPIO interface

```cpp
// GPIO hardware interface for digital I/O (e-stop, LEDs, limit switches)
hardware_interface::CallbackReturn on_init(
  const hardware_interface::HardwareComponentInterfaceParams & params) override
{
  if (hardware_interface::SystemInterface::on_init(params) !=
      hardware_interface::CallbackReturn::SUCCESS)
  {
    return hardware_interface::CallbackReturn::ERROR;
  }
  // GPIO interfaces are defined in URDF under <gpio> tags; the base class filled info_
  for (const auto & gpio : info_.gpios) {
    RCLCPP_INFO(get_logger(), "GPIO: %s, cmd_ifs=%zu, state_ifs=%zu",
                gpio.name.c_str(),
                gpio.command_interfaces.size(),
                gpio.state_interfaces.size());
  }
  return hardware_interface::CallbackReturn::SUCCESS;
}
```

URDF GPIO definition:

```xml
<ros2_control name="GPIOSystem" type="system">
  <hardware>
    <plugin>my_robot_driver/GPIOHardware</plugin>
  </hardware>
  <gpio name="digital_io">
    <command_interface name="led_red"/>
    <command_interface name="led_green"/>
    <state_interface name="estop_active"/>
    <state_interface name="limit_switch_1"/>
  </gpio>
</ros2_control>
```

Access in read()/write():

```cpp
// In read():
set_state("digital_io/estop_active", read_gpio_pin(ESTOP_PIN) ? 1.0 : 0.0);
set_state("digital_io/limit_switch_1", read_gpio_pin(LIMIT_PIN) ? 1.0 : 0.0);

// In write():
set_gpio_pin(LED_RED_PIN, get_command("digital_io/led_red") > 0.5);
set_gpio_pin(LED_GREEN_PIN, get_command("digital_io/led_green") > 0.5);
```

Use `gpio_command_controller` (from ros2_controllers) to expose GPIO as a ROS service/topic.

### URDF integration

```xml
<robot xmlns:xacro="http://www.ros.org/wiki/xacro" name="my_robot">

  <ros2_control name="MyRobotSystem" type="system">
    <hardware>
      <plugin>my_robot_driver/MyRobotHardware</plugin>
      <param name="serial_port">/dev/ttyUSB0</param>
      <param name="baud_rate">115200</param>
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

</robot>
```

## 7. Serial, CAN, and EtherCAT communication patterns

### Serial protocol best practices

```cpp
class SerialTransport
{
public:
  // Non-blocking read with timeout
  std::optional<Frame> read_frame(std::chrono::milliseconds timeout)
  {
    auto start = std::chrono::steady_clock::now();
    while (std::chrono::steady_clock::now() - start < timeout) {
      if (auto byte = serial_.read_byte()) {
        parser_.feed(*byte);
        if (parser_.has_frame()) {
          return parser_.extract_frame();
        }
      } else {
        std::this_thread::sleep_for(std::chrono::microseconds(100));  // Avoid busy-wait
      }
    }
    return std::nullopt;  // Timeout — caller decides how to handle
  }

  // Batched write — send all joint commands in one frame
  bool write_commands(const std::vector<double> & commands)
  {
    auto frame = protocol_.encode_position_commands(commands);
    return serial_.write(frame.data(), frame.size()) == frame.size();
  }

private:
  Serial serial_;
  FrameParser parser_;
  Protocol protocol_;
};
```

**Timing discipline:**

- The ros2_control `read()` and `write()` are called by the controller manager
  at a fixed rate. Your serial communication must complete within one cycle.
- If serial read takes longer than the cycle period, you get jitter. Solutions:
  - Use a separate thread for serial I/O with a shared buffer
  - Increase baud rate
  - Reduce message size
  - Lower the controller manager update rate

### CAN bus pattern (SocketCAN)

```cpp
#include <linux/can.h>
#include <linux/can/raw.h>
#include <sys/socket.h>
#include <sys/ioctl.h>
#include <net/if.h>
#include <fcntl.h>
#include <unistd.h>
#include <cstring>

class CanBus
{
public:
  ~CanBus() { if (sock_ >= 0) { close(sock_); sock_ = -1; } }

  bool init(const std::string & interface)
  {
    sock_ = socket(PF_CAN, SOCK_RAW, CAN_RAW);
    if (sock_ < 0) { return false; }
    // Set non-blocking
    if (fcntl(sock_, F_SETFL, O_NONBLOCK) < 0) { close(sock_); sock_ = -1; return false; }
    // Bind to interface
    struct ifreq ifr{};
    std::strncpy(ifr.ifr_name, interface.c_str(), IFNAMSIZ - 1);
    if (ioctl(sock_, SIOCGIFINDEX, &ifr) < 0) { close(sock_); sock_ = -1; return false; }
    struct sockaddr_can addr{};
    addr.can_family = AF_CAN;
    addr.can_ifindex = ifr.ifr_ifindex;
    if (bind(sock_, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
      close(sock_); sock_ = -1; return false;
    }
    return true;
  }

  bool send(uint32_t id, const uint8_t * data, uint8_t len)
  {
    if (len > CAN_MAX_DLEN) { return false; }  // Prevent buffer overflow
    struct can_frame frame{};
    frame.can_id = id;
    frame.can_dlc = len;
    std::memcpy(frame.data, data, len);
    return ::write(sock_, &frame, sizeof(frame)) == sizeof(frame);
  }

  std::optional<can_frame> receive()
  {
    struct can_frame frame{};
    auto n = ::read(sock_, &frame, sizeof(frame));
    if (n < 0) { return std::nullopt; }         // Error (EAGAIN for non-blocking = no data)
    if (n != sizeof(frame)) { return std::nullopt; }  // Partial read
    return frame;
  }
};
```

### EtherCAT pattern (SOEM)

```cpp
#include <soem/ethercat.h>

class EtherCATBus
{
public:
  bool init(const std::string & ifname, int expected_slaves)
  {
    if (ec_init(ifname.c_str()) <= 0) { return false; }
    if (ec_config_init(FALSE) < expected_slaves) {
      ec_close();
      return false;
    }
    // Map PDO (Process Data Objects)
    ec_config_map(&io_map_);
    // Set all slaves to SAFE_OP, then OP
    ec_statecheck(0, EC_STATE_SAFE_OP, EC_TIMEOUTSTATE);
    ec_slave[0].state = EC_STATE_OPERATIONAL;
    ec_writestate(0);
    ec_statecheck(0, EC_STATE_OPERATIONAL, EC_TIMEOUTSTATE);
    return ec_slave[0].state == EC_STATE_OPERATIONAL;
  }

  void process_cycle()
  {
    ec_send_processdata();
    ec_receive_processdata(EC_TIMEOUTRET);  // Deterministic timing critical
  }

  // Access PDO data via mapped memory (io_map_)
  template<typename T>
  T read_input(int slave, int offset) {
    return *reinterpret_cast<T*>(ec_slave[slave].inputs + offset);
  }

  template<typename T>
  void write_output(int slave, int offset, T value) {
    *reinterpret_cast<T*>(ec_slave[slave].outputs + offset) = value;
  }

  void close() { ec_close(); }

private:
  char io_map_[4096];
};
```

Integration with ros2_control: call `process_cycle()` in `read()`, then extract encoder values from PDO inputs. In `write()`, write command values to PDO outputs, then `process_cycle()` sends them. EtherCAT requires deterministic timing -- pair with PREEMPT_RT and CPU isolation (see `references/realtime.md`).

## 8. Configuration and parameter loading

### Launch file for ros2_control

```python
from launch import LaunchDescription
from launch_ros.actions import Node
from launch.substitutions import Command, PathJoinSubstitution
from launch_ros.substitutions import FindPackageShare

def generate_launch_description():
    robot_description = Command([
        'xacro ',
        PathJoinSubstitution([
            FindPackageShare('my_robot_description'),
            'urdf', 'robot.urdf.xacro'
        ])
    ])

    controller_params = PathJoinSubstitution([
        FindPackageShare('my_robot_control'),
        'config', 'controllers.yaml'
    ])

    return LaunchDescription([
        Node(
            package='controller_manager',
            executable='ros2_control_node',
            parameters=[
                {'robot_description': robot_description},
                controller_params,
            ],
            output='screen',
        ),
        Node(
            package='controller_manager',
            executable='spawner',
            arguments=['joint_state_broadcaster',
                       '--controller-manager', '/controller_manager'],
        ),
        Node(
            package='controller_manager',
            executable='spawner',
            arguments=['arm_controller',
                       '--controller-manager', '/controller_manager',
                       '--param-file', controller_params],
        ),
    ])
```

## 9. Real hardware bring-up workflow

1. **Start with mock hardware** — ros2_control has a built-in mock system:

   ```xml
   <plugin>mock_components/GenericSystem</plugin>
   <param name="mock_sensor_commands">true</param>
   ```

   Verify controllers and TF work before touching real hardware.

2. **Implement `on_init`** — validate URDF parsing and joint configuration.
   In Jazzy 4.x, interface export is automatic; in Humble, also implement
   `export_*_interfaces`.

3. **Implement `on_configure` / `on_activate`** — open the hardware
   connection in `on_configure` (`read()` already runs while INACTIVE) and
   enable motion in `on_activate` from a fresh measurement. Test that the
   connection succeeds and fails gracefully (FAILURE keeps the component in
   UNCONFIGURED or INACTIVE).

4. **Implement `read()`** — start reading real sensor data. Verify values
   in RViz with `joint_state_broadcaster`.

5. **Implement `write()`** — send commands. Start with very slow, small
   movements. Have an emergency stop within reach.

6. **Tune update rate** — start low (100 Hz), increase until you hit
   serial/CAN bandwidth limits or jitter thresholds.

## 10. Hardware error recovery patterns

### Transient vs fatal errors

Not all hardware errors are equal. Distinguish between transient (retry-safe) and
fatal (requires operator intervention) errors in `read()` and `write()`. This
replaces `read()` in the section 2 class; the tolerance is an explicit constant,
not "stale data is safer than no data":

```cpp
  // Consecutive failed reads tolerated before the component goes to ERROR.
  // Controllers then run on state up to N cycles old, and the error is raised
  // (N + 1) cycles after the last good read: with N = 2, 30 ms at 100 Hz and
  // 3 ms at 1 kHz. How much stale state is acceptable is a per-system decision;
  // 0 fails on the first bad read.
  static constexpr int kMaxConsecutiveReadFailures = 2;
  int consecutive_read_failures_{0};

  hardware_interface::return_type read(
    const rclcpp::Time &, const rclcpp::Duration &) override
  {
    if (!read_encoders(serial_, hw_positions_, hw_velocities_)) {
      last_read_ok_ = false;  // write() sends nothing while the state is stale
      ++consecutive_read_failures_;
      if (consecutive_read_failures_ <= kMaxConsecutiveReadFailures) {
        // Transient: the state interfaces keep their last published values
        RCLCPP_WARN_THROTTLE(get_logger(), *get_clock(), 1000,
          "Read failed (%d/%d) — state not updated this cycle",
          consecutive_read_failures_, kMaxConsecutiveReadFailures);
        return hardware_interface::return_type::OK;
      }
      // Fatal: too many consecutive failures — hardware is unreachable
      RCLCPP_ERROR(get_logger(),
        "Hardware unreachable after %d consecutive failures — requesting error transition",
        consecutive_read_failures_);
      return hardware_interface::return_type::ERROR;  // Triggers on_error()
    }

    consecutive_read_failures_ = 0;  // Reset on success
    last_read_ok_ = true;
    for (size_t i = 0; i < hw_positions_.size(); i++) {
      set_state(position_states_[i], hw_positions_[i], false);
      set_state(velocity_states_[i], hw_velocities_[i], false);
    }
    return hardware_interface::return_type::OK;
  }
```

### on_error() recovery strategy

`on_error()` must return quickly: no sleep, no reconnect loop. The section 2
`on_error()` sends a non-blocking stop request, closes the device and returns
SUCCESS, which puts the component in UNCONFIGURED (without `on_cleanup()`); the
next `on_configure()` reopens the device. Returning FAILURE or ERROR finalizes the
component instead. What the controller manager does about the failed component
differs by distro:

- **Jazzy and later:** the controllers that use the failed component are
  deactivated.
- **Humble:** the controllers are not deactivated; the component's interfaces are
  removed from the available list.

Nothing resumes automatically. After the cause is fixed, an operator (or a
supervisor that owns that decision) brings the component and the controllers back
explicitly:

```bash
ros2 control list_hardware_components                                # see the state
ros2 control set_hardware_component_state my_robot_hardware active   # configure + activate
ros2 control switch_controllers --activate arm_controller            # Jazzy+: re-activate
```

### Resource leak prevention

Hardware interfaces must cleanly release resources even on abnormal shutdown:

```cpp
// The lifecycle closes the device: on_cleanup(), on_shutdown() and on_error()
// in section 2. on_deactivate() keeps it open, because read() still runs while
// INACTIVE; it only disables motion (plus a stop request if the protocol needs one).

// Destructor: best-effort cleanup for normal teardown and SOME abnormal
// unwind paths. It is NOT a crash safety net — see below.
~MyRobotHardware() override
{
  if (serial_.is_open()) {
    try { send_stop_request(serial_); } catch (...) {}
    serial_.close();
  }
}
```

**What the destructor does and does not cover.** Sending a stop request
before the device is closed (in `on_error()` and the destructor, and in
`on_deactivate()` where the protocol needs one) is good shutdown hygiene — it
covers normal teardown and some exceptional unwind paths. It is **not** a crash
safety net:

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
| `command_interface not found` | URDF joint name doesn't match controller config | Exact string match required — check for typos and namespaces |
| Controller cannot be activated: its hardware is not active | Hardware component still UNCONFIGURED/INACTIVE (`hardware_components_initial_state`) or sent there by an error | Check `ros2 control list_hardware_components`, then `ros2 control set_hardware_component_state <component> active`; controller state commands do not change hardware state |
| Jitter in control loop | `read()` or `write()` takes too long | Profile with `ros2 control list_hardware_interfaces`, offload I/O to thread |
| Robot jumps on activation | Initial command is 0.0 or NaN, not current position | In `on_activate`, read one fresh measurement and set each command to it (section 2: cached handles, Jazzy) or `hw_commands_[i] = hw_positions_[i]` (Humble); no valid measurement -> return FAILURE |
| Emergency stop doesn't work | `write()` still sends last command | Check for `is_active()` in write, send zero-velocity on deactivate; the stop path itself must be a downstream watchdog/hardware chain, not node code (`references/safety-estop.md`) |
| Permission denied on serial port | User not in dialout group | `sudo usermod -aG dialout $USER`, re-login |
| Controller chain activation fails | Downstream controller not activated before upstream | Activate in dependency order: hardware -> downstream controller -> upstream controller |
| EtherCAT slave not reaching OP state | Incorrect PDO mapping or timing violation | Check ESI file, verify PDO sizes match slave documentation, ensure RT kernel |
| GPIO values not updating | Using wrong fully-qualified name for set_state/get_command | Use exact name from URDF: "gpio_name/interface_name" (e.g., "digital_io/estop_active") |
