"""A tree of several workspaces, and sources in every encoding Python and ROS 2 read.

A folder of worktrees side by side (each with its own src/) is not one
workspace: a package name used once in each is not a duplicate, and the
imports, interface definitions, endpoint names and QoS of one are not checked
against another's, nor against another's install space. Files that start with
a byte order mark, or declare their encoding on a coding line, are read as
Python and ROS 2 read them, and a file whose encoding cannot be used stops
only its own checks.
"""

import ast
import importlib.util
import json
import os
import shlex
import sys
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import launch_validator  # noqa: E402
import qos_audit  # noqa: E402
import skill_stop_hook  # noqa: E402
import skill_validate_hook  # noqa: E402
import source_encoding  # noqa: E402
import workspace_checks as checks  # noqa: E402
from scripts import skill_workspace_hook as hook  # noqa: E402
from tests.test_workspace_checks import LAUNCH, NODE, make_package  # noqa: E402

BOM = b"\xef\xbb\xbf"
BROKEN_LAUNCH = LAUNCH.replace("executable='driver'", "executable='other'")


@pytest.fixture(autouse=True)
def no_installed_sources(monkeypatch):
    monkeypatch.delenv("AMENT_PREFIX_PATH", raising=False)
    monkeypatch.delenv("PYTHONPATH", raising=False)


def with_bom(path):
    path.write_bytes(BOM + path.read_bytes())


def unread(root):
    scope = checks.Scope()
    issues, skipped, packages = checks.check_workspace(root, scope=scope)
    return issues, skipped, scope


def checks_of(issues):
    return sorted((issue["file"], issue["check"]) for issue in issues if issue["severity"] in ("error", "warning"))


# --- encodings ---------------------------------------------------------------------------------------------------

class TestByteOrderMark:
    def test_a_package_whose_files_start_with_a_bom_is_read_like_any_other(self, tmp_path):
        package = make_package(tmp_path / "src", files={"launch/demo.launch.py": LAUNCH,
                                                        "config/params.yaml": "driver:\n  ros__parameters:\n"
                                                                              "    rate: 10.0\n"})
        clean_issues, clean_skipped, _scope = unread(tmp_path)
        for relative in ("demo/driver.py", "launch/demo.launch.py", "setup.py", "package.xml",
                         "config/params.yaml"):
            with_bom(package / relative)
        issues, skipped, scope = unread(tmp_path)
        assert scope.unread == {} and skipped == clean_skipped == []
        assert checks_of(issues) == checks_of(clean_issues)

    def test_a_bom_setup_py_keeps_its_console_scripts(self, tmp_path):
        package = make_package(tmp_path / "src", files={"launch/demo.launch.py": BROKEN_LAUNCH})
        with_bom(package / "setup.py")
        loaded, = checks.find_packages(tmp_path)
        assert loaded.console_scripts == {"driver": ("demo.driver", "main")}
        # the launch file is still held to them: 'other' is not one
        assert ("src/demo/launch/demo.launch.py", "launch-executable") in checks_of(unread(tmp_path)[0])

    def test_the_qos_audit_reads_the_endpoints_of_a_bom_file(self, tmp_path):
        package = make_package(tmp_path / "src")
        with_bom(package / "demo" / "driver.py")
        report = qos_audit.scan(tmp_path)
        assert report.skipped == []
        assert sorted(endpoint.kind for endpoint in report.endpoints) == ["publisher", "subscription"]

    def test_the_launch_check_of_the_hook_reads_a_bom_launch_file(self, tmp_path):
        path = tmp_path / "bringup.py"
        path.write_bytes(BOM + b"def generate_launch_description():\n    return None\n")
        assert hook._is_launch_description(path)

    def test_the_edit_check_sees_a_ros_import_behind_a_bom(self, tmp_path):
        text = "\ufeffimport rclpy\nimport time\ntime.sleep(1)\n"
        assert skill_validate_hook._has_ros_marker(text, "node.py")
        path = tmp_path / "node.py"
        path.write_bytes(text.encode("utf-8"))
        assert skill_validate_hook._has_ros_marker(skill_validate_hook._read_head(str(path)), "node.py")
        assert skill_validate_hook.check_file(str(path)) == skill_validate_hook.check_content(text[1:], str(path))


class TestCodingLines:
    LATIN = b"# -*- coding: latin-1 -*-\n" + NODE.encode("utf-8").replace(b"'driver'", b"'dr\xefver'")

    def test_a_latin_1_coding_line_is_read_as_python_reads_it(self, tmp_path):
        package = make_package(tmp_path / "src")
        (package / "demo" / "driver.py").write_bytes(self.LATIN)
        issues, skipped, scope = unread(tmp_path)
        assert scope.unread == {} and skipped == []
        assert qos_audit.scan(tmp_path).skipped == []

    @pytest.mark.parametrize("raw,reason", [
        (BOM + b"# coding: latin-1\nx = 1\n", "its coding line cannot be used"),
        (b"# coding: no-such-codec\nx = 1\n", "its coding line cannot be used"),
        (b"# coding: base64\nx = 1\n", "its coding line names a codec that is not a text encoding"),
        (b"x = '\xe9'\n", "not valid UTF-8"),
        (b"x = 1\ny = 2\nz = '\xe9'\n", "not valid UTF-8"),
    ])
    def test_an_encoding_python_rejects_stops_only_that_file(self, tmp_path, raw, reason):
        package = make_package(tmp_path / "src", files={"launch/demo.launch.py": BROKEN_LAUNCH})
        (package / "demo" / "helper.py").write_bytes(raw)
        issues, skipped, scope = unread(tmp_path)
        assert scope.unread[str(package / "demo" / "helper.py")].startswith(reason)
        assert ("src/demo/launch/demo.launch.py", "launch-executable") in checks_of(issues)
        audit = qos_audit.scan(tmp_path)
        assert [item["reason"][:len(reason)] for item in audit.skipped] == [reason]
        assert len(audit.endpoints) == 2  # the node beside it is still read

    def test_every_reader_survives_a_codec_that_is_not_text(self, tmp_path):
        path = tmp_path / "demo.launch.py"
        path.write_bytes(b"# coding: base64\nfrom launch import LaunchDescription\n")
        assert skill_validate_hook.check_file(str(path)) == []
        issues, _skipped = skill_validate_hook._manual_check_files([str(path)])
        assert [issue["message"] for issue in issues] == [
            "Cannot read file: its coding line names a codec that is not a text encoding"]
        found = skill_stop_hook.validate_launch_file_syntax(str(path))
        assert [issue["severity"] for issue in found] == ["error"]
        result = launch_validator.validate_file(str(path))
        assert [issue.message.split(":")[0] for issue in result] == ["Cannot read file"]
        # judged by its text, so that the launch check names the coding line, as before 1.12.0
        (tmp_path / "helper.py").write_bytes(b"# coding: base64\ngenerate_launch_description\n")
        assert hook._is_launch_description(tmp_path / "helper.py")
        (tmp_path / "other.py").write_bytes(b"# coding: base64\nx = 1\n")
        assert not hook._is_launch_description(tmp_path / "other.py")


class TestSourceEncoding:
    @pytest.mark.parametrize("raw,python,text", [
        (BOM + b"a\r\nb\rc\n", False, "a\nb\nc\n"),
        (BOM + b"a\r\nb\n", True, "a\nb\n"),
        (b"# coding: latin-1\nx = '\xe9'\n", True, "# coding: latin-1\nx = '\xe9'\n"),
    ])
    def test_decode(self, raw, python, text):
        assert source_encoding.decode(raw, python) == text

    def test_a_bom_is_not_text_in_any_kind_of_file(self):
        assert source_encoding.decode_path("x.yaml", BOM + b"a: 1\n") == "a: 1\n"
        assert source_encoding.decode_path("x.py", BOM + b"a = 1\n") == "a = 1\n"
        assert source_encoding.strip_bom("\ufeffa") == "a" and source_encoding.strip_bom("a") == "a"

    def test_the_reason_names_the_encoding_that_failed(self):
        error = UnicodeDecodeError("cp1252", b"\x81", 0, 1, "undefined")
        assert source_encoding.reason(error) == "not valid cp1252"

    def test_it_needs_nothing_outside_the_standard_library(self):
        spec = importlib.util.find_spec("source_encoding")
        tree = ast.parse(Path(spec.origin).read_text(encoding="utf-8"))
        imported = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
                    for alias in node.names}
        imported |= {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        assert imported <= set(sys.stdlib_module_names)


# --- workspaces of one tree ---------------------------------------------------------------------------------------

def worktrees(root, *names, package="demo", **options):
    """One workspace per name, each with src/<package>; the paths of the packages."""
    return [make_package(root / name / "src", name=package, **options) for name in names]


class TestUnits:
    @pytest.mark.parametrize("relative,unit", [
        ("src/demo", "."),
        ("ws_a/src/demo", "ws_a"),
        ("ws/src/repo/src/iface", "ws"),  # a src/ inside the first does not start another workspace
        ("archive/run_1/demo", "."),
        ("out/x/benchsource/src/demo", "out/x/benchsource"),
        ("src", "."),
        (".", "."),
    ])
    def test_the_workspace_of_a_package(self, tmp_path, relative, unit):
        (tmp_path / relative).mkdir(parents=True, exist_ok=True)
        assert checks.workspace_unit(tmp_path, tmp_path / relative) == tmp_path / unit

    def test_a_repository_with_a_src_of_its_own_stays_in_the_workspace_above_it(self, tmp_path):
        (tmp_path / "roboto-dev" / "src" / "sequencer").mkdir(parents=True)
        camera = tmp_path / "roboto-dev" / "third_party" / "atom01_deploy" / "src" / "camera"
        camera.mkdir(parents=True)
        assert checks.workspace_unit(tmp_path, camera) == tmp_path / "roboto-dev"

    def test_a_package_with_a_src_directory_of_its_own_is_not_a_workspace(self, tmp_path):
        package = tmp_path / "archive" / "driver"
        (package / "src").mkdir(parents=True)
        assert checks.workspace_unit(tmp_path, package) == tmp_path

    def test_worktrees_side_by_side_do_not_share_a_name(self, tmp_path):
        worktrees(tmp_path, "roboto-dev", "roboto-perf", "roboto-x5base")
        issues, skipped, scope = unread(tmp_path)
        assert skipped == [] and not any("package name" in note for note in skipped)
        note, = scope.info
        assert note.startswith("checked as 3 separate workspaces, one for each folder with its own src/ "
                               "(roboto-dev/, roboto-perf/, roboto-x5base/)")
        assert not hook_contract_partial([note])

    def test_a_nested_src_stays_in_one_workspace(self, tmp_path):
        make_package(tmp_path / "ws" / "src", name="driver")
        make_package(tmp_path / "ws" / "src" / "repo" / "src", name="driver")
        _issues, skipped, scope = unread(tmp_path)
        assert scope.info == []
        assert skipped == ["package name 'driver' is used by 2 directories of one workspace (ws/src/driver, "
                           "ws/src/repo/src/driver): colcon cannot build or test them together; Python imports "
                           "and interface definitions that could come from any of the copies were not checked, the "
                           "other checks ran"]

    def test_copies_in_one_workspace_are_still_named(self, tmp_path):
        worktrees(tmp_path, "ws_a")
        make_package(tmp_path / "ws_a" / "src" / "old", name="demo")
        skipped = unread(tmp_path)[1]
        assert len(skipped) == 1 and "'demo' is used by 2 directories of one workspace" in skipped[0]

    def test_an_archive_without_src_is_one_workspace_with_the_root(self, tmp_path):
        make_package(tmp_path / "archive" / "a", name="demo")
        make_package(tmp_path / "archive" / "b", name="demo")
        worktrees(tmp_path, "ws_a")
        _issues, skipped, scope = unread(tmp_path)
        assert any("'demo' is used by 2 directories of one workspace (archive/a/demo, archive/b/demo)" in note
                   for note in skipped)
        assert scope.info[0].startswith("checked as 2 separate workspaces")

    def test_an_archive_with_its_own_src_is_a_workspace_of_its_own(self, tmp_path):
        worktrees(tmp_path, "roboto-dev", "mujoco_outputs/ink-speed/benchsource")
        skipped = unread(tmp_path)[1]
        assert skipped == []


QOS_NODE = """\
import rclpy
from rclpy.node import Node
from rclpy.qos import QoSProfile, DurabilityPolicy, ReliabilityPolicy
from std_msgs.msg import String


class Driver(Node):
    def __init__(self):
        super().__init__('driver')
        {line}


def main():
    rclpy.init()
"""
LATCHED = ("self.pub = self.create_publisher(String, 'map', QoSProfile(depth=1, "
           "durability=DurabilityPolicy.TRANSIENT_LOCAL, reliability=ReliabilityPolicy.RELIABLE))")
VOLATILE = "self.sub = self.create_subscription(String, 'map', self.on_map, 10)"
BEST_EFFORT_PUB = ("self.pub = self.create_publisher(String, 'scan', QoSProfile(depth=1, "
                   "reliability=ReliabilityPolicy.BEST_EFFORT))")
RELIABLE_SUB = ("self.sub = self.create_subscription(String, 'scan', self.on_scan, QoSProfile(depth=1, "
                "reliability=ReliabilityPolicy.RELIABLE))")


def qos_package(root, name, line):
    return make_package(root, name=name, files={f"{name}/driver.py": QOS_NODE.format(line=line)})


class TestQosWithinOneWorkspace:
    @pytest.mark.parametrize("publisher,subscription,check", [
        (LATCHED, VOLATILE, "qos-late-joiner"), (BEST_EFFORT_PUB, RELIABLE_SUB, "qos-incompatible")])
    def test_endpoints_of_two_workspaces_are_not_paired(self, tmp_path, publisher, subscription, check):
        qos_package(tmp_path / "ws_a" / "src", "talker", publisher)
        qos_package(tmp_path / "ws_b" / "src", "listener", subscription)
        assert [issue for issue in unread(tmp_path)[0] if issue["check"] == check] == []

    @pytest.mark.parametrize("publisher,subscription,check", [
        (LATCHED, VOLATILE, "qos-late-joiner"), (BEST_EFFORT_PUB, RELIABLE_SUB, "qos-incompatible")])
    def test_endpoints_of_one_workspace_still_are(self, tmp_path, publisher, subscription, check):
        qos_package(tmp_path / "ws_a" / "src", "talker", publisher)
        qos_package(tmp_path / "ws_a" / "src", "listener", subscription)
        found, = [issue for issue in unread(tmp_path)[0] if issue["check"] == check]
        assert found["file"] == "ws_a/src/listener/listener/driver.py"

    def test_a_cut_short_comparison_reports_none_of_the_workspaces(self, tmp_path, monkeypatch):
        qos_package(tmp_path / "ws_a" / "src", "talker", LATCHED)
        qos_package(tmp_path / "ws_a" / "src", "listener", VOLATILE)
        qos_package(tmp_path / "ws_b" / "src", "other", LATCHED)
        real = checks.check_qos
        calls = []

        def second_cut(root, packages=None, deadline=None):
            calls.append(packages)
            if len(calls) == 2:
                return [], ["time limit reached: QoS declarations were only partly compared, and none is reported"]
            return real(root, packages, deadline)

        monkeypatch.setattr(checks, "check_qos", second_cut)
        issues, skipped, _scope = unread(tmp_path)
        assert not [issue for issue in issues if issue["check"].startswith("qos")]
        assert "time limit reached: QoS declarations were only partly compared, and none is reported" in skipped


INTERFACE_NODE = """\
import rclpy
from rclpy.node import Node
from demo_msgs.msg import Cmd


class Driver(Node):
    def __init__(self):
        super().__init__('driver')
        self.sub = self.create_subscription(Cmd, 'cmd', self.on_cmd, 10)

    def on_cmd(self, msg):
        self.speed = msg.speed


def main():
    rclpy.init()
"""


def interface(root, field, name="demo_msgs"):
    package = root / name
    (package / "msg").mkdir(parents=True)
    (package / "package.xml").write_text(f'<?xml version="1.0"?>\n<package format="3">\n  <name>{name}</name>\n'
                                         '  <buildtool_depend>ament_cmake</buildtool_depend>\n</package>\n')
    (package / "msg" / "Cmd.msg").write_text(f"float64 {field}\n")
    return package


def consumer(root):
    return make_package(root, name="driver", depends=("rclpy", "demo_msgs"),
                        files={"driver/driver.py": INTERFACE_NODE})


def field_errors(issues):
    return sorted(issue["file"] for issue in issues if issue["check"] == "interface-field")


class TestInterfacesWithinOneWorkspace:
    def test_each_workspace_reads_its_own_definition(self, tmp_path):
        interface(tmp_path / "ws_a" / "src", "speed")
        consumer(tmp_path / "ws_a" / "src")
        interface(tmp_path / "ws_b" / "src", "velocity")
        consumer(tmp_path / "ws_b" / "src")
        assert field_errors(unread(tmp_path)[0]) == ["ws_b/src/driver/driver/driver.py"]

    def test_two_definitions_in_one_workspace_decide_nothing(self, tmp_path):
        interface(tmp_path / "ws" / "src", "velocity")
        interface(tmp_path / "ws" / "src" / "old", "velocity")
        consumer(tmp_path / "ws" / "src")
        assert field_errors(unread(tmp_path)[0]) == []

    def test_a_definition_in_another_workspace_is_not_replaced_by_an_install(self, tmp_path, monkeypatch):
        # ws_b uses demo_msgs from ws_a; an underlay copy of it may be of another release
        interface(tmp_path / "ws_a" / "src", "velocity")
        consumer(tmp_path / "ws_b" / "src")
        underlay = tmp_path / "opt"
        (underlay / "share" / "demo_msgs" / "msg").mkdir(parents=True)
        (underlay / "share" / "demo_msgs" / "msg" / "Cmd.msg").write_text("float64 velocity\n")
        monkeypatch.setenv("AMENT_PREFIX_PATH", str(underlay))
        assert field_errors(unread(tmp_path)[0]) == []


def install_space(prefix, field):
    """An install space with demo_msgs/msg/Cmd.msg."""
    target = prefix / "share" / "demo_msgs" / "msg"
    target.mkdir(parents=True)
    (target / "Cmd.msg").write_text(f"float64 {field}\n")
    return prefix


class TestInstallSpaces:
    def test_the_install_of_another_workspace_is_not_read(self, tmp_path, monkeypatch):
        consumer(tmp_path / "ws_a" / "src")
        consumer(tmp_path / "ws_b" / "src")
        installed = install_space(tmp_path / "ws_a" / "install", "velocity")
        monkeypatch.setenv("AMENT_PREFIX_PATH", str(installed))
        assert field_errors(unread(tmp_path)[0]) == ["ws_a/src/driver/driver/driver.py"]

    def test_an_underlay_outside_the_tree_serves_every_workspace(self, tmp_path, monkeypatch):
        consumer(tmp_path / "tree" / "ws_a" / "src")
        consumer(tmp_path / "tree" / "ws_b" / "src")
        monkeypatch.setenv("AMENT_PREFIX_PATH", str(install_space(tmp_path / "opt", "velocity")))
        assert field_errors(unread(tmp_path / "tree")[0]) == ["ws_a/src/driver/driver/driver.py",
                                                              "ws_b/src/driver/driver/driver.py"]

    def test_a_workspace_keeps_its_own_install_when_the_root_is_a_workspace_too(self, tmp_path, monkeypatch):
        make_package(tmp_path / "archived", name="old")  # no src/: the root is a workspace as well
        consumer(tmp_path / "ws_a" / "src")
        consumer(tmp_path / "ws_b" / "src")
        monkeypatch.setenv("AMENT_PREFIX_PATH", str(install_space(tmp_path / "ws_a" / "install", "velocity")))
        assert field_errors(unread(tmp_path)[0]) == ["ws_a/src/driver/driver/driver.py"]

    def test_one_workspace_reads_the_install_in_it(self, tmp_path, monkeypatch):
        consumer(tmp_path / "src")
        monkeypatch.setenv("AMENT_PREFIX_PATH", str(install_space(tmp_path / "install", "velocity")))
        assert field_errors(unread(tmp_path)[0]) == ["src/driver/driver/driver.py"]

    def test_a_python_path_of_another_workspace_is_not_read(self, tmp_path, monkeypatch):
        source = "import rclpy\nfrom helper import missing\n\n\ndef main():\n    rclpy.init()\n"
        for name in ("ws_a", "ws_b"):
            make_package(tmp_path / name / "src", files={"demo/driver.py": source})
        site = tmp_path / "ws_a" / "install" / "lib" / "python3.12" / "site-packages"
        site.mkdir(parents=True)
        (site / "helper.py").write_text("present = 1\n")
        monkeypatch.setenv("PYTHONPATH", str(site))
        imports = sorted(issue["file"] for issue in unread(tmp_path)[0] if "missing" in issue["message"])
        assert imports == ["ws_a/src/demo/demo/driver.py"]


class TestNamesWithinOneWorkspace:
    CLIENT = "self.cli = self.create_client(AddTwoInts, 'add_two_int')"
    SERVER = "self.srv = self.create_service(AddTwoInts, 'add_two_ints', self.on_add)"

    def node(self, line):
        return (f"import rclpy\nfrom rclpy.node import Node\nfrom example_interfaces.srv import AddTwoInts\n\n\n"
                f"class Driver(Node):\n    def __init__(self):\n        super().__init__('driver')\n"
                f"        {line}\n\n\ndef main():\n    rclpy.init()\n")

    def test_endpoint_names_of_two_workspaces_are_not_compared(self, tmp_path):
        make_package(tmp_path / "ws_a" / "src", name="client", files={"client/driver.py": self.node(self.CLIENT)})
        make_package(tmp_path / "ws_b" / "src", name="server", files={"server/driver.py": self.node(self.SERVER)})
        assert [issue for issue in unread(tmp_path)[0] if issue["check"] == "name-mismatch"] == []

    def test_endpoint_names_of_one_workspace_are(self, tmp_path):
        make_package(tmp_path / "ws_a" / "src", name="client", files={"client/driver.py": self.node(self.CLIENT)})
        make_package(tmp_path / "ws_a" / "src", name="server", files={"server/driver.py": self.node(self.SERVER)})
        assert [issue["check"] for issue in unread(tmp_path)[0] if issue["check"] == "name-mismatch"] == [
            "name-mismatch"]


def hook_contract_partial(notes):
    import hook_contract
    return hook_contract.is_partial(notes)


class TestFileLimitNote:
    def test_the_note_says_how_to_check_everything(self, tmp_path, monkeypatch):
        monkeypatch.setattr(checks, "MAX_FILES_PER_PACKAGE", 2)
        root = tmp_path / "my ws"
        make_package(root / "src", files={"config/a.yaml": "", "config/b.yaml": ""})
        scope = checks.Scope()
        _issues, skipped, _packages = checks.check_workspace(root, exclude=["artifacts", "log dir"], scope=scope)
        assert skipped == ["src/demo: more than 2 files; file discovery stopped at 2, and the rest were not read"]
        assert hook_contract_partial(skipped)
        command, = [note for note in scope.info if note.startswith("to check without")]
        assert not hook_contract_partial([command])
        words = shlex.split(command.split("run: ", 1)[1])
        assert words == ["python3", str(ROOT / "scripts" / "workspace_checks.py"), str(root.resolve()),
                         "--exclude", "artifacts", "--exclude", "log dir", "--full"]

    def test_the_command_is_given_once_for_every_package_and_the_package_limit(self, tmp_path, monkeypatch):
        monkeypatch.setattr(checks, "MAX_FILES_PER_PACKAGE", 2)
        monkeypatch.setattr(checks, "MAX_PACKAGES", 2)
        for name in ("a", "b", "c"):
            make_package(tmp_path / "src", name=name, files={"config/x.yaml": "", "config/y.yaml": ""})
        scope = checks.Scope()
        checks.check_workspace(tmp_path, scope=scope)
        assert len([note for note in scope.info if note.startswith("to check without")]) == 1

    def test_the_cli_prints_the_notes(self, tmp_path, monkeypatch, capsys):
        worktrees(tmp_path, "ws_a", "ws_b")
        assert checks.main([str(tmp_path), "--json"]) == 0
        report = json.loads(capsys.readouterr().out)
        assert report["notes"][0].startswith("checked as 2 separate workspaces")
        checks.main([str(tmp_path)])
        assert "[NOTE] checked as 2 separate workspaces" in capsys.readouterr().out


# --- the workspace hook's report ----------------------------------------------------------------------------------

def report_of(root, monkeypatch, capsys, **environment):
    monkeypatch.setenv("SKILL_WORKSPACE", str(root))
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    hook.main()
    return json.loads(capsys.readouterr().out)


class TestHookReport:
    def test_each_state_says_its_workspace_and_the_other_copies(self, tmp_path, monkeypatch, capsys):
        worktrees(tmp_path, "ws_a", "ws_b")
        report = report_of(tmp_path, monkeypatch, capsys)
        assert report["version"] == "1.10.0" and report["root"] == os.path.realpath(tmp_path)
        assert report["workspaces"] == ["ws_a", "ws_b"] and report["not_searched"] == []
        assert report["notes"][0].startswith("checked as 2 separate workspaces")
        assert report["checks_skipped"] == []
        places = {state["path"]: (state["workspace"], state["same_name"]) for state in report["package_state"]}
        assert places == {"ws_a/src/demo": ("ws_a", ["ws_b/src/demo"]), "ws_b/src/demo": ("ws_b", ["ws_a/src/demo"])}

    def test_a_copy_with_too_many_files_still_counts_as_a_copy(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(checks, "MAX_FILES_PER_PACKAGE", 6)
        make_package(tmp_path / "ws_a" / "src")
        make_package(tmp_path / "ws_b" / "src", files={f"config/{n}.yaml": "" for n in range(8)})
        report = report_of(tmp_path, monkeypatch, capsys)
        state, = report["package_state"]  # the large copy has no state
        assert state["path"] == "ws_a/src/demo" and state["same_name"] == ["ws_b/src/demo"]

    def test_a_search_that_stopped_short_knows_no_copies(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(checks, "MAX_PACKAGES", 1)
        make_package(tmp_path / "src", name="a")
        make_package(tmp_path / "src", name="b")
        report = report_of(tmp_path, monkeypatch, capsys)
        assert [state["same_name"] for state in report["package_state"]] == [None]

    def test_exclusions_are_listed_for_colcon(self, tmp_path, monkeypatch, capsys):
        make_package(tmp_path / "src")
        make_package(tmp_path / "artifacts")
        (tmp_path / "skip").mkdir()
        (tmp_path / "skip" / "COLCON_IGNORE").write_text("")
        report = report_of(tmp_path, monkeypatch, capsys, ROS2_SKILL_WORKSPACE_EXCLUDE="artifacts")
        assert report["not_searched"] == ["artifacts"]  # an ignore marker stops colcon as well

    def test_external_findings_do_not_crowd_out_the_workspaces_own(self, tmp_path, monkeypatch, capsys):
        # Of one severity, the workspace's own are kept first.
        own = {"file": "src/demo/setup.py", "line": 1, "severity": "warning", "check": "install-rules",
               "message": "launch/ is not installed"}
        outside = [{"file": f"src/third_party/lib{n:02d}/x.py", "line": n, "severity": "warning",
                    "check": "imports", "message": "x"} for n in range(hook.MAX_ISSUES)]

        def survey(path, deadline=None, scope=None, record=None):
            record.publish(issues=outside + [own])
            return outside + [own], [], []

        monkeypatch.setattr(hook, "_survey", survey)
        report = report_of(tmp_path, monkeypatch, capsys)
        assert report["issues"][0] == dict(own, external=False) and len(report["issues"]) == hook.MAX_ISSUES
        assert report["status"] == "pass"
        assert report["checks_skipped"] == ["1 further findings are not listed (1 of them in external code)"]

    def test_an_external_error_is_not_left_out_for_warnings(self, tmp_path, monkeypatch, capsys):
        own = [{"file": f"src/demo/x{n:02d}.py", "line": 1, "severity": "warning", "check": "c", "message": "m"}
               for n in range(hook.MAX_ISSUES)]
        outside = {"file": "vendor/lib/x.py", "line": 1, "severity": "error", "check": "c", "message": "m"}
        monkeypatch.setattr(hook, "_survey", lambda path, deadline=None, scope=None, record=None: (
            [outside] + own, [], []))
        report = report_of(tmp_path, monkeypatch, capsys)
        # The error that fails the report is listed, after the workspace's own findings.
        assert report["issues"][-1] == dict(outside, external=True) and report["status"] == "fail"
        assert report["checks_skipped"] == ["1 further findings are not listed"]

    def test_errors_fill_the_limit_before_any_warning(self, tmp_path, monkeypatch, capsys):
        own = {"file": "src/demo/x.py", "line": 1, "severity": "warning", "check": "c", "message": "m"}
        outside = [{"file": f"vendor/lib{n:02d}/x.py", "line": 1, "severity": "error", "check": "c", "message": "m"}
                   for n in range(hook.MAX_ISSUES)]
        monkeypatch.setattr(hook, "_survey", lambda path, deadline=None, scope=None, record=None: (
            [own] + outside, [], []))
        report = report_of(tmp_path, monkeypatch, capsys)
        assert [issue["severity"] for issue in report["issues"]] == ["error"] * hook.MAX_ISSUES
        assert report["checks_skipped"] == ["1 further findings are not listed"]


@pytest.mark.parametrize("file,external", [
    ("ws/src/third_party/lib/x.py", True), ("roboto-dev/third_party/atom01_deploy/src/camera/a.py", True),
    ("src/Vendor/x.py", True), ("src/deps/x/y.py", True), ("src/demo/vendor.py", False),
    ("src/external_tools/x.py", False), ("src/demo/x.py", False), (None, False),
])
def test_external_directories(file, external):
    import hook_contract
    assert hook_contract.is_external(file) is external


def test_the_full_workspace_report_stays_inside_the_adapter_limit(tmp_path):
    """The real hook, as the adapter starts it, on a tree like the one in the field report."""
    for name in ("roboto-dev", "roboto-drawing-quality", "roboto-perf-review", "roboto-x5base"):
        worktrees(tmp_path, name, package="roboto_task_sequencer")
    make_package(tmp_path / "mujoco_outputs" / "ink-speed" / "benchsource" / "src", name="roboto_task_sequencer")
    make_package(tmp_path / "roboto-dev" / "third_party" / "atom01_deploy" / "src", name="camera",
                 files={"launch/camera.launch.py": BROKEN_LAUNCH.replace("'demo'", "'camera'")})
    with_bom(tmp_path / "roboto-dev" / "src" / "roboto_task_sequencer" / "roboto_task_sequencer" / "driver.py")
    start = time.monotonic()
    env = {key: value for key, value in os.environ.items()
           if key not in ("SKILL_WORKSPACE", "CLAUDE_PROJECT_DIR", "AMENT_PREFIX_PATH", "PYTHONPATH")}
    env["SKILL_WORKSPACE"] = str(tmp_path)
    import subprocess
    done = subprocess.run([sys.executable, "-B", str(ROOT / "scripts" / "skill_workspace_hook.py")], input="",
                          capture_output=True, text=True, env=env, timeout=12)
    assert time.monotonic() - start < 12
    report = json.loads(done.stdout)
    assert report["checks_skipped"] == []  # no duplicate, nothing unread
    assert report["workspaces"] == ["mujoco_outputs/ink-speed/benchsource", "roboto-dev",
                                    "roboto-drawing-quality", "roboto-perf-review", "roboto-x5base"]
    camera, = [issue for issue in report["issues"] if issue["check"] == "launch-executable"]
    assert camera["file"].startswith("roboto-dev/third_party/")


# --- found in review ----------------------------------------------------------------------------------------------

class TestLaunchFilesWithACodingLinePythonRejects:
    BODY = (b"from launch import LaunchDescription\n\n\ndef generate_launch_description():\n"
            b"    return LaunchDescription([])\n")

    @pytest.mark.parametrize("header", [b"# -*- coding: foo -*-\n", b"# coding: undefined\n",
                                        b"# coding: base64\n"])
    def test_the_workspace_report_still_names_them(self, tmp_path, monkeypatch, capsys, header):
        package = make_package(tmp_path / "src", installed=("launch",))
        (package / "launch").mkdir(exist_ok=True)
        (package / "launch" / "bringup_launch.py").write_bytes(header + self.BODY)
        report = report_of(tmp_path, monkeypatch, capsys)
        assert report["status"] == "fail"
        assert "src/demo/launch/bringup_launch.py" in [issue["file"] for issue in report["issues"]
                                                       if issue["severity"] == "error"]

    def test_an_undefined_codec_stops_only_that_file(self, tmp_path):
        path = tmp_path / "bad_launch.py"
        path.write_bytes(b"# coding: undefined\n" + self.BODY)
        assert [issue.message.split(":")[0] for issue in launch_validator.validate_file(str(path))] == [
            "Cannot read file"]
        assert launch_validator._is_launch_candidate(str(path), path.name)
        assert [issue["severity"] for issue in skill_stop_hook.validate_launch_file_syntax(str(path))] == ["error"]
        with pytest.raises(UnicodeError) as caught:
            source_encoding.decode(path.read_bytes(), True)
        assert source_encoding.reason(caught.value) == "its coding line names a codec that cannot decode it"

    def test_a_nul_byte_is_a_syntax_error_on_every_python(self, tmp_path, monkeypatch):
        path = tmp_path / "nul.launch.py"
        path.write_bytes(self.BODY + b"x = 1\x00\n")

        def parse(*args, **kwargs):  # what ast.parse raises for it before Python 3.12
            raise ValueError("source code string cannot contain null bytes")

        # only in the two readers: pytest itself parses with ast to show a failure
        for module in (launch_validator, skill_stop_hook):
            monkeypatch.setattr(module, "ast", types.SimpleNamespace(
                **dict({name: getattr(ast, name) for name in dir(ast) if not name.startswith("__")}, parse=parse)))
        assert [issue.severity for issue in launch_validator.validate_file(str(path))] == ["error"]
        assert [issue["message"] for issue in skill_stop_hook.validate_launch_file_syntax(str(path))] == [
            "Syntax error: source code string cannot contain null bytes"]


class TestInstallSpacesBehindALink:
    def test_a_linked_install_of_another_workspace_is_not_read(self, tmp_path, monkeypatch):
        tree = tmp_path / "tree"
        source = "import rclpy\nfrom helper import missing\n\n\ndef main():\n    rclpy.init()\n"
        for name in ("ws_a", "ws_b"):
            make_package(tree / name / "src", files={"demo/driver.py": source})
        disk = tmp_path / "nvme" / "ws_a_install"
        site = disk / "lib" / "python3.12" / "site-packages"
        site.mkdir(parents=True)
        (site / "helper.py").write_text("present = 1\n")
        (tree / "ws_a" / "install").symlink_to(disk)
        monkeypatch.setenv("PYTHONPATH", str(tree / "ws_a" / "install" / "lib" / "python3.12" / "site-packages"))
        imports = sorted(issue["file"] for issue in unread(tree)[0] if "missing" in issue["message"])
        assert imports == ["ws_a/src/demo/demo/driver.py"]
        # and the same through AMENT_PREFIX_PATH, for interface definitions
        monkeypatch.delenv("PYTHONPATH")
        consumer(tree / "ws_c" / "src")
        install_space(disk, "velocity")
        monkeypatch.setenv("AMENT_PREFIX_PATH", str(tree / "ws_a" / "install"))
        assert "ws_c/src/driver/driver/driver.py" not in field_errors(unread(tree)[0])

    def test_each_install_entry_is_placed_once_per_run(self, tmp_path, monkeypatch):
        prefixes = []
        for number in range(40):
            prefix = tmp_path / "opt" / f"p{number:02d}"
            prefix.mkdir(parents=True)
            prefixes.append(str(prefix))
        prefixes.append(str(install_space(tmp_path / "opt" / "msgs", "velocity")))
        for name in ("ws_a", "ws_b", "ws_c"):
            consumer(tmp_path / "tree" / name / "src")
        monkeypatch.setenv("AMENT_PREFIX_PATH", os.pathsep.join(prefixes))
        assert len(field_errors(unread(tmp_path / "tree")[0])) == 3
        assert checks._owner.cache_info().misses <= len(prefixes)


class TestNamesCutShort:
    def test_a_cut_in_a_later_workspace_reports_none(self, tmp_path, monkeypatch):
        node = TestNamesWithinOneWorkspace().node
        make_package(tmp_path / "ws_a" / "src", name="client",
                     files={"client/driver.py": node(TestNamesWithinOneWorkspace.CLIENT)})
        make_package(tmp_path / "ws_a" / "src", name="server",
                     files={"server/driver.py": node(TestNamesWithinOneWorkspace.SERVER)})
        make_package(tmp_path / "ws_b" / "src", name="other")
        real, calls = checks.check_names, []

        def second_cut(packages, deadline=None, skipped=None):
            calls.append(packages)
            if len(calls) == 2:
                skipped.append("time limit reached: endpoint names were only partly compared, and none is reported")
                return []
            return real(packages, deadline, skipped)

        monkeypatch.setattr(checks, "check_names", second_cut)
        issues, skipped, _scope = unread(tmp_path)
        assert [issue for issue in issues if issue["check"] == "name-mismatch"] == []
        assert "time limit reached: endpoint names were only partly compared, and none is reported" in skipped


class TestUnitsNote:
    def test_a_root_without_src_is_not_called_a_folder_with_one(self, tmp_path):
        worktrees(tmp_path, "roboto-dev", "roboto-perf")
        make_package(tmp_path / "tools", name="loose")
        note, = unread(tmp_path)[2].info
        assert note.startswith("checked as 3 separate workspaces, one for each folder with its own src/ "
                               "(roboto-dev/, roboto-perf/), and one for the packages outside them (./): ")

    def test_a_root_with_src_is_one_workspace_with_everything_below(self, tmp_path):
        worktrees(tmp_path, "roboto-dev")
        make_package(tmp_path / "src", name="top")
        assert unread(tmp_path)[2].info == []

    def test_a_src_below_the_roots_starts_no_other_workspace(self, tmp_path):
        make_package(tmp_path / "src", name="top")
        make_package(tmp_path / "archive" / "x" / "src", name="old")  # src/ below the root's: one workspace
        make_package(tmp_path / "tools", name="loose")
        assert unread(tmp_path)[2].info == []


class TestFullRunWithManyExclusions:
    def test_the_command_names_how_many_exclusions_to_add(self, tmp_path, monkeypatch):
        monkeypatch.setattr(checks, "MAX_FILES_PER_PACKAGE", 2)
        make_package(tmp_path / "src", files={"config/a.yaml": "", "config/b.yaml": ""})
        exclude = [f"mujoco_outputs/ink-speed-2026120{n:02d}/benchsource" for n in range(20)]
        scope = checks.Scope()
        checks.check_workspace(tmp_path, exclude=exclude, scope=scope)
        note, = [note for note in scope.info if note.startswith("to check without")]
        assert note.endswith(f"{checks.full_run_command(tmp_path.resolve())}, with --exclude DIR added for each "
                             "of the 20 directories excluded now")


class TestHookReportPastAStall:
    @pytest.fixture
    def held(self):
        import threading
        release = threading.Event()
        yield release
        release.set()

    def test_a_stalled_check_keeps_what_the_search_found(self, tmp_path, monkeypatch, capsys, held):
        worktrees(tmp_path, "wt1", "wt2")
        rules, seen = checks.check_install_rules, []

        def slow(package):
            seen.append(package)
            if len(seen) == 2:
                held.wait(30)
            return rules(package)

        monkeypatch.setattr(checks, "check_install_rules", slow)
        monkeypatch.setattr(hook, "TIME_LIMIT", 0.5)
        monkeypatch.setattr(hook, "GRACE", 0.3)
        report = report_of(tmp_path, monkeypatch, capsys)
        assert report["packages"] == 2 and report["workspaces"] == ["wt1", "wt2"]
        assert report["notes"][0].startswith("checked as 2 separate workspaces")
        assert report["root"] == os.path.realpath(tmp_path)

    def test_the_root_is_not_resolved_again_past_a_stall(self, tmp_path, monkeypatch, capsys, held):
        monkeypatch.setattr(hook, "_collect", lambda workspace, deadline, record: held.wait(30))
        monkeypatch.setattr(hook, "TIME_LIMIT", 0.2)
        monkeypatch.setattr(hook, "GRACE", 0.2)
        resolved = []
        monkeypatch.setattr(os.path, "realpath", lambda path, *a, **k: resolved.append(path) or str(path))
        report = report_of(tmp_path, monkeypatch, capsys)
        assert report["root"] == os.path.abspath(tmp_path) and str(tmp_path) not in map(str, resolved)


class TestDeeplyNestedSources:
    BODY = ("from launch import LaunchDescription\n\n\ndef generate_launch_description():\n"
            "    return LaunchDescription([])\n")

    def test_python_reads_it_but_the_walk_is_too_deep(self, tmp_path):
        path = tmp_path / "deep.launch.py"
        path.write_text(self.BODY + "x = " + "+".join(["1"] * 2000) + "\n")
        assert [(issue.severity, issue.message) for issue in launch_validator.validate_file(str(path))] == [
            ("info", "Not checked: an expression is nested too deeply for this check")]
        assert skill_stop_hook.validate_launch_file_syntax(str(path)) == []

    @pytest.mark.parametrize("error", [RecursionError, MemoryError])
    def test_python_cannot_parse_it(self, tmp_path, monkeypatch, error):
        path = tmp_path / "deep.launch.py"
        path.write_text(self.BODY)

        def parse(*args, **kwargs):
            raise error("too deep")

        for module in (launch_validator, skill_stop_hook, checks, qos_audit):
            monkeypatch.setattr(module, "ast", types.SimpleNamespace(
                **dict({name: getattr(ast, name) for name in dir(ast) if not name.startswith("__")}, parse=parse)))
        assert [issue.message for issue in launch_validator.validate_file(str(path))] == [
            "Syntax error: too deeply nested for Python to parse"]
        assert launch_validator._is_launch_candidate(str(path), "deep_launch.py")
        assert [issue["severity"] for issue in skill_stop_hook.validate_launch_file_syntax(str(path))] == ["error"]
        assert checks._parse(self.BODY) is None
        node = tmp_path / "node.py"
        node.write_text("import rclpy\nself.create_publisher(String, 't', 10)\n")
        assert [item["reason"] for item in qos_audit.scan(tmp_path).skipped] == ["Python parse error (line None)"]


class TestFullRunNoteWithALongRoot:
    def test_no_count_of_exclusions_when_there_are_none(self, tmp_path):
        root = tmp_path.joinpath(*["d" * 200] * 3)
        notes = []
        checks._note_full_run(root, [], notes)
        assert notes[0].endswith(checks.full_run_command(root)) and "excluded now" not in notes[0]

    def test_exclusions_are_kept_when_dropping_them_would_not_make_it_fit(self, tmp_path):
        root = tmp_path.joinpath(*["d" * 200] * 3)
        notes = []
        checks._note_full_run(root, ["a", "b"], notes)
        assert notes[0].endswith(checks.full_run_command(root, ["a", "b"]))


class TestNulBytesOnEveryRelease:
    @staticmethod
    def answer(raw):
        try:
            return source_encoding.decode(raw, True)
        except source_encoding.DECODE_ERRORS as exc:
            return source_encoding.reason(exc)

    @pytest.mark.parametrize("raw,result", [(b"\xff\xfe\x00", "not valid UTF-8"), (b"x = 1\x00\n", "x = 1\x00\n")])
    def test_a_release_that_refuses_them_before_decoding_gives_the_same_answer(self, monkeypatch, raw, result):
        expected = self.answer(raw)

        def refuse(data):  # Python 3.14
            raise SyntaxError("source code cannot contain null bytes")

        monkeypatch.setattr(source_encoding.importlib.util, "decode_source", refuse)
        assert self.answer(raw) == expected == result

    def test_another_syntax_error_is_still_raised(self, monkeypatch):
        def refuse(data):
            raise SyntaxError("unknown encoding: foo")

        monkeypatch.setattr(source_encoding.importlib.util, "decode_source", refuse)
        with pytest.raises(SyntaxError):
            source_encoding.decode(b"x = 1\n", True)


# --- external code in the report and the command line ------------------------------------------------------------

class TestExternalFindingsComeLast:
    # deps/ sorts before src/: a sort by severity and file alone lists the
    # external finding first.
    EXTERNAL = "roboto-dev/deps/atom01_deploy/src/camera/launch/camera.launch.py"

    def tree(self, root):
        make_package(root / "roboto-dev" / "deps" / "atom01_deploy" / "src", name="camera",
                     files={"launch/camera.launch.py": BROKEN_LAUNCH.replace("'demo'", "'camera'")})
        for name in ("arm", "zeta"):
            make_package(root / "roboto-dev" / "src", name=name,
                         files={f"launch/{name}.launch.py": BROKEN_LAUNCH.replace("'demo'", f"'{name}'")})

    def test_the_workspace_check_lists_its_own_findings_first(self, tmp_path):
        self.tree(tmp_path)
        files = [issue["file"] for issue in unread(tmp_path)[0] if issue["check"] == "launch-executable"]
        assert files == ["roboto-dev/src/arm/launch/arm.launch.py", "roboto-dev/src/zeta/launch/zeta.launch.py",
                         self.EXTERNAL]

    def test_an_external_error_follows_a_warning_of_the_workspace(self):
        own = {"file": "src/demo/setup.py", "line": 3, "severity": "warning"}
        outside = {"file": "vendor/lib/x.py", "line": 1, "severity": "error"}
        assert sorted([outside, own], key=checks.finding_order) == [own, outside]

    def test_the_command_line_puts_them_under_a_heading(self, tmp_path, capsys):
        self.tree(tmp_path)
        (tmp_path / "roboto-dev" / "src" / "arm" / "arm" / "bad.py").write_text("def broken(:\n")
        assert checks.main([str(tmp_path)]) == 1
        lines = capsys.readouterr().out.splitlines()
        head = lines.index("  " + checks.EXTERNAL_HEAD)
        assert all("/deps/" not in line for line in lines[:head])
        assert lines[head + 1].startswith("    [ERROR  ] " + self.EXTERNAL)
        assert sum(line.strip() == checks.EXTERNAL_HEAD for line in lines) == 1
        # The notes that follow are about the whole check, not under the heading.
        notes = [line for line in lines[head + 1:] if "src/arm/arm/bad.py" in line]
        assert notes and all(line.startswith("  [") for line in notes)

    def test_no_heading_without_external_findings(self, tmp_path, capsys):
        make_package(tmp_path / "src", files={"launch/demo.launch.py": BROKEN_LAUNCH})
        checks.main([str(tmp_path)])
        assert checks.EXTERNAL_HEAD not in capsys.readouterr().out

    def test_a_package_checked_by_itself_is_not_external_by_its_own_name(self, tmp_path, capsys):
        package = make_package(tmp_path, name="vendor",
                               files={"launch/v.launch.py": BROKEN_LAUNCH.replace("'demo'", "'vendor'")})
        assert checks.main([str(package)]) == 1
        out = capsys.readouterr().out
        assert "  [ERROR  ] vendor/launch/v.launch.py" in out and checks.EXTERNAL_HEAD not in out
        _issues, _skipped, packages = checks.check_workspace(package)
        test = checks.external_test(packages)
        assert not test("vendor/launch/v.launch.py") and test("vendor/third_party/x/y.py")
        assert not test("vendor/vendor/driver.py") and test("vendor/vendor/third_party/x.py")
        assert not test(None) and checks.external_test([]) is checks._is_external

    def test_the_hook_report_lists_its_own_findings_first(self, tmp_path, monkeypatch, capsys):
        self.tree(tmp_path)
        report = report_of(tmp_path, monkeypatch, capsys)
        files = [issue["file"] for issue in report["issues"]]
        assert files[-1] == self.EXTERNAL and all("/deps/" not in file for file in files[:-1])

    def test_the_hook_does_not_count_a_package_checked_by_itself_as_external(self, tmp_path, monkeypatch, capsys):
        broken = BROKEN_LAUNCH.replace("'demo'", "'vendor'")
        files = {f"launch/v{number}.launch.py": broken for number in range(hook.MAX_ISSUES + 3)}
        package = make_package(tmp_path, name="vendor", files=files)
        report = report_of(package, monkeypatch, capsys)
        left = [note for note in report["checks_skipped"] if "further findings are not listed" in note]
        assert left and "external code" not in left[0]


# --- review of 1.12.1: what is kept, and how it is shown -----------------------------------------------------------

def adapter(root, cache, event, **payload):
    """One event of the real Claude Code adapter, which runs the real workspace hook on *root*."""
    import subprocess
    env = {key: value for key, value in os.environ.items()
           if key not in ("SKILL_WORKSPACE", "AMENT_PREFIX_PATH", "PYTHONPATH", "ROS2_SKILL_WORKSPACE")}
    env.update(CLAUDE_PROJECT_DIR=str(root), XDG_CACHE_HOME=str(cache))
    body = {"hook_event_name": event, "cwd": str(root), "session_id": "review-1", **payload}
    if event == "SessionStart":
        body["source"] = "startup"
    done = subprocess.run([sys.executable, "-B", str(ROOT / "scripts" / "claude_hook.py"), event],
                          input=json.dumps(body), capture_output=True, text=True, env=env, timeout=30)
    return json.loads(done.stdout) if done.stdout.strip() else {}


class TestWhatTheLimitKeeps:
    """An error is never left out of the report for a warning, wherever its code comes from."""

    def tree(self, root, own):
        for number in range(own):  # one warning each: launch/ is not installed
            name = f"p{number:02d}"
            make_package(root / "src", name=name, installed=(),
                         files={f"launch/{name}.launch.py": LAUNCH.replace("'demo'", f"'{name}'")})
        make_package(root / "deps", name="cam",
                     files={"launch/cam.launch.py": BROKEN_LAUNCH.replace("'demo'", "'cam'")})

    def test_an_external_error_is_kept_beside_more_than_40_warnings(self, tmp_path, monkeypatch, capsys):
        self.tree(tmp_path, hook.MAX_ISSUES)
        report = report_of(tmp_path, monkeypatch, capsys)
        assert report["status"] == "fail" and len(report["issues"]) == hook.MAX_ISSUES
        assert [issue["severity"] for issue in report["issues"]].count("warning") == hook.MAX_ISSUES - 1
        # Kept by severity, shown with the workspace's own first.
        assert report["issues"][-1]["file"] == "deps/cam/launch/cam.launch.py"
        left, = [note for note in report["checks_skipped"] if "further findings are not listed" in note]
        assert left == "1 further findings are not listed"

    def test_the_adapter_hands_that_error_over(self, tmp_path):
        self.tree(tmp_path / "ws", hook.MAX_ISSUES)
        output = adapter(tmp_path / "ws", tmp_path / "cache", "Stop")  # no record of the start: all handed over
        assert output["decision"] == "block" and "deps/cam/launch/cam.launch.py:7" in output["reason"]

    def test_a_package_checked_by_itself_keeps_its_error_in_external_code(self, tmp_path, monkeypatch, capsys):
        package = make_package(tmp_path, name="vendor")
        real = checks.check_workspace

        def more(*args, **kwargs):
            issues, skipped, packages = real(*args, **kwargs)
            own = [{"file": f"vendor/vendor/m{number:02d}.py", "line": 1, "severity": "warning",
                    "check": "blocking-call", "message": f"warning {number}"} for number in range(hook.MAX_ISSUES)]
            outside = {"file": "vendor/third_party/lib/x.py", "line": 1, "severity": "error",
                       "check": "launch-executable", "message": "error in external code"}
            return issues + own + [outside], skipped, packages

        monkeypatch.setattr(checks, "check_workspace", more)
        report = report_of(package, monkeypatch, capsys)
        assert report["issues"][-1]["message"] == "error in external code"
        assert report["issues"][-1]["external"] is True and report["issues"][0]["external"] is False


class TestAPackageCheckedByItself:
    """Whether a finding is in external code does not depend on its package's state being recorded."""

    def test_past_300_files_its_findings_are_still_its_own(self, tmp_path):
        files = {f"zz_data/f{number:03d}.txt": "x" for number in range(301)}
        files["launch/v.launch.py"] = BROKEN_LAUNCH.replace("'demo'", "'deps'")
        package = make_package(tmp_path, name="deps", files=files)
        cache = tmp_path / "cache"
        adapter(package, cache, "SessionStart")
        message = adapter(package, cache, "Stop")["systemMessage"]
        assert "deps/launch/v.launch.py:7" in message and "In external code" not in message

    def test_the_report_says_it_for_each_finding(self, tmp_path, monkeypatch, capsys):
        files = {f"zz_data/f{number:03d}.txt": "x" for number in range(301)}
        files["launch/v.launch.py"] = BROKEN_LAUNCH.replace("'demo'", "'deps'")
        package = make_package(tmp_path, name="deps", files=files)
        report = report_of(package, monkeypatch, capsys)
        assert report["package_state"] == []  # more than 300 files: no state is recorded
        assert "deps/launch/v.launch.py" in [issue["file"] for issue in report["issues"]]
        assert [issue["external"] for issue in report["issues"]] == [False] * len(report["issues"])

    def test_the_command_line_json_says_it_too(self, tmp_path, capsys):
        TestExternalFindingsComeLast().tree(tmp_path)
        checks.main([str(tmp_path), "--json"])
        issues = json.loads(capsys.readouterr().out)["issues"]
        assert [issue["external"] for issue in issues] == [False, False, True]

    def test_only_the_python_package_of_its_name_is_the_package_itself(self, tmp_path):
        package = make_package(tmp_path / "ws" / "src", name="camera")
        package.rename(package.parent / "vendor")  # directory vendor, package camera
        _issues, _skipped, packages = checks.check_workspace(tmp_path / "ws")
        test = checks.external_test(packages)
        assert not test("src/vendor/launch/a.launch.py") and not test("src/vendor/camera/x.py")
        assert test("src/vendor/vendor/x.py") and test("src/vendor/third_party/x.py")


# --- a package.xml of another kind (A2-7) --------------------------------------------------------------------------

# PECL and PEAR write package.xml too (pear.php.net/dtd/package-2.0, package-1.0).
PECL_2 = ('<?xml version="1.0" encoding="UTF-8"?>\n'
          '<package packagerversion="1.10.13" version="2.0" xmlns="http://pear.php.net/dtd/package-2.0">\n'
          ' <name>apcu</name>\n <channel>pecl.php.net</channel>\n <summary>APCu</summary>\n</package>\n')
PEAR_1 = ('<?xml version="1.0" encoding="UTF-8"?>\n<package version="1.0">\n <name>Foo</name>\n'
          ' <summary>Foo</summary>\n <release><version>1.0</version></release>\n</package>\n')


@pytest.mark.parametrize("manifest", [PECL_2, PEAR_1], ids=["PECL 2.0", "PEAR 1.0"])
def test_a_php_package_manifest_is_neither_a_package_nor_left_unread(tmp_path, manifest):
    make_package(tmp_path / "src")
    (tmp_path / "php" / "ext").mkdir(parents=True)
    (tmp_path / "php" / "ext" / "package.xml").write_text(manifest)
    issues, skipped, scope = unread(tmp_path)
    assert [package.name for package in checks.find_packages(tmp_path)] == ["demo"]
    assert skipped == [] and not any("php" in issue["file"] for issue in issues)


@pytest.mark.parametrize("manifest,shape", [
    (PECL_2, False), (PEAR_1, False),
    ('<package format="3"><name>a</name></package>', True),
    ('<package format="2" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"><name>a</name></package>', True),
    ('<package format="4"><name>a</name></package>', None),
    ('<package><name>a</name><buildtool_depend>ament_cmake</buildtool_depend></package>', True),
    ('<package><name>a</name><buildtool_depend>catkin</buildtool_depend></package>', True),
    ('<package><name>a</name></package>', None),
    ('<manifest><name>a</name></manifest>', False),
    ('<package format="3"><name>a</name>', None),
])
def test_what_a_manifest_tells_of_its_kind(tmp_path, manifest, shape):
    sys.path.insert(0, str(ROOT / "scripts"))
    import hook_contract
    sys.path.pop(0)
    (tmp_path / "package.xml").write_text(manifest)
    assert hook_contract.ros_manifest_shape(str(tmp_path / "package.xml")) is shape
