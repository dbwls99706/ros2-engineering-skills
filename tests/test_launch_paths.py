"""Nodes of one name on the paths of a launch file: launch_validator.py against launch files that really run.

tests/launch_model.py runs every path of a program and says whether two nodes
answer to one name. That, and not what the validator happens to say, is what
the verdicts below are held against.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import launch_validator  # noqa: E402
from scripts import skill_workspace_hook  # noqa: E402
from tests.launch_model import RandomProgram, runs, written  # noqa: E402
from tests.test_workspace_checks import make_package  # noqa: E402
from tests.timing import cpu_clock  # noqa: E402

ALWAYS, SOMETIMES, NEVER = {True}, {True, False}, {False}


def described(body, result="LaunchDescription(nodes)"):
    lines = "".join(f"    {line}\n" if line else "\n" for line in body.strip("\n").splitlines())
    return f"def generate_launch_description():\n{lines}    return {result}\n"


def verdict(tmp_path, source):
    """The most severe finding about nodes of one name: 'error', 'warning' or None."""
    path = tmp_path / "robot.launch.py"
    path.write_text(source, encoding="utf-8")
    found = [issue.severity for issue in launch_validator.validate_file(str(path)) if "Duplicate" in issue.message]
    return min(found, default=None)  # 'error' comes before 'warning'


# label, body of generate_launch_description, what runs, verdict
TRY = [
    ("replaced in one variable", """
try:
    import real_driver
    node = DRIVER
except ImportError:
    node = DRIVER
nodes = [node]
""", NEVER, "warning"),
    ("replaced after it is made", """
try:
    node = DRIVER
    step(OSError)
except OSError:
    node = DRIVER
nodes = [node]
""", NEVER, "warning"),
    ("a list replaced", """
try:
    step(OSError)
    nodes = [CAMERA, DRIVER]
except OSError:
    nodes = [DRIVER]
""", NEVER, "warning"),
    ("a default replaced in the body", """
node = DRIVER
try:
    step(OSError)
    node = DRIVER
except OSError:
    pass
nodes = [node]
""", NEVER, "warning"),
    ("a default replaced in the handler", """
nodes = [DRIVER]
try:
    step(OSError)
except OSError:
    nodes = [DRIVER]
""", NEVER, "warning"),
    ("added after what may fail", """
nodes = []
try:
    step(OSError)
    nodes.append(DRIVER)
except OSError:
    nodes.append(DRIVER)
""", NEVER, "warning"),
    ("nothing but the nodes can fail", """
nodes = []
try:
    nodes.append(DRIVER)
except TypeError:
    nodes.append(DRIVER)
""", NEVER, "warning"),
    ("the node is made with a value that may fail", """
nodes = []
try:
    nodes.append(Node(package='robot', executable='x', name='driver', output='screen', parameters=[step(OSError)]))
except OSError:
    nodes.append(DRIVER)
""", NEVER, "warning"),
    ("added before a certain failure", """
nodes = []
try:
    nodes.append(DRIVER)
    raise ValueError()
except ValueError:
    nodes.append(DRIVER)
""", ALWAYS, "error"),
    ("added before what may fail", """
nodes = []
try:
    nodes.append(DRIVER)
    step(ValueError)
except ValueError:
    nodes.append(DRIVER)
""", SOMETIMES, "error"),
    ("added in a variable before what may fail", """
nodes = []
try:
    node = DRIVER
    nodes.append(node)
    step(ValueError)
except ValueError:
    node = DRIVER
    nodes.append(node)
""", SOMETIMES, "error"),
    ("added between two that may fail", """
nodes = []
try:
    step(OSError)
    nodes.append(DRIVER)
    step(OSError)
except OSError:
    nodes.append(DRIVER)
""", SOMETIMES, "warning"),
    ("the handler empties the list", """
nodes = [CAMERA]
try:
    nodes.append(DRIVER)
    step(OSError)
except OSError:
    nodes.clear()
    nodes.append(DRIVER)
""", NEVER, "warning"),
    ("the handler starts a new list", """
nodes = []
try:
    nodes += [DRIVER]
    step(OSError)
except OSError:
    nodes = [CAMERA]
    nodes += [DRIVER]
""", NEVER, "warning"),
    ("in two variables that are both used", """
first = second = None
try:
    first = DRIVER
    step(OSError)
except OSError:
    second = DRIVER
nodes = [node for node in (first, second) if node]
""", SOMETIMES, "error"),
    ("in the handler and in else", """
nodes = []
try:
    step(OSError)
except OSError:
    nodes.append(DRIVER)
else:
    nodes.append(DRIVER)
""", NEVER, "warning"),
    ("in the body and in else", """
nodes = []
try:
    nodes.append(DRIVER)
    step(OSError)
except OSError:
    pass
else:
    nodes.append(DRIVER)
""", SOMETIMES, "error"),
    ("in two handlers", """
nodes = []
try:
    step(OSError, ValueError)
except OSError:
    nodes.append(DRIVER)
except ValueError:
    nodes.append(DRIVER)
""", NEVER, "warning"),
    ("twice in the body", """
nodes = []
try:
    step(OSError)
    nodes.append(DRIVER)
    nodes.append(DRIVER)
except OSError:
    pass
""", SOMETIMES, "error"),
    ("twice in the handler", """
nodes = []
try:
    step(OSError)
except OSError:
    nodes.append(DRIVER)
    nodes.append(DRIVER)
""", SOMETIMES, "error"),
    ("in the body and in finally", """
nodes = []
try:
    nodes.append(DRIVER)
finally:
    nodes.append(DRIVER)
""", ALWAYS, "error"),
    ("in the handler and in finally", """
nodes = []
try:
    step(OSError)
except OSError:
    nodes.append(DRIVER)
finally:
    nodes.append(DRIVER)
""", SOMETIMES, "error"),
    ("replaced, and one more in finally", """
extra = None
try:
    step(OSError)
    node = DRIVER
except OSError:
    node = DRIVER
finally:
    extra = DRIVER
nodes = [node, extra]
""", ALWAYS, "error"),
    ("in the handler and after the try", """
nodes = []
try:
    step(OSError)
except OSError:
    nodes.append(DRIVER)
nodes.append(DRIVER)
""", SOMETIMES, "error"),
    ("in the body and after the try", """
nodes = []
try:
    step(OSError)
    nodes.append(DRIVER)
except OSError:
    pass
nodes.append(DRIVER)
""", SOMETIMES, "error"),
    ("the handler gives up", """
nodes = []
try:
    nodes.append(DRIVER)
    step(OSError)
except OSError as error:
    nodes.append(DRIVER)
    raise RuntimeError('no driver') from error
""", NEVER, "warning"),
    ("a certain failure that no handler takes", """
nodes = []
try:
    step(OSError)
    nodes.append(DRIVER)
    raise KeyError()
except OSError:
    nodes.append(DRIVER)
except LookupError:
    pass
""", NEVER, "warning"),
    ("a certain failure of a base class", """
nodes = []
try:
    nodes.append(DRIVER)
    raise KeyError('driver')
except LookupError:
    nodes.append(DRIVER)
""", ALWAYS, "error"),
    ("an inner handler and an outer one", """
nodes = []
try:
    try:
        step(OSError)
        nodes.append(DRIVER)
    except OSError:
        step(ValueError)
        nodes.append(DRIVER)
except ValueError:
    nodes.append(DRIVER)
""", NEVER, "warning"),
    ("an inner finally and an outer handler", """
nodes = []
try:
    try:
        step(OSError)
    finally:
        nodes.append(DRIVER)
except OSError:
    nodes.append(DRIVER)
""", SOMETIMES, "error"),
    ("added in a loop that goes on after a failure", """
nodes = []
for attempt in range(2):
    try:
        step(OSError)
        nodes.append(DRIVER)
        break
    except OSError:
        continue
else:
    nodes.append(DRIVER)
""", NEVER, "warning"),
    ("each turn of a loop may fail or not", """
nodes = []
for part in ('front', 'rear'):
    try:
        step(OSError)
        nodes.append(DRIVER)
    except OSError:
        nodes.append(DRIVER)
""", ALWAYS, "error"),
    ("each turn of a loop over names that are not known", """
nodes = []
for part in choose(3) * ['x']:
    try:
        step(OSError)
        nodes.append(DRIVER)
    except OSError:
        nodes.append(DRIVER)
""", SOMETIMES, "warning"),
    ("returned from the body and the handler", """
nodes = []
try:
    step(OSError)
    return LaunchDescription([DRIVER])
except OSError:
    return LaunchDescription([DRIVER])
""", NEVER, "warning"),
    ("in groups", """
nodes = []
try:
    step(OSError)
    nodes.append(GroupAction([PushRosNamespace('robot'), DRIVER]))
except OSError:
    nodes.append(GroupAction([PushRosNamespace('robot'), DRIVER]))
""", NEVER, "warning"),
    ("in groups before what may fail", """
nodes = []
try:
    nodes.append(GroupAction([PushRosNamespace('robot'), DRIVER]))
    step(OSError)
except OSError:
    nodes.append(GroupAction([PushRosNamespace('robot'), DRIVER]))
""", SOMETIMES, "warning"),
    ("in groups of two namespaces", """
nodes = []
try:
    nodes.append(GroupAction([PushRosNamespace('front'), DRIVER]))
    step(OSError)
except OSError:
    nodes.append(GroupAction([PushRosNamespace('rear'), DRIVER]))
""", NEVER, None),
    ("in a timer", """
nodes = []
try:
    step(OSError)
    nodes.append(TimerAction(period=1.0, actions=[DRIVER]))
except OSError:
    nodes.append(TimerAction(period=2.0, actions=[DRIVER]))
""", NEVER, "warning"),
]

# `except*`: every handler that fits a part of the group runs.
GROUPS = [
    ("two handlers of a group", """
nodes = []
try:
    step(OSError, ValueError)
except* OSError:
    nodes.append(DRIVER)
except* ValueError:
    nodes.append(DRIVER)
""", SOMETIMES, "warning"),
    ("two handlers of a group that is raised for certain", """
nodes = []
try:
    raise ExceptionGroup('two', [OSError(), ValueError()])
except* OSError:
    nodes.append(DRIVER)
except* ValueError:
    nodes.append(DRIVER)
""", ALWAYS, "error"),
    ("two handlers and one error", """
nodes = []
try:
    raise FileNotFoundError('driver')
except* OSError:
    nodes.append(DRIVER)
except* ValueError:
    nodes.append(DRIVER)
""", NEVER, "warning"),
    ("the handlers replace the node", """
try:
    step(OSError, ValueError)
    node = DRIVER
except* OSError:
    node = DRIVER
except* ValueError:
    node = DRIVER
nodes = [node]
""", NEVER, "warning"),
    ("a group is not one of the errors in it", """
nodes = []
try:
    try:
        nodes.append(DRIVER)
        raise ExceptionGroup('two', [OSError()])
    except OSError:
        nodes.append(DRIVER)
except* OSError:
    pass
""", NEVER, "warning"),
    ("added before the group, and in a handler", """
nodes = []
try:
    nodes.append(DRIVER)
    step(OSError, ValueError)
except* OSError:
    nodes.append(DRIVER)
except* ValueError:
    pass
""", SOMETIMES, "error"),
    ("in a handler and in finally", """
nodes = []
try:
    step(OSError)
except* OSError:
    nodes.append(DRIVER)
finally:
    nodes.append(DRIVER)
""", SOMETIMES, "error"),
]

BRANCHES = [
    ("a conditional expression", "nodes = [DRIVER if choose() else DRIVER]", NEVER, "warning"),
    ("a conditional expression in a variable", """
node = DRIVER if choose() else DRIVER
nodes = [node]
""", NEVER, "warning"),
    ("one of two variables", """
first = DRIVER
second = DRIVER
nodes = [first if choose() else second]
""", NEVER, "warning"),
    ("one in another", "nodes = [DRIVER if choose() else CAMERA if choose() else DRIVER]", NEVER, "warning"),
    ("three nodes in one another", "nodes = [DRIVER if choose() else DRIVER if choose() else DRIVER]",
     NEVER, "warning"),
    ("lists", "nodes = [CAMERA] + ([DRIVER] if choose() else [DRIVER])", NEVER, "warning"),
    ("a list in a variable", "nodes = [DRIVER] if choose() else [DRIVER]", NEVER, "warning"),
    ("a list taken apart", "nodes = [CAMERA, *([DRIVER] if choose() else [DRIVER])]", NEVER, "warning"),
    ("groups", """
nodes = [GroupAction([DRIVER]) if choose() else GroupAction([DRIVER])]
""", NEVER, "warning"),
    ("groups of one namespace", """
nodes = [GroupAction([PushRosNamespace('robot'), DRIVER]) if choose() else
         GroupAction([PushRosNamespace('robot'), DRIVER])]
""", NEVER, "warning"),
    ("groups of two namespaces", """
nodes = [GroupAction([PushRosNamespace('front'), DRIVER]) if choose() else
         GroupAction([PushRosNamespace('rear'), DRIVER])]
""", NEVER, None),
    ("variables in groups of two namespaces", """
first = DRIVER
second = DRIVER
front = GroupAction([PushRosNamespace('front'), first])
rear = GroupAction([PushRosNamespace('rear'), second])
nodes = [front if choose() else rear]
""", NEVER, None),
    ("in a group that pushes a namespace", """
nodes = [GroupAction([PushRosNamespace('robot'), DRIVER if choose() else DRIVER])]
""", NEVER, "warning"),
    ("in a timer", """
nodes = [TimerAction(period=1.0, actions=[DRIVER if choose() else DRIVER])]
""", NEVER, "warning"),
    ("add_action", """
ld = LaunchDescription()
ld.add_action(DRIVER if choose() else DRIVER)
return ld
""", NEVER, "warning"),
    ("two descriptions", """
return LaunchDescription([DRIVER]) if choose() else LaunchDescription([DRIVER])
""", NEVER, "warning"),
    ("two of one name in one arm", "nodes = [DRIVER, DRIVER] if choose() else [CAMERA]", SOMETIMES, "error"),
    ("two variables in one arm", """
first = DRIVER
second = DRIVER
nodes = [first, second] if choose() else []
""", SOMETIMES, "error"),
    ("two variables in one arm below a namespace", """
first = DRIVER
second = DRIVER
nodes = [GroupAction([PushRosNamespace('robot'), *([first, second] if choose() else [])])]
""", SOMETIMES, "error"),
    ("two variables in both arms", """
first = DRIVER
second = DRIVER
nodes = [first, second] if choose() else [second, first]
""", ALWAYS, "error"),
    ("one in an arm and one that is always there", "nodes = [DRIVER, DRIVER if choose() else CAMERA]",
     SOMETIMES, "error"),
    ("one in each arm and one that is always there", "nodes = [DRIVER, DRIVER if choose() else DRIVER]",
     ALWAYS, "error"),
    ("two expressions that ask the same", """
simulated = choose()
nodes = [node for node in (DRIVER if simulated else None, DRIVER if simulated else None) if node]
""", SOMETIMES, "error"),
    ("two expressions that ask the opposite", """
simulated = choose()
nodes = [node for node in (DRIVER if simulated else None, None if simulated else DRIVER) if node]
""", NEVER, "warning"),
    ("two expressions that ask the opposite in other words", """
mode = choose()
nodes = [node for node in (DRIVER if mode == 1 else None, DRIVER if mode != 1 else None) if node]
""", NEVER, "warning"),
    ("the answer changes between two expressions", """
simulated = choose()
first = DRIVER if simulated else None
simulated = choose()
second = None if simulated else DRIVER
nodes = [node for node in (first, second) if node]
""", SOMETIMES, "warning"),
    ("two expressions that ask something else", """
nodes = [node for node in (DRIVER if choose() else None, DRIVER if choose() else None) if node]
""", SOMETIMES, "warning"),
    ("a node or another one", "nodes = [choose() and DRIVER or DRIVER]", NEVER, "warning"),
    ("one item of a table", "nodes = [{0: DRIVER, 1: DRIVER}[choose()]]", NEVER, "warning"),
    ("match", """
nodes = []
match choose(3):
    case 0:
        nodes.append(DRIVER)
    case 1:
        nodes.append(DRIVER)
    case _:
        pass
""", NEVER, "warning"),
    ("match, and one that is always there", """
nodes = []
match choose():
    case 0:
        nodes.append(DRIVER)
nodes.append(DRIVER)
""", SOMETIMES, "error"),
    ("if and else", """
nodes = []
if choose():
    nodes.append(DRIVER)
else:
    nodes.append(DRIVER)
""", NEVER, "warning"),
    ("if, and one that is always there", """
nodes = [DRIVER]
if choose():
    nodes.append(DRIVER)
""", SOMETIMES, "warning"),
    ("a variable that is set twice", """
node = DRIVER
node = DRIVER
nodes = [node]
""", NEVER, "warning"),
    ("a variable that is set and used twice", """
nodes = []
node = DRIVER
nodes.append(node)
node = DRIVER
nodes.append(node)
""", ALWAYS, "error"),
    ("the entry of a table that is set twice", """
table = {}
table['driver'] = DRIVER
table['camera'] = CAMERA
table['driver'] = DRIVER
nodes = list(table.values())
""", NEVER, "warning"),
    ("a loop that keeps the last one", """
for part in ('front', 'rear'):
    node = DRIVER if choose() else DRIVER
nodes = [node]
""", NEVER, "warning"),
    ("a loop that keeps each one", """
nodes = []
for part in ('front', 'rear'):
    nodes.append(DRIVER if choose() else DRIVER)
""", ALWAYS, "error"),
]


def cases(*tables):
    for label, body, starts, said in (row for table in tables for row in table):
        yield pytest.param(written(described(body)), starts, said, id=label)


@pytest.mark.parametrize("source, starts, said", list(cases(
    TRY, BRANCHES, GROUPS if sys.version_info >= (3, 11) else ())))
def test_the_verdict_is_that_of_the_paths_that_can_run(tmp_path, source, starts, said):
    assert runs(source) == starts
    assert verdict(tmp_path, source) == said


MAKE = """def make():
    return DRIVER


"""

# label, the functions around, body of generate_launch_description, what runs, verdict
CALLS = [
    ("two calls in one list", MAKE, "nodes = [make(), make()]", ALWAYS, "error"),
    ("two variables", MAKE, "first = make()\nsecond = make()\nnodes = [first, second]", ALWAYS, "error"),
    ("two appends", MAKE, "nodes = []\nnodes.append(make())\nnodes.append(make())", ALWAYS, "error"),
    ("two groups that push nothing", MAKE, "nodes = [GroupAction([make()]), GroupAction([make()])]", ALWAYS, "error"),
    ("the node in a variable of the function", """def make():
    node = DRIVER
    return node


""", "nodes = [make(), CAMERA, make()]", ALWAYS, "error"),
    ("an argument that is not the name", """def make(rate):
    return Node(package='robot', executable='driver', name='driver', output='screen', parameters=[rate])


""", "nodes = [make(1), make(2)]", ALWAYS, "error"),
    ("one call", MAKE, "nodes = [make(), CAMERA]", NEVER, None),
    ("one node in two places", MAKE, "node = make()\nnodes = [node, node]", NEVER, None),
    ("one result is not used", MAKE, "spare = make()\nnodes = [make()]", NEVER, None),
    ("one result is dropped", MAKE, "make()\nnodes = [make()]", NEVER, None),
    ("one result takes the place of the other", MAKE, "node = make()\nnode = make()\nnodes = [node]", NEVER, None),
    ("a list that is emptied between", MAKE, "nodes = [make()]\nnodes.clear()\nnodes.append(make())", NEVER, None),
    ("a conditional expression", MAKE, "nodes = [make() if choose() else make()]", NEVER, None),
    ("or", MAKE, "nodes = [make() or make()]", NEVER, None),
    ("and", MAKE, "nodes = [make() and make()]", NEVER, None),
    ("if and else", MAKE, "nodes = []\nif choose():\n    nodes.append(make())\nelse:\n    nodes.append(make())",
     NEVER, None),
    ("a fallback", MAKE, """
try:
    step(OSError)
    node = make()
except OSError:
    node = make()
nodes = [node]
""", NEVER, None),
    ("groups with namespaces", MAKE, """nodes = [
    GroupAction([PushRosNamespace('left'), make()]), GroupAction([PushRosNamespace('right'), make()])]""", NEVER, None),
    ("a push between the calls", MAKE, "nodes = [make(), PushRosNamespace('right'), make()]", NEVER, None),
    ("a function that gives the node a namespace", MAKE + """def below(side):
    return GroupAction([PushRosNamespace(side), make()])


""", "nodes = [below('left'), below('right')]", NEVER, None),
    ("a namespace as argument", """def make(side):
    return Node(package='robot', executable='driver', name='driver', output='screen', namespace=side)


""", "nodes = [make('left'), make('right')]", NEVER, None),
    ("a name as argument", """def make(name):
    return Node(package='robot', executable='driver', name=name, output='screen')


""", "nodes = [make('left'), make('right')]", NEVER, None),
    ("started again after its end", MAKE,
     "nodes = [make(), RegisterEventHandler(OnProcessExit(on_exit=[make()]))]", NEVER, None),
    ("a function that returns a node or nothing", """def make():
    if choose():
        return None
    return DRIVER


""", "nodes = [one for one in (make(), make()) if one]", SOMETIMES, None),
    ("a decorated function", """def only_one(function):
    made = []
    def give():
        if not made:
            made.append(function())
        return made[0]
    return give


@only_one
""" + MAKE, "nodes = [make(), make()]", NEVER, None),
    ("a function that is defined again", MAKE + """def make():
    return CAMERA


""", "nodes = [DRIVER, make()]", NEVER, "warning"),
    # Two nodes of one name do start here, and the check says nothing: it does not count what one place builds.
    ("a function that is called in a loop", MAKE, "nodes = [make() for _ in range(2)]", ALWAYS, None),
    ("a node in a loop", "", "nodes = []\nfor _ in range(2):\n    nodes.append(DRIVER)", ALWAYS, None),
    ("later, by a timer", MAKE, "nodes = [make(), TimerAction(period=1.0, actions=[make()])]", ALWAYS, None),
]

FUNCTIONS = [
    ("a fallback in a function", """def make():
    try:
        import real_driver
        return DRIVER
    except ImportError:
        return DRIVER


""", "nodes = [make()]", NEVER, "warning"),
    ("a fallback in a function after a node is added", """def make():
    found = []
    try:
        found.append(DRIVER)
        step(OSError)
    except OSError:
        pass
    found.append(DRIVER)
    return found


""", "nodes = make()", ALWAYS, "error"),
    ("a conditional expression in an OpaqueFunction", """def setup(context):
    return [DRIVER if choose() else DRIVER]


""", "nodes = [OpaqueFunction(function=setup)]", NEVER, "warning"),
    ("two nodes in an OpaqueFunction", """def setup(context):
    return [DRIVER, CAMERA, DRIVER]


""", "nodes = [OpaqueFunction(function=setup)]", ALWAYS, "error"),
    ("two functions", MAKE + """def also():
    return DRIVER


""", "nodes = [make(), also()]", ALWAYS, "warning"),
    ("one of two functions", MAKE + """def also():
    return DRIVER


""", "nodes = [make() if choose() else also()]", NEVER, "warning"),
    ("one of two functions without a call", """def make():
    return [DRIVER]


def also(context):
    return [DRIVER]


""", "nodes = [OpaqueFunction(function=lambda context: make() if choose() else also(context))]", NEVER, "warning"),
]

HOLDER = "class Holder:\n    pass\n\n\n"
MISSING = "class Missing(ValueError):\n    pass\n\n\n"

STATEMENTS = [
    ("two names at once", "", """
try:
    step(OSError)
    first, second = DRIVER, CAMERA
except OSError:
    first, second = DRIVER, None
nodes = [first, second]
""", NEVER, "warning"),
    ("a list that is taken apart", "",
     "first, *others = [DRIVER if choose() else DRIVER, CAMERA]\nnodes = [first, *others]", NEVER, "warning"),
    ("a name that is deleted", "", "node = DRIVER\ndel node\nnode = DRIVER\nnodes = [node]", NEVER, "warning"),
    ("an entry that is deleted", "", """
table = {'driver': DRIVER, 'camera': CAMERA}
del table['driver']
table['other'] = DRIVER
nodes = list(table.values())
""", NEVER, "warning"),
    ("an entry that is taken out", "", """
table = {'driver': DRIVER, 'camera': CAMERA}
table.pop('driver')
nodes = [*table.values(), DRIVER]
""", NEVER, "warning"),
    ("an entry that moves", "", """
table = {'driver': DRIVER, 'camera': CAMERA}
nodes = [table.pop('driver'), *table.values(), DRIVER]
""", ALWAYS, "error"),
    ("another element is taken out", "", "nodes = [CAMERA, DRIVER]\nnodes.pop(0)\nnodes.append(DRIVER)",
     ALWAYS, "error"),
    ("another element is replaced", "", "nodes = [CAMERA, DRIVER]\nnodes[0] = DRIVER", ALWAYS, "error"),
    ("an attribute that is set twice", HOLDER, """
holder = Holder()
holder.node = DRIVER
holder.node = DRIVER
nodes = [holder.node]
""", NEVER, "warning"),
    ("a name in an expression", "", "nodes = [node := DRIVER if choose() else DRIVER]", NEVER, "warning"),
    ("one of two in each of two turns", "", "nodes = [DRIVER if choose() else DRIVER for _ in range(2)]",
     ALWAYS, "error"),
    ("one of two in each turn of a second loop", "",
     "nodes = [DRIVER if choose() else DRIVER for _ in range(1) for _ in range(2)]", ALWAYS, "error"),
    ("one of two under each key", "",
     "nodes = list({turn: DRIVER if choose() else DRIVER for turn in range(2)}.values())", ALWAYS, "error"),
    ("one of two in the only turn", "", "nodes = [DRIVER if choose() else DRIVER for _ in range(1)]", NEVER, "warning"),
    ("one of two in the only turn that is not left out", "",
     "nodes = [DRIVER if turn else DRIVER for turn in range(2) if turn]", NEVER, "warning"),
    ("one of two in as many turns as it gets", "", "nodes = [DRIVER if choose() else DRIVER for _ in range(choose(3))]",
     SOMETIMES, "warning"),
    ("a name in each arm, and another node", "",
     "nodes = [(node := DRIVER) if choose() else (node := DRIVER), DRIVER]", ALWAYS, "error"),
    ("a condition that is written down", "", "nodes = [DRIVER if False else DRIVER]", NEVER, "warning"),
    ("a loop that is left at once", "", """
nodes = []
while True:
    nodes.append(DRIVER if choose() else DRIVER)
    break
""", NEVER, "warning"),
    ("reads between", "", "nodes = [DRIVER if choose() else DRIVER]\nprint(len(nodes))\nnodes.append(CAMERA)",
     NEVER, "warning"),
    ("raised again", "", """
try:
    step(OSError)
    nodes = [DRIVER]
except OSError:
    nodes = [DRIVER]
    raise
""", NEVER, "warning"),
    ("an exception of the file that another handler takes", MISSING, """
nodes = []
try:
    nodes.append(DRIVER)
    raise Missing()
except OSError:
    nodes.append(DRIVER)
except ValueError:
    pass
""", NEVER, "warning"),
    ("an exception of the file by its base", MISSING, """
nodes = []
try:
    nodes.append(DRIVER)
    raise Missing()
except ValueError:
    nodes.append(DRIVER)
""", ALWAYS, "error"),
    ("a list of the module", "nodes = []\nnodes.append(DRIVER if choose() else DRIVER)\n\n\n", "print(nodes)",
     NEVER, "warning"),
    ("a node of the module and one of the function", "first = DRIVER\n\n\n",
     "second = DRIVER\nnodes = [first, second]", ALWAYS, "error"),
    ("a node of the module and one of two", "first = DRIVER\n\n\n",
     "second = DRIVER if choose() else DRIVER\nnodes = [first, second]", ALWAYS, "error"),
    ("a node of the module and perhaps one", "first = DRIVER if choose() else CAMERA\n\n\n",
     "second = DRIVER if choose() else GroupAction([])\nnodes = [first, second]", SOMETIMES, "warning"),
    ("a node of the module that is not used", "first = None\nfirst = DRIVER\nfirst = CAMERA\n\n\n",
     "second = DRIVER\nnodes = [first, second]", NEVER, "warning"),
    ("a global name", "node = None\n\n\n", """
global node
node = DRIVER
if choose():
    node = CAMERA
nodes = [node, DRIVER]
""", SOMETIMES, "error"),
    ("a name that is declared first", "", """
node: object
if choose(3):
    node = DRIVER
else:
    node = CAMERA
node = DRIVER
nodes = [node]
""", NEVER, "warning"),
    ("in a function without a name", "",
     "nodes = [OpaqueFunction(function=lambda context: [DRIVER if choose() else DRIVER])]", NEVER, "warning"),
    ("the value of a context", "class Given:\n    def __enter__(self):\n        return [CAMERA]\n\n"
     "    def __exit__(self, *error):\n        return None\n\n\n", """
with Given() as nodes:
    node = DRIVER
    node = DRIVER
    nodes.append(node)
""", NEVER, "warning"),
    ("a generator", "def parts():\n    yield DRIVER\n    yield DRIVER\n\n\n", "nodes = list(parts())", ALWAYS, "error"),
]


@pytest.mark.parametrize("functions, body, starts, said", [pytest.param(*row, id=label) for label, *row in (
    *CALLS, *FUNCTIONS, *STATEMENTS)])
def test_what_functions_of_the_file_build(tmp_path, functions, body, starts, said):
    source = written(functions + described(body))
    assert runs(source) == starts
    assert verdict(tmp_path, source) == said


def test_random_programs_are_judged_by_what_they_start(tmp_path):
    """No duplicate that can start stays unsaid, and nearly every verdict is the exact one.

    A real duplicate may still be told as a warning when each pair of nodes
    meets on some paths only, and an error may stay on nodes that no path
    starts together when nothing in the file proves it.
    """
    told: dict = {}
    for seed in range(600):
        program = RandomProgram(seed, groups=sys.version_info >= (3, 11))
        if program.nodes < 2 or program.asked > 6:
            continue
        starts = runs(program.source)
        if starts:
            said = verdict(tmp_path, program.source)
            assert said is not None or True not in starts, program.source
            told.setdefault((True in starts, False in starts), []).append(said)
    always, sometimes, never = (told[key] for key in ((True, False), (True, True), (False, True)))
    assert min(map(len, (always, sometimes, never))) >= 20
    assert always.count("error") >= 0.95 * len(always)
    assert never.count("error") <= 0.12 * len(never)


# ------------------------------------------------------- the report on a workspace

def programs():
    for label, body, _starts, said in (*TRY, *BRANCHES, *(GROUPS if sys.version_info >= (3, 11) else ())):
        yield label, written(described(body)), said
    for label, functions, body, _starts, said in (*CALLS, *FUNCTIONS, *STATEMENTS):
        yield label, written(functions + described(body)), said


def test_the_workspace_report_has_the_errors_and_only_these(tmp_path):
    files, expected = {}, set()
    for index, (_label, source, said) in enumerate(programs()):
        files[f"launch/p{index}.launch.py"] = source
        expected.update({f"demo/launch/p{index}.launch.py"} if said == "error" else ())
    make_package(tmp_path, files=files)
    checks = skill_workspace_hook._modules()[0]
    issues, complete = skill_workspace_hook._launch_issues(
        checks.find_packages(tmp_path), checks, launch_validator)
    assert complete and len(files) > 100
    assert {issue["file"] for issue in issues if "Duplicate" in issue["message"]} == expected
    assert {issue["severity"] for issue in issues} == {"error"}


# ------------------------------------------------------- what the findings say

def found(tmp_path, source):
    path = tmp_path / "robot.launch.py"
    path.write_text(source, encoding="utf-8")
    lines = source.splitlines()
    return [(issue.severity, lines[issue.line - 1].strip(), issue.message.partition(" (")[2])
            for issue in launch_validator.validate_file(str(path)) if "Duplicate" in issue.message]


def test_the_finding_names_the_function_that_builds_the_node(tmp_path):
    body = "first = make()\nspare = make()\nsecond = make()\nthird = make()\nnodes = [first, second, third]"
    source = written(MAKE + described(body))
    line = source.splitlines().index("    first = make()") + 1
    assert found(tmp_path, source) == [
        ("error", "second = make()", f"first defined at line {line}; each call of make() builds this node)")]
    silent = source.replace("second = make()", "second = make()  # noqa")
    assert found(tmp_path, silent) == []


@pytest.mark.parametrize("body, remark", [
    ("nodes = [DRIVER if choose() else DRIVER]",
     "in different branches or return statements; only one of them is built per evaluation)"),
    ("node = DRIVER\nif choose():\n    pass\nnode = DRIVER\nnodes = [node]",
     "only one of them is started: it takes the place of the other one, or they are built on different paths)"),
    ("nodes = [DRIVER if choose() else CAMERA]\nnodes.append(DRIVER if choose() else GroupAction([]))",
     "conditional; collides on the paths of the function that place both)"),
], ids=["branches", "replaced", "some paths"])
def test_the_remark_says_why_it_is_a_warning(tmp_path, body, remark):
    finding, = found(tmp_path, written(described(body)))
    assert finding[0] == "warning" and finding[2].endswith(remark), finding


# ------------------------------------------------------- the time that it takes

def test_a_function_with_too_many_paths_keeps_the_errors_outside_of_its_branches(tmp_path):
    parts = "".join(f"part{n} = DRIVER if choose() else CAMERA\n" for n in range(12))
    parts += "nodes = [" + ", ".join(f"part{n}" for n in range(12)) + "]\n"
    many = parts.replace("DRIVER", "GroupAction([DRIVER])") * 30
    assert verdict(tmp_path, written(described(many))) == "warning"  # it cannot tell
    assert verdict(tmp_path, written(described(many, "LaunchDescription([DRIVER, DRIVER, *nodes])"))) == "error"


@pytest.mark.no_cover
@pytest.mark.parametrize("line, said", [
    ("nodes.append(DRIVER if choose() else DRIVER)", "error"),
    ("try:\n    nodes.append(DRIVER)\n    step(OSError)\nexcept OSError:\n    nodes.append(DRIVER)", None),
    ("try:\n    import real_driver\n    first = DRIVER\nexcept ImportError:\n    first = DRIVER", "warning"),
    ("nodes.append(make())", "error"),
], ids=["expressions", "tries", "replaced", "calls"])
def test_hundreds_of_branches_take_little_time(tmp_path, line, said):
    body = "nodes = []\n" + "\n".join([line] * 400)
    used = cpu_clock()
    result = verdict(tmp_path, written(MAKE + described(body)))
    assert used() < 6  # the workspace report has eight seconds for all files
    assert result is not None and said in (None, result)
