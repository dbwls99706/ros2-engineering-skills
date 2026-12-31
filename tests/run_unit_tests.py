#!/usr/bin/env python3
"""Run every test file of tests/ in several pytest processes at once, each file in one of them.

usage: run_unit_tests.py PARTS [--shard NUMBER/COUNT] [pytest option...]

The whole suite one after another takes most of the time the ROS container has
for its gates, and more than the unit test job has. Every file still runs; the
output of each part is printed whole, one part after the other, and the exit
code is not 0 when a part failed, was stopped or collected nothing.

{part} in an option is the number of the part, so that each writes its own
report. When COVERAGE_FILE is set, part 1 writes its data to <that file>.1 and
so on; `coverage combine` joins them.

--shard runs one of COUNT shares of the files, so that several CI jobs can do
the work of one. The shares are made anew from the files that are there, and
every job makes the same ones. Whether all of them ran is for
check_unit_evidence.py to say.
"""
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TESTS = Path(__file__).resolve().parent

# Seconds of the files that take 15 s or more in the unit test job. To refresh them, add up the times of the test
# cases of each file in the pytest-results-*.xml of its unit-evidence artifacts and take the median of the runs.
# Only the proportions matter. A new or much larger file has an estimate until then; a file that is not here counts by
# its size.
SECONDS = {
    'test_action_reference_runtime.py': 18,
    'test_actuation_commands.py': 91,
    'test_benchmark_capture.py': 31,
    'test_benchmark_git.py': 16,
    'test_benchmark_records.py': 23,
    'test_check_costs.py': 24,
    'test_client_reference.py': 25,
    'test_create_package.py': 81,
    'test_deployment_examples.py': 27,
    'test_destructive_commands.py': 20,
    'test_docs_tf_sensor_5c.py': 18,
    'test_edit_lines.py': 21,
    'test_generator_edge_cases.py': 40,
    'test_hardware_reference_examples.py': 88,
    'test_hook_protocol.py': 50,
    'test_hook_ros_context.py': 40,
    'test_installer_backups.py': 164,
    'test_installers.py': 292,
    'test_launch_conditions.py': 19,
    'test_launch_namespaces.py': 22,
    'test_launch_paths.py': 21,
    'test_launch_validator.py': 72,
    'test_portable_installer.py': 59,
    'test_qos_audit.py': 35,
    'test_readme_links.py': 18,
    'test_reference_examples_5d.py': 19,
    'test_ros2_ci.py': 38,
    'test_rosbag2_qos_checker.py': 25,
    'test_rt_program_reference.py': 19,
    'test_security_reference.py': 21,
    'test_session_record.py': 51,
    'test_stop_end_to_end.py': 41,
    'test_stop_scope.py': 20,
    'test_workspace_checks.py': 41,
    'test_workspace_evidence.py': 19,
    'test_workspace_hook.py': 87,
    'test_workspace_units.py': 41,
}
# Most of their time is PowerShell, which the ROS containers do not have.
WITHOUT_PWSH = {'test_installers.py': 70}
BYTES_PER_SECOND = 7100  # of the other files, in the same runs


def seconds(path):
    """About how long this test file takes, whatever is installed here: every job must get the same shares."""
    return SECONDS.get(path.name) or path.stat().st_size / BYTES_PER_SECOND


def seconds_here(path):
    """The same for this machine."""
    return (not shutil.which('pwsh') and WITHOUT_PWSH.get(path.name)) or seconds(path)


def split(files, parts, seconds=seconds_here):
    """*files* in *parts* lists that take about the same time."""
    lists = [[] for _ in range(parts)]
    times = [0] * parts
    for path in sorted(files, key=lambda path: (-seconds(path), path.name)):
        least = times.index(min(times))
        lists[least].append(path)
        times[least] += seconds(path)
    return [sorted(paths) for paths in lists if paths]


def shard(files, which):
    """The share NUMBER/COUNT of *files*; every file is in one of the COUNT shares, and none of them is empty."""
    match = re.fullmatch(r'([1-9]\d*)/([1-9]\d*)', which)
    if not match:
        raise ValueError(f'--shard needs NUMBER/COUNT, both from 1 on, not {which!r}')
    number, count = map(int, match.groups())
    shares = split(files, count, seconds)
    if number > count or len(shares) < count:
        raise ValueError(f'there is no shard {which}: {len(shares)} of the shards have test files')
    return shares[number - 1]


def main(argv=None, tests=TESTS):
    args = list(sys.argv[1:] if argv is None else argv)
    files = list(tests.rglob('test_*.py'))
    if args[1:2] == ['--shard']:
        try:
            files = shard(files, ''.join(args[2:3]))
        except ValueError as error:
            print(f'run_unit_tests.py: {error}', file=sys.stderr)
            return 2
        del args[1:3]
    parts = split(files, int(args[0]))
    if not parts:
        return 5  # pytest's code for no tests
    # The limit of the suite ends this process: what the parts printed until then is still shown.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    running = []
    status = 0
    try:
        for number, paths in enumerate(parts, 1):
            options = [option.replace('{part}', str(number)) for option in args[1:]]
            env = dict(os.environ)
            if env.get('COVERAGE_FILE'):
                env['COVERAGE_FILE'] += f'.{number}'
            output = tempfile.TemporaryFile()
            running.append((paths, output, subprocess.Popen(
                [sys.executable, '-m', 'pytest', *map(str, paths), *options],
                stdout=output, stderr=subprocess.STDOUT, env=env)))
        for _paths, _output, process in running:
            status = process.wait() or status
    finally:
        for _paths, _output, process in running:
            if process.poll() is None:
                process.terminate()
        deadline = time.monotonic() + 5
        for number, (paths, output, process) in enumerate(running, 1):
            if process.poll() is None:
                try:
                    process.wait(max(0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            output.seek(0)
            print(f'=== part {number} of {len(running)}: {len(paths)} test files, exit {process.returncode} ===',
                  flush=True)
            os.write(sys.stdout.fileno(), output.read())
            output.close()
    return status


if __name__ == '__main__':
    sys.exit(main())
