"""Synthetic Docker transport tests; real ROS behavior is gated by the distro jobs."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

import pytest
import yaml

from tests import run_unit_tests

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(os.name != 'posix' or not shutil.which('timeout'),
                                reason='Linux/GNU timeout runner contract')


@pytest.fixture
def docker_runner(tmp_path):
    binary = tmp_path / 'bin'
    binary.mkdir()
    docker = binary / 'docker'
    docker.write_text('''#!/usr/bin/env bash
printf '%s\\t' "$@" >> "$DOCKER_CALLS"
printf '\\n' >> "$DOCKER_CALLS"
phase=other
case "${1:-}:${2:-}" in
    buildx:create) phase=create ;;
    buildx:build) phase=build ;;
    image:inspect) phase=inspect ;;
    run:*) phase=run ;;
esac
if [[ "$phase" == build ]]; then echo '#18 DONE -- synthetic output, not command success'; fi
if [[ "$phase" == "$DOCKER_FAIL" ]]; then exit "$DOCKER_CODE"; fi
printf 'synthetic Docker %s\\n' "$*"
''', encoding='utf-8')
    docker.chmod(0o755)
    env = {**os.environ, 'PATH': str(binary) + os.pathsep + os.environ['PATH'],
           'DOCKER_CALLS': str(tmp_path / 'calls.jsonl'), 'ROS_TEST_LOG_DIR': str(tmp_path / 'logs')}

    def run(*distros, failure='', code=23):
        suite = {'ROS_TEST_SUITE': os.environ['ROS_TEST_SUITE']} if 'ROS_TEST_SUITE' in os.environ else {}
        result = subprocess.run(['bash', str(ROOT / 'tests/run_ros2_tests.sh'), *distros],
                                env={**env, **suite, 'DOCKER_FAIL': failure, 'DOCKER_CODE': str(code)},
                                capture_output=True, text=True, timeout=15)
        path = Path(env['DOCKER_CALLS'])
        calls = [line.rstrip('\t').split('\t') for line in path.read_text().splitlines()] if path.exists() else []
        return result, calls, tmp_path / 'logs'
    return run


def test_unknown_suite_is_rejected_before_docker(docker_runner, monkeypatch):
    monkeypatch.setenv('ROS_TEST_SUITE', 'everything')
    result, calls, _ = docker_runner('humble')
    assert result.returncode == 2
    assert not calls


def test_success_requires_build_load_inspect_and_runtime(docker_runner):
    result, calls, logs = docker_runner('humble')
    assert result.returncode == 0, result.stderr
    build = next(call for call in calls if call[:2] == ['buildx', 'build'])
    assert '--load' in build and '--builder' in build
    create = next(call for call in calls if call[:2] == ['buildx', 'create'])
    assert create[create.index('--driver') + 1] == 'docker-container'
    run = next(call for call in calls if call[0] == 'run')
    assert '--init' in run and run[run.index('--network') + 1] == 'none'
    assert run[-2:] == ['bash', 'tests/run_ros2_container_tests.sh']
    assert 'timeout' in run and '--kill-after=10s' in run
    assert '[PASS]' in result.stdout
    assert (logs / 'humble/exit-code.txt').read_text().strip() == '0'
    assert any(call[:2] == ['rm', '-f'] for call in calls)
    assert any(call[:2] == ['buildx', 'rm'] for call in calls)


@pytest.mark.parametrize('phase,code', [
    ('create', 21), ('build', 22), ('build', 124),
    ('inspect', 23), ('run', 24), ('run', 124),
])
def test_failures_and_timeouts_are_never_passes(docker_runner, phase, code):
    result, calls, logs = docker_runner('jazzy', failure=phase, code=code)
    assert result.returncode != 0
    assert '[PASS]' not in result.stdout
    assert (logs / 'jazzy/exit-code.txt').read_text().strip() == str(code)
    if phase != 'run':
        assert not any(call[0] == 'run' for call in calls)
    if phase == 'build':
        assert '#18 DONE' in (logs / 'jazzy/build.log').read_text()
    assert any(call[:2] == ['rm', '-f'] for call in calls)
    assert any(call[:2] == ['buildx', 'rm'] for call in calls)
    assert any(call[0] == 'logs' for call in calls)


def test_all_requested_distros_are_attempted_on_failure(docker_runner):
    result, calls, logs = docker_runner('humble', 'jazzy', failure='run')
    assert result.returncode == 1
    assert len([call for call in calls if call[0] == 'run']) == 2
    assert (logs / 'humble/exit-code.txt').is_file()
    assert (logs / 'jazzy/exit-code.txt').is_file()


def test_unknown_distro_is_rejected_before_docker(docker_runner):
    result, calls, _ = docker_runner('humble', 'not-a-distro')
    assert result.returncode == 2
    assert not calls


def test_default_runner_keeps_five_distros(docker_runner):
    result, calls, _ = docker_runner()
    assert result.returncode == 0
    assert len([call for call in calls if call[0] == 'run']) == 5


def test_docker_build_does_not_execute_runtime_tests():
    text = (ROOT / 'tests/Dockerfile.ros2-test').read_text()
    assert 'RUN python3 -m pytest' not in text
    assert 'RUN if' not in text.split('COPY . .', 1)[1]
    assert 'CMD ["bash", "tests/run_ros2_container_tests.sh"]' in text
    assert '|| pip3' not in text
    assert "'hypothesis>=6.100,<7'" in text
    assert 'ci-overlay.repos' in text


def test_rolling_builds_ros2_control_from_source_and_the_other_distros_install_it():
    """Rolling's ros2_control binaries left ros2-testing for Resolute; the other distros keep them."""
    text = (ROOT / 'tests/Dockerfile.ros2-test').read_text()
    install = text.split('RUN if [ "${ROS_DISTRO}" = "rolling" ]; then', 1)[1].split('&& apt-get update', 1)[0]
    rolling, others = install.split('else', 1)
    assert 'hardware-interface' not in rolling and 'ros2-control ' not in rolling + ' '
    for package in ('ros-rolling-backward-ros', 'ros-rolling-pal-statistics', 'ros-rolling-realtime-tools',
                    'libfmt-dev', 'ros-rolling-ament-cmake-gen-version-h', 'ros-rolling-ros2-control-cmake'):
        assert package in rolling
    assert 'ros-${ROS_DISTRO}-hardware-interface ros-${ROS_DISTRO}-ros2-control' in others
    assert '${ros2_control_pkgs}' in text
    # the source overlay still builds hardware_interface and proves find_package resolves
    assert '--packages-up-to hardware_interface' in text
    assert 'find_package(hardware_interface REQUIRED)' in text


def test_runtime_runner_retains_every_gate_and_explicit_rolling_exclusions():
    text = (ROOT / 'tests/run_ros2_container_tests.sh').read_text()
    for command in ('python3 tests/run_unit_tests.py 2 ', 'colcon build', 'colcon test ',
                    'colcon test-result --verbose', 'python3 -m pytest test/',
                    'launch_validator.py', 'qos_checker.py', 'smoke_test_nodes.sh', 'qos_roundtrip.py'):
        assert command in text
    for package in ('test_cpp_pkg', 'test_py_pkg', 'test_iface_pkg', 'test_hw_pkg'):
        assert f'create_package.py {package} ' in text
    assert 'test_pkgs=(test_iface_pkg test_hw_pkg)' in text
    assert '--deselect test/test_test_py_pkg.py::test_node_creation' in text
    assert '[[ "$ROS_DISTRO" != rolling ]]' in text
    # The generated hardware package's configure-time API detection is asserted per
    # distro: Humble keeps the manual export path, everything newer must detect the
    # framework-managed one. No distro is skipped for it.
    assert ("grep '^HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES:INTERNAL=' "
            "\"$WS/build/test_hw_pkg/CMakeCache.txt\"") in text
    assert 'if [[ "$ROS_DISTRO" == humble ]]; then' in text
    assert "expected='HARDWARE_INTERFACE_HAS_ON_EXPORT_INTERFACES:INTERNAL='" in text
    assert 'Unexpected ros2_control API detection' in text


# The test files of the directory argv[1] in two parts, with the pytest options from argv[2] on.
PARTS_OF = """import sys
from pathlib import Path
from tests import run_unit_tests
sys.exit(run_unit_tests.main(['2', *sys.argv[2:], '-p', 'no:cacheprovider'], Path(sys.argv[1])))
"""


def test_the_parts_of_the_unit_tests_hold_every_file_once():
    files = sorted((ROOT / 'tests').rglob('test_*.py'))
    parts = run_unit_tests.split(files, 2)
    assert len(parts) == 2 and sorted(parts[0] + parts[1]) == files
    collected = subprocess.run(
        [sys.executable, '-m', 'pytest', 'tests/', '--collect-only', '-q', '-p', 'no:cacheprovider'],
        cwd=ROOT, capture_output=True, text=True)
    assert {line.split('::')[0] for line in collected.stdout.splitlines() if '::' in line} <= {
        path.relative_to(ROOT).as_posix() for path in files}


@pytest.mark.parametrize('second,status', [('assert True', 0), ('assert False', 1)])
def test_a_failure_in_any_part_of_the_unit_tests_fails_the_run(tmp_path, second, status):
    (tmp_path / 'test_a.py').write_text(f'def test_first():\n    assert True\n{"# larger" * 20}\n')
    (tmp_path / 'test_b.py').write_text(f'def test_second():\n    {second}\n')
    result = subprocess.run([sys.executable, '-c', PARTS_OF, str(tmp_path), '-v'],
                            cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert result.returncode == status, result.stdout + result.stderr
    assert 'test_first PASSED' in result.stdout
    assert ('test_second PASSED' if status == 0 else 'test_second FAILED') in result.stdout
    assert '=== part 1 of 2: 1 test files, exit 0 ===' in result.stdout


def test_each_part_of_the_unit_tests_has_its_own_report_and_coverage_data(tmp_path):
    for name in 'ab':
        (tmp_path / f'test_{name}.py').write_text(
            'import os\n\n\ndef test_name():\n    print("data in", os.environ["COVERAGE_FILE"])\n')
    result = subprocess.run(
        [sys.executable, '-c', PARTS_OF, str(tmp_path), f'--junitxml={tmp_path}/report-{{part}}.xml', '-s'],
        cwd=ROOT, capture_output=True, text=True, timeout=60, env={**os.environ, 'COVERAGE_FILE': 'all'})
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'data in all.1\n' in result.stdout and 'data in all.2\n' in result.stdout
    assert {path.name for path in tmp_path.glob('*.xml')} == {'report-1.xml', 'report-2.xml'}


def test_no_test_file_is_not_a_pass(tmp_path):
    assert run_unit_tests.main(['2'], tmp_path) != 0


def test_a_stopped_run_shows_what_the_parts_had_printed(tmp_path):
    (tmp_path / 'test_a.py').write_text(
        'import pathlib\nimport time\n\n\ndef test_slow():\n    print("reached", flush=True)\n'
        '    pathlib.Path(__file__).with_name("running").touch()\n    time.sleep(60)\n')
    process = subprocess.Popen([sys.executable, '-c', PARTS_OF, str(tmp_path), '-s'],
                               cwd=ROOT, stdout=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 40  # how long pytest takes to start depends on the load
        while not (tmp_path / 'running').exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        process.terminate()
        stdout, _ = process.communicate(timeout=20)
    finally:
        process.kill()
    assert process.returncode == 143 and 'reached' in stdout


@pytest.mark.parametrize('outcome', ['success', 'failure', 'cancelled', 'skipped', 'missing'])
def test_workflow_summary_does_not_accept_non_success(outcome):
    path = ROOT / '.github/workflows/test.yml'
    if not path.is_file():
        pytest.skip('workflow absent in installed bundle')
    workflow = yaml.safe_load(path.read_text())
    jobs = workflow['jobs']
    gate = jobs['ci-gate']
    results = {name: {'result': 'success'} for name in gate['needs']}
    if outcome == 'missing':
        results.pop('ros2-integration')
    else:
        results['ros2-integration']['result'] = outcome
    assert gate['if'] == 'always()'
    script = gate['steps'][0]['run'].split("<<'PYCODE'\n", 1)[1].rsplit('PYCODE', 1)[0]
    result = subprocess.run([sys.executable, '-S', '-c', script], capture_output=True,
                            env={**os.environ, 'JOB_RESULTS': json.dumps(results)}, timeout=5)
    assert (result.returncode == 0) == (outcome == 'success')
    integration = jobs['ros2-integration']
    assert integration['strategy']['matrix']['ros_distro'] == ['humble', 'jazzy', 'kilted', 'lyrical', 'rolling']
    assert integration['timeout-minutes'] == 35
    assert 'run_ros2_tests.sh' in integration['steps'][1]['run']
    assert integration['steps'][2]['if'] == 'always()'
    assert all(not step.get('continue-on-error') for step in integration['steps'])


def test_unit_job_is_bounded_without_removing_coverage_or_diagnostics():
    workflow = yaml.safe_load((ROOT / '.github/workflows/test.yml').read_text())
    job = workflow['jobs']['unit-tests']
    assert job['timeout-minutes'] == 12
    commands = '\n'.join(step.get('run', '') for step in job['steps'])
    assert 'timeout --signal=TERM --kill-after=10s 8m' in commands
    assert 'python tests/run_unit_tests.py 2 ' in commands
    assert 'faulthandler_timeout=60' in commands
    assert '--cov=scripts' in commands and job['env']['COVERAGE_FILE']
    combined = commands.index('python -m coverage combine\n')
    assert combined < commands.index('python -m coverage xml\n')
    assert combined < commands.index('python -m coverage report --show-missing --fail-under=90')
    assert '--junitxml=pytest-results-{part}.xml' in commands
    assert 'set -o pipefail' in commands
    assert any(step.get('if') == 'always()' and 'pytest-output.log' in step.get('with', {}).get('path', '')
               for step in job['steps'])


def test_context_gate_requires_real_measurement_and_preserves_failure():
    workflow = yaml.safe_load((ROOT / '.github/workflows/test.yml').read_text())
    steps = workflow['jobs']['lint-scripts']['steps']
    gate = next(step for step in steps if 'measure_context.py' in step.get('run', ''))
    assert 'set -o pipefail' in gate['run']
    assert 'timeout --signal=TERM --kill-after=5s 60s' in gate['run']
    assert workflow['jobs']['lint-scripts']['timeout-minutes'] == 10
    assert not gate.get('continue-on-error')
    assert any('tiktoken' in step.get('run', '') for step in steps)


def _seconds(value):
    return int(value[:-1]) * {'s': 1, 'm': 60}[value[-1]]


def _suite_budgets(text):
    """(limit, grace) of the build, the docker run and the in-container suite, per suite."""
    timed = re.findall(r'timeout --signal=TERM --kill-after=(\d+[sm]) (\d+[sm]) '
                       r'(docker \w+|bash tests/run_ros2_\w+\.sh)', text)
    budget = {}
    for grace, limit, cmd in timed:
        budget.setdefault(cmd, []).append((_seconds(limit), _seconds(grace)))
    return budget


def test_runtime_budgets_nest_inside_the_job_limit():
    # Under runner load the Humble suite needs ~1.7x its idle time; the runtime
    # budget must cover that, and image build plus runtime (with each kill
    # grace) must end before GitHub kills the job, so evidence still uploads.
    text = (ROOT / 'tests/run_ros2_tests.sh').read_text()
    budget = _suite_budgets(text)
    build = budget['docker buildx'][0]
    # Pair each docker run with the suite script it starts.
    runs = {suite: ((_seconds(run_limit), _seconds(run_grace)), (_seconds(limit), _seconds(grace)))
            for run_grace, run_limit, grace, limit, suite in re.findall(
                r'timeout --signal=TERM --kill-after=(\d+[sm]) (\d+[sm]) docker run.*?'
                r'timeout --signal=TERM --kill-after=(\d+[sm]) (\d+[sm]) bash tests/(run_ros2_\w+)\.sh',
                text, re.S)}
    core_run, core = runs['run_ros2_container_tests']
    reference_run, reference = runs['run_ros2_reference_tests']
    assert core == budget['bash tests/run_ros2_container_tests.sh'][0]
    assert core[0] >= 600
    assert core[0] + core[1] < core_run[0]
    assert reference[0] + reference[1] < reference_run[0]
    workflow = yaml.safe_load((ROOT / '.github/workflows/test.yml').read_text())
    setup_and_upload = 180
    for job, run in (('ros2-integration', core_run), ('ros2-reference', reference_run)):
        job_limit = workflow['jobs'][job]['timeout-minutes'] * 60
        assert sum(build) + sum(run) + setup_and_upload <= job_limit, job


def _gate_declarations():
    declared = []
    for path in sorted((ROOT / 'tests/reference_gates').glob('*.sh')):
        for match in re.finditer(r'^\s*gate_or_skip\s+(\S+)\s+(node|tool)\s+(\d+)\b',
                                 path.read_text(), re.M):
            declared.append((path.name, match.group(1), match.group(2), int(match.group(3))))
    return declared


def test_reference_gate_limits_fit_the_reference_suite_budget():
    """Every gate has a literal limit; their sum, each with the 10 s kill grace and
    process start/teardown allowance, stays inside the in-container suite limit."""
    text = (ROOT / 'tests/run_ros2_tests.sh').read_text()
    suite_limit = _suite_budgets(text)['bash tests/run_ros2_reference_tests.sh'][0][0]
    for path in (ROOT / 'tests/reference_gates').glob('*.sh'):
        for line in path.read_text().splitlines():
            if line.strip().startswith('gate_or_skip'):
                assert re.match(r'^\s*gate_or_skip\s+\S+\s+(node|tool)\s+\d+\s', line), (path.name, line)
    declared = _gate_declarations()
    names = [name for _, name, _, _ in declared]
    assert len(names) == len(set(names)), 'gate names must be unique'
    startup_and_teardown = 15
    assert sum(limit + 10 + startup_and_teardown for *_, limit in declared) <= suite_limit


def _gate_lib(tmp_path, script, distro='humble', unreleased=''):
    (tmp_path / 'unreleased.txt').write_text(unreleased)
    results = tmp_path / 'results.tsv'
    body = f"""set -eo pipefail
export ROS_DISTRO={distro} GATE_RESULTS={results} GATE_UNRELEASED={tmp_path / 'unreleased.txt'}
: > "$GATE_RESULTS"
source {ROOT / 'tests/ros2_gate_lib.sh'}
{script}
gate_summary
"""
    result = subprocess.run(['bash', '-c', body], capture_output=True, text=True, timeout=30)
    rows = [line.split('\t') for line in results.read_text().splitlines()] if results.exists() else []
    return result, rows


@pytest.mark.parametrize('distro,kind,command,expected', [
    ('humble', 'tool', 'true', 'EXECUTED'),
    ('humble', 'node', 'false', 'FAILED'),
    ('rolling', 'node', 'false', 'EXCLUDED'),
    ('rolling', 'tool', 'true', 'EXECUTED'),
    ('rolling', 'tool', 'bash -c "echo SKIP: import nav2_msgs; exit 77"', 'SKIPPED'),
    ('humble', 'tool', 'bash -c "echo SKIP: import nav2_msgs; exit 77"', 'FAILED'),
    ('rolling', 'node', 'bash -c "echo SKIP: import nav2_msgs; exit 77"', 'EXCLUDED'),
    ('jazzy', 'tool', 'bash -c "echo SKIP: unreleased ros-jazzy-x; exit 77"', 'SKIPPED'),
    ('jazzy', 'tool', 'bash -c "echo SKIP: unreleased ros-jazzy-y; exit 77"', 'FAILED'),
    ('jazzy', 'tool', 'bash -c "exit 77"', 'FAILED'),
    ('jazzy', 'tool', 'sleep 5', 'FAILED'),
])
def test_gate_classification_never_turns_failure_into_a_pass(tmp_path, distro, kind, command, expected):
    result, rows = _gate_lib(tmp_path, f"gate_or_skip g {kind} 2 {command}", distro, 'ros-jazzy-x\n')
    assert [row[0] for row in rows] == [expected]
    assert f'[{expected}] g {distro}' in result.stdout
    # A lone SKIPPED or EXCLUDED gate is not a pass either: the summary needs an executed gate.
    assert (result.returncode == 0) == (expected == 'EXECUTED')


def test_gate_summary_needs_an_executed_gate(tmp_path):
    result, rows = _gate_lib(tmp_path, 'gate_or_skip g tool 2 bash -c "echo SKIP: import m; exit 77"', 'rolling')
    assert [row[0] for row in rows] == ['SKIPPED']
    assert result.returncode != 0
    # Excluded and skipped gates together are no pass: nothing was executed.
    result, rows = _gate_lib(tmp_path, 'gate_or_skip a node 2 true\n'
                             'gate_or_skip b tool 2 bash -c "echo SKIP: import m; exit 77"', 'rolling')
    assert [row[0] for row in rows] == ['EXCLUDED', 'SKIPPED']
    assert result.returncode != 0 and 'No gate executed.' in result.stderr
    result, rows = _gate_lib(tmp_path, 'gate_or_skip a node 2 true\ngate_or_skip b tool 2 true', 'rolling')
    assert [row[0] for row in rows] == ['EXCLUDED', 'EXECUTED']
    assert result.returncode == 0
    result, _ = _gate_lib(tmp_path, 'gate_or_skip a tool 2 false\ngate_or_skip b tool 2 true')
    assert result.returncode != 0 and 'FAILED a' in result.stdout and '[EXECUTED] b humble' in result.stdout


def test_reference_deps_unreleased_is_recorded_but_an_install_failure_fails(tmp_path):
    binary = tmp_path / 'bin'
    binary.mkdir()
    for name, body in {
        'apt-get': 'if [[ "$1" == install && -n "$APT_FAIL" ]]; then exit 100; fi; echo "$@" >> "$CALLS"',
        'apt-cache': 'case "$2" in ros-humble-present) echo "  Candidate: 1.0";; *) echo "  Candidate: (none)";; esac',
        'dpkg-query': ('if [[ "$2" == *Status-Abbrev* ]]; then echo "ii  ros-humble-base"; '
                       'else echo "install ok installed"; fi'),
        'sleep': 'true',
        'rm': 'true',
    }.items():
        tool = binary / name
        tool.write_text('#!/usr/bin/env bash\n' + body + '\n')
        tool.chmod(0o755)
    listing = tmp_path / 'packages.txt'
    listing.write_text('# comment\nros-{distro}-present\nros-{distro}-absent  # unreleased\n')
    script = (ROOT / 'tests/install_reference_deps.sh').read_text().replace(
        '/opt/ros2-test-unreleased.txt', str(tmp_path / 'unreleased.txt'))
    (tmp_path / 'install.sh').write_text(script)
    env = {**os.environ, 'PATH': f'{binary}{os.pathsep}{os.environ["PATH"]}', 'ROS_DISTRO': 'humble',
           'CALLS': str(tmp_path / 'calls')}
    ok = subprocess.run(['bash', str(tmp_path / 'install.sh'), str(listing)], env=env,
                        capture_output=True, text=True, timeout=30)
    assert ok.returncode == 0, ok.stderr
    assert (tmp_path / 'unreleased.txt').read_text().split() == ['ros-humble-absent']
    calls = (tmp_path / 'calls').read_text()
    assert 'install -y --no-install-recommends ros-humble-present' in calls
    # The image's own ROS packages are brought to the same sync first.
    upgrade = 'install -y --no-install-recommends --only-upgrade ros-humble-base'
    assert upgrade in calls and calls.index(upgrade) < calls.index('ros-humble-present')
    bad = subprocess.run(['bash', str(tmp_path / 'install.sh'), str(listing)],
                         env={**env, 'APT_FAIL': '1'}, capture_output=True, text=True, timeout=30)
    assert bad.returncode != 0


def test_reference_suite_runs_in_its_own_image_and_required_job(docker_runner, monkeypatch):
    monkeypatch.setenv('ROS_TEST_SUITE', 'reference')
    result, calls, logs = docker_runner('humble')
    assert result.returncode == 0, result.stderr
    build = next(call for call in calls if call[:2] == ['buildx', 'build'])
    assert 'ROS_TEST_SUITE=reference' in build
    run = next(call for call in calls if call[0] == 'run')
    assert run[-2:] == ['bash', 'tests/run_ros2_reference_tests.sh']
    assert run[run.index('--network') + 1] == 'none'
    for flag in ('--privileged', '--device', '--cap-add'):
        assert flag not in run
    workflow = yaml.safe_load((ROOT / '.github/workflows/test.yml').read_text())
    job = workflow['jobs']['ros2-reference']
    assert job['strategy']['matrix']['ros_distro'] == ['humble', 'jazzy', 'kilted', 'lyrical', 'rolling']
    assert job['steps'][1]['env']['ROS_TEST_SUITE'] == 'reference'
    assert 'ros2-reference' in workflow['jobs']['ci-gate']['needs']
    assert "'ros2-reference'" in workflow['jobs']['ci-gate']['steps'][0]['run']
    text = (ROOT / 'tests/run_ros2_reference_tests.sh').read_text()
    assert 'source "$ROOT/tests/ros2_gate_lib.sh"' in text and 'gate_summary' in text


def test_no_runner_grants_device_or_privileges():
    for name in ('run_ros2_tests.sh', 'run_ros2_container_tests.sh', 'run_ros2_reference_tests.sh'):
        text = (ROOT / 'tests' / name).read_text()
        for flag in ('--privileged', '--device', '--cap-add', '/dev/tty', '--network host'):
            assert flag not in text, (name, flag)
    for path in (ROOT / 'tests/reference_gates').glob('*.sh'):
        for flag in ('--privileged', '--device', '--cap-add', 'sudo '):
            assert flag not in path.read_text(), (path.name, flag)


# Reference gates per sub-commit: {gate file: {gate name: kind}} and the time budget
# sum(limit + 25 s) of that file. Each sub-commit adds its own pair of constants; the
# two tests below read every _REFERENCE_GATES_* / _TIMEOUT_BLOCKS_* constant.
_REFERENCE_GATES_5A = {'5a-communication.sh': {'5a-tools': 'tool', '5a-build': 'tool', '5a-graph': 'node'}}
_TIMEOUT_BLOCKS_5A = {'5a-communication.sh': 270}


def _area_constants(prefix):
    return {name: value for name, value in sorted(globals().items()) if name.startswith(prefix)}


def test_reference_tier_b_gates_follow_rolling_rule():
    """Each area's gate file declares exactly its gates, with the kind that decides
    whether Rolling EXCLUDES them (node) or runs them (tool)."""
    declared = {}
    for path_name, name, kind, _ in _gate_declarations():
        declared.setdefault(path_name, {})[name] = kind
    constants = _area_constants('_REFERENCE_GATES_')
    assert constants
    for constant in constants.values():
        for path_name, gates in constant.items():
            assert declared.get(path_name) == gates, (path_name, declared.get(path_name))


def test_reference_gate_area_budgets():
    constants = _area_constants('_TIMEOUT_BLOCKS_')
    assert constants
    for constant in constants.values():
        for path_name, budget in constant.items():
            limits = [limit for name, _, _, limit in _gate_declarations() if name == path_name]
            assert limits and sum(limit + 25 for limit in limits) <= budget, (path_name, limits, budget)


# 5c reference gates ----------------------------------------------------------

_GATES_5C = 'tests/reference_gates/5c-nav-tf-sensor.sh'
_BUDGET_5C = 270  # sum(limit + 25) for this file's gates


def test_5c_gates_fit_their_budget_and_run_known_checks():
    declared = [(name, kind, limit) for path, name, kind, limit in _gate_declarations()
                if path == Path(_GATES_5C).name]
    assert {name: kind for name, kind, _ in declared} == {
        '5c-nav2-config': 'node', '5c-tf-listing': 'node', '5c-reference-compile': 'tool'}
    assert sum(limit + 25 for *_, limit in declared) <= _BUDGET_5C
    sys.path.insert(0, str(ROOT))
    from tests.check_reference_5c import CHECKS
    modes = re.findall(r'check_reference_5c\.py"\s+(\w+)\s*$', (ROOT / _GATES_5C).read_text(), re.M)
    assert sorted(modes) == sorted(CHECKS)
    packages = (ROOT / 'tests/ros2_reference_packages.txt').read_text().split('# 5c\n', 1)[1]
    listed = {line.strip() for line in packages.splitlines() if line.strip() and not line.startswith('#')}
    assert all(re.fullmatch(r'ros-\{distro\}-[a-z0-9-]+', p) for p in listed), listed


@pytest.mark.parametrize('mode,package', [
    ('nav2', 'ros-nodistro-nav2-controller'),
    ('tf', 'ros-nodistro-tf2-ros'),
    ('compile', 'ros-nodistro-message-filters'),
])
def test_5c_checker_reports_a_missing_package_as_its_first_line(mode, package):
    """The gate library accepts the skip only when the image build recorded the package as unreleased."""
    env = dict(os.environ, ROS_DISTRO='nodistro')
    result = subprocess.run([sys.executable, str(ROOT / 'tests/check_reference_5c.py'), mode],
                            capture_output=True, text=True, timeout=60, env=env)
    assert result.returncode == 77, result.stdout + result.stderr
    assert result.stdout.splitlines()[0] == 'SKIP: unreleased ' + package


@pytest.mark.parametrize('distro', ['humble', 'jazzy', 'kilted', 'lyrical', 'rolling'])
def test_5c_checker_selects_one_block_set_per_distro(distro, monkeypatch):
    sys.path.insert(0, str(ROOT))
    from tests import check_reference_5c as checker
    monkeypatch.setattr(checker, 'DISTRO', distro)
    names = [unit[0] for unit in checker._cpp_units()]
    if distro == 'humble':
        assert 'cartesian_jazzy_form_on_humble' in names and 'pick' not in names
    else:
        assert 'cartesian' in names and 'pick' in names
    if distro != 'rolling':  # Nav2 is not released on Rolling, and the gate is a node gate
        collision, dwb = checker._nav2_params()
        stamped = collision['collision_monitor']['ros__parameters'].get('enable_stamped_cmd_vel')
        assert (stamped is None) == (distro == 'humble')
        assert dwb['controller_server']['ros__parameters']['FollowPath']['critics']


def test_5c_compile_flags_never_shadow_a_system_header(tmp_path, monkeypatch):
    """A flat include/<pkg>/ with a header named like a system one (CycloneDDS's
    include/idl/string.h) is left out of -isystem; package layouts stay in."""
    sys.path.insert(0, str(ROOT))
    from tests import check_reference_5c as checker
    system = tmp_path / 'sys'
    system.mkdir()
    (system / 'string.h').write_text('')
    include = tmp_path / 'prefix' / 'include'
    for relative in ('idl/string.h', 'tf2_ros/tf2_ros/buffer.hpp', 'moveit_core/moveit/robot.hpp',
                     'moveit_core/moveit_core_export.h'):
        (include / relative).parent.mkdir(parents=True, exist_ok=True)
        (include / relative).write_text('')
    monkeypatch.setattr(checker, 'PREFIX', str(tmp_path / 'prefix'))
    monkeypatch.setattr(checker, '_system_include_dirs', lambda: [str(system)])
    flags = checker._include_flags()
    dirs = [flags[i + 1] for i, flag in enumerate(flags) if flag == '-isystem']
    assert str(include / 'idl') not in dirs
    assert {str(include / 'tf2_ros'), str(include / 'moveit_core'), str(include)} <= set(dirs)
    assert checker._system_include_dirs is not None and checker._shadows_a_system_header(
        str(include / 'idl'), [str(system)])


def test_5d_gates_fit_their_budget_and_steps_fit_the_node_gate():
    """5d: sum(limit + 25) of its two gates stays within 270 s, and the node gate's
    step limits plus each step's stop grace plus process start-up fit inside the
    gate limit (the outer timeout must never be what ends a healthy run)."""
    import ast
    declared = {name: (kind, limit) for path, name, kind, limit in _gate_declarations()
                if path == '5d-deploy-testing.sh'}
    assert set(declared) == {'5d-reference-runtime', '5d-reference-tools'}
    assert declared['5d-reference-runtime'][0] == 'node' and declared['5d-reference-tools'][0] == 'tool'
    assert sum(limit + 25 for _, limit in declared.values()) <= 270
    tree = ast.parse((ROOT / 'tests/check_reference_runtime_5d.py').read_text())
    consts = {target.id: ast.literal_eval(node.value) for node in tree.body if isinstance(node, ast.Assign)
              for target in node.targets if isinstance(target, ast.Name)
              and target.id in ('STEPS', 'STEP_GRACE_S')}
    steps, grace = consts['STEPS'], consts['STEP_GRACE_S']
    assert len({name for name, _ in steps}) == len(steps)
    # Bag files load the middleware (not loadable on Rolling here): a node-gate step,
    # never part of the tool gate that Rolling runs.
    assert 'bag_files_offline' in {name for name, _ in steps}
    tools = ast.parse((ROOT / 'tests/check_reference_tools_5d.py').read_text())
    main = next(node for node in tools.body if isinstance(node, ast.FunctionDef) and node.name == 'main')
    assert 'check_bags' not in {call.func.id for call in ast.walk(main)
                                if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)}
    startup_margin = 10  # interpreter, rclpy import and the joint_state_broadcaster probe
    assert sum(limit + grace for _, limit in steps) + startup_margin <= declared['5d-reference-runtime'][1]
