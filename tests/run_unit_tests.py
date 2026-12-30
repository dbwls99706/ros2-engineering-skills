#!/usr/bin/env python3
"""Run every test file of tests/ in several pytest processes at once, each file in one of them.

usage: run_unit_tests.py PARTS [pytest option...]

The whole suite one after another takes most of the time the ROS container has
for its gates, and more than the unit test job has. Every file still runs; the
output of each part is printed whole, one part after the other, and the exit
code is not 0 when a part failed, was stopped or collected nothing.

{part} in an option is the number of the part, so that each writes its own
report. When COVERAGE_FILE is set, part 1 writes its data to <that file>.1 and
so on; `coverage combine` joins them.
"""
import os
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
    'test_action_reference_runtime.py': 16,
    'test_actuation_commands.py': 63,
    'test_benchmark_capture.py': 17,
    'test_create_package.py': 29,
    'test_deployment_examples.py': 25,
    'test_destructive_commands.py': 16,
    'test_docs_tf_sensor_5c.py': 17,
    'test_generator_edge_cases.py': 24,
    'test_hardware_reference_examples.py': 90,
    'test_hook_protocol.py': 43,
    # Most of its time is PowerShell, which the ROS containers do not have.
    'test_installers.py': 182 if shutil.which('pwsh') else 45,
    'test_launch_validator.py': 35,
    'test_portable_installer.py': 33,
    'test_qos_property.py': 16,
    'test_rosbag2_qos_checker.py': 25,
    'test_stop_scope.py': 16,
    'test_workspace_checks.py': 21,
    'test_workspace_hook.py': 76,
    'test_workspace_units.py': 30,
}
BYTES_PER_SECOND = 11500  # of the other files, in the same runs


def seconds(path):
    """About how long this test file takes."""
    return SECONDS.get(path.name) or path.stat().st_size / BYTES_PER_SECOND


def split(files, parts):
    """*files* in *parts* lists that take about the same time."""
    lists = [[] for _ in range(parts)]
    times = [0] * parts
    for path in sorted(files, key=lambda path: (-seconds(path), path.name)):
        least = times.index(min(times))
        lists[least].append(path)
        times[least] += seconds(path)
    return [sorted(paths) for paths in lists if paths]


def main(argv=None, tests=TESTS):
    args = sys.argv[1:] if argv is None else argv
    parts = split(tests.rglob('test_*.py'), int(args[0]))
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
