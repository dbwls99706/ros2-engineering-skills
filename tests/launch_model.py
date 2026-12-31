"""What a launch file starts, found by running it: a model of launch for tests, independent of launch_validator.py.

The programs are short ones that the tests write themselves. They run with
stand-ins for launch and launch_ros that only remember what they are given.
Whatever a program cannot know (whether a call fails, which side of a branch is
taken, how often a loop turns) it asks for: step() and choose(), and the import
of `real_driver`. runs() executes the program once for each combination of
answers, so its result covers every path of the program and nothing else.
"""

import builtins
import contextlib
import importlib.machinery
import random
import sys
import types
from unittest import mock

HEAD = """from contextlib import suppress
from launch import LaunchDescription
from launch.actions import GroupAction, OpaqueFunction, RegisterEventHandler, TimerAction
from launch.event_handlers import OnProcessExit
from launch_ros.actions import Node, PushRosNamespace
from my_robot.tools import choose, step


"""
OPTIONAL = "real_driver"  # a module that may be missing


def written(program):
    """The launch file of a *program*, in which DRIVER and CAMERA stand for a node of that name."""
    for name in ("driver", "camera"):
        program = program.replace(
            name.upper(), f"Node(package='robot', executable='{name}', name='{name}', output='screen')")
    return HEAD + program


class Action:
    """GroupAction, TimerAction, LaunchDescription ...: something that starts the actions it is given."""

    def __init__(self, actions=(), **given):
        self.actions = given.get("on_exit", given.get("initial_entities", actions))
        self.scoped = given.get("scoped", True)

    def add_action(self, action):
        self.actions.append(action)


class Description(Action):
    def __init__(self, initial_entities=None):
        super().__init__(list(initial_entities or ()))  # launch copies the list


class Timer(Action):
    def __init__(self, *, period, actions):
        super().__init__(actions)


class Handler(Action):
    """An event handler starts its actions when the event comes: after the node before them has ended."""

    def __init__(self, given=None, **_named):
        super().__init__(())


class Opaque:
    def __init__(self, *, function, args=(), kwargs=None):
        self.function, self.args, self.kwargs = function, args, kwargs or {}


class Push:
    def __init__(self, namespace):
        self.namespace = namespace


class Node:
    def __init__(self, *, name, namespace="", **_given):
        self.name, self.namespace = name, namespace


def started(actions, namespace=""):
    """[(full name, node)] in the order in which launch starts them."""
    found = []
    for action in actions or ():
        if isinstance(action, Push):
            namespace = f"{namespace}/{action.namespace}"
        elif isinstance(action, Node):
            found.append((f"{namespace}/{action.namespace}/{action.name}".replace("//", "/"), action))
        elif isinstance(action, Opaque):
            found += started(action.function(None, *action.args, **action.kwargs), namespace)
        elif isinstance(action, Action):
            found += started(action.actions, namespace)
    return found


def starts_twice(description):
    """Two nodes, not one node placed at two places, answer to one name."""
    names = [name for name, _ in dict.fromkeys(started([description]))]
    return len(names) != len(set(names))


class Answers:
    """The answers of one run. Past the given ones each is the first, and *choices* says how many there were."""

    def __init__(self, given):
        self.given, self.choices = list(given), []

    def choose(self, count=2):
        at = len(self.choices)
        self.choices.append(count)
        return self.given[at] if at < len(self.given) else 0

    def step(self, *errors, result=None):
        """A call that works, or that fails with one of *errors* or, for `except*`, with a group of them all."""
        group = getattr(builtins, "ExceptionGroup", None) if len(errors) > 1 else None
        taken = self.choose(1 + len(errors) + bool(group))
        if taken > len(errors):
            raise group("several", [error() for error in errors])
        if taken:
            raise errors[taken - 1]()
        return result

    def find_spec(self, name, path=None, target=None):
        if name != OPTIONAL:
            return None
        if self.choose():
            raise ImportError(name)
        return importlib.machinery.ModuleSpec(name, self)

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        pass


def run(code, answers):
    """The description that the launch file returns, with the actions of it already found; None when it fails."""
    modules = {
        "launch": {"LaunchDescription": Description},
        "launch.actions": {"GroupAction": Action, "OpaqueFunction": Opaque, "RegisterEventHandler": Handler,
                           "TimerAction": Timer},
        "launch.event_handlers": {"OnProcessExit": Handler},
        "launch_ros": {}, "launch_ros.actions": {"Node": Node, "PushRosNamespace": Push},
        "my_robot": {}, "my_robot.tools": {"choose": answers.choose, "step": answers.step},
    }
    stand_ins = {}
    for name, held in modules.items():
        stand_ins[name] = types.ModuleType(name)
        stand_ins[name].__dict__.update(held, __path__=[])
    scope = {"__name__": "launch_file"}
    with mock.patch.dict(sys.modules, stand_ins), mock.patch.object(sys, "meta_path", [answers, *sys.meta_path]):
        sys.modules.pop(OPTIONAL, None)
        with contextlib.suppress(Exception):
            exec(code, scope)
            return starts_twice(scope["generate_launch_description"]())
    return None


def runs(source, most=3000):
    """{whether two nodes of one name are started} over every path of *source* that gives a description."""
    code = compile(source, "robot.launch.py", "exec", dont_inherit=True)
    found, waiting, count = set(), [()], 0
    while waiting:
        given = waiting.pop()
        count += 1
        assert count <= most, "too many paths for a test program"
        answers = Answers(given)
        found.add(run(code, answers))
        for at in range(len(given), len(answers.choices)):
            taken = [*given, *[0] * (at - len(given))]
            waiting += [(*taken, other) for other in range(1, answers.choices[at])]
    return found - {None}


ERRORS = ("OSError", "ValueError", "KeyError")


class RandomProgram:
    """A launch description built through random branches, loops and exceptions; the same one for the same seed.

    Each step() may fail with every exception that a handler here can take, so few handlers stay out of reach.
    """

    def __init__(self, seed, groups=False):
        self.random = random.Random(seed)
        self.groups = groups      # with except*
        self.nodes = self.asked = self.loops = 0
        self.flags = self.random.choice((("flag", "not flag"), ("flag == 1", "flag != 1")))
        lines = ["nodes = []", "first = second = None", "flag = choose()", *self.block(3, False, False)]
        lines.append("return LaunchDescription(" + self.random.choice(
            ("nodes", "nodes + [first]", "nodes + [first, second]", "[*nodes, second]")) + ")")
        self.source = written("def generate_launch_description():\n" + "".join(f"    {line}\n" for line in lines))

    def driver(self):
        self.nodes += 1
        return "DRIVER"

    def condition(self):
        if self.random.random() < 0.4:
            return self.random.choice(self.flags)
        self.asked += 1
        return "choose()"

    def node(self):
        kind = self.random.random()
        if kind < 0.15:
            return f"({self.driver()} if {self.condition()} else {self.driver()})"
        if kind < 0.2:
            return f"({self.driver()} if {self.condition()} else GroupAction([]))"
        if kind < 0.25:
            return f"({self.condition()} and {self.driver()} or {self.driver()})"
        return self.driver()

    def simple(self, inner):
        """One statement. *inner*: neither `return` nor `break` may stand here."""
        kind = self.random.random()
        if kind < 0.32:
            return self.random.choice(("nodes.append({})", "nodes += [{}]", "nodes.extend([{}])",
                                       "nodes.insert(0, {})", "nodes = nodes + [{}]",
                                       "nodes += [{} for _ in range(2)]")).format(self.node())
        if kind < 0.5:
            return f"{self.random.choice(('first', 'second'))} = {self.node()}"
        if kind < 0.6:
            return f"nodes.append({self.random.choice(('first', 'second'))})"
        if kind < 0.8:
            self.asked += 1
            return f"step({', '.join(ERRORS)}, RuntimeError)"
        if kind < 0.84:
            return f"raise {self.random.choice(ERRORS)}()"
        if kind < 0.94:
            return self.random.choice(("nodes.clear()", "nodes = [GroupAction([])]", "first = None", "second = None"))
        return "pass" if inner else "return LaunchDescription(nodes + [first, second])"

    def block(self, depth, loop, inner, most=3):
        return [line for _ in range(self.random.randint(1, most)) for line in self.statement(depth, loop, inner)]

    def under(self, head, *given):
        return [head, *("    " + line for line in self.block(*given))]

    def statement(self, depth, loop, inner):
        kind = self.random.random()
        if not depth or kind < 0.5:
            if loop and not inner and self.random.random() < 0.05:
                return [self.random.choice(("break", "continue"))]
            return [self.simple(inner)]
        given = (depth - 1, loop, inner)
        if kind < 0.8:
            group = self.groups and self.random.random() < 0.5
            found = self.under("try:", *given)
            for caught in self.random.sample((*ERRORS, "LookupError", "Exception", "(OSError, ValueError)"),
                                             self.random.randint(1, 2)):
                found += self.under(f"except{'*' * group} {caught}:", depth - 1, loop, inner or group)
            if self.random.random() < 0.25:
                found += self.under("else:", *given)
            return found + (self.under("finally:", 0, False, True, 2) if self.random.random() < 0.2 else [])
        if kind < 0.88:
            found = self.under(f"if {self.condition()}:", *given)
            return found + (self.under("else:", *given) if self.random.random() < 0.5 else [])
        if kind < 0.93:
            self.asked += 1
            self.loops += 1
            turns = self.random.choice(("(1, 2)", "range(2)", "range(choose(3))"))
            return self.under(f"for turn{self.loops} in {turns}:", depth - 1, True, inner, 2)
        if kind < 0.96:
            return self.under(f"with suppress({self.random.choice(ERRORS)}):", *given)
        self.asked += 1
        cases = [self.under(f"case {case}:", *given, 2) for case in ("0", "1", "_")[:self.random.randint(1, 3)]]
        subject = self.random.choice(("flag", "choose(3)"))
        return [f"match {subject}:", *("    " + line for case in cases for line in case)]
