"""Tests for launch_validator.py - ROS 2 launch file static analysis."""

import ast
import argparse
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from tests.timing import assert_linear, cpu_clock

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "scripts", "launch_validator.py")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import launch_validator
from launch_validator import validate_file, validate_directory, check_raw_patterns, Issue


def run_script(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, SCRIPT, *args],
        capture_output=True, text=True,
    )


def write_launch_file(tmp_path, name: str, content: str) -> str:
    filepath = tmp_path / name
    filepath.write_text(content)
    return str(filepath)


VALID_LAUNCH = """from launch import LaunchDescription
from launch_ros.actions import Node

def generate_launch_description():
    return LaunchDescription([
        Node(
            package='my_robot',
            executable='my_node',
            name='my_node',
            output='screen',
        ),
    ])
"""

MISSING_GENERATE = """from launch import LaunchDescription
from launch_ros.actions import Node

def some_other_function():
    return LaunchDescription([])
"""

MISSING_PACKAGE = """from launch import LaunchDescription
from launch_ros.actions import Node

def generate_launch_description():
    return LaunchDescription([
        Node(
            executable='my_node',
            name='my_node',
        ),
    ])
"""

DUPLICATE_NODES = """from launch import LaunchDescription
from launch_ros.actions import Node

def generate_launch_description():
    return LaunchDescription([
        Node(package='a', executable='n1', name='my_node', output='screen'),
        Node(package='b', executable='n2', name='my_node', output='screen'),
    ])
"""

NAMESPACED_GROUPS = """from launch import LaunchDescription
from launch.actions import GroupAction
from launch_ros.actions import Node, PushRosNamespace

def generate_launch_description():
    return LaunchDescription([
        GroupAction(actions=[
            PushRosNamespace('robot_1'),
            Node(package='a', executable='n', name='driver', output='screen'),
        ]),
        GroupAction(actions=[
            PushRosNamespace('robot_2'),
            Node(package='a', executable='n', name='driver', output='screen'),
        ]),
    ])
"""

DUPLICATE_IN_SAME_GROUP = """from launch import LaunchDescription
from launch.actions import GroupAction
from launch_ros.actions import Node, PushRosNamespace

def generate_launch_description():
    return LaunchDescription([
        GroupAction(actions=[
            PushRosNamespace('robot_1'),
            Node(package='a', executable='n1', name='driver', output='screen'),
            Node(package='b', executable='n2', name='driver', output='screen'),
        ]),
    ])
"""

VARIABLE_ACTIONS_GROUPS = """from launch import LaunchDescription
from launch.actions import GroupAction
from launch_ros.actions import Node, PushRosNamespace

def generate_launch_description():
    g1 = [
        PushRosNamespace('robot_1'),
        Node(package='a', executable='n', name='driver', output='screen'),
    ]
    g2 = [
        PushRosNamespace('robot_2'),
        Node(package='a', executable='n', name='driver', output='screen'),
    ]
    return LaunchDescription([
        GroupAction(actions=g1),
        GroupAction(actions=g2),
    ])
"""

DUPLICATE_IN_VARIABLE_ACTIONS = """from launch import LaunchDescription
from launch.actions import GroupAction
from launch_ros.actions import Node, PushRosNamespace

def generate_launch_description():
    g1 = [
        PushRosNamespace('robot_1'),
        Node(package='a', executable='n1', name='driver', output='screen'),
        Node(package='b', executable='n2', name='driver', output='screen'),
    ]
    return LaunchDescription([GroupAction(actions=g1)])
"""

NODE_BEFORE_PUSH = """from launch import LaunchDescription
from launch.actions import GroupAction
from launch_ros.actions import Node, PushRosNamespace

def generate_launch_description():
    return LaunchDescription([
        Node(package='a', executable='n', name='driver', output='screen'),
        GroupAction(actions=[
            Node(package='b', executable='n', name='driver', output='screen'),
            PushRosNamespace('late_ns'),
        ]),
    ])
"""

CONDITIONAL_NODES = """from launch import LaunchDescription
from launch.conditions import IfCondition, UnlessCondition
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node

def generate_launch_description():
    use_sim = LaunchConfiguration('use_sim')
    return LaunchDescription([
        Node(package='sim', executable='sim_driver', name='driver',
             output='screen', condition=IfCondition(use_sim)),
        Node(package='real', executable='real_driver', name='driver',
             output='screen', condition=UnlessCondition(use_sim)),
    ])
"""

CONDITIONAL_DIFFERENT_CONFIGS = """from launch import LaunchDescription
from launch.conditions import IfCondition
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node

def generate_launch_description():
    return LaunchDescription([
        Node(package='a', executable='n1', name='driver', output='screen',
             condition=IfCondition(LaunchConfiguration('use_a'))),
        Node(package='b', executable='n2', name='driver', output='screen',
             condition=IfCondition(LaunchConfiguration('use_b'))),
    ])
"""

CONDITIONAL_IDENTICAL_CONFIGS = """from launch import LaunchDescription
from launch.conditions import IfCondition
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node

def generate_launch_description():
    return LaunchDescription([
        Node(package='a', executable='n1', name='driver', output='screen',
             condition=IfCondition(LaunchConfiguration('use_sim'))),
        Node(package='b', executable='n2', name='driver', output='screen',
             condition=IfCondition(LaunchConfiguration('use_sim'))),
    ])
"""

MIXED_CONDITIONAL_UNCONDITIONAL = """from launch import LaunchDescription
from launch.conditions import IfCondition
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node

def generate_launch_description():
    return LaunchDescription([
        Node(package='a', executable='n1', name='driver', output='screen'),
        Node(package='b', executable='n2', name='driver', output='screen',
             condition=IfCondition(LaunchConfiguration('extra'))),
    ])
"""

DYNAMIC_GROUP_NAMESPACE = """from launch import LaunchDescription
from launch.actions import GroupAction
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node, PushRosNamespace

def generate_launch_description():
    return LaunchDescription([
        GroupAction(actions=[
            PushRosNamespace(LaunchConfiguration('ns')),
            Node(package='a', executable='n', name='driver', output='screen'),
        ]),
        Node(package='b', executable='n', name='driver', output='screen'),
    ])
"""

DEPRECATED_KEYWORDS = """from launch import LaunchDescription
from launch_ros.actions import Node

def generate_launch_description():
    return LaunchDescription([
        Node(
            package='my_robot',
            node_executable='my_node',
            node_name='my_node',
            node_namespace='/ns',
        ),
    ])
"""

HARDCODED_PATH = """from launch import LaunchDescription
from launch_ros.actions import Node

def generate_launch_description():
    config = '/home/user/catkin_ws/config/params.yaml'
    return LaunchDescription([
        Node(
            package='my_robot',
            executable='my_node',
            name='my_node',
            parameters=[config],
            output='screen',
        ),
    ])
"""

WITH_SLEEP = """from launch import LaunchDescription
from launch_ros.actions import Node
import time

def generate_launch_description():
    time.sleep(2)
    return LaunchDescription([
        Node(package='a', executable='n', name='n', output='screen'),
    ])
"""

WITH_SUPPRESSION = """from launch import LaunchDescription
from launch_ros.actions import Node

def generate_launch_description():
    return LaunchDescription([
        Node(  # noqa
            package='my_pkg',
            name='my_node',
        ),
    ])
"""

HARDCODED_EXECUTABLE = """from launch import LaunchDescription
from launch_ros.actions import Node

def generate_launch_description():
    return LaunchDescription([
        Node(
            package='my_robot',
            executable='/usr/bin/listener',
            name='my_node',
            output='screen',
        ),
    ])
"""

DUPLICATE_NODES_DEPRECATED = """from launch import LaunchDescription
from launch_ros.actions import Node

def generate_launch_description():
    return LaunchDescription([
        Node(package='a', node_executable='talker', node_name='my_node'),
        Node(package='b', executable='listener', name='my_node'),
    ])
"""

COMPOSABLE_MISSING_PLUGIN = """from launch import LaunchDescription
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
                    name='my_node',
                ),
            ],
            output='screen',
        ),
    ])
"""

MISSING_OUTPUT = """from launch import LaunchDescription
from launch_ros.actions import Node

def generate_launch_description():
    return LaunchDescription([
        Node(
            package='my_robot',
            executable='my_node',
            name='my_node',
        ),
    ])
"""

DECLARE_ARG_NO_DESC = """from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument

def generate_launch_description():
    return LaunchDescription([
        DeclareLaunchArgument('use_sim_time'),
    ])
"""

SYNTAX_ERROR_LAUNCH = """from launch import LaunchDescription

def generate_launch_description(
    # Missing closing paren
"""


class TestValidateFile:
    def test_valid_file_no_errors(self, tmp_path):
        path = write_launch_file(tmp_path, "good.launch.py", VALID_LAUNCH)
        issues = validate_file(path)
        errors = [i for i in issues if i.severity == "error"]
        assert len(errors) == 0

    def test_missing_generate_function(self, tmp_path):
        path = write_launch_file(tmp_path, "bad.launch.py", MISSING_GENERATE)
        issues = validate_file(path)
        errors = [i for i in issues if i.severity == "error"]
        assert any("generate_launch_description" in i.message for i in errors)

    def test_missing_package_arg(self, tmp_path):
        # package is Optional in launch_ros: without it launch runs the
        # executable through PATH. That is worth a note, not an error.
        path = write_launch_file(tmp_path, "bad.launch.py", MISSING_PACKAGE)
        issues = validate_file(path)
        assert not [i for i in issues if i.severity == "error"]
        infos = [i.message for i in issues if i.severity == "info" and "'package'" in i.message]
        assert infos == ["Node() has no 'package': launch runs 'my_node' through PATH; "
                         "executables installed to lib/<package> are found only with package=."]

    def test_missing_executable_is_still_an_error(self, tmp_path):
        content = MISSING_PACKAGE.replace("executable='my_node',", "package='my_pkg',")
        path = write_launch_file(tmp_path, "bad.launch.py", content)
        errors = [i.message for i in validate_file(path) if i.severity == "error"]
        assert errors == ["Node() missing required 'executable' argument"]

    def test_duplicate_node_names(self, tmp_path):
        path = write_launch_file(tmp_path, "dup.launch.py", DUPLICATE_NODES)
        issues = validate_file(path)
        errors = [i for i in issues if i.severity == "error"]
        assert any("Duplicate" in i.message for i in errors)

    def test_same_name_in_different_group_namespaces_ok(self, tmp_path):
        path = write_launch_file(tmp_path, "fleet.launch.py",
                                 NAMESPACED_GROUPS)
        issues = validate_file(path)
        assert not any("Duplicate" in i.message for i in issues)

    def test_duplicate_within_same_group_namespace(self, tmp_path):
        path = write_launch_file(tmp_path, "dup_group.launch.py",
                                 DUPLICATE_IN_SAME_GROUP)
        issues = validate_file(path)
        errors = [i for i in issues if i.severity == "error"]
        assert any("Duplicate" in i.message and "robot_1" in i.message
                   for i in errors)

    def test_variable_actions_lists_not_flagged_as_duplicates(self, tmp_path):
        # actions passed as a variable (not an inline list literal) must get
        # the same PushRosNamespace scoping as inline lists
        path = write_launch_file(tmp_path, "var_fleet.launch.py",
                                 VARIABLE_ACTIONS_GROUPS)
        issues = validate_file(path)
        assert not any("Duplicate" in i.message for i in issues)

    def test_duplicate_within_variable_actions_list(self, tmp_path):
        path = write_launch_file(tmp_path, "var_dup.launch.py",
                                 DUPLICATE_IN_VARIABLE_ACTIONS)
        issues = validate_file(path)
        errors = [i for i in issues if i.severity == "error"]
        assert any("Duplicate" in i.message and "robot_1" in i.message
                   for i in errors)

    def test_push_only_scopes_following_actions(self, tmp_path):
        # launch runtime applies PushRosNamespace to actions AFTER it in the
        # list; a node before the push stays in the root namespace and does
        # collide with a root-namespace node outside the group
        path = write_launch_file(tmp_path, "order.launch.py",
                                 NODE_BEFORE_PUSH)
        issues = validate_file(path)
        errors = [i for i in issues if i.severity == "error"]
        assert any("Duplicate" in i.message for i in errors)

    def test_conditional_nodes_not_flagged_as_duplicates(self, tmp_path):
        path = write_launch_file(tmp_path, "cond.launch.py",
                                 CONDITIONAL_NODES)
        issues = validate_file(path)
        assert not any("Duplicate" in i.message for i in issues)

    def test_different_conditions_warn_not_error(self, tmp_path):
        # IfCondition(use_a) / IfCondition(use_b) can both be true, but that
        # cannot be proven statically: warning, not error (exit stays 0)
        path = write_launch_file(tmp_path, "diff_cond.launch.py",
                                 CONDITIONAL_DIFFERENT_CONFIGS)
        issues = validate_file(path)
        dups = [i for i in issues if "Duplicate" in i.message]
        assert len(dups) == 1
        assert dups[0].severity == "warning"

    def test_identical_conditions_are_error(self, tmp_path):
        # Both nodes launch together whenever use_sim is true
        path = write_launch_file(tmp_path, "same_cond.launch.py",
                                 CONDITIONAL_IDENTICAL_CONFIGS)
        issues = validate_file(path)
        dups = [i for i in issues if "Duplicate" in i.message]
        assert len(dups) == 1
        assert dups[0].severity == "error"

    def test_mixed_conditional_unconditional_warns(self, tmp_path):
        path = write_launch_file(tmp_path, "mixed_cond.launch.py",
                                 MIXED_CONDITIONAL_UNCONDITIONAL)
        issues = validate_file(path)
        dups = [i for i in issues if "Duplicate" in i.message]
        assert len(dups) == 1
        assert dups[0].severity == "warning"

    @pytest.mark.parametrize("condition", ["IfCondition", "UnlessCondition"])
    def test_condition_given_an_argument_name_as_text_is_error(self, tmp_path, condition):
        # launch evaluates the text itself; only true/false/1/0 are accepted.
        path = write_launch_file(tmp_path, "literal.launch.py", CONDITIONAL_NODES.replace(
            "condition=IfCondition(use_sim)", f"condition={condition}('use_sim')"))
        issue, = [i for i in validate_file(path) if "use_sim')" in i.message and "text" in i.message]
        assert issue.severity == "error"
        assert f"{condition}(LaunchConfiguration('use_sim'))" in issue.message

    @pytest.mark.parametrize("literal,severity", [
        ("true", "warning"), ("False", "warning"), ("1", "warning"), ("0", "warning")])
    def test_condition_given_a_boolean_literal_stays_a_warning(self, tmp_path, literal, severity):
        path = write_launch_file(tmp_path, "constant.launch.py", CONDITIONAL_NODES.replace(
            "condition=IfCondition(use_sim)", f"condition=IfCondition('{literal}')"))
        issue, = [i for i in validate_file(path) if "hardcoded string" in i.message]
        assert issue.severity == severity

    @pytest.mark.parametrize("argument", [
        "use_sim", "LaunchConfiguration('use_sim')", "PythonExpression(['not ', use_sim])",
        "'$(var use_sim)'", "'use sim'", "''", "predicate_expression=use_sim"])
    def test_condition_that_is_not_a_bare_word_is_not_an_error(self, tmp_path, argument):
        path = write_launch_file(tmp_path, "other.launch.py", CONDITIONAL_NODES.replace(
            "condition=IfCondition(use_sim)", f"condition=IfCondition({argument})"))
        assert not [i for i in validate_file(path) if i.severity == "error"]

    def test_dynamic_group_namespace_skips_duplicate_check(self, tmp_path):
        path = write_launch_file(tmp_path, "dyn.launch.py",
                                 DYNAMIC_GROUP_NAMESPACE)
        issues = validate_file(path)
        assert not any("Duplicate" in i.message for i in issues)

    def test_deprecated_keywords_warned(self, tmp_path):
        path = write_launch_file(tmp_path, "dep.launch.py", DEPRECATED_KEYWORDS)
        issues = validate_file(path)
        warnings = [i for i in issues if i.severity == "warning"]
        assert any("deprecated" in i.message.lower() for i in warnings)

    def test_hardcoded_path_warned(self, tmp_path):
        path = write_launch_file(tmp_path, "hard.launch.py", HARDCODED_PATH)
        issues = validate_file(path)
        warnings = [i for i in issues if i.severity == "warning"]
        assert any("Hardcoded" in i.message for i in warnings)

    def test_hardcoded_executable_path_warned(self, tmp_path):
        path = write_launch_file(tmp_path, "exec.launch.py",
                                 HARDCODED_EXECUTABLE)
        issues = validate_file(path)
        warnings = [i for i in issues if i.severity == "warning"]
        assert any("Hardcoded" in i.message and "executable" in i.message.lower()
                   for i in warnings)

    def test_duplicate_nodes_with_deprecated_name(self, tmp_path):
        path = write_launch_file(tmp_path, "dup_dep.launch.py",
                                 DUPLICATE_NODES_DEPRECATED)
        issues = validate_file(path)
        errors = [i for i in issues if i.severity == "error"]
        assert any("Duplicate" in i.message for i in errors)

    def test_legacy_namespace_distinguishes_same_basename(self, tmp_path):
        source = DUPLICATE_NODES.replace(
            "name='my_node', output='screen'",
            "node_name='my_node', node_namespace='/sensors', output='screen'", 1)
        path = write_launch_file(tmp_path, "legacy_ns.launch.py", source)
        issues = validate_file(path)
        assert not any("Duplicate" in issue.message for issue in issues)

    def test_legacy_and_modern_namespaces_can_collide(self, tmp_path):
        source = DUPLICATE_NODES.replace(
            "name='my_node', output='screen'",
            "node_name='my_node', node_namespace='/sensors', output='screen'", 1)
        source = source.replace(
            "name='my_node', output='screen'",
            "name='my_node', namespace='/sensors', output='screen'")
        path = write_launch_file(tmp_path, "legacy_collision.launch.py", source)
        issues = validate_file(path)
        assert any("Duplicate" in issue.message and "sensors" in issue.message
                   for issue in issues)

    def test_dynamic_legacy_namespace_does_not_prove_collision(self, tmp_path):
        source = DUPLICATE_NODES.replace(
            "name='my_node', output='screen'",
            "node_name='my_node', node_namespace=LaunchConfiguration('ns'), output='screen'", 1)
        path = write_launch_file(tmp_path, "legacy_dynamic.launch.py", source)
        issues = validate_file(path)
        assert not any("Duplicate" in issue.message for issue in issues)

    def test_sleep_warned(self, tmp_path):
        path = write_launch_file(tmp_path, "sleep.launch.py", WITH_SLEEP)
        issues = validate_file(path)
        warnings = [i for i in issues if i.severity == "warning"]
        assert any("sleep" in i.message for i in warnings)

    def test_suppression_respected(self, tmp_path):
        path = write_launch_file(tmp_path, "sup.launch.py", WITH_SUPPRESSION)
        issues = validate_file(path)
        # The Node() missing 'executable' error on the suppressed line is gone
        errors = [i for i in issues if i.severity == "error" and "executable" in i.message.lower()]
        assert len(errors) == 0
        unsuppressed = WITH_SUPPRESSION.replace("  # noqa", "")
        path = write_launch_file(tmp_path, "nosup.launch.py", unsuppressed)
        assert [i.message for i in validate_file(path) if i.severity == "error"] == [
            "Node() missing required 'executable' argument"]

    def test_composable_missing_plugin(self, tmp_path):
        path = write_launch_file(tmp_path, "comp.launch.py", COMPOSABLE_MISSING_PLUGIN)
        issues = validate_file(path)
        errors = [i for i in issues if i.severity == "error"]
        assert any("plugin" in i.message.lower() for i in errors)

    def test_missing_output_info(self, tmp_path):
        path = write_launch_file(tmp_path, "out.launch.py", MISSING_OUTPUT)
        issues = validate_file(path)
        infos = [i for i in issues if i.severity == "info"]
        assert any("output" in i.message.lower() for i in infos)

    def test_declare_arg_no_description(self, tmp_path):
        path = write_launch_file(tmp_path, "arg.launch.py", DECLARE_ARG_NO_DESC)
        issues = validate_file(path)
        warnings = [i for i in issues if i.severity == "warning"]
        assert any("description" in i.message.lower() for i in warnings)

    def test_syntax_error_reported(self, tmp_path):
        path = write_launch_file(tmp_path, "syn.launch.py", SYNTAX_ERROR_LAUNCH)
        issues = validate_file(path)
        errors = [i for i in issues if i.severity == "error"]
        assert any("yntax" in i.message for i in errors)

    def test_nonexistent_file(self):
        issues = validate_file("/nonexistent/file.launch.py")
        errors = [i for i in issues if i.severity == "error"]
        assert len(errors) > 0


class TestValidateDirectory:
    def test_finds_launch_files(self, tmp_path):
        write_launch_file(tmp_path, "a.launch.py", VALID_LAUNCH)
        write_launch_file(tmp_path, "b.launch.py", VALID_LAUNCH)
        result = validate_directory(str(tmp_path))
        assert result.files_checked == 2

    def test_ignores_non_launch_files(self, tmp_path):
        write_launch_file(tmp_path, "a.launch.py", VALID_LAUNCH)
        (tmp_path / "helpers.py").write_text("print('hello')")
        result = validate_directory(str(tmp_path))
        assert result.files_checked == 1

    def test_finds_underscore_launch_files(self, tmp_path):
        # *_launch.py is the other official Python launch naming convention
        write_launch_file(tmp_path, "robot_launch.py", VALID_LAUNCH)
        result = validate_directory(str(tmp_path))
        assert result.files_checked == 1

    def test_empty_directory(self, tmp_path):
        result = validate_directory(str(tmp_path))
        assert result.files_checked == 0


class TestCheckRawPatterns:
    def test_detects_os_system(self):
        source = "os.system('roslaunch ...')"
        issues = check_raw_patterns("test.py", source)
        assert any("Shell command" in i.message for i in issues)

    def test_detects_subprocess(self):
        source = "subprocess.run(['ros2', 'run'])"
        issues = check_raw_patterns("test.py", source)
        assert any("Shell command" in i.message for i in issues)

    def test_detects_hardcoded_executable_path(self):
        source = "            executable='/usr/bin/my_node',"
        issues = check_raw_patterns("test.py", source)
        assert any("executable" in i.message.lower() for i in issues)

    def test_suppression_in_raw_patterns(self):
        source = "os.system('something')  # noqa"
        issues = check_raw_patterns("test.py", source)
        assert len(issues) == 0


class TestCLI:
    def test_valid_file(self, tmp_path):
        path = write_launch_file(tmp_path, "good.launch.py", VALID_LAUNCH)
        result = run_script(path)
        assert result.returncode == 0
        assert "Checked 1" in result.stdout

    def test_errors_return_nonzero(self, tmp_path):
        path = write_launch_file(tmp_path, "bad.launch.py", MISSING_GENERATE)
        result = run_script(path)
        assert result.returncode != 0

    def test_severity_filter(self, tmp_path):
        path = write_launch_file(tmp_path, "info.launch.py", MISSING_OUTPUT)
        # With --severity error, info-level "missing output" should not appear
        result = run_script(path, "--severity", "error")
        assert result.returncode == 0

    def test_nonexistent_path(self):
        result = run_script("/nonexistent/path")
        assert result.returncode != 0

    def test_directory_scan(self, tmp_path):
        write_launch_file(tmp_path, "a.launch.py", VALID_LAUNCH)
        write_launch_file(tmp_path, "b.launch.py", VALID_LAUNCH)
        result = run_script(str(tmp_path))
        assert "Checked 2" in result.stdout


EXECUTE_PROCESS_MISSING_CMD = """from launch import LaunchDescription
from launch.actions import ExecuteProcess

def generate_launch_description():
    return LaunchDescription([
        ExecuteProcess(),
    ])
"""

INCLUDE_LAUNCH_RELATIVE = """from launch import LaunchDescription
from launch.actions import IncludeLaunchDescription
from launch.launch_description_sources import PythonLaunchDescriptionSource

def generate_launch_description():
    return LaunchDescription([
        IncludeLaunchDescription(
            PythonLaunchDescriptionSource('nonexistent.launch.py')
        ),
    ])
"""

INCLUDE_LAUNCH_ABS = """from launch import LaunchDescription
from launch.actions import IncludeLaunchDescription

def generate_launch_description():
    return LaunchDescription([
        IncludeLaunchDescription('/nonexistent/path.launch.py'),
    ])
"""

INCLUDE_LAUNCH_KWARG = """from launch import LaunchDescription
from launch.actions import IncludeLaunchDescription
from launch.launch_description_sources import PythonLaunchDescriptionSource

def generate_launch_description():
    return LaunchDescription([
        IncludeLaunchDescription(
            launch_description_source=PythonLaunchDescriptionSource(
                '/nonexistent/kwarg.launch.py')
        ),
    ])
"""

COMPOSABLE_CONTAINER_MISSING_PKG = """from launch import LaunchDescription
from launch_ros.actions import ComposableNodeContainer

def generate_launch_description():
    return LaunchDescription([
        ComposableNodeContainer(
            name='container',
            namespace='',
            executable='component_container',
        ),
    ])
"""


class TestMainFunction:
    """Test main() directly for coverage."""

    def test_main_valid_file(self, tmp_path, monkeypatch):
        import pytest as _pytest
        from launch_validator import main
        path = write_launch_file(tmp_path, "good.launch.py", VALID_LAUNCH)
        monkeypatch.setattr(
            "sys.argv", ["launch_validator.py", path])
        with _pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0

    def test_main_error_file(self, tmp_path, monkeypatch):
        import pytest as _pytest
        from launch_validator import main
        path = write_launch_file(tmp_path, "bad.launch.py", MISSING_GENERATE)
        monkeypatch.setattr(
            "sys.argv", ["launch_validator.py", path])
        with _pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 1

    def test_main_directory(self, tmp_path, monkeypatch):
        import pytest as _pytest
        from launch_validator import main
        write_launch_file(tmp_path, "a.launch.py", VALID_LAUNCH)
        monkeypatch.setattr(
            "sys.argv", ["launch_validator.py", str(tmp_path)])
        with _pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0

    def test_main_severity_filter(self, tmp_path, monkeypatch):
        import pytest as _pytest
        from launch_validator import main
        path = write_launch_file(tmp_path, "info.launch.py", MISSING_OUTPUT)
        monkeypatch.setattr(
            "sys.argv",
            ["launch_validator.py", path, "--severity", "error"])
        with _pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0

    def test_main_nonexistent(self, monkeypatch):
        import pytest as _pytest
        from launch_validator import main
        monkeypatch.setattr(
            "sys.argv", ["launch_validator.py", "/nonexistent/path"])
        with _pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 1

    def test_main_empty_directory(self, tmp_path, monkeypatch):
        import pytest as _pytest
        from launch_validator import main
        monkeypatch.setattr(
            "sys.argv", ["launch_validator.py", str(tmp_path)])
        with _pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0


class TestAdditionalVisitors:
    """Test AST visitor paths not covered by main test constants."""

    def test_execute_process_missing_cmd(self, tmp_path):
        path = write_launch_file(tmp_path, "exec.launch.py",
                                 EXECUTE_PROCESS_MISSING_CMD)
        issues = validate_file(path)
        errors = [i for i in issues if i.severity == "error"]
        assert any("cmd" in i.message.lower() for i in errors)

    def test_include_launch_relative_missing(self, tmp_path):
        path = write_launch_file(tmp_path, "inc.launch.py",
                                 INCLUDE_LAUNCH_RELATIVE)
        issues = validate_file(path)
        warnings = [i for i in issues if i.severity == "warning"]
        assert any("not found" in i.message for i in warnings)

    def test_include_launch_abs_missing(self, tmp_path):
        path = write_launch_file(tmp_path, "inc_abs.launch.py",
                                 INCLUDE_LAUNCH_ABS)
        issues = validate_file(path)
        warnings = [i for i in issues if i.severity == "warning"]
        assert any("not found" in i.message for i in warnings)

    def test_include_launch_kwarg_form_missing(self, tmp_path):
        path = write_launch_file(tmp_path, "inc_kw.launch.py",
                                 INCLUDE_LAUNCH_KWARG)
        issues = validate_file(path)
        warnings = [i for i in issues if i.severity == "warning"]
        assert any("not found" in i.message for i in warnings)

    @pytest.mark.parametrize("path", ["launch\\0_base.launch.py", "x\\ud800y.launch.py", "/launch\\0_base.launch.py"])
    def test_include_of_a_path_no_file_can_have(self, tmp_path, path):
        source = INCLUDE_LAUNCH_RELATIVE.split("PythonLaunchDescriptionSource(")
        text = f"PythonLaunchDescriptionSource('{path}')".join([source[0], source[-1].split(")", 1)[1]])
        launch = write_launch_file(tmp_path, "inc.launch.py", text)
        issue, = [issue for issue in validate_file(launch) if "IncludeLaunchDescription" in issue.message]
        assert issue.severity == "warning" and "no file name can have" in issue.message
        result = run_script(launch)
        assert result.returncode == 0 and "Traceback" not in result.stderr, result.stderr

    def test_a_path_argument_longer_than_a_file_name(self, tmp_path):
        result = run_script(str(tmp_path / ("a" * 300)))
        assert result.returncode == 1 and result.stderr.startswith("Error: Path does not exist"), result.stderr

    def test_hardcoded_executable_reported_once(self, tmp_path):
        # AST and regex passes both detect this; only one issue should remain
        path = write_launch_file(tmp_path, "exec1.launch.py",
                                 HARDCODED_EXECUTABLE)
        issues = validate_file(path)
        hardcoded = [i for i in issues
                     if "Hardcoded" in i.message
                     and "executable" in i.message.lower()]
        assert len(hardcoded) == 1

    def test_composable_container_missing_package(self, tmp_path):
        # Same rule as Node: package is Optional, so its absence is an info.
        path = write_launch_file(tmp_path, "cont.launch.py",
                                 COMPOSABLE_CONTAINER_MISSING_PKG)
        issues = validate_file(path)
        assert not [i for i in issues if i.severity == "error"]
        infos = [i.message for i in issues if i.severity == "info" and "'package'" in i.message]
        assert infos == ["ComposableNodeContainer() has no 'package': launch runs 'component_container' "
                         "through PATH; executables installed to lib/<package> are found only with package=."]

    def test_validation_result_counts(self, tmp_path):
        from launch_validator import ValidationResult
        result = ValidationResult()
        result.issues.append(
            Issue("test.py", 1, "error", "err"))
        result.issues.append(
            Issue("test.py", 2, "warning", "warn"))
        result.issues.append(
            Issue("test.py", 3, "info", "info"))
        assert result.error_count == 1
        assert result.warning_count == 1

    def test_suppression_out_of_range_line(self):
        from launch_validator import _line_has_suppression
        assert _line_has_suppression("hello\nworld", 0) is False
        assert _line_has_suppression("hello\nworld", 5) is False


class TestVersion:
    def test_version_flag(self):
        result = run_script("--version")
        assert result.returncode == 0
        assert "0.3.0" in result.stdout


class TestIssueDisplay:
    def test_issue_str_format(self):
        issue = Issue("test.launch.py", 10, "error", "something wrong")
        s = str(issue)
        assert "ERROR" in s
        assert "test.launch.py:10" in s
        assert "something wrong" in s


OPAQUE_EXCLUSIVE_RETURNS = """from launch import LaunchDescription
from launch.actions import OpaqueFunction
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node


def _nodes(context):
    if LaunchConfiguration('split').perform(context) == 'false':
        return [Node(package='p', executable='bridge', name='bridge', output='screen')]
    return [
        Node(package='p', executable='bridge', name='bridge', output='screen'),
        Node(package='p', executable='native', name='native', output='screen'),
    ]


def generate_launch_description():
    return LaunchDescription([OpaqueFunction(function=_nodes)])
"""


class TestControlFlowDuplicates:
    def test_exclusive_opaque_function_returns_are_not_an_error(self, tmp_path):
        # Only one return value is ever launched; a real bringup file failed
        # with exit 1 on this shape. The file does not prove which branch
        # runs, so a warning remains.
        path = write_launch_file(tmp_path, "opaque.launch.py", OPAQUE_EXCLUSIVE_RETURNS)
        dups = [i for i in validate_file(path) if "Duplicate" in i.message]
        assert len(dups) == 1 and dups[0].severity == "warning"
        assert "different branches or return statements" in dups[0].message
        assert run_script(path).returncode == 0

    def test_duplicate_inside_one_return_is_still_an_error(self, tmp_path):
        source = OPAQUE_EXCLUSIVE_RETURNS.replace("name='native'", "name='bridge'")
        path = write_launch_file(tmp_path, "dup_return.launch.py", source)
        errors = [i for i in validate_file(path) if i.severity == "error" and "Duplicate" in i.message]
        assert len(errors) == 1
        assert run_script(path).returncode == 1

    def test_if_else_branches_are_exclusive_but_if_and_after_are_not(self, tmp_path):
        source = """from launch import LaunchDescription
from launch_ros.actions import Node

def generate_launch_description():
    nodes = []
    if True:
        nodes.append(Node(package='a', executable='x', name='cam', output='screen'))
    else:
        nodes.append(Node(package='b', executable='y', name='cam', output='screen'))
    nodes.append(Node(package='c', executable='z', name='lidar', output='screen'))
    nodes.append(Node(package='d', executable='w', name='lidar', output='screen'))
    return LaunchDescription(nodes)
"""
        issues = {i.message.split("'")[1]: i for i in validate_file(
            write_launch_file(tmp_path, "branches.launch.py", source)) if "Duplicate" in i.message}
        assert issues["cam"].severity == "warning"
        assert issues["lidar"].severity == "error"

    def test_unconditional_duplicates_and_same_condition_stay_errors(self, tmp_path):
        path = write_launch_file(tmp_path, "dup.launch.py", DUPLICATE_NODES)
        assert any(i.severity == "error" and "Duplicate" in i.message for i in validate_file(path))


class TestEntryPointBinding:
    def test_reexported_or_aliased_entry_point_is_accepted(self, tmp_path):
        for name, source in [
                ("reexport.launch.py",
                 "from my_pkg.common import generate_launch_description\n"),
                ("alias.launch.py",
                 "from launch import LaunchDescription\n"
                 "def _build():\n    return LaunchDescription([])\n"
                 "generate_launch_description = _build\n"),
                ("test_talker.launch.py",
                 "import launch\nimport launch_testing.actions\n"
                 "def generate_test_description():\n"
                 "    return launch.LaunchDescription([launch_testing.actions.ReadyToTest()])\n")]:
            path = write_launch_file(tmp_path, name, source)
            assert not any("generate_launch_description" in i.message
                           for i in validate_file(path)), name

    def test_nested_entry_point_is_not_module_scope(self, tmp_path):
        path = write_launch_file(tmp_path, "nested.launch.py",
                                 "def helper():\n"
                                 "    def generate_launch_description():\n"
                                 "        return build()\n")
        assert any(i.severity == "error" and "Missing generate_launch_description" in i.message
                   for i in validate_file(path))

    def test_loop_bodies_bind_only_on_some_paths(self, tmp_path):
        # `for _ in []` provably never runs: missing. Other loops may run zero
        # times and `else` is skipped after `break`: a warning, not an error.
        never = write_launch_file(tmp_path, "never.launch.py",
                                  "for _ in []:\n"
                                  "    def generate_launch_description():\n"
                                  "        return build()\n")
        assert any(i.severity == "error" and "Missing" in i.message for i in validate_file(never))
        for source in ("for i in range(1):\n    break\nelse:\n"
                       "    def generate_launch_description():\n        return build()\n",
                       "for i in range(1):\n    def generate_launch_description():\n"
                       "        return build()\n",
                       "if flag:\n    def generate_launch_description():\n        return build()\n"):
            path = write_launch_file(tmp_path, "maybe.launch.py", source)
            entry = [i for i in validate_file(path) if "generate_launch_description" in i.message]
            assert [i.severity for i in entry] == ["warning"], source
            assert "some execution paths" in entry[0].message
            assert run_script(path).returncode == 0
        both = write_launch_file(tmp_path, "both.launch.py",
                                 "try:\n    from a import generate_launch_description\n"
                                 "except ImportError:\n"
                                 "    def generate_launch_description():\n        return build()\n")
        assert not any("generate_launch_description" in i.message for i in validate_file(both))

    def test_utf8_source_is_read_independently_of_the_locale(self, tmp_path):
        path = tmp_path / "robot.launch.py"
        path.write_bytes(("# 로봇 브링업\n" + VALID_LAUNCH).encode("utf-8"))
        env = {**os.environ, "LC_ALL": "C", "LANG": "C", "PYTHONCOERCECLOCALE": "0", "PYTHONUTF8": "0"}
        result = subprocess.run([sys.executable, SCRIPT, str(path)],
                                capture_output=True, text=True, env=env)
        assert "Cannot read file" not in result.stdout
        assert result.returncode == 0, result.stdout

    def test_coding_declaration_is_honoured_and_bad_bytes_are_an_error(self, tmp_path):
        legacy = tmp_path / "legacy.launch.py"
        legacy.write_bytes(("# -*- coding: cp949 -*-\n# 로봇\n" + VALID_LAUNCH).encode("cp949"))
        assert not any("Cannot read" in i.message for i in validate_file(str(legacy)))
        legacy.write_bytes(("# 로봇\n# -*- coding: cp949 -*-\n" + VALID_LAUNCH).encode("cp949"))
        assert not [i for i in validate_file(str(legacy)) if i.severity == "error"]
        broken = tmp_path / "broken.launch.py"
        broken.write_bytes(("# 로봇\n" + VALID_LAUNCH).encode("cp949"))
        issues = validate_file(str(broken))
        # tokenize reports undecodable bytes as a missing encoding declaration.
        assert len(issues) == 1 and "encoding" in issues[0].message


class TestDirectoryScope:
    def test_colcon_outputs_and_non_launch_modules_are_skipped(self, tmp_path):
        src = tmp_path / "src" / "pkg"
        (src / "launch").mkdir(parents=True)
        (src / "test").mkdir()
        (src / "launch" / "robot.launch.py").write_text(VALID_LAUNCH)
        (src / "launch" / "robot_launch.py").write_text(VALID_LAUNCH)
        # pytest module (even importing launch) and process fake that merely end in _launch.py
        (src / "test" / "test_http_launch.py").write_text(
            "import launch\nimport subprocess\ndef test_x():\n    assert subprocess\n")
        (src / "test" / "fake_launch.py").write_text("import signal\n")
        (src / "tools").mkdir()
        (src / "tools" / "helper_launch.py").write_text("import os\n")
        for copy in ("install/pkg/share/pkg/launch", "build/pkg/launch", ".git/x"):
            (tmp_path / copy).mkdir(parents=True)
            (tmp_path / copy / "robot.launch.py").write_text(MISSING_GENERATE)
        result = validate_directory(str(tmp_path))
        assert result.files_checked == 2
        assert result.error_count == 0

    def test_underscore_launch_file_with_entry_point_in_tests_is_checked(self, tmp_path):
        (tmp_path / "test").mkdir()
        (tmp_path / "test" / "test_bringup_launch.py").write_text(MISSING_GENERATE.replace(
            "some_other_function", "generate_launch_description").replace(
            "LaunchDescription([])", "None"))
        assert validate_directory(str(tmp_path)).files_checked == 1

    def test_a_test_directory_above_the_package_does_not_count(self, tmp_path):
        typo = "import launch\n\n\ndef generate_launch_descripton():\n    return launch.LaunchDescription([])\n"
        package = tmp_path / "test" / "src" / "demo"
        for path in (package / "bringup" / "a_launch.py", package / "test" / "b_launch.py",
                     tmp_path / "test" / "plain" / "c_launch.py",
                     package / "test" / "fixtures" / "bad" / "bringup" / "d_launch.py"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(typo)
        for folder in (package, package / "test" / "fixtures" / "bad"):  # a fixture is not a package of its own
            (folder / "package.xml").write_text("<package format='3'><name>demo</name></package>\n")
        result = validate_directory(str(tmp_path))
        assert result.files_checked == 1
        assert [issue.file for issue in result.issues if issue.severity == "error"] == [
            str(package / "bringup" / "a_launch.py")]


# Entry-point shapes shared with the Stop hook: both validators must reach the
# same verdict, since one runs at turn end and the other in CI and by hand.
# build() stands for a helper of which the file does not tell what it returns.
ENTRY_POINT_CASES = [
    ("def", "def generate_launch_description():\n    return build()\n", []),
    ("reexport", "from my_pkg.common import generate_launch_description\n", []),
    ("alias", "def _b():\n    return build()\ngenerate_launch_description = _b\n", []),
    ("lambda", "generate_launch_description = lambda: build()\n", []),
    ("factory", "import f\ngenerate_launch_description = f.make()\n", []),
    ("none", "generate_launch_description = None\n", ["error"]),
    ("literal", "generate_launch_description = 'x'\n", ["error"]),
    ("list", "generate_launch_description = []\n", ["error"]),
    ("module", "import os as generate_launch_description\n", ["error"]),
    ("async", "async def generate_launch_description():\n    return build()\n", ["error"]),
    ("async-alias", "async def _b():\n    return build()\ngenerate_launch_description = _b\n", ["error"]),
    ("none-alias", "x = None\ngenerate_launch_description = x\n", ["error"]),
    ("rebound", "def generate_launch_description():\n    return build()\n"
                "generate_launch_description = None\n", ["error"]),
    ("deleted", "def generate_launch_description():\n    return build()\n"
                "del generate_launch_description\n", ["error"]),
    ("missing", "def other():\n    return build()\n", ["error"]),
    ("if-only", "if flag:\n    def generate_launch_description():\n        return build()\n", ["warning"]),
    ("empty-loop", "for _ in []:\n    def generate_launch_description():\n        return build()\n",
     ["error"]),
    # The loader calls it without arguments and uses what the call returns.
    ("needs-argument", "def generate_launch_description(robot):\n    return build()\n", ["error"]),
    ("needs-positional", "def generate_launch_description(robot, /):\n    return build()\n", ["error"]),
    ("needs-keyword", "def generate_launch_description(*, robot):\n    return build()\n", ["error"]),
    ("needs-one-keyword", "def generate_launch_description(a=1, *, b):\n    return build()\n", ["error"]),
    ("needs-argument-alias", "def _b(robot):\n    return build()\ngenerate_launch_description = _b\n", ["error"]),
    ("needs-argument-lambda", "generate_launch_description = lambda robot: None\n", ["error"]),
    ("generator", "def generate_launch_description():\n    yield None\n", ["error"]),
    ("generator-from", "def generate_launch_description():\n    yield from []\n", ["error"]),
    ("generator-dead-code", "def generate_launch_description():\n    if False:\n        yield\n    return build()\n",
     ["error"]),
    ("generator-nested-default", "def generate_launch_description():\n    def inner(x=(yield)):\n        return x\n"
                                 "    return build()\n", ["error"]),
    ("generator-class-base", "def generate_launch_description():\n    class Inner((yield) or object):\n"
                             "        pass\n    return build()\n", ["error"]),
    ("generator-lambda", "generate_launch_description = lambda: (yield)\n", ["error"]),
    ("defaults", "def generate_launch_description(a=1, /, b=2, *args, c=3, **kw):\n    return build()\n", []),
    ("star-arguments", "def generate_launch_description(*args, **kw):\n    return build()\n", []),
    ("nested-yield", "def generate_launch_description():\n    def inner():\n        yield 1\n"
                     "    class C:\n        def m(self):\n            yield 2\n"
                     "    later = lambda: (yield)\n    return build()\n", []),
    ("callback-argument", "def _setup(context):\n    return [context]\n"
                          "def generate_launch_description():\n    return build()\n", []),
    ("partial", "import functools\ndef _b(robot):\n    return build()\n"
                "generate_launch_description = functools.partial(_b, 'r1')\n", []),
    ("decorated", "def supply(f):\n    return lambda: f('r1')\n@supply\n"
                  "def generate_launch_description(robot):\n    return build()\n", []),
    ("decorated-async", "def run(f):\n    return lambda: f().close() or build()\n@run\n"
                        "async def generate_launch_description():\n    return build()\n", []),
    # Branches: an error when none of them can work, a warning when one can.
    ("branches-all-bad", "if flag:\n    def generate_launch_description(robot):\n        return build()\n"
                         "else:\n    def generate_launch_description():\n        yield None\n", ["error"]),
    ("branches-bad-or-unset", "if flag:\n    async def generate_launch_description():\n        return build()\n",
     ["error"]),
    ("branches-one-good", "if flag:\n    def generate_launch_description():\n        return build()\n"
                          "else:\n    def generate_launch_description(robot):\n        return build()\n", ["warning"]),
    ("conditional-good", "generate_launch_description = (lambda: build()) if flag else (lambda: 1)\n", []),
    ("conditional-bad", "generate_launch_description = None if flag else (lambda robot: 1)\n", ["error"]),
    ("conditional-one-good", "generate_launch_description = (lambda: build()) if flag else None\n", ["warning"]),
    ("not-evaluated", "generate_launch_description = flag or (lambda: build())\n", ["warning"]),
    ("if-false", "if False:\n    generate_launch_description = None\nelse:\n"
                 "    generate_launch_description = lambda: build()\n", []),
    ("if-true", "if True:\n    generate_launch_description = None\nelse:\n"
                "    generate_launch_description = lambda: build()\n", ["error"]),
    ("gives-up", "if flag:\n    def generate_launch_description():\n        return build()\n"
                 "else:\n    raise SystemExit('not on this robot')\n", []),
    ("gives-up-exit", "import sys\ntry:\n    from my_pkg.common import generate_launch_description\n"
                      "except ImportError:\n    sys.exit('install my_pkg')\n", []),
    # Names bound in other ways than a def, an import or a plain assignment.
    ("star", "from my_pkg.common import *\n", []),
    ("star-after-none", "generate_launch_description = None\nfrom my_pkg.common import *\n", []),
    ("star-in-try", "try:\n    from my_pkg.common import *\nexcept ImportError:\n    raise\n", []),
    ("star-then-none", "from my_pkg.common import *\ngenerate_launch_description = None\n", ["error"]),
    ("star-then-deleted", "from my_pkg.common import *\ndel generate_launch_description\n", ["error"]),
    ("star-stdlib", "from math import *\n", ["error"]),
    ("star-launch", "from launch.actions import *\nfrom launch_ros.actions import *\n", ["error"]),
    ("star-relative", "from .common import *\n", ["error"]),  # the loader runs the file outside a package
    ("match-wildcard", "match flag:\n    case True:\n        def generate_launch_description():\n"
                       "            return build()\n"
                       "    case _:\n        generate_launch_description = lambda: build()\n", []),
    ("match-name", "match flag:\n    case other:\n        generate_launch_description = lambda: other\n", []),
    ("match-last-alternative", "match flag:\n    case (5 as x) | x:\n"
                               "        generate_launch_description = lambda: x\n", []),
    ("match-one-case", "match flag:\n    case True:\n        generate_launch_description = lambda: build()\n",
     ["warning"]),
    ("match-guarded", "match flag:\n    case _ if flag:\n        generate_launch_description = lambda: build()\n",
     ["warning"]),
    ("match-all-bad", "match flag:\n    case True:\n        generate_launch_description = None\n"
                      "    case _:\n        pass\n", ["error"]),
    ("match-capture", "match [len, 1]:\n    case [generate_launch_description, *_]:\n        "
                      "generate_launch_description = lambda: build()\n    case _:\n        raise RuntimeError\n", []),
    ("match-rest", "match [1, 2]:\n    case [1, *generate_launch_description]:\n        pass\n"
                   "    case _:\n        raise RuntimeError\n", ["error"]),
    ("tuple", "generate_launch_description, x = (lambda: build()), 1\n", []),
    ("tuple-none", "x, (generate_launch_description, y) = 1, (None, 2)\n", ["error"]),
    ("tuple-swap", "a, generate_launch_description = None, (lambda: build())\n"
                   "a, generate_launch_description = generate_launch_description, a\n", ["error"]),
    ("tuple-call", "import f\ngenerate_launch_description, x = f.pair()\n", []),
    ("tuple-star", "x, *generate_launch_description = 1, 2, 3\n", ["error"]),
    ("walrus", "print(end='') if (generate_launch_description := lambda: build()) else None\n", []),
    ("walrus-in-test", "if (generate_launch_description := (lambda: build())) and flag:\n    pass\n", []),
    ("walrus-none", "(generate_launch_description := None)\n", ["error"]),
    ("walrus-in-order", "[(generate_launch_description := None), (generate_launch_description := lambda: build())]\n",
     []),
    ("walrus-in-comprehension", "[(generate_launch_description := lambda: build()) for _ in range(flag)]\n",
     ["warning"]),
    ("walrus-maybe", "flag and (generate_launch_description := lambda: build())\n", ["warning"]),
    ("walrus-in-lambda", "x = lambda: (generate_launch_description := 1)\n", ["error"]),
    ("for-target", "for generate_launch_description in [lambda: build()][:flag]:\n    pass\n", ["warning"]),
    ("with-target", "import contextlib\nwith contextlib.nullcontext(lambda: build()) as generate_launch_description:\n"
                    "    pass\n", []),
    ("with-body", "import contextlib\nwith contextlib.suppress(OSError):\n    def generate_launch_description():\n"
                  "        return build()\n", []),
    ("except-name", "try:\n    raise ValueError\nexcept ValueError as generate_launch_description:\n    pass\n",
     ["error"]),
    ("class", "class generate_launch_description:\n    pass\n", []),
    ("module-getattr", "def __getattr__(name):\n    if name == 'generate_launch_description':\n"
                       "        return lambda: build()\n    raise AttributeError(name)\n", []),
    ("global", "def install():\n    global generate_launch_description\n    def generate_launch_description():\n"
               "        return build()\ninstall()\n", []),
    ("globals", "globals()['generate_launch_description'] = lambda: build()\n", []),
    ("globals-key", "for name in ('generate_launch_description',):\n    globals()[name] = lambda: build()\n", []),
    ("globals-update", "def install():\n    globals().update(generate_launch_description=lambda: build())\n"
                       "install()\n", []),
    ("exec", "exec('def generate_launch_description():\\n    return build()')\n", []),
    ("globals-other", "globals()['other'] = lambda: build()\n", ["error"]),
    ("globals-read", "x = globals().get('generate_launch_description')\n", ["error"]),
    ("exec-in-function", "def build(code):\n    exec(code)\n", ["error"]),
    ("left-by-break", "for x in [1, 2]:\n    generate_launch_description = lambda: build()\n"
                      "    if flag:\n        break\n"
                      "    generate_launch_description = None\n", ["warning"]),
    ("left-by-an-exception", "generate_launch_description = None\ntry:\n"
                             "    generate_launch_description = lambda: build()\n    1 / flag\n"
                             "    generate_launch_description = None\nexcept ZeroDivisionError:\n    pass\n",
     ["warning"]),
    ("handler-overrides", "try:\n    from my_pkg.common import generate_launch_description\n    1 / flag\n"
                          "except ZeroDivisionError:\n    generate_launch_description = lambda: build()\n", []),
    ("same-name-twice", "generate_launch_description, generate_launch_description = None, (lambda: build())\n", []),
    ("deleted-alias", "def _b():\n    return build()\ndel _b\ntry:\n    generate_launch_description = _b\n"
                      "except NameError:\n    pass\n", ["error"]),
    ("loop-else", "for x in [1, 2]:\n    generate_launch_description = None\nelse:\n"
                  "    generate_launch_description = lambda: build()\n", ["warning"]),
]
if sys.version_info >= (3, 11):
    ENTRY_POINT_CASES += [
        ("except-star", "try:\n    from my_pkg.common import generate_launch_description\n"
                        "except* ImportError:\n    generate_launch_description = lambda: build()\n", []),
        ("except-star-none", "try:\n    from my_pkg.common import generate_launch_description\n"
                             "except* ImportError:\n    generate_launch_description = None\n", ["warning"]),
        ("except-star-body", "try:\n    def generate_launch_description():\n        return build()\n"
                             "except* ImportError:\n    raise\n", []),
    ]


# What the entry point gives back when it is called: None is an error when no path gives anything else.
_LD = "from launch import LaunchDescription\nfrom launch.actions import LogInfo\n\n\n"
_OWN = "from my_pkg.common import LaunchDescription as Own\n" + _LD  # its add_action() returns the object
_ENTRY_DEF = "def generate_launch_description():\n"
_MAKE = _LD + _ENTRY_DEF + "    ld = LaunchDescription()\n"
_ADD = "ld.add_action(LogInfo(msg='ready'))\n"
RETURN_CASES = [
    ("returns-it", _MAKE + "    " + _ADD + "    return ld\n", []),
    ("falls-off-the-end", _MAKE + "    " + _ADD, ["error"]),
    ("returns-add-action", _MAKE + "    return " + _ADD, ["error"]),
    ("returns-add-entity", _MAKE + "    return ld.add_entity(LogInfo(msg='ready'))\n", ["error"]),
    ("returns-none", _ENTRY_DEF + "    return None\n", ["error"]),
    ("returns-nothing", _ENTRY_DEF + "    return\n", ["error"]),
    ("only-pass", _ENTRY_DEF + "    pass\n", ["error"]),
    ("only-a-docstring", _ENTRY_DEF + "    'Start the robot.'\n", ["error"]),
    ("lambda", "generate_launch_description = lambda: None\n", ["error"]),
    ("lambda-add-action", _LD + "ld = LaunchDescription()\ngenerate_launch_description = lambda: " + _ADD, ["error"]),
    ("alias", "def _b():\n    pass\ngenerate_launch_description = _b\n", ["error"]),
    ("add-to-a-new-one", _LD + _ENTRY_DEF + "    return LaunchDescription()." + _ADD[3:], ["error"]),
    ("by-another-name", _LD.replace("import LaunchDescription", "import LaunchDescription as Description") + _ENTRY_DEF
     + "    ld = Description()\n    return " + _ADD, ["error"]),
    ("by-the-module", "import launch\nfrom launch.actions import LogInfo\n\n\n" + _ENTRY_DEF
     + "    ld = launch.LaunchDescription()\n    return " + _ADD, ["error"]),
    ("annotated", _LD + _ENTRY_DEF + "    ld: LaunchDescription = LaunchDescription()\n    return " + _ADD, ["error"]),
    ("nested-return", _MAKE + "    def later(context):\n        return ld\n    pick = lambda: ld\n", ["error"]),
    ("each-branch-none", _MAKE + "    if flag:\n        return " + _ADD + "    return None if flag else None\n",
     ["error"]),
    ("raises-or-none", _MAKE + "    if flag:\n        raise RuntimeError('no robot')\n    " + _ADD, ["error"]),
    ("in-a-with", "import contextlib\n" + _MAKE + "    with contextlib.nullcontext():\n        " + _ADD, ["error"]),
    # Some path may give one back, or the file does not tell.
    ("one-branch", _MAKE + "    if flag:\n        return ld\n", []),
    ("one-side", _MAKE + "    return ld if flag else None\n", []),
    ("in-a-loop", _MAKE + "    for _ in [1][:flag]:\n        return ld\n", []),
    ("in-an-except", _MAKE + "    try:\n        1 / flag\n    except ZeroDivisionError:\n        return ld\n", []),
    ("a-variable", _MAKE + "    ld = ld if flag else None\n    return ld\n", []),
    ("a-parameter", _OWN + "ld = LaunchDescription()\n\n\n" + _ENTRY_DEF.replace("()", "(ld=Own())")
     + "    return " + _ADD, []),
    ("a-helper", _MAKE + "    return build()\n", []),
    ("another-class", "from my_pkg.common import LaunchDescription\nfrom launch.actions import LogInfo\n\n\n"
     + _ENTRY_DEF + "    ld = LaunchDescription()\n    return " + _ADD, []),
    ("one-of-two-classes", "from launch.actions import LogInfo\ntry:\n    from my_pkg.common import LaunchDescription\n"
     "except ImportError:\n    from launch import LaunchDescription\n\n\n" + _ENTRY_DEF
     + "    ld = LaunchDescription()\n    return " + _ADD, []),
    ("own-class", _LD + "class LaunchDescription(LaunchDescription):\n    def add_action(self, action):\n"
     "        super().add_action(action)\n        return self\n\n\n" + _ENTRY_DEF
     + "    ld = LaunchDescription()\n    return " + _ADD, []),
    ("bound-twice", _OWN + _ENTRY_DEF + "    ld = LaunchDescription()\n    ld = Own()\n    return " + _ADD, []),
    ("star-of-another-package", _LD.replace("\n\n\n", "\nfrom my_pkg.common import *\n\n\n") + _ENTRY_DEF
     + "    ld = LaunchDescription()\n    return " + _ADD, []),
    ("another-method", _MAKE + "    return ld.describe()\n", []),
    ("decorated", "def supply(make):\n    return lambda: make() or build()\n\n\n@supply\n" + _ENTRY_DEF
     + "    pass\n", []),
    # It raises on purpose: launch says why.
    ("only-raises", _ENTRY_DEF + "    raise RuntimeError('use robot.launch.py')\n", []),
    ("only-exits", "import sys\n\n\n" + _ENTRY_DEF + "    sys.exit('use robot.launch.py')\n", []),
    ("raises-in-each-branch", _ENTRY_DEF + "    if flag:\n        raise RuntimeError('a')\n    else:\n"
     "        raise RuntimeError('b')\n", []),
    ("raises-in-each-try", _ENTRY_DEF + "    try:\n        raise ValueError\n    except ValueError:\n"
     "        raise RuntimeError('a')\n", []),
    # Functions bound on several paths.
    ("both-none", "if flag:\n    " + _ENTRY_DEF + "        pass\nelse:\n"
     "    generate_launch_description = lambda: None\n", ["error"]),
    ("none-or-argument", "if flag:\n    " + _ENTRY_DEF + "        pass\nelse:\n"
     "    generate_launch_description = lambda robot: build()\n", ["error"]),
    ("one-gives-it", "if flag:\n    " + _ENTRY_DEF + "        pass\nelse:\n"
     "    generate_launch_description = lambda: build()\n", ["warning"]),
    ("a-launch-test", "def generate_test_description():\n    pass\n", []),
]


def _entry_issues(issues):
    return sorted(i.severity for i in issues if "generate_launch_description" in i.message)


class TestEntryPointMustBeASyncCallable:
    @pytest.mark.parametrize("label,source,expected", ENTRY_POINT_CASES + RETURN_CASES,
                             ids=[case[0] for case in ENTRY_POINT_CASES] + [f"gives-{c[0]}" for c in RETURN_CASES])
    def test_entry_point_verdict(self, tmp_path, label, source, expected):
        # A name that is bound to None, a literal, a module or a coroutine
        # function is provably not a callable that returns a LaunchDescription.
        path = write_launch_file(tmp_path, f"{label}.launch.py", source)
        assert _entry_issues(validate_file(path)) == expected
        assert run_script(path).returncode == (1 if "error" in expected else 0)

    @pytest.mark.parametrize("label,source,expected", ENTRY_POINT_CASES + RETURN_CASES,
                             ids=[case[0] for case in ENTRY_POINT_CASES] + [f"gives-{c[0]}" for c in RETURN_CASES])
    def test_stop_hook_reaches_the_same_verdict(self, tmp_path, label, source, expected):
        import skill_stop_hook
        path = write_launch_file(tmp_path, f"{label}.launch.py", source)
        hook = sorted(i["severity"] for i in skill_stop_hook.validate_launch_file_syntax(path))
        assert hook == _entry_issues(validate_file(path)) == expected


class TestCandidateSelectionUsesTheSyntaxTree:
    def test_a_mention_in_a_comment_is_not_launch_code(self, tmp_path):
        (tmp_path / "tools").mkdir()
        (tmp_path / "test").mkdir()
        (tmp_path / "tools" / "helper_launch.py").write_text(
            "# see generate_launch_description in launch/robot.launch.py\nimport os\n")
        (tmp_path / "test" / "test_http_launch.py").write_text(
            '"""generate_launch_description is covered elsewhere."""\nimport pytest\n')
        assert validate_directory(str(tmp_path)).files_checked == 0

    def test_bound_entry_points_and_launch_imports_are_candidates(self, tmp_path):
        (tmp_path / "launch").mkdir()
        (tmp_path / "test").mkdir()
        (tmp_path / "launch" / "a_launch.py").write_text(
            "async def generate_launch_description():\n    return None\n")
        (tmp_path / "launch" / "b_launch.py").write_text(
            "def build():\n    from launch import LaunchDescription\n    return LaunchDescription([])\n")
        (tmp_path / "test" / "test_c_launch.py").write_text(
            "generate_launch_description = None\n")
        result = validate_directory(str(tmp_path))
        assert result.files_checked == 3 and result.error_count == 3

    def test_unparseable_file_falls_back_to_its_text(self, tmp_path):
        (tmp_path / "launch").mkdir()
        (tmp_path / "launch" / "broken_launch.py").write_text(
            "from launch import LaunchDescription\ndef generate_launch_description(:\n")
        (tmp_path / "launch" / "noise_launch.py").write_text("import os\ndef main(:\n")
        result = validate_directory(str(tmp_path))
        assert result.files_checked == 1
        assert any("Syntax error" in i.message for i in result.issues)


@pytest.mark.no_cover
def test_many_nodes_of_one_name_are_compared_in_linear_time(tmp_path):
    from launch_validator import validate_file
    path = tmp_path / "crowd.launch.py"

    def check(count):
        nodes = "        Node(package='p', executable='e', name='worker'),\n" * count
        path.write_text("from launch import LaunchDescription\nfrom launch_ros.actions import Node\n\n"
                        "def generate_launch_description():\n    return LaunchDescription([\n" + nodes + "    ])\n")
        return validate_file(str(path))
    assert_linear(check, 4000)
    issues = check(5000)
    duplicates = [issue for issue in issues if "Duplicate node name 'worker'" in issue.message]
    assert len(duplicates) == 4999 and all("first defined at line 6" in issue.message for issue in duplicates)


@pytest.mark.no_cover
def test_the_nodes_that_are_never_built_are_joined_with_the_others_once():
    from launch_validator import _PlaceVisitor

    class Counted(set):
        joined = 0

        def __ror__(self, other):
            Counted.joined += 1
            return set(other) | set(self)

    places = _PlaceVisitor.__new__(_PlaceVisitor)
    places.nodes, places._placed_by, places._never = [], [], Counted()
    places._settle_functions = lambda: None
    call = ast.parse("Node()").body[0].value
    first = argparse.Namespace(written=[(f"n{index}", call, None, ()) for index in range(50)], node_names=[],
                               _on_humble={}, pushes=[])
    places.compare(first)
    assert Counted.joined == 1


# --- launch and launch_ros names resolved through the file's imports -------

_TWO_ROBOTS = """{imports}

def generate_launch_description():
    return LaunchDescription([
        GroupAction([
            {push}('robot1'),
            {node}(package='demo', executable='talker', name='talker', output='screen'),
        ]),
        GroupAction([
            {push}('robot2'),
            {node}(package='demo', executable='talker', name='talker', output='screen'),
        ]),
    ])
"""

_HEADER = "from launch import LaunchDescription\nfrom launch.actions import GroupAction\n"


class TestPushNamespaceSpellings:
    @pytest.mark.parametrize("imports,push,node", [
        pytest.param(_HEADER + "from launch_ros.actions import Node, PushROSNamespace",
                     "PushROSNamespace", "Node", id="PushROSNamespace"),
        pytest.param(_HEADER + "from launch_ros.actions import Node\n"
                     "from launch_ros.actions import PushROSNamespace as Push",
                     "Push", "Node", id="as_alias"),
        pytest.param(_HEADER + "import launch_ros.actions",
                     "launch_ros.actions.PushROSNamespace", "launch_ros.actions.Node", id="qualified"),
        pytest.param(_HEADER + "import launch_ros.actions as lra",
                     "lra.PushROSNamespace", "lra.Node", id="lra_alias"),
        pytest.param(_HEADER + "from launch_ros.actions import Node\n"
                     "from launch_ros.actions.push_ros_namespace import PushROSNamespace",
                     "PushROSNamespace", "Node", id="submodule"),
        pytest.param(_HEADER + "from launch_ros.actions import *",
                     "PushROSNamespace", "Node", id="star"),
        # A wrapper from another module: what it pushes is unknown, so the two
        # nodes are not compared (no finding either way).
        pytest.param(_HEADER + "from launch_ros.actions import Node\nfrom my_shim import PushROSNamespace",
                     "PushROSNamespace", "Node", id="shim"),
    ])
    def test_jazzy_spelling_scopes_duplicates(self, tmp_path, imports, push, node):
        source = _TWO_ROBOTS.format(imports=imports, push=push, node=node)
        path = write_launch_file(tmp_path, "robots.launch.py", source)
        issues = validate_file(path)
        assert not [i for i in issues if "Duplicate" in i.message]
        assert not [i for i in issues if i.severity in ("error", "warning")]

    def test_one_namespace_for_both_is_still_a_duplicate(self, tmp_path):
        source = _TWO_ROBOTS.format(imports=_HEADER + "from launch_ros.actions import Node, PushROSNamespace",
                                    push="PushROSNamespace", node="Node").replace("'robot2'", "'robot1'")
        errors = [i.message for i in validate_file(write_launch_file(tmp_path, "r.launch.py", source))
                  if i.severity == "error"]
        assert errors == ["Duplicate node name 'talker' in namespace 'robot1' (first defined at line 9)"]

    def test_humble_spelling_messages_are_unchanged(self, tmp_path):
        source = (_HEADER + "from launch_ros.actions import PushRosNamespace\n\n"
                  "def generate_launch_description():\n"
                  "    return LaunchDescription([GroupAction([PushRosNamespace('')]), PushRosNamespace()])\n")
        messages = sorted(i.message for i in validate_file(write_launch_file(tmp_path, "h.launch.py", source)))
        assert messages == ["PushRosNamespace(''): empty namespace has no effect.",
                            "PushRosNamespace() called without a namespace argument."]
        jazzy = source.replace("PushRosNamespace", "PushROSNamespace")
        messages = sorted(i.message for i in validate_file(write_launch_file(tmp_path, "j.launch.py", jazzy)))
        assert messages == ["PushROSNamespace(''): empty namespace has no effect.",
                            "PushROSNamespace() called without a namespace argument."]

    def test_rclpy_node_is_not_launch_node(self, tmp_path):
        source = ("from launch import LaunchDescription\nfrom rclpy.node import Node\n\n\n"
                  "def make():\n    return Node('x')\n\n\n"
                  "def generate_launch_description():\n    return LaunchDescription([])\n")
        assert validate_file(write_launch_file(tmp_path, "r.launch.py", source)) == []
        shim = source.replace("from rclpy.node import Node", "from my_shim import Node")
        assert validate_file(write_launch_file(tmp_path, "s.launch.py", shim)) == []

    def test_action_kind_follows_imports(self):
        import ast
        from launch_validator import action_kind, import_names
        tree = ast.parse("import launch_ros.actions as lra\nfrom rclpy.node import Node\n"
                         "from launch.actions import GroupAction as G\nA = lra.Node\n"
                         "lra.Node(); Node(); G(); A(); LifecycleNode(); x.Node()\n")
        names = import_names(tree)
        calls = [statement.value for statement in tree.body[4:]]
        assert [action_kind(c, names) for c in calls] == [
            "node", None, "group_action", "node", "lifecycle_node", None]
        assert action_kind(calls[1], None) == "node"  # no table: by spelling


def _lines(issues, severity=None):
    return [i.message for i in issues if severity is None or i.severity == severity]


def _launch(body: str, imports: str = "") -> str:
    return ("from launch import LaunchDescription\n"
            "from launch.actions import DeclareLaunchArgument, ExecuteProcess, GroupAction\n"
            "from launch_ros.actions import ComposableNodeContainer, LifecycleNode, Node\n"
            "from launch_ros.descriptions import ComposableNode\n" + imports + "\n\n"
            "def generate_launch_description(*a, **kw):\n"
            "    return LaunchDescription([\n        " + body + ",\n    ])\n")


class TestConstructorSignatures:
    @pytest.mark.parametrize("call", [
        pytest.param("Node(**kw)", id="node"),
        pytest.param("LifecycleNode(**kw)", id="lifecycle"),
        pytest.param("ComposableNodeContainer(**kw)", id="container"),
        pytest.param("ExecuteProcess(**kw)", id="execute_process"),
        pytest.param("ComposableNodeContainer(name='c', namespace='', package='rclcpp_components', "
                     "executable='component_container', output='screen', "
                     "composable_node_descriptions=[ComposableNode(**kw)])", id="composable_node"),
        pytest.param("DeclareLaunchArgument(**kw)", id="declare_argument"),
    ])
    def test_double_star_supplies_required_args(self, tmp_path, call):
        path = write_launch_file(tmp_path, "kw.launch.py", _launch(call))
        assert validate_file(path) == []

    def test_missing_package_is_info_for_path_lookup(self, tmp_path):
        path = write_launch_file(tmp_path, "p.launch.py", _launch(
            "Node(executable='talker', name='t', output='screen'),\n"
            "        Node(executable=a[0], name='u', output='screen'),\n"
            "        Node(executable='/opt/demo/bin/talker', name='v', output='screen'),\n"
            "        Node(executable='talker', name='w', output='screen', **kw)"))
        issues = validate_file(path)
        assert _lines(issues, "error") == []
        assert _lines(issues, "info") == [
            "Node() has no 'package': launch runs 'talker' through PATH; "
            "executables installed to lib/<package> are found only with package=.",
            "Node() has no 'package': launch runs the executable through PATH; "
            "executables installed to lib/<package> are found only with package=."]
        assert _lines(issues, "warning") == [
            "Hardcoded absolute path '/opt/demo/bin/talker' in 'executable' and no 'package': launch "
            "runs this path as written. For an installed executable give package= and the bare executable name."]

    def test_lifecycle_node_requires_name(self, tmp_path):
        path = write_launch_file(tmp_path, "l.launch.py", _launch(
            "LifecycleNode(package='demo', executable='driver', namespace='/', output='screen')"))
        assert _lines(validate_file(path)) == ["LifecycleNode() missing required 'name' argument"]
        path = write_launch_file(tmp_path, "s.launch.py", _launch(
            "LifecycleNode(*a, package='demo', executable='e', namespace='', output='screen')"))
        assert _lines(validate_file(path)) == ["LifecycleNode() missing required 'name' argument"]
        path = write_launch_file(tmp_path, "ok.launch.py", _launch(
            "LifecycleNode(package='demo', executable='e', name='n', namespace='', output='screen')"))
        assert validate_file(path) == []

    @pytest.mark.parametrize("argument", ["namespace", "name", "executable"])
    def test_container_requires(self, tmp_path, argument):
        arguments = {"name": "'c'", "namespace": "''", "package": "'rclcpp_components'",
                     "executable": "'component_container'", "output": "'screen'",
                     "composable_node_descriptions": "[ComposableNode(package='p', plugin='p::C')]"}
        del arguments[argument]
        call = "ComposableNodeContainer(" + ", ".join(f"{k}={v}" for k, v in arguments.items()) + ")"
        path = write_launch_file(tmp_path, "c.launch.py", _launch(call))
        assert _lines(validate_file(path)) == [f"ComposableNodeContainer() missing required '{argument}' argument"]

    @pytest.mark.parametrize("call,expected", [
        pytest.param("ExecuteProcess(['echo', 'one'])", "ExecuteProcess() takes keyword arguments only",
                     id="execute_process"),
        pytest.param("ExecuteProcess(['echo'], **kw)", "ExecuteProcess() takes keyword arguments only",
                     id="execute_process_starstar"),
        pytest.param("ExecuteProcess(*a)", "ExecuteProcess() missing 'cmd' argument", id="execute_process_star_only"),
        pytest.param("Node('pkg', 'exe', output='screen')", "Node() takes keyword arguments only", id="node"),
        pytest.param("ComposableNodeContainer(name='c', namespace='', package='rclcpp_components', "
                     "executable='component_container', output='screen', "
                     "composable_node_descriptions=[ComposableNode('p', 'p::C')])",
                     "ComposableNode() takes keyword arguments only", id="composable_node"),
        pytest.param("LifecycleNode('n', namespace='')", "LifecycleNode() takes keyword arguments only",
                     id="lifecycle_node"),
    ])
    def test_positional_to_keyword_only(self, tmp_path, call, expected):
        path = write_launch_file(tmp_path, "pos.launch.py", _launch(call))
        errors = _lines(validate_file(path), "error")
        assert len(errors) == 1 and errors[0].startswith(expected), errors
        if "keyword arguments only" in expected:
            assert "raise TypeError when the launch description is built" in errors[0]

    @pytest.mark.parametrize("call,name,slot", [
        pytest.param("DeclareLaunchArgument('x', 'false', description='d')", "DeclareLaunchArgument", "name",
                     id="declare_argument"),
        pytest.param("GroupAction([Node(package='p', executable='e', output='screen')], True)", "GroupAction",
                     "actions", id="group_action"),
    ])
    def test_extra_positional_after_name(self, tmp_path, call, name, slot):
        path = write_launch_file(tmp_path, "pos.launch.py", _launch(call))
        assert _lines(validate_file(path), "error") == [
            f"{name}() takes only '{slot}' positionally; the extra positional argument(s) raise "
            f"TypeError when the launch description is built."]

    @pytest.mark.parametrize("call,expected", [
        pytest.param("ExecuteProcess(cmd=['echo'])", [], id="cmd_keyword"),
        pytest.param("ExecuteProcess(*a, cmd=['echo'])", [], id="cmd_keyword_star"),
        pytest.param("ExecuteProcess()", ["ExecuteProcess() missing 'cmd' argument"], id="no_cmd"),
        pytest.param("Node(*a)", ["Node() missing required 'executable' argument"], id="star_node"),
        pytest.param("DeclareLaunchArgument('x', description='d')", [], id="declare_positional_name"),
        pytest.param("DeclareLaunchArgument(*a)", [], id="declare_star"),
        pytest.param("DeclareLaunchArgument(description='d')",
                     ["DeclareLaunchArgument() missing required 'name' argument"], id="declare_no_name"),
    ])
    def test_controls(self, tmp_path, call, expected):
        path = write_launch_file(tmp_path, "c.launch.py", _launch(call))
        assert _lines(validate_file(path), "error") == expected

    def test_star_args_keep_the_description_warning(self, tmp_path):
        path = write_launch_file(tmp_path, "c.launch.py", _launch("DeclareLaunchArgument(*a)"))
        assert _lines(validate_file(path)) == [
            "DeclareLaunchArgument has no 'description'. Add description for --show-args output."]

    @pytest.mark.parametrize("call,errors", [
        pytest.param("GroupAction()", ["GroupAction() has no 'actions' argument; GroupAction requires it, "
                                       "so building the launch description raises TypeError."], id="none"),
        pytest.param("GroupAction(scoped=False)", ["GroupAction() has no 'actions' argument; GroupAction "
                                                   "requires it, so building the launch description raises "
                                                   "TypeError."], id="keywords_only"),
        pytest.param("GroupAction(actions=[])", [], id="actions_keyword"),
        pytest.param("GroupAction([])", [], id="actions_positional"),
        pytest.param("GroupAction(*a)", [], id="star"),
        pytest.param("GroupAction(**kw)", [], id="double_star"),
    ])
    def test_group_action_requires_actions(self, tmp_path, call, errors):
        path = write_launch_file(tmp_path, "g.launch.py", _launch(call))
        issues = validate_file(path)
        assert _lines(issues, "error") == errors
        assert _lines(issues, "warning") == []

    def test_group_action_from_another_library_is_left_alone(self, tmp_path):
        source = ("from launch import LaunchDescription\nfrom my_lib import GroupAction\n\n"
                  "def generate_launch_description():\n    return LaunchDescription([GroupAction()])\n")
        assert validate_file(write_launch_file(tmp_path, "g.launch.py", source)) == []


# --- duplicates in helpers the entry point may not run together ------------

_HELPERS = """import os

from launch import LaunchDescription
from launch.actions import OpaqueFunction
from launch.conditions import IfCondition, UnlessCondition
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node


def sim_nodes(context=None):
    controller = Node(package='controller_manager', executable='ros2_control_node', name='cm', output='screen')
    return [controller]


def hw_nodes(context=None):
    controller = Node(package='controller_manager', executable='ros2_control_node', name='cm', output='screen')
    return [controller]
"""

_METHOD = """import os

from launch import LaunchDescription
from launch_ros.actions import Node


class Bringup:
    def sim_nodes(self):
        controller = Node(package='controller_manager', executable='ros2_control_node', name='cm', output='screen')
        return [controller]

    def hw_nodes(self):
        controller = Node(package='controller_manager', executable='ros2_control_node', name='cm', output='screen')
        return [controller]


def generate_launch_description():
    bringup = Bringup()
    return LaunchDescription(bringup.sim_nodes() if os.environ.get('SIM') else bringup.hw_nodes())
"""

_ALTERNATIVES = {
    "simhw": """
def generate_launch_description():
    if os.environ.get('SIM') == '1':
        actions = sim_nodes()
    else:
        actions = hw_nodes()
    return LaunchDescription(actions)
""",
    "ifexp": """
def generate_launch_description():
    return LaunchDescription(sim_nodes() if os.environ.get('SIM') else hw_nodes())
""",
    "dict_dispatch": """
def generate_launch_description():
    return LaunchDescription({'sim': sim_nodes, 'hw': hw_nodes}[os.environ.get('MODE', 'hw')]())
""",
    "opaque_condition": """
def generate_launch_description():
    sim = LaunchConfiguration('sim')
    return LaunchDescription([
        OpaqueFunction(function=sim_nodes, condition=IfCondition(sim)),
        OpaqueFunction(function=hw_nodes, condition=UnlessCondition(sim)),
    ])
""",
    "early_return": """
def generate_launch_description():
    if os.environ.get('SIM') == '1':
        return LaunchDescription(sim_nodes())
    return LaunchDescription(hw_nodes())
""",
}

_REACH_SUFFIX = "(in different functions; the file does not show that both are used in one launch)"


def _duplicates(tmp_path, source, name="dup.launch.py"):
    return [i for i in validate_file(write_launch_file(tmp_path, name, source)) if "Duplicate" in i.message]


class TestNodesWithUnpackedOptions:
    """Node(name='x', **options): namespace= and condition= may come from the dict."""

    @staticmethod
    def _source(options, before=""):
        node = f"Node(package='p', executable='e', name='talker', {options})"
        return ("from launch import LaunchDescription\nfrom launch_ros.actions import Node\n\n" + before + "\n\n"
                "def generate_launch_description():\n"
                f"    return LaunchDescription([\n        {node},\n        {node},\n    ])\n")

    @pytest.mark.parametrize("options, before", [
        ("**COMMON", "COMMON = {'output': 'screen', 'respawn': True}"),
        ("**COMMON", "COMMON = dict(output='screen', parameters=[{'rate': 5}])"),
        ("**COMMON", "COMMON = {'output': 'screen'}\nprint(COMMON['output'], {**COMMON})"),
        ("**{'output': 'screen'}", ""),
        ("namespace='front', **COMMON", "COMMON = {'output': 'screen'}"),
        ("**COMMON", "COMMON: dict = {'output': 'screen'}"),
        ("**COMMON", "BASE = {'output': 'screen'}\nCOMMON = {**BASE, 'respawn': True}"),
        ("**COMMON", "BASE = {'output': 'screen'}\nCOMMON = dict(**BASE, respawn=True)"),
        ("**COMMON", "COMMON = {'output': 'screen'}\n\n\ndef other():\n    COMMON = {'output': 'log'}"),
        ("**COMMON", "COMMON = {'output': 'screen'}\nprint(COMMON.get('output'), list(COMMON.items()))"),
    ], ids=["dict", "dict()", "read elsewhere", "in the call", "with a namespace", "annotated", "unpacked", "dict(**x)",
            "one more of the name", "get() and items()"])
    def test_a_dict_written_without_a_namespace_changes_nothing(self, tmp_path, options, before):
        (issue,) = _duplicates(tmp_path, self._source(options, before))
        assert issue.severity == "error"

    @pytest.mark.parametrize("options, before", [
        ("**COMMON", "COMMON = {'output': 'screen', 'namespace': pick()}"),
        ("**COMMON", "COMMON = dict(output='screen', condition=pick())"),
        ("**COMMON", "COMMON = {'output': 'screen', pick(): 'x'}"),
        ("**COMMON", "COMMON = {'output': 'screen', **pick()}"),
        ("**COMMON", "COMMON = dict(pick())"),
        ("**COMMON", "COMMON = {}\nCOMMON['namespace'] = pick()"),
        ("**COMMON", "COMMON = {}\nCOMMON.update(namespace=pick())"),
        ("**COMMON", "COMMON = {}\nfill(COMMON)"),
        ("**COMMON", "COMMON = {}\nOTHER = COMMON\nOTHER['namespace'] = pick()"),
        ("**COMMON", "COMMON = {}\nCOMMON |= pick()"),
        ("**COMMON", "COMMON = {}\nif pick():\n    COMMON = {'namespace': 'front'}"),
        ("**COMMON", "COMMON: dict = pick()"),
        ("**pick()", ""),
        ("**COMMON", "COMMON = OTHER = {}\nOTHER['namespace'] = pick()"),
        ("**COMMON", "BASE = {'namespace': pick()}\nCOMMON = {**BASE, 'respawn': True}"),
        ("**COMMON", "COMMON = {'output': 'screen'}\nCOMMON = {**COMMON, pick(): 1}"),
        ("**COMMON", "COMMON = {'output': 'screen'}\nCOMMON = {**COMMON}"),
    ], ids=["namespace", "condition", "computed key", "unpacked", "dict(x)", "item", "update", "given away",
            "second name", "|=", "bound twice", "annotated", "call", "two names", "unpacked namespace",
            "unpacks itself with more", "unpacks itself"])
    def test_a_dict_that_may_pass_a_namespace_is_not_compared(self, tmp_path, options, before):
        assert _duplicates(tmp_path, self._source(options, before)) == []

    def test_a_fallback_to_none_keeps_the_import(self, tmp_path):
        source = self._source("output='log'").replace(
            "from launch_ros.actions import Node\n",
            "try:\n    from launch_ros.actions import Node\nexcept ImportError:\n    Node = None\n")
        (issue,) = _duplicates(tmp_path, source)
        assert issue.severity == "error"
        assert _duplicates(tmp_path, source.replace("launch_ros.actions", "rclpy.node")) == []


class TestReachabilityDuplicates:
    @pytest.mark.parametrize("shape", [*_ALTERNATIVES, "method"])
    def test_alternative_helpers_are_warnings(self, tmp_path, shape):
        source = _METHOD if shape == "method" else _HELPERS + _ALTERNATIVES[shape]
        dups = _duplicates(tmp_path, source)
        assert [d.severity for d in dups] == ["warning"]
        assert dups[0].message.endswith(_REACH_SUFFIX)
        assert run_script(str(tmp_path / "dup.launch.py")).returncode == 0

    @pytest.mark.parametrize("entry", [
        pytest.param("""
def generate_launch_description():
    return LaunchDescription(sim_nodes() + hw_nodes())
""", id="entry_calls_both"),
        pytest.param("""
def build():
    with open(os.devnull):
        nodes = sim_nodes()
    return LaunchDescription(nodes + hw_nodes())


generate_launch_description = build
""", id="alias_entry"),
        pytest.param("""
def generate_launch_description():
    return LaunchDescription([OpaqueFunction(function=sim_nodes), hw_nodes()[0]])
""", id="opaque_function"),
    ])
    def test_helpers_the_entry_point_always_runs_stay_errors(self, tmp_path, entry):
        dups = _duplicates(tmp_path, _HELPERS + entry)
        assert [d.severity for d in dups] == ["error"]
        assert dups[0].message.endswith("(first defined at line 11)")

    def test_a_helper_and_the_function_that_always_calls_it_are_one_component(self, tmp_path):
        source = _HELPERS + """

def mk():
    controller = Node(package='p', executable='e', name='mk', output='screen')
    return [controller]


def sim_setup():
    extra = Node(package='p', executable='e', name='mk', output='screen')
    return mk() + [extra]


def generate_launch_description():
    return LaunchDescription(sim_setup() if os.environ.get('SIM') else [])
"""
        dups = [d for d in _duplicates(tmp_path, source) if "'mk'" in d.message]
        assert [d.severity for d in dups] == ["error"]

    @pytest.mark.parametrize("definition", [
        pytest.param("def unused():\n    return mk()\n", id="def"),
        pytest.param("class Unused:\n    def build(self):\n        return mk()\n", id="method"),
    ])
    def test_a_def_statement_does_not_run_the_calls_in_its_body(self, tmp_path, definition):
        source = ("from launch import LaunchDescription\nfrom launch_ros.actions import Node\n\n\n"
                  + definition + """

def mk():
    controller = Node(package='p', executable='e', name='mk', output='screen')
    return [controller]


def generate_launch_description():
    extra = Node(package='p', executable='e', name='mk', output='screen')
    return LaunchDescription([extra])
""")
        dups = _duplicates(tmp_path, source)
        assert [d.severity for d in dups] == ["warning"]
        assert dups[0].message.endswith(_REACH_SUFFIX)
        # Once the entry point calls mk, both are built in one launch.
        called = source.replace("LaunchDescription([extra])", "LaunchDescription(mk() + [extra])")
        assert [d.severity for d in _duplicates(tmp_path, called)] == ["error"]

    def test_a_helper_reached_from_two_alternatives_is_a_warning(self, tmp_path):
        source = _HELPERS + """

def mk():
    controller = Node(package='p', executable='e', name='mk', output='screen')
    return [controller]


def sim_setup():
    extra = Node(package='p', executable='e', name='mk', output='screen')
    return mk() + [extra]


def hw_setup():
    return mk()


def generate_launch_description():
    return LaunchDescription(sim_setup() if os.environ.get('SIM') else hw_setup())
"""
        dups = [d for d in _duplicates(tmp_path, source) if "'mk'" in d.message]
        assert [d.severity for d in dups] == ["warning"]
        assert dups[0].message.endswith(_REACH_SUFFIX)

    def test_two_nodes_in_one_helper_stay_an_error(self, tmp_path):
        source = _HELPERS.replace("    return [controller]\n\n\ndef hw_nodes",
                                  "    spare = Node(package='p', executable='e', name='cm', output='screen')\n"
                                  "    return [controller, spare]\n\n\ndef hw_nodes") + _ALTERNATIVES["ifexp"]
        dups = _duplicates(tmp_path, source)
        assert [d.severity for d in dups] == ["error", "warning"]
        assert dups[0].message == "Duplicate node name 'cm' in namespace '' (first defined at line 11)"

    def test_opaque_function_and_an_unconditional_node(self, tmp_path):
        # Both start at launch. The helper's node is assigned to a variable:
        # an error. Built in its return statement it carries the return's
        # flow marker and stays the warning it was (under-reported).
        entry = """
def generate_launch_description():
    controller = Node(package='controller_manager', executable='ros2_control_node', name='cm', output='screen')
    return LaunchDescription([OpaqueFunction(function=sim_nodes), controller])
"""
        source = _HELPERS.split("\n\ndef hw_nodes")[0] + "\n" + entry
        assert [d.severity for d in _duplicates(tmp_path, source)] == ["error"]
        direct = source.replace(
            "    controller = Node(package='controller_manager', executable='ros2_control_node', name='cm', "
            "output='screen')\n    return [controller]",
            "    return [Node(package='controller_manager', executable='ros2_control_node', name='cm', "
            "output='screen')]")
        dups = _duplicates(tmp_path, direct, "direct.launch.py")
        assert [d.severity for d in dups] == ["warning"]
        assert "conditional; collides" in dups[0].message

    def test_mutual_recursion_terminates(self, tmp_path):
        source = _HELPERS + """

def ping(n=0):
    controller = Node(package='p', executable='e', name='loop', output='screen')
    return [controller] + pong(n + 1)


def pong(n=0):
    controller = Node(package='p', executable='e', name='loop', output='screen')
    return [controller] + ping(n + 1)


def generate_launch_description():
    return LaunchDescription(sim_nodes() + hw_nodes())
"""
        dups = _duplicates(tmp_path, source)
        assert [(d.severity, d.message.split("'")[1]) for d in dups] == [("error", "cm"), ("warning", "loop")]

    def test_a_file_without_an_entry_point_is_compared_as_before(self, tmp_path):
        source = _HELPERS + "\n\nACTIONS = sim_nodes() if os.environ.get('SIM') else hw_nodes()\n"
        assert [d.severity for d in _duplicates(tmp_path, source)] == ["error"]

    @pytest.mark.no_cover
    def test_two_thousand_functions_are_linear(self, tmp_path):
        chain = "".join(f"def f{i}():\n    return f{i + 1}()\n\n\n" for i in range(2000))
        fan = "".join(f"def g{i}():\n    return f0() + f{i}()\n\n\n" for i in range(2000))
        source = (_HELPERS + "\n\n" + chain + "def f2000():\n    return []\n\n\n" + fan
                  + "def generate_launch_description():\n    return LaunchDescription(g0() if X else [])\n")
        used = cpu_clock()
        validate_file(write_launch_file(tmp_path, "big.launch.py", source))
        assert used() < 5

    def test_duplicate_wording_is_neutral(self, tmp_path):
        sources = [_HELPERS + body for body in _ALTERNATIVES.values()] + [
            _METHOD, DUPLICATE_NODES, OPAQUE_EXCLUSIVE_RETURNS,
            _HELPERS + "\ndef generate_launch_description():\n    return LaunchDescription(sim_nodes() + hw_nodes())\n"]
        messages = [d.message for n, s in enumerate(sources) for d in _duplicates(tmp_path, s, f"d{n}.launch.py")]
        assert len(messages) == len(sources)
        for message in messages:
            for word in ("refuse", "reject", "fails to start", "will not launch"):
                assert word not in message.lower(), message


# --- nodes, pushes and lists that a local name holds -----------------------

_PLACES = """from launch import LaunchDescription
from launch.actions import ACTIONS
from launch.conditions import IfCondition, UnlessCondition
from launch.event_handlers import OnProcessExit
from launch.substitutions import EnvironmentVariable, LaunchConfiguration
from launch_ros.actions import Node, PUSH
from my_shim import pick, wrap

""".replace("ACTIONS", ", ".join((
    "DeclareLaunchArgument", "GroupAction", "IncludeLaunchDescription", "LogInfo", "OpaqueFunction",
    "RegisterEventHandler", "SetEnvironmentVariable", "SetLaunchConfiguration", "TimerAction")))
_ENTRY = "\ndef generate_launch_description():\n"
_NODES = "    a = NODE\n    b = NODE\n"
_ELSEWHERE = "GroupAction([PUSH('elsewhere'), Node(package='p', executable='e', name='x', output='screen')])"

# Called twice, once inside of a group, these start node b of the first call and node a of the second in 'one'.
_ROBOT = "    a = NODE\n    b = NODE\n    return GroupAction([a, GroupAction([PUSH('one'), b])])\n\n"
_ROBOT_BY_HELPER = "\ndef robot():\n" + _ROBOT + "\ndef outer():\n    return robot()\n\n" + _ENTRY
_ROBOT_BY_METHOD = "\nclass Robot:\n    def actions(self):\n" + _ROBOT.replace("    ", "        ") + _ENTRY

# Two nodes of one name that never start together in one namespace.
_APART = {
    "nodes": _ENTRY + _NODES + """
    return LaunchDescription([GroupAction([PUSH('one'), a]), GroupAction([PUSH('two'), b])])
""",
    "names with a type": _ENTRY + """
    a: Node = NODE
    b: Node = NODE
    return LaunchDescription([GroupAction([PUSH('one'), a]), GroupAction([PUSH('two'), b])])
""",
    "pushes": _ENTRY + """
    one = PUSH('one')
    two = PUSH('two')
    return LaunchDescription([GroupAction([one, NODE]), GroupAction([two, NODE])])
""",
    "groups": _ENTRY + _NODES + """
    one = PUSH('one')
    first = GroupAction(actions=[one, a])
    second = GroupAction(actions=[PUSH('two'), b])
    return LaunchDescription([first, second])
""",
    "lists": _ENTRY + _NODES + """
    first = [PUSH('one'), a]
    second = [b]
    return LaunchDescription([GroupAction(first), GroupAction(actions=[PUSH('two'), *second])])
""",
    "module": "a = NODE\nb = NODE\n\n" + _ENTRY + """
    return LaunchDescription([GroupAction([PUSH('one'), a]), GroupAction([PUSH('two'), b])])
""",
    "add_action": _ENTRY + _NODES + """
    group = GroupAction([PUSH('one'), a])
    ld = LaunchDescription()
    ld.add_action(group)
    ld.add_action(GroupAction([PUSH('two'), b]))
    return ld
""",
    "built": _ENTRY + _NODES + """
    first = [PUSH('one')]
    first.append(a)
    second = []
    second += [PUSH('two')]
    second.extend([b])
    return LaunchDescription([GroupAction(first), GroupAction(second)])
""",
    "conditions": _ENTRY + _NODES + """
    x = Node(package='p', executable='e', name='x', output='screen')
    sim = LaunchConfiguration('sim')
    return LaunchDescription([
        wrap(x), GroupAction([a], condition=IfCondition(sim)), GroupAction([b], condition=UnlessCondition(sim))])
""",
    "one in a group": _ENTRY + _NODES + "    return LaunchDescription([a, GroupAction([PUSH('two'), b])])\n",
    "watched": _ENTRY + _NODES + """
    from launch.actions import EmitEvent
    from launch.events import matches_action
    from launch.events.process import ShutdownProcess
    done = RegisterEventHandler(OnProcessExit(target_action=a, on_exit=[]))
    stop = EmitEvent(event=ShutdownProcess(process_matcher=matches_action(a)))
    return LaunchDescription([GroupAction([PUSH('one'), a]), GroupAction([PUSH('two'), b]), done, stop])
""",
    "scoped groups": _ENTRY + _NODES + """
    first = GroupAction([PUSH('one'), a], scoped=True, forwarding=True)
    return LaunchDescription([first, GroupAction([PUSH('two'), b], scoped=True)])
""",
    "pushes by another name": """
from launch_ros.actions import PUSH as Prefix

""" + _ENTRY + _NODES + """
    one = Prefix('one')
    return LaunchDescription([GroupAction([one, a]), GroupAction([one]), b])
""",
    "a push in two groups": _ENTRY + _NODES + """
    one = PUSH('one')
    return LaunchDescription([GroupAction([one, a]), GroupAction([one]), GroupAction([PUSH('two'), b])])
""",
    "keywords": _ENTRY + _NODES + """
    ld = LaunchDescription(initial_entities=[GroupAction([PUSH('one'), a])])
    ld.add_action(action=b)
    return ld
""",
    "names bound below": _ENTRY + """
    return LaunchDescription([GroupAction([PUSH('one'), a]), GroupAction([PUSH('two'), b])])


a = NODE
b = NODE
""",
    "a group in a loop": _ENTRY + _NODES + """
    ld = LaunchDescription([b])
    for _ in range(pick('robots')):
        actions = [PUSH('one'), a]
        ld.add_action(GroupAction(actions))
    return ld
""",
    "conditions that exclude each other": _ENTRY + _NODES + """
    sim = LaunchConfiguration('sim')
    inner = GroupAction([a, b], condition=IfCondition(sim))
    return LaunchDescription([GroupAction([inner], condition=UnlessCondition(sim))])
""",
    "started again by a handler": _ENTRY + """
    a = NODE
    return LaunchDescription([GroupAction([
        PUSH('one'), a, RegisterEventHandler(OnProcessExit(target_action=a, on_exit=[NODE]))])])
""",
    "a description from a helper": """
def build():
    a = NODE
    b = NODE
    return LaunchDescription([a, GroupAction([PUSH('two'), b])])

""" + _ENTRY + "    return build()\n",
    "a list and more groups": _ENTRY + _NODES + """
    nodes = [a]
    return LaunchDescription(nodes + [GroupAction([PUSH('two'), b])])
""",
    "a timer outside of the groups": _ENTRY + _NODES + """
    return LaunchDescription([TimerAction(period=1.0, actions=[a]), GroupAction([PUSH('two'), b])])
""",
    "a push in a timer": _ENTRY + _NODES + """
    return LaunchDescription([TimerAction(period=1.0, actions=[PUSH('one'), a]), b])
""",
    "a handler with unpacked arguments": _ENTRY + _NODES + """
    handler = RegisterEventHandler(OnProcessExit(**pick('arguments')))
    return LaunchDescription([GroupAction([PUSH('one'), a]), GroupAction([PUSH('two'), b]), handler])
""",
    "a description in a name": _ENTRY + """
    inner = LaunchDescription([NODE])
    return LaunchDescription([NODE, GroupAction([PUSH('one'), inner])])
""",
    "two returns of a helper": """
def robot():
    a = NODE
    b = NODE
    if pick('front'):
        return GroupAction([PUSH('one'), a])
    return GroupAction([PUSH('two'), b])

""" + _ENTRY + "    return LaunchDescription([robot()])\n",
    "a helper called once by a helper": _ROBOT_BY_HELPER + "    return LaunchDescription([outer()])\n",
    "lists that another block fills": _ENTRY + _NODES + """
    first = [PUSH('one')]
    second = [PUSH('two')]
    if pick('robots'):
        first.append(a)
        second += [b]
    return LaunchDescription([GroupAction(first), GroupAction(second)])
""",
    "a class name of the same spelling": """
a = NODE


class Robot:
    a = 1

    def actions(self):
        return GroupAction([PUSH('one'), a])

""" + _ENTRY + """
    b = NODE
    return LaunchDescription([Robot().actions(), GroupAction([PUSH('two'), b])])
""",
    "groups of two helpers": """
def one():
    a = NODE
    return GroupAction([PUSH('one'), a])


def two():
    b = NODE
    return GroupAction([PUSH('two'), b])

""" + _ENTRY + "    return LaunchDescription([one(), two()])\n",
    "alternatives, one not scoped": _ENTRY + _NODES + """
    sim = LaunchConfiguration('sim')
    return LaunchDescription([
        GroupAction([PUSH('one'), a], scoped=False, condition=IfCondition(sim)),
        GroupAction([b], condition=UnlessCondition(sim))])
""",
    "groups of two branches": _ENTRY + _NODES + """
    if pick('front'):
        group = GroupAction([PUSH('one'), a])
    else:
        group = GroupAction([PUSH('two'), b])
    return LaunchDescription([group])
""",
    "groups that helpers return": "\ndef front():\n    a = NODE\n    return GroupAction([PUSH('one'), a])\n" + """
def rear():
    a = NODE
    return GroupAction([PUSH('two'), a])
""" + _ENTRY + "    return LaunchDescription([front(), rear()])\n",
    "lists that helpers return": "\ndef front():\n    a = NODE\n    return [PUSH('one'), a]\n" + """
def rear():
    a = NODE
    return [PUSH('two'), a]
""" + _ENTRY + "    return LaunchDescription([GroupAction(front()), GroupAction(rear())])\n",
    "groups below one namespace set at launch": _ENTRY + _NODES + """
    robot = LaunchConfiguration('robot')
    return LaunchDescription([GroupAction([
        PUSH(robot), a, GroupAction([PUSH('arm'), b])])])
""",
    "groups after a list of arguments": _ENTRY + _NODES + """
    arguments = []
    arguments.append(DeclareLaunchArgument('x', default_value='', description='x'))
    return LaunchDescription(arguments + [GroupAction([PUSH('one'), a]), GroupAction([PUSH('two'), b])])
""",
    "groups added to a list of arguments": _ENTRY + _NODES + """
    arguments = [DeclareLaunchArgument(n, default_value='', description=n) for n in ('x', 'y')]
    ld = LaunchDescription(arguments)
    ld.add_action(GroupAction([PUSH('one'), a]))
    ld.add_action(GroupAction([PUSH('two'), b]))
    return ld
""",
    "conditions in names": _ENTRY + _NODES + """
    sim = LaunchConfiguration('sim')
    real = UnlessCondition(sim)
    return LaunchDescription([GroupAction([PUSH('one'), a], condition=IfCondition(sim)),
                              GroupAction([PUSH('one'), b], condition=real)])
""",
    "alternatives below another condition": _ENTRY + _NODES + """
    sim = LaunchConfiguration('sim')
    slam = GroupAction([b], condition=IfCondition(LaunchConfiguration('slam')))
    return LaunchDescription([GroupAction([PUSH('one'), a], condition=IfCondition(sim)),
                              GroupAction([PUSH('one'), slam], condition=UnlessCondition(sim))])
""",
    "a description that pushes for what follows it": _ENTRY + _NODES + """
    first = LaunchDescription([PUSH('one')])
    return LaunchDescription([first, a, GroupAction([PUSH('one'), b])])
""",
    "nodes that a launch test names": """
def generate_test_description():
    a = NODE
    b = NODE
    ld = LaunchDescription([GroupAction([PUSH('one'), a]), GroupAction([PUSH('two'), b])])
    return ld, {'a': a, 'b': b}
""",
    "node parameters, and a push in an event handler": """\
from launch.event_handlers import OnProcessStart


def generate_launch_description():
    a = Node(package='p', executable='e', name='d', output='screen', parameters=[{'port': 1}])
    b = Node(package='p', executable='e', name='d', output='screen', parameters=[{'port': 1}])
    return LaunchDescription([
        GroupAction([PUSH('one'), a]),
        RegisterEventHandler(OnProcessStart(target_action=a, on_start=[GroupAction([PUSH('two'), b])])),
    ])
""",
    "namespaces that end differently behind a launch configuration": """
def generate_launch_description():
    a = NODE
    b = NODE
    robot = LaunchConfiguration('robot')
    return LaunchDescription([
        DeclareLaunchArgument('robot', default_value='r'),
        GroupAction([PUSH([robot, '/one']), a]),
        GroupAction([PUSH([robot, '/two']), b]),
    ])
""",
    "namespaces of a format string that end differently": """
def generate_launch_description():
    a = NODE
    b = NODE
    robot = 'r'
    return LaunchDescription([GroupAction([PUSH(f'{robot}/one'), a]), GroupAction([PUSH(f'{robot}/two'), b])])
""",
    "namespaces of a text substitution": """\
from launch.substitutions import TextSubstitution


def generate_launch_description():
    a = NODE
    b = NODE
    return LaunchDescription([
        GroupAction([PUSH(TextSubstitution(text='one')), a]),
        GroupAction([PUSH(TextSubstitution(text='two')), b]),
    ])
""",
    "groups added to a list": """
def generate_launch_description():
    a = NODE
    b = NODE
    nodes = []
    nodes.append(GroupAction([PUSH('one'), a]))
    nodes.append(GroupAction([PUSH('two'), b]))
    return LaunchDescription(nodes)
""",
    "groups in forwarding groups": """
def generate_launch_description():
    a = NODE
    b = NODE
    return LaunchDescription([
        GroupAction([PUSH('one'), a], forwarding=True),
        GroupAction([PUSH('two'), b], forwarding=True),
    ])
""",
    "remappings in one list for two groups": """\
from launch_ros.actions import SetRemap


def generate_launch_description():
    a = NODE
    b = NODE
    remaps = [SetRemap('/tf', 'tf'), SetRemap('/tf_static', 'tf_static')]
    return LaunchDescription([GroupAction([PUSH('one'), *remaps, a]), GroupAction([PUSH('two'), *remaps, b])])
""",
    "groups for each robot of a loop": """
def generate_launch_description():
    ld = LaunchDescription()
    for robot in ('r1', 'r2'):
        a = NODE
        b = NODE
        ld.add_action(GroupAction([PUSH(robot), GroupAction([PUSH('front'), a]), GroupAction([PUSH('rear'), b])]))
    return ld
""",
    "a helper with two groups, called for two robots": """
def robot(ns):
    front = NODE
    rear = NODE
    return GroupAction([PUSH(ns), GroupAction([PUSH('front'), front]), GroupAction([PUSH('rear'), rear])])


def generate_launch_description():
    return LaunchDescription([robot('r1'), robot('r2')])
""",
    "a method for each namespace": """
class Robot:
    def groups(self):
        a = NODE
        b = NODE
        return [GroupAction([PUSH('one'), a]), GroupAction([PUSH('two'), b])]


def generate_launch_description():
    return LaunchDescription(Robot().groups())
""",
    "a namespace pushed for all, and a timer": """
def generate_launch_description():
    a = NODE
    b = NODE
    return LaunchDescription([
        PUSH('robot'),
        GroupAction([PUSH('one'), a]),
        TimerAction(period=1.0, actions=[GroupAction([PUSH('two'), b])]),
    ])
""",
    "a launch file that prints its description": """
def generate_launch_description():
    a = NODE
    b = NODE
    return LaunchDescription([GroupAction([PUSH('one'), a]), b])


if __name__ == '__main__':
    print(generate_launch_description())
""",
    "a context given to functions of launch": """\
from launch.utilities import normalize_to_list_of_substitutions, perform_substitutions
from launch_ros.utilities import get_node_name_count


def setup(context):
    a = NODE
    b = NODE
    get_node_name_count(context, '/d')
    if IfCondition(perform_substitutions(context, normalize_to_list_of_substitutions('true'))).evaluate(context):
        return [GroupAction([PUSH('one'), a]), b]
    return []


def generate_launch_description():
    return LaunchDescription([OpaqueFunction(function=setup)])
""",
    "a helper called in a timer": """
def robot():
    a = NODE
    return GroupAction([a])


def generate_launch_description():
    b = NODE
    return LaunchDescription([TimerAction(period=1.0, actions=[robot()]), GroupAction([PUSH('one'), b])])
""",
    "an absolute namespace in a loop beside a node": """
def robot():
    a = NODE
    return GroupAction([PUSH('/one'), a])


def generate_launch_description():
    b = NODE
    robots = GroupAction([GroupAction([PUSH(ns), robot()]) for ns in ('one', 'two')])
    return LaunchDescription([robots, b])
""",
    "two conditions in a group, and another configuration that is set": """
def generate_launch_description():
    front = NODE
    rear = NODE
    sim = LaunchConfiguration('sim')
    return LaunchDescription([
        SetLaunchConfiguration('log', 'info'),
        DeclareLaunchArgument('sim', default_value='true'),
        GroupAction([
            PUSH('robot'),
            GroupAction([front], condition=IfCondition(sim)),
            GroupAction([rear], condition=UnlessCondition(sim)),
        ]),
    ])
""",
    "a marked launch test": """\
import pytest


@pytest.mark.launch_test
def generate_test_description():
    sim = LaunchConfiguration('sim')
    first = NODE
    second = NODE
    return LaunchDescription([
        DeclareLaunchArgument('sim', default_value='true'),
        GroupAction([first], condition=IfCondition(sim)),
        GroupAction([second], condition=UnlessCondition(sim)),
        launch_testing.actions.ReadyToTest(),
    ])
""",
    "a forwarding group beside an event handler": """
def generate_launch_description():
    a = NODE
    b = NODE
    return LaunchDescription([
        GroupAction([PUSH('one'), a], forwarding=True),
        RegisterEventHandler(OnProcessExit(on_exit=[b])),
    ])
""",
    "an absolute namespace in a helper called twice": """
def robot():
    a = NODE
    return GroupAction([PUSH('/one'), a])


def generate_launch_description():
    b = NODE
    return LaunchDescription([robot(), robot(), GroupAction([PUSH('two/one'), b])])
""",
    "names of arms below one set at launch": """
def generate_launch_description():
    a = NODE
    b = NODE
    ns = LaunchConfiguration('ns')
    return LaunchDescription([
        GroupAction([PUSH([ns, '/left_arm']), a]),
        GroupAction([PUSH([ns, '/right_arm']), b]),
    ])
""",
    "one description that is returned in two places": """
def generate_launch_description():
    a = NODE
    b = NODE
    ld = LaunchDescription([GroupAction([PUSH('one'), a])])
    if pick('sim'):
        return ld
    ld.add_action(GroupAction([PUSH('two'), b]))
    return ld
""",
    "a list filled line by line and taken by a loop": """
def generate_launch_description():
    sim = LaunchConfiguration('sim')
    a = NODE
    b = NODE
    entities = []
    entities.append(GroupAction([a], condition=IfCondition(sim)))
    entities.append(GroupAction([b], condition=UnlessCondition(sim)))
    ld = LaunchDescription()
    for entity in entities:
        ld.add_action(entity)
    return ld
""",
    "a list filled line by line and copied": """
def generate_launch_description():
    sim = LaunchConfiguration('sim')
    a = NODE
    b = NODE
    entities = []
    entities.append(GroupAction([a], condition=IfCondition(sim)))
    entities.append(GroupAction([b], condition=UnlessCondition(sim)))
    return LaunchDescription(list(entities))
""",
    "a list filled line by line and given to a helper": """
def describe(actions):
    return LaunchDescription(actions)


def generate_launch_description():
    sim = LaunchConfiguration('sim')
    a = NODE
    b = NODE
    entities = []
    entities.append(GroupAction([a], condition=IfCondition(sim)))
    entities.append(GroupAction([b], condition=UnlessCondition(sim)))
    return describe(entities)
""",
    "a list filled line by line in a conditional expression": """
def generate_launch_description():
    sim = LaunchConfiguration('sim')
    a = NODE
    b = NODE
    entities = []
    entities.append(GroupAction([a], condition=IfCondition(sim)))
    entities.append(GroupAction([b], condition=UnlessCondition(sim)))
    return LaunchDescription([] + (entities if pick('all') else []))
""",
    "a push added between two nodes of a list": """
def generate_launch_description():
    actions = []
    actions.append(NODE)
    actions.append(PUSH('one'))
    actions.append(NODE)
    return LaunchDescription(actions)
""",
}

# 1.12.1 reported none of these, and the file does not show that the two start together. Nothing reports them.
_NOT_ADDED = {
    "helpers in groups with opposite conditions": """
def simulation():
    driver = NODE
    return GroupAction([PUSH('robot'), driver])


def hardware():
    return GroupAction([PUSH('robot'), NODE])


def generate_launch_description():
    sim = LaunchConfiguration('sim')
    return LaunchDescription([
        DeclareLaunchArgument('sim', default_value='true'),
        GroupAction([simulation()], condition=IfCondition(sim)),
        GroupAction([hardware()], condition=UnlessCondition(sim)),
    ])
""",
    "timers with opposite conditions": """
def generate_launch_description():
    sim = LaunchConfiguration('sim')
    delayed = TimerAction(period=3.0, condition=IfCondition(sim), actions=[NODE])
    return LaunchDescription([
        DeclareLaunchArgument('sim', default_value='true'),
        GroupAction([
            PUSH('arm'),
            delayed,
            TimerAction(period=1.0, condition=UnlessCondition(sim), actions=[NODE]),
        ]),
    ])
""",
    "the parts of a try statement": """
def generate_launch_description():
    ld = LaunchDescription()
    try:
        import camera_driver_that_is_not_installed  # noqa: F401
        ld.add_action(GroupAction([PUSH('front'), NODE]))
    except ImportError:
        fake = NODE
        ld.add_action(GroupAction([PUSH('front'), fake]))
    return ld
""",
    "opposite conditions in a helper called for each robot": """
def robot(name, sim):
    simulated = Node(package='p', executable='e', name='d', output='screen', condition=IfCondition(sim))
    real = Node(package='p', executable='e', name='d', output='screen', condition=UnlessCondition(sim))
    return GroupAction([PUSH(name), simulated, real])


def generate_launch_description():
    sim = LaunchConfiguration('sim')
    return LaunchDescription([
        DeclareLaunchArgument('sim', default_value='true'), robot('robot1', sim), robot('robot2', sim)])
""",
    "opposite conditions, and an included file that sets the flag": """
def generate_launch_description():
    sim = LaunchConfiguration('sim')
    simulated = Node(package='p', executable='e', name='d', output='screen', condition=IfCondition(sim))
    real = Node(package='p', executable='e', name='d', output='screen', condition=UnlessCondition(sim))
    gazebo = IncludeLaunchDescription(
        'other.launch.py', launch_arguments={'sim': 'true'}.items(), condition=IfCondition(sim))
    return LaunchDescription([
        DeclareLaunchArgument('sim', default_value='true'),
        GroupAction([PUSH('robot'), simulated, real]),
        gazebo,
    ])
""",
    "opposite conditions on a flag that Python reads": """
def setup(context):
    sim = LaunchConfiguration('sim').perform(context) == 'true'
    simulated = Node(package='p', executable='e', name='d', output='screen', condition=IfCondition(str(sim)))
    real = Node(package='p', executable='e', name='d', output='screen', condition=UnlessCondition(str(sim)))
    return [GroupAction([PUSH('robot'), simulated, real])]


def generate_launch_description():
    return LaunchDescription([
        DeclareLaunchArgument('sim', default_value='true'), OpaqueFunction(function=setup)])
""",
    "one name for two descriptions": """
def generate_launch_description():
    left_gripper = NODE
    ld = LaunchDescription()
    ld.add_action(GroupAction([PUSH('hand'), left_gripper]))
    left = GroupAction([PUSH('left'), ld])
    ld = LaunchDescription()
    ld.add_action(GroupAction([PUSH('hand'), NODE]))
    right = GroupAction([PUSH('right'), ld])
    return LaunchDescription([left, right])
""",
    "one flag that changes between two groups": """
def generate_launch_description():
    a = NODE
    sim = LaunchConfiguration('sim')
    return LaunchDescription([
        DeclareLaunchArgument('sim', default_value='true'),
        GroupAction([PUSH('one'), a], condition=IfCondition(sim)),
        SetLaunchConfiguration('sim', 'false'),
        GroupAction([PUSH('one'), NODE], condition=IfCondition(sim)),
    ])
""",
    "one flag declared in two groups": """
def generate_launch_description():
    a = NODE
    sim = LaunchConfiguration('sim')
    return LaunchDescription([
        GroupAction([
            DeclareLaunchArgument('sim', default_value='true'),
            GroupAction([PUSH('one'), a], condition=IfCondition(sim)),
        ]),
        GroupAction([
            DeclareLaunchArgument('sim', default_value='false'),
            GroupAction([PUSH('one'), NODE], condition=IfCondition(sim)),
        ]),
    ])
""",
    "a launch file that is also a launch test": """
def generate_test_description():
    a = NODE
    return LaunchDescription([GroupAction([PUSH('one'), a])])


def generate_launch_description():
    return LaunchDescription([GroupAction([PUSH('one'), NODE])])
""",
    "a block that ends early without an error": """
def generate_launch_description():
    import contextlib
    a = NODE
    ld = LaunchDescription()
    with contextlib.suppress(ImportError):
        import gazebo_ros_not_there
        ld.add_action(GroupAction([PUSH('one'), a]))
        return ld
    ld.add_action(GroupAction([PUSH('one'), NODE]))
    return ld
""",
    "a group that nothing places": """
def generate_launch_description():
    a = NODE
    unused = GroupAction([PUSH('one'), a, NODE])
    return LaunchDescription([LogInfo(msg='x')])
""",
    "a description that nothing returns": """
def generate_launch_description():
    a = NODE
    ld = LaunchDescription([GroupAction([PUSH('one'), a])])
    ld.add_action(GroupAction([PUSH('one'), NODE]))
    return LaunchDescription([LogInfo(msg='x')])
""",
    "lists taken by a flag": """\
import os


def generate_launch_description():
    sim = os.environ.get('E_sim') == '1'
    a = NODE
    return LaunchDescription([GroupAction([PUSH('one'), *[a] * sim, *[NODE] * (not sim)])])
""",
    "helpers called in two branches": """\
import os


def simulation():
    a = NODE
    return GroupAction([PUSH('robot'), a])


def hardware():
    return GroupAction([PUSH('robot'), NODE])


def generate_launch_description():
    ld = LaunchDescription()
    if os.environ.get('E_sim') == '1':
        ld.add_action(simulation())
    else:
        ld.add_action(hardware())
    return ld
""",
    "a flag that a function sets": """
def toggle(context):
    context.launch_configurations['sim'] = 'false'


def generate_launch_description():
    sim = LaunchConfiguration('sim')
    a = NODE
    return LaunchDescription([
        DeclareLaunchArgument('sim', default_value='true'),
        GroupAction([PUSH('one'), a], condition=IfCondition(sim)),
        OpaqueFunction(function=toggle),
        GroupAction([PUSH('one'), NODE], condition=IfCondition(sim)),
    ])
""",
    "two lists of one event handler": """
def generate_launch_description():
    a = NODE

    def again(event, context):
        if event.returncode:
            return [GroupAction([PUSH('one'), a])]
        return [GroupAction([PUSH('one'), NODE])]

    return LaunchDescription([RegisterEventHandler(OnProcessExit(on_exit=again))])
""",
    "namespaces that a command prints": """\
from launch.substitutions import Command


def generate_launch_description():
    a = NODE
    return LaunchDescription([
        GroupAction([PUSH(Command(['sh -c "printf n$(date +%N)"'])), a]),
        GroupAction([PUSH(Command(['sh -c "printf n$(date +%N)"'])), NODE]),
    ])
""",
    "namespaces that a command prints, in one group": """\
from launch.substitutions import Command


def generate_launch_description():
    a = NODE
    return LaunchDescription([
        GroupAction([
            GroupAction([PUSH(Command(['sh -c "printf n$(date +%N)"'])), a]),
            GroupAction([PUSH(Command(['sh -c "printf n$(date +%N)"'])), NODE]),
        ]),
    ])
""",
    "a list changed by a second name": """
def generate_launch_description():
    a = NODE
    ns = ['one']
    more = ns
    first = GroupAction([PUSH(ns), a])
    more.append('_b')
    return LaunchDescription([first, GroupAction([PUSH(ns), NODE])])
""",
    "a node and an event handler in one group": """\
from launch.actions import ExecuteProcess


def generate_launch_description():
    p = ExecuteProcess(cmd=['x'], condition=IfCondition('false'))
    a = NODE
    return LaunchDescription([
        p,
        GroupAction([
            PUSH('one'),
            RegisterEventHandler(OnProcessExit(target_action=p, on_exit=[a])),
            GroupAction([PUSH('/'), NODE]),
        ]),
    ])
""",
    "nodes of two exception handlers": """
def generate_launch_description():
    ld = LaunchDescription()
    try:
        import not_there
    except ImportError:
        a = NODE
        ld.add_action(GroupAction([PUSH('one'), a]))
    except ValueError:
        ld.add_action(GroupAction([PUSH('one'), NODE]))
    return ld
""",
    "a launch configuration named ros_namespace": """
def generate_launch_description():
    a = NODE
    return LaunchDescription([GroupAction([PUSH('one'), a, SetLaunchConfiguration('ros_namespace', 'two'), NODE])])
""",
    "a block that a missing module may end": """\
import contextlib


def generate_launch_description():
    a = NODE
    ld = LaunchDescription()
    with contextlib.suppress(ImportError):
        import not_there
        ld.add_action(GroupAction([PUSH('one'), a]))
    ld.add_action(GroupAction([PUSH('one'), NODE]))
    return ld
""",
    "a block that returns": """
def generate_launch_description():
    a = NODE
    ld = LaunchDescription()
    with open(__file__):
        if pick('sim'):
            ld.add_action(GroupAction([PUSH('one'), a]))
            return ld
    ld.add_action(GroupAction([PUSH('one'), NODE]))
    return ld
""",
    "a helper called in a loop that may not run": """
def robot():
    a = NODE
    return GroupAction([PUSH('one'), a, LogInfo(msg='x')]), GroupAction([PUSH('one'), NODE])


def generate_launch_description():
    ld = LaunchDescription()
    for _ in pick('none'):
        for group in robot():
            ld.add_action(group)
    return ld
""",
    "functions that may leave with return": """
def setup_sim(context):
    if LaunchConfiguration('sim').perform(context) != 'true':
        return
    a = NODE
    return [GroupAction([PUSH('one'), a])]


def setup_real(context):
    if LaunchConfiguration('sim').perform(context) == 'true':
        return
    return [GroupAction([PUSH('one'), NODE])]


def generate_launch_description():
    return LaunchDescription([OpaqueFunction(function=setup_sim), OpaqueFunction(function=setup_real)])
""",
    "functions that may leave with return None": """
def setup_sim(context):
    if LaunchConfiguration('sim').perform(context) != 'true':
        return None
    a = NODE
    return [GroupAction([PUSH('one'), a])]


def setup_real(context):
    if LaunchConfiguration('sim').perform(context) == 'true':
        return None
    return [GroupAction([PUSH('one'), NODE])]


def generate_launch_description():
    return LaunchDescription([OpaqueFunction(function=setup_sim), OpaqueFunction(function=setup_real)])
""",
    "results of helpers placed in two branches": """
def sim_robot():
    a = NODE
    return GroupAction([PUSH('one'), a])


def real_robot():
    return GroupAction([PUSH('one'), NODE])


def generate_launch_description():
    sim = sim_robot()
    real = real_robot()
    ld = LaunchDescription()
    if pick('sim'):
        ld.add_action(sim)
    else:
        ld.add_action(real)
    return ld
""",
    "results of helpers placed in two returns": """
def sim_robot():
    a = NODE
    return GroupAction([PUSH('one'), a])


def real_robot():
    return GroupAction([PUSH('one'), NODE])


def generate_launch_description():
    sim = sim_robot()
    real = real_robot()
    if pick('sim'):
        return LaunchDescription([sim])
    return LaunchDescription([real])
""",
    "two descriptions of which one is returned": """
def generate_launch_description():
    a = NODE
    real = LaunchDescription([GroupAction([PUSH('one'), a])])
    sim = LaunchDescription([GroupAction([PUSH('one'), NODE])])
    if pick('sim'):
        return sim
    return real
""",
    "two descriptions filled line by line": """
def generate_launch_description():
    a = NODE
    real = LaunchDescription()
    real.add_action(GroupAction([PUSH('one'), a]))
    sim = LaunchDescription()
    sim.add_action(GroupAction([PUSH('one'), NODE]))
    return sim if pick('sim') else real
""",
    "an absolute namespace in a conditional expression": """
def generate_launch_description():
    a = NODE
    second = False
    return LaunchDescription([
        GroupAction([PUSH('front'), a]),
        Node(package='p', executable='e', name='d', output='screen',
             namespace='/front') if second else LogInfo(msg='one'),
    ])
""",
    "an absolute namespace in a conditional expression, before the group": """
def generate_launch_description():
    a = NODE
    second = False
    return LaunchDescription([
        Node(package='p', executable='e', name='d', output='screen',
             namespace='/front') if second else LogInfo(msg='one'),
        GroupAction([PUSH('front'), a]),
    ])
""",
    "a block of a context manager of the file": """\
import contextlib


@contextlib.contextmanager
def optional(name):
    try:
        yield
    except KeyError:
        print('skipped', name)


def generate_launch_description():
    a = NODE
    ld = LaunchDescription()
    with optional('old'):
        {}['old']
        ld.add_action(GroupAction([PUSH('one'), a]))
    ld.add_action(GroupAction([PUSH('one'), NODE]))
    return ld
""",
    "no push, two returns with opposite conditions that may change": """
def generate_launch_description():
    gui = LaunchConfiguration('gui')
    if pick('sim'):
        a = Node(package='p', executable='e', name='d', output='screen', condition=UnlessCondition(gui))
        return LaunchDescription([DeclareLaunchArgument('gui', default_value='true'), a])
    b = Node(package='p', executable='e', name='d', output='screen', condition=IfCondition(gui))
    return LaunchDescription([DeclareLaunchArgument('gui', default_value='true'), b])
""",
    "no push, two returns with opposite conditions on a variable of the environment": """
def generate_launch_description():
    if pick('sim'):
        a = Node(
            package='p',
            executable='e',
            name='d',
            output='screen',
            condition=UnlessCondition(EnvironmentVariable('GUI')))
        return LaunchDescription([a])
    b = Node(
        package='p',
        executable='e',
        name='d',
        output='screen',
        condition=IfCondition(EnvironmentVariable('GUI')))
    return LaunchDescription([b])
""",
    "a function that may leave with other nodes": """
def generate_launch_description():
    a = NODE
    ld = LaunchDescription()
    if pick('none'):
        return LaunchDescription([GroupAction([PUSH('one'), a])])
    ld.add_action(GroupAction([PUSH('one'), NODE]))
    return ld
""",
    "a block of a class of the file": """
class Quiet:
    def __enter__(self):
        return self

    def __exit__(self, *error):
        return True


def generate_launch_description():
    a = NODE
    ld = LaunchDescription()
    with Quiet():
        ld.add_action(GroupAction([PUSH('one'), a]))
    ld.add_action(GroupAction([PUSH('one'), NODE]))
    return ld
""",
    "a block of an instance of a class of the file": """
class Block:
    def __enter__(self):
        return self

    def __exit__(self, *error):
        return True


BLOCK = Block()


def generate_launch_description():
    a = NODE
    ld = LaunchDescription()
    with BLOCK:
        ld.add_action(GroupAction([PUSH('one'), a]))
    ld.add_action(GroupAction([PUSH('one'), NODE]))
    return ld
""",
    "a block of what a function makes from a class of the file": """
class Block:
    def __enter__(self):
        return self

    def __exit__(self, *error):
        return self.ends


def block():
    return Block()


def generate_launch_description():
    a = NODE
    ld = LaunchDescription()
    with block():
        ld.add_action(GroupAction([PUSH('one'), a]))
    ld.add_action(GroupAction([PUSH('one'), NODE]))
    return ld
""",
    "a block of a class of the file that inherits its end": """
class Block(contextlib.suppress):
    pass


def generate_launch_description():
    a = NODE
    ld = LaunchDescription()
    with Block():
        ld.add_action(GroupAction([PUSH('one'), a]))
    ld.add_action(GroupAction([PUSH('one'), NODE]))
    return ld
""",
    "a block of a manager of the file that uses suppress": """
@contextlib.contextmanager
def block():
    with contextlib.suppress(KeyError):
        yield


def generate_launch_description():
    a = NODE
    ld = LaunchDescription()
    with block():
        ld.add_action(GroupAction([PUSH('one'), a]))
    ld.add_action(GroupAction([PUSH('one'), NODE]))
    return ld
""",
    "a block of suppress under another name": """\
from contextlib import suppress as ignoring


def generate_launch_description():
    a = NODE
    ld = LaunchDescription()
    with ignoring(KeyError):
        ld.add_action(GroupAction([PUSH('one'), a]))
    ld.add_action(GroupAction([PUSH('one'), NODE]))
    return ld
""",
    "a block of suppress in a variable": """
BLOCK = contextlib.suppress(KeyError)


def generate_launch_description():
    a = NODE
    ld = LaunchDescription()
    with BLOCK:
        ld.add_action(GroupAction([PUSH('one'), a]))
    ld.add_action(GroupAction([PUSH('one'), NODE]))
    return ld
""",
}

# Together on Humble only, or on every distribution but Humble.
_ON_HUMBLE = {
    "one behind a timer in its group": _ENTRY + """
    a = NODE
    return LaunchDescription([GroupAction([PUSH('one'), NODE, TimerAction(period=1.0, actions=[a])])])
""",
    "a push in a timer, and a second timer": """
def generate_launch_description():
    a = NODE
    b = NODE
    return LaunchDescription([
        TimerAction(period=1.0, actions=[PUSH('x'), a]),
        TimerAction(period=3.0, actions=[b]),
    ])
""",
    "a timer in a group, and a node after it": """
def generate_launch_description():
    a = NODE
    return LaunchDescription([GroupAction([PUSH('one'), TimerAction(period=1.0, actions=[a])]), NODE])
""",
    "a group with a timer in a variable": """
def generate_launch_description():
    v1 = GroupAction([PUSH('x'), TimerAction(period=1.0, actions=[NODE])])
    return LaunchDescription([v1, NODE])
""",
    "a timer in a group beside a node of that group": """
def generate_launch_description():
    a = NODE
    return LaunchDescription([GroupAction([PUSH('one'), a, TimerAction(period=1.0, actions=[NODE])])])
""",
}

# A known limit: one of the nodes is written below a push, and the check cannot tell where the other one is
# placed, or what that push is. Two such nodes are not compared, also when they do share a namespace.
_NOT_COMPARED = {
    "a group that a call may move": _ENTRY + """
    a = NODE
    return LaunchDescription([wrap(GroupAction([PUSH('one'), a])), GroupAction([PUSH('one'), NODE])])
""",
    "a description that a call may move": _ENTRY + """
    a = NODE
    return LaunchDescription([
        wrap(GroupAction([PUSH('one'), LaunchDescription([a])])), GroupAction([PUSH('one'), NODE])])
""",
}

# Real duplicates, and nodes that no local variable holds: these keep their verdict.
_TOGETHER = {
    "one namespace": _ENTRY + _NODES + """
    return LaunchDescription([GroupAction([PUSH('one'), a]), GroupAction([PUSH('one'), b])])
""",
    "one push": _ENTRY + _NODES + """
    one = PUSH('one')
    return LaunchDescription([GroupAction([one, a]), GroupAction([one, b])])
""",
    "one group": _ENTRY + _NODES + "    return LaunchDescription([GroupAction([PUSH('one'), a, b])])\n",
    "one namespace set at launch": _ENTRY + _NODES + """
    return LaunchDescription([GroupAction([PUSH(LaunchConfiguration('ns')), a, b])])
""",
    "outside of the groups": _ENTRY + _NODES + f"    return LaunchDescription([a, b, {_ELSEWHERE}])\n",
    "one timer": _ENTRY + _NODES + """
    late = TimerAction(period=1.0, actions=[a, b])
    return LaunchDescription([GroupAction([PUSH('one'), late])])
""",
    "class attributes": f"""
class Robots:
    front = NODE
    rear = NODE

{_ENTRY}
    return LaunchDescription([Robots.front, Robots.rear, {_ELSEWHERE}])
""",
    "event handlers": _ENTRY + _NODES + """
    x = Node(package='p', executable='e', name='x', output='screen')
    return LaunchDescription([
        x,
        GroupAction([PUSH('one'), RegisterEventHandler(OnProcessExit(target_action=x, on_exit=[a]))]),
        GroupAction([PUSH('two'), RegisterEventHandler(OnProcessExit(target_action=x, on_exit=[b]))])])
""",
    "a filler called once": f"""
def add_nodes(ld):
    a = NODE
    b = NODE
    ld.add_action(a)
    ld.add_action(b)

{_ENTRY}
    ld = LaunchDescription([{_ELSEWHERE}])
    add_nodes(ld)
    return ld
""",
    "a description bound twice": _ENTRY + _NODES + f"""
    ld = LaunchDescription([{_ELSEWHERE}])
    ld = wrap(ld)
    ld.add_action(a)
    ld.add_action(b)
    return ld
""",
    "a list that another block fills": _ENTRY + _NODES + """
    nodes = [PUSH('one')]
    if pick('robot'):
        nodes.append(a)
        nodes += [b]
    return LaunchDescription([GroupAction(nodes)])
""",
    "event handlers in names": _ENTRY + _NODES + """
    x = Node(package='p', executable='e', name='x', output='screen')
    first = OnProcessExit(target_action=x, on_exit=[a])
    second = OnProcessExit(target_action=x, on_exit=[b])
    return LaunchDescription([
        x, GroupAction([PUSH('one'), RegisterEventHandler(first)]),
        GroupAction([PUSH('two'), RegisterEventHandler(second)])])
""",
    "absolute namespaces": _ENTRY + """
    a = Node(package='p', executable='e', name='d', namespace='/r', output='screen')
    b = Node(package='p', executable='e', name='d', namespace='/r', output='screen')
    return LaunchDescription([GroupAction([PUSH('one'), wrap(a)]), GroupAction([PUSH('two'), wrap(b)])])
""",
    "an absolute push in a group": _ENTRY + _NODES + """
    return LaunchDescription([
        GroupAction([PUSH('one'), GroupAction([PUSH('/two'), a])]), GroupAction([PUSH('/two'), b])])
""",
    "an absolute namespace and a pushed one": _ENTRY + """
    a = Node(package='p', executable='e', name='d', namespace='/one', output='screen')
    b = NODE
    return LaunchDescription([a, GroupAction([PUSH('one'), b])])
""",
    "a tuple of actions": _ENTRY + _NODES + """
    return LaunchDescription([GroupAction((PUSH('one'), a)), GroupAction([PUSH('one'), b])])
""",
    "one written in a group that is not scoped": _ENTRY + f"""
    a = NODE
    ld = LaunchDescription([{_ELSEWHERE}])
    ld.add_action(a)
    ld.add_action(GroupAction([NODE], scoped=False))
    return ld
""",
    "a namespace in a name": _ENTRY + _NODES + """
    ns = 'one'
    return LaunchDescription([GroupAction([PUSH(ns), a]), GroupAction([PUSH('one'), b])])
""",
    "names with a type": _ENTRY + """
    push: PUSH = PUSH('one')
    a: Node = NODE
    b: Node = NODE
    return LaunchDescription([GroupAction([push, a]), GroupAction([PUSH('one'), b])])
""",
    # Without a push the namespaces are certain, and only the conditions of an unclear place are not.
    "no push": _ENTRY + _NODES + "    return LaunchDescription([wrap(a), wrap(b)])\n",
    "no push, two returns": _ENTRY + _NODES + """
    if pick('two'):
        return LaunchDescription([a, b])
    return LaunchDescription([a])
""",
    "no push, two branches": _ENTRY + _NODES + """
    ld = LaunchDescription()
    if pick('two'):
        ld.add_action(a)
        ld.add_action(b)
    else:
        ld.add_action(a)
    return ld
""",
    "no push, two conditions": _ENTRY + _NODES + """
    sim = LaunchConfiguration('sim')
    return LaunchDescription([
        GroupAction([a, b], condition=IfCondition(sim)), GroupAction([a], condition=UnlessCondition(sim))])
""",
    "no push, printed": _ENTRY + _NODES + """
    ld = LaunchDescription()
    if pick('two'):
        ld.add_action(a)
        ld.add_action(b)
    print(a)
    return ld
""",
    "no push, a class attribute": f"""
class Robots:
    front = NODE

{_ENTRY}
    b = NODE
    if pick('two'):
        return LaunchDescription([Robots.front, b])
    return LaunchDescription()
""",
    "no push, a list that another block fills": _ENTRY + _NODES + """
    nodes = []
    if pick('two'):
        nodes.append(a)
    return LaunchDescription([*nodes, b])
""",
    "no push, the actions of another description": _ENTRY + _NODES + """
    base = LaunchDescription([a])
    if pick('two'):
        return LaunchDescription([*base.entities, b])
    return base
""",
    "one named and one written under a namespace in a name": _ENTRY + """
    ns = 'one'
    b = NODE
    return LaunchDescription([GroupAction([PUSH(ns), b, NODE])])
""",
    "a launch configuration in a name and written": _ENTRY + _NODES + """
    ns = LaunchConfiguration('ns')
    return LaunchDescription([GroupAction([PUSH(ns), a]), GroupAction([PUSH(LaunchConfiguration('ns')), b])])
""",
    "a namespace below one set at launch": _ENTRY + """
    a = NODE
    b = Node(package='p', executable='e', name='d', output='screen', namespace='two')
    return LaunchDescription([GroupAction([PUSH(LaunchConfiguration('ns')), GroupAction([PUSH('two'), a]), b])])
""",
    "a group that is not scoped": _ENTRY + _NODES + """
    return LaunchDescription([GroupAction([PUSH('one'), a], scoped=False), b])
""",
    "a group that forwards nothing": _ENTRY + _NODES + """
    return LaunchDescription([a, GroupAction([PUSH('one'), GroupAction([b], forwarding=False)])])
""",
    "a group that a name keeps from forwarding": _ENTRY + _NODES + """
    keep = False
    return LaunchDescription([GroupAction([PUSH('one'), GroupAction([a], forwarding=keep)]), b])
""",
    "one computed namespace": _ENTRY + _NODES + """
    i = 1
    return LaunchDescription([GroupAction([PUSH(f'robot{i}'), a]), GroupAction([PUSH(f'robot{i}'), b])])
""",
    "a namespace of one loop": _ENTRY + """
    ld = LaunchDescription()
    for ns in pick('robots'):
        text = 'front'
        text = 'rear'
        a = NODE
        b = NODE
        ld.add_action(GroupAction([PUSH(ns), a]))
        ld.add_action(GroupAction([PUSH(ns), b]))
    return ld
""",
    "a push in a spliced list": _ENTRY + _NODES + """
    prefix = [PUSH('one')]
    return LaunchDescription([GroupAction([*prefix, a]), GroupAction([PUSH('one'), b])])
""",
    "class attributes under other names": """
class Robots:
    a = NODE
    b = NODE

    def actions(self):
        a, b = self.a, self.b
        return [GroupAction([PUSH('one'), a]), GroupAction([PUSH('one'), b])]

""" + _ENTRY + "    return LaunchDescription(Robots().actions())\n",
    "a parameter of the same name": """
a = NODE


def robot(a):
    return GroupAction([PUSH('one'), a])

""" + _ENTRY + """
    b = NODE
    return LaunchDescription([a, b, robot(pick('node'))])
""",
    "a push by a second name": _ENTRY + _NODES + """
    one = PUSH('one')
    same = one
    return LaunchDescription([GroupAction([same, a]), GroupAction([PUSH('one'), b])])
""",
    "no push, flags of one name in two helpers": """
def front():
    flag = LaunchConfiguration('front')
    a = NODE
    return GroupAction([a], condition=IfCondition(flag))
""" + """
def rear():
    flag = LaunchConfiguration('no_rear')
    b = NODE
    return GroupAction([b], condition=UnlessCondition(flag))
""" + _ENTRY + "    return LaunchDescription([front(), rear()])\n",
    "no push, a helper called with two flags": """
def lidar(flag):
    real = NODE
    simulated = NODE
    return [GroupAction([real], condition=IfCondition(flag)),
            GroupAction([simulated], condition=UnlessCondition(flag))]
""" + _ENTRY + """
    return LaunchDescription(lidar(LaunchConfiguration('front')) + lidar(LaunchConfiguration('rear')))
""",
    "no push, a flag that changes": _ENTRY + _NODES + """
    return LaunchDescription([
        GroupAction([a], condition=IfCondition(LaunchConfiguration('sim'))),
        SetLaunchConfiguration('sim', 'false'),
        GroupAction([b], condition=UnlessCondition(LaunchConfiguration('sim')))])
""",
    "no push, two returns of a helper called twice": _ENTRY + _NODES + """
    def one_of(front):
        if front:
            return a
        return b
    return LaunchDescription([one_of(True), one_of(False)])
""",
    "a group of a helper and one written in its place": """
def front():
    a = NODE
    return GroupAction([PUSH('one'), a])
""" + _ENTRY + "    return LaunchDescription([front(), GroupAction([PUSH('one'), NODE])])\n",
    "nodes of an OpaqueFunction in a list that grows": """
def setup(context):
    a = NODE
    b = NODE
    return [a, b]
""" + _ENTRY + """
    actions = []
    actions.append(OpaqueFunction(function=setup))
    return LaunchDescription(actions + [GroupAction([PUSH('one'), LogInfo(msg='x')])])
""",
    "beside a group that lets a setting out": _ENTRY + """
    a = NODE
    return LaunchDescription([
        GroupAction([SetLaunchConfiguration('speed', '1')], scoped=False), GroupAction([PUSH('one'), a, NODE])])
""",
    "after a push by add_action()": _ENTRY + _NODES + """
    ld = LaunchDescription()
    ld.add_action(PUSH('one'))
    ld.add_action(a)
    ld.add_action(GroupAction([PUSH('/one'), b]))
    return ld
""",
    "an included file that gets the launch configuration": _ENTRY + _NODES + """
    robot = LaunchConfiguration('robot')
    other = IncludeLaunchDescription('other.launch.py',
                                     launch_arguments={'robot': robot}.items())
    return LaunchDescription([DeclareLaunchArgument('robot', default_value='one', description='x'),
                              GroupAction([PUSH(robot), a]), other, GroupAction([PUSH(robot), b])])
""",
    "no push, one more in a computed namespace": _ENTRY + _NODES + """
    c = Node(package='p', executable='e', name='d', output='screen', namespace=pick('ns'))
    return LaunchDescription([a, b, c])
""",
    "no push, one class with two flags": """
class Robot:
    def __init__(self, ld, sim):
        a = NODE
        b = NODE
        ld.add_action(GroupAction([a], condition=IfCondition(sim)))
        ld.add_action(GroupAction([b], condition=UnlessCondition(sim)))


def generate_launch_description():
    ld = LaunchDescription()
    for sim in ('true', 'false'):
        Robot(ld, sim)
    return ld
""",
    "no push, a flag that changes in a dict in a dict": """
def generate_launch_description():
    config = {'front': {'sim': 'true'}}
    a = NODE
    b = NODE
    front = GroupAction([a], condition=IfCondition(config['front']['sim']))
    config['front']['sim'] = 'false'
    rear = GroupAction([b], condition=UnlessCondition(config['front']['sim']))
    return LaunchDescription([front, rear])
""",
    "an absolute namespace in one set at launch": """
def generate_launch_description():
    a = NODE
    b = NODE
    return LaunchDescription([
        DeclareLaunchArgument('ns', default_value='robot'),
        GroupAction([PUSH(LaunchConfiguration('ns')), GroupAction([PUSH('/arm'), a])]),
        GroupAction([PUSH('/arm'), b])])
""",
    "nodes below an unread item": """
def generate_launch_description():
    a = NODE
    b = NODE
    x = [LogInfo(msg='x')]
    return LaunchDescription([GroupAction([PUSH('one'), *[x for x in x], a, b])])
""",
    "no push, two calls that take two returns": """
def driver(sim):
    a = NODE
    if sim:
        return a
    b = NODE
    return b


def generate_launch_description():
    return LaunchDescription([driver(True), driver(False)])
""",
    "nodes of a launch test": """
def generate_test_description():
    a = NODE
    b = NODE
    return LaunchDescription([GroupAction([PUSH('one'), a]), GroupAction([PUSH('one'), b])]), {'a': a}
""",
    "a third node that leaves its group by an absolute namespace": """
def generate_launch_description():
    a = NODE
    b = Node(package='p', executable='e', name='d', output='screen', namespace='/')
    c = NODE
    return LaunchDescription([GroupAction([PUSH('one'), a, b]), c])
""",
    "nodes below a push that Python reads at launch": """
def setup(context):
    a = NODE
    b = NODE
    ns = LaunchConfiguration('ns').perform(context)
    return [GroupAction([PUSH(ns), a, b])]


def generate_launch_description():
    return LaunchDescription([DeclareLaunchArgument('ns', default_value='r'), OpaqueFunction(function=setup)])
""",
    "nodes below a push of an environment variable": """\
import os


def generate_launch_description():
    a = NODE
    b = NODE
    ns = os.environ.get('ROBOT', 'r')
    return LaunchDescription([DeclareLaunchArgument('x', default_value='1'), GroupAction([PUSH(ns), a, b])])
""",
    "nodes below a push with a default, and an included file": """\
from launch.launch_description_sources import PythonLaunchDescriptionSource


def generate_launch_description():
    a = NODE
    b = NODE
    ns = LaunchConfiguration('namespace')
    nav = IncludeLaunchDescription(
        PythonLaunchDescriptionSource('nav.launch.py'),
        launch_arguments={'namespace': ''}.items())
    return LaunchDescription([
        DeclareLaunchArgument('namespace', default_value='robot'),
        GroupAction([PUSH(ns), a, b, nav]),
    ])
""",
    "nodes below a push of an argument declared twice": """
def generate_launch_description():
    a = NODE
    b = NODE
    ns = LaunchConfiguration('ns')
    return LaunchDescription([
        DeclareLaunchArgument('ns', default_value='robot'),
        DeclareLaunchArgument('ns', default_value='robot'),
        PUSH(ns),
        a,
        b,
    ])
""",
    "two groups with a namespace that Python reads once": """
def setup(context):
    a = NODE
    b = NODE
    ns = LaunchConfiguration('ns').perform(context)
    return [GroupAction([PUSH(ns), a]), GroupAction([PUSH(ns), b])]


def generate_launch_description():
    return LaunchDescription([DeclareLaunchArgument('ns', default_value='r'), OpaqueFunction(function=setup)])
""",
    "node parameters beside an event handler": """\
from launch.event_handlers import OnProcessStart


def generate_launch_description():
    a = Node(package='p', executable='e', name='d', output='screen', parameters=[{'port': 1}])
    b = Node(package='p', executable='e', name='d', output='screen', parameters=[{'port': 1}])
    return LaunchDescription([
        a,
        RegisterEventHandler(OnProcessStart(target_action=a, on_start=[b])),
        GroupAction([PUSH('x'), LogInfo(msg='x')]),
    ])
""",
    "a joined text beside an event handler": """\
import os
from launch.event_handlers import OnProcessStart


def generate_launch_description():
    world = os.environ['HOME'] + '/x' + os.sep
    a = NODE
    b = NODE
    return LaunchDescription([
        a,
        RegisterEventHandler(OnProcessStart(target_action=a, on_start=[b])),
        GroupAction([PUSH('x'), LogInfo(msg='x')]),
    ])
""",
    "nodes added to a list": """
def generate_launch_description():
    a = NODE
    b = NODE
    nodes = []
    nodes.append(a)
    nodes.append(b)
    return LaunchDescription([GroupAction([PUSH('one'), LogInfo(msg='x')]), *nodes])
""",
    "a forwarding group": """
def generate_launch_description():
    a = NODE
    b = NODE
    return LaunchDescription([
        GroupAction([PUSH('one'), a], forwarding=True),
        GroupAction([PUSH('one'), b], forwarding=True),
    ])
""",
    "one list of remappings in two groups": """\
from launch_ros.actions import SetRemap


def generate_launch_description():
    a = NODE
    b = NODE
    remaps = [SetRemap('/tf', 'tf'), SetRemap('/tf_static', 'tf_static')]
    return LaunchDescription([GroupAction([PUSH('one'), *remaps, a]), GroupAction([PUSH('one'), *remaps, b])])
""",
    "no push, a loop over two branches": """
def generate_launch_description():
    a = NODE
    b = NODE
    ld = LaunchDescription()
    for sim in (True, False):
        if sim:
            ld.add_action(a)
        else:
            ld.add_action(b)
    return ld
""",
    "a launch configuration that arrives as a parameter": """
def robot(sim):
    a = NODE
    b = NODE
    return [GroupAction([a], condition=IfCondition(sim)),
            SetLaunchConfiguration('sim', 'false'),
            GroupAction([b], condition=UnlessCondition(sim))]


def generate_launch_description():
    return LaunchDescription(robot(LaunchConfiguration('sim')))
""",
    "an argument declared in a helper called twice": """
def flag(value):
    return DeclareLaunchArgument('sim', default_value=value)


def generate_launch_description():
    a = NODE
    b = NODE
    sim = LaunchConfiguration('sim')
    return LaunchDescription([
        GroupAction([flag('true'), GroupAction([a], condition=IfCondition(sim))]),
        GroupAction([flag('false'), GroupAction([b], condition=UnlessCondition(sim))])])
""",
    "a flag of a loop": """
def generate_launch_description():
    a = NODE
    b = NODE
    for sim in ('false', 'true'):
        if sim == 'false':
            off = UnlessCondition(sim)
    return LaunchDescription([GroupAction([a], condition=IfCondition(sim)), GroupAction([b], condition=off)])
""",
    "a group that does not forward a flag with a default": """
def generate_launch_description():
    a = NODE
    b = NODE
    sim = LaunchConfiguration('sim', default='true')
    return LaunchDescription([
        GroupAction([GroupAction([a], condition=IfCondition(sim))], forwarding=False),
        GroupAction([b], condition=UnlessCondition(sim))])
""",
    "a group with computed options": """
def generate_launch_description():
    a = NODE
    b = NODE
    sim = LaunchConfiguration('sim')
    options = {'launch_configurations': {'sim': 'false'}}
    return LaunchDescription([
        GroupAction([a], condition=IfCondition(sim)),
        GroupAction([GroupAction([b], condition=UnlessCondition(sim))], **options)])
""",
    "launch arguments changed by a second name": """\
from launch.launch_description_sources import PythonLaunchDescriptionSource


def no_sim(given):
    given['sim'] = 'false'


def generate_launch_description():
    a = NODE
    b = NODE
    sim = LaunchConfiguration('sim')
    arguments = {'sim': sim}
    no_sim(arguments)
    other = IncludeLaunchDescription(
        PythonLaunchDescriptionSource('/w/mods/empty.launch.py'),
        launch_arguments=arguments.items())
    return LaunchDescription([
        GroupAction([a], condition=IfCondition(sim)), other, GroupAction([b], condition=UnlessCondition(sim))])
""",
    "a branch for a file that is imported": """
def robot(sim):
    a = NODE
    b = NODE
    return LaunchDescription([
        GroupAction([a], condition=IfCondition(sim)),
        GroupAction([b], condition=UnlessCondition(sim)),
    ])


if __name__ != '__main__':
    EXTRA = robot('true')


def generate_launch_description():
    return LaunchDescription([robot('false'), EXTRA])
""",
    "a flag with a default that is declared between two groups": """
def generate_launch_description():
    a = NODE
    b = NODE
    sim = LaunchConfiguration('sim', default='false')
    return LaunchDescription([
        GroupAction([a], condition=UnlessCondition(sim)),
        DeclareLaunchArgument('sim', default_value='true'),
        GroupAction([b], condition=IfCondition(sim)),
    ])
""",
    "a group that sets the flag": """
def generate_launch_description():
    a = NODE
    b = NODE
    sim = LaunchConfiguration('sim')
    return LaunchDescription([
        DeclareLaunchArgument('sim', default_value='true'),
        GroupAction([GroupAction([a], condition=IfCondition(sim))]),
        GroupAction([GroupAction([b], condition=UnlessCondition(sim))], launch_configurations={'sim': 'false'}),
    ])
""",
    "a flag set by another name of the action": """\
from launch.actions import SetLaunchConfiguration as Put


def generate_launch_description():
    a = NODE
    b = NODE
    sim = LaunchConfiguration('sim')
    return LaunchDescription([
        DeclareLaunchArgument('sim', default_value='true'),
        GroupAction([a], condition=IfCondition(sim)),
        Put('sim', 'false'),
        GroupAction([b], condition=UnlessCondition(sim)),
    ])
""",
    "a flag that Python computes at each use": """\
from launch.substitutions import PythonExpression


def generate_launch_description():
    a = NODE
    b = NODE
    lucky = PythonExpression(['random.random() < 0.5'], python_modules=['random'])
    off = UnlessCondition(lucky)
    return LaunchDescription([GroupAction([a], condition=IfCondition(lucky)), GroupAction([b], condition=off)])
""",
    "a flag declared by a lambda": """
def generate_launch_description():
    a = NODE
    b = NODE
    sim = LaunchConfiguration('sim')
    flag = lambda value: DeclareLaunchArgument('sim', default_value=value)
    return LaunchDescription([
        GroupAction([flag('true'), GroupAction([a], condition=IfCondition(sim))]),
        GroupAction([flag('false'), GroupAction([b], condition=UnlessCondition(sim))])])
""",
    "the namespace of an object": """
class Robot:
    def __init__(self):
        self.ns = 'one'

    def actions(self):
        a = NODE
        b = NODE
        return [GroupAction([PUSH(self.ns), a]), GroupAction([PUSH(self.ns), b])]


def generate_launch_description():
    return LaunchDescription(Robot().actions())
""",
    "a flag with a default that arrives as a parameter": """
def robots(sim):
    a = NODE
    b = NODE
    return [
        GroupAction([a], condition=UnlessCondition(sim)),
        DeclareLaunchArgument('sim', default_value='true'),
        GroupAction([b], condition=IfCondition(sim)),
    ]


def generate_launch_description():
    return LaunchDescription(robots(LaunchConfiguration('sim', default='false')))
""",
    "a list that gets a push and its nodes": """
def generate_launch_description():
    a = NODE
    b = NODE
    nodes = [LogInfo(msg='x')]
    nodes.extend([PUSH('one'), a])
    nodes.append(b)
    return LaunchDescription([GroupAction(nodes)])
""",
    "a flag that is set in a list taken by a loop": """
def generate_launch_description():
    sim = LaunchConfiguration('sim')
    a = NODE
    b = NODE
    entities = [DeclareLaunchArgument('sim', default_value='true'), GroupAction([a], condition=IfCondition(sim))]
    entities.append(SetLaunchConfiguration('sim', 'false'))
    entities.append(GroupAction([b], condition=UnlessCondition(sim)))
    ld = LaunchDescription()
    for entity in entities:
        ld.add_action(entity)
    return ld
""",
    "a push added before two nodes of a list": """
def generate_launch_description():
    actions = []
    actions.append(PUSH('one'))
    actions.append(NODE)
    actions.append(NODE)
    return LaunchDescription(actions)
""",
    "a function that may leave with an empty description": """
def generate_launch_description():
    a = NODE
    ld = LaunchDescription()
    if pick('none'):
        return LaunchDescription([])
    ld.add_action(GroupAction([PUSH('one'), a]))
    ld.add_action(GroupAction([PUSH('one'), NODE]))
    return ld
""",
    "a function that may leave with a description without nodes": """
def generate_launch_description():
    a = NODE
    ld = LaunchDescription()
    if pick('none'):
        return LaunchDescription([LogInfo(msg='no robot')])
    ld.add_action(GroupAction([PUSH('one'), a]))
    ld.add_action(GroupAction([PUSH('one'), NODE]))
    return ld
""",
    "a function that may leave with None": """
def generate_launch_description():
    a = NODE
    ld = LaunchDescription()
    if pick('none'):
        return None
    ld.add_action(GroupAction([PUSH('one'), a]))
    ld.add_action(GroupAction([PUSH('one'), NODE]))
    return ld
""",
    "a block of a temporary directory": """\
import contextlib
import tempfile
import threading


LOCK = threading.Lock()


@contextlib.contextmanager
def timed(name):
    yield name


def generate_launch_description():
    a = NODE
    ld = LaunchDescription()
    with tempfile.TemporaryDirectory():
        ld.add_action(GroupAction([PUSH('one'), a]))
    ld.add_action(GroupAction([PUSH('one'), NODE]))
    return ld
""",
    "a block of a lock": """\
import contextlib
import threading


LOCK = threading.Lock()


@contextlib.contextmanager
def timed(name):
    yield name


def generate_launch_description():
    a = NODE
    ld = LaunchDescription()
    with LOCK:
        ld.add_action(GroupAction([PUSH('one'), a]))
    ld.add_action(GroupAction([PUSH('one'), NODE]))
    return ld
""",
    "a block of a file": """\
import contextlib
import pathlib
import threading


LOCK = threading.Lock()


@contextlib.contextmanager
def timed(name):
    yield name


def generate_launch_description():
    a = NODE
    ld = LaunchDescription()
    with pathlib.Path('x').open():
        ld.add_action(GroupAction([PUSH('one'), a]))
    ld.add_action(GroupAction([PUSH('one'), NODE]))
    return ld
""",
    "a block of a plain manager of the file": """\
import contextlib
import threading


LOCK = threading.Lock()


@contextlib.contextmanager
def timed(name):
    yield name


def generate_launch_description():
    a = NODE
    ld = LaunchDescription()
    with timed(pick('x')):
        ld.add_action(GroupAction([PUSH('one'), a]))
    ld.add_action(GroupAction([PUSH('one'), NODE]))
    return ld
""",
    "a block of a class of the file that ends no error": """
class Block:
    def __enter__(self):
        return self

    def __exit__(self, *error):
        print('done')


def generate_launch_description():
    a = NODE
    ld = LaunchDescription()
    with Block():
        ld.add_action(GroupAction([PUSH('one'), a]))
    ld.add_action(GroupAction([PUSH('one'), NODE]))
    return ld
""",
    "a block of a class of the file that says it ends no error": """
class Block:
    def __enter__(self):
        return self

    def __exit__(self, *error):
        return False


def generate_launch_description():
    a = NODE
    ld = LaunchDescription()
    with Block():
        ld.add_action(GroupAction([PUSH('one'), a]))
    ld.add_action(GroupAction([PUSH('one'), NODE]))
    return ld
""",
    "a block of a manager of the file that raises again": """
@contextlib.contextmanager
def block():
    try:
        yield
    except KeyError:
        print('failed')
        raise


def generate_launch_description():
    a = NODE
    ld = LaunchDescription()
    with block():
        ld.add_action(GroupAction([PUSH('one'), a]))
    ld.add_action(GroupAction([PUSH('one'), NODE]))
    return ld
""",
    "a namespace set by its launch configuration": _ENTRY + _NODES + """
    from launch.actions import SetLaunchConfiguration
    return LaunchDescription([
        SetLaunchConfiguration('ros_namespace', '/one'), a, GroupAction([PUSH('/one'), b])])
""",
    "a list added to a list": _ENTRY + _NODES + """
    prefix = [PUSH('one')]
    actions = []
    actions += prefix
    actions.append(a)
    return LaunchDescription([GroupAction(actions), GroupAction([PUSH('one'), b])])
""",
    "a list by a second name": _ENTRY + _NODES + """
    prefix = [PUSH('one')]
    actions = prefix
    actions.append(a)
    return LaunchDescription([GroupAction(actions), GroupAction([PUSH('one'), b])])
""",
    "a push inserted in front": _ENTRY + _NODES + """
    actions = [a]
    actions.insert(0, PUSH('one'))
    return LaunchDescription([GroupAction(actions), GroupAction([PUSH('one'), b])])
""",
}

# A variable holds the nodes, and the check cannot tell in which namespace they start.
_NOT_SHOWN = {
    "written around a call that may push": """
def elsewhere():
    return GroupAction([PUSH('one')], scoped=pick('scoped'))

""" + _ENTRY + "    return LaunchDescription([NODE, elsewhere(), NODE])\n",
    "tuple": _ENTRY + """
    a, b = NODE, NODE
    return LaunchDescription([GroupAction([PUSH('one'), a]), GroupAction([PUSH('two'), b])])
""",
    "pushes set at launch": _ENTRY + _NODES + """
    one = PUSH(LaunchConfiguration('one'))
    two = PUSH(LaunchConfiguration('two'))
    return LaunchDescription([GroupAction([one, a]), GroupAction([two, b])])
""",
    "a push of another module": _ENTRY + _NODES + """
    import my_shim
    one = my_shim.PUSH('one')
    return LaunchDescription([GroupAction([one, a]), GroupAction([one]), b])
""",
    "a description of the module": """
a = NODE
b = NODE
ld = LaunchDescription()
ld.add_action(a)
ld.add_action(GroupAction([PUSH('two'), b]))

""" + _ENTRY + "    return ld\n",
    "looked at": _ENTRY + _NODES + """
    if a is not None:
        print(a.node_name)
    return LaunchDescription([GroupAction([PUSH('one'), a]), GroupAction([PUSH('two'), b])])
""",
    "copied lists": _ENTRY + _NODES + """
    first = [PUSH('one'), a]
    second = [PUSH('two'), b]
    return LaunchDescription([GroupAction(list(first)), GroupAction(tuple(second))])
""",
    "one more in a computed namespace": _ENTRY + _NODES + """
    return LaunchDescription([
        GroupAction([PUSH('one'), a]), GroupAction([PUSH('two'), b]), GroupAction([PUSH(pick('ns')), NODE])])
""",
    "a method called once": _ROBOT_BY_METHOD + "    return LaunchDescription([Robot().actions()])\n",
    "locals()": _ENTRY + _NODES + f"""
    return LaunchDescription([v for v in locals().values() if isinstance(v, Node)] + [{_ELSEWHERE}])
""",
    "a loop": _ENTRY + _NODES + f"""
    ld = LaunchDescription([{_ELSEWHERE}])
    for node in [a, b]:
        ld.add_action(node)
    return ld
""",
    "a copied list": _ENTRY + _NODES + f"""
    nodes = [a, b]
    return LaunchDescription(list(nodes) + [{_ELSEWHERE}])
""",
    "a copied tuple": _ENTRY + _NODES + f"""
    nodes = [a, b]
    return LaunchDescription([*tuple(nodes), {_ELSEWHERE}])
""",
    "a sorted list": _ENTRY + _NODES + f"""
    nodes = [a, b]
    return LaunchDescription(sorted(nodes, key=str) + [{_ELSEWHERE}])
""",
    "an attribute": f"""
class Bringup:
    def build(self):
        self.nodes.append(NODE)
        self.nodes.append(NODE)
        return LaunchDescription([*self.nodes, {_ELSEWHERE}])


def generate_launch_description():
    return Bringup().build()
""",
    "global names": f"""
def setup():
    global a, b
    a = NODE
    b = NODE

{_ENTRY}
    setup()
    return LaunchDescription([a, b, {_ELSEWHERE}])
""",
    "a loop over calls": _ENTRY + _NODES + f"""
    ld = LaunchDescription([{_ELSEWHERE}])
    for _, (node, _) in enumerate(zip(reversed([a, b]), pick('names'))):
        ld.add_action(node)
    return ld
""",
    "one list in two places": _ENTRY + _NODES + """
    nodes = [a, b]
    sim = LaunchConfiguration('sim')
    return LaunchDescription([
        GroupAction(nodes, condition=IfCondition(sim)),
        GroupAction([PUSH('two'), *nodes], condition=UnlessCondition(sim))])
""",
    "a description filled and placed in a group": _ENTRY + _NODES + """
    inner = LaunchDescription()
    inner.add_action(a)
    return LaunchDescription([GroupAction([PUSH('one'), inner]), GroupAction([PUSH('one'), b])])
""",
    "the actions of a description": _ENTRY + _NODES + """
    inner = LaunchDescription([a])
    return LaunchDescription([GroupAction([PUSH('one'), *inner.entities]), GroupAction([PUSH('one'), b])])
""",
    "unpacked names": _ENTRY + """
    *first, last = PUSH('one'), NODE, NODE
    return LaunchDescription([GroupAction([*first, last])])
""",
    "a launch configuration alone and in a list": _ENTRY + _NODES + """
    ns = LaunchConfiguration('ns')
    return LaunchDescription([GroupAction([PUSH(ns), a]), GroupAction([PUSH([ns]), b])])
""",
    "copied lists with a push": _ENTRY + _NODES + """
    first = [PUSH('one'), a]
    second = [PUSH('one'), b]
    return LaunchDescription([GroupAction(list(first)), GroupAction(list(second))])
""",
    "a loop over one name": _ENTRY + f"""
    a = NODE
    ld = LaunchDescription([{_ELSEWHERE}])
    for node in [a]:
        ld.add_action(node)
    ld.add_action(NODE)
    return ld
""",
    "a subscript": _ENTRY + """
    nodes = [NODE, NODE]
    return LaunchDescription([GroupAction([PUSH('one'), nodes[0]]), GroupAction([PUSH('two'), nodes[1]])])
""",
    "a group per pair": _ENTRY + _NODES + """
    return LaunchDescription([GroupAction([PUSH(ns), node]) for ns, node in zip(['one', 'two'], [a, b])])
""",
    "nodes in a dict": _ENTRY + """
    nodes = {'a': NODE, 'b': NODE}
    return LaunchDescription([GroupAction([PUSH('one'), nodes['a']]), GroupAction([PUSH('two'), nodes['b']])])
""",
    "items taken from a list": _ENTRY + """
    nodes = [NODE, NODE]
    return LaunchDescription([GroupAction([PUSH('one'), nodes.pop()]), GroupAction([PUSH('two'), nodes.pop()])])
""",
    "alternatives in a dict": _ENTRY + f"""
    a = NODE
    layouts = {{'sim': LaunchDescription([a]), 'real': LaunchDescription([a, {_ELSEWHERE}])}}
    b = NODE
    layouts['both'] = LaunchDescription([a, b])
    return layouts[pick('layout')]
""",
    "a function of another module": _ENTRY + _NODES + f"""
    return LaunchDescription([wrap('one', a), wrap('two', b), {_ELSEWHERE}])
""",
    "a name bound twice": _ENTRY + """
    a = NODE
    first = GroupAction([PUSH('one'), a])
    a = NODE
    return LaunchDescription([first, GroupAction([PUSH('two'), a])])
""",
    "a push bound twice": _ENTRY + _NODES + """
    push = PUSH('one')
    first = GroupAction([push, a])
    push = PUSH('two')
    return LaunchDescription([first, GroupAction([push, b])])
""",
    "a group per item": _ENTRY + _NODES + """
    return LaunchDescription([GroupAction([PUSH(ns), node]) for node, ns in ((a, 'one'), (b, 'two'))])
""",
    "a group that forwards the outer namespace": _ENTRY + _NODES + """
    outer = {'ros_namespace': LaunchConfiguration('ros_namespace')}
    inner = GroupAction([b], forwarding=False, launch_configurations=outer)
    return LaunchDescription([a, GroupAction([PUSH('one'), inner])])
""",
    "a push with a condition": _ENTRY + _NODES + """
    sim = LaunchConfiguration('sim')
    return LaunchDescription([
        GroupAction([PUSH('one', condition=IfCondition(sim)), a]),
        GroupAction([PUSH('two', condition=IfCondition(sim)), b])])
""",
    "a namespace bound twice": _ENTRY + _NODES + """
    ns = 'one'
    first = GroupAction([PUSH(ns), a])
    ns = '/one'
    return LaunchDescription([first, GroupAction([PUSH(ns), b])])
""",
    "a function call per pair": _ENTRY + _NODES + f"""
    ld = LaunchDescription([{_ELSEWHERE}])
    for node, ns in ((a, 'one'), (b, 'two')):
        ld.add_action(wrap(ns, node))
    return ld
""",
    "a global name bound twice": """
a = NODE


def setup():
    global a
    a = GroupAction([PUSH('two'), a])

""" + _ENTRY + """
    setup()
    b = NODE
    return LaunchDescription([a, GroupAction([PUSH('two'), b])])
""",
    "one place of two": _ENTRY + _NODES + "    return LaunchDescription([GroupAction([PUSH('one'), a]), wrap(b)])\n",
    "a call that may push": _ENTRY + """
    a = wrap(NODE)
    b = NODE
    return LaunchDescription([GroupAction([PUSH('one'), a]), GroupAction([PUSH('two'), b])])
""",
    "a description in a group": _ENTRY + _NODES + """
    inner = LaunchDescription([a])
    return LaunchDescription([GroupAction([PUSH('one'), wrap(inner)]), GroupAction([PUSH('one'), b])])
""",
    "a description that is filled": _ENTRY + _NODES + """
    inner = LaunchDescription()
    inner.add_action(a)
    return LaunchDescription([GroupAction([PUSH('one'), wrap(inner)]), GroupAction([PUSH('one'), b])])
""",
    "a description in two groups": _ENTRY + _NODES + """
    inner = LaunchDescription([a])
    sim = LaunchConfiguration('sim')
    return LaunchDescription([
        GroupAction([PUSH('one'), inner], condition=IfCondition(sim)),
        GroupAction([PUSH('two'), inner], condition=UnlessCondition(sim)), GroupAction([PUSH('one'), b])])
""",
    "a description of a helper": """
def build():
    a = NODE
    return LaunchDescription([a])

""" + _ENTRY + """
    b = NODE
    return LaunchDescription([GroupAction([PUSH('one'), wrap(build())]), GroupAction([PUSH('one'), b])])
""",
    "a description that a helper fills": """
def build():
    a = NODE
    ld = LaunchDescription()
    ld.add_action(a)
    return ld

""" + _ENTRY + """
    b = NODE
    return LaunchDescription([GroupAction([PUSH('one'), wrap(build())]), GroupAction([PUSH('one'), b])])
""",
    "a push of a helper": """
def prefix():
    return PUSH('one')

""" + _ENTRY + _NODES + """
    return LaunchDescription([GroupAction([prefix(), a]), GroupAction([PUSH('one'), b])])
""",
    "a push in a name that held something else": _ENTRY + _NODES + """
    push = pick('push')
    push = PUSH('one')
    return LaunchDescription([GroupAction([push, a]), GroupAction([PUSH('one'), b])])
""",
    "a named namespace with a condition": _ENTRY + _NODES + """
    ns = 'one'
    push = PUSH(ns, condition=IfCondition(LaunchConfiguration('sim')))
    return LaunchDescription([GroupAction([push, a]), b])
""",
    "a helper used in two groups": """
def robot():
    a = NODE
    b = NODE
    return GroupAction([a, GroupAction([PUSH('one'), b])])

""" + _ENTRY + "    return LaunchDescription([robot(), GroupAction([PUSH('one'), robot()])])\n",
    "a name for the rest": _ENTRY + """
    *front, a, b = pick('x'), NODE, pick('y'), pick('z')
    c = NODE
    return LaunchDescription([
        GroupAction([PUSH('one'), *front]), GroupAction([PUSH('two'), a, b]), GroupAction([PUSH('one'), c])])
""",
    "a list that the file does not bind": _ENTRY + _NODES + """
    actions += [a]
    return LaunchDescription([GroupAction([PUSH('one'), *actions]), GroupAction([PUSH('one'), b])])
""",
    "one push of two": _ENTRY + _NODES + """
    push = PUSH('one') if pick('front') else PUSH('two')
    return LaunchDescription([GroupAction([push, a]), GroupAction([PUSH('one'), b])])
""",
    "a push that a loop repeats": _ENTRY + _NODES + """
    actions = []
    for _ in range(2):
        actions.append(PUSH('one'))
    actions.append(a)
    return LaunchDescription([GroupAction(actions), GroupAction([PUSH('one/one'), b])])
""",
    "one namespace name for two": _ENTRY + _NODES + """
    ns = 'one'
    first = GroupAction([PUSH(ns), a])
    ns = 'two'
    return LaunchDescription([first, GroupAction([PUSH(ns), b])])
""",
    "nodes that a launch test names": """
def generate_test_description():
    a = NODE
    b = NODE
    return LaunchDescription([GroupAction([PUSH('one'), a]), GroupAction([PUSH('two'), b])]), locals()


def test_exit_code(proc_info, a, b):
    pass
""",
    "a namespace that grows": _ENTRY + _NODES + """
    ns = 'robot'
    ns += '/arm'
    return LaunchDescription([GroupAction([PUSH(ns), a]), GroupAction([PUSH('robot/arm'), b])])
""",
    "a namespace that grows out of another": _ENTRY + _NODES + """
    ns = 'robot'
    ns += '/arm'
    return LaunchDescription([GroupAction([PUSH(ns), a]), GroupAction([PUSH('robot'), b])])
""",
    "a namespace that grows between the groups": _ENTRY + _NODES + """
    ns = 'robot'
    first = GroupAction([PUSH(ns), a])
    ns += '2'
    return LaunchDescription([first, GroupAction([PUSH(ns), b])])
""",
    "a namespace of a loop": _ENTRY + """
    a = NODE
    ld = LaunchDescription([GroupAction([PUSH('one'), a])])
    for ns in ['one', 'two']:
        b = NODE
        ld.add_action(GroupAction([PUSH(ns), b]))
    return ld
""",
    "a namespace of a format string": _ENTRY + _NODES + """
    i = 1
    return LaunchDescription([GroupAction([PUSH(f'robot{i}'), a]), GroupAction([PUSH('robot1'), b])])
""",
    "a computed namespace that changes": _ENTRY + _NODES + """
    i = 1
    first = GroupAction([PUSH(f'robot{i}'), a])
    i = 2
    return LaunchDescription([first, GroupAction([PUSH(f'robot{i}'), b])])
""",
    "a namespace of two parts": _ENTRY + _NODES + """
    return LaunchDescription([GroupAction([PUSH('o' + 'ne'), a]), GroupAction([PUSH('one'), b])])
""",
    "a namespace out of a list": _ENTRY + _NODES + """
    names = ['one']
    return LaunchDescription([GroupAction([PUSH(names[0]), a]), GroupAction([PUSH('one'), b])])
""",
    "a name used again": _ENTRY + f"""
    ld = LaunchDescription([{_ELSEWHERE}])
    node = NODE
    ld.add_action(node)
    node = NODE
    ld.add_action(node)
    return ld
""",
    "lists of an object": _ENTRY + _NODES + """
    robots = pick('robots')
    robots.front = [PUSH('one')]
    robots.rear = [PUSH('two')]
    robots.front.append(a)
    robots.rear.append(b)
    return LaunchDescription([GroupAction(robots.front), GroupAction(robots.rear)])
""",
    "a push that a while loop repeats": _ENTRY + _NODES + """
    actions = []
    while pick('deeper'):
        actions.append(PUSH('one'))
    actions.append(a)
    return LaunchDescription([GroupAction(actions), GroupAction([PUSH('one'), b])])
""",
    "a group per listed pair": _ENTRY + _NODES + """
    return LaunchDescription([GroupAction([PUSH(ns), node]) for node, ns in [[a, 'one'], [b, 'two']]])
""",
    "a method called twice": _ROBOT_BY_METHOD + """
    robot = Robot()
    return LaunchDescription([robot.actions(), GroupAction([PUSH('one'), robot.actions()])])
""",
    "a helper called by one that is called twice": _ROBOT_BY_HELPER + """
    return LaunchDescription([outer(), GroupAction([PUSH('one'), outer()])])
""",
    "pushes of two helpers": """
def front():
    return PUSH('one')


def rear():
    return PUSH('two')

""" + _ENTRY + _NODES + "    return LaunchDescription([GroupAction([front(), a]), GroupAction([rear(), b])])\n",
    "a push bound twice below": _ENTRY + _NODES + """
    return LaunchDescription([GroupAction([one, a]), b])


one = pick('push')
one = PUSH('one')
""",
    "written after pushes taken from a dict": _ENTRY + """
    pushes = {'front': PUSH('one'), 'rear': PUSH('two')}
    front, rear = pushes.values()
    return LaunchDescription([GroupAction([front, NODE]), GroupAction([rear, NODE])])
""",
    "a helper called in a loop": _ROBOT_BY_HELPER + """
    ld = LaunchDescription()
    for ns in ('/', 'one'):
        ld.add_action(GroupAction([PUSH(ns), outer()]))
    return ld
""",
    "a list that two functions fill": """
actions = []


def add_push():
    actions.append(PUSH('one'))


def add_node():
    a = NODE
    actions.append(a)


add_node()
add_push()
b = NODE

""" + _ENTRY + "    return LaunchDescription([GroupAction(actions), b])\n",
    "a node of a helper in a dict": "\ndef make():\n    a = NODE\n    return a\n\n" + _ENTRY + """
    robots = {}
    robots['front'] = make()
    b = NODE
    return LaunchDescription([GroupAction([PUSH('one'), robots['front']]), GroupAction([PUSH('one'), b])])
""",
    "a class attribute in a group": "\nclass Robot:\n    lidar = NODE\n\n" + _ENTRY + """
    b = NODE
    return LaunchDescription([GroupAction([PUSH('one'), Robot.lidar]), GroupAction([PUSH('one'), b])])
""",
    "a description of a class": "\nclass Robot:\n    all = LaunchDescription([NODE])\n\n" + _ENTRY + """
    b = NODE
    return LaunchDescription([GroupAction([PUSH('one'), b]), GroupAction([PUSH('one'), Robot.all])])
""",
    "an OpaqueFunction that pushes": "\ndef push(context):\n    return [PUSH('one')]\n\n" + _ENTRY + _NODES + """
    return LaunchDescription([GroupAction([OpaqueFunction(function=push), a]), GroupAction([PUSH('one'), b])])
""",
    "an OpaqueFunction that sets the namespace": """
def push(context):
    context.launch_configurations['ros_namespace'] = '/one'

""" + _ENTRY + _NODES + """
    return LaunchDescription([GroupAction([OpaqueFunction(function=push), a]), GroupAction([PUSH('one'), b])])
""",
    "a description that a function fills": "\ndef fill(ld):\n    a = NODE\n    ld.add_action(a)\n\n" + _ENTRY + """
    inner = LaunchDescription()
    fill(inner)
    b = NODE
    return LaunchDescription([GroupAction([PUSH('one'), inner]), GroupAction([PUSH('one'), b])])
""",
    "the name of a description used again": _ENTRY + _NODES + """
    ld = LaunchDescription()
    ld.add_action(a)
    first = GroupAction([PUSH('one'), ld])
    ld = LaunchDescription()
    ld.add_action(first)
    ld.add_action(GroupAction([PUSH('one'), b]))
    return ld
""",
    "a group with unpacked arguments": _ENTRY + _NODES + """
    options = {'scoped': False}
    return LaunchDescription([GroupAction([PUSH('one')], **options), a, GroupAction([PUSH('/one'), b])])
""",
    "a launch test that another function starts": "\ndef generate_test_description():\n" + _NODES + """
    return LaunchDescription([GroupAction([PUSH('one'), a]), b]), {'front': a, 'rear': b}

""" + _ENTRY + "    return generate_test_description()[0]\n",
    "an object that launch calls": """
class Make:
    def __call__(self, context):
        a = NODE
        return [a]

""" + _ENTRY + """
    b = NODE
    return LaunchDescription([
        GroupAction([PUSH('one'), OpaqueFunction(function=Make())]), GroupAction([PUSH('one'), b])])
""",
    "a function with a decorator": """
def in_one(function):
    return lambda: GroupAction([PUSH('one'), function()])

@in_one
def robot():
    return NODE

""" + _ENTRY + """
    b = NODE
    return LaunchDescription([robot(), GroupAction([PUSH('one'), b])])
""",
    "a launch configuration that a function sets": """
def setup(context):
    context.launch_configurations['robot'] = 'two'

""" + _ENTRY + _NODES + """
    robot = LaunchConfiguration('robot')
    return LaunchDescription([DeclareLaunchArgument('robot', default_value='one', description='x'),
                              GroupAction([PUSH(robot), a]), OpaqueFunction(function=setup),
                              GroupAction([PUSH(robot), b])])
""",
    "a launch configuration that an included file sets": _ENTRY + _NODES + """
    robot = LaunchConfiguration('robot')
    other = IncludeLaunchDescription('other.launch.py', launch_arguments={'robot': 'two'}.items())
    return LaunchDescription([DeclareLaunchArgument('robot', default_value='one', description='x'),
                              GroupAction([PUSH(robot), a]), other, GroupAction([PUSH(robot), b])])
""",
    "a launch argument declared in each group": _ENTRY + _NODES + """
    robot = LaunchConfiguration('robot')
    return LaunchDescription([
        GroupAction([DeclareLaunchArgument('robot', default_value='one', description='x'), PUSH(robot), a]),
        GroupAction([DeclareLaunchArgument('robot', default_value='two', description='x'), PUSH(robot), b])])
""",
    "an environment variable that changes": _ENTRY + _NODES + """
    robot = EnvironmentVariable('ROBOT')
    return LaunchDescription([
        GroupAction([SetEnvironmentVariable('ROBOT', 'one'), PUSH(robot), a]),
        GroupAction([SetEnvironmentVariable('ROBOT', 'two'), PUSH(robot), b])])
""",
    "an attribute that changes": "\nclass Config:\n    robot = 'one'\n\n" + _ENTRY + _NODES + """
    config = Config()
    first = GroupAction([PUSH(config.robot), a])
    config.robot = 'two'
    return LaunchDescription([first, GroupAction([PUSH(config.robot), b])])
""",
    "attributes of an object": "\nclass Robot:\n    pass\n\n" + _ENTRY + """
    robot = Robot()
    robot.front = NODE
    robot.rear = NODE
    return LaunchDescription([GroupAction([PUSH('one'), robot.front]), GroupAction([PUSH('two'), robot.rear])])
""",
    "a helper that places its argument": """
def below(namespace, action):
    return GroupAction([PUSH(namespace), action])

""" + _ENTRY + """
    a = NODE
    return LaunchDescription([a, below('one', NODE)])
""",
    "a namespace in front of another that is set at launch": _ENTRY + _NODES + """
    robot = LaunchConfiguration('robot')
    return LaunchDescription([GroupAction([PUSH(robot), PUSH('arm'), PUSH(robot), a]),
                              GroupAction([PUSH(robot), PUSH('leg'), PUSH(robot), b])])
""",
    "a launch configuration that an included file sets, in pairs": _ENTRY + _NODES + """
    robot = LaunchConfiguration('robot')
    other = IncludeLaunchDescription('other.launch.py',
                                     launch_arguments=[('robot', 'two')])
    return LaunchDescription([DeclareLaunchArgument('robot', default_value='one', description='x'),
                              GroupAction([PUSH(robot), a]), other, GroupAction([PUSH(robot), b])])
""",
    "a computed set of launch arguments": _ENTRY + _NODES + """
    robot = LaunchConfiguration('robot')
    other = IncludeLaunchDescription('other.launch.py',
                                     launch_arguments=pick('arguments'))
    return LaunchDescription([DeclareLaunchArgument('robot', default_value='one', description='x'),
                              GroupAction([PUSH(robot), a]), other, GroupAction([PUSH(robot), b])])
""",
    "a launch configuration set by another name": _ENTRY + _NODES + """
    configure = SetLaunchConfiguration
    robot = LaunchConfiguration('robot')
    return LaunchDescription([
        GroupAction([configure('robot', 'one'), PUSH(robot), a]),
        GroupAction([configure('robot', 'two'), PUSH(robot), b])])
""",
    "a push that another function gets": _ENTRY + _NODES + """
    push = PUSH('one')
    return LaunchDescription([wrap(push), a, GroupAction([PUSH('one'), b])])
""",
    "a group of a generator": """
def robots():
    a = NODE
    yield GroupAction([PUSH('one'), a])

""" + _ENTRY + """
    b = NODE
    return LaunchDescription([*robots(), GroupAction([PUSH('one'), b])])
""",
    "a push in an event handler, and a second handler": """
def generate_launch_description():
    spawn = Node(package='p', executable='e', name='spawn', output='screen')
    first = Node(package='p', executable='e', name='first', output='screen')
    a = NODE
    b = NODE
    return LaunchDescription([
        spawn,
        RegisterEventHandler(OnProcessStart(target_action=spawn, on_start=[PUSH('x'), a, first])),
        RegisterEventHandler(OnProcessStart(target_action=first, on_start=[b])),
    ])
""",
    "a helper that adds a push to its description": """
def drivers():
    a = NODE
    ld = LaunchDescription()
    ld.add_action(PUSH('x'))
    ld.add_action(a)
    return ld


def generate_launch_description():
    b = NODE
    return LaunchDescription([drivers(), b])
""",
    "a method that returns a push": """
class Robot:
    def __init__(self, ns):
        self.ns = ns

    def common(self):
        return [PUSH(self.ns)]


def generate_launch_description():
    a = NODE
    b = NODE
    return LaunchDescription([
        GroupAction([*Robot('x').common(), a]),
        GroupAction([PUSH('x'), b]),
    ])
""",
    "a description behind a push in a list": """
def launch_setup(context):
    a = NODE
    b = NODE
    sensors = LaunchDescription()
    sensors.add_action(a)
    return [PUSH('x'), sensors, b]


def generate_launch_description():
    return LaunchDescription([OpaqueFunction(function=launch_setup)])
""",
    "a push added in a loop to an attribute": """
class Bringup:
    def __init__(self):
        self.ld = LaunchDescription()

    def build(self):
        a = NODE
        b = NODE
        self.ld.add_action(GroupAction([PUSH('x'), a]))
        for action in [PUSH('x')]:
            self.ld.add_action(action)
        self.ld.add_action(b)
        return self.ld


def generate_launch_description():
    return Bringup().build()
""",
    "a push that PopLaunchConfigurations ends": """\
from launch.actions import PopLaunchConfigurations, PushLaunchConfigurations


def generate_launch_description():
    a = NODE
    b = NODE
    return LaunchDescription([
        a,
        PushLaunchConfigurations(),
        PUSH('x'),
        Node(package='p', executable='e', name='m', output='screen'),
        PopLaunchConfigurations(),
        b,
    ])
""",
    "two pushes that PopLaunchConfigurations ends": """\
from launch.actions import PopLaunchConfigurations, PushLaunchConfigurations


def generate_launch_description():
    driver = NODE
    backup = NODE
    return LaunchDescription([
        PushLaunchConfigurations(), PUSH('robot'), driver, PopLaunchConfigurations(),
        PushLaunchConfigurations(), PUSH('robot'), backup, PopLaunchConfigurations(),
    ])
""",
    "actions of a helper taken apart": """
def make():
    a = NODE
    b = NODE
    actions = [a, GroupAction([PUSH('x'), b])]
    actions.append(Node(package='p', executable='e', name='m', output='screen'))
    return actions


def generate_launch_description():
    first, second, third = make()
    return LaunchDescription([GroupAction([PUSH('x'), first]), second, third])
""",
    "a push added between two nodes to an attribute": """
class Bringup:
    def __init__(self):
        self.ld = LaunchDescription()

    def build(self):
        a = NODE
        b = NODE
        self.ld.add_action(a)
        self.ld.add_action(PUSH('x'))
        self.ld.add_action(b)
        return self.ld


def generate_launch_description():
    return Bringup().build()
""",
    "a push added before an event handler": """
def generate_launch_description():
    a = NODE
    b = NODE
    ld = LaunchDescription()
    ld.add_action(PUSH('robot'))
    ld.add_action(a)
    ld.add_action(RegisterEventHandler(OnProcessStart(target_action=a, on_start=[b])))
    return ld
""",
    "a push added in a branch": """
def generate_launch_description():
    import os
    a = NODE
    b = NODE
    ld = LaunchDescription()
    ld.add_action(a)
    if os.environ.get('ROBOT'):
        ld.add_action(PUSH('robot'))
    ld.add_action(b)
    return ld
""",
    "an item of a dict that changes": """
def generate_launch_description():
    cfg = {'ns': 'one'}
    a = NODE
    b = NODE
    front = GroupAction([PUSH(cfg['ns']), a])
    cfg['ns'] = 'two'
    rear = GroupAction([PUSH(cfg['ns']), b])
    return LaunchDescription([front, rear])
""",
    "a launch configuration set by keyword": """
def generate_launch_description():
    a = NODE
    b = NODE
    ns = LaunchConfiguration('ns')
    return LaunchDescription([
        GroupAction([SetLaunchConfiguration(name='ns', value='one'), PUSH(ns), a]),
        GroupAction([SetLaunchConfiguration(name='ns', value='two'), PUSH(ns), b])])
""",
    "a list that a branch fills": """
def generate_launch_description():
    import os
    sim = os.environ.get('SIM')
    if not sim:
        a = NODE
    b = NODE
    groups = [GroupAction([PUSH('one'), b])]
    if not sim:
        groups.append(GroupAction([PUSH('one'), a]))
    return LaunchDescription(groups)
""",
    "a third node beside one that a helper places": """
def rear():
    return GroupAction([PUSH('two'), NODE])


def generate_launch_description():
    a = NODE
    b = NODE
    return LaunchDescription([a, GroupAction([PUSH('two'), rear(), GroupAction([PUSH('two'), b])])])
""",
    "a third node beside one below a push with a condition": """
def generate_launch_description():
    a = NODE
    b = NODE
    alt = LaunchConfiguration('alt')
    return LaunchDescription([
        GroupAction([PUSH('one'), a]),
        GroupAction([PUSH('one', condition=IfCondition(alt)), NODE]),
        b])
""",
    "a description that a helper fills, before a node": """
def fill(ld):
    ld.add_action(PUSH('one'))


def robot():
    ld = LaunchDescription()
    fill(ld)
    return ld


def generate_launch_description():
    a = NODE
    b = NODE
    return LaunchDescription([GroupAction([PUSH('one'), a]), robot(), b])
""",
    "a description of which the entities are changed": """
def generate_launch_description():
    a = NODE
    b = NODE
    prefix = LaunchDescription()
    pushes = [PUSH('one')]
    prefix.entities.extend(pushes)
    return LaunchDescription([GroupAction([PUSH('one'), a]), prefix, b])
""",
    "a description that pushes, in a list": """
def generate_launch_description():
    a = NODE
    b = NODE
    prefix = LaunchDescription()
    prefix.add_action(PUSH('one'))
    return LaunchDescription([GroupAction([PUSH('one'), a]), prefix, b])
""",
    "an absolute and a computed namespace in a helper called twice": """
def robot(ns):
    a = NODE
    b = NODE
    return GroupAction([PUSH('/fleet'), PUSH(ns), a, GroupAction([PUSH('arm'), b])])


def generate_launch_description():
    return LaunchDescription([robot('x'), robot('x/arm')])
""",
    "a namespace in a default argument": """
def setup(context):
    a = NODE
    b = NODE
    return [a, GroupAction([PUSH('one'), b])]


def generate_launch_description():
    robot = OpaqueFunction(function=setup)
    front = lambda robot=robot: GroupAction([PUSH('one'), robot])
    return LaunchDescription([robot, front()])
""",
    "a push of a function that is not read, for all": """\
from launch.actions import ExecuteProcess
from my_helpers import common


def generate_launch_description():
    a = NODE
    b = NODE
    x = ExecuteProcess(cmd=['true'])
    ld = LaunchDescription(common())
    ld.add_action(x)
    ld.add_action(RegisterEventHandler(OnProcessExit(target_action=x, on_exit=[a])))
    ld.add_action(GroupAction([PUSH('/one'), b]))
    return ld
""",
    "an imported function with the name of a method": """
try:
    from my_helpers import prefix  # returns PUSH('one')
except ImportError:
    def prefix():
        return LogInfo(msg='no namespace')


def generate_launch_description():
    a = NODE
    b = NODE
    return LaunchDescription([GroupAction([PUSH('one'), a]), prefix(), b])
""",
    "a context given to code that is not read": """\
from my_helpers import enter


def setup(context):
    enter(context)


def generate_launch_description():
    a = NODE
    b = NODE
    return LaunchDescription([GroupAction([PUSH('one'), a]), OpaqueFunction(function=setup), b])
""",
    "a name bound in a comprehension": """
def generate_launch_description():
    a = NODE
    b = NODE
    ns = 'two'
    used = [ns := name for name in ('one',)]
    return LaunchDescription([GroupAction([PUSH('one'), a]), GroupAction([PUSH(ns), b])])
""",
    "a remapping of the namespace of one node": """
def generate_launch_description():
    a = Node(package='p', executable='e', name='d', output='screen', remappings=[('n:__ns', '/one')])
    b = NODE
    return LaunchDescription([a, GroupAction([PUSH('one'), b])])
""",
    "a launch file that includes itself": """\
from launch.launch_description_sources import PythonLaunchDescriptionSource
from launch.substitutions import ThisLaunchFileDir


def generate_launch_description():
    a = NODE
    b = NODE
    again = IncludeLaunchDescription(
        PythonLaunchDescriptionSource([ThisLaunchFileDir(), '/places.launch.py']),
        launch_arguments={'more': 'false'}.items(), condition=IfCondition(LaunchConfiguration('more')))
    return LaunchDescription([a, GroupAction([PUSH('one'), b]), GroupAction([PUSH('one'), again])])
""",
    "a list taken twice": """
def setup(context):
    a = NODE
    b = NODE
    return [a, GroupAction([PUSH('one'), b])]


def generate_launch_description():
    return LaunchDescription([OpaqueFunction(function=setup), PUSH('one')] * 2)
""",
    "a third node under a condition beside the second": """
def generate_launch_description():
    a = NODE
    b = NODE
    return LaunchDescription([
        GroupAction([PUSH('one'), a]),
        GroupAction([PUSH('two'), b]),
        GroupAction([PUSH('two'), NODE], condition=IfCondition(LaunchConfiguration('x'))),
    ])
""",
    "a third node under a condition beside the first": """
def generate_launch_description():
    a = NODE
    b = NODE
    return LaunchDescription([
        GroupAction([PUSH('one'), a]), b,
        GroupAction([PUSH('one'), NODE], condition=IfCondition(LaunchConfiguration('sim')))])
""",
    "an argument declared in a loop": """
def generate_launch_description():
    a = NODE
    b = NODE
    return LaunchDescription([
        *[DeclareLaunchArgument('ns', default_value='r') for _ in range(2)],
        GroupAction([PUSH(LaunchConfiguration('ns')), a]),
        GroupAction([PUSH(LaunchConfiguration('ns')), b]),
    ])
""",
    "a class that pushes": """
class Push(GroupAction):
    def __init__(self):
        super().__init__([PUSH('one')], scoped=False)


def generate_launch_description():
    a = NODE
    b = NODE
    return LaunchDescription([GroupAction([Push(), a]), GroupAction([PUSH('one'), b])])
""",
    "a decorated function that pushes": """
@wrap
def note():
    return LogInfo(msg='x')


def generate_launch_description():
    a = NODE
    b = NODE
    return LaunchDescription([GroupAction([note(), a]), GroupAction([PUSH('one'), b])])
""",
    "a star import that may replace a push": """\
from my_shim import *


def generate_launch_description():
    a = NODE
    b = NODE
    return LaunchDescription([GroupAction([PUSH('one'), a]), GroupAction([PUSH('two'), b])])
""",
    "a decorated entry point": """
def twice(function):
    return lambda: LaunchDescription([function(), GroupAction([PUSH('one'), function()])])


@twice
def generate_launch_description():
    a = NODE
    b = NODE
    return LaunchDescription([a, GroupAction([PUSH('one'), b])])
""",
    "nodes of an object": """
class Robot:
    def __init__(self):
        self.a = NODE
        self.b = NODE


def generate_launch_description():
    robot = Robot()
    return LaunchDescription([GroupAction([PUSH('one'), robot.a, robot.b])])
""",
    "the results of a call taken one by one": """
def lidars():
    front = NODE
    rear = NODE
    return front, rear


def generate_launch_description():
    front, rear = lidars()
    return LaunchDescription([GroupAction([PUSH('front'), front]), GroupAction([PUSH('rear'), rear])])
""",
    "the text ros_namespace beside two groups": """
def generate_launch_description():
    a = NODE
    b = NODE
    x = 'ros_namespace'
    return LaunchDescription([GroupAction([PUSH('one'), a]), GroupAction([PUSH('one'), b])])
""",
    "the namespace of an object that changes": """
class Robot:
    def __init__(self):
        a = NODE
        b = NODE
        self.ld = LaunchDescription()
        self.ns = 'one'
        self.ld.add_action(GroupAction([PUSH(self.ns), a]))
        self.ns = 'two'
        self.ld.add_action(GroupAction([PUSH(self.ns), b]))


def generate_launch_description():
    return Robot().ld
""",
    "a name that a comprehension binds again": """
def generate_launch_description():
    a = [NODE]
    b = NODE
    front = [GroupAction([PUSH('one'), a]) for a in a]
    if len(front) > 5:
        return LaunchDescription(a)
    return LaunchDescription([*front, GroupAction([PUSH('one'), b])])
""",
    "a list that gets a push, used twice": """
def generate_launch_description():
    a = NODE
    b = NODE
    extra = [LogInfo(msg='x')]
    one = PUSH('one')
    extra.append(one)
    return LaunchDescription([GroupAction([*extra, a]), GroupAction([*extra]), GroupAction([PUSH('one'), b])])
""",
    "a launch configuration out of a dict that is set again": """
def generate_launch_description():
    a = NODE
    b = NODE
    configs = {'ns': LaunchConfiguration('ns')}
    ns = configs['ns']
    first = GroupAction([SetLaunchConfiguration('ns', 'one'), PUSH(ns), a])
    return LaunchDescription([first, GroupAction([SetLaunchConfiguration('ns', 'two'), PUSH(ns), b])])
""",
    "one action of a helper, without its push": """
def actions():
    a = NODE
    return [PUSH('one'), a]


def generate_launch_description():
    b = NODE
    return LaunchDescription([b, actions()[1]])
""",
    "a context given on to code that is not read": """\
from my_shim import place_all


def robots(context):
    place_all(context)
    return []


def setup(context):
    return robots(context)


def generate_launch_description():
    a = NODE
    b = NODE
    return LaunchDescription([GroupAction([PUSH('one'), a]), OpaqueFunction(function=setup), b])
""",
    "a namespace that ends with a slash": """
def generate_launch_description():
    a = NODE
    b = NODE
    ns = LaunchConfiguration('ns')
    return LaunchDescription([GroupAction([PUSH([ns, '/one/']), a]), GroupAction([PUSH([ns, '/one']), b])])
""",
    "a helper called in a timer, before a push for all": """
def robot():
    a = NODE
    return GroupAction([a])


def generate_launch_description():
    b = NODE
    return LaunchDescription([TimerAction(period=1.0, actions=[robot()]), PUSH('one'), b])
""",
    "a long namespace beside its end": """
def generate_launch_description():
    a = NODE
    b = NODE
    return LaunchDescription([
        GroupAction([PUSH(LaunchConfiguration('ns')), PUSH('robot/arm/left'), a]),
        GroupAction([PUSH('robot/arm/left'), b]),
    ])
""",
    "an event handler, and a description that a helper fills": """\
from my_shim import place_all


def generate_launch_description():
    a = NODE
    b = NODE
    ld = LaunchDescription()
    place_all(ld)
    ld.add_action(RegisterEventHandler(OnProcessExit(on_exit=[a])))
    ld.add_action(GroupAction([PUSH('/one'), b]))
    return ld
""",
    "an event handler beside a timer that may push": """
def generate_launch_description():
    a = NODE
    b = NODE
    return LaunchDescription([
        GroupAction([PUSH('one'), a]),
        TimerAction(period=1.0, actions=pick('actions')),
        RegisterEventHandler(OnProcessExit(on_exit=[b])),
    ])
""",
    "namespaces with a long common end": """
def generate_launch_description():
    a = NODE
    b = NODE
    end = 'xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx'
    return LaunchDescription([
        GroupAction([PUSH(['one/', end, end]), a]),
        GroupAction([PUSH(['two/', end, end]), b]),
    ])
""",
    "a push of a computed namespace added between two nodes of a list": """
def generate_launch_description():
    actions = []
    actions.append(NODE)
    actions.append(PUSH(LaunchConfiguration('ns')))
    actions.append(NODE)
    return LaunchDescription(actions)
""",
    "a timer in a group below a push for the whole launch": """
def generate_launch_description():
    a = NODE
    return LaunchDescription([PUSH('one'), GroupAction([a, TimerAction(period=1.0, actions=[NODE])])])
""",
}


@pytest.mark.parametrize("push", ["PushRosNamespace", "PushROSNamespace"])
class TestNodesAreComparedWhereTheyArePlaced:
    @staticmethod
    def _found(tmp_path, source, push):
        source = _PLACES + source.replace("NODE", "Node(package='p', executable='e', name='d', output='screen')")
        path = write_launch_file(tmp_path, "places.launch.py", source.replace("PUSH", push))
        issues = validate_file(path)
        assert not [i for i in issues if i.severity == "error" and "Duplicate" not in i.message]
        return [(i.severity, i.message) for i in issues if "Duplicate" in i.message]

    @pytest.mark.parametrize("shape", _APART)
    def test_a_name_placed_once_is_read_as_its_value(self, tmp_path, push, shape):
        assert self._found(tmp_path, _APART[shape], push) == []

    @pytest.mark.parametrize("shape", _NOT_COMPARED)
    def test_a_place_that_is_not_shown_is_not_compared_with_a_written_one(self, tmp_path, push, shape):
        assert self._found(tmp_path, _NOT_COMPARED[shape], push) == []

    @pytest.mark.parametrize("shape", _NOT_ADDED)
    def test_nodes_that_no_run_starts_together_get_no_new_finding(self, tmp_path, push, shape):
        assert self._found(tmp_path, _NOT_ADDED[shape], push) == []

    @pytest.mark.parametrize("shape", _ON_HUMBLE)
    def test_a_push_in_a_timer_is_a_warning_for_humble(self, tmp_path, push, shape):
        (severity, message), = self._found(tmp_path, _ON_HUMBLE[shape], push)
        assert severity == "warning" and "on Humble, a TimerAction" in message

    @pytest.mark.parametrize("shape", _TOGETHER)
    def test_a_duplicate_stays_an_error(self, tmp_path, push, shape):
        assert [severity for severity, _ in self._found(tmp_path, _TOGETHER[shape], push)] == ["error"]

    @pytest.mark.parametrize("shape", _NOT_SHOWN)
    def test_a_place_that_is_not_shown_is_a_warning(self, tmp_path, push, shape):
        (severity, message), = self._found(tmp_path, _NOT_SHOWN[shape], push)
        assert severity == "warning"
        assert "the check cannot tell whether both are placed in one namespace" in message

    def test_one_of_two_variables_is_a_warning(self, tmp_path, push):
        source = _ENTRY + _NODES + f"""
    return LaunchDescription([a if pick('front') else b, {_ELSEWHERE}])
"""
        (severity, message), = self._found(tmp_path, source, push)
        assert severity == "warning" and "only one of them is started" in message

    @pytest.mark.parametrize("function", [_ENTRY, "\ndef robot():\n"], ids=["entry point", "helper"])
    @pytest.mark.parametrize("shape", ["LaunchDescription([{}])", "{}"], ids=["description", "group"])
    def test_a_named_node_meets_the_one_written_in_its_group(self, tmp_path, push, function, shape):
        source = function + "    a = NODE\n    return " + shape.format("GroupAction([PUSH('one'), a, NODE])") + "\n"
        source += "" if function == _ENTRY else _ENTRY + "    return LaunchDescription([wrap(robot())])\n"
        assert self._found(tmp_path, source, push) == [
            ("error", "Duplicate node name 'd' in namespace 'one' (first defined at line 11)")]

    def test_one_node_by_two_names(self, tmp_path, push):
        source = _ENTRY + _NODES + """
    c = d = NODE
    return LaunchDescription([GroupAction([PUSH('one'), c]), GroupAction([PUSH('two'), b, a])])
"""
        assert [severity for severity, _ in self._found(tmp_path, source, push)] == ["error", "warning"]

    def test_a_node_written_under_a_named_namespace_is_compared(self, tmp_path, push):
        source = _ENTRY + _NODES + "    ns = 'one'\n"
        source += "    return LaunchDescription([a, GroupAction([PUSH(ns), b, NODE])])\n"
        assert self._found(tmp_path, source, push) == [
            ("error", "Duplicate node name 'd' in namespace 'one' (first defined at line 12)")]

    @pytest.mark.parametrize("calls", [
        "[{} for {}]", "{{{} for {}}}", "({} for {})", "{{ns: {} for {}}}.values()",
    ], ids=["list", "set", "generator", "dict"])
    def test_a_helper_called_in_a_comprehension_may_run_twice(self, tmp_path, push, calls):
        calls = calls.format("wrap(ns, outer())", "ns in pick('robots')")
        source = _ROBOT_BY_HELPER + f"    return LaunchDescription([*{calls}])\n"
        assert [severity for severity, _ in self._found(tmp_path, source, push)] == ["warning"]

    def test_helpers_that_call_each_other_end(self, tmp_path, push):
        source = _ROBOT_BY_HELPER.replace("GroupAction([a", "GroupAction([outer(), a")
        source += "    return LaunchDescription([robot()])\n"
        assert [severity for severity, _ in self._found(tmp_path, source, push)] == ["warning"]

    def test_two_nodes_behind_one_push_meet_in_any_namespace(self, tmp_path, push):
        source = _ENTRY + """
    x = Node(package='p', executable='e', name='x', output='screen')
    return LaunchDescription([x, GroupAction([PUSH(LaunchConfiguration('ns')), NODE, NODE])])
"""
        assert self._found(tmp_path, source, push) == [
            ("error", "Duplicate node name 'd' in namespace '<set at line 13>' (first defined at line 13)")]

    def test_a_push_without_a_namespace_is_read(self, tmp_path, push):
        source = _PLACES + _ENTRY + _NODES + """
    return LaunchDescription([GroupAction([PUSH(), a]), GroupAction([PUSH('two'), b])])
"""
        source = source.replace("NODE", "Node(package='p', executable='e', name='d', output='screen')")
        issues = validate_file(write_launch_file(tmp_path, "places.launch.py", source.replace("PUSH", push)))
        assert [i.severity for i in issues if "Duplicate" in i.message] == ["warning"]

    @pytest.mark.parametrize("returns", [
        "    try:\n        import driver\n        return {}\n    except ImportError:\n        return {}\n",
        "    for _ in range(pick('n')):\n        return {}\n    return {}\n",
        "    if pick('p'):\n        return {}\n    return {}\n",
    ], ids=["try", "for", "if"])
    @pytest.mark.parametrize("elsewhere", ["", _ELSEWHERE], ids=["no push", "push"])
    def test_nodes_of_two_returns_are_never_built_together(self, tmp_path, push, returns, elsewhere):
        built = [f"LaunchDescription([a, {elsewhere}])", "LaunchDescription([b])"]
        named = _NODES + returns.format(*built)
        inline = returns.format(*(text.replace("[a", "[NODE").replace("[b", "[NODE") for text in built))
        for source in (inline, named):
            (severity, message), = self._found(tmp_path, _ENTRY + source, push)
            assert severity == "warning" and "only one of them is built per evaluation" in message

    def test_nodes_written_in_their_group_are_read_as_before(self, tmp_path, push):
        conditional = "Node(package='p', executable='e', name='d', output='screen', condition=IfCondition(sim))"
        source = _ENTRY + f"""
    sim = LaunchConfiguration('sim')
    ld = LaunchDescription()
    ld.add_action(GroupAction([PUSH('one'), NODE, {conditional}], condition=IfCondition(sim)))
    return ld
"""
        (severity, message), = self._found(tmp_path, source, push)
        assert severity == "warning" and "(conditional; " in message

    def test_a_named_node_meets_the_one_written_under_its_condition(self, tmp_path, push):
        source = """
def build():
    a = NODE
    sim = LaunchConfiguration('sim')
    ld = LaunchDescription()
    ld.add_action(GroupAction([a, NODE], condition=IfCondition(sim)))
    ld.add_action(""" + _ELSEWHERE + """)
    return ld

""" + _ENTRY + "    return build()\n"
        (severity, message), = self._found(tmp_path, source, push)
        assert severity == "error" and "both guarded by the same condition" in message

    @pytest.mark.parametrize("source", [_ENTRY + """
    a = NODE
    return LaunchDescription([a, RegisterEventHandler(OnProcessExit(target_action=a, on_exit=[NODE]))])
""", f"""
def build():
    ld = LaunchDescription([{_ELSEWHERE}])
    ld.add_action(NODE)
    ld.add_action(GroupAction([NODE], condition=IfCondition(LaunchConfiguration('sim'))))
    return ld

{_ENTRY}
    return build()
"""], ids=["started again by a handler", "written in a helper"])
    def test_a_conditional_duplicate_stays_a_warning(self, tmp_path, push, source):
        (severity, message), = self._found(tmp_path, source, push)
        assert severity == "warning" and "(conditional; " in message

    @pytest.mark.parametrize("namespace, shown", [
        ("'one'", "one"), ("LaunchConfiguration('ns')", "<set at launch>")], ids=["literal", "set at launch"])
    def test_the_message_names_the_namespace_of_the_place(self, tmp_path, push, namespace, shown):
        source = _ENTRY + _NODES + f"    return LaunchDescription([GroupAction([PUSH({namespace}), a, b])])\n"
        assert self._found(tmp_path, source, push) == [
            ("error", f"Duplicate node name 'd' in namespace '{shown}' (first defined at line 11)")]

    @pytest.mark.parametrize("places", [
        "front(), rear()", "GroupAction([PUSH('one'), front()]), GroupAction([PUSH('two'), rear()])",
    ], ids=["together", "apart"])
    def test_nodes_that_helpers_return(self, tmp_path, push, places):
        # In a name they are read at the call; where the call is written, a function has always been a doubt.
        helpers = "".join(f"\ndef {name}():\n    a = NODE\n    return a\n\n" for name in ("front", "rear"))
        inline = helpers.replace("    a = NODE\n    return a\n", "    return NODE\n\n")
        entry = _ENTRY + f"    return LaunchDescription([{places}, {_ELSEWHERE}])\n"
        assert [severity for severity, _ in self._found(tmp_path, inline + entry, push)] == ["warning"]
        named = ["error"] if places.startswith("front") else ["warning"]
        assert [severity for severity, _ in self._found(tmp_path, helpers + entry, push)] == named

    def test_one_action_in_two_places_is_not_two_nodes(self, tmp_path, push):
        source = _ENTRY + """
    a = NODE
    ld = LaunchDescription([GroupAction([PUSH('one')])])
    if pick('grouped'):
        ld.add_action(GroupAction([PUSH('two'), a]))
    else:
        ld.add_action(a)
    return ld
"""
        assert self._found(tmp_path, source, push) == []

    @pytest.mark.parametrize("actions", [
        "GroupAction([PUSH('one'), TimerAction(period=1.0, actions=[a])]), "
        "GroupAction([PUSH('two'), TimerAction(period=1.0, actions=[b])])",
        "a, GroupAction([PUSH('two'), TimerAction(period=1.0, actions=[b])])",
        "GroupAction([PUSH('two'), TimerAction(period=1.0, actions=[a])]), b",
        "a, GroupAction([PUSH('/one'), TimerAction(period=1.0, actions=[b])])",
    ], ids=["two groups", "one group", "one group first", "an absolute namespace"])
    def test_a_timer_in_a_group_is_a_warning_for_humble(self, tmp_path, push, actions):
        # TimerAction.handle of launch 1.0.x starts its actions with the launch
        # configurations of that moment; Jazzy and later restore those of the group.
        source = _ENTRY + _NODES + f"    return LaunchDescription([{actions}])\n"
        (severity, message), = self._found(tmp_path, source, push)
        assert severity == "warning" and "on Humble, a TimerAction" in message

    def test_one_timer_in_a_name_is_read_the_same(self, tmp_path, push):
        source = _ENTRY + _NODES + """
    late = TimerAction(period=1.0, actions=[b])
    return LaunchDescription([a, GroupAction([PUSH('two'), late])])
"""
        (severity, message), = self._found(tmp_path, source, push)
        assert severity == "warning" and "on Humble, a TimerAction" in message

    def test_alternatives_by_condition_in_a_namespace_set_at_launch_are_no_error(self, tmp_path, push):
        # The shape of the localization launch file of Navigation2, with its actions in variables.
        named = """
    composed = LaunchConfiguration('use_composition')
    push = PUSH(LaunchConfiguration('namespace'))
    a = Node(package='p', executable='e', name='d', output='screen', condition=IfCondition(composed))
    b = Node(package='p', executable='e', name='d', output='screen', condition=IfCondition(['not ', composed]))
    ld = LaunchDescription()
    ld.add_action(GroupAction(actions=[push, a, b]))
    return ld
"""
        inline = named
        for name in ("push", "a", "b"):
            value = named.split(f"    {name} = ")[1].splitlines()[0]
            inline = inline.replace(f"    {name} = {value}\n", "").replace(f"{name}, ", f"{value}, ", 1)
        inline = inline.replace(", b]", f", {named.split('    b = ')[1].splitlines()[0]}]")
        assert inline.count(" = ") == 2
        assert self._found(tmp_path, _ENTRY + inline, push) == []
        (severity, message), = self._found(tmp_path, _ENTRY + named, push)
        assert severity == "warning" and "(conditional; " in message

    @pytest.mark.parametrize("lists", [
        "    x = [a]\n    x.append(x)\n", "    y = [a]\n    x = [y]\n    y.append(x)\n",
        "    x = [a, x]\n", "    y = [x, a]\n    x = [y]\n",
    ])
    def test_lists_that_hold_each_other_end(self, tmp_path, push, lists):
        source = _ENTRY + _NODES + lists + f"    return LaunchDescription([*x, b, {_ELSEWHERE}])\n"
        assert len(self._found(tmp_path, source, push)) == 1

    # Deeper than Python's stack, every node is compared where it is written.
    @pytest.mark.parametrize("depth, severities", [(50, []), (2000, ["error"])])
    def test_groups_in_groups_are_followed_up_to_a_depth(self, tmp_path, push, depth, severities):
        chain = "".join(f"    g{n + 1} = GroupAction([PUSH('one'), g{n}])\n" for n in range(depth))
        source = _ENTRY + "    g0 = NODE\n    b = NODE\n" + chain + f"    return LaunchDescription([g{depth}, b])\n"
        assert [severity for severity, _ in self._found(tmp_path, source, push)] == severities

    @pytest.mark.parametrize("second", [
        "LaunchConfiguration('ns')", "LaunchConfiguration('ns', default='one')",
        "LaunchConfiguration(variable_name='ns')", "LaunchConfiguration('other')", "'one'", "['one']", "pick('ns')",
    ])
    def test_a_duplicate_is_never_silent_when_a_namespace_is_set_at_launch(self, tmp_path, push, second):
        source = _ENTRY + _NODES + f"""
    return LaunchDescription([
        GroupAction([PUSH(LaunchConfiguration('ns')), a]), GroupAction([PUSH({second}), b])])
"""
        same = second == "LaunchConfiguration('ns')"
        assert [severity for severity, _ in self._found(tmp_path, source, push)] == ["error" if same else "warning"]

    @pytest.mark.parametrize("value", [
        "LaunchConfiguration('ns').perform(context)", "os.getenv('NS')", "os.environ['NS']",
        "os.environ.get('NS', 'one')", "f'robot{pick(1)}'", "str(pick('ns'))",
    ])
    def test_a_namespace_that_python_reads_once_is_one_place(self, tmp_path, push, value):
        source = f"""\
import os


def setup(context):
    a = NODE
    b = NODE
    ns = {value}
    return [SetLaunchConfiguration('mode', 'x'), GroupAction([PUSH(ns), a]), GroupAction([PUSH(ns), b])]

""" + _ENTRY + "    return LaunchDescription([OpaqueFunction(function=setup)])\n"
        assert [severity for severity, _ in self._found(tmp_path, source, push)] == ["error"]

    def test_a_namespace_that_doubles_forty_times_is_read(self, tmp_path, push):
        source = _ENTRY + _NODES + "    n0 = 'x'\n" + "".join(f"    n{i} = n{i - 1} + n{i - 1}\n" for i in range(1, 41))
        source += "    return LaunchDescription([GroupAction([PUSH(n40), a]), GroupAction([PUSH('y'), b])])\n"
        assert self._found(tmp_path, source, push) == []

    @pytest.mark.parametrize("fill", [
        "    front.append(a)\n    rear.append(b)\n", "    front.extend([a])\n    rear.extend([b])\n",
        "    front += [a]\n    rear += [b]\n", "    more = [a]\n    front.extend(more)\n    rear.append(b)\n",
    ], ids=["append", "extend", "+=", "extend by a variable"])
    @pytest.mark.parametrize("second, expected", [("one", ["error"]), ("two", [])])
    def test_a_list_filled_line_by_line_is_read_as_written(self, tmp_path, push, fill, second, expected):
        source = _ENTRY + _NODES + "    front = [PUSH('one')]\n    rear = []\n"
        source += f"    rear.append(PUSH({second!r}))\n" + fill
        source += "    return LaunchDescription([GroupAction(front), GroupAction(rear)])\n"
        assert [severity for severity, _ in self._found(tmp_path, source, push)] == expected

    @pytest.mark.parametrize("change", [
        "    front = [PUSH('one')]\n    if pick('a'):\n        front.append(a)\n    group = GroupAction(front)\n",
        "    front = [PUSH('one')]\n    group = GroupAction(front)\n    front.append(a)\n",
        "    front = [PUSH('one')]\n    front.append(a)\n    group = GroupAction(front)\n    front.append(group)\n",
    ], ids=["in a branch", "after its use", "before and after its use"])
    def test_a_list_filled_at_another_time_is_a_warning(self, tmp_path, push, change):
        source = _ENTRY + _NODES + change + "    return LaunchDescription([group, GroupAction([PUSH('one'), b])])\n"
        assert [severity for severity, _ in self._found(tmp_path, source, push)] == ["warning"]

    @pytest.mark.parametrize("third", [
        "Node(package='d', executable='d', name='d', namespace=NAMESPACE)",
        "Node(package='d', executable='d', name='d', namespace=LaunchConfiguration('ns'))",
        "Node(package='d', executable='d', name='d', **pick('options'))",
    ], ids=["variable", "launch configuration", "options"])
    def test_a_node_in_an_unread_namespace_is_not_shown_apart(self, tmp_path, push, third):
        source = "NAMESPACE = 'rear'\n" + _ENTRY + _NODES + f"    third = {third}\n"
        source += "    groups = [GroupAction([PUSH('front'), a]), GroupAction([PUSH('rear'), b])]\n"
        source += "    return LaunchDescription([*groups, third])\n"
        assert [severity for severity, _ in self._found(tmp_path, source, push)] == ["warning"]
        source = "NAMESPACE = 'rear'\n" + _ENTRY + f"    a = NODE\n    third = {third}\n"
        source += "    return LaunchDescription([GroupAction([PUSH('front'), a]), third])\n"
        assert self._found(tmp_path, source, push) == []

    def test_a_namespace_that_may_be_empty_is_compared_with_none(self, tmp_path, push):
        source = _ENTRY + _NODES + """
    return LaunchDescription([GroupAction([PUSH(LaunchConfiguration('ns', default='')), a]), b])
"""
        assert [severity for severity, _ in self._found(tmp_path, source, push)] == ["warning"]

    @pytest.mark.parametrize("namespace", ["'one'", "LaunchConfiguration('ns')"])
    def test_a_condition_on_one_of_two_groups_is_a_warning(self, tmp_path, push, namespace):
        source = _ENTRY + _NODES + f"""
    return LaunchDescription([
        GroupAction([PUSH({namespace}), a]),
        GroupAction([PUSH({namespace}), b], condition=IfCondition(LaunchConfiguration('sim')))])
"""
        (severity, message), = self._found(tmp_path, source, push)
        assert severity == "warning" and "(conditional; " in message

    def test_a_file_without_a_push_keeps_the_error_beside_a_condition(self, tmp_path, push):
        source = _ENTRY + _NODES + """
    return LaunchDescription([a, GroupAction([b], condition=IfCondition(LaunchConfiguration('sim')))])
"""
        assert [severity for severity, _ in self._found(tmp_path, source, push)] == ["error"]

    @pytest.mark.parametrize("pushed", ["", "PUSH(ns), "], ids=["own namespace", "push"])
    def test_groups_that_set_the_launch_configuration_themselves_are_silent(self, tmp_path, push, pushed):
        node = "NODE" if pushed else "Node(package='p', executable='e', name='d', output='screen', namespace=ns)"
        source = _ENTRY + f"""
    ns = LaunchConfiguration('ns')
    front = GroupAction([SetLaunchConfiguration('ns', 'front'), {pushed}{node}])
    rear = GroupAction([SetLaunchConfiguration('ns', 'rear'), {pushed}{node}])
    return LaunchDescription([front, rear])
"""
        assert self._found(tmp_path, source, push) == []

    def test_nodes_in_groups_that_set_the_launch_configuration_are_a_warning(self, tmp_path, push):
        source = _ENTRY + _NODES + """
    ns = LaunchConfiguration('ns')
    return LaunchDescription([GroupAction([SetLaunchConfiguration('ns', 'front'), PUSH(ns), a]),
                              GroupAction([SetLaunchConfiguration('ns', 'rear'), PUSH(ns), b])])
"""
        assert [severity for severity, _ in self._found(tmp_path, source, push)] == ["warning"]

    def test_a_push_at_the_top_reaches_what_follows_it(self, tmp_path, push):
        apart = "GroupAction([PUSH('front'), a]), GroupAction([PUSH('rear'), b])"
        source = _ENTRY + _NODES + "    return LaunchDescription([PUSH('robot'), {}])\n"
        assert self._found(tmp_path, source.format(apart), push) == []
        assert self._found(tmp_path, source.replace("    b = NODE\n", "").format("a, NODE"), push) == [
            ("error", "Duplicate node name 'd' in namespace 'robot' (first defined at line 11)")]
        handler = "RegisterEventHandler(OnProcessExit(on_exit=[b]))"
        assert [severity for severity, _ in self._found(tmp_path, source.format("a, " + handler), push)] == ["warning"]

    def test_a_doubt_about_one_node_is_not_one_about_the_others(self, tmp_path, push):
        source = _ENTRY + _NODES + """    c = NODE
    return LaunchDescription([GroupAction([PUSH('front'), a]), GroupAction([PUSH('rear'), b]),
                              GroupAction([PUSH(pick('ns')), c])])
"""
        (severity, message), = self._found(tmp_path, source, push)
        assert severity == "warning" and "(first defined at line 11)" in message and "cannot tell" in message

    @pytest.mark.parametrize("first, second, severities", [
        ("LaunchConfigurationEquals('mode', 'sim')", "LaunchConfigurationEquals('mode', 'real')", ["warning"]),
        ("IfCondition(EqualsSubstitution(mode, 'sim'))", "UnlessCondition(EqualsSubstitution(mode, 'sim'))", []),
        ("IfCondition(EqualsSubstitution(mode, 'sim'))", "UnlessCondition(EqualsSubstitution(mode, 'a'))", ["warning"]),
        ("IfCondition(['not ', mode])", "UnlessCondition(['not ', mode])", []),
        ("IfCondition(pick('mode'))", "UnlessCondition(pick('mode'))", ["warning"]),
    ])
    def test_only_opposite_conditions_exclude_each_other(self, tmp_path, push, first, second, severities):
        source = f"""from launch.conditions import LaunchConfigurationEquals
from launch.substitutions import EqualsSubstitution
{_ENTRY}{_NODES}    mode = LaunchConfiguration('mode')
    return LaunchDescription([GroupAction([PUSH('one'), a], condition={first}),
                              GroupAction([PUSH('one'), b], condition={second})])
"""
        assert [severity for severity, _ in self._found(tmp_path, source, push)] == severities

    def test_flags_of_one_name_in_two_functions_are_two_flags(self, tmp_path, push):
        # The nodes of front:=true rear:=false start together.
        source = "".join(f"""
def {name}():
    flag = LaunchConfiguration('{name}')
    a = NODE
    return GroupAction([PUSH('one'), a], condition={condition}(flag))
""" for name, condition in (("front", "IfCondition"), ("rear", "UnlessCondition")))
        (severity, message), = self._found(
            tmp_path, source + _ENTRY + "    return LaunchDescription([front(), rear()])\n", push)
        assert severity == "warning" and "(conditional; " in message

    def test_a_node_started_again_when_the_first_one_exits_is_no_error(self, tmp_path, push):
        for first, again, verdict in (
                ("a", "NODE", ["warning"]), ("GroupAction([PUSH('one'), a])", "GroupAction([PUSH('one'), NODE])", [])):
            handler = f"RegisterEventHandler(OnProcessExit(target_action=a, on_exit=[{again}]))"
            source = _ENTRY + f"    a = NODE\n    return LaunchDescription([{first}, {handler}, {_ELSEWHERE}])\n"
            assert [severity for severity, _ in self._found(tmp_path, source, push)] == verdict

    def test_two_nodes_of_one_timer_are_compared_with_each_other(self, tmp_path, push):
        source = _ENTRY + """    a = NODE
    return LaunchDescription([GroupAction([PUSH('one'), TimerAction(period=2.0, actions=[a, NODE])])])
"""
        assert [severity for severity, _ in self._found(tmp_path, source, push)] == ["error"]

    @pytest.mark.parametrize("change", [
        "    front = [a, PUSH('one')]\n    front.reverse()\n",
        "    front = [PUSH('two'), a]\n    front.pop(0)\n",
        "    front = [PUSH('two'), a]\n    if pick('p'):\n        front.clear()\n",
        "    front = [a]\n    try:\n        front.insert(0, PUSH('one'))\n    except ValueError:\n        pass\n",
        "    front = []\n    pick('p') and front.append(PUSH('one'))\n    front.append(a)\n",
        "    front = []\n    if pick('p'):\n        front += [PUSH('one')]\n    front += [a]\n",
    ], ids=["reverse", "pop", "clear", "insert", "and", "+="])
    def test_a_list_that_changes_is_a_warning(self, tmp_path, push, change):
        source = _ENTRY + _NODES + change + """
    return LaunchDescription([GroupAction(front), GroupAction([PUSH('one'), b])])
"""
        assert [severity for severity, _ in self._found(tmp_path, source, push)] == ["warning"]

    def test_a_path_built_with_a_slash_changes_nothing(self, tmp_path, push):
        # The file is read to its end, also beside an operator that adds no list.
        source = "from pathlib import Path\nHERE = Path(__file__).parent / 'config'\n" + _ENTRY + _NODES + """
    print('%s' % (HERE / 'robot.yaml'), 2 * 3 - 1)
    return LaunchDescription([GroupAction([PUSH('front'), a]), GroupAction([PUSH('rear'), b])])
"""
        assert self._found(tmp_path, source, push) == []

    @pytest.mark.no_cover
    def test_lists_of_lists_as_a_namespace_take_no_time(self, tmp_path, push):
        names = "    n0 = 'a'\n" + "".join(f"    n{n + 1} = [n{n}, n{n}]\n" for n in range(40))
        source = _ENTRY + _NODES + names + """
    return LaunchDescription([GroupAction([PUSH(n40), a]), GroupAction([PUSH(n40), b])])
"""
        used = cpu_clock()
        assert [severity for severity, _ in self._found(tmp_path, source, push)] == ["error"]
        assert used() < 2

    def test_a_namespace_that_names_itself_leaves_the_other_findings(self, tmp_path, push):
        source = _PLACES + "ns = [ns, '/arm']\n" + _ENTRY + _NODES + """
    c = Node(package='p', name='c')
    return LaunchDescription([GroupAction([PUSH(ns), a]), GroupAction([PUSH(ns), b]), c])
"""
        source = source.replace("NODE", "Node(package='p', executable='e', name='d', output='screen')")
        issues = validate_file(write_launch_file(tmp_path, "places.launch.py", source.replace("PUSH", push)))
        assert [i.message.split(" (")[0] for i in issues if i.severity == "error"] == [
            "Node() missing required 'executable' argument", "Duplicate node name 'd' in namespace '<set at launch>'"]

    @pytest.mark.no_cover
    @pytest.mark.parametrize("bound", ["a{n}", "a"], ids=["each", "again"])
    def test_five_thousand_names_are_followed_in_linear_time(self, tmp_path, push, bound):
        def check(count):
            lines = "".join(f"    {name} = NODE\n    ld.add_action(GroupAction([PUSH('r{n}'), {name}]))\n"
                            for n in range(count) for name in [bound.format(n=n)])
            return self._found(tmp_path, _ENTRY + "    ld = LaunchDescription()\n" + lines + "    return ld\n", push)
        assert_linear(check, 9000)
        found = check(5000)
        assert [severity for severity, _ in found] == ["warning"] * (4999 if bound == "a" else 0)


def _never_to_be_listed(monkeypatch, *folders, error=PermissionError(13, "Permission denied")):
    """os.scandir() fails for *folders*, as for a user who may not read them; the tests may run as root."""
    scandir = os.scandir

    def refuse(path="."):
        if Path(path) in map(Path, folders):
            raise type(error)(*error.args, str(path))
        return scandir(path)
    monkeypatch.setattr(os, "scandir", refuse)


def _main(monkeypatch, capsys, *args):
    """(exit status, stdout, stderr) of the command line."""
    monkeypatch.setattr(sys, "argv", ["launch_validator.py", *map(str, args)])
    with pytest.raises(SystemExit) as ended:
        launch_validator.main()
    return (ended.value.code, *capsys.readouterr())


class TestDirectoriesThatCannotBeRead:
    MESSAGE = "Cannot list directory: Permission denied; the launch files below it were not checked"

    @pytest.fixture
    def tree(self, tmp_path):
        for name in ("open", "locked"):
            (tmp_path / name).mkdir()
            write_launch_file(tmp_path / name, "good.launch.py", VALID_LAUNCH)
        return tmp_path

    def test_nothing_else_to_check(self, tree, monkeypatch, capsys):
        (tree / "open" / "good.launch.py").unlink()
        _never_to_be_listed(monkeypatch, tree / "locked")
        code, out, _ = _main(monkeypatch, capsys, tree)
        assert code == 1 and f"[ERROR  ] {tree / 'locked'}:0: {self.MESSAGE}" in out
        assert "Checked 0 launch file(s)" in out and "No *.launch.py" not in out

    def test_beside_a_file_that_is_checked(self, tree, monkeypatch, capsys):
        _never_to_be_listed(monkeypatch, tree / "locked")
        code, out, _ = _main(monkeypatch, capsys, "--severity", "error", tree)
        assert code == 1 and "Checked 1 launch file(s)" in out and out.count(self.MESSAGE) == 1

    def test_the_findings_of_the_other_directories_stay(self, tree, monkeypatch, capsys):
        write_launch_file(tree / "open", "bad.launch.py", "def generate_launch_description(:\n")
        _never_to_be_listed(monkeypatch, tree / "locked")
        code, out, _ = _main(monkeypatch, capsys, tree)
        assert code == 1 and self.MESSAGE in out and "bad.launch.py:1: Syntax error" in out

    def test_the_directory_that_is_given(self, tree, monkeypatch, capsys):
        _never_to_be_listed(monkeypatch, tree)
        code, out, _ = _main(monkeypatch, capsys, tree)
        assert code == 1 and f"{tree}:0: {self.MESSAGE}" in out

    def test_every_directory_is_named(self, tree, monkeypatch):
        _never_to_be_listed(monkeypatch, tree / "locked", tree / "open")
        issues = launch_validator.validate_directory(str(tree)).issues
        assert [(issue.file, issue.message) for issue in issues] == [
            (str(tree / name), self.MESSAGE) for name in ("locked", "open")]

    @pytest.mark.parametrize("name", ["build", "install", ".git"])
    def test_a_directory_that_is_left_out_anyway(self, tree, monkeypatch, capsys, name):
        (tree / name).mkdir()
        _never_to_be_listed(monkeypatch, tree / name)
        code, out, _ = _main(monkeypatch, capsys, tree)
        assert code == 0 and "Checked 2 launch file(s)" in out and "Cannot list" not in out

    def test_a_directory_that_is_gone_by_now(self, tree, monkeypatch, capsys):
        _never_to_be_listed(monkeypatch, tree / "locked", error=FileNotFoundError(2, "No such file or directory"))
        code, out, _ = _main(monkeypatch, capsys, tree)
        assert code == 0 and "Checked 1 launch file(s)" in out and "Cannot list" not in out

    def test_a_directory_without_launch_files(self, tmp_path, monkeypatch, capsys):
        code, out, _ = _main(monkeypatch, capsys, tmp_path)
        assert code == 0 and out == "No *.launch.py or *_launch.py files found.\n"

    def test_a_file_below_it(self, tree, monkeypatch, capsys):
        path, stat = tree / "locked" / "good.launch.py", os.stat

        def refuse(name, *args, **options):
            if str(name) == str(path):
                raise PermissionError(13, "Permission denied", str(name))
            return stat(name, *args, **options)
        monkeypatch.setattr(os, "stat", refuse)
        code, out, err = _main(monkeypatch, capsys, path)
        assert (code, out) == (1, "") and err == f"Error: Path cannot be read: {path}: Permission denied\n"

    def test_a_path_that_does_not_exist(self, tree, monkeypatch, capsys):
        for path in (tree / "missing", tree / "open" / "good.launch.py" / "below"):
            code, out, err = _main(monkeypatch, capsys, path)
            assert (code, out) == (1, "") and err == f"Error: Path does not exist: {path}\n"

    @pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root may read every directory")
    def test_without_a_stand_in(self, tree):
        (tree / "locked").chmod(0)
        try:
            result = run_script(str(tree))
        finally:
            (tree / "locked").chmod(0o755)
        assert result.returncode == 1 and self.MESSAGE in result.stdout


XML_LAUNCH = '<?xml version="1.0"?>\n<launch>\n  <node pkg="demo" exec="driver"/>\n</launch>\n'


class TestOtherLaunchFormats:
    @pytest.mark.parametrize("name, text", [
        ("robot.launch.xml", XML_LAUNCH), ("robot.xml", XML_LAUNCH), ("ROBOT.LAUNCH.XML", XML_LAUNCH),
        ("robot.launch.yaml", "launch:\n- node: {pkg: demo, exec: driver}\n"),
        ("robot.launch.yml", "{launch: []}\n"), ("robot.yaml", "# nothing yet\n"), ("robot.yml", ""),
        ("robot.launch", "\n" + XML_LAUNCH[22:]), ("robot", "\ufeff" + XML_LAUNCH), ("my robot.launch.xml", XML_LAUNCH),
    ], ids=["launch.xml", "xml", "capitals", "yaml block", "yaml flow", "yaml comment", "yaml empty", "launch",
            "no suffix", "space"])
    def test_a_file_that_is_not_python_is_said_to_be_so(self, tmp_path, monkeypatch, capsys, name, text):
        path = tmp_path / name
        path.write_text(text, encoding="utf-8")
        code, out, err = _main(monkeypatch, capsys, path)
        assert (code, out) == (1, "")
        assert err == (f"Error: XML and YAML launch files are not supported: {path}. "
                       f"Check them with ros2 launch {shlex.quote(str(path))} --show-args\n")

    @pytest.mark.parametrize("name", ["robot.launch.py", "robot.launch", "robot", "robot.txt"])
    def test_a_python_file_is_checked_whatever_its_name(self, tmp_path, monkeypatch, capsys, name):
        code, out, err = _main(monkeypatch, capsys, write_launch_file(tmp_path, name, VALID_LAUNCH))
        assert code == 0 and "Checked 1 launch file(s)" in out and err == ""

    @pytest.mark.parametrize("name, text", [
        ("robot.launch.py", XML_LAUNCH), ("robot.launch", "def generate_launch_description(:\n")],
        ids=["XML in a Python file", "Python"])
    def test_a_syntax_error_of_a_python_file_stays_one(self, tmp_path, monkeypatch, capsys, name, text):
        code, out, err = _main(monkeypatch, capsys, write_launch_file(tmp_path, name, text))
        assert code == 1 and ":1: Syntax error: " in out and err == ""

    def test_they_are_left_out_in_a_directory(self, tmp_path, monkeypatch, capsys):
        write_launch_file(tmp_path, "robot.launch.xml", XML_LAUNCH)
        write_launch_file(tmp_path, "robot.launch.yaml", "launch: []\n")
        code, out, _ = _main(monkeypatch, capsys, tmp_path)
        assert code == 0 and out == "No *.launch.py or *_launch.py files found.\n"


_X = "Node(package='a', executable='b', name='x', output='screen')"
_CONTAINER = """ComposableNodeContainer(package='rclcpp_components', executable='component_container',
        name='x', namespace='', output='screen', composable_node_descriptions=[])"""
_HANDED = _PLACES + """
from launch.conditions import IfCondition, UnlessCondition
from launch_ros.actions import ComposableNodeContainer
from robots import front, rear, when

simulated = LaunchConfiguration('simulated')


def pushed(name):
    return [PushRosNamespace(name)]


def guarded(condition, node):
    return GroupAction([node], condition=condition)


class Robot:
    def __init__(self, name):
        self.name = name

    def group(self, node):
        return GroupAction([PushRosNamespace(self.name), node])

    def add_action(self, node):
        self.held = self.group(node)


""" + _ENTRY


@pytest.mark.parametrize("node", [_X, _CONTAINER], ids=["Node", "ComposableNodeContainer"])
class TestAnErrorNeedsTwoNodesThatCertainlyMeet:
    def _found(self, tmp_path, body, node):
        path = write_launch_file(tmp_path, "handed.launch.py", _HANDED + body.replace("NODE", node))
        return [issue.severity for issue in validate_file(path) if "Duplicate" in issue.message]

    @pytest.mark.parametrize("body", [
        "    return LaunchDescription([GroupAction(pushed('l') + [NODE]), GroupAction(pushed('r') + [NODE])])\n",
        "    return LaunchDescription([front(NODE), rear(NODE)])\n",
        "    return LaunchDescription([when(IfCondition(simulated), NODE), when(UnlessCondition(simulated), NODE)])\n",
        "    return LaunchDescription([guarded(IfCondition(simulated), NODE), "
        "guarded(UnlessCondition(simulated), NODE)])\n",
        "    return LaunchDescription([Robot('l').group(NODE), Robot('r').group(NODE)])\n",
        "    nodes = {'simulated': NODE, 'real': NODE}\n    return LaunchDescription([nodes.get('real')])\n",
        "    nodes = {'simulated': NODE, 'real': NODE}\n    return LaunchDescription([nodes.get(pick('kind'))])\n",
        "    table = [(pick('simulated'), NODE), (not pick('simulated'), NODE)]\n"
        "    return LaunchDescription([node for wanted, node in table if wanted])\n",
        "    old = NODE\n    new = NODE\n    return LaunchDescription([new])\n",
        "    return LaunchDescription([\n"
        "        GroupAction([PushRosNamespace(LaunchConfiguration('a'), condition=IfCondition(simulated)), NODE]),\n"
        "        GroupAction([PushRosNamespace(LaunchConfiguration('b'), condition=IfCondition(simulated)), NODE])])\n",
        "    left, right = Robot('l'), Robot('r')\n    left.add_action(NODE)\n    right.add_action(NODE)\n"
        "    return LaunchDescription([left.held, right.held])\n",
        "    ld = LaunchDescription()\n    node = NODE\n    ld.add_action(front(node, 'l'))\n"
        "    node = NODE\n    ld.add_action(front(node, 'r'))\n    return ld\n",
        "    return LaunchDescription([table()['real']])\n\n\n"
        "def table():\n    return {'simulated': NODE, 'real': NODE}\n",
    ], ids=["pushes joined with a list", "imported functions", "an imported function with two conditions",
            "a function that sets a condition", "a method", "an entry of a dict", "any entry of a dict",
            "a table that is filtered", "a variable that nothing uses", "two namespaces set at launch",
            "a method named like that of a description", "one variable for both",
            "an entry of a dict that a function returns"])
    def test_it_is_no_error(self, tmp_path, node, body):
        assert "error" not in self._found(tmp_path, body, node)

    @pytest.mark.parametrize("body", [
        "    return LaunchDescription([when(IfCondition(simulated), [NODE, NODE])])\n",
        "    return LaunchDescription([front(NODE), front(NODE)])\n",
        "    return LaunchDescription([PushRosNamespace(LaunchConfiguration('ns'))] + [NODE, NODE])\n",
        "    return LaunchDescription([PushRosNamespace(LaunchConfiguration('ns')), NODE, NODE])\n",
        "    return LaunchDescription([SetLaunchConfiguration('ros_namespace', LaunchConfiguration('ns')), "
        "NODE, NODE])\n",
        "    return LaunchDescription([GroupAction([NODE, NODE], "
        "launch_configurations={'ros_namespace': LaunchConfiguration('ns')})])\n",
    ], ids=["one list given away", "given to one function in the same way", "a push joined with a list",
            "one push", "one namespace set at launch", "a namespace set for one group"])
    def test_it_stays_an_error(self, tmp_path, node, body):
        assert self._found(tmp_path, body, node) == ["error"]

    @pytest.mark.parametrize("given", ["[nodes.get('l'), nodes.get('r')]", "list(nodes.values())"])
    def test_all_entries_of_a_dict_meet(self, tmp_path, node, given):
        source = _PLACES.replace("PUSH", "ComposableNodeContainer") + _ENTRY
        source += f"    nodes = {{'l': {node}, 'r': {node}}}\n    return LaunchDescription({given})\n"
        issues = validate_file(write_launch_file(tmp_path, "entries.launch.py", source))
        assert [issue.severity for issue in issues if "Duplicate" in issue.message] == ["error"]

    def test_a_push_of_a_function_before_both_is_a_warning(self, tmp_path, node):
        body = "    ld = LaunchDescription()\n    ld.add_action(GroupAction([push('r'), NODE, NODE]))\n    return ld\n"
        body += "\n\ndef push(name):\n    return PushRosNamespace(name)\n"
        assert self._found(tmp_path, body, node) == ["warning"]

    @pytest.mark.parametrize("nodes", [
        "NODE if pick('simulated') else NODE", "in_namespace('left', NODE), in_namespace('right', NODE)",
        "{'simulated': NODE, 'real': NODE}[pick('kind')]",
    ], ids=["one of two", "two namespaces", "an entry of a dict"])
    def test_nodes_that_may_differ_in_a_namespace_set_at_launch_get_no_warning(self, tmp_path, node, nodes):
        body = f"    return LaunchDescription([PushRosNamespace(LaunchConfiguration('ns')), {nodes}])\n"
        body += "\n\ndef in_namespace(name, node):\n    return GroupAction([PushRosNamespace(name), node])\n"
        assert self._found(tmp_path, body, node) == []

    @pytest.mark.parametrize("body, severity", [
        ("    return LaunchDescription([OpaqueFunction(function=setup)])\n\n\n"
         "TABLE = {'simulated': [NODE], 'real': [NODE]}\n\n\n"
         "def setup(context):\n    return TABLE[LaunchConfiguration('kind').perform(context)]\n", "warning"),
        ("    return LaunchDescription([OpaqueFunction(function=setup)])\n\n\n"
         "TABLE = {'simulated': [NODE, NODE], 'real': []}\n\n\n"
         "def setup(context):\n    return TABLE.get(LaunchConfiguration('kind').perform(context))\n", "error"),
        ("    settings = pick('settings')\n    group = GroupAction([NODE, NODE], launch_configurations=settings)\n"
         "    return LaunchDescription([group])\n", "error"),
    ], ids=["one entry of a dict of the module", "two nodes in one entry", "settings of one group"])
    def test_a_file_without_a_push(self, tmp_path, node, body, severity):
        source = _PLACES.replace("PUSH", "ComposableNodeContainer") + _ENTRY + body.replace("NODE", node)
        issues = validate_file(write_launch_file(tmp_path, "tables.launch.py", source))
        assert [issue.severity for issue in issues if "Duplicate" in issue.message] == [severity]

    def test_the_remark_names_the_condition_of_the_pushes(self, tmp_path, node):
        # Both have the name /x only when `use_namespace` is false.
        group = "GroupAction([PushRosNamespace('{}', condition=IfCondition(use_namespace)), NODE])"
        body = "    use_namespace = LaunchConfiguration('use_namespace')\n"
        body += f"    return LaunchDescription([{group.format('left')}, {group.format('right')}])\n"
        path = write_launch_file(tmp_path, "robots.launch.py", _HANDED + body.replace("NODE", node))
        (issue,) = [issue for issue in validate_file(path) if "Duplicate" in issue.message]
        assert issue.severity == "warning"
        assert issue.message.endswith("(only for some values of the conditions that decide the namespace)")
