"""Tests for create_package.py - package scaffolding utility."""

import os
import subprocess
import sys
import xml.etree.ElementTree as ET

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "scripts", "create_package.py")

# Also import the module directly for coverage tracking
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
from create_package import (
    create_cpp_package, create_python_package, create_interfaces_package,
    _class_name, _copyright_cpp, _copyright_py, _generate_launch_file,
    _generate_readme,
)


def run_script(*args: str, cwd: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, SCRIPT, *args],
        capture_output=True, text=True, cwd=cwd,
    )


class TestCppPackage:
    def test_creates_expected_structure(self, tmp_path):
        result = run_script("my_robot", "--type", "cpp", "--dest", str(tmp_path))
        assert result.returncode == 0
        pkg = tmp_path / "my_robot"
        assert (pkg / "CMakeLists.txt").exists()
        assert (pkg / "package.xml").exists()
        assert (pkg / "include" / "my_robot" / "my_robot_node.hpp").exists()
        assert (pkg / "src" / "my_robot_node.cpp").exists()
        assert (pkg / "src" / "main.cpp").exists()
        assert (pkg / "launch" / "bringup.launch.py").exists()
        assert (pkg / "config" / "params.yaml").exists()
        assert (pkg / "test" / "test_my_robot.cpp").exists()
        assert (pkg / "README.md").exists()

    def test_package_xml_valid(self, tmp_path):
        run_script("my_robot", "--type", "cpp", "--dest", str(tmp_path))
        tree = ET.parse(tmp_path / "my_robot" / "package.xml")
        root = tree.getroot()
        assert root.tag == "package"
        assert root.attrib["format"] == "3"
        assert root.find("name").text == "my_robot"
        assert root.find("buildtool_depend").text == "ament_cmake"
        deps = [d.text for d in root.findall("depend")]
        assert "rclcpp" in deps
        assert "rclcpp_lifecycle" in deps

    def test_cmake_contains_project_name(self, tmp_path):
        run_script("my_robot", "--type", "cpp", "--dest", str(tmp_path))
        cmake = (tmp_path / "my_robot" / "CMakeLists.txt").read_text(encoding="utf-8")
        assert "project(my_robot)" in cmake
        assert "ament_package()" in cmake
        assert "ament_add_gtest" in cmake

    def test_cpp_class_name_camelcase(self, tmp_path):
        run_script("my_cool_robot", "--type", "cpp", "--dest", str(tmp_path))
        hpp_path = (tmp_path / "my_cool_robot" / "include"
                    / "my_cool_robot" / "my_cool_robot_node.hpp")
        hpp = hpp_path.read_text(encoding="utf-8")
        assert "MyCoolRobotNode" in hpp

    def test_component_flag(self, tmp_path):
        run_script("my_robot", "--type", "cpp", "--component", "--dest", str(tmp_path))
        cmake = (tmp_path / "my_robot" / "CMakeLists.txt").read_text(encoding="utf-8")
        assert "rclcpp_components" in cmake
        assert "rclcpp_components_register_node" in cmake
        cpp = (tmp_path / "my_robot" / "src" / "my_robot_node.cpp").read_text(encoding="utf-8")
        assert "RCLCPP_COMPONENTS_REGISTER_NODE" in cpp

    def test_lifecycle_launch_file(self, tmp_path):
        run_script("my_robot", "--type", "cpp", "--dest", str(tmp_path))
        launch = (tmp_path / "my_robot" / "launch" / "bringup.launch.py").read_text(encoding="utf-8")
        assert "LifecycleNode" in launch
        assert "generate_launch_description" in launch
        assert "Copyright" in launch

    def test_lifecycle_launch_imports_alphabetical_per_top_module(self, tmp_path):
        """ament_flake8 (run by colcon test via ament_lint_auto on cpp
        packages) enforces flake8-import-order's I100 rule: imports must be
        alphabetically sorted by module name within each group. A previous
        revision put `from launch.events import matches_action` AFTER
        `from launch.substitutions import PathJoinSubstitution`, which I100
        rejected -> CI Stage 4a failure on Jazzy. Pin the order here so the
        scaffolder cannot reintroduce the violation.
        """
        import ast as _ast
        run_script("my_robot", "--type", "cpp", "--dest", str(tmp_path))
        launch_path = (tmp_path / "my_robot" / "launch" / "bringup.launch.py")
        source = launch_path.read_text(encoding="utf-8")
        tree = _ast.parse(source)
        modules = []
        for node in tree.body:
            if isinstance(node, _ast.ImportFrom):
                modules.append(node.module)
            elif isinstance(node, _ast.Import):
                for alias in node.names:
                    modules.append(alias.name)
        # Group by top-level package and assert each group is sorted.
        from collections import defaultdict
        groups = defaultdict(list)
        order_in_file = list(enumerate(modules))
        # Preserve in-file order within each top-package group
        seen_groups_in_order = []
        for _, m in order_in_file:
            top = m.split(".")[0]
            if top not in seen_groups_in_order:
                seen_groups_in_order.append(top)
            groups[top].append(m)
        for top, mods in groups.items():
            assert mods == sorted(mods), (
                f"Imports in group '{top}' are not alphabetical "
                f"(ament_flake8 I100 will fail in CI): got {mods}"
            )
        # Also assert the top-level groups themselves appear in the file
        # in a stable order: launch -> launch_ros -> lifecycle_msgs.
        # (Group order matters for I100 as well.)
        expected_group_order = ["launch", "launch_ros", "lifecycle_msgs"]
        actual_group_order = [g for g in seen_groups_in_order
                              if g in expected_group_order]
        assert actual_group_order == expected_group_order, (
            f"Top-level import groups out of order (ament_flake8 will "
            f"flag): got {actual_group_order}, want {expected_group_order}"
        )

    def test_lifecycle_launch_uses_matches_action(self, tmp_path):
        """lifecycle_node_matcher must target the specific node, not be truthy-on-anything.

        Regression test for the `lambda info: info` bug: that matcher returned
        the action object (always truthy), causing ChangeState to fire against
        every lifecycle node in the launch — broken in multi-node bringups.

        The correct API is `launch.events.matches_action(node)` — note this
        lives in `launch.events`, NOT `launch_ros.events.lifecycle`. An earlier
        version of this scaffolder imported from the wrong module which caused
        an ImportError at runtime; this test pins the right path. Verified
        against ros2/launch jazzy source on 2026-05-21.
        """
        run_script("my_robot", "--type", "cpp", "--dest", str(tmp_path))
        launch = (tmp_path / "my_robot" / "launch" / "bringup.launch.py").read_text(encoding="utf-8")
        assert "matches_action" in launch, \
            "lifecycle launch must use matches_action(node) for lifecycle_node_matcher"
        assert "matches_action(node)" in launch
        # Pin the correct import module (launch.events, not launch_ros.events.lifecycle).
        assert "from launch.events import matches_action" in launch, \
            "matches_action must be imported from launch.events"
        assert "from launch_ros.events.lifecycle import matches_action" not in launch, \
            "regression: launch_ros.events.lifecycle does not export matches_action; ImportError at runtime"
        # The broken truthy-on-anything pattern must not reappear.
        assert "lambda info: info" not in launch, \
            "regression: scaffolder must not emit the truthy-on-anything matcher"

    def test_cpp_files_have_copyright(self, tmp_path):
        run_script("my_robot", "--type", "cpp", "--dest", str(tmp_path))
        hpp = (tmp_path / "my_robot" / "include" / "my_robot" / "my_robot_node.hpp").read_text(encoding="utf-8")
        assert hpp.startswith("// Copyright")
        cpp = (tmp_path / "my_robot" / "src" / "my_robot_node.cpp").read_text(encoding="utf-8")
        assert cpp.startswith("// Copyright")
        main = (tmp_path / "my_robot" / "src" / "main.cpp").read_text(encoding="utf-8")
        assert main.startswith("// Copyright")
        test = (tmp_path / "my_robot" / "test" / "test_my_robot.cpp").read_text(encoding="utf-8")
        assert test.startswith("// Copyright")

    def test_maintainer_args(self, tmp_path):
        run_script("my_robot", "--type", "cpp", "--dest", str(tmp_path),
                   "--maintainer-name", "Test User", "--maintainer-email", "test@example.com")
        xml = (tmp_path / "my_robot" / "package.xml").read_text(encoding="utf-8")
        assert "Test User" in xml
        assert "test@example.com" in xml


class TestPythonPackage:
    def test_creates_expected_structure(self, tmp_path):
        result = run_script("my_monitor", "--type", "python", "--dest", str(tmp_path))
        assert result.returncode == 0
        pkg = tmp_path / "my_monitor"
        assert (pkg / "setup.py").exists()
        assert (pkg / "setup.cfg").exists()
        assert (pkg / "package.xml").exists()
        assert (pkg / "my_monitor" / "__init__.py").exists()
        assert (pkg / "my_monitor" / "my_monitor_node.py").exists()
        assert (pkg / "launch" / "bringup.launch.py").exists()
        assert (pkg / "config" / "params.yaml").exists()
        assert (pkg / "test" / "test_my_monitor.py").exists()
        assert (pkg / "test" / "test_copyright.py").exists()
        assert (pkg / "test" / "test_flake8.py").exists()
        assert (pkg / "test" / "test_pep257.py").exists()
        assert (pkg / "resource" / "my_monitor").exists()

    def test_package_xml_python_build_type(self, tmp_path):
        run_script("my_monitor", "--type", "python", "--dest", str(tmp_path))
        tree = ET.parse(tmp_path / "my_monitor" / "package.xml")
        root = tree.getroot()
        export = root.find("export")
        assert export is not None
        build_type = export.find("build_type")
        assert build_type is not None
        assert build_type.text == "ament_python"

    def test_entry_point_in_setup(self, tmp_path):
        run_script("my_monitor", "--type", "python", "--dest", str(tmp_path))
        setup = (tmp_path / "my_monitor" / "setup.py").read_text(encoding="utf-8")
        assert "my_monitor_node = my_monitor.my_monitor_node:main" in setup

    def test_node_class_exists(self, tmp_path):
        run_script("my_monitor", "--type", "python", "--dest", str(tmp_path))
        node = (tmp_path / "my_monitor" / "my_monitor" / "my_monitor_node.py").read_text(encoding="utf-8")
        assert "class MyMonitorNode" in node
        assert "def main" in node
        assert "Copyright" in node

    def test_python_files_have_copyright(self, tmp_path):
        run_script("my_monitor", "--type", "python", "--dest", str(tmp_path))
        init = (tmp_path / "my_monitor" / "my_monitor" / "__init__.py").read_text(encoding="utf-8")
        assert "Copyright" in init
        setup = (tmp_path / "my_monitor" / "setup.py").read_text(encoding="utf-8")
        assert "Copyright" in setup
        launch = (tmp_path / "my_monitor" / "launch" / "bringup.launch.py").read_text(encoding="utf-8")
        assert "Copyright" in launch

    def test_standard_launch_file(self, tmp_path):
        run_script("my_monitor", "--type", "python", "--dest", str(tmp_path))
        launch = (tmp_path / "my_monitor" / "launch" / "bringup.launch.py").read_text(encoding="utf-8")
        # Python packages use regular Node, not LifecycleNode
        assert "Node(" in launch
        assert "generate_launch_description" in launch


class TestInterfacesPackage:
    def test_creates_expected_structure(self, tmp_path):
        result = run_script("my_interfaces", "--type", "interfaces", "--dest", str(tmp_path))
        assert result.returncode == 0
        pkg = tmp_path / "my_interfaces"
        assert (pkg / "CMakeLists.txt").exists()
        assert (pkg / "package.xml").exists()
        assert (pkg / "msg" / "Status.msg").exists()
        assert (pkg / "srv" / "SetMode.srv").exists()

    def test_cmake_has_rosidl(self, tmp_path):
        run_script("my_interfaces", "--type", "interfaces", "--dest", str(tmp_path))
        cmake = (tmp_path / "my_interfaces" / "CMakeLists.txt").read_text(encoding="utf-8")
        assert "rosidl_generate_interfaces" in cmake
        assert "std_msgs" in cmake

    def test_package_xml_has_rosidl_deps(self, tmp_path):
        run_script("my_interfaces", "--type", "interfaces", "--dest", str(tmp_path))
        tree = ET.parse(tmp_path / "my_interfaces" / "package.xml")
        root = tree.getroot()
        buildtool_deps = [d.text for d in root.findall("buildtool_depend")]
        assert "rosidl_default_generators" in buildtool_deps
        exec_deps = [d.text for d in root.findall("exec_depend")]
        assert "rosidl_default_runtime" in exec_deps

    def test_member_of_group_at_package_level(self, tmp_path):
        """member_of_group must be a direct child of <package>, not inside <export>."""
        run_script("my_interfaces", "--type", "interfaces", "--dest", str(tmp_path))
        tree = ET.parse(tmp_path / "my_interfaces" / "package.xml")
        root = tree.getroot()
        # Must exist at package level
        members = [m.text for m in root.findall("member_of_group")]
        assert "rosidl_interface_packages" in members
        # Must NOT be inside <export>
        export = root.find("export")
        export_members = [m.text for m in export.findall("member_of_group")]
        assert len(export_members) == 0


class TestDirectFunctions:
    """Test functions directly (not via subprocess) for coverage."""

    def test_class_name_conversion(self):
        assert _class_name("my_robot") == "MyRobot"
        assert _class_name("arm_controller") == "ArmController"
        assert _class_name("single") == "Single"
        assert _class_name("a_b_c") == "ABC"

    def test_generate_launch_file_standard(self):
        launch = _generate_launch_file("test_pkg")
        assert "generate_launch_description" in launch
        assert "Node(" in launch
        assert "package='test_pkg'" in launch
        assert "LifecycleNode" not in launch
        assert "Copyright" in launch

    def test_generate_launch_file_lifecycle(self):
        launch = _generate_launch_file("test_pkg", lifecycle=True)
        assert "generate_launch_description" in launch
        assert "LifecycleNode(" in launch
        assert "package='test_pkg'" in launch
        assert "Copyright" in launch

    def test_copyright_py_header(self):
        header = _copyright_py("TestMaintainer")
        assert "Copyright 2024 TestMaintainer" in header
        assert "Apache License" in header

    def test_copyright_cpp_header(self):
        header = _copyright_cpp("TestMaintainer")
        assert "Copyright 2024 TestMaintainer" in header
        assert "Apache License" in header

    def test_generate_readme(self):
        readme = _generate_readme("my_pkg")
        assert "# my_pkg" in readme
        assert "ros2 launch my_pkg" in readme

    def test_create_cpp_direct(self, tmp_path):
        create_cpp_package("test_bot", tmp_path)
        pkg = tmp_path / "test_bot"
        assert (pkg / "CMakeLists.txt").exists()
        assert (pkg / "include" / "test_bot" / "test_bot_node.hpp").exists()
        assert (pkg / "src" / "test_bot_node.cpp").exists()
        assert (pkg / "src" / "main.cpp").exists()
        assert (pkg / "config" / "params.yaml").exists()
        assert (pkg / "test" / "test_test_bot.cpp").exists()

    def test_create_cpp_component_direct(self, tmp_path):
        create_cpp_package("test_bot", tmp_path, component=True)
        cmake = (tmp_path / "test_bot" / "CMakeLists.txt").read_text(encoding="utf-8")
        assert "rclcpp_components_register_node" in cmake
        cpp = (tmp_path / "test_bot" / "src" / "test_bot_node.cpp").read_text(encoding="utf-8")
        assert "RCLCPP_COMPONENTS_REGISTER_NODE" in cpp

    def test_create_python_direct(self, tmp_path):
        create_python_package("test_mon", tmp_path)
        pkg = tmp_path / "test_mon"
        assert (pkg / "setup.py").exists()
        assert (pkg / "setup.cfg").exists()
        assert (pkg / "test_mon" / "__init__.py").exists()
        assert (pkg / "test_mon" / "test_mon_node.py").exists()
        assert (pkg / "resource" / "test_mon").exists()

    def test_create_interfaces_direct(self, tmp_path):
        create_interfaces_package("test_iface", tmp_path)
        pkg = tmp_path / "test_iface"
        assert (pkg / "CMakeLists.txt").exists()
        assert (pkg / "msg" / "Status.msg").exists()
        assert (pkg / "srv" / "SetMode.srv").exists()


class TestMainFunction:
    """Test main() directly for coverage."""

    def test_main_creates_package(self, tmp_path, monkeypatch):
        from create_package import main
        monkeypatch.setattr(
            "sys.argv",
            ["create_package.py", "test_pkg", "--type", "cpp",
             "--dest", str(tmp_path)])
        main()
        assert (tmp_path / "test_pkg" / "CMakeLists.txt").exists()

    def test_main_invalid_name_exits(self, tmp_path, monkeypatch):
        from create_package import main
        import pytest as _pytest
        monkeypatch.setattr(
            "sys.argv",
            ["create_package.py", "BadName", "--type", "cpp",
             "--dest", str(tmp_path)])
        with _pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 1

    def test_main_overwrite_protection_exits(self, tmp_path, monkeypatch):
        from create_package import main
        import pytest as _pytest
        # Create first
        monkeypatch.setattr(
            "sys.argv",
            ["create_package.py", "test_pkg", "--type", "cpp",
             "--dest", str(tmp_path)])
        main()
        # Try again without --force
        monkeypatch.setattr(
            "sys.argv",
            ["create_package.py", "test_pkg", "--type", "cpp",
             "--dest", str(tmp_path)])
        with _pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 1

    def test_main_python_type(self, tmp_path, monkeypatch):
        from create_package import main
        monkeypatch.setattr(
            "sys.argv",
            ["create_package.py", "py_pkg", "--type", "python",
             "--dest", str(tmp_path)])
        main()
        assert (tmp_path / "py_pkg" / "setup.py").exists()

    def test_main_interfaces_type(self, tmp_path, monkeypatch):
        from create_package import main
        monkeypatch.setattr(
            "sys.argv",
            ["create_package.py", "iface_pkg", "--type", "interfaces",
             "--dest", str(tmp_path)])
        main()
        assert (tmp_path / "iface_pkg" / "msg" / "Status.msg").exists()

    def test_main_creates_dest_if_missing(self, tmp_path, monkeypatch):
        from create_package import main
        dest = tmp_path / "new_dir"
        monkeypatch.setattr(
            "sys.argv",
            ["create_package.py", "test_pkg", "--type", "cpp",
             "--dest", str(dest)])
        main()
        assert (dest / "test_pkg" / "CMakeLists.txt").exists()

    def test_main_maintainer_args(self, tmp_path, monkeypatch):
        from create_package import main
        monkeypatch.setattr(
            "sys.argv",
            ["create_package.py", "test_pkg", "--type", "cpp",
             "--dest", str(tmp_path),
             "--maintainer-name", "Bot",
             "--maintainer-email", "bot@test.com"])
        main()
        xml = (tmp_path / "test_pkg" / "package.xml").read_text(encoding="utf-8")
        assert "Bot" in xml
        assert "bot@test.com" in xml


class TestVersion:
    def test_version_flag(self):
        result = run_script("--version")
        assert result.returncode == 0
        assert "0.3.0" in result.stdout


class TestValidation:
    def test_invalid_name_rejected(self, tmp_path):
        result = run_script("InvalidName", "--type", "cpp", "--dest", str(tmp_path))
        assert result.returncode != 0
        assert "invalid" in result.stderr.lower()

    def test_name_starting_with_digit_rejected(self, tmp_path):
        result = run_script("1bad_name", "--type", "cpp", "--dest", str(tmp_path))
        assert result.returncode != 0

    def test_overwrite_protection(self, tmp_path):
        run_script("my_robot", "--type", "cpp", "--dest", str(tmp_path))
        result = run_script("my_robot", "--type", "cpp", "--dest", str(tmp_path))
        assert result.returncode != 0
        assert "already exists" in result.stderr

    def test_force_overwrite(self, tmp_path):
        run_script("my_robot", "--type", "cpp", "--dest", str(tmp_path))
        result = run_script("my_robot", "--type", "cpp", "--dest", str(tmp_path), "--force")
        assert result.returncode == 0

    def test_component_rejected_for_non_cpp(self, tmp_path):
        # Previously silently ignored; must now be an explicit error
        result = run_script("my_pkg", "--type", "python", "--component",
                            "--dest", str(tmp_path))
        assert result.returncode == 2
        assert "--component" in result.stderr

    def test_lifecycle_rejected_for_interfaces(self, tmp_path):
        result = run_script("my_pkg", "--type", "interfaces", "--lifecycle",
                            "--dest", str(tmp_path))
        assert result.returncode == 2
        assert "--lifecycle" in result.stderr

    def test_robots_rejected_for_interfaces(self, tmp_path):
        result = run_script("my_pkg", "--type", "interfaces", "--robots", "3",
                            "--dest", str(tmp_path))
        assert result.returncode == 2
        assert "--robots" in result.stderr

    def test_negative_robots_rejected(self, tmp_path):
        result = run_script("my_pkg", "--type", "cpp", "--robots", "-1",
                            "--dest", str(tmp_path))
        assert result.returncode == 2
        assert "--robots" in result.stderr

    def test_lifecycle_still_allowed_for_cpp(self, tmp_path):
        # Documented no-op: C++ template is lifecycle by default
        result = run_script("my_pkg", "--type", "cpp", "--lifecycle",
                            "--dest", str(tmp_path))
        assert result.returncode == 0


class TestLaunchExecDepends:
    def _exec_depends(self, pkg_xml_path):
        tree = ET.parse(pkg_xml_path)
        return [e.text for e in tree.getroot().findall("exec_depend")]

    def test_cpp_package_declares_launch_deps(self, tmp_path):
        # bringup.launch.py imports launch, launch_ros, lifecycle_msgs
        run_script("my_robot", "--type", "cpp", "--dest", str(tmp_path))
        deps = self._exec_depends(tmp_path / "my_robot" / "package.xml")
        assert "launch" in deps
        assert "launch_ros" in deps
        assert "lifecycle_msgs" in deps

    def test_python_package_declares_launch_deps(self, tmp_path):
        run_script("my_mon", "--type", "python", "--dest", str(tmp_path))
        deps = self._exec_depends(tmp_path / "my_mon" / "package.xml")
        assert "launch" in deps
        assert "launch_ros" in deps


# --- Release 1.12.1 output, name checks and params.yaml keys -----------------

import ast  # noqa: E402
import hashlib  # noqa: E402
import importlib.util  # noqa: E402
import itertools  # noqa: E402
import json  # noqa: E402
import keyword  # noqa: E402
import re  # noqa: E402
import shutil  # noqa: E402
import tempfile  # noqa: E402
import tokenize  # noqa: E402
from pathlib import Path  # noqa: E402

import pytest  # noqa: E402

import create_package as generator  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = json.loads((ROOT / "tests" / "fixtures" / "create_package_v1.12.1.json").read_text(encoding="utf-8"))
CURRENT_FILE = ROOT / "tests" / "fixtures" / "create_package_current.json"
CURRENT = json.loads(CURRENT_FILE.read_text(encoding="utf-8"))


def _tree(pkg):
    files = {p.relative_to(pkg).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in sorted(pkg.rglob("*")) if p.is_file()}
    dirs = sorted(p.relative_to(pkg).as_posix() for p in pkg.rglob("*") if p.is_dir())
    return files, dirs


def run_env(*args, env=None):
    merged = dict(os.environ)
    merged.pop("AMENT_PREFIX_PATH", None)
    merged.update(env or {})
    return subprocess.run([sys.executable, "-B", SCRIPT, *args],
                          capture_output=True, text=True, env=merged, timeout=120)


def _empty(dest):
    return not dest.exists() or not any(dest.iterdir())


UNBUILDABLE = [
    ("a", "cpp"), ("x__y", "cpp"), ("robot__msgs", "interfaces"),
    ("robot_msgs_", "interfaces"), ("class", "python"), ("lambda", "interfaces"),
    ("class", "cpp"), ("and", "hardware_interface"), ("xor_eq", "interfaces"),
    ("test", "python"), ("glob", "python"), ("setuptools", "python"), ("pytest", "python"),
    ("ament_lint_auto", "cpp"), ("ament_cmake", "interfaces"), ("ament_python", "python"),
    ("rclcpp", "hardware_interface"), ("launch_ros", "cpp"),
    ("test", "interfaces"), ("test", "hardware_interface"),
    ("install", "hardware_interface"), ("all", "interfaces"),
    ("edit_cache", "hardware_interface"), ("rebuild_cache", "interfaces"),
    ("preinstall", "interfaces")]


# What the generator writes differently since release 1.12.1: the header and the tests of
# every Python file, the calls of the base class in the C++ node, the README of an interface
# package, the test dependency on ament_cmake_gtest, and in a hardware package what happens
# to commands and how the target is exported.
CHANGED_SINCE_1_12_1 = {
    "cpp": {"src/demo_node.cpp", "package.xml"},
    "python": set(),
    "interfaces": {"README.md"},
    "hardware_interface": {"README.md", "CMakeLists.txt", "package.xml", "include/demo/demo_hardware.hpp",
                           "src/demo_hardware.cpp"},
}


def _changed_since_1_12_1(rel, kind):
    return rel.endswith(".py") or rel in CHANGED_SINCE_1_12_1[kind]


class TestGoldenOutput:
    """Accepted names and options render byte for byte the recorded output of this version."""

    @pytest.mark.parametrize("variant", sorted(CURRENT["golden"]))
    def test_output_matches_the_recorded_output(self, tmp_path, variant):
        entry = CURRENT["golden"][variant]
        result = run_env(CURRENT["package_name"], "--dest", str(tmp_path), *entry["argv"])
        assert result.returncode == 0, result.stderr
        assert _tree(tmp_path / CURRENT["package_name"])[0] == entry["files"], (
            "after an intended change, record it with: python tests/test_create_package.py")

    def test_every_variant_of_release_1_12_1_is_recorded(self):
        assert {key: entry["argv"] for key, entry in CURRENT["golden"].items()} == {
            key: entry["argv"] for key, entry in FIXTURE["golden"].items()}

    @pytest.mark.parametrize("variant", sorted(FIXTURE["golden"]))
    def test_output_matches_release_1_12_1(self, tmp_path, variant):
        entry = FIXTURE["golden"][variant]
        result = run_env(FIXTURE["package_name"], "--dest", str(tmp_path / variant), *entry["argv"])
        assert result.returncode == 0, result.stderr
        assert result.stderr == ""
        assert result.stdout.replace(str(tmp_path), "<tmp>") == entry["stdout"]
        files, dirs = _tree(tmp_path / variant / FIXTURE["package_name"])
        assert sorted(files) == sorted(entry["files"])
        assert dirs == entry["dirs"]
        assert ({rel for rel in files if files[rel] != entry["files"][rel]}
                == {rel for rel in files if _changed_since_1_12_1(rel, entry["argv"][1])})

    # --sros2 is accepted for the package types that have launch files.
    @pytest.mark.parametrize("variant", sorted(
        key for key, entry in FIXTURE["paths_only"].items() if entry["argv"][1] in ("cpp", "python")))
    def test_sros2_paths_match_release_1_12_1(self, tmp_path, variant):
        entry = FIXTURE["paths_only"][variant]
        result = run_env(FIXTURE["package_name"], "--dest", str(tmp_path), *entry["argv"])
        assert result.returncode == 0, result.stderr
        files, dirs = _tree(tmp_path / FIXTURE["package_name"])
        assert sorted(files) == entry["files"]
        assert dirs == entry["dirs"]

    def test_fixture_records_the_release_generator(self):
        git = shutil.which("git")
        if git is None:
            pytest.skip("git is not installed")
        blob = subprocess.run([git, "cat-file", "-p", FIXTURE["source_commit"] + ":scripts/create_package.py"],
                              cwd=ROOT, capture_output=True)
        if blob.returncode != 0:
            pytest.skip("release commit is not in this clone")
        assert hashlib.sha256(blob.stdout).hexdigest() == FIXTURE["generator_sha256"]


def _stub_runner(results):
    """Runner that answers the startup probe and returns results[label] for setup.py/pytest."""
    calls = []

    def runner(argv, cwd, timeout):
        calls.append((list(argv), cwd))
        if "-I" in argv:
            return 0, "sys\nbuiltins\n"
        return results["candidate" if cwd.parent.name == "candidate" else "control"]
    return runner, calls


def _cxx_prefix(tmp_path, standard, extra_link=""):
    """A sourced-workspace prefix in the CMake 3.28 export file format ament installs."""
    prefix = tmp_path / f"prefix_{standard}"
    rclcpp = prefix / "share" / "rclcpp" / "cmake"
    rclcpp.mkdir(parents=True)
    (rclcpp / "rclcppExport.cmake").write_text(
        "# Create imported target rclcpp::rclcpp\n"
        "add_library(rclcpp::rclcpp SHARED IMPORTED)\n\n"
        "set_target_properties(rclcpp::rclcpp PROPERTIES\n"
        '  INTERFACE_INCLUDE_DIRECTORIES "${_IMPORT_PREFIX}/include/rclcpp"\n'
        f'  INTERFACE_LINK_LIBRARIES "ament_cmake_ros_core::ament_ros_defaults;rcl::rcl{extra_link}"\n'
        ")\n", encoding="utf-8")
    core = prefix / "share" / "ament_cmake_ros_core" / "cmake"
    core.mkdir(parents=True)
    (core / "ament_ros_core_targetsExport.cmake").write_text(
        "add_library(ament_cmake_ros_core::ament_ros_defaults INTERFACE IMPORTED)\n\n"
        "set_target_properties(ament_cmake_ros_core::ament_ros_defaults PROPERTIES\n"
        '  INTERFACE_LINK_LIBRARIES "ament_cmake_ros_core::ament_ros_cxx_standard"\n'
        ")\n\n"
        "add_library(ament_cmake_ros_core::ament_ros_cxx_standard INTERFACE IMPORTED)\n\n"
        "set_target_properties(ament_cmake_ros_core::ament_ros_cxx_standard PROPERTIES\n"
        f'  INTERFACE_COMPILE_FEATURES "cxx_std_{standard}"\n'
        ")\n", encoding="utf-8")
    return prefix


def _compiler():
    command = (os.environ.get("CXX") or "c++").split()
    return shutil.which(command[0])


def _compiles(code, standard):
    compiler = _compiler()
    return subprocess.run([compiler, f"-std={standard}", "-fsyntax-only", "-x", "c++", "-"],
                          input=code, capture_output=True, text=True, timeout=60).returncode == 0


# As much of rclcpp as the generated header, main.cpp and node source use.
RCLCPP_STUB = {
    "rclcpp/rclcpp.hpp": """#pragma once
#include <memory>
#include <string>
#define RCLCPP_INFO(logger, text) (void)logger
#define RCLCPP_WARN(logger, text, kind, count) (void)logger; (void)kind; (void)count
namespace rclcpp {
struct NodeOptions {};
struct QOSOfferedIncompatibleQoSInfo { int last_policy_kind, total_count; };
struct QOSRequestedIncompatibleQoSInfo { int last_policy_kind, total_count; };
void init(int, char **);
void shutdown();
namespace node_interfaces { struct NodeBaseInterface {}; }
namespace executors {
struct SingleThreadedExecutor {
  void add_node(std::shared_ptr<node_interfaces::NodeBaseInterface>);
  void spin();
};
}
}
""",
    "rclcpp_lifecycle/lifecycle_node.hpp": """#pragma once
#include <rclcpp/rclcpp.hpp>
namespace rclcpp_lifecycle {
struct State {};
struct LifecycleNode {
  enum class CallbackReturn { SUCCESS };
  LifecycleNode(const std::string &, const rclcpp::NodeOptions &);
  virtual ~LifecycleNode();
  virtual CallbackReturn on_configure(const State &);
  virtual CallbackReturn on_activate(const State &);
  virtual CallbackReturn on_deactivate(const State &);
  virtual CallbackReturn on_cleanup(const State &);
  std::shared_ptr<rclcpp::node_interfaces::NodeBaseInterface> get_node_base_interface();
  void declare_parameter(const std::string &, double);
  int get_logger();
};
}
""",
    "rclcpp_components/register_node_macro.hpp": """#pragma once
#define RCLCPP_COMPONENTS_REGISTER_NODE(NodeClass) static_assert(sizeof(NodeClass) > 0, "complete type");
"""}

# The base class of the stub, and a program that calls each callback of the generated node once.
CALLBACK_COUNT = """#include "{name}/{name}_node.hpp"
#include <cstdio>
#include <cstdlib>
namespace rclcpp_lifecycle {{
using Result = LifecycleNode::CallbackReturn;
int depth = 0, configured = 0, activated = 0, deactivated = 0, cleaned = 0;
LifecycleNode::LifecycleNode(const std::string &, const rclcpp::NodeOptions &) {{}}
LifecycleNode::~LifecycleNode() {{}}
Result LifecycleNode::on_configure(const State &) {{ ++configured; return Result::SUCCESS; }}
Result LifecycleNode::on_activate(const State &) {{ ++activated; return Result::SUCCESS; }}
Result LifecycleNode::on_deactivate(const State &) {{ ++deactivated; return Result::SUCCESS; }}
Result LifecycleNode::on_cleanup(const State &) {{ ++cleaned; return Result::SUCCESS; }}
void LifecycleNode::declare_parameter(const std::string &, double) {{}}
// Each callback logs once, so a callback that calls itself ends here and not with a full stack.
int LifecycleNode::get_logger() {{ if (++depth > 5) {{ std::puts("endless recursion"); std::exit(3); }} return 0; }}
}}
int main()
{{
  {name}::{class_name}Node node;
  rclcpp_lifecycle::State state;
  node.on_configure(state);
  node.on_activate(state);
  node.on_deactivate(state);
  node.on_cleanup(state);
  using namespace rclcpp_lifecycle;
  std::printf("%d %d %d %d\\n", configured, activated, deactivated, cleaned);
}}
"""


def _write_all(root, files):
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")


class TestNameValidation:
    """Names that cannot build or import are refused before anything is written."""

    @pytest.mark.parametrize("name", ["logging", "typing", "email"])
    def test_stdlib_shadowing_name_rejected(self, tmp_path, name):
        if importlib.util.find_spec("setuptools") is None:
            pytest.skip("setup.py evidence needs setuptools")
        result = run_env(name, "--type", "python", "--dest", str(tmp_path / "ws"))
        assert result.returncode == 1, result.stderr
        assert "invalid" in result.stderr and "setup.py --name" in result.stderr
        assert _empty(tmp_path / "ws")
        with pytest.raises(ValueError):
            create_python_package(name, tmp_path / "lib")
        assert _empty(tmp_path / "lib")

    @pytest.mark.parametrize("kind", ["python", "interfaces"])
    @pytest.mark.parametrize("name", ["math", "time", "sys", "os"])
    def test_builtin_or_frozen_name_rejected(self, tmp_path, name, kind):
        location = generator._module_location(name)
        startup = generator._startup_modules(generator._run) or set()
        if location not in ("built-in", "frozen") and name not in startup:
            pytest.skip(f"{name} is an ordinary path module in this Python build")
        result = run_env(name, "--type", kind, "--dest", str(tmp_path / "ws"))
        assert result.returncode == 1
        assert any(reason in result.stderr for reason in ("built-in", "frozen", "at startup"))
        assert _empty(tmp_path / "ws")
        create = create_python_package if kind == "python" else create_interfaces_package
        with pytest.raises(ValueError):
            create(name, tmp_path / "lib")
        assert _empty(tmp_path / "lib")

    @pytest.mark.parametrize("kind", ["cpp", "hardware_interface"])
    @pytest.mark.parametrize("name", ["concept", "requires", "co_await"])
    def test_cxx20_keyword_rejected_when_target_requires_cxx20(self, tmp_path, name, kind):
        # The prefix has no hardware_interface or pluginlib: one reachable
        # cxx_std_20 is enough (monotone), whatever else cannot be read.
        prefix = _cxx_prefix(tmp_path, 20)
        result = run_env(name, "--type", kind, "--dest", str(tmp_path / "ws"),
                         env={"AMENT_PREFIX_PATH": str(prefix)})
        assert result.returncode == 1, result.stderr
        assert "ament_cmake_ros_core::ament_ros_cxx_standard requires cxx_std_20" in result.stderr
        assert "rclcpp::rclcpp" in result.stderr
        assert _empty(tmp_path / "ws")

    def test_cxx20_keyword_library_call_rejected(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AMENT_PREFIX_PATH", str(_cxx_prefix(tmp_path, 20)))
        with pytest.raises(ValueError, match="C\\+\\+20 keyword"):
            create_cpp_package("concept", tmp_path / "lib")
        assert _empty(tmp_path / "lib")

    @pytest.mark.parametrize("setup", ["unsourced", "cxx_std_17", "cxx_std_17_unreadable", "no_such_prefix"])
    def test_cxx20_keyword_note_without_cxx20_evidence(self, tmp_path, setup):
        env = {}
        if setup != "unsourced":
            extra = ";broken_pkg::broken" if setup.endswith("unreadable") else ""
            env["AMENT_PREFIX_PATH"] = str(tmp_path / ("a" * 300) if setup == "no_such_prefix"
                                           else _cxx_prefix(tmp_path, 17, extra))
        result = run_env("concept", "--type", "cpp", "--dest", str(tmp_path / "ws"), env=env)
        assert result.returncode == 0, result.stderr
        assert "Note: 'concept' is a C++20 keyword" in result.stderr
        assert (tmp_path / "ws" / "concept" / "CMakeLists.txt").is_file()

    def test_interfaces_cxx20_keyword_is_a_note_only(self, tmp_path):
        result = run_env("concept", "--type", "interfaces", "--dest", str(tmp_path / "ws"),
                         env={"AMENT_PREFIX_PATH": str(_cxx_prefix(tmp_path, 20))})
        assert result.returncode == 0, result.stderr
        assert "Note: 'concept' is a C++20 keyword" in result.stderr

    @pytest.mark.parametrize("kind", ["cpp", "hardware_interface", "interfaces"])
    @pytest.mark.parametrize("name", ["linux", "unix"])
    def test_gnu_predefined_macro_name_rejected(self, tmp_path, name, kind):
        compiler = _compiler()
        if compiler is None:
            pytest.skip("no C++ compiler")
        macros = subprocess.run([compiler, "-std=gnu++17", "-dM", "-E", "-x", "c++", os.devnull],
                                capture_output=True, text=True, timeout=60).stdout
        if f"#define {name} " not in macros:
            pytest.skip(f"{compiler} does not predefine {name}")
        result = run_env(name, "--type", kind, "--dest", str(tmp_path / "ws"))
        assert result.returncode == 1
        assert f"predefines the macro '{name}'" in result.stderr and compiler in result.stderr
        assert _empty(tmp_path / "ws")

    def test_gnu_macro_name_is_fine_for_python(self, tmp_path):
        result = run_env("linux", "--type", "python", "--dest", str(tmp_path))
        assert result.returncode == 0
        assert result.stderr == ""

    @pytest.mark.parametrize("name, kind", UNBUILDABLE)
    def test_unbuildable_name_rejected(self, tmp_path, name, kind):
        result = run_env(name, "--type", kind, "--dest", str(tmp_path / "ws"))
        assert result.returncode == 1, result.stderr
        assert f"Error: Package name '{name}' is invalid" in result.stderr
        assert _empty(tmp_path / "ws")

    @pytest.mark.parametrize("name, kind", UNBUILDABLE + [("linux", "cpp"), ("concept", "cpp")])
    def test_main_in_process_answers_like_the_cli(self, tmp_path, monkeypatch, capsys, name, kind):
        monkeypatch.delenv("AMENT_PREFIX_PATH", raising=False)
        expected = run_env(name, "--type", kind, "--dest", str(tmp_path / "cli"))
        code = 0
        try:
            generator.main([name, "--type", kind, "--dest", str(tmp_path / "lib")])
        except SystemExit as exc:
            code = exc.code
        captured = capsys.readouterr()
        assert code == expected.returncode
        assert captured.err == expected.stderr
        assert captured.out == expected.stdout.replace(str(tmp_path / "cli"), str(tmp_path / "lib"))

    def test_reserved_target_table_matches_cmake(self, tmp_path):
        cmake = shutil.which("cmake")
        if cmake is None:
            pytest.skip("no cmake")

        def configures(index, target):
            src = tmp_path / f"src{index}"
            src.mkdir()
            (src / "CMakeLists.txt").write_text(
                "cmake_minimum_required(VERSION 3.8)\nproject(probe NONE)\n"
                f"add_custom_target({target})\n")
            return subprocess.run([cmake, "-S", str(src), "-B", str(tmp_path / f"build{index}")],
                                  capture_output=True, text=True, timeout=120).returncode == 0

        assert configures(0, "zz_control_target")
        for index, name in enumerate(sorted(generator._CMAKE_RESERVED_TARGETS), 1):
            assert not configures(index, name), name

    @pytest.mark.parametrize("kind", ["python", "interfaces"])
    def test_every_python_keyword_is_rejected(self, kind):
        for name in (k for k in keyword.kwlist if k.islower()):
            errors, _ = generator._name_findings(name, kind)
            assert any("Python keyword" in e for e in errors), name

    @pytest.mark.parametrize("kind", ["cpp", "hardware_interface", "interfaces"])
    def test_every_cxx17_keyword_is_rejected(self, kind):
        for name in sorted(generator._CXX_KEYWORDS - generator._CXX20_NEW_KEYWORDS):
            if len(name) < 2:
                continue
            errors, _ = generator._name_findings(name, kind, environ={})
            assert any("C++ keyword" in e for e in errors), name

    def test_library_callers_get_value_error(self, tmp_path):
        with pytest.raises(ValueError):
            create_python_package("setuptools", tmp_path)
        with pytest.raises(ValueError):
            create_cpp_package("class", tmp_path)
        assert _empty(tmp_path)

    @pytest.mark.parametrize("name, args", [
        ("match", ("--type", "python")), ("case", ("--type", "python")),
        ("type", ("--type", "python", "--lifecycle")), ("config", ("--type", "python")),
        ("src", ("--type", "python")),
        ("include", ("--type", "python")), ("final", ("--type", "cpp")),
        ("override", ("--type", "cpp")), ("import", ("--type", "cpp")),
        ("module", ("--type", "cpp")), ("contract_assert", ("--type", "hardware_interface")),
        ("test", ("--type", "cpp"))])
    def test_usable_names_pass_silently(self, tmp_path, name, args):
        result = run_env(name, *args, "--dest", str(tmp_path))
        assert result.returncode == 0, result.stderr
        assert result.stderr == ""

    def test_builtin_module_follows_this_python(self, tmp_path):
        # 'resource' names a directory of the generated tree, which is fine;
        # whether the name is importable depends on how this Python was built.
        result = run_env("resource", "--type", "python", "--dest", str(tmp_path))
        unusable = generator._module_location("resource") in ("built-in", "frozen")
        assert result.returncode == (1 if unusable else 0), result.stderr

    def test_plain_name_starts_no_probe(self):
        runner, calls = _stub_runner({})
        assert generator._name_findings("demo", "python", runner=runner) == ([], [])
        assert calls == []

    def test_stdlib_name_without_failure_is_a_note(self, tmp_path):
        result = run_env("json", "--type", "python", "--dest", str(tmp_path))
        assert result.returncode == 0, result.stderr
        assert "Note: 'json' is also a standard library module" in result.stderr
        assert "its flake8 test fails on Lyrical and Rolling (A005)" in result.stderr

    def test_note_of_an_interface_package_names_no_flake8_test(self, tmp_path):
        result = run_env("json", "--type", "interfaces", "--dest", str(tmp_path))
        assert result.returncode == 0, result.stderr
        assert "Note: 'json' is also a standard library module" in result.stderr
        assert "flake8" not in result.stderr

    def test_host_evidence_rejects_only_against_a_passing_control(self):
        runner, calls = _stub_runner({"candidate": (1, ""), "control": (0, "zz_control_pkg\n")})
        errors, notes = generator._name_findings("json", "python", runner=runner)
        assert len(errors) == 1 and "setup.py --name" in errors[0] and notes == []
        assert {cwd.parent.name for _, cwd in calls if cwd is not None} == {"candidate", "control"}

    @pytest.mark.parametrize("results", [
        {"candidate": (1, ""), "control": (1, "")},
        {"candidate": None, "control": (0, "")},
        {"candidate": (1, ""), "control": None}])
    def test_host_evidence_abstains(self, results):
        runner, _ = _stub_runner(results)
        errors, notes = generator._name_findings("json", "python", runner=runner)
        assert errors == []
        assert any("could not decide" in note for note in notes)

    def test_host_evidence_passing_names_keep_only_the_pythonpath_note(self):
        runner, _ = _stub_runner({"candidate": (0, "json\n"), "control": (0, "zz_control_pkg\n")})
        errors, notes = generator._name_findings("json", "python", runner=runner)
        assert errors == []
        assert len(notes) == 1 and "also a standard library module" in notes[0]

    def test_host_evidence_abstains_when_the_probe_budget_is_spent(self, monkeypatch):
        monkeypatch.setattr(generator, "_SHADOW_PROBE_BUDGET", 0.0)
        runner, calls = _stub_runner({"candidate": (1, ""), "control": (0, "")})
        errors, notes = generator._name_findings("json", "python", runner=runner)
        assert errors == [] and any("could not decide" in note for note in notes)
        assert all(cwd is None for _, cwd in calls)

    def test_module_loaded_at_startup_is_rejected(self):
        def runner(argv, cwd, timeout):
            return (0, "pytest\nsys\n") if "-I" in argv else (0, "")
        assert generator._module_location("pytest") == "path"
        errors, _ = generator._name_findings("pytest", "interfaces", runner=runner, environ={})
        assert any("imports 'pytest' at startup" in e for e in errors)

    def test_cxx_keyword_table_matches_the_compiler(self):
        if _compiler() is None:
            pytest.skip("no C++ compiler")
        for name in sorted(generator._CXX_KEYWORDS):
            new_in_20 = name in generator._CXX20_NEW_KEYWORDS
            assert _compiles(f"namespace {name} {{}}\n", "c++17") is new_in_20, name
            assert not _compiles(f"namespace {name} {{}}\n", "c++20"), name
        for name in ("final", "override", "import", "module", "contract_assert"):
            for standard in ("c++17", "gnu++17", "c++20"):
                assert _compiles(f"namespace {name} {{}}\n", standard), (name, standard)

    def test_gnu_mode_is_what_breaks_linux(self):
        compiler = _compiler()
        if compiler is None:
            pytest.skip("no C++ compiler")
        macros = subprocess.run([compiler, "-std=gnu++17", "-dM", "-E", "-x", "c++", os.devnull],
                                capture_output=True, text=True, timeout=60).stdout
        if "#define linux " not in macros:
            pytest.skip(f"{compiler} does not predefine linux")
        assert _compiles("namespace linux {}\n", "c++17")
        assert not _compiles("namespace linux {}\n", "gnu++17")

    @pytest.mark.parametrize("extra", [(), ("--component",), ("--lifecycle",),
                                       ("--robots", "2", "--sros2")])
    def test_name_that_collides_with_the_generated_code_is_rejected(self, tmp_path, extra):
        """No compiler is needed for this decision."""
        result = run_env("main", "--type", "cpp", *extra, "--dest", str(tmp_path / "ws"),
                         env={"CXX": "no-such-compiler"})
        assert result.returncode == 1 and "defines main()" in result.stderr
        assert _empty(tmp_path / "ws")
        with pytest.raises(ValueError):
            create_cpp_package("main", tmp_path / "lib")
        assert _empty(tmp_path / "lib")

    @pytest.mark.parametrize("name, args", [
        ("main_app", ("--type", "cpp")), ("main", ("--type", "python")),
        ("main", ("--type", "hardware_interface")), ("lifecycle_demo", ("--type", "cpp")),
        ("lifecycle", ("--type", "cpp")), ("lifecycle", ("--type", "cpp", "--component")),
        ("lifecycle", ("--type", "interfaces")),
        ("lifecycle", ("--type", "python")), ("lifecycle", ("--type", "python", "--lifecycle")),
        ("lifecycle", ("--type", "hardware_interface"))])
    def test_name_that_collides_only_in_other_code_is_accepted(self, tmp_path, name, args):
        result = run_env(name, *args, "--dest", str(tmp_path))
        assert (result.returncode, result.stderr) == (0, "")

    @pytest.mark.parametrize("kind", ["cpp", "hardware_interface"])
    def test_a_name_that_the_schema_of_package_xml_lacks_is_noted(self, tmp_path, kind):
        """REP 149: letters and digits, with single underscores between them."""
        result = run_env("arm_", "--type", kind, "--dest", str(tmp_path))
        assert result.returncode == 0 and (tmp_path / "arm_" / "package.xml").is_file()
        assert result.stderr.startswith("Note: the schema of package.xml") and "xmllint test fails" in result.stderr
        assert run_env("a_1_b", "--type", kind, "--dest", str(tmp_path)).stderr == ""

    @pytest.mark.parametrize("name", sorted(generator._IMPORTED_BY_RCLPY | generator._IMPORTED_BY_TESTS))
    def test_name_of_a_module_that_rclpy_or_the_lint_tests_need_is_rejected(self, tmp_path, monkeypatch, name):
        """The decision does not depend on what this computer has installed."""
        monkeypatch.setattr(generator, "_module_location", lambda module: None)
        for lifecycle in (False, True):
            errors, notes = generator._name_findings(name, "python", lifecycle=lifecycle)
            assert len(errors) == 1 and f"the module '{name}', which would resolve to this" in errors[0]
            assert notes == []

    @pytest.mark.parametrize("name, args", [
        ("flake8", ("--type", "cpp")), ("pluggy", ("--type", "hardware_interface")), ("lark", ("--type", "interfaces")),
        ("flake8_demo", ("--type", "python")), ("lint", ("--type", "python"))])
    def test_only_the_python_module_of_that_name_hides_the_other(self, tmp_path, name, args):
        result = run_env(name, *args, "--dest", str(tmp_path))
        assert (result.returncode, result.stderr) == (0, "")

    def test_the_cli_refuses_a_python_package_named_flake8(self, tmp_path):
        result = run_env("flake8", "--type", "python", "--dest", str(tmp_path / "ws"))
        assert result.returncode == 1 and "the generated lint tests need the module 'flake8'" in result.stderr
        assert _empty(tmp_path / "ws")

    def test_message_package_named_main_gets_a_note(self, tmp_path):
        result = run_env("main", "--type", "interfaces", "--dest", str(tmp_path))
        assert result.returncode == 0
        assert "Note: 'main' becomes the C++ namespace of the messages" in result.stderr

    @pytest.mark.parametrize("name", ["main", "main_app"])
    def test_generated_main_shows_why_the_name_main_is_rejected(self, tmp_path, name):
        """The generated files with a minimal stand-in for the ROS headers."""
        if _compiler() is None:
            pytest.skip("no C++ compiler")
        _write_all(tmp_path, generator._render(name, "cpp"))
        headers = tmp_path / "ros"
        _write_all(headers, RCLCPP_STUB)
        built = subprocess.run([_compiler(), "-std=gnu++17", "-fsyntax-only", "-I", str(tmp_path / "include"),
                                "-I", str(headers), str(tmp_path / "src" / "main.cpp")],
                               capture_output=True, text=True, timeout=60)
        assert (built.returncode == 0) is (name != "main"), built.stderr

    def _run_callbacks(self, root, name, component=False, edit=lambda text: text):
        """(compiler result, program result) of the generated node with stand-ins for the ROS headers."""
        if _compiler() is None:
            pytest.skip("no C++ compiler")
        _write_all(root, generator._render(name, "cpp", component=component))
        _write_all(root / "ros", RCLCPP_STUB)
        node = root / "src" / f"{name}_node.cpp"
        node.write_text(edit(node.read_text(encoding="utf-8")), encoding="utf-8")
        program = CALLBACK_COUNT.format(name=name, class_name=_class_name(name))
        (root / "count.cpp").write_text(program, encoding="utf-8")
        built = subprocess.run([_compiler(), "-std=gnu++17", "-I", str(root / "include"), "-I", str(root / "ros"),
                                str(node), str(root / "count.cpp"), "-o", str(root / "count.exe")],
                               capture_output=True, text=True, timeout=120)
        if built.returncode:
            return built, None
        return built, subprocess.run([str(root / "count.exe")], capture_output=True, text=True, timeout=30)

    @pytest.mark.parametrize("component", [False, True])
    @pytest.mark.parametrize("name", ["lifecycle", "lifecycle_", "demo"])
    def test_every_callback_calls_the_base_class_once(self, tmp_path, name, component):
        """The class of a package named lifecycle is LifecycleNode, like its base class."""
        built, ran = self._run_callbacks(tmp_path, name, component)
        assert built.returncode == 0, built.stderr
        assert (ran.returncode, ran.stdout.split()) == (0, ["1", "1", "1", "1"]), ran.stdout

    def test_a_callback_that_names_only_the_class_would_call_itself(self, tmp_path):
        """The constructor alone is not enough: such a package builds, and the test above has to see it."""
        built, ran = self._run_callbacks(tmp_path, "lifecycle", edit=lambda text: text.replace(
            "return rclcpp_lifecycle::LifecycleNode::", "return LifecycleNode::"))
        assert built.returncode == 0, built.stderr
        assert (ran.returncode, ran.stdout.strip()) == (3, "endless recursion")

    @pytest.mark.parametrize("kind", ["cpp", "hardware_interface"])
    @pytest.mark.parametrize("name", ["signal", "clock", "system", "index", "ffs", "log", "stat"])
    def test_name_that_a_system_header_declares_is_rejected(self, tmp_path, name, kind):
        # index and ffs come from <cstring>, log from <cmath>, and struct stat only from gtest.
        header = {"signal": "csignal", "clock": "ctime", "system": "cstdlib", "log": "cmath",
                  "stat": "sys/stat.h"}.get(name, "cstring")
        if _compiler() is None or _compiles(f"#include <{header}>\nnamespace {name} {{}}\n", "gnu++17"):
            pytest.skip(f"<{header}> of this host does not declare {name}")
        result = run_env(name, "--type", kind, "--dest", str(tmp_path / "ws"))
        assert result.returncode == 1, result.stderr
        assert f"rejects a namespace '{name}'" in result.stderr and _compiler() in result.stderr
        assert _empty(tmp_path / "ws")

    @pytest.mark.parametrize("name, header, refused", [
        ("index", "cstring", True), ("system", "cstdlib", True), ("clock", "ctime", True),
        ("log", "cmath", False), ("link", "unistd.h", False), ("waitpid", "sys/wait.h", False)])
    def test_message_package_with_a_system_name(self, tmp_path, name, header, refused):
        """rosidl sources read no <cmath>, <csignal> or <unistd.h>; a node with rclcpp.hpp does."""
        if _compiler() is None or _compiles(f"#include <{header}>\nnamespace {name} {{}}\n", "gnu++17"):
            pytest.skip(f"<{header}> of this host does not declare {name}")
        result = run_env(name, "--type", "interfaces", "--dest", str(tmp_path / "ws"))
        assert result.returncode == (1 if refused else 0), result.stderr
        assert f"rejects a namespace '{name}'" in result.stderr
        assert _empty(tmp_path / "ws") is refused
        assert ("Note: " in result.stderr and "depends on the distribution" in result.stderr) is not refused

    @pytest.mark.parametrize("name, args", [
        ("control_demo", ("--type", "cpp")), ("connect", ("--type", "cpp")),
        ("signal_monitor", ("--type", "cpp")), ("statistics", ("--type", "hardware_interface")),
        ("index", ("--type", "python")), ("log", ("--type", "python"))])
    def test_name_that_no_system_header_declares_is_accepted(self, tmp_path, name, args):
        result = run_env(name, *args, "--dest", str(tmp_path))
        assert (result.returncode, result.stderr) == (0, "")

    @pytest.mark.parametrize("compiler", ["no-such-compiler", ""])
    def test_system_names_need_a_compiler_as_evidence(self, tmp_path, monkeypatch, compiler):
        if not compiler:
            monkeypatch.setattr(generator.shutil, "which", lambda command: None)
        assert generator._name_findings("signal", "cpp", environ={"CXX": compiler}) == ([], [])

    @pytest.mark.parametrize("candidate, control, refused", [
        ((1, ""), (0, ""), True), ((0, ""), (0, ""), False), ((1, ""), (1, ""), False),
        (None, (0, ""), False), ((1, ""), None, False)])
    def test_system_name_evidence_needs_a_passing_control(self, monkeypatch, candidate, control, refused):
        monkeypatch.setattr(generator.shutil, "which", lambda command: "/opt/bin/g++")

        def runner(argv, cwd, timeout):
            if "-dM" in argv:
                return 0, ""
            assert (cwd / argv[-1]).is_file()
            return control if f"-DPROBE_NAMESPACE={generator._CONTROL_NAME}" in argv else candidate
        errors, notes = generator._name_findings("clock", "cpp", runner=runner, environ={})
        assert bool(errors) is refused and notes == []
        assert not refused or "/opt/bin/g++" in errors[0]

    def test_system_names_are_not_decided_without_a_temporary_directory(self, monkeypatch):
        def full(*args, **kwargs):
            raise OSError(28, "No space left on device")
        monkeypatch.setattr(generator.tempfile, "TemporaryDirectory", full)
        assert generator._name_findings("signal", "cpp") == ([], [])
        errors, notes = generator._name_findings("json", "python")
        assert errors == [] and any("No space left on device" in note for note in notes)

    def test_interface_cxx_std_20_is_a_floor_for_cxx17_targets(self, tmp_path):
        cmake = shutil.which("cmake")
        if cmake is None or _compiler() is None:
            pytest.skip("cmake and a C++ compiler are needed")
        (tmp_path / "CMakeLists.txt").write_text(
            "cmake_minimum_required(VERSION 3.8)\nproject(floor CXX)\n"
            "set(CMAKE_CXX_STANDARD 17)\n"
            "add_library(requires20 INTERFACE)\n"
            "target_compile_features(requires20 INTERFACE cxx_std_20)\n"
            "add_library(consumer STATIC consumer.cpp)\n"
            "target_link_libraries(consumer PUBLIC requires20)\n", encoding="utf-8")
        (tmp_path / "consumer.cpp").write_text(
            "#if __cplusplus < 202002L\n#error built below C++20\n#endif\nint f() { return 0; }\n",
            encoding="utf-8")
        build = tmp_path / "build"
        configured = subprocess.run([cmake, "-S", str(tmp_path), "-B", str(build)],
                                    capture_output=True, text=True, timeout=120)
        assert configured.returncode == 0, configured.stderr
        built = subprocess.run([cmake, "--build", str(build)], capture_output=True, text=True, timeout=120)
        assert built.returncode == 0, built.stdout + built.stderr


class TestParamsYamlKeys:
    """Node keys in config/params.yaml stay strings for PyYAML (YAML 1.1)."""

    yaml = pytest.importorskip("yaml")

    @pytest.mark.parametrize("kind, name", [
        *(("python", n) for n in ("on", "yes", "no", "off", "null", "true", "false")),
        *(("cpp", n) for n in ("on", "yes", "no", "off", "null"))])
    def test_yaml11_reserved_name_param_key_is_string(self, tmp_path, kind, name):
        result = run_env(name, "--type", kind, "--dest", str(tmp_path))
        assert result.returncode == 0, result.stderr
        params = self.yaml.safe_load((tmp_path / name / "config" / "params.yaml").read_text(encoding="utf-8"))
        assert list(params) == [name]

    def test_fleet_params_key_rewritten_for_quoted_name(self, tmp_path):
        result = run_env("on", "--type", "python", "--robots", "2", "--dest", str(tmp_path))
        assert result.returncode == 0, result.stderr
        params = self.yaml.safe_load((tmp_path / "on" / "config" / "params.yaml").read_text(encoding="utf-8"))
        assert list(params) == ["/**"]

    def test_yaml11_reserved_words_are_exhaustive(self):
        """PyYAML picks implicit resolvers by the first character only; for every
        lowercase letter they are anchored alternations of literal words, so the
        lowercase words they match are the complete set a REP 144 name can hit."""
        try:
            from re import _parser as sre_parse  # Python 3.11+
        except ImportError:  # pragma: no cover - Python 3.10
            import sre_parse
        resolvers = self.yaml.resolver.Resolver.yaml_implicit_resolvers
        assert not resolvers.get(None)

        def words(items):
            items = list(items)
            if items and items[0][0] == sre_parse.AT:
                items = items[1:]
            if items and items[-1][0] == sre_parse.AT:
                items = items[:-1]
            if all(op == sre_parse.LITERAL for op, _ in items):
                return {"".join(chr(code) for _, code in items)}
            assert len(items) == 1, items
            op, value = items[0]
            if op == sre_parse.SUBPATTERN:
                return words(value[-1])
            if op == sre_parse.BRANCH:
                return set().union(*(words(branch) for branch in value[1]))
            if op == sre_parse.IN:  # a one-character alternative folded into a set
                assert all(kind == sre_parse.LITERAL for kind, _ in value), value
                return {chr(code) for _, code in value}
            raise AssertionError(f"resolver is not a literal alternation: {op}")

        matched = set()
        for letter in "abcdefghijklmnopqrstuvwxyz":
            for _, regexp in resolvers.get(letter, []):
                parsed = sre_parse.parse(regexp.pattern, regexp.flags)
                matched |= {w for w in words(parsed) if w[:1] == letter and w.islower()}
        assert matched == set(generator._YAML11_NON_STRING_WORDS)
        for name in matched:
            assert not isinstance(next(iter(self.yaml.safe_load(f"{name}: 1"))), str)
        assert all(isinstance(next(iter(self.yaml.safe_load(f"{a}{b}: 1"))), str)
                   for a in "abcdefghijklmnopqrstuvwxyz" for b in "abcdefghijklmnopqrstuvwxyz0123456789_"
                   if a + b not in matched)


# --- The Python files of a package ---------------------------------------------

PYTHON_VARIANTS = [("python", {}), ("python", {"lifecycle": True, "robots": 2, "sros2": True}),
                   ("cpp", {"robots": 2, "sros2": True})]


def _python_sources(name, kind, options, **more):
    """{path: bytes on disk} of the Python files of one package."""
    return {rel: generator._file_bytes(text)
            for rel, text in generator._render(name, kind, **options, **more).items() if rel.endswith(".py")}


class TestPythonHeader:
    """The name of the maintainer is a comment, whatever it looks like."""

    NAMES = ["Hong (coding: ROS2)", "Hong (encoding: robotics)", "Team coding: robotics", "Team coding: ascii 로봇",
             "Hong (coding: latin-1)", "Hong coding=cp949", "vim: set fileencoding=euc-kr :", "Hong (coding: utf-16)",
             "Hong (coding=rot13)", "Hong coding:utf-7", "Hong coding: ../x", "Park (coding: utf-8)",
             "-*- coding: ascii -*-",
             # ordinary names
             "홍유진", "Hong (Coding: ROS2)", 'José Ñ & <x> "q"', "TODO"]

    @pytest.mark.parametrize("kind, options", PYTHON_VARIANTS)
    @pytest.mark.parametrize("who", NAMES)
    def test_every_file_is_read_as_utf_8(self, tmp_path, kind, options, who):
        sources = _python_sources("demo", kind, options, maintainer_name=who)
        assert len(sources) >= (8 if kind == "python" else 2)
        for rel, source in sources.items():
            compile(source, rel, "exec")
            (tmp_path / "file.py").write_bytes(source)
            with (tmp_path / "file.py").open("rb") as stream:
                assert tokenize.detect_encoding(stream.readline)[0] == "utf-8", rel
            assert f"\n# Copyright 2024 {who}\n" in source.decode("utf-8").replace("\r\n", "\n"), rel

    @pytest.mark.parametrize("who", NAMES)
    def test_first_line_of_a_cpp_file_does_not_look_like_an_encoding(self, who):
        files = generator._render_tree("demo", "cpp", component=True, maintainer_name=who).files
        sources = {rel: text for rel, text in files.items() if rel.endswith((".cpp", ".hpp"))}
        assert len(sources) >= 4
        for rel, text in sources.items():
            lines = text.splitlines()
            assert "coding:" not in lines[0] and "coding=" not in lines[0], rel
            special = "coding:" in who or "coding=" in who
            assert lines[:2 if special else 1] == ["//"] * special + [f"// Copyright 2024 {who}"], rel

    @pytest.mark.parametrize("kind, options", PYTHON_VARIANTS)
    def test_no_input_reaches_the_two_lines_that_can_name_an_encoding(self, kind, options):
        """ament_copyright skips a comment line with "coding:" below the first one, so line 2 is empty."""
        for name, who in (("demo", "Hong"), ("other_bot", "x coding: y")):
            for rel, source in _python_sources(name, kind, options, maintainer_name=who).items():
                assert source.splitlines()[:3] == [
                    b"# -*- coding: utf-8 -*-", b"", f"# Copyright 2024 {who}".encode()], rel

    @pytest.mark.parametrize("who", ["Hong (coding: ROS2)", "홍유진"])
    def test_setup_py_of_the_cli_output_runs(self, tmp_path, who):
        pytest.importorskip("setuptools")
        result = run_env("demo", "--type", "python", "--maintainer-name", who, "--dest", str(tmp_path))
        assert result.returncode == 0, result.stderr
        ran = subprocess.run([sys.executable, "-B", "setup.py", "--name"], cwd=tmp_path / "demo",
                             capture_output=True, text=True, timeout=60)
        assert ran.returncode == 0 and ran.stdout.split()[-1] == "demo", ran.stderr


def _rendered(name, combo):
    options = combo._asdict()
    return generator._render_tree(name, options.pop("kind"), **options)


def _test_functions(files):
    """{test file: its test functions}"""
    return {rel: [node.name for node in ast.parse(text).body
                  if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")]
            for rel, text in files.items() if rel.startswith("test/") and rel.endswith(".py")}


class TestPythonTests:
    """The tests of a generated Python package exist, are found by colcon and pass ament_flake8."""

    LINT = {"test/test_copyright.py": ["test_copyright"], "test/test_flake8.py": ["test_flake8"],
            "test/test_pep257.py": ["test_pep257"]}

    @pytest.mark.parametrize("extra, functions", [
        ((), ["test_node_creation"]),
        (("--lifecycle",), ["test_node_creation", "test_lifecycle_configure", "test_lifecycle_activate"])])
    @pytest.mark.parametrize("name, own", [
        ("copyright", "test_copyright_node.py"), ("pep257", "test_pep257_node.py"), ("mypy", "test_mypy_node.py"),
        ("xmllint", "test_xmllint_node.py"), ("demo", "test_demo.py"), ("copyright_node", "test_copyright_node.py")])
    def test_a_package_named_like_a_lint_test_keeps_its_own_tests(self, tmp_path, name, own, extra, functions):
        result = run_env(name, "--type", "python", *extra, "--dest", str(tmp_path))
        assert (result.returncode, result.stderr) == (0, "")
        files = {p.relative_to(tmp_path / name).as_posix(): p.read_text(encoding="utf-8")
                 for p in (tmp_path / name).rglob("*.py")}
        assert _test_functions(files) == {**self.LINT, f"test/{own}": functions}

    def test_force_over_a_package_of_an_earlier_release(self, tmp_path):
        """Its lost test appears, and a test under the old name stays: --force deletes nothing."""
        for name, old in (("copyright", None), ("mypy", "test_mypy.py")):
            pkg = tmp_path / name
            generator._create(name, tmp_path, "python")
            own = pkg / "test" / f"test_{name}_node.py"
            text = own.read_text(encoding="utf-8")
            own.unlink()
            if old:
                (pkg / "test" / old).write_text("# mine\n", encoding="utf-8")
            assert run_env(name, "--type", "python", "--dest", str(tmp_path), "--force").returncode == 0
            assert own.read_text(encoding="utf-8") == text
            assert old is None or (pkg / "test" / old).read_text(encoding="utf-8") == "# mine\n"

    def test_no_name_makes_the_generator_write_a_file_twice(self):
        """Names from every part of the paths that the templates write, with every accepted option."""
        parts = set()
        for combo in generator._EVIDENCE:
            for rel in generator._combo_paths(_rendered("demo", combo)):
                parts |= {re.sub(r"^test_|_node$", "", word) for word in re.split(r"[/.]", rel.lower())}
                parts |= set(re.split(r"[/.]", rel.lower()))
        names = sorted(name for name in parts | {"copyright_node", "node", "demo_node"}
                       if re.fullmatch(r"[a-z][a-z0-9_]*", name))
        assert {"copyright", "flake8", "pep257", "bringup", "launch", "test", "main"} <= set(names)
        for name in names:
            for combo in generator._EVIDENCE:
                if generator._option_problem(*combo) is None:
                    files = _rendered(name, combo).files
                    if combo.kind == "python":
                        assert set(_test_functions(files)) > set(self.LINT), name

    def test_a_second_write_of_a_path_is_an_error_of_the_generator(self):
        sink = generator._Sink(Path("x"))
        sink.add_file(Path("x/a.txt"), "one")
        with pytest.raises(RuntimeError, match="'a.txt' is written twice"):
            sink.add_file(Path("x/a.txt"), "two")
        assert sink.files == {"a.txt": "one"}
        sink.add_file(Path("x/a.txt"), "two", replace=True)
        assert sink.files == {"a.txt": "two"}
        with pytest.raises(RuntimeError, match="'b.txt' is written before it exists"):
            sink.add_file(Path("x/b.txt"), "", replace=True)

    @pytest.mark.parametrize("lifecycle", [False, True])
    def test_the_package_declares_pytest_for_colcon_test(self, lifecycle):
        """colcon runs pytest only for a package with this declaration, else unittest, which finds no test."""
        tree = ast.parse(generator._render("demo", "python", lifecycle=lifecycle)["setup.py"])
        call, = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                 and getattr(node.func, "id", "") == "setup"]
        keywords = {keyword.arg: keyword.value for keyword in call.keywords}
        assert ast.literal_eval(keywords["extras_require"]) == {"test": ["pytest"]}
        package = ET.fromstring(generator._render("demo", "python", lifecycle=lifecycle)["package.xml"])
        assert "python3-pytest" in [element.text for element in package.iter("test_depend")]

    @pytest.mark.parametrize("lifecycle", [False, True])
    def test_no_import_at_the_top_of_a_test_depends_on_the_name(self, lifecycle):
        """ament_flake8 checks the order of these, and a name can sort before, between or behind them."""
        for name in ("abc_x", "q_robot", "zed", "sched", "statistics"):
            files = generator._render(name, "python", lifecycle=lifecycle)
            tree = ast.parse(files[f"test/test_{name}.py"])
            assert [ast.unparse(node) for node in tree.body
                    if isinstance(node, (ast.Import, ast.ImportFrom))] == ["import pytest", "import rclpy"]
            for function in tree.body:
                if getattr(function, "name", "").startswith("test_"):
                    assert f"from {name}.{name}_node import {_class_name(name)}Node" in ast.unparse(function)


class TestMaintainerEmail:
    """ROS tools cannot read a package.xml whose address is not an EmailType of its schema."""

    ACCEPTED = ["todo@todo.com", "a+b@robot.dev", "a%b@x.dev", "bot@users.noreply.github.com",
                "1234+user@users.noreply.github.com", "A_B@X.IO", "a@-b.com", "dev@example.org",
                "dev+team@example.org", "first.last@mail.example.org"]
    REFUSED = ["", "nope", "a b@c.de", "a@@b.com", "dev@robot", "dev@localhost", "dev@robot_team.com", "a@b.c",
               "a@b..com", "a..b@x.dev", ".a@x.dev", "a.@x.dev", "a@b.com.", "a@x.xn--p1ai", "a@10.0.0.1",
               "a@b.com,c@d.com", "a@b.com\n", "o'b@x.dev", "개발@x.dev", "dev@로봇.com", "dev@x.dеv", "a@b.com<"]
    KINDS = ("cpp", "python", "interfaces", "hardware_interface")

    @pytest.mark.parametrize("email", ACCEPTED)
    def test_accepted_address_is_in_the_package_xml(self, tmp_path, email):
        result = run_env("demo", "--type", "interfaces", "--dest", str(tmp_path), "--maintainer-email", email)
        assert result.returncode == 0, result.stderr
        assert ET.parse(tmp_path / "demo" / "package.xml").find("maintainer").get("email") == email

    @pytest.mark.parametrize("email", REFUSED)
    def test_refused_address_writes_nothing(self, tmp_path, email):
        result = run_env("demo", "--dest", str(tmp_path / "ws"), "--maintainer-email", email)
        assert result.returncode == 1
        assert result.stderr.startswith("Error: Maintainer email ") and result.stderr.count("\n") == 1
        assert not (tmp_path / "ws").exists()

    @pytest.mark.parametrize("kind", KINDS)
    @pytest.mark.parametrize("email", ["dev@localhost", "a@@b.com"])
    def test_every_generator_refuses_it(self, tmp_path, kind, email):
        create = getattr(generator, f"create_{kind}_package")
        result = run_env("demo", "--type", kind, "--dest", str(tmp_path / "ws"), "--maintainer-email", email)
        assert result.returncode == 1
        with pytest.raises(ValueError, match="Maintainer email"):
            create("demo", tmp_path / "ws", maintainer_email=email)
        assert not (tmp_path / "ws").exists()
        create("demo", tmp_path / "ws", maintainer_email="dev@example.org")

    @pytest.mark.parametrize("kind", KINDS)
    def test_force_repairs_a_package_that_has_such_an_address(self, tmp_path, kind):
        args = ("demo", "--type", kind, "--dest", str(tmp_path), "--maintainer-email")
        assert run_env(*args, "dev@example.org").returncode == 0
        manifest = tmp_path / "demo" / "package.xml"
        manifest.write_text(manifest.read_text(encoding="utf-8").replace("dev@example.org", "dev@localhost"),
                            encoding="utf-8")
        before = _tree(tmp_path / "demo")
        assert run_env(*args, "dev@localhost", "--force").returncode == 1
        assert _tree(tmp_path / "demo") == before
        assert run_env(*args, "dev@example.org", "--force").returncode == 0
        assert ET.parse(manifest).find("maintainer").get("email") == "dev@example.org"


def _accepted_options():
    """Every combination of package type and options that the CLI accepts."""
    for kind in ("cpp", "python", "interfaces", "hardware_interface"):
        for component, lifecycle, robots, sros2 in itertools.product((False, True), (False, True), (0, 2),
                                                                     (False, True)):
            options = dict(component=component, lifecycle=lifecycle, robots=robots, sros2=sros2)
            if generator._option_problem(kind, **options) is None:
                yield kind, options


class TestTrailingUnderscore:
    """setuptools rejects such a Python package, and rcl a node name with two underscores in a row."""

    @pytest.mark.parametrize("name", ["demo_", "d_", "x_"])
    @pytest.mark.parametrize("args", [
        *(("--type", "cpp", "--robots", count, *extra) for count in ("1", "2")
          for extra in ((), ("--lifecycle",), ("--sros2",), ("--component", "--sros2"))),
        *(("--type", "python", *extra) for extra in (
            (), ("--lifecycle",), ("--sros2",), ("--robots", "1"), ("--robots", "2", "--sros2"))),
    ], ids=" ".join)
    def test_refused_before_anything_is_written(self, tmp_path, name, args):
        result = run_env(name, *args, "--dest", str(tmp_path))
        assert result.returncode == 1
        assert ("setuptools" if "python" in args else f"'{name}_robot_1'") in result.stderr
        assert len(result.stderr.splitlines()) == 1
        assert _empty(tmp_path)

    @pytest.mark.parametrize("name,args", [
        ("demo_", ("--type", "cpp")), ("demo_", ("--type", "cpp", "--component", "--sros2")),
        ("demo_", ("--type", "hardware_interface")),
        *(("demo_a", ("--type", kind, "--robots", "2", "--sros2")) for kind in ("cpp", "python"))])
    def test_other_names_and_types_stay_accepted(self, tmp_path, name, args):
        result = run_env(name, *args, "--dest", str(tmp_path))
        assert result.returncode == 0
        assert len(result.stderr.splitlines()) == name.endswith("_") == ("xmllint test fails" in result.stderr)

    @pytest.mark.parametrize("kind,options", [
        pytest.param(kind, options, id="-".join([kind, *(key for key, value in options.items() if value)]))
        for kind, options in _accepted_options() if options["robots"]])
    def test_the_launch_file_and_the_policy_use_the_same_node_names(self, kind, options):
        files = generator._render("demo_a", kind, **options)
        nodes = [f"demo_a_robot_{i}" for i in (1, 2)]
        assert re.findall(r"^ +name='(\w+)'", files["launch/fleet.launch.py"], re.M) == nodes
        if options["sros2"]:
            assert re.findall(r'<profile ns="/robot_\d" node="(\w+)"', files["security/policies.xml"]) == nodes


class TestCMakeDependencies:
    """package.xml declares what CMakeLists.txt looks for, so rosdep installs it and colcon orders the build."""

    @pytest.mark.parametrize("kind,options", [
        pytest.param(kind, options, id="-".join([kind, *(key for key, value in options.items() if value)]))
        for kind, options in _accepted_options() if kind != "python"])
    def test_every_package_that_cmake_looks_for_is_declared(self, kind, options):
        files = generator._render("demo_pkg", kind, **options)
        declared = {}
        for element in ET.fromstring(files["package.xml"]):
            if element.tag.endswith("depend"):
                declared.setdefault(element.text, set()).add(element.tag)
        cmake = files["CMakeLists.txt"]
        testing = re.search(r"^if\(BUILD_TESTING\)\n(.*?)^endif\(\)", cmake, re.M | re.S)
        in_tests = re.findall(r"find_package\((\w+)", testing[1]) if testing else []
        always = re.findall(r"find_package\((\w+)", cmake.replace(testing[0], "") if testing else cmake)
        assert "ament_cmake" in always
        for name in always:
            assert declared.get(name, set()) & {"depend", "build_depend", "buildtool_depend"}, name
        for name in in_tests:
            assert declared.get(name), name
        has_gtest = kind in ("cpp", "hardware_interface")
        assert ("ament_cmake_gtest" in in_tests) is has_gtest
        assert declared.get("ament_cmake_gtest") == ({"test_depend"} if has_gtest else None)
        assert ("std_msgs" in declared) is (kind in ("cpp", "interfaces"))

    @pytest.mark.parametrize("kind", ["cpp", "hardware_interface"])
    def test_a_package_named_like_the_test_dependency_is_refused(self, tmp_path, kind):
        result = run_env("ament_cmake_gtest", "--type", kind, "--dest", str(tmp_path))
        assert result.returncode == 1
        assert "<test_depend>ament_cmake_gtest</test_depend>" in result.stderr
        assert _empty(tmp_path)

    def test_that_name_is_free_where_the_package_does_not_need_it(self, tmp_path):
        assert run_env("ament_cmake_gtest", "--type", "python", "--dest", str(tmp_path)).returncode == 0


class TestReadme:
    """The README of a package names only what is in that package."""

    @pytest.mark.parametrize("kind,options", [
        pytest.param(kind, options, id="-".join([kind, *(key for key, value in options.items() if value)]))
        for kind, options in _accepted_options()])
    def test_every_file_and_command_of_the_readme_exists(self, kind, options):
        files = generator._render("demo_pkg", kind, **options)
        readme = files["README.md"]
        launch_files = re.findall(r"ros2 launch demo_pkg (\S+)", readme)
        types = re.findall(r"ros2 interface show demo_pkg/(\S+)", readme)
        # `dir/name.ext` in backquotes is a file of the package.
        named = re.findall(r"`((?:[\w.]+/)*[\w]+\.(?:msg|srv|action|py|yaml|xacro|txt|hpp|cpp|xml))`", readme)
        for name in launch_files:
            assert f"launch/{name}" in files
        for name in types:
            assert f"{name}.{name.split('/')[0]}" in files
        for name in named:
            assert name in files or name == "create_package.py"
        assert "ros2 launch" not in readme or launch_files
        assert bool(launch_files) is (kind in ("cpp", "python"))
        # An interface package shows how to look at all of its types.
        assert sorted(f"{name}.{name.split('/')[0]}" for name in types) == sorted(
            rel for rel in files if rel.startswith(("msg/", "srv/")))


def record_current_output():
    """Write tests/fixtures/create_package_current.json. Look at the difference of the output first."""
    golden = {}
    for key, entry in FIXTURE["golden"].items():
        with tempfile.TemporaryDirectory() as directory:
            result = run_env(FIXTURE["package_name"], "--dest", directory, *entry["argv"])
            assert result.returncode == 0, result.stderr
            golden[key] = {"argv": entry["argv"], "files": _tree(Path(directory) / FIXTURE["package_name"])[0]}
    CURRENT_FILE.write_text(json.dumps({
        "description": "sha256 of each file that scripts/create_package.py writes now. "
                       "Recorded with: python tests/test_create_package.py",
        "package_name": FIXTURE["package_name"], "golden": golden}, indent=1, sort_keys=True) + "\n",
        encoding="utf-8")


if __name__ == "__main__":
    record_current_output()
