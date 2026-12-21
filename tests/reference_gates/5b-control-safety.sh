# shellcheck shell=bash
# 5b: ros2_control, realtime, safety and SROS2 references. Sourced by
# tests/run_ros2_reference_tests.sh; mock hardware and isolated mock topics only.
# Real headers and the sros2 CLI (no node; runs on Rolling too).
gate_or_skip 5b-static tool 60 python3 "$ROOT/tests/check_reference_5b_static.py"
# Command-limit defaults on mock_components/GenericSystem.
gate_or_skip 5b-control-mock node 45 python3 "$ROOT/tests/check_reference_5b_control.py"
# Deadline events, health poll, SROS2 isolation verdict and rotation bundle under Enforce.
gate_or_skip 5b-safety-runtime node 80 python3 "$ROOT/tests/check_reference_5b_safety.py"
