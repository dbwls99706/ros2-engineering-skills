# shellcheck shell=bash
# Reference gates for the communication, executor, build and migration references.
# Sourced by tests/run_ros2_reference_tests.sh ($ROOT exported, /ws present).
# Budget: sum(limit + 25 s) = 270 s (pinned in tests/test_ros2_ci.py).
#   5a-tools  installed tools and libraries, no node: daemon port, rclcpp_components
#             executables, launch Command, tf2 Buffer, ros2 trace verbs
#   5a-build  ament_target_dependencies() configure, P05 action server + driver,
#             clients, RT executor and program, WaitSet example, executor headers (colcon build)
#   5a-graph  nodes: P05 race scenarios on rclcpp_action, client and RT executor scenarios, QoS pair, GIDs, rclpy Rate /
#             parameters / rosout, ROS_LOCALHOST_ONLY, content filters, Zenoh routers
gate_or_skip 5a-tools tool 20 python3 "$ROOT/tests/check_5a_reference.py" tools
gate_or_skip 5a-build tool 125 bash "$ROOT/tests/check_5a_build.sh"
gate_or_skip 5a-graph node 50 python3 "$ROOT/tests/check_5a_reference.py" graph /ws/5a
