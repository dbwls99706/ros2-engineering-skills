"""IncludeLaunchDescription: which file launch loads, and what launch_validator says about a path that is written out.

A launch file that includes itself is also run, with stand-ins for launch: a
model that loads included files as launch does, and counts the loads.
"""

import errno
import os
import sys
import types
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import launch_validator  # noqa: E402
from scripts import skill_workspace_hook  # noqa: E402
from tests.test_launch_validator import run_script  # noqa: E402
from tests.test_workspace_checks import make_package  # noqa: E402

HEAD = """from launch import LaunchDescription
from launch.actions import (DeclareLaunchArgument, GroupAction, IncludeLaunchDescription, OpaqueFunction,
                            RegisterEventHandler, TimerAction)
from launch.conditions import IfCondition
from launch.event_handlers import OnProcessExit
from launch.launch_description_sources import (AnyLaunchDescriptionSource, FrontendLaunchDescriptionSource,
                                               LaunchDescriptionSource, PythonLaunchDescriptionSource)
from launch.launch_description_sources import PythonLaunchDescriptionSource as Source
from launch.substitutions import LaunchConfiguration, ThisLaunchFileDir
from launch_xml.launch_description_sources import XMLLaunchDescriptionSource
from launch_yaml.launch_description_sources import YAMLLaunchDescriptionSource
from my_robot.state import first
from my_robot.sources import OwnLaunchDescriptionSource

"""
ENTRY = "\n\ndef generate_launch_description():\n"
SELF = "IncludeLaunchDescription(PythonLaunchDescriptionSource(ME))"


def written(program, path):
    """The launch file of *program*: ME is its own path, HERE its directory, SELF an include of itself."""
    return HEAD + program.replace("SELF", SELF).replace("ME", repr(str(path))).replace(
        "HERE", repr(str(path.parent)))


def including(call):
    return f"{ENTRY}    return LaunchDescription([{call}])\n"


def write(directory, program, name="main.launch.py"):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(written(program, path), encoding="utf-8")
    return path


def findings(path):
    return [(issue.severity, issue.message) for issue in launch_validator.validate_file(str(path))
            if issue.severity != "info"]


# ------------------------------------------------ a file that includes itself

FORMS = {  # name -> (program, severity)
    "in the list": (including("SELF"), "error"),
    "a condition does not stop it": (including(SELF[:-1] + ", condition=IfCondition('false'))"), "error"),
    "nor does one around it": (including("GroupAction([SELF], condition=IfCondition('false'))"), "error"),
    "at module level": (f"\nld = LaunchDescription([SELF]){ENTRY}    return ld\n", "error"),
    "in a helper": (f"\n\ndef parts():\n    return [SELF]{ENTRY}    return LaunchDescription(parts())\n", "error"),
    "through another name": ("\n\ndef make():\n    return LaunchDescription([SELF])\n\n\n"
                             "generate_launch_description = make\n", "error"),
    "in a lambda": ("\ngenerate_launch_description = lambda: LaunchDescription([SELF])\n", "error"),
    "added": (f"{ENTRY}    ld = LaunchDescription()\n    ld.add_action(SELF)\n    return ld\n", "error"),
    "in a timer": (including("TimerAction(period=5.0, actions=[SELF])"), "error"),
    "in an event handler": (including("RegisterEventHandler(OnProcessExit(on_exit=[SELF]))"), "error"),
    "in an OpaqueFunction": (
        f"\n\ndef setup(context):\n    return [SELF]{including('OpaqueFunction(function=setup)')}", "error"),
    "after an early return": (f"{ENTRY}    if not first():\n        return LaunchDescription([])\n"
                              "    return LaunchDescription([SELF])\n", "warning"),
    "in a conditional expression": (f"{ENTRY}    return LaunchDescription([SELF] if first() else [])\n", "warning"),
    "behind and": (f"{ENTRY}    return LaunchDescription(first() and [SELF] or [])\n", "warning"),
    "in an if": (f"{ENTRY}    ld = LaunchDescription()\n    if first():\n        ld.add_action(SELF)\n    return ld\n",
                 "warning"),
    "in a for loop": (f"{ENTRY}    ld = LaunchDescription()\n    for _ in range(first()):\n"
                      "        ld.add_action(SELF)\n    return ld\n", "warning"),
    "in a while loop": (f"{ENTRY}    ld = LaunchDescription()\n    while first():\n        ld.add_action(SELF)\n"
                        "        break\n    return ld\n", "warning"),
    "in a match": (f"{ENTRY}    ld = LaunchDescription()\n    match first():\n        case True:\n"
                   "            ld.add_action(SELF)\n    return ld\n", "warning"),
    "in a try": (f"{ENTRY}    ld = LaunchDescription()\n    try:\n        [0][not first()]\n"
                 "        ld.add_action(SELF)\n    except IndexError:\n        pass\n    return ld\n", "warning"),
    "in a comprehension": (f"{ENTRY}    return LaunchDescription([SELF for _ in range(first())])\n", "warning"),
    "in the lambda of an event handler": (
        including("RegisterEventHandler(OnProcessExit(on_exit=lambda event, context: SELF if first() else None))"),
        "warning"),
    "an OpaqueFunction does look at the condition": (
        "\n\ndef setup(context):\n"
        "    return [IncludeLaunchDescription(PythonLaunchDescriptionSource(ME), condition=IfCondition("
        "LaunchConfiguration('more')), launch_arguments={'more': 'false'}.items())]"
        + including("DeclareLaunchArgument('more', default_value='true', description='d'), "
                    "OpaqueFunction(function=setup)"), "warning"),
    "so does what it calls": (
        "\n\ndef parts():\n"
        "    return [IncludeLaunchDescription(PythonLaunchDescriptionSource(ME), condition=IfCondition("
        "LaunchConfiguration('more')), launch_arguments={'more': 'false'}.items())]\n\n\n"
        "def setup(context):\n    return parts()"
        + including("DeclareLaunchArgument('more', default_value='true', description='d'), "
                    "OpaqueFunction(function=setup)"), "warning"),
}


class Endless(Exception):
    pass


class Model:
    """launch, as far as includes go: which files it loads for a description."""

    def __init__(self, path):
        self.code = compile(path.read_text(encoding="utf-8"), str(path), "exec")
        self.path, self.loads, self.values = str(path), 0, {}

    def load(self, path):
        assert path == self.path
        self.loads += 1
        if self.loads > 20:
            raise Endless
        names = {"__name__": "main", "__file__": path}
        with mock.patch.dict(sys.modules, self.modules()):
            exec(self.code, names)
            return names["generate_launch_description"]()

    def modules(self):
        def action(kind):
            return lambda given=None, **named: types.SimpleNamespace(kind=kind, given=given, **named)

        class Description(types.SimpleNamespace):
            def __init__(self, given=()):
                super().__init__(kind="description", given=list(given))

            def add_action(self, one):
                self.given.append(one)

        found = {}
        for line in HEAD.replace("\n                ", " ").splitlines():
            if line:
                module, names = line.replace("(", "").replace(")", "").split(" import ")
                found.setdefault(module[5:], types.ModuleType(module[5:])).__dict__.update(
                    {name.split(" as ")[0].strip(): action(name.split(" as ")[0].strip())
                     for name in names.split(",")})
        found["launch"].LaunchDescription = Description
        found["my_robot.state"].first = lambda: self.loads == 1
        return dict(found, my_robot=types.ModuleType("my_robot"), launch_xml=types.ModuleType("launch_xml"),
                    launch_yaml=types.ModuleType("launch_yaml"))

    def parts(self, one):
        """What *one* holds, without running anything."""
        given = one.given if one.given is not None else getattr(one, "actions", getattr(one, "on_exit", None))
        return given if isinstance(given, list) else [given] if hasattr(given, "kind") else []

    def look_for_arguments(self, one):
        """get_launch_arguments(): every include is loaded, whatever its condition."""
        for part in self.parts(one):
            if part.kind == "IncludeLaunchDescription":
                self.look_for_arguments(self.load(part.given.given))
            self.look_for_arguments(part)

    def start(self, one):
        condition = getattr(one, "condition", None)
        if condition is not None:
            text = getattr(condition.given, "given", None)
            if (self.values[text] if text else condition.given) != "true":
                return
        if one.kind == "DeclareLaunchArgument":
            self.values.setdefault(one.given, one.default_value)
        elif one.kind == "IncludeLaunchDescription":
            self.values.update(getattr(one, "launch_arguments", ()))
            description = self.load(one.given.given)
            self.look_for_arguments(description)
            self.start(description)
        elif one.kind == "OpaqueFunction":
            for part in one.function(None):
                self.start(part)
        elif callable(getattr(one, "on_exit", None)):
            part = one.on_exit(None, None)
            if part is not None:
                self.start(part)
        else:
            for part in self.parts(one):
                self.start(part)

    def ends(self):
        try:
            description = self.load(self.path)
            self.look_for_arguments(description)
            self.start(description)
        except Endless:
            return False
        return True


@pytest.mark.parametrize("name", FORMS)
def test_a_file_that_includes_itself(tmp_path, name):
    program, severity = FORMS[name]
    path = write(tmp_path, program)
    assert Model(path).ends() == (severity == "warning")
    (found, message), = [one for one in findings(path) if "hardcoded string" not in one[1]]
    assert found == severity and "Circular include" in message and str(path) in message
    assert ("The condition= does not stop that" in message) == ("condition does" in name or "nor does" in name)


def test_an_include_that_is_built_for_nothing_keeps_its_error(tmp_path):
    """A known limit: the check does not see that launch never gets this one."""
    path = write(tmp_path, f"{ENTRY}    unused = SELF\n    return LaunchDescription([])\n")
    assert Model(path).ends()
    assert [severity for severity, _ in findings(path)] == ["error"]


OWN_PATH = {  # every way to write the source of an absolute path
    "keyword": "IncludeLaunchDescription(PythonLaunchDescriptionSource(launch_file_path=ME))",
    "both keywords": "IncludeLaunchDescription(launch_description_source="
                     "PythonLaunchDescriptionSource(launch_file_path=ME))",
    "Any": "IncludeLaunchDescription(AnyLaunchDescriptionSource(ME))",
    "Any, keyword": "IncludeLaunchDescription(AnyLaunchDescriptionSource(launch_file_path=ME))",
    "alias": "IncludeLaunchDescription(Source(ME))",
    "alias, keyword": "IncludeLaunchDescription(Source(launch_file_path=ME))",
    "text": "IncludeLaunchDescription(ME)",
    "text, keyword": "IncludeLaunchDescription(launch_description_source=ME)",
    "list": "IncludeLaunchDescription(PythonLaunchDescriptionSource([HERE, '/main.launch.py']))",
    "tuple": "IncludeLaunchDescription(PythonLaunchDescriptionSource((HERE, '/', 'main.launch.py')))",
    "bare list": "IncludeLaunchDescription([HERE, '/main.launch.py'])",
    "with dots": "IncludeLaunchDescription(PythonLaunchDescriptionSource(HERE '/../launch/main.launch.py'))",
}


@pytest.mark.parametrize("form", OWN_PATH)
def test_each_way_to_write_the_own_path(tmp_path, form):
    (severity, message), = findings(write(tmp_path / "launch", including(OWN_PATH[form])))
    assert severity == "error" and message.startswith("Circular include detected")


@pytest.mark.parametrize("name, text", [
    ("launch.launch_description_sources.PythonLaunchDescriptionSource", "import launch\n"),
    ("sources.AnyLaunchDescriptionSource", "import launch.launch_description_sources as sources\n"),
    ("PythonLaunchDescriptionSource", "from launch.launch_description_sources import *\n")])
def test_the_class_is_found_by_its_import(tmp_path, name, text):
    path = tmp_path / "main.launch.py"
    path.write_text(f"{text}from launch import LaunchDescription\nfrom launch.actions import IncludeLaunchDescription\n"
                    f"{ENTRY}    return LaunchDescription([IncludeLaunchDescription({name}({str(path)!r}))])\n",
                    encoding="utf-8")
    assert [severity for severity, _ in findings(path)] == ["error"]


@pytest.mark.parametrize("link", [os.symlink, os.link])
def test_a_link_to_the_file_is_the_file(tmp_path, link):
    path = write(tmp_path, including("IncludeLaunchDescription(PythonLaunchDescriptionSource(HERE '/same.launch.py'))"))
    try:
        link(path, tmp_path / "same.launch.py")
    except (OSError, NotImplementedError):
        pytest.skip("this system makes no such link")
    for one in (path, tmp_path / "same.launch.py"):
        (severity, message), = findings(one)
        assert severity == "error" and "same.launch.py' is this file" in message


@pytest.mark.parametrize("source", ["XML", "YAML", "Frontend"])
@pytest.mark.parametrize("how", ["", "launch_file_path="])
def test_a_source_of_another_format_is_not_circular(tmp_path, source, how):
    path = write(tmp_path, including(f"IncludeLaunchDescription({source}LaunchDescriptionSource({how}ME))"))
    (severity, message), = findings(path)
    assert severity == "warning" and "Circular" not in message and f"{source}LaunchDescriptionSource" in message


# ------------------------------------------------ other absolute paths

def absolute(given):
    return including(f"IncludeLaunchDescription(PythonLaunchDescriptionSource(launch_file_path={given}))")


@pytest.mark.parametrize("call", [
    "PythonLaunchDescriptionSource(launch_file_path=HERE '/child.launch.py')",
    "PythonLaunchDescriptionSource(HERE '/child.launch.py')", "XMLLaunchDescriptionSource(HERE '/child.launch.xml')",
    "PythonLaunchDescriptionSource(LaunchConfiguration('file'))",
    "PythonLaunchDescriptionSource([ThisLaunchFileDir(), '/main.launch.py'])",
    "PythonLaunchDescriptionSource(*[ME])", "PythonLaunchDescriptionSource(**{'launch_file_path': ME})",
    "LaunchDescriptionSource(ME)", "OwnLaunchDescriptionSource(ME)", "OwnLaunchDescriptionSource('main.launch.py')"])
def test_a_file_that_exists_or_a_path_that_is_not_read(tmp_path, call):
    for name in ("child.launch.py", "child.launch.xml"):
        (tmp_path / name).write_text("", encoding="utf-8")
    assert findings(write(tmp_path, including(f"IncludeLaunchDescription({call})"))) == []


@pytest.mark.parametrize("make, said", [
    (lambda path: None, "but the file was not found"),
    (lambda path: path.symlink_to(path.parent / "gone.launch.py"), "but the file was not found"),
    (lambda path: path.symlink_to(path), "which cannot be read here"),
    (lambda path: path.mkdir(), "which is a directory"),
    (lambda path: os.mkfifo(path), "which is not a regular file"),  # type: ignore[attr-defined]
], ids=["missing", "broken link", "link to itself", "directory", "pipe"])
def test_a_path_that_is_no_file(tmp_path, make, said):
    try:
        make(tmp_path / "child.launch.py")
    except (AttributeError, NotImplementedError, OSError):
        pytest.skip("this system makes no such file")
    (severity, message), = findings(write(tmp_path, absolute("HERE '/child.launch.py'")))
    assert severity == "warning" and said in message and "child.launch.py" in message


def test_a_file_that_is_used_as_a_directory(tmp_path):
    (severity, message), = findings(write(tmp_path, absolute("ME '/child.launch.py'")))
    assert severity == "warning" and "but the file was not found" in message


def test_a_file_that_may_not_be_reached_is_not_called_missing(tmp_path, monkeypatch):
    path = write(tmp_path, absolute("HERE '/private/child.launch.py'"))
    stat = os.stat

    def refuse(given, *args, **kwargs):
        if "private" in str(given):
            raise PermissionError(errno.EACCES, "Permission denied", given)
        return stat(given, *args, **kwargs)

    monkeypatch.setattr(os, "stat", refuse)
    (severity, message), = findings(path)
    assert severity == "warning" and "cannot be read here: Permission denied" in message
    assert "not found" not in message


# ------------------------------------------------ relative paths

def workspace(tmp_path, program):
    """Two different files of one name, and a child beside each of them."""
    for name in ("main.launch.py", "only_here.launch.py"):
        write(tmp_path / "run", ENTRY + "    return LaunchDescription([])\n", name)
    write(tmp_path / "pkg" / "launch", ENTRY + "    return LaunchDescription([])\n", "child.launch.py")
    return write(tmp_path / "pkg" / "launch", program)


@pytest.mark.parametrize("given, beside", [
    ("'main.launch.py'", True), ("'./main.launch.py'", True), ("'child.launch.py'", True),
    ("'../launch/child.launch.py'", True), ("'launch/child.launch.py'", False), ("'../other.launch.py'", False),
    ("'only_here.launch.py'", False), ("'~/main.launch.py'", False), ("['launch/', 'child.launch.py']", False)])
@pytest.mark.parametrize("call", ["PythonLaunchDescriptionSource({})", "Source(launch_file_path={})", "{}"])
def test_a_relative_path_is_one_warning(tmp_path, given, beside, call):
    path = workspace(tmp_path, including(f"IncludeLaunchDescription({call.format(given)})"))
    (severity, message), = findings(path)
    assert severity == "warning" and "current working directory" in message and "get_package_share_directory" in message
    assert ("not found next to this file" in message) == (not beside)


def test_the_directory_that_the_check_runs_in_changes_nothing(tmp_path, monkeypatch):
    path = workspace(tmp_path, including(SELF.replace("ME", "'main.launch.py'")))
    said = set()
    for directory in ("run", "pkg", "pkg/launch"):
        monkeypatch.chdir(tmp_path / directory)
        result = run_script(str(path))
        assert result.returncode == 0, result.stdout
        said.add(result.stdout)
    assert len(said) == 1 and said.pop().count("[WARNING]") == 1


@pytest.mark.parametrize("given", ["''", "[]", "['', '']"])
def test_an_empty_path_is_said_to_be_empty(tmp_path, given):
    (severity, message), = findings(write(tmp_path, absolute(given)))
    assert severity == "warning" and "empty path" in message


# ------------------------------------------------ the workspace check

@pytest.mark.parametrize("program, errors", [
    (including("SELF"), 1), (FORMS["at module level"][0], 1), (including(OWN_PATH["keyword"]), 1),
    (including(SELF.replace("ME", "'demo.launch.py'")), 0), (FORMS["in an if"][0], 0)])
def test_the_workspace_report_has_the_errors_and_only_these(tmp_path, program, errors):
    path = tmp_path / "demo" / "launch" / "demo.launch.py"
    make_package(tmp_path, installed=("launch",), files={"launch/demo.launch.py": written(program, path)})
    issues, _skipped, _count = skill_workspace_hook.collect(str(tmp_path))
    issues = [issue for issue in issues if issue["check"] == "launch"]
    assert [issue["severity"] for issue in issues] == ["error"] * errors
    assert all("Circular include" in issue["message"] for issue in issues)
    assert run_script(str(path)).returncode == errors
