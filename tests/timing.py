"""A clock for tests that limit how long code which only computes may take."""
import ast
import sys
import time

# The limits of the tests are for a machine that needs this many CPU seconds for _work(). The runners of the CI need
# up to twice as many, and not the same from one run to the next.
_USUAL = 0.06
_SLOWEST = 3
_SOURCE = '\n'.join(f"def f{n}(a, b=None):\n    c = [a, {{'k': b}}, a.x(b, name='n{n}')]\n    return c if b else (a, c)"
                    for n in range(300))


def _work():
    """CPU seconds for a fixed piece of work of the kind that the checkers do."""
    start = time.process_time()
    found = {}
    for _ in range(2):
        for node in ast.walk(ast.parse(_SOURCE)):
            found.setdefault(type(node).__name__, []).append(getattr(node, 'lineno', 0))
    return time.process_time() - start


def _untraced():
    assert not type(sys.gettrace()).__module__.startswith('coverage'), 'mark this test with pytest.mark.no_cover'


def cpu_seconds():
    """A function that returns the CPU seconds this process has used since the call: to compare two with each other.

    The tracer of coverage makes a line several times slower than it is in a
    hook, so the test has to carry the marker `no_cover` of pytest-cov.
    """
    _untraced()
    start = time.process_time()
    return lambda: time.process_time() - start


def cpu_clock():
    """The same for a limit in seconds: those that a machine of the usual speed would have used.

    The wall clock also counts what else the machine is doing. What a slower
    machine needs is divided by how much slower it is, before and after the
    code, but by no more than _SLOWEST; a faster one changes nothing.
    """
    _untraced()
    before = _work()
    seconds = cpu_seconds()

    def used():
        spent = seconds()
        slower = (before + _work()) / 2 / _USUAL
        return spent / min(max(slower, 1), _SLOWEST)
    return used


def calls(run):
    """How many functions run() calls, in Python and in C: the same on every machine, however busy it is."""
    count = 0

    def profile(_frame, event, _function):
        nonlocal count
        count += event in ('call', 'c_call')
    before = sys.getprofile()
    sys.setprofile(profile)
    try:
        run()
    finally:
        sys.setprofile(before)
    return count


def assert_linear(run, limit, sizes=(250, 1000)):
    """run(size) makes fewer than limit calls per item, and as many per item when there are four times as many items."""
    small, large = (calls(lambda size=size: run(size)) / size for size in sizes)
    assert large < limit and large < small * 1.1, (small, large)
