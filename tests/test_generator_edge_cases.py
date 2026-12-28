"""Executable regressions for generator inputs, filesystem scope, and packaging."""

import ast
from pathlib import Path
import runpy
import subprocess
import sys
from unittest.mock import patch

import pytest

from scripts import create_package as generator
from scripts.launch_validator import validate_file
from tests.timing import cpu_clock

SCRIPT = Path(generator.__file__)


def generate(dest, *extra):
    return subprocess.run([sys.executable, str(SCRIPT), 'edge_bot', '--dest', str(dest), *extra],
                          capture_output=True, text=True, timeout=20)


@pytest.mark.parametrize('kind', ['cpp', 'python', 'interfaces', 'hardware_interface'])
@pytest.mark.parametrize('place', ['root', 'nested', 'dangling'])
def test_force_never_follows_package_symlinks(tmp_path, kind, place):
    dest = tmp_path / 'workspace'
    outside = tmp_path / 'outside'
    outside.mkdir()
    sentinel = outside / 'package.xml'
    sentinel.write_text('original user data', encoding='utf-8')
    dest.mkdir()
    package = dest / 'edge_bot'
    if place == 'root':
        package.symlink_to(outside, target_is_directory=True)
    else:
        package.mkdir()
        (package / 'package.xml').symlink_to(sentinel if place == 'nested' else outside / 'new.xml')
    before = sorted(str(p.relative_to(package)) for p in package.rglob('*'))
    result = generate(dest, '--type', kind, '--force')
    assert result.returncode != 0, result.stdout
    assert 'symlink' in result.stderr.lower()
    assert sentinel.read_text(encoding='utf-8') == 'original user data'
    assert not (outside / 'new.xml').exists()
    assert before == sorted(str(p.relative_to(package)) for p in package.rglob('*'))


@pytest.mark.parametrize('field,value', [('name', 'edge_bot\n'), ('email', 'dev@example.com\n'),
                                         ('maintainer', 'Dev\nraise RuntimeError("injected")')])
def test_invalid_metadata_rejected_before_writing(tmp_path, field, value):
    dest = tmp_path / 'not-created'
    args = [sys.executable, str(SCRIPT), value if field == 'name' else 'edge_bot',
            '--type', 'python', '--dest', str(dest)]
    if field == 'email':
        args += ['--maintainer-email', value]
    elif field == 'maintainer':
        args += ['--maintainer-name', value]
    result = subprocess.run(args, capture_output=True, text=True, timeout=20)
    assert result.returncode != 0
    assert not dest.exists()


@pytest.mark.parametrize('lifecycle', [False, True])
def test_python_installs_every_generated_launch(tmp_path, monkeypatch, lifecycle):
    extra = ['--type', 'python', '--robots', '2'] + (['--lifecycle'] if lifecycle else [])
    assert generate(tmp_path, *extra).returncode == 0
    package = tmp_path / 'edge_bot'
    monkeypatch.chdir(package)
    with patch('setuptools.setup') as setup:
        runpy.run_path(str(package / 'setup.py'), run_name='test_generated_setup')
    installed = dict(setup.call_args.kwargs['data_files'])['share/edge_bot/launch']
    assert set(installed) == {'launch/bringup.launch.py', 'launch/fleet.launch.py'}


def test_lifecycle_fleet_has_required_namespace_and_scoped_transitions():
    tree = ast.parse(generator._generate_fleet_launch('edge_bot', 2, lifecycle=True))
    calls = [item for item in ast.walk(tree) if isinstance(item, ast.Call)]
    lifecycle_nodes = [c for c in calls if isinstance(c.func, ast.Name) and c.func.id == 'LifecycleNode']
    assert len(lifecycle_nodes) == 2
    assert all(any(k.arg == 'namespace' for k in c.keywords) for c in lifecycle_nodes)
    changes = [c for c in calls if isinstance(c.func, ast.Name) and c.func.id == 'ChangeState']
    assert len(changes) == 4
    for change in changes:
        matcher = next(k.value for k in change.keywords if k.arg == 'lifecycle_node_matcher')
        assert isinstance(matcher, ast.Call) and matcher.func.id == 'matches_action'


@pytest.mark.parametrize('arguments,missing', [("package='p', executable='n'", True),
                                               ("package='p', executable='n', namespace=''", False),
                                               ("package='p', executable='n', **kwargs", False)])
def test_launch_validator_recognizes_required_lifecycle_namespace(tmp_path, arguments, missing):
    path = tmp_path / 'probe.launch.py'
    path.write_text('from launch_ros.actions import LifecycleNode\n'
                    'def generate_launch_description():\n'
                    f'    return LifecycleNode({arguments})\n', encoding='utf-8')
    findings = validate_file(str(path))
    assert any(i.severity == 'error' and "'namespace'" in i.message for i in findings) is missing


# --- --force and files of an earlier generation ---------------------------------

import hashlib  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402

FIXTURE = json.loads((Path(__file__).parent / 'fixtures' / 'create_package_v1.12.1.json').read_text(encoding='utf-8'))
ARGS = {
    'python': ['--type', 'python'],
    'python_robots2': ['--type', 'python', '--robots', '2'],
    'python_lifecycle': ['--type', 'python', '--lifecycle'],
    'python_lifecycle_robots2': ['--type', 'python', '--lifecycle', '--robots', '2'],
    'cpp': ['--type', 'cpp'],
    'cpp_lifecycle': ['--type', 'cpp', '--lifecycle'],
    'cpp_component': ['--type', 'cpp', '--component'],
    'cpp_robots2': ['--type', 'cpp', '--robots', '2'],
    'cpp_robots3': ['--type', 'cpp', '--robots', '3'],
    'cpp_sros2': ['--type', 'cpp', '--sros2'],
    'python_sros2': ['--type', 'python', '--sros2'],
    'interfaces': ['--type', 'interfaces'],
    'hw': ['--type', 'hardware_interface'],
}


def cli(dest, *extra, name='demo'):
    return subprocess.run([sys.executable, '-B', str(SCRIPT), name, '--dest', str(dest), *extra],
                          capture_output=True, text=True, timeout=60)


def _tree_state(pkg):
    """Path -> (kind, sha256, mode, mtime_ns) for everything under pkg, links not followed."""
    state = {}
    for root, dirs, files in os.walk(pkg, followlinks=False):
        for entry in dirs + files:
            path = Path(root) / entry
            info = path.lstat()
            digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
            state[path.relative_to(pkg).as_posix()] = (
                'dir' if path.is_dir() else 'file', digest, info.st_mode, info.st_mtime_ns)
    return state


def _paths(pkg):
    return {p.relative_to(pkg).as_posix() + ('/' if p.is_dir() else '') for p in pkg.rglob('*')}


def _listed(stderr):
    """Paths the refusal lists, directories with a trailing slash."""
    return {line.strip().split('  [')[0] for line in stderr.splitlines()
            if line.startswith('  ') and '  [' in line}


def _oracle(tmp_path, old, new, name='demo'):
    """Paths a fresh `old` generation has and a fresh `new` one lacks (files and leaf dirs)."""
    assert cli(tmp_path / 'oracle_old', *ARGS[old], name=name).returncode == 0
    assert cli(tmp_path / 'oracle_new', *ARGS[new], name=name).returncode == 0
    extra = _paths(tmp_path / 'oracle_old' / name) - _paths(tmp_path / 'oracle_new' / name)
    return {p for p in extra if not (p.endswith('/') and any(o != p and o.startswith(p) for o in extra))}


def _legacy_tree(pkg, key):
    """A tree with the paths release 1.12.1 wrote for a variant the CLI now rejects."""
    entry = FIXTURE['paths_only'][key]
    kind = entry['argv'][1]
    sink = generator._render_tree(pkg.name, kind, sros2='--sros2' in entry['argv'])
    assert sorted(sink.files) == entry['files'] and sorted(sink.dirs) == entry['dirs']
    generator._materialize(sink, pkg)


TRANSITIONS = [('python_robots2', 'python'), ('cpp_robots3', 'cpp'), ('cpp_sros2', 'cpp'),
               ('python_lifecycle_robots2', 'cpp'), ('cpp_sros2', 'interfaces'), ('hw', 'interfaces')]


@pytest.mark.parametrize('old,new', TRANSITIONS, ids=[f'{o}_to_{n}' for o, n in TRANSITIONS])
def test_force_refuses_stale_generated_files(tmp_path, old, new):
    assert cli(tmp_path / 'ws', *ARGS[old]).returncode == 0
    before = _tree_state(tmp_path / 'ws' / 'demo')
    result = cli(tmp_path / 'ws', *ARGS[new], '--force')
    assert result.returncode == 1, result.stderr
    assert 'Nothing was written' in result.stderr
    assert _listed(result.stderr) == _oracle(tmp_path, old, new)
    assert _tree_state(tmp_path / 'ws' / 'demo') == before


def _drop_empty_dirs(pkg):
    """The package as a git clone has it: git keeps no empty directory."""
    for root, dirs, files in os.walk(pkg, topdown=False):
        if Path(root) != pkg and not os.listdir(root):
            os.rmdir(root)


CLONED = TRANSITIONS + [('python_sros2', 'python'), ('interfaces', 'python')]


@pytest.mark.parametrize('old,new', CLONED, ids=[f'{o}_to_{n}' for o, n in CLONED])
def test_force_refuses_stale_files_of_a_cloned_package(tmp_path, old, new):
    assert cli(tmp_path / 'ws', *ARGS[old]).returncode == 0
    pkg = tmp_path / 'ws' / 'demo'
    _drop_empty_dirs(pkg)
    before = _tree_state(pkg)
    result = cli(tmp_path / 'ws', *ARGS[new], '--force')
    assert result.returncode == 1, result.stderr
    assert 'Nothing was written' in result.stderr
    # Every stale file, and the directories of the earlier generation that are still there.
    expected = {rel for rel in _oracle(tmp_path, old, new) if not rel.endswith('/') or (pkg / rel).is_dir()}
    assert expected and _listed(result.stderr) == expected
    assert _tree_state(pkg) == before


def _prepare(case, pkg):
    """An existing package directory for the in-process comparison."""
    if case == 'legacy_interfaces_sros2':
        _legacy_tree(pkg, 'interfaces_sros2')
        return ARGS['interfaces']
    if case == 'python_setup_py_is_a_directory':
        assert cli(pkg.parent, *ARGS['python']).returncode == 0
        (pkg / 'setup.py').unlink()
        (pkg / 'setup.py').mkdir()
        return ARGS['python']
    if case == 'edited_fleet_launch':
        assert cli(pkg.parent, *ARGS['python_robots2']).returncode == 0
        (pkg / 'launch' / 'fleet.launch.py').write_text('# edited\n', encoding='utf-8')
        return ARGS['python']
    old, new = case.split('_to_')
    assert cli(pkg.parent, *ARGS[old]).returncode == 0
    return ARGS[new]


IN_PROCESS = [f'{o}_to_{n}' for o, n in TRANSITIONS] + [
    'legacy_interfaces_sros2', 'python_setup_py_is_a_directory', 'edited_fleet_launch']


@pytest.mark.parametrize('case', IN_PROCESS)
def test_main_in_process_refuses_like_the_cli(tmp_path, capsys, case):
    """main(argv) gives the CLI's refusal byte for byte and writes nothing."""
    pkg = tmp_path / 'ws' / 'demo'
    args = _prepare(case, pkg)
    before = _tree_state(pkg)
    expected = cli(tmp_path / 'ws', *args, '--force')
    with pytest.raises(SystemExit) as exit_info:
        generator.main(['demo', '--dest', str(tmp_path / 'ws'), *args, '--force'])
    captured = capsys.readouterr()
    assert exit_info.value.code == expected.returncode == 1
    assert captured.err == expected.stderr and captured.out == ''
    assert _tree_state(pkg) == before


@pytest.mark.parametrize('extra', [
    ['--type', 'python', '--component'], ['--type', 'interfaces', '--lifecycle'],
    ['--type', 'hardware_interface', '--robots', '2'], ['--type', 'cpp', '--robots', '-1'],
    ['--type', 'interfaces', '--sros2'], ['--type', 'hardware_interface', '--sros2']])
def test_rejected_option_combinations_write_nothing(tmp_path, capsys, extra):
    expected = cli(tmp_path / 'cli', *extra)
    with pytest.raises(SystemExit) as exit_info:
        generator.main(['demo', '--dest', str(tmp_path / 'lib'), *extra])
    captured = capsys.readouterr()
    assert exit_info.value.code == expected.returncode == 2
    reason = generator._option_problem(extra[1], '--component' in extra, '--lifecycle' in extra,
                                       int(extra[extra.index('--robots') + 1]) if '--robots' in extra else 0,
                                       '--sros2' in extra)
    assert reason and captured.err.rstrip().endswith(f'error: {reason}')
    assert expected.stderr.rstrip().endswith(f'error: {reason}')
    assert not (tmp_path / 'lib').exists() and not (tmp_path / 'cli').exists()


def test_force_refuses_legacy_interfaces_sros2_tree(tmp_path):
    pkg = tmp_path / 'ws' / 'demo'
    _legacy_tree(pkg, 'interfaces_sros2')
    before = _tree_state(pkg)
    result = cli(tmp_path / 'ws', '--type', 'interfaces', '--force')
    assert result.returncode == 1, result.stderr
    assert _listed(result.stderr) == {'security/README.md', 'security/governance.xml',
                                      'security/policies.xml', 'security/enclaves/demo/'}
    legacy = [line for line in result.stderr.splitlines() if line.startswith('  security/')]
    assert all('the current CLI does not accept (--sros2 only applies' in line
               and 'generated by:' not in line for line in legacy)
    assert _tree_state(pkg) == before


def test_force_refusal_lists_every_stale_file(tmp_path):
    assert cli(tmp_path / 'ws', *ARGS['python_lifecycle_robots2']).returncode == 0
    result = cli(tmp_path / 'ws', *ARGS['cpp'], '--force')
    expected = _oracle(tmp_path, 'python_lifecycle_robots2', 'cpp')
    assert len(expected) == 10
    assert _listed(result.stderr) == expected


@pytest.mark.parametrize('kind,extra', [
    ('cpp', ['launch/sim.launch.py', 'notes/todo.txt', 'src/extra.cpp', 'demo/__init__.py',
             'config/controllers.yaml', 'msg/Status.msg']),
    ('python', ['msg/Status.msg', 'config/controllers.yaml', 'launch/sim.launch.py'])])
def test_force_keeps_user_files_and_shared_names(tmp_path, kind, extra):
    assert cli(tmp_path / 'ws', *ARGS[kind]).returncode == 0
    pkg = tmp_path / 'ws' / 'demo'
    for rel in extra:
        (pkg / rel).parent.mkdir(parents=True, exist_ok=True)
        (pkg / rel).write_text('user content\n', encoding='utf-8')
    before = {rel: state for rel, state in _tree_state(pkg).items() if rel in extra}
    result = cli(tmp_path / 'ws', *ARGS[kind], '--force')
    assert result.returncode == 0, result.stderr
    assert {rel: state for rel, state in _tree_state(pkg).items() if rel in extra} == before


def test_force_lists_an_edited_fleet_launch_without_touching_it(tmp_path):
    assert cli(tmp_path / 'ws', *ARGS['python_robots2']).returncode == 0
    fleet = tmp_path / 'ws' / 'demo' / 'launch' / 'fleet.launch.py'
    fleet.write_text(fleet.read_text(encoding='utf-8') + '# tuned\n', encoding='utf-8')
    before = _tree_state(tmp_path / 'ws' / 'demo')
    result = cli(tmp_path / 'ws', *ARGS['python'], '--force')
    assert result.returncode == 1
    assert any(line.startswith('  launch/fleet.launch.py  [cannot tell whether it was modified]')
               for line in result.stderr.splitlines())
    assert _tree_state(tmp_path / 'ws' / 'demo') == before


def test_force_refuses_a_hand_written_fleet_launch(tmp_path):
    # Documented limitation: a user file on a fully evidenced generator path
    # is refused like a generated one, and still never touched.
    assert cli(tmp_path / 'ws', *ARGS['python']).returncode == 0
    fleet = tmp_path / 'ws' / 'demo' / 'launch' / 'fleet.launch.py'
    fleet.write_text('# my own fleet\n', encoding='utf-8')
    result = cli(tmp_path / 'ws', *ARGS['python'], '--force')
    assert result.returncode == 1
    assert _listed(result.stderr) == {'launch/fleet.launch.py'}
    assert fleet.read_text(encoding='utf-8') == '# my own fleet\n'


@pytest.mark.parametrize('kind,collide', [('python', 'setup.py'), ('cpp', 'launch')])
def test_force_refuses_wrong_kind_collision_without_partial_write(tmp_path, kind, collide):
    assert cli(tmp_path / 'ws', *ARGS[kind]).returncode == 0
    pkg = tmp_path / 'ws' / 'demo'
    target = pkg / collide
    if target.is_dir():
        for child in sorted(target.rglob('*'), reverse=True):
            child.unlink()
        target.rmdir()
        target.write_text('not a directory\n', encoding='utf-8')
    else:
        target.unlink()
        target.mkdir()
    for path in pkg.rglob('*'):  # older than the run: a rewrite would change mtime_ns
        os.utime(path, ns=(1, 1))
    before = _tree_state(pkg)
    result = cli(tmp_path / 'ws', *ARGS[kind], '--force')
    assert result.returncode == 1
    assert 'Traceback' not in result.stderr
    assert any(line.startswith(f'  {collide}  [a ') for line in result.stderr.splitlines())
    assert _tree_state(pkg) == before


@pytest.mark.parametrize('old,new', [('cpp_component', 'python'), ('cpp_robots2', 'hw'),
                                     ('cpp_lifecycle', 'hw')])
def test_force_hints_name_a_valid_generating_command(tmp_path, old, new):
    assert cli(tmp_path / 'ws', *ARGS[old]).returncode == 0
    result = cli(tmp_path / 'ws', *ARGS[new], '--force')
    assert result.returncode == 1
    hinted = [line for line in result.stderr.splitlines() if 'generated by: ' in line]
    assert hinted
    for line in hinted:
        rel = line.strip().split('  [')[0]
        flags = line.split('generated by: ')[1].replace('--robots N', '--robots 2').split()
        options = dict(kind=flags[flags.index('--type') + 1], component='--component' in flags,
                       lifecycle='--lifecycle' in flags, robots=2 if '--robots' in flags else 0,
                       sros2='--sros2' in flags)
        assert generator._option_problem(**options) is None
        sink = generator._render_tree('demo', **options)
        assert rel.rstrip('/') in (sink.dirs if rel.endswith('/') else set(sink.files))


def test_force_with_a_name_release_1_12_1_accepted_lists_the_old_tree(tmp_path):
    entry = FIXTURE['legacy']['glob_python']
    assert cli(tmp_path / 'oracle', *entry['argv'], name='glob').returncode == 1  # refused now
    pkg = tmp_path / 'ws' / 'glob'
    generator._materialize(generator._render_tree('glob', 'python'), pkg)
    assert sorted(p.relative_to(pkg).as_posix() for p in pkg.rglob('*') if p.is_file()) == entry['files']
    result = cli(tmp_path / 'ws', '--type', 'cpp', '--force', name='glob')
    assert result.returncode == 1
    assert 'Traceback' not in result.stderr
    assert {'setup.py', 'setup.cfg', 'glob/__init__.py'} <= _listed(result.stderr)


@pytest.mark.parametrize('key', sorted(FIXTURE['golden']) + sorted(FIXTURE['paths_only']))
def test_release_1_12_1_trees_are_in_the_evidence_space(key):
    entry = FIXTURE['golden'].get(key) or FIXTURE['paths_only'][key]
    argv = entry['argv']
    combo = generator._Combo(argv[1], '--component' in argv, '--lifecycle' in argv,
                             1 if '--robots' in argv else 0, '--sros2' in argv)
    assert combo in generator._EVIDENCE
    sink = generator._render_tree('demo', combo.kind, component=combo.component, lifecycle=combo.lifecycle,
                                  robots=combo.robots, sros2=combo.sros2)
    assert sorted(sink.files) == sorted(entry['files'])
    assert sorted(sink.dirs) == entry['dirs']


@pytest.mark.parametrize('kind', ['cpp', 'python'])
@pytest.mark.parametrize('sros2', [False, True])
def test_written_paths_do_not_depend_on_the_robot_count(kind, sros2):
    shapes = {frozenset(generator._combo_paths(generator._render_tree('demo', kind, robots=n, sros2=sros2)))
              for n in range(1, 6)}
    assert len(shapes) == 1


@pytest.mark.no_cover
def test_render_touches_neither_disk_nor_output(monkeypatch, capsys):
    def refuse(*args, **kwargs):
        raise AssertionError('render wrote to disk')
    monkeypatch.setattr(Path, 'write_text', refuse)
    monkeypatch.setattr(Path, 'mkdir', refuse)
    used = cpu_clock()
    for combo in generator._EVIDENCE:
        generator._render_tree('demo', combo.kind, component=combo.component, lifecycle=combo.lifecycle,
                               robots=combo.robots, sros2=combo.sros2)
    assert used() < 1.0
    assert len(generator._EVIDENCE) == 64
    assert capsys.readouterr() == ('', '')


def test_only_the_write_helpers_touch_the_disk_and_nothing_deletes():
    tree = ast.parse(SCRIPT.read_text(encoding='utf-8'))
    owners = {}
    for function in ast.walk(tree):
        if isinstance(function, ast.FunctionDef):
            for node in ast.walk(function):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    owners.setdefault(node.func.attr, set()).add(function.name)
    assert owners.get('write_text') == {'_write'}
    assert owners.get('mkdir') == {'_mkdir', 'main'}
    for deleting in ('unlink', 'rmdir', 'rmtree', 'remove', 'rename', 'replace_file'):
        assert deleting not in owners


@pytest.mark.parametrize('args', [ARGS['python'], ARGS['python_lifecycle'],
                                  ['--type', 'python', '--lifecycle', '--robots', '2', '--sros2'],
                                  ARGS['cpp'], ['--type', 'cpp', '--component', '--robots', '2'],
                                  ['--type', 'cpp', '--component', '--robots', '2', '--sros2'],
                                  ARGS['interfaces'], ARGS['hw']])
def test_force_with_the_same_options_rewrites_the_same_bytes(tmp_path, args):
    assert cli(tmp_path / 'fresh', *args).returncode == 0
    assert cli(tmp_path / 'ws', *args).returncode == 0
    result = cli(tmp_path / 'ws', *args, '--force')
    assert result.returncode == 0, result.stderr
    assert _tree_state(tmp_path / 'ws' / 'demo').keys() == _tree_state(tmp_path / 'fresh' / 'demo').keys()
    assert ({k: v[1] for k, v in _tree_state(tmp_path / 'ws' / 'demo').items()}
            == {k: v[1] for k, v in _tree_state(tmp_path / 'fresh' / 'demo').items()})


@pytest.mark.parametrize('old,new', [
    (['--type', 'cpp', '--robots', '3'], ['--type', 'cpp', '--robots', '2']),
    (['--type', 'python'], ['--type', 'python', '--robots', '2']),
    (['--type', 'cpp', '--component'], ['--type', 'cpp']),
    (['--type', 'cpp'], ['--type', 'cpp', '--component']),
    (['--type', 'python', '--lifecycle'], ['--type', 'python']),
    (['--type', 'cpp'], ['--type', 'cpp', '--sros2'])])
def test_force_without_leftovers_regenerates(tmp_path, old, new):
    assert cli(tmp_path / 'fresh', *new).returncode == 0
    assert cli(tmp_path / 'ws', *old).returncode == 0
    result = cli(tmp_path / 'ws', *new, '--force')
    assert result.returncode == 0, result.stderr
    assert ({k: v[1] for k, v in _tree_state(tmp_path / 'ws' / 'demo').items()}
            == {k: v[1] for k, v in _tree_state(tmp_path / 'fresh' / 'demo').items()})


def test_force_succeeds_after_the_listed_paths_are_removed(tmp_path):
    assert cli(tmp_path / 'ws', *ARGS['python_robots2']).returncode == 0
    refused = cli(tmp_path / 'ws', *ARGS['python'], '--force')
    for rel in _listed(refused.stderr):
        (tmp_path / 'ws' / 'demo' / rel).unlink()
    assert cli(tmp_path / 'ws', *ARGS['python'], '--force').returncode == 0
    assert cli(tmp_path / 'fresh', *ARGS['python']).returncode == 0
    assert ({k: v[1] for k, v in _tree_state(tmp_path / 'ws' / 'demo').items()}
            == {k: v[1] for k, v in _tree_state(tmp_path / 'fresh' / 'demo').items()})
    params = (tmp_path / 'ws' / 'demo' / 'config' / 'params.yaml').read_text(encoding='utf-8')
    assert params.startswith('demo:')


@pytest.mark.parametrize('name,kind', [('namespace', 'python'), ('glob', 'cpp')])
def test_force_on_the_same_options_with_unusual_names(tmp_path, name, kind):
    assert cli(tmp_path, '--type', kind, name=name).returncode == 0
    result = cli(tmp_path, '--type', kind, '--force', name=name)
    assert result.returncode == 0, result.stderr
    assert 'Traceback' not in result.stderr
