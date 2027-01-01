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
import errno
import importlib.util
import itertools
import keyword
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Sequence, Set, Tuple
from xml.sax.saxutils import escape as _xml_escape, quoteattr as _xml_quoteattr
import xml.etree.ElementTree as ET

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

__version__ = "0.3.0"

_KINDS = ("cpp", "python", "interfaces", "hardware_interface")


def _is_link(path: str) -> bool:
    """A symbolic link or a Windows junction, which is_symlink() does not report."""
    info = os.lstat(path)
    return (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_reparse_tag", 0) == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", -1))


def _contains_link(directory: str) -> bool:
    try:
        with os.scandir(directory) as entries:
            found = list(entries)
    except (FileNotFoundError, PermissionError):
        return False  # gone, or closed: writing there is refused before anything changes
    for entry in found:
        try:
            if _is_link(entry.path):
                return True
        except (FileNotFoundError, PermissionError):
            continue
        if entry.is_dir(follow_symlinks=False) and _contains_link(entry.path):
            return True
    return False


def _package_path(name: str, dest: Path) -> Path:
    """Preflight an existing package before any generator writes through it."""
    if not re.fullmatch(r'[a-z][a-z0-9_]*', name):
        raise ValueError('Package name must be lowercase snake_case')
    pkg = Path(dest) / name
    if os.path.lexists(pkg) and (_is_link(str(pkg)) or (pkg.is_dir() and _contains_link(str(pkg)))):
        raise ValueError('Refusing to write a package containing a symlink or junction')
    if pkg.exists() and not pkg.is_dir():
        raise ValueError('Package destination is not a directory')
    return pkg


def _validate_maintainer_name(name: str) -> None:
    # This value is also emitted into source comments, not only escaped XML.
    if not name.strip() or any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise ValueError('Maintainer name must be nonempty and contain no control characters')
    if not _encodable(name):
        raise ValueError('Maintainer name must be valid Unicode text')


# EmailType of package_common.xsd, the schema of package.xml; catkin_pkg has the same pattern.
# The ROS build tools cannot read a package.xml with another address, such as dev@localhost.
_MAINTAINER_EMAIL = re.compile(r'[-a-zA-Z0-9_%+]+(\.[-a-zA-Z0-9_%+]+)*'
                               r'@[-a-zA-Z0-9%]+(\.[-a-zA-Z0-9%]+)*\.[a-zA-Z]{2,}')


def _validate_maintainer_email(email: str) -> None:
    if not _MAINTAINER_EMAIL.fullmatch(email):
        raise ValueError(f"Maintainer email {email!a} is not valid in a package.xml: use name@domain.tld "
                         "with ASCII letters, digits and - _ % + . only")


def _encodable(text: str) -> bool:
    """False for the bytes of a command line that do not decode: no UTF-8 file can hold them."""
    try:
        text.encode('utf-8')
    except UnicodeEncodeError:
        return False
    return True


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

    def add_file(self, path: Path, text: str, replace: bool = False) -> None:
        rel = Path(path).relative_to(self.root).as_posix()
        if (rel in self.files) is not replace:
            raise RuntimeError(f"generator error: '{rel}' is written "
                               + ("before it exists" if replace else "twice"))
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


def _file_bytes(text: str) -> bytes:
    """UTF-8 with the line ends of this system."""
    return text.replace("\n", os.linesep).encode("utf-8")


_Identity = Tuple[int, int]


def _write(path: Path, text: str) -> Optional[_Identity]:
    """Write a new file, and say which one it is; it never opens a file that exists."""
    if _SINK is not None:
        _SINK.add_file(path, text)
        return None
    with path.open('xb') as stream:
        stream.write(_file_bytes(text))
        info = os.fstat(stream.fileno())
    return info.st_dev, info.st_ino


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


# Apache-2.0 copyright/license headers for generated files.
# Python reads "coding: x" in a comment on line 1 or 2 as the encoding of the file
# (PEP 263), so the name of the maintainer must not be on these lines. Line 2 stays
# empty: ament_copyright skips every comment line that contains "coding:" directly
# below line 1, and would not find the copyright notice.
_APACHE2_PY = """# -*- coding: utf-8 -*-

# Copyright 2024 {maintainer}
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


# The end of a generated constructor, after the "try:" that follows super().__init__().
_PYTHON_FAILED_CONSTRUCTOR = """        except BaseException:
            # main() never gets a node whose constructor failed, so it is destroyed here.
            try:
                self.destroy_node()
            except Exception:
                traceback.print_exc()  # the first error is the one to raise
            raise"""


def _python_main(class_name: str) -> str:
    return f"""def main(args=None):
    stop_requested = []

    def request_stop(signum, frame):
        stop_requested.append(signum)  # record only; no cleanup, no exception

    owns_context = not rclpy.ok()  # else the caller started rclpy and also ends it
    initialized = False
    previous = {{}}
    node = None
    executor = None
    try:
        # rclpy.init() can wait for the middleware. Until it returns, the default handlers
        # stay: they end the process, while request_stop() would only record the signal.
        if SignalHandlerOptions is None:
            rclpy.init(args=args)
        else:
            rclpy.init(args=args, signal_handler_options=SignalHandlerOptions.NO)
        initialized = True
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, request_stop)
        node = {class_name}Node()
        executor = SingleThreadedExecutor()
        executor.add_node(node)
        while rclpy.ok() and not stop_requested:
            executor.spin_once(timeout_sec=0.1)
    except KeyboardInterrupt:  # Ctrl+C before request_stop() was installed
        initialized = owns_context
    except ExternalShutdownException:
        pass
    finally:
        # In this order, and every step also when an earlier one raises.
        try:
            if executor is not None and node is not None:
                executor.remove_node(node)
        finally:
            try:
                if executor is not None:
                    executor.shutdown()
            finally:
                try:
                    if node is not None:
                        node.destroy_node()
                finally:
                    try:
                        if initialized:
                            rclpy.try_shutdown()
                    finally:
                        for sig, handler in previous.items():
                            signal.signal(sig, handler)
"""


def _copyright_py(maintainer: str = "TODO") -> str:
    _validate_maintainer_name(maintainer)
    return _APACHE2_PY.format(maintainer=maintainer)


def _copyright_cpp(maintainer: str = "TODO") -> str:
    _validate_maintainer_name(maintainer)
    header = _APACHE2_CPP.format(maintainer=maintainer)
    # The copyright test of newer ament_copyright skips such a first line in C++ too.
    skipped = any(word in header.split("\n", 1)[0] for word in ("coding:", "coding="))
    return "//\n" + header if skipped else header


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
    """README.md of a package with a node, a launch file and parameters."""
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

    # The base class is written with its namespace: in a package named lifecycle the class
    # itself is LifecycleNode, and a callback that names only that would call itself.
    _write(pkg / "src" / f"{name}_node.cpp", cpp_header + f"""
#include "{name}/{name}_node.hpp"
{component_include}
namespace {name}
{{

{class_name}Node::{class_name}Node(const rclcpp::NodeOptions & options)
: rclcpp_lifecycle::LifecycleNode("{name}", options)
{{
  declare_parameter("publish_rate", 50.0);
  RCLCPP_INFO(get_logger(), "Node created");
}}

{class_name}Node::CallbackReturn
{class_name}Node::on_configure(const rclcpp_lifecycle::State & state)
{{
  RCLCPP_INFO(get_logger(), "Configuring...");
  return rclcpp_lifecycle::LifecycleNode::on_configure(state);
}}

{class_name}Node::CallbackReturn
{class_name}Node::on_activate(const rclcpp_lifecycle::State & state)
{{
  RCLCPP_INFO(get_logger(), "Activating...");
  return rclcpp_lifecycle::LifecycleNode::on_activate(state);
}}

{class_name}Node::CallbackReturn
{class_name}Node::on_deactivate(const rclcpp_lifecycle::State & state)
{{
  RCLCPP_INFO(get_logger(), "Deactivating...");
  return rclcpp_lifecycle::LifecycleNode::on_deactivate(state);
}}

{class_name}Node::CallbackReturn
{class_name}Node::on_cleanup(const rclcpp_lifecycle::State & state)
{{
  RCLCPP_INFO(get_logger(), "Cleaning up...");
  return rclcpp_lifecycle::LifecycleNode::on_cleanup(state);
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
                       extra_test=["ament_cmake_gtest", "std_msgs"])
    _say(f"Created C++ package: {pkg}")


def _generate_python_lifecycle_node(name: str, class_name: str,
                                    maintainer_name: str = "TODO") -> str:
    """Generate a Python LifecycleNode with proper callback hooks."""
    py_header = _copyright_py(maintainer_name)
    return py_header + f"""
import math
import signal
import traceback

import rclpy
from rclpy.executors import ExternalShutdownException, SingleThreadedExecutor
from rclpy.lifecycle import LifecycleNode, LifecycleState, TransitionCallbackReturn
{_PYTHON_SIGNAL_IMPORT}


class {class_name}Node(LifecycleNode):

    def __init__(self, **kwargs):
        super().__init__('{name}', **kwargs)
        try:
            self.timer = None
            self._timer_period = None
            # Declare once: cleanup/reconfigure must not redeclare the parameter.
            self.declare_parameter('publish_rate', 50.0)
            self.get_logger().info('Node created (unconfigured)')
{_PYTHON_FAILED_CONSTRUCTOR}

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


# The file names of lint tests, the same as LINT_TESTS of skill_workspace_hook.py, which
# looks for the other tests of a package. The generator writes some of these itself.
_LINT_TEST_FILES = frozenset({"test_copyright.py", "test_flake8.py", "test_pep257.py",
                              "test_xmllint.py", "test_mypy.py"})


def _node_test_name(name: str) -> str:
    """The test file of the node, also for a package named like a lint test."""
    own = f"test_{name}.py"
    return f"test_{name}_node.py" if own in _LINT_TEST_FILES else own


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
import traceback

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
            self.get_logger().info('Node started')
{_PYTHON_FAILED_CONSTRUCTOR}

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

    # colcon test runs pytest only for a package that declares it here.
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
    extras_require={{'test': ['pytest']}},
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

    # The tests import the node inside the functions: the place of its import among
    # those at the top would depend on the package name, and ament_flake8 checks it.
    if lifecycle:
        _write(pkg / "test" / _node_test_name(name), py_header + f"""
import pytest
import rclpy


@pytest.fixture(scope='module', autouse=True)
def init_rclpy():
    rclpy.init()
    yield
    rclpy.shutdown()


def test_node_creation():
    from {name}.{name}_node import {class_name}Node
    node = {class_name}Node()
    assert node.get_name() == '{name}'
    node.destroy_node()


def test_lifecycle_configure():
    from rclpy.lifecycle import TransitionCallbackReturn
    from {name}.{name}_node import {class_name}Node
    node = {class_name}Node()
    ret = node.trigger_configure()
    assert ret == TransitionCallbackReturn.SUCCESS
    node.destroy_node()


def test_lifecycle_activate():
    from rclpy.lifecycle import TransitionCallbackReturn
    from {name}.{name}_node import {class_name}Node
    node = {class_name}Node()
    node.trigger_configure()
    ret = node.trigger_activate()
    assert ret == TransitionCallbackReturn.SUCCESS
    node.destroy_node()
""")
    else:
        _write(pkg / "test" / _node_test_name(name), py_header + f"""
import pytest
import rclpy


@pytest.fixture(scope='module', autouse=True)
def init_rclpy():
    rclpy.init()
    yield
    rclpy.shutdown()


def test_node_creation():
    from {name}.{name}_node import {class_name}Node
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


def _generate_interfaces_readme(name: str) -> str:
    """README.md of a package with message and service definitions only."""
    return f"""# {name}

TODO: Package description

## Interfaces

- `msg/Status.msg`: a status message with a header
- `srv/SetMode.srv`: a service that sets a mode

List every file that you add in `rosidl_generate_interfaces()` in `CMakeLists.txt`.

## Usage

Run from the root of the workspace:

```bash
colcon build --packages-select {name}
source install/setup.bash
ros2 interface show {name}/msg/Status
ros2 interface show {name}/srv/SetMode
```

A C++ package that uses them needs `<depend>{name}</depend>` in its `package.xml` and, in its
`CMakeLists.txt`:

```cmake
find_package({name} REQUIRED)
target_link_libraries(my_target {name}::{name}__rosidl_typesupport_cpp)
```
"""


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
    _write(pkg / "README.md", _generate_interfaces_readme(name))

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
#else
  // Exported memory that the controllers write into. on_init() sizes it once,
  // because the framework keeps the addresses of its elements.
  std::vector<double> command_interface_values_;
  // Humble also calls write() while INACTIVE; commands count only while ACTIVE.
  bool active_{false};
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
#else
  // A failed read() or write() leads here without on_deactivate().
  active_ = false;
#endif"""

HW_ACTIVATE_MODERN = """#ifdef HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES
  // Activation is not the real-time path, so waiting for a handle is allowed.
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
#else
  std::copy(hw_commands_.begin(), hw_commands_.end(), command_interface_values_.begin());
  active_ = true;  // keep this last: a failed activation must not open write()
#endif"""

HW_DEACTIVATE_MODERN = """#ifdef HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES
  for (size_t i = 0; i < hw_commands_.size(); i++) {
    if (position_commands_[i] && !set_command(position_commands_[i], hw_commands_[i], true)) {
      return hardware_interface::CallbackReturn::ERROR;
    }
  }
#else
  active_ = false;
  std::copy(hw_commands_.begin(), hw_commands_.end(), command_interface_values_.begin());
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
#else
  if (!active_) {
    return hardware_interface::return_type::OK;
  }
  for (size_t i = 0; i < hw_commands_.size(); i++) {
    if (std::isfinite(command_interface_values_[i])) {  // else keep the last valid command
      hw_commands_[i] = command_interface_values_[i];
    }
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
  set(HARDWARE_INTERFACE_HAS_PARAMS_API TRUE)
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
# The installed header depends on these macros. PUBLIC exports them with the target: a package
# that includes the header without them would see a class with another layout.
foreach(api_macro HARDWARE_INTERFACE_HAS_PARAMS_API HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES)
  if(${{api_macro}})
    target_compile_definitions(${{PROJECT_NAME}} PUBLIC ${{api_macro}})
  endif()
endforeach()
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
  // Device-side buffers of this simulated interface. hw_commands_ holds the last
  // valid target of each joint, never a value that a controller only wrote.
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
#include <stdexcept>
#include <string>

#include <hardware_interface/lexical_casts.hpp>
#include <hardware_interface/types/hardware_interface_type_values.hpp>
#include <pluginlib/class_list_macros.hpp>
#include <rclcpp/rclcpp.hpp>

namespace {name}
{{

namespace
{{
// The initial_value of the position state interface in the URDF, or 0.0.
double initial_position(const hardware_interface::ComponentInfo & joint)
{{
  for (const auto & interface : joint.state_interfaces) {{
    if (interface.name != hardware_interface::HW_IF_POSITION || interface.initial_value.empty()) {{
      continue;
    }}
    try {{
      const double value = hardware_interface::stod(interface.initial_value);
      if (std::isfinite(value)) {{
        return value;
      }}
    }} catch (const std::invalid_argument &) {{
      // not a number: reported below
    }}
    RCLCPP_WARN(
      rclcpp::get_logger("{name}"),
      "initial_value '%s' of joint '%s' is not a finite number",
      interface.initial_value.c_str(), joint.name.c_str());
  }}
  return 0.0;
}}
}}  // namespace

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
#ifndef HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES
  command_interface_values_.resize(info_.joints.size(), 0.0);
#endif

  RCLCPP_INFO(
    rclcpp::get_logger("{name}"), "Initialized with %zu joints",
    info_.joints.size());
  return hardware_interface::CallbackReturn::SUCCESS;
}}

hardware_interface::CallbackReturn {class_name}Hardware::on_configure(
  const rclcpp_lifecycle::State & /*previous_state*/)
{{
  RCLCPP_INFO(rclcpp::get_logger("{name}"), "Configuring...");
  // Reset state and command values. Real hardware reports its measured position instead.
  for (size_t i = 0; i < info_.joints.size(); i++) {{
    hw_positions_[i] = initial_position(info_.joints[i]);
    hw_velocities_[i] = 0.0;
    hw_commands_[i] = hw_positions_[i];
  }}
{HW_CONFIGURE_MODERN}
  return hardware_interface::CallbackReturn::SUCCESS;
}}

hardware_interface::CallbackReturn {class_name}Hardware::on_activate(
  const rclcpp_lifecycle::State & /*previous_state*/)
{{
  RCLCPP_INFO(rclcpp::get_logger("{name}"), "Activating...");
  // The first target is the measured position: neither zero nor a command from before the
  // activation. Without a measurement there is no target, and the hardware stays INACTIVE.
  for (const double position : hw_positions_) {{
    if (!std::isfinite(position)) {{
      RCLCPP_ERROR(
        rclcpp::get_logger("{name}"),
        "A joint has no finite position yet");
      return hardware_interface::CallbackReturn::FAILURE;
    }}
  }}
  std::copy(hw_positions_.begin(), hw_positions_.end(), hw_commands_.begin());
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
      info_.joints[i].name, hardware_interface::HW_IF_POSITION,
      &command_interface_values_[i]);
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

This package has no launch file. Start the controller manager from the launch file of your robot,
with that URDF and `config/controllers.yaml`. Then load the controllers:
```bash
ros2 control load_controller joint_state_broadcaster --set-state active
```

A package that includes the header of this one has to link the CMake target `{name}::{name}`. The
target has the macros that the header needs for the installed ros2_control. Without them the class
has another size than in the library, and the program can crash.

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
- `on_configure()` sets the simulated position to the `initial_value` of the position state
  interface in the URDF, or to 0.0.
- A non-finite command (the NaN a command interface holds before any
  controller writes it, or an invalid value) is not a target: the last valid
  command is kept. A command that is written while the hardware is not ACTIVE is ignored.
- On activation the command is set to the measured position. Without a finite
  position the activation fails and the hardware stays INACTIVE.
- This is a simulation template. It makes no real-time guarantee and provides
  no driver stop, watchdog, or limit enforcement.

## A package from an older generator

A new version of the generator does not change an existing package. In a hardware package whose
`CMakeLists.txt` calls `add_definitions()` (`create_package.py` 0.2.0 or older):

- `CMakeLists.txt`: replace the two `add_definitions()` calls by
  `target_compile_definitions(${{PROJECT_NAME}} PUBLIC ...)` after `add_library()`, as in this
  package, and build the packages that use the header again.
- Humble: there `export_command_interfaces()` exports `hw_commands_` itself, so NaN and commands
  from before the activation become positions. Export a second vector instead, and take over the
  `#else` parts of `on_configure()`, `on_activate()`, `on_deactivate()` and `write()` and the
  members `command_interface_values_` and `active_` from this package.
- `on_configure()`: take over `initial_position()`, which reads the `initial_value` of the URDF.

`create_package.py --force` writes all generated files again. Commit your changes first, because it
replaces them.
""")

    _write_package_xml(
        pkg, name, "ament_cmake",
        ["hardware_interface", "pluginlib", "rclcpp", "rclcpp_lifecycle"],
        maintainer_name=maintainer_name,
        maintainer_email=maintainer_email,
        extra_test=["ament_cmake_gtest"])
    _say(f"Created hardware_interface package: {pkg}")


def _robot_node(name: str, i: int) -> str:
    """Node name of robot i in the fleet launch file and in the SROS2 policy."""
    return f"{name}_robot_{i}"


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
        name='{_robot_node(name, i)}',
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
        (_enclave_path(name, f"robot_{i}"), f"/robot_{i}", _robot_node(name, i),
         f"`{_robot_node(name, i)}` (namespace `/robot_{i}`) in `fleet.launch.py`")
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


def _excuse_long_lines(text: str) -> str:
    """*text* with a noqa on each line of code that a long package name brings over the 99 columns of ament_flake8.

    The package runs that linter on itself. The import and the entry point that hold the name cannot be shorter.
    """
    return ''.join(
        line if len(line) <= 100 or line.startswith('#') else line[:-1] + '  # noqa: E501\n'
        for line in text.splitlines(keepends=True))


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
            sink.add_file(config_path, _read(config_path).replace(_yaml_key(name) + ':', '/**:', 1),
                          replace=True)
            _say(f"  + fleet launch for {robots} robots: {fleet_path}")
        if sros2:
            _generate_sros2_enclave(name, root, maintainer_name=maintainer_name,
                                    robots=robots if fleet else 0,
                                    component=component and kind == "cpp",
                                    launch_files=launch_files)
            _say(f"  + SROS2 security enclave: {pkg / 'security'}")
        for rel, text in list(sink.files.items()):
            if rel.endswith('.py'):
                sink.add_file(pkg / rel, _excuse_long_lines(text), replace=True)
    return sink


def _render(name: str, kind: str, **options) -> Dict[str, str]:
    """Rendered files of one package, {relative path: text}."""
    return dict(_render_tree(name, kind, **options).files)


# --- Writing a package ---------------------------------------------------------
# A new package is completed in a hidden directory next to its place and renamed
# once. In an existing package every new file is prepared and every file that
# changes is copied and read back before the first change; then each file is moved
# into the backup, and the new one takes its place. Where a file cannot be moved (its
# own mount, a read-only directory), it is overwritten in place, which the copy makes
# safe, but never when the file has another hard link: that would change too. Any
# failure or Ctrl+C puts the old files back.
#
# Another program, such as an editor, can save a file at any time; the lock is only
# for runs of this tool. So a file is checked after it was moved, where a new save
# no longer reaches it, and only what this run wrote is undone. What remains is the
# moment between the last look at a file and the next operation on it.

# One fixed name in the package, so that a second run stops at the directory of an
# active or killed one. Discovery by colcon skips names that start with a dot.
_BACKUP = ".create_package-backup"
# What flock() says on a file system without locks. Another run gets the same answer there.
_NO_LOCKS = frozenset(getattr(errno, name, errno.EINVAL) for name in (
    "EBADF", "EINVAL", "ENOLCK", "ENOSYS", "ENOTSUP", "EOPNOTSUPP"))
_CHANGED = "the file changed during this run"
_NOT_REPLACEABLE = frozenset({errno.EACCES, errno.EPERM, errno.EROFS, errno.EXDEV, errno.EBUSY})
# A directory made with mode 0700 gets a private access list on newer Windows
# Pythons, and the files renamed out of it would keep it.
_PRIVATE_DIR = 0o700 if os.name == "posix" else 0o777


class _WriteFailure(OSError):
    """A failed write; the text says what the package looks like now."""


class _NotWritten(OSError):
    """A file of someone else, or in a state that is not ours to change: it is in its place as it was found."""


def _sync(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ENOTSUP):  # a file system without fsync
            raise


def _copy_file(source: Path, target: Path) -> None:
    """A complete copy with its mode and times, read back from the new file."""
    data = source.read_bytes()
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("xb") as stream:
        stream.write(data)
        stream.flush()
        _sync(stream.fileno())
    shutil.copystat(source, target)
    if target.read_bytes() != data:
        raise OSError(errno.EIO, "the copy differs from the file", str(source))


def _overwrite(target: Path, data: bytes, held: Path, old: Optional[bytes] = None) -> None:
    """Write in place, which keeps the file's identity. Only for a file with a checked copy.

    `held` is the link that this run may have made. With any other one, or with
    another content than `old`, the file is not touched.
    """
    fd = os.open(target, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "r+b") as stream:
        info = os.fstat(stream.fileno())
        own = held.exists() and target.samefile(held)
        if info.st_nlink > 1 + own:
            raise _NotWritten(errno.EMLINK, "the file has another hard link and can only be overwritten in place, "
                              "which would change that one too", str(target))
        if old is not None:
            if stream.read() != old:
                raise _NotWritten(errno.EBUSY, _CHANGED, str(target))
            stream.seek(0)
        stream.write(data)
        stream.flush()
        os.ftruncate(stream.fileno(), len(data))
        _sync(stream.fileno())


def _take_metadata(source: Path, target: Path) -> None:
    """Owner, mode and extended attributes (which hold ACLs) of source; the time stays new."""
    old, new = source.stat(), target.stat()
    if hasattr(os, "chown") and (old.st_uid, old.st_gid) != (new.st_uid, new.st_gid):
        try:
            os.chown(target, old.st_uid, old.st_gid)
        except OSError as exc:
            raise PermissionError(errno.EPERM, "cannot keep the owner", str(source)) from exc
    shutil.copystat(source, target)
    os.utime(target)


def _reason(exc: BaseException) -> str:
    if not isinstance(exc, OSError):
        return "interrupted" if isinstance(exc, KeyboardInterrupt) else str(exc)
    text = exc.strerror or str(exc)
    return f"{text}: '{exc.filename}'" if exc.filename else text


def _write_failure(exc: BaseException, message: str) -> BaseException:
    """The exception to raise after the cleanup, with the state of the package in its text."""
    if isinstance(exc, KeyboardInterrupt):
        return KeyboardInterrupt(message)
    if not isinstance(exc, OSError):
        print(f"Error: {message}", file=sys.stderr)
        return exc
    return _WriteFailure(message)


def _settle(done: Callable[[], bool], step: Callable[[], None]) -> bool:
    """Repeat a cleanup step until its check passes. A second Ctrl+C must not stop a restore."""
    for _ in range(4):
        try:
            if done():
                return True
            step()
        except BaseException:
            continue
    return False


def _remove_tree(directory: Path) -> bool:
    """Remove a directory that this run made for its own files."""
    return _settle(lambda: not os.path.lexists(directory), lambda: shutil.rmtree(directory))


def _is_ours(path: Path, data: bytes, identity: Optional[_Identity]) -> bool:
    """Whether a new file is the one that this run wrote; without an identity, it may be incomplete."""
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode):
        return False
    content = path.read_bytes()
    return data.startswith(content) if identity is None else (
        content == data and (info.st_dev, info.st_ino) == identity)


def _remove_made(made: Sequence[Path], written: Dict[Path, Tuple[bytes, Optional[_Identity]]]) -> List[str]:
    """Remove the new files and empty directories of this run; returns what is left.

    A directory that holds anything stays and is not named: what is ours in it
    is named itself, and the rest belongs to someone else. So does a file that
    was changed or replaced since this run wrote it.
    """
    def is_gone(path: Path) -> bool:
        return not os.path.lexists(path) or (not _is_ours(path, *written[path]) if path in written
                                             else path.is_dir() and any(path.iterdir()))

    return [str(path) for path in reversed(made)
            if not _settle(lambda: is_gone(path), lambda: path.unlink() if path in written else path.rmdir())]


def _make_directory(path: Path, made: List[Path]) -> None:
    made.append(path)
    try:
        path.mkdir()
    except FileExistsError:  # another process was faster, so it is not ours to remove
        made.pop()
        if not path.is_dir():
            raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(path)) from None


def _materialize(sink: _Sink, pkg: Path) -> None:
    _mkdir(pkg)
    for rel in sorted(sink.dirs):
        _mkdir(pkg / rel)
    for rel, text in sink.files.items():
        _write(pkg / rel, text)


def _write_new_package(sink: _Sink, pkg: Path) -> None:
    """All of the package or nothing: it appears with one rename."""
    made: List[Path] = []
    staging = pkg.parent / f".create_package-{uuid.uuid4().hex[:8]}"
    staged = staging / pkg.name
    complete = False
    try:
        missing = [pkg.parent, *pkg.parent.parents]
        for directory in reversed(missing[:next((i for i, d in enumerate(missing) if d.is_dir()), None)]):
            _make_directory(directory, made)
        staging.mkdir(mode=_PRIVATE_DIR)
        _materialize(sink, staged)
        complete = True
        if os.path.lexists(pkg):
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(pkg))
        try:
            os.rename(staged, pkg)
        except OSError:
            if os.path.lexists(pkg):  # another run was faster
                raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(pkg)) from None
            raise
    except BaseException as exc:
        placed = complete and not os.path.lexists(staged)
        left = [] if _remove_tree(staging) else [str(staging)]
        if not placed:
            left += _remove_made(made, {})
        state = "The package is complete." if placed else "No package was written."
        if left:
            state += f" Delete what could not be removed: {', '.join(left)}"
        raise _write_failure(exc, f"cannot write the package '{pkg}': {_reason(exc)}. {state}") from exc
    if not _remove_tree(staging):
        print(f"Note: '{staging}' could not be removed; delete it.", file=sys.stderr)


# The files that change with their content from before, new files, new directories.
_Plan = Tuple[Dict[str, bytes], List[str], List[str]]


def _plan_update(sink: _Sink, pkg: Path) -> _Plan:
    """What an update changes; refuses what cannot be written.

    Nothing is written here, so a read-only file stops the run before any change.
    So does another hard link of a file that cannot be replaced by a rename.
    """
    closed = None if os.access(pkg, os.W_OK | os.X_OK) else pkg  # no place for the files to rename
    changed: Dict[str, bytes] = {}
    new_files, problems = [], []
    new_dirs = [rel for rel in sorted(sink.dirs) if not os.path.lexists(pkg / rel)]
    for rel, text in sink.files.items():
        target = pkg / rel
        try:
            info = os.lstat(target)
            mode = info.st_mode
            in_place = closed or (None if os.access(target.parent, os.W_OK | os.X_OK) else target.parent)
            if not stat.S_ISREG(mode):
                problems.append((rel, "not a regular file"))
                continue
            content = target.read_bytes()
            if content == _file_bytes(text):
                continue
            if not mode & 0o222 or not os.access(target, os.W_OK):  # for root as well
                problems.append((rel, "read-only"))
            elif in_place and info.st_nlink > 1:
                problems.append((rel, f"has another hard link, which would change too in the read-only "
                                      f"directory '{in_place}'"))
            else:
                changed[rel] = content
        except FileNotFoundError:
            new_files.append(rel)
        except OSError as exc:  # what cannot be read cannot be backed up
            problems.append((rel, exc.strerror or str(exc)))
    for rel in new_dirs + new_files:
        parent = (pkg / rel).parent
        if parent.is_dir() and not os.access(parent, os.W_OK | os.X_OK):
            problems.append((rel, f"cannot be created in the read-only directory '{parent}'"))
    if problems:
        raise _WriteFailure("\n".join([
            f"cannot write the package '{pkg}'. Nothing was written.",
            *(f"  {rel}  [{problem}]" for rel, problem in problems)]))
    return changed, new_files, new_dirs


def _unfinished_run(backup: Path) -> _WriteFailure:
    return _WriteFailure(
        f"'{backup}' exists, so another run is writing this package or an earlier one was stopped. "
        "Nothing was written. If no other run is active, its directory 'before' has the earlier "
        "content of the files that the stopped run was changing, and 'held' the replaced files "
        "themselves: copy back what you need, delete "
        f"'{backup}', and run the command again.")


def _outer_backup(pkg: Path) -> Path:
    """The backup of a package that is read-only itself, with one name for each way to write its path."""
    info = pkg.stat()
    return Path(tempfile.gettempdir()) / f"create_package-backup-{info.st_dev:x}-{info.st_ino:x}"


def _refuse_unfinished(pkg: Path) -> None:
    places = [pkg / _BACKUP]
    with contextlib.suppress(OSError):  # no temporary directory is usable, which is no problem yet
        places.append(_outer_backup(pkg))
    for backup in places:
        if os.path.lexists(backup):
            raise _unfinished_run(backup)


def _lock(pkg: Path) -> Optional[int]:
    """Keep other runs out of the package until the descriptor is closed; None where no lock exists.

    The lock is on the directory itself. So it needs no permission to write, is
    the same one for every path and user, and ends with the process.
    """
    if fcntl is None:
        return None
    fd = os.open(pkg, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise _WriteFailure(f"another run is writing this package: '{pkg}'. Nothing was written. Run the "
                            "command again when it has ended.") from None
    except BaseException as exc:
        os.close(fd)
        if isinstance(exc, OSError) and exc.errno in _NO_LOCKS:
            return None
        raise
    return fd


def _open_backup(pkg: Path) -> Tuple[Path, Optional[int]]:
    """(new backup directory, lock to close after its removal)."""
    lock = _lock(pkg)
    backup = pkg / _BACKUP
    try:
        _refuse_unfinished(pkg)  # again: a run that was active until now may have been killed
        try:
            backup.mkdir(mode=_PRIVATE_DIR)
            return backup, lock
        except OSError as exc:
            if exc.errno not in _NOT_REPLACEABLE:
                raise
        # The files can be writable in a directory that is not. Another run could then have its backup elsewhere.
        if lock is None:
            raise _WriteFailure(f"cannot write the package '{pkg}'. Nothing was written. The directory is read-only, "
                                "and it cannot be locked against another run here: make it writable.")
        backup = _outer_backup(pkg)
        backup.mkdir(mode=_PRIVATE_DIR)
        return backup, lock
    except BaseException as exc:
        if lock is not None:
            os.close(lock)
        if isinstance(exc, FileExistsError):
            raise _unfinished_run(backup) from None
        raise


def _place(source: Path, target: Path) -> None:
    """Give a file a name that is free, and never replace a file that appears there."""
    try:
        if source.is_symlink():
            raise OSError(errno.EPERM, "a hard link may lead to the file behind it", str(source))
        os.link(source, target)
    except FileExistsError:
        raise
    except OSError:  # no hard links here
        if os.path.lexists(target):
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(target)) from None
        os.rename(source, target)


def _replace_file(pkg: Path, backup: Path, rel: str) -> None:
    """Give a file its new content: by two renames, or in place where they are not possible.

    The old file is checked once it is in the backup: what was saved until then is in it.
    """
    target, new, held = pkg / rel, backup / "new" / rel, backup / "held" / rel
    old = (backup / "before" / rel).read_bytes()
    if backup.parent == pkg:
        try:
            _take_metadata(target, new)
            held.parent.mkdir(parents=True, exist_ok=True)
            os.rename(target, held)  # the old file itself, with its owner and other names
            if held.is_symlink() or held.read_bytes() != old:
                _place(held, target)
                raise _NotWritten(errno.EBUSY, _CHANGED, str(target))
            _place(new, target)
            return
        except _NotWritten:
            raise
        except OSError as exc:
            if exc.errno not in _NOT_REPLACEABLE:
                raise
    if held.exists():
        _place(held, target)
    _overwrite(target, new.read_bytes(), held, old)


# Files whose writing has begun and not ended: the content that _overwrite() starts from, and the one it writes.
_Unfinished = Dict[str, Tuple[bytes, bytes]]


def _is_written(content: bytes, data: bytes, unfinished: Optional[Tuple[bytes, bytes]]) -> bool:
    """Whether a content comes from this run: the new one, or a part of it over the rest of what was there."""
    if content == data:
        return True
    if unfinished is None:
        return False
    start, goal = unfinished
    done = len(os.path.commonprefix([content, goal]))
    return content[done:] == start[done:]


def _restore_file(pkg: Path, backup: Path, rel: str, data: bytes, unfinished: _Unfinished) -> bool:
    """Undo _replace_file from any point at which it can stop; True when a file that this run did not write is back.

    A content that this run did not write stays.
    """
    target, before, held = pkg / rel, backup / "before" / rel, backup / "held" / rel
    old = before.read_bytes()
    if not os.path.lexists(target):
        if held.exists():
            _place(held, target)
        return True  # without the old file in the backup, someone else has deleted it
    content = target.read_bytes()
    if held.exists() and not target.samefile(held) and content == data:
        try:
            os.replace(held, target)
            return True
        except OSError:
            if held.read_bytes() != old:
                raise
    if content != old and _is_written(content, data, unfinished.get(rel)):
        unfinished[rel] = content, old
        _overwrite(target, old, held)
        shutil.copystat(before, target)
    return False


def _same_content(first: Path, second: Path) -> bool:
    return first.is_file() and first.read_bytes() == second.read_bytes()


def _update_package(sink: _Sink, pkg: Path) -> None:
    """Write over an existing package, or leave every file as it was."""
    _refuse_unfinished(pkg)
    failed = f"cannot write the package '{pkg}'"
    try:
        changed, new_files, new_dirs = _plan_update(sink, pkg)
        if not (changed or new_files or new_dirs):
            return
        backup, lock = _open_backup(pkg)
    except _WriteFailure:
        raise
    except BaseException as exc:
        raise _write_failure(exc, f"{failed}: {_reason(exc)}. Nothing was written.") from exc
    try:
        _change_package(sink, pkg, backup, (changed, new_files, new_dirs), failed)
    finally:
        if lock is not None:
            os.close(lock)


def _change_package(sink: _Sink, pkg: Path, backup: Path, plan: _Plan, failed: str) -> None:
    """The changes of a plan, or their undoing, and the removal of the backup."""
    changed, new_files, new_dirs = plan
    data = {rel: _file_bytes(sink.files[rel]) for rel in (*changed, *new_files)}
    made: List[Path] = []
    written: Dict[Path, Tuple[bytes, Optional[_Identity]]] = {}  # of the new files
    touched: List[str] = []  # the files that may have another content, or no name, because of this run
    unfinished: _Unfinished = {}
    try:
        if _plan_update(sink, pkg) != plan:  # also when another run ended before the backup was ours
            raise OSError(errno.EBUSY, "the package changed during this run", str(pkg))
        for rel in changed:
            _copy_file(pkg / rel, backup / "before" / rel)
            if (backup / "before" / rel).read_bytes() != changed[rel]:
                raise OSError(errno.EBUSY, _CHANGED, str(pkg / rel))
            _mkdir((backup / "new" / rel).parent)
            _write(backup / "new" / rel, sink.files[rel])
        for rel in new_dirs:
            _make_directory(pkg / rel, made)
        for rel in new_files:
            path = pkg / rel
            made.append(path)
            written[path] = data[rel], None
            try:
                written[path] = data[rel], _write(path, sink.files[rel])
            except FileExistsError:  # made by someone else in the meantime
                made.pop()
                del written[path]
                raise
        for rel in changed:
            if not _same_content(pkg / rel, backup / "before" / rel):
                raise OSError(errno.EBUSY, _CHANGED, str(pkg / rel))
            touched.append(rel)
            unfinished[rel] = (backup / "before" / rel).read_bytes(), data[rel]
            try:
                _replace_file(pkg, backup, rel)
            except _NotWritten:
                touched.remove(rel)
                raise
            del unfinished[rel]
        for rel in changed:  # a program that had the old file open can have written into it since
            held = backup / "held" / rel
            if held.exists() and not _same_content(held, backup / "before" / rel):
                raise OSError(errno.EBUSY, _CHANGED, str(pkg / rel))
    except BaseException as exc:
        state = _undo_package(pkg, backup, changed, data, touched, unfinished, made, written)
        raise _write_failure(exc, f"{failed}: {_reason(exc)}. {state}") from exc
    if not _remove_tree(backup):
        print(f"Note: the package is complete, but '{backup}' with the earlier files could not be "
              "removed; delete it.", file=sys.stderr)


def _undo_package(pkg: Path, backup: Path, start: Dict[str, bytes], data: Dict[str, bytes], touched: List[str],
                  unfinished: _Unfinished, made: List[Path],
                  written: Dict[Path, Tuple[bytes, Optional[_Identity]]]) -> str:
    """Undo what this run wrote, and nothing else; returns what the package looks like now.

    *start* is the content that the files had at the start: a copy in the backup can be incomplete.
    """
    returned: Set[str] = set()
    unread: List[str] = []

    def restore(rel: str) -> None:
        if _restore_file(pkg, backup, rel, data[rel], unfinished):
            returned.add(rel)

    def differs(rel: str) -> bool:
        try:
            return (pkg / rel).is_symlink() or not (pkg / rel).is_file() or (pkg / rel).read_bytes() != start[rel]
        except BaseException:  # also a second Ctrl+C: the message is needed now
            unread.append(rel)
            return False

    def has_an_edit(rel: str) -> bool:
        target, held = pkg / rel, backup / "held" / rel
        try:
            old = (backup / "before" / rel).read_bytes()
            return (target.exists() and not _is_written(target.read_bytes(), data[rel], unfinished.get(rel))
                    or held.exists() and held.read_bytes() != old)
        except BaseException:
            return False

    lost = sorted(rel for rel in touched
                  if not _settle(lambda: rel in returned or _same_content(pkg / rel, backup / "before" / rel),
                                 lambda: restore(rel)))
    left = _remove_made(made, written)
    # What someone else has changed, in files that this run did not write or has given back.
    others = sorted({rel for rel in start if rel not in lost and differs(rel)}
                    | {rel for rel in data if rel not in start and os.path.lexists(pkg / rel)
                       and str(pkg / rel) not in left})
    state = f"Changed by another program, and left as it is: {', '.join(others)}. " if others else ""
    if unread:
        state += f"Could not be read again: {', '.join(sorted(unread))}. "
    if lost:
        state += (f"These files could not be put back: {', '.join(lost)}. Their earlier content "
                  f"is in '{backup / 'before'}': copy it back, then delete '{backup}'.")
        edited = [rel for rel in lost if has_an_edit(rel)]
        if edited:
            state += (f" Compare before you copy: another program has saved {', '.join(edited)} during this run.")
            if any((backup / "held" / rel).exists() for rel in edited):
                state += f" '{backup / 'held'}' has the files that were replaced."
    else:
        state += f"Every {'other ' if others or unread else ''}file is as it was before."
        if not _remove_tree(backup):
            left.append(str(backup))
    if left:
        state += f" Delete what could not be removed: {', '.join(left)}"
    return state


def _generate(name: str, dest: Path, kind: str, exists: bool, **options) -> None:
    """Write a rendered package. Callers validate the name and destination.

    They also say whether the package exists: one that appears after they looked
    belongs to another process and is not written over.
    """
    sink = _render_tree(name, kind, dest=Path(dest), **options)
    pkg = Path(dest) / name
    if exists:
        _update_package(sink, pkg)
    else:
        _write_new_package(sink, pkg)
    for message in sink.messages:
        print(message)


def _create(name: str, dest: Path, kind: str, *, maintainer_email: str = "todo@todo.com", **options) -> None:
    """Library entry: reject unusable names and addresses before anything is written."""
    _validate_maintainer_email(maintainer_email)
    errors, notes = _name_findings(
        name, kind, **{k: v for k, v in options.items()
                       if k in ("component", "lifecycle", "robots", "sros2")})
    for note in notes:
        print(f"Note: {note}", file=sys.stderr)
    if errors:
        raise ValueError(f"Package name '{name}' is invalid: " + "; ".join(errors))
    _generate(name, dest, kind, _package_path(name, dest).exists(), maintainer_email=maintainer_email, **options)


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


def _cached(runner: Runner, argv: Sequence[str], timeout: float,
            cwd: Optional[Path] = None) -> Optional[Tuple[int, str]]:
    if runner is not _run:
        return runner(argv, cwd, timeout)
    key = tuple(argv)
    if key not in _PROBE_CACHE:
        _PROBE_CACHE[key] = _run(argv, cwd, timeout)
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


def _cxx_command(environ: Dict[str, str]) -> List[str]:
    """The host C++ compiler as CMake picks it from CXX, or an empty list."""
    command = shlex.split(environ.get("CXX") or "c++")
    compiler = shutil.which(command[0]) if command else None
    return [compiler, *command[1:]] if compiler else []


def _predefined_macros(standard: int, environ: Dict[str, str], runner: Runner) -> Tuple[Set[str], str]:
    """Object-like macros the host C++ compiler predefines in GNU mode.

    CMake builds with extensions on by default (CMAKE_CXX_EXTENSIONS), and GNU
    mode predefines plain names such as `linux`. Empty when no compiler runs.
    """
    command = _cxx_command(environ)
    if not command:
        return set(), ""
    result = _cached(runner, [*command, f"-std=gnu++{max(standard, 17)}",
                              "-dM", "-E", "-x", "c++", os.devnull], _COMPILER_TIMEOUT)
    if result is None or result[0] != 0:
        return set(), command[0]
    return set(re.findall(r'^#define ([A-Za-z_][A-Za-z0-9_]*)(?=\s|$)', result[1], re.M)), command[0]


# System headers of the generated C++ code on every supported distribution
# (Humble, Jazzy, Kilted, Lyrical and Rolling): those that the rosidl sources of a
# message package read, and those that rclcpp.hpp adds. gtest.h adds regex.h,
# sys/stat.h and sys/wait.h to the test file of a C++ or hardware package. The
# names of the ROS C libraries (rcl_*, rmw_*) are not checked.
_MESSAGE_CXX_HEADERS = ("cctype", "cerrno", "clocale", "cstddef", "cstdint", "cstdio", "cstdlib",
                        "cstring", "ctime", "cwchar", "pthread.h", "strings.h")
_NODE_CXX_HEADERS = _MESSAGE_CXX_HEADERS + ("cmath", "csignal", "cwctype", "cxxabi.h", "libintl.h",
                                            "regex.h", "sys/stat.h", "sys/wait.h", "unistd.h")


def _system_name_compiler(name: str, headers: Sequence[str], environ: Dict[str, str], runner: Runner) -> str:
    """The host compiler if it refuses a namespace of this name after the system headers.

    Those headers declare functions and types such as signal(), index() and
    struct stat globally. An empty answer means no clash or no evidence: the
    candidate has to fail where a neutral name passes.
    """
    command = _cxx_command(environ)
    if not command:
        return ""
    source = "".join(f"#if __has_include(<{header}>)\n#include <{header}>\n#endif\n"
                     for header in headers) + "namespace PROBE_NAMESPACE {}\n"
    file_name = "messages.cpp" if headers == _MESSAGE_CXX_HEADERS else "node.cpp"
    try:
        with tempfile.TemporaryDirectory(prefix="create_package_probe_") as tmp:
            _write(Path(tmp) / file_name, source)
            for candidate, compiles in ((name, False), (_CONTROL_NAME, True)):
                # The global names do not depend on the standard; C++14 reads <cmath> fastest.
                result = _cached(runner, [*command, "-std=gnu++14", "-fsyntax-only",
                                          f"-DPROBE_NAMESPACE={candidate}", file_name],
                                 _COMPILER_TIMEOUT, Path(tmp))
                if result is None or (result[0] == 0) is not compiles:
                    return ""
    except OSError:
        return ""
    return command[0]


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


# Modules that no generated file names, but that rclpy, or pytest with its plugins and the
# linters, import in turn. colcon runs the tests from the package directory, so a package
# of that name hides them. For each of these the generated package was seen to fail on
# Humble, Jazzy, Kilted, Lyrical and Rolling; a module that only some of them import is
# not listed.
_IMPORTED_BY_RCLPY = frozenset({
    "builtin_interfaces", "rcl_interfaces", "rosgraph_msgs", "rosidl_parser", "rpyutils"})
_IMPORTED_BY_TESTS = frozenset({
    "ament_index_python", "ament_lint", "ament_xmllint", "colcon_core", "flake8", "iniconfig",
    "lark", "launch_testing", "launch_testing_ros_pytest_entrypoint", "mccabe", "osrf_pycommon",
    "pluggy", "py", "pycodestyle", "pydocstyle", "pyflakes", "snowballstemmer"})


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
    if kind == "python" and name.endswith("_"):
        errors.append("setuptools rejects the distribution name of a Python package that ends with an "
                      "underscore, so it does not build")
    elif robots and kind == "cpp" and "__" not in name and "__" in _robot_node(name, 1):
        errors.append(f"--robots would name a node '{_robot_node(name, 1)}', and ROS does not start a node "
                      "with two underscores in a row in its name")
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
    if cxx_namespace and not errors:
        compiler = _system_name_compiler(name, _NODE_CXX_HEADERS, env, run)
        rejects = f"the C++ compiler {compiler} rejects a namespace '{name}' because the system headers "
        if compiler and (kind != "interfaces"
                         or _system_name_compiler(name, _MESSAGE_CXX_HEADERS, env, run)):
            errors.append(rejects + "that the generated files include declare that name, so the generated "
                          "C++ namespace does not compile")
        elif compiler:
            notes.append(rejects + "of rclcpp or gtest declare that name: whether the message package "
                         "builds depends on the distribution, and a C++ node or test that includes its messages "
                         "does not compile")
    if kind in ("cpp", "hardware_interface") and name.endswith("_") and not errors:
        notes.append("the schema of package.xml has no names that end with an underscore: the package builds, but "
                     "its xmllint test fails")
    if kind == "cpp" and name == "main":
        errors.append("the generated src/main.cpp defines main(), and a namespace of that name "
                      "in the same file does not compile")
    if kind == "interfaces" and name == "main":
        notes.append("'main' becomes the C++ namespace of the messages, so a C++ source file that "
                     "defines main() cannot include them")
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
        elif name in _IMPORTED_BY_RCLPY | _IMPORTED_BY_TESTS:
            user = "rclpy imports" if name in _IMPORTED_BY_RCLPY else "the generated lint tests need"
            errors.append(f"{user} the module '{name}', which would resolve to this package instead")
    stdlib = name in getattr(sys, "stdlib_module_names", ()) and location == "path"
    if stdlib and not errors and kind == "python":
        try:
            error, note = _shadowing_evidence(name, options, run)
        except OSError as exc:
            error, note = None, (f"could not check in a temporary directory whether '{name}' hides the "
                                 f"standard library module for setup.py and pytest ({_reason(exc)})")
        if error:
            errors.append(error)
        if note:
            notes.append(note)
    if stdlib and not errors:
        notes.append(f"'{name}' is also a standard library module: any process with this "
                     "package's install space on PYTHONPATH imports this package instead "
                     "of the standard library module"
                     + (", and its flake8 test fails on Lyrical and Rolling (A005)"
                        if kind == "python" else ""))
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
    if hasattr(sys.stdout, "reconfigure"):  # a path may hold what the terminal cannot show
        sys.stdout.reconfigure(errors="backslashreplace")

    # Reject flag combinations that would otherwise be silently ignored
    problem = _option_problem(args.type, args.component, args.lifecycle, args.robots, args.sros2)
    if problem:
        parser.error(problem)
    if not args.dest:  # an unset shell variable; Path("") would be the current directory
        parser.error("--dest must not be empty (use . for the current directory)")
    options = dict(component=args.component, lifecycle=args.lifecycle,
                   robots=args.robots, sros2=args.sros2)

    errors, notes = _name_findings(args.name, args.type, **options)
    for error in errors:
        print(f"Error: Package name '{args.name}' is invalid: {error}.", file=sys.stderr)
    for note in notes:
        print(f"Note: {note}.", file=sys.stderr)
    if errors:
        sys.exit(1)

    try:
        _validate_maintainer_email(args.maintainer_email)
    except ValueError as exc:
        print(f"Error: {exc}.", file=sys.stderr)
        sys.exit(1)

    dest = Path(args.dest)
    try:
        _validate_maintainer_name(args.maintainer_name)
        pkg_dir = _package_path(args.name, dest)
        exists = pkg_dir.exists()
    except ValueError as exc:
        parser.error(str(exc))
    except OSError as exc:
        print(f"Error: cannot read the destination: {_reason(exc)}", file=sys.stderr)
        sys.exit(1)

    # Overwrite protection
    if exists and not args.force:
        print(f"Warning: Package directory '{pkg_dir}' already exists. "
              f"Use --force to overwrite.", file=sys.stderr)
        sys.exit(1)
    try:
        refusal = _force_refusal(args.name, pkg_dir, _Combo(args.type, args.component, args.lifecycle,
                                                            args.robots, args.sros2),
                                 args.maintainer_name, args.maintainer_email) if exists else None
        if refusal:
            print(refusal, file=sys.stderr)
            sys.exit(1)
        _generate(args.name, dest, args.type, exists, maintainer_name=args.maintainer_name,
                  maintainer_email=args.maintainer_email, **options)
    except (OSError, KeyboardInterrupt) as exc:
        unknown = f"interrupted. If '{pkg_dir / _BACKUP}' exists, it has the earlier files"
        print(f"Error: {str(exc) or unknown}", file=sys.stderr)
        sys.exit(130 if isinstance(exc, KeyboardInterrupt) else 1)


if __name__ == "__main__":
    main()
