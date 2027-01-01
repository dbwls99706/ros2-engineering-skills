"""Tests for skill_workspace_hook.py - the report on a whole ROS 2 workspace."""

import collections
import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import claude_hook
from scripts import create_package
from scripts import skill_workspace_hook as hook
from tests.test_workspace_checks import LAUNCH, make_package
from tests.timing import cpu_clock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'scripts' / 'skill_workspace_hook.py'
BROKEN_LAUNCH = LAUNCH.replace("executable='driver'", "executable='other'")


def run_hook(payload=None, **environment):
    """Run the hook as the adapter does and return (report, completed process)."""
    env = {key: value for key, value in os.environ.items()
           if key not in ('SKILL_WORKSPACE', 'CLAUDE_PROJECT_DIR')}
    env.update(environment)
    done = subprocess.run(
        [sys.executable, '-B', str(SCRIPT)], input='' if payload is None else json.dumps(payload),
        capture_output=True, text=True, env=env, timeout=30)
    return json.loads(done.stdout), done


def discovered(root):
    from scripts import workspace_checks
    return workspace_checks.find_packages(root)


@pytest.fixture
def workspace(tmp_path):
    """One package whose launch file starts an executable that does not exist."""
    root = tmp_path / 'ws'
    make_package(root / 'src', installed=(), files={'launch/demo.launch.py': BROKEN_LAUNCH})
    return root


class TestReport:
    def test_findings_are_reported_in_the_hook_schema(self, workspace):
        report, done = run_hook({'cwd': str(workspace)})
        assert done.returncode == 0 and done.stderr == ''
        assert set(report) == {'hook', 'version', 'bundle_version', 'root', 'packages', 'issues_count', 'issues',
                               'checks_skipped', 'notes', 'workspaces', 'not_searched', 'left_out', 'package_state',
                               'status'}
        skill = (ROOT / 'SKILL.md').read_text(encoding='utf-8')
        assert f'version: "{report["bundle_version"]}"' in skill
        assert report['root'] == os.path.realpath(workspace)
        assert report['notes'] == [] and report['workspaces'] == ['.'] and report['not_searched'] == []
        assert report['left_out'] == []
        assert report['package_state'] == [{
            'package': 'demo', 'path': 'src/demo', 'tests': None, 'workspace': '.', 'same_name': [],
            'fingerprint': report['package_state'][0]['fingerprint']}]
        assert report['hook'] == 'ros2-engineering-skills:workspace'
        assert report['packages'] == 1 and report['status'] == 'fail'
        assert report['issues_count'] == len(report['issues']) == 2
        assert [issue['check'] for issue in report['issues']] == ['launch-executable', 'install-rules']
        assert all(set(issue) == {'file', 'line', 'severity', 'check', 'message', 'external'}
                   for issue in report['issues'])
        assert [issue['external'] for issue in report['issues']] == [False, False]

    def test_errors_never_change_the_exit_status(self, workspace):
        report, done = run_hook(SKILL_WORKSPACE=str(workspace))
        assert report['status'] == 'fail' and done.returncode == 0

    def test_warnings_alone_are_a_pass(self, tmp_path):
        make_package(tmp_path, installed=(), files={'launch/demo.launch.py': LAUNCH})
        report, _done = run_hook(SKILL_WORKSPACE=str(tmp_path))
        assert report['status'] == 'pass' and report['issues_count'] == 1

    def test_directory_without_a_package_is_empty(self, tmp_path):
        (tmp_path / 'main.py').write_text('import rclpy\nnode.create_publisher(String, "x")\n')
        report, done = run_hook({'cwd': str(tmp_path)})
        assert done.returncode == 0
        assert (report['packages'], report['issues'], report['checks_skipped'], report['status']) == (
            0, [], [], 'pass')

    def test_nothing_is_written_into_the_workspace(self, workspace):
        before = sorted(str(path) for path in workspace.rglob('*'))
        run_hook({'cwd': str(workspace)})
        assert sorted(str(path) for path in workspace.rglob('*')) == before


class TestPackageNames:
    def test_the_path_in_the_workspace_is_what_a_finding_carries(self, tmp_path):
        package = make_package(tmp_path / 'src', installed=(), files={'launch/demo.launch.py': BROKEN_LAUNCH})
        package.rename(package.with_name('demo_checkout'))
        make_package(tmp_path / 'src', name='arm')
        issues, _skipped, names = hook.survey(str(tmp_path))
        assert names == ['arm', 'demo_checkout']
        assert {'/'.join(issue['file'].split('/')[:2]) for issue in issues} == {'src/demo_checkout'}

    def test_directory_without_packages(self, tmp_path):
        assert hook.survey(str(tmp_path)) == ([], [], [])


class TestTooBroad:
    def test_home_directory_is_not_walked(self, workspace, monkeypatch):
        monkeypatch.setenv('HOME', str(workspace))
        assert hook.collect(str(workspace)) == ([], [], 0)
        monkeypatch.setenv('HOME', str(workspace.parent))
        assert hook.collect(str(workspace))[2] == 1

    def test_home_directory_through_a_symlink_is_not_walked(self, workspace, monkeypatch):
        link = workspace.parent / 'link'
        link.symlink_to(workspace)
        monkeypatch.setenv('HOME', str(workspace))
        assert hook.collect(str(link)) == ([], [], 0)

    def test_filesystem_root_is_not_walked(self, monkeypatch):
        def refuse(*_args, **_kwargs):
            raise AssertionError('the filesystem root must not be searched')

        monkeypatch.setattr(os, 'walk', refuse)
        assert hook.collect(os.sep) == ([], [], 0)


class TestWorkspaceResolution:
    def stdin(self, monkeypatch, text):
        monkeypatch.setattr(sys, 'stdin', io.StringIO(text))

    def test_explicit_workspace_wins(self, tmp_path, monkeypatch):
        monkeypatch.setenv('SKILL_WORKSPACE', str(tmp_path / 'explicit'))
        monkeypatch.setenv('CLAUDE_PROJECT_DIR', str(tmp_path))
        self.stdin(monkeypatch, json.dumps({'cwd': str(tmp_path)}))
        assert hook._resolve_workspace() == str(tmp_path / 'explicit')

    def test_payload_directory_comes_before_the_project_directory(self, tmp_path, monkeypatch):
        (tmp_path / 'cwd').mkdir()
        monkeypatch.delenv('SKILL_WORKSPACE', raising=False)
        monkeypatch.setenv('CLAUDE_PROJECT_DIR', str(tmp_path))
        self.stdin(monkeypatch, json.dumps({'cwd': str(tmp_path / 'cwd')}))
        assert hook._resolve_workspace() == str(tmp_path / 'cwd')

    @pytest.mark.parametrize('text', [
        '', '   ', 'not json', '[]', '"text"', '{"cwd": 5}', '{"cwd": null}', '{}',
        '{"cwd": "/no/such/directory/anywhere"}', '[' * 100000])
    def test_unusable_input_falls_back_to_the_project_directory(self, tmp_path, monkeypatch, text):
        monkeypatch.delenv('SKILL_WORKSPACE', raising=False)
        monkeypatch.setenv('CLAUDE_PROJECT_DIR', str(tmp_path))
        self.stdin(monkeypatch, text)
        assert hook._resolve_workspace() == str(tmp_path)

    @pytest.mark.parametrize('project', [None, '', '/no/such/directory/anywhere'])
    def test_last_resort_is_the_current_directory(self, tmp_path, monkeypatch, project):
        monkeypatch.delenv('SKILL_WORKSPACE', raising=False)
        if project is None:
            monkeypatch.delenv('CLAUDE_PROJECT_DIR', raising=False)
        else:
            monkeypatch.setenv('CLAUDE_PROJECT_DIR', project)
        monkeypatch.chdir(tmp_path)
        self.stdin(monkeypatch, '{"cwd": 5}')
        assert hook._resolve_workspace() == os.getcwd()

    def test_terminal_input_is_not_read(self, tmp_path, monkeypatch):
        terminal = SimpleNamespace(isatty=lambda: True, read=lambda: pytest.fail('stdin was read'))
        monkeypatch.setattr(sys, 'stdin', terminal)
        monkeypatch.delenv('SKILL_WORKSPACE', raising=False)
        monkeypatch.setenv('CLAUDE_PROJECT_DIR', str(tmp_path))
        assert hook._resolve_workspace() == str(tmp_path)

    def test_bad_input_still_produces_a_report(self, tmp_path):
        done = subprocess.run([sys.executable, '-B', str(SCRIPT)], input='{broken', capture_output=True,
                              text=True, cwd=tmp_path, timeout=30,
                              env={k: v for k, v in os.environ.items()
                                   if k not in ('SKILL_WORKSPACE', 'CLAUDE_PROJECT_DIR')})
        assert done.returncode == 0
        assert json.loads(done.stdout)['issues'] == []


class TestLaunchFindings:
    def test_launch_errors_are_included(self, tmp_path):
        text = LAUNCH.replace("output='screen'", "condition=IfCondition('use_rviz')")
        make_package(tmp_path, installed=('launch',), files={'launch/demo.launch.py': text})
        issues, _skipped, _count = hook.collect(str(tmp_path))
        issue, = issues
        assert (issue['check'], issue['severity'], issue['file']) == (
            'launch', 'error', 'demo/launch/demo.launch.py')
        assert "LaunchConfiguration('use_rviz')" in issue['message']

    def test_launch_style_warnings_are_left_out(self, tmp_path):
        text = LAUNCH.replace(", output='screen'", '')
        make_package(tmp_path, installed=('launch',), files={'launch/demo.launch.py': text})
        sys.path.insert(0, str(ROOT / 'scripts'))
        try:
            import launch_validator
        finally:
            sys.path.pop(0)
        direct = launch_validator.validate_file(str(tmp_path / 'demo' / 'launch' / 'demo.launch.py'))
        assert direct and all(issue.severity != 'error' for issue in direct)
        assert hook.collect(str(tmp_path)) == ([], [], 1)

    @pytest.mark.parametrize('relative', [
        'launch/__init__.py', 'launch/helpers.py', 'launch/test_motions.py', 'demo/launch/rewritten_yaml.py'])
    def test_other_python_files_in_a_launch_directory_are_not_launch_files(self, tmp_path, relative):
        # A helper module, a node script or a Python package called launch
        # has no generate_launch_description, and that is not a defect.
        make_package(tmp_path, installed=('launch',), files={
            'launch/demo.launch.py': LAUNCH, relative: 'import os\n\n\ndef main():\n    return os.getcwd()\n'})
        assert hook.collect(str(tmp_path)) == ([], [], 1)

    @pytest.mark.parametrize('relative,text', [
        ('launch/demo.launch.py', 'import os\n'),
        ('launch/bringup.py', 'def generate_launch_description(:\n'),
    ])
    def test_a_launch_description_that_is_broken_is_reported(self, tmp_path, relative, text):
        make_package(tmp_path, installed=('launch',), files={relative: text})
        issues, _skipped, _count = hook.collect(str(tmp_path))
        assert [(issue['check'], issue['severity']) for issue in issues] == [('launch', 'error')]

    def test_unreadable_file_in_a_launch_directory_is_left_alone(self, tmp_path):
        package = make_package(tmp_path, installed=('launch',), files={'launch/demo.launch.py': LAUNCH})
        (package / 'launch' / 'blob.py').write_bytes(b'\xff\xfe\x00')
        assert hook.collect(str(tmp_path)) == ([], [
            '1 file could not be read or parsed, so what it declares was not checked: '
            'demo/launch/blob.py (not valid UTF-8)'], 1)

    def test_errors_come_first(self, workspace):
        issues, _skipped, _count = hook.collect(str(workspace))
        assert [issue['severity'] for issue in issues] == ['error', 'warning']

    def test_import_path_is_left_as_it_was(self, workspace):
        before = list(sys.path)
        hook.collect(str(workspace))
        assert sys.path == before


class TestLimits:
    def test_findings_past_the_cap_are_counted_not_dropped_silently(self, workspace, monkeypatch, capsys):
        monkeypatch.setattr(hook, 'MAX_ISSUES', 1)
        monkeypatch.setenv('SKILL_WORKSPACE', str(workspace))
        hook.main()
        report = json.loads(capsys.readouterr().out)
        assert report['issues_count'] == 1 and report['issues'][0]['severity'] == 'error'
        assert report['checks_skipped'] == ['1 further findings are not listed']

    def test_expired_deadline_is_reported_as_a_partial_check(self, workspace):
        issues, skipped, count = hook.collect(str(workspace), deadline=time.monotonic() - 1)
        assert (issues, count) == ([], 0)
        assert skipped == ['time limit reached while looking for packages: the directory tree was '
                           'only partly searched']

    def test_deadline_reached_during_launch_validation_is_reported(self, workspace, monkeypatch):
        # The workspace checks finish; the clock then jumps past the deadline.
        monkeypatch.setattr(hook, 'time', SimpleNamespace(monotonic=lambda: float('inf')))
        issues, skipped, count = hook.collect(str(workspace), deadline=time.monotonic() + 3600)
        assert count == 1 and len(issues) == 2
        assert skipped == ['time limit reached: not every launch file was validated']

    def test_main_runs_under_the_time_limit(self, workspace, monkeypatch, capsys):
        seen = []

        def survey(path, deadline=None, scope=None, record=None):
            seen.append(deadline - time.monotonic())
            listed = SimpleNamespace(truncated=True, unlisted=False, name='demo', root=workspace / 'src' / 'demo',
                                     base=workspace, unit=workspace)
            return [], ['time limit reached: 1 of 2 packages were checked'], [listed, listed]

        monkeypatch.setattr(hook, '_survey', survey)
        monkeypatch.setenv('SKILL_WORKSPACE', str(workspace))
        hook.main()
        report = json.loads(capsys.readouterr().out)
        assert 0 < seen[0] <= hook.TIME_LIMIT
        assert report['checks_skipped'] == ['time limit reached: 1 of 2 packages were checked']
        assert report['status'] == 'pass' and report['packages'] == 2

    def test_finding_the_workspace_counts_against_the_time_limit(self, workspace, monkeypatch, capsys):
        seen = []
        monkeypatch.setattr(hook, '_resolve_workspace', lambda _payload: time.sleep(0.5) or str(workspace))
        monkeypatch.setattr(hook, '_survey', lambda path, deadline=None, scope=None, record=None: (
            seen.append(deadline - time.monotonic()) or ([], [], [])))
        hook.main()
        assert json.loads(capsys.readouterr().out)['packages'] == 0
        assert 0 < seen[0] <= hook.TIME_LIMIT - 0.5

    def test_time_limit_fits_inside_the_adapter_and_client_timeouts(self):
        config = json.loads((ROOT / 'hooks' / 'hooks.json').read_text(encoding='utf-8'))
        start = config['hooks']['SessionStart'][0]['hooks'][0]['timeout']
        stop = config['hooks']['Stop'][0]['hooks'][0]['timeout']
        # Stop runs the workspace report and then the changed-file check, 12 seconds each.
        assert hook.TIME_LIMIT < 12 < start and 2 * 12 < stop
        # The report made at the emergency deadline still has time to be written.
        assert hook.TIME_LIMIT + hook.GRACE <= 12 - 2
        assert 'timeout=8 if event == \'PreToolUse\' else 12' in Path(claude_hook.__file__).read_text()


class TestGeneratedPackages:
    @pytest.mark.parametrize('arguments', [
        ('--type', 'python'), ('--type', 'python', '--lifecycle'),
        ('--type', 'python', '--lifecycle', '--robots', '2', '--sros2'),
        ('--type', 'cpp'), ('--type', 'cpp', '--component', '--robots', '2'),
        ('--type', 'cpp', '--component', '--robots', '2', '--sros2'),
        ('--type', 'interfaces'), ('--type', 'hardware_interface')])
    def test_a_package_from_the_generator_has_no_findings(self, tmp_path, arguments):
        done = subprocess.run(
            [sys.executable, '-B', str(ROOT / 'scripts' / 'create_package.py'), 'generated', *arguments,
             '--dest', str(tmp_path / 'src')], capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        assert hook.collect(str(tmp_path)) == ([], [], 1)

    def test_the_generator_and_the_hook_know_the_same_lint_tests(self):
        """Both scripts have to run alone, so each has its own list."""
        assert create_package._LINT_TEST_FILES == hook.LINT_TESTS

    @pytest.mark.parametrize('lifecycle', [False, True])
    @pytest.mark.parametrize('name', ['copyright', 'pep257', 'mypy', 'xmllint', 'demo'])
    def test_the_node_test_of_a_generated_package_is_found(self, tmp_path, name, lifecycle):
        """Also when the package has the name of a lint test."""
        create_package.create_python_package(name, tmp_path / 'src', lifecycle=lifecycle)
        state, = hook.package_states(str(tmp_path))
        assert (state['package'], state['tests']) == (name, f'src/{name}/test')


class TestParameterYaml:
    def test_unquoted_invalid_date_keeps_hook_json(self, tmp_path):
        # An unquoted 2026-02-30 is text to rcl; PyYAML's default loader fails to build it as a date.
        launch = ("import os\nfrom launch import LaunchDescription\nfrom launch_ros.actions import Node\n"
                  "share = '/opt/demo/share/demo'\n\ndef generate_launch_description():\n"
                  "    return LaunchDescription([Node(package='demo', executable='driver', name='driver', "
                  "parameters=[os.path.join(share, 'config', 'params.yaml')])])\n")
        make_package(tmp_path / 'src', files={
            'launch/demo.launch.py': launch,
            'config/params.yaml': 'driver:\n  ros__parameters:\n    stamp: 2026-02-30\n'})
        report, done = run_hook(SKILL_WORKSPACE=str(tmp_path))
        assert done.returncode == 0 and 'Traceback' not in done.stderr
        issue, = report['issues']
        assert issue['check'] == 'parameter-name' and "sets 'stamp'" in issue['message'] and issue['line'] == 3
        assert report['checks_skipped'] == [] and report['notes'] == []


class TestPackageStates:
    def test_fingerprint_follows_the_files_and_reads_nothing_else(self, workspace):
        before, = hook.package_states(str(workspace))
        assert before['package'] == 'demo' and before['path'] == 'src/demo' and len(before['fingerprint']) == 24
        assert hook.package_states(str(workspace)) == [before]
        driver = workspace / 'src' / 'demo' / 'demo' / 'driver.py'
        driver.write_text(driver.read_text() + '\n# changed\n')
        after, = hook.package_states(str(workspace))
        assert after['fingerprint'] != before['fingerprint']
        (workspace / 'src' / 'demo' / '__pycache__').mkdir()
        (workspace / 'src' / 'demo' / '__pycache__' / 'driver.pyc').write_bytes(b'x')
        assert hook.package_states(str(workspace)) == [after]

    @pytest.mark.parametrize('files,expected', [
        ({'test/test_driver.py': 'def test_it():\n    pass\n'}, 'src/demo/test'),
        ({'tests/driver_test.py': 'def test_it():\n    pass\n'}, 'src/demo/tests'),
        ({'test/test_flake8.py': '', 'test/test_copyright.py': '', 'test/test_pep257.py': ''}, None),
        ({'test/helpers.py': '', 'test/data/test_values.py': ''}, None),
        ({'demo/test_driver.py': 'def test_it():\n    pass\n'}, None),
    ])
    def test_own_tests_are_found_and_lint_tests_are_not(self, tmp_path, files, expected):
        make_package(tmp_path / 'src', files=files)
        state, = hook.package_states(str(tmp_path))
        assert state['tests'] == expected

    def test_a_home_directory_has_no_states(self, monkeypatch, tmp_path):
        make_package(tmp_path / 'src')
        monkeypatch.setenv('HOME', str(tmp_path))
        assert hook.package_states(str(tmp_path)) == []

    def test_past_the_time_limit_no_state_is_reported(self, workspace, monkeypatch, capsys):
        monkeypatch.setenv('SKILL_WORKSPACE', str(workspace))
        monkeypatch.setattr(hook, 'TIME_LIMIT', -1.0)
        hook.main()
        assert json.loads(capsys.readouterr().out)['package_state'] == []


class TestScope:
    def archive(self, root, copies):
        for number in range(copies):
            make_package(root / 'artifacts' / f'run_{number:03d}', name='demo')

    def test_the_exclusion_variable_keeps_a_directory_out(self, workspace):
        self.archive(workspace, 2)
        report, _done = run_hook({'cwd': str(workspace)})
        assert report['packages'] == 3 and any('is used by 3 directories' in note
                                               for note in report['checks_skipped'])
        both = os.pathsep.join(['artifacts', 'nothing/here'])
        report, _done = run_hook({'cwd': str(workspace)}, ROS2_SKILL_WORKSPACE_EXCLUDE=both)
        assert report['packages'] == 1 and report['checks_skipped'] == []
        assert [state['path'] for state in report['package_state']] == ['src/demo']

    def test_an_archive_past_the_package_limit_does_not_hide_the_sources(self, workspace, monkeypatch, capsys):
        workspace_checks = hook._modules()[0]  # the module the hook imports
        self.archive(workspace, 4)
        monkeypatch.setattr(workspace_checks, 'MAX_PACKAGES', 2)
        monkeypatch.setenv('SKILL_WORKSPACE', str(workspace))
        monkeypatch.delenv('ROS2_SKILL_WORKSPACE_EXCLUDE', raising=False)
        hook.main()
        report = json.loads(capsys.readouterr().out)
        assert [issue['file'] for issue in report['issues'] if issue['severity'] == 'error'] == [
            'src/demo/launch/demo.launch.py']
        assert any(note.startswith('more than 2 packages') and 'in artifacts/' in note
                   for note in report['checks_skipped'])
        assert 'src/demo' in [state['path'] for state in report['package_state']]

    def test_the_states_come_from_the_packages_the_survey_found(self, workspace, monkeypatch, capsys):
        workspace_checks = hook._modules()[0]
        calls = []
        original = workspace_checks._discover
        monkeypatch.setattr(workspace_checks, '_discover',
                            lambda *args, **kwargs: calls.append(1) or original(*args, **kwargs))
        monkeypatch.setenv('SKILL_WORKSPACE', str(workspace))
        hook.main()
        assert len(calls) == 1 and json.loads(capsys.readouterr().out)['package_state']

    def test_a_package_not_listed_whole_has_no_state(self, workspace):
        listed, = discovered(workspace)
        cut = SimpleNamespace(**{**vars(listed), 'truncated': True})
        unlisted = SimpleNamespace(**{**vars(listed), 'unlisted': True})
        assert hook._states([cut, unlisted], str(workspace))[0] == []
        assert len(hook._states([listed], str(workspace))[0]) == 1

    def test_states_that_the_time_left_out_are_counted(self, workspace, monkeypatch):
        listed, = discovered(workspace)
        assert hook._states([listed, listed], str(workspace), deadline=time.monotonic() - 1) == ([], 2)

    def test_a_package_at_the_workspace_root_has_the_path_dot(self, tmp_path):
        make_package(tmp_path, name='solo', files={'test/test_solo.py': 'def test_it():\n    pass\n'})
        state, = hook.package_states(str(tmp_path / 'solo'))
        assert state['path'] == '.' and state['tests'] == 'test'


class TestVersions:
    def test_bundle_version_comes_from_the_skill_file(self):
        from scripts import hook_contract
        skill = (ROOT / 'SKILL.md').read_text(encoding='utf-8')
        assert f'  version: "{hook_contract.bundle_version()}"' in skill

    @pytest.mark.parametrize('skill,plugin,expected', [
        ('---\nname: x\nmetadata:\n  author: a\n  version: "2.3.4"\n---\nbody\n', None, '2.3.4'),
        ("---\nmetadata:\n  version: 2.3.4  # released\n---\n", None, '2.3.4'),
        ('---\nversion: "9.9.9"\n---\n', {'version': '1.2.3'}, '1.2.3'),
        ('no front matter\n', {'version': '1.2.3'}, '1.2.3'),
        ('---\nmetadata:\n  version: "latest"\n---\n', {'version': 'v1'}, None),
        (None, {'name': 'x'}, None),
        (None, None, None),
        (b'\xff\xfe', '[1, 2]', None),
    ])
    def test_bundle_version_never_fails(self, tmp_path, skill, plugin, expected):
        from scripts import hook_contract
        if isinstance(skill, bytes):
            (tmp_path / 'SKILL.md').write_bytes(skill)
        elif skill is not None:
            (tmp_path / 'SKILL.md').write_text(skill, encoding='utf-8')
        if plugin is not None:
            (tmp_path / '.claude-plugin').mkdir()
            text = plugin if isinstance(plugin, str) else json.dumps(plugin)
            (tmp_path / '.claude-plugin' / 'plugin.json').write_text(text, encoding='utf-8')
        assert hook_contract.bundle_version(tmp_path) == expected

    @pytest.mark.parametrize('block,expected', [
        ("metadata:\n  version: '2.3.4'\n", '2.3.4'),
        ('metadata:\n    author: a\n\n    # version: "9.9.9"\n    version: "2.3.4"   # released\n', '2.3.4'),
        ('metadata:  # facts\n  version : 2.3.4\n', '2.3.4'),
        ('"metadata":\n  "version": 2.3.4\n', '2.3.4'),
        ("'metadata':\n  'version': 2.3.4\n", '2.3.4'),
        ('metadata:\n  note: "a\n  version: 9.9.9"\n  version: 2.3.4\n', '2.3.4'),
        ('metadata:\n  note: |\n    version: 9.9.9\n  version: 2.3.4\n', '2.3.4'),
        ('metadata:\n  tags: [a,\n  b]\n  inner:\n    version: 9.9.9\n  version: 2.3.4\n', '2.3.4'),
        ('metadata:\n  list:\n  - version: 9.9.9\n  version: 2.3.4\nversion: 9.9.9\n', '2.3.4'),
        ('description: "a\n\n  metadata:\n    version: 9.9.9"\nmetadata:\n  version: 2.3.4\n', '2.3.4'),
        # what is not certain, or is no version, is not given
        ('metadata: {version: 2.3.4}\n', None),
        ('metadata:\n  version: !!str 2.3.4\n', None),
        ('metadata:\n  version:\n    2.3.4\n', None),
        ('metadata:\n  version: 2.3.4\n    beta\n', None),
        ('metadata:\n  version: 2.3.4-rc1\n', None),
        ('metadata:\n  version: 2.3.4#a\n', None),
        ('metadata:\n  inner:\n    version: 9.9.9\n', None),
        ('metadata:\n  note: "a\n  version: 9.9.9"\n', None),
        ('metadata:\n  note: "a\n  version: 9.9.9"\n  version: !!str 2.3.4\n', None),
        ('metadata:\n  note: "a\n  version: 9.9.9"\n  version: >-\n    2.3.4\n', None),
        ('metadata:\n  note: "a\n  version: 9.9.9"\n  version: &v 2.3.4\n', None),
        ('metadata:\n  note: "a\n  version: 9.9.9"\n  version:\n    2.3.4\n', None),
        ('metadata:\n  version: 1.1.1\n  version: 2.3.4\n', None),
        ('metadata:\n  version: 1.1.1\nmetadata:\n  version: 2.3.4\n', None),
        ('metadata:\n  version: 1.1.1\n  "versio\\x6e": 2.3.4\n', None),
    ])
    def test_the_version_is_read_as_yaml_gives_it(self, tmp_path, block, expected):
        from scripts import hook_contract
        for end in ('\n', '\r\n'):
            text = ('---\nname: x\n' + block + '---\nbody\n').replace('\n', end)
            (tmp_path / 'SKILL.md').write_bytes(text.encode())
            assert hook_contract.bundle_version(tmp_path) == expected
        yaml = pytest.importorskip('yaml')
        if expected is not None:
            assert str(yaml.safe_load(block)['metadata']['version']) == expected

    @pytest.mark.no_cover
    def test_a_long_front_matter_is_read_in_a_moment(self):
        from scripts import hook_contract
        for line in ('  note: "a\n', '  [[[ "\n', '  a b c d\n', "  k: 'x\n", '  - - - x: |\n', '\t \n'):
            used = cpu_clock()
            hook_contract._metadata_version('metadata:\n' + line * 4000 + '  version: 1.2.3\n')
            assert used() < 2, line

    def test_every_hook_reports_both_versions(self, workspace, tmp_path):
        from scripts import hook_contract
        report, _done = run_hook({'cwd': str(workspace)})
        assert (report['version'], report['bundle_version']) == (
            hook_contract.CONTRACT_VERSION, hook_contract.bundle_version())
        for script, payload in (
                ('skill_validate_hook.py', {'hook_event_name': 'PreToolUse', 'tool_name': 'Write',
                                            'tool_input': {'file_path': str(tmp_path / 'a.py'), 'content': ''}}),
                ('skill_stop_hook.py', {'hook_event_name': 'Stop', 'cwd': str(tmp_path)})):
            done = subprocess.run([sys.executable, '-B', str(ROOT / 'scripts' / script)],
                                  input=json.dumps(payload), capture_output=True, text=True, timeout=30,
                                  env={**os.environ, 'SKILL_WORKSPACE': str(tmp_path)})
            report = json.loads(done.stdout)
            assert (report['version'], report['bundle_version']) == (
                hook_contract.CONTRACT_VERSION, hook_contract.bundle_version()), script

    @pytest.mark.parametrize('notes,partial', [
        ([], False),
        (['time limit reached: 1 of 2 packages were checked'], True),
        (['demo: more than 300 files, not all were read'], True),
        (["package name 'demo' is used by 2 directories (a/demo, b/demo)"], False),
        ([7, None], False),
    ])
    def test_partial_notes(self, notes, partial):
        from scripts import hook_contract
        assert hook_contract.is_partial(notes) is partial


class TestOrderUnderTheTimeLimit:
    def test_counting_an_archive_comes_after_the_states(self, workspace, monkeypatch, capsys):
        workspace_checks = hook._modules()[0]
        for number in range(3):
            make_package(workspace / 'artifacts' / f'run_{number:03d}', name='demo')
        monkeypatch.setattr(workspace_checks, 'MAX_PACKAGES', 2)
        order = []
        states, count = hook._states, workspace_checks._count_rest
        monkeypatch.setattr(hook, '_states', lambda *args, **kwargs: order.append('states') or states(*args, **kwargs))
        monkeypatch.setattr(workspace_checks, '_count_rest', lambda *args: order.append('count') or count(*args))
        monkeypatch.setattr(hook, '_launch_issues', lambda *args, **kwargs: (order.append('launch'), ([], True))[1])
        monkeypatch.setenv('SKILL_WORKSPACE', str(workspace))
        hook.main()
        assert order == ['launch', 'states', 'count']
        report = json.loads(capsys.readouterr().out)
        assert any('not checked: 2 in artifacts/' in note for note in report['checks_skipped'])

    def test_a_slow_archive_does_not_cost_the_sources_their_state(self, workspace, monkeypatch, capsys):
        # On a slow disk the count of an archive can use up the time that is
        # left: the sources' fingerprints must be taken before it starts.
        workspace_checks = hook._modules()[0]
        for number in range(40):
            make_package(workspace / 'artifacts' / f'run_{number:03d}', name='demo')
        monkeypatch.setattr(workspace_checks, 'MAX_PACKAGES', 2)
        monkeypatch.setattr(hook, 'TIME_LIMIT', 1.5)
        scandir = os.scandir

        def slow(path='.'):
            if 'artifacts' in str(path) and 'run_000' not in str(path):
                time.sleep(0.02)
            return scandir(path)

        monkeypatch.setattr(os, 'scandir', slow)
        monkeypatch.setenv('SKILL_WORKSPACE', str(workspace))
        hook.main()
        report = json.loads(capsys.readouterr().out)
        assert 'src/demo' in [state['path'] for state in report['package_state']]
        note, = [note for note in report['checks_skipped'] if note.startswith('more than 2 packages')]
        assert 'at least' in note and 'the count stopped at the time limit' in note

    def test_a_slow_package_listing_keeps_the_findings_and_state_of_the_sources(
            self, workspace, monkeypatch, capsys):
        slow_root = make_package(workspace / 'artifacts', files={f'd{number:02d}/x.yaml': '' for number in range(15)})
        monkeypatch.setattr(hook, 'TIME_LIMIT', 2)
        scandir = os.scandir

        def slow(path='.'):
            if str(path).startswith(str(slow_root)) and str(path) != str(slow_root):
                time.sleep(1)  # 15 s in all
            return scandir(path)

        monkeypatch.setattr(os, 'scandir', slow)
        monkeypatch.setenv('SKILL_WORKSPACE', str(workspace))
        start = time.monotonic()
        hook.main()
        assert time.monotonic() - start < 8
        report = json.loads(capsys.readouterr().out)
        assert [issue['file'] for issue in report['issues'] if issue['severity'] == 'error'] == [
            'src/demo/launch/demo.launch.py']
        assert [state['path'] for state in report['package_state']] == ['src/demo']
        assert ('time limit reached: the files of artifacts/demo were only partly listed, and the package was not '
                'checked') in report['checks_skipped']

    def test_a_package_listing_that_blocks_keeps_the_findings_and_state_of_the_sources(
            self, workspace, monkeypatch, capsys):
        # The archive's own listing waits longer than the whole time limit.
        slow_root = make_package(workspace / 'artifacts')
        monkeypatch.setattr(hook, 'TIME_LIMIT', 1)
        scandir, calls, answer = os.scandir, [], threading.Event()

        def slow(path='.'):
            if str(path) == str(slow_root):
                calls.append(path)
                if len(calls) == 2:
                    answer.wait(20)
            return scandir(path)

        monkeypatch.setattr(os, 'scandir', slow)
        monkeypatch.setenv('SKILL_WORKSPACE', str(workspace))
        start = time.monotonic()
        hook.main()
        assert time.monotonic() - start < 10
        answer.set()
        report = json.loads(capsys.readouterr().out)
        assert [issue['file'] for issue in report['issues'] if issue['severity'] == 'error'] == [
            'src/demo/launch/demo.launch.py']
        assert [state['path'] for state in report['package_state']] == ['src/demo']
        assert ('time limit reached: the files of artifacts/demo were only partly listed, and the package was not '
                'checked') in report['checks_skipped']

    def test_a_launch_file_over_the_size_limit_is_not_validated(self, tmp_path, monkeypatch):
        package = make_package(tmp_path / 'src', installed=('launch',),
                               files={'launch/big.launch.py': 'def generate_launch_description(:\n' + '#' * 4096})
        workspace_checks = hook._modules()[0]
        packages = workspace_checks.find_packages(tmp_path)
        launch_validator = hook._modules()[1]
        found, complete = hook._launch_issues(packages, workspace_checks, launch_validator)
        assert complete and [issue['file'] for issue in found] == ['src/demo/launch/big.launch.py']
        monkeypatch.setattr(workspace_checks, 'MAX_FILE_BYTES', 2048)
        assert hook._launch_issues(packages, workspace_checks, launch_validator) == ([], True)
        assert package.exists()


class TestAStepThatStalls:
    """One call that a slow disk keeps waiting must not cost the report what was finished.

    The adapter gives the hook 12 seconds. Every step keeps to TIME_LIMIT; the
    count of what the package limit left out ends there too, and if another
    step is still waiting GRACE seconds later, the report is made from what was
    finished. The tests let go of what they hold, so no thread is left waiting.
    """

    @pytest.fixture
    def held(self):
        before = set(threading.enumerate())
        release = threading.Event()
        yield release
        release.set()
        # A run let go here goes on to its next steps: ended before the next
        # test, it cannot call what that test puts in their place.
        for thread in set(threading.enumerate()) - before:
            thread.join(30)
            assert not thread.is_alive()

    def report(self, workspace, monkeypatch, capsys, limit=1.5, grace=0.4):
        # The steps before the one that stalls must fit in *limit* on a busy machine too.
        monkeypatch.setattr(hook, 'TIME_LIMIT', limit)
        monkeypatch.setattr(hook, 'GRACE', grace)
        monkeypatch.setenv('SKILL_WORKSPACE', str(workspace))
        start = time.monotonic()
        stalled = hook.main()
        took = time.monotonic() - start
        return json.loads(capsys.readouterr().out), stalled, took

    def test_a_count_that_stalls_ends_at_the_time_limit_with_the_sources_reported(
            self, workspace, monkeypatch, capsys, held):
        workspace_checks = hook._modules()[0]
        for number in range(3):
            make_package(workspace / 'artifacts' / f'run_{number:03d}', name='demo')
        monkeypatch.setattr(workspace_checks, 'MAX_PACKAGES', 1)
        scandir = os.scandir

        def slow(path='.'):
            if 'run_001' in str(path):  # reached by the count only: the search stops at run_000
                held.wait(30)
            return scandir(path)

        monkeypatch.setattr(os, 'scandir', slow)
        report, stalled, took = self.report(workspace, monkeypatch, capsys, limit=1.5, grace=9.0)
        assert not stalled and took < 6.0  # the count left at the time limit, not at the grace
        assert [issue['file'] for issue in report['issues'] if issue['severity'] == 'error'] == [
            'src/demo/launch/demo.launch.py']
        assert [state['path'] for state in report['package_state']] == ['src/demo']
        note, = [note for note in report['checks_skipped'] if note.startswith('more than 1 packages')]
        assert 'not checked: at least 1 in artifacts/' in note and 'the count stopped at the time limit' in note
        assert not [note for note in report['checks_skipped'] if 'the run was stopped' in note]

    def test_a_launch_check_that_stalls_reports_the_findings_before_it(self, workspace, monkeypatch, capsys, held):
        launch_validator = hook._modules()[1]
        monkeypatch.setattr(launch_validator, 'validate_file', lambda path: held.wait(30) and [])
        report, stalled, took = self.report(workspace, monkeypatch, capsys)
        assert stalled and took < 6.0
        assert report['packages'] == 1 and report['status'] == 'fail'
        assert [issue['file'] for issue in report['issues'] if issue['severity'] == 'error'] == [
            'src/demo/launch/demo.launch.py']
        assert report['package_state'] == []  # the states come after the launch files: not started
        assert report['checks_skipped'][-1] == ('time limit reached: the run was stopped while validating '
                                                'launch files; what it had found is reported')
        assert 'time limit reached: the file state of 1 packages was not recorded' in report['checks_skipped']
        from scripts import hook_contract
        assert hook_contract.is_partial(report['checks_skipped'])

    def test_a_state_that_stalls_on_the_second_package_keeps_the_first(self, workspace, monkeypatch, capsys, held):
        make_package(workspace / 'src', name='other')
        armed = []
        states, stat = hook._states, Path.stat

        def recording(*args, **kwargs):
            armed.append(True)
            return states(*args, **kwargs)

        def slow(path, *args, **kwargs):
            if armed and 'other' in path.parts:
                held.wait(30)
            return stat(path, *args, **kwargs)

        monkeypatch.setattr(hook, '_states', recording)
        monkeypatch.setattr(Path, 'stat', slow)
        report, stalled, took = self.report(workspace, monkeypatch, capsys)
        assert stalled and took < 6.0 and report['packages'] == 2
        assert [state['path'] for state in report['package_state']] == ['src/demo']
        assert 'src/demo/launch/demo.launch.py' in [issue['file'] for issue in report['issues']]
        assert report['checks_skipped'][-2:] == [
            'time limit reached: the file state of 1 packages was not recorded',
            'time limit reached: the run was stopped while recording package states; what it had found is reported']

    def test_a_check_that_stalls_on_the_second_package_keeps_the_first(self, workspace, monkeypatch, capsys, held):
        make_package(workspace / 'src', name='other')
        workspace_checks = hook._modules()[0]
        dependencies = workspace_checks.check_dependencies

        def slow(package):
            if package.name == 'other':
                held.wait(30)
            return dependencies(package)

        monkeypatch.setattr(workspace_checks, 'check_dependencies', slow)
        report, stalled, took = self.report(workspace, monkeypatch, capsys)
        assert stalled and took < 6.0 and report['packages'] == 2
        assert [issue['file'] for issue in report['issues'] if issue['severity'] == 'error'] == [
            'src/demo/launch/demo.launch.py']
        assert report['package_state'] == []
        assert report['checks_skipped'][-1].startswith('time limit reached: the run was stopped while checking '
                                                       'packages')

    def test_an_error_in_a_step_is_raised(self, workspace, monkeypatch):
        def broken(*args, **kwargs):
            raise RuntimeError('broken step')

        monkeypatch.setattr(hook, '_states', broken)
        monkeypatch.setenv('SKILL_WORKSPACE', str(workspace))
        with pytest.raises(RuntimeError, match='broken step'):
            hook.main()

    @pytest.mark.parametrize('stall', ['count', 'launch'])
    def test_the_process_answers_within_the_adapter_timeout(self, workspace, tmp_path, stall):
        # As the adapter runs it: a process with 12 seconds, here with a shorter
        # time limit and a stall far longer than the adapter would wait.
        for number in range(3):
            make_package(workspace / 'artifacts' / f'run_{number:03d}', name='demo')
        wrapper = tmp_path / 'stalled.py'
        wrapper.write_text(f'''import os, sys, time
sys.path.insert(0, {str(ROOT / 'scripts')!r})
import skill_workspace_hook as hook
workspace_checks, launch_validator, _contract = hook._modules()
hook.TIME_LIMIT, hook.GRACE = 1.0, 1.0
workspace_checks.MAX_PACKAGES = 1
if {stall!r} == 'count':
    scandir = os.scandir
    os.scandir = lambda path='.': (time.sleep(60) if 'run_001' in str(path) else None) or scandir(path)
else:
    launch_validator.validate_file = lambda path: time.sleep(60) or []
hook.run()
''')
        env = dict(os.environ, SKILL_WORKSPACE=str(workspace))
        start = time.monotonic()
        done = subprocess.run([sys.executable, '-B', str(wrapper)], input='', capture_output=True, text=True,
                              env=env, timeout=12)
        assert time.monotonic() - start < 6 and done.returncode == 0, done.stderr
        report = json.loads(done.stdout)
        assert 'src/demo/launch/demo.launch.py' in [issue['file'] for issue in report['issues']]
        if stall == 'count':
            assert [state['path'] for state in report['package_state']] == ['src/demo']

    def test_a_stall_in_the_checks_keeps_what_finished_packages_said(self, workspace, monkeypatch, capsys, held):
        (workspace / 'src' / 'demo' / 'demo' / 'bad.py').write_bytes(b'x = "\xff"\n')
        make_package(workspace / 'src', name='other')
        make_package(workspace / 'src', name='third')
        workspace_checks = hook._modules()[0]
        dependencies = workspace_checks.check_dependencies

        def slow(package):
            if package.name == 'third':
                held.wait(30)
            return dependencies(package)

        monkeypatch.setattr(workspace_checks, 'check_dependencies', slow)
        monkeypatch.setattr(workspace_checks, 'check_parameter_files',
                            lambda package, nodes: ([], ['parameter files: PyYAML is not installed']))
        report, stalled, took = self.report(workspace, monkeypatch, capsys)
        assert stalled
        skipped = report['checks_skipped']
        assert skipped.count('parameter files: PyYAML is not installed') == 1
        assert any('src/demo/demo/bad.py (not valid UTF-8)' in note for note in skipped)
        assert 'time limit reached: the file state of 3 packages was not recorded' in skipped
        assert skipped[-1].startswith('time limit reached: the run was stopped while checking packages')

    def test_a_run_left_behind_does_not_change_a_later_run(self, workspace, monkeypatch, capsys):
        workspace_checks = hook._modules()[0]
        (workspace / 'src' / 'demo' / 'demo' / 'bad.py').write_bytes(b'x = "\xff"\n')
        make_package(workspace / 'src', name='other')
        release, left = threading.Event(), []
        dependencies = workspace_checks.check_dependencies

        def slow(package):
            if package.name == 'other' and not left:
                left.append(threading.current_thread())
                release.wait(30)
            return dependencies(package)

        monkeypatch.setattr(workspace_checks, 'check_dependencies', slow)
        try:
            first, stalled, _took = self.report(workspace, monkeypatch, capsys)
            assert stalled

            def release_during(package):
                release.set()  # the run left behind ends while the later run is checking
                left[0].join(5)
                return dependencies(package)

            monkeypatch.setattr(workspace_checks, 'check_dependencies', release_during)
            second, stalled, _took = self.report(workspace, monkeypatch, capsys, limit=8.0, grace=2.0)
        finally:
            release.set()
        assert not stalled and not left[0].is_alive()
        assert any('src/demo/demo/bad.py (not valid UTF-8)' in note for note in second['checks_skipped'])
        assert workspace_checks._scope() is None and workspace_checks._deadline() is None


# --- the session's own findings under the limit on listed findings (A2-1, S2) ---------------------------------------

def crowded(root, count=41):
    """*count* packages under third_party, each with a missing executable, and src/mine that imports serial."""
    for number in range(count):
        make_package(root / 'src' / 'third_party', name=f'tp{number:02d}', installed=('launch',),
                     files={'launch/x.launch.py': BROKEN_LAUNCH.replace("'demo'", f"'tp{number:02d}'"),
                            'launch/placeholder': ''})
    return make_package(root / 'src', name='mine', depends=('rclpy', 'std_msgs'),
                        files={'mine/extra.py': 'import serial\n'})


def scope_for(where, **changes):
    """The scope the adapter sends: every package as the start recorded it, src/mine changed since."""
    report, _done = run_hook({'cwd': str(where)})
    packages = {state['path']: state['fingerprint'] for state in report['package_state']}
    packages['src/mine'] = 'what it was at the start'
    scope = {'version': 1, 'root': str(where), 'packages': packages, 'packages_complete': True, 'baseline': None,
             'shown': []}
    return dict(scope, **changes)


def serial_kept(report):
    return any('serial' in issue['message'] for issue in report['issues'])


class TestSessionScope:
    def test_without_a_scope_the_limit_keeps_errors_first(self, tmp_path):
        crowded(tmp_path)
        report, done = run_hook({'cwd': str(tmp_path)})
        assert done.returncode == 0 and report['issues_count'] == hook.MAX_ISSUES
        assert not serial_kept(report)

    def test_a_scope_keeps_a_new_warning_of_a_changed_package(self, tmp_path):
        crowded(tmp_path)
        report, done = run_hook({'cwd': str(tmp_path), hook.SCOPE_KEY: scope_for(tmp_path)},
                                **{hook.SCOPE_ENV: 'stdin'})
        assert done.returncode == 0 and report['issues_count'] == hook.MAX_ISSUES and serial_kept(report)
        assert report['status'] == 'fail' and any(issue['severity'] == 'error' for issue in report['issues'])
        assert report['checks_skipped'] == ['2 further findings are not listed (2 of them in external code)']
        # A package made in the session counts as changed only when the start recorded every package.
        made = dict(scope_for(tmp_path), packages_complete=False)
        del made['packages']['src/mine']
        report, _done = run_hook({'cwd': str(tmp_path), hook.SCOPE_KEY: made}, **{hook.SCOPE_ENV: 'stdin'})
        assert not serial_kept(report)
        made['packages_complete'] = True
        report, _done = run_hook({'cwd': str(tmp_path), hook.SCOPE_KEY: made}, **{hook.SCOPE_ENV: 'stdin'})
        assert serial_kept(report)

    @pytest.mark.parametrize('changes', [{'root': '/elsewhere'}, {'version': 2}, {'packages': {'/abs': 'x'}},
                                         {'shown': ['not a key']}, {'packages_complete': 'yes'}])
    def test_a_scope_of_another_root_or_form_is_left_unused(self, tmp_path, changes):
        crowded(tmp_path)
        report, _done = run_hook({'cwd': str(tmp_path), hook.SCOPE_KEY: scope_for(tmp_path, **changes)},
                                 **{hook.SCOPE_ENV: 'stdin'})
        assert report['issues_count'] == hook.MAX_ISSUES and not serial_kept(report)

    def test_a_scope_is_read_only_when_the_adapter_says_it_sent_one(self, tmp_path):
        crowded(tmp_path)
        report, _done = run_hook({'cwd': str(tmp_path), hook.SCOPE_KEY: scope_for(tmp_path)})
        assert not serial_kept(report)

    def test_an_explicit_workspace_without_a_scope_does_not_read_the_input(self, workspace, monkeypatch, capsys):
        monkeypatch.setenv('SKILL_WORKSPACE', str(workspace))
        monkeypatch.delenv(hook.SCOPE_ENV, raising=False)
        monkeypatch.setattr(hook, '_read_input', lambda: pytest.fail('the input must not be read'))
        hook.main()
        assert json.loads(capsys.readouterr().out)['packages'] == 1

    def test_a_scope_of_only_warnings_still_keeps_an_error(self):
        contract = hook._modules()[2]
        issues = [{'file': 'src/mine/x.py', 'line': n, 'severity': 'warning', 'check': 'c', 'message': 'w%d' % n}
                  for n in range(45)] + [{'file': 'src/other/x.py', 'line': 1, 'severity': 'error', 'check': 'c',
                                          'message': 'e'}]
        ranked = [45] + list(range(45))
        scope = {'version': 1, 'packages': {'src/mine': 'old'}, 'packages_complete': True, 'baseline': None,
                 'shown': []}
        states = [{'package': 'mine', 'path': 'src/mine', 'fingerprint': 'new', 'tests': None}]
        kept = hook._kept(issues, ranked, scope, states, contract)
        assert len(kept) == hook.MAX_ISSUES and 45 not in kept  # the hook then swaps the last for the error

    def test_what_was_given_already_makes_room_for_the_rest(self):
        contract = hook._modules()[2]
        issues = [{'file': 'src/mine/x%02d.py' % n, 'line': 1, 'severity': 'error', 'check': 'c', 'message': 'e'}
                  for n in range(65)]
        ranked = list(range(65))
        shown = [contract.finding_key(issues[n]) for n in range(40)]
        scope = {'version': 1, 'packages': {'src/mine': 'old'}, 'packages_complete': True, 'baseline': None,
                 'shown': shown}
        states = [{'package': 'mine', 'path': 'src/mine', 'fingerprint': 'new', 'tests': None}]
        assert hook._kept(issues, ranked, scope, states, contract)[:25] == list(range(40, 65))

    def test_all_places_of_one_finding_stay_together_and_the_first_is_kept_in_part(self):
        contract = hook._modules()[2]
        many = [{'file': 'src/mine/x.py', 'line': n, 'severity': 'warning', 'check': 'c', 'message': 'same'}
                for n in range(50)]
        other = [{'file': 'src/mine/y.py', 'line': 1, 'severity': 'warning', 'check': 'c', 'message': 'other'}]
        scope = {'version': 1, 'packages': {'src/mine': 'old'}, 'packages_complete': True, 'baseline': None,
                 'shown': []}
        states = [{'package': 'mine', 'path': 'src/mine', 'fingerprint': 'new', 'tests': None}]
        kept = hook._kept(many + other, list(range(51)), scope, states, contract)
        assert kept[:40] == list(range(40))

    @pytest.mark.parametrize('old,new,with_scope,without', [
        # {finding: places}: those the start reported, then new ones; e is an error, the others are warnings.
        ({}, {'a': 41}, {'a': 40}, {'a': 40}),
        ({}, {'a': 39, 'b': 2}, {'a': 39, 'b': 1}, {'a': 39, 'b': 1}),  # b does not fit whole; the room is then filled
        ({}, {'a': 39, 'b': 2, 'c': 1}, {'a': 39, 'c': 1}, {'a': 39, 'b': 1}),
        ({'e': 1}, {'a': 40}, {'e': 1, 'a': 39}, {'e': 1, 'a': 39}),  # an error takes the last place
        ({'e': 41}, {'a': 1}, {'e': 39, 'a': 1}, {'e': 40}),
    ])
    def test_what_a_report_keeps_of_more_than_forty(self, tmp_path, monkeypatch, capsys, old, new, with_scope, without):
        contract = hook._modules()[2]
        issues = [{'file': f'src/demo/{name}.py', 'line': line, 'check': 'c', 'message': name,
                   'severity': 'error' if name == 'e' else 'warning'}
                  for name, places in {**old, **new}.items() for line in range(places)]
        scope = {'packages': {}, 'packages_complete': False, 'shown': [],
                 'baseline': [contract.finding_key(issue) for issue in issues if issue['message'] in old]}
        for session, kept in ((scope, with_scope), (None, without)):
            monkeypatch.setattr(hook, '_collect', lambda _workspace, _deadline, record: record.publish(
                issues=issues, session=session, root=str(tmp_path)))
            monkeypatch.setenv('SKILL_WORKSPACE', str(tmp_path))
            monkeypatch.delenv(hook.SCOPE_ENV, raising=False)
            hook.main()
            report = json.loads(capsys.readouterr().out)
            assert collections.Counter(issue['message'] for issue in report['issues']) == kept
            assert report['status'] == ('fail' if 'e' in old else 'pass')

    # What json.loads gives for each: the adapter's scope arrives as JSON.
    @pytest.mark.parametrize('changes', [
        {'version': True}, {'version': 1.0}, {'version': [1]}, {'version': {}}, {'version': 10 ** 4000},
        {'version': float('nan')},
        {'root': '\0'}, {'root': '/\ud800'}, {'root': ''}, {'root': 5}, {'root': None}, {'root': ['/ws']},
        {'packages': None}, {'packages': []}, {'packages': {'src/\0': 'a'}}, {'packages': {'src/\ud800': 'a'}},
        {'packages': {'src/demo': []}}, {'packages_complete': 1},
        {'baseline': 'a' * 24}, {'baseline': [['a' * 24]]}, {'baseline': [{}]},
        {'shown': None}, {'shown': [[1]]}, {'shown': ['\ud800']}, {'shown': ['a' * 24] * 4001}])
    def test_a_malformed_scope_is_none_and_never_raises(self, changes):
        scope = {'version': 1, 'root': '/ws', 'packages': {'src/demo': 'a'}, 'packages_complete': True,
                 'baseline': None, 'shown': []}
        contract = hook._modules()[2]
        sent = json.loads(json.dumps({hook.SCOPE_KEY: scope}))
        assert hook._session_scope(sent, '/ws', contract) == scope
        sent = json.loads(json.dumps({hook.SCOPE_KEY: dict(scope, **changes)}))
        assert hook._session_scope(sent, '/ws', contract) is None

    @pytest.mark.parametrize('root', ['{ws}\0', '/\ud800'], ids=['nul', 'surrogate'])
    def test_a_scope_whose_root_is_no_path_leaves_the_usual_order(self, tmp_path, root):
        # From 41 findings on the scope decides what is kept; this one names no directory at all.
        crowded(tmp_path)
        plain, why = claude_hook.workspace_report({'cwd': str(tmp_path)}, str(tmp_path))
        assert why == '' and plain['issues_count'] == hook.MAX_ISSUES and not serial_kept(plain)
        scope = scope_for(tmp_path, root=root.format(ws=tmp_path))
        assert claude_hook.workspace_report({'cwd': str(tmp_path)}, str(tmp_path), scope) == (plain, '')

    @pytest.mark.parametrize('spelling', ['link', 'ws/../ws'])
    def test_a_scope_that_names_the_root_in_another_spelling_is_used(self, tmp_path, spelling):
        # A workspace moved and linked since the start is the same one.
        crowded(tmp_path / 'ws')
        (tmp_path / 'link').symlink_to(tmp_path / 'ws')
        scope = scope_for(tmp_path / 'ws', root=str(tmp_path / spelling))
        report, _done = run_hook({'cwd': str(tmp_path / 'ws'), hook.SCOPE_KEY: scope}, **{hook.SCOPE_ENV: 'stdin'})
        assert serial_kept(report)

    def in_process(self, root, scope, monkeypatch, capsys):
        """The report of main() for *root* with *scope* as the adapter would send it."""
        monkeypatch.setenv('SKILL_WORKSPACE', str(root))
        monkeypatch.setenv(hook.SCOPE_ENV, 'stdin')
        monkeypatch.setattr(hook, '_read_input', lambda: {hook.SCOPE_KEY: scope})
        hook.main()
        return json.loads(capsys.readouterr().out)

    @pytest.mark.parametrize('case,seconds', [('the run hits its limit', 0.2), ('the run ends first', 1.5)])
    def test_another_spelling_of_the_root_has_the_whole_run_to_be_resolved(
            self, tmp_path, monkeypatch, capsys, case, seconds):
        crowded(tmp_path / 'ws')
        link = tmp_path / 'link'
        link.symlink_to(tmp_path / 'ws')
        # Past the limit no state is recorded, so the findings of the start tell what is new: all but the one of serial.
        known = sorted({hook._modules()[2].finding_key(issue) for issue in hook.collect(str(tmp_path / 'ws'))[0]
                        if 'serial' not in issue['message']})
        scope = scope_for(tmp_path / 'ws', root=str(link), baseline=known)
        survey, realpath = hook._survey, os.path.realpath

        def past_the_limit(path, deadline, *args):
            found = survey(path, None, *args)
            time.sleep(max(deadline - time.monotonic(), 0) + 0.1)
            return found

        def slow(path, *args, **kwargs):
            if os.fspath(path) == str(link):
                time.sleep(seconds)
            return realpath(path, *args, **kwargs)

        monkeypatch.setattr(os.path, 'realpath', slow)
        if case == 'the run hits its limit':
            # The deadline has passed when the findings are there: which thread is faster then must not matter.
            monkeypatch.setattr(hook, '_survey', past_the_limit)
            monkeypatch.setattr(hook, 'TIME_LIMIT', 1.0)
            monkeypatch.setattr(hook, 'GRACE', 30.0)
        report = self.in_process(tmp_path / 'ws', scope, monkeypatch, capsys)
        assert report['issues_count'] == hook.MAX_ISSUES and serial_kept(report)
        assert (report['package_state'] == []) is (case == 'the run hits its limit')

    @pytest.fixture
    def slow_disk(self, monkeypatch):
        """Makes os.lstat wait for what lies in a directory, whoever asks, and returns the threads that waited."""
        release, lstat, waited = threading.Event(), os.lstat, []

        def slow_below(folder):
            def slow(path, *args, **kwargs):
                if str(path).startswith(folder):
                    waited.append(threading.current_thread())
                    release.wait(10)
                return lstat(path, *args, **kwargs)
            monkeypatch.setattr(os, 'lstat', slow)
            return waited
        yield slow_below
        release.set()
        for thread in waited:
            if thread is not threading.main_thread():
                thread.join(30)

    def test_a_root_on_another_slow_disk_costs_no_finding(self, tmp_path, monkeypatch, capsys, slow_disk):
        crowded(tmp_path)
        scope = scope_for(tmp_path, root='/slow-disk/ws')
        waited = slow_disk('/slow-disk')
        monkeypatch.setattr(hook, 'TIME_LIMIT', 3.0)
        monkeypatch.setattr(hook, 'GRACE', 5.0)
        start = time.monotonic()
        report = self.in_process(tmp_path, scope, monkeypatch, capsys)
        assert waited and time.monotonic() - start < 7.0
        assert report['issues_count'] == hook.MAX_ISSUES and len(report['package_state']) == 42
        assert not serial_kept(report)
        assert not [note for note in report['checks_skipped'] if 'time limit' in note]

    def test_a_report_with_room_for_every_finding_does_not_wait_for_the_root(
            self, tmp_path, monkeypatch, capsys, slow_disk):
        crowded(tmp_path, 1)
        scope = scope_for(tmp_path, root='/slow-disk/ws')
        slow_disk('/slow-disk')
        start = time.monotonic()
        report = self.in_process(tmp_path, scope, monkeypatch, capsys)
        assert time.monotonic() - start < hook.TIME_LIMIT / 2
        assert report['issues_count'] == 2 and serial_kept(report) and report['checks_skipped'] == []

    @pytest.fixture
    def after_the_run(self, monkeypatch):
        """(armed, touched): what the main thread asks of the disk from the snapshot on, until *armed* is cleared."""
        armed, touched = [], []

        def watch(owner, name):
            original = getattr(owner, name)

            def watched(*args, **kwargs):
                if armed and threading.current_thread() is threading.main_thread():
                    touched.append((name, str(args[:1])))
                return original(*args, **kwargs)
            monkeypatch.setattr(owner, name, watched)

        for name in ('lstat', 'stat', 'readlink', 'scandir', 'listdir', 'getcwd', 'open'):
            watch(os, name)
        watch(io, 'open')
        monkeypatch.setattr('builtins.open', io.open)
        snapshot = hook._Record.snapshot
        monkeypatch.setattr(hook._Record, 'snapshot', lambda record: armed.append(True) or snapshot(record))
        return armed, touched

    @pytest.mark.no_cover  # coverage itself asks the disk about each file it sees for the first time
    @pytest.mark.parametrize('sent', [True, False], ids=['scope', 'no scope'])
    def test_nothing_is_read_from_the_disk_once_the_run_has_ended(
            self, tmp_path, monkeypatch, capsys, after_the_run, sent):
        crowded(tmp_path)
        scope = scope_for(tmp_path) if sent else None
        armed, touched = after_the_run
        report = self.in_process(tmp_path, scope, monkeypatch, capsys)
        armed.clear()
        assert touched == []
        assert report['issues_count'] == hook.MAX_ISSUES and serial_kept(report) is sent
        from scripts import hook_contract
        assert report['bundle_version'] == hook_contract.bundle_version()

    @pytest.mark.no_cover  # as above
    def test_a_relative_workspace_whose_root_never_resolves_is_named_without_the_disk(
            self, tmp_path, monkeypatch, capsys, slow_disk, after_the_run):
        (tmp_path / 'ws').mkdir()
        monkeypatch.chdir(tmp_path)
        hook._modules()  # loaded before the short limit starts
        monkeypatch.setattr(hook, 'TIME_LIMIT', 1.0)
        monkeypatch.setattr(hook, 'GRACE', 0.5)
        waited = slow_disk(str(tmp_path / 'ws'))
        armed, touched = after_the_run
        report = self.in_process('ws', None, monkeypatch, capsys)
        armed.clear()
        assert waited and touched == [] and report['root'] == str(tmp_path / 'ws')


class TestTheAdapterPastAStall:
    """What a slow disk keeps waiting never costs the adapter the report.

    claude_hook.workspace_report() and run_validator() start the hook itself, with the limits of the product: 8 and
    2 seconds in the workspace check and 12 in the adapter, 4 and 8 before a tool runs, 9 and 12 for the changed
    files. The delays are put into that process by a sitecustomize module on PYTHONPATH, which Python imports before
    the hook starts.
    """

    DELAYS = '''import builtins, os, sys, threading, time
sys.path.insert(0, {scripts!r})
import workspace_checks
sys.path.pop(0)
root, lstat, opened, count = {root!r}, os.lstat, builtins.open, workspace_checks.count_unsearched
'''
    COUNT = '''
def stalled_count(*args):
    time.sleep(15)
    return count(*args)
workspace_checks.count_unsearched = stalled_count
'''
    # Only the main thread waits: it is the one no limit holds.
    ROOT_LSTAT = '''
def slow_lstat(path, *args, **kwargs):
    if threading.current_thread() is threading.main_thread() and os.fspath(path) == root:
        time.sleep(3)
    return lstat(path, *args, **kwargs)
os.lstat = slow_lstat
'''
    # Every thread waits: a file on a slow disk is slow whoever reads it.
    SKILL_FILE = '''
def slow_open(path, *args, **kwargs):
    if str(path).endswith('SKILL.md'):
        time.sleep({seconds})
    return opened(path, *args, **kwargs)
builtins.open = slow_open
'''

    @pytest.fixture
    def ask(self, tmp_path, monkeypatch):
        """Ask the adapter for the report on tmp_path/'ws', with delays in the process of the hook."""
        root = tmp_path / 'ws'
        crowded(root)
        scope = scope_for(root)
        monkeypatch.delenv('SKILL_WORKSPACE', raising=False)

        def run(*delays):
            site = tmp_path / 'site'
            site.mkdir(exist_ok=True)
            (site / 'sitecustomize.py').write_text(
                self.DELAYS.format(scripts=str(ROOT / 'scripts'), root=os.path.realpath(root)) + ''.join(delays))
            with monkeypatch.context() as patch:
                patch.setenv('PYTHONPATH', str(site))
                report, why = claude_hook.workspace_report({'cwd': str(root)}, str(root), scope)
            assert why == '' and report is not None
            return report
        return run

    def test_a_session_scope_costs_nothing_after_the_time_limit(self, ask):
        report = ask(self.COUNT, self.ROOT_LSTAT)
        assert report['issues_count'] == hook.MAX_ISSUES and len(report['package_state']) == 42
        assert serial_kept(report)  # the scope was read before the stall
        assert any('the run was stopped while counting' in note for note in report['checks_skipped'])

    def test_a_skill_file_that_stalls_costs_only_the_release(self, ask):
        report = ask(self.SKILL_FILE.format(seconds=60))
        assert report['issues_count'] == hook.MAX_ISSUES and len(report['package_state']) == 42
        assert serial_kept(report) and report['bundle_version'] is None
        assert not [note for note in report['checks_skipped'] if 'time limit' in note]

    def test_a_skill_file_that_is_slow_within_the_limit_costs_nothing(self, ask):
        report = ask(self.SKILL_FILE.format(seconds=2))
        assert report['bundle_version'] is not None and report == ask()

    @pytest.fixture
    def start_with(self, tmp_path, monkeypatch):
        """Put *code* into every Python process the test starts from here on."""
        def put(code):
            (tmp_path / 'site').mkdir()
            (tmp_path / 'site' / 'sitecustomize.py').write_text(
                'import builtins, threading, time\nopened = builtins.open\n' + code)
            monkeypatch.setenv('PYTHONPATH', str(tmp_path / 'site'))
        return put

    @pytest.mark.parametrize('code', [
        SKILL_FILE.format(seconds=60),
        'def start(thread):\n    raise RuntimeError("can\'t start new thread")\nthreading.Thread.start = start\n',
    ], ids=['a skill file that stalls', 'no thread to be had'])
    def test_a_refusal_does_not_wait_for_the_release(self, start_with, code):
        start_with(code)
        start = time.monotonic()
        output, feedback, status = claude_hook.run_validator(
            'PreToolUse', {'tool_name': 'Bash', 'tool_input': {'command': 'rm -rf ~/'}})
        assert status == 2 and 'Refusing to remove home directory' in feedback, output
        assert time.monotonic() - start < 4.0  # as long as any other answer would wait

    def test_a_question_does_not_need_the_release(self, start_with, monkeypatch):
        start_with(self.SKILL_FILE.format(seconds=60))
        monkeypatch.setenv('ROS2_SKILL_ACTUATION', 'ask')
        output, _feedback, status = claude_hook.run_validator('PreToolUse', {
            'tool_name': 'Bash', 'tool_input': {'command': 'ros2 service call /robot/enable std_srvs/srv/Trigger'}})
        assert status == 0 and output.get('hookSpecificOutput', {}).get('permissionDecision') == 'ask', output

    @pytest.mark.parametrize('seconds', [2, 60])
    def test_a_finding_in_a_changed_file_does_not_need_the_release(self, tmp_path, start_with, monkeypatch, seconds):
        from scripts import hook_contract
        make_package(tmp_path / 'ws' / 'src', files={'launch/bad.launch.py': 'def generate_launch_description(:\n'})
        monkeypatch.delenv('SKILL_WORKSPACE', raising=False)
        start_with(self.SKILL_FILE.format(seconds=seconds))
        report, _feedback, _status = claude_hook.run_validator('Stop', {'cwd': str(tmp_path / 'ws')})
        assert 'bad.launch.py' in [Path(issue['file']).name for issue in report.get('issues', [])], report
        assert report['bundle_version'] == (hook_contract.bundle_version() if seconds == 2 else None)
        assert report['checks_skipped'] == []

    def test_a_skill_file_that_is_slow_within_the_limit_is_still_read_before_a_tool_runs(self, start_with):
        from scripts import hook_contract
        start_with(self.SKILL_FILE.format(seconds=2))
        script = SCRIPT.with_name('skill_validate_hook.py')
        done = subprocess.run([sys.executable, '-B', str(script), '--command', 'ls'],
                              capture_output=True, text=True, timeout=30)
        assert json.loads(done.stdout)['bundle_version'] == hook_contract.bundle_version()
