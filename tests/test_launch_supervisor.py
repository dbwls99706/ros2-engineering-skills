"""Real POSIX signals/asyncio with a service double; ROS gates use real launch."""

import asyncio
import collections
import contextlib
import os
import signal
import sys
import threading
from types import SimpleNamespace

import pytest

from scripts.launch_supervisor import main, run_service


pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='POSIX supervisor')


@pytest.mark.parametrize('during_cleanup', [False, True])
def test_sigint_cannot_discard_a_dequeued_callback(during_cleanup):
    events = []
    loops = []
    prior = signal.getsignal(signal.SIGINT)

    class InjectReady(collections.deque):
        def popleft(self):
            handle = super().popleft()
            if handle._callback is selected_callback:
                events.append('signal')
                os.kill(os.getpid(), signal.SIGINT)
            return handle

    def selected_callback():
        events.append('callback')

    class Service:
        async def run_async(self):
            loop = asyncio.get_running_loop()
            loops.append(loop)
            loop._ready = InjectReady(loop._ready)
            self.stopped = loop.create_future()
            if during_cleanup:
                async def background():
                    try:
                        await asyncio.Future()
                    finally:
                        loop.call_soon(selected_callback)
                        await asyncio.sleep(0)
                        events.append('cleanup')

                self.kept = loop.create_task(background())  # the loop alone would let the collector take it
                await asyncio.sleep(0)
            else:
                loop.call_soon(selected_callback)
                await asyncio.wait_for(self.stopped, timeout=2.0)
            return 0

        def shutdown(self, force_sync=False):
            assert force_sync
            events.append('shutdown')
            if not self.stopped.done():
                self.stopped.set_result(None)

    assert run_service(Service()) == 0
    assert events[:2] == ['signal', 'callback']
    assert events.count('shutdown') == 1
    if during_cleanup:
        assert 'cleanup' in events
    assert signal.getsignal(signal.SIGINT) is prior
    assert loops[0].is_closed()


@pytest.mark.parametrize('failure', [None, RuntimeError('launch failed')])
def test_return_status_failure_and_resource_ownership(failure):
    prior = signal.getsignal(signal.SIGINT)
    loops = []

    class Service:
        async def run_async(self):
            loop = asyncio.get_running_loop()
            loops.append(loop)
            await loop.run_in_executor(None, lambda: 42)
            if failure:
                raise failure
            return 7

    if failure:
        with pytest.raises(RuntimeError) as caught:
            run_service(Service())
        assert caught.value is failure
    else:
        assert run_service(Service()) == 7
    assert signal.getsignal(signal.SIGINT) is prior
    assert loops[0].is_closed()


def test_rejects_an_existing_running_loop():
    async def nested():
        with pytest.raises(RuntimeError, match='own event loop'):
            run_service(object())
    asyncio.run(nested())


def test_rejects_a_background_thread():
    errors = []

    def invoke():
        try:
            run_service(object())
        except RuntimeError as exc:
            errors.append(str(exc))

    thread = threading.Thread(target=invoke)
    thread.start()
    thread.join(timeout=2.0)
    assert errors == ['The launch supervisor must run in the main thread']


def _signal_this_thread(signum):
    """A signal to the process may go to a thread that an earlier test left, which does not block it."""
    signal.pthread_kill(threading.main_thread().ident, signum)


def test_prestart_stop_does_not_start_the_service(monkeypatch):
    release = threading.Event()
    threading.Thread(target=release.wait, daemon=True).start()
    loop = asyncio.new_event_loop()
    install = loop.add_signal_handler
    events = []
    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, set())

    def install_with_pending_stop(signum, callback):
        install(signum, callback)
        _signal_this_thread(signum)

    class Service:
        async def run_async(self):
            events.append('started')
            return 0

        def shutdown(self, force_sync=False):
            events.append('shutdown')

    monkeypatch.setattr(asyncio, 'new_event_loop', lambda: loop)
    monkeypatch.setattr(loop, 'add_signal_handler', install_with_pending_stop)
    try:
        assert run_service(Service()) == 130
    finally:
        release.set()
    assert events == ['shutdown']
    assert loop.is_closed()
    assert signal.pthread_sigmask(signal.SIG_BLOCK, set()) == previous_mask


def test_sigint_during_handler_restore_reaches_previous_handler(monkeypatch):
    loop = asyncio.new_event_loop()
    remove = loop.remove_signal_handler
    original_handler = signal.getsignal(signal.SIGINT)
    original_mask = signal.pthread_sigmask(signal.SIG_BLOCK, set())
    events = []

    def previous_handler(signum, frame):
        events.append(('previous', signum))

    def remove_with_pending_stop(signum):
        removed = remove(signum)
        _signal_this_thread(signum)
        events.append(('sent', signum))
        return removed

    class Service:
        async def run_async(self):
            return 0

    signal.signal(signal.SIGINT, previous_handler)
    monkeypatch.setattr(asyncio, 'new_event_loop', lambda: loop)
    monkeypatch.setattr(loop, 'remove_signal_handler', remove_with_pending_stop)
    try:
        assert run_service(Service()) == 0
        assert events == [
            ('sent', signal.SIGINT),
            ('previous', signal.SIGINT),
        ]
        assert signal.getsignal(signal.SIGINT) is previous_handler
        assert signal.pthread_sigmask(signal.SIG_BLOCK, set()) == original_mask
        assert loop.is_closed()
    finally:
        signal.signal(signal.SIGINT, original_handler)


def test_preserves_an_existing_idle_loop():
    previous_loop = asyncio.new_event_loop()
    asyncio.set_event_loop(previous_loop)

    class Service:
        async def run_async(self):
            assert asyncio.get_running_loop() is not previous_loop
            return 0

    try:
        assert run_service(Service()) == 0
        assert asyncio.get_event_loop() is previous_loop
        assert not previous_loop.is_closed()
    finally:
        previous_loop.close()
        asyncio.set_event_loop(None)


def test_handler_setup_failure_still_closes_owned_loop(monkeypatch):
    loop = asyncio.new_event_loop()
    prior = signal.getsignal(signal.SIGINT)
    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, set())

    def fail(*args):
        raise NotImplementedError('unsupported signal backend')

    monkeypatch.setattr(asyncio, 'new_event_loop', lambda: loop)
    monkeypatch.setattr(loop, 'add_signal_handler', fail)
    with pytest.raises(NotImplementedError, match='unsupported'):
        run_service(object())
    assert loop.is_closed()
    assert signal.getsignal(signal.SIGINT) is prior
    assert signal.pthread_sigmask(signal.SIG_BLOCK, set()) == previous_mask


@pytest.fixture
def wakeup_fd():
    """The write end of a pipe that the caller of run_service() has set as wakeup fd."""
    reader, writer = os.pipe()
    os.set_blocking(writer, False)
    before = signal.set_wakeup_fd(writer)
    yield writer
    signal.set_wakeup_fd(before)
    for fd in (reader, writer):
        with contextlib.suppress(OSError):
            os.close(fd)


def current_wakeup_fd():
    fd = signal.set_wakeup_fd(-1)
    signal.set_wakeup_fd(fd)
    return fd


class Quick:
    """A service that does *step* and gives 7."""

    def __init__(self, step=lambda: None):
        self.step = step

    async def run_async(self):
        self.step()
        await asyncio.sleep(0)
        return 7

    def shutdown(self, force_sync=False):
        pass


def test_the_wakeup_fd_of_the_caller_is_back_after_the_run(wakeup_fd):
    assert run_service(Quick()) == 7
    assert current_wakeup_fd() == wakeup_fd


def test_the_wakeup_fd_is_back_after_an_interrupt(wakeup_fd):
    assert run_service(Quick(lambda: os.kill(os.getpid(), signal.SIGINT))) == 7
    assert current_wakeup_fd() == wakeup_fd


def test_the_wakeup_fd_is_back_after_a_failure(wakeup_fd):
    def fail():
        raise RuntimeError('launch failed')

    with pytest.raises(RuntimeError, match='launch failed'):
        run_service(Quick(fail))
    assert current_wakeup_fd() == wakeup_fd


def test_the_wakeup_fd_is_back_when_no_handler_can_be_set(wakeup_fd, monkeypatch):
    loop = asyncio.new_event_loop()
    install = loop.add_signal_handler

    def fail_late(*args):
        install(*args)  # it has taken the wakeup fd by now
        raise RuntimeError('unsupported signal backend')

    monkeypatch.setattr(asyncio, 'new_event_loop', lambda: loop)
    monkeypatch.setattr(loop, 'add_signal_handler', fail_late)
    prior = signal.getsignal(signal.SIGINT)
    try:
        with pytest.raises(RuntimeError, match='unsupported'):
            run_service(Quick())
    finally:
        signal.signal(signal.SIGINT, prior)
    assert current_wakeup_fd() == wakeup_fd


def test_the_wakeup_fd_is_back_when_the_service_leaves_a_handler(wakeup_fd):
    def listen():
        asyncio.get_running_loop().add_signal_handler(signal.SIGUSR1, lambda: None)

    prior = signal.getsignal(signal.SIGUSR1)
    try:
        assert run_service(Quick(listen)) == 7
    finally:
        signal.signal(signal.SIGUSR1, prior)
    assert current_wakeup_fd() == wakeup_fd


def test_a_wakeup_fd_that_is_closed_during_the_run_does_not_hide_the_result(wakeup_fd):
    assert run_service(Quick(lambda: os.close(wakeup_fd))) == 7
    assert current_wakeup_fd() == -1


def test_a_caller_without_a_wakeup_fd_still_has_none():
    assert current_wakeup_fd() == -1
    assert run_service(Quick()) == 7
    assert current_wakeup_fd() == -1


def test_a_loop_of_the_caller_still_gets_its_signals():
    caller = asyncio.new_event_loop()
    try:
        stopped = caller.create_future()
        caller.add_signal_handler(signal.SIGTERM, stopped.set_result, 'stopped')
        assert run_service(Quick()) == 7
        os.kill(os.getpid(), signal.SIGTERM)
        assert caller.run_until_complete(asyncio.wait_for(stopped, timeout=2.0)) == 'stopped'
    finally:
        caller.close()


def test_a_signal_during_the_handover_reaches_the_wakeup_fd_of_the_caller(wakeup_fd, monkeypatch):
    loop = asyncio.new_event_loop()
    close = loop.close
    prior = signal.signal(signal.SIGINT, lambda signum, frame: None)

    def close_with_pending_stop():
        os.kill(os.getpid(), signal.SIGINT)
        close()

    monkeypatch.setattr(asyncio, 'new_event_loop', lambda: loop)
    monkeypatch.setattr(loop, 'close', close_with_pending_stop)
    told = []
    set_wakeup_fd = signal.set_wakeup_fd
    monkeypatch.setattr(signal, 'set_wakeup_fd', lambda fd: told.append(fd) or set_wakeup_fd(fd))
    try:
        assert run_service(Quick()) == 7
        assert signal.SIGINT not in signal.sigpending()
        assert told[-1] == wakeup_fd
    finally:
        signal.signal(signal.SIGINT, prior)


@pytest.mark.parametrize('argument', ['--help', '--version', '/missing/launch.py'])
def test_cli_preflight_does_not_import_ros(argument):
    with pytest.raises(SystemExit) as caught:
        main([argument])
    assert caught.value.code == (2 if argument.startswith('/missing') else 0)


def test_cli_includes_the_real_file_and_passes_arguments(tmp_path, monkeypatch):
    from scripts import launch_supervisor as supervisor

    path = tmp_path / 'bringup.launch.py'
    path.write_text('# test double only\n', encoding='utf-8')
    captures = {}

    class Service:
        def __init__(self, **kwargs):
            captures['options'] = kwargs

        def include_launch_description(self, value):
            captures['description'] = value

    monkeypatch.setitem(sys.modules, 'launch', SimpleNamespace(
        LaunchDescription=list, LaunchService=Service))
    monkeypatch.setitem(sys.modules, 'launch.actions', SimpleNamespace(
        IncludeLaunchDescription=lambda source, **kw: (source, kw)))
    monkeypatch.setitem(sys.modules, 'launch.launch_description_sources', SimpleNamespace(
        AnyLaunchDescriptionSource=lambda value: value))
    monkeypatch.setitem(sys.modules, 'ros2launch.api.api', SimpleNamespace(
        parse_launch_arguments=lambda values: [value.split(':=', 1) for value in values]))
    monkeypatch.setattr(supervisor, 'run_service', lambda service: 7)
    assert main([str(path), 'rate:=17.0', 'label:=a b']) == 7
    assert captures['options'] == {
        'argv': ['rate:=17.0', 'label:=a b'], 'noninteractive': True, 'debug': False}
    assert captures['description'] == [(str(path.resolve()), {
        'launch_arguments': [['rate', '17.0'], ['label', 'a b']]})]
