"""Comments, docstrings and strings of a launch file: what silences a finding, and what is no code."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import launch_validator  # noqa: E402
import source_encoding  # noqa: E402
from launch_validator import check_raw_patterns  # noqa: E402
from tests.test_launch_validator import run_script  # noqa: E402

SPAN = source_encoding.comment_spans
DIRECTIVES = ["# noqa", "# launch-validator: disable"]
HEAD = "from launch import LaunchDescription\nfrom launch_ros.actions import Node\n"
MISSING = "missing required 'executable' argument"


def written(node, above=""):
    """A launch file with *node*, the text of one call, in its description."""
    return (f"{HEAD}{above}\n\ndef generate_launch_description():\n    return LaunchDescription([\n"
            f"        {node}\n    ])\n")


def checked(tmp_path, source):
    path = tmp_path / "robot.launch.py"
    path.write_bytes(source.encode("utf-8"))
    return launch_validator.validate_file(str(path))


def reported(tmp_path, source):
    return [issue.line for issue in checked(tmp_path, source) if MISSING in issue.message]


# ----------------------------------------------------- what silences a finding

@pytest.mark.parametrize("directive", DIRECTIVES)
class TestDirectives:
    @pytest.mark.parametrize("node", [
        "Node(package='demo', arguments=['{}'], output='screen'),",
        "Node(package='demo', arguments=[f'{} x'], output='screen'),",
        "Node(package='demo', output='screen', arguments=['a  {}']),  # the driver",
        "Node(package='demo', output='screen', arguments=['''a\n  b  {}\n''']),",
    ])
    def test_the_words_in_a_string_silence_nothing(self, tmp_path, directive, node):
        source = written(node.replace("{}", directive))
        assert reported(tmp_path, source) == [7]

    @pytest.mark.parametrize("node", [
        "Node(package='demo', output='screen'),  {}",
        "Node(package='demo', output='screen', arguments=['#', '{}']),  {}",
        "Node(package='demo', output='screen'),  # the driver  {}",
        "Node(  {}\n            package='demo', output='screen'),",
    ])
    def test_a_comment_silences_its_line(self, tmp_path, directive, node):
        source = written(node.replace("{}", directive))
        assert reported(tmp_path, source) == []

    @pytest.mark.parametrize("node", [
        "Node(package='demo',\n             output='screen'),  {}",
        "Node(package='demo', output='screen'),\n        {}",
    ])
    def test_a_comment_on_another_line_does_not(self, tmp_path, directive, node):
        assert reported(tmp_path, written(node.replace("{}", directive))) == [7]

    @pytest.mark.parametrize("above, line", [
        ("\f", 7), ("TEXT = 'a\\\n\f b'", 8), ("# a\u2028 b", 7), ("# a\x85\x1c b", 7)],
                             ids=["form feed", "form feed in a string", "U+2028", "NEL and FS"])
    def test_lines_are_counted_as_python_counts_them(self, tmp_path, directive, above, line):
        node = "Node(package='demo', output='screen'),"
        assert reported(tmp_path, written(node, above)) == [line]
        assert reported(tmp_path, written(f"{node}  {directive}", above)) == []
        assert reported(tmp_path, written(f"# before  {directive}\n        {node}", above)) == [line + 1]

    def test_the_raw_patterns_have_the_same_rule(self, directive):
        shell = "import os\n\f\nos.system('ls {}'){}\n"
        assert [issue.line for issue in check_raw_patterns("f", shell.format(directive, ""))] == [3]
        assert check_raw_patterns("f", shell.format("", f"  {directive}")) == []


def test_a_code_of_another_tool_counts_and_a_comment_without_the_space_does_not(tmp_path):
    node = "Node(package='demo', output='screen'),"
    assert reported(tmp_path, written(f"{node}  # noqa: E501")) == []
    assert reported(tmp_path, written(f"{node}  #noqa")) == [7]


def test_the_command_and_the_stop_check_see_the_error(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    package = tmp_path / "src" / "demo"
    (package / "launch").mkdir(parents=True)
    (package / "package.xml").write_text("<package format='3'><name>demo</name><export>"
                                         "<build_type>ament_python</build_type></export></package>\n")
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(tmp_path), "SKILL_WORKSPACE": str(tmp_path)}
    path = package / "launch" / "robot.launch.py"
    for directive in DIRECTIVES:
        for node, status in (("arguments=['{}']),", 1), ("arguments=['x']),  {}", 0)):
            path.write_text(written("Node(package='demo', output='screen', " + node.replace("{}", directive)))
            assert run_script(str(path)).returncode == status
            report = subprocess.run([sys.executable, str(ROOT / "scripts" / "skill_workspace_hook.py")],
                                    capture_output=True, text=True, env=env, cwd=tmp_path, input="{}")
            assert (MISSING in report.stdout) == bool(status), report


# ------------------------------------------------ what the line patterns read

def warned(source):
    """[(line, first word)] of the warnings of the line patterns."""
    return [(issue.line, issue.message.split()[0]) for issue in check_raw_patterns("f.launch.py", source)]


@pytest.mark.parametrize("line", [
    "# time.sleep(5) is no longer needed", "x = 1  # not subprocess.run()", "x = 1  # see '/home/u/a.yaml'",
    "x = 1  # executable='/usr/bin/a'", "hint = 'Use TimerAction instead of time.sleep()'",
    "hint = f'{x} replaces os.system()'", "cfg.time.sleep(1)",
    "run = ExecuteProcess(cmd=['python3', '-c', 'import time; time.sleep(5)'])",
    "text = '''\n  time.sleep(1)\n  subprocess.run()\n'''", "x = 'see /home/u/a.yaml'",
    "p = FindPackageShare('a'), '/a.yaml'", "p = lrs.PathJoinSubstitution(['/a/b.yaml'])",
])
def test_text_that_is_no_code_gives_no_warning(line):
    assert warned(line + "\n") == []


@pytest.mark.parametrize("head", ["{}", "def f():\n    {}\n    return 1", "async def f():\n    {}",
                                  "class A:\n    {}\n    x = 1"])
def test_a_docstring_gives_no_warning(head):
    text = '"""é Replaces the os.system calls.\n\n    Reads \'/home/u/a.yaml\', executable=\'/usr/bin/a\'.\n    """'
    assert warned(head.format(text) + "\n") == []
    assert warned(head.format(text + "; p = '/home/u/a.yaml'") + "\n") == [
        (head.partition("{}")[0].count("\n") + 4, "Hardcoded")]


@pytest.mark.parametrize("line, first", [
    ("time.sleep(1)", "time.sleep()"), ("time.sleep(1)  # wait for the driver", "time.sleep()"),
    ("run = subprocess.run", "Shell"), ("os.system('echo time.sleep')", "Shell"),
    ("x = subprocess.Popen(['a']).communicate()", "Shell"), ("x = f'{subprocess.call(y)}'", "Shell"),
    ("p = '/home/u/ws/config/a.yaml'", "Hardcoded"), ("p = f'/home/u/x.yaml'", "Hardcoded"),
    ("p = '/home/u/a.yaml'  # TODO use FindPackageShare", "Hardcoded"),
    ("p = '/home/u/a.yaml', 'not PathJoinSubstitution'", "Hardcoded"),
    ("p = '#1', '~/a.rviz'  # '", "Hardcoded"),
    ("x = dict(executable='/usr/bin/a')", "Hardcoded"),
])
def test_code_keeps_its_warning(line, first):
    assert warned(line + "\n") == [(1, first)]


@pytest.mark.parametrize("fragment, expected", [
    ("            executable='/usr/bin/my_node',", ["Hardcoded"]),
    ("Node(executable='/usr/bin/a',  # time.sleep", ["Hardcoded", "time.sleep()"]),
    ("  p = '/a/b.yaml'  # FindPackageShare\n x", []),
    ("(os.system('a  # noqa')", []),
])
def test_a_fragment_that_does_not_parse_is_judged_by_its_lines(fragment, expected):
    assert [first for _line, first in warned(fragment)] == expected


def test_a_file_without_a_hit_is_not_read_as_tokens(tmp_path, monkeypatch):
    def refuse(_text):
        raise AssertionError("read as tokens")
    monkeypatch.setattr(launch_validator, "comment_spans", refuse)
    assert reported(tmp_path, written("Node(package='demo', output='screen'),  # the driver")) == [7]


# ------------------------------------------------------------- comment_spans()

def test_the_spans_of_comments():
    assert SPAN("x = '# a'  # b\n\n    # é c\ny = 1") == [(1, 11, 14), (3, 4, 9)]
    assert SPAN("s = '''\n# a\n'''  # b\n") == [(3, 5, 8)]
    assert SPAN("") == []


@pytest.mark.parametrize("text", ["(", "'''", "x = '", "  x\n y", "\x00", "\ud800", "$ ?", "a\\", "\t x\n  y"])
def test_text_that_is_no_python_never_raises(text):
    assert isinstance(SPAN(text), list)
    assert SPAN("# a\n" + text)[:1] in ([(1, 0, 3)], [])
