#!/usr/bin/env python3
"""Scaffold a ROS 2 package following ros2-engineering-skills conventions.

Usage:
    python create_package.py my_robot_driver --type cpp
    python create_package.py my_robot_monitor --type python
    python create_package.py my_robot_interfaces --type interfaces
    python create_package.py my_robot_driver --type cpp --component
    python create_package.py my_arm_hw --type hardware_interface
    python create_package.py my_robot --type cpp --robots 3
    python create_package.py my_robot --type cpp --sros2
    python create_package.py my_robot --type cpp --force  # stops if older generated files would remain
"""

import _imp
import argparse
import ast
import contextlib
import importlib.util
import itertools
import keyword
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Sequence, Set, Tuple
from xml.sax.saxutils import escape as _xml_escape, quoteattr as _xml_quoteattr
import xml.etree.ElementTree as ET

__version__ = "0.2.0"

_KINDS = ("cpp", "python", "interfaces", "hardware_interface")


def _package_path(name: str, dest: Path) -> Path:
    """Preflight an existing package before any generator writes through it."""
    if not re.fullmatch(r'[a-z][a-z0-9_]*', name):
        raise ValueError('Package name must be lowercase snake_case')
    pkg = Path(dest) / name
    if pkg.is_symlink() or (pkg.is_dir() and any(p.is_symlink() for p in pkg.rglob('*'))):
        raise ValueError('Refusing to write a package containing a symlink')
    if pkg.exists() and not pkg.is_dir():
        raise ValueError('Package destination is not a directory')
    return pkg


def _validate_maintainer_name(name: str) -> None:
    # This value is also emitted into source comments, not only escaped XML.
    if not name.strip() or any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise ValueError('Maintainer name must be nonempty and contain no control characters')


# --- Rendering ---------------------------------------------------------------
# Every generator writes through _write/_mkdir/_read/_say. While a _Sink is
# active they record into memory instead, so the same code renders a package
# tree without touching the disk or stdout (name checks and --force use that).

class _Sink:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.files: Dict[str, str] = {}
        self.dirs: Set[str] = set()
        self.messages: List[str] = []

    def _add_dir(self, rel: str) -> None:
        while rel not in ('', '.'):
            self.dirs.add(rel)
            rel = Path(rel).parent.as_posix()

    def add_file(self, path: Path, text: str) -> None:
        rel = Path(path).relative_to(self.root).as_posix()
        self.files[rel] = text
        self._add_dir(Path(rel).parent.as_posix())

    def add_dir(self, path: Path) -> None:
        self._add_dir(Path(path).relative_to(self.root).as_posix())


_SINK: Optional[_Sink] = None
_RENDER_ROOT = Path(os.sep, '__create_package_render__')


@contextlib.contextmanager
def _capture(root: Path) -> Iterator[_Sink]:
    global _SINK
    previous, _SINK = _SINK, _Sink(root)
    try:
        yield _SINK
    finally:
        _SINK = previous


def _write(path: Path, text: str) -> None:
    """Write text to a file with explicit UTF-8 encoding (Windows safe)."""
    if _SINK is not None:
        _SINK.add_file(path, text)
        return
    path.write_text(text, encoding='utf-8')


def _mkdir(path: Path) -> None:
    if _SINK is not None:
        _SINK.add_dir(path)
        return
    path.mkdir(parents=True, exist_ok=True)


def _read(path: Path) -> str:
    if _SINK is not None:
        return _SINK.files[Path(path).relative_to(_SINK.root).as_posix()]
    return path.read_text(encoding='utf-8')


def _say(message: str) -> None:
    if _SINK is not None:
        _SINK.messages.append(message)
        return
    print(message)


# Apache-2.0 copyright/license headers for generated files
_APACHE2_PY = """# Copyright 2024 {maintainer}
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""

_APACHE2_CPP = """// Copyright 2024 {maintainer}
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.
"""


# Generated Python entry points own SIGINT/SIGTERM. With rclpy's default
# handlers a signal makes a native signal thread shut the context down and
# trigger the executor's guard conditions while the main thread, woken by
# KeyboardInterrupt, is already destroying the node and executor: an
# intermittent SIGSEGV at shutdown (observed on Humble, rclpy 3.3). Here the
# handler only records the request; the main thread leaves the spin loop and
# cleans up once, in order (references/nodes-executors.md section 1).
_PYTHON_SIGNAL_IMPORT = """
try:
    from rclpy.signals import SignalHandlerOptions
except ImportError:  # Foxy predates SignalHandlerOptions
    SignalHandlerOptions = None"""


def _python_main(class_name: str) -> str:
    return f"""def main(args=None):
    stop_requested = []

    def request_stop(signum, frame):
        stop_requested.append(signum)  # record only; no cleanup, no exception

    if SignalHandlerOptions is None:
        rclpy.init(args=args)
    else:
        rclpy.init(args=args, signal_handler_options=SignalHandlerOptions.NO)
    previous = {{sig: signal.signal(sig, request_stop)
                for sig in (signal.SIGINT, signal.SIGTERM)}}
    node = None
    executor = None
    try:
        node = {class_name}Node()
        executor = SingleThreadedExecutor()
        executor.add_node(node)
        while rclpy.ok() and not stop_requested:
            executor.spin_once(timeout_sec=0.1)
    except (KeyboardInterrupt, ExternalShutdownException):
        pass  # an interrupt before the handler was installed, or an external shutdown
    finally:
        try:
            if executor is not None:
                if node is not None:
                    executor.remove_node(node)
                executor.shutdown()
            if node is not None:
                node.destroy_node()
        finally:
            rclpy.try_shutdown()
            for sig, handler in previous.items():
                signal.signal(sig, handler)
"""


def _copyright_py(maintainer: str = "TODO") -> str:
    _validate_maintainer_name(maintainer)
    return _APACHE2_PY.format(maintainer=maintainer)


def _copyright_cpp(maintainer: str = "TODO") -> str:
    _validate_maintainer_name(maintainer)
    return _APACHE2_CPP.format(maintainer=maintainer)


# Emitted into each lifecycle launch so installed packages are self-contained.
# GetState is authoritative even if the VOLATILE transition-event sample was lost.
_LIFECYCLE_ACTIVATION = """async def _activate_when_configured(context, node, activate_event, timeout=15.0,
                                    request_timeout=1.0):
    ros_node = get_ros_node(context)
    client = ros_node.create_client(
        lifecycle_msgs.srv.GetState, node.node_name + '/get_state')
    deadline = time.monotonic() + timeout
    requested = False
    future = None
    request_deadline = deadline
    read_timeouts = 0
    last_state = 'service unavailable'
    try:
        while not context.is_shutdown:
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f'Lifecycle startup timed out for {node.node_name}: {last_state}; '
                    f'GetState timeouts: {read_timeouts}')
            if future is None:
                if not client.service_is_ready():
                    await asyncio.sleep(0.05)
                    continue
                future = client.call_async(lifecycle_msgs.srv.GetState.Request())
                request_deadline = min(deadline, time.monotonic() + request_timeout)
            if not future.done():
                if time.monotonic() >= request_deadline:
                    # Retire a lost read without replaying a state-changing command.
                    future.cancel()
                    client.remove_pending_request(future)
                    future = None
                    read_timeouts += 1
                await asyncio.sleep(0.05)
                continue
            response = future.result()
            future = None
            if response is None:
                raise RuntimeError(f'No lifecycle state returned for {node.node_name}')
            state = response.current_state
            last_state = f'{state.label} ({state.id})'
            if state.id == lifecycle_msgs.msg.State.PRIMARY_STATE_ACTIVE:
                return
            if state.id == lifecycle_msgs.msg.State.PRIMARY_STATE_FINALIZED:
                raise RuntimeError(f'{node.node_name} finalized during startup')
            if state.id == lifecycle_msgs.msg.State.PRIMARY_STATE_INACTIVE and not requested:
                # Exactly one activation request; never reactivate operator-stopped nodes.
                context.emit_event_sync(activate_event)
                requested = True
            await asyncio.sleep(0.05)
    except asyncio.CancelledError:
        if not context.is_shutdown:
            raise
    finally:
        if future is not None and not future.done():
            future.cancel()
        # During launch shutdown the ROS adapter owns destruction of its clients.
        if not context.is_shutdown:
            ros_node.destroy_client(client)


"""


def _enclave_arguments(enclave: Optional[str], indent: str) -> str:
    """Launch arguments that start one node in its own SROS2 enclave.

    rcl reads ROS_SECURITY_ENCLAVE_OVERRIDE before --enclave, and a launched
    process inherits the launch process environment (which selects the
    launch enclave), so both are set to this node's enclave. Sources: the
    rcl, launch, launch_ros and sros2 entries in docs/sources.json.
    """
    if enclave is None:
        return ""
    return (f"{indent}ros_arguments=['--enclave', '{enclave}'],\n"
            f"{indent}additional_env={{'ROS_SECURITY_ENCLAVE_OVERRIDE': '{enclave}'}},\n")


def _generate_launch_file(name: str, lifecycle: bool = False,
                          maintainer_name: str = "TODO", *,
                          enclave: Optional[str] = None) -> str:
    """Generate a basic bringup.launch.py file for the package."""
    header = _copyright_py(maintainer_name)
    if lifecycle:
        return header + f"""
import asyncio
import time

from launch import LaunchDescription
from launch.actions import EmitEvent, OpaqueCoroutine
from launch.events import matches_action
from launch.substitutions import PathJoinSubstitution
from launch_ros.actions import LifecycleNode
from launch_ros.events.lifecycle import ChangeState
from launch_ros.ros_adapters import get_ros_node
from launch_ros.substitutions import FindPackageShare
import lifecycle_msgs.msg
import lifecycle_msgs.srv


{_LIFECYCLE_ACTIVATION}def generate_launch_description():
    config = PathJoinSubstitution([
        FindPackageShare('{name}'), 'config', 'params.yaml'
    ])
    node = LifecycleNode(
        package='{name}',
        executable='{name}_node',
        name='{name}',
        namespace='',
        parameters=[config],
        output='screen',
{_enclave_arguments(enclave, '        ')}    )
    # Auto-configure on launch. The matcher MUST target this specific node;
    # a truthy-on-anything matcher would fire ChangeState against every
    # lifecycle node in the graph (broken in multi-node launches).
    # matches_action(node) compares by identity to this node only.
    configure_event = EmitEvent(
        event=ChangeState(
            lifecycle_node_matcher=matches_action(node),
            transition_id=lifecycle_msgs.msg.Transition.TRANSITION_CONFIGURE,
        )
    )
    # Query actual state: an early transition_event can precede DDS discovery.
    activate_event = ChangeState(
        lifecycle_node_matcher=matches_action(node),
        transition_id=lifecycle_msgs.msg.Transition.TRANSITION_ACTIVATE,
    )
    activate_action = OpaqueCoroutine(
        coroutine=_activate_when_configured, args=[node, activate_event])
    return LaunchDescription([node, configure_event, activate_action])
"""
    else:
        return header + f"""
from launch import LaunchDescription
from launch.substitutions import PathJoinSubstitution
from launch_ros.actions import Node
from launch_ros.substitutions import FindPackageShare


def generate_launch_description():
    config = PathJoinSubstitution([
        FindPackageShare('{name}'), 'config', 'params.yaml'
    ])
    return LaunchDescription([
        Node(
            package='{name}',
            executable='{name}_node',
            name='{name}',
            parameters=[config],
            output='screen',
{_enclave_arguments(enclave, '            ')}        ),
    ])
"""


def _generate_readme(name: str) -> str:
    """Generate a basic README.md for the package."""
    return f"""# {name}

TODO: Package description

## Usage

```bash
ros2 launch {name} bringup.launch.py
```

## Parameters

See `config/params.yaml` for default parameters.
"""


def create_cpp_package(name: str, dest: Path, component: bool = False,
                       maintainer_name: str = "TODO",
                       maintainer_email: str = "todo@todo.com") -> None:
    _create(name, dest, "cpp", component=component,
            maintainer_name=maintainer_name, maintainer_email=maintainer_email)


def _cpp_files(pkg: Path, name: str, component: bool, maintainer_name: str,
               maintainer_email: str, enclave: Optional[str]) -> None:
    dirs = [
        pkg / "include" / name,
        pkg / "src",
        pkg / "launch",
        pkg / "config",
        pkg / "test",
    ]
    for d in dirs:
        _mkdir(d)

    cpp_header = _copyright_cpp(maintainer_name)

    component_cmake = ""
    if component:
        component_cmake = f"""
find_package(rclcpp_components REQUIRED)
target_link_libraries(${{PROJECT_NAME}}_lib PUBLIC rclcpp_components::component)
ament_export_dependencies(rclcpp_components)
rclcpp_components_register_node(${{PROJECT_NAME}}_lib
  PLUGIN "{name}::{_class_name(name)}Node"
  EXECUTABLE ${{PROJECT_NAME}}_component_node
)
"""

    _write(pkg / "CMakeLists.txt", f"""cmake_minimum_required(VERSION 3.8)
project({name})

if(CMAKE_COMPILER_IS_GNUCXX OR CMAKE_CXX_COMPILER_ID MATCHES "Clang")
  add_compile_options(-Wall -Wextra -Wpedantic)
endif()

find_package(ament_cmake REQUIRED)
find_package(rclcpp REQUIRED)
find_package(rclcpp_lifecycle REQUIRED)

add_library(${{PROJECT_NAME}}_lib SHARED
  src/{name}_node.cpp
)
target_include_directories(${{PROJECT_NAME}}_lib PUBLIC
  $<BUILD_INTERFACE:${{CMAKE_CURRENT_SOURCE_DIR}}/include>
  $<INSTALL_INTERFACE:include/${{PROJECT_NAME}}>
)
target_link_libraries(${{PROJECT_NAME}}_lib PUBLIC
  rclcpp::rclcpp
  rclcpp_lifecycle::rclcpp_lifecycle
)
# Legacy fallback (deprecated since Kilted; prefer target_link_libraries):
# ament_target_dependencies(${{PROJECT_NAME}}_lib rclcpp rclcpp_lifecycle)
{component_cmake}
add_executable({name}_node src/main.cpp)
target_link_libraries({name}_node ${{PROJECT_NAME}}_lib)

install(TARGETS ${{PROJECT_NAME}}_lib
  EXPORT export_${{PROJECT_NAME}}
  ARCHIVE DESTINATION lib
  LIBRARY DESTINATION lib
  RUNTIME DESTINATION bin
)
install(TARGETS {name}_node DESTINATION lib/${{PROJECT_NAME}})
install(DIRECTORY include/ DESTINATION include/${{PROJECT_NAME}})
install(DIRECTORY launch config DESTINATION share/${{PROJECT_NAME}})

if(BUILD_TESTING)
  find_package(ament_lint_auto REQUIRED)
  ament_lint_auto_find_test_dependencies()
  find_package(ament_cmake_gtest REQUIRED)
  find_package(std_msgs REQUIRED)
  ament_add_gtest(test_{name} test/test_{name}.cpp)
  target_link_libraries(test_{name}
    ${{PROJECT_NAME}}_lib
    std_msgs::std_msgs__rosidl_typesupport_cpp
  )
endif()

ament_export_targets(export_${{PROJECT_NAME}} HAS_LIBRARY_TARGET)
ament_export_dependencies(rclcpp rclcpp_lifecycle)
ament_package()
""")

    class_name = _class_name(name)

    _write(pkg / "include" / name / f"{name}_node.hpp", cpp_header + f"""
#pragma once

#include <rclcpp/rclcpp.hpp>
#include <rclcpp_lifecycle/lifecycle_node.hpp>

namespace {name}
{{

class {class_name}Node : public rclcpp_lifecycle::LifecycleNode
{{
public:
  explicit {class_name}Node(const rclcpp::NodeOptions & options = rclcpp::NodeOptions());

  CallbackReturn on_configure(const rclcpp_lifecycle::State &) override;
  CallbackReturn on_activate(const rclcpp_lifecycle::State &) override;
  CallbackReturn on_deactivate(const rclcpp_lifecycle::State &) override;
  CallbackReturn on_cleanup(const rclcpp_lifecycle::State &) override;

private:
  /// QoS event: called when a subscriber with incompatible QoS connects
  void on_offered_qos_incompatible(rclcpp::QOSOfferedIncompatibleQoSInfo & event);
  /// QoS event: called when a publisher with incompatible QoS is discovered
  void on_requested_qos_incompatible(rclcpp::QOSRequestedIncompatibleQoSInfo & event);
}};

}}  // namespace {name}
""")

    component_include = ""
    component_register = ""
    if component:
        component_include = "\n#include <rclcpp_components/register_node_macro.hpp>"
        component_register = f"\n\nRCLCPP_COMPONENTS_REGISTER_NODE({name}::{class_name}Node)\n"

    _write(pkg / "src" / f"{name}_node.cpp", cpp_header + f"""
#include "{name}/{name}_node.hpp"
{component_include}
namespace {name}
{{

{class_name}Node::{class_name}Node(const rclcpp::NodeOptions & options)
: LifecycleNode("{name}", options)
{{
  declare_parameter("publish_rate", 50.0);
  RCLCPP_INFO(get_logger(), "Node created");
}}

{class_name}Node::CallbackReturn
{class_name}Node::on_configure(const rclcpp_lifecycle::State & state)
{{
  RCLCPP_INFO(get_logger(), "Configuring...");
  return LifecycleNode::on_configure(state);
}}

{class_name}Node::CallbackReturn
{class_name}Node::on_activate(const rclcpp_lifecycle::State & state)
{{
  RCLCPP_INFO(get_logger(), "Activating...");
  return LifecycleNode::on_activate(state);
}}

{class_name}Node::CallbackReturn
{class_name}Node::on_deactivate(const rclcpp_lifecycle::State & state)
{{
  RCLCPP_INFO(get_logger(), "Deactivating...");
  return LifecycleNode::on_deactivate(state);
}}

{class_name}Node::CallbackReturn
{class_name}Node::on_cleanup(const rclcpp_lifecycle::State & state)
{{
  RCLCPP_INFO(get_logger(), "Cleaning up...");
  return LifecycleNode::on_cleanup(state);
}}

void {class_name}Node::on_offered_qos_incompatible(
  rclcpp::QOSOfferedIncompatibleQoSInfo & event)
{{
  RCLCPP_WARN(
    get_logger(),
    "Offered incompatible QoS: policy_kind=%d, total_count=%d",
    event.last_policy_kind, event.total_count);
}}

void {class_name}Node::on_requested_qos_incompatible(
  rclcpp::QOSRequestedIncompatibleQoSInfo & event)
{{
  RCLCPP_WARN(
    get_logger(),
    "Requested incompatible QoS: policy_kind=%d, total_count=%d",
    event.last_policy_kind, event.total_count);
}}

}}  // namespace {name}
{component_register}""")

    _write(pkg / "src" / "main.cpp", cpp_header + f"""
#include <rclcpp/rclcpp.hpp>
#include "{name}/{name}_node.hpp"

int main(int argc, char ** argv)
{{
  rclcpp::init(argc, argv);
  auto node = std::make_shared<{name}::{class_name}Node>();
  rclcpp::executors::SingleThreadedExecutor exe;
  exe.add_node(node->get_node_base_interface());
  exe.spin();
  rclcpp::shutdown();
  return 0;
}}
""")

    _write(pkg / "config" / "params.yaml", f"""{_yaml_key(name)}:
  ros__parameters:
    # Add parameters here
    publish_rate: 50.0
""")

    _write(pkg / "test" / f"test_{name}.cpp", cpp_header + f"""
#include <gtest/gtest.h>
#include <rclcpp/rclcpp.hpp>
#include <lifecycle_msgs/msg/state.hpp>
#include <std_msgs/msg/string.hpp>
#include "{name}/{name}_node.hpp"

class {class_name}Test : public ::testing::Test
{{
protected:
  static void SetUpTestSuite()
  {{
    rclcpp::init(0, nullptr);
  }}
  static void TearDownTestSuite()
  {{
    rclcpp::shutdown();
  }}
}};

TEST_F({class_name}Test, NodeCreation)
{{
  auto node = std::make_shared<{name}::{class_name}Node>();
  ASSERT_NE(node, nullptr);
}}

TEST_F({class_name}Test, PublishRateOverride)
{{
  rclcpp::NodeOptions options;
  options.parameter_overrides({{rclcpp::Parameter("publish_rate", 17.0)}});
  auto node = std::make_shared<{name}::{class_name}Node>(options);
  EXPECT_DOUBLE_EQ(node->get_parameter("publish_rate").as_double(), 17.0);
}}

TEST_F({class_name}Test, ManagedPublisherTransitions)
{{
  auto node = std::make_shared<{name}::{class_name}Node>();
  auto publisher = node->create_publisher<std_msgs::msg::String>("managed_probe", 10);
  EXPECT_FALSE(publisher->is_activated());
  ASSERT_EQ(node->configure().id(), lifecycle_msgs::msg::State::PRIMARY_STATE_INACTIVE);
  ASSERT_EQ(node->activate().id(), lifecycle_msgs::msg::State::PRIMARY_STATE_ACTIVE);
  EXPECT_TRUE(publisher->is_activated());
  ASSERT_EQ(node->deactivate().id(), lifecycle_msgs::msg::State::PRIMARY_STATE_INACTIVE);
  EXPECT_FALSE(publisher->is_activated());
  ASSERT_EQ(node->cleanup().id(), lifecycle_msgs::msg::State::PRIMARY_STATE_UNCONFIGURED);
}}
""")

    # Generate launch file (lifecycle=True since C++ template uses LifecycleNode)
    launch_content = _generate_launch_file(
        name, lifecycle=True, maintainer_name=maintainer_name, enclave=enclave)
    _write(pkg / "launch" / "bringup.launch.py", launch_content)

    # Generate README
    _write(pkg / "README.md", _generate_readme(name))

    deps = ["rclcpp", "rclcpp_lifecycle"]
    if component:
        deps.append("rclcpp_components")
    # bringup.launch.py imports launch, launch_ros, and lifecycle_msgs
    _write_package_xml(pkg, name, "ament_cmake", deps,
                       maintainer_name=maintainer_name,
                       maintainer_email=maintainer_email,
                       extra_exec=["launch", "launch_ros", "lifecycle_msgs", "rclpy"],
                       extra_test=["std_msgs"])
    _say(f"Created C++ package: {pkg}")


def _generate_python_lifecycle_node(name: str, class_name: str,
                                    maintainer_name: str = "TODO") -> str:
    """Generate a Python LifecycleNode with proper callback hooks."""
    py_header = _copyright_py(maintainer_name)
    return py_header + f"""
import math
import signal

import rclpy
from rclpy.executors import ExternalShutdownException, SingleThreadedExecutor
from rclpy.lifecycle import LifecycleNode, LifecycleState, TransitionCallbackReturn
{_PYTHON_SIGNAL_IMPORT}


class {class_name}Node(LifecycleNode):

    def __init__(self, **kwargs):
        super().__init__('{name}', **kwargs)
        # Declare once: cleanup/reconfigure must not redeclare the parameter.
        self.declare_parameter('publish_rate', 50.0)
        self.timer = None
        self._timer_period = None
        self.get_logger().info('Node created (unconfigured)')

    def on_configure(self, state: LifecycleState) -> TransitionCallbackReturn:
        rate = self.get_parameter('publish_rate').value
        if type(rate) not in (int, float) or not math.isfinite(rate) or rate <= 0:
            self.get_logger().error('publish_rate must be finite and positive')
            return TransitionCallbackReturn.FAILURE
        period = 1.0 / rate
        # rcl timers use a signed 64-bit nanosecond duration; zero would busy-loop.
        if not math.isfinite(period) or not 1.0 <= period * 1e9 < 2.0 ** 63:
            self.get_logger().error('publish_rate is outside the timer duration range')
            return TransitionCallbackReturn.FAILURE
        self.get_logger().info(f'Configuring with rate={{rate}} Hz')
        self._timer_period = period
        result = super().on_configure(state)
        if result != TransitionCallbackReturn.SUCCESS:
            self._timer_period = None
        return result

    def on_activate(self, state: LifecycleState) -> TransitionCallbackReturn:
        if self._timer_period is None:
            return TransitionCallbackReturn.FAILURE
        result = super().on_activate(state)
        if result != TransitionCallbackReturn.SUCCESS:
            return result
        self.timer = self.create_timer(self._timer_period, self.timer_callback)
        self.get_logger().info('Activated')
        return TransitionCallbackReturn.SUCCESS

    def on_deactivate(self, state: LifecycleState) -> TransitionCallbackReturn:
        # A node that fails to deactivate stays active and keeps its timer.
        result = super().on_deactivate(state)
        if result == TransitionCallbackReturn.SUCCESS:
            self._release_timer()
            self.get_logger().info('Deactivated')
        return result

    def on_cleanup(self, state: LifecycleState) -> TransitionCallbackReturn:
        self._release_timer()
        self._timer_period = None
        self.get_logger().info('Cleaning up')
        return super().on_cleanup(state)

    def on_shutdown(self, state: LifecycleState) -> TransitionCallbackReturn:
        self._release_timer()
        self._timer_period = None
        self.get_logger().info('Shutting down')
        return super().on_shutdown(state)

    def on_error(self, state: LifecycleState) -> TransitionCallbackReturn:
        self._release_timer()
        self._timer_period = None
        return super().on_error(state)

    def _release_timer(self):
        # Ordinary timers are not disabled by lifecycle state changes themselves.
        if self.timer is not None:
            self.destroy_timer(self.timer)
            self.timer = None

    def timer_callback(self):
        pass  # Implement your logic here


{_python_main(class_name)}

if __name__ == '__main__':
    main()
"""


def create_python_package(name: str, dest: Path,
                          maintainer_name: str = "TODO",
                          maintainer_email: str = "todo@todo.com",
                          lifecycle: bool = False) -> None:
    _create(name, dest, "python", lifecycle=lifecycle,
            maintainer_name=maintainer_name, maintainer_email=maintainer_email)


def _python_files(pkg: Path, name: str, lifecycle: bool, maintainer_name: str,
                  maintainer_email: str, enclave: Optional[str]) -> None:
    dirs = [
        pkg / name,
        pkg / "launch",
        pkg / "config",
        pkg / "test",
        pkg / "resource",
    ]
    for d in dirs:
        _mkdir(d)

    py_header = _copyright_py(maintainer_name)

    _write(pkg / name / "__init__.py", py_header)
    _write(pkg / "resource" / name, "")

    class_name = _class_name(name)

    if lifecycle:
        lifecycle_src = _generate_python_lifecycle_node(
            name, class_name, maintainer_name)
        _write(pkg / name / f"{name}_node.py", lifecycle_src)
    else:
        _write(pkg / name / f"{name}_node.py", py_header + f"""
import math
import signal

import rclpy
from rclpy.executors import ExternalShutdownException, SingleThreadedExecutor
from rclpy.node import Node
{_PYTHON_SIGNAL_IMPORT}


class {class_name}Node(Node):

    def __init__(self, **kwargs):
        super().__init__('{name}', **kwargs)
        try:
            self.declare_parameter('publish_rate', 50.0)
            rate = self.get_parameter('publish_rate').value
            if type(rate) not in (int, float) or not math.isfinite(rate) or rate <= 0:
                raise ValueError('publish_rate must be finite and positive')
            period = 1.0 / rate
            if not math.isfinite(period) or not 1.0 <= period * 1e9 < 2.0 ** 63:
                raise ValueError('publish_rate is outside the timer duration range')
            self.timer = self.create_timer(period, self.timer_callback)
        except Exception:
            # A failed constructor never reaches main()'s node assignment.
            self.destroy_node()
            raise
        self.get_logger().info('Node started')

    def timer_callback(self):
        pass  # Implement your logic here

    # QoS event callbacks: to be told when a peer offers or requests incompatible
    # QoS, pass event_callbacks when creating the endpoint. The lines between the
    # markers are a working example for __init__; uncomment them there.
    # rclpy.qos_event is the module name on Humble; later releases use
    # rclpy.event_handler and Lyrical removed the old name.
    # --- qos event example: begin ---
    # try:
    #     from rclpy.event_handler import PublisherEventCallbacks, SubscriptionEventCallbacks
    # except ImportError:  # Humble
    #     from rclpy.qos_event import PublisherEventCallbacks, SubscriptionEventCallbacks
    # from rcl_interfaces.msg import Log
    # self.example_sub = self.create_subscription(
    #     Log, 'example', lambda msg: None, 10,
    #     event_callbacks=SubscriptionEventCallbacks(incompatible_qos=self.on_qos_event))
    # self.example_pub = self.create_publisher(
    #     Log, 'example', 10,
    #     event_callbacks=PublisherEventCallbacks(incompatible_qos=self.on_qos_event))
    # --- qos event example: end ---
    def on_qos_event(self, event):
        self.get_logger().warn(
            f'QoS incompatibility detected: {{event.last_policy_kind}}')


{_python_main(class_name)}

if __name__ == '__main__':
    main()
""")

    _write(pkg / "setup.py", py_header + f"""
from glob import glob

from setuptools import find_packages, setup

package_name = '{name}'

setup(
    name=package_name,
    version='0.1.0',
    packages=find_packages(exclude=['test']),
    data_files=[
        ('share/ament_index/resource_index/packages', ['resource/' + package_name]),
        ('share/' + package_name, ['package.xml']),
        ('share/' + package_name + '/launch', sorted(glob('launch/*.launch.py'))),
        ('share/' + package_name + '/config', ['config/params.yaml']),
    ],
    install_requires=['setuptools'],
    zip_safe=True,
    entry_points={{
        'console_scripts': [
            '{name}_node = {name}.{name}_node:main',
        ],
    }},
)
""")

    _write(pkg / "setup.cfg", f"""[develop]
script_dir=$base/lib/{name}
[install]
install_scripts=$base/lib/{name}
""")

    _write(pkg / "config" / "params.yaml", f"""{_yaml_key(name)}:
  ros__parameters:
    publish_rate: 50.0
""")

    if lifecycle:
        _write(pkg / "test" / f"test_{name}.py", py_header + f"""
import pytest
import rclpy
from {name}.{name}_node import {class_name}Node


@pytest.fixture(scope='module', autouse=True)
def init_rclpy():
    rclpy.init()
    yield
    rclpy.shutdown()


def test_node_creation():
    node = {class_name}Node()
    assert node.get_name() == '{name}'
    node.destroy_node()


def test_lifecycle_configure():
    from rclpy.lifecycle import TransitionCallbackReturn
    node = {class_name}Node()
    ret = node.trigger_configure()
    assert ret == TransitionCallbackReturn.SUCCESS
    node.destroy_node()


def test_lifecycle_activate():
    from rclpy.lifecycle import TransitionCallbackReturn
    node = {class_name}Node()
    node.trigger_configure()
    ret = node.trigger_activate()
    assert ret == TransitionCallbackReturn.SUCCESS
    node.destroy_node()
""")
    else:
        _write(pkg / "test" / f"test_{name}.py", py_header + f"""
import pytest
import rclpy
from {name}.{name}_node import {class_name}Node


@pytest.fixture(scope='module', autouse=True)
def init_rclpy():
    rclpy.init()
    yield
    rclpy.shutdown()


def test_node_creation():
    node = {class_name}Node()
    assert node.get_name() == '{name}'
    node.destroy_node()
""")

    # Standard ament lint test files for Python packages
    _write(pkg / "test" / "test_copyright.py", py_header + """
from ament_copyright.main import main
import pytest


@pytest.mark.copyright
@pytest.mark.linter
def test_copyright():
    rc = main(argv=['.', 'test'])
    assert rc == 0, 'Found errors'
""")

    _write(pkg / "test" / "test_flake8.py", py_header + """
from ament_flake8.main import main_with_errors
import pytest


@pytest.mark.flake8
@pytest.mark.linter
def test_flake8():
    rc, errors = main_with_errors(argv=[])
    assert rc == 0, \\
        'Found %d code style errors / warnings:\\n' % len(errors) + \\
        '\\n'.join(errors)
""")

    _write(pkg / "test" / "test_pep257.py", py_header + """
from ament_pep257.main import main
import pytest


@pytest.mark.pep257
@pytest.mark.linter
def test_pep257():
    rc = main(argv=['.', 'test'])
    assert rc == 0, 'Found errors'
""")

    # Generate launch file (lifecycle=True if Python lifecycle package)
    launch_content = _generate_launch_file(
        name, lifecycle=lifecycle, maintainer_name=maintainer_name, enclave=enclave)
    _write(pkg / "launch" / "bringup.launch.py", launch_content)

    # Generate README
    _write(pkg / "README.md", _generate_readme(name))

    py_deps = ["rclpy"]
    if lifecycle:
        py_deps.append("lifecycle_msgs")
    # bringup.launch.py imports launch and launch_ros
    _write_package_xml(pkg, name, "ament_python", py_deps,
                       maintainer_name=maintainer_name,
                       maintainer_email=maintainer_email,
                       extra_exec=["launch", "launch_ros"],
                       extra_test=["ament_copyright", "ament_flake8",
                                   "ament_pep257", "python3-pytest"])
    _say(f"Created Python package: {pkg}")


def create_interfaces_package(name: str, dest: Path,
                              maintainer_name: str = "TODO",
                              maintainer_email: str = "todo@todo.com") -> None:
    _create(name, dest, "interfaces",
            maintainer_name=maintainer_name, maintainer_email=maintainer_email)


def _interfaces_files(pkg: Path, name: str, maintainer_name: str,
                      maintainer_email: str) -> None:
    dirs = [pkg / "msg", pkg / "srv", pkg / "action"]
    for d in dirs:
        _mkdir(d)

    _write(pkg / "msg" / "Status.msg", """std_msgs/Header header
uint8 mode
string description
float64 battery_voltage
""")

    _write(pkg / "srv" / "SetMode.srv", """string mode
bool force
---
bool success
string message
""")

    _write(pkg / "CMakeLists.txt", f"""cmake_minimum_required(VERSION 3.8)
project({name})

find_package(ament_cmake REQUIRED)
find_package(rosidl_default_generators REQUIRED)
find_package(std_msgs REQUIRED)

rosidl_generate_interfaces(${{PROJECT_NAME}}
  "msg/Status.msg"
  "srv/SetMode.srv"
  DEPENDENCIES std_msgs
)

if(BUILD_TESTING)
  find_package(ament_lint_auto REQUIRED)
  ament_lint_auto_find_test_dependencies()
endif()

ament_export_dependencies(rosidl_default_runtime)
ament_package()
""")

    # Generate README
    _write(pkg / "README.md", _generate_readme(name))

    _write_package_xml(pkg, name, "ament_cmake",
                       ["std_msgs"],
                       maintainer_name=maintainer_name,
                       maintainer_email=maintainer_email,
                       extra_buildtool=["rosidl_default_generators"],
                       extra_exec=["rosidl_default_runtime"],
                       extra_member=["rosidl_interface_packages"])
    _say(f"Created interfaces package: {pkg}")


# ros2_control hardware component API probe. The generated CMakeLists.txt
# compiles cmake/hw_api_probe (below) with try_compile() at configure time:
# Jazzy 4.x and Kilted 5.x still carry the deprecated manual export methods,
# ros2_control 6.12 removed them (and the double* Handle constructor), and
# Humble 2.x has only the manual ones. The probe is a separate C and C++
# project rather than check_cxx_source_compiles(): the ROS imported targets
# need both languages enabled, and a C++-only scratch project fails on CMake
# 4.x with "No known features for C compiler". Keeping the C++ out of the
# CMake text also keeps ament_lint_cmake satisfied.
HW_API_PROBE_CMAKE = """try_compile(HW_API_PROBE_COMPILED
  ${CMAKE_CURRENT_BINARY_DIR}/hw_api_probe
  ${CMAKE_CURRENT_SOURCE_DIR}/cmake/hw_api_probe
  HardwareApiProbe
  hw_api_probe
  CMAKE_FLAGS
    "-Dhardware_interface_DIR=${hardware_interface_DIR}"
    "-Drclcpp_DIR=${rclcpp_DIR}"
    "-Drclcpp_lifecycle_DIR=${rclcpp_lifecycle_DIR}"
  OUTPUT_VARIABLE HW_API_PROBE_OUTPUT
)
file(WRITE ${CMAKE_CURRENT_BINARY_DIR}/hw_api_probe.log "${HW_API_PROBE_OUTPUT}")
if(HW_API_PROBE_COMPILED)
  set(HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES 1 CACHE INTERNAL
    "ros2_control exposes on_export_*_interfaces() and the handle accessors")
  add_definitions(-DHARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES)
  message(STATUS "ros2_control: framework-managed interfaces (on_export_*_interfaces)")
else()
  set(HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES "" CACHE INTERNAL
    "ros2_control exposes only the manual export_*_interfaces() (Humble 2.x)")
  message(STATUS "ros2_control: manual export_*_interfaces (Humble 2.x API)")
endif()"""

HW_API_PROBE_PROJECT = """# Compiled by the parent CMakeLists.txt through try_compile() to detect the
# ros2_control hardware component API. It is never built into the package.
# Every failure is a compile failure, never a configure error, so the parent
# always receives a plain TRUE or FALSE.
cmake_minimum_required(VERSION 3.8)
project(HardwareApiProbe LANGUAGES C CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

find_package(hardware_interface QUIET)
find_package(rclcpp QUIET)
find_package(rclcpp_lifecycle QUIET)

add_executable(hw_api_probe main.cpp)
if(hardware_interface_FOUND AND rclcpp_FOUND AND rclcpp_lifecycle_FOUND)
  target_link_libraries(hw_api_probe PRIVATE
    hardware_interface::hardware_interface
    rclcpp::rclcpp
    rclcpp_lifecycle::rclcpp_lifecycle
  )
else()
  target_compile_definitions(hw_api_probe PRIVATE HW_API_PROBE_MISSING_DEPENDENCIES)
endif()
"""

# Every framework-managed accessor the generated code relies on must exist with
# these signatures, or the manual export path is built instead.
HW_API_PROBE_SOURCE = """
#ifdef HW_API_PROBE_MISSING_DEPENDENCIES
#error "ros2_control, rclcpp, or rclcpp_lifecycle was not found for the API probe"
#endif

#include <vector>

#include <hardware_interface/system_interface.hpp>

// Configure-time probe for the framework-managed hardware component API.
// It is compiled, never linked into the package or executed.
class HardwareApiProbe : public hardware_interface::SystemInterface
{
public:
  std::vector<hardware_interface::StateInterface::ConstSharedPtr>
  on_export_state_interfaces() override
  {
    return {};
  }

  bool uses_handle_accessors()
  {
    const auto & state = get_state_interface_handle("joint/position");
    const auto & command = get_command_interface_handle("joint/position");
    double value = 0.0;
    const bool state_set = set_state(state, value, false);
    const bool command_read = get_command(command, value, false);
    const bool command_set = set_command(command, value, false);
    return state_set && command_read && command_set;
  }
};

int main()
{
  return 0;
}
"""

HW_HEADER_MODERN_MEMBERS = """#ifdef HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES
  // Framework-managed interfaces (ros2_control >= 4.x): the handles are looked
  // up once in on_configure(); read() and write() use only the non-blocking
  // handle accessors, never the name-based helpers (not real-time safe).
  // An entry is nullptr when the URDF does not declare that interface.
  std::vector<hardware_interface::StateInterface::SharedPtr> position_states_;
  std::vector<hardware_interface::StateInterface::SharedPtr> velocity_states_;
  std::vector<hardware_interface::CommandInterface::SharedPtr> position_commands_;
  // State publications skipped because a handle lock was contended.
  std::size_t missed_state_updates_{0};
#endif"""

HW_CONFIGURE_MODERN = """#ifdef HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES
  // Interfaces exist from import time and read() also runs while INACTIVE, so
  // the handles are cached here, not in on_activate(). Name lookup is not
  // real-time safe; it happens only in this lifecycle transition.
  const size_t joints = info_.joints.size();
  position_states_.assign(joints, nullptr);
  velocity_states_.assign(joints, nullptr);
  position_commands_.assign(joints, nullptr);
  for (size_t i = 0; i < joints; i++) {
    const std::string position = info_.joints[i].name + "/" + hardware_interface::HW_IF_POSITION;
    const std::string velocity = info_.joints[i].name + "/" + hardware_interface::HW_IF_VELOCITY;
    if (joint_state_interfaces_.count(position) != 0) {
      position_states_[i] = get_state_interface_handle(position);
    }
    if (joint_state_interfaces_.count(velocity) != 0) {
      velocity_states_[i] = get_state_interface_handle(velocity);
    }
    if (joint_command_interfaces_.count(position) != 0) {
      position_commands_[i] = get_command_interface_handle(position);
    }
  }
#endif"""

HW_ACTIVATE_MODERN = """#ifdef HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES
  // Command interfaces hold NaN until a controller writes them. Start from the
  // measured position, never an arbitrary zero, so the first write() has a
  // finite target. Activation is not the real-time path, so waiting is allowed.
  std::copy(hw_positions_.begin(), hw_positions_.end(), hw_commands_.begin());
  for (size_t i = 0; i < hw_commands_.size(); i++) {
    if (position_commands_[i] && !set_command(position_commands_[i], hw_commands_[i], true)) {
      return hardware_interface::CallbackReturn::ERROR;
    }
    if (position_states_[i] && !set_state(position_states_[i], hw_positions_[i], true)) {
      return hardware_interface::CallbackReturn::ERROR;
    }
    if (velocity_states_[i] && !set_state(velocity_states_[i], hw_velocities_[i], true)) {
      return hardware_interface::CallbackReturn::ERROR;
    }
  }
#endif"""

HW_DEACTIVATE_MODERN = """#ifdef HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES
  for (size_t i = 0; i < hw_commands_.size(); i++) {
    if (position_commands_[i] && !set_command(position_commands_[i], hw_commands_[i], true)) {
      return hardware_interface::CallbackReturn::ERROR;
    }
  }
#endif"""

HW_CLEANUP_MODERN = """#ifdef HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES
  position_states_.clear();
  velocity_states_.clear();
  position_commands_.clear();
#endif"""

HW_READ_MODERN = """#ifdef HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES
  // Non-blocking publication: a contended handle keeps its previous value for
  // this cycle. That is counted, not treated as a hardware error.
  for (size_t i = 0; i < hw_positions_.size(); i++) {
    if (position_states_[i] && !set_state(position_states_[i], hw_positions_[i], false)) {
      ++missed_state_updates_;
    }
    if (velocity_states_[i] && !set_state(velocity_states_[i], hw_velocities_[i], false)) {
      ++missed_state_updates_;
    }
  }
#endif"""

HW_WRITE_MODERN = """#ifdef HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES
  for (size_t i = 0; i < hw_commands_.size(); i++) {
    if (!position_commands_[i]) {
      continue;
    }
    double command = 0.0;
    if (!get_command(position_commands_[i], command, false)) {
      continue;  // contended this cycle: keep the last valid command
    }
    if (!std::isfinite(command)) {
      continue;  // NaN before any controller wrote, or an invalid command: not a target
    }
    hw_commands_[i] = command;
  }
#endif"""


def create_hardware_interface_package(
    name: str, dest: Path,
    maintainer_name: str = "TODO",
    maintainer_email: str = "todo@todo.com",
) -> None:
    """Generate a ros2_control hardware_interface package (C++)."""
    _create(name, dest, "hardware_interface",
            maintainer_name=maintainer_name, maintainer_email=maintainer_email)


def _hardware_files(pkg: Path, name: str, maintainer_name: str,
                    maintainer_email: str) -> None:
    dirs = [
        pkg / "include" / name,
        pkg / "src",
        pkg / "config",
        pkg / "test",
        pkg / "cmake" / "hw_api_probe",
    ]
    for d in dirs:
        _mkdir(d)

    cpp_header = _copyright_cpp(maintainer_name)
    class_name = _class_name(name)

    # --- configure-time ros2_control API probe (see HW_API_PROBE_CMAKE) ---
    _write(pkg / "cmake" / "hw_api_probe" / "CMakeLists.txt", HW_API_PROBE_PROJECT)
    _write(pkg / "cmake" / "hw_api_probe" / "main.cpp", cpp_header + HW_API_PROBE_SOURCE)

    # --- CMakeLists.txt ---
    _write(pkg / "CMakeLists.txt", f"""cmake_minimum_required(VERSION 3.8)
project({name})

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
if(CMAKE_COMPILER_IS_GNUCXX OR CMAKE_CXX_COMPILER_ID MATCHES "Clang")
  add_compile_options(-Wall -Wextra -Wpedantic)
endif()

find_package(ament_cmake REQUIRED)
find_package(hardware_interface REQUIRED)
find_package(pluginlib REQUIRED)
find_package(rclcpp REQUIRED)
find_package(rclcpp_lifecycle REQUIRED)

# Detect ros2_control API (Lyrical/Rolling 6.x changed on_init signature)
if(hardware_interface_VERSION VERSION_GREATER_EQUAL "6.0.0")
  add_definitions(-DHARDWARE_INTERFACE_HAS_PARAMS_API)
endif()

# Detect the hardware component API by compiling cmake/hw_api_probe, not by
# version: Jazzy 4.x/Kilted 5.x still carry the deprecated manual export
# methods, ros2_control 6.12 removed them, and Humble 2.x has only the manual
# ones. The probe is its own C and C++ project because the ROS imported
# targets need both languages enabled.
{HW_API_PROBE_CMAKE}

add_library(${{PROJECT_NAME}} SHARED
  src/{name}_hardware.cpp
)
target_include_directories(${{PROJECT_NAME}} PUBLIC
  $<BUILD_INTERFACE:${{CMAKE_CURRENT_SOURCE_DIR}}/include>
  $<INSTALL_INTERFACE:include/${{PROJECT_NAME}}>
)
target_link_libraries(${{PROJECT_NAME}} PUBLIC
  hardware_interface::hardware_interface
  pluginlib::pluginlib
  rclcpp::rclcpp
  rclcpp_lifecycle::rclcpp_lifecycle
)

pluginlib_export_plugin_description_file(hardware_interface {name}_plugin.xml)

install(TARGETS ${{PROJECT_NAME}}
  EXPORT export_${{PROJECT_NAME}}
  ARCHIVE DESTINATION lib
  LIBRARY DESTINATION lib
  RUNTIME DESTINATION bin
)
install(DIRECTORY include/ DESTINATION include/${{PROJECT_NAME}})
install(DIRECTORY config DESTINATION share/${{PROJECT_NAME}})

if(BUILD_TESTING)
  find_package(ament_lint_auto REQUIRED)
  ament_lint_auto_find_test_dependencies()
  find_package(ament_cmake_gtest REQUIRED)
  ament_add_gtest(test_{name} test/test_{name}.cpp)
  target_link_libraries(test_{name} ${{PROJECT_NAME}})
endif()

ament_export_targets(export_${{PROJECT_NAME}} HAS_LIBRARY_TARGET)
ament_export_dependencies(hardware_interface pluginlib rclcpp rclcpp_lifecycle)
ament_package()
""")

    # --- Header ---
    _write(pkg / "include" / name / f"{name}_hardware.hpp", cpp_header + f"""
#pragma once

#include <cstddef>
#include <string>
#include <vector>

#include <hardware_interface/system_interface.hpp>
#include <hardware_interface/handle.hpp>
#include <hardware_interface/hardware_info.hpp>
#include <hardware_interface/types/hardware_interface_return_values.hpp>
#include <rclcpp/macros.hpp>
#include <rclcpp_lifecycle/state.hpp>

namespace {name}
{{

// Type alias for cross-distro compatibility (Lyrical/Rolling 6.x API change)
#ifdef HARDWARE_INTERFACE_HAS_PARAMS_API
using OnInitArgType = hardware_interface::HardwareComponentInterfaceParams;
#else
using OnInitArgType = hardware_interface::HardwareInfo;
#endif

class {class_name}Hardware : public hardware_interface::SystemInterface
{{
public:
  RCLCPP_SHARED_PTR_DEFINITIONS({class_name}Hardware)

  hardware_interface::CallbackReturn on_init(
    const OnInitArgType & init_param) override;

  hardware_interface::CallbackReturn on_configure(
    const rclcpp_lifecycle::State & previous_state) override;

  hardware_interface::CallbackReturn on_activate(
    const rclcpp_lifecycle::State & previous_state) override;

  hardware_interface::CallbackReturn on_deactivate(
    const rclcpp_lifecycle::State & previous_state) override;

  hardware_interface::CallbackReturn on_cleanup(
    const rclcpp_lifecycle::State & previous_state) override;

#ifndef HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES
  // Humble (2.x) exports interfaces by hand and points them at the buffers
  // below. From Jazzy (4.x) the framework creates them from the <ros2_control>
  // URDF tag, and ros2_control 6.12 removed these overrides.
  std::vector<hardware_interface::StateInterface> export_state_interfaces() override;
  std::vector<hardware_interface::CommandInterface> export_command_interfaces() override;
#endif

  hardware_interface::return_type read(
    const rclcpp::Time & time, const rclcpp::Duration & period) override;

  hardware_interface::return_type write(
    const rclcpp::Time & time, const rclcpp::Duration & period) override;

private:
  // Device-side buffers of this simulated interface. With manual export they
  // are the interface memory; with framework-managed interfaces they are
  // copied through the cached handles in read() and write().
  std::vector<double> hw_positions_;
  std::vector<double> hw_velocities_;
  std::vector<double> hw_commands_;
{HW_HEADER_MODERN_MEMBERS}
}};

}}  // namespace {name}
""")

    # --- Source ---
    _write(pkg / "src" / f"{name}_hardware.cpp", cpp_header + f"""
#include "{name}/{name}_hardware.hpp"

#include <algorithm>
#include <cmath>
#include <string>

#include <hardware_interface/types/hardware_interface_type_values.hpp>
#include <pluginlib/class_list_macros.hpp>
#include <rclcpp/rclcpp.hpp>

namespace {name}
{{

hardware_interface::CallbackReturn {class_name}Hardware::on_init(
  const OnInitArgType & init_param)
{{
  if (hardware_interface::SystemInterface::on_init(init_param) !=
    hardware_interface::CallbackReturn::SUCCESS)
  {{
    return hardware_interface::CallbackReturn::ERROR;
  }}

  hw_positions_.resize(info_.joints.size(), 0.0);
  hw_velocities_.resize(info_.joints.size(), 0.0);
  hw_commands_.resize(info_.joints.size(), 0.0);

  RCLCPP_INFO(
    rclcpp::get_logger("{name}"), "Initialized with %zu joints",
    info_.joints.size());
  return hardware_interface::CallbackReturn::SUCCESS;
}}

hardware_interface::CallbackReturn {class_name}Hardware::on_configure(
  const rclcpp_lifecycle::State & /*previous_state*/)
{{
  RCLCPP_INFO(rclcpp::get_logger("{name}"), "Configuring...");
  // Reset command and state values
  std::fill(hw_positions_.begin(), hw_positions_.end(), 0.0);
  std::fill(hw_velocities_.begin(), hw_velocities_.end(), 0.0);
  std::fill(hw_commands_.begin(), hw_commands_.end(), 0.0);
{HW_CONFIGURE_MODERN}
  return hardware_interface::CallbackReturn::SUCCESS;
}}

hardware_interface::CallbackReturn {class_name}Hardware::on_activate(
  const rclcpp_lifecycle::State & /*previous_state*/)
{{
  RCLCPP_INFO(rclcpp::get_logger("{name}"), "Activating...");
{HW_ACTIVATE_MODERN}
  return hardware_interface::CallbackReturn::SUCCESS;
}}

hardware_interface::CallbackReturn {class_name}Hardware::on_deactivate(
  const rclcpp_lifecycle::State & /*previous_state*/)
{{
  RCLCPP_INFO(rclcpp::get_logger("{name}"), "Deactivating...");
  // These are position targets: zero would command a new position, not a stop.
  // Retain measured positions for this simulated interface. Real hardware needs
  // an explicit driver stop/disable and independent watchdog; this is not one.
  std::copy(hw_positions_.begin(), hw_positions_.end(), hw_commands_.begin());
{HW_DEACTIVATE_MODERN}
  return hardware_interface::CallbackReturn::SUCCESS;
}}

hardware_interface::CallbackReturn {class_name}Hardware::on_cleanup(
  const rclcpp_lifecycle::State & /*previous_state*/)
{{
  RCLCPP_INFO(rclcpp::get_logger("{name}"), "Cleaning up...");
{HW_CLEANUP_MODERN}
  return hardware_interface::CallbackReturn::SUCCESS;
}}

#ifndef HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES
std::vector<hardware_interface::StateInterface>
{class_name}Hardware::export_state_interfaces()
{{
  std::vector<hardware_interface::StateInterface> state_interfaces;
  for (size_t i = 0; i < info_.joints.size(); i++) {{
    state_interfaces.emplace_back(
      info_.joints[i].name, hardware_interface::HW_IF_POSITION, &hw_positions_[i]);
    state_interfaces.emplace_back(
      info_.joints[i].name, hardware_interface::HW_IF_VELOCITY, &hw_velocities_[i]);
  }}
  return state_interfaces;
}}

std::vector<hardware_interface::CommandInterface>
{class_name}Hardware::export_command_interfaces()
{{
  std::vector<hardware_interface::CommandInterface> command_interfaces;
  for (size_t i = 0; i < info_.joints.size(); i++) {{
    command_interfaces.emplace_back(
      info_.joints[i].name, hardware_interface::HW_IF_POSITION, &hw_commands_[i]);
  }}
  return command_interfaces;
}}
#endif

hardware_interface::return_type {class_name}Hardware::read(
  const rclcpp::Time & /*time*/, const rclcpp::Duration & /*period*/)
{{
  // TODO(user): Read actual hardware state here
  // For simulation, mirror commands to positions:
  for (size_t i = 0; i < hw_positions_.size(); i++) {{
    hw_positions_[i] = hw_commands_[i];
  }}
{HW_READ_MODERN}
  return hardware_interface::return_type::OK;
}}

hardware_interface::return_type {class_name}Hardware::write(
  const rclcpp::Time & /*time*/, const rclcpp::Duration & /*period*/)
{{
{HW_WRITE_MODERN}
  // TODO(user): Write commands to actual hardware here
  return hardware_interface::return_type::OK;
}}

}}  // namespace {name}

PLUGINLIB_EXPORT_CLASS(
  {name}::{class_name}Hardware,
  hardware_interface::SystemInterface)
""")

    # --- Plugin description XML ---
    _write(pkg / f"{name}_plugin.xml", f"""<library path="{name}">
  <class name="{name}/{class_name}Hardware"
         type="{name}::{class_name}Hardware"
         base_class_type="hardware_interface::SystemInterface">
    <description>
      Hardware interface for {name}
    </description>
  </class>
</library>
""")

    # --- ros2_control URDF snippet ---
    _write(pkg / "config" / f"{name}.ros2_control.xacro", f"""<?xml version="1.0"?>
<robot xmlns:xacro="http://www.ros.org/wiki/xacro">
  <ros2_control name="{class_name}System" type="system">
    <hardware>
      <plugin>{name}/{class_name}Hardware</plugin>
    </hardware>
    <!-- Example joint: uncomment and adapt for your robot -->
    <!--
    <joint name="joint_1">
      <command_interface name="position"/>
      <state_interface name="position">
        <param name="initial_value">0.0</param>
      </state_interface>
      <state_interface name="velocity"/>
    </joint>
    -->
  </ros2_control>
</robot>
""")

    # --- Controller config ---
    _write(pkg / "config" / "controllers.yaml", """controller_manager:
  ros__parameters:
    update_rate: 100  # Hz

    joint_state_broadcaster:
      type: joint_state_broadcaster/JointStateBroadcaster

    # Example controller: uncomment and adapt
    # joint_trajectory_controller:
    #   type: joint_trajectory_controller/JointTrajectoryController

# joint_trajectory_controller:
#   ros__parameters:
#     joints:
#       - joint_1
#     command_interfaces:
#       - position
#     state_interfaces:
#       - position
#       - velocity
""")

    # --- Test ---
    _write(pkg / "test" / f"test_{name}.cpp", cpp_header + f"""
#include <gtest/gtest.h>
#include "{name}/{name}_hardware.hpp"

TEST({class_name}Test, InterfaceCreation)
{{
  // Verify the hardware interface class can be instantiated
  auto hw = std::make_shared<{name}::{class_name}Hardware>();
  ASSERT_NE(hw, nullptr);
}}

TEST({class_name}Test, OnInitWithEmptyInfo)
{{
  auto hw = std::make_shared<{name}::{class_name}Hardware>();
  {name}::OnInitArgType init_param;
  auto ret = hw->on_init(init_param);
  ASSERT_EQ(ret, hardware_interface::CallbackReturn::SUCCESS);
}}
""")

    # --- README ---
    _write(pkg / "README.md", f"""# {name}

ros2_control hardware interface package.

## Usage

Include the xacro snippet in your robot URDF:
```xml
<xacro:include filename="$(find {name})/config/{name}.ros2_control.xacro"/>
```

Load controllers:
```bash
ros2 launch {name} bringup.launch.py  # if using a launch file
# or manually:
ros2 control load_controller joint_state_broadcaster --set-state active
```

## Configuration

- `config/controllers.yaml` — Controller manager configuration
- `config/{name}.ros2_control.xacro` — Hardware interface URDF snippet

## Command and state policy

- The ros2_control API is detected when CMake configures the package: on Jazzy
  and newer the framework creates the interfaces from the URDF and this code
  caches their handles in `on_configure()`; on Humble the manual export path
  is built instead.
- `read()` and `write()` use only non-blocking handle access; a contended
  handle keeps its previous value for that cycle.
- A non-finite command (the NaN a command interface holds before any
  controller writes it, or an invalid value) is not a target: the last valid
  command is kept. On activation the command is set to the measured position.
- This is a simulation template. It makes no real-time guarantee and provides
  no driver stop, watchdog, or limit enforcement.
""")

    _write_package_xml(
        pkg, name, "ament_cmake",
        ["hardware_interface", "pluginlib", "rclcpp", "rclcpp_lifecycle"],
        maintainer_name=maintainer_name,
        maintainer_email=maintainer_email)
    _say(f"Created hardware_interface package: {pkg}")


def _generate_fleet_launch(name: str, num_robots: int,
                           lifecycle: bool = False,
                           maintainer_name: str = "TODO", *,
                           sros2: bool = False) -> str:
    """Generate isolated nodes with one-shot, observed-state lifecycle startup."""
    header = _copyright_py(maintainer_name)
    node_type = "LifecycleNode" if lifecycle else "Node"
    std_imports = "import asyncio\nimport time\n\n" if lifecycle else ""
    imports = "from launch.actions import GroupAction\n"
    if lifecycle:
        imports = ("from launch.actions import EmitEvent, GroupAction, OpaqueCoroutine\n"
                   "from launch.events import matches_action\n")
    ros_imports = f"from launch_ros.actions import {node_type}, PushRosNamespace\n"
    if lifecycle:
        ros_imports += ("from launch_ros.events.lifecycle import ChangeState\n"
                        "from launch_ros.ros_adapters import get_ros_node\n")
    ros_imports += "from launch_ros.substitutions import FindPackageShare\n"
    if lifecycle:
        ros_imports += "import lifecycle_msgs.msg\nimport lifecycle_msgs.srv\n"
    helper = _LIFECYCLE_ACTIVATION if lifecycle else ""

    definitions, groups = [], []
    for i in range(1, num_robots + 1):
        definitions.append(f"""
    node_{i} = {node_type}(
        package='{name}',
        executable='{name}_node',
        name='{name}_robot_{i}',
        namespace='',
        parameters=[config],
        output='screen',
{_enclave_arguments(_enclave_path(name, f'robot_{i}') if sros2 else None, '        ')}    )
""")
        startup = ""
        if lifecycle:
            startup = f"""
                EmitEvent(event=ChangeState(
                    lifecycle_node_matcher=matches_action(node_{i}),
                    transition_id=lifecycle_msgs.msg.Transition.TRANSITION_CONFIGURE,
                )),
                OpaqueCoroutine(coroutine=_activate_when_configured, args=[
                    node_{i}, ChangeState(
                        lifecycle_node_matcher=matches_action(node_{i}),
                        transition_id=lifecycle_msgs.msg.Transition.TRANSITION_ACTIVATE,
                    ),
                ]),"""
        groups.append(f"""
        GroupAction(
            scoped=True,
            actions=[
                PushRosNamespace('robot_{i}'),
                node_{i},{startup}
            ],
        ),""")
    return header + f"""
{std_imports}from launch import LaunchDescription
{imports}from launch.substitutions import PathJoinSubstitution
{ros_imports}

{helper}def generate_launch_description():
    config = PathJoinSubstitution([
        FindPackageShare('{name}'), 'config', 'params.yaml'
    ])
{''.join(definitions)}
    return LaunchDescription([{''.join(groups)}
    ])
"""


def _enclave_path(name: str, sub: Optional[str] = None) -> str:
    """SROS2 enclave of one process that the generated launch files start."""
    return f"/{name}" if sub is None else f"/{name}/{sub}"


_ALLOW_ALL_PROFILE = """          <topics publish="ALLOW" subscribe="ALLOW">
            <topic>/*</topic>
          </topics>
          <services reply="ALLOW" request="ALLOW">
            <service>/*</service>
          </services>
          <actions call="ALLOW" execute="ALLOW">
            <action>/*</action>
          </actions>
"""


def _generate_sros2_enclave(name: str, dest: Path,
                            maintainer_name: str = "TODO", *,
                            robots: int = 0, component: bool = False,
                            launch_files: Optional[Sequence[str]] = None) -> None:
    """Generate SROS2 policy files with one enclave per launched process.

    Permissions are granted per enclave (sros2 policy schema 0.2.0); the
    profile ns/node attributes only label the process, because every rule
    below uses an absolute name.
    """
    if launch_files is None:
        launch_files = ["bringup.launch.py"] + (["fleet.launch.py"] if robots else [])
    _mkdir(dest / name / "security" / "enclaves" / name)
    # (enclave, profile ns, profile node, process started by the launch files)
    enclaves = [
        (_enclave_path(name, "launch"), "/", "launch_ros",
         "the `ros2 launch` process itself"),
        (_enclave_path(name), "/", name, f"`{name}_node` in `bringup.launch.py`"),
    ] + [
        (_enclave_path(name, f"robot_{i}"), f"/robot_{i}", f"{name}_robot_{i}",
         f"`{name}_robot_{i}` (namespace `/robot_{i}`) in `fleet.launch.py`")
        for i in range(1, robots + 1)
    ]
    policy = "".join(f"""    <enclave path="{path}">
      <profiles>
        <profile ns="{ns}" node="{node}">
{_ALLOW_ALL_PROFILE}        </profile>
      </profiles>
    </enclave>
""" for path, ns, node, _ in enclaves)
    _write(dest / name / "security" / "policies.xml", f"""<?xml version="1.0" encoding="UTF-8"?>
<policy version="0.2.0">
  <enclaves>
{policy}  </enclaves>
</policy>
""")

    _write(dest / name / "security" / "governance.xml", """<?xml version="1.0" encoding="UTF-8"?>
<dds xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
     xsi:noNamespaceSchemaLocation="omg_shared_ca_governance.xsd">
  <domain_access_rules>
    <domain_rule>
      <domains>
        <id_range>
          <min>0</min>
          <max>230</max>
        </id_range>
      </domains>
      <allow_unauthenticated_participants>false</allow_unauthenticated_participants>
      <enable_join_access_control>true</enable_join_access_control>
      <discovery_protection_kind>ENCRYPT</discovery_protection_kind>
      <liveliness_protection_kind>ENCRYPT</liveliness_protection_kind>
      <rtps_protection_kind>ENCRYPT</rtps_protection_kind>
      <topic_access_rules>
        <topic_rule>
          <topic_expression>*</topic_expression>
          <enable_discovery_protection>true</enable_discovery_protection>
          <enable_liveliness_protection>true</enable_liveliness_protection>
          <enable_read_access_control>true</enable_read_access_control>
          <enable_write_access_control>true</enable_write_access_control>
          <metadata_protection_kind>ENCRYPT</metadata_protection_kind>
          <data_protection_kind>ENCRYPT</data_protection_kind>
        </topic_rule>
      </topic_access_rules>
    </domain_rule>
  </domain_access_rules>
</dds>
""")

    table = "".join(f"| `{path}` | {process} |\n" for path, _, _, process in enclaves)
    # create_enclave signs allow-all permissions for one enclave only: the
    # alternative to policies.xml must create every enclave a process selects.
    create_every_enclave = ("for enclave in " + " ".join(path for path, _, _, _ in enclaves)
                            + '; do ros2 security create_enclave "$KEYSTORE" "$enclave"; done')
    launch_lines = "".join(
        f"ROS_SECURITY_ENCLAVE_OVERRIDE={_enclave_path(name, 'launch')} ros2 launch {name} {launch}\n"
        for launch in launch_files)
    component_note = ""
    if component:
        component_note = f"""- Composable nodes run in their container's process and share its enclave
  (one participant per container). Start a container in an enclave from
  `policies.xml`, for example
  `ros2 run rclcpp_components component_container --ros-args --enclave {_enclave_path(name)}`.
"""
    _write(dest / name / "security" / "README.md", f"""# SROS2 Security Configuration for {name}

`policies.xml` gives every process that the launch files start its own
enclave. Permissions are granted per enclave, not per node name.

| Enclave | Process |
| --- | --- |
{table}
## Quick Start

Run from this package's source directory, with the workspace sourced:

```bash
export KEYSTORE=~/sros2_keystore

# create_keystore keeps an existing enclaves/governance.xml, so it signs this
# package's governance rules instead of the default ones.
mkdir -p "$KEYSTORE/enclaves"
cp security/governance.xml "$KEYSTORE/enclaves/governance.xml"
ros2 security create_keystore "$KEYSTORE"

# Create every enclave in policies.xml and sign its permissions
ros2 security generate_artifacts -k "$KEYSTORE" -p security/policies.xml

# Run with security enabled
export ROS_SECURITY_KEYSTORE="$KEYSTORE"
export ROS_SECURITY_ENABLE=true
export ROS_SECURITY_STRATEGY=Enforce
{launch_lines}```

- `ros2 launch` starts without `--ros-args`, so `ROS_SECURITY_ENCLAVE_OVERRIDE`
  is the only way to select its enclave. Every node in the launch files sets
  `ROS_SECURITY_ENCLAVE_OVERRIDE` and `--enclave` to its own enclave, so no
  node inherits the launch enclave.
- `generate_artifacts` writes the current `ROS_DOMAIN_ID` into every
  permissions file. After changing `ROS_DOMAIN_ID`, run it again.
- `create_keystore` signs `enclaves/governance.xml` only when
  `enclaves/governance.p7s` does not exist yet. After editing `governance.xml`,
  use a new keystore, or copy the file again, delete
  `$KEYSTORE/enclaves/governance.p7s` and run `create_keystore` again.
- Allow-all permissions without `policies.xml`: `create_enclave` signs
  permissions that allow every topic, service and action for one enclave.
  Instead of `generate_artifacts`, create every enclave in the table:
  `{create_every_enclave}`
{component_note}
## Files

- `policies.xml` — one enclave per launched process, for `generate_artifacts`
- `governance.xml` — domain-level security governance rules
- `enclaves/{name}/` — stays empty: keys and certificates are created in the
  keystore (`$KEYSTORE/enclaves/`), not in this package
""")


def _class_name(name: str) -> str:
    """Convert a snake_case package name to CamelCase class name."""
    return "".join(w.capitalize() for w in name.split("_"))


def _write_package_xml(pkg: Path, name: str, build_type: str,
                       deps: list,
                       maintainer_name: str = "TODO",
                       maintainer_email: str = "todo@todo.com",
                       extra_exec: Optional[list] = None,
                       extra_member: Optional[list] = None,
                       extra_buildtool: Optional[list] = None,
                       extra_test: Optional[list] = None) -> None:
    dep_lines = "\n".join(f"  <depend>{d}</depend>" for d in deps)
    exec_lines = ""
    if extra_exec:
        exec_lines = "\n" + "\n".join(
            f"  <exec_depend>{d}</exec_depend>" for d in extra_exec)
    buildtool_lines = ""
    if extra_buildtool:
        buildtool_lines = "\n" + "\n".join(
            f"  <buildtool_depend>{b}</buildtool_depend>" for b in extra_buildtool)
    member_lines = ""
    if extra_member:
        member_lines = "\n" + "\n".join(
            f"  <member_of_group>{m}</member_of_group>" for m in extra_member)
    test_lines = "\n  <test_depend>ament_lint_auto</test_depend>" \
                 "\n  <test_depend>ament_lint_common</test_depend>"
    if extra_test:
        test_lines += "\n" + "\n".join(
            f"  <test_depend>{t}</test_depend>" for t in extra_test)

    _write(pkg / "package.xml", f"""<?xml version="1.0"?>
<?xml-model href="http://download.ros.org/schema/package_format3.xsd"
  schematypens="http://www.w3.org/2001/XMLSchema"?>
<package format="3">
  <name>{name}</name>
  <version>0.1.0</version>
  <description>TODO: Package description</description>
  <maintainer email={_xml_quoteattr(maintainer_email)}>{_xml_escape(maintainer_name)}</maintainer>
  <license>Apache-2.0</license>

  <buildtool_depend>{build_type}</buildtool_depend>{buildtool_lines}
{dep_lines}{exec_lines}
{test_lines}
{member_lines}
  <export>
    <build_type>{build_type}</build_type>
  </export>
</package>
""")


# --- Option combinations and generation ---------------------------------------

def _option_problem(kind: str, component: bool = False, lifecycle: bool = False,
                    robots: int = 0, sros2: bool = False) -> Optional[str]:
    """Why the CLI rejects an option combination, or None when it accepts it."""
    if component and kind != "cpp":
        return f"--component only applies to --type cpp (got --type {kind})"
    if lifecycle and kind not in ("cpp", "python"):
        return f"--lifecycle only applies to --type cpp or python (got --type {kind})"
    if robots and kind not in ("cpp", "python"):
        return f"--robots only applies to --type cpp or python (got --type {kind})"
    if robots < 0:
        return f"--robots must be >= 0 (got {robots})"
    if sros2 and kind not in ("cpp", "python"):
        return (f"--sros2 only applies to --type cpp or python (got --type {kind}): "
                "only those packages have launch files that select the enclaves")
    return None


def _yaml_key(name: str) -> str:
    """The params.yaml key for a node named after the package.

    PyYAML resolves these plain scalars to bool or None (YAML 1.1 implicit
    resolvers in yaml/resolver.py: bool yes|no|true|false|on|off and null,
    lowercase forms). REP 144 names are lowercase and start with a letter, so
    no other implicit tag applies; quoting keeps the key a string for tools
    that read params.yaml with PyYAML.
    """
    return f'"{name}"' if name in _YAML11_NON_STRING_WORDS else name


_YAML11_NON_STRING_WORDS = frozenset({"yes", "no", "true", "false", "on", "off", "null"})


def _render_tree(name: str, kind: str, *, dest: Optional[Path] = None,
                 component: bool = False, lifecycle: bool = False, robots: int = 0,
                 sros2: bool = False, maintainer_name: str = "TODO",
                 maintainer_email: str = "todo@todo.com") -> _Sink:
    """Render one package in memory: no disk access and no output.

    Flags that a package type ignores are ignored here as well, so every
    combination renders; the CLI rejects invalid ones with _option_problem.
    """
    root = _RENDER_ROOT if dest is None else Path(dest)
    pkg = root / name
    with _capture(pkg) as sink:
        enclave = _enclave_path(name) if sros2 else None
        if kind == "cpp":
            _cpp_files(pkg, name, component, maintainer_name, maintainer_email, enclave)
        elif kind == "python":
            _python_files(pkg, name, lifecycle, maintainer_name, maintainer_email, enclave)
        elif kind == "interfaces":
            _interfaces_files(pkg, name, maintainer_name, maintainer_email)
        elif kind == "hardware_interface":
            _hardware_files(pkg, name, maintainer_name, maintainer_email)
        else:
            raise ValueError(f"Unknown package type {kind!r}")
        launch_files = ["bringup.launch.py"] if kind in ("cpp", "python") else []
        fleet = robots > 0 and kind in ("cpp", "python")
        if fleet:
            fleet_path = pkg / "launch" / "fleet.launch.py"
            _write(fleet_path, _generate_fleet_launch(
                name, robots, lifecycle=lifecycle or kind == "cpp",
                maintainer_name=maintainer_name, sros2=sros2))
            launch_files.append("fleet.launch.py")
            # This private config is passed explicitly to each generated fleet node.
            # Their remapped names/namespaces cannot match the single-node YAML key.
            config_path = pkg / "config" / "params.yaml"
            _write(config_path, _read(config_path).replace(_yaml_key(name) + ':', '/**:', 1))
            _say(f"  + fleet launch for {robots} robots: {fleet_path}")
        if sros2:
            _generate_sros2_enclave(name, root, maintainer_name=maintainer_name,
                                    robots=robots if fleet else 0,
                                    component=component and kind == "cpp",
                                    launch_files=launch_files)
            _say(f"  + SROS2 security enclave: {pkg / 'security'}")
    return sink


def _render(name: str, kind: str, **options) -> Dict[str, str]:
    """Rendered files of one package, {relative path: text}."""
    return dict(_render_tree(name, kind, **options).files)


def _materialize(sink: _Sink, pkg: Path) -> None:
    _mkdir(pkg)
    for rel in sorted(sink.dirs):
        _mkdir(pkg / rel)
    for rel, text in sink.files.items():
        _write(pkg / rel, text)


def _generate(name: str, dest: Path, kind: str, **options) -> None:
    """Write a rendered package. Callers validate the name and destination."""
    sink = _render_tree(name, kind, dest=Path(dest), **options)
    _materialize(sink, Path(dest) / name)
    for message in sink.messages:
        print(message)


def _create(name: str, dest: Path, kind: str, **options) -> None:
    """Library entry: reject unusable names before anything is written."""
    errors, notes = _name_findings(
        name, kind, **{k: v for k, v in options.items()
                       if k in ("component", "lifecycle", "robots", "sros2")})
    for note in notes:
        print(f"Note: {note}", file=sys.stderr)
    if errors:
        raise ValueError(f"Package name '{name}' is invalid: " + "; ".join(errors))
    _package_path(name, dest)
    _generate(name, dest, kind, **options)


# --- Package name checks -------------------------------------------------------
# Each rule comes from a consumer of the generated tree; a check that cannot be
# decided on this host abstains (Note or silence), it never guesses. The
# upstream files and tags are listed in docs/sources.json (covers this script).

# rosidl_adapter parser.py VALID_PACKAGE_NAME_PATTERN (same on Humble..Rolling).
_ROSIDL_PACKAGE_NAME = re.compile('^(?!.*__)(?!.*_$)[a-z][a-z0-9_]*$')

# C++ keywords: ISO C++ working draft N4950 [lex.key] Table 5 and the
# alternative representations in [lex.key] Table 6 (cplusplus/draft tag n4950,
# source/lex.tex). The C++20 additions are listed in [diff.cpp17.lex]
# (source/compatibility.tex); every other entry is a keyword in C++17 too.
_CXX20_NEW_KEYWORDS = frozenset({
    "char8_t", "concept", "consteval", "constinit", "co_await", "co_return",
    "co_yield", "requires"})
_CXX_KEYWORDS = frozenset({
    "alignas", "alignof", "asm", "auto", "bool", "break", "case", "catch", "char",
    "char8_t", "char16_t", "char32_t", "class", "concept", "const", "consteval",
    "constexpr", "constinit", "const_cast", "continue", "co_await", "co_return",
    "co_yield", "decltype", "default", "delete", "do", "double", "dynamic_cast",
    "else", "enum", "explicit", "export", "extern", "false", "float", "for",
    "friend", "goto", "if", "inline", "int", "long", "mutable", "namespace", "new",
    "noexcept", "nullptr", "operator", "private", "protected", "public", "register",
    "reinterpret_cast", "requires", "return", "short", "signed", "sizeof", "static",
    "static_assert", "static_cast", "struct", "switch", "template", "this",
    "thread_local", "throw", "true", "try", "typedef", "typeid", "typename", "union",
    "unsigned", "using", "virtual", "void", "volatile", "wchar_t", "while",
    "and", "and_eq", "bitand", "bitor", "compl", "not", "not_eq", "or", "or_eq",
    "xor", "xor_eq"})

# CMake policy CMP0037: add_library, add_executable and add_custom_target reject
# the names in cmGlobalGenerator::IsReservedTarget for every generator (the same
# list in Kitware/CMake v3.22.1, v3.28.3 and v4.1.2 Source/cmGlobalGenerator.cxx;
# only the lowercase ones are REP 144 names). The test target is reserved once
# testing is enabled, which ament_cmake_test does unconditionally
# (ament_cmake_test-extras.cmake: enable_testing()).
_CMAKE_RESERVED_TARGETS = frozenset({
    "all", "ALL_BUILD", "help", "install", "INSTALL", "preinstall", "clean",
    "edit_cache", "rebuild_cache", "ZERO_CHECK"})
_CMAKE_TESTING_TARGETS = frozenset({"test"})
_CMAKE_TARGET_COMMAND = re.compile(
    r'\b(add_library|add_executable|add_custom_target|rosidl_generate_interfaces)\(\s*([^\s)]+)')
_CMAKE_TARGET_REF = re.compile(r'\b([A-Za-z][A-Za-z0-9_]*)::([A-Za-z0-9_.+-]+)')
_CMAKE_EXPORT_PACKAGES = 64
_CMAKE_EXPORT_FILE_BYTES = 1 << 20

_PROBE_NAME = "zz_probe_pkg"
_CONTROL_NAME = "zz_control_pkg"
_SUBPROCESS_TIMEOUT = 15.0
_SHADOW_PROBE_BUDGET = 30.0
_COMPILER_TIMEOUT = 10.0

Runner = Callable[[Sequence[str], Optional[Path], float], Optional[Tuple[int, str]]]


def _run(argv: Sequence[str], cwd: Optional[Path], timeout: float) -> Optional[Tuple[int, str]]:
    """Run a probe; None when it cannot start or does not finish in time."""
    try:
        done = subprocess.run(list(argv), cwd=cwd, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, errors="replace",
                              timeout=timeout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return done.returncode, done.stdout


_PROBE_CACHE: Dict[Tuple[str, ...], Optional[Tuple[int, str]]] = {}


def _cached(runner: Runner, argv: Sequence[str], timeout: float) -> Optional[Tuple[int, str]]:
    if runner is not _run:
        return runner(argv, None, timeout)
    key = tuple(argv)
    if key not in _PROBE_CACHE:
        _PROBE_CACHE[key] = _run(argv, None, timeout)
    return _PROBE_CACHE[key]


def _cmake_target_properties(text: str) -> Dict[str, Tuple[List[str], List[str]]]:
    """{imported target: (compile features, linked ns::targets)} of an export file."""
    found: Dict[str, Tuple[List[str], List[str]]] = {}
    token = re.compile(r'\s*(?:"((?:[^"\\]|\\.)*)"|([^\s()"]+)|(\)))', re.S)
    for match in re.finditer(r'set_target_properties\(\s*([^\s)]+)\s+PROPERTIES\b', text):
        position, values = match.end(), []
        while True:
            item = token.match(text, position)
            if item is None or item.group(3):
                break
            position = item.end()
            values.append(item.group(1) if item.group(1) is not None else item.group(2))
        properties = dict(zip(values[0::2], values[1::2]))
        features, links = found.setdefault(match.group(1), ([], []))
        features.extend(re.findall(r'cxx_std_\d+', properties.get("INTERFACE_COMPILE_FEATURES", "")))
        links.extend(f"{ns}::{target}" for ns, target in
                     _CMAKE_TARGET_REF.findall(properties.get("INTERFACE_LINK_LIBRARIES", "")))
    return found


def _package_exports(package: str, prefixes: Sequence[str]) -> Dict[str, Tuple[List[str], List[str]]]:
    # ament_export_targets installs <export>Export.cmake into share/<package>/cmake
    # with the namespace "<package>::" (ament_cmake_export_targets).
    for prefix in prefixes:
        directory = Path(prefix) / "share" / package / "cmake"
        if not os.path.isdir(directory):  # Path.is_dir() raises up to Python 3.13 in a closed prefix
            continue
        found: Dict[str, Tuple[List[str], List[str]]] = {}
        for path in sorted(directory.glob("*.cmake")):
            try:
                if path.stat().st_size > _CMAKE_EXPORT_FILE_BYTES:
                    continue
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for target, (features, links) in _cmake_target_properties(text).items():
                entry = found.setdefault(target, ([], []))
                entry[0].extend(features)
                entry[1].extend(links)
        return found
    return {}


def _required_cxx_standard(cmakelists: str, environ: Dict[str, str]) -> Tuple[int, str]:
    """Highest C++ standard that the rendered CMakeLists.txt or a linked target requires.

    Follows the namespaced targets it links through the export files of the
    sourced workspace (AMENT_PREFIX_PATH); an INTERFACE cxx_std_N feature is a
    floor for every consumer. Returns (standard, evidence); 0 when nothing
    states a standard.
    """
    standard, evidence = 0, ""
    explicit = re.search(r'set\(CMAKE_CXX_STANDARD\s+(\d+)\)', cmakelists)
    if explicit:
        standard, evidence = int(explicit.group(1)), "CMAKE_CXX_STANDARD in CMakeLists.txt"
    prefixes = [p for p in environ.get("AMENT_PREFIX_PATH", "").split(os.pathsep) if p]
    if not prefixes:
        return standard, evidence
    queue = [(f"{ns}::{target}", "") for ns, target in sorted(set(_CMAKE_TARGET_REF.findall(cmakelists)))]
    seen: Set[str] = set()
    packages: Dict[str, Dict[str, Tuple[List[str], List[str]]]] = {}
    while queue:
        target, via = queue.pop(0)
        if target in seen:
            continue
        seen.add(target)
        package = target.split("::", 1)[0]
        if package not in packages:
            if len(packages) >= _CMAKE_EXPORT_PACKAGES:
                continue
            packages[package] = _package_exports(package, prefixes)
        features, links = packages[package].get(target, ([], []))
        chain = f"{via} -> {target}" if via else target
        for feature in features:
            level = int(feature[len("cxx_std_"):])
            if level > standard:
                standard, evidence = level, f"{chain} requires {feature} (package {package})"
        queue.extend((link, chain) for link in links)
    return standard, evidence


def _predefined_macros(standard: int, environ: Dict[str, str], runner: Runner) -> Tuple[Set[str], str]:
    """Object-like macros the host C++ compiler predefines in GNU mode.

    CMake builds with extensions on by default (CMAKE_CXX_EXTENSIONS), and GNU
    mode predefines plain names such as `linux`. Empty when no compiler runs.
    """
    command = shlex.split(environ.get("CXX") or "c++")
    compiler = shutil.which(command[0]) if command else None
    if compiler is None:
        return set(), ""
    result = _cached(runner, [compiler, *command[1:], f"-std=gnu++{max(standard, 17)}",
                              "-dM", "-E", "-x", "c++", os.devnull], _COMPILER_TIMEOUT)
    if result is None or result[0] != 0:
        return set(), compiler
    return set(re.findall(r'^#define ([A-Za-z_][A-Za-z0-9_]*)(?=\s|$)', result[1], re.M)), compiler


def _startup_modules(runner: Runner) -> Optional[Set[str]]:
    result = _cached(runner, [sys.executable, "-I", "-c",
                              "import sys; print('\\n'.join(sorted(sys.modules)))"],
                     _SUBPROCESS_TIMEOUT)
    if result is None or result[0] != 0:
        return None
    return set(result[1].split())


def _module_location(name: str) -> Optional[str]:
    """'built-in', 'frozen', 'path' or None for a top-level module name."""
    if name in sys.builtin_module_names:
        return "built-in"
    if _imp.is_frozen(name):
        return "frozen"
    try:
        spec = importlib.util.find_spec(name)
    except (ImportError, ValueError):
        return "path"
    return None if spec is None else "path"


def _python_imports(files: Dict[str, str]) -> Dict[str, str]:
    """{top-level module: first rendered file} of every absolute import."""
    imports: Dict[str, str] = {}
    for rel in sorted(files):
        if not rel.endswith(".py"):
            continue
        for node in ast.walk(ast.parse(files[rel])):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            else:
                continue
            for module in names:
                imports.setdefault(module.split(".")[0], rel)
    return imports


def _excluded_packages(setup_py: str) -> Set[str]:
    excluded: Set[str] = set()
    for node in ast.walk(ast.parse(setup_py)):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "find_packages":
            for kw in node.keywords:
                if kw.arg == "exclude" and isinstance(kw.value, (ast.List, ast.Tuple)):
                    excluded.update(e.value for e in kw.value.elts
                                    if isinstance(e, ast.Constant) and isinstance(e.value, str))
    return excluded


def _shadowing_evidence(name: str, options: Dict[str, Any], runner: Runner) -> Tuple[Optional[str], Optional[str]]:
    """Run setup.py (and pytest) the way colcon does: from the package directory.

    Python puts that directory first on sys.path, so a package directory named
    like a standard library module hides it. Returns (error, note); an error
    needs the candidate to fail where a neutral name passes.
    """
    commands = [[sys.executable, "-B", "setup.py", "--name"]]
    if importlib.util.find_spec("pytest") is not None:
        commands.append([sys.executable, "-B", "-m", "pytest", "--version"])
    abstain = (f"could not decide on this host whether '{name}' hides the standard library "
               "module for setup.py and pytest, which colcon runs from the package directory")
    with tempfile.TemporaryDirectory(prefix="create_package_probe_") as tmp:
        trees = {}
        for label, probe_name in (("candidate", name), ("control", _CONTROL_NAME)):
            pkg = Path(tmp) / label / probe_name
            _materialize(_render_tree(probe_name, "python", **options), pkg)
            trees[label] = pkg
        budget = _SHADOW_PROBE_BUDGET
        for command in commands:
            outcome = {}
            for label in ("candidate", "control"):
                if budget <= 0:
                    return None, abstain
                timeout = min(_SUBPROCESS_TIMEOUT, budget)
                started = time.monotonic()
                outcome[label] = runner(command, trees[label], timeout)
                budget -= time.monotonic() - started
            if outcome["candidate"] is None or outcome["control"] is None or outcome["control"][0] != 0:
                return None, abstain
            if outcome["candidate"][0] != 0:
                shown = " ".join(["python3", *command[1:]])
                return (f"'{shown}' fails in the generated package directory (exit "
                        f"{outcome['candidate'][0]}) and passes for a neutral name: the "
                        f"package directory hides the standard library module '{name}' "
                        f"from Python {sys.version.split()[0]}, and colcon runs setup.py "
                        "and pytest from there"), None
    return None, None


def _name_findings(name: str, kind: str, *, component: bool = False, lifecycle: bool = False,
                   robots: int = 0, sros2: bool = False, runner: Optional[Runner] = None,
                   environ: Optional[Dict[str, str]] = None) -> Tuple[List[str], List[str]]:
    """(errors, notes) for a package name; an error means the package cannot be used."""
    run = _run if runner is None else runner
    env = dict(os.environ) if environ is None else environ
    if not re.fullmatch(r'[a-z][a-z0-9_]*', name):
        return ["use snake_case (lowercase letters, digits, underscores; must start with "
                "a letter, REP 144)"], []
    errors: List[str] = []
    notes: List[str] = []
    options: Dict[str, Any] = dict(component=component, lifecycle=lifecycle, robots=robots, sros2=sros2)
    if "__" in name:
        errors.append("it contains consecutive underscores, which REP 144 reserves as a "
                      "separator for generated symbols")
    if len(name) < 2:
        errors.append("REP 144 requires at least two characters")
    if kind == "interfaces" and "__" not in name and not _ROSIDL_PACKAGE_NAME.match(name):
        errors.append("rosidl rejects interface package names that end with an underscore")
    python_module = kind in ("python", "interfaces")
    cxx_namespace = kind in ("cpp", "hardware_interface", "interfaces")
    if python_module and keyword.iskeyword(name):
        errors.append(f"'{name}' is a Python keyword, so the generated Python module "
                      "cannot be imported")
    candidate = _render_tree(name, kind, **options)
    standard, evidence = 0, ""
    if cxx_namespace and name in _CXX_KEYWORDS - _CXX20_NEW_KEYWORDS:
        errors.append(f"'{name}' is a C++ keyword, so the generated C++ namespace "
                      "does not compile")
    elif cxx_namespace and name in _CXX20_NEW_KEYWORDS:
        if kind != "interfaces":
            standard, evidence = _required_cxx_standard(candidate.files.get("CMakeLists.txt", ""), env)
        if standard >= 20:
            errors.append(f"'{name}' is a C++20 keyword and {evidence}, so the generated "
                          "C++ namespace does not compile")
        else:
            notes.append(f"'{name}' is a C++20 keyword: the generated C++ namespace builds "
                         "in C++17 mode but fails where rclcpp requires C++20 (Lyrical and "
                         "newer) or where the compiler defaults to C++20 (GCC 16)")
    if cxx_namespace and not errors:
        macros, compiler = _predefined_macros(standard, env, run)
        if name in macros:
            errors.append(f"the C++ compiler {compiler} predefines the macro '{name}' in "
                          "the GNU mode that CMake uses by default, so the generated C++ "
                          "namespace does not compile")
    if kind == "python":
        excluded = _excluded_packages(candidate.files["setup.py"])
        if name in excluded:
            errors.append(f"the generated setup.py excludes '{name}' from find_packages(), "
                          "so the package module would not be installed")
    probe = _render_tree(_PROBE_NAME, kind, **options)
    for element in ET.fromstring(probe.files["package.xml"]):
        if element.tag.endswith("depend") and (element.text or "").strip() == name:
            errors.append(f"the generated package.xml has <{element.tag}>{name}</{element.tag}>, "
                          "and colcon and catkin_pkg reject a package that depends on itself")
    targets = {target.replace("${PROJECT_NAME}", name)
               for _, target in _CMAKE_TARGET_COMMAND.findall(candidate.files.get("CMakeLists.txt", ""))}
    reserved = set(_CMAKE_RESERVED_TARGETS)
    if "find_package(ament_cmake REQUIRED)" in candidate.files.get("CMakeLists.txt", ""):
        reserved |= _CMAKE_TESTING_TARGETS
    if targets & reserved:
        errors.append(f"CMake reserves the target name '{name}' (policy CMP0037), and the "
                      "generated CMakeLists.txt creates a target named after the package")
    if not python_module:
        return errors, notes
    location = _module_location(name)
    if location in ("built-in", "frozen"):
        errors.append(f"'{name}' is a {location} module of this Python, which import "
                      "resolves before any package, so the generated package cannot be imported")
    elif location == "path":
        loaded = _startup_modules(run)
        if loaded is not None and name in loaded:
            errors.append(f"every Python process imports '{name}' at startup, before any "
                          "package path, so the generated package cannot be imported")
    if kind == "python":
        imported = _python_imports(probe.files)
        imported.pop(_PROBE_NAME, None)
        if name in imported and location not in ("built-in", "frozen"):
            errors.append(f"the generated {imported[name]} imports '{name}', which would "
                          "resolve to this package instead")
    stdlib = name in getattr(sys, "stdlib_module_names", ()) and location == "path"
    if stdlib and not errors and kind == "python":
        error, note = _shadowing_evidence(name, options, run)
        if error:
            errors.append(error)
        if note:
            notes.append(note)
    if stdlib and not errors:
        notes.append(f"'{name}' is also a standard library module: any process with this "
                     "package's install space on PYTHONPATH imports this package instead "
                     "of the standard library module")
    return errors, notes


# --- --force precheck ----------------------------------------------------------
# A path belongs to an earlier generation only when a whole option combination
# explains it: every file that combination writes beyond the requested ones
# exists. Directories are no evidence: git keeps no empty directory, so a
# clone of a generated package lacks them. Paths of a partly deleted earlier
# generation, user files and files that another package type happens to share
# are left alone.

class _Combo(NamedTuple):
    kind: str
    component: bool
    lifecycle: bool
    robots: int
    sros2: bool


# The evidence space: robots in {0, 1} is enough because the set of written
# paths does not depend on the robot count (pinned by a test).
_EVIDENCE = [_Combo(*axes) for axes in itertools.product(
    _KINDS, (False, True), (False, True), (0, 1), (False, True))]


def _combo_flags(combo: _Combo, robots: str = "N") -> str:
    flags = ["--type", combo.kind]
    flags += ["--component"] if combo.component else []
    flags += ["--lifecycle"] if combo.lifecycle else []
    flags += ["--robots", robots] if combo.robots else []
    flags += ["--sros2"] if combo.sros2 else []
    return " ".join(flags)


def _combo_paths(sink: _Sink) -> Set[str]:
    return set(sink.files) | sink.dirs


def _stale_generation(name: str, pkg: Path, request: _Combo, maintainer_name: str,
                      maintainer_email: str) -> Tuple[Dict[str, List[Tuple[_Combo, _Sink]]], List[Tuple[str, str]]]:
    """Paths an earlier generation left that the request would not write, and kind collisions."""
    people: Dict[str, Any] = dict(maintainer_name=maintainer_name, maintainer_email=maintainer_email)
    new = _render_tree(name, request.kind, component=request.component,
                       lifecycle=request.lifecycle, robots=request.robots,
                       sros2=request.sros2, **people)
    wanted = _combo_paths(new)
    # Combinations that write the same paths form one candidate generation;
    # each keeps its own render for the content comparison.
    renders: Dict[frozenset, List[Tuple[_Combo, _Sink]]] = {}
    for combo in _EVIDENCE:
        sink = _render_tree(name, combo.kind, component=combo.component,
                            lifecycle=combo.lifecycle, robots=combo.robots,
                            sros2=combo.sros2, **people)
        key = frozenset([("f", p) for p in sink.files] + [("d", p) for p in sink.dirs])
        renders.setdefault(key, []).append((combo, sink))
    stale: Dict[str, List[Tuple[_Combo, _Sink]]] = {}
    for group in renders.values():
        render = group[0][1]
        extra_files = set(render.files) - wanted
        if extra_files and all(os.path.lexists(pkg / rel) for rel in extra_files):
            extra_dirs = {rel for rel in render.dirs - wanted if os.path.lexists(pkg / rel)}
            for rel in extra_files | extra_dirs:
                stale.setdefault(rel, []).extend(group)
    collisions = [(rel, "a directory where the generator writes a file")
                  for rel in sorted(new.files) if (pkg / rel).is_dir()]
    collisions += [(rel, "a file where the generator needs a directory")
                   for rel in sorted(new.dirs)
                   if os.path.lexists(pkg / rel) and not (pkg / rel).is_dir()]
    return stale, collisions


def _force_refusal(name: str, pkg: Path, request: _Combo, maintainer_name: str,
                   maintainer_email: str) -> Optional[str]:
    stale, collisions = _stale_generation(name, pkg, request, maintainer_name, maintainer_email)
    if not stale and not collisions:
        return None
    lines = [f"Error: --force would keep files of an earlier generation in '{pkg}' "
             "or cannot write the package there. Nothing was written."]
    if stale:
        lines.append(f"These paths were generated with other options and "
                     f"'{_combo_flags(request, str(request.robots))}' would not write them:")
        listed = [rel for rel in sorted(stale)
                  if not any(other.startswith(rel + "/") for other in stale)]
        target = request._replace(robots=min(request.robots, 1))
        for rel in listed:
            entries = stale[rel]
            valid = [combo for combo, _ in entries if _option_problem(*combo) is None]
            pool = valid or [combo for combo, _ in entries]
            best = min(pool, key=lambda c: (sum(a != b for a, b in zip(c, target)),
                                            len(_combo_flags(c)), _combo_flags(c)))
            if rel not in {r for _, sink in entries for r in sink.files}:
                label = "directory"
            else:
                try:
                    current: Optional[bytes] = (pkg / rel).read_bytes() if (pkg / rel).is_file() else None
                except OSError:
                    current = None
                same = any(sink.files.get(rel, "").encode("utf-8") == current for _, sink in entries)
                label = "same as generated" if same else "cannot tell whether it was modified"
            shown = rel + "/" if label == "directory" else rel
            if valid:
                lines.append(f"  {shown}  [{label}]  generated by: {_combo_flags(best)}")
            else:
                lines.append(f"  {shown}  [{label}]  generated by an option combination the "
                             f"current CLI does not accept ({_option_problem(*best)}); "
                             "move or delete it")
    if collisions:
        lines.append("These paths have the wrong type for the requested package:")
        lines.extend(f"  {rel}  [{problem}]" for rel, problem in collisions)
    lines.append("This tool never deletes files. Move or delete the listed paths and run "
                 "the command again, or generate the package into an empty directory.")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser(
        description="Scaffold a ROS 2 package with best-practice structure")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("name", help="Package name (snake_case)")
    parser.add_argument("--type",
                        choices=list(_KINDS),
                        default="cpp", help="Package type")
    parser.add_argument("--dest", default=".", help="Destination directory")
    parser.add_argument("--component", action="store_true", default=False,
                        help="Register as a composable node component (C++ only)")
    parser.add_argument("--lifecycle", action="store_true", default=False,
                        help="Use LifecycleNode pattern (Python: rclpy LifecycleNode; "
                             "C++: already lifecycle by default)")
    parser.add_argument("--maintainer-name", default="TODO",
                        help="Maintainer name for package.xml (default: TODO)")
    parser.add_argument("--maintainer-email", default="todo@todo.com",
                        help="Maintainer email for package.xml (default: todo@todo.com)")
    parser.add_argument("--robots", type=int, default=0, metavar="N",
                        help="Generate multi-robot fleet launch for N robots")
    parser.add_argument("--sros2", action="store_true", default=False,
                        help="Generate SROS2 enclaves and policy files (cpp and python only)")
    parser.add_argument("--force", action="store_true", default=False,
                        help="Overwrite the files this package type writes in an existing "
                             "package directory; stops without writing if files from other "
                             "options would remain (it never deletes files)")
    args = parser.parse_args(argv)

    # Reject flag combinations that would otherwise be silently ignored
    problem = _option_problem(args.type, args.component, args.lifecycle, args.robots, args.sros2)
    if problem:
        parser.error(problem)
    options = dict(component=args.component, lifecycle=args.lifecycle,
                   robots=args.robots, sros2=args.sros2)

    errors, notes = _name_findings(args.name, args.type, **options)
    for error in errors:
        print(f"Error: Package name '{args.name}' is invalid: {error}.", file=sys.stderr)
    for note in notes:
        print(f"Note: {note}.", file=sys.stderr)
    if errors:
        sys.exit(1)

    # Lightweight email check: just reject whitespace and characters that
    # would still be problematic inside an XML attribute. We intentionally
    # allow internal addresses without a TLD (e.g. `dev@localhost`) and
    # leave full RFC 5322 validation out of scope.
    if not re.fullmatch(r'[^\s<>"\']+@[^\s<>"\']+', args.maintainer_email):
        print(f"Error: Maintainer email '{args.maintainer_email}' appears "
              f"invalid (must contain '@' and no whitespace or quote chars).",
              file=sys.stderr)
        sys.exit(1)

    dest = Path(args.dest)
    try:
        _validate_maintainer_name(args.maintainer_name)
        _package_path(args.name, dest)
    except ValueError as exc:
        parser.error(str(exc))
    if not dest.exists():
        dest.mkdir(parents=True)

    # Overwrite protection
    pkg_dir = dest / args.name
    if pkg_dir.exists() and not args.force:
        print(f"Warning: Package directory '{pkg_dir}' already exists. "
              f"Use --force to overwrite.", file=sys.stderr)
        sys.exit(1)
    if pkg_dir.exists():
        refusal = _force_refusal(args.name, pkg_dir, _Combo(args.type, args.component, args.lifecycle,
                                                            args.robots, args.sros2),
                                 args.maintainer_name, args.maintainer_email)
        if refusal:
            print(refusal, file=sys.stderr)
            sys.exit(1)

    _generate(args.name, dest, args.type, maintainer_name=args.maintainer_name,
              maintainer_email=args.maintainer_email, **options)


if __name__ == "__main__":
    main()
