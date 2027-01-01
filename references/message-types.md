# Message Types & Semantic Conventions

## Table of contents

1. The Stamped vs Unstamped rule
2. Time and Header conventions (ROS 2 specific)
3. Sensor data (`sensor_msgs`) implicit rules
4. Geometry and navigation (`geometry_msgs`, `nav_msgs`)
5. Joint and control messages
6. Point cloud structure (`PointCloud2`)
7. Camera intrinsics (`CameraInfo`)
8. TF messages and QoS conventions
9. Action status codes
10. Diagnostic messages (`diagnostic_msgs`)
11. Covariance matrix conventions
12. Standard units (REP-103)
13. Common failures and anti-patterns

---

## 1. The Stamped vs Unstamped rule

ROS 2 provides both base types (e.g., `Twist`, `Pose`) and "Stamped" types
(e.g., `TwistStamped`, `PoseStamped`). The difference is the `std_msgs/msg/Header`.

| Message | Header? | When to use | Example topic |
|---|---|---|---|
| `geometry_msgs/msg/Twist` | No | Direct velocity commands where latency is minimal and frame is implicitly the robot base | `/cmd_vel` |
| `geometry_msgs/msg/TwistStamped` | Yes | Velocity measurements, external commands where network delay must be compensated, or data tied to a specific frame | `/robot_velocity` |
| `geometry_msgs/msg/Pose` | No | Abstract mathematical points (e.g., inside configuration or internal logic) | N/A |
| `geometry_msgs/msg/PoseStamped` | Yes | ANY pose communicated across the ROS network — **always prefer Stamped for spatial data** | `/goal_pose` |
| `geometry_msgs/msg/Point` | No | Bare 3D coordinate (x, y, z) with no orientation | Internal math |
| `geometry_msgs/msg/PointStamped` | Yes | 3D coordinate tied to a frame and timestamp | `/clicked_point` |
| `geometry_msgs/msg/Transform` | No | Bare rotation + translation | Internal math |
| `geometry_msgs/msg/TransformStamped` | Yes | Every TF broadcast — always Stamped | `/tf`, `/tf_static` |

**Rule of thumb:** If the data leaves a single function scope or crosses a topic
boundary, use the Stamped variant. The Header provides the frame_id and
timestamp needed for TF lookups, data fusion, and replay.

## 2. Time and Header conventions (ROS 2 specific)

In ROS 2, time is handled by the node's clock, not a global state. **Never use
system time directly** for ROS messages; always use the ROS clock to support
simulation time (`use_sim_time: true`).

### Populating headers

`header.stamp` is the time of the measurement, not of publishing: for an Image, the time
it was acquired. Use the time that the device or its driver gives, once its offset to the
ROS clock is known. Without one, read the node's clock when the data arrives, before it is
decoded or converted, and subtract a known delay. A node that processes a message copies
the header of its input.

**C++ (`rclcpp`):**

```cpp
const rclcpp::Time acquired = this->get_clock()->now();  // when the frame arrives
// ... decode or convert the frame ...
auto msg = std::make_shared<sensor_msgs::msg::Image>();
msg->header.stamp = acquired;
msg->header.frame_id = "camera_optical_frame";
```

**Python (`rclpy`):**

```python
acquired = self.get_clock().now()  # when the frame arrives
# ... decode or convert the frame ...
msg = Image()
msg.header.stamp = acquired.to_msg()
msg.header.frame_id = 'camera_optical_frame'
```

### Time sources

| Clock type | Source | When to use |
|---|---|---|
| `ROS_TIME` | `/clock` topic when `use_sim_time: true`; otherwise **the system wall clock** — on a real robot ROS_TIME is not a separate clock | Default for message stamps and for anything compared against a stamp |
| `SYSTEM_TIME` | OS wall clock; jumps when NTP/timesyncd steps it (a Jetson without an RTC battery boots in 1970 and jumps forward once synchronized) | Never for message stamps |
| `STEADY_TIME` | Monotonic, never adjusted | Timeouts, time since receipt, loop and executor-delay measurement |

Never subtract across clocks. Pick the clock by what the two times describe:

- **Age of the data** (`now - msg.header.stamp`). The stamp is ROS_TIME, so
  compute on the node's own ROS clock (`self.get_clock().now()`). On a real
  robot that is the wall clock: it inherits every NTP/timesyncd step and, across
  hosts, the offset between their clocks. Treat a negative or implausibly large
  age as a clock fault, not as data.
- **Time since receipt, timeouts, executor delay.** Record `time.monotonic()`
  (or read a `STEADY_TIME` clock) when the callback receives the message, and
  compare it later with the same clock. A clock step cannot move it.

`time.monotonic()` against a stamp is meaningless in both directions, since the
two have different origins. Note the clock a stamp came from before computing
with it (one review found latency computed across the two clocks after a
timesyncd step).

### Common time mistakes

```python
# BAD — breaks during rosbag playback and Gazebo simulation
import time
msg.header.stamp.sec = int(time.time())

# BAD — rclpy Time object, not a msg type
msg.header.stamp = self.get_clock().now()  # Python: missing .to_msg()

# GOOD — for data that is measured or computed at this moment
msg.header.stamp = self.get_clock().now().to_msg()
```

```cpp
// BAD — system time, not ROS time
msg->header.stamp = rclcpp::Clock(RCL_SYSTEM_TIME).now();

// GOOD — node's clock (respects use_sim_time), for data of this moment
msg->header.stamp = this->get_clock()->now();
```

## 3. Sensor data (`sensor_msgs`) implicit rules

Sensor messages have strict frame and data conventions that are **not enforced
by the compiler or serializer** — only by convention and downstream consumers.

### `sensor_msgs/msg/Imu`

```text
Header header
geometry_msgs/Quaternion orientation               # (x, y, z, w)
float64[9] orientation_covariance
geometry_msgs/Vector3 angular_velocity             # rad/s
float64[9] angular_velocity_covariance
geometry_msgs/Vector3 linear_acceleration          # m/s² (includes gravity!)
float64[9] linear_acceleration_covariance
```

- **Frame:** Typically `imu_link`.
- **Covariance rule:** If a specific measurement (orientation, angular velocity,
  or linear acceleration) is **not available** from the sensor, you MUST set the
  first element of its covariance matrix to `-1.0`.

  ```python
  # IMU does not provide orientation data
  msg.orientation_covariance[0] = -1.0
  ```

- **Units:** `linear_acceleration` **includes gravity** (e.g., ~9.81 m/s² on
  Z-axis when resting flat on a table).
- **Gravity convention:** When the IMU is level and stationary,
  `linear_acceleration.z ≈ +9.81` (gravity points upward in sensor frame).

### `sensor_msgs/msg/LaserScan`

```text
Header header
float32 angle_min         # start angle (rad)
float32 angle_max         # end angle (rad)
float32 angle_increment   # angular step (rad)
float32 time_increment    # time between measurements (s)
float32 scan_time         # time between full scans (s)
float32 range_min         # minimum valid range (m)
float32 range_max         # maximum valid range (m)
float32[] ranges          # range data (m)
float32[] intensities     # intensity data (optional, device-specific)
```

- **Frame:** Typically `laser_link` or `lidar_link`. Z-axis points UP,
  X-axis points forward.
- **Angle convention:** `angle_min` and `angle_max` are in radians.
  Zero is directly forward (positive X-axis). Counter-clockwise is positive.
- **Special values (REP-117):** Use `+Infinity` for no return within the useful
  range, `-Infinity` for a detection too close to quantify, and `NaN` for an
  erroneous measurement. Finite values outside `[range_min, range_max]` are
  discarded but do not carry those special meanings.
  **Do NOT use `0.0` for no return** — that looks like an obstacle at zero distance.

Source: [REP-117 informational distance measurements](https://github.com/ros-infrastructure/rep/blob/master/rep-0117.rst).

### `sensor_msgs/msg/Image`

```text
Header header
uint32 height
uint32 width
string encoding           # "rgb8", "bgr8", "mono8", "16UC1", "32FC1", etc.
uint8 is_bigendian
uint32 step               # row length in bytes
uint8[] data              # actual pixel data
```

- **Stamp:** The time the image was acquired. A processed image keeps the header of its
  source image (Section 2).
- **Frame:** CRITICAL — use `camera_optical_frame`, **NOT** `camera_link`.
  - Standard robotics frame (`camera_link`): X-forward, Y-left, Z-up
  - Optical frame (`camera_optical_frame`): X-right, Y-down, Z-forward (into scene)
  - The rotation between them is `rpy="-π/2 0 -π/2"` in the URDF joint.
- **Encoding:** Use standard strings such as `"rgb8"`, `"bgr8"`, `"mono8"`,
  `"16UC1"`, or `"32FC1"`. The encoding defines channel type and layout; a
  depth-image contract supplies the physical unit.
- **`step`:** The full row length in bytes, including any padding. A tightly
  packed `rgb8` image uses `width × 3`, but publishers may use a larger stride.
  Consumers must advance by `step`, and `data` must contain `step × height` bytes.

Source: [Humble Image definition](https://github.com/ros2/common_interfaces/blob/humble/sensor_msgs/msg/Image.msg).

### `sensor_msgs/msg/JointState`

```text
Header header
string[] name             # joint names
float64[] position        # radians (revolute) or meters (prismatic)
float64[] velocity        # rad/s or m/s
float64[] effort          # Nm or N
```

- **Array alignment:** each of `position`, `velocity`, and `effort` is either
  empty or has the same length as `name` (the message definition: "All arrays in
  this message should have the same size, or be empty"), and the indices
  correspond 1:1: `position[i]` is the position of `name[i]`.
- **Partial data allowed:** If velocity or effort data is unavailable, the
  array MAY be empty (length 0). But if it has any elements, it must have
  ALL elements (same length as `name`). No partial arrays.
- **Joint order:** Not guaranteed to be the same across publishers. Always
  look up by name, never assume index order.

```cpp
// GOOD — look up by name, and check the array before indexing it. An empty
// position array means "no position provided", which is not the same as 0.0.
if (!msg->position.empty() && msg->position.size() != msg->name.size()) {
  RCLCPP_WARN(get_logger(), "JointState: %zu names but %zu positions; message ignored",
              msg->name.size(), msg->position.size());
  return;
}
for (size_t i = 0; i < msg->name.size(); ++i) {
  if (msg->name[i] == "joint_1" && !msg->position.empty()) {
    double pos = msg->position[i];
  }
}

// BAD — assumes fixed index order
double pos = msg->position[0];  // Which joint is this? Depends on publisher!
```

## 4. Geometry and navigation (`geometry_msgs`, `nav_msgs`)

### `nav_msgs/msg/Odometry`

```text
Header header
string child_frame_id
geometry_msgs/PoseWithCovariance pose
geometry_msgs/TwistWithCovariance twist
```

- **Frame semantics:**
  - `header.frame_id`: The fixed world frame (usually `odom`)
  - `child_frame_id`: The moving robot frame (usually `base_link`)
- **Data meaning:**
  - `pose.pose`: The position and orientation of `child_frame_id` **in**
    `header.frame_id`
  - `twist.twist`: The velocity of `child_frame_id` expressed **in**
    `child_frame_id` (NOT in the odom frame!)
- **This is the #1 misunderstanding:** The twist is body-frame velocity.
  `twist.twist.linear.x` is forward speed of the robot, regardless of its
  heading in the odom frame.

### `geometry_msgs/msg/Quaternion`

```text
float64 x 0
float64 y 0
float64 z 0
float64 w 1   # Identity default in Foxy and current ROS 2 definitions
```

- **Must always be normalized:** `x² + y² + z² + w² = 1`
- **Foxy and current ROS 2 definitions default to `(0,0,0,1)` (identity).**
- **Still explicitly initialize `w = 1.0`** when constructing quaternions in
  manually populated or externally supplied data paths, and reject a zero norm.

```cpp
// Foxy and current ROS 2: default construction gives the identity
geometry_msgs::msg::Quaternion q;  // q.w is already 1.0

// Still recommended: explicit initialization for clarity
geometry_msgs::msg::Quaternion q;
q.w = 1.0;  // redundant for the message default but clear and safe

// GOOD — from yaw angle
tf2::Quaternion tf_q;
tf_q.setRPY(0, 0, yaw);
auto q = tf2::toMsg(tf_q);  // properly normalized
```

```python
# GOOD — Python identity quaternion
from geometry_msgs.msg import Quaternion
q = Quaternion(x=0.0, y=0.0, z=0.0, w=1.0)

# GOOD — from yaw
from tf_transformations import quaternion_from_euler
quat = quaternion_from_euler(0, 0, yaw)  # returns (x, y, z, w)
```

### `nav_msgs/msg/Path`

```text
Header header
geometry_msgs/PoseStamped[] poses
```

- **All poses must be in the same frame** as `header.frame_id`.
- Each pose in the array should have its own timestamp (for time-parameterized paths)
  or all timestamps set to zero (for purely spatial paths).

### `nav_msgs/msg/OccupancyGrid`

```text
Header header
MapMetaData info          # resolution, width, height, origin
int8[] data               # occupancy values
```

- **Cell values:** the message definition calls them "application dependent", so what a
  value means depends on the publisher. Take the threshold from the publisher's
  contract, and test for negative values first:

  | Publisher | Unknown | Free | Occupied | Between |
  |---|---|---|---|---|
  | `nav2_map_server`, `trinary` mode (default) | `-1` | `0` | `100` | not used |
  | `nav2_map_server`, `scale` mode | `-1` | `0` | `100` | occupancy, scaled |
  | `nav2_map_server`, `raw` mode | `-1` | the pixel value as it is | the pixel value as it is | pixel values up to `100` |
  | Nav2 costmap topics | `-1` | `0` | `100` lethal, `99` inscribed | `1`–`98`: scaled cost, not a probability |
  | A binary grid (the example of the message definition) | `-1` | `0` | `1` | not used |

  A check for `== 100` finds no obstacle in a binary grid and misses the cells of a
  costmap where the robot center would already be in collision (`99`).
- **Data layout:** Row-major, starting from the origin (lower-left corner).
  Index = `y * width + x`.

## 5. Joint and control messages

### `trajectory_msgs/msg/JointTrajectory`

```text
Header header
string[] joint_names
JointTrajectoryPoint[] points
```

Each `JointTrajectoryPoint` contains:

```text
float64[] positions       # target positions
float64[] velocities      # target velocities (optional)
float64[] accelerations   # target accelerations (optional)
float64[] effort          # target effort (optional)
builtin_interfaces/Duration time_from_start
```

- **`time_from_start`:** Time relative to `header.stamp`, NOT absolute time.
  Point at `time_from_start = 2.0s` means "reach this configuration 2 seconds
  after the trajectory starts."
- **Array alignment:** `positions` must have the same length as `joint_names`.
  `velocities`, `accelerations`, and `effort` are either empty (not specified)
  or the same length as `joint_names`.
- **Ordering:** Points must be ordered by increasing `time_from_start`.

### `control_msgs/action/FollowJointTrajectory`

This is the standard action used by ros2_control's `JointTrajectoryController`
and MoveIt 2.

- **Goal tolerances:** Specify per-joint position/velocity/acceleration
  tolerance for accepting the goal as reached.
- **Path tolerances:** If the robot deviates from the trajectory beyond path
  tolerance at any point, the action is aborted.
- **Result codes:**
  - `SUCCESSFUL = 0`
  - `INVALID_GOAL = -1`
  - `INVALID_JOINTS = -2`
  - `OLD_HEADER_TIMESTAMP = -3`
  - `PATH_TOLERANCE_VIOLATED = -4`
  - `GOAL_TOLERANCE_VIOLATED = -5`

## 6. Point cloud structure (`PointCloud2`)

```text
Header header
uint32 height             # 1 for unorganized, rows for organized
uint32 width              # points per row
PointField[] fields       # describes data layout
bool is_bigendian
uint32 point_step         # bytes per point
uint32 row_step           # bytes per row
uint8[] data              # raw binary data
bool is_dense             # true = no invalid points (no NaN/Inf)
```

### Field layout

The `fields` array describes what data each point contains:

| Common field name | Offset (typical) | Datatype | Size | Description |
|---|---|---|---|---|
| `x` | 0 | FLOAT32 (7) | 4 | X coordinate (meters) |
| `y` | 4 | FLOAT32 (7) | 4 | Y coordinate (meters) |
| `z` | 8 | FLOAT32 (7) | 4 | Z coordinate (meters) |
| `rgb` or `rgba` | 16 | FLOAT32 (7) or UINT32 (6) | 4 | Packed color: the bits of a uint32 `0xAARRGGBB` |
| `intensity` | 12 | FLOAT32 (7) | 4 | Reflectance intensity |
| `ring` | 16 | UINT16 (4) | 2 | LiDAR ring/layer number |

### Key conventions

- **`is_dense`:** When `true`, every point is valid (no NaN/Inf in xyz).
  When `false`, consumers MUST check for NaN before using each point.
  Many LiDARs produce non-dense clouds where invalid returns are NaN.
- **Organized vs unorganized:**
  - `height == 1`: Unorganized (flat list of points). `width` = total points.
  - `height > 1`: Organized (2D grid, like a depth image). Preserves spatial
    structure from the sensor.
- **Packed RGB:** Color is one 4-byte field that holds the bits of a uint32. Its
  `datatype` may be FLOAT32 or UINT32 and its name `rgb` or `rgba`: look at `fields`.
  The iterators named `r`, `g` and `b` read all of these, in both byte orders:

  ```cpp
  #include <cstdint>
  #include <sensor_msgs/point_cloud2_iterator.hpp>

  template<class Function>
  void for_each_color(const sensor_msgs::msg::PointCloud2 & cloud, Function use)
  {
    sensor_msgs::PointCloud2ConstIterator<uint8_t> r(cloud, "r"), g(cloud, "g"), b(cloud, "b");
    for (; r != r.end(); ++r, ++g, ++b) {
      use(*r, *g, *b);
    }
  }
  ```

  A `float rgb` member that is already in host byte order (a point type of your own, or
  `pcl::PointXYZRGB` after `pcl::fromROSMsg()`) needs its bits copied:

  ```cpp
  #include <cstdint>
  #include <cstring>

  struct Color { uint8_t r, g, b; };

  inline Color unpack_rgb(const float & rgb)
  {
    static_assert(sizeof(float) == sizeof(uint32_t), "rgb must be a 32-bit float");
    uint32_t bits;
    std::memcpy(&bits, &rgb, sizeof(bits));  // C++20: std::bit_cast<uint32_t>(rgb)
    return {uint8_t(bits >> 16), uint8_t(bits >> 8), uint8_t(bits)};
  }
  ```

  Do not use `static_cast<uint32_t>(rgb)`, which converts the number, or
  `*reinterpret_cast<const uint32_t *>(&rgb)`, which breaks the aliasing rule: with
  optimization the compiler may read a wrong value.

- **Do NOT manually iterate `data[]` byte by byte.** Use PCL's
  `pcl::fromROSMsg()` or `sensor_msgs::PointCloud2Iterator` for safe access.

### Using PointCloud2Iterator (without PCL)

```cpp
#include <sensor_msgs/point_cloud2_iterator.hpp>

sensor_msgs::msg::PointCloud2 cloud;
// ... set header, height, width ...

sensor_msgs::PointCloud2Modifier modifier(cloud);
modifier.setPointCloud2FieldsByString(1, "xyz");
modifier.resize(100);

sensor_msgs::PointCloud2Iterator<float> iter_x(cloud, "x");
sensor_msgs::PointCloud2Iterator<float> iter_y(cloud, "y");
sensor_msgs::PointCloud2Iterator<float> iter_z(cloud, "z");

for (size_t i = 0; i < 100; ++i, ++iter_x, ++iter_y, ++iter_z) {
  *iter_x = points[i].x;
  *iter_y = points[i].y;
  *iter_z = points[i].z;
}
```

## 7. Camera intrinsics (`CameraInfo`)

```text
Header header
uint32 height
uint32 width
string distortion_model    # "plumb_bob" (5 params) or "equidistant" (4 params)
float64[] d                # distortion coefficients
float64[9] k               # 3x3 intrinsic camera matrix (row-major)
float64[9] r               # 3x3 rectification matrix
float64[12] p              # 3x4 projection matrix
uint32 binning_x           # 0 means 1 (no binning)
uint32 binning_y
RegionOfInterest roi       # in full-resolution pixels; all 0 means the full image
```

### Matrix meanings

**K (Intrinsic matrix, 3×3):**

```text
K = [fx  0  cx]
    [ 0 fy  cy]
    [ 0  0   1]
```

- `fx`, `fy`: Focal length in pixels
- `cx`, `cy`: Principal point (optical center) in pixels

**D (Distortion coefficients):**

- `plumb_bob` (radial-tangential): `[k1, k2, p1, p2, k3]` (5 values)
- `equidistant` (fisheye): `[k1, k2, k3, k4]` (4 values)

**P (Projection matrix, 3×4):**

```text
P = [fx'  0  cx' Tx]
    [ 0  fy' cy' Ty]
    [ 0   0   1   0]
```

- For monocular cameras: `Tx = 0` and `Ty = 0`. Normally `R` is identity and
  the left 3×3 portion of `P` equals `K`, but processed-image scaling or
  rectification may make `fx'`, `fy'`, `cx'`, and `cy'` differ from `K`.
- For a horizontal stereo pair: the first (left) camera has `Tx = 0` and `Ty = 0`. The
  second (right) camera has `Ty = 0` and `Tx = -fx' * B`, with the baseline `B` in meters.

Source: [Humble CameraInfo definition](https://github.com/ros2/common_interfaces/blob/humble/sensor_msgs/msg/CameraInfo.msg).

**R (Rectification matrix, 3×3):**

- Identity for monocular cameras.
- Aligns epipolar lines for stereo pairs.

### Usage rules

- **Always publish CameraInfo alongside Image** — downstream nodes
  (depth processing, AprilTag detection, visual SLAM) need intrinsics.
- **Timestamps must match** between Image and CameraInfo.
- **Generate from calibration**, not by hand — use `camera_calibration` package.
- **`width` and `height` are the resolution of the calibration**, which is not always the
  size of the Image. The size of the raw Image is:

  ```text
  image_width = (roi_width or width) / (binning_x or 1)
  image_height = (roi_height or height) / (binning_y or 1)
  ```

- **For a smaller image, use one of two forms, never both:**
  - Scale the calibration: `width`, `height`, `K` and `P`, also `Tx` and `Ty` in `P`, and
    keep `binning` and `roi` at 0 (as `image_proc::ResizeNode` does for a full image).
  - Keep the full-resolution calibration and set `binning` and `roi`
    (as `image_proc::CropDecimateNode` does).

  Consumers such as `image_geometry` apply `binning` and `roi` to `K` and `P` themselves:
  with a scaled `K` as well, they scale twice.

## 8. TF messages and QoS conventions

### `tf2_msgs/msg/TFMessage`

```text
geometry_msgs/TransformStamped[] transforms
```

- **One message can contain multiple transforms.** A single
  `robot_state_publisher` publishes all link transforms in one TFMessage.
- Published on two topics with different QoS:

| Topic | QoS Durability | QoS Reliability | Content |
|---|---|---|---|
| `/tf` | VOLATILE | RELIABLE | Dynamic transforms (change over time) |
| `/tf_static` | TRANSIENT_LOCAL | RELIABLE | Static transforms (fixed forever) |

- **Static transforms are latched:** while a static broadcaster runs, a late subscriber
  that also requests TRANSIENT_LOCAL receives the last message of this broadcaster: its
  current set of transforms, not the history. In Python, send all frames in one
  `sendTransform([...])` call; `references/tf2-urdf.md` has the release differences.
- **Dynamic transforms need continuous publishing.** If a broadcaster stops,
  its last samples stay in the buffer: a latest (time 0) lookup of that edge
  alone keeps succeeding with an old `header.stamp`, while a lookup through a
  chain that also contains a live edge fails with an extrapolation error after
  about the cache time (10 s by default). Check the stamp's age instead of
  waiting for a failure (`references/runtime-provenance.md` §7).

### Transform conventions

- **Each parent→child pair must have exactly ONE publisher.** Two nodes
  publishing the same transform interleave their samples in one history, so
  lookups flicker between them. ROS 2 tf2 prints no warning for this; find the
  publishers with `ros2 topic info /tf -v`.
- **Keep timestamps increasing per edge.** tf2 drops a sample older than the
  edge's newest stamp minus the cache time (10 s by default) with a
  `TF_OLD_DATA` warning; an older sample inside that window is inserted into
  the history in time order without any warning.
- **`tf2::TimePointZero`** (C++) or **`rclpy.time.Time()`** (Python) means
  "get the latest available transform" — use this for most lookups.

## 9. Action status codes

### `action_msgs/msg/GoalStatus`

Every ROS 2 action server reports goal status using these codes:

| Code | Constant | Meaning |
|---|---|---|
| 0 | `STATUS_UNKNOWN` | Goal status not set (should not occur) |
| 1 | `STATUS_ACCEPTED` | Goal accepted, waiting to be executed |
| 2 | `STATUS_EXECUTING` | Goal is currently being executed |
| 3 | `STATUS_CANCELING` | Cancel requested, still processing |
| 4 | `STATUS_SUCCEEDED` | Goal completed successfully |
| 5 | `STATUS_CANCELED` | Goal was canceled before completion |
| 6 | `STATUS_ABORTED` | Goal was aborted by the server (error) |

### Action feedback conventions

- **Feedback should be lightweight** — published at high frequency during execution.
  Do not put large data (images, point clouds) in feedback.
- **The result is not a topic.** It is ready when the goal reaches a terminal state
  (SUCCEEDED, CANCELED, or ABORTED), and a client asks for it through the get-result
  service: `get_result_async()` in `rclpy`, `result_callback` in `rclcpp_action`.
  Feedback and status are topics.
- **The server keeps a result for a limited time** after the goal ended. The default is
  15 minutes on Humble and 10 seconds from Jazzy on, but for `rclpy` servers still 15
  minutes on Jazzy. A client that asks later gets status `UNKNOWN`. To change it, set
  `result_timeout` of the server (seconds in `rclpy`; in `rclcpp_action` it is
  `result_timeout.nanoseconds` of the server options).
- **Goal IDs are UUIDs** — unique across the system and across time.

```python
# Checking action result
from action_msgs.msg import GoalStatus

if status == GoalStatus.STATUS_SUCCEEDED:
    self.get_logger().info('Goal succeeded')
elif status == GoalStatus.STATUS_ABORTED:
    self.get_logger().error('Goal aborted')
elif status == GoalStatus.STATUS_CANCELED:
    self.get_logger().warn('Goal canceled')
```

## 10. Diagnostic messages (`diagnostic_msgs`)

### diagnostic_msgs conventions

```python
from diagnostic_msgs.msg import DiagnosticStatus, DiagnosticArray, KeyValue

status = DiagnosticStatus()
status.level = DiagnosticStatus.OK      # 0=OK, 1=WARN, 2=ERROR, 3=STALE
status.name = 'my_robot: Motor Driver'  # Convention: "robot_name: Component"
status.hardware_id = 'motor_board_v2'   # Unique hardware identifier
status.message = 'Operating normally'
status.values = [
    KeyValue(key='voltage', value='24.1'),
    KeyValue(key='temperature_c', value='42.3'),
    KeyValue(key='error_count', value='0'),
]
```

Severity levels:

| Level | Value | Meaning |
|---|---|---|
| OK | 0 | Component operating normally |
| WARN | 1 | Degraded but functional |
| ERROR | 2 | Not functioning correctly |
| STALE | 3 | No recent data from component |

Use `diagnostic_updater` to publish diagnostics at regular intervals. See `references/debugging.md` for the updater pattern.

## 11. Covariance matrix conventions

Many messages (`Odometry`, `PoseWithCovariance`, `Imu`) flatten 2D covariance
matrices into 1D arrays in **row-major order**.

### 6×6 matrix (Pose or Twist in 3D)

Represented as `float64[36]`. Row/column order: **(x, y, z, roll, pitch, yaw)**.

```text
Index layout:
     x    y    z    R    P    Y
x [  0    1    2    3    4    5  ]
y [  6    7    8    9   10   11  ]
z [ 12   13   14   15   16   17  ]
R [ 18   19   20   21   22   23  ]
P [ 24   25   26   27   28   29  ]
Y [ 30   31   32   33   34   35  ]

Diagonal (variances): indices 0, 7, 14, 21, 28, 35
```

```python
# Set variance for x=0.1m, y=0.1m, yaw=0.05rad
covariance = [0.0] * 36
covariance[0] = 0.01    # x variance (0.1² m²)
covariance[7] = 0.01    # y variance
covariance[35] = 0.0025 # yaw variance (0.05² rad²)
```

### 3×3 matrix (IMU data)

Represented as `float64[9]`. Row/column order: **(x, y, z)**.

```text
Index layout:
     x   y   z
x [  0   1   2 ]
y [  3   4   5 ]
z [  6   7   8 ]

Diagonal (variances): indices 0, 4, 8
```

### Covariance rules

- **Known uncertainty:** Use measured or specified variances in the correct
  units (for example, m² and rad²). Do not replace unknown uncertainty with an
  arbitrary small positive number: that can give unreliable data excessive weight.
- **IMU covariance unknown:** In `sensor_msgs/msg/Imu`, an all-zero matrix means
  the measurement's covariance is unknown. The consumer must obtain or assume a
  covariance before using that measurement; it does not mean perfect accuracy.
- **IMU measurement unavailable:** Set the associated `covariance[0]` to `-1.0`
  when that measurement is not provided. The consumer should disregard it.
- **Other messages and filters:** `PoseWithCovariance` does not define the IMU
  sentinel conventions. Check the installed consumer's handling of zero or
  singular covariance. A zero variance may express an exact constraint or require
  special handling; neither a crash nor a default substitution is universal.

```python
# Measurement exists, but its covariance is unknown (IMU convention only).
msg.orientation_covariance = [0.0] * 9

# No orientation estimate is provided by this IMU.
msg.orientation_covariance[0] = -1.0

# Separate pose-message example: a measured 0.1 m standard deviation.
pose_msg.pose.covariance[0] = 0.1 ** 2
```

Sources: [Humble Imu definition](https://github.com/ros2/common_interfaces/blob/humble/sensor_msgs/msg/Imu.msg)
and [Humble PoseWithCovariance definition](https://github.com/ros2/common_interfaces/blob/humble/geometry_msgs/msg/PoseWithCovariance.msg).

## 12. Standard units (REP-103)

SI units and radians are the default. **The comment in the message definition wins:** some
standard messages document another unit, and the table names common ones. Do not choose
such a unit for a message that does not document it.

| Quantity | Unit | Notes |
|---|---|---|
| Position / Distance | meters (m) | Exception: raw depth images in millimeters (below) |
| Angle | radians (rad) | Joints, scans, IMU, orientation |
| Latitude / Longitude | degrees (°) | `sensor_msgs/NavSatFix`, `geographic_msgs/GeoPoint` |
| Linear velocity | m/s | |
| Angular velocity | rad/s | |
| Linear acceleration | m/s² | IMU includes gravity |
| Mass | kilograms (kg) | |
| Force | Newtons (N) | |
| Torque | Newton-meters (N·m) | |
| Frequency | Hertz (Hz) | Parameter values, not message fields |
| Temperature | Celsius (°C) | Exception to SI Kelvin (widely accepted in ROS) |
| Current | Amperes (A) | Battery monitoring |
| Voltage | Volts (V) | Battery monitoring |
| Charge / Capacity | ampere-hours (Ah) | `sensor_msgs/BatteryState`, not coulombs |

### Depth image unit exception

For a **REP-118 depth-image stream**, the canonical `32FC1` representation stores
depth in meters. The optional OpenNI raw representation uses a 16-bit unsigned
single-channel image in millimeters, conventionally `16UC1`, with zero meaning
invalid depth. The encoding strings alone do not assign physical units to a
generic `sensor_msgs/msg/Image`; the topic contract must identify it as depth.

| Encoding | Type | Unit | Max range |
|---|---|---|---|
| `16UC1` REP-118 raw depth | uint16 | millimeters | 65.535 m; zero is invalid |
| `32FC1` REP-118 canonical depth | float32 | meters | `NaN`/`±Inf` follow REP-117 |

Source: [REP-118 depth images](https://github.com/ros-infrastructure/rep/blob/master/rep-0118.rst).

### Quaternion normalization

Quaternions (`geometry_msgs/msg/Quaternion`) must always satisfy:

$$x^2 + y^2 + z^2 + w^2 = 1$$

- **`(0,0,0,0)` is invalid:** reject it; normalization cannot recover an orientation.
- **Identity (no rotation) is `(0,0,0,1)`.** The Humble message definition defaults
  to this value; explicitly initialize it when constructing an identity rotation.
- In C++, use `tf2::Quaternion::normalize()` only after checking that the
  components and norm are finite and the norm is nonzero. In Python, reject
  nonfinite or zero input and scale before computing the norm:

```python
import math


def normalize_xyzw(values):
    x, y, z, w = (float(value) for value in values)
    components = (x, y, z, w)
    scale = max(abs(value) for value in components)
    if not all(math.isfinite(value) for value in components) or scale == 0.0:
        raise ValueError("Quaternion must have finite components and be nonzero")
    # Scale first so extreme finite magnitudes cannot overflow or underflow.
    scaled = tuple(value / scale for value in components)
    norm = math.hypot(*scaled)
    return tuple(value / norm for value in scaled)
```

`tf_transformations.quaternion_multiply` composes quaternions; it does not
normalize them. Multiplying `(0,0,0,2)` by the identity still has norm 2.
Normalization fixes magnitude, not an incorrect frame, rotation order, or sensor
calibration.

Sources: [Humble Quaternion definition](https://github.com/ros2/common_interfaces/blob/humble/geometry_msgs/msg/Quaternion.msg)
and [tf_transformations implementation](https://github.com/DLu/tf_transformations/blob/main/tf_transformations/__init__.py).

## 13. Common failures and anti-patterns

| Anti-pattern | Why it fails | Fix |
|---|---|---|
| Using `0.0` for missing LiDAR data | Looks like an obstacle at zero distance | Use `Infinity` or `NaN` (or value outside `[range_min, range_max]`) |
| Passing a zero or nonfinite Quaternion | Invalid orientation; the consumer may reject the transform | Reject invalid values; use `(0,0,0,1)` for an intended identity |
| Image published in `camera_link` | Point clouds and detections rotated 90° | Publish in `camera_optical_frame` |
| Using all-zero IMU covariance for a missing measurement | Signals unknown uncertainty for an existing measurement, not missing data | Set `covariance[0] = -1.0` for the unavailable measurement |
| Using `time.time()` for `header.stamp` | Fails during rosbag playback or Gazebo simulation | Use the clock of the node: `get_clock()->now()` (C++), `get_clock().now().to_msg()` (Python) |
| Stamping an image when it is published | Decoding and queues make the stamp late; TF and fusion use the wrong pose | Stamp when the frame arrives, or copy the header of the source |
| Assuming JointState index order | Different publishers may order joints differently | Look up joint by `name`, never assume position by index |
| Replacing unknown covariance with an arbitrary `1e-6` | Implies unjustified confidence and can overweight the measurement | Use measured uncertainty or the message and consumer's explicit unknown-data handling |
| Manually iterating PointCloud2 `data[]` | Byte offset errors, endianness bugs | Use `pcl::fromROSMsg()` or `PointCloud2Iterator` |
| Not publishing CameraInfo with Image | 3D perception nodes silently fail | Always pair Image + CameraInfo on synchronized topics |
| Putting images in action feedback | Feedback published at high rate → bandwidth explosion | Use topics for streaming data, feedback for progress status only |
| Publishing same TF from two nodes | Frame flickers between two positions | Exactly one publisher per parent→child transform pair |
| `is_dense: true` with NaN in cloud | PCL algorithms crash on unexpected NaN | Set `is_dense: false` if any points may be NaN |
