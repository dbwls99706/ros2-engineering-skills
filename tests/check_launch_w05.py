#!/usr/bin/env python3
"""Reference gate: a *_launch.py file outside launch/ is a launch file to `ros2 launch`.

Builds a throwaway ament_python package whose setup.py installs
bringup/start_launch.py (binds generate_launch_description) and
bringup/notes_launch.py (names it only in a comment), then:

1. workspace_checks, which reads files and runs nothing, takes start_launch.py
   for a launch file and reports its executable 'typo'; notes_launch.py is not
   a launch file to it.
2. `ros2 launch <pkg> start_launch.py --show-args` exits 0: the package-file
   mode finds the installed file by its exact name and the loader calls its
   generate_launch_description. --show-args builds the description and starts
   no process, so no node is created and nothing is published.
3. `ros2 launch <pkg> notes_launch.py --show-args` fails with
   InvalidPythonLaunchFileError: a mention is not an entry point.

Step 1 needs no ROS import and runs everywhere. When `ros2 launch` cannot start
for an import error (Rolling), the gate exits 77 with "SKIP: import <module>",
which the gate library accepts on Rolling only.
"""

import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = 'w05_launch_demo'

START = f"""\
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch_ros.actions import Node


def generate_launch_description():
    return LaunchDescription([
        DeclareLaunchArgument('robot', default_value='r1', description='Robot name'),
        Node(package='{PACKAGE}', executable='typo', name='driver', output='screen'),
    ])
"""
NOTES = """\
# The bringup entry point, generate_launch_description, lives in start_launch.py.
from launch.substitutions import LaunchConfiguration

ROBOT = LaunchConfiguration('robot')
"""
SETUP = f"""\
from setuptools import setup

setup(
    name='{PACKAGE}',
    version='0.0.1',
    packages=['{PACKAGE}'],
    data_files=[
        ('share/ament_index/resource_index/packages', ['resource/{PACKAGE}']),
        ('share/{PACKAGE}', ['package.xml']),
        ('share/{PACKAGE}/bringup', ['bringup/start_launch.py', 'bringup/notes_launch.py']),
    ],
    install_requires=['setuptools'],
    zip_safe=True,
    entry_points={{'console_scripts': ['driver = {PACKAGE}.driver:main']}},
)
"""
MANIFEST = f"""\
<?xml version="1.0"?>
<package format="3">
  <name>{PACKAGE}</name>
  <version>0.0.1</version>
  <description>W05 reference gate package</description>
  <maintainer email="gate@example.invalid">gate</maintainer>
  <license>Apache-2.0</license>
  <exec_depend>launch</exec_depend>
  <exec_depend>launch_ros</exec_depend>
  <export>
    <build_type>ament_python</build_type>
  </export>
</package>
"""


def write_package(src):
    """The package under *src*; returns its directory."""
    package = Path(src) / PACKAGE
    files = {
        'package.xml': MANIFEST,
        'setup.py': SETUP,
        'setup.cfg': f'[develop]\nscript_dir=$base/lib/{PACKAGE}\n[install]\ninstall_scripts=$base/lib/{PACKAGE}\n',
        f'resource/{PACKAGE}': '',
        f'{PACKAGE}/__init__.py': '',
        f'{PACKAGE}/driver.py': 'def main():\n    return 0\n',
        'bringup/start_launch.py': START,
        'bringup/notes_launch.py': NOTES,
    }
    for relative, text in files.items():
        path = package / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return package


def static_check(src):
    """Problems with what workspace_checks reports for the package under *src* (empty: as expected)."""
    sys.path.insert(0, str(ROOT / 'scripts'))
    try:
        import workspace_checks
    finally:
        sys.path.pop(0)
    issues, _skipped, packages = workspace_checks.check_workspace(src)
    problems = []
    selected = {path.name for path in workspace_checks.launch_files(packages[0])} if packages else set()
    if selected != {'start_launch.py'}:
        problems.append(f'launch files {sorted(selected)}, expected start_launch.py only')
    found = [(issue['file'], issue['severity']) for issue in issues
             if issue['check'] == 'launch-executable' and "'typo'" in issue['message']]
    if found != [(f'{PACKAGE}/bringup/start_launch.py', 'error')]:
        problems.append(f'launch-executable findings {found}')
    return problems


def _run(command, cwd, env, limit):
    return subprocess.run(['bash', '-c', command], cwd=cwd, env=env, capture_output=True, text=True,
                          timeout=limit)


def main():
    with tempfile.TemporaryDirectory(prefix='w05-gate-') as temporary:
        workspace = Path(temporary)
        write_package(workspace / 'src')
        problems = static_check(workspace / 'src')
        print(f'workspace_checks: {"as expected" if not problems else problems}', flush=True)
        if problems:
            return 1
        env = {**os.environ, 'ROS_LOG_DIR': str(workspace / 'log')}
        build = _run('colcon --log-base log build --base-paths src --event-handlers console_direct- '
                     '--build-base build --install-base install', workspace, env, 45)
        if build.returncode != 0:
            print(build.stdout[-4000:], build.stderr[-4000:], sep='\n')
            print(f'colcon build failed: exit {build.returncode}')
            return 1
        launch = f'source install/setup.bash && ros2 launch {PACKAGE} {{}} --show-args'
        good = _run(launch.format('start_launch.py'), workspace, env, 12)
        output = good.stdout + good.stderr
        missing = re.search(r"(?:ModuleNotFoundError|ImportError): No module named '([\w.]+)'", output)
        if good.returncode != 0 and missing:
            print(f'SKIP: import {missing.group(1)}')
            print(output[-2000:])
            return 77
        if good.returncode != 0 or "'robot'" not in output:
            print(output[-4000:])
            print(f'start_launch.py --show-args: exit {good.returncode}, expected 0 and the robot argument')
            return 1
        print('start_launch.py --show-args: exit 0', flush=True)
        notes = _run(launch.format('notes_launch.py'), workspace, env, 12)
        output = notes.stdout + notes.stderr
        if notes.returncode == 0 or 'InvalidPythonLaunchFileError' not in output:
            print(output[-4000:])
            print(f'notes_launch.py --show-args: exit {notes.returncode}, expected a failure '
                  'naming InvalidPythonLaunchFileError')
            return 1
        print(f'notes_launch.py --show-args: exit {notes.returncode}, InvalidPythonLaunchFileError', flush=True)
        return 0


if __name__ == '__main__':
    sys.exit(main())
