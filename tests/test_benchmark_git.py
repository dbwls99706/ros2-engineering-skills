"""benchmark_capture.py against real Git checkouts: the commands, the settings and the environment are real.

Synthetic experiment fixtures only; nothing here is a model benchmark capture.
"""

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
RUNBOOK = ROOT / 'docs' / 'BENCHMARK_RUNBOOK.md'
FILES = ('scripts/benchmark_capture.py', 'scripts/verify_eval_capture.py', '.claude-plugin/plugin.json',
         '.claude-plugin/marketplace.json', '.gitignore', 'SKILL.md')
USER = '[user]\n\tname = t\n\temail = t@example.com\n'


@pytest.fixture(autouse=True)
def own_git_settings(tmp_path, monkeypatch):
    """No setting and no variable of whoever runs the tests may decide them."""
    for name in list(os.environ):
        if name.upper().startswith('GIT_'):
            monkeypatch.delenv(name)
    settings = tmp_path / 'gitconfig'
    settings.write_text(USER, encoding='utf-8')
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(settings))
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    return settings


def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *map(str, args)], check=True, capture_output=True,
                          text=True, timeout=60).stdout.strip()


def commit(repo, message='change'):
    git(repo, 'add', '-A')
    git(repo, 'commit', '-q', '--allow-empty', '-m', message)
    return git(repo, 'rev-parse', 'HEAD')


def copy_files(target):
    for name in FILES:
        (target / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target / name)
    (target / 'evals').mkdir()
    (target / 'evals' / 'p.md').write_text('hello', encoding='utf-8')
    (target / 'evals' / 'suite.json').write_text(json.dumps({'schema_version': 1, 'trials': 1, 'cases': [
        {'id': 'demo', 'prompt': 'p.md', 'criteria': ['Name the cause.'], 'critical_criteria': []}]}),
        encoding='utf-8')
    return target


def make_checkout(path):
    path.mkdir(parents=True)
    git(path, 'init', '-q')
    copy_files(path)
    commit(path)
    return path


@pytest.fixture
def harness(tmp_path):
    return make_checkout(tmp_path / 'harness')


@pytest.fixture
def skill(tmp_path):
    path = make_checkout(tmp_path / 'skill')
    commit(path, 'a revision of its own')
    return path


def run(harness, *args, cwd=None, **environment):
    result = subprocess.run([sys.executable, '-B', str(harness / 'scripts' / 'benchmark_capture.py'),
                             *map(str, args)], cwd=cwd, capture_output=True, text=True, timeout=60,
                            env={**os.environ, **{name: str(value) for name, value in environment.items()}})
    assert 'Traceback' not in result.stderr, result.stderr
    return result


def init(harness, exp, *extra, cwd=None, **environment):
    return run(harness, 'init', exp, '--suite', harness / 'evals' / 'suite.json', '--client', 'synthetic',
               '--client-version', '1', '--model', 'none', '--seed', '1', '--workspace-revision', 'neutral',
               '--tool-permissions', 'default', *extra, cwd=cwd, **environment)


def change_tracked(repo, settings):
    (repo / 'SKILL.md').write_text('changed', encoding='utf-8')


def add_untracked(repo, settings):
    (repo / 'scripts' / 'local_config.py').write_text('x = 1\n', encoding='utf-8')


def add_without_showing(repo, settings):
    git(repo, 'config', 'status.showUntrackedFiles', 'no')
    add_untracked(repo, settings)


def add_and_hide_for_the_user(repo, settings):
    hidden = settings.with_name('ignore')
    hidden.write_text('local_config.py\n', encoding='utf-8')
    settings.write_text(USER + '[core]\n\texcludesFile = %s\n' % hidden.as_posix(), encoding='utf-8')
    add_untracked(repo, settings)


def add_and_hide_in_the_repository(repo, settings):
    with open(repo / '.git' / 'info' / 'exclude', 'a', encoding='utf-8') as handle:
        handle.write('local_config.py\n')
    add_untracked(repo, settings)


CHANGES = [change_tracked, add_untracked, add_without_showing, add_and_hide_for_the_user,
           add_and_hide_in_the_repository]


class TestCleanCheckout:
    @pytest.mark.parametrize('change', CHANGES)
    @pytest.mark.parametrize('which', ['harness', 'skill'])
    def test_no_personal_setting_hides_a_change(self, harness, skill, tmp_path, own_git_settings, change, which):
        change(harness if which == 'harness' else skill, own_git_settings)
        result = init(harness, tmp_path / 'exp', '--skill-checkout', skill)
        assert result.returncode == 2 and which.capitalize() + ' checkout is dirty' in result.stderr
        assert not (tmp_path / 'exp').exists()

    @pytest.mark.parametrize('which', ['harness', 'skill'])
    def test_no_personal_setting_hides_another_commit_of_a_submodule(
            self, harness, skill, tmp_path, own_git_settings, which):
        repo = harness if which == 'harness' else skill
        (repo / 'part').mkdir()
        git(repo / 'part', 'init', '-q')
        commit(repo / 'part')
        commit(repo)
        own_git_settings.write_text(USER + '[diff]\n\tignoreSubmodules = all\n', encoding='utf-8')
        assert init(harness, tmp_path / 'before', '--skill-checkout', skill).returncode == 0
        commit(repo / 'part')
        result = init(harness, tmp_path / 'after', '--skill-checkout', skill)
        assert result.returncode == 2 and which.capitalize() + ' checkout is dirty' in result.stderr

    def test_the_later_commands_see_the_same_changes(self, harness, tmp_path, own_git_settings):
        assert init(harness, tmp_path / 'exp').returncode == 0
        assert run(harness, 'status', tmp_path / 'exp').returncode == 0
        add_without_showing(harness, own_git_settings)
        assert 'Harness checkout is dirty' in run(harness, 'status', tmp_path / 'exp').stderr

    @pytest.mark.parametrize('variables', [
        ('GIT_DIR',), ('GIT_DIR', 'GIT_WORK_TREE'), ('GIT_INDEX_FILE',),
        ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_COMMON_DIR')])
    @pytest.mark.parametrize('changed', [None, 'harness', 'skill'])
    def test_the_environment_does_not_name_another_repository(self, harness, skill, tmp_path, variables, changed):
        other = make_checkout(tmp_path / 'other')
        (other / 'another file').write_text('neither the harness nor the skill', encoding='utf-8')
        commit(other)
        places = {'GIT_DIR': other / '.git', 'GIT_WORK_TREE': other, 'GIT_INDEX_FILE': other / '.git' / 'index',
                  'GIT_COMMON_DIR': other / '.git'}
        if changed:
            change_tracked(harness if changed == 'harness' else skill, None)
        result = init(harness, tmp_path / 'exp', '--skill-checkout', skill, **{n: places[n] for n in variables})
        if changed:
            assert result.returncode == 2 and changed.capitalize() + ' checkout is dirty' in result.stderr
            return
        assert result.returncode == 0, result.stderr
        report = json.loads(result.stdout)
        assert report['skill_revision'] == git(skill, 'rev-parse', 'HEAD')
        assert report['harness_revision'] == git(harness, 'rev-parse', 'HEAD')

    @pytest.mark.skipif(sys.platform == 'win32', reason='The hook is a shell script')
    def test_a_hook_of_a_linked_worktree_does_not_change_the_result(self, harness, skill, tmp_path):
        other = make_checkout(tmp_path / 'other')
        git(other, 'worktree', 'add', '-q', '--detach', tmp_path / 'linked')
        hook = other / '.git' / 'hooks' / 'post-commit'
        hook.parent.mkdir(exist_ok=True)
        command = [sys.executable, '-B', harness / 'scripts' / 'benchmark_capture.py', 'init', tmp_path / 'exp',
                   '--suite', harness / 'evals' / 'suite.json', '--client', 'c', '--client-version', '1',
                   '--model', 'm', '--seed', '1', '--workspace-revision', 'w', '--tool-permissions', 'd',
                   '--skill-checkout', skill]
        hook.write_text('#!/bin/sh\nenv > "%s"\n%s\n' % (tmp_path / 'environment', ' '.join(
            "'%s'" % part for part in command)), encoding='utf-8')
        hook.chmod(0o755)
        commit(tmp_path / 'linked')
        assert 'GIT_DIR=' in (tmp_path / 'environment').read_text(encoding='utf-8')
        recorded = json.loads((tmp_path / 'exp' / 'capture.json').read_text(encoding='utf-8'))
        assert recorded['skill_revision'] == git(skill, 'rev-parse', 'HEAD')
        assert recorded['harness_revision'] == git(harness, 'rev-parse', 'HEAD')

    @pytest.mark.parametrize('which', ['harness', 'skill'])
    def test_a_copy_inside_another_repository_is_no_checkout(self, harness, skill, tmp_path, which):
        outer = tmp_path / 'outer'
        outer.mkdir()
        git(outer, 'init', '-q')
        (outer / '.gitignore').write_text('ignored/\n', encoding='utf-8')
        commit(outer)
        copy_ = copy_files(outer / 'ignored' / 'copy')
        change_tracked(copy_, None)
        assert git(copy_, 'status', '--porcelain') == ''  # what the outer repository says of it
        checkouts = {'harness': harness, 'skill': skill, which: copy_}
        result = init(checkouts['harness'], tmp_path / 'exp', '--skill-checkout', checkouts['skill'])
        assert result.returncode == 2 and 'not the root of a Git checkout' in result.stderr
        assert not (tmp_path / 'exp').exists()

    def test_a_work_tree_that_is_somewhere_else_is_refused(self, harness, skill, tmp_path):
        change_tracked(skill, None)
        git(skill, 'worktree', 'add', '-q', '--detach', tmp_path / 'clean')
        git(skill, 'config', 'core.worktree', (tmp_path / 'clean').as_posix())
        result = init(harness, tmp_path / 'exp', '--skill-checkout', skill)
        assert result.returncode == 2 and 'not the root of a Git checkout' in result.stderr

    def test_a_directory_without_git_is_not_clean(self, harness, tmp_path):
        result = init(harness, tmp_path / 'exp', '--skill-checkout', copy_files(tmp_path / 'plain'))
        assert result.returncode == 2 and 'not a git repository' in result.stderr
        assert not (tmp_path / 'exp').exists()

    @pytest.mark.parametrize('form', ['clone', 'linked worktree', 'symbolic link', 'cache', 'empty directory'])
    def test_other_forms_of_a_clean_checkout_are_accepted(self, harness, skill, tmp_path, form):
        used = tmp_path / 'used'
        if form == 'clone':
            subprocess.run(['git', 'clone', '-q', str(skill), str(used)], check=True, timeout=60)
        elif form == 'linked worktree':
            git(skill, 'worktree', 'add', '-q', '--detach', used)
        elif form == 'symbolic link':
            used.symlink_to(skill, target_is_directory=True)
        else:
            used = skill
            (used / 'more' / ('__pycache__' if form == 'cache' else 'nothing')).mkdir(parents=True)
            if form == 'cache':
                (used / 'more' / '__pycache__' / 'x.pyc').write_bytes(b'x')
        result = init(harness, tmp_path / 'exp', '--skill-checkout', used)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)['skill_revision'] == git(skill, 'rev-parse', 'HEAD')
        assert json.loads(result.stdout)['skill_revision_binding'] == 'verified_checkout'

    @pytest.mark.parametrize('name', ['skills/extra/SKILL.md', 'skills/notes.txt', 'skills'])
    def test_ignored_files_that_a_client_loads_are_refused_in_the_skill_checkout(
            self, harness, skill, tmp_path, name):
        for repo in (harness, skill):  # in the harness they mean nothing
            path = repo / name
            path.mkdir() if name == 'skills' else path.parent.mkdir(parents=True)
            if name != 'skills':
                path.write_text('extra', encoding='utf-8')
            assert git(repo, 'status', '--porcelain') == ''
        result = init(harness, tmp_path / 'exp', '--skill-checkout', skill)
        assert result.returncode == 2 and 'under skills/' in result.stderr
        assert init(harness, tmp_path / 'exp').returncode == 0


def ignore(repo, *patterns):
    with open(repo / '.gitignore', 'a', encoding='utf-8') as handle:
        handle.write(''.join('\n' + pattern for pattern in patterns) + '\n')
    commit(repo, 'ignore')


def record_all(harness, exp, tmp_path):
    for entry in json.loads((exp / 'order.json').read_text(encoding='utf-8'))['sequence']:
        for name in ('trace', 'answer'):
            (tmp_path / name).write_text('%s of %s' % (name, entry['condition']), encoding='utf-8')
        result = run(harness, 'add-run', exp, '--case', 'demo', '--trial', '1', '--condition', entry['condition'],
                     '--trace', tmp_path / 'trace', '--output', tmp_path / 'answer', '--skill-loaded', 'unknown')
        assert result.returncode == 0, result.stderr


class TestPlaceOfTheExperiment:
    """What a command writes must not make the next command refuse the checkout."""

    @pytest.mark.parametrize('place', ['experiment', 'evals/experiment', 'a/b/c', 'link'])
    @pytest.mark.parametrize('worktree', [False, True])
    def test_a_place_that_makes_the_harness_dirty_is_refused(self, harness, tmp_path, place, worktree):
        if worktree:
            git(harness, 'worktree', 'add', '-q', '--detach', tmp_path / 'worktree')
            harness = tmp_path / 'worktree'
        (tmp_path / 'link').symlink_to(harness, target_is_directory=True)
        exp = tmp_path / 'link' / 'experiment' if place == 'link' else harness / place
        result = init(harness, exp)
        assert result.returncode == 2 and 'inside the harness checkout' in result.stderr
        assert git(harness, 'status', '--porcelain', '--ignored') == '' and not (harness / place).exists()

    def test_a_relative_place_is_seen_from_the_current_directory(self, harness, tmp_path):
        assert init(harness, 'experiment', cwd=harness).returncode == 2
        assert init(harness, 'experiment', cwd=tmp_path).returncode == 0

    @pytest.mark.parametrize('place', ['outside', 'venv/exp', 'skills/exp', '.claude/exp', '.git/exp', 'named',
                                       'other worktree'])
    def test_other_places_can_be_used_to_the_end(self, harness, tmp_path, place):
        if place == 'named':  # the names that the commands write are ignored, and nothing else
            ignore(harness, 'named/*.json', 'named/README.md', 'named/capture.lock', 'named/runs/',
                   'named/grading/')
        if place == 'other worktree':
            git(harness, 'worktree', 'add', '-q', '--detach', tmp_path / 'worktree')
        exp = {'outside': tmp_path / 'exp', 'other worktree': tmp_path / 'worktree' / 'exp'}.get(
            place, harness / place)
        assert init(harness, exp).returncode == 0
        record_all(harness, exp, tmp_path)
        assert run(harness, 'grade-sheet', exp, '--out', exp / 'grading').returncode == 0
        result = run(harness, 'score', exp, '--grades', exp / 'grading' / 'grades.json')
        assert result.returncode == 0, result.stderr

    @pytest.mark.parametrize('missing', ['named/README.md', 'named/capture.lock', 'named/runs/'])
    def test_one_name_that_is_not_ignored_is_enough_for_a_refusal(self, harness, missing):
        ignore(harness, *({'named/*.json', 'named/README.md', 'named/capture.lock', 'named/runs/'} - {missing}))
        assert init(harness, harness / 'named').returncode == 2

    def test_only_a_gitignore_of_the_checkout_makes_a_place_usable(self, harness, own_git_settings):
        ignore(harness, 'part/', '!part/', 'files/*', '!files/README.md')
        (harness / '.git' / 'info' / 'exclude').write_text('private/\n', encoding='utf-8')
        personal = own_git_settings.with_name('.gitignore')
        personal.write_text('personal/\n', encoding='utf-8')
        own_git_settings.write_text(USER + '[core]\n\texcludesFile = %s\n' % personal.as_posix(), encoding='utf-8')
        for place in ('private', 'personal', 'part', 'files'):
            assert init(harness, harness / place).returncode == 2, place

    @pytest.mark.parametrize('place', ['experiment', 'skills/exp'])
    def test_a_place_that_makes_the_skill_checkout_dirty_is_refused(self, harness, skill, tmp_path, place):
        result = init(harness, skill / place, '--skill-checkout', skill)
        assert result.returncode == 2 and 'inside the skill checkout' in result.stderr
        assert not (skill / place).exists()
        assert init(harness, tmp_path / 'exp', '--skill-checkout', skill).returncode == 0

    def test_a_checkout_that_is_dirty_for_another_reason_is_still_refused(self, harness, tmp_path):
        add_untracked(harness, None)
        assert 'Harness checkout is dirty' in init(harness, tmp_path / 'exp').stderr
        assert 'Harness checkout is dirty' in init(harness, harness / 'venv' / 'exp').stderr

    @pytest.mark.parametrize('force', [[], ['--force']])
    def test_grading_files_inside_the_harness_are_refused_and_nothing_is_removed(self, harness, tmp_path, force):
        ignore(harness, 'kept/grades.json')
        exp = tmp_path / 'exp'
        assert init(harness, exp).returncode == 0
        record_all(harness, exp, tmp_path)
        (harness / 'kept').mkdir()
        (harness / 'kept' / 'grades.json').write_text('recorded grades', encoding='utf-8')
        for out in (harness / 'grades', harness / 'kept'):
            result = run(harness, 'grade-sheet', exp, '--out', out, *force)
            assert result.returncode == 2 and 'inside the harness checkout' in result.stderr
        assert (harness / 'kept' / 'grades.json').read_text(encoding='utf-8') == 'recorded grades'
        assert not (harness / 'grades').exists() and git(harness, 'status', '--porcelain') == ''

    def test_the_commands_of_the_runbook_write_nothing_into_the_checkout(self, harness, tmp_path):
        """The commands are taken from the document; only /path and the case are replaced."""
        text = RUNBOOK.read_text(encoding='utf-8').replace('\\\n', ' ')
        lines = [line.split() for line in text.splitlines()
                 if line.startswith('python3 scripts/benchmark_capture.py add-run')]
        assert len(lines) == 2
        (tmp_path / 'sessions').mkdir()
        (tmp_path / 'sessions' / 'run.trace.txt').write_text('log', encoding='utf-8')
        (tmp_path / 'sessions' / 'run.answer.md').write_text('answer', encoding='utf-8')
        assert init(harness, tmp_path / 'exp-2026-10').returncode == 0
        order = json.loads((tmp_path / 'exp-2026-10' / 'order.json').read_text(encoding='utf-8'))['sequence']
        for line in sorted(lines, key=lambda words: [e['condition'] for e in order].index(
                words[words.index('--condition') + 1])):
            words = shlex.split(' '.join(line).replace('/path/', tmp_path.as_posix() + '/').replace(
                'hardware-stop', 'demo'))
            result = run(harness, *words[2:], cwd=harness)
            assert result.returncode == 0, result.stderr
        assert run(harness, 'status', tmp_path / 'exp-2026-10').returncode == 0


def test_the_manual_checks_of_the_runbook_print_what_init_refuses(skill, own_git_settings):
    """The commands are taken from the document and run with the path of a real checkout."""
    text = RUNBOOK.read_text(encoding='utf-8')
    commands = [re.sub(r'\s*>>.*', '', line).split() for line in text.splitlines()
                if line.startswith('git -C /path/skill-src') and 'preflight.json' in line]
    assert len(commands) == 4 and commands[-1][-2:] == ['rev-parse', 'HEAD']

    def output():
        return [git(skill, *command[3:]) for command in commands[:-1]]

    assert output() == ['', '', '']
    (skill / 'skills' / 'extra').mkdir(parents=True)
    assert output() == ['', '', 'skills/']
    (skill / 'skills' / 'extra').rmdir()
    (skill / 'skills').rmdir()
    for change in CHANGES:
        git(skill, 'checkout', '-q', '.')
        change(skill, own_git_settings)
        assert any(output()), change.__name__
