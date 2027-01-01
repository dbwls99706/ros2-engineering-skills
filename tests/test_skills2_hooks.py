"""Tests for Skills 2.0 hook scripts — validates hook execution and output.

These tests ensure:
1. Hook scripts are executable and produce valid JSON output
2. Stop hook correctly validates ROS 2 artifacts
3. PreToolUse hook detects anti-patterns
4. Hooks return correct exit codes
"""

import json
import os
import subprocess
import sys

import pytest

from tests.timing import cpu_clock

SCRIPTS_DIR = os.path.join(os.path.dirname(__file__), '..', 'scripts')

sys.path.insert(0, SCRIPTS_DIR)
from skill_stop_hook import (
    find_generated_launch_files,
    validate_launch_file_syntax,
    validate_package_xml,
    find_package_xmls,
    find_yaml_files,
    validate_nav2_yaml,
    _distro_at_least,
    _git_touched_paths,
    _resolve_log_path,
)
from skill_validate_hook import (
    check_content,
    check_file,
    _check_dangerous_commands,
    ANTIPATTERN_CHECKS,
    CHECKABLE_EXTENSIONS,
    DANGEROUS_COMMAND_PATTERNS,
)


# Exit code the PreToolUse hook must use to actually refuse a tool call.
# Claude Code only treats 2 as blocking — it explicitly documents that
# exit 1 is a non-blocking error and that the action proceeds anyway. A
# guard returning 1 prints its refusal and then lets `rm -rf /` run, so
# this constant is the difference between a real gate and a log line.
# Manual CLI mode (--file/--command) keeps the conventional 1; see
# TestValidateHookManualCLI.
BLOCKING_EXIT = 2


class TestStopHookLaunchValidation:
    """Test the stop hook's launch file validation."""

    def test_valid_launch_file(self, tmp_path):
        launch = tmp_path / 'test.launch.py'
        launch.write_text(
            'from launch import LaunchDescription\n'
            'def generate_launch_description():\n'
            '    return LaunchDescription([])\n'
        )
        issues = validate_launch_file_syntax(str(launch))
        assert len(issues) == 0

    def test_missing_generate_function(self, tmp_path):
        launch = tmp_path / 'bad.launch.py'
        launch.write_text(
            'from launch import LaunchDescription\n'
            'def create_nodes():\n'
            '    return LaunchDescription([])\n'
        )
        issues = validate_launch_file_syntax(str(launch))
        assert len(issues) == 1
        assert issues[0]['severity'] == 'error'
        assert 'generate_launch_description' in issues[0]['message']

    def test_entry_point_may_be_imported(self, tmp_path):
        # A launch file that re-exports a shared entry point is valid; only
        # matching `def` would call this working file broken.
        launch = tmp_path / 'reexport.launch.py'
        launch.write_text(
            'from my_pkg.common import generate_launch_description\n'
        )
        assert validate_launch_file_syntax(str(launch)) == []

    def test_entry_point_may_be_an_alias(self, tmp_path):
        launch = tmp_path / 'alias.launch.py'
        launch.write_text(
            'from launch import LaunchDescription\n'
            'def _build():\n'
            '    return LaunchDescription([])\n'
            'generate_launch_description = _build\n'
        )
        assert validate_launch_file_syntax(str(launch)) == []

    def test_entry_point_may_be_an_import_alias(self, tmp_path):
        launch = tmp_path / 'importalias.launch.py'
        launch.write_text(
            'from my_pkg.common import build as generate_launch_description\n'
        )
        assert validate_launch_file_syntax(str(launch)) == []

    def test_entry_point_may_be_conditional(self, tmp_path):
        # `if`/`try` bodies still bind at module scope.
        launch = tmp_path / 'conditional.launch.py'
        launch.write_text(
            'import os\n'
            'if os.environ.get("SIM"):\n'
            '    def generate_launch_description():\n'
            '        return build()\n'
            'else:\n'
            '    def generate_launch_description():\n'
            '        return build()\n'
        )
        assert validate_launch_file_syntax(str(launch)) == []


class TestStopHookNameMatchedNonLaunchFiles:
    """`*_launch.py` is also an ordinary module suffix; only launch code counts.

    Three files in one robot project were flagged "Missing
    generate_launch_description" at every turn end for weeks: two pytest
    modules and a stub that impersonates the `ros2 launch` process. None of
    them is a launch file.
    """

    def _issues(self, tmp_path, relative, source):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(source, bytes):
            path.write_bytes(source)
        else:
            path.write_text(source)
        return validate_launch_file_syntax(str(path))

    def test_process_fake_named_launch_is_not_a_launch_file(self, tmp_path):
        assert self._issues(tmp_path, 'tests/fakes/fake_launch.py',
                            'import signal\nimport sys\n'
                            'def main():\n'
                            '    signal.signal(signal.SIGINT, lambda *a: sys.exit(0))\n'
                            "if __name__ == '__main__':\n"
                            '    main()\n') == []

    def test_pytest_module_named_launch_is_not_a_launch_file(self, tmp_path):
        assert self._issues(tmp_path, 'test/test_integrated_http_launch.py',
                            'import subprocess\n'
                            'def test_starts():\n'
                            "    assert subprocess.run(['true']).returncode == 0\n") == []

    def test_test_module_importing_launch_is_still_a_test(self, tmp_path):
        # A pytest module may drive `ros2 launch` through the launch API; the
        # import alone does not make it a launch description.
        for relative in ('test/test_bringup_launch.py', 'src/pkg/test_bringup_launch.py',
                         'tests/integration/http_launch.py'):
            assert self._issues(tmp_path, relative,
                                'import launch\nimport pytest\n'
                                'def test_up():\n    assert launch\n') == [], relative

    def test_test_module_with_an_entry_point_is_validated(self, tmp_path):
        issues = self._issues(tmp_path, 'test/test_bringup_launch.py',
                              'from launch import LaunchDescription\n'
                              'async def generate_launch_description():\n'
                              '    return LaunchDescription([])\n')
        assert len(issues) == 1 and 'coroutine' in issues[0]['message']

    def test_launch_testing_module_is_not_a_launch_description(self, tmp_path):
        assert self._issues(tmp_path, 'test/test_talker.launch.py',
                            'import launch\n'
                            'import launch_testing.actions\n'
                            'def generate_test_description():\n'
                            '    return launch.LaunchDescription(\n'
                            '        [launch_testing.actions.ReadyToTest()])\n') == []

    def test_underscore_launch_file_importing_launch_still_fails(self, tmp_path):
        issues = self._issues(tmp_path, 'launch/robot_launch.py',
                              'from launch import LaunchDescription\n'
                              'def generate_description():\n'
                              '    return LaunchDescription([])\n')
        assert len(issues) == 1
        assert issues[0]['severity'] == 'error'
        assert 'Missing' in issues[0]['message']

    def test_import_inside_a_function_counts(self, tmp_path):
        issues = self._issues(tmp_path, 'launch/robot_launch.py',
                              'def build():\n'
                              '    from launch_ros.actions import Node\n'
                              '    return Node(package="p", executable="e")\n')
        assert len(issues) == 1 and 'Missing' in issues[0]['message']

    def test_entry_point_without_launch_import_is_validated(self, tmp_path):
        # Launch objects may come from a shared helper module.
        assert self._issues(tmp_path, 'launch/robot_launch.py',
                            'from my_pkg.common import make_description\n'
                            'def generate_launch_description():\n'
                            '    return make_description()\n') == []

    def test_dot_launch_file_without_imports_still_fails(self, tmp_path):
        issues = self._issues(tmp_path, 'launch/robot.launch.py',
                              'def generate_description():\n    return None\n')
        assert len(issues) == 1
        assert 'Missing' in issues[0]['message']

    def test_syntax_error_in_a_launch_file_is_still_reported(self, tmp_path):
        # The parser rejects the file before imports can be inspected, so the
        # text decides: launch code with a syntax error is the finding that
        # matters most.
        for relative in ('launch/robot.launch.py', 'launch/robot_launch.py'):
            issues = self._issues(tmp_path, relative,
                                  'from launch import LaunchDescription\n'
                                  'def generate_launch_description(:\n')
            assert len(issues) == 1 and 'Syntax error' in issues[0]['message'], relative
        assert self._issues(tmp_path, 'tests/fake_launch.py',
                            'import signal\ndef main(:\n') == []

    def test_undecodable_launch_file_is_a_finding(self, tmp_path):
        issues = self._issues(tmp_path, 'launch/robot.launch.py',
                              '# 로봇\nfrom launch import LaunchDescription\n'.encode('cp949'))
        assert len(issues) == 1 and 'encoding' in issues[0]['message']
        for header in ('# -*- coding: cp949 -*-\n# 로봇\n', '# 로봇\n# -*- coding: cp949 -*-\n'):
            assert self._issues(tmp_path, 'launch/legacy.launch.py',
                                (header + 'def generate_launch_description():\n'
                                          '    return build()\n').encode('cp949')) == []

    def test_a_launch_file_too_deep_for_the_check_is_skipped(self, tmp_path):
        source = ('def generate_launch_description():\n    return build()\nif a == 0:\n    x = 0\n'
                  + ''.join(f'elif a == {n}:\n    x = {n}\n' for n in range(1, 1500)))
        issue, = self._issues(tmp_path, 'launch/robot.launch.py', source)
        assert issue['severity'] == 'skipped' and 'nested too deeply' in issue['message']

    def test_plain_import_of_a_launch_package_counts(self, tmp_path):
        issues = self._issues(tmp_path, 'launch/robot_launch.py',
                              'import launch_ros.actions\n'
                              'def build():\n    return launch_ros.actions.Node(package="p")\n')
        assert len(issues) == 1 and 'Missing' in issues[0]['message']

    def test_helper_module_outside_tests_without_launch_code_is_skipped(self, tmp_path):
        assert self._issues(tmp_path, 'scripts/helper_launch.py',
                            'import os\n\ndef main():\n    return os.getcwd()\n') == []

    def test_undecodable_bytes_after_the_header_are_a_finding(self, tmp_path):
        # tokenize only inspects the first two lines for the coding cookie, so
        # bad bytes further down surface as UnicodeDecodeError, not SyntaxError.
        for relative, expected in (('launch/a.launch.py', 1), ('launch/a_launch.py', 1),
                                   ('scripts/fake_launch.py', 0)):
            tail = 'from launch import LaunchDescription\n' if expected else 'x = 1\n'
            body = 'import os\nimport sys\n' + tail
            issues = self._issues(tmp_path, relative, body.encode('utf-8') + '# 로봇\n'.encode('cp949'))
            assert len(issues) == expected, relative
            assert not issues or 'encoding' in issues[0]['message']

    def test_empty_string_loop_never_runs(self, tmp_path):
        issues = self._issues(tmp_path, 'launch/s.launch.py',
                              "for ch in '':\n    def generate_launch_description():\n"
                              "        return build()\n")
        assert [i['severity'] for i in issues] == ['error']

    def test_loop_bodies_are_not_certain_bindings(self, tmp_path):
        # `for _ in []` provably never binds: error. Other loops may run zero
        # times and `else` is skipped after `break`: only some paths bind.
        issues = self._issues(tmp_path, 'launch/a.launch.py',
                              'for _ in []:\n'
                              '    def generate_launch_description():\n'
                              '        return build()\n')
        assert [i['severity'] for i in issues] == ['error'] and 'Missing' in issues[0]['message']
        for source in ('for i in range(1):\n    break\nelse:\n'
                       '    def generate_launch_description():\n        return build()\n',
                       'for i in range(1):\n    def generate_launch_description():\n'
                       '        return build()\n',
                       'while flag:\n    def generate_launch_description():\n'
                       '        return build()\n'):
            issues = self._issues(tmp_path, 'launch/b.launch.py', source)
            assert [i['severity'] for i in issues] == ['warning'], source
            assert 'some execution paths' in issues[0]['message']
        assert self._issues(tmp_path, 'launch/c.launch.py',
                            'for _ in []:\n    pass\nelse:\n'
                            '    def generate_launch_description():\n        return build()\n') == []


class TestStopHookLaunchEntryPointRejections:
    """The loader imports the module and calls the top-level attribute.

    Anything that is not a module-scope, synchronous, callable binding
    fails at launch time, so accepting it here would be a silent pass on a
    broken file — a strictly worse failure than the false positive that
    only matching `def` used to produce.
    """

    def _issues(self, tmp_path, name, source):
        launch = tmp_path / name
        launch.write_text(source)
        return validate_launch_file_syntax(str(launch))

    def test_nested_function_is_not_module_scope(self, tmp_path):
        issues = self._issues(tmp_path, 'nested.launch.py',
                              'def helper():\n'
                              '    def generate_launch_description():\n'
                              '        pass\n')
        assert len(issues) == 1
        assert 'Missing' in issues[0]['message']

    def test_method_on_a_class_is_not_module_scope(self, tmp_path):
        issues = self._issues(tmp_path, 'method.launch.py',
                              'class Builder:\n'
                              '    def generate_launch_description(self):\n'
                              '        pass\n')
        assert len(issues) == 1

    def test_async_def_is_reported_specifically(self, tmp_path):
        issues = self._issues(tmp_path, 'async.launch.py',
                              'async def generate_launch_description():\n'
                              '    return build()\n')
        assert len(issues) == 1
        assert 'coroutine' in issues[0]['message']

    def test_bare_annotation_binds_nothing(self, tmp_path):
        issues = self._issues(tmp_path, 'annotation.launch.py',
                              'generate_launch_description: object\n')
        assert len(issues) == 1

    def test_assigned_none_is_not_callable(self, tmp_path):
        issues = self._issues(tmp_path, 'none.launch.py',
                              'generate_launch_description = None\n')
        assert len(issues) == 1

    def test_assigned_literal_is_not_callable(self, tmp_path):
        issues = self._issues(tmp_path, 'literal.launch.py',
                              'generate_launch_description = "nope"\n')
        assert len(issues) == 1

    def test_plain_import_alias_binds_a_module(self, tmp_path):
        issues = self._issues(tmp_path, 'modalias.launch.py',
                              'import my_pkg as generate_launch_description\n')
        assert len(issues) == 1

    # The loader reads the attribute after the module has finished running,
    # so what matters is the final binding. A check that returned as soon as
    # it saw one valid definition accepted every case below.

    def test_valid_function_rebound_to_none_is_rejected(self, tmp_path):
        issues = self._issues(tmp_path, 'rebound.launch.py',
                              'from launch import LaunchDescription\n'
                              'def generate_launch_description():\n'
                              '    return LaunchDescription([])\n'
                              '\n'
                              'generate_launch_description = None\n')
        assert len(issues) == 1
        assert issues[0]['severity'] == 'error'
        assert 'callable' in issues[0]['message']

    def test_valid_function_rebound_to_literal_is_rejected(self, tmp_path):
        issues = self._issues(tmp_path, 'reboundstr.launch.py',
                              'def generate_launch_description():\n'
                              '    return build()\n'
                              'generate_launch_description = "later"\n')
        assert len(issues) == 1
        assert issues[0]['severity'] == 'error'

    def test_alias_to_local_async_function_is_rejected(self, tmp_path):
        # The alias is only as good as its target.
        issues = self._issues(tmp_path, 'asyncalias.launch.py',
                              'async def _build():\n'
                              '    return build()\n'
                              'generate_launch_description = _build\n')
        assert len(issues) == 1
        assert 'coroutine' in issues[0]['message']

    def test_definition_inside_false_branch_is_rejected(self, tmp_path):
        issues = self._issues(tmp_path, 'deadbranch.launch.py',
                              'if False:\n'
                              '    def generate_launch_description():\n'
                              '        return build()\n')
        assert len(issues) == 1
        assert 'Missing' in issues[0]['message']

    def test_deleted_entry_point_is_rejected(self, tmp_path):
        issues = self._issues(tmp_path, 'deleted.launch.py',
                              'def generate_launch_description():\n'
                              '    return build()\n'
                              'del generate_launch_description\n')
        assert len(issues) == 1
        assert 'Missing' in issues[0]['message']

    def test_alias_through_a_variable_resolves(self, tmp_path):
        # Tracking only the entry point's own name missed this: `value` had
        # no recorded state, so the alias was assumed callable.
        issues = self._issues(tmp_path, 'indirect.launch.py',
                              'value = None\n'
                              'generate_launch_description = value\n')
        assert len(issues) == 1
        assert issues[0]['severity'] == 'error'
        assert 'callable' in issues[0]['message']

    def test_chained_async_alias_resolves(self, tmp_path):
        issues = self._issues(tmp_path, 'chained.launch.py',
                              'async def _build():\n'
                              '    return build()\n'
                              'mid = _build\n'
                              'generate_launch_description = mid\n')
        assert len(issues) == 1
        assert 'coroutine' in issues[0]['message']

    def test_helper_differing_across_branches_is_not_definite(self, tmp_path):
        # The helper is async on one path and sync on the other, so the
        # alias cannot be called definitely correct.
        issues = self._issues(tmp_path, 'helperbranch.launch.py',
                              'import os\n'
                              'if os.environ.get("SIM"):\n'
                              '    async def _build():\n'
                              '        return build()\n'
                              'else:\n'
                              '    def _build():\n'
                              '        return build()\n'
                              'generate_launch_description = _build\n')
        assert len(issues) == 1
        assert issues[0]['severity'] == 'warning'

    def test_chained_sync_alias_still_passes(self, tmp_path):
        assert self._issues(tmp_path, 'chainok.launch.py',
                            'def _build():\n'
                            '    return build()\n'
                            'mid = _build\n'
                            'generate_launch_description = mid\n') == []

    def test_try_except_import_fallback_passes(self, tmp_path):
        # Both paths bind it, so the outcome is definite.
        assert self._issues(tmp_path, 'fallback.launch.py',
                            'try:\n'
                            '    from a import generate_launch_description\n'
                            'except ImportError:\n'
                            '    from b import generate_launch_description\n'
                            ) == []

    def test_conditionally_bound_entry_point_is_a_warning(self, tmp_path):
        """Bound on one path only — not provably broken, not provably fine.

        Erroring here would fail a launch file whose guard is always true
        in practice; staying silent would hide a real half-defined entry
        point. A warning says what is known without failing the hook.
        """
        issues = self._issues(tmp_path, 'maybe.launch.py',
                              'import os\n'
                              'if os.environ.get("SIM"):\n'
                              '    def generate_launch_description():\n'
                              '        return build()\n')
        assert len(issues) == 1
        assert issues[0]['severity'] == 'warning'
        assert 'some execution paths' in issues[0]['message']

    def test_syntax_error(self, tmp_path):
        launch = tmp_path / 'syntax.launch.py'
        launch.write_text('def broken(\n')
        issues = validate_launch_file_syntax(str(launch))
        assert len(issues) == 1
        assert issues[0]['severity'] == 'error'
        assert 'yntax' in issues[0]['message']

    def test_nonexistent_file(self):
        issues = validate_launch_file_syntax('/nonexistent/file.launch.py')
        assert len(issues) == 0  # File read errors are silently skipped

    def test_find_launch_files(self, tmp_path):
        launch_dir = tmp_path / 'pkg' / 'launch'
        launch_dir.mkdir(parents=True)
        (launch_dir / 'a.launch.py').write_text('# launch')
        (launch_dir / 'b.launch.py').write_text('# launch')
        # *_launch.py is the other official naming convention
        (launch_dir / 'c_launch.py').write_text('# launch')
        (tmp_path / 'helpers.py').write_text('# not a launch')
        files = find_generated_launch_files(str(tmp_path))
        assert len(files) == 3

    def test_find_launch_files_skips_hidden(self, tmp_path):
        hidden = tmp_path / '.hidden' / 'launch'
        hidden.mkdir(parents=True)
        (hidden / 'skip.launch.py').write_text('# skip')
        files = find_generated_launch_files(str(tmp_path))
        assert len(files) == 0

    def test_find_launch_files_skips_build(self, tmp_path):
        build = tmp_path / 'build' / 'pkg' / 'launch'
        build.mkdir(parents=True)
        (build / 'skip.launch.py').write_text('# skip')
        files = find_generated_launch_files(str(tmp_path))
        assert len(files) == 0


class TestStopHookPackageXmlValidation:
    """Test the stop hook's package.xml validation."""

    def test_valid_package_xml(self, tmp_path):
        pkg_xml = tmp_path / 'package.xml'
        pkg_xml.write_text(
            '<?xml version="1.0"?>\n'
            '<package format="3">\n'
            '  <name>test_pkg</name>\n'
            '  <version>0.1.0</version>\n'
            '  <description>Test</description>\n'
            '  <maintainer email="a@b.c">Test</maintainer>\n'
            '  <license>Apache-2.0</license>\n'
            '</package>\n'
        )
        issues = validate_package_xml(str(pkg_xml))
        assert len(issues) == 0

    def test_old_format_warns(self, tmp_path):
        pkg_xml = tmp_path / 'package.xml'
        pkg_xml.write_text(
            '<?xml version="1.0"?>\n'
            '<package format="2">\n'
            '  <name>test_pkg</name>\n'
            '  <license>Apache-2.0</license>\n'
            '</package>\n'
        )
        issues = validate_package_xml(str(pkg_xml))
        warnings = [i for i in issues if i['severity'] == 'warning']
        assert any('format' in i['message'] for i in warnings)

    def test_missing_name_errors(self, tmp_path):
        pkg_xml = tmp_path / 'package.xml'
        pkg_xml.write_text(
            '<?xml version="1.0"?>\n'
            '<package format="3">\n'
            '  <license>Apache-2.0</license>\n'
            '</package>\n'
        )
        issues = validate_package_xml(str(pkg_xml))
        errors = [i for i in issues if i['severity'] == 'error']
        assert any('name' in i['message'] for i in errors)

    def test_missing_license_warns(self, tmp_path):
        pkg_xml = tmp_path / 'package.xml'
        pkg_xml.write_text(
            '<?xml version="1.0"?>\n'
            '<package format="3">\n'
            '  <name>test_pkg</name>\n'
            '</package>\n'
        )
        issues = validate_package_xml(str(pkg_xml))
        warnings = [i for i in issues if i['severity'] == 'warning']
        assert any('license' in i['message'] for i in warnings)

    def test_invalid_xml_errors(self, tmp_path):
        pkg_xml = tmp_path / 'package.xml'
        pkg_xml.write_text('not xml at all')
        issues = validate_package_xml(str(pkg_xml))
        assert any(i['severity'] == 'error' for i in issues)

    def test_find_package_xmls(self, tmp_path):
        (tmp_path / 'pkg_a').mkdir()
        (tmp_path / 'pkg_a' / 'package.xml').write_text('<package/>')
        (tmp_path / 'pkg_b').mkdir()
        (tmp_path / 'pkg_b' / 'package.xml').write_text('<package/>')
        files = find_package_xmls(str(tmp_path))
        assert len(files) == 2

    def test_find_package_xmls_skips_build(self, tmp_path):
        build = tmp_path / 'build' / 'pkg'
        build.mkdir(parents=True)
        (build / 'package.xml').write_text('<package/>')
        files = find_package_xmls(str(tmp_path))
        assert len(files) == 0


class TestStopHookCLI:
    """Test the stop hook as a CLI command."""

    def test_clean_workspace_passes(self, tmp_path):
        result = subprocess.run(
            [sys.executable,
             os.path.join(SCRIPTS_DIR, 'skill_stop_hook.py')],
            capture_output=True, text=True,
            env={**os.environ, 'SKILL_WORKSPACE': str(tmp_path)},
        )
        assert result.returncode == 0
        data = json.loads(result.stdout)
        assert data['status'] == 'pass'
        assert data['issues_count'] == 0

    def test_workspace_with_valid_artifacts(self, tmp_path):
        (tmp_path / 'launch').mkdir()
        (tmp_path / 'launch' / 'test.launch.py').write_text(
            'from launch import LaunchDescription\n'
            'def generate_launch_description():\n'
            '    return LaunchDescription([])\n'
        )
        (tmp_path / 'package.xml').write_text(
            '<?xml version="1.0"?>\n'
            '<package format="3">\n'
            '  <name>test</name>\n'
            '  <license>Apache-2.0</license>\n'
            '</package>\n'
        )
        result = subprocess.run(
            [sys.executable,
             os.path.join(SCRIPTS_DIR, 'skill_stop_hook.py')],
            capture_output=True, text=True,
            env={**os.environ, 'SKILL_WORKSPACE': str(tmp_path)},
        )
        assert result.returncode == 0
        data = json.loads(result.stdout)
        assert data['status'] == 'pass'

    def test_workspace_with_errors_fails(self, tmp_path):
        (tmp_path / 'launch').mkdir()
        (tmp_path / 'launch' / 'bad.launch.py').write_text(
            'from launch import LaunchDescription\n'
            'def wrong_name():\n'
            '    return LaunchDescription([])\n'
        )
        (tmp_path / 'package.xml').write_text(
            '<?xml version="1.0"?>\n'
            '<package format="3">\n'
            '  <license>Apache-2.0</license>\n'
            '</package>\n'
        )
        result = subprocess.run(
            [sys.executable,
             os.path.join(SCRIPTS_DIR, 'skill_stop_hook.py')],
            capture_output=True, text=True,
            env={**os.environ, 'SKILL_WORKSPACE': str(tmp_path)},
        )
        assert result.returncode == 1
        data = json.loads(result.stdout)
        assert data['status'] == 'fail'
        assert data['issues_count'] >= 1

    def _git(self, cwd, *args):
        return subprocess.run(
            ['git', '-C', str(cwd), *args],
            capture_output=True, text=True, check=True,
            env={**os.environ,
                 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t',
                 'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t'},
        )

    def test_committed_broken_file_does_not_block_stop(self, tmp_path):
        # A pre-existing broken launch file, committed and untouched by the
        # session, must not fail the Stop hook forever.
        (tmp_path / 'launch').mkdir()
        (tmp_path / 'launch' / 'bad.launch.py').write_text(
            'def wrong_name():\n    pass\n')
        self._git(tmp_path, 'init', '-q')
        self._git(tmp_path, 'add', '-A')
        self._git(tmp_path, 'commit', '-qm', 'x')
        result = subprocess.run(
            [sys.executable,
             os.path.join(SCRIPTS_DIR, 'skill_stop_hook.py')],
            capture_output=True, text=True,
            env={**os.environ, 'SKILL_WORKSPACE': str(tmp_path)},
        )
        assert result.returncode == 0
        data = json.loads(result.stdout)
        assert data['status'] == 'pass'

    def test_failure_reason_reaches_stderr(self, tmp_path):
        """Exit 1 is non-blocking, and Claude Code shows stderr for it.

        The stdout JSON is the machine-readable report, but it is not what
        the user is shown on a non-blocking hook failure — without a stderr
        copy the session ends with a bare "hook error" and no clue which
        file is broken.
        """
        (tmp_path / 'broken.launch.py').write_text(
            'def not_the_entry_point():\n    pass\n')
        result = subprocess.run(
            [sys.executable,
             os.path.join(SCRIPTS_DIR, 'skill_stop_hook.py')],
            capture_output=True, text=True, stdin=subprocess.DEVNULL,
            env={**os.environ, 'SKILL_WORKSPACE': str(tmp_path)})
        assert result.returncode == 1
        assert json.loads(result.stdout)['status'] == 'fail'
        assert 'broken.launch.py' in result.stderr
        assert 'generate_launch_description' in result.stderr

    def test_git_touched_paths_non_repo_returns_none(self, tmp_path):
        assert _git_touched_paths(str(tmp_path)) is None

    def test_git_touched_paths_lists_modified_and_untracked(self, tmp_path):
        (tmp_path / 'tracked.txt').write_text('v1')
        self._git(tmp_path, 'init', '-q')
        self._git(tmp_path, 'add', '-A')
        self._git(tmp_path, 'commit', '-qm', 'x')
        (tmp_path / 'tracked.txt').write_text('v2')
        (tmp_path / 'new file.txt').write_text('n')  # quoted in porcelain
        touched = _git_touched_paths(str(tmp_path))
        assert touched is not None
        assert os.path.realpath(str(tmp_path / 'tracked.txt')) in touched
        assert os.path.realpath(str(tmp_path / 'new file.txt')) in touched

    def test_git_touched_paths_handles_escaped_non_ascii(self, tmp_path):
        """Non-ASCII paths must survive the porcelain round-trip.

        With core.quotePath at its default, `git status --porcelain`
        renders `café.txt` as `"caf\\303\\251.txt"`. Stripping the quotes
        without undoing the octal escapes yields a path that exists
        nowhere, so the file drops out of the touched set and is never
        validated — a silent gap, since the hook then just reports fewer
        files. Passing `-z` sidesteps the quoting entirely.
        """
        self._git(tmp_path, 'init', '-q')
        (tmp_path / 'café.txt').write_text('n', encoding='utf-8')
        (tmp_path / 'naïve node.launch.py').write_text('x', encoding='utf-8')
        touched = _git_touched_paths(str(tmp_path))
        assert touched is not None
        assert os.path.realpath(str(tmp_path / 'café.txt')) in touched
        assert os.path.realpath(
            str(tmp_path / 'naïve node.launch.py')) in touched

    def test_untracked_broken_file_still_fails(self, tmp_path):
        # In a git workspace, a broken file the session just created
        # (untracked) is still validated and fails the hook.
        self._git(tmp_path, 'init', '-q')
        (tmp_path / 'launch').mkdir()
        (tmp_path / 'launch' / 'new.launch.py').write_text(
            'def wrong_name():\n    pass\n')
        result = subprocess.run(
            [sys.executable,
             os.path.join(SCRIPTS_DIR, 'skill_stop_hook.py')],
            capture_output=True, text=True,
            env={**os.environ, 'SKILL_WORKSPACE': str(tmp_path)},
        )
        assert result.returncode == 1
        data = json.loads(result.stdout)
        assert data['status'] == 'fail'

    def test_output_is_valid_json(self, tmp_path):
        result = subprocess.run(
            [sys.executable,
             os.path.join(SCRIPTS_DIR, 'skill_stop_hook.py')],
            capture_output=True, text=True,
            env={**os.environ, 'SKILL_WORKSPACE': str(tmp_path)},
        )
        data = json.loads(result.stdout)
        assert 'hook' in data
        assert 'version' in data
        assert 'issues_count' in data
        assert 'issues' in data
        assert 'status' in data


class TestValidateHookAntiPatterns:
    """Test the PreToolUse hook's anti-pattern detection."""

    def test_detects_time_sleep(self):
        issues = check_content('time.sleep(5)', 'test.py')
        assert len(issues) >= 1
        assert any('sleep' in i['message'] for i in issues)

    def test_detects_spin_until_future_complete(self):
        issues = check_content(
            'rclpy.spin_until_future_complete(node, future)', 'test.py')
        assert len(issues) >= 1
        assert any('spin_until_future_complete' in i['message'] for i in issues)

    def test_detects_global_variables(self):
        issues = check_content('global node_state', 'test.py')
        assert len(issues) >= 1
        assert any('Global' in i['message'] for i in issues)

    def test_detects_ros_localhost_only(self, monkeypatch):
        monkeypatch.delenv('ROS_DISTRO', raising=False)  # unknown distro keeps warning
        issues = check_content(
            'os.environ["ROS_LOCALHOST_ONLY"] = "1"', 'test.py')
        assert len(issues) >= 1
        assert any('ROS_LOCALHOST_ONLY' in i['message'] for i in issues)
        assert any('since Iron' in i['message'] for i in issues)

    @pytest.mark.parametrize('distro,expected', [
        ('foxy', 0), ('galactic', 0), ('humble', 0), ('Humble', 0),
        ('iron', 1), ('jazzy', 1), ('rolling', 1), ('', 1), (None, 1)])
    def test_ros_localhost_only_advice_follows_the_distro(self, monkeypatch, distro, expected):
        # ROS_AUTOMATIC_DISCOVERY_RANGE does not exist before Iron, so on Foxy
        # or Humble ROS_LOCALHOST_ONLY is the correct variable and the advice
        # would open discovery to the network. One robot project saw this
        # warning 27 times on Foxy.
        if distro is None:
            monkeypatch.delenv('ROS_DISTRO', raising=False)
        else:
            monkeypatch.setenv('ROS_DISTRO', distro)
        issues = check_content('export ROS_LOCALHOST_ONLY=1\nnode = 1\n', 'bringup.py')
        assert len([i for i in issues if 'ROS_LOCALHOST_ONLY' in i['message']]) == expected
        # Other checks are unaffected by the distro gate.
        assert len(check_content('time.sleep(1)', 'node.py')) == 1

    def test_detects_deprecated_node_executable(self):
        # Deprecated launch_ros kwarg - check only fires on .launch.py files
        # (false-positive guard added 2026-05; see ANTIPATTERN_CHECKS).
        issues = check_content(
            'Node(node_executable="my_node")', 'bringup.launch.py')
        assert len(issues) >= 1
        assert any('deprecated' in i['message'] for i in issues)

    def test_detects_deprecated_node_name(self):
        issues = check_content(
            'Node(node_name="my_node")', 'bringup.launch.py')
        assert len(issues) >= 1
        assert any('deprecated' in i['message'] for i in issues)

    def test_detects_deprecated_node_namespace(self):
        issues = check_content(
            'Node(node_namespace="/ns")', 'bringup.launch.py')
        assert len(issues) >= 1
        assert any('deprecated' in i['message'] for i in issues)

    def test_deprecated_kwargs_not_flagged_in_non_launch_file(self):
        """Regression: anti-pattern checks for launch-only kwargs must NOT
        fire on regular Python files. A dataclass or test fixture happening
        to use a `node_name=` parameter is not a deprecated launch_ros API."""
        for kwarg in ('node_name', 'node_executable', 'node_namespace'):
            src = (f'class Robot:\n'
                   f'    {kwarg} = "default_robot_name"\n')
            issues = check_content(src, 'robot.py')
            assert all('deprecated' not in i['message'] for i in issues), (
                f'{kwarg} should not be flagged in non-.launch.py files; '
                f'got: {issues}'
            )

    def test_global_false_positive_avoided_in_string_literal(self):
        """Regression: 'global' inside a string literal must NOT be flagged
        as a global statement. Only the `global X` Python statement counts."""
        src = 'config = {"global": True, "scope": "process"}\n'
        issues = check_content(src, 'cfg.py')
        assert all('Global variables' not in i['message'] for i in issues), (
            f'string-literal global must not be flagged; got: {issues}'
        )

    def test_global_statement_still_detected_at_line_start(self):
        """The legitimate Python `global` statement should still be caught."""
        src = ('def f():\n'
               '    global state\n'
               '    state = 1\n')
        issues = check_content(src, 'cfg.py')
        assert any('Global variables' in i['message'] for i in issues), (
            f'real global statement must still be flagged; got: {issues}'
        )

    def test_global_identifier_not_at_line_start_not_flagged(self):
        """An identifier containing 'global' (e.g. `global_var`) is not a
        `global` statement and must not trigger the warning."""
        src = ('global_var = 1\n'
               'my_global = "hi"\n'
               'x = global_settings.get("x")\n')
        issues = check_content(src, 'mod.py')
        assert all('Global variables' not in i['message'] for i in issues), (
            f'identifier with "global" prefix must not be flagged; '
            f'got: {issues}'
        )

    def test_clean_code_no_issues(self):
        clean_code = (
            'import rclpy\n'
            'class MyNode(Node):\n'
            '    def __init__(self):\n'
            '        super().__init__("my_node")\n'
        )
        issues = check_content(clean_code, 'test.py')
        assert len(issues) == 0

    def test_docstring_with_antipattern_is_flagged(self):
        # Documented limitation: the comment-skipping heuristic only handles
        # `#` and `//` single-line comments, not Python triple-quoted strings.
        # A docstring that mentions `time.sleep()` is expected to trigger a
        # warning. This test pins that behavior so the docstring in
        # skill_validate_hook.py stays accurate.
        code = (
            'def f():\n'
            '    """Avoid time.sleep(5) in ROS 2 nodes."""\n'
            '    return 1\n'
        )
        issues = check_content(code, 'test.py')
        assert any('time.sleep' in i['message'] for i in issues)

    def test_floor_division_not_treated_as_comment_in_python(self):
        # `//` is floor division in Python, not a comment; a match after it
        # on the same line must still be reported.
        code = 'n = total // 2; time.sleep(1)\n'
        issues = check_content(code, 'test.py')
        assert any('time.sleep' in i['message'] for i in issues)

    def test_double_slash_comment_skipped_in_cpp(self):
        code = 'int x = 1; // calls time.sleep(1) in the python port\n'
        issues = check_content(code, 'test.cpp')
        assert len(issues) == 0

    def test_hash_comment_skipped_in_python(self):
        code = 'x = 1  # time.sleep(1) would be wrong here\n'
        issues = check_content(code, 'test.py')
        assert len(issues) == 0

    def test_deprecated_kwargs_flagged_in_underscore_launch_file(self):
        code = "Node(node_name='talker')\n"
        issues = check_content(code, 'robot_launch.py')
        assert any('node_name' in i['message'] for i in issues)
        # A module-level assignment is not a launch_ros keyword.
        assert check_content("node_name='talker'\n", 'robot_launch.py') == []

    def test_check_file_returns_empty_for_non_checkable(self, tmp_path):
        f = tmp_path / 'test.yaml'
        f.write_text('key: value')
        issues = check_file(str(f))
        assert len(issues) == 0

    def test_check_file_checks_python(self, tmp_path):
        f = tmp_path / 'test.py'
        f.write_text('time.sleep(1)')
        issues = check_file(str(f))
        assert len(issues) >= 1

    def test_check_file_checks_cpp(self, tmp_path):
        f = tmp_path / 'test.cpp'
        f.write_text('// clean C++ code\n')
        issues = check_file(str(f))
        assert len(issues) == 0

    def test_check_file_nonexistent(self):
        issues = check_file('/nonexistent/file.py')
        assert len(issues) == 0

    def test_antipattern_checks_non_empty(self):
        assert len(ANTIPATTERN_CHECKS) >= 5

    def test_checkable_extensions(self):
        assert '.py' in CHECKABLE_EXTENSIONS
        assert '.cpp' in CHECKABLE_EXTENSIONS
        assert '.hpp' in CHECKABLE_EXTENSIONS


class TestDangerousCommandDetection:
    """Test dangerous command detection in the PreToolUse hook."""

    def test_rm_rf_root(self):
        issues = _check_dangerous_commands('rm -rf /')
        assert len(issues) >= 1
        assert any('root' in i['message'].lower() for i in issues)

    def test_rm_rf_root_star(self):
        issues = _check_dangerous_commands('rm -rf /*')
        assert len(issues) >= 1

    def test_rm_rf_opt_ros(self):
        issues = _check_dangerous_commands('rm -rf /opt/ros')
        assert len(issues) >= 1
        assert any('ROS' in i['message'] for i in issues)

    def test_rm_rf_system_dirs(self):
        for d in ['/usr', '/bin', '/etc', '/var', '/boot', '/lib']:
            issues = _check_dangerous_commands(f'rm -rf {d}')
            assert len(issues) >= 1, f"Should detect rm -rf {d}"

    def test_rm_rf_home(self):
        issues = _check_dangerous_commands('rm -rf ~')
        assert len(issues) >= 1

    def test_mkfs_detected(self):
        issues = _check_dangerous_commands('mkfs.ext4 /dev/sda1')
        assert len(issues) >= 1
        assert any('mkfs' in i['message'] for i in issues)

    def test_dd_to_disk(self):
        issues = _check_dangerous_commands('dd if=/dev/zero of=/dev/sda')
        assert len(issues) >= 1
        assert any('dd' in i['message'].lower() for i in issues)

    def test_chmod_777_root(self):
        issues = _check_dangerous_commands('chmod -R 777 /')
        assert len(issues) >= 1
        assert any('chmod' in i['message'] for i in issues)

    def test_rm_rf_system_dir_with_trailing_slash_or_star(self):
        for cmd in ['rm -rf /usr/', 'rm -rf /var/*']:
            issues = _check_dangerous_commands(cmd)
            assert len(issues) >= 1, f"Should detect {cmd}"

    def test_rm_rf_in_compound_command(self):
        for cmd in ['rm -rf /; echo done', 'rm -rf / && true',
                    'rm -rf ~ && echo gone', 'rm -rf /etc; ls']:
            issues = _check_dangerous_commands(cmd)
            assert len(issues) >= 1, f"Should detect {cmd}"

    def test_subpaths_of_system_dirs_allowed(self):
        # Deleting under a system root is routine (e.g. Docker apt cleanup);
        # only removal of the root itself should be blocked.
        for cmd in ['rm -rf /var/lib/apt/lists/*',
                    'rm -rf /var/tmp/build_cache',
                    'rm -rf /usr/local/share/mystuff']:
            issues = _check_dangerous_commands(cmd)
            assert len(issues) == 0, f"Safe command flagged: {cmd}"

    def test_chmod_777_non_root_path_allowed(self):
        issues = _check_dangerous_commands('chmod -R 777 /home/user/my_ws')
        assert len(issues) == 0

    def test_chmod_777_root_in_compound_command(self):
        issues = _check_dangerous_commands('chmod -R 777 / && echo done')
        assert len(issues) >= 1

    def test_safe_commands_pass(self):
        safe_commands = [
            'colcon build',
            'ros2 run demo_nodes_cpp talker',
            'rm -rf build/ install/ log/',
            'cat /etc/os-release',
        ]
        for cmd in safe_commands:
            issues = _check_dangerous_commands(cmd)
            assert len(issues) == 0, f"Safe command flagged: {cmd}"

    def test_dangerous_patterns_non_empty(self):
        assert len(DANGEROUS_COMMAND_PATTERNS) >= 5

    def test_all_dangerous_patterns_compile_and_declare_a_position(self):
        # The command-position prefix is prepended to a pattern string, so an
        # inline (?i) would raise "global flags not at the start"; flags live
        # in the `flags` field instead.
        import re
        positions = {check['position'] for check in DANGEROUS_COMMAND_PATTERNS}
        assert positions == {'command', 'anywhere'}
        for check in DANGEROUS_COMMAND_PATTERNS:
            assert '(?i)' not in check['pattern'], check['message']
            re.compile(check['pattern'], check.get('flags', 0))

    def test_mentioning_a_dangerous_command_is_not_running_it(self):
        # Exit 2 refuses the tool call outright, so these read-only commands
        # were blocked although nothing destructive would run.
        for cmd in ['grep -rn mkfs tests/*.py',
                    'man mkfs.ext4 | head',
                    'which mkfs.vfat',
                    "git commit -m 'docs: never run mkfs on the robot SD card'",
                    "printf '%s\\n' 'never run rm -rf / on the robot' >> NOTES.md",
                    "cat > SAFETY.md <<'EOF'\nDo not run rm -rf / or "
                    "dd if=x of=/dev/sda here.\nEOF",
                    'python3 -c "print(\'Format-Volume is Windows only\')"',
                    'Get-Help Clear-Disk -Full',
                    'apt list --installed | grep -i chmod']:
            assert _check_dangerous_commands(cmd) == [], cmd

    def test_dangerous_command_behind_wrappers_or_quotes_is_blocked(self):
        for cmd in ['sudo mkfs.ext4 /dev/sdb1',
                    'sudo -u root mkfs.vfat /dev/sdc1',
                    'FOO=1 env A=2 rm -rf /',
                    'timeout 5 dd if=/dev/zero of=/dev/sda',
                    'nice -n 19 rm -rf /usr',
                    'echo y | sudo mkfs /dev/sdb',
                    'ls; mkfs.ext4 /dev/sdb',
                    'x=$(mkfs.ext4 /dev/sdb)',
                    "ssh robot 'sudo mkfs.ext4 /dev/mmcblk0p1'",
                    'bash -c "rm -rf / && echo gone"',
                    "cat > wipe.sh <<'EOF'\nrm -rf /\nEOF",
                    'Get-Disk 1 | Clear-Disk -RemoveData',
                    'pwsh -Command "Format-Volume -DriveLetter D"',
                    'REMOVE-PARTITION -DiskNumber 1 -PartitionNumber 1']:
            assert _check_dangerous_commands(cmd), cmd

    def test_operator_patterns_still_match_anywhere(self):
        # Redirections and structures are not program names: `>` in the middle
        # of a pipeline is as destructive as at its start.
        for cmd in ['echo something > /dev/sda',
                    'cat image.img >/dev/nvme0n1',
                    ':(){ :|:& };:',
                    'rmdir /s /q C:\\',
                    'Get-ChildItem; Remove-Item -Recurse -Force C:/']:
            assert _check_dangerous_commands(cmd), cmd

    @pytest.mark.no_cover
    def test_wrapper_prefix_stays_linear_on_long_input(self):
        used = cpu_clock()
        _check_dangerous_commands('sudo ' + '-a b ' * 20000 + 'true')
        assert used() < 2.0


class TestPowerShellDangerousCommands:
    """PowerShell / Windows destructive-command coverage.

    Maintainer works on Windows and `pwsh`/`powershell` invocations can be
    forwarded under TOOL_NAME=Bash by the harness. The bash-only patterns left
    the entire Windows surface unguarded — Remove-Item, Format-Volume, etc.
    slipped through. These checks pin the regression and verify that safe
    PowerShell operations are not over-matched.
    """

    def test_remove_item_drive_root(self):
        issues = _check_dangerous_commands('Remove-Item -Recurse -Force C:/')
        assert len(issues) >= 1
        assert any('drive root' in i['message'].lower() for i in issues)

    def test_remove_item_drive_root_backslash(self):
        issues = _check_dangerous_commands('Remove-Item -Recurse -Force C:\\')
        assert len(issues) >= 1

    def test_remove_item_flag_order_swapped(self):
        # PowerShell parameter order is free — -Force first must also be caught.
        issues = _check_dangerous_commands('Remove-Item -Force -Recurse C:/')
        assert len(issues) >= 1

    def test_remove_item_case_insensitive(self):
        # PowerShell cmdlets are case-insensitive.
        issues = _check_dangerous_commands('remove-item -recurse -force c:/')
        assert len(issues) >= 1

    def test_remove_item_home(self):
        for target in ['$HOME', '$env:USERPROFILE', '~']:
            issues = _check_dangerous_commands(
                f'Remove-Item -Recurse -Force {target}')
            assert len(issues) >= 1, f'should flag home target {target!r}'

    def test_remove_item_windows_directories(self):
        for d in ['Windows', 'Program Files', 'Program Files (x86)', 'Users']:
            issues = _check_dangerous_commands(
                f'Remove-Item -Recurse -Force C:/{d}')
            assert len(issues) >= 1, f'should flag critical dir {d!r}'

    def test_format_volume(self):
        issues = _check_dangerous_commands('Format-Volume -DriveLetter C')
        assert len(issues) >= 1
        assert any('format' in i['message'].lower() for i in issues)

    def test_clear_disk(self):
        issues = _check_dangerous_commands('Clear-Disk -Number 0 -RemoveData')
        assert len(issues) >= 1
        assert any('clear' in i['message'].lower() for i in issues)

    def test_remove_partition(self):
        issues = _check_dangerous_commands(
            'Remove-Partition -DriveLetter D -Confirm:$false')
        assert len(issues) >= 1
        assert any('partition' in i['message'].lower() for i in issues)

    def test_rmdir_drive_root(self):
        issues = _check_dangerous_commands('rmdir /s /q C:\\')
        assert len(issues) >= 1

    def test_safe_powershell_commands_pass(self):
        safe = [
            'Get-Item C:/',
            'Remove-Item C:/Users/me/build',  # specific subdir, not root
            'Format-Table',                   # not Format-Volume
            'Get-ChildItem -Recurse -Force',  # no destructive verb
            'Clear-Host',                     # not Clear-Disk
            'New-Item -ItemType Directory C:/temp/build',
        ]
        for cmd in safe:
            issues = _check_dangerous_commands(cmd)
            assert len(issues) == 0, f'safe PS command flagged: {cmd!r}'


class TestPowerShellToolName:
    """The hook must route PowerShell tool invocations through the same
    dangerous-command pipeline. Previously the tool-name allowlist contained
    only bash-like aliases, so `TOOL_NAME=PowerShell` skipped the check
    entirely even when the payload was a destructive command.
    """

    def _run(self, tool_name, command):
        tool_input = json.dumps({'command': command})
        return subprocess.run(
            [sys.executable,
             os.path.join(SCRIPTS_DIR, 'skill_validate_hook.py')],
            capture_output=True, text=True,
            env={**os.environ,
                 'TOOL_NAME': tool_name, 'TOOL_INPUT': tool_input},
        )

    def test_powershell_destructive_blocked(self):
        result = self._run('PowerShell', 'Remove-Item -Recurse -Force C:/')
        assert result.returncode == BLOCKING_EXIT, \
            'PowerShell tool name must route to dangerous-command check'
        assert 'Refusing' in result.stderr

    def test_pwsh_destructive_blocked(self):
        result = self._run('pwsh', 'Format-Volume -DriveLetter C')
        assert result.returncode == BLOCKING_EXIT
        assert 'Refusing' in result.stderr

    def test_cmd_destructive_blocked(self):
        result = self._run('cmd', 'rmdir /s /q C:\\')
        assert result.returncode == BLOCKING_EXIT
        assert 'Refusing' in result.stderr

    def test_bash_destructive_still_blocked(self):
        # Regression guard: PowerShell additions must not have weakened the
        # existing bash branch.
        result = self._run('Bash', 'rm -rf /')
        assert result.returncode == BLOCKING_EXIT
        assert 'Refusing' in result.stderr

    def test_rm_rf_root_cli(self):
        """Test via CLI that rm -rf / is blocked."""
        tool_input = json.dumps({'command': 'rm -rf /'})
        result = subprocess.run(
            [sys.executable,
             os.path.join(SCRIPTS_DIR, 'skill_validate_hook.py')],
            capture_output=True, text=True,
            env={**os.environ,
                 'TOOL_NAME': 'Bash', 'TOOL_INPUT': tool_input},
        )
        assert result.returncode == BLOCKING_EXIT
        # The reason must be on stderr, the channel Claude Code reads for a
        # blocking exit, and stdout must stay empty: unrecognized JSON
        # alongside exit 2 is what can turn a block back into a warning.
        assert 'root filesystem' in result.stderr
        assert result.stdout.strip() == ''


class TestValidateHookCLI:
    """Test the PreToolUse hook as a CLI command."""

    def test_no_input_passes(self):
        result = subprocess.run(
            [sys.executable,
             os.path.join(SCRIPTS_DIR, 'skill_validate_hook.py')],
            capture_output=True, text=True,
            env={**os.environ,
                 'TOOL_NAME': '', 'TOOL_INPUT': ''},
        )
        assert result.returncode == 0
        data = json.loads(result.stdout)
        assert data['status'] == 'pass'

    def test_write_clean_code_passes(self):
        tool_input = json.dumps({
            'file_path': 'test.py',
            'content': 'import rclpy\nclass MyNode: pass\n',
        })
        result = subprocess.run(
            [sys.executable,
             os.path.join(SCRIPTS_DIR, 'skill_validate_hook.py')],
            capture_output=True, text=True,
            env={**os.environ,
                 'TOOL_NAME': 'Write', 'TOOL_INPUT': tool_input},
        )
        assert result.returncode == 0
        data = json.loads(result.stdout)
        assert data['status'] == 'pass'

    def test_write_antipattern_warns(self):
        tool_input = json.dumps({
            'file_path': 'test.py',
            'content': 'import rclpy\ntime.sleep(5)\n',
        })
        result = subprocess.run(
            [sys.executable,
             os.path.join(SCRIPTS_DIR, 'skill_validate_hook.py')],
            capture_output=True, text=True,
            env={**os.environ,
                 'TOOL_NAME': 'Write', 'TOOL_INPUT': tool_input},
        )
        assert result.returncode == 0  # Warnings don't block
        data = json.loads(result.stdout)
        assert data['issues_count'] >= 1

    def test_dangerous_bash_command_fails(self):
        tool_input = json.dumps({
            'command': 'rm -rf /opt/ros',
        })
        result = subprocess.run(
            [sys.executable,
             os.path.join(SCRIPTS_DIR, 'skill_validate_hook.py')],
            capture_output=True, text=True,
            env={**os.environ,
                 'TOOL_NAME': 'Bash', 'TOOL_INPUT': tool_input},
        )
        assert result.returncode == BLOCKING_EXIT
        assert 'ROS installation' in result.stderr
        assert result.stdout.strip() == ''

    def test_output_is_valid_json(self):
        result = subprocess.run(
            [sys.executable,
             os.path.join(SCRIPTS_DIR, 'skill_validate_hook.py')],
            capture_output=True, text=True,
            env={**os.environ,
                 'TOOL_NAME': '', 'TOOL_INPUT': ''},
        )
        data = json.loads(result.stdout)
        assert 'hook' in data
        assert 'version' in data
        assert 'issues_count' in data
        assert 'issues' in data
        assert 'status' in data

    def test_edit_tool_with_antipattern(self):
        tool_input = json.dumps({
            'file_path': 'test.py',
            'new_string': 'import rclpy\nglobal node_state\n',
        })
        result = subprocess.run(
            [sys.executable,
             os.path.join(SCRIPTS_DIR, 'skill_validate_hook.py')],
            capture_output=True, text=True,
            env={**os.environ,
                 'TOOL_NAME': 'Edit', 'TOOL_INPUT': tool_input},
        )
        assert result.returncode == 0  # Warnings don't block
        data = json.loads(result.stdout)
        assert data['issues_count'] >= 1

    def test_invalid_json_input_passes(self):
        result = subprocess.run(
            [sys.executable,
             os.path.join(SCRIPTS_DIR, 'skill_validate_hook.py')],
            capture_output=True, text=True,
            env={**os.environ,
                 'TOOL_NAME': 'Write', 'TOOL_INPUT': 'not json'},
        )
        assert result.returncode == 0
        data = json.loads(result.stdout)
        assert data['status'] == 'pass'


class TestStopHookMainDirect:
    """Test skill_stop_hook.main() directly for coverage."""

    def test_main_clean_workspace(self, tmp_path, monkeypatch):
        import pytest as _pytest
        from skill_stop_hook import main
        monkeypatch.setenv('SKILL_WORKSPACE', str(tmp_path))
        with _pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0

    def test_main_with_valid_launch(self, tmp_path, monkeypatch):
        import pytest as _pytest
        from skill_stop_hook import main
        (tmp_path / 'launch').mkdir()
        (tmp_path / 'launch' / 'ok.launch.py').write_text(
            'from launch import LaunchDescription\n'
            'def generate_launch_description():\n'
            '    return LaunchDescription([])\n'
        )
        monkeypatch.setenv('SKILL_WORKSPACE', str(tmp_path))
        with _pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0

    def test_main_with_error_launch(self, tmp_path, monkeypatch):
        import pytest as _pytest
        from skill_stop_hook import main
        (tmp_path / 'launch').mkdir()
        (tmp_path / 'launch' / 'bad.launch.py').write_text(
            'from launch import LaunchDescription\n'
            'def wrong_name():\n'
            '    return LaunchDescription([])\n'
        )
        monkeypatch.setenv('SKILL_WORKSPACE', str(tmp_path))
        with _pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 1

    def test_main_with_package_xml(self, tmp_path, monkeypatch):
        import pytest as _pytest
        from skill_stop_hook import main
        (tmp_path / 'package.xml').write_text(
            '<?xml version="1.0"?>\n'
            '<package format="3"><name>t</name>'
            '<license>Apache-2.0</license></package>\n'
        )
        monkeypatch.setenv('SKILL_WORKSPACE', str(tmp_path))
        with _pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0

    def test_main_missing_name_in_pkg_xml(self, tmp_path, monkeypatch):
        import pytest as _pytest
        from skill_stop_hook import main
        (tmp_path / 'package.xml').write_text(
            '<?xml version="1.0"?>\n'
            '<package format="3"><license>Apache-2.0</license></package>\n'
        )
        monkeypatch.setenv('SKILL_WORKSPACE', str(tmp_path))
        with _pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 1


class TestValidateHookMainDirect:
    """Test skill_validate_hook.main() directly for coverage."""

    def test_main_no_input(self, monkeypatch):
        import pytest as _pytest
        from skill_validate_hook import main
        monkeypatch.setenv('TOOL_NAME', '')
        monkeypatch.setenv('TOOL_INPUT', '')
        with _pytest.raises(SystemExit) as exc_info:
            main(argv=[])
        assert exc_info.value.code == 0

    def test_main_write_clean(self, monkeypatch):
        import pytest as _pytest
        from skill_validate_hook import main
        monkeypatch.setenv('TOOL_NAME', 'Write')
        monkeypatch.setenv('TOOL_INPUT', json.dumps({
            'file_path': 'test.py',
            'content': 'import rclpy\n',
        }))
        with _pytest.raises(SystemExit) as exc_info:
            main(argv=[])
        assert exc_info.value.code == 0

    def test_main_write_antipattern(self, monkeypatch):
        import pytest as _pytest
        from skill_validate_hook import main
        monkeypatch.setenv('TOOL_NAME', 'Write')
        monkeypatch.setenv('TOOL_INPUT', json.dumps({
            'file_path': 'test.py',
            'content': 'import rclpy\ntime.sleep(5)\n',
        }))
        with _pytest.raises(SystemExit) as exc_info:
            main(argv=[])
        assert exc_info.value.code == 0  # Warnings don't block

    def test_main_edit_antipattern(self, monkeypatch):
        import pytest as _pytest
        from skill_validate_hook import main
        monkeypatch.setenv('TOOL_NAME', 'Edit')
        monkeypatch.setenv('TOOL_INPUT', json.dumps({
            'file_path': 'test.py',
            'new_string': 'import rclpy\nglobal node_ref\n',
        }))
        with _pytest.raises(SystemExit) as exc_info:
            main(argv=[])
        assert exc_info.value.code == 0

    def test_main_bash_dangerous(self, monkeypatch):
        import pytest as _pytest
        from skill_validate_hook import main
        monkeypatch.setenv('TOOL_NAME', 'Bash')
        monkeypatch.setenv('TOOL_INPUT', json.dumps({
            'command': 'rm -rf /opt/ros',
        }))
        with _pytest.raises(SystemExit) as exc_info:
            main(argv=[])
        assert exc_info.value.code == BLOCKING_EXIT

    def test_main_bash_safe(self, monkeypatch):
        import pytest as _pytest
        from skill_validate_hook import main
        monkeypatch.setenv('TOOL_NAME', 'Bash')
        monkeypatch.setenv('TOOL_INPUT', json.dumps({
            'command': 'colcon build',
        }))
        with _pytest.raises(SystemExit) as exc_info:
            main(argv=[])
        assert exc_info.value.code == 0

    def test_main_bash_invalid_json(self, monkeypatch):
        import pytest as _pytest
        from skill_validate_hook import main
        monkeypatch.setenv('TOOL_NAME', 'Bash')
        monkeypatch.setenv('TOOL_INPUT', 'not json')
        with _pytest.raises(SystemExit) as exc_info:
            main(argv=[])
        assert exc_info.value.code == 0

    def test_main_write_no_content(self, monkeypatch):
        import pytest as _pytest
        from skill_validate_hook import main
        monkeypatch.setenv('TOOL_NAME', 'Write')
        monkeypatch.setenv('TOOL_INPUT', json.dumps({
            'file_path': 'test.py',
        }))
        with _pytest.raises(SystemExit) as exc_info:
            main(argv=[])
        assert exc_info.value.code == 0

    def test_main_invalid_json_write(self, monkeypatch):
        import pytest as _pytest
        from skill_validate_hook import main
        monkeypatch.setenv('TOOL_NAME', 'Write')
        monkeypatch.setenv('TOOL_INPUT', '{bad json')
        with _pytest.raises(SystemExit) as exc_info:
            main(argv=[])
        assert exc_info.value.code == 0


class TestClaudeCodeStdinPayload:
    """Real Claude Code sends the hook payload as JSON on STDIN, not via
    env vars. Schema verified 2026-05-21 by capturing actual fires::

        {"session_id":..., "cwd":..., "hook_event_name":"PreToolUse",
         "tool_name":"Bash", "tool_input": {"command": "..."}, ...}

    Note `tool_input` is already a dict, not a JSON string.
    """

    def _run_stdin(self, payload):
        return subprocess.run(
            [sys.executable,
             os.path.join(SCRIPTS_DIR, 'skill_validate_hook.py')],
            input=json.dumps(payload),
            capture_output=True, text=True,
            # Strip env vars that could short-circuit the stdin path
            env={k: v for k, v in os.environ.items()
                 if k not in ('TOOL_NAME', 'TOOL_INPUT')},
        )

    def test_stdin_bash_destructive_blocks(self):
        r = self._run_stdin({
            'session_id': 'test', 'cwd': '/tmp',
            'hook_event_name': 'PreToolUse',
            'tool_name': 'Bash',
            'tool_input': {'command': 'rm -rf /'},
        })
        assert r.returncode == BLOCKING_EXIT
        assert 'root filesystem' in r.stderr
        assert r.stdout.strip() == ''

    def test_stdin_powershell_destructive_blocks(self):
        r = self._run_stdin({
            'session_id': 'test', 'cwd': '/tmp',
            'hook_event_name': 'PreToolUse',
            'tool_name': 'Bash',  # Claude Code surfaces shell calls as Bash
            'tool_input': {'command': 'Remove-Item -Recurse -Force C:/'},
        })
        assert r.returncode == BLOCKING_EXIT

    def test_stdin_edit_antipattern_warns_passes(self):
        r = self._run_stdin({
            'session_id': 'test', 'cwd': '/tmp',
            'hook_event_name': 'PreToolUse',
            'tool_name': 'Edit',
            'tool_input': {
                'file_path': '/tmp/x.py',
                'old_string': 'pass',
                'new_string': 'import rclpy\nimport time\ntime.sleep(1)',
            },
        })
        assert r.returncode == 0  # warning, not blocking
        data = json.loads(r.stdout)
        assert data['issues_count'] == 1
        assert 'time.sleep' in data['issues'][0]['message']

    def test_stdin_multiedit_flattens_all_edits(self):
        r = self._run_stdin({
            'session_id': 'test', 'cwd': '/tmp',
            'hook_event_name': 'PreToolUse',
            'tool_name': 'MultiEdit',
            'tool_input': {
                'file_path': '/tmp/x.py',
                'edits': [
                    {'old_string': 'a', 'new_string': 'import rclpy\nclean = 1'},
                    {'old_string': 'b', 'new_string': 'time.sleep(2)'},
                ],
            },
        })
        # MultiEdit must scan the concatenated new_strings for antipatterns.
        data = json.loads(r.stdout)
        assert any('time.sleep' in i['message']
                   for i in data['issues']), data

    def test_stdin_tool_input_as_dict_not_string(self):
        # Real Claude Code sends tool_input as object, not a JSON string.
        # Hook must NOT try to json.loads it a second time.
        r = self._run_stdin({
            'tool_name': 'Write',
            'tool_input': {
                'file_path': '/tmp/x.py',
                'content': 'def main(): pass\n',
            },
        })
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert data['status'] == 'pass'

    def test_stdin_empty_input_does_not_crash(self):
        r = subprocess.run(
            [sys.executable,
             os.path.join(SCRIPTS_DIR, 'skill_validate_hook.py')],
            input='',
            capture_output=True, text=True,
            env={k: v for k, v in os.environ.items()
                 if k not in ('TOOL_NAME', 'TOOL_INPUT')},
        )
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert data['status'] == 'pass'
        assert data['issues_count'] == 0

    def test_stdin_malformed_json_falls_back_safely(self):
        r = subprocess.run(
            [sys.executable,
             os.path.join(SCRIPTS_DIR, 'skill_validate_hook.py')],
            input='{not valid json',
            capture_output=True, text=True,
            env={k: v for k, v in os.environ.items()
                 if k not in ('TOOL_NAME', 'TOOL_INPUT')},
        )
        # Should not crash; falls through to env (which we cleared) so no
        # tool_name -> no checks run -> pass.
        assert r.returncode == 0

    def test_stdin_takes_precedence_over_env_for_real_payload(self):
        r = subprocess.run(
            [sys.executable,
             os.path.join(SCRIPTS_DIR, 'skill_validate_hook.py')],
            input=json.dumps({
                'tool_name': 'Bash',
                'tool_input': {'command': 'rm -rf /'},
            }),
            capture_output=True, text=True,
            env={**os.environ,
                 'TOOL_NAME': 'Write',  # would be safe
                 'TOOL_INPUT': '{"file_path":"/tmp/x.py","content":"clean"}'},
        )
        # Stdin has destructive Bash -> must block, even though env says Write.
        assert r.returncode == BLOCKING_EXIT

    def test_debug_mode_emits_debug_info(self):
        r = subprocess.run(
            [sys.executable,
             os.path.join(SCRIPTS_DIR, 'skill_validate_hook.py'),
             '--debug'],
            input=json.dumps({
                'tool_name': 'Bash',
                'tool_input': {'command': 'colcon build'},
            }),
            capture_output=True, text=True,
            env={k: v for k, v in os.environ.items()
                 if k not in ('TOOL_NAME', 'TOOL_INPUT')},
        )
        data = json.loads(r.stdout)
        assert 'debug' in data
        assert data['debug']['source'] == 'stdin'
        assert data['debug']['tool_name'] == 'Bash'


class TestStopHookWorkspaceResolution:
    """Stop hook must pick the workspace from real Claude Code's stdin
    payload (cwd field) or CLAUDE_PROJECT_DIR env, not just cwd().
    """

    def _run_stop(self, payload=None, env_overrides=None, cwd=None):
        env = {k: v for k, v in os.environ.items()
               if k not in ('SKILL_WORKSPACE', 'CLAUDE_PROJECT_DIR')}
        if env_overrides:
            env.update(env_overrides)
        return subprocess.run(
            [sys.executable,
             os.path.join(SCRIPTS_DIR, 'skill_stop_hook.py')],
            input=json.dumps(payload) if payload else '',
            capture_output=True, text=True,
            env=env, cwd=cwd,
        )

    def test_stdin_cwd_used_when_no_env(self, tmp_path):
        # Create a fake pkg.xml in tmp_path; stop hook should find it
        # because it walks the cwd from stdin payload.
        pkg = tmp_path / 'package.xml'
        pkg.write_text(
            '<?xml version="1.0"?><package format="3">'
            '<name>x</name><license>Apache-2.0</license>'
            '</package>',
            encoding='utf-8')
        r = self._run_stop({'cwd': str(tmp_path),
                            'hook_event_name': 'Stop'})
        data = json.loads(r.stdout)
        # Pass means it scanned + found a clean package.xml.
        assert data['status'] == 'pass'
        assert data['issues_count'] == 0

    def test_claude_project_dir_env_used_when_no_stdin(self, tmp_path):
        # No stdin payload, but CLAUDE_PROJECT_DIR env -> use that.
        pkg = tmp_path / 'package.xml'
        pkg.write_text(
            '<?xml version="1.0"?><package format="3">'
            '<name>x</name><license>Apache-2.0</license>'
            '</package>',
            encoding='utf-8')
        r = self._run_stop(
            env_overrides={'CLAUDE_PROJECT_DIR': str(tmp_path)},
        )
        data = json.loads(r.stdout)
        assert data['status'] == 'pass'

    def test_skill_workspace_env_overrides_everything(self, tmp_path):
        # Even if stdin payload says a different cwd, SKILL_WORKSPACE wins
        # (used by pytest for hermetic test workspaces).
        other = tmp_path / 'other'
        other.mkdir()
        target = tmp_path / 'target'
        target.mkdir()
        r = self._run_stop(
            payload={'cwd': str(other), 'hook_event_name': 'Stop'},
            env_overrides={'SKILL_WORKSPACE': str(target)},
        )
        # Both dirs are empty (no package.xml/launch) -> clean pass.
        assert r.returncode == 0


class TestReadToolContextDirect:
    """Cover _read_tool_context branches directly so we can assert the
    parsing precisely rather than only through CLI surface."""

    def test_env_fallback_with_invalid_json(self, monkeypatch):
        # Reading the source module directly is required so monkeypatch on
        # sys.stdin and os.environ takes effect inside the call.
        sys.path.insert(0, SCRIPTS_DIR)
        from skill_validate_hook import _read_tool_context
        import io
        # Empty stdin -> falls through to env
        monkeypatch.setattr('sys.stdin', io.StringIO(''))
        monkeypatch.setenv('TOOL_NAME', 'Bash')
        monkeypatch.setenv('TOOL_INPUT', '{not valid json')
        name, data, debug = _read_tool_context()
        assert name == 'Bash'
        assert data == {}  # malformed env JSON -> empty dict
        assert debug['source'] == 'env'
        assert 'env_parse_error' in debug

    def test_stdin_non_dict_payload_falls_through(self, monkeypatch):
        sys.path.insert(0, SCRIPTS_DIR)
        from skill_validate_hook import _read_tool_context
        import io
        # Top-level JSON array (not dict) -> ignored, fall through to env
        monkeypatch.setattr('sys.stdin', io.StringIO('[1, 2, 3]'))
        monkeypatch.delenv('TOOL_NAME', raising=False)
        monkeypatch.delenv('TOOL_INPUT', raising=False)
        name, data, debug = _read_tool_context()
        assert name == ''
        assert data == {}
        # Source falls through to env since stdin payload was unusable.
        assert debug['source'] == 'env'

    def test_stdin_tool_input_non_dict_normalized_to_empty(self, monkeypatch):
        # Real Claude Code always sends tool_input as object, but defensively
        # if a future schema version wraps it (e.g. as string), we must not
        # crash - we normalize to empty dict.
        sys.path.insert(0, SCRIPTS_DIR)
        from skill_validate_hook import _read_tool_context
        import io
        monkeypatch.setattr('sys.stdin',
                            io.StringIO(json.dumps({
                                'tool_name': 'Bash',
                                'tool_input': 'should-be-an-object-not-string',
                            })))
        monkeypatch.delenv('TOOL_NAME', raising=False)
        name, data, debug = _read_tool_context()
        assert name == 'Bash'
        assert data == {}  # non-dict tool_input normalized
        assert debug['source'] == 'stdin'


class TestResolveWorkspaceDirect:
    """Cover _resolve_workspace branches directly."""

    def test_falls_back_to_cwd_when_nothing_else(self, monkeypatch, tmp_path):
        sys.path.insert(0, SCRIPTS_DIR)
        from skill_stop_hook import _resolve_workspace
        import io
        monkeypatch.delenv('SKILL_WORKSPACE', raising=False)
        monkeypatch.delenv('CLAUDE_PROJECT_DIR', raising=False)
        monkeypatch.setattr('sys.stdin', io.StringIO(''))
        monkeypatch.chdir(str(tmp_path))
        ws = _resolve_workspace()
        # Resolve via realpath comparison (tmp_path on Windows may have
        # different drive-letter casing than os.getcwd()).
        assert os.path.realpath(ws) == os.path.realpath(str(tmp_path))

    def test_stdin_cwd_ignored_if_not_a_directory(self, monkeypatch, tmp_path):
        sys.path.insert(0, SCRIPTS_DIR)
        from skill_stop_hook import _resolve_workspace
        import io
        monkeypatch.delenv('SKILL_WORKSPACE', raising=False)
        monkeypatch.delenv('CLAUDE_PROJECT_DIR', raising=False)
        # Path that does not exist -> falls through.
        monkeypatch.setattr('sys.stdin', io.StringIO(json.dumps({
            'cwd': r'C:\definitely\not\a\real\directory\xyz',
        })))
        monkeypatch.chdir(str(tmp_path))
        ws = _resolve_workspace()
        # Did not honor the bogus cwd; fell through to os.getcwd().
        assert os.path.realpath(ws) == os.path.realpath(str(tmp_path))

    def test_claude_project_dir_used_when_no_stdin(self, monkeypatch, tmp_path):
        sys.path.insert(0, SCRIPTS_DIR)
        from skill_stop_hook import _resolve_workspace
        import io
        monkeypatch.delenv('SKILL_WORKSPACE', raising=False)
        monkeypatch.setenv('CLAUDE_PROJECT_DIR', str(tmp_path))
        monkeypatch.setattr('sys.stdin', io.StringIO(''))
        assert os.path.realpath(_resolve_workspace()) == os.path.realpath(
            str(tmp_path))


class TestStopHookRunsLogOptIn:
    """.skill-runs.log is opt-in via SKILL_RUNS_LOG.

    Without the opt-in the Stop hook must never write into the workspace —
    a read-only session that triggers the hook must leave the working tree
    exactly as it found it.
    """

    HOOK = os.path.join(SCRIPTS_DIR, 'skill_stop_hook.py')

    def _run(self, workspace, env_extra=None):
        env = os.environ.copy()
        env.pop('SKILL_RUNS_LOG', None)
        env['SKILL_WORKSPACE'] = str(workspace)
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, self.HOOK],
            capture_output=True, text=True, env=env,
            stdin=subprocess.DEVNULL)

    def test_no_log_written_by_default(self, tmp_path):
        result = self._run(tmp_path)
        assert result.returncode == 0
        assert not (tmp_path / '.skill-runs.log').exists()

    def test_default_run_does_not_dirty_git_worktree(self, tmp_path):
        subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True)

        def porcelain():
            return subprocess.run(
                ['git', '-C', str(tmp_path), 'status', '--porcelain'],
                capture_output=True, text=True).stdout

        before = porcelain()
        result = self._run(tmp_path)
        assert result.returncode == 0
        assert porcelain() == before

    def test_log_written_when_opted_in(self, tmp_path):
        result = self._run(tmp_path, {'SKILL_RUNS_LOG': '1'})
        assert result.returncode == 0
        log = tmp_path / '.skill-runs.log'
        assert log.exists()
        entry = json.loads(log.read_text(encoding='utf-8').splitlines()[0])
        assert entry['status'] == 'pass'
        assert 'yaml_files_checked' in entry

    def test_log_written_to_custom_absolute_path(self, tmp_path):
        state_dir = tmp_path / 'agent-state'
        state_dir.mkdir()
        log = state_dir / 'runs.log'
        result = self._run(tmp_path, {'SKILL_RUNS_LOG': str(log)})
        assert result.returncode == 0
        assert log.exists()
        # Nothing landed in the workspace itself.
        assert not (tmp_path / '.skill-runs.log').exists()

    def test_missing_parent_directory_never_fails_the_hook(self, tmp_path):
        bogus = tmp_path / 'no' / 'such' / 'dir' / 'runs.log'
        result = self._run(tmp_path, {'SKILL_RUNS_LOG': str(bogus)})
        # Logging is best-effort: a bad destination must not fail validation.
        assert result.returncode == 0
        assert not bogus.exists()

    def test_resolve_unset_returns_none(self, monkeypatch):
        monkeypatch.delenv('SKILL_RUNS_LOG', raising=False)
        assert _resolve_log_path('/ws') is None

    def test_resolve_blank_returns_none(self, monkeypatch):
        monkeypatch.setenv('SKILL_RUNS_LOG', '   ')
        assert _resolve_log_path('/ws') is None

    def test_resolve_truthy_uses_workspace_default(self, monkeypatch):
        for truthy in ('1', 'true', 'YES'):
            monkeypatch.setenv('SKILL_RUNS_LOG', truthy)
            assert _resolve_log_path('/ws') == os.path.join(
                '/ws', '.skill-runs.log')

    def test_resolve_relative_path_joins_workspace(self, monkeypatch):
        monkeypatch.setenv('SKILL_RUNS_LOG', os.path.join('logs', 'r.log'))
        assert _resolve_log_path('/ws') == os.path.join(
            '/ws', 'logs', 'r.log')


class TestDistroOrdering:
    """_distro_at_least uses the explicit order table, never string compare."""

    def test_equal_boundary(self):
        assert _distro_at_least('humble', 'humble') is True

    def test_newer_than_boundary(self):
        assert _distro_at_least('jazzy', 'humble') is True
        assert _distro_at_least('iron', 'humble') is True

    def test_older_than_boundary(self):
        assert _distro_at_least('galactic', 'humble') is False
        assert _distro_at_least('foxy', 'galactic') is False

    def test_unknown_distro_is_none(self):
        assert _distro_at_least('rolling', 'humble') is None
        assert _distro_at_least('quixotic', 'humble') is None

    def test_unset_is_none(self):
        assert _distro_at_least(None, 'humble') is None
        assert _distro_at_least('', 'humble') is None

    def test_case_and_whitespace_tolerant(self):
        assert _distro_at_least(' Humble ', 'humble') is True


class TestStopHookNav2YamlLint:
    """Distro-aware lint for Nav2 parameter YAML: syntax + legacy names.

    The two legacy identifiers have DIFFERENT distro boundaries and must be
    classified separately: recovery naming changed in Humble, the BT
    navigator parameter changed in Galactic.
    """

    _LEGACY_RECOVERY = (
        'recoveries_server:\n'
        '  ros__parameters:\n'
        '    recovery_plugins: ["spin"]\n'
        '    spin:\n'
        '      plugin: "nav2_recoveries/Spin"\n'
    )
    _LEGACY_BT_PARAM = (
        'bt_navigator:\n'
        '  ros__parameters:\n'
        '    default_bt_xml_filename: "my_bt.xml"\n'
    )

    def test_legacy_recovery_naming_flagged_on_humble(
            self, tmp_path, monkeypatch):
        monkeypatch.setenv('ROS_DISTRO', 'humble')
        f = tmp_path / 'nav2_params.yaml'
        f.write_text(self._LEGACY_RECOVERY, encoding='utf-8')
        issues = validate_nav2_yaml(str(f))
        assert len(issues) == 1
        assert issues[0]['severity'] == 'warning'
        assert 'pre-Humble recovery naming' in issues[0]['message']

    def test_legacy_recovery_naming_valid_on_galactic(
            self, tmp_path, monkeypatch):
        monkeypatch.setenv('ROS_DISTRO', 'galactic')
        f = tmp_path / 'nav2_params.yaml'
        f.write_text(self._LEGACY_RECOVERY, encoding='utf-8')
        assert validate_nav2_yaml(str(f)) == []

    def test_pre_galactic_bt_param_flagged(self, tmp_path, monkeypatch):
        monkeypatch.setenv('ROS_DISTRO', 'humble')
        f = tmp_path / 'nav2_params.yaml'
        f.write_text(self._LEGACY_BT_PARAM, encoding='utf-8')
        issues = validate_nav2_yaml(str(f))
        assert len(issues) == 1
        assert issues[0]['severity'] == 'warning'
        assert 'pre-Galactic BT navigator parameter' in issues[0]['message']

    def test_pre_galactic_bt_param_valid_on_foxy(
            self, tmp_path, monkeypatch):
        monkeypatch.setenv('ROS_DISTRO', 'foxy')
        f = tmp_path / 'nav2_params.yaml'
        f.write_text(self._LEGACY_BT_PARAM, encoding='utf-8')
        assert validate_nav2_yaml(str(f)) == []

    def test_unknown_distro_adds_confirm_note(self, tmp_path, monkeypatch):
        monkeypatch.delenv('ROS_DISTRO', raising=False)
        f = tmp_path / 'nav2_params.yaml'
        f.write_text(self._LEGACY_RECOVERY, encoding='utf-8')
        issues = validate_nav2_yaml(str(f))
        assert len(issues) == 1
        assert 'confirm the target distro' in issues[0]['message']

    def test_boundaries_classified_separately(self, tmp_path, monkeypatch):
        """On Galactic the recovery naming is fine but the BT parameter is
        already legacy — the two advisories must not share a boundary."""
        monkeypatch.setenv('ROS_DISTRO', 'galactic')
        f = tmp_path / 'nav2_params.yaml'
        f.write_text(self._LEGACY_RECOVERY + self._LEGACY_BT_PARAM,
                     encoding='utf-8')
        issues = validate_nav2_yaml(str(f))
        assert len(issues) == 1
        assert 'pre-Galactic BT navigator parameter' in issues[0]['message']

    def test_syntax_error_flagged_for_nav2_named_file(self, tmp_path):
        f = tmp_path / 'nav2_params.yaml'
        f.write_text('foo: [unclosed\n', encoding='utf-8')
        issues = validate_nav2_yaml(str(f))
        assert len(issues) == 1
        assert issues[0]['severity'] == 'error'
        assert 'YAML syntax error' in issues[0]['message']

    def test_syntax_error_skipped_for_unrelated_file(self, tmp_path):
        f = tmp_path / 'random_config.yaml'
        f.write_text('foo: [unclosed\n', encoding='utf-8')
        assert validate_nav2_yaml(str(f)) == []

    def test_non_nav2_yaml_ignored(self, tmp_path, monkeypatch):
        monkeypatch.setenv('ROS_DISTRO', 'humble')
        f = tmp_path / 'ci.yaml'
        f.write_text('jobs:\n  build:\n    steps: []\n', encoding='utf-8')
        assert validate_nav2_yaml(str(f)) == []

    def test_commented_legacy_names_not_flagged(self, tmp_path, monkeypatch):
        monkeypatch.setenv('ROS_DISTRO', 'humble')
        f = tmp_path / 'nav2_params.yaml'
        f.write_text(
            '# recoveries_server / nav2_recoveries/ was pre-Humble naming\n'
            'behavior_server:\n'
            '  ros__parameters:\n'
            '    behavior_plugins: ["wait"]\n'
            '    wait:\n'
            '      plugin: "nav2_behaviors/Wait"\n',
            encoding='utf-8')
        assert validate_nav2_yaml(str(f)) == []

    # The ways a parameter file may name the section of a node, all read alike by rcl_yaml_param_parser
    # of the five distributions.
    _SECTIONS = {
        'plain': '{node}:\n{body}', 'absolute': '/{node}:\n{body}', 'in a namespace': '/robot_1/{node}:\n{body}',
        'relative': 'robot_1/{node}:\n{body}', 'any namespace': '/**/{node}:\n{body}',
        'one level': '/*/{node}:\n{body}', 'nested': 'robot_1:\n  {node}:\n{inner}',
        'nested absolute': '/robot_1:\n  {node}:\n{inner}',
    }

    def _lint(self, tmp_path, text, name='nav2_params.yaml'):
        f = tmp_path / name
        f.write_text(text, encoding='utf-8')
        return validate_nav2_yaml(str(f))

    @pytest.mark.parametrize('distro', ['foxy', 'galactic', 'humble', 'jazzy', 'kilted', 'lyrical', 'rolling', None])
    @pytest.mark.parametrize('section', _SECTIONS)
    def test_a_section_is_read_whatever_its_namespace(self, tmp_path, monkeypatch, section, distro):
        monkeypatch.delenv('ROS_DISTRO', raising=False)
        if distro:
            monkeypatch.setenv('ROS_DISTRO', distro)
        for node, parameter, old_until, text in (
                ('bt_navigator', 'default_bt_xml_filename: old.xml', ('foxy',), 'pre-Galactic BT navigator parameter'),
                ('recoveries_server', 'recovery_plugins: [spin]', ('foxy', 'galactic'), 'pre-Humble recovery naming')):
            body = '  ros__parameters:\n    ' + parameter + '\n'
            inner = '    ros__parameters:\n      ' + parameter + '\n'
            for name in ('nav2_params.yaml', 'params.yaml'):
                issues = self._lint(tmp_path, self._SECTIONS[section].format(node=node, body=body, inner=inner), name)
                assert len(issues) == (distro not in old_until)
                for issue in issues:
                    assert issue['severity'] == 'warning' and text in issue['message']
                    assert ('confirm the target distro' in issue['message']) == (distro in ('rolling', None))

    @pytest.mark.parametrize('text,found', [
        # every parameter is commented out, and a navigator of another name
        ('recoveries_server:\n  ros__parameters:\n', 'recovery'),
        ('/robot/recoveries_server:\n  ros__parameters: {}\n', 'recovery'),
        ('my_nav:\n  ros__parameters:\n    plugin_lib_names: [nav2_wait_action_bt_node]\n'
         '    default_bt_xml_filename: a.xml\n', 'BT navigator'),
        ('/robot/**:\n  ros__parameters:\n    default_bt_xml_filename: a.xml\n'
         'amcl:\n  ros__parameters:\n    x: 1\n', 'BT navigator'),
        ('a: &x\n  ros__parameters:\n    recovery_plugins: [spin]\n    self: *x\n/recoveries_server: *x\n', 'recovery'),
    ])
    def test_a_section_without_the_usual_form_still_warns(self, tmp_path, monkeypatch, text, found):
        monkeypatch.setenv('ROS_DISTRO', 'humble')
        issue, = self._lint(tmp_path, text)
        assert issue['severity'] == 'warning' and found in issue['message']

    @pytest.mark.parametrize('text', [
        '/robot/behavior_server:\n  ros__parameters:\n    behavior_plugins: [spin]\n',
        # the name of a parameter, of a node that only ends in the name, of a topic and of a service elsewhere
        'bt_navigator:\n  ros__parameters:\n    recoveries_server: true\n',
        'bt_navigator:\n  ros__parameters:\n    /robot/recoveries_server: true\n',
        'not_bt_navigator:\n  ros__parameters:\n    default_bt_xml_filename: a.xml\n    amcl: 1\n',
        '/robot/old_recoveries_server:\n  ros__parameters:\n    x: 1\n',
        'amcl:\n  ros__parameters:\n    topic: /robot/recoveries_server\n    list: [/bt_navigator]\n',
        'services:\n  recoveries_server:\n    image: nav\n',
        # the old name as the parameter of another node, or one level further down
        'amcl:\n  ros__parameters:\n    x: 1\nmy_node:\n  ros__parameters:\n    default_bt_xml_filename: a.xml\n',
        'bt_navigator:\n  ros__parameters:\n    group:\n      default_bt_xml_filename: a.xml\n',
    ])
    def test_a_name_that_is_no_node_gives_no_warning(self, tmp_path, monkeypatch, text):
        monkeypatch.setenv('ROS_DISTRO', 'humble')
        assert self._lint(tmp_path, text) == []

    def test_modern_humble_config_clean(self, tmp_path, monkeypatch):
        monkeypatch.setenv('ROS_DISTRO', 'humble')
        f = tmp_path / 'nav2_params.yaml'
        f.write_text(
            'bt_navigator:\n'
            '  ros__parameters:\n'
            '    default_nav_to_pose_bt_xml: "my_bt.xml"\n'
            'behavior_server:\n'
            '  ros__parameters:\n'
            '    behavior_plugins: ["wait", "spin", "backup"]\n'
            '    wait:\n'
            '      plugin: "nav2_behaviors/Wait"\n'
            '    spin:\n'
            '      plugin: "nav2_behaviors/Spin"\n'
            '    backup:\n'
            '      plugin: "nav2_behaviors/BackUp"\n',
            encoding='utf-8')
        assert validate_nav2_yaml(str(f)) == []

    def test_nonexistent_file_returns_no_issues(self):
        assert validate_nav2_yaml('/nonexistent/nav2_params.yaml') == []

    def test_find_yaml_files(self, tmp_path):
        (tmp_path / 'a.yaml').write_text('x: 1\n', encoding='utf-8')
        (tmp_path / 'b.yml').write_text('y: 2\n', encoding='utf-8')
        (tmp_path / 'c.txt').write_text('z\n', encoding='utf-8')
        build = tmp_path / 'build'
        build.mkdir()
        (build / 'skip.yaml').write_text('n: 0\n', encoding='utf-8')
        found = find_yaml_files(str(tmp_path))
        names = sorted(os.path.basename(p) for p in found)
        assert names == ['a.yaml', 'b.yml']


class TestValidateHookManualCLI:
    """--file/--command manual mode: no event payload needed, and named
    inputs must never produce a false pass (missing/unreadable files are
    errors, not silent skips)."""

    HOOK = os.path.join(SCRIPTS_DIR, 'skill_validate_hook.py')

    def _run(self, *args):
        env = os.environ.copy()
        env.pop('TOOL_NAME', None)
        env.pop('TOOL_INPUT', None)
        return subprocess.run(
            [sys.executable, self.HOOK, *args],
            capture_output=True, text=True, env=env,
            stdin=subprocess.DEVNULL, timeout=10)

    def test_missing_file_is_error_not_skip(self, tmp_path):
        # A nonexistent .txt path must be reported missing, not
        # misclassified as an unsupported-extension skip.
        missing = tmp_path / 'missing.txt'
        result = self._run('--file', str(missing))
        assert result.returncode == 1
        data = json.loads(result.stdout)
        assert data['mode'] == 'manual'
        assert data['status'] == 'fail'
        assert any('File not found' in i['message'] for i in data['issues'])
        assert data['checks_skipped'] == []

    def test_directory_is_error(self, tmp_path):
        result = self._run('--file', str(tmp_path))
        assert result.returncode == 1
        data = json.loads(result.stdout)
        assert any('regular file' in i['message'] for i in data['issues'])

    def test_unsupported_extension_is_skipped_not_failed(self, tmp_path):
        f = tmp_path / 'notes.md'
        f.write_text('time.sleep(1)\n', encoding='utf-8')
        result = self._run('--file', str(f))
        assert result.returncode == 0
        data = json.loads(result.stdout)
        assert data['status'] == 'pass'
        assert data['issues'] == []
        assert len(data['checks_skipped']) == 1
        assert 'unsupported extension' in data['checks_skipped'][0]

    def test_antipattern_file_warns_but_passes(self, tmp_path):
        f = tmp_path / 'node.py'
        f.write_text('import time\ntime.sleep(1)\n', encoding='utf-8')
        result = self._run('--file', str(f))
        assert result.returncode == 0
        data = json.loads(result.stdout)
        assert data['status'] == 'pass'
        assert any('time.sleep' in i['message'] for i in data['issues'])
        assert all(i['severity'] == 'warning' for i in data['issues'])

    def test_undecodable_file_is_error(self, tmp_path):
        f = tmp_path / 'binary.py'
        f.write_bytes(b'\xff\xfe\x00\x01binary')
        result = self._run('--file', str(f))
        assert result.returncode == 1
        data = json.loads(result.stdout)
        assert any('Cannot read file' in i['message'] for i in data['issues'])

    def test_dangerous_command_fails(self):
        result = self._run('--command', 'rm -rf /')
        assert result.returncode == 1
        data = json.loads(result.stdout)
        assert data['mode'] == 'manual'
        assert data['status'] == 'fail'
        assert any(i['severity'] == 'error' for i in data['issues'])

    def test_safe_command_passes(self):
        result = self._run('--command', 'ros2 topic list')
        assert result.returncode == 0
        data = json.loads(result.stdout)
        assert data['status'] == 'pass'
        assert data['issues'] == []

    def test_file_and_command_are_aggregated(self, tmp_path):
        # One bad file must not stop the scan: the remaining file and the
        # command are still checked and everything lands in one report.
        good = tmp_path / 'node.py'
        good.write_text('time.sleep(1)\n', encoding='utf-8')
        missing = tmp_path / 'gone.py'
        result = self._run('--file', str(missing), str(good),
                           '--command', 'rm -rf /')
        assert result.returncode == 1
        data = json.loads(result.stdout)
        messages = [i['message'] for i in data['issues']]
        assert any('File not found' in m for m in messages)
        assert any('time.sleep' in m for m in messages)
        assert any('Refusing' in m for m in messages)

    def test_no_args_stays_in_event_mode(self):
        result = self._run()
        assert result.returncode == 0
        data = json.loads(result.stdout)
        assert data['mode'] == 'event'
        assert data['status'] == 'pass'
        assert data['checks_skipped'] == []

    def test_manual_and_event_modes_use_different_blocking_exit_codes(self):
        """The two modes answer to different contracts, deliberately.

        Manual mode is a plain CLI: non-zero means "issues found", it
        reports on stdout, and README documents `--command 'rm -rf /'` as
        exit 1. Event mode speaks Claude Code's hook protocol, where only
        exit 2 refuses the tool call, the reason has to be on stderr, and
        stdout stays empty. Collapsing the two back into one shape
        silently breaks whichever contract loses.
        """
        same_command = 'rm -rf /'

        manual = self._run('--command', same_command)
        assert manual.returncode == 1
        assert json.loads(manual.stdout)['mode'] == 'manual'
        assert manual.stderr.strip() == ''

        event = subprocess.run(
            [sys.executable, self.HOOK],
            input=json.dumps({
                'hook_event_name': 'PreToolUse',
                'tool_name': 'Bash',
                'tool_input': {'command': same_command},
            }),
            capture_output=True, text=True, timeout=10,
            env={k: v for k, v in os.environ.items()
                 if k not in ('TOOL_NAME', 'TOOL_INPUT')},
        )
        assert event.returncode == BLOCKING_EXIT
        assert 'Refusing' in event.stderr
        assert event.stdout.strip() == ''


class TestDistroOrderingLyrical:
    """Lyrical is a known release and must order, not fall to 'unknown'."""

    def test_lyrical_is_newer_than_humble(self):
        assert _distro_at_least('lyrical', 'humble') is True

    def test_lyrical_is_newer_than_galactic(self):
        assert _distro_at_least('lyrical', 'galactic') is True


class TestStopHookDiagnostics:
    """checks_skipped and severity-tagged log summaries."""

    def _run_main(self, monkeypatch, capsys, workspace):
        import pytest as _pytest
        import skill_stop_hook
        monkeypatch.setenv('SKILL_WORKSPACE', str(workspace))
        with _pytest.raises(SystemExit) as exc_info:
            skill_stop_hook.main()
        return exc_info.value.code, json.loads(capsys.readouterr().out)

    def test_checks_skipped_key_always_present(self, tmp_path,
                                               monkeypatch, capsys):
        monkeypatch.delenv('SKILL_RUNS_LOG', raising=False)
        code, data = self._run_main(monkeypatch, capsys, tmp_path)
        assert code == 0
        assert data['checks_skipped'] == []

    def test_pyyaml_skip_reported_only_with_yaml_in_scope(
            self, tmp_path, monkeypatch, capsys):
        import skill_stop_hook
        monkeypatch.delenv('SKILL_RUNS_LOG', raising=False)
        monkeypatch.setattr(skill_stop_hook, '_HAVE_YAML', False)
        (tmp_path / 'nav2_params.yaml').write_text(
            'bt_navigator:\n  ros__parameters: {}\n', encoding='utf-8')
        code, data = self._run_main(monkeypatch, capsys, tmp_path)
        assert code == 0
        assert data['checks_skipped'] == [
            'nav2_yaml: PyYAML is not installed']

    def test_no_pyyaml_skip_on_empty_workspace(self, tmp_path,
                                               monkeypatch, capsys):
        import skill_stop_hook
        monkeypatch.delenv('SKILL_RUNS_LOG', raising=False)
        monkeypatch.setattr(skill_stop_hook, '_HAVE_YAML', False)
        code, data = self._run_main(monkeypatch, capsys, tmp_path)
        assert code == 0
        # No YAML was in scope, so the lint had nothing to skip.
        assert data['checks_skipped'] == []

    def test_warning_only_run_logs_issue_summaries(self, tmp_path,
                                                   monkeypatch, capsys):
        monkeypatch.setenv('SKILL_RUNS_LOG', '1')
        monkeypatch.setenv('ROS_DISTRO', 'humble')
        (tmp_path / 'nav2_params.yaml').write_text(
            'recoveries_server:\n'
            '  ros__parameters:\n'
            '    recovery_plugins: ["spin"]\n'
            '    spin:\n'
            '      plugin: "nav2_recoveries/Spin"\n',
            encoding='utf-8')
        code, data = self._run_main(monkeypatch, capsys, tmp_path)
        assert code == 0  # warnings never fail the hook
        assert data['issues_count'] == 1
        entry = json.loads((tmp_path / '.skill-runs.log').read_text(
            encoding='utf-8').splitlines()[0])
        # Pre-1.2 field kept for compatibility, empty on warning-only runs;
        # the new field carries the detail.
        assert entry['error_summaries'] == []
        assert len(entry['issue_summaries']) == 1
        assert entry['issue_summaries'][0].startswith('[warning] ')
        assert 'nav2_params.yaml' in entry['issue_summaries'][0]

    def test_issue_summaries_sort_errors_first(self, tmp_path,
                                               monkeypatch, capsys):
        monkeypatch.setenv('SKILL_RUNS_LOG', '1')
        monkeypatch.setenv('ROS_DISTRO', 'humble')
        (tmp_path / 'nav2_params.yaml').write_text(
            'bt_navigator:\n'
            '  ros__parameters:\n'
            '    default_bt_xml_filename: "x.xml"\n',
            encoding='utf-8')
        (tmp_path / 'launch').mkdir()
        (tmp_path / 'launch' / 'bad.launch.py').write_text(
            'def wrong_name():\n    pass\n', encoding='utf-8')
        code, data = self._run_main(monkeypatch, capsys, tmp_path)
        assert code == 1
        entry = json.loads((tmp_path / '.skill-runs.log').read_text(
            encoding='utf-8').splitlines()[0])
        assert entry['issue_summaries'][0].startswith('[error] ')
        assert any(s.startswith('[warning] ')
                   for s in entry['issue_summaries'])


# --- global and the deprecated launch_ros keywords, read from the syntax tree

def _pretool(monkeypatch, tool, tool_input, cwd=None):
    """Issues of one PreToolUse event, run in this process."""
    import io
    import skill_validate_hook
    payload = {'hook_event_name': 'PreToolUse', 'tool_name': tool, 'tool_input': tool_input}
    if cwd is not None:
        payload['cwd'] = str(cwd)
    monkeypatch.setattr(sys, 'stdin', io.StringIO(json.dumps(payload)))
    monkeypatch.delenv('ROS_DISTRO', raising=False)
    return skill_validate_hook._event_mode_issues()[0]


_GLOBAL = 'Global variables break composition'
_FALSE_POSITIVES = {
    'controller_node_name': ('robot.launch.py', 'from launch_ros.actions import Node\n'
                             "Node(executable='x', controller_node_name='cm')\n"),
    'eq': ('robot.launch.py', "from launch_ros.actions import Node\nif node_name == 'x':\n    pass\n"),
    'dict_kwarg': ('robot.launch.py', "from launch_ros.actions import Node\nparams = dict(node_namespace='/a')\n"),
    'local_helper': ('robot.launch.py', 'from launch import LaunchDescription\n\n\ndef Node(**kw):\n'
                     "    return kw\n\n\nNode(node_name='x')\n"),
    'rclpy_node': ('robot_launch.py', "from launch import LaunchDescription\nfrom rclpy.node import Node\n"
                   "Node('x', node_name='y')\n"),
    'docstring_global': ('node.py', 'import rclpy\n\n\ndef publish():\n    """Publish the pose.\n\n'
                         '    global frame: map\n    """\n'),
    'cpp_block_comment': ('node.cpp', '#include <rclcpp/rclcpp.hpp>\n/*\n global frame\n*/\nint x;\n'),
    'global_newline': ('node.py', 'import rclpy\nWORDS = """\nglobal\n    x\n"""\n'),
    'unparsable_fragment': ('node.py', "import rclpy\n'''Frames.\n    global frame is map\n"),
}


class TestAstAntipatterns:
    @pytest.mark.parametrize('case', sorted(_FALSE_POSITIVES))
    def test_no_false_positive(self, monkeypatch, tmp_path, case):
        name, content = _FALSE_POSITIVES[case]
        assert check_content(content, name) == []
        path = tmp_path / name
        assert _pretool(monkeypatch, 'Write', {'file_path': str(path), 'content': content}) == []
        # The same text as an Edit of a file that does not exist: the fragment decides.
        edit = {'file_path': str(path), 'old_string': 'pass', 'new_string': content}
        assert _pretool(monkeypatch, 'Edit', edit) == []

    @pytest.mark.parametrize('content,line', [
        ("from launch_ros.actions import Node\nNode(\n    node_name='talker')\n", 3),
        ("import launch_ros.actions\nlaunch_ros.actions.Node(node_name='talker')\n", 2),
        ("from launch_ros.actions import Node as RosNode\nRosNode(node_name='talker')\n", 2),
        ("from launch_ros.actions import LifecycleNode\nLifecycleNode(node_name='talker')\n", 2),
        ("from launch_ros.actions import *\nComposableNodeContainer(node_name='talker')\n", 2),
        ("Node(node_name='talker')\n", 1),
    ])
    def test_launch_ros_node_keywords_are_reported(self, content, line):
        issues = check_content(content, 'bringup.launch.py')
        assert [(i['line'], i['message']) for i in issues] == [
            (line, 'node_name is deprecated — use name instead')]

    def test_composable_node_name_keywords_are_reported(self):
        # ComposableNode takes name= and namespace= keyword-only with no
        # **kwargs (launch_ros 0.19.14 to 0.29.11), so these raise TypeError.
        content = ("from launch_ros.actions import ComposableNodeContainer\n"
                   "from launch_ros.descriptions import ComposableNode\n"
                   "ComposableNodeContainer(\n"
                   "    name='c', namespace='', package='rclcpp_components', executable='component_container',\n"
                   "    composable_node_descriptions=[ComposableNode(\n"
                   "        package='demo', plugin='demo::Talker', node_name='talker', node_namespace='ns')])\n")
        assert [(i['line'], i['message']) for i in check_content(content, 'bringup.launch.py')] == [
            (6, 'node_name is deprecated — use name instead'),
            (6, 'node_namespace is deprecated — use namespace instead')]

    @pytest.mark.parametrize('kind', ['replace_all', 'overlapping', 'unparsable_file'])
    def test_a_fragment_cut_out_of_a_call_is_read_as_its_keywords(self, monkeypatch, tmp_path, kind):
        (tmp_path / 'package.xml').write_text('<package format="3"><name>demo</name></package>\n')
        path = tmp_path / 'launch' / 'bringup.launch.py'
        path.parent.mkdir()
        text = ("from launch_ros.actions import Node\n"
                "Node(package='demo_nodes_cpp', executable='talker', name='talker', output='screen')\n")
        path.write_text(text + ('def (:\n' if kind == 'unparsable_file' else ''))
        write = {'old_string': "name='talker'", 'new_string': "node_name='talker'"}
        if kind == 'replace_all':
            issues = _pretool(monkeypatch, 'Edit', {'file_path': str(path), **write, 'replace_all': True})
        elif kind == 'overlapping':
            issues = _pretool(monkeypatch, 'MultiEdit', {'file_path': str(path), 'edits': [
                write, {'old_string': "node_name='talker', output", 'new_string': "node_name='talker', foo"}]})
        else:
            issues = _pretool(monkeypatch, 'Edit', {'file_path': str(path), **write})
        # On its own the fragment parses as an assignment. The file as edited
        # shows the call it stands in; without a syntax tree of that file the
        # shape of a keyword cut out of a call decides.
        assert [(i['line'], i['message']) for i in issues] == [(2, 'node_name is deprecated — use name instead')]
        # A keyword the fragment shows in a call is still judged by the call.
        edit = {'file_path': str(path), 'old_string': "name='talker'",
                'new_string': "name=make_name(node_name='talker')", 'replace_all': True}
        assert _pretool(monkeypatch, 'Edit', edit) == []

    # Edit fragments, with the warnings they give when they are checked on
    # their own and when the keyword arguments among them go into a Node call.
    _FRAGMENTS = {
        # Keyword arguments cut out of a call: one `name=value` per line, a
        # comma after each but the last.
        'keyword_lines': ("package='demo_nodes_cpp',\nnode_name='talker',\noutput='screen'\n",
                          ['node_name is deprecated — use name instead']),
        'indented_keyword_lines': ("    package='demo_nodes_cpp',\n    node_name='talker',\n"
                                   "    node_namespace='ns',\n",
                                   ['node_name is deprecated — use name instead',
                                    'node_namespace is deprecated — use namespace instead']),
        # Several on one line, with values Python can assign to, parse as one
        # chained assignment: `output = (out, node_name) = name`.
        'keywords_on_one_line': ("output=out, node_name=name\n",
                                 ['node_name is deprecated — use name instead']),
        'keywords_on_one_line_indented': ("    node_name=name, node_namespace=ns,\n",
                                          ['node_name is deprecated — use name instead',
                                           'node_namespace is deprecated — use namespace instead']),
        'attribute_and_subscript_values': ("node_name=cfg.name, output=names[0], node_namespace=ns\n",
                                           ['node_name is deprecated — use name instead',
                                            'node_namespace is deprecated — use namespace instead']),
        'keyword_line_then_keywords_on_one_line': ("node_name='talker',\nnamespace=ns, output=out\n",
                                                   ['node_name is deprecated — use name instead']),
        'keywords_on_one_line_then_keyword_line': ("package=pkg,\nexecutable=exe, name=name,\n"
                                                   "node_namespace='ns',\n",
                                                   ['node_namespace is deprecated — use namespace instead']),
        # Text that does not parse is left to the pattern.
        'unparsable': ("node_name='talker', output='screen'\n", ['node_name is deprecated — use name instead']),
        # Code whose tree is complete: none of these can be cut out of a call.
        'def_defaults': ("def make_node(node_name='talker', node_namespace=''):\n"
                         "    return Node(package='demo_nodes_cpp', executable='talker',\n"
                         "                name=node_name, namespace=node_namespace)\n", []),
        'def_default': ("def node_args(node_name='talker'):\n    return {'name': node_name}\n", []),
        'lambda_default': ("make = lambda node_namespace='ns': node_namespace\n", []),
        'two_statements': ("node_name = LaunchConfiguration('node_name')\nrobot = node_name\n", []),
        'tuple_statement': ("pair = (1, 2)\nnode_name = 'talker'\n", []),
        'chained_assignment': ("a = node_name = 'x'\n", []),
        # A starred element or a parenthesised tuple cannot come from
        # `k1=v1, k2=v2`; a parenthesised value can.
        'starred_target': ("head = *rest, node_name = values\n", []),
        'parenthesised_tuple_target': ("pair = (first, node_name) = v\n", []),
        'parenthesised_tuple_target_last': ("node_name = (x, y) = z\n", []),
        'parenthesised_value': ("output=(out), node_name=name\n", ['node_name is deprecated — use name instead']),
        'unpacking': ("ns, node_name = 'a', 'b'\n", []),
        'tuple_target_first': ("(ns, node_name) = 'a', 'b'\nother = ns\n", []),
    }

    @pytest.mark.parametrize('kind', ['replace_all', 'unparsable_file'])
    @pytest.mark.parametrize('case', sorted(_FRAGMENTS))
    def test_only_a_fragment_shaped_as_cut_keywords_is_read_as_keywords(self, monkeypatch, tmp_path, kind, case):
        (tmp_path / 'package.xml').write_text('<package format="3"><name>demo</name></package>\n')
        path = tmp_path / 'launch' / 'bringup.launch.py'
        path.parent.mkdir()
        fragment, expected = self._FRAGMENTS[case]
        # A file that parses once edited: keyword arguments stand in a call, code at the module level.
        place = 'Node(\n# helpers\n)\n' if expected else '# helpers\n'
        path.write_text('from launch_ros.actions import Node\n'
                        + ('# helpers\nNode(\n' if kind == 'unparsable_file' else place))
        edit = {'file_path': str(path), 'old_string': '# helpers\n', 'new_string': fragment,
                'replace_all': kind == 'replace_all'}
        assert [i['message'] for i in _pretool(monkeypatch, 'Edit', edit)] == expected
        # The verdict does not depend on whether the file on disk parses.
        assert [i['message'] for i in check_content(fragment, 'bringup.launch.py', fragment=True)] == expected

    @staticmethod
    def _bringup(tmp_path, text):
        (tmp_path / 'package.xml').write_text('<package format="3"><name>demo</name></package>\n')
        path = tmp_path / 'launch' / 'bringup.launch.py'
        path.parent.mkdir()
        path.write_text(text)
        return path

    @staticmethod
    def _lines(issues):
        assert {i['message'] for i in issues} <= {'node_name is deprecated — use name instead'}
        return [i['line'] for i in issues]

    # A statement, an edit of it that writes a deprecated keyword's name, and
    # a later edit within that text. In the file as edited, no launch_ros call
    # takes the keyword.
    _NOT_NODE_KEYWORDS = {
        # nav2_bringup slam_launch.py: nav2_common's HasNodeParams(source_file, node_name).
        'other_call': ("HasNodeParams(source_file=params_file, node_name='slam_toolbox')\n",
                       "source_file=params_file, node_name='slam_toolbox'",
                       "source_file=configured_params, node_name='slam_toolbox'", 'configured', 'yaml'),
        'variable': ("name = LaunchConfiguration('name')\n", "name = LaunchConfiguration('name')\n",
                     "node_name = LaunchConfiguration('name')\n", "('name')", "('robot')"),
        'chained_assignment': ('first = second\n', 'first = second\n', 'node_name = first, node_namespace = second\n',
                               'second', 'third'),
    }

    @pytest.mark.parametrize('kind', ['replace_all', 'overlapping', 'plain'])
    @pytest.mark.parametrize('case', sorted(_NOT_NODE_KEYWORDS))
    def test_a_file_that_parses_as_edited_decides_whose_keyword_it_is(self, monkeypatch, tmp_path, kind, case):
        text, old, new, within, after = self._NOT_NODE_KEYWORDS[case]
        # The deprecated keyword the file already has, on a line no edit writes, stays unreported.
        path = self._bringup(tmp_path, 'from nav2_common.launch import HasNodeParams\n'
                                       'from launch_ros.actions import Node\n'
                                       "Node(executable='kept', node_name='kept')\n" + text)
        edits = [{'old_string': old, 'new_string': new, 'replace_all': kind == 'replace_all'}]
        if kind == 'overlapping':
            edits.append({'old_string': within, 'new_string': after})
        assert _pretool(monkeypatch, 'MultiEdit', {'file_path': str(path), 'edits': edits}) == []
        assert _pretool(monkeypatch, 'Write', {'file_path': str(path), 'content': path.read_text().replace(
            old, new).replace("node_name='kept'", "name='kept'")}) == []

    @pytest.mark.parametrize('ends', ['\r\n', '\n'], ids=['crlf', 'lf'])
    def test_an_edit_is_read_with_either_line_end(self, monkeypatch, tmp_path, ends):
        path = tmp_path / 'n.py'
        text = ('import rclpy\nfrom rclpy.node import Node\n\n\nclass N(Node):\n    def read(self):\n'
                '        value = 1\n        return value\n')
        path.write_bytes(text.replace('\n', ends).encode())
        old = '        value = 1\n        return value\n'
        new = '        value = 1\n\n        global counter\n        counter = value\n'
        issue, = _pretool(monkeypatch, 'Edit', {
            'file_path': str(path), 'old_string': old.replace('\n', ends), 'new_string': new.replace('\n', ends)})
        assert _GLOBAL in issue['message'] and issue['line'] == 9

    def test_replace_all_reports_each_line_it_writes_in_the_edited_file(self, monkeypatch, tmp_path):
        path = self._bringup(tmp_path, 'from launch_ros.actions import Node as RosNode\n'
                                       "RosNode(executable='kept', node_name='kept')\n"
                                       "RosNode(executable='a', name='a')\n"
                                       "RosNode(executable='b',\n        name='a')\n"
                                       "RosNode(executable='c', name='a')\n"
                                       "make_node(name='a')\n")
        write = {'old_string': "name='a'", 'new_string': "node_name='a'", 'replace_all': True}
        assert self._lines(_pretool(monkeypatch, 'Edit', {'file_path': str(path), **write})) == [3, 5, 6]
        # Edits after it move the lines, take one keyword back and cut into another.
        edits = [write, {'old_string': 'as RosNode\n', 'new_string': 'as RosNode\n' + '# moved\n' * 20},
                 {'old_string': "executable='a', node_name", 'new_string': 'name'},
                 {'old_string': "\n        node_name='a')",
                  'new_string': "\n        output='log',\n        node_name='b')"}]
        assert self._lines(_pretool(monkeypatch, 'MultiEdit', {'file_path': str(path), 'edits': edits})) == [26, 27]

    def test_a_keyword_left_by_removing_text_is_reported(self, monkeypatch, tmp_path):
        # The first text removed is the start of the file; the keyword kept on line 4 is not written.
        path = self._bringup(tmp_path, 'old_names = []\nfrom launch_ros.actions import Node\n'
                                       "Node(executable='kept', node_name='kept')\n"
                                       "Node(executable='a', old_node_name='a')\n"
                                       "Node(executable='b',\n     old_node_name='b')\n")
        edits = [{'old_string': 'old_', 'new_string': '', 'replace_all': True},
                 {'old_string': 'import Node\n', 'new_string': 'import Node\n\n'}]
        assert self._lines(_pretool(monkeypatch, 'MultiEdit', {'file_path': str(path), 'edits': edits})) == [5, 7]

    def test_the_names_of_a_file_that_no_longer_parses_are_read_on_disk(self, monkeypatch, tmp_path):
        # The first edit writes a complete call through an alias of the file;
        # the second leaves a bracket open, so the file as edited has no
        # syntax tree. What RosNode is, only the file on disk tells.
        path = self._bringup(tmp_path, 'from launch_ros.actions import Node as RosNode\n'
                                       "nodes = [\n    RosNode(executable='talker', name='talker'),\n]\n")
        edits = [{'old_string': "    RosNode(executable='talker', name='talker'),\n",
                  'new_string': "    RosNode(executable='talker', node_name='talker'),\n"},
                 {'old_string': 'nodes = [\n', 'new_string': 'nodes = [GroupAction([\n'}]
        assert self._lines(_pretool(monkeypatch, 'MultiEdit', {'file_path': str(path), 'edits': edits})) == [3]

    def test_an_alias_that_the_same_edits_import_is_resolved(self, monkeypatch, tmp_path):
        # Only the file as edited tells what RosNode is.
        path = self._bringup(tmp_path, 'from launch_ros.actions import Node\n'
                                       "Node(executable='a', name='n')\nNode(executable='b', name='n')\n")
        edits = [{'old_string': 'import Node\n', 'new_string': 'import Node as RosNode\n'},
                 {'old_string': "name='n'", 'new_string': "node_name='n'", 'replace_all': True},
                 {'old_string': '\nNode(', 'new_string': '\nRosNode(', 'replace_all': True}]
        assert self._lines(_pretool(monkeypatch, 'MultiEdit', {'file_path': str(path), 'edits': edits})) == [2, 3]

    def test_keywords_cut_out_on_one_line_are_reported(self, monkeypatch, tmp_path):
        (tmp_path / 'package.xml').write_text('<package format="3"><name>demo</name></package>\n')
        path = tmp_path / 'launch' / 'bringup.launch.py'
        path.parent.mkdir()
        path.write_text("from launch_ros.actions import Node\nNode(executable='talker', output='log')\n")
        edit = {'file_path': str(path), 'old_string': "output='log'", 'new_string': 'output=out, node_name=name',
                'replace_all': True}
        assert [i['message'] for i in _pretool(monkeypatch, 'Edit', edit)] == [
            'node_name is deprecated — use name instead']

    # Imports of the file an edit fragment goes into, fragments, and the
    # warnings they give where the file has a syntax tree and where it has
    # none (it does not parse, is missing or is too large to read).
    _CALLS = {
        'alias': ('from launch_ros.actions import Node as RosNode\n',
                  "RosNode(package='p', executable='e', node_name='talker')\n", 1, 0),
        'module_attribute': ('from launch_ros import actions\n',
                             "actions.Node(package='p', executable='e', node_name='talker')\n", 1, 0),
        'launch_spelling': ('from launch_ros import actions\n',
                            "launch_ros.actions.Node(package='p', executable='e', node_name='talker')\n", 1, 1),
        'bare_spelling': ('from launch_ros import actions\n',
                          "Node(package='p', executable='e', node_name='talker')\n", 1, 1),
        'builtin': ('from launch_ros.actions import Node\n', "params = dict(node_name='talker')\n", 0, 0),
        'bound_in_fragment': ('from launch_ros.actions import Node\n',
                              "import rclpy\nprobe = rclpy.create_node(node_name='probe')\n", 0, 0),
        'bound_in_file': ('import rclpy\nfrom launch_ros.actions import Node\n',
                          "probe = rclpy.create_node(node_name='probe')\n", 0, 0),
        # Ordinary helpers nothing names as launch_ros: no judgement either way.
        'helper': ('from launch_ros.actions import Node\n', "talker = make_node(node_name='talker')\n", 0, 0),
        'method': ('from launch_ros.actions import Node\n', "talker = cfg.build(node_name='talker')\n", 0, 0),
        'mapping_update': ('from launch_ros.actions import Node\n', "params.update(node_name='talker')\n", 0, 0),
        'namespace': ('from types import SimpleNamespace\n', "ns = SimpleNamespace(node_name='talker')\n", 0, 0),
        'ordered_dict': ('from collections import OrderedDict\n', "kw = OrderedDict(node_name='talker')\n", 0, 0),
    }

    @pytest.mark.parametrize('kind', ['replace_all', 'overlapping', 'unparsable_file', 'no_file', 'oversize_file'])
    @pytest.mark.parametrize('case', sorted(_CALLS))
    def test_a_fragment_resolves_its_calls_with_the_file(self, monkeypatch, tmp_path, kind, case):
        import skill_validate_hook
        header, fragment, parsed, unparsed = self._CALLS[case]
        # A ROS package: the ROS context of an edit to a file that does not exist.
        (tmp_path / 'package.xml').write_text('<package format="3"><name>demo</name>'
                                              '<buildtool_depend>ament_python</buildtool_depend></package>\n')
        path = tmp_path / 'launch' / 'bringup.launch.py'
        path.parent.mkdir()
        tail = {'unparsable_file': 'broken = (\n',
                'oversize_file': '# pad\n' * (skill_validate_hook._EDIT_READ_MAX // 6)}.get(kind, '')
        if kind != 'no_file':
            path.write_text(header + '# helpers\nx = 1\n' + tail)
        if kind == 'overlapping':
            # The second edit rewrites the first one's text: it has no one place.
            issues = _pretool(monkeypatch, 'MultiEdit', {'file_path': str(path), 'edits': [
                {'old_string': '# helpers\n', 'new_string': '# helpers\n' + fragment},
                {'old_string': '# helpers\n', 'new_string': '# actions\n'}]}, cwd=tmp_path)
        else:
            issues = _pretool(monkeypatch, 'Edit', {
                'file_path': str(path), 'old_string': '# helpers\n', 'new_string': fragment,
                'replace_all': kind == 'replace_all'}, cwd=tmp_path)
        expected = parsed if kind in ('replace_all', 'overlapping') else unparsed
        assert [i['message'] for i in issues] == ['node_name is deprecated — use name instead'] * expected

    @pytest.mark.parametrize('parses', [True, False], ids=['as edited', 'only on disk'])
    def test_the_file_is_read_for_its_names_once_per_edit(self, monkeypatch, tmp_path, parses):
        # The calls are resolved with the file's names, which are built once
        # however many fragments and keywords there are, whether the file as
        # edited has a syntax tree or only the file on disk.
        import skill_validate_hook
        (tmp_path / 'package.xml').write_text('<package format="3"><name>demo</name></package>\n')
        path = tmp_path / 'launch' / 'big.launch.py'
        path.parent.mkdir()
        statements = 400
        path.write_text('from launch_ros.actions import Node\n'
                        + ''.join("x%d = Node(package='p', executable='e')\n# slot %d\n" % (k, k)
                                  for k in range(statements)))
        built = []
        init = skill_validate_hook.launch_validator.ImportNames.__init__

        def counting_init(self, tree=None, *args, **kwargs):
            built.append(len(getattr(tree, 'body', ())))
            init(self, tree, *args, **kwargs)

        monkeypatch.setattr(skill_validate_hook.launch_validator.ImportNames, '__init__', counting_init)
        edits = [{'old_string': '# slot %d\n' % k,
                  'new_string': "Node(package='p', executable='e', node_name='n%d', node_namespace='ns')\n" % k,
                  'replace_all': True} for k in range(10)]
        if not parses:
            edits.append({'old_string': '# slot 399\n', 'new_string': 'broken = (\n'})
        issues = _pretool(monkeypatch, 'MultiEdit', {'file_path': str(path), 'edits': edits}, cwd=tmp_path)
        assert len(issues) == 20
        assert len([size for size in built if size >= statements]) == 1

    def test_global_statements_are_reported_where_python_has_them(self):
        source = 'import rclpy\nglobal a\n\n\ndef f():\n    global b, c\n    x = "global d"\n'
        assert [i['line'] for i in check_content(source, 'node.py')] == [2, 6]
        # An indented fragment is dedented before it is parsed.
        assert [i['line'] for i in check_content('    global state\n    state = 1\n', 'node.py')] == [1]
        # Text that does not parse: one line in statement form.
        broken = 'def f(:\n    global state  # shared\n    global\n    other\n'
        assert [i['line'] for i in check_content(broken, 'node.py')] == [2]

    def test_without_the_resolver_the_narrow_pattern_decides(self, monkeypatch, tmp_path):
        import skill_validate_hook
        monkeypatch.setattr(skill_validate_hook, 'launch_validator', None)
        source = "Node(node_name='a', controller_node_name='b')\nif node_name == 1:\n    pass\n"
        assert [i['line'] for i in check_content(source, 'bringup.launch.py')] == [1]
        path = tmp_path / 'bringup.launch.py'
        path.write_text('from launch_ros.actions import Node\nNode(executable="x")\n')
        edit = {'file_path': str(path), 'old_string': 'executable="x"', 'new_string': 'node_name="x"'}
        applied = skill_validate_hook._apply_edits(str(path), [edit])
        assert applied is not None
        assert skill_validate_hook.edit_antipatterns(str(path), applied) == ([], False)

    def test_edit_reports_only_changed_lines(self, monkeypatch, tmp_path):
        lines = ['import rclpy', '']
        while len(lines) < 206:
            n = len(lines) + 1
            lines.append(f'def f{n}():' if n % 4 == 3 else f'    v{n} = {n}')
        lines[9] = '    global x'      # line 10: already in the file
        path = tmp_path / 'node.py'
        path.write_text('\n'.join(lines) + '\n')
        assert lines[49] == '    v50 = 50'
        edit = {'file_path': str(path), 'old_string': '    v50 = 50\n', 'new_string': '    global y\n'}
        issues = [i for i in _pretool(monkeypatch, 'Edit', edit) if _GLOBAL in i['message']]
        assert [(i['file'], i['line']) for i in issues] == [(str(path), 50)]
        # MultiEdit: an edit above shifts the lines of the one below.
        multi = {'file_path': str(path), 'edits': [
            {'old_string': '    v6 = 6\n', 'new_string': '    v6 = 6\n    v6b = 6\n    v6c = 6\n'},
            {'old_string': '    v50 = 50\n', 'new_string': '    global y\n'}]}
        issues = [i for i in _pretool(monkeypatch, 'MultiEdit', multi) if _GLOBAL in i['message']]
        assert [i['line'] for i in issues] == [52]

    def test_an_edit_that_cannot_be_rebuilt_checks_the_fragment(self, monkeypatch, tmp_path):
        path = tmp_path / 'node.py'
        path.write_text('import rclpy\nx = 1\nx = 1\n')
        for edit in ({'old_string': 'x = 1\n', 'new_string': 'global x\n'},          # not unique
                     {'old_string': 'missing', 'new_string': 'global x\n'}):         # not there
            issues = _pretool(monkeypatch, 'Edit', {'file_path': str(path), **edit})
            # The fragment has no place in the file: line 0, the file-level line.
            assert [i['line'] for i in issues if _GLOBAL in i['message']] == [0]
        # replace_all applies, and the file as edited shows both lines it writes.
        edit = {'old_string': 'x = 1\n', 'new_string': 'global x\n', 'replace_all': True}
        issues = _pretool(monkeypatch, 'Edit', {'file_path': str(path), **edit})
        assert [i['line'] for i in issues if _GLOBAL in i['message']] == [2, 3]
        # The rebuilt file does not parse: the fragment is checked on its own.
        edit = {'old_string': 'import rclpy\n', 'new_string': 'import rclpy\nglobal y\ndef (:\n'}
        issues = _pretool(monkeypatch, 'Edit', {'file_path': str(path), **edit})
        assert [i['line'] for i in issues if _GLOBAL in i['message']] == [2]

    @pytest.mark.no_cover
    def test_a_one_mebibyte_edit_stays_within_the_hook_time(self, monkeypatch, tmp_path):
        body = ''.join(f'def f{i}():\n    return {i}\n\n\n' for i in range(40000))
        path = tmp_path / 'big.py'
        path.write_text('import rclpy\n' + body[:1024 * 1024 - 200] + '\nMARK = 1\n')
        assert path.stat().st_size <= 1024 * 1024
        used = cpu_clock()
        issues = _pretool(monkeypatch, 'Edit', {'file_path': str(path), 'old_string': 'MARK = 1',
                                                'new_string': 'def g():\n    global MARK'})
        assert used() < 4
        assert [i['message'] for i in issues if _GLOBAL in i['message']]
        # Every function of the file rewritten, then one line within them. The
        # edited file is read as a whole up to the same size, else the fragment.
        for size, line in ((1024 * 1024 - 40000, 31), (1024 * 1024 - 200, 0)):
            path.write_text('import rclpy\n' + body[:size] + '\nMARK = 1\n')
            used = cpu_clock()
            issues = _pretool(monkeypatch, 'MultiEdit', {'file_path': str(path), 'edits': [
                {'old_string': 'return ', 'new_string': 'return +', 'replace_all': True},
                {'old_string': '    return +7\n', 'new_string': '    global seven\n    return seven\n'}]})
            assert used() < 4
            assert [i['line'] for i in issues if _GLOBAL in i['message']] == [line]
        missing = _pretool(monkeypatch, 'Edit', {'file_path': str(path), 'old_string': 'absent',
                                                 'new_string': 'global y'})
        assert [i['line'] for i in missing if _GLOBAL in i['message']] == [0]
