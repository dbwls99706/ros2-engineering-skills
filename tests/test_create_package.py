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
        assert "0.2.0" in result.stdout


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

import hashlib  # noqa: E402
import importlib.util  # noqa: E402
import json  # noqa: E402
import keyword  # noqa: E402
import shutil  # noqa: E402
from pathlib import Path  # noqa: E402

import pytest  # noqa: E402

import create_package as generator  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = json.loads((ROOT / "tests" / "fixtures" / "create_package_v1.12.1.json").read_text(encoding="utf-8"))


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


# The Python lifecycle node said "inactive" before it was configured and "Deactivated" when it was not.
_LIFECYCLE_NODE = {"demo/demo_node.py": "fcbaa44762944f6deca9a5f4dcf8feb4737c9bad4ed50c7a8cb205c7f12c2436"}
CHANGED_SINCE_1_12_1 = {"python_lifecycle": _LIFECYCLE_NODE, "python_lifecycle_robots3": _LIFECYCLE_NODE}


class TestGoldenOutput:
    """Accepted names and options render byte for byte what release 1.12.1 wrote, but for the files above."""

    @pytest.mark.parametrize("variant", sorted(FIXTURE["golden"]))
    def test_output_matches_release_1_12_1(self, tmp_path, variant):
        entry = FIXTURE["golden"][variant]
        result = run_env(FIXTURE["package_name"], "--dest", str(tmp_path / variant), *entry["argv"])
        assert result.returncode == 0, result.stderr
        assert result.stderr == ""
        assert result.stdout.replace(str(tmp_path), "<tmp>") == entry["stdout"]
        files, dirs = _tree(tmp_path / variant / FIXTURE["package_name"])
        assert files == {**entry["files"], **CHANGED_SINCE_1_12_1.get(variant, {})}
        assert dirs == entry["dirs"]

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
