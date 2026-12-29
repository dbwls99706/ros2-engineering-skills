# Tools and command reference

Every tool is a Python script in `scripts/`. Run the commands on this page from the
root of [a clone](../README.md#set-up-a-clone) of this repository, not from your ROS 2
workspace. The Claude Code plugin keeps its own copy of the scripts and adds nothing to
your workspace, so clone the repository when you want to run a tool by hand.

Python 3.10 or later is needed, and PyYAML for the checks that read YAML; see
[Python environments](CLIENT_COMPATIBILITY.md#python-environments). Only building and
running packages needs ROS 2. Every tool prints its options with `--help`, except the
two hook scripts named below, which start their check.

## Common commands

Replace the example paths with your own.

```bash
# Compare the files of a workspace with each other
python3 scripts/workspace_checks.py ~/ros2_ws
python3 scripts/workspace_checks.py ~/ros2_ws --exclude artifacts --full

# Pair the publishers and subscribers of a workspace, and compare two profiles
python3 scripts/qos_audit.py ~/ros2_ws/src
python3 scripts/qos_checker.py --pub best_effort --sub reliable

# Check one launch file or every launch file below a directory
python3 scripts/launch_validator.py ~/ros2_ws/src

# Generate a C++ package
python3 scripts/create_package.py my_driver --type cpp --dest ~/ros2_ws/src

# Check one source file
python3 scripts/skill_validate_hook.py --file ~/ros2_ws/src/my_robot/my_robot/node.py

# Check the launch, package, and Nav2 files that Git lists as changed
SKILL_WORKSPACE=~/ros2_ws python3 scripts/skill_stop_hook.py
```

The next two commands inspect a string. They never execute it. The second string is
reported as a command that can move hardware:

```bash
python3 scripts/skill_validate_hook.py --command 'ros2 topic list'
python3 scripts/skill_validate_hook.py --command 'ros2 topic pub /cmd_vel geometry_msgs/msg/Twist "{}"'
```

`workspace_checks.py` exits with 1 when it reports an error, with 2 when the path is
not a directory, and with 0 otherwise. Warnings alone do not change the exit status.
`skill_validate_hook.py` exits with 1 for an error, such as a destructive command. A
hardware command is only a warning and exits with 0, so read `actuation.status` in the
output.

## Static checks

These tools read files. They start no ROS nodes and build nothing.

### `workspace_checks.py`

Compares declarations between the files of packages, mainly Python ones: console scripts,
install rules (also in `CMakeLists.txt`), parameter files, `package.xml`, remappings, QoS,
`rclpy` keywords and callback signatures, endpoint names, and interface fields. It also
finds a few plain Python defects: a method without `self`, a `while` that cannot end, and
a name that a module does not define.

It reads literals only. Where distributions differ, it reports only what fails on all of
them. In C++ code it reads only QoS declarations, and it does not read XML or YAML launch
files. Run `launch_validator.py` as well: the Claude Code plugin adds its errors to this
check, but this command does not. No finding is not a pass. The
[skill contract](SKILL_CONTRACT.md#workspace-check) lists each check.

### `qos_audit.py`

Pairs QoS declarations in `rclpy` and `rclcpp` code across a package, by topic and
message type. Values it cannot resolve are reported as unresolved and never guessed. A
Python profile that is modified after construction is not judged from its constructor.

### `qos_checker.py`

Compares an offered QoS profile with a requested one. Compatible profiles can connect.
That says nothing about delivery quality.

### `rosbag2_qos_checker.py`

Compares the QoS recorded in a bag with a subscriber's. It judges the recorded
publishers, not what `ros2 bag play` offers. When no
mismatch is established and a deciding policy is unknown, the topic is inconclusive.

### `launch_validator.py`

Finds selected defects in Python launch files (`*.launch.py` and `*_launch.py`). It does
not start the launch file, and it does not read XML or YAML launch files.

### `skill_validate_hook.py`

Inspects source files and command strings, including `ros2` commands that can move
hardware. It is a best-effort guard, not a security or safety boundary. When it runs as
a hook, it gives source advice only with confirmed ROS context, and it refuses
destructive commands such as `rm -rf /`.

## Package generation and launch

### `create_package.py`

Generates C++, Python, interface, and hardware interface packages. Build the result in
the target distribution.

- It rejects names that it can show will not build or import. It prints a note when a
  name check depends on the host and cannot decide.
- `--force` never deletes files. It stops when files generated with other options would
  remain.
- `--sros2` adds one SROS2 enclave per launched process, for C++ and Python packages.

### `launch_supervisor.py`

Runs an authorized launch file and handles SIGINT itself. It needs POSIX and a sourced
ROS 2 environment. It starts real processes, and it is not a hardware stop.

## Claude Code hooks

The plugin starts these scripts. [SKILL_CONTRACT.md](SKILL_CONTRACT.md#claude-protocol-adapter)
describes their behavior and output.

### `claude_hook.py`

Adapts the reports to Claude Code's hook transport. It never grants permissions. When the
agent is about to finish, it can continue the turn once, to hand over workspace findings
and the tests that were not run. It repeats no workspace finding in a session. It can
ask for confirmation when `ROS2_SKILL_ACTUATION=ask` is set.

### `skill_workspace_hook.py`

Reports the workspace check and launch errors for the whole workspace. It is a report,
not a gate. Its size and time are limited, and a partial run says so. It has no
`--help`.

### `skill_stop_hook.py`

Checks changed launch, package, and Nav2 files. It is advisory and does not replace a
build. Automatic runs skip launch-named files without ROS context. It has no `--help`.

## Installation

### `install_skill.py`

Installs and verifies the portable skill. It changes no client settings and registers no
hooks. See [client compatibility](CLIENT_COMPATIBILITY.md).

### `validate_skill.py`

Checks the metadata, local paths, packaging, and source review dates of this repository
or of an installed copy. It does not show that a client activates the skill.

```bash
python3 scripts/validate_skill.py --check-sources
python3 scripts/validate_skill.py --root /path/to/ros2-engineering-skills --installed --portable
```

## Evaluation and maintenance

These tools are for developing the skill. None of them runs a model.

### `eval_runner.py`

Checks the evaluation fixtures, or scores supplied text by its words. It does not judge
whether an answer is correct. See [EVAL_WORKFLOW.md](EVAL_WORKFLOW.md).

### `verify_eval_capture.py`

Requires complete paired captures whose hashes match. It checks integrity, not
authenticity or quality. See [EVIDENCE_CAPTURE.md](EVIDENCE_CAPTURE.md).

```bash
python3 scripts/verify_eval_capture.py /path/to/capture.json --suite evals/benchmark_suite.json
```

### `benchmark_capture.py`

Fills the paired manifest, fixes the run order, builds blinded grading sheets, and
scores pairs. It grades nothing itself. See [BENCHMARK_RUNBOOK.md](BENCHMARK_RUNBOOK.md).

### `measure_context.py`

Counts the selected skill body with named tokenizers. Client wrappers and references
that are loaded on demand are not included. See [CONTEXT_BUDGET.md](CONTEXT_BUDGET.md).

## Version numbers

The JSON `version` that the three hooks print is the version of the report contract, not
of the skill. It changes only when that contract changes. A tool's own `--version`, where it
has one, follows the same rule for its interface. `bundle_version` is the release of the
installed copy that wrote the report, or `null` when it cannot be read.
