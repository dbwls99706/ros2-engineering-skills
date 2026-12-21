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
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TESTS = Path(__file__).resolve().parent


def split(files, parts):
    """*files* in *parts* lists of about the same size in bytes, which is near enough to the time they take."""
    lists = [[] for _ in range(parts)]
    sizes = [0] * parts
    for path in sorted(files, key=lambda path: (-path.stat().st_size, path.name)):
        least = sizes.index(min(sizes))
        lists[least].append(path)
        sizes[least] += path.stat().st_size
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
