"""How the workspace check reads the calls that make publishers, timers and their callbacks."""

import pytest

from tests.test_workspace_checks import found, launch, make_package, node_source

PUBLISHERS = pytest.mark.parametrize("create", ["create_publisher", "create_lifecycle_publisher"])
LIFECYCLE = "from rclpy.lifecycle import LifecycleNode\n"


@pytest.fixture(autouse=True)
def no_installed_sources(monkeypatch):
    monkeypatch.delenv("AMENT_PREFIX_PATH", raising=False)
    monkeypatch.delenv("PYTHONPATH", raising=False)


@PUBLISHERS
class TestLifecyclePublisher:
    """LifecycleNode.create_lifecycle_publisher() takes what create_publisher() takes, in every distribution."""

    def check(self, root, create, call, check, *, base="LifecycleNode", header=LIFECYCLE, **options):
        body = f"self.pub = self.{create}({call})"
        make_package(root, files={"demo/driver.py": node_source(body, base=base, header=header),
                                  **options.pop("files", {})}, **options)
        return found(root, check)

    def test_a_publisher_without_qos_is_reported(self, tmp_path, create):
        issue, = self.check(tmp_path, create, "String, 'status'", "missing-qos")
        assert issue["severity"] == "error" and issue["message"].startswith(f"{create}() is called without a QoS")

    @pytest.mark.parametrize("call", ["String, 'status', 10", "String, 'status', qos_profile=10",
                                      "msg_type=String, topic='status', qos_profile=10", "*arguments",
                                      "String, 'status', **options"])
    def test_one_with_qos_or_that_is_not_read_is_silent(self, tmp_path, create, call):
        assert self.check(tmp_path, create, call, None) == []

    def test_a_keyword_of_ros_1_is_reported(self, tmp_path, create):
        issue, = self.check(tmp_path, create, "String, 'status', 10, latch=True", "keyword-argument")
        assert f"{create}() has no parameter 'latch'" in issue["message"]

    @pytest.mark.parametrize("call", ["String, 'status', 10, event_callbacks=events",
                                      "String, 'status', 10, qos_overriding_options=options"])
    def test_the_keywords_it_has_are_silent(self, tmp_path, create, call):
        assert self.check(tmp_path, create, call, None) == []

    @pytest.mark.parametrize("origin, reported", [("/status", False), ("status", False), ("/stauts", True)])
    def test_its_topic_can_be_remapped(self, tmp_path, create, origin, reported):
        body = (f"self.pub = self.{create}(String, '/status', 10)\n"
                "self.sub = self.create_subscription(String, '/cmd', self.on_cmd, 10)")
        started = launch("LifecycleNode(package='demo', executable='driver', name='driver', namespace='', "
                         f"remappings=[('{origin}', '/robot/status')])")
        source = node_source(body, base="LifecycleNode", header=LIFECYCLE) + "    rclpy.spin(Driver())\n"
        make_package(tmp_path, files={"demo/driver.py": source, "launch/demo.launch.py": started})
        assert bool(found(tmp_path, "remapping")) is reported

    def test_a_computed_topic_leaves_the_remapping_open(self, tmp_path, create):
        started = launch("LifecycleNode(package='demo', executable='driver', name='driver', namespace='', "
                         "remappings=[('/other', '/x')])")
        source = node_source(f"self.pub = self.{create}(String, self.topic, 10)", base="LifecycleNode",
                             header=LIFECYCLE) + "    rclpy.spin(Driver())\n"
        make_package(tmp_path, files={"demo/driver.py": source, "launch/demo.launch.py": started})
        assert found(tmp_path, "remapping") == []

    def test_a_misspelled_subscription_finds_it(self, tmp_path, create):
        listener = node_source("self.sub = self.create_subscription(String, 'chater', self.on_text, 10)")
        issue, = self.check(tmp_path, create, "String, 'chatter', 10", "name-mismatch",
                            files={"demo/listener.py": listener})
        assert "chater" in issue["message"] and "chatter" in issue["message"]

    # A call whose own signature is in question does not show that the class is an rclpy node.
    @pytest.mark.parametrize("call", ["String, '/imu'", "String, '/imu', 10, rate=5"])
    def test_a_class_of_an_unknown_library_is_not_judged(self, tmp_path, create, call):
        source = node_source(f"self.pub = self.{create}({call})", base="BaseNode",
                             header="from vendor_sdk import BaseNode\n").replace("__init__('driver')", "__init__()")
        make_package(tmp_path, files={"demo/driver.py": source}, depends=("rclpy", "std_msgs", "vendor_sdk"))
        assert found(tmp_path) == []

    def test_a_class_with_its_own_method_is_not_judged(self, tmp_path, create):
        source = node_source(f"self.pub = self.{create}(String, topic='x', rate=5)", base="LifecycleNode",
                             header=LIFECYCLE).replace(
            "    def tick(self):",
            f"    def {create}(self, kind, topic, rate):\n        return rate\n\n    def tick(self):")
        make_package(tmp_path, files={"demo/driver.py": source})
        assert found(tmp_path) == []


class TestNamespaceNone:
    """launch_ros gives a node without a namespace and one with `namespace=None` the same name."""

    @pytest.mark.parametrize("namespace, reported", [
        ("", True), (", namespace=None", True), (", namespace='robot'", True),
        (", namespace=LaunchConfiguration('ns')", False), (", namespace=NAMESPACE", False)])
    def test_its_remappings_are_checked(self, tmp_path, namespace, reported):
        started = launch("Node(package='demo', executable='driver', name='driver'"
                         f"{namespace}, remappings=[('/nothing', '/x')])",
                         extra="from launch.substitutions import LaunchConfiguration\n")
        make_package(tmp_path, files={"launch/demo.launch.py": started})
        assert bool(found(tmp_path, "remapping")) is reported

    @pytest.mark.parametrize("namespace", ["", ", namespace=None"])
    def test_a_right_remapping_stays_silent(self, tmp_path, namespace):
        make_package(tmp_path, files={"launch/demo.launch.py": launch(
            f"Node(package='demo', executable='driver', name='driver'{namespace}, "
            "remappings=[('/command', '/x')])")})
        assert found(tmp_path) == []
