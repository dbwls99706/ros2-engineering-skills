# Simulation Integration

## Table of contents

1. [Gazebo version matrix](#1-gazebo-version-matrix)
2. [ros_gz_bridge -- topic and service bridging](#2-ros_gz_bridge----topic-and-service-bridging)
3. [gz_ros2_control -- unified hardware interface](#3-gz_ros2_control----unified-hardware-interface)
4. [Simulation time (use_sim_time)](#4-simulation-time-use_sim_time)
5. [Gazebo sensor plugins](#5-gazebo-sensor-plugins)
6. [Isaac Sim integration](#6-isaac-sim-integration)
7. [Sim-to-real transfer strategies](#7-sim-to-real-transfer-strategies)
8. [Headless simulation for CI](#8-headless-simulation-for-ci)
9. [Simulation reproducibility](#9-simulation-reproducibility)
10. [Common failures and fixes](#10-common-failures-and-fixes)

---

## 1. Gazebo version matrix

| ROS 2 Distro | Default Gazebo | Package Prefix | Notes |
|---|---|---|---|
| Humble (LTS) | Fortress (LTS) | `ros-humble-ros-gz-*` (or `ros-humble-ros-ign-*` legacy) | Last release using Ignition branding |
| Jazzy (LTS) | Harmonic (LTS) | `ros-jazzy-ros-gz-*` | Previous LTS pairing (Ubuntu 24.04) |
| Kilted | Ionic | `ros-kilted-ros-gz-*` | ROS 2 distro end-of-life; regression use only, not for new projects |
| Lyrical (LTS) | Jetty (LTS) | `ros-lyrical-ros-gz-*` | Recommended for new projects (Ubuntu 26.04) |
| Rolling | Rotary (prerelease) | `ros-rolling-ros-gz-*` | Vendor packages carry Gazebo prereleases built from `main` |

The Gazebo installation guide still lists Kilted + Ionic among its supported
combinations; the ROS 2 distribution index marks Kilted end-of-life.

**Critical**: Binary `ros_gz` packages from packages.ros.org are built against
the default Gazebo of their distro (Humble: Fortress). Do not install another
Gazebo major version underneath them; use `ros_gz` packages built for the
pairing you want.

Some non-default pairings are possible but marked "use with caution" by the
Gazebo installation guide (for example Humble + Harmonic, or Lyrical +
Harmonic). They need `ros_gz` built for that pairing: non-official binaries
that packages.osrfoundation.org provides for some pairings (Humble + Harmonic:
`ros-humble-ros-gzharmonic`, which conflicts with the `ros-humble-ros-gz*`
packages and can lag behind ROS updates), or `ros_gz` compiled from source when
no binary exists. Either way the official ROS packages that depend on Gazebo
become unusable. Check which binaries are currently published for your
platform before relying on one.

Gazebo was renamed from "Ignition" in 2022. On Humble, `ros-humble-ros-ign-*` shim
packages exist but are deprecated. On Jazzy+ only the `ros-gz-*` prefix exists.

```bash
# Default pairing: let ros_gz pull in the matching Gazebo version
sudo apt install ros-humble-ros-gz    # Humble  -> Fortress
sudo apt install ros-jazzy-ros-gz     # Jazzy   -> Harmonic
sudo apt install ros-lyrical-ros-gz   # Lyrical -> Jetty

# Humble + Harmonic ("use with caution"): first add the packages.osrfoundation.org
# apt repository and install Gazebo Harmonic from it, as the Gazebo guide shows.
# These non-official binaries conflict with ros-humble-ros-gz*.
sudo apt install ros-humble-ros-gzharmonic
```

---

## 2. ros_gz_bridge -- topic and service bridging

The `ros_gz_bridge` translates messages between ROS 2 and Gazebo transport.

### Bridging direction syntax

Format: `<topic>@<ros_type><direction><gz_type>`

| Char | Direction | Use case |
|---|---|---|
| `@` | Bidirectional | `/cmd_vel@geometry_msgs/msg/Twist@gz.msgs.Twist` |
| `[` | GZ -> ROS only | `/scan@sensor_msgs/msg/LaserScan[gz.msgs.LaserScan` |
| `]` | ROS -> GZ only | `/cmd_vel@geometry_msgs/msg/Twist]gz.msgs.Twist` |

### Launch file bridge (Python)

```python
from launch import LaunchDescription
from launch_ros.actions import Node

def generate_launch_description():
    bridge = Node(
        package='ros_gz_bridge',
        executable='parameter_bridge',
        arguments=[
            '/cmd_vel@geometry_msgs/msg/Twist@gz.msgs.Twist',
            '/scan@sensor_msgs/msg/LaserScan[gz.msgs.LaserScan',
            '/camera/image@sensor_msgs/msg/Image[gz.msgs.Image',
            '/camera/camera_info@sensor_msgs/msg/CameraInfo[gz.msgs.CameraInfo',
            '/imu@sensor_msgs/msg/Imu[gz.msgs.IMU',
            '/clock@rosgraph_msgs/msg/Clock[gz.msgs.Clock',
        ],
        output='screen',
    )
    return LaunchDescription([bridge])
```

### YAML parameter bridge configuration

```yaml
# bridge_config.yaml (Jazzy / Harmonic)
- ros_topic_name: "/cmd_vel"
  gz_topic_name: "/cmd_vel"
  ros_type_name: "geometry_msgs/msg/Twist"
  gz_type_name: "gz.msgs.Twist"
  direction: BIDIRECTIONAL
- ros_topic_name: "/scan"
  gz_topic_name: "/world/default/model/robot/link/lidar_link/sensor/lidar/scan"
  ros_type_name: "sensor_msgs/msg/LaserScan"
  gz_type_name: "gz.msgs.LaserScan"
  direction: GZ_TO_ROS
- ros_topic_name: "/clock"
  gz_topic_name: "/clock"
  ros_type_name: "rosgraph_msgs/msg/Clock"
  gz_type_name: "gz.msgs.Clock"
  direction: GZ_TO_ROS
```

```python
# Launch with YAML config
import os
from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription
from launch_ros.actions import Node

def generate_launch_description():
    config = os.path.join(
        get_package_share_directory('my_robot_sim'), 'config', 'bridge_config.yaml')
    return LaunchDescription([Node(
        package='ros_gz_bridge', executable='parameter_bridge',
        arguments=['--ros-args', '-p', f'config_file:={config}'],
        output='screen',
    )])
```

**Anti-pattern -- forgetting the clock bridge**: sensor timestamps use sim time but
nodes on wall clock see them as "in the future." Always bridge `/clock`.

---

## 3. gz_ros2_control -- unified hardware interface

Use the same `ros2_control` controllers in simulation and on real hardware by
swapping the `<plugin>` via xacro conditionals.

```xml
<xacro:arg name="use_sim" default="false"/>
<ros2_control name="RobotSystem" type="system">
  <hardware>
    <xacro:if value="$(arg use_sim)">
      <plugin>gz_ros2_control/GazeboSimSystem</plugin>
    </xacro:if>
    <xacro:unless value="$(arg use_sim)">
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
</ros2_control>
```

**Distro-specific plugin names**: The Humble, Jazzy, Kilted (end-of-life), Lyrical and
Rolling releases of `gz_ros2_control` use `gz_ros2_control/GazeboSimSystem`. Early Humble releases used `ign_ros2_control/IgnitionSystem`
but the package was renamed in-place — current Humble binaries ship `gz_ros2_control`.
The old `ign_ros2_control` package exists as a shim that depends on `gz_ros2_control`.

### Gazebo SDF plugin tag

```xml
<!-- Humble / Jazzy / Kilted (end-of-life) / Lyrical / Rolling -->
<plugin filename="gz_ros2_control-system"
        name="gz_ros2_control::GazeboSimROS2ControlPlugin">
  <parameters>$(find my_robot_bringup)/config/controllers.yaml</parameters>
</plugin>

<!-- Legacy Humble (early releases, pre-rename) — still works via shim -->
<plugin filename="ign_ros2_control-system"
        name="ign_ros2_control::IgnitionROS2ControlPlugin">
  <parameters>$(find my_robot_bringup)/config/controllers.yaml</parameters>
</plugin>
```

### Dynamic xacro processing with OpaqueFunction

`LaunchConfiguration` is not resolved at import time. Use `OpaqueFunction`:

```python
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument, OpaqueFunction
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node
import xacro, os
from ament_index_python.packages import get_package_share_directory

def launch_setup(context):
    use_sim = LaunchConfiguration('use_sim').perform(context)
    robot_desc = xacro.process_file(
        os.path.join(get_package_share_directory('my_robot_bringup'),
                     'urdf', 'robot.urdf.xacro'),
        mappings={'use_sim': use_sim}
    ).toxml()
    return [Node(
        package='robot_state_publisher', executable='robot_state_publisher',
        parameters=[{'robot_description': robot_desc,
                     'use_sim_time': use_sim == 'true'}],
    )]

def generate_launch_description():
    return LaunchDescription([
        DeclareLaunchArgument('use_sim', default_value='false'),
        OpaqueFunction(function=launch_setup),
    ])
```

**Anti-pattern**: hardcoding `gz_ros2_control/GazeboSimSystem` without a xacro
conditional. Deploying that URDF to real hardware will fail silently or crash.

---

## 4. Simulation time (`use_sim_time`)

Gazebo publishes `rosgraph_msgs/msg/Clock` on `/clock`. When a node has
`use_sim_time: true`, `this->now()` / `self.get_clock().now()` tracks `/clock`
instead of the system wall clock.

**The golden rule**: every node must agree on the time source. One node on wall time
while others use sim time produces `TF extrapolation into the future` errors.

```python
use_sim_time = LaunchConfiguration('use_sim_time', default='true')
# Pass to EVERY node:
Node(package='robot_state_publisher', executable='robot_state_publisher',
     parameters=[{'use_sim_time': use_sim_time}])
Node(package='rviz2', executable='rviz2',
     parameters=[{'use_sim_time': use_sim_time}])
```

### C++ -- sim-time-aware timers

```cpp
// WRONG: create_wall_timer ignores use_sim_time, fires during paused sim
timer_ = this->create_wall_timer(100ms, std::bind(&MyNode::cb, this));

// CORRECT: use the node's clock
timer_ = rclcpp::create_timer(
    this, this->get_clock(), rclcpp::Duration::from_seconds(0.1),
    std::bind(&MyNode::cb, this));
```

Python `create_timer()` respects `use_sim_time` automatically.

When Gazebo is paused, `/clock` stops and all sim-time nodes freeze their timers.

```bash
# Verify time consistency
ros2 param get /robot_state_publisher use_sim_time
ros2 topic echo /clock --once
```

---

## 5. Gazebo sensor plugins

A `<sensor>` publishes nothing until its system runs in the world. The default systems
contain no sensor system. Fortress and Harmonic also drop the defaults as soon as the
world has a `<plugin>`; Ionic and Jetty add the missing ones. Listing all of them works
everywhere:

```xml
<plugin filename="gz-sim-physics-system" name="gz::sim::systems::Physics"/>
<plugin filename="gz-sim-user-commands-system" name="gz::sim::systems::UserCommands"/>
<plugin filename="gz-sim-scene-broadcaster-system" name="gz::sim::systems::SceneBroadcaster"/>
<!-- Cameras, depth cameras and gpu_lidar -->
<plugin filename="gz-sim-sensors-system" name="gz::sim::systems::Sensors">
  <render_engine>ogre2</render_engine>
</plugin>
<plugin filename="gz-sim-imu-system" name="gz::sim::systems::Imu"/>
<!-- Also needs <spherical_coordinates> in the world -->
<plugin filename="gz-sim-navsat-system" name="gz::sim::systems::NavSat"/>
```

### Camera

```xml
<sensor name="camera" type="camera">
  <always_on>true</always_on>
  <update_rate>30</update_rate>
  <camera>
    <horizontal_fov>1.3962634</horizontal_fov>
    <image><width>640</width><height>480</height><format>R8G8B8</format></image>
    <clip><near>0.02</near><far>300</far></clip>
  </camera>
  <topic>camera/image</topic>
</sensor>
```

Bridge: `/camera/image@sensor_msgs/msg/Image[gz.msgs.Image`

### GPU LiDAR

```xml
<sensor name="lidar" type="gpu_lidar">
  <always_on>true</always_on>
  <update_rate>10</update_rate>
  <lidar>
    <scan>
      <horizontal>
        <samples>640</samples><resolution>1</resolution>
        <min_angle>-3.14159</min_angle><max_angle>3.14159</max_angle>
      </horizontal>
    </scan>
    <range><min>0.08</min><max>10.0</max><resolution>0.01</resolution></range>
  </lidar>
  <topic>lidar/scan</topic>
</sensor>
```

Bridge: `/lidar/scan@sensor_msgs/msg/LaserScan[gz.msgs.LaserScan`

### IMU (with noise)

```xml
<sensor name="imu" type="imu">
  <always_on>true</always_on>
  <update_rate>100</update_rate>
  <imu>
    <angular_velocity>
      <x><noise type="gaussian"><mean>0</mean><stddev>0.0002</stddev></noise></x>
      <y><noise type="gaussian"><mean>0</mean><stddev>0.0002</stddev></noise></y>
      <z><noise type="gaussian"><mean>0</mean><stddev>0.0002</stddev></noise></z>
    </angular_velocity>
  </imu>
  <topic>imu</topic>
</sensor>
```

Bridge: `/imu@sensor_msgs/msg/Imu[gz.msgs.IMU`

### NavSat (GPS)

```xml
<sensor name="navsat" type="navsat">
  <always_on>true</always_on>
  <update_rate>5</update_rate>
  <topic>navsat</topic>
</sensor>
```

Bridge: `/navsat@sensor_msgs/msg/NavSatFix[gz.msgs.NavSat`

### Depth camera

```xml
<sensor name="depth_camera" type="depth_camera">
  <always_on>true</always_on>
  <update_rate>15</update_rate>
  <camera>
    <horizontal_fov>1.047</horizontal_fov>
    <image><width>640</width><height>480</height></image>
    <clip><near>0.1</near><far>10.0</far></clip>
  </camera>
  <topic>depth_camera/depth_image</topic>
</sensor>
```

Bridge entries:

```text
/depth_camera/depth_image@sensor_msgs/msg/Image[gz.msgs.Image
/depth_camera/camera_info@sensor_msgs/msg/CameraInfo[gz.msgs.CameraInfo
/depth_camera/depth_image/points@sensor_msgs/msg/PointCloud2[gz.msgs.PointCloudPacked
```

The two depth sensors name their topics differently:

| Sensor type | Depth image | Color image | Points | CameraInfo |
|---|---|---|---|---|
| `depth_camera` | `<topic>` itself | none | `<topic>/points` | `camera_info` beside `<topic>` |
| `rgbd_camera` | `<topic>/depth_image` | `<topic>/image` | `<topic>/points` | `<topic>/camera_info` |

A bridge entry for a topic that no sensor publishes gives no error. Check with
`gz topic -l`, then `gz topic -e -n 1 -t /depth_camera/depth_image`.

---

## 6. Isaac Sim integration

NVIDIA Isaac Sim provides photorealistic simulation with a built-in ROS 2 bridge.

| Aspect | Gazebo | Isaac Sim |
|---|---|---|
| Physics engine | DART / Bullet | PhysX 5 |
| Rendering | OGRE2 | RTX ray tracing |
| ROS 2 bridge | External `ros_gz_bridge` | Built-in OmniGraph nodes |
| License | Apache 2.0 | NVIDIA EULA (free for individuals) |
| Headless | Native (`-s` flag) | Requires GPU |

### Action Graph for ROS 2 topics

```python
import omni.graph.core as og

keys = og.Controller.Keys
og.Controller.edit(
    {"graph_path": "/ActionGraph", "evaluator_name": "execution"},
    {
        keys.CREATE_NODES: [
            ("OnPlaybackTick", "omni.graph.action.OnPlaybackTick"),
            ("PublishClock", "omni.isaac.ros2_bridge.ROS2PublishClock"),
            ("PublishTF", "omni.isaac.ros2_bridge.ROS2PublishTransformTree"),
            ("PublishJointState", "omni.isaac.ros2_bridge.ROS2PublishJointState"),
        ],
        keys.CONNECT: [
            ("OnPlaybackTick.outputs:tick", "PublishClock.inputs:execIn"),
            ("OnPlaybackTick.outputs:tick", "PublishTF.inputs:execIn"),
            ("OnPlaybackTick.outputs:tick", "PublishJointState.inputs:execIn"),
        ],
        keys.SET_VALUES: [
            ("PublishJointState.inputs:topicName", "/joint_states"),
        ],
    },
)
```

### NVIDIA NITROS

Isaac ROS 4.x and earlier use NITROS to keep data on the GPU through the
perception pipeline, avoiding costly GPU-to-CPU-to-GPU transfers. Isaac ROS 5.0
moved to ROS 2 Lyrical, removed the NITROS packages, and rebuilt that path on
`rosidl::Buffer` (`references/communication.md` §6). When upgrading, separate two
cases: a launch graph built only from supported Isaac ROS nodes keeps those node
interfaces and needs no redesign for the transport change, while custom code that
calls NITROS APIs or types (Managed NITROS publishers/subscribers, PyNITROS,
NITROS adapted types) needs a source-level migration. The Isaac Sim bridge package
`isaac_ros_nitros_bridge_ros2` is retained in 5.0 but deprecated. The accelerated
path still requires an NVIDIA GPU.

### When to choose each

**Isaac Sim**: photorealistic rendering, synthetic data generation, GPU-accelerated
sensors, high-fidelity contact physics, NVIDIA RTX GPU available.

**Gazebo**: lightweight, runs on any hardware, open-source, CI without GPU, broadest
ROS 2 ecosystem compatibility.

---

## 7. Sim-to-real transfer strategies

### The reality gap

| Transfers well | Requires tuning | Often fails |
|---|---|---|
| Kinematic structure | Contact dynamics | Deformable objects |
| Sensor geometry | Motor response curves | Fluid dynamics |
| High-level planning | Friction coefficients | Cable/hose routing |
| Navigation algorithms | Sensor noise profiles | Soft material grasping |

### Domain randomization

```python
import random

def randomize_physics(rng=random):
    return {
        'mass_scale': rng.uniform(0.7, 1.3),       # factor on mass and inertia
        'friction': rng.uniform(0.5, 1.5),         # value of mu and mu2
        'damping': rng.uniform(0.001, 0.01),       # value, N m s/rad for a revolute joint
        'gravity_z': rng.uniform(-9.91, -9.71),    # m/s^2
    }
```

`launch_with_randomized_physics()` below writes these values into the SDF. Pass
`random.Random(seed)` and log the seed to get the same values again.

### System identification

```python
import numpy as np
from scipy.optimize import minimize

def cost_function(params):
    sim_traj = run_simulation(params, trajectory_input)
    real_traj = np.load('real_trajectory.npy')
    return np.sum((sim_traj - real_traj) ** 2)

result = minimize(cost_function, x0=[0.8, 0.005, 1.0, 0.01],
    bounds=[(0.1, 2.0), (0.001, 0.1), (0.5, 1.5), (0.0, 0.05)],
    method='L-BFGS-B')
```

### Control gap: actuator model

```python
import math
from collections import deque

class ActuatorModel:
    """Coarse model of a position actuator: delay, deadband, speed limit, gear play.

    All thresholds are positions in rad. Friction is not modeled: stiction is a
    torque and needs a model with mass and force, such as the joint friction of the
    physics engine. Fit the numbers to logs of the real joint.
    """
    def __init__(self, delay_steps=3, deadband_rad=0.001, backlash_rad=0.005,
                 vel_limit=2.0, initial_pos=0.0):
        if delay_steps < 0 or deadband_rad < 0 or backlash_rad < 0 or vel_limit <= 0:
            raise ValueError('delay, deadband and backlash must be >= 0, vel_limit > 0')
        self.pending = deque([initial_pos] * delay_steps)
        self.deadband = deadband_rad
        self.half_play = backlash_rad / 2.0
        self.vel_limit = vel_limit
        self.motor_pos = initial_pos
        self.load_pos = initial_pos

    def apply(self, cmd: float, dt: float = 0.01) -> float:
        """Return the load position; call once per fixed step of dt seconds."""
        if not (math.isfinite(dt) and dt > 0.0):
            raise ValueError('dt must be positive and finite')
        self.pending.append(cmd)
        delayed = self.pending.popleft()  # the command of delay_steps calls ago

        # Deadband: the servo ignores smaller position errors
        error = delayed - self.motor_pos
        if abs(error) > self.deadband:
            max_step = self.vel_limit * dt
            self.motor_pos += max(-max_step, min(max_step, error))

        # Backlash: the load moves only after the motor has taken up the play
        self.load_pos = max(self.motor_pos - self.half_play,
                            min(self.motor_pos + self.half_play, self.load_pos))
        return self.load_pos
```

The output settles up to `deadband_rad + backlash_rad / 2` beside the command: that is the
error of the modeled joint.

### Domain randomization with Gazebo SDF parameters

Python-side randomization alone is insufficient — the most impactful parameters
(inertia, friction, damping) must be set in the physics engine via SDF.

```python
import os
import subprocess
import tempfile
import xml.etree.ElementTree as ET

def _set(parent, path, value):
    """Set the text of parent/path; create the elements that are missing."""
    for tag in path.split('/'):
        child = parent.find(tag)
        parent = ET.SubElement(parent, tag) if child is None else child
    parent.text = str(value)

def apply_physics(root, params):
    """Write params into a parsed SDF world.

    Mass and inertia get the same factor: this assumes that only the density of
    the link changes, not its shape or its center of mass.
    """
    params = dict(params)
    mass_scale = params.pop('mass_scale')
    friction, damping = params.pop('friction'), params.pop('damping')
    gravity_z = params.pop('gravity_z')
    if params:
        raise ValueError(f'values that nothing applies: {sorted(params)}')
    for inertial in root.iter('inertial'):
        for element in inertial.findall('mass') + inertial.findall('inertia/*'):
            element.text = str(float(element.text) * mass_scale)
    for collision in root.iter('collision'):
        _set(collision, 'surface/friction/ode/mu', friction)
        _set(collision, 'surface/friction/ode/mu2', friction)
    for joint in root.iter('joint'):
        for axis in joint.findall('axis') + joint.findall('axis2'):
            _set(axis, 'dynamics/damping', damping)
    for world in root.iter('world'):
        _set(world, 'gravity', f'0 0 {gravity_z}')

def launch_with_randomized_physics(base_sdf, params, iterations, seed):
    """Run base_sdf with params for a fixed number of steps, without a GUI."""
    tree = ET.parse(base_sdf)
    apply_physics(tree.getroot(), params)
    # In the folder of the original, so that relative mesh paths still work
    fd, path = tempfile.mkstemp(suffix='.sdf', dir=os.path.dirname(os.path.abspath(base_sdf)))
    try:
        with os.fdopen(fd, 'wb') as f:
            tree.write(f, xml_declaration=True, encoding='utf-8')
        # gz sim exits with 0 for a world that it cannot load, but prints the SDF errors
        run = subprocess.run(['gz', 'sim', '-s', '-r', '--iterations', str(iterations),
                              '--seed', str(seed), path],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if run.returncode or 'Error Code' in run.stdout:
            raise RuntimeError(f'gz sim failed ({run.returncode}):\n{run.stdout}')
    finally:
        os.unlink(path)
```

Only values written in this file change: a model from an `<include>` and a link without
an explicit `<mass>` keep theirs, and a link with `<mass>` but without `<inertia>` keeps the
default inertia. Gravity becomes vertical. On Humble (Fortress) the command is `ign gazebo`,
without `--seed`.

---

## 8. Headless simulation for CI

```bash
gz sim -s -r world.sdf       # -s = server only, -r = run immediately
gz sim -s -r -v 4 world.sdf  # -v 4 = debug verbosity
gz sim -s -r --headless-rendering world.sdf  # cameras or gpu_lidar without a display
```

`gz sim` exits with 0 even when the world does not load: a CI job must also search its
output for `Error Code`. `gz sdf --check` cannot replace this. It refuses `model://` and
Fuel includes that `gz sim` loads, and accepts a world with a mesh that cannot be found.

### GitHub Actions workflow

```yaml
name: Simulation Tests
on: { pull_request: { branches: [main] } }
jobs:
  sim-test:
    runs-on: ubuntu-24.04
    container: { image: "osrf/ros:jazzy-desktop" }
    defaults:
      run:
        shell: bash  # run steps inside a container default to sh, which has no `source`
    steps:
      - uses: actions/checkout@v4
      - name: Install deps
        run: apt-get update && apt-get install -y ros-jazzy-ros-gz
      - name: Build
        run: |
          source /opt/ros/jazzy/setup.bash
          colcon build
      - name: Test
        timeout-minutes: 10
        run: |
          source /opt/ros/jazzy/setup.bash
          source install/setup.bash
          colcon test --packages-select my_robot_sim --event-handlers console_direct+
          colcon test-result --verbose
```

Register the launch test below with `add_launch_test` so `colcon test` runs it:

```cmake
# my_robot_sim/CMakeLists.txt
if(BUILD_TESTING)
  find_package(launch_testing_ament_cmake REQUIRED)
  add_launch_test(test/test_sim_motion.py TIMEOUT 120)
endif()
```

`colcon test` exits 0 even when tests fail (unless you pass
`--return-code-on-test-failure`); `colcon test-result --verbose` exits non-zero
when any test failed, so it is the gate. Do not gate on the exit code of
`ros2 topic echo --once --timeout N`: Jazzy and later exit 0 when the timeout
expires, and Humble has no `--timeout`. If a shell step must check a topic,
check what arrived:

```bash
msg=$(timeout 60 ros2 topic echo --once /test_result std_msgs/msg/Bool) || exit 1
grep -qx 'data: true' <<< "$msg" || { echo "unexpected /test_result: $msg" >&2; exit 1; }
```

### launch_testing integration test

The test takes a baseline pose before commanding, then requires several new
samples, an advancing header stamp, and forward progress along the initial
heading. Checking only the last `x` passes a robot that never moved but spawned
at `x > 0`, and fails one that drives forward while facing `-x`.

```python
# my_robot_sim/test/test_sim_motion.py
# Run only against a simulator or a physically isolated mock odometry source;
# never connect this test to a real robot's /cmd_vel.
# Jazzy and later default pairings use `gz sim`; Humble's default Fortress uses
# `ign gazebo` (ros_gz_sim's gz_sim.launch.py picks the command by version).
import math
import time
import unittest

import launch
import launch_ros.actions
import launch_testing.actions
import pytest
import rclpy
from geometry_msgs.msg import Twist
from nav_msgs.msg import Odometry

MIN_SAMPLES = 5          # new odometry samples required after the command
MIN_FORWARD_M = 0.10     # progress along the initial heading
BASELINE_TIMEOUT_S = 20.0
COMMAND_TIMEOUT_S = 15.0


@pytest.mark.launch_test
def generate_test_description():
    return launch.LaunchDescription([
        launch.actions.ExecuteProcess(
            cmd=['gz', 'sim', '-s', '-r', 'test_world.sdf'], output='screen'),
        launch_ros.actions.Node(
            package='ros_gz_bridge', executable='parameter_bridge',
            arguments=['/cmd_vel@geometry_msgs/msg/Twist@gz.msgs.Twist',
                       '/odom@nav_msgs/msg/Odometry[gz.msgs.Odometry',
                       '/clock@rosgraph_msgs/msg/Clock[gz.msgs.Clock'],
            parameters=[{'use_sim_time': True}]),
        launch_testing.actions.ReadyToTest(),
    ])


def _yaw(q):
    return math.atan2(2.0 * (q.w * q.z + q.x * q.y), 1.0 - 2.0 * (q.y * q.y + q.z * q.z))


def _stamp_ns(msg):
    return msg.header.stamp.sec * 1_000_000_000 + msg.header.stamp.nanosec


class TestSimulation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rclpy.init()
        cls.node = rclpy.create_node('test_node')

    @classmethod
    def tearDownClass(cls):
        cls.node.destroy_node()
        rclpy.shutdown()

    def _spin_until(self, condition, timeout_s):
        deadline = time.monotonic() + timeout_s
        while not condition():
            if time.monotonic() >= deadline:
                return False
            rclpy.spin_once(self.node, timeout_sec=0.1)
        return True

    def test_robot_moves(self):
        received = []
        pub = self.node.create_publisher(Twist, '/cmd_vel', 10)
        sub = self.node.create_subscription(Odometry, '/odom', received.append, 10)
        try:
            self.assertTrue(self._spin_until(lambda: received, BASELINE_TIMEOUT_S),
                            'no odometry before the command')
            start = received[-1]
            x0, y0 = start.pose.pose.position.x, start.pose.pose.position.y
            yaw0 = _yaw(start.pose.pose.orientation)
            received.clear()

            def forward(msg):
                dx = msg.pose.pose.position.x - x0
                dy = msg.pose.pose.position.y - y0
                return dx * math.cos(yaw0) + dy * math.sin(yaw0)

            twist = Twist()
            twist.linear.x = 0.5
            deadline = time.monotonic() + COMMAND_TIMEOUT_S
            while time.monotonic() < deadline:
                pub.publish(twist)
                rclpy.spin_once(self.node, timeout_sec=0.1)
                if len(received) >= MIN_SAMPLES and forward(received[-1]) > MIN_FORWARD_M:
                    break

            self.assertGreaterEqual(len(received), MIN_SAMPLES, 'too few new odometry samples')
            last = received[-1]
            pose = (last.pose.pose.position.x, last.pose.pose.position.y)
            self.assertTrue(all(math.isfinite(v) for v in pose), 'non-finite odometry')
            self.assertGreater(_stamp_ns(last), _stamp_ns(start), 'odometry stamp did not advance')
            self.assertGreater(forward(last), MIN_FORWARD_M, 'robot did not move forward')
        finally:
            pub.publish(Twist())  # zero command as cleanup, not as a safety stop
            self.node.destroy_subscription(sub)
            self.node.destroy_publisher(pub)
```

---

## 9. Simulation reproducibility

### The determinism problem

Gazebo simulations are **not perfectly deterministic** across runs due to:

- Thread scheduling order affecting physics solver convergence
- Floating-point operation ordering differences
- DDS discovery timing affecting when nodes start publishing

For debugging and regression testing, maximize reproducibility:

```xml
<!-- Fixed time step. This sets no random seed and no number of threads. -->
<physics name="fixed_step" type="dart">
  <real_time_factor>0</real_time_factor>   <!-- Run as fast as possible, no wall clock sync -->
  <max_step_size>0.001</max_step_size>     <!-- Fixed step size -->
</physics>
```

```bash
# Exactly 10000 steps without a GUI, then exit; --iterations needs -r to start by itself
gz sim -s -r --iterations 10000 --seed 42 world.sdf
# Humble (Fortress) has no --seed; only the C++ call ServerConfig::SetSeed() sets one there
ign gazebo -s -r --iterations 10000 world.sdf
```

What each setting fixes:

| Setting | Fixes | Does not fix |
|---|---|---|
| `<max_step_size>` | Simulated time of one step | Which command or message arrives before which step |
| `--iterations N` | Number of steps, so the simulated end time | Results of the steps |
| `--seed N` (N > 0) | Random numbers from the generator of gz-math, such as the sensor noise of `<noise>` | Plugins with a generator of their own, thread and message order |

> **Note:** SDF has no `<noise><seed>` element: it is only a warning and the noise
> stays random. Without `--seed` the noise is different in every run.

**For regression tests:** Record a rosbag of the "golden" run, then compare future
runs against it. Use `ros2 bag play` with `--clock` to reproduce timing exactly.

### Physics step size vs sensor update rate

The relationship between `max_step_size` and sensor `update_rate` is critical:

| Setting | Effect |
|---|---|
| `max_step_size > 1/update_rate` | At most one reading per step, so the sensor is slower than its `update_rate` |
| `max_step_size = 1/update_rate` | Exactly one sensor reading per step — ideal for determinism |
| `max_step_size << 1/update_rate` | Multiple physics steps between sensor updates — realistic but slower |

```xml
<!-- GOOD: step_size (1ms) < sensor period (10ms = 100Hz) -->
<physics name="good" type="dart">
  <max_step_size>0.001</max_step_size>
</physics>
<sensor name="imu" type="imu">
  <update_rate>100</update_rate>
</sensor>

<!-- BAD: step_size (20ms) > sensor period (10ms) — sensor updates are missed -->
<physics name="bad" type="dart">
  <max_step_size>0.02</max_step_size>
</physics>
<sensor name="imu" type="imu">
  <update_rate>100</update_rate>
</sensor>
```

**Anti-pattern: `real_time_factor > 10` with large `max_step_size`:**
Setting `real_time_factor=100` with `max_step_size=0.01` means each physics step
covers 10ms of sim time but the solver takes only one iteration. Contact dynamics
become unstable, objects tunnel through walls, and joints explode. Keep
`max_step_size <= 0.002` even when accelerating time.

## 10. Common failures and fixes

| Symptom | Cause | Fix |
|---|---|---|
| Gazebo segfaults on startup | Wrong Gazebo version for distro | Match versions per matrix (Section 1) |
| Bridge publishes nothing | Type mismatch or wrong `@`/`[`/`]` | Verify with `gz topic -l`; check syntax |
| Robot falls through ground | Missing `<collision>` or bad inertia | Add collision geometry; check inertia tensors |
| TF extrapolation into the future | Mixed sim/wall time | `use_sim_time: true` on ALL nodes |
| Controllers do not move robot | `gz_ros2_control` plugin missing | Add `<plugin filename="gz_ros2_control-system">` to SDF |
| No sensor data in ROS 2 | Sensor system missing in the world, or no bridge entry | `gz topic -l`: topic missing → add the system; topic present → add the bridge entry (Section 5) |
| Simulation extremely slow | GPU not used | Install drivers; use `gpu_lidar` not `lidar` |
| Isaac Sim not publishing | OmniGraph not connected | Check Action Graph; verify ROS 2 bridge extension |
| `waiting for /clock` | Gazebo not running or paused | Start Gazebo before bridge; use `-r` flag |
| Joints stuck at zero | Controller not activated | `ros2 control switch_controllers --activate <name>` |

### Diagnostic commands

```bash
gz topic -l                             # List Gazebo topics
ros2 topic hz /scan                     # Verify bridge data flow
ros2 control list_controllers           # Show controller states
ros2 run tf2_tools view_frames          # Generate TF tree
```

### Bridge type reference

| ROS 2 Type | Correct GZ Type | Common Mistake |
|---|---|---|
| `sensor_msgs/msg/LaserScan` | `gz.msgs.LaserScan` | `gz.msgs.Lidar` |
| `sensor_msgs/msg/Image` | `gz.msgs.Image` | `gz.msgs.CameraImage` |
| `sensor_msgs/msg/Imu` | `gz.msgs.IMU` | `gz.msgs.Imu` (case) |
| `sensor_msgs/msg/PointCloud2` | `gz.msgs.PointCloudPacked` | `gz.msgs.PointCloud` |

### Physics tuning for CI

```xml
<!-- Faster-than-real-time for CI testing (Gz Sim uses DART by default) -->
<physics name="fast_physics" type="dart">
  <real_time_factor>5.0</real_time_factor>
  <max_step_size>0.001</max_step_size>
</physics>
<!-- Anti-pattern: real_time_factor=100 + step_size=0.01 causes instability -->
```

---

**See also:** `references/hardware-interface.md` for gz_ros2_control integration with simulated hardware, `references/testing.md` for simulation-in-the-loop CI testing, `references/manipulation.md` for testing MoveIt 2 pipelines in simulation.
