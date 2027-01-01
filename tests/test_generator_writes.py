"""A failed write leaves the user's package as it was: every failure is injected, none is assumed."""

import ast
import contextlib
import errno
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from scripts import create_package as generator

SCRIPT = Path(generator.__file__)
POSIX = os.name == 'posix'
posix_only = pytest.mark.skipif(not POSIX, reason='POSIX permissions, links and limits')
KINDS = ['cpp', 'python', 'interfaces', 'hardware_interface']


# --- helpers ---------------------------------------------------------------------

def generate(dest, kind='cpp', who='Alice', name='demo', **options):
    """What the CLI and the library functions both call, without the name probes."""
    dest = Path(dest)
    generator._generate(name, dest, kind, (dest / name).exists(), maintainer_name=who, **options)


def cli(dest, *extra, name='demo', prefix=(), **kwargs):
    return subprocess.run([*prefix, sys.executable, '-B', str(SCRIPT), name, '--dest', str(dest), *extra],
                          capture_output=True, text=True, timeout=60, **kwargs)


def tree(root):
    """Everything a user can see in root: bytes, mode, identity, links, owner and time of each file."""
    found = {}
    for directory, dirs, files in os.walk(root):
        for entry in dirs + files:
            path = Path(directory) / entry
            info = path.lstat()
            rel = path.relative_to(root).as_posix()
            found[rel] = ('dir', info.st_mode) if entry in dirs else (
                path.read_bytes(), info.st_mode, info.st_ino, info.st_nlink, info.st_uid, info.st_gid,
                info.st_mtime_ns)
    return found


def contents(root):
    return {rel: entry[0] for rel, entry in tree(root).items()}


def small(pkg, who):
    """A package of few files with each kind of change, so that a test can fail at every operation."""
    sink = generator._Sink(pkg)
    for rel in ('package.xml', 'src/node.cpp', 'src/deep/util.cpp', 'same.txt', 'new/below/file.txt'):
        sink.add_file(pkg / rel, 'same\n' if rel == 'same.txt' else f'{rel} by {who}\n' * len(who))
    sink.add_dir(pkg / 'empty')
    return sink


def make_small(pkg):
    """The earlier generation of small(), without the new paths and with a file of the user."""
    if pkg.exists():
        shutil.rmtree(pkg)
    pkg.parent.mkdir(exist_ok=True)
    generator._write_new_package(small(pkg, 'Alice'), pkg)
    shutil.rmtree(pkg / 'new')
    (pkg / 'empty').rmdir()
    (pkg / 'src' / 'mine.txt').write_text('mine\n', encoding='utf-8')
    return tree(pkg)


def small_contents(who):
    files = {rel: generator._file_bytes(text) for rel, text in small(Path('x'), who).files.items()}
    return {**files, **dict.fromkeys(['src', 'src/deep', 'new', 'new/below', 'empty'], 'dir'),
            'src/mine.txt': generator._file_bytes('mine\n')}


def expected(tmp_path, *args, **options):
    fresh = tmp_path / 'fresh'
    generate(fresh, *args, **options)
    return contents(fresh / 'demo')


class Fault:
    """Fails at the n-th operation on the file system, or from there on, through an audit hook.

    The hook sees each open, mkdir, link, rename, chmod, chown, utime, truncate, unlink and
    rmdir of this process, so the test does not depend on how the generator writes.
    """
    EVENTS = frozenset({'open', 'os.mkdir', 'os.link', 'os.rename', 'os.chmod', 'os.chown', 'os.utime',
                        'os.truncate', 'os.remove', 'os.rmdir', 'os.setxattr', 'os.scandir', 'os.listdir'})
    active = None
    installed = False

    def __init__(self, root, error, at=None, lasting=False, events=None):
        self.root, self.error, self.at, self.lasting = os.fspath(root), error, at, lasting
        self.events = events or self.EVENTS
        self.count = self.fired = 0

    @classmethod
    def hook(cls, event, args):
        fault = cls.active
        if fault is None or event not in fault.events:
            return
        if event == 'open' and not (isinstance(args[0], (str, os.PathLike))
                                    and os.fspath(args[0]).startswith(fault.root)):
            return
        fault.count += 1
        if fault.at is not None and (fault.count == fault.at or fault.lasting and fault.count > fault.at):
            fault.fired += 1
            raise (KeyboardInterrupt() if fault.error is KeyboardInterrupt
                   else OSError(fault.error, os.strerror(fault.error)))

    def __enter__(self):
        if not Fault.installed:
            sys.addaudithook(Fault.hook)
            Fault.installed = True
        Fault.active = self
        return self

    def __exit__(self, *exc_info):
        Fault.active = None


def positions(root, action, error, lasting=False):
    """(position, exception or None) for a fault at every operation of the action, one after the other."""
    at = 1
    while True:
        with Fault(root, error, at, lasting) as fault:
            failure = None
            try:
                action()
            except (OSError, KeyboardInterrupt) as exc:
                failure = exc
        if not fault.fired:
            assert failure is None
            return
        yield at, failure
        at += 1


NOT_HERE = [pytest.param(errno.EACCES, id='EACCES'), pytest.param(errno.EXDEV, id='EXDEV')]
FAULTS = [pytest.param(errno.ENOSPC, id='ENOSPC'), *NOT_HERE,
          pytest.param(KeyboardInterrupt, id='interrupt')]


# --- an existing package ----------------------------------------------------------

@pytest.mark.parametrize('error', FAULTS)
def test_a_failure_at_any_operation_leaves_the_old_or_the_new_package(tmp_path, capsys, error):
    """Old means the same files, not copies: identity, links, modes, owners and times."""
    pkg = tmp_path / 'demo'
    before, new, seen = make_small(pkg), small_contents('Bob'), 0
    for at, failure in positions(tmp_path, lambda: generator._update_package(small(pkg, 'Bob'), pkg), error):
        seen += 1
        leftover = pkg / generator._BACKUP
        message = str(failure) if failure else capsys.readouterr().err
        if leftover.exists():  # the cleanup itself failed; the message names what is left
            assert str(leftover) in message, at
            shutil.rmtree(leftover)
        if failure is None:
            assert contents(pkg) == new, at
            before = make_small(pkg)
        else:
            assert tree(pkg) == before, (at, message)
            assert 'as it was before' in message or 'Nothing was written' in message, (at, message)
    assert seen > 40
    assert contents(pkg) == new  # the last run, with the fault behind its end


@pytest.mark.parametrize('error', FAULTS)
def test_when_nothing_works_any_more_the_old_content_is_kept_and_named(tmp_path, capsys, error):
    pkg, lost = tmp_path / 'demo', 0
    make_small(pkg)
    start, new = contents(pkg), small_contents('Bob')
    for at, failure in positions(tmp_path, lambda: generator._update_package(small(pkg, 'Bob'), pkg),
                                 error, lasting=True):
        backup = pkg / generator._BACKUP
        message = str(failure) if failure else capsys.readouterr().err
        now = {rel: data for rel, data in contents(pkg).items() if not rel.startswith(generator._BACKUP)}
        if backup.exists():
            assert str(backup) in message, at
        if failure is None:
            assert now == new, at
        elif 'could not be put back' in message:
            lost += 1
            named = message.split('put back: ')[1].split('. Their')[0].split(', ')
            for rel, data in start.items():
                assert now.get(rel) == data or rel in named, (at, rel)
            for rel in named:
                assert (backup / 'before' / rel).read_bytes() == start[rel], (at, rel)
        else:
            left = {rel for rel in set(now) - set(start) if str(pkg / rel) in message}
            assert {rel: data for rel, data in now.items() if rel not in left} == start, (at, message)
        make_small(pkg)
    assert lost


@pytest.mark.parametrize('kind', KINDS)
def test_a_failed_rename_of_any_generated_file_leaves_the_old_package(tmp_path, kind):
    generate(tmp_path, kind, 'Alice')
    pkg = tmp_path / 'demo'
    before, start = tree(pkg), contents(pkg)
    generate(tmp_path / 'new', kind, 'Bob')
    changed = [rel for rel, data in contents(tmp_path / 'new' / 'demo').items() if data != start[rel]]
    for position in range(1, len(changed) + 1):
        with Fault(tmp_path, errno.EIO, position, events=frozenset({'os.rename'})) as fault:
            with pytest.raises(OSError, match='as it was before'):
                generate(tmp_path, kind, 'Bob')
        assert fault.fired and tree(pkg) == before
    assert 'package.xml' in changed


@pytest.mark.parametrize('denied', [('os.rename',), ('os.link', 'os.rename')])
@pytest.mark.parametrize('error', NOT_HERE)
def test_force_works_where_files_cannot_be_renamed(tmp_path, error, denied):
    """A package on its own mount, or files mounted one by one: the overwrite in place is the only way."""
    generate(tmp_path / 'ws', 'python', 'Alice')
    pkg = tmp_path / 'ws' / 'demo'
    before = tree(pkg)
    with Fault(tmp_path, error, at=1, lasting=True, events=frozenset(denied)) as fault:
        generate(tmp_path / 'ws', 'python', 'Bob')
    assert fault.fired
    assert contents(pkg) == expected(tmp_path, 'python', 'Bob')
    assert {rel: entry[2] for rel, entry in tree(pkg).items() if len(entry) > 2} == {
        rel: entry[2] for rel, entry in before.items() if len(entry) > 2}


def test_a_run_that_may_make_no_directory_anywhere_ends_at_once(tmp_path, monkeypatch):
    """On Windows, tempfile takes the refusal for a name that is in use, and tries two thousand million others."""
    generate(tmp_path, 'python', 'Alice')
    before = tree(tmp_path / 'demo')
    monkeypatch.setattr(generator.tempfile, '_os', SimpleNamespace(**{**vars(os), 'name': 'nt'}))
    monkeypatch.setattr(generator.tempfile, 'TMP_MAX', 1000)
    with Fault(tmp_path, errno.EACCES, at=1, lasting=True, events=frozenset({'os.mkdir'})) as fault:
        with pytest.raises(OSError, match='Nothing was written'):
            generate(tmp_path, 'python', 'Bob')
    assert fault.fired < 5
    assert tree(tmp_path / 'demo') == before


def test_a_failed_overwrite_in_place_is_undone_from_the_checked_copy(tmp_path):
    """No rename works, and each write in place fails after its bytes are in the file."""
    generate(tmp_path / 'ws', 'python', 'Alice')
    pkg = tmp_path / 'ws' / 'demo'
    before = tree(pkg)
    real, calls = os.ftruncate, []

    for position in range(1, 4):
        def truncate(fd, size, calls=calls):
            calls.append(size)
            if len(calls) == position:
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
            real(fd, size)
        calls.clear()
        with pytest.MonkeyPatch.context() as patch, pytest.raises(OSError, match='as it was before'):
            patch.setattr(os, 'ftruncate', truncate)
            with Fault(tmp_path, errno.EXDEV, at=1, lasting=True, events=frozenset({'os.rename'})):
                generate(tmp_path / 'ws', 'python', 'Bob')
        assert len(calls) > position
        assert tree(pkg) == before


def test_no_file_is_overwritten_without_a_copy_that_was_read_back(tmp_path, monkeypatch):
    """A disk that returns other bytes than it was given stops the run before the first change."""
    generate(tmp_path / 'ws', 'python', 'Alice')
    pkg = tmp_path / 'ws' / 'demo'
    before = tree(pkg)
    copystat = shutil.copystat

    def damage(source, target, **kwargs):
        copystat(source, target, **kwargs)
        if Path(target).name == 'setup.py':
            Path(target).write_bytes(b'damaged')
    monkeypatch.setattr(shutil, 'copystat', damage)
    with pytest.raises(OSError, match='the copy differs.*as it was before'):
        generate(tmp_path / 'ws', 'python', 'Bob')
    assert tree(pkg) == before


def test_an_edit_during_the_run_is_not_overwritten(tmp_path, monkeypatch):
    generate(tmp_path / 'ws', 'python', 'Alice')
    pkg = tmp_path / 'ws' / 'demo'
    before = contents(pkg)
    replace = generator._replace_file

    def edit_then_replace(package, backup, rel):
        if rel != 'setup.py':
            (package / 'setup.py').write_text('# saved in an editor\n', encoding='utf-8')
        replace(package, backup, rel)
    monkeypatch.setattr(generator, '_replace_file', edit_then_replace)
    with pytest.raises(OSError, match='changed during this run'):
        generate(tmp_path / 'ws', 'python', 'Bob')
    assert contents(pkg) == {**before, 'setup.py': b'# saved in an editor\n'.replace(b'\n', os.linesep.encode())}


@posix_only
def test_force_keeps_modes_and_leaves_the_other_name_of_a_hard_link_alone(tmp_path):
    generate(tmp_path / 'ws', 'python', 'Alice')
    pkg = tmp_path / 'ws' / 'demo'
    (pkg / 'setup.py').chmod(0o755)
    (pkg / 'README.md').chmod(0o600)
    os.link(pkg / 'package.xml', tmp_path / 'kept.xml')  # such as a backup made with cp -al
    old = (tmp_path / 'kept.xml').read_bytes()
    generate(tmp_path / 'ws', 'python', 'Bob')
    assert stat.S_IMODE((pkg / 'setup.py').stat().st_mode) == 0o755
    assert stat.S_IMODE((pkg / 'README.md').stat().st_mode) == 0o600
    assert (tmp_path / 'kept.xml').read_bytes() == old
    assert b'Bob' in (pkg / 'package.xml').read_bytes()


@posix_only
@pytest.mark.skipif(POSIX and os.geteuid() != 0, reason='only root can give a file away')
def test_force_as_root_keeps_the_owner_of_a_file(tmp_path):
    """In a container the workspace often belongs to the user of the host."""
    generate(tmp_path / 'ws', 'python', 'Alice')
    target = tmp_path / 'ws' / 'demo' / 'package.xml'
    os.chown(target, 1234, 2345)
    generate(tmp_path / 'ws', 'python', 'Bob')
    assert b'Bob' in target.read_bytes()
    assert (target.stat().st_uid, target.stat().st_gid) == (1234, 2345)
    # Without the right to give files away, a rename would change the owner, so the file is kept.
    target.chmod(0o666)
    inode = target.stat().st_ino
    result = cli(tmp_path / 'ws', '--type', 'python', '--maintainer-name', 'Carol', '--force',
                 prefix=unprivileged())
    assert result.returncode == 0, result.stderr
    assert b'Carol' in target.read_bytes() and target.stat().st_ino == inode
    assert (target.stat().st_uid, target.stat().st_gid) == (1234, 2345)


def test_unchanged_files_are_not_written(tmp_path):
    generate(tmp_path / 'ws', 'python', 'Alice')
    before = tree(tmp_path / 'ws' / 'demo')
    generate(tmp_path / 'ws', 'python', 'Alice')
    assert tree(tmp_path / 'ws' / 'demo') == before
    generate(tmp_path / 'ws', 'python', 'Bob')
    after = tree(tmp_path / 'ws' / 'demo')
    assert after['setup.cfg'] == before['setup.cfg'] and after['package.xml'] != before['package.xml']


# --- permissions, limits and parallel runs, with real processes --------------------

def unprivileged():
    """Command prefix that makes file modes count, also for root."""
    if os.geteuid() != 0:
        return ()
    if shutil.which('setpriv') is None:
        pytest.skip('root ignores file modes, and setpriv is not installed')
    return ('setpriv', '--bounding-set=-dac_override,-dac_read_search,-fowner,-chown')


@contextlib.contextmanager
def mode(path, value):
    old = stat.S_IMODE(path.stat().st_mode)
    path.chmod(value)
    try:
        yield
    finally:
        path.chmod(old)


FORCE = ('--type', 'python', '--maintainer-name', 'Bob', '--force')


@posix_only
@pytest.mark.parametrize('rel', ['package.xml', 'setup.py', 'demo/demo_node.py'])
@pytest.mark.parametrize('value, reason', [(0o444, 'read-only'), (0o200, 'Permission denied')])
def test_a_protected_file_stops_force_before_any_change(tmp_path, rel, value, reason):
    generate(tmp_path, 'python', 'Alice')
    pkg = tmp_path / 'demo'
    before, inside = tree(pkg), pkg.stat().st_mtime_ns
    with mode(pkg / rel, value):
        result = cli(tmp_path, *FORCE, prefix=unprivileged())
    assert result.returncode == 1 and 'Traceback' not in result.stderr
    assert f'  {rel}  [{reason}]' in result.stderr and 'Nothing was written' in result.stderr
    assert tree(pkg) == before and pkg.stat().st_mtime_ns == inside


def test_a_read_only_file_stops_every_user_before_any_change(tmp_path):
    """Root could write it, but the file was protected on purpose."""
    generate(tmp_path, 'python', 'Alice')
    with mode(tmp_path / 'demo' / 'setup.py', 0o444):
        before = tree(tmp_path / 'demo')
        with pytest.raises(OSError, match=r'Nothing was written.\n  setup.py  \[read-only\]'):
            generate(tmp_path, 'python', 'Bob')
        assert tree(tmp_path / 'demo') == before
        generate(tmp_path, 'python', 'Alice')  # nothing to change, so nothing to refuse


@posix_only
def test_a_new_file_in_a_read_only_directory_stops_force_before_any_change(tmp_path):
    generate(tmp_path, 'python', 'Alice')
    pkg = tmp_path / 'demo'
    (pkg / 'launch' / 'bringup.launch.py').unlink()
    before = tree(pkg)
    with mode(pkg / 'launch', 0o555):
        result = cli(tmp_path, *FORCE, prefix=unprivileged())
    assert result.returncode == 1 and 'Traceback' not in result.stderr
    assert 'launch/bringup.launch.py' in result.stderr and 'read-only directory' in result.stderr
    assert tree(pkg) == before


@posix_only
@pytest.mark.parametrize('closed', ['..', '.', 'launch'])
def test_force_writes_files_whose_directory_is_read_only(tmp_path, closed):
    """The parent of the package, the package itself, one directory of it: all worked before."""
    ws = tmp_path / 'ws'
    generate(ws, 'python', 'Alice')
    want = expected(tmp_path, 'python', 'Bob')
    with mode(ws / 'demo' / closed, 0o555):
        result = cli(ws, *FORCE, prefix=unprivileged(), env={**os.environ, 'TMPDIR': str(tmp_path)})
    assert result.returncode == 0, result.stderr
    assert contents(ws / 'demo') == want
    assert not [p for p in tmp_path.rglob('*') if p.name.startswith(('.create_package', 'create_package-'))]


@posix_only
def test_a_target_that_is_no_regular_file_is_refused(tmp_path):
    generate(tmp_path, 'python', 'Alice')
    (tmp_path / 'demo' / 'README.md').unlink()
    os.mkfifo(tmp_path / 'demo' / 'README.md')  # opening it would wait for a reader
    before = contents_without_fifo(tmp_path / 'demo')
    result = cli(tmp_path, *FORCE)
    assert result.returncode == 1 and '  README.md  [not a regular file]' in result.stderr
    assert contents_without_fifo(tmp_path / 'demo') == before


def contents_without_fifo(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob('*') if p.is_file()}


@posix_only
@pytest.mark.parametrize('limit', [0, 700, 1500, 2300])
@pytest.mark.parametrize('existing', [True, False])
def test_a_write_that_stops_in_the_middle_of_a_file(tmp_path, limit, existing):
    """A real short write: the process may not write files longer than the limit."""
    import resource
    if existing:
        generate(tmp_path, 'python', 'Alice')
    before = tree(tmp_path)
    result = cli(tmp_path, *FORCE, preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit)),
                 env={**os.environ, 'CXX': 'no-such-compiler'})
    assert result.returncode == 1 and 'Traceback' not in result.stderr, result.stderr
    assert os.strerror(errno.EFBIG) in result.stderr
    assert tree(tmp_path) == before


def test_two_runs_on_one_package_do_not_mix(tmp_path):
    generate(tmp_path / 'ws', 'python', 'Alice')
    pkg = tmp_path / 'ws' / 'demo'
    wanted = [expected(tmp_path, 'python', 'Bob' * 2), None]
    shutil.rmtree(tmp_path / 'fresh')
    wanted[1] = expected(tmp_path, 'python', 'Carol')
    for _ in range(3):
        runs = [subprocess.Popen([sys.executable, '-B', str(SCRIPT), 'demo', '--dest', str(tmp_path / 'ws'),
                                  '--type', 'python', '--force', '--maintainer-name', who],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                for who in ('BobBob', 'Carol')]
        results = [(*run.communicate(timeout=60), run.returncode) for run in runs]
        assert contents(pkg) in wanted
        assert any(code == 0 for _, _, code in results)
        for _, err, code in results:
            assert code == 0 or 'another run is writing this package' in err or 'changed during' in err, err
            assert 'Traceback' not in err


@pytest.mark.parametrize('real_link', [False, True])
def test_an_entry_that_vanishes_during_the_link_check(tmp_path, monkeypatch, real_link):
    """Another run removes its lock directory while this one looks for links."""
    generate(tmp_path, 'python', 'Alice')
    pkg = tmp_path / 'demo'
    lock = pkg / generator._BACKUP
    lock.mkdir()
    is_link, seen = generator._is_link, []

    def other_run_ends(path):
        if real_link and Path(path).parent == pkg:  # every name is a link, and the first one is gone
            seen.append(path)
            if len(seen) == 1:
                raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), path)
            return True
        result = is_link(path)
        if Path(path) == lock:
            seen.append(path)
            lock.rmdir()
        return result
    monkeypatch.setattr(generator, '_is_link', other_run_ends)
    assert generator._contains_link(str(pkg)) is real_link
    assert len(seen) == (2 if real_link else 1)


def test_a_run_that_starts_between_the_check_and_the_lock_wins(tmp_path, monkeypatch):
    generate(tmp_path, 'python', 'Alice')
    plan = generator._plan_update

    def other_run_locks(sink, pkg):
        result = plan(sink, pkg)
        (pkg / generator._BACKUP).mkdir()
        return result
    monkeypatch.setattr(generator, '_plan_update', other_run_locks)
    with pytest.raises(OSError, match='another run is writing this package'):
        generate(tmp_path, 'python', 'Bob')
    lock = tmp_path / 'demo' / generator._BACKUP
    assert lock.is_dir() and not list(lock.iterdir())  # the lock of the other run stays
    lock.rmdir()
    assert contents(tmp_path / 'demo') == expected(tmp_path, 'python', 'Alice')


def test_a_package_that_appears_after_the_check_needs_force(tmp_path, monkeypatch, capsys):
    """The other run finishes between the look at the destination and the first write."""
    render = generator._render_tree

    def other_run_first(name, kind, **options):
        monkeypatch.setattr(generator, '_render_tree', render)
        if not (tmp_path / name).exists():
            generate(tmp_path, 'python', 'Alice')
        return render(name, kind, **options)
    monkeypatch.setattr(generator, '_name_findings', lambda *args, **kwargs: ([], []))
    monkeypatch.setattr(generator, '_render_tree', other_run_first)
    with pytest.raises(SystemExit) as stop:
        generator.main(['demo', '--dest', str(tmp_path), '--type', 'python', '--maintainer-name', 'Bob'])
    assert stop.value.code == 1 and 'No package was written' in capsys.readouterr().err
    assert contents(tmp_path / 'demo') == expected(tmp_path, 'python', 'Alice')


def test_only_one_of_several_runs_makes_a_new_package(tmp_path):
    runs = [subprocess.Popen([sys.executable, '-B', str(SCRIPT), 'demo', '--dest', str(tmp_path / 'ws'),
                              '--type', 'python', '--maintainer-name', who],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for who in ('Alice', 'Bob', 'Carol')]
    results = [(*run.communicate(timeout=60), run.returncode) for run in runs]
    assert sorted(code for _, _, code in results) == [0, 1, 1], results
    assert all('Traceback' not in err and 'xists' in err for _, err, code in results if code)
    assert os.listdir(tmp_path / 'ws') == ['demo']
    winner = ('Alice', 'Bob', 'Carol')[[code for _, _, code in results].index(0)]
    assert contents(tmp_path / 'ws' / 'demo') == expected(tmp_path, 'python', winner)


def test_a_package_that_appears_at_the_last_moment_is_kept(tmp_path, monkeypatch, capsys):
    """The directory above it is new, and now holds the package of the other run."""
    pkg = tmp_path / 'ws' / 'src' / 'demo'

    def rename(source, target, real=os.rename):
        pkg.mkdir()
        (pkg / 'package.xml').write_text('of the other run')
        real(source, target)

    monkeypatch.setattr(generator.os, 'rename', rename)
    with pytest.raises(SystemExit) as stopped:
        generator.main(['demo', '--dest', str(pkg.parent), '--type', 'python'])
    err = capsys.readouterr().err
    assert stopped.value.code == 1 and f"File exists: '{pkg}'" in err and 'Delete' not in err
    assert os.listdir(pkg.parent) == ['demo'] and contents(pkg) == {'package.xml': b'of the other run'}


def test_an_update_stops_when_another_one_has_just_ended(tmp_path, monkeypatch, capsys):
    """It ends after this run looked at the files, and before this run makes its backup directory."""
    generate(tmp_path, 'python', 'Carol')
    os.unlink(tmp_path / 'demo' / 'setup.cfg')  # the only file that this run has to write
    options = ['demo', '--dest', str(tmp_path), '--type', 'python', '--force', '--maintainer-name']

    def open_backup(pkg, real=generator._open_backup):
        monkeypatch.setattr(generator, '_open_backup', real)
        generator.main([*options, 'Bob'])
        return real(pkg)

    monkeypatch.setattr(generator, '_open_backup', open_backup)
    with pytest.raises(SystemExit) as stopped:
        generator.main([*options, 'Carol'])
    assert stopped.value.code == 1 and 'changed during this run' in capsys.readouterr().err
    assert contents(tmp_path / 'demo') == expected(tmp_path, 'python', 'Bob')


@posix_only
def test_a_killed_run_leaves_the_old_files_and_the_next_run_names_them(tmp_path):
    """SIGKILL in the middle of the changes: no handler can run, so the next run has to say it."""
    generate(tmp_path, 'python', 'Alice')
    pkg = tmp_path / 'demo'
    start = contents(pkg)
    code = ('import os, signal, sys\n'
            f'sys.path.insert(0, {str(SCRIPT.parent)!r})\n'
            'import create_package as g\n'
            'real, calls = g._replace_file, []\n'
            'def replace(*args):\n'
            '    real(*args)\n'
            '    calls.append(1)\n'
            '    if len(calls) == 3:\n'
            '        os.kill(os.getpid(), signal.SIGKILL)\n'
            'g._replace_file = replace\n'
            f'g.main({["demo", "--dest", str(tmp_path), *FORCE]!r})\n')
    killed = subprocess.run([sys.executable, '-B', '-c', code], capture_output=True, text=True, timeout=60)
    assert killed.returncode == -9, killed.stderr
    mixed = tree(pkg)
    result = cli(tmp_path, *FORCE)
    before = pkg / generator._BACKUP / 'before'
    assert result.returncode == 1 and str(pkg / generator._BACKUP) in result.stderr
    assert "'before'" in result.stderr and tree(pkg) == mixed
    shutil.copytree(before, pkg, dirs_exist_ok=True)  # what the message says
    shutil.rmtree(before.parent)
    assert contents(pkg) == start
    assert cli(tmp_path, *FORCE).returncode == 0


@posix_only
def test_ctrl_c_in_the_middle_restores_the_package(tmp_path):
    generate(tmp_path, 'python', 'Alice')
    before = tree(tmp_path / 'demo')
    code = ('import os, signal, sys\n'
            # A background job of a shell starts with SIGINT ignored, and so would this child.
            'signal.signal(signal.SIGINT, signal.default_int_handler)\n'
            f'sys.path.insert(0, {str(SCRIPT.parent)!r})\n'
            'import create_package as g\n'
            'real, restore = g._replace_file, g._restore_file\n'
            'def replace(pkg, backup, rel):\n'
            '    real(pkg, backup, rel)\n'
            '    if rel == "setup.py":\n'
            '        os.kill(os.getpid(), signal.SIGINT)\n'
            'def again(*args):\n'
            '    g._restore_file = restore\n'
            '    os.kill(os.getpid(), signal.SIGINT)\n'
            '    restore(*args)\n'
            'g._replace_file, g._restore_file = replace, again\n'
            f'g.main({["demo", "--dest", str(tmp_path), *FORCE]!r})\n')
    result = subprocess.run([sys.executable, '-B', '-c', code], capture_output=True, text=True, timeout=60)
    assert result.returncode == 130 and 'Traceback' not in result.stderr
    assert 'interrupted. Every file is as it was before.' in result.stderr
    assert tree(tmp_path / 'demo') == before


# --- directories that are read-only: hard links, parallel and killed runs ------------

def read_only_run(tmp_path, before='', who='Bob', temp='tmp', **kwargs):
    """Popen of `--force` in which the code `before` has changed the generator `g`."""
    (tmp_path / temp).mkdir(exist_ok=True)
    options = ['demo', '--dest', str(tmp_path / 'ws'), '--type', 'python', '--force', '--maintainer-name', who]
    code = (f'import os, signal, sys, time\nsys.path.insert(0, {str(SCRIPT.parent)!r})\n'
            f'import create_package as g\n{before}\ng.main({options!r})\n')
    return subprocess.Popen([*unprivileged(), sys.executable, '-B', '-c', code], text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env={**os.environ, 'TMPDIR': str(tmp_path / temp)}, **kwargs)


def waits_in(function, tmp_path, then=''):
    """Code for read_only_run(): the first call of the function ends, and the run waits for the file `go`."""
    return (f'real, calls = g.{function}, []\n'
            'def wait(*args):\n'
            '    result = real(*args)\n'
            '    calls.append(1)\n'
            '    if len(calls) == 1:\n'
            f'        open({str(tmp_path / "waits")!r}, "x").close()\n'
            f'        while not os.path.exists({str(tmp_path / "go")!r}):\n'
            '            time.sleep(0.01)\n'
            f'        {then or "pass"}\n'
            '    return result\n'
            f'g.{function} = wait\n')


def until_it_waits(run, tmp_path):
    end = time.monotonic() + 50
    while not (tmp_path / 'waits').exists():
        assert run.poll() is None and time.monotonic() < end, run.communicate()
        time.sleep(0.01)


@posix_only
@pytest.mark.parametrize('kind, closed, rel', [
    *[(kind, '.', 'package.xml') for kind in KINDS], ('cpp', '.', 'src/main.cpp'),
    ('cpp', 'launch', 'launch/bringup.launch.py'), ('python', 'launch', 'launch/bringup.launch.py'),
    ('cpp', 'include/demo', 'include/demo/demo_node.hpp'), ('hardware_interface', 'src', 'src/demo_hardware.cpp')])
def test_force_never_writes_through_a_hard_link_in_a_read_only_directory(tmp_path, kind, closed, rel):
    """Such as a backup made with cp -al. A rename is not possible there, and an overwrite would change both."""
    ws, saved = tmp_path / 'ws', tmp_path / 'saved'
    generate(ws, kind, 'Before')
    os.link(ws / 'demo' / rel, saved)
    options = ('--type', kind, '--maintainer-name', 'After', '--force')
    with mode(ws / 'demo' / closed, 0o555):
        before = tree(tmp_path)
        result = cli(ws, *options, prefix=unprivileged())
        assert tree(tmp_path) == before
    assert result.returncode == 1 and 'Traceback' not in result.stderr
    assert f'  {rel}  [' in result.stderr and 'hard link' in result.stderr and 'Nothing was written' in result.stderr
    old = saved.read_bytes()
    assert cli(ws, *options, prefix=unprivileged()).returncode == 0  # the directory is writable again
    assert saved.read_bytes() == old != (ws / 'demo' / rel).read_bytes()


@posix_only
@pytest.mark.parametrize('closed', ['.', 'launch'])
def test_hard_links_that_no_write_can_change_do_not_stop_force(tmp_path, closed):
    ws = tmp_path / 'ws'
    generate(ws, 'python', 'Alice')
    pkg = ws / 'demo'
    (pkg / 'launch' / 'mine.txt').write_text('mine\n', encoding='utf-8')
    linked = ['setup.cfg', 'launch/mine.txt'] + (['package.xml'] if closed == 'launch' else [])
    for rel in linked:  # not generated, not changed, or in a directory that is writable
        os.link(pkg / rel, tmp_path / Path(rel).name)
    saved = {rel: (tmp_path / Path(rel).name).read_bytes() for rel in linked}
    with mode(pkg / closed, 0o555):
        result = cli(ws, *FORCE, prefix=unprivileged())
    assert result.returncode == 0, result.stderr
    assert contents(pkg) == {**expected(tmp_path, 'python', 'Bob'), 'launch/mine.txt': b'mine\n'}
    assert {rel: (tmp_path / Path(rel).name).read_bytes() for rel in linked} == saved


@posix_only
@pytest.mark.parametrize('denied', [('os.rename',), ('os.link', 'os.rename')])
@pytest.mark.parametrize('late', [False, True])
def test_a_hard_link_is_seen_directly_before_an_overwrite(tmp_path, monkeypatch, denied, late):
    """No rename works although the directory is writable. The link of the run itself does not count."""
    generate(tmp_path / 'ws', 'python', 'Alice')
    pkg, saved = tmp_path / 'ws' / 'demo', tmp_path / 'saved.py'
    old, replace = contents(pkg), generator._replace_file

    def link_then_replace(package, backup, rel):
        if rel == 'setup.py' and late:
            os.link(pkg / rel, saved)
        if os.path.basename(rel) != 'setup.py' or saved.exists():
            with Fault(tmp_path, errno.EXDEV, at=1, lasting=True, events=frozenset(denied)):
                replace(package, backup, rel)
    if not late:
        os.link(pkg / 'setup.py', saved)
    monkeypatch.setattr(generator, '_replace_file', link_then_replace)
    with pytest.raises(OSError, match='hard link.*as it was before'):
        generate(tmp_path / 'ws', 'python', 'Bob')
    assert contents(pkg) == old and saved.read_bytes() == old['setup.py']


@posix_only
def test_a_restore_does_not_write_through_a_hard_link_made_during_the_run(tmp_path, monkeypatch):
    generate(tmp_path / 'ws', 'python', 'Alice')
    pkg, saved, done = tmp_path / 'ws' / 'demo', tmp_path / 'saved', []
    old, replace = contents(pkg), generator._replace_file

    def replace_then_link(package, backup, rel):
        if done:
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        replace(package, backup, rel)
        os.link(pkg / rel, saved)
        done.append((rel, saved.read_bytes()))
    monkeypatch.setattr(generator, '_replace_file', replace_then_link)
    with Fault(tmp_path, errno.EXDEV, at=1, lasting=True, events=frozenset({'os.rename'})):
        with pytest.raises(OSError, match='could not be put back') as failure:
            generate(tmp_path / 'ws', 'python', 'Bob')
    (rel, linked), = done
    before = pkg / generator._BACKUP / 'before'
    assert saved.read_bytes() == linked != old[rel]
    assert f'put back: {rel}. ' in str(failure.value) and str(before) in str(failure.value)
    assert (before / rel).read_bytes() == old[rel]


def test_a_restore_keeps_what_someone_else_saved_in_the_meantime(tmp_path, monkeypatch):
    generate(tmp_path / 'ws', 'python', 'Alice')
    pkg, done = tmp_path / 'ws' / 'demo', []
    old, replace = contents(pkg), generator._replace_file

    def replace_then_edit(package, backup, rel):
        if len(done) == 2:
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        replace(package, backup, rel)
        if not done:
            (pkg / rel).write_bytes(b'saved in an editor')
        done.append(rel)
    monkeypatch.setattr(generator, '_replace_file', replace_then_edit)
    with pytest.raises(OSError, match='could not be put back') as failure:
        generate(tmp_path / 'ws', 'python', 'Bob')
    before = pkg / generator._BACKUP / 'before'
    assert f'put back: {done[0]}. ' in str(failure.value) and (before / done[0]).read_bytes() == old[done[0]]
    shutil.rmtree(before.parent)
    assert contents(pkg) == {**old, done[0]: b'saved in an editor'}


@posix_only
@pytest.mark.parametrize('function, fails', [('_replace_file', False), ('_replace_file', True),
                                             ('_restore_file', True), ('_remove_tree', False)])
@pytest.mark.parametrize('second', ['absolute', 'relative', 'through a link', 'writable again'])
def test_a_second_run_is_refused_until_the_first_one_has_ended(tmp_path, function, fails, second):
    """In a read-only package: from the first change to the end of the restore and the cleanup."""
    ws = tmp_path / 'ws'
    generate(ws, 'python', 'Alice')
    want = {who: expected(tmp_path / who, 'python', who) for who in ('Alice', 'Bob', 'Clara')}
    (tmp_path / 'link').symlink_to(ws)
    (tmp_path / 'other').mkdir()
    code = waits_in(function, tmp_path, 'raise OSError(5, "stopped")' if fails and function == '_replace_file' else '')
    if function == '_restore_file':
        code += ('def broken(*args, replace=g._replace_file):\n'
                 '    replace(*args)\n'
                 '    raise OSError(5, "stopped")\n'
                 'g._replace_file = broken\n')
    clara = ('--type', 'python', '--maintainer-name', 'Clara', '--force')
    dest, cwd = {'relative': ('ws', tmp_path), 'through a link': (tmp_path / 'link', None)}.get(second, (ws, None))
    with mode(ws / 'demo', 0o555):
        bob = read_only_run(tmp_path, code)
        try:
            until_it_waits(bob, tmp_path)
            if second == 'writable again':
                (ws / 'demo').chmod(0o755)
            during = contents(ws / 'demo')
            refused = cli(dest, *clara, prefix=unprivileged(), cwd=cwd,
                          env={**os.environ, 'TMPDIR': str(tmp_path / 'other')})
            assert contents(ws / 'demo') == during
        finally:
            (tmp_path / 'go').touch()
            _, err = bob.communicate(timeout=60)
        assert refused.returncode == 1 and 'another run is writing this package' in refused.stderr, refused.stderr
        assert 'Nothing was written' in refused.stderr and 'Traceback' not in refused.stderr
        assert bob.returncode == (1 if fails else 0), err
        assert ('Every file is as it was before.' in err) is fails
        assert contents(ws / 'demo') == want['Alice' if fails else 'Bob']
        assert os.listdir(tmp_path / 'tmp') == os.listdir(tmp_path / 'other') == []
        result = cli(ws, *clara, prefix=unprivileged())
        assert result.returncode == 0, result.stderr
        assert contents(ws / 'demo') == want['Clara']


@posix_only
@pytest.mark.parametrize('value', [0o555, 0o755])
def test_a_run_killed_in_a_read_only_package_is_named_by_the_next_one(tmp_path, value):
    """Its backup is not in the package, so the next run has to look for it, also when the mode was changed."""
    ws = tmp_path / 'ws'
    generate(ws, 'python', 'Alice')
    pkg, start = ws / 'demo', contents(ws / 'demo')
    with mode(pkg, 0o555):
        killed = read_only_run(tmp_path, waits_in('_replace_file', tmp_path, 'os.kill(os.getpid(), signal.SIGKILL)'))
        (tmp_path / 'go').touch()
        _, err = killed.communicate(timeout=60)
        assert killed.returncode == -9, err
    mixed = tree(pkg)
    assert contents(pkg) != start
    backup, = (tmp_path / 'tmp').iterdir()
    with mode(pkg, value):
        again = read_only_run(tmp_path, who='Clara')
        _, err = again.communicate(timeout=60)
        assert again.returncode == 1 and 'Traceback' not in err
        assert f"'{backup}'" in err and "'before'" in err and 'Nothing was written' in err
        assert tree(pkg) == mixed
        shutil.copytree(backup / 'before', pkg, dirs_exist_ok=True)  # what the message says
        shutil.rmtree(backup)
        assert contents(pkg) == start
        again = read_only_run(tmp_path, who='Clara')
        _, err = again.communicate(timeout=60)
        assert again.returncode == 0, err
    assert contents(pkg) == expected(tmp_path, 'python', 'Clara')


@posix_only
@pytest.mark.parametrize('missing', [
    'g.fcntl = None', 'def no(*args):\n    raise OSError(g.errno.ENOLCK, "No locks")\ng.fcntl.flock = no'])
def test_without_locks_only_a_writable_package_is_changed(tmp_path, missing):
    """Windows, or a file system that has none: the backup directory in the package is the lock there."""
    ws = tmp_path / 'ws'
    generate(ws, 'python', 'Alice')
    with mode(ws / 'demo', 0o555):
        before = tree(ws / 'demo')
        run = read_only_run(tmp_path, missing)
        _, err = run.communicate(timeout=60)
        assert run.returncode == 1 and 'Nothing was written' in err and 'Traceback' not in err
        assert 'read-only' in err and tree(ws / 'demo') == before and os.listdir(tmp_path / 'tmp') == []
    run = read_only_run(tmp_path, missing)
    _, err = run.communicate(timeout=60)
    assert run.returncode == 0, err
    assert contents(ws / 'demo') == expected(tmp_path, 'python', 'Bob')


# --- another program saves a file during the run ---------------------------------------

EDIT = b'# saved by editor\n'
# How an editor saves: into the file itself, or as a new file with the name of the old one.
SAVES = {'in place': 'open(path, "wb").write(text)',
         'as a new file': 'open(path + "~", "wb").write(text); os.replace(path + "~", path)'}


def saves(tmp_path, rel, how='in place', text=EDIT):
    """Code for read_only_run(): a statement in which another process saves a file of the package."""
    path = str(tmp_path / 'ws' / 'demo' / rel)
    code = f'import os; path, text = {path!r}, {text!r}; {SAVES[how]}'
    return f'subprocess.run([sys.executable, "-c", {code!r}], check=True)'


def saves_after(function, when, *statements):
    """Code for read_only_run(): the statements run once, when a call of the function has ended and `when` holds.

    The function itself and its result stay as they are.
    """
    return ('import subprocess\n'
            f'real, calls = {function}, []\n'
            'def then_save(*args):\n'
            '    result = real(*args)\n'
            f'    if not calls and {when}:\n'
            '        calls.append(1)\n'
            + ''.join(f'        {statement}\n' for statement in statements)
            + '    return result\n'
            f'{function} = then_save\n')


def ended(run):
    out, err = run.communicate(timeout=60)
    assert 'Traceback' not in err, err
    return run.returncode, out + err


def backups(tmp_path):
    return [*(tmp_path / 'tmp').glob('create_package-backup-*'), *(tmp_path / 'ws').rglob(generator._BACKUP)]


COMPARED = 'result and os.path.basename(args[0]) == "setup.py"'


@posix_only
@pytest.mark.parametrize('value, how', [(0o555, 'in place'), (0o755, 'in place'), (0o755, 'as a new file')])
def test_what_is_saved_between_the_last_check_and_the_write_is_kept(tmp_path, value, how):
    ws = tmp_path / 'ws'
    generate(ws, 'python', 'Alice')
    old = contents(ws / 'demo')
    with mode(ws / 'demo', value):
        code, text = ended(read_only_run(tmp_path, saves_after('g._same_content', COMPARED,
                                                               saves(tmp_path, 'setup.py', how))))
    assert code == 1 and 'changed during this run' in text
    assert contents(ws / 'demo') == {**old, 'setup.py': EDIT}
    assert 'left as it is: setup.py. Every other file is as it was before.' in text
    assert backups(tmp_path) == []
    assert cli(ws, *FORCE).returncode == 0  # nothing is in the way of the next run


@posix_only
@pytest.mark.parametrize('value, how', [(0o555, 'in place'), (0o755, 'in place'), (0o755, 'as a new file')])
@pytest.mark.parametrize('function, when', [
    ('g._plan_update', 'True'), ('g._open_backup', 'True'),
    ('g._copy_file', 'os.path.basename(args[0]) == "demo_node.py"')])  # the copy of setup.py comes later
def test_what_is_saved_before_the_file_is_copied_is_kept(tmp_path, function, when, value, how):
    ws = tmp_path / 'ws'
    generate(ws, 'python', 'Alice')
    old = contents(ws / 'demo')
    with mode(ws / 'demo', value):
        code, text = ended(read_only_run(tmp_path, saves_after(function, when, saves(tmp_path, 'setup.py', how))))
    assert code == 1 and 'changed during this run' in text
    assert contents(ws / 'demo') == {**old, 'setup.py': EDIT}
    assert 'left as it is: setup.py. Every other file is as it was before.' in text
    assert backups(tmp_path) == []


@posix_only
@pytest.mark.parametrize('function', ['g._plan_update', 'g._open_backup', 'g._copy_file'])
def test_a_new_file_that_another_program_makes_first_is_kept_and_named(tmp_path, function):
    ws = tmp_path / 'ws'
    generate(ws, 'python', 'Alice')
    (ws / 'demo' / 'setup.py').unlink()
    old = contents(ws / 'demo')
    code, text = ended(read_only_run(tmp_path, saves_after(function, 'True', saves(tmp_path, 'setup.py'))))
    assert code == 1 and contents(ws / 'demo') == {**old, 'setup.py': EDIT} and backups(tmp_path) == []
    assert 'left as it is: setup.py. Every other file is as it was before.' in text


@pytest.mark.parametrize('error', [OSError(errno.ENOSPC, 'No space left on device'), KeyboardInterrupt()])
@pytest.mark.parametrize('name', ['package.xml', 'setup.py'])
def test_an_incomplete_copy_is_not_taken_for_an_edit(tmp_path, monkeypatch, error, name):
    generate(tmp_path, 'python', 'Alice')
    before, copy = tree(tmp_path), generator._copy_file

    def half(source, target):
        if source.name != name:
            return copy(source, target)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(source.read_bytes()[:20])
        raise error

    monkeypatch.setattr(generator, '_copy_file', half)
    with pytest.raises(type(error)) as caught:
        generate(tmp_path, 'python', 'Bob')
    assert 'another program' not in str(caught.value)
    assert 'Every file is as it was before.' in str(caught.value)
    assert tree(tmp_path) == before


@posix_only
def test_a_link_that_another_program_puts_in_the_place_of_a_file_is_kept(tmp_path):
    ws = tmp_path / 'ws'
    generate(ws, 'python', 'Alice')
    (ws / 'demo' / 'other.py').write_bytes(EDIT)
    path = str(ws / 'demo' / 'setup.py')
    child = f'import os; os.unlink({path!r}); os.symlink("other.py", {path!r})'
    code, text = ended(read_only_run(tmp_path, saves_after(
        'g._same_content', COMPARED, f'subprocess.run([sys.executable, "-c", {child!r}], check=True)')))
    assert code == 1 and 'left as it is: setup.py. Every other file is as it was before.' in text
    assert os.readlink(path) == 'other.py' and Path(path).read_bytes() == EDIT and backups(tmp_path) == []


@posix_only
@pytest.mark.parametrize('function, when', [
    ('os.rename', 'os.path.basename(args[1]) == "setup.py"'),  # directly after the old file was taken away
    ('g._replace_file', 'args[2] == "setup.py"'), ('g._replace_file', 'args[2] == "test/test_pep257.py"')])
def test_what_a_program_writes_into_the_old_file_that_it_had_open_is_kept(tmp_path, function, when):
    ws = tmp_path / 'ws'
    generate(ws, 'python', 'Alice')
    old = contents(ws / 'demo')
    opened = f'handle = open({str(ws / "demo" / "setup.py")!r}, "r+b")\n'
    child = ('subprocess.run([sys.executable, "-c", "import os, sys; os.ftruncate(int(sys.argv[1]), 0); '
             f'os.pwrite(int(sys.argv[1]), {EDIT!r}, 0)", str(handle.fileno())], pass_fds=[handle.fileno()], '
             'check=True)'.replace('\\', '\\\\'))
    code, text = ended(read_only_run(tmp_path, opened + saves_after(function, when, child)))
    assert code == 1 and 'changed during this run' in text
    assert contents(ws / 'demo') == {**old, 'setup.py': EDIT}
    assert 'left as it is: setup.py. Every other file is as it was before.' in text and backups(tmp_path) == []


@posix_only
def test_a_file_that_appears_while_the_old_one_is_away_is_not_replaced(tmp_path):
    """Both are kept: the new one in its place, the old one in the backup that the message names."""
    ws = tmp_path / 'ws'
    generate(ws, 'python', 'Alice')
    old = contents(ws / 'demo')
    code, text = ended(read_only_run(tmp_path, saves_after(
        'os.rename', 'os.path.basename(args[1]) == "setup.py"', saves(tmp_path, 'setup.py'))))
    backup, = backups(tmp_path)
    assert code == 1 and f"'{backup / 'before'}'" in text and 'Every file is as it was' not in text
    assert 'put back: setup.py. ' in text and 'Compare' in text
    assert (backup / 'before' / 'setup.py').read_bytes() == old['setup.py']
    shutil.rmtree(backup)
    assert contents(ws / 'demo') == {**old, 'setup.py': EDIT}


@posix_only
@pytest.mark.parametrize('value', [0o555, 0o755])
def test_what_is_saved_over_a_new_content_is_kept_when_the_run_fails(tmp_path, value):
    ws = tmp_path / 'ws'
    generate(ws, 'python', 'Alice')
    old = contents(ws / 'demo')
    with mode(ws / 'demo', value):
        code, text = ended(read_only_run(tmp_path, saves_after(
            'g._replace_file', 'args[2] == "setup.py"', saves(tmp_path, 'setup.py'), 'raise OSError(5, "stopped")')))
    backup, = backups(tmp_path)
    assert code == 1 and f"'{backup / 'before'}'" in text and 'Every file is as it was' not in text
    assert 'put back: setup.py. ' in text and 'Compare' in text
    assert (f"'{backup / 'held'}'" in text) == (backup / 'held').is_dir() == (value == 0o755)
    assert (backup / 'before' / 'setup.py').read_bytes() == old['setup.py']
    shutil.rmtree(backup)
    assert contents(ws / 'demo') == {**old, 'setup.py': EDIT}


@posix_only
@pytest.mark.parametrize('how, text', [('in place', EDIT), ('as a new file', EDIT), ('as a new file', None),
                                       (None, None)])
@pytest.mark.parametrize('closed', [None, '.'])
def test_a_new_file_is_removed_only_while_it_is_the_one_of_this_run(tmp_path, how, text, closed):
    """Text None: the same bytes in another file, which may belong to someone else."""
    ws = tmp_path / 'ws'
    rel = 'launch/bringup.launch.py' if closed else 'setup.py'  # the package itself can be read-only
    generate(ws, 'python', 'Alice')
    (ws / 'demo' / rel).unlink()
    old, new = contents(ws / 'demo'), expected(tmp_path, 'python', 'Bob')
    edits = [saves(tmp_path, 'package.xml')] + ([saves(tmp_path, rel, how, text or new[rel])] if how else [])
    target = ws / 'demo' / rel  # _write() also renders the text, before the file exists
    with mode(ws / 'demo', 0o555 if closed else 0o755):
        code, said = ended(read_only_run(tmp_path, saves_after(
            'g._write', f'str(args[0]) == {str(target)!r} and os.path.exists(args[0])', *edits)))
    assert code == 1 and 'changed during this run' in said and backups(tmp_path) == []
    kept = {rel: text or new[rel]} if how else {}
    assert contents(ws / 'demo') == {**old, 'package.xml': EDIT, **kept}
    names = ', '.join(sorted(['package.xml', *kept]))
    assert f'left as it is: {names}. Every other file is as it was before.' in said


# --- a new package -----------------------------------------------------------------

@pytest.mark.parametrize('error', FAULTS)
def test_a_new_package_is_complete_or_absent(tmp_path, capsys, error):
    (tmp_path / 'other').write_text('mine', encoding='utf-8')
    pkg, seen = tmp_path / 'a' / 'b' / 'demo', 0
    new = {rel: data for rel, data in small_contents('Bob').items() if rel != 'src/mine.txt'}
    for at, failure in positions(tmp_path, lambda: generator._write_new_package(small(pkg, 'Bob'), pkg), error):
        seen += 1
        left = sorted(tmp_path.rglob('.create_package-*'))
        message = str(failure) if failure else capsys.readouterr().err
        if left:
            assert str(left[0]) in message, at
        if failure is None:
            assert contents(pkg) == new, at
        else:
            assert not pkg.exists() and 'No package was written' in message, (at, message)
        if failure is None or left:
            shutil.rmtree(tmp_path / 'a')
        assert contents(tmp_path) == {'other': b'mine'}, (at, message)
    assert seen > 15
    assert contents(pkg) == new


def test_a_package_made_by_someone_else_in_the_meantime_is_kept(tmp_path, monkeypatch):
    materialize = generator._materialize

    def slow(sink, pkg):
        materialize(sink, pkg)
        (tmp_path / 'demo').mkdir()
        (tmp_path / 'demo' / 'mine.txt').write_text('mine', encoding='utf-8')
    monkeypatch.setattr(generator, '_materialize', slow)
    with pytest.raises(OSError, match='No package was written'):
        generate(tmp_path)
    assert contents(tmp_path) == {'demo': 'dir', 'demo/mine.txt': b'mine'}


@posix_only
def test_a_new_package_has_the_usual_modes(tmp_path):
    """Not those of the private directory in which it was completed."""
    old = os.umask(0o022)
    try:
        generate(tmp_path)
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / 'demo').stat().st_mode) == 0o755
    assert {entry[1] & 0o777 for entry in tree(tmp_path / 'demo').values()} == {0o755, 0o644}


# --- the destination ---------------------------------------------------------------

@pytest.mark.parametrize('extra', [(), ('--force',)])
def test_an_empty_destination_is_refused_and_a_dot_is_not(tmp_path, extra):
    result = cli('', *extra, cwd=tmp_path)
    assert result.returncode == 2 and '--dest must not be empty' in result.stderr
    assert os.listdir(tmp_path) == []
    assert cli('.', *extra, cwd=tmp_path).returncode == 0
    assert os.listdir(tmp_path) == ['demo']


@pytest.mark.parametrize('dest', ['file', 'file/below'])
def test_a_destination_that_is_a_file_is_one_error_line(tmp_path, dest):
    (tmp_path / 'file').write_text('mine', encoding='utf-8')
    result = cli(tmp_path / dest)
    assert result.returncode == 1 and len(result.stderr.splitlines()) == 1, result.stderr
    assert result.stderr.startswith('Error: ') and str(tmp_path / 'file') in result.stderr
    assert contents(tmp_path) == {'file': b'mine'}


@posix_only
@pytest.mark.parametrize('value', [0o555, 0o000])
def test_a_closed_destination_is_one_error_line(tmp_path, value):
    dest = tmp_path / 'closed'
    dest.mkdir()
    with mode(dest, value):
        result = cli(dest, prefix=unprivileged())
    assert result.returncode == 1 and len(result.stderr.splitlines()) == 1, result.stderr
    assert result.stderr.startswith('Error: ') and os.strerror(errno.EACCES) in result.stderr
    assert os.listdir(dest) == []


@pytest.mark.parametrize('directory', ['with space', '작업 공간', "it's $HOME & (more) #1;%s", '-dash'])
def test_unusual_paths_generate_force_and_restore(tmp_path, directory):
    dest = tmp_path / directory
    created = cli(dest, '--type', 'python', '--maintainer-name', 'Alice')
    assert created.returncode == 0, created.stderr
    before = tree(dest / 'demo')
    with Fault(tmp_path, errno.EIO, at=40):
        with pytest.raises(OSError, match='as it was before'):
            generate(dest, 'python', 'Bob')
    assert tree(dest / 'demo') == before
    forced = cli(dest, *FORCE)
    assert forced.returncode == 0, forced.stderr
    assert contents(dest / 'demo') == expected(tmp_path, 'python', 'Bob')
    assert os.listdir(dest) == ['demo']


@posix_only
@pytest.mark.parametrize('option', ['--maintainer-name', '--maintainer-email'])
def test_undecodable_metadata_is_refused_before_writing(tmp_path, option):
    result = cli(tmp_path / 'ws', option, b'dev@\xff.org')
    assert result.returncode != 0 and 'Traceback' not in result.stderr
    assert not (tmp_path / 'ws').exists()


# --- links out of the package --------------------------------------------------------

def test_a_junction_counts_as_a_link(tmp_path, monkeypatch):
    """The directory entry of a Windows junction: no symlink, but a reparse point of the mount kind."""
    generate(tmp_path, 'python', 'Alice')
    before = tree(tmp_path)
    lstat, tag = os.lstat, 0xA0000003

    class Junction:
        st_mode, st_reparse_tag = stat.S_IFDIR | 0o777, tag

    monkeypatch.setattr(stat, 'IO_REPARSE_TAG_MOUNT_POINT', tag, raising=False)
    monkeypatch.setattr(os, 'lstat', lambda path, **kw: Junction() if Path(path).name == 'launch'
                        else lstat(path, **kw))
    with pytest.raises(ValueError, match='symlink or junction'):
        generator._package_path('demo', tmp_path)
    monkeypatch.undo()
    assert generator._package_path('demo', tmp_path) == tmp_path / 'demo'
    assert tree(tmp_path) == before


@pytest.mark.skipif(os.name != 'nt', reason='junctions exist only on Windows')
@pytest.mark.parametrize('place', ['.', 'launch'])
def test_force_never_writes_through_a_real_junction(tmp_path, place):
    import _winapi
    generate(tmp_path / 'ws', 'python', 'Alice')
    pkg = tmp_path / 'ws' / 'demo'
    outside = tmp_path / 'outside'
    shutil.move(pkg / place, outside)
    _winapi.CreateJunction(str(outside), str(pkg / place))
    before = contents(outside)
    result = cli(tmp_path / 'ws', *FORCE)
    assert result.returncode != 0 and 'junction' in result.stderr
    assert contents(outside) == before


# --- structure -----------------------------------------------------------------------

def test_only_the_write_helpers_touch_the_disk_and_each_deletes_only_its_own_files():
    """Which functions of the generator may create, open for writing, rename or delete."""
    module = ast.parse(SCRIPT.read_text(encoding='utf-8'))
    owners = {}
    for function in ast.walk(module):
        if isinstance(function, ast.FunctionDef):
            for node in ast.walk(function):
                if isinstance(node, ast.Attribute):
                    base = node.value.id if isinstance(node.value, ast.Name) else ''
                    name = f'os.{node.attr}' if base == 'os' else node.attr
                    owners.setdefault(name, set()).add(function.name)
    assert owners['open'] == {'_write', '_copy_file'}  # both only with mode 'xb', a new file
    assert owners['os.open'] == {'_overwrite', '_lock'}  # the second one reads a directory
    assert owners['mkdir'] == {'_mkdir', '_make_directory', '_copy_file', '_replace_file', '_open_backup',
                               '_write_new_package'}
    # A directory with files of the run itself, and the new paths of a failed run.
    assert owners['rmtree'] == {'_remove_tree'}
    assert owners['unlink'] == owners['rmdir'] == {'_remove_made'}
    assert owners['os.rename'] == {'_write_new_package', '_replace_file', '_place'}
    assert owners['os.link'] == {'_place'}
    assert owners['os.replace'] == {'_restore_file'}  # the only one that can replace a file
    for other in ('write_text', 'write_bytes', 'os.remove', 'os.unlink', 'os.rmdir', 'move', 'touch'):
        assert other not in owners


@pytest.mark.no_cover
def test_a_rewrite_takes_no_noticeable_time(tmp_path):
    generate(tmp_path, 'python', 'Alice')
    started = time.process_time()
    for who in ('Bob', 'Alice', 'Bob'):
        generate(tmp_path, 'python', who)
    assert time.process_time() - started < 2.0
