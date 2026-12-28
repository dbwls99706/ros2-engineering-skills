# shellcheck shell=bash
# W05: a *_launch.py file outside launch/ that setup.py installs. `ros2 launch`
# finds it by its exact name and runs it, a file that only mentions
# generate_launch_description is refused by the loader, and workspace_checks
# takes the first (and only the first) for a launch file. `--show-args` builds
# the launch description without starting a process: no node is created.
gate_or_skip launch-w05-underscore-launch-file tool 70 python3 "$ROOT/tests/check_launch_w05.py"
