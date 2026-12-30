"""The figures at the top of the README show what the workspace check really prints.

There is one for wide windows and one for narrow ones, where the text of the first
would be too small to read.

The package below builds, and its launch file fails: `colcon build` ends with 0
on Humble, Jazzy, Kilted, Lyrical and Rolling, and `ros2 launch` then stops at the
first of the three defects. It is written here and not kept in the repository, where
other tools would take it for a package.
"""
import re
import subprocess
import sys
import xml.etree.ElementTree as ElementTree
from html.parser import HTMLParser
from pathlib import Path

import pytest

from tests.doc_markdown import needs, prose, read

ROOT = Path(__file__).resolve().parents[1]
WIDE = "docs/assets/workspace-check.svg"
NARROW = "docs/assets/workspace-check-mobile.svg"
SVG = "{http://www.w3.org/2000/svg}"
# The least width in pixels that GitHub gives each figure, on the page of the repository: in a window of
# 1012 pixels, and in one of 320. From 768 pixels a sidebar takes part of the window.
COLUMNS = {WIDE: 570, NARROW: 254}
# What each finding is about, in the order of the output: the wrong name, the fault, what it is compared with.
NAMES = [("'mapper_node'", "is not a console script", "setup.py", "lidar_node, mapper"),
         ("'lidar_node'", "config/params.yaml", "has no section", "sections: lidar"),
         ("'start_scans'", "which nothing", "'start_scan'")]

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


def visible(element):
    return ["".join(text.itertext()).strip() for text in element.iter(f"{SVG}text")]


def drawn(figure):
    """[(severity, place, text)] of the findings in a figure; what it leaves out is marked with an ellipsis."""
    findings = []
    for group in ElementTree.parse(ROOT / figure).getroot().iter(f"{SVG}g"):
        if group.get("class") == "finding":
            severity, place, *lines = visible(group)
            findings.append((severity, place, " ".join(lines)))
    return findings


def quotes(shown, text):
    """Whether *shown* is *text*, or *text* with an ellipsis for each part that is left out."""
    return re.fullmatch(".+".join(re.escape(part.strip()) for part in shown.split("…")), text) is not None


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


@pytest.mark.parametrize("figure", [WIDE, NARROW])
def test_the_figure_shows_every_finding_and_no_other(figure, printed):
    findings = drawn(figure)
    assert len(printed) == len(findings) == 3
    for (severity, place, shown), (printed_severity, printed_place, text) in zip(findings, printed):
        assert severity == printed_severity
        assert quotes(place, printed_place), (place, printed_place)
        assert quotes(shown, text), (shown, text)


@pytest.mark.parametrize("figure", [WIDE, NARROW])
def test_the_figure_names_what_is_wrong_and_why(figure):
    for (_severity, place, shown), names in zip(drawn(figure), NAMES):
        for name in names:
            # Not as a part of a longer name.
            assert re.search(rf"(?<!\w){re.escape(name)}(?!\w)", shown), (place, name, shown)
        assert re.search(r"\w+\.py:\d+$", place), place


@pytest.mark.parametrize("figure", [WIDE, NARROW])
def test_the_figure_sums_up_the_build_and_the_check(figure, printed):
    severities = [severity for severity, _place, _text in printed]
    assert (severities.count("ERROR"), severities.count("WARNING")) == (1, 2)
    text = " ".join(visible(ElementTree.parse(ROOT / figure).getroot()))
    assert text.startswith("The build passes. The launch still fails. colcon build: 1 package finished "
                           "workspace_checks.py: 1 error, 2 warnings ")


@pytest.mark.parametrize("figure", [WIDE, NARROW])
def test_the_text_is_inside_the_figure_and_large_enough_to_read(figure):
    root = ElementTree.parse(ROOT / figure).getroot()
    _left, _top, width, height = map(float, root.get("viewBox").split())
    assert not [element for element in root.iter() if {"display", "visibility", "opacity"} & set(element.attrib)]
    body = root.find(f"{SVG}g")
    size = float(body.get("font-size"))
    assert size * COLUMNS[figure] / width >= 12
    for text in body.iter(f"{SVG}text"):
        assert text.get("font-size") is None
        # A character of a monospace font is about 0.6 of the font size wide.
        length = 0.61 * size * len("".join(text.itertext()))
        start = float(text.get("x")) - (length if text.get("text-anchor") == "end" else 0)
        assert 0 <= start and start + length <= width, "".join(text.itertext())
        assert float(text.get("y")) < height, "".join(text.itertext())


# Markdown also shows an indented block after an empty line as code. prose() leaves out the other code.
INDENTED = re.compile(r"(?<=\n\n) {4}.*?(?=\n\n)", re.DOTALL)


class Pictures(HTMLParser):
    """Collects the <picture> elements of a page: [[(tag, attributes) of each source and img]]."""

    def __init__(self):
        super().__init__()
        self.found, self.open = [], False

    def handle_starttag(self, tag, attrs):
        if tag == "picture":
            self.found.append([])
            self.open = True
        elif self.open and tag in ("source", "img"):
            self.found[-1].append((tag, dict(attrs)))

    def handle_endtag(self, tag):
        if tag == "picture":
            self.open = False


def test_the_readme_shows_the_figure_for_the_width_of_the_window():
    """A narrow window gets the img; without the media condition every window would get the source."""
    page = Pictures()
    page.feed(INDENTED.sub("", prose(read("README.md"))))
    ours = [picture for picture in page.found
            if any(value in (WIDE, NARROW) for _tag, attributes in picture for value in attributes.values())]
    assert len(ours) == 1
    assert [tag for tag, _attributes in ours[0]] == ["source", "img"]
    source, img = (attributes for _tag, attributes in ours[0])
    assert source.get("srcset") == WIDE
    window = re.fullmatch(r"\(min-width: (\d+)px\)", source.get("media") or "")
    assert window and 1012 <= int(window.group(1)) <= 1280
    assert img.get("src") == NARROW
    assert "srcset" not in img  # a browser may take a picture from it instead of the src
    assert (img.get("alt") or "").strip()
    assert (ROOT / WIDE).is_file() and (ROOT / NARROW).is_file()


@pytest.mark.parametrize("old,new", [
    (f'<img src="{NARROW}"', f'<img src="{NARROW}" srcset="{WIDE} 760w"'),
    (f'<img src="{NARROW}"', f'<img src="{WIDE}"'),
    (' media="(min-width: 1012px)"', ""), (f'<img src="{NARROW}" alt="', f'<img src="{NARROW}" title="'),
])
def test_an_edit_that_gives_a_window_the_wrong_figure_is_found(old, new, monkeypatch):
    text = read("README.md")
    needs(old in text, old)
    monkeypatch.setitem(globals(), "read", lambda _name: text.replace(old, new))
    with pytest.raises(AssertionError):
        test_the_readme_shows_the_figure_for_the_width_of_the_window()
