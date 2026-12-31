"""Run the waypoint example of references/navigation.md.

The example is taken out of the document unchanged. `mission` models what the waypoint follower
answers (nav2_waypoint_follower/src/waypoint_follower.cpp and nav2_msgs/action/FollowWaypoints
at 1.1.20, 1.3.14, 1.4.2 and 1.5.4); the ROS graph is a stub (tests/stubs_nav2_clients.py).
"""

import array
import enum
import types

import pytest
import yaml

from tests import stubs_nav2_clients as stubs
from tests.doc_fences import fences
from tests.stubs_nav2_clients import GoalHandle, GoalStatus, result

NAV2_DISTROS = ('humble', 'jazzy', 'kilted', 'lyrical')
SUCCEEDED, ABORTED, CANCELED = (
    GoalStatus.STATUS_SUCCEEDED, GoalStatus.STATUS_ABORTED, GoalStatus.STATUS_CANCELED)


def missed_list(distro, indices):
    if distro == 'humble':
        return array.array('i', indices)  # rclpy reads int32[] as array.array
    field = 'index' if distro == 'jazzy' else 'waypoint_index'
    return [types.SimpleNamespace(**{field: index, 'error_code': 0}) for index in indices]


def mission(distro, reached, stop_on_failure):
    """The answer of the waypoint follower when the waypoints are reached as listed."""
    missed = []
    for index, ok in enumerate(reached):
        if not ok:
            missed.append(index)
            if stop_on_failure:
                return result(ABORTED, missed_waypoints=missed_list(distro, missed))
    return result(SUCCEEDED, missed_waypoints=missed_list(distro, missed))


class TaskResult(enum.Enum):
    UNKNOWN = 0
    SUCCEEDED = 1
    CANCELED = 2
    FAILED = 3


class BasicNavigator(stubs.Node):
    """The methods for waypoints as robot_navigator.py 1.1.20 has them."""

    new_client = None  # World sets it

    def __init__(self):
        super().__init__()
        self.result_future = self.status = None
        self.follow_waypoints_client = self.new_client(self, None, 'follow_waypoints')

    def waitUntilNav2Active(self):
        pass

    def followWaypoints(self, poses):
        future = self.follow_waypoints_client.send_goal_async(types.SimpleNamespace(poses=poses))
        if not future.result().accepted:
            return False
        self.result_future = future.result().get_result_async()
        return True

    def isTaskComplete(self):
        if self.result_future:
            self.status = self.result_future.result().status
        return True

    def getFeedback(self):
        return None

    def getResult(self):
        return {SUCCEEDED: TaskResult.SUCCEEDED, ABORTED: TaskResult.FAILED,
                CANCELED: TaskResult.CANCELED}.get(self.status, TaskResult.UNKNOWN)


class World:
    """The example with a server that answers when the example spins."""

    def __init__(self, monkeypatch, answers=(), events=()):
        found = [f for f in fences('python', files=['navigation.md']) if 'BasicNavigator' in f.code]
        assert len(found) == 1, 'navigation.md must contain one waypoint example'
        self.events = list(events)  # what happens during each spin, in order
        self.spins = []
        self.answers = list(answers)
        self.client = None
        monkeypatch.setattr(BasicNavigator, 'new_client', self.new_client)
        self.names = stubs.load(
            found[0],
            rclpy__action={'ActionClient': self.new_client},
            rclpy={'init': lambda: None, 'shutdown': lambda: None, 'ok': lambda: True,
                   'spin_until_future_complete': self.spin},
            nav2_simple_commander__robot_navigator={
                'BasicNavigator': BasicNavigator, 'TaskResult': TaskResult})

    def new_client(self, node, action, name):
        assert name == 'follow_waypoints'
        self.client = stubs.ActionClient(node, action, name)
        self.client.answers = self.answers
        return self.client

    def spin(self, node, future, timeout_sec=None):
        assert timeout_sec, 'a spin without a limit never ends when Nav2 is gone'
        self.spins.append(timeout_sec)
        if self.events and not future.done():
            self.events.pop(0)()

    def follow(self, waypoints=('a', 'b', 'c'), ready=True):
        node = stubs.Node()
        self.new_client(node, None, 'follow_waypoints').ready = ready
        return self.names['follow_waypoints'](node, self.client, list(waypoints), 60.0)


def finished(answer):
    handle = GoalHandle()
    handle.finished.set_result(answer)
    return handle


def configured_stop_on_failure():
    blocks = [yaml.safe_load(f.code) for f in fences('yaml', files=['navigation.md'])]
    found = [b['waypoint_follower'] for b in blocks if isinstance(b, dict) and 'waypoint_follower' in b]
    assert len(found) == 1
    return found[0]['ros__parameters']['stop_on_failure']


@pytest.mark.parametrize('distro', NAV2_DISTROS)
def test_the_example_names_a_waypoint_that_was_missed(monkeypatch, capsys, distro):
    """With the parameters of the document the action succeeds although waypoint 1 was missed."""
    answer = mission(distro, [True, False, True], configured_stop_on_failure())
    assert answer.status == SUCCEEDED
    World(monkeypatch, [finished(answer)]).names['main']()
    printed = capsys.readouterr().out
    assert 'not completed' in printed and '[1]' in printed


@pytest.mark.parametrize('distro', NAV2_DISTROS)
def test_the_example_reports_a_complete_mission(monkeypatch, capsys, distro):
    World(monkeypatch, [finished(mission(distro, [True] * 3, False))]).names['main']()
    assert 'not completed' not in capsys.readouterr().out


def test_the_example_does_not_take_a_rejected_goal_for_a_mission(monkeypatch, capsys):
    World(monkeypatch, [GoalHandle(accepted=False)]).names['main']()
    assert 'not completed: rejected' in capsys.readouterr().out


@pytest.mark.parametrize('distro', NAV2_DISTROS)
@pytest.mark.parametrize('reached, stop, expected', [
    ([True, True, True], False, ('completed', [])),
    ([False, True, False], False, ('partial', [0, 2])),
    ([True, False, True], True, ('aborted', [1])),
])
def test_outcomes_of_the_server(monkeypatch, distro, reached, stop, expected):
    assert World(monkeypatch, [finished(mission(distro, reached, stop))]).follow() == expected


@pytest.mark.parametrize('status, expected', [
    (CANCELED, 'canceled'), (GoalStatus.STATUS_UNKNOWN, 'unknown')])
def test_an_empty_list_alone_is_not_a_complete_mission(monkeypatch, status, expected):
    answer = result(status, missed_waypoints=missed_list('jazzy', []))
    assert World(monkeypatch, [finished(answer)]).follow() == (expected, [])


def test_a_missing_response_is_unknown_and_the_goal_is_sent_once(monkeypatch):
    world = World(monkeypatch)
    assert world.follow() == ('unknown', [])
    assert len(world.client.goals) == 1


def test_a_goal_that_is_accepted_after_the_limit_is_canceled(monkeypatch, capsys):
    world = World(monkeypatch)
    late, refused = GoalHandle(), GoalHandle(accepted=False)
    for handle in (late, refused):
        assert world.follow() == ('unknown', [])
        world.client.futures[-1].set_result(handle)
    assert (late.canceled, refused.canceled) == (1, 0)
    # The program has to stay alive for that answer.
    world = World(monkeypatch)
    world.names['rclpy'].spin = lambda node: world.client.futures[-1].set_result(late)
    world.names['main']()
    assert late.canceled == 2
    assert 'not completed: unknown' in capsys.readouterr().out


def test_a_mission_over_the_time_limit_is_canceled(monkeypatch):
    handle = GoalHandle()
    canceled = result(CANCELED, missed_waypoints=[])
    world = World(monkeypatch, [handle], [lambda: None, lambda: handle.finished.set_result(canceled)])
    assert world.follow() == ('canceled', [])
    assert handle.canceled == 1


def test_a_mission_without_any_result_is_unknown(monkeypatch):
    handle = GoalHandle()
    assert World(monkeypatch, [handle]).follow() == ('unknown', [])
    assert handle.canceled == 1


def test_no_server_and_no_waypoints(monkeypatch):
    world = World(monkeypatch)
    assert world.follow(ready=False) == ('no server', [])
    assert world.client.goals == []
    with pytest.raises(ValueError):
        world.follow([])
    assert world.client.goals == []
