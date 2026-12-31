"""The unit tests in shards, the check that no test file is lost between them, and the tests picked for Windows."""
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
import yaml

from tests import check_unit_evidence, run_unit_tests, run_windows_tests

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / '.github/workflows/test.yml'
FILES = sorted((ROOT / 'tests').rglob('test_*.py'))
needs_workflow = pytest.mark.skipif(not WORKFLOW.is_file(), reason='not a full checkout (.github absent)')


def _jobs():
    return yaml.safe_load(WORKFLOW.read_text(encoding='utf-8'))['jobs']


# ------------------------------------------------------------------ the shares

@pytest.mark.parametrize('count', [1, 2, 3, 5])
def test_every_test_file_is_in_exactly_one_shard(count):
    shares = [run_unit_tests.shard(FILES, f'{number}/{count}') for number in range(1, count + 1)]
    assert all(shares) and sorted(sum(shares, [])) == FILES


def test_a_new_test_file_is_in_exactly_one_shard(tmp_path):
    for name in ('test_a.py', 'test_b.py', 'test_c.py', 'deeper/test_new.py', 'helper.py'):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text('def test_it():\n    assert True\n')
    ran = []
    for number in (1, 2):
        result = subprocess.run([sys.executable, '-c', SHARD_OF, str(tmp_path), f'{number}/2', '-v'], cwd=ROOT,
                                capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stdout + result.stderr
        ran += [Path(line.split('::')[0]).name for line in result.stdout.splitlines() if '::test_it PASSED' in line]
    assert sorted(ran) == ['test_a.py', 'test_b.py', 'test_c.py', 'test_new.py']


# One shard argv[2] of the directory argv[1] in two processes, with the pytest options from argv[3] on.
SHARD_OF = """import sys
from pathlib import Path
from tests import run_unit_tests
sys.exit(run_unit_tests.main(['2', '--shard', *sys.argv[2:], '-p', 'no:cacheprovider'], Path(sys.argv[1])))
"""


def test_two_machines_make_the_same_shares(monkeypatch):
    """Whether PowerShell is there changes how long the installer tests take, but not which job runs them."""
    shares = {}
    for found in ('/usr/bin/pwsh', None):
        monkeypatch.setattr(shutil, 'which', lambda _name: found)
        shares[found] = [run_unit_tests.shard(FILES, which) for which in ('1/2', '2/2')]
    assert shares['/usr/bin/pwsh'] == shares[None]


@needs_workflow
def test_the_shards_of_the_workflow_take_about_the_same_time():
    shards = _jobs()['unit-tests']['strategy']['matrix']['shard']
    times = [sum(map(run_unit_tests.seconds, run_unit_tests.shard(FILES, f'{number}/{len(shards)}')))
             for number in shards]
    assert max(times) < 1.1 * min(times), times


@pytest.mark.parametrize('which', ['0/2', '3/2', '1/0', '1', '', '/2', '-1/2', '1/2/3', 'a/b', '1/5'])
def test_a_shard_that_is_not_there_is_not_a_pass(tmp_path, capsys, which):
    for number in range(4):  # so that a fifth shard would have nothing to do
        (tmp_path / f'test_{number}.py').write_text('')
    assert run_unit_tests.main(['4', '--shard', which], tmp_path) == 2
    assert 'shard' in capsys.readouterr().err


# ---------------------------------------------------------------- the evidence

def _report(path, *cases):
    """A report of these cases, each 'class-name name'; the class name of a file that is skipped as a whole is empty."""
    cases = ''.join('<testcase classname="%s" name="%s"/>' % tuple(case.split(' ')) for case in cases)
    path.write_text(f'<testsuites><testsuite>{cases}</testsuite></testsuites>', encoding='utf-8')


@pytest.fixture
def evidence(tmp_path):
    """Two shards of a small suite, as their jobs leave them."""
    tests = tmp_path / 'tests'
    (tests / 'deeper').mkdir(parents=True)
    for name in ('test_a.py', 'test_ab.py', 'test_b.py', 'deeper/test_c.py', 'helper.py'):
        (tests / name).write_text('')
    for shard, reports in (('one', {1: ['tests.test_a test_x', 'tests.test_a.TestT test_y[a.b]'],
                                    2: ['tests.test_ab test_x']}),
                           ('two', {1: [' tests.test_b'], 2: ['tests.deeper.test_c test_x']})):
        folder = tmp_path / 'evidence' / shard
        folder.mkdir(parents=True)
        (folder / 'test-environment.txt').write_text('Python 3.12.16\npytest==9\n')
        for number, names in reports.items():
            _report(folder / f'pytest-results-{number}.xml', *names)
            (folder / f'unit-tests.coverage.{number}').write_text('data')
    return tmp_path / 'evidence'


def _problems(evidence, version=(3, 12)):
    return check_unit_evidence.problems(evidence, evidence.parent / 'tests', version)


def test_shards_that_ran_every_file_once_have_no_problem(evidence):
    # Among them a file that is skipped as a whole (test_b) and one whose name begins like another (test_ab).
    assert _problems(evidence) == []


@pytest.mark.parametrize('break_it,said', [
    (lambda root: shutil.rmtree(root / 'two'), ['deeper/test_c.py: did not run', 'test_b.py: did not run']),
    (lambda root: [shutil.rmtree(path) for path in root.iterdir()], ['no evidence of any shard', 'did not run']),
    (lambda root: shutil.copytree(root / 'two', root / 'three'), ['test_b.py: ran more than once: three (1), two (1)']),
    (lambda root: (root.parent / 'tests/test_new.py').write_text(''), ['test_new.py: did not run']),
    (lambda root: _report(root / 'one/pytest-results-2.xml'), ['test_ab.py: did not run', 'has no test']),
    (lambda root: _report(root / 'one/pytest-results-2.xml', 'tests.test_a test_z'),
     ['test_ab.py: did not run', 'test_a.py: ran more than once']),
    (lambda root: (root / 'one/pytest-results-2.xml').write_text('<testsuites>'), ['pytest-results-2.xml: ']),
    (lambda root: (root / 'one/pytest-results-2.xml').unlink(), ["processes ['1'], coverage of ['1', '2']"]),
    (lambda root: (root / 'one/unit-tests.coverage.2').unlink(), ["processes ['1', '2'], coverage of ['1']"]),
    (lambda root: (root / 'one/test-environment.txt').unlink(), ['one: ran with [], not with Python 3.12']),
    (lambda root: (root / 'two/test-environment.txt').write_text('Python 3.1.2\n'), ['not with Python 3.12']),
], ids=['lost-shard', 'nothing', 'shard-twice', 'new-file', 'empty-process', 'file-twice', 'cut-off', 'no-report',
        'no-coverage', 'no-version', 'another-version'])
def test_what_is_lost_between_the_shards_is_named(evidence, break_it, said):
    break_it(evidence)
    found = '\n'.join(_problems(evidence))
    assert all(words in found for words in said), found


def test_the_exit_status_says_whether_anything_is_missing(evidence, capsys):
    where = {'tests': evidence.parent / 'tests', 'version': (3, 12)}
    assert check_unit_evidence.main([str(evidence)], **where) == 0
    (evidence.parent / 'tests/test_new.py').write_text('')
    assert check_unit_evidence.main([str(evidence)], **where) == 1
    assert capsys.readouterr().out.splitlines()[-1] == 'tests/test_new.py: did not run'


def test_the_coverage_of_two_shards_is_judged_together(tmp_path):
    """From the tests to the total, with the commands of the two jobs: neither shard alone reaches the floor."""
    pytest.importorskip('pytest_cov', reason='the ROS containers measure no coverage')
    for name in ('run_unit_tests.py', 'check_unit_evidence.py'):
        (tmp_path / 'tests').mkdir(exist_ok=True)
        shutil.copy2(ROOT / 'tests' / name, tmp_path / 'tests' / name)
    (tmp_path / 'scripts').mkdir()
    (tmp_path / 'scripts/tool.py').write_text(
        'def first():\n    a = 1\n    b = a\n    return b\n\n\ndef second():\n    a = 1\n    b = a\n    return b\n')
    (tmp_path / 'tests/__init__.py').write_text('')
    for name in ('first', 'second'):
        (tmp_path / f'tests/test_{name}.py').write_text(
            f'from scripts import tool\n\n\ndef test_{name}():\n    assert tool.{name}() == 1\n')
    env = {name: value for name, value in os.environ.items() if not name.startswith(('COV', 'PYTEST'))}
    env = {**env, 'COVERAGE_FILE': str(tmp_path / 'unit-tests.coverage')}

    def python(*args):
        return subprocess.run([sys.executable, *args], cwd=tmp_path, env=env, capture_output=True, text=True,
                              timeout=60)

    for number in (1, 2):
        shard = tmp_path / 'unit-evidence' / str(number)
        shard.mkdir(parents=True)
        result = python('tests/run_unit_tests.py', '4', '--shard', f'{number}/2', '-p', 'no:cacheprovider',
                        f'--junitxml={shard}/pytest-results-{{part}}.xml', '--cov=scripts', '--cov-report=')
        assert result.returncode == 0, result.stdout + result.stderr
        shutil.copy2(tmp_path / 'unit-tests.coverage.1', shard)
        (tmp_path / 'unit-tests.coverage.1').unlink()
        (shard / 'test-environment.txt').write_text(python('--version').stdout)
    shards = [str(tmp_path / 'unit-evidence' / number) for number in '12']
    result = python('tests/check_unit_evidence.py', 'unit-evidence')
    assert result.returncode == 0, result.stdout + result.stderr
    for given, passes in (([shards[0]], False), ([shards[1]], False), (shards, True)):
        combined = python('-m', 'coverage', 'combine', '--keep', *given)
        assert combined.returncode == 0, combined.stdout
        report = python('-m', 'coverage', 'report', '--fail-under=90')
        assert (report.returncode == 0) == passes, report.stdout


# ----------------------------------------------------------- the Windows tests

@pytest.fixture
def small_suite(tmp_path):
    (tmp_path / 'tests').mkdir()
    (tmp_path / 'tests/__init__.py').write_text('')
    (tmp_path / 'tests/test_small.py').write_text('''import pytest


class TestLock:
    @pytest.mark.parametrize('value', ['a', 'b.c'])
    def test_waits(self, value):
        assert value

    @pytest.mark.skip
    def test_needs_posix(self):
        assert False


class TestLockOther:
    @pytest.mark.skip
    def test_needs_posix(self):
        assert False


def test_fails():
    assert False
''')
    return lambda *selected, left_out=(): run_windows_tests.main(
        ['-q', '-p', 'no:cacheprovider'], [f'tests/{name}' for name in selected],
        [f'tests/{name}' for name in left_out], tmp_path)


@pytest.mark.parametrize('selected,passes', [
    (['test_small.py::TestLock'], True),
    (['test_small.py::TestLock::test_waits'], True),
    (['test_small.py::TestLock::test_waits', 'test_small.py::TestLock'], True),
    (['test_small.py::test_fails'], False),
    # Renamed, or in a file that is not there.
    (['test_small.py::TestLock', 'test_small.py::TestLocks'], False),
    (['test_small.py::TestLock', 'test_small.py::TestLock::test_wait'], False),
    (['test_small.py::TestLock', 'test_gone.py'], False),
    # Skipped as a whole.
    (['test_small.py::TestLock', 'test_small.py::TestLockOther'], False),
    (['test_small.py::TestLock::test_waits', 'test_small.py::TestLock::test_needs_posix'], False),
])
def test_every_entry_of_the_windows_tests_has_to_run(small_suite, selected, passes):
    assert (small_suite(*selected) == 0) == passes


def test_a_windows_test_can_be_left_out_by_name(small_suite):
    assert small_suite('test_small.py', left_out=['test_small.py::test_fails']) == 0
    assert small_suite('test_small.py', left_out=['test_small.py::test_gone']) != 0


@needs_workflow
def test_windows_runs_the_installer_checks_with_both_shells_and_the_file_tests():
    jobs = _jobs()
    installer, files = jobs['windows-installer'], jobs['windows-files']
    assert sorted(installer['strategy']['matrix']['shell']) == ['powershell', 'pwsh']
    assert installer['defaults']['run']['shell'] == '${{ matrix.shell }}'
    assert not any('shell' in step for step in installer['steps'])  # one of its own would always be the same
    commands = '\n'.join(step.get('run', '') for step in installer['steps'])
    for check in ('installer_alias_check.ps1', 'installer_backup_check.ps1'):
        assert f'.\\tests\\{check}' in commands
    for job in (installer, files):
        assert job['runs-on'] == 'windows-latest'
        assert not any('continue-on-error' in part or 'if' in part for part in (job, *job['steps']))
    step, = [step['run'] for step in files['steps'] if 'run_windows_tests.py' in step.get('run', '')]
    assert '\nif ($LASTEXITCODE -ne 0) { throw' in step.split('run_windows_tests.py', 1)[1]
