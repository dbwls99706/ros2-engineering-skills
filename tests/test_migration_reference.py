"""R35: rospy -> rclpy statements in migration-ros1.md match the rclpy API.

Table rows and bullets are parsed into claims (does ROS 2 have a rate object, can
undeclared parameters be used, is there a /rosout topic) and compared with the rclpy
source at the release tags. Rate.sleep() is also run against a small model of rclpy's
Rate and a single-threaded executor to check where the doc says it may be called.
"""

import re
import threading

from tests.doc_fences import REFERENCES

# rclpy node.py at 3.3.22 (Humble), 7.1.13 (Jazzy), 9.1.8 (Kilted), 10.0.12 (Lyrical),
# 11.1.0 (Rolling): Node.create_rate exists (L1532 / L1803 / L1913 / L2554 / L2686) and
# Node.__init__ takes enable_rosout: bool = True and allow_undeclared_parameters:
# bool = False (3.3.22 L124/L127, 7.1.13 L130/L133, 11.1.0 L149/L153).
CREATE_RATE_EXISTS = True
NODE_KWARGS = {'enable_rosout': True, 'allow_undeclared_parameters': False}


class ModelRate:
    """rclpy timer.py Rate (7.1.13 L118-L160): the timer callback sets an event, sleep() waits on it."""

    def __init__(self, executor):
        self._event = threading.Event()
        executor.timers.append(self._event.set)

    def sleep(self, timeout):
        self._event.clear()
        return self._event.wait(timeout)


class ModelSingleThreadedExecutor:
    """Runs one callback at a time; timers fire only between callbacks."""

    def __init__(self):
        self.timers = []
        self.queue = []

    def spin_some(self, rounds):
        for _ in range(rounds):
            if self.queue:
                self.queue.pop(0)()
            for timer in self.timers:
                timer()


def rate_sleep_returns(where):
    executor = ModelSingleThreadedExecutor()
    rate = ModelRate(executor)
    result = {}
    if where == 'callback':
        executor.queue.append(lambda: result.setdefault('ok', rate.sleep(0.2)))
        executor.spin_some(2)
    else:
        worker = threading.Thread(target=lambda: result.setdefault('ok', rate.sleep(2.0)))
        worker.start()
        while worker.is_alive():
            executor.spin_some(1)
            worker.join(0.01)
    return result['ok']


def statements(text):
    """Table rows and list items, whitespace-normalised."""
    items = re.split(r'\n(?=\s*[-|])', text)
    return [' '.join(item.split()) for item in items]


def rate_claims(text):
    claims = []
    for item in statements(text):
        if not re.search(r'[Rr]ate\(\)?\.sleep|create_rate|rospy\.Rate', item):
            continue
        if re.search(r'no (direct )?equivalent|no rate\.sleep pattern|\*\*No `rospy\.Rate', item, re.I):
            claims.append(('exists', False))
        elif 'create_rate(' in item:
            claims.append(('exists', True))
        if re.search(r'never from a callback|called inside a callback', item):
            claims.append(('callback', False))
        if re.search(r'separate thread|thread other than the executor', item):
            claims.append(('thread', True))
    return claims


def parameter_claims(text):
    claims = []
    for item in statements(text):
        if 'undeclared' not in item.lower():
            continue
        if re.search(r'\bNo undeclared', item):
            claims.append(('possible', False))
        for kwarg, value in re.findall(r'`(\w+)=(True|False)`', item):
            claims.append(('possible', True))
            assert kwarg in NODE_KWARGS and NODE_KWARGS[kwarg] != (value == 'True'), (item, kwarg)
    return claims


def rosout_claims(text):
    claims = []
    for item in statements(text):
        if '/rosout' not in item:
            continue
        if re.search(r'No global `/rosout`', item):
            claims.append(('topic', False))
        if re.search(r'publishes to the `/rosout` topic', item):
            claims.append(('topic', True))
        for kwarg in re.findall(r'`(enable_rosout)`', item):
            claims.append(('default_on', NODE_KWARGS[kwarg] and 'on by default' in item))
    return claims


def _migration():
    return (REFERENCES / 'migration-ros1.md').read_text(encoding='utf-8')


class TestRclpyApiClaims:
    def test_rate_claims(self):
        claims = rate_claims(_migration())
        assert ('exists', True) in claims and ('exists', False) not in claims, claims
        observed = {'callback': rate_sleep_returns('callback'), 'thread': rate_sleep_returns('thread')}
        assert all(observed[key] == value for key, value in claims if key in observed), (claims, observed)
        assert {'callback', 'thread'} <= {key for key, _ in claims}

    def test_parameter_claims(self):
        claims = parameter_claims(_migration())
        assert claims and all(value for _, value in claims), claims

    def test_rosout_claims(self):
        claims = rosout_claims(_migration())
        assert claims and all(value for _, value in claims), claims

    def test_rules_flag_the_old_statements(self):
        old = ('| `rospy.Rate(10); rate.sleep()` | `node.create_timer(0.1, cb)` (no rate.sleep pattern) |\n'
               '- **Parameters must be declared:** No undeclared parameter access\n'
               '- **No global `/rosout`:** Each node has its own logger\n')
        assert ('exists', False) in rate_claims(old)
        assert ('possible', False) in parameter_claims(old)
        assert ('topic', False) in rosout_claims(old)

    def test_model_matches_the_rclpy_docstring(self):
        # rclpy Rate.sleep docstring: "This may block forever if called in a callback in a
        # SingleThreadedExecutor."
        assert rate_sleep_returns('callback') is False
        assert rate_sleep_returns('thread') is True
