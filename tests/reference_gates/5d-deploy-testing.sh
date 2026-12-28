# shellcheck shell=bash
# 5d: deployment, testing, rosbag2 and simulation references.
# Run only in simulation or against physically isolated mock graphs: the node
# gate uses a bag-fed relay, mock_components hardware, mock odometry and a mock
# lifecycle node; no device, no privileges, no real robot. The timeouts bound
# the test run; they are not a hardware safety mechanism.
# Node gate: step limits plus per-step grace fit inside 200 s with margin for
# process start-up (pinned in tests/test_ros2_ci.py). Writing bag files loads the
# middleware, so that check is a node-gate step too.
gate_or_skip 5d-reference-runtime node 200 python3 "$ROOT/tests/check_reference_runtime_5d.py"
gate_or_skip 5d-reference-tools tool 20 python3 "$ROOT/tests/check_reference_tools_5d.py"
