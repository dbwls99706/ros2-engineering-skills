"""The workspace checks take their evidence from what code does, not from words in comments and unused strings.

Each group has the inputs that hid or caused a finding by mistake, and controls: the code that is
good evidence stays silent, the defect stays reported.
"""

import ast
import contextlib
import itertools
import random
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import source_encoding  # noqa: E402
import workspace_checks as checks  # noqa: E402
from tests.test_workspace_checks import (  # noqa: E402
    BEST_EFFORT, CLIENT, LAUNCH, LIFECYCLE_NODE, NODE, QOS_PAIR, RELIABLE, SERVER, blocking, endpoint_package, found,
    launch, make_package, node_source, with_parameters)
from tests.timing import cpu_clock  # noqa: E402


@pytest.fixture(autouse=True)
def no_installed_sources(monkeypatch):
    monkeypatch.delenv("AMENT_PREFIX_PATH", raising=False)
    monkeypatch.delenv("PYTHONPATH", raising=False)


# ------------------------------------------------------------- blocking calls

CALL = "self.client.call(Trigger.Request())"


class TestBlockingCallEvidence:
    def lines(self, tmp_path, source):
        make_package(tmp_path, depends=("rclpy", "std_srvs"), files={"demo/driver.py": source})
        return [issue["line"] for issue in found(tmp_path, "blocking-call")]

    @pytest.mark.parametrize("source", [
        blocking(tick=CALL + "  # TODO use MultiThreadedExecutor"),
        blocking(tick=CALL, header="# no callback_group"),
        blocking(tick=CALL, header='NOTE = "CallbackGroup"'),
        blocking(tick=CALL, header='NOTE: str = "CallbackGroup"'),
        blocking(tick=CALL, header='A, B = "CallbackGroup", "callback_group"'),
        '"""Runs without a MultiThreadedExecutor."""\n' + blocking(tick=CALL),
        blocking(tick='"""callback_group"""\n        ' + CALL),
        blocking(tick="self.get_logger().info('no MultiThreadedExecutor here')\n        " + CALL),
        blocking(tick=CALL).replace("self.client =", "self.client: object ="),
        blocking(tick=CALL).replace("def tick", "async def tick"),
        blocking(tick="rclpy.spin_until_future_complete(self, future)").replace("def tick", "async def tick"),
    ], ids=["comment", "comment-of-its-own", "unused-string", "unused-annotated", "unused-tuple", "module-docstring",
            "docstring", "log-text", "annotated-client", "async-callback", "async-spin"])
    def test_it_is_reported_once(self, tmp_path, source):
        assert len(self.lines(tmp_path, source)) == 1

    @pytest.mark.parametrize("source", [
        blocking(tick="self.client.call_async(Trigger.Request())"),
        blocking(tick="await self.client.call_async(Trigger.Request())").replace("def tick", "async def tick"),
        blocking(tick=CALL, header="from rclpy.executors import MultiThreadedExecutor"),
        blocking(tick=CALL).replace("self.client =", "self.group = SomeCallbackGroup()\n        self.client ="),
        blocking(tick=CALL).replace("'arm')", "'arm', callback_group=group)"),
        blocking(tick=CALL).replace("'arm')", "'arm', **{'callback_group': group})"),
        blocking(tick=CALL, header="args = {}\nargs['callback_group'] = group").replace("'arm')", "'arm', **args)"),
        blocking(tick=CALL, header="GROUPS = 'rclpy.callback_groups'\ngroups = import_module(GROUPS)"),
        blocking(tick=CALL, header="NAME = 'MultiThreadedExecutor'\nprint(globals())"),
        blocking(tick="self.bus.call(1)"),
        blocking(tick=CALL).replace("self.client = self.create_client(Trigger, 'arm')", "self.client: object"),
    ], ids=["call-async", "awaited-call-async", "import", "attribute", "keyword", "dict-key", "subscript",
            "module-name", "namespace", "other-object", "bare-annotation"])
    def test_a_group_or_an_executor_in_code_or_no_blocking_call_is_silent(self, tmp_path, source):
        assert self.lines(tmp_path, source) == []

    @pytest.mark.parametrize("header,base", [
        ("from rclpy.experimental import AsyncNode", "AsyncNode"),
        ("from rclpy.experimental.async_node import AsyncNode as Node", "Node"),
        ("import rclpy.experimental as future", "future.AsyncNode"),
        ("from other_robot.base import RobotBase", "RobotBase"),
        ("from other_robot.base import RobotBase", "Node, RobotBase"),
    ])
    @pytest.mark.parametrize("call", ["await " + CALL, "self.ask(" + CALL + ")"])
    def test_a_client_whose_call_may_be_a_coroutine_function_is_not_judged(self, tmp_path, header, base, call):
        source = blocking(tick=call, header=header).replace("def tick", "async def tick").replace(
            "class Driver(Node):", f"class Driver({base}):")
        assert self.lines(tmp_path, source) == []

    def test_a_plain_callback_of_an_async_node_makes_a_coroutine(self, tmp_path):
        source = blocking(tick=f"self.group.create_task({CALL})", header="from rclpy.experimental import AsyncNode")
        assert len(self.lines(tmp_path, source)) == 1
        assert self.lines(tmp_path / "b", source.replace("class Driver(Node):", "class Driver(AsyncNode):")) == []

    def test_an_awaited_spin_in_an_ordinary_node_is_silent_and_a_plain_call_beside_it_is_not(self, tmp_path):
        source = blocking(tick=f"await {CALL}\n        {CALL}").replace("def tick", "async def tick")
        assert self.lines(tmp_path, source) == [16]

    @pytest.mark.parametrize("tick,reported", [
        ("def go():\n            {}\n        threading.Thread(target=go).start()", False),
        ("threading.Thread(target=lambda: {}).start()", False),
        ("def go():\n            {}\n        go()", True),
        ("def go():\n            def deeper():\n                {}\n            deeper()\n        go()", True),
        ("def go(future):\n            {}\n        self.client.call_async(1).add_done_callback(go)", True),
        ("self.client.call_async(1).add_done_callback(lambda future: {})", True),
    ], ids=["thread", "thread-lambda", "called", "called-deeper", "done-callback", "done-lambda"])
    def test_a_function_inside_a_callback_counts_when_the_executor_runs_it(self, tmp_path, tick, reported):
        assert len(self.lines(tmp_path, blocking(tick=tick.format(CALL)))) == reported


# ----------------------------------------------- nodes that take any parameter

class TestUndeclaredParameterEvidence:
    INIT = "super().__init__('driver')"

    def names(self, tmp_path, source, files=None):
        make_package(tmp_path, files={"launch/demo.launch.py": with_parameters(), "demo/driver.py": source,
                                      "config/params.yaml": "driver:\n  ros__parameters:\n    ratee: 1.0\n",
                                      **(files or {})})
        return found(tmp_path, "parameter-name")

    @pytest.mark.parametrize("source", [
        NODE,
        NODE + "# TODO allow_undeclared_parameters\n",
        '"""No automatically_declare_parameters_from_overrides here."""\n' + NODE,
        "NOTE = 'allow_undeclared_parameters'\n" + NODE,
        NODE.replace(INIT, "super().__init__('driver', allow_undeclared_parameters=False)"),
        NODE.replace(INIT, "super().__init__('driver', automatically_declare_parameters_from_overrides=False,\n"
                           "                         allow_undeclared_parameters=False)"),
    ], ids=["plain", "comment", "docstring", "unused-string", "false", "both-false"])
    def test_a_misspelled_parameter_is_reported(self, tmp_path, source):
        issue, = self.names(tmp_path, source)
        assert "sets 'ratee'" in issue["message"]

    @pytest.mark.parametrize("module", [
        "# allow_undeclared_parameters\n",
        "def make(name):\n    return Node(name, allow_undeclared_parameters=False)\n"])
    def test_a_comment_or_false_in_an_imported_module_changes_nothing(self, tmp_path, module):
        assert len(self.names(tmp_path, "import demo.tools\n" + NODE, {"demo/tools.py": module})) == 1

    @pytest.mark.parametrize("arguments,header", [
        ("allow_undeclared_parameters=True", ""),
        ("allow_undeclared_parameters=flag", ""),
        ("allow_undeclared_parameters=False, automatically_declare_parameters_from_overrides=True", ""),
        ("**{'allow_undeclared_parameters': True}", ""),
        ("**dict(allow_undeclared_parameters=True)", ""),
        ("**options", "options = {}\noptions['allow_undeclared_parameters'] = True"),
        ("**options", "KEY = 'allow_undeclared_parameters'\noptions = {KEY: True}"),
    ])
    def test_a_node_that_may_take_any_parameter_is_silent(self, tmp_path, arguments, header):
        source = f"{header}\n" + NODE.replace(self.INIT, f"super().__init__('driver', {arguments})")
        assert self.names(tmp_path, source) == []

    def test_an_attribute_that_is_set_later_is_silent(self, tmp_path):
        source = NODE.replace(self.INIT, self.INIT + "\n        self._allow_undeclared_parameters = True")
        assert self.names(tmp_path, source) == []

    def test_arguments_that_another_module_holds_are_read(self, tmp_path):
        source = "from demo.options import OPTIONS\n" + NODE.replace(
            self.INIT, "super().__init__('driver', **OPTIONS)")
        assert self.names(tmp_path, source, {
            "demo/options.py": "OPTIONS = {'allow_undeclared_parameters': True}\n"}) == []


# ---------------------------------------------------------------- scan ranges

SCAN = """\
{header}
import rclpy
from rclpy.node import Node
from sensor_msgs.msg import LaserScan


class Guard(Node):
    def __init__(self):
        super().__init__('guard')
        self.sub = self.create_subscription(LaserScan, 'scan', self.on_scan, 10)
        {init}

    def on_scan(self, scan):
        {body}
"""
NEAR = "near = min(scan.ranges)"
FULL, SOFT = "never excludes invalid readings", "never reads range_min or range_max"


class TestScanRangeEvidence:
    def messages(self, tmp_path, body=NEAR, header="", init="pass"):
        make_package(tmp_path, depends=("rclpy", "sensor_msgs"), scripts={}, files={
            "demo/guard.py": SCAN.format(body=body.replace("\n", "\n        "), header=header, init=init)})
        return [issue["message"] for issue in found(tmp_path, "scan-ranges")]

    @pytest.mark.parametrize("body,header", [
        (NEAR, ""),
        (NEAR + "  # TODO check scan.range_min and scan.range_max", ""),
        (NEAR, "# range_min"),
        (NEAR, 'NOTE = "scan.range_min"'),
        ('"""Ignores range_min."""\n' + NEAR, ""),
        ("self.get_logger().info('range_min is not checked')\n" + NEAR, ""),
        (NEAR + "  # TODO math.isfinite(x)", ""),
        (NEAR, 'NOTE = "nan"'),
        (NEAR, "from math import isfinite"),
        ("out = LaserScan()\nout.range_min = 0.1\n" + NEAR, ""),
        ("self.pub.publish(LaserScan(range_min=0.1, range_max=9.0))\n" + NEAR, ""),
        ("range_minutes = 3\n" + NEAR + "\nprint(range_minutes)", ""),
        ("same = [r for r in scan.ranges if r == scan.ranges]", ""),
        ("same = [r for r in scan.ranges if r is r]", ""),
    ], ids=["plain", "comment", "header-comment", "unused-string", "docstring", "log-text", "isfinite-in-a-comment",
            "unused-nan", "unused-import", "written", "constructed", "range-minutes", "another-comparison", "identity"])
    def test_what_filters_nothing_leaves_the_whole_warning(self, tmp_path, body, header):
        message, = self.messages(tmp_path, body, header)
        assert FULL in message

    @pytest.mark.parametrize("body,header", [
        ("good = [r for r in scan.ranges if r == r]", ""),
        ("good = [i for i in range(9) if not scan.ranges[i] != scan.ranges[i]]", ""),
        ("good = [r for r in scan.ranges if math.isfinite(r)]", "import math"),
        ("good = [r for r in scan.ranges if usable(r)]", "from math import isfinite as usable"),
        ("good = [r for r in scan.ranges if r != FAR]", "from math import inf as FAR"),
        ("good = [r for r in scan.ranges if r < float('inf')]", ""),
        ("good = [r for r in scan.ranges if r < float(FAR)]", "FAR = 'Infinity'"),
        ("good = [r for r in scan.ranges if not np.isnan(r)]", "import numpy as np"),
        ("good = min(np.nan_to_num(scan.ranges, nan=9.0))\nfirst = scan.ranges[0]", "import numpy as np"),
    ])
    def test_a_test_for_nan_or_inf_gives_the_warning_about_the_limits(self, tmp_path, body, header):
        message, = self.messages(tmp_path, body, header)
        assert SOFT in message

    @pytest.mark.parametrize("body,header,init", [
        ("good = [r for r in scan.ranges if scan.range_min <= r <= scan.range_max]", "", "pass"),
        ("low = getattr(scan, 'range_min')\ngood = [r for r in scan.ranges if low < r]", "", "pass"),
        ("good = [r for r in scan.ranges if self.low < r < self.high]", "",
         "self.low, self.high = (self.declare_parameter(n, 1.0).value for n in ('range_min', 'range_max'))"),
        ("good = [r for r in scan.ranges if self.low < r]", "",
         "self.low = self.declare_parameter('lidar.range_min', 0.1).value"),
        ("low, high = [getattr(scan, n) for n in ('range_min', 'range_max')]\n"
         "good = [r for r in scan.ranges if low < r < high]", "", "pass"),
        ("low, high = LIMITS(scan)\ngood = [r for r in scan.ranges if low < r < high]",
         "from operator import attrgetter\nLIMITS = attrgetter('range_min', 'range_max')", "pass"),
        ("good = clip_range_min_max(scan)\n" + NEAR, "from tools import clip_range_min_max", "pass"),
        ("good = clip(scan)\n" + NEAR, "from tools import clip_range_min_max as clip", "pass"),
        ("good = min(clip(scan.ranges, range_min=0.1, range_max=8.0))", "from tools import clip", "pass"),
        ("good = [r for r in scan.ranges if r > self.scan_range_min]", "", "self.scan_range_min = 0.1"),
        ("good = [r for r in scan.ranges if r > self.range_minimum]", "", "self.range_minimum = 0.1"),
        (NEAR + "\n\ndef other(self, scan):\n    return [r for r in scan.ranges if r > scan.range_min]", "", "pass"),
    ], ids=["limits", "getattr", "parameters", "nested-parameter", "getattr-loop", "attrgetter", "helper",
            "helper-alias", "helper-keywords", "attribute", "minimum", "one-filter-in-the-file"])
    def test_a_file_that_reads_the_limits_is_silent(self, tmp_path, body, header, init):
        assert self.messages(tmp_path, body, header, init) == []


# ------------------------------------------------------------------ lifecycle

DRIVER = "Node(package='demo', executable='driver')"
CHANGE = "from launch.actions import EmitEvent\nfrom launch_ros.events.lifecycle import ChangeState"
EXECUTE = "from launch.actions import ExecuteProcess\nfrom launch.substitutions import FindExecutable\n"


class TestLifecycleEvidence:
    def reported(self, tmp_path, *nodes, extra="", text=None, source=LIFECYCLE_NODE, files=None):
        """Whether the node is reported. The launch file imports no name that it does not use."""
        written = text or launch(DRIVER, *nodes, extra=extra).replace("import Node, LifecycleNode", "import Node")
        make_package(tmp_path, files={"demo/driver.py": source, "launch/demo.launch.py": written, **(files or {})})
        return len(found(tmp_path, "lifecycle"))

    @pytest.mark.parametrize("extra", [
        "", "# TODO add lifecycle_manager", "# TODO EmitEvent", "# no autostart here", 'NOTE = "LifecycleNode"',
        "'The lifecycle_manager is started elsewhere.'",
        "f'{1} lifecycle_manager is started elsewhere.'",
        "NOTES = ['change_state', {'a': 'ChangeState'}]",
        "from lifecycle_msgs.msg import Transition", "from launch_ros.actions import LifecycleNode",
        "from launch.actions import EmitEvent"])
    def test_a_word_that_does_nothing_does_not_manage_the_node(self, tmp_path, extra):
        assert self.reported(tmp_path, extra=extra) == 1

    @pytest.mark.parametrize("node,extra", [
        ("LogInfo(msg='TODO: add lifecycle_manager')", "from launch.actions import LogInfo"),
        ("Say(msg=['autostart is ', LaunchConfiguration('x')])",
         "from launch.actions import LogInfo as Say\nfrom launch.substitutions import LaunchConfiguration"),
        ("DeclareLaunchArgument('x', description='not for the lifecycle_manager')",
         "from launch.actions import DeclareLaunchArgument"),
    ])
    def test_a_text_that_is_only_shown_does_not_manage_the_node(self, tmp_path, node, extra):
        assert self.reported(tmp_path, node, extra=extra) == 1

    @pytest.mark.parametrize("nodes,extra", [
        (["LifecycleNode(package='x', executable='y', name='z', namespace='')"],
         "from launch_ros.actions import LifecycleNode"),
        (["Node(package='nav2_lifecycle_manager', executable='lifecycle_manager')"], ""),
        (["Node(package='nav2_x', executable='y', parameters=[{'autostart': True}])"], ""),
        (["start('driver', autostart=True)"], "from tools import start"),
        (["Node(package='nav2_x', executable=EXE)"], "EXE = 'lifecycle_manager'"),
        (["Node(package='nav2_x', executable=EXE)"], "EXE: str = 'lifecycle_manager'"),
        (["Node(package=PKG, executable=EXE)"], "PKG, EXE = 'nav2', 'lifecycle_manager'"),
        (["Node(package='nav2_x', executable=EXE)"],
         "import os\nif os.name:\n    EXE = 'lifecycle_manager'\nelse:\n    EXE = 'lifecycle_manager_v2'"),
        (["*[Node(package='nav2_x', executable=e) for e in ('lifecycle_manager',)]"], ""),
        (["Node(package='nav2_x', executable=manager())"], "def manager():\n    return 'lifecycle_manager'"),
        (["manager()"], "def manager(exe='lifecycle_manager'):\n    return Node(package='nav2_x', executable=exe)"),
        (["Node(**CONFIG)"], "CONFIG = {'package': 'nav2_x'}\nCONFIG['executable'] = 'lifecycle_manager'"),
        (["step(Transition.TRANSITION_ACTIVATE)"],
         "from lifecycle_msgs.msg import Transition\nfrom tools import step"),
        (["step(T.TRANSITION_ACTIVATE)"], "from lifecycle_msgs.msg import Transition as T\nfrom tools import step"),
        (["EmitEvent(event=ChangeState(transition_id=1))"], CHANGE),
        (["EmitEvent(event=CS(transition_id=1))"], CHANGE + " as CS"),
        (["EmitEvent(event=event)"], "from launch.actions import EmitEvent\nfrom tools import make\nevent = make()"),
        (["ExecuteProcess(cmd=['ros2', 'service', 'call', '/driver/change_state', 'x'])"], EXECUTE),
        (["IncludeLaunchDescription(PythonLaunchDescriptionSource('lifecycle_manager.launch.py'))"],
         "from launch.actions import IncludeLaunchDescription\n"
         "from launch.launch_description_sources import PythonLaunchDescriptionSource"),
    ])
    def test_what_may_manage_the_node_is_silent(self, tmp_path, nodes, extra):
        assert self.reported(tmp_path, *nodes, extra=extra) == 0

    @pytest.mark.parametrize("command", [
        "['ros2', 'lifecycle', 'set', '/driver', 'configure']",
        "('ros2', 'lifecycle', 'set', '/driver', 'configure')",
        "'ros2 lifecycle set /driver configure'",
        "'ros2  lifecycle   set /driver configure'",
        "[[FindExecutable(name='ros2'), ' lifecycle set ', '/driver ', 'configure']]",
        "[ROS2, 'lifecycle', 'set', '/driver', 'configure']",
        "['ros2', 'lifecycle', VERB, '/driver', 'configure']",
        "COMMAND",
        "f'ros2 lifecycle set {NAME} configure'",
    ])
    def test_the_command_that_sets_the_state_manages_the_node(self, tmp_path, command):
        extra = EXECUTE + ("from tools import NAME, ROS2, VERB\n"
                           "COMMAND = ['ros2', 'lifecycle', 'set', '/driver', 'configure']")
        extra = extra if command == "COMMAND" else extra.rpartition("\n")[0]
        assert self.reported(tmp_path, f"ExecuteProcess(cmd={command}, shell=True)", extra=extra) == 0

    @pytest.mark.parametrize("verb", ["get", "list", "nodes"])
    def test_a_command_that_only_asks_for_the_state_does_not(self, tmp_path, verb):
        assert self.reported(
            tmp_path, f"ExecuteProcess(cmd=['ros2', 'lifecycle', '{verb}', '/driver'])", extra=EXECUTE) == 1

    @pytest.mark.parametrize("event,extra,reported", [
        ("Shutdown()", "from launch.events import Shutdown", 1),
        ("Shutdown(reason='done')", "from launch.events.shutdown import Shutdown", 1),
        ("Stop()", "from launch.events import Shutdown as Stop", 1),
        ("launch.events.Shutdown()", "import launch.events", 1),
        ("stop", "from launch.events import Shutdown\nstop = Shutdown()", 1),
        ("Shutdown()", "from tools import Shutdown", 0),
        ("stop", "from tools import stop", 0),
        ("Shutdown() if late else change", "from launch.events import Shutdown\nfrom tools import change, late", 0),
    ])
    def test_the_event_that_stops_the_launch_does_not_manage_the_node(self, tmp_path, event, extra, reported):
        handler = f"RegisterEventHandler(OnProcessExit(on_exit=[EmitEvent(event={event})]))"
        assert self.reported(tmp_path, handler, extra=(
            "from launch.actions import EmitEvent, RegisterEventHandler\n"
            f"from launch.event_handlers import OnProcessExit\n{extra}")) == reported

    @pytest.mark.parametrize("addition", [
        "# TODO call trigger_configure()\n", 'NOTE = "trigger_activate"\n',
        "def trigger_configure(self):\n    pass\n", "print('trigger_activate is not called')\n"])
    def test_a_node_that_only_names_the_transition_is_reported(self, tmp_path, addition):
        assert self.reported(tmp_path, source=f"{LIFECYCLE_NODE}\n\n{addition}") == 1

    @pytest.mark.parametrize("body", [
        "node.trigger_configure()",
        "for step in ('trigger_configure', 'trigger_activate'):\n        getattr(node, step)()",
        "methodcaller('trigger_configure')(node)"])
    def test_a_node_that_configures_itself_is_silent(self, tmp_path, body):
        assert self.reported(tmp_path, source=f"{LIFECYCLE_NODE}\n\ndef start(node):\n    {body}\n") == 0

    def test_the_steps_may_be_in_another_module(self, tmp_path):
        source = LIFECYCLE_NODE.replace("import rclpy\n", "import rclpy\nfrom demo.steps import STEPS\n") + (
            "\n\ndef start(node):\n    [getattr(node, step)() for step in STEPS]\n")
        assert self.reported(tmp_path, source=source, files={
            "demo/steps.py": "STEPS = ('trigger_configure', 'trigger_activate')\n"}) == 0
        assert self.reported(tmp_path / "b", source=source, files={
            "demo/steps.py": "from demo.names import NAMES as STEPS\n",
            "demo/names.py": "NAMES = ('trigger_configure', 'trigger_activate')\n"}) == 0

    @pytest.mark.parametrize("comment", ["", "<!-- lifecycle_manager -->", "# lifecycle_manager"])
    def test_xml_and_yaml_launch_files_change_nothing(self, tmp_path, comment):
        in_xml, in_yaml = (comment if comment.startswith(mark) else "" for mark in "<#")
        files = {"launch/a.launch.xml": f"<launch>{in_xml}<node pkg='demo' exec='driver'/></launch>\n",
                 "launch/a.launch.yaml": f"launch:\n- node: {{pkg: demo, exec: driver}}\n{in_yaml}\n"}
        assert self.reported(tmp_path, text=LAUNCH, files=files) == 1


# --------------------------------------------------------------- timer periods

class TestRateInAComment:
    def said(self, period, comment):
        source = f"node.create_timer({period}, tick)  # {comment}\n"
        call = ast.parse(source).body[0].value
        message = checks._timer_period(call, call.args[0].value, checks._comments(source))
        return message and message.split("says ")[1].split(". The period")[0]

    @pytest.mark.parametrize("period,comment,said", [
        ("2.0", "1_000 ms", "1_000 ms, which is 1 s"), ("0.2", ".5 Hz", ".5 Hz, which is 2 s"),
        ("1.0", "1e1 Hz", "1e1 Hz, which is 0.1 s"), ("1.0", "1E+1Hz", "1E+1 Hz, which is 0.1 s"),
        ("0.0215", "50 Hz", "50 Hz, which is 0.02 s"),
        *[(period, comment, f"{number}, which is 0.02 s") for period, number, comments in (
            ("1.0", "50 Hz", ("50 Hz", "50Hz", "~50 Hz", "@50Hz", "(50 Hz)", "rate:50Hz", "rate=50Hz",
                              "rate - 50 Hz", "runs at 50 Hz, 5 ms budget")),
            ("1.0", "20 ms", ("every 20 ms.",)),
            ("50", "50 Hz", ("imu0: 50 Hz", "IMU 1: 50 Hz", "joint1 50 Hz", "joint2 - 50 Hz", "MPU6050 50 Hz",
                             "MPU-6050 50 Hz", "tf2 50 Hz", "issue #12 50 Hz", "phase 2, 50 Hz", "50 Hz or 20 ms",
                             "50 Hz - 20 ms", "50 Hz ~ 20 ms", "50 Hz (20 ms)", "50 Hz to 2 topics",
                             "50 Hz - 3 sensors", "50 Hz, jitter 1-2 ms", "was 50 Hz, now 60 Hz")),
        ) for comment in comments],
    ])
    def test_a_rate_that_contradicts_the_period_is_quoted_whole(self, period, comment, said):
        assert self.said(period, comment) == said

    @pytest.mark.parametrize("period,comment", [
        # the number is right
        ("2.0", ".5 Hz"), ("0.1", "1e1 Hz"), ("0.1", "1E+1Hz"), ("0.05", "5e1 ms"), ("1.0", "1_000 ms"),
        ("0.02", "50 Hz"),
        # a thousands separator or a decimal comma: which one is not known
        ("1.5", "1,500 ms"), ("1.5", "1 500 ms"), ("2.0", "0,5 Hz"), ("1.0", "1,000 ms"), ("1.5", "1,500 ms, 10 Hz"),
        # ranges, tolerances, fractions and products
        ("2.0", "0.5-1 Hz"), ("0.1", "10-20 Hz"), ("0.1", "10 - 20 Hz"), ("0.1", "10 to 20 Hz"), ("0.1", "10~20 Hz"),
        ("0.1", "10..20 Hz"), ("0.1", "10\u201320 Hz"), ("0.1", "10 +/- 1 Hz"), ("0.1", "10 \u00b1 1 Hz"),
        ("0.1", "10\u00b11 Hz"), ("0.0125", "50 Hz - 100 Hz"), ("50.0", "50 Hz +/- 5"), ("50.0", "1/50 Hz"),
        ("0.01", "2x50 Hz"), ("0.01", "2 * 50 Hz"), ("0.1", "between 10 and 20 Hz"),
        ("0.07", "between 10 Hz and 20 Hz"), ("0.07", "10-20 Hz, timeout 5 ms"),
        # no rate, or a part of a word
        ("1.0", "-5 Hz"), ("0.02", "v2.50 Hz"), ("1.0", "v1.5.2 Hz"), ("1.0", "imu200Hz"), ("1.0", "sensor2 Hz"),
        ("1.0", "0x10 Hz"), ("1.0", "0 Hz"), ("1.0", "1e999 Hz"), ("1.0", "5e-400 Hz"), ("1.0", "1 kHz"),
        ("1.0", "5kHz"), ("1.0", "5 MHz"), ("1.0", "5 msec"), ("1.0", "5 msgs"), ("1.0", "50-Hz"),
        # a later rate is the one that is meant
        ("0.02", "was 10 Hz, now 50 Hz"), ("0.1", "timeout 500 ms, runs at 10 Hz"), ("0.02", "was 10 Hz, now 45-55 Hz"),
        ("0.02", "50 Hz (was 10 Hz)"),
    ])
    def test_a_rate_that_agrees_or_cannot_be_read_is_silent(self, period, comment):
        assert self.said(period, comment) is None

    @pytest.mark.no_cover
    @pytest.mark.parametrize("text", ["1" * 200_000, "1_" * 100_000, "1 " * 100_000, "1.1" * 70_000, "1 Hz " * 20_000,
                                      "1" + " " * 200_000, "1e+1" * 50_000], ids=lambda text: text[:4].strip() or "1")
    def test_a_long_comment_is_read_in_linear_time(self, text):
        used = cpu_clock()
        self.said("1", text)
        assert used() < 2.0

    @pytest.mark.parametrize("comment", ["", "  # 50 Hz"])
    def test_a_period_no_float_can_hold_leaves_the_other_findings(self, tmp_path, comment):
        body = f"self.timer = self.create_timer(1{'0' * 400}, self.tick){comment}\nself.create_publisher(String, 'a')"
        make_package(tmp_path, files={"demo/driver.py": node_source(body)})
        for script in ("workspace_checks.py", "skill_workspace_hook.py"):
            command = [sys.executable, "-B", str(ROOT / "scripts" / script)]
            command += [str(tmp_path)] if script == "workspace_checks.py" else []
            ran = subprocess.run(command, input="{}", cwd=tmp_path, capture_output=True, text=True, timeout=60)
            assert "Traceback" not in ran.stderr and "without a QoS profile" in ran.stdout, ran.stderr
            assert ran.returncode == (1 if script == "workspace_checks.py" else 0)


# --------------------------------------------------- __str__ that returns None

def string_method(body):
    return "class Item:\n    def __str__(self):\n" + textwrap.indent(textwrap.dedent(body).strip("\n"), " " * 8) + "\n"


def returns_none(source):
    package = checks.Package(root=Path("/x"), name="x")
    return checks._string_methods(package, Path("/x/item.py"), ast.parse(source))


class TestEndOfAStringMethod:
    @pytest.mark.parametrize("body", [
        "if self.ok:\n    return 'ok'",
        "if self.ok:\n    raise ValueError",
        "if self.ok:\n    self.seen = True",
        "f'{self.ok}'",
        "text = f'{self.ok}'",
        "name = type(self).__name__\nif self.ok:\n    return name",
        "if self.ok:\n    pass\nelif self.late:\n    return 'late'",
        "if self.ok:\n    for item in self.items:\n        return item",
        "if not self.ok:\n    return 'no'\nelse:\n    pass",
        "assert self.ok",
        "if False:\n    return 'never'",
        "if (text := self.text):\n    return text",
    ])
    def test_a_way_to_the_end_is_reported_at_the_method(self, body):
        issue, = returns_none(string_method(body))
        assert (issue["line"], issue["severity"], issue["check"]) == (2, "error", "returns-none")
        assert "Item.__str__() has a path to its end without a return, so it returns None; str()" in issue["message"]

    @pytest.mark.parametrize("body,line", [
        ("return None", 3), ("if self.ok:\n    return 'a'\nreturn None", 5), ("if self.ok:\n    return\nreturn 'a'", 4),
        ("try:\n    return 'a'\nfinally:\n    return None", 6),
        ("try:\n    return self.a\nexcept AttributeError:\n    return None", 6),
        ("while self.ok:\n    return None\nreturn 'a'", 4), ("for i in self.x:\n    return 'a'\nreturn None", 5),
        ("with self.lock:\n    return None", 4), ("self.log()\nreturn None", 4),
        ("match self.kind:\n    case 1:\n        return None\nreturn 'a'", 5),
        ("while True:\n    if self.ok:\n        break\nreturn None", 6),
        ("if self.a:\n    return 'a'\nelif self.b:\n    return None\nelse:\n    return 'c'", 6),
    ])
    def test_a_return_that_can_run_is_reported_where_it_is(self, body, line):
        issue, = returns_none(string_method(body))
        assert issue["line"] == line and "Item.__str__() returns None here; str()" in issue["message"]

    @pytest.mark.parametrize("body", [
        "if False:\n    return None\nreturn 'a'", "if 0:\n    return None\nreturn 'a'",
        "if not True:\n    return None\nreturn 'a'", "if True:\n    return 'a'\nelse:\n    return None",
        "if 1 == 2:\n    return None\nreturn 'a'", "if False and self.ok:\n    return None\nreturn 'a'",
        "if self.ok or True:\n    return 'a'\nreturn None", "while False:\n    return None\nreturn 'a'",
        "return 'a'\nreturn None", "raise NotImplementedError\nreturn None", "assert False\nreturn None",
        "while True:\n    return 'a'\nreturn None", "while 1:\n    pass\nreturn None",
        "if self.ok:\n    return 'a'\nelse:\n    return 'b'\nreturn None",
        "try:\n    return None\nfinally:\n    return 'a'",
        "for item in (1,):\n    try:\n        return None\n    finally:\n        break\nreturn 'a'",
        "try:\n    return 'a'\nexcept ValueError:\n    return 'b'\nelse:\n    return None",
        "try:\n    return 'a'\nexcept ValueError:\n    raise\nreturn None",
        "match self.kind:\n    case 1:\n        return 'a'\n    case _:\n        return 'b'\nreturn None",
    ])
    def test_a_return_that_never_runs_is_silent(self, body):
        assert returns_none(string_method(body)) == []

    @pytest.mark.parametrize("body", [
        "if self.ok:\n    return 'a'\nif not self.ok:\n    return 'b'",
        "if self.kind == 1:\n    return 'a'\nelif self.kind == 2:\n    return 'b'",
        "assert self.ok\nif self.ok:\n    return 'a'",
        "assert self.kind in ('A',)\nif self.kind == 'A':\n    return 'a'",
        "if self.s is None:\n    self.s = self.build()\nif self.s is not None:\n    return self.s",
        "self.s = self.s or 'x'\nif self.s:\n    return self.s", "self.d['x'] = 1\nif self.d:\n    return 'a'",
        "done = self.build()\nif self.s:\n    return self.s", "done = build(self)\nif self.s:\n    return self.s",
        "if self.ok:\n    text = 'x'\nelse:\n    text = 'y'\nif text:\n    return text",
        "n = 1\nif n:\n    return 'a'", "if __debug__:\n    return 'a'", "if VERBOSE:\n    return 'a'",
        "for item in self.items:\n    if item:\n        return 'a'", "while self.next():\n    return 'a'",
        "try:\n    return self.missing\nexcept AttributeError:\n    pass", "with self.lock:\n    return 'a'",
        "match self.kind:\n    case 1:\n        return 'a'", "self.fail()", "print('x', end='')",
        "return 'a' if self.ok else None",
    ])
    def test_a_way_to_the_end_that_is_not_certain_is_silent(self, body):
        assert returns_none(string_method(body)) == []

    @pytest.mark.parametrize("body", ["pass", "...", "'''The text of the item.'''", "'''Text.'''\npass",
                                      "if self.ok:\n    yield 'a'", "raise NotImplementedError"])
    def test_a_stub_and_a_generator_do_not_fall_off_the_end(self, body):
        assert returns_none(string_method(body)) == []

    def test_a_long_chain_of_tests_is_read(self):
        chain = "if self.n == 0:\n    return 'a'\n" + "".join(
            f"elif self.n == {number}:\n    return 'a'\n" for number in range(1, 900))
        assert returns_none(string_method(chain)) == []
        issue, = returns_none(string_method(chain + "return None"))
        assert issue["line"] == 2 + 1800 + 1

    @pytest.mark.no_cover
    def test_many_statements_are_read_in_linear_time(self):
        block = "try:\n    x = {}\nexcept KeyError:\n    return 'a'\nif self.a:\n    self.b = 1\n"
        tree = ast.parse(string_method("".join(block.format(number) for number in range(6000))))
        used = cpu_clock()
        checks._string_methods(checks.Package(root=Path("/x"), name="x"), Path("/x/item.py"), tree)
        assert used() < 4.0


class Stop(BaseException):
    """Ends a generated loop that does not end."""


class Generated:
    """Small random methods, to hold what is said about them against what Python does."""

    def __init__(self, seed):
        self.pick = random.Random(seed)

    def test(self):
        return self.pick.choice(["self.a", "self.b", "not self.a", "self.c", "flag", "False", "True", "not 0",
                                 "1 == 2", "self.a and self.b", "self.a or True", "False and self.b", "self.make()"])

    def block(self, depth, loop):
        return [line for _ in range(self.pick.randint(1, 3)) for line in self.statement(depth, loop)]

    def inner(self, depth, loop):
        return ["    " + line for line in self.block(depth - 1, loop)]

    def statement(self, depth, loop):
        simple = ["text", "text", "none", "raise", "assign", "assert"] + ["leave"] * loop
        kind = self.pick.choice(simple + ["if", "if", "ifelse", "elif", "while", "for", "try", "finally", "with",
                                          "match"] * (depth > 0))
        if kind == "text":
            return ["return 'ok'"]
        if kind == "none":
            return [self.pick.choice(["return NONE", "return"])]
        if kind == "raise":
            return ["raise KeyError"]
        if kind == "assign":
            return [self.pick.choice(["flag = 1", "flag = self.a", "self.a = True", "self.b = not self.b",
                                      "self.make()", "flag = self.make()", "'text'"])]
        if kind == "assert":
            return ["assert " + self.test()]
        if kind == "leave":
            return [self.pick.choice(["break", "continue"])]
        if kind in ("if", "ifelse", "elif"):
            lines = [f"if {self.test()}:", *self.inner(depth, loop)]
            lines += [f"elif {self.test()}:", *self.inner(depth, loop)] if kind == "elif" else []
            return lines + (["else:", *self.inner(depth, loop)] if kind == "ifelse" else [])
        if kind in ("while", "for"):
            head = f"while tick() and {self.test()}:" if kind == "while" else "for _ in self.items:"
            head = "while True:" if kind == "while" and self.pick.random() < .3 else head
            return [head, "    tick()", *self.inner(depth, True),
                    *(["else:", *self.inner(depth, loop)] if self.pick.random() < .3 else [])]
        if kind == "try":
            return ["try:", *self.inner(depth, loop), "except KeyError:", *self.inner(depth, loop)]
        if kind == "finally":
            return ["try:", *self.inner(depth, loop), "finally:", *self.inner(depth, loop)]
        if kind == "with":
            return ["with quiet:", *self.inner(depth, loop)]
        return ["match self.c:", "    case 0:", *("    " + line for line in self.inner(depth, loop)),
                f"    case {self.pick.choice(['_', '1'])}:", *("    " + line for line in self.inner(depth, loop))]


@pytest.mark.filterwarnings("ignore::SyntaxWarning")
def test_what_is_said_about_generated_methods_is_what_python_does():
    """The end is reported only where it can be reached; no return of None that runs is missed."""
    generated, seen = Generated(11), {"end": 0, "return": 0, "silent": 0}
    marker = object()
    for _ in range(4000):
        source = string_method("\n".join(generated.block(3, False)))
        ticks = [0]

        def tick():
            ticks[0] += 1
            if ticks[0] > 25:
                raise Stop
            return ticks[0] % 3

        names = {"tick": tick, "quiet": contextlib.suppress(KeyError), "NONE": marker, "flag": 0}
        exec(compile(source.replace("return\n", "return NONE\n"), "generated", "exec"), names)
        results = set()
        for a, b, c, items in itertools.product((0, 1), (0, 1), (0, 1), ([], [1, 2])):
            item = names["Item"]()
            item.a, item.b, item.c, item.items = a, b, c, items
            item.make = lambda item=item: setattr(item, "a", not item.a) or item.a
            ticks[0] = 0
            with contextlib.suppress(KeyError, AssertionError, UnboundLocalError, Stop):
                results.add(item.__str__())
        said = [issue["message"] for issue in returns_none(source.replace("NONE", "None"))]
        if said and "to its end" in said[0]:
            seen["end"] += 1
            assert None in results, source
        elif said:
            seen["return"] += 1
        else:
            seen["silent"] += 1
            assert marker not in results, source
    assert min(seen.values()) > 200, seen


# ------------------------------------------------- a name written elsewhere

class TestNameInAnotherFile:
    def silent(self, tmp_path, relative, text):
        endpoint_package(tmp_path, "asker", CLIENT)
        endpoint_package(tmp_path, "adder", SERVER, extra={relative: text})
        return found(tmp_path, "name-mismatch") == []

    @pytest.mark.parametrize("relative,text", [
        ("src/x.cpp", '// was "add_two_int"\n'), ("src/x.cpp", 'int a;  // was "add_two_int"'),
        ("include/x.hpp", '/** Calls\n * "add_two_int".\n */\nint a;\n'),
        ("src/x.cpp", '// it was \\\n   "add_two_int"\nint a;\n'),
        ("src/x.cpp", 'int a = 1\'000;  // was "add_two_int"\n'),
        ("src/x.cpp", "char q = '\"';  // was \"add_two_int\"\n"),
        ("src/x.cpp", 'auto u = "http://x";  // was "add_two_int"\n'),
        ("src/x.cpp", 'auto j = R"js({"a": "b"})js"; /* "add_two_int" */\n'),
        ("demo/x.py", "A = 1  # was 'add_two_int'\n"), ("demo/x.py", "# don't use 'add_two_int'\nA = '# no'\n"),
    ])
    def test_a_comment_does_not_hide_the_warning(self, tmp_path, relative, text):
        assert not self.silent(tmp_path, relative, text)

    @pytest.mark.parametrize("relative,text", [
        ("src/x.cpp", 'call("add_two_int");\n'), ("src/x.cpp", 'call(R"(add_two_int)");\n'),
        ("src/x.cpp", 'call(R"x(/add_two_int)x");  // "\n'),
        ("src/x.cpp", 'auto j = R"({"service": "add_two_int"})";\n'),
        ("src/x.cpp", 'auto j = R"(// not a comment "add_two_int")";\n'),
        ("src/x.cpp", 'auto u = "http://x"; call("add_two_int");\n'),
        ("src/x.cpp", "int a = 1'000; call(\"add_two_int\"); int b = 1'000;\n"),
        ("src/x.cpp", "/* don't */ call(\"add_two_int\"); /* don't */\n"),
        ("src/x.cpp", '/* never closed\ncall("add_two_int");\n'),
        ("src/x.cpp", 'R"x( never closed\n// "add_two_int"\n'),
        ("src/x.cpp", '#error don\'t\ncall("add_two_int");\n'),
        ("src/x.cpp", 'auto a = "\\\\"; call("add_two_int");\n'),
        ("demo/x.py", "A = '#'; B = 'add_two_int'  # x\n"), ("demo/x.py", '"""Offers "add_two_int"."""\n'),
        ("config/x.yaml", "# 'add_two_int'\n"), ("urdf/x.xml", '<!-- "add_two_int" -->\n'),
    ])
    def test_a_literal_does(self, tmp_path, relative, text):
        assert self.silent(tmp_path, relative, text)

    @pytest.mark.parametrize("text", ['// "a_name"\ncall(R"(b_name)");\n', 'call("a_name");  // "b_name"\n',
                                      "'a_name'", 'call(R"(b_name)");\n'])
    def test_few_and_many_names_give_one_answer(self, monkeypatch, text):
        monkeypatch.setattr(checks, "_read", lambda path: text)
        answers = []
        for asked_before in (0, checks._Quotes.FEW):
            quotes = checks._Quotes(["x.hpp"], ["a_name", "b_name"])
            quotes._files[0].times = asked_before
            answers.append([quotes.elsewhere(name, set()) for name in ("a_name", "b_name")])
        assert answers[0] == answers[1] and answers[0].count(True) == 1

    @pytest.mark.no_cover
    @pytest.mark.parametrize("piece", ['R"x(', "/*", "\\\"", "'\\'\\\n", "//\\\n", "1'", '"', "'a", 'R"(a)"', "/**/"])
    def test_a_file_is_read_in_linear_time(self, piece):
        text = piece * (checks.MAX_FILE_BYTES // len(piece))
        used = cpu_clock()
        checks._cpp_code(text)
        assert used() < 4.0


@pytest.mark.parametrize("text,spans", [
    ("# a\nb = '#'  # c\n", [(1, 0, 3), (2, 9, 12)]), ("a = (  # open\n  1\n", [(1, 7, 13)]), ("  x\n y  # z\n", []),
    ("a = '''\n# no\n'''\n", []), ("", []), ("\ud55c = 1  # \uae00\n", [(1, 7, 10)]), ("x = $ \x00 # a\n", None)])
def test_the_places_of_comments(text, spans):
    found_spans = source_encoding.comment_spans(text)
    if spans is None:
        assert isinstance(found_spans, list)  # what a tokenizer makes of it depends on the release
    else:
        assert found_spans == spans


# ------------------------------------------- installed programs named like tests

IMPORTS = "from geometry_msgs.msg import Twist\n"


class TestConsoleScriptNamedLikeATest:
    NAMES = ["testbench", "testing_node", "motor_test", "test.n", "tests.deep.n"]

    def check(self, tmp_path, module, check, *, scripts=None, source=NODE + IMPORTS, **options):
        make_package(tmp_path, scripts={"driver": f"demo.{module}:main"} if scripts is None else scripts, files={
            f"demo/{module.replace('.', '/')}.py": source}, **options)
        return found(tmp_path, check)

    @pytest.mark.parametrize("module", NAMES)
    def test_its_imports_are_checked(self, tmp_path, module):
        issue, = self.check(tmp_path, module, "dependencies")
        assert "imports geometry_msgs" in issue["message"]

    @pytest.mark.parametrize("module", NAMES[:3])
    def test_its_code_is_checked(self, tmp_path, module):
        source = NODE + "\n\nclass Text:\n    def __str__(self):\n        return None\n"
        issue, = self.check(tmp_path, module, "returns-none", source=source)
        assert issue["file"] == f"demo/demo/{module}.py"

    @pytest.mark.parametrize("module", NAMES)
    @pytest.mark.parametrize("options", [{"scripts": {}}, {"entry_points": "make_entry_points()"}],
                             ids=["no-script", "not-readable"])
    def test_a_test_that_no_script_runs_is_not_checked(self, tmp_path, module, options):
        source = NODE + IMPORTS + "\n\nclass Text:\n    def __str__(self):\n        return None\n"
        assert self.check(tmp_path, module, "dependencies", source=source, **options) == []
        assert found(tmp_path, "returns-none") == []

    def test_its_endpoints_may_still_be_meant_not_to_match(self, tmp_path):
        source = QOS_PAIR.format(publisher=BEST_EFFORT, subscription=RELIABLE) + "\n\ndef main():\n    pass\n"
        assert self.check(tmp_path, "test_qos_mismatch", "qos-incompatible", source=source) == []
        assert len(self.check(tmp_path / "other", "qos_node", "qos-incompatible", source=source)) == 1


# ------------------------------------------------------------------- the cost

@pytest.mark.no_cover
def test_the_evidence_of_a_large_launch_file_is_read_in_linear_time():
    """Calls inside calls around a long list: no part of it is read again for each call it is in."""
    items = ", ".join(f"Node(package='p{number}', executable='e')" for number in range(5000))
    text = "from launch_ros.actions import Node\nfrom launch.actions import LogInfo\n\nX = " + (
        "wrap(" * 60 + "LogInfo(msg=" * 20 + f"[{items}]" + ")" * 80) + "\n"
    tree = ast.parse(text)
    used = cpu_clock()
    assert not checks._manages_lifecycle(tree)
    assert used() < 4.0
