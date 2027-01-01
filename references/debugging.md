# Debugging and Diagnostics

## Table of contents

1. ros2 doctor and system diagnostics
2. rqt tools
3. Tracing with ros2_tracing (LTTng)
4. Performance profiling
5. rosbag2 recording and playback
6. GDB debugging for C++ nodes
7. Network and DDS debugging
8. Common crash patterns and post-mortem analysis
9. Common failures and fixes
10. Quick CLI reference

---

## 1. ros2 doctor and system diagnostics

### Quick health check

```bash
# Full system report
ros2 doctor --report

# Summary only (fast)
ros2 doctor

# Count warnings (for example a topic without subscribers) as failures
ros2 doctor --include-warnings

# Print the reports of failed checks only
ros2 doctor --report-failed
```

`ros2 wtf` is an alias for `ros2 doctor` -- both commands are equivalent.

### What ros2 doctor checks

`ros2 doctor` runs five checks on every distro from Humble to Rolling: platform
(distribution and its support status), network interfaces, topics that have a
publisher but no subscriber or the reverse, QoS compatibility of every
publisher/subscriber pair, and installed package versions (Jazzy and later can
skip this one with `--exclude-packages`). The topic check only warns, and
warnings count as failed checks only with `--include-warnings`. `ros2 doctor`
exits 0 whether or not a check fails, so read its output instead of using the
exit code as a gate.

### Expected output examples

**`ros2 doctor` (healthy system):**

```text
All 5 checks passed
```

**`ros2 doctor` (problem detected):** each finding is printed as a Python
warning on stderr, then the summary names the failed check categories
(`platform`, `network`, `topic`, `middleware`, `package`):

```text
.../ros2doctor/api/qos_compatibility.py: <line>: UserWarning: ERROR: QoS compatibility error found on topic '/scan': ...

1/5 check(s) failed

Failed modules: middleware
```

**`ros2 doctor --report` (abridged; Lyrical and later also print SERVICE LIST,
ACTION LIST and ROS ENVIRONMENT):**

```text
   ROS 2 INFORMATION
distribution name      : jazzy
distribution type      : ros2
distribution status    : active

   RMW MIDDLEWARE
middleware name    : rmw_cyclonedds_cpp

   TOPIC LIST
topic               : /cmd_vel
publisher count     : 1
subscriber count    : 1
topic               : /scan
publisher count     : 1
subscriber count    : 2
```

**`ros2 topic info /cmd_vel -v` (QoS mismatch diagnosis):**

```text
Type: geometry_msgs/msg/Twist

Publisher count: 1

Node name: nav2_controller
Node namespace: /
Topic type: geometry_msgs/msg/Twist
Endpoint type: PUBLISHER
GID: 01.0f.d0.1a.6c.3e.5a.8b.00.00.00.00.00.00.12.03
QoS profile:
  Reliability: BEST_EFFORT
  History (Depth): KEEP_LAST (1)
  Durability: VOLATILE
  Lifespan: Infinite
  Deadline: Infinite
  Liveliness: AUTOMATIC
  Liveliness lease duration: Infinite

Subscription count: 1

Node name: diff_drive_controller
Node namespace: /
Topic type: geometry_msgs/msg/Twist
Endpoint type: SUBSCRIPTION
GID: 01.0f.d0.1a.6c.3e.5a.8b.00.00.00.00.00.00.15.04
QoS profile:
  Reliability: RELIABLE            ← mismatch! subscriber won't receive messages
  History (Depth): KEEP_LAST (10)
  Durability: VOLATILE
  Lifespan: Infinite
  Deadline: Infinite
  Liveliness: AUTOMATIC
  Liveliness lease duration: Infinite
```

Use this output to diagnose QoS mismatches. With a DDS-based RMW, a `BEST_EFFORT` publisher and a `RELIABLE` subscriber do not connect, and no messages are delivered; `rmw_zenoh_cpp` connects them, so there the cause is another one. The reverse (`RELIABLE` publisher, `BEST_EFFORT` subscriber) is compatible. Compare the `Reliability` and `Durability` fields between publisher and subscriber. The GID is printed as dot-separated bytes: 16 bytes on Jazzy and later, 24 bytes on Humble.

**`ros2 topic hz /joint_states` (rate check):**

```text
average rate: 50.012
        min: 0.019s max: 0.021s std dev: 0.00048s window: 50
```

If the rate is significantly lower than expected (e.g., 30 Hz instead of 500 Hz), check the hardware interface update rate or serial bandwidth.

**`ros2 node info /controller_manager` (connection check):**

```text
/controller_manager
  Subscribers:
    /robot_description: [std_msgs/msg/String]
  Publishers:
    /joint_states: [sensor_msgs/msg/JointState]
    /robot_description: [std_msgs/msg/String]
    /rosout: [rcl_interfaces/msg/Log]
  Service Servers:
    /controller_manager/list_controllers: [controller_manager_msgs/srv/ListControllers]
    /controller_manager/load_controller: [controller_manager_msgs/srv/LoadController]
    /controller_manager/switch_controller: [controller_manager_msgs/srv/SwitchController]
  Action Servers:

  Action Clients:
```

If a node shows no publishers/subscribers when it should have them, the node is not spinning or has a namespace mismatch.

> **Introspection answers "what", not "which copy".** These commands describe
> the graph as the CLI daemon sees it. When the question is *which install
> prefix a node loaded, which YAML it actually read, who owns a TF edge, or
> whether a listed node is backed by one process or two*, use the audit
> procedure in `references/runtime-provenance.md`.

### Topic introspection

```bash
# List all topics with types
ros2 topic list -t

# Detailed QoS info for a topic
ros2 topic info /cmd_vel -v

# Message rate
ros2 topic hz /joint_states

# Bandwidth usage
ros2 topic bw /camera/image_raw

# Latency (requires header with timestamp)
ros2 topic delay /joint_states

# Echo messages (raw)
ros2 topic echo /cmd_vel

# Echo specific field
ros2 topic echo /joint_states --field position

# Echo once (don't stream)
ros2 topic echo /joint_states --once
```

### Node introspection

```bash
# List all nodes
ros2 node list

# Node details (publishers, subscribers, services, parameters)
ros2 node info /my_node

# List parameters
ros2 param list /my_node

# Get parameter value
ros2 param get /my_node publish_rate

# Describe parameter (type, range, description)
ros2 param describe /my_node publish_rate
```

### diagnostics framework

For production systems, use the `diagnostic_updater` to report component health:

```cpp
#include <diagnostic_updater/diagnostic_updater.hpp>

class SensorDriver : public rclcpp::Node
{
public:
  SensorDriver() : Node("sensor_driver"), diag_updater_(this)
  {
    diag_updater_.setHardwareID("lidar_unit_01");
    diag_updater_.add("Connection", this, &SensorDriver::check_connection);
    diag_updater_.add("Data Rate", this, &SensorDriver::check_data_rate);
  }

private:
  void check_connection(diagnostic_updater::DiagnosticStatusWrapper & stat)
  {
    if (is_connected_) {
      stat.summary(diagnostic_msgs::msg::DiagnosticStatus::OK, "Connected");
    } else {
      stat.summary(diagnostic_msgs::msg::DiagnosticStatus::ERROR, "Disconnected");
    }
    stat.add("Port", port_);
    stat.add("Reconnect attempts", reconnect_count_);
  }

  void check_data_rate(diagnostic_updater::DiagnosticStatusWrapper & stat)
  {
    if (current_rate_ > 25.0) {
      stat.summary(diagnostic_msgs::msg::DiagnosticStatus::OK,
                   "Rate nominal");
    } else if (current_rate_ > 10.0) {
      stat.summary(diagnostic_msgs::msg::DiagnosticStatus::WARN,
                   "Rate degraded");
    } else {
      stat.summary(diagnostic_msgs::msg::DiagnosticStatus::ERROR,
                   "Rate critical");
    }
    stat.add("Current rate (Hz)", current_rate_);
  }

  diagnostic_updater::Updater diag_updater_;
  bool is_connected_ = false;
  double current_rate_ = 0.0;
  std::string port_;
  int reconnect_count_ = 0;
};
```

View diagnostics:

```bash
ros2 topic echo /diagnostics
ros2 run rqt_robot_monitor rqt_robot_monitor
```

## 2. rqt tools

### Essential rqt plugins

```bash
# Node graph — see all nodes and their connections
ros2 run rqt_graph rqt_graph

# Console — view /rosout messages with filtering
ros2 run rqt_console rqt_console

# Dynamic reconfigure — edit parameters at runtime
ros2 run rqt_reconfigure rqt_reconfigure

# Topic monitor — stream topic data
ros2 run rqt_topic rqt_topic

# Service caller — call services interactively
ros2 run rqt_service_caller rqt_service_caller

# Image viewer
ros2 run rqt_image_view rqt_image_view

# Plot numeric values
ros2 run rqt_plot rqt_plot /joint_states/position[0] /joint_states/position[1]
```

### rqt_graph tips

- Use "Nodes/Topics (all)" to see the full picture
- Hide `/rosout` and `/parameter_events` to reduce clutter
- Refresh after launching new nodes

## 3. Tracing with ros2_tracing (LTTng)

Low-overhead tracing for analyzing callback latency, scheduling, and DDS behavior.

### Setup

```bash
# Install
sudo apt install ros-jazzy-ros2trace ros-jazzy-tracetools-analysis
sudo apt install lttng-tools babeltrace2

# Add user to tracing group
sudo usermod -aG tracing $USER
```

### Recording a trace

```bash
# Start tracing
# Start tracing (all ROS 2 tracepoints enabled by default)
ros2 trace start my_trace

# Run your system
ros2 launch my_robot_bringup robot.launch.py

# Stop tracing (Iron+; on Humble, use Ctrl+C on the interactive `ros2 trace`)
ros2 trace stop my_trace

# Traces are stored in ~/.ros/tracing/my_trace/
```

### Analyzing traces

```python
# Using tracetools_analysis (API is illustrative — verify against
# your distro's tracetools_analysis source; the internal data model
# may use different attribute names across versions)
from tracetools_analysis.loading import load_file
from tracetools_analysis.processor.ros2 import Ros2Handler

events = load_file('~/.ros/tracing/my_trace/')
handler = Ros2Handler.process(events)

# Get callback durations
for callback in handler.data.callback_instances:
    duration_ns = callback.duration
    print(f'Callback: {callback.callback_object}, Duration: {duration_ns/1e6:.3f} ms')
```

### Key tracepoints

| Tracepoint | What it tells you |
|---|---|
| `ros2:callback_start` / `callback_end` | Callback execution time |
| `ros2:rclcpp_publish` | When a message was published |
| `ros2:rclcpp_subscription_callback_added` | Subscription registration |
| `ros2:rcl_timer_init` | Timer creation with period |

## 4. Performance profiling

### CPU profiling with perf

```bash
# Record CPU profile for a running node
perf record -g -p $(pgrep -f '[d]river_node') -- sleep 10   # [d] keeps pgrep from matching this shell

# Generate flamegraph
perf script | stackcollapse-perf.pl | flamegraph.pl > flamegraph.svg
```

### Memory profiling with valgrind

```bash
# Check for memory leaks
valgrind --leak-check=full --show-leak-kinds=all \
  ros2 run my_robot_driver driver_node

# Heap profiling
valgrind --tool=massif \
  ros2 run my_robot_driver driver_node
ms_print massif.out.<pid>
```

### Callback latency measurement

```cpp
// Add to any node for lightweight latency monitoring
class LatencyMonitor
{
public:
  void tick()
  {
    auto now = std::chrono::steady_clock::now();
    if (last_.time_since_epoch().count() > 0) {
      auto dt = std::chrono::duration_cast<std::chrono::microseconds>(
        now - last_).count();
      count_++;
      total_us_ += dt;
      max_us_ = std::max(max_us_, dt);
      min_us_ = std::min(min_us_, dt);
    }
    last_ = now;
  }

  void report(rclcpp::Logger logger)
  {
    if (count_ > 0) {
      RCLCPP_INFO(logger,
        "Latency stats: avg=%.1f µs, min=%ld µs, max=%ld µs, count=%ld",
        static_cast<double>(total_us_) / count_, min_us_, max_us_, count_);
    }
  }

private:
  std::chrono::steady_clock::time_point last_;
  long count_ = 0;
  long total_us_ = 0;
  long max_us_ = 0;
  long min_us_ = std::numeric_limits<long>::max();
};
```

### TF buffer memory growth

The default `tf2_ros::Buffer` stores transform history with a 10-second window. If transforms are published at high frequency (e.g., 100 Hz for 50 frames), the buffer can grow significantly. Control with `cache_time`:

```cpp
// Limit TF buffer to 5 seconds of history (default is 10s)
auto tf_buffer = std::make_shared<tf2_ros::Buffer>(
  this->get_clock(),
  tf2::Duration(std::chrono::seconds(5)));
```

```python
# Python equivalent
from tf2_ros import Buffer
tf_buffer = Buffer(cache_time=rclpy.duration.Duration(seconds=5))
```

### rclpy reference cycle debugging

Python nodes that create circular references between callbacks and node state can cause memory leaks that the garbage collector delays collecting:

```python
import gc
import sys
gc.set_debug(gc.DEBUG_SAVEALL)  # Track uncollectable objects

# After a period of operation:
gc.collect()
for obj in gc.garbage:
    print(type(obj), sys.getrefcount(obj))
```

Common rclpy leak: storing `self` references in lambda callbacks that are stored as node members, creating `Node -> callback -> Node` cycles. Use `weakref` or explicit cleanup in `destroy_node()`.

## 5. rosbag2 recording and playback

### Recording

Humble takes topic names only as positional arguments and has no `--topics`;
Jazzy and Kilted accept both (positional is deprecated); Lyrical and Rolling
accept only `--topics`. The examples use `--topics`; on Humble drop the flag
and list the topics last.

```bash
# Record all topics
ros2 bag record -a -o my_bag

# Record specific topics
ros2 bag record -o sensor_data \
  --topics /joint_states /scan /imu/data /tf /tf_static

# Record with compression
ros2 bag record -o compressed_bag \
  --compression-mode message \
  --compression-format zstd \
  --topics /camera/image_raw /scan

# Record with max size and duration
ros2 bag record -o bounded_bag \
  --max-bag-size 1000000000 \
  --max-bag-duration 300 \
  --topics /scan
```

### Finalize the recording before you copy or judge it

A bag that is still being written is not a finalized recording artifact. rosbag2
writes `metadata.yaml` when the writer closes, so a directory copied while the
recorder runs may be incomplete or inconsistent. Stop the recorder cleanly, then
check the finalized metadata, the storage-file inventory, and per-topic message
counts with `ros2 bag info` before copying or drawing conclusions. If a recording
must survive an interactive SSH disconnect, decouple the recorder lifetime from
that session. Check free disk before recording, and, when retained or
transient-local data matters, match the recorder's QoS to the actual publisher.

Source: [SequentialWriter::close writes the metadata](https://github.com/ros2/rosbag2/blob/humble/rosbag2_cpp/src/rosbag2_cpp/writers/sequential_writer.cpp).

### Playback

```bash
# Basic playback
ros2 bag play my_bag

# Play with simulated time (required for use_sim_time nodes)
ros2 bag play my_bag --clock

# Play at half speed
ros2 bag play my_bag --rate 0.5

# Play specific topics only
ros2 bag play my_bag --topics /scan /tf

# Loop playback
ros2 bag play my_bag --loop

# Start from specific timestamp
ros2 bag play my_bag --start-offset 10.5
```

### Bag inspection

```bash
# Bag metadata
ros2 bag info my_bag
```

```text
# Output (Jazzy-style; Humble has no ROS Distro line and defaults to sqlite3 .db3;
# Start/End, service and action lines omitted):
Files:             my_bag_0.mcap
Bag size:          150.2 MiB
Storage id:        mcap
ROS Distro:        jazzy
Duration:          30.500000000s
Messages:          25000
Topic information: Topic: /joint_states | Type: sensor_msgs/msg/JointState | Count: 15000 | Serialization Format: cdr
                   Topic: /scan | Type: sensor_msgs/msg/LaserScan | Count: 5000 | Serialization Format: cdr
                   Topic: /tf | Type: tf2_msgs/msg/TFMessage | Count: 5000 | Serialization Format: cdr
```

### Programmatic bag processing (Python)

```python
from rosbag2_py import SequentialReader, StorageOptions, ConverterOptions
from rclpy.serialization import deserialize_message
from sensor_msgs.msg import LaserScan

reader = SequentialReader()
storage_options = StorageOptions(
    uri='my_bag',
    storage_id='mcap')  # MCAP is the default format since Iron; use 'sqlite3' for Humble compatibility
converter_options = ConverterOptions(
    input_serialization_format='cdr',
    output_serialization_format='cdr')
reader.open(storage_options, converter_options)

# Lyrical deprecates read_next() and Rolling removes it; read_next_ext() also
# returns the send timestamp. Both report the recorder's receive time.
read_ext = getattr(reader, 'read_next_ext', None)
while reader.has_next():
    if read_ext is not None:
        topic, data, timestamp, _send_timestamp = read_ext()
    else:
        topic, data, timestamp = reader.read_next()
    if topic == '/scan':
        msg = deserialize_message(data, LaserScan)
        print(f't={timestamp/1e9:.3f}s, ranges={len(msg.ranges)} points')
```

### MCAP format features (Iron+)

MCAP became the default bag format in Iron (and continues in Jazzy/Kilted/Rolling), replacing SQLite3. It offers faster writes, better compression, and indexed random access.

```bash
# Record with MCAP (default in Iron+)
ros2 bag record -a -o my_bag

# Record with compression (recommended for production)
ros2 bag record -a -o my_bag --compression-mode file --compression-format zstd

# Inspect MCAP file
ros2 bag info my_bag

# Convert SQLite3 bag to MCAP (requires a YAML config file)
# 1. Create convert_config.yaml:
#    output_bags:
#      - uri: new_bag
#        storage_id: mcap
#        all: true
# 2. Run:
ros2 bag convert -i old_bag -o convert_config.yaml
```

Compression comparison:

| Format | Speed | Ratio | Best for |
|---|---|---|---|
| zstd | Fast write, fast read | ~3-5x | Production recording (default choice) |
| lz4 | Very fast write | ~2-3x | Real-time recording with CPU constraints |
| None | Fastest | 1x | Short recordings, maximum write throughput |

### Foxglove Studio

Foxglove Studio is a modern alternative to rqt for visualization and debugging. It can:

- Open MCAP files directly for offline analysis
- Connect to live ROS 2 systems via Foxglove WebSocket bridge
- Render 3D scenes, plots, images, and diagnostics in a web-based UI
- Share dashboards across teams

```bash
# Install Foxglove bridge for live connection
sudo apt install ros-jazzy-foxglove-bridge
ros2 launch foxglove_bridge foxglove_bridge_launch.xml
# Open https://app.foxglove.dev and connect to ws://localhost:8765
```

## 6. GDB debugging for C++ nodes

### Launch with GDB

```bash
# Attach GDB to a running node
ros2 run --prefix 'gdb -ex run --args' my_robot_driver driver_node

# Or use launch file prefix
Node(
    package='my_robot_driver',
    executable='driver_node',
    prefix=['gdb', '-ex', 'run', '--args'],
    output='screen',
)
```

### Core dump analysis

```bash
# Enable core dumps
ulimit -c unlimited
echo '/tmp/core.%e.%p' | sudo tee /proc/sys/kernel/core_pattern

# After crash, analyze with GDB
gdb /path/to/driver_node /tmp/core.driver_node.12345

# In GDB:
(gdb) bt          # backtrace
(gdb) bt full     # backtrace with variables
(gdb) thread apply all bt  # all thread backtraces
```

### AddressSanitizer (ASan) for memory bugs

```cmake
# Add to CMakeLists.txt for debug builds
if(CMAKE_BUILD_TYPE MATCHES "Debug")
  add_compile_options(-fsanitize=address -fno-omit-frame-pointer)
  add_link_options(-fsanitize=address)
endif()
```

```bash
colcon build --packages-select my_robot_driver \
  --cmake-args -DCMAKE_BUILD_TYPE=Debug
```

## 7. Network and DDS debugging

### Discovery issues

```bash
# Check if nodes can discover each other
ros2 daemon stop && ros2 daemon start

# Verify DDS domain
echo $ROS_DOMAIN_ID

# Check multicast connectivity
ros2 multicast receive &
ros2 multicast send

# CycloneDDS debug logging
export CYCLONEDDS_URI='<CycloneDDS><Domain><Tracing><Verbosity>finest</Verbosity><OutputFile>/tmp/cdds.log</OutputFile></Tracing></Domain></CycloneDDS>'
```

### Common network problems

```bash
# Firewall blocking DDS
sudo ufw allow 7400:7500/udp   # DDS discovery range
sudo ufw allow 7400:7500/tcp

# Check if multicast is enabled on interface
ip maddr show

# Force specific network interface
export CYCLONEDDS_URI='<CycloneDDS><Domain><General><Interfaces><NetworkInterface name="eth0"/></Interfaces></General></Domain></CycloneDDS>'
```

Pinning an interface is a change to every process that reads that variable,
not a diagnostic. Before it: read each running process's DDS configuration
(`/proc/<pid>/environ` for `CYCLONEDDS_URI`, `FASTRTPS_DEFAULT_PROFILES_FILE` and, on Kilted and later, `FASTDDS_DEFAULT_PROFILES_FILE`,
`references/runtime-provenance.md` §2); a launcher-exported URI is the live
configuration, not the file in the repository. After it: verify with the full
graph running and an A/B/A toggle, not with `ros2 topic list` alone. On a
multi-homed robot, pinning the wired interface can silently break onboard
traffic that was crossing Wi-Fi (one field case lost LiDAR forwarding and
localization until the pin was reverted).

### Localhost-only debugging

```bash
# Isolate from other ROS 2 systems
# Jazzy+ (preferred):
export ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST
# Humble (or Jazzy backward-compatible):
# export ROS_LOCALHOST_ONLY=1  # Deprecated in Jazzy+
export ROS_DOMAIN_ID=42
```

## 8. Common crash patterns and post-mortem analysis

### Segfault in callback (use-after-free)

```text
Symptom: Segfault when subscription callback fires after node destruction
Cause: Lambda captures `this` but node is destroyed
Fix: Use weak_from_this() or ensure proper shutdown ordering
```

```cpp
// BAD — captures raw `this`, crashes if node is destroyed
auto sub = create_subscription<Msg>("topic", 10,
  [this](const Msg::SharedPtr msg) { process(msg); });

// GOOD — use weak_ptr to detect destroyed node
auto weak_node = weak_from_this();
auto sub = create_subscription<Msg>("topic", 10,
  [weak_node](const Msg::SharedPtr msg) {
    if (auto node = weak_node.lock()) {
      // Safe — node still exists
    }
  });
```

### Deadlock from synchronous service call

```text
Symptom: Node hangs, callbacks stop firing
Cause: Synchronous service call in executor callback
Fix: Use async_send_request with callback
```

### Memory leak from uncleared subscriptions

```text
Symptom: Memory grows steadily, node eventually OOM-killed
Cause: Creating subscriptions in callbacks without destroying old ones
Fix: Create all subscriptions in constructor/on_configure, never in callbacks
```

## 9. Common failures and fixes

| Symptom | Cause | Fix |
|---|---|---|
| "No executable found" for `ros2 run` | Package not built or not sourced | `colcon build`, `source install/setup.bash` |
| Node shows in `ros2 node list` but no topics | Node created but not spinning | Verify `rclcpp::spin()` or executor is running |
| Messages arrive with wrong timestamp | Clock skew between machines | Use NTP/PTP synchronization, or `use_sim_time` with `/clock` |
| `ros2 topic echo` shows nothing | QoS mismatch. Foxy's echo uses the `sensor_data` preset (BEST_EFFORT, VOLATILE; `ros2topic/verb/echo.py`), Humble and later adapt reliability and durability to the publisher. On Foxy a latched (TRANSIENT_LOCAL) topic shows nothing without an explicit durability | Read `ros2 topic info -v` first. Foxy: `ros2 topic echo --qos-reliability reliable --qos-durability transient_local /map` for latched topics, `--qos-reliability reliable` for reliable-only publishers |
| GDB shows `<optimized out>` for variables | Release build | Build with `-DCMAKE_BUILD_TYPE=Debug` or `RelWithDebInfo` |
| Bag playback too fast | Missing `--clock` flag | Add `--clock` and set `use_sim_time: true` on nodes |
| Copied bag has no `metadata.yaml` or fewer messages | Copied while the recorder was still writing | Stop the recorder cleanly; verify with `ros2 bag info`; copy the finalized directory (§5) |
| RViz or another viewer shows nothing, or a replay looks empty | Several causes look alike: no window, no publisher, a QoS mismatch, no transform at the message stamp, two clocks, data that was never recorded | Walk "Blank display or empty replay" below and stop at the first step that fails |
| rqt_graph shows disconnected nodes | Nodes on different DDS domains | Verify `ROS_DOMAIN_ID` is the same on all machines |
| valgrind reports leaks in rclcpp | Known ROS 2 library allocations (not true leaks) | Suppress ROS 2 internal allocations, focus on your code |

### Blank display or empty replay

"Nothing shows" has several causes that look the same on screen. Take them in
order and stop at the first step that fails. Every step reads the graph or a
file: no motion command is needed, and none of the steps needs the viewer
itself. Put in the topic, type and frames under test; nothing below assumes a
middleware, a domain, a topic name or a rate.

**1. What output was asked for.** A desktop window, an off-screen capture and
an offline replay have different producers. For a capture, open a saved frame
before anything else: a process that exits normally has not thereby drawn
anything. Where no display is set (`echo "$DISPLAY"` is empty: a container, a
remote shell), a viewer has no window to draw in unless a virtual display was
set up for it: RViz then fails to start rather than show an empty scene.

**2. Whether data flows at all.**

```bash
ros2 topic list -t                 # is the topic there, with the expected type?
ros2 bag info <bag>                # replay: is it in the bag, with messages?
ros2 topic info -v <topic>         # every publisher and subscription with its QoS
ros2 topic echo <topic> --once     # one message
```

A CLI subscriber is a subscriber with a QoS of its own. When it stays silent,
read `ros2 topic info -v` before concluding that nothing is published. To ask
whether a subscriber with the display's QoS would receive the topic, subscribe
with that QoS:

```bash
ros2 topic echo <topic> --once --qos-reliability reliable --qos-durability transient_local
```

These options of `ros2 topic echo` exist from Humble to Lyrical. `ros2 topic
hz` takes them on Kilted and Lyrical and not on Humble or Jazzy. A topic that
is published once (`/tf_static`, a map) is checked with `echo --once`, not
`hz`.

**3. Whether the display's subscription matches.** Each RViz topic display has
its own QoS under Topic: Depth, History Policy, Reliability Policy, Durability
Policy. With a DDS-based RMW, a Reliable display does not connect to a
BEST_EFFORT publisher, which sensor drivers commonly are, and a Transient Local
display does not connect to a VOLATILE publisher; `rmw_zenoh_cpp` connects both
pairs. A Volatile display that starts after a latched message was
published never receives it. While the viewer runs, `ros2 topic info -v <topic>`
lists its subscription beside the publishers: compare the two.

The display's own status is not this evidence. With a Reliable display on a
BEST_EFFORT publisher over DDS, RViz on Kilted drew nothing and still showed
`Status: Ok` for the display; what told the two apart was `ros2 topic info -v`
and the line `New publisher discovered on topic '<topic>', offering
incompatible QoS` in the viewer's log.

For a bag, compare the recorded publishers with the display's QoS before
playing:

```bash
python3 scripts/rosbag2_qos_checker.py <bag> --sub reliable,volatile,keep_last,5
```

That compares what was recorded, not what the player offers. A file given with
`--qos-profile-overrides-path` comes first. Without one, a player that reads
the recorded profiles offers them only when the recorded publishers of the
topic agree in reliability, durability, deadline and liveliness, and falls back
to its default publisher profile when they differ. So confirm what is offered
with `ros2 topic info -v <topic>` while the bag plays. A recorded profile with a
field left out or damaged is a different case: on Kilted `ros2 bag play` and
`ros2 bag info` refused such a bag with `Exception on parsing info file`.

**4. Whether there is a transform at the message's time.** The Fixed Frame has
to exist and be connected to the message's `header.frame_id`. A Fixed Frame
that does not exist shows as `Global Status: Error`, not on the display.

```bash
ros2 run tf2_tools view_frames                           # the tree as it is now
ros2 run tf2_ros tf2_echo <fixed_frame> <message_frame>  # the latest transform
```

Both answer for now. `tf2_echo` without options looks up the latest transform,
and a latest transform can exist while there is none at the time the message
was stamped. Its `-t <seconds>` option does not settle that either: from
Humble to Lyrical the value is read with `std::stof`, a 32-bit float, so a
stamp in seconds since the epoch is moved by up to about a minute. To look up
exactly the message's time, hand `header.stamp` to the buffer unchanged:

```python
import rclpy
from rclpy.clock import Clock, ClockType
from rclpy.node import Node
from rclpy.qos import qos_profile_sensor_data
from rclpy.time import Time
from tf2_ros import Buffer, TransformException, TransformListener
from sensor_msgs.msg import PointCloud2  # the type of the topic under test

FIXED_FRAME = 'map'    # the display's Fixed Frame
TOPIC = '/points'      # the topic the display subscribes to
PERIOD = 1.0           # seconds between samples


class StampCheck(Node):
    """Looks up each message's frame in the fixed frame at the message stamp.

    A transform normally arrives a little after the data it belongs to, so a
    stamp is looked up one period after its message arrived, not at once. The
    period runs on a steady clock, so the check goes on while ROS time stands
    still."""

    def __init__(self):
        super().__init__('stamp_check')
        self.buffer = Buffer()
        self.listener = TransformListener(self.buffer, self)
        self.arrived, self.due = [], []
        self.ros_time = self.get_clock().now()
        self.create_subscription(PointCloud2, TOPIC, self.on_message, qos_profile_sensor_data)
        self.create_timer(PERIOD, self.check, clock=Clock(clock_type=ClockType.STEADY_TIME))

    def on_message(self, msg):
        self.arrived.append((msg.header.frame_id, Time.from_msg(msg.header.stamp)))

    def check(self):
        log = self.get_logger()
        now = self.get_clock().now()
        if now == self.ros_time:
            log.warning('ROS time did not change during the last sample period')
        self.ros_time = now
        if not self.arrived:
            log.info(f'no message on {TOPIC} during the last sample period')
        # tf2 reads time 0 as "the latest transform": not a lookup at a stamp.
        stamped = [(frame, stamp) for frame, stamp in self.due if stamp.nanoseconds]
        failures = []
        for frame, stamp in stamped:
            try:
                self.buffer.lookup_transform(FIXED_FRAME, frame, stamp)
            except TransformException as error:
                failures.append(f'{frame} -> {FIXED_FRAME}: {error}')
        if stamped:
            found = len(stamped) - len(failures)
            log.info(f'transform at the message stamp: {found} of {len(stamped)}')
        if len(stamped) < len(self.due):
            log.info(f'stamp 0: {len(self.due) - len(stamped)}, left out of the lookup')
        if failures:
            log.warning(failures[-1])
        self.due, self.arrived = self.arrived, []


rclpy.init()
rclpy.spin(StampCheck())
```

Start it with `--ros-args -p use_sim_time:=true` when the viewer runs that way.
Each line reports one thing, and they are independent of each other:

| Result | Reading |
|---|---|
| `N of N` | A transform exists at the message stamps. Look elsewhere |
| `extrapolation into the future`, by seconds or more | The data is stamped later than any transform: two clocks (live data with replayed transforms, `use_sim_time` on one side only), or the transforms stopped |
| `extrapolation into the past` | The stamp is older than what the buffer holds: stale or wrongly stamped data, or the reverse of the row above |
| frame does not exist, or the two frames are not connected | The tree, not the time: see `references/tf2-urdf.md` |
| `stamp 0: K` | K messages carry no stamp. They are left out of the lookup at the message stamp, because tf2 answers time 0 with the latest transform, and the count says nothing of them. On Kilted a PointStamped display drew such a message like a stamped one |
| `ROS time did not change during the last sample period` | The node's clock stood still. With `use_sim_time`, `/clock` not being received and a paused replay look the same here: step 5 |
| `no message on <topic> during the last sample period` | Step 2, not a transform. It is reported whether or not ROS time moves |

Looked up at once instead of a period later, a healthy live system fails on
every message by the few tens of milliseconds the transform trails the data.
That is not a fault, and RViz waits for it in the same way.

In this case too the display kept `Status: Ok` on Kilted: with replayed
transforms and live data stamped by the wall clock, the frames were drawn, the
data was not, and the viewer's log had `Message Filter dropping message: frame
'<frame>' at time <stamp>`.

**5. Whether the replay and the viewer share a clock.** `ros2 bag play <bag>
--clock` publishes `/clock`, and a node started with `use_sim_time:=true`
follows it. A viewer draws a bag that holds both the data and its transforms
either way, because both carry the stamps of the recording; a node that asks
for a transform at its own current time needs the shared clock. What breaks
the picture is a mix: replayed data beside a live node that stamps with the
wall clock, or `use_sim_time` on one side only. Step 4 shows it as an
extrapolation by the distance between the two clocks.

`/tf_static` is published once. A subscriber that joins after the player has
published it receives it only while the player is running, only when the
player offers TRANSIENT_LOCAL, and only when the subscriber requests
TRANSIENT_LOCAL, which a tf2 `TransformListener` does:

```bash
ros2 topic info -v /tf_static      # while playing: does the player offer TRANSIENT_LOCAL?
ros2 topic echo /tf_static --once --qos-reliability reliable --qos-durability transient_local
```

**6. Whether the recording holds what is expected on screen.** `ros2 bag info`
lists what was recorded. A bag of poses and markers replays poses and markers;
a point cloud appears only if the point cloud, or the data it is computed
from, was recorded. Say which of the two the replay is.

Report the first step that failed with its evidence, and which observation
would separate the explanations that remain.

## 10. Quick CLI reference

Commands grouped by task. Most introspection commands also have a `--help`
that shows distro-specific flags.

```bash
# Workspace
colcon build --symlink-install --packages-select my_pkg
colcon test --packages-select my_pkg
colcon graph --dot                       # dependency graph (DOT format)
source install/setup.bash

# Introspection
ros2 node list
ros2 topic list -t
ros2 topic info /topic_name -v          # shows QoS details
ros2 topic hz /topic_name
ros2 topic bw /topic_name
ros2 service list -t
ros2 action list -t
ros2 param list /node_name
ros2 param describe /node_name param
ros2 interface show std_msgs/msg/String

# ros2_control
ros2 control list_controllers
ros2 control list_hardware_interfaces
ros2 control list_hardware_components

# Debugging
ros2 doctor --report                    # alias: ros2 wtf
ros2 run tf2_tools view_frames
ros2 bag record -a -o my_bag
ros2 bag info my_bag
ros2 bag play my_bag --clock

# Lifecycle
ros2 lifecycle list /node_name
ros2 lifecycle set /node_name configure
ros2 lifecycle set /node_name activate
```

---

**See also:** `references/tf2-urdf.md` for TF tree debugging and frame diagnostics, `references/communication.md` for QoS mismatch diagnosis and topic introspection, `references/runtime-provenance.md` for auditing what a running system actually loaded, `references/system-diagnostics.md` for failures that originate outside the ROS graph.
