"""A name in the workspace may hold characters that the console cannot show, such as Korean on a Western Windows."""

import os
from pathlib import Path
import subprocess
import sys

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
NODE = "Node(package='demo', executable='talker', name='로봇', output='screen')"
LAUNCH = ('from launch import LaunchDescription\nfrom launch_ros.actions import Node\n\n\n'
          f'def generate_launch_description():\n    return LaunchDescription([{NODE}, {NODE}])\n')
MANIFEST = '<package format="3"><name>demo</name><version>0.1.0</version></package>\n'
CODE = ("import rclpy\n\n\ndef main():\n    node = rclpy.create_node('talker')\n"
        "    node.create_publisher(String, '/로봇', 'depth')\n")


def _run(tool, *arguments, encoding='cp1252'):
    return subprocess.run([sys.executable, '-B', str(SCRIPTS / tool), *map(str, arguments)], capture_output=True,
                          env={**os.environ, 'PYTHONIOENCODING': encoding + ':strict', 'PYTHONUTF8': '0'}, timeout=60)


@pytest.fixture
def workspace(tmp_path):
    package = tmp_path / '작업 공간' / 'src' / 'demo'
    (package / 'launch').mkdir(parents=True)
    (package / 'package.xml').write_text(MANIFEST, encoding='utf-8')
    (package / 'CMakeLists.txt').write_text('install(DIRECTORY 없음 DESTINATION share/demo)\n', encoding='utf-8')
    (package / 'launch' / '로봇.launch.py').write_text(LAUNCH, encoding='utf-8')
    (package / '노드.py').write_text(CODE, encoding='utf-8')
    return package.parent


@pytest.mark.parametrize('tool', ['launch_validator.py', 'qos_audit.py', 'workspace_checks.py'])
def test_a_finding_is_shown_although_the_console_lacks_its_letters(workspace, tool):
    full, short = (_run(tool, workspace, encoding=encoding) for encoding in ('utf-8', 'cp1252'))
    assert (short.returncode, short.stderr) == (full.returncode, full.stderr)
    shown = full.stdout.decode('utf-8')
    assert not shown.isascii()  # or this test shows nothing
    assert short.stdout.decode('cp1252') == shown.encode('cp1252', 'backslashreplace').decode('cp1252')


@pytest.mark.parametrize('kind', ['python', 'cpp'])
def test_a_package_is_generated_below_a_path_that_the_console_cannot_show(tmp_path, kind):
    dest = tmp_path / '작업 공간'
    done = _run('create_package.py', 'demo', '--type', kind, '--dest', dest)
    assert done.returncode == 0, done.stderr
    assert b'\\uc791\\uc5c5' in done.stdout
    assert (dest / 'demo' / 'package.xml').is_file()


def test_the_place_of_the_history_is_shown_as_far_as_the_console_can(tmp_path):
    done = _run('eval_runner.py', '--parity', '--history-dir', tmp_path / '기록')
    assert done.returncode == 0, done.stderr
    assert b'\\uae30\\ub85d' in done.stdout
    assert len(list((tmp_path / '기록').iterdir())) == 1
