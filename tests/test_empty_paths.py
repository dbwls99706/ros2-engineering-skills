"""An empty path is a variable that was not set. No tool may take it for the current directory."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import install_skill as installer

SUITE = str(ROOT / 'evals/benchmark_suite.json')
# The exit code is the one that the tool gives for a wrong path.
EMPTY = [
    ('install_skill.py', ['--project', ''], 1),
    ('install_skill.py', ['--project', '', '--dry-run'], 1),
    ('install_skill.py', ['--project', '', '--target', 'x'], 1),
    ('install_skill.py', ['--target', ''], 1),
    ('install_skill.py', ['--target', '', '--force'], 1),
    ('install_skill.py', ['--target', '', '--verify'], 1),
    ('install_skill.py', ['--check-runtime', ''], 1),
    ('install_skill.py', ['--record-copy', ''], 1),
    ('install_skill.py', ['--local-files', '', '.'], 1),
    ('install_skill.py', ['--local-files', '.', ''], 1),
    ('install.sh', ['--target', ''], 2),
    ('install.sh', ['--target', '', '--force'], 2),
    ('install.sh', ['--target', '', '--force', '--dry-run'], 2),
    ('install.ps1', ['-Target', '', '-Force'], 1),
    ('validate_skill.py', ['--root', '', '--portable'], 1),
    ('measure_context.py', ['--skill', ''], 1),
    ('eval_runner.py', ['--eval-dir', ''], 2),
    ('eval_runner.py', ['--eval-dir', '', '--parity'], 2),
    ('eval_runner.py', ['--eval-dir', 'evals', '--parity', '--history-dir', ''], 2),
    ('benchmark_capture.py', ['status', ''], 2),
    ('verify_eval_capture.py', ['', '--suite', SUITE], 1),
    ('verify_eval_capture.py', ['evals/eval.yaml', '--suite', ''], 1),
    ('launch_supervisor.py', [''], 2),
    ('launch_validator.py', [''], 1),
    ('qos_audit.py', [''], 2),
    ('rosbag2_qos_checker.py', [''], 1),
    ('workspace_checks.py', [''], 2),
    ('create_package.py', ['new_pkg', '--dest', ''], 2),
]
CURRENT_DIRECTORY = [
    ('install_skill.py', ['--project', '.', '--dry-run']),
    ('install_skill.py', ['--target', '.', '--verify']),
    ('install_skill.py', ['--check-runtime', '.']),
    ('validate_skill.py', ['--root', '.', '--portable']),
    ('eval_runner.py', ['--eval-dir', './evals']),
    ('launch_validator.py', ['.']),
]


@pytest.fixture(scope='module')
def installed(tmp_path_factory):
    """An installed copy: as the current directory it is what each tool would accept."""
    target = tmp_path_factory.mktemp('installed') / installer.NAME
    installer.install(ROOT, target)
    return target


def snapshot(folder):
    return {str(path.relative_to(folder)): (path.stat().st_ino, path.stat().st_mtime_ns)
            for path in folder.rglob('*') if '__pycache__' not in path.parts}


def run(tool, args, cwd, home):
    home.mkdir(exist_ok=True)
    command = [sys.executable, '-B', str(ROOT / 'scripts' / tool)]
    if tool == 'install.sh':
        command = ['bash', str(ROOT / tool)]
    elif tool == 'install.ps1':
        command = ['pwsh', '-NoProfile', '-NonInteractive', '-File', str(ROOT / tool)]
    if shutil.which(command[0]) is None:
        pytest.skip(command[0] + ' is not installed')
    env = {**os.environ, 'HOME': str(home), 'USERPROFILE': str(home)}
    return subprocess.run([*command, *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize('tool,args,code', EMPTY, ids=[' '.join([tool, *map(repr, args)]) for tool, args, _ in EMPTY])
def test_an_empty_path_is_refused_and_nothing_is_written(installed, tmp_path, tool, args, code):
    before, history = snapshot(installed), sorted((ROOT / 'evals/history').iterdir())
    result = run(tool, args, installed, tmp_path / 'home')
    assert result.returncode == code, result.stdout + result.stderr
    assert 'Traceback' not in result.stderr
    assert snapshot(installed) == before
    assert not [path for path in (tmp_path / 'home').rglob('*') if path.name == installer.NAME]
    assert sorted((ROOT / 'evals/history').iterdir()) == history
    assert os.listdir(installed.parent) == [installer.NAME]


@pytest.mark.parametrize('tool,args', CURRENT_DIRECTORY,
                         ids=[' '.join([tool, *args]) for tool, args in CURRENT_DIRECTORY])
def test_a_dot_still_means_the_current_directory(installed, tmp_path, tool, args):
    result = run(tool, args, installed, tmp_path / 'home')
    assert result.returncode == 0, result.stdout + result.stderr


def test_the_message_names_the_option(installed, tmp_path):
    report = json.loads(run('install_skill.py', ['--check-runtime', ''], installed, tmp_path / 'home').stdout)
    assert report == {'status': 'error', 'error': '--check-runtime needs a path, not an empty value'}
    report = json.loads(run('validate_skill.py', ['--root', ''], installed, tmp_path / 'home').stdout)
    assert report['errors'] == ['--root needs a path, not an empty value']
