# Tools and command reference

Every tool is a Python script in `scripts/`. Run the commands on this page from the
root of [a clone](../README.md#set-up-a-clone) of this repository, not from your ROS 2
workspace. The Claude Code plugin keeps its own copy of the scripts, so clone the repository
when you want to run a tool by hand. By default, the plugin adds no files to your workspace;
[`SKILL_RUNS_LOG`](#skill_stop_hookpy) changes that.

Python 3.10 or later is needed, and PyYAML for the checks that read YAML; see
[Python environments](CLIENT_COMPATIBILITY.md#python-environments). Only building and
running packages needs ROS 2. Every tool prints its options with `--help`. The two hook
scripts named below take no other argument: `SKILL_WORKSPACE` names the directory they check.

## Common commands

Replace the example paths with your own. With the default settings, the commands in this
section only read your files, except for the one that creates a package. The check of changed
files also writes a log when [`SKILL_RUNS_LOG`](#skill_stop_hookpy) is set.

Check a workspace:

```bash
# Compare the files of a workspace with each other
python3 scripts/workspace_checks.py ~/ros2_ws

# The same without one directory, and with the full report
python3 scripts/workspace_checks.py ~/ros2_ws --exclude artifacts --full

# Pair the publishers and subscribers of a workspace
python3 scripts/qos_audit.py ~/ros2_ws/src

# Check a Python launch file, or scan a directory for Python launch files
python3 scripts/launch_validator.py ~/ros2_ws/src

# Check one source file
python3 scripts/skill_validate_hook.py --file ~/ros2_ws/src/my_robot/my_robot/node.py

# Check changed launch, package, and Nav2 files (all of them without Git)
SKILL_WORKSPACE=~/ros2_ws python3 scripts/skill_stop_hook.py
```

These tools do not all skip the same directories; see each tool below. Point each one at the
source tree that you intend to check.

Compare two QoS profiles. This example reports a DDS reliability mismatch on purpose and exits
with 1:

```bash
python3 scripts/qos_checker.py --pub best_effort --sub reliable
```

An invalid profile also exits with 1. In a script, add `--json` and read `compatible`: invalid
input prints no JSON.

Create a package. This command writes files: a C++ package in `~/ros2_ws/src/my_driver`, and
that directory as well if it does not exist:

```bash
python3 scripts/create_package.py my_driver --type cpp --dest ~/ros2_ws/src
```

Inspect a command. The tool reads the string and never executes it. With the default settings,
it reports the second one as a command that can move hardware:

```bash
python3 scripts/skill_validate_hook.py --command 'ros2 topic list'
python3 scripts/skill_validate_hook.py --command 'ros2 topic pub /cmd_vel geometry_msgs/msg/Twist "{}"'
```

`workspace_checks.py` exits with 1 when it reports an error, with 2 when the path is
not a directory, and with 0 otherwise. Warnings alone do not change the exit status.
`skill_validate_hook.py` exits with 1 for an error, such as a destructive command. A
hardware command is only a warning and exits with 0, so read
[`actuation.status`](#skill_validate_hookpy) in the output.

## Static checks

These tools read files. They start no ROS nodes and build nothing.

### `workspace_checks.py`

Compares declarations between the files of packages, mainly Python ones: console scripts,
install rules (also in `CMakeLists.txt`), parameter files, `package.xml`, remappings, QoS,
`rclpy` keywords and callback signatures, endpoint names, and interface fields. It also
finds a few plain Python defects: a method without `self`, a `while` that cannot end, and
a name that a module does not define.

It reads files and never runs the code. It follows imports and simple names, but it does
not judge most values that the code computes. C++ analysis focuses on QoS declarations. XML
and YAML launch files are not analyzed.

Install rules are checked for whole directories. A `config/` directory that the launch file
needs and no rule mentions is reported. When a rule installs only `config/other.yaml`, a
missing `config/params.yaml` is not. A directory is not judged either when a rule may install
it without naming it, such as `install(DIRECTORY ./ ...)` or `glob('*/*.yaml')`. After a build,
look for the files in the install space.

Before it reports a misspelled endpoint name, the check looks for that name in quotes in the
other files of the packages it scanned: Python, C++ (`.cpp`, `.cc`, `.cxx`, `.hpp`, `.hh`, `.hxx`,
`.h`), YAML, XML, and JSON. A match can hide the warning, because the tool cannot tell how the name is used
there. Comments in Python and C++ do not count; those in YAML and XML do. Other files, such as
`.xacro` or a source outside every package, are not searched.

Some checks use rules common to the supported ROS 2 distributions: a callback signature or
an `rclpy` keyword is reported only when it fails on all of them. Import and interface
findings can also reflect the package version installed in your environment. For example,
`from launch_ros.actions import PushROSNamespace` gives a warning when the installed
`launch_ros` is from Humble, and none when it is from Jazzy.

It skips every directory that holds a `COLCON_IGNORE`, `AMENT_IGNORE`, or `CATKIN_IGNORE` file,
and each directory given with `--exclude`. `--full` lifts the limits on the number of packages
and files, but not these exclusions.

Run `launch_validator.py` as well: the Claude Code plugin adds its errors to this check,
but this command does not, also with `--full`. No finding is not a pass. The
[skill contract](SKILL_CONTRACT.md#workspace-check) lists each check.

### `qos_audit.py`

Pairs the publishers and subscribers in `rclpy` and `rclcpp` code by topic and message
type, and compares their QoS under the request/offered rules of DDS.

It compares endpoints across the input tree, except for what is listed under "Directories"
below. Run it separately for workspaces that are deployed independently; `workspace_checks.py`
keeps workspaces with their own `src/` apart.

- **Topic names.** A pair is confirmed only when both sides use the same absolute name,
  such as `/scan`. The same relative (`scan`) or private (`~/scan`) name gives a potential
  pair, because namespaces and remappings are not resolved. `/scan` and `scan` are never
  paired.
- **Values it cannot resolve** are reported as unresolved and never guessed. A Python
  profile that is modified after construction is not judged from its constructor. A change of a
  shared `rclpy` profile counts for the whole file in every spelling, `qos_profile_sensor_data`,
  `QoSPresetProfiles['SENSOR_DATA'].value` or
  `QoSPresetProfiles.get_from_short_key('sensor_data')`; a computed name stands for all of them. A Python
  name that several statements bind is unresolved, also when one of them is in another
  function (`global`, `nonlocal`) that is never seen to be called. The names inside a value
  are read where the value was made, and a name counts as `rclpy`'s only through an import.
  What a star import brings is not looked up: it can replace a name above it unseen.
  A policy counts only under a name that `rclpy` defines: `ReliabilityPolicy.reliable` is
  unresolved.
- **Python calls.** `create_lifecycle_publisher` counts as a publisher, active or not. The object
  that a call is made on is taken for a node. Where the file shows that the call reaches a method
  written in the same file, as `self.create_publisher` does in a class that defines
  `create_publisher`, the endpoint is unresolved, unless that method passes message type, topic,
  and profile on to `super()` as it got them. So is a call whose arguments do not fit those of
  `rclpy` in any supported distribution, such as one with the profile given twice. A
  `publisher_class` is right for `create_publisher`, but `create_lifecycle_publisher` raises
  `TypeError` for every class. That endpoint is unresolved unless the value is certainly `None`,
  which Kilted and later accept and Humble and Jazzy refuse.
- **C++** is read without a compiler. Joined lines (a backslash at the end), comments, string
  literals with their escapes, and integer literals have the meaning they have in C++. Code that a
  condition with one literal turns off, such as `#if 0`, is left out; the literal is an integer,
  `true` or `false`. For any other condition, as in `#ifdef DEBUG`, all its groups are read, so the
  audit can pair two endpoints that are never built together. Macros are not expanded: a
  `create_publisher` call in a `#define` counts once, where it is defined. A policy is taken only
  from an enumerator, such as `rclcpp::ReliabilityPolicy::BestEffort` or
  `RMW_QOS_POLICY_RELIABILITY_BEST_EFFORT`; a variable, a condition, a cast, a namespace alias, or
  a name from `using enum` is unresolved. An rmw profile, an `RMW_QOS_POLICY_*` constant, and a
  policy type such as `ReliabilityPolicy` count without `::` or `rclcpp::` too, unless the file
  declares something else of that name in reach: a local variable, a parameter, a class member, a
  type, an enumerator, an alias, or a macro. Then the QoS is unresolved, and
  `::rmw_qos_profile_default` still means the one of rmw. A call is also unresolved when its end is
  not found, for example because both groups of an `#ifdef` open the same block. A comma between
  template arguments does not separate the arguments of a call; `a<b, c>(d)` is taken for a
  template. `QoS(10)` or `SensorDataQoS()` without `rclcpp::` counts only where the same file has
  `using rclcpp::SensorDataQoS;`, `using namespace rclcpp;`, or an alias of that name for a class
  of `rclcpp`, and no function, variable, or type of that name hides it. A `using` in an included
  header is not seen, so the QoS is unresolved.
- **`qos_overrides` in YAML files** are listed as candidates and not applied. Nested keys, dotted
  keys (`qos_overrides./scan.publisher.depth: 5`), and a mix of both give the same candidate. If a
  file gives one policy two different values, the audit does not choose: `repeated` lists them.
- **Directories.** It skips `build`, `install`, `log`, `.git`, `__pycache__`, and
  `node_modules`. It has no option to exclude others and ignores `COLCON_IGNORE`. It does not
  descend into symlinked directories, and does not say so: pass the linked directory itself to
  check its contents. A symlink to a single file is read. `skipped_files` in the `--json` output
  lists a directory that it could not open.

It exits with 1 for a confirmed QoS incompatibility or type conflict, with 2 when the path
cannot be read, and with 0 otherwise. So 0 does not mean that all endpoints are compatible, or
that every file below the path was read.

With `--strict`, each of these also gives 1:

- a potential pair, also a compatible one;
- an endpoint with an unresolved topic, type, or QoS, with or without a counterpart;
- a pair that was not compared, or whose result depends on a system default or an override. This
  is common: a profile given as a plain depth, such as `10`, leaves liveliness to the middleware;
- a possible type conflict;
- a file or directory it could not read, and a file with publishers, subscribers, or
  `qos_overrides` that it could not parse;
- a path without Python, C++, or YAML files.

An endpoint without a counterpart is only listed as unpaired. When its values are resolved, it
does not change the exit status: `/scan` in one file and `scan` in another give 0, also with
`--strict`.

### `qos_checker.py`

Compares an offered QoS profile with a requested one. The verdict and the exit status
follow the request/offered rules of DDS. `--dds-vendor zenoh` only adds a warning and
changes neither:

- `--pub best_effort --sub reliable`: `INCOMPATIBLE`, exit status 1.
- `--pub best_effort --sub reliable --dds-vendor zenoh`: `INCOMPATIBLE`, exit status 1.
- `--pub reliable --sub reliable --dds-vendor zenoh`: `COMPATIBLE`, exit status 0.

`rmw_zenoh_cpp` does not refuse a match because of QoS, so two endpoints can match there
although this tool reports `INCOMPATIBLE`. With any middleware, a match still needs the
same topic and type, discovery, and a working network. It says nothing about delivery,
latency, or how recent the data is.

### `rosbag2_qos_checker.py`

Compares the QoS recorded in a bag with a subscriber's, under the same rules of DDS. Give the
subscriber's profile with `--sub`:

```bash
python3 scripts/rosbag2_qos_checker.py path/to/metadata.yaml --sub reliable
```

Without `--sub`, the tool lists the recorded profiles and compares nothing, so an exit status
of 0 says nothing about compatibility.

With `--sub`, it exits with 1 when the DDS rules make a recorded publisher incompatible with
the subscriber. A topic is inconclusive when no mismatch is established and a deciding policy
is unknown. That gives 1 only with `--strict`, which needs `--sub`.

An input error also exits with 1, with or without `--sub`: a missing file, an empty path, invalid
YAML, a file without a list of topics, or an invalid `--sub` profile. An empty `--sub ""`, as from
a variable that is not set, is an invalid profile too. The tool then writes the reason to
stderr and prints no JSON. In a script, look for the JSON before you read 1 as a mismatch. An
empty list of topics is a valid bag and gives 0. Options that do not fit together exit with 2.

A key written twice in one mapping counts as invalid YAML, because rosbag2 and Python would read
different values of it. If that happens inside the QoS text of one topic, only that topic is
inconclusive.

A policy counts as rosbag2 reads it: a number, quoted or not, or a lowercase name such as
`best_effort`. The form of `history` decides the form of the other policies, so a name beside
`history: 1` is not established. Up to metadata version 8 the profiles are a list inside a string,
from version 9 on a plain list; rosbag2 after Humble reads no other form, and such a topic is
inconclusive. Without a version, both forms are read. Two things are read that rosbag2 does not
know: the name `manual_by_node`, and durations in whole nanoseconds or as `{sec, nanosec}`.

If rosbag2 after Humble cannot read some field of a profile, for example because `depth` is `10.0`
or `deadline` is missing, a warning names the first one. The verdict stays, because it is about the
recorded publisher, but the bag may not open.

It judges the publishers as they were recorded. What `ros2 bag play` offers can differ.

### `launch_validator.py`

Finds selected defects in Python launch files, such as duplicate node names. It does not start
the launch file.

It reports a file that Python cannot compile, and a `generate_launch_description` that the launch
loader cannot use. The loader calls it without arguments and expects a launch description, so a
required parameter, `async def` or `yield` is an error. So is a function that returns `None` on
every path: without `return ld` at its end, or with `return ld.add_action(...)`, launch gets no
description. A function that may return something else on one path is not reported. When the name may come from
`from my_package.common import *`, the tool reports nothing about it: it does not read the other
module.

Two nodes with the same name, namespace and conditions are an error when one of them never starts
without the other. That includes an entry point that calls the same function twice when the
function returns one node.
The tool follows the paths of a function for this: `if` expressions, `match`, `try` with every
statement that may fail, `except*`, `finally`, and loops. Two nodes of which only one can start,
such as a fallback in `except ImportError`, are a warning, and so are two that each may start
without the other. It says nothing about several nodes that one place in a loop creates.
A function of another module, a method, or a function that sets a condition or a namespace may
place each node elsewhere, so two nodes that go through different calls of this kind are a warning.

Two conditions count as the same, or an `IfCondition` and an `UnlessCondition` as opposite, only
when their text is the same and has one value. A variable, a dict item or an attribute that changes
between the nodes makes the finding a warning, and so does an action that sets the launch
configuration there, such as `SetLaunchConfiguration` or `launch_configurations=` of a group. The
tool does not count `launch_arguments` of an included file, a dict that is changed through a second
variable, or the turns of a loop: an `IfCondition` and an `UnlessCondition` in one turn are opposite.

It works out the namespace of a node as `launch` does. It counts what `PushRosNamespace`, a group
with `scoped=False` or `forwarding=False`, and a launch configuration named `ros_namespace` do to
the nodes behind them, and leaves out what a fixed condition such as `IfCondition('false')` turns
off. The order in which the actions run decides, not how the list is written: a list literal,
`append()`, `extend()`, `+=`, and `add_action()` give the same result. When the tool cannot work out
that order, for example for a list that another function fills or that is used through `reversed()`
or a slice, the finding is a warning. When a launch argument decides the namespace that is pushed,
nodes behind the push are reported only when they certainly share it. A namespace that depends on a
condition is an error only when the names are equal for each outcome, otherwise a warning. An event
handler starts its nodes outside of the group around it; on Humble a `TimerAction` does so too. A
node without a namespace counts as one in `/`. A component container counts as a node; the names of
components are not compared. A second copy of a node that `OnProcessExit` starts after the first one
has ended is at most a warning. The tool does not open included files: `launch` keeps a namespace
that an included file pushes outside of a group for everything behind the include, and the tool does
not see this.

It reports arguments that make a constructor of `launch` or `launch_ros` raise `TypeError` in
every supported distribution: a required argument that is missing, a positional argument too
many, a parameter that gets two values, and `cmd` for a `Node`, which sets it itself. It decides
this only from what the call shows. A dict that is written behind `**` counts; a dict in a
variable, a list written behind `*`, and a misspelled keyword are not reported. For `IfCondition`
and `UnlessCondition` it also reports a value that is neither text nor a substitution, such as
`True` or `not use_sim`, a bare word such as `'use_sim'`, and the wrong name `predicate`. A fixed
text such as `'true'` is a warning that says whether the action runs. For `DeclareLaunchArgument`
it reports empty `choices`, a text `default_value` that is not one of them, and a default that is a
number or a bool; `launch` refuses all three. Choices that are computed or held in a variable are
not judged.

It looks at the path of `IncludeLaunchDescription` when the call writes it out as text. An
absolute path that does not exist, that cannot be read, or that is not a file is a warning. A
relative path is always a warning, because `launch` opens it from the directory in which
`ros2 launch` was started. A file that includes itself, also through a link, is an error when the
file builds that include each time it is loaded; a `condition=` does not prevent the loop. When
Python code can leave the include out, or the condition stands in an `OpaqueFunction`, it is a
warning. The tool does not read a path that is made from `__file__`, `ThisLaunchFileDir()` or
another substitution, or a source that a variable holds.

A comment `# noqa` or `# launch-validator: disable` silences the findings on its line. `# noqa`
with a code of another tool, such as `# noqa: E501`, does the same, so check such lines for launch
errors as well. For a call over several lines, the comment belongs on the line where the finding
is, which is usually the first line of the call. The same words in a string silence nothing. This
also applies to the errors that the workspace check takes from this tool.

A directory scan checks every `*.launch.py` file, and a `*_launch.py` file when it looks like
launch code. It skips `build`, `install`, `log`, `node_modules`, `__pycache__`, and hidden
directories, but not those with `COLCON_IGNORE`.

It does not descend into symlinked directories either: pass the linked directory itself to check
its contents. A symlink to a single launch file is checked. A directory that it cannot list is an
error that names it, and the exit status is 1. The number of files in the report counts only
those that were checked.

Only Python launch files are supported. A scan skips XML and YAML launch files. If you pass one
directly, the tool says so and exits with 1. `ros2 launch <file> --show-args` loads such a file
without starting it.

### `skill_validate_hook.py`

Inspects source files and command strings, including `ros2` commands that can move
hardware. It is a best-effort guard, not a security or safety boundary. When it runs as
a hook, it gives source advice only with confirmed ROS context, and it refuses
destructive commands such as `rm -rf /`.

`actuation.status` says what is known about moving hardware. An exit status of 0 does not mean
that a command is safe.

- `detected`: at least one finding, with `confidence` `high` or `low`.
- `not_evaluated`: no finding, but at least a part could not be judged.
- `none`: no finding, and nothing that the analysis knows it could not judge.
- `off`: this analysis is turned off. The other checks, such as the one for destructive
  commands, still run.

A command can hold both a finding and a part that could not be judged. Then `status` is
`detected`, and `reasons` lists what was not judged, so read the three fields together. In `ask`
mode, the plugin asks for a high-confidence finding and for any part that was not judged, also
beside a low-confidence finding. A low-confidence finding alone is only reported.

The analysis works from names, so `none` is no permission to run a command. It misses, among
others, `ros2 launch`, a program started by its path, and topics of your own application. It also
reports commands that only might move hardware: every `ros2 run controller_manager spawner`, also
for `joint_state_broadcaster` and with `--inactive`. See the
[known gaps](SKILL_CONTRACT.md#commands-that-can-move-hardware).

The manual check also honors `ROS2_SKILL_ACTUATION=off`. `ask` changes nothing here: only the
Claude Code plugin asks for confirmation.

## Package generation and launch

### `create_package.py`

Generates C++, Python, interface, and hardware interface packages. Build the result in
the target distribution.

- A C++ package gets a `LifecycleNode`. A Python package gets a plain `Node` unless you add
  `--lifecycle`. Both get a launch file, parameters, and node tests, but no launch test.
  `colcon test` runs them all.
- A hardware interface package is a simulation template for `ros2_control`. It ignores commands
  that are not finite or that come while the hardware is not active, starts at the
  `initial_value` of the URDF, and has no launch file. It adapts to the installed `ros2_control`,
  so a package that includes its header has to link its CMake target.
- It rejects names that it can show will not build or import, such as a C++ package named
  `main`, or a Python package named `flake8`, which its own lint tests import. When a C++
  compiler is installed, it also rejects names that the system headers declare, such as
  `signal` or `index`. It does not check names of the ROS C libraries, such as `rcl_init`,
  or of Python modules that only some distributions import, such as `typeguard`. A name that ends
  with an underscore is refused for Python packages, and for C++ packages with `--robots`. For other
  C++ and hardware packages, a note says that their own `xmllint` test fails with such a name. A note
  also appears when a name check depends on the host and cannot decide.
- `--maintainer-email` takes only an address that the ROS build tools accept in `package.xml`:
  `name@domain.tld` in ASCII. They cannot read a package with `dev@localhost`.
- `--force` overwrites every file that the selected options generate, including your edits,
  and does not warn about them. Commit or back up your changes first. Other files are kept.
- When `--force` fails, or you press Ctrl+C, it puts back the files that it changed and exits with 1
  or 130. A read-only file, or a directory that is too full for a copy of the files that change,
  stops it before the first change. If a file cannot be put back, or the run was killed, the
  old files are in `.create_package-backup/before` in the package. The error names that
  directory, and the next `--force` stops there until you delete it. For a package directory that
  is read-only itself, the backup is a directory `create_package-backup-*` in the temporary
  directory of the system. The next `--force` finds it there if `TMPDIR` is the same.
- Do not edit the package while `--force` runs. If another program saves a file in that time,
  `--force` stops and leaves the file as it is when it sees the change: in a file that it has not
  written yet, in one that it has replaced, and in a new one. The error names these files. The check
  and the write are two steps, so a change between them can be lost, most likely in a read-only
  directory, where the file is overwritten in place. So can a change to a new file while
  `--force` writes it. A file is missing for a moment while it is replaced.
- On one computer, only one `--force` at a time can write to a package. A second one stops before
  its first change, also when it uses another path or temporary directory. On Windows, and on a file
  system without `flock()`, `--force` refuses a package directory that is read-only.
- `--force` keeps the mode and owner of a file. If the file has another hard link, that link
  keeps the old content. Where the file could only be overwritten in place, as in a read-only
  directory, `--force` refuses to change a file that has another hard link. `--force` also refuses
  a package that contains a symbolic link or a Windows junction.
- A new package appears only when it is complete.
- A new version of the generator changes no existing package. The README of a new hardware
  interface package lists what to take over by hand into one from version 0.2.0 or older.
- `--force` never deletes your files. When it finds the files of an earlier generation that the
  selected options no longer create, such as after dropping `--robots`, it writes nothing
  and lists them. Adding an option does not stop it.
- `--sros2` adds one SROS2 enclave per launched process, for C++ and Python packages.

### `launch_supervisor.py`

Runs an authorized launch file and handles SIGINT itself. It needs POSIX and a sourced
ROS 2 environment. It starts real processes, and it is not a hardware stop. Code that calls its
`run_service()` gets back its own SIGINT handler and wakeup file descriptor.

## Claude Code hooks

The plugin starts these scripts. [SKILL_CONTRACT.md](SKILL_CONTRACT.md#claude-protocol-adapter)
describes their behavior and output.

### `claude_hook.py`

Adapts the reports to Claude Code's hook transport. It never grants permissions. When the
agent is about to finish, it can continue the turn once, to hand over workspace findings
and tests of changed packages. It can ask for confirmation when
`ROS2_SKILL_ACTUATION=ask` is set.

It no longer asks for the tests of a package once it has seen a command that starts them. The
command is recorded before it runs, so the record does not show whether it was allowed, ran, or
passed. Read the test output for that.

It asks only for Python tests: files named `test_*.py` or `*_test.py` directly in the `test/` or
`tests/` directory of a package. The usual ament lint tests, such as `test_flake8.py`, do not
count. It does not find C++ tests or tests in subdirectories, so a turn that ends without this
request does not show that a package has no tests, builds, or passes them. The
[skill contract](SKILL_CONTRACT.md#workspace-check) has the details.

With a usable session record, the same workspace finding is handed to the agent at most
once. A finding previously shown only to you can be handed over later if its package
changes during the session.

### `skill_workspace_hook.py`

Combines the cross-file checks of `workspace_checks.py` with the errors of
`launch_validator.py`. It is a report, not a gate: it exits with 0 also when its `status` is
`fail`. Its size and time are limited, and a partial run says so. An argument other than
`--help` is refused with 1, and nothing is checked.

`ROS2_SKILL_WORKSPACE_EXCLUDE` leaves directories out of this check only.

`SKILL_WORKSPACE` must name an existing directory that can be listed. Otherwise this check and
`skill_stop_hook.py` check nothing, still exit with 0, and name the path in `checks_skipped`.
A `~` is expanded by the shell, not by them.

### `skill_stop_hook.py`

Checks the launch, package, and Nav2 files that Git lists as modified or untracked, also in
submodules and repositories inside the workspace. In a clean repository there is nothing
to check.

Files that belong to no repository are candidates whether they changed or not, and so are all
files when Git is missing or cannot answer. Depth limits that search, but not the files Git
lists. Time and skipped directories such as `build/` limit both, and a run that ends early
says so. A file or directory that cannot be read is named in `checks_skipped`.

It is advisory and does not replace a build. It exits with 1 when there are errors, and also
for an argument other than `--help`, with which it checks nothing.

Automatic runs skip launch files and package manifests that do not belong to ROS. Setting
`SKILL_WORKSPACE` turns this filter off, so unrelated files such as `deploy.launch.py` or a
PEAR `package.xml` can then produce findings.

`SKILL_RUNS_LOG` makes it append to a log. Leave it unset or blank for read-only work:

- `0`, `false`, `no`, or `off`, in any letter case, writes no log.
- `1`, `true`, or `yes`, in any letter case, writes `.skill-runs.log` in the root of the workspace.
- Any other value is a file path. An absolute path is used as it is, and a relative one starts at
  that root. Write `./off` for a file with one of the names above.

A log that cannot be written is not reported. It does not change the result of the check.

## Installation

### `install_skill.py`

Installs and verifies the portable skill. It changes no client settings and registers no
hooks. Unlike `create_package.py --force`, its `--force` replaces the whole directory and
stops when it detects local changes; see
[replacing an installation](CLIENT_COMPATIBILITY.md#replacing-an-installation). The options
`--check-runtime`, `--record-copy`, and `--local-files` are for `install.sh` and `install.ps1`,
which run them on the copies they make and replace.

### `validate_skill.py`

Checks the metadata, local paths, and packaging of this repository or of an installed copy.
It does not show that a client activates the skill. The version of the skill is required,
and without `--portable` the two plugin files must have the same one. With
`--check-sources` it also checks the recorded review dates of the sources. A date in the
past means that the planned review is due, not that the content is wrong or a link is
broken.

It compares the version of `SKILL.md` with those of `plugin.json` and `marketplace.json`. The
versions in the README, the changelog and the evaluation files are not read by this tool; the test
suite compares them.

For this repository:

```bash
python3 scripts/validate_skill.py --check-sources
```

For an installed copy, give the path of its directory:

```bash
python3 scripts/validate_skill.py --root /path/to/ros2-engineering-skills --installed --portable --check-sources
```

Without `--check-sources`, a copy with an overdue review passes. With `--overdue warn`, the
review is reported as a warning.

## Evaluation and maintenance

These tools are for developing the skill. None of them runs a model.

### `eval_runner.py`

Checks the evaluation fixtures, or scores supplied text by its words. It does not judge
whether an answer is correct. See [EVAL_WORKFLOW.md](EVAL_WORKFLOW.md).

`--parity` compares captured answers with and without the skill and adds a record to
`evals/history/`, also when there is no data to score. In an installed copy it writes no
record, because the new file would count as a local change and stop a normal update.
`--history-dir PATH` keeps the history elsewhere, and `--no-history` writes none.

```bash
python3 scripts/eval_runner.py --parity --history-dir ~/skill-eval-history
```

### `verify_eval_capture.py`

Requires complete paired captures whose hashes match. It checks integrity, not
authenticity or quality. See [EVIDENCE_CAPTURE.md](EVIDENCE_CAPTURE.md).

```bash
python3 scripts/verify_eval_capture.py /path/to/capture.json --suite evals/benchmark_suite.json
```

### `benchmark_capture.py`

Fills the paired manifest, fixes the run order, builds blinded grading sheets, and
scores pairs. It grades nothing itself. Exit code 2 means that the call or the
experiment was refused, 1 that a file could not be read or written. See
[BENCHMARK_RUNBOOK.md](BENCHMARK_RUNBOOK.md).

### `measure_context.py`

Counts the selected skill body with named tokenizers. Client wrappers and references
that are loaded on demand are not included. See [CONTEXT_BUDGET.md](CONTEXT_BUDGET.md).

## Version numbers

The JSON `version` that the three hooks print is the version of the report contract, not
of the skill. It changes only when that contract changes. A tool's own `--version`, where it
has one, follows the same rule for its interface. `bundle_version` is the release of the
installed copy that wrote the report, or `null` when it cannot be read.
