"""Execute generated entry points against explicit context-lifecycle test doubles.

These regressions do not claim real DDS behavior. The distro smoke tests and
the generated-fleet gate also require the installed generated processes to
return zero after a real SIGINT.

Generated Python nodes own SIGINT/SIGTERM: rclpy is initialised with
``SignalHandlerOptions.NO``, the handler only records the request, and the main
thread leaves the spin loop and cleans up once, in order. rclpy's default
handler instead shuts the context down from a native signal thread while the
main thread, woken by KeyboardInterrupt, is already destroying the node and
executor; that race crashed a generated node with SIGSEGV on Humble.
"""

import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
from types import ModuleType, SimpleNamespace

import pytest

from scripts.create_package import create_python_package


@pytest.fixture(params=[False, True], ids=['plain', 'lifecycle'])
def entrypoint(request, monkeypatch, tmp_path):
    events = []
    state = {'active': False, 'spin_failure': None, 'signal_during_spin': None,
             'external_stop': False, 'construct_failure': None,
             'destroy_failure': None, 'init_failure': None, 'init_kwargs': None,
             'spins': 0, 'rate': 50.0, 'failures': {}, 'interrupt': None}

    def step(name):
        """Record a call and fail it when the test asks for that."""
        events.append(name)
        fail_quietly(name)

    def fail_quietly(name):
        if name in state['failures']:
            raise state['failures'][name]

    class ExternalShutdownException(Exception):
        pass

    class Node:
        def __init__(self, name, **kwargs):
            events.append('construct')
            if state['construct_failure']:
                raise state['construct_failure']

        def declare_parameter(self, name, value):
            fail_quietly('declare_parameter')

        def get_parameter(self, name):
            fail_quietly('get_parameter')
            return SimpleNamespace(value=state['rate'])

        def create_timer(self, period, callback):
            fail_quietly('create_timer')
            return object()

        def get_logger(self):
            fail_quietly('get_logger')
            return SimpleNamespace(info=lambda message: None)

        def destroy_node(self):
            events.append('destroy')
            if state['destroy_failure']:
                raise state['destroy_failure']

    class SingleThreadedExecutor:
        def add_node(self, node):
            step('add')

        def remove_node(self, node):
            step('remove')

        def shutdown(self):
            step('executor-shutdown')

        def spin_once(self, timeout_sec=None):
            assert timeout_sec is not None and timeout_sec > 0
            state['spins'] += 1
            if state['spins'] > 50:
                raise AssertionError('spin loop never observed the stop request')
            events.append('spin') if events[-1] != 'spin' else None
            if state['signal_during_spin'] is not None:
                # A real signal delivered to this process while it spins.
                os.kill(os.getpid(), state['signal_during_spin'])
            if state['external_stop']:
                state['active'] = False
            if state['spin_failure']:
                raise state['spin_failure']

    def init(*, args, **kwargs):
        events.append('init')
        state['init_kwargs'] = kwargs
        if state['init_failure']:
            raise state['init_failure']
        if state['interrupt'] is not None:
            os.kill(os.getpid(), state['interrupt'])  # as Ctrl+C while the middleware starts
        state['active'] = True

    def ok():
        return state['active']

    def try_shutdown():
        state['active'] = False
        step('try-shutdown')

    names = ('rclpy', 'rclpy.node', 'rclpy.lifecycle', 'rclpy.executors', 'rclpy.signals')
    modules = {name: ModuleType(name) for name in names}
    modules['rclpy'].init = init
    modules['rclpy'].ok = ok
    modules['rclpy'].try_shutdown = try_shutdown
    modules['rclpy.node'].Node = Node
    modules['rclpy.lifecycle'].LifecycleNode = Node
    modules['rclpy.lifecycle'].LifecycleState = object
    modules['rclpy.lifecycle'].TransitionCallbackReturn = SimpleNamespace(SUCCESS=0)
    modules['rclpy.executors'].ExternalShutdownException = ExternalShutdownException
    modules['rclpy.executors'].SingleThreadedExecutor = SingleThreadedExecutor
    modules['rclpy.signals'].SignalHandlerOptions = SimpleNamespace(NO='no-handlers')
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)

    create_python_package('shutdown_probe', tmp_path, lifecycle=request.param)
    source = Path(tmp_path) / 'shutdown_probe/shutdown_probe/shutdown_probe_node.py'

    def load(foxy=False):
        if foxy:
            monkeypatch.delitem(sys.modules, 'rclpy.signals')
            monkeypatch.setitem(sys.modules, 'rclpy.signals', None)  # ImportError
        return runpy.run_path(str(source))['main']

    original = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    yield load, events, state, ExternalShutdownException
    for sig, handler in original.items():
        signal.signal(sig, handler)


ORDERLY = ['init', 'construct', 'add', 'spin', 'remove', 'executor-shutdown',
           'destroy', 'try-shutdown']


def _handlers():
    return {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}


@pytest.mark.parametrize('signum', [signal.SIGINT, signal.SIGTERM])
def test_a_real_signal_stops_the_spin_and_cleans_up_once_in_order(entrypoint, signum):
    load, events, state, _ = entrypoint
    main = load()
    before = _handlers()
    state['signal_during_spin'] = signum
    assert main([]) is None  # no KeyboardInterrupt escapes; exit status 0
    assert events == ORDERLY
    assert state['init_kwargs'] == {'signal_handler_options': 'no-handlers'}
    assert not state['active']
    assert _handlers() == before  # the process's own handlers are restored


def test_foxy_without_signal_handler_options_still_owns_the_signals(entrypoint):
    load, events, state, _ = entrypoint
    main = load(foxy=True)
    state['signal_during_spin'] = signal.SIGINT
    assert main([]) is None
    assert events == ORDERLY
    assert state['init_kwargs'] == {}


def test_external_shutdown_ends_the_loop_cleanly(entrypoint):
    load, events, state, _ = entrypoint
    state['external_stop'] = True
    assert load()([]) is None
    assert events == ORDERLY


@pytest.mark.parametrize('kind', ['external', 'interrupt'])
def test_expected_stops_raised_by_spin_are_clean(entrypoint, kind):
    load, events, state, external_shutdown = entrypoint
    state['spin_failure'] = external_shutdown() if kind == 'external' else KeyboardInterrupt()
    assert load()([]) is None
    assert events == ORDERLY
    assert not state['active']


def test_real_spin_error_is_not_swallowed(entrypoint):
    load, events, state, _ = entrypoint
    error = RuntimeError('callback defect')
    state['spin_failure'] = error
    before = _handlers()
    with pytest.raises(RuntimeError) as caught:
        load()([])
    assert caught.value is error
    assert events == ORDERLY
    assert not state['active']
    assert _handlers() == before


def test_constructor_failure_still_closes_initialized_context(entrypoint):
    load, events, state, _ = entrypoint
    error = RuntimeError('construction defect')
    state['construct_failure'] = error
    before = _handlers()
    with pytest.raises(RuntimeError) as caught:
        load()([])
    assert caught.value is error
    assert events == ['init', 'construct', 'try-shutdown']
    assert not state['active']
    assert _handlers() == before


def test_destroy_failure_cannot_skip_context_cleanup(entrypoint):
    load, events, state, _ = entrypoint
    error = RuntimeError('destruction defect')
    state.update(destroy_failure=error, external_stop=True)
    with pytest.raises(RuntimeError) as caught:
        load()([])
    assert caught.value is error
    assert events[-2:] == ['destroy', 'try-shutdown']
    assert not state['active']


def test_failed_init_is_not_reported_as_success_or_shutdown_again(entrypoint):
    load, events, state, _ = entrypoint
    error = RuntimeError('initialization defect')
    state['init_failure'] = error
    before = _handlers()
    with pytest.raises(RuntimeError) as caught:
        load()([])
    assert caught.value is error
    assert events == ['init']
    assert _handlers() == before  # nothing installed before init succeeded


def _ends_quietly(main):
    try:
        assert main([]) is None
    except KeyboardInterrupt:  # would also stop pytest
        pytest.fail('main() raised KeyboardInterrupt')


CLEANUP = ['remove', 'executor-shutdown', 'destroy', 'try-shutdown']


def _chain(error):
    """The error and what it was raised after."""
    while error is not None:
        yield error
        error = error.__context__


@pytest.mark.parametrize('failing', [[name] for name in CLEANUP] + [CLEANUP[:2], CLEANUP])
def test_an_error_in_one_cleanup_step_skips_no_other(entrypoint, failing):
    load, events, state, _ = entrypoint
    state['external_stop'] = True
    errors = [RuntimeError(name) for name in failing]
    state['failures'] = dict(zip(failing, errors))
    state['destroy_failure'] = state['failures'].get('destroy')
    before = _handlers()
    with pytest.raises(RuntimeError) as caught:
        load()([])
    assert events == ORDERLY
    assert _handlers() == before
    assert list(_chain(caught.value)) == errors[::-1]  # the first error is not lost


def test_an_error_in_the_spin_and_in_a_cleanup_step_are_both_reported(entrypoint):
    load, events, state, _ = entrypoint
    first, second = RuntimeError('callback defect'), RuntimeError('cleanup defect')
    state.update(spin_failure=first, failures={'remove': second})
    with pytest.raises(RuntimeError) as caught:
        load()([])
    assert list(_chain(caught.value)) == [second, first]
    assert events == ORDERLY


@pytest.mark.parametrize('position', [1, 2])
@pytest.mark.parametrize('error', [ValueError('signal only works in main thread'), KeyboardInterrupt()],
                         ids=['error', 'interrupt'])
def test_a_failed_signal_registration_still_closes_the_context(entrypoint, monkeypatch, position, error):
    """The first call fails when main() runs outside the main thread; an interrupt can come before it."""
    load, events, state, _ = entrypoint
    main = load()
    before = _handlers()
    real, calls = signal.signal, []

    def register(signum, handler):
        calls.append(signum)
        if len(calls) == position:
            raise error
        return real(signum, handler)

    monkeypatch.setattr(signal, 'signal', register)
    if isinstance(error, KeyboardInterrupt):
        _ends_quietly(main)
    else:
        with pytest.raises(ValueError) as caught:
            main([])
        assert caught.value is error
    assert events == ['init', 'try-shutdown']
    assert _handlers() == before


def test_ctrl_c_during_init_ends_the_start_without_a_traceback(entrypoint):
    load, events, state, _ = entrypoint
    main = load()
    signal.signal(signal.SIGINT, signal.default_int_handler)
    before = _handlers()
    state['interrupt'] = signal.SIGINT
    _ends_quietly(main)
    assert events == ['init', 'try-shutdown']
    assert _handlers() == before


@pytest.mark.parametrize('interrupt', [False, True])
def test_a_context_that_the_caller_started_is_not_shut_down(entrypoint, interrupt):
    """rclpy.init() raises for a context that runs already."""
    load, events, state, _ = entrypoint
    state.update(active=True, init_failure=RuntimeError('Context.init() must only be called once'))
    if interrupt:
        state['init_failure'] = KeyboardInterrupt()
        _ends_quietly(load())
    else:
        with pytest.raises(RuntimeError):
            load()([])
    assert events == ['init']
    assert state['active']


def test_sigterm_ends_a_start_that_hangs_in_init(tmp_path):
    """The default handler has to stay until init() returns: ours would only record the signal."""
    create_python_package('hang_probe', tmp_path)
    source = tmp_path / 'hang_probe/hang_probe/hang_probe_node.py'
    program = """
import runpy, sys, threading, types
names = ('rclpy', 'rclpy.node', 'rclpy.executors', 'rclpy.signals')
modules = {name: types.ModuleType(name) for name in names}
sys.modules.update(modules)
modules['rclpy.node'].Node = object
modules['rclpy.executors'].ExternalShutdownException = type('ExternalShutdownException', (Exception,), {})
modules['rclpy.executors'].SingleThreadedExecutor = object
modules['rclpy.signals'].SignalHandlerOptions = types.SimpleNamespace(NO=0)
modules['rclpy'].ok = lambda: False

def init(**kwargs):
    print('init', flush=True)
    threading.Event().wait()

modules['rclpy'].init = init
runpy.run_path(sys.argv[1])['main']([])
"""
    process = subprocess.Popen([sys.executable, '-B', '-c', program, str(source)], stdout=subprocess.PIPE)
    try:
        assert process.stdout.readline() == b'init\n'
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=20) == -signal.SIGTERM
    finally:
        process.kill()
        process.communicate()


@pytest.mark.parametrize('error', [RuntimeError('defect'), KeyboardInterrupt()], ids=['error', 'interrupt'])
@pytest.mark.parametrize('entrypoint,call', [
    (False, 'declare_parameter'), (False, 'get_parameter'), (False, 'create_timer'), (False, 'get_logger'),
    (True, 'declare_parameter'), (True, 'get_logger'),
], indirect=['entrypoint'], ids=lambda value: {False: 'plain', True: 'lifecycle'}.get(value, value))
def test_a_node_whose_constructor_fails_is_destroyed_once(entrypoint, call, error):
    load, events, state, _ = entrypoint
    state['failures'] = {call: error}
    before = _handlers()
    if isinstance(error, KeyboardInterrupt):
        _ends_quietly(load())
    else:
        with pytest.raises(RuntimeError) as caught:
            load()([])
        assert caught.value is error
    assert events == ['init', 'construct', 'destroy', 'try-shutdown']
    assert _handlers() == before


def test_a_failed_destruction_does_not_hide_why_the_constructor_failed(entrypoint, capsys):
    load, events, state, _ = entrypoint
    error = RuntimeError('first defect')
    state.update(failures={'get_logger': error}, destroy_failure=RuntimeError('second defect'))
    with pytest.raises(RuntimeError) as caught:
        load()([])
    assert caught.value is error
    assert events == ['init', 'construct', 'destroy', 'try-shutdown']
    assert 'second defect' in capsys.readouterr().err


@pytest.mark.parametrize('entrypoint', [False], indirect=True, ids=['plain'])
@pytest.mark.parametrize('rate', [0.0, float('nan'), 1e-300, 'fast', True])
def test_an_unusable_rate_of_the_plain_node_destroys_it(entrypoint, rate):
    load, events, state, _ = entrypoint
    state['rate'] = rate
    with pytest.raises(ValueError):
        load()([])
    assert events == ['init', 'construct', 'destroy', 'try-shutdown']
