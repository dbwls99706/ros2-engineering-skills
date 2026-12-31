"""An attribute that is set on a class: the check says what Python does with the same program."""

import textwrap
from argparse import Namespace

import pytest

from tests.test_workspace_checks import found, make_package

HEADER = "from argparse import Namespace\n\n\n"


@pytest.fixture(autouse=True)
def no_installed_sources(monkeypatch):
    monkeypatch.delenv("AMENT_PREFIX_PATH", raising=False)
    monkeypatch.delenv("PYTHONPATH", raising=False)


def findings(tmp_path, body, header=HEADER):
    source = header + textwrap.dedent(body).strip("\n") + "\n"
    make_package(tmp_path, depends=("rclpy", "std_msgs", "demo_msgs"), files={"demo/tools.py": source})
    return found(tmp_path, "class-attribute")


def changes_the_class(body):
    """Run the short program *body* and say whether it leaves an attribute on Namespace."""
    before = set(vars(Namespace))
    names: dict = {}
    exec(HEADER + textwrap.dedent(body), names)
    try:
        names["main"]()
        return bool(set(vars(Namespace)) - before)
    finally:
        for name in set(vars(Namespace)) - before:
            delattr(Namespace, name)


WRONG = {
    "flat": """
        def main():
            msg = Namespace()
            Namespace.data = 'ok'
            return msg
    """,
    "closure": """
        def main():
            msg = Namespace()
            def fill():
                Namespace.data = 'ok'
            fill()
            return msg
    """,
    "both in a nested function": """
        def main():
            def build():
                msg = Namespace()
                Namespace.data = 'ok'
                return msg
            return build()
    """,
    "an instance outside and one inside": """
        def main():
            other = Namespace()
            def build():
                msg = Namespace()
                Namespace.data = 'ok'
                return msg
            return build(), other
    """,
    "import repeated in the function": """
        def main():
            from argparse import Namespace
            msg = Namespace()
            Namespace.data = 'ok'
            return msg
    """,
    "augmented": """
        def main():
            Namespace.count = 0
            msg = Namespace()
            Namespace.count += 1
            return msg
    """,
}

# The class is not the imported one, or is not changed after the function made an instance of it.
RIGHT = {
    "parameter of a nested function": """
        def main():
            msg = Namespace()
            def fill(Namespace):
                Namespace.data = 'ok'
            fill(msg)
            return msg
    """,
    "local name": """
        def main():
            msg = Namespace()
            def fill(item):
                Namespace = item
                Namespace.data = 'ok'
            fill(msg)
            return msg
    """,
    "local import": """
        def main():
            msg = Namespace()
            def fill():
                from types import SimpleNamespace as Namespace
                Namespace = Namespace()
                Namespace.data = 'ok'
            fill()
            return msg
    """,
    "for target": """
        def main():
            msg = Namespace()
            def fill():
                for Namespace in [msg]:
                    Namespace.data = 'ok'
            fill()
            return msg
    """,
    "method of a nested class": """
        def main():
            msg = Namespace()
            class Filler:
                def fill(self, Namespace):
                    Namespace.data = 'ok'
            Filler().fill(msg)
            return msg
    """,
    "own parameter": """
        def build(Namespace):
            msg = Namespace()
            Namespace.data = 'ok'
            return msg

        def main():
            return build(type('Other', (), {}))
    """,
}

# The class is changed on purpose, before there is an instance.
DEFAULTS = {
    "made by a nested helper": """
        def main():
            def build():
                item = Namespace()
                return item
            Namespace.data = 'ok'
            return build().data
    """,
    "two helpers": """
        def main():
            def build():
                item = Namespace()
                return item
            def defaults():
                Namespace.data = 'ok'
            defaults()
            return build().data
    """,
    "before the instance": """
        def main():
            Namespace.data = 'ok'
            msg = Namespace()
            return msg.data
    """,
}


@pytest.mark.parametrize("body", WRONG.values(), ids=WRONG)
def test_a_class_that_is_changed_beside_its_instance_is_reported_once(tmp_path, body):
    assert changes_the_class(body)
    issue, = findings(tmp_path, body)
    assert issue["severity"] == "warning" and "is assigned on the class" in issue["message"]


@pytest.mark.parametrize("body", RIGHT.values(), ids=RIGHT)
def test_another_object_under_the_name_of_the_class_is_silent(tmp_path, body):
    assert not changes_the_class(body)
    assert findings(tmp_path, body) == []


@pytest.mark.parametrize("body", DEFAULTS.values(), ids=DEFAULTS)
def test_a_default_set_before_the_instance_exists_is_silent(tmp_path, body):
    assert changes_the_class(body)
    assert findings(tmp_path, body) == []


def test_the_instance_of_the_same_function_is_named(tmp_path):
    issue, = findings(tmp_path, WRONG["an instance outside and one inside"])
    assert "`msg = Namespace()`" in issue["message"]


def test_a_class_under_another_import_name(tmp_path):
    body = "def main():\n    msg = Args()\n    Args.data = 'ok'\n    return msg"
    issue, = findings(tmp_path, body, header="from argparse import Namespace as Args\n\n\n")
    assert "Args.data is assigned on the class" in issue["message"]


@pytest.mark.parametrize("module, generated", [
    ("demo_msgs.msg", True), ("demo_msgs.srv", True), ("argparse", False), ("demo.msg_tools", False)])
def test_what_the_message_says_of_the_instances(tmp_path, module, generated):
    """An instance has no value of its own to keep, and a generated class loses the field for good."""
    issue, = findings(tmp_path, "def main():\n    msg = Status()\n    Status.text = 'x'\n    return msg",
                      header=f"from {module} import Status\n\n\n")
    assert "changed for every instance" in issue["message"] and "keeps its default" not in issue["message"]
    assert ("replaces the field" in issue["message"]) is generated
