"""Which callbacks rclpy can call: the check against what Python does with the calls that the executors make."""

import functools
import inspect
import typing

import pytest

from tests.test_workspace_checks import found, make_package, node_source, with_callbacks


class TimerInfo:
    """Stands for rclpy.timer.TimerInfo, which Kilted and later have."""


def default_executors(callback):
    """Kilted and later: Executor.check_argument_type() and _take_timer() of executors.py."""
    for name, parameter in inspect.signature(callback).parameters.items():
        if parameter.annotation == TimerInfo:
            return functools.partial(callback, **{name: TimerInfo()})()
    return callback()


def events_executor(callback):
    """Kilted and later: EventsExecutor::HandleTimerReady() of events_executor.cpp."""
    return callback(TimerInfo()) if inspect.signature(callback).parameters else callback()


CALLERS = {"create_timer": {"every": lambda callback: callback(), "default": default_executors,
                            "events": events_executor},
           "create_subscription": {"message": lambda callback: callback(1),
                                   "with info": lambda callback: callback(1, 2)},
           "create_service": {"every": lambda callback: callback(1, 2)}}
CALLS = {"create_timer": "self.create_timer(1.0, {})", "create_service": "self.create_service(String, 'a', {})",
         "create_subscription": "self.create_subscription(String, 'a', {}, 10)"}


def runs_with(call, parameters, future=False):
    """The ways of calling, of those that rclpy has for *call*, that the function with these parameters takes."""
    names = {"TimerInfo": TimerInfo, "Optional": typing.Optional, "String": str}
    header = "from __future__ import annotations\n" if future else ""
    exec(compile(f"{header}def cb({parameters}):\n    pass\n", "<cb>", "exec", dont_inherit=True), names)
    taken = set()
    for name, caller in CALLERS[call].items():
        try:
            caller(names["cb"])
        except TypeError:
            continue
        taken.add(name)
    return taken


def reported(tmp_path, call, parameters, header="from rclpy.timer import TimerInfo\nfrom typing import Optional\n",
             files=None, kind="def", method=True):
    body = "self.end = " + CALLS[call].format("self.cb" if method else "cb")
    if method:
        source = with_callbacks(body, f"{kind} cb(self, {parameters}):\n    pass")
    else:
        source = node_source(body) + f"\n\n{kind} cb({parameters}):\n    pass\n"
    make_package(tmp_path, files={"demo/driver.py": header + source, **(files or {})})
    return found(tmp_path, "callback-signature")


class TestTimer:
    @pytest.mark.parametrize("parameters, named", [
        ("info: TimerInfo, extra", ""), ("extra, info: TimerInfo", ""), ("a: TimerInfo, b: TimerInfo", ""),
        ("a, b", ""), ("info: TimerInfo, *, extra", "extra"), ("*, x", "x"), ("*, x: int", "x"),
        ("info=None, *, x", "x"), ("*, x, y", "x, y"), ("*args, x", "x"), ("info: 'TimerInfo', extra", ""),
        ("extra, *, info: TimerInfo", ""), ("info: TimerInfo = None, *, extra", "extra"),
    ])
    @pytest.mark.parametrize("events", [False, True])
    def test_what_no_executor_can_call_is_an_error(self, tmp_path, parameters, named, events):
        assert runs_with("create_timer", parameters) == set()
        files = {"demo/main.py": "from rclpy.experimental import EventsExecutor\nEventsExecutor()\n"} if events else {}
        issue, = reported(tmp_path, "create_timer", parameters, files=files)
        assert issue["severity"] == "error" and "TypeError" in issue["message"]
        if named and parameters != "info: TimerInfo, *, extra":
            assert f"keyword-only argument{'s' if ', ' in named else ''} {named}; rclpy" in issue["message"]

    @pytest.mark.parametrize("parameters", [
        "", "info: TimerInfo", "info: TimerInfo, extra=None", "*, info: TimerInfo", "info: TimerInfo, /",
        "info: 'TimerInfo'", "info: Optional[TimerInfo]", "extra, *args: TimerInfo", "extra, **kw: TimerInfo",
        "info: TimerInfo, /, **kw", "info: TimerInfo = None", "info: TimerInfo, *args", "*args: TimerInfo", "extra=1",
        "*args, **kw", "*, x=1",
    ])
    def test_what_one_executor_can_call_is_silent(self, tmp_path, parameters):
        assert runs_with("create_timer", parameters)
        assert reported(tmp_path, "create_timer", parameters) == []

    def test_an_annotation_that_is_kept_as_a_string(self, tmp_path):
        future = "from __future__ import annotations\nfrom rclpy.timer import TimerInfo\n"
        assert runs_with("create_timer", "info: TimerInfo", future=True) == {"events"}
        assert reported(tmp_path, "create_timer", "info: TimerInfo", header=future) == []

    @pytest.mark.parametrize("header", ["from rclpy.timer import TimerInfo as TI\n",
                                        "from rclpy.timer import TimerInfo\nTI = TimerInfo\n"])
    def test_another_name_of_the_class(self, tmp_path, header):
        assert reported(tmp_path / "one", "create_timer", "info: TI", header=header) == []
        assert reported(tmp_path / "keyword", "create_timer", "*, info: TI", header=header) == []
        assert len(reported(tmp_path / "two", "create_timer", "info: TI, extra", header=header)) == 1

    @pytest.mark.parametrize("where", ["demo/driver.py", "demo/main.py"])
    @pytest.mark.parametrize("code, silent", [
        ("from rclpy.experimental import EventsExecutor\n", True),
        ("import rclpy\nmake = rclpy.experimental.EventsExecutor\n", True),
        ("from rclpy.experimental.events_executor import EventsExecutor as Fast\n", True),
        ("from rclpy.executors import SingleThreadedExecutor\n", False),
        ("# not the EventsExecutor\n", False), ("'''Without EventsExecutor.'''\n", False)])
    def test_a_plain_parameter_runs_with_the_events_executor_only(self, tmp_path, where, code, silent):
        assert runs_with("create_timer", "info") == {"events"}
        here = where == "demo/driver.py"
        issues = reported(tmp_path, "create_timer", "info", header=code if here else "",
                          files={} if here else {where: code})
        assert len(issues) == (not silent)
        says = "rclpy calls it with no argument (only an EventsExecutor passes a TimerInfo to it), so it raises "
        assert all(says in issue["message"] for issue in issues)

    @pytest.mark.parametrize("parameters, count", [("info: TimerInfo", 0), ("info: TimerInfo, extra", 1),
                                                   ("*, extra", 1)])
    def test_a_function_of_the_module(self, tmp_path, parameters, count):
        assert bool(runs_with("create_timer", parameters)) == (not count)
        assert len(reported(tmp_path, "create_timer", parameters, method=False)) == count


class TestKeywordOnlyParameters:
    @pytest.mark.parametrize("kind", ["def", "async def"])
    @pytest.mark.parametrize("method", [True, False])
    @pytest.mark.parametrize("call, parameters, says", [
        ("create_subscription", "msg, *, topic", "requires the keyword-only argument topic;"),
        ("create_subscription", "msg, info, *, topic", "requires the keyword-only argument topic;"),
        ("create_subscription", "msg, *, topic, x=1, side", "requires the keyword-only arguments topic, side;"),
        ("create_subscription", "*args, topic", "requires the keyword-only argument topic;"),
        ("create_subscription", "*, msg", "takes no positional argument"),
        ("create_subscription", "a, b, c, *, topic", "takes 3 required arguments"),
        ("create_service", "request, response, *, x", "requires the keyword-only argument x;"),
        ("create_service", "*, request, response", "takes no positional argument"),
    ])
    def test_one_without_a_default_is_reported_once(self, tmp_path, call, parameters, says, method, kind):
        assert runs_with(call, parameters) == set()
        issue, = reported(tmp_path, call, parameters, kind=kind, method=method)
        assert issue["severity"] == "error" and says in issue["message"] and "TypeError" in issue["message"]
        assert ("RuntimeError from Jazzy on" in issue["message"]) == (call == "create_subscription")

    @pytest.mark.parametrize("call, parameters", [
        ("create_subscription", "msg, *, topic=None"), ("create_subscription", "msg, **kw"),
        ("create_subscription", "msg, info, *, topic=1"), ("create_service", "request, response, *, x=1")])
    def test_one_with_a_default_is_silent(self, tmp_path, call, parameters):
        assert runs_with(call, parameters)
        assert reported(tmp_path, call, parameters) == []

    # The callback gets its keyword before rclpy sees it.
    @pytest.mark.parametrize("subscribe, method", [
        ("partial(self.cb, topic='x')", "def cb(self, msg, *, topic):\n    pass"),
        ("lambda msg: self.cb(msg, topic='x')", "def cb(self, msg, *, topic):\n    pass"),
        ("self.cb", "@bound\ndef cb(self, msg, *, topic):\n    pass"),
        ("self.cb", "@staticmethod\ndef cb(msg, *, topic):\n    pass"),
        ("self.cb", "def create_subscription(self, kind, topic, callback, qos):\n"
                    "    super().create_subscription(kind, topic, partial(callback, topic=topic), qos)\n\n"
                    "def cb(self, msg, *, topic):\n    pass"),
    ], ids=["partial", "lambda", "decorator", "staticmethod", "own create_subscription"])
    def test_a_callback_that_gets_its_keyword_elsewhere_is_silent(self, tmp_path, subscribe, method):
        body = "self.end = self.create_subscription(String, 'a', " + subscribe + ", 10)"
        source = "from functools import partial\n" + with_callbacks(body, method)
        make_package(tmp_path, files={"demo/driver.py": source})
        assert found(tmp_path, "callback-signature") == []

    @pytest.mark.parametrize("header", [
        "from functools import partial\n\n\nclass Named:\n"
        "    def create_subscription(self, kind, topic, callback, qos):\n"
        "        return super().create_subscription(kind, topic, partial(callback, topic=topic), qos)\n\n\n",
        "from tools.ros import Named\n"], ids=["mixin in the file", "mixin of another library"])
    def test_a_mixin_that_fills_the_keyword(self, tmp_path, header):
        source = with_callbacks("self.end = self.create_subscription(String, 'a', self.cb, 10)",
                                "def cb(self, msg, *, topic):\n    pass")
        make_package(tmp_path, files={"demo/driver.py": header + source.replace("(Node)", "(Named, Node)")})
        assert found(tmp_path, "callback-signature") == []

    @pytest.mark.parametrize("parameters, count", [("msg, *, topic=topic", 0), ("msg, *, topic", 1)])
    def test_a_function_that_a_loop_makes(self, tmp_path, parameters, count):
        make_package(tmp_path, files={"demo/driver.py": node_source(
            f"for topic in ('a', 'b'):\n            def cb({parameters}):\n                print(topic)\n"
            "            self.create_subscription(String, topic, cb, 10)")})
        assert len(found(tmp_path, "callback-signature")) == count
