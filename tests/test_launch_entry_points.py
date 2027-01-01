"""What the launch loader finds in a launch file, and what the two launch checks say about it.

The loader (launch's python_launch_file_utilities.py, docs/sources.json)
imports the file, looks up generate_launch_description and calls it without
arguments. The first tests do the same with the short programs of this
directory, so that an expected verdict is what Python does and not what the
checks happen to say.
"""

import ast
import builtins
import importlib.machinery
import importlib.util
import inspect
import json
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import launch_validator  # noqa: E402
import skill_stop_hook  # noqa: E402
import source_encoding  # noqa: E402
from scripts import skill_workspace_hook  # noqa: E402
from tests.test_launch_validator import ENTRY_POINT_CASES, RETURN_CASES, run_script  # noqa: E402
from tests.test_workspace_checks import make_package  # noqa: E402
from tests.timing import cpu_clock  # noqa: E402

ENTRY = "generate_launch_description"
GOOD = "def generate_launch_description():\n    return build()\n"


class Description:
    """A LaunchDescription as launch has it: what adds to it returns None."""

    def add_action(self, action):
        """Nothing to keep here."""

    add_entity = add_action

    def describe(self):
        return self


class Chained(Description):
    def add_action(self, action):
        return self


@pytest.fixture
def importable(monkeypatch):
    """The modules that the programs import: my_pkg.common, f and empty launch packages."""
    def module(name, **names):
        made = types.ModuleType(name)
        made.__dict__.update(names)
        made.__path__ = []
        monkeypatch.setitem(sys.modules, name, made)

    module("my_pkg")
    module("my_pkg.common", generate_launch_description=Description, LaunchDescription=Chained)
    module("f", make=lambda: Description, pair=lambda: (Description, 1))
    for name in ("launch", "launch.actions", "launch_ros", "launch_ros.actions"):
        module(name, LaunchDescription=Description, LogInfo=dict)


def loads(path):
    """Whether the three steps of the launch loader end with an object that is no coroutine, generator or None."""
    loader = importlib.machinery.SourceFileLoader("python_launch_file", str(path))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    try:
        loader.exec_module(module)
        returned = getattr(module, ENTRY)()
    except (Exception, SystemExit):
        return False
    if inspect.iscoroutine(returned):
        returned.close()
        return False
    return returned is not None and not inspect.isgenerator(returned)


class TestExpectedVerdictsAreWhatPythonDoes:
    @pytest.mark.parametrize("label,source,expected", ENTRY_POINT_CASES + RETURN_CASES,
                             ids=[case[0] for case in ENTRY_POINT_CASES] + [f"gives-{c[0]}" for c in RETURN_CASES])
    def test_the_loader_steps(self, tmp_path, monkeypatch, importable, label, source, expected):
        path = tmp_path / f"{label}.launch.py"
        path.write_text(source)
        monkeypatch.setattr(builtins, "build", Description, raising=False)
        results = set()
        for flag in (True, False):
            monkeypatch.setattr(builtins, "flag", flag, raising=False)
            results.add(loads(path))
        if expected == ["error"]:
            assert results == {False}
        elif not expected and (label, source, expected) in RETURN_CASES:
            # No error: some path works, or the file says itself why it does not start.
            assert True in results or "raises" in label or "exits" in label or "launch-test" in label
        elif not expected:
            assert True in results and (results == {True} or "gives-up" in label)
        elif "flag" in source:
            assert results == {True, False}


# --- the same rules in both files ---------------------------------------------------------------------------------

def rules(module):
    """name -> the code of the entry point rules in *module*, without docstrings."""
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    names = [getattr(node, "name", None) for node in tree.body]
    first, last = names.index("_is_falsy_literal"), names.index("_entry_state")
    found = {}
    for node in tree.body[first:last + 1]:
        if isinstance(node, ast.FunctionDef):
            if ast.get_docstring(node) is not None:
                del node.body[0]
            found[node.name] = ast.dump(node)
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) and node.targets[0].id in (
                "_MISSING", "_SYNC", "_ASYNC", "_NON_CALLABLE", "_ARGUMENTS", "_GENERATOR", "_NO_RESULT",
                "_UNEVALUATED", "_UNSEEN", "_MODULE",
                "_FAILS", "_UNSET", "_PARTLY", "_TRIES", "_ENTRY_NAMES", "_LAUNCH_PACKAGES"):
            found[node.targets[0].id] = ast.dump(node.value)
    return found


def test_the_validator_and_the_stop_hook_hold_the_same_rules():
    validator, hook = rules(launch_validator), rules(skill_stop_hook)
    assert "_module_symbols" in validator and "_ENTRY_NAMES" in validator and len(validator) > 25
    assert validator == hook
    findings = launch_validator._ENTRY_FINDINGS, skill_stop_hook._ENTRY_FINDINGS
    assert [{state: severity for state, (severity, _message) in one.items()} for one in findings][0] == {
        state: severity for state, (severity, _message) in findings[1].items()}


# --- files that Python parses and does not compile ----------------------------------------------------------------

def in_entry(*lines, head="def generate_launch_description():"):
    return head + "\n" + "".join(f"    {line}\n" for line in lines)


NOT_COMPILED = {  # name -> (source, line of the error)
    "await": (in_entry("return await build()"), 2),
    "break": (in_entry("x = 1", "break"), 3),
    "continue": (in_entry("x = 1", "continue"), 3),
    "return-in-module": (GOOD + "return 1\n", 3),
    "yield-in-module": (GOOD + "yield 1\n", 3),
    "nonlocal-unbound": (in_entry("nonlocal x", "return x"), 2),
    "repeated-parameter": (in_entry("return None", head="def generate_launch_description(a=1, a=2):"), 1),
    "star-import-in-def": (in_entry("from launch.actions import *", "return None"), 2),
    "global-after-use": (in_entry("x = 1", "global x", "return x"), 3),
    "global-parameter": (in_entry("global x", "return x", head="def generate_launch_description(x=1):"), 2),
    "global-annotated": (in_entry("global x", "x: int = 1", "return x"), 3),
    "late-future": (GOOD + "from __future__ import annotations\n", 3),
    "async-with": (in_entry("async with lock:", "    return None"), 2),
    "async-comprehension": (in_entry("return [x async for x in source()]"), 2),
    "two-starred-targets": (in_entry("*a, *b = 1, 2", "return a"), 2),
    "assign-debug": (GOOD + "__debug__ = 1\n", 3),
    "bare-except-first": (in_entry("try:", "    return 1", "except:", "    pass", "except OSError:", "    pass"), 4),
    "repeated-keyword": ("from launch_ros.actions import Node\n" + in_entry(
        "return Node(output='log',", "            output='screen')"), 4),
}
COMPILED = {
    "await-in-async-def": in_entry("async def wait():", "    return await build()", "return wait and None"),
    "break-in-loop": in_entry("for x in [1]:", "    if x:", "        break", "return x"),
    "first-future": "from __future__ import annotations\n" + GOOD,
    "nested-nonlocal": in_entry("x = 1", "def inner():", "    nonlocal x", "    x = 2", "return inner()"),
    "finally": in_entry("try:", "    return build()", "finally:", "    print(end='')"),
}


def reported(path):
    """[(severity, line)] of launch_validator, after a check that the Stop hook says the same."""
    issues = [(issue.severity, issue.line) for issue in launch_validator.validate_file(str(path))
              if issue.severity != "info"]
    assert issues == [(issue["severity"], issue.get("line", 0))
                      for issue in skill_stop_hook.validate_launch_file_syntax(str(path))
                      if issue["severity"] != "skipped"]
    return issues


class TestFilesThatDoNotCompile:
    @pytest.mark.parametrize("case", list(NOT_COMPILED))
    def test_an_error_at_the_line_in_both_tools(self, tmp_path, case):
        source, line = NOT_COMPILED[case]
        path = tmp_path / "robot.launch.py"
        path.write_text(source)
        ast.parse(source)  # what made the checks pass it
        with pytest.raises(SyntaxError) as raised:
            importlib.machinery.SourceFileLoader("python_launch_file", str(path)).get_code("python_launch_file")
        assert raised.value.lineno == line
        assert reported(path) == [("error", line)]
        issue, = launch_validator.validate_file(str(path))
        assert issue.message == "Syntax error: " + raised.value.msg
        assert skill_stop_hook.validate_launch_file_syntax(str(path))[0]["message"].startswith(issue.message)

    @pytest.mark.parametrize("case", list(COMPILED))
    def test_controls_pass(self, tmp_path, case):
        path = tmp_path / "robot.launch.py"
        path.write_text(COMPILED[case])
        assert reported(path) == [] and launch_validator.validate_file(str(path)) == []

    def test_the_workspace_hook_reports_it_once(self, tmp_path):
        make_package(tmp_path, installed=("launch",), files={"launch/robot.launch.py": NOT_COMPILED["await"][0]})
        issues, _skipped, _count = skill_workspace_hook.collect(str(tmp_path))
        assert [(issue["check"], issue["severity"], issue["line"]) for issue in issues] == [("launch", "error", 2)]

    def test_an_underscore_file_is_judged_by_its_tree(self, tmp_path):
        # As the directory scan of launch_validator selects them: not by a mention in a comment.
        broken = "\n\ndef other():\n    return await other()\n"
        files = {"launch/a_launch.py": NOT_COMPILED["await"][0], "launch/b_launch.py": "import launch" + broken,
                 "tools/c_launch.py": "# generate_launch_description" + broken,
                 "test/test_d_launch.py": "import launch" + broken}
        for name, source in files.items():
            (tmp_path / name).parent.mkdir(exist_ok=True)
            (tmp_path / name).write_text(source)
        shown = [Path(issue.file).name for issue in launch_validator.validate_directory(str(tmp_path)).issues]
        assert shown == ["a_launch.py", "b_launch.py"]
        assert shown == [Path(name).name for name in sorted(files)
                         if skill_stop_hook.validate_launch_file_syntax(str(tmp_path / name))]

    def test_nothing_is_run_and_no_file_is_written(self, tmp_path):
        path = tmp_path / "robot.launch.py"
        path.write_text(f"open({str(tmp_path / 'ran')!r}, 'w').close()\n" + GOOD)
        assert reported(path) == []
        assert [entry.name for entry in tmp_path.iterdir()] == ["robot.launch.py"]

    def test_a_value_error_of_the_compiler_is_a_finding(self, tmp_path, monkeypatch):
        path = tmp_path / "robot.launch.py"
        path.write_text(GOOD)
        for module in (launch_validator, source_encoding):  # the Stop hook asks source_encoding
            monkeypatch.setattr(module, "compile_failure", lambda *_: ValueError("a value it cannot store"))
        assert reported(path) == [("error", 0)]

    @pytest.mark.parametrize("line", ["x = ~True", "x = 1 is 1", "x = '\\d'", "assert (1, 'x')"])
    def test_what_python_says_about_the_file_is_not_printed(self, tmp_path, line):
        make_package(tmp_path, installed=("launch",), files={"launch/robot.launch.py": GOOD + line + "\n"})
        path = tmp_path / "demo" / "launch" / "robot.launch.py"
        checked = run_script(str(path))
        assert (checked.returncode, checked.stderr) == (0, "")
        environment = dict(os.environ, SKILL_WORKSPACE=str(tmp_path))
        for script in ("skill_stop_hook.py", "skill_workspace_hook.py"):
            run = subprocess.run([sys.executable, "-B", str(ROOT / "scripts" / script)], cwd=tmp_path, env=environment,
                                 input="", capture_output=True, text=True, encoding="utf-8", timeout=60)
            assert run.stderr == "" and not [issue for issue in json.loads(run.stdout)["issues"]
                                             if issue["file"].endswith(".py")]


class TestWhatTheCompilerCannotFinish:
    @pytest.mark.parametrize("source", [
        GOOD + "x = " + "+".join(["y"] * 5000) + "\n",
        GOOD + "x = y" + ".z" * 5000 + "\n",
        GOOD + "if a == 0:\n    x = 0\n" + "".join(f"elif a == {n}:\n    x = {n}\n" for n in range(1, 3000)),
    ], ids=["sum", "attributes", "elif"])
    def test_a_deep_file_that_parses_is_no_syntax_error(self, tmp_path, source):
        path = tmp_path / "robot.launch.py"
        path.write_text(source)
        try:
            ast.parse(source)
            expected = []
        except RecursionError:  # Python 3.11 does not read it at all, and both tools say that as before
            expected = [("error", 0)]
        assert reported(path) == expected

    def test_a_long_elif_chain_is_judged_by_the_stop_hook(self, tmp_path):
        # Each branch takes one level of the recursion on every Python version.
        path = tmp_path / "robot.launch.py"
        chain = "if a == 0:\n    x = 0\n" + "".join(f"elif a == {n}:\n    x = {n}\n" for n in range(1, 800))
        path.write_text(chain + GOOD)
        assert skill_stop_hook.validate_launch_file_syntax(str(path)) == []
        path.write_text(chain + GOOD.replace("()", "(robot)"))
        assert [issue["severity"] for issue in skill_stop_hook.validate_launch_file_syntax(str(path))] == ["error"]

    def test_the_text_is_compiled_when_the_tree_is_too_deep(self, monkeypatch):
        # As Python 3.10 and 3.11 do with a sum of 2000 terms: the loader compiles the text.
        tried = []

        def compiler(code, *_args, **_options):
            tried.append(type(code))
            if isinstance(code, ast.Module):
                raise RecursionError("too deep")
            return compile(code, "x", "exec")

        monkeypatch.setattr(source_encoding, "compile", compiler, raising=False)
        assert source_encoding.compile_failure(GOOD, ast.parse(GOOD), "x") is None
        broken = GOOD + "return 1\n"
        assert isinstance(source_encoding.compile_failure(broken, ast.parse(broken), "x"), SyntaxError)
        assert tried == [ast.Module, str] * 2

    def nested(self, levels, body="x = 1\n"):
        for _ in range(levels):
            body = "try:\n    y = 1\nfinally:\n" + "".join(f"    {line}\n" for line in body.splitlines())
        return GOOD + body

    @pytest.mark.no_cover
    @pytest.mark.parametrize("source", [
        pytest.param("nested", id="nested"),
        pytest.param("def f(a):\n    try:\n" + "        if a: return 1\n" * 4000 + "    finally:\n"
                     + "        a = 1\n" * 4000 + GOOD, id="many-exits"),
    ])
    def test_repeated_finally_bodies_take_no_time(self, tmp_path, source):
        path = tmp_path / "robot.launch.py"
        path.write_text(self.nested(19) if source == "nested" else source)
        used = cpu_clock()
        validator = launch_validator.validate_file(str(path))
        hook = skill_stop_hook.validate_launch_file_syntax(str(path))
        assert used() < 2
        assert [(issue.severity, issue.message) for issue in validator] == [
            ("info", "Not checked: whether Python compiles this file (too many nested finally blocks)")]
        assert [(issue["severity"], issue["message"]) for issue in hook] == [
            ("skipped", "not known whether Python compiles it (too many nested finally blocks)")]

    def test_ordinary_nesting_is_compiled(self, tmp_path):
        path = tmp_path / "robot.launch.py"
        path.write_text(self.nested(6, "break\n"))
        assert [severity for severity, _line in reported(path)] == ["error"]

    def test_the_copies_are_counted_as_the_compiler_writes_them(self):
        def copies(source):
            return source_encoding._finally_copies(ast.parse(source))

        once = copies("def f():\n    try:\n        g()\n    finally:\n        h(1, 2)\n")
        assert once > 0
        left = copies("def f():\n    try:\n        if a: return 1\n        g()\n    finally:\n        h(1, 2)\n")
        assert left == 2 * once
        assert copies("try:\n    def f():\n        return 1\nfinally:\n    h(1, 2)\n") == once  # not left by it
        assert copies("try:\n    g()\nexcept OSError:\n    h(1, 2)\n") == 0

    def test_a_memory_error_is_not_a_finding(self, tmp_path, monkeypatch):
        path = tmp_path / "robot.launch.py"
        path.write_text(GOOD)
        for module in (launch_validator, source_encoding):
            monkeypatch.setattr(module, "compile_failure", lambda *_: MemoryError())
        assert reported(path) == []
        assert "out of memory" in launch_validator.validate_file(str(path))[0].message
        assert "out of memory" in skill_stop_hook.validate_launch_file_syntax(str(path))[0]["message"]


# --- which files are taken for launch files -----------------------------------------------------------------------

class TestSelectionIsUnchanged:
    FILES = {"demo/fake_launch.py": "from helpers import *\nimport time\n\n\ndef main():\n    time.sleep(1)\n",
             "test/test_http_launch.py": "from my_pkg.fixtures import *\nimport time\n\n\ndef test_x():\n"
                                         "    time.sleep(1)\n",
             "tools/dynamic_launch.py": "def __getattr__(name):\n    raise AttributeError(name)\n"}

    @pytest.mark.parametrize("name", list(FILES))
    def test_a_star_import_does_not_make_a_launch_file(self, tmp_path, name):
        path = tmp_path / name
        path.parent.mkdir()
        path.write_text(self.FILES[name])
        assert launch_validator.validate_directory(str(tmp_path)).files_checked == 0
        assert skill_stop_hook.validate_launch_file_syntax(str(path)) == []
        assert not skill_workspace_hook._is_launch_description(path)
        assert not launch_validator.binds_entry_point(ast.parse(self.FILES[name]))

    def test_the_workspace_hook_accepts_a_star_import_and_reports_a_missing_entry(self, tmp_path):
        make_package(tmp_path, installed=("launch",), files={
            "launch/common.launch.py": "from my_pkg.common import *\n",
            "launch/robot.launch.py": "from launch.actions import *\n",
            "launch/plain_launch.py": "def generate_launch_description(robot):\n    return None\n"})
        issues, _skipped, _count = skill_workspace_hook.collect(str(tmp_path))
        assert sorted((Path(issue["file"]).name, issue["severity"], issue["message"].split(";")[0].split(".")[0])
                      for issue in issues) == [
            ("plain_launch.py", "error", "generate_launch_description requires arguments"),
            ("robot.launch.py", "error", "Missing generate_launch_description() function")]

    def test_a_test_description_may_take_arguments(self, tmp_path):
        path = tmp_path / "robot.launch.py"
        path.write_text("def generate_test_description(ready_fn):\n    return None\n")
        assert reported(path) == [] and launch_validator.validate_file(str(path)) == []

    def test_a_message_does_not_say_unset_for_a_name_that_is_always_bound(self, tmp_path):
        path = tmp_path / "robot.launch.py"
        for source, unset in (("if a:\n    " + GOOD.replace("\n    ", "\n        ") + "else:\n"
                               "    def generate_launch_description(robot):\n        return None\n", False),
                              ("if a:\n    " + GOOD.replace("\n    ", "\n        "), True)):
            path.write_text(source)
            messages = [issue.message for issue in launch_validator.validate_file(str(path))] + [
                issue["message"] for issue in skill_stop_hook.validate_launch_file_syntax(str(path))]
            assert len(messages) == 2 and all(("unset" in message) is unset for message in messages)


@pytest.mark.no_cover
@pytest.mark.parametrize("source", [
    "".join("    " * depth + f"for i{depth} in x:\n" for depth in range(19)) + "    " * 19 + "y = 1\n",
    "".join(f"if a:\n    x{number} = 1\n" for number in range(12000)),
], ids=["nested-loops", "many-branches"])
def test_the_bindings_of_a_module_are_read_in_linear_time(source):
    tree = ast.parse(source + GOOD)
    for module in (launch_validator, skill_stop_hook):
        used = cpu_clock()
        symbols = module._module_symbols(tree.body)
        assert used() < 4
        assert module._entry_state(tree, symbols) == "sync"
