"""The clock of the time tests: a slow machine gets more time, slow code does not."""
import pytest

from tests import timing


@pytest.fixture
def machine(monkeypatch):
    """A machine on which _work() and the code under test need the CPU seconds that the test says."""
    now = [100.0]
    monkeypatch.setattr(timing.time, 'process_time', lambda: now[0])

    def run(before, code, after):
        needed = iter((before, after))
        monkeypatch.setattr(timing, '_work', lambda: next(needed))
        monkeypatch.setattr(timing.sys, 'gettrace', lambda: None)
        used = timing.cpu_clock()
        now[0] += code
        return used()
    return run


@pytest.mark.parametrize('before, code, after, counted', [
    (.06, 2, .06, 2),       # the usual machine
    (.12, 4, .12, 2),       # one that is half as fast
    (.06, 3, .12, 2),       # one that became slower in between
    (.03, 2, .03, 2),       # a faster one gets no smaller limit and no larger one
    (.6, 30, .6, 10),       # no machine is taken for more than three times slower
])
def test_seconds_are_those_of_the_usual_machine(machine, before, code, after, counted):
    assert machine(before, code, after) == pytest.approx(counted)


@pytest.mark.no_cover
def test_the_work_is_measured():
    assert 0 < timing._work() < 2


def test_calls_are_counted_the_same_every_time():
    def linear(size):
        return [len(str(number)) for number in range(size)]

    assert timing.calls(lambda: linear(100)) == timing.calls(lambda: linear(100)) >= 100
    timing.assert_linear(linear, 10)
    with pytest.raises(AssertionError):
        timing.assert_linear(linear, 1)
    with pytest.raises(AssertionError):
        timing.assert_linear(lambda size: [linear(number) for number in range(size)], 10 ** 6)
