"""The arguments of launch constructors: what the classes accept, and what launch_validator says.

STAND_INS repeats the constructors of launch and launch_ros with the arguments
that each class passes on to its base, read at the release tags of the five
distributions (docs/sources.json). The calls below run against them, so an
expected error is a TypeError that Python raises.
"""

import itertools
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import launch_validator  # noqa: E402
from scripts import skill_workspace_hook  # noqa: E402
from tests.test_launch_validator import run_script  # noqa: E402
from tests.test_workspace_checks import make_package  # noqa: E402

# Humble. The later releases add the two parameters in LATER.
STAND_INS = '''
class Substitution:
    pass

class LaunchConfiguration(Substitution):
    def __init__(self, variable_name, *, default=None):
        pass

def normalize(given):
    if isinstance(given, str):
        return [given]
    if isinstance(given, Substitution):
        return [given]
    parts = list(given)
    if not all(isinstance(part, (str, Substitution)) for part in parts):
        raise TypeError
    return parts

class Action:
    def __init__(self, *, condition=None):
        pass

class ExecuteLocal(Action):
    def __init__(self, *, process_description, shell=False, sigterm_timeout=None, sigkill_timeout=None,
                 emulate_tty=False, output="log", output_format="", cached_output=False, log_cmd=False,
                 on_exit=None, respawn=False, respawn_delay=None, **kwargs):
        super().__init__(**kwargs)

class ExecuteProcess(ExecuteLocal):
    def __init__(self, *, cmd, prefix=None, name=None, cwd=None, env=None, additional_env=None, **kwargs):
        super().__init__(process_description=cmd, **kwargs)

class Node(ExecuteProcess):
    def __init__(self, *, executable, package=None, name=None, namespace=None, exec_name=None, parameters=None,
                 remappings=None, ros_arguments=None, arguments=None, **kwargs):
        super().__init__(cmd=[executable], **kwargs)

class LifecycleNode(Node):
    def __init__(self, *, name, namespace, **kwargs):
        super().__init__(name=name, namespace=namespace, **kwargs)

class ComposableNodeContainer(Node):
    def __init__(self, *, name, namespace, composable_node_descriptions=None, **kwargs):
        super().__init__(name=name, namespace=namespace, **kwargs)

class ComposableNode:
    def __init__(self, *, package, plugin, name=None, namespace=None, parameters=None, remappings=None,
                 extra_arguments=None, condition=None):
        pass

class PushRosNamespace(Action):
    def __init__(self, namespace, **kwargs):
        super().__init__(**kwargs)

class DeclareLaunchArgument(Action):
    def __init__(self, name, *, default_value=None, description=None, choices=None, **kwargs):
        super().__init__(**kwargs)
        if default_value is not None:
            normalize(default_value)
        if choices is not None:
            if len(choices) == 0:
                raise RuntimeError
            if default_value is not None and not isinstance(default_value, (Substitution, list)):
                if default_value not in choices:
                    raise RuntimeError

class GroupAction(Action):
    def __init__(self, actions, *, scoped=True, forwarding=True, launch_configurations=None, **kwargs):
        super().__init__(**kwargs)

class IncludeLaunchDescription(Action):
    def __init__(self, launch_description_source, *, launch_arguments=None, **kwargs):
        super().__init__(**kwargs)

class OpaqueFunction(Action):
    def __init__(self, *, function, args=None, kwargs=None, **left_over):
        super().__init__(**left_over)

class Condition:
    def __init__(self, *, predicate=None):
        pass

class IfCondition(Condition):
    def __init__(self, predicate_expression):
        normalize(predicate_expression)
        super().__init__(predicate=None)

class UnlessCondition(IfCondition):
    def __init__(self, predicate_expression):
        super().__init__(predicate_expression)
'''
LATER = [("respawn_delay=None, **kwargs", "respawn_delay=None, respawn_max_retries=-1, **kwargs"),
         ("class LifecycleNode(Node):\n    def __init__(self, *, name, namespace,",
          "class LifecycleNode(Node):\n    def __init__(self, *, name, namespace, autostart=False,")]
IMPORTS = """from launch import LaunchDescription
from launch.actions import (DeclareLaunchArgument, ExecuteProcess, GroupAction,
                            IncludeLaunchDescription, OpaqueFunction)
from launch.conditions import IfCondition, UnlessCondition
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import ComposableNodeContainer, LifecycleNode, Node, PushRosNamespace
from launch_ros.descriptions import ComposableNode
"""
# What the names of a call may hold when it runs. The checker does not know.
UNKNOWN = {
    "a": [[], ["one"]],
    "kw": [{}, {"name": "x"}, {"condition": None}],
    "flag": [False, True],
}
KNOWN = {"f": print, "x": "text", "extra": [["b"]]}


def model():
    """Two namespaces with the stand-ins: Humble and the later releases."""
    made = []
    for changes in ([], LATER):
        source = STAND_INS
        for old, new in changes:
            assert old in source
            source = source.replace(old, new)
        names = dict(KNOWN)
        exec(source, names)
        made.append(names)
    return made


MODEL = model()


def outcomes(call):
    """What Python makes of *call*, over every value of UNKNOWN and all releases: it 'raises' TypeError,
    'refuses' a value with RuntimeError, or 'builds' its object."""
    code = compile(call, "call", "eval")
    used = [name for name in UNKNOWN if name in code.co_names]
    found = set()
    for names in MODEL:
        for values in itertools.product(*(UNKNOWN[name] for name in used)):
            try:
                eval(code, dict(names, **dict(zip(used, values))))
                found.add("builds")
            except (TypeError, RuntimeError) as error:
                found.add("raises" if isinstance(error, TypeError) else "refuses")
    return found


def findings(tmp_path, call, imports=IMPORTS, **changes):
    """[(severity, message)] of the line of *call* in a launch file, without the infos."""
    path = tmp_path / "robot.launch.py"
    source = f"{imports}\n\ndef make(a, kw, flag, f, x):\n    return {call}\n\n\n" \
             "def generate_launch_description():\n    return LaunchDescription([])\n"
    path.write_text(source, encoding="utf-8")
    issues = launch_validator.validate_file(str(path))
    assert all(source.splitlines()[issue.line - 1].startswith("    return ") for issue in issues), issues
    return [(issue.severity, issue.message) for issue in issues if issue.severity != "info"]


# ------------------------------------------------ one value for one parameter

TWICE = {  # call -> the parameter
    'DeclareLaunchArgument("one", name="two", description="d")': "name",
    'DeclareLaunchArgument("one", *a, name="two")': "name",
    'DeclareLaunchArgument(*a, "one", name="two")': "name",
    'DeclareLaunchArgument("one", **{"name": "two"})': "name",
    'DeclareLaunchArgument("one", **dict(name="two"))': "name",
    'DeclareLaunchArgument("one", **{**kw, "name": "two"})': "name",
    'DeclareLaunchArgument("one", **{**{"name": "two"}})': "name",
    'DeclareLaunchArgument("one", **dict(**{"name": "two"}))': "name",
    'GroupAction([], actions=[])': "actions",
    'Node(package="p", executable="e", **{"executable": "g"})': "executable",
    'Node(**{"executable": "g"}, executable="e")': "executable",
    'Node(**{"executable": "g"}, **{"executable": "e"})': "executable",
    'Node(executable="e", **dict(executable="g"), **kw)': "executable",
    'ExecuteProcess(cmd=["ls"], **{"cmd": ["ls"]})': "cmd",
    'LifecycleNode(executable="e", name="n", namespace="", **{"name": "m"})': "name",
    'ComposableNodeContainer(executable="e", name="n", namespace="", **{"name": "m"})': "name",
    'ComposableNode(package="p", plugin="p::N", **{"plugin": "p::M"})': "plugin",
    'IncludeLaunchDescription("x", launch_description_source="y")': "launch_description_source",
    'PushRosNamespace("a", namespace="b")': "namespace",
    'IfCondition(x, predicate_expression="y")': "predicate_expression",
    'IfCondition("true", predicate_expression="false")': "predicate_expression",
    'UnlessCondition("true", predicate_expression="false")': "predicate_expression",
    'OpaqueFunction(function=f, **{"function": f})': "function",
    # Given by the class itself to its base, and once more by the file.
    'Node(executable="e", cmd=["ls"])': "cmd",
    'Node(executable="e", process_description=1)': "process_description",
    'Node(executable="e", **{"cmd": ["ls"]})': "cmd",
    'LifecycleNode(executable="e", name="n", namespace="", cmd=["ls"])': "cmd",
    'LifecycleNode(executable="e", name="n", namespace="", process_description=1)': "process_description",
    'ComposableNodeContainer(executable="e", name="n", namespace="", cmd=["ls"])': "cmd",
    'ComposableNodeContainer(executable="e", name="n", namespace="", **{"process_description": 1})':
        "process_description",
    'ExecuteProcess(cmd=["ls"], process_description=1)': "process_description",
}
SURPLUS = [
    'GroupAction([], [])', 'GroupAction([], [], actions=[])', 'DeclareLaunchArgument("one", "two", name="x")',
    'OpaqueFunction(f)', 'OpaqueFunction(f, function=f)', 'IncludeLaunchDescription("/x", {}.items())',
    'PushRosNamespace("a", "b")', 'IfCondition("true", "false")', 'UnlessCondition("use_sim", "x")',
    'IfCondition(*a, "x", "y")', 'Node("p", "e")']
MISSING = {
    'OpaqueFunction()': "OpaqueFunction() missing required 'function' argument",
    'OpaqueFunction(args=[1])': "OpaqueFunction() missing required 'function' argument",
    'OpaqueFunction(*a)': "OpaqueFunction() missing required 'function' argument",
    'IncludeLaunchDescription()': "IncludeLaunchDescription() missing required 'launch_description_source' argument",
    'IncludeLaunchDescription(launch_arguments={}.items())':
        "IncludeLaunchDescription() missing required 'launch_description_source' argument",
    'PushRosNamespace()': "PushRosNamespace() called without a namespace argument.",
    'PushRosNamespace(condition=None)': "PushRosNamespace() called without a namespace argument.",
    'IfCondition()': "IfCondition() called without a condition argument.",
    'UnlessCondition()': "UnlessCondition() called without a condition argument.",
    'IfCondition(foo="true")': "IfCondition() called without a condition argument.",
}
NOT_TEXT = [f"{name}({how}{value})" for name in ("IfCondition", "UnlessCondition")
            for how in ("", "predicate_expression=")
            for value in ("True", "False", "1", "None", "not LaunchConfiguration('x')", "not x",
                          "LaunchConfiguration('x') == 'true'", "'true' != LaunchConfiguration('x')")]
FINE = [
    'DeclareLaunchArgument("one", description="a")', 'DeclareLaunchArgument(name="one", description="a")',
    'DeclareLaunchArgument(*a, name="two", description="a")', 'DeclareLaunchArgument("one", description="a", **kw)',
    'DeclareLaunchArgument("one", **({"name": "b"} if flag else {"description": "a"}))',
    'GroupAction([])', 'GroupAction(actions=[])', 'GroupAction(*a)', 'GroupAction([], **{"scoped": True})',
    'Node(executable="e", output="screen", **{"name": "a", "name": "b"})',
    'Node(executable="e", output="screen", **kw)', 'Node(executable="e", output="screen", **{**kw, **kw})',
    'Node(executable="e", output="screen", exec_name="g", respawn=True)',
    'Node(executable="e", output="screen", name="n", **{"namespace": "ns"})',
    'ExecuteProcess(cmd=["ls"])', 'ExecuteProcess(cmd=["ls"], name="n", shell=True, **kw)',
    'ComposableNode(package="p", plugin="p::N", name="n")',
    'OpaqueFunction(function=f, args=[x], kwargs={"function": f})', 'OpaqueFunction(**{"function": f})',
    'IncludeLaunchDescription(x, launch_arguments={"a": "b"}.items())',
    'IncludeLaunchDescription(launch_description_source=x)',
    'PushRosNamespace("a")', 'PushRosNamespace(namespace="a", condition=None)',
    'IfCondition(x)', 'IfCondition(predicate_expression=x)', 'IfCondition(*["x"])',
    'IfCondition(**{"predicate_expression": x})', 'UnlessCondition(predicate_expression=LaunchConfiguration("x"))',
    'IfCondition([LaunchConfiguration("x")])', 'IfCondition(["use_sim"])',
    'IfCondition(predicate_expression=("tr", "ue"))',
]


@pytest.mark.parametrize("call", list(TWICE), ids=str)
def test_a_parameter_that_gets_two_values_is_one_error(tmp_path, call):
    assert outcomes(call) == {"raises"}
    (severity, message), = findings(tmp_path, call)
    assert severity == "error" and "TypeError" in message and f"'{TWICE[call]}'" in message


@pytest.mark.parametrize("call", SURPLUS)
def test_a_positional_argument_too_many_is_the_only_error(tmp_path, call):
    assert outcomes(call) == {"raises"}
    (severity, message), = findings(tmp_path, call)
    assert severity == "error" and "positional argument(s) raise TypeError" in message


@pytest.mark.parametrize("call", list(MISSING))
def test_a_missing_argument_is_one_error(tmp_path, call):
    assert outcomes(call) == {"raises"}
    assert findings(tmp_path, call) == [("error", MISSING[call])]


@pytest.mark.parametrize("call", NOT_TEXT)
def test_a_condition_that_is_no_text_is_an_error(tmp_path, call):
    assert outcomes(call) == {"raises"}
    (severity, message), = findings(tmp_path, call)
    assert severity == "error" and "TypeError" in message and "LaunchConfiguration(" in message


@pytest.mark.parametrize("call", FINE)
def test_a_call_that_may_build_its_object_is_no_error(tmp_path, call):
    assert "builds" in outcomes(call)
    assert findings(tmp_path, call) == []


@pytest.mark.parametrize("call, later_only", [
    ('Node(executable="e", output="screen", respawn_max_retries=2)', True),
    ('LifecycleNode(executable="e", name="n", namespace="", output="screen", autostart=True)', True),
    # Every release refuses these. They are named as the limits of the check.
    ('DeclareLaunchArgument(*["one"], name="two", description="d")', False),
    ('DeclareLaunchArgument("one", desc="d", description="d")', False),
    ('IfCondition(x, foo=1)', False),
])
def test_what_the_check_does_not_say(tmp_path, call, later_only):
    assert outcomes(call) == ({"raises", "builds"} if later_only else {"raises"})
    assert findings(tmp_path, call) == []


def test_a_keyword_written_twice_is_the_syntax_error_of_python(tmp_path):
    path = tmp_path / "robot.launch.py"
    path.write_text("from launch_ros.actions import Node\n\n\ndef generate_launch_description():\n"
                    "    return [Node(executable='e', output='log', output='screen')]\n", encoding="utf-8")
    issue, = launch_validator.validate_file(str(path))
    assert issue.line == 5 and issue.message.startswith("Syntax error") and "TypeError" not in issue.message


@pytest.mark.parametrize("imports, call, errors", [
    ("from launch.actions import DeclareLaunchArgument as DLA", 'DLA("one", name="two", description="d")', 1),
    ("import launch.actions as la", 'la.GroupAction([], actions=[])', 1),
    ("import launch as lc", 'lc.conditions.UnlessCondition("true", "x")', 1),
    ("from launch_ros.actions import PushROSNamespace", 'PushROSNamespace("a", namespace="b")', 1),
    ("from other.actions import DeclareLaunchArgument", 'DeclareLaunchArgument("one", name="two")', 0),
    ("from other.actions import OpaqueFunction", 'OpaqueFunction(f)', 0),
    ("from other.actions import IncludeLaunchDescription", 'IncludeLaunchDescription()', 0),
    ("from .conditions import IfCondition", 'IfCondition(True, predicate="x")', 0),
    ("class OpaqueFunction:\n    pass", 'OpaqueFunction(f)', 0),
    ("def IfCondition(*parts):\n    pass", 'IfCondition("true", "false")', 0),
])
def test_only_the_classes_of_launch_are_judged(tmp_path, imports, call, errors):
    found = findings(tmp_path, call, "from launch import LaunchDescription\n" + imports)
    assert [severity for severity, _message in found] == ["error"] * errors


def test_a_dict_that_is_not_written_in_the_call_or_not_the_builtin_is_not_decided(tmp_path):
    assert findings(tmp_path, 'DeclareLaunchArgument("one", description="d", **options)',
                    IMPORTS + '\noptions = {"name": "two"}') == []
    assert findings(tmp_path, 'DeclareLaunchArgument("one", description="d", **dict(name="two"))',
                    IMPORTS + '\n\ndef dict(**given):\n    return {}') == []


def test_a_directive_silences_the_line(tmp_path):
    call = 'DeclareLaunchArgument("one", name="two")  # launch-validator: disable'
    assert findings(tmp_path, call) == []


# ------------------------------------------------ the choices of an argument

EMPTY = ["[]", "()", "{}", "set()", "''", "[], condition=None", "[], default_value='real'", "[], default_value=x"]
NOT_A_CHOICE = [
    ("'real'", "['simulation', 'mock']"), ("'real'", "('simulation', 'mock')"), ("'real'", "{'mock'}"),
    ("'real'", "{'mock': 1}"), ("'real'", "'simulation'"), ("''", "['mock']"), ("'Mock'", "['mock']"),
    ("'true'", "[True, False]"), ("'True'", "['true', 'false']"), ("'1'", "[1, 2]"), ("'-1'", "[-1]"),
    ("'a' 'b'", "['a', 'b']")]
FINE_CHOICES = [
    "choices=['a']", "choices=None", "choices=None, default_value='a'", "choices=['a', 'b'], default_value='a'",
    "choices=['a'], default_value=None", "choices=['ab'], default_value='a' 'b'", "choices='abc', default_value='bc'",
    "choices=['a'], default_value=['b']", "choices=['a'], default_value=LaunchConfiguration('b')",
    "choices={'a': 1}, default_value='a'", "default_value='a'", "default_value=''"]
NOT_DECIDED_CHOICES = [  # computed: the call raises here, and the file alone does not tell it for every such call
    "choices=x, default_value='a'", "choices=['a', x], default_value='b'", "choices=[*x], default_value='b'",
    "choices=[one for one in x], default_value='b'", "choices=['a'], default_value='b' + 'c'",
    "choices=['a'], default_value=f'{x}'", "choices=['a'], **{'default_value': 'b'}", "choices=list()",
    "choices=b'a', default_value='a'", "choices=3", "choices={'a', ['b']}"]


def declared(given):
    return f"DeclareLaunchArgument('mode', description='d', {given})"


@pytest.mark.parametrize("choices", EMPTY)
def test_empty_choices_are_one_error(tmp_path, choices):
    assert outcomes(declared(f"choices={choices}")) == {"refuses"}
    (severity, message), = findings(tmp_path, declared(f"choices={choices}"))
    assert severity == "error" and "empty 'choices'" in message and "RuntimeError" in message


@pytest.mark.parametrize("default, choices", NOT_A_CHOICE)
def test_a_default_that_is_not_a_choice_is_one_error(tmp_path, default, choices):
    call = declared(f"default_value={default}, choices={choices}")
    assert outcomes(call) == {"refuses"}
    (severity, message), = findings(tmp_path, call)
    assert severity == "error" and f"default_value {eval(default)!r}, which is not one" in message
    assert "RuntimeError" in message and choices not in message  # a set has no order to print


@pytest.mark.parametrize("given", FINE_CHOICES)
def test_a_default_that_launch_accepts_is_no_finding(tmp_path, given):
    assert outcomes(declared(given)) == {"builds"}
    assert findings(tmp_path, declared(given)) == []


@pytest.mark.parametrize("given", NOT_DECIDED_CHOICES)
def test_choices_that_are_computed_are_not_judged(tmp_path, given):
    assert findings(tmp_path, declared(given)) == []


def test_deeply_nested_choices_do_not_stop_the_check(tmp_path):
    assert findings(tmp_path, declared("choices=" + "[" * 90 + "'a'" + "]" * 90)) == []


@pytest.mark.parametrize("value", ["True", "False", "1", "1.5", "not flag"])
@pytest.mark.parametrize("choices", ["", ", choices=['1']"])
def test_a_default_that_is_no_text_is_one_error(tmp_path, value, choices):
    call = declared(f"default_value={value}{choices}")
    assert outcomes(call) == {"raises"}
    (severity, message), = findings(tmp_path, call)
    assert severity == "error" and "'default_value'" in message and "TypeError" in message


def test_the_choices_are_judged_only_when_the_signature_is_right(tmp_path):
    (_, message), = findings(tmp_path, "DeclareLaunchArgument('mode', 'real', choices=[], description='d')")
    assert "positional argument(s)" in message
    found = findings(tmp_path, "DeclareLaunchArgument('mode', choices=[])")
    assert [severity for severity, _ in found] == ["error", "warning"] and "no 'description'" in found[1][1]


@pytest.mark.parametrize("imports, name, errors", [
    ("from launch.actions import DeclareLaunchArgument as DLA", "DLA", 1),
    ("import launch.actions as la", "la.DeclareLaunchArgument", 1),
    ("from other.actions import DeclareLaunchArgument", "DeclareLaunchArgument", 0)])
def test_the_choices_of_launch_only(tmp_path, imports, name, errors):
    found = findings(tmp_path, f"{name}('mode', choices=[], description='d')",
                     "from launch import LaunchDescription\n" + imports)
    assert len(found) == errors


# --------------------------------------------------------------- conditions

@pytest.mark.parametrize("name", ["IfCondition", "UnlessCondition"])
@pytest.mark.parametrize("call", ['{}(predicate=LaunchConfiguration("x"))', '{}(predicate="use_sim")',
                                  '{}(predicate="true")', '{}(**{{"predicate": x}})', '{}(x, predicate="y")'])
def test_the_name_predicate_is_one_error_that_gives_the_right_one(tmp_path, name, call):
    assert outcomes(call.format(name)) == {"raises"}
    (severity, message), = findings(tmp_path, call.format(name))
    assert severity == "error" and "'predicate'" in message and "'predicate_expression'" in message


def runs(name, text):
    """evaluate_condition_expression() of launch for a fixed text: True, False, or None when it raises."""
    text = text.strip().lower()
    if text not in ("true", "1", "false", "0"):
        return None
    return (text in ("true", "1")) == (name == "IfCondition")


@pytest.mark.parametrize("name", ["IfCondition", "UnlessCondition"])
@pytest.mark.parametrize("how", ["{}({!r})", "{}(predicate_expression={!r})"])
@pytest.mark.parametrize("text", ["true", "false", "1", "0", "TRUE", "False", " true ", "TRUE\n", "\t0"])
def test_a_fixed_condition_is_described_as_launch_reads_it(tmp_path, name, how, text):
    (severity, message), = findings(tmp_path, how.format(name, text))
    said = "always true, so the action always runs" if runs(name, text) \
        else "always false, so the action never runs"
    assert severity == "warning" and "hardcoded string" in message and said in message
    assert "\n" not in message


@pytest.mark.parametrize("imports, call", [
    ("from launch.conditions import UnlessCondition as Not", "Not('true')"),
    ("import launch.conditions as lc", "lc.UnlessCondition('1')"),
])
def test_the_class_decides_and_not_its_name_in_the_file(tmp_path, imports, call):
    (severity, message), = findings(tmp_path, call, "from launch import LaunchDescription\n" + imports)
    assert severity == "warning" and "always false" in message


@pytest.mark.parametrize("name", ["IfCondition", "UnlessCondition"])
@pytest.mark.parametrize("how", ["{}({!r})", "{}(predicate_expression={!r})"])
@pytest.mark.parametrize("text", ["use_sim", " use_sim ", "yes"])
def test_a_bare_word_is_an_error_in_both_forms(tmp_path, name, how, text):
    assert runs(name, text) is None
    (severity, message), = findings(tmp_path, how.format(name, text))
    assert severity == "error" and f"{name}(LaunchConfiguration('{text.strip()}'))" in message


@pytest.mark.parametrize("value", ["f == x", "f(x) == 'true'", "x and 'true'", "''", "'2'", "'$(var x)'"])
def test_a_value_that_is_not_proven_wrong_is_silent(tmp_path, value):
    assert findings(tmp_path, f"IfCondition({value})") == []


# ----------------------------------------------- the command and the hooks

def test_the_command_and_the_workspace_report_have_the_errors(tmp_path):
    source = IMPORTS + ("\n\ndef generate_launch_description():\n    return LaunchDescription([\n"
                        "        DeclareLaunchArgument('one', name='two', description='d'),\n"
                        "        OpaqueFunction(print),\n"
                        "        GroupAction([], condition=IfCondition(predicate_expression='use_sim')),\n"
                        "        GroupAction([], condition=UnlessCondition('true')),\n    ])\n")
    package = make_package(tmp_path, installed=("launch",), files={"launch/robot.launch.py": source})
    result = run_script(str(package / "launch" / "robot.launch.py"))
    assert result.returncode == 1 and result.stdout.count("[ERROR  ]") == 3
    assert result.stdout.count("[WARNING]") == 1 and "always false" in result.stdout
    issues, _skipped, _count = skill_workspace_hook.collect(str(tmp_path))
    first = source.splitlines().index("    return LaunchDescription([") + 2
    assert [(issue["check"], issue["severity"], issue["line"]) for issue in issues] == [
        ("launch", "error", first + n) for n in range(3)]
