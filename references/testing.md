# Testing

## Table of contents

1. Unit testing with gtest (C++) and pytest (Python)
2. Node-level testing
3. launch_testing for integration tests
4. Configure-only plugin validation with hardware isolation
5. Mock hardware for ros2_control
6. Test fixtures and helpers
7. Code coverage
8. CI/CD pipeline design
9. Rosbag-based regression testing
10. Common failures and fixes
11. Verification levels

---

## 1. Unit testing with gtest (C++) and pytest (Python)

### gtest (C++)

```cpp
// test/test_controller_math.cpp
#include <gtest/gtest.h>
#include "my_robot_control/pid_controller.hpp"

class PIDTest : public ::testing::Test
{
protected:
  void SetUp() override
  {
    pid_ = std::make_unique<my_robot_control::PIDController>(1.0, 0.1, 0.01);
  }

  std::unique_ptr<my_robot_control::PIDController> pid_;
};

TEST_F(PIDTest, ZeroErrorProducesZeroOutput)
{
  double output = pid_->compute(0.0, 0.01);
  EXPECT_DOUBLE_EQ(output, 0.0);
}

TEST_F(PIDTest, ProportionalResponse)
{
  double output = pid_->compute(1.0, 0.01);
  EXPECT_GT(output, 0.0);  // Positive error → positive output
}

TEST_F(PIDTest, IntegralWindup)
{
  // Sustained error should accumulate
  double prev_output = 0.0;
  for (int i = 0; i < 100; ++i) {
    double output = pid_->compute(1.0, 0.01);
    EXPECT_GE(output, prev_output);  // Integral accumulates
    prev_output = output;
  }
}

TEST_F(PIDTest, DerivativeResponse)
{
  // Sudden change in error should produce derivative kick
  pid_->compute(0.0, 0.01);  // Baseline
  double output = pid_->compute(10.0, 0.01);  // Sudden error
  EXPECT_GT(output, 10.0);  // D-term adds to P-term
}
```

### CMakeLists.txt for gtest

```cmake
if(BUILD_TESTING)
  find_package(ament_lint_auto REQUIRED)
  ament_lint_auto_find_test_dependencies()

  find_package(ament_cmake_gtest REQUIRED)

  # Unit test (no ROS dependencies)
  ament_add_gtest(test_controller_math test/test_controller_math.cpp)
  target_link_libraries(test_controller_math ${PROJECT_NAME}_lib)

  # Unit test with ROS deps
  ament_add_gtest(test_node_logic test/test_node_logic.cpp)
  target_link_libraries(test_node_logic ${PROJECT_NAME}_lib rclcpp::rclcpp ${sensor_msgs_TARGETS})
endif()
```

### pytest (Python)

```python
# test/test_utils.py
import pytest
from my_robot_monitor.utils import clamp, moving_average


def test_clamp_within_range():
    assert clamp(5.0, 0.0, 10.0) == 5.0


def test_clamp_below_min():
    assert clamp(-1.0, 0.0, 10.0) == 0.0


def test_clamp_above_max():
    assert clamp(15.0, 0.0, 10.0) == 10.0


def test_moving_average_empty():
    ma = moving_average(window_size=5)
    assert ma.value is None


def test_moving_average_full_window():
    ma = moving_average(window_size=3)
    ma.add(1.0)
    ma.add(2.0)
    ma.add(3.0)
    assert ma.value == pytest.approx(2.0)
```

### setup.cfg for pytest

```ini
[tool:pytest]
testpaths = test
python_files = test_*.py
python_classes = Test*
python_functions = test_*
```

## 2. Node-level testing

### Testing a ROS 2 node (C++)

```cpp
// test/test_joint_publisher.cpp
#include <gtest/gtest.h>
#include <rclcpp/rclcpp.hpp>
#include <sensor_msgs/msg/joint_state.hpp>
#include "my_robot_driver/joint_publisher_node.hpp"

class JointPublisherTest : public ::testing::Test
{
protected:
  static void SetUpTestSuite() { rclcpp::init(0, nullptr); }
  static void TearDownTestSuite() { rclcpp::shutdown(); }

  void SetUp() override
  {
    node_ = std::make_shared<my_robot_driver::JointPublisher>();
    test_node_ = std::make_shared<rclcpp::Node>("test_helper");

    received_ = false;
    sub_ = test_node_->create_subscription<sensor_msgs::msg::JointState>(
      "joint_states", 10,
      [this](const sensor_msgs::msg::JointState::ConstSharedPtr msg) {
        last_msg_ = msg;
        received_ = true;
      });
  }

  bool spin_until_received(std::chrono::seconds timeout = std::chrono::seconds(5))
  {
    auto start = std::chrono::steady_clock::now();
    rclcpp::executors::SingleThreadedExecutor executor;
    executor.add_node(node_);
    executor.add_node(test_node_);

    while (!received_ &&
           std::chrono::steady_clock::now() - start < timeout)
    {
      executor.spin_some(std::chrono::milliseconds(10));
    }
    return received_;
  }

  std::shared_ptr<my_robot_driver::JointPublisher> node_;
  std::shared_ptr<rclcpp::Node> test_node_;
  rclcpp::Subscription<sensor_msgs::msg::JointState>::SharedPtr sub_;
  sensor_msgs::msg::JointState::ConstSharedPtr last_msg_;
  bool received_ = false;
};

TEST_F(JointPublisherTest, PublishesJointStates)
{
  ASSERT_TRUE(spin_until_received());
  EXPECT_FALSE(last_msg_->name.empty());
  EXPECT_EQ(last_msg_->name.size(), last_msg_->position.size());
}

TEST_F(JointPublisherTest, HasValidTimestamp)
{
  ASSERT_TRUE(spin_until_received());
  rclcpp::Time stamp(last_msg_->header.stamp);
  EXPECT_GT(stamp.nanoseconds(), 0);
}
```

### Testing a ROS 2 node (Python)

```python
# test/test_monitor_node.py
import pytest
import rclpy
from rclpy.executors import SingleThreadedExecutor
from std_msgs.msg import String
from my_robot_monitor.monitor_node import MonitorNode
import threading
import time


@pytest.fixture(scope='module')
def rclpy_init():
    rclpy.init()
    yield
    rclpy.shutdown()


@pytest.fixture
def monitor_node(rclpy_init):
    node = MonitorNode()
    yield node
    node.destroy_node()


def test_node_publishes_status(monitor_node):
    received = []
    helper = rclpy.create_node('test_helper')

    sub = helper.create_subscription(
        String, 'robot_status', lambda msg: received.append(msg), 10)

    executor = SingleThreadedExecutor()
    executor.add_node(monitor_node)
    executor.add_node(helper)

    # Spin for up to 3 seconds (monotonic: a wall-clock step must not end the wait)
    start = time.monotonic()
    while len(received) == 0 and time.monotonic() - start < 3.0:
        executor.spin_once(timeout_sec=0.1)

    assert len(received) > 0
    helper.destroy_node()
```

## 3. launch_testing for integration tests

### Basic launch integration test

```python
# test/test_driver_integration.launch.py
import unittest
import launch
import launch.actions
import launch_testing
import launch_testing.actions
import launch_testing.markers
from launch_ros.actions import Node
import rclpy
from sensor_msgs.msg import JointState

@launch_testing.markers.keep_alive
def generate_test_description():
    driver_node = Node(
        package='my_robot_driver',
        executable='driver_node',
        name='driver',
        # Wall clock: do NOT set use_sim_time here. use_sim_time is only
        # correct when something publishes /clock (Gazebo, or
        # `ros2 bag play --clock` as in section 9). With use_sim_time and
        # no /clock publisher, ROS time never advances — timer-driven
        # drivers publish nothing and the test hangs until timeout.
        parameters=[{
            'publish_rate': 50.0,
        }],
    )

    return (
        launch.LaunchDescription([
            driver_node,
            launch_testing.actions.ReadyToTest(),
        ]),
        {'driver': driver_node},
    )


class TestDriverIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rclpy.init()
        cls.node = rclpy.create_node('test_node')

    @classmethod
    def tearDownClass(cls):
        cls.node.destroy_node()
        rclpy.shutdown()

    def test_joint_states_published(self):
        """Verify driver publishes joint states within 5 seconds."""
        msgs_received = []

        sub = self.node.create_subscription(
            JointState, 'joint_states',
            lambda msg: msgs_received.append(msg), 10)

        end_time = self.node.get_clock().now() + rclpy.duration.Duration(seconds=5)
        while (self.node.get_clock().now() < end_time and
               len(msgs_received) == 0):
            rclpy.spin_once(self.node, timeout_sec=0.1)

        self.node.destroy_subscription(sub)
        self.assertGreater(len(msgs_received), 0,
                          'No JointState messages received within 5 seconds')

    def test_joint_state_has_correct_joints(self):
        """Verify joint names match expected configuration."""
        msg_received = [None]

        sub = self.node.create_subscription(
            JointState, 'joint_states',
            lambda msg: msg_received.__setitem__(0, msg), 10)

        end_time = self.node.get_clock().now() + rclpy.duration.Duration(seconds=5)
        while self.node.get_clock().now() < end_time and msg_received[0] is None:
            rclpy.spin_once(self.node, timeout_sec=0.1)

        self.node.destroy_subscription(sub)
        self.assertIsNotNone(msg_received[0])
        self.assertIn('joint_1', msg_received[0].name)


@launch_testing.post_shutdown_test()
class TestShutdown(unittest.TestCase):
    def test_exit_codes(self, proc_info):
        """Verify all processes exited cleanly."""
        launch_testing.asserts.assertExitCodes(proc_info)
```

### CMakeLists.txt for launch tests

```cmake
if(BUILD_TESTING)
  find_package(launch_testing_ament_cmake REQUIRED)
  add_launch_test(test/test_driver_integration.launch.py
    TIMEOUT 30
  )
endif()
```

### Running tests

```bash
# Run all tests for a package
colcon test --packages-select my_robot_driver

# View test results
colcon test-result --verbose

# Run specific launch test directly
launch_test test/test_driver_integration.launch.py
```

## 4. Configure-only plugin validation with hardware isolation

On a real robot you often need to verify that a new configuration loads —
plugin names resolve, parameters parse, pluginlib finds the classes —
**without** letting anything drive the actuators. Lifecycle nodes make this
possible: transition to `configure` only, read the logs, and exit without
ever reaching `active`.

**Configure-only is not a no-motion guarantee by itself.** `on_configure`
runs vendor code: a hardware driver or vendor plugin may open devices,
initialize hardware, or even command a posture during configure. Isolation
comes from the checklist, not from the lifecycle state alone.

### Isolation checklist (before touching lifecycle states)

- No pre-existing active controllers or lifecycle nodes:
  `ros2 lifecycle get` (no argument: every lifecycle node with its current
  state) and `ros2 control list_controllers` for controller states.
- Identify every consumer of `cmd_vel`-family topics and the actual actuator
  command topic: `ros2 topic info /cmd_vel -v` (and the vendor topic).
- Block independent output paths: cmd_vel mux priorities, teleop sources,
  watchdogs that auto-command, vendor drivers with their own outputs.
- Physically secure the robot where possible: motor enable off, e-stop
  engaged, robot on a stand.
- Confirm (from vendor docs or source) that the plugin's `on_configure`
  does not itself initialize motion or posture control.
- Compare `/cmd_vel`-family publishers and the actuator command topic
  before and after the check — nothing new should have published.

### Configure-only recipe (Nav2 controller_server example)

```bash
# 1. Launch the node(s) under test with your candidate params — unmanaged
#    by the lifecycle manager, so nothing auto-activates:
ros2 run nav2_controller controller_server \
  --ros-args --params-file candidate_nav2_params.yaml &

# 2. Transition to configure ONLY (never activate):
ros2 lifecycle set /controller_server configure

# 3. Read the logs. Successful pluginlib creation lines confirm plugin
#    names and parameter loading, e.g.:
#      Created controller : FollowPath of type dwb_core::DWBLocalPlanner
#      Created goal checker : goal_checker of type nav2_controller::SimpleGoalChecker
#    A wrong plugin name or malformed YAML fails HERE — before any motion.

# 4. Tear down through the normal transitions:
ros2 lifecycle set /controller_server cleanup    # inactive -> unconfigured
ros2 lifecycle set /controller_server shutdown   # unconfigured -> finalized
kill %1                                          # stop the process

# If configure FAILED, the node stays unconfigured; shut down and stop the
# process directly:
#   ros2 lifecycle set /controller_server shutdown && kill %1
```

Valid transition paths for reference:

```text
unconfigured → configure → inactive
inactive     → cleanup   → unconfigured
unconfigured → shutdown  → finalized
```

Never issue `activate` as part of a validation run on hardware — that is a
deliberate, separate step with its own sign-off.

## 5. Mock hardware for ros2_control

### Using mock_components for testing

```xml
<!-- test_robot.urdf.xacro — use mock hardware for testing -->
<ros2_control name="TestSystem" type="system">
  <hardware>
    <plugin>mock_components/GenericSystem</plugin>
    <param name="mock_sensor_commands">true</param>
    <param name="state_following_offset">0.0</param>
  </hardware>
  <joint name="joint_1">
    <command_interface name="position"/>
    <state_interface name="position"><param name="initial_value">0.0</param></state_interface>
    <state_interface name="velocity"/>
  </joint>
</ros2_control>
```

### Controller integration test

`robot_state_publisher` publishes the URDF on the relative topic
`robot_description`. Jazzy and later `controller_manager` subscribe to that
relative topic; Humble's subscribes to `~/robot_description` (and still accepts
a deprecated `robot_description` parameter). The remap below makes both resolve
to the same topic and keeps every name relative, so the test also works under a
namespace. `ros2 control list_controllers` runs outside the launch namespace, so
pass the controller manager's full name with `-c`.

```python
# test/test_controller_loading.launch.py
# Run only with mock_components hardware or in simulation; never point this
# test at a controller manager that drives real hardware.
import os
import re
import subprocess
import unittest

import launch
import launch_testing.actions
from launch.substitutions import Command
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterValue

TEST_DIR = os.path.dirname(__file__)
TEST_URDF = os.path.join(TEST_DIR, 'mock_robot.urdf.xacro')  # mock_components/GenericSystem
TEST_CONTROLLERS = os.path.join(TEST_DIR, 'test_controllers.yaml')
NAMESPACE = ''  # for example 'robot_1'
CONTROLLER_MANAGER = '/' + '/'.join(p for p in (NAMESPACE, 'controller_manager') if p)


def generate_test_description():
    robot_description = ParameterValue(
        Command(['xacro ', TEST_URDF]), value_type=str)

    rsp = Node(
        package='robot_state_publisher',
        executable='robot_state_publisher',
        namespace=NAMESPACE,
        parameters=[{'robot_description': robot_description}],
    )

    control_node = Node(
        package='controller_manager',
        executable='ros2_control_node',
        namespace=NAMESPACE,
        parameters=[TEST_CONTROLLERS],
        # Humble subscribes to ~/robot_description; Jazzy and later already
        # use the relative robot_description, where this rule matches nothing.
        remappings=[('~/robot_description', 'robot_description')],
    )

    spawn_jsb = Node(
        package='controller_manager',
        executable='spawner',
        namespace=NAMESPACE,
        arguments=['joint_state_broadcaster'],
    )

    return launch.LaunchDescription([
        rsp,
        control_node,
        spawn_jsb,
        launch_testing.actions.ReadyToTest(),
    ]), {'spawn_jsb': spawn_jsb}


class TestControllerLoading(unittest.TestCase):
    def test_joint_state_broadcaster_active(self, proc_info, spawn_jsb):
        """Verify joint_state_broadcaster loads and activates."""
        proc_info.assertWaitForShutdown(process=spawn_jsb, timeout=60)
        self.assertEqual(proc_info[spawn_jsb].returncode, 0)

        result = subprocess.run(
            ['ros2', 'control', 'list_controllers', '-c', CONTROLLER_MANAGER],
            capture_output=True, text=True, timeout=30, check=True)
        # Compare the state column as a token: 'inactive' contains 'active'.
        states = {}
        for line in re.sub(r'\x1b\[[0-9;]*m', '', result.stdout).splitlines():
            fields = line.split()
            if len(fields) >= 3:
                states[fields[0]] = fields[-1]
        self.assertEqual(states.get('joint_state_broadcaster'), 'active')
```

## 6. Test fixtures and helpers

### ROS 2 test fixture pattern (C++)

```cpp
class ROS2TestFixture : public ::testing::Test
{
protected:
  static void SetUpTestSuite()
  {
    rclcpp::init(0, nullptr);
  }

  static void TearDownTestSuite()
  {
    rclcpp::shutdown();
  }

  void SetUp() override
  {
    executor_ = std::make_shared<rclcpp::executors::SingleThreadedExecutor>();
  }

  void spin_for(std::chrono::milliseconds duration)
  {
    auto start = std::chrono::steady_clock::now();
    while (std::chrono::steady_clock::now() - start < duration) {
      executor_->spin_some(std::chrono::milliseconds(10));
    }
  }

  std::shared_ptr<rclcpp::executors::SingleThreadedExecutor> executor_;
};
```

### Python test helper for waiting on conditions

```python
def wait_for_condition(node, condition_fn, timeout_sec=5.0):
    """Spin the node until condition_fn() returns True or timeout."""
    import time
    start = time.monotonic()  # timeouts live on the steady clock
    while time.monotonic() - start < timeout_sec:
        rclpy.spin_once(node, timeout_sec=0.1)
        if condition_fn():
            return True
    return False
```

## 7. Code coverage

### C++ coverage with lcov

```bash
# Build with coverage flags
colcon build --packages-select my_robot_driver \
  --cmake-args -DCMAKE_BUILD_TYPE=Debug \
  -DCMAKE_CXX_FLAGS="--coverage" \
  -DCMAKE_C_FLAGS="--coverage"

# Run tests
colcon test --packages-select my_robot_driver

# Generate coverage report
lcov --capture --directory build/my_robot_driver \
  --output-file coverage.info \
  --ignore-errors mismatch

# Remove system headers from report
lcov --remove coverage.info '/usr/*' '/opt/*' \
  --output-file coverage_filtered.info

# Generate HTML report
genhtml coverage_filtered.info --output-directory coverage_html
```

### Python coverage with pytest-cov

```bash
# Install
pip install pytest-cov

# Run with coverage
cd src/my_robot_monitor
python -m pytest --cov=my_robot_monitor --cov-report=html test/
```

## 8. CI/CD pipeline design

### GitHub Actions for ROS 2

```yaml
# .github/workflows/ci.yaml
name: CI
on:
  push:
    branches: [main]
  pull_request:
    branches: [main]

jobs:
  build-and-test:
    runs-on: ubuntu-24.04
    container:
      image: ros:jazzy
    defaults:
      run:
        shell: bash
    steps:
      - uses: actions/checkout@v4
        with:
          path: src/my_robot

      - name: Install dependencies
        run: |
          apt-get update
          rosdep update
          rosdep install --from-paths src --ignore-src -y

      - name: Build
        run: |
          source /opt/ros/jazzy/setup.bash
          colcon build --cmake-args -DCMAKE_BUILD_TYPE=RelWithDebInfo \
            -DCMAKE_CXX_FLAGS="-Wall -Wextra -Wpedantic"

      - name: Test
        run: |
          source /opt/ros/jazzy/setup.bash
          source install/setup.bash
          colcon test --event-handlers console_cohesion+
          colcon test-result --verbose
```

### industrial_ci (de facto standard)

`industrial_ci` from ROS-Industrial is the most widely used CI tool for ROS packages.
It handles multi-distro builds, linting, and testing in a single Docker-based workflow:

```yaml
# .github/workflows/industrial_ci.yml
name: Industrial CI
on: [push, pull_request]

jobs:
  industrial_ci:
    strategy:
      matrix:
        ROS_DISTRO: [humble, jazzy]
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: ros-industrial/industrial_ci@master
        env:
          ROS_DISTRO: ${{ matrix.ROS_DISTRO }}
          # Optional: run specific tests
          # AFTER_INSTALL_TARGET_DEPENDENCIES: 'apt-get install -y ros-$ROS_DISTRO-nav2-bringup'
```

### Simulation-in-the-loop testing

Run Gazebo headless in CI for physics-based integration tests:

```yaml
    steps:
      - uses: actions/checkout@v4
      - uses: ros-industrial/industrial_ci@master
        env:
          ROS_DISTRO: jazzy
          DOCKER_RUN_OPTS: '-e DISPLAY=:99'
          BEFORE_INSTALL_TARGET_DEPENDENCIES: |
            apt-get update && apt-get install -y xvfb
            Xvfb :99 -screen 0 1024x768x24 &
          ADDITIONAL_DEBS: 'ros-jazzy-ros-gz'
```

### Key CI practices

- **Prefer compiler caches and dependency/container layers with explicit
  invalidation inputs.** `.ccache/`, base images, and apt/rosdep layers are
  usually safer than caching a colcon install space, but they are not
  automatically fresh. Pin image digests or tags as appropriate, run
  `apt-get update` with the install step, and invalidate the layer when the
  distro or dependency declarations change.
- **Cache `build/`/`install/` only under strict invalidation.** Key on the
  toolchain, the resolved dependency versions, *and* a hash of the full source
  tree, with **no `restore-keys`**. colcon does not remove artifacts belonging
  to deleted sources, so a partially restored install space links and tests
  code that is no longer in the repository and reports it green. That is the
  same stale-overlay failure that produces "I fixed it but the robot still runs
  the old behavior" (`references/runtime-provenance.md`, "Source tree vs installed copy").
  When in doubt,
  cache ccache only and rebuild — ccache already recovers most of the time
- **Use `colcon test-result --verbose`** — fail the CI if any test fails
- **Run linters:** `ament_lint_auto` checks copyright, style, naming
- **Test in container:** Use official `ros:jazzy` image for reproducibility
- **Matrix builds:** Test across Humble + Jazzy if supporting both

## 9. Rosbag-based regression testing

### Rosbag regression testing

Record expected outputs as MCAP bags, then replay inputs and diff outputs.
Humble takes topic names only as positional arguments and has no `--topics`;
Jazzy and Kilted accept both (positional is deprecated); Lyrical and Rolling
accept only `--topics`. `-e/--regex` works on all of them; `--node-name`, which
the CI script below relies on, needs rosbag2 0.15.17 or later on Humble.

```bash
# Record baseline (Jazzy and later; on Humble pass /output_topic positionally)
ros2 bag record --topics /output_topic -o baseline_bag --compression-mode file --compression-format zstd
```

In CI, start the system under test first: the recorder subscribes only after it
has discovered a publisher of the topic. Then start the recorder, wait until
*this* recorder subscribes, replay the input, and stop exactly the recorder the
script started. The recorder is stopped with TERM, not INT: a non-interactive
shell starts background jobs with SIGINT ignored. Humble and Kilted handle TERM
in the C++ recorder binding; Jazzy, Lyrical and Rolling install a Python TERM
handler in `ros2 bag record`.

`--wait-for-all-acked 5000` makes play wait up to 5 s after the last message
until every matching subscription has acknowledged it, but only when the
publisher that play creates is RELIABLE (it follows the QoS recorded in the bag
unless `--qos-profile-overrides-path` overrides it); a BEST_EFFORT publisher
returns at once. A timeout is only logged and play still exits 0. Play creates
its publishers when it starts, and a message sent before the system under test
has matched one is not delivered to it (unless that publisher is
TRANSIENT_LOCAL), so the script delays the first message. Neither the
delay, the wait nor the drain sleep below proves that the system under test
processed the input or that the recorder wrote the output; the comparison with
the baseline does.

```bash
#!/bin/bash
# Replay only recorded or simulated data into an isolated test graph (own
# ROS_DOMAIN_ID, no hardware drivers); never into a graph with real actuators.
set -euo pipefail
OUT_TOPIC=/output_topic
OUT_TYPE=std_msgs/msg/String   # type the system under test publishes
REC_NODE="regression_recorder_$$_${RANDOM}"
REC_RC=''

ros2 bag record -e "^${OUT_TOPIC}\$" -o test_output --node-name "$REC_NODE" < /dev/null &
REC_PID=$!

# Stop and reap only the recorder started above, at most once, within a bounded
# time; return its exit status (0 after a clean TERM shutdown).
stop_recorder() {
  if [ -z "$REC_RC" ]; then
    kill -TERM "$REC_PID" 2>/dev/null || true
    for _ in $(seq 1 "$(( ${REC_STOP_S:-10} * 10 ))"); do
      kill -0 "$REC_PID" 2>/dev/null || break
      sleep 0.1
    done
    kill -KILL "$REC_PID" 2>/dev/null || true
    REC_RC=0
    wait "$REC_PID" || REC_RC=$?
  fi
  return "$REC_RC"
}
trap 'stop_recorder || true' EXIT

# Ready only when this recorder (exact node name, root namespace) subscribes to
# the topic with the expected type.
ready() {
  kill -0 "$REC_PID" 2>/dev/null || return 1
  ros2 topic info -v "$OUT_TOPIC" 2>/dev/null | awk -v RS= -F '\n' \
    -v n="$REC_NODE" -v t="$OUT_TYPE" '
    { name = ns = type = kind = ""
      for (i = 1; i <= NF; i++) {
        if ($i ~ /^Node name: /) name = substr($i, 12)
        else if ($i ~ /^Node namespace: /) ns = substr($i, 17)
        else if ($i ~ /^Topic type: /) type = substr($i, 13)
        else if ($i ~ /^Endpoint type: /) kind = substr($i, 16)
      }
      if (name == n && ns == "/" && type == t && kind == "SUBSCRIPTION") found = 1 }
    END { exit !found }'
}
REC_READY=0   # decided once: a second graph query can disagree with the first
for _ in $(seq 1 50); do
  if ready; then REC_READY=1; break; fi
  sleep 0.2
done
[ "$REC_READY" = 1 ] || { echo "recorder $REC_NODE is not subscribed to $OUT_TOPIC" >&2; exit 1; }

# --delay: fixed grace for the system under test to discover the publishers
# play creates before the first message is sent, not a bound
ros2 bag play input_bag --clock --delay "${PLAY_DELAY_S:-5}" --wait-for-all-acked 5000
sleep "${OUTPUT_DRAIN_S:-1}"   # fixed grace for in-flight output, not a bound
stop_recorder || { echo "recorder exited with status $REC_RC" >&2; exit "$REC_RC"; }
test -f test_output/metadata.yaml
ros2 bag info test_output
# Compare /output_topic message count and order with baseline_bag (custom diff tool)
```

If play fails, the script exits with play's status and the EXIT trap still
stops the recorder. If the recorder exits non-zero, or has to be killed after
`REC_STOP_S` seconds, the script fails with the recorder's status.

### Recording test data

```bash
# Record specific topics for regression testing (Jazzy and later; on Humble
# list the topics positionally without --topics)
ros2 bag record -o test_data \
  --topics /joint_states \
  /scan \
  /camera/image_raw/compressed \
  /tf /tf_static \
  --max-bag-duration 30  # 30 second segments
```

### Playback-based test

Start the player paused and resume it from the test only after the detector,
the player and the test's own subscription are all visible. Otherwise a short
bag can finish before anyone subscribed. Visible in the graph is a readiness
gate, not proof of delivery; the assertion on received data is the proof.

```python
# test/test_perception_regression.launch.py
# Replay only recorded data into an isolated test graph (own ROS_DOMAIN_ID, no
# hardware drivers); never into a graph with real actuators.
import os
import time
import unittest

import launch
import launch_testing.actions
import launch_testing.markers
import rclpy
from launch.actions import ExecuteProcess
from launch_ros.actions import Node
from rosbag2_interfaces.srv import Resume
from vision_msgs.msg import Detection2DArray

TEST_BAG = os.path.join(os.path.dirname(__file__), 'data', 'known_objects_bag')
INPUT_TOPIC = '/camera/image_raw'  # topic stored in TEST_BAG
READY_TIMEOUT_S = 20.0
RESULT_TIMEOUT_S = 30.0


@launch_testing.markers.keep_alive
def generate_test_description():
    # --start-paused: nothing is published before the test resumes the player.
    bag_play = ExecuteProcess(
        cmd=['ros2', 'bag', 'play', TEST_BAG, '--clock', '--start-paused'],
        output='screen',
    )
    detector_node = Node(
        package='my_robot_perception',
        executable='detector_node',
        parameters=[{'use_sim_time': True}],
    )
    return launch.LaunchDescription([
        bag_play,
        detector_node,
        launch_testing.actions.ReadyToTest(),
    ])


class TestPerceptionRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rclpy.init()
        cls.node = rclpy.create_node('perception_regression_test')

    @classmethod
    def tearDownClass(cls):
        cls.node.destroy_node()
        rclpy.shutdown()

    def spin_until(self, condition, timeout_s):
        deadline = time.monotonic() + timeout_s
        while not condition():
            if time.monotonic() >= deadline:
                return False
            rclpy.spin_once(self.node, timeout_sec=0.1)
        return True

    def test_detects_known_objects(self):
        """Verify detector finds objects that were present in recorded bag."""
        detections = []
        sub = self.node.create_subscription(
            Detection2DArray, 'detections',
            lambda msg: detections.extend(msg.detections), 10)
        resume = self.node.create_client(Resume, '/rosbag2_player/resume')
        try:
            ready = self.spin_until(
                lambda: (self.node.count_publishers('detections') > 0
                         and self.node.count_subscribers(INPUT_TOPIC) > 0
                         and resume.service_is_ready()),
                READY_TIMEOUT_S)
            self.assertTrue(ready, 'detector or bag player not ready')
            future = resume.call_async(Resume.Request())
            self.assertTrue(self.spin_until(future.done, 5.0), 'resume timed out')
            self.spin_until(lambda: len(detections) > 0, RESULT_TIMEOUT_S)
            self.assertGreater(len(detections), 0, 'No detections from known test data')
        finally:
            self.node.destroy_client(resume)
            self.node.destroy_subscription(sub)
```

## 10. Common failures and fixes

| Symptom | Cause | Fix |
|---|---|---|
| `SetUpTestSuite` crashes with "context already initialized" | Multiple test files each calling `rclcpp::init` | Use `rclcpp::init(0, nullptr)` with `InitOptions` or single test suite |
| Test passes locally, fails in CI | Timing-dependent (race condition) | Use `spin_until` patterns with timeouts, not `sleep` |
| launch_testing hangs on shutdown | Node doesn't shut down cleanly | Add `SignalProcess` on shutdown, use `@keep_alive` decorator |
| Coverage report shows 0% | Missing `--coverage` flag or wrong build directory | Verify CMake flags, ensure `lcov` points to correct build dir |
| `colcon test-result` shows "no tests" | Test not registered in CMakeLists.txt | Add `ament_add_gtest` or `add_launch_test` |
| Python test can't import package | Package not installed / not on PYTHONPATH | `source install/setup.bash` before running tests |
| Mock hardware behaves differently than real | GenericSystem has perfect response | Test with realistic delays and noise in mock hardware |
| CI build takes too long | No caching, full rebuild every time | Cache `.ccache/` and the rosdep/apt layer; add `build/`/`install/` only with strict invalidation (section 8) |
| CI green, but it tests code that was deleted | Restored `build/`/`install/` cache still holds artifacts of removed sources | Drop the partial-restore keys; key the cache on toolchain + deps + source hash |
| A test passes alone and fails in the suite (or the reverse) | Process-global state leaks between tests: thread pools (`cv2.setNumThreads(1)` in one test), environment variables, a module-level rclpy context | Reset the global in a fixture teardown; run the failing pair in isolation (`pytest a.py b.py`) to find the leak |
| `python3 -m unittest test.x` imports something unrelated | The standard library's `test` package shadows a local `test/` directory | Name the directory `tests/` or run from the package root with `python3 -m pytest` |
| A regression test never ran, yet the run was green | A pytest plugin autoloaded from the environment changed collection, so the module was silently not collected (five regressions hid this way in one project) | Run with `-p no:cacheprovider` and `--collect-only` in CI; assert the expected test count or use `-ra` and check the summary |
| Fixtures pass, real data fails | Fixture samples sit exactly on the grid or threshold the gate expects, so a gate that rejects every real scan passes the test | Build at least one fixture from a recorded real sample and assert the gate accepts it |

## 11. Verification levels

This section defines the canonical L0–L6 ladder: what each level proves,
what it does not, and what to cite as evidence. Levels are not interchangeable.

State the level for claims about ROS behavior or hardware readiness. Report
unperformed checks when they limit the requested claim or are required by the
project. Prose-only edits need only relevant checks. A correct software result
does not establish powered-hardware or field behavior.

| Level | What ran | Proves | Does NOT prove | Evidence to cite |
|---|---|---|---|---|
| **L0** Static review | Reading code, config, and vendor docs | Internal consistency; that a named plugin/parameter exists in the installed version (Principle 11) | Anything about execution | File and line, installed package version |
| **L1** Unit tests | gtest/pytest on isolated logic (sections 1–2) | Algorithms, boundary conditions, error paths | Integration, timing, QoS, the ROS graph | Test names, `colcon test-result` output |
| **L2** Build + launch smoke | colcon build; nodes start; configure-only validation (section 4) | It compiles; plugins resolve; YAML parses; params load | That the system does anything useful once active | Build log, pluginlib "Created ..." lines |
| **L3** Runtime, robot disconnected | Full graph on sim or mock hardware (section 5, `references/simulation.md`) | Topic/QoS matching, TF chain, rates, node interaction | Real timing, real sensor noise, real actuator response | `ros2 topic info -v`, `hz` output, bag of the run |
| **L4** Hardware powered, no actuation | Real robot, motors disabled or mechanically isolated | Provenance, real parameters, real sensor and driver state, TF from real hardware | Any motion behavior | Provenance checklist (`references/runtime-provenance.md`), driver diagnostics |
| **L5** Controlled motion / fault injection | Bounded commissioning motion in an approved contained test area or restrained rig; high-risk faults only on a restrained platform, operator present | Motion response, stop-path behavior under injected faults | Behavior over a full duty cycle, in the real environment | Stop-path acceptance criteria (`references/safety-estop.md` §3), with the physical safety conditions in §6; measured stopping distance |
| **L6** Supervised field operation | The real task, supervised, with recording on | Behavior in its actual environment and duty cycle | That untested edge cases are handled | Bag recordings, incident log, operator sign-off |

Rules for using the ladder:

- **Report the level reached, not the level attempted.** If configure-only
  validation passed but nothing was activated, that is L2.
- **A level does not inherit from the one below.** Passing L1 says nothing about
  L3; passing L3 in simulation says nothing about L4 provenance.
- **Identify limits on the claim.** For a hardware-readiness question, "L1 and
  L2 pass; L4+ not run — no hardware access" distinguishes tested software from
  untested hardware.
- **L5 preconditions are test-specific.** Require an explicitly authorized,
  bounded envelope, an operator, an independent stop path, conservative limits,
  and physical restraint/containment appropriate to the failure mode. The
  high-risk physical fault-injection checks in `references/safety-estop.md` §6
  and the failsafe kill test in `references/hardware-interface.md` are
  operator-executed only. A software geofence alone is not equivalent to physical
  restraint: containment must address the failure being tested, including loss of
  control or stopping. An ordinary controlled motion trial is not field-duty-cycle
  evidence, and a test area is not a substitute for a restrained fault-injection rig.
- **L6 preconditions are field-specific.** Require the applicable site/product
  procedure, supervised operation, an operator stop path, and recorded evidence
  for the actual duty cycle. L6 is never an unattended CI step.
- **Authorization and execution authority are separate.** Apply the authorization,
  attempt-budget, and operator-handoff rules in
  [Evidence progression §2](evidence-progression.md#2-authorization-and-readiness-are-separate).
- **Safety claims cite their weakest link.** A stop path verified at L3 is a
  stop path verified in simulation, however many tests it passed
  (`references/safety-estop.md` §3).
- **Separate a harness failure from a behavior failure.** A collection, import,
  fixture, setup, or missing prerequisite supplied by the test harness means the
  behavior check did not run; report it as an unperformed check, fix the fixture,
  then decide about behavior. Do not report it as a robot or node failure, and do
  not report a repaired fixture as verified behavior. A message the system under
  test was required to produce and did not is not a fixture problem; that is the
  behavior under test.

---

**See also:** `references/simulation.md` for headless simulation testing in CI,
`references/launch-system.md` for launch_testing framework patterns,
`references/workspace-build.md` for colcon test configuration and CI/CD setup,
`references/runtime-provenance.md` for verifying what a running system actually
loaded, and `references/evidence-progression.md` for authorization, gate, and
recovery evidence.
