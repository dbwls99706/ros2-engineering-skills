"""The namespace that a node really gets, and what launch_validator says about two nodes of one name.

NAMES holds the names that launch gives the nodes of each case. They were read
on Humble to Rolling with the real launch and launch_ros: the description was
visited with a LaunchContext, and then what its event handlers and timers
return. No process was started. '~' stands for a node for which launch sets no
namespace; the validator takes it for the root namespace.
"""

import ast
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import launch_validator  # noqa: E402

IMPORTS = {
    "launch": "LaunchDescription LaunchDescriptionSource",
    "launch.actions": "GroupAction IncludeLaunchDescription LogInfo OpaqueFunction PopLaunchConfigurations "
                      "PushLaunchConfigurations RegisterEventHandler ResetLaunchConfigurations SetLaunchConfiguration "
                      "TimerAction UnsetLaunchConfiguration",
    "launch.conditions": "IfCondition UnlessCondition",
    "launch.event_handlers": "OnProcessExit OnProcessStart",
    "launch.substitutions": "LaunchConfiguration TextSubstitution",
    "launch_ros.actions": "ComposableNodeContainer LifecycleNode Node PushRosNamespace"}
FUNCTIONS = {
    "pushes": "def pushes(*_):\n    return [PushRosNamespace('robot')]\n\n\n",
    "one_push": "def one_push():\n    return PushRosNamespace('robot')\n\n\n",
    "keeps_its_push": "def keeps_its_push(*_):\n    return [GroupAction([PushRosNamespace('robot')])]\n\n\n"}
SHORT = {"P": "PushRosNamespace", "G": "GroupAction", "If": "IfCondition", "Unless": "UnlessCondition",
         "Set": "SetLaunchConfiguration", "Timer": "TimerAction", "Description": "LaunchDescription",
         "Include": "IncludeLaunchDescription", "Opaque": "OpaqueFunction"}
KEEP = "{'ros_namespace': LaunchConfiguration('ros_namespace')}"
ROBOT = "{'ros_namespace': '/robot'}"
OTHER = "{'other': 'x'}"
START = "RegisterEventHandler(OnProcessStart(on_start=[{cam}]))"
EXIT = "RegisterEventHandler(OnProcessExit(on_exit=[{cam}]))"
TIMER = "Timer(period=1.0, actions=[{cam}])"
NO_INCLUDE = "Include(LaunchDescriptionSource(Description([]))"
# {cam} is a Node of that name, {cam, namespace='/a'} one with more arguments, and m a launch configuration that is
# 'true' in a first launch and 'false' in a second one.
CASES = {
    # groups
    "scoped group": "{cam}, G([P('robot'), {other}]), {cam}",
    "scoped group below a push": "P('robot'), G([{cam}]), {cam}",
    "unscoped group": "{cam}, G(scoped=False, actions=[P('robot')]), {cam}",
    "unscoped group, positional": "{cam}, G([P('robot')], scoped=False), {cam}",
    "unscoped group and the absolute name": "{cam, namespace='/robot'}, G(scoped=False, actions=[P('robot')]), {cam}",
    "unscoped group in an unscoped group":
        "{cam}, G(scoped=False, actions=[G(scoped=False, actions=[P('robot')])]), {cam}",
    "unscoped group in a scoped one": "{cam}, G([G(scoped=False, actions=[P('robot')])]), {cam}",
    "node after an unscoped group in a scoped one": "{cam}, G([G(scoped=False, actions=[P('robot')]), {cam}])",
    "node in an unscoped group": "{cam}, G(scoped=False, actions=[P('robot'), {cam}])",
    "after a node in an unscoped group": "G(scoped=False, actions=[P('robot'), {cam}]), {cam}",
    "two unscoped groups": "G([P('a')], scoped=False), G([P('b')], scoped=False), {cam}, {cam, namespace='/a/b'}",
    "scoped=0": "{cam}, G([P('robot')], scoped=0), {cam}",
    "scoped=None": "{cam}, G([P('robot')], scoped=None), {cam}",
    "forwarding=False": "P('robot'), {cam}, G([{cam}], forwarding=False)",
    "forwarding=None": "P('robot'), {cam}, G([{cam}], forwarding=None)",
    "forwarding=False below a node": "{cam}, P('robot'), G([{cam}], forwarding=False)",
    "two groups with forwarding=False": "P('a'), G([{cam}], forwarding=False), P('b'), G([{cam}], forwarding=False)",
    "two nodes with forwarding=False": "P('a'), G([{cam}, {cam}], forwarding=False)",
    "push with forwarding=False": "P('a'), G([P('b'), {cam}], forwarding=False), {cam, namespace='/b'}",
    "forwarding=False of an unscoped group": "P('a'), {cam}, G([{cam}], scoped=False, forwarding=False)",
    "forwarding=True": "P('a'), {cam}, G([{cam}], forwarding=True)",
    # launch configurations
    "configuration of a group": f"{{cam, namespace='/robot'}}, G([{{cam}}], launch_configurations={ROBOT})",
    "configuration of a scoped group": f"{{cam}}, G([{{other}}], launch_configurations={ROBOT}), {{cam}}",
    "configuration of an unscoped group":
        f"{{cam}}, G([{{other}}], scoped=False, launch_configurations={ROBOT}), {{cam}}",
    "configuration of an unscoped group and the absolute name":
        f"{{cam, namespace='/robot'}}, G([{{other}}], scoped=False, launch_configurations={ROBOT}), {{cam}}",
    "configuration that is kept":
        f"P('robot'), {{cam}}, G([{{cam}}], forwarding=False, launch_configurations={KEEP})",
    "another configuration": f"P('robot'), {{cam}}, G([{{cam}}], forwarding=False, launch_configurations={OTHER})",
    "set": "{cam}, Set('ros_namespace', '/robot'), {cam}",
    "set, relative": "{cam, namespace='/robot'}, Set('ros_namespace', 'robot'), {cam}",
    "set, by keyword": "{cam}, Set(name='ros_namespace', value='/robot'), {cam}",
    "set below a push": "P('a'), {cam}, Set('ros_namespace', '/a'), {cam}",
    "set something else": "{cam}, Set('other', '/robot'), {cam}",
    "set with a condition": "{cam}, Set('ros_namespace', '/robot', condition=If(m)), {cam}",
    "unset": "P('robot'), {cam}, UnsetLaunchConfiguration('ros_namespace'), {cam}",
    "unset and before the push": "{cam}, P('robot'), UnsetLaunchConfiguration('ros_namespace'), {cam}",
    "reset": "P('robot'), {cam}, ResetLaunchConfigurations(), {cam}",
    "reset that keeps it": f"P('robot'), {{cam}}, ResetLaunchConfigurations({KEEP}), {{cam}}",
    "push and pop": "{cam}, PushLaunchConfigurations(), P('robot'), PopLaunchConfigurations(), {cam}",
    "two nodes behind a pop": "PushLaunchConfigurations(), P('robot'), PopLaunchConfigurations(), {cam}, {cam}",
    "arguments of an include": f"{{cam}}, {NO_INCLUDE}, launch_arguments={ROBOT}.items()), {{cam}}",
    "arguments of an include, as a list":
        f"{{cam}}, {NO_INCLUDE}, launch_arguments=[('ros_namespace', '/robot')]), {{cam}}",
    "include": f"{{cam}}, {NO_INCLUDE}, launch_arguments={OTHER}.items()), {{cam}}",
    "include in a group": f"{{cam}}, G([{NO_INCLUDE}, launch_arguments={ROBOT}.items())]), {{cam}}",
    # lists and functions
    "description in the list": "{cam}, Description([P('robot')]), {cam}",
    "unpacked list": "{cam}, *[P('robot')], {cam}",
    "function that pushes": "{cam}, OpaqueFunction(function=pushes), {cam}",
    "two nodes behind a function that pushes": "OpaqueFunction(function=pushes), {cam}, {cam}",
    "function that ends its push": "{cam}, OpaqueFunction(function=keeps_its_push), {cam}",
    "lambda that pushes": "{cam}, OpaqueFunction(function=lambda context: [P('robot')]), {cam}",
    "push from a call": "{cam}, one_push(), {cam}",
    "pushes from a call": "{cam}, *pushes(), {cam}",
    # conditions
    "false push": "{cam}, P('robot', condition=If('false')), {cam}",
    "true push": "{cam}, P('robot', condition=If('true')), {cam}",
    "0": "{cam}, P('robot', condition=If('0')), {cam}",
    "1": "{cam}, P('robot', condition=If('1')), {cam}",
    "spaces and capitals": "{cam}, P('robot', condition=If(' FALSE ')), {cam}",
    "line end": "{cam}, P('robot', condition=If('false\\n')), {cam}",
    "by keyword": "{cam}, P('robot', condition=If(predicate_expression='false')), {cam}",
    "unless true": "{cam}, P('robot', condition=Unless('true')), {cam}",
    "unless false": "{cam}, P('robot', condition=Unless('false')), {cam}",
    "condition=None": "{cam}, P('robot', condition=None), {cam}",
    "false push in one of two groups": "G([P('robot', condition=If('false')), {cam}]), G([P('robot'), {cam}])",
    "false push below another": "P('a'), {cam}, P('b', condition=If('false')), {cam}",
    "false unscoped group": "{cam}, G([P('robot')], scoped=False, condition=If('false')), {cam}",
    "true unscoped group": "{cam}, G([P('robot')], scoped=False, condition=If('1')), {cam}",
    "unscoped group with a condition": "{cam}, G([P('robot')], scoped=False, condition=If(m)), {cam}",
    "push with a condition": "{cam}, P('robot', condition=If(m)), {cam}",
    "two nodes behind it": "P('robot', condition=If(m)), {cam}, {cam}",
    "absolute names around it": "{cam, namespace='/a'}, P('robot', condition=If(m)), {cam, namespace='/a'}",
    "absolute push behind it": "P('a', condition=If(m)), P('/robot'), {cam}, {cam, namespace='/robot'}",
    "same push in two groups": "G([P('robot', condition=If(m)), {cam}]), G([P('robot', condition=If(m)), {cam}])",
    "other push in two groups": "G([P('a', condition=If(m)), {cam}]), G([P('b', condition=If(m)), {cam}])",
    "opposite pushes in two groups":
        "G([P('robot', condition=If(m)), {cam}]), G([P('robot', condition=Unless(m)), {cam}])",
    "one push has a condition": "G([P('robot', condition=If(m)), {cam}]), G([P('robot'), {cam}])",
    "one of two pushes": "P('a', condition=If(m)), P('b', condition=Unless(m)), {cam}, {cam}",
    "node with the condition of the push": "{cam}, P('robot', condition=If(m)), {cam, condition=If(m)}",
    "node with the opposite condition": "{cam}, P('robot', condition=If(m)), {cam, condition=Unless(m)}",
    "both nodes with the condition":
        "{cam, condition=If(m)}, P('robot', condition=If(m)), {cam, condition=If(m)}",
    "both nodes with the opposite condition":
        "{cam, condition=Unless(m)}, P('robot', condition=If(m)), {cam, condition=Unless(m)}",
    "nodes that never start": "{cam, condition=If('false')}, {cam, condition=If('false')}",
    "one node never starts": "{cam}, {cam, condition=If('false')}",
    "nodes that always start": "{cam, condition=If('true')}, {cam, condition=Unless('0')}",
    "node with condition=None": "{cam}, {cam, condition=None}",
    "group with condition=None": "{cam}, G([{cam}], condition=None)",
    "group that never runs": "{cam}, G([{cam}], condition=If('false'))",
    "timer that never runs": "{cam}, Timer(period=1.0, actions=[{cam}], condition=If('false'))",
    "timer with a condition": "{cam}, Timer(period=1.0, actions=[{cam}], condition=If(m))",
    # how names are joined
    "absolute name and push": "{cam, namespace='/robot'}, P('robot'), {cam}",
    "absolute push and name": "P('/robot'), {cam}, {cam, namespace='/robot'}",
    "relative name": "{cam, namespace='robot'}, {cam, namespace='/robot'}",
    "slash at the end": "{cam, namespace='/robot/'}, P('robot'), {cam}",
    "absolute push in a push": "G([P('robot'), P('/x'), {cam}]), G([P('robot'), P('x'), {cam}])",
    "one absolute push below two": "G([P('a'), P('/shared'), {cam}]), G([P('b'), P('/shared'), {cam}])",
    "push of the root": "G([P('a'), P('/'), {cam}]), G([P('a'), {cam}])",
    "root name below a push": "P('robot'), {cam}, {cam, namespace='/'}",
    "empty name below a push": "P('robot'), {cam}, {cam, namespace=''}",
    "empty name and root name": "{cam, namespace=''}, {cam, namespace='/'}",
    "empty name": "{cam}, {cam, namespace=''}",
    "root name": "{cam}, {cam, namespace='/'}",
    # namespace=None is no namespace
    "both None": "{cam, namespace=None}, {cam, namespace=None}",
    "one None": "{cam}, {cam, namespace=None}",
    "None below a push": "P('robot'), {cam, namespace=None}, {cam, namespace='/robot'}",
    "None and the root name below a push": "P('robot'), {cam, namespace=None}, {cam, namespace='/'}",
    "None and another name": "{cam, namespace=None}, {cam, namespace='a'}",
    # what is started later
    "event handler in a group": f"G([P('robot'), {{cam}}, {START}])",
    "event handlers in two groups": f"G([P('a'), {EXIT}]), G([P('b'), {EXIT}])",
    "event handler below a push": f"P('robot'), {{cam}}, {START}",
    "event handler before a push": f"{{cam}}, {START}, P('robot')",
    "two nodes of an event handler": "RegisterEventHandler(OnProcessExit(on_exit=[{cam}, {cam}]))",
    "push in an event handler":
        "{cam, namespace='/robot'}, RegisterEventHandler(OnProcessStart(on_start=[P('robot'), {cam}]))",
    "timer in a group": f"G([P('robot'), {{cam}}, {TIMER}])",
    "timers in two groups": f"G([P('a'), {TIMER}]), G([P('b'), {TIMER}])",
    "timer below a push": f"P('robot'), {{cam}}, {TIMER}",
    "timer before a push": f"{{cam}}, {TIMER}, P('robot')",
    "timer without a push": f"{{cam}}, {TIMER}",
}
# The names of the nodes called cam, in the order in which they start; behind "|" those of the second launch.
NAMES = {
    "scoped group": "~/cam ~/cam",
    "scoped group below a push": "/robot/cam /robot/cam",
    "unscoped group": "~/cam /robot/cam",
    "unscoped group, positional": "~/cam /robot/cam",
    "unscoped group and the absolute name": "/robot/cam /robot/cam",
    "unscoped group in an unscoped group": "~/cam /robot/cam",
    "unscoped group in a scoped one": "~/cam ~/cam",
    "node after an unscoped group in a scoped one": "~/cam /robot/cam",
    "node in an unscoped group": "~/cam /robot/cam",
    "after a node in an unscoped group": "/robot/cam /robot/cam",
    "two unscoped groups": "/a/b/cam /a/b/cam",
    "scoped=0": "~/cam /robot/cam",
    "scoped=None": "~/cam /robot/cam",
    "forwarding=False": "/robot/cam ~/cam",
    "forwarding=None": "/robot/cam ~/cam",
    "forwarding=False below a node": "~/cam ~/cam",
    "two groups with forwarding=False": "~/cam ~/cam",
    "two nodes with forwarding=False": "~/cam ~/cam",
    "push with forwarding=False": "/b/cam /b/cam",
    "forwarding=False of an unscoped group": "/a/cam /a/cam",
    "forwarding=True": "/a/cam /a/cam",
    "configuration of a group": "/robot/cam /robot/cam",
    "configuration of a scoped group": "~/cam ~/cam",
    "configuration of an unscoped group": "~/cam /robot/cam",
    "configuration of an unscoped group and the absolute name": "/robot/cam /robot/cam",
    "configuration that is kept": "/robot/cam /robot/cam",
    "another configuration": "/robot/cam ~/cam",
    "set": "~/cam /robot/cam",
    "set, relative": "/robot/cam /robot/cam",
    "set, by keyword": "~/cam /robot/cam",
    "set below a push": "/a/cam /a/cam",
    "set something else": "~/cam ~/cam",
    "set with a condition": "~/cam /robot/cam | ~/cam ~/cam",
    "unset": "/robot/cam ~/cam",
    "unset and before the push": "~/cam ~/cam",
    "reset": "/robot/cam ~/cam",
    "reset that keeps it": "/robot/cam /robot/cam",
    "push and pop": "~/cam ~/cam",
    "two nodes behind a pop": "~/cam ~/cam",
    "arguments of an include": "~/cam /robot/cam",
    "arguments of an include, as a list": "~/cam /robot/cam",
    "include": "~/cam ~/cam",
    "include in a group": "~/cam ~/cam",
    "description in the list": "~/cam /robot/cam",
    "unpacked list": "~/cam /robot/cam",
    "function that pushes": "~/cam /robot/cam",
    "two nodes behind a function that pushes": "/robot/cam /robot/cam",
    "function that ends its push": "~/cam ~/cam",
    "lambda that pushes": "~/cam /robot/cam",
    "push from a call": "~/cam /robot/cam",
    "pushes from a call": "~/cam /robot/cam",
    "false push": "~/cam ~/cam",
    "true push": "~/cam /robot/cam",
    "0": "~/cam ~/cam",
    "1": "~/cam /robot/cam",
    "spaces and capitals": "~/cam ~/cam",
    "line end": "~/cam ~/cam",
    "by keyword": "~/cam ~/cam",
    "unless true": "~/cam ~/cam",
    "unless false": "~/cam /robot/cam",
    "condition=None": "~/cam /robot/cam",
    "false push in one of two groups": "~/cam /robot/cam",
    "false push below another": "/a/cam /a/cam",
    "false unscoped group": "~/cam ~/cam",
    "true unscoped group": "~/cam /robot/cam",
    "unscoped group with a condition": "~/cam /robot/cam | ~/cam ~/cam",
    "push with a condition": "~/cam /robot/cam | ~/cam ~/cam",
    "two nodes behind it": "/robot/cam /robot/cam | ~/cam ~/cam",
    "absolute names around it": "/a/cam /a/cam | /a/cam /a/cam",
    "absolute push behind it": "/robot/cam /robot/cam | /robot/cam /robot/cam",
    "same push in two groups": "/robot/cam /robot/cam | ~/cam ~/cam",
    "other push in two groups": "/a/cam /b/cam | ~/cam ~/cam",
    "opposite pushes in two groups": "/robot/cam ~/cam | ~/cam /robot/cam",
    "one push has a condition": "/robot/cam /robot/cam | ~/cam /robot/cam",
    "one of two pushes": "/a/cam /a/cam | /b/cam /b/cam",
    "node with the condition of the push": "~/cam /robot/cam | ~/cam",
    "node with the opposite condition": "~/cam | ~/cam ~/cam",
    "both nodes with the condition": "~/cam /robot/cam | -",
    "both nodes with the opposite condition": "- | ~/cam ~/cam",
    "nodes that never start": "-",
    "one node never starts": "~/cam",
    "nodes that always start": "~/cam ~/cam",
    "node with condition=None": "~/cam ~/cam",
    "group with condition=None": "~/cam ~/cam",
    "group that never runs": "~/cam",
    "timer that never runs": "~/cam",
    "timer with a condition": "~/cam ~/cam | ~/cam",
    "absolute name and push": "/robot/cam /robot/cam",
    "absolute push and name": "/robot/cam /robot/cam",
    "relative name": "/robot/cam /robot/cam",
    "slash at the end": "/robot/cam /robot/cam",
    "absolute push in a push": "/x/cam /robot/x/cam",
    "one absolute push below two": "/shared/cam /shared/cam",
    "push of the root": "/cam /a/cam",
    "root name below a push": "/robot/cam /cam",
    "empty name below a push": "/robot/cam /robot/cam",
    "empty name and root name": "/cam /cam",
    "empty name": "~/cam /cam",
    "root name": "~/cam /cam",
    "both None": "~/cam ~/cam",
    "one None": "~/cam ~/cam",
    "None below a push": "/robot/cam /robot/cam",
    "None and the root name below a push": "/robot/cam /cam",
    "None and another name": "~/cam /a/cam",
    "event handler in a group": "/robot/cam ~/cam",
    "event handlers in two groups": "~/cam ~/cam",
    "event handler below a push": "/robot/cam /robot/cam",
    "event handler before a push": "~/cam /robot/cam",
    "two nodes of an event handler": "~/cam ~/cam",
    "push in an event handler": "/robot/cam /robot/cam",
    "timer in a group": "/robot/cam /robot/cam",
    "timers in two groups": "/a/cam /b/cam",
    "timer below a push": "/robot/cam /robot/cam",
    "timer before a push": "~/cam ~/cam",
    "timer without a push": "~/cam ~/cam",
}
HUMBLE = {  # where they differ there
    "timer in a group": "/robot/cam ~/cam",
    "timers in two groups": "~/cam ~/cam",
    "timer before a push": "~/cam /robot/cam",
}


def written(body, variables=False, kinds=("Node",), added=False):
    """The launch file of a case. The nodes take turns in *kinds*.

    With *variables*, each node stands in a variable; with *added*, add_action() gives the description its actions.
    """
    body = re.sub(r"\b([A-Z][a-z]*)(?=\()", lambda name: SHORT.get(name[1], name[1]), body)
    body = re.sub(r"\((m)\)", "(LaunchConfiguration('m'))", body)
    nodes = []

    def node(found):
        kind = kinds[len(nodes) % len(kinds)]
        more = found[2] if kind == "Node" or "namespace=" in found[2] else found[2] + ", namespace=None"
        nodes.append(f"{kind}(package='demo', executable='driver', output='screen', name='{found[1]}'{more})")
        return f"node{len(nodes)}" if variables else nodes[-1]

    body = re.sub(r"\{(\w+)((?:, [^{}]*)?)\}", node, body)
    held = "".join(f"    node{index} = {call}\n" for index, call in enumerate(nodes, 1)) if variables else ""
    text = "".join(FUNCTIONS[name] for name in FUNCTIONS if re.search(rf"\b{name}\b", body))
    text += f"def generate_launch_description():\n{held}"
    if added:
        parts = [ast.get_source_segment(f"[{body}]", part) for part in ast.parse(f"[{body}]").body[0].value.elts]
        text += "    ld = LaunchDescription()\n" + "".join(
            f"    for one in {part[1:]}:\n        ld.add_action(one)\n" if part.startswith("*")
            else f"    ld.add_action({part})\n" for part in parts) + "    return ld\n"
    else:
        text += f"    return LaunchDescription([{body}])\n"
    used = [(module, [name for name in names.split() if re.search(rf"\b{name}\b", text)])
            for module, names in IMPORTS.items()]  # a class that is only imported can already make a file unclear
    return "".join(f"from {module} import {', '.join(names)}\n" for module, names in used if names) + "\n\n" + text


def severity(tmp_path, text):
    path = tmp_path / "demo.launch.py"
    path.write_text(text, encoding="utf-8")
    found = [issue for issue in launch_validator.validate_file(str(path)) if "Duplicate node name" in issue.message]
    assert all(len(issue.message) < 250 and "0x" not in issue.message for issue in found)
    return "error" if any(one.severity == "error" for one in found) else "warning" if found else None


def expected(case):
    """An error when two nodes get one name in every launch that starts one of them, a warning when in some of them."""
    launches = [launch.replace("~", "").split() for names in (NAMES[case], HUMBLE.get(case, NAMES[case]))
                for launch in names.split(" | ") if launch != "-"]
    twice = [len(set(names)) < len(names) for names in launches]
    return "error" if twice and all(twice) else "warning" if any(twice) else None


UNCLEAR = {  # what a function pushes, and what is popped, is not followed
    "function that pushes": "warning", "lambda that pushes": "warning", "push from a call": "warning",
    "pushes from a call": "warning", "push and pop": None}
MISSED = ("configuration of a group", "configuration of an unscoped group and the absolute name", "set, relative",
          "push in an event handler")  # when variables hold the nodes
SURE = ("timer with a condition",)  # a condition around the variable of one node does not weaken the error


@pytest.mark.parametrize("case", CASES)
def test_two_nodes_of_one_name(tmp_path, case):
    assert severity(tmp_path, written(CASES[case])) == UNCLEAR.get(case, expected(case))


@pytest.mark.parametrize("case", CASES)
def test_nodes_in_variables_do_not_contradict_that(tmp_path, case):
    """With the nodes in variables the check may be less sure."""
    found, real = severity(tmp_path, written(CASES[case], variables=True)), expected(case)
    if case in MISSED:
        assert (found, real) == (None, "error")
    elif case in SURE:
        assert (found, real) == ("error", "warning")
    else:
        assert found in {"error": ("error", "warning"), "warning": ("warning",), None: (None, "warning")}[real]


@pytest.mark.parametrize("variables", [False, True], ids=["in-place", "in-variables"])
@pytest.mark.parametrize("case", CASES)
def test_actions_that_are_added_one_by_one_do_not_contradict_that(tmp_path, case, variables):
    """ld.add_action(...) for each action: like the list, but the check may be less sure."""
    found, real = severity(tmp_path, written(CASES[case], variables, added=True)), expected(case)
    if case in MISSED:
        assert found in (None, "warning", "error") and real == "error"
    elif case in SURE:
        assert found == ("error" if variables else "warning") and real == "warning"
    else:
        assert found in {"error": ("error", "warning"), "warning": ("warning",), None: (None, "warning")}[real]


def test_there_are_names_for_each_case():
    assert set(NAMES) == set(CASES) and set(HUMBLE) <= set(CASES)


KINDS = [("ComposableNodeContainer",), ("Node", "ComposableNodeContainer"), ("ComposableNodeContainer", "Node"),
         ("LifecycleNode", "ComposableNodeContainer")]


@pytest.mark.parametrize("kinds", KINDS, ids="-".join)
def test_containers_and_lifecycle_nodes_are_nodes(tmp_path, kinds):
    for case, body in CASES.items():
        for variables in (False, True):
            as_nodes = severity(tmp_path, written(body, variables))
            assert severity(tmp_path, written(body, variables, kinds)) == as_nodes, (case, variables)


COMPONENT = "ComposableNode(package='demo', plugin='demo::Demo', name='cam')"


def container(name, more=""):
    return f"ComposableNodeContainer(package='c', executable='e', output='screen', namespace='', name={name}{more})"


@pytest.mark.parametrize("actions, found", [
    ([container("'cam'"), container("'cam'")], "error"),
    ([container("'cam'"), container("'cam'", ", condition=choose()")], "warning"),
    ([container("'cam'"), container("'cam'", ", **more()")], None),  # it may give a condition
    ([container("LaunchConfiguration('n')"), container("LaunchConfiguration('n')")], None),
    ([container("'cam'"), "OtherContainer(name='cam', namespace='')"], None),
    ([container("'cam'", f", composable_node_descriptions=[{COMPONENT}]")], None),
    ([container("'a'", f", composable_node_descriptions=[{COMPONENT}]"),
      container("'b'", f", composable_node_descriptions=[{COMPONENT}]")], None),
    ([container("'cam'"), "LoadComposableNodes(target_container='cam', "
                          f"composable_node_descriptions=[{COMPONENT}])"], None)])
def test_the_names_of_containers(tmp_path, actions, found):
    """The name of a component is compared with nothing."""
    text = ("from launch import LaunchDescription\nfrom launch.substitutions import LaunchConfiguration\n"
            "from launch_ros.actions import ComposableNodeContainer, LoadComposableNodes\n"
            "from launch_ros.descriptions import ComposableNode\nfrom my_robot.launch import OtherContainer\n"
            "from my_robot.launch import choose, more\n\n\ndef generate_launch_description():\n"
            f"    return LaunchDescription([{', '.join(actions)}])\n")
    assert severity(tmp_path, text) == found


# ------------------------------------------------ a node that is started again

@pytest.mark.parametrize("kinds", [("Node",), ("ComposableNodeContainer",)], ids="".join)
@pytest.mark.parametrize("body, found, in_place", [
    ("node1, {exit}(target_action=node1, on_exit=[node2]))", "warning", "warning"),
    ("{exit}(target_action=node1, on_exit=[node2])), node1", "warning", "warning"),
    ("node1, {exit}(on_exit=[node2]))", "warning", "warning"),
    ("PushRosNamespace('robot'), node1, {exit}(target_action=node1, on_exit=[node2]))", "warning", None),
    ("node1, {exit}(target_action=node3, on_exit=[node2])), node3", "error", "warning"),
    ("node1, RegisterEventHandler(OnProcessStart(target_action=node1, on_start=[node2]))", "error", "warning"),
    ("node3, {exit}(target_action=node3, on_exit=[node1, node2]))", "error", "warning")])
def test_a_node_behind_the_end_of_another(tmp_path, kinds, body, found, in_place):
    """It may take the place of the node that has ended, which is how a node is started again.

    *in_place* is the finding when the second node is written in the handler.
    """
    text = written("{cam}, {cam}, {other}", True, kinds)
    body = body.replace("{exit}", "RegisterEventHandler(OnProcessExit")
    for name, module in (("RegisterEventHandler", "launch.actions"), ("OnProcessExit", "launch.event_handlers"),
                         ("OnProcessStart", "launch.event_handlers"), ("PushRosNamespace", "launch_ros.actions")):
        text = f"from {module} import {name}\n{text}" if name in body else text
    text = text.replace("[node1, node2, node3]", f"[{body}]")
    assert severity(tmp_path, text) == found
    line, second = re.search(r" +node2 = (.*)\n", text).group(0, 1)
    assert severity(tmp_path, text.replace(line, "").replace("node2", second)) == in_place


# ------------------------------------------------ descriptions and helpers of the file

CAM = "Node(package='demo', executable='driver', output='screen', name='cam')"
TWO = f"    a = LaunchDescription()\n    b = LaunchDescription()\n    a.add_action({CAM})\n    b.add_action({CAM})\n"
SPREAD = "def below(ns, *actions):\n    return GroupAction([PushRosNamespace(ns), *actions])\n\n\n"
JOINED = "def below(ns, actions):\n    return GroupAction([PushRosNamespace(ns)] + actions)\n\n\n"


IN_HELPER = ("def robot({}):\n    cam = " + CAM + "\n    return GroupAction([PushRosNamespace({}), cam{}]{})\n\n\n"
             "def generate_launch_description():\n")
MAYBE = "PushRosNamespace(condition=IfCondition(LaunchConfiguration('use_ns')), namespace='robot')"
TWICE = f"[{MAYBE}, {CAM}, {CAM}]"


@pytest.mark.parametrize("text, found", [
    (IN_HELPER.format("ns", "ns", f", {CAM}", ", condition=IfCondition(LaunchConfiguration('sim'))")
     + "    return LaunchDescription([robot('one')])\n", "error"),
    (IN_HELPER.format("ns", "ns", f", {CAM}", "") + "    group = robot('one')\n    return LaunchDescription([group])\n",
     "error"),
    (IN_HELPER.format("text", "'robot'", "", "")
     + f"    return LaunchDescription([robot('one'), {CAM[:-1]}, namespace='robot')])\n", "error"),
    (IN_HELPER.format("text", "'robot'", "", "")
     + f"    other = {CAM[:-1]}, namespace='robot')\n    return LaunchDescription([robot('one'), other])\n", "error"),
    (IN_HELPER.format("text", "'robot'", "", "")
     + f"    return LaunchDescription([robot('one'), {CAM[:-1]}, namespace='arm')])\n", None),
    (IN_HELPER.format("ns", "ns", "", "") + "    return LaunchDescription([robot('a'), robot('b')])\n", None),
    (f"def generate_launch_description():\n    group = GroupAction({TWICE})\n    ld = LaunchDescription()\n"
     "    ld.add_action(group)\n    return ld\n", "error"),
    (f"def generate_launch_description():\n    actions = {TWICE}\n"
     "    return LaunchDescription([GroupAction(actions=actions)])\n", "error"),
    (f"def generate_launch_description():\n    nodes = []\n    nodes.append(GroupAction({TWICE}))\n"
     "    return LaunchDescription(nodes)\n", "error"),
    (f"def generate_launch_description():\n    group = GroupAction([{MAYBE}, {CAM}])\n"
     f"    return LaunchDescription([group, {CAM[:-1]}, namespace='arm')])\n", None),
])
def test_real_duplicates_below_a_helper_or_a_group_in_a_variable(tmp_path, text, found):
    assert severity(tmp_path, "from launch import LaunchDescription\nfrom launch.actions import GroupAction\n"
                    "from launch.conditions import IfCondition\nfrom launch.substitutions import LaunchConfiguration\n"
                    "from launch_ros.actions import Node, PushRosNamespace\n\n\n" + text) == found


BUILDERS = {
    "extend": "    items = [PushRosNamespace(ns)]\n    items.extend(actions)\n    return GroupAction(items)\n",
    "append": "    items = [PushRosNamespace(ns)]\n    for one in actions:\n        items.append(one)\n"
              "    return GroupAction(items)\n",
    "grow": "    items = [PushRosNamespace(ns)]\n    items += actions\n    return GroupAction(items)\n",
    "join": "    items = [PushRosNamespace(ns)] + actions\n    return GroupAction(items)\n",
    "insert": "    actions.insert(0, PushRosNamespace(ns))\n    return GroupAction(actions)\n",
    "spread": "    return GroupAction([PushRosNamespace(ns), *actions])\n"}
BUILT = ("from launch import LaunchDescription\nfrom launch.actions import GroupAction\n"
         "from launch.conditions import IfCondition\nfrom launch.substitutions import LaunchConfiguration\n"
         "from launch_ros.actions import Node, PushRosNamespace\n\n\n")
PLACED = {
    "list": "    return LaunchDescription([{0}, {1}])\n",
    "variable": "    robots = [{0}, {1}]\n    return LaunchDescription(robots)\n",
    "append": "    robots = []\n    robots.append({0})\n    robots.append({1})\n    return LaunchDescription(robots)\n",
    "group": "    return LaunchDescription([GroupAction([{0}, {1}])])\n",
    "add_action": "    ld = LaunchDescription()\n    ld.add_action({0})\n    ld.add_action({1})\n    return ld\n"}


@pytest.mark.parametrize("second", ["robot1", "robot2"])
@pytest.mark.parametrize("placed", PLACED)
@pytest.mark.parametrize("builder", BUILDERS)
def test_nodes_given_to_a_helper_that_pushes_are_neither_lost_nor_an_error(tmp_path, builder, placed, second):
    """Whether they are below the same namespace is not followed through the helper."""
    calls = [f"in_ns('{ns}', [{CAM}])" for ns in ("robot1", second)]
    assert severity(tmp_path, BUILT + "def in_ns(ns, actions):\n" + BUILDERS[builder] + "\n\n"
                    "def generate_launch_description():\n" + PLACED[placed].format(*calls)) == "warning"


def _parts(many):
    return "".join(f"def part{n}():\n    actions = [PushRosNamespace('part{n}')]\n    actions.append("
                   + CAM.replace("cam", f"part{n}") + ")\n    return GroupAction(actions)\n\n\n" for n in range(many))


@pytest.mark.parametrize("many", [1, 2, 4, 5, 6, 9])
@pytest.mark.parametrize("body", [
    "    return LaunchDescription([{cam}, {parts}, {cam}])\n",
    "    return LaunchDescription([{parts}, {cam}, {cam}])\n",
    f"    sim = {CAM[:-1]}, condition=IfCondition(LaunchConfiguration('sim')))\n"
    "    return LaunchDescription([sim, {parts}, {cam}])\n"], ids=["around", "behind", "variable"])
def test_other_helpers_that_push_do_not_hide_a_duplicate(tmp_path, many, body):
    """A helper that builds its group in a list may push for what follows, as far as the check sees."""
    body = body.format(cam=CAM, parts=", ".join(f"part{n}()" for n in range(many)))
    text = BUILT + _parts(many) + "def generate_launch_description():\n" + body
    assert severity(tmp_path, text) in ("warning", "error")


@pytest.mark.parametrize("many", [1, 5, 9])
def test_other_helpers_that_push_make_no_duplicate(tmp_path, many):
    parts = ", ".join(f"part{n}()" for n in range(many))
    assert severity(tmp_path, BUILT + _parts(many) + "def generate_launch_description():\n    return "
                    f"LaunchDescription([{CAM}, {parts}, {CAM.replace('cam', 'rear')}])\n") is None


@pytest.mark.parametrize("ns, of_root, of_other, found", [
    ("'robot'", "/", "", None), ("'robot'", "/arm", "arm", None), ("LaunchConfiguration('ns')", "/", "", None),
    ("LaunchConfiguration('ns')", "/arm", "arm", None), ("'robot'", "/robot", "", "error"),
    ("'robot'", "/robot/arm", "arm", "error"), ("'robot'", "/", "/", "error"), ("'robot'", "arm", "arm", "error")])
@pytest.mark.parametrize("form", [
    "    ld = LaunchDescription()\n    ld.add_action(push)\n    ld.add_action(ROOT)\n    ld.add_action(OTHER)\n"
    "    return ld\n",
    "    return LaunchDescription([push, ROOT, OTHER])\n",
    "    return LaunchDescription([GroupAction([push, ROOT, OTHER])])\n",
    "    actions = [push]\n    actions.append(ROOT)\n    actions.append(OTHER)\n"
    "    return LaunchDescription(actions)\n",
], ids=["add_action", "list", "group", "append"])
def test_an_absolute_namespace_stands_apart_from_a_push_in_a_variable(tmp_path, form, ns, of_root, of_other, found):
    """`/arm` replaces the namespace that is pushed, and `arm` stands below it."""
    body = f"    push = PushRosNamespace({ns})\n" + form
    for word, namespace in (("ROOT", of_root), ("OTHER", of_other)):
        body = body.replace(word, CAM if not namespace else f"{CAM[:-1]}, namespace='{namespace}')")
    assert severity(tmp_path, "from launch import LaunchDescription\nfrom launch.actions import GroupAction\n"
                    "from launch.substitutions import LaunchConfiguration\n"
                    "from launch_ros.actions import Node, PushRosNamespace\n\n\n"
                    "def generate_launch_description():\n" + body) == found


@pytest.mark.parametrize("helper, body, found", [
    ("", TWO + "    if choose():\n        return a\n    return b\n", "warning"),
    ("", TWO + "    if choose():\n        return a\n    else:\n        return b\n", "warning"),
    ("", TWO + "    return a if choose() else b\n", "warning"),
    ("", TWO + "    a.add_action(b)\n    return a\n", "error"),
    ("", TWO + f"    b.add_action({CAM})\n    return b\n", "error"),
    ("", f"    a = LaunchDescription()\n    if choose():\n        a.add_action(PushRosNamespace('robot'))\n"
         f"    a.add_action({CAM})\n    a.add_action({CAM})\n    return a\n", "error"),
    ("", f"    a = LaunchDescription()\n    a.add_action({CAM})\n    if choose():\n"
         f"        a.add_action(PushRosNamespace('robot'))\n    a.add_action({CAM})\n    return a\n", "warning"),
    ("", f"    a = LaunchDescription()\n    if choose():\n        a.add_action(PushRosNamespace('robot'))\n"
         f"    a.add_action({CAM})\n    a.add_action({CAM[:-1]}, namespace='/'))\n    return a\n", "warning"),
    (SPREAD, f"    return LaunchDescription([below('a', {CAM}), below('b', {CAM})])\n", "warning"),
    (SPREAD, f"    a = LaunchDescription()\n    a.add_action(below('a', {CAM}))\n    a.add_action(below('b', {CAM}))\n"
             "    return a\n", "warning"),
    (SPREAD, f"    one = {CAM}\n    two = {CAM}\n    return LaunchDescription([below('a', one), below('b', two)])\n",
     "warning"),
    (JOINED, f"    return LaunchDescription([below('a', [{CAM}]), below('b', [{CAM}])])\n", "warning"),
    ("def below(a):\n    a.add_action(PushRosNamespace('robot'))\n\n\n",
     f"    a = LaunchDescription()\n    a.add_action({CAM})\n    below(a)\n    a.add_action({CAM})\n    return a\n",
     "warning"),
    ("", f"    a = LaunchDescription()\n    below = lambda: a.add_action(PushRosNamespace('robot'))\n"
         f"    a.add_action({CAM})\n    below()\n    a.add_action({CAM})\n    return a\n", "warning"),
    ("", f"    a = LaunchDescription()\n\n    def below(ns):\n        a.add_action(PushRosNamespace(ns))\n"
         f"    a.add_action({CAM})\n    below('robot')\n    a.add_action({CAM})\n    return a\n", "warning"),
    ("def below(a):\n    a.add_action(PushRosNamespace('robot'))\n\n\n",
     f"    a = LaunchDescription()\n    below(a)\n    a.add_action({CAM})\n    a.add_action({CAM})\n    return a\n",
     "warning"),  # a real one, but the check is not sure where such a call puts them
    ("def below(a):\n    a.add_action(GroupAction([]))\n\n\n",
     f"    a = LaunchDescription()\n    a.add_action({CAM})\n    below(a)\n    a.add_action({CAM})\n    return a\n",
     "error"),
    ("def below(a, ns):\n    a.add_action(GroupAction([PushRosNamespace(ns)], scoped=False))\n\n\n",
     f"    a = LaunchDescription()\n    a.add_action({CAM})\n    below(a, 'robot')\n    a.add_action({CAM})\n"
     "    return a\n", "warning"),
    ("def below(a, ns):\n    both = GroupAction([PushRosNamespace(ns)], scoped=False)\n    a.add_action(both)\n\n\n",
     f"    a = LaunchDescription()\n    a.add_action({CAM})\n    below(a, 'robot')\n    a.add_action({CAM})\n"
     "    return a\n", "warning"),
    ("def below(a, ns):\n    a.add_action(GroupAction([PushRosNamespace(ns)]))\n\n\n",
     f"    a = LaunchDescription()\n    a.add_action({CAM})\n    below(a, 'robot')\n    a.add_action({CAM})\n"
     "    return a\n", "error"),
    ("def group(*actions):\n    return GroupAction([*actions])\n\n\n",
     f"    return LaunchDescription([group({CAM}), group({CAM})])\n", "error"),
    (f"def robot(ns):\n    return GroupAction([PushRosNamespace(ns), {CAM}])\n\n\n",
     f"    return LaunchDescription([robot('a'), {CAM}, {CAM}])\n", "error")])
def test_two_descriptions_and_a_helper_that_pushes(tmp_path, helper, body, found):
    """Only one of two descriptions is returned; a node given to a helper gets the namespace that this pushes."""
    text = ("from launch import LaunchDescription\nfrom launch.actions import GroupAction\n"
            "from launch_ros.actions import Node, PushRosNamespace\nfrom my_robot.launch import choose\n\n\n"
            f"{helper}def generate_launch_description():\n{body}")
    assert severity(tmp_path, text) == found
