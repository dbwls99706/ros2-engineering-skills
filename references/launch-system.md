# Launch System

## Table of contents

1. Launch format selection
2. Launch arguments and substitutions
3. Conditional logic
4. Event handlers
5. Composing launch files
6. GroupAction for namespacing
7. Launch for ros2_control
8. Large system organization
9. Launch testing integration
10. Common failures and fixes

---

## 1. Launch format selection

ROS 2 launch files start groups of nodes together with their parameters and
remappings. Three formats are supported: XML (`*.launch.xml`), YAML
(`*.launch.yaml`), and Python (`*.launch.py`). XML and YAML frontends map to the
same underlying launch action/substitution model; Python provides direct access
to that API.

**Prefer declarative XML or YAML for straightforward launch descriptions. Use
Python when the required launch behavior cannot be expressed cleanly through the
declarative frontends or requires lower-level launch APIs.**

The ROS 2 migration guide states that for typical use cases XML and YAML should
be preferred over Python. The launch format guide leaves the choice to the
developer and reserves Python for flexibility that XML or YAML cannot achieve.
The XML design article names the declarative advantages: easier to read, audit,
and maintain. A Python launch file is still valid ROS 2; reviewing an existing
`*.launch.py` does not require converting it. Rewriting pays off when the file
is a plain node list that a declarative file expresses more clearly.

Keep launch files focused on orchestration and as simple as the system allows.
If substantial computation or application logic accumulates in a launch file,
move that logic into nodes or configuration rather than using Python merely to
make launch programmable.

### Format decision table

| Launch content | Default choice |
|---|---|
| Nodes, parameters, remappings, namespaces, includes, simple conditions | XML/YAML |
| Ordinary robot bringup composition | XML/YAML first |
| Low-level launch features not exposed by the frontends | Python |
| A launch graph that genuinely depends on runtime logic | Python |
| Actions generated from computation or external data | Python, with the need stated in the file |
| "Python is more familiar" | Weak justification on its own |
| Application logic or substantial computation | Move it into a node or configuration, not launch |

### When Python is justified, stay declarative

When Python is justified, keep the launch description declarative where that
preserves clarity and configurability. Prefer launch-native substitutions for
values that should remain launch-time configurable or context-dependent, and
prefer launch conditions or substitutions over Python control flow when they
express the same orchestration clearly. Eager Python resolution is fine for
values intentionally fixed while constructing the description. For simple
graphs, returning `LaunchDescription([...])` directly can improve readability;
helpers, variables, or `add_action()` are also appropriate when they make a
larger description clearer. This is a maintainability guideline, not a lint
rule.

### The same minimal launch in three formats

```xml
<!-- launch/driver.launch.xml -->
<launch>
  <node pkg="my_robot_driver" exec="driver_node" name="driver"
        namespace="robot" output="screen">
    <param name="publish_rate" value="100.0"/>
    <remap from="joint_states" to="/robot/joint_states"/>
  </node>
</launch>
```

```yaml
# launch/driver.launch.yaml
launch:
  - node:
      pkg: my_robot_driver
      exec: driver_node
      name: driver
      namespace: robot
      output: screen
      param:
        - name: publish_rate
          value: 100.0
      remap:
        - from: joint_states
          to: /robot/joint_states
```

```python
# launch/driver.launch.py
from launch import LaunchDescription
from launch_ros.actions import Node

def generate_launch_description():
    return LaunchDescription([
        Node(
            package='my_robot_driver',
            executable='driver_node',
            name='driver',
            namespace='robot',
            output='screen',
            parameters=[{'publish_rate': 100.0}],
            remappings=[
                ('joint_states', '/robot/joint_states'),
            ],
        ),
    ])
```

The XML frontend passes attribute text through the same parameter type inference
as Python; the YAML frontend passes the YAML-typed value. Quote a value that must
stay a string.

### Key launch entities

| Entity | Purpose | Example |
|---|---|---|
| `Node` | Launch a ROS 2 node | `Node(package='...', executable='...')` |
| `LifecycleNode` | Launch a lifecycle-managed node | Same as Node but exposes lifecycle events |
| `ComposableNodeContainer` | Launch a component container | Holds composable nodes |
| `ExecuteProcess` | Run any external process | `ExecuteProcess(cmd=['ros2', 'bag', 'record'])` |
| `IncludeLaunchDescription` | Include another launch file | Compose launch files hierarchically |
| `GroupAction` | Group actions with shared namespace/conditions | Namespace isolation |
| `DeclareLaunchArgument` | Declare a user-facing argument | CLI-configurable parameters |
| `SetEnvironmentVariable` | Set env var for child processes | DDS config, locale |

The XML and YAML frontends expose these as `<node>`, `<include>`, `<group>`,
`<arg>`, `<set_env>`, and related tags.

### Checking a launch file without running the robot

These checks are a load/parse smoke and a structural inspection. None of them
verifies resolved parameter values or runtime behavior.

| Format | Check | What it establishes |
|---|---|---|
| All | `ros2 launch <pkg> <file> --show-args` | The file is found, loads, and declares the listed arguments |
| All | `ros2 launch <pkg> <file> --print` | The launch description is built and printed without launching; structural only, and a Python file is executed to build it |
| XML | `xmllint --noout`, `ament_xmllint` | XML markup is well-formed; not launch semantics |
| Python | `scripts/launch_validator.py` | Selected static defects in Python launch files (see its docstring) |

This bundle ships no static validator for XML or YAML launch files. Runtime
behavior is established by the verification levels in `references/testing.md`.

**Technical sources:** [Lyrical migration guide](https://docs.ros.org/en/lyrical/Migration-and-Upgrades/Migrating-from-ROS1/Migrating-Launch-Files.html),
[Humble migration guide](https://docs.ros.org/en/humble/How-To-Guides/Migrating-from-ROS1/Migrating-Launch-Files.html),
[Jazzy launch format guide](https://docs.ros.org/en/jazzy/How-To-Guides/Launch-file-different-formats.html),
[roslaunch XML design](https://design.ros2.org/articles/roslaunch_xml.html),
[ros2launch options](https://github.com/ros2/launch_ros/blob/humble/ros2launch/ros2launch/command/launch.py).

## 2. Launch arguments and substitutions

### Declaring and using arguments

```xml
<launch>
  <!-- Visible with `ros2 launch <pkg> <file> --show-args` -->
  <arg name="use_sim_time" default="false" description="Use simulation clock"/>
  <arg name="robot_name" default="my_robot"
       description="Name prefix for all nodes and topics"/>
  <arg name="config"
       default="$(find-pkg-share my_robot_bringup)/config/params.yaml"
       description="Path to parameter file"/>

  <node pkg="my_robot_driver" exec="driver_node"
        name="driver_$(var robot_name)" namespace="$(var robot_name)"
        output="screen">
    <param from="$(var config)"/>
    <param name="use_sim_time" value="$(var use_sim_time)"/>
  </node>
</launch>
```

The same description in Python, for cases that need the API:

```python
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch.substitutions import LaunchConfiguration, PathJoinSubstitution
from launch_ros.actions import Node
from launch_ros.substitutions import FindPackageShare

def generate_launch_description():
    use_sim = DeclareLaunchArgument(
        'use_sim_time', default_value='false',
        description='Use simulation clock')

    robot_name = DeclareLaunchArgument(
        'robot_name', default_value='my_robot',
        description='Name prefix for all nodes and topics')

    config_file = DeclareLaunchArgument(
        'config', default_value=PathJoinSubstitution([
            FindPackageShare('my_robot_bringup'), 'config', 'params.yaml'
        ]),
        description='Path to parameter file')

    driver = Node(
        package='my_robot_driver',
        executable='driver_node',
        name=['driver_', LaunchConfiguration('robot_name')],
        namespace=LaunchConfiguration('robot_name'),
        parameters=[
            LaunchConfiguration('config'),
            {'use_sim_time': LaunchConfiguration('use_sim_time')},
        ],
        output='screen',
    )

    return LaunchDescription([use_sim, robot_name, config_file, driver])
```

```bash
# Launch with custom arguments (same syntax for every format)
ros2 launch my_robot_bringup robot.launch.xml use_sim_time:=true robot_name:=arm_1
```

### Common substitutions

| Python API | XML/YAML frontend | Purpose |
|---|---|---|
| `LaunchConfiguration('arg')` | `$(var arg)` | Read a launch argument |
| `FindPackageShare('pkg')` | `$(find-pkg-share pkg)` | Package share directory |
| `PathJoinSubstitution([...])` | `$(find-pkg-share pkg)/config/params.yaml` | Build file paths |
| `Command(['cmd', ' ', 'args'])` | `$(command 'cmd args')` | Run a command and use its output (`xacro`); list items are joined without separators before the shell-style split, so spaces must be explicit |
| `EnvironmentVariable('VAR')` | `$(env VAR default)` | Read an environment variable |
| `EqualsSubstitution(a, b)` and the boolean substitutions | `$(equals a b)`, `$(and a b)`, ... | Conditions without Python expressions (section 3) |
| `PythonExpression(['expr'])` | `$(eval 'expr')` | Evaluate a Python expression when no dedicated substitution exists or would be less clear |
| `TextSubstitution(text='...')` | Plain text | Fixed strings in expressions |

### URDF/xacro processing

```xml
<node pkg="robot_state_publisher" exec="robot_state_publisher">
  <param name="robot_description"
         value="$(command 'xacro $(find-pkg-share my_robot_description)/urdf/robot.urdf.xacro use_sim:=$(var use_sim_time) robot_name:=$(var robot_name)')"/>
</node>
```

```python
from launch.substitutions import Command, PathJoinSubstitution
from launch_ros.substitutions import FindPackageShare

robot_description = Command([
    'xacro ',
    PathJoinSubstitution([
        FindPackageShare('my_robot_description'),
        'urdf', 'robot.urdf.xacro',
    ]),
    ' use_sim:=', LaunchConfiguration('use_sim_time'),
    ' robot_name:=', LaunchConfiguration('robot_name'),
])

robot_state_publisher = Node(
    package='robot_state_publisher',
    executable='robot_state_publisher',
    parameters=[{'robot_description': robot_description}],
)
```

## 3. Conditional logic

### `if` / `unless` and IfCondition / UnlessCondition

```xml
<arg name="rviz" default="true"/>
<node pkg="rviz2" exec="rviz2" args="-d $(var rviz_config)" if="$(var rviz)"/>
<node pkg="my_robot_monitor" exec="logger_node" unless="$(var rviz)"/>
```

```python
from launch.actions import DeclareLaunchArgument
from launch.conditions import IfCondition, UnlessCondition
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node

use_rviz_arg = DeclareLaunchArgument('rviz', default_value='true')

rviz_node = Node(
    package='rviz2',
    executable='rviz2',
    arguments=['-d', rviz_config_path],
    condition=IfCondition(LaunchConfiguration('rviz')),
)

headless_logger = Node(
    package='my_robot_monitor',
    executable='logger_node',
    condition=UnlessCondition(LaunchConfiguration('rviz')),
)
```

### Compound conditions: dedicated substitutions first

Prefer dedicated substitutions supported by the target ROS distribution. Use
`PythonExpression` when the equivalent declarative substitution is unavailable
or would be less clear. `launch` exports `EqualsSubstitution`,
`NotEqualsSubstitution`, `AndSubstitution`, `OrSubstitution`, `NotSubstitution`,
`AnySubstitution`, `AllSubstitution`, and `IfElseSubstitution` on the Humble,
Jazzy, and Rolling branches, and the frontends expose them as `$(equals ...)`,
`$(not-equals ...)`, `$(and ...)`, `$(or ...)`, `$(not ...)`, `$(any ...)`, and
`$(all ...)`. Old or pinned installations may differ; inspect the installed
launch version when compatibility matters:

```bash
python3 -c "from launch.substitutions import AndSubstitution, EqualsSubstitution"
```

```xml
<!-- Only launch when robot_type is 'arm' -->
<node pkg="my_robot_arm" exec="arm_node" if="$(equals $(var robot_type) arm)"/>
```

```python
from launch.conditions import IfCondition
from launch.substitutions import AndSubstitution, EqualsSubstitution, LaunchConfiguration

# Only launch when robot_type is 'arm' and simulation is enabled
condition=IfCondition(AndSubstitution(
    EqualsSubstitution(LaunchConfiguration('robot_type'), 'arm'),
    LaunchConfiguration('use_sim_time'),
))
```

### PythonExpression as the fallback

```python
from launch.conditions import IfCondition
from launch.substitutions import PythonExpression

# Same condition where the dedicated substitutions are unavailable
condition=IfCondition(PythonExpression([
    "'", LaunchConfiguration('robot_type'), "' == 'arm' and '",
    LaunchConfiguration('use_sim_time'), "' == 'true'"
]))
```

## 4. Event handlers

### OnProcessExit — termination ordering, not readiness

`OnProcessExit` only establishes process termination ordering. It does not
prove that the previous controller was successfully loaded or activated. The
event fires on any exit, including a non-zero one, so an unconditional
`on_exit=[next_action]` starts the next step after a failure as well.

The event carries the exit code. For a process with a failure contract, such
as the `controller_manager` spawner, which returns non-zero when load,
configure, or activate fails, `returncode == 0` is a successful-completion
gate for that process. It is not a general readiness proof: exit 0 of an
arbitrary process says nothing about whether a service, topic, or hardware is
ready.

```python
from launch.actions import LogInfo, RegisterEventHandler, Shutdown
from launch.event_handlers import OnProcessExit
from launch_ros.actions import Node

spawn_jsb = Node(
    package='controller_manager',
    executable='spawner',
    arguments=['joint_state_broadcaster'],
)

spawn_arm_controller = Node(
    package='controller_manager',
    executable='spawner',
    arguments=['arm_controller'],
)

def after_jsb_spawner(event, context):
    """Continue only when the spawner reported success; otherwise fail fast."""
    if event.returncode == 0:
        return [spawn_arm_controller]
    return [
        LogInfo(msg='ERROR: joint_state_broadcaster spawner failed'),
        Shutdown(reason='controller spawner failed'),
    ]

gated_spawn = RegisterEventHandler(
    OnProcessExit(
        target_action=spawn_jsb,
        on_exit=after_jsb_spawner,
    )
)
```

`launch.actions` has no separate error-logging action, so `LogInfo` carries
the message and `Shutdown(reason=...)` stops the bringup. The callable form of
`on_exit` receives `(ProcessExited, LaunchContext)` on Humble, Jazzy, and
Rolling.

### OnProcessIO — log monitoring

```python
from launch.event_handlers import OnProcessIO

log_monitor = RegisterEventHandler(
    OnProcessIO(
        target_action=driver_node,
        on_stdout=lambda event: print(f'[DRIVER] {event.text.decode()}'),
    )
)
```

### OnShutdown — cleanup actions

```python
from launch.actions import RegisterEventHandler, LogInfo
from launch.event_handlers import OnShutdown

shutdown_handler = RegisterEventHandler(
    OnShutdown(
        on_shutdown=[LogInfo(msg='System shutting down — saving state...')],
    )
)
```

`OnShutdown` runs on a `Shutdown` event. SIGINT produces one; **SIGTERM does
not**: `LaunchService._on_sigterm` cancels the run loop without emitting
`Shutdown` (launch 0.10.10 on Foxy and 1.0.14 on Humble, read from source; later
versions not re-verified), so these actions never run and child processes can be
left orphaned. Supervisors and systemd units must send SIGINT first and escalate
to SIGTERM/SIGKILL only after a deadline (§10).

**Technical sources:** [OnProcessExit](https://github.com/ros2/launch/blob/humble/launch/launch/event_handlers/on_process_exit.py),
[boolean substitutions](https://github.com/ros2/launch/blob/humble/launch/launch/substitutions/boolean_substitution.py).

## 5. Composing launch files

Included files may use any format. The include mechanism is cross-format: an
XML top-level file can include a Python subsystem launch and the reverse.

```xml
<!-- launch/robot.launch.xml -->
<launch>
  <arg name="use_sim_time" default="false"/>
  <arg name="map" default=""/>

  <include file="$(find-pkg-share my_robot_driver)/launch/driver.launch.xml">
    <arg name="serial_port" value="/dev/ttyUSB0"/>
    <arg name="baud_rate" value="115200"/>
  </include>

  <include file="$(find-pkg-share my_robot_navigation)/launch/navigation.launch.py">
    <arg name="use_sim_time" value="$(var use_sim_time)"/>
    <arg name="map" value="$(var map)"/>
  </include>
</launch>
```

### IncludeLaunchDescription sources

| Source class | Module | Loads |
|---|---|---|
| `PythonLaunchDescriptionSource` | `launch.launch_description_sources` | `*.launch.py` |
| `XMLLaunchDescriptionSource` | `launch_xml.launch_description_sources` | `*.launch.xml` |
| `YAMLLaunchDescriptionSource` | `launch_yaml.launch_description_sources` | `*.launch.yaml` |
| `AnyLaunchDescriptionSource` | `launch.launch_description_sources` | Chooses by file extension |

`AnyLaunchDescriptionSource` is convenient, and upstream recommends the
specific subclass when the format is known.

```python
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument, IncludeLaunchDescription
from launch.launch_description_sources import PythonLaunchDescriptionSource
from launch.substitutions import LaunchConfiguration, PathJoinSubstitution
from launch_ros.substitutions import FindPackageShare
from launch_xml.launch_description_sources import XMLLaunchDescriptionSource

def generate_launch_description():
    driver_launch = IncludeLaunchDescription(
        XMLLaunchDescriptionSource(
            PathJoinSubstitution([
                FindPackageShare('my_robot_driver'),
                'launch', 'driver.launch.xml',
            ])
        ),
        launch_arguments={
            'serial_port': '/dev/ttyUSB0',
            'baud_rate': '115200',
        }.items(),
    )

    navigation_launch = IncludeLaunchDescription(
        PythonLaunchDescriptionSource(
            PathJoinSubstitution([
                FindPackageShare('my_robot_navigation'),
                'launch', 'navigation.launch.py',
            ])
        ),
        launch_arguments={
            'use_sim_time': LaunchConfiguration('use_sim_time'),
            'map': LaunchConfiguration('map'),
        }.items(),
    )

    return LaunchDescription([
        DeclareLaunchArgument('use_sim_time', default_value='false'),
        DeclareLaunchArgument('map', default_value=''),
        driver_launch,
        navigation_launch,
    ])
```

### Recommended hierarchy

The format is chosen per file; the extension below is illustrative.

```text
my_robot_bringup/
├── launch/
│   ├── robot.launch.xml         # Top-level: includes all subsystem launches
│   ├── simulation.launch.xml    # Sim-specific (Gazebo + bridges)
│   └── rviz.launch.xml          # Visualization
my_robot_driver/
├── launch/
│   └── driver.launch.xml        # Self-contained driver launch
my_robot_navigation/
├── launch/
│   └── navigation.launch.py     # Self-contained Nav2 launch (upstream Nav2 ships Python)
my_robot_perception/
├── launch/
│   └── perception.launch.yaml   # Self-contained perception pipeline
```

**Technical sources:** [launch_xml sources](https://github.com/ros2/launch/blob/humble/launch_xml/launch_xml/launch_description_sources/__init__.py),
[launch_yaml sources](https://github.com/ros2/launch/blob/humble/launch_yaml/launch_yaml/launch_description_sources/__init__.py),
[AnyLaunchDescriptionSource](https://github.com/ros2/launch/blob/humble/launch/launch/launch_description_sources/any_launch_description_source.py).

## 6. GroupAction for namespacing

```python
from launch import LaunchDescription
from launch.actions import GroupAction
from launch_ros.actions import PushRosNamespace, Node

def generate_launch_description():
    robot_1 = GroupAction([
        PushRosNamespace('robot_1'),
        Node(package='my_robot_driver', executable='driver_node', name='driver'),
        Node(package='my_robot_perception', executable='lidar_node', name='lidar'),
    ])

    robot_2 = GroupAction([
        PushRosNamespace('robot_2'),
        Node(package='my_robot_driver', executable='driver_node', name='driver'),
        Node(package='my_robot_perception', executable='lidar_node', name='lidar'),
    ])

    return LaunchDescription([robot_1, robot_2])
```

This creates:

- `/robot_1/driver`, `/robot_1/lidar` with topics under `/robot_1/...`
- `/robot_2/driver`, `/robot_2/lidar` with topics under `/robot_2/...`

## 7. Launch for ros2_control

### Standard ros2_control launch pattern

```python
from launch import LaunchDescription
from launch.actions import RegisterEventHandler, DeclareLaunchArgument
from launch.event_handlers import OnProcessExit
from launch.substitutions import Command, PathJoinSubstitution, LaunchConfiguration
from launch_ros.actions import Node
from launch_ros.substitutions import FindPackageShare

def generate_launch_description():
    robot_description = Command([
        'xacro ',
        PathJoinSubstitution([
            FindPackageShare('my_robot_description'), 'urdf', 'robot.urdf.xacro',
        ]),
    ])

    controller_config = PathJoinSubstitution([
        FindPackageShare('my_robot_control'), 'config', 'controllers.yaml',
    ])

    # Robot State Publisher (publishes URDF to /robot_description)
    rsp = Node(
        package='robot_state_publisher',
        executable='robot_state_publisher',
        parameters=[{'robot_description': robot_description}],
    )

    # Controller Manager
    # Humble: pass robot_description as parameter
    # Jazzy+: CM subscribes to /robot_description topic (published by RSP above)
    #         — do NOT pass robot_description as parameter
    cm_params = [{'robot_description': robot_description}, controller_config]  # Humble
    # cm_params = [controller_config]  # Jazzy / Kilted / Rolling
    control_node = Node(
        package='controller_manager',
        executable='ros2_control_node',
        parameters=cm_params,
        output='screen',
    )

    # One spawner, controllers listed in start order. The spawner waits for the
    # manager with a bounded timeout and exits non-zero when any step fails.
    spawn_controllers = Node(
        package='controller_manager',
        executable='spawner',
        arguments=['joint_state_broadcaster', 'arm_controller',
                   '--controller-manager', '/controller_manager',
                   '--controller-manager-timeout', '30',
                   '--param-file', controller_config],
    )

    return LaunchDescription([
        rsp,
        control_node,
        spawn_controllers,
    ])
```

One spawner avoids launch-level process-exit sequencing, but does not make the
entire multi-controller operation atomic. In the default mode each listed
controller is loaded, configured, and activated in turn, so a failure on a
later controller leaves the earlier ones active. `--activate-as-group` groups
only the activation step of the listed controllers, which chained controllers
need; it does not turn the preceding load and configure steps into a
transaction. Inspect the spawner exit code and the controller manager state
after any failure.

When separate spawner processes are required, chain them with the
exit-code-gated `OnProcessExit` handler from section 4 rather than an
unconditional `on_exit` list; the caveat stated there applies unchanged.

**Technical sources:** [controller manager spawner options](https://github.com/ros-controls/ros2_control/blob/humble/controller_manager/doc/userdoc.rst).

## 8. Large system organization

### For systems with >50 nodes

**Problem:** A single monolithic launch file becomes unmanageable.

**Solution:** Layered launch architecture:

```text
Layer 1 (Subsystem launches):
  driver.launch.xml      → hardware driver nodes
  perception.launch.yaml → cameras, LiDAR, detection
  navigation.launch.py   → Nav2, localization, mapping
  manipulation.launch.py → MoveIt 2, gripper control

Layer 2 (Robot launch):
  robot.launch.xml       → includes all Layer 1 files (any format)
                           → passes arguments down

Layer 3 (Deployment launch):
  fleet.launch.py        → includes robot.launch.xml N times with namespaces
  simulation.launch.xml  → includes robot.launch.xml + Gazebo
```

### Launch argument forwarding pattern

```python
# In robot.launch.py — forward all common args to subsystem launches
COMMON_ARGS = ['use_sim_time', 'robot_name', 'namespace']

def forward_args(args_dict):
    """Forward common launch arguments to included launch files."""
    return {k: LaunchConfiguration(k) for k in COMMON_ARGS if k in args_dict}
```

### TimerAction for staggered startup

```python
from launch.actions import TimerAction

# Stagger perception by 3 seconds; this does not establish driver readiness.
delayed_perception = TimerAction(
    period=3.0,
    actions=[perception_launch],
)
```

`TimerAction` measures elapsed time, not initialization success. When perception
depends on a driver, use a bounded service/state readiness check and handle its
failure before starting the dependent work. Process start alone is also not a
readiness signal.

Sources: [TimerAction](https://github.com/ros2/launch/blob/3.4.11/launch/launch/actions/timer_action.py),
[controller manager spawner options](https://github.com/ros-controls/ros2_control/blob/jazzy/controller_manager/doc/userdoc.rst).

## 9. Launch testing integration

### Basic launch test

```python
import unittest
import launch
import launch.actions
import launch_testing
import launch_testing.actions
from launch_ros.actions import Node

def generate_test_description():
    node_under_test = Node(
        package='my_robot_driver',
        executable='driver_node',
        name='driver',
        parameters=[{'use_sim_time': True}],
    )

    return (
        launch.LaunchDescription([
            node_under_test,
            launch_testing.actions.ReadyToTest(),
        ]),
        {'driver': node_under_test},
    )

class TestDriverStartup(unittest.TestCase):
    def test_node_starts(self, proc_info, driver):
        """Verify the driver node starts without crashing."""
        proc_info.assertWaitForStartup(process=driver, timeout=10)

@launch_testing.post_shutdown_test()
class TestDriverShutdown(unittest.TestCase):
    def test_clean_exit(self, proc_info):
        """Verify the node exits cleanly."""
        launch_testing.asserts.assertExitCodes(proc_info)
```

### Running launch tests

```bash
# Via colcon
colcon test --packages-select my_robot_driver

# Directly with launch_test
launch_test test/test_driver.launch.py
```

## 10. Common failures and fixes

### Supervisor shutdown stalls

Distinguish a supervisor-only signal from a signal to the whole process group.
Require the supervisor and every started child to exit within the original
deadline. Children exiting during later forced cleanup do not make that attempt
successful. Preserve the first timeout and stack trace instead of retrying until
the gate passes.

In Python, the default SIGINT handler can raise `KeyboardInterrupt` between
asyncio operations. Python documents that this can leave the event loop unable
to shut down. ROS launch 3.4.11 catches that exception and resumes the loop while
its asynchronous signal manager also receives SIGINT. If shutdown is logged but
no child receives a signal, record the installed launch/Python versions, active
Python signal handler, thread stacks, and pending event/task state. An idle
selector alone does not prove which callback was interrupted.

A signal guard belongs to the supervisor that owns the event loop for its whole
lifetime. Do not install a global handler from an included launch description,
use `SIG_IGN`, or replace the native CLI only in a test and claim its shutdown
problem is fixed. Verify a proposed upstream repair against the installed version
with a deterministic signal-injection regression and unchanged child-exit gates.
Process shutdown remains separate from a downstream hardware stop mechanism.

For authorized headless execution, the bundle provides
`scripts/launch_supervisor.py`. Source ROS and the workspace, then give it the
installed launch file and ordinary `name:=value` arguments:

```bash
python3 scripts/launch_supervisor.py \
  "$(ros2 pkg prefix --share my_robot_driver)/launch/fleet.launch.py"
```

This POSIX entry point starts the real launch graph using `LaunchService` with
its own asyncio loop. Its non-raising SIGINT handler stays active through task,
async-generator, and executor cleanup, then restores the prior handler. Send
SIGINT to the supervisor PID for graceful shutdown; a bare SIGTERM to `ros2
launch` skips the `Shutdown` event and every `OnShutdown` handler (§4), which is
how a field stack was left with orphaned children. It does not impose a hardware
stop deadline or guarantee exit from an unresponsive user callback. A process
manager must still enforce its shutdown deadline and account for every child.

The generated-fleet CI uses this shipped entry point, retaining the 10-second
supervisor limit and zero-exit evidence for every started child. A separate
deterministic probe exercises the installed ROS signal manager with the old
raising handler as a negative control. Native `ros2 launch --show-args` still
checks file discovery/import compatibility; these results do **not** establish
that upstream `ros2 launch` SIGINT handling was repaired. Launch files remain
usable by that CLI, with the shutdown limitation above.

Sources: [Python asyncio SIGINT behavior](https://docs.python.org/3.12/library/asyncio-runner.html#handling-keyboard-interruption),
[ROS launch 3.4.11 signal management](https://github.com/ros2/launch/blob/3.4.11/launch/launch/utilities/signal_management.py),
[LaunchService.run](https://github.com/ros2/launch/blob/3.4.11/launch/launch/launch_service.py).

### Other launch failures

| Symptom | Cause | Fix |
|---|---|---|
| "Package not found" in launch | Package not installed or not sourced | `colcon build`, `source install/setup.bash` |
| Node starts but parameters are default | Parameter file path is wrong (Substitution not resolved) | Use `FindPackageShare` + `PathJoinSubstitution`, verify file exists |
| `xacro` fails during launch | Missing xacro dependency or syntax error | Test with `xacro robot.urdf.xacro` manually first |
| Launch argument not passed to included file | Argument not forwarded in `launch_arguments` | Explicitly pass `launch_arguments={...}.items()` |
| Nodes in wrong namespace | `PushRosNamespace` not wrapping correctly | Use `GroupAction` with `PushRosNamespace` as first element |
| Event handler never fires | Target action reference mismatch | Ensure the `target_action` variable is the same object, not a copy |
| Controller spawner exits with error | Manager unavailable, or controller load/configure/activate failed | Inspect the exit reason. Use the installed spawner's bounded service-wait options (such as `--controller-manager-timeout`) for manager readiness; inspect controller errors after discovery succeeds. `OnProcessExit` means termination, not startup readiness. |
| Launch file not found during `ros2 launch` | Missing `data_files` entry in setup.py (Python pkg) or `install(DIRECTORY launch ...)` in CMake | Add install directive in build config |

---

**See also:** `references/lifecycle-components.md` for lifecycle node orchestration from launch files, `references/tf2-urdf.md` for xacro processing and robot_state_publisher launch patterns, `references/workspace-build.md` for package discovery and sourcing.
