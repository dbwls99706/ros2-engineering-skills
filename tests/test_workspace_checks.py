"""Tests for workspace_checks.py - cross-file checks of ROS 2 Python packages.

Each check is exercised three ways: the defect is reported, the corrected input
is silent, and input the check cannot decide is silent as well.
"""

import ast
import errno
import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from tests.timing import cpu_clock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import qos_audit  # noqa: E402
import workspace_checks as checks  # noqa: E402


@pytest.fixture(autouse=True)
def no_installed_sources(monkeypatch):
    """What is installed on the machine running the tests is not part of any case here."""
    monkeypatch.delenv("AMENT_PREFIX_PATH", raising=False)
    monkeypatch.delenv("PYTHONPATH", raising=False)


NODE = """\
import rclpy
from rclpy.node import Node
from std_msgs.msg import String


class Driver(Node):
    def __init__(self):
        super().__init__('driver')
        self.declare_parameter('rate', 10.0)
        self.pub = self.create_publisher(String, 'status', 10)
        self.sub = self.create_subscription(String, 'command', self.on_command, 10)

    def on_command(self, msg):
        self.pub.publish(msg)


def main():
    rclpy.init()
    rclpy.spin(Driver())
"""

LAUNCH = """\
from launch import LaunchDescription
from launch_ros.actions import Node


def generate_launch_description():
    return LaunchDescription([
        Node(package='demo', executable='driver', name='driver', output='screen'),
    ])
"""

# The same with a typing error in the name of the executable.
MISSPELT = LAUNCH.replace("executable='driver'", "executable='drvier'")

SETUP = """\
from setuptools import setup

setup(
    name='{name}',
    packages=['{name}'],
    data_files=[{data_files}],
    entry_points={entry_points},
)
"""


def make_package(root, name="demo", *, depends=("rclpy", "std_msgs"), scripts=None, installed=("launch", "config"),
                 entry_points=None, files=None, setup=True, depend_tag="depend"):
    """Write an ament_python package and return its directory."""
    package = root / name
    (package / name).mkdir(parents=True)
    (package / name / "__init__.py").write_text("")
    manifest = "".join(f"  <{depend_tag}>{item}</{depend_tag}>\n" for item in depends)
    (package / "package.xml").write_text(
        f'<?xml version="1.0"?>\n<package format="3">\n  <name>{name}</name>\n{manifest}</package>\n')
    if scripts is None:
        scripts = {"driver": f"{name}.driver:main"}
    if entry_points is None:
        listed = ", ".join(f"'{key} = {value}'" for key, value in scripts.items())
        entry_points = "{'console_scripts': [%s]}" % listed
    if setup:
        data_files = ", ".join(f"('share/{name}/{item}', ['{item}/placeholder'])" for item in installed)
        (package / "setup.py").write_text(SETUP.format(
            name=name, data_files=data_files, entry_points=entry_points))
    for relative, text in {f"{name}/driver.py": NODE, **(files or {})}.items():
        target = package / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(textwrap.dedent(text))
    return package


def exports(package, elements):
    """Write *elements* into the <export> of the package.xml of *package*."""
    manifest = (package / "package.xml").read_text()
    (package / "package.xml").write_text(manifest.replace("</package>", f"  <export>{elements}</export>\n</package>"))


def found(root, check=None):
    issues, _skipped, _packages = checks.check_workspace(root)
    return [issue for issue in issues if check is None or issue["check"] == check]


# A policy value nested deeper than the recursion limit by a chain of aliases: each anchor
# nests the one before it DEEP_ALIAS_LEVELS deep, so PyYAML itself never goes that deep.
DEEP_ALIAS_LEVELS = 150
DEEP_ALIAS_ANCHORS = 2 * sys.getrecursionlimit() // DEEP_ALIAS_LEVELS + 1


def deep_alias_overrides():
    lines = ["talker:", "  ros__parameters:", "    qos_overrides:", "      /chatter:", "        publisher:",
             "          depth: 5"]
    for index in range(DEEP_ALIAS_ANCHORS):
        inner = "1" if index == 0 else f"*b{index - 1}"
        lines.append(f"          b{index}: &b{index} " + "[" * DEEP_ALIAS_LEVELS + inner + "]" * DEEP_ALIAS_LEVELS)
    return "\n".join(lines) + "\n"


def launch(*nodes, extra=""):
    body = ",\n        ".join(nodes)
    return ("from launch import LaunchDescription\nfrom launch_ros.actions import Node, LifecycleNode\n"
            f"{extra}\n\ndef generate_launch_description():\n    return LaunchDescription([\n        {body},\n    ])\n")


def node_source(body, base="Node", header=""):
    """A node module whose constructor body is *body*."""
    lines = textwrap.indent(textwrap.dedent(body).strip("\n"), " " * 8)
    return ("import rclpy\nfrom rclpy.node import Node\nfrom std_msgs.msg import String\n"
            f"{header}\n\nclass Driver({base}):\n    def __init__(self):\n        super().__init__('driver')\n"
            f"{lines}\n\n    def tick(self):\n        pass\n\n    def on_message(self, msg):\n        pass\n\n"
            "def main():\n    rclpy.init()\n")


class TestCleanWorkspace:
    def test_a_consistent_package_has_no_findings(self, tmp_path):
        make_package(tmp_path, files={
            "launch/demo.launch.py": LAUNCH,
            "config/params.yaml": "driver:\n  ros__parameters:\n    rate: 20.0\n"})
        issues, skipped, packages = checks.check_workspace(tmp_path)
        assert (issues, skipped) == ([], [])
        assert [package.name for package in packages] == ["demo"]

    def test_a_directory_without_packages_is_empty(self, tmp_path):
        (tmp_path / "notes.py").write_text("import rclpy\n")
        assert checks.check_workspace(tmp_path) == ([], [], [])

    def test_a_package_given_directly_is_checked(self, tmp_path):
        package = make_package(tmp_path, installed=(), files={"launch/demo.launch.py": LAUNCH})
        assert [issue["check"] for issue in found(package)] == ["install-rules"]

    @pytest.mark.parametrize("manifest", [
        "<package", "<package><name> </name></package>", "<package></package>"])
    def test_an_unreadable_manifest_is_not_a_package(self, tmp_path, manifest):
        package = make_package(tmp_path, installed=(), files={"launch/demo.launch.py": LAUNCH})
        (package / "package.xml").write_text(manifest)
        issues, skipped, packages = checks.check_workspace(tmp_path)
        assert (issues, packages) == ([], [])
        # A manifest that is there but cannot be used is said, so the result is not taken as whole.
        reason = "XML that does not parse" if manifest == "<package" else "package.xml without a name"
        assert skipped == ["1 file could not be read or parsed, so what it declares was not checked: "
                           f"demo/package.xml ({reason})"]

    def test_build_output_and_hidden_directories_are_not_searched(self, tmp_path):
        for skipped in ("build", "install", "log", ".cache"):
            make_package(tmp_path / skipped, installed=(), files={"launch/demo.launch.py": LAUNCH})
        assert checks.find_packages(tmp_path) == []

    def test_a_package_inside_a_package_is_not_a_second_package(self, tmp_path):
        outer = make_package(tmp_path)
        make_package(outer / "vendored", name="inner")
        assert [package.name for package in checks.find_packages(tmp_path)] == ["demo"]


class TestInstallRules:
    def test_launch_directory_that_is_not_installed(self, tmp_path):
        make_package(tmp_path, installed=(), files={"launch/demo.launch.py": LAUNCH})
        issue, = found(tmp_path, "install-rules")
        assert issue["severity"] == "warning" and issue["file"] == "demo/setup.py"
        assert "launch/ is not installed" in issue["message"]
        assert "launch/demo.launch.py" in issue["message"]

    def test_installed_launch_directory_is_silent(self, tmp_path):
        make_package(tmp_path, installed=("launch",), files={"launch/demo.launch.py": LAUNCH})
        assert found(tmp_path, "install-rules") == []

    def test_resource_directory_a_launch_file_loads(self, tmp_path):
        loads = LAUNCH.replace("output='screen'", "parameters=[os.path.join(share, 'config', 'p.yaml')]")
        make_package(tmp_path, installed=("launch",), files={
            "launch/demo.launch.py": loads, "config/p.yaml": "driver:\n  ros__parameters: {}\n"})
        issue, = found(tmp_path, "install-rules")
        assert "config/ is not installed" in issue["message"]

    PATHS = ("import os\nfrom launch.substitutions import PathJoinSubstitution\n"
             "from launch_ros.substitutions import FindPackageShare\n"
             "from ament_index_python.packages import get_package_share_directory\n")

    def loading(self, tmp_path, *paths, before=""):
        make_package(tmp_path, installed=("launch",), files={
            "launch/demo.launch.py": launch(*(f"Node(package='rviz2', executable='rviz2', arguments=['-d', {path}])"
                                              for path in paths), extra=self.PATHS + before),
            "rviz/own.rviz": "", "config/own.yaml": "a: 1\n"})
        return [issue["message"].split(" ")[0] for issue in found(tmp_path, "install-rules")]

    FOREIGN = [
        "PathJoinSubstitution([FindPackageShare('{0}'), 'rviz', 'view.rviz'])",
        "PathJoinSubstitution([FindPackageShare(package='{0}'), 'rviz', 'view.rviz'])",
        "[FindPackageShare('{0}'), '/rviz/view.rviz']",
        "os.path.join(get_package_share_directory('{0}'), 'rviz', 'view.rviz')",
        "os.path.join(share_{0}, 'rviz', 'view.rviz')", "share_{0} + '/rviz/' + 'view.rviz'",
        "f'{{share_{0}}}/rviz/view.rviz'", "'%s/rviz/view.rviz' % share_{0}", "view_{0}",
    ]
    NAMED = ("share_other = get_package_share_directory('other')\nshare_demo = get_package_share_directory('demo')\n"
             "folder = 'rviz'\nview_other = os.path.join(share_other, folder, 'view.rviz')\n"
             "view_demo = os.path.join(share_demo, 'rviz', 'view.rviz')\n")

    @pytest.mark.parametrize("path", FOREIGN)
    def test_a_directory_of_another_package_is_not_the_own_one(self, tmp_path, path):
        before = self.NAMED.replace("view_demo = os.path.join(share_demo, 'rviz', 'view.rviz')\n", "")
        assert self.loading(tmp_path / "other", path.format("other"), before=before) == []
        assert self.loading(tmp_path / "own", path.format("demo"), before=self.NAMED) == ["rviz/"]
        both = [path.format("other"), "PathJoinSubstitution([FindPackageShare('demo'), 'rviz', 'own.rviz'])"]
        assert self.loading(tmp_path / "both", *both, before=before) == ["rviz/"]

    def test_a_directory_name_used_by_an_own_path_as_well_counts(self, tmp_path):
        paths = ["os.path.join(share_other, folder, 'a.rviz')", "os.path.join(share_demo, folder, 'b.rviz')"]
        before = "\n".join(self.NAMED.splitlines()[:3]) + "\n"
        assert self.loading(tmp_path / "both", *paths, before=before) == ["rviz/"]
        assert self.loading(tmp_path / "other", paths[0], before=before) == []

    @pytest.mark.parametrize("path,named", [
        ("'config'", ["config/"]), ("LaunchConfiguration('config')", ["config/"]),
        ("os.path.join(unbound, 'rviz', 'own.rviz')", ["rviz/"]), ("pick('rviz') + '/own.rviz'", ["rviz/"]),
        ("os.path.join(pick(), 'rviz', 'own.rviz')", ["rviz/"]), ("'rviz/own.rviz'", ["rviz/"]),
        ("'/etc/robot/rviz/own.rviz'", []), ("os.path.join('/etc/robot', 'rviz', 'own.rviz')", []),
        ("os.path.expanduser('~/rviz/own.rviz')", []),
        ("os.path.join(os.path.expanduser('~robot'), 'rviz', 'own.rviz')", []),
    ])
    def test_a_directory_named_without_a_package(self, tmp_path, path, named):
        # A plain word or text may be made into a path of the package elsewhere.
        assert self.loading(tmp_path, path) == named

    @pytest.mark.no_cover
    def test_long_expressions_are_searched_in_time(self, tmp_path):
        used = cpu_clock()
        assert self.loading(tmp_path, "share_demo + " + " + ".join(["'/rviz'"] * 3000), before=self.NAMED) == ["rviz/"]
        assert used() < 5.0

    def test_resource_directory_no_launch_file_mentions_is_silent(self, tmp_path):
        make_package(tmp_path, installed=("launch",), files={
            "launch/demo.launch.py": LAUNCH, "config/p.yaml": "a: 1\n", "rviz/view.rviz": ""})
        assert found(tmp_path, "install-rules") == []

    def test_cmake_package_is_read_from_cmakelists(self, tmp_path):
        package = make_package(tmp_path, setup=False, files={"launch/demo.launch.py": LAUNCH})
        (package / "CMakeLists.txt").write_text("project(demo)\nament_package()\n")
        issue, = found(tmp_path, "install-rules")
        assert issue["file"] == "demo/CMakeLists.txt"
        (package / "CMakeLists.txt").write_text(
            "project(demo)\ninstall(DIRECTORY launch DESTINATION share/${PROJECT_NAME})\n")
        assert found(tmp_path, "install-rules") == []

    def test_package_without_a_build_file_is_not_judged(self, tmp_path):
        make_package(tmp_path, setup=False, files={"launch/demo.launch.py": LAUNCH})
        assert found(tmp_path) == []

    def setup_with(self, tmp_path, data_files, before="", extra=""):
        package = make_package(tmp_path, setup=False, files={"launch/demo.launch.py": LAUNCH})
        (package / "setup.py").write_text(
            "import glob\nimport os\nfrom setuptools import find_packages, setup\n\n"
            f"package_name = 'demo'\n{before}\nsetup(\n    name=package_name,\n"
            "    packages=find_packages(exclude=['launch']),\n"
            f"    data_files={data_files},\n    install_requires=['launch', 'setuptools'],\n"
            "    entry_points={'console_scripts': ['driver = demo.driver:main']},\n)\n" + extra)
        return found(tmp_path, "install-rules")

    def test_the_word_elsewhere_in_setup_is_not_an_install_rule(self, tmp_path):
        # `launch` in install_requires and in find_packages(exclude=...) installs nothing.
        issue, = self.setup_with(tmp_path, "[('share/' + package_name, ['package.xml'])]")
        assert "launch/ is not installed" in issue["message"]

    @pytest.mark.parametrize("data_files", [
        "[('share/' + package_name + '/launch', glob.glob(os.path.join('launch', '*.launch.py')))]",
        "[(os.path.join('share', package_name, 'launch'), glob.glob('launch/*'))]",
        "[('share/' + package_name, ['package.xml']), (target, sources)]",
    ])
    def test_data_files_that_install_the_directory_are_silent(self, tmp_path, data_files):
        before = "target = 'share/demo/launch'\nsources = glob.glob('launch/*.py')\n"
        assert self.setup_with(tmp_path, data_files, before) == []

    @pytest.mark.parametrize("data_files,before,extra", [
        ("[('share/demo', ['package.xml'])] + launch_entries()", "", ""),
        ("DATA", "DATA = [('share/demo', ['package.xml'])]\nDATA.append(('share/demo/launch', []))\n", ""),
        ("[('share/demo', ['package.xml']), *more]", "more = collect('launch')\n", ""),
        ("[('share/demo', files_under('launch'))]", "", ""),
        ("[('share/demo', found)]", "found = files_under('launch')\n", ""),
        ("[(share, [name]) for share, name in pairs]", "pairs = [('share/demo/launch', 'x')]\n", ""),
    ])
    def test_data_files_not_written_out_are_not_read_as_empty(self, tmp_path, data_files, before, extra):
        assert self.setup_with(tmp_path, data_files, before, extra) == []

    # A comment or a docstring installs nothing, in whatever file it is.

    @pytest.mark.parametrize("before,extra", [
        ("", "# data_files gains launch/ in setup.cfg\n"), ("# TODO add launch to data_files\n", ""),
        ("", '"""data_files gains launch later."""\n'),
        ("def entries():\n    \"\"\"The data_files of launch.\"\"\"\n    return []\n", ""),
    ], ids=["comment", "comment-before", "text-alone", "docstring"])
    def test_a_comment_or_docstring_of_setup_py_is_not_an_install_rule(self, tmp_path, before, extra):
        issue, = self.setup_with(tmp_path, "[('share/demo', ['package.xml'])]", before, extra)
        assert "launch/ is not installed" in issue["message"]

    def loads_config(self, tmp_path, name, installer, files=None, use="os.path.join(share, 'config', 'params.yaml')"):
        """The install-rules findings of a package whose launch file reads config/params.yaml as *use* writes it."""
        package = make_package(tmp_path, setup=False, files={
            "launch/demo.launch.py": LAUNCH.replace("output='screen'", f"parameters=[{use}]"),
            "config/params.yaml": "driver:\n  ros__parameters: {}\n", **(files or {})})
        (package / name).write_text(installer)
        return [issue["message"] for issue in found(tmp_path, "install-rules")]

    def setup_loads_config(self, tmp_path, data_files, before="", **options):
        return self.loads_config(tmp_path, "setup.py", (
            "import os\nfrom glob import glob\nfrom pathlib import Path\nfrom setuptools import setup\n\n"
            f"{before}\nsetup(name='demo', data_files={data_files},\n"
            "      entry_points={'console_scripts': ['driver = demo.driver:main']})\n"), **options)

    LAUNCH_ENTRY = "('share/demo/launch', glob('launch/*'))"

    # What a list takes from the source tree without naming the directory, and what it names.

    @pytest.mark.parametrize("before,data_files", [
        ("", "[('share/demo/' + root, [os.path.join(root, name) for name in names])"
             " for root, _dirs, names in os.walk('.')]"),
        ("", "[('share/demo/' + name, glob(name + '/*')) for name in os.listdir('.') if os.path.isdir(name)]"),
        ("", "[('share/demo/' + name, glob(name + '/*')) for name in os.listdir()]"),
        ("", "[(os.path.join('share/demo', os.path.dirname(name)), [name])"
             " for name in glob('*/*.yaml') + glob('*/*.launch.py')]"),
        ("", "[('share/demo', glob('**/*.yaml', recursive=True) + glob('*/*.launch.py'))]"),
        ("", "[('share/demo', glob(os.path.join('*', '*.*')))]"),
        ("def entries():\n    return [('share/demo/' + root, [os.path.join(root, name) for name in names])\n"
         "            for root, _dirs, names in os.walk('.')]\n", "entries()"),
        ("def below(top):\n    return [str(path) for path in Path(top).rglob('*')]\n", "[('share/demo', below('.'))]"),
        ("found = []\nfor name in os.listdir('.'):\n    found.append(('share/demo/' + name, glob(name + '/*')))\n",
         "found"),
        ("from helpers import entries\n", "entries('.')"), ("from helpers import ENTRIES\n", "ENTRIES"),
        ("import helpers\n", "helpers.ENTRIES"),
    ], ids=["walk", "listdir", "listdir-no-argument", "glob-any-directory", "glob-recursive", "glob-joined", "function",
            "function-with-the-tree", "loop", "other-module", "other-module-value", "other-module-attribute"])
    def test_setup_py_that_may_install_any_directory_is_not_judged(self, tmp_path, before, data_files):
        assert self.setup_loads_config(tmp_path, data_files, before) == []

    @pytest.mark.parametrize("before,data_files", [
        ("entries = [('share/demo', ['package.xml'])]\n"
         "for name in subprocess.check_output(['git', 'ls-files']).decode().split():\n"
         "    entries.append(('share/demo/' + os.path.dirname(name), [name]))\n", "entries"),
        ("entries = []\nfill(entries)\n", "entries"),
        ("entries = []\nentries += fill()\n", "entries"),
        ("entries = []\nentries[0:0] = fill()\n", "entries"),
        ("entries = {}\nentries['share/demo'] = fill()\n", "list(entries.items())"),
        ("def add(rows):\n    fill(rows)\nentries = []\nadd(entries)\n", "entries"),
        ("with open('installed.txt') as f:\n    names = f.read().split()\n",
         "[('share/demo/' + os.path.dirname(name), [name]) for name in names]"),
        ("exec(open('entries.py').read())\n", "entries + []"),
        ("from helpers import *\n", "[('share/demo/' + name, glob(name + '/*')) for name in FOLDERS]"),
    ], ids=["loop-over-a-program", "handed-over", "added", "slice", "item", "own-function", "file", "exec", "star"])
    def test_a_list_that_other_code_may_fill_is_not_judged(self, tmp_path, before, data_files):
        assert self.setup_loads_config(tmp_path, data_files, before) == []

    @pytest.mark.parametrize("unrelated", [
        "with open('README.md') as f:\n    text = f.read()\n", "text = Path('README.md').read_text()\n",
        "version = re.search('[0-9.]+', open('demo/__init__.py').read()).group(1)\n",
        "warnings.filterwarnings('ignore')\n", "shutil.rmtree('build', ignore_errors=True)\n",
        "exec(open('demo/version.py').read())\n", "name = 'demo'\nlog(name)\n",
        "def text():\n    folder = load()\n    return folder\n",
    ], ids=["open", "read_text", "search", "warnings", "rmtree", "exec", "log", "function"])
    def test_a_call_that_adds_nothing_to_the_list_does_not_stop_the_check(self, tmp_path, unrelated):
        listed = ("name = 'demo'\nentries = [('share/' + name, ['package.xml'])]\nentries += [(os.path.join('share', "
                  "name, folder), glob(folder + '/*')) for folder in ('launch', 'rviz')]\n")
        message, = self.setup_loads_config(tmp_path / "added", "entries", unrelated + listed)
        assert "config/ is not installed" in message
        computed = "[(f'share/demo/{f}', glob(f'{f}/*')) for f in ('launch', 'rviz')]"
        message, = self.setup_loads_config(tmp_path / "computed", computed, unrelated)
        assert "config/ is not installed" in message

    def test_setup_arguments_from_another_module_are_not_judged(self, tmp_path):
        assert self.loads_config(tmp_path, "setup.py", "from setuptools import setup\nfrom demo_build import settings\n"
                                 "setup(name='demo', **settings)\n") == []

    @pytest.mark.parametrize("before,data_files", [
        ("", f"[{LAUNCH_ENTRY}]"),
        ("", f"[{LAUNCH_ENTRY}, ('share/demo', glob('*.xml'))]"),
        ("", "[('share/demo/launch', [str(path) for path in Path('launch').glob('*')])]"),
        ("entries = [('share/demo', ['package.xml'])]\n"
         "entries.append(('share/demo/launch', glob('launch/*')))\n", "entries"),
        ("def files(folder):\n    return glob(folder + '/*')\n", "[('share/demo/launch', files('launch'))]"),
        ("def files(entries, folders):\n    for folder in folders:\n"
         "        for root, _dirs, names in os.walk(folder):\n"
         "            entries.append((os.path.join('share/demo', root), [os.path.join(root, x) for x in names]))\n"
         "    return entries\n", "files([('share/demo', ['package.xml'])], ['launch/', 'urdf'])"),
        ("", "[(f'share/demo/{name}', glob(f'{name}/*')) for name in ('launch', 'urdf')]"),
    ], ids=["written-out", "glob-of-files", "path", "appended", "function", "function-with-folders", "comprehension"])
    def test_setup_py_whose_directories_can_be_read_is_judged(self, tmp_path, before, data_files):
        message, = self.setup_loads_config(tmp_path, data_files, before)
        assert "config/ is not installed" in message

    def test_setup_py_without_data_files_installs_no_directory(self, tmp_path):
        messages = self.loads_config(tmp_path, "setup.py", "from setuptools import setup\n\nsetup(name='demo', "
                                     "install_requires=['launch', 'config'], package_data={'demo': ['config/*']})\n")
        assert [message.split("/")[0] for message in messages] == ["launch", "config"]

    @pytest.mark.parametrize("value,warnings", [("'*/*.*'", 0), ("'config/params.yaml'", 0), ("'package.xml'", 1)])
    def test_data_files_of_setup_cfg_are_read_as_patterns(self, tmp_path, value, warnings):
        listed = "\n    ".join(["", "launch/demo.launch.py", value.strip("'")])
        files = {"setup.cfg": f"[options.data_files]\nshare/demo ={listed}\n"}
        assert len(self.setup_loads_config(tmp_path, "[]", files=files)) == warnings

    # A launch file needs the directory it names in its code.

    @pytest.mark.parametrize("use,needed", [
        ("os.path.join(share, 'config', 'params.yaml')", True), ("os.path.join(share, 'config/params.yaml')", True),
        ("PathJoinSubstitution([share, 'config', 'params.yaml'])", True), ("f'config/{name}.yaml'", True),
        ("PythonExpression(\"'config/params.yaml'\")", True),
        ("{'rate': 10}", False), ("{'rate': 10}  # old: 'config/params.yaml'\n        ", False),
        ("{'mode': 'configuration'}", False),
    ])
    def test_directory_a_launch_file_names_in_its_code(self, tmp_path, use, needed):
        assert len(self.setup_loads_config(tmp_path, f"[{self.LAUNCH_ENTRY}]", use=use)) == needed

    def test_directory_named_in_the_docstring_of_a_launch_file_is_not_needed(self, tmp_path):
        text = '"""Reads \'config/params.yaml\' no more."""\n' + LAUNCH
        assert self.setup_loads_config(
            tmp_path, f"[{self.LAUNCH_ENTRY}]", files={"launch/demo.launch.py": text}) == []

    def test_launch_file_that_does_not_parse_is_read_as_text(self, tmp_path):
        text = LAUNCH.replace("output='screen'", "parameters=['config/params.yaml'") + "\n"
        message, = self.setup_loads_config(
            tmp_path, f"[{self.LAUNCH_ENTRY}]", files={"launch/demo.launch.py": text})
        assert "config/ is not installed" in message

    @pytest.mark.parametrize("use,example", [
        ("os.path.join(share, 'config', 'params.yaml')", "config/params.yaml"),
        ("os.path.join(share, 'config/robot/driver.yaml')", "config/robot/driver.yaml"),
        ("os.path.join(share, 'config', 'robot', 'driver.yaml')", "config/robot/driver.yaml"),
        ("os.path.join(share, 'config', name)", "config/another.yaml"),
    ], ids=["file", "path", "parts", "computed"])
    def test_finding_names_the_file_the_launch_file_needs(self, tmp_path, use, example):
        files = {name: "" for name in ("config/another.yaml", "config/base/driver.yaml", "config/robot/driver.yaml")}
        message, = self.setup_loads_config(tmp_path, f"[{self.LAUNCH_ENTRY}]", files=files, use=use)
        assert f"so {example} is missing" in message

    def test_finding_on_launch_names_a_launch_file(self, tmp_path):
        message, = self.setup_loads_config(
            tmp_path, "[('share/demo/config', ['config/params.yaml'])]", files={"launch/README.md": ""})
        assert "so launch/demo.launch.py is missing" in message

    CMAKE = ("cmake_minimum_required(VERSION 3.8)\nproject(demo)\nfind_package(ament_cmake REQUIRED)\n%s\n"
             "install(DIRECTORY launch DESTINATION share/${PROJECT_NAME})\nament_package()\n")

    def cmake_loads_config(self, tmp_path, lines, files=None):
        return self.loads_config(tmp_path, "CMakeLists.txt", self.CMAKE % lines, files)

    def test_project_that_has_the_name_of_the_directory(self, tmp_path):
        text = self.CMAKE.replace("(demo)", "(config)") % "install(DIRECTORY ${PROJECT_NAME} DESTINATION share/demo)"
        assert self.loads_config(tmp_path, "CMakeLists.txt", text) == []

    @pytest.mark.parametrize("lines", [
        "", "# TODO: install config", "set(A 1) # config", "#[==[\ninstall(DIRECTORY config ]]\n]==]",
        'message(STATUS "no config (yet) \\" here")', "MESSAGE(WARNING [[config ( ]])",
        "find_package(config-utils QUIET)",
        "find_package(demo-config REQUIRED)", "add_executable(driver src/config.cpp)",
        "add_library(driver SHARED include/demo/config.hpp)", "target_sources(driver PRIVATE src/config/a.cpp)",
        "target_include_directories(driver PUBLIC config)", 'project(demo DESCRIPTION "launch and config files")',
        'option(LOCAL "use the local config" ON)', "add_launch_test(test/config/start.test.py)",
        "ament_add_gtest(test_config test/config/a.cpp)", "ament_auto_add_library(driver SHARED src/config.cpp)",
        "configure_file(a.in config/b.h)", 'ament_package(CONFIG_EXTRAS "config-extras.cmake")',
        "install(DIRECTORY include/config DESTINATION include)", "install(TARGETS config DESTINATION lib/demo)",
        "install(FILES ${HEADERS} DESTINATION include/${PROJECT_NAME})",
    ])
    def test_cmake_text_that_installs_nothing_is_not_an_install_rule(self, tmp_path, lines):
        message, = self.cmake_loads_config(tmp_path, lines)
        assert "config/ is not installed: CMakeLists.txt has no entry for it, so config/params.yaml" in message

    @pytest.mark.parametrize("lines", [
        "install(DIRECTORY config DESTINATION share/${PROJECT_NAME})",
        "INSTALL(FILES config/params.yaml DESTINATION share/${PROJECT_NAME}/config)",
        "install(PROGRAMS config/params.yaml DESTINATION share/demo/config)",
        'install(DIRECTORY "config" DESTINATION share/demo)', "install(DIRECTORY [[config]] DESTINATION share/demo)",
        "set(DATA config)\ninstall(DIRECTORY ${DATA} DESTINATION share/demo)",
        "foreach(folder IN ITEMS config urdf)\n  install(DIRECTORY ${folder} DESTINATION share/demo)\nendforeach()",
        "macro(share folder)\n  install(DIRECTORY ${folder} DESTINATION share/demo)\nendmacro()\nshare(config)",
        "ament_auto_package(INSTALL_TO_SHARE config)", "add_subdirectory(config)", "install_share(config)",
        'set(NOTE "a # b \\" c")\ninstall(DIRECTORY config DESTINATION share/demo)',
        'message("say \\"hi\\" )")\ninstall(DIRECTORY config DESTINATION share/demo)',
        "message([=[ ( ]] ]=])\ninstall(DIRECTORY config DESTINATION share/demo)",
        "if(BUILD_TESTING)\n  install(DIRECTORY config DESTINATION share/demo)\nendif()",
        'install(CODE "file(INSTALL config DESTINATION x)")',
        "install(DIRECTORY source/config DESTINATION share/demo)",
        "configure_file(config/params.yaml.in ${CMAKE_CURRENT_BINARY_DIR}/share/params.yaml)\n"
        "install(DIRECTORY ${CMAKE_CURRENT_BINARY_DIR}/share/ DESTINATION share/demo)",
        "set(FLAGS -DA=\"b c\")\ninstall(DIRECTORY config DESTINATION share/demo)",
        "install(DIRECTORY launch\n# config",  # not closed: the text is read whole
        "#[[ config", 'message("config',
    ])
    def test_cmake_rule_that_names_the_directory_is_silent(self, tmp_path, lines):
        assert self.cmake_loads_config(tmp_path, lines) == []

    # Rules that install the directory without its name in CMakeLists.txt.

    LOOP = "foreach(folder ${folders})\n  install(DIRECTORY ${folder} DESTINATION share/demo)\nendforeach()"

    @pytest.mark.parametrize("lines", [
        "install(DIRECTORY . DESTINATION share/${PROJECT_NAME})",
        'install(DIRECTORY ./ DESTINATION share/${PROJECT_NAME} PATTERN ".git" EXCLUDE)',
        "install(DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR}/ DESTINATION share/${PROJECT_NAME})",
        "install(DIRECTORY ${PROJECT_SOURCE_DIR} DESTINATION share)",
        'install(DIRECTORY "${demo_SOURCE_DIR}/" DESTINATION share/demo)',
        "set(top ${CMAKE_CURRENT_SOURCE_DIR})\ninstall(DIRECTORY ${top}/ DESTINATION share/demo)",
        "file(GLOB folders *)\n" + LOOP,
        "file(GLOB folders LIST_DIRECTORIES true RELATIVE ${CMAKE_CURRENT_SOURCE_DIR} CONFIGURE_DEPENDS c*)\n" + LOOP,
        "file(GLOB_RECURSE files *.yaml)\ninstall(FILES ${files} DESTINATION share/demo)",
        "file(GLOB all */*.yaml)\nlist(APPEND files ${all})\ninstall(FILES ${files} DESTINATION share/demo)",
        "file(GLOB all */*.yaml)\nget_filename_component(folders ${all} DIRECTORY)\n" + LOOP,
        "function(share)\n  foreach(folder IN LISTS ARGN)\n    install(DIRECTORY ${folder} DESTINATION share/demo)\n"
        "  endforeach()\nendfunction()\nfile(GLOB all *)\nshare(${all})",
        "function(share)\n  cmake_parse_arguments(ARG \"\" \"\" \"FOLDERS\" ${ARGN})\n"
        "  install(DIRECTORY ${ARG_FOLDERS} DESTINATION share/demo)\nendfunction()\nfile(GLOB all *)\n"
        "share(FOLDERS ${all})",
        "set(end fig)\ninstall(DIRECTORY con${end} DESTINATION share/demo)",
    ], ids=["dot", "dot-slash", "source-dir", "project-source-dir", "named-source-dir", "variable", "glob",
            "glob-options", "glob-recurse", "list", "computed", "function", "parsed-arguments", "joined"])
    def test_cmake_rule_for_what_is_not_named_is_silent(self, tmp_path, lines):
        assert self.cmake_loads_config(tmp_path, lines) == []

    RULE = "install(DIRECTORY config DESTINATION share/demo)\n"

    @pytest.mark.parametrize("lines,files", [
        ("include(cmake/share.cmake)", {"cmake/share.cmake": RULE}),
        ("include(${CMAKE_CURRENT_LIST_DIR}/cmake/share.cmake)", {"cmake/share.cmake": RULE}),
        ("list(APPEND CMAKE_MODULE_PATH ${CMAKE_CURRENT_SOURCE_DIR}/cmake)\ninclude(Share)",
         {"cmake/Share.cmake": RULE}),
        ("include(cmake/a.cmake)", {
            "cmake/a.cmake": "include(${CMAKE_CURRENT_LIST_DIR}/b.cmake)\n", "cmake/b.cmake": RULE}),
        ("add_subdirectory(other)", {"other/CMakeLists.txt": "install(DIRECTORY ../config DESTINATION share/demo)\n"}),
        ("add_subdirectory(other)", {
            "other/CMakeLists.txt": "install(DIRECTORY ${PROJECT_SOURCE_DIR}/ DESTINATION share/demo)\n"}),
        ("install(SCRIPT cmake/share.cmake)", {"cmake/share.cmake": "file(INSTALL config DESTINATION x)\n"}),
        ("include(cmake/missing.cmake)", {}), ("include(../common/share.cmake)", {}), ("add_subdirectory(missing)", {}),
        ("include(cmake/large.cmake)", {"cmake/large.cmake": "#" * (checks.MAX_FILE_BYTES + 1)}),
    ], ids=["include", "list-dir", "module", "nested", "subdirectory", "subdirectory-source-dir", "script", "missing",
            "outside", "missing-subdirectory", "too-large"])
    def test_cmake_file_that_installs_or_cannot_be_read_is_silent(self, tmp_path, lines, files):
        assert self.cmake_loads_config(tmp_path, lines, files) == []

    @pytest.mark.parametrize("lines,files", [
        ("include(CTest)\ninclude(GNUInstallDirs)", {}),
        ("include(${other_DIR}/tools.cmake)", {}), ("include(cmake/local.cmake OPTIONAL)", {}),
        ("include(cmake/flags.cmake)", {"cmake/flags.cmake": "# config\nadd_compile_options(-Wall)\n"}),
        ("add_subdirectory(src)", {
            "src/CMakeLists.txt": "add_library(a config.cpp)\ninstall(TARGETS a DESTINATION lib)\n"}),
        ("add_subdirectory(src)", {"src/CMakeLists.txt": "install(DIRECTORY . DESTINATION share/demo/src)\n"}),
        ("include(cmake/again.cmake)", {"cmake/again.cmake": "include(cmake/again.cmake)\ninclude_guard()\n"}),
        ("file(GLOB files launch/*.py *.xml)\ninstall(FILES ${files} DESTINATION share/demo)", {}),
        ("file(GLOB_RECURSE files urdf/*.yaml)\ninstall(FILES ${files} DESTINATION share/demo)", {}),
        ("foreach(folder launch urdf)\n  install(DIRECTORY ${folder} DESTINATION share/demo)\nendforeach()", {}),
        ("set(folders ${folders} urdf)\ninstall(DIRECTORY ${folders} DESTINATION share/demo)", {}),
        ("install(DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR}/urdf DESTINATION share/demo)", {}),
        ("install(DIRECTORY ${other_DIR}/urdf DESTINATION share/demo)", {}),
    ], ids=["modules", "other-package", "optional", "include", "subdirectory", "subdirectory-dot", "itself", "glob",
            "glob-recurse", "foreach", "variable-of-itself", "source-dir", "other-package-files"])
    def test_cmake_files_that_can_be_read_are_judged(self, tmp_path, lines, files):
        message, = self.cmake_loads_config(tmp_path, lines, files)
        assert "config/ is not installed" in message

    @pytest.mark.parametrize("text", [
        "#[[" * (checks.MAX_FILE_BYTES // 3), "[[" * (checks.MAX_FILE_BYTES // 2),
        '"' * (checks.MAX_FILE_BYTES - 1),
        'a"' * (checks.MAX_FILE_BYTES // 2), "set(" * (checks.MAX_FILE_BYTES // 4), "\\" * (checks.MAX_FILE_BYTES - 1),
        "set(a ${b} ${b})\nset(b ${c} ${c})\nset(c ${a} x ${b})\n"
        + "install(FILES ${a}${b}${c} DESTINATION x)\n" * 9000,
        "".join(f"file(GLOB a *{n})\n" for n in range(20000)) + "install(FILES ${a} DESTINATION x)\n",
    ], ids=["comments", "brackets", "quotes", "words", "parentheses", "escapes", "variables", "patterns"])
    @pytest.mark.no_cover
    def test_cost_of_a_cmake_file_stays_linear(self, tmp_path, text):
        package = make_package(tmp_path, setup=False, files={"launch/demo.launch.py": LAUNCH})
        (package / "CMakeLists.txt").write_text(text)
        used = cpu_clock()
        found(tmp_path, "install-rules")
        assert used() < 5

    @pytest.mark.parametrize("before,data_files", [
        ("".join(f"def f{n}(a{n}):\n    return f{n + 1}(a{n})\n" for n in range(3000))
         + "def f3000(a3000):\n    return glob(a3000)\n", "f0('launch/*')"),
        ("def files(folder):\n" + "    glob(folder)\n" * 9000 + "    return glob(folder)\n" + "files('launch')\n" * 900,
         "files('launch')"),
        ("a = a\nb = c\nc = b\ndef again(a):\n    return again(a) + glob(a)\n", "again(b)"),
    ], ids=["chain-of-functions", "many-calls", "itself"])
    @pytest.mark.no_cover
    def test_cost_of_a_computed_setup_py_stays_linear(self, tmp_path, before, data_files):
        used = cpu_clock()
        self.setup_loads_config(tmp_path, data_files, before)
        assert used() < 5

    def with_config(self, tmp_path, name, text):
        package = make_package(tmp_path, installed=(), files={"launch/demo.launch.py": LAUNCH})
        (package / name).write_text(text)
        return found(tmp_path, "install-rules")

    def test_data_files_of_setup_cfg_install_the_directory(self, tmp_path):
        assert self.with_config(tmp_path, "setup.cfg",
                                "[options.data_files]\nshare/demo/launch =\n    launch/demo.launch.py\n") == []

    @pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib is Python 3.11+")
    def test_data_files_of_pyproject_install_the_directory(self, tmp_path):
        assert self.with_config(tmp_path, "pyproject.toml", "[tool.setuptools.data-files]\n"
                                "'share/demo/launch' = ['launch/demo.launch.py']\n") == []

    @pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib is Python 3.11+")
    @pytest.mark.parametrize("value", ["1979-05-27", "1979-05-27T07:32:00", "07:32:00"])
    def test_pyproject_data_files_with_a_date_is_read(self, tmp_path, value):
        issue, = self.with_config(tmp_path, "pyproject.toml", f"[tool.setuptools.data-files]\n'share/demo' = {value}\n")
        assert "launch/ is not installed: setup.py and pyproject.toml have no entry for it" in issue["message"]

    def test_setup_cfg_that_does_not_parse_is_not_judged(self, tmp_path):
        assert self.with_config(tmp_path, "setup.cfg", "[options\nbroken\n") == []
        _issues, skipped, _packages = checks.check_workspace(tmp_path)
        assert any("setup.cfg that does not parse" in note for note in skipped)

    def test_setup_cfg_that_installs_other_directories_names_both_files(self, tmp_path):
        issue, = self.with_config(tmp_path, "setup.cfg", "[options.data_files]\nshare/demo =\n    package.xml\n")
        assert "launch/ is not installed: setup.py and setup.cfg have no entry for it" in issue["message"]

    def test_cmake_build_type_reads_cmakelists_past_a_setup_py(self, tmp_path):
        package = make_package(tmp_path, installed=("launch",), files={"launch/demo.launch.py": LAUNCH})
        (package / "CMakeLists.txt").write_text("project(demo)\nament_package()\n")
        assert found(tmp_path, "install-rules") == []  # both build files and no build_type: not judged
        manifest = (package / "package.xml").read_text()
        (package / "package.xml").write_text(manifest.replace(
            "</package>", "  <export><build_type>ament_cmake</build_type></export>\n</package>"))
        issue, = found(tmp_path, "install-rules")
        assert issue["file"] == "demo/CMakeLists.txt"

    @pytest.mark.parametrize("build_types", [
        "<build_type>ament_cmake</build_type>", "<build_type>cmake</build_type>",
        "<build_type condition='$ROS_VERSION == 1'>catkin</build_type>"
        "<build_type condition='$ROS_VERSION == 2'>ament_cmake</build_type>",
    ], ids=["ament-cmake", "cmake", "catkin-for-ros-1"])
    def test_each_build_type_that_runs_cmake_reads_cmakelists(self, tmp_path, build_types):
        package = make_package(tmp_path, setup=False, files={"launch/demo.launch.py": LAUNCH})
        (package / "CMakeLists.txt").write_text("project(demo)\n")
        exports(package, build_types)
        issue, = found(tmp_path, "install-rules")
        assert "launch/ is not installed: CMakeLists.txt has no entry for it" in issue["message"]


class TestExecutables:
    def test_launch_names_an_executable_setup_does_not_define(self, tmp_path):
        make_package(tmp_path, files={
            "launch/demo.launch.py": LAUNCH.replace("executable='driver'", "executable='driver_node'")})
        issue, = found(tmp_path, "launch-executable")
        assert issue["severity"] == "error" and issue["file"] == "demo/launch/demo.launch.py"
        assert issue["line"] == 7
        assert "'driver_node' is not a console script of demo" in issue["message"]
        assert "setup.py defines: driver" in issue["message"]

    def test_executable_of_another_package_is_not_judged(self, tmp_path):
        make_package(tmp_path, files={
            "launch/demo.launch.py": LAUNCH.replace("package='demo'", "package='nav2_bringup'")})
        assert found(tmp_path) == []

    @pytest.mark.parametrize("entry_points", [
        "ENTRY_POINTS", "{'console_scripts': SCRIPTS}", "{'console_scripts': ['driver']}",
        "{'console_scripts': [NAME + ' = demo.driver:main']}"])
    def test_entry_points_that_are_not_literal_are_not_judged(self, tmp_path, entry_points):
        make_package(tmp_path, entry_points=entry_points, files={
            "launch/demo.launch.py": LAUNCH.replace("executable='driver'", "executable='other'")})
        assert found(tmp_path) == []

    def test_setup_without_console_scripts_defines_none(self, tmp_path):
        make_package(tmp_path, entry_points="{'pytest11': []}", files={"launch/demo.launch.py": LAUNCH})
        issue, = found(tmp_path, "launch-executable")
        assert "setup.py defines: none" in issue["message"]

    @pytest.mark.parametrize("setup", ["setup(", "print('no call')\n"])
    def test_setup_that_cannot_be_read_is_not_judged(self, tmp_path, setup):
        package = make_package(tmp_path, files={
            "launch/demo.launch.py": LAUNCH.replace("executable='driver'", "executable='other'")})
        (package / "setup.py").write_text("# launch config\n" + setup)
        assert found(tmp_path) == []

    @pytest.mark.parametrize("call", [
        "Node(**settings)", "Node(*positional, package='demo', executable='other')",
        "Node(package='demo', executable='other', namespace=LaunchConfiguration('ns'))",
        "Node(package='demo', executable=LaunchConfiguration('exe'))"])
    def test_launch_calls_that_cannot_be_read_are_not_judged(self, tmp_path, call):
        make_package(tmp_path, files={"launch/demo.launch.py": launch(call)})
        assert found(tmp_path) == []

    def test_launch_file_with_a_syntax_error_is_not_judged(self, tmp_path):
        make_package(tmp_path, files={"launch/demo.launch.py": "def generate_launch_description(:\n"})
        assert found(tmp_path) == []

    def test_python_file_in_a_launch_directory_is_a_launch_file(self, tmp_path):
        make_package(tmp_path, files={
            "launch/bringup.py": LAUNCH.replace("executable='driver'", "executable='other'")})
        assert [issue["check"] for issue in found(tmp_path)] == ["launch-executable"]

    # entry_points is read as Python builds the dict: later keys win, ** of a dict display is read in place.

    @pytest.mark.parametrize("entry_points,executable", [
        ("{**{'console_scripts': ['driver = demo.driver:main']}}", "driver"),
        ("{**{**{'console_scripts': ['driver = demo.driver:main']}}}", "driver"),
        ("{'console_scripts': ['old = demo.driver:main'], **{'console_scripts': ['driver = demo.driver:main']}}",
         "driver"),
        ("{'console_scripts': ['old = demo.driver:main'], 'console_scripts': ['driver = demo.driver:main']}",
         "driver"),
        ("{**EXTRA}", "other"), ("{CS: ['driver = demo.driver:main']}", "other"),
        ("{**{'console_scripts': SCRIPTS}}", "other"),
        ("{'console_scripts': ['driver = demo.driver:main'], **EXTRA}", "other"),
        ("{'console_scripts': ['other = demo.driver:main'], **EXTRA}", "other"),
    ])
    def test_entry_points_read_as_a_dict_display_are_silent(self, tmp_path, entry_points, executable):
        make_package(tmp_path, entry_points=entry_points, files={
            "launch/demo.launch.py": LAUNCH.replace("executable='driver'", f"executable='{executable}'")})
        assert found(tmp_path, "launch-executable") == []

    @pytest.mark.parametrize("entry_points", [
        "{'console_scripts': ['driver = demo.driver:main'], 'console_scripts': ['old = demo.driver:main']}",
        "{**EXTRA, 'console_scripts': ['old = demo.driver:main']}",
        "{**{'console_scripts': ['driver = demo.driver:main']}, 'console_scripts': ['old = demo.driver:main']}",
        "{1: [], 'console_scripts': ['old = demo.driver:main']}",
    ])
    def test_the_last_console_scripts_key_is_the_one_installed(self, tmp_path, entry_points):
        make_package(tmp_path, entry_points=entry_points, files={"launch/demo.launch.py": LAUNCH})
        issue, = found(tmp_path, "launch-executable")
        assert "(setup.py defines: old)" in issue["message"]

    @pytest.mark.parametrize("key,no_group", [
        ("f'{package_name}.plugins'", True), ("package_name + '.plugins'", True), ("f'{package_name}.' + KIND", True),
        ("package_name + '_scripts'", False), ("KIND", False),
    ])
    @pytest.mark.parametrize("before", [False, True], ids=["after", "before"])
    def test_a_computed_key_with_a_dot_is_neither_script_group(self, tmp_path, key, no_group, before):
        groups = ["'console_scripts': ['driver = demo.driver:mian']", f"{key}: ['a = demo.driver:main']"]
        self.with_groups(tmp_path, "import os\npackage_name = 'demo'\nKIND = os.environ['KIND']\n",
                         "{%s}" % ", ".join(reversed(groups) if before else groups), "drvier")
        expected = {"entry-point", "launch-executable"} if no_group else {"entry-point"} if before else set()
        assert {issue["check"] for issue in found(tmp_path)} == expected

    # What setuptools installs into lib/<package> besides console scripts is runnable too.

    def installed(self, tmp_path, executable, keywords="", setup_cfg=None, pyproject=None, build_type=None):
        package = make_package(tmp_path, setup=False, files={
            "launch/demo.launch.py": LAUNCH.replace("executable='driver'", f"executable='{executable}'"),
            "scripts/watchdog": "#!/usr/bin/env python3\n"})
        (package / "setup.py").write_text(
            "import os\nfrom setuptools import setup\n\npackage_name = 'demo'\n\nsetup(\n    name=package_name,\n"
            f"    {keywords}\n    entry_points={{'console_scripts': ['driver = demo.driver:main']}},\n)\n")
        for name, text in (("setup.cfg", setup_cfg), ("pyproject.toml", pyproject)):
            if text is not None:
                (package / name).write_text(text)
        if build_type:
            exports(package, f"<build_type>{build_type}</build_type>")
        return found(tmp_path, "launch-executable")

    @pytest.mark.parametrize("keywords,setup_cfg,pyproject", [
        ("scripts=['scripts/watchdog'],", None, None),
        ("data_files=[('lib/demo', ['scripts/watchdog'])],", None, None),
        ("data_files=[('lib/' + package_name, ['scripts/watchdog'])],", None, None),
        ("data_files=[(os.path.join('lib', package_name), ['scripts/watchdog'])],", None, None),
        ("", "[options]\nscripts =\n    scripts/watchdog\n", None),
        ("", "[options.entry_points]\nconsole_scripts =\n    watchdog = demo.driver:main\n", None),
        ("", "[options]\nscripts = scripts/other, scripts/watchdog\n", None),
        ("", "[options.data_files]\nlib/demo = scripts/other, scripts/watchdog\n", None),
        ("", "[options.entry_points]\ngui_scripts =\n    watchdog = demo.driver:main\n", None),
        pytest.param("", None, "[project.gui-scripts]\nwatchdog = 'demo.driver:main'\n",
                     marks=pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib is Python 3.11+")),
        pytest.param("", None, "[project.scripts]\nwatchdog = 'demo.driver:main'\n",
                     marks=pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib is Python 3.11+")),
        pytest.param("", None, "[tool.setuptools]\nscript-files = ['scripts/watchdog']\n",
                     marks=pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib is Python 3.11+")),
    ], ids=["scripts", "data-files", "data-files-plus", "data-files-join", "cfg-scripts", "cfg-entry-points",
            "cfg-scripts-comma", "cfg-data-files-comma", "cfg-gui-scripts", "pyproject-gui-scripts", "pyproject",
            "pyproject-script-files"])
    def test_executable_installed_another_way_is_found(self, tmp_path, keywords, setup_cfg, pyproject):
        assert self.installed(tmp_path, "watchdog", keywords, setup_cfg, pyproject) == []

    # setup.cfg is read with configparser.ConfigParser and its keys as the setuptools of each distribution reads them.

    @pytest.mark.parametrize("setup_cfg,executable", [
        ("[options.entry_points]\nconsole_scripts = other = demo.driver:main, watchdog = demo.driver:main\n",
         "watchdog"),
        ("[options.entry_points]\nconsole-scripts =\n    watchdog = demo.driver:main\n", "watchdog"),
        ("[DEFAULT]\npkg = demo\n\n[options.entry_points]\nconsole_scripts =\n"
         "    %(pkg)s_watchdog = demo.driver:main\n", "demo_watchdog"),
        ("[options.data_files]\n./lib/demo =\n    scripts/watchdog\n", "watchdog"),
        ("[options.entry_points]\nconsole_scripts =\n    old = demo.driver:main\n"
         "console-scripts =\n    watchdog = demo.driver:main\n", "watchdog"),
    ], ids=["one-line-comma", "dashed-key", "interpolated-name", "dot-destination", "last-of-two-spellings"])
    def test_setup_cfg_is_read_as_setuptools_reads_it(self, tmp_path, setup_cfg, executable):
        assert self.installed(tmp_path / "right", executable, setup_cfg=setup_cfg) == []
        issue, = self.installed(tmp_path / "wrong", executable + "s", setup_cfg=setup_cfg)
        assert f"setup.cfg installs: {'other, ' if 'other' in setup_cfg else ''}{executable})" in issue["message"]

    def test_a_setup_cfg_key_in_capitals_is_another_key(self, tmp_path):
        setup_cfg = "[options.entry_points]\nConsole_Scripts =\n    watchdog = demo.driver:main\n"
        issue, = self.installed(tmp_path, "watchdog", setup_cfg=setup_cfg)
        assert "'watchdog' is not a console script of demo (setup.py defines: driver);" in issue["message"]

    def test_what_the_build_requires_does_not_matter_beside_entry_points(self, tmp_path):
        issue, = self.installed(tmp_path, "watchdog", "setup_requires=['pytest-runner'],",
                                "[options]\nsetup_requires =\n    pytest-runner\n",
                                "[build-system]\nrequires = ['setuptools', 'numpy']\nbuild-backend = 'backend'\n")
        assert "'watchdog' is not a console script of demo (setup.py defines: driver);" in issue["message"]

    def test_an_interpolated_module_leaves_the_names_readable(self, tmp_path):
        setup_cfg = ("[DEFAULT]\npkg = demo\n\n[options.entry_points]\nconsole_scripts =\n"
                     "    watchdog = %(pkg)s.driver:main\n")
        issue, = self.installed(tmp_path, "watchdgo", setup_cfg=setup_cfg)
        assert "(setup.py defines: driver; setup.cfg installs: watchdog)" in issue["message"]

    @pytest.mark.parametrize("section", ["options.entry_points", "options.data_files"])
    def test_setup_cfg_that_setuptools_cannot_expand_is_not_judged(self, tmp_path, section):
        make_package(tmp_path, installed=(), files={
            "launch/demo.launch.py": LAUNCH.replace("executable='driver'", "executable='watchdog'"),
            "setup.cfg": f"[{section}]\nconsole_scripts =\n    %(nowhere)s = demo.driver:main\n"})
        checks_found = {issue["check"] for issue in found(tmp_path)}
        assert "launch-executable" not in checks_found
        assert ("install-rules" in checks_found) is (section == "options.entry_points")

    @pytest.mark.no_cover
    @pytest.mark.parametrize("levels,options", [
        (8, "[options]\nscripts = %(a8)s\n"), (8, "[options.data_files]\nshare/demo = %(a8)s\n"),
        (5, "[options.data_files]\n" + "".join(f"share/{index} = %(a5)s\n" for index in range(500))),
        (0, f"long = {'%%' * 200_000}\n[options]\nscripts = {'%(long)s' * 5}\n"),
        (0, f"[options]\nscripts = {'%(' * 60_000}\n"), (0, f"[options]\nscripts = {'%(' * 200_000})\n"),
    ], ids=["one-option", "data-files", "many-options", "long-value", "unclosed", "closed-once"])
    def test_setup_cfg_that_stands_for_far_more_text_is_not_judged(self, tmp_path, levels, options):
        names = "".join(f"a{level} = {f'%(a{level - 1})s' * 7}\n" for level in range(1, levels + 1))
        make_package(tmp_path, files={"launch/demo.launch.py": MISSPELT,
                                      "setup.cfg": f"[DEFAULT]\na0 = xxxxxxxxxx\n{names}{options}"})
        make_package(tmp_path, name="other", files={"launch/other.launch.py": MISSPELT.replace("demo", "other")})
        used = cpu_clock()
        issues = found(tmp_path, "launch-executable")
        assert used() < 2.0
        assert [issue["file"] for issue in issues] == ["other/launch/other.launch.py"]

    @pytest.mark.parametrize("name,text", [
        ("setup.cfg", "[options]\ncmdclass =\n    install = demo.build.Install\n"),
        pytest.param("pyproject.toml", "[tool.setuptools]\ncmdclass = {install = 'demo.build.Install'}\n",
                     marks=pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib is Python 3.11+")),
    ])
    def test_a_cmdclass_outside_setup_py_is_not_judged_either(self, tmp_path, name, text):
        package = make_package(tmp_path, files={
            "launch/demo.launch.py": LAUNCH.replace("executable='driver'", "executable='helper'"), name: text})
        assert found(tmp_path, "launch-executable") == []
        (package / name).write_text(text.replace("cmdclass", "zip-safe" if name != "setup.cfg" else "zip_safe"))
        issue, = found(tmp_path, "launch-executable")
        assert "'helper' is not a console script of demo (setup.py defines: driver)" in issue["message"]

    @pytest.mark.parametrize("keywords,setup_cfg,build_type", [
        ("data_files=[(destination(), ['scripts/watchdog'])],", None, None),
        ("scripts=SCRIPTS,", None, None),
        ("", "[options]\nscripts = a\nscripts = b\n", None),
        ("cmdclass={'install': Custom},", None, None),
        ("", None, "ament_cmake"),
        ("", "[options]\nscripts = file: scripts.txt\n", None),
        ("", "[options.data_files]\nlib/demo = scripts/*\n", None),
        ("", "[options]\nentry_points = file: entry_points.cfg\n", None),
        ("", None, "ament_python</build_type><build_type>catkin"),
    ], ids=["computed-destination", "scripts-name", "cfg-duplicate", "cmdclass", "ament-cmake", "cfg-file",
            "cfg-glob", "cfg-entry-points-file", "two-build-types"])
    def test_what_installs_executables_that_cannot_be_read_is_not_judged(
            self, tmp_path, keywords, setup_cfg, build_type):
        assert self.installed(tmp_path, "watchdgo", keywords, setup_cfg, build_type=build_type) == []

    # A manifest shared with ROS 1 gives a build type for each; catkin_pkg leaves out the one whose condition is false.

    @pytest.mark.parametrize("build_types,judged", [
        ("<build_type condition='$ROS_VERSION == 1'>catkin</build_type>"
         "<build_type condition='$ROS_VERSION == 2'>ament_python</build_type>", True),
        ("<build_type condition='$ROS_VERSION==&quot;1&quot;'>catkin</build_type><build_type>ament_python</build_type>",
         True),
        ("<build_type>ament_python</build_type><build_type condition='$ROS_VERSION != 2'>catkin</build_type>", True),
        ("<build_type>ament_python</build_type><build_type condition='$ROS_VERSION != 1'>ament_cmake</build_type>",
         False),
        ("<build_type condition='$ROS_DISTRO == noetic'>catkin</build_type><build_type>ament_python</build_type>",
         False),
        ("<build_type condition='$ROS_VERSION == 1'>catkin</build_type>", False),
    ], ids=["one-for-each", "quoted", "not-2", "both-for-ros-2", "other-condition", "none-for-ros-2"])
    def test_a_build_type_for_ros_1_is_left_out(self, tmp_path, build_types, judged):
        package = make_package(tmp_path, files={
            "launch/demo.launch.py": LAUNCH.replace("executable='driver'", "executable='drvier'")})
        exports(package, build_types)
        assert len(found(tmp_path, "launch-executable")) == judged

    @pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib is Python 3.11+")
    @pytest.mark.parametrize("pyproject", [
        "tool = 1\n", "[project]\nscripts = 'watchdog'\n", "[project]\ndynamic = 'scripts'\n",
        "[project]\ndynamic = ['scripts']\n", "[tool.setuptools.data-files]\n'lib/demo' = 'scripts/watchdog'\n",
        "[project\n", "[tool.setuptools.data-files]\n'lib/demo' = ['scripts/*']\n",
        "[tool.setuptools]\nscript-files = 'scripts/watchdog'\n", "[project]\ngui-scripts = 'watchdog'\n",
    ], ids=["tool-not-a-table", "scripts-not-a-table", "dynamic-not-a-list", "dynamic-scripts", "files-not-a-list",
            "broken", "glob", "script-files-not-a-list", "gui-scripts-not-a-table"])
    def test_pyproject_that_cannot_be_read_as_setuptools_does_is_not_judged(self, tmp_path, pyproject):
        assert self.installed(tmp_path, "watchdgo", pyproject=pyproject) == []

    def test_pyproject_without_tomllib_is_not_judged_and_noted(self, tmp_path, monkeypatch):
        monkeypatch.setitem(sys.modules, "tomllib", None)
        make_package(tmp_path, files={
            "launch/demo.launch.py": LAUNCH.replace("executable='driver'", "executable='watchdgo'"),
            "pyproject.toml": "[project]\nname = 'demo'\n"})
        issues, skipped, _packages = checks.check_workspace(tmp_path)
        assert [issue for issue in issues if issue["check"] in ("launch-executable", "install-rules")] == []
        assert any("pyproject.toml (reading it needs Python 3.11 or newer)" in note for note in skipped)

    @pytest.mark.parametrize("text,read", [
        ("[tool.black]\nline-length = 100\n", True), ("[build-system]\nrequires = ['setuptools']\n", True),
        ("[tool.projector]\nx = 1\n", True), ("", True),
        ("[tool.setuptools]\nscript-files = ['bin/x']\n", False), ("[ 'tool' . \"setuptools\" ]\nx = 1\n", False),
        ("project = {name = 'demo'}\n", False), ("project.name = 'demo'\n", False), ("[[project.x]]\n", False),
        ("tool.setuptools.script-files = ['bin/x']\n", False), ("[tool]\nsetuptools.x = 1\n", False),
        ("tool = {setuptools = {}}\n", False),
    ])
    def test_pyproject_that_cannot_name_a_script_needs_no_tomllib(self, tmp_path, monkeypatch, text, read):
        monkeypatch.setitem(sys.modules, "tomllib", None)
        make_package(tmp_path, files={
            "launch/demo.launch.py": LAUNCH.replace("executable='driver'", "executable='watchdgo'"),
            "pyproject.toml": text})
        issues, skipped, _packages = checks.check_workspace(tmp_path)
        assert len([issue for issue in issues if issue["check"] == "launch-executable"]) == read
        assert any("pyproject.toml" in note for note in skipped) is not read

    # setuptools writes a script for each gui_scripts entry as for console_scripts (easy_install.py get_args).

    @pytest.mark.parametrize("group,executable,shown", [
        ("['watchdog = demo.driver:main']", "watchdog", None), ("SCRIPTS", "watchdgo", None),
        ("['watchdog = demo.driver:main']", "watchdgo", "(setup.py defines: driver; setup.py installs: watchdog)"),
    ], ids=["installed", "not-written-out", "misspelt"])
    def test_gui_scripts_are_installed_too(self, tmp_path, group, executable, shown):
        make_package(tmp_path, entry_points=(
            "{'console_scripts': ['driver = demo.driver:main'], 'gui_scripts': %s}" % group), files={
            "launch/demo.launch.py": LAUNCH.replace("executable='driver'", f"executable='{executable}'")})
        messages = [issue["message"] for issue in found(tmp_path, "launch-executable")]
        assert len(messages) == (shown is not None) and all(shown in message for message in messages)

    @pytest.mark.parametrize("before,entry_points", [
        ("GUI = groups()", "{**GUI, 'console_scripts': ['driver = demo.driver:main']}"),
        ("from demo.groups import GUI", "{**GUI, 'console_scripts': ['driver = demo.driver:main']}"),
        ("GUI = {}\nGUI['gui_scripts'] = ['viewer = demo.driver:main']",
         "{**GUI, 'console_scripts': ['driver = demo.driver:main']}"),
        ("", "{**groups(), 'console_scripts': ['driver = demo.driver:main']}"),
        ("", "{'gui' + '_scripts': ['viewer = demo.driver:main'], 'console_scripts': ['driver = demo.driver:main']}"),
        ("GUI = {**GUI}", "{**GUI, 'console_scripts': ['driver = demo.driver:main']}"),
    ], ids=["call", "import", "item-stored", "unpacked-call", "computed-key", "of-itself"])
    def test_gui_scripts_that_may_be_unpacked_are_not_judged(self, tmp_path, before, entry_points):
        self.with_groups(tmp_path, before, entry_points, "viewer")
        assert found(tmp_path, "launch-executable") == []

    @pytest.mark.parametrize("entry_points", [
        "{**GUI, 'console_scripts': ['driver = demo.driver:main']}",
        "{**{**GUI}, 'console_scripts': ['driver = demo.driver:main']}",
        "{**GUI, **OTHER, **OTHER, **OTHER, **OTHER, 'console_scripts': ['driver = demo.driver:main']}",
    ])
    def test_gui_scripts_unpacked_from_a_named_dict_are_read(self, tmp_path, entry_points):
        before = "GUI = {'gui_scripts': ['viewer = demo.driver:main']}\nOTHER = {'pytest11': []}"
        self.with_groups(tmp_path / "right", before, entry_points, "viewer")
        assert found(tmp_path / "right", "launch-executable") == []
        self.with_groups(tmp_path / "wrong", before, entry_points, "veiwer")
        issue, = found(tmp_path / "wrong", "launch-executable")
        assert "(setup.py defines: driver; setup.py installs: viewer)" in issue["message"]

    def test_groups_that_are_all_written_out_are_still_judged(self, tmp_path):
        self.with_groups(tmp_path, "OTHER = {'pytest11': []}",
                         "{**OTHER, 'console_scripts': ['driver = demo.driver:main']}", "viewer")
        issue, = found(tmp_path, "launch-executable")
        assert "(setup.py defines: driver)" in issue["message"]

    @pytest.mark.no_cover
    @pytest.mark.parametrize("innermost,judged", [("{'pytest11': []}", True), ("{**other.groups()}", False)])
    def test_a_dict_that_is_named_many_times_is_read_once(self, tmp_path, innermost, judged):
        before = f"C = {innermost}\nB = {{{'**C, ' * 250}}}\nA = {{{'**B, ' * 250}}}\n"
        make_package(tmp_path, name="other", files={"launch/other.launch.py": MISSPELT.replace("demo", "other")})
        used = cpu_clock()
        self.with_groups(tmp_path, before, "{%s'console_scripts': ['driver = demo.driver:main']}" % ("**A, " * 250),
                         "drvier")
        issues = found(tmp_path, "launch-executable")
        assert used() < 2.0
        assert [issue["file"] for issue in issues] == ["demo/launch/demo.launch.py"] * judged + [
            "other/launch/other.launch.py"]

    def with_groups(self, root, before, entry_points, executable):
        package = make_package(root, entry_points=entry_points, files={
            "launch/demo.launch.py": LAUNCH.replace("executable='driver'", f"executable='{executable}'")})
        setup = (package / "setup.py").read_text()
        assert setup.count("\nsetup(") == 1
        (package / "setup.py").write_text(setup.replace("\nsetup(", f"\n{before}\n\nsetup("))

    # data_files built step by step: setup() gets what the list holds by then.

    def built(self, tmp_path, executable, change, start="[('share/' + package_name, ['package.xml'])]"):
        package = make_package(tmp_path, setup=False, files={
            "launch/demo.launch.py": LAUNCH.replace("executable='driver'", f"executable='{executable}'")})
        (package / "setup.py").write_text(
            "import os\nfrom glob import glob\nfrom setuptools import setup\n\npackage_name = 'demo'\n"
            f"data_files = {start}\n{change}\n\nsetup(\n    name=package_name, data_files=data_files,\n"
            "    entry_points={'console_scripts': ['driver = demo.driver:main']},\n)\n")
        return [issue["message"] for issue in found(tmp_path, "launch-executable")]

    ENTRY = "('lib/' + package_name, ['scripts/watchdog'])"

    @pytest.mark.parametrize("change", [
        f"data_files.append({ENTRY})", f"data_files.extend([{ENTRY}])", f"data_files.insert(0, {ENTRY})",
        f"data_files += [{ENTRY}]", f"if os.path.isdir('scripts'):\n    data_files.append({ENTRY})",
        f"MORE = [{ENTRY}]\ndata_files += MORE", f"MORE = [{ENTRY}]\ndata_files.extend(MORE)",
        f"list.append(data_files, {ENTRY})", f"MORE = [{ENTRY}]\nlist.extend(data_files, MORE)",
        "data_files.append(('./lib/' + package_name + '/', ['scripts/watchdog']))",
    ], ids=["append", "extend", "insert", "iadd", "if-append", "iadd-name", "extend-name", "list-append",
            "list-extend", "dot-destination"])
    def test_what_is_added_to_data_files_later_is_installed(self, tmp_path, change):
        assert self.built(tmp_path, "watchdog", change) == []
        message, = self.built(tmp_path / "other", "watchdgo", change)
        assert "(setup.py defines: driver; setup.py installs: watchdog)" in message

    # A list bound again, or put into another one: a misspelt console script stays reported.

    @pytest.mark.parametrize("change", [
        "try:\n    from extra import data_files\nexcept ImportError:\n    pass",
        "for data_files in [data_files]:\n    pass", "groups = []\ngroups.append(data_files)",
    ], ids=["import", "for", "put-into-another"])
    def test_a_misspelt_console_script_beside_a_list_bound_again_is_reported(self, tmp_path, change):
        message, = self.built(tmp_path, "drvier", change)
        assert "'drvier' is not a console script of demo (setup.py defines: driver);" in message

    @pytest.mark.parametrize("change", [
        "for path in glob('scripts/*'):\n    data_files.append(('lib/' + package_name, [path]))",
        "data_files += collect()", "data_files.extend(collect())", f"data_files[0] = {ENTRY}",
        f"data_files[:] = [{ENTRY}]", "data_files *= 2", "add = data_files.append\nadd(entry())",
        "add_files(data_files, 'scripts')", "helper.fill(files=data_files)", "data_files.append(*entries)",
        f"data_files.__iadd__([{ENTRY}])", "destination = 'lib/'\ndestination += package_name\n"
        "data_files.append((destination, ['scripts/watchdog']))",
    ], ids=["loop", "iadd-call", "extend-call", "item", "slice", "imul", "bound-method", "argument", "keyword",
            "starred", "dunder-iadd", "destination-iadd"])
    def test_data_files_changed_in_a_way_that_is_not_read_are_not_judged(self, tmp_path, change):
        assert self.built(tmp_path, "watchdog", change) == []

    @pytest.mark.parametrize("change", [
        "", "print(len(data_files))", "data_files.append((os.path.join('share', package_name), glob('launch/*.py')))",
        "for path in glob('config/*'):\n    data_files.append((f'share/{package_name}/config', [path]))",
        "data_files += [('share/' + package_name + '/' + name, [name]) for name in ('a', 'b')]", "data_files.sort()",
    ], ids=["unchanged", "read", "share", "share-loop", "share-iadd", "sorted"])
    def test_what_is_added_elsewhere_does_not_hide_a_missing_executable(self, tmp_path, change):
        message, = self.built(tmp_path, "watchdog", change)
        assert "(setup.py defines: driver)" in message

    # The first directory of a destination is enough: what is not installed into lib/ is not run by launch.

    @pytest.mark.parametrize("built,loop", [
        ("'{}/%s/launch' % package_name", ""), ("'{}/{{}}/launch'.format(package_name)", ""),
        ("str(Path('{}') / package_name / 'launch')", ""), ("Path('{}', package_name)", ""),
        ("'/'.join(['{}', package_name, 'launch'])", ""), ("os.path.normpath('{}/%s' % package_name)", ""),
        ("'{}/%s/%s' % (package_name, d)", "for d in ('launch', 'config')"),
        ("str(pathlib.Path('{}')" + " / 'x'" * 2 * sys.getrecursionlimit() + ")", ""),
    ], ids=["percent", "format", "pathlib", "path-of-two", "slash-join", "normpath", "comprehension", "long-chain"])
    @pytest.mark.parametrize("first,reported", [("share", True), ("lib", False), ("./", False)])
    def test_a_destination_whose_first_directory_is_written_out(self, tmp_path, built, loop, first, reported):
        issues = self.installed(tmp_path, "watchdgo",
                                f"data_files=[({built.format(first)}, glob('launch/*')) {loop}],")
        assert ["(setup.py defines: driver)" in issue["message"] for issue in issues] == [True] * reported

    @pytest.mark.parametrize("target,reported", [
        ("os.path.join('share', package_name, path)", True), ("os.path.join('lib', package_name, path)", False),
        ("os.path.join(target, path)", False), ("str(target)", False), ("os.path.join(path, 'share')", False),
        ("'%s/launch' % path", False), ("'{}/{}'.format('share', path)", False), ("'share%s' % path", False),
        ("Path('.') / path", False), ("'/'.join(['', path])", False), ("','.join(['share', path])", False),
        ("Path('.', path)", False), ("'/'.join(path)", False),
    ])
    def test_a_destination_held_in_a_variable_of_a_loop(self, tmp_path, target, reported):
        change = f"for path, _, files in os.walk('x'):\n    target = {target}\n    data_files.append((target, files))"
        assert len(self.built(tmp_path, "watchdog", change)) == reported

    @pytest.mark.parametrize("change", [
        f"for target, files in [{ENTRY}]:\n    data_files.append((target, files))",
        f"data_files += [(target, files) for target, files in [{ENTRY}]]",
        "def add(target, files):\n    data_files.append((target, files))\n\n\nadd(*%s)" % ENTRY,
    ], ids=["loop", "comprehension", "parameter"])
    def test_a_variable_of_the_same_name_may_hold_another_destination(self, tmp_path, change):
        computed = "for path, _, files in os.walk('x'):\n    target = os.path.join('share', path)\n"
        assert self.built(tmp_path, "watchdog", computed + change) == []

    def test_destinations_a_function_works_out_are_not_judged(self, tmp_path):
        change = ("def package_files(data_files, folders):\n    for folder in folders:\n"
                  "        for path, _, files in os.walk(folder):\n"
                  "            data_files.append((os.path.join('share', package_name, path), files))\n"
                  "    return data_files\n\n\ndata_files = package_files(data_files, ['launch/', 'config/'])")
        assert self.built(tmp_path, "watchdog", change) == []

    @pytest.mark.parametrize("keywords,setup_cfg,shown", [
        ("scripts=['scripts/watchdog'],", None, "(setup.py defines: driver; setup.py installs: watchdog)"),
        ("data_files=[('share/' + package_name, [f]) for f in ['package.xml']],", None,
         "(setup.py defines: driver)"),
        ("", "[options]\nscripts =\n    scripts/watchdog\n",
         "(setup.py defines: driver; setup.cfg installs: watchdog)"),
    ])
    def test_a_name_none_of_them_installs_is_still_reported(self, tmp_path, keywords, setup_cfg, shown):
        issue, = self.installed(tmp_path, "watchdgo", keywords, setup_cfg)
        assert shown in issue["message"]

    # A chain of + longer than Python's recursion limit: Python builds it, so the check reads it.
    # The parser of Python 3.11 gives up at three times the limit, less three for each frame it is called from.
    LONG = 2 * sys.getrecursionlimit()

    @pytest.mark.parametrize("keywords", [
        "data_files=[('lib/demo'" + " + ''" * LONG + ", ['scripts/watchdog'])],",
        "data_files=[('lib/demo', ['scripts/watchdog'])]" + " + []" * LONG + ",",
    ], ids=["destination", "list"])
    def test_long_chain_of_additions_is_read(self, tmp_path, keywords):
        assert self.installed(tmp_path, "watchdog", keywords) == []
        issue, = self.installed(tmp_path / "other", "watchdgo", keywords)
        assert "(setup.py defines: driver; setup.py installs: watchdog)" in issue["message"]

    def test_long_chain_whose_start_is_written_out_is_read(self, tmp_path):
        keywords = "data_files=[('share/' + name()" + " + ''" * self.LONG + ", ['scripts/watchdog'])],"
        issue, = self.installed(tmp_path, "watchdgo", keywords)
        assert "(setup.py defines: driver)" in issue["message"]

    def test_unreadable_data_files_keep_the_entry_point_check(self, tmp_path):
        package = make_package(tmp_path, setup=False, files={"launch/demo.launch.py": LAUNCH})
        (package / "setup.py").write_text(
            "from setuptools import setup\nsetup(name='demo', data_files=collect(),\n"
            "      entry_points={'console_scripts': ['driver = demo.driver:missing']})\n")
        assert [issue["check"] for issue in found(tmp_path) if "executable" in issue["check"] or (
            issue["check"] == "entry-point")] == ["entry-point"]


PYPROJECT_READ = pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib is Python 3.11+")


class TestSetupWithoutEntryPoints:
    """setup() without the entry_points keyword declares none; what the other setup files install decides."""

    DECLARED = "    driver = demo.driver:main\n"
    IN_LIB = "('lib/demo', ['scripts/driver'])"

    def messages(self, root, executable, keywords="", before="", setup=None, setup_cfg=None, pyproject=None,
                 build_type=None, cmake=None):
        package = make_package(root, setup=False, files={
            "launch/demo.launch.py": LAUNCH.replace("executable='driver'", f"executable='{executable}'"),
            "scripts/driver": "#!/usr/bin/env python3\n"})
        text = setup or f"from setuptools import setup\n{before}\nsetup(name='demo', {keywords})\n"
        assert "entry_points=" not in text
        for name, content in (("setup.py", text), ("setup.cfg", setup_cfg), ("pyproject.toml", pyproject),
                              ("CMakeLists.txt", cmake)):
            if content is not None:
                (package / name).write_text(content)
        if build_type:
            manifest = (package / "package.xml").read_text()
            (package / "package.xml").write_text(manifest.replace(
                "</package>", f"  <export><build_type>{build_type}</build_type></export>\n</package>"))
        return [issue["message"] for issue in found(root, "launch-executable")]

    # What installs `driver`, and what the report says of it when the launch file names another executable.
    INSTALLERS = [
        pytest.param({"setup_cfg": "[options.entry_points]\nconsole_scripts =\n" + DECLARED},
                     "setup.py defines: none; setup.cfg installs: driver", id="setup-cfg"),
        pytest.param({"keywords": "scripts=['scripts/driver']"},
                     "setup.py defines: none; setup.py installs: driver", id="scripts"),
        pytest.param({"keywords": f"data_files=[{IN_LIB}]"},
                     "setup.py defines: none; setup.py installs: driver", id="data-files"),
        pytest.param({"keywords": "data_files=[('./lib/demo', ['scripts/driver'])]"},
                     "setup.py defines: none; setup.py installs: driver", id="data-files-dot"),
        pytest.param({"setup_cfg": "[options]\nscripts =\n    scripts/driver\n"},
                     "setup.py defines: none; setup.cfg installs: driver", id="cfg-scripts"),
        pytest.param({"pyproject": "[project.scripts]\ndriver = 'demo.driver:main'\n"},
                     "setup.py defines: none; pyproject.toml installs: driver", id="pyproject", marks=PYPROJECT_READ),
        pytest.param({"pyproject": "[project.entry-points.console_scripts]\ndriver = 'demo.driver:main'\n"},
                     "setup.py defines: none; pyproject.toml installs: driver", id="pyproject-console-group",
                     marks=PYPROJECT_READ),
        pytest.param({"pyproject": "[project.entry-points]\ngui_scripts = {driver = 'demo.driver:main'}\n"},
                     "setup.py defines: none; pyproject.toml installs: driver", id="pyproject-gui-group",
                     marks=PYPROJECT_READ),
        pytest.param({"setup": "import setuptools\nsetuptools.setup(name='demo', scripts=['scripts/driver'])\n"},
                     "setup.py defines: none; setup.py installs: driver", id="module-setup"),
        pytest.param({"setup": "try:\n    from setuptools import setup\nexcept ImportError:\n"
                               "    from distutils.core import setup\n"
                               "setup(name='demo', scripts=['scripts/driver'])\n"},
                     "setup.py defines: none; setup.py installs: driver", id="import-fallback"),
        pytest.param({"keywords": "scripts=['scripts/driver'], setup_requires=['setuptools>=30', 'wheel'], "
                                  "options={'build_scripts': {'executable': '/usr/bin/python3'}}",
                      "pyproject": "[build-system]\nrequires = [\n    'setuptools>=61', # the \"backend\"\n"
                                   "    \"wheel\"]\nbuild-backend = 'setuptools.build_meta'\n"},
                     "setup.py defines: none; setup.py installs: driver", id="setuptools-backend"),
        pytest.param({"before": f"files = []\nfiles.append({IN_LIB})", "keywords": "data_files=files"},
                     "setup.py defines: none; setup.py installs: driver", id="appended-list"),
        pytest.param({"before": f"files = []\nlist.append(files, {IN_LIB})", "keywords": "data_files=files"},
                     "setup.py defines: none; setup.py installs: driver", id="list-append"),
        pytest.param({"before": f"files = []\nfiles += [{IN_LIB}]\nfiles += []", "keywords": "data_files=files"},
                     "setup.py defines: none; setup.py installs: driver", id="grown-list"),
        pytest.param({"pyproject": "[tool.setuptools.data-files]\n'./lib/demo/' = ['scripts/driver']\n"},
                     "setup.py defines: none; pyproject.toml installs: driver", id="pyproject-data-files-dot",
                     marks=PYPROJECT_READ),
    ]

    @pytest.mark.parametrize("files,shown", INSTALLERS)
    def test_a_misspelt_executable_is_reported(self, tmp_path, files, shown):
        message, = self.messages(tmp_path, "drvier", **files)
        assert f"executable 'drvier' is not a console script of demo ({shown})" in message

    @pytest.mark.parametrize("files,shown", INSTALLERS)
    def test_the_installed_name_is_found(self, tmp_path, files, shown):
        assert self.messages(tmp_path, "driver", **files) == []

    def test_a_name_in_another_case_is_another_name(self, tmp_path):
        setup_cfg = "[options.entry_points]\nconsole_scripts =\n    Driver = demo.driver:main\n"
        message, = self.messages(tmp_path, "driver", setup_cfg=setup_cfg)
        assert "(setup.py defines: none; setup.cfg installs: Driver)" in message

    def test_nothing_declared_anywhere_is_reported_as_an_empty_dict_is(self, tmp_path):
        omitted = self.messages(tmp_path / "omitted", "driver")
        make_package(tmp_path / "empty", entry_points="{}", files={"launch/demo.launch.py": LAUNCH})
        assert omitted == [issue["message"] for issue in found(tmp_path / "empty", "launch-executable")]
        assert len(omitted) == 1 and "(setup.py defines: none)" in omitted[0]

    @pytest.mark.parametrize("files", [
        {"keywords": "**settings"}, {"keywords": "*settings"},
        {"setup": "from setuptools import setup\nsetup('demo')\n"},
        {"setup": "from setuptools import setup\nfrom catkin_pkg.python_setup import generate_distutils_setup\n"
                  "setup(**generate_distutils_setup(packages=['demo']))\n"},
        {"setup": "from skbuild import setup\nsetup(name='demo')\n"},
        {"setup": "def setup(name):\n    build(name)\n\n\nsetup(name='demo')\n"},
        {"setup": "from setuptools import *\nsetup(name='demo')\n"},
        {"before": "from demo_build import *"}, {"setup": "from .setuptools import setup\nsetup(name='demo')\n"},
        {"before": "import functools\nsetup = functools.partial(setup, **settings)"},
        {"setup": "import tools\ntools.setup(name='demo')\n"},
        {"setup": "import os\nfrom setuptools import setup\nif os.environ.get('ROS_VERSION') == '1':\n"
                  "    setup(name='demo')\nelse:\n    setup(name='demo', scripts=['scripts/driver'])\n"},
        {"keywords": "pbr=True", "setup_cfg": "[entry_points]\nconsole_scripts =\n" + DECLARED},
        {"keywords": "rust_extensions=[driver]"}, {"keywords": "distclass=Installer"},
        {"keywords": "cmdclass={'install': Install}"},
        {"keywords": "setup_requires='setupmeta'"}, {"keywords": "setup_requires=['setuptools', 'setupmeta>=3']"},
        {"keywords": "setup_requires=REQUIRES"},
        {"setup_cfg": "[options]\nsetup_requires =\n    setupmeta\n"},
        {"setup_cfg": "[options]\ncmdclass =\n    install = demo.build.Install\n"},
        {"setup_cfg": "[options]\nentry_points = file: entry_points.txt\n"},
        {"keywords": "scripts=SCRIPTS"}, {"keywords": "data_files=collect()"},
        {"keywords": "data_files=[('./' + path, files) for path, files in found]"},
        {"keywords": "data_files=[(f'./{path}', files) for path, files in found]"},
        {"keywords": "data_files=[(os.path.join('.', path), files) for path, files in found]"},
        {"before": f"files = []\nmore = files\nmore.append({IN_LIB})", "keywords": "data_files=files"},
        {"before": "from extra import files\n\n\ndef other():\n    files = []\n", "keywords": "data_files=files"},
        {"before": "files = [('lib/demo', [])]\nfor entry in files:\n    entry[1].append('scripts/driver')",
         "keywords": "data_files=files"},
        {"pyproject": "[build-system]\nrequires = ['poetry-core']\nbuild-backend = 'poetry.core.masonry.api'\n"},
        {"pyproject": "[build-system]\nrequires = ['setuptools']\nbuild-backend = 'backend'\nbackend-path = ['.']\n"},
        {"pyproject": "[build-system]\nrequires = ['setuptools', \"setuptools-rust\"]\n"
                      "build-backend = 'setuptools.build_meta'\n"},
        {"pyproject": "[build-system]\nrequires = ['''\nsetuptools-rust''']\n"},
        {"pyproject": "build-system = {requires = ['setuptools', 'pbr>=6']}\n"},
        pytest.param({"pyproject": "[project]\ndynamic = ['scripts']\n"}, marks=PYPROJECT_READ),
        pytest.param({"pyproject": "[project.entry-points]\nconsole_scripts = 'driver'\n"}, marks=PYPROJECT_READ),
        {"setup": "setup(\n"},
    ], ids=["kwargs", "args", "positional", "catkin", "skbuild", "local-setup", "star-import", "star-import-after",
            "relative-import", "wrapped-setup", "other-object", "two-calls", "pbr", "plugin-keyword", "distclass",
            "cmdclass", "setup-requires", "setup-requires-list", "setup-requires-name", "cfg-setup-requires",
            "cfg-cmdclass", "cfg-file", "computed-scripts", "computed-data-files", "computed-below-dot",
            "computed-below-dot-f-string", "computed-below-dot-join", "second-name", "name-of-a-function",
            "loop-over-entries", "poetry", "own-backend", "rust-plugin", "requires-over-two-lines",
            "inline-build-system", "dynamic", "group-not-a-table", "syntax-error"])
    def test_setup_that_may_be_given_more_is_not_judged(self, tmp_path, files):
        assert self.messages(tmp_path, "driver", **files) == []

    @pytest.mark.parametrize("line", [
        f"files: list = [{IN_LIB}]", f"with collected([{IN_LIB}]) as files:\n    pass",
        "try:\n    from extra import files\nexcept ImportError:\n    pass", "import extra as files",
        f"for files in [[{IN_LIB}]]:\n    pass", f"print(files := [{IN_LIB}])", f"files, more = [{IN_LIB}], []",
        f"*files, more = [{IN_LIB}, 0]", f"match [{IN_LIB}]:\n    case files:\n        pass",
        f"more = []\nmore.append(files)\nmore[0].append({IN_LIB})",
        f"more = []\nlist.append(more, files)\nmore[0].append({IN_LIB})",
        f"more = []\nmore.insert(0, files)\nmore[0].append({IN_LIB})",
        "more = []\nmore.extend(files)\nmore[0][1].append('scripts/driver')",
    ], ids=["annotated", "with", "import", "import-as", "for", "walrus", "tuple", "starred", "match", "appended",
            "list-append", "inserted", "extended"])
    def test_a_list_that_may_hold_more_is_not_judged(self, tmp_path, line):
        start = "files = [('lib/demo', ['scripts/other'])]"
        message, = self.messages(tmp_path / "start", "driver", "data_files=files", start)
        assert "(setup.py defines: none; setup.py installs: other)" in message
        assert self.messages(tmp_path / "more", "driver", "data_files=files", f"{start}\n{line}") == []

    @pytest.mark.parametrize("value", ["None", "GROUPS", "'[console_scripts]\\ndriver = demo.driver:main'"])
    def test_a_keyword_that_is_not_a_dict_is_not_an_omitted_one(self, tmp_path, value):
        make_package(tmp_path, entry_points=value, files={
            "launch/demo.launch.py": LAUNCH.replace("executable='driver'", "executable='other'")})
        assert found(tmp_path, "launch-executable") == []

    @pytest.mark.parametrize("build_type", ["ament_cmake", None])
    def test_a_package_cmake_may_build_is_not_judged(self, tmp_path, build_type):
        assert self.messages(tmp_path, "driver", build_type=build_type,
                             cmake="project(demo)\nament_package()\n") == []


SETUP_FOR_PACKAGES = """\
from setuptools import setup, find_packages, find_namespace_packages

package_name = 'demo'
setup(name=package_name, version='1', {packages}
      entry_points={{'console_scripts': ['go = demo.driver:main']}})
"""
MAIN = "def main():\n    print('ran')\n"


def package_files(root, files):
    """Write *files* and a package.xml into root/demo, with an empty demo/__init__.py."""
    package = root / "demo"
    manifest = '<?xml version="1.0"?>\n<package format="3">\n  <name>demo</name>\n</package>\n'
    for relative, text in {"package.xml": manifest, "demo/__init__.py": "", **files}.items():
        target = package / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return package


def installed_run(package, work):
    """What the script `go` of *package* prints or raises after a real setuptools install below *work*."""
    prefix = work / "prefix"
    environment = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    built = subprocess.run(
        [sys.executable, "setup.py", "-q", "install", "--prefix", str(prefix), "--single-version-externally-managed",
         "--record", str(work / "record")], cwd=package, env=environment, capture_output=True, text=True, timeout=60)
    assert built.returncode == 0, built.stderr
    script, = [path for path in prefix.rglob("go*") if path.is_file() and path.suffix in ("", ".py")][:1]
    libraries = {str(path.parent.parent) for path in prefix.rglob("demo/__init__.py")}
    ran = subprocess.run([sys.executable, str(script)], cwd=work, capture_output=True, text=True, timeout=60,
                         env={**environment, "PYTHONPATH": os.pathsep.join(libraries)})
    return ran.stdout.strip() or ran.stderr.strip().splitlines()[-1].split(":")[0]


class TestModuleBesideAPackageOfTheSameName:
    """demo/driver.py and demo/driver/__init__.py: Python reads the package when it is installed."""

    FIND, LIST = "packages=find_packages(),", "packages=['demo'],"
    # packages=, the text of driver.py and of driver/__init__.py (None: no such file), what the installed script does
    INSTALLED = [
        pytest.param(FIND, MAIN, "", "AttributeError", id="module-has-main"),
        pytest.param(FIND, "", MAIN, "ran", id="package-has-main"),
        pytest.param(FIND, MAIN, None, "ran", id="module-alone"),
        pytest.param(FIND, None, MAIN, "ran", id="package-alone"),
        pytest.param(LIST, MAIN, "", "ran", id="package-left-out"),
        pytest.param(LIST, "", MAIN, "AttributeError", id="package-left-out-has-main"),
        pytest.param("packages=find_packages(exclude=['demo.driver']),", MAIN, "", "ran", id="excluded"),
        pytest.param("packages=find_packages(include=['demo', 'demo.*']),", MAIN, "", "AttributeError", id="included"),
        pytest.param("packages=[package_name, package_name + '/driver'],", "", MAIN, "ran", id="slash-form"),
        pytest.param("packages=['demo'], package_data={'': ['py.typed']},", "", MAIN, "AttributeError",
                     id="data-that-is-no-code"),
    ]

    def files(self, packages, module, regular):
        files = {"setup.py": SETUP_FOR_PACKAGES.format(packages=packages), "demo/driver/data.txt": ""}
        files.update({name: text for name, text in (("demo/driver.py", module), ("demo/driver/__init__.py", regular))
                      if text is not None})
        return files

    @pytest.mark.parametrize("packages,module,regular,result", INSTALLED)
    def test_the_check_says_what_the_installed_script_does(self, tmp_path, packages, module, regular, result):
        package = package_files(tmp_path / "ws", self.files(packages, module, regular))
        messages = [issue["message"] for issue in found(tmp_path / "ws", "entry-point")]
        assert installed_run(package, tmp_path) == result
        assert len(messages) == (result != "ran"), messages

    @pytest.mark.parametrize("packages", [
        "packages=PACKAGES,", "packages=find_namespace_packages(),", "packages=find_packages('.'  + ''),",
        "packages=find_packages(exclude=EXCLUDED),", "packages=['demo'], package_data={'demo': ['driver/*']},",
        "packages=['demo'], include_package_data=True,", "packages=['demo'], py_modules=['demo.driver.__init__'],",
        "packages=find_packages(), package_dir={'demo': 'other'},", ""])
    @pytest.mark.parametrize("module,regular", [(MAIN, ""), ("", MAIN)])
    def test_an_open_choice_is_not_judged(self, tmp_path, packages, module, regular):
        package_files(tmp_path, self.files(packages, module, regular))
        assert found(tmp_path, "entry-point") == []

    def test_an_open_choice_is_judged_when_neither_file_has_the_function(self, tmp_path):
        package_files(tmp_path, self.files("packages=PACKAGES,", "", ""))
        issue, = found(tmp_path, "entry-point")
        assert "demo/driver/__init__.py and demo/driver.py define no 'main'" in issue["message"]

    def test_the_node_of_the_package_is_the_one_that_is_checked(self, tmp_path):
        package = make_package(tmp_path, files={
            "launch/demo.launch.py": LAUNCH.replace("output='screen'", "remappings=[('/speed', '/fast')]"),
            "demo/driver/__init__.py": NODE.replace("'status'", "'speed'")})
        setup = (package / "setup.py").read_text().replace("packages=['demo']", "packages=['demo', 'demo.driver']")
        assert "remapping has no effect" in found(tmp_path, "remapping")[0]["message"]
        (package / "setup.py").write_text(setup)
        assert found(tmp_path, "remapping") == []


class TestScriptsOfTheOtherSetupFiles:
    """The target of a console script is checked in whichever setup file declares it."""

    CFG = "[options.entry_points]\nconsole_scripts =\n    # go = demo.driver:none\n    go = {target}\n"
    TOML = "[project]\nname = 'demo'\nversion = '1'\n\n[project.scripts]\ngo = '{target}'\n"
    PLACES = [pytest.param("setup.cfg", CFG, 4, id="cfg"),
              pytest.param("pyproject.toml", TOML, 6, id="pyproject", marks=PYPROJECT_READ)]

    def files(self, name, text, entry=""):
        return {"setup.py": f"from setuptools import setup\nsetup(name='demo', packages=['demo'], {entry})\n",
                "demo/driver.py": MAIN + "\n\nclass App:\n    @staticmethod\n    def run():\n        print('ran')\n",
                name: text}

    @pytest.mark.parametrize("target,says,result", [
        ("demo.driver:typo", "defines no 'typo'", "AttributeError"),
        ("demo.gone:main", "points at module demo.gone, which does not exist", "ModuleNotFoundError"),
        ("demo.driver:main", None, "ran"), ("demo.driver:App.run", None, "ran")])
    @pytest.mark.parametrize("name,text,line", PLACES)
    def test_a_target_is_checked_as_in_setup_py(self, tmp_path, name, text, line, target, says, result):
        package = package_files(tmp_path / "ws", self.files(name, text.format(target=target)))
        issues = found(tmp_path / "ws", "entry-point")
        assert installed_run(package, tmp_path) == result
        assert [(issue["file"], issue["line"], issue["severity"]) for issue in issues] == (
            [(f"demo/{name}", line, "error")] if says else [])
        assert says is None or says in issues[0]["message"]

    @pytest.mark.parametrize("value", ["rclpy.other:main", "demo.driver", "demo.driver:main main", "%(home)s:main"])
    def test_a_target_that_is_not_read_here_is_not_judged(self, tmp_path, value):
        package_files(tmp_path, self.files("setup.cfg", self.CFG.format(target=value)))
        assert found(tmp_path, "entry-point") == []

    # demo/ in the root of the package is not the installed one: the modules come from src/demo.
    @pytest.mark.parametrize("name,text", [
        pytest.param("setup.cfg", CFG + "\n[options]\npackage_dir =\n    = src\n", id="cfg"),
        pytest.param("pyproject.toml", TOML + "\n[tool.setuptools.package-dir]\n'' = 'src'\n", id="pyproject",
                     marks=PYPROJECT_READ),
        pytest.param("setup.cfg", None, id="setup-py")])
    def test_a_target_in_a_mapped_directory_is_not_judged(self, tmp_path, name, text):
        entry = "" if text else "package_dir={'': 'src'}, entry_points={'console_scripts': ['go = demo.other:main']}"
        files = self.files(name, (text or "").format(target="demo.other:main"), entry)
        package = package_files(tmp_path / "ws", {**files, "src/demo/__init__.py": "", "src/demo/other.py": MAIN})
        assert installed_run(package, tmp_path) == "ran"
        assert found(tmp_path / "ws", "entry-point") == []

    @pytest.mark.parametrize("name,text", [
        ("setup.cfg", "[options.packages.find]\nwhere = .\n"), ("setup.cfg", "[options]\npackage_dir =\n    = .\n"),
        ("setup.cfg", "[options]\npackage_dir =\n    demo = demo\n"),
        ("setup.py", "package_dir={'': '.'}, "), ("setup.py", "package_dir={'demo': 'demo'}, "),
        ("setup.py", "package_dir={'': './', 'demo.sub': './demo/sub'}, ")])
    def test_a_mapping_that_changes_nothing_is_judged(self, tmp_path, name, text):
        entry = "entry_points={'console_scripts': ['go = demo.other:main']}"
        texts = {"setup.cfg": "", "setup.py": "", name: text}
        files = self.files("setup.cfg", texts["setup.cfg"], texts["setup.py"] + entry)
        package = package_files(tmp_path / "ws", files)
        assert installed_run(package, tmp_path) != "ran"
        assert len(found(tmp_path / "ws", "entry-point")) == 1

    # Which declaration setuptools takes: setup.py before setup.cfg, and [project] before both. No finding for one
    # that is not the one installed, or where the releases of setuptools differ.
    @pytest.mark.parametrize("extra,entry", [
        pytest.param({}, "entry_points={'console_scripts': ['go = demo.driver:main']}", id="setup-py"),
        pytest.param({}, "entry_points=ENTRIES", id="computed"), pytest.param({}, "**settings", id="kwargs"),
        pytest.param({}, "cmdclass={'install': Install}", id="cmdclass"),
        pytest.param({"pyproject.toml": "[project]\nname = 'demo'\nversion = '1'\n"}, "", id="project-table"),
        pytest.param({"pyproject.toml": "[build-system]\nrequires = ['poetry-core']\n"
                                        "build-backend = 'poetry.core.masonry.api'\n"}, "", id="other-backend")])
    def test_a_declaration_that_may_not_be_the_installed_one_is_not_judged(self, tmp_path, extra, entry):
        files = self.files("setup.cfg", self.CFG.format(target="demo.driver:typo"), entry)
        package_files(tmp_path, {**files, **extra})
        assert found(tmp_path, "entry-point") == []

    @PYPROJECT_READ
    @pytest.mark.parametrize("extra,entry,project", [
        pytest.param({}, "entry_points={'console_scripts': ['go = demo.driver:main']}", TOML, id="setup-py"),
        pytest.param({"setup.cfg": CFG.format(target="demo.driver:main")}, "", TOML, id="setup-cfg"),
        pytest.param({}, "", TOML.replace("[project.scripts]", "dynamic = ['scripts']\n[project.scripts]"),
                     id="dynamic")])
    def test_a_project_table_beside_another_declaration_is_not_judged(self, tmp_path, extra, entry, project):
        files = self.files("pyproject.toml", project.format(target="demo.driver:typo"), entry)
        package_files(tmp_path, {**files, **extra})
        assert found(tmp_path, "entry-point") == []

    def test_no_code_of_the_package_is_run(self, tmp_path):
        trap = f"open({str(tmp_path / 'ran')!r}, 'w')\n"
        files = self.files("setup.cfg", self.CFG.format(target="demo.driver:typo"))
        package_files(tmp_path, {name: (trap if name.endswith(".py") else "") + text for name, text in files.items()})
        assert len(found(tmp_path, "entry-point")) == 1 and not (tmp_path / "ran").exists()


class TestScriptDirectory:
    """[install] install_scripts and [develop] script_dir say where the scripts go; ROS 2 runs lib/<package>."""

    ENTRY = "entry_points={'console_scripts': ['go = demo.driver:main']}"

    def judged(self, root, setup_cfg, entry=ENTRY, **files):
        package_files(root, {
            "setup.py": f"from setuptools import setup\nsetup(name='demo', packages=['demo'], {entry})\n",
            "demo/driver.py": MAIN, "setup.cfg": setup_cfg, **files})
        return [(issue["severity"], issue["line"], issue["message"]) for issue in found(root, "entry-point")]

    @staticmethod
    def cfg(develop="$base/lib/demo", install="$base/lib/demo"):
        return f"[develop]\nscript_dir={develop}\n[install]\ninstall_scripts={install}\n"

    def test_the_directories_ros2_pkg_create_writes_are_right(self, tmp_path):
        assert self.judged(tmp_path, self.cfg()) == []

    @pytest.mark.parametrize("value", [
        "$base/lib/old_name", "$base/lib/old_name/", "$base//lib/old_name", "\n    $base/lib/old_name",
        "$base/lib/Demo"])
    def test_a_wrong_install_directory_is_an_error(self, tmp_path, value):
        (severity, line, message), = self.judged(tmp_path, self.cfg(install=value))
        assert (severity, line) == ("error", 4)
        assert "lib/demo" in message and value.strip().rstrip("/").split("/")[-1] in message

    def test_a_wrong_develop_directory_is_a_warning_for_symlink_installs(self, tmp_path):
        (severity, line, message), = self.judged(tmp_path, self.cfg(develop="$base/lib/old_name"))
        assert (severity, line) == ("warning", 2) and "--symlink-install" in message

    def test_both_wrong_is_one_finding_that_names_both(self, tmp_path):
        (severity, line, message), = self.judged(tmp_path, self.cfg("$base/lib/old_name", "$base/lib/old_name"))
        assert (severity, line) == ("error", 4) and "script_dir" in message

    def test_the_last_spelling_counts(self, tmp_path):
        wrong, right = "$base/lib/old_name", "$base/lib/demo"
        for index, (first, second, issues) in enumerate(((wrong, right, 0), (right, wrong, 1))):
            text = f"[install]\ninstall_scripts={first}\ninstall-scripts={second}\n"
            assert len(self.judged(tmp_path / str(index), text)) == issues

    @pytest.mark.parametrize("value", [
        "$base/bin", "$base/lib/demo/tools", "$base/lib/$dist_name", "$prefix/lib/old_name", "${base}/lib/old_name",
        "$base/share/old_name", "/opt/tools/lib/old_name", "bin"])
    def test_a_directory_of_the_users_own_is_not_judged(self, tmp_path, value):
        assert self.judged(tmp_path, self.cfg(value, value)) == []

    @pytest.mark.parametrize("entry", [
        ENTRY + ", cmdclass={'install': Install}", ENTRY + ", **settings", "scripts=[]", "entry_points={}"])
    def test_a_setup_that_may_place_scripts_itself_or_has_none_is_not_judged(self, tmp_path, entry):
        assert self.judged(tmp_path, self.cfg("$base/lib/old_name", "$base/lib/old_name"), entry) == []

    def test_a_missing_setup_cfg_or_section_is_not_judged(self, tmp_path):
        assert self.judged(tmp_path, "[flake8]\nmax-line-length = 100\n") == []

    @pytest.mark.parametrize("files", [
        {"pyproject.toml": "[build-system]\nrequires = ['setuptools']\n"}, {}], ids=["build-system", "cfg-scripts"])
    def test_other_setup_files_do_not_hide_it(self, tmp_path, files):
        scripts = "" if files else "[options.entry_points]\nconsole_scripts =\n    go = demo.driver:main\n"
        issue, = self.judged(tmp_path, scripts + self.cfg(install="$base/lib/old_name"),
                             self.ENTRY if files else "", **files)
        assert issue[0] == "error"


class TestEntryPoints:
    def test_console_script_module_that_does_not_exist(self, tmp_path):
        make_package(tmp_path, scripts={"driver": "demo.driver:main", "viewer": "demo.viewer:main"})
        issue, = found(tmp_path, "entry-point")
        assert issue["severity"] == "error" and issue["file"] == "demo/setup.py"
        assert "'viewer' points at module demo.viewer" in issue["message"]

    def test_console_script_function_that_does_not_exist(self, tmp_path):
        make_package(tmp_path, scripts={"driver": "demo.driver:run"})
        issue, = found(tmp_path, "entry-point")
        assert "demo.driver:run" in issue["message"] and "defines no 'run'" in issue["message"]

    @pytest.mark.parametrize("definition", [
        "def run():\n    pass\n", "async def run():\n    pass\n", "class run:\n    pass\n",
        "run = make_main()\n", "from .app import run\n", "from .app import *\n", "from .app import go as run\n"])
    def test_function_defined_in_another_form_is_found(self, tmp_path, definition):
        make_package(tmp_path, scripts={"driver": "demo.driver:run"}, files={
            "demo/driver.py": "import rclpy\n" + definition, "demo/app.py": "def run():\n    pass\n\n\ngo = run\n"})
        assert found(tmp_path) == []

    def entry(self, tmp_path, definition):
        make_package(tmp_path, scripts={"driver": "demo.driver:run"},
                     files={"demo/driver.py": "import rclpy\n" + definition})
        return found(tmp_path, "entry-point")

    @pytest.mark.parametrize("definition", [
        "run: object = print\n", "from typing import Callable\nrun: Callable = print\n"])
    def test_annotated_assignment_with_a_value_defines_the_function(self, tmp_path, definition):
        assert self.entry(tmp_path, definition) == []

    @pytest.mark.parametrize("definition", [
        "run, other = print, 1\n", "*_, run = [1, print]\n", "for run in [print]:\n    pass\n",
        "with open(__file__) as run:\n    pass\n", "if (run := print):\n    pass\n",
        "if True:\n    run: object = print\n", "match print:\n    case run:\n        pass\n",
        "try:\n    from .app import run\nexcept ImportError:\n    run = None\n",
        "def setup():\n    global run\n    run = print\n"])
    def test_function_bound_in_any_other_way_is_found(self, tmp_path, definition):
        assert self.entry(tmp_path, definition) == []

    def test_module_getattr_is_not_judged(self, tmp_path):
        assert self.entry(tmp_path, "def __getattr__(name):\n    return print\n") == []

    @pytest.mark.parametrize("definition", [
        "a = b = globals()\na['run'] = print\n",
        "import importlib\nsetattr(importlib.import_module(__name__), 'run', print)\n",
        "import importlib\nthis = importlib.import_module(NAME)\nsetattr(this, 'run', print)\n",
        "for names in (globals(),):\n    names['run'] = print\n"])
    def test_function_put_in_the_namespace_by_code_is_not_judged(self, tmp_path, definition):
        assert self.entry(tmp_path, definition) == []

    @pytest.mark.parametrize("definition", [
        "globals()['run'] = print\n", "globals().update(run=print)\n", "locals()['run'] = print\n",
        "vars()['run'] = print\n", "import sys\nsetattr(sys.modules[__name__], 'run', print)\n",
        "import sys\nsys.modules[__name__].__dict__['run'] = print\n",
        "import sys\nthis = sys.modules[__name__]\nthis.run = print\n",
        "def export(namespace):\n    namespace['run'] = print\n\n\nexport(globals())\n",
        "import sys\nvars(sys.modules[__name__]).update(run=print)\n",
        "names = globals()\nnames['run'] = print\n"])
    def test_module_writing_its_own_globals_is_not_judged(self, tmp_path, definition):
        assert self.entry(tmp_path, definition) == []

    def test_module_exec_is_not_judged(self, tmp_path):
        assert self.entry(tmp_path, "exec('def run():\\n    pass')\n") == []

    def test_globals_written_from_a_function_is_not_judged(self, tmp_path):
        assert self.entry(tmp_path, "def setup():\n    globals()['run'] = print\n") == []

    @pytest.mark.parametrize("definition", [
        "run: object\n", "class C:\n    pass\n\n\nC.run: object = print\n", "def make():\n    run = print\n",
        "del run\n", "values = [run for run in range(3)]\n",
        "class A:\n    def __init__(self):\n        setattr(self, 'run', print)\n",
        "# globals()['run'] = print\n",
        # A module imported by a computed name, and setattr() on an object of another kind.
        "import importlib\n\n\ndef fill(kind, values):\n    package, name = kind.split('/')\n"
        "    module = importlib.import_module(package + '.msg')\n    msg = getattr(module, name)()\n"
        "    for key, value in values.items():\n        setattr(msg, key, value)\n    return msg\n",
        "import importlib\n\n\nclass Host:\n    def __init__(self, name, **options):\n"
        "        self.plugin = importlib.import_module(name)\n        for key, value in options.items():\n"
        "            setattr(self, key, value)\n",
        "import importlib\n\n\ndef resolve(path):\n    parts = path.split('.')\n"
        "    obj = importlib.import_module(parts[0])\n    for part in parts[1:]:\n        obj = getattr(obj, part)\n"
        "    return obj\n\n\ndef configure(obj, **options):\n    for key, value in options.items():\n"
        "        setattr(obj, key, value)\n",
        "import importlib\n\n\ndef load(kind):\n    package, name = kind.split('/')\n"
        "    module = importlib.import_module(package + '.msg')\n    return getattr(module, name), module\n\n\n"
        "def fill(kind, values):\n    cls, _module = load(kind)\n    msg = cls()\n"
        "    for key, value in values.items():\n        setattr(msg, key, value)\n    return msg\n",
        "exec = print\nexec('def run(): pass')\n",
        # exec() that writes into a dictionary of its own.
        "def main(path):\n    names = {}\n    with open(path) as job:\n        exec(job.read(), names)\n",
        "import sys\nprint(getattr(sys.modules[__name__], 'run', None))\n"])
    def test_name_the_module_does_not_bind_to_a_value_is_reported(self, tmp_path, definition):
        issue, = self.entry(tmp_path, definition)
        assert "defines no 'run'" in issue["message"]

    def test_module_as_a_package_directory(self, tmp_path):
        make_package(tmp_path, scripts={"tool": "demo.tool:main"},
                     files={"demo/tool/__init__.py": "def main():\n    pass\n"})
        assert found(tmp_path) == []

    def test_module_outside_the_package_is_not_judged(self, tmp_path):
        make_package(tmp_path, scripts={"driver": "elsewhere.driver:main"})
        assert found(tmp_path) == []

    def test_module_with_a_syntax_error_is_not_judged(self, tmp_path):
        make_package(tmp_path, scripts={"driver": "demo.driver:run"},
                     files={"demo/driver.py": "def run(:\n"})
        assert found(tmp_path) == []


def with_parameters(parameters="[os.path.join(share, 'config', 'params.yaml')]", name="name='driver', "):
    return launch(f"Node(package='demo', executable='driver', {name}parameters={parameters})")


class TestParameterFiles:
    def test_section_named_after_another_node(self, tmp_path):
        make_package(tmp_path, files={
            "launch/demo.launch.py": with_parameters(),
            "config/params.yaml": "driver_node:\n  ros__parameters:\n    rate: 20.0\n"})
        issue, = found(tmp_path, "parameter-section")
        assert issue["severity"] == "warning" and issue["file"] == "demo/launch/demo.launch.py"
        assert "node 'driver' is given config/params.yaml" in issue["message"]
        assert "sections: driver_node" in issue["message"]

    ARGUMENT = ("from launch.actions import DeclareLaunchArgument\n"
                "from launch.substitutions import LaunchConfiguration\n"
                "import os\nshare = '/opt/demo/share/demo'\n"
                "default_file = os.path.join(share, 'config', 'params.yaml')\n")

    def from_argument(self, tmp_path, declared, section="driver_node", used="LaunchConfiguration('params_file')"):
        text = launch(*declared, f"Node(package='demo', executable='driver', name='driver', parameters=[{used}])",
                      extra=self.ARGUMENT)
        make_package(tmp_path, files={
            "launch/demo.launch.py": text,
            "config/params.yaml": f"{section}:\n  ros__parameters:\n    rate: 20.0\n"})
        return found(tmp_path, "parameter-section")

    def test_file_that_is_the_default_of_a_launch_argument(self, tmp_path):
        issue, = self.from_argument(tmp_path, ["DeclareLaunchArgument('params_file', default_value=default_file)"])
        assert "node 'driver' is given config/params.yaml" in issue["message"]
        assert "(the default of the launch argument 'params_file')" in issue["message"]

    def test_default_of_a_launch_argument_with_a_matching_section_is_silent(self, tmp_path):
        declared = ["DeclareLaunchArgument('params_file', default_value=default_file)"]
        assert self.from_argument(tmp_path, declared, section="driver") == []

    @pytest.mark.parametrize("declared,default,given", [
        ([], "default_file", True),
        ([], "'config/params.yaml'", True),
        ([], "[share, '/config/params.yaml']", True),
        ([], "pick()", False),
        # An argument the file declares or sets does not get the default of the substitution: without a default in
        # the declaration the launch stops when it is not given.
        (["DeclareLaunchArgument('params_file')"], "default_file", False),
        (["DeclareLaunchArgument('params_file', **options)"], "default_file", False),
        (["DeclareLaunchArgument('params_file', default_value='other.yaml')"] * 2, "default_file", False),
        (["SetLaunchConfiguration('params_file', 'other.yaml')"], "default_file", False),
        (["SetLaunchConfiguration('other', 'other.yaml')"], "default_file", True),
        (["DeclareLaunchArgument('params_file', default_value=default_file)",
          "SetLaunchConfiguration('params_file', 'other.yaml')"], "'other.yaml'", True),
        # The default of the declaration is used, not the one of the substitution.
        (["DeclareLaunchArgument('params_file', default_value='other.yaml')"], "default_file", False),
    ])
    def test_file_that_is_the_default_of_the_substitution(self, tmp_path, declared, default, given):
        issues = self.from_argument(tmp_path, declared, used=f"LaunchConfiguration('params_file', default={default})")
        assert len(issues) == given
        assert all("given config/params.yaml (the default of the launch argument 'params_file')" in issue["message"]
                   for issue in issues)

    @pytest.mark.parametrize("declared,used", [
        ([], "LaunchConfiguration('params_file')"),
        (["DeclareLaunchArgument('params_file')"], "LaunchConfiguration('params_file')"),
        (["DeclareLaunchArgument('params_file', default_value=default_file)",
          "DeclareLaunchArgument('params_file', default_value='other.yaml')"], "LaunchConfiguration('params_file')"),
        (["DeclareLaunchArgument('params_file', default_value=default_file)"], "LaunchConfiguration(chosen)"),
        (["DeclareLaunchArgument('params_file', default_value=default_file)"], "LaunchConfiguration('other')"),
        (["DeclareLaunchArgument(*spec)"], "LaunchConfiguration('params_file')"),
        (["DeclareLaunchArgument('params_file', default_value=pick())"], "LaunchConfiguration('params_file')"),
    ])
    def test_launch_argument_whose_default_is_not_known_is_silent(self, tmp_path, declared, used):
        assert self.from_argument(tmp_path, declared, used=used) == []

    @pytest.mark.parametrize("section", ["driver", "/driver", "/**", "robot1/driver", "/*/driver"])
    def test_section_that_applies_to_the_node_is_silent(self, tmp_path, section):
        make_package(tmp_path, files={
            "launch/demo.launch.py": with_parameters(),
            "config/params.yaml": f'"{section}":\n  ros__parameters:\n    rate: 20.0\n'})
        assert found(tmp_path) == []

    # Measured on Kilted with a node in /, /robot1 and /fleet/robot1: a section applies to the node
    # whose fully qualified name it matches, `*` stands for one token and `**` for any number.
    @pytest.mark.parametrize("namespace,section,reported", [
        ("/robot1", "/robot2/driver", True),
        ("/robot1", "robot2/driver", True),
        ("/robot1", "driver", True),              # `driver` is /driver
        ("/robot1", "/*", True),                  # one token, the node has two
        ("/robot1", "/fleet/robot1/driver", True),
        ("/robot1", "/robot1/driver", False),
        ("/robot1", "robot1/driver", False),
        ("/robot1", "/**", False),
        ("/robot1", "/**/driver", False),
        ("/robot1", "/*/driver", False),
        ("/robot1", "/robot1/*", False),
        ("/robot1", "/robot1/driver/**/*", True),  # `**` may be none, `*` is one more token
        ("robot1", "/robot2/driver", True),
        ("robot1", "driver", True),
        ("robot1", "/robot1/driver", False),
        ("robot1", "/fleet/robot1/driver", False),  # a relative namespace may sit under a pushed one
        ("robot1", "/*/robot1/driver", False),
        ("/", "driver", False),
        ("/", "/robot1/driver", True),
        ("/", "/*/driver", True),
        ("/", "/**/driver", False),
        ("", "/robot1/driver", False),            # empty: whatever is pushed around the node
    ])
    def test_section_is_compared_with_the_full_name_of_the_node(self, tmp_path, namespace, section, reported):
        make_package(tmp_path, files={
            "launch/demo.launch.py": with_parameters(name=f"name='driver', namespace='{namespace}', "),
            "config/params.yaml": f'"{section}":\n  ros__parameters:\n    rate: 20.0\n'})
        assert bool(found(tmp_path, "parameter-section")) is reported

    def test_parameters_of_another_robot_are_not_compared_with_this_node(self, tmp_path):
        text = ('"/robot1/driver":\n  ros__parameters:\n    rate: 20.0\n'
                '"/robot2/driver":\n  ros__parameters:\n    gain: 1.0\n')
        make_package(tmp_path, files={
            "launch/demo.launch.py": with_parameters(name="name='driver', namespace='/robot1', "),
            "config/params.yaml": text})
        assert found(tmp_path) == []
        make_package(tmp_path / "second", files={
            "launch/demo.launch.py": with_parameters(name="name='driver', namespace='/robot1', "),
            "config/params.yaml": text.replace("gain", "rate").replace("rate: 20.0", "gain: 2.0")})
        issue, = found(tmp_path / "second", "parameter-name")
        assert "section '/robot1/driver' sets 'gain'" in issue["message"]

    def test_section_under_a_namespace_key_is_read(self, tmp_path):
        nested = "robot1:\n  driver:\n    ros__parameters:\n      rate: 20.0\n"
        other = "camera:\n  ros__parameters:\n    fps: 30\n"
        make_package(tmp_path, files={"launch/demo.launch.py": with_parameters(),
                                      "config/params.yaml": other + nested})
        assert found(tmp_path) == []
        wrong = nested.replace("driver:", "driver_node:")
        make_package(tmp_path / "second", files={"launch/demo.launch.py": with_parameters(),
                                                 "config/params.yaml": other + wrong})
        issue, = found(tmp_path / "second", "parameter-section")
        assert "sections: camera, robot1/driver_node" in issue["message"]

    def test_parameters_of_a_namespaced_section_are_compared(self, tmp_path):
        text = "robot1:\n  driver:\n    ros__parameters:\n      rate: 20.0\n      rate_hz: 50.0\n"
        make_package(tmp_path, files={
            "launch/demo.launch.py": with_parameters(name="name='driver', namespace='/robot1', "),
            "config/params.yaml": text})
        issue, = found(tmp_path, "parameter-name")
        assert "section 'robot1/driver' sets 'rate_hz'" in issue["message"] and issue["line"] == 5

    @pytest.mark.parametrize("namespace,section,compared", [
        # a section that applies to the node as it is written is read for its parameter names
        (None, "driver", True), (None, "/**", True), (None, "/**/driver", True),
        ("group", "group/driver", True), ("group", "/**/group/driver", True),
        ("/robot1", "/robot1/driver", True), ("/robot1", "/*/driver", True),
        # one that applies only under a pushed namespace may be another robot's
        (None, "robot1/driver", False), (None, "/*/driver", False),
        ("group", "/robot1/group/driver", False), ("group", "/robot2/group/driver", False),
        ("", "/robot1/driver", False),
    ])
    def test_only_a_section_that_applies_as_written_is_read_for_parameter_names(
            self, tmp_path, namespace, section, compared):
        given = "" if namespace is None else f"namespace='{namespace}', "
        make_package(tmp_path, files={
            "launch/demo.launch.py": with_parameters(name=f"name='driver', {given}"),
            "config/params.yaml": f'"{section}":\n  ros__parameters:\n    rate_hz: 50.0\n'})
        assert found(tmp_path, "parameter-section") == []
        assert bool(found(tmp_path, "parameter-name")) is compared

    def test_shared_file_under_a_pushed_namespace_is_not_held_against_the_node(self, tmp_path):
        # PushRosNamespace('robot1') around a node in `group`: which robot's section is this
        # node's cannot be read off the node, so neither is compared.
        text = ('"/robot1/group/driver":\n  ros__parameters:\n    rate: 20.0\n'
                '"/robot2/group/driver":\n  ros__parameters:\n    gain: 1.0\n')
        make_package(tmp_path, files={
            "launch/demo.launch.py": with_parameters(name="name='driver', namespace='group', "),
            "config/params.yaml": text})
        assert found(tmp_path) == []

    def test_name_is_taken_from_the_source_when_the_launch_gives_none(self, tmp_path):
        make_package(tmp_path, files={
            "launch/demo.launch.py": with_parameters(name=""),
            "config/params.yaml": "other:\n  ros__parameters:\n    rate: 20.0\n"})
        assert "node 'driver'" in found(tmp_path, "parameter-section")[0]["message"]

    def test_file_reached_through_a_variable_is_followed(self, tmp_path):
        text = launch("Node(package='demo', executable='driver', name='driver', parameters=[params])",
                      extra="params = os.path.join(share, 'config', 'params.yaml')")
        make_package(tmp_path, files={
            "launch/demo.launch.py": text,
            "config/params.yaml": "other:\n  ros__parameters:\n    rate: 20.0\n"})
        assert len(found(tmp_path, "parameter-section")) == 1

    # A parameters entry held in a variable is read as the value bound to it once.

    VARIABLE = """\
import os
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node
from launch_ros.descriptions import ParameterFile
{module}

def generate_launch_description():
{body}
    return LaunchDescription([
        DeclareLaunchArgument('params_file', default_value=default_file),
        Node(package='demo', executable='driver', name='driver', parameters=[{used}]),
    ])
"""

    def variable(self, tmp_path, body="", module="", used="params", yaml="driver_node:\n  ros__parameters:\n"
                 "    rate: 20.0\n"):
        module = ("share = '/opt/demo/share/demo'\n"
                  "default_file = os.path.join(share, 'config', 'params.yaml')\n" + module)
        text = self.VARIABLE.format(module=module, body=textwrap.indent(textwrap.dedent(body), "    ") or "    pass",
                                    used=used)
        make_package(tmp_path, files={"launch/demo.launch.py": text, "config/params.yaml": yaml})
        return found(tmp_path, "parameter-section")

    @pytest.mark.parametrize("body,module,used", [
        ("params = LaunchConfiguration('params_file')\n", "", "params"),
        ("", "params = LaunchConfiguration('params_file')\n", "params"),
        ("", "", "ParameterFile(LaunchConfiguration('params_file'))"),
        ("params = ParameterFile(param_file=LaunchConfiguration('params_file'), allow_substs=False)\n", "", "params"),
    ], ids=["function", "module", "parameter-file", "parameter-file-variable"])
    def test_launch_configuration_held_in_a_variable_is_read_as_inline(self, tmp_path, body, module, used):
        issue, = self.variable(tmp_path, body, module, used)
        assert "node 'driver' is given config/params.yaml" in issue["message"]
        if used == "params" and "ParameterFile" not in body:
            assert "(the default of the launch argument 'params_file')" in issue["message"]

    @pytest.mark.parametrize("body,module,used", [
        ("params = LaunchConfiguration('params_file')\nparams = LaunchConfiguration('other')\n", "", "params"),
        ("for params in [LaunchConfiguration('params_file')]:\n    pass\n", "", "params"),
        ("", "def helper():\n    params = LaunchConfiguration('params_file')\n", "params"),
        ("", "", "RewrittenYaml(source_file=LaunchConfiguration('params_file'), root_key='robot1')"),
        ("", "", "ReplaceString(source_file=default_file, replacements={'x': 'y'})"),
        ("", "", "ParameterFile(LaunchConfiguration('params_file'), allow_substs=True)"),
        ("", "", "my_rewrite(default_file)"),
    ], ids=["twice", "for", "other-function", "rewritten-yaml", "replace-string", "allow-substs", "user-function"])
    def test_entries_that_are_rebound_or_rewritten_are_not_judged(self, tmp_path, body, module, used):
        assert self.variable(tmp_path, body, module, used) == []

    def test_rewritten_yaml_with_an_unquoted_invalid_date_is_not_judged(self, tmp_path):
        yaml = "driver_node:\n  ros__parameters:\n    stamp: 2026-02-30\n"
        used = "RewrittenYaml(source_file='params.yaml', root_key='', param_rewrites={})"
        assert self.variable(tmp_path, used=used, yaml=yaml) == []

    @pytest.mark.parametrize("used", [
        "os.path.abspath(default_file)", "TextSubstitution(text='config/params.yaml')",
        "PathJoinSubstitution([FindPackageShare('demo'), 'config', 'params.yaml'])",
        "FindPackageShare('demo').find('demo') + '/config/params.yaml'",
        "str(get_package_share_path('demo') / 'config' / 'params.yaml')",
        "str(Path(share).joinpath('config', 'params.yaml'))", "PathSubstitution(share) / 'config' / 'params.yaml'",
    ])
    def test_each_path_builder_is_followed(self, tmp_path, used):
        issue, = self.variable(tmp_path, used=used)
        assert "node 'driver' is given config/params.yaml" in issue["message"]

    # What names the directory of the file adds no file name: dirname(base) + '/other.yaml' is not the file base.

    @pytest.mark.parametrize("used", [
        "os.path.join(os.path.dirname(__file__), '..', 'config', 'params.yaml')",
        "os.path.join(os.path.dirname(os.path.abspath(__file__)), '../config/params.yaml')",
        "os.path.realpath(os.path.join(share, 'config', 'params.yaml'))", "os.fspath(default_file)",
        "Path(__file__).parent.parent / 'config' / 'params.yaml'",
        "str(Path(__file__).resolve().parents[1] / 'config' / 'params.yaml')",
        "(Path(share) / 'config/params.yaml').resolve()", "Path(share, 'config/params.yaml').absolute().as_posix()",
        "'%s/config/params.yaml' % share", "'{}/config/params.yaml'.format(share)",
        "'%s/config/%s' % (share, 'params.yaml')", "'{0}/config/{1!s}'.format(share, 'params.yaml')",
        "'%s%s' % (share, '/config/params.yaml')", "'{}{}'.format(share, '/config/params.yaml')",
        "get_package_prefix('demo') + '/share/demo/config/params.yaml'",
        "[ThisLaunchFileDir(), '/../config/params.yaml']",
        "PathJoinSubstitution([ThisLaunchFileDir(), '..', 'config', 'params.yaml'])",
    ])
    def test_a_path_built_from_the_launch_file_or_a_template_is_followed(self, tmp_path, used):
        for name, kwargs in (("inline", {"used": used}), ("variable", {"body": f"params = {used}\n"})):
            issue, = self.variable(tmp_path / name, **kwargs)
            assert "node 'driver' is given config/params.yaml" in issue["message"]
        declared = [f"DeclareLaunchArgument('params_file', default_value={used})"]
        issue, = self.from_argument(tmp_path / "argument", declared)
        assert "(the default of the launch argument 'params_file')" in issue["message"]

    @pytest.mark.parametrize("used", [
        "os.path.join(os.path.dirname(default_file), 'other.yaml')", "Path(default_file).parent / 'other.yaml'",
        "Path(default_file).parents[0] / 'other.yaml'", "Path(default_file).with_name('other.yaml')",
        "fill_in(os.path.join(os.path.dirname(__file__), 'params.yaml'))",
        "RewrittenYaml(source_file='%s/config/params.yaml' % share)", "open(default_file).read().format(share)",
        "os.path.join(share, 'config', '%s_%s' % (robot, 'params.yaml'))",
        "os.path.join(share, 'config', '{}_{}'.format(robot, 'params.yaml'))",
        "'{}/config/r1_{name}'.format(share, name='params.yaml')",
    ])
    def test_a_file_beside_it_or_made_from_it_is_not_judged(self, tmp_path, used):
        assert self.variable(tmp_path, used=used) == []

    @pytest.mark.no_cover
    @pytest.mark.parametrize("built", ["os.path.join({})", "'" + "%.0s" * 29 + "%s' % ({})", "'{{29}}'.format({})"],
                             ids=["join", "percent", "format"])
    def test_a_path_that_is_named_many_times_is_read_once(self, tmp_path, built):
        # The last of the thirty absolute paths is the one that remains.
        names = "".join(f"{name} = {built.format(f'{below}, ' * 30)}\n" for name, below in (
            ("a", "'/opt/demo/share/demo/config/params.yaml'"), ("b", "a"), ("c", "b"), ("d", "c"), ("e", "d")))
        used = cpu_clock()
        assert len(self.variable(tmp_path, module=names, used="e")) == 1
        assert used() < 2.0

    def test_a_text_that_repeats_itself_stays_short(self, tmp_path):
        # Five lines would build a text of millions of signs. Its end is what names a file.
        lines = ["a = '/config/params.yaml'"] + [
            f"{name} = {' + '.join([below] * 12)}" for name, below in ("ba", "cb", "dc", "ed", "fe")]
        root = make_package(tmp_path, files={"launch/demo.launch.py": "\n".join(lines) + "\n"})
        path = root / "launch/demo.launch.py"
        tree = ast.parse(path.read_text())
        reader = checks._LaunchText(checks._load_package(root), path, tree)
        value = reader.text(tree.body[-1].value, reader.scope(tree.body[-1]))
        assert value.endswith("/config/params.yaml" * 200) and len(value) < 5000

    # Which file a path names: the one of this package, or one of the same name somewhere else.

    IMPORTS = ("import os\n"
               "from launch.actions import DeclareLaunchArgument, GroupAction, SetLaunchConfiguration\n"
               "from launch.substitutions import LaunchConfiguration, PathJoinSubstitution, PathSubstitution\n"
               "from launch_ros.actions import PushRosNamespace, SetRemap\n"
               "from launch_ros.parameter_descriptions import Parameter, ParameterFile\n"
               "from launch_ros.substitutions import FindPackageShare\n"
               "from ament_index_python.packages import get_package_share_directory\n")

    def given(self, tmp_path, parameters, before="", name="name='driver', ", file="config/params.yaml", **options):
        text = launch(f"Node(package='demo', executable='driver', {name}parameters={parameters})",
                      extra=self.IMPORTS + before)
        make_package(tmp_path, files={
            "launch/demo.launch.py": text, file: "other:\n  ros__parameters:\n    rate: 20.0\n"}, **options)
        return found(tmp_path, "parameter-section")

    @pytest.mark.parametrize("path", [
        "'/etc/robot/config/params.yaml'", "'/etc/demo/config/params.yaml'", "'/etc/demo/params.yaml'",
        "'/home/demo/robot/params.yaml'", "'/params.yaml'", "'/config/params.yaml'",
        "os.path.join('/etc', 'params.yaml')", "os.path.join('/etc', 'config', 'params.yaml')",
        "os.path.join(get_package_share_directory('demo'), '/config/params.yaml')",
        "os.path.expanduser('~/config/params.yaml')", "[EnvironmentVariable('HOME'), '/.ros/params.yaml']",
        "os.path.join(get_package_share_directory('other'), 'config', 'params.yaml')",
        "os.path.join(get_package_share_directory(package_name='other'), 'config', 'params.yaml')",
        "f\"{get_package_share_directory('other')}/config/params.yaml\"",
        "get_package_share_directory('other') + '/config/params.yaml'",
        "'%s/config/params.yaml' % get_package_share_directory('other')",
        "PathJoinSubstitution([FindPackageShare('other'), 'config', 'params.yaml'])",
        "PathJoinSubstitution([FindPackageShare(package='other'), 'config', 'params.yaml'])",
        "PathJoinSubstitution([FindPackageShare(OTHER), 'config', 'params.yaml'])",
        "PathSubstitution(FindPackageShare('other')) / 'config' / 'params.yaml'",
        "[FindPackageShare('other'), '/config/params.yaml']",
        "get_package_prefix('other') + '/share/other/config/params.yaml'",
        "os.path.join(get_package_share_directory('demo'), '..', 'other', 'config', 'params.yaml')",
        "os.path.join(get_package_share_directory('demo'), 'params', 'params.yaml')",
        "os.path.join(get_package_share_directory('demo'), 'params.yaml')",
        "'params/params.yaml'",
        # Any package: which one is asked when the launch runs.
        "PathJoinSubstitution([FindPackageShare(LaunchConfiguration('robot')), 'config', 'params.yaml'])",
    ])
    def test_a_file_somewhere_else_is_not_taken_for_the_one_of_the_package(self, tmp_path, path):
        assert self.given(tmp_path / "inline", f"[{path}]", "OTHER = 'other'\n") == []
        assert self.given(tmp_path / "name", "[params]", f"OTHER = 'other'\nparams = {path}\n") == []

    @pytest.mark.parametrize("path", [
        "'config/params.yaml'", "'params.yaml'", "'./config//params.yaml'",
        "'/opt/demo/share/demo/config/params.yaml'", "'/ws/src/demo/config/params.yaml'",
        "os.path.expanduser('~/ws/src/demo/config/params.yaml')",
        "os.path.join('/etc', get_package_share_directory('demo'), 'config', 'params.yaml')",
        "os.path.join(unbound, 'config', 'params.yaml')", "[LaunchConfiguration('dir'), '/params.yaml']",
        "os.path.join(get_package_share_directory(package_name='demo'), 'config', 'params.yaml')",
        "f\"{get_package_share_directory('demo')}/config/params.yaml\"",
        "get_package_prefix('demo') + '/share/demo/config/params.yaml'",
        "PathJoinSubstitution([FindPackageShare(['demo']), 'config', 'params.yaml'])",
        "PathJoinSubstitution([FindPackageShare(package='demo'), 'config', 'params.yaml'])",
        "PathJoinSubstitution([FindPackageShare(OWN), 'config', 'params.yaml'])",
        "PathJoinSubstitution([FindPackageShare(LaunchConfiguration('package')), 'config', 'params.yaml'])",
        "PathSubstitution(FindPackageShare('demo')) / 'config' / 'params.yaml'",
        "os.path.join(get_package_share_directory('demo'), 'launch', '..', 'config', 'params.yaml')",
        "os.path.join(get_package_share_directory('other'), '..', 'demo', 'config', 'params.yaml')",
        "'/'.join([get_package_share_directory('demo'), 'config', 'params.yaml'])",
    ])
    def test_the_file_of_the_package_is_found_however_its_path_is_written(self, tmp_path, path):
        before = "OWN = 'demo'\npackage = DeclareLaunchArgument('package', default_value='demo')\n"
        assert len(self.given(tmp_path / "inline", f"[{path}]", before)) == 1
        assert len(self.given(tmp_path / "name", "[params]", before + f"params = {path}\n")) == 1

    @pytest.mark.parametrize("path,reported", [
        ("os.path.join(get_package_share_directory('demo'), 'config', 'params.yaml')", True),
        ("PathJoinSubstitution([FindPackageShare('demo'), 'config', 'params.yaml'])", True),
        ("os.path.join(get_package_share_directory('demo'), 'bringup', 'config', 'params.yaml')", True),
        ("os.path.join(get_package_share_directory('demo'), 'params', 'params.yaml')", False),
        ("os.path.join(get_package_share_directory('demo'), 'ringup', 'config', 'params.yaml')", False),
        ("os.path.join(get_package_share_directory('demo'), 'params.yaml')", False),
        ("os.path.join(get_package_share_directory('other'), 'config', 'params.yaml')", False),
    ])
    def test_a_directory_below_another_is_installed_under_its_last_name(self, tmp_path, path, reported):
        # install(DIRECTORY bringup/launch bringup/config DESTINATION share/${PROJECT_NAME}), as in ros2_control_demos.
        assert len(self.given(tmp_path, f"[{path}]", file="bringup/config/params.yaml")) == reported

    PLACED = [  # (setup.py data_files or CMake install rules, directory below share/demo that params.yaml goes to)
        ("[('share/demo', glob('config/*.yaml'))]", ""),
        ("[(os.path.join('share', NAME), ['config/params.yaml'])]", ""),
        ("[('share/' + NAME, ['package.xml'] + glob(os.path.join('config', '*.yaml')))]", ""),
        ("[(f'share/{NAME}/params', glob('config/*'))]", "params"),
        ("[('share/demo', glob('config/**', recursive=True))]", ""), ("RULES", ""),
        ("install(DIRECTORY config/ DESTINATION share/${PROJECT_NAME})", ""),
        ("install(FILES config/params.yaml DESTINATION share/${PROJECT_NAME}/)", ""),
        ("file(GLOB FOUND config/*.yaml)\ninstall(FILES ${FOUND} DESTINATION share/demo)", ""),
        ("install(DIRECTORY config/ DESTINATION share/${PROJECT_NAME}/params)", "params"),
        ("install(DIRECTORY config DESTINATION share/${PROJECT_NAME}/etc)", "etc/config")]

    @pytest.mark.parametrize("rule,directory", PLACED)
    def test_a_file_is_found_where_the_build_file_installs_it(self, tmp_path, rule, directory):
        python = not rule.startswith(("install", "file"))
        setup = ("import os\nfrom glob import glob\nfrom setuptools import setup\n\nNAME = 'demo'\nRULES = []\n"
                 "RULES.append(('share/demo', glob('config/*.yaml')))\n"
                 f"setup(name=NAME, version='1', packages=['demo'], data_files={rule})\n")
        cmake = f"cmake_minimum_required(VERSION 3.8)\nproject(demo)\n{rule}\nament_package()\n"
        for number, place in enumerate({"", "params", "etc/config", "elsewhere", directory}):
            root = tmp_path / str(number)
            path = ", ".join(f"'{part}'" for part in [*place.split("/"), "params.yaml"] if part)
            for style in (f"os.path.join(get_package_share_directory('demo'), {path})",
                          f"PathJoinSubstitution([FindPackageShare('demo'), {path}])"):
                package = package_files(root / str(len(style)), {
                    "package.xml": f"<package format='3'><name>demo</name><export><build_type>"
                                   f"{'ament_python' if python else 'ament_cmake'}</build_type></export></package>",
                    "setup.py" if python else "CMakeLists.txt": setup if python else cmake,
                    "config/params.yaml": "other:\n  ros__parameters:\n    rate: 20.0\n",
                    "launch/demo.launch.py": launch(
                        f"Node(package='demo', executable='driver', name='driver', parameters=[{style}])",
                        extra=self.IMPORTS)})
                assert len(found(package, "parameter-section")) == (place == directory), (place, style)

    def test_a_launch_file_in_a_deeper_directory_still_finds_the_file(self, tmp_path):
        # The file may be installed as launch/sim.launch.py or as launch/sim/sim.launch.py.
        for number, above in enumerate(("'..', 'config'", "'..', '..', 'config'")):
            text = launch("Node(package='demo', executable='driver', name='driver', parameters=[os.path.join("
                          f"os.path.dirname(__file__), {above}, 'params.yaml')])", extra="import os")
            make_package(tmp_path / str(number), files={
                "launch/sim/sim.launch.py": text, "config/params.yaml": "other:\n  ros__parameters:\n    rate: 1\n"})
            assert len(found(tmp_path / str(number), "parameter-section")) == 1

    @pytest.mark.no_cover
    def test_a_long_or_nested_path_is_read_in_time(self, tmp_path):
        many = 2000  # Python 3.11 itself cannot parse 3000
        used = cpu_clock()
        for number, path in enumerate((
                " + ".join(["get_package_share_directory('demo')"] + ["''"] * many + ["'/config/params.yaml'"]),
                " / ".join(["Path('config')"] + ["'.'"] * many + ["'params.yaml'"]),
                "os.path.join(" * 60 + "'config'" + ", '.')" * 60 + " + '/params.yaml'")):
            issues = self.given(tmp_path / str(number), f"[{path}]")
            assert len(issues) == 1, number
        assert used() < 5.0

    # A node is also configured in the launch file itself when parameters= holds a value and not only files.

    OWN = "os.path.join(get_package_share_directory('demo'), 'config', 'params.yaml')"

    @pytest.mark.parametrize("entry", [
        "{'rate': 5.0}", "dict(rate=5.0)", "{'rate': 5.0} | more", "more | {'rate': 5.0}",
        "{'rate': 5.0} if fast else {}", "'params.yaml' if real else {'rate': 5.0}", "{key: 1 for key in KEYS}",
        "Parameter('rate', value=5.0)", "*[{'rate': 5.0}]", "*INLINE", "SETTINGS", "*[{key: 1} for key in KEYS]",
        "*(INLINE if fast else [])",
    ])
    def test_a_node_with_values_in_the_launch_file_is_not_judged(self, tmp_path, entry):
        before = "SETTINGS = dict(rate=1.0)\nINLINE = [{'rate': 5.0}]\n"
        assert self.given(tmp_path / "after", f"[{self.OWN}, {entry}]", before) == []
        assert self.given(tmp_path / "before", f"[{entry}, {self.OWN}]", before) == []

    @pytest.mark.parametrize("entry", [
        "'other.yaml'", "RewrittenYaml(source_file='other.yaml')", "pick()", "unbound", "*more",
        "LaunchConfiguration('params_file')", "*['a.yaml', 'b.yaml']", "*FILES", "'a.yaml' if fast else 'b.yaml'",
    ])
    def test_another_file_beside_it_does_not_hide_the_wrong_one(self, tmp_path, entry):
        assert len(self.given(tmp_path, f"[{self.OWN}, {entry}]", "FILES = ['a.yaml', 'b.yaml']\n")) == 1

    @pytest.mark.parametrize("parameters", [
        "[*FILES]", "FILES", "['a.yaml'] + FILES", "FILES + more", "[*FILES, *FILES]"])
    def test_a_file_in_a_list_that_is_put_together_is_read(self, tmp_path, parameters):
        assert len(self.given(tmp_path / "file", parameters, f"FILES = ['other.yaml', {self.OWN}]\n")) == 1
        assert self.given(tmp_path / "inline", f"{parameters}", f"FILES = [{{'rate': 1.0}}, {self.OWN}]\n") == []

    @pytest.mark.parametrize("change", [
        "ps.append({'rate': 1.0})", "ps.extend([{'rate': 1.0}])", "ps.insert(0, {'rate': 1.0})",
        "ps[0:0] = [{'rate': 1.0}]", "ps.append(pick())", "for name in NAMES:\n    ps.append({name: 1})",
        "if fast:\n    ps.append({'rate': 1.0})", "more = ps\nmore.append({'rate': 1.0})", "fill(ps)",
        "list.append(ps, {'rate': 1.0})", "ps += [{'rate': 1.0}]", "ps = ps + [{'rate': 1.0}]"])
    @pytest.mark.parametrize("used", ["ps", "[*ps]", "ps + ['other.yaml']"])
    def test_a_list_that_grows_after_it_is_written_is_not_judged(self, tmp_path, change, used):
        assert self.given(tmp_path, used, f"ps = [{self.OWN}]\n{change}\n") == []

    @pytest.mark.parametrize("other", [
        "print(ps, len(ps))", "ps.index('other.yaml')", "first = ps[0]", "others = []\nothers.append({'rate': 1.0})",
        "def other():\n    ps = []\n    ps.append({'rate': 1.0})\n    return ps"])
    def test_a_list_that_is_only_read_is_judged(self, tmp_path, other):
        assert len(self.given(tmp_path, "ps", f"ps = [{self.OWN}]\n{other}\n")) == 1

    # What else may give the node its name: rcl applies the first rule that fits (remap.c), and launch_ros puts
    # arguments= and ros_arguments= before the name= of the action and remappings= after it (node.py).

    @pytest.mark.parametrize("given", [
        "arguments=['--ros-args', '-r', '__node:=other']", "arguments=['--ros-args', '--remap', '__name:=other']",
        "arguments=['__node:=other']", "arguments=['--ros-args', '-r', ['__node:=', LaunchConfiguration('name')]]",
        "arguments=['--ros-args', '-r', LaunchConfiguration('rule')]", "arguments=RULES", "arguments=[*rules]",
        "arguments=pick()", "arguments=['-d'] + more", "arguments=['-d'] + RULES",
        "ros_arguments=['-r', '__node:=other']", "ros_arguments=['--remap', rule]",
        "ros_arguments=['-r', 'driver:__node:=other']", "ros_arguments=['--log-level', 'info', '-r', '__node:=other']",
    ])
    def test_a_node_that_is_renamed_is_not_held_against_the_file(self, tmp_path, given):
        assert self.given(tmp_path, f"[{self.OWN}], {given}", "RULES = ['--ros-args', '-r', '__node:=x']\n") == []

    @pytest.mark.parametrize("given", [
        "arguments=['--ros-args', '--log-level', LaunchConfiguration('level')]",
        "arguments=['--ros-args', '--log-level', ['driver:=', LaunchConfiguration('level')]]",
        "arguments=[LaunchConfiguration('port')]", "arguments=['-d', LaunchConfiguration('view')]",
        "arguments=['--port', '7']", "arguments=['--port'] + ['7']", "arguments=None",
        "arguments=['--ros-args', '-r', 'chatter:=/talk']",
        "arguments=['--ros-args', '-r', [LaunchConfiguration('a'), '/chatter:=/talk']]",
        "ros_arguments=['--log-level', LaunchConfiguration('level')]", "ros_arguments=['-p', LaunchConfiguration('p')]",
        "ros_arguments=['-p', [LaunchConfiguration('p'), ':=5']]", "ros_arguments=['-r', 'other:__node:=third']",
        "remappings=[('__node', 'other')]", "remappings=[('chatter', LaunchConfiguration('topic'))]",
    ])
    def test_arguments_that_name_no_node_leave_the_name(self, tmp_path, given):
        assert len(self.given(tmp_path, f"[{self.OWN}], {given}")) == 1

    def test_remappings_name_a_node_that_has_no_name_in_the_launch_file(self, tmp_path):
        for number, (given, reported) in enumerate((
                ("remappings=[('__node', 'other')]", 0), ("remappings=[(LaunchConfiguration('from'), 'other')]", 0),
                ("remappings=RULES", 0), ("remappings=[('other:__node', 'third')]", 1),
                ("remappings=[('chatter', 'talk')]", 1))):
            issues = self.given(tmp_path / str(number), f"[{self.OWN}], {given}", "RULES = [('__node', 'x')]\n", "")
            assert len(issues) == reported, given

    def test_a_set_remap_action_names_a_node_that_has_no_name_in_the_launch_file(self, tmp_path):
        for number, (rule, name, reported) in enumerate((
                ("SetRemap(src='__node', dst='other')", "", 0), ("SetRemap('__node', 'other')", "", 0),
                ("SetRemap('__node', 'other')", "name='driver', ", 1), ("SetRemap('chatter', 'talk')", "", 1))):
            text = launch(rule, f"Node(package='demo', executable='driver', {name}parameters=[{self.OWN}])",
                          extra=self.IMPORTS)
            make_package(tmp_path / str(number), files={
                "launch/demo.launch.py": text, "config/params.yaml": "other:\n  ros__parameters:\n    rate: 1\n"})
            assert len(found(tmp_path / str(number), "parameter-section")) == reported, rule

    @pytest.mark.parametrize("old,new,reported", [
        ("__init__('driver')", "__init__('driver', cli_args=['--ros-args', '-r', '__node:=other'])", False),
        ("__init__('driver')", "__init__('driver', cli_args=['--ros-args', '-r', 'chatter:=talk'])", True),
        ("__init__('driver')", "__init__('driver', cli_args=extra)", False),
        ("rclpy.init()", "rclpy.init(args=['--ros-args', '-r', '__node:=other'])", False),
        ("rclpy.init()", "rclpy.init(args=None)", True),
    ])
    def test_a_name_the_program_sets_itself(self, tmp_path, old, new, reported):
        assert NODE.count(old) == 1
        make_package(tmp_path, files={"launch/demo.launch.py": with_parameters(), "demo/driver.py": NODE.replace(
            old, new), "config/params.yaml": "driver_node:\n  ros__parameters:\n    rate: 1.0\n"})
        assert bool(found(tmp_path, "parameter-section")) is reported

    def test_a_section_for_every_name_is_still_read_for_a_renamed_node(self, tmp_path):
        text = launch("Node(package='demo', executable='driver', name='driver', arguments=['--ros-args', '-r', "
                      f"'__node:=other'], parameters=[{self.OWN}])", extra=self.IMPORTS)
        make_package(tmp_path, files={"launch/demo.launch.py": text, "config/params.yaml": (
            "/**:\n  ros__parameters:\n    rate_hz: 1.0\ndriver:\n  ros__parameters:\n    gain: 1.0\n")})
        issue, = found(tmp_path)
        assert issue["check"] == "parameter-name" and "section '/**' sets 'rate_hz'" in issue["message"]

    @pytest.mark.parametrize("given,moved", [
        ("remappings=[('__ns', '/robot')]", True), ("arguments=['--ros-args', '-r', '__ns:=/robot']", True),
        ("ros_arguments=['-r', '__ns:=/robot']", True), ("ros_arguments=['-r', 'driver:__ns:=/robot']", True),
        ("namespace='/a', arguments=['--ros-args', '-r', '__ns:=/robot']", True),
        ("ros_arguments=['-r', 'other:__ns:=/robot']", False), ("remappings=[('chatter', 'talk')]", False),
        ("namespace='/', remappings=[('__ns', '/robot')]", False),
    ])
    def test_a_node_that_is_moved_is_not_held_against_the_section_of_another(self, tmp_path, given, moved):
        text = launch("Node(package='demo', executable='driver', name='driver', "
                      f"parameters=[{self.OWN}], {given})", extra=self.IMPORTS)
        make_package(tmp_path, files={"launch/demo.launch.py": text, "config/params.yaml": (
            "driver:\n  ros__parameters:\n    gain: 1.0\nrobot/driver:\n  ros__parameters:\n    rate: 1.0\n")})
        assert bool(found(tmp_path, "parameter-name")) is not moved
        assert found(tmp_path, "parameter-section") == []

    # The sections of the file.

    def sections(self, tmp_path, yaml, name="name='driver', ", nodes=()):
        make_package(tmp_path, files={"launch/demo.launch.py": with_parameters(name=name), "config/params.yaml": yaml})
        return found(tmp_path)

    @pytest.mark.parametrize("above", [4, 5, 8, 9, 30])
    def test_a_section_below_any_number_of_namespaces_is_read(self, tmp_path, above):
        keys = [f"n{number}" for number in range(above)]
        nested = "".join("  " * depth + key + ":\n" for depth, key in enumerate(keys + ["driver"]))
        inner = "  " * (above + 1)
        assert self.sections(tmp_path / "nested", f"{nested}{inner}ros__parameters:\n{inner}  rate: 1.0\n") == []
        flat = "/".join(keys)
        assert self.sections(tmp_path / "flat", f"{flat}/driver:\n  ros__parameters:\n    rate: 1.0\n") == []
        issue, = self.sections(tmp_path / "wrong", f"{flat}/drvier:\n  ros__parameters:\n    rate: 1.0\n")
        assert issue["check"] == "parameter-section"

    @pytest.mark.parametrize("nested_first", [False, True])
    def test_a_node_below_another_is_read(self, tmp_path, nested_first):
        own, below = "  ros__parameters:\n    fps: 1\n", "  driver:\n    ros__parameters:\n      rate: 1.0\n"
        text = "camera:\n" + (below + own if nested_first else own + below)
        assert self.sections(tmp_path / "right", text) == []
        issue, = self.sections(tmp_path / "wrong", text.replace("driver:", "drvier:"))
        assert "(sections: camera, camera/drvier)" in issue["message"]

    def test_a_section_written_twice_is_read_as_one(self, tmp_path):
        issues = self.sections(tmp_path, (
            "driver:\n  ros__parameters:\n    gain: 1.0\nother:\n  ros__parameters:\n    rate: 1.0\n"
            "driver:\n  ros__parameters:\n    rate: 1.0\n    trim: 1.0\n"))
        assert [(issue["check"], issue["line"]) for issue in issues] == [("parameter-name", 3), ("parameter-name", 10)]
        nested = "robot:\n  driver:\n    ros__parameters:\n      {}: 1.0\n"
        issue, = self.sections(tmp_path / "nested", nested.format("gain") + nested.format("rate"),
                               "name='driver', namespace='/robot', ")
        assert "section 'robot/driver' sets 'gain'" in issue["message"] and issue["line"] == 4

    @pytest.mark.parametrize("yaml", [
        "base: &base\n  ros__parameters:\n    rate: 1.0\ndrvier: *base\n",
        "base:\n  ros__parameters: &base\n    rate: 1.0\ndriver:\n  ros__parameters: *base\n",
        "other:\n  ros__parameters:\n    a: &a 1\n    b: *a\n",
    ], ids=["section", "parameters", "value"])
    def test_a_file_with_an_alias_is_not_judged(self, tmp_path, yaml):
        # rcl refuses the whole file, whatever its sections say.
        make_package(tmp_path, files={"launch/demo.launch.py": with_parameters(), "config/params.yaml": yaml})
        issues, skipped, _packages = checks.check_workspace(tmp_path)
        assert issues == [] and skipped == []

    def test_an_anchor_alone_changes_nothing(self, tmp_path):
        issue, = self.sections(tmp_path, "other: &base\n  ros__parameters:\n    rate: 1.0\n")
        assert issue["check"] == "parameter-section"

    @pytest.mark.parametrize("more", ["", ", ros_arguments=['-p', 'rate:=5.0']"])
    def test_the_message_speaks_of_the_file_only(self, tmp_path, more):
        # Another file, an argument or SetParameter() may still set the parameters.
        issue, = self.given(tmp_path, f"[{self.OWN}, 'more.yaml']{more}")
        assert issue["message"] == (
            "node 'driver' is given config/params.yaml, which has no section for that name (sections: other); "
            "the file sets no parameter of this node.")

    def test_section_named_with_a_substitution_is_not_judged(self, tmp_path):
        assert self.variable(tmp_path, used="default_file",
                             yaml="$(var robot)/driver:\n  ros__parameters:\n    rate: 1\n") == []

    @pytest.mark.parametrize("case", [
        "computed name", "unknown name", "inline parameters", "two files", "no such file", "not a mapping",
        "no sections", "broken yaml", "variable assigned twice"])
    def test_what_cannot_be_decided_is_silent(self, tmp_path, case):
        files = {"launch/demo.launch.py": with_parameters(),
                 "config/params.yaml": "other:\n  ros__parameters:\n    rate: 20.0\n"}
        if case == "computed name":
            files["launch/demo.launch.py"] = with_parameters(name="name=LaunchConfiguration('name'), ")
        elif case == "unknown name":
            files["launch/demo.launch.py"] = with_parameters(name="")
            files["demo/driver.py"] = NODE.replace("super().__init__('driver')", "super().__init__(NAME)")
        elif case == "inline parameters":
            files["launch/demo.launch.py"] = with_parameters(
                "[os.path.join(share, 'config', 'params.yaml'), {'rate': 5.0}]")
        elif case == "two files":
            files["config/sim/params.yaml"] = files["config/params.yaml"]
        elif case == "no such file":
            files["launch/demo.launch.py"] = with_parameters("[os.path.join(share, 'config', 'missing.yaml')]")
        elif case == "not a mapping":
            files["config/params.yaml"] = "- a\n- b\n"
        elif case == "no sections":
            files["config/params.yaml"] = "rate: 20.0\nframe: base\n"
        elif case == "broken yaml":
            files["config/params.yaml"] = "driver: [unclosed\n"
        elif case == "variable assigned twice":
            files["launch/demo.launch.py"] = launch(
                "Node(package='demo', executable='driver', name='driver', parameters=[params])",
                extra="params = 'config/params.yaml'\nparams = pick()")
        make_package(tmp_path, files=files)
        assert found(tmp_path, "parameter-section") == []

    def test_missing_yaml_library_is_reported_as_skipped(self, tmp_path, monkeypatch):
        make_package(tmp_path, files={
            "launch/demo.launch.py": with_parameters(),
            "config/params.yaml": "other:\n  ros__parameters:\n    rate: 20.0\n"})
        monkeypatch.setattr(checks, "HAS_YAML", False)
        issues, skipped, _packages = checks.check_workspace(tmp_path)
        assert issues == [] and skipped == ["parameter files: PyYAML is not installed"]


class TestParameterNames:
    def workspace(self, tmp_path, yaml_text, source=NODE):
        make_package(tmp_path, files={"launch/demo.launch.py": with_parameters(),
                                      "config/params.yaml": yaml_text, "demo/driver.py": source})
        return found(tmp_path, "parameter-name")

    def test_parameter_the_node_does_not_declare(self, tmp_path):
        issue, = self.workspace(tmp_path, "driver:\n  ros__parameters:\n    rate: 20.0\n    rate_hz: 50.0\n")
        assert issue["severity"] == "warning" and issue["file"] == "demo/config/params.yaml"
        assert issue["line"] == 4
        assert "sets 'rate_hz'" in issue["message"] and "declares: rate" in issue["message"]

    @pytest.mark.parametrize("before,line", [
        ("    text: |\n      rate_hz: 1\n", 5), ("    group:\n      rate_hz: 1\n", 5), ("    # rate_hz: 1\n", 4),
        ("    rate_hz: 1.0\n    rate: 1.0\n", 5), ("    list: [a,\n      rate_hz]\n", 5),
        ("    text: 'one\n\n      rate_hz: 1'\n", 6),
    ], ids=["block", "group", "comment", "repeated", "list", "quoted"])
    def test_the_line_is_the_one_of_the_parameter(self, tmp_path, before, line):
        issues = self.workspace(tmp_path, f"driver:\n  ros__parameters:\n{before}    'rate_hz' : 50.0\n")
        assert [issue["line"] for issue in issues if "sets 'rate_hz'" in issue["message"]] == [line]

    def test_each_section_has_its_own_lines(self, tmp_path):
        issue, = self.workspace(tmp_path, "other:\n  ros__parameters:\n    rate_hz: 1.0\n"
                                          "driver:\n  ros__parameters:\n    rate_hz: 1.0\n")
        assert "section 'driver'" in issue["message"] and issue["line"] == 6

    def test_implicit_and_nested_parameters_are_silent(self, tmp_path):
        text = ("driver:\n  ros__parameters:\n    rate: 20.0\n    use_sim_time: true\n"
                "    qos_overrides:\n      /tf:\n        depth: 5\n    limits:\n      max: 1.0\n")
        assert self.workspace(tmp_path, text) == []

    @pytest.mark.parametrize("text", [
        "qos_overrides./cam.publisher.depth: 12",
        "qos_overrides./cam.subscription_left.depth: 12",
        "qos_overrides./cam.publisher:\n      depth: 12",
        "qos_overrides./cam:\n      publisher:\n        depth: 12",
        "qos_overrides:\n      /cam.publisher.depth: 12",
        "qos_overrides:\n      /cam.subscription_left:\n        depth: 12",
        "qos_overrides:\n      /cam:\n        publisher:\n          depth: 12",
    ])
    def test_a_qos_override_is_not_judged_in_any_spelling(self, tmp_path, text):
        assert self.workspace(tmp_path, f"driver:\n  ros__parameters:\n    rate: 20.0\n    {text}\n") == []

    @pytest.mark.parametrize("name", [
        "qos_override./cam.publisher.depth", "qos_overridesx./cam.depth", "my.qos_overrides./cam.publisher.depth"])
    def test_a_name_that_only_looks_like_a_qos_override_is_reported(self, tmp_path, name):
        issue, = self.workspace(tmp_path, f"driver:\n  ros__parameters:\n    {name}: 12\n")
        assert f"sets '{name}'" in issue["message"]

    def test_declare_parameters_list_is_read(self, tmp_path):
        source = NODE.replace("self.declare_parameter('rate', 10.0)",
                              "self.declare_parameters('', [('rate', 10.0), ('frame', 'base')])")
        text = "driver:\n  ros__parameters:\n    rate: 1.0\n    frame: odom\n    gain: 2.0\n"
        issue, = self.workspace(tmp_path, text, source)
        assert "sets 'gain'" in issue["message"] and "declares: frame, rate" in issue["message"]

    def test_node_that_declares_nothing(self, tmp_path):
        source = NODE.replace("self.declare_parameter('rate', 10.0)", "pass")
        issue, = self.workspace(tmp_path, "driver:\n  ros__parameters:\n    rate: 1.0\n", source)
        assert "declares: nothing" in issue["message"]

    def test_the_code_of_an_executable_is_read_once_in_a_run(self, tmp_path, monkeypatch):
        nodes = [f"Node(package='demo', executable='driver', name='driver{index}', "
                 "parameters=[os.path.join(share, 'config', 'params.yaml')])" for index in range(4)]
        make_package(tmp_path, files={
            "launch/demo.launch.py": launch(*nodes),
            "config/params.yaml": "".join(f"driver{index}:\n  ros__parameters:\n    rate: 1.0\n    rate_hz: 5.0\n"
                                          for index in range(4))})
        read = []
        escapes = checks._node_escapes
        monkeypatch.setattr(checks, "_node_escapes", lambda *args: read.append(args) or escapes(*args))
        assert len(found(tmp_path, "parameter-name")) == 4 and len(read) == 1
        # Each run reads the code again: a change between two runs is seen.
        driver = tmp_path / "demo" / "demo" / "driver.py"
        driver.write_text(driver.read_text().replace(
            "self.declare_parameter('rate', 10.0)", "self.declare_parameters('', [('rate', 1.0), ('rate_hz', 5.0)])"))
        assert found(tmp_path, "parameter-name") == [] and len(read) == 2

    def test_an_import_is_looked_up_once_however_many_calls_follow_it(self, tmp_path, monkeypatch):
        count = 30
        helpers = "".join(f"def h{index}(node):\n    node.get_logger().info('{index}')\n\n\n" for index in range(count))
        calls = "".join(f"\n        h{index}(self)" for index in range(count))
        source = (f"from demo.helpers import {', '.join(f'h{index}' for index in range(count))}\n" + NODE).replace(
            "self.declare_parameter('rate', 10.0)", "self.declare_parameter('rate', 10.0)" + calls)
        make_package(tmp_path, files={"launch/demo.launch.py": with_parameters(), "demo/helpers.py": helpers,
                                      "config/params.yaml": "driver:\n  ros__parameters:\n    rate_hz: 1.0\n",
                                      "demo/driver.py": source})
        probed = []
        is_file = Path.is_file
        monkeypatch.setattr(Path, "is_file", lambda self: probed.append(self) or is_file(self))
        issue, = found(tmp_path, "parameter-name")
        assert "demo/driver.py and demo/helpers.py do not declare" in issue["message"]
        # One lookup of the import probes helpers/<name>.py and helpers/<name>/__init__.py for each name.
        assert len([path for path in probed if "helpers" in path.parts[:-1]]) <= 2 * (2 * count + 1)

    @pytest.mark.parametrize("old,new", [
        ("self.declare_parameter('rate', 10.0)", "self.declare_parameter(NAME, 10.0)"),
        ("self.declare_parameter('rate', 10.0)", "self.declare_parameter(*spec)"),
        ("self.declare_parameter('rate', 10.0)", "self.declare_parameters('', PARAMETERS)"),
        ("self.declare_parameter('rate', 10.0)", "self.declare_parameters('', [(NAME, 1.0)])"),
        ("self.declare_parameter('rate', 10.0)", "self.declare_parameters('', [spec])"),
        ("super().__init__('driver')",
         "super().__init__('driver', automatically_declare_parameters_from_overrides=True)"),
        ("super().__init__('driver')", "super().__init__('driver', allow_undeclared_parameters=True)"),
        ("class Driver(Node):", "class Driver(BaseDriver):"),
        ("class Driver(Node):", "class Driver(Node, ParameterMixin):"),
    ])
    def test_declarations_that_cannot_be_read_are_silent(self, tmp_path, old, new):
        assert old in NODE
        text = "driver:\n  ros__parameters:\n    rate: 20.0\n    rate_hz: 50.0\n"
        assert self.workspace(tmp_path, text, NODE.replace(old, new)) == []

    def test_section_that_is_not_a_mapping_is_silent(self, tmp_path):
        assert self.workspace(tmp_path, "driver:\n  ros__parameters: null\n") == []

    # The declarations are read from the entry module and the package modules it imports
    # (rclpy node.py declare_parameters, cited in docs/sources.json), as long as the node
    # object is not handed to code of another distribution.

    def program(self, tmp_path, yaml_text, files):
        make_package(tmp_path, files={"launch/demo.launch.py": with_parameters(),
                                      "config/params.yaml": yaml_text, **files})
        return found(tmp_path, "parameter-name")

    THIN = "from demo.driver_node import main\n"

    def test_node_class_in_another_module_is_read(self, tmp_path):
        issue, = self.program(tmp_path, "driver:\n  ros__parameters:\n    rate: 1.0\n    prot: 2\n",
                              {"demo/driver.py": self.THIN, "demo/driver_node.py": NODE})
        assert "sets 'prot'" in issue["message"]
        assert "which demo/driver.py and demo/driver_node.py do not declare (they declare: rate)" in issue["message"]

    def test_more_than_three_files_are_counted(self, tmp_path):
        files = {"demo/driver.py": "from demo.a import x\nfrom demo.b import y\nfrom demo.c import z\n" + NODE,
                 "demo/a.py": "x = 1\n", "demo/b.py": "y = 1\n", "demo/c.py": "z = 1\n"}
        issue, = self.program(tmp_path, "driver:\n  ros__parameters:\n    rate: 1.0\n    prot: 2\n", files)
        assert "which demo/driver.py, demo/a.py, demo/b.py and 1 more do not declare" in issue["message"]

    HELPER = "class Hw:\n    def __init__(self, node):\n        node.declare_parameter('port', '/dev/ttyUSB0')\n"

    @pytest.mark.parametrize("header,call", [
        ("from demo.hw import Hw", "self.hw = Hw(self)"),
        ("from .hw import Hw", "self.hw = Hw(node=self)"),
    ], ids=["absolute", "relative-keyword"])
    def test_helper_given_the_node_declares_for_it(self, tmp_path, header, call):
        source = NODE.replace("from std_msgs.msg import String", f"from std_msgs.msg import String\n{header}").replace(
            "self.declare_parameter('rate', 10.0)", f"self.declare_parameter('rate', 10.0)\n        {call}")
        issues = self.program(tmp_path, "driver:\n  ros__parameters:\n    port: /dev/ttyACM0\n    prot: 1\n",
                              {"demo/driver.py": source, "demo/hw.py": self.HELPER})
        issue, = issues
        assert "sets 'prot'" in issue["message"] and "they declare: port, rate" in issue["message"]

    @pytest.mark.parametrize("key,reported", [
        ("limits.max_speed", False), ("max_speed", False), ("limits.max_sped", True)])
    def test_declare_parameters_namespace_is_read_for_every_distro(self, tmp_path, key, reported):
        source = NODE.replace("self.declare_parameter('rate', 10.0)",
                              "self.declare_parameters('limits', [('max_speed', 1.0)])")
        issues = self.program(tmp_path, f"driver:\n  ros__parameters:\n    {key}: 2.0\n", {"demo/driver.py": source})
        assert len(issues) == reported
        if reported:
            assert "they declare" not in issues[0]["message"]
            assert "declares: limits.max_speed, max_speed" in issues[0]["message"]

    @pytest.mark.parametrize("key,reported", [
        ("robot.max_speed", False), ("max_speed", False), ("max_sped", True), ("robot.max_sped", True)])
    def test_namespace_that_is_not_written_out_matches_any_namespace(self, tmp_path, key, reported):
        source = NODE.replace("self.declare_parameter('rate', 10.0)",
                              "self.declare_parameters(PREFIX, [('max_speed', 1.0)])")
        issues = self.program(tmp_path, f"driver:\n  ros__parameters:\n    {key}: 2.0\n", {"demo/driver.py": source})
        assert len(issues) == reported
        if reported:
            assert "declares: *.max_speed, max_speed" in issues[0]["message"]

    @pytest.mark.parametrize("header,line", [
        ("from diagnostic_updater import Updater", "self.updater = Updater(self)"),
        ("from tf2_ros import Buffer, TransformListener",
         "self.buffer = Buffer()\n        self.listener = TransformListener(self.buffer, self)"),
        ("import threading", "threading.Thread(target=setup, args=(self,)).start()"),
        ("from message_filters import Subscriber", "self.scan = Subscriber(self, String, 'scan')"),
        ("from rclpy.wait_for_message import wait_for_message", "wait_for_message(String, self, 'ready')"),
        ("import importlib", "importlib.import_module('demo.extra')"),
        ("from .missing import helper", "helper()"),
        ("import registry", "setattr(registry, 'node', self)"),
        ("import registry", "list(map(registry.attach, [self]))"),
        ("from demo import hw", "self.hw = hw.Hw(self)"),
    ], ids=["updater", "transform-listener", "thread", "message-filters", "wait-for-message", "importlib",
            "missing-module", "setattr", "map", "module-attribute"])
    def test_node_handed_to_code_that_is_not_read_is_not_judged(self, tmp_path, header, line):
        source = NODE.replace("from std_msgs.msg import String", f"from std_msgs.msg import String\n{header}").replace(
            "self.declare_parameter('rate', 10.0)", f"self.declare_parameter('rate', 10.0)\n        {line}")
        assert self.program(tmp_path, "driver:\n  ros__parameters:\n    rate_hz: 1.0\n",
                            {"demo/driver.py": source}) == []

    # A module imported by a name that is written out is read as `import` reads it, and a module of a
    # generated interface package holds message classes only.
    @pytest.mark.parametrize("line", [
        "importlib.import_module('sensor_msgs.msg')",
        "importlib.import_module('demo.extra').Filter()",
        "getattr(importlib.import_module(KIND + '.msg'), 'String')", "importlib.import_module(f'{KIND}.srv')",
        "importlib.import_module(name=KIND + '.action')",
    ], ids=["literal", "own-module", "message", "service", "action"])
    def test_module_imported_by_name_that_gets_no_node_is_judged(self, tmp_path, line):
        source = "import importlib\n" + NODE.replace(
            "self.declare_parameter('rate', 10.0)", f"self.declare_parameter('rate', 10.0)\n        self.kind = {line}")
        issue, = self.program(tmp_path, "driver:\n  ros__parameters:\n    rate_hz: 1.0\n", {
            "demo/driver.py": source, "demo/extra.py": "class Filter:\n    pass\n"})
        assert "sets 'rate_hz'" in issue["message"] and "rate)" in issue["message"]

    @pytest.mark.parametrize("line", [
        "importlib.import_module(KIND)", "importlib.import_module('demo.' + KIND)",
        "importlib.import_module(KIND + '.extra')", "importlib.import_module(f'{KIND}.extra')",
        "importlib.import_module('.extra', package='demo')", "importlib.import_module('.msg', package='demo')",
        "importlib.import_module(KIND + '.msg' + KIND)", "importlib.import_module()",
        "__import__('extra', globals(), {}, [], 1)", "__import__('extra', level=1)",
        "importlib.import_module('sensor_msgs.msg').attach(self)",
        "getattr(importlib.import_module(KIND + '.msg'), 'attach')(self)",
    ], ids=["computed", "own-prefix", "own-suffix", "own-suffix-f-string", "relative", "relative-msg", "msg-inside",
            "no-name", "level", "level-keyword", "given-the-node", "given-the-node-by-getattr"])
    def test_module_imported_by_a_computed_name_is_not_judged(self, tmp_path, line):
        source = "import importlib\n" + NODE.replace(
            "self.declare_parameter('rate', 10.0)", f"self.declare_parameter('rate', 10.0)\n        self.kind = {line}")
        assert self.program(tmp_path, "driver:\n  ros__parameters:\n    rate_hz: 1.0\n", {
            "demo/driver.py": source, "demo/extra.py": "def attach(node):\n    node.declare_parameter('rate_hz')\n"}
        ) == []

    @pytest.mark.parametrize("line", ["import {name}", "importlib.import_module('{name}')"], ids=["import", "by-name"])
    def test_module_name_longer_than_a_file_name_is_not_a_module_of_the_package(self, tmp_path, line):
        source = "import importlib\n" + NODE.replace(
            "self.declare_parameter('rate', 10.0)",
            f"self.declare_parameter('rate', 10.0)\n        {line.format(name='a' * 300)}")
        issue, = self.program(tmp_path, "driver:\n  ros__parameters:\n    rate_hz: 1.0\n",
                              {"demo/driver.py": source})
        assert "sets 'rate_hz'" in issue["message"] and "declares: rate" in issue["message"]

    @pytest.mark.parametrize("count,reported", [(63, 1), (64, 0)])
    def test_an_entry_module_with_many_package_modules_is_read_up_to_a_limit(self, tmp_path, count, reported):
        assert checks.MAX_PROGRAM_FILES == 64  # the entry module and 63 others
        header = "".join(f"from demo.step_{index} import step_{index}\n" for index in range(count))
        issues = self.program(tmp_path, "driver:\n  ros__parameters:\n    rate_hz: 1.0\n", {
            "demo/driver.py": header + NODE,
            **{f"demo/step_{index}.py": f"def step_{index}(x):\n    return x\n" for index in range(count)}})
        assert len(issues) == reported

    @pytest.mark.parametrize("line", [
        "eval('rate * 2', globals(), {'rate': 1.0})", "code.interact(local=globals())",
        "typing.get_type_hints(Driver, globals())\n        print(self)",
    ], ids=["eval", "interact", "type-hints"])
    def test_node_in_a_module_that_hands_on_its_namespace_is_read(self, tmp_path, line):
        source = NODE.replace("import rclpy\n", "import code\nimport rclpy\nimport typing\n", 1).replace(
            "self.declare_parameter('rate', 10.0)", f"self.declare_parameter('rate', 10.0)\n        {line}")
        issue, = self.program(tmp_path, "driver:\n  ros__parameters:\n    rate_hz: 1.0\n", {"demo/driver.py": source})
        assert "sets 'rate_hz'" in issue["message"] and "declares: rate" in issue["message"]

    def test_node_variable_handed_to_a_library_after_try_is_not_judged(self, tmp_path):
        source = NODE.replace("from std_msgs.msg import String", "from std_msgs.msg import String\n"
                              "from tf2_ros import Buffer, TransformListener").replace(
            "    rclpy.spin(Driver())\n",
            "    node = None\n    try:\n        node = Driver()\n        listener = TransformListener(Buffer(), node)\n"
            "        rclpy.spin(node)\n    finally:\n        if node is not None:\n            node.destroy_node()\n")
        assert "TransformListener(Buffer(), node)" in source
        assert self.program(tmp_path, "driver:\n  ros__parameters:\n    rate_hz: 1.0\n",
                            {"demo/driver.py": source}) == []

    # The variable that holds the node is one of its function: another function may use the name for something else.

    def named(self, tmp_path, other, main="node = Driver()\n    rclpy.spin(node)", header=""):
        source = NODE.replace("import rclpy\n", f"import ast\nimport json\nimport rclpy\n{header}", 1).replace(
            "\n\ndef main():\n", f"\n\n{textwrap.dedent(other)}\n\ndef main():\n").replace(
            "rclpy.spin(Driver())", main)
        make_package(tmp_path, files={
            "demo/driver.py": source, "config/params.yaml": "driver:\n  ros__parameters:\n    rate_hz: 1.0\n",
            "launch/demo.launch.py": launch("Node(package='demo', executable='driver', name='driver', parameters="
                                            "['config/params.yaml'], remappings=[('comand', '/x')])")})
        return {issue["check"] for issue in found(tmp_path)}

    @pytest.mark.parametrize("other", [
        "def show(node):\n    return json.dumps(node)\n",
        "def names(tree):\n    for node in ast.walk(tree):\n        yield ast.dump(node)\n",
        "def search(queue):\n    while queue:\n        cost, node = queue.pop()\n        ast.dump(node)\n",
        "def load(text):\n    node = ast.parse(text)\n    return ast.dump(node)\n",
        "class App:\n    def __init__(self):\n        self.driver = Driver()\n\n\n"
        "class Shape:\n    def show(self):\n        return json.dumps(self)\n",
    ], ids=["parameter", "loop", "tuple", "assigned", "self"])
    def test_a_variable_of_the_same_name_elsewhere_is_not_the_node(self, tmp_path, other):
        assert self.named(tmp_path, other) == {"parameter-name", "remapping"}

    @pytest.mark.parametrize("other,main,header", [
        ("", "node = Driver()\n    json.dumps(node)", ""),
        ("def show():\n    json.dumps(node)\n", "global node\n    node = Driver()\n    show()", ""),
        ("def show():\n    json.dumps(node)\n", "global node\n    node = Driver()\n    show()", "node = None\n"),
        ("node = Driver()\n\n\ndef show():\n    json.dumps(node)\n", "show()", ""),
        ("", "node = Driver()\n\n    def show():\n        json.dumps(node)\n    show()", ""),
        ("", "node = Driver()\n    show = lambda: json.dumps(node)\n    show()", ""),
        ("class App:\n    def __init__(self):\n        self.driver = Driver()\n\n"
         "    def show(self):\n        json.dumps(self)\n", "App().show()", ""),
    ], ids=["handed-over", "global", "global-and-module", "module", "nested-function", "lambda", "self"])
    def test_the_variable_of_the_node_is_followed_where_it_is_read(self, tmp_path, other, main, header):
        assert self.named(tmp_path, other, main, header) == set()

    def test_a_class_on_a_builtin_is_no_node(self, tmp_path):
        assert self.named(tmp_path, "class Timers(dict):\n    def create_timer(self, name):\n        self[name] = 0\n\n"
                          "    def restart(self):\n        self.create_timer('start')\n") == {
            "parameter-name", "remapping"}

    # rclpy's node classes may be named through a module of rclpy that has another name in the file.

    @pytest.mark.parametrize("line,base,judged", [
        ("import rclpy.node as rn", "rn.Node", True), ("from rclpy import node", "node.Node", True),
        ("from rclpy import lifecycle as lc", "lc.LifecycleNode", True), ("import rclpy as r", "r.node.Node", True),
        ("import rclpy.node", "rclpy.node.Node", True), ("import vendor.node as rn", "rn.Node", False),
        ("from .rclpy import node", "node.Node", False), ("from vendor import node", "node.Node", False),
        ("from rclpy import node\nfrom vendor import node", "node.Node", False),
    ])
    def test_a_node_class_named_through_a_module(self, tmp_path, line, base, judged):
        source = NODE.replace("from rclpy.node import Node", line).replace("Driver(Node)", f"Driver({base})")
        make_package(tmp_path, files={
            "demo/rclpy.py": "node = None\n",
            "demo/driver.py": source, "config/params.yaml": "driver:\n  ros__parameters:\n    rate_hz: 1.0\n",
            "launch/demo.launch.py": launch("LifecycleNode(package='demo', executable='driver', name='driver', "
                                            "parameters=['config/params.yaml'], remappings=[('comand', '/x')])")})
        assert {issue["check"] for issue in found(tmp_path)} == ({"parameter-name", "remapping"} if judged else set())

    def test_a_node_class_without_init_is_not_judged(self, tmp_path):
        source = NODE.replace("    def __init__(self):\n        super().__init__('driver')\n",
                              "    def start(self):\n").replace("Driver()", "Driver('driver')")
        assert "def __init__" not in source
        assert self.program(tmp_path, "driver:\n  ros__parameters:\n    rate_hz: 1.0\n",
                            {"demo/driver.py": source}) == []

    # The message an exception class passes to its base is not the name of the node.

    ERROR = ("class DriverError(RuntimeError):\n    def __init__(self):\n"
             "        super().__init__('timeout')\n\n\nclass Driver(Node):")

    @pytest.mark.parametrize("own,name,checks_found", [
        ("self, name='driver'", "name", set()),
        ("self", "'driver'", {"parameter-name"}),
        ("self", "'drive'", {"parameter-section"}),
    ], ids=["computed", "written", "another"])
    def test_the_message_of_an_exception_is_not_the_name_of_the_node(self, tmp_path, own, name, checks_found):
        source = NODE.replace("class Driver(Node):", self.ERROR).replace(
            "    def __init__(self):\n        super().__init__('driver')",
            f"    def __init__({own}):\n        super().__init__({name})")
        make_package(tmp_path, files={
            "demo/driver.py": source, "config/params.yaml": "driver:\n  ros__parameters:\n    rate_hz: 1.0\n",
            "launch/demo.launch.py": with_parameters("['config/params.yaml']", name="")})
        assert {issue["check"] for issue in found(tmp_path)} == checks_found

    @pytest.mark.parametrize("base,message", [("DriverError", "timeout"), ("VendorError", "no device")])
    def test_an_exception_that_derives_from_another_one_does_not_name_the_node(self, tmp_path, base, message):
        errors = ("from vendor_base import VendorError\n\n\nclass DriverError(RuntimeError):\n    pass\n\n\n"
                  f"class NoDevice({base}):\n    def __init__(self):\n        super().__init__('{message}')\n\n\n")
        source = NODE.replace("class Driver(Node):", errors + "class Driver(Node):").replace(
            "__init__(self):\n        super().__init__('driver')",
            "__init__(self, name='driver'):\n        super().__init__(name)")
        assert "def __init__(self, name='driver')" in source
        make_package(tmp_path, files={
            "demo/driver.py": source, "config/params.yaml": "driver:\n  ros__parameters:\n    rate: 1.0\n",
            "launch/demo.launch.py": with_parameters("['config/params.yaml']", name="")})
        assert found(tmp_path, "parameter-section") == []

    @pytest.mark.parametrize("header,base", [
        ("from vendor_base import VendorNode\n", "VendorNode"), ("Base = make_base()\n", "Base"),
        ("from demo.base import Base\n", "Base"),
    ], ids=["vendor", "computed", "package"])
    def test_a_class_on_a_base_that_is_not_known_may_be_the_node_too(self, tmp_path, header, base):
        camera = f"class Camera({base}):\n    def __init__(self):\n        super().__init__('camera')\n\n\n"
        source = NODE.replace("class Driver(Node):", f"{header}\n\nclass Driver(Node):").replace(
            "def main():", camera + "def main():")
        assert "class Camera" in source
        make_package(tmp_path, files={
            "demo/driver.py": source, "config/params.yaml": "camera:\n  ros__parameters:\n    rate: 1.0\n",
            "demo/base.py": "from vendor_base import VendorNode\n\n\nclass Base(VendorNode):\n    pass\n",
            "launch/demo.launch.py": with_parameters("['config/params.yaml']", name="")})
        assert found(tmp_path, "parameter-section") == []

    def test_the_name_a_class_passes_on_to_a_node_class_is_read(self, tmp_path):
        source = NODE.replace("class Driver(Node):\n    def __init__(self):\n        super().__init__('driver')",
                              "class Base(Node):\n    def __init__(self, name):\n        super().__init__(name)\n\n\n"
                              "class Driver(Base):\n    def __init__(self):\n        super().__init__('driver')")
        assert "class Base(Node)" in source
        make_package(tmp_path, files={
            "demo/driver.py": source, "config/params.yaml": "camera:\n  ros__parameters:\n    rate: 1.0\n",
            "launch/demo.launch.py": with_parameters("['config/params.yaml']", name="")})
        issue, = found(tmp_path)
        assert issue["check"] == "parameter-section" and "node 'driver' is given" in issue["message"]

    def test_base_class_of_the_package_is_followed(self, tmp_path):
        base = NODE.replace("class Driver(Node):", "class BaseDriver(Node):").split("def main")[0]
        source = ("import rclpy\nfrom demo.base import BaseDriver\n\n\nclass Driver(BaseDriver):\n"
                  "    def __init__(self):\n        super().__init__()\n"
                  "        self.declare_parameter('gain', 1.0)\n\n\n"
                  "def main():\n    rclpy.init()\n    rclpy.spin(Driver())\n")
        issue, = self.program(tmp_path, "driver:\n  ros__parameters:\n    rate: 1.0\n    gain: 2.0\n    gian: 2.0\n",
                              {"demo/driver.py": source, "demo/base.py": base})
        assert "sets 'gian'" in issue["message"] and "they declare: gain, rate" in issue["message"]

    def test_node_made_with_create_node_is_read(self, tmp_path):
        source = ("import rclpy\n\n\ndef main():\n    rclpy.init()\n    node = rclpy.create_node('driver')\n"
                  "    node.declare_parameter('rate', 1.0)\n    rclpy.spin(node)\n")
        issue, = self.program(tmp_path, "driver:\n  ros__parameters:\n    rate: 1.0\n    rtae: 1.0\n",
                              {"demo/driver.py": source})
        assert "sets 'rtae'" in issue["message"] and "it declares: rate" in issue["message"]

    @pytest.mark.parametrize("header", ["", "from math import *\n"], ids=["plain", "star-import"])
    def test_super_with_its_arguments_hands_nothing_over(self, tmp_path, header):
        make_package(tmp_path, files={
            "launch/demo.launch.py": launch("Node(package='demo', executable='driver', name='driver', parameters="
                                            "['config/params.yaml'], remappings=[('comand', '/robot/command')])"),
            "config/params.yaml": "driver:\n  ros__parameters:\n    rate_hz: 1.0\n",
            "demo/driver.py": header + NODE.replace(
                "super().__init__('driver')", "super(Driver, self).__init__('driver')")})
        assert [issue["check"] for issue in found(tmp_path)] == ["parameter-name", "remapping"]

    @pytest.mark.parametrize("header", ["", "from math import *\n"], ids=["plain", "star-import"])
    @pytest.mark.parametrize("line", [
        "print(self)", "self.get_logger().info(str(self))", "assert isinstance(self, Node)",
        "for name in ('low', 'high'):\n            setattr(self, name, 0.0)",
        "self.get_logger().debug(str(vars(self)))"])
    def test_looking_at_the_node_hands_nothing_over(self, tmp_path, line, header):
        source = header + NODE.replace("self.declare_parameter('rate', 10.0)",
                                       f"self.declare_parameter('rate', 10.0)\n        {line}")
        issue, = self.program(tmp_path, "driver:\n  ros__parameters:\n    rate_hz: 1.0\n", {"demo/driver.py": source})
        assert "sets 'rate_hz'" in issue["message"]

    def test_node_given_to_a_name_a_star_import_brings_is_not_judged(self, tmp_path):
        source = "from demo.extra import *\n" + NODE.replace(
            "self.declare_parameter('rate', 10.0)", "self.declare_parameter('rate', 10.0)\n        attach(self)")
        assert self.program(tmp_path, "driver:\n  ros__parameters:\n    rate_hz: 1.0\n", {
            "demo/driver.py": source, "demo/extra.py": "def attach(node):\n    node.declare_parameter('rate_hz')\n"}
        ) == []

    @pytest.mark.parametrize("source", [
        "import rclpy\n\n\ndef main():\n    rclpy.init()\n",
        "from vendor_base import VendorNode\n\n\nclass Driver(VendorNode):\n    def __init__(self):\n"
        "        super().__init__('driver')\n        self.declare_parameter('rate', 1.0)\n",
    ], ids=["no-node", "other-base"])
    def test_node_that_is_not_made_by_rclpy_here_is_not_judged(self, tmp_path, source):
        assert self.program(tmp_path, "driver:\n  ros__parameters:\n    rate_hz: 1.0\n",
                            {"demo/driver.py": source}) == []

    @pytest.mark.parametrize("main", [
        "    rclpy.spin(Driver())\n",
        "    executor = MultiThreadedExecutor()\n    node = Driver()\n    executor.add_node(node)\n"
        "    executor.spin()\n    executor.remove_node(node)\n    node.destroy_node()\n",
        "    node = Driver()\n    rclpy.spin_until_future_complete(node, node.done)\n",
    ], ids=["spin", "executor", "spin-until"])
    def test_spinning_the_node_hands_nothing_over(self, tmp_path, main):
        source = NODE.replace("    rclpy.spin(Driver())\n", main)
        issue, = self.program(tmp_path, "driver:\n  ros__parameters:\n    rate_hz: 1.0\n", {"demo/driver.py": source})
        assert "sets 'rate_hz'" in issue["message"]

    def test_action_server_node_is_still_judged(self, tmp_path):
        source = NODE.replace("from std_msgs.msg import String", "from std_msgs.msg import String\n"
                              "from rclpy.action import ActionServer").replace(
            "self.declare_parameter('rate', 10.0)",
            "self.declare_parameter('rate', 10.0)\n"
            "        self.server = ActionServer(self, String, 'follow', self.run)")
        issue, = self.program(tmp_path, "driver:\n  ros__parameters:\n    rate_hz: 1.0\n", {"demo/driver.py": source})
        assert "sets 'rate_hz'" in issue["message"]


# A parameter file is read as rcl_yaml_param_parser reads it (parse.c parse_key and get_value, cited in
# docs/sources.json): a key is the scalar as written and an unquoted date is text, not a date PyYAML builds.
DATED = NODE.replace("self.declare_parameter('rate', 10.0)",
                     "self.declare_parameter('rate', 10.0)\n        self.declare_parameter('stamp', '')")


def run_json(root, capsys):
    code = checks.main([str(root), "--json"])
    return code, json.loads(capsys.readouterr().out)


class TestRosParameterYaml:
    def test_unquoted_invalid_date_param_file_is_read_as_ros_reads_it(self, tmp_path, capsys):
        make_package(tmp_path, name="alpha", files={
            "launch/alpha.launch.py": with_parameters().replace("'demo'", "'alpha'"),
            "config/params.yaml": "driver:\n  ros__parameters:\n    stamp: 2026-02-30\n    seriall: 3\n",
            "alpha/driver.py": DATED})
        make_package(tmp_path, name="beta", files={
            "launch/beta.launch.py": LAUNCH.replace("'demo'", "'beta'").replace("'driver'", "'other'", 1)})
        code, report = run_json(tmp_path, capsys)
        assert code == 1 and report["unread"] == []
        checks_found = {(issue["check"], issue["file"].split("/")[0]) for issue in report["issues"]}
        assert ("parameter-name", "alpha") in checks_found and ("launch-executable", "beta") in checks_found
        issue, = [issue for issue in report["issues"] if issue["check"] == "parameter-name"]
        assert "sets 'seriall'" in issue["message"] and issue["line"] == 4

    @pytest.mark.parametrize("stamp", ["'2026-02-30'", "2026-12-19", "'2026-12-19'"])
    def test_quoted_or_valid_dates_are_read_as_before(self, tmp_path, stamp):
        make_package(tmp_path, files={
            "launch/demo.launch.py": with_parameters(),
            "config/params.yaml": f"driver:\n  ros__parameters:\n    stamp: {stamp}\n    seriall: 3\n",
            "demo/driver.py": DATED})
        issue, = found(tmp_path)
        assert issue["check"] == "parameter-name" and "sets 'seriall'" in issue["message"]

    @pytest.mark.parametrize("value,error", [
        pytest.param("!!bool maybe", "KeyError", id="bool-maybe"),
        pytest.param("!!timestamp garbage", "AttributeError", id="timestamp-garbage"),
        pytest.param("!!int abc", "ValueError", id="int-abc"),
        pytest.param("1" * 5000, "ValueError", id="5000-digit", marks=pytest.mark.skipif(
            not hasattr(sys, "get_int_max_str_digits"), reason="no limit on int digits")),
        pytest.param("[" * 1500 + "]" * 1500, "RecursionError", id="deep-1500"),
    ])
    def test_param_value_yaml_cannot_build_is_unread(self, tmp_path, capsys, value, error):
        make_package(tmp_path, files={
            "launch/demo.launch.py": with_parameters(),
            "config/params.yaml": f"other:\n  ros__parameters:\n    rate: {value}\n"})
        code, report = run_json(tmp_path, capsys)
        assert code == 0 and report["issues"] == []
        unread, = report["unread"]
        assert unread["file"] == "demo/config/params.yaml"
        assert unread["reason"].startswith("YAML value that cannot be read")
        assert unread["reason"].endswith(": " + error)

    def test_broken_yaml_is_still_a_file_that_does_not_parse(self, tmp_path, capsys):
        make_package(tmp_path, files={"launch/demo.launch.py": with_parameters(),
                                      "config/params.yaml": "driver: [unclosed\n"})
        _code, report = run_json(tmp_path, capsys)
        assert report["unread"] == [{"file": "demo/config/params.yaml", "reason": "YAML that does not parse"}]

    def test_qos_overrides_file_with_invalid_date_does_not_abort_check_qos(self, tmp_path):
        make_package(tmp_path, files={
            "demo/pair.py": QOS_PAIR.format(publisher=BEST_EFFORT, subscription=RELIABLE),
            "config/qos.yaml": ("talker:\n  ros__parameters:\n    qos_overrides:\n      /chatter:\n"
                                "        publisher:\n          deadline: 2026-02-30\n")})
        issues, skipped, _packages = checks.check_workspace(tmp_path)
        assert skipped == [] and [issue["check"] for issue in issues] == ["qos-incompatible"]

    def test_qos_overrides_value_nested_through_aliases_does_not_abort_check_qos(self, tmp_path):
        # Nested past what JSON output holds: the file is named as not read, the pair is still judged.
        make_package(tmp_path, files={
            "demo/pair.py": QOS_PAIR.format(publisher=BEST_EFFORT, subscription=RELIABLE),
            "config/qos.yaml": deep_alias_overrides()})
        issues, skipped, _packages = checks.check_workspace(tmp_path)
        assert [issue["check"] for issue in issues] == ["qos-incompatible"]
        note, = skipped
        assert "demo/config/qos.yaml (YAML value that cannot be read: value is nested more than" in note

    def test_unquoted_yaml_bool_key_is_the_parameter_name(self, tmp_path):
        source = NODE.replace("self.declare_parameter('rate', 10.0)", "self.declare_parameter('on', True)")
        make_package(tmp_path, files={"launch/demo.launch.py": with_parameters(),
                                      "config/params.yaml": "driver:\n  ros__parameters:\n    on: on\n",
                                      "demo/driver.py": source})
        assert found(tmp_path) == []
        make_package(tmp_path / "second", files={
            "launch/demo.launch.py": with_parameters(),
            "config/params.yaml": "driver:\n  ros__parameters:\n    on: on\n    rtae: 1\n",
            "demo/driver.py": source})
        issue, = found(tmp_path / "second")
        assert "sets 'rtae'" in issue["message"] and "declares: on" in issue["message"] and issue["line"] == 4

    def test_octal_looking_key_is_compared_as_written(self, tmp_path):
        source = NODE.replace("self.declare_parameter('rate', 10.0)", "self.declare_parameter('017', 1)")
        make_package(tmp_path, files={"launch/demo.launch.py": with_parameters(),
                                      "config/params.yaml": "driver:\n  ros__parameters:\n    017: 2\n",
                                      "demo/driver.py": source})
        assert found(tmp_path) == []

    def test_key_that_is_not_a_scalar_is_unread(self, tmp_path, capsys):
        make_package(tmp_path, files={"launch/demo.launch.py": with_parameters(),
                                      "config/params.yaml": "? [a, b]\n: 1\n"})
        _code, report = run_json(tmp_path, capsys)
        assert report["issues"] == []
        assert report["unread"][0]["reason"].startswith("YAML value that cannot be read (line 1)")


class TestParameterSections:
    # create_package writes config/<name>.yaml with the section `<name>:` unquoted; under YAML 1.1 an
    # `on:` key is True, but rcl reads the key `on` as written.
    @pytest.mark.parametrize("name", ["on", "yes", "null", "off", "no", "true"])
    def test_generated_package_named_like_a_yaml_bool_has_its_section(self, tmp_path, name):
        subprocess.run([sys.executable, str(ROOT / "scripts" / "create_package.py"), name, "--type", "python",
                        "--dest", str(tmp_path)], check=True, capture_output=True, timeout=60)
        # The generator quotes a key YAML 1.1 would read as a bool or null. rcl reads
        # the section key as written either way, so the unquoted form is judged too.
        params = tmp_path / name / "config" / "params.yaml"
        assert params.read_text().startswith(f'"{name}":\n')
        for _form in ("quoted", "unquoted"):
            assert found(tmp_path, "parameter-section") == []
            assert found(tmp_path, "parameter-name") == []
            params.write_text(params.read_text().replace(f'"{name}":', f"{name}:", 1))


class TestDependencies:
    def test_import_that_package_xml_does_not_declare(self, tmp_path):
        make_package(tmp_path, depends=("rclpy",), files={
            "demo/driver.py": NODE + "from sensor_msgs.msg import Imu\nimport cv_bridge\n"})
        issue, = found(tmp_path, "dependencies")
        assert issue["severity"] == "warning" and issue["file"] == "demo/package.xml"
        assert "imports cv_bridge, sensor_msgs, std_msgs" in issue["message"]
        assert "no dependency on them" in issue["message"]

    def test_single_missing_dependency_is_worded_in_the_singular(self, tmp_path):
        make_package(tmp_path, depends=("rclpy",))
        assert "imports std_msgs, but package.xml declares no dependency on it." in found(
            tmp_path, "dependencies")[0]["message"]

    @pytest.mark.parametrize("tag", checks.DEPEND_TAGS)
    def test_every_dependency_tag_counts_as_a_declaration(self, tmp_path, tag):
        make_package(tmp_path, depend_tag=tag)
        assert found(tmp_path) == []

    @pytest.mark.parametrize("tag", ["doc_depend", "buildtool_depend", "group_depend", "conflict"])
    def test_other_tags_are_not_a_declaration(self, tmp_path, tag):
        make_package(tmp_path, depends=("rclpy",))
        self.declare(tmp_path, f"<{tag}>std_msgs</{tag}>")
        assert "imports std_msgs, but package.xml declares no dependency on it" in found(
            tmp_path, "dependencies")[0]["message"]

    # A manifest that ROS 1 and ROS 2 share: an element whose condition is false counts as not there (REP 149).

    def declare(self, tmp_path, elements):
        manifest = tmp_path / "demo" / "package.xml"
        manifest.write_text(manifest.read_text().replace("</package>", elements + "\n</package>"))

    @pytest.mark.parametrize("elements,message", [
        ("<exec_depend condition='$ROS_VERSION == 1'>std_msgs</exec_depend>", "declares it only for ROS 1"),
        ("<depend condition='$ROS_VERSION != 2'>std_msgs</depend>", "declares it only for ROS 1"),
        ("<depend condition='$ROS_VERSION==&quot;1&quot;'>std_msgs</depend>", "declares it only for ROS 1"),
        ("<depend condition='$ROS_VERSION == 2'>std_msgs</depend>", None),
        ("<depend condition='$ROS_VERSION == 1'>std_msgs</depend>"
         "<exec_depend condition='$ROS_VERSION == 2'>std_msgs</exec_depend>", None),
        ("<depend condition='$ROS_DISTRO == noetic'>std_msgs</depend>", None),
        ("<depend condition='$ROS_VERSION =='>std_msgs</depend>", None),
        ("<export><depend>std_msgs</depend></export>", "declares no dependency on it"),
        ("<export><demo><exec_depend>std_msgs</exec_depend></demo></export>", "declares no dependency on it"),
        ("<x:depend xmlns:x='http://example.org/x'>std_msgs</x:depend>", "declares no dependency on it"),
    ], ids=["is-1", "not-2", "quoted", "is-2", "both", "other-variable", "malformed", "in-export", "deeper",
            "other-namespace"])
    def test_what_counts_as_a_declaration_for_ros_2(self, tmp_path, elements, message):
        make_package(tmp_path, depends=("rclpy",))
        self.declare(tmp_path, elements)
        issues = found(tmp_path, "dependencies")
        assert [message in issue["message"] for issue in issues] == ([True] if message else [])

    def test_what_rclpy_brings_is_not_declared_by_a_rclpy_for_ros_1(self, tmp_path):
        make_package(tmp_path, depends=("std_msgs",), files={
            "demo/driver.py": NODE + "from action_msgs.msg import GoalStatus\nimport yaml\n"})
        self.declare(tmp_path, "<depend condition='$ROS_VERSION == 1'>rclpy</depend>")
        none, keys, ros_1 = (issue["message"] for issue in found(tmp_path, "dependencies"))
        assert "imports action_msgs, but" in none and "imports yaml (rosdep key python3-yaml), but" in keys
        assert "imports rclpy, but package.xml declares it only for ROS 1" in ros_1

    FOR_ROS_1 = "".join(f"<depend condition='$ROS_VERSION == 1'>{name}</depend>"
                        for name in ("geometry_msgs", "costmap_2d_msgs", "python3-serial"))

    @pytest.mark.parametrize("source,named", [
        ("import rclpy\nfrom geometry_msgs.msg import Twist\n", "geometry_msgs"),
        ("from geometry_msgs.msg import Twist\n", "geometry_msgs"),
        ("import rclpy\nimport serial\nfrom geometry_msgs.msg import Twist\n",
         "geometry_msgs, serial (rosdep key python3-serial)"),
        ("try:\n    import rclpy\nexcept ImportError:\n    import rospy\nfrom geometry_msgs.msg import Twist\n",
         "geometry_msgs"),
        # ROS 1 code, or an import ROS 2 may never reach
        ("import rospy\nimport serial\nfrom geometry_msgs.msg import Twist\n", None),
        ("import actionlib\nfrom geometry_msgs.msg import Twist\n", None),
        ("import tf\nfrom dynamic_reconfigure.server import Server\nfrom costmap_2d_msgs.msg import Grid\n", None),
        ("from geometry_msgs.msg import Twist\nfrom costmap_2d_msgs.msg import Grid\n", None),
        ("import os\nif os.environ['ROS_VERSION'] == '1':\n    from geometry_msgs.msg import Twist\n", None),
        ("try:\n    import rclpy\nexcept ImportError:\n    from geometry_msgs.msg import Twist\n", None),
        ("try:\n    from geometry_msgs.msg import Twist\nexcept ImportError:\n    pass\n", None),
        ("def ros_1():\n    from geometry_msgs.msg import Twist\n    return Twist\n", None),
    ], ids=["node", "helper", "two", "both", "rospy", "actionlib", "tf", "two-of-ros-1", "branch", "except", "try",
            "function"])
    def test_dependency_for_ros_1_that_ros_2_code_imports(self, tmp_path, source, named):
        make_package(tmp_path, files={"demo/tools.py": source})
        self.declare(tmp_path, self.FOR_ROS_1)
        messages = [issue["message"] for issue in found(tmp_path, "dependencies")]
        assert [f"imports {named}, but package.xml declares" in message and "only for ROS 1" in message
                for message in messages] == ([True] if named else [])

    # A namespace of the root is no part of the names in a manifest; another one is.

    def test_manifest_with_a_default_namespace_is_read_like_one_without(self, tmp_path):
        findings = []
        for folder, attribute in (("plain", ""), ("space", " xmlns='http://example.org/package'")):
            package = make_package(tmp_path / folder, installed=(), depends=("rclpy",), files={
                "launch/demo.launch.py": LAUNCH})
            exports(package, "<build_type>ament_python</build_type>")
            manifest = (package / "package.xml").read_text()
            (package / "package.xml").write_text(manifest.replace('format="3"', f'format="3"{attribute}'))
            findings.append(found(tmp_path / folder))
        assert findings[0] == findings[1] and {issue["check"] for issue in findings[0]} == {
            "dependencies", "install-rules"}

    def test_names_of_another_namespace_in_a_manifest_are_not_read(self, tmp_path):
        package = make_package(tmp_path, files={"launch/demo.launch.py": LAUNCH}, installed=())
        exports(package, "<build_type>ament_python</build_type><x:build_type>ament_cmake</x:build_type>")
        manifest = (package / "package.xml").read_text()
        (package / "package.xml").write_text(manifest.replace(
            'format="3">', 'format="3" xmlns="http://example.org/package" xmlns:x="http://example.org/x">\n'
            "  <x:name>other</x:name>"))
        assert [package.name for package in checks.find_packages(tmp_path)] == ["demo"]
        assert "ros2 launch demo" in found(tmp_path, "install-rules")[0]["message"]

    def test_tf2_ros_is_provided_by_tf2_ros_py(self, tmp_path):
        make_package(tmp_path, depends=("rclpy", "std_msgs", "tf2_ros_py"),
                     files={"demo/driver.py": NODE + "from tf2_ros import TransformBroadcaster\n"})
        assert found(tmp_path) == []
        make_package(tmp_path / "second", name="other", depends=("rclpy", "std_msgs"),
                     files={"other/driver.py": NODE + "from tf2_ros import TransformBroadcaster\n"})
        assert "imports tf2_ros," in found(tmp_path / "second", "dependencies")[0]["message"]

    def test_interfaces_that_come_with_rclpy(self, tmp_path):
        imports = "from rcl_interfaces.msg import SetParametersResult\nfrom lifecycle_msgs.msg import State\n"
        make_package(tmp_path, files={"demo/driver.py": NODE + imports})
        assert found(tmp_path) == []
        make_package(tmp_path / "second", name="plain", depends=("std_msgs",),
                     files={"plain/driver.py": "from rcl_interfaces.msg import Log\nfrom std_msgs.msg import String\n"
                                               "def main():\n    pass\n"})
        assert "imports rcl_interfaces," in found(tmp_path / "second", "dependencies")[0]["message"]

    def test_test_code_setup_and_launch_files_are_not_read(self, tmp_path):
        make_package(tmp_path, installed=("launch",), files={
            "test/test_driver.py": "from sensor_msgs.msg import Imu\n",
            "demo/test_helpers.py": "from nav_msgs.msg import Path\n",
            "demo/driver_test.py": "from geometry_msgs.msg import Twist\n",
            "launch/demo.launch.py": "from visualization_msgs.msg import Marker\n" + LAUNCH})
        assert found(tmp_path) == []

    def test_module_the_package_ships_is_not_a_dependency(self, tmp_path):
        make_package(tmp_path, files={
            "demo_msgs/__init__.py": "", "demo_msgs/shapes.py": "SQUARE = 4\n",
            "demo/driver.py": NODE + "from demo_msgs import shapes\n"})
        assert found(tmp_path) == []

    # What the package ships is what `import` finds of it once it is installed, not every name in its root.

    LIBRARY = "x = 1\n\n\nclass Serial:\n    pass\n"

    def outside(self, tmp_path, source, files, setup=None, cmake=None, build_type=None, depends=("rclpy",)):
        """The modules a file with *source* imports without a declaration, for a package that holds *files*."""
        package = make_package(tmp_path, depends=depends, setup=False, files={
            "demo/driver.py": source, **files, **({"CMakeLists.txt": cmake} if cmake else {})})
        if setup is not None:
            (package / "setup.py").write_text(
                f"from setuptools import setup\n\nsetup(name='demo', packages=['demo'], {setup})\n")
        if build_type:
            exports(package, f"<build_type>{build_type}</build_type>")
        issues = found(tmp_path, "dependencies")
        assert all(issue["severity"] == "warning" for issue in issues)
        return [name for name in ("robot_msgs", "serial", "cv_bridge", "tf2_ros")
                if any(name in issue["message"].partition(", but package.xml")[0] for issue in issues)]

    @pytest.mark.parametrize("module,source", [
        ("robot_msgs", "from robot_msgs import x\n"), ("serial", "from serial import Serial\n")])
    @pytest.mark.parametrize("files,setup", [
        ({}, ""),
        ({"MODULE": "notes\n"}, ""),
        ({"MODULE/readme.md": "notes\n"}, ""),
        ({"MODULE/tools/gen.py": LIBRARY}, ""),
        ({"MODULE/a.launch.py": LIBRARY}, ""),
        ({"MODULE/tools.py": LIBRARY}, ""),
        ({"MODULE.py": LIBRARY}, ""),
        ({"MODULE.py": LIBRARY}, "py_modules=None"),
        ({"MODULE.py": LIBRARY}, "py_modules=['other']"),
        ({"MODULE.py": LIBRARY}, "package_dir={'': 'src'}, py_modules=['MODULE']"),
        ({"demo/MODULE.py": LIBRARY}, "py_modules=['MODULE']"),
        ({}, "py_modules=['MODULE']"),
        ({"src/MODULE/__init__.py": LIBRARY}, ""),
        ({"src/other/__init__.py": LIBRARY}, "package_dir={'': 'src'}"),
        ({"src/MODULE/readme.md": "notes\n"}, "package_dir={'MODULE': 'src/MODULE'}"),
        ({"src/other/__init__.py": LIBRARY}, "package_dir=find_dirs()"),
        ({"MODULE.txt": "notes\n"}, "**options"),
    ], ids=["nothing", "plain-file", "data-folder", "deeper-code", "launch-file", "other-module", "root-module",
            "no-modules", "other-listed", "listed-elsewhere", "below-a-package", "listed-but-absent",
            "src-not-named", "src-without-it", "package-dir-without-code", "computed-place-without-it",
            "computed-setup-without-it"])
    def test_a_name_in_the_package_that_no_import_finds_is_reported(self, tmp_path, module, source, files, setup):
        files = {name.replace("MODULE", module): text for name, text in files.items()}
        assert self.outside(tmp_path, source, files, setup.replace("MODULE", module)) == [module]

    @pytest.mark.parametrize("module,source", [
        ("robot_msgs", "from robot_msgs import x\n"), ("serial", "from serial import Serial\n")])
    @pytest.mark.parametrize("files,setup", [
        ({"MODULE/__init__.py": LIBRARY}, ""),
        ({"MODULE/__init__.cpython-312-x86_64-linux-gnu.so": ""}, ""),
        ({"MODULE/__init__.pyi": LIBRARY}, ""),
        ({"MODULE.py": LIBRARY}, "py_modules=['MODULE']"),
        ({"MODULE.py": LIBRARY}, "py_modules=['other'] + ['MODULE']"),
        ({"MODULE.py": LIBRARY}, "py_modules=[path[:-3] for path in os.listdir('.')]"),
        ({"MODULE.py": LIBRARY}, "**options"),
        ({"src/MODULE/__init__.py": LIBRARY}, "package_dir={'': 'src'}"),
        ({"src/MODULE.py": LIBRARY}, "package_dir={'': 'src'}, py_modules=['MODULE']"),
        ({"lib/python/__init__.py": LIBRARY}, "package_dir={'demo': 'demo', 'MODULE': 'lib/python'}"),
        ({"MODULE/__init__.py": LIBRARY}, "package_dir={'': 'src'}"),
        ({"lib/python/MODULE/__init__.py": LIBRARY}, "package_dir=find_dirs()"),
        ({"lib/python/MODULE/__init__.py": LIBRARY}, "package_dir={'': os.path.join(here, 'lib/python')}"),
        ({"lib/python/MODULE/__init__.py": LIBRARY}, "package_dir={'demo': 'demo', **places}"),
        ({"lib/python/MODULE/__init__.py": LIBRARY}, "**options"),
        ({"scripts/MODULE.py": LIBRARY, "scripts/run.py": "import MODULE\n"},
         "scripts=['scripts/run.py', 'scripts/MODULE.py'], entry_points={}"),
    ], ids=["package", "compiled", "stub", "listed", "listed-in-parts", "computed-list", "computed-setup", "src",
            "listed-in-src", "package-dir", "root-beside-src", "computed-mapping", "computed-place",
            "opened-mapping", "anywhere", "beside-the-scripts"])
    def test_a_module_the_package_installs_is_its_own(self, tmp_path, module, source, files, setup):
        files = {name.replace("MODULE", module): text.replace("MODULE", module) for name, text in files.items()}
        assert self.outside(tmp_path, source, files, setup.replace("MODULE", module)) == []

    def test_names_of_setup_py_say_where_the_modules_lie(self, tmp_path):
        package = make_package(tmp_path, depends=("rclpy",), files={
            "demo/driver.py": "import cv_bridge\nimport robot_msgs\nimport serial\nfrom tf2_ros import Buffer\n",
            "elsewhere/cv_bridge/__init__.py": "", "code/robot_msgs/__init__.py": "",
            "code/serial.py": self.LIBRARY, "code/tf2_ros.py": self.LIBRARY})
        (package / "setup.py").write_text(
            "from setuptools import find_packages, setup\n\nSOURCE = 'code'\nPLACES = {'': SOURCE}\n"
            "MODULES = ['serial']\n"
            "setup(name='demo', packages=find_packages(SOURCE), package_dir=PLACES, py_modules=MODULES)\n")
        issue, = found(tmp_path, "dependencies")
        assert "imports cv_bridge, tf2_ros, but" in issue["message"]

    @pytest.mark.parametrize("setup,config,own", [
        ("", "[options]\npackage_dir =\n  = src\n", True),
        ("", "[options]\npackage-dir = =src\n", True),
        ("", "[options]\npackages = find:\n[options.packages.find]\nwhere = src\n", True),
        ("", "[options]\npackage_dir =\n  robot_msgs = src/robot_msgs\n  serial = src/serial\n", True),
        ("", "[options]\npackage_dir =\n  = %(missing)s\n", True),
        ("", "[options\n", True),
        ("", "[options]\npackage_dir =\n  = code\n", False),
        ("", "[options]\nzip_safe = true\n", False),
        ("package_dir={'': '.'}", "[options]\npackage_dir =\n  = src\n", False),
    ], ids=["package-dir", "dashes", "find", "each", "unreadable-value", "unreadable-file", "elsewhere", "no-place",
            "setup-py-first"])
    def test_setup_cfg_says_where_the_packages_lie(self, tmp_path, setup, config, own):
        files = {"setup.cfg": config, "src/robot_msgs/__init__.py": "", "src/serial/__init__.py": self.LIBRARY}
        assert self.outside(tmp_path, "import robot_msgs\nimport serial\n", files, setup) == (
            [] if own else ["robot_msgs", "serial"])

    @pytest.mark.parametrize("setup,config,own", [
        ("", "py_modules = robot_msgs, serial", True),
        ("", "py-modules =\n  robot_msgs\n  serial", True),
        ("py_modules=[]", "py_modules = robot_msgs, serial", True),
        ("py_modules=['other']", "py_modules = robot_msgs, serial", False),
        ("", "py_modules = other", False),
    ], ids=["line", "lines", "empty-in-setup-py", "setup-py-first", "other"])
    def test_setup_cfg_lists_the_modules(self, tmp_path, setup, config, own):
        files = {"setup.cfg": f"[options]\n{config}\n", "robot_msgs.py": "", "serial.py": self.LIBRARY}
        assert self.outside(tmp_path, "import robot_msgs\nimport serial\n", files, setup) == (
            [] if own else ["robot_msgs", "serial"])

    @pytest.mark.parametrize("project,own", [
        ("[tool.setuptools]\npy-modules = ['robot_msgs', 'serial']\n", {"root"}),
        ("[tool.setuptools]\npy-modules = ['robot_msgs', 'serial']\npackage-dir = {'' = 'src'}\n",
         {"module", "package"}),
        ("[tool.setuptools.package-dir]\n'' = 'src'\n", {"package"}),
        ("[tool.setuptools]\npackages = ['demo']\npackage-dir = {robot_msgs = 'src/robot_msgs', "
         "serial = 'src/serial'}\n", {"package"}),
        ("[tool.setuptools.packages.find]\nwhere = ['src']\n", {"package"}),
        ("[tool.setuptools]\npackages = ['demo']\n", set()),
        ("[tool.black]\nline-length = 100\n", set()),
    ], ids=["modules", "modules-in-src", "package-dir", "each", "find", "nothing", "other-tool"])
    @pytest.mark.parametrize("place,files", [
        ("root", {"robot_msgs.py": "", "serial.py": LIBRARY}),
        ("module", {"src/robot_msgs.py": "", "src/serial.py": LIBRARY}),
        ("package", {"src/robot_msgs/__init__.py": "", "src/serial/__init__.py": LIBRARY}),
    ], ids=["root", "module", "package"])
    @pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib is Python 3.11+")
    def test_pyproject_says_what_the_package_ships(self, tmp_path, project, own, place, files):
        assert self.outside(tmp_path, "import robot_msgs\nimport serial\n", {"pyproject.toml": project, **files},
                            "") == ([] if place in own else ["robot_msgs", "serial"])

    def test_pyproject_that_cannot_be_read_leaves_the_place_open(self, tmp_path, monkeypatch):
        monkeypatch.setitem(sys.modules, "tomllib", None)
        files = {"pyproject.toml": "[tool.setuptools]\nzip-safe = true\n", "code/robot_msgs/__init__.py": "",
                 "serial/readme.md": "notes\n"}
        assert self.outside(tmp_path, "import robot_msgs\nimport serial\n", files, "") == ["serial"]

    def test_setup_without_packages_ships_what_setuptools_finds(self, tmp_path):
        # Without packages= and py_modules= it takes all of src/; without a src/ the packages of the root, and a
        # module there only when there is no package.
        for folder, files, own in (("src", {"src/robot_msgs/__init__.py": ""}, True),
                                   ("module", {"src/robot_msgs.py": ""}, True), ("root", {"robot_msgs.py": ""}, False),
                                   ("beside", {"robot_msgs.py": "", "src/other.py": ""}, False)):
            package = make_package(tmp_path / folder, depends=("rclpy",), files={
                "demo/driver.py": "import robot_msgs\n", **files})
            (package / "setup.py").write_text("from setuptools import setup\nsetup(name='demo')\n")
            assert (found(tmp_path / folder, "dependencies") == []) is own

    @pytest.mark.parametrize("source,files,named", [
        ("from cv_bridge import CvBridge\n", {"cv_bridge/a.launch.py": ""}, ["cv_bridge"]),
        ("from tf2_ros import Buffer\n", {"tf2_ros/tools/gen.py": ""}, ["tf2_ros"]),
        ("import serial\n", {"serial/tools/flash.py": ""}, ["serial"]),
        ("import serial\n", {"serial/flash.py": ""}, ["serial"]),
        ("from robot_msgs import x\n", {"robot_msgs/x.py": ""}, []),
        ("from robot_msgs import x, y\n", {"robot_msgs/x.py": "", "robot_msgs/y/__init__.py": ""}, []),
        ("from robot_msgs import x, y\n", {"robot_msgs/x.py": ""}, ["robot_msgs"]),
        ("from robot_msgs import x\nfrom robot_msgs import y\n", {"robot_msgs/x.py": ""}, ["robot_msgs"]),
        ("from robot_msgs import *\n", {"robot_msgs/x.py": ""}, ["robot_msgs"]),
        ("from robot_msgs.x import A\n", {"robot_msgs/x.py": ""}, []),
        ("from robot_msgs.x import A\n", {"robot_msgs/x.cpython-312-x86_64-linux-gnu.so": ""}, []),
        ("from robot_msgs.x import A\n", {"robot_msgs/x/readme.md": ""}, ["robot_msgs"]),
        ("import robot_msgs.a.b\n", {"robot_msgs/a/b.py": ""}, []),
        ("import robot_msgs.a.c\n", {"robot_msgs/a/b.py": ""}, ["robot_msgs"]),
        ("from robot_msgs.a.b import C\n", {"robot_msgs/a/__init__.py": ""}, []),
        ("from serial import tools\n", {"serial/tools.py": ""}, []),
        ("from robot_msgs import x\n\ntry:\n    from robot_msgs import y\nexcept ImportError:\n    y = None\n",
         {"robot_msgs/x.py": ""}, []),
    ])
    def test_a_folder_without_init_holds_only_the_modules_in_it(self, tmp_path, source, files, named):
        assert self.outside(tmp_path, source, files, "") == named

    @pytest.mark.parametrize("lines,files,own", [
        ("", {"robot_msgs/__init__.py": ""}, True),
        ("", {"robot_msgs.py": ""}, False),
        ("install(PROGRAMS robot_msgs.py DESTINATION lib/${PROJECT_NAME})", {"robot_msgs.py": ""}, True),
        ("", {"robot_msgs/readme.md": ""}, False),
        ("", {"python/robot_msgs/__init__.py": ""}, False),
        ("ament_python_install_package(robot_msgs PACKAGE_DIR python/robot_msgs)",
         {"python/robot_msgs/__init__.py": ""}, True),
        ("ament_python_install_package(robot_msgs\n  PACKAGE_DIR ${CMAKE_CURRENT_SOURCE_DIR}/src/library)",
         {"src/library/__init__.py": ""}, True),
        ("foreach(name demo robot_msgs)\n  ament_python_install_package(${name} PACKAGE_DIR python/${name})\n"
         "endforeach()", {"python/robot_msgs/__init__.py": ""}, True),
        ("ament_python_install_package(robot_msgs PACKAGE_DIR ${CMAKE_CURRENT_BINARY_DIR}/generated)", {}, True),
        ("ament_python_install_package(${name} PACKAGE_DIR python/${name})",
         {"python/robot_msgs/__init__.py": ""}, True),
        ("ament_python_install_package(robot_msgs PACKAGE_DIR python/robot_msgs)",
         {"python/robot_msgs/readme.md": ""}, False),
        ("ament_python_install_package(demo PACKAGE_DIR python/robot_msgs)",
         {"python/robot_msgs/__init__.py": ""}, False),
        ("# ament_python_install_package(robot_msgs PACKAGE_DIR python/robot_msgs)",
         {"python/robot_msgs/__init__.py": ""}, False),
        ("add_subdirectory(python)", {"python/CMakeLists.txt": "ament_python_install_package(robot_msgs)\n",
                                      "python/robot_msgs/__init__.py": ""}, True),
        ("ament_python_install_module(python/robot_msgs.py)", {"python/robot_msgs.py": ""}, True),
        ("ament_python_install_module(python/robot_msgs.py)", {"python/readme.md": ""}, False),
        ("ament_python_install_module(python/robot_msgs.py DESTINATION_SUFFIX tools)",
         {"python/robot_msgs.py": ""}, False),
        ("install(DIRECTORY src/robot_msgs DESTINATION ${PYTHON_INSTALL_DIR})", {"src/robot_msgs/__init__.py": ""},
         True),
        ("install(DIRECTORY scripts/ DESTINATION lib/${PROJECT_NAME})", {"scripts/robot_msgs.py": ""}, True),
        ("install(PROGRAMS scripts/run.py scripts/robot_msgs.py DESTINATION lib/${PROJECT_NAME})",
         {"scripts/robot_msgs.py": "", "scripts/run.py": ""}, True),
        ("file(GLOB scripts scripts/*.py)\ninstall(PROGRAMS ${scripts} DESTINATION lib/${PROJECT_NAME})",
         {"scripts/robot_msgs.py": ""}, True),
        ("find_scripts(scripts)\ninstall(PROGRAMS ${scripts} DESTINATION lib/${PROJECT_NAME})",
         {"tools/robot_msgs.py": ""}, True),
        ("install(PROGRAMS scripts/run.py DESTINATION lib/${PROJECT_NAME})",
         {"scripts/robot_msgs.py": "", "scripts/run.py": ""}, False),
        ("install(DIRECTORY scripts/ DESTINATION share/${PROJECT_NAME})", {"scripts/robot_msgs.py": ""}, False),
        ("message(\"", {"python/robot_msgs/__init__.py": ""}, True),
        ("message(\"", {"python/robot_msgs/readme.md": ""}, False),
    ], ids=["root", "root-module", "installed-root-module", "data-folder", "not-installed", "package-dir",
            "other-name", "loop", "generated",
            "unknown-name", "no-code", "under-another-name", "comment", "subdirectory", "module", "absent-module",
            "module-in-a-package",
            "install-directory", "install-contents", "install-programs", "install-glob", "install-computed",
            "beside-a-program", "install-data", "unreadable", "unreadable-without-code"])
    def test_what_cmake_installs_is_the_package_s_own(self, tmp_path, lines, files, own):
        cmake = "project(demo)\nfind_package(ament_cmake_python REQUIRED)\n" + lines + "\nament_package()\n"
        assert self.outside(tmp_path, "from robot_msgs import x\n" if "x.py" in files else "import robot_msgs\n",
                            files, cmake=cmake, build_type="ament_cmake") == ([] if own else ["robot_msgs"])

    @pytest.mark.parametrize("build_type,own", [("ament_python", False), ("ament_cmake", True), (None, True)])
    def test_the_build_type_says_which_file_installs_the_modules(self, tmp_path, build_type, own):
        cmake = "project(demo)\nament_python_install_package(robot_msgs PACKAGE_DIR python/robot_msgs)\n"
        cmake += "install(FILES cv_bridge.py DESTINATION ${PYTHON_INSTALL_DIR})\n"
        files = {"python/robot_msgs/__init__.py": "", "cv_bridge.py": ""}
        assert self.outside(tmp_path, "import robot_msgs\nimport cv_bridge\n", files, "", cmake, build_type) == (
            [] if own else ["robot_msgs", "cv_bridge"])

    def test_a_module_that_one_of_two_build_files_installs_is_its_own(self, tmp_path):
        assert self.outside(tmp_path, "import robot_msgs\nimport cv_bridge\n", {
            "robot_msgs.py": "", "cv_bridge.py": ""}, "py_modules=['robot_msgs']", "project(demo)\n") == ["cv_bridge"]

    def test_generated_interfaces_of_the_package_are_its_own(self, tmp_path):
        make_package(tmp_path, "robot_msgs", depends=("rclpy",), setup=False, files={
            "robot_msgs/driver.py": "from robot_msgs.msg import State\n", "msg/State.msg": "int32 x\n",
            "CMakeLists.txt": "project(robot_msgs)\nrosidl_generate_interfaces(robot_msgs msg/State.msg)\n"})
        (tmp_path / "robot_msgs" / "robot_msgs" / "__init__.py").unlink()
        assert found(tmp_path, "dependencies") == []

    @pytest.mark.parametrize("files,message", [
        ({"geometry_msgs/__init__.py": ""}, None),
        ({"geometry_msgs/readme.md": ""}, "only for ROS 1"),
        ({"geometry_msgs": ""}, "only for ROS 1"),
    ], ids=["package", "data-folder", "plain-file"])
    def test_own_module_with_the_name_of_a_dependency_for_ros_1(self, tmp_path, files, message):
        make_package(tmp_path, files={"demo/tools.py": "from geometry_msgs.msg import Twist\n", **files})
        self.declare(tmp_path, self.FOR_ROS_1)
        assert [message in issue["message"] for issue in found(tmp_path, "dependencies")] == (
            [True] if message else [])

    @pytest.mark.parametrize("files,ros_1", [
        ({"tf/__init__.py": ""}, False), ({"tf/readme.md": ""}, True), ({"tf": ""}, True)],
        ids=["package", "data-folder", "plain-file"])
    def test_only_a_module_of_its_own_keeps_a_file_from_being_ros_1_code(self, tmp_path, files, ros_1):
        make_package(tmp_path, files={"demo/tools.py": "import tf\nfrom geometry_msgs.msg import Twist\n", **files})
        self.declare(tmp_path, self.FOR_ROS_1)
        assert (found(tmp_path, "dependencies") == []) is ros_1

    @pytest.mark.parametrize("files,ros_1", [({"motor_tools/__init__.py": ""}, False), ({"motor_tools": ""}, True)],
                             ids=["package", "plain-file"])
    def test_own_module_is_no_second_dependency_for_ros_1(self, tmp_path, files, ros_1):
        make_package(tmp_path, files={
            "demo/tools.py": "import motor_tools\nfrom geometry_msgs.msg import Twist\n", **files})
        self.declare(tmp_path, self.FOR_ROS_1 + "<depend condition='$ROS_VERSION == 1'>motor_tools</depend>")
        assert (found(tmp_path, "dependencies") == []) is ros_1

    def test_a_cut_file_list_does_not_hide_where_the_modules_lie(self, tmp_path, monkeypatch):
        monkeypatch.setattr(checks, "MAX_FILES_PER_PACKAGE", 6)
        files = {f"meshes/{number}.stl": "" for number in range(9)}
        files.update({"robot_msgs/__init__.py": "", "zzz/serial/__init__.py": ""})
        assert self.outside(tmp_path, "import robot_msgs\nimport serial\n", files, "**options") == []
        assert self.outside(tmp_path / "plain", "import robot_msgs\nimport serial\n", files, "") == ["serial"]

    def test_relative_and_ordinary_imports_are_ignored(self, tmp_path):
        make_package(tmp_path, files={
            "demo/driver.py": NODE + "from . import helpers\nfrom .camera_msgs import Frame\nimport numpy\n",
            "demo/helpers.py": "", "demo/camera_msgs.py": "Frame = 1\n",
            "demo/broken.py": "import sensor_msgs.msg (\n"})
        assert found(tmp_path) == []


class TestMissingQos:
    @pytest.mark.parametrize("call,name", [
        ("self.create_publisher(String, 'status')", "create_publisher()"),
        ("self.create_subscription(String, 'command', self.on_message)", "create_subscription()"),
        ("self.create_subscription(String, 'command', callback=self.on_message)", "create_subscription()"),
    ])
    def test_endpoint_without_a_qos_argument(self, tmp_path, call, name):
        make_package(tmp_path, files={"demo/driver.py": node_source(f"self.endpoint = {call}")})
        issue, = found(tmp_path, "missing-qos")
        assert issue["severity"] == "error" and issue["file"] == "demo/demo/driver.py"
        assert issue["line"] == 9
        assert name in issue["message"] and "TypeError" in issue["message"]

    @pytest.mark.parametrize("call", [
        "self.create_publisher(String, 'status', 10)",
        "self.create_publisher(String, 'status', qos_profile=10)",
        "self.create_publisher(String, 'status', QoSProfile(depth=1))",
        "self.create_subscription(String, 'command', self.on_message, 10)",
        "self.create_subscription(String, 'command', self.on_message, qos_profile=profile)",
        "self.create_publisher(*arguments)",
        "self.create_subscription(String, 'command', self.on_message, **options)",
    ])
    def test_endpoint_with_qos_or_unreadable_arguments_is_silent(self, tmp_path, call):
        make_package(tmp_path, files={"demo/driver.py": node_source(f"self.endpoint = {call}")})
        assert found(tmp_path) == []

    def test_file_that_does_not_use_rclpy_is_not_read(self, tmp_path):
        make_package(tmp_path, files={
            "demo/bus.py": "class Bus:\n    def start(self):\n        self.create_publisher(int, 'x')\n"})
        assert found(tmp_path) == []

    # Only a call on what may be an rclpy node is held to rclpy's signature.

    FACTORY = "class Factory:\n    def create_publisher(self, node, topic):\n        return node, topic\n"

    def missing(self, tmp_path, body, extra="", files=None):
        source = ("import rclpy\nfrom rclpy.node import Node\nfrom std_msgs.msg import String\n" + extra
                  + "\n\n" + textwrap.dedent(body).strip("\n") + "\n")
        make_package(tmp_path, files={"demo/tools.py": source, **(files or {})})
        return [issue["line"] for issue in found(tmp_path, "missing-qos")]

    @pytest.mark.parametrize("body,files", [
        ("def run(node):\n    Factory().create_publisher(node, '/d')", None),
        ("def run(node):\n    f = Factory()\n    f.create_publisher(node, '/d')", None),
        ("def run(f: Factory, node):\n    f.create_publisher(node, '/d')", None),
        ("class User:\n    def __init__(self, node):\n        self.factory = Factory()\n"
         "        self.factory.create_publisher(node, '/d')", None),
        ("class Wrapper(Factory, Node):\n    def start(self):\n        self.create_publisher(String, '/d')", None),
        ("class Bus:\n    def create_publisher(self, kind, topic):\n        pass\n\n"
         "    def start(self):\n        self.create_publisher(String, '/d')", None),
        ("class Tuned(Node):\n    def create_publisher(self, kind, topic, qos=10):\n"
         "        return super().create_publisher(kind, topic, qos)\n\n"
         "    def start(self):\n        self.create_publisher(String, '/d')", None),
    ], ids=["call", "local", "annotation", "attribute", "base-first", "own-class", "node-override"])
    def test_own_factory_with_that_method_name_is_not_rclpy(self, tmp_path, body, files):
        assert self.missing(tmp_path, body, self.FACTORY) == []

    @pytest.mark.parametrize("line", [
        "import sys\nthis = sys.modules[__name__]\n", "import code\ncode.interact(local=globals())\n"])
    def test_own_factory_in_a_module_that_takes_its_namespace_is_not_rclpy(self, tmp_path, line):
        body = "def run(node):\n    Factory().create_publisher(node, '/d')\n    node.create_publisher(String, '/d')"
        assert len(self.missing(tmp_path, body, line + self.FACTORY)) == 1  # the call on the node only

    @pytest.mark.parametrize("header,files", [
        ("from demo.factory import Factory", {"demo/factory.py": FACTORY}),
        ("from .factory import Factory", {"demo/factory.py": FACTORY}),
        ("from vendorlib import Factory", None),
    ], ids=["imported", "relative", "external"])
    def test_factory_from_another_module_is_not_rclpy(self, tmp_path, header, files):
        assert self.missing(tmp_path, "def run(node):\n    Factory().create_publisher(node, '/d')",
                            header, files) == []

    @pytest.mark.parametrize("body,line", [
        ("def run(node):\n    node.create_publisher(String, '/d')", 7),
        ("def run():\n    node = rclpy.create_node('x')\n    node.create_publisher(String, '/d')", 8),
        ("class User:\n    def __init__(self, node):\n        self.node = node\n"
         "        self.node.create_subscription(String, '/d', print)", 9),
        ("class Driver(Node):\n    def start(self):\n        super().create_publisher(String, '/d')", 8),
        ("class Driver(Node, Mixin):\n    def start(self):\n        self.create_publisher(String, '/d')", 8),
        ("def run():\n    node = Node('x')\n    node.create_publisher(String, '/d')", 8),
        ("class Mine(Node):\n    pass\n\n\ndef run():\n    node = Mine('x')\n"
         "    node.create_publisher(String, '/d')", 12),
        ("class User:\n    def __init__(self, node):\n        self.factory = Factory()\n"
         "        self.factory = node\n        self.factory.create_publisher(String, '/d')", 10),
    ], ids=["parameter", "create-node", "self-node", "super", "node-first", "node", "own-node", "mixed"])
    def test_call_on_what_may_be_an_rclpy_node_is_reported(self, tmp_path, body, line):
        mixin = "class Mixin:\n    def create_publisher(self, kind, topic):\n        pass\n"
        assert self.missing(tmp_path, body, self.FACTORY + mixin) == [line + 6]  # after the two classes

    # A class that derives from a class of another package is a node when it uses itself as one.

    VENDOR = "from rclpy.action import ActionClient\nfrom vendor.nodes import Mixin, VendorNode\n"

    @pytest.mark.parametrize("base,first,call", [
        ("VendorNode", "super().__init__('driver')", "self.create_publisher(String, '/d')"),
        ("VendorNode", "super(Driver, self).__init__(node_name='driver')",
         "self.create_subscription(String, '/d', print)"),
        ("VendorNode", "VendorNode.__init__(self, 'driver')", "super().create_publisher(String, '/d')"),
        ("VendorNode", "self.declare_parameter('rate', 1.0)", "self.create_publisher(String, '/d')"),
        ("VendorNode", "self.dock = ActionClient(self, String, 'dock')", "self.create_publisher(String, '/d')"),
        ("VendorNode", "super().__init__(node_name=make_name())", "self.create_publisher(String, '/d')"),
        ("VendorNode", "self.start = self.get_clock().now()", "self.create_publisher(String, '/d')"),
        ("VendorNode", "self.add_on_set_parameters_callback(print)", "self.create_publisher(String, '/d')"),
        ("VendorNode", "rclpy.spin_once(self, timeout_sec=0.1)", "self.create_publisher(String, '/d')"),
        ("Mixin, Node", "pass", "self.create_publisher(String, '/d')"),
        ("Mixin, Node", "pass", "super().create_publisher(String, '/d')"),
        ("Own, Node", "pass", "super().create_publisher(String, '/d')"),
        ("Shared", "pass", "self.create_publisher(String, '/d')"),
    ], ids=["name", "name-keyword", "base-init", "node-method", "action", "computed-name-keyword", "clock",
            "parameter-callback", "spin", "mixin", "mixin-super", "own-mixin-super", "own-class-between"])
    def test_node_class_derived_from_one_that_is_not_found_is_reported(self, tmp_path, base, first, call):
        extra = self.VENDOR + ("class Own:\n    pass\n"
                               "class Shared(VendorNode):\n    def tick(self):\n        self.get_logger().info('')\n")
        body = f"class Driver({base}):\n    def __init__(self):\n        {first}\n        {call}"
        assert self.missing(tmp_path, body, extra) == [16]

    @pytest.mark.parametrize("body", [
        "class Bridge(VendorNode):\n    def start(self):\n        self.create_publisher(String, '/d')",
        "class Bridge(VendorNode):\n    def __init__(self):\n        super().__init__('tcp://localhost:1883')\n"
        "        self.create_publisher(String, '/d')",
        "class Bridge(VendorNode):\n    def __init__(self, name):\n        super().__init__(name)\n"
        "        spin_once(poller, self)\n        self.create_publisher(String, '/d')",
        "class Bridge(VendorNode):\n    def create_timer(self, period):\n        pass\n\n"
        "    def start(self):\n        self.create_timer(1.0)\n        self.create_publisher(String, '/d')",
        "class Driver(VendorNode):\n    def create_publisher(self, kind, topic, qos=10):\n"
        "        return super().create_publisher(kind, topic, qos)\n\n"
        "    def start(self):\n        self.get_logger()\n        self.create_publisher(String, '/d')",
        "class Driver(Mixin, Factory, Node):\n    def start(self):\n        self.create_publisher(String, '/d')",
        "def run():\n    node = VendorNode('x')\n    node.create_publisher(String, '/d')",
        "def run(node: VendorNode):\n    node.create_publisher(String, '/d')",
    ], ids=["no-sign", "address", "computed-name", "own-timer", "own-method", "own-factory-behind", "object",
            "annotation"])
    def test_class_that_is_not_found_and_shows_no_node_is_silent(self, tmp_path, body):
        assert self.missing(tmp_path, body, self.VENDOR + self.FACTORY) == []

    @pytest.fixture(params=["workspace", "installed"])
    def other_package(self, request, tmp_path, monkeypatch):
        """Write modules of the package `vendor`: one of the workspace, or one under AMENT_PREFIX_PATH."""
        def write(**modules):
            files = {f"vendor/{name}.py": text for name, text in modules.items()}
            if request.param == "workspace":
                make_package(tmp_path / "ws", "vendor", files=files)
            else:
                root = tmp_path / "opt" / "lib" / "python3.12" / "site-packages"
                for name, text in {"vendor/__init__.py": "", **files}.items():
                    (root / name).parent.mkdir(parents=True, exist_ok=True)
                    (root / name).write_text(text)
                monkeypatch.setenv("AMENT_PREFIX_PATH", str(tmp_path / "opt"))
            return tmp_path / "ws"
        return write

    NODE_BASE = "from rclpy.node import Node\n\n\nclass Base(Node):\n    pass\n\n\nclass VendorNode(Base):\n    pass\n"
    SUBCLASS = "class Driver(VendorNode):\n    def start(self):\n        self.create_publisher(String, '/d')"
    OBJECT = "def run():\n    node = VendorNode('x')\n    node.create_publisher(String, '/d')"

    @pytest.mark.parametrize("body", [SUBCLASS, OBJECT], ids=["subclass", "object"])
    @pytest.mark.parametrize("module,modules", [
        ("vendor.nodes", {"nodes": NODE_BASE}),
        ("vendor", {"__init__": "from .nodes import VendorNode\n", "nodes": NODE_BASE}),
        ("vendor.api", {"api": "from vendor.nodes import VendorNode\n", "nodes": NODE_BASE}),
    ], ids=["module", "re-exported", "absolute"])
    def test_node_class_of_another_package_is_read(self, tmp_path, other_package, module, modules, body):
        root = other_package(**modules)
        assert self.missing(root, body, f"from {module} import VendorNode\n") == [9]

    @pytest.mark.parametrize("body", [
        SUBCLASS.replace("self.create", "self.get_logger()\n        self.create"), OBJECT], ids=["subclass", "object"])
    @pytest.mark.parametrize("source", [
        NODE_BASE.replace("class Base(Node):\n    pass", "class Base(Node):\n"
                          "    def create_publisher(self, kind, topic, qos=10):\n        pass"),
        "class VendorNode:\n    def create_publisher(self, kind, topic):\n        pass\n",
        "class VendorNode:\n    def __getattr__(self, name):\n        return name\n",
    ], ids=["default-qos", "not-a-node", "forwards"])
    def test_method_of_a_class_of_another_package_is_not_rclpy(self, tmp_path, other_package, source, body):
        root = other_package(nodes=source)
        assert self.missing(root, body, "from vendor.nodes import VendorNode\n") == []

    @pytest.mark.parametrize("source", [
        "from .generated import VendorNode\n", "from other import VendorNode\n", "from other import *\n",
        "VendorNode = make()\n", "class VendorNode(:\n", "from vendor.nodes import VendorNode\n",
    ], ids=["missing-module", "third-package", "star", "computed", "unparsable", "itself"])
    def test_object_of_a_class_that_cannot_be_read_whole_is_silent(self, tmp_path, other_package, source):
        root = other_package(nodes=source)
        assert self.missing(root, self.OBJECT, "from vendor.nodes import VendorNode\n") == []


class TestTimerPeriod:
    @pytest.mark.parametrize("call,expected", [
        ("self.create_timer(50, self.tick)  # 50 Hz", "says 50 Hz, which is 0.02 s"),
        ("self.create_timer(20, self.tick)  # every 20 ms", "says 20 ms, which is 0.02 s"),
        ("self.create_timer(\n    100.0,  # 100hz control loop\n    self.tick)", "says 100 hz, which is 0.01 s"),
    ])
    def test_period_that_contradicts_the_rate_next_to_it(self, tmp_path, call, expected):
        make_package(tmp_path, files={"demo/driver.py": node_source(f"self.timer = {call}")})
        issue, = found(tmp_path, "timer-period")
        assert issue["severity"] == "warning"
        assert expected in issue["message"] and "in seconds" in issue["message"]

    @pytest.mark.parametrize("call", [
        "self.create_timer(0.02, self.tick)  # 50 Hz",
        "self.create_timer(0.0205, self.tick)  # 50 Hz",
        "self.create_timer(0.02, self.tick)  # 20 ms",
        "self.create_timer(50, self.tick)",
        "self.create_timer(50, self.tick)  # watchdog",
        "self.create_timer(50, self.tick)  # 0 Hz",
        "self.create_timer(1.0 / rate, self.tick)  # 50 Hz",
        "self.create_timer(period, self.tick)  # 50 Hz",
        "self.create_timer(True, self.tick)  # 50 Hz",
        "self.create_timer(timer_period_sec=50, callback=self.tick)  # 50 Hz",
    ])
    def test_consistent_or_undecidable_period_is_silent(self, tmp_path, call):
        make_package(tmp_path, files={"demo/driver.py": node_source(f"self.timer = {call}")})
        assert found(tmp_path) == []


BLOCKING = """\
import rclpy
from rclpy.node import Node
from std_srvs.srv import Trigger
{header}

class Driver(Node):
    def __init__(self):
        super().__init__('driver')
        self.client = self.create_client(Trigger, 'arm')
        self.timer = self.create_timer(1.0, self.tick{timer_extra})
        self.sub = self.create_subscription(Trigger.Request, 'go', self.on_go, 10)
        self.srv = self.create_service(Trigger, 'reset', self.on_reset)

    def tick(self):
        {tick}

    def on_go(self, msg):
        {on_go}

    def on_reset(self, request, response):
        return response

    def helper(self):
        {helper}


def main():
    rclpy.init()
    node = Driver()
    rclpy.spin(node)
"""


def blocking(tick="pass", on_go="pass", helper="pass", header="", timer_extra=""):
    return BLOCKING.format(tick=tick, on_go=on_go, helper=helper, header=header, timer_extra=timer_extra)


class TestBlockingCalls:
    def workspace(self, tmp_path, source):
        make_package(tmp_path, depends=("rclpy", "std_srvs"), files={"demo/driver.py": source})
        return found(tmp_path)

    def test_synchronous_service_call_inside_a_callback(self, tmp_path):
        issue, = self.workspace(tmp_path, blocking(tick="self.client.call(Trigger.Request())"))
        assert (issue["check"], issue["severity"], issue["line"]) == ("blocking-call", "warning", 15)
        assert "inside the callback tick()" in issue["message"] and "call_async()" in issue["message"]

    @pytest.mark.parametrize("call", [
        "rclpy.spin_until_future_complete(self, future)", "rclpy.spin_once(self)", "rclpy.spin(self)"])
    def test_spinning_inside_a_callback(self, tmp_path, call):
        issue, = self.workspace(tmp_path, blocking(on_go=call))
        assert issue["check"] == "blocking-call" and "inside the callback on_go()" in issue["message"]

    def test_the_same_calls_outside_a_callback_are_silent(self, tmp_path):
        source = blocking(helper="self.client.call(Trigger.Request()); rclpy.spin_once(self)")
        assert self.workspace(tmp_path, source) == []

    def test_other_objects_with_a_call_method_are_silent(self, tmp_path):
        source = blocking(tick="self.bus.call(1); executor.spin_once(); self.client.call_async(None)")
        assert self.workspace(tmp_path, source) == []

    @pytest.mark.parametrize("header,timer_extra", [
        ("from rclpy.executors import MultiThreadedExecutor", ""),
        ("from rclpy.callback_groups import ReentrantCallbackGroup", ""),
        ("", ", callback_group=self.group"),
    ])
    def test_executor_or_callback_group_makes_it_undecidable(self, tmp_path, header, timer_extra):
        source = blocking(tick="self.client.call(Trigger.Request())", header=header, timer_extra=timer_extra)
        assert self.workspace(tmp_path, source) == []


def remapped(*pairs):
    listed = ", ".join(repr(pair) for pair in pairs)
    return launch(f"Node(package='demo', executable='driver', name='driver', remappings=[{listed}])")


class TestRemappings:
    def test_remapping_of_a_name_the_node_never_uses(self, tmp_path):
        make_package(tmp_path, files={"launch/demo.launch.py": remapped(("cmd", "/robot/cmd"))})
        issue, = found(tmp_path, "remapping")
        assert issue["severity"] == "warning" and issue["file"] == "demo/launch/demo.launch.py"
        assert "remaps 'cmd' to '/robot/cmd'" in issue["message"]
        assert "it uses: command, status" in issue["message"]

    # __node takes one token: with /robot/x as its value the node would not start.
    @pytest.mark.parametrize("origin,target", [
        ("command", "/robot/x"), ("/command", "/robot/x"), ("~/status", "/robot/x"), ("__node", "robot_x"),
        ("__ns", "/robot/x")])
    def test_remapping_of_a_name_the_node_uses_is_silent(self, tmp_path, origin, target):
        make_package(tmp_path, files={"launch/demo.launch.py": remapped((origin, target))})
        assert found(tmp_path) == []

    def test_services_and_actions_are_names_too(self, tmp_path):
        source = NODE.replace(
            "self.pub = ", "self.cli = self.create_client(String, 'arm')\n        "
            "self.act = ActionClient(self, String, 'follow')\n        self.pub = ")
        make_package(tmp_path, files={
            "demo/driver.py": source,
            "launch/demo.launch.py": remapped(("arm", "/a"), ("follow", "/f"), ("stop", "/s"))})
        issue, = found(tmp_path, "remapping")
        assert "remaps 'stop'" in issue["message"]

    @pytest.mark.parametrize("old,new", [
        ("self.create_publisher(String, 'status', 10)", "self.create_publisher(String, self.topic, 10)"),
        ("self.create_publisher(String, 'status', 10)", "self.create_publisher(*arguments)"),
        ("self.create_publisher(String, 'status', 10)", "self.create_publisher(String, qos_profile=10)"),
    ])
    def test_computed_names_make_it_undecidable(self, tmp_path, old, new):
        assert old in NODE
        make_package(tmp_path, files={"demo/driver.py": NODE.replace(old, new),
                                      "launch/demo.launch.py": remapped(("cmd", "/robot/cmd"))})
        assert found(tmp_path, "remapping") == []

    def test_computed_remapping_and_other_shapes_are_silent(self, tmp_path):
        text = launch("Node(package='demo', executable='driver', remappings=[(source, '/x'), pair, ('a', 'b', 'c')])",
                      "Node(package='demo', executable='driver', remappings=REMAPPINGS)")
        make_package(tmp_path, files={"launch/demo.launch.py": text})
        assert found(tmp_path) == []

    def test_node_without_endpoints_is_not_judged(self, tmp_path):
        make_package(tmp_path, files={"demo/driver.py": "import rclpy\ndef main():\n    pass\n",
                                      "launch/demo.launch.py": remapped(("cmd", "/robot/cmd"))})
        assert found(tmp_path) == []

    # rclpy and rcl create endpoints of their own for every node, unless a constructor flag
    # turns them off (rclpy node.py, lifecycle/node.py, parameter_service.py, logging_service.py,
    # type_description_service.py, time_source.py; rcl logging_rosout.c; rcl_lifecycle
    # com_interface.c; cited in docs/sources.json).

    def remaps(self, tmp_path, origin, source=NODE, files=None):
        make_package(tmp_path, files={"demo/driver.py": source, "launch/demo.launch.py": remapped((origin, "/x")),
                                      **(files or {})})
        return found(tmp_path, "remapping")

    @pytest.mark.parametrize("origin", [
        "/clock", "/rosout", "/parameter_events", "~/set_parameters", "/driver/set_parameters",
        "~/describe_parameters", "~/get_type_description"])
    def test_endpoints_every_node_has_are_silent(self, tmp_path, origin):
        assert self.remaps(tmp_path, origin) == []

    @pytest.mark.parametrize("origin", ["~/change_state", "~/transition_event", "/driver/get_state"])
    def test_lifecycle_endpoints_of_a_lifecycle_node_are_silent(self, tmp_path, origin):
        assert self.remaps(tmp_path, origin, LIFECYCLE_NODE) == []

    def test_a_rule_for_topics_or_services_reaches_only_those(self, tmp_path):
        topics = ["/parameter_events", "/rosout", "/clock", "~/transition_event"]
        services = [f"~/{name}" for name in (
            "describe_parameters", "get_parameter_types", "get_parameters", "list_parameters", "set_parameters",
            "set_parameters_atomically", "get_logger_levels", "set_logger_levels", "get_type_description",
            "change_state", "get_state", "get_available_states", "get_available_transitions", "get_transition_graph")]
        reached = [f"rostopic://{name}" for name in topics] + [f"rosservice://{name}" for name in services]
        missed = [f"rosservice://{name}" for name in topics] + [f"rostopic://{name}" for name in services]
        source = LIFECYCLE_NODE.replace("super().__init__('driver')",
                                        "super().__init__('driver', enable_logger_service=True)")
        make_package(tmp_path, files={"demo/driver.py": source, "launch/demo.launch.py": remapped(
            *((origin, "/x") for origin in reached + missed))})
        assert [issue["message"].split("'")[1] for issue in found(tmp_path, "remapping")] == missed

    @pytest.mark.parametrize("old,new", [
        ("super().__init__('driver')", "super().__init__('driver', enable_logger_service=True)"),
        ("super().__init__('driver')", "super().__init__('driver', **kwargs)"),
        ("super().__init__('driver')", "super().__init__('driver', enable_logger_service=self.flag)"),
    ], ids=["enabled", "kwargs", "not-written-out"])
    def test_logger_service_that_may_exist_is_silent(self, tmp_path, old, new):
        assert self.remaps(tmp_path, "~/set_logger_levels", NODE.replace(old, new)) == []

    def test_create_node_flags_are_read(self, tmp_path):
        source = ("import rclpy\nfrom std_msgs.msg import String\n\n\ndef main():\n    rclpy.init()\n"
                  "    node = rclpy.create_node('driver', enable_logger_service=True)\n"
                  "    node.create_publisher(String, 'status', 10)\n    rclpy.spin(node)\n")
        assert self.remaps(tmp_path, "~/set_logger_levels", source) == []
        issue, = self.remaps(tmp_path / "other", "cmd", source)
        assert "it uses: status" in issue["message"]

    @pytest.mark.parametrize("old,new,origin,reason", [
        ("super().__init__('driver')", "super().__init__('driver', enable_rosout=False)", "/rosout",
         "(the node is created with enable_rosout=False)"),
        ("super().__init__('driver')", "super().__init__('driver', start_parameter_services=False)",
         "~/set_parameters", "(the node is created with start_parameter_services=False)"),
        ("super().__init__('driver')", "super().__init__('driver')", "~/set_logger_levels",
         "(this service exists only from Jazzy on, and only when the node is created with "
         "enable_logger_service=True)"),
    ], ids=["rosout-off", "parameter-services-off", "logger-service-default"])
    def test_endpoint_the_constructor_turns_off_is_reported_with_the_reason(self, tmp_path, old, new, origin, reason):
        issue, = self.remaps(tmp_path, origin, NODE.replace(old, new))
        assert f"remaps '{origin}' to '/x'" in issue["message"] and reason in issue["message"]

    def test_create_node_that_turns_parameter_services_off_is_reported(self, tmp_path):
        source = ("import rclpy\nfrom std_msgs.msg import String\n\n\ndef main():\n    rclpy.init()\n"
                  "    node = rclpy.create_node('driver', start_parameter_services=False)\n"
                  "    node.create_publisher(String, 'status', 10)\n    rclpy.spin(node)\n")
        issue, = self.remaps(tmp_path, "~/set_parameters", source)
        assert "start_parameter_services=False" in issue["message"]

    def test_lifecycle_node_without_its_interface_is_reported(self, tmp_path):
        source = LIFECYCLE_NODE.replace("super().__init__('driver')",
                                        "super().__init__('driver', enable_communication_interface=False)")
        issue, = self.remaps(tmp_path, "~/change_state", source)
        assert "enable_communication_interface=False" in issue["message"]

    def test_lifecycle_endpoints_of_a_program_with_both_kinds_are_silent(self, tmp_path):
        other = LIFECYCLE_NODE.replace("class Driver(LifecycleNode):", "class Manager(LifecycleNode):").split(
            "def main")[0]
        source = NODE.replace("from std_msgs.msg import String", "from std_msgs.msg import String\n"
                              "from demo.manager import Manager")
        assert self.remaps(tmp_path, "~/change_state", source, {"demo/manager.py": other}) == []

    @pytest.mark.parametrize("origin", ["~/change_state", "~/cmd"])
    def test_names_no_node_has_are_still_reported(self, tmp_path, origin):
        issue, = self.remaps(tmp_path, origin)
        assert f"remaps '{origin}'" in issue["message"] and "it uses: command, status" in issue["message"]

    @pytest.mark.parametrize("header,line,origin", [
        ("from tf2_ros import Buffer, TransformListener",
         "self.listener = TransformListener(Buffer(), self)", "/tf"),
        ("from tf2_ros import Buffer, TransformListener",
         "self.listener = TransformListener(Buffer(), self)", "/tf_static"),
        ("from message_filters import Subscriber", "self.scan = Subscriber(self, String, 'scan')", "scan"),
        ("from rclpy.wait_for_message import wait_for_message", "wait_for_message(String, self, 'ready')", "ready"),
    ], ids=["tf", "tf-static", "message-filters", "wait-for-message"])
    def test_endpoints_a_library_makes_with_the_node_are_not_judged(self, tmp_path, header, line, origin):
        source = NODE.replace("from std_msgs.msg import String", f"from std_msgs.msg import String\n{header}").replace(
            "self.declare_parameter('rate', 10.0)", f"self.declare_parameter('rate', 10.0)\n        {line}")
        assert self.remaps(tmp_path, origin, source) == []

    HELPER = ("class Scanner:\n    def __init__(self, node, String):\n"
              "        node.create_subscription(String, 'scan', print, 10)\n")

    @pytest.mark.parametrize("origin,reported", [("scan", False), ("scna", True)])
    def test_endpoints_of_a_helper_module_count(self, tmp_path, origin, reported):
        source = NODE.replace("from std_msgs.msg import String", "from std_msgs.msg import String\n"
                              "from demo.scanner import Scanner").replace(
            "self.declare_parameter('rate', 10.0)", "self.scanner = Scanner(self, String)")
        issues = self.remaps(tmp_path, origin, source, {"demo/scanner.py": self.HELPER})
        assert len(issues) == reported
        if reported:
            assert "demo/driver.py (with the 1 package module it imports) creates no topic" in issues[0]["message"]
            assert "it uses: command, scan, status" in issues[0]["message"]

    # rcl makes both names fully qualified and compares those (remap.c, expand_topic_name.c, lexer.c, arguments.c;
    # cited in docs/sources.json).

    USES = {"arm": "self.create_client(String, 'arm')", "follow": "ActionClient(self, String, 'follow')"}

    def using(self, use):
        """The statement that makes the endpoint *use*: one of USES, else a subscription."""
        subscription = f"self.create_subscription(String, {use!r}, self.on_message, 10)"
        return f"self.endpoint = {self.USES.get(use, subscription)}"

    def ruled(self, root, origin, use, keywords="", init="", extra="", files=None, actions=""):
        """Remapping messages for the rule *origin* on a node driver that makes one endpoint, *use*."""
        source = node_source(self.using(use), header="from rclpy.action import ActionClient")
        rule = f"[({origin!r}, '/x')]" if isinstance(origin, str) else origin[0]
        node = f"Node(package='demo', executable='driver', {keywords} remappings={rule})"
        make_package(root, files={
            "demo/driver.py": source.replace("super().__init__('driver')", f"super().__init__('driver'{init})"),
            "launch/demo.launch.py": launch(*([actions] if actions else []) + [node], extra=extra), **(files or {})})
        return [issue["message"] for issue in found(root, "remapping")]

    IN_R1 = "name='driver', namespace='/r1',"

    @pytest.mark.parametrize("origin,use", [
        ("/r1/scan", "scan"), ("driver:scan", "scan"), ("rostopic:///r1/scan", "scan"), ("rostopic://scan", "scan"),
        ("driver:rostopic://scan", "scan"), ("/r1/driver/scan", "~/scan"), ("driver/scan", "~/scan"),
        ("/r1/driver/scan", "{node}/scan"), ("rosservice:///r1/arm", "arm"), ("/r1/follow", "follow"),
        ("follow/_action/send_goal", "follow"), ("rostopic://follow/_action/feedback", "follow"),
        ("/r1/driver/get_parameters", "scan"), ("driver:__ns", "scan"),
    ])
    def test_a_rule_is_compared_by_its_full_name(self, tmp_path, origin, use):
        assert self.ruled(tmp_path, origin, use, self.IN_R1) == []

    PUSH = "from launch_ros.actions import PushRosNamespace"
    SET = "from launch_ros.actions import SetRemap"

    @pytest.mark.parametrize("origin,kwargs", [
        ("/r1/scan", {"keywords": "namespace='r1',"}),
        ("/r1/scan", {"actions": "PushRosNamespace('r1')", "extra": PUSH}),
        ("/r1/cam/scan", {"actions": "PushRosNamespace('/r1'), PushRosNamespace(namespace='cam')", "extra": PUSH}),
        ("/fleet/r1/scan", {"keywords": "namespace='r1',", "actions": "PushRosNamespace('fleet')", "extra": PUSH}),
        ("/r1/scan", {"actions": "PushRosNamespace(PREFIX)", "extra": PUSH + "\n\nPREFIX = 'r1'"}),
        ("/r1/scan", {"actions": "PushRosNamespace(LaunchConfiguration('ns'))", "extra": PUSH}),
        ("/r1/scan", {"actions": "SetLaunchConfiguration('ros_namespace', 'r1')"}),
        ("/r1/scan", {"files": {"launch/robot.launch.py": launch(
            "Push(LaunchConfiguration('ns'))", extra="from launch_ros.actions import PushROSNamespace as Push")}}),
        ("/r1/scan", {"actions": "SetRemap('__ns', '/r1')", "extra": SET}),
        ("/r1/scan", {"actions": "SetRemap(src='driver:__ns', dst=LaunchConfiguration('ns'))", "extra": SET}),
        ("/r1/scan", {"actions": "SetRemap(LaunchConfiguration('from'), '/r1')", "extra": SET}),
        ("/r1/scan", {"actions": "SetRemap(**rule)", "extra": SET}),
        ("/r1/scan", {"init": ", namespace='r1'"}), ("/r1/scan", {"init": ", namespace=NAMESPACE"}),
        ("/r1/scan", {"init": ", **options"}),
    ], ids=["relative", "pushed", "pushed-twice", "pushed-before-relative", "pushed-name", "pushed-computed",
            "configuration", "pushed-elsewhere", "set-remap", "set-remap-computed", "set-remap-computed-rule",
            "set-remap-kwargs", "constructor", "constructor-computed", "constructor-kwargs"])
    def test_a_namespace_the_package_shows_is_allowed_for(self, tmp_path, origin, kwargs):
        assert self.ruled(tmp_path, origin, "scan", **kwargs) == []

    @pytest.mark.parametrize("pairs", ["[('__ns', '/r1'), ('/r1/scan', '/x')]", "[(RULE, '/r1'), ('/r1/scan', '/x')]",
                                       "[pair, ('/r1/scan', '/x')]"])
    def test_a_rule_beside_it_may_set_the_namespace(self, tmp_path, pairs):
        assert self.ruled(tmp_path, (pairs,), "scan") == []

    # The rules for the name and the namespace the launch file gives come before those of the list.

    @pytest.mark.parametrize("pairs,use,given", [
        ("[('__ns', '/r2'), ('/r2/scan', '/x')]", "scan", "namespace='/r1',"),
        ("[('__node', 'other'), ('/other/scan', '/x')]", "~/scan", "name='driver',"),
    ])
    def test_a_rule_beside_it_does_not_replace_what_the_launch_file_gives(self, tmp_path, pairs, use, given):
        assert self.ruled(tmp_path / "open", (pairs,), use) == []
        assert len(self.ruled(tmp_path / "given", (pairs,), use, given)) == 1

    # The arguments come before the rules for the name and namespace the launch file gives, and cli_args before both.

    ARGUMENTS = [
        {"keywords": "namespace='/r1', arguments=['--ros-args', '-r', '__ns:=/r2'],"},
        {"keywords": "namespace='/r1', ros_arguments=['-r', 'driver:__ns:=/r2'],"},
        {"keywords": "namespace='/r1', arguments=ARGUMENTS,"},
        {"keywords": "namespace='/r1', arguments=['--ros-args', '-r', LaunchConfiguration('rule')],"},
        {"keywords": "namespace='/r1',", "init": ", cli_args=['--ros-args', '-r', '__ns:=/r2']"},
        {"keywords": "namespace='/r1',", "init": ", cli_args=arguments"},
    ]

    @pytest.mark.parametrize("kwargs", ARGUMENTS, ids=["arguments", "ros-arguments", "computed", "computed-item",
                                                       "cli-args", "cli-args-computed"])
    def test_arguments_may_set_another_namespace(self, tmp_path, kwargs):
        assert self.ruled(tmp_path, "/r2/scan", "scan", **kwargs) == []
        assert self.ruled(tmp_path / "absolute", "/scan", "scan", **kwargs) == []

    def test_the_node_may_take_another_name_from_arguments_of_its_own(self, tmp_path):
        assert len(self.ruled(tmp_path / "given", "/other/scan", "~/scan", "name='driver',")) == 1
        assert self.ruled(tmp_path / "own", "/other/scan", "~/scan", "name='driver',",
                          init=", cli_args=['--ros-args', '-r', '__node:=other']") == []

    def started(self, root, call, origin):
        """Remapping messages for the rule *origin* on a node that uses scan, in a program that starts with *call*."""
        source = node_source(self.using("scan"), header="import sys\nfrom sys import argv").replace(
            "def main():\n    rclpy.init()", f"def main(args=None, *, given=None):\n    words = sys.argv\n    {call}")
        assert call in source
        make_package(root, files={"demo/driver.py": source, "launch/demo.launch.py": launch(
            f"Node(package='demo', executable='driver', remappings=[({origin!r}, '/x')])")})
        return [issue["message"] for issue in found(root, "remapping")]

    INIT_CALLS = [
        ("rclpy.init(args=['--ros-args', '-r', '__ns:=/r1'])", True), ("rclpy.init(args=arguments())", True),
        ("rclpy.init(**options)", True), ("rclpy.init(args=[])", True),
        ("rclpy.init()", False), ("rclpy.init(args=None)", False), ("rclpy.init(args=sys.argv)", False),
        ("rclpy.init(args=args)", False), ("rclpy.init(args=argv)", False), ("rclpy.init(args=sys.argv[1:])", False),
        ("rclpy.init(args=words)", False), ("rclpy.init(args=given)", False),
    ]

    @pytest.mark.parametrize("call,silent", INIT_CALLS)
    def test_rclpy_init_with_arguments_of_its_own(self, tmp_path, call, silent):
        assert len(self.started(tmp_path, call, "/r1/scan")) == (not silent)

    NO_NAMESPACE = ("(no Python launch file of this package pushes a namespace that would make it match, nor does the "
                    "node's source set one); the remapping has no effect.")

    @pytest.mark.parametrize("origin,use,kwargs,reason", [
        ("camera:scan", "scan", {"keywords": IN_R1}, "(the rule is for a node named 'camera')"),
        ("rosservice://scan", "scan", {"keywords": IN_R1}, "(for this node the rule means the service /r1/scan)"),
        ("rosservice:///clock", "scan", {"keywords": IN_R1}, "(for this node the rule means the service /clock)"),
        ("rostopic://~/get_parameters", "scan", {"keywords": IN_R1},
         "(for this node the rule means the topic /r1/driver/get_parameters)"),
        ("/r1/scan", "scan", {}, NO_NAMESPACE), ("/r1/driver/get_parameters", "scan", {}, NO_NAMESPACE),
        ("/r1/scan", "scan", {"actions": "GroupAction([PushRosNamespace('cam'), Node(package='a', executable='b')])",
                              "extra": PUSH}, NO_NAMESPACE),
        ("/r1/scan", "scan", {"actions": "PushRosNamespace(PREFIX)", "extra": PUSH + "\n\nPREFIX = 'cam'"},
         NO_NAMESPACE),
        ("/r1/scan", "scan", {"actions": "SetRemap('__ns', '/cam'), SetRemap('/image', '/r1')", "extra": SET},
         NO_NAMESPACE),
        ("/r1/scan", "scan", {"actions": "Node(package='a', executable='b', namespace='/r1')"}, NO_NAMESPACE),
        ("/r1/scan", "scan", {"files": {"launch/robot.launch.xml": '<launch><push_ros_namespace namespace="r1"/>'
                                                                   "</launch>"}}, NO_NAMESPACE),
        ("/r2/scan", "scan", {"keywords": "namespace='r1',"}, None),
        ("/cam/r1/scan", "scan", {"keywords": IN_R1, "actions": "PushRosNamespace('cam')", "extra": PUSH}, None),
        ("/r2/scan", "scan", {"init": ", namespace='r1'"}, NO_NAMESPACE),
        ("/cam/scan", "scan", {"keywords": "namespace='r1',", "init": ", namespace='cam'"}, None),
        ("/r1/scan", "scan", {"keywords": "arguments=['--verbose'],", "init": ", cli_args=None"}, NO_NAMESPACE),
    ], ids=["other-node", "other-kind", "clock-is-a-topic", "a-parameter-service-is-no-topic", "no-namespace",
            "no-namespace-for-a-parameter-service", "other-push", "other-pushed-name", "other-set-remap",
            "namespace-of-another-node", "pushed-in-an-xml-file", "other-relative", "pushed-around-an-absolute-one",
            "other-constructor", "constructor-beside-a-given-one", "arguments-without-a-rule"])
    def test_a_rule_for_another_place_is_reported_with_the_reason(self, tmp_path, origin, use, kwargs, reason):
        message, = self.ruled(tmp_path, origin, use, **kwargs)
        assert f"remaps '{origin}' to '/x'" in message and message.endswith("the remapping has no effect.")
        assert reason in message if reason else "it uses: scan); the remapping" in message

    @pytest.mark.parametrize("origin,use,meant", [
        ("/scan", "scan", "/scan"), ("scan", "/scan", "/r1/scan"), ("clock", "scan", "/r1/clock"),
        ("~/scan", "/scan", "/r1/driver/scan"),
    ])
    def test_a_rule_that_misses_the_namespace_is_reported(self, tmp_path, origin, use, meant):
        message, = self.ruled(tmp_path, origin, use, self.IN_R1)
        assert f"(for this node the rule means the name {meant}); the remapping has no effect." in message

    def test_a_parameter_service_without_the_namespace_is_reported(self, tmp_path):
        assert len(self.ruled(tmp_path, "/driver/set_parameters", "scan", self.IN_R1)) == 1

    # rcl_parse_arguments fails on these, so rclpy.init() raises.

    @pytest.mark.parametrize("origin", ["/r1/*", "/**/scan", "scan/", "{ns}/scan", "my-scan", "service://scan", "~",
                                        "2d/scan", "scan__raw", "/r1//scan", "", "__scan", "driver:"])
    def test_a_rule_rcl_refuses_is_reported_with_what_happens(self, tmp_path, origin):
        message, = self.ruled(tmp_path, origin, "scan", self.IN_R1)
        assert message == (f"remaps '{origin}' to '/x', but rcl does not accept '{origin}' as the name in a remap "
                           "rule, so the node does not start.")

    # The right half has rules of its own: a backreference, a kind or a substitution is not accepted there, a namespace
    # starts with a slash and a node name is one token.
    REFUSED_TARGETS = [("scan", target, "name") for target in (
        "my-output", "/x//y", "2invalid", "", "a__b", "*", "/a/", "~", "/", "\\\\1", "/x/\\\\1", "a.b", "{node}/x",
        "rostopic://x", "__a", "/a/2b")] + [("__ns", target, "namespace") for target in (
            "robot", "", "~/a", "//a", "/a__b")] + [("__node", target, "node name") for target in (
                "bad-name", "a__b", "/robot/x", "")] + [
                    ("__name", "a/b", "node name"), ("driver:__ns", "robot", "namespace")]

    def retargeted(self, tmp_path, origin, target, name="'scan'", extra=""):
        make_package(tmp_path, files={"demo/driver.py": NODE.replace("'status'", name), "launch/demo.launch.py": (
            LAUNCH.replace("output='screen'", f"remappings=[('{origin}', {target}){extra}]"))})
        return [issue["message"] for issue in found(tmp_path, "remapping")]

    @pytest.mark.parametrize("origin,target,what", REFUSED_TARGETS)
    def test_a_new_name_rcl_refuses_is_reported(self, tmp_path, origin, target, what):
        message, = self.retargeted(tmp_path, origin, f"'{target}'")
        shown = target.replace("\\\\", "\\")
        assert message == (f"remaps '{origin}' to '{shown}', but rcl does not accept '{shown}' as the new {what} in a "
                           "remap rule, so the node does not start.")

    @pytest.mark.parametrize("origin,target", [("scan", target) for target in (
        "'/good'", "'good'", "'~/x'", "'_a'", "'a_'", "'ros'", "'rostopic'", "'x/ros'", "'~/a/b'",
        "LaunchConfiguration('to')", "['/x/', LaunchConfiguration('to')]")] + [
            ("__ns", "'/robot'"), ("__ns", "'/'"), ("__ns", "'/a/b'"), ("__ns", "'/a/'"), ("__node", "'front'"),
            ("driver:__node", "'front'"), ("__ns", "LaunchConfiguration('ns')")])
    def test_a_new_name_rcl_accepts_or_a_computed_one_is_silent(self, tmp_path, origin, target):
        assert self.retargeted(tmp_path, origin, target) == []

    def test_a_refused_rule_is_one_finding_whatever_else_is_wrong_with_it(self, tmp_path):
        message, = self.retargeted(tmp_path / "misspelt", "statsu", "'my-b'")
        assert message.endswith("so the node does not start.")
        message, = self.retargeted(tmp_path / "both", "my-a", "'my-b'")
        assert "does not accept 'my-a' as the name" in message

    @pytest.mark.parametrize("origin,target", [("scan", "my-output"), ("my-scan", "/x"), ("__ns", "robot")])
    def test_a_topic_name_that_is_not_known_does_not_hide_a_refused_rule(self, tmp_path, origin, target):
        message, = self.retargeted(tmp_path, origin, f"'{target}'", "self.get_name()", ", ('other', '/y')")
        assert message.endswith("so the node does not start.")

    @pytest.mark.parametrize("call,own", INIT_CALLS)
    def test_a_program_that_does_not_read_the_command_line_starts_with_a_refused_rule(self, tmp_path, call, own):
        message, = self.started(tmp_path, call, "my-scan")
        assert message.endswith("in a remap rule; the remapping has no effect." if own else
                                "in a remap rule, so the node does not start.")

    def test_cli_args_of_the_node_do_not_make_a_refused_rule_accepted(self, tmp_path):
        message, = self.ruled(tmp_path, "my-scan", "scan", init=", cli_args=['--ros-args', '-r', '__ns:=/r1']")
        assert message.endswith("in a remap rule, so the node does not start.")

    # What is not known may stand for any number of tokens, each time it is written.

    @pytest.mark.no_cover
    @pytest.mark.parametrize("name,rule,reported", [
        ("{ns}/a/" * 7 + "scan", "/" + "a/" * 33 + "b/scan", True),
        ("{ns}/a/" * 7 + "scan", "/" + "a/" * 27 + "scan", False),
        ("a/" * 1100 + "scan", "/" + "a/" * 1150 + "scan", False), ("a/" * 1100 + "scan", "/b" * 1150 + "/scan", True),
    ], ids=["repeated", "repeated-and-reached", "long", "long-and-other"])
    def test_a_name_is_compared_without_trying_every_split(self, tmp_path, name, rule, reported):
        actions, used = "PushRosNamespace(LaunchConfiguration('ns'))", cpu_clock()
        assert len(self.ruled(tmp_path, rule, name, actions=actions, extra=self.PUSH)) == reported
        assert used() < 2.0

    @pytest.mark.parametrize("origin,use,keywords", [
        ("camera:scan", "scan", "name=LaunchConfiguration('name'),"),
        ("/driver/scan", "~/scan", "name=LaunchConfiguration('name'),"),
        ("/other/scan", "~/scan", "name='driver', arguments=['-r', '__node:=other'],"),
    ])
    def test_a_node_whose_name_is_not_known_may_be_the_one(self, tmp_path, origin, use, keywords):
        assert self.ruled(tmp_path, origin, use, keywords) == []

    def test_each_node_of_a_program_keeps_its_own_name(self, tmp_path):
        source = node_source(self.using("~/scan")).replace(
            "    rclpy.init()\n", "    rclpy.init()\n    rclpy.create_node('helper')\n")
        for index, (origin, name, reported) in enumerate((
                ("/helper/scan", "", 0), ("/driver/scan", "", 0), ("/hepler/scan", "", 1),
                ("/driver/scan", "name='driver',", 0), ("/helper/scan", "name='driver',", 1))):
            root = tmp_path / str(index)
            make_package(root, files={"demo/driver.py": source, "launch/demo.launch.py": launch(
                f"Node(package='demo', executable='driver', {name} remappings=[({origin!r}, '/x')])")})
            assert len(found(root, "remapping")) == reported

    @pytest.mark.parametrize("origin,use,kwargs", [
        ("/r1/scna", "scan", {"keywords": IN_R1}), ("/r1/other/scan", "~/scan", {"keywords": IN_R1}),
        ("/r1/scna", "scan", {"actions": "PushRosNamespace(LaunchConfiguration('ns'))", "extra": PUSH}),
        ("scna", "scan", {"keywords": "arguments=ARGUMENTS,"}),
        ("follow/_action/sendgoal", "follow", {"keywords": IN_R1}), ("driver:scna", "scan", {"keywords": IN_R1}),
        ("frnot/scan", "front/scan", {"actions": "PushRosNamespace(LaunchConfiguration('ns'))", "extra": PUSH}),
    ])
    def test_a_typo_in_a_full_name_stays_reported(self, tmp_path, origin, use, kwargs):
        message, = self.ruled(tmp_path, origin, use, **kwargs)
        assert f"it uses: {use}); the remapping has no effect." in message  # no reason: nothing resembles it

    @pytest.mark.parametrize("origin,use,keywords", [
        ("/scan", "scan", ""), ("/scan", "scan", "namespace='',"), ("/scan", "scan", "namespace='/',"),
        ("/scan", "/scan", IN_R1), ("/clock", "scan", IN_R1), ("scan", "scan", IN_R1),
    ])
    def test_a_rule_that_applies_stays_silent(self, tmp_path, origin, use, keywords):
        assert self.ruled(tmp_path, origin, use, keywords) == []

    def test_the_message_of_an_exception_does_not_name_the_node(self, tmp_path):
        source = node_source(self.using("~/scan")).replace("class Driver(Node):", TestParameterNames.ERROR).replace(
            "def __init__(self):\n        super().__init__('driver')",
            "def __init__(self, name='driver'):\n        super().__init__(name)")
        rules = "[('/driver/scan', '/x'), ('driver:~/scan', '/x'), ('driver/scan', '/x'), ('/driver/scna', '/x')]"
        make_package(tmp_path, files={"demo/driver.py": source, "launch/demo.launch.py": launch(
            f"Node(package='demo', executable='driver', remappings={rules})")})
        issue, = found(tmp_path, "remapping")
        assert "remaps '/driver/scna' to '/x'" in issue["message"]

    # A generated launch file: many nodes, each with many rules, and many namespaces that may be in front of them.

    @pytest.mark.no_cover
    @pytest.mark.parametrize("rule,count,reported", [("/r{i}/t{i}", 80, 0), ("/r{i}/x{i}", 50, 50 * 50)],
                             ids=["apply", "do-not"])
    def test_many_rules_and_namespaces_are_compared_in_time(self, tmp_path, rule, count, reported):
        many = range(count)
        rules = ", ".join(f"('{rule.format(i=i)}', '/x')" for i in many)
        nodes = [f"Node(package='demo', executable='driver', name='n{i}', remappings=[{rules}])" for i in many]
        make_package(tmp_path, files={
            "demo/driver.py": node_source("\n".join(f"self.create_publisher(String, '/r{i}/t{i}', 10)" for i in many)),
            "launch/demo.launch.py": launch(*(f"PushRosNamespace('r{i}')" for i in many), *nodes, extra=self.PUSH)})
        used = cpu_clock()
        assert len(found(tmp_path, "remapping")) == reported
        assert used() < 2.0

    @pytest.mark.parametrize("use", ["{node}", "{ns}", "~", "/cam/{node}", "scan/", "/r1/~"])
    def test_a_name_whose_last_part_is_filled_in_is_still_compared(self, tmp_path, use):
        origin = {"{node}": "/r1/driver", "{ns}": "/r1", "~": "/r1/driver", "/cam/{node}": "/cam/driver",
                  "scan/": "/r1/scan"}.get(use, "/r1/other")
        assert len(self.ruled(tmp_path, origin, use, self.IN_R1)) == (origin == "/r1/other")

    def test_rules_are_read_only_until_the_time_is_up(self, tmp_path, monkeypatch):
        make_package(tmp_path, files={"launch/demo.launch.py": remapped(("cmd", "/x"), ("cmd2", "/x"))})
        package, = checks.find_packages(tmp_path)
        node, = checks.launch_nodes(package)
        program = checks._node_program(package, package.root / "demo/driver.py")
        used = {("topic", "command")}
        assert len(checks._check_remappings(package, node, program, used)) == 2
        monkeypatch.setattr(checks, "_DEADLINE", time.monotonic())
        assert checks._check_remappings(package, node, program, used) == []

    def test_node_of_another_base_is_not_judged(self, tmp_path):
        source = NODE.replace("from rclpy.node import Node", "from vendor_base import VendorNode").replace(
            "class Driver(Node):", "class Driver(VendorNode):")
        assert self.remaps(tmp_path, "cmd", source) == []


LIFECYCLE_NODE = NODE.replace("from rclpy.node import Node", "from rclpy.lifecycle import LifecycleNode").replace(
    "class Driver(Node):", "class Driver(LifecycleNode):")


class TestLifecycle:
    def test_lifecycle_node_that_nothing_activates(self, tmp_path):
        make_package(tmp_path, files={"demo/driver.py": LIFECYCLE_NODE, "launch/demo.launch.py": LAUNCH})
        issue, = found(tmp_path, "lifecycle")
        assert issue["severity"] == "warning" and issue["file"] == "demo/launch/demo.launch.py"
        assert "'driver' is a lifecycle node" in issue["message"]

    def test_qualified_base_class_is_recognised(self, tmp_path):
        source = LIFECYCLE_NODE.replace("class Driver(LifecycleNode):", "class Driver(rclpy.lifecycle.LifecycleNode):")
        make_package(tmp_path, files={"demo/driver.py": source, "launch/demo.launch.py": LAUNCH})
        assert len(found(tmp_path, "lifecycle")) == 1

    @pytest.mark.parametrize("launch_text", [
        launch("LifecycleNode(package='demo', executable='driver', name='driver', namespace='')"),
        launch("Node(package='demo', executable='driver')",
               "Node(package='nav2_lifecycle_manager', executable='lifecycle_manager')"),
        launch("Node(package='demo', executable='driver')", "step(Transition.TRANSITION_CONFIGURE)",
               extra="from lifecycle_msgs.msg import Transition"),
        launch("Node(package='demo', executable='driver')", "EmitEvent(event=ChangeState(transition_id=1))"),
    ])
    def test_launch_file_that_manages_the_node_is_silent(self, tmp_path, launch_text):
        make_package(tmp_path, depends=("rclpy", "std_msgs", "lifecycle_msgs"),
                     files={"demo/driver.py": LIFECYCLE_NODE, "launch/demo.launch.py": launch_text})
        assert found(tmp_path, "lifecycle") == []

    def test_node_that_activates_itself_is_silent(self, tmp_path):
        source = LIFECYCLE_NODE + "\n\ndef start(node):\n    node.trigger_configure()\n    node.trigger_activate()\n"
        make_package(tmp_path, files={"demo/driver.py": source, "launch/demo.launch.py": LAUNCH})
        assert found(tmp_path, "lifecycle") == []

    def test_ordinary_node_is_silent(self, tmp_path):
        make_package(tmp_path, files={"launch/demo.launch.py": LAUNCH})
        assert found(tmp_path, "lifecycle") == []

    def test_lifecycle_node_in_an_imported_module_is_found(self, tmp_path):
        make_package(tmp_path, files={"demo/driver.py": "from demo.driver_node import main\n",
                                      "demo/driver_node.py": LIFECYCLE_NODE, "launch/demo.launch.py": LAUNCH})
        issue, = found(tmp_path, "lifecycle")
        assert "'driver' is a lifecycle node" in issue["message"]

    def test_imported_module_with_both_kinds_of_node_is_not_judged(self, tmp_path):
        other = LIFECYCLE_NODE.replace("class Driver(LifecycleNode):", "class Manager(LifecycleNode):").split(
            "def main")[0]
        source = NODE.replace("from std_msgs.msg import String", "from std_msgs.msg import String\n"
                              "from demo.manager import Manager")
        make_package(tmp_path, files={"demo/driver.py": source, "demo/manager.py": other,
                                      "launch/demo.launch.py": LAUNCH})
        assert found(tmp_path, "lifecycle") == []

    def test_lifecycle_node_of_an_entry_that_imports_by_name_is_still_found(self, tmp_path):
        source = LIFECYCLE_NODE.replace("import rclpy\n", "import importlib\nimport rclpy\n").replace(
            "rclpy.init()", "rclpy.init()\n    importlib.import_module('demo.extra')")
        make_package(tmp_path, files={"demo/driver.py": source, "launch/demo.launch.py": LAUNCH})
        assert len(found(tmp_path, "lifecycle")) == 1


QOS_PAIR = """\
import rclpy
from rclpy.node import Node
from rclpy.qos import QoSProfile, ReliabilityPolicy, DurabilityPolicy
from std_msgs.msg import String


class Talker(Node):
    def __init__(self):
        super().__init__('talker')
        self.pub = self.create_publisher(String, 'chatter', {publisher})


class Listener(Node):
    def __init__(self):
        super().__init__('listener')
        self.sub = self.create_subscription(String, 'chatter', self.on_message, {subscription})

    def on_message(self, msg):
        pass
"""
BEST_EFFORT = "QoSProfile(depth=10, reliability=ReliabilityPolicy.BEST_EFFORT)"
RELIABLE = "QoSProfile(depth=10, reliability=ReliabilityPolicy.RELIABLE)"
LATCHED = "QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL)"
VOLATILE = "QoSProfile(depth=1, durability=DurabilityPolicy.VOLATILE)"
VOLATILE_BEST_EFFORT = "QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT)"
LATCHED_BEST_EFFORT = ("QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL, "
                       "reliability=ReliabilityPolicy.BEST_EFFORT)")


ENDPOINT_HEADER = """\
from rclpy.qos import QoSProfile, ReliabilityPolicy, DurabilityPolicy, QoSPolicyKind
from rclpy.qos_overriding_options import QoSOverridingOptions
from std_msgs.msg import String


def setup(node, options):
"""
CPP_LISTENER = """\
void setup(rclcpp::Node & node, rclcpp::SubscriptionOptions options) {{
  auto sub = node.create_subscription<std_msgs::msg::String>(
      "/chatter", rclcpp::QoS(1).durability_volatile(), callback, {options});
}}
"""


def endpoint_module(publisher=None, subscription=None, options=None):
    """A module whose line 7 creates one endpoint on '/chatter'."""
    if publisher is not None:
        call = f"node.create_publisher(String, '/chatter', {publisher}"
    else:
        call = f"node.create_subscription(String, '/chatter', print, {subscription}"
    extra = "" if options is None else f", qos_overriding_options={options}"
    return ENDPOINT_HEADER + f"    {call}{extra})\n"


class TestQos:
    def workspace(self, tmp_path, publisher, subscription, path="demo/pair.py"):
        make_package(tmp_path, files={path: QOS_PAIR.format(publisher=publisher, subscription=subscription)})
        return found(tmp_path)

    def test_best_effort_publisher_with_a_reliable_subscription(self, tmp_path):
        issue, = self.workspace(tmp_path, BEST_EFFORT, RELIABLE)
        assert (issue["check"], issue["severity"]) == ("qos-incompatible", "warning")
        assert (issue["file"], issue["line"]) == ("demo/demo/pair.py", 16)
        assert "topic 'chatter'" in issue["message"] and "no data arrives" in issue["message"]
        assert issue["message"].endswith("Connext); rmw_zenoh_cpp connects them.")

    def test_matching_reliability_is_silent(self, tmp_path):
        assert self.workspace(tmp_path, RELIABLE, RELIABLE) == []
        assert self.workspace(tmp_path / "second", RELIABLE, BEST_EFFORT) == []

    @pytest.mark.parametrize("member", ["best_effort", "BESTEFFORT", "BestEffort"])
    def test_a_policy_that_rclpy_does_not_have_is_no_qos_mismatch(self, tmp_path, member):
        # The program stops with an AttributeError; that is no pair that does not connect.
        assert self.workspace(tmp_path, BEST_EFFORT.replace("BEST_EFFORT", member), RELIABLE) == []

    def test_a_preset_that_was_changed_is_no_qos_mismatch(self, tmp_path):
        source = QOS_PAIR.format(publisher="QoSPresetProfiles.SENSOR_DATA.value", subscription=RELIABLE).replace(
            "import QoSProfile,", "import QoSPresetProfiles, QoSProfile,")
        change = "QoSPresetProfiles.get_from_short_key('sensor_data').reliability = ReliabilityPolicy.RELIABLE"
        after = "        super().__init__('talker')\n"
        make_package(tmp_path / "given", files={"demo/pair.py": source})
        make_package(tmp_path / "changed", files={"demo/pair.py": source.replace(after, f"{after}        {change}\n")})
        assert [issue["check"] for issue in found(tmp_path / "given")] == ["qos-incompatible"]
        assert found(tmp_path / "changed") == []

    @pytest.mark.parametrize("first,second,subscription,check", [
        (RELIABLE, BEST_EFFORT, RELIABLE, "qos-incompatible"), (VOLATILE, LATCHED, VOLATILE, "qos-late-joiner")])
    def test_a_profile_given_twice_is_no_qos_finding(self, tmp_path, first, second, subscription, check):
        # The call raises a TypeError, so neither profile is the one of the publisher.
        assert [issue["check"] for issue in self.workspace(tmp_path, second, subscription)] == [check]
        assert self.workspace(tmp_path / "twice", f"{first}, qos_profile={second}", subscription) == []

    def test_volatile_subscription_to_a_latched_publisher(self, tmp_path):
        issue, = self.workspace(tmp_path, LATCHED, VOLATILE)
        assert (issue["check"], issue["severity"]) == ("qos-late-joiner", "info")
        assert (issue["file"], issue["line"]) == ("demo/demo/pair.py", 16)
        assert "TRANSIENT_LOCAL" in issue["message"] and "never receives that sample" in issue["message"]

    def test_best_effort_latched_subscription_to_a_latched_publisher(self, tmp_path):
        issue, = self.workspace(tmp_path, LATCHED, LATCHED_BEST_EFFORT)
        assert (issue["check"], issue["severity"]) == ("qos-late-joiner", "info")
        assert "asks for it but is BEST_EFFORT" in issue["message"]
        assert "only to a RELIABLE subscription" in issue["message"]
        assert "never receives that sample" in issue["message"]

    @pytest.mark.parametrize("subscription", [VOLATILE_BEST_EFFORT, LATCHED_BEST_EFFORT])
    def test_the_late_joiner_note_names_a_best_effort_publisher(self, tmp_path, subscription):
        # Following "ask for it" alone would end in a pair that does not connect at all.
        weak = "The publisher is BEST_EFFORT: over Fast DDS and Cyclone DDS it has to offer RELIABLE as well"
        issue, = self.workspace(tmp_path, LATCHED_BEST_EFFORT, subscription)
        assert issue["check"] == "qos-late-joiner" and weak in issue["message"]
        issue, = self.workspace(tmp_path / "reliable", LATCHED, subscription)
        assert issue["check"] == "qos-late-joiner" and "The publisher is BEST_EFFORT" not in issue["message"]

    def test_the_late_joiner_note_is_silent_on_a_reliability_that_may_be_overridden(self, tmp_path):
        publisher = (f"{LATCHED_BEST_EFFORT}, qos_overriding_options=QoSOverridingOptions([QoSPolicyKind.RELIABILITY])")
        source = QOS_PAIR.format(publisher=publisher, subscription=VOLATILE_BEST_EFFORT)
        source = "from rclpy.qos_overriding_options import QoSOverridingOptions, QoSPolicyKind\n" + source
        make_package(tmp_path, files={"demo/pair.py": source})
        issue, = found(tmp_path)
        assert issue["check"] == "qos-late-joiner" and "The publisher is BEST_EFFORT" not in issue["message"]

    def test_best_effort_latched_subscription_without_a_latched_publisher_is_silent(self, tmp_path):
        assert [issue["check"] for issue in self.workspace(tmp_path, RELIABLE, BEST_EFFORT)] == []
        # a VOLATILE publisher cannot serve it at all: that is the incompatibility, said once
        found_here = self.workspace(tmp_path / "second", VOLATILE, LATCHED_BEST_EFFORT)
        assert [issue["check"] for issue in found_here] == ["qos-incompatible"]

    def test_latched_subscription_to_a_latched_publisher_is_silent(self, tmp_path):
        assert self.workspace(tmp_path, LATCHED, LATCHED) == []

    @pytest.mark.parametrize("publisher,subscription,checks", [
        (BEST_EFFORT, RELIABLE, ["qos-incompatible"]), (LATCHED, VOLATILE, ["qos-late-joiner"]),
        (RELIABLE, RELIABLE, [])])
    def test_a_lifecycle_publisher_is_a_publisher(self, tmp_path, publisher, subscription, checks):
        source = QOS_PAIR.format(publisher=publisher, subscription=subscription)
        assert source.count("create_publisher(") == 1
        source = source.replace("create_publisher(", "create_lifecycle_publisher(")
        make_package(tmp_path, files={"demo/pair.py": source})
        assert [issue["check"] for issue in found(tmp_path)] == checks

    def test_volatile_publisher_is_silent(self, tmp_path):
        assert self.workspace(tmp_path, VOLATILE, VOLATILE) == []

    @pytest.mark.parametrize("subscription", ["profile", "make_profile()"])
    def test_profile_that_cannot_be_resolved_is_silent(self, tmp_path, subscription):
        assert self.workspace(tmp_path, BEST_EFFORT, subscription) == []
        assert self.workspace(tmp_path / "second", LATCHED, subscription) == []

    NAMED = """\
import rclpy
from rclpy.qos import QoSProfile, ReliabilityPolicy
from std_msgs.msg import String
policy = ReliabilityPolicy.{module}
PROFILE = QoSProfile(depth=10, reliability=policy)


def switch():
    {switch}


def talk(node{more}):
    policy = ReliabilityPolicy.{local}
    node.create_publisher(String, '/chatter', {used})


def listen(node):
    node.create_subscription(String, '/chatter', print, {reliable})
"""

    @pytest.mark.parametrize("change,expected", [
        # The local policy says nothing about the profile of the module.
        ({}, []),
        ({"module": "BEST_EFFORT", "local": "RELIABLE"}, ["qos-incompatible"]),
        # Another function may have replaced the best-effort profile.
        ({"module": "BEST_EFFORT",
          "switch": "global PROFILE; PROFILE = QoSProfile(depth=1, reliability=ReliabilityPolicy.RELIABLE)"}, []),
        ({"module": "BEST_EFFORT", "switch": "global PROFILE; print(PROFILE.depth)"}, ["qos-incompatible"]),
        # A parameter called rclpy is not the package.
        ({"more": ", rclpy", "used": "rclpy.qos.qos_profile_sensor_data"}, []),
        ({"used": "rclpy.qos.qos_profile_sensor_data"}, ["qos-incompatible"]),
    ], ids=["local policy", "module policy", "rebound", "only read", "parameter", "package"])
    def test_a_profile_is_judged_by_the_names_where_it_was_made(self, tmp_path, change, expected):
        values = {"module": "RELIABLE", "local": "BEST_EFFORT", "switch": "pass", "more": "", "used": "PROFILE",
                  "reliable": RELIABLE, **change}
        make_package(tmp_path, files={"demo/pair.py": self.NAMED.format(**values)})
        assert [issue["check"] for issue in found(tmp_path)] == expected

    CPP_PAIR = """\
void talk(rclcpp::Node * node) {{
  node->create_publisher<std_msgs::msg::String>("/chatter", {publisher});
}}
void listen(rclcpp::Node * node) {{
  node->create_subscription<std_msgs::msg::String>({topic}, 10, [](auto) {{ {callback} }}{options});
}}
"""

    @pytest.mark.parametrize("change,line", [
        ({}, 5),
        ({"callback": 'puts(")"); puts(u8R"(")"); puts("{");'}, 5),
        ({"topic": '"\\057chat" "ter"'}, 5),
        ({"topic": '"/chat\\\nter"'}, 5),
        ({"publisher": "rclcpp::QoS(1).reliability(RMW_QOS_POLICY_RELIABILITY_BEST_EFFORT)"}, 5),
        ({"publisher": "::rclcpp::QoS{1}.best_effort()", "options": ", rclcpp::SubscriptionOptions{}"}, 5),
        ({"options": ", options"}, None),
        # A condition, a variable, code that is not compiled and a call without an end say nothing certain.
        ({"publisher": "rclcpp::QoS(1).reliability(!fast ? rclcpp::ReliabilityPolicy::Reliable"
                       " : rclcpp::ReliabilityPolicy::BestEffort)"}, None),
        ({"publisher": "rclcpp::QoS(1).reliability(best_effort)"}, None),
        ({"publisher": "rclcpp::QoS(1)\n#if 0\n    .best_effort()\n#endif\n"}, None),
        ({"topic": '"/chatter\\0"'}, None),
        ({"callback": "\n#ifdef A\nif (a) {\n#else\nif (b) {\n#endif\n}"}, None),
    ], ids=["plain", "brackets in strings", "escapes", "joined lines", "constant", "braces", "options", "condition",
            "variable", "not compiled", "NUL", "no end"])
    def test_cpp_endpoints_are_read_as_the_compiler_reads_them(self, tmp_path, change, line):
        values = {"publisher": "rclcpp::QoS(1).best_effort()", "topic": '"/chatter"', "callback": "", "options": "",
                  **change}
        make_package(tmp_path, files={"src/pair.cpp": self.CPP_PAIR.format(**values)})
        issues = [(issue["file"], issue["line"]) for issue in found(tmp_path) if issue["check"].startswith("qos-")]
        assert issues == ([] if line is None else [("demo/src/pair.cpp", line)])

    @pytest.mark.parametrize("path", ["test/test_pair.py", "demo/test_pair.py"])
    def test_endpoints_in_test_code_are_not_paired(self, tmp_path, path):
        assert self.workspace(tmp_path, BEST_EFFORT, RELIABLE, path) == []
        assert self.workspace(tmp_path / "second", LATCHED, VOLATILE, path) == []

    @pytest.mark.parametrize("above", ["test/src", "tests/src", "test"])
    def test_a_directory_above_the_package_does_not_make_it_a_test(self, tmp_path, above):
        incompatible = QOS_PAIR.format(publisher=BEST_EFFORT, subscription=RELIABLE)
        make_package(tmp_path / above, files={"demo/pair.py": incompatible})
        issue, = found(tmp_path, "qos-incompatible")
        direct, = found(tmp_path / above, "qos-incompatible")
        assert issue["file"] == f"{above}/{direct['file']}" and direct["file"] == "demo/demo/pair.py"

    def test_a_package_called_test_is_not_a_test(self, tmp_path):
        make_package(tmp_path, name="test", files={
            "test/pair.py": "", "nodes/pair.py": QOS_PAIR.format(publisher=BEST_EFFORT, subscription=RELIABLE)})
        issue, = found(tmp_path, "qos-incompatible")
        assert issue["file"] == "test/nodes/pair.py"

    def test_a_late_joiner_below_a_directory_called_tests_is_reported(self, tmp_path):
        make_package(tmp_path / "tests/src", files={"demo/talker.py": endpoint_module(publisher=LATCHED),
                                                    "demo/listener.py": endpoint_module(subscription=VOLATILE)})
        issue, = found(tmp_path, "qos-late-joiner")
        assert "the publisher at tests/src/demo/demo/talker.py:7 keeps its last sample" in issue["message"]

    @pytest.mark.parametrize("above", ["src", "test/src"])
    @pytest.mark.parametrize("path", ["test/talker.py", "tests/talker.py", "demo/test/talker.py", "demo/a_test.py"])
    def test_the_packages_own_tests_stay_out(self, tmp_path, above, path):
        for name, profile in (("incompatible", BEST_EFFORT), ("late", LATCHED)):
            make_package(tmp_path / name / above, files={
                path: endpoint_module(publisher=profile),
                "demo/listener.py": endpoint_module(subscription=RELIABLE if name == "incompatible" else VOLATILE)})
            assert [issue for issue in found(tmp_path / name) if issue["check"].startswith("qos")] == []

    def test_findings_are_ordered_by_severity_then_place(self, tmp_path):
        make_package(tmp_path, installed=(), files={
            "launch/demo.launch.py": LAUNCH.replace("executable='driver'", "executable='other'"),
            "demo/pair.py": QOS_PAIR.format(publisher=LATCHED, subscription=VOLATILE)})
        assert [issue["severity"] for issue in found(tmp_path)] == ["error", "warning", "info"]

    # Late joiners are judged per endpoint: production endpoints only, a pair
    # that connects, and policies no runtime override may replace.

    def late(self, tmp_path, files):
        make_package(tmp_path, files=files)
        return [(issue["check"], issue["file"], issue["line"], issue["message"])
                for issue in found(tmp_path) if issue["check"].startswith("qos")]

    @pytest.mark.parametrize("path", ["test/test_talker.py", "demo/test_talker.py", "demo/talker_test.py",
                                      "tests/talker.py", "demo/test/talker.py"])
    def test_late_joiner_ignores_a_latched_publisher_in_a_test_file(self, tmp_path, path):
        assert self.late(tmp_path, {path: endpoint_module(publisher=LATCHED),
                                    "demo/listener.py": endpoint_module(subscription=VOLATILE)}) == []

    def test_w05_and_q01_share_the_test_predicate(self, tmp_path, monkeypatch):
        # bringup/testing_launch.py binds generate_launch_description and holds a latched
        # publisher. One predicate, workspace_checks._is_test, keeps it out of the launch
        # set (W05) and out of the late-joiner citation (Q01); without it both take it in.
        entry = "\n\ndef generate_launch_description():\n    return None\n"
        files = {"bringup/testing_launch.py": endpoint_module(publisher=LATCHED) + entry,
                 "demo/listener.py": endpoint_module(subscription=VOLATILE)}
        make_package(tmp_path, files=files)

        def judged():
            issues, _skipped, packages = checks.check_workspace(tmp_path)
            package, = packages
            launches = {path.name for path in checks.launch_files(package)}
            late = [issue for issue in issues if issue["check"] == "qos-late-joiner"]
            return launches, late

        launches, late = judged()
        assert "testing_launch.py" not in launches and late == []
        assert checks._is_test(Path("bringup/testing_launch.py"))
        monkeypatch.setattr(checks, "_is_test", lambda path: False)
        launches, late = judged()
        assert "testing_launch.py" in launches
        issue, = late
        assert "demo/bringup/testing_launch.py:7" in issue["message"]

    def test_late_joiner_cites_a_latched_publisher_in_production_code(self, tmp_path):
        (check, file, line, message), = self.late(tmp_path, {
            "demo/talker.py": endpoint_module(publisher=LATCHED),
            "demo/listener.py": endpoint_module(subscription=VOLATILE)})
        assert (check, file, line) == ("qos-late-joiner", "demo/demo/listener.py", 7)
        assert "the publisher at demo/demo/talker.py:7 keeps its last sample" in message
        assert "never receives that sample, even once they connect" in message
        assert "namespaces and remapping" not in message  # the topic name is absolute

    def test_late_joiner_cites_the_production_publisher_not_a_test_one(self, tmp_path):
        (_check, _file, _line, message), = self.late(tmp_path, {
            "demo/a_test.py": endpoint_module(publisher=LATCHED),
            "demo/zz_pub.py": endpoint_module(publisher=LATCHED),
            "demo/listener.py": endpoint_module(subscription=VOLATILE)})
        assert "the publisher at demo/demo/zz_pub.py:7 keeps its last sample" in message

    @pytest.mark.parametrize("options", ["QoSOverridingOptions(policy_kinds=[QoSPolicyKind.DURABILITY])",
                                         "options"])
    def test_late_joiner_abstains_when_the_subscription_accepts_durability_override(self, tmp_path, options):
        files = {"demo/talker.py": endpoint_module(publisher=LATCHED),
                 "demo/listener.py": endpoint_module(subscription=VOLATILE, options=options)}
        assert self.late(tmp_path, files) == []
        sub, = [e for e in qos_audit.scan(tmp_path).endpoints if (e.kind, e.topic) == ("subscription", "/chatter")]
        assert sub.override_reason == "runtime QoS override enabled on subscription demo/demo/listener.py:7"

    def test_late_joiner_abstains_when_the_publisher_accepts_qos_overrides(self, tmp_path):
        files = {"demo/talker.py": endpoint_module(publisher=LATCHED, options="options"),
                 "demo/listener.py": endpoint_module(subscription=VOLATILE)}
        assert self.late(tmp_path, files) == []
        pub, = [e for e in qos_audit.scan(tmp_path).endpoints if (e.kind, e.topic) == ("publisher", "/chatter")]
        assert pub.override_reason == "runtime QoS override enabled on publisher demo/demo/talker.py:7"

    def test_late_joiner_abstains_when_overrides_may_change_a_best_effort_subscription(self, tmp_path):
        files = {"demo/talker.py": endpoint_module(publisher=LATCHED),
                 "demo/listener.py": endpoint_module(subscription=LATCHED_BEST_EFFORT,
                                                     options="QoSOverridingOptions.with_default_policies()")}
        assert self.late(tmp_path, files) == []

    def test_late_joiner_abstains_for_a_cpp_subscription_with_untracked_options(self, tmp_path):
        files = {"demo/talker.py": endpoint_module(publisher=LATCHED),
                 "src/listener.cpp": CPP_LISTENER.format(options="options")}
        assert self.late(tmp_path, files) == []
        sub, = [e for e in qos_audit.scan(tmp_path).endpoints if (e.kind, e.topic) == ("subscription", "/chatter")]
        assert sub.override_reason.endswith("options not tracked; may carry qos_overriding_options")

    @pytest.mark.parametrize("options", ["rclcpp::SubscriptionOptions()", "{}"])
    def test_late_joiner_is_kept_for_a_cpp_subscription_with_default_options(self, tmp_path, options):
        files = {"demo/talker.py": endpoint_module(publisher=LATCHED),
                 "src/listener.cpp": CPP_LISTENER.format(options=options)}
        assert [item[:3] for item in self.late(tmp_path, files)] == [("qos-late-joiner", "demo/src/listener.cpp", 2)]

    @pytest.mark.parametrize("options", ["None", "QoSOverridingOptions.with_default_policies()",
                                         "QoSOverridingOptions(policy_kinds=[QoSPolicyKind.HISTORY])",
                                         "QoSOverridingOptions([QoSPolicyKind.DEPTH, QoSPolicyKind.RELIABILITY])"])
    def test_late_joiner_is_kept_when_overrides_leave_durability_alone(self, tmp_path, options):
        files = {"demo/talker.py": endpoint_module(publisher=LATCHED, options=options),
                 "demo/listener.py": endpoint_module(subscription=VOLATILE, options=options)}
        assert [item[0] for item in self.late(tmp_path, files)] == ["qos-late-joiner"]

    def test_late_joiner_is_not_added_to_an_incompatible_pair(self, tmp_path):
        latched_best_effort = LATCHED.replace(")", ", reliability=ReliabilityPolicy.BEST_EFFORT)")
        reliable_volatile = VOLATILE.replace(")", ", reliability=ReliabilityPolicy.RELIABLE)")
        files = {"demo/talker.py": endpoint_module(publisher=latched_best_effort),
                 "demo/listener.py": endpoint_module(subscription=reliable_volatile)}
        assert [item[0] for item in self.late(tmp_path, files)] == ["qos-incompatible"]

    def test_late_joiner_cites_a_publisher_it_connects_to(self, tmp_path):
        latched_best_effort = LATCHED.replace(")", ", reliability=ReliabilityPolicy.BEST_EFFORT)")
        reliable_volatile = VOLATILE.replace(")", ", reliability=ReliabilityPolicy.RELIABLE)")
        found_here = self.late(tmp_path, {"demo/a_talker.py": endpoint_module(publisher=latched_best_effort),
                                          "demo/b_talker.py": endpoint_module(publisher=LATCHED),
                                          "demo/listener.py": endpoint_module(subscription=reliable_volatile)})
        assert [item[0] for item in found_here] == ["qos-incompatible", "qos-late-joiner"]
        assert "the publisher at demo/demo/b_talker.py:7" in found_here[1][3]

    def test_late_joiner_on_a_relative_name_states_the_namespace_assumption(self, tmp_path):
        issue, = self.workspace(tmp_path, LATCHED, VOLATILE)
        assert issue["check"] == "qos-late-joiner"
        assert ("If both are the same topic at runtime (namespaces and remapping are not resolved) and this "
                "subscription can start after the publish, it never receives that sample") in issue["message"]

    @pytest.mark.parametrize("path", ["demo/testing_pub.py", "demo/pub_test.py", "test/pub.py", "tests/pub.py"])
    def test_late_joiner_test_rule_is_the_broad_workspace_rule(self, tmp_path, path):
        assert checks._is_test(Path(path))
        assert self.late(tmp_path, {path: endpoint_module(publisher=LATCHED),
                                    "demo/listener.py": endpoint_module(subscription=VOLATILE)}) == []

    def test_one_line_with_a_latched_and_a_plain_publisher_gives_one_finding(self, tmp_path):
        both = ENDPOINT_HEADER + (f"    node.create_publisher(String, '/chatter', {LATCHED}); "
                                  "node.create_publisher(String, '/chatter', 10)\n")
        assert [item[0] for item in self.late(tmp_path, {
            "demo/talker.py": both, "demo/listener.py": endpoint_module(subscription=VOLATILE)})] == ["qos-late-joiner"]

    def test_two_subscriptions_on_one_line_give_two_findings(self, tmp_path):
        both = ENDPOINT_HEADER + (f"    node.create_subscription(String, '/chatter', print, {VOLATILE}); "
                                  f"node.create_subscription(String, '/chatter', print, {VOLATILE})\n")
        assert [item[:3] for item in self.late(tmp_path, {
            "demo/talker.py": endpoint_module(publisher=LATCHED), "demo/listener.py": both})] == [
            ("qos-late-joiner", "demo/demo/listener.py", 7)] * 2

    def test_the_shown_path_is_worked_out_once_for_each_file(self, tmp_path, monkeypatch):
        many = ENDPOINT_HEADER + "".join(f"    node.create_subscription(String, '/chatter', print, {VOLATILE})\n"
                                         for _ in range(30))
        talker = endpoint_module(publisher=LATCHED)
        make_package(tmp_path, files={"demo/talker.py": talker,
                                      "demo/best effort.py": talker.replace("/chatter", "/b"),
                                      "demo/a.py": many, "demo/b.py": many.replace("/chatter", "/b")})
        packages, worked_out, real = checks.find_packages(tmp_path), [], checks._relative
        monkeypatch.setattr(checks, "_relative", lambda file, *args: worked_out.append(file) or real(file, *args))
        for _ in range(2):  # and again in the next check: nothing is kept between two of them
            worked_out.clear()
            issues, _skipped = checks.check_qos(tmp_path, packages)
            assert sorted(worked_out) == ["demo/demo/best effort.py", "demo/demo/talker.py"]
        assert len(issues) == 60
        assert "the publisher at demo/demo/best effort.py:7 keeps" in issues[-1]["message"]

    def test_late_joiner_comparison_stops_at_the_time_limit(self, tmp_path, monkeypatch):
        many = ENDPOINT_HEADER + "".join(f"    node.create_subscription(String, '/chatter', print, {VOLATILE})\n"
                                         for _ in range(64))
        make_package(tmp_path, files={"demo/talker.py": endpoint_module(publisher=LATCHED), "demo/many.py": many})
        packages = checks.find_packages(tmp_path)
        assert len(checks.check_qos(tmp_path, packages)[0]) == 64
        monkeypatch.setattr(checks, "_expired", lambda deadline: deadline is not None)
        assert checks.check_qos(tmp_path, packages, deadline=time.monotonic() + 60) == (
            [], ["time limit reached: QoS declarations were only partly compared, and none is reported"])


def test_rclpy_sites_unaffected_by_launch_resolver(tmp_path):
    """A launch_ros Node in the launch file and an rclpy Node in the code are told apart by where
    each is used: the rclpy checks (parameter-name, missing-qos, callback-signature) keep their results."""
    source = NODE.replace("from std_msgs.msg import String",
                          "from std_msgs.msg import String\nfrom rclpy.timer import TimerInfo").replace(
        "self.pub = self.create_publisher(String, 'status', 10)",
        "self.pub = self.create_publisher(String, 'status')\n"
        "        self.timer = self.create_timer(1.0, self.tick)\n        self.other = self.create_timer(1.0, self.tock)"
    ).replace("    def on_command(self, msg):",
              "    def tick(self, info: TimerInfo):\n        pass\n\n    def tock(self, one, two):\n        pass\n\n"
              "    def on_command(self, msg):")
    make_package(tmp_path, files={"launch/demo.launch.py": with_parameters(), "demo/driver.py": source,
                                  "config/params.yaml": "driver:\n  ros__parameters:\n    rate: 1.0\n    rtae: 2\n"})
    checks_found = sorted((issue["check"], issue["line"]) for issue in found(tmp_path)
                          if issue["check"] in ("parameter-name", "missing-qos", "callback-signature"))
    assert checks_found == [("callback-signature", 19), ("missing-qos", 11), ("parameter-name", 4)]


class TestLimits:
    def test_packages_past_the_limit_are_reported_as_not_checked(self, tmp_path, monkeypatch):
        for name in ("alpha", "beta", "gamma"):
            make_package(tmp_path, name=name)
        monkeypatch.setattr(checks, "MAX_PACKAGES", 2)
        _issues, skipped, packages = checks.check_workspace(tmp_path)
        assert [package.name for package in packages] == ["alpha", "beta"]
        assert skipped == ["more than 2 packages: only the first 2 were checked"]

    def test_exactly_the_limit_is_not_reported(self, tmp_path, monkeypatch):
        for name in ("alpha", "beta"):
            make_package(tmp_path, name=name)
        monkeypatch.setattr(checks, "MAX_PACKAGES", 2)
        assert checks.check_workspace(tmp_path)[1] == []

    def test_files_past_the_limit_are_reported_as_not_read(self, tmp_path, monkeypatch):
        make_package(tmp_path, files={"launch/demo.launch.py": LAUNCH, "config/a.yaml": "", "config/b.yaml": ""})
        monkeypatch.setattr(checks, "MAX_FILES_PER_PACKAGE", 2)
        _issues, skipped, _packages = checks.check_workspace(tmp_path)
        assert skipped == ["demo: more than 2 files; file discovery stopped at 2, and the rest were not read"]

    def test_file_over_the_size_limit_is_not_read(self, tmp_path, monkeypatch):
        make_package(tmp_path, installed=(), files={"launch/demo.launch.py": LAUNCH})
        monkeypatch.setattr(checks, "MAX_FILE_BYTES", 64)
        issues, skipped, packages = checks.check_workspace(tmp_path)  # even package.xml is too large
        assert (issues, packages) == ([], [])
        assert skipped == ["1 file could not be read or parsed, so what it declares was not checked: "
                           "demo/package.xml (larger than 64 bytes)"]

    def test_file_that_is_not_utf8_is_not_read(self, tmp_path):
        package = make_package(tmp_path, installed=("launch",), files={"launch/demo.launch.py": LAUNCH})
        (package / "launch" / "demo.launch.py").write_bytes(b"\xff\xfe broken")
        assert found(tmp_path) == []

    def test_expired_deadline_stops_before_any_package(self, tmp_path):
        make_package(tmp_path, installed=(), files={"launch/demo.launch.py": LAUNCH})
        issues, skipped, packages = checks.check_workspace(tmp_path, deadline=time.monotonic() - 1)
        assert issues == [] and packages == []
        assert skipped == ["time limit reached while looking for packages: the directory tree was "
                           "only partly searched"]

    def test_deadline_reached_between_packages_is_reported(self, tmp_path, monkeypatch):
        for name in ("alpha", "beta"):
            make_package(tmp_path, name=name, installed=(), files={"launch/x.launch.py": LAUNCH})
        late = []
        original = checks.check_dependencies

        def dependencies(package):
            late.append(package.name == "beta")  # the time runs out while beta is checked
            return original(package)

        monkeypatch.setattr(checks, "check_dependencies", dependencies)
        monkeypatch.setattr(checks, "_expired", lambda deadline: deadline is not None and any(late))
        issues, skipped, packages = checks.check_workspace(tmp_path, deadline=time.monotonic() + 60)
        assert len(packages) == 2
        assert {issue["file"].split("/")[0] for issue in issues} == {"alpha", "beta"}
        assert skipped == ["time limit reached: 1 of 2 packages were checked",
                           "time limit reached: QoS declarations were not compared"]

    def test_deadline_reached_while_a_program_is_read_leaves_it(self, tmp_path, monkeypatch):
        # Binding the names of a large module takes longer than parsing it, and a program holds up to 64.
        package = make_package(tmp_path, files={
            "demo/driver.py": "".join(f"import demo.step_{index}\n" for index in range(20)) + NODE,
            **{f"demo/step_{index}.py": "RATE = 1\n" for index in range(20)}})
        read, bound = [], []
        source_tree, module_binding = checks._source_tree, checks._module_binding

        def reading(path):
            found_in_file = source_tree(path)
            read.append(path)
            return found_in_file

        monkeypatch.setattr(checks, "_source_tree", reading)
        monkeypatch.setattr(checks, "_module_binding", lambda *given: bound.append(given) or module_binding(*given))
        monkeypatch.setattr(checks, "_expired", lambda deadline: len(read) == 21)  # late once the last one is read
        own, = checks.find_packages(tmp_path)
        assert checks._read_node_program(own, package / "demo/driver.py") is None
        assert len(read) == 21 and bound == []

    def test_deadline_reached_while_the_node_is_followed_leaves_it(self, tmp_path, monkeypatch):
        package = make_package(tmp_path, files={"demo/driver.py": NODE})
        followed = []
        monkeypatch.setattr(checks, "_node_escapes", lambda *given, escapes=checks._node_escapes: (
            monkeypatch.setattr(checks, "_expired", lambda deadline: True) or escapes(*given)))
        monkeypatch.setattr(checks, "_arguments", lambda call: followed.append(call) or [])
        own, = checks.find_packages(tmp_path)
        assert checks._read_node_program(own, package / "demo/driver.py").escapes is True and followed == []

    def test_deadline_in_the_future_changes_nothing(self, tmp_path):
        make_package(tmp_path, installed=(), files={"launch/demo.launch.py": LAUNCH})
        assert checks.check_workspace(tmp_path, deadline=time.monotonic() + 60)[:2] == (
            checks.check_workspace(tmp_path)[:2])


class TestCommandLine:
    def test_text_report_and_exit_status(self, tmp_path, capsys):
        make_package(tmp_path, installed=(), files={
            "launch/demo.launch.py": LAUNCH.replace("executable='driver'", "executable='other'")})
        assert checks.main([str(tmp_path)]) == 1
        out = capsys.readouterr().out
        assert "Checked 1 package(s)" in out
        assert "[ERROR  ] demo/launch/demo.launch.py:7:" in out
        assert "[WARNING] demo/setup.py:1:" in out

    def test_warnings_alone_exit_zero(self, tmp_path, capsys):
        make_package(tmp_path, installed=(), files={"launch/demo.launch.py": LAUNCH})
        assert checks.main([str(tmp_path)]) == 0
        assert "[WARNING]" in capsys.readouterr().out

    def test_a_typo_beside_a_setup_cfg_declaration_exits_one(self, tmp_path, capsys):
        package = make_package(tmp_path, setup=False, files={
            "launch/demo.launch.py": LAUNCH.replace("executable='driver'", "executable='drvier'"),
            "setup.cfg": "[options.entry_points]\nconsole_scripts =\n    driver = demo.driver:main\n"})
        (package / "setup.py").write_text("from setuptools import setup\nsetup(name='demo')\n")
        assert checks.main([str(tmp_path)]) == 1
        assert "executable 'drvier' is not a console script of demo" in capsys.readouterr().out

    def test_no_findings_is_not_called_a_pass(self, tmp_path, capsys):
        make_package(tmp_path)
        assert checks.main([str(tmp_path)]) == 0
        assert "This is not a pass" in capsys.readouterr().out

    def test_skipped_checks_are_printed(self, tmp_path, capsys, monkeypatch):
        for name in ("alpha", "beta"):
            make_package(tmp_path, name=name)
        monkeypatch.setattr(checks, "MAX_PACKAGES", 1)
        checks.main([str(tmp_path)])
        assert "[SKIPPED] more than 1 packages" in capsys.readouterr().out

    def test_json_report(self, tmp_path, capsys):
        make_package(tmp_path, installed=(), files={"launch/demo.launch.py": LAUNCH})
        assert checks.main([str(tmp_path), "--json"]) == 0
        report = json.loads(capsys.readouterr().out)
        assert report["tool"] == "workspace_checks" and report["version"] == checks.__version__
        assert report["packages"] == ["demo"] and report["checks_skipped"] == []
        assert set(report["issues"][0]) == {"file", "line", "severity", "check", "message", "external"}
        assert report["issues"][0]["external"] is False

    def test_path_that_is_not_a_directory(self, tmp_path, capsys):
        target = tmp_path / "file.txt"
        target.write_text("x")
        assert checks.main([str(target)]) == 2
        assert "not a directory" in capsys.readouterr().err

    def test_version_flag(self, capsys):
        with pytest.raises(SystemExit) as exit_info:
            checks.main(["--version"])
        assert exit_info.value.code == 0
        assert capsys.readouterr().out.strip() == checks.__version__


class TestMissingSelf:
    SOURCE = (
        "import rclpy\nfrom rclpy.node import Node\n\n\nclass Buffer(Node):\n"
        "    def __init__(self):\n        super().__init__('buffer')\n        self.items = []\n\n"
        "    {signature}\n        {body}\n\n\ndef main():\n    rclpy.init()\n")

    def findings(self, tmp_path, signature, body="self.items.clear()"):
        make_package(tmp_path, files={"demo/driver.py": self.SOURCE.format(signature=signature, body=body)})
        return found(tmp_path, "missing-self")

    def test_method_that_uses_self_without_taking_it(self, tmp_path):
        issue, = self.findings(tmp_path, "def on_jump(time_jump):")
        assert issue["severity"] == "error" and issue["line"] == 10
        assert "Buffer.on_jump() uses self at line 11 but does not take it" in issue["message"]

    @pytest.mark.parametrize("signature,body", [
        ("def on_jump(self, time_jump):", "self.items.clear()"),
        ("def on_jump(time_jump):", "return time_jump"),
        ("@staticmethod\n    def on_jump(time_jump):", "self.items.clear()"),
        ("def on_jump(*args):", "self.items.clear()"),
        ("def on_jump(**kwargs):", "self.items.clear()"),
        ("def on_jump(this):", "self = this; self.items.clear()"),
        ("def on_jump(this):", "return lambda: self.items"),
        ("async def on_jump(self):", "self.items.clear()"),
        ("def on_jump(node, *, self):", "self.items.clear()"),
    ])
    def test_what_is_correct_or_cannot_be_decided_is_silent(self, tmp_path, signature, body):
        assert self.findings(tmp_path, signature, body) == []

    def test_module_level_name_called_self_is_not_judged(self, tmp_path):
        source = self.SOURCE.format(signature="def on_jump(time_jump):", body="self.items.clear()")
        source = source.replace("class Buffer", "self = None\n\n\nclass Buffer")
        make_package(tmp_path, files={"demo/driver.py": source})
        assert found(tmp_path, "missing-self") == []


class TestKeywordArguments:
    def test_keyword_that_no_distribution_has(self, tmp_path):
        make_package(tmp_path, files={"demo/driver.py": node_source(
            "self.timer = self.create_timer(period=2, callback=self.tick)")})
        issue, = found(tmp_path, "keyword-argument")
        assert issue["severity"] == "error" and issue["line"] == 9
        assert "create_timer() has no parameter 'period'" in issue["message"]
        assert "timer_period_sec" in issue["message"] and "TypeError" in issue["message"]

    def test_node_held_in_a_variable(self, tmp_path):
        source = ("import rclpy\nfrom std_msgs.msg import String\n\n\ndef main():\n    rclpy.init()\n"
                  "    node = rclpy.create_node('driver')\n"
                  "    node.create_publisher(String, topic_name='status', qos_profile=10)\n")
        make_package(tmp_path, files={"demo/driver.py": source})
        issue, = found(tmp_path, "keyword-argument")
        assert "create_publisher() has no parameter 'topic_name'" in issue["message"]

    @pytest.mark.parametrize("call", [
        "self.create_timer(timer_period_sec=2, callback=self.tick, callback_group=None, clock=None)",
        "self.create_timer(2.0, self.tick, autostart=False)",
        "self.create_subscription(String, 'a', self.on_message, 10, content_filter_options=None, raw=False)",
        "self.create_publisher(msg_type=String, topic='a', qos_profile=10, publisher_class=Custom)",
        "self.create_service(srv_type=String, srv_name='a', callback=self.on_message, service_class=Custom)",
        "self.create_client(String, srv_name='a', client_class=Custom)",
        "self.declare_parameter(name='rate', value=1.0, descriptor=None, ignore_override=False)",
    ])
    def test_keywords_some_distribution_has_are_silent(self, tmp_path, call):
        make_package(tmp_path, files={"demo/driver.py": node_source(f"self.endpoint = {call}")})
        assert found(tmp_path, "keyword-argument") == []

    @pytest.mark.parametrize("case", [
        "other base", "mixed bases", "method defined by the class", "attribute receiver", "bound twice",
        "kwargs", "not a node"])
    def test_receiver_that_is_not_known_to_be_a_node_is_silent(self, tmp_path, case):
        source = node_source("self.timer = self.create_timer(period=2, callback=self.tick)")
        if case == "other base":
            source = source.replace("class Driver(Node):", "class Driver(AsyncNode):")
        elif case == "mixed bases":
            source = source.replace("class Driver(Node):", "class Driver(Node, TimerMixin):")
        elif case == "method defined by the class":
            source = source.replace("    def tick(self):", "    def create_timer(self, period, callback):\n"
                                    "        return None\n\n    def tick(self):")
        elif case == "attribute receiver":
            source = source.replace("self.create_timer(period", "self.node.create_timer(period")
        elif case == "bound twice":
            source = ("import rclpy\n\n\ndef main():\n    node = rclpy.create_node('a')\n    node = wrap(node)\n"
                      "    node.create_timer(period=2, callback=print)\n")
        elif case == "kwargs":
            source = source.replace("period=2, callback=self.tick", "**settings")
        elif case == "not a node":
            source = ("import rclpy\n\n\ndef main():\n    pool = make_pool()\n"
                      "    pool.create_timer(period=2, callback=print)\n")
        make_package(tmp_path, files={"demo/driver.py": source})
        assert found(tmp_path, "keyword-argument") == []


def with_callbacks(body, methods):
    source = node_source(body)
    return source.replace("    def tick(self):", textwrap.dedent(methods).strip("\n").replace(
        "\n", "\n    ").join(("    ", "\n\n    def tick(self):")))


class TestCallbackSignatures:
    @pytest.mark.parametrize("call,method,expected", [
        ("self.create_subscription(String, 'a', self.cb, 10)", "def cb(self):\n    pass",
         "takes no argument besides self; rclpy calls it with the message"),
        ("self.create_subscription(String, 'a', self.cb, 10)", "def cb(self, a, b, c):\n    pass",
         "takes 3 required arguments besides self"),
        ("self.create_service(String, 'a', self.cb)", "def cb(self, request):\n    return request",
         "takes 1 required argument besides self; rclpy calls it with the request and the response"),
        ("self.create_service(String, 'a', callback=self.cb)", "def cb(self, a, b, c):\n    return b",
         "takes 3 required arguments besides self"),
        ("self.create_timer(1.0, self.cb)", "def cb(self, first, second):\n    pass",
         "takes 2 required arguments besides self; rclpy calls it with no argument"),
        ("self.create_timer(1.0, self.cb)", "def cb(self, event):\n    pass",
         "takes 1 required argument besides self; rclpy calls it with no argument"),
        ("self.create_subscription(String, 'a', self.cb, 10)", "async def cb(self):\n    pass",
         "takes no argument besides self"),
        ("self.create_subscription(String, 'a', self.cb, 10)", "def cb(self, *, key):\n    pass",
         "takes no positional argument besides self; rclpy calls it with the message"),
    ])
    def test_signature_no_distribution_can_call(self, tmp_path, call, method, expected):
        make_package(tmp_path, files={"demo/driver.py": with_callbacks(f"self.endpoint = {call}", method)})
        issue, = found(tmp_path, "callback-signature")
        assert issue["severity"] == "error" and issue["line"] == 11
        assert "self.cb is the callback of" in issue["message"] and "at line 9" in issue["message"]
        assert expected in issue["message"] and "TypeError" in issue["message"]

    def test_module_level_function_as_callback(self, tmp_path):
        source = node_source("self.sub = self.create_subscription(String, 'a', on_text, 10)") + (
            "\n\ndef on_text():\n    pass\n")
        make_package(tmp_path, files={"demo/driver.py": source})
        issue, = found(tmp_path, "callback-signature")
        assert "on_text is the callback of create_subscription()" in issue["message"]
        assert "takes no argument; rclpy calls it with the message" in issue["message"]

    @pytest.mark.parametrize("call,method", [
        ("self.create_subscription(String, 'a', self.cb, 10)", "def cb(self, msg):\n    pass"),
        ("self.create_subscription(String, 'a', self.cb, 10)", "def cb(self, msg, info):\n    pass"),
        ("self.create_subscription(String, 'a', self.cb, 10)", "def cb(self, msg, info=None, extra=1):\n    pass"),
        ("self.create_subscription(String, 'a', self.cb, 10)", "def cb(self, *args):\n    pass"),
        ("self.create_subscription(String, 'a', self.cb, 10)", "def cb(self, msg, /):\n    pass"),
        ("self.create_timer(1.0, self.cb)", "def cb(self):\n    pass"),
        ("self.create_timer(1.0, self.cb)", "def cb(self, info: TimerInfo):\n    pass"),
        ("self.create_timer(1.0, self.cb)", "def cb(self, info: 'rclpy.timer.TimerInfo'):\n    pass"),
        ("self.create_timer(1.0, self.cb)", "def cb(self, info=None):\n    pass"),
        ("self.create_service(String, 'a', self.cb)", "def cb(self, request, response):\n    return response"),
        ("self.create_service(String, 'a', self.cb)", "def cb(self, request, response, extra=0):\n    return response"),
    ])
    def test_signature_some_distribution_accepts_is_silent(self, tmp_path, call, method):
        make_package(tmp_path, files={"demo/driver.py": with_callbacks(f"self.endpoint = {call}", method)})
        assert found(tmp_path) == []

    @pytest.mark.parametrize("call,method", [
        ("self.create_subscription(String, 'a', self.cb, 10)", "@staticmethod\ndef cb():\n    pass"),
        ("self.create_subscription(String, 'a', self.cb, 10)", "@throttled\ndef cb(self):\n    pass"),
        ("self.create_subscription(String, 'a', self.cb, 10)",
         "def cb(self):\n    pass\n\ndef cb(self, msg):  # noqa: F811\n    pass"),
        ("self.create_subscription(String, 'a', self.cb, 10)", "def cb():\n    pass"),
        ("self.create_subscription(String, 'a', lambda: None, 10)", "def cb(self):\n    pass"),
        ("self.create_subscription(String, 'a', partial(self.cb, 1), 10)", "def cb(self):\n    pass"),
        ("self.create_subscription(String, 'a', self.helper.cb, 10)", "def cb(self):\n    pass"),
        ("self.create_subscription(String, 'a', self.inherited, 10)", "def cb(self):\n    pass"),
        ("self.create_subscription(String, 'a', imported_callback, 10)", "def cb(self):\n    pass"),
        ("self.create_subscription(*arguments)", "def cb(self):\n    pass"),
        ("self.node.create_subscription(String, 'a', self.cb, 10)", "def cb(self):\n    pass"),
        ("make(String, 'a', self.cb, 10)", "def cb(self):\n    pass"),
    ])
    def test_callback_that_cannot_be_read_is_silent(self, tmp_path, call, method):
        make_package(tmp_path, files={"demo/driver.py": with_callbacks(f"self.endpoint = {call}", method)})
        assert found(tmp_path, "callback-signature") == []

    # rclpy passes a TimerInfo, from Kilted on, to the parameter annotated with that class.

    def timer(self, tmp_path, method, header="", files=None):
        source = with_callbacks("self.endpoint = self.create_timer(1.0, self.cb)", method)
        make_package(tmp_path, files={"demo/driver.py": header + source, **(files or {})})
        return found(tmp_path, "callback-signature")

    @pytest.mark.parametrize("header,files,annotation", [
        ("from rclpy.timer import TimerInfo as TI\n", None, "TI"),
        ("from rclpy.timer import TimerInfo\nTI = TimerInfo\n", None, "TI"),
        ("from demo.types import TI\n", {"demo/types.py": "from rclpy.timer import TimerInfo as TI\n"}, "TI"),
        ("from .types import TI\n", {"demo/types.py": "from rclpy.timer import TimerInfo\nTI = TimerInfo\n"}, "TI"),
        ("from demo.types import TI\n", {"demo/types.py": "from demo.base import TimerInfo as TI\n",
                                         "demo/base.py": "from rclpy.timer import TimerInfo\n"}, "TI"),
        ("from demo.types import TI\n", {"demo/types.py": "from .missing import TI\n"}, "TI"),
        ("from rclpy import timer as rt\n", None, "rt.TimerInfo"),
    ], ids=["as", "assigned", "re-export", "relative", "two-hops", "unreadable", "attribute"])
    def test_timer_info_under_another_name_is_not_judged(self, tmp_path, header, files, annotation):
        assert self.timer(tmp_path, f"def cb(self, info: {annotation}):\n    pass", header, files) == []

    def test_module_function_callback_with_an_aliased_timer_info_is_not_judged(self, tmp_path):
        source = node_source("self.timer = self.create_timer(1.0, tick)") + (
            "\n\nfrom rclpy.timer import TimerInfo as TI\n\n\ndef tick(info: TI):\n    pass\n")
        make_package(tmp_path, files={"demo/driver.py": source})
        assert found(tmp_path, "callback-signature") == []

    @pytest.mark.parametrize("header", ["", "from rclpy.timer import *\n"])
    def test_timer_info_whose_origin_is_not_written_is_not_judged(self, tmp_path, header):
        assert self.timer(tmp_path, "def cb(self, info: TimerInfo):\n    pass", header) == []

    @pytest.mark.parametrize("header", ["Info = Stamp\nStamp = Info\n", "Info = Optional[Info]\n"],
                             ids=["two-names", "itself"])
    def test_names_bound_to_each_other_are_not_followed_for_ever(self, tmp_path, header):
        header = "from typing import Optional\n" + header
        assert self.timer(tmp_path, "def cb(self, info: Info):\n    pass", header) == []

    # A chain of names longer than Python's recursion limit is followed to its end.
    CHAIN = 2 * sys.getrecursionlimit()

    @pytest.mark.parametrize("end,reported", [("TimerInfo", False), ("int", True)], ids=["timer-info", "int"])
    def test_long_chain_of_names_is_followed_to_its_end(self, tmp_path, end, reported):
        header = "from rclpy.timer import TimerInfo\n" + "".join(
            f"N{index} = N{index + 1}\n" for index in range(self.CHAIN)) + f"N{self.CHAIN} = {end}\n"
        issues = self.timer(tmp_path, "def cb(self, info: N0):\n    pass", header)
        assert [issue["check"] for issue in issues] == (["callback-signature"] if reported else [])

    @pytest.mark.parametrize("method", [
        "def cb(self, info):\n    pass", "def cb(self, info: int):\n    pass", "def cb(self, info: String):\n    pass",
        "def cb(self, info: Optional[int]):\n    pass"])
    def test_parameter_that_is_not_timer_info_is_reported(self, tmp_path, method):
        issue, = self.timer(tmp_path, method, "from typing import Optional\n")
        assert "rclpy calls it with no argument" in issue["message"]

    # With `from __future__ import annotations` a name that nothing binds does not stop the file from loading.

    @pytest.mark.parametrize("annotation", ["rospy.timer.TimerEvent", "TimerEvent"])
    def test_an_annotation_that_no_scope_binds_is_not_timer_info(self, tmp_path, annotation):
        issue, = self.timer(tmp_path, f"def cb(self, event: {annotation}):\n    pass",
                            "from __future__ import annotations\n")
        assert "rclpy calls it with no argument" in issue["message"]

    @pytest.mark.parametrize("method,header", [
        ("Info = timer.TimerInfo\n\ndef cb(self, info: Info):\n    pass", "from rclpy import timer\n"),
        ("def cb(self, info: Info):\n    pass", "from demo.types import *\n"),
        ("def cb(self, info: object):\n    pass", "from demo.types import *\n"),
        ("def cb(self, info: TI):\n    pass",
         "try:\n    from rclpy.timer import TimerInfo as TI\nexcept ImportError:\n    TI = object\n"),
    ], ids=["class-level", "star-import", "star-import-builtin", "fallback"])
    def test_an_annotation_that_may_be_timer_info_is_not_judged(self, tmp_path, method, header):
        assert self.timer(tmp_path, method, header) == []

    @pytest.mark.parametrize("header,reported", [
        ("import sys\nthis = sys.modules[__name__]\n", True),
        ("from std_msgs.msg import Float64 as float\nnames = globals()\n", True),
        ("from rclpy.timer import TimerInfo as float\nnames = globals()\n", False),
    ], ids=["builtin", "imported", "timer-info"])
    def test_annotation_in_a_module_that_takes_its_namespace(self, tmp_path, header, reported):
        issues = self.timer(tmp_path, "def cb(self, elapsed: float):\n    pass", header)
        assert [issue["check"] for issue in issues] == (["callback-signature"] if reported else [])

    def test_class_with_another_base_is_not_judged(self, tmp_path):
        source = with_callbacks("self.s = self.create_subscription(String, 'a', self.cb, 10)",
                                "def cb(self):\n    pass").replace("class Driver(Node):", "class Driver(Base):")
        make_package(tmp_path, files={"demo/driver.py": source})
        assert found(tmp_path, "callback-signature") == []


ENDPOINT_NODE = """\
import rclpy
from rclpy.action import ActionClient, ActionServer
from rclpy.node import Node
from example_interfaces.srv import AddTwoInts
from example_interfaces.action import Fibonacci
from std_msgs.msg import String, Int32


class {name}(Node):
    def __init__(self):
        super().__init__('{node}')
        self.endpoint = {call}

    def on_message(self, msg):
        pass

    def on_request(self, request, response):
        return response
"""


def endpoint_package(root, name, call, extra=None):
    files = {f"{name}/driver.py": ENDPOINT_NODE.format(name=name.title(), node=name, call=call)}
    files.update(extra or {})
    return make_package(root, name=name, depends=("rclpy", "std_msgs", "example_interfaces"), files=files)


CLIENT = "self.create_client(AddTwoInts, 'add_two_int')"
SERVER = "self.create_service(AddTwoInts, 'add_two_ints', self.on_request)"


class TestNameMismatch:
    def test_client_and_server_one_character_apart(self, tmp_path):
        endpoint_package(tmp_path, "asker", CLIENT)
        endpoint_package(tmp_path, "adder", SERVER)
        issue, = found(tmp_path, "name-mismatch")
        assert issue["severity"] == "warning"
        assert (issue["file"], issue["line"]) == ("asker/asker/driver.py", 12)
        assert "calls the service 'add_two_int', which nothing in the workspace offers" in issue["message"]
        assert "adder/adder/driver.py:12 offers 'add_two_ints' with the same type (AddTwoInts)" in issue["message"]

    @pytest.mark.parametrize("name,count", [
        ("extra.hh", 0), ("extra.hxx", 0), ("extra.HPP", 0), ("extra.H", 0), ("extra.CPP", 0), ("extra.YAML", 0),
        ("extra.h", 0), ("extra.cpp", 0), ("extra.txt", 1)])
    def test_the_name_in_quotes_in_another_file(self, tmp_path, name, count):
        endpoint_package(tmp_path, "asker", CLIENT)
        endpoint_package(tmp_path, "adder", SERVER)
        (tmp_path / "adder" / name).write_text('service: "add_two_int"\n')
        assert len(found(tmp_path, "name-mismatch")) == count

    def test_every_file_the_audit_reads_is_searched_for_the_name(self):
        assert qos_audit.PY_SUFFIXES | qos_audit.CPP_SUFFIXES | qos_audit.YAML_SUFFIXES <= checks.TEXT_SUFFIXES

    def test_counterpart_with_other_users_is_still_a_candidate(self, tmp_path):
        endpoint_package(tmp_path, "asker", CLIENT)
        endpoint_package(tmp_path, "adder", SERVER)
        endpoint_package(tmp_path, "second", "self.create_client(AddTwoInts, 'add_two_ints')")
        assert len(found(tmp_path, "name-mismatch")) == 1

    @pytest.mark.parametrize("use,offer,words", [
        ("self.create_subscription(String, 'chater', self.on_message, 10)",
         "self.create_publisher(String, '/chatter', 10)", "subscribes to the topic 'chater'"),
        ("ActionClient(self, Fibonacci, 'fibonaci')",
         "ActionServer(self, Fibonacci, 'fibonacci', self.on_message)", "sends goals to the action 'fibonaci'"),
    ])
    def test_topics_and_actions(self, tmp_path, use, offer, words):
        endpoint_package(tmp_path, "asker", use)
        endpoint_package(tmp_path, "adder", offer)
        issue, = found(tmp_path, "name-mismatch")
        assert words in issue["message"]

    @pytest.mark.parametrize("use,offer", [
        ("self.create_client(AddTwoInts, 'add_two_ints')", SERVER),
        ("self.create_client(AddTwoInts, '/add_two_ints')", SERVER),
        ("self.create_client(String, 'add_two_int')", SERVER),
        ("self.create_client(AddTwoInts, 'add_ints')", SERVER),
        ("self.create_client(AddTwoInts, self.service_name)", SERVER),
        ("self.create_client(*arguments)", SERVER),
        ("self.create_client(AddTwoInts, 'add1')", "self.create_service(AddTwoInts, 'add2', self.on_request)"),
        ("self.create_client(AddTwoInts, 'adder_1')", "self.create_service(AddTwoInts, 'adder_2', self.on_request)"),
        ("self.create_client(AddTwoInts, 'sum')", "self.create_service(AddTwoInts, 'sums', self.on_request)"),
        ("self.create_subscription(String, 'chater', self.on_message, 10)",
         "self.create_publisher(Int32, 'chatter', 10)"),
    ])
    def test_what_is_not_a_near_miss_is_silent(self, tmp_path, use, offer):
        endpoint_package(tmp_path, "asker", use)
        endpoint_package(tmp_path, "adder", offer)
        assert found(tmp_path, "name-mismatch") == []

    @pytest.mark.parametrize("relative,text", [
        ("config/names.yaml", "service: 'add_two_int'\n"),
        ("src/server.cpp", 'auto s = node->create_service<AddTwoInts>("add_two_int", cb);\n'),
        ("launch/remap.launch.py", "REMAP = [('add_two_ints', '/add_two_int')]\n"),
    ])
    def test_name_written_in_another_file_is_silent(self, tmp_path, relative, text):
        endpoint_package(tmp_path, "asker", CLIENT)
        endpoint_package(tmp_path, "adder", SERVER, extra={relative: text})
        assert found(tmp_path, "name-mismatch") == []

    def test_two_candidates_are_not_decided(self, tmp_path):
        endpoint_package(tmp_path, "asker", "self.create_client(AddTwoInts, 'add_two_int')")
        endpoint_package(tmp_path, "adder", SERVER)
        endpoint_package(tmp_path, "other", "self.create_service(AddTwoInts, 'add_two_inx', self.on_request)")
        assert found(tmp_path, "name-mismatch") == []

    @pytest.mark.parametrize("offer,silent", [
        ("self.create_service(AddTwoInts, f'{self.verb}_two_int', self.on_request)", True),
        ("self.create_service(self.service_type, self.name, self.on_request)", True),
        ("self.create_service(*arguments)", True),
        ("self.create_service(self.service_type(), 'add_two_int', self.on_request)", True),
        ("self.create_service(String, f'{self.verb}_two_int', self.on_request)", False),
        ("self.create_service(self.service_type(), 'subtract', self.on_request)", False),
        ("self.create_publisher(AddTwoInts, self.name, 10)", False),
        ("self.create_client(AddTwoInts, self.name)", False),
        ("self.create_service(Add, self.name, self.on_request)", True),
        ("self.create_service(Either, self.name, self.on_request)", True),
        ("self.create_service(Text, self.name, self.on_request)", False),
        ("self.create_service(interfaces.AddTwoInts, self.name, self.on_request)", True),
        ("self.create_service(interfaces.Trigger, self.name, self.on_request)", False),
    ], ids=["name", "name-and-type", "arguments", "type", "other-type", "other-name", "other-kind", "a-use",
            "alias", "one-of-two", "alias-of-another-type", "of-a-module", "another-type-of-a-module"])
    def test_a_computed_offer_of_the_same_type_rules_out_a_name_mismatch(self, tmp_path, offer, silent):
        endpoint_package(tmp_path, "asker", CLIENT)
        endpoint_package(tmp_path, "adder", SERVER)
        third = endpoint_package(tmp_path, "third", offer) / "third/driver.py"
        third.write_text("from example_interfaces import srv as interfaces\n"
                         "from example_interfaces.srv import AddTwoInts as Add\n"
                         "from std_msgs.msg import String as Text\n"
                         "try:\n    from std_srvs.srv import Trigger as Either\nexcept ImportError:\n"
                         "    from example_interfaces.srv import AddTwoInts as Either\n" + third.read_text())
        issues = [issue["message"] for issue in found(tmp_path, "name-mismatch")]
        assert issues == [] if silent else "calls the service 'add_two_int', which nothing" in issues[0]

    @pytest.mark.parametrize("client", [False, True], ids=["client", "client-alias"])
    @pytest.mark.parametrize("server", [False, True], ids=["server", "server-alias"])
    @pytest.mark.parametrize("computed", [False, True, None], ids=["computed", "computed-alias", "no-computed"])
    def test_a_type_imported_under_another_name_is_the_same_type(self, tmp_path, client, server, computed):
        calls = {"asker": (CLIENT, client), "adder": (SERVER, server)}
        if computed is not None:
            calls["third"] = ("self.create_service(AddTwoInts, self.name, self.on_request)", computed)
        for name, (call, alias) in calls.items():
            path = endpoint_package(tmp_path, name, call) / name / "driver.py"
            if alias:
                path.write_text(path.read_text().replace("import AddTwoInts", "import AddTwoInts as Srv").replace(
                    "(AddTwoInts,", "(Srv,"))
        messages = [issue["message"] for issue in found(tmp_path, "name-mismatch")]
        assert len(messages) == (computed is None) and all("same type (AddTwoInts)" in text for text in messages)

    def test_two_types_under_one_name_are_not_the_same_type(self, tmp_path):
        for name, call, imported in (("asker", CLIENT, "example_interfaces.srv import AddTwoInts"),
                                     ("adder", SERVER, "std_srvs.srv import Trigger")):
            path = endpoint_package(tmp_path, name, call.replace("AddTwoInts", "Srv")) / name / "driver.py"
            path.write_text(path.read_text().replace(
                "from example_interfaces.srv import AddTwoInts", f"from {imported} as Srv"))
        assert found(tmp_path, "name-mismatch") == []

    def test_test_code_and_launch_files_are_not_endpoints(self, tmp_path):
        client = ENDPOINT_NODE.format(name="Asker", node="asker", call=CLIENT)
        endpoint_package(tmp_path, "adder", SERVER, extra={
            "test/test_adder.py": client, "launch/helper.py": client})
        assert found(tmp_path, "name-mismatch") == []

    def test_edit_distance(self):
        assert checks._distance("add_two_int", "add_two_ints") == 1
        assert checks._distance("chater", "chatter") == 1
        assert checks._distance("scan", "scna") == 2
        assert checks._distance("abcdef", "uvwxyz") == 3  # reported as "more than the limit"
        assert checks._distance("a", "abcdef") == 3


SERVICE_NODE = """\
import rclpy
from rclpy.node import Node
from demo_interfaces.srv import AddTwo
from demo_interfaces.msg import Status


class Driver(Node):
    def __init__(self):
        super().__init__('driver')
        self.srv = self.create_service(AddTwo, 'add', self.on_add)
        self.sub = self.create_subscription(Status, 'status', self.on_status, 10)

    def on_add(self, request, response):
        {service_body}
        return response

    def on_status(self, msg):
        {message_body}
"""
INTERFACES = {"srv/AddTwo.srv": "# two addends\nint64 a\nint64 b\n---\nint64 sum  # the result\n",
              "msg/Status.msg": "uint8 OK=0\nuint8 FAILED = 1\nstring text\nstd_msgs/Header header\n"}


def service_workspace(root, service_body="response.sum = request.a + request.b",
                      message_body="self.get_logger().info(msg.text)", interfaces=INTERFACES):
    make_package(root, name="demo_interfaces", setup=False, files=interfaces)
    make_package(root, depends=("rclpy", "std_msgs", "demo_interfaces"), files={
        "demo/driver.py": SERVICE_NODE.format(service_body=service_body, message_body=message_body)})
    return found(root, "interface-field")


class TestInterfaceFields:
    def test_response_field_that_does_not_exist(self, tmp_path):
        issue, = service_workspace(tmp_path, "response.total = request.a + request.b")
        assert issue["severity"] == "error" and (issue["file"], issue["line"]) == ("demo/demo/driver.py", 14)
        assert "'response.total': the response of demo_interfaces/srv/AddTwo has no field 'total'" in (
            issue["message"])
        assert "it has: sum" in issue["message"] and "AttributeError" in issue["message"]

    def test_request_field_that_does_not_exist(self, tmp_path):
        issue, = service_workspace(tmp_path, "response.sum = request.a + request.c")
        assert "'request.c': the request of demo_interfaces/srv/AddTwo" in issue["message"]
        assert "it has: a, b" in issue["message"]

    def test_message_field_that_does_not_exist(self, tmp_path):
        issue, = service_workspace(tmp_path, message_body="self.get_logger().info(msg.data)")
        assert "'msg.data': demo_interfaces/msg/Status has no field 'data'" in issue["message"]
        assert "it has: FAILED, OK, header, text" in issue["message"]

    @pytest.mark.parametrize("message_body", [
        "self.last = (msg.text, msg.header.stamp, msg.OK, msg.FAILED)",
        "self.last = msg.get_fields_and_field_types()",
        "self.last = msg._text",
        "self.last = msg.SLOT_TYPES",
    ])
    def test_fields_constants_and_generated_members_are_silent(self, tmp_path, message_body):
        assert service_workspace(tmp_path, message_body=message_body) == []

    def test_definition_from_an_installed_distribution(self, tmp_path, monkeypatch):
        share = tmp_path / "opt" / "share" / "demo_interfaces"
        (share / "srv").mkdir(parents=True)
        (share / "srv" / "AddTwo.srv").write_text(INTERFACES["srv/AddTwo.srv"])
        monkeypatch.setenv("AMENT_PREFIX_PATH", f"{tmp_path / 'missing'}:{tmp_path / 'opt'}:")
        make_package(tmp_path / "ws", depends=("rclpy", "std_msgs", "demo_interfaces"), files={
            "demo/driver.py": SERVICE_NODE.format(
                service_body="response.total = request.a", message_body="pass")})
        issue, = found(tmp_path / "ws", "interface-field")
        assert "has no field 'total'" in issue["message"]
        assert issue["message"].endswith(f"The definition was read from {share / 'srv' / 'AddTwo.srv'}.")

    def test_definition_in_the_workspace_names_no_file(self, tmp_path):
        issue, = service_workspace(tmp_path, "response.total = request.a + request.b")
        assert issue["message"].endswith("this line raises AttributeError.")

    @pytest.mark.parametrize("option,reported", [
        ("raw=True", False), ("raw=self.raw", False), ("**self.options", False), ("raw=False", True)])
    def test_raw_subscription_hands_over_bytes(self, tmp_path, option, reported):
        node = SERVICE_NODE.format(service_body="response.sum = request.a", message_body="print(msg.decode())")
        assert "self.on_status, 10)" in node
        make_package(tmp_path, depends=("rclpy", "std_msgs", "demo_interfaces"), files={
            "demo/driver.py": node.replace("self.on_status, 10)", f"self.on_status, 10, {option})")})
        make_package(tmp_path, name="demo_interfaces", setup=False, files=INTERFACES)
        assert bool(found(tmp_path, "interface-field")) is reported

    def test_definition_that_cannot_be_found_is_silent(self, tmp_path, monkeypatch):
        monkeypatch.delenv("AMENT_PREFIX_PATH", raising=False)
        make_package(tmp_path, depends=("rclpy", "std_msgs", "demo_interfaces"), files={
            "demo/driver.py": SERVICE_NODE.format(
                service_body="response.total = request.a", message_body="print(msg.nothing)")})
        assert found(tmp_path, "interface-field") == []

    @pytest.mark.parametrize("old,new", [
        ("def on_add(self, request, response):", "def on_add(self, request, response):\n        response = make()"),
        ("def on_add(self, request, response):", "def on_add(self, *pair):"),
        ("def on_add(self, request, response):", "@traced\n    def on_add(self, request, response):"),
        ("def on_add(self, request, response):", "def on_add(self, request):"),
        ("self.create_service(AddTwo, 'add', self.on_add)", "self.create_service(AddTwo, 'add', self.helper.on_add)"),
        ("self.create_service(AddTwo, 'add', self.on_add)", "self.create_service(self.kind, 'add', self.on_add)"),
        ("self.create_service(AddTwo, 'add', self.on_add)", "self.create_service(*arguments)"),
        ("from demo_interfaces.srv import AddTwo",
         "from demo_interfaces.srv import AddTwo\nfrom other.srv import AddTwo"),
        ("from demo_interfaces.srv import AddTwo", "from demo_interfaces import AddTwo"),
        ("from demo_interfaces.srv import AddTwo", "from .srv import AddTwo"),
        ("from demo_interfaces.srv import AddTwo", "from demo_interfaces.msg import AddTwo"),
    ])
    def test_what_cannot_be_read_is_silent(self, tmp_path, old, new):
        source = SERVICE_NODE.format(service_body="response.total = request.a", message_body="pass")
        assert old in source
        make_package(tmp_path, name="demo_interfaces", setup=False, files=INTERFACES)
        make_package(tmp_path, depends=("rclpy", "std_msgs", "demo_interfaces"),
                     files={"demo/driver.py": source.replace(old, new)})
        assert found(tmp_path, "interface-field") == []

    # A name is the callback's parameter only where Python reads it from the callback's scope.

    def message_errors(self, tmp_path, body):
        body = textwrap.indent(textwrap.dedent(body).strip("\n"), " " * 8).lstrip()
        return [(issue["line"], issue["message"].split(":")[0]) for issue in service_workspace(
            tmp_path, message_body=body)]

    def test_lambda_parameter_of_the_same_name_is_its_own(self, tmp_path):
        assert self.message_errors(tmp_path, "self.view = lambda msg: msg.data") == []

    def test_nested_function_parameter_of_the_same_name_is_its_own(self, tmp_path):
        assert self.message_errors(tmp_path, "def show(msg):\n    return msg.data\nself.view = show") == []

    @pytest.mark.parametrize("body", [
        "try:\n    pass\nexcept ValueError as msg:\n    print(msg.args)",
        "match self.last:\n    case msg:\n        print(msg.data)",
        "import json as msg\nprint(msg.dumps)",
        "def msg():\n    pass\nprint(msg.data)",
    ], ids=["except-as", "match-as", "import-as", "def-msg"])
    def test_rebinding_forms_leave_the_callback_alone(self, tmp_path, body):
        assert self.message_errors(tmp_path, body) == []

    @pytest.mark.skipif(sys.version_info < (3, 12), reason="type parameters are Python 3.12+")
    def test_type_parameter_of_the_same_name_is_its_own(self, tmp_path):
        assert self.message_errors(tmp_path, "def show[msg](value: msg) -> msg:\n    return msg.data") == []

    def test_local_annotation_is_never_evaluated(self, tmp_path):
        assert self.message_errors(tmp_path, "value: msg.data = msg.text") == []

    def test_annotation_of_a_nested_function_is_not_judged(self, tmp_path):
        assert self.message_errors(tmp_path, "def show(value: msg.data) -> msg.data:\n    return value") == []

    @pytest.mark.parametrize("shadow", [
        "self.view = lambda msg: msg.data", "self.view = [msg.data for msg in self.items]",
        "def show(msg):\n    return msg.data"], ids=["lambda", "comprehension", "nested_def"])
    def test_outer_typo_is_still_found_beside_a_shadowing_scope(self, tmp_path, shadow):
        assert self.message_errors(tmp_path, shadow + "\nprint(msg.txt)") == [(19 + shadow.count("\n"), "'msg.txt'")]

    @pytest.mark.parametrize("body", [
        "self.view = lambda: msg.txt", "self.view = lambda value=msg.txt: value",
        "self.view = [item for item in msg.txt]", "value: int = msg.txt",
        "def show(value=msg.txt):\n    return value", "class View:\n    shown = msg.txt"])
    def test_reads_of_the_parameter_in_nested_code_are_found(self, tmp_path, body):
        assert [message for _line, message in self.message_errors(tmp_path, body)] == ["'msg.txt'"]

    @pytest.mark.parametrize("body", [
        "for msg in self.items:\n    print(msg.data)", "if (msg := self.last):\n    print(msg.data)",
        "def show():\n    nonlocal msg\n    msg = None\nprint(msg.data)",
        "class View:\n    msg = None\n    shown = msg.data", "print(msg.text)"])
    def test_rebound_parameter_or_a_real_field_is_silent(self, tmp_path, body):
        assert self.message_errors(tmp_path, body) == []

    def test_import_under_another_name(self, tmp_path):
        source = SERVICE_NODE.format(service_body="response.total = request.a", message_body="pass").replace(
            "import AddTwo", "import AddTwo as Add").replace("create_service(AddTwo", "create_service(Add")
        make_package(tmp_path, name="demo_interfaces", setup=False, files=INTERFACES)
        make_package(tmp_path, depends=("rclpy", "std_msgs", "demo_interfaces"), files={"demo/driver.py": source})
        assert len(found(tmp_path, "interface-field")) == 1

    def test_definition_with_the_wrong_number_of_sections_is_silent(self, tmp_path):
        broken = dict(INTERFACES, **{"srv/AddTwo.srv": "int64 a\nint64 b\n"})
        assert service_workspace(tmp_path, "response.total = request.a", interfaces=broken) == []

    def test_definition_file_is_parsed_by_section(self):
        assert checks._interface_fields("int64 a  # first\n# note\n\nint64 B=2\n---\nbool ok\n---\n") == [
            {"a", "B"}, {"ok"}, set()]


def plain_module(body):
    """A package module that is plain Python: these checks do not need rclpy in the file."""
    return "import os\n\n\n" + textwrap.dedent(body).strip("\n") + "\n"


LOOP = """
def prune(topics, lookup):
    to_remove = []
    for topic in topics:
        if lookup(topic) is None:
            to_remove.append(topic)
    {loop}
    return topics
"""


class TestInvariantLoops:
    def findings(self, tmp_path, loop, template=LOOP):
        make_package(tmp_path, files={"demo/tools.py": plain_module(template.format(loop=loop))})
        return found(tmp_path, "invariant-loop")

    def test_while_written_where_for_was_meant(self, tmp_path):
        issue, = self.findings(tmp_path, "while (topic in to_remove):\n        topics.remove(topic)")
        assert issue["severity"] == "warning" and (issue["file"], issue["line"]) == ("demo/demo/tools.py", 9)
        assert "reads to_remove, topic" in issue["message"]
        assert "never runs or never ends" in issue["message"] and "`for`" in issue["message"]

    def test_the_loop_that_was_meant_is_silent(self, tmp_path):
        assert self.findings(tmp_path, "for topic in to_remove:\n        topics.remove(topic)") == []

    @pytest.mark.parametrize("loop", [
        "while topic in to_remove:\n        to_remove.remove(topic)",
        "while topic in to_remove:\n        to_remove = to_remove[1:]",
        "while topic in to_remove:\n        topic = topics.pop()",
        "while topic in to_remove:\n        topic.refresh()",
        "while topic in to_remove:\n        if lookup(topic):\n            break",
        "while topic in to_remove:\n        return topics",
        "while topic in to_remove:\n        raise ValueError(topic)",
        "while topic in to_remove:\n        prune_one(topics, to_remove)",
        "while topic in to_remove:\n        try:\n            topics.remove(topic)\n"
        "        except ValueError:\n            pass",
        "while topic in lookup(to_remove):\n        topics.remove(topic)",
        "while topic in self.pending:\n        topics.remove(topic)",
        "while topics:\n        topics.pop()",
        "while topic == 'a':\n        topics.remove(topic)",
        "while True:\n        topics.remove(topic)",
        "while topic in to_remove:\n        topics.remove(topic)\n    else:\n        pass",
    ])
    def test_a_loop_that_can_end_or_cannot_be_read_is_silent(self, tmp_path, loop):
        assert self.findings(tmp_path, loop) == []

    @pytest.mark.parametrize("old,new", [
        ("    to_remove = []\n", "    to_remove = lookup.pending\n"),
        ("    to_remove = []\n", "    to_remove = []\n    register(to_remove)\n"),
        ("    to_remove = []\n", "    to_remove = []\n    alias = to_remove\n"),
        ("    to_remove = []\n", "    to_remove = []\n    watch = lambda: to_remove.clear()\n"),
        ("    to_remove = []\n", "    global to_remove\n    to_remove = []\n"),
        ("def prune(topics, lookup):", "def prune(topics, lookup, to_remove):"),
        ("    to_remove = []\n", "    to_remove = []\n    to_remove = list(topics)\n"),
    ])
    def test_a_container_something_else_can_reach_is_not_judged(self, tmp_path, old, new):
        template = LOOP.replace(old, new)
        assert template != LOOP
        if "def prune(topics, lookup, to_remove)" in template:
            template = template.replace("    to_remove = []\n", "")
        assert self.findings(tmp_path, "while topic in to_remove:\n        topics.remove(topic)", template) == []

    def test_reading_the_container_elsewhere_keeps_it_judged(self, tmp_path):
        template = LOOP.replace("    return topics", "    print(len(to_remove), sorted(to_remove))\n    return topics")
        assert len(self.findings(tmp_path, "while topic in to_remove:\n        topics.remove(topic)", template)) == 1


class TestLoopsThatCanEnd:
    """Each program is run: a loop that ends has no finding, and one that does not has its finding."""

    COUNTED = """
def main():
    seen = []
    {before}
    turns = 0
    while 'x' not in seen:
        {body}
        turns += 1
        if turns > 50:
            raise RuntimeError('endless')
"""

    def endless(self, tmp_path, source, start="main()"):
        """Whether the program was stopped as endless; `if turns > 50` is not in the text that is checked."""
        guard = "        turns += 1\n        if turns > 50:\n            raise RuntimeError('endless')\n"
        source = textwrap.dedent(source).strip("\n") + "\n"
        assert guard in source
        done = subprocess.run([sys.executable, "-c", source + start], capture_output=True, text=True, timeout=30)
        assert done.returncode == 0 or "RuntimeError: endless" in done.stderr, done.stderr
        make_package(tmp_path, files={"demo/tools.py": plain_module(source.replace(guard, ""))})
        return done.returncode != 0, len(found(tmp_path, "invariant-loop"))

    @pytest.mark.parametrize("before,body,ends", [
        ("print(other := seen)", "other.append('x')", True),
        ("for other in [seen]:\n        pass", "other.append('x')", True),
        ("for other in list((seen,)):\n        pass", "other.append('x')", True),
        ("for _, other in enumerate((seen,)):\n        pass", "other.append('x')", True),
        ("for other in [max(seen, [])]:\n        pass", "other.append('x')", True),
        ("for other in (seen for _ in 'a'):\n        pass", "other.append('x')", True),
        ("match seen:\n        case other:\n            pass", "other.append('x')", True),
        ("match [seen]:\n        case [other]:\n            pass", "other.append('x')", True),
        ("from contextlib import nullcontext\n    with nullcontext(seen) as other:\n        pass",
         "other.append('x')", True),
        ("other, _ = seen, 1", "other.append('x')", True),
        ("other = []", "other.append('x')", False),
        ("for item in seen:\n        print(item)", "pass", False),
        ("for index, item in enumerate(seen):\n        print(item)", "pass", False),
    ])
    def test_a_second_name_of_the_container(self, tmp_path, before, body, ends):
        source = self.COUNTED.replace("{before}", before).replace("{body}", body)
        assert self.endless(tmp_path, source) == ((False, 0) if ends else (True, 1))

    @pytest.mark.parametrize("condition,before,body,ends", [
        # The item, or another name of the condition, is changed without being bound again.
        ("item in seen", "item = [1]\n    seen.append([1])\n    held = item", "held.append(2)", True),
        ("RUNNING and 'x' not in seen", "", "stop()", True),
        ("status not in seen", "status = FLAG\n    seen.append([9])", "FLAG.append(9)", True),
        ("status not in seen", "status = FLAG\n    seen.append([9])", "change()", True),
        ("'x' not in seen and rest", "rest = [1]\n    held = rest", "held.clear()", True),
        # Nothing can change these.
        ("'x' not in seen and found is None", "found = None", "pass", False),
        ("item in seen", "item = 'a'\n    seen.append('a')", "FLAG.append(1)", False),
        ("item in seen", "item = f'{1}'\n    seen.append('1')", "change()", False),
    ])
    def test_the_other_names_of_the_condition(self, tmp_path, condition, before, body, ends):
        source = self.COUNTED.replace("'x' not in seen", condition).replace("{before}", before or "pass").replace(
            "{body}", body)
        source = ("RUNNING = True\nFLAG = []\n\n\ndef stop():\n    globals()['RUNNING'] = False\n\n\n"
                  "def change():\n    FLAG.append(9)\n\n\n" + textwrap.dedent(source).strip("\n") + "\n")
        assert self.endless(tmp_path, source) == ((False, 0) if ends else (True, 1))

    def test_an_item_another_thread_holds_is_not_judged(self, tmp_path):
        make_package(tmp_path, files={"demo/tools.py": plain_module("""
            from threading import Timer


            def main():
                seen = [[1]]
                item = [1]
                Timer(0.1, item.append, args=(2,)).start()
                Timer(0.1, print, args=(item,)).start()
                while item in seen:
                    pass
        """)})
        assert found(tmp_path, "invariant-loop") == []

    def test_an_item_that_is_not_known_is_judged_when_the_body_calls_nothing_else(self, tmp_path):
        for name, body, count in (("a", "topics.remove(topic)", 1), ("b", "print(topic)", 0),
                                  ("c", "topics.remove(topic)\n        spin_once()", 0)):
            make_package(tmp_path / name, files={"demo/tools.py": plain_module(
                LOOP.format(loop=f"while topic in to_remove:\n        {body}"))})
            assert len(found(tmp_path / name, "invariant-loop")) == count, name

    @pytest.mark.parametrize("argument, before, count", [
        ("topic: str", "", 1), ("*, topic: str = '/scan'", "", 1), ("topic: bytes", "", 1),
        ("topic", "", 0), ("topic: Topic", "", 0), ("topic: list", "", 0), ("*topic: str", "", 0),
        ("topic: str", "topic = Topic(topic)", 0)])
    def test_no_call_changes_a_parameter_of_a_plain_type(self, tmp_path, argument, before, count):
        """A wait for a topic that reads the list of topics only once."""
        make_package(tmp_path, files={"demo/tools.py": plain_module(f"""
            import time


            def wait(node, {argument}):
                names = [name for name, _ in node.get_topic_names_and_types()]
                {before or "pass"}
                while topic not in names:
                    node.get_logger().info('waiting')
                    time.sleep(1.0)
        """)})
        assert len(found(tmp_path, "invariant-loop")) == count


class TestEnvironmentNumbers:
    def findings(self, tmp_path, expression):
        make_package(tmp_path, files={"demo/tools.py": plain_module(f"PORT = 11511 + {expression}")})
        return found(tmp_path, "environment-number")

    @pytest.mark.parametrize("expression", [
        "int(os.environ.get('ROS_DOMAIN_ID', 0))", "int(os.getenv('ROS_DOMAIN_ID', '0'))",
        "float(os.environ.get('RMW_TIMEOUT', 1.5))"])
    def test_number_from_a_ros_variable_with_a_default(self, tmp_path, expression):
        issue, = self.findings(tmp_path, expression)
        assert issue["severity"] == "warning" and issue["line"] == 4
        assert "set but empty" in issue["message"] and "raises ValueError" in issue["message"]
        assert " or " in issue["message"]

    @pytest.mark.parametrize("expression", [
        "int(os.environ.get('ROS_DOMAIN_ID') or 0)",
        "int(os.environ.get('ROS_DOMAIN_ID'))",
        "int(os.environ['ROS_DOMAIN_ID'])",
        "int(os.environ.get('PORT', 8080))",
        "int(os.environ.get(NAME, 0))",
        "int(os.environ.get('ROS_DOMAIN_ID', 0), 10)",
        "int(settings.get('ROS_DOMAIN_ID', 0))",
        "len(os.environ.get('ROS_DOMAIN_ID', ''))",
        "int(os.environ.get(*pair))",
    ])
    def test_what_handles_empty_or_is_not_this_pattern_is_silent(self, tmp_path, expression):
        assert self.findings(tmp_path, expression) == []


class TestImportNames:
    def workspace(self, tmp_path, importer, helpers="def scale(value):\n    return value\n\nLIMIT = 3\n", extra=None):
        files = {"demo/helpers.py": helpers, "demo/tools.py": importer}
        files.update(extra or {})
        make_package(tmp_path, files=files)
        return found(tmp_path, "import-name")

    def test_name_the_module_does_not_define(self, tmp_path):
        issue, = self.workspace(tmp_path, "from demo.helpers import scale, rescale\n")
        assert issue["severity"] == "error" and (issue["file"], issue["line"]) == ("demo/demo/tools.py", 1)
        assert "`from demo.helpers import rescale`: helpers.py defines no `rescale`" in issue["message"]
        assert "ImportError" in issue["message"]

    def test_relative_import(self, tmp_path):
        issue, = self.workspace(tmp_path, "from .helpers import rescale\n")
        assert "`from .helpers import rescale`" in issue["message"]

    def test_name_missing_from_a_package_init(self, tmp_path):
        issue, = self.workspace(tmp_path, "from demo import missing\n")
        assert "demo/__init__.py defines no `missing`" in issue["message"]

    def test_module_of_another_package_in_the_workspace(self, tmp_path):
        make_package(tmp_path, name="shared", files={"shared/units.py": "def to_si(value):\n    return value\n"})
        make_package(tmp_path, files={"demo/tools.py": "from shared.units import to_si, to_imperial\n"})
        issue, = found(tmp_path, "import-name")
        assert "units.py defines no `to_imperial`" in issue["message"]

    def test_module_on_the_python_path(self, tmp_path, monkeypatch):
        site = tmp_path / "opt" / "lib" / "python3.12" / "site-packages" / "launch_ros" / "substitutions"
        site.mkdir(parents=True)
        (site.parent / "__init__.py").write_text("")
        (site / "__init__.py").write_text("from .find_package import FindPackageShare\n")
        (site / "find_package.py").write_text("class FindPackageShare:\n    pass\n")
        monkeypatch.setenv("AMENT_PREFIX_PATH", str(tmp_path / "opt"))
        monkeypatch.delenv("PYTHONPATH", raising=False)
        make_package(tmp_path / "ws", files={
            "demo/tools.py": "from launch_ros.substitutions import FileContent, FindPackageShare\n"})
        issue, = found(tmp_path / "ws", "import-name")
        site_packages = tmp_path / "opt" / "lib" / "python3.12" / "site-packages"
        assert issue["severity"] == "warning"
        assert (f"substitutions/__init__.py of the installed launch_ros ({site_packages}) "
                "defines no `FileContent`") in issue["message"]
        assert "under that installation the import raises ImportError when this file is loaded" in issue["message"]
        assert "written for another release of launch_ros" in issue["message"]
        assert "more place" not in issue["message"]

    @pytest.mark.parametrize("importer", [
        "from demo.helpers import scale, LIMIT\n",
        "from demo.helpers import *\n",
        "from demo import helpers\n",
        "from demo import driver\n",
        "import demo.helpers\n",
        "from unknown_package.helpers import anything\n",
        "from os.path import nothing_here\n",
        "try:\n    from demo.helpers import rescale\nexcept ImportError:\n    rescale = None\n",
        "if True:\n    from demo.helpers import rescale\n",
        "from . import helpers\n",
    ])
    def test_what_exists_or_cannot_be_resolved_is_silent(self, tmp_path, importer):
        assert self.workspace(tmp_path, importer) == []

    @pytest.mark.parametrize("helpers", [
        "from .other import *\n",
        "def __getattr__(name):\n    return name\n",
        "globals()['rescale'] = 1\n",
        "import sys\nsys.modules[__name__].rescale = 1\n",
        "setattr(object, 'x', 1)\n",
        "def scale(:\n",
    ])
    def test_module_whose_names_cannot_be_read_is_silent(self, tmp_path, helpers):
        assert self.workspace(tmp_path, "from demo.helpers import rescale\n", helpers,
                              extra={"demo/other.py": "rescale = 1\n"}) == []

    @pytest.mark.parametrize("helpers", [
        "if True:\n    rescale = 1\n",
        "try:\n    import json as rescale\nexcept ImportError:\n    rescale = None\n",
        "for rescale in range(1):\n    pass\n",
        "with open(__file__) as rescale:\n    pass\n",
        "rescale: int = 1\n",
        "first, rescale = 1, 2\n",
        "class rescale:\n    pass\n",
        "async def rescale():\n    pass\n",
        "import numpy.linalg as rescale\n",
    ])
    def test_every_way_a_module_binds_a_name_counts(self, tmp_path, helpers):
        assert self.workspace(tmp_path, "from demo.helpers import rescale\n", helpers) == []

    @pytest.mark.parametrize("helpers", [
        "def setup():\n    global rescale\n    rescale = 1\n",
        "class Setup:\n    global rescale\n    rescale = 1\n",
        "def never_called():\n    global rescale\n",
        "if (rescale := 1):\n    pass\n",
        "values = [(rescale := v) for v in range(2)]\n",
        "match 1:\n    case rescale:\n        pass\n",
        "try:\n    pass\nexcept ValueError as rescale:\n    pass\n",
        pytest.param("try:\n    pass\nexcept* ValueError as rescale:\n    pass\n",
                     marks=pytest.mark.skipif(sys.version_info < (3, 11), reason="except* is Python 3.11+")),
        pytest.param("type rescale = int\n",
                     marks=pytest.mark.skipif(sys.version_info < (3, 12), reason="type is Python 3.12+")),
    ])
    def test_names_bound_by_global_walrus_match_except_and_type_count(self, tmp_path, helpers):
        assert self.workspace(tmp_path, "from demo.helpers import rescale\n", helpers) == []

    @pytest.mark.parametrize("helpers", [
        "exec('rescale = 1')\n", "def setup():\n    globals()['rescale'] = 1\n", "locals()['rescale'] = 1\n",
        "import sys\nsetattr(sys.modules[__name__], 'rescale', 1)\n",
        "import sys\nthis = sys.modules[__name__]\nthis.rescale = 1\n",
        "def export(namespace):\n    namespace['rescale'] = 1\n\n\nexport(globals())\n",
        "import sys\nvars(sys.modules[__name__]).update(rescale=1)\n",
        "NAMES = {1: 'scale'}\nmod_dict = globals()\nfor k, v in NAMES.items():\n    mod_dict['re' + v] = k\n",
        "import sys\n\n\ndef _export():\n    module = sys.modules[__name__]\n    setattr(module, 'rescale', 1)\n\n\n"
        "_export()\n",
        "def _export():\n    names = globals()\n    names['rescale'] = 1\n\n\n_export()\n",
        "import sys as _sys\nsetattr(_sys.modules[__name__], 'rescale', 1)\n",
        "import sys as _sys\n_sys.modules[__name__].rescale = 1\n",
        "update = globals().update\nupdate(rescale=1)\n",
        "def _export(names=globals()):\n    names['rescale'] = 1\n\n\n_export()\n",
        "import sys\n\n\nclass _Exporter:\n    target = sys.modules[__name__]\n\n\n"
        "setattr(_Exporter.target, 'rescale', 1)\n",
    ], ids=["exec", "globals-in-function", "locals", "setattr", "alias-attribute", "globals-argument", "vars-update",
            "globals-alias", "function-alias-setattr", "function-alias-item", "sys-as-setattr", "sys-as-attribute",
            "bound-update", "default-argument", "class-attribute-alias"])
    def test_module_whose_namespace_is_written_by_code_is_silent(self, tmp_path, helpers):
        assert self.workspace(tmp_path, "from demo.helpers import rescale\n", helpers) == []

    # No binding is followed: the namespace or the module stored, returned, put in a container or
    # handed on in any form counts as written, read only afterwards or not.
    @pytest.mark.parametrize("helpers", [
        "a = b = globals()\na['rescale'] = 1\n",
        "import sys\nthis, other = sys.modules[__name__], 1\nthis.rescale = 1\n",
        "(names := globals())['rescale'] = 1\n",
        "names: dict = globals()\nnames['rescale'] = 1\n",
        "globals().__ior__({'rescale': 1})\n",
        "for names in (globals(),):\n    names['rescale'] = 1\n",
        "class _Namespace:\n    def __enter__(self):\n        return globals()\n\n    def __exit__(self, *exc):\n"
        "        return False\n\n\nwith _Namespace() as names:\n    names['rescale'] = 1\n",
        "def _namespace():\n    return globals()\n\n\n_namespace()['rescale'] = 1\n",
        "SPACES = [globals()]\nSPACES[0]['rescale'] = 1\n",
        "class _Holder:\n    def __init__(self):\n        self.names = globals()\n\n    def put(self):\n"
        "        self.names['rescale'] = 1\n\n\n_Holder().put()\n",
        "names = globals() if True else {}\nnames['rescale'] = 1\n",
        "def _bind():\n    global names\n    names = globals()\n\n\n_bind()\nnames['rescale'] = 1\n",
        "import importlib\nthis = importlib.import_module(__name__)\nsetattr(this, 'rescale', 1)\n",
        "dict.update(globals(), rescale=1)\n",
        "import sys\nsys.modules[__name__].__setattr__('rescale', 1)\n",
        "import sys\nsys._getframe().f_globals['rescale'] = 1\n",
        "import sys\nthis = sys.modules[__name__]\nprint(this.__doc__)\n",
        "names = globals()\nscale = names.get('rescale')\n",
        "def scale():\n    names = globals()\n    return names.get('rescale')\n",
        "import typing\n\n\ndef hints(cls):\n    return typing.get_type_hints(cls, globals())\n",
        "def register(value):\n    from demo import helpers\n    setattr(helpers, 'rescale', value)\n",
        "import inspect\n\n\ndef export(function):\n    module = inspect.getmodule(function)\n"
        "    setattr(module, 're' + function.__name__, function)\n    return function\n\n\n"
        "@export\ndef scale(value):\n    return value\n",
        "import importlib\nthis = importlib.import_module('demo.helpers')\nsetattr(this, 'rescale', 1)\n",
        "from importlib import import_module\nthis = import_module('.helpers', __package__)\n"
        "this.__dict__['rescale'] = 1\n",
        "import builtins\nbuiltins.exec('rescale = 1')\n",
        "import importlib\n\n\ndef export(function):\n"
        "    names = importlib.import_module(function.__module__).__dict__\n"
        "    names['re' + function.__name__] = function\n    return function\n\n\n"
        "@export\ndef scale(value):\n    return value\n",
        "import importlib\n\n\nclass Registry:\n    def __init__(self, module_name):\n"
        "        self._names = importlib.import_module(module_name).__dict__\n\n    def add(self, name, value):\n"
        "        self._names[name] = value\n\n\nRegistry(__name__).add('rescale', 1)\n",
        "import importlib\nMODULES = {name: importlib.import_module(name) for name in ('demo.helpers',)}\n"
        "for name, module in MODULES.items():\n    setattr(module, 'rescale', 1)\n",
    ], ids=["chained", "tuple", "walrus", "annotated", "ior", "for-target", "with-target", "returned", "container",
            "self-attribute", "conditional", "global-from-function", "import-module-self", "unbound-dict-method",
            "dunder-setattr", "frame-globals", "stored-then-read", "alias-get", "function-alias-get",
            "handed-to-a-function", "own-dotted-name-in-function", "getmodule-decorator", "own-literal-name",
            "own-relative-name-dict", "builtins-exec", "computed-dict-decorator", "computed-dict-registry",
            "modules-looped"])
    def test_namespace_stored_returned_or_handed_on_is_silent(self, tmp_path, helpers):
        assert self.workspace(tmp_path, "from demo.helpers import rescale\n", helpers) == []

    @pytest.mark.parametrize("helpers", [
        "import importlib\n\n\ndef load(name):\n    return importlib.import_module(name)\n",
        "def setup():\n    rescale = 1\n", "values = [rescale for rescale in range(2)]\n",
        "class A:\n    def __init__(self):\n        setattr(self, 'rescale', 1)\n",
        "# globals()['rescale'] = 1\n", "text = u'rescale'\n", "class A:\n    pass\n\n\nA.rescale = 1\n",
        "print(rescale=1)\n", "rescale: int\n",
        "import sys\nscale = getattr(sys.modules[__name__], 'rescale', None)\n",
        "import logging\nlogger = logging.getLogger(__name__)\n", "print(globals())\n",
        "import argparse\nimport json\nargs = argparse.Namespace(a=1)\ntext = json.dumps(vars(args))\n",
        "class C:\n    pass\n\n\nobj = C()\nsetattr(obj, 'rescale', 1)\n",
        "def scale():\n    names = vars()\n    names['rescale'] = 1\n",
        # Read where it stands: an item, a method that reads, `in`, iteration, ** and a copy.
        "if 'rescale' in globals():\n    pass\n", "import sys\nLOADED = __name__ in sys.modules\n",
        "import sys\nscale = sys.modules[__name__].__dict__.get('rescale')\n",
        "for _name, _value in list(globals().items()):\n    pass\n", "TEXT = '{__name__}'.format(**globals())\n",
        "class Bag:\n    def put(self, key, value):\n        self.__dict__[key] = value\n",
        # Module-level vars() and locals() count only when written on the spot.
        "import json\nTEXT = json.dumps(vars(), default=str)\n", "import logging\nlogging.debug('%s', locals())\n",
        "def show(names=vars()):\n    return names\n", "NAME = 'x'\nTEXT = '{NAME}'.format_map(vars())\n",
    ])
    def test_name_bound_elsewhere_or_only_written_about_is_still_reported(self, tmp_path, helpers):
        issue, = self.workspace(tmp_path, "from demo.helpers import rescale\n", helpers)
        assert "helpers.py defines no `rescale`" in issue["message"]

    # Attributes every module object has (Python data model, "Modules"), whatever its source binds.
    @pytest.mark.parametrize("helpers", [
        "def scale():\n    pass\n", "class A:\n    def put(self, key, value):\n        setattr(self, key, value)\n",
    ], ids=["plain", "setattr"])
    def test_attribute_every_module_has_is_not_missing(self, tmp_path, helpers):
        names = ("__doc__ as TEXT, __name__, __file__, __package__, __spec__, __loader__, __cached__, __dict__, "
                 "__annotations__, __builtins__")
        assert self.workspace(tmp_path, f"from demo.helpers import {names}\nfrom demo import __path__\n",
                              helpers) == []

    def test_name_with_underscores_a_module_does_not_have_is_reported(self, tmp_path):
        issues = self.workspace(tmp_path, "from demo.helpers import __version__\nfrom demo.helpers import __path__\n")
        assert ["defines no `__version__`" in issues[0]["message"], "defines no `__path__`" in issues[1]["message"],
                len(issues)] == [True, True, 2]

    def test_two_modules_of_the_same_name_are_not_decided(self, tmp_path):
        make_package(tmp_path, name="shared", files={"common/units.py": "A = 1\n"})
        make_package(tmp_path, name="other", files={"common/units.py": "B = 1\n"})
        make_package(tmp_path, files={"demo/tools.py": "from common.units import C\n"})
        assert found(tmp_path, "import-name") == []

    def test_test_code_is_not_read(self, tmp_path):
        make_package(tmp_path, files={"demo/helpers.py": "A = 1\n",
                                      "test/test_tools.py": "from demo.helpers import B\n"})
        assert found(tmp_path, "import-name") == []


class TestImportShadowing:
    def test_data_directory_named_like_an_installed_module_is_not_that_module(self, tmp_path):
        # launch/__init__.py in a package is not the module `launch`.
        make_package(tmp_path, installed=("launch",), files={
            "launch/__init__.py": "", "launch/demo.launch.py": LAUNCH,
            "config/__init__.py": "", "demo/tools.py": "from config import settings\nfrom launch import Thing\n"})
        assert found(tmp_path, "import-name") == []

    def test_installed_module_is_read_past_a_data_directory_of_its_name(self, tmp_path, monkeypatch):
        site = tmp_path / "opt" / "lib" / "python3.12" / "site-packages" / "launch"
        site.mkdir(parents=True)
        (site / "__init__.py").write_text("class LaunchDescription:\n    pass\n")
        monkeypatch.setenv("AMENT_PREFIX_PATH", str(tmp_path / "opt"))
        make_package(tmp_path / "ws", installed=("launch",), files={
            "launch/__init__.py": "Thing = 1\n", "launch/demo.launch.py": LAUNCH,
            "demo/tools.py": "from launch import LaunchDescription\nfrom launch import Thing\n"})
        issue, = found(tmp_path / "ws", "import-name")
        assert "`Thing`" in issue["message"]

    def test_compiled_or_namespace_module_is_not_read(self, tmp_path, monkeypatch):
        site = tmp_path / "opt" / "lib" / "python3.12" / "site-packages"
        (site / "fastlib").mkdir(parents=True)
        (site / "native.cpython-312-x86_64-linux-gnu.so").write_bytes(b"")
        (site / "typed.pyi").write_text("def f() -> None: ...\n")
        monkeypatch.setenv("AMENT_PREFIX_PATH", str(tmp_path / "opt"))
        monkeypatch.setenv("PYTHONPATH", str(tmp_path / "missing"))
        make_package(tmp_path / "ws", files={
            "demo/tools.py": "from fastlib import a\nfrom native import b\nfrom typed import c\n"})
        assert found(tmp_path / "ws", "import-name") == []


class TestImportOfAMissingModule:
    def site(self, tmp_path, monkeypatch):
        package = tmp_path / "opt" / "lib" / "python3.12" / "site-packages" / "rclpy"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("from rclpy.node import Node\n")
        (package / "executors.py").write_text("class ExternalShutdownException(Exception):\n    pass\n")
        (package / "node.py").write_text("class Node:\n    pass\n")
        monkeypatch.setenv("AMENT_PREFIX_PATH", str(tmp_path / "opt"))
        monkeypatch.delenv("PYTHONPATH", raising=False)
        return package

    def test_submodule_the_package_does_not_have(self, tmp_path, monkeypatch):
        self.site(tmp_path, monkeypatch)
        make_package(tmp_path / "ws", files={
            "demo/tools.py": "from rclpy.executor import ExternalShutdownException\n"})
        issue, = found(tmp_path / "ws", "import-name")
        assert issue["severity"] == "warning"
        assert "`from rclpy.executor import ...`: the installed rclpy (" in issue["message"]
        assert ") has no module `executor`; under" in issue["message"]
        assert "ModuleNotFoundError when this file is loaded" in issue["message"]

    def test_submodule_a_workspace_package_does_not_have(self, tmp_path):
        make_package(tmp_path, name="shared", files={"shared/units.py": "A = 1\n"})
        make_package(tmp_path, files={"demo/tools.py": "from shared.scales import A\n"})
        issue, = found(tmp_path, "import-name")
        assert issue["severity"] == "error"
        assert "the package shared has no module `scales`; the import raises ModuleNotFoundError" in (
            issue["message"])
        assert "installed" not in issue["message"]

    @pytest.mark.parametrize("importer", [
        "from rclpy.executors import ExternalShutdownException\n",
        "from rclpy.node import Node\n",
        "from rclpy.missing.deeper import X\n",
        "from unknown.executor import X\n",
    ])
    def test_existing_or_unresolvable_module_is_silent(self, tmp_path, monkeypatch, importer):
        self.site(tmp_path, monkeypatch)
        make_package(tmp_path / "ws", files={"demo/tools.py": importer})
        assert found(tmp_path / "ws", "import-name") == []

    @pytest.mark.parametrize("change", ["compiled", "dynamic", "bound by the package"])
    def test_what_may_exist_without_a_source_file_is_silent(self, tmp_path, monkeypatch, change):
        package = self.site(tmp_path, monkeypatch)
        if change == "compiled":
            (package / "executor.cpython-312-x86_64-linux-gnu.so").write_bytes(b"")
        elif change == "dynamic":
            (package / "__init__.py").write_text("def __getattr__(name):\n    return name\n")
        else:
            (package / "__init__.py").write_text("from rclpy import executors as executor\n")
        make_package(tmp_path / "ws", files={"demo/tools.py": "from rclpy.executor import X\n"})
        assert found(tmp_path / "ws", "import-name") == []

    def test_without_an_installed_distribution_nothing_is_said(self, tmp_path, monkeypatch):
        monkeypatch.delenv("AMENT_PREFIX_PATH", raising=False)
        monkeypatch.delenv("PYTHONPATH", raising=False)
        make_package(tmp_path, files={"demo/tools.py": "from rclpy.executor import X\n"})
        assert found(tmp_path, "import-name") == []


class TestPathsThatCannotBeLookedUp:
    """Path.is_file() and the like raise in both cases up to Python 3.13 and say "no" in both from 3.14 on."""

    LONG = "a" * 300
    NO_QOS = NODE.replace("self.create_publisher(String, 'status', 10)", "self.create_publisher(String, 'status')")

    @pytest.mark.parametrize("line,reported", [
        ("from {long} import x", None), ("from demo.{long} import x", "has no module"),
        ("from demo.{long}.inner import x", None), ("from .{long} import x", "has no module"), ("import {long}", None),
        ("import demo.{long}", None), ("from demo.other import {long}", "defines no"),
        ("from demo import {long}", "defines no"),
    ])
    def test_a_name_longer_than_a_file_name_does_not_stop_the_check(self, tmp_path, line, reported):
        make_package(tmp_path, files={
            "demo/other.py": "y = 1\n", "demo/driver.py": line.format(long=self.LONG) + "\n" + self.NO_QOS})
        issues = {issue["check"]: issue["message"] for issue in found(tmp_path) if issue["severity"] == "error"}
        assert "without a QoS profile" in issues.pop("missing-qos")
        assert set(issues) == ({"import-name"} if reported else set())
        assert (reported or "") in issues.get("import-name", "")

    @pytest.mark.parametrize("root", [False, True], ids=["inside", "whole-name"])
    def test_a_console_script_of_such_a_module_does_not_exist(self, tmp_path, root):
        module = self.LONG if root else f"demo.{self.LONG}"
        make_package(tmp_path, scripts={"driver": "demo.driver:main", "late": f"{module}:main"})
        messages = [issue["message"] for issue in found(tmp_path, "entry-point")]
        assert len(messages) == (0 if root else 1)
        assert all("which does not exist in this package" in message for message in messages)

    @staticmethod
    def closed_package(tmp_path):
        return make_package(
            tmp_path, scripts={"driver": "demo.driver:main", "inner": "demo.closed.inner:main"}, files={
                "demo/driver.py": "from demo.closed import x\nfrom demo.closed.inner import y\n"
                                  + TestPathsThatCannotBeLookedUp.NO_QOS,
                "demo/closed/__init__.py": "x = 1\n", "demo/closed/inner.py": "def main():\n    pass\n\n\ny = 1\n"})

    def test_what_a_closed_directory_holds_is_left_open(self, tmp_path, monkeypatch):
        closed = self.closed_package(tmp_path) / "demo" / "closed"

        def refusing(function):
            def look(path=".", *args, **options):
                if isinstance(path, (str, Path)) and closed in Path(path).parents:
                    raise PermissionError(errno.EACCES, "Permission denied", str(path))
                return function(path, *args, **options)
            return look

        for name in ("stat", "lstat"):
            monkeypatch.setattr(checks.os, name, refusing(getattr(checks.os, name)))
        errors = [issue["check"] for issue in found(tmp_path) if issue["severity"] == "error"]
        assert errors == ["missing-qos"]

    @pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root reads every directory")
    @pytest.mark.parametrize("mode", [0o000, 0o600], ids=["not-listed", "listed"])
    def test_a_closed_directory_is_named_as_unread(self, tmp_path, mode):
        closed = self.closed_package(tmp_path) / "demo" / "closed"
        closed.chmod(mode)
        try:
            issues, skipped, _packages = checks.check_workspace(tmp_path)
        finally:
            closed.chmod(0o755)
        assert [issue["check"] for issue in issues if issue["severity"] == "error"] == ["missing-qos"]
        assert "demo/demo/closed" in str(skipped) and "Permission denied" in str(skipped)

    def installed(self, tmp_path, monkeypatch, *before):
        """A node that imports a name its std_msgs does not have; *before*: search path entries ahead of it."""
        site = tmp_path / "opt" / "lib" / "python3.12" / "site-packages"
        (site / "std_msgs" / "msg").mkdir(parents=True)
        (site / "std_msgs" / "__init__.py").write_text("")
        (site / "std_msgs" / "msg" / "__init__.py").write_text("class String:\n    pass\n")
        monkeypatch.setenv("AMENT_PREFIX_PATH", os.pathsep.join([*map(str, before), str(tmp_path / "opt")]))
        make_package(tmp_path / "ws", files={"demo/tools.py": "from std_msgs.msg import Strin\n"})
        return tmp_path / "ws"

    def test_a_path_argument_that_is_a_link_to_itself(self, tmp_path):
        loop = tmp_path / "loop"
        loop.symlink_to(loop.name)
        result = subprocess.run([sys.executable, str(ROOT / "scripts" / "workspace_checks.py"), str(loop)],
                                capture_output=True, text=True)
        assert result.returncode == 2 and "Traceback" not in result.stderr, result.stderr
        result = subprocess.run([sys.executable, str(ROOT / "scripts" / "skill_workspace_hook.py")], input="{}",
                                env={**os.environ, "SKILL_WORKSPACE": str(loop)}, capture_output=True, text=True)
        assert result.returncode == 0 and isinstance(json.loads(result.stdout), dict), result.stderr

    def test_a_prefix_longer_than_a_file_name_is_passed_over(self, tmp_path, monkeypatch):
        issue, = found(self.installed(tmp_path, monkeypatch, tmp_path / self.LONG / "ws"), "import-name")
        assert "Strin" in issue["message"]

    @pytest.mark.parametrize("variable", ["AMENT_PREFIX_PATH", "PYTHONPATH"])
    def test_a_closed_search_path_entry_is_passed_over(self, tmp_path, monkeypatch, variable):
        closed = tmp_path / "closed"
        site = closed / "lib/python3.12/site-packages" if variable == "AMENT_PREFIX_PATH" else closed
        (site / "std_msgs" / "msg").mkdir(parents=True)
        workspace = self.installed(tmp_path, monkeypatch, *[closed] if variable == "AMENT_PREFIX_PATH" else [])
        if variable == "PYTHONPATH":
            monkeypatch.setenv("PYTHONPATH", str(closed))
        look, access = os.stat, os.access
        monkeypatch.setattr(checks.os, "access", lambda path, *args, **options: (
            Path(path) != closed and closed not in Path(path).parents and access(path, *args, **options)))

        def refusing(path, *args, **options):
            if isinstance(path, (str, Path)) and closed in Path(path).parents:
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
            return look(path, *args, **options)

        monkeypatch.setattr(checks.os, "stat", refusing)
        issues, skipped, _packages = checks.check_workspace(workspace)
        assert [issue["check"] for issue in issues] == ["import-name"] and not skipped


class TestInstalledRelease:
    """A module read from an installed distribution may be of another release than the code."""

    def site(self, tmp_path, monkeypatch, version="0.38.2"):
        prefix = tmp_path / "opt" / "ros" / "kilted"
        package = prefix / "lib" / "python3.12" / "site-packages" / "ros2cli"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("")
        (package / "helpers.py").write_text("def wait_for(seconds):\n    return seconds\n")
        if version:
            (prefix / "share" / "ros2cli").mkdir(parents=True)
            (prefix / "share" / "ros2cli" / "package.xml").write_text(
                f"<package><name>ros2cli</name><version>{version}</version></package>")
        monkeypatch.setenv("AMENT_PREFIX_PATH", str(prefix))
        return prefix

    def test_release_and_prefix_are_named(self, tmp_path, monkeypatch):
        prefix = self.site(tmp_path, monkeypatch)
        make_package(tmp_path / "ws", files={"demo/tools.py": "from ros2cli.helpers import interactive_select\n"})
        issue, = found(tmp_path / "ws", "import-name")
        assert issue["severity"] == "warning"
        assert f"helpers.py of the installed ros2cli 0.38.2 ({prefix}) defines no `interactive_select`" in (
            issue["message"])
        assert "it is the installation that differs, not this file" in issue["message"]

    def test_one_finding_for_a_package_that_repeats_the_import(self, tmp_path, monkeypatch):
        self.site(tmp_path, monkeypatch)
        make_package(tmp_path / "ws", files={
            "demo/first.py": "from ros2cli.qos import profile\n\n\ndef later():\n"
                             "    from ros2cli.qos import depth\n    return depth\n",
            "demo/second.py": "def call():\n    from ros2cli.qos import profile\n    return profile\n",
            "demo/third.py": "from ros2cli.helpers import interactive_select\n"})
        issues = found(tmp_path / "ws", "import-name")
        assert [(issue["file"], issue["line"]) for issue in issues] == [
            ("demo/demo/first.py", 1), ("demo/demo/third.py", 1)]
        assert "the installed ros2cli 0.38.2 (" in issues[0]["message"]
        assert ") has no module `qos`; under" in issues[0]["message"]
        assert issues[0]["message"].endswith("The same import is in 2 more places of this package.")
        assert "more place" not in issues[1]["message"]

    def test_each_package_says_it_once(self, tmp_path, monkeypatch):
        self.site(tmp_path, monkeypatch)
        for name in ("first", "second"):
            make_package(tmp_path / "ws", name=name, files={
                f"{name}/a.py": "from ros2cli.qos import profile\n",
                f"{name}/b.py": "from ros2cli.qos import profile\n"})
        issues = found(tmp_path / "ws", "import-name")
        assert [issue["file"] for issue in issues] == ["first/first/a.py", "second/second/a.py"]
        assert all(issue["message"].endswith("1 more place of this package.") for issue in issues)

    def test_import_inside_a_function_fails_when_the_line_runs(self, tmp_path, monkeypatch):
        self.site(tmp_path, monkeypatch)
        make_package(tmp_path / "ws", files={
            "demo/tools.py": "def call():\n    from ros2cli.helpers import interactive_select\n"
                             "    return interactive_select\n",
            "demo/helpers.py": "A = 1\n",
            "demo/other.py": "def call():\n    from demo.helpers import B\n    return B\n"})
        installed, local = sorted(found(tmp_path / "ws", "import-name"), key=lambda issue: issue["severity"],
                                  reverse=True)
        assert "raises ImportError when this line runs" in installed["message"]
        assert local["severity"] == "error" and local["message"].endswith(
            "helpers.py defines no `B`; the import raises ImportError when this line runs.")

    def test_without_a_manifest_the_directory_is_named(self, tmp_path, monkeypatch):
        prefix = self.site(tmp_path, monkeypatch, version=None)
        make_package(tmp_path / "ws", files={"demo/tools.py": "from ros2cli.helpers import interactive_select\n"})
        issue, = found(tmp_path / "ws", "import-name")
        assert f"the installed ros2cli ({prefix / 'lib' / 'python3.12' / 'site-packages'})" in issue["message"]

    def test_module_missing_from_a_subpackage_names_the_subpackage(self, tmp_path, monkeypatch):
        prefix = self.site(tmp_path, monkeypatch)
        verb = prefix / "lib" / "python3.12" / "site-packages" / "ros2cli" / "verb"
        verb.mkdir()
        (verb / "__init__.py").write_text("")
        make_package(tmp_path / "ws", files={"demo/tools.py": "from ros2cli.verb.daemon import Start\n"})
        issue, = found(tmp_path / "ws", "import-name")
        assert f"the installed ros2cli 0.38.2 ({prefix}) has no module `daemon` in ros2cli.verb; under" in (
            issue["message"])

    def test_name_the_installed_module_defines_is_silent(self, tmp_path, monkeypatch):
        self.site(tmp_path, monkeypatch)
        make_package(tmp_path / "ws", files={"demo/tools.py": "from ros2cli.helpers import wait_for\n"})
        assert found(tmp_path / "ws", "import-name") == []


class TestDefinedElsewhere:
    """A name missing from a module is looked up in the module of the same path of another package in use."""

    def site(self, tmp_path, monkeypatch, extra=None):
        prefix = tmp_path / "opt" / "ros" / "kilted"
        site = prefix / "lib" / "python3.12" / "site-packages"
        files = {
            "launch/__init__.py": "from .launch_description import LaunchDescription\n",
            "launch/launch_description.py": "class LaunchDescription:\n    pass\n",
            "launch/actions/__init__.py": "from .timer import TimerAction\n",
            "launch/actions/timer.py": "class TimerAction:\n    pass\n",
            "launch/substitutions/__init__.py": "from .file_content import FileContent\n",
            "launch/substitutions/file_content.py": "class FileContent:\n    pass\n",
            "launch_ros/__init__.py": "",
            "launch_ros/actions/__init__.py": "from .node import Node\n",
            "launch_ros/actions/node.py": "class Node:\n    pass\n",
            "launch_ros/substitutions/__init__.py": "from .find_package import FindPackageShare\n",
            "launch_ros/substitutions/find_package.py": "class FindPackageShare:\n    pass\n",
            "opaque/__init__.py": "",
            "opaque/substitutions.py": "def __getattr__(name):\n    return name\n",
            "alpha/__init__.py": "",
            "alpha/substitutions.py": "from launch_ros.substitutions import FileContent as Content, FileContent\n",
        }
        for relative, text in {**files, **(extra or {})}.items():
            (site / relative).parent.mkdir(parents=True, exist_ok=True)
            (site / relative).write_text(text)
        for name, version in (("launch", "3.8.10"), ("launch_ros", "0.28.7")):
            (prefix / "share" / name).mkdir(parents=True)
            (prefix / "share" / name / "package.xml").write_text(
                f"<package><name>{name}</name><version>{version}</version></package>")
        monkeypatch.setenv("AMENT_PREFIX_PATH", str(prefix))
        monkeypatch.delenv("PYTHONPATH", raising=False)
        return prefix

    def finding(self, tmp_path, source, depends=("rclpy",)):
        make_package(tmp_path / "ws", depends=depends, files={"launch/bringup.launch.py": source})
        return found(tmp_path / "ws", "import-name")

    def test_same_module_of_a_package_the_file_imports(self, tmp_path, monkeypatch):
        prefix = self.site(tmp_path, monkeypatch)
        issue, = self.finding(tmp_path, "from launch import LaunchDescription\n"
                                        "from launch_ros.substitutions import FileContent, FindPackageShare\n")
        assert issue["severity"] == "warning" and issue["line"] == 2
        assert f"of the installed launch_ros 0.28.7 ({prefix}) defines no `FileContent`" in issue["message"]
        assert issue["message"].endswith(
            f"`launch.substitutions` of the installed launch 3.8.10 ({prefix}) defines `FileContent`: unless this "
            "code is written for a release of launch_ros that has the name, import it from there.")
        assert "Either the name is wrong here" not in issue["message"]

    @pytest.mark.parametrize("header", ["import launch\n", "import launch.actions as actions\n"])
    def test_package_imported_as_a_module(self, tmp_path, monkeypatch, header):
        self.site(tmp_path, monkeypatch)
        issue, = self.finding(tmp_path, header + "from launch_ros.substitutions import FileContent\n")
        assert "`launch.substitutions` of the installed launch 3.8.10" in issue["message"]

    def test_package_that_is_declared_but_not_imported(self, tmp_path, monkeypatch):
        prefix = self.site(tmp_path, monkeypatch)
        issue, = self.finding(tmp_path, "from launch.actions import Node, TimerAction\n",
                              depends=("launch", "launch_ros"))
        assert "actions/__init__.py of the installed launch 3.8.10" in issue["message"]
        assert f"`launch_ros.actions` of the installed launch_ros 0.28.7 ({prefix}) defines `Node`" in issue["message"]

    def test_name_at_the_top_of_another_package(self, tmp_path, monkeypatch):
        self.site(tmp_path, monkeypatch)
        issue, = self.finding(tmp_path, "import launch\nfrom launch_ros import LaunchDescription\n")
        assert "`launch` of the installed launch 3.8.10" in issue["message"]
        assert "defines `LaunchDescription`: unless" in issue["message"]

    def test_module_of_the_workspace(self, tmp_path):
        make_package(tmp_path, name="shared", files={"shared/units.py": "LIMIT = 3\n"})
        make_package(tmp_path, name="common", files={"common/units.py": "def to_si(value):\n    return value\n"})
        make_package(tmp_path, files={"demo/tools.py": "import common\nfrom shared.units import to_si\n"})
        issue, = found(tmp_path, "import-name")
        assert issue["severity"] == "error"
        assert issue["message"].endswith("the import raises ImportError when this file is loaded. "
                                         "`common.units` of this workspace defines `to_si`.")

    def test_module_that_takes_the_name_from_the_same_place_is_passed_over(self, tmp_path, monkeypatch):
        self.site(tmp_path, monkeypatch)
        issue, = self.finding(tmp_path, "import alpha\nimport launch\n"
                                        "from launch_ros.substitutions import FileContent\n")
        assert "`launch.substitutions` of the installed launch 3.8.10" in issue["message"]
        assert "alpha" not in issue["message"]

    @pytest.mark.parametrize("body", [
        "class FileContent:\n    pass\n",
        "def FileContent(path):\n    return path\n",
        "import os\n\nFileContent = os.path.basename\n",
        "FileContent: type = str\n",
        "from launch.substitutions import FileContent\n",
        "import launch.substitutions as FileContent\n",
        "class FileContent:\n    pass\n\n\ndel FileContent\nFileContent = str\n",
    ])
    def test_name_bound_at_the_top_of_the_module_whatever_runs(self, tmp_path, monkeypatch, body):
        self.site(tmp_path, monkeypatch, extra={"other/__init__.py": "", "other/substitutions.py": body})
        issue, = self.finding(tmp_path, "import other\nfrom launch_ros.substitutions import FileContent\n")
        assert "`other.substitutions` of the installed other (" in issue["message"]
        assert "defines `FileContent`: unless this code" in issue["message"]

    @pytest.mark.parametrize("body", [
        # bound for a type checker only: the import fails when the program runs
        "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from launch.substitutions import FileContent\n",
        "try:\n    from launch.substitutions import FileContent\nexcept ImportError:\n    pass\n",
        "for FileContent in ():\n    pass\n",
        "def build():\n    class FileContent:\n        pass\n    return FileContent\n",
        "class FileContent:\n    pass\n\n\ndel FileContent\n",
        "FileContent: type\n",
        "from .content import *\n",
    ])
    def test_name_that_need_not_exist_after_import_is_not_named(self, tmp_path, monkeypatch, body):
        self.site(tmp_path, monkeypatch, extra={"other/__init__.py": "", "other/substitutions.py": body,
                                                "other/content.py": "class FileContent:\n    pass\n"})
        issue, = self.finding(tmp_path, "import other\nfrom launch_ros.substitutions import FileContent\n")
        assert "other.substitutions" not in issue["message"]
        assert "Either the name is wrong here or this code is written for another release" in issue["message"]

    def test_two_modules_that_define_the_name_are_both_named(self, tmp_path, monkeypatch):
        prefix = self.site(tmp_path, monkeypatch, extra={
            "other/__init__.py": "", "other/substitutions.py": "class FileContent:\n    pass\n"})
        issue, = self.finding(tmp_path, "import launch\nimport other\n"
                                        "from launch_ros.substitutions import FileContent\n")
        site = prefix / "lib" / "python3.12" / "site-packages"
        assert issue["message"].endswith(
            f"`launch.substitutions` of the installed launch 3.8.10 ({prefix}) and `other.substitutions` of the "
            f"installed other ({site}) each define `FileContent`: unless this code is written for a release of "
            "launch_ros that has the name, import it from the one of them that is meant.")

    def test_three_modules_of_the_workspace(self, tmp_path):
        for name in ("alpha", "beta", "gamma"):
            make_package(tmp_path, name=name, files={f"{name}/units.py": "def to_si(value):\n    return value\n"})
        make_package(tmp_path, name="shared", files={"shared/units.py": "LIMIT = 3\n"})
        make_package(tmp_path, depends=("alpha", "beta", "gamma"),
                     files={"demo/tools.py": "from shared.units import to_si\n"})
        issue, = found(tmp_path, "import-name")
        assert issue["message"].endswith("`alpha.units` of this workspace, `beta.units` of this workspace and "
                                         "`gamma.units` of this workspace each define `to_si`.")

    @pytest.mark.parametrize("first, second", [
        ("", "import launch\n"),
        ("import launch\n", ""),
    ])
    def test_one_finding_takes_the_place_from_any_file_of_the_package(self, tmp_path, monkeypatch, first, second):
        self.site(tmp_path, monkeypatch)
        wrong = "from launch_ros.substitutions import FileContent\n"
        make_package(tmp_path / "ws", depends=("rclpy",), files={
            "launch/a.launch.py": first + wrong, "launch/b.launch.py": second + wrong})
        issue, = found(tmp_path / "ws", "import-name")
        assert issue["file"] == "demo/launch/a.launch.py"
        assert "`launch.substitutions` of the installed launch 3.8.10" in issue["message"]
        assert "Either the name is wrong here" not in issue["message"]
        assert issue["message"].endswith("import it from there. The same import is in 1 more place of this package.")

    def test_places_of_several_files_are_put_together(self, tmp_path, monkeypatch):
        self.site(tmp_path, monkeypatch, extra={
            "other/__init__.py": "", "other/substitutions.py": "class FileContent:\n    pass\n"})
        wrong = "from launch_ros.substitutions import FileContent\n"
        make_package(tmp_path / "ws", depends=("rclpy",), files={
            "launch/a.launch.py": "import other\n" + wrong, "launch/b.launch.py": "import launch\n" + wrong,
            "launch/c.launch.py": "import launch\n" + wrong})
        issue, = found(tmp_path / "ws", "import-name")
        assert "`launch.substitutions` of the installed launch 3.8.10" in issue["message"]
        assert "and `other.substitutions` of the installed other" in issue["message"]
        assert issue["message"].endswith("The same import is in 2 more places of this package.")

    def test_corrected_import_is_silent(self, tmp_path, monkeypatch):
        self.site(tmp_path, monkeypatch)
        assert self.finding(tmp_path, "from launch import LaunchDescription\n"
                                      "from launch.substitutions import FileContent\n"
                                      "from launch_ros.actions import Node\n"
                                      "from launch_ros.substitutions import FindPackageShare\n") == []

    @pytest.mark.parametrize("source, depends", [
        # no package in use defines the name
        ("from launch import LaunchDescription\nfrom launch_ros.substitutions import Missing\n", ("rclpy",)),
        # launch defines it, but this package neither imports nor declares launch
        ("from launch_ros.substitutions import FileContent\n", ("rclpy",)),
        # the module of the same path cannot be read off its file
        ("import opaque\nfrom launch_ros.substitutions import FileContent\n", ("rclpy",)),
        # the module of the same path has the name only by importing it from the module that lacks it
        ("import alpha\nfrom launch_ros.substitutions import FileContent\n", ("rclpy",)),
    ])
    def test_what_is_not_read_elsewhere_keeps_both_possibilities(self, tmp_path, monkeypatch, source, depends):
        self.site(tmp_path, monkeypatch)
        issue, = self.finding(tmp_path, source, depends)
        assert "import it from there" not in issue["message"]
        assert "Either the name is wrong here or this code is written for another release of launch_ros" in (
            issue["message"])


class TestWorkspaceBeforeInstallation:
    """Packages of an overlay override those of the underlay."""

    def site(self, tmp_path, monkeypatch, files):
        packages = tmp_path / "opt" / "lib" / "python3.12" / "site-packages"
        for name, text in files.items():
            (packages / name).parent.mkdir(parents=True, exist_ok=True)
            (packages / name).write_text(text)
        monkeypatch.setenv("AMENT_PREFIX_PATH", str(tmp_path / "opt"))

    def test_module_is_read_from_the_workspace_copy(self, tmp_path, monkeypatch):
        self.site(tmp_path, monkeypatch, {"shared/__init__.py": "", "shared/units.py": "OLD = 1\n"})
        make_package(tmp_path / "ws", name="shared", files={"shared/units.py": "NEW = 1\n"})
        make_package(tmp_path / "ws", files={"demo/tools.py": "from shared.units import NEW, OLD\n"})
        issue, = found(tmp_path / "ws", "import-name")
        assert issue["severity"] == "error" and "units.py defines no `OLD`" in issue["message"]
        assert "installed" not in issue["message"]

    def test_name_only_the_workspace_copy_has_is_silent(self, tmp_path, monkeypatch):
        self.site(tmp_path, monkeypatch, {"shared/__init__.py": "", "shared/units.py": "OLD = 1\n"})
        make_package(tmp_path / "ws", name="shared", files={"shared/units.py": "NEW = 1\n"})
        make_package(tmp_path / "ws", files={"demo/tools.py": "from shared.units import NEW\n"})
        assert found(tmp_path / "ws", "import-name") == []

    @pytest.mark.parametrize("layout", ["generated", "python", "src"])
    def test_workspace_package_without_readable_python_is_not_judged_by_the_installation(
            self, tmp_path, monkeypatch, layout):
        # Interfaces are generated at build time; ament_cmake packages keep Python under python/ or src/.
        self.site(tmp_path, monkeypatch, {
            "demo_interfaces/__init__.py": "", "demo_interfaces/action/__init__.py": "from ._old import Old\n",
            "demo_interfaces/action/_old.py": "class Old:\n    pass\n"})
        root = tmp_path / "ws" / ("demo_interfaces" if layout == "generated" else "bindings")
        (root / "action").mkdir(parents=True)
        (root / "package.xml").write_text(
            f"<package><name>{root.name}</name><export><build_type>ament_cmake</build_type></export></package>")
        if layout != "generated":
            (root / layout / "demo_interfaces").mkdir(parents=True)
        make_package(tmp_path / "ws", files={
            "demo/tools.py": "from demo_interfaces.action import New\nfrom demo_interfaces.action._new import New\n"})
        assert found(tmp_path / "ws", "import-name") == []

    def test_interface_of_a_workspace_package_is_not_read_from_the_installation(self, tmp_path, monkeypatch):
        share = tmp_path / "opt" / "share" / "demo_interfaces"
        (share / "srv").mkdir(parents=True)
        (share / "srv" / "AddTwo.srv").write_text("int64 a\n---\nint64 old_sum\n")
        monkeypatch.setenv("AMENT_PREFIX_PATH", str(tmp_path / "opt"))
        # The workspace package keeps its definitions where they are not found from its root.
        root = tmp_path / "ws" / "demo_interfaces"
        (root / "interfaces" / "srv").mkdir(parents=True)
        (root / "package.xml").write_text("<package><name>demo_interfaces</name></package>")
        make_package(tmp_path / "ws", depends=("rclpy", "std_msgs", "demo_interfaces"), files={
            "demo/driver.py": SERVICE_NODE.format(service_body="response.sum = request.a", message_body="pass")})
        assert found(tmp_path / "ws", "interface-field") == []


class TestThirdPartyDependencies:
    def findings(self, tmp_path, imports, depends=("rclpy", "std_msgs"), **options):
        make_package(tmp_path, depends=depends, files={"demo/tools.py": imports}, **options)
        return found(tmp_path, "dependencies")

    def test_module_whose_rosdep_key_is_not_declared(self, tmp_path):
        issue, = self.findings(tmp_path, "import serial\nfrom cv2 import imread\n")
        assert issue["severity"] == "warning" and issue["file"] == "demo/package.xml"
        assert "imports cv2 (rosdep key python3-opencv), serial (rosdep key python3-serial)" in issue["message"]
        assert "declares no dependency that provides them" in issue["message"]

    @pytest.mark.parametrize("imports,depends", [
        ("import serial\n", ("rclpy", "std_msgs", "python3-serial")),
        ("import cv2\n", ("rclpy", "std_msgs", "cv_bridge")),
        ("import cv2\n", ("rclpy", "std_msgs", "libopencv-dev")),
        ("from PIL import Image\n", ("rclpy", "std_msgs", "python3-pil")),
        ("import sklearn\n", ("rclpy", "std_msgs", "python3-scikit-learn")),
        ("import serial\n", ("rclpy", "std_msgs", "python3-serial-pip")),
        ("import serial\n", ("rclpy", "std_msgs", "pyserial")),
        ("import serial\n", ("rclpy", "std_msgs", "python-serial")),
        ("import serial\n", ("rclpy", "std_msgs", "serial")),
        ("import cv2\n", ("rclpy", "std_msgs", "vision_opencv")),
        ("import cv2\n", ("rclpy", "std_msgs", "python3-opencv-python-headless-pip")),
        ("import transforms3d\n", ("rclpy", "std_msgs", "tf_transformations")),
        ("from PIL import ImageTk\n", ("rclpy", "std_msgs", "python3-pil-imagetk")),
        ("import skimage\n", ("rclpy", "std_msgs", "python3-scikit-image")),
        ("import zmq\n", ("rclpy", "std_msgs", "python3-pyzmq")),
    ])
    def test_declared_under_any_key_that_provides_it_is_silent(self, tmp_path, imports, depends):
        assert self.findings(tmp_path, imports, depends) == []

    @pytest.mark.parametrize("module", sorted(checks.ROSDEP_KEYS))
    def test_each_module_is_provided_by_its_own_key_and_no_other(self, tmp_path, module):
        keys = {name: key for name, (key, _names) in checks.ROSDEP_KEYS.items()}
        others = [key for name, key in keys.items() if name != module]
        make_package(tmp_path, depends=("std_msgs", *others), files={
            "demo/driver.py": "from std_msgs.msg import String\n", "demo/tools.py": f"import {module}\n"})
        issue, = found(tmp_path, "dependencies")
        assert f"imports {module} (rosdep key {keys[module]}), but" in issue["message"]
        TestDependencies().declare(tmp_path, f"<exec_depend>{keys[module]}</exec_depend>")
        assert found(tmp_path, "dependencies") == []

    # Keys of rosdistro and names of released packages that only contain the word.

    @pytest.mark.parametrize("module,dependency", [
        ("serial", "serial_driver"), ("serial", "mrpt_serialization"), ("serial", "libserial-dev"),
        ("serial", "python3-virtualserialports-pip"), ("PIL", "pilz_industrial_motion_planner"),
        ("PIL", "protobuf-compiler-grpc"), ("zmq", "zmqpp_vendor"), ("numpy", "python3-numpy-stl"),
        ("numpy", "python3-msgpack-numpy"), ("yaml", "yaml_cpp_vendor"), ("yaml", "python3-ruamel.yaml"),
        ("cv2", "aruco_opencv"), ("smbus", "python3-smbus2"), ("requests", "python3-requests-toolbelt"),
        ("pandas", "python3-geopandas"), ("jinja2", "python3-minijinja"), ("skimage", "python3-scikit-learn"),
        ("sklearn", "python3-scikit-sparse-pip"),
    ])
    def test_dependency_that_only_contains_the_word_does_not_provide_the_module(self, tmp_path, module, dependency):
        make_package(tmp_path, depends=("std_msgs", dependency), files={
            "demo/driver.py": "from std_msgs.msg import String\n", "demo/tools.py": f"import {module}\n"})
        issue, = found(tmp_path, "dependencies")
        assert f"imports {module} (rosdep key" in issue["message"]

    @pytest.mark.parametrize("imports", [
        "import yaml\nimport numpy as np\n",                       # rclpy brings both
        "try:\n    import serial\nexcept ImportError:\n    serial = None\n",
        "def read():\n    import serial\n    return serial\n",
        "import importlib\nserial = importlib.import_module('serial')\n",
        "import toml\nimport attrs\n",                              # not in the table
        "from . import serial\n",
    ])
    def test_what_is_brought_in_or_cannot_be_decided_is_silent(self, tmp_path, imports):
        assert self.findings(tmp_path, imports) == []

    def test_yaml_without_rclpy_is_reported(self, tmp_path):
        issues = self.findings(tmp_path, "import yaml\n", depends=("std_msgs",))
        issue, = [item for item in issues if "rosdep key" in item["message"]]
        assert "imports yaml (rosdep key python3-yaml)" in issue["message"]
        assert "provides it" in issue["message"]

    def test_module_the_package_ships_and_packages_without_setup_are_not_judged(self, tmp_path):
        make_package(tmp_path, files={"demo/tools.py": "import serial\n", "serial/__init__.py": ""})
        assert found(tmp_path, "dependencies") == []
        package = make_package(tmp_path / "second", setup=False, files={"demo/tools.py": "import serial\n"})
        (package / "CMakeLists.txt").write_text("project(demo)\nament_package()\n")
        assert found(tmp_path / "second", "dependencies") == []


class TestStringMethods:
    SOURCE = "class Flags:\n    def __init__(self, flags):\n        self.flags = flags\n\n    {method}\n"

    def findings(self, tmp_path, method):
        make_package(tmp_path, files={"demo/tools.py": plain_module(self.SOURCE.format(method=method))})
        return found(tmp_path, "returns-none")

    @pytest.mark.parametrize("name,shown", [("__str__", "str()"), ("__repr__", "repr()")])
    def test_path_that_returns_none(self, tmp_path, name, shown):
        issue, = self.findings(
            tmp_path, f"def {name}(self):\n        if not self.flags:\n            return\n        return self.flags\n")
        assert issue["severity"] == "error" and issue["line"] == 10
        assert f"Flags.{name}() returns None here; {shown}, print()" in issue["message"]

    @pytest.mark.parametrize("nots,reported", [(1500, 1), (1501, 0)])
    def test_a_test_with_very_many_nots_is_read(self, tmp_path, nots, reported):
        body = f"def __str__(self):\n        if {'not ' * nots}True:\n            return None\n        return 'x'\n"
        assert len(self.findings(tmp_path, body)) == reported

    def test_explicit_none_is_reported_once_per_method(self, tmp_path):
        issue, = self.findings(
            tmp_path, "def __str__(self):\n        if not self.flags:\n            return None\n        return None\n")
        assert issue["line"] == 10

    @pytest.mark.parametrize("method", [
        "def __str__(self):\n        if not self.flags:\n            return ''\n        return self.flags\n",
        "def __str__(self):\n        raise NotImplementedError\n",
        "def __str__(self):\n        def inner():\n            return\n        inner()\n        return 'x'\n",
        "def describe(self):\n        return\n",
        "@property\n    def __str__(self):\n        return\n",
        "def __bool__(self):\n        return\n",
    ])
    def test_what_returns_a_string_or_is_not_that_method_is_silent(self, tmp_path, method):
        assert self.findings(tmp_path, method) == []


class TestOtherClient:
    SOURCE = ("class Navigator:\n    def __init__(self, node):\n        self.backup_client = node.a\n"
              "        self.drive_client = node.b\n\n    def drive(self, goal):\n{body}\n")

    def findings(self, tmp_path, body):
        text = self.SOURCE.format(body=textwrap.indent(textwrap.dedent(body).strip("\n"), " " * 8))
        make_package(tmp_path, files={"demo/tools.py": plain_module(text)})
        return found(tmp_path, "other-client")

    def test_request_through_a_client_that_was_not_waited_for(self, tmp_path):
        issue, = self.findings(tmp_path, """
            while not self.backup_client.wait_for_server(timeout_sec=1.0):
                pass
            return self.drive_client.send_goal_async(goal)
        """)
        assert issue["severity"] == "warning" and issue["line"] == 12
        assert "drive() waits for self.backup_client at line 10" in issue["message"]
        assert "sends its request through self.drive_client, which it never waits for" in issue["message"]

    def test_service_client_is_read_the_same_way(self, tmp_path):
        issue, = self.findings(tmp_path, """
            self.backup_client.wait_for_service()
            return self.drive_client.call_async(goal)
        """)
        assert "self.drive_client" in issue["message"]

    @pytest.mark.parametrize("body", [
        "self.drive_client.wait_for_server()\nreturn self.drive_client.send_goal_async(goal)",
        "self.backup_client.wait_for_server()\nself.drive_client.wait_for_server()\n"
        "return self.drive_client.send_goal_async(goal)",
        "self.backup_client.wait_for_server()\nself.backup_client.send_goal_async(goal)\n"
        "return self.drive_client.send_goal_async(goal)",
        "client = self.pick()\nclient.wait_for_server()\nreturn self.drive_client.send_goal_async(goal)",
        "self.backup_client.wait_for_server()\nreturn self.clients[0].send_goal_async(goal)",
        "self.drive_client = self.backup_client\nself.backup_client.wait_for_server()\n"
        "return self.drive_client.send_goal_async(goal)",
        "self.backup_client.wait_for_server()\nreturn lambda: self.drive_client.send_goal_async(goal)",
        "return self.drive_client.send_goal_async(goal)",
        "self.backup_client.wait_for_server()",
    ])
    def test_what_is_consistent_or_cannot_be_decided_is_silent(self, tmp_path, body):
        assert self.findings(tmp_path, body) == []


class TestTheSameClient:
    """Two attributes of self are two clients only when the class shows it."""

    CLASS = ("import rclpy\nfrom rclpy.node import Node\nfrom std_srvs.srv import Trigger\n\n\n"
             "def block(client):\n    client.wait_for_service()\n\n\n"
             "class Client(Node):\n    def __init__(self):\n        super().__init__('client')\n"
             "        self.trigger = self.create_client(Trigger, '/trigger')\n")
    TWO = "        self.active = self.create_client(Trigger, '/active')\n"
    RUN = ("\n    def run(self):\n        if self.trigger.wait_for_service(timeout_sec=1.0):\n"
           "            self.active.call_async(Trigger.Request())\n")
    READY = ("\n    def run(self):\n        self.trigger.wait_for_service()\n        if self.{}.service_is_ready():\n"
             "            self.active.call_async(Trigger.Request())\n")

    def messages(self, tmp_path, body, before=CLASS):
        make_package(tmp_path, depends=("rclpy", "std_srvs"), files={"demo/driver.py": before + body})
        return [issue["message"] for issue in found(tmp_path, "other-client")]

    @pytest.mark.parametrize("body", [
        "        self.active = self.trigger\n" + RUN,
        "        self.active = None\n        self.active = self.trigger\n" + RUN,
        "\n    @property\n    def active(self):\n        return self.trigger\n" + RUN,
        "        self.active, self.other = self.trigger, None\n" + RUN,
        "        client = self.trigger\n        self.active = client\n" + RUN,
        RUN,
    ], ids=["alias", "alias-after-none", "property", "unpacked", "through-a-local", "never-assigned-here"])
    def test_another_name_of_the_client_that_was_waited_for_is_silent(self, tmp_path, body):
        assert self.messages(tmp_path, body) == []

    def test_an_alias_that_is_replaced_later_is_silent(self, tmp_path):
        assert self.messages(tmp_path, "        self.active = self.trigger\n" + self.TWO + self.RUN) == []

    def test_a_helper_that_may_return_a_client_it_keeps_is_silent(self, tmp_path):
        before = self.CLASS.replace("self.create_client(Trigger, '/trigger')", "self.client('/trigger')")
        assert self.messages(tmp_path, "        self.active = self.client('/trigger')\n" + self.RUN, before) == []

    @pytest.mark.parametrize("body", [
        TWO + "        self.active.wait_for_service()\n" + RUN,
        TWO + "        for client in (self.trigger, self.active):\n            client.wait_for_service()\n" + RUN,
        TWO + ("        self.wait(self.active)\n\n    def wait(self, client):\n"
               "        client.wait_for_service()\n") + RUN,
        TWO + "        block(self.active)\n" + RUN,
        TWO + "\n    def ready(self):\n        return self.active.service_is_ready()\n" + RUN,
        TWO + READY.format("active"),
    ], ids=["constructor", "loop", "method", "function", "ready-in-another-method", "ready"])
    def test_a_client_that_is_waited_for_elsewhere_is_silent(self, tmp_path, body):
        assert self.messages(tmp_path, body) == []

    FACTORY = ("\n    def make(self, name):\n        client = self.create_client(Trigger, name)\n"
               "        while not client.wait_for_service(timeout_sec=1.0):\n            pass\n        return client\n")

    @pytest.mark.parametrize("body", [
        "        self.active = self.make('/active')\n" + FACTORY + RUN,
        "        self.active = make(self, '/active')\n" + RUN + FACTORY.replace("\n    ", "\n"),
        "        self.active = None\n        self.active = self.make('/active')\n" + FACTORY + RUN,
        TWO + "        for client in self.clients:\n            client.wait_for_service()\n" + RUN,
        TWO + "\n    def ready(self):\n        return all(c.service_is_ready() for c in self.clients)\n" + RUN,
    ], ids=["method", "function", "none-first", "all-clients", "all-clients-in-another-method"])
    def test_a_client_that_was_waited_for_when_it_was_made_is_silent(self, tmp_path, body):
        assert self.messages(tmp_path, body) == []

    @pytest.mark.parametrize("body", [
        "        self.active = self.make('/active')\n" + FACTORY.replace(
            "while not client.wait_for_service(timeout_sec=1.0)", "if client is None") + RUN,
        TWO + "        self.count = len(list(self.clients))\n" + RUN,
        TWO + FACTORY + RUN,
    ], ids=["a-factory-that-does-not-wait", "clients-only-counted", "a-factory-of-other-clients"])
    def test_a_client_that_nothing_waited_for_is_reported(self, tmp_path, body):
        message, = self.messages(tmp_path, body)
        assert "sends its request through self.active, which it never waits for" in message

    @pytest.mark.parametrize("body", [
        TWO + RUN, TWO.replace("/active", "/trigger") + RUN, TWO + READY.format("trigger"),
        TWO + RUN + "\n    def close(self):\n        self.destroy_client(self.active)\n",
        "        self.active = None\n" + TWO + RUN,
    ], ids=["two-services", "one-service", "only-the-other-is-ready", "destroyed", "none-first"])
    def test_two_clients_are_reported(self, tmp_path, body):
        message, = self.messages(tmp_path, body)
        assert "sends its request through self.active, which it never waits for" in message


class TestClassAttribute:
    SOURCE = "{imports}\n\n{classes}\ndef build(name, value):\n{body}\n    return parameter\n"

    def findings(self, tmp_path, body, imports="from rcl_interfaces.msg import Parameter", classes=""):
        text = self.SOURCE.format(imports=imports, classes=classes,
                                  body=textwrap.indent(textwrap.dedent(body).strip("\n"), "    "))
        make_package(tmp_path, depends=("rclpy", "std_msgs", "rcl_interfaces"), files={"demo/tools.py": text})
        return found(tmp_path, "class-attribute")

    def test_attribute_set_on_the_class_after_an_instance_was_made(self, tmp_path):
        issue, = self.findings(tmp_path, "parameter = Parameter()\nParameter.name = name\nparameter.value = value")
        assert issue["severity"] == "warning" and issue["line"] == 6
        assert "Parameter.name is assigned on the class" in issue["message"]
        assert "`parameter = Parameter()` at line 5" in issue["message"]

    @pytest.mark.parametrize("body,imports,classes", [
        ("parameter = Parameter()\nparameter.name = name", "from rcl_interfaces.msg import Parameter", ""),
        ("Parameter.name = name\nparameter = Parameter()", "from rcl_interfaces.msg import Parameter", ""),
        ("Parameter.name = name\nparameter = make()", "from rcl_interfaces.msg import Parameter", ""),
        ("parameter = Parameter(name=name)\nParameter.count = 1", "from rcl_interfaces.msg import Parameter", ""),
        ("parameter = Parameter()\nParameter.count = 1", "import os",
         "class Parameter:\n    count = 0\n\n"),
        ("parameter = msg.Parameter()\nmsg.Parameter.name = name", "from rcl_interfaces import msg", ""),
        ("parameter = settings()\nsettings.name = name", "from demo.config import settings", ""),
    ])
    def test_what_sets_the_instance_or_cannot_be_decided_is_silent(self, tmp_path, body, imports, classes):
        assert self.findings(tmp_path, body, imports, classes) == []


class TestScanRanges:
    SOURCE = ("import rclpy\nfrom rclpy.node import Node\nfrom sensor_msgs.msg import LaserScan\n"
              "from std_msgs.msg import Bool\n\n\nclass Guard(Node):\n    def __init__(self):\n"
              "        super().__init__('guard')\n        self.pub = self.create_publisher(Bool, 'blocked', 10)\n"
              "        self.sub = self.create_subscription(LaserScan, 'scan', self.on_scan, 10)\n\n"
              "    def on_scan(self, scan):\n{body}\n")

    def findings(self, tmp_path, body, source=None):
        text = (source or self.SOURCE).format(body=textwrap.indent(textwrap.dedent(body).strip("\n"), " " * 8))
        make_package(tmp_path, depends=("rclpy", "std_msgs", "sensor_msgs"), files={"demo/guard.py": text})
        return found(tmp_path, "scan-ranges")

    @pytest.mark.parametrize("body", [
        "self.pub.publish(Bool(data=min(scan.ranges) < 0.5))",
        "for distance in scan.ranges:\n    if distance < 0.5:\n        self.pub.publish(Bool(data=True))",
        "self.pub.publish(Bool(data=any(r < 0.5 for r in scan.ranges)))",
        "self.pub.publish(Bool(data=scan.ranges[0] < 0.5))",
    ])
    def test_ranges_read_as_distances_without_excluding_invalid_readings(self, tmp_path, body):
        issue, = self.findings(tmp_path, body)
        assert issue["severity"] == "warning" and issue["line"] == 14
        assert "scan.ranges is read as distances and this file never excludes invalid readings" in issue["message"]
        assert "REP 117" in issue["message"]

    @pytest.mark.parametrize("body", [
        "valid = [r for r in scan.ranges if scan.range_min <= r <= scan.range_max]\n"
        "self.pub.publish(Bool(data=bool(valid) and min(valid) < 0.5))",
        "import math\nvalid = [r for r in scan.ranges if math.isfinite(r) and r >= scan.range_min]\n"
        "self.pub.publish(Bool(data=bool(valid) and min(valid) < 0.5))",
        "self.last = scan.ranges",
        "self.pub.publish(Bool(data=len(scan.ranges) > 0))",
        "self.forward(scan.ranges)",
        "ranges = self.latest.ranges\nself.pub.publish(Bool(data=min(ranges) < 0.5))",
    ])
    def test_filtered_or_passed_on_or_undecidable_is_silent(self, tmp_path, body):
        assert self.findings(tmp_path, body) == []

    @pytest.mark.parametrize("body", [
        "import math\nvalid = [r for r in scan.ranges if math.isfinite(r)]\n"
        "self.pub.publish(Bool(data=bool(valid) and min(valid) < 0.5))",
        "for r in scan.ranges:\n    if r != r or r < 0.5:  # nan counts as blocked\n"
        "        self.pub.publish(Bool(data=True))",
        "close = [r for r in scan.ranges if r != float('inf')]\nself.pub.publish(Bool(data=bool(close)))",
    ])
    def test_inf_and_nan_handled_but_the_range_limits_never_read(self, tmp_path, body):
        issue, = self.findings(tmp_path, body)
        assert "never reads range_min or range_max" in issue["message"]
        assert "scan.range_min..scan.range_max" in issue["message"] and "REP 117" in issue["message"]

    HELPER = ("def blocked(ranges, limit):\n    for i, r in enumerate(ranges):\n        if r < limit:\n"
              "            return True\n    return False\n\n\ndef keep(ranges, limit):\n    return ranges\n\n\n")

    @pytest.mark.parametrize("body", [
        "self.pub.publish(Bool(data=blocked(scan.ranges, 0.5)))",
        "self.pub.publish(Bool(data=self.near(scan.ranges)))\n\ndef near(self, ranges):\n    return min(ranges) < 0.5",
    ])
    def test_ranges_handed_to_a_function_of_this_file_that_reads_them(self, tmp_path, body):
        source = self.SOURCE.replace("class Guard(Node):", self.HELPER + "class Guard(Node):")
        issue, = self.findings(tmp_path, body, source)
        assert "scan.ranges is read as distances" in issue["message"]

    @pytest.mark.parametrize("body", [
        "self.last = keep(scan.ranges, 0.5)",
        "self.pub.publish(Bool(data=blocked(limit=0.5, ranges=scan.ranges)))",
        "self.pub.publish(Bool(data=blocked(*[scan.ranges, 0.5])))",
        "self.pub.publish(Bool(data=other.blocked(scan.ranges, 0.5)))",
        "self.pub.publish(Bool(data=blocked(0.5, scan.ranges)))",
    ])
    def test_helper_that_does_not_read_them_or_cannot_be_matched_is_silent(self, tmp_path, body):
        source = self.SOURCE.replace("class Guard(Node):", self.HELPER + "class Guard(Node):")
        assert self.findings(tmp_path, body, source) == []

    def test_file_that_does_not_import_laserscan_is_not_judged(self, tmp_path):
        source = self.SOURCE.replace("from sensor_msgs.msg import LaserScan\n", "from demo.types import LaserScan\n")
        assert self.findings(tmp_path, "self.pub.publish(Bool(data=min(scan.ranges) < 0.5))", source) == []


class TestLocalKeywords:
    SOURCE = ("def spawners(controller_names, controller_params_files=None, extra_spawner_args=None):\n"
              "    return controller_names, controller_params_files, extra_spawner_args\n\n\n"
              "def load(name, params_file):\n    files = [params_file] if params_file else None\n"
              "    return {call}\n")

    def findings(self, tmp_path, call, source=None, extra=""):
        text = (source or self.SOURCE).format(call=call) + extra
        make_package(tmp_path, files={"demo/tools.py": plain_module(text)})
        return [issue for issue in found(tmp_path, "keyword-argument") if issue["file"].endswith("tools.py")]

    def test_keyword_the_function_of_this_module_does_not_take(self, tmp_path):
        issue, = self.findings(tmp_path, "spawners(controller_names=[name], controller_params_file=files)")
        assert issue["severity"] == "error" and issue["line"] == 10
        assert "spawners() is defined at line 4 of this file and has no parameter `controller_params_file`" in (
            issue["message"])
        assert "It takes `controller_params_files`." in issue["message"]

    def test_keyword_far_from_every_parameter_carries_no_hint(self, tmp_path):
        issue, = self.findings(tmp_path, "spawners([name], timeout=3)")
        assert "no parameter `timeout`" in issue["message"] and "It takes" not in issue["message"]

    @pytest.mark.parametrize("call,extra", [
        ("spawners(controller_names=[name], controller_params_files=files)", ""),
        ("spawners([name], files, extra_spawner_args=None)", ""),
        ("spawners([name], **{{'controller_params_file': files}})", ""),
        ("spawners(*[name], controller_params_file=files)", ""),
        ("helper.spawners([name], controller_params_file=files)", ""),
        ("spawners([name], controller_params_file=files)", "\n\nspawners = None\n"),
        ("spawners([name], controller_params_file=files)",
         "\n\ndef spawners(names, controller_params_file=None):\n    return names\n"),
        ("spawners([name], controller_params_file=files)", "\n\nfrom demo.other import spawners\n"),
        ("unknown([name], controller_params_file=files)", ""),
    ])
    def test_what_is_accepted_or_cannot_be_decided_is_silent(self, tmp_path, call, extra):
        assert self.findings(tmp_path, call, extra=extra) == []

    @pytest.mark.parametrize("signature", [
        "def spawners(controller_names, **options):", "@wraps\ndef spawners(controller_names):",
        "@wraps\nasync def spawners(controller_names):"])
    def test_function_that_may_take_anything_is_not_judged(self, tmp_path, signature):
        source = signature + "\n    return controller_names\n\n\ndef load(name, files):\n    return {call}\n"
        assert self.findings(tmp_path, "spawners([name], controller_params_file=files)", source) == []

    def test_a_coroutine_function_is_judged_as_any_other(self, tmp_path):
        """The arguments are bound when it is called, before it is awaited: TypeError, as for a plain def."""
        source = "async def spawners(controller_names):\n    return 1\n\n\ndef load(name, files):\n    return {call}\n"
        issues = self.findings(tmp_path, "spawners([name], controller_params_file=files)", source)
        assert [(issue["line"], issue["severity"]) for issue in issues] == [(9, "error")]

    def test_parameter_or_local_of_the_same_name_is_not_the_function(self, tmp_path):
        source = ("def spawners(controller_names):\n    return controller_names\n\n\n"
                  "def load(name, spawners):\n    return {call}\n")
        assert self.findings(tmp_path, "spawners([name], controller_params_file=1)", source) == []


def guarded(body):
    """A node module (depends on rclpy and std_msgs only) with *body* after the node."""
    return NODE + "\n" + textwrap.dedent(body)


class TestOptionalImports:
    """An import whose failure the code handles is not a missing dependency; catching alone is not handling."""

    @pytest.mark.parametrize("body", [
        # a replacement for the name
        "try:\n    from go2_msgs.msg import State\nexcept ImportError:\n    State = None\n",
        # a flag that turns the feature off
        "try:\n    import go2_msgs\n    HAVE_GO2 = True\nexcept ImportError:\n    HAVE_GO2 = False\n",
        # the same name from somewhere else
        "try:\n    from go2_msgs.msg import State\nexcept ModuleNotFoundError:\n    from .fallback import State\n",
        # a tuple that names ImportError
        "try:\n    import go2_msgs\nexcept (ImportError, AttributeError):\n    go2_msgs = None\n",
        # the function returns: the feature is off
        "def extras():\n    try:\n        import go2_msgs\n    except ImportError:\n        return None\n"
        "    return go2_msgs\n",
        # a loop skips the module
        "for name in ('a',):\n    try:\n        import go2_msgs\n    except ImportError:\n        continue\n",
        # under TYPE_CHECKING it is not imported at run time
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from go2_msgs.msg import State\n",
        # a bare raise passes the failure on to the try around it, which handles it
        "try:\n    try:\n        import go2_msgs\n    except ImportError:\n        raise\nexcept ImportError:\n"
        "    go2_msgs = None\n",
    ])
    def test_a_handled_import_is_not_reported(self, tmp_path, body):
        make_package(tmp_path, files={"demo/driver.py": guarded(body)})
        assert found(tmp_path) == []

    @pytest.mark.parametrize("body", [
        # caught, then used anyway
        "try:\n    import go2_msgs\nexcept ImportError:\n    pass\n\ngo2_msgs.msg.State()\n",
        # caught and logged
        "try:\n    import go2_msgs\nexcept ImportError:\n    print('go2_msgs is missing')\n",
    ])
    def test_a_caught_import_without_a_fallback_is_a_question(self, tmp_path, body):
        make_package(tmp_path, files={"demo/driver.py": guarded(body)})
        issue, = found(tmp_path, "dependencies")
        assert issue["severity"] == "info" and issue["file"] == "demo/package.xml"
        assert issue["message"] == (
            "the code imports go2_msgs inside `try/except ImportError`, and the except branch neither "
            "replaces the name nor turns the feature off, so later code may still need it; package.xml "
            "declares no dependency on it. If the package needs it, declare it; if it is optional, give "
            "the except branch a fallback.")

    @pytest.mark.parametrize("body", [
        "import go2_msgs\n",
        # a broad handler hides every error, not a missing module
        "try:\n    import go2_msgs\nexcept Exception:\n    go2_msgs = None\n",
        "try:\n    import go2_msgs\nexcept:\n    go2_msgs = None\n",
        # the branch ends the program or raises something else
        "import sys\ntry:\n    import go2_msgs\nexcept ImportError:\n    sys.exit('go2_msgs is required')\n",
        "try:\n    import go2_msgs\nexcept ImportError as exc:\n    raise RuntimeError('install go2_msgs') from exc\n",
        # a bare raise with nothing around it
        "try:\n    import go2_msgs\nexcept ImportError:\n    raise\n",
        # the import is in the handler, the else or the finally, not in the guarded body
        "try:\n    import json\nexcept ImportError:\n    import go2_msgs\n",
        "try:\n    import json\nexcept ImportError:\n    json = None\nelse:\n    import go2_msgs\n",
        # a try around a function does not guard what the function imports when it runs
        "try:\n    def load():\n        import go2_msgs\n        return go2_msgs\nexcept ImportError:\n"
        "    load = None\n",
        # one unguarded import is enough
        "try:\n    import go2_msgs\nexcept ImportError:\n    go2_msgs = None\n\ndef run():\n    import go2_msgs\n",
    ])
    def test_an_import_that_is_not_handled_is_required(self, tmp_path, body):
        make_package(tmp_path, files={"demo/driver.py": guarded(body)})
        issue, = found(tmp_path, "dependencies")
        assert issue["severity"] == "warning"
        assert "imports go2_msgs, but package.xml declares no dependency on it." in issue["message"]

    def test_a_required_import_outweighs_a_question(self, tmp_path):
        make_package(tmp_path, files={
            "demo/driver.py": guarded("try:\n    import go2_msgs\nexcept ImportError:\n    pass\n"),
            "demo/other.py": "import go2_msgs\n"})
        assert [issue["severity"] for issue in found(tmp_path, "dependencies")] == ["warning"]

    def test_a_declared_optional_import_is_silent(self, tmp_path):
        make_package(tmp_path, depends=("rclpy", "std_msgs", "go2_msgs"), files={
            "demo/driver.py": guarded("try:\n    import go2_msgs\nexcept ImportError:\n    pass\n")})
        assert found(tmp_path) == []

    # typing.TYPE_CHECKING is False when the program runs, whatever name it has in the file.

    NEVER_RUN = {
        "typing": "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    IMPORT\n",
        "typing-extensions": "from typing_extensions import TYPE_CHECKING as TC\nif TC:\n    IMPORT\n",
        "module": "import typing\nif typing.TYPE_CHECKING:\n    IMPORT\n",
        "module-alias": "import typing as t\nif t.TYPE_CHECKING:\n    IMPORT\n",
        "alias": "from typing import TYPE_CHECKING as TC\nif TC:\n    IMPORT\n",
        "second-name": "from typing import TYPE_CHECKING\nTC = TYPE_CHECKING\nif TC:\n    IMPORT\n",
        "alias-or-false": "try:\n    from typing import TYPE_CHECKING as TC\nexcept ImportError:\n    TC = False\n"
                          "if TC:\n    IMPORT\n",
        "else": "from typing import TYPE_CHECKING\nif not TYPE_CHECKING:\n    pass\nelse:\n    IMPORT\n",
        "elif": "import sys\nfrom typing import TYPE_CHECKING\nif sys.argv:\n    pass\nelif TYPE_CHECKING:\n"
                "    IMPORT\n",
        "and": "import sys\nfrom typing import TYPE_CHECKING\nif sys.argv and TYPE_CHECKING:\n    IMPORT\n",
        "or-else": "import sys\nfrom typing import TYPE_CHECKING\nif sys.argv or not TYPE_CHECKING:\n    pass\n"
                   "else:\n    IMPORT\n",
        "false": "if False:\n    IMPORT\n",
        "inner-if": "import sys\nfrom typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    if sys.argv:\n"
                    "        IMPORT\n",
        "class": "from typing import TYPE_CHECKING\nclass Kept:\n    if TYPE_CHECKING:\n        IMPORT\n",
        "function": "def load():\n    from typing import TYPE_CHECKING\n    if TYPE_CHECKING:\n        IMPORT\n",
        "function-module": "def load():\n    import typing\n    if typing.TYPE_CHECKING:\n        IMPORT\n",
        "outer-name": "from typing import TYPE_CHECKING\ndef load():\n    if TYPE_CHECKING:\n        IMPORT\n",
        "set-to-false": "TYPE_CHECKING = False\nif TYPE_CHECKING:\n    IMPORT\n",
        "annotated": "TYPE_CHECKING: bool = False\nif TYPE_CHECKING:\n    IMPORT\n",
        "false-or-typing": "try:\n    from typing import TYPE_CHECKING\nexcept ImportError:\n"
                           "    TYPE_CHECKING = False\nif TYPE_CHECKING:\n    IMPORT\n",
        "copied": "import typing\nTYPE_CHECKING = typing.TYPE_CHECKING\nif TYPE_CHECKING:\n    IMPORT\n",
        "getattr": "import typing\nTYPE_CHECKING = getattr(typing, 'TYPE_CHECKING', False)\nif TYPE_CHECKING:\n"
                   "    IMPORT\n",
        "own-module": "from demo.compat import TYPE_CHECKING\nif TYPE_CHECKING:\n    IMPORT\n",
        "own-module-attribute": "from demo import compat\nif compat.TYPE_CHECKING:\n    IMPORT\n",
        "package-module": "import demo.compat\nif demo.compat.TYPE_CHECKING:\n    IMPORT\n",
        "class-name": "TYPE_CHECKING = True\nclass Kept:\n    from typing import TYPE_CHECKING\n"
                      "    if TYPE_CHECKING:\n        IMPORT\n",
        "module-or-none": "try:\n    import typing\nexcept ImportError:\n    typing = None\n"
                          "if typing and typing.TYPE_CHECKING:\n    IMPORT\n",
        "star": "from typing import *\nif TYPE_CHECKING:\n    IMPORT\n",
        "deleted-later": "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    IMPORT\ndel TYPE_CHECKING\n",
    }

    @pytest.mark.parametrize("body", NEVER_RUN.values(), ids=NEVER_RUN)
    def test_an_import_that_only_a_type_checker_reads_is_not_reported(self, tmp_path, body):
        make_package(tmp_path, files={
            "demo/driver.py": guarded(body.replace("IMPORT", "from go2_msgs.msg import State")),
            "demo/compat.py": "from typing import TYPE_CHECKING\n"})
        assert found(tmp_path, "dependencies") == []

    MAY_RUN = {
        "own-constant": "TYPE_CHECKING = True\nif TYPE_CHECKING:\n    IMPORT\n",
        "environment": "import os\nTYPE_CHECKING = os.environ.get('GO2')\nif TYPE_CHECKING:\n    IMPORT\n",
        "set-again": "from typing import TYPE_CHECKING\nTYPE_CHECKING = True\nif TYPE_CHECKING:\n    IMPORT\n",
        "own-object": "class Settings:\n    TYPE_CHECKING = True\nsettings = Settings()\n"
                      "if settings.TYPE_CHECKING:\n    IMPORT\n",
        "own-class": "class Settings:\n    TYPE_CHECKING = True\nif Settings.TYPE_CHECKING:\n    IMPORT\n",
        "self": "class Loader:\n    def load(self):\n        if self.TYPE_CHECKING:\n            IMPORT\n",
        "parameter": "from typing import TYPE_CHECKING\ndef load(TYPE_CHECKING):\n    if TYPE_CHECKING:\n"
                     "        IMPORT\n",
        "local": "from typing import TYPE_CHECKING\ndef load():\n    TYPE_CHECKING = input()\n"
                 "    if TYPE_CHECKING:\n        IMPORT\n",
        "global": "from typing import TYPE_CHECKING\ndef switch():\n    global TYPE_CHECKING\n"
                  "    TYPE_CHECKING = True\ndef load():\n    if TYPE_CHECKING:\n        IMPORT\n",
        "loop": "for TYPE_CHECKING in (True,):\n    if TYPE_CHECKING:\n        IMPORT\n",
        "class-constant": "from typing import TYPE_CHECKING\nclass Kept:\n    TYPE_CHECKING = True\n"
                          "    if TYPE_CHECKING:\n        IMPORT\n",
        "other-alias": "from demo.compat import ON as TC\nif TC:\n    IMPORT\n",
        "other-value-of-that-name": "from demo.compat import ON as TYPE_CHECKING\nif TYPE_CHECKING:\n    IMPORT\n",
        "own-switch": "DEBUG = False\nif DEBUG:\n    IMPORT\n",
        "names-in-a-ring": "one = two = None\none = two\ntwo = one\nif one:\n    IMPORT\n",
        "else": "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    pass\nelse:\n    IMPORT\n",
        "not": "from typing import TYPE_CHECKING\nif not TYPE_CHECKING:\n    IMPORT\n",
        "elif-not": "import sys\nfrom typing import TYPE_CHECKING\nif sys.argv:\n    pass\n"
                    "elif not TYPE_CHECKING:\n    IMPORT\n",
        "and-not": "import sys\nfrom typing import TYPE_CHECKING\nif sys.argv and not TYPE_CHECKING:\n    IMPORT\n",
        "or": "import sys\nfrom typing import TYPE_CHECKING\nif TYPE_CHECKING or sys.argv:\n    IMPORT\n",
        "or-true": "from typing import TYPE_CHECKING\nif TYPE_CHECKING or True:\n    IMPORT\n",
        "true": "if True:\n    IMPORT\n",
        "both-branches": "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    IMPORT\nelse:\n    IMPORT\n",
    }

    @pytest.mark.parametrize("body", MAY_RUN.values(), ids=MAY_RUN)
    def test_an_import_that_may_run_is_reported_whatever_the_name_of_its_condition(self, tmp_path, body):
        make_package(tmp_path, files={
            "demo/driver.py": guarded(body.replace("IMPORT", "from go2_msgs.msg import State")),
            "demo/compat.py": "ON = True\n"})
        issue, = found(tmp_path, "dependencies")
        assert issue["severity"] == "warning" and "imports go2_msgs, but" in issue["message"]

    # What the except branch gives a value replaces that name only. A flag stands for the whole `try`.

    @pytest.mark.parametrize("tried,branch,after", [
        ("import go2_msgs", "go2_msgs: object = None", ""),
        ("import go2_msgs", "(go2_msgs := None)", ""),
        ("import go2_msgs as go2", "go2 = None", ""),
        ("import go2_msgs.msg", "go2_msgs = None", ""),
        ("import std_msgs, go2_msgs", "std_msgs = go2_msgs = None", ""),
        ("import std_msgs, go2_msgs", "std_msgs, go2_msgs = None, None", ""),
        ("import std_msgs, go2_msgs", "go2_msgs = object()", ""),
        ("from go2_msgs.msg import State, Mode", "State = Mode = object", ""),
        ("from go2_msgs.msg import State", "class State:\n    pass", ""),
        ("from go2_msgs.msg import State as S", "def S():\n    return None", ""),
        ("import go2_msgs", "import std_msgs as go2_msgs", ""),
        ("import go2_msgs", "try:\n    import std_msgs as go2_msgs\nexcept ImportError:\n    go2_msgs = None", ""),
        ("import go2_msgs", "HAVE_GO2: bool = False", ""),
        ("import go2_msgs", "HAVE_GO2, reason = False, 'missing'", ""),
        ("import go2_msgs", "FEATURES['go2'] = False", ""),
        ("import go2_msgs", "self.have = False", ""),
        ("from go2_msgs.msg import *", "HAVE_GO2 = False", ""),
        ("import go2_msgs\nHAVE = 1", "HAVE = 0", ""),
        ("import go2_msgs\nBACKEND = 'go2'", "BACKEND = 'none'", ""),
        ("import go2_msgs\nself.backend = 'go2'", "self.backend = 'none'", ""),
        ("import go2_msgs\nclass Backend(go2_msgs.Base):\n    pass", "class Backend:\n    pass", ""),
        ("import go2_msgs", "HAVE = 0\nelse:\n    HAVE = 1", ""),
        ("import go2_msgs", "HAVE = 0", "if HAVE:\n    print(go2_msgs)"),
        ("import go2_msgs", "self.have = 0", "print(go2_msgs if ready and not self.have else None)"),
    ])
    def test_a_branch_that_replaces_each_name_or_sets_a_flag_handles_the_import(self, tmp_path, tried, branch, after):
        make_package(tmp_path, files={"demo/driver.py": guarded(self.attempt(tried, branch, after))})
        assert found(tmp_path, "dependencies") == []

    @pytest.mark.parametrize("tried,branch,after", [
        ("import go2_msgs", "go2_msgs: object", ""),
        ("import go2_msgs", "ready: bool", ""),
        ("import go2_msgs", "exit_code = 1", ""),
        ("import go2_msgs", "retries = 0", ""),
        ("import go2_msgs", "rate = 1.0", ""),
        ("import go2_msgs", "exit_code = 2", ""),
        ("import go2_msgs", "errors += 1", ""),
        ("import go2_msgs", "self.errors = 1", ""),
        ("import go2_msgs", "go2_msgs.msg = None", ""),
        ("import go2_msgs as go2", "go2_msgs = None", ""),
        ("import std_msgs, go2_msgs", "std_msgs = None", ""),
        ("import std_msgs, go2_msgs", "std_msgs = None", "if std_msgs:\n    print(go2_msgs)"),
        ("import std_msgs\nimport go2_msgs", "std_msgs = None", ""),
        ("import std_msgs, go2_msgs", "import json as std_msgs", ""),
        ("from go2_msgs.msg import State, Mode", "State = None", ""),
        ("from go2_msgs.msg import State, Mode", "class State:\n    pass", ""),
        ("import go2_msgs", "def report():\n    go2_msgs = None", ""),
        ("from go2_msgs.msg import State", "from .compat import *", ""),
    ])
    def test_a_branch_that_leaves_a_name_open_is_a_question(self, tmp_path, tried, branch, after):
        make_package(tmp_path, files={"demo/driver.py": guarded(self.attempt(tried, branch, after))})
        issue, = found(tmp_path, "dependencies")
        assert issue["severity"] == "info" and issue["message"].startswith(
            "the code imports go2_msgs inside `try/except ImportError`")

    @staticmethod
    def attempt(tried, branch, after):
        def indented(text):
            return textwrap.indent(text, "    ")
        return "def load(self, FEATURES, ready):\n" + indented(
            f"try:\n{indented(tried)}\nexcept ImportError:\n{indented(branch)}".replace(
                "\n    else:\n        ", "\nelse:\n    ") + f"\n{after}\n")

    def test_one_replaced_module_does_not_excuse_an_undeclared_second_one(self, tmp_path):
        make_package(tmp_path, files={"demo/driver.py": guarded(
            "try:\n    import go2_msgs, spot_msgs, arm_msgs\nexcept ImportError:\n    go2_msgs = arm_msgs = None\n")})
        issue, = found(tmp_path, "dependencies")
        assert "the code imports spot_msgs inside" in issue["message"]

    @pytest.mark.skipif(not hasattr(ast, "TryStar"), reason="except* is Python 3.11+")
    def test_except_star_is_read_like_except(self, tmp_path):
        make_package(tmp_path, files={"demo/driver.py": guarded(
            "try:\n    import go2_msgs\nexcept* ImportError:\n    go2_msgs = None\n")})
        assert found(tmp_path) == []


class TestLaunchActionSites:
    """The launch actions of a launch file are the ones its imports name."""

    @pytest.mark.parametrize("header", ["from rclpy.node import Node", "from my_shim import Node"])
    def test_rclpy_node_in_a_launch_file_is_not_a_launch_node(self, tmp_path, header):
        source = (f"from launch import LaunchDescription\n{header}\n\n\n"
                  "def generate_launch_description():\n"
                  "    Node(package='demo', executable='typo')\n    return LaunchDescription([])\n")
        make_package(tmp_path, files={"launch/demo.launch.py": source})
        assert found(tmp_path, "launch-executable") == []

    @pytest.mark.parametrize("header,call", [
        ("from launch_ros.actions import Node", "Node"),
        ("import launch_ros.actions", "launch_ros.actions.Node"),
        ("from launch_ros.actions import *", "Node"),
        ("", "Node"),
    ])
    def test_launch_ros_node_keeps_its_finding(self, tmp_path, header, call):
        source = (f"from launch import LaunchDescription\n{header}\n\n\n"
                  "def generate_launch_description():\n"
                  f"    return LaunchDescription([{call}(package='demo', executable='typo')])\n")
        make_package(tmp_path, files={"launch/demo.launch.py": source})
        issue, = found(tmp_path, "launch-executable")
        assert "'typo' is not a console script of demo" in issue["message"]

    def test_launch_arguments_from_another_library_are_not_followed(self, tmp_path):
        tree = ast.parse("from launch.actions import DeclareLaunchArgument\n"
                         "from launch.substitutions import LaunchConfiguration\n"
                         "DeclareLaunchArgument('params', default_value='a.yaml')\nLaunchConfiguration('params')\n")
        names = checks._launch_names(tree)
        assert checks._argument_defaults(tree)["params"].value == "a.yaml"
        assert checks._configuration(tree.body[-1].value, names) == "params"
        other = ast.parse("from my_lib import DeclareLaunchArgument, LaunchConfiguration\n"
                          "DeclareLaunchArgument('params', default_value='a.yaml')\nLaunchConfiguration('params')\n")
        assert checks._argument_defaults(other) == {}
        assert checks._configuration(other.body[-1].value, checks._launch_names(other)) is None
        # Without the import table (the parameter-section message) the spelling decides, as before.
        assert checks._configuration(other.body[-1].value) == "params"

    def test_call_name_is_unchanged(self):
        first, second = (ast.parse(text).body[0].value for text in (
            "launch_ros.actions.Node(package='p')", "RosNode(package='p')"))
        assert checks._call_name(first) == "Node"
        assert checks._call_name(second) == "RosNode"
        # An alias is the action it names.
        names = checks._launch_names(ast.parse("from launch_ros.actions import Node as RosNode\n"))
        assert checks._launch_action_name(second, names) == "Node"

    def test_the_imported_name_and_the_kind_agree(self):
        validator = checks.launch_validator
        call = ast.parse("Alias()").body[0].value
        for (library, name), kind in validator._LAUNCH_API.items():
            names = validator.ImportNames(ast.parse(f"from {library}.somewhere import {name} as Alias"))
            assert names.exported(call) == (library, name) and validator.action_kind(call, names) == kind
        for source, exported in (("from my_lib import Node as Alias", ("my_lib", "Node")),
                                 ("from .my_lib import Node as Alias", None), ("Alias = make()", None),
                                 ("from launch_ros.actions import Node as Alias, LifecycleNode as Alias", None),
                                 ("from launch_ros.actions import *", None)):
            assert validator.ImportNames(ast.parse(source)).exported(call) == exported

    def judged(self, root, header, call, before=""):
        """(check, message) for a launch file that makes *call*, beside a parameter file for another node."""
        source = ("from launch import LaunchDescription\nfrom launch.actions import DeclareLaunchArgument\n"
                  f"from launch.substitutions import LaunchConfiguration\n{header}\n\n\n"
                  f"def generate_launch_description():\n    return LaunchDescription([{before}{call}])\n")
        make_package(root, files={"launch/demo.launch.py": source,
                                  "config/params.yaml": "other:\n  ros__parameters:\n    rate: 1.0\n"})
        return [(issue["check"], issue["message"]) for issue in found(root)
                if issue["check"] in ("launch-executable", "parameter-section")]

    @pytest.mark.parametrize("header,name", [
        ("from launch_ros.actions import Node as RosNode", "RosNode"),
        ("from launch_ros.actions import LifecycleNode as LC", "LC"),
        ("from launch_ros.actions import Node\nRosNode = Node", "RosNode"),
        ("import launch_ros.actions as la", "la.Node"),
    ])
    def test_an_alias_of_a_launch_action_is_that_action(self, tmp_path, header, name):
        call = "(package='demo', executable='drvier', name='driver', namespace='', parameters=['config/params.yaml'])"
        plain = self.judged(tmp_path / "plain", "from launch_ros.actions import Node", "Node" + call)
        assert [check for check, _message in plain] == ["launch-executable", "parameter-section"]
        assert self.judged(tmp_path / "alias", header, name + call) == plain

    def test_an_alias_of_a_lifecycle_node_launches_a_lifecycle_node(self, tmp_path):
        text = launch("LC(package='demo', executable='driver', name='driver', namespace='')",
                      extra="from launch_ros.actions import LifecycleNode as LC")
        make_package(tmp_path, files={"demo/driver.py": LIFECYCLE_NODE, "launch/demo.launch.py": text})
        assert checks.launch_nodes(checks.find_packages(tmp_path)[0])[0].lifecycle_action is True

    @pytest.mark.parametrize("header,entry,before", [
        ("from launch.actions import DeclareLaunchArgument as Arg\n"
         "from launch.substitutions import LaunchConfiguration as Conf",
         "Conf('params')", "Arg('params', default_value='config/params.yaml'), "),
        ("from launch.substitutions import PathJoinSubstitution as Join\n"
         "from launch_ros.substitutions import FindPackageShare as Share",
         "Join([Share('demo'), 'config', 'params.yaml'])", ""),
        ("from launch_ros.parameter_descriptions import ParameterFile as File", "File('config/params.yaml')", ""),
    ], ids=["argument", "path", "parameter-file"])
    def test_aliased_substitutions_are_followed(self, tmp_path, header, entry, before):
        (check, message), = self.judged(
            tmp_path, "from launch_ros.actions import Node\n" + header,
            f"Node(package='demo', executable='driver', name='driver', parameters=[{entry}])", before)
        assert check == "parameter-section"
        assert ("(the default of the launch argument 'params')" in message) is bool(before)

    @pytest.mark.parametrize("header", [
        "from my_lib import ParameterFile", "import my_lib.files\nParameterFile = my_lib.files.ParameterFile",
        "try:\n    from my_lib import ParameterFile\nexcept ImportError:\n    from my_lib.old import ParameterFile"])
    def test_a_parameter_file_class_of_another_library_is_not_launchs(self, tmp_path, header):
        # It makes a file of its own, as nav2_common's RewrittenYaml does.
        assert self.judged(tmp_path, "from launch_ros.actions import Node\n" + header,
                           "Node(package='demo', executable='driver', name='driver', "
                           "parameters=[ParameterFile('config/params.yaml')])") == []

    @pytest.mark.parametrize("header,entry", [
        ("from launch_ros.parameter_descriptions import ParameterFile", "ParameterFile('config/params.yaml')"),
        ("try:\n    from launch_ros.parameter_descriptions import ParameterFile\nexcept ImportError:\n"
         "    from demo.compat import ParameterFile", "ParameterFile('config/params.yaml')"),
        ("try:\n    from launch_ros.parameter_descriptions import ParameterFile\nexcept ImportError:\n"
         "    from my_lib import ParameterFile", "ParameterFile('config/params.yaml')"),
        ("from demo.launch_common import PathJoinSubstitution, FindPackageShare",
         "PathJoinSubstitution([FindPackageShare('demo'), 'config', 'params.yaml'])"),
        ("from .launch_common import PathJoinSubstitution, FindPackageShare",
         "PathJoinSubstitution([FindPackageShare('demo'), 'config', 'params.yaml'])"),
        ("from launch_common import PathJoinSubstitution, FindPackageShare",
         "PathJoinSubstitution([FindPackageShare('demo'), 'config', 'params.yaml'])"),
        ("from os.path import join\nfrom ament_index_python.packages import get_package_share_directory",
         "join(get_package_share_directory('demo'), 'config', 'params.yaml')"),
    ], ids=["plain", "fallback-in-the-package", "fallback-elsewhere", "handed-on", "relative", "beside-the-launch-file",
            "not-launchs"])
    def test_path_builders_that_may_be_launchs_keep_their_finding(self, tmp_path, header, entry):
        call = f"Node(package='demo', executable='driver', name='driver', parameters=[{entry}])"
        source = launch(call, extra=header)
        make_package(tmp_path, files={"launch/demo.launch.py": source, "launch/launch_common.py": "import launch\n",
                                      "config/params.yaml": "other:\n  ros__parameters:\n    rate: 1.0\n"})
        issue, = found(tmp_path, "parameter-section")
        assert "node 'driver' is given config/params.yaml" in issue["message"]

    @pytest.mark.parametrize("header,name", [
        ("from my_lib import Node as RosNode", "RosNode"), ("from rclpy.node import Node as RosNode", "RosNode"),
        ("from launch_ros.actions import Node as Base\n\n\nclass Node(Base):\n    pass", "Node"),
        ("try:\n    from launch_ros.actions import Node as RosNode\nexcept ImportError:\n"
         "    from launch_ros.actions import LifecycleNode as RosNode", "RosNode"),
    ], ids=["library", "rclpy", "local-class", "two-actions"])
    def test_an_alias_that_is_not_known_to_be_a_node_is_left_alone(self, tmp_path, header, name):
        assert self.judged(tmp_path, header, f"{name}(package='demo', executable='drvier', name='driver', "
                                             "parameters=['config/params.yaml'])") == []
