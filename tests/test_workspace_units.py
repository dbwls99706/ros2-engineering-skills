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
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

from tests.timing import cpu_clock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import launch_validator  # noqa: E402
import qos_audit  # noqa: E402
import skill_stop_hook  # noqa: E402
import skill_validate_hook  # noqa: E402
import source_encoding  # noqa: E402
import workspace_checks as checks  # noqa: E402
from scripts import skill_workspace_hook as hook  # noqa: E402
from tests.test_workspace_checks import (  # noqa: E402
    LAUNCH, NODE, deep_alias_overrides, make_package)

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

    # What the compiler of every release reads: bytes that are not UTF-8 above or behind the coding line.
    @pytest.mark.parametrize("codec", ["cp949", "euc-kr"])
    @pytest.mark.parametrize("lines", [
        ["# 주행 노드", "# -*- coding: {} -*-", "x = 1"], ["# -*- coding: {} -*- 주행", "x = 1"],
        ["", "# vim: set fileencoding={} : 주행", "x = '주행'"],
    ], ids=["above", "behind", "second-line"])
    def test_a_coding_line_counts_for_the_bytes_around_it(self, codec, lines):
        text = "\n".join(lines).format(codec) + "\n"
        raw = text.replace("\n", "\r\n").encode(codec)
        compile(raw, "x.py", "exec")
        assert source_encoding.decode(raw, True) == text

    @pytest.mark.parametrize("raw", [
        "# 주행\nx = 1\n# coding: cp949\n".encode("cp949"), "x = 1\n# coding: cp949\n# 주행\n".encode("cp949"),
        "# 주행\n# coding: utf-8\n".encode("cp949"), "# 주행\n# coding: no-such\n".encode("cp949"),
        BOM + "# 주행\n# coding: cp949\n".encode("cp949"),
    ], ids=["third-line", "below-code", "utf-8", "unknown", "byte-order-mark"])
    def test_no_other_coding_line_does(self, raw):
        with pytest.raises(source_encoding.DECODE_ERRORS):
            source_encoding.decode(raw, True)

    def test_a_bom_is_not_text_in_any_kind_of_file(self):
        assert source_encoding.decode_path("x.yaml", BOM + b"a: 1\n") == "a: 1\n"
        assert source_encoding.decode_path("x.py", BOM + b"a = 1\n") == "a = 1\n"
        assert source_encoding.strip_bom("\ufeffa") == "a" and source_encoding.strip_bom("a") == "a"

    def test_the_reason_names_the_encoding_that_failed(self):
        error = UnicodeDecodeError("cp1252", b"\x81", 0, 1, "undefined")
        assert source_encoding.reason(error) == "not valid cp1252"

    def test_it_needs_nothing_outside_the_standard_library(self):
        # The module itself imports the standard library only; PyYAML is imported
        # inside the YAML loader, which says when it is missing (next test).
        spec = importlib.util.find_spec("source_encoding")
        tree = ast.parse(Path(spec.origin).read_text(encoding="utf-8"))

        def roots(nodes):
            found = {alias.name.split(".")[0] for node in nodes if isinstance(node, ast.Import)
                     for alias in node.names}
            return found | {node.module.split(".")[0] for node in nodes if isinstance(node, ast.ImportFrom)}
        assert roots(tree.body) <= set(sys.stdlib_module_names)
        assert roots(ast.walk(tree)) - set(sys.stdlib_module_names) <= {"yaml"}

    def test_yaml_value_failure_wording_is_shared(self):
        # validate_skill and eval_runner do not import this module (the installers import
        # validate_skill); the words for a value PyYAML fails to build are the same.
        yaml = pytest.importorskip("yaml")
        import eval_runner
        import validate_skill
        text = "a: !!bool maybe\n"
        _documents, failure = source_encoding.load_yaml(text, "generic")
        with pytest.raises(ValueError) as validated:
            validate_skill.yaml_object(text)
        with pytest.raises(ValueError) as evaluated:
            eval_runner._load_config(yaml, text, yaml.SafeLoader)
        assert str(failure) == source_encoding.YAML_VALUE_FAILURE + " (line 1): KeyError"
        assert str(validated.value) == str(evaluated.value) == source_encoding.YAML_VALUE_FAILURE + ": KeyError"

    def test_a_repeated_key_is_refused_for_yaml_cpp_files_only(self):
        pytest.importorskip("yaml")
        text = "a:\n  x: 1\n  y: 2\n  x: 3\n"
        documents, failure = source_encoding.load_yaml(text, "generic")
        assert documents is None and failure.line == 4 and not failure.syntax
        assert failure.error.problem == "found the key 'x' a second time"
        # A parameter file may repeat a key: rcl reads both copies, and callers have their own reader for that.
        documents, failure = source_encoding.load_yaml(text)
        assert failure is None and documents == [{"a": {"x": 3, "y": 2}}]
        assert list(source_encoding.every_pair(documents[0]["a"])) == [("x", 1), ("x", 3), ("y", 2)]
        assert list(source_encoding.every_pair(documents[0])) == [("a", {"x": 3, "y": 2})]

    def test_ros_params_reads_keys_as_written(self):
        pytest.importorskip("yaml")
        assert source_encoding.load_yaml("on:\n  ros__parameters:\n    x: on\n", single=True) == (
            {"on": {"ros__parameters": {"x": True}}}, None)
        documents, failure = source_encoding.load_yaml("017: 1\n2026-02-30: 2026-02-30\n~: null\n")
        assert failure is None and documents == [{"017": 1, "2026-02-30": "2026-02-30", "~": None}]

    def test_ros_params_leaves_the_shared_safe_loader_alone(self):
        yaml = pytest.importorskip("yaml")
        source_encoding.load_yaml("a: 2026-12-19\n")
        assert yaml.safe_load("a: 2026-12-19\n")["a"].year == 2026
        assert yaml.safe_load("on: 1\n") == {True: 1}

    @pytest.mark.parametrize("text,syntax,line", [
        ("a: [unclosed\n", True, 2),
        ("a: !custom 3\n", False, 1),
        ("? [a, b]\n: 1\n", False, 1),
        (b"a: \xff\n", True, None),  # a ReaderError has no mark
    ])
    def test_failures_say_what_kind_they_are(self, text, syntax, line):
        pytest.importorskip("yaml")
        documents, failure = source_encoding.load_yaml(text)
        assert documents is None and failure.syntax is syntax and failure.line == line
        assert str(failure).startswith(source_encoding.YAML_VALUE_FAILURE) is not syntax

    def test_recursive_and_merged_aliases_load(self):
        pytest.importorskip("yaml")
        (loop,), failure = source_encoding.load_yaml("a: &x [1, *x]\n")
        assert failure is None and loop["a"][1] is loop["a"]
        (merged,), failure = source_encoding.load_yaml("b: &b {x: 1}\nc:\n  <<: *b\n  y: 2\n")
        assert failure is None and merged["c"] == {"x": 1, "y": 2}

    # The names below are those rcl_yaml_param_parser gives on Humble, Jazzy, Kilted, Lyrical and Rolling.
    @pytest.mark.parametrize("text,sections", [
        ("a:\n  ros__parameters:\n    x: 1\n    y: 2\n", {"a": {"x": 3, "y": 4}}),
        ("a:\n  b:\n    c:\n      d:\n        e:\n          ros__parameters:\n            x: 1\n",
         {"a/b/c/d/e": {"x": 7}}),
        # A node below a node, in both orders.
        ("a:\n  ros__parameters:\n    x: 1\n  b:\n    ros__parameters:\n      y: 1\n",
         {"a": {"x": 3}, "a/b": {"y": 6}}),
        ("a:\n  b:\n    ros__parameters:\n      y: 1\n  ros__parameters:\n    x: 1\n",
         {"a/b": {"y": 4}, "a": {"x": 6}}),
        # What is written twice is read as one; the last line counts.
        ("a:\n  ros__parameters:\n    x: 1\na:\n  ros__parameters:\n    y: 1\n    x: 2\n", {"a": {"y": 6, "x": 7}}),
        ("a:\n  ros__parameters:\n    x: 1\n  ros__parameters:\n    y: 1\n", {"a": {"x": 3, "y": 5}}),
        ("n:\n  a:\n    ros__parameters:\n      x: 1\nn:\n  a:\n    ros__parameters:\n      y: 1\n",
         {"n/a": {"x": 4, "y": 8}}),
        ("n/a:\n  ros__parameters:\n    x: 1\nn:\n  a:\n    ros__parameters:\n      y: 1\n", {"n/a": {"x": 3, "y": 7}}),
        # The end of a nested key takes one part off the name, not the key.
        ("n:\n  b/c:\n    ros__parameters:\n      x: 1\n  a:\n    ros__parameters:\n      x: 1\n",
         {"n/b/c": {"x": 4}, "n/b/a": {"x": 7}}),
        ("b/c:\n  ros__parameters:\n    x: 1\na:\n  ros__parameters:\n    x: 1\n", {"b/c": {"x": 3}, "a": {"x": 6}}),
        # Groups are left out, and what looks like a key in a value or in a group is none of the section.
        ("a:\n  ros__parameters:\n    g:\n      x: 1\n    t: |\n      x: 1\n    x: 1\n", {"a": {"t": 5, "x": 7}}),
        ("a:\n  ros__parameters:\n    # \u2028 \x85\n    x: 1\n    y: 1\n", {"a": {"x": 4, "y": 5}}),
        ("a:\n  ros__parameters:\n", {}), ("a: 1\n", {}), ("ros__parameters:\n  x: 1\n", {}),
        ("- a\n", None), ("", None), ("a: &x\n  ros__parameters:\n    x: 1\nb: *x\n", None),
    ])
    def test_the_sections_of_a_parameter_file_are_those_rcl_reads(self, text, sections):
        pytest.importorskip("yaml")
        assert source_encoding.parameter_sections(text) == (sections, None)

    def test_a_parameter_file_that_cannot_be_read_says_why(self):
        pytest.importorskip("yaml")
        sections, failure = source_encoding.parameter_sections("a: [unclosed\n")
        assert sections is None and failure.syntax
        sections, failure = source_encoding.parameter_sections("a:\n  ros__parameters:\n    x: !!bool maybe\n")
        assert sections is None and not failure.syntax and failure.line == 3

    def test_unknown_profile_is_a_caller_error(self):
        pytest.importorskip("yaml")
        with pytest.raises(ValueError):
            source_encoding._loader("other")

    @pytest.mark.parametrize("value,converted,types", [
        (__import__("datetime").date(2026, 12, 19), "2026-12-19", ["timestamp"]),
        (b"hi", "aGk=", ["binary"]),
        ({"b", "a"}, ["a", "b"], ["set"]),
        (float("-inf"), "-.inf", ["float"]),
        ({1: [1.5, None, True]}, {"1": [1.5, None, True]}, ["key"]),
        (complex(1, 2), "(1+2j)", ["complex"]),
    ])
    def test_json_value(self, value, converted, types):
        assert source_encoding.json_value(value, [100]) == (converted, types)

    def test_json_value_stops_at_a_cycle_and_at_the_budget(self):
        loop: list = [1]
        loop.append(loop)
        with pytest.raises(source_encoding.ValueBudgetExceeded, match="recursive alias"):
            source_encoding.json_value(loop, [100])
        with pytest.raises(source_encoding.ValueBudgetExceeded, match="budget"):
            source_encoding.json_value(list(range(10)), [5])

    def test_json_value_reads_a_value_nested_to_the_limit_and_refuses_one_deeper(self):
        levels = source_encoding.JSON_DEPTH_LIMIT - 2  # below the innermost list and its set
        value: object = [{"b", "a"}, float("inf")]
        for _ in range(levels):
            value = [value]
        converted, types = source_encoding.json_value(value, [10 * levels])
        assert json.loads(json.dumps(converted, indent=2)) == converted
        depth = 0
        while isinstance(converted, list) and len(converted) == 1:
            converted, depth = converted[0], depth + 1
        assert depth == levels and converted == [["a", "b"], ".inf"] and types == ["float", "set"]
        with pytest.raises(source_encoding.ValueBudgetExceeded, match="nested more than"):
            source_encoding.json_value([value], [10 * levels])

    @pytest.mark.no_cover
    def test_json_value_refuses_a_value_nested_past_the_recursion_limit_where_the_limit_is(self):
        # Walked with a stack of its own, the value is refused once it passes the
        # limit, not after every level is visited and not by a RecursionError.
        value: object = 1
        for _ in range(3 * sys.getrecursionlimit()):
            value = [value]
        budget = [10 ** 6]
        used = cpu_clock()
        with pytest.raises(source_encoding.ValueBudgetExceeded, match="nested more than"):
            source_encoding.json_value(value, budget)
        assert used() < 1.0
        assert 10 ** 6 - budget[0] == source_encoding.JSON_DEPTH_LIMIT + 1

    def test_policy_value_nested_through_aliases_past_the_limit_is_refused(self):
        pytest.importorskip("yaml")
        with pytest.raises(qos_audit.YamlUnread, match="nested more than"):
            qos_audit.find_yaml_candidates("config/qos.yaml", deep_alias_overrides())

    def test_it_starts_and_reports_a_missing_pyyaml(self):
        spec = importlib.util.find_spec("source_encoding")
        code = ("import sys; sys.modules['yaml'] = None; sys.path.insert(0, sys.argv[1]); "
                "import source_encoding; print(source_encoding.load_yaml('a: 1'))")
        done = subprocess.run([sys.executable, "-I", "-c", code, str(Path(spec.origin).parent)],
                              capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        assert done.stdout.strip() == "(None, 'PyYAML is not installed')"

    def test_a_directory_named_yaml_on_the_path_is_a_missing_pyyaml(self, tmp_path):
        spec = importlib.util.find_spec("source_encoding")
        (tmp_path / "yaml").mkdir()
        code = ("import sys; sys.path = [sys.argv[1], sys.argv[2]] + [p for p in sys.path if 'packages' not in p]; "
                "import source_encoding; print(source_encoding.load_yaml('a: 1'))")
        done = subprocess.run([sys.executable, "-I", "-c", code, str(Path(spec.origin).parent), str(tmp_path)],
                              capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        assert done.stdout.strip() == "(None, 'PyYAML is not installed')"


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
    ('<package format="3" xmlns="http://example.org/package"><name>a</name></package>', True),
    ('<package xmlns="http://example.org/package"><buildtool_depend>ament_cmake</buildtool_depend></package>', True),
    ('<package xmlns:x="http://example.org/x"><x:build_type>ament_cmake</x:build_type></package>', None),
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


# ---------------------------------------------------------------------------
# The name binder (workspace_checks._scope_bindings)
# ---------------------------------------------------------------------------

# Syntax the standard library may not use, by the Python that parses it.
GRAMMAR_FIXTURES = [
    ((3, 10), "async def f(xs):\n    async for x in xs:\n        pass\n    async with xs as y:\n        await y\n"),
    ((3, 10), "match v:\n    case [1, *rest] | {'k': 2, **others}:\n        pass\n"
              "    case Point(x=0) as p if p:\n        pass\n    case None | True:\n        pass\n"),
    ((3, 10), "f(*a, **k)\nx = [y async for y in z]\nlambda *a, b=1, **k: (a, b, k)\ndef g(a, /, b, *, c): pass\n"),
    ((3, 10), "def g():\n    value = 1\n    def h():\n        nonlocal value\n        yield from x\n"),
    ((3, 11), "try:\n    pass\nexcept* ValueError as error:\n    pass\n"),
    ((3, 12), "type Alias[T: int, *Ts, **P] = list[T]\ndef f[T](x: T) -> T: return x\nclass C[T]: pass\n"),
    ((3, 13), "def f[T = int, *Ts = (), **P = []](x: T) -> T: return x\n"),
    ((3, 14), "name = 'x'\ntext = t'{name!r:>{width}}'\n"),
]


def _corpus():
    import sysconfig
    stdlib = Path(sysconfig.get_paths()["stdlib"])
    for path in sorted(stdlib.rglob("*.py")):
        if "site-packages" in path.parts:
            continue
        try:
            yield ast.parse(path.read_bytes())
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            continue  # test data written to fail, or for another Python
    for version, source in GRAMMAR_FIXTURES:
        if sys.version_info >= version:
            yield ast.parse(source)


def test_binder_grammar_covers_what_the_parser_makes():
    """Every node class this Python's parser produces is in the binder's table, with every field it fills."""
    unread_fields = {}
    missing = set()
    for tree in _corpus():
        for node in ast.walk(tree):
            name = type(node).__name__
            if name not in checks._BINDER_GRAMMAR:
                missing.add(name)
                continue
            extra = unread_fields.setdefault(name, set(node._fields) - set(checks._BINDER_GRAMMAR[name]))
            if extra and not checks._known_syntax(node):
                missing.add(f"{name}.{sorted(extra)}")
    assert missing == set()


def bindings(source):
    tree = ast.parse(source)
    records = checks._scope_bindings(tree)
    named = {getattr(record.node, "name", type(record.node).__name__): record for record in records.values()}
    return tree, named


class Unparsed(ast.expr):
    """Syntax the binder has no row for, as a later Python might add."""
    _fields = ()


def with_unknown(tree, function):
    """*tree* with an expression statement of unknown syntax put at the top of *function*'s body."""
    target = next(node for node in ast.walk(tree) if getattr(node, "name", None) == function)
    target.body.insert(0, ast.Expr(Unparsed()))
    checks._scope_bindings.cache_clear()
    return checks._scope_bindings(tree)


class TestBinder:
    def test_scopes_bind_what_the_language_reference_says(self):
        tree, named = bindings(
            "import os.path\nfrom x import y as z\na, *b = 1, 2\nc: int\nd: int = 1\n"
            "def f(p, /, q, *r, s=(w := 1), **t):\n    global g\n    g = 1\n    u = [v for v in r]\n"
            "    def inner():\n        nonlocal u\n        u = 2\n    return lambda m: m\n"
            "class K:\n    attr = 1\nwith open('x') as h:\n    pass\nfor i in range(2):\n    pass\n"
            "try:\n    pass\nexcept ValueError as e:\n    pass\ndel a\n")
        module, f = named["Module"], named["f"]
        assert module.value_bound == {"os", "z", "a", "b", "d", "f", "g", "w", "K", "h", "i", "e"}
        assert module.local - module.value_bound == {"c"}
        assert f.params == {"p", "q", "r", "s", "t"} and f.local == {"p", "q", "r", "s", "t", "u", "inner"}
        assert named["K"].local == {"attr"} and named["inner"].local == set()
        assert module.single_value("d") is None and module.single_value("z") is None  # not `name = value`
        assert not module.star_import and not module.dynamic_namespace

    def test_single_value_is_the_one_plain_assignment(self):
        tree, named = bindings("x = 1\ny = 1\ny = 2\nz = 1\nz += 1\nfor w in []:\n    pass\nw = 3\n")
        module = named["Module"]
        assert isinstance(module.single_value("x"), ast.Constant)
        assert [module.single_value(name) for name in ("y", "z", "w")] == [None, None, None]

    def test_what_an_import_a_definition_or_an_assignment_gives_a_name(self):
        tree, named = bindings(
            "import os.path\nimport os.path as p\nfrom a.b import c\nfrom . import d\nfrom .e import f as g\n"
            "x = y = 1\nz: int = 2\nw: int\nfor v in []:\n    pass\ndef h():\n    pass\n")
        given = {name: [ast.unparse(item) if isinstance(item, ast.expr) else getattr(item, "name", item)
                        for item in held] for name, held in named["Module"].sources.items()}
        assert given == {"os": ["os"], "p": ["os.path"], "c": ["a.b.c"], "d": [".d"], "g": [".e.f"],
                         "x": ["1"], "y": ["1"], "z": ["2"], "h": ["h"]}  # w holds nothing, and v is not read

    def test_a_name_declared_global_or_nonlocal_is_given_where_it_lives(self):
        tree, named = bindings("a = 1\ndef f():\n    global a\n    a = 2\n    b = 3\n    def g():\n"
                               "        nonlocal b\n        b = 4\n")
        assert [item.value for item in named["Module"].sources["a"]] == [1, 2]
        assert [item.value for item in named["f"].sources["b"]] == [3, 4]
        assert "a" not in named["f"].sources and "b" not in named["g"].sources

    def test_global_at_module_level_leaves_the_name_where_it_is(self):
        tree, named = bindings("global a\na = 1\ndef f():\n    return a\n")
        module = named["Module"]
        assert "a" in module.value_bound and module.count["a"] == 1
        assert checks._resolve(named["f"], "a") is module

    def test_lookup_follows_legb_and_skips_class_scopes(self):
        tree, named = bindings("x = 1\nclass K:\n    x = 2\n    def m(self):\n        return x\n"
                               "def f():\n    y = 1\n    def g():\n        return y\n")
        assert checks._resolve(named["m"], "x") is named["Module"]
        assert checks._resolve(named["K"], "x") is named["K"]
        assert checks._resolve(named["g"], "y") is named["f"]
        assert checks._resolve(named["g"], "print") is None

    def test_unknown_syntax_stops_only_its_own_scope(self):
        tree = ast.parse("def f(msg):\n    return msg.txt\n\ndef g(msg):\n    return msg\n")
        records = with_unknown(tree, "g")
        by_name = {getattr(record.node, "name", None): record for record in records.values()}
        assert by_name["g"].unknown and not by_name["f"].unknown and not by_name[None].unknown
        assert checks._bindings(tree, by_name["g"].node) is None

    def test_unknown_scope_declaring_a_global_leaves_that_global_open(self):
        tree = ast.parse("X = 1\nY = 1\n\ndef g():\n    global X\n    X = 2\n")
        records = with_unknown(tree, "g")
        module = records[id(tree)]
        assert not module.unknown and "X" in module.unresolvable
        assert checks._resolve(module, "X") is None and checks._resolve(module, "Y") is module
        assert module.single_value("Y") is not None

    def test_unknown_syntax_in_a_default_stops_the_outer_scope(self):
        tree = ast.parse("def f(a=1):\n    return a\n\ndef h(b):\n    return b\n")
        function = tree.body[0]
        function.args.defaults[0] = Unparsed()
        checks._scope_bindings.cache_clear()
        records = checks._scope_bindings(tree)
        assert records[id(tree)].unknown and not records[id(function)].unknown
        assert not records[id(tree.body[1])].unknown

    def test_unknown_syntax_in_a_comprehension_stops_the_function_around_it(self):
        tree = ast.parse("def f(xs):\n    return [x for x in xs]\n\ndef h(b):\n    return b\n")
        comprehension = next(node for node in ast.walk(tree) if isinstance(node, ast.ListComp))
        comprehension.elt = Unparsed()
        checks._scope_bindings.cache_clear()
        records = checks._scope_bindings(tree)
        assert records[id(comprehension)].unknown and records[id(tree.body[0])].unknown
        assert not records[id(tree)].unknown and not records[id(tree.body[1])].unknown

    def test_a_field_the_binder_does_not_read_makes_the_node_unknown(self):
        later = type("Name", (ast.Name,), {"_fields": ("id", "ctx", "binds")})
        node = later(id="x", ctx=ast.Load(), binds=["y"])
        assert not checks._known_syntax(node)
        assert checks._known_syntax(later(id="x", ctx=ast.Load(), binds=[]))

    @pytest.mark.parametrize("source,dynamic", [
        ("exec('x = 1')\n", True), ("def f():\n    globals()['x'] = 1\n", True),
        ("globals().update(x=1)\n", True), ("locals()['x'] = 1\n", True), ("vars()['x'] = 1\n", True),
        ("import sys\nsys.modules[__name__].x = 1\n", True),
        ("import sys\nsetattr(sys.modules[__name__], 'x', 1)\n", True),
        ("import sys\nthis = sys.modules[__name__]\nsetattr(this, 'x', 1)\n", True),
        ("def __getattr__(name):\n    return name\n", True),
        ("def f():\n    locals()['x'] = 1\n", False),
        ("class A:\n    def m(self):\n        setattr(self, 'x', 1)\n", False),
        ("# globals()['x'] = 1\n", False), ("exec = print\nexec('x')\n", False), ("text = 'globals()'\n", False),
        # exec() writes into the dictionary it is given: here one the file makes.
        ("exec('x = 1', {})\n", False), ("names = {'y': 1}\nexec('x = 1', names)\n", False),
        ("def f(code):\n    names = dict(globals())\n    exec(code, names)\n", False),
        ("def f(code):\n    names = {}\n    exec(code, {}, names)\n", False),
        ("exec('x = 1', globals={}, locals={})\n", False),
        ("exec('x = 1', None)\n", True), ("exec('x = 1', globals())\n", True), ("exec('x = 1', vars())\n", True),
        ("exec('x = 1', {}, locals())\n", True), ("names = vars()\nexec('x = 1', names)\n", True),
        ("names = {}\nnames = globals()\nexec('x = 1', names)\n", True),
        ("exec('x = 1', main.__globals__)\n", True), ("def f(code, names=None):\n    exec(code, names)\n", True),
        ("exec(*job)\n", True), ("exec('x = 1', {}, *spaces)\n", True),
        ("exec('x = 1', **spaces)\n", True), ("dict = vars\nexec('x = 1', dict())\n", True),
    ])
    def test_code_that_writes_the_module_namespace(self, source, dynamic):
        _tree, named = bindings(source)
        assert named["Module"].dynamic_namespace is dynamic

    # The namespace reached through a name bound to it, or handed to a call, is written as well.
    @pytest.mark.parametrize("source", [
        "import sys\nthis = sys.modules[__name__]\nthis.x = 1\n",
        "import sys\nthis = sys.modules[__name__]\nthis.x += 1\n",
        "import sys\nthis = sys.modules[__name__]\nthis.x: int = 1\n",
        "import sys\nthis = sys.modules[__name__]\ndel this.x\n",
        "import sys\nthis = sys.modules[__name__]\n\n\ndef setup():\n    this.x = 1\n",
        "import sys\nthis = sys.modules.get(__name__)\nthis.x = 1\n",
        "def export(namespace):\n    namespace['x'] = 1\n\n\nexport(globals())\n",
        "def export(namespace):\n    namespace['x'] = 1\n\n\nexport(namespace=globals())\n",
        "import sys\n\n\ndef export(module):\n    module.x = 1\n\n\nexport(sys.modules[__name__])\n",
        "import sys\nthis = sys.modules[__name__]\nregister(this)\n",
        "import sys\nvars(sys.modules[__name__]).update(x=1)\n",
        "import sys\nvars(sys.modules[__name__])['x'] = 1\n",
        "names = globals()\nnames['x'] = 1\n",
        "names = globals()\nfor key in ('x',):\n    names[key] = 1\n",
        "names = globals()\nfor key in ('x',):\n    names['P_' + key] = 1\ndel key, names\n",
        "names = globals()\nnames.update(x=1)\n",
        "names = globals()\n\n\ndef setup():\n    names['x'] = 1\n",
        "names = globals()\nexport(names)\n",
        "x0 = globals()\n" + "".join(f"x{index} = x{index - 1}\n" for index in range(1, 3000)) + "x2999['a'] = 1\n",
        "import sys\n\n\ndef export():\n    module = sys.modules[__name__]\n    setattr(module, 'x', 1)\n",
        "def export():\n    names = globals()\n    names['x'] = 1\n",
        "import sys\n\n\ndef export():\n    names = vars(sys.modules[__name__])\n    names.setdefault('x', 1)\n",
        "import sys\n\n\nclass Export:\n    this = sys.modules[__name__]\n\n    def run(self):\n"
        "        self.this.x = 1\n\n\nsetattr(Export.this, 'x', 1)\n",
        "import sys as system\nsetattr(system.modules[__name__], 'x', 1)\n",
        "import sys as system\nsystem.modules[__name__].x = 1\n",
        "from sys import modules\nmodules[__name__].x = 1\n",
        "from sys import modules as loaded\nsetattr(loaded.get(__name__), 'x', 1)\n",
        "update = globals().update\nupdate(x=1)\n",
        "put = globals().__setitem__\nput('x', 1)\n",
        "def export(names=globals()):\n    names['x'] = 1\n",
        "import sys\n\n\ndef export(*, module=sys.modules[__name__]):\n    module.x = 1\n",
        "export = lambda names=globals(): names.update(x=1)\n",
        # Stored, returned or handed on, the value counts as written: no binding is followed.
        "import sys\nthis = sys.modules[__name__]\nprint(this.x, hasattr(this, 'y'))\n",
        "names = globals()\nvalue = names.get('x')\n",
        "import sys\nnames = vars(sys.modules[__name__])\nvalue = names.get('x')\n",
        "import sys\n\n\ndef copy(cls):\n    found = {}\n    found.update(sys.modules[cls.__module__].__dict__)\n",
        "import sys\n\n\ndef origin(name):\n    return describe(sys.modules[name])\n",
        "def f():\n    names = globals()\n    return names.get('x')\n",
        "names = {}\n\n\ndef f():\n    names = globals()\n    return names\n\n\nnames['x'] = 1\n",
        "a = b = globals()\na['x'] = 1\n", "names, other = globals(), None\nnames['x'] = 1\n",
        "[names] = [globals()]\nnames['x'] = 1\n", "(names := globals())['x'] = 1\n",
        "if (names := globals()) is not None:\n    names['x'] = 1\n", "names = globals() or {}\nnames['x'] = 1\n",
        "for names in (globals(),):\n    names['x'] = 1\n", "REGISTRY = {'ns': globals()}\n",
        "def namespace():\n    return globals()\n", "namespace = lambda: globals()\n",
        "class Holder:\n    def __init__(self):\n        self.names = globals()\n",
        "dict.update(globals(), x=1)\n", "dict.__setitem__(globals(), 'x', 1)\n", "globals().__ior__({'x': 1})\n",
        "import sys\nsys.modules[__name__].__setattr__('x', 1)\n",
        "import sys\ngetattr(sys.modules[__name__], '__dict__')['x'] = 1\n",
        "import sys\nsys._getframe().f_globals['x'] = 1\n",
        "import importlib\nthis = importlib.import_module(__name__)\n",
        "from importlib import import_module as load\nload(__name__).x = 1\n",
        "this = __import__(__name__)\n",
        # A module imported by a computed name: written on the spot, or the file writes one by some name.
        "import importlib\nimportlib.import_module(NAME).x = 1\n",
        "vars(__import__(NAME))['x'] = 1\n",
        "import importlib\nthis = importlib.import_module(NAME)\nsetattr(this, 'x', 1)\n",
        "import importlib\nthis = importlib.import_module(NAME)\nthis.__dict__['x'] = 1\n",
        "import importlib\nsetattr(importlib.import_module(NAME), 'x', 1)\n",
        "import importlib\nimportlib.import_module(NAME).__dict__['x'] = 1\n",
        "import importlib\nthis = importlib.import_module(NAME)\nvars(this).update(x=1)\n",
        # setattr() or a write to __dict__ on what holds a module: imported by any name, or inspect.getmodule().
        "import importlib\nthis = importlib.import_module('demo.mod')\nsetattr(this, 'x', 1)\n",
        "me = __import__('demo.mod', fromlist=['x'])\nme.__dict__.update(x=1)\n",
        "import inspect\n\n\ndef export(f):\n    module = inspect.getmodule(f)\n    setattr(module, 'x', f)\n",
        "from inspect import getmodule as owner\n\n\ndef export(f):\n    setattr(owner(f), 'x', f)\n",
        "import inspect as i\n\n\ndef export(f):\n    i.getmodule(f).x = f\n",
        "import importlib\na = b = importlib.import_module(NAME)\nsetattr(b, 'x', 1)\n",
        "import importlib\na, b = importlib.import_module(NAME), 1\nsetattr(a, 'x', 1)\n",
        "import importlib\nif (this := importlib.import_module(NAME)):\n    setattr(this, 'x', 1)\n",
        "import importlib\nthis: object = importlib.import_module(NAME)\nsetattr(this, 'x', 1)\n",
        "import importlib\nthat = importlib.import_module(NAME)\nthis = that\nsetattr(this, 'x', 1)\n",
        "import importlib\nthis = importlib.import_module(NAME) if NAME else None\nsetattr(this, 'x', 1)\n",
        "import importlib\nLOADED = [importlib.import_module(name) for name in NAMES]\nfor module in LOADED:\n"
        "    setattr(module, 'x', 1)\n",
        "import importlib\nLOADED = {}\nLOADED[NAME] = importlib.import_module(NAME)\nsetattr(LOADED[NAME], 'x', 1)\n",
        "import importlib\n\n\nclass Host:\n    def load(self):\n        self.module = importlib.import_module(NAME)\n"
        "        setattr(self.module, 'x', 1)\n",
        "import importlib\n\n\ndef load():\n    return importlib.import_module(NAME)\n\n\nsetattr(load(), 'x', 1)\n",
        "import inspect\n\n\ndef put(module, name, value):\n    setattr(module, name, value)\n\n\n"
        "def export(f):\n    put(inspect.getmodule(f), 'x', f)\n",
        "import inspect\n\n\nclass Export:\n    def put(self, name, into=None):\n        into.__dict__[name] = self\n\n"
        "    def run(self, f):\n        self.put('x', into=inspect.getmodule(f))\n",
        "import importlib\nLOADED = {name: importlib.import_module(name) for name in NAMES}\n"
        "for name, module in LOADED.items():\n    setattr(module, 'x', 1)\n",
        "import importlib\nLOADED = []\nLOADED.append(importlib.import_module(NAME))\n"
        "for index, module in enumerate(LOADED):\n    setattr(module, 'x', index)\n",
        "import importlib\n\n\ndef load(name):\n    return name, importlib.import_module(name)\n\n\n"
        "name, module = load(NAME)\nsetattr(module, 'x', 1)\n",
        "import importlib\n\n\ndef load(name):\n    return name, importlib.import_module(name)\n\n\n"
        "setattr(load(NAME)[1], 'x', 1)\n",
        "import inspect\n\n\nclass Target:\n    def __init__(self, module):\n        self.module = module\n\n"
        "    def put(self, name, value):\n        setattr(self.module, name, value)\n\n\n"
        "def export(f):\n    Target(inspect.getmodule(f)).put('x', f)\n",
        "import contextlib\nimport importlib\n\n\n@contextlib.contextmanager\ndef loaded(name):\n"
        "    yield importlib.import_module(name)\n\n\nwith loaded(NAME) as module:\n    setattr(module, 'x', 1)\n",
        "import importlib\nLOADED = []\nLOADED.extend([importlib.import_module(NAME)])\nsetattr(LOADED[-1], 'x', 1)\n",
        "import importlib\nLOADED = {}\nmodule = LOADED.setdefault(NAME, importlib.import_module(NAME))\n"
        "setattr(module, 'x', 1)\n",
        "import importlib\n\n\nclass Host:\n    module = importlib.import_module(NAME)\n\n"
        "    def put(self, name, value):\n        setattr(self.module, name, value)\n",
        # The __dict__ of such a module, or a function's __globals__, written through what holds it.
        "import importlib\nnames = importlib.import_module(NAME).__dict__\nnames['x'] = 1\n",
        "import inspect\n\n\ndef export(f):\n    names = vars(inspect.getmodule(f))\n    names.update(x=f)\n",
        "import importlib\nthis = importlib.import_module(NAME)\nnames = this.__dict__\nnames |= {'x': 1}\n",
        "import importlib\n\n\nclass Table:\n    def __init__(self):\n"
        "        self.names = importlib.import_module(NAME).__dict__\n\n"
        "    def put(self, name, value):\n        self.names[name] = value\n",
        "import importlib\n\n\ndef names():\n    return vars(importlib.import_module(NAME))\n\n\nnames()['x'] = 1\n",
        "import importlib\nTABLES = {}\nTABLES[NAME] = vars(importlib.import_module(NAME))\nTABLES[NAME]['x'] = 1\n",
        "from demo import mod\nnames = vars(mod)\nnames['x'] = 1\n",
        "import builtins\nbuiltins.exec('x = 1')\n", "import builtins as b\nb.globals()['x'] = 1\n",
        "import sys\nsys.modules[__name__] = Wrapper()\n", "import sys\nlookup = sys.modules.get\n",
        "import sys\nfor module in list(sys.modules.values()):\n    pass\n",
        "with globals() as names:\n    pass\n",
        "def register(value):\n    from demo import helpers\n    setattr(helpers, 'x', value)\n",
    ], ids=["alias-attribute", "alias-augmented", "alias-annotated", "alias-delete", "alias-in-function",
            "modules-get", "globals-argument", "globals-keyword", "module-argument", "alias-argument", "vars-update",
            "vars-item", "globals-alias-item", "globals-alias-loop", "globals-alias-deleted", "globals-alias-update",
            "globals-alias-in-function", "globals-alias-argument", "long-alias-chain", "function-alias-setattr",
            "function-alias-item", "function-vars-alias-setdefault", "class-attribute-alias",
            "sys-as-setattr", "sys-as-attribute", "from-sys-modules", "from-sys-modules-get", "bound-update",
            "bound-setitem", "default-argument", "keyword-default-argument", "lambda-default-argument",
            "stored-then-read", "alias-get", "vars-alias-get", "handed-to-a-method", "handed-to-a-function",
            "function-alias-get", "local-alias-elsewhere", "chained", "tuple", "list-target", "walrus",
            "walrus-test", "boolop", "for-target", "container", "returned", "lambda-returned", "self-attribute",
            "unbound-dict-update", "unbound-dict-setitem", "ior", "dunder-setattr", "getattr-dict", "frame-globals",
            "import-module-self", "import-module-by-another-name", "dunder-import-self", "computed-attribute",
            "computed-vars-item", "computed-alias-setattr", "computed-alias-dict", "computed-setattr",
            "computed-dict-item", "computed-alias-vars", "literal-alias-setattr", "literal-dunder-import-dict",
            "getmodule-alias-setattr", "getmodule-setattr", "getmodule-attribute", "computed-chained",
            "computed-tuple", "computed-walrus", "computed-annotated", "computed-alias-of-alias",
            "computed-conditional", "computed-looped", "computed-container-item", "computed-self-attribute",
            "computed-returned-by-a-def", "getmodule-passed-to-a-def", "getmodule-passed-to-a-method",
            "computed-items-looped", "computed-appended", "computed-pair-unpacked", "computed-pair-item",
            "getmodule-passed-to-a-class", "computed-with", "computed-extended", "computed-setdefault",
            "computed-class-attribute", "dict-alias-item", "vars-alias-update", "dict-alias-ior",
            "dict-attribute-item", "vars-returned", "vars-container-item", "vars-alias-imported",
            "builtins-exec", "builtins-globals",
            "modules-item-stored", "modules-get-taken", "modules-values", "with-item",
            "own-dotted-name-in-function"])
    def test_module_namespace_written_through_a_name_or_a_call(self, source):
        _tree, named = bindings(source)
        assert named["Module"].dynamic_namespace is True

    # Reading the namespace where it stands writes nothing: the names stay known.
    @pytest.mark.parametrize("source", [
        "import sys\nrun = getattr(sys.modules[__name__], 'main', None)\n",
        "print(len(globals()), sorted(dir()))\n",
        "text = '{x}'.format(**globals())\n",
        "def f():\n    helper(vars())\n",
        "class A:\n    pass\n\n\nA.x = 1\n",
        "import os\nos.environ['X'] = '1'\n",
        "config = load()\nconfig.x = 1\n",
        "this = that\nthat = this\nsetattr(this, 'x', 1)\nthis.y = 1\n",
        "names = names\nnames['x'] = 1\n",
        "json = __import__('json', globals(), locals(), [])\n",
        "names = list(globals())\n",
        "import logging\nvalue = eval('1', vars(logging))\n",
        "import logging\nlogger = logging.getLogger(__name__)\n", "print(globals())\n",
        "import argparse\nimport json\nargs = argparse.Namespace(a=1)\ntext = json.dumps(vars(args))\n",
        "class C:\n    pass\n\n\nobj = C()\nsetattr(obj, 'x', 1)\n",
        "def f():\n    names = vars()\n    names['x'] = 1\n",
        "def f():\n    names = locals()\n    names.update(x=1)\n",
        "def f(names=None):\n    names['x'] = 1\n",
        "def f(names=dict(globals())):\n    names['x'] = 1\n",
        "get = globals().get\nvalue = get('x')\n",
        "from os import modules\nmodules[__name__].x = 1\n",
        "value = globals()['__name__']\n", "if 'x' in globals():\n    pass\n", "if not globals():\n    pass\n",
        "for name in globals():\n    pass\n", "names = [name for name in globals()]\n", "print(*globals())\n",
        "names = {**globals()}\n", "text = f'{globals()}'\n", "globals()\n", "assert globals(), globals()\n",
        "text = 'usage: %(__name__)s' % globals()\n",
        "import sys\nLOADED = __name__ in sys.modules\n", "import sys\nfor name in list(sys.modules):\n    pass\n",
        "import sys\nnames = sorted(sys.modules.keys())\n", "import sys\nHERE = sys.modules[__name__].__file__\n",
        "import sys\nvalue = sys.modules[__name__].__dict__.get('x')\n",
        "import sys\nflag = hasattr(sys.modules[__name__], 'x')\n",
        "import sys\nif sys.modules.get(__name__):\n    pass\n",
        "import importlib\njson = importlib.import_module('json')\n",
        "json = __import__('json')\n",
        # A module imported by a computed name and only stored, returned or handed on is another module.
        "import importlib\n\n\ndef load(name):\n    return importlib.import_module(name)\n",
        "import importlib\nplugin = importlib.import_module(NAME)\nplugin.run()\n",
        "import importlib\nPLUGINS = [importlib.import_module(name) for name in NAMES]\n",
        "import importlib\nimportlib.import_module(NAME).update(x=1)\n",
        # setattr() or __dict__ of an object that is not a module, in a file that imports one by a computed name.
        "import importlib\nmodule = importlib.import_module(NAME)\nmsg = getattr(module, 'Msg')()\n"
        "setattr(msg, 'x', 1)\n",
        "import importlib\n\n\nclass Host:\n    def __init__(self):\n"
        "        self.module = importlib.import_module(NAME)\n        setattr(self, 'x', 1)\n",
        "import importlib\nmodule = importlib.import_module(NAME)\nfields = module.Msg().__dict__\n",
        "import importlib\n\n\ndef load():\n    return importlib.import_module(NAME)\n\n\n"
        "def fill(msg, value):\n    setattr(msg, 'x', value)\n\n\nfill(load().Msg(), load())\n",
        "import importlib\n\n\ndef resolve(path):\n    obj = importlib.import_module(path[0])\n"
        "    return getattr(obj, path[1])\n\n\ndef configure(obj, value):\n    setattr(obj, 'x', value)\n",
        "import importlib\n\n\ndef load(name):\n    msg = importlib.import_module(name)\n    return msg.Msg\n\n\n"
        "def fill(name, value):\n    msg = load(name)()\n    setattr(msg, 'x', value)\n",
        "import importlib\n\n\ndef load(name):\n    module = importlib.import_module(name)\n"
        "    return module.Msg, module\n\n\n"
        "def fill(name, value):\n    kind, _module = load(name)\n    msg = kind()\n"
        "    setattr(msg, 'x', value)\n    setattr(load(name)[0](), 'x', value)\n",
        "import importlib\nmsg, module = Msg(), importlib.import_module(NAME)\nsetattr(msg, 'x', 1)\n",
        "import importlib\nnames = importlib.import_module(NAME).__dict__\nvalue = names.get('x') or names['y']\n",
        "import importlib\nnames = dict(vars(importlib.import_module(NAME)))\nnames['x'] = 1\n",
        "import importlib\nnames = vars(importlib.import_module(NAME)).copy()\nnames.update(x=1)\n",
        "import importlib\nTABLES = {}\nTABLES[NAME] = vars(importlib.import_module(NAME))\nTABLES.pop(NAME)\n",
        "import importlib\nnames = vars(importlib.import_module(NAME))\nnames['x']['y'] = 1\n",
        "import builtins\n\n\ndef words(text):\n    for names in [{}, builtins.__dict__]:\n"
        "        for word, value in names.items():\n            word += '('\n            setattr(value, 'x', text)\n",
        "import importlib\nvalue = importlib.import_module(NAME).__dict__.get('x')\n",
        "import inspect\n\n\ndef path(f):\n    module = inspect.getmodule(f)\n    return module.__file__\n",
        "class A:\n    x = 1\n\n\nFIELDS = list(A.__dict__)\n",
        "class Bag:\n    def put(self, key, value):\n        self.__dict__[key] = value\n",
        "import json\ntext = json.dumps(vars(), default=str)\n", "import logging\nlogging.debug('%s', locals())\n",
        "names = vars()\nvalue = names.get('x')\n", "names = vars()\n\n\ndef setup():\n    names['x'] = 1\n",
        "def export(namespace):\n    namespace['x'] = 1\n\n\nexport(namespace=vars())\n",
        "def show(names=vars()):\n    return names\n", "class A:\n    locals()['x'] = 1\n",
    ], ids=["getattr", "len-dir", "unpacked-copy", "function-locals", "class-attribute", "environ", "object-attribute",
            "alias-cycle", "self-alias", "import-reads-globals", "copied", "another-module", "logger", "print-globals",
            "json-vars", "setattr-object", "function-vars-item", "function-locals-update", "parameter-default-none",
            "parameter-default-copy", "bound-get", "modules-of-another-module", "item", "in", "not", "iterated",
            "comprehension-iterated", "starred", "dict-unpacked", "f-string", "statement", "assert", "percent-format",
            "modules-in", "modules-listed", "modules-keys", "module-attribute", "module-dict-get", "module-hasattr",
            "modules-get-tested", "import-module-literal", "dunder-import-literal", "computed-returned",
            "computed-stored", "computed-listed", "computed-update", "computed-class-setattr",
            "computed-self-setattr", "computed-class-dict", "computed-class-passed", "same-name-parameter",
            "same-name-in-another-def", "pair-other-item", "tuple-other-item", "dict-alias-read", "vars-copied",
            "vars-copy-method", "vars-listed", "vars-item-written", "dict-items-changed", "computed-dict-get",
            "getmodule-stored", "class-dict", "object-dict-item",
            "module-vars-json", "module-locals-logged", "module-vars-alias-get", "module-vars-alias-in-function",
            "module-vars-keyword", "module-vars-default", "class-locals-item"])
    def test_module_namespace_that_is_only_read_keeps_its_names(self, source):
        _tree, named = bindings(source)
        assert named["Module"].dynamic_namespace is False

    @pytest.mark.parametrize("expression,module", [
        ("cast(Any, MODULE)", True), ("(lambda: MODULE)()", True), ("[*[MODULE]][0]", True),
        ("[msg, MODULE][1:][0]", True), ("next(iter({'a': MODULE}.values()))", True),
        ("list(zip([msg], [MODULE]))[0][1]", True), ("list(zip([msg], [MODULE]))[0][0]", False),
        ("list({'a': MODULE}.items())[0][1]", True), ("list({'a': MODULE}.items())[0][0]", False),
        ("(await load(MODULE))[0]", True), ("(await load(MODULE))[1]", False),
    ])
    def test_module_is_followed_through_an_expression(self, expression, module):
        _tree, named = bindings(
            "import importlib\nfrom typing import Any, cast\n\n\nasync def load(value):\n    return value, 1\n\n\n"
            "async def run(msg):\n    setattr(" + expression.replace("MODULE", "importlib.import_module(NAME)")
            + ", 'x', 1)\n")
        assert named["Module"].dynamic_namespace is module

    def test_deeply_nested_source_does_not_hit_the_recursion_limit(self):
        tree = ast.parse("x = " + " + ".join(["1"] * 2 * sys.getrecursionlimit()) + "\n")
        assert checks._bindings(tree, tree).value_bound == {"x"}


@pytest.mark.parametrize("command", [
    ["workspace_checks.py", "."], ["qos_audit.py", "."], ["launch_validator.py", "."],
    ["skill_validate_hook.py", "--file", "src/demo/demo/driver.py"],
    ["skill_workspace_hook.py"], ["skill_stop_hook.py"],
], ids=lambda command: command[0])
def test_what_python_says_about_a_checked_file_stays_off_stderr(tmp_path, command):
    """ast.parse warns about "\\d" from Python 3.12 on, and about a return in finally from 3.14 on."""
    package = tmp_path / "src" / "demo"
    source = "PATTERN = '\\d'\n\n\ndef f():\n    try:\n        return 1\n    finally:\n        return 2\n"
    for relative, text in {
        "package.xml": "<package format='3'><name>demo</name></package>\n", "demo/__init__.py": "",
        "demo/driver.py": "import rclpy\n" + source,
        "launch/demo.launch.py": "from launch import LaunchDescription\n" + source
                                 + "\n\ndef generate_launch_description():\n    return LaunchDescription([])\n",
    }.items():
        (package / relative).parent.mkdir(parents=True, exist_ok=True)
        (package / relative).write_text(text)
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / command[0]), *command[1:]], cwd=tmp_path, input="{}",
        env={**os.environ, "SKILL_WORKSPACE": str(tmp_path)}, capture_output=True, text=True, timeout=60)
    assert result.stderr == ""
