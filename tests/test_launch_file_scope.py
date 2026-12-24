"""Which Python files the workspace checks take for launch files.

A launch file is what the launch loader can run: it imports the module and
calls its generate_launch_description (launch's python_launch_file_utilities.py,
docs/sources.json). The workspace report, the workspace hook, the Stop hook and
launch_validator each choose their files; these tests hold the workspace side to
one rule and pin where the consumers differ on purpose.
"""

import ast
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import launch_validator  # noqa: E402
import skill_stop_hook  # noqa: E402
import workspace_checks as checks  # noqa: E402
from scripts import skill_workspace_hook as hook  # noqa: E402
from tests.test_workspace_checks import INTERFACES, LAUNCH, SERVICE_NODE, found, make_package  # noqa: E402

TYPO = LAUNCH.replace("executable='driver'", "executable='typo'")
SETUP_BRINGUP = """\
from setuptools import setup

setup(
    name='demo',
    packages=['demo'],
    data_files=[
        ('share/demo', ['package.xml']),
        ('share/demo/bringup', ['bringup/start_launch.py']),
    ],
    entry_points={'console_scripts': ['driver = demo.driver:main']},
)
"""


def bringup(root, files, setup=SETUP_BRINGUP):
    """A package whose setup.py installs bringup/start_launch.py; *files* are written into it."""
    return make_package(root, installed=(), files={"setup.py": setup, **files})


def launch_checks(root):
    return [issue for issue in found(root) if issue["check"] == "launch-executable"]


def hook_issues(root):
    issues, _skipped, _count = hook.collect(str(root))
    return issues


# --- helper modules in a launch directory ------------------------------------------------------------------------

MENTIONS = {
    "comment": "import os\n# generate_launch_description lives in demo.launch.py\n",
    "string": "import os\nNAME = 'generate_launch_description'\n",
    "docstring": '"""Helpers for generate_launch_description()."""\nimport os\n',
    "parameter_name": "def build(generate_launch_description=None):\n    return generate_launch_description\n",
    "attribute": "import demo\nENTRY = demo.generate_launch_description\n",
    "method": "class Bringup:\n    def generate_launch_description(self):\n        return None\n",
    "nested-def": ("def make():\n    def generate_launch_description():\n        return None\n"
                   "    return generate_launch_description\n"),
}


class TestHelpersInLaunchDirectory:
    @pytest.mark.parametrize("case", list(MENTIONS))
    def test_a_mention_is_not_an_entry_point(self, tmp_path, case):
        make_package(tmp_path, installed=("launch",), files={
            "launch/demo.launch.py": LAUNCH, "launch/util.py": MENTIONS[case]})
        assert hook.collect(str(tmp_path)) == ([], [], 1)

    def test_a_comment_mention_in_a_launch_importing_underscore_file_is_not_an_entry(self, tmp_path):
        make_package(tmp_path, installed=("launch",), files={
            "launch/demo.launch.py": LAUNCH,
            "launch/common_launch.py": ("from launch.substitutions import LaunchConfiguration\n"
                                        "# used by generate_launch_description in demo.launch.py\n\n\n"
                                        "def arg(name):\n    return LaunchConfiguration(name)\n")})
        assert hook.collect(str(tmp_path)) == ([], [], 1)

    def test_import_only_underscore_launch_in_launch_dir_stays_silent(self, tmp_path):
        # The workspace report does not judge it; the Stop hook and the CLI,
        # which look at one file a user opened, report the missing entry point.
        package = make_package(tmp_path, installed=("launch",), files={
            "launch/demo.launch.py": LAUNCH,
            "launch/common_launch.py": "from launch.substitutions import LaunchConfiguration\n"})
        assert hook.collect(str(tmp_path)) == ([], [], 1)
        path = str(package / "launch" / "common_launch.py")
        assert [i["severity"] for i in skill_stop_hook.validate_launch_file_syntax(path)] == ["error"]
        assert [i.message.split(".")[0] for i in launch_validator.validate_file(path)] == [
            "Missing generate_launch_description() function"]

    @pytest.mark.parametrize("source", [
        "import launch\n\n\ndef generate_launch_descriptions():\n    return launch.LaunchDescription([])\n",
        "import launch\n\n\ndef build():\n    def generate_launch_description():\n        return None\n"
        "    return generate_launch_description\n",
    ], ids=["misspelt", "nested"])
    def test_launch_code_that_names_the_entry_point_is_still_judged(self, tmp_path, source):
        make_package(tmp_path, installed=("launch",), files={"launch/robot_launch.py": source})
        issues = hook_issues(tmp_path)
        assert [(i["check"], i["severity"]) for i in issues] == [("launch", "error")]
        assert "Missing generate_launch_description" in issues[0]["message"]

    def test_launch_description_needs_a_module_level_binding(self, tmp_path):
        def judged(name, text, rel=None):
            path = tmp_path / name
            path.write_text(text)
            return hook._is_launch_description(path, rel)

        assert judged("alias.py", "def _b():\n    return None\ngenerate_launch_description = _b\n")
        assert judged("reexport.py", "from demo.common import generate_launch_description\n")
        assert judged("maybe.py", "if flag:\n    def generate_launch_description():\n        return None\n")
        assert judged("broken.py", "def generate_launch_description(:\n")  # judged by its text
        for name, text in MENTIONS.items():
            assert not judged(f"{name}.py", text), name
        nested = "import launch\n" + MENTIONS["nested-def"]
        assert judged("robot_launch.py", nested)
        assert not judged("robot_launch.py", nested, Path("launch") / "testing_launch.py")
        assert not judged("robot_launch.py", MENTIONS["nested-def"])  # no launch import


# --- *_launch.py outside a launch directory ----------------------------------------------------------------------

BINDINGS = {
    "def": TYPO,
    "def-under-if": TYPO.replace("def generate_launch_description():\n    return",
                                 "import os\nif os.environ.get('DEMO') is None:\n"
                                 "    def generate_launch_description():\n        return"),
    "alias": TYPO.replace("def generate_launch_description():", "def _build():")
    + "\n\ngenerate_launch_description = _build\n",
    "async-def": TYPO.replace("def generate_launch_description", "async def generate_launch_description"),
}


class TestUnderscoreLaunchFileOutsideLaunchDirectory:
    def test_setup_py_installed_start_launch_with_a_wrong_executable_is_reported(self, tmp_path):
        bringup(tmp_path, {"bringup/start_launch.py": TYPO})
        issue, = launch_checks(tmp_path)
        assert issue["file"] == "demo/bringup/start_launch.py" and issue["severity"] == "error"
        assert "'typo' is not a console script of demo" in issue["message"]
        assert [i["check"] for i in hook_issues(tmp_path) if i["severity"] == "error"] == ["launch-executable"]

    def test_the_finding_is_the_one_a_dot_launch_file_gets(self, tmp_path):
        bringup(tmp_path / "a", {"bringup/start_launch.py": TYPO})
        bringup(tmp_path / "b", {"bringup/start.launch.py": TYPO},
                setup=SETUP_BRINGUP.replace("start_launch.py", "start.launch.py"))

        def shown(root):
            return [(i["check"], i["severity"], i["line"], i["message"]) for i in hook_issues(root)]

        assert shown(tmp_path / "a") == shown(tmp_path / "b") != []

    @pytest.mark.parametrize("case", list(BINDINGS))
    def test_a_module_level_binding_makes_it_a_launch_file(self, tmp_path, case):
        bringup(tmp_path, {"bringup/start_launch.py": BINDINGS[case]})
        assert [i["check"] for i in launch_checks(tmp_path)] == ["launch-executable"]


class TestLaunchDirectoryScope:
    def test_only_the_bound_underscore_file_is_added(self, tmp_path):
        package = bringup(tmp_path, {
            "launch/demo.launch.py": LAUNCH, "launch/helpers.py": "import os\n",
            "bringup/start_launch.py": LAUNCH, "bringup/notes_launch.py": "# generate_launch_description\n",
            "bringup/tools.py": LAUNCH})
        selected = checks.launch_files(checks.find_packages(tmp_path)[0])
        assert sorted(path.relative_to(package).as_posix() for path in selected) == [
            "bringup/start_launch.py", "launch/demo.launch.py", "launch/helpers.py"]

    def test_launch_directory_scope_is_unchanged(self, tmp_path):
        package = make_package(tmp_path, installed=("launch",), files={
            "launch/a.py": "import os\n", "launch/sub/b.py": "import os\n", "demo/launch/c.py": "x = 1\n",
            "x.launch.py": "import os\n"})
        selected = checks.launch_files(checks.find_packages(tmp_path)[0])
        assert sorted(path.relative_to(package).as_posix() for path in selected) == [
            "demo/launch/c.py", "launch/a.py", "launch/sub/b.py", "x.launch.py"]


class TestOneAnswerAcrossHooks:
    def test_bringup_start_launch(self, tmp_path):
        package = bringup(tmp_path, {"bringup/start_launch.py": LAUNCH})
        path = package / "bringup" / "start_launch.py"
        tree = ast.parse(path.read_text())
        assert launch_validator._is_launch_candidate(str(path), path.name)
        assert launch_validator.binds_entry_point(tree)
        symbols = skill_stop_hook._module_symbols(tree.body)
        assert not skill_stop_hook._not_a_launch_description(str(path), tree, symbols)
        assert skill_stop_hook.validate_launch_file_syntax(str(path)) == []
        assert hook._is_launch_description(path, path.relative_to(package))
        assert path in checks.launch_files(checks.find_packages(tmp_path)[0])

    @pytest.mark.parametrize("path,is_test", [
        ("test/src/demo/launch/a_launch.py", False), ("tests/src/demo/bringup/a_launch.py", False),
        ("src/demo/test/a_launch.py", True), ("test/src/demo/tests/a_launch.py", True),
        ("src/demo/launch/test_a_launch.py", True), ("test/plain/a_launch.py", True), ("src/plain/a_launch.py", False),
        ("src/demo/test/fixtures/bad/launch/bad_launch.py", True),
    ])
    def test_test_directories_count_from_the_package(self, tmp_path, path, is_test):
        # A package.xml further in, as of a fixture, does not begin a package: packages do not hold packages.
        for folder in ("src/demo", "test/src/demo", "tests/src/demo", "src/demo/test/fixtures/bad"):
            (tmp_path / folder).mkdir(parents=True)
            (tmp_path / folder / "package.xml").write_text("<package format='3'><name>demo</name></package>\n")
        for module in (launch_validator, skill_stop_hook):
            assert module._is_test_module(str(tmp_path / path)) is is_test


class TestNothingIsRun:
    def test_setup_and_launch_file_are_read_not_run(self, tmp_path):
        sentinel = tmp_path / "ran"
        run = f"open({str(sentinel)!r}, 'w').close()\n"
        bringup(tmp_path / "ws", {"bringup/start_launch.py": run + TYPO}, setup=run + SETUP_BRINGUP)
        assert [i["check"] for i in launch_checks(tmp_path / "ws")] == ["launch-executable"]
        assert "launch-executable" in [i["check"] for i in hook_issues(tmp_path / "ws")]
        assert not sentinel.exists()


_NO_ENTRY = TYPO.replace("def generate", "def _g")
LEFT_OUT = {
    "comment": ("bringup/a_launch.py", "# generate_launch_description\n" + _NO_ENTRY),
    "string": ("bringup/a_launch.py", "NAME = 'generate_launch_description'\n" + _NO_ENTRY),
    "docstring": ("bringup/a_launch.py", '"""generate_launch_description"""\n' + _NO_ENTRY),
    "method": ("bringup/a_launch.py", TYPO.replace(
        "def generate_launch_description():\n", "class B:\n  def generate_launch_description(self):\n")),
    "nested-def": ("bringup/a_launch.py", TYPO.replace(
        "def generate_launch_description():\n", "def outer():\n  def generate_launch_description():\n")),
    "stub": ("bringup/fake_launch.py", "import sys\n\n\ndef main():\n    sys.exit(0)\n"),
    "test-dir": ("test/a_launch.py", TYPO),
    "test-prefix": ("bringup/test_a_launch.py", TYPO),
    "tests-dir": ("tests/a_launch.py", TYPO),
    "plain-utility": ("bringup/utils.py", TYPO),
    "other-suffix": ("bringup/start_launcher.py", TYPO),
}


class TestNotLaunchFiles:
    @pytest.mark.parametrize("case", list(LEFT_OUT))
    def test_left_out(self, tmp_path, case):
        relative, text = LEFT_OUT[case]
        package = bringup(tmp_path, {relative: text})
        assert package / relative not in checks.launch_files(checks.find_packages(tmp_path)[0])
        assert launch_checks(tmp_path) == []
        assert not [i for i in hook_issues(tmp_path) if i["check"] in ("launch", "launch-executable")]

    def test_relaunch_is_left_out(self, tmp_path):
        package = bringup(tmp_path, {"bringup/relaunch.py": TYPO})
        assert package / "bringup" / "relaunch.py" not in checks.launch_files(checks.find_packages(tmp_path)[0])

    def test_an_unparsable_one_is_only_named_as_skipped(self, tmp_path):
        bringup(tmp_path, {"bringup/broken_launch.py": "def generate_launch_description(:\n"})
        scope = checks.Scope()
        issues, _skipped, _packages = checks.check_workspace(tmp_path, scope=scope)
        assert [i for i in issues if i["check"] in ("launch", "launch-executable")] == []
        assert list(scope.unread.values()) == ["Python that does not parse"]
        assert not [i for i in hook_issues(tmp_path) if i["check"] == "launch"]

    def test_xml_launch_files_are_not_checked(self, tmp_path):
        make_package(tmp_path, installed=("launch",), files={
            "launch/demo.launch.xml": '<launch>\n  <node pkg="demo" exec="typo"/>\n</launch>\n'})
        assert launch_checks(tmp_path) == []
        assert hook.collect(str(tmp_path)) == ([], [], 1)


# --- the deadline and the kept answer ----------------------------------------------------------------------------

def _packages(root, count):
    return [checks.Package(root=root / f"p{n}", name=f"p{n}", files=[root / f"p{n}" / "bringup" / "x_launch.py"])
            for n in range(count)]


class TestSelectionDeadline:
    def test_an_expired_deadline_reads_no_candidate(self, tmp_path, monkeypatch):
        reads = []
        monkeypatch.setattr(checks, "_read", lambda path: reads.append(path))
        issues, complete = hook._launch_issues(_packages(tmp_path, 300), checks, launch_validator,
                                               deadline=time.monotonic() - 1)
        assert reads == [] and issues == []

    def test_an_expired_deadline_is_reported_as_incomplete(self, tmp_path):
        _issues, complete = hook._launch_issues(_packages(tmp_path, 3), checks, launch_validator,
                                                deadline=time.monotonic() - 1)
        assert complete is False
        assert checks.launch_selection(_packages(tmp_path, 1)[0], time.monotonic() - 1) == ([], False)

    def test_only_a_complete_selection_is_kept(self, tmp_path, monkeypatch):
        package = bringup(tmp_path, {"bringup/start_launch.py": LAUNCH})
        found_package = checks.find_packages(tmp_path)[0]
        target = package / "bringup" / "start_launch.py"
        assert checks.launch_selection(found_package, time.monotonic() - 1) == ([], False)
        assert found_package.launch_paths is None
        assert checks.launch_selection(found_package) == ([target], True)
        assert found_package.launch_paths == (len(found_package.files), (target,))
        monkeypatch.setattr(checks, "_read", lambda path: pytest.fail("read again"))
        assert checks.launch_files(found_package) == [target]
        checks.launch_files(found_package).clear()  # a copy: the kept answer is not changed
        assert checks.launch_files(found_package) == [target]


def test_workspace_checks_loaded_by_path_finds_its_launch_validator(tmp_path):
    package = bringup(tmp_path / "ws", {"bringup/start_launch.py": LAUNCH})
    program = textwrap.dedent(f"""
        import importlib.util, sys
        from pathlib import Path
        assert 'launch_validator' not in sys.modules
        spec = importlib.util.spec_from_file_location('wc', {str(ROOT / 'scripts' / 'workspace_checks.py')!r})
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        assert module.launch_validator is not None
        root = Path({str(package)!r})
        package = module.Package(root=root, name='demo', files=[root / 'bringup' / 'start_launch.py'])
        found = module.launch_files(package)
        print([path.name for path in found])
    """)
    done = subprocess.run([sys.executable, "-I", "-c", program], capture_output=True, text=True,
                          cwd=str(tmp_path), timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "['start_launch.py']"


# --- what else a launch file changes -----------------------------------------------------------------------------

class TestEffectsOfBeingALaunchFile:
    def test_an_uninstalled_launch_directory_is_reported_as_for_a_dot_launch_file(self, tmp_path):
        # One setup.py for both, which installs bringup/ by a name that does not say launch.
        setup = SETUP_BRINGUP.replace("['bringup/start_launch.py']", "['bringup/start']")
        bringup(tmp_path / "a", {"launch/README.md": "notes\n", "bringup/start_launch.py": LAUNCH}, setup=setup)
        bringup(tmp_path / "b", {"launch/README.md": "notes\n", "bringup/start.launch.py": LAUNCH}, setup=setup)

        def install_rules(root):
            return [(i["severity"], i["message"]) for i in found(root, "install-rules")]

        assert install_rules(tmp_path / "a") == install_rules(tmp_path / "b") != []

    def test_endpoints_of_a_launch_file_are_left_out_as_for_a_dot_launch_file(self, tmp_path):
        server = ("import rclpy\nfrom example_interfaces.srv import AddTwoInts\n"
                  "from launch import LaunchDescription\n\n\n"
                  "def generate_launch_description():\n    return LaunchDescription([])\n\n\n"
                  "def serve(node):\n    node.create_service(AddTwoInts, 'add_two_ints', None)\n")
        client = ("import rclpy\nfrom example_interfaces.srv import AddTwoInts\n\n\n"
                  "def ask(node):\n    node.create_client(AddTwoInts, 'add_two_int')\n")
        for name, launch_name in (("a", "bringup/start_launch.py"), ("b", "bringup/start.launch.py")):
            bringup(tmp_path / name, {launch_name: server, "demo/client.py": client},
                    setup=SETUP_BRINGUP.replace("bringup/start_launch.py", launch_name))
        assert found(tmp_path / "a", "name-mismatch") == found(tmp_path / "b", "name-mismatch") == []
        plain = tmp_path / "c"
        bringup(plain, {"bringup/start.py": server, "demo/client.py": client})
        assert found(plain, "name-mismatch") != []  # the same server in a node module is an endpoint

    @pytest.mark.parametrize("path,node_module", [
        ("demo/sim_launch.py", True), ("scripts/bringup_launch.py", True), ("demo/sim.launch.py", False),
        ("launch/sim_launch.py", False), ("launch/sim.py", False)])
    def test_the_node_checks_read_a_node_module_that_also_describes_a_launch(self, tmp_path, path, node_module):
        node = SERVICE_NODE.format(service_body="response.total = 1", message_body="pass").replace(
            "self.on_status, 10)", "self.on_status)") + "\n    def tick():\n        self.srv.destroy()\n"
        make_package(tmp_path, name="demo_interfaces", setup=False, files=INTERFACES)
        make_package(tmp_path, installed=("launch",), files={path: f"{node}\n\n{LAUNCH}"})
        checked = {"missing-qos", "missing-self", "interface-field"}
        assert checked & {issue["check"] for issue in found(tmp_path)} == (checked if node_module else set())


# --- one test predicate for the workspace ------------------------------------------------------------------------

class TestTestNamesInWorkspace:
    def test_a_test_named_underscore_launch_without_binding_is_silent(self, tmp_path):
        source = "import launch\n" + MENTIONS["nested-def"]
        package = make_package(tmp_path, installed=("launch",), files={"launch/testing_launch.py": source})
        assert hook.collect(str(tmp_path)) == ([], [], 1)
        path = str(package / "launch" / "testing_launch.py")
        assert [i["severity"] for i in skill_stop_hook.validate_launch_file_syntax(path)] == ["error"]

    @pytest.mark.parametrize("relative,selected", [
        ("launch/testing_launch.py", True),
        ("bringup/testing_launch.py", False),
        ("launch/foo_test.py", True),
        ("bringup/foo_test.py", False),
        ("bringup/foo_test_launch.py", True),
        ("launch/foo_test_launch.py", True),
    ])
    def test_one_predicate_inside_and_outside_launch_dir(self, tmp_path, relative, selected):
        bringup(tmp_path, {relative: TYPO}, setup=SETUP_BRINGUP.replace("bringup/start_launch.py", relative))
        assert bool(launch_checks(tmp_path)) is selected


def test_the_reference_gate_package_is_judged_as_the_gate_expects(tmp_path):
    # The ROS-free half of tests/reference_gates/30-launch-w05.sh, so a change
    # here is caught before the reference job runs `ros2 launch` on it.
    from tests import check_launch_w05 as gate
    package = gate.write_package(tmp_path / "src")
    assert gate.static_check(tmp_path / "src") == []
    (package / "bringup" / "start_launch.py").write_text(gate.NOTES)
    assert gate.static_check(tmp_path / "src") != []
