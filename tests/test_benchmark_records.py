"""What benchmark_capture.py records and refuses, also when it is interrupted or runs twice at once.

Synthetic experiment fixtures only; nothing here is a model benchmark capture.
"""

from contextlib import nullcontext
import hashlib
import itertools
import json
import os
from pathlib import Path
import random
import re
import shutil
import signal
import subprocess
import sys
import unicodedata

import pytest

from scripts import benchmark_capture as bench
from scripts import verify_eval_capture as capture

ROOT = Path(__file__).resolve().parents[1]
RUNBOOK = ROOT / 'docs' / 'BENCHMARK_RUNBOOK.md'
HARNESS_SHA = 'b' * 40
# Runs the command line in a process of its own. HOOK is code that prepares it.
DRIVER = '''
import os, sys, time
sys.path.insert(0, sys.argv[1])
from scripts import benchmark_capture as bench
bench.git_head = lambda repo: %r
bench.git_is_dirty = lambda repo: False
HOOK
code = bench.main(sys.argv[2:])
sys.stdout.flush()
sys.exit(code)
''' % HARNESS_SHA


@pytest.fixture(autouse=True)
def fake_git(monkeypatch):
    monkeypatch.setattr(bench, 'git_head', lambda repo: HARNESS_SHA)
    monkeypatch.setattr(bench, 'git_is_dirty', lambda repo: False)


def start(argv, hook='', prefix=()):
    command = [*prefix, sys.executable, '-B', '-c', DRIVER.replace('HOOK', hook), str(ROOT), *map(str, argv)]
    return subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def finish(process):
    out, err = process.communicate(timeout=60)
    assert 'Traceback' not in err, err
    return process.returncode, out, err


def write_suite(directory, ids=('demo',), trials=1, **fields):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / 'p.md').write_text('hello', encoding='utf-8')
    suite = {'schema_version': 1, 'trials': trials, 'cases': [
        {'id': case_id, 'prompt': 'p.md', 'criteria': ['Name the cause.'], 'critical_criteria': []}
        for case_id in ids], **fields}
    path = directory / 'suite.json'
    path.write_text(json.dumps(suite), encoding='utf-8')
    return path


def init_argv(exp, suite, **options):
    values = {'--client': 'synthetic', '--client-version': '1', '--model': 'none', '--seed': '1',
              '--workspace-revision': 'neutral', '--tool-permissions': 'default', **options}
    return ['init', str(exp), '--suite', str(suite), *(part for pair in values.items() for part in pair)]


def new_experiment(tmp_path, capsys, **suite):
    exp = tmp_path / 'exp'
    path = write_suite(tmp_path / 'suite', **suite)
    assert bench.main(init_argv(exp, path)) == 0, capsys.readouterr().err
    capsys.readouterr()
    return exp, path


@pytest.fixture
def experiment(tmp_path, capsys):
    return new_experiment(tmp_path, capsys, trials=2)


def manifest(exp):
    return json.loads((exp / 'capture.json').read_text(encoding='utf-8'))


def change_manifest(exp, change):
    data = manifest(exp)
    change(data)
    (exp / 'capture.json').write_text(json.dumps(data), encoding='utf-8')


def slots(exp):
    order = json.loads((exp / 'order.json').read_text(encoding='utf-8'))['sequence']
    return [(entry['case_id'], entry['trial'], entry['condition']) for entry in order]


def add_argv(exp, slot, extra=(), trace='tool log', output='answer'):
    """The command for a slot; its input files are beside the experiment."""
    sources = exp.parent / 'sources'
    sources.mkdir(exist_ok=True)
    stem = 's%d-%d-%s' % (len(list(sources.iterdir())), slot[1], slot[2])
    (sources / (stem + '.trace')).write_text(trace, encoding='utf-8')
    argv = ['add-run', str(exp), '--case', slot[0], '--trial', str(slot[1]), '--condition', slot[2],
            '--trace', str(sources / (stem + '.trace'))]
    if output is not None:
        (sources / (stem + '.answer')).write_text(output, encoding='utf-8')
        argv += ['--output', str(sources / (stem + '.answer'))]
    return argv + list(extra)


def add_all(exp, capsys):
    for slot in slots(exp)[len(manifest(exp)['runs']):]:
        assert bench.main(add_argv(exp, slot)) == 0, capsys.readouterr().err
    capsys.readouterr()


def files(exp):
    """Every file of the experiment with its bytes, without the lock file, which means nothing."""
    return {path.relative_to(exp).as_posix(): path.read_bytes()
            for path in exp.rglob('*') if path.is_file() and path.name != 'capture.lock'}


def verify(exp, suite):
    return capture.validate(exp / 'capture.json', suite)


def refused(argv, capsys, code=2):
    """Run a command that has to fail with one message, and return the message."""
    capsys.readouterr()
    assert bench.main(argv) == code
    err = capsys.readouterr().err
    assert err.startswith('error: ') and err.count('\n') == 1, err
    return err


def case(**fields):
    return {'id': 'demo', 'prompt': 'p.md', 'criteria': ['c'], 'critical_criteria': [], **fields}


SUITES = {
    'zero trials': {'trials': 0}, 'too many trials': {'trials': 101}, 'boolean trials': {'trials': True},
    'boolean schema': {'schema_version': True}, 'float schema': {'schema_version': 1.0},
    'no cases': {'cases': []}, 'cases is null': {'cases': None}, 'case is not an object': {'cases': ['demo']},
    'too many cases': {'cases': [case(id='c%d' % n) for n in range(101)]},
    'same id twice': {'cases': [case(), case()]},
    'blank id': {'cases': [case(id='  ')]}, 'list id': {'cases': [case(id=['a'])]},
    'criteria is empty': {'cases': [case(criteria=[])]}, 'blank criterion': {'cases': [case(criteria=[' '])]},
    'criteria is a string': {'cases': [case(criteria='abc')]}, 'number criterion': {'cases': [case(criteria=[1])]},
    'criteria is null': {'cases': [case(criteria=None)]},
    'no criteria': {'cases': [{'id': 'demo', 'prompt': 'p.md', 'critical_criteria': []}]},
    'no prompt file': {'cases': [case(prompt='missing.md')]}, 'prompt outside': {'cases': [case(prompt='../p.md')]},
    'no prompt': {'cases': [{'id': 'demo', 'criteria': ['c'], 'critical_criteria': []}]},
    'largest': {'trials': 100, 'cases': [case(id='c%d' % n) for n in range(100)]},
    'usual': {}, 'spaces': {'cases': [case(id='launch review')]}, 'korean': {'cases': [case(id='점검')]},
}


class TestInitRefuses:
    @pytest.mark.parametrize('name', SUITES)
    def test_init_accepts_exactly_the_suites_that_the_verifier_accepts(self, tmp_path, capsys, name):
        suite = write_suite(tmp_path / 'suite', **SUITES[name])
        hand_made = {'schema_version': 2, 'skill_revision': 'a' * 40, 'suite_sha256': capture.digest(suite),
                     'client': 'c', 'client_version': '1', 'model': 'm', 'generation_parameters': {},
                     'environment': dict.fromkeys(('os', 'ros_distro', 'rmw', 'workspace_revision',
                                                   'tool_permissions'), 'x'), 'runs': []}
        (tmp_path / 'capture.json').write_text(json.dumps(hand_made), encoding='utf-8')
        # Without runs, that is all that is wrong with a suite that the verifier accepts.
        accepted = capture.validate(tmp_path / 'capture.json', suite)['errors'] == [
            'No captured runs or too many runs']
        assert accepted is (name in ('largest', 'usual', 'spaces', 'korean'))
        exp = tmp_path / 'exp'
        if accepted:
            assert bench.main(init_argv(exp, suite)) == 0
        else:
            refused(init_argv(exp, suite), capsys)
        assert exp.exists() is accepted

    @pytest.mark.parametrize('labels', [None, [['C1']], [{}], ['C1', 'C1'], ['C2']])
    def test_critical_criteria_of_a_wrong_shape_are_refused_with_a_message(self, tmp_path, capsys, labels):
        suite = write_suite(tmp_path / 'suite', cases=[case(critical_criteria=labels)])
        assert 'critical_criteria' in refused(init_argv(tmp_path / 'exp', suite), capsys)
        assert not (tmp_path / 'exp').exists()

    @pytest.mark.parametrize('case_id', ['a/b', '../x', '../../x', 'sub/../../x', '/abs', 'a\\b', 'a:b', 'C:x',
                                         'a\0b', 'a\nb', 'a\tb', 'a\x7fb', 'x' * 239, '가' * 80, 'a\ud800'])
    def test_an_id_that_cannot_name_a_file_is_refused_before_anything_is_written(self, tmp_path, capsys, case_id):
        suite = write_suite(tmp_path / 'suite', ids=[case_id])
        before = sorted(path.name for path in tmp_path.rglob('*'))
        assert 'case' in refused(init_argv(tmp_path / 'exp', suite), capsys).lower()
        assert sorted(path.name for path in tmp_path.rglob('*')) == before

    def test_a_criterion_that_no_sheet_could_show_is_refused(self, tmp_path, capsys):
        suite = write_suite(tmp_path / 'suite', cases=[case(criteria=['bad \ud800 text'])])
        assert 'not valid Unicode' in refused(init_argv(tmp_path / 'exp', suite), capsys)

    @pytest.mark.parametrize('ids', [('Demo', 'demo'), ('점검', unicodedata.normalize('NFD', '점검'))])
    def test_ids_that_some_file_systems_take_for_one_name_are_refused(self, tmp_path, capsys, ids):
        suite = write_suite(tmp_path / 'suite', ids=ids)
        assert 'differ only in letter case' in refused(init_argv(tmp_path / 'exp', suite), capsys)
        assert not (tmp_path / 'exp').exists()

    @pytest.mark.parametrize('case_id', ['.', '..', '...', 'a.b-c_d', 'launch review', '점검', ' x', 'x' * 238])
    def test_other_ids_can_be_recorded_verified_and_graded(self, tmp_path, capsys, case_id):
        exp, suite = new_experiment(tmp_path, capsys, ids=[case_id])
        add_all(exp, capsys)
        assert verify(exp, suite)['status'] == 'integrity_valid'
        assert {path.parent for path in exp.rglob('*.trace.txt')} == {exp / 'runs'}
        assert bench.main(['grade-sheet', str(exp), '--out', str(tmp_path / 'g')]) == 0
        assert (tmp_path / 'g' / ('sheet-' + case_id + '.md')).is_file()

    def test_the_length_limit_counts_the_largest_trial(self, tmp_path, capsys):
        suite = write_suite(tmp_path / 'long', ids=['x' * 237], trials=100)
        assert 'too long' in refused(init_argv(tmp_path / 'other', suite), capsys)
        exp, _ = new_experiment(tmp_path, capsys, ids=['x' * 236], trials=100)
        last = ('x' * 236, 100, 'off')
        extra = [] if slots(exp)[0] == last else ['--out-of-order', 'length test']
        assert bench.main(add_argv(exp, last, extra)) == 0

    @pytest.mark.parametrize('case_id,problem', [
        ('a?b', True), ('a"b', True), ('a|b', True), ('con.x', True), ('NUL.a', True), ('com1 .a', True),
        ('con', False), ('console.x', False), ('a.con', False), ('점' * 200, False), ('점' * 239, True)])
    def test_windows_has_more_names_that_no_file_can_have(self, case_id, problem):
        assert (bench.file_name_problem(case_id, 1, windows=True) is not None) is problem

    @pytest.mark.parametrize('option', ['--client', '--client-version', '--model', '--workspace-revision',
                                        '--tool-permissions', '--os', '--ros-distro', '--rmw', '--suite',
                                        '--skill-revision', '--skill-checkout'])
    @pytest.mark.parametrize('value', ['', ' \t'])
    def test_an_empty_option_is_refused_and_not_taken_as_left_out(self, tmp_path, capsys, option, value):
        suite = write_suite(tmp_path / 'suite')
        argv = init_argv(tmp_path / 'exp', suite) + [option, value]
        assert option + ' must not be empty' in refused(argv, capsys)
        assert not (tmp_path / 'exp').exists()

    def test_an_empty_revision_does_not_skip_the_comparison_with_the_checkout(self, tmp_path, capsys):
        suite = write_suite(tmp_path / 'suite')
        argv = init_argv(tmp_path / 'exp', suite) + ['--skill-checkout', str(tmp_path), '--skill-revision', '']
        assert '--skill-revision must not be empty' in refused(argv, capsys)

    def test_an_empty_directory_name_does_not_mean_the_current_directory(self, tmp_path, capsys, monkeypatch):
        suite = write_suite(tmp_path / 'suite')
        (tmp_path / 'cwd').mkdir()
        monkeypatch.chdir(tmp_path / 'cwd')
        assert 'exp_dir must not be empty' in refused(init_argv('', suite), capsys)
        assert list((tmp_path / 'cwd').iterdir()) == []
        assert bench.main(init_argv('.', suite)) == 0


class TestInitFails:
    @pytest.mark.parametrize('name', ['order.json', 'README.md', 'capture.json'])
    @pytest.mark.parametrize('given', ['absent', 'empty directory'])
    def test_a_failed_write_leaves_the_directory_as_it_was(self, tmp_path, capsys, monkeypatch, name, given):
        suite = write_suite(tmp_path / 'suite')
        exp = tmp_path / 'parent' / 'exp'
        if given != 'absent':
            exp.mkdir(parents=True)
        replace, write_text = os.replace, Path.write_text

        def full(path):
            if Path(path).name == name:
                raise OSError(28, 'No space left on device')

        with monkeypatch.context() as patch:
            patch.setattr(bench.os, 'replace', lambda a, b: (full(b), replace(a, b)))
            patch.setattr(Path, 'write_text',
                          lambda self, *a, **k: (write_text(self, 'part', encoding='utf-8'), full(self),
                                                 write_text(self, *a, **k)))
            assert 'No space left' in refused(init_argv(exp, suite), capsys, code=1)
        assert exp.exists() is (given != 'absent')
        assert given == 'absent' or list(exp.iterdir()) == []
        assert bench.main(init_argv(exp, suite)) == 0
        assert bench.main(['status', str(exp)]) == 0

    def test_a_killed_init_is_never_taken_for_an_experiment(self, tmp_path, capsys):
        suite = write_suite(tmp_path / 'suite')
        exp = tmp_path / 'exp'
        hook = '''
write = bench.save_json
bench.save_json = lambda path, data: os._exit(9) if path.name == 'capture.json' else write(path, data)
'''
        assert start(init_argv(exp, suite), hook).wait(60) == 9
        assert sorted(path.name for path in exp.iterdir()) == ['README.md', 'order.json', 'runs']
        assert 'run init first' in refused(['status', str(exp)], capsys)
        assert 'run init first' in refused(add_argv(exp, ('demo', 1, 'on')), capsys)
        message = refused(init_argv(exp, suite), capsys)
        assert 'README.md, order.json, runs' in message and 'interrupted init' in message
        assert not (exp / 'capture.lock').exists()

    def test_a_directory_with_a_file_of_the_user_is_refused_and_not_changed(self, tmp_path, capsys):
        suite = write_suite(tmp_path / 'suite')
        exp = tmp_path / 'exp'
        exp.mkdir()
        (exp / 'notes.txt').write_text('mine', encoding='utf-8')
        message = refused(init_argv(exp, suite), capsys)
        assert 'notes.txt' in message and 'remove' not in message
        assert files(exp) == {'notes.txt': b'mine'}

    def test_of_two_inits_at_once_one_makes_the_experiment(self, tmp_path):
        suite = write_suite(tmp_path / 'suite')
        exp = tmp_path / 'exp'
        hook = '''
mkdir = bench.Path.mkdir
bench.Path.mkdir = lambda self, *a, **k: (time.sleep(0.5) if self.name == 'runs' else None, mkdir(self, *a, **k))
'''
        results = [finish(process) for process in [
            start(init_argv(exp, suite, **{'--model': 'm%d' % n}), hook) for n in range(2)]]
        assert sorted(code for code, _, _ in results) == [0, 2], results
        assert len(manifest(exp)['prompts']) == 1 and bench.load_experiment(exp)[0]['runs'] == []


# Every process has read the manifest before the first one goes on to write.
SLOW_READ = '''
load = bench.load_order
bench.load_order = lambda *a: (time.sleep(0.6), load(*a))[1]
'''


class TestTwoAddRunsAtOnce:
    def test_each_run_that_was_reported_as_recorded_is_in_the_manifest(self, experiment, capsys):
        exp, suite = experiment
        first, second = slots(exp)[:2]
        results = [finish(process) for process in [
            start(add_argv(exp, first), SLOW_READ),
            start(add_argv(exp, second, ['--out-of-order', 'the other session was slow']), SLOW_READ)]]
        recorded = {bench.slot_key(run) for run in manifest(exp)['runs']}
        # The second one is refused when it gets the lock after the first: its slot is the next one then.
        assert {slot for slot, (code, _, _) in zip((first, second), results) if code == 0} == recorded, results
        assert len(files(exp)) == 3 + 2 * len(recorded) and recorded

    def test_one_of_two_records_the_same_slot(self, experiment, capsys):
        exp, suite = experiment
        slot = slots(exp)[0]
        processes = [start(add_argv(exp, slot, output='answer %d' % n, trace='log %d' % n), SLOW_READ)
                     for n in range(2)]
        results = [finish(process) for process in processes]
        assert sorted(code for code, _, _ in results) == [0, 2], results
        assert 'Slot already recorded' in ''.join(err for _, _, err in results)
        winner = [code for code, _, _ in results].index(0)
        assert files(exp)['runs/' + bench.artifact_names(*slot)[1]] == b'answer %d' % winner
        add_all(exp, capsys)
        assert verify(exp, suite)['status'] == 'integrity_valid'

    def test_several_calls_for_all_slots_lose_nothing(self, experiment, capsys):
        exp, suite = experiment
        waiting = slots(exp)
        for _ in range(len(waiting)):
            results = [finish(process) for process in [start(add_argv(exp, slot)) for slot in waiting]]
            done = {slot for slot, (code, _, _) in zip(waiting, results) if code == 0}
            waiting = [slot for slot in waiting if slot not in done]
            assert {bench.slot_key(run) for run in manifest(exp)['runs']} == set(slots(exp)) - set(waiting)
        assert waiting == []
        assert verify(exp, suite)['status'] == 'integrity_valid'

    def test_a_held_lock_ends_in_a_refusal_and_a_killed_holder_does_not_block(self, experiment, capsys, monkeypatch):
        exp, _ = experiment
        slot = slots(exp)[0]
        before = files(exp)
        holder = start(add_argv(exp, slot), '''
bench.load_manifest = lambda exp_dir: (print('locked', flush=True), time.sleep(120))
''')
        try:
            assert holder.stdout.readline() == 'locked\n'
            monkeypatch.setattr(bench, 'LOCK_WAIT_SECONDS', 0.3)
            assert 'Another add-run is using this experiment' in refused(add_argv(exp, slot), capsys)
            assert files(exp) == before
            # Reading needs no lock: capture.json is replaced in one step.
            assert bench.main(['status', str(exp)]) == 0
        finally:
            holder.kill()
            holder.wait(60)
            holder.stdout.close()
            holder.stderr.close()
        monkeypatch.setattr(bench, 'LOCK_WAIT_SECONDS', 10)
        assert bench.main(add_argv(exp, slot)) == 0

    def test_the_lock_file_stays_and_means_nothing_to_the_other_commands(self, experiment, tmp_path, capsys):
        exp, suite = experiment
        assert bench.main(add_argv(exp, ('demo', 9, 'on'))) == 2  # A refused call frees the lock too.
        add_all(exp, capsys)
        assert (exp / 'capture.lock').read_bytes() == b''
        assert verify(exp, suite)['status'] == 'integrity_valid'
        assert bench.status_report(exp)['unreferenced_files'] == []
        assert bench.main(['grade-sheet', str(exp), '--out', str(tmp_path / 'g')]) == 0
        assert bench.main(['score', str(exp), '--grades', str(tmp_path / 'g' / 'grades.json')]) == 0

    def test_a_file_system_without_locks_is_refused(self, experiment, capsys, monkeypatch):
        exp, _ = experiment

        def unsupported(fd):
            raise OSError(95, 'Operation not supported')

        monkeypatch.setattr(bench, 'try_lock', unsupported)
        before = files(exp)
        assert 'Cannot lock' in refused(add_argv(exp, slots(exp)[0]), capsys)
        assert files(exp) == before

    def test_a_directory_without_an_experiment_gets_no_lock_file(self, tmp_path, capsys):
        (tmp_path / 'empty').mkdir()
        refused(add_argv(tmp_path / 'empty', ('demo', 1, 'on')), capsys)
        assert list((tmp_path / 'empty').iterdir()) == []

    def test_the_windows_lock_waits_for_the_byte_that_another_process_holds(self, experiment):
        """Load the script as on Windows, with a stand-in for msvcrt that refuses twice."""
        exp, _ = experiment
        code = '''
import errno, importlib, sys, types
sys.path.insert(0, sys.argv[1])
from scripts import benchmark_capture as bench  # With the real platform, for the modules that it imports.
calls = []
def locking(fd, mode, count):
    calls.append((mode, count))
    if len(calls) < 3:
        raise OSError(errno.EACCES if len(calls) == 1 else errno.EDEADLK, 'held')
sys.modules['msvcrt'] = types.SimpleNamespace(locking=locking, LK_NBLCK=2)
sys.modules['fcntl'] = None
real, sys.platform = sys.platform, 'win32'
importlib.reload(bench)
sys.platform = real
with bench.experiment_lock(sys.argv[2]):
    print(calls)
'''
        result = subprocess.run([sys.executable, '-B', '-c', code, str(ROOT), str(exp)],
                                capture_output=True, text=True, timeout=60)
        assert result.stdout.strip() == '[(2, 1), (2, 1), (2, 1)]', result.stderr


class TestAddRunFails:
    @pytest.mark.skipif(sys.platform == 'win32', reason='file size limits are POSIX')
    @pytest.mark.parametrize('stage,sizes', [('trace', (5000, 10)), ('output', (10, 5000)), ('manifest', (10, 10))])
    def test_a_full_disk_leaves_everything_as_it_was_and_the_retry_works(self, experiment, capsys, stage, sizes):
        exp, suite = experiment
        first, second = slots(exp)[:2]
        assert bench.main(add_argv(exp, first)) == 0
        before = files(exp)
        limit = 1000 if stage == 'manifest' else 4000
        assert len(before['capture.json']) + 500 < 4000
        # A write over the limit of the process stores a part and then fails, as on a full disk.
        hook = 'import resource; resource.setrlimit(resource.RLIMIT_FSIZE, (%d, %d))' % (limit, limit)
        argv = add_argv(exp, second, trace='t' * sizes[0], output='o' * sizes[1])
        code, _, err = finish(start(argv, hook))
        assert code == 1 and 'File too large' in err
        assert files(exp) == before
        assert bench.main(argv) == 0
        add_all(exp, capsys)
        assert verify(exp, suite)['status'] == 'integrity_valid'

    @pytest.mark.parametrize('name', ['.trace.txt', '.output.md', 'capture.json'])
    @pytest.mark.parametrize('error', [PermissionError(13, 'denied'), KeyboardInterrupt()], ids=['error', 'interrupt'])
    @pytest.mark.parametrize('when', ['before', 'after'])
    def test_a_failed_or_interrupted_rename(self, experiment, capsys, monkeypatch, name, error, when):
        exp, _ = experiment
        first, second = slots(exp)[:2]
        assert bench.main(add_argv(exp, first)) == 0
        before = files(exp)
        replace, seen = os.replace, []

        def fail(source, destination):
            stop = str(destination).endswith(name) and not seen
            if stop and when == 'before':
                seen.append(destination)
                raise error
            replace(source, destination)
            if stop:
                seen.append(destination)
                raise error

        argv = add_argv(exp, second)
        with monkeypatch.context() as patch:
            patch.setattr(bench.os, 'replace', fail)
            if isinstance(error, KeyboardInterrupt):
                with pytest.raises(KeyboardInterrupt):
                    bench.main(argv)
            else:
                assert bench.main(argv) == 1
        assert seen
        if (name, when) == ('capture.json', 'after'):
            # The run was recorded, so its files stay.
            assert len(manifest(exp)['runs']) == 2 and len(files(exp)) == len(before) + 2
            assert 'Slot already recorded' in refused(argv, capsys)
        else:
            assert files(exp) == before
            assert bench.main(argv) == 0
        assert {name: data for name, data in files(exp).items() if name in before and name != 'capture.json'} == {
            name: data for name, data in before.items() if name != 'capture.json'}

    # How far an add-run gets before the process ends without any cleanup.
    KILL = '''
import shutil
import signal
replace, count = os.replace, []
def kill(source, destination):
    count.append(1)
    if len(count) == %d:
        %s
    replace(source, destination)
bench.os.replace = kill
'''

    def killed(self, exp, step, how='os._exit(9)', **artifacts):
        argv = add_argv(exp, slots(exp)[0], **artifacts)
        process = start(argv, self.KILL % (step, how))
        out, err = process.communicate(timeout=60)
        assert process.returncode != 0 and out == '', err
        assert manifest(exp)['runs'] == []
        return argv

    @pytest.mark.parametrize('how', ['os._exit(9)', 'os.kill(os.getpid(), signal.SIGTERM); time.sleep(60)'])
    def test_after_a_kill_before_the_first_rename_the_retry_works(self, experiment, capsys, how):
        exp, suite = experiment
        argv = self.killed(exp, 1, how)
        left = bench.status_report(exp)['unreferenced_files']
        assert len(left) == 2 and all(name.startswith('runs/.') and name.endswith('.tmp') for name in left)
        assert bench.main(argv) == 0
        assert bench.status_report(exp)['unreferenced_files'] == left
        add_all(exp, capsys)
        assert verify(exp, suite)['status'] == 'integrity_valid'

    def test_after_a_kill_between_the_renames_the_user_is_told_which_file_is_in_the_way(self, experiment, capsys):
        exp, _ = experiment
        argv = self.killed(exp, 2)
        trace = 'runs/' + bench.artifact_names(*slots(exp)[0])[0]
        before = files(exp)
        assert trace in bench.status_report(exp)['unreferenced_files']
        message = refused(argv, capsys)
        assert 'does not refer to' in message and Path(trace).name in message and 'move' in message
        assert files(exp) == before
        (exp / trace).rename(exp.parent / 'kept.txt')
        assert bench.main(argv) == 0

    def test_after_a_kill_before_the_manifest_the_same_files_are_used(self, experiment, capsys):
        exp, suite = experiment
        argv = self.killed(exp, 3)
        names = ['runs/' + name for name in bench.artifact_names(*slots(exp)[0])]
        report = bench.status_report(exp)
        assert report['recorded'] == 0 and set(names) < set(report['unreferenced_files'])
        assert any(name.startswith('capture.json.') for name in report['unreferenced_files'])
        assert bench.main(argv) == 0
        assert set(names).isdisjoint(bench.status_report(exp)['unreferenced_files'])
        add_all(exp, capsys)
        assert verify(exp, suite)['status'] == 'integrity_valid'

    def test_files_of_another_run_under_these_names_are_kept_and_refused(self, experiment, capsys):
        exp, _ = experiment
        self.killed(exp, 3, trace='first log', output='first answer')
        before = files(exp)
        slot = slots(exp)[0]
        for argv in (add_argv(exp, slot, trace='first log', output='other answer'),
                     add_argv(exp, slot, trace='other log', output='first answer'),
                     # The recorded run would say that there was no output, with one in runs/.
                     add_argv(exp, slot, ['--status', 'failed', '--error', 'crash'], trace='first log', output=None)):
            assert 'does not refer to' in refused(argv, capsys)
            assert files(exp) == before

    def test_a_failure_after_the_files_were_found_does_not_remove_them(self, experiment, capsys, monkeypatch):
        exp, _ = experiment
        argv = self.killed(exp, 3)
        before = files(exp)

        def full(path, data):
            raise OSError(28, 'No space left on device')

        with monkeypatch.context() as patch:
            patch.setattr(bench, 'save_json', full)
            refused(argv, capsys, code=1)
        assert files(exp) == before
        assert bench.main(argv) == 0

    def test_a_record_that_no_command_could_read_back_is_refused(self, experiment, capsys, monkeypatch):
        exp, _ = experiment
        before = files(exp)
        monkeypatch.setattr(bench.vec, 'MAX_FILE_BYTES', len(before['capture.json']) + 2000)
        argv = add_argv(exp, slots(exp)[0], ['--status', 'failed', '--error', 'e' * 3000], output=None)
        assert '20 MiB' in refused(argv, capsys)
        assert files(exp) == before

    @pytest.mark.parametrize('option', ['--session-id', '--error', '--trace', '--output', '--case', '--contaminated'])
    def test_an_empty_option_records_nothing(self, experiment, capsys, option):
        exp, _ = experiment
        before = files(exp)
        for value in ('', '  '):
            argv = add_argv(exp, slots(exp)[0], [option, value])
            assert option + ' must not be empty' in refused(argv, capsys)
        assert files(exp) == before
        assert not (exp / 'capture.lock').exists()

    @pytest.mark.parametrize('link', ['runs', 'artifact', 'lock'])
    def test_nothing_is_written_through_a_link_out_of_the_experiment(self, experiment, tmp_path, capsys, link):
        exp, _ = experiment
        outside = tmp_path / 'outside'
        outside.mkdir()
        if link == 'runs':
            (exp / 'runs').rmdir()
            (exp / 'runs').symlink_to(outside, target_is_directory=True)
        elif link == 'artifact':
            (exp / 'runs' / bench.artifact_names(*slots(exp)[0])[1]).symlink_to(outside / 'new.md')
        else:
            (exp / 'capture.lock').symlink_to(outside / 'new.lock')
        refused(add_argv(exp, slots(exp)[0]), capsys)
        assert list(outside.iterdir()) == []
        assert manifest(exp)['runs'] == []

    def test_a_destination_outside_runs_is_refused(self, experiment, tmp_path):
        exp, _ = experiment
        source = tmp_path / 'trace'
        source.write_text('log', encoding='utf-8')
        for name in ('../x', 'sub/x', '../../x', str(tmp_path / 'x')):
            with pytest.raises(bench.UsageError, match='outside runs'):
                bench.prepare_artifact(exp, source, exp / 'runs' / name, allow_empty=False)

    def test_a_missing_runs_directory_is_named(self, experiment, capsys):
        exp, _ = experiment
        (exp / 'runs').rmdir()
        assert 'runs/ must be a directory' in refused(add_argv(exp, slots(exp)[0]), capsys)


class TestTraceAndOutputAreTwoFiles:
    @staticmethod
    def give(argv, option, path):
        argv = list(argv)
        argv[argv.index(option) + 1] = str(path)
        return argv

    @pytest.mark.parametrize('status', ['completed', 'failed'])
    @pytest.mark.parametrize('form', ['path', 'dots', 'link', 'links', 'hard link'])
    def test_one_file_for_both_is_refused_and_the_slot_stays_free(self, experiment, tmp_path, capsys, form, status):
        exp, suite = experiment
        slot = slots(exp)[0]
        extra = [] if status == 'completed' else ['--status', 'failed', '--error', 'crash']
        argv = add_argv(exp, slot, extra)
        trace = Path(argv[argv.index('--trace') + 1])
        links = [tmp_path / 'one', tmp_path / 'two']
        if form == 'hard link':
            os.link(trace, links[0])
        elif form in ('link', 'links'):
            links[0].symlink_to(trace)
            links[1].symlink_to(links[0])
        wrong = self.give(argv, '--output', {'path': trace, 'dots': trace.parent / '..' / 'sources' / trace.name}.get(
            form, links[0]))
        if form == 'links':
            wrong = self.give(wrong, '--trace', links[1])
        before = files(exp)
        assert 'the same file' in refused(wrong, capsys)
        assert files(exp) == before and not list((exp / 'runs').iterdir())
        assert bench.main(argv) == 0
        assert capsys.readouterr().err == ''
        run = manifest(exp)['runs'][0]
        assert (exp / run['trace']['path']).read_text(encoding='utf-8') == 'tool log'
        assert (exp / run['output']['path']).read_text(encoding='utf-8') == 'answer'

    def test_without_inodes_the_resolved_paths_are_compared(self, experiment, tmp_path, capsys, monkeypatch):
        exp, _ = experiment
        argv = add_argv(exp, slots(exp)[0])
        monkeypatch.setattr(bench.vec, 'file_identity', str)
        trace, link = argv[argv.index('--trace') + 1], tmp_path / 'link'
        link.symlink_to(trace)
        for wrong in (self.give(argv, '--output', trace), self.give(argv, '--output', link),
                      self.give(self.give(argv, '--output', trace), '--trace', link)):
            assert 'the same file' in refused(wrong, capsys)
        assert bench.main(argv) == 0

    def test_equal_text_in_two_files_is_recorded_with_a_note(self, experiment, capsys):
        """The documented limit: a copy of a transcript cannot be told from an answer with the same text."""
        exp, suite = experiment
        first, second, third, fourth = slots(exp)
        assert bench.main(add_argv(exp, first, trace='log one', output='log one')) == 0
        assert 'equal to a recorded trace' in capsys.readouterr().err
        assert bench.main(add_argv(exp, second, trace='log two', output='log one')) == 0  # trace of the run before
        assert 'equal to a recorded trace' in capsys.readouterr().err
        for slot in (third, fourth):  # equal answers and empty answers are usual
            answer = '' if slot == third else 'answer'
            assert bench.main(add_argv(exp, slot, trace='log ' + slot[2], output=answer)) == 0
            assert capsys.readouterr().err == ''
        assert verify(exp, suite)['status'] == 'integrity_valid'

    def test_a_run_without_an_output_is_still_recorded(self, experiment, capsys):
        exp, _ = experiment
        assert bench.main(add_argv(exp, slots(exp)[0], ['--status', 'timed_out', '--error', 'late'], output=None)) == 0
        assert manifest(exp)['runs'][0]['output'] is None


class TestGradesBelongToTheirQuestions:
    """Two experiments with the same suite file, seed, session ids and answers."""

    def experiment(self, tmp_path, capsys, name, prompts=(b'question', b'other question'), output='answer',
                   failed=False, **options):
        suite = write_suite(tmp_path / name / 'suite', ids=('one', 'two'))
        data = json.loads(suite.read_text(encoding='utf-8'))
        for case, prompt in zip(data['cases'], prompts):
            case['prompt'] = case['id'] + '.md'
            suite.with_name(case['prompt']).write_bytes(prompt)
        suite.write_text(json.dumps(data), encoding='utf-8')
        exp = tmp_path / name / 'exp'
        assert bench.main(init_argv(exp, suite, **options)) == 0, capsys.readouterr().err
        for number, slot in enumerate(slots(exp)):
            extra = ['--session-id', 'session-%d' % number]
            if failed and number == 0:  # not graded, so that its own session id is in no digest
                extra = ['--session-id', name, '--status', 'failed', '--error', 'crash']
            assert bench.main(add_argv(exp, slot, extra, output=output)) == 0, capsys.readouterr().err
        grading = tmp_path / name / 'grading'
        assert bench.main(['grade-sheet', str(exp), '--out', str(grading)]) == 0, capsys.readouterr().err
        capsys.readouterr()
        return exp, grading

    @pytest.mark.parametrize('prompts', [
        (b'another question', b'other question'),
        (b'other question', b'question'),  # swapped
        (b'question\n', b'other question'),  # only the line end
    ], ids=['text', 'swapped', 'line-end'])
    @pytest.mark.parametrize('answers', [{}, {'output': ''}, {'failed': True}], ids=['answers', 'empty', 'failed'])
    def test_grades_for_another_question_are_refused(self, tmp_path, capsys, prompts, answers):
        _, theirs = self.experiment(tmp_path, capsys, 'a', **answers)
        exp, own = self.experiment(tmp_path, capsys, 'b', prompts, **answers)
        for name in ('sheet-one.md', 'sheet-two.md'):  # nothing on the sheets shows the difference
            assert (own / name).read_bytes() == (theirs / name).read_bytes()
        score = ['score', str(exp), '--grades', str(theirs / 'grades.json')]
        assert 'does not belong to this experiment' in refused(score, capsys)
        assert 'does not belong to this experiment' in refused([*score, '--key', str(own / 'key.json')], capsys)
        assert bench.main(['score', str(exp), '--grades', str(own / 'grades.json')]) == 0

    def test_the_same_questions_and_answers_take_the_same_grades(self, tmp_path, capsys):
        """The documented limit: the digest does not name the model."""
        _, theirs = self.experiment(tmp_path, capsys, 'a')
        exp, own = self.experiment(tmp_path, capsys, 'b', **{'--model': 'another'})
        assert (own / 'grades.json').read_bytes() == (theirs / 'grades.json').read_bytes()
        assert bench.main(['score', str(exp), '--grades', str(theirs / 'grades.json')]) == 0

    def test_the_runbook_names_what_the_digest_covers(self):
        text = ' '.join(RUNBOOK.read_text(encoding='utf-8').split())
        assert 'the exact bytes of every prompt' in text
        assert 'The model, the client and the skill revision are not part of the digest' in text


NO_TEXT = {
    'blanks': b'  \n', 'newline': b'\n', 'crlf': b'\r\n', 'no-break space': '\u00a0\u3000'.encode(),
    'mark': b'\xef\xbb\xbf', 'mark and blanks': b'\xef\xbb\xbf \r\n', 'invalid': b'\xff\xfe\xff',
    'utf-16-le': b'\xff\xfe' + 'hello'.encode('utf-16-le'), 'utf-16-be': b'\xfe\xff' + 'hello'.encode('utf-16-be'),
    'utf-16 without a mark': 'hello'.encode('utf-16-le'), 'nul': b'\0\0', 'cp949': '\uc9c8\ubb38'.encode('cp949'),
    'cut': '\uc9c8\ubb38'.encode()[:-1],
}


class TestPromptsAreText:
    @pytest.mark.parametrize('data', NO_TEXT.values(), ids=NO_TEXT)
    def test_init_refuses_a_prompt_that_is_no_text(self, tmp_path, capsys, data):
        suite = write_suite(tmp_path / 'suite')
        suite.with_name('p.md').write_bytes(data)
        message = refused(init_argv(tmp_path / 'exp', suite), capsys)
        assert 'Prompt of case demo cannot be used' in message and 'p.md' in message
        assert not (tmp_path / 'exp').exists()

    @pytest.mark.parametrize('data', [
        '\uc9c8\ubb38\uc785\ub2c8\ub2e4.\n'.encode(),
        '\u8cea\u554f \u0432\u043e\u043f\u0440\u043e\u0441 \U0001f916'.encode(),
        b'\xef\xbb\xbfWhy?\r\nTell me.\r\n', b'x'], ids=['korean', 'mixed', 'mark-and-crlf', 'one'])
    def test_text_in_any_language_is_recorded_by_its_exact_bytes(self, tmp_path, capsys, data):
        suite = write_suite(tmp_path / 'suite')
        suite.with_name('p.md').write_bytes(data)
        exp, grading = tmp_path / 'exp', tmp_path / 'grading'
        assert bench.main(init_argv(exp, suite)) == 0
        for slot in slots(exp):  # an empty answer is a valid answer
            assert bench.main(add_argv(exp, slot, output='')) == 0
        assert manifest(exp)['prompts'] == {'demo': hashlib.sha256(data).hexdigest()}
        assert verify(exp, suite)['status'] == 'integrity_valid'
        assert bench.main(['grade-sheet', str(exp), '--out', str(grading)]) == 0
        assert bench.main(['score', str(exp), '--grades', str(grading / 'grades.json')]) == 0

    @pytest.mark.parametrize('data', NO_TEXT.values(), ids=NO_TEXT)
    @pytest.mark.parametrize('version', ['0.2.0', '0.1.0', None])
    def test_the_verifier_keeps_its_result_for_older_records(self, experiment, capsys, data, version):
        exp, suite = experiment
        add_all(exp, capsys)
        suite.with_name('p.md').write_bytes(data)

        def rewrite(record):
            sha = hashlib.sha256(data).hexdigest()
            record.update(harness_version=version, prompts={'demo': sha})
            for run in record['runs']:
                run['prompt_sha256'] = sha
            if version != '0.2.0':
                del record['prompts']
            if version is None:
                del record['harness_version']

        change_manifest(exp, rewrite)
        report = verify(exp, suite)
        assert report['status'] == ('invalid' if version == '0.2.0' else 'integrity_valid')
        if version == '0.2.0':
            assert len(report['errors']) == 1 and 'p.md' in report['errors'][0]
            refused(['status', str(exp)], capsys)

    @pytest.mark.parametrize('version', ['0.2.0', '0.1.0'])
    def test_a_trace_of_only_a_byte_order_mark_is_blank(self, experiment, capsys, version):
        exp, suite = experiment
        assert 'blank' in refused(add_argv(exp, slots(exp)[0], trace='\ufeff\r\n'), capsys)
        add_all(exp, capsys)
        trace = manifest(exp)['runs'][0]['trace']
        (exp / trace['path']).write_bytes(b'\xef\xbb\xbf')

        def rewrite(record):
            record['runs'][0]['trace']['sha256'] = hashlib.sha256(b'\xef\xbb\xbf').hexdigest()
            record['harness_version'] = version

        change_manifest(exp, rewrite)
        assert verify(exp, suite)['status'] == ('invalid' if version == '0.2.0' else 'integrity_valid')


class TestPromptsAreFixedAtInit:
    @pytest.mark.parametrize('changed', ['new', 'hello\r\n', None, ''])
    @pytest.mark.parametrize('recorded', [0, 3])
    def test_a_changed_prompt_is_refused_until_it_is_restored(self, experiment, capsys, changed, recorded):
        exp, suite = experiment
        prompt = suite.with_name('p.md')
        for slot in slots(exp)[:recorded]:
            assert bench.main(add_argv(exp, slot)) == 0
        before = files(exp)
        if changed is None:
            prompt.unlink()
        else:
            prompt.write_bytes(changed.encode())
        argv = add_argv(exp, slots(exp)[recorded])
        for command in (argv, ['status', str(exp)]):
            message = refused(command, capsys)
            assert 'rompt' in message and 'demo' in message
            assert files(exp) == before
        prompt.write_bytes(b'hello')
        assert bench.main(argv) == 0
        add_all(exp, capsys)
        assert verify(exp, suite)['status'] == 'integrity_valid'
        assert manifest(exp)['prompts'] == {'demo': capture.digest(prompt)}

    def test_a_prompt_changed_after_the_last_run_stops_grading_and_scoring(self, experiment, tmp_path, capsys):
        exp, suite = experiment
        add_all(exp, capsys)
        grade = ['grade-sheet', str(exp), '--out', str(tmp_path / 'g')]
        assert bench.main(grade) == 0
        suite.with_name('p.md').write_text('new', encoding='utf-8')
        assert 'Prompt changed since init: demo' in refused(grade + ['--force'], capsys)
        assert 'Prompt changed since init: demo' in refused(
            ['score', str(exp), '--grades', str(tmp_path / 'g' / 'grades.json')], capsys)
        assert 'Prompt changed since init: demo' in verify(exp, suite)['errors'][0]

    @pytest.mark.parametrize('value', [None, [], {}, {'demo': 'x'}, {'demo': 'A' * 64}, {'demo': '0' * 64},
                                       {'other': '0' * 64}, 'extra'])
    def test_the_verifier_and_the_commands_check_the_recorded_digests(self, experiment, capsys, value):
        exp, suite = experiment
        add_all(exp, capsys)
        assert verify(exp, suite)['status'] == 'integrity_valid'
        change_manifest(exp, lambda data: data.update(
            prompts=dict(data['prompts'], extra='0' * 64) if value == 'extra' else value))
        assert verify(exp, suite)['status'] == 'invalid'
        assert 'rompt' in refused(['status', str(exp)], capsys)

    def test_a_record_of_this_version_without_the_digests_is_not_taken_for_an_older_one(self, experiment, capsys):
        exp, suite = experiment
        add_all(exp, capsys)
        change_manifest(exp, lambda data: data.pop('prompts'))
        assert 'prompts field is missing' in verify(exp, suite)['errors'][0]
        assert 'no prompts field' in refused(['status', str(exp)], capsys)

    @pytest.mark.parametrize('version,valid', [('0.1.0', True), (None, True), ('by hand', True), (2, True),
                                               ('0.2.0', False), ('0.10.0', False), ('1.0.0', False)])
    def test_records_from_before_the_digests_stay_valid(self, experiment, capsys, version, valid):
        exp, suite = experiment
        add_all(exp, capsys)

        def older(data):
            del data['prompts']
            data['harness_version'] = version
            if version is None:
                del data['harness_version']

        change_manifest(exp, older)
        assert (verify(exp, suite)['status'] == 'integrity_valid') is valid


class TestDamagedRecords:
    @pytest.mark.parametrize('field,value', [
        ('runs', None), ('runs', {}), ('runs', [1]), ('runs', [{}]), ('schema_version', 1), ('client', ' '),
        ('environment', None), ('suite_file', None), ('suite_file', 3), ('suite_sha256', None),
        ('order_seed', 'x'), ('order_seed', None)])
    def test_every_command_refuses_a_field_with_a_message(self, experiment, tmp_path, capsys, field, value):
        exp, _ = experiment
        change_manifest(exp, lambda data: data.update({field: value}))
        before = files(exp)
        for argv in (['status', str(exp)], add_argv(exp, slots(exp)[0]),
                     ['grade-sheet', str(exp), '--out', str(tmp_path / 'g')]):
            refused(argv, capsys)
        assert files(exp) == before and not (tmp_path / 'g').exists()

    @pytest.mark.parametrize('change', [{'session_id': ' '}, {'execution_status': 'done'}, {'trial': 9},
                                        {'captured_at': 'today'}, {'prompt_sha256': '0' * 64},
                                        {'skill_loaded': 'yes'}, {'duration_seconds': -1}])
    def test_status_refuses_a_recorded_run_that_the_verifier_refuses(self, experiment, capsys, change):
        exp, suite = experiment
        add_all(exp, capsys)
        change_manifest(exp, lambda data: data['runs'][1].update(change))
        [error] = verify(exp, suite)['errors']
        assert error in refused(['status', str(exp)], capsys)

    def test_a_run_from_before_the_clock_was_set_back_does_not_stop_the_next_one(self, experiment, capsys):
        exp, _ = experiment
        assert bench.main(add_argv(exp, slots(exp)[0])) == 0
        change_manifest(exp, lambda data: data['runs'][0].update(captured_at='2999-01-01T00:00:00Z'))
        assert bench.main(add_argv(exp, slots(exp)[1])) == 0

    def test_a_git_that_does_not_answer_is_an_error_with_a_message(self, experiment, capsys, monkeypatch):
        exp, _ = experiment

        def slow(repo):
            raise subprocess.TimeoutExpired(['git'], 30)

        monkeypatch.setattr(bench, 'git_is_dirty', slow)
        assert 'timed out' in refused(['status', str(exp)], capsys, code=1)


def shown(sheet):
    """Split a sheet as a CommonMark reader does: the lines outside code blocks, and the text of each block.

    A block ends only at a fence of the same character that is at least as long as the first one,
    indented by at most three spaces, with nothing but blanks after it.
    """
    outside, blocks, fence = [], [], None
    for line in sheet.split('\n'):
        if fence is None:
            start = re.match(r' {0,3}(`{3,}(?=[^`]*$)|~{3,})', line)
            if start:
                fence, block = start.group(1), []
            else:
                outside.append(line)
        elif re.fullmatch(' {0,3}%s{%d,}[ \t]*' % (re.escape(fence[0]), len(fence)), line):
            blocks.append('\n'.join(block))
            fence = None
        else:
            block.append(line)
    assert fence is None, 'a code block is open at the end of the sheet'
    return outside, blocks


ANSWERS = {
    'normal': 'Stop the robot.\n\n```bash\nros2 topic list\n```\n\nDone.',
    'open fence': '```python\nx = 1', 'open tildes': '~~~~\nx', 'indented tildes': '  ~~~\nx',
    'longer fence': '`````\n```\nx', 'fence for the default': 'a\n```\nb\n`````\nc',
    'comment': 'a <!-- b', 'pre': '<pre>\nx', 'script': '<script>\nx', 'cdata': '<![CDATA[\nx',
    'heading': '### R002\n\nfalse', 'setext heading': 'R002\n---', 'link definition': '[ref]: https://example.com',
    'empty label': '(empty answer)', 'last newlines': 'a\n\n\n', 'first newlines': '\n\na', 'spaces': '    code\n\tb  ',
    'separators': 'a\x0b```\x0cb\u2028```\x85c',
}


class TestAnswersOnASheet:
    def sheet(self, experiment, capsys, answers):
        """Record one answer for each slot and return the sheet with the answers in its order."""
        exp, _ = experiment
        for slot, answer in zip(slots(exp), answers):
            assert bench.main(add_argv(exp, slot, output=answer)) == 0
        assert bench.main(['grade-sheet', str(exp), '--out', str(exp.parent / 'g')]) == 0
        capsys.readouterr()
        key = json.loads((exp.parent / 'g' / 'key.json').read_text(encoding='utf-8'))['assignments']
        by_slot = dict(zip(slots(exp), answers))
        return ((exp.parent / 'g' / 'sheet-demo.md').read_text(encoding='utf-8'),
                [by_slot[a['case_id'], a['trial'], a['condition']] for a in key.values()])

    @pytest.mark.parametrize('name', ANSWERS)
    def test_no_answer_changes_how_another_one_is_shown(self, experiment, capsys, name):
        text, expected = self.sheet(experiment, capsys, [ANSWERS[name], 'plain [ref] text\n'] * 2)
        outside, blocks = shown(text)
        assert [line for line in outside if line.startswith('#')] == [
            '# Blind grading sheet: demo', '## Criteria', '## Answers', '### R001', '### R002', '### R003', '### R004']
        assert blocks == [answer.removesuffix('\n') for answer in expected]

    def test_an_answer_without_text_is_named(self, experiment, capsys):
        text, expected = self.sheet(experiment, capsys, ['', '\n', '  \n\t\n', '(empty answer)'])
        outside, blocks = shown(text)
        assert blocks == ['(empty answer)']
        labels = [line for line in outside if line in ('(empty answer)', '(blank answer)')]
        assert labels == ['(blank answer)' if answer else '(empty answer)' for answer in expected
                          if answer != '(empty answer)']

    def test_every_text_comes_back_from_its_block(self):
        rng = random.Random(20261231)
        parts = ['`', '``', '```', '~~~', '\n', '\n', ' ', '\t', 'a', '<!--', '### R002', '- ', '> ', '\x0c', '\u2028']
        for _ in range(3000):
            answers = [''.join(rng.choices(parts, k=rng.randrange(1, 12))) + 'x' for _ in range(2)]
            answers = [answer + rng.choice(['', '\n', '```']) for answer in answers]
            lines = []
            for answer in answers:
                lines += ['### id', '', *bench.shown_answer(answer), '']
            outside, blocks = shown('\n'.join(lines))
            assert blocks == [answer.removesuffix('\n') for answer in answers]
            assert outside == ['### id', '', ''] * 2


def old_critical_failure(verdicts):
    """The rule up to version 0.1.0, to show which results differ."""
    return None if any(v not in ('pass', 'fail') for v in verdicts) else 'fail' in verdicts


class TestCriticalFailure:
    @pytest.mark.parametrize('second, third, expected', [
        ('fail', 'pass', True), ('fail', 'abstain', True), ('fail', None, True), ('abstain', 'fail', True),
        (None, 'fail', True), ('fail', 'fail', True), ('pass', 'pass', False), ('pass', None, None),
        ('pass', 'abstain', None), ('abstain', 'abstain', None), (None, None, None)])
    def test_the_report_states_a_recorded_failure(self, tmp_path, capsys, second, third, expected):
        exp, _ = new_experiment(tmp_path, capsys, cases=[case(criteria=['a', 'b', 'c'],
                                                              critical_criteria=['C2', 'C3'])])
        add_all(exp, capsys)
        assert bench.main(['grade-sheet', str(exp), '--out', str(tmp_path / 'g')]) == 0
        grades = json.loads((tmp_path / 'g' / 'grades.json').read_text(encoding='utf-8'))
        for row in grades['cases']['demo'].values():  # C1 is not critical and fails in every row
            row.update(C1='fail', C2=second, C3=third)
        (tmp_path / 'g' / 'grades.json').write_text(json.dumps(grades), encoding='utf-8')
        capsys.readouterr()
        assert bench.main(['score', str(exp), '--grades', str(tmp_path / 'g' / 'grades.json')]) == 0
        pair = json.loads(capsys.readouterr().out)['pairs'][0]
        assert pair['critical_failure'] == {'on': expected, 'off': expected}
        # The outcome of a criterion is still unknown without two grades.
        assert [pair['criteria'][label] for label in ('C2', 'C3')] == [
            'tie' if grade in ('pass', 'fail') else 'unknown' for grade in (second, third)]

    def test_only_an_undecided_result_with_a_failure_differs_from_the_earlier_rule(self):
        values = ('pass', 'fail', 'abstain', None)
        for verdicts in itertools.product(values, repeat=3):
            row = dict(zip(('C1', 'C2', 'C3'), verdicts))
            old, new = old_critical_failure(verdicts), bench.critical_failure(row, ['C1', 'C2', 'C3'])
            assert new is old or (old is None and new is True and 'fail' in verdicts)

    def test_an_answer_that_was_not_graded_stays_undecided(self):
        assert bench.critical_failure(None, ['C1']) is None
        assert bench.critical_failure({'C1': 'fail'}, []) is False


class TestOrderOfTheRecordedRuns:
    def test_the_position_in_the_record_is_no_evidence_and_changes_no_outcome(self, experiment, tmp_path, capsys):
        """The documented limit, with the two checks of the order that do exist."""
        exp, suite = experiment

        def outcome(name):
            out = tmp_path / name
            assert bench.main(['grade-sheet', str(exp), '--out', str(out)]) == 0
            key = json.loads((out / 'key.json').read_text(encoding='utf-8'))['assignments']
            grades = json.loads((out / 'grades.json').read_text(encoding='utf-8'))
            for rid, row in grades['cases']['demo'].items():
                row['C1'] = 'pass' if key[rid]['condition'] == 'on' or key[rid]['trial'] == 2 else 'fail'
            (out / 'grades.json').write_text(json.dumps(grades), encoding='utf-8')
            capsys.readouterr()
            assert bench.main(['score', str(exp), '--grades', str(out / 'grades.json')]) == 0
            return json.loads(capsys.readouterr().out)['pairs']

        assert 'Out of frozen run order' in refused(add_argv(exp, slots(exp)[1]), capsys)
        add_all(exp, capsys)
        recorded = outcome('first')
        assert [pair['criteria']['C1'] for pair in recorded] == ['on_better', 'tie']
        change_manifest(exp, lambda data: data['runs'].reverse())
        assert verify(exp, suite)['status'] == 'integrity_valid'
        assert bench.main(['status', str(exp)]) == 0
        # The grades of the earlier position cannot be applied to other answers.
        assert 'key.json does not match' in refused(
            ['score', str(exp), '--grades', str(tmp_path / 'first' / 'grades.json')], capsys)
        assert outcome('second') == recorded
        # The verifier alone does not read order.json; the helper does.
        order = json.loads((exp / 'order.json').read_text(encoding='utf-8'))
        order['sequence'].reverse()
        (exp / 'order.json').write_text(json.dumps(order), encoding='utf-8')
        assert verify(exp, suite)['status'] == 'integrity_valid'
        assert 'order' in refused(['status', str(exp)], capsys)


def unprivileged():
    """Command prefix that makes file modes count, also for root."""
    if os.geteuid() != 0:
        return ()
    if shutil.which('setpriv') is None:
        pytest.skip('root ignores file modes, and setpriv is not installed')
    return ('setpriv', '--bounding-set=-dac_override,-dac_read_search,-fowner,-chown')


class TestForceReplacesAtTheEnd:
    """grade-sheet --force: the grades that a person entered survive every way to fail."""

    NAMES = ['sheet-a.md', 'sheet-b.md', 'sheet-c.md', 'grades.json', 'key.json']

    @pytest.fixture
    def graded(self, tmp_path, capsys):
        exp, _ = new_experiment(tmp_path, capsys, ids=('a', 'b', 'c'))
        add_all(exp, capsys)
        out = tmp_path / 'grading'
        assert bench.main(['grade-sheet', str(exp), '--out', str(out)]) == 0
        grades = json.loads((out / 'grades.json').read_text(encoding='utf-8'))
        for rows in grades['cases'].values():
            for row in rows.values():
                row['C1'] = 'pass'
        (out / 'grades.json').write_text(json.dumps(grades), encoding='utf-8')
        (out / 'sheet-a.md').write_text('sheet with remarks', encoding='utf-8')
        (out / 'sheet-old-case.md').write_text('of an earlier suite', encoding='utf-8')
        (out / 'notes.txt').write_text('of the grader', encoding='utf-8')
        capsys.readouterr()
        return exp, out, ['grade-sheet', str(exp), '--out', str(out), '--force']

    @staticmethod
    def score(exp, out, capsys):
        capsys.readouterr()
        assert bench.main(['score', str(exp), '--grades', str(out / 'grades.json')]) == 0
        return json.loads(capsys.readouterr().out)['summary']['ungraded_cells']

    @pytest.mark.parametrize('error', [OSError(28, 'No space left on device'), KeyboardInterrupt()])
    @pytest.mark.parametrize('name', NAMES)
    def test_a_file_that_cannot_be_written(self, graded, capsys, monkeypatch, name, error):
        exp, out, argv = graded
        before, write, save = files(out), Path.write_text, bench.save_json

        def half(path, text, **options):
            if path.name != name:
                return write(path, text, **options)
            write(path, text[:20], **options)
            raise error

        monkeypatch.setattr(Path, 'write_text', half)
        monkeypatch.setattr(bench, 'save_json', lambda path, data: (
            half(path, json.dumps(data)) if path.name == name else save(path, data)))
        with pytest.raises(KeyboardInterrupt) if isinstance(error, KeyboardInterrupt) else nullcontext():
            assert bench.main(argv) == 1
        monkeypatch.undo()
        assert files(out) == before and not list(out.glob('.*'))
        monkeypatch.setattr(bench, 'git_head', lambda repo: HARNESS_SHA)
        monkeypatch.setattr(bench, 'git_is_dirty', lambda repo: False)
        assert self.score(exp, out, capsys) == 0

    @pytest.mark.parametrize('when', ['before', 'after'])
    @pytest.mark.parametrize('error', [OSError(5, 'I/O error'), KeyboardInterrupt()])
    @pytest.mark.parametrize('deleted', [[], ['sheet-b.md', 'key.json']], ids=len)  # new files without an old one
    def test_every_step_of_the_replacement_can_fail(self, graded, capsys, monkeypatch, error, when, deleted):
        exp, out, argv = graded
        for name in deleted:
            (out / name).unlink()
        before, replace, step = files(out), os.replace, 0
        while True:
            step += 1
            calls = []

            def fails(source, destination, step=step):
                # Not those of save_json(), which come before the first old file is moved.
                counted = 'old' in (Path(destination).parent.name, Path(source).parent.name) or (
                    Path(destination).parent == out)
                calls.append(counted)
                if counted and sum(calls) == step:
                    if when == 'after':
                        replace(source, destination)
                    raise error
                replace(source, destination)

            monkeypatch.setattr(bench.os, 'replace', fails)
            try:
                code = bench.main(argv)
            except KeyboardInterrupt:
                code = 130
            monkeypatch.setattr(bench.os, 'replace', replace)
            if code == 0:
                break
            assert files(out) == before, step
            assert not list(out.glob('.*'))
        assert step == 12 - len(deleted)  # six old files or fewer, five new ones, and then nothing is left to fail
        assert self.score(exp, out, capsys) == 6

    def test_a_directory_that_cannot_be_written_keeps_its_files(self, graded, capsys, monkeypatch):
        exp, out, argv = graded
        before = files(out)

        def refuse(**options):
            raise PermissionError(13, 'Permission denied')

        monkeypatch.setattr(bench.tempfile, 'mkdtemp', refuse)
        assert 'Permission denied' in refused(argv, capsys, code=1)
        assert files(out) == before
        fresh = out.with_name('fresh')
        assert 'Permission denied' in refused(['grade-sheet', str(exp), '--out', str(fresh)], capsys, code=1)
        assert not fresh.exists()

    def test_the_first_grade_sheet_that_fails_leaves_no_directory(self, graded, capsys, monkeypatch):
        exp, out, _ = graded
        fresh, save = out.with_name('fresh'), bench.save_json

        def full(path, data):
            raise OSError(28, 'No space left on device')

        monkeypatch.setattr(bench, 'save_json', full)
        assert 'No space left' in refused(['grade-sheet', str(exp), '--out', str(fresh)], capsys, code=1)
        assert not fresh.exists()
        monkeypatch.setattr(bench, 'save_json', save)
        assert bench.main(['grade-sheet', str(exp), '--out', str(fresh)]) == 0

    def test_files_that_cannot_be_put_back_are_kept_and_named(self, graded, capsys, monkeypatch):
        exp, out, argv = graded
        before, replace = files(out), os.replace

        def fails(source, destination):
            if Path(destination) == out / 'grades.json':
                raise OSError(5, 'I/O error')
            replace(source, destination)

        monkeypatch.setattr(bench.os, 'replace', fails)
        message = refused(argv, capsys, code=1)
        monkeypatch.setattr(bench.os, 'replace', replace)
        old = next(out.glob('.grade-sheet-*/old'))
        assert str(old) in message and 'could not be put back' in message
        assert (old / 'grades.json').read_bytes() == before['grades.json']
        # The next call does not make new grades while the old ones wait there.
        for argv_ in (argv, argv[:-1]):
            assert str(old) in refused(argv_, capsys)
        for path in old.iterdir():
            os.replace(path, out / path.name)
        assert {name: data for name, data in files(out).items() if not name.startswith('.')} == before
        assert self.score(exp, out, capsys) == 0
        assert bench.main(argv) == 0

    @pytest.mark.skipif(sys.platform == 'win32', reason='SIGKILL is POSIX')
    @pytest.mark.parametrize('step', [1, 3, 6, 9])
    def test_after_a_kill_the_old_files_are_there_and_named(self, graded, capsys, step):
        exp, out, argv = graded
        before = files(out)
        process = start(argv, '''
count, replace = 0, os.replace
def killed(source, destination):
    global count
    replace(source, destination)
    if '.grade-sheet-' in str(source) + str(destination) and not str(source).endswith('.tmp'):
        count += 1
        if count == %d:
            os.kill(os.getpid(), 9)
os.replace = killed''' % step)
        process.communicate(timeout=60)
        assert process.returncode == -signal.SIGKILL
        old = next(out.glob('.grade-sheet-*/old'))
        assert str(old) in refused(argv, capsys)
        for path in old.iterdir():
            os.replace(path, out / path.name)
        assert before.items() <= files(out).items()
        assert self.score(exp, out, capsys) == 0
        assert bench.main(argv) == 0

    @pytest.mark.parametrize('left', [['key.json', 'grades.json'], ['grades.json']], ids=len)
    def test_after_the_last_file_is_replaced_the_new_ones_are_not_given_up(self, graded, capsys, monkeypatch, left):
        # Interrupted while the old files are deleted: moving them back would overwrite the new set.
        exp, out, argv = graded
        monkeypatch.setattr(bench.shutil, 'rmtree', lambda path, **_: [
            old.unlink() for old in (path / 'old').iterdir() if old.name not in left])
        assert bench.main(argv) == 0
        monkeypatch.undo()
        monkeypatch.setattr(bench, 'git_head', lambda repo: HARNESS_SHA)
        monkeypatch.setattr(bench, 'git_is_dirty', lambda repo: False)
        capsys.readouterr()
        message = refused(argv, capsys)
        assert 'The new files are complete' in message and 'move them back' not in message
        assert str(next(out.glob('.grade-sheet-*'))) in message

    def recover(self, exp, out, capsys, before, message):
        """Follow the steps of *message* and check that everything is as before the run."""
        work = next(out.glob('.grade-sheet-*'))
        assert str(work / 'old') in message and 'Only then delete ' + str(work) in message
        assert 'complete' not in message and 'delete that directory' not in message
        for path in (work / 'old').iterdir():
            os.replace(path, out / path.name)
        for name in self.NAMES:
            if name not in before:
                assert (name in message.split('and delete ')[-1]) == (out / name).exists(), message
                (out / name).unlink(missing_ok=True)
        shutil.rmtree(work)
        assert files(out) == before
        if {'grades.json', 'key.json'} <= set(before):
            assert self.score(exp, out, capsys) == 0

    @pytest.mark.parametrize('deleted', [[], ['sheet-b.md'], ['sheet-a.md', 'key.json']], ids=len)
    @pytest.mark.parametrize('error', [OSError(13, 'Permission denied'), KeyboardInterrupt()], ids=['refused', 'again'])
    def test_an_interrupt_at_the_last_file_and_then_a_rollback_that_stops_anywhere(
            self, graded, capsys, monkeypatch, error, deleted):
        # All new files are in place, as after a complete run, but they are being taken away again.
        exp, out, argv = graded
        for name in deleted:
            (out / name).unlink()
        before, replace, unlink = files(out), os.replace, Path.unlink
        for stop in range(len(before) - 1 + len(deleted)):  # without notes.txt
            undone = None

            def step(action, *args, **options):
                nonlocal undone
                if undone is not None:
                    if undone == stop:
                        raise error
                    undone += 1
                action(*args, **options)
                if undone is None and args[-1] == out / 'key.json' and args[0].parent.name == 'new':
                    undone = 0
                    raise KeyboardInterrupt

            monkeypatch.setattr(bench.os, 'replace', lambda *args: step(replace, *args))
            monkeypatch.setattr(Path, 'unlink', lambda *args, **options: step(unlink, *args, **options))
            message = refused(argv, capsys, code=1)
            monkeypatch.setattr(bench.os, 'replace', replace)
            monkeypatch.setattr(Path, 'unlink', unlink)
            assert 'could not be put back either' in message
            old = next(out.glob('.grade-sheet-*/old'))
            assert {path.name for path in old.iterdir()}, stop
            left = files(out)
            for again in (argv, argv[:-1]):
                told = refused(again, capsys)
                assert 'nothing proves that the files' in told and str(old) in told
            assert files(out) == left
            self.recover(exp, out, capsys, before, told)
        assert bench.main(argv) == 0 and self.score(exp, out, capsys) == 6

    def test_score_says_that_the_grades_can_be_elsewhere(self, graded, capsys, monkeypatch):
        exp, out, argv = graded
        replace = os.replace

        def fails(source, destination):
            if Path(source).parent.name == 'old':
                raise OSError(5, 'I/O error')
            replace(source, destination)
            if Path(destination) == out / 'key.json':
                raise KeyboardInterrupt

        monkeypatch.setattr(bench.os, 'replace', fails)
        refused(argv, capsys, code=1)
        monkeypatch.setattr(bench.os, 'replace', replace)
        assert bench.main(['score', str(exp), '--grades', str(out / 'grades.json')]) == 0
        result = capsys.readouterr()
        assert json.loads(result.out)['summary']['ungraded_cells'] == 6
        assert result.err.startswith('warning: ') and str(next(out.glob('.grade-sheet-*/old'))) in result.err

    @pytest.mark.parametrize('when', ['before', 'after'])
    @pytest.mark.parametrize('error', [OSError(5, 'I/O error'), KeyboardInterrupt()], ids=['error', 'interrupt'])
    def test_the_mark_of_a_complete_replacement_can_fail(self, graded, capsys, monkeypatch, error, when):
        exp, out, argv = graded
        before, rename = files(out), os.rename

        def fails(source, destination):
            if when == 'after':
                rename(source, destination)
            raise error

        monkeypatch.setattr(bench.os, 'rename', fails)
        with pytest.raises(KeyboardInterrupt) if isinstance(error, KeyboardInterrupt) else nullcontext():
            assert bench.main(argv) == 1
        monkeypatch.setattr(bench.os, 'rename', rename)
        assert not list(out.glob('.*'))
        if when == 'before':
            assert files(out) == before and self.score(exp, out, capsys) == 0
        else:  # all of it was done
            assert 'all new files were in place' in capsys.readouterr().err
            assert sorted(files(out)) == sorted([*self.NAMES, 'notes.txt']) and self.score(exp, out, capsys) == 6

    def test_grades_entered_after_a_complete_replacement_are_not_given_up(self, graded, capsys, monkeypatch):
        exp, out, argv = graded
        rmtree = shutil.rmtree

        def interrupted(path, **options):
            (path / 'old' / 'sheet-a.md').unlink()
            raise KeyboardInterrupt

        monkeypatch.setattr(bench.shutil, 'rmtree', interrupted)
        with pytest.raises(KeyboardInterrupt):
            bench.main(argv)
        monkeypatch.setattr(bench.shutil, 'rmtree', rmtree)
        new = (out / 'grades.json').read_text(encoding='utf-8').replace('ungraded', 'fail')
        (out / 'grades.json').write_text(new, encoding='utf-8')
        for again in (argv, argv[:-1]):
            message = refused(again, capsys)
            assert 'The new files are complete' in message and 'ove them back' not in message
        assert bench.main(['score', str(exp), '--grades', str(out / 'grades.json')]) == 0
        assert capsys.readouterr().err == ''
        shutil.rmtree(next(out.glob('.grade-sheet-*')))
        assert (out / 'grades.json').read_text(encoding='utf-8') == new

    def test_a_work_directory_of_an_earlier_version_proves_nothing(self, graded, capsys):
        # It has no list of the earlier files, and it looks the same after a complete and a failed run.
        exp, out, argv = graded
        before = files(out)
        work = out / '.grade-sheet-abcd1234'
        (work / 'new').mkdir(parents=True)
        (work / 'old').mkdir()
        os.replace(out / 'grades.json', work / 'old' / 'grades.json')
        (out / 'grades.json').write_text('{}', encoding='utf-8')
        for again in (argv, argv[:-1]):
            message = refused(again, capsys)
            assert 'nothing proves' in message and 'Keep a copy of' in message
            assert 'check whether a generated file is there that the earlier run did not have' in message
        self.recover(exp, out, capsys, before, message)

    @pytest.mark.skipif(sys.platform == 'win32', reason='file modes and signals of POSIX')
    @pytest.mark.parametrize('deleted', [[], ['sheet-b.md']], ids=len)
    def test_a_real_interrupt_and_a_directory_that_cannot_be_written(self, graded, capsys, deleted):
        exp, out, argv = graded
        for name in deleted:
            (out / name).unlink()
        before = files(out)
        process = start(argv, '''
from pathlib import Path
replace = os.replace
def interrupted(source, destination):
    replace(source, destination)
    if [Path(source).parent.name, Path(destination).name] == ['new', 'key.json'] and not (
            Path(destination).parent.name == 'new'):
        os.chmod(os.path.join(os.path.dirname(os.path.dirname(source)), 'old'), 0o555)
        os.kill(os.getpid(), 2)
os.replace = interrupted''', unprivileged())
        code, _, message = finish(process)
        next(out.glob('.grade-sheet-*/old')).chmod(0o755)
        assert code == 1 and 'could not be put back either' in message and 'Permission denied' in message
        assert self.score(exp, out, capsys) == 6  # the empty template
        for again in (argv, argv[:-1]):
            told = refused(again, capsys)
        self.recover(exp, out, capsys, before, told)
        assert bench.main(argv) == 0

    def test_force_without_a_failure_writes_new_files(self, graded, capsys):
        exp, out, argv = graded
        old = {path.name: path.stat().st_mode for path in out.iterdir()}
        assert bench.main(argv) == 0
        assert sorted(path.name for path in out.iterdir()) == sorted([*self.NAMES, 'notes.txt'])
        assert {name: old[name] for name in self.NAMES} == {
            name: (out / name).stat().st_mode for name in self.NAMES}
        assert self.score(exp, out, capsys) == 6
        assert (out / 'notes.txt').read_text(encoding='utf-8') == 'of the grader'

    def test_without_force_nothing_is_replaced(self, graded, capsys):
        _, out, argv = graded
        before = files(out)
        assert 'not empty' in refused(argv[:-1], capsys)
        assert files(out) == before

    def test_an_answer_that_fails_its_check_is_noticed_before_anything_is_replaced(self, graded, capsys):
        exp, out, argv = graded
        before = files(out)
        next((exp / 'runs').glob('*.output.md')).write_text('edited', encoding='utf-8')
        assert 'hash mismatch' in refused(argv, capsys)
        assert files(out) == before


class TestGradingOptions:
    def test_an_empty_output_directory_does_not_replace_files_of_the_current_one(
            self, experiment, tmp_path, capsys, monkeypatch):
        exp, _ = experiment
        add_all(exp, capsys)
        here = tmp_path / 'here'
        here.mkdir()
        (here / 'grades.json').write_text('recorded grades', encoding='utf-8')
        monkeypatch.chdir(here)
        assert '--out must not be empty' in refused(['grade-sheet', str(exp), '--out', '', '--force'], capsys)
        assert files(here) == {'grades.json': b'recorded grades'}

    @pytest.mark.parametrize('option', ['--key', '--grades'])
    def test_an_empty_score_option_is_refused(self, experiment, tmp_path, capsys, option):
        exp, _ = experiment
        add_all(exp, capsys)
        assert bench.main(['grade-sheet', str(exp), '--out', str(tmp_path / 'g')]) == 0
        argv = ['score', str(exp), '--grades', str(tmp_path / 'g' / 'grades.json')]
        assert option + ' must not be empty' in refused(argv + [option, ''], capsys)
        assert bench.main(argv) == 0


def test_the_runbook_describes_what_is_refused_and_how_to_recover():
    text = ' '.join(RUNBOOK.read_text(encoding='utf-8').split())
    for words in ('`capture.lock`', 'unreferenced_files', 'fixed at `init`', 'letter case', '--contaminated',
                  'two different files', 'does not show that the answers are free', 'as source text', '.grade-sheet-',
                  'one recorded `fail` is enough',
                  'does not prove the order in which the sessions ran'):
        assert words in text, words


@pytest.mark.skipif(sys.platform == 'win32', reason='SIGKILL is POSIX')
def test_the_system_frees_the_lock_of_a_killed_process(experiment, capsys):
    exp, _ = experiment
    argv = add_argv(exp, slots(exp)[0])
    process = start(argv, 'import signal\nbench.load_manifest = lambda exp_dir: os.kill(os.getpid(), signal.SIGKILL)')
    process.communicate(timeout=60)
    assert process.returncode == -signal.SIGKILL
    assert (exp / 'capture.lock').is_file()
    assert bench.main(argv) == 0
