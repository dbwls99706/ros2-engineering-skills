"""The workspace checks read a callback, a type, a node and a function where the code uses them.

The programs here are short and written for the test. Each one runs against
test doubles of rclpy that call every callback once, so what a check says is
held against what Python does: a finding stands only for a program that raises,
and a program that runs has none.
"""

import ast
import sys
import textwrap
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import workspace_checks as checks  # noqa: E402
from tests.test_workspace_checks import endpoint_package, found, make_package  # noqa: E402

INTERFACES = {"msg/First.msg": "int64 left\n", "msg/Second.msg": "int64 right\n",
              "srv/Pair.srv": "int64 left\n---\nint64 left_sum\n",
              "srv/Swap.srv": "int64 right\n---\nint64 right_sum\n"}


@pytest.fixture(autouse=True)
def no_installed_sources(monkeypatch):
    monkeypatch.delenv("AMENT_PREFIX_PATH", raising=False)
    monkeypatch.delenv("PYTHONPATH", raising=False)


class Endpoints:
    """The methods of an rclpy node; each calls the callback it is given as an executor does."""

    def __init__(self, name="node"):
        self.name = name

    def create_subscription(self, msg_type, topic, callback, qos_profile):
        callback(msg_type())
        return object()

    def create_timer(self, timer_period_sec, callback):
        callback()
        return object()

    def create_service(self, srv_type, srv_name, callback):
        callback(srv_type.Request(), srv_type.Response())
        return object()


def message(name, *fields):
    """A message class: it has its fields and no other attribute."""
    return type(name, (), {"__slots__": fields, "__init__": lambda self: [
        setattr(self, field, 0) for field in fields] and None})


def run(monkeypatch, source, files):
    """The name of the exception the program raises, or None. *files* are its other modules."""
    def module(name, **values):
        made = types.ModuleType(name)
        vars(made).update(values)
        monkeypatch.setitem(sys.modules, name, made)
        return made
    module("rclpy", create_node=Endpoints)
    module("rclpy.node", Node=Endpoints)
    module("rclpy.timer", TimerInfo=type("TimerInfo", (), {}))
    for package in ("local_msgs", "other_msgs"):
        msg = module(f"{package}.msg", First=message("First", "left"), Second=message("Second", "right"))
        srv = module(f"{package}.srv", **{
            name: type(name, (), {"Request": message("Request", side), "Response": message("Response", f"{side}_sum")})
            for name, side in (("Pair", "left"), ("Swap", "right"))})
        module(package, msg=msg, srv=srv)
    vars(sys.modules["other_msgs.msg"])["First"] = message("First", "right")
    module("demo", __path__=[])
    for name, text in {**files, "driver": source}.items():
        made = module(f"demo.{name}")
        made.__package__ = "demo"
        try:
            exec(compile(textwrap.dedent(text), f"{name}.py", "exec"), vars(made))
        except (AttributeError, TypeError, ValueError) as error:
            assert name == "driver"
            return type(error).__name__
    return None


def findings(tmp_path, source, check, files=None):
    make_package(tmp_path, "local_msgs", setup=False, files=INTERFACES)
    make_package(tmp_path, "other_msgs", setup=False, files={**INTERFACES, "msg/First.msg": "int64 right\n"})
    make_package(tmp_path, depends=("rclpy", "std_msgs", "local_msgs", "other_msgs"), files={
        f"demo/{name}.py": text for name, text in {**(files or {}), "driver": source}.items()})
    return found(tmp_path, check)


# ---------------------------------------------------------------- callbacks

# kind -> (the call, the parameters rclpy can fill, parameters it cannot)
CALLS = {"subscription": ("self.create_subscription(First, 'a', cb, 10)", "msg", ""),
         "timer": ("self.create_timer(1.0, cb)", "", "event"),
         "service": ("self.create_service(Pair, 'a', cb)", "request, response", "request")}

PROGRAM = """\
import contextlib
import sys
from functools import partial
import rclpy
from rclpy.node import Node
{first}from local_msgs.msg import First, Second
from local_msgs.srv import Pair, Swap


def cb({module}):
    pass


def other({local}):
    pass


class Handler(Exception):
    def __call__(self, {local}):
        pass


{after}class Driver(Node):
    def __init__(self):
        super().__init__('driver')
{body}

    def attach(self, cb):
{attach}


Driver()
"""


def program(kind, body, good_module, *, after="", first="", attach="pass"):
    """The program whose module-level cb() is right or wrong, and whose method binds the name as *body* does."""
    call, good, bad = CALLS[kind]
    module, local = (good, bad) if good_module else (bad, good)

    def filled(text, indent=8):
        for name, value in (("{call}", call), ("{local}", local)):
            text = text.replace(name, value)
        return textwrap.indent(text, " " * indent)
    return PROGRAM.format(module=module, local=local, first=first, after=filled(after, 0) + ("\n\n" if after else ""),
                          body=filled(body), attach=filled(attach))


# The method binds the name to a def of the file: that def is the callback.
READ = {
    "def": "def cb({local}):\n    pass\n{call}",
    "def-under-if": "if self.name:\n    def cb({local}):\n        pass\n{call}",
    "closure": "def cb({local}):\n    pass\ndef attach():\n    {call}\nattach()",
    "second-name": "cb = other\n{call}",
    "third-name": "chosen = other\ncb = chosen\n{call}",
    "nested-comprehension": "def cb({local}):\n    pass\n[{call} for _ in range(1)]",
}
# The method binds it to something that has no def to read.
UNREAD = {
    "lambda": "cb = lambda {local}: None\n{call}",
    "for": "for cb in (lambda {local}: None,):\n    {call}",
    "for-pair": "for name, cb in (('a', lambda {local}: None),):\n    {call}",
    "with": "with contextlib.nullcontext(lambda {local}: None) as cb:\n    {call}",
    "except": "try:\n    raise Handler()\nexcept Handler as cb:\n    {call}",
    "match": "match (lambda {local}: None):\n    case cb:\n        {call}",
    "walrus": "if (cb := (lambda {local}: None)):\n    {call}",
    "partial": "cb = partial(lambda {local}: None)\n{call}",
    "import": "from demo.handlers import cb\n{call}",
    "global": "global cb\ncb = lambda {local}: None\n{call}",
    "nonlocal": "def cb():\n    pass\ndef swap():\n    nonlocal cb\n    cb = lambda {local}: None\nswap()\n{call}",
    "list-comprehension": "[{call} for name, cb in (('a', lambda {local}: None),)]",
    "dict-comprehension": "{name: {call} for name, cb in (('a', lambda {local}: None),)}",
    "generator": "list({call} for cb in (lambda {local}: None,))",
    "lambda-parameter": "(lambda cb: {call})(lambda {local}: None)",
    "bound-twice": "def cb(a, b, c, d):\n    pass\ncb = lambda {local}: None\n{call}",
}


class TestCallbackName:
    def judge(self, tmp_path, monkeypatch, source, files=None):
        """(what Python raises, the line of each finding)."""
        return run(monkeypatch, source, files or {}), [
            issue["line"] for issue in findings(tmp_path, source, "callback-signature", files)]

    @pytest.mark.parametrize("kind", CALLS)
    @pytest.mark.parametrize("body", READ.values(), ids=READ)
    def test_a_local_def_is_the_one_that_is_judged(self, tmp_path, monkeypatch, body, kind):
        right = program(kind, body, good_module=False)
        assert self.judge(tmp_path / "right", monkeypatch, right) == (None, [])
        wrong = program(kind, body, good_module=True)
        error, lines = self.judge(tmp_path / "wrong", monkeypatch, wrong)
        written = "def other(" if "other" in body else "def cb("
        at = [number for number, line in enumerate(wrong.splitlines(), 1) if written in line]
        assert (error, lines) == ("TypeError", at[-1:])

    @pytest.mark.parametrize("kind", CALLS)
    @pytest.mark.parametrize("body", UNREAD.values(), ids=UNREAD)
    def test_a_name_bound_to_something_else_is_not_the_function(self, tmp_path, monkeypatch, body, kind):
        for good_module, error in ((False, None), (True, "TypeError")):
            _call, good, bad = CALLS[kind]
            files = {"handlers": f"def cb({bad if good_module else good}):\n    pass\n"}
            source = program(kind, body, good_module)
            assert self.judge(tmp_path / str(good_module), monkeypatch, source, files) == (error, [])

    @pytest.mark.parametrize("kind", CALLS)
    def test_a_parameter_of_the_method_is_not_the_function(self, tmp_path, monkeypatch, kind):
        source = program(kind, "self.attach(lambda {local}: None)", False, attach="{call}")
        assert self.judge(tmp_path, monkeypatch, source) == (None, [])

    @pytest.mark.parametrize("after", [
        "cb = lambda {local}: None", "if Pair:\n    def cb({local}):\n        pass",
        "globals()['cb'] = lambda {local}: None", "setattr(sys.modules[__name__], 'cb', lambda {local}: None)",
        "from demo.handlers import *", "try:\n    from demo.handlers import *\nexcept ImportError:\n    pass"])
    @pytest.mark.parametrize("kind", CALLS)
    def test_a_function_the_module_binds_again_is_not_judged(self, tmp_path, monkeypatch, after, kind):
        files = {"handlers": f"def cb({CALLS[kind][1]}):\n    pass\n"}
        source = program(kind, "{call}", False, after=after)
        assert self.judge(tmp_path, monkeypatch, source, files) == (None, [])

    @pytest.mark.parametrize("change", [
        {}, {"first": "from demo.handlers import *\n"}, {"after": "from demo.constants import *"},
        {"attach": "cb = lambda {local}: None\nreturn cb"}, {"attach": "[item for item in (cb,)]"},
        {"after": "names = globals().get('cb')"},
    ], ids=["alone", "star-before", "star-of-other-names", "another-method", "a-use", "a-read-of-globals"])
    @pytest.mark.parametrize("kind", CALLS)
    def test_a_wrong_function_of_the_module_is_still_reported(self, tmp_path, monkeypatch, kind, change):
        files = {"handlers": f"def cb({CALLS[kind][1]}):\n    pass\n", "constants": "RATE = 10\n"}
        source = program(kind, "{call}", False, **change)
        error, lines = self.judge(tmp_path, monkeypatch, source, files)
        assert error == "TypeError" and len(lines) == 1

    def test_a_comprehension_that_binds_other_names_does_not_hide_the_function(self, tmp_path, monkeypatch):
        source = program("timer", "[{call} for name, handler in (('a', other),)]", False)
        error, lines = self.judge(tmp_path, monkeypatch, source)
        assert error == "TypeError" and len(lines) == 1

    def test_a_class_level_name_is_not_what_a_method_reads(self, tmp_path, monkeypatch):
        source = program("subscription", "{call}", False).replace(
            "    def attach(self, cb):", "    def cb(self, msg):\n        pass\n\n    def attach(self, cb):")
        error, lines = self.judge(tmp_path, monkeypatch, source)
        assert error == "TypeError" and len(lines) == 1

    @pytest.mark.parametrize("module", ["", "Info = int\n"], ids=["local", "also-in-the-module"])
    def test_a_timer_info_imported_in_the_function_is_not_judged(self, tmp_path, module):
        body = "from rclpy.timer import TimerInfo as Info\ndef cb(info: Info):\n    pass\n{call}"
        source = program("timer", body, True, after=module)
        assert findings(tmp_path, source, "callback-signature") == []

    @pytest.mark.parametrize("info, reported", [("TimerInfo", 0), ("int", 1)])
    def test_a_timer_info_named_in_the_class_is_not_judged(self, tmp_path, info, reported):
        """The annotation of a method reads the name of the class body, not that of the module."""
        source = (
            "from rclpy.node import Node\nfrom rclpy.timer import TimerInfo\nInfo = int\n\n\nclass Driver(Node):\n"
            f"    {'Info' if not reported else 'Other'} = {info}\n\n    def __init__(self):\n"
            "        super().__init__('driver')\n        self.create_timer(1.0, self.cb)\n\n"
            "    def cb(self, info: Info):\n        pass\n")
        assert len(findings(tmp_path, source, "callback-signature")) == reported


# ---------------------------------------------------------------- methods

METHODS = """\
import rclpy
from rclpy.node import Node
from local_msgs.msg import First, Second


class Driver(Node):
    label = 'driver'

    def __init__(self):
        super().__init__('driver')
{body}

    def cb({cb}):
        {read}

    def other(self, msg):
        return msg.left
{after}

Driver()
"""


class TestCallbackMethod:
    def judge(self, tmp_path, monkeypatch, body, *, cb="self", read="pass", after=""):
        """(what Python raises, the checks that report)."""
        source = METHODS.format(body=textwrap.indent(body, " " * 8), cb=cb, read=read,
                                after=textwrap.indent(after, " " * 4))
        return run(monkeypatch, source, {}), [
            issue["check"] for issue in findings(tmp_path, source, None)
            if issue["check"] in ("callback-signature", "interface-field")]

    SUBSCRIBE = "self.sub = self.create_subscription(First, 'a', self.cb, 10)"

    @pytest.mark.parametrize("body,after", [
        ("self.cb = lambda msg: None\n" + SUBSCRIBE, ""),
        ("self.cb = self.other\n" + SUBSCRIBE, ""),
        ("self.cb: object = self.other\n" + SUBSCRIBE, ""),
        ("self.cb, self.rate = self.other, 10\n" + SUBSCRIBE, ""),
        ("for self.cb in (self.other,):\n    pass\n" + SUBSCRIBE, ""),
        ("def choose():\n    self.cb = self.other\nchoose()\n" + SUBSCRIBE, ""),
        ("setattr(self, 'cb', self.other)\n" + SUBSCRIBE, ""),
        ("self.use()\n" + SUBSCRIBE, "\ndef use(this):\n    this.cb = this.other\n"),
        ("self.use()\n" + SUBSCRIBE, "\n@classmethod\ndef use(cls):\n    cls.cb = cls.other\n"),
        (SUBSCRIBE, "\ncb = other\n"),
        (SUBSCRIBE, "\nif label:\n    cb = other\n"),
        (SUBSCRIBE, "\ndef cb(self, msg):\n    return msg.left\n"),
        (SUBSCRIBE, "\nfor cb in (other,):\n    pass\n"),
    ], ids=["lambda", "method", "annotated", "pair", "for", "closure", "setattr", "first-parameter", "class-method",
            "class-body", "class-body-if", "class-body-def", "class-body-for"])
    @pytest.mark.parametrize("method", [{}, {"cb": "self, msg", "read": "return msg.right"}],
                             ids=["signature", "field"])
    def test_a_method_bound_again_is_not_judged(self, tmp_path, monkeypatch, body, after, method):
        assert self.judge(tmp_path, monkeypatch, body, after=after, **method) == (None, [])

    @pytest.mark.parametrize("body,after", [
        (SUBSCRIBE, ""),
        (SUBSCRIBE.replace("self.sub =", "self.cb ="), ""),
        ("self.cb: object = " + SUBSCRIBE.partition(" = ")[2], ""),
        ("client = lambda: None\nclient.cb = 1\n" + SUBSCRIBE, ""),
        ("self.cb: object\n" + SUBSCRIBE, ""),
        (SUBSCRIBE, "\ndef use(self, client):\n    client.cb = 1\n"),
        (SUBSCRIBE, "\n@staticmethod\ndef use(client):\n    client.cb = 1\n"),
        (SUBSCRIBE, "\ndef use(self):\n    def hold(self):\n        self.cb = 1\n    return hold\n"),
        (SUBSCRIBE, "\nclass Helper:\n    def use(self):\n        self.cb = 1\n"),
        ("setattr(self, 'rate', 1)\n" + SUBSCRIBE, ""),
    ], ids=["alone", "held-under-its-name", "held-annotated", "another-object", "only-annotated", "parameter",
            "static", "nested-self", "nested-class", "another-attribute"])
    @pytest.mark.parametrize("method,error,check", [
        ({}, "TypeError", "callback-signature"),
        ({"cb": "self, msg", "read": "return msg.right"}, "AttributeError", "interface-field")],
        ids=["signature", "field"])
    def test_a_wrong_method_is_still_reported(self, tmp_path, monkeypatch, body, after, method, error, check):
        assert self.judge(tmp_path, monkeypatch, body, after=after, **method) == (error, [check])

    def test_a_timer_held_under_the_name_of_its_callback(self, tmp_path, monkeypatch):
        body = "self.cb = self.create_timer(1.0, self.cb)"
        assert self.judge(tmp_path, monkeypatch, body, cb="self, event") == ("TypeError", ["callback-signature"])

    def test_a_call_that_runs_after_the_attribute_is_bound_is_not_judged(self, tmp_path, monkeypatch):
        body = "self.cb = lambda msg=None: self.create_subscription(First, 'a', self.cb, 10) if msg is None else 0\n"
        assert self.judge(tmp_path, monkeypatch, body + "self.cb()") == (None, [])

    @pytest.mark.parametrize("outer,inner,check", [
        ("self", "self, msg", "callback-signature"),
        ("self, msg", "self, msg", "interface-field")], ids=["signature", "field"])
    def test_self_of_a_nested_class_is_not_the_outer_node(self, tmp_path, monkeypatch, outer, inner, check):
        after = ("\nclass Helper(Node):\n    def __init__(self):\n"
                 "        self.create_subscription(First, 'a', self.cb, 10)\n\n"
                 f"    def cb({inner}):\n        return msg.left\n")
        read = "return msg.right" if "msg" in outer else "pass"
        assert self.judge(tmp_path, monkeypatch, "self.Helper()", cb=outer, read=read, after=after) == (None, [])

    def test_a_nested_class_with_a_timer_of_its_own_is_not_the_node(self, tmp_path, monkeypatch):
        after = ("\nclass Clock:\n    def __init__(self):\n        self.create_timer(1.0, show)\n\n"
                 "    def create_timer(self, period, callback):\n        callback(period, 2, 3)\n")
        source = METHODS.format(body="        self.Clock()", cb="self", read="pass",
                                after=textwrap.indent(after, "    "))
        source = source.replace("class Driver", "def show(first, second, third):\n    pass\n\n\nclass Driver", 1)
        assert run(monkeypatch, source, {}) is None
        assert findings(tmp_path, source, "callback-signature") == []


# ---------------------------------------------------------------- types

TYPED = """\
import contextlib
import rclpy
from rclpy.node import Node
{imports}


class Driver(Node):
    def __init__(self):
        super().__init__('driver')
{body}

{attach}    def on_message(self, msg):
        return msg.{side}

    def on_request(self, request, response):
        response.{side}_sum = request.{side}
        return response


Driver()
"""
IMPORTS = "from local_msgs.msg import First, Second\nfrom local_msgs.srv import Pair, Swap"
ENDPOINT = {"topic": ("self.create_subscription(First, 'a', self.on_message, 10)", 1),
            "service": ("self.create_service(Pair, 'a', self.on_request)", 2)}


class TestInterfaceType:
    """First and Pair have `left`, Second and Swap have `right`."""

    def judge(self, tmp_path, monkeypatch, kind, body, side, imports=IMPORTS, files=None):
        """(what Python raises, the interface each finding names)."""
        call = ENDPOINT[kind][0]
        for old, new in (("{call}", call), ("{type}", "First" if kind == "topic" else "Pair"),
                         ("{other}", "Second" if kind == "topic" else "Swap"),
                         ("{module}", "local_msgs.msg" if kind == "topic" else "local_msgs.srv")):
            body, imports = body.replace(old, new), imports.replace(old, new)
        attach = f"    def attach(self, First, Pair):\n        {call}\n\n" if "self.attach" in body else ""
        source = TYPED.format(imports=imports, body=textwrap.indent(body, " " * 8), attach=attach, side=side)
        return run(monkeypatch, source, files or {}), [
            issue["message"].split(" has no field")[0].rpartition("/")[2]
            for issue in findings(tmp_path, source, "interface-field", files)]

    @pytest.mark.parametrize("kind", ENDPOINT)
    @pytest.mark.parametrize("body,imports", [
        ("{type} = {other}\n{call}", IMPORTS),
        ("{type}: object = {other}\n{call}", IMPORTS),
        ("chosen = {other}\n{type} = chosen\n{call}", IMPORTS),
        ("from {module} import {other} as {type}\n{call}", IMPORTS),
        ("{type} = {other}\ndef attach():\n    {call}\nattach()", IMPORTS),
        ("import {module} as held\n{type} = held.{other}\n{call}", IMPORTS),
        ("{call}", "from {module} import {other}\n{type} = {other}"),
        ("{call}", "from {module} import {other} as {type}"),
        ("{call}", "{type} = None\n\n\ndef load():\n    global {type}\n    from {module} import {other} as {type}\n"
                   "\n\nload()"),
        ("def load():\n    from {module} import {type}\n    return {type}\nload()\n"
         "from {module} import {other} as {type}\n{call}", ""),
    ], ids=["second-name", "annotated", "chain", "import", "closure", "module", "module-level", "import-as",
            "global-import", "each-function-its-own"])
    def test_the_type_is_the_one_the_name_holds_at_the_call(self, tmp_path, monkeypatch, kind, body, imports):
        name = "Second" if kind == "topic" else "Swap"
        assert self.judge(tmp_path / "right", monkeypatch, kind, body, "right", imports) == (None, [])
        error, named = self.judge(tmp_path / "wrong", monkeypatch, kind, body, "left", imports)
        assert (error, named) == ("AttributeError", [name] * ENDPOINT[kind][1])

    @pytest.mark.parametrize("kind", ENDPOINT)
    @pytest.mark.parametrize("body,imports", [
        ("self.attach(Second, Swap)", IMPORTS),
        ("for {type} in ({other},):\n    {call}", IMPORTS),
        ("with contextlib.nullcontext({other}) as {type}:\n    {call}", IMPORTS),
        ("match {other}:\n    case {type}:\n        {call}", IMPORTS),
        ("if ({type} := {other}):\n    {call}", IMPORTS),
        ("class {type}({other}):\n    pass\n{call}", IMPORTS),
        ("global {type}\n{type} = {other}\n{call}", IMPORTS),
        ("{n: {call} for n, {type} in (('a', {other}),)}", IMPORTS),
        ("[{call} for {type} in ({other},)]", IMPORTS),
        ("{call}", IMPORTS + "\n{type} = {other}"),
        ("{call}", IMPORTS + "\nif rclpy:\n    {type} = {other}"),
        ("def load():\n    from {module} import {type}\n    return {type}\nload()\nfrom demo.types import {type}\n"
         "{call}", ""),
        ("{call}", IMPORTS + "\nfrom demo.types import *"),
    ], ids=["parameter", "for", "with", "match", "walrus", "class", "global", "dict-comprehension",
            "list-comprehension", "module-level", "module-level-if", "import-of-another-function", "star-after"])
    def test_a_type_that_is_not_known_is_not_judged(self, tmp_path, monkeypatch, kind, body, imports):
        files = {"types": "from local_msgs.msg import Second as First\nfrom local_msgs.srv import Swap as Pair\n"}
        assert self.judge(tmp_path / "right", monkeypatch, kind, body, "right", imports, files) == (None, [])
        error, named = self.judge(tmp_path / "wrong", monkeypatch, kind, body, "left", imports, files)
        assert (error, named) == ("AttributeError", [])

    @pytest.mark.parametrize("kind", ENDPOINT)
    @pytest.mark.parametrize("body,imports", [
        ("{call}", "from {module} import {type}"),
        ("from {module} import {type}\n{call}", ""),
        ("{call}", "try:\n    from {module} import {type}\nexcept ImportError:\n    {type} = None"),
        ("{call}", "try:\n    from {module} import {type}\nexcept ImportError:\n    {type} = object"),
        ("{call}", "try:\n    from {module} import {type}\nexcept ImportError:\n    class {type}:\n        pass"),
        ("{call}", "if rclpy:\n    from {module} import {type}\nelse:\n    from {module} import {type}"),
        ("{call}", "{type} = None\n\n\ndef load():\n    global {type}\n    from {module} import {type}\n\n\nload()"),
        ("{call}", "from demo.types import *\nfrom {module} import {type}"),
        ("{call}", "from {module} import {type}\nfrom demo.constants import *"),
        ("{call}", "from {module} import {type}\nfrom contextlib import *"),
        ("{call}", "from {module} import {type}, {other}\n\n\ndef use():\n    {type} = {other}\n    return {type}"),
        ("{call}", "from {module} import {type}, {other}\nnames = [{type} for {type} in ({other},)]"),
    ], ids=["import", "in-the-function", "none", "object", "stand-in", "in-both-branches", "global-import",
            "star-before", "star-of-other-names", "star-that-is-not-read", "another-function", "comprehension"])
    def test_a_field_the_type_does_not_have_is_still_reported(self, tmp_path, monkeypatch, kind, body, imports):
        files = {"types": "from local_msgs.msg import Second as First\nfrom local_msgs.srv import Swap as Pair\n",
                 "constants": "RATE = 10\n"}
        name = "First" if kind == "topic" else "Pair"
        error, named = self.judge(tmp_path, monkeypatch, kind, body, "right", imports, files)
        assert (error, named) == ("AttributeError", [name] * ENDPOINT[kind][1])

    def test_a_class_level_name_is_not_what_a_method_reads(self, tmp_path):
        source = TYPED.format(imports=IMPORTS, body="        " + ENDPOINT["topic"][0], attach="", side="right")
        source = source.replace("class Driver(Node):\n", "class Driver(Node):\n    First = Second\n\n")
        issue, = findings(tmp_path, source, "interface-field")
        assert "local_msgs/msg/First has no field 'right'" in issue["message"]

    def test_two_packages_with_a_type_of_one_name_are_not_decided(self, tmp_path):
        imports = "from local_msgs.msg import First\nfrom other_msgs.msg import First"
        source = TYPED.format(imports=imports, body="        " + ENDPOINT["topic"][0], attach="", side="wrong")
        assert findings(tmp_path, source, "interface-field") == []

    @pytest.mark.parametrize("star,reported", [("First", False), ("Third", True)])
    def test_a_star_import_of_another_interface_package(self, tmp_path, star, reported):
        make_package(tmp_path, "third_msgs", setup=False, files={f"msg/{star}.msg": "int64 right\n"})
        imports = "from local_msgs.msg import First\nfrom third_msgs.msg import *"
        source = TYPED.format(imports=imports, body="        " + ENDPOINT["topic"][0], attach="", side="right")
        assert bool(findings(tmp_path, source, "interface-field")) is reported


# ---------------------------------------------------------------- nodes held in a name

HELD = """\
import rclpy


class Board:
    def create_timer(self, period, callback=None, slot=0):
        return slot


{program}
"""
CREATE = "node = rclpy.create_node('x')"
WRONG = "node.create_timer(1.0, print, slot=2)"


class TestNodeInAName:
    def judge(self, tmp_path, monkeypatch, text):
        source = HELD.format(program=text)
        lines = [issue["line"] for issue in findings(tmp_path, source, "keyword-argument")]
        at = [number for number, line in enumerate(source.splitlines(), 1) if "slot=2" in line]
        return run(monkeypatch, source, {}), [at.index(line) for line in lines]

    @pytest.mark.parametrize("text", [
        f"def helper(node):\n    {WRONG}\n\n\ndef main():\n    {CREATE}\n    helper(Board())\n    return node\n\n\n"
        "main()",
        f"{CREATE}\nfor board in (Board(),):\n    pass\n\n\ndef use(boards):\n    for node in boards:\n"
        f"        {WRONG}\n\n\nuse([Board()])",
        f"{CREATE}\n\n\ndef use(boards):\n    return [{WRONG} for node in boards]\n\n\nuse([Board()])",
        f"{CREATE}\nuse = lambda node: {WRONG}\nuse(Board())",
        f"{CREATE}\n\n\ndef use():\n    node = Board()\n    {WRONG}\n\n\nuse()",
        f"{CREATE}\n\n\ndef use():\n    global node\n    node = Board()\n    {WRONG}\n\n\nuse()",
        f"{CREATE}\nif rclpy:\n    node = Board()\n{WRONG}",
        f"{CREATE}\nwith_node = (node := Board())\n{WRONG}",
    ], ids=["parameter", "for", "comprehension", "lambda", "local", "global", "bound-again", "walrus"])
    def test_another_object_of_that_name_is_not_a_node(self, tmp_path, monkeypatch, text):
        assert self.judge(tmp_path, monkeypatch, text) == (None, [])

    @pytest.mark.parametrize("text,count", [
        (f"def main():\n    {CREATE}\n    {WRONG}\n\n\nmain()", 1),
        (f"def main():\n    {CREATE}\n\n    def later():\n        {WRONG}\n    later()\n\n\nmain()", 1),
        (f"{CREATE}\n\n\ndef use():\n    {WRONG}\n\n\nuse()", 1),
        (f"def main():\n    global node\n    {CREATE}\n    {WRONG}\n\n\nmain()", 1),
        (f"def main():\n    global node\n    {CREATE}\n\n\ndef use():\n    {WRONG}\n\n\nmain()\nuse()", 1),
        (f"def main():\n    node = None\n\n    def make():\n        nonlocal node\n        {CREATE}\n"
         f"    make()\n\n\ndef use():\n    {CREATE}\n    {WRONG}\n\n\nmain()\nuse()", 1),
        (f"def first():\n    {CREATE}\n    {WRONG}\n\n\ndef second():\n    {CREATE}\n    {WRONG}\n\n\nfirst()", 2),
        (f"{CREATE}\nheld = node\nheld.create_timer(1.0, print, slot=2)", 1),
    ], ids=["function", "closure", "module", "global", "global-read-elsewhere", "nonlocal-elsewhere", "two-nodes",
            "second-name"])
    def test_the_node_itself_is_still_judged(self, tmp_path, monkeypatch, text, count):
        assert self.judge(tmp_path, monkeypatch, text) == ("TypeError", list(range(count)))

    OWN = ("class Node:\n    def create_timer(self, period, slot=0):\n        return slot\n\n"
           "    def create_subscription(self, label, callback):\n        callback()\n\n\n")

    @pytest.mark.parametrize("text", [
        "Node().create_timer(1.0, slot=2)\nleaf = Node()\nleaf.create_timer(1.0, slot=2)",
        "def main():\n    leaf = Node()\n    leaf.create_timer(1.0, slot=2)\n\n\nmain()",
        "class Leaf(Node):\n    def __init__(self):\n        self.create_timer(1.0, slot=2)\n\n\nLeaf()",
        "class Leaf(Node):\n    def __init__(self):\n        self.create_subscription('a', callback=self.cb)\n\n"
        "    def cb(self):\n        pass\n\n\nLeaf()",
    ], ids=["module", "function", "subclass", "callback"])
    def test_a_class_of_the_file_called_node_is_not_the_one_of_rclpy(self, tmp_path, monkeypatch, text):
        source = HELD.format(program=self.OWN + text)
        assert run(monkeypatch, source, {}) is None
        assert findings(tmp_path / "own", source, "keyword-argument") == []
        assert findings(tmp_path / "own2", source, "callback-signature") == []

    def test_self_of_a_class_inside_a_node_is_not_the_node(self, tmp_path, monkeypatch):
        text = ("from rclpy.node import Node\n\n\nclass Driver(Node):\n    class Slots(Board):\n"
                "        def fill(self):\n            self.create_timer(1.0, slot=2)\n\n\nDriver.Slots().fill()")
        assert self.judge(tmp_path, monkeypatch, text) == (None, [])


# ---------------------------------------------------------------- endpoint types

USE = "self.create_subscription(First, 'points_raws', self.on_message, 10)"
OFFER = "self.create_publisher(First, 'points_raw', 10)"


class TestTypeOfAnEndpoint:
    def report(self, root, use, offer=OFFER, imports=None, third=None):
        """The type each name-mismatch says the two endpoints share."""
        plain = "from local_msgs.msg import First, Second"
        nodes = {"asker": (use, imports), "adder": (offer, None)}
        if third is not None:
            nodes["third"] = (third, None)
        for name, (call, header) in nodes.items():
            path = endpoint_package(root, name, "None") / name / "driver.py"
            path.write_text(path.read_text().replace(
                "        self.endpoint = None", textwrap.indent(call, " " * 8)).replace(
                "import rclpy\n", "import rclpy\n" + (plain if header is None else header) + "\n", 1))
        return [issue["message"].partition("with the same type (")[2].partition(")")[0]
                for issue in found(root, "name-mismatch")]

    @pytest.mark.parametrize("use", [
        f"First = Second\n{USE}", f"def attach(First):\n    {USE}\nattach(Second)",
        f"from local_msgs.msg import Second as First\n{USE}", f"[{USE} for First in (Second,)]",
        f"for First in (Second,):\n    {USE}", f"kind = Second\nFirst = kind\n{USE}",
        f"First = self.kind()\n{USE}"],
        ids=["second-name", "parameter", "import", "comprehension", "for", "chain", "computed"])
    def test_a_name_bound_to_another_type_is_not_the_same_type(self, tmp_path, use):
        assert self.report(tmp_path, use) == []

    @pytest.mark.parametrize("use,imports", [
        (USE, None),
        (f"from local_msgs.msg import First\n{USE}", ""),
        (f"kind = First\n{USE.replace('First', 'kind')}", None),
        (USE, "try:\n    from local_msgs.msg import First\nexcept ImportError:\n    from other_msgs.msg import First"),
        (USE, "try:\n    from local_msgs.msg import First\nexcept ImportError:\n    First = object"),
        (USE, "try:\n    from local_msgs.msg import First\nexcept ImportError:\n    First = None"),
        (USE, "from local_msgs.msg import *"),
        (USE, "from local_msgs.msg import First\nfrom contextlib import *"),
        (USE.replace("First", "msg.First"), "from local_msgs import msg"),
    ], ids=["plain", "in-the-function", "second-name", "two-packages", "object", "none", "star", "star-after",
            "module"])
    def test_a_near_name_of_the_same_type_is_still_reported(self, tmp_path, use, imports):
        assert self.report(tmp_path, use, imports=imports) == ["First"]

    @pytest.mark.parametrize("third", [
        "def attach(kind):\n    self.create_publisher(kind, 'points_rawx', 10)\nattach(First)",
        "for First in (Second,):\n    self.create_publisher(First, 'points_rawx', 10)",
        "self.create_publisher(self.kind, 'points_rawx', 10)",
    ], ids=["parameter", "for", "attribute"])
    def test_an_offer_of_a_type_that_is_not_known_may_be_the_one_that_is_meant(self, tmp_path, third):
        assert self.report(tmp_path, USE, third=third) == []

    def test_an_offer_of_an_unknown_type_is_not_named_as_the_counterpart(self, tmp_path):
        assert self.report(tmp_path, USE, offer=f"def attach(First):\n    {OFFER}\nattach(Second)") == []

    def test_an_offer_of_an_unknown_type_and_a_name_that_is_not_near_changes_nothing(self, tmp_path):
        third = "def attach(kind):\n    self.create_publisher(kind, 'battery', 10)\nattach(First)"
        assert self.report(tmp_path, USE, third=third) == ["First"]


# ---------------------------------------------------------------- functions of the module

WORK = "def do_work(timeout):\n    return timeout\n"
WRONG_WORK = "do_work(timeotu=3)"


class TestFunctionName:
    def judge(self, tmp_path, monkeypatch, source, files=None):
        source = "import asyncio\nimport sys\n" + source
        return run(monkeypatch, source, files or {}), len(findings(tmp_path, source, "keyword-argument", files))

    OTHER = {"other": "def do_work(**options):\n    return options\n", "constants": "RATE = 10\n"}

    @pytest.mark.parametrize("text", [
        f"{WORK}from demo.other import *\n{WRONG_WORK}",
        f"{WORK}try:\n    from demo.other import *\nexcept ImportError:\n    pass\n{WRONG_WORK}",
        f"{WORK}class E(Exception):\n    def __call__(self, **options):\n        pass\n\n\n"
        f"try:\n    raise E()\nexcept E as do_work:\n    {WRONG_WORK}",
        f"{WORK}def use(table):\n    match table:\n        case {{'f': do_work}}:\n            {WRONG_WORK}\n"
        "\n\nuse({'f': lambda **options: 1})",
        f"{WORK}def use(items):\n    match items:\n        case [*_, do_work]:\n            {WRONG_WORK}\n"
        "\n\nuse([lambda **options: 1])",
        f"{WORK}globals()['do_work'] = lambda **options: 1\n{WRONG_WORK}",
        f"{WORK}setattr(sys.modules[__name__], 'do_work', lambda **options: 1)\n{WRONG_WORK}",
        f"{WORK}[{WRONG_WORK} for do_work in (dict,)]",
        f"{WORK}(lambda do_work: {WRONG_WORK})(dict)",
    ], ids=["star", "star-in-try", "except", "match-mapping", "match-sequence", "globals", "setattr", "comprehension",
            "lambda"])
    def test_a_name_bound_again_is_not_the_function(self, tmp_path, monkeypatch, text):
        assert self.judge(tmp_path, monkeypatch, text, self.OTHER) == (None, 0)

    @pytest.mark.parametrize("text", [
        f"{WORK}{WRONG_WORK}",
        f"from demo.other import *\n\n\n{WORK}{WRONG_WORK}",
        f"{WORK}from demo.constants import *\n{WRONG_WORK}",
        f"{WORK}names = globals().get('do_work')\n{WRONG_WORK}",
        f"{WORK}def use(items):\n    match items:\n        case [*do_work]:\n            return do_work\n\n\n"
        f"{WRONG_WORK}",
        f"{WORK}def use(do_work):\n    return do_work\n\n\n{WRONG_WORK}",
        f"{WORK}work = do_work\nwork(timeotu=3)",
    ], ids=["alone", "star-before", "star-of-other-names", "a-read-of-globals", "match-elsewhere",
            "parameter-elsewhere", "second-name"])
    def test_a_wrong_keyword_is_still_reported(self, tmp_path, monkeypatch, text):
        assert self.judge(tmp_path, monkeypatch, text, self.OTHER) == ("TypeError", 1)

    ASYNC = "async " + WORK

    @pytest.mark.parametrize("text", [
        f"{ASYNC}{WRONG_WORK}",
        f"{ASYNC}async def main():\n    await {WRONG_WORK}\n\n\nasyncio.run(main())",
        f"{ASYNC}asyncio.run({WRONG_WORK})",
        f"{ASYNC}async def main():\n    asyncio.create_task({WRONG_WORK})\n\n\nasyncio.run(main())",
        f"async def do_work(timeout):\n    yield timeout\n\n\n{WRONG_WORK}",
        f"async def do_work(*, timeout=1):\n    return timeout\n\n\n{WRONG_WORK}",
    ], ids=["call", "await", "run", "task", "generator", "keyword-only"])
    def test_a_wrong_keyword_of_an_async_def(self, tmp_path, monkeypatch, text):
        assert self.judge(tmp_path, monkeypatch, text) == ("TypeError", 1)

    @pytest.mark.parametrize("text", [
        f"{ASYNC}do_work(timeout=3).close()",
        "async def do_work(**options):\n    return options\n\n\ndo_work(timeotu=3).close()",
        "def free(function):\n    return dict\n\n\n@free\nasync def do_work(timeout):\n    pass\n\n\n"
        "do_work(timeotu=3)",
        f"{ASYNC}do_work = dict\n{WRONG_WORK}",
    ], ids=["right-keyword", "any-keyword", "decorator", "bound-twice"])
    def test_an_async_def_that_can_be_called_is_silent(self, tmp_path, monkeypatch, text):
        assert self.judge(tmp_path, monkeypatch, text) == (None, 0)


# ---------------------------------------------------------------- environment variables

class TestEnvironmentNames:
    FILES = {"tools": "def getenv(key, default):\n    return default\n\n\nclass Settings:\n"
                      "    def get(self, key, default):\n        return default\n\n\nenviron = Settings()\n",
             "constants": "RATE = 10\n"}

    def judge(self, tmp_path, monkeypatch, source):
        monkeypatch.setenv("ROS_DOMAIN_ID", "")
        return run(monkeypatch, source, self.FILES), len(
            findings(tmp_path, source, "environment-number", self.FILES))

    GET = "int(os.getenv('ROS_DOMAIN_ID', '0'))"

    @pytest.mark.parametrize("source", [
        f"import os\n{GET}",
        "import os\nint(os.getenv('ROS_DOMAIN_ID', default='0'))",
        "import os\nint(os.getenv(key='ROS_DOMAIN_ID', default='0'))",
        "import os\nint(os.getenv(default='0', key='ROS_DOMAIN_ID'))",
        "import os\nint(os.environ.get('ROS_DOMAIN_ID', default='0'))",
        "import os as o\nint(o.getenv('ROS_DOMAIN_ID', '0'))",
        "from os import getenv as env\nint(env('ROS_DOMAIN_ID', '0'))",
        "from os import environ as env\nfloat(env.get('ROS_DOMAIN_ID', '0'))",
        "import os\ng = os.getenv\nint(g('ROS_DOMAIN_ID', '0'))",
        "import os\nsettings = os.environ\nint(settings.get('ROS_DOMAIN_ID', '0'))",
        "def use():\n    from os import getenv as env\n    return int(env('ROS_DOMAIN_ID', '0'))\n\n\nuse()",
        f"import os\nimport os.path\n{GET}",
        f"import os\nimport os\n{GET}",
        f"import os\nif os.name:\n    import os\n{GET}",
        "try:\n    from os import getenv\nexcept ImportError:\n    from os import getenv\n"
        "int(getenv('ROS_DOMAIN_ID', '0'))",
        f"import os\nfrom math import *\n{GET}",
        "from os import *\nint(getenv('ROS_DOMAIN_ID', '0'))",
        "from demo.tools import *\nfrom os import *\nint(getenv('ROS_DOMAIN_ID', '0'))",
        "from os import *\nfrom demo.constants import *\nint(getenv('ROS_DOMAIN_ID', '0'))",
        "from demo.tools import *\nfrom os import getenv\nint(getenv('ROS_DOMAIN_ID', '0'))",
        "from os import getenv\nfrom demo.constants import *\nint(getenv('ROS_DOMAIN_ID', '0'))",
        f"import os\nnames = globals()\n{GET}",
        f"import os\nexec('x = 1')\n{GET}",
        f"import os\n\n\ndef other(os, int):\n    return os, int\n\n\n{GET}",
    ])
    def test_a_default_that_an_empty_variable_does_not_get(self, tmp_path, monkeypatch, source):
        assert self.judge(tmp_path, monkeypatch, source) == ("ValueError", 1)

    @pytest.mark.parametrize("source", [
        "import os\n\n\ndef getenv(key, default):\n    return os.environ.get(key) or default\n\n\n"
        "int(getenv('ROS_DOMAIN_ID', '0'))",
        "class Settings:\n    def get(self, key, default):\n        return default\n\n\nenviron = Settings()\n"
        "int(environ.get('ROS_DOMAIN_ID', '0'))",
        f"import os\n\n\ndef int(value):\n    return value or 0\n\n\n{GET}",
        f"class Settings:\n    def getenv(self, key, default):\n        return default\n\n\ndef use(os):\n"
        f"    return {GET}\n\n\nuse(Settings())",
        "from demo.tools import getenv\nint(getenv('ROS_DOMAIN_ID', '0'))",
        "from demo.tools import *\nint(getenv('ROS_DOMAIN_ID', '0'))",
        "from os import getenv\nfrom demo.tools import *\nint(getenv('ROS_DOMAIN_ID', '0'))",
        "from os import environ\nfrom demo.tools import *\nint(environ.get('ROS_DOMAIN_ID', '0'))",
        "from os import *\nfrom demo.tools import *\nint(environ.get('ROS_DOMAIN_ID', '0'))",
        "import os\nint(os.getenv('ROS_DOMAIN_ID') or '0')",
        "import os\nint(os.getenv('ROS_DOMAIN_ID', default='0') or '0')",
    ], ids=["own-getenv", "own-environ", "own-int", "parameter", "imported-getenv", "star-getenv", "star-after",
            "star-environ-after", "star-after-a-star", "or", "or-default"])
    def test_code_that_handles_an_empty_variable_is_silent(self, tmp_path, monkeypatch, source):
        assert self.judge(tmp_path, monkeypatch, source) == (None, 0)

    @pytest.mark.parametrize("arguments", ["'ROS_DOMAIN_ID', deflt='0'", "'ROS_DOMAIN_ID', '0', default='1'",
                                           "'ROS_DOMAIN_ID', key='ROS_DOMAIN_ID'", "*pair", "'ROS_DOMAIN_ID', **kept"])
    def test_arguments_that_are_not_a_name_and_a_default_are_silent(self, tmp_path, arguments):
        assert findings(tmp_path, f"import os\nint(os.getenv({arguments}))\n", "environment-number") == []

    def test_the_message_shows_the_call_as_it_is_written(self, tmp_path):
        issue, = findings(tmp_path, "from os import getenv as env\nint(env('ROS_DOMAIN_ID', default='0'))\n",
                          "environment-number")
        assert issue["message"].startswith("int(env('ROS_DOMAIN_ID', default='0')) uses the default only when")
        assert "`int(env('ROS_DOMAIN_ID') or '0')` covers both" in issue["message"]


# ---------------------------------------------------------------- the reader of names

class TestHeldValues:
    def held(self, source):
        """What the last expression of *source* may hold, as text."""
        tree = checks._parse(textwrap.dedent(source))
        name = tree.body[-1].value
        held = checks._held(tree, name)
        return held if held is None else sorted(
            item if isinstance(item, str) else getattr(item, "name", None) or ast.unparse(item) for item in held)

    @pytest.mark.parametrize("source,expected", [
        ("import a.b\na", ["a"]), ("import a.b as c\nc.d", ["a.b.d"]), ("from . import x\nx", [".x"]),
        ("from ..a import x\nx.y", ["..a.x.y"]), ("from a import x\ny = x\nz = y\nz.w", ["a.x.w"]),
        ("a = b = 1\nb", ["1"]), ("a = 1\na = 2\na", ["1", "2"]), ("def f(): pass\ng = f\ng", ["f"]),
        ("a = b\nb = a\nimport b\na", ["b"]), ("nothing", ["nothing"]),
        ("a, b = 1, 2\na", None), ("a = 1\ndel a\na", None), ("a = 1\na += 1\na", None), ("a = b\nb = a\na", None),
        ("def f(): pass\nf.x", None), ("for a in b: pass\na", None),
        ("".join(f"a{n} = a{n + 1}\n" for n in range(5000)) + "a0", None),
        ("".join(f"a = {n}\n" for n in range(5000)) + "a", None),
    ], ids=lambda value: value[:24] if isinstance(value, str) else None)
    def test_what_a_name_may_hold(self, source, expected):
        assert self.held(source) == expected


@pytest.mark.parametrize("name, reported", [("main", []), ("other", ["error"])])
def test_global_at_module_level_does_not_take_the_name_away(tmp_path, name, reported):
    """The statement has no effect there: the console script starts main() as without it."""
    source = f"import rclpy\nglobal main\n\n\ndef {name}():\n    rclpy.init()\n"
    exec(compile(source.replace("import rclpy", ""), "driver.py", "exec"), {})
    assert [issue["severity"] for issue in findings(tmp_path, source, "entry-point")] == reported


def test_the_doubles_call_what_they_are_given():
    """The oracle itself: it raises for a wrong callback and for a missing field."""
    node = Endpoints()
    with pytest.raises(TypeError):
        node.create_timer(1.0, lambda event: None)
    with pytest.raises(AttributeError):
        node.create_subscription(message("First", "left"), "a", lambda msg: msg.right, 10)
    node.create_subscription(message("First", "left"), "a", lambda msg: msg.left, 10)
