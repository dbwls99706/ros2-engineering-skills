"""What the checks do grows with what they are given, and what they say does not change with how they do it.

A check that did the same work again for each finding, node or name used up the
time of the workspace hook: its later checks then said nothing. The work is
counted here, not timed. Where a check now looks at fewer candidates, it is
held against the plain comparison of all of them.
"""

import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import workspace_checks as checks  # noqa: E402
from tests.test_workspace_checks import found, make_package  # noqa: E402


@pytest.fixture
def count(monkeypatch):
    """count(owner, name) returns the list of the arguments of every later call of owner.name."""
    def start(owner, name):
        calls, real = [], getattr(owner, name)

        def counted(*args, **kwargs):
            calls.append(args)
            return real(*args, **kwargs)
        static = isinstance(vars(owner).get(name), staticmethod)
        monkeypatch.setattr(owner, name, staticmethod(counted) if static else counted)
        return calls
    return start


def module(body, header="import rclpy\nfrom std_msgs.msg import String\n\n\n"):
    return header + "def setup(node):\n" + "".join(f"    {line}\n" for line in body)


def test_a_file_is_shown_once_for_all_its_qos_findings(tmp_path, count):
    pair = ("node.create_publisher(String, '/t{0}', QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT))",
            "node.create_subscription(String, '/t{0}', print, QoSProfile(depth=1, "
            "reliability=ReliabilityPolicy.RELIABLE))")
    make_package(tmp_path, files={"demo/driver.py": "from rclpy.qos import QoSProfile, ReliabilityPolicy\n" + module(
        line.format(number) for number in range(30) for line in pair)})
    shown = count(checks, "_relative")
    issues = found(tmp_path, "qos-incompatible")
    assert len(issues) == 30 and {issue["file"] for issue in issues} == {"demo/demo/driver.py"}
    assert len(shown) == 2  # by the check for the publishers it names, and for the findings
