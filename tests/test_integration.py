"""End-to-end integration tests.

These tests validate the full pipeline:
1. Package generation → launch validator passes on generated launch files
2. Package generation → generated Python code is valid (AST parse + import check)
3. Package generation → generated C++ code follows expected patterns
4. Cross-tool integration: create_package + launch_validator + qos_checker
5. Python lifecycle package generation and validation
6. Namespace remapping support for generated Python nodes
"""

import ast
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
from create_package import (
    create_cpp_package, create_python_package,
    create_hardware_interface_package, _generate_fleet_launch,
    _generate_sros2_enclave,
)
from launch_validator import validate_file, validate_directory
from qos_checker import (
    QoSProfile, Reliability, Durability, History, Liveliness,
    DDSVendor, check_compatibility, check_vendor_specific,
)


class TestGeneratedLaunchFilesPassValidator:
    """Generated launch files must pass the launch validator with zero errors."""

    def test_cpp_launch_passes_validator(self, tmp_path):
        create_cpp_package("test_robot", tmp_path)
        launch_file = str(tmp_path / "test_robot" / "launch" / "bringup.launch.py")
        issues = validate_file(launch_file)
        errors = [i for i in issues if i.severity == "error"]
        assert len(errors) == 0, f"Generated C++ launch file has errors: {errors}"

    def test_python_launch_passes_validator(self, tmp_path):
        create_python_package("test_monitor", tmp_path)
        launch_file = str(tmp_path / "test_monitor" / "launch" / "bringup.launch.py")
        issues = validate_file(launch_file)
        errors = [i for i in issues if i.severity == "error"]
        assert len(errors) == 0, f"Generated Python launch file has errors: {errors}"

    def test_python_lifecycle_launch_passes_validator(self, tmp_path):
        create_python_package("test_driver", tmp_path, lifecycle=True)
        launch_file = str(tmp_path / "test_driver" / "launch" / "bringup.launch.py")
        issues = validate_file(launch_file)
        errors = [i for i in issues if i.severity == "error"]
        assert len(errors) == 0, f"Generated lifecycle launch file has errors: {errors}"

    def test_all_generated_launch_files_in_directory(self, tmp_path):
        """Generate multiple packages and validate all launch files at once."""
        create_cpp_package("robot_a", tmp_path)
        create_python_package("robot_b", tmp_path)
        create_python_package("robot_c", tmp_path, lifecycle=True)
        # Validate all launch files under tmp_path
        result = validate_directory(str(tmp_path))
        assert result.files_checked == 3
        errors = [i for i in result.issues if i.severity == "error"]
        assert len(errors) == 0, f"Errors in generated launch files: {errors}"


class TestGeneratedPythonCodeValidity:
    """Generated Python code must be syntactically valid and importable."""

    def test_python_node_ast_valid(self, tmp_path):
        create_python_package("ast_check", tmp_path)
        node_file = tmp_path / "ast_check" / "ast_check" / "ast_check_node.py"
        source = node_file.read_text(encoding="utf-8")
        # Must parse without SyntaxError
        tree = ast.parse(source)
        # Must contain a class definition
        classes = [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
        assert len(classes) == 1
        assert classes[0].name == "AstCheckNode"

    def test_python_lifecycle_node_ast_valid(self, tmp_path):
        create_python_package("lc_check", tmp_path, lifecycle=True)
        node_file = tmp_path / "lc_check" / "lc_check" / "lc_check_node.py"
        source = node_file.read_text(encoding="utf-8")
        tree = ast.parse(source)
        classes = [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
        assert len(classes) == 1
        assert classes[0].name == "LcCheckNode"
        # Must have lifecycle callbacks
        methods = [n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]
        assert "on_configure" in methods
        assert "on_activate" in methods
        assert "on_deactivate" in methods
        assert "on_cleanup" in methods
        assert "on_shutdown" in methods

    def test_python_setup_py_valid(self, tmp_path):
        create_python_package("setup_check", tmp_path)
        setup_file = tmp_path / "setup_check" / "setup.py"
        source = setup_file.read_text(encoding="utf-8")
        ast.parse(source)  # Must not raise SyntaxError

    def test_python_test_file_valid(self, tmp_path):
        create_python_package("tst_check", tmp_path)
        test_file = tmp_path / "tst_check" / "test" / "test_tst_check.py"
        source = test_file.read_text(encoding="utf-8")
        ast.parse(source)

    def test_python_lifecycle_test_file_valid(self, tmp_path):
        create_python_package("lc_tst", tmp_path, lifecycle=True)
        test_file = tmp_path / "lc_tst" / "test" / "test_lc_tst.py"
        source = test_file.read_text(encoding="utf-8")
        tree = ast.parse(source)
        funcs = [n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]
        assert "test_node_creation" in funcs
        assert "test_lifecycle_configure" in funcs
        assert "test_lifecycle_activate" in funcs


class TestGeneratedCppCodePatterns:
    """Generated C++ code must follow expected patterns for colcon build."""

    def test_cmake_has_required_sections(self, tmp_path):
        create_cpp_package("cpp_check", tmp_path)
        cmake = (tmp_path / "cpp_check" / "CMakeLists.txt").read_text(encoding="utf-8")
        required = [
            "cmake_minimum_required",
            "project(cpp_check)",
            "find_package(ament_cmake REQUIRED)",
            "find_package(rclcpp REQUIRED)",
            "find_package(rclcpp_lifecycle REQUIRED)",
            "add_library",
            "target_link_libraries",
            "install(TARGETS",
            "ament_package()",
        ]
        for req in required:
            assert req in cmake, f"CMakeLists.txt missing: {req}"

    def test_cpp_header_has_lifecycle_interface(self, tmp_path):
        create_cpp_package("lc_cpp", tmp_path)
        hpp = (tmp_path / "lc_cpp" / "include" / "lc_cpp" / "lc_cpp_node.hpp").read_text(encoding="utf-8")
        assert "LifecycleNode" in hpp
        assert "on_configure" in hpp
        assert "on_activate" in hpp
        assert "on_deactivate" in hpp
        assert "on_cleanup" in hpp
        assert "NodeOptions" in hpp

    def test_cpp_source_passes_node_options(self, tmp_path):
        create_cpp_package("opt_cpp", tmp_path)
        cpp = (tmp_path / "opt_cpp" / "src" / "opt_cpp_node.cpp").read_text(encoding="utf-8")
        assert 'const rclcpp::NodeOptions & options' in cpp
        assert 'LifecycleNode("opt_cpp", options)' in cpp

    def test_cpp_component_has_registration(self, tmp_path):
        create_cpp_package("comp_cpp", tmp_path, component=True)
        cpp = (tmp_path / "comp_cpp" / "src" / "comp_cpp_node.cpp").read_text(encoding="utf-8")
        assert "RCLCPP_COMPONENTS_REGISTER_NODE" in cpp
        cmake = (tmp_path / "comp_cpp" / "CMakeLists.txt").read_text(encoding="utf-8")
        assert "rclcpp_components_register_node" in cmake

    def test_package_xml_structure(self, tmp_path):
        import xml.etree.ElementTree as ET
        create_cpp_package("xml_check", tmp_path)
        tree = ET.parse(tmp_path / "xml_check" / "package.xml")
        root = tree.getroot()
        assert root.attrib["format"] == "3"
        # Required elements
        assert root.find("name").text == "xml_check"
        assert root.find("version") is not None
        assert root.find("description") is not None
        assert root.find("maintainer") is not None
        assert root.find("license").text == "Apache-2.0"


class TestNamespaceRemappingSupport:
    """Generated Python nodes must accept kwargs for namespace remapping."""

    def test_python_node_accepts_kwargs(self, tmp_path):
        create_python_package("ns_test", tmp_path)
        node_source = (tmp_path / "ns_test" / "ns_test" / "ns_test_node.py").read_text(encoding="utf-8")
        # The __init__ must accept **kwargs
        assert "def __init__(self, **kwargs):" in node_source
        # kwargs must be forwarded to super().__init__
        assert "super().__init__('ns_test', **kwargs)" in node_source

    def test_lifecycle_python_node_accepts_kwargs(self, tmp_path):
        create_python_package("ns_lc_test", tmp_path, lifecycle=True)
        node_source = (tmp_path / "ns_lc_test" / "ns_lc_test" / "ns_lc_test_node.py").read_text(encoding="utf-8")
        assert "def __init__(self, **kwargs):" in node_source
        assert "super().__init__('ns_lc_test', **kwargs)" in node_source


class TestPythonLifecyclePackageGeneration:
    """Full validation of Python lifecycle package generation."""

    def test_lifecycle_creates_expected_structure(self, tmp_path):
        create_python_package("lc_driver", tmp_path, lifecycle=True)
        pkg = tmp_path / "lc_driver"
        assert (pkg / "setup.py").exists()
        assert (pkg / "setup.cfg").exists()
        assert (pkg / "package.xml").exists()
        assert (pkg / "lc_driver" / "__init__.py").exists()
        assert (pkg / "lc_driver" / "lc_driver_node.py").exists()
        assert (pkg / "launch" / "bringup.launch.py").exists()
        assert (pkg / "config" / "params.yaml").exists()
        assert (pkg / "test" / "test_lc_driver.py").exists()

    def test_lifecycle_launch_uses_lifecycle_node(self, tmp_path):
        create_python_package("lc_driver", tmp_path, lifecycle=True)
        launch = (tmp_path / "lc_driver" / "launch" / "bringup.launch.py").read_text(encoding="utf-8")
        assert "LifecycleNode" in launch
        assert "ChangeState" in launch
        assert "TRANSITION_CONFIGURE" in launch

    def test_lifecycle_package_xml_has_lifecycle_dep(self, tmp_path):
        import xml.etree.ElementTree as ET
        create_python_package("lc_driver", tmp_path, lifecycle=True)
        tree = ET.parse(tmp_path / "lc_driver" / "package.xml")
        root = tree.getroot()
        deps = [d.text for d in root.findall("depend")]
        assert "rclpy" in deps
        assert "lifecycle_msgs" in deps

    def test_lifecycle_node_has_all_callbacks(self, tmp_path):
        create_python_package("lc_driver", tmp_path, lifecycle=True)
        source = (tmp_path / "lc_driver" / "lc_driver" / "lc_driver_node.py").read_text(encoding="utf-8")
        for cb in [
            "on_configure", "on_activate", "on_deactivate",
            "on_cleanup", "on_shutdown",
        ]:
            assert f"def {cb}" in source, f"Missing lifecycle callback: {cb}"
        assert "LifecycleNode" in source
        assert "TransitionCallbackReturn" in source


class TestDDSVendorSpecificWarnings:
    """DDS vendor-specific QoS warning checks."""

    def test_fastdds_large_depth_warning(self):
        pub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_LAST, 6000)
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_LAST, 6000)
        warnings = check_vendor_specific(pub, sub, DDSVendor.FASTDDS)
        assert any("FastDDS" in w and "depth" in w for w in warnings)

    def test_fastdds_large_depth_says_how_much_is_reserved_up_front(self):
        deep = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 6000)
        note, = [w for w in check_vendor_specific(deep, deep, DDSVendor.FASTDDS) if "depth (6000)" in w]
        # DataWriterHistory.cpp takes the smaller of allocated_samples and the depth; allocated_samples is 100
        # by default (ResourceLimitsQosPolicy) and rmw_fastrtps does not set it.
        assert "reserves about allocated_samples samples up front (100 by default), not the full depth" in note
        assert "allocates more as the history fills" in note
        assert "the full depth is allocated up front" not in note

    def test_fastdds_large_depth_does_not_tie_the_amount_to_the_memory_policy(self):
        deep = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 6000)
        note, = [w for w in check_vendor_specific(deep, deep, DDSVendor.FASTDDS) if "depth (6000)" in w]
        # CacheChangePool reserves the same number for PREALLOCATED and PREALLOCATED_WITH_REALLOC. Only the
        # shared memory of a data-sharing writer is sized by the depth, and rmw_fastrtps turns that off.
        assert "PREALLOCATED and PREALLOCATED_WITH_REALLOC alike" in note
        assert "historyMemoryPolicy" not in note and "Humble" not in note
        assert "data sharing" in note

    def test_fastdds_reliable_depth1_warning(self):
        pub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_LAST, 1)
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_LAST, 1)
        warnings = check_vendor_specific(pub, sub, DDSVendor.FASTDDS)
        assert any("RELIABLE" in w and "KEEP_LAST(1)" in w for w in warnings)

    def test_fastdds_transient_local_warning(self):
        pub = QoSProfile(Reliability.RELIABLE, Durability.TRANSIENT_LOCAL,
                         History.KEEP_LAST, 1)
        sub = QoSProfile(Reliability.RELIABLE, Durability.TRANSIENT_LOCAL,
                         History.KEEP_LAST, 1)
        warnings = check_vendor_specific(pub, sub, DDSVendor.FASTDDS)
        assert any("TRANSIENT_LOCAL" in w for w in warnings)

    def test_fastdds_low_lease_warning(self):
        # No Fast DDS source or document states a lower bound for a liveliness lease
        # (searched: Fast-DDS-docs standardQosPolicies.rst, LivelinessManager.cpp, WLP.cpp).
        pub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_LAST, 1,
                         liveliness=Liveliness.MANUAL_BY_TOPIC,
                         liveliness_lease_ms=50)
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_LAST, 1)
        warnings = check_vendor_specific(pub, sub, DDSVendor.FASTDDS)
        assert not any("MANUAL_BY_TOPIC" in w or "lease" in w for w in warnings)

    def test_cyclonedds_keep_all_warning(self):
        pub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_ALL, 0)
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_LAST, 10)
        warnings = check_vendor_specific(pub, sub, DDSVendor.CYCLONEDDS)
        assert any("CycloneDDS" in w and "KEEP_ALL" in w for w in warnings)

    def test_cyclonedds_reliable_reliable_warning(self):
        # A KEEP_LAST writer has no watermarks: ddsi_endpoint.c sets whc_low = whc_high =
        # INT32_MAX for it, so it is never suspended for a slow reader.
        pub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_LAST, 10)
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_LAST, 10)
        assert check_vendor_specific(pub, sub, DDSVendor.CYCLONEDDS) == []

    def test_cyclonedds_keep_last_reliable_has_no_watermark_warning(self):
        for depth in (1, 10, 1000):
            pub = QoSProfile(Reliability.RELIABLE, Durability.TRANSIENT_LOCAL, History.KEEP_LAST, depth)
            sub = QoSProfile(Reliability.RELIABLE, Durability.TRANSIENT_LOCAL, History.KEEP_LAST, depth)
            warnings = check_vendor_specific(pub, sub, DDSVendor.CYCLONEDDS)
            assert not any("Whc" in w or "watermark" in w.lower() for w in warnings)

    def test_cyclonedds_reliable_keep_all_names_the_watermarks(self):
        pub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_ALL, 0)
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 10)
        warning, = check_vendor_specific(pub, sub, DDSVendor.CYCLONEDDS)
        for name in ("WhcHighInit (30 kB)", "WhcHigh (500 kB)", "WhcAdaptive", "WhcLow (1 kB)",
                     "resource_limits unlimited"):
            assert name in warning
        for wrong in ("high_watermark", "synchronous delivery", "256", "MaxSamples"):
            assert wrong not in warning

    def test_cyclonedds_best_effort_keep_all_has_no_watermark_note(self):
        pub = QoSProfile(Reliability.BEST_EFFORT, Durability.VOLATILE, History.KEEP_ALL, 0)
        sub = QoSProfile(Reliability.BEST_EFFORT, Durability.VOLATILE, History.KEEP_LAST, 10)
        warning, = check_vendor_specific(pub, sub, DDSVendor.CYCLONEDDS)
        assert "KEEP_ALL" in warning and "Whc" not in warning

    def test_cyclonedds_low_deadline_warning(self):
        # No Cyclone DDS source states a resolution limit for deadline checks: ddsi_deadline.c
        # schedules a timed event at the instance's deadline.
        pub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_LAST, 1, deadline_ms=5)
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_LAST, 1, deadline_ms=10)
        warnings = check_vendor_specific(pub, sub, DDSVendor.CYCLONEDDS)
        assert not any("5ms" in w or "eadline" in w for w in warnings)

    def test_connext_large_depth_warning(self):
        pub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_LAST, 15000)
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_LAST, 15000)
        warnings = check_vendor_specific(pub, sub, DDSVendor.CONNEXT)
        assert any("Connext" in w and "depth" in w for w in warnings)

    def test_connext_transient_local_warning(self):
        pub = QoSProfile(Reliability.RELIABLE, Durability.TRANSIENT_LOCAL,
                         History.KEEP_LAST, 1)
        sub = QoSProfile(Reliability.RELIABLE, Durability.TRANSIENT_LOCAL,
                         History.KEEP_LAST, 1)
        warnings = check_vendor_specific(pub, sub, DDSVendor.CONNEXT)
        assert any("Connext" in w and "TRANSIENT_LOCAL" in w for w in warnings)

    def test_connext_transient_local_is_writer_held(self):
        pub = QoSProfile(Reliability.RELIABLE, Durability.TRANSIENT_LOCAL, History.KEEP_LAST, 1)
        sub = QoSProfile(Reliability.RELIABLE, Durability.TRANSIENT_LOCAL, History.KEEP_LAST, 1)
        warning, = check_vendor_specific(pub, sub, DDSVendor.CONNEXT)
        assert "DataWriter itself keeps" in warning and "TRANSIENT/PERSISTENT" in warning
        assert "built-in persistence service" not in warning.lower()
        assert "DurabilityService" not in warning
        volatile = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 1)
        assert check_vendor_specific(pub, volatile, DDSVendor.CONNEXT) == []

    def test_vendor_notes_state_what_the_rmw_does(self):
        def notes(vendor, pub, sub=None):
            return " ".join(check_vendor_specific(pub, sub or pub, vendor))
        reliable_one = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 1)
        assert "block" not in notes(DDSVendor.FASTDDS, reliable_one)
        assert "a new sample replaces the previous one" in notes(DDSVendor.FASTDDS, reliable_one)
        latched = QoSProfile(Reliability.RELIABLE, Durability.TRANSIENT_LOCAL, History.KEEP_LAST, 1)
        assert "fastdds shm" not in notes(DDSVendor.FASTDDS, latched)
        deep = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 6000)
        assert "RMW_FASTRTPS_USE_QOS_FROM_XML=1" in notes(DDSVendor.FASTDDS, deep)
        deeper = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 15000)
        assert "Default is 32" not in notes(DDSVendor.CONNEXT, deeper)
        keep_all = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_ALL, 0)
        said = notes(DDSVendor.CONNEXT, keep_all)
        assert "(max_samples)" not in said and "RMW_CONNEXT_ENDPOINT_QOS_OVERRIDE_POLICY" in said
        manual = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE, History.KEEP_LAST, 1,
                            liveliness=Liveliness.MANUAL_BY_TOPIC)
        said = notes(DDSVendor.ZENOH, manual)
        assert "not supported" not in said and "only AUTOMATIC" not in said
        assert "no liveliness-lost or liveliness-changed event" in said

    def test_connext_reliable_keep_all_warning(self):
        pub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_ALL, 0)
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_LAST, 10)
        warnings = check_vendor_specific(pub, sub, DDSVendor.CONNEXT)
        assert any("Connext" in w and "KEEP_ALL" in w for w in warnings)

    def test_auto_vendor_returns_empty(self):
        pub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_ALL, 0)
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_LAST, 10)
        warnings = check_vendor_specific(pub, sub, DDSVendor.AUTO)
        assert len(warnings) == 0

    def test_vendor_warnings_integrated_in_result(self):
        """Vendor warnings must not affect compatibility determination."""
        pub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_LAST, 6000)
        sub = QoSProfile(Reliability.RELIABLE, Durability.VOLATILE,
                         History.KEEP_LAST, 6000)
        result = check_compatibility(pub, sub)
        assert result.compatible is True  # Still compatible
        vendor_warnings = check_vendor_specific(pub, sub, DDSVendor.FASTDDS)
        assert len(vendor_warnings) > 0  # But has vendor-specific advice


class TestLaunchValidatorCompositionScenarios:
    """Tests for multi-node composition, GroupAction, conditions, etc."""

    def _write_launch(self, tmp_path, name, content):
        filepath = tmp_path / name
        filepath.write_text(content)
        return str(filepath)

    def test_group_action_empty(self, tmp_path):
        content = """from launch import LaunchDescription
from launch.actions import GroupAction

def generate_launch_description():
    return LaunchDescription([
        GroupAction(),
    ])
"""
        path = self._write_launch(tmp_path, "grp.launch.py", content)
        issues = validate_file(path)
        # actions has no default at the Humble to Rolling release tags, so
        # building this launch description raises TypeError.
        errors = [i.message for i in issues if i.severity == "error"]
        assert errors == ["GroupAction() has no 'actions' argument; GroupAction requires it, "
                          "so building the launch description raises TypeError."]
        assert not [i for i in issues if i.severity == "warning"]

    def test_group_action_scoped_false_info(self, tmp_path):
        content = """from launch import LaunchDescription
from launch.actions import GroupAction
from launch_ros.actions import Node

def generate_launch_description():
    return LaunchDescription([
        GroupAction(
            scoped=False,
            actions=[
                Node(package='a', executable='b', name='c', output='screen'),
            ],
        ),
    ])
"""
        path = self._write_launch(tmp_path, "scoped.launch.py", content)
        issues = validate_file(path)
        infos = [i for i in issues if i.severity == "info"]
        assert any("scoped=False" in i.message for i in infos)

    def test_if_condition_hardcoded_true(self, tmp_path):
        content = """from launch import LaunchDescription
from launch.conditions import IfCondition

def generate_launch_description():
    return LaunchDescription([])

x = IfCondition('true')
"""
        path = self._write_launch(tmp_path, "cond.launch.py", content)
        issues = validate_file(path)
        warnings = [i for i in issues if i.severity == "warning"]
        assert any("hardcoded" in i.message.lower() for i in warnings)

    def test_unless_condition_hardcoded_false(self, tmp_path):
        content = """from launch import LaunchDescription
from launch.conditions import UnlessCondition

def generate_launch_description():
    return LaunchDescription([])

x = UnlessCondition('false')
"""
        path = self._write_launch(tmp_path, "ucond.launch.py", content)
        issues = validate_file(path)
        warnings = [i for i in issues if i.severity == "warning"]
        assert any("hardcoded" in i.message.lower() for i in warnings)

    def test_composable_node_bad_plugin_format(self, tmp_path):
        content = """from launch import LaunchDescription
from launch_ros.actions import ComposableNodeContainer
from launch_ros.descriptions import ComposableNode

def generate_launch_description():
    return LaunchDescription([
        ComposableNodeContainer(
            name='container',
            namespace='',
            package='rclcpp_components',
            executable='component_container',
            composable_node_descriptions=[
                ComposableNode(
                    package='my_pkg',
                    plugin='BadPluginNoNamespace',
                    name='my_node',
                ),
            ],
            output='screen',
        ),
    ])
"""
        path = self._write_launch(tmp_path, "bad_plugin.launch.py", content)
        issues = validate_file(path)
        warnings = [i for i in issues if i.severity == "warning"]
        assert any(
            "::" in i.message and "plugin" in i.message.lower()
            for i in warnings
        )

    def test_composable_node_missing_package(self, tmp_path):
        content = """from launch import LaunchDescription
from launch_ros.descriptions import ComposableNode

def generate_launch_description():
    return LaunchDescription([
        ComposableNode(
            plugin='my_pkg::MyNode',
            name='my_node',
        ),
    ])
"""
        path = self._write_launch(tmp_path, "no_pkg.launch.py", content)
        issues = validate_file(path)
        errors = [i for i in issues if i.severity == "error"]
        assert any("package" in i.message.lower() for i in errors)

    def test_empty_composable_descriptions(self, tmp_path):
        content = """from launch import LaunchDescription
from launch_ros.actions import ComposableNodeContainer

def generate_launch_description():
    return LaunchDescription([
        ComposableNodeContainer(
            name='container',
            namespace='',
            package='rclcpp_components',
            executable='component_container',
            composable_node_descriptions=[],
            output='screen',
        ),
    ])
"""
        path = self._write_launch(tmp_path, "empty_comp.launch.py", content)
        issues = validate_file(path)
        warnings = [i for i in issues if i.severity == "warning"]
        assert any("empty" in i.message.lower() for i in warnings)

    def test_container_no_composable_descriptions_info(self, tmp_path):
        content = """from launch import LaunchDescription
from launch_ros.actions import ComposableNodeContainer

def generate_launch_description():
    return LaunchDescription([
        ComposableNodeContainer(
            name='container',
            namespace='',
            package='rclcpp_components',
            executable='component_container',
            output='screen',
        ),
    ])
"""
        path = self._write_launch(tmp_path, "no_desc.launch.py", content)
        issues = validate_file(path)
        infos = [i for i in issues if i.severity == "info"]
        assert any("composable_node_descriptions" in i.message.lower()
                   or "LoadComposableNodes" in i.message for i in infos)

    def test_circular_include_detected(self, tmp_path):
        launch_name = "self_include.launch.py"
        content = f"""from launch import LaunchDescription
from launch.actions import IncludeLaunchDescription
from launch.launch_description_sources import PythonLaunchDescriptionSource

def generate_launch_description():
    return LaunchDescription([
        IncludeLaunchDescription(
            PythonLaunchDescriptionSource({str(tmp_path / launch_name)!r})
        ),
    ])
"""
        path = self._write_launch(tmp_path, launch_name, content)
        issues = validate_file(path)
        errors = [i for i in issues if i.severity == "error"]
        assert any("Circular" in i.message for i in errors)

    def test_push_ros_namespace_empty(self, tmp_path):
        content = """from launch import LaunchDescription
from launch_ros.actions import PushRosNamespace

def generate_launch_description():
    return LaunchDescription([
        PushRosNamespace(''),
    ])
"""
        path = self._write_launch(tmp_path, "ns.launch.py", content)
        issues = validate_file(path)
        warnings = [i for i in issues if i.severity == "warning"]
        assert any("empty namespace" in i.message.lower() for i in warnings)

    def test_if_condition_no_argument_error(self, tmp_path):
        content = """from launch import LaunchDescription
from launch.conditions import IfCondition

def generate_launch_description():
    return LaunchDescription([])

x = IfCondition()
"""
        path = self._write_launch(tmp_path, "no_arg_cond.launch.py", content)
        issues = validate_file(path)
        errors = [i for i in issues if i.severity == "error"]
        assert any("without a condition" in i.message for i in errors)

    def test_push_ros_namespace_no_argument_error(self, tmp_path):
        content = """from launch import LaunchDescription
from launch_ros.actions import PushRosNamespace

def generate_launch_description():
    return LaunchDescription([
        PushRosNamespace(),
    ])
"""
        path = self._write_launch(tmp_path, "ns_noarg.launch.py", content)
        issues = validate_file(path)
        errors = [i for i in issues if i.severity == "error"]
        assert any("PushRosNamespace" in i.message for i in errors)


class TestDDSVendorCLI:
    """Test DDS vendor CLI integration."""

    def test_cli_fastdds_vendor(self):
        import subprocess
        script = os.path.join(os.path.dirname(__file__), "..", "scripts", "qos_checker.py")
        result = subprocess.run(
            [sys.executable, script,
             "--pub", "reliable,volatile,keep_last,6000",
             "--sub", "reliable,volatile,keep_last,6000",
             "--dds-vendor", "fastdds"],
            capture_output=True, text=True,
        )
        assert result.returncode == 0
        assert "DDS Vendor Warnings" in result.stdout

    def test_cli_json_with_vendor(self):
        import json
        import subprocess
        script = os.path.join(os.path.dirname(__file__), "..", "scripts", "qos_checker.py")
        result = subprocess.run(
            [sys.executable, script,
             "--pub", "reliable,volatile,keep_last,6000",
             "--sub", "reliable,volatile,keep_last,6000",
             "--dds-vendor", "cyclonedds", "--json"],
            capture_output=True, text=True,
        )
        assert result.returncode == 0
        data = json.loads(result.stdout)
        assert "vendor_warnings" in data

    def test_cli_auto_vendor_no_vendor_warnings(self):
        import subprocess
        script = os.path.join(os.path.dirname(__file__), "..", "scripts", "qos_checker.py")
        result = subprocess.run(
            [sys.executable, script,
             "--pub", "reliable,volatile,keep_last,1",
             "--sub", "reliable,volatile,keep_last,1"],
            capture_output=True, text=True,
        )
        assert result.returncode == 0
        assert "DDS Vendor Warnings" not in result.stdout


class TestCrossToolIntegration:
    """Cross-tool validation: package generation → QoS + launch validator."""

    def test_generated_lifecycle_launch_matches_qos_preset(self, tmp_path):
        """Safety heartbeat QoS preset should be compatible with lifecycle node."""
        from qos_checker import PRESETS
        preset = PRESETS["safety_heartbeat"]
        result = check_compatibility(preset["pub"], preset["sub"])
        assert result.compatible is True

        # Generate a lifecycle package that would use this QoS
        create_cpp_package("heartbeat_node", tmp_path, component=True)
        launch = str(tmp_path / "heartbeat_node" / "launch" / "bringup.launch.py")
        issues = validate_file(launch)
        errors = [i for i in issues if i.severity == "error"]
        assert len(errors) == 0

    def test_all_qos_presets_are_self_compatible(self):
        """Sanity check: every built-in QoS preset must be self-compatible."""
        from qos_checker import PRESETS
        for name, profiles in PRESETS.items():
            result = check_compatibility(profiles["pub"], profiles["sub"])
            assert result.compatible, f"Preset '{name}' is not self-compatible"

    def test_vendor_warnings_for_all_presets(self):
        """Vendor check must not crash for any preset + any vendor."""
        from qos_checker import PRESETS
        vendors = [DDSVendor.FASTDDS, DDSVendor.CYCLONEDDS, DDSVendor.CONNEXT]
        for name, profiles in PRESETS.items():
            for vendor in vendors:
                # Must not raise
                warnings = check_vendor_specific(
                    profiles["pub"], profiles["sub"], vendor)
                assert isinstance(warnings, list)


class TestHardwareInterfacePackage:
    """ros2_control hardware_interface package generation."""

    def test_creates_expected_structure(self, tmp_path):
        create_hardware_interface_package("my_arm_hw", tmp_path)
        pkg = tmp_path / "my_arm_hw"
        assert (pkg / "CMakeLists.txt").exists()
        assert (pkg / "package.xml").exists()
        assert (pkg / "include" / "my_arm_hw" / "my_arm_hw_hardware.hpp").exists()
        assert (pkg / "src" / "my_arm_hw_hardware.cpp").exists()
        assert (pkg / "my_arm_hw_plugin.xml").exists()
        assert (pkg / "config" / "my_arm_hw.ros2_control.xacro").exists()
        assert (pkg / "config" / "controllers.yaml").exists()
        assert (pkg / "test" / "test_my_arm_hw.cpp").exists()
        assert (pkg / "README.md").exists()

    def test_cmake_has_hw_interface_deps(self, tmp_path):
        create_hardware_interface_package("hw_test", tmp_path)
        cmake = (tmp_path / "hw_test" / "CMakeLists.txt").read_text(encoding="utf-8")
        assert "find_package(hardware_interface REQUIRED)" in cmake
        assert "find_package(pluginlib REQUIRED)" in cmake
        assert "pluginlib_export_plugin_description_file" in cmake
        # The hardware component API is probed by compiling a sub-project, not by version.
        assert "try_compile(HW_API_PROBE_COMPILED" in cmake
        assert "cmake/hw_api_probe" in cmake
        assert "HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES" in cmake
        assert "set(CMAKE_CXX_STANDARD 17)" in cmake
        probe = tmp_path / "hw_test" / "cmake" / "hw_api_probe"
        assert "project(HardwareApiProbe LANGUAGES C CXX)" in (probe / "CMakeLists.txt").read_text(encoding="utf-8")
        assert "on_export_state_interfaces() override" in (probe / "main.cpp").read_text(encoding="utf-8")

    def test_header_has_system_interface(self, tmp_path):
        create_hardware_interface_package("hw_test", tmp_path)
        hpp = (tmp_path / "hw_test" / "include" / "hw_test"
               / "hw_test_hardware.hpp").read_text(encoding="utf-8")
        assert "SystemInterface" in hpp
        assert "on_init" in hpp
        assert "on_configure" in hpp
        # Manual export only on the Humble path; the framework-managed path caches handles.
        legacy = hpp.split("#ifndef HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES", 1)[1].split("#endif", 1)[0]
        assert "export_state_interfaces" in legacy
        assert "export_command_interfaces" in legacy
        modern = hpp.split("#ifdef HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES", 1)[1].split("#endif", 1)[0]
        assert "position_commands_" in modern and "missed_state_updates_" in modern
        assert "read(" in hpp
        assert "write(" in hpp

    def test_source_has_pluginlib_export(self, tmp_path):
        create_hardware_interface_package("hw_test", tmp_path)
        cpp = (tmp_path / "hw_test" / "src"
               / "hw_test_hardware.cpp").read_text(encoding="utf-8")
        assert "PLUGINLIB_EXPORT_CLASS" in cpp
        assert "HW_IF_POSITION" in cpp
        assert "HW_IF_VELOCITY" in cpp

    def test_plugin_xml_valid(self, tmp_path):
        import xml.etree.ElementTree as ET
        create_hardware_interface_package("hw_test", tmp_path)
        tree = ET.parse(tmp_path / "hw_test" / "hw_test_plugin.xml")
        root = tree.getroot()
        cls = root.find("class")
        assert cls is not None
        assert "SystemInterface" in cls.attrib["base_class_type"]

    def test_xacro_has_plugin(self, tmp_path):
        create_hardware_interface_package("hw_test", tmp_path)
        xacro = (tmp_path / "hw_test" / "config"
                 / "hw_test.ros2_control.xacro").read_text(encoding="utf-8")
        assert "ros2_control" in xacro
        assert "hw_test/HwTestHardware" in xacro

    def test_package_xml_deps(self, tmp_path):
        import xml.etree.ElementTree as ET
        create_hardware_interface_package("hw_test", tmp_path)
        tree = ET.parse(tmp_path / "hw_test" / "package.xml")
        root = tree.getroot()
        deps = [d.text for d in root.findall("depend")]
        assert "hardware_interface" in deps
        assert "pluginlib" in deps
        assert "rclcpp" in deps


class TestFleetLaunchGeneration:
    """Multi-robot fleet launch file generation."""

    def test_fleet_launch_creates_file(self, tmp_path):
        content = _generate_fleet_launch("my_robot", 3)
        path = tmp_path / "fleet.launch.py"
        path.write_text(content)
        issues = validate_file(str(path))
        errors = [i for i in issues if i.severity == "error"]
        assert len(errors) == 0

    def test_fleet_launch_has_robot_namespaces(self, tmp_path):
        content = _generate_fleet_launch("my_robot", 3)
        assert "robot_1" in content
        assert "robot_2" in content
        assert "robot_3" in content
        assert "PushRosNamespace" in content
        assert "GroupAction" in content

    def test_fleet_launch_lifecycle(self, tmp_path):
        content = _generate_fleet_launch("my_robot", 2, lifecycle=True)
        assert "LifecycleNode" in content
        assert "robot_1" in content
        assert "robot_2" in content

    def test_fleet_launch_standard(self, tmp_path):
        content = _generate_fleet_launch("my_robot", 2, lifecycle=False)
        assert "Node(" in content
        assert "LifecycleNode" not in content

    def test_fleet_cli_integration(self, tmp_path):
        import subprocess
        script = os.path.join(os.path.dirname(__file__), "..",
                              "scripts", "create_package.py")
        result = subprocess.run(
            [sys.executable, script, "fleet_bot", "--type", "cpp",
             "--dest", str(tmp_path), "--robots", "3"],
            capture_output=True, text=True,
        )
        assert result.returncode == 0
        fleet_launch = tmp_path / "fleet_bot" / "launch" / "fleet.launch.py"
        assert fleet_launch.exists()
        content = fleet_launch.read_text(encoding="utf-8")
        assert "robot_1" in content
        assert "robot_2" in content
        assert "robot_3" in content

    def test_fleet_launch_passes_validator(self, tmp_path):
        content = _generate_fleet_launch("test_bot", 4)
        path = tmp_path / "fleet.launch.py"
        path.write_text(content)
        issues = validate_file(str(path))
        errors = [i for i in issues if i.severity == "error"]
        assert len(errors) == 0


class TestSROS2SecurityEnclave:
    """SROS2 security enclave scaffolding."""

    def test_creates_security_files(self, tmp_path):
        (tmp_path / "my_robot").mkdir()
        _generate_sros2_enclave("my_robot", tmp_path)
        sec = tmp_path / "my_robot" / "security"
        assert (sec / "policies.xml").exists()
        assert (sec / "governance.xml").exists()
        assert (sec / "README.md").exists()
        assert (sec / "enclaves" / "my_robot").exists()

    def test_policies_xml_valid(self, tmp_path):
        import xml.etree.ElementTree as ET
        (tmp_path / "secure_bot").mkdir()
        _generate_sros2_enclave("secure_bot", tmp_path)
        tree = ET.parse(
            tmp_path / "secure_bot" / "security" / "policies.xml")
        root = tree.getroot()
        assert root.tag == "policy"
        enclaves = root.find("enclaves")
        assert enclaves is not None

    def test_governance_xml_valid(self, tmp_path):
        import xml.etree.ElementTree as ET
        (tmp_path / "secure_bot").mkdir()
        _generate_sros2_enclave("secure_bot", tmp_path)
        tree = ET.parse(
            tmp_path / "secure_bot" / "security" / "governance.xml")
        root = tree.getroot()
        assert root.tag == "dds"

    def test_sros2_cli_integration(self, tmp_path):
        import subprocess
        script = os.path.join(os.path.dirname(__file__), "..",
                              "scripts", "create_package.py")
        result = subprocess.run(
            [sys.executable, script, "sec_robot", "--type", "cpp",
             "--dest", str(tmp_path), "--sros2"],
            capture_output=True, text=True,
        )
        assert result.returncode == 0
        sec = tmp_path / "sec_robot" / "security"
        assert (sec / "policies.xml").exists()
        assert (sec / "governance.xml").exists()

    def test_readme_has_instructions(self, tmp_path):
        (tmp_path / "my_robot").mkdir()
        _generate_sros2_enclave("my_robot", tmp_path)
        readme = (tmp_path / "my_robot" / "security" / "README.md").read_text(encoding="utf-8")
        assert "create_keystore" in readme
        assert "create_enclave" in readme
        assert "ROS_SECURITY_ENABLE" in readme

    SROS2_VARIANTS = {
        "python": ("--type", "python"),
        "python_lifecycle_robots3": ("--type", "python", "--lifecycle", "--robots", "3"),
        "cpp": ("--type", "cpp"),
        "cpp_component_robots2": ("--type", "cpp", "--component", "--robots", "2"),
    }

    @staticmethod
    def _generate_secure(tmp_path, variant):
        import subprocess
        script = os.path.join(os.path.dirname(__file__), "..", "scripts", "create_package.py")
        result = subprocess.run(
            [sys.executable, "-B", script, "sec_bot", "--dest", str(tmp_path), "--sros2",
             *TestSROS2SecurityEnclave.SROS2_VARIANTS[variant]],
            capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stderr
        return tmp_path / "sec_bot"

    @staticmethod
    def _policy_enclaves(pkg):
        import xml.etree.ElementTree as ET
        root = ET.parse(pkg / "security" / "policies.xml").getroot()
        return [e.get("path") for e in root.find("enclaves").findall("enclave")]

    @staticmethod
    def _launched_nodes(pkg):
        """(launch file, node name, --enclave value, override value) per launched node."""
        found = []
        for path in sorted((pkg / "launch").glob("*.launch.py")):
            for call in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if not (isinstance(call, ast.Call) and getattr(call.func, "id", "") in ("Node", "LifecycleNode")):
                    continue
                kwargs = {kw.arg: ast.literal_eval(kw.value) for kw in call.keywords
                          if kw.arg in ("name", "ros_arguments", "additional_env")}
                ros_arguments = kwargs.get("ros_arguments", [])
                enclave = ros_arguments[ros_arguments.index("--enclave") + 1] if "--enclave" in ros_arguments else None
                override = kwargs.get("additional_env", {}).get("ROS_SECURITY_ENCLAVE_OVERRIDE")
                found.append((path.name, kwargs["name"], enclave, override))
        return found

    @staticmethod
    def _readme_commands(pkg):
        import shlex
        from tests.doc_fences import fences
        commands = []
        for fence in fences("bash", files=["README.md"], references=pkg / "security"):
            for line in fence.code.splitlines():
                if line.strip() and not line.lstrip().startswith("#"):
                    commands.append(shlex.split(line))
        return commands

    @pytest.mark.parametrize("variant", sorted(SROS2_VARIANTS))
    def test_launch_nodes_select_distinct_enclaves(self, tmp_path, variant):
        pkg = self._generate_secure(tmp_path, variant)
        enclaves = self._policy_enclaves(pkg)
        nodes = self._launched_nodes(pkg)
        robots = int(self.SROS2_VARIANTS[variant][-1]) if "--robots" in self.SROS2_VARIANTS[variant] else 0
        assert len(nodes) == 1 + robots
        for launch_file, name, enclave, override in nodes:
            assert enclave is not None and enclave == override, (launch_file, name)
            assert enclave in enclaves, (launch_file, name)
        node_enclaves = [enclave for _, _, enclave, _ in nodes]
        assert len(set(node_enclaves)) == len(node_enclaves)
        # Exactly one policy enclave is left for the launch process, and none
        # for a test observer: those permissions belong to the tests only.
        assert len(set(enclaves) - set(node_enclaves)) == 1
        assert len(enclaves) == len(set(enclaves))
        assert not any(path.startswith("/observer") for path in enclaves)
        assert (pkg / "security" / "enclaves" / "sec_bot").is_dir()

    @pytest.mark.parametrize("variant", sorted(SROS2_VARIANTS))
    def test_readme_runs_launch_with_launch_enclave(self, tmp_path, variant):
        pkg = self._generate_secure(tmp_path, variant)
        enclaves = self._policy_enclaves(pkg)
        node_enclaves = {enclave for _, _, enclave, _ in self._launched_nodes(pkg)}
        (launch_enclave,) = set(enclaves) - node_enclaves
        commands = self._readme_commands(pkg)
        launches = [c for c in commands if "ros2" in c and c[c.index("ros2") + 1] == "launch"]
        assert sorted(c[-1] for c in launches) == sorted(p.name for p in (pkg / "launch").glob("*.launch.py"))
        for command in launches:
            assert command[:command.index("ros2")] == [f"ROS_SECURITY_ENCLAVE_OVERRIDE={launch_enclave}"]
            assert command[command.index("ros2") + 2] == "sec_bot"
        # The keystore gets this governance before create_keystore signs one,
        # and generate_artifacts reads the generated policy file.
        order = [" ".join(c[:3]) for c in commands]
        copy = next(i for i, c in enumerate(commands) if c[:2] == ["cp", "security/governance.xml"])
        create = order.index("ros2 security create_keystore")
        generate = order.index("ros2 security generate_artifacts")
        assert copy < create < generate < commands.index(launches[0])
        artifacts = commands[generate]
        assert (pkg / artifacts[artifacts.index("-p") + 1]).is_file()
        keystore = artifacts[artifacts.index("-k") + 1]
        assert ["export", f"ROS_SECURITY_KEYSTORE={keystore}"] in commands
        assert ["export", "ROS_SECURITY_ENABLE=true"] in commands
        assert ["export", "ROS_SECURITY_STRATEGY=Enforce"] in commands
        assert not any("ROS_SECURITY_ENCLAVE_OVERRIDE" in word for c in commands if c[0] in ("export", "unset")
                       for word in c)
        readme = (pkg / "security" / "README.md").read_text(encoding="utf-8")
        bullets = [b for b in readme.split("\n- ")]
        assert any("ROS_DOMAIN_ID" in b and "generate_artifacts" in b for b in bullets)
        assert any("governance.p7s" in b and "create_keystore" in b for b in bullets)
        if "--component" in self.SROS2_VARIANTS[variant]:
            container = [c for c in bullets if "component_container" in c]
            assert container and any(f"--enclave {e}`" in container[0] for e in node_enclaves)

    @pytest.mark.parametrize("variant", sorted(SROS2_VARIANTS))
    def test_readme_allow_all_alternative_creates_every_selected_enclave(self, tmp_path, variant):
        import re
        import subprocess
        pkg = self._generate_secure(tmp_path, variant)
        readme = (pkg / "security" / "README.md").read_text(encoding="utf-8")
        (bullet,) = [b for b in readme.split("\n- ") if "ros2 security create_enclave" in b]
        (command,) = [c for c in re.findall(r"`([^`]*)`", bullet) if "ros2 security create_enclave" in c]
        # The documented command, run by bash with ros2 replaced by a recorder.
        calls = tmp_path / "calls.txt"
        script = 'ros2() { printf "%s\\n" "$*" >> "$CALLS"; }\nKEYSTORE=/keystore\n' + command + "\n"
        done = subprocess.run(["bash", "-c", script], env={**os.environ, "CALLS": str(calls)},
                              capture_output=True, text=True, timeout=30)
        assert done.returncode == 0, done.stderr
        created = [line.split() for line in calls.read_text(encoding="utf-8").splitlines()]
        assert all(words[:3] == ["security", "create_enclave", "/keystore"] and len(words) == 4
                   for words in created)
        enclaves = [words[3] for words in created]
        # Under Enforce a process whose enclave does not exist fails to start:
        # every enclave a launch file or a README launch line selects is created.
        selected = {enclave for _, _, enclave, _ in self._launched_nodes(pkg)}
        launches = [c for c in self._readme_commands(pkg) if "ros2" in c and c[c.index("ros2") + 1] == "launch"]
        selected |= {word.split("=", 1)[1] for c in launches for word in c[:c.index("ros2")]}
        assert sorted(enclaves) == sorted(set(enclaves)) == sorted(selected) == sorted(self._policy_enclaves(pkg))

    @pytest.mark.parametrize("kind", ["interfaces", "hardware_interface"])
    def test_sros2_rejected_for_interfaces_and_hw(self, tmp_path, kind):
        import subprocess
        script = os.path.join(os.path.dirname(__file__), "..", "scripts", "create_package.py")
        result = subprocess.run([sys.executable, "-B", script, "sec_bot", "--type", kind, "--sros2",
                                 "--dest", str(tmp_path / "ws")], capture_output=True, text=True, timeout=60)
        assert result.returncode == 2
        assert "--sros2" in result.stderr
        assert not (tmp_path / "ws").exists()

    def test_runtime_gate_counts_only_an_explicit_refusal_as_denied(self):
        from tests import check_generated_sros2 as gate
        # A client that could not be created proves nothing when no refusal was logged,
        # and neither does a request that goes unanswered.
        assert gate.classify_change_state(
            {"change_state": {"created": False, "error": "RCLError: could not create client"}})[0] == "INCONCLUSIVE"
        assert gate.classify_change_state(
            {"change_state": {"created": True, "service_ready": True, "response": None}})[0] == "INCONCLUSIVE"
        assert gate.classify_change_state(
            {"change_state": {"created": True, "service_ready": False}})[0] == "INCONCLUSIVE"
        assert gate.classify_change_state(
            {"change_state": {"created": True, "service_ready": True, "response": False}})[0] == "DELIVERED"

    def test_runtime_gate_takes_only_a_security_failure_as_diagnostic(self):
        from tests import check_generated_sros2 as gate
        # rcl logs this at INFO for every secured process, also one that keeps running.
        assert gate.SECURITY_ERROR.search("[sros2_probe_node-1] [INFO] [1797850021.030893981] [rcl]: "
                                          "Found security directory: /tmp/ks/enclaves/sros2_probe/robot_1") is None
        for failure in (
                "[sros2_probe_node-1]   'couldn't find all security files!, at ./src/participant.cpp:274, "
                "at ./src/rcl/node.c:263'",
                "rclpy._rclpy_pybind11.RCLError: error creating node: couldn't find all security files!, "
                "at ./src/participant.cpp:360, at ./src/rcl/node.c:252",
                "[ERROR] [launch]: Caught exception in launch (see debug for traceback): failed to initialize "
                "rcl: SECURITY ERROR: directory '/ks/enclaves/demo/launch' does not exist., "
                "at ./src/rcl/security.c:202"):
            assert gate.SECURITY_ERROR.search(failure) is not None

    def test_runtime_gate_names_the_endpoint_the_rmw_refuses_first(self):
        # rmw_fastrtps creates a client's response DataReader before its
        # request DataWriter, so the refusal the observer sees is the reader's.
        from tests import check_generated_sros2 as gate
        with open(gate.__file__, encoding="utf-8") as handle:
            source = handle.read()
        assert "response\n  DataReader before its request DataWriter" in gate.__doc__
        assert "refuses the request writer" not in source
        assert "refuses to create a local writer the permissions" not in gate.__doc__

    def test_runtime_gate_names_the_release_tags_of_the_versions_it_cites(self):
        # A fact cited at one version per distribution names the rosdistro
        # release tags those versions come from; the ROS images the gate runs
        # in can hold an earlier patch release.
        from tests import check_generated_sros2 as gate
        doc = " ".join(gate.__doc__.split())
        for tag in ("humble/2026-11-23", "jazzy/2026-11-16", "kilted/2026-11-30", "lyrical/2026-12-17"):
            assert tag in doc
        assert "earlier patch release" in doc

    def test_runtime_gate_observer_policy_grants_reads_only(self, tmp_path):
        import xml.etree.ElementTree as ET
        from tests import check_generated_sros2 as gate
        endpoints = {"publish": ["/parameter_events", "/rosout"], "subscribe": [],
                     "reply": ["/observer/get_parameters", "/observer/set_parameters"], "request": []}
        gate.build_observer_policy(endpoints, ["/robot_1/bot_robot_1/get_state"], tmp_path / "observer.xml")
        root = ET.parse(tmp_path / "observer.xml").getroot()
        assert [e.get("path") for e in root.iter("enclave")] == ["/observer"]
        granted = {(group.tag, rule): sorted(item.text for item in group)
                   for group in root.iter() if group.tag in ("topics", "services")
                   for rule in group.attrib}
        assert granted == {("topics", "subscribe"): ["/rosout"],
                           ("topics", "publish"): ["/parameter_events", "/rosout"],
                           ("services", "reply"): ["/observer/get_parameters", "/observer/set_parameters"],
                           ("services", "request"): ["/robot_1/bot_robot_1/get_state"]}
        with pytest.raises(gate.GateFailure):
            gate.build_observer_policy(endpoints, ["/robot_1/bot_robot_1/change_state"], tmp_path / "bad.xml")


class TestQoSEventCallbacksInGeneratedCode:
    """Generated nodes must include QoS event callback infrastructure."""

    def test_cpp_header_has_qos_callbacks(self, tmp_path):
        create_cpp_package("qos_node", tmp_path)
        hpp = (tmp_path / "qos_node" / "include" / "qos_node"
               / "qos_node_node.hpp").read_text(encoding="utf-8")
        assert "on_offered_qos_incompatible" in hpp
        assert "on_requested_qos_incompatible" in hpp
        assert "QOSOfferedIncompatibleQoSInfo" in hpp

    def test_cpp_source_has_qos_implementations(self, tmp_path):
        create_cpp_package("qos_node", tmp_path)
        cpp = (tmp_path / "qos_node" / "src"
               / "qos_node_node.cpp").read_text(encoding="utf-8")
        assert "on_offered_qos_incompatible" in cpp
        assert "on_requested_qos_incompatible" in cpp
        assert "last_policy_kind" in cpp

    def test_python_node_has_qos_event_handler(self, tmp_path):
        create_python_package("py_qos", tmp_path)
        src = (tmp_path / "py_qos" / "py_qos" / "py_qos_node.py").read_text(encoding="utf-8")
        assert "on_qos_event" in src
        # The comment used to name QoSEventHandler(incompatible_qos_callback=...),
        # which no rclpy release accepts. tests/test_qos_event_example.py checks
        # the example itself.
        assert "QoSEventHandler" not in src
        assert "SubscriptionEventCallbacks(incompatible_qos=self.on_qos_event)" in src
        assert "PublisherEventCallbacks(incompatible_qos=self.on_qos_event)" in src
