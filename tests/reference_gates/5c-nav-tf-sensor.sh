# shellcheck shell=bash
# Sub-commit 5c: Nav2, TF, sensor, MoveIt and micro-ROS reference blocks.
# Isolated graphs on the container loopback only; no device, no privileges.
#   5c-nav2-config        configure controller_server (DWB) and collision_monitor from
#                         navigation.md; cmd_vel types must match; no critics must fail
#   5c-tf-listing         tf2-urdf.md frame-listing commands against a broadcaster
#   5c-reference-compile  tf2_ros/apriltag_msgs names, then the C/C++ blocks against
#                         the installed headers with deprecations as errors
gate_or_skip 5c-nav2-config node 80 python3 "$ROOT/tests/check_reference_5c.py" nav2
gate_or_skip 5c-tf-listing node 40 python3 "$ROOT/tests/check_reference_5c.py" tf
gate_or_skip 5c-reference-compile tool 75 python3 "$ROOT/tests/check_reference_5c.py" compile
