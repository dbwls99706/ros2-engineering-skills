"""Run the fleet adapter and the task allocator of references/multi-robot.md.

Both classes are taken out of the document unchanged. The node, the action client, the messages
and tf2 are stubs (tests/stubs_nav2_clients.py). Every answer of Nav2 is a future that the test
finishes, so a late answer is late in every run.
"""

import math
import re

import pytest

from tests import stubs_nav2_clients as stubs
from tests.doc_fences import fences, join_continuations
from tests.stubs_nav2_clients import GoalHandle, GoalStatus, RobotMode, result

SUCCEEDED, ABORTED, CANCELED = (
    GoalStatus.STATUS_SUCCEEDED, GoalStatus.STATUS_ABORTED, GoalStatus.STATUS_CANCELED)
IDLE, MOVING, ERROR = RobotMode.MODE_IDLE, RobotMode.MODE_MOVING, RobotMode.MODE_ADAPTER_ERROR


def example(class_name, robots, monkeypatch):
    found = [f for f in fences('python', files=['multi-robot.md']) if 'class %s(' % class_name in f.code]
    assert len(found) == 1, 'multi-robot.md must contain one %s example' % class_name
    monkeypatch.setattr(stubs.Node, 'parameters', {'robot_names': list(robots)})
    return stubs.load(found[0])[class_name]()


def place(node, robot, x, y, stamp=None, frame='map', yaw=0.0):
    """Give the node a position of the robot, by TF and by amcl_pose if it listens to that."""
    stamp = node.now if stamp is None else stamp
    z, w = math.sin(yaw / 2), math.cos(yaw / 2)
    if hasattr(node, 'tf_buffer'):
        node.tf_buffer.put(frame, robot + '/base_link', x, y, stamp, z, w)
    callback = node.subscriptions.get('/%s/amcl_pose' % robot)
    if callback:
        message = stubs.Message()
        message.header.stamp, message.header.frame_id = stubs.Stamp(stamp), frame
        message.pose.pose.position.x, message.pose.pose.position.y = x, y
        message.pose.pose.orientation.z, message.pose.pose.orientation.w = z, w
        callback(message)


def client_of(node, robot):
    return next(c for c in node.clients if c.name == '/%s/navigate_to_pose' % robot)


def errors(node):
    return [text for level, text in node.logs if level == 'error']


# --- Nav2FleetAdapter ---------------------------------------------------------------------

@pytest.fixture
def adapter(monkeypatch):
    node = example('Nav2FleetAdapter', ['R1'], monkeypatch)
    place(node, 'R1', 1.0, 2.0)
    return node


def report(node):
    """The robots in the next FleetState, by name."""
    for callback in node.timers:
        callback()
    return {robot.name: robot for robot in node.published[-1].robots}


def mode(node):
    return report(node)['R1'].mode.mode


def send(node, x=1.0):
    node.send_robot_to('R1', x, 0.0, 0.0)
    return client_of(node, 'R1').futures[-1]


def accept(future):
    handle = GoalHandle()
    future.set_result(handle)
    return handle


@pytest.mark.parametrize('status, expected', [(SUCCEEDED, IDLE), (CANCELED, IDLE), (ABORTED, ERROR)])
def test_a_goal_runs_until_its_result_arrives(adapter, status, expected):
    assert mode(adapter) == IDLE
    future = send(adapter)
    assert mode(adapter) == MOVING
    handle = accept(future)
    assert mode(adapter) == MOVING
    handle.finished.set_result(result(status))
    assert mode(adapter) == expected


@pytest.mark.parametrize('late', [SUCCEEDED, CANCELED, ABORTED])
def test_the_late_result_of_the_old_goal_leaves_the_new_goal_running(adapter, late):
    old = accept(send(adapter, 1.0))
    new = accept(send(adapter, 2.0))
    old.finished.set_result(result(late))
    assert mode(adapter) == MOVING
    new.finished.set_result(result(SUCCEEDED))
    assert mode(adapter) == IDLE


def test_the_late_rejection_of_the_old_goal_leaves_the_new_goal_running(adapter):
    old, new = send(adapter, 1.0), send(adapter, 2.0)
    handle = accept(new)
    old.set_result(GoalHandle(accepted=False))
    assert mode(adapter) == MOVING
    handle.finished.set_result(result(SUCCEEDED))
    assert mode(adapter) == IDLE


def test_the_late_exception_of_the_old_goal_leaves_the_new_goal_alone(adapter):
    old, new = send(adapter, 1.0), send(adapter, 2.0)
    handle = accept(new)
    old.set_exception(RuntimeError('lost'))
    assert adapter.robots['R1']['state'] == 'accepted'
    handle.finished.set_result(result(SUCCEEDED))
    assert mode(adapter) == IDLE


def test_a_late_acceptance_does_not_accept_the_new_goal(adapter):
    old = send(adapter, 1.0)
    send(adapter, 2.0)
    accept(old)
    assert adapter.robots['R1']['state'] == 'pending'


@pytest.mark.parametrize('refuse', ['rejected', 'aborted'])
def test_the_robot_is_not_free_when_nav2_refuses_the_new_goal_and_keeps_the_old_one(adapter, refuse):
    old = accept(send(adapter, 1.0))
    new = send(adapter, 2.0)
    if refuse == 'rejected':
        new.set_result(GoalHandle(accepted=False))
    else:
        accept(new).finished.set_result(result(ABORTED))
    assert mode(adapter) == MOVING
    old.finished.set_result(result(SUCCEEDED))
    assert mode(adapter) == ERROR  # the robot is where the old goal was, not the new one


def test_a_rejected_goal_is_a_failure(adapter):
    send(adapter).set_result(GoalHandle(accepted=False))
    assert mode(adapter) == ERROR


@pytest.mark.parametrize('lose', [
    lambda node: send(node).set_exception(RuntimeError('lost')),
    lambda node: accept(send(node)).finished.set_exception(RuntimeError('lost')),
    lambda node: accept(send(node)).finished.set_result(result(GoalStatus.STATUS_UNKNOWN)),
], ids=['response', 'result', 'unknown status'])
def test_a_lost_answer_is_not_idle(adapter, lose):
    lose(adapter)
    assert mode(adapter) == MOVING
    assert adapter.robots['R1']['state'] == 'unknown'
    assert errors(adapter)


def test_an_exception_while_sending_is_not_idle(adapter):
    client_of(adapter, 'R1').answers = [RuntimeError('lost')]
    send(adapter)
    assert mode(adapter) == MOVING
    assert adapter.robots['R1']['state'] == 'unknown'


def test_a_missing_response_becomes_unknown_and_a_late_one_still_counts(adapter):
    future = send(adapter)
    adapter.now += 60.0
    place(adapter, 'R1', 1.0, 2.0)
    assert mode(adapter) == MOVING
    assert adapter.robots['R1']['state'] == 'unknown'
    accept(future).finished.set_result(result(SUCCEEDED))
    assert mode(adapter) == IDLE


def test_a_result_that_cannot_arrive_becomes_unknown(adapter):
    accept(send(adapter))
    adapter.now += 60.0
    place(adapter, 'R1', 1.0, 2.0)
    report(adapter)
    assert adapter.robots['R1']['state'] == 'accepted'  # a long drive is no failure
    client_of(adapter, 'R1').ready = False
    assert mode(adapter) == MOVING
    assert adapter.robots['R1']['state'] == 'unknown'


@pytest.mark.parametrize('accepted, expected', [(True, MOVING), (False, ERROR)])
def test_an_answer_that_is_already_there_is_not_overwritten(adapter, accepted, expected):
    client_of(adapter, 'R1').answers = [GoalHandle(accepted)]
    send(adapter)
    assert mode(adapter) == expected
    assert adapter.robots['R1']['state'] == ('accepted' if accepted else 'failed')


def test_nothing_is_sent_without_a_server_and_the_running_goal_stays(adapter):
    accept(send(adapter, 1.0))
    client = client_of(adapter, 'R1')
    client.ready = False
    assert adapter.send_robot_to('R1', 2.0, 0.0, 0.0) is None
    assert len(client.goals) == 1 and client.waited == 0.0
    assert mode(adapter) == MOVING


def test_the_location_keeps_the_time_of_the_measurement(adapter):
    adapter.now += 2.0
    place(adapter, 'R1', 3.0, 4.0, stamp=adapter.now - 1.0, yaw=1.0)
    location = report(adapter)['R1'].location
    assert (location.x, location.y) == (3.0, 4.0)
    assert location.yaw == pytest.approx(1.0)
    assert location.t == stubs.Stamp(adapter.now - 1.0)


@pytest.mark.parametrize('stamp, frame', [(0.0, 'map'), (2.0, 'map'), (1300.0, 'map'), (1000.0, 'odom1')],
                         ids=['no stamp', 'old', 'in the future', 'other frame'])
def test_a_robot_without_a_usable_position_is_not_reported(monkeypatch, stamp, frame):
    node = example('Nav2FleetAdapter', ['R1', 'R2', 'R3'], monkeypatch)
    place(node, 'R1', 1.0, 0.0, stamp=stamp, frame=frame)
    place(node, 'R2', 2.0, 0.0)
    assert list(report(node)) == ['R2']  # R3 never had a position


# --- TaskAllocator ------------------------------------------------------------------------

@pytest.fixture
def allocator(monkeypatch):
    node = example('TaskAllocator', ['R1', 'R2'], monkeypatch)
    place(node, 'R1', 1.0, 0.0)
    place(node, 'R2', 5.0, 0.0)
    return node


def task(x=0.0, y=0.0, frame='map'):
    message = stubs.Message()
    message.header.frame_id = frame
    message.pose.position.x, message.pose.position.y = x, y
    return message


def sent(node):
    return {client.name.split('/')[1]: len(client.goals) for client in node.clients}


def test_the_nearest_robot_gets_the_task_and_is_free_after_the_result(allocator):
    goal = task()
    assert allocator.allocate_task(goal) == 'R1'
    client = client_of(allocator, 'R1')
    assert client.goals[0].pose is goal
    handle = accept(client.futures[0])
    assert allocator.robot_status == {'R1': 'busy', 'R2': 'idle'}
    assert allocator.allocate_task(task()) == 'R2'
    assert allocator.allocate_task(task()) is None
    handle.finished.set_result(result(SUCCEEDED))
    assert allocator.allocate_task(task()) == 'R1'


def test_a_robot_without_a_server_is_passed_over_without_waiting(allocator):
    client_of(allocator, 'R1').ready = False
    assert allocator.allocate_task(task()) == 'R2'
    assert sent(allocator) == {'R1': 0, 'R2': 1}
    assert allocator.robot_status['R1'] == 'idle'
    assert [client.waited for client in allocator.clients] == [0.0, 0.0]


@pytest.mark.parametrize('x, stamp, frame', [
    (1.0, 0.0, 'map'), (1.0, 2.0, 'map'), (1.0, 1300.0, 'map'), (1.0, 1000.0, 'odom1'),
    (float('nan'), 1000.0, 'map')], ids=['no stamp', 'old', 'in the future', 'other frame', 'nan'])
def test_a_robot_without_a_usable_position_is_passed_over(monkeypatch, x, stamp, frame):
    node = example('TaskAllocator', ['R1', 'R2'], monkeypatch)
    place(node, 'R2', 5.0, 0.0)
    place(node, 'R1', x, 0.0, stamp=stamp, frame=frame)
    assert node.allocate_task(task()) == 'R2'


def test_no_usable_robot_means_no_task(monkeypatch):
    node = example('TaskAllocator', ['R1'], monkeypatch)
    node.subscriptions['task_queue'](task())
    place(node, 'R1', 1.0, 0.0)
    node.subscriptions['task_queue'](task(x=float('nan')))
    node.subscriptions['task_queue'](task(frame='elsewhere'))
    assert sent(node) == {'R1': 0}
    assert len(errors(node)) == 3


def test_distances_are_measured_in_the_frame_of_the_task(allocator):
    allocator.now += 1.0
    place(allocator, 'R1', 9.0, 0.0, frame='dock')
    place(allocator, 'R2', 1.0, 0.0, frame='dock')
    assert allocator.allocate_task(task(frame='dock')) == 'R2'


def test_a_goal_that_is_rejected_at_once_leaves_the_robot_idle(allocator):
    client_of(allocator, 'R1').answers = [GoalHandle(accepted=False)]
    allocator.allocate_task(task())
    assert allocator.robot_status['R1'] == 'idle'
    assert allocator.allocate_task(task()) == 'R1'


def test_the_robot_has_the_task_only_after_nav2_accepted_it(allocator):
    allocator.subscriptions['task_queue'](task())
    assert allocator.robot_status['R1'] == 'pending'
    assert not [text for _, text in allocator.logs if 'ssigned to' in text]
    client_of(allocator, 'R1').futures[0].set_result(GoalHandle(accepted=False))
    assert allocator.robot_status['R1'] == 'idle'
    assert sent(allocator) == {'R1': 1, 'R2': 0}  # sending it again is up to the sender


@pytest.mark.parametrize('status', [ABORTED, CANCELED])
def test_a_task_that_ended_frees_the_robot_and_the_log_says_how(allocator, status):
    allocator.allocate_task(task())
    accept(client_of(allocator, 'R1').futures[0]).finished.set_result(result(status))
    assert allocator.robot_status['R1'] == 'idle'
    assert {ABORTED: 'failed', CANCELED: 'canceled'}[status] in allocator.logs[-1][1]


def check(node):
    for callback in node.timers:
        callback()


def answer_with(value):
    def lose(node):
        client_of(node, 'R1').answers = [value]
        node.allocate_task(task())
    return lose


def no_response(node):
    node.allocate_task(task())
    node.now += 60.0
    check(node)


def lost_server(node):
    node.allocate_task(task())
    accept(client_of(node, 'R1').futures[0])
    client_of(node, 'R1').ready = False
    check(node)
    client_of(node, 'R1').ready = True


def lost_result(node):
    node.allocate_task(task())
    accept(client_of(node, 'R1').futures[0]).finished.set_exception(RuntimeError('lost'))


def unknown_status(node):
    node.allocate_task(task())
    accept(client_of(node, 'R1').futures[0]).finished.set_result(result(GoalStatus.STATUS_UNKNOWN))


@pytest.mark.parametrize('lose', [
    answer_with(RuntimeError('lost')), answer_with(None), no_response, lost_server, lost_result,
    unknown_status], ids=['sending', 'response', 'no response', 'lost server', 'lost result', 'unknown status'])
def test_an_uncertain_task_is_not_sent_again(allocator, lose):
    lose(allocator)
    assert allocator.robot_status['R1'] == 'unknown'
    assert errors(allocator)
    assert sent(allocator) == {'R1': 1, 'R2': 0}
    place(allocator, 'R1', 1.0, 0.0)
    place(allocator, 'R2', 5.0, 0.0)
    assert allocator.allocate_task(task()) == 'R2'  # a new task goes to the other robot


def test_a_late_answer_clears_the_unknown_state(allocator):
    no_response(allocator)
    handle = accept(client_of(allocator, 'R1').futures[0])
    assert allocator.robot_status['R1'] == 'busy'
    handle.finished.set_result(result(SUCCEEDED))
    assert allocator.robot_status['R1'] == 'idle'


def test_a_long_task_stays_busy(allocator):
    allocator.allocate_task(task())
    accept(client_of(allocator, 'R1').futures[0])
    allocator.now += 600.0
    check(allocator)
    assert allocator.robot_status['R1'] == 'busy'


# --- Packages -----------------------------------------------------------------------------

def test_the_apt_packages_of_the_document_exist():
    """ros/rosdistro 8bb5ae4 releases these on all five distributions, but neither free_fleet nor
    multirobot_map_merge."""
    released = {'rmf-fleet-adapter', 'rmf-traffic-ros2', 'rmw-cyclonedds-cpp'}
    named = set()
    for fence in fences(('bash', 'sh'), files=['multi-robot.md']):
        named.update(re.findall(r'\bros-(?:humble|jazzy|kilted|lyrical|rolling)-([a-z0-9-]+)', fence.code))
    assert named and named <= released


def test_the_free_fleet_launch_uses_arguments_that_exist():
    """free_fleet_adapter/launch/fleet_adapter.launch.xml of the jazzy branch."""
    commands = [line for fence in fences(('bash', 'sh'), files=['multi-robot.md'])
                for line in join_continuations(fence.code).splitlines()
                if line.startswith('ros2 launch free_fleet_adapter ')]
    assert len(commands) == 1
    assert commands[0].split()[3] == 'fleet_adapter.launch.xml'
    given = set(re.findall(r'(\w+):=', commands[0]))
    assert {'config_file', 'nav_graph_file'} <= given  # these two have no default
    assert given <= {'use_sim_time', 'config_file', 'nav_graph_file', 'server_uri', 'output'}
