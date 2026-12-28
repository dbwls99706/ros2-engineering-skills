"""The figure at the top of the README shows what the workspace check really prints.

The package below builds, and its launch file fails: `colcon build` ends with 0
on Humble, Jazzy, Kilted, Lyrical and Rolling, and `ros2 launch` then stops at the
first of the three defects. It is written here and not kept in the repository, where
other tools would take it for a package.
"""
import re
import subprocess
import sys
import xml.etree.ElementTree as ElementTree
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIGURE = ROOT / "docs" / "assets" / "workspace-check.svg"

NODE = """import rclpy
from rclpy.node import Node
from std_srvs.srv import Trigger


class {title}(Node):
    def __init__(self):
        super().__init__('{name}')
        {first}
        {second}
{method}

def main():
    rclpy.init()
    rclpy.spin({title}())
"""
FILES = {
    "package.xml": """<?xml version="1.0"?>
<package format="3">
  <name>my_robot</name>
  <version>0.0.1</version>
  <description>Example</description>
  <maintainer email="dev@example.com">dev</maintainer>
  <license>Apache-2.0</license>
  <exec_depend>launch</exec_depend>
  <exec_depend>launch_ros</exec_depend>
  <exec_depend>rclpy</exec_depend>
  <exec_depend>std_srvs</exec_depend>
  <export><build_type>ament_python</build_type></export>
</package>
""",
    "setup.cfg": "[develop]\nscript_dir=$base/lib/my_robot\n[install]\ninstall_scripts=$base/lib/my_robot\n",
    "setup.py": """from glob import glob

from setuptools import setup

setup(
    name='my_robot',
    version='0.0.1',
    packages=['my_robot'],
    data_files=[
        ('share/ament_index/resource_index/packages', ['resource/my_robot']),
        ('share/my_robot', ['package.xml']),
        ('share/my_robot/launch', glob('launch/*.launch.py')),
        ('share/my_robot/config', glob('config/*.yaml')),
    ],
    install_requires=['setuptools'],
    entry_points={'console_scripts': [
        'lidar_node = my_robot.lidar_node:main',
        'mapper = my_robot.mapper:main',
    ]},
)
""",
    "resource/my_robot": "",
    "my_robot/__init__.py": "",
    "my_robot/lidar_node.py": NODE.format(
        title="LidarNode", name="lidar_node", first="self.declare_parameter('frame_id', 'laser')",
        second="self.service = self.create_service(Trigger, 'start_scan', self.on_start)",
        method="\n    def on_start(self, request, response):\n        response.success = True\n"
               "        return response\n"),
    "my_robot/mapper.py": NODE.format(
        title="Mapper", name="mapper", first="self.client = self.create_client(Trigger, 'start_scans')",
        second="self.pending = self.client.call_async(Trigger.Request())", method=""),
    "config/params.yaml": "lidar:\n  ros__parameters:\n    frame_id: base_laser\n",
    "launch/bringup.launch.py": """import os

from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription
from launch_ros.actions import Node


def generate_launch_description():
    params = os.path.join(get_package_share_directory('my_robot'), 'config', 'params.yaml')
    return LaunchDescription([
        Node(package='my_robot', executable='lidar_node', name='lidar_node', parameters=[params]),
        Node(package='my_robot', executable='mapper_node', name='mapper'),
    ])
""",
}


def write_workspace(root):
    for name, text in FILES.items():
        path = root / "src" / "my_robot" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def drawn():
    """[(severity, place, text)] of the findings in the figure; what it leaves out is marked with an ellipsis."""
    findings = []
    for group in ElementTree.parse(FIGURE).getroot().iter("{http://www.w3.org/2000/svg}g"):
        if group.get("class") == "finding":
            severity, place, *lines = ("".join(text.itertext()).strip()
                                       for text in group.iter("{http://www.w3.org/2000/svg}text"))
            findings.append((severity, place, " ".join(lines)))
    return findings


@pytest.fixture(scope="module")
def printed(tmp_path_factory):
    """[(severity, place, text)] of the findings that the check prints for the example."""
    root = tmp_path_factory.mktemp("readme") / "ros2_ws"
    write_workspace(root)
    result = subprocess.run([sys.executable, str(ROOT / "scripts" / "workspace_checks.py"), str(root)],
                            capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert result.returncode == 1, result.stderr
    first, *lines = result.stdout.splitlines()
    assert first == "Checked 1 package(s)"
    found = [re.fullmatch(r"  \[(\w+) *\] (\S+:\d+): (.+)", line) for line in lines]
    assert all(found), lines
    return [match.groups() for match in found]


def test_the_figure_shows_every_finding_and_no_other(printed):
    assert len(printed) == 3
    assert [finding[:2] for finding in drawn()] == [finding[:2] for finding in printed]


def test_the_figure_quotes_what_the_check_prints(printed):
    for (_severity, place, shown), (_same, _place, text) in zip(drawn(), printed):
        at = 0
        for part in shown.split("…"):
            assert part.strip() in text[at:], (place, part)
            at = text.index(part.strip(), at) + len(part.strip())


def test_the_readme_shows_the_figure():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert readme.count("(docs/assets/workspace-check.svg)") == 1
