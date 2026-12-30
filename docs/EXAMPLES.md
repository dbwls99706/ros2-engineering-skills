# Workflow examples

These examples compare a common first answer with the workflow the skill asks an
agent to follow. They are illustrations, not measured model outputs. Measured
comparisons need the paired captures described in
[EVIDENCE_CAPTURE.md](EVIDENCE_CAPTURE.md).

## A subscriber receives no sensor messages

> My ROS 2 subscriber isn't receiving any sensor messages. Help me fix it.

### Without the skill

The code changes before anyone has looked at the live endpoints:

```python
from rclpy.qos import qos_profile_sensor_data

sub = node.create_subscription(
    Image, '/camera/image_raw',
    callback, qos_profile_sensor_data)
```

This assumes that the publisher exists, that the type is correct, and that QoS is
the mismatch.

### With the skill

First look at the running system. These commands inspect the live ROS graph. Unlike a static
check, they may start a CLI daemon or a temporary ROS node:

```bash
ros2 topic list
ros2 topic type /camera/image_raw
ros2 topic info /camera/image_raw -v
ros2 node list --no-daemon
```

They show whether a publisher exists, the topic name and namespace, the message type,
and the offered and requested QoS of every endpoint. Discovery can be incomplete, so an
empty result does not prove that an endpoint is absent. Results can also differ with
`--no-daemon`, which does not use what the daemon already knows.

QoS is the cause only when they show a mismatch. Over DDS, a `BEST_EFFORT` publisher and a
`RELIABLE` subscriber do not match. `rmw_zenoh_cpp` does not refuse that pair, so look for
another cause there.

To repair a mismatch, first decide whether the application can lose messages. Then change
only the policy that does not match, on the subscriber or on the publisher.
`qos_profile_sensor_data` sets more than reliability: best effort, volatile, keep last, and
depth 5. A subscriber that used depth 100 would silently get 5.

[QOS_CASE_STUDY.md](QOS_CASE_STUDY.md) has an experiment that reproduces and repairs
this mismatch without hardware.

## A new LiDAR driver package

> Create a C++ driver package for my LiDAR sensor.

### Without the skill

```text
my_lidar_driver/
├── src/main.cpp
├── CMakeLists.txt
└── package.xml
```

This is a bare node. Its configuration, tests, resources, and shutdown are not
defined.

### With the skill

```text
my_lidar_driver/
├── include/my_lidar_driver/my_lidar_driver_node.hpp
├── src/my_lidar_driver_node.cpp
├── src/main.cpp
├── launch/bringup.launch.py
├── config/params.yaml
├── test/test_my_lidar_driver.cpp
├── test/test_bringup.py
├── CMakeLists.txt
└── package.xml
```

The agent chooses between `Node` and `LifecycleNode` from who owns and supervises the
device. It declares QoS, frames, timestamps, limits, and dependencies, and adds tests
that suit the ROS 2 distribution.

`scripts/create_package.py` can create the starting point. For C++, it generates a
`LifecycleNode`, the files above except `test/test_bringup.py`, and a `README.md`. The launch
test `test/test_bringup.py` is an example of what the agent then adds. The driver code for the
sensor is also still to be written.
