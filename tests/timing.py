"""A clock for tests that limit how long code which only computes may take."""
import sys
import time


def cpu_clock():
    """A function that returns the CPU seconds this process has used since the call.

    The wall clock also counts what else the machine is doing. The tracer of
    coverage makes a line several times slower than it is in a hook, so the test
    has to carry the marker `no_cover` of pytest-cov.
    """
    assert not type(sys.gettrace()).__module__.startswith('coverage'), 'mark this test with pytest.mark.no_cover'
    start = time.process_time()
    return lambda: time.process_time() - start
