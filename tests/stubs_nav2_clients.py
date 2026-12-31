"""Stubs for the Nav2 client examples in multi-robot.md and navigation.md.

They replace what needs a ROS graph: the node, the action client and the messages. The tests
finish every future by hand, so the order of the answers is fixed.

Future follows rclpy/task.py for a future without executor (the same code on Humble, Jazzy,
Kilted, Lyrical and Rolling): add_done_callback() on a finished future runs the callback at once,
and an exception of the callback then reaches the caller. Buffer follows tf2: the stamp of a
result is the stamp of the transform, and a missing frame raises a TransformException.
"""

import sys
import types
from contextlib import contextmanager


class Future:
    def __init__(self):
        self._done = False
        self._result = self._exception = None
        self._callbacks = []

    def done(self):
        return self._done

    def result(self):
        if self._exception:
            raise self._exception
        return self._result

    def _finish(self):
        self._done = True
        callbacks, self._callbacks = self._callbacks, []
        for callback in callbacks:
            callback(self)

    def set_result(self, result):
        self._result = result
        self._finish()

    def set_exception(self, exception):
        self._exception = exception
        self._finish()

    def add_done_callback(self, callback):
        if self._done:
            callback(self)
        else:
            self._callbacks.append(callback)


class Message(types.SimpleNamespace):
    """A message whose nested fields appear when they are used; numbers start at 0.0."""

    NUMBERS = ('x', 'y', 'z', 'w', 'yaw')

    def __getattr__(self, name):
        if name.startswith('__'):
            raise AttributeError(name)
        value = 0.0 if name in self.NUMBERS else Message()
        setattr(self, name, value)
        return value


class Stamp:
    """builtin_interfaces/Time as one number of seconds."""

    def __init__(self, seconds=0.0):
        self.seconds = seconds

    def __eq__(self, other):
        return isinstance(other, Stamp) and self.seconds == other.seconds


class Time:
    def __init__(self, seconds=0.0):
        self.seconds = seconds

    @classmethod
    def from_msg(cls, stamp):
        return cls(stamp.seconds)

    def to_msg(self):
        return Stamp(self.seconds)

    def __sub__(self, other):
        return types.SimpleNamespace(nanoseconds=(self.seconds - other.seconds) * 1e9)


class GoalStatus:
    STATUS_UNKNOWN = 0
    STATUS_ACCEPTED = 1
    STATUS_EXECUTING = 2
    STATUS_CANCELING = 3
    STATUS_SUCCEEDED = 4
    STATUS_CANCELED = 5
    STATUS_ABORTED = 6


class RobotMode:
    MODE_IDLE = 0
    MODE_MOVING = 2
    MODE_ADAPTER_ERROR = 8


def fleet_message(name):
    def make(*args, **kwargs):
        message = Message(*args, **kwargs)
        if name == 'FleetState':
            message.robots = []
        elif name == 'Location':
            message.t = Stamp()  # what a message holds before anything is written to it
        return message
    return make


class GoalHandle:
    def __init__(self, accepted=True):
        self.accepted = accepted
        self.finished = Future()
        self.canceled = 0

    def get_result_async(self):
        return self.finished

    def cancel_goal_async(self):
        self.canceled += 1
        return Future()


def result(status, **fields):
    return types.SimpleNamespace(status=status, result=types.SimpleNamespace(**fields))


class ActionClient:
    """Keeps every goal with its future. `answers` finishes futures while they are sent."""

    def __init__(self, node, action, name):
        self.name = name
        self.ready = True
        self.goals, self.futures, self.answers = [], [], []
        self.waited = 0.0
        node.clients.append(self)

    def server_is_ready(self):
        return self.ready

    def wait_for_server(self, timeout_sec=None):
        self.waited += 0.0 if self.ready else timeout_sec
        return self.ready

    def send_goal_async(self, goal, feedback_callback=None):
        self.goals.append(goal)
        self.feedback_callback = feedback_callback
        future = Future()
        self.futures.append(future)
        if self.answers:
            answer = self.answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            future.set_result(answer)
        return future


class Node:
    parameters = {}

    def __init__(self, name='node'):
        self.now = 1000.0
        self.clients, self.timers, self.subscriptions, self.logs, self.published = [], [], {}, [], []

    def declare_parameter(self, name, value):
        self.__dict__.setdefault('_values', {})[name] = self.parameters.get(name, value)

    def get_parameter(self, name):
        return types.SimpleNamespace(value=self._values[name])

    def get_clock(self):
        return types.SimpleNamespace(now=lambda: Time(self.now))

    def create_timer(self, period, callback):
        self.timers.append(callback)

    def create_publisher(self, kind, topic, qos):
        return types.SimpleNamespace(publish=self.published.append)

    def create_subscription(self, kind, topic, callback, qos):
        self.subscriptions[topic] = callback

    def get_logger(self):
        def log(level):
            return lambda text, **kwargs: self.logs.append((level, str(text)))
        return types.SimpleNamespace(info=log('info'), warning=log('warning'), warn=log('warning'),
                                     error=log('error'))


class TransformException(Exception):
    pass


class Buffer:
    def __init__(self):
        self.transforms = {}

    def put(self, parent, child, x, y, stamp, yaw_z=0.0, yaw_w=1.0):
        self.transforms[parent, child] = types.SimpleNamespace(
            header=types.SimpleNamespace(stamp=Stamp(stamp), frame_id=parent),
            transform=types.SimpleNamespace(
                translation=types.SimpleNamespace(x=x, y=y, z=0.0),
                rotation=types.SimpleNamespace(x=0.0, y=0.0, z=yaw_z, w=yaw_w)))

    def lookup_transform(self, target_frame, source_frame, time):
        if (target_frame, source_frame) not in self.transforms:
            raise TransformException('no transform')
        return self.transforms[target_frame, source_frame]


def action(name):
    return type(name, (), {'Goal': Message})


def modules(**extra):
    """The modules that the examples import."""
    contents = {
        'rclpy': {}, 'rclpy.node': {'Node': Node}, 'rclpy.time': {'Time': Time},
        'rclpy.action': {'ActionClient': ActionClient},
        'action_msgs': {}, 'action_msgs.msg': {'GoalStatus': GoalStatus},
        'geometry_msgs': {}, 'geometry_msgs.msg': {
            'PoseStamped': Message, 'PoseWithCovarianceStamped': Message},
        'nav2_msgs': {}, 'nav2_msgs.action': {
            'NavigateToPose': action('NavigateToPose'), 'FollowWaypoints': action('FollowWaypoints')},
        'nav2_simple_commander': {}, 'nav2_simple_commander.robot_navigator': {},
        'rmf_fleet_msgs': {}, 'rmf_fleet_msgs.msg': {
            'FleetState': fleet_message('FleetState'), 'RobotState': fleet_message('RobotState'),
            'Location': fleet_message('Location'), 'RobotMode': RobotMode},
        'tf2_ros': {'Buffer': Buffer, 'TransformException': TransformException,
                    'TransformListener': lambda buffer, node: None},
    }
    for name, values in extra.items():
        contents[name.replace('__', '.')].update(values)
    made = {}
    for name, values in contents.items():
        made[name] = types.ModuleType(name)
        made[name].__dict__.update(values)
    return made


@contextmanager
def installed(stubs):
    saved = {name: sys.modules.get(name) for name in stubs}
    sys.modules.update(stubs)
    try:
        yield
    finally:
        for name, module in saved.items():
            if module is None:
                del sys.modules[name]
            else:
                sys.modules[name] = module


def load(fence, **extra):
    """Run a fence with the stubs and return its names."""
    names = {'__name__': 'example'}
    with installed(modules(**extra)):
        exec(compile(fence.code, fence.where, 'exec'), names)  # the code of our own reference
    return names
