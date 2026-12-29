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

First look at the running graph. These commands only read it:

```bash
ros2 topic list
ros2 topic type /camera/image_raw
ros2 topic info /camera/image_raw -v
ros2 node list --no-daemon
```

They show whether a publisher exists, the topic name and namespace, the message type,
and the offered and requested QoS of every endpoint. The same code change is right
only when they show a QoS mismatch, for example a `BEST_EFFORT` publisher and a
`RELIABLE` subscriber.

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
├── test/test_driver.cpp
├── test/test_bringup.py
├── CMakeLists.txt
└── package.xml
```

The agent chooses between `Node` and `LifecycleNode` from who owns and supervises the
device. It declares QoS, frames, timestamps, limits, and dependencies, and adds tests
that suit the ROS 2 distribution. `scripts/create_package.py` generates a similar
starting point; its file names can differ.
