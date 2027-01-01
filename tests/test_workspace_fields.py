"""What a callback may do with its message: the check against what Python does with a class like the generated one."""

import contextlib
import textwrap
import types

import pytest

from tests.test_workspace_checks import INTERFACES, SERVICE_NODE, found, make_package, service_workspace
from tests.timing import cpu_clock

DEFINITION = """\
uint8 OK=0
uint8 FAILED = 1
string TAG= x=y
string text "hello"
int32[] values [1, 2]
float64\tspeed
"""


@pytest.fixture(autouse=True)
def no_installed_sources(monkeypatch):
    monkeypatch.delenv("AMENT_PREFIX_PATH", raising=False)
    monkeypatch.delenv("PYTHONPATH", raising=False)


# The class that rosidl_generator_py writes: slots and properties without a deleter for the fields; the constants
# and defaults are values of the class, and properties without a setter of its metaclass.

class Fixed(type):
    @classmethod
    def __prepare__(mcs, name, bases, **kwargs):
        return {"OK": 0, "FAILED": 1, "TAG": "x=y", "TEXT__DEFAULT": "hello", "VALUES__DEFAULT": [1, 2]}


def generated_field(name):
    return property(lambda self: getattr(self, "_" + name), lambda self, value: setattr(self, "_" + name, value))


class Status(metaclass=Fixed):
    __slots__ = ["_text", "_values", "_speed"]
    SLOT_TYPES = ()
    text, values, speed = map(generated_field, ("text", "values", "speed"))

    def __init__(self):
        self.text, self.values, self.speed = "hello", [1, 2], 0.0

    @classmethod
    def get_fields_and_field_types(cls):
        return {"text": "string", "values": "sequence<int32>", "speed": "double"}


def raises(body):
    """The name of the error that the callback with this short *body* ends in, or None."""
    names: dict = {"contextlib": contextlib}
    exec("def on_status(self, msg):\n" + textwrap.indent(body, "    "), names)
    node = types.SimpleNamespace(items=[1, 2], other=types.SimpleNamespace(legacy=5, fields=dict), last=[None])
    try:
        names["on_status"](node, Status())
    except Exception as error:
        return type(error).__name__
    return None


def reported(tmp_path, body, definition=DEFINITION):
    interfaces = dict(INTERFACES, **{"msg/Status.msg": definition})
    lines = textwrap.indent(body, " " * 8).lstrip()
    return service_workspace(tmp_path, message_body=lines, interfaces=interfaces)


class TestWhatAnInstanceCanOnlyRead:
    @pytest.mark.parametrize("body", [
        "msg.OK = 2", "msg.OK += 1", "del msg.OK", "msg.TAG = 'z'", "msg.OK, x = 1, 2", "[msg.text, msg.OK] = 1, 2",
        "for msg.OK in self.items:\n    pass", "with contextlib.nullcontext(3) as msg.OK:\n    pass", "msg.OK: int = 2",
        "[0 for msg.OK in self.items]", "msg.SLOT_TYPES = ()", "msg.get_fields_and_field_types = None",
        "msg.TEXT__DEFAULT = 'x'", "del msg.text",
        "if hasattr(msg, 'OK'):\n    msg.OK = 2",
        "try:\n    msg.OK = 2\nexcept KeyError:\n    pass",
    ])
    def test_a_write_is_reported(self, tmp_path, body):
        assert raises(body) == "AttributeError"
        issue, = reported(tmp_path, body)
        assert issue["severity"] == "error" and "this line raises AttributeError" in issue["message"]
        assert "can only read it" in issue["message"] or "cannot be deleted" in issue["message"]

    @pytest.mark.parametrize("name", ["Request", "Response", "Goal", "Result", "Feedback", "Impl", "Event",
                                      "OK__DEFAULT", "SPEED__DEFAULT", "string"])
    def test_a_name_of_another_class_is_reported(self, tmp_path, name):
        assert raises(f"print(msg.{name})") == "AttributeError"
        issue, = reported(tmp_path, f"print(msg.{name})")
        assert f"has no field '{name}' (it has: FAILED, OK, TAG, speed, text, values)" in issue["message"]

    @pytest.mark.parametrize("body", [
        "print(msg.OK, msg.FAILED, msg.TAG)", "msg.text = 'ok'", "msg.text += 'x'", "msg.speed = msg.OK + 1.0",
        "print(msg.SLOT_TYPES, msg.get_fields_and_field_types())", "print(msg.TEXT__DEFAULT, msg.VALUES__DEFAULT)",
        "msg.OK: int", "msg.note: str", "self.last[msg.OK]: int", "msg.values[0] = 3", "del msg.values[0]",
        "try:\n    msg.OK = 2\nexcept AttributeError:\n    pass",
    ])
    def test_what_python_allows_is_silent(self, tmp_path, body):
        assert raises(body) is None
        assert reported(tmp_path, body) == []

    def test_a_bare_annotation_still_reads_what_the_attribute_belongs_to(self, tmp_path):
        assert raises("msg.header.note: str") == "AttributeError"
        assert "'msg.header'" in reported(tmp_path, "msg.header.note: str")[0]["message"]

    @pytest.mark.parametrize("service_body, wrong", [
        ("response.SUCCESS = 3", "'response.SUCCESS': 'SUCCESS' belongs to the class of the response of"),
        ("request.LIMIT = 3", "'request.LIMIT': 'LIMIT' belongs to the class of the request of"),
        ("response.sum = response.Response", "has no field 'Response'"),
        ("print(request.Request)", "has no field 'Request'"),
        ("response.sum = response.SUCCESS", None), ("response.sum = request.a + request.LIMIT", None)])
    def test_the_sections_of_a_service(self, tmp_path, service_body, wrong):
        definition = {"srv/AddTwo.srv": "int64 LIMIT=9\nint64 a\nint64 b\n---\nint64 SUCCESS=1\nint64 sum\n"}
        issues = service_workspace(tmp_path, service_body, interfaces=dict(INTERFACES, **definition))
        assert len(issues) == (wrong is not None) and (wrong or "") in "".join(item["message"] for item in issues)

    # rosidl_adapter of Lyrical and later takes `@optional` before a type, on the line or on one of its own.
    @pytest.mark.parametrize("line", ["@optional string note", "@optional\nstring note", "@optionalstring note"])
    def test_an_optional_field(self, tmp_path, line):
        assert reported(tmp_path, "print(msg.note)", DEFINITION + line) == []
        assert len(reported(tmp_path / "other", "print(msg.string)", DEFINITION + line)) == 1

    @pytest.mark.parametrize("body, count", [("print(msg.K)", 0), ("msg.K = 2", 1)])
    def test_an_optional_constant(self, tmp_path, body, count):
        assert len(reported(tmp_path, body, DEFINITION + "@optional uint8 K=1")) == count


# Code that is written for a message without the field `legacy`.

GUARDED = {
    "hasattr": "if hasattr(msg, 'legacy'):\n    return msg.legacy\nreturn msg.text",
    "hasattr of a name of the service class": "if hasattr(msg, 'Event'):\n    print(msg.Event)",
    "write": "if hasattr(msg, 'legacy'):\n    msg.legacy = 1",
    "try": "try:\n    return msg.legacy\nexcept AttributeError:\n    return msg.text",
    "try with two types": "try:\n    return msg.legacy\nexcept (KeyError, AttributeError):\n    return msg.text",
    "try inside a loop": "for item in self.items:\n    try:\n        print(msg.legacy)\n    except AttributeError:\n"
                         "        continue",
    "suppress": "with contextlib.suppress(AttributeError):\n    return msg.legacy\nreturn msg.text",
    "early return": "if not hasattr(msg, 'legacy'):\n    return msg.text\nreturn msg.legacy",
    "early return, then a loop": "if not hasattr(msg, 'legacy'):\n    return\nfor item in self.items:\n"
                                 "    if item:\n        print(msg.legacy)",
    "continue": "for item in self.items:\n    if not hasattr(msg, 'legacy'):\n        continue\n    print(msg.legacy)",
    "conditional expression": "return msg.legacy if hasattr(msg, 'legacy') else msg.text",
    "and": "return hasattr(msg, 'legacy') and msg.legacy",
    "and of three": "return self.items and hasattr(msg, 'legacy') and self and msg.legacy",
    "or not": "return not hasattr(msg, 'legacy') or msg.legacy",
    "else of not": "if not hasattr(msg, 'legacy'):\n    v = msg.text\nelse:\n    v = msg.legacy\nreturn v",
    "elif": "if self.items is None:\n    return 1\nelif hasattr(msg, 'legacy'):\n    return msg.legacy",
    "not not": "if not not hasattr(msg, 'legacy'):\n    return msg.legacy",
    "leaves unless both": "if not hasattr(msg, 'legacy') or not self.items:\n    return 0\nreturn msg.legacy",
    "getattr": "if getattr(msg, 'legacy', None):\n    return msg.legacy",
    "getattr is not None": "if getattr(msg, 'legacy', None) is not None:\n    return msg.legacy",
    "getattr is None": "if getattr(msg, 'legacy', None) is None:\n    return 0\nreturn msg.legacy",
    "field names": "if 'legacy' in msg.get_fields_and_field_types():\n    return msg.legacy",
    "field names, not in": "if 'legacy' not in msg.get_fields_and_field_types():\n    return 0\nreturn msg.legacy",
    "comprehension": "return [msg.legacy for item in self.items if hasattr(msg, 'legacy')]",
    "lambda": "return (lambda: msg.legacy if hasattr(msg, 'legacy') else 0)()",
    "while": "while hasattr(msg, 'legacy'):\n    print(msg.legacy)",
    "nested function": "def show():\n    if hasattr(msg, 'legacy'):\n        print(msg.legacy)\nshow()",
    "getattr with a default": "return getattr(msg, 'legacy', msg.text)",
}
UNGUARDED = {
    "plain": "return msg.legacy",
    "another object": "if hasattr(self.other, 'legacy'):\n    return msg.legacy",
    "another field": "if hasattr(msg, 'text'):\n    return msg.legacy",
    "a name that is not written out": "if hasattr(msg, 'te' + 'xt'):\n    return msg.legacy",
    "else": "if hasattr(msg, 'legacy'):\n    return 1\nelse:\n    return msg.legacy",
    "after the if": "if hasattr(msg, 'legacy'):\n    pass\nreturn msg.legacy",
    "after a block that ended": "if self.items:\n    if self.last is None and not hasattr(msg, 'legacy'):\n"
                                "        return 0\nreturn msg.legacy",
    "after the loop": "for item in self.items:\n    if not hasattr(msg, 'legacy'):\n        break\nreturn msg.legacy",
    "leaves only when both": "if not hasattr(msg, 'legacy') and not self.items:\n    return 0\nreturn msg.legacy",
    "or": "if hasattr(msg, 'legacy') or self:\n    return msg.legacy",
    "before the test": "return msg.legacy and hasattr(msg, 'legacy')",
    "in the test": "if msg.legacy and hasattr(msg, 'legacy'):\n    return 1",
    "another error": "try:\n    return msg.legacy\nexcept KeyError:\n    return msg.text",
    "in the handler": "try:\n    raise AttributeError\nexcept AttributeError:\n    return msg.legacy",
    "else of the try": "try:\n    pass\nexcept AttributeError:\n    pass\nelse:\n    return msg.legacy",
    "raised again": "try:\n    return msg.legacy\nexcept AttributeError:\n    print('no field')\n    raise",
    "an earlier handler raises": "try:\n    return msg.legacy\nexcept Exception:\n    raise\nexcept AttributeError:\n"
                                 "    return msg.text",
    "a function that runs later": "try:\n    def show():\n        return msg.legacy\nexcept AttributeError:\n"
                                  "    return 0\nreturn show()",
    "a generator that runs later": "try:\n    found = (msg.legacy for item in self.items)\nexcept AttributeError:\n"
                                   "    return 0\nreturn list(found)",
    "getattr is None": "if getattr(msg, 'legacy', None) is None:\n    return msg.legacy",
    "not in": "if 'legacy' not in msg.get_fields_and_field_types():\n    return msg.legacy",
    "comprehension": "return [msg.legacy for item in self.items if hasattr(msg, 'text')]",
}


class TestGuardedFields:
    @pytest.mark.parametrize("body", GUARDED.values(), ids=GUARDED)
    def test_code_for_a_message_without_the_field_is_silent(self, tmp_path, body):
        assert raises(body) is None
        assert reported(tmp_path, body) == []

    @pytest.mark.parametrize("body", UNGUARDED.values(), ids=UNGUARDED)
    def test_code_that_fails_without_the_field_is_reported(self, tmp_path, body):
        assert raises(body) == "AttributeError"
        issue, = reported(tmp_path, body)
        assert "has no field 'legacy'" in issue["message"]

    def test_another_exception_of_the_handler_leaves_it_reported(self, tmp_path):
        body = "try:\n    return msg.legacy\nexcept AttributeError as error:\n    raise RuntimeError('old') from error"
        assert raises(body) == "RuntimeError"
        assert len(reported(tmp_path, body)) == 1

    @pytest.mark.parametrize("handler", ["except Exception", "except"])
    def test_a_broad_handler_hides_a_mistyped_name_and_is_no_guard(self, tmp_path, handler):
        assert len(reported(tmp_path, f"try:\n    return msg.txet\n{handler}:\n    return msg.text")) == 1

    def test_a_guard_holds_for_its_own_field_only(self, tmp_path):
        issue, = reported(tmp_path, GUARDED["hasattr"] + "\nprint(msg.txet)")
        assert "'msg.txet'" in issue["message"]

    def test_a_service_callback_and_an_async_one(self, tmp_path):
        body = "response.sum = request.c if hasattr(request, 'c') else request.a"
        assert service_workspace(tmp_path, body) == []
        node = (tmp_path / "demo" / "demo" / "driver.py")
        node.write_text(node.read_text().replace("def on_add", "async def on_add").replace("hasattr", "bool"))
        assert len(found(tmp_path, "interface-field")) == 1


@pytest.mark.no_cover
@pytest.mark.parametrize("body", [
    "".join(f"if not hasattr(msg, 'a{n}'):\n    return\nmsg.b{n}\n" for n in range(3000)),
    "x = (" + " or\n     ".join(f"not hasattr(msg, 'a{n}') or msg.a{n}" for n in range(3000)) + ")\n",
    "try:\n" + "".join(f"    msg.a{n}\n" for n in range(10000)) + "except AttributeError:\n    pass\n",
], ids=["early-returns", "or-chain", "try"])
def test_guards_are_read_in_linear_time(tmp_path, body):
    make_package(tmp_path, name="demo_interfaces", setup=False, files=INTERFACES)
    source = SERVICE_NODE.format(service_body="pass", message_body=textwrap.indent(body, " " * 8).lstrip())
    make_package(tmp_path, files={"demo/driver.py": source})
    used = cpu_clock()
    found(tmp_path)
    assert used() < 8.0
