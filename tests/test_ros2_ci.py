"""Synthetic Docker transport tests; real ROS behavior is gated by the distro jobs."""

from contextlib import nullcontext
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from types import ModuleType, SimpleNamespace

import pytest
import yaml

from tests import check_generated_gtests, run_unit_tests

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
    cp:*) phase=cp ;;
esac
if [[ "$phase" == build ]]; then echo '#18 DONE -- synthetic output, not command success'; fi
if [[ "$phase" == "$DOCKER_FAIL" ]]; then exit "$DOCKER_CODE"; fi
if [[ "$phase" == cp ]]; then
    if [[ "$2" == *:/ws/gate-results.tsv && -n "$DOCKER_GATES" ]]; then printf "$DOCKER_GATES" > "$3"; else exit 1; fi
fi
printf 'synthetic Docker %s\\n' "$*"
''', encoding='utf-8')
    docker.chmod(0o755)
    env = {**os.environ, 'PATH': str(binary) + os.pathsep + os.environ['PATH'],
           'DOCKER_CALLS': str(tmp_path / 'calls.jsonl'), 'ROS_TEST_LOG_DIR': str(tmp_path / 'logs')}

    def run(*distros, failure='', code=23, gates=''):
        suite = {'ROS_TEST_SUITE': os.environ['ROS_TEST_SUITE']} if 'ROS_TEST_SUITE' in os.environ else {}
        result = subprocess.run(['bash', str(ROOT / 'tests/run_ros2_tests.sh'), *distros],
                                env={**env, **suite, 'DOCKER_FAIL': failure, 'DOCKER_CODE': str(code),
                                     'DOCKER_GATES': gates},
                                capture_output=True, text=True, timeout=15)
        path = Path(env['DOCKER_CALLS'])
        calls = [line.rstrip('\t').split('\t') for line in path.read_text().splitlines()] if path.exists() else []
        # The directory of this run, a new one in ROS_TEST_LOG_DIR.
        evidence = re.search(r'^ROS test evidence: (.+)$', result.stdout, re.M)
        return result, calls, evidence and Path(evidence.group(1))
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
    for command in ('python3 tests/run_unit_tests.py 4 ', 'colcon build', 'colcon test ',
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
    for count in (2, 4):
        parts = run_unit_tests.split(files, count)
        assert len(parts) == count and sorted(sum(parts, [])) == files
    collected = subprocess.run(
        [sys.executable, '-m', 'pytest', 'tests/', '--collect-only', '-q', '-p', 'no:cacheprovider'],
        cwd=ROOT, capture_output=True, text=True)
    assert {line.split('::')[0] for line in collected.stdout.splitlines() if '::' in line} <= {
        path.relative_to(ROOT).as_posix() for path in files}


def test_the_slow_unit_test_files_are_spread_over_the_parts(tmp_path):
    """A small file can be the slowest one: its size does not say how long it takes."""
    assert set(run_unit_tests.SECONDS) <= {path.name for path in (ROOT / 'tests').rglob('test_*.py')}
    slowest = sorted(run_unit_tests.SECONDS, key=run_unit_tests.SECONDS.get)[-4:]
    for name in slowest:
        (tmp_path / name).write_text('')
    for number in range(8):
        (tmp_path / f'test_other_{number}.py').write_text('#' * 50000)
    parts = run_unit_tests.split(tmp_path.glob('*.py'), 4)
    assert all(len({path.name for path in paths} & set(slowest)) == 1 for paths in parts), parts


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


@pytest.mark.parametrize('job', ['ros2-integration', 'unit-tests', 'unit-coverage', 'windows-installer',
                                 'windows-files'])
@pytest.mark.parametrize('outcome', ['success', 'failure', 'cancelled', 'skipped', 'missing'])
def test_workflow_summary_does_not_accept_non_success(job, outcome):
    path = ROOT / '.github/workflows/test.yml'
    if not path.is_file():
        pytest.skip('workflow absent in installed bundle')
    workflow = yaml.safe_load(path.read_text())
    jobs = workflow['jobs']
    gate = jobs['ci-gate']
    results = {name: {'result': 'success'} for name in gate['needs']}
    if outcome == 'missing':
        results.pop(job)
    else:
        results[job]['result'] = outcome
    assert gate['if'] == 'always()'
    script = gate['steps'][0]['run'].split("<<'PYCODE'\n", 1)[1].rsplit('PYCODE', 1)[0]
    result = subprocess.run([sys.executable, '-S', '-c', script], capture_output=True,
                            env={**os.environ, 'JOB_RESULTS': json.dumps(results)}, timeout=5)
    assert (result.returncode == 0) == (outcome == 'success')
    integration = jobs['ros2-integration']
    assert integration['strategy']['matrix']['ros_distro'] == ['humble', 'jazzy', 'kilted', 'lyrical', 'rolling']
    assert integration['timeout-minutes'] == 40
    assert 'run_ros2_tests.sh' in integration['steps'][1]['run']
    assert integration['steps'][2]['if'] == 'always()'
    assert all(not step.get('continue-on-error') for step in integration['steps'])


def test_unit_job_is_bounded_without_removing_coverage_or_diagnostics():
    workflow = yaml.safe_load((ROOT / '.github/workflows/test.yml').read_text())
    job, coverage = workflow['jobs']['unit-tests'], workflow['jobs']['unit-coverage']
    assert job['timeout-minutes'] == 12 and coverage['timeout-minutes'] <= 5
    commands = '\n'.join(step.get('run', '') for step in job['steps'])
    assert 'timeout --signal=TERM --kill-after=10s 8m' in commands
    assert 'python tests/run_unit_tests.py 4 ' in commands
    assert 'faulthandler_timeout=60' in commands
    assert '--cov=scripts' in commands and job['env']['COVERAGE_FILE']
    assert '--junitxml=pytest-results-{part}.xml' in commands
    assert 'set -o pipefail' in commands
    kept, = [step['with']['path'].split() for step in job['steps']
             if step.get('if') == 'always()' and 'upload-artifact' in step.get('uses', '')]
    assert {'pytest-output.log', 'pytest-results-*.xml', 'test-environment.txt'} < set(kept)
    # The coverage data goes with them, under the name that the next job looks for.
    data = Path(job['env']['COVERAGE_FILE']).name
    assert 'cp "$COVERAGE_FILE".* .\n' in commands and data + '.*' in kept
    assert Path(coverage['env']['COVERAGE_FILE']).name == data
    commands = '\n'.join(step.get('run', '') for step in coverage['steps'])
    combined = commands.index('python -m coverage combine unit-evidence/*/\n')
    assert commands.index('python tests/check_unit_evidence.py unit-evidence') < combined
    assert combined < commands.index('python -m coverage xml\n')
    assert combined < commands.index('python -m coverage report --show-missing --fail-under=90')
    download, = [step['with'] for step in coverage['steps'] if 'download-artifact' in step.get('uses', '')]
    # Merged into one directory, the files of one shard would replace those of the other.
    assert download['path'] == 'unit-evidence' and not download.get('merge-multiple')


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
    assert core[0] >= 900  # the unit tests alone took 530 s on a slow runner, the other gates take up to 200 s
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


def _gate_lib(tmp_path, gates, distro='humble', unreleased='', after=':'):
    """(result, rows) of a run of this gate file, with the shell commands *after* before the summary."""
    (tmp_path / 'unreleased.txt').write_text(unreleased)
    results = tmp_path / 'results.tsv'
    (tmp_path / 'gates').mkdir(exist_ok=True)
    (tmp_path / 'gates/gates.sh').write_text(gates + '\n')
    body = f"""set -eo pipefail
export ROS_DISTRO={distro} GATE_RESULTS={results} GATE_UNRELEASED={tmp_path / 'unreleased.txt'}
export GATE_DIR={tmp_path / 'gates'}
: > "$GATE_RESULTS"
source {ROOT / 'tests/ros2_gate_lib.sh'}
source "$GATE_DIR/gates.sh"
{after}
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


@pytest.mark.parametrize('distro,edit,problem', [
    ('humble', ':', None),
    ('rolling', ':', None),
    ('humble', r'sort -r -o "$GATE_RESULTS" "$GATE_RESULTS"', None),
    ('humble', r"sed -i 's/^EXECUTED\(\ttool-a.*\)/SKIPPED\1import m/' $GATE_RESULTS", None),
    ('humble', "sed -i /node-a/d $GATE_RESULTS", 'node-a: 0 valid rows'),
    ('humble', "sed -i s/tool-b/tool-a/ $GATE_RESULTS", 'tool-a: 2 valid rows'),
    ('humble', "sed -i s/tool-b/tool-a/ $GATE_RESULTS", 'tool-b: 0 valid rows'),
    ('humble', "sed -i /tool-a/p $GATE_RESULTS", 'tool-a: 2 valid rows'),
    ('humble', "sed 's/tool-a/tool/;1q' $GATE_RESULTS >> $GATE_RESULTS", 'undeclared gate: tool'),
    ('humble', "sed -i 's/humble/jazzy/' $GATE_RESULTS", 'tool-a: row of another distribution: jazzy'),
    ('humble', "sed -i '/tool-b/s/EXECUTED/ERROR/' $GATE_RESULTS", 'tool-b: unknown state ERROR'),
    ('humble', "sed -i '/tool-b/s/EXECUTED/executed/' $GATE_RESULTS", 'tool-b: unknown state executed'),
    ('humble', "sed -i '/tool-b/s/EXECUTED//' $GATE_RESULTS", 'tool-b: unknown state '),
    ('humble', r"sed -i '/tool-b/s/\t[0-9]*\t$//' $GATE_RESULTS", 'damaged row: EXECUTED\ttool-b\thumble'),
    ('humble', r"sed -i '/tool-b/s/$/\tx/' $GATE_RESULTS", 'damaged row: EXECUTED\ttool-b\thumble'),
    ('humble', r"sed -i '/tool-b/s/[0-9]*\t$/soon\t/' $GATE_RESULTS", 'damaged row: EXECUTED\ttool-b\thumble'),
    ('humble', "echo >> $GATE_RESULTS", 'damaged row: '),
    ('humble', "sed -i '/tool-b/s/EXECUTED/SKIPPED/' $GATE_RESULTS", 'tool-b: SKIPPED with the reason ""'),
    ('humble', "sed -i '/tool-b/s/$/exit 1/' $GATE_RESULTS", 'tool-b: EXECUTED with the reason "exit 1"'),
    ('humble', r"sed -i 's/^EXECUTED\(\tnode-a.*\)/EXCLUDED\1x/' $GATE_RESULTS", 'a node gate cannot be EXCLUDED'),
    ('rolling', r"sed -i 's/^EXECUTED\(\ttool-a.*\)/EXCLUDED\1x/' $GATE_RESULTS", 'a tool gate cannot be EXCLUDED'),
    ('rolling', r"sed -i 's/^EXCLUDED\(\tnode-a\trolling\t0\t\).*/EXECUTED\1/' $GATE_RESULTS",
     'a node gate cannot be EXECUTED on rolling'),
    ('humble', 'unlink $GATE_RESULTS', ''),
])
def test_gate_summary_needs_one_valid_row_for_each_declared_gate(tmp_path, distro, edit, problem):
    result, _ = _gate_lib(tmp_path, 'gate_or_skip tool-a tool 2 true\ngate_or_skip node-a node 2 true\n'
                          'gate_or_skip tool-b tool 2 true', distro, after=edit)
    assert (result.returncode == 0) == (problem is None), result.stdout + result.stderr
    assert (problem or '') in result.stderr


@pytest.mark.parametrize('gates,passes', [
    ('# gate_or_skip old tool 2 true\nif true; then\n    gate_or_skip b tool 2 \\\n        true\nfi', True),
    ('if false; then\n    gate_or_skip b tool 2 true\nfi', False),
    ('if false; then\ngate_or_skip b tool 2 true\nfi', False),
    ('if false; then gate_or_skip b tool 2 true; fi', False),
    ('false && gate_or_skip b tool 2 true || true', False),
    ('for name in b; do gate_or_skip "$name" tool 2 true; done', False),
    ('gate_or_skip b tool 2 true\ngate_or_skip b tool 2 true', False),
    ('gate_or_skip b tools 2 true', False),
], ids=['harmless', 'if-false-indented', 'if-false', 'one-line', 'and-list', 'name-from-a-loop', 'twice',
        'unknown-kind'])
def test_a_gate_that_does_not_run_as_declared_fails_the_suite(tmp_path, gates, passes):
    result, _ = _gate_lib(tmp_path, 'gate_or_skip a tool 2 true\n' + gates)
    assert (result.returncode == 0) is passes, result.stdout + result.stderr


def test_a_tab_in_a_skip_reason_does_not_damage_the_row(tmp_path):
    result, rows = _gate_lib(tmp_path, "gate_or_skip a tool 2 true\n"
                             "gate_or_skip b tool 2 bash -c \"printf 'SKIP: import m\\tn'; exit 77\"", 'rolling')
    assert result.returncode == 0, result.stderr
    assert rows[1][0] == 'SKIPPED' and rows[1][4:] == ['import m n']


# What each gate has to start, written down apart from the gate files: {name: (kind, command)}.
_GATES = {
    'launch-w05-underscore-launch-file': ('tool', 'python3 tests/check_launch_w05.py'),
    'sros2-enclave-runtime': (
        'node', 'env -u ROS_SECURITY_ENCLAVE_OVERRIDE python3 tests/check_generated_sros2.py'),
    '5a-tools': ('tool', 'python3 tests/check_5a_reference.py tools'),
    '5a-build': ('tool', 'bash tests/check_5a_build.sh'),
    '5a-graph': ('node', 'python3 tests/check_5a_reference.py graph /ws/5a'),
    '5b-static': ('tool', 'python3 tests/check_reference_5b_static.py'),
    '5b-control-mock': ('node', 'python3 tests/check_reference_5b_control.py'),
    '5b-safety-runtime': ('node', 'python3 tests/check_reference_5b_safety.py'),
    '5c-nav2-config': ('node', 'python3 tests/check_reference_5c.py nav2'),
    '5c-tf-listing': ('node', 'python3 tests/check_reference_5c.py tf'),
    '5c-reference-compile': ('tool', 'python3 tests/check_reference_5c.py compile'),
    '5d-reference-runtime': ('node', 'python3 tests/check_reference_runtime_5d.py'),
    '5d-reference-tools': ('tool', 'python3 tests/check_reference_tools_5d.py'),
}


def _reference_suite(tmp_path, distro, edit=None):
    """(result, {gate: (kind, command)} it started) of a copy of run_ros2_reference_tests.sh.

    A `timeout` that only prints the command it is given stands in for every gate."""
    tests, binary = tmp_path / 'tests', tmp_path / 'bin'
    shutil.copytree(ROOT / 'tests/reference_gates', tests / 'reference_gates')
    shutil.copy(ROOT / 'tests/ros2_gate_lib.sh', tests)
    script = (ROOT / 'tests/run_ros2_reference_tests.sh').read_text()
    (tests / 'run.sh').write_text(re.sub(r'(?<![\w/])/(ws|opt)/', f'{tmp_path}/\\1/', script).replace(
        'mkdir -p /ws', f'mkdir -p {tmp_path}/ws'))
    setup = tmp_path / 'opt/ros' / distro / 'setup.bash'
    setup.parent.mkdir(parents=True)
    setup.touch()
    binary.mkdir()
    for name, body in {'timeout': 'printf "%s " "started:" "${@:4}"; echo', 'dpkg-query': 'true'}.items():
        (binary / name).write_text('#!/usr/bin/env bash\n' + body + '\n')
        (binary / name).chmod(0o755)
    if edit:
        edit(tests / 'reference_gates')
    env = {key: value for key, value in os.environ.items() if not key.startswith('GATE_')}
    result = subprocess.run(['bash', str(tests / 'run.sh')], capture_output=True, text=True, timeout=30, env={
        **env, 'PATH': f'{binary}{os.pathsep}{os.environ["PATH"]}', 'ROS_DISTRO': distro})
    started = re.findall(r'^=== gate (\S+) \((\w+), limit \d+s\) ===\nstarted: (.*) $', result.stdout, re.M)
    assert (tmp_path / 'ws/gate-results.tsv').is_file(), result.stderr
    return result, {name: (kind, cmd.replace(f'{tmp_path}/', '')) for name, kind, cmd in started}


@pytest.mark.parametrize('distro', ['humble', 'jazzy', 'kilted', 'lyrical', 'rolling'])
def test_reference_suite_starts_the_check_each_gate_is_named_for(tmp_path, distro):
    result, started = _reference_suite(tmp_path, distro)
    assert result.returncode == 0, result.stdout + result.stderr
    assert started == {name: gate for name, gate in _GATES.items() if distro != 'rolling' or gate[0] == 'tool'}
    rows = [line.split('\t') for line in (tmp_path / 'ws/gate-results.tsv').read_text().splitlines()]
    assert {name: status for status, name, *_ in rows} == {
        name: 'EXECUTED' if name in started else 'EXCLUDED' for name in _GATES}


@pytest.mark.parametrize('before,after,reason', [
    ('if false; then\n', 'fi\n', '5b-static: 0 valid rows'),
    ('', 'exit 0\n', 'ended before its summary'),
], ids=['if-false', 'exit-0'])
def test_reference_suite_fails_when_a_file_ends_or_skips_gates(tmp_path, before, after, reason):
    def edit(gates):
        path = gates / '5b-control-safety.sh'
        path.write_text(before + path.read_text() + after)

    result, started = _reference_suite(tmp_path, 'jazzy', edit)
    assert started and set(started) < set(_GATES)
    assert result.returncode != 0 and reason in result.stderr


# Mock package tools that fail as the real ones do: an update that misses an index is an error
# only with --error-on=any, a name in no index prints nothing and exits 0, and dpkg-query
# exits 1 for a pattern (third argument) that matches nothing.
_PACKAGE_TOOLS = {
    'apt-get': '''echo "$@" >> "$CALLS"
case "$1" in
    install) [[ -z "$APT_FAIL" ]] || exit 100 ;;
    update)
        : > "$CALLS.indexed"
        if [[ $(grep -c ^update "$CALLS") -le "${BROKEN_UPDATES:-0}" ]]; then
            unlink "$CALLS.indexed"
            [[ "$*" != *--error-on=any* ]] || exit 100
        fi ;;
esac''',
    'apt-cache': '''[[ -z "$CACHE_FAIL" ]] || exit 100
[[ -e "$CALLS.indexed" ]] || exit 0
case "$2" in
    ros-humble-present) printf '%s:\\n  Installed: (none)\\n  %s\\n' "$2" "${CANDIDATE:-Candidate: 1.0}" ;;
    ros-humble-virtual) printf '%s:\\n  Installed: (none)\\n  Candidate: (none)\\n' "$2" ;;
esac''',
    'dpkg-query': '''if [[ "$2" != *Status-Abbrev* ]]; then echo "install ok installed"; exit; fi
[[ -z "$QUERY_FAIL" ]] || exit 2
[[ -z "$ROS_INSTALLED" ]] || printf 'ii  %s\\nun  ros-humble-gone\\n' "$ROS_INSTALLED"
if [[ $# -eq 2 ]]; then echo "ii  ros-jazzy-other"; elif [[ -z "$ROS_INSTALLED" ]]; then exit 1; fi''',
    'sleep': 'true',
    'rm': 'true',
}


def _install_deps(tmp_path, **env):
    """(result, unreleased packages, apt-get calls) of install_reference_deps.sh with the mock tools."""
    binary = tmp_path / 'bin'
    binary.mkdir()
    for name, body in _PACKAGE_TOOLS.items():
        tool = binary / name
        tool.write_text('#!/usr/bin/env bash\n' + body + '\n')
        tool.chmod(0o755)
    listing = tmp_path / 'packages.txt'
    listing.write_text('# comment\nros-{distro}-present\nros-{distro}-absent  # unreleased\nros-{distro}-virtual\n')
    unreleased, calls = tmp_path / 'unreleased.txt', tmp_path / 'calls'
    script = (ROOT / 'tests/install_reference_deps.sh').read_text().replace(
        '/opt/ros2-test-unreleased.txt', str(unreleased))
    (tmp_path / 'install.sh').write_text(script)
    result = subprocess.run(
        ['bash', str(tmp_path / 'install.sh'), str(listing)], capture_output=True, text=True, timeout=30,
        env={**os.environ, 'PATH': f'{binary}{os.pathsep}{os.environ["PATH"]}', 'ROS_DISTRO': 'humble',
             'CALLS': str(calls), 'ROS_INSTALLED': 'ros-humble-base', **env})
    return result, unreleased.read_text().split(), calls.read_text().splitlines()


@pytest.mark.parametrize('env,updates', [({}, 1), ({'BROKEN_UPDATES': '2'}, 3), ({'ROS_INSTALLED': ''}, 1)],
                         ids=['first-try', 'index-back-on-the-third-try', 'no-ros-package-yet'])
def test_reference_deps_records_what_the_complete_index_does_not_have(tmp_path, env, updates):
    result, unreleased, calls = _install_deps(tmp_path, **env)
    assert result.returncode == 0, result.stderr
    assert unreleased == ['ros-humble-absent', 'ros-humble-virtual']
    assert [call.split()[0] for call in calls[:updates + 1]] == ['update'] * updates + ['install']
    # The image's own ROS packages are brought to the same sync first.
    install = 'install -y --no-install-recommends '
    upgrade = [] if 'ROS_INSTALLED' in env else [install + '--only-upgrade ros-humble-base']
    assert calls[updates:] == upgrade + [install + 'ros-humble-present']


@pytest.mark.parametrize('env,recorded', [
    ({'BROKEN_UPDATES': '3'}, []), ({'QUERY_FAIL': '1'}, []), ({'CACHE_FAIL': '1'}, []),
    ({'CANDIDATE': 'Kandidat: 1.0'}, []),
    ({'APT_FAIL': '1', 'ROS_INSTALLED': ''}, ['ros-humble-absent', 'ros-humble-virtual']),
], ids=['index-missing', 'dpkg-query', 'apt-cache', 'unreadable-answer', 'install'])
def test_reference_deps_failure_is_never_an_unreleased_package(tmp_path, env, recorded):
    result, unreleased, calls = _install_deps(tmp_path, **env)
    assert result.returncode != 0
    assert unreleased == recorded
    assert 'BROKEN_UPDATES' not in env or [call.split()[0] for call in calls] == ['update'] * 3


def test_reference_suite_runs_in_its_own_image_and_required_job(docker_runner, monkeypatch):
    monkeypatch.setenv('ROS_TEST_SUITE', 'reference')
    result, calls, logs = docker_runner('humble', gates=GATES)
    assert result.returncode == 0 and '[PASS]' in result.stdout, result.stderr
    assert (logs / 'humble/gate-results.tsv').read_text().count('\n') == 3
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


def _gate_rows(*rows, distro='humble'):
    """gate-results.tsv as an argument of printf, one (status, gate) per row."""
    return ''.join(f'{status}\\t{gate}\\t{distro}\\t3\\t\\n' for status, gate in rows)


GATES = _gate_rows(('EXECUTED', 'a'), ('EXCLUDED', 'b'), ('SKIPPED', 'c'))


@pytest.mark.parametrize('failure,gates', [
    ('cp', GATES),
    ('', ''),
    ('', GATES.replace('humble', 'jazzy')),
    ('', GATES + 'EXECUTED\\td\\thumble\\n'),
    ('', GATES.replace('SKIPPED', 'ERROR')),
    ('', GATES.replace('SKIPPED', 'FAILED')),
    ('', GATES + GATES),
    ('', _gate_rows(('EXCLUDED', 'b'), ('SKIPPED', 'c'))),
], ids=['copy-fails', 'no-file', 'another-distro', 'cut-off-row', 'unknown-status', 'failed-gate', 'gates-twice',
        'nothing-executed'])
def test_a_passing_reference_suite_needs_its_own_gate_results(docker_runner, tmp_path, monkeypatch, failure, gates):
    old = tmp_path / 'logs/humble/gate-results.tsv'  # where earlier versions of the runner put it
    old.parent.mkdir(parents=True)
    old.write_text('of an earlier run\n')
    monkeypatch.setenv('ROS_TEST_SUITE', 'reference')
    _, _, earlier = docker_runner('humble', gates=GATES)
    result, calls, logs = docker_runner('humble', failure=failure, gates=gates)
    assert result.returncode == 1 and '[PASS]' not in result.stdout
    assert 'gate-results.tsv is missing or not valid' in result.stderr
    assert (logs / 'humble/exit-code.txt').read_text() == '1\n'
    assert (logs / 'humble/gate-results.tsv').exists() is bool(gates and not failure)
    assert ['rm', '-f'] in [call[:2] for call in calls[-3:]] and calls[-1][:2] == ['image', 'rm']
    # Nothing of the earlier runs is used, changed or removed.
    assert old.read_text() == 'of an earlier run\n'
    assert logs != earlier and (earlier / 'humble/gate-results.tsv').read_text().startswith('EXECUTED\ta\t')


@pytest.mark.parametrize('suite', ['core', 'reference'])
@pytest.mark.parametrize('failure,gates', [('run', ''), ('run', GATES), ('run', GATES.replace('SKIPPED', 'FAILED'))],
                         ids=['nothing-to-copy', 'copied', 'failed-gate'])
def test_collecting_evidence_keeps_the_exit_code_of_the_suite(docker_runner, monkeypatch, suite, failure, gates):
    monkeypatch.setenv('ROS_TEST_SUITE', suite)
    result, _, logs = docker_runner('humble', failure=failure, code=24, gates=gates)
    assert result.returncode == 1 and 'failed or timed out (24)' in result.stderr
    assert (logs / 'humble/exit-code.txt').read_text() == '24\n'
    assert (logs / 'humble/gate-results.tsv').exists() is (suite == 'reference' and bool(gates))


def test_the_core_suite_needs_no_gate_results(docker_runner):
    result, calls, logs = docker_runner('humble', failure='cp')
    assert result.returncode == 0 and '[PASS]' in result.stdout
    assert not (logs / 'humble/gate-results.tsv').exists()
    assert not any('gate-results.tsv' in argument for call in calls for argument in call)


def test_ci_uploads_the_directory_in_which_the_runner_makes_its_own(docker_runner, tmp_path):
    _, _, logs = docker_runner('humble')
    assert logs.parent == tmp_path / 'logs'
    assert not logs.name.startswith('.')  # upload-artifact leaves hidden files out
    jobs = yaml.safe_load((ROOT / '.github/workflows/test.yml').read_text())['jobs']
    for job in ('ros2-integration', 'ros2-reference'):
        run, upload = jobs[job]['steps'][1:3]
        assert upload['with']['path'].rstrip('/') == run['env']['ROS_TEST_LOG_DIR'], job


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
    assert names.count('moveit_blocks') == 1  # pick() and the other MoveIt blocks, in the form of this distro
    if distro == 'humble':
        assert 'cartesian_jazzy_form_on_humble' in names and 'cartesian_humble_form' in names
    else:
        assert 'cartesian' in names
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


# Outcomes the reference and core gates must not take for the one they are after ----------
#
# The checks are the real ones. What they start or import is replaced, so that a check sees
# an outcome which looks like the expected one but has another cause.

def _install(monkeypatch, modules):
    """Stand-in modules {dotted name: attributes}; a parent package has to come first."""
    for name, attributes in modules.items():
        module = ModuleType(name)
        module.__path__ = []
        for key, value in attributes.items():
            setattr(module, key, value)
        monkeypatch.setitem(sys.modules, name, module)
        if '.' in name:
            parent, child = name.rsplit('.', 1)
            setattr(sys.modules[parent], child, module)


CRITICS_REFUSED = '[ERROR] [controller_server]: Original error: No critics defined for FollowPath\n'


def _check_nav2(monkeypatch, last_answer, last_output, lingers=0):
    """check_nav2() with nodes that configure, but for the last one: it gives this answer
    (None: none at all) and prints this output. The first controller_server is seen in the graph
    *lingers* more times after it was stopped, and a request sent until then is lost to it."""
    from tests import check_reference_5c as checker
    answers = [True, True, last_answer]
    outputs = ['', '', last_output]
    stopped = ['controller_server'] * lingers

    class Process:
        pid = 0

        def __init__(self, _command, stdout=None, **_kwargs):
            text = outputs.pop(0)
            if hasattr(stdout, 'write'):
                stdout.write(text)

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    def call_async(_request):
        answer = answers.pop(0)
        if stopped and not answers:
            answer = None
        return SimpleNamespace(done=lambda: answer is not None,
                               result=lambda: None if answer is None else SimpleNamespace(success=answer))

    class Node:
        def __init__(self, _name):
            pass

        def create_client(self, _type, _name):
            return SimpleNamespace(wait_for_service=lambda timeout_sec: True, call_async=call_async)

        def get_publishers_info_by_topic(self, _topic):
            return [SimpleNamespace(topic_type='geometry_msgs/msg/TwistStamped')]

        get_subscriptions_info_by_topic = get_publishers_info_by_topic

        def get_node_names(self):
            return ['reference_5c_probe', *([stopped.pop()] if stopped else [])]

        def destroy_node(self):
            pass

    request = SimpleNamespace(transition=SimpleNamespace(id=0))
    _install(monkeypatch, {
        'rclpy': {name: lambda *args, **kwargs: None for name in
                  ('init', 'shutdown', 'spin_once', 'spin_until_future_complete')},
        'rclpy.node': {'Node': Node}, 'lifecycle_msgs': {},
        'lifecycle_msgs.msg': {'Transition': SimpleNamespace(TRANSITION_CONFIGURE=1)},
        'lifecycle_msgs.srv': {'ChangeState': SimpleNamespace(Request=lambda: request)}})
    monkeypatch.setattr(checker, 'DISTRO', 'jazzy')
    monkeypatch.setattr(checker, 'require', lambda _packages: None)
    monkeypatch.setattr(checker, 'refused', lambda: False)
    monkeypatch.setattr(checker.subprocess, 'Popen', Process)
    monkeypatch.setenv('ROS_DOMAIN_ID', '84')
    return checker.check_nav2()


@pytest.mark.parametrize('answer,output,lingers,failure', [
    (None, CRITICS_REFUSED, 0, 'did not answer'),
    (False, '[ERROR] [local_costmap]: plugin obstacle_layer failed to load\n', 0, 'not for the missing critics'),
    (True, '', 0, 'configured without critics'),
    (True, '', 3, 'configured without critics'),
], ids=['no-answer', 'refused-by-the-costmap', 'configured', 'configured-after-the-first-node-left'])
def test_5c_nav2_control_needs_a_refusal_that_names_the_critics(monkeypatch, answer, output, lingers, failure):
    failures = _check_nav2(monkeypatch, answer, output, lingers)
    assert len(failures) == 1 and failure in failures[0]


@pytest.mark.parametrize('output', [
    CRITICS_REFUSED, '[ERROR] [controller_server]: Parameter FollowPath.critics not in overrides\n'])
def test_5c_nav2_control_accepts_the_documented_refusal(monkeypatch, output):
    assert _check_nav2(monkeypatch, False, output) == []


NO_OVERLOAD = "x.cpp:9:3: error: no matching function for call to 'MoveGroupInterface::computeCartesianPath(int)'\n"


@pytest.mark.parametrize('name,returncode,stderr,held', [
    ('cartesian_jazzy_form_on_humble', 1, NO_OVERLOAD, True),
    ('cartesian_jazzy_form_on_humble', 0, '', False),
    ('cartesian_jazzy_form_on_humble', 1,
     'g++: fatal error: Killed signal terminated program cc1plus\ncompilation terminated.\n', False),
    ('cartesian_jazzy_form_on_humble', 1,
     "x.cpp:1:10: fatal error: moveit/move_group_interface/move_group_interface.h: No such file or directory\n"
     '    9 | move_group.computeCartesianPath(\n', False),
    ('cartesian_humble_form', 0, '', True),
    ('cartesian_humble_form', 1, NO_OVERLOAD, False),
], ids=['no-such-overload', 'compiled', 'compiler-killed', 'missing-header', 'humble-form', 'humble-form-rejected'])
def test_5c_compile_unit_holds_only_with_the_result_it_expects(monkeypatch, tmp_path, name, returncode, stderr, held):
    from tests import check_reference_5c as checker
    monkeypatch.setattr(checker, 'DISTRO', 'humble')
    unit = next(unit for unit in checker._cpp_units() if unit[0] == name)
    monkeypatch.setattr(checker.subprocess, 'run', lambda command, **_kwargs:
                        subprocess.CompletedProcess(command, returncode, '', stderr))
    assert (checker._compile(unit, [], str(tmp_path)) is None) is held


def _gate_5a(monkeypatch, distro):
    from tests import check_5a_reference as gate
    monkeypatch.setattr(gate, 'DISTRO', distro)
    monkeypatch.setattr(gate, 'unreleased', lambda _package: False)
    return gate, gate.Report()


P05_LIST = re.findall(r'^  \{"(\w+)", \1\},$',
                      (ROOT / 'tests/fixtures/ros2_5a/driver_real.cpp').read_text(), re.M)


@pytest.mark.parametrize('listed,complete', [(P05_LIST, True), (P05_LIST[:-1], False), ([], False)],
                         ids=['all', 'one-missing', 'none'])
def test_5a_p05_needs_every_scenario_of_the_driver(monkeypatch, tmp_path, listed, complete):
    gate, report = _gate_5a(monkeypatch, 'jazzy')
    driver = tmp_path / 'install/p05_harness/lib/p05_harness/p05_driver'
    driver.parent.mkdir(parents=True)
    (tmp_path / 'install/setup.bash').touch()
    driver.write_text('#!/bin/bash\nif [[ $1 == --list ]]; then echo "%s"; else echo "DONE $1 PASS"; fi\n'
                      % '\n'.join(listed))
    driver.chmod(0o755)
    gate.check_p05(report, tmp_path)
    assert P05_LIST and (report.failed == []) is complete, report.lines


CLIENT_LIST = re.findall(r'^    \{"(\w+)", \1\},$',
                         (ROOT / 'tests/fixtures/ros2_5a/driver_clients_real.cpp').read_text(), re.M)
RT_LIST = re.findall(r'^      \{"(\w+)", \1\},$',
                     (ROOT / 'tests/fixtures/rclcpp_async_stub/driver_executor.cpp').read_text(), re.M)


@pytest.mark.parametrize('check,program,names', [
    ('check_clients', 'clients_driver', CLIENT_LIST), ('check_rt_executor', 'rt_executor_driver', RT_LIST)])
def test_5a_drivers_need_every_scenario_to_pass(monkeypatch, tmp_path, check, program, names):
    gate, _ = _gate_5a(monkeypatch, 'jazzy')
    driver = tmp_path / 'install/p05_harness/lib/p05_harness' / program
    driver.parent.mkdir(parents=True)
    (tmp_path / 'install/setup.bash').touch()
    failed = {}
    for case, listed, broken in (('all', names, 'none'), ('one-missing', names[:-1], 'none'),
                                 ('one-fails', names, names[0])):
        driver.write_text('#!/bin/bash\nif [[ $1 == --list ]]; then echo "%s"; else [[ $1 != %s ]]; fi\n'
                          % ('\n'.join(listed), broken))
        driver.chmod(0o755)
        report = gate.Report()
        getattr(gate, check)(report, tmp_path)
        failed[case] = len(report.failed)
    assert failed == {'all': 0, 'one-missing': 1, 'one-fails': 1}


class _Graph:
    """As much of rclpy as check_rclpy_graph() uses, all endpoints in one process and in simulated
    time: Rate.sleep() takes *sleeps* in turn, and a line that a node logs arrives on /rosout as
    the (name, text) that *rosout* makes of it, or not at all."""

    def __init__(self, monkeypatch, gate, sleeps, rosout):
        import threading
        self.subscriptions, self.stopped = [], threading.Event()
        self.now, self.sleeps, self.rosout = 0.0, iter(sleeps), rosout
        monkeypatch.setattr(gate, 'time', SimpleNamespace(monotonic=lambda: self.now, sleep=self.sleep))
        undeclared = type('ParameterNotDeclaredException', (Exception,), {})
        reliability = SimpleNamespace(RELIABLE='reliable', BEST_EFFORT='best effort')
        self.undeclared, self.reliability = undeclared, reliability
        _install(monkeypatch, {
            'rclpy': {'init': lambda: None, 'shutdown': lambda: None, 'create_node': self.node},
            'rclpy.executors': {'SingleThreadedExecutor': lambda: SimpleNamespace(
                add_node=lambda _node: None, spin=self.stopped.wait, shutdown=self.stopped.set)},
            'rclpy.exceptions': {'ParameterNotDeclaredException': undeclared},
            'rclpy.qos': {'QoSProfile': SimpleNamespace, 'ReliabilityPolicy': reliability,
                          'DurabilityPolicy': SimpleNamespace(TRANSIENT_LOCAL='transient local')},
            'rcl_interfaces': {}, 'rcl_interfaces.msg': {'Log': SimpleNamespace},
            'std_msgs': {}, 'std_msgs.msg': {'String': SimpleNamespace}})

    def sleep(self, seconds):
        self.now += seconds

    def publish(self, topic, msg, reliability):
        for wanted, callback, queue, requested in self.subscriptions:
            if wanted == topic and not (requested == 'reliable' and reliability == 'best effort'):
                callback(msg)
                queue.append((msg, {'publisher_gid': b''}))

    def node(self, name, allow_undeclared_parameters=False):
        def create_subscription(_type, topic, callback, qos):
            queue = []
            self.subscriptions.append((topic, callback, queue, getattr(qos, 'reliability', 'reliable')))
            handle = nullcontext(SimpleNamespace(take_message=lambda _type, _raw: queue.pop(0) if queue else None))
            handle.take_message = handle.enter_result.take_message
            return SimpleNamespace(handle=handle, msg_type=_type, raw=False)

        def create_publisher(_type, topic, qos):
            reliability = getattr(qos, 'reliability', 'reliable')
            return SimpleNamespace(publish=lambda msg: self.publish(topic, msg, reliability))

        def get_parameter(parameter):
            if not allow_undeclared_parameters:
                raise self.undeclared(parameter)
            return SimpleNamespace(value=None)

        def info(text):
            arrives = self.rosout(name, text)
            if arrives:
                self.publish('/rosout', SimpleNamespace(name=arrives[0], msg=arrives[1]), 'reliable')

        return SimpleNamespace(
            create_subscription=create_subscription, create_publisher=create_publisher,
            get_parameter=get_parameter, get_logger=lambda: SimpleNamespace(info=info),
            create_rate=lambda _frequency: SimpleNamespace(sleep=lambda: self.sleep(next(self.sleeps))),
            get_publishers_info_by_topic=lambda _topic: [SimpleNamespace(endpoint_gid=bytes(16))],
            count_publishers=lambda _topic: 3, destroy_node=lambda: None)


def _as_logged(name, text):
    return name, text


@pytest.mark.parametrize('sleeps,rosout,failed', [
    ([0.05] * 5, _as_logged, []),
    ([0.0] * 5, _as_logged, ['rate-sleep-thread']),
    ([1.1] + [0.05] * 4, _as_logged, ['rate-sleep-thread']),
    ([0.05] * 5, lambda _name, _text: None, ['rosout']),
    ([0.05] * 5, lambda _name, text: ('another_node', text), ['rosout']),
    ([0.05] * 5, lambda name, _text: (name, 'another line'), ['rosout']),
], ids=['as-documented', 'sleep-returns-at-once', 'one-sleep-hangs', 'rosout-endpoint-without-messages',
        'rosout-line-of-another-node', 'another-rosout-line'])
def test_5a_graph_needs_what_the_node_did_not_that_it_exists(monkeypatch, sleeps, rosout, failed):
    gate, report = _gate_5a(monkeypatch, 'jazzy')
    _Graph(monkeypatch, gate, sleeps, rosout)
    monkeypatch.setattr(gate, 'package_version', lambda _name: (9, 1, 1))
    gate.check_rclpy_graph(report)
    assert report.failed == failed, report.lines
    line = next(line for line in report.lines if ' rosout: ' in line)
    assert ('missing' in line) is ('rosout' in failed), line


@pytest.mark.parametrize('distro,library,printed,passes', [
    ('humble', b'ROS_LOCALHOST_ONLY', '', True),
    ('jazzy', b'ROS_LOCALHOST_ONLY', 'ROS_LOCALHOST_ONLY is deprecated', True),
    ('kilted', b'ROS_AUTOMATIC_DISCOVERY_RANGE', '', True),
    ('lyrical', b'ROS_LOCALHOST_ONLY', '', False),
    ('humble', b'', '', False),
    ('kilted', b'ROS_LOCALHOST_ONLY', 'ROS_LOCALHOST_ONLY is deprecated', False),
], ids=['humble', 'jazzy', 'kilted', 'still-read-without-a-warning', 'no-longer-read-on-humble', 'still-warned'])
def test_5a_localhost_only_asks_the_installed_library(monkeypatch, tmp_path, distro, library, printed, passes):
    gate, report = _gate_5a(monkeypatch, distro)
    (tmp_path / 'lib').mkdir()
    (tmp_path / 'lib/librcl.so').write_bytes(b'\x7fELF\0' + library + b'\0')
    _install(monkeypatch, {'ament_index_python': {},
                           'ament_index_python.packages': {'get_package_prefix': lambda _name: str(tmp_path)}})
    monkeypatch.setattr(gate, '_python', lambda *_args: subprocess.CompletedProcess([], 0, '', printed))
    gate.check_localhost_only(report)
    assert (report.failed == []) is passes, report.lines


LOADER_ERROR = 'ERROR zenohc::config: Failed to read config from %s: No such file or directory (os error 2)\n'
BRIDGED, ISOLATED = '/c5a_zenoh GOT\n', '/c5a_zenoh NONE\n/c5a_zenoh_local GOT\n'


@pytest.mark.parametrize('router_says,router_exits,bridged_hears,isolated_hears,failed', [
    (LOADER_ERROR, 1, BRIDGED, ISOLATED, []),
    ('Error opening Session!\n', 1, BRIDGED, ISOLATED, ['zenoh-file-uri']),
    (LOADER_ERROR, 0, BRIDGED, ISOLATED, ['zenoh-file-uri']),
    (LOADER_ERROR, 1, '/c5a_zenoh NONE\n', ISOLATED, ['zenoh-bridged']),
    (LOADER_ERROR, 1, BRIDGED, '/c5a_zenoh GOT\n/c5a_zenoh_local GOT\n', ['zenoh-isolated']),
    (LOADER_ERROR, 1, BRIDGED, 'Unable to connect to a Zenoh router\n/c5a_zenoh NONE\n/c5a_zenoh_local NONE\n',
     ['zenoh-isolated']),
], ids=['as-documented', 'port-taken', 'router-exits-0', 'not-bridged', 'not-isolated', 'no-router-reached'])
def test_5a_zenoh_needs_the_loader_error_and_a_live_router(monkeypatch, tmp_path, router_says, router_exits,
                                                           bridged_hears, isolated_hears, failed):
    gate, report = _gate_5a(monkeypatch, 'jazzy')
    real = subprocess.Popen

    class Process:
        def __init__(self, command, env, **_kwargs):
            router = env.get('ZENOH_ROUTER_CONFIG_URI', '')
            self.returncode = router_exits if router.startswith('file://') else None if router else 0
            listener = isolated_hears if 'session c' in env.get('ZENOH_SESSION_CONFIG_URI', '') else bridged_hears
            self.output = router_says.replace('%s', router) if router else listener

        def communicate(self, timeout):
            return self.output, None

        def poll(self):
            return self.returncode

        def wait(self, timeout):
            return self.returncode

        def terminate(self):
            self.returncode = -15

    monkeypatch.setattr(gate.subprocess, 'Popen', lambda command, **kwargs:
                        (real if command[0] == 'bash' else Process)(command, **kwargs))
    monkeypatch.setattr(gate, 'time', SimpleNamespace(sleep=lambda _seconds: None))
    (tmp_path / 'config').mkdir()
    for role in ('ROUTER', 'SESSION'):
        (tmp_path / f'config/DEFAULT_RMW_ZENOH_{role}_CONFIG.json5').write_text(
            '{\n  connect: {\n    endpoints: [\n    ],\n  },\n  listen: {\n    endpoints: [\n    ],\n  },\n}\n')
    _install(monkeypatch, {'ament_index_python': {}, 'ament_index_python.packages': {
        'get_package_prefix': lambda _name: str(tmp_path),
        'get_package_share_directory': lambda _name: str(tmp_path)}})
    gate.check_zenoh(report, tmp_path / 'ws')
    assert report.failed == failed, report.lines


@pytest.mark.parametrize('error,exits,passes', [
    ('  Unknown CMake command "ament_target_dependencies".', 1, True),
    ('  Unknown CMake command "ament_target_dependencies".', 0, False),
    ("  ament_target_dependencies() the passed package name 'rclcpp' was not found before", 1, False),
], ids=['removed', 'configured', 'another-error-of-the-macro'])
def test_5a_build_needs_the_command_to_be_unknown(tmp_path, error, exits, passes):
    binary = tmp_path / 'bin'
    binary.mkdir()
    for name, body in {'python3': 'exit 0', 'colcon': 'exit 0',
                       'cmake': f"cat <<'EOF'\nCMake Error at CMakeLists.txt:6 (ament_target_dependencies):\n{error}\n"
                                f'EOF\nexit {exits}'}.items():
        (binary / name).write_text('#!/bin/bash\n' + body + '\n')
        (binary / name).chmod(0o755)
    result = subprocess.run(['bash', str(ROOT / 'tests/check_5a_build.sh')], capture_output=True, text=True, timeout=30,
                            env={**os.environ, 'PATH': f'{binary}{os.pathsep}{os.environ["PATH"]}',
                                 'ROS_DISTRO': 'lyrical', 'C5A_WS': str(tmp_path / 'ws')})
    assert (result.returncode == 0) is passes, result.stdout + result.stderr
    assert ('PASS' if passes else 'FAIL') + ' atd-configure' in result.stdout


def _gtest_xml(package, *cases):
    """Result file of gtest after ament's run_test.py; a case is a name or (name, attributes, content)."""
    suite = package.title().replace('_', '') + 'Test'
    rows = ''
    for case in cases:
        name, attributes, content = (case, COMPLETED, '') if isinstance(case, str) else case
        rows += f'<testcase name="{name}" {attributes} time="0." classname="{package}.{suite}">{content}</testcase>\n'
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<testsuites><testsuite name="{suite}">\n{rows}' \
           '</testsuite></testsuites>\n'


# What gtest 1.10 (Humble), 1.14 (Jazzy), 1.15 (Kilted) and 1.17 (Lyrical, Rolling) write.
COMPLETED = 'status="run" result="completed"'
SKIPPED = 'status="run" result="skipped"'
DISABLED = 'status="notrun" result="suppressed"'
CREATED, ON_INIT = 'InterfaceCreation', 'OnInitWithEmptyInfo'
ALL_RAN = {package: _gtest_xml(package, *tests[1])
           for package, tests in check_generated_gtests.REQUIRED.items() if tests}


def _core_gtest_block(tmp_path, results, distro='jazzy'):
    """Run the CTest part of the core suite on these result files; colcon itself reports success."""
    text = (ROOT / 'tests/run_ros2_container_tests.sh').read_text()
    block = text[text.index('test_pkgs=('):text.index('\nsource "$WS/install/setup.bash"')]
    for package, content in results.items():
        path = tmp_path / 'build' / package / 'test_results' / package / f'test_{package}.gtest.xml'
        path.parent.mkdir(parents=True)
        path.write_text(content)
    result = subprocess.run(['bash', '-c', 'set -eo pipefail\ncolcon() { echo "colcon $1"; }\n' + block],
                            env={**os.environ, 'ROS_DISTRO': distro, 'WS': str(tmp_path), 'ROOT': str(ROOT)},
                            capture_output=True, text=True, timeout=30)
    assert 'colcon test-result' in result.stdout
    return result


@pytest.mark.parametrize('distro,results,missing', [
    ('jazzy', ALL_RAN, []),
    ('jazzy', {}, ['test_cpp_pkg', 'test_component_pkg', 'lifecycle_', 'test_hw_pkg']),
    ('jazzy', {**ALL_RAN, 'test_component_pkg': _gtest_xml('test_component_pkg', 'NodeCreation')},
     ['test_component_pkg']),
    ('jazzy', {**ALL_RAN, 'test_cpp_pkg': ALL_RAN['test_component_pkg']}, ['test_cpp_pkg']),
    ('rolling', {'test_hw_pkg': ALL_RAN['test_hw_pkg']}, []),
    ('rolling', {}, ['test_hw_pkg']),
], ids=['all-run', 'no-result', 'component-test-gone', 'result-of-another-package', 'rolling', 'rolling-no-result'])
def test_core_suite_needs_the_result_of_every_generated_gtest(tmp_path, distro, results, missing):
    """`colcon test-result` fails for a failed test, not for one that is not there."""
    result = _core_gtest_block(tmp_path, results, distro)
    assert result.returncode == bool(missing), result.stdout + result.stderr
    named = re.findall(r'/test_(\w+)\.gtest\.xml:', result.stderr)
    assert list(dict.fromkeys(named)) == missing, result.stderr


@pytest.mark.parametrize('xml,problem', [
    (_gtest_xml('test_hw_pkg', ON_INIT, 'Another', CREATED, ('Off', DISABLED, '')), ''),
    (_gtest_xml('test_hw_pkg', CREATED, (ON_INIT, COMPLETED, '<properties/>')), ''),
    (_gtest_xml('test_hw_pkg', CREATED), 'TestHwPkgTest.OnInitWithEmptyInfo has to be completed once, found: nothing'),
    (_gtest_xml('test_hw_pkg', ON_INIT), 'TestHwPkgTest.InterfaceCreation has to be completed once, found: nothing'),
    (_gtest_xml('test_hw_pkg', 'Another'), 'found: nothing'),
    (_gtest_xml('test_hw_pkg', CREATED, CREATED), 'found: nothing'),
    (_gtest_xml('test_hw_pkg', CREATED, ON_INIT, ON_INIT), "found: ['run/completed', 'run/completed']"),
    (_gtest_xml('test_hw_pkg', CREATED, ON_INIT, (ON_INIT, SKIPPED, '')), "found: ['run/completed', 'run/skipped']"),
    (_gtest_xml('test_hw_pkg', CREATED, (ON_INIT, SKIPPED, '')), "found: ['run/skipped']"),
    (_gtest_xml('test_hw_pkg', CREATED, (ON_INIT, COMPLETED, '<skipped message="x"/>')), "completed/skipped']"),
    (_gtest_xml('test_hw_pkg', CREATED, (ON_INIT, DISABLED, '')), "found: ['notrun/suppressed']"),
    (_gtest_xml('test_hw_pkg', CREATED, ('DISABLED_' + ON_INIT, DISABLED, '')), 'found: nothing'),
    (_gtest_xml('test_hw_pkg', CREATED, (ON_INIT, COMPLETED, '<failure message="x"/>')), 'a failure or an error'),
    (_gtest_xml('test_hw_pkg', CREATED, (ON_INIT, COMPLETED, '<error message="x"/>')), 'a failure or an error'),
    (_gtest_xml('test_hw_pkg', CREATED, ON_INIT, ('', COMPLETED, '<failure/>')), 'a failure or an error'),
    (_gtest_xml('test_hw_pkg', CREATED, ON_INIT)[:-15], 'no readable result'),
    (_gtest_xml('test_hw_pkg'), 'found: nothing'),
    ('<testsuites tests="0"></testsuites>\n', 'found: nothing'),
    ('', 'no readable result'),
], ids=['all-and-more', 'with-properties', 'creation-only', 'on-init-only', 'another-only', 'creation-twice',
        'on-init-twice', 'also-skipped', 'skipped-gtest-1.10', 'skipped-element', 'disabled', 'disabled-by-name',
        'failure', 'error', 'suite-set-up-failed', 'cut-off', 'no-case', 'no-suite', 'empty-file'])
def test_every_generated_hardware_gtest_is_completed_once(tmp_path, xml, problem):
    result = _core_gtest_block(tmp_path, {**ALL_RAN, 'test_hw_pkg': xml})
    assert result.returncode == bool(problem), result.stdout + result.stderr
    assert problem in result.stderr and (problem or not result.stderr)


PYTHON_TESTS = ['test_copyright', 'test_flake8', 'test_node_creation', 'test_pep257']


@pytest.mark.parametrize('distro,results,passes', [
    ('humble', dict.fromkeys(PYTHON_TESTS, ''), True),
    ('rolling', dict.fromkeys(PYTHON_TESTS[:2] + PYTHON_TESTS[3:], ''), True),
    ('humble', dict.fromkeys(PYTHON_TESTS[:2] + PYTHON_TESTS[3:], ''), False),
    ('humble', {}, False), ('humble', None, False),
    ('humble', {**dict.fromkeys(PYTHON_TESTS, ''), 'test_flake8': '<failure message="x"/>'}, False),
    ('humble', {**dict.fromkeys(PYTHON_TESTS, ''), 'test_flake8': '<skipped message="x"/>'}, False),
], ids=['all-run', 'rolling-without-the-node', 'node-test-gone', 'no-test', 'no-result', 'failed', 'skipped'])
def test_core_suite_needs_every_python_test_under_colcon_test(tmp_path, distro, results, passes):
    """The colcon of Humble also reports success when it finds no test."""
    text = (ROOT / 'tests/run_ros2_container_tests.sh').read_text()
    settings = text[text.index('test_pkgs=('):text.index("echo '=== CTest /")]
    start = text.index("echo '=== colcon test runs every test of a generated Python package")
    block = settings + text[start:text.index("echo '=== Generated Python package tests ===", start)]
    if results is not None:
        path = tmp_path / 'build/copyright/pytest.xml'
        path.parent.mkdir(parents=True)
        cases = ''.join(f'<testcase name="{name}">{content}</testcase>' for name, content in results.items())
        path.write_text(f'<testsuites><testsuite>{cases}</testsuite></testsuites>')
    result = subprocess.run(['bash', '-c', 'set -eo pipefail\ncolcon() { echo "colcon $*"; }\n' + block],
                            env={**os.environ, 'ROS_DISTRO': distro, 'WS': str(tmp_path)},
                            capture_output=True, text=True, timeout=30)
    assert (result.returncode == 0) is passes, result.stdout + result.stderr
    assert '--return-code-on-test-failure --packages-select copyright' in result.stdout
    assert ('--deselect test/test_copyright_node.py::test_node_creation' in result.stdout) is (distro == 'rolling')


@pytest.mark.parametrize('code', [0, 1])
def test_core_suite_starts_nothing_without_isolation(tmp_path, code):
    """The suite is the default command of the test image, so it can be started without its runner."""
    calls = tmp_path / 'calls'
    fake = tmp_path / 'python3'
    fake.write_text(f'#!/bin/sh\necho "$@" >> "{calls}"\nexit {code}\n')
    fake.chmod(0o755)
    distro = 'no-such-distribution'  # the first command after the check fails
    result = subprocess.run(['bash', str(ROOT / 'tests/run_ros2_container_tests.sh')],
                            env={**os.environ, 'ROS_DISTRO': distro, 'PATH': f'{tmp_path}:{os.environ["PATH"]}'},
                            capture_output=True, text=True, timeout=30)
    assert result.returncode != 0
    assert calls.read_text() == 'tests/gate_isolation.py core\n'
    assert (distro in result.stderr) is (code == 0), result.stderr


def _core_hardware_block(tmp_path, code):
    """Run the part of the core suite that builds and starts the consumer of the hardware package."""
    text = (ROOT / 'tests/run_ros2_container_tests.sh').read_text()
    start = text.index("echo '=== Installed hardware package used by another package")
    block = text[start:text.index("echo '=== Generated C++ node named like its base class", start)]
    (tmp_path / 'install').mkdir()
    (tmp_path / 'install/setup.bash').write_text('echo sourced the hardware package\n')
    # Builds what it finds in the current directory: a package with both files.
    colcon = f'''colcon() {{
        ls src/package.xml src/CMakeLists.txt src/src/consumer.cpp
        mkdir -p install/hw_consumer/lib/hw_consumer
        echo 'echo sourced the consumer' > install/setup.bash
        printf '#!/bin/sh\\necho ran\\nexit {code}\\n' > install/hw_consumer/lib/hw_consumer/consumer
        chmod +x install/hw_consumer/lib/hw_consumer/consumer
    }}
    '''
    return subprocess.run(
        ['bash', '-c', 'set -eo pipefail\n' + colcon + block.replace('/ws/consumer', str(tmp_path / 'consumer'))
         + 'echo next'],
        env={**os.environ, 'WS': str(tmp_path), 'ROOT': str(ROOT)}, capture_output=True, text=True, timeout=30)


@pytest.mark.parametrize('code', [0, 1])
def test_core_suite_runs_the_consumer_of_the_hardware_package(tmp_path, code):
    result = _core_hardware_block(tmp_path, code)
    assert result.stdout.splitlines()[1:] == [
        'sourced the hardware package', 'src/CMakeLists.txt', 'src/package.xml', 'src/src/consumer.cpp',
        'sourced the consumer', 'ran', *['next'] * (code == 0)], result.stderr
    assert result.returncode == code


@pytest.mark.parametrize('commands,code,ran', [
    ('ros2 interface show p/msg/Status\nros2 interface show p/srv/SetMode\n', 0, 2),
    ('ros2 interface show p/msg/Missing\nros2 interface show p/srv/SetMode\n', 1, 1),
    ('ros2 launch p bringup.launch.py\n', 1, 0),
], ids=['all-exist', 'missing-type', 'no-command'])
def test_core_suite_runs_the_commands_of_the_interface_readme(tmp_path, commands, code, ran):
    text = (ROOT / 'tests/run_ros2_container_tests.sh').read_text()
    start = text.index("echo '=== Commands of the README of a generated interface package")
    block = text[start:text.index("echo '=== Generated QoS event example: imports", start)]
    readme = tmp_path / 'src/test_iface_pkg/README.md'
    readme.parent.mkdir(parents=True)
    readme.write_text(f'# p\n\n```bash\n{commands}```\n')
    # Reads its input like the real command does for the type "-", which must not take the next command.
    ros2 = 'ros2() { cat > /dev/null; echo "ros2 $*"; [[ "$*" != *Missing ]]; }\n'
    result = subprocess.run(['bash', '-c', 'set -eo pipefail\n' + ros2 + block],
                            env={**os.environ, 'WS': str(tmp_path)}, capture_output=True, text=True, timeout=30)
    assert result.returncode == code
    assert result.stdout.splitlines()[1:] == [f'ros2 {line[5:]}' for line in commands.splitlines()[:ran]]


@pytest.mark.parametrize('missing', [None, 'on_configure', 'on_cleanup'])
def test_core_suite_needs_every_call_of_the_base_class(tmp_path, missing):
    text = (ROOT / 'tests/run_ros2_container_tests.sh').read_text()
    start = text.index("echo '=== Generated C++ node named like its base class")
    block = text[start:text.index('# Preserve the existing Rolling exclusion', start)]
    interface = 'node_interfaces::LifecycleNodeInterface'  # as nm printed them on the five distributions
    owners = {'on_configure': interface, 'on_activate': 'LifecycleNode', 'on_deactivate': 'LifecycleNode',
              'on_cleanup': interface, 'on_shutdown': interface, 'on_error': interface}
    symbols = '\n'.join(f'                 U rclcpp_lifecycle::{owner}::{name}(rclcpp_lifecycle::State const&)'
                        for name, owner in owners.items() if name != missing)
    result = subprocess.run(['bash', '-c', 'set -eo pipefail\nnm() { echo "$SYMBOLS"; }\n' + block],
                            env={**os.environ, 'WS': str(tmp_path), 'SYMBOLS': symbols},
                            capture_output=True, text=True, timeout=30)
    assert (result.returncode == 0) is (missing is None), result.stderr
    assert missing is None or f'{missing} of the generated node' in result.stderr


def test_the_required_gtests_are_those_the_generator_writes(tmp_path):
    script = (ROOT / 'tests/run_ros2_container_tests.sh').read_text()
    written = {}
    for package, options in re.findall(r'create_package\.py (\w+) (--type .*?) --dest', script):
        subprocess.run([sys.executable, str(ROOT / 'scripts/create_package.py'), package, *options.split(),
                        '--dest', str(tmp_path)], check=True, capture_output=True, timeout=30)
        source = tmp_path / package / 'test' / f'test_{package}.cpp'
        if source.is_file():
            tests = re.findall(r'^TEST(?:_F)?\((\w+), (\w+)\)', source.read_text(), re.M)
            written[package] = {suite: tuple(name for _, name in tests) for suite, _ in tests}
    required = {package: dict([tests]) for package, tests in check_generated_gtests.REQUIRED.items() if tests}
    assert written and written == required
    listed = re.search(r'^test_pkgs=\((.*)\)$', script, re.M).group(1).split()
    assert set(listed) == set(check_generated_gtests.REQUIRED)
