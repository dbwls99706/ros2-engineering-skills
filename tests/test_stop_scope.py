"""Exercise candidate selection with real Git status and bounded fallback scans."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from tests.timing import cpu_clock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import skill_stop_hook as hook


def git(root, *args):
    return subprocess.run(
        ['git', '-C', str(root), '-c', 'commit.gpgsign=false', '-c', 'user.name=Test',
         '-c', 'user.email=test@example.invalid', *args],
        check=True, capture_output=True, text=True)


def no_walk(*args, **kwargs):
    pytest.fail('Git-scoped validation must not walk the workspace')


def test_doc_only_git_change_does_not_walk_or_validate_untouched_errors(
        tmp_path, monkeypatch, capsys):
    git(tmp_path, 'init', '-q')
    (tmp_path / 'broken.launch.py').write_text('not valid python !')
    git(tmp_path, 'add', '.')
    git(tmp_path, 'commit', '-qm', 'baseline')
    (tmp_path / 'notes.md').write_text('documentation change\n')
    monkeypatch.setattr(hook.os, 'walk', no_walk)
    monkeypatch.setattr(hook, '_resolve_workspace', lambda: str(tmp_path))
    monkeypatch.setattr(hook, '_resolve_log_path', lambda workspace: None)
    with pytest.raises(SystemExit) as result:
        hook.main()
    assert result.value.code == 0
    assert json.loads(capsys.readouterr().out)['issues'] == []


def test_package_subdirectory_keeps_modified_and_untracked_files_in_scope(
        tmp_path, monkeypatch):
    git(tmp_path, 'init', '-q')
    package = tmp_path / 'src/robot'
    package.mkdir(parents=True)
    tracked = package / 'robot.launch.py'
    deleted = package / 'deleted.launch.py'
    for path in (tracked, deleted, tmp_path / 'outside.launch.py'):
        path.write_text('baseline')
    git(tmp_path, 'add', '.')
    git(tmp_path, 'commit', '-qm', 'baseline')
    tracked.write_text('changed')
    deleted.unlink()
    (tmp_path / 'outside.launch.py').write_text('unrelated change')
    unusual = package / 'café node_launch.py'
    unusual.write_text('new')
    (package / 'package.xml').write_text('<package/>')
    (package / 'nav.yaml').write_text('node: {}')
    for directory in ['build', 'vendor', '.hidden', 'a/b/c/d/e/f/build']:
        ignored = package / directory
        ignored.mkdir(parents=True, exist_ok=True)
        (ignored / 'ignored.launch.py').write_text('ignored')
    monkeypatch.setattr(hook.os, 'walk', no_walk)
    launches, manifests, yaml_files = hook._validation_files(str(package))
    assert set(launches) == {str(tracked), str(unusual)}
    assert manifests == [str(package / 'package.xml')]
    assert yaml_files == [str(package / 'nav.yaml')]


def test_git_rename_checks_destination(tmp_path, monkeypatch):
    git(tmp_path, 'init', '-q')
    old = tmp_path / 'old.launch.py'
    old.write_text('old')
    git(tmp_path, 'add', '.')
    git(tmp_path, 'commit', '-qm', 'baseline')
    git(tmp_path, 'mv', old.name, 'new.launch.py')
    monkeypatch.setattr(hook.os, 'walk', no_walk)
    assert hook._validation_files(str(tmp_path))[0] == [str(tmp_path / 'new.launch.py')]


def test_unknown_git_state_scans_once_and_keeps_exclusions(tmp_path, monkeypatch):
    (tmp_path / 'robot.launch.py').write_text('new')
    (tmp_path / 'package.xml').write_text('<package/>')
    (tmp_path / 'config.yml').write_text('node: {}')
    (tmp_path / 'build').mkdir()
    (tmp_path / 'build/ignored.launch.py').write_text('ignored')
    monkeypatch.setattr(hook, '_git_touched_paths', lambda root: None)
    real_walk = os.walk
    roots = []

    def count_walk(root, **kwargs):
        roots.append(root)
        return real_walk(root, **kwargs)

    monkeypatch.setattr(hook.os, 'walk', count_walk)
    launches, manifests, yaml_files = hook._validation_files(str(tmp_path))
    assert launches == [str(tmp_path / 'robot.launch.py')]
    assert manifests == [str(tmp_path / 'package.xml')]
    assert yaml_files == [str(tmp_path / 'config.yml')]
    assert roots == [str(tmp_path)]


def test_candidate_links_cannot_escape_workspace(tmp_path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    target = tmp_path / 'outside.txt'
    target.write_text('outside')
    internal = workspace / 'inside.txt'
    internal.write_text('inside')
    try:
        (workspace / 'escape.launch.py').symlink_to(target)
        (workspace / 'alias.launch.py').symlink_to(internal)
    except OSError:
        pytest.skip('Symlinks unavailable')
    git(workspace, 'init', '-q')
    monkeypatch.setattr(hook.os, 'walk', no_walk)
    assert hook._validation_files(str(workspace))[0] == [str(workspace / 'alias.launch.py')]


def test_git_scope_query_never_rewrites_the_index(tmp_path):
    # A plain `git status` refreshes stat data and rewrites .git/index under
    # index.lock, racing any concurrent `git add`/`git commit` in the repo.
    git(tmp_path, 'init', '-q')
    tracked = tmp_path / 'robot.launch.py'
    tracked.write_text('baseline')
    git(tmp_path, 'add', '.')
    git(tmp_path, 'commit', '-qm', 'baseline')
    index = tmp_path / '.git' / 'index'
    before = index.read_bytes()
    stamp = os.stat(tracked).st_mtime_ns + 5_000_000_000
    os.utime(tracked, ns=(stamp, stamp))  # stat-dirty, content unchanged
    assert hook._git_touched_paths(str(tmp_path)) == set()
    assert index.read_bytes() == before


def _run_main(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(hook, '_resolve_workspace', lambda: str(tmp_path))
    monkeypatch.setattr(hook, '_resolve_log_path', lambda workspace: None)
    with pytest.raises(SystemExit) as result:
        hook.main()
    return result.value.code, json.loads(capsys.readouterr().out)


def test_large_point_list_yaml_is_not_parsed(tmp_path, monkeypatch):
    # A recorded point list is not a Nav2 parameter file; parsing 9 MB of it
    # with pure-Python PyYAML took the whole 12 s Stop budget at every turn.
    yaml = pytest.importorskip('yaml')
    big = tmp_path / 'route_points.yaml'
    big.write_text('points:\n' + '  - [1.0, 2.0, 3.0]\n' * 200000)

    def no_parse(*args, **kwargs):
        pytest.fail('a YAML file without any Nav2 marker must not be parsed')
    import source_encoding
    monkeypatch.setattr(source_encoding, 'load_yaml', no_parse)
    monkeypatch.setattr(yaml, 'safe_load_all', no_parse)
    assert hook.validate_nav2_yaml(str(big)) == []
    # the same file with a Nav2 marker is parsed, through the shared loader
    big.write_text('amcl:\n  ros__parameters: {}\n')
    with pytest.raises(pytest.fail.Exception):
        hook.validate_nav2_yaml(str(big))


def test_oversized_nav2_yaml_is_reported_as_skipped(tmp_path, monkeypatch, capsys):
    pytest.importorskip('yaml')
    git(tmp_path, 'init', '-q')
    (tmp_path / 'nav2_params.yaml').write_text(
        'amcl:\n  ros__parameters:\n    poses:\n' + '      - [1.0, 2.0]\n' * 80000)
    code, report = _run_main(tmp_path, monkeypatch, capsys)
    assert code == 0 and report['issues'] == []
    assert any('not parsed' in item for item in report['checks_skipped'])


def test_small_nav2_yaml_is_still_linted(tmp_path, monkeypatch, capsys):
    pytest.importorskip('yaml')
    git(tmp_path, 'init', '-q')
    (tmp_path / 'nav2_params.yaml').write_text('amcl:\n  ros__parameters: [unclosed\n')
    code, report = _run_main(tmp_path, monkeypatch, capsys)
    assert code == 1 and any('YAML syntax error' in i['message'] for i in report['issues'])
    assert report['checks_skipped'] == []


def test_non_utf8_files_do_not_abort_the_hook(tmp_path, monkeypatch, capsys):
    # One EUC-KR calibration file used to raise UnicodeDecodeError, so no
    # JSON was printed and every other finding was lost.
    pytest.importorskip('yaml')
    git(tmp_path, 'init', '-q')
    (tmp_path / 'camera.yaml').write_bytes(
        '# 카메라 보정\ncamera_name: front\n'.encode('cp949'))
    (tmp_path / 'nav2_params.yaml').write_bytes(
        '# 내비게이션\namcl:\n  ros__parameters:\n    x: 1\n'.encode('cp949'))
    (tmp_path / 'robot.launch.py').write_bytes(
        '# 로봇\nfrom launch import LaunchDescription\n'.encode('cp949'))
    code, report = _run_main(tmp_path, monkeypatch, capsys)
    assert code == 1
    files = sorted(i['file'] for i in report['issues'])
    assert files == sorted([str(tmp_path / 'robot.launch.py'), str(tmp_path / 'nav2_params.yaml')])
    assert any('encoding' in i['message'] for i in report['issues'])


# --- which files changed: every repository, every name (S5: A2-2, A2-4, A2-5) -------------------------------------

MANIFEST = '<?xml version="1.0"?>\n<package format="3">\n  <name>{name}</name>\n</package>\n'
BROKEN = 'from launch import LaunchDescription\ndef generate_launch_description(:\n'
GOOD = 'from launch import LaunchDescription\ndef generate_launch_description():\n    return LaunchDescription([])\n'


def package(root, name, launch=GOOD):
    """A package with one launch file; returns that file."""
    (root / 'launch').mkdir(parents=True)
    (root / 'package.xml').write_text(MANIFEST.format(name=name))
    (root / 'launch' / (name + '.launch.py')).write_text(launch)
    return root / 'launch' / (name + '.launch.py')


def committed(root):
    git(root, 'init', '-q')
    git(root, 'add', '-A')
    git(root, 'commit', '-qm', 'baseline')


def test_a_clean_clone_beside_the_edited_one_is_not_checked(tmp_path, monkeypatch, capsys):
    # A colcon workspace that is no repository, its packages separate clones (vcs import).
    edited = package(tmp_path / 'src' / 'demo', 'demo')
    package(tmp_path / 'src' / 'clean', 'clean', launch=BROKEN)
    committed(tmp_path / 'src' / 'demo')
    committed(tmp_path / 'src' / 'clean')
    edited.write_text(BROKEN)
    assert hook._validation_files(str(tmp_path))[0] == [str(edited)]
    code, report = _run_main(tmp_path, monkeypatch, capsys)
    assert code == 1 and [issue['file'] for issue in report['issues']] == [str(edited)]
    assert 'src/clean' not in json.dumps(report)


def test_a_workspace_with_no_repository_is_checked_whole(tmp_path):
    first = package(tmp_path / 'src' / 'demo', 'demo')
    assert hook._git_touched_paths(str(tmp_path)) is None
    assert hook._validation_files(str(tmp_path))[0] == [str(first)]


def test_a_change_in_a_submodule_is_checked(tmp_path):
    upstream = tmp_path / 'upstream'
    package(upstream, 'sub')
    committed(upstream)
    root = tmp_path / 'ws'
    root.mkdir()
    git(root, 'init', '-q')
    git(root, '-c', 'protocol.file.allow=always', 'submodule', 'add', '-q', str(upstream), 'src/sub')
    git(root, 'commit', '-qm', 'with a submodule')
    assert hook._git_touched_paths(str(root)) == set()  # a clean submodule adds nothing
    launch = root / 'src' / 'sub' / 'launch' / 'sub.launch.py'
    launch.write_text(BROKEN)
    assert hook._validation_files(str(root))[0] == [str(launch)]


@pytest.mark.parametrize('config,key', [
    ('.gitmodules', 'submodule.src/sub.ignore'), ('.git/config', 'diff.ignoreSubmodules')])
@pytest.mark.parametrize('ignored', ['untracked', 'dirty', 'all'])
def test_a_submodule_whose_changes_the_settings_hide_is_checked(tmp_path, config, key, ignored):
    # gitmodules(5) submodule.<name>.ignore and git-config(1) diff.ignoreSubmodules: `git status` leaves them out
    upstream = tmp_path / 'upstream'
    package(upstream, 'sub')
    committed(upstream)
    root = tmp_path / 'ws'
    root.mkdir()
    git(root, 'init', '-q')
    git(root, '-c', 'protocol.file.allow=always', 'submodule', 'add', '-q', str(upstream), 'src/sub')
    git(root, 'config', '-f', config, key, ignored)
    git(root, 'commit', '-qam', 'with a submodule')
    assert hook._git_touched_paths(str(root)) == set()
    new = root / 'src' / 'sub' / 'launch' / 'new.launch.py'
    new.write_text(BROKEN)
    assert hook._validation_files(str(root))[0] == [str(new)]


def test_a_repository_of_its_own_inside_the_work_tree_is_followed(tmp_path):
    git(tmp_path, 'init', '-q')
    (tmp_path / 'README').write_text('top\n')
    git(tmp_path, 'add', '-A')
    git(tmp_path, 'commit', '-qm', 'top')
    clone = tmp_path / 'src' / 'driver'
    edited = package(clone, 'driver')
    (clone / 'launch' / 'other.launch.py').write_text(GOOD)
    committed(clone)
    edited.write_text(BROKEN)
    assert hook._validation_files(str(tmp_path))[0] == [str(edited)]


def test_a_clone_under_an_ignored_directory_is_followed(tmp_path):
    git(tmp_path, 'init', '-q')
    (tmp_path / '.gitignore').write_text('src/\nbuild/\n')
    git(tmp_path, 'add', '-A')
    git(tmp_path, 'commit', '-qm', 'top')
    clone = tmp_path / 'src' / 'driver'
    launch = package(clone, 'driver')
    committed(clone)
    built = tmp_path / 'build' / 'copy'
    package(built, 'copy', launch=BROKEN)
    (tmp_path / 'build' / 'COLCON_IGNORE').write_text('')
    committed(built)
    (built / 'launch' / 'copy.launch.py').write_text(BROKEN + '# changed\n')
    launch.write_text(BROKEN)
    assert hook._validation_files(str(tmp_path))[0] == [str(launch)]


def _record(monkeypatch, root):
    """(directories below *root* walked, directories git was asked in) by the calls that follow."""
    walked, asked, walk, ask = [], [], os.walk, hook._git

    def recorded(top, **kwargs):
        for item in walk(top, **kwargs):
            walked.append(os.path.relpath(item[0], root))
            yield item
    monkeypatch.setattr(hook.os, 'walk', recorded)
    monkeypatch.setattr(hook, '_git', lambda args, cwd, *rest: (asked.append(cwd), ask(args, cwd, *rest))[1])
    return walked, asked


def test_no_repository_is_looked_for_where_no_file_is_checked(tmp_path, monkeypatch):
    git(tmp_path, 'init', '-q')
    (tmp_path / '.gitignore').write_text('build/\nnode_modules/\nsrc/\n')
    launch = package(tmp_path / 'src' / 'driver', 'driver', launch=BROKEN)  # a vcs import, ignored too
    git(tmp_path / 'src' / 'driver', 'init', '-q')
    for folder in ('build/_deps/lib-src', 'web/node_modules/lib', 'third_party/lib'):
        package(tmp_path / folder, 'lib', launch=BROKEN)
        git(tmp_path / folder, 'init', '-q')
    walked, asked = _record(monkeypatch, tmp_path)
    assert hook._validation_files(str(tmp_path))[0] == [str(launch)]
    # an ignored directory itself is opened, and nothing below one that no file is checked in
    assert sorted(walked) == ['build', 'src', os.path.join('src', 'driver'), os.path.join('web', 'node_modules')]
    assert set(asked) == {str(tmp_path), str(tmp_path / 'src' / 'driver')}


def test_a_workspace_inside_an_ignored_directory_is_looked_through_alone(tmp_path, monkeypatch):
    git(tmp_path, 'init', '-q')
    (tmp_path / '.gitignore').write_text('build/\n')
    for name in ('ws', 'other'):
        package(tmp_path / 'build' / name / 'src' / 'driver', 'driver', launch=BROKEN)
        git(tmp_path / 'build' / name / 'src' / 'driver', 'init', '-q')
    ws = tmp_path / 'build' / 'ws'
    walked, _asked = _record(monkeypatch, ws)
    assert hook._validation_files(str(ws))[0] == [str(ws / 'src' / 'driver' / 'launch' / 'driver.launch.py')]
    assert walked == ['.', 'src', os.path.join('src', 'driver')]


@pytest.fixture
def two_trees(tmp_path):
    """A repository that ignores src/ and a linked worktree of it: {name: directory}."""
    main, tree = tmp_path / 'main', tmp_path / 'tree'
    main.mkdir()
    (main / '.gitignore').write_text('src/\n')
    committed(main)
    git(main, 'worktree', 'add', '-q', str(tree))
    return {'main': main, 'linked': tree}


def git_names(monkeypatch, top, *names):
    """Set those of the variables Git sets for a hook in the repository of *top*."""
    where = git(top, 'rev-parse', '--absolute-git-dir').stdout.strip()
    values = {'GIT_DIR': where, 'GIT_WORK_TREE': str(top), 'GIT_INDEX_FILE': os.path.join(where, 'index'),
              'GIT_COMMON_DIR': str(top.parent / 'main' / '.git'), 'GIT_PREFIX': ''}
    for name in names:
        monkeypatch.setenv(name, values[name])


LOCATIONS = [(), ('GIT_DIR',), ('GIT_DIR', 'GIT_WORK_TREE'), ('GIT_DIR', 'GIT_INDEX_FILE', 'GIT_PREFIX'),
             ('GIT_DIR', 'GIT_COMMON_DIR', 'GIT_WORK_TREE')]


@pytest.mark.parametrize('names', LOCATIONS, ids='+'.join)
@pytest.mark.parametrize('kind', ['main', 'linked'])
def test_a_nested_repository_is_asked_as_the_repository_it_is(two_trees, monkeypatch, capsys, kind, names):
    top = two_trees[kind]
    changed = package(top / 'src' / 'robot', 'robot')
    (top / 'src' / 'robot' / '.gitignore').write_text('*.launch.py\n')
    git(top / 'src' / 'robot', 'init', '-q')
    git(top / 'src' / 'robot', 'add', '-f', '.')  # tracked, and matched by .gitignore as well
    git(top / 'src' / 'robot', 'commit', '-qm', 'baseline')
    package(top / 'src' / 'clean', 'clean', launch=BROKEN)  # an old error that is committed
    committed(top / 'src' / 'clean')
    git_names(monkeypatch, top, *names)
    before = dict(os.environ)
    assert _run_main(top, monkeypatch, capsys)[1]['issues'] == []
    changed.write_text(BROKEN)
    code, report = _run_main(top, monkeypatch, capsys)
    assert code == 1 and [issue['file'] for issue in report['issues']] == [str(changed)]
    assert report['checks_skipped'] == [] and dict(os.environ) == before


@pytest.mark.parametrize('names', LOCATIONS, ids='+'.join)
def test_a_submodule_is_asked_as_the_repository_it_is(tmp_path, monkeypatch, capsys, names):
    package(tmp_path / 'upstream', 'sub')
    package(tmp_path / 'upstream' / 'old', 'old', launch=BROKEN)
    committed(tmp_path / 'upstream')
    root = tmp_path / 'main'
    root.mkdir()
    git(root, 'init', '-q')
    git(root, '-c', 'protocol.file.allow=always', 'submodule', 'add', '-q', str(tmp_path / 'upstream'), 'src/sub')
    git(root, 'commit', '-qm', 'with a submodule')
    launch = root / 'src' / 'sub' / 'launch' / 'sub.launch.py'
    launch.write_text(BROKEN)
    git_names(monkeypatch, root, *names)
    code, report = _run_main(root, monkeypatch, capsys)
    assert code == 1 and [issue['file'] for issue in report['issues']] == [str(launch)]
    assert report['checks_skipped'] == []


def test_a_hook_that_git_runs_in_a_linked_worktree_finds_the_change_in_a_clone(two_trees, tmp_path):
    top, out = two_trees['linked'], tmp_path / 'out'
    launch = package(top / 'src' / 'robot', 'robot')
    committed(top / 'src' / 'robot')
    launch.write_text(BROKEN)
    script = two_trees['main'] / '.git' / 'hooks' / 'post-checkout'
    script.parent.mkdir(exist_ok=True)
    script.write_text('#!/bin/sh\nprintf %%s "$GIT_DIR" > "%s.dir"\n"%s" -B "%s" < /dev/null > "%s"\n' % (
        out, sys.executable, hook.__file__, out))
    script.chmod(0o755)
    env = {key: value for key, value in os.environ.items() if key not in ('SKILL_WORKSPACE', 'CLAUDE_PROJECT_DIR')}
    subprocess.run(['git', '-c', 'core.hooksPath=' + str(script.parent), 'checkout', '-q', '-b', 'other'],
                   cwd=top, env=env, capture_output=True, timeout=60)
    assert Path(str(out) + '.dir').read_text()  # Git did name its repository
    report = json.loads(out.read_text())
    assert [issue['file'] for issue in report['issues']] == [str(launch)] and report['checks_skipped'] == []


def test_a_clone_as_the_workspace_is_asked_as_itself_beside_the_variables_of_the_repository_around_it(
        two_trees, monkeypatch, capsys):
    top = two_trees['main']
    launch = package(top / 'src' / 'robot', 'robot')
    committed(top / 'src' / 'robot')
    launch.write_text(BROKEN)
    git_names(monkeypatch, top, 'GIT_DIR', 'GIT_WORK_TREE')
    code, report = _run_main(top / 'src' / 'robot', monkeypatch, capsys)
    assert code == 1 and [issue['file'] for issue in report['issues']] == [str(launch)]
    assert report['checks_skipped'] == []


def test_the_workspace_itself_follows_git_dir(tmp_path, monkeypatch, capsys):
    # A work tree whose repository lies elsewhere, as for files kept with `git --git-dir`.
    ws = tmp_path / 'ws'
    launch = package(ws / 'robot', 'robot')
    package(ws / 'clean', 'clean', launch=BROKEN)
    committed(ws)
    (ws / '.git').rename(tmp_path / 'elsewhere.git')
    launch.write_text(BROKEN)
    monkeypatch.setenv('GIT_DIR', str(tmp_path / 'elsewhere.git'))
    monkeypatch.setenv('GIT_WORK_TREE', str(ws))
    code, report = _run_main(ws, monkeypatch, capsys)
    assert code == 1 and [issue['file'] for issue in report['issues']] == [str(launch)]
    assert report['checks_skipped'] == []


def test_a_nested_repository_keeps_the_settings_of_the_user(two_trees, monkeypatch):
    top, given, run = two_trees['main'], {}, subprocess.run
    package(top / 'src' / 'robot', 'robot')
    committed(top / 'src' / 'robot')
    git_names(monkeypatch, top, 'GIT_DIR')
    settings = {'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'safe.directory', 'GIT_CONFIG_VALUE_0': '*',
                'GIT_CEILING_DIRECTORIES': '/nowhere'}
    for name, value in settings.items():
        monkeypatch.setenv(name, value)

    def record(args, **kwargs):
        given[args[args.index('-C') + 1]] = kwargs['env']
        return run(args, **kwargs)
    monkeypatch.setattr(hook.subprocess, 'run', record)
    hook._git_touched_paths(str(top))
    outer, inner = given[str(top)], given[str(top / 'src' / 'robot')]
    assert 'GIT_DIR' in outer and 'GIT_DIR' not in inner
    assert {name: inner.get(name) for name in settings} == settings


def test_git_that_cannot_answer_in_time_leaves_a_note(tmp_path, monkeypatch):
    package(tmp_path / 'src' / 'demo', 'demo')
    committed(tmp_path)

    def slow(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], kwargs.get('timeout', 0))
    monkeypatch.setattr(hook.subprocess, 'run', slow)
    notes = []
    launches = hook._validation_files(str(tmp_path), notes, hook.time.monotonic() + 1)[0]
    assert notes == ['time limit reached: the changed files were not listed; files were checked whether changed or not']
    assert launches == [str(tmp_path / 'src' / 'demo' / 'launch' / 'demo.launch.py')]


@pytest.mark.skipif(os.name == 'nt', reason='a POSIX shell script stands in for git')
def test_git_that_uses_up_its_time_still_leaves_the_files_checked(tmp_path, monkeypatch, capsys):
    # subprocess.run raises TimeoutExpired only once the timeout has passed, so the Git listing's time is then over
    launch = package(tmp_path / 'ws' / 'src' / 'demo', 'demo', launch=BROKEN)
    (tmp_path / 'bin').mkdir()
    (tmp_path / 'bin' / 'git').write_text('#!/bin/sh\nexec sleep 30\n')
    (tmp_path / 'bin' / 'git').chmod(0o755)
    monkeypatch.setenv('PATH', str(tmp_path / 'bin') + os.pathsep + os.environ.get('PATH', ''))
    monkeypatch.setattr(hook, '_GIT_SECONDS', 0.5)
    started = hook.time.monotonic()
    code, report = _run_main(tmp_path / 'ws', monkeypatch, capsys)
    assert hook.time.monotonic() - started < hook._STOP_SECONDS
    assert code == 1 and [issue['file'] for issue in report['issues'] if issue['severity'] == 'error'] == [str(launch)]
    assert report['checks_skipped'] == [
        'time limit reached: the changed files were not listed; files were checked whether changed or not']


@pytest.mark.skipif(os.name == 'nt', reason='a POSIX shell script stands in for git')
@pytest.mark.parametrize('ignore,clones,late', [
    (None, 1, '{ws}/src/demo0 were not listed; its files were checked whether changed or not'),
    (None, 40, 'repositories below {ws} were not listed; their files were checked whether changed or not'),
    ('', 0, '{ws} were not listed; files were checked whether changed or not'),
    ('*.log\n', 3, 'repositories below {ws} were not listed; their files were checked whether changed or not'),
    ('src/\n', 3, 'repositories below {ws} were not listed; their files were checked whether changed or not'),
    ('src/*/\n', 3, 'repositories below {ws} were not listed; their files were checked whether changed or not'),
], ids=['a clone', 'forty clones', 'the root', 'clones in a repository', 'clones in an ignored src', 'ignored clones'])
def test_a_git_status_that_does_not_end_in_time_leaves_the_files_checked(
        tmp_path, monkeypatch, capsys, ignore, clones, late):
    # A large work tree on a slow disk: `git rev-parse` answers at once, `git status` does not.
    # *ignore* None: the workspace is no repository. The root answers when there are clones in it.
    ws = tmp_path / 'ws'
    broken = [package(ws / 'src' / ('demo%d' % n), 'demo%d' % n, launch=BROKEN) for n in range(clones or 1)]
    for launch in broken if clones else ():
        git(launch.parents[1], 'init', '-q')
    if ignore is not None:
        (ws / '.gitignore').write_text(ignore)
        git(ws, 'init', '-q')
    (tmp_path / 'bin').mkdir()
    (tmp_path / 'bin' / 'git').write_text(  # called as: git --no-optional-locks -C DIRECTORY COMMAND ...
        '#!/bin/sh\ncase "$4 $3" in "status %s") ;; "status "*) exec sleep 30;; esac\nexec "%s" "$@"\n'
        % (ws if clones else '-', shutil.which('git')))
    (tmp_path / 'bin' / 'git').chmod(0o755)
    monkeypatch.setenv('PATH', str(tmp_path / 'bin') + os.pathsep + os.environ.get('PATH', ''))
    monkeypatch.setattr(hook, '_GIT_SECONDS', 1.0)
    started = hook.time.monotonic()
    code, report = _run_main(ws, monkeypatch, capsys)
    assert hook.time.monotonic() - started < hook._STOP_SECONDS
    errors = [issue['file'] for issue in report['issues'] if issue['severity'] == 'error']
    assert code == 1 and sorted(errors) == sorted(str(launch) for launch in broken)
    assert report['checks_skipped'] == ['time limit reached: the changes in ' + late.format(ws=ws)]


def test_the_repositories_no_time_was_left_for_are_named(tmp_path, monkeypatch):
    for name in ('one', 'two', 'three'):
        package(tmp_path / 'src' / name, name)
        committed(tmp_path / 'src' / name)
    run, walk, walked = subprocess.run, hook._walk_files, []

    def no_status(args, **kwargs):
        if 'status' in args:
            raise subprocess.TimeoutExpired(args, kwargs.get('timeout', 0))
        return run(args, **kwargs)

    def walk_two(folder, listing, repositories=None):
        if repositories is None:
            walked.append(folder)
            if len(walked) == 2:
                listing.deadline = hook.time.monotonic()  # the time runs out as this walk starts
        return walk(folder, listing, repositories)
    monkeypatch.setattr(hook.subprocess, 'run', no_status)
    monkeypatch.setattr(hook, '_walk_files', walk_two)
    notes = []
    touched = hook._git_touched_paths(str(tmp_path), notes)
    first, second = [os.path.relpath(folder, tmp_path) for folder in walked]
    third, = {os.path.join('src', name) for name in ('one', 'two', 'three')} - {first, second}
    assert sorted(touched) == sorted(str(path) for path in (tmp_path / first).rglob('*')
                                     if path.is_file() and '.git' not in path.parts)
    assert notes == ['time limit reached: files below %s were not all listed' % (tmp_path / second),
                     'time limit reached: the changes in repositories below %s were not listed; their files were '
                     'checked whether changed or not, but not all of those in %s, %s' % (tmp_path, second, third)]


def _clock(monkeypatch):
    """The hook's clock, which only the test moves: clock[0]."""
    clock = [0.0]
    monkeypatch.setattr(hook, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    return clock


def test_a_scan_that_takes_all_its_time_leaves_some_to_check_what_it_found(tmp_path, monkeypatch, capsys):
    (tmp_path / 'demo.launch.py').write_text(BROKEN)
    for n in range(12):
        (tmp_path / ('d%d' % n)).mkdir()
    clock, walk = _clock(monkeypatch), os.walk

    def slow_walk(top, **kwargs):
        for item in walk(top, **kwargs):
            clock[0] += 1.0
            yield item
    monkeypatch.setattr(hook, '_git_touched_paths', lambda *args: None)
    monkeypatch.setattr(hook.os, 'walk', slow_walk)
    code, report = _run_main(tmp_path, monkeypatch, capsys)
    assert code == 1 and [issue['file'] for issue in report['issues']] == [str(tmp_path / 'demo.launch.py')]
    assert len(report['checks_skipped']) == 1 and 'were not all listed' in report['checks_skipped'][0]


def test_only_files_a_check_reads_are_looked_up(tmp_path, monkeypatch):
    package(tmp_path / 'src' / 'demo', 'demo')
    for name in ('nav.yaml', 'node.cpp', 'README', 'my_package.xml'):
        (tmp_path / 'src' / 'demo' / name).write_text('x: 1\n')
    looked_up, isfile = [], os.path.isfile
    monkeypatch.setattr(hook.os.path, 'isfile',
                        lambda path: (looked_up.append(os.path.basename(path)), isfile(path))[1])
    selected = hook._validation_files(str(tmp_path))
    monkeypatch.undo()
    assert [len(files) for files in selected] == [1, 1, 1]
    assert 'node.cpp' not in looked_up and 'README' not in looked_up  # a scan may list every file of a workspace


def _directory_lookups(monkeypatch, clock=None):
    """The paths asked whether they are a directory; with *clock* each answer takes a second, as on a slow disk."""
    isdir, asked = os.path.isdir, []

    def ask(path):
        asked.append(str(path))
        if clock is not None:
            clock[0] += 1.0
        return isdir(path)
    monkeypatch.setattr(hook.os.path, 'isdir', ask)
    return asked


def test_an_untracked_file_is_not_asked_whether_it_is_a_directory(tmp_path, monkeypatch, capsys):
    # A build tree nobody ignores is thousands of untracked files. Git ends the name of an untracked directory with
    # a slash (git-status(1), --untracked-files=all: only a repository of its own is one).
    launch = package(tmp_path / 'src' / 'demo', 'demo')
    committed(tmp_path)
    launch.write_text(BROKEN)
    clone = package(tmp_path / 'src' / 'driver', 'driver', launch=BROKEN)
    git(tmp_path / 'src' / 'driver', 'init', '-q')
    (tmp_path / 'build').mkdir()
    for n in range(20):
        (tmp_path / 'build' / ('f%d.o' % n)).write_text('')
    asked = _directory_lookups(monkeypatch)
    code, report = _run_main(tmp_path, monkeypatch, capsys)
    monkeypatch.undo()
    assert [path for path in asked if os.path.join('build', 'f') in path] == []
    assert code == 1 and [issue['file'] for issue in report['issues'] if issue['file'].endswith('.py')] == [
        str(launch), str(clone)]


def test_a_record_loop_that_takes_all_its_time_keeps_the_records_it_read(tmp_path, monkeypatch, capsys):
    # Every tracked file changed (a mode or line-ending change): each may be a submodule, so each is looked up.
    for n in range(12):
        (tmp_path / ('data%02d.txt' % n)).write_text('')
    launch = package(tmp_path / 'src' / 'demo', 'demo')
    committed(tmp_path)
    for n in range(12):
        (tmp_path / ('data%02d.txt' % n)).write_text('changed')
    launch.write_text(BROKEN)
    asked = _directory_lookups(monkeypatch, _clock(monkeypatch))
    code, report = _run_main(tmp_path, monkeypatch, capsys)
    monkeypatch.undo()
    assert len([path for path in asked if 'data' in os.path.basename(path)]) == 6  # the seconds Git has
    assert code == 1 and [issue['file'] for issue in report['issues']] == [str(launch)]
    assert report['checks_skipped'] == ['time limit reached: repositories in %s were not all looked for' % tmp_path]


def test_the_tracked_files_are_checked_before_the_untracked_ones(tmp_path, monkeypatch, capsys):
    pytest.importorskip('yaml')
    params = tmp_path / 'src' / 'nav2_params.yaml'
    params.parent.mkdir()
    params.write_text('amcl: {}\n')
    committed(tmp_path)
    params.write_text('amcl: [\n')
    for n in range(12):  # sorted first, and launch files are the first kind to be checked
        (tmp_path / ('demo%02d.launch.py' % n)).write_text(BROKEN)
    _slow_lookup(monkeypatch, _clock(monkeypatch), 1.0)
    code, report = _run_main(tmp_path, monkeypatch, capsys)
    assert code == 1 and report['issues'][0]['file'] == str(params) and len(report['issues']) == 8
    assert report['checks_skipped'] == ['time limit reached: 5 changed files were not checked']


def _slow_lookup(monkeypatch, clock, seconds):
    """The first look at each file takes *seconds*, as on a network file system; the files looked at so far."""
    isfile, seen = os.path.isfile, []

    def slow(path):
        if isfile(path) and path not in seen:
            clock[0] += seconds
            seen.append(path)
        return isfile(path)
    monkeypatch.setattr(hook.os.path, 'isfile', slow)
    return seen


@pytest.mark.parametrize('step,checked', [('lookup', 2), ('scope', 3)])
def test_no_file_is_read_once_the_time_is_over(tmp_path, monkeypatch, capsys, step, checked):
    git(tmp_path, 'init', '-q')
    for n in range(5):
        (tmp_path / ('demo%d.launch.py' % n)).write_text(BROKEN)
    clock, read, in_scope = _clock(monkeypatch), [], hook._launch_file_in_scope

    def slow(path, root):
        clock[0] += 4.0
        read.append(path)
        return in_scope(path, root)
    if step == 'lookup':
        read = _slow_lookup(monkeypatch, clock, 4.0)
    else:
        monkeypatch.setattr(hook, '_launch_file_in_scope', slow)
    code, report = _run_main(tmp_path, monkeypatch, capsys)
    read_then = len(read)
    monkeypatch.undo()
    assert read_then == 3  # at 0, 4 and 8 seconds of 9
    assert code == 1 and len(report['issues']) == checked  # each file is checked before the next is read
    assert report['checks_skipped'] == ['time limit reached: %d changed files were not checked' % (5 - checked)]


def _late_git(monkeypatch, clock, *names):
    """`git status` takes nearly all of the Git time (6 of the 9 seconds) in vain in the repositories called *names*."""
    run = subprocess.run

    def ask(args, **kwargs):
        if 'status' in args and os.path.basename(args[args.index('-C') + 1]) in names:
            clock[0] = 5.9
            raise subprocess.TimeoutExpired(args, kwargs.get('timeout', 0))
        return run(args, **dict(kwargs, timeout=None))  # the others answer, also when asked later
    monkeypatch.setattr(hook.subprocess, 'run', ask)


@pytest.mark.parametrize('nested', [False, True], ids=['clones', 'a clone in the repository'])
@pytest.mark.parametrize('step', ['lookup', 'check'])
def test_the_files_git_listed_are_checked_before_a_late_repository_is_walked(
        tmp_path, monkeypatch, capsys, step, nested):
    # deps has not changed, sorts first and holds more files than the time left is enough for.
    pytest.importorskip('yaml')
    ws = tmp_path / 'ws'
    mine, deps = ws / 'robot', ws / 'deps'
    launch = package(mine, 'robot')
    committed(ws if nested else mine)
    for n in range(30):
        package(deps / ('lib%d' % n), 'lib%d' % n)
        (deps / ('lib%d' % n) / 'nav2_params.yaml').write_text('amcl: {}\n')
    committed(deps)
    broken = [launch, mine / 'package.xml', mine / 'nav2_params.yaml']
    launch.write_text(BROKEN)
    (mine / 'package.xml').write_text('<package format="3">\n  <depend>rclpy</depend>\n</package>\n')  # no name
    (mine / 'nav2_params.yaml').write_text('amcl: [\n')
    clock = _clock(monkeypatch)
    _late_git(monkeypatch, clock, 'deps')
    if step == 'lookup':
        _slow_lookup(monkeypatch, clock, 0.6)
    else:
        for name in ('validate_launch_file_syntax', 'validate_package_xml', 'validate_nav2_yaml'):
            monkeypatch.setattr(hook, name, lambda path, real=getattr(hook, name): (
                clock.__setitem__(0, clock[0] + 0.6), real(path))[1])
    code, report = _run_main(ws, monkeypatch, capsys)
    errors = [issue['file'] for issue in report['issues'] if issue['severity'] == 'error']
    assert code == 1 and errors == [str(path) for path in broken]
    assert report['checks_skipped'][0] == 'time limit reached: the changes in %s were not listed' % deps  # and no more
    assert len(report['checks_skipped']) == 2 and report['checks_skipped'][1].endswith(' files were not checked')
    assert 'changed' not in report['checks_skipped'][1]


@pytest.mark.parametrize('seconds,note,unchecked', [
    (0.1, '; their files were checked whether changed or not', 0),
    (0.4, '; their files were checked whether changed or not, but not all of those in {0}, {2}', 2),
    (2.0, '; not all files were checked in {0}, {1}, {2}', 8),
])
def test_the_late_repositories_whose_files_were_not_all_checked_are_named(
        tmp_path, monkeypatch, capsys, seconds, note, unchecked):
    pytest.importorskip('yaml')
    for name in ('one', 'two', 'three'):
        package(tmp_path / 'src' / name, name)
        (tmp_path / 'src' / name / 'params.yaml').write_text('node: {}\n')
    order = next(os.walk(tmp_path / 'src'))[1]
    for n in range(5):  # the files of the largest repository come last
        (tmp_path / 'src' / order[0] / ('node%d.cpp' % n)).write_text('')
    for name in order:
        committed(tmp_path / 'src' / name)
    clock = _clock(monkeypatch)
    _late_git(monkeypatch, clock, *order)
    _slow_lookup(monkeypatch, clock, seconds)
    skipped = _run_main(tmp_path, monkeypatch, capsys)[1]['checks_skipped']
    assert skipped[0] == 'time limit reached: the changes in repositories below %s were not listed' % tmp_path + (
        note.format(*[os.path.join('src', name) for name in order]))
    assert skipped[1:] == ['time limit reached: %d files were not checked' % unchecked] * bool(unchecked)


def test_a_scan_whose_files_were_not_all_checked_does_not_say_that_they_were(tmp_path, monkeypatch, capsys):
    ws = tmp_path / 'ws'
    for n in range(5):
        package(ws / ('demo%d' % n), 'demo%d' % n, launch=BROKEN)
    git(ws, 'init', '-q')
    clock = _clock(monkeypatch)
    _late_git(monkeypatch, clock, 'ws')
    _slow_lookup(monkeypatch, clock, 0.7)
    code, report = _run_main(ws, monkeypatch, capsys)
    assert code == 1 and len([issue for issue in report['issues'] if issue['severity'] == 'error']) == 2
    assert report['checks_skipped'] == ['time limit reached: the changes in %s were not listed' % ws,
                                        'time limit reached: 8 files were not checked']


def test_a_scan_that_also_runs_out_of_time_does_not_say_that_files_were_checked(tmp_path, monkeypatch):
    package(tmp_path / 'src' / 'demo', 'demo', launch=BROKEN)
    committed(tmp_path)

    def slow(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], kwargs.get('timeout', 0))
    monkeypatch.setattr(hook.subprocess, 'run', slow)
    notes, now = [], hook.time.monotonic()
    assert hook._validation_files(str(tmp_path), notes, now + 1, now) == ([], [], [])  # no file was listed
    assert notes == ['time limit reached: the changed files were not listed',
                     'time limit reached: files below %s were not all listed' % os.path.realpath(tmp_path)]


@pytest.mark.parametrize('late', [False, True])
def test_a_nested_repository_whose_files_were_walked_says_whether_they_all_were(tmp_path, monkeypatch, late):
    clone = tmp_path / 'src' / 'driver'
    package(clone, 'driver')
    committed(clone)
    (clone / '.git' / 'index').write_bytes(b'garbage')  # git cannot list its changes: its files are walked
    walk = hook._walk_files

    def walked(folder, listing, repositories=None):
        if late and folder == str(clone):
            listing.deadline = hook.time.monotonic()  # the time runs out as this walk starts
        return walk(folder, listing, repositories)
    monkeypatch.setattr(hook, '_walk_files', walked)
    notes = []
    touched = hook._git_touched_paths(str(tmp_path), notes)
    if late:
        assert notes == ['time limit reached: files below %s were not all listed' % clone,
                         'changed files: git could not list the changes in %s' % clone]
    else:
        assert str(clone / 'launch' / 'driver.launch.py') in touched
        assert notes == ['changed files: git could not list the changes in %s; its files were checked whether '
                         'changed or not' % clone]


def _unreadable(root, count):
    """*count* clones below *root* whose changes Git cannot list, in the order a walk meets them."""
    for n in range(count):
        package(root / 'src' / ('demo%02d' % n), 'demo%02d' % n)
        committed(root / 'src' / ('demo%02d' % n))
        (root / 'src' / ('demo%02d' % n) / '.git' / 'index').write_bytes(b'garbage')
    return [os.path.join('src', name) for name in next(os.walk(root / 'src'))[1]]


@pytest.mark.parametrize('count,named', [(2, 2), (20, 20), (43, 40)])
def test_the_repositories_git_cannot_read_share_one_note(tmp_path, monkeypatch, capsys, count, named):
    # The adapter gives 12 notes at a Stop: one for each clone would put off the note on the file that was not checked.
    pytest.importorskip('yaml')
    names = _unreadable(tmp_path, count)
    params = tmp_path / names[0] / 'nav2_params.yaml'
    params.write_text('amcl:\n  ros__parameters:\n    use_x: !!bool maybe\n')
    skipped = _run_main(tmp_path, monkeypatch, capsys)[1]['checks_skipped']
    assert len(skipped) == 2
    first, second = skipped
    more = [] if count == named else ['%d more' % (count - named)]
    assert first == ('changed files: git could not list the changes in repositories below %s (%s); their files were '
                     'checked whether changed or not' % (tmp_path, ', '.join(names[:named] + more)))
    assert second.startswith('nav2_yaml: %s: ' % params)


def test_the_names_of_the_repositories_git_cannot_read_leave_room_in_a_note(tmp_path, monkeypatch, capsys):
    (tmp_path / 'src').mkdir()
    for n in range(20):
        name = 'a_vendor_driver_package_with_a_long_name_that_takes_room_%02d' % n
        package(tmp_path / 'src' / name, name)
        committed(tmp_path / 'src' / name)
        (tmp_path / 'src' / name / '.git' / 'index').write_bytes(b'garbage')
    skipped = _run_main(tmp_path, monkeypatch, capsys)[1]['checks_skipped']
    assert len(skipped) == 1 and '(' in skipped[0]
    listed = skipped[0][skipped[0].index('(') + 1:-len('); their files were checked whether changed or not')]
    assert len(listed) < 1050 and listed.endswith(', %d more' % (20 - listed.count('a_vendor')))


@pytest.mark.parametrize('seconds,unchecked', [(0.3, 0), (2.0, 8)])
def test_the_note_on_unreadable_repositories_says_whether_all_files_were_checked(
        tmp_path, monkeypatch, capsys, seconds, unchecked):
    names = _unreadable(tmp_path, 5)
    _slow_lookup(monkeypatch, _clock(monkeypatch), seconds)
    skipped = _run_main(tmp_path, monkeypatch, capsys)[1]['checks_skipped']
    assert skipped[0] == 'changed files: git could not list the changes in repositories below %s (%s); %s' % (
        tmp_path, ', '.join(names), 'not all of their files were checked' if unchecked else
        'their files were checked whether changed or not')
    assert skipped[1:] == ['time limit reached: %d files were not checked' % unchecked] * bool(unchecked)


def test_unreadable_repositories_no_time_is_left_for_leave_one_note_on_the_time(tmp_path, monkeypatch):
    names, walk = _unreadable(tmp_path, 4), hook._walk_files

    def walked(folder, listing, repositories=None):
        if repositories is None:
            listing.deadline = hook.time.monotonic()  # the time runs out as the first walk starts
        return walk(folder, listing, repositories)
    monkeypatch.setattr(hook, '_walk_files', walked)
    notes = []
    hook._git_touched_paths(str(tmp_path), notes)
    assert notes == ['time limit reached: files below %s were not all listed' % (tmp_path / names[0]),
                     'changed files: git could not list the changes in repositories below %s (%s); not all of their '
                     'files were checked' % (tmp_path, ', '.join(names))]


def test_a_repository_git_cannot_read_is_said(tmp_path):
    (tmp_path / '.git').write_text('gitdir: /nowhere/at/all\n')
    launch = package(tmp_path / 'src' / 'demo', 'demo')
    notes = []
    assert hook._git_touched_paths(str(tmp_path), notes) is None
    assert notes == ['changed files: git could not read the repository of %s; files were checked whether changed '
                     'or not' % tmp_path.resolve()]
    assert hook._validation_files(str(tmp_path))[0] == [str(launch)]


def test_a_work_tree_whose_changes_git_cannot_list_is_said(tmp_path, monkeypatch, capsys):
    untouched = package(tmp_path / 'src' / 'demo', 'demo', launch=BROKEN)
    committed(tmp_path)
    (tmp_path / '.git' / 'index').write_bytes(b'garbage')  # `git status`: index file smaller than expected
    notes = []
    assert hook._git_touched_paths(str(tmp_path), notes) is None
    assert notes == ['changed files: git could not list the changes in %s; files were checked whether changed '
                     'or not' % tmp_path.resolve()]
    code, report = _run_main(tmp_path, monkeypatch, capsys)
    errors = [issue['file'] for issue in report['issues'] if issue['severity'] == 'error']
    assert code == 1 and errors == [str(untouched)]  # committed and unchanged, but nothing told it apart
    assert report['checks_skipped'] == notes


@pytest.mark.parametrize('ignored', [False, True])
def test_a_repository_nested_deeper_than_the_limit_is_said(tmp_path, ignored):
    git(tmp_path, 'init', '-q')
    level = tmp_path
    for name in 'abcd':
        level = level / name
        level.mkdir()
        git(level, 'init', '-q')
    listed = package(level / 'four', 'four', launch=BROKEN)
    if ignored:
        (level / '.gitignore').write_text('imported/\n')
    deeper = level / ('imported' if ignored else '') / 'e'
    deeper.mkdir(parents=True)
    git(deeper, 'init', '-q')
    package(deeper / 'five', 'five', launch=BROKEN)
    notes = []
    touched = hook._git_touched_paths(str(tmp_path), notes)
    assert str(listed) in touched and not any(path.startswith(str(deeper)) for path in touched)
    assert notes == ['changed files: the repositories in %s were not listed: they are nested more than %d levels deep'
                     % (level.resolve(), hook._REPO_DEPTH)]


def test_the_whole_stop_check_ends_within_its_time(tmp_path, monkeypatch, capsys):
    for name in ('one', 'two'):
        package(tmp_path / 'src' / name, name)
    committed(tmp_path)
    for name in ('one', 'two'):
        (tmp_path / 'src' / name / 'launch' / (name + '.launch.py')).write_text(BROKEN)
    real = hook.validate_launch_file_syntax

    def slow(path):
        hook.time.sleep(3.2)  # past the whole check's time
        return real(path)
    monkeypatch.setattr(hook, '_STOP_SECONDS', 3.0)
    monkeypatch.setattr(hook, 'validate_launch_file_syntax', slow)
    code, report = _run_main(tmp_path, monkeypatch, capsys)
    assert code == 1 and len(report['issues']) == 1
    assert report['checks_skipped'] == ['time limit reached: 1 changed files were not checked']


@pytest.mark.skipif(os.sep != '/', reason='POSIX file names')
def test_a_name_that_is_not_utf8_is_reported_in_valid_json(tmp_path, monkeypatch, capsys):
    git(tmp_path, 'init', '-q')
    (tmp_path / 'package.xml').write_text(MANIFEST.format(name='demo'))
    (tmp_path / 'launch').mkdir()
    name = os.fsdecode(b'caf\xe9.launch.py')
    (tmp_path / 'launch' / name).write_text(BROKEN)
    code, report = _run_main(tmp_path, monkeypatch, capsys)
    issue, = [issue for issue in report['issues'] if issue['file'].endswith('.launch.py')]
    assert code == 1 and issue['file'] == str(tmp_path / 'launch' / 'caf\\xe9.launch.py')
    sys.path.insert(0, str(Path(hook.__file__).parent))
    import hook_contract
    sys.path.pop(0)
    assert hook_contract.from_display(issue['file']) == str(tmp_path / 'launch' / name)
    json.loads(json.dumps(report, ensure_ascii=False).encode('utf-8'))  # no lone surrogate anywhere


@pytest.mark.skipif(os.sep != '/', reason='POSIX file names')
def test_a_byte_and_its_escape_written_out_are_two_files(tmp_path, monkeypatch, capsys):
    git(tmp_path, 'init', '-q')
    (tmp_path / 'package.xml').write_text(MANIFEST.format(name='demo'))
    (tmp_path / 'launch').mkdir()
    byte, written = os.fsdecode(b'b\xe9.launch.py'), 'b\\xe9.launch.py'
    for name in (byte, written):
        (tmp_path / 'launch' / name).write_text(BROKEN)
    code, report = _run_main(tmp_path, monkeypatch, capsys)
    files = sorted(issue['file'] for issue in report['issues'] if issue['file'].endswith('.launch.py'))
    assert files == sorted(str(tmp_path / 'launch' / name) for name in ('b\\xe9.launch.py', 'b\\\\xe9.launch.py'))
    sys.path.insert(0, str(Path(hook.__file__).parent))
    import hook_contract
    sys.path.pop(0)
    assert sorted(hook_contract.from_display(file) for file in files) == sorted(
        str(tmp_path / 'launch' / name) for name in (byte, written))


# Git prints the path of a repository and one newline.

@pytest.mark.skipif(os.sep != '/', reason='POSIX file names')
@pytest.mark.parametrize('name', ['ws\n', 'ws\n\n', 'ws', 'ws ', 'w\ns'])
def test_a_repository_whose_name_ends_in_a_newline_is_checked(tmp_path, monkeypatch, capsys, name):
    root = tmp_path / name
    launch = package(root, 'demo')
    committed(root)
    launch.write_text(BROKEN)
    assert hook._git_touched_paths(str(root)) == {str(launch)}
    code, report = _run_main(root, monkeypatch, capsys)
    assert code == 1 and [issue['file'] for issue in report['issues']] == [str(launch)]
    assert report['checks_skipped'] == []


@pytest.mark.skipif(os.sep != '/', reason='POSIX file names')
@pytest.mark.parametrize('name', ['demo\n', 'demo'])
def test_a_nested_repository_whose_name_ends_in_a_newline_is_checked(tmp_path, name):
    launch = package(tmp_path / 'src' / name, 'demo')
    committed(tmp_path / 'src' / name)
    launch.write_text(BROKEN)
    assert hook._git_touched_paths(str(tmp_path)) == {str(launch)}


# --- a package.xml is checked when it is a ROS manifest (A2-7) ------------------------------------------------------

PECL_2 = ('<?xml version="1.0" encoding="UTF-8"?>\n'
          '<package packagerversion="1.10.13" version="2.0" xmlns="http://pear.php.net/dtd/package-2.0">\n'
          ' <name>apcu</name>\n <channel>pecl.php.net</channel>\n <summary>APCu</summary>\n</package>\n')
PEAR_1 = ('<?xml version="1.0" encoding="UTF-8"?>\n<package version="1.0">\n <name>Foo</name>\n'
          ' <summary>Foo</summary>\n <release><version>1.0</version></release>\n</package>\n')


@pytest.mark.parametrize('manifest', [PECL_2, PEAR_1], ids=['PECL 2.0', 'PEAR 1.0'])
def test_a_php_package_manifest_is_not_checked(tmp_path, monkeypatch, capsys, manifest):
    git(tmp_path, 'init', '-q')
    (tmp_path / 'ext').mkdir()
    (tmp_path / 'ext' / 'package.xml').write_text(manifest)
    code, report = _run_main(tmp_path, monkeypatch, capsys)
    assert code == 0 and report['issues'] == [] and report['checks_skipped'] == []


@pytest.mark.parametrize('namespace', ['', ' xmlns="http://example.org/package"'], ids=['plain', 'default namespace'])
def test_a_launch_file_of_a_package_is_checked_whatever_the_namespace_of_its_manifest(
        tmp_path, monkeypatch, capsys, namespace):
    git(tmp_path, 'init', '-q')
    launch = tmp_path / 'demo' / 'launch' / 'demo.launch.py'
    launch.parent.mkdir(parents=True)
    launch.write_text('x = (\n')
    (tmp_path / 'demo' / 'package.xml').write_text(
        f'<package format="3"{namespace}><name>demo</name><license>MIT</license>'
        '<export><build_type>ament_python</build_type></export></package>')
    code, report = _run_main(tmp_path, monkeypatch, capsys)
    assert code == 1 and "'(' was never closed" in report['issues'][0]['message']


def test_a_manifest_without_a_format_is_named_format_1(tmp_path):
    (tmp_path / 'package.xml').write_text('<package><name>a</name><license>MIT</license>'
                                          '<buildtool_depend>ament_cmake</buildtool_depend></package>')
    assert [issue['message'] for issue in hook.validate_package_xml(str(tmp_path / 'package.xml'))] == [
        'package.xml uses format 1 (no format attribute), recommend format 3']


def test_a_broken_manifest_of_a_ros_package_is_still_reported(tmp_path, monkeypatch, capsys):
    git(tmp_path, 'init', '-q')
    (tmp_path / 'demo').mkdir()
    (tmp_path / 'demo' / 'CMakeLists.txt').write_text('find_package(ament_cmake REQUIRED)\nament_package()\n')
    (tmp_path / 'demo' / 'package.xml').write_text('<package format="3"><name>demo</name>')
    code, report = _run_main(tmp_path, monkeypatch, capsys)
    assert code == 1 and 'Failed to parse package.xml' in report['issues'][0]['message']


@pytest.mark.parametrize('manifest', [
    '<package format="3">\n<name>demo</name>\n</pakage>\n',
    "<package format='2'>\n<name>demo</name>\n<description>a & b</description>\n</package>\n",
    '<package>\n<name>demo</name>\n<buildtool_depend>ament_cmake_auto</buildtool_depend>\n</pakage>\n',
    '<package>\n<name>demo</name>\n<export><build_type condition="$ROS_VERSION == 2">ament_cmake</build_type>\n',
], ids=['mistyped end tag', 'unescaped character', 'no format, a build tool', 'no format, a build type'])
def test_a_broken_manifest_that_reads_as_a_ros_manifest_is_reported(tmp_path, monkeypatch, capsys, manifest):
    git(tmp_path, 'init', '-q')
    (tmp_path / 'demo').mkdir()
    (tmp_path / 'demo' / 'CMakeLists.txt').write_text('find_package(ament_cmake_auto REQUIRED)\nament_auto_package()\n')
    (tmp_path / 'demo' / 'package.xml').write_text(manifest)
    code, report = _run_main(tmp_path, monkeypatch, capsys)
    assert [issue['message'].split(':')[0] for issue in report['issues']] == ['Failed to parse package.xml'], report
    assert code == 1 and report['checks_skipped'] == []


@pytest.mark.parametrize('manifest', [PECL_2, PEAR_1], ids=['PECL 2.0', 'PEAR 1.0'])
def test_a_broken_php_package_manifest_is_said_not_checked(tmp_path, monkeypatch, capsys, manifest):
    git(tmp_path, 'init', '-q')
    (tmp_path / 'package.xml').write_text(manifest.replace('</package>', '</pakage>'))
    code, report = _run_main(tmp_path, monkeypatch, capsys)
    assert code == 0 and report['issues'] == []
    assert [note.split(': ', 2)[2] for note in report['checks_skipped']] == [
        'not checked: nothing marks it as a ROS package manifest']


def test_a_manifest_that_does_not_tell_its_kind_is_said_not_checked(tmp_path, monkeypatch, capsys):
    git(tmp_path, 'init', '-q')
    (tmp_path / 'tool').mkdir()
    (tmp_path / 'tool' / 'package.xml').write_text('<package><name>tool</name></package>')
    code, report = _run_main(tmp_path, monkeypatch, capsys)
    assert code == 0 and report['issues'] == []
    assert report['checks_skipped'] == ['package_xml: %s: not checked: nothing marks it as a ROS package manifest'
                                        % (tmp_path.resolve() / 'tool' / 'package.xml')]


def test_a_syntax_error_names_its_line(tmp_path):
    launch = tmp_path / 'demo.launch.py'
    launch.write_text('from launch import LaunchDescription\n\ndef generate_launch_description(:\n')
    issue, = hook.validate_launch_file_syntax(str(launch))
    assert issue['line'] == 3 and issue['severity'] == 'error'


# --- a launch-named file outside a ROS package ---------------------------------------------------------------------

LAUNCH_IMPORTS = {
    'first': 'import launch\n', 'listed': 'import os, launch\n', 'dotted': 'import os, launch.actions as actions\n',
    'behind a semicolon': 'import os; import launch_ros\n', 'continued': 'import os, \\\n    launch\n',
    'guarded': 'try: import launch\nexcept ImportError: raise\n', 'from': 'from launch_ros.actions import Node\n',
    'nested': 'def build():\n    from launch import LaunchDescription\n    return LaunchDescription([])\n',
    'below a docstring': '"""Text.\n"""\nimport os, launch\n', 'old line ends': 'import os\r\nimport sys, launch\r\n',
    'entry point': 'generate_launch_description = None\n',
}
OTHER_TEXT = {
    'docstring': '"""How it was done before:\n\nfrom launch import LaunchDescription\n"""\nimport os\n',
    'string': "TEXT = '''\nimport launch\n'''\n", 'comment': '# import launch\nimport os\n',
    'own module': 'from .launch import start\nimport app.launch\n', 'alias': 'import app as launch\n',
    'name': 'import launcher, os\nlaunch = launcher.launch\n',
}


@pytest.mark.parametrize('broken', [False, True], ids=['parses', 'broken'])
@pytest.mark.parametrize('name', [*LAUNCH_IMPORTS, *OTHER_TEXT])
def test_a_launch_file_outside_a_package_is_told_by_its_statements(tmp_path, monkeypatch, capsys, name, broken):
    git(tmp_path, 'init', '-q')
    launch = tmp_path / 'deploy.launch.py'
    text = {**LAUNCH_IMPORTS, **OTHER_TEXT}[name] + ('def deploy(:\n' if broken else '')
    launch.write_bytes(text.encode())
    _code, report = _run_main(tmp_path, monkeypatch, capsys)
    errors = [issue['message'] for issue in report['issues']]
    assert len(errors) == (name in LAUNCH_IMPORTS) and all(('Syntax error' in text) == broken for text in errors)


# --- Nav2 YAML read as rcl reads a parameter file ------------------------------------------------

LEGACY = 'recoveries_server:\n  ros__parameters:\n    plugins: ["spin"]\n'


def _nav2(tmp_path, monkeypatch, capsys, text, distro=None):
    git(tmp_path, 'init', '-q')
    (tmp_path / 'nav2_params.yaml').write_text(text)
    if distro is None:
        monkeypatch.delenv('ROS_DISTRO', raising=False)
    else:
        monkeypatch.setenv('ROS_DISTRO', distro)
    return _run_main(tmp_path, monkeypatch, capsys)


def _legacy_warning(report):
    return [i for i in report['issues'] if i['severity'] == 'warning' and 'recoveries_server' in i['message']]


def test_nav2_section_in_a_namespace_is_reported_in_a_changed_file(tmp_path, monkeypatch, capsys):
    pytest.importorskip('yaml')
    code, report = _nav2(tmp_path, monkeypatch, capsys, '/robot_1/' + LEGACY, 'humble')
    assert code == 0 and report['status'] == 'pass' and len(_legacy_warning(report)) == 1
    assert report['checks_skipped'] == []


def test_nav2_yaml_invalid_date_lints_normally(tmp_path, monkeypatch, capsys):
    pytest.importorskip('yaml')
    code, report = _nav2(tmp_path, monkeypatch, capsys, 'amcl:\n  ros__parameters:\n    stamp: 2026-02-30\n')
    assert code == 0 and report['issues'] == [] and report['checks_skipped'] == []


def test_nav2_legacy_key_still_reported_next_to_unquoted_date(tmp_path, monkeypatch, capsys):
    pytest.importorskip('yaml')
    code, report = _nav2(tmp_path, monkeypatch, capsys, LEGACY + '    stamp: 2026-02-30\n', 'humble')
    assert len(_legacy_warning(report)) == 1 and report['checks_skipped'] == []
    assert report['status'] == 'pass'


@pytest.mark.parametrize('value,distro', [
    pytest.param('!!bool maybe', None, id='bool-maybe'),
    pytest.param('!custom 3', 'humble', id='custom-tag'),
    pytest.param('[' * 1500 + ']' * 1500, None, id='deep'),
])
def test_nav2_yaml_value_that_cannot_build_is_skipped(tmp_path, monkeypatch, capsys, value, distro):
    # rcl of Humble reads a scalar without looking at its tag (parse.c get_value); the hook does not
    # guess what the value is and says that the file was not linted.
    pytest.importorskip('yaml')
    code, report = _nav2(tmp_path, monkeypatch, capsys, LEGACY + f'    value: {value}\n', distro)
    assert report['issues'] == [] and report['status'] == 'pass'
    skipped, = report['checks_skipped']
    assert skipped.startswith('nav2_yaml: ') and 'YAML value that cannot be read' in skipped


def test_nav2_yaml_syntax_error_is_still_an_error(tmp_path, monkeypatch, capsys):
    pytest.importorskip('yaml')
    code, report = _nav2(tmp_path, monkeypatch, capsys, LEGACY + '    value: [unclosed\n')
    assert code == 1 and report['status'] == 'fail'
    assert any('YAML syntax error' in i['message'] for i in report['issues'])


def test_nav2_yaml_recursive_alias_is_linted(tmp_path, monkeypatch, capsys):
    pytest.importorskip('yaml')
    code, report = _nav2(tmp_path, monkeypatch, capsys, LEGACY + '    loop: &x [1, *x]\n')
    assert len(_legacy_warning(report)) == 1 and report['checks_skipped'] == []


@pytest.mark.no_cover
def test_nav2_yaml_alias_expansion_within_budget(tmp_path, monkeypatch, capsys):
    pytest.importorskip('yaml')
    levels = ['    l0: &l0 ["nav2_x", "nav2_x", "nav2_x", "nav2_x", "nav2_x", "nav2_x", "nav2_x", "nav2_x"]']
    for level in range(1, 10):
        levels.append(f'    l{level}: &l{level} [' + ', '.join([f'*l{level - 1}'] * 8) + ']')
    used = cpu_clock()
    code, report = _nav2(tmp_path, monkeypatch, capsys, LEGACY + '\n'.join(levels) + '\n')
    assert used() < 2
    assert len(_legacy_warning(report)) == 1 and report['checks_skipped'] == []


def test_nav2_yaml_merge_key_alias_still_linted(tmp_path, monkeypatch, capsys):
    pytest.importorskip('yaml')
    text = ('base: &base\n  plugin: "nav2_recoveries/Spin"\n'
            'behavior_server:\n  ros__parameters:\n    spin:\n      <<: *base\n')
    code, report = _nav2(tmp_path, monkeypatch, capsys, text, 'jazzy')
    assert len(_legacy_warning(report)) == 1 and report['checks_skipped'] == []
