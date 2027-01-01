"""Two nodes of one name under conditions: when launch_validator.py takes the conditions for one value.

A small model of launch runs each file of this test for every value of the two
launch arguments and counts the nodes that start together. An error needs two
of them, and silence at most one, but for the cases in MISSED.
"""

import itertools
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from launch_validator import validate_file  # noqa: E402
from scripts import skill_workspace_hook  # noqa: E402
from tests.test_workspace_checks import make_package  # noqa: E402
from tests.timing import cpu_seconds  # noqa: E402

HEAD = """from launch import LaunchDescription
from launch.actions import GroupAction, OpaqueFunction, SetLaunchConfiguration, UnsetLaunchConfiguration
from launch.conditions import IfCondition, UnlessCondition
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node
"""
IF, UNLESS = "IfCondition", "UnlessCondition"
SIM = "LaunchConfiguration('sim')"


def node(kind, read):
    return f"Node(package='demo', executable='driver', name='driver', output='screen', condition={kind}({read}))"


def entry(*lines):
    return "\n\ndef generate_launch_description():\n" + "".join(f"    {line}\n" for line in lines)


def pair(second, before="", between="", read="flag", after=""):
    """Two nodes in variables, with statements around them."""
    lines = [*before.splitlines(), f"one = {node(IF, read)}", *between.splitlines(), f"two = {node(second, read)}",
             *after.splitlines(), "return LaunchDescription([one, two])"]
    return entry(*lines)


def placed(*actions):
    return entry(f"return LaunchDescription([{', '.join(actions)}])")


def sets(value, name="'sim'"):
    return f"SetLaunchConfiguration({name}, {value!r})"


FLAG = f"flag = {SIM}"
OTHER = "flag = LaunchConfiguration('real')"
# name -> (file, finding)
CASES = {
    # one value
    "one flag, If twice": (pair(IF, FLAG), "error"),
    "one flag, If and Unless": (pair(UNLESS, FLAG), None),
    "bound twice before both, If twice": (pair(IF, f"{OTHER}\n{FLAG}"), "error"),
    "bound twice before both, If and Unless": (pair(UNLESS, f"{OTHER}\n{FLAG}"), None),
    "bound again after both": (pair(IF, FLAG, after=OTHER), "error"),
    "bound again to the same value, If twice": (pair(IF, FLAG, FLAG), "error"),
    "bound again to the same value, If and Unless": (pair(UNLESS, FLAG, FLAG), None),
    "an item filled once, If twice": (pair(IF, f"d = {{}}\nd['s'] = {SIM}", read="d['s']"), "error"),
    "an item filled once, If and Unless": (pair(UNLESS, f"d = {{}}\nd['s'] = {SIM}", read="d['s']"), None),
    "an attribute set once, If twice": (
        "\n\nclass Flags:\n    pass\n" + pair(IF, f"k = Flags()\nk.flag = {SIM}", read="k.flag"), "error"),
    "an attribute set once, If and Unless": (
        "\n\nclass Flags:\n    pass\n" + pair(UNLESS, f"k = Flags()\nk.flag = {SIM}", read="k.flag"), None),
    "a flag of the module, bound in try and except": (
        f"\ntry:\n    import missing_module\n    {OTHER}\nexcept ImportError:\n    {FLAG}\n" + pair(IF), "error"),
    "a flag of the module, bound in if and else": (
        f"\nif len('a') == 1:\n    {FLAG}\nelse:\n    {OTHER}\n" + pair(UNLESS), None),
    "two functions, each with this flag": (
        f"\n\ndef front():\n    {FLAG}\n    return {node(IF, 'flag')}\n\n\ndef rear():\n    {FLAG}\n"
        f"    return {node(UNLESS, 'flag')}\n" + placed("front()", "rear()"), None),
    "in one branch and behind it": (entry(
        FLAG, "ld = LaunchDescription()", "if len('a') == 1:", f"    {OTHER}", f"    ld.add_action({node(IF, 'flag')})",
        f"ld.add_action({node(UNLESS, 'flag')})", "return ld"), None),
    # another value for the second one
    "bound between, If and Unless": (pair(UNLESS, "flag = 'true'", "flag = 'false'"), "warning"),
    "bound between, If twice": (pair(IF, FLAG, "flag = 'false'"), "warning"),
    "bound between in one branch": (
        pair(UNLESS, "flag = 'true'", "if len('a') == 1:\n    flag = 'false'"), "warning"),
    "bound between by +=": (pair(UNLESS, "flag = 'tr'\nflag += 'ue'", "flag = 'fal'\nflag += 'se'"), "warning"),
    "bound between by for": (pair(UNLESS, "flag = 'true'", "for flag in ('true', 'false'):\n    pass"), "warning"),
    "bound between by :=": (pair(UNLESS, "flag = 'true'", "print(flag := 'false')"), "warning"),
    "an item changed between": (pair(UNLESS, "d = {'s': 'true'}", "d['s'] = 'false'", "d['s']"), "warning"),
    "an item changed between by update": (
        pair(UNLESS, "d = {'s': 'true'}", "d.update(s='false')", "d['s']"), "warning"),
    "another item changed between": (pair(IF, f"d = {{'s': {SIM}}}", "d['x'] = 1", "d['s']"), "warning"),
    "an attribute changed between": ("\n\nclass Flags:\n    flag = 'true'\n" + pair(
        UNLESS, "k = Flags()", "k.flag = 'false'", "k.flag"), "warning"),
    "a condition in a variable": (entry(
        "c = IfCondition('true')", f"one = {node(IF, 'x')}".replace("IfCondition(x)", "c"), "c = IfCondition('false')",
        f"two = {node(IF, 'x')}".replace("IfCondition(x)", "c"), "return LaunchDescription([one, two])"), "warning"),
    "a flag of the module, bound by the function": (
        f"\nflag = 'true'\n\n\ndef front():\n    return {node(IF, 'flag')}\n" + entry(
            "global flag", "one = front()", "flag = 'false'", f"two = {node(UNLESS, 'flag')}",
            "return LaunchDescription([one, two])"), "warning"),
    "a flag of the module, read by functions between": (
        f"\n\ndef front():\n    return {node(IF, 'flag')}\n\n\ndef rear():\n    return {node(UNLESS, 'flag')}\n\n\n"
        "flag = 'true'\none = front()\nflag = 'false'\ntwo = rear()\n" + placed("one", "two"), "warning"),
    "one value for each turn, and behind the loop": (entry(
        "ld = LaunchDescription()", "for flag in ('true', 'false'):", f"    ld.add_action({node(IF, 'flag')})",
        f"ld.add_action({node(UNLESS, 'flag')})", "return ld"), "warning"),
    "next": (entry("it = iter(('true', 'false'))",
                   f"return LaunchDescription([{node(IF, 'next(it)')}, {node(UNLESS, 'next(it)')}])"), "warning"),
    "next, If twice": (entry("it = iter(('true', 'false'))",
                             f"return LaunchDescription([{node(IF, 'next(it)')}, {node(IF, 'next(it)')}])"), "warning"),
    "pop": (pair(UNLESS, "it = ['false', 'true']", read="it.pop()"), "warning"),
    # set while launch runs
    "set between, If and Unless": (placed(node(IF, SIM), sets("false"), node(UNLESS, SIM)), "warning"),
    "set between, If twice": (placed(sets("true"), node(IF, SIM), sets("false"), node(IF, SIM)), "warning"),
    "set between by add_action": (entry(
        "ld = LaunchDescription()", f"ld.add_action({node(IF, SIM)})", f"ld.add_action({sets('false')})",
        f"ld.add_action({node(UNLESS, SIM)})", "return ld"), "warning"),
    "set between, in variables": (entry(
        f"one = {node(IF, SIM)}", f"two = {node(UNLESS, SIM)}", f"off = {sets('false')}",
        "return LaunchDescription([one, off, two])"), "warning"),
    "set between, a flag in a variable": (entry(
        FLAG, f"return LaunchDescription([{node(IF, 'flag')}, {sets('false')}, {node(UNLESS, 'flag')}])"), "warning"),
    "set between in a group that is not scoped": (placed(
        node(IF, SIM), f"GroupAction([{sets('false')}], scoped=False)", node(UNLESS, SIM)), "warning"),
    "set between by a function": (
        "\n\ndef switch(context):\n    context.launch_configurations['sim'] = 'false'\n" + placed(
            node(IF, SIM), "OpaqueFunction(function=switch)", node(UNLESS, SIM)), "warning"),
    "set between by a helper": (f"\n\ndef switch():\n    return {sets('false')}\n" + placed(
        node(IF, SIM), "switch()", node(UNLESS, SIM)), "warning"),
    "a name that is not written": (
        "\nNAME = ''.join(['s', 'im'])\n" + placed(node(IF, SIM), sets("false", "NAME"), node(UNLESS, SIM)), "warning"),
    "a group with a value of its own": (placed(
        node(IF, SIM), f"GroupAction([{node(UNLESS, SIM)}], launch_configurations={{'sim': 'false'}})"), "warning"),
    "two groups with values of their own": (placed(
        *(f"GroupAction([{node(IF, SIM)}], launch_configurations={{'sim': '{value}'}})"
          for value in ("true", "false"))), "warning"),
    "set before both, If twice": (placed(sets("true"), node(IF, SIM), node(IF, SIM)), "error"),
    "set before both, If and Unless": (placed(sets("true"), node(IF, SIM), node(UNLESS, SIM)), None),
    "set before both, in variables": (entry(
        f"off = {sets('true')}", f"one = {node(IF, SIM)}", f"two = {node(IF, SIM)}",
        "return LaunchDescription([off, one, two])"), "error"),
    "set after both": (placed(node(IF, SIM), node(IF, SIM), sets("false")), "error"),
    "another name set between, If twice": (placed(node(IF, SIM), sets("false", "'x'"), node(IF, SIM)), "error"),
    "another name set between, If and Unless": (placed(node(IF, SIM), sets("false", "'x'"), node(UNLESS, SIM)), None),
    "set between in a scoped group": (placed(node(IF, SIM), f"GroupAction([{sets('false')}])", node(IF, SIM)), "error"),
    "a group that passes the value on": (placed(
        node(IF, SIM), f"GroupAction([{node(IF, SIM)}], launch_configurations={{'sim': {SIM}}})"), "error"),
    # not seen, see docs/TOOLS.md
    "both in one turn of a loop": (entry(
        "ld = LaunchDescription()", "for flag in ('true', 'false'):", f"    ld.add_action({node(IF, 'flag')})",
        f"    ld.add_action({node(UNLESS, 'flag')})", "return ld"), None),
    "an item changed by another name of the dict": (
        pair(UNLESS, "d = {'s': 'true'}\ne = d", "e['s'] = 'false'", "d['s']"), None),
}
MISSED = ("both in one turn of a loop", "an item changed by another name of the dict")


class Action(SimpleNamespace):
    condition = None

    def run(self, context, started):
        if self.condition is None or self.condition(context):
            self.act(context, started)


def model():
    """The names that the files here import, as far as conditions need them."""
    def value(read, context):
        return read(context) if callable(read) else read

    def actions(entities, context, started):
        for entity in entities:
            entity.run(context, started)

    def group(entities, scoped=True, launch_configurations=None):
        def act(context, started):
            inner = dict(context) if scoped else context
            inner.update({name: value(given, context) for name, given in (launch_configurations or {}).items()})
            actions(entities, inner, started)
        return Action(act=act)

    def description(entities=()):
        found = list(entities)
        return SimpleNamespace(add_action=found.append, run=lambda context, started: actions(found, context, started))

    return {
        "LaunchDescription": description,
        "GroupAction": group,
        "SetLaunchConfiguration": lambda name, given: Action(
            act=lambda context, started: context.update({name: value(given, context)})),
        "OpaqueFunction": lambda function: Action(
            act=lambda context, started: function(SimpleNamespace(launch_configurations=context))),
        "LaunchConfiguration": lambda name: lambda context: context[name],
        "IfCondition": lambda read: lambda context: value(read, context) == "true",
        "UnlessCondition": lambda read: lambda context: value(read, context) != "true",
        "Node": lambda condition=None, **given: Action(
            condition=condition, act=lambda context, started: started.append(given["name"]))}


def most_started(body):
    most = 0
    for sim, real in itertools.product(("true", "false"), repeat=2):
        names, started = model(), []
        exec(compile(body, "case", "exec"), names)  # a short program of this file
        names["generate_launch_description"]().run({"sim": sim, "real": real}, started)
        most = max(most, len(started))
    return most


def severity(tmp_path, body):
    path = tmp_path / "case.launch.py"
    path.write_text(HEAD + body, encoding="utf-8")
    issues = validate_file(str(path))
    assert not [one for one in issues if one.severity == "error" and "Duplicate node name" not in one.message]
    found = {one.severity for one in issues if "Duplicate node name" in one.message}
    return found.pop() if found else None


@pytest.mark.parametrize("case", CASES)
def test_two_nodes_under_conditions(tmp_path, case):
    body, expected = CASES[case]
    assert severity(tmp_path, body) == expected
    most = most_started(body)
    assert most > 1 if expected == "error" or case in MISSED else expected == "warning" or most == 1


BESIDE_A_PUSH = (  # the check has less proof when a namespace is pushed somewhere
    "bound twice before both, If twice", "bound again after both", "bound again to the same value, If twice",
    "an item filled once, If twice", "an attribute set once, If twice", "a flag of the module, bound in try and except")


@pytest.mark.parametrize("case", CASES)
def test_two_nodes_under_conditions_beside_a_push(tmp_path, case):
    body, expected = CASES[case]
    group, start = "GroupAction([PushRosNamespace('elsewhere')])", "ld = LaunchDescription()"
    beside = (body.replace(start, f"{start}\n    ld.add_action({group})") if start in body
              else body.replace("return LaunchDescription([", f"return LaunchDescription([{group}, "))
    assert group in beside
    found = severity(tmp_path, "from launch_ros.actions import PushRosNamespace\n" + beside)
    assert found == ("warning" if case in BESIDE_A_PUSH else expected)


@pytest.mark.parametrize("case, errors", [("set between, If twice", 0), ("set before both, If twice", 1)])
def test_a_flag_that_is_set_between_does_not_stop_the_work(tmp_path, case, errors):
    """The hook passes on errors only."""
    make_package(tmp_path, installed=("launch",), files={"launch/demo.launch.py": HEAD + CASES[case][0]})
    issues = [one for one in skill_workspace_hook.collect(str(tmp_path))[0] if one["check"] == "launch"]
    assert [one["severity"] for one in issues] == ["error"] * errors


def test_an_include_that_is_given_a_value_is_not_counted(tmp_path):
    """It mostly passes the value on that the file has; see docs/TOOLS.md."""
    include = "IncludeLaunchDescription(given, launch_arguments={'sim': 'false'}.items())"
    text = "from launch.actions import IncludeLaunchDescription\nfrom my_robot import given\n" + placed(
        node(IF, SIM), include, node(IF, SIM))
    assert severity(tmp_path, text) == "error"


def test_a_condition_that_changes_does_not_end_the_check(tmp_path):
    """A third node under the first condition is still an error."""
    lines = (FLAG, f"one = {node(IF, 'flag')}", f"three = {node(IF, 'flag')}", OTHER, f"two = {node(IF, 'flag')}",
             "return LaunchDescription([one, two, three])")
    path = tmp_path / "case.launch.py"
    path.write_text(HEAD + entry(*lines), encoding="utf-8")
    found = [(one.severity, one.line) for one in validate_file(str(path)) if "Duplicate" in one.message]
    first = (HEAD + entry(*lines)).split("\n").index("    " + lines[1]) + 1
    assert found == [("error", first + 1), ("warning", first + 3)]


@pytest.mark.no_cover
@pytest.mark.parametrize("before", [
    "    flag = LaunchConfiguration('c{0}')\n", "    d['x'] = LaunchConfiguration('c{0}')\n",
    "    ld.add_action(SetLaunchConfiguration('c{0}', 'true'))\n"], ids=["bound", "changed", "set"])
def test_a_flag_that_changes_for_each_of_many_nodes(tmp_path, before):
    """The time grows with the file, not with its square."""
    read = re.match(r"    (flag|d\['x'\])", before)
    read = read[1] if read else "LaunchConfiguration('c{0}')"
    line = "    ld.add_action(" + node(IF, read).replace("'driver', output", "'n{1}', output") + ")\n"

    def took(size):
        body = "".join((before + line).format(number, number // 2) for number in range(size))
        path = tmp_path / f"many{size}.launch.py"
        path.write_text(HEAD + entry("ld = LaunchDescription()", "d = {}") + body + "    return ld\n")
        used = cpu_seconds()
        issues = validate_file(str(path))
        spent = used()
        assert sum("Duplicate" in one.message for one in issues) == size // 2
        return spent
    took(10)
    small, large = min(took(200) for _ in range(3)), min(took(1600) for _ in range(2))
    assert large < 20 * small  # 8 times the size; the square of it is 64
