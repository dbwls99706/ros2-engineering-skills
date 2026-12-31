"""Build C++ examples of the references with a driver of tests/fixtures/rclcpp_async_stub
and run its scenarios. The examples reach the driver unchanged, as fence.inc."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import subprocess

import pytest

FIXTURES = Path(__file__).resolve().parent / 'fixtures'
STUB = FIXTURES / 'rclcpp_async_stub'
SCENARIO_TIMEOUT = 20

requires_gxx = pytest.mark.skipif(shutil.which('g++') is None, reason='g++ is not installed')


def build(code, driver, workdir):
    """Compile `driver` with `code` as fence.inc; returns the binary path."""
    if shutil.which('g++') is None:
        pytest.skip('g++ is not installed')
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / 'fence.inc').write_text(code, encoding='utf-8')
    binary = workdir / 'driver'
    result = subprocess.run(
        ['g++', '-std=c++17', '-pthread', '-Wall', '-Wextra', '-I', str(STUB),
         '-I', str(FIXTURES / 'rclcpp_action_stub'), '-I', str(workdir), str(STUB / driver), '-o', str(binary)],
        capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, 'the example does not compile:\n' + result.stderr[-4000:]
    return binary


def scenarios(binary):
    return subprocess.run([str(binary), '--list'], capture_output=True, text=True, timeout=SCENARIO_TIMEOUT,
                          check=True).stdout.split()


def play(binary, scenario, timeout=SCENARIO_TIMEOUT):
    """(exit code, output) of one scenario in a process of its own; the exit code is None when it hung."""
    try:
        result = subprocess.run([str(binary), scenario], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, 'hung'
    return result.returncode, result.stdout + result.stderr


def failed(binary, names):
    """{scenario: (exit code, output)} of the scenarios that do not pass."""
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = dict(zip(names, pool.map(lambda name: play(binary, name), names)))
    return {name: (code, out[-1500:]) for name, (code, out) in results.items()
            if code != 0 or 'DONE %s PASS' % name not in out.splitlines()}


def mutate(code, *edits):
    for old, new in edits:
        assert code.count(old) == 1, 'counterexample anchor not found once: %r' % old
        code = code.replace(old, new)
    return code
