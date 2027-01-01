# Multi-Robot Systems

## Table of contents

1. Communication isolation strategies
2. Namespace-based multi-robot patterns
3. Open-RMF for fleet management
4. Free Fleet adapter pattern
5. Task allocation frameworks
6. Cooperative SLAM and map merging
7. DDS discovery at scale
8. Clock synchronization (NTP/PTP)
9. Common failures and fixes

---

## 1. Communication isolation strategies

| Strategy | Isolation level | Cross-robot comms | Discovery overhead | Best for |
|---|---|---|---|---|
| ROS_DOMAIN_ID | Complete per domain | Requires bridge | None between domains | < 10 robots, simple |
| Namespace + topic filtering | Soft isolation | Direct via shared topics | Full graph visible | 10-50 robots |
| Zenoh routing | Configurable | Selective bridging | Minimal | 50+ robots, WAN |
| DDS partitions | Topic-level | Via partition matching | Reduced discovery | Mixed workloads |

### Domain ID strategy

```bash
export ROS_DOMAIN_ID=1  # Robot A
export ROS_DOMAIN_ID=2  # Robot B
```

Limitation: the domain ID selects UDP ports, and 232 is the highest ID whose ports fit the 16-bit port range. Within that, the IDs that stay clear of the operating system's default ephemeral ports are 0-101 and 215-232 on Linux (ephemeral range 32768-60999) and 0-166 on macOS and Windows (49152-65535); 0-101 is safe everywhere. Each ROS 2 process adds a participant that takes two more ports, so many processes on one host with a high domain ID still reach the ephemeral range (with domain 101 on Linux, at most 54 processes). For fleets > 100 robots, use namespacing or Zenoh instead of domain IDs.

### Namespace strategy (recommended for most cases)

```xml
<group>
  <push_ros_namespace namespace="robot_01"/>
  <include file="$(find-pkg-share my_robot)/launch/bringup.launch.py"/>
</group>
```

All topics/services/actions are prefixed: `/robot_01/cmd_vel`, `/robot_01/scan`, etc.

---

## 2. Namespace-based multi-robot patterns

### Launch file for N robots

```python
from launch import LaunchDescription
from launch.actions import GroupAction
from launch_ros.actions import PushRosNamespace
from launch.actions import IncludeLaunchDescription
from launch.launch_description_sources import PythonLaunchDescriptionSource
from launch.substitutions import PathJoinSubstitution
from launch_ros.substitutions import FindPackageShare

def generate_launch_description():
    robots = [
        {'name': 'robot_01', 'x': '0.0', 'y': '0.0'},
        {'name': 'robot_02', 'x': '2.0', 'y': '0.0'},
        {'name': 'robot_03', 'x': '0.0', 'y': '2.0'},
    ]
    launch_items = []
    for robot in robots:
        group = GroupAction([
            PushRosNamespace(robot['name']),
            IncludeLaunchDescription(
                PythonLaunchDescriptionSource([PathJoinSubstitution([
                    FindPackageShare('my_robot'), 'launch', 'single_robot.launch.py'
                ])]),
                launch_arguments={
                    'robot_name': robot['name'], 'x': robot['x'],
                    'y': robot['y'], 'use_sim_time': 'true',
                }.items(),
            ),
        ])
        launch_items.append(group)
    return LaunchDescription(launch_items)
```

### TF frame isolation

Each robot needs unique TF frames. Use `frame_prefix` parameter in `robot_state_publisher`:

```python
Node(
    package='robot_state_publisher',
    executable='robot_state_publisher',
    namespace=robot_name,
    parameters=[{
        'robot_description': robot_description,
        'frame_prefix': robot_name + '/',
    }],
)
```

This produces `robot_01/base_link` and the other URDF frames. `frame_prefix` applies only to the frames robot_state_publisher broadcasts from the URDF; frames published by other nodes (odometry's `odom`, localization's `map → odom`) are named by those nodes' own parameters (for example the odometry node's frame id parameters set to `robot_01/odom`). Without per-robot frame names, all robots publish identically-named frames, causing TF to oscillate between conflicting transforms.

### Nav2 with namespace

Nav2 parameters must reference namespaced frames:

```yaml
local_costmap:
  local_costmap:
    ros__parameters:
      robot_base_frame: robot_01/base_link
      global_frame: robot_01/odom
global_costmap:
  global_costmap:
    ros__parameters:
      robot_base_frame: robot_01/base_link
      global_frame: map  # Shared map frame across all robots
```

Pick one TF layout per system:

- **Shared `/tf` with per-robot frame names** (above). tf2 broadcasters publish on the
  absolute `/tf` and `/tf_static`, so a pushed namespace does not move them.
- **Per-robot TF topics.** Nav2's `bringup_launch.py` and `navigation_launch.py`
  remap `/tf` → `tf` and `/tf_static` → `tf_static` (Humble through Lyrical), so a
  namespaced Nav2 stack uses `/robot_01/tf`. Every TF publisher of that robot then
  needs the same remap.

Relative names follow the namespace: `cmd_vel`, `scan`, and map_server's default
`topic_name` (`map`) become `/robot_01/...`. Absolute names do not: Humble's and
Jazzy's stock `nav2_params.yaml` set bt_navigator `odom_topic: /odom` (Kilted and
Lyrical use `odom`), so drop the leading slash in a namespaced setup.

---

## 3. Open-RMF for fleet management

Open-RMF (Robotics Middleware Framework) manages heterogeneous robot fleets in shared spaces. Architecture: RMF Core (schedule database, traffic manager, task dispatcher) connects to per-fleet Fleet Adapters, which bridge to robot-specific navigation (Nav2, proprietary, etc.).

```bash
# Jazzy
sudo apt install ros-jazzy-rmf-fleet-adapter ros-jazzy-rmf-traffic-ros2
# Humble
sudo apt install ros-humble-rmf-fleet-adapter ros-humble-rmf-traffic-ros2
```

### Fleet adapter implementation pattern

```python
import math

from action_msgs.msg import GoalStatus
from nav2_msgs.action import NavigateToPose
from rclpy.action import ActionClient
from rclpy.node import Node
from rclpy.time import Time
from rmf_fleet_msgs.msg import FleetState, Location, RobotMode, RobotState
from tf2_ros import Buffer, TransformException, TransformListener

RESULTS = {GoalStatus.STATUS_SUCCEEDED: 'completed',
           GoalStatus.STATUS_ABORTED: 'failed',
           GoalStatus.STATUS_CANCELED: 'canceled'}


class Nav2FleetAdapter(Node):
    """Bridges Open-RMF and Nav2-based robots.

    A new goal replaces the current goal of the robot (Nav2 preempts it). Goals are
    numbered: a late answer to an old goal does not change the state of the new one.
    """

    def __init__(self):
        super().__init__('nav2_fleet_adapter')
        self.declare_parameter('fleet_name', 'my_fleet')
        self.declare_parameter('robot_names', ['robot_01', 'robot_02'])
        self.declare_parameter('max_pose_age', 2.0)    # seconds
        self.declare_parameter('answer_timeout', 5.0)  # seconds until a goal is accepted or rejected
        self.fleet_name = self.get_parameter('fleet_name').value
        self.max_pose_age = self.get_parameter('max_pose_age').value
        self.answer_timeout = self.get_parameter('answer_timeout').value

        # Not amcl_pose: AMCL publishes it only while the robot moves. TF stays current.
        self.tf_buffer = Buffer()
        self.tf_listener = TransformListener(self.tf_buffer, self)
        self.fleet_state_pub = self.create_publisher(FleetState, 'fleet_states', 10)
        self.robots = {}
        for name in self.get_parameter('robot_names').value:
            self.robots[name] = {
                'nav_client': ActionClient(self, NavigateToPose, f'/{name}/navigate_to_pose'),
                'goal': 0,        # number of the newest goal
                'state': 'none',  # of the newest goal: pending, accepted, completed, failed,
                                  # canceled or unknown
                'sent': None,     # when the newest goal was sent
                'open': set(),    # goals without a known end: they may still move the robot
            }
        self.create_timer(0.5, self._publish_fleet_state)

    def _location(self, robot_name):
        """Where the robot is on the map, with the time of the measurement; None if not known."""
        try:
            tf = self.tf_buffer.lookup_transform('map', f'{robot_name}/base_link', Time())
        except TransformException:
            return None
        age = (self.get_clock().now() - Time.from_msg(tf.header.stamp)).nanoseconds / 1e9
        if abs(age) > self.max_pose_age:  # negative: the clocks do not agree
            return None
        q = tf.transform.rotation
        loc = Location()
        loc.t = tf.header.stamp
        loc.x = tf.transform.translation.x
        loc.y = tf.transform.translation.y
        loc.yaw = math.atan2(2.0*(q.w*q.z + q.x*q.y), 1.0 - 2.0*(q.y*q.y + q.z*q.z))
        loc.level_name = 'L1'
        return loc

    def _publish_fleet_state(self):
        fleet_msg = FleetState()
        fleet_msg.name = self.fleet_name
        lost = []
        for name, robot in self.robots.items():
            self._check_answer(name, robot)
            location = self._location(name)
            if location is None:
                # An empty Location would report the robot at the origin of the map
                lost.append(name)
                continue
            robot_msg = RobotState()
            robot_msg.name = name
            robot_msg.mode.mode = self._mode(robot)
            robot_msg.location = location
            fleet_msg.robots.append(robot_msg)
        if lost:  # one message: the throttle counts per line of code, not per robot
            self.get_logger().warning(
                f'No current position, not reported: {", ".join(lost)}', throttle_duration_sec=10.0)
        self.fleet_state_pub.publish(fleet_msg)

    def _mode(self, robot):
        if robot['open']:
            return RobotMode.MODE_MOVING  # also when the state is unknown
        if robot['state'] == 'failed':
            return RobotMode.MODE_ADAPTER_ERROR  # asks RMF for a new plan
        return RobotMode.MODE_IDLE

    def _check_answer(self, robot_name, robot):
        if robot['state'] == 'pending':
            waited = (self.get_clock().now() - robot['sent']).nanoseconds / 1e9
            lost = waited > self.answer_timeout
        else:
            lost = robot['state'] == 'accepted' and not robot['nav_client'].server_is_ready()
        if lost:
            self._set_state(robot_name, robot['goal'], 'unknown', 'no answer from Nav2')

    def send_robot_to(self, robot_name, x, y, yaw):
        """Send a goal and return its number, or None when Nav2 is not there to receive it."""
        robot = self.robots[robot_name]
        if not robot['nav_client'].server_is_ready():
            self.get_logger().warning(f'{robot_name}: Nav2 is not available, goal not sent')
            return None
        goal = NavigateToPose.Goal()
        goal.pose.header.frame_id = 'map'
        goal.pose.pose.position.x, goal.pose.pose.position.y = x, y
        goal.pose.pose.orientation.z = math.sin(yaw / 2.0)
        goal.pose.pose.orientation.w = math.cos(yaw / 2.0)
        # Before sending: a callback added to a finished future can run at once
        number = robot['goal'] = robot['goal'] + 1
        robot['state'], robot['sent'] = 'pending', self.get_clock().now()
        robot['open'].add(number)
        try:
            robot['nav_client'].send_goal_async(goal).add_done_callback(
                lambda f: self._nav_done(robot_name, number, f))
        except Exception as error:
            self._set_state(robot_name, number, 'unknown', error)
        return number

    def _nav_done(self, robot_name, number, future):
        try:
            goal_handle = future.result()
            if not goal_handle.accepted:
                self._set_state(robot_name, number, 'failed', 'rejected')
                return
            self._set_state(robot_name, number, 'accepted')
            # Also for an old goal: only its result says that it is over
            goal_handle.get_result_async().add_done_callback(
                lambda f: self._on_nav_result(robot_name, number, f))
        except Exception as error:
            self._set_state(robot_name, number, 'unknown', error)

    def _on_nav_result(self, robot_name, number, future):
        try:
            status = future.result().status
            state = RESULTS.get(status, 'unknown')
            self._set_state(robot_name, number, state, f'action status {status}')
        except Exception as error:
            self._set_state(robot_name, number, 'unknown', error)

    def _set_state(self, robot_name, number, state, reason=''):
        robot = self.robots[robot_name]
        if state == 'completed':
            # Nav2 runs one goal at a time, so the goals before this one are over, too
            robot['open'] = {n for n in robot['open'] if n > number}
        elif state in ('failed', 'canceled'):
            robot['open'].discard(number)
        if number != robot['goal']:
            return  # an old goal: 'state' belongs to the newest one
        robot['state'] = state
        text = f'{robot_name}: goal {number} {state} {reason}'
        if state in ('failed', 'unknown'):
            self.get_logger().error(text)
        else:
            self.get_logger().info(text)
```

- `unknown` is not idle. When an answer is missing or an exception hides it, the robot may
  still be driving to the goal: the adapter reports `MODE_MOVING` and sends nothing by itself.
- A newer goal that is rejected or aborted does not prove that the older one has stopped. Nav2
  can refuse a preemption and go on with the goal it has, so every goal stays open until its
  own result arrives or a later goal succeeds.
- An action result is what Nav2 says about the goal. It does not prove that the robot stands
  still: do not use it, or `MODE_IDLE`, to let people or machines into the path of the robot
  (`references/safety-estop.md`).
- The positions come from the shared `/tf` with one frame name per robot (section 2). With one
  TF topic per robot, this node does not see them.
- Run the node in a single-threaded executor (`rclpy.spin`). The callbacks take no locks.

---

## 4. Free Fleet adapter pattern

Free Fleet is a ready-made Open-RMF fleet adapter for Nav2 robots. Version 2 is a Python node that runs centrally and reaches each robot through a Zenoh bridge, so no Free Fleet node runs on the robot. The Nav2 stack of the robot stays without a namespace; `zenoh-bridge-ros2dds` on the robot gets the robot name as its namespace, and the same name is under `robots:` in the fleet configuration.

No distribution has an apt package. Upstream supports Jazzy, built from source:

```bash
sudo apt install python3-pip ros-jazzy-rmw-cyclonedds-cpp
pip3 install nudged eclipse-zenoh==1.5.0 pycdr2 rosbags --break-system-packages
mkdir -p ~/ff_ws/src && cd ~/ff_ws/src
git clone -b jazzy https://github.com/open-rmf/free_fleet
cd ~/ff_ws
rosdep install --from-paths src --ignore-src --rosdistro jazzy -yr
colcon build --cmake-args -DCMAKE_BUILD_TYPE=Release
```

The adapter alone reaches no robot. It also needs two programs that this build does not contain:

- A Zenoh router (`zenohd`) on the machine of the adapter, from the [Zenoh installation guide](https://zenoh.io/docs/getting-started/installation/).
- `zenoh-bridge-ros2dds` 1.5.0 on each robot, from the [release page](https://github.com/eclipse-zenoh/zenoh-plugin-ros2dds/releases/tag/1.5.0). Give it the robot name as `namespace` and the address of the router. `free_fleet_examples/config/zenoh` has example configurations.

### Adapter launch

Start from the configuration files in `free_fleet_examples/config` of that repository:

```bash
ros2 launch free_fleet_adapter fleet_adapter.launch.xml use_sim_time:=false \
    config_file:=/path/to/fleet_config.yaml nav_graph_file:=/path/to/nav_graph.yaml
```

The older client and server (`free_fleet_client_ros2`, C++ on CycloneDDS) are on the `legacy` branch, which was written for Galactic.

---

## 5. Task allocation frameworks

| Approach | Best for | Complexity | Optimality |
|---|---|---|---|
| Round-robin | Equal robots, uniform tasks | Simple | Poor |
| Nearest-first (greedy) | Delivery/pickup tasks | Simple | Good locally |
| Hungarian algorithm | Optimal assignment, small fleets | Medium | Optimal |
| Market-based (auction) | Heterogeneous capabilities, dynamic | Medium | Near-optimal |
| Deep RL | Complex optimization, large fleets | High | Learned |

### Nearest-robot task allocator

```python
import math

from action_msgs.msg import GoalStatus
from geometry_msgs.msg import PoseStamped
from nav2_msgs.action import NavigateToPose
from rclpy.action import ActionClient
from rclpy.node import Node
from rclpy.time import Time
from tf2_ros import Buffer, TransformException, TransformListener

RESULTS = {GoalStatus.STATUS_SUCCEEDED: 'completed',
           GoalStatus.STATUS_ABORTED: 'failed',
           GoalStatus.STATUS_CANCELED: 'canceled'}


class TaskAllocator(Node):
    """Offers each waypoint goal to the nearest usable robot, one goal per robot at a time."""

    def __init__(self):
        super().__init__('task_allocator')
        self.declare_parameter('robot_names', ['robot_01', 'robot_02', 'robot_03'])
        self.declare_parameter('max_pose_age', 2.0)    # seconds
        self.declare_parameter('answer_timeout', 5.0)  # seconds until a goal is accepted or rejected
        self.max_pose_age = self.get_parameter('max_pose_age').value
        self.answer_timeout = self.get_parameter('answer_timeout').value
        # Not amcl_pose: AMCL publishes it only while the robot moves. TF stays current.
        self.tf_buffer = Buffer()
        self.tf_listener = TransformListener(self.tf_buffer, self)
        self.robot_status = {}  # idle, pending (goal sent), busy (goal accepted) or unknown
        self.sent, self.nav_clients = {}, {}
        for name in self.get_parameter('robot_names').value:
            self.robot_status[name] = 'idle'
            self.nav_clients[name] = ActionClient(
                self, NavigateToPose, f'/{name}/navigate_to_pose')
        self.create_subscription(PoseStamped, 'task_queue', self._task_queue_cb, 10)
        self.create_timer(1.0, self._check_answers)

    def _task_queue_cb(self, msg):
        offered = self.allocate_task(msg)
        if offered:
            self.get_logger().info(f'Task sent to {offered}, not accepted yet')
        else:
            self.get_logger().error('Task not assigned: no usable robot')

    def _distance(self, robot_name, target_pose):
        """Distance to the target in the frame of the target; None if it is not known."""
        try:
            tf = self.tf_buffer.lookup_transform(
                target_pose.header.frame_id, f'{robot_name}/base_link', Time())
        except TransformException:  # no position, or no connection to that frame
            return None
        age = (self.get_clock().now() - Time.from_msg(tf.header.stamp)).nanoseconds / 1e9
        if abs(age) > self.max_pose_age:  # negative: the clocks do not agree
            return None
        distance = math.hypot(tf.transform.translation.x - target_pose.pose.position.x,
                              tf.transform.translation.y - target_pose.pose.position.y)
        return distance if math.isfinite(distance) else None

    def allocate_task(self, target_pose):
        """Send the goal to the nearest usable robot and return its name, or None.

        The robot has the task only when Nav2 accepts the goal ('busy').
        """
        distances = {}
        for name, client in self.nav_clients.items():
            # server_is_ready() returns at once; wait_for_server() would block this callback
            if self.robot_status[name] == 'idle' and client.server_is_ready():
                distance = self._distance(name, target_pose)
                if distance is not None:
                    distances[name] = distance
        if not distances:
            return None
        nearest = min(distances, key=distances.get)
        goal = NavigateToPose.Goal()
        goal.pose = target_pose
        # Before sending: a callback added to a finished future can run at once
        self.robot_status[nearest], self.sent[nearest] = 'pending', self.get_clock().now()
        try:
            self.nav_clients[nearest].send_goal_async(goal).add_done_callback(
                lambda f: self._goal_response_cb(nearest, f))
        except Exception as error:
            self._set_status(nearest, 'unknown', error)
        return nearest

    def _goal_response_cb(self, robot_name, future):
        try:
            goal_handle = future.result()
            if not goal_handle.accepted:
                self._set_status(robot_name, 'idle', 'task rejected')
                return
            self._set_status(robot_name, 'busy', 'task accepted')
            goal_handle.get_result_async().add_done_callback(
                lambda f: self._result_cb(robot_name, f))
        except Exception as error:
            self._set_status(robot_name, 'unknown', error)

    def _result_cb(self, robot_name, future):
        try:
            status = future.result().status
            if status in RESULTS:
                self._set_status(robot_name, 'idle', f'task {RESULTS[status]}')
            else:
                self._set_status(robot_name, 'unknown', f'action status {status}')
        except Exception as error:
            self._set_status(robot_name, 'unknown', error)

    def _check_answers(self):
        for name, status in self.robot_status.items():
            if status == 'pending':
                waited = (self.get_clock().now() - self.sent[name]).nanoseconds / 1e9
                lost = waited > self.answer_timeout
            else:
                lost = status == 'busy' and not self.nav_clients[name].server_is_ready()
            if lost:
                self._set_status(name, 'unknown', 'no answer from Nav2')

    def _set_status(self, robot_name, status, reason):
        self.robot_status[robot_name] = status
        text = f'{robot_name}: {reason}, now {status}'
        if status == 'unknown':
            self.get_logger().error(text)
        else:
            self.get_logger().info(text)
```

- A robot is a candidate only if its action server is there and TF has a current position for
  it in the frame of the task. Coordinates from different frames are never compared.
- An `unknown` robot gets no new task, and its task goes to no other robot: the first one may
  still be doing it. A late answer from Nav2 clears the state. If none comes, check the robot,
  then restart the allocator.
- A task that was rejected, failed or found no robot is only logged. The sender decides whether
  to publish it again.
- The TF layout and the executor are the same as for the fleet adapter in section 3.

---

## 6. Cooperative SLAM and map merging

### Multi-robot SLAM approaches

| Method | When to use | Complexity |
|---|---|---|
| Centralized SLAM | Reliable network, <5 robots, one powerful computer | Medium |
| Distributed SLAM + map merging | Intermittent connectivity, 5-20 robots | High |
| Pre-built shared map + AMCL per robot | Known environment, simplest approach | Low |

### Recommended production pattern

Build the map once with one robot (`slam_toolbox`), save it, then deploy AMCL on all robots with the shared map. This avoids multi-robot SLAM complexity entirely.

```bash
ros2 launch slam_toolbox online_async_launch.py   # map with one robot
ros2 run nav2_map_server map_saver_cli -f warehouse  # save map
# Deploy AMCL on each namespaced robot loading the same map file
```

### Map merging for dynamic environments

No distribution has an apt package. The ROS 2 port (Humble and newer) is built from source:

```bash
cd ~/ros2_ws/src
git clone https://github.com/robo-friends/m-explore-ros2
cd ~/ros2_ws
rosdep install --from-paths src --ignore-src -yr
colcon build --packages-up-to multirobot_map_merge
```

Key parameters for `map_merge` node: `known_init_poses` (True = provide each robot's initial pose, False = feature-based alignment, less reliable), `merging_rate` (Hz), `estimation_confidence` (0.0-1.0). Each robot runs its own SLAM instance publishing to a namespaced `/robot_XX/map` topic; the merge node subscribes to all of them.

---

## 7. DDS discovery at scale

DDS Simple Discovery Protocol (SPDP) uses multicast. With N participants, discovery traffic scales as O(N^2). With 20 robots at 20 nodes each = 400 participants, producing ~160,000 discovery pairs. At 100+ participants, discovery storms can saturate bandwidth for 30+ seconds.

### FastDDS Discovery Server

Reduces discovery from O(N^2) to O(N) by centralizing discovery.

```bash
fastdds discovery -i 0 -l 192.168.1.1 -p 11811   # start server
```

Point every node at the server. The environment variable is the same on
Humble, Jazzy and Kilted and needs no file:

```bash
export RMW_IMPLEMENTATION=rmw_fastrtps_cpp
export ROS_DISCOVERY_SERVER=192.168.1.1:11811
```

A node that cannot reach the server discovers nothing and logs nothing about
it: check with `ros2 node list` from a shell that has the same variable.

The same in a profile file differs between Fast DDS generations, and each
rejects the other's form (`XMLPARSER Error`, after which the node runs with
default discovery, that is, not as a client):

```xml
<!-- fastdds_client_profile.xml, Fast DDS 2.x: Humble, Jazzy -->
<profiles xmlns="http://www.eprosima.com/XMLSchemas/fastRTPS_Profiles">
  <participant profile_name="ds_client" is_default_profile="true">
    <rtps><builtin><discovery_config>
      <discoveryProtocol>CLIENT</discoveryProtocol>
      <discoveryServersList>
        <RemoteServer prefix="44.53.00.5f.45.50.52.4f.53.49.4d.41">
          <metatrafficUnicastLocatorList>
            <locator><udpv4>
              <address>192.168.1.1</address><port>11811</port>
            </udpv4></locator>
          </metatrafficUnicastLocatorList>
        </RemoteServer>
      </discoveryServersList>
    </discovery_config></builtin></rtps>
  </participant>
</profiles>
```

```xml
<!-- fastdds_client_profile.xml, Fast DDS 3.x: Kilted and later -->
<profiles xmlns="http://www.eprosima.com">
  <participant profile_name="ds_client" is_default_profile="true">
    <rtps><builtin><discovery_config>
      <discoveryProtocol>CLIENT</discoveryProtocol>
      <discoveryServersList>
        <locator><udpv4>
          <address>192.168.1.1</address><port>11811</port>
        </udpv4></locator>
      </discoveryServersList>
    </discovery_config></builtin></rtps>
  </participant>
</profiles>
```

```bash
export RMW_IMPLEMENTATION=rmw_fastrtps_cpp  # Humble, Jazzy, Kilted, Rolling (name unchanged)
# Humble and Jazzy read only this name; Kilted reads it too and warns that it is deprecated
export FASTRTPS_DEFAULT_PROFILES_FILE=/path/to/fastdds_client_profile.xml
# Kilted and later (Jazzy ignores this name)
export FASTDDS_DEFAULT_PROFILES_FILE=/path/to/fastdds_client_profile.xml
```

### CycloneDDS unicast peer lists

Disable multicast and list peers explicitly. Drawback: must maintain the list manually.

```xml
<CycloneDDS><Domain>
  <General><AllowMulticast>false</AllowMulticast></General>
  <Discovery>
    <Peers>
      <Peer address="192.168.1.10"/>
      <Peer address="192.168.1.11"/>
      <Peer address="192.168.1.12"/>
    </Peers>
    <ParticipantIndex>auto</ParticipantIndex>
  </Discovery>
</Domain></CycloneDDS>
```

```bash
export RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
export CYCLONEDDS_URI=file:///path/to/cyclonedds.xml
```

### Zenoh (router-based)

With the default configuration every `rmw_zenoh_cpp` node connects to the
router on its own host (`tcp/localhost:7447`), so one central router plus
`RMW_IMPLEMENTATION=rmw_zenoh_cpp` on each robot leaves the robots without a
path to each other. Run a router on every robot and make it connect to the
central router (routers can be chained the same way across sites), or put the
robot's nodes in client mode pointing at the central router
(`references/communication.md` §"Zenoh as an alternative middleware").

```bash
# Central host
ros2 run rmw_zenoh_cpp rmw_zenohd

# Each robot: a copy of DEFAULT_RMW_ZENOH_ROUTER_CONFIG.json5 with
#   connect: { endpoints: ["tcp/<central-host-ip>:7447"] }
export ZENOH_ROUTER_CONFIG_URI="$HOME/zenoh_router_config.json5"
ros2 run rmw_zenoh_cpp rmw_zenohd
export RMW_IMPLEMENTATION=rmw_zenoh_cpp     # every node on the robot
```

Regardless of DDS implementation, stagger robot startup by 1-2 seconds each to reduce discovery storm peaks.

---

## 8. Clock synchronization (NTP/PTP)

Multi-robot systems sharing a TF tree or fusing sensor data REQUIRE synchronized clocks. Without clock sync, TF lookups fail with "extrapolation into the future/past" errors.

### NTP (chrony) -- accuracy ~1-10 ms

```bash
sudo apt install chrony
# /etc/chrony/chrony.conf on server: allow 192.168.1.0/24 ; local stratum 8
# /etc/chrony/chrony.conf on robots: server 192.168.1.100 iburst prefer ; makestep 1.0 3
sudo systemctl restart chrony
chronyc tracking           # "System time" offset should be < 10ms
```

### PTP (IEEE 1588) -- accuracy ~1-100 us

Required for tight cross-machine sensor fusion. Needs hardware timestamping support.

```bash
sudo apt install linuxptp
ethtool -T eth0 | grep -i ptp   # check hardware timestamping support
sudo ptp4l -i eth0 -s -m        # run as PTP slave
sudo phc2sys -s /dev/ptp0 -w -m # sync system clock to PTP hardware clock
```

### Which protocol to use

| Requirement | Protocol | Accuracy |
|---|---|---|
| Nav2 multi-robot (same area) | NTP (chrony) | 1-10 ms |
| Sensor fusion across robots | PTP (linuxptp) | 1-100 us |
| Development (same LAN) | NTP from internet | 10-50 ms |
| Air-gapped network | Local NTP server | 1-10 ms |
| Simulation | use_sim_time=true | Perfect |

---

## 9. Common failures and fixes

| Symptom | Cause | Fix |
|---|---|---|
| TF tree has disconnected frames across robots | Missing `frame_prefix` on `robot_state_publisher` | Set `frame_prefix` parameter for each robot |
| All robots receive each other's cmd_vel | Topics not namespaced | Use `PushRosNamespace` in launch or remap topics |
| Nav2 costmap shows other robot's obstacles on wrong robot | Shared `/scan` topic without namespace | Namespace all sensor topics per robot |
| Discovery takes 30+ seconds with 50 robots | DDS multicast discovery storm | Use FastDDS Discovery Server, Zenoh, or stagger startup |
| Map merge produces artifacts | Different coordinate origins | Ensure all robots localize against the same map origin |
| Fleet adapter cannot reach robot | Wrong domain ID or namespace | Verify `ROS_DOMAIN_ID` and topic remapping in adapter config |
| Robot ignores task assignment | Wrong namespace in allocator | Use fully qualified names: `/robot_01/navigate_to_pose` |
| Clock drift causes TF errors | No clock sync between hosts | Install chrony or linuxptp; verify with `chronyc tracking` |
| Gazebo spawns robots on top of each other | Initial poses not set per robot | Pass unique `x`, `y`, `yaw` per robot in launch |
| Duplicate TF frames | No `frame_prefix` in robot_state_publisher | Add `frame_prefix: robot_name/` to each instance |
| Fleet manager reports stale poses | Update frequency too low or network drops | Increase `robot_state_update_frequency` (Free Fleet); check the time of the reported location |

### Debugging commands

```bash
ros2 run tf2_tools view_frames                  # TF tree (should show prefixed frames)
ros2 run tf2_ros tf2_echo map robot_01/base_link # verify specific transform
ros2 node list                                   # all discovered nodes
ros2 daemon stop && ros2 daemon start            # reset discovery cache
ros2 topic echo /fleet_states                    # monitor fleet state
```

---

**See also:** `references/tf2-urdf.md` for frame prefix isolation and multi-robot TF trees, `references/communication.md` for DDS discovery scaling and partitioning, `references/security.md` for securing multi-robot fleet communication.
