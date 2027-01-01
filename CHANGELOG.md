# Changelog

All notable changes are documented here.

## 1.14.0 - 2027-01-01

Source bundle version 1.14.0. This release corrects defects that an audit of
1.13.1 found: errors reported for correct code, defects that were not reported,
and cases in which the package generator, an installer or the benchmark tools
could lose files or grades. Each tool defect was reproduced, or checked against
the upstream release it names, before it was changed. The ROS container gates
run in CI, which reports each one as executed, skipped or excluded per
distribution; a skipped or excluded distribution is not counted as passed.
Every reference gate is executed on Humble, Jazzy, Kilted and Lyrical; on
Rolling the gates that start nodes are excluded and the others are executed;
none is skipped. Every step of the core suite is executed on Humble, Jazzy,
Kilted and Lyrical; on Rolling the steps that create a node or load the DDS
middleware are excluded and the others are executed.

Read the upgrade notes before you update: some code that passed before is now
an error. The detailed record of every change follows the known limitations.

### Highlights

- **Workspace check.** Callbacks, message types, nodes and functions are looked
  up by the scope rules of Python, so a local name that happens to match no
  longer causes an error, and a comment or an unused name no longer hides one.
  Imports, manifests, install rules, console scripts, parameter files and remap
  rules are read more like Python, CMake and `rcl` read them.
- **Launch check.** Duplicate node names are compared in the namespaces that
  `launch` gives the nodes. The order in which the actions run decides, however
  the list of actions is filled. Groups, conditions, event handlers and
  component containers count. An entry point that the launch loader cannot use
  and constructor arguments that raise `TypeError` are errors.
- **QoS tools.** The audit resolves more Python names and C++ literals, and
  reads publishers made with `create_lifecycle_publisher`. It gives no verdict
  on a call that `rclpy` refuses or on a C++ profile or policy name that the
  file itself declares as something else. Recorded profiles are read the way
  rosbag2 reads them.
- **Stop hook.** Every reason why something was not checked is given, and the
  report names the directories that the search left out. Changed packages are
  followed under any name, in nested repositories and after an update in the
  middle of a session. Session records of 1.13.1 are still read.
- **PreToolUse hook.** An edit is checked in the file as it leaves it. More
  commands that can move hardware are recognized, such as `ros2 run
  controller_manager spawner` and more controller topics.
- **Installers.** `install.sh --force` and `install.ps1 -Force` keep an
  installation with local changes as a backup instead of deleting it.
- **Package generator.** A new package appears only when it is complete. A
  failed or interrupted `--force` puts the old files back, two runs cannot
  write to one package at the same time, and a file that another program saves
  during the run is left alone when the change is seen.
- **Benchmark and evaluation.** Records and grades are bound to the prompts,
  files and thresholds that were used. `grade-sheet --force` keeps the earlier
  grades until the new files are marked as complete.
- **Reference examples.** The camera, point cloud, transform, simulation, fleet,
  navigation, real-time, service client and action client examples are corrected
  for each distribution. The real-time executor ends without `cancel()`, which
  can throw.
- **Tests and CI.** The unit tests of each Python version run in three jobs,
  with a check that every test file ran once. More examples are compiled and run
  against the installed ROS packages.

### Upgrade notes

Code that can now get an error:

- A launch file whose `generate_launch_description` returns `None`, needs an
  argument or contains `yield`, that Python cannot compile, or that gives a
  `launch` constructor arguments it refuses, such as `OpaqueFunction(setup)`.
- Two nodes that certainly get the same full name, also through
  `SetLaunchConfiguration('ros_namespace', ...)`, a component container, or a
  function that is called twice.
- A `__str__` or `__repr__` that can end without a `return`, an `async def`
  called with a keyword it does not take, a `publisher_class` given to
  `create_lifecycle_publisher`, a relative import of something that does not
  exist, and a broken console script in `setup.cfg` or `pyproject.toml`.

In the Claude Code plugin such an error can keep a turn open until it is fixed.
`docs/TOOLS.md` says how to silence a finding of the launch check. There are
also new warnings, for example for a remap rule that `rcl` refuses.

Behavior that changes:

- `ROS2_SKILL_ACTUATION=ask` asks for more commands: for every controller
  spawner, also for `joint_state_broadcaster`, with `--inactive` and with mock
  hardware. The default mode `advise` warns about the same commands.
- `--force` and `--discard-local-changes` are different. With `install.sh
  --force` or `install.ps1 -Force`, files that you changed or added in the
  installation are kept in a backup, and its path is printed. Only
  `--discard-local-changes` (`-DiscardLocalChanges`) together with `--force`
  deletes them. `install_skill.py --force` still stops when it finds local
  changes. `create_package.py --force` overwrites your edits in the files that
  it generates, so commit them first.
- `create_package.py` refuses a maintainer email that the ROS build tools cannot
  read, such as `dev@localhost`, and package names that cannot build or whose
  tests cannot run, such as `main`, `signal` (C++) or `flake8` (Python).
- An `eval_runner.py --parity` deprecation streak starts again. With the default
  setting, three new runs are needed. The old records stay in the files.
- An empty option value, as from an unset shell variable, is now an error in
  most tools instead of the current directory.

What you need to do:

- Claude Code plugin: run `claude plugin marketplace update
  ros2-engineering-skills`, then `claude plugin update
  ros2-engineering@ros2-engineering-skills`, and start a new session. Without the
  first command the second can report the old version as up to date.
- Codex, Cursor and Gemini CLI: run `git pull` in your clone and repeat the
  install command with `--force`, for example `python3 scripts/install_skill.py
  --client codex --force`. Then run it with `--verify` in place of `--force`.
- `install.sh` or `install.ps1`: a copy made by 1.13.1 or earlier has no record
  of its files. The first update therefore keeps it once as a backup, unless it
  equals the new copy. Take over what you need, then delete the backup.
- An update changes neither packages that an earlier version generated nor code
  that was copied from the references. In a hardware interface package, take over
  the changes that the README of a newly generated one lists. On Humble this is
  important: the old template accepted a command that was written before the
  hardware was active. Compare copied examples with the current references.
- Finish a benchmark that is in progress with the version that started it.

### Known limitations

- `create_package.py --force` checks a file and then writes it. A change that
  another program makes between these two steps can be lost. Do not edit the
  package during the run.
- The lock of `create_package.py --force` holds on one computer. Runs on several
  computers that share a network directory are not kept apart. On Windows and on
  a file system without `flock()`, a package directory that is read-only is
  refused. `benchmark_capture.py add-run` needs a file system with file locks.
- The C++ part of the QoS audit does not read included headers, so it does not
  notice a profile or policy name that a header declares as something else.
- The launch check does not run the file. When only one branch or a helper
  function pushes a namespace, a real duplicate can be a warning or not be
  reported at all. Two groups that each push the same launch argument are not
  compared. Included files are not opened.
- The hardware command check matches names. It does not see `ros2 launch`,
  `ros2 bag play`, a program started by its path, or commands inside a script
  file. It is advice, not a safety function.
- A generated C++ package with a name of 24 or more characters, or a hardware
  interface package with 29 or more, can fail the line length test of its own
  linters, as in 1.13.1.
- `verify_eval_capture.py` accepts a completed run that also has an `error` text,
  which only a record written by hand or by another tool can have.
- Not run for this release: any robot, hardware, CAN or EtherCAT device; any
  microcontroller; Gazebo itself; the preregistered model benchmark; the hooks in
  an interactive client session; and `install.ps1` on a local Windows machine,
  where only the Windows jobs of CI ran it.

### Versions of the tools

`workspace_checks.py` 0.6.0; `launch_validator.py`, `qos_audit.py`,
`qos_checker.py`, `rosbag2_qos_checker.py` and `create_package.py` 0.3.0;
`install_skill.py` 0.4.0; `eval_runner.py` 1.3.0; `benchmark_capture.py` 0.2.0;
`launch_supervisor.py` 0.1.1. The hook-report contract is 1.11.0.

### Added

Workspace check (`scripts/workspace_checks.py`):

- `install_scripts` or `script_dir` in `setup.cfg` that names the directory of
  another package, as after renaming a package, is reported (check
  `entry-point`).

Installers and skill validation:

- `install.sh --discard-local-changes` and `install.ps1 -DiscardLocalChanges`,
  only with `--force`: delete the previous installation with its local files,
  as before. `--dry-run` says in a `previous=` line what happens to it.

Evaluation and benchmark tools:

- `eval_runner.py --parity` has `--history-dir PATH`, which keeps the history
  in another directory, and `--no-history`, which writes none and still gives
  the review signal from earlier runs and this one. The report has a field
  `history_not_written` when no record was written.

### Changed

Workspace check (`scripts/workspace_checks.py`):

- A call of an `async def` with a keyword it does not take is now reported, as
  for a plain function: Python raises `TypeError` at the call.
- The contract says how names are looked up and when nothing is said about
  them.
- `returns-none` also reports a `__str__` or `__repr__` that can come to its
  end without a `return`. This is a new error for existing code.
- An unused `lifecycle_msgs` or `LifecycleNode` import, and an `EmitEvent` that
  only emits `Shutdown`, no longer count as managing a lifecycle node. A launch
  file with nothing else now gets the `lifecycle` warning.
- The contract says what counts as evidence, and which files are test code.
- The contract says which dependency tags count as a declaration and when an
  install rule is not judged.
- The contract says that `parameter-name` reads only parameters written
  directly below `ros__parameters`, not those in a group.
- The `parameter-section` message says that the file sets no parameter of the
  node. It no longer says that the parameters stay at their defaults, because
  another file, an argument or `SetParameter()` may set them. The Stop hook
  shows a finding it has shown before once more, because the text is new.

Launch files (`scripts/launch_validator.py`, `scripts/launch_supervisor.py`):

- `launch_validator.py` reports an error when the entry point calls one
  function twice and launch gets the same node, with a literal name and
  namespace, from both calls. A workspace that had this defect now fails the
  check. Nodes that a loop creates in one place are still not counted.
- `launch_validator.py` now also checks the arguments of `OpaqueFunction`,
  `IncludeLaunchDescription`, `PushRosNamespace`, `IfCondition` and
  `UnlessCondition`: a missing required argument and a positional argument too
  many, such as `OpaqueFunction(setup)`, are errors, as they are for the other
  constructors.
- `docs/TOOLS.md` describes how to silence a finding of `launch_validator.py`,
  also that `# noqa` with a code of another tool does it.
- A launch file that includes itself is an error only when it builds that
  include each time it is loaded. When Python code can leave it out, for
  example with an `if`, a loop or an early `return`, the finding is a warning.
- `docs/TOOLS.md` says how `launch_validator.py` finds the namespace of a node,
  and that it does not see a namespace that an included file leaves behind.

QoS tools (`scripts/qos_audit.py`, `scripts/qos_checker.py`, `scripts/rosbag2_qos_checker.py`):

- `qos_audit.py` resolves a module constant in a nested function, a name that a
  function declares `global` and nothing sets again, and a value assigned
  earlier on the same line. These endpoints were unresolved before.

Hooks:

- Any change on a line that already has a reported pattern reports it, also
  when only a comment on that line changes. This is the rule that `global`
  already followed.
- `ROS2_SKILL_ACTUATION=ask` asks more often: for every controller spawner,
  also for `joint_state_broadcaster`, with `--inactive`, and with mock
  hardware. In the default mode `advise`, the same commands now get the
  warning.
- An import that an edit completes (`import other` to `import rclpy`) now
  confirms ROS context, and one that a later edit takes back does not.
- `SKILL_RUNS_LOG` set to `0`, `false`, `no` or `off`, in any letter case,
  writes no log. Before, each made a file of that name; write `./off` for such
  a file.
- The version of the hook reports is 1.11.0. The workspace report has the new
  field `left_out`: each directory the search leaves out on purpose, with the
  reason `excluded`, `ignored` or `link`. No other field changes. Session
  records of 1.13.1 are still read.

Package generator (`scripts/create_package.py`):

- A C++ or hardware package with a name that ends with an underscore builds,
  but its own `xmllint` test fails, because the schema of `package.xml` has no
  such names. `create_package.py` now says so.
- `create_package.py` refuses a maintainer email that is not valid in a
  `package.xml`, such as `dev@localhost` or `a@@b.com`, in every generator
  function too. It used to write a package that the ROS build tools cannot
  read.
- In a generated hardware package the activation fails, and the hardware stays
  inactive, when `read()` has not yet given a finite position for every joint.
  `on_configure()` sets one, so this concerns only code that you change.
- `create_package.py` refuses a Python package with the name of a module that
  `rclpy` or the generated lint tests import, such as `flake8`, `pycodestyle`
  or `pluggy`. Its node or its tests could not run on any distribution.
- For these fixes, every Python file that `create_package.py` writes has two
  new lines at the top. So `--force` over a package of an older version changes
  all of them.
- For a Python package named like a standard library module, the note also says
  that its flake8 test fails on Lyrical and Rolling.
- `create_package.py --force` stops at a read-only file before it writes
  anything, for root as well. It does not touch a file whose content stays the
  same, and it writes a changed file as a new file: mode and owner are kept,
  and another hard link to the old file keeps the old content. It needs space
  for a second copy of the files that change.
- `create_package.py --force` no longer overwrites a file that another program
  saves during the run, when it can see the change. It stops, leaves that file
  as it is, also when it undoes its own changes, and names it. A change between
  the last check and the write can still be lost.
- In a read-only directory, where a file can only be overwritten in place,
  `create_package.py --force` refuses to change a file that has another hard
  link, because the other name would change too. Without one it writes the file
  as before.
- Only one `create_package.py --force` at a time can write to a package, also
  when the package directory is read-only and when the runs use other paths or
  temporary directories. A second run stops before its first change. On
  Windows, and on a file system without `flock()`, a package directory that is
  read-only is refused.

Installers and skill validation:

- `install_skill.py --dry-run` reports `metadata_checked`. It is false without
  PyYAML, which a dry run still does not need.
- `install.sh` and `install.ps1` write `LEGACY_INSTALL.json`, the digests of
  what they copied, into each copy. The next update compares with it.
- Both warn when they replace a hook-free copy of `install_skill.py` by a full
  checkout with hooks, and print the note about hooks also for a copy in a
  `.claude/skills` directory.

Evaluation and benchmark tools:

- `benchmark_capture.py` is 0.2.0. `init` refuses some case ids that worked on
  Linux before: with control characters, or with two ids that differ only in
  letter case or in Unicode form. `add-run` needs a file system with file
  locks.
- `capture.json` has a new field `prompts`, still in schema 2. The verifier
  checks it when it is there and requires it when `harness_version` is 0.2.0 or
  later. Captures of earlier versions and captures written by hand stay valid
  without it. `status` has a new field `unreferenced_files`. An experiment that
  is in progress is continued with the version that started it, as before.
- `eval_runner.py` is 1.3.0. Runs that earlier versions recorded were decided
  by other rules, so a deprecation streak starts again at the first `--parity`
  run with this version: with the default setting, three new runs are needed.
  The old records stay in the files.
- Scores of `eval_runner.py` change for criteria that contain names: an answer
  that has only a part of a name scores lower than before, one that has an
  option, a path or a term in backticks can score higher. The bundled suite
  still passes 18 of 18.
- A script that passes an unset variable to `--eval-name`, `--eval-dir`,
  `--project`, `--target`, `--check-runtime` or `--root` now stops with an
  error.
- A benchmark report of `benchmark_capture.py` 0.1.0 can count too few critical
  failures, because it left a recorded `fail` undecided beside an ungraded
  criterion. Its `true` and `false` values and all criterion outcomes mean the
  same. To compare, count again from its `grades.json`.
- Prompt files of your own suites must be UTF-8. Save a prompt in CP949, Shift
  JIS or UTF-16 as UTF-8 before `init`. A byte order mark is accepted, and the
  recorded hash is still the one of the exact bytes. Records of version 0.1.0
  and records written by hand keep their result.
- `grades.json` and `key.json` of earlier versions have another
  `grading_sha256`. Score them with the harness checkout that started the
  experiment, as before.
- The runbook says that neither `integrity_valid` nor the order of `runs`
  proves in which order the sessions ran. The checks themselves are unchanged.
- `eval_runner.py --parity` refuses to let one history file grow over 20 MiB,
  which no run could read back.

### Fixed

Workspace check (`scripts/workspace_checks.py`):

- A callback, a message type, a node and a function are now looked up where the
  code reads the name, by the scope rules of Python. A local function, a
  parameter, a local import or another assignment of the same name no longer
  causes a false `callback-signature`, `interface-field`, `keyword-argument` or
  `name-mismatch` error, and no longer hides a real one.
- A callback method that the class or one of its methods replaces
  (`self.on_timer = functools.partial(...)`) is no longer judged by its old
  signature.
- A call on `self` in a class inside a node class is no longer taken for a call
  of the outer node. A class of the file that is itself called `Node` is no
  longer taken for the one of `rclpy`.
- `int()` or `float()` of a `ROS_` or `RMW_` variable is also reported when the
  default is written as `default=`, or `os.getenv` and `os.environ` are
  imported under another name. An object of the file's own called `environ` is
  not, nor one that a later star import brings.
- An endpoint whose type is not known is no longer named as the counterpart of
  a misspelled name, and a near name offered with such a type keeps the check
  silent.
- `global main` at module level, which has no effect, no longer causes an error
  for the console script.
- A type that a later `from other_msgs.msg import *` may replace is not judged.
- A comment, a docstring or a string that nothing uses no longer hides a
  finding. This holds for `blocking-call` (`# TODO use MultiThreadedExecutor`),
  `parameter-name` (`allow_undeclared_parameters`, also when it is `False`),
  `scan-ranges` (`range_min`, `nan`) and `lifecycle` (`# TODO add
  lifecycle_manager`, the text of a `LogInfo`).
- A comment in Python or C++ that quotes the misspelled name no longer hides
  `name-mismatch`, and a C++ raw string with the name (`R"(name)"`) now counts
  as a use of it.
- `blocking-call` also reads an `async def` callback and a client that is
  assigned with an annotation. A function that a callback hands to a thread is
  no longer reported.
- A launch file that runs `ros2 lifecycle set` no longer gets a false
  `lifecycle` warning.
- `timer-period` reads the whole number of a rate (`.5 Hz`, `1e1 Hz`, `1_000
  ms`), and leaves ranges, tolerances, fractions, `1,500 ms` and `imu200Hz`
  alone. A rate later in the comment that agrees with the period is enough.
- A timer period of more than 308 digits no longer stops the whole check with
  an `OverflowError`.
- `returns-none` no longer reports a `return None` that cannot run, for example
  under `if False:` or after a `return`.
- The imports and the Python code of a program that is named like a test
  (`testbench.py`, `motor_test.py`) are checked when a console script runs it.
- `create_lifecycle_publisher` is checked like `create_publisher`: a missing
  QoS profile, a wrong keyword and a name that differs slightly are reported.
  So is a class given as its `publisher_class`, which only `create_publisher`
  takes.
- `namespace=None` of a launch node is read as no namespace.
- `class-attribute` judges the class that each name holds, not its spelling,
  and reports an assignment once. It no longer reports a name that belongs to
  another function, and its text no longer speaks of messages for a class that
  is none.
- `interface-field` reports a write to a constant, a default or `SLOT_TYPES` of
  a message, a deleted field, and names such as `msg.Request` that a message
  does not have. It accepts `X__DEFAULT` and `@optional`.
- `interface-field` no longer reports a field that the code asks for first,
  with `hasattr`, `getattr(msg, "x", None)`, `except AttributeError` and the
  like.
- `callback-signature` reports a timer callback that takes a `TimerInfo` and
  something else that rclpy never passes, and any callback with a keyword-only
  parameter without a default. A timer callback with one plain parameter is no
  longer reported in a package that uses the `EventsExecutor`.
- A data file with the name of a missing module (`protocol.yaml`) no longer
  hides `import-name`.
- `import-name` reports relative imports of a module or name that does not
  exist (`from . import absent`, `from .missing import Thing`).
- `import-name` no longer reports a module that the build makes (an
  `Extension`, a version file of setuptools_scm, pybind11,
  `generate_parameter_library`), one of a package that changes its `__path__`,
  or an import under `with suppress(ImportError)`.
- `import-name` also sees the modules that a build puts into a new directory,
  installs as a whole directory or from a list in a variable, or builds for a
  package in a directory of another name (`package_dir`, `PACKAGE_DIR`). Their
  imports were reported as errors.
- `workspace_checks.py` and the hooks read a `package.xml` whose root has a
  default namespace (`<package format="3" xmlns="...">`). The package was left
  out as one without a name, and the Stop check passed its broken launch files.
- A dependency that a condition keeps for ROS 1 (`$ROS_VERSION == 1` or
  `$ROS_VERSION != 2`), and one below `<export>`, no longer counts as declared.
  ROS 2 code that imports a package declared only for ROS 1 gets a warning that
  says so; ROS 1 files of the same package do not.
- `serial_driver` or `mrpt_serialization` no longer counts as the dependency
  for `import serial`, nor `pilz_industrial_motion_planner` for `PIL` or
  `python3-scikit-learn` for `skimage`. Whole names are compared for each
  module of the table.
- A file or data folder that only has the name of a module (`robot_msgs`,
  `serial/readme.md`) no longer hides an undeclared dependency. A module the
  package ships itself no longer gets a warning: one named in `py_modules`, a
  package below `package_dir={'': 'src'}`, or one given to
  `ament_python_install_package(... PACKAGE_DIR ...)`.
- An import below `if TYPE_CHECKING:` is no longer taken for one of the type
  checker when the file gives that name a value of its own. No warning for one
  that never runs: below an alias of the constant, in the `else` of `if not
  TYPE_CHECKING:`, below `if ready and TYPE_CHECKING:` or `if False:`.
- An `except ImportError:` branch excuses only the names it gives a value or a
  flag. One replaced module no longer excuses a second one of the same `try`,
  nor does an annotation without a value or `exit_code = 1`. A class or
  function as the replacement, and a flag such as `BACKEND = 'none'` that the
  `try` sets too, no longer lead to a question.
- No `parameter-name` warning for a QoS override written in one name
  (`qos_overrides./scan.publisher.depth`).
- A comment, `message()`, `find_package()`, `project()`, or a source file such
  as `src/config.cpp` in `CMakeLists.txt` no longer hides that `config/` is not
  installed.
- No warning for a directory that is installed without its name in the build
  file: `install(DIRECTORY ./ ...)`, `file(GLOB ...)`, a file read with
  `include()` or `add_subdirectory()`, `os.walk('.')`, `glob('*/*.yaml')` or a
  list from another module.
- Comments and docstrings in `setup.py` and in launch files no longer hide a
  missing install rule or cause a warning. A `setup.py` without `data_files`
  installs none of the directories, whatever else it names.
- The warning for a directory without an install rule names the file the launch
  file needs, not the first file in the directory.
- A launch file that gives a node the parameter file of another package, a file
  at an absolute path such as `/etc/robot/params.yaml`, or one in the home
  directory no longer gets a warning about the file of the same name in its own
  package. The path is read in order, with the package it starts in.
- No `parameter-section` warning for a node that `__node` renames through
  `arguments`, `ros_arguments`, `remappings`, `SetRemap` or `cli_args`, and no
  `parameter-name` warning from a section of another namespace when `__ns`
  moves the node. A computed log level or port no longer matters.
- The sections of a parameter file are read as `rcl` reads them: below any
  number of namespaces, a node below another node, and a section written twice
  as one. A file with a YAML alias, which `rcl` refuses, is not judged.
- `parameter-name` gives the line of the parameter itself, not of the same word
  in a comment, a text, a group or another section.
- A directory that a launch file names in a path into another package
  (`FindPackageShare('nav2_bringup')`, `'rviz'`) no longer counts as a use of
  the package's own directory.
- `dict(...)`, `Parameter(...)`, a union or a condition with a dict, and a
  starred list with one count as parameters written in the launch file, as
  `{...}` does. A `parameters=` list held in a variable or put together with
  `+` is read too, unless the file changes the list later
  (`parameters.append(...)`).
- Where a module and a package have the same name (`demo/driver.py` and
  `demo/driver/__init__.py`), an import and a console script are checked
  against the one Python really imports, the package if it is installed. A
  script or an import that fails is reported, and a correct one no longer gets
  an error.
- The targets of console scripts declared in `setup.cfg` and `pyproject.toml`
  are checked like those in `setup.py`. Scripts of a package that takes its
  modules from another directory (`package_dir`, `where`) are not judged by a
  directory of the same name in the package root.
- A remap rule whose new name, namespace or node name rcl does not accept
  (`my-output`, `/x//y`, `__ns` without a leading slash) is reported, because
  the node does not start. A computed topic name in the node no longer hides a
  refused rule.
- A `while` loop is no longer reported when its container has a second name
  (`:=`, `match`, `with`, a loop over `[seen]`) or when a call, another
  function or another file may change what its condition reads.
- `other-client` is reported only when the class shows two separate clients.
  Another name of the same client, a property, a wait or a `service_is_ready()`
  elsewhere in the class, in the method that makes the client or through
  `self.clients`, and a client handed to a helper are no longer reported.
- A misspelled endpoint name is also looked up in `.hh` and `.hxx` files and in
  files with an upper case suffix, as the QoS audit reads them.

Launch files (`scripts/launch_validator.py`, `scripts/launch_supervisor.py`):

- `launch_validator.py` and the Stop check passed launch files that Python
  parses but cannot compile, and that `ros2 launch` therefore cannot load:
  `await` in a plain `def`, `break` outside a loop, a repeated parameter or
  keyword, `return` at module level and others. They are now errors at their
  line, in the workspace hook too. The file is compiled, never run. A file that
  the compiler cannot finish, or with `finally` blocks nested so deeply that
  compiling takes seconds, is named as not checked.
- A `generate_launch_description` that requires an argument or contains `yield`
  passed both checks, although the launch loader calls it without arguments and
  needs a launch description back. It is now an error, also through an alias or
  a `lambda`. When the name is bound on every path but only some of the
  functions can be used, the warning no longer says that it is left unset; when
  no path works, it is an error. A decorated `async def` is no longer reported,
  because the decorator may return an ordinary function.
- Launch files that load were reported as missing
  `generate_launch_description()` when they get it from a star import of
  another package, `match`, `except*`, an unpacked tuple, `:=`, `for`, `with`,
  a class, a module-level `__getattr__`, `global`, `globals()` or `exec()`. A
  star import from launch, launch_ros or the standard library does not count,
  and no other files are selected for the check than before.
- A branch that ends in `raise` or `sys.exit()`, such as an `except
  ImportError` that asks to install a package, no longer brings the warning
  that `generate_launch_description` may be left unset.
- The search for the entry point took time that doubled with every nested loop
  at module level and grew with the square of the number of branches (4 s for a
  file of 79 KB). It now grows with the size of the file.
- `launch_validator.py` skipped a directory that it could not list without a
  message and exited with 0. It now reports an error with the directory and the
  reason, and exits with 1. A path below a directory that may not be entered is
  said to be unreadable, not missing.
- An XML or YAML launch file that is passed to `launch_validator.py` was read
  as Python and got misleading errors. The tool now says that the format is not
  supported and names the command that loads it. The exit status stays 1. A
  directory scan still skips these files.
- Two nodes of one name of which only one can start were reported as an error,
  in the workspace hook too: the two sides of a conditional expression or of
  `and` and `or`, the body and the handlers of a `try`, and a node that takes
  the place of another one. They are now a warning. The paths of the function
  decide, so a node that is added before a statement fails and another one in
  its handler, or one in `finally`, stay an error. Below a pushed namespace,
  two nodes of one name that start together are now an error, not a warning,
  also when a conditional expression chooses them.
- `launch_validator.py` missed calls of launch constructors that every
  supported distribution refuses with a `TypeError`: a parameter given by
  position and by keyword, or by keyword and in a `**{...}` that is written in
  the call, and `cmd=` or `process_description=` for a class that sets it
  itself. They are errors now, in the workspace hook too.
- `IfCondition` and `UnlessCondition` were not checked when the text was passed
  as `predicate_expression=`, because the check looked for `predicate=`, a name
  that launch does not have. Both forms now get the same finding, and
  `predicate=` is an error that gives the right name. A text with spaces around
  it is read as launch reads it, and a value such as `True`, `None` or `not
  use_sim` is an error, because launch refuses it.
- The warning about a fixed text in `UnlessCondition` said the opposite of what
  launch does: `UnlessCondition('true')` is never met. The warning now also
  says whether the action runs.
- `# noqa` and `# launch-validator: disable` inside a string hid the findings
  on that line, launch errors in the hooks included. Only a comment counts now.
  Below a form feed or some Unicode separators, a comment silenced the wrong
  line, and warnings had a wrong line number.
- `launch_validator.py` warned about `time.sleep`, `os.system`, `subprocess`
  and file paths in comments and docstrings, and about such calls named in an
  ordinary string. A comment that mentions `FindPackageShare` no longer hides a
  hardcoded path.
- After a run, `launch_supervisor.py` gives back the wakeup file descriptor for
  signals that it found. Before, a program that called `run_service()` and had
  its own event loop no longer got its signals there.
- `launch_validator.py` passed a `DeclareLaunchArgument` that `launch` refuses
  while it builds the description: empty `choices`, a `default_value` that is
  not one of the `choices`, and a default such as `True` or `1` that is not
  text. These are errors now, in the workspace hook too. Choices that the file
  computes are not judged.
- `launch_validator.py` read the path of an included launch file only when it
  was the positional argument of a class with its usual name. It now also reads
  `launch_file_path=`, an import alias, and a list of texts. A symbolic or hard
  link to the file itself is found, a directory is no longer taken for a file,
  and a path that cannot be read is not called missing. The base class
  `LaunchDescriptionSource`, which takes no path there, is left alone.
- A relative path in `IncludeLaunchDescription` was looked up next to the
  launch file, but `launch` opens it from its working directory. An include of
  `main.launch.py` in `main.launch.py` was therefore reported as circular, and
  failed the workspace check, although `launch` may read another file. A
  relative path is now one warning that says so, also when a file of that name
  stands beside the launch file.
- `launch_validator.py` compared node names in namespaces that `launch` does
  not give them, which failed correct files and missed real duplicates. It now
  follows a group with `scoped=False` or `forwarding=False`, a
  `launch_configurations=` argument, `SetLaunchConfiguration`,
  `UnsetLaunchConfiguration` and `ResetLaunchConfigurations` that change
  `ros_namespace`, a nested `LaunchDescription`, and functions that push a
  namespace.
- The result for a namespace that `SetLaunchConfiguration('ros_namespace',
  ...)` or a push sets no longer depends on how the list of actions is written:
  a literal, `append()`, `insert()`, `extend()`, `+=` or `add_action()`.
- A `PushRosNamespace`, group or node with a fixed condition such as
  `IfCondition('false')` is counted as `launch` does it. A push that depends on
  a launch argument is an error only when the names are equal for each value.
- `namespace=None`, `condition=None` and `package=None` count as left out, so a
  duplicate node name beside them is found.
- An absolute namespace replaces the namespaces pushed before it, and `/robot`
  and a pushed `robot` are the same namespace.
- A node that an event handler starts is compared outside of the group around
  the handler. For a `TimerAction` in a group with a namespace, the finding is
  a warning when Humble and later distributions differ.
- `launch_validator.py` did not compare the names of a
  `ComposableNodeContainer` with those of other nodes and containers, although
  `launch_ros` makes it a `Node`. It now does; the names of components are not
  compared.
- A second copy of a node that `OnProcessExit` or `OnShutdown` starts after the
  first one has ended was an error when a variable held it. It is now a
  warning, as it was for a node written in the handler.
- `launch_validator.py` reported an error for two nodes that an imported
  function, a method, or a function that sets a condition may place apart, for
  two entries of a dict of which another function takes one, and for a node in
  a variable that nothing uses. These are a warning now, unless both nodes go
  through the same call.
- `launch_validator.py` compared conditions by their text only. A flag that
  changes between two nodes was taken for one value: an `IfCondition` and an
  `UnlessCondition` that both start their node were not reported, and two nodes
  of which only one starts were an error that stopped the work in the hook.
  Both are a warning now, for a variable, a dict item, an attribute, `next()`,
  `pop()` and a launch configuration that an action sets between the nodes. A
  flag that changes only before or after both keeps its result.
- A `generate_launch_description` that returns `None` on every path passed the
  launch check and the Stop hook: one without `return ld`, with `return
  ld.add_action(...)` or with `return None`. It is now an error, because launch
  has nothing to start. A function that may return something else on one path
  is not reported.
- `launch_validator.py` did not follow a namespace that
  `ld.add_action(PushRosNamespace(...))` pushes for the actions added after it,
  and reported nodes and containers of one name behind it as duplicates. The
  same holds for a node that is given to a function of the file that pushes a
  namespace, and for the nodes added after a call of a function that adds such
  a push: these are now a warning.
- Two robots that such a function puts in two namespaces were an error for
  `launch_validator.py` when a list in a variable holds both. This is now a
  warning.
- Two launch descriptions that are filled with `add_action()` and returned on
  different paths are no longer an error when both have a node of the same
  name, but a warning.
- `launch_validator.py ""` checked the current directory. An empty path, such
  as an unset shell variable, is now an error (exit 1).
- `create_package.py`, `qos_audit.py`, `workspace_checks.py` and
  `eval_runner.py --parity` stopped with a traceback when a path or a name had
  characters that the console cannot show, such as Korean on a Western Windows.
  They now show these as escapes, as `launch_validator.py` and the installer
  do.

QoS tools (`scripts/qos_audit.py`, `scripts/qos_checker.py`, `scripts/rosbag2_qos_checker.py`):

- A profile or topic made at module level was read again with the names of the
  function that uses it. A local `policy = ReliabilityPolicy.RELIABLE` could so
  hide a real incompatibility, or report one that does not exist. The names
  inside a value are now those of the place where the value was made.
- A name that a `match` pattern binds kept its earlier value. It is now
  unresolved, like a name that a loop binds. A type parameter (`def f[T]`)
  hides a name of the module too.
- A name that another function sets through `global` or `nonlocal` kept its
  first value. It is now unresolved, also when no call to that function is
  seen. With `--strict` such a file can now exit with 1 instead of 0.
- A standard profile such as `qos_profile_sensor_data` stayed certain although
  the file changed it through a second name that is global, nonlocal or a class
  attribute (`self.qos.reliability = ...`).
- Any name spelled `rclpy` was taken for the package. A parameter, a variable,
  a class or `from . import rclpy` is now unresolved, with the reason. An
  import below the function, an import with `None` as the fallback and an alias
  of the package are judged.
- A list or generator expression in a class body was read with the names of the
  class, which Python does not do.
- A `:=` in a default value, a decorator or the base classes was not counted as
  a new value of the name in the scope around it.
- A standard profile changed under a name that `from rclpy.qos import *` brings
  stayed certain for the other users of it.
- Python: a misspelt policy such as `ReliabilityPolicy.reliable` or
  `ReliabilityPolicy.BESTEFFORT`, which raises an `AttributeError` in `rclpy`,
  was taken for the policy and gave a certain verdict. Only the names that
  `rclpy` defines count now, with the deprecated `RMW_QOS_POLICY_*` names of
  Humble, Jazzy and Kilted.
- Python: a `create_publisher` or `create_subscription` call that `rclpy`
  cannot take, with an argument given twice, too many, unknown or missing, was
  judged by one of the profiles in it. It is now unresolved, with the reason.
  The same holds for a `QoSProfile` with one argument written twice.
- Python: a shared `rclpy` profile that was changed through
  `QoSPresetProfiles.get_from_short_key()`, a subscript, `getattr()`, a loop
  over the enum or a variable that holds it was judged by its old policies.
  Endpoints that use the profile are now unresolved. Presets that are one
  object in `rclpy`, such as `PARAMETERS` and `PARAMETER_EVENTS`, are treated
  as one.
- C++: `SensorDataQoS()`, `QoS(10)`, `KeepLast(5)` and the options types
  without `rclcpp::` were always taken for those of `rclcpp`, also when the
  file made the name an alias of another class, a function, a variable or a
  parameter. The name now has to be shown by `using rclcpp::...`, `using
  namespace rclcpp`, or an alias in the same file, which is followed. Without
  that, the QoS is unresolved.
- C++: a policy argument was judged by its last word. `.reliability(fast ?
  BEST_EFFORT : RELIABLE)`, a variable called `reliable` and a constant of
  another namespace were so taken for a policy, and an incompatible pair could
  be reported as compatible, or the reverse. Only an enumerator of `rclcpp` or
  `rmw` counts now. A namespace alias, a `using enum` name and a cast are
  unresolved too, so with them a run without `--strict` can exit with 0 instead
  of 1.
- C++: a bracket inside a string, such as `puts(")")` in a callback, made the
  endpoint disappear without a word. A call whose end is really not found, for
  example because both sides of an `#ifdef` open the same block, is now listed
  as unresolved, with the topic and QoS in front of the gap; `--strict` then
  exits with 1.
- C++: the time for a file with many calls that have no end grew with the
  square of their number: 17.6 s of CPU time for 4000, now 0.13 s.
- C++: a string in the place of a depth, such as `keep_last("10")`, was read as
  the depth 10. It is unresolved now.
- C++: a raw string with a prefix (`u8R"(")"`, `LR"..."`) was read as an
  ordinary string, which could hide the endpoints around it.
- C++: an endpoint in a comment that a backslash carries on to the next line,
  or below `#if 0`, was counted. A topic, name or comment mark that a backslash
  splits was not recognised, and the line numbers after a split string were too
  low. Conditions that are one integer, `true` or `false` are now followed.
- C++: escapes in a topic were not decoded, so `"\057scan"` did not pair with
  `"/scan"`. A topic with a NUL, an escape for a character outside ASCII or an
  escape that C++ does not define is unresolved.
- C++: the depth `010` was read as 10; it is 8. Hexadecimal and binary depths
  are read as well, `08` is unresolved, and a number of thousands of digits no
  longer ends the tool.
- Publishers made with `create_lifecycle_publisher` were not listed, so their
  incompatible subscriptions were not found. One with a `publisher_class`,
  which makes `rclpy` raise `TypeError`, is unresolved.
- C++: an rmw profile such as `rmw_qos_profile_default`, an `RMW_QOS_POLICY_*`
  constant or `ReliabilityPolicy` was read as the one of ROS although a local
  variable, a parameter, an enumerator or a type of the file has that name. It
  is now unresolved; `::` and `rclcpp::` still name the one of ROS.
- A call to a `create_publisher` or `create_subscription` that the file itself
  defines, for example in a wrapper class with another argument order, was read
  as the call of `rclpy`. It is now unresolved, with the class and line, unless
  the method hands type, topic and QoS on to `super()` unchanged.
- C++: a comma between template arguments, as in `&on_msg<int, double>`, ended
  the callback argument. The rest was taken for options, and an incompatible
  pair was reported as indeterminate.
- C++: `rclcpp::SubscriptionOptions{}`, `rclcpp::QoS{10}`, `KeepLast{10}` and
  names that begin with `::rclcpp::` are read like the forms with `()` and
  `rclcpp::`.
- YAML `qos_overrides` written with dots, such as
  `qos_overrides./scan.subscription.reliability: reliable`, or partly with
  dots, were not listed as candidates. They are now listed like the nested
  form. A policy that holds a mapping, `publisher.depth: {a: 1}`, was listed as
  an endpoint of its own.
- A policy that a parameter file overrides twice with different values was
  listed with the last value only. The candidate now has both under `repeated`,
  and neither under `policies`.
- A short parameter file whose aliases repeat many `qos_overrides` endpoints
  could use hundreds of megabytes of memory. It is now skipped with a reason,
  like other files that are too large once their aliases are expanded.
- `qos_audit.py ""` audited the current directory. An empty path is now an
  error (exit 2).
- `rosbag2_qos_checker.py --sub ""`, as from a variable that is not set, listed
  the bag and exited with 0. It is now an invalid profile (exit 1), also with
  `--strict`, where it was exit 2. `qos_checker.py --preset` with an empty
  `--pub` or `--sub` is refused (exit 2) like one with a value.
- The warning that a late joiner does not get the last sample told the user to
  request `RELIABLE` on the subscriber. With a `BEST_EFFORT` publisher the two
  then do not connect at all. The warning now names both sides, the suggestions
  say what to change for the given publisher, and the `qos-late-joiner` finding
  of the workspace check says when the publisher is `BEST_EFFORT` too.
- Bag metadata with a key written twice was judged by the last value, while
  rosbag2 reads the first. The file is now refused (exit 1); inside the QoS
  text of one topic, that topic is inconclusive. rosbag2 does not write such
  files.
- `rosbag2_qos_checker.py` reads the recorded policies as rosbag2 does. A
  quoted number (`reliability: "2"`) was not established and now counts, so a
  mismatch is found. `RELIABLE`, a name beside a numeric `history` and the
  reverse, floats such as `10.0`, and one profile outside of a list were
  accepted and are now not established. So is a list in metadata before version
  9 and a string from version 9 on. The infinite durations that Foxy recorded
  are infinite. If rosbag2 cannot read a field, a warning names it.
- `rosbag2_qos_checker.py ""` read `metadata.yaml` of the current directory. An
  empty path is now an error (exit 1).

Hooks:

- The advice on a message type is given at the import, not at a comment,
  docstring or string that names the type. Such a mention used up the advice,
  so the real import got none.
- An Edit or MultiEdit is now checked for `time.sleep()`,
  `spin_until_future_complete()` and `ROS_LOCALHOST_ONLY` in the file as the
  edits leave it, as the `global` check already was. Before, each new text was
  checked by itself: changing `monotonic()` to `sleep(1)` in `time.monotonic()`
  was not reported, a call that a later edit of the same MultiEdit took back
  was, and `replace_all` gave one finding at line 0 instead of one per place.
  The message conventions and the test for ROS context read the edited file
  too.
- A finding on a line that an edit cuts in two is reported, and removing a
  whole line no longer reports the untouched line next to it.
- An edit that only removes text is checked: removing the comment sign from `#
  global x` is reported. It gives no message convention.
- Removed text takes the line break behind it along, as the Edit tool of Claude
  Code does it (observed with 2.1.358). Before, the hook looked at two lines
  where the client leaves one, and the lines below were named one too high.
- A Write no longer names message types that only the old file imported, at a
  line that the new file does not have. The wrong line also used up the one
  time per session that a type is shown.
- Many findings of one kind no longer hide another kind: the hook puts the
  first finding of each kind first, then the message conventions, then the
  repeats, and the plugin passes on 12. A message convention that does not fit
  is shown at a later write instead of being lost for the session.
- A Write with `\r\n` line ends that does not parse is checked for `global` as
  with `\n`.
- Large files with `from x.msg import (` lines that are never closed, or with
  very long lines, no longer run the PreToolUse check into its time limit: 44
  and 11 seconds for 1 MB became 0.3 and 3. A `)` in a comment inside such an
  import no longer hides the types after it.
- `ros2 run controller_manager` with `spawner`, `unspawner`, `hardware_spawner`
  or `ros2_control_node` is reported as a command that can move hardware, in
  every form, and `ask` asks for it. A program name that is not literal is
  reported as not evaluated.
- Publishing to `<name>/commands` with `Float64MultiArray` or
  `DynamicInterfaceGroupValues`, to `<name>/reference` with `MultiDOFCommand`,
  and to `joint_references` or `wrench_reference` of a controller whose name
  ends in `controller` is reported as well.
- Outside a ROS package, the advice of the PreToolUse hook no longer depends on
  how a Python file writes its imports: `import time, rclpy`, `import time;
  import rclpy`, `import sensor_msgs.msg` and `from sensor_msgs import msg`
  count as ROS context, as `import rclpy, time` did. A ROS import in a
  docstring or string no longer gives ROS advice to other Python code.
- The advice for `ROS_LOCALHOST_ONLY` no longer tells you to set
  `ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST` for every value. `0` leaves
  discovery open, so that replacement would have hidden the robot from the
  network. The text now holds for `1` and `0`, says that Kilted removed the
  variable, and does not prescribe anything for a `ROS_DISTRO` it does not
  know.
- The hook and `references/message-types.md` no longer say that `100` is the
  only occupied value of an `OccupancyGrid`: the publisher decides. In a Nav2
  costmap `99` is a collision of the robot center, and a binary grid may use
  `1`. The hook also says that `position` of a `JointState` may be empty.
- `references/message-types.md` no longer says that an action result is
  published: the client asks for it, and the server keeps it for a limited
  time. The default times per distribution are given.
- The changed-file check no longer passes over a launch file, `package.xml` or
  Nav2 file it cannot read, or a directory that it or Git cannot open. One note
  for each reason names them. Before, the result was `pass` without a word, and
  the log counted the file as checked. A file that is gone is still not
  mentioned.
- The workspace check names a launch file it cannot read in the note on unread
  files. Before, it skipped the file or gave the failure as an error in the
  file.
- A changed launch, package or Nav2 file is checked at any depth when Git lists
  it. Before, a file more than 6 directories down was left out without a note.
- A `COLCON_IGNORE` file in an ignored `src/`, or in a clone inside it, no
  longer hides the changes in that clone from the changed-file check. Only what
  colcon itself built or installed is left out. Other directories with the file
  are searched last, so an archive of clones takes no time from the sources.
- An empty `<name>` in a `package.xml` is an error and an empty `<license>` a
  warning in the changed-file check, as `catkin_pkg` refuses both. With
  `SKILL_WORKSPACE` set, this includes manifests that are not from ROS.
- `bundle_version` in the hook reports is read from every usual form of
  `metadata.version`: single quotes, no quotes, a comment, another indentation,
  quoted keys. Before, a portable copy gave null for some of them, and text
  inside another value could be taken for the version.
- The changed-file check and the workspace check take `--help`, which prints a
  text and checks nothing. Any other argument is refused with exit code 1.
  Before, `--workspace DIR` was dropped, another directory was checked, and the
  report said `pass`; with the log on, `--help` wrote to it.
- A file on a disk that does not answer no longer costs the whole report of the
  changed-file check. What was found by the time limit is reported, with a
  note.
- Lifting or adding a directory in `ROS2_SKILL_WORKSPACE_EXCLUDE`, or removing
  or adding a `COLCON_IGNORE`, `AMENT_IGNORE` or `CATKIN_IGNORE` file, no
  longer makes old packages and findings look like the work of the session.
  Before, the turn went on with their tests and with old findings marked as
  new, also those of other packages that refer to them.
- A package is followed in the session whatever its name in `package.xml`. A
  name of more than 81 characters, with a hyphen such as `motor-base`, or with
  a digit in front dropped the package, and no other package made in the
  session was asked for its tests. For a name that no command can hold, one
  note says that its tests are not asked for.
- Findings of parameter files are not called new when PyYAML was missing at the
  start of the session and is there later.
- When `SKILL_WORKSPACE` names a directory that is missing, is a file or cannot
  be listed, the workspace check and the changed-file check name it in
  `checks_skipped`. Before, both gave an empty `pass`, the start was recorded
  as a complete one, and a later check with the right path asked for the tests
  of untouched packages.
- After an update during a session, no finding is called new only because the
  new release finds more or words it in another way. The findings and tests of
  packages the session changed are still handed over.
- An edit that only moves lines no longer makes an old finding new when its
  text names a line, such as the publisher of a QoS mismatch in another
  package. Such a finding is also not handed over a second time.
- A Stop in a directory that was removed under the session, such as a deleted
  worktree, no longer shows `skipped: invalid validator output`.
- Every reason why the changed-file check did not check something is given,
  over several Stops when there are more than 12. Before, the thirteenth and
  later ones were never said, so that beside 12 files of an unknown kind
  nothing told that PyYAML was missing and the Nav2 files were not checked.
  Reasons that hold for the whole check now come first in `checks_skipped`, and
  one longer than its room is shortened instead of dropped. When the report
  differs at every Stop, what was not given yet comes before what was, instead
  of the same first 12 each time.
- A `pytest` run with `-c FILE` or `--config-file FILE`, or with `-o` for
  `python_files`, `python_classes`, `python_functions` or `norecursedirs`, is
  no longer taken for a run of the tests of a changed package: the file or
  setting may choose other tests or run none. The same holds for these and for
  `-o addopts=...` behind `colcon test --pytest-args`, and for
  `-o=addopts=...`. `-c /dev/null` still counts.
- The changed-file check asks a repository nested in the workspace, a submodule
  or a clone below an ignored `src/`, for its own changes also when `GIT_DIR`,
  `GIT_WORK_TREE` or a variable like them is set, as in a hook that Git runs in
  a linked worktree. Before, a broken launch file changed there was missed and
  the result was `pass` without a note, and an old error could be reported as
  changed. The workspace itself still follows these variables.
- The Nav2 check of changed parameter files finds an outdated node or parameter
  name also when the section is named with its namespace (`/bt_navigator`,
  `/robot_1/recoveries_server`), as it does for `robot_1: bt_navigator:`. It no
  longer warns when such a name is only a parameter of another node, or a key
  of a file that is no parameter file, such as a service in a compose file.
- For a launch-named file outside a ROS package, the changed-file check reads
  the imports as Python does: `import os, launch` makes it a launch file, and
  `from launch import ...` in a docstring no longer does.

Package generator (`scripts/create_package.py`):

- A generated Python lifecycle node said `inactive` before it was configured.
  It also said `Deactivated` and stopped its timer when deactivation failed and
  it was still active.
- `create_package.py --force` could leave a package half old and half new, and
  could cut off a file, when a write failed: a read-only file, a full disk or
  Ctrl+C. It now checks every file first, copies the files that will change,
  replaces each one in a single step, and puts all of them back when anything
  fails. If a file cannot be put back, or the run was killed, the old files
  stay in `.create_package-backup` in the package, and the message says how to
  restore them. A failure is one error message with exit 1 instead of a
  traceback.
- A new package appears only when it is complete. A failed run used to leave a
  part of it, and the next run then said that the package already exists.
- Two `create_package.py` runs at the same time could mix their files in one
  package. One of them now stops, and says that the package exists.
- `create_package.py` accepted C++ package names that cannot compile: `main`,
  and names that the system headers declare, such as `signal`, `clock`, `index`
  or `stat`. It now refuses them before it writes. The second group needs a C++
  compiler on this machine. A message package is refused when it cannot build
  on any distribution, and gets a note when that depends on the distribution.
- A C++ package named `lifecycle` did not compile, because its class has the
  name of its base class, `LifecycleNode`. The generated node now writes the
  base class with its namespace, in the constructor and in the four callbacks.
- `colcon test` ran no test of a generated Python package: it ended with exit 0
  on Humble and with exit 5 on the other distributions. The generated
  `setup.py` now declares `pytest`. In a package that you already have, add
  `extras_require={'test': ['pytest']},` to `setup()` in `setup.py`.
- A generated Python package whose name has 22 or more characters passes its
  own flake8 test. Its entry point and the import of its node are over 99
  columns and now carry `# noqa: E501`.
- A Python package named `copyright` or `pep257` lost the test of its node,
  because the lint test of the same name was written over it. With these names,
  and with `mypy` and `xmllint`, the test is now `test/test_<name>_node.py`, so
  the hook at the end of a turn also asks for it. An older `test_mypy.py` or
  `test_xmllint.py` stays when you use `--force`; delete it.
- A maintainer name that contains `coding:` or `coding=`, such as `Hong
  (coding: ROS2)`, made every generated Python file unreadable, or readable
  only with a wrong encoding. The files now begin with a fixed encoding line.
  With such a name, C++ files begin with a `//` line, because newer versions of
  ament_copyright would skip the copyright line.
- The generated node test of a Python package failed the package's own flake8
  test on Jazzy and newer when the package name sorts before `rclpy`, such as
  `demo`.
- `create_package.py --dest ""`, for example from an unset shell variable,
  wrote into the current directory. It is now a usage error (exit 2).
- A maintainer name or email that is not valid Unicode text is refused before
  anything is written, instead of a traceback after some files.
- `create_package.py --force` no longer writes through a Windows directory
  junction in a package, as it already refused for a symbolic link.
- On Humble, a hardware package from `create_package.py` used every command at
  once as a position: NaN and infinity, and also a command that was written
  before the hardware was active, so the robot could start with a jump. Now
  only a finite command of an active hardware counts, as on the newer
  distributions. This is a simulation template, but a driver that you build
  from it has the same code.
- A generated hardware package ignored the `initial_value` of the URDF and
  always started at 0.0. It now uses the value, and warns when it is not a
  finite number.
- A package that includes the header of a generated hardware package could
  crash on Jazzy and newer, because it saw a class of another size than the
  library. The CMake target now exports the macros that the header needs.
- A generated Python node that failed while it shut down skipped the rest of
  the shutdown, such as destroying the node or restoring the signal handlers.
  Every step now runs, and no error is lost. Ctrl+C during the start no longer
  prints a traceback, and a ROS context that the caller started is left alone.
- A generated Python node whose constructor fails is now always destroyed.
  Before, this happened only for some errors, and never for a lifecycle node.
- The README of a generated interface package showed a launch file and a
  parameter file that the package does not have, and the README of a hardware
  package a `ros2 launch` command. They now show what is there.
- An existing package does not change. In a **hardware package**, take over the
  changes that the README of a newly generated package lists; on Humble this is
  important, because of the jump above. In a **Python node**, take over
  `main()` and the `try` block of the constructor from a new package. Or commit
  your work and use `--force`, which overwrites every generated file.
- The `package.xml` of a generated C++ or hardware package did not declare
  `ament_cmake_gtest`, which its `CMakeLists.txt` looks for when tests are
  built. In a package that you already have, add
  `<test_depend>ament_cmake_gtest</test_depend>`. A package of these types can
  no longer have that name.
- `create_package.py` accepted a Python package name that ends with an
  underscore, which setuptools cannot build, and with `--robots` a C++ one,
  whose nodes ROS does not start because of a name like `demo__robot_1`. It now
  refuses both.

Installers and skill validation:

- `install.sh --force` and `install.ps1 -Force` deleted files that were changed
  or added in the installation they replaced, without a message. They now keep
  the previous installation when it holds such files, or when that cannot be
  told, and print its path. The run still ends with 0. The backup is put above
  the `skills/` directory, where clients do not search, if it can be moved
  there by a rename. Files that an editor saved (`*~`, `*.swp`, `*.swo`) count
  too. An installation made by 1.13.1 or earlier has no record of its files, so
  the first update from it keeps it once unless it equals the new copy: take
  over what you need, then delete the backup. When you go back to 1.13.1, its
  own `install.sh --force` and `install.ps1 -Force` still delete such files.
  Its `install_skill.py --force` refuses instead.
- `install.sh` said that the previous installation was left unchanged when `mv`
  had to copy it, as in a container image, and failed halfway. It now names
  both places.
- When the terminal was closed, a second signal came, or its messages could not
  be written, an interrupted `install.sh` could stop before it had put the
  previous installation back or removed its lock. The same could happen when a
  signal came while it undid a failed move. It now finishes both. Bash itself
  can send the second signal: a hangup that hits a command substitution goes to
  the whole process group again.
- `install_skill.py` could leave no installation and no message when it was
  interrupted (Ctrl-C) between moving the old one aside and the new one into
  place. It now restores the old one, or names where it is.
- `source_dirty` in `INSTALL_PROVENANCE.json` missed a file that `git mv` had
  moved to an excluded name, a new name with ` -> ` in it, and every change in
  a bundle below a directory with an excluded name; it called a new directory
  with nothing but excluded files a change.
- With `status.showUntrackedFiles=no`, or when Git could not list the changes,
  the source commit was lost as well. It is now recorded, with `source_dirty`
  null when the changes cannot be read.
- `install_skill.py` stopped with a decoding error when Git printed a file name
  that is not valid in the current encoding.
- With `GIT_DIR` in the environment, as in a hook that Git runs in a linked
  worktree, the installer recorded the commit of another repository.
- `install_skill.py --verify` followed a Windows junction in an installation
  and read what it leads to. It is now reported as a symbolic link.
- `install.sh` could take the module that checks `INSTALL_PROVENANCE.json` from
  `PYTHONPATH` or from the current directory: an incomplete checkout passed the
  check with the files of another one, and a `json.py` in the current directory
  was run and stopped the update. The modules must now be in this checkout
  itself.
- `validate_skill.py` passed when the version was missing or empty in
  `SKILL.md` and in both plugin files, and with `--portable` when `SKILL.md`
  had none. It now names each file without a version.
- `install_skill.py --dry-run` ended with 0 for sources that the installation
  refuses: without a version, with another error in the metadata, or with a
  `SKILL.md` that names a file that is not installed. It now runs the validator
  on a temporary copy and ends with 1.
- `validate_skill.py` accepted a Codex `default_prompt` that names another
  skill, such as `$ros2-engineering-skills-old`.
- `install_skill.py` and `validate_skill.py` ended with a traceback when a
  plain directory named `yaml` was on the module path and PyYAML was not
  installed.
- `validate_skill.py --check-sources` accepted source URLs that nobody can
  open, such as `https://:443` or a host with a blank. It checks the host and
  the port now.
- `validate_skill.py` accepted `NaN` and `Infinity` in the JSON files of the
  bundle, which other JSON readers refuse.

Evaluation and benchmark tools:

- `benchmark_capture.py init` accepted suites and values that
  `verify_eval_capture.py` refuses after all sessions have been run: more than
  100 trials or cases, missing or blank criteria, a blank client, client
  version, model or case id. Both scripts now use the same rules, and `init`
  refuses them with exit 2 before it writes anything. A malformed suite gives
  one message and no traceback, and text that no grading sheet could show is
  refused as well.
- A case id such as `../x` made `add-run` write outside `runs/`, and a link in
  place of `runs/` or of an artifact made it write outside the experiment. All
  are refused before a file is written.
- Two `add-run` calls at once could both report success while only one run was
  recorded. `add-run` now holds a lock on `capture.lock` from before it reads
  `capture.json` until the new one is in place. A second call waits up to 10
  seconds and then stops with exit 2. The system frees the lock when a process
  ends, also after a kill.
- A failed `add-run` left copies in `runs/` that blocked the same slot, and the
  message said that the run was recorded. All checks now run before the first
  write, a failed or interrupted call removes what it made, and the command can
  be repeated. After a kill, files of the same run are used again; any other
  file is kept and named in the message, and `status` lists it.
- A failed `init` left files that the next `init` refused. It now removes what
  it made and writes `capture.json` last, so an interrupted `init` cannot look
  like an experiment.
- A prompt file that changed during an experiment was noticed only by the final
  verifier, or not at all when it changed before the first run. `init` now
  records the SHA-256 of every prompt, and every later command refuses a
  changed prompt and names its case.
- An empty `--skill-checkout` or `--skill-revision` recorded the commit of the
  harness as the evaluated revision, an empty `--session-id` a random one, and
  an empty `--out` with `--force` replaced the grading files of the current
  directory. `benchmark_capture.py` refuses every option with an empty value.
- `verify_eval_capture.py` accepted one file as the artifacts of several runs,
  or as both the output and the trace of a run, when they were hard links. It
  refuses them, as it did symbolic links. Copy a bundle that a tool stored with
  hard links before you verify it. Equal answers in separate files are still
  valid.
- A damaged `capture.json`, or a git call that does not end, gave a Python
  traceback in `benchmark_capture.py`. It gives a message.
- `eval_runner.py --parity` scored one real file as both the skill-on and the
  skill-off answer, when `outputs_baseline/` was a link to `outputs/` or the
  files were hard links, and could then report a deprecation candidate. Such
  evals are now errors with exit 1, also when the file is shared between two
  evals. Separate files with equal text stay valid.
- `eval_runner.py` compared rounded or binary numbers with its thresholds: 29
  of 50 failed `--min-pass-rate 58`, a parity delta of 8.2 - 3.2 missed a
  threshold of 5, one of 4.975 met it, and three runs with 4.996 gave no review
  signal. It now compares the exact decimal numbers, and a shown number never
  contradicts the decision.
- `eval_runner.py --parity` in an installed copy added a history file that
  stopped the next update. It writes none there and says so; history that is
  already there still counts and is never deleted.
- An empty `--eval-name` ran every eval, and an empty `--eval-dir` the evals of
  the bundle, with a history record there. Both are refused with exit 2.
- `install_skill.py` took an empty `--project`, `--target` or
  `--check-runtime`, and `validate_skill.py` an empty `--root`, for the current
  directory; with `--project` it installed there. `install.sh --target ""
  --force` could replace an installation in the current directory. The Python
  tools refuse them with exit 1, `install.sh` with exit 2. A `.` still means
  the current directory.
- `eval_runner.py --parity` ignored a damaged history file, so the review
  signal was missing without a word. It names the file and exits 1.
- `benchmark_capture.py` took a checkout with changes for a clean one when a
  personal Git setting hid the new files, and recorded the commit of another
  repository when `GIT_DIR` and `GIT_WORK_TREE` named it. A hook of a linked
  worktree made it refuse a clean checkout. Only the tracked files and the
  `.gitignore` files of the checkout itself count now. It also refuses a plain
  copy that lies inside another repository, and a skill checkout with files
  under `skills/`, which `.gitignore` hides and Claude Code loads.
- `benchmark_capture.py add-run` accepted one file as both `--trace` and
  `--output`, so that the whole transcript came on the blinded sheet. It
  refuses that, also through a link or a hard link, and the slot stays free.
  Separate files with equal text are still accepted; when an output is equal to
  a recorded trace, a note says so.
- On the sheets of `grade-sheet`, a code block or an HTML comment that one
  answer left open hid the next answer. Each answer is now shown as source text
  in a code block of its own.
- `benchmark_capture.py init` and `grade-sheet` wrote into a directory inside
  the harness checkout, and every later command then refused that checkout as
  dirty. Both refuse such a directory first, unless a `.gitignore` of the
  checkout names the files. The examples in the runbook keep the session files
  outside the checkout.
- `grade-sheet --force` deleted the recorded grades before it wrote the new
  sheets, so a full disk lost them. It finishes all new files first, and puts
  the old ones back when a step fails or is interrupted. After a kill, or when
  the old files cannot be put back, the next call names the directory with the
  old files and the steps to recover them, and `score` warns. It calls the new
  files complete only when a mark that is set after the last one shows it.
- `benchmark_capture.py score` reported `critical_failure: null` when one
  critical criterion was graded `fail` and another was not graded. It reports
  `true`.
- `eval_runner.py --parity` gave no review signal and exit 0 when a history
  file had no line end after its last record, because the next record was
  written on the same line. It adds the line end. A damaged record of the same
  comparison is now an error that names the line, with exit 1, instead of a
  silent "no candidate". Runs at the same time wait for each other, and a
  record that could not be written completely is taken back.
- An eval called `README`, in any letter case, was scored with the guide files
  in `evals/outputs/` and `evals/outputs_baseline/` as its answers.
  `eval_runner.py` refuses the name with exit 2.
- `eval_runner.py` counted another API as a match: a criterion with
  `rclcpp::QoS`, `rclpy.node.Node` or `setup.py` was met by `rclcpp::Rate`,
  `rclpy.time.Time` or `setup.cfg`, and two answers that name different APIs
  could end as a deprecation candidate. It also missed options such as
  `--log-level`, paths such as `/cmd_vel`, and words in backticks, even in the
  text of the criterion itself. A name must now occur with all its parts, also
  in another notation such as a Python import. Words match with their
  inflections as before.
- `benchmark_capture.py score` accepted the grades of an experiment with
  another question, when the suite file, the seed, the session ids and the
  answers were the same and only the prompt file differed. `grading_sha256` now
  covers the exact bytes of every prompt.
- A prompt file with only blanks or a byte order mark, or in another encoding
  than UTF-8, passed the whole experiment. `benchmark_capture.py init` refuses
  it before it writes anything, `add-run` refuses a trace with only a byte
  order mark, and the verifier refuses both in records of version 0.2.0 or
  later.

References and documents:

- The Velodyne example finds its calibration file: the path is a substitution
  that launch replaces, not `${ROS_DISTRO}`, which a parameter file keeps as
  text.
- `references/perception.md`: the `image_transport` examples compile on all
  five distributions; the old calls are deprecated on Lyrical and gone on
  Rolling. The text no longer says that a `compressed` subscriber falls back to
  another transport: without the plugin it throws `TransportLoadException`.
- `references/perception.md`, `references/communication.md`: the image type
  adapter carries stamp, frame and encoding. The old ones published every image
  without its frame and stamp and called it `bgr8`, and the one in
  `communication.md` copied wrong pixels for a crop. Its subscription also
  connects to best-effort cameras now.
- `references/message-types.md`: `width` and `height` of `CameraInfo` are those
  of the calibration, with the rule for binning and ROI, and only the second
  camera of a stereo pair has a `Tx`.
- `references/message-types.md`: the packed color example no longer reads a
  `float` through a `uint32_t` pointer, which optimizing compilers may break,
  and also covers `UINT32` and `rgba` fields.
- `references/message-types.md`: an image stamp is the time of acquisition, the
  message definition decides about units (latitude and longitude are in
  degrees), and a late joiner gets the current static transforms, not all
  earlier ones.
- `references/perception.md`: RealSense arguments and topics are those of the
  current driver, and the point cloud pipeline uses depth that is aligned to
  the color camera. Raw depth gave a cloud with colors on the wrong points.
- `references/perception.md`, `references/tf2-urdf.md`: a camera frame is
  stamped when it arrives, not after it was decoded, and a point found in an
  image takes the header of that image.
- `references/perception.md`, `references/nodes-executors.md`: the camera,
  lidar and IMU subscriptions use the sensor-data profile, so they also connect
  to best-effort drivers.
- `references/sensor-integration.md`: the `usb_cam` parameter file reaches the
  node, and the frame parameter has its real name, `frame_id`.
- `references/tf2-urdf.md`: describes what a late joiner receives from a static
  broadcaster, and how the Python class differs between releases.
- `references/simulation.md`: the actuator model delays by exactly the given
  number of steps (it was one less, and 0 failed), and no longer compares an
  angle with a torque.
- `references/simulation.md`: the randomized physics values all reach the SDF,
  inertia changes with mass, and a failed run is an error that leaves no file,
  also when `gz sim` exits with 0 for a world that it cannot load. The two
  examples did not work together before (`KeyError`).
- `references/simulation.md`: shows `gz sim --iterations` and `--seed`, says
  what each of them does not fix, and both IMU examples are valid SDF.
- `references/simulation.md`: the depth camera and its bridge entries use the
  same topics. Its points are now on `/depth_camera/depth_image/points`.
- `references/simulation.md`: lists the systems that a world needs before its
  sensors publish, with the difference between the Gazebo versions, and the
  troubleshooting table names a missing system.
- `references/multi-robot.md`: the fleet adapter numbers its goals, so a late
  answer to a replaced goal no longer makes a driving robot `MODE_IDLE`. A lost
  answer is `unknown`, not idle, and rejected, failed and canceled goals are
  told apart.
- `references/multi-robot.md`: the task allocator and the fleet adapter use
  only robots with a running action server and a current position in the right
  frame. Positions come from TF, because AMCL does not repeat `amcl_pose` for a
  parked robot, and they keep the time of the measurement. The allocator does
  not block in its callback, a goal that is rejected at once leaves the robot
  free, and a task with an uncertain answer is not sent again.
- `references/navigation.md`: the waypoint example reports a mission as
  completed only when no waypoint was missed. With `stop_on_failure: false` the
  action also succeeds after missed waypoints, and `BasicNavigator.getResult()`
  does not show them. A goal that is accepted after the time limit is canceled.
- `references/multi-robot.md`: Free Fleet and `multirobot_map_merge` have no
  apt packages. The text shows the source builds, and the launch of the current
  Free Fleet adapter instead of a client with a parameter that never existed,
  and names the Zenoh router and the bridge that the adapter needs.
- `references/realtime.md`: the real-time executor always ends. A stop that
  came before the thread was spinning was lost, and the program hung in its
  destructor. A second `run()` is refused, an exception on the RT thread is
  reported instead of ending the process, and a refused priority or CPU is an
  error. `stop()` does not call `cancel()`, which can throw and then ended the
  process before the thread was joined, and `main()` also handles an exception
  that is not a `std::exception`. The example also shows a complete `main()`,
  keeps the control group out of the other executor, and no longer calls a
  subscription a 500 Hz timer.
- `references/realtime.md`: a node no longer locks and unlocks the memory of
  the whole process. `munlockall()` in its destructor also released what other
  components had locked. The lock belongs to `main()`, and a refused lock ends
  the program.
- `references/communication.md`: the C++ service client and action client are
  complete nodes that keep their client. A client in a local variable was gone
  before the answer came. The examples handle a server that is not ready, a
  missing answer, a rejected goal and an unknown result, and never send an
  uncertain request again. The action client can cancel its goal, also before
  the server has accepted it, and does so when the server does not answer in
  time.
- `references/debugging.md`, `micro-ros.md`, `safety-estop.md`,
  `communication.md` and `deployment.md` gave a BEST_EFFORT or deadline
  mismatch as the reason for a missing connection without saying that this
  holds for DDS-based middleware only. `rmw_zenoh_cpp` connects such a pair, so
  the cause there is another one. It delivers no deadline event either: the
  heartbeat example needs its watchdog timer there.
- `docs/TOOLS.md` now says which versions `validate_skill.py` compares: those
  of `SKILL.md`, `plugin.json` and `marketplace.json`, and not those in the
  README, the changelog and the evaluation files.
- A comment in `claude_hook.py` said that a tool call always goes on when the
  hook fails. It names the exception now, Windows without Git Bash.

### Tests

- New tests import small packages with Python and compare the result with
  `import-name`. Five old cases imported a module that did not exist and
  expected no finding; four now have the module, and one expects the error.
- New tests run small programs against stand-ins for `rclpy` that call each
  callback once, and compare what Python raises with what the check reports.
  One old case took an `async def` for a function that accepts any keyword; it
  now expects the error.
- New tests compare what `returns-none` says about 4000 generated methods with
  what Python does. One old case took an unused `lifecycle_msgs` import for a
  launch file that manages the node; it now uses the import.
- New tests run the callbacks of the message and signature cases against
  stand-ins for the generated classes and the executors, and compare the result
  with the report. One old case took a callback with a required keyword-only
  parameter for one that cannot be read; it now expects the error.
- One old case expected a comment in `setup.py` to count as an install rule; it
  now expects the warning. New tests cover CMake rules, computed `data_files`,
  ROS 1 conditions, namespaces and every module of the third-party table.
- The names of 400 generated parameter files were compared with those the
  released `rcl` libraries of Humble, Jazzy, Kilted, Lyrical and Rolling give.
  New tests cover paths, renamed nodes, inline parameters and the lines of
  parameters.
- New tests for what a package ships: `py_modules`, `package_dir`, `setup.cfg`,
  `pyproject.toml`, folders without `__init__.py` and CMake install rules,
  compared with real builds.
- New tests for conditions and `except` branches around imports, and for the
  spellings of a QoS override.
- Calls of launch constructors are run against stand-ins with the signatures of
  the five distributions, so that an expected error is a `TypeError` that
  Python raises.
- The verdicts about the entry point are compared with what the three steps of
  the launch loader do with each test program, and the rules in
  `launch_validator.py` and `skill_stop_hook.py` are compared as code.
- Small launch programs, written by hand and at random, are run on each of
  their paths with stand-ins for launch, and the verdict on duplicate names is
  held against what really starts.
- A test of `launch_supervisor.py` could fail when the garbage collector took a
  task that nothing referred to. The test keeps it now.
- The namespaces of 115 small launch files, read from the real `launch` and
  `launch_ros` of Humble to Rolling, are compared with the findings of
  `launch_validator.py`, with the nodes written in place and in variables.
- The namespace cases run with component containers and `LifecycleNode`, too,
  and a node that is started again after its end has tests in both spellings.
- 53 pairs of nodes under conditions are compared with a small model that
  counts the nodes that start, with time tests for a flag that changes for each
  node.
- 41 small entry points are called as the launch loader does it, and what they
  return is compared with the verdict of both programs.
- Programs that the tests contain are both audited and run with stand-ins for
  `rclpy`, so each certain type, topic, depth and reliability is compared with
  what Python uses.
- Publishers made in a default value or a decorator of a class body are
  compared with what Python uses there.
- Where `g++` is installed, the endpoints and lines that the tests expect of
  C++ are compared with `g++ -E`, and the topics and depths with the compiler.
- Random edits with fixed seeds are compared with a Write of the file they
  leave, through a separate model that follows every character. All 58 of 2,090
  events in which an earlier draft differed had one cause, a line that an
  inserted line break cuts in two; it has its own test.
- The import statements that are read from text that does not parse are held
  against the syntax tree, and their cost against the size of the text.
- The ROS jobs also build a C++ component named `lifecycle` and run `colcon
  test` for a Python package named `copyright`, and count the tests that
  passed.
- `tests/test_generator_writes.py` makes every file operation of the generator
  fail in turn (full disk, denied, another file system, Ctrl+C), once and from
  there on, and compares the package with its state before the run.
- The ROS jobs install the generated hardware package and use it from a second
  package, also through pluginlib and the real `ResourceManager`, on every
  distribution. The same scenarios run without ROS in
  `tests/test_generated_hardware_scenarios.py`.
- The core ROS suite refuses to start when it can see a network or a device, as
  the gates of the reference suite already do.
- The source state is tested with real Git repositories and five sets of
  personal Git settings instead of prepared `git status` text.
- Both legacy installers are tested with failed and interrupted steps, other
  file systems, a full disk, a second installer at the same time, unreadable
  files, links and unusual paths. The Windows job runs
  `tests/installer_backup_check.ps1` with PowerShell 7 and Windows PowerShell
  5.1.
- The dry run and the installation are compared on the same damaged sources.
- Benchmark records: two calls at once, a killed process at each step, a full
  disk, failed renames, links out of the experiment, damaged records, and the
  same verdict of `init` and the verifier for the same suites.
- Evaluation runner: exact thresholds against an independent calculation with
  random weights, links in both directions and between two evals, old and new
  history in one file, and `--parity` in a real installed copy followed by
  `--verify` and an update. One table gives an empty path to every tool of the
  evaluation, installation and packaging group.
- Benchmark records with real Git repositories: personal settings, variables
  that name another repository, a hook of a linked worktree, and places for the
  experiment inside and outside the checkout. A full disk, an interrupt and a
  kill at each step of `grade-sheet --force`. Sheets with 18 kinds of unusual
  Markdown. The commands of the runbook are run as they are written.
- Parity history: line ends, six kinds of damage, wrong fields, and four
  processes that append at once.
- Pairs of experiments that differ only in a prompt, and 13 kinds of prompt
  files that are no text, for new and for older records.
- Names in criteria: every bundled criterion matches its own text, 21 other
  notations of a name match, and 18 other names do not.
- Reference examples for cameras, point clouds, sensor subscriptions and Gazebo
  are taken out of the documents and compiled or run. The reference suite also
  builds and runs the image type adapter with the installed OpenCV and
  `cv_bridge`.
- The fleet adapter, the task allocator and the waypoint example are taken out
  of the documents and run with futures that the test finishes in a chosen
  order.
- The real-time program and the C++ clients are taken out of the documents,
  compiled and run: with stubs in the unit tests, where events fix the order of
  the threads, and with the installed `rclcpp` of each distribution in the
  reference gates.
- The release gate reads every visible release heading of the changelog:
  another spelling, a date that does not exist, a version with two headings or
  a newest release without a date is refused.
- CI runs the unit tests of each Python version in three jobs, with the same
  limit of 8 minutes for each. A new job for each version requires that every
  test file ran in exactly one of them and judges their combined coverage, 90 %
  in total and for each hook validator and the other modules that the workflow
  lists. `Required test gates` includes it.
- CI runs every check of `install.ps1` with Windows PowerShell 5.1 as well as
  with PowerShell 7, and the tests of locks and file replacement on Windows. A
  selected test that is renamed or skipped fails the job.

## 1.13.1 - 2026-12-30

Source bundle version 1.13.1. This release corrects the reference examples
and the documents, and makes the README shorter. Update if you, or an agent,
wrote code from the `ros2_control`, serial, CAN, EtherCAT, real-time, launch,
deployment, navigation, manipulation or micro-ROS references of 1.13.0 or
earlier, and compare that code with the new examples: the update does not
change it. Some of the old examples did not compile, and some could send an
old or invalid command after a fault. To update the Claude Code plugin, run
`claude plugin marketplace update ros2-engineering-skills` and then `claude
plugin update ros2-engineering@ros2-engineering-skills`; without the first
command the second can report the old version as up to date. No script, hook
or installer changes, so what the checks report and refuse is the same as in
1.13.0, and so are all tool versions, the packages that
`scripts/create_package.py` writes and the hook-report contract, 1.10.0. Not
run for this release: the hardware interface, controller, serial, CAN,
EtherCAT and driver examples on a running ROS system, where they were only
compiled and run against test doubles; any hardware, CAN or EtherCAT device; a
MoveIt motion; any microcontroller; Gazebo itself; the preregistered model
benchmark; and the hooks in a real client session. The ROS container gates run
in CI, which reports each one as executed, skipped or excluded per
distribution; a skipped or excluded distribution is not counted as passed.
Every reference gate is executed on Humble, Jazzy, Kilted and Lyrical; on
Rolling the gates that start nodes are excluded and the others are executed;
none is skipped. Every step of the core suite is executed on Humble, Jazzy,
Kilted and Lyrical; on Rolling the steps that create a node or load the DDS
middleware are excluded and the others are executed.

### Fixed

Hardware interface (`references/hardware-interface.md`):

- The system example became active with a partial frame or a NaN, went on
  sending commands when the state could not be published, closed the port on
  some paths without asking the device to stop, and reported a failed stop as
  success. It now activates only with a complete, finite measurement, sends
  nothing in a cycle without a fresh state, and asks for a stop before it
  closes the port on every path. If that stop or the close fails, the component
  ends in FINALIZED and the controller manager has to be restarted.
- Joint lists that are empty or name a joint twice, an empty port, a baud rate
  such as `115200oops` and interfaces that are not `double` are refused before
  the device is opened.
- Humble had no complete example, and its export used storage that did not
  exist yet. It now has a class of its own. The differences between Humble,
  Jazzy, Kilted, Lyrical and Rolling in constructors, `init()`, interface
  export, handles, asynchronous hardware and `on_error()` are in tables.
- The controller example uses `declare_parameter()`, because
  `auto_declare()` is deprecated since `ros2_control` 6.15.0. It refuses
  duplicate joints, drops old references when it is activated, and shows how the
  plugin is registered. For a period that is not positive or a result that is
  not finite it writes nothing. That is not a stop: the last command stays.
- The SocketCAN example did not compile and sent a frame of 256 bytes as an
  empty one. The serial example took a late answer for a new one and an
  encoding failure for success. The EtherCAT example did not compile with SOEM
  2.x and checked only a minimum number of devices, not which ones they are or
  the size of the process data. They are replaced; EtherCAT is written for SOEM
  2.0.0 and does not compile with 1.4.0.
- The launch example had no `robot_state_publisher` and activated the hardware
  at once, as did the one in `references/launch-system.md`, which now refers to
  this one. It uses mock hardware by default and, together with the new
  `controllers.yaml`, leaves the hardware unconfigured and the controllers
  inactive until an operator activates them; a table gives the steps. Copy both
  files: without that setting the hardware is still activated at the start.
- On Humble the recovery steps activated the hardware while the old controllers
  still wrote commands. The steps now differ by distribution, check the
  controllers first and leave the decision to the operator.
- Separate `<ros2_control>` components do not isolate faults, the joint limiter
  does not cover every command, and the parallel gripper controller always needs
  a position command interface; the text said otherwise. The trajectory example
  sets `goal_time` to 1.0, because 0.0 waits without limit up to Kilted and gives
  no extra time on Lyrical and Rolling.

Deployment and bring-up (`references/deployment.md`,
`references/system-bringup.md`):

- The lifecycle driver example went back to active after a stop that the device
  had not confirmed, so a control loop could send the last velocity again. After
  an unconfirmed stop, a command that is not finite or a command source that
  falls silent, it now sends no more velocity and requests a stop, again in each
  cycle while the port is open and the device has not answered. Motion needs a
  new activation, and after an unconfirmed stop first a check at the robot and a
  reset of the fault.
- The shutdown advice relied on lifecycle callbacks that do not run: on SIGINT
  or SIGTERM `rclcpp` only shuts its context down, so stopping the service sent
  the motor no stop request. The driver example has a `main()` that handles the
  signals and stops the device first. Add this to a driver built from the old
  example.
- The restart limit of the systemd unit did not work as written, because systemd
  ignores `StartLimitIntervalSec=` in `[Service]`. Comments behind a value became
  part of it, and a watchdog was set on a start script that cannot feed it.
- The OTA script recorded a version although the update had failed or another
  image was running. It records one only after its containers run the right
  image and pass the health check. The tag is now in `image.env`: remove
  `IMAGE_TAG` from `.env` and set `COMPOSE_ENV_FILES` for every other `docker
  compose` command, or it can select the old version. This needs Docker Compose
  2.23 or newer. Exit status 2 now also means that the update was refused before
  any container changed.
- The boot check could fail on a healthy robot because of `nounset` and
  `pipefail`. A unit that was only ordered `After=` the check, as the old comment
  advised, started even when the check had failed: it also needs `Requires=`.
  The diagnostics poll took an empty array or an unknown level for healthy; it
  now exits with 2.

Navigation, manipulation, micro-ROS and real time:

- With Nav2's own launch file, velocity commands could reach the robot past the
  mux and the stop gate. `references/safety-estop.md` now has one chain for
  Nav2, teleop, the collision monitor and the gate, and
  `references/navigation.md` lists what Nav2 connects on each distribution.
- The MoveIt pick example went on after a failed step. It stops at the first one
  and returns it, and it asks for a check of the grasp.
- The micro-ROS example passed a NaN or infinite velocity to the motors. It sets
  the motor output to zero and latches the stop.
- The serial example in `references/realtime.md` passed a whole sample through
  an atomic and said that this never blocks, but an atomic of that size can use
  a lock. The serial thread now hands over the newest finite sample through a
  `realtime_tools` box, and `read()` returns an error when that sample is too old.

Client and contract documents:

- `docs/CLIENT_COMPATIBILITY.md` said that a tool call always goes on when a hook
  fails; on Windows without Git Bash it can be blocked. It now also has commands
  to update the Claude Code plugin or reinstall it in its scope, to see which
  copy of the skill Gemini CLI uses, and to set and remove the hook settings in
  PowerShell.
- `docs/SKILL_CONTRACT.md` describes which findings the workspace hook keeps when
  there are more than 40, which tests are found and which hardware commands the
  check does not recognize, such as `ros2 run controller_manager spawner`. The
  behavior is unchanged.
- `SKILL.md` and `docs/QOS_CASE_STUDY.md` limit the rule that a BEST_EFFORT
  publisher and a RELIABLE subscriber do not connect to DDS middleware.

### Changed

- The README has a short introduction, one setup section per client and links to
  the details. The examples moved to `docs/EXAMPLES.md`, the tools to
  `docs/TOOLS.md`, and the installation and hook settings to
  `docs/CLIENT_COMPATIBILITY.md`. A figure at the top shows what the workspace
  check finds. The anchors `#before--after`, `#verification-levels`,
  `#why-this-exists`, `#where-the-guidance-lives`, `#ci-scope`,
  `#evaluation-scope`, `#independent-local-ros-acceptance`,
  `#verify-installation-and-run-tools`, `#safety-contribution-and-maintenance`
  and `#knowledge-only-skill-codex-claude-code-cursor-gemini-cli` are gone;
  `#installation`, `#claude-code-plugin` and `#what-is-included` still work.
- The tests compile or run more of the examples of the references, not all of
  them, and compare the commands, options and links of the documents with the
  tools. The reference gates of the container suite need one valid result for
  each declared gate and refuse to start a node without network isolation.
- `docs/RELEASING.md` explains which commit a CI run tested.

## 1.13.0 - 2026-12-28

Source bundle version 1.13.0. An audit of 1.12.1, and the reviews that
followed it, tracked defects and intended changes in the hooks, the workspace
and launch checks, the package generator, the installers and the references;
each defect was reproduced on 1.12.1, or checked against the upstream release
it names, before it was changed, and several of them share one fix. The
hook-report contract stays at 1.10.0: no report key, type or field is added,
removed or retyped. The Stop report's `file` is a display string that names
one file: on POSIX a path with a backslash or a byte that is not UTF-8 is
shown escaped, and `hook_contract.from_display` gives the path back. The
meaning of `advise`, `ask` and `off` is unchanged. No destructive-command
refusal is lifted, and the refusals now also reach a shell with bundled
options (`bash -euo pipefail -c`). Tool versions: `launch_validator.py` 0.2.0,
`workspace_checks.py` 0.5.0, `qos_audit.py` 0.2.0, `qos_checker.py` and
`rosbag2_qos_checker.py` 0.2.1, `create_package.py` 0.2.0 and the installer
0.3.0, with provenance schema 1; `eval_runner.py` stays 1.2.0. Not run for
this release: the preregistered model benchmark, the hooks in a real client
session, `install.ps1` on a local Windows machine (its tests ran under
PowerShell 7 on Linux) and `install.sh` on macOS, Gazebo itself, and any
microcontroller. The ROS container gates run in CI, which reports each one as
executed, skipped or excluded per distribution; a skipped or excluded
distribution is not counted as passed. Every reference gate is executed on
Humble, Jazzy, Kilted and Lyrical; on Rolling the gates that start nodes are
excluded and the others are executed; none is skipped. Every step of the core
suite is executed on Humble, Jazzy, Kilted and Lyrical; on Rolling the steps
that create a node or load the DDS middleware are excluded (the DDS
configuration examples, the tests of the generated C++, component and
lifecycle packages and the node-creation test of the Python package, the QoS
event, lifecycle, shutdown and fleet runtime checks, the lifecycle reference
examples, live node discovery and the QoS round trip) and the others are
executed.

### Fixed

Hardware actuation check (`scripts/skill_validate_hook.py`):

- Services that enable, power or start hardware were not detected. A service
  name is now judged by the verb in action position: `/robot/enable`,
  `/robot/power_on` and a `SetBool` on `/left_motor/enable` are findings, and
  a name with an action verb that cannot be judged, such as
  `/dashboard_client/power_on`, is reported as not evaluated instead of
  passing.
- A `ros2` command behind a launcher outside the hook's tables (`unbuffer`,
  `xterm -e`, `systemd-run`, `gdb --args`, `strace`), in the string of `env
  -S`, given to `sg`, set as a `trap` action, after `coproc`, inside `ros2 run
  --prefix`, or after ros2's global options passed without a finding. It is
  now judged, or reported as not evaluated. A command name known only at run
  time is reported as not evaluated in `env -S`, `sg`, `trap`, `coproc` and
  `--prefix` (`trap "$CLEANUP" EXIT`), as after `bash -c`.
  `docs/SKILL_CONTRACT.md` says how each form is read and which arguments of
  another program are searched for a command.
- An abbreviated option, an option between positionals, `--opt=value`, a `ros2
  param set` with several name/value pairs or `ros2 lifecycle set <node> 3`
  could hide a command. Options are now read the way the ros2cli parsers of
  Humble through Rolling read them, and `ros2 run` with both of its upstream
  signatures. `ros2 control` is read the same way (`load_controller --set
  active`, `ros2 control -- switch_controllers`), and a `--set-state` that is
  not literal is reported as not evaluated.
- In `bash -euo pipefail -c '...'` the word `pipefail` was taken for a script
  file, so the command string was not read: a command that can move hardware
  was not reported and `rm -rf /` was not refused. The values of `-o` and `-O`
  are now read as each shell reads them: from the words that follow in bash,
  from the rest of the word in zsh and ksh (`-opipefail`). The same holds for
  a shell that is fed by a pipe or a here-document (`echo '...' | bash -o
  pipefail`). Users of `ask` are asked more often.
- A very long parameter name in `ros2 param set`, or a few thousand blank
  lines in a row in any command, could keep the validator past the adapter's
  timeout, which dropped the actuation check and a destructive-command refusal
  in the same call; both are now read in linear time.
- `scripts/validate_skill.py` passed a PreToolUse matcher that leaves out
  `Bash`, `Edit`, `Write`, `NotebookEdit` or `PowerShell`, which silently
  turned off the checks for that tool. Such a matcher is now an error, so a
  fork that narrowed `hooks/hooks.json` fails validation. A hook handler field
  other than `type`, `command` and `timeout`, such as `if`, is an error too,
  and a matcher whose regular expression only Python reads (`\Z`, `(?i)`, a
  quantified lookbehind) is warned as not evaluable instead of passing.
- A finding in an Edit or MultiEdit gave its line in the edited fragment; it
  now gives the line the text takes in the edited file (line 0 when that
  cannot be told).

Stop hook and adapter (`claude_hook.py`, `skill_stop_hook.py`):

- A warning or error the session caused in its own package could be left out
  of the workspace report's 40 findings for findings elsewhere, which since
  1.12.1 also hid a new warning of the session's own. The adapter now tells
  the workspace check which packages the session changed and what it was
  already given, and those findings are kept first; an error is always among
  them when the status fails.
- The check of changed files handed the model findings in packages the session
  had not touched, naming clones it never opened. Only findings in packages
  the session changed now go to the model, at a handover; the others are shown
  to the user, once while the findings and their files stay the same.
- Changes inside submodules were not seen by the Stop check. It now also lists
  the changes in repositories nested in the work tree, in clones under an
  ignored directory and in the clones of a workspace that is no repository,
  down to four levels of nesting. When Git cannot answer in time, or cannot
  read a repository or list its changes, a `Skipped:` line says so and the
  files there are checked whether changed or not, after the files Git did list
  and as far as time allows. Repositories nested deeper are not checked, and a
  `Skipped:` line says so.
- A repository whose directory name ends in a newline was reported as passed
  without its changed files being checked.
- A PEAR or PECL `package.xml` was validated as a ROS manifest; it is now left
  alone. A manifest that does not parse, or does not tell its kind, is checked
  when its own text or the files around it mark a ROS package, and otherwise
  named as not checked.
- A launch file that does not parse is reported at the line of its syntax
  error.
- A line continuation or a comment broke the tracking of test commands, the
  words of an array literal counted as commands, and a `cd` that may not run,
  or ran in the background, moved the directory of later tests. Test commands
  are now read as the shell reads them, compound commands over several lines
  included, and where the directory cannot be told (a `cd` inside a loop or
  condition, after `||` or in a pipeline, or code run by `eval`) the tests are
  asked for. PowerShell and `cmd` lines are read by the rules of those shells:
  a test in a script block that may not run is not counted as run, and
  `Set-Location` is followed like `cd`. `docs/SKILL_CONTRACT.md` says which
  `cd` is followed.
- The body of a here-document was recorded as a test run; it is now input to
  its command.
- A test command cut at the record's limits was taken as a complete selection
  of packages. A command that is not read whole (too many or too long
  arguments, an argument known only at run time, an overlong command) now
  reaches no package, so its tests are asked for again.
- Some commands that run no test counted as a test run: `pytest --collectonly`
  and other second spellings of such options, `pytest --cache-show`, `colcon
  test --pytest-args=--co`, `launch_test --show-args`, `command -v pytest` and
  `python3 tool.py -m pytest`. They no longer count. Some commands that do run
  tests did not count and now do: `python3 -Bm pytest`, `python3 -mpytest`,
  joined pytest options such as `-vk NAME`, and a test behind `sudo`, `env`,
  `exec` or `timeout` with an option that takes a value (`sudo -u me pytest`,
  `env -u VAR pytest`, `timeout -s INT 60 pytest`).
- A test started somewhere else, or with arguments from somewhere else,
  counted for the whole workspace. The directory given to `env -C` or
  `--chdir` is now read. Behind an option that is not read (`env -S`, `sudo
  --chdir=`), behind `env command`, with `PYTEST_ADDOPTS=`,
  `COLCON_DEFAULTS_FILE=` or `COLCON_HOME=` in front, or with `-o testpaths=`,
  the tests are asked for again; so are they after a `cd` behind `sudo` or
  with two directories, and after `python -m unittest discover` with the
  directory joined to its option (`-sDIR`, `--start-directory=DIR`), which
  1.12.1 counted.
- A test command given a path that is not there counted, although pytest then
  ends with an error and runs nothing: `cd src/demo && pytest src/demo/test`,
  or a misspelt file. The tests are now asked for again.
- `colcon test --packages-select a --packages-select b` counted as testing
  both packages. colcon keeps the last list only, and so does the record now.
  `colcon test demo` and `colcon test --package-select demo`, which colcon
  refuses, no longer count.
- A package whose test command did not fit in the handover was recorded as
  asked; only packages whose tests are shown are recorded now, and the others
  are named at the next Stop.
- The first package made in an empty workspace was never asked for its tests,
  because a start with no package was not recorded. Such a start is recorded
  now, except in a home directory or the filesystem root.
- When the first finding was longer than the room, no later Stop gave anything
  new. A finding longer than its room is now shortened in the middle, keeping
  its beginning and end.
- The Stop output could exceed its documented bounds because each part was
  sized on its own; every field is now sized as it is finally written.
- A deeply nested `INSTALL_PROVENANCE.json` no longer makes a hook fail.
- A test command with a NUL or a broken character in a path, and a session
  record or client directory that is damaged, could end every later Stop of
  the session with a traceback. Such a command no longer counts as a test run,
  and what is damaged is ignored.
- Each hook read `SKILL.md` for `bundle_version` before it answered, the
  workspace check even after its time limit. A slow disk there lost the whole
  report, and before a tool ran also the refusal of a destructive command. The
  release is now read beside the checks and is null when it does not arrive in
  time, and a refusal does not wait for it.
- Without a home directory (no `HOME`, no `XDG_CACHE_HOME` and no entry in the
  user database, as in a container started with an arbitrary uid) every hook
  ended with a traceback: PreToolUse before the validator ran, so a
  destructive command was not refused, and Stop without its checks. The checks
  now run, and no record is kept.
- At a Stop the adapter resolved the workspace root again for every package
  and recorded test command, which took long on a slow disk. It now does so
  only for packages whose tests it may ask for.

File reading (`scripts/source_encoding.py` and its callers):

- With Python 3.13 or older, a Python file whose first line has text that is
  not UTF-8 above or behind its coding line (a Korean comment above `# -*-
  coding: cp949 -*-`) was reported as a launch file with a syntax error, or
  not checked, although Python imports it.
- An unquoted invalid date such as `2026-02-30`, or another value PyYAML
  cannot build, in a parameter, QoS-override or nav2 YAML file stopped the
  workspace check, its hook or the Stop hook with a traceback. Parameter files
  are now read as ROS reads them, and a file that still cannot be read is
  listed as not checked.
- Packages named like YAML 1.1 booleans (`on`, `yes`, `null`) and parameter
  keys that look like booleans or octal numbers gave false parameter-section
  and parameter-name findings; keys are now compared as written.
- `validate_skill.py`, `eval_runner.py` and the installers report a YAML value
  that cannot be built as an invalid file, and `rosbag2_qos_checker.py`
  reports such metadata as unreadable, instead of a traceback. A QoS-override
  file nested too deeply for PyYAML ended `qos_audit.py --json` with a
  RecursionError; a file with a QoS policy value nested more than 100
  containers deep is now listed as skipped.

Python package checks (`scripts/workspace_checks.py`):

- With Python 3.13 or older, an import or console script that names a module
  longer than a file name can be, or a module in a directory the user may not
  open, ended the workspace check and its hook with a traceback, and so did a
  launch include with a NUL character in its path (`\0` in
  `launch\0_base.launch.py`) on every version. A module with such a name is
  now treated as not there, one in a closed directory of the workspace is left
  undecided and listed as not read (with 3.14 a console script of it was
  reported as missing), and the include is reported. A closed
  `AMENT_PREFIX_PATH` or `PYTHONPATH` entry is passed over, as Python passes
  over it.
- `qos_audit.py`, `launch_validator.py` and `rosbag2_qos_checker.py` ended
  with a traceback for a path in a closed directory or one longer than a file
  name can be, and `qos_audit.py` then exited 1, its code for an
  incompatibility. They print the path as not found, and `qos_audit.py` exits
  2.
- A launch file with more than about 1,000 `elif` branches in a row ended the
  Stop hook with a traceback; the file is now listed as not checked.
- With Python 3.12 or newer, the hooks and `workspace_checks.py`,
  `launch_validator.py` and `qos_audit.py` printed Python's own SyntaxWarning
  about a checked file, such as one for `"\d"`, on stderr. They no longer do.
- Entry points bound by an annotated assignment or another binding form were
  reported missing, and so were those a module writes into its own namespace.
  They are found now, and a module that takes hold of its own namespace
  (`globals()`, `sys.modules[...]`, the module object) other than by a plain
  read is not judged; a run that exited 1 for this alone exits 0.
  `import-name` follows the same rule, so it now judges a module that only
  reads these or names them in its text.
- `entry_points` written with `**` or with repeated keys were misread. They
  are read as Python builds them, so a reversed duplicate key can now be
  reported.
- import-name reported as not defined a name bound by `global`, an assignment
  expression, `match`, `except` or `type`, and the attributes every module has
  (`__doc__`, `__name__`, `__file__` and others).
- interface-field took the names of lambdas, nested functions and type
  parameters for message fields.
- callback-signature rejected a callback that takes `TimerInfo` imported under
  another name.
- missing-qos reported a `create_publisher` method of the package's own
  classes; it now applies to rclpy nodes only.
- launch-executable did not know executables installed by `setup.cfg`,
  `pyproject.toml`, `gui_scripts`, `scripts=` or `data_files` into
  `lib/<package>`, and judged packages it could not read. It now finds them,
  also those that `append()`, `extend()`, `insert()` or `+=` adds to
  `data_files` later, and leaves alone a package whose executables it cannot
  all read, such as one that sets `cmdclass` in any of its setup files. A
  `setup.py` without the `entry_points` keyword was not judged at all; it now
  counts as declaring none, unless something else in the package may add
  executables (`docs/SKILL_CONTRACT.md` gives the main cases).
- install-rules did not read `data_files` from `setup.cfg` or
  `pyproject.toml`.
- parameter-section did not read a parameter file held in a launch variable;
  it is read like one written inline.
- parameter-section took the `default=` of a `LaunchConfiguration` for the
  file although the launch file declares or sets that argument. launch uses
  `default=` only when it does neither.
- parameter-section took a file beside the launch file, or one whose name is
  made from the launch file's own path or from a template (`'%s_params.yaml' %
  robot`), for the parameter file of that name. Such a file is not judged now.
- parameter-section, parameter-name and remapping took the text an exception
  class passes to `super().__init__()` for the name of the node.
- parameter-name read only a node's entry module; it now reads the package
  modules the node imports and the namespace of `declare_parameters`.
- remapping did not know the endpoints rclpy creates for every node and
  lifecycle node. It knows them now, and names the reason when the node turns
  one off.
- remapping compared names without the node's namespace: `/r1/scan` for `scan`
  of a node in `/r1`, `driver:scan` and `rostopic:///r1/scan` were reported as
  having no effect, and `/scan` for the same node was not. Names are now
  compared fully qualified, as rcl does. A rule that rcl does not accept, such
  as one with a wildcard, is reported with what follows from it, usually that
  the node does not start.
- name-mismatch said that nothing in the workspace offers a name, although a
  module offers an endpoint of the same type under a name computed at run
  time. The check is now silent in that case. It also compared types by the
  name each module gives them; a type imported under another name (`AddTwoInts
  as Srv`) is now the same type, and two types imported under one name are
  not.
- qos-late-joiner paired a transient-local publisher in a test file with a
  production subscription, and reported a late joiner where QoS overrides may
  change the policy. Test files, by the workspace's test-file rule, and
  endpoints whose QoS can be overridden are now left out.
- Several checks did the same work again for each finding: endpoint names were
  compared with all the others, a file was read as tokens for each timer, a
  parameter file and the declarations of a program were gone through for each
  node, a shared callback for each subscription, and every package was asked
  for every imported module. In a large workspace that used up the time limit;
  the check then said so, and the checks after it, QoS among them, did not
  run. Each of these is now worked out once and looked up, or compared with
  the few candidates that can match. The workspace hook no longer works out
  again, for each step it records, which workspaces the packages belong to.
  What the checks report is the same.

Launch files (`scripts/launch_validator.py`, `scripts/workspace_checks.py`):

- Multi-robot launch files that push namespaces with `PushROSNamespace`, an
  import alias, a qualified name or a star import got false duplicate node
  names, and `rclpy`'s `Node`, a local class or a same-named class from
  another library was checked as a launch action. Each call is now resolved
  through the file's imports.
- Nodes, namespace pushes and lists of actions held in variables were compared
  where they are written, not where the launch description places them. Two
  nodes of one name in groups that push different namespaces, or in groups
  with opposite conditions, were a false error, and a variable that meets a
  node written in its group was not reported. A variable that the file binds
  once and uses once is now read as its value in the place of that use, also
  when it holds the namespace, when `append()`, `extend()` or `+=` adds it to
  a list, or when it stands in a helper function. A finding goes away only
  when the file shows the node apart from every other node of its name: their
  namespaces end differently, as `[ns, '/front']` and `[ns, '/rear']` do, or
  their conditions exclude each other. When the check cannot tell, it is a
  warning that says so. Two nodes that only the group around a `TimerAction`
  keeps apart are a warning that names Humble: launch 1.0.x starts the actions
  outside of that group, Jazzy and later inside. Two nodes that such a group
  brings together on Jazzy and later only are a warning too, unless they are a
  duplicate where they are written, which stays an error. Files in which no
  variable holds a node are judged as before. 1.12.1 has the same defect.
- A missing required argument that `**kwargs` may pass was reported;
  `**kwargs` now excuses any argument and `*args` only one that can be given
  positionally.
- Constructor calls that fail when the launch description is built were not
  reported: a `LifecycleNode` without `name` or `namespace`, a
  `ComposableNodeContainer` without `name`, `namespace` or `executable`,
  positional arguments to `Node`, `LifecycleNode`, `ComposableNode` or
  `ExecuteProcess`, and extra positional arguments to `DeclareLaunchArgument`
  or `GroupAction`.
- Two nodes of one name built by alternative helper functions (chosen by an
  `if`, a lookup, an early return, a conditional `OpaqueFunction` or a method)
  were an error. They are a warning when the file does not show that both run
  in one launch; nodes from a helper the entry point always calls stay an
  error. The text now says that launch_ros starts both processes and logs a
  warning.
- The workspace check reported a helper module in `launch/` that only mentions
  `generate_launch_description` in a comment, string or docstring as missing
  it.
- The workspace check took `DeclareLaunchArgument`, `LaunchConfiguration`,
  `ParameterFile` or `Node` from another library for launch's when it compared
  launch files with packages, and did not follow an alias (`Node as RosNode`).
  These names are now resolved through the imports of the launch file.
- A package below a directory called `test` or `tests` was taken for tests:
  its endpoints were left out of the QoS checks, and the Stop check and
  `launch_validator.py` run on a directory did not report a `*_launch.py` file
  without `generate_launch_description`. Only directories inside the package
  count now.

QoS guidance (`scripts/qos_checker.py`, `scripts/qos_audit.py`):

- The QoS checker said a pair "connects" next to an incompatible verdict.
- `qos_audit.py` took a QoS profile of the user's own module, named like an
  rclpy profile, for rclpy's; profile names now come from rclpy only.
- Connext transient-local durability was described as served by the
  Persistence Service; the writer holds the samples.
- Vendor notes now say what each middleware does: Fast DDS blocking with
  reliable keep-last, its `fastdds shm` advice for transient local and what it
  reserves for a large depth (about `allocated_samples` samples up front, 100
  by default, under either preallocated memory policy, not the full depth),
  the Connext default send window and the cause of reliable keep-all blocking,
  and Zenoh's `MANUAL_BY_TOPIC` and lifespan wording.
- The QoS audit went through a Python file again for every variable that holds
  a QoS profile, and through a function again for every use of a profile that
  is changed after it is created. A file with several hundred of them, such as
  a generated one, could use up the time of the workspace check, which then
  reported no QoS finding and recorded no package state. Both are now indexed
  instead of searched for each name or use. The workspace check judges every
  pair as before but keeps only the incompatible ones, the ones it reports, so
  that hundreds of nodes with matching QoS on one topic no longer take memory
  for each pair.

Package generator (`scripts/create_package.py`):

- `--sros2` generated security files under which no process selected an
  enclave. Every process the generated launch files start now selects its own:
  the launch process through `ROS_SECURITY_ENCLAVE_OVERRIDE`, each node with
  `--enclave` and the override in its own environment, and
  `security/policies.xml` lists one enclave per process. The generated
  `security/README.md` signs the policies with `ros2 security
  generate_artifacts`, and its allow-all alternative creates every enclave
  with `ros2 security create_enclave`; it starts each launch file with the
  launch enclave and says when to regenerate.
- Names that cannot build or import were accepted: C++ keywords and
  alternative tokens, Python keywords, built-in and frozen modules and those
  every Python process loads at startup, names that clash with an import or
  dependency of the generated package, interface names rosidl rejects, and
  CMake reserved target names. They are rejected before anything is written;
  library callers get `ValueError`.
- A package named `yes`, `no`, `true`, `false`, `on`, `off` or `null` got a
  `params.yaml` key that loads as a boolean or null; the key is quoted now.
- `--force` onto a path where a file and a directory swap places failed with a
  traceback after a partial write; it stops before writing.

Installers (`install.sh`, `install.ps1`, `scripts/install_skill.py`):

- With Python 3.12 or older, a target or `--root` that is a link to itself
  ended `install_skill.py` and `validate_skill.py` with a traceback; they now
  give their JSON error.
- `install.sh` and `install.ps1` deleted an existing installation before its
  replacement was ready. The new copy or link is now built and checked next to
  the target, the previous installation is moved aside and restored if the
  final move fails, and a failed or interrupted run keeps it or names where it
  was preserved.
- A copied bundle whose scripts cannot start was installed. Before anything is
  replaced, every bundled script in the staged copy is imported and each
  command-line tool is started with `--help`; `install_skill.py
  --check-runtime PATH` runs the same check on any bundle.
- `install_skill.py` copied and recorded files generated in the source
  checkout (`coverage.xml`, `htmlcov/`, `.hypothesis/`, `.mypy_cache/`), so a
  reinstall reported drift; they are left out, and manifests that recorded
  them verify clean. `install.sh` and `install.ps1` copied them too,
  `install.ps1` also every `__pycache__` below the top level, and `install.sh`
  failed when a test run changed one of them during the copy. All three
  installers now leave out the same names, in every directory.
- `install_skill.py --verify` accepted JSON `true` or `1.0` as provenance
  schema 1, reported a broken file table as file drift and failed on a deeply
  nested manifest; it now reports each as an invalid manifest with short
  reasons. `install.sh` explains a manifest it cannot read instead of printing
  a traceback.
- `install.sh` and `install.ps1` recognised the source checkout only by the
  spelling of its path. `--force` onto the checkout under another name (a
  linked or mounted parent directory, a junction, another letter case)
  replaced it and deleted its `.git`, and a target that contains the checkout,
  or its repository when that is a linked worktree or its `.git` is a link,
  was accepted. All three installers now compare directories by identity,
  before a dry run and again right before the swap, and look for a mount of
  the checkout or of its repository below the target; `install_skill.py`
  already followed links to the checkout, but not mounts or letter case.
- `install.sh` and `install.ps1` answered a target that is a link to a
  checkout with the advice to run again on the resolved path. For the source
  checkout they then refused that; another clone they replaced, which deleted
  its `.git`. They now say to update that checkout or to remove the link, also
  where the source is a ZIP download, which has no `.git`.
- `install_skill.py` without `--force` moved aside and deleted a directory
  that another program created at the target while the copy was being built.
  It now stops, as the shell installers do.
- `install.sh` used another directory when a target path, or the path of the
  checkout, ended in a newline, or when `CDPATH` led to a directory of the
  same name. Such paths are refused now, and `CDPATH` is ignored.

Communication, executors, build and migration references:

- Content-filtered topics were described as Jazzy and later only; they are now
  shown as available in rclcpp since Humble and in rclpy since Jazzy, with a
  per-middleware support table, and the examples check the filtered field
  again.
- The service introspection example let its service go out of scope and
  presented the demo node's parameter as one every node has; it now keeps the
  service in a member and attributes the parameter to the demo node.
- The QoS diagnostic sample in the debugging reference flagged a compatible
  reliability pair and showed endpoint GIDs in a format and size no release
  prints; it now marks only real incompatibilities and shows GIDs as released.
- Changing `ROS_DOMAIN_ID` is no longer listed as a cause of a stale `ros2
  daemon`, since each domain uses its own daemon, and the safe domain ID
  ranges on Linux are complete.
- TF guidance presented the ROS 1 repeated-stamp warning as ROS 2 behaviour
  and said a stopped chain resolves only while the buffer's cache holds data;
  it now describes how ROS 2 tf2 stores repeated stamps, that a stopped edge
  keeps resolving at the latest time and that a chain mixing it with a live
  edge fails about the cache time later, the authority strings match what the
  tools print, and message GID availability is given per release.
- The executor reference said rclpy has no `EventsExecutor`; it has one from
  Jazzy, and the distribution table names the executors each release has.
- `StaticSingleThreadedExecutor` was given the wrong deprecation releases and
  was said never to pick up new subscriptions; it is described as deprecated
  in Kilted and removed in Lyrical and Rolling.
- The WaitSet example called a timer API that Jazzy and later do not have; it
  now compiles with each release's timer API.
- The lifecycle event matcher matched every action and compared relative node
  names; it now targets one action by its full name.
- The C++ lifecycle orchestrator ignored transition results and spun a node
  from inside its own callbacks; it now uses a private executor and callback
  group, checks each result, and does not add a node that already belongs to
  an executor, which rclcpp rejects.
- The launch `Command` substitution example ran its arguments together; it now
  keeps them separate.
- ROS 1 bridge guidance suggested an apt package that does not exist and YAML
  keys the bridge does not read; it now outlines a source build with the
  bridge's own keys and directional services, and fixes the entrypoint script
  and the bag conversion command.
- Kilted's end of life was given as a date that does not exist and Kilted was
  listed as a current distribution; the date is November 30, 2026, Kilted is
  listed as ended, and the support row of each distribution claims only the
  tiers REP 2000 lists.
- Dead launch-migration links now point to a live page.

ros2_control, realtime, safety and SROS2 references:

- The ros2_control hardware interface example sent commands in hash-map order
  and overrode an `on_init` signature that current releases deprecate or no
  longer have; it now sends commands in URDF joint order and overrides the
  signature they provide.
- The controller chaining example did not compile against the current
  controller API and forwarded an unset reference as a command; both are
  fixed.
- Controller availability, gripper migration and CLI notes did not match the
  released packages; they do now.
- The realtime guide showed one `RealtimePublisher` API for every release; it
  now shows each release's.
- The nav2 lifecycle manager is no longer described as restarting crashed
  processes.
- The SROS2 section said the middleware reads the security environment
  variables; it names rcl now.

Navigation, TF, sensor, manipulation and micro-ROS references:

- The DWB controller example is a complete entry with critics; the partial
  block made the controller fail to configure.
- The multi-robot Nav2 launch no longer nests the namespace twice and adds
  each robot's group to the launch description.
- The TF frame-listing commands did not finish or did not print every
  parent-child pair; they do now.
- The sensor reference no longer points Python code to a tf2_ros
  `MessageFilter`, which rclpy does not have.
- The topic-frequency diagnostic did not compile and misstated its alarm
  bounds; it now compiles, uses the node clock and states its real bounds.
- AprilTag localization no longer reads a pose field the message does not
  have; it feeds a rectified image and resolves tag transforms from a bounded,
  time-limited queue that tolerates late or missing TF.
- The sensor C++ examples (point cloud to map, RGB-D sync, message_filters,
  diagnostics) did not build on every release; they now build on Humble
  through Rolling, with `.hpp` headers, QoS arguments and tf2 constructors
  chosen by the rclcpp version, and the cv_bridge header by availability.
- The JointState example no longer indexes empty or partial arrays.
- The micro-ROS reference used one transport framing for every link,
  unsynchronized IMU stamps, an executor not prepared before its loop, an apt
  install of an agent that has no apt package, and a wrong distribution table
  and agent middleware. Framing now matches the link type, IMU stamps use
  agent-synchronized epoch time, the executor is prepared before the loop, the
  agent is built from source, and the table and middleware are corrected.
- The sensor reference listed Kilted as current and said positional
  `static_transform_publisher` arguments were removed in Jazzy; it now marks
  Kilted end of life, lists Lyrical, and says they are deprecated through
  Kilted and rejected on Lyrical and Rolling.
- Compressed image transport parameter names were given in one form; they now
  match each distribution.
- The Nav2 behavior-tree migration note was headed for Kilted and placed the
  converter in the Nav2 repository; it is now a Jazzy note and names the
  converter BehaviorTree.CPP ships, which its package does not install.
- Map save and load commands used `~` after `:=`, which the shell does not
  expand, and did not activate map_server; they now use a path the shell
  expands, activate map_server and verify the latched map.

Deployment, testing, rosbag2 and simulation references:

- The bag recording examples use the option spelling each distribution accepts
  (`--topics` from Jazzy on, positional topics on Humble) and no longer use a
  maximum-duration option that does not exist; the testing reference notes the
  Humble release that `--node-name` needs.
- The bag playback test example played before the detector was up; it now
  starts the player paused and resumes it from the test once the detector is
  ready.
- The controller-loading launch test publishes the robot description on the
  topic current controller managers subscribe to and works in a namespace; it
  could never load controllers on Jazzy or later.
- The bag reading loop used a read call that later releases deprecate or
  remove; it now works on every supported distribution.
- `ros2 lifecycle` and `ros2 doctor` invocations and sample outputs, and the
  bag info sample, did not match the released command-line tools; they do now.
- CI workflow examples ran `source` under sh in a container and gated on
  commands whose exit status does not reflect the result; they now use bash
  explicitly and gate on results, and the launch test examples bind every name
  they use.
- The environment-variable table said console colour was always on; it is
  automatic by default, on when the log stream is a terminal.
- The runtime-provenance reference said a process's `AMENT_PREFIX_PATH`
  decides where every launch file, YAML and plugin comes from; a table now
  says how each is located and whose environment decides, and
  `/proc/<pid>/environ` is described as the environment the process started
  with.
- Gazebo plugin-name guidance named only some distributions; it now names
  every supported one.

### Changed

Hardware actuation check:

- A literal read-only service type (`GetState`, `ListParameters`,
  `IsProgramRunning`) called under a hardware namespace was a high-confidence
  finding and is now none. Users of `ask` are no longer asked about these
  queries.
- `ros2 service call` with `SetParameters`, `SetParametersAtomically` or
  `ChangeState`, `ros2 param load`, and a `Bool` published to an enable-like
  topic were no finding. They are now judged like the matching command-line
  rule, or reported as not evaluated when the request cannot be read; a `Bool`
  topic is never more than not evaluated. The request of the three service
  types also counts when the name of the service reports nothing
  (`/test/get_config`) or cannot be judged (`/enable`), except for turtlesim
  names. Users of `ask` are asked more often.
- `SwitchController`, `LoadController`, `UnloadController`,
  `ConfigureController` and `SetHardwareComponentState` of
  `controller_manager_msgs` were a finding only when the name of the service
  said so, and `CleanupController` was not looked for. A call of one is now a
  high-confidence finding whatever the service is called, except for turtlesim
  names. So are `ros2 control cleanup_controller` and `unload_controller`,
  which were no finding. Users of `ask` are asked more often.
- A forced reload of the controller libraries, which stops every active
  controller, was no finding: `ros2 control reload_controller_libraries
  --force-kill`, and a `ReloadControllerLibraries` request with `force_kill:
  true` under any service name. It is now a high-confidence finding. When it
  is not literally forced, it is not evaluated if the request cannot be read,
  if `force_kill` is not a bool, or if an argument of the call (`-r $RATE`) or
  a word of the command (`-c "$CM"`) is known only at run time, quoted or not;
  words after `--ros-args` do not count. Users of `ask` are asked more often.
- A `ros2 service call` whose name has an action verb that cannot be judged
  from its name and type, such as `/dashboard_client/power_on`, passed without
  a finding. It is now reported as not evaluated. Users of `ask` are asked
  more often.
- Every call through a tutorial interface package was exempt. Now only
  turtlesim names are, and a package exempts a call only when nothing else
  matches, so `example_interfaces` `SetBool` and `Bool` on hardware names are
  reported. Affects users of those packages.
- A `--help` taken by a ROS parser (`ros2 run --help teleop_twist_keyboard`,
  `ros2 topic pub ... --help`, `ros2 control switch_controllers --help`) was a
  high-confidence finding and is now none; a `--help` passed on to the
  executable, or after `--ros-args` in a `ros2 control` command, keeps the
  finding. Affects users of `ask`.

Stop hook and adapter:

- A package whose path was long or held a space, quote or `$` was silently
  left out of the session record. Every package with a plain relative path is
  now followed: when no command can be written for it, its tests are asked for
  with a line that says why, and packages whose path is not a plain relative
  path are counted in one note. Affects workspaces with long or unusual
  package paths; a record written by 1.12.1 is still read.
- A file name that is not UTF-8 stopped the Stop check with a traceback, so no
  report came. On POSIX such a name, and a name with a backslash, is now shown
  in the report's `file` with the backslash doubled and the byte as `\xNN`; a
  finding in a file whose name holds a backslash is therefore shown once more.
  Affects readers of the Stop report, which `hook_contract.from_display` maps
  back to the path.

PreToolUse code check:

- `global` and the deprecated `node_executable=`, `node_name=` and
  `node_namespace=` keywords were matched by a pattern that preferred false
  positives. They are read from the Python syntax tree, text that does not
  parse is matched with a narrower pattern, and an edit is reported only for
  the lines it writes, so docstrings, comments, C++ files and names such as
  `controller_node_name=` no longer warn. Affects users who saw these warnings
  for text that is not code. A `replace_all` rename of a module variable now
  warns at each `global` line it rewrites.

Workspace and launch checks:

- A launch `Node` or `ComposableNodeContainer` without `package` was an error;
  it is information now, and only when the executable is not a path, which
  launch runs through `PATH`. The message for a hard-coded absolute executable
  path says to give `package=` and the bare executable name. Affects users who
  relied on the error to catch a forgotten `package=`.
- `GroupAction()` without `actions` was a warning that an empty group has no
  effect; it is an error now, because building the launch description raises
  `TypeError`. `GroupAction([])` and `GroupAction(actions=[])` stay valid.
  Affects launch files with an argument-less `GroupAction`, which never
  loaded.
- The workspace check took only `*.launch.py` files and files under `launch/`
  as launch files. A `*_launch.py` file elsewhere that defines
  `generate_launch_description` at module level and is not a test is one now.
  Affects packages that install launch files from directories such as
  `bringup/`: they now get launch, install-rule and executable findings.
- `launch_validator.py` 0.2.0 adds the public functions `binds_entry_point`,
  `imports_launch`, `import_names` and `action_kind`, which the hooks share.
  Affects code that imports the module.
- In the Stop hook, a nav2 YAML file with a custom tag or a value that cannot
  be built (`!!bool maybe`) was a "YAML syntax error"; it is listed in
  `checks_skipped` now, and real syntax errors stay errors. Affects Stop hook
  users whose nav2 files use custom tags.
- A publisher and subscription that are QoS-incompatible gave a late-joiner
  note besides the incompatibility; only the incompatibility is reported now,
  and the late-joiner note names the publisher it pairs with. Affects readers
  of the QoS findings.
- `qos_audit.py --json` 0.2.0: YAML dates are strings, `.inf` and `.nan`
  become the strings ".inf" and ".nan" with an optional `converted` field, and
  the output is strict JSON. Affects consumers of `qos_audit.py --json`.
- QoS checker vendor notes: Cyclone DDS reliable keep-last pairs get no
  watermark note, reliable keep-all gets one note naming the writer-history
  watermarks, and the Fast DDS lease-duration and Cyclone DDS deadline "too
  small" warnings, which had no upstream basis, are removed. Affects readers
  of the vendor notes, who see fewer of them.
- As false positives are removed, a workspace that failed may now pass. New
  errors may make one that passed fail: an executable name in a launch file
  that the package does not install, now also found when `setup.py` has no
  `entry_points`, when the launch file imports `Node` under another name and
  in a `*_launch.py` file outside `launch/`; an entry point that a repeated
  key replaces; and an import of a name that a module which only reads or
  mentions `globals()` does not define. Affects CI that gates on the exit
  status of `workspace_checks.py`. The new findings about nodes with a thin
  entry module, remap rules that miss the namespace and parameter files held
  in launch variables are warnings, which do not change the exit status.

Package generator (`scripts/create_package.py`):

- `--force` regeneration left files that only the earlier options wrote (fleet
  launch, security files, lifecycle node, another package type) in place with
  exit 0. It now exits 1 without writing, lists each such path with the
  options that wrote it, and never deletes files. Affects users and scripts
  that regenerate with fewer files through `--force`.
- `--sros2` with `--type interfaces` or `--type hardware_interface` exited 0
  with a security README for launch files that do not exist; it is an argument
  error (exit 2) now. Affects scripts that pass that combination.
- Package names shorter than two characters or with `__` were accepted; they
  exit 1 now (`ValueError` for library callers), as REP 144 requires. Affects
  users of such names.
- Every name passed the host-dependent checks. A name now fails when this host
  shows that the build or import breaks: a C++20 keyword where the sourced
  rclcpp requires C++20, a macro the host compiler predefines in GNU mode
  (`linux`, `unix`), or a standard library name whose package directory breaks
  `setup.py` or pytest. When the host cannot decide, a note is printed and
  generation goes on, so one name can pass on one host and fail on another.

Installers:

- `install_skill.py --verify` called a manifest `clean` when its files matched
  whatever it listed. `clean` now also needs a valid schema-1 manifest of this
  skill (exact `skill_name`, every schema-1 field, a well-formed file table);
  an invalid one is `unverified`, its problems are listed in the new
  `manifest_errors` field, and `drifted` means file changes only. `--force
  --discard-local-changes` no longer replaces a directory whose manifest is a
  valid record of another skill, and `install.sh` and `install.ps1` refuse a
  manifest that is a link, a directory or a junction, or that has empty or
  case-colliding top-level keys; `install.ps1` reads only the exactly named
  `schema_version` and `skill_name`. Affects anyone who edited a manifest by
  hand, parses `--verify` output or reuses one target directory for different
  skills.
- `install.sh` and `install.ps1` took no lock; they now take the same
  `.ros2-engineering-skills.install-lock` directory as `install_skill.py` in
  the target's parent, and a lock left by an interrupted run is reported with
  its path and must be removed by hand. Affects users who install concurrently
  into one parent directory or re-run after a killed install.
- No installer replaces a target that holds a `.git` entry any more, even with
  `--force`: a clone lost its history, stashes and unpushed commits that way,
  and a linked worktree its connection to its repository. Update that checkout
  with `git pull` or choose another target. Affects users who cloned the
  repository into a skill directory and updated it with an installer.
- `install.sh` and `install.ps1` refuse a target that they cannot compare with
  the source checkout, such as one in a directory that cannot be entered. To
  replace an installation, `install.sh`, and `install.ps1` on Linux and macOS,
  need a `find` that knows `-samefile`. All three installers refuse a target
  path with a newline in it, and refuse to replace an installation when the
  `.git` of the source is a file that cannot be read.

Communication, executors, build and migration references:

- The C++ action server example was a fragment that joined its worker from a
  callback, reported success on shutdown and left unfinished goals to the
  goal-handle destructor. It is now a complete node with a stated
  one-goal-at-a-time policy: one worker owns every terminal call, cancel and
  completion are decided under one lock, stop or shutdown never reports
  success, and the node reports unfinished goals; the multi-goal executor
  example follows the same rules. Affects anyone who copied either example.
- Zenoh configuration examples used `file://` URIs, which rmw_zenoh cannot
  load, and a multi-robot router layout in which robots could not reach each
  other. They now use plain file paths and connect the robot routers. Affects
  multi-robot Zenoh setups.
- Discovery guidance presented `ROS_LOCALHOST_ONLY` as current and another
  default for `ROS_AUTOMATIC_DISCOVERY_RANGE`. It now uses the range and
  static peers from Jazzy with rcl's defaults, marks `ROS_LOCALHOST_ONLY`
  deprecated in Jazzy and removed later, and shows Humble without the new
  variables. Affects users who limit discovery.
- The workspace guide's selective-build snippet missed changes in package
  subdirectories, its `ros2 trace` commands did not match each release, and it
  recommended `ament_target_dependencies`. The snippet now maps files by
  `colcon list` path prefixes, the trace commands follow each release, and the
  CMake examples use `target_link_libraries`, since
  `ament_target_dependencies` is deprecated in Kilted and removed in Lyrical
  and Rolling. Affects CI scripts and CMake files copied from the guide.
- Component containers were listed the same for every distribution. Their
  names and executor options are now given per distribution: Lyrical keeps
  `component_container_mt` and `_isolated` as deprecated wrappers, and Rolling
  has only `component_container` with `--executor-type`. Affects launch files
  that start a container on Lyrical or Rolling.
- The executor guidance suggested `EventsExecutor` from Kilted on. It now
  suggests the experimental `EventsExecutor` from Jazzy or, where the rclcpp
  release has it, the non-experimental `EventsCBGExecutor`. Affects users
  choosing an executor.
- The rospy-to-rclpy table said rclpy has no rate and passed over undeclared
  parameters and `/rosout`. It now gives `create_rate` with the thread it must
  sleep in, preferring timers, declares parameters and describes `/rosout`.
  Affects ROS 1 migration users.

ros2_control, realtime, safety and SROS2 references:

- The hardware interface example read a closed device while inactive on Jazzy
  and later and wrote commands while inactive on Humble. It now keeps the
  device open from configure to cleanup and sends nothing while inactive.
  Affects hardware interfaces built from the example.
- The joint-limit guidance said the hardware interface clips commands to URDF
  limits. It now says when the controller manager enforces limits on each
  release, how continuous joints are limited and how to confirm it in the
  startup log. Affects users who rely on URDF limits.
- Hardware error recovery: `on_error()` closed nothing, so recovery never
  reopened the device through configure, and the transient read example stated
  no tolerance. It now sends a non-blocking stop request, closes the device
  and returns quickly; the device is reopened only through configure, and the
  read example states how many failures it tolerates. Affects hardware
  interface authors.
- The heartbeat watchdog relied on QoS events that some middlewares never
  deliver and used `std_msgs/Empty`. It now detects silence with a
  steady-clock timeout, is healthy only after a first valid heartbeat, latches
  the fault also when a late heartbeat ends the gap before the timer checks
  it, and uses `std_msgs/Bool` so a driver can revoke explicitly. The driver
  snippet latches its own fault and publishes `false` until it is restarted,
  so after a revocation the driver is restarted before the watchdog. The
  permit callback in the safety reference judges the gap since the last
  message in the same way. Affects anyone reusing these examples.
- Access-control verification counted a failed spoof attempt as proof. A probe
  on a mock topic is now classified as denied, delivered or inconclusive, and
  only an explicit middleware denial next to a working positive control
  counts: the probe's own enclave must have initialised, and the
  access-control plugin must name the refused operation and topic. A timeout,
  a missing security file or `Permission denied` on a file stays inconclusive.
  The procedure generates its test keystore after exporting the test domain,
  because sros2 writes the domain in effect into governance and permissions.
  Affects anyone validating an SROS2 policy.
- Certificate rotation reached only the first robot in the list, because ssh
  read the rest of the list from standard input, and sent that robot the whole
  enclaves tree; the Docker deployment copied enclave keys into the image.
  Every robot is now rotated, each line of the list naming a robot and its
  enclaves: it receives a checked bundle with only those enclaves and switches
  generations through a symlink, and the keystore is bind-mounted read-only at
  run time. A failed or unreachable robot, an interrupt, a hangup or a stopped
  keystore sync ends the run with a report of what changed. A kept file lists
  the switched robots and marks one whose switch was not confirmed, also when
  the report is lost with the terminal. The staging copy of the CA keys is
  deleted on every exit the script can catch. Affects fleets using the
  rotation script and SROS2 container deployments: a robot list with hostnames
  only, the 1.12.1 form, must be extended with each robot's enclaves (a line
  without one stops the script before any robot changes), and the first run
  keeps the old directory, which an operator must delete.
- The realtime guide called the realtime_tools buffer lock-free and returned a
  priority-inheritance mutex by value. It now describes the buffer as it is,
  initialises the mutex in place, and its sharing examples compile on their
  own. Affects realtime code copied from the guide.
- The fleet health check relied on the exit status of `ros2 topic echo`. It
  now judges every diagnostics status and exits non-zero on ERROR, STALE or no
  data; `ros2 topic echo` is described as inspection only. Affects fleet
  health scripts.
- The lifecycle bringup example wrapped a plain vendor driver as a lifecycle
  node and activated on the goal state alone. It now drives a lifecycle node
  and activates once after a successful configure. Affects bringup launch
  files copied from the reference.

Navigation, manipulation and micro-ROS references:

- The Nav2 collision monitor was described as an independent safety stop, and
  its example did not load on every distribution. It is described as a
  software filter on the command path with its limits (other publishers bypass
  it, stale data is handled per distribution, nothing is certified), and
  Humble and Jazzy-and-later get separate example blocks that act at the same
  point count. Affects integrators who rely on it as their only stop.
- The MoveIt Cartesian example executed a path that reached most of the
  waypoints. It now executes only a complete path, uses the current
  `computeCartesianPath` form, checks the time parameterization result, and
  nests the Humble Servo parameters so the node reads them; a partial path
  needs an explicit application policy, verified in simulation first. Affects
  arm applications built from the example.
- The micro-ROS `cmd_vel` subscriber drove the motors directly from each
  message. Motion now starts disabled, a command timeout or a lost agent link
  stops and latches, also when the next command arrives before the timeout
  check runs, and only an explicit re-approval followed by a new command
  resumes. Affects firmware authors who copied the example.

Deployment, testing, rosbag2 and simulation references:

- The bag regression CI block started playback before its recorder had
  subscribed, signalled processes it had not started, and could report success
  when recording had failed. It now waits until its own recorder has
  subscribed, delays the first played message so the system under test can
  discover the player's publishers, stops only its own recorder, and returns
  the recorder's and play's failure codes; the comparison with the baseline
  bag stays the real check. Affects anyone who copied the CI script.
- The simulation motion test could pass a robot that never moved and fail one
  facing backwards. It now takes a baseline pose, needs new odometry with
  advancing stamps, measures progress along the robot's initial heading, and
  sends a zero command when it ends. Affects tests copied from the simulation
  reference.
- The health monitor example measured message age on the ROS clock and
  subscribed to laser scans with the default QoS, so a paused simulation hid
  silent topics and best-effort scanners never matched. It now uses the steady
  clock and sensor-data QoS. Affects health monitors built from the example.
- Bisecting by first stop named the topic whose last message is earliest as
  the cause. Topics that stopped together now form one group, and the earliest
  group is a candidate, not a proven cause. Affects incident analysis that
  follows the procedure.
- The OTA update judged health with commands whose result did not matter and
  rolled back without checking again. It now re-checks health after a rollback
  and tells success, rolled back and rollback failed apart. Affects OTA
  scripts copied from the reference.
- The runtime image installed build and test dependencies. Its rosdep step now
  installs execution dependencies only. The base image `ros:<distro>`
  (ros-base) still contains build tools; start from `ros:<distro>-ros-core`
  for an image without them. Affects images built from the example Dockerfile.
- The compose example and the scripts that use it disagreed on service names,
  image tags, mounts and middleware selection; they now agree. Affects
  deployments copied from the reference.
- The Gazebo pairing matrix shows the default Gazebo per distribution, marks
  Kilted end of life and recommends Lyrical with Jetty for new projects.
  Affects users choosing a simulator version.
- Humble with Harmonic was forbidden; it is now a "use with caution" pairing
  through the separate non-official binaries. Affects Humble users who need
  Harmonic.

Validation and CI:

- A new `ros2-reference` CI job runs the runtime checks of reference examples
  and of the package generator for each distribution in its own image and time
  budget, in isolated mock graphs, and prints each gate as executed, skipped
  or excluded. A gate that expects a failure asks for its reason, and a
  documented test that was skipped or never ran is not a pass. The core ROS
  job keeps its limit; it now requires a result of every generated gtest, and
  its DDS example check counts only where a malformed file is rejected first.
  Affects contributors who change the references or the generator.

### Known limitations

Hardware actuation check:

- Service and topic names outside the vocabulary (`resend_robot_program`, Spot
  `claim`) are not detected; `Empty` topics used as enable switches are not
  checked, and a `Bool` topic is never a high-confidence finding.
- A `SetBool`, or a type of a driver's own, called under a query name
  (`/driver/get_power`) is not detected. Turtlesim names (`/turtle1/...`) are
  exempt whatever the type.
- A reload of the controller libraries without `force_kill` is no finding. The
  controller manager refuses it while a controller is active, but it unloads
  the inactive ones.
- The file given to `ros2 param load` is not read, and text that reads as a
  command that can move hardware is reported as not evaluated although nothing
  runs it, for example in `/bin/echo ros2 topic pub ...`, in an expression
  after `-e` (`perl -e`, `git grep -e`) or in a here-document given to a
  program with an argument named like a shell or like `ssh` before another
  word (`gh issue create --body-file - --label bash`). A program whose path is
  known only at run time is not seen behind a launcher outside the hook's
  tables (`unbuffer "$PREFIX/bin/ros2" ...`), and neither is a command that
  GNU `sed` runs with its `e` command.
- Words that a command receives only at run time are not looked for in these
  places, and nothing says so: the words that `xargs` adds to a command, `ros2
  $ARGS` with one word for the whole command, `\$VAR` in a here-document
  without quotes, an option value (`-r $RATE`) or a further word of a service
  call other than a reload, a word among the options of a shell before its
  command string (`bash $OPTS -c '...'`), and in the `ros2 control` commands
  other than a reload a `--set-state active` within such a word
  (`load_controller jtc $OPTS`) or a `--help` after it (`-c $CM --help`).
- A command is not followed, by this check or by the destructive-command
  check, in `docker container exec` and `docker container run` (`docker exec`
  and `docker run` are), in a string given to `ssh` through a pipe or a
  here-string or to `su -lc` or `su --command=`, in a substitution inside
  `${...}` or `$((...))`, and in a word written as `$"..."`. The input of `su
  -`, `sudo -i` and `sudo -s` is not followed either; the text patterns still
  refuse a plain `rm -rf /` in a here-document. A here-string given to a shell
  (`bash <<< '...'`), a script piped to a shell in `docker exec`, and a
  here-document for a shell named in an `ssh` command (`ssh host bash`) are
  not followed either: this check reports them as not evaluated, and the
  destructive-command check says nothing.
- A command string after `+c` and a script that a shell reads from a path such
  as `/dev/stdin` or `<(...)` are not read. The destructive-command check does
  not read a script piped to `bash -s` with arguments.
- `coproc` is followed by the actuation check only, not by the
  destructive-command check, and a job that `at` or `batch` reads from
  standard input is not followed. With a Humble ros2cli a `ros2 param set`
  with several pairs fails, yet every name in it is checked.

Stop hook and adapter:

- A script fed to a shell through a here-document is not read for test
  commands.
- A `cd` and a file run by `source` or `.` are taken to succeed, and the file
  is not read: it is taken to leave the directory as it was, as the setup
  files colcon and ament generate do. A sourced script that changes the
  directory, or a missing one followed by `&& cd`, places the tests after it
  wrongly.
- A test command after `exit`, `return`, `throw` or `exec` on the same line
  counts as run, and so do both branches of a PowerShell ternary, as in
  1.12.1.
- After a `cd` into a directory that does not exist, a test behind `;` runs
  where the shell stayed. It is asked for again, and so is one started in a
  directory, or given a path, that was removed or renamed before Stop.
- A test command given a path that is not there still counts when that path is
  a bare word (`pytest tests`) or comes right after a long option the hook
  does not know (`pytest --lf src/gone`). As in 1.12.1.
- `python3 -m unittest` counts as testing a package also when it finds no test
  there: discovery enters only directories with an `__init__.py`, and it does
  not collect pytest-style functions. As in 1.12.1.
- Options in a configuration file (`addopts`, `testpaths`,
  `colcon_defaults.yaml`) or in an exported `PYTEST_ADDOPTS` are not read.
  With `PYTEST_ADDOPTS=...` in front of the command its tests are asked for
  again, even when the value does not change which tests run.
- In a PowerShell command the directory is not followed past `Pop-Location`, a
  `cd` in a pipeline (`cd src/demo | Out-Null`) or a `cd` with an option other
  than `-Path`, `-LiteralPath`, `-PassThru` and `-ErrorAction`. Tests run
  after one of these are asked for again; 1.12.1 counted them.
- When Git needs more than 6 seconds to list the changes, the files are
  checked whether changed or not. In a large repository on a slow disk the 9
  seconds of the check can end before the changed file is reached; a
  `Skipped:` line then says what was not listed or checked. 1.12.1 waited
  longer for Git.
- One file that a slow disk keeps waiting past the adapter's 12 seconds loses
  the whole check of changed files, also what it had found by then. The user
  is told only that the validator could not run (`TimeoutExpired`). As in
  1.12.1.
- A submodule that Git shows as unchanged is not asked for its own changes:
  clones in its ignored directories, and changes in a submodule of its own
  that a Git setting hides (`submodule.<name>.ignore`,
  `diff.ignoreSubmodules`), are not seen by the check of changed files, and no
  `Skipped:` line says so. A session started in that submodule sees them.
- The adapter's own look at the workspace root has no time limit besides the
  client's, so on a disk that takes seconds for each call the client can still
  end a Stop before it answers.
- The workspace report can still show a file name that is not UTF-8 with an
  escaped character.

Workspace and launch checks:

- The workspace report does not check a `launch/*_launch.py` file that only
  imports launch and never spells `generate_launch_description`; the Stop hook
  and the command line still report it.
- The workspace check calls a file a test by a broader rule than the launch
  validator and the Stop check, so a file such as `launch/testing_launch.py`
  is checked by one and not the other.
- Only direct calls of module functions and
  `OpaqueFunction(function=<function>)` are followed to decide that a helper
  runs, so nodes built in methods or through dynamic calls are compared as
  possible alternatives (warning), as is a node built by an `OpaqueFunction`
  beside one of the same name built directly.
- In a launch file that pushes a namespace, a duplicate node name is a warning
  instead of an error when the check cannot tell where a node held in a
  variable is placed, even if it is a real duplicate that 1.12.1 reported as
  an error. Unless both nodes stand in one group, this can be so for a
  variable name that the file binds or uses more than once, a list that is
  changed in another way than by `append()`, `extend()` or `+=`, or by these
  in a branch, in a loop or after its use, nodes held in an attribute of an
  object or taken out of a list or dict one by one, a loop, and a function
  that is called more than once or in a group; for a group with
  `scoped=False`, `forwarding=False` or `launch_configurations=`, a push with
  a condition, and actions that follow a call the check does not know; and for
  a namespace that is computed or set at launch, unless both groups push the
  same expression and the file does not set what it reads. It is also so after
  a `with` block of `suppress()` or of a context manager that the file writes
  to end an error. It is so for the whole file when that uses
  `PushLaunchConfigurations`, `PopLaunchConfigurations` or
  `ResetLaunchConfigurations`, a star import from a module outside of launch,
  `globals()` and the like, or a text that remaps names (`__ns`, `__node`).
  Two nodes that 1.12.1 did not compare are reported only when both are sure
  to start in one place. Nodes held in class attributes keep the error of
  1.12.1, also below different namespaces.
- Included launch files and imported modules are not read. An included file is
  taken to end the namespaces it pushes, and both to leave the launch
  configurations of the file as they are. The same is taken of a launch
  description that the file writes itself and includes. Two nodes held in
  variables that only such a push or change brings together are not reported,
  also where 1.12.1 gave an error. Calls of a name such as `Node` that the
  file binds to something else than a launch class as well
  (`functools.partial()`, a function) are not checked.
- When no variable holds the nodes, a push that is joined with `+`
  (`[PushRosNamespace('one')] + [Node(...)]`), written in a tuple or added to
  the launch description with `add_action()` is not applied to the nodes after
  it. The two nodes of `a if sim else b` are read as one place, also when
  variables hold them. Each can give a false duplicate, as in 1.12.1, and now
  also for a `Node` imported under another name, which 1.12.1 did not compare.
- Two nodes that no variable holds are not compared in groups that push a
  namespace held in a variable or set at launch (`PushRosNamespace(ns)`), as
  in 1.12.1. This now also holds for `PushROSNamespace` and import aliases,
  which 1.12.1 did not know: it reported such nodes, rightly or not. Nor is a
  node whose own `namespace=` is not written as a text, or whose `**kwargs`
  may pass a namespace or a condition, unless the file writes them out as
  dicts without these keys, gives their names to nothing else, and only
  unpacks them or reads their items (`COMMON['output']`, `COMMON.get()`,
  `COMMON.items()`); 1.12.1 compared a node with any `**kwargs`.
- `GroupAction(*args)`, `GroupAction(**kwargs)` and other unpacked arguments
  are not judged; XML and YAML launch files are not checked; Python that uses
  syntax newer than the hook's interpreter is checked with the narrower text
  patterns.
- A module that takes its own namespace or module object (`globals()`,
  `sys.modules[...]`, `importlib.import_module(__name__)`, a frame's
  `f_globals`) and stores it, returns it or hands it to other code is not
  judged for `import-name` and `entry-point`, even when that code only reads
  it (`this = sys.modules[__name__]`, `typing.get_type_hints(cls,
  globals())`). A module that calls `setattr()` on a module, or writes a
  module's `__dict__`, is not judged either, whether it has that module from
  an import, `importlib.import_module()`, `__import__()` or
  `inspect.getmodule()`: the file alone does not tell whether it is the module
  itself. `setattr()` on a name that an import binds anywhere in the file, or
  that the same function also binds to such a module (`driver =
  importlib.import_module(name)`, later `driver = driver.Driver()`), counts as
  one. A module that gives itself a name in a way that is not followed (an
  attribute assigned to a module held in a name, a function's `__globals__`,
  `setattr` under another name, a module passed in `**kwargs`) can still get a
  false finding for that name.
- A module that calls `exec()` is not judged for `import-name` and
  `entry-point`, because the code may bind any name in it, unless `exec()` is
  given only dictionaries written out in the call (`{}`, `dict()`) or names
  that one plain assignment (`names = {}`, without an annotation) binds to
  such a dictionary. 1.12.1 judged the entry points of these modules.
- When an edit leaves a launch file unparsable, or the file is larger than 1
  MiB before or after it, the edit is checked by what its own text shows: a
  lone assignment such as `node_name = LaunchConfiguration('name')` is
  reported as a deprecated keyword, and one passed through an alias that only
  the file imports, such as `RosNode`, is not reported unless the file on disk
  is at most 1 MiB and parses.
- A MultiEdit with many `replace_all` edits of a very frequent character, such
  as a space, in a file near 1 MiB can take longer than the 8 seconds of the
  check before an edit. The edit is then not checked, and the hook says that
  the validator could not run; 1.12.1 finished in time.
- The CMake install rules of a mixed CMake and Python package are not
  modelled; such a package is not judged by them.
- `launch-executable` does not judge a package whose `data_files` a function
  works out, such as `data_files=package_files(data_files, ['launch/',
  'config/'])`, because the function may install into `lib/<package>`. The
  same holds when a destination that is not written out whole is held in a
  name that a loop, a comprehension or a parameter in `setup.py` binds too.
  1.12.1 judged these packages.
- A destination that is written out whole and held in a name counts as written
  even when a loop, a comprehension or a parameter of the same name holds
  another one (`dest = 'share/demo'` beside `def add(dest, names)`). An
  executable installed only through the other one is then reported as missing.
  1.12.1 did so in a `setup.py` with `entry_points`.
- A `setup.cfg` whose values stand for more than 512 KiB of text is treated as
  a file that cannot be read.
- `launch-executable` does not see an executable that `setup.py` adds to
  `data_files` through a second name for the list, through the file list of an
  entry taken in a loop, through another list that holds the list, or after an
  import, a loop or a `with` block binds the name again. In a package whose
  `setup.py` has `entry_points` it reports such an executable as missing, as
  1.12.1 did; a package without that keyword is not judged then.
- A `setup.py` that Python cannot parse is not reported by a check of its own
  and not named in a `Skipped:` line. `launch-executable`, `entry-point`,
  `parameter-name`, `remapping`, `lifecycle`, and `parameter-section` for a
  node that the launch file gives no `name`, are then silent for the package,
  and `install-rules` takes any mention of the directory in the file, even in
  a comment, for an entry. 1.12.1 did the same.
- Names in `[options.entry_points]` of `setup.cfg` count as installed even
  when `setup.py` passes entry points of its own, although setuptools then
  ignores that section, so a launch file that uses such a name gets no
  finding.
- `remapping` does not report `~/x` for a node that creates the relative name
  `x`, although rcl does not apply that rule. A namespace that a Python launch
  file of a package pushes, or sets with `SetRemap('__ns', ...)`, counts for
  every node of the package; one pushed in an XML or YAML launch file is not
  seen.
- QoS override kinds are read only from `with_default_policies()` without
  arguments or a literal `policy_kinds`; other forms and C++ override options
  are not judged, and override values in QoS-override YAML are not
  type-checked.
- Humble `ros2 param load` and composable-node loading read keys with PyYAML,
  so their key typing can still differ from rcl.
- Parameter files built with keyword arguments, rewritten YAML or
  substitutions, interface-field annotation typos, names a star import brings,
  and a node handed to code the check does not read are not judged;
  `rclpy.QoSProfile` at package level is recognised only from Kilted, and the
  Zenoh lifespan wording covers the distributions checked.
- `parameter-name` and `remapping` do not judge a node that reads more than 64
  package modules, its entry module among them, or whose modules call
  `__import__()` or import a module by a relative or computed name
  (`importlib.import_module(name)`; a message module written in the call as
  `package + '.msg'` or `f'{package}.msg'`, also `.srv` and `.action`, is
  fine). 1.12.1 judged these nodes.
- `parameter-name` and `remapping` do not judge a node whose class, or a class
  of the package it derives from, has no `__init__` of its own, such as one
  created as `Talker('talker')`. 1.12.1 judged these nodes.
- `parameter-section` reads a file name put together with `+` or an f-string
  (`robot + '_' + 'params.yaml'`) as the part that is written out, so it can
  compare the wrong file, as in 1.12.1.
- A program that makes a node of its own and a node of another package's class
  (`from other_pkg.filt import Filt`) is read for its own node only, so a
  parameter or remapping of the other node can get a false finding, as in
  1.12.1.
- The workspace check follows a node into the package modules it imports,
  which takes longer than in 1.12.1. On a package that launches very many
  Python nodes with many modules each, the hook can reach its 8 seconds; its
  report then says what was not checked. `workspace_checks.py` run by hand has
  no time limit.
- `missing-qos` does not judge a class whose base class comes from another
  package and is not found in the workspace, `PYTHONPATH` or
  `AMENT_PREFIX_PATH`, or cannot be followed there to its own base (a star
  import, a base named through its module), unless another base is a node or
  the class uses itself as one, for example by calling `self.create_timer()`;
  `docs/SKILL_CONTRACT.md` lists what counts. Nor does it judge a call on an
  object that a function or an attribute of `self` shows to be of such a class
  (`navigator = BasicNavigator()`). 1.12.1 reported both. When the class is
  only missing, source the environment that has it before you start the
  client.
- `missing-qos` can still report a call that is right, as 1.12.1 did, when the
  base class is not found and is no node or gives `create_publisher()` a
  default QoS, and when the base class is named through its module
  (`base.BaseNode`), which is not read.

Package generator:

- `--force` refuses when a hand-written file sits on a path an earlier option
  combination would write and every other file of that combination exists
  (directories are no evidence: git keeps no empty directory); it never
  deletes it. A partly deleted earlier generation is not detected, and edits
  to files the new options write are overwritten, as before.
- Interface packages only get a note for C++20 keywords, and without a C++
  compiler the macro check is skipped silently.
- SROS2 permissions embed `ROS_DOMAIN_ID`, so changing the domain needs
  `generate_artifacts` again, and the generated policies allow every topic,
  service and action for each enclave. The runtime SROS2 check runs in CI only
  on the distributions its log lists as executed; Rolling is excluded.

Installers:

- `install.sh` and `install.ps1` run the runtime check with `python3`, the
  interpreter the hooks run. When it is older than Python 3.10, which is not
  supported, both warn that the hooks skip some or all of their checks with it
  and install without the check. `install.sh` does not run without `python3`;
  `install.ps1` then warns that the hooks need it and checks with `python`
  3.10 or later if it finds one, or installs without the check. A link install
  (`--link`, `-Link`) is not runtime-checked, because it points at the
  checkout itself, and the runtime check runs code from the source checkout,
  as the validator already did: install only from a trusted checkout.
- `install.ps1` refuses a manifest with an empty key, or with keys that differ
  only in letter case, in any nested object (the file table included), which
  PowerShell's `ConvertFrom-Json` cannot read; `install.sh` checks those keys
  only at the top level and accepts it. `--verify` accepts such keys in a
  field it does not check, judges the keys of the file table as paths (an
  empty one is invalid) and refuses an object, whatever its keys, where it
  expects a string or a digest.
- `install.ps1` and `install_skill.py` cannot replace an installation that
  lies in a lower layer of a container's overlayfs, such as one the image came
  with, because that directory cannot be renamed. They end with an error and
  leave it unchanged; remove it first, or update it with `install.sh`. In
  1.12.1 `install.ps1` deleted the previous installation before copying, so it
  did replace one.
- The installers do not recognise three cases as part of the source checkout:
  a target below a mount of a directory inside it (`references/` mounted
  elsewhere); an old installation below which such a directory is mounted,
  where replacing the installation deletes the files of that directory; and a
  network share of the same Windows computer (`\\localhost\...`). On a file
  system that reports no inode numbers `install_skill.py` compares resolved
  paths only, so a mount of the checkout or another letter case is not
  recognised there.
- With Windows PowerShell 5.1, CI tests only that `install.ps1` refuses the
  source checkout and other Git checkouts and that it installs next to one;
  everything else is tested with PowerShell 7.

References:

- The real-ROS checks of the references (container builds, action and
  lifecycle scenarios, Zenoh router reachability, content filtering, Nav2 and
  TF gates, compiled examples) run only in the CI reference job. Gates that
  start nodes do not run on Rolling, and Nav2 gates do not run where Nav2 is
  not released. Some micro-ROS and sensor items have no real-ROS gate.
- The multi-robot Nav2 namespace pattern is checked against a model of the
  Nav2 launch files, not by launching two namespaced stacks, and the micro-ROS
  examples are checked with mock harnesses and host-side compiles, not on a
  microcontroller. The micro-ROS IMU example still uses the timer initializer
  that rclc marks deprecated from Jazzy on.
- The hardware-layer limiter, the watchdog and the action server's abort and
  cancel calls are software in the robot's own processes; they report results
  and do not replace drive limits, an e-stop or safe torque off. QoS deadline
  and liveliness events are an auxiliary signal only and are not delivered by
  rmw_zenoh. The action server's one-goal policy is one design choice.
- Content-filter support for Connext depends on the vendor build, and
  non-default Gazebo pairings depend on non-official binaries or source builds
  whose availability per platform has to be checked by the user.
- The bag regression example relies on fixed waits for discovery and for
  in-flight output; they are graces, not guarantees.

## 1.12.1 - 2026-12-19

Source bundle version 1.12.1. On the tree of the 1.12.0 field report, the
command-line check listed findings in `third_party` among the workspace's own,
sorted by severity and file. Review of the change found that the 40-finding
limit of the workspace report could leave out an error in external code for
the workspace's own warnings, that a package checked by itself was judged by
its package state, which is not recorded past 300 files or the time limit,
and that findings shown only to the user were not grouped. The hook-report
contract moves to 1.10.0 because each finding of the workspace report says
whether it is in external code; `workspace_checks.py` is 0.4.0. Not run for
this release: the Docker ROS jobs locally (CI runs them), the preregistered
model benchmark, and the hooks in a real client session.

- Findings in `third_party`, `vendor` and similar directories are listed
  after the workspace's own, errors first in each group, by
  `workspace_checks.py` and in the workspace hook's report. The text output of
  `workspace_checks.py` puts them, indented, under a line that says they are
  in external code, as the notice to the user already did; the notes about the
  check follow outside that group.
- Where a limit applies, what is kept and how it is shown are decided apart.
  The workspace report keeps errors before warnings wherever their code comes
  from, and of one severity the workspace's own before external code; what is
  kept is then listed as above. An error is no longer left out for a warning,
  so a failing `status` always comes with the error that fails it. The 1.12.0
  rule that external findings are left out first still holds among findings
  of one severity.
- The handover gives the findings that continue the turn errors first, the
  workspace's own before those in external code of the same severity. When
  every finding goes to the user instead (`ROS2_SKILL_WORKSPACE=advise`, no
  session id under which a record can be kept, or a record that cannot be
  stored), the same
  findings are chosen and shown with external code under its heading. Exit
  code, `status` and whether a finding continues the turn are unchanged.
- Each finding of the workspace report carries `external`; `--json` of
  `workspace_checks.py` carries it too. The adapter reads it, and falls back
  to the path for a report without it.
- The directory of the package a finding is in, and the Python package of its
  name in it, no longer make it external code: a package named `vendor` or
  `deps`, checked by itself or in a workspace, is the workspace's own. A
  `third_party` directory above or inside a package still counts.

## 1.12.0 - 2026-12-18

Source bundle version 1.12.0. A field report on 1.11.0 from a folder that
holds several git worktrees side by side, each a workspace with its own
`src/`, showed a Python file with a UTF-8 byte order mark reported as Python
that does not parse, a package name used once in each worktree reported as a
duplicate, vendored code reported like the workspace's own, and two notes that
did not say what was skipped or how to check the rest. The hook-report
contract moves to 1.9.0 because the workspace report adds fields;
`workspace_checks.py` is 0.3.0 (`notes`). Not run for this release: the Docker
ROS jobs locally (CI runs them), the preregistered model benchmark, and the
hooks in a real client session; the workspace hook and the adapter were run
end to end on a tree laid out like the one in the report.

Encodings (new `scripts/source_encoding.py`, standard library only):

- A Python file that starts with a UTF-8 byte order mark was named as Python
  that does not parse, its QoS endpoints were not read, and a `setup.py` with
  one lost its console scripts without a note. Python sources are now decoded
  as Python decodes them (byte order mark, PEP 263 coding line) by the
  workspace check, the QoS audit, the launch check of the workspace hook and
  the changed-file check; `package.xml`, YAML and the other text files are read
  as UTF-8 with a byte order mark allowed. The changed-file check also sees a
  ROS import on a first line that starts with a byte order mark.
- A coding line Python rejects (one that contradicts the byte order mark,
  names no codec, or names one that is not a text encoding such as `base64`)
  now stops only that file, with the reason in the `Skipped:` line; a
  `LookupError` from such a line could end the Stop hook's launch check and the
  launch validator. The changed-file check of a single file no longer stops on
  a file that is not valid UTF-8.
- A launch file with a NUL byte (on Python 3.10 and 3.11), or one nested too
  deeply for Python to parse, ended the workspace hook, the Stop hook and the
  launch validator; it is now a syntax error of that file. One that Python
  reads but that is nested too deeply for the launch check's walk is noted as
  not checked.

Several workspaces in one tree (`scripts/workspace_checks.py`,
`scripts/skill_workspace_hook.py`, `scripts/claude_hook.py`):

- A package belongs to the first directory, from the checked root down to it,
  that has a `src/` directory in it, or to the root when there is none on the
  way; a `src/` further down, such as an imported repository's, does not start
  another workspace. Package names, Python imports, interface definitions,
  endpoint names and QoS pairs (late joiners included) are compared within
  each workspace. A `Note:` line, shown once and not a partial result, names
  the workspaces when there is more than one.
- An install space in `AMENT_PREFIX_PATH` or `PYTHONPATH` that lies inside
  another workspace of the tree is not read for this one, and a package of
  another workspace is not looked up in an underlay; an underlay outside the
  tree serves every workspace.
- Two interface packages of one name in one workspace left the definition to
  whichever was found first; the field check is now not decided for them.
- A `colcon test` counted as testing every package of the selected name,
  wherever it was started. It now reaches a package only when started in a
  directory inside the checked root that holds it, with no other directory of
  that name under it (counting packages with more files than the limit) and no
  directory left out of the search there. Two different selections
  (`--packages-select a --packages-up-to b`), which colcon combines, and a
  selection option written shortened (`--base` for `--base-paths`) are not
  worked out. A `cd` inside parentheses ends at the closing one, and a
  directory change the hook cannot follow (`cd -`, `cd ~`, `popd`) leaves the
  directory of a later run unknown. When any of this is not known, the tests
  are still asked for.
  The `colcon test --packages-select` hint names the workspace to start in.
- Package paths with spaces and similar characters were dropped from the
  package state, so their tests were never asked for; they are kept now, and
  every command built from one quotes it. Commands name absolute paths when
  the checked root is not the directory the session works in.

External code and notes:

- Findings under `third_party`, `vendor` and similar directories are shown to
  the user after the workspace's own, under their own line. Whether one
  continues the turn is decided as before. When the report holds more than 40
  findings, those in external code are left out first, the note says how many,
  and `status` is decided on every finding, also those left out.
- The note on a package name used twice said that "checks that find a package
  or module by name were not decided"; it now says that the two copies are in
  one workspace, that colcon cannot build or test them together, that the
  imports and interface definitions that could come from any of the copies were not
  checked, and that the other checks ran.
- The note on a package with more than 300 files named the package only; it
  now names its directory, says that file discovery stopped at 300, and a
  `Note:` line gives the `workspace_checks.py --full` command for this
  workspace, with its exclusions, that checks without the package and file
  limits. With many exclusions the command is given without them and the
  note says how many to add.

Versions:

- The workspace report adds `root`, `workspaces`, `notes`, `not_searched`,
  and `workspace` and `same_name` in each package state; the contract version
  is 1.9.0 in the three hooks. `same_name` is `null` when the search stopped
  short or more than 20 other directories use the name.

## 1.11.0 - 2026-12-10

Source bundle version 1.11.0. A field report on 1.10.0 from a workspace that
kept hundreds of archived copies of its packages beside `src/` showed the
workspace check reporting nothing about the sources, flagging optional imports
as missing dependencies, and holding a session to findings it had not caused.
The search now follows colcon, findings are told apart by their place in the
workspace, and only what a session can be held to continues its turn. The
hook-report contract moves to 1.8.0 because the three reports add
`bundle_version` and the workspace report names files from the workspace root;
`workspace_checks.py` is 0.2.0 (`--exclude`, `--full`). Not run for this
release: the Docker ROS jobs locally (CI runs them), the preregistered model
benchmark, and the hooks in a real client session; the adapter was run end to
end as the client runs it.

What the workspace check searches (`scripts/workspace_checks.py`,
`scripts/skill_workspace_hook.py`):

- The search stopped at 200 packages in name order and did not read colcon's
  ignore markers, so a directory such as `artifacts/` that sorts before `src/`
  could fill the limit: the sources were never checked, and the report said
  only that the limit was reached. A directory with `COLCON_IGNORE`,
  `AMENT_IGNORE` or `CATKIN_IGNORE` is now skipped, at the top as well, and
  `src/` is searched first.
- When the package limit is reached, the packages found are checked first,
  their launch files validated and their fingerprints taken. Only the time
  left after all of that is spent counting, per top-level directory, the
  `package.xml` files the search did not reach; the note names them as files
  counted, not read, and says "at least" when the count was cut short. The
  search may use half of the 8-second budget, so on a slow disk the packages
  found are still checked.
- The limit of 300 files per package was checked when a directory was
  entered, so one directory with more files than the whole limit was read in
  full and the package was not marked as cut short. The limit now counts
  files: the 301st is not read, and the note says so.
- The time limit was checked between packages only. The listing of one
  package's directories, its files, the comparison of endpoint names across
  the workspace, the search for late joiners among QoS endpoints and the
  pairing within one crowded topic could each run past it, and past the 12
  seconds the adapter allows, so that nothing was recorded. The search now
  ends at its share of the time, even while one listing of a slow disk keeps
  it waiting; a package whose files were only partly listed is not checked
  (part of its files would hold it to files it has) and a `Skipped:` line
  names it; no file is parsed after the deadline; a package cut short inside
  is not counted as checked; the name comparison and the QoS comparison
  report nothing when cut short and say so; late joiners are looked up, not
  searched for.
- The report was written only when every step had ended, the count of what
  the package limit left out last of all, and that count looked at the time
  only after each directory it read. One read that a slow disk kept waiting
  past the adapter's 12 seconds cost the session the findings and the
  fingerprints of `src/` that were already made. The count now ends at the
  time limit with what it has counted ("at least"); and if any other step
  (the checks, launch validation, fingerprints) is still waiting 2 seconds
  after the limit, the report is written from what was finished, with a line
  that says where the run was stopped.
- The 512 KiB limit did not hold for every reader: the hook validated launch
  files of any size (a file of 12 MB passed the adapter's 12 seconds), and the
  QoS comparison read files up to 1 MiB, so a finding could come from a file
  the report named as not read. Both now skip such a file; only files a
  check reads are measured, so a large mesh or image leaves the result whole.
  A `package.xml` without a name is named as not read instead of dropped in
  silence.
- `ROS2_SKILL_WORKSPACE_EXCLUDE` lists directories, relative to the workspace
  and separated like `PATH`, that the hook does not search. Paths are matched
  whole, not by name or pattern. Markers and the variable narrow this check
  only: the check of the files a session changed is unchanged.
  `SKILL_WORKSPACE`, the earlier workaround, also narrows that check and
  turns off its ROS context filter, which the contract now says.
- A symbolic link to a directory inside the workspace is followed once, as
  colcon follows it, also inside a package (a linked `launch/` was not read,
  and its edits did not change the package's fingerprint); a link that leads
  outside the workspace is not followed. Inside a package, links are followed
  after the package's own directories, so a directory keeps its own path, and
  a link to the package, to a directory that holds it or to another package is
  not followed. Where `src` is a link, the directory it leads to is still
  searched first.
- The QoS comparison read the whole directory tree again, hidden and ignored
  directories included, and had no deadline, and the package fingerprints
  searched the tree a second time without one: together they could pass the
  12 seconds the adapter allows, and then nothing was recorded. Both now use
  the packages the search found, and the QoS deadline covers reading and
  pairing, within one topic as well: a topic with hundreds of publishers and
  subscriptions was paired in full past the deadline. A comparison cut short
  reports nothing and says so.
- Two packages of one name are both checked, and a note names their
  directories: colcon refuses such a workspace, and checks that find a package
  or module by name are not decided for it.
- A file that could not be read or parsed (larger than 512 KiB, unreadable,
  not UTF-8, Python, XML or YAML that does not parse) or a directory that
  could not be listed was dropped in silence; a note now names it, so what it
  declares is not taken as checked.
- By hand, `--exclude DIR` leaves a directory out and `--full` lifts the
  limits on packages and on files per package; the 512 KiB limit, markers and
  exclusions still apply. The text output lists every file not read
  (`[UNREAD]`) and every directory left out (`[NOT SEARCHED]`); `--json` adds
  `unread` and `not_searched`.
- The `dependencies` check left out every file of a workspace that sat under a
  directory named `test`; it now judges a path inside its package.

Optional imports (`dependencies`):

- An import inside `try` whose `except ImportError` gives a replacement, sets
  a flag or leaves the function or loop is optional, and `package.xml` cannot
  say "optional": it is no longer reported. An import under
  `if TYPE_CHECKING:` is not one at run time.
- Catching the error alone is not handling it. When the `except` only passes
  or logs, later code may still use the module, and the finding is `info`
  with its own wording: declare it, or give the branch a fallback.
- A broad `except`, a branch that raises something else or exits, an import
  in the handler, `else` or `finally`, and a `try` around a function, which
  does not guard what the function imports when it runs, leave the import
  required; a bare `raise` hands it to the `try` around.

What reaches the model at Stop (`scripts/claude_hook.py`):

- Findings named their file from the directory above the package, so a
  finding in an archived copy had the same key as the one in `src/`: once one
  was recorded, the other was hidden, the same line came twice, and tests were
  asked for by directory name across copies. Findings now name their file
  from the workspace root, a finding belongs to the package with the longest
  matching path, a finding at several lines of one file is one line, and a
  package whose name is not unique gets no `colcon test --packages-select`
  hint.
- A finding that was already there, in a package the session did not change
  or whose change cannot be told, no longer continues the turn: the user sees
  it once in `systemMessage`. If the session changes that package later, the
  finding goes to the model then. Findings in a package the session changed,
  and findings not reported at the start, continue the turn as before, and the
  changed-file check is combined as before.
- A start that stopped at a limit, ran out of time or could not read a file
  was recorded as if it were whole: every existing finding beyond what it
  listed was marked "not reported when this conversation started", and an
  empty package state asked for the tests of every package. Such a start now
  calls no finding new and no package made in the session. A package whose
  files were all listed at the start and at Stop still counts as changed when
  its fingerprint differs, so a session that edits its sources is held to
  them even when an archive makes the start partial. A package with more files
  than the limit has no fingerprint, and the fingerprints already taken are
  kept when the time runs out.
- A partial check with nothing to hand over, including one that ran out of
  time before it found a package, said nothing. Its `Skipped:` lines are now
  shown to the user, each once per session.
- What a limit of the handover (24 findings, 7000 characters) cut off was
  recorded as given and never came back. Only what was given is recorded now,
  and the rest comes at the next Stop. The same holds for `Skipped:` lines
  past the room of one message and for packages past the five whose tests are
  named in one handover (since 1.9.0 the rest were never named). A note too
  long for the room alone is shortened rather than held back with every note
  after it. When the record cannot be written, or the findings are only
  advised, the list and the notes are sized for the one user message they go
  to, with the line that says what was left out.
- In a workspace that is itself a package, a QoS finding named the publisher
  without the package directory that its own file carries.
- The record of a session that started on 1.10.0 or earlier is read once in
  the new form. Its keys do not say which copy a finding came from, so none is
  carried over: such a finding is shown to the user once more rather than
  hidden.

Versions:

- The three hook reports add `bundle_version`, the release of the installed
  copy that wrote them, read from `SKILL.md` without PyYAML (then
  `.claude-plugin/plugin.json`, else `null`). `version` stays the contract
  version, now 1.8.0, kept in the new `scripts/hook_contract.py`.
- `docs/RELEASING.md` named two of the three hooks that report the contract
  version.

## 1.10.0 - 2026-12-08

Source bundle version 1.10.0. The rosbag2 QoS checker counted a topic as
compatible when the metadata did not say what the publisher offered; it now
reports that case on its own. The debugging reference gains a procedure for a
viewer that shows nothing, the diagnostic review suite gains two cases for it,
and the distribution table records that Kilted has reached end of life. The
hook-report contract stays at 1.7.0; `rosbag2_qos_checker.py` is 0.2.0. Not run
for this release: the Docker ROS jobs locally (CI runs them), the preregistered
model benchmark, and any model run of the new review cases.

rosbag2 QoS checker (`scripts/rosbag2_qos_checker.py`):

- A recorded reliability of `unknown` or `system_default`, the numbers 0 and
  4, and a profile without the key were read as RELIABLE, and the same was
  done for durability, history and liveliness. Against a RELIABLE subscriber
  such a topic was reported compatible with exit status 0 and no warning. A
  topic with no recorded profile was counted compatible as well, and without
  `--sub` every topic was.
- Each policy of a recorded profile is now read on its own and nothing is
  filled in. A policy that is left out, spelled `unknown`, `system_default` or
  `best_available`, or damaged is not established, and the other policies of
  the profile are still read.
- A topic is `compatible` when every recorded profile is established to match
  the subscriber, `incompatible` when an established policy does not match,
  and `inconclusive` when no mismatch is established and a policy that decides
  the answer is not. An established mismatch stands when another policy of the
  profile, or another profile of the topic, is not established.
- A policy decides the answer only when the subscriber requests something of
  it. A BEST_EFFORT, VOLATILE subscriber without deadline or lease matches
  every publisher, so an unknown reliability does not make that topic
  inconclusive. A topic with no profile, and a profile that records none of
  the deciding policies, is inconclusive whatever the subscriber.
- Numbers are read per policy as rmw defines them: 3 is UNKNOWN for
  reliability, durability and history and MANUAL_BY_TOPIC for liveliness,
  whose UNKNOWN is 4 and BEST_AVAILABLE 5.
- Deadline and liveliness lease are compared in whole nanoseconds. A recorded
  deadline of 1.9 ms was cut to 1 ms and passed a subscriber that requests
  1 ms. An explicit unspecified or infinite duration is an answer and does not
  satisfy a subscriber that requests one; a missing or damaged duration, and
  the value rmw reserves for BEST_AVAILABLE, are not established.
- Without `--sub` the recorded profiles are listed, the result says
  `"compared": false`, and no topic is counted compatible.
- JSON output adds `compared`, `inconclusive_topics` and, per topic,
  `verdict`, `profiles` and `inconclusive` (profile, policy, recorded value,
  reason). `compatible_topics` now counts only topics established to match:
  a consumer that read it as "no problem found" should read
  `inconclusive_topics` too.
- `--strict` exits 1 when a topic is inconclusive. It requires `--sub`.
- Exit status 1 still means that the metadata was read and compared and a
  topic is incompatible. What is established changed, so the status of one
  bag can differ from 1.9.1 without `--strict`, in both directions:
  - 0 to 1: a recorded deadline or lease longer than the requested one below
    the millisecond (1.9 ms against 1 ms), which used to be cut; and an
    established mismatch in a profile that holds a damaged value elsewhere
    (`reliability: best_effort` with `depth: invalid`), which used to drop
    the whole profile. Metadata without a list of topics, an empty file
    among it, is 0 to 1 as well, with `--strict` or without: it used to read
    as a bag without topics.
  - 1 to 0: a recorded deadline or lease under a millisecond that satisfies
    the request (0.5 ms against 1 ms), which used to be cut to "none"; and a
    durability, liveliness, deadline or lease that is not established against
    a subscriber that requests it, which used to be read as VOLATILE,
    AUTOMATIC or "none" and is now inconclusive.
  A script that gates on the exit status should pass `--strict`.
- Metadata that cannot be read as a whole (a file that is absent or cannot be
  opened, YAML that does not load, a structure that is not rosbag2 metadata)
  is exit status 1 with the reason on stderr and nothing on stdout, with
  `--json` as well. A file that leaves `topics_with_message_count` out is
  such metadata, as rosbag2 reads the list without a default; only an
  explicit empty list is a bag without topics. A QoS string of one topic that
  cannot be read is reported in the result: that topic is inconclusive and
  the others keep their answer.
- A topic is said to have no recorded profile, and the player to use its
  default QoS, only when the recording is written as empty: an empty string,
  an empty list, or metadata older than version 4, which has no such entry.
  rosbag2 takes an empty string as an empty list at once and decodes every
  other string as a YAML sequence, so `'null'`, a blank string and a string
  that holds an empty string are not empty recordings. These, a null value
  and an entry that is left out are reported as a recording that could not be
  read, with the reason; the topic stays inconclusive.
- A recorded value is shown, never trusted. A date, bytes, a mapping where a
  duration belongs, an integer of thousands of digits, a lone surrogate in a
  policy value or a topic name, a value that contains itself, and a structure
  that YAML aliases repeat do not end the report: what is shown is cut while
  it is walked, and the mismatch established in the same profile is still
  reported, in JSON and in text. Text output is written on a stream that
  cannot encode a name.
- The comparison is of the recorded publishers, not of what `ros2 bag play`
  offers, and the output says so. Recorded profiles are compared with each
  other by the recorded policy value, as rosbag2 compares them: 1 and
  `reliable` are one value, AUTOMATIC and MANUAL_BY_NODE are two. A topic is
  said to hold different QoS only when two established values of one policy
  differ; a player that reads the recorded profiles then offers its default
  profile unless a QoS override is given. Where a profile leaves a policy out
  or does not establish it, the output says that it cannot be told whether
  the publishers agreed. The sentence that promised a late subscriber the
  last message of a TRANSIENT_LOCAL topic is replaced by one that says the
  publisher was recorded as TRANSIENT_LOCAL and where to look during playback.
- A warning is made only of what is established. Humble records history as
  unknown with depth 0, which used to be warned of as a KEEP_LAST publisher of
  depth 0.
- A recorded QoS string that is not valid YAML is kept apart from an empty
  one, and the reason is reported.

Debugging reference (`references/debugging.md`, routed from `SKILL.md`):

- New: "Blank display or empty replay". Six steps in order, each with the
  commands that answer it: what output was asked for, whether data flows,
  whether the display's subscription matches, whether a transform exists at
  the message's time, whether replay and viewer share a clock, and what the
  recording holds. It reads the graph or a file, sends no command to a robot
  and does not need the viewer.
- It keeps apart things that look alike: a process that exited and a frame
  that was drawn; a silent CLI subscriber and an absent publisher; the QoS
  recorded in a bag and the QoS the player offers; the latest transform and
  the transform at the message stamp. `tf2_echo -t` reads its value as a
  32-bit float, so the procedure hands the stamp to the buffer unchanged.
- The stamp lookup example leaves a message with stamp 0 out of its count,
  because tf2 answers time 0 with the latest transform, and reports it apart.
  Its sample period runs on a steady clock, so it goes on while ROS time
  stands still, and it reports a clock that did not change and a topic that
  was silent as two things.
- The display's status is not offered as evidence. With RViz on Kilted, a
  display that did not connect for QoS and a display whose messages had no
  transform at their stamp both showed `Status: Ok`; the evidence was in
  `ros2 topic info -v` and in the viewer's log.

Evaluation inputs:

- Two synthetic cases join the diagnostic review suite, which now has six: a
  replay that shows an empty screen, and a displayed zero that is an initial
  value or was read at the wrong grid cell. Each prompt holds a second
  situation that is a normal control. They are inputs for a paired run; no
  model was run on them.

Distribution status and sources:

- Kilted is end of life. The final sync was completed on November 30, 2026,
  and the notice followed on December 1. The distribution table, the note
  under it and `docs/ROS_CI.md` say so instead of naming a planned date.
- `docs/sources.json` registers the rosbag2, rmw, tf2, ros2cli and RViz
  sources the checker and the new procedure rely on.
- The source reviews that had come due were repeated. Eight pages still say
  what the documents take from them. The Cursor skills page has moved to
  `docs.grok.com`, where the product is called Grok Build:
  `docs/CLIENT_COMPATIBILITY.md` links the new address, says that the
  `.cursor/skills` paths are the ones given for the Agents Window, and says
  that personal skills reach cloud agents only through the skill sync, which
  covers `~/.cursor/skills`.

## 1.9.1 - 2026-11-24

Source bundle version 1.9.1. One message of the workspace check let a real
defect pass as a difference between releases; it was reproduced before it was
changed. No new capability. The hook-report contract stays at 1.7.0;
`workspace_checks.py` is 0.1.1. Not run for this release: the Docker ROS jobs
locally (CI runs them), the preregistered model benchmark, and the `ask`
confirmation prompt in a real client.

Workspace check (`scripts/workspace_checks.py`):

- `import-name` against an installed module said that either the name is wrong
  or the code is written for another release, and gave nothing to decide by.
  For `from launch_ros.substitutions import FileContent`, a class that
  `launch.substitutions` of the same installation defines, sessions with
  ROS 2 Kilted installed took the second reading, left the launch file as it
  was and told the user the code was right for a newer release.
- The finding now says where the name is defined when the module of the same
  path of another package in use defines it: here, that `launch.substitutions`
  of the installed launch defines `FileContent`, and to import it from there
  unless the code is written for a release of `launch_ros` that has the name.
  Packages in use are those the file imports and those `package.xml`
  declares. Only the module of the same path is read, so
  `from launch.actions import Node` is answered with `launch_ros.actions`; no
  module is searched for a similar name.
- A module is named only when it binds the name at its top level whichever
  branch runs. A name bound under `if TYPE_CHECKING:`, in a `try` or a loop,
  deleted again, or imported from the module that lacks it is not a place to
  import it from. When several modules define the name, all are named and none
  is chosen.
- The finding is still made once per package. Where the name is defined is
  taken from every file of the package that repeats the import, not only from
  the first.
- A name that no such module defines keeps the earlier text with both
  readings, and the severity does not change: a warning against an installed
  module, an error against a module of the workspace, where the sentence is
  added as well.

## 1.9.0 - 2026-11-23

Source bundle version 1.9.0. One new capability: the Claude Code plugin checks
the ROS 2 workspace as a whole and hands what it finds to the model when the
model is about to finish. The hook-report contract moves to 1.7.0 because a
third report is added and findings carry a `check` identifier; the two existing
reports keep their fields. `workspace_checks.py` is 0.1.0. Not run for this
release: the Docker ROS jobs locally (CI runs them), the preregistered model
benchmark, and the `ask` confirmation prompt in a real client. The trials
mentioned below were informal and are not a benchmark result.

Workspace check (`scripts/workspace_checks.py`, new):

- Reads the `ament_python` packages under a directory and compares
  declarations between files. Nothing is imported, built or run. The other
  validators read one file at a time; these defects sit between two files,
  build cleanly and fail at bring-up.
- Reported: a launch `Node` whose executable is not a console script of its
  package; a console script that points at a module or function the package
  does not contain; a `launch/`, `config/` or similar directory that a launch
  file needs and `setup.py` or `CMakeLists.txt` never installs, where a
  `data_files` list written out in `setup()` is read on its own and the word
  elsewhere in `setup.py` is not an entry; a parameter file with no section
  for the node it is given to, including sections under a namespace key and a
  file that is the default of the launch argument the node reads; a parameter
  that a section sets and the node does not declare;
  an imported ROS package missing from `package.xml`; `create_publisher` or
  `create_subscription` without the QoS argument; a keyword that
  `create_timer`, `create_publisher`, `create_subscription`, `create_service`,
  `create_client` or `declare_parameter` has in no supported distribution; a
  callback that rclpy cannot call in any supported distribution; a literal
  `create_timer` period that contradicts the rate in the comment on that call;
  a synchronous service call or `rclpy.spin*` inside a callback; a remapping of
  a name the node never creates; a topic, service or action used under a name
  one or two characters from the one that is offered with the same type; a
  field a callback reads or writes that its message or service does not have,
  when the definition file can be found; a lifecycle node that nothing in its
  launch file configures and activates; and, through `qos_audit.py`, a
  publisher and subscription that cannot connect or a VOLATILE subscription
  facing a TRANSIENT_LOCAL publisher.
- Four defects of plain Python that can be read off one function or one import
  and stop a node at run time: a method that uses `self` without taking it; a
  `while` that tests membership in a container the function created, where the
  body cannot change the answer; `int()` or `float()` of a `ROS_` or `RMW_`
  environment variable read with a default, which raises when the variable is
  set but empty; and `from module import name` where the module's source can
  be read and defines no such name, or where the package has no such
  submodule. These came from reverting real bug-fix commits of public ROS 2
  packages: of ten such defects the check reported none at first and reports
  three now. On a second set of seven, not used to write these rules, it
  reported none.
- A parameter file section is compared with the fully qualified name of the
  node, as a running node does it (measured on Kilted): `demo` applies to
  `/demo` only, `*` stands for one token and `**` for any number. Before, a
  section for `/robot2/demo` counted as one for `/robot1/demo`, and its
  parameters were compared with that node's declarations. A section that
  would apply only under a pushed namespace still counts as a section for the
  node, and its parameter names are left alone: it may be another robot's.
- With an installed distribution in the environment (`AMENT_PREFIX_PATH`,
  `PYTHONPATH`), run against ROS 2 Kilted and source of a newer release: a
  module the workspace provides is read from the workspace and not from the
  installed copy of the same name, since packages of an overlay override
  those of the underlay; before, the two copies left the import undecided. A
  workspace package whose Python is generated at build time, or kept under
  `python/` or `src/`, is no longer judged by an installed copy of another
  release, and its interface definitions are read from the workspace only. A
  name or submodule missing from an installed module is a warning that names
  the installed release and its prefix and says the code may be written for
  another release; it is made once per package with the number of further
  imports, where one missing module used to give a finding for every import
  line. The message says whether the import fails when the file is loaded or
  when the line runs. A subscription created with `raw` is no longer checked
  for message fields, because its callback receives bytes; a field finding
  from an installed definition names the file it was read from.
- QoS verdicts and DDS configuration examples were run against the
  middleware itself, on Jazzy (Fast DDS 2.14, CycloneDDS 0.10.5) and Kilted
  (Fast DDS 3.2, CycloneDDS 0.10.5, rmw_zenoh_cpp 0.6):
  - 339 publisher/subscription pairs of reliability, durability, deadline,
    liveliness and lease connected on Fast DDS and on CycloneDDS exactly
    where `qos_checker.py` says, each refusal with an incompatible-QoS event.
    The checker's verdicts did not change.
  - A BEST_EFFORT subscription that asks for TRANSIENT_LOCAL connects and
    never receives the sample published before it started, on both DDS
    middlewares. `qos_checker.py` now warns about it and the workspace check
    reports it as `qos-late-joiner`, as it does a VOLATILE subscription.
  - `rmw_zenoh_cpp` connected every pair, the incompatible ones included, and
    served the retained sample whatever the reliability. The verdict texts
    said "Connection will silently fail" without condition; they now name the
    DDS middlewares and say that `rmw_zenoh_cpp` matches the pair.
    `qos_checker.py --dds-vendor zenoh` (0.2.0) adds that DEADLINE and
    LIFESPAN are not implemented there and MANUAL_BY_TOPIC is not supported.
  - Of twelve configuration examples in the references, CycloneDDS rejected
    four on both releases, and with one rejected file no node of the process
    starts: `<LogLevel>warning` (the value is `warn`),
    `MinimumSocketReceiveBufferSize` with `64KB` (now
    `SocketReceiveBufferSize min="64kB"`), `LeaseDuration` under `Internal`
    and a `Scheduling` element under `Domain` (now `Discovery/LeaseDuration`
    and `Threads/Thread/Scheduling`), and a tracing category `security` that
    does not exist. A fifth, `SocketReceiveBufferSize min="10MB"`, is valid
    and stops every node where `net.core.rmem_max` is smaller, which the text
    now says. The Fast DDS example for per-topic QoS was rejected on both
    releases and described a mechanism `rmw_fastrtps` does not have; the
    section is rewritten from its README and from a measurement. The
    discovery-server profile was right for Fast DDS 2.x and is rejected by
    3.x: both forms are given with the releases they belong to, after
    `ROS_DISCOVERY_SERVER`, which works on both. The profile variable is
    `FASTRTPS_DEFAULT_PROFILES_FILE` up to Jazzy and
    `FASTDDS_DEFAULT_PROFILES_FILE` from Kilted.
  - The corrected `Threads/Thread/Scheduling` example sets a real-time
    class. Without `CAP_SYS_NICE` or an `rtprio` limit the thread cannot be
    created and the process aborts at start-up, which the text now says.
  - `tests/check_dds_examples.py` reads these examples from the references
    and loads each with the installed middleware. The ROS container job runs
    it on Humble, Jazzy, Kilted and Lyrical (Fast DDS 2.x and 3.x, CycloneDDS
    0.10 and 11.0), where every example loads or names the kernel limit or
    privilege it needs; Rolling is left out with the other gates that create
    a node.
- Three more of the same kind, written from that second set and kept only
  where they hold in general: `__str__` or `__repr__` with a path that returns
  `None`; a function that waits for one client and sends its only request
  through another; and an attribute assigned on an imported class in a
  function that has just made an instance of it. They report three of those
  seven.
- On a third set of eight real bug fixes, taken from repositories not used
  before, the check as it then stood reported none. One of the eight has a
  form that can be decided in general and is now reported: a function defined
  in the same module and called with a keyword it has no parameter for. Most
  logic defects are not decidable without running the code, and the check
  leaves them alone; the handover names the package's tests for that reason.
- `LaserScan.ranges` read as distances (indexed, iterated, passed to `min`
  and the like) in a file that never reads `range_min` or `range_max`
  (REP 117); the message says whether `inf` and `NaN` are excluded at all or
  only the range limits are left out. The same convention
  shown as a note while the code was written was read and changed nothing;
  as a finding with a file and a line it can be acted on.
- A third-party module imported unconditionally at module level by an
  `ament_python` package whose `package.xml` declares nothing that provides
  it, for a fixed list of modules with a rosdep key (`serial`, `cv2`, `scipy`,
  `requests` and others). `yaml` and `numpy` are left alone when the package
  declares `rclpy`, which brings both.
- Input the check cannot decide is left alone, never guessed: a computed name
  or namespace, `*args` or `**kwargs`, a node class with a base other than
  `Node` or `LifecycleNode`, a callback group or `MultiThreadedExecutor` in the
  module, `entry_points` that is not a literal, a parameter file name that
  matches more than one file, a node that also receives inline parameters, and
  a near-miss name that is written in any other file of the workspace.
- Where distributions differ, only what fails in all of them is reported. A
  subscription callback with two parameters works from Jazzy on and a timer
  callback with a parameter annotated `TimerInfo` works from Kilted on, so
  neither is a finding. rclpy's experimental `AsyncNode` has methods of the
  same names with other parameters, so only classes that derive from `Node` or
  `LifecycleNode` are judged.
- Rules added after running it on public repositories, each pinned by a test:
  the `tf2_ros` module is provided by `tf2_ros_py`; the interface packages
  that come with `rclpy` are not separate dependencies; `test_depend` is a
  declaration; a module the package ships itself is not a dependency; test
  code is not read for dependencies or QoS pairs.
- Run on eleven public ROS 2 repositories (174 packages): eight findings, each
  read against the source: six endpoint calls without a QoS argument in one
  test package and an undeclared interface dependency in two packages. None
  of the Python checks above reports anything there. The whole set as one
  workspace takes about four seconds. Ten package variants
  from `create_package.py` produce no finding, and a test keeps it so.
- `python3 scripts/workspace_checks.py <path> [--json]` runs it by hand in any
  client. Exit status 1 for a finding of severity `error`, 2 when the path is
  not a directory.

Hooks (`scripts/claude_hook.py`, `scripts/skill_workspace_hook.py`,
`hooks/hooks.json`):

- `hooks/hooks.json` registers SessionStart. For a new conversation the
  adapter records what the workspace check reports and says nothing. A
  resumed, compacted or forked session keeps the record it has.
- At Stop the adapter runs the check again and hands over what is still
  reported and has not been shown in this session, with `decision: "block"`:
  the model continues the turn once. A request to fix or debug the code that
  names no file covers every finding it verifies; a request for one specific
  change leaves the other files alone and lists the findings in the reply. A
  finding that was not there when the conversation
  started is marked, so a package the session has just made is checked like
  any other. A repeated Stop never continues the turn, and the same finding is
  not handed over twice in a session. This changes an earlier rule of this
  adapter, which never continued a turn. The changed-file check runs at the
  same Stop and stays advisory to the user; when the turn continues, its
  findings are added to what the model is handed, so a workspace finding does
  not hide a broken `package.xml`.
- The handover also names the tests of packages the session changed and did
  not test: `cd <package> && python3 -m pytest test -q`, pytest started in
  the package directory as colcon starts it. Run from the workspace root with
  `-o pythonpath=<package>`, pytest 7.4 (Ubuntu 24.04, ROS 2 Jazzy and Kilted)
  stops before any test when the workspace has no configuration file, and the
  ament lint tests check the whole workspace instead of the package;
  with the instruction not to run tests that move connected hardware. The hook runs
  nothing itself. A package counts as changed when the fingerprint of its
  files differs from the one recorded at SessionStart, or when a finding
  handed over now lies in it. A package is not asked for when a test command
  of the session reached it: `pytest`, `python -m pytest`, `python -m
  unittest`, `launch_test` or `colcon test` in command position, started in
  the package, given a path in or above it, or selecting it by name. `echo
  pytest` and `pytest --collect-only` are not test runs, tests of one package
  do not answer for another, and neither does a command that skips or
  ignores the package. The record is made when the command is issued, not
  from its result. The static check does not see most logic defects; a package's own
  tests are where they show.
- Why at the end. Given the findings when the conversation starts, a model
  fixes what is listed and stops reading the rest of the workspace. In
  informal trials with a small model at low effort this held for every wording
  tried, including text that said what the check cannot see and asked for the
  code to be read first: defects outside the list were found far less often
  than with no check at all. Handed over at the end, the findings follow the
  model's own work instead of replacing it.
- The check reads the directory the conversation started in, not the one a
  `cd` has left the shell in. The client reports the shell's directory as the
  working directory, and a check of one package would otherwise be handed over
  as if it were the workspace.
- `ROS2_SKILL_WORKSPACE=advise` shows the findings to the user and never
  continues a turn; `off` does not run the check.
  `ROS2_SKILL_DISABLE_HOOKS=Stop` turns off this and the changed-file check.
  Without a usable session id or a writable cache the turn is never continued.
- Bounded: 200 packages, 300 files per package, 512 KiB per file, 8 seconds;
  40 findings in the report, of which 24 and 7000 characters reach the model. A
  run that stops at a limit says so in `checks_skipped`. A check that cannot
  run is reported as skipped, never as a clean workspace.
- Silent where it has nothing to say: a directory with no `package.xml` is
  left alone, a home directory and the filesystem root are not searched, and a
  knowledge-only installation never runs it.
- Only errors from the launch validator are included. A Python file in a
  `launch/` directory that is not named `*.launch.py` and does not mention
  `generate_launch_description` is not validated as a launch file.
- Message conventions. When code is written that imports `LaserScan`, `Imu`,
  `Image`, `JointState`, `PointCloud2`, `Odometry`, `OccupancyGrid` or
  `Quaternion`, the PreToolUse context carries one line from
  `references/message-types.md` on what the type means beyond its fields, once
  per session. It is information and nothing is checked against it.
- What the trials showed about hooks at low effort: a finding that names a
  file, a line and what disagrees is acted on almost every time; advice and a
  list of files the session had not opened were read and changed nothing. The
  list of unopened files was tried and is not part of this release.

Launch validator (`scripts/launch_validator.py`):

- `IfCondition('use_rviz')` and `UnlessCondition('use_rviz')` are errors. The
  text is evaluated as it stands, it is not the value of the launch argument
  with that name, and launch accepts only `true`, `false`, `1` and `0`. A
  literal `'true'` or `'false'` stays a warning.

Validation and CI:

- `tests/test_workspace_checks.py` exercises every check three ways: the
  defect is reported, the corrected input is silent, and input that cannot be
  decided is silent. `tests/test_workspace_hook.py`,
  `tests/test_hook_protocol.py` and `tests/test_message_conventions.py` cover
  the report, the limits, the transport, the per-session record and the
  handover.
- `scripts/validate_skill.py` and both installers know the three hook events,
  and a test runs the validator on this checkout, which the synthetic bundle
  of the other tests could not notice drifting.
- `skill_workspace_hook` and `workspace_checks` join the per-module 90%
  coverage gate in `.github/workflows/test.yml`.

References and sources:

- `docs/SKILL_CONTRACT.md` describes what is compared, what cannot be seen,
  why the findings come at the end, the modes and the limits.
  `docs/CLIENT_COMPATIBILITY.md` and `README.md` list three hooks and the
  manual command for other clients.
- Fourteen entries in `docs/sources.json`, each read on 2026-11-20: the rclpy
  endpoint, timer and parameter signatures on five distributions, how
  subscription and timer callbacks are called, launch condition evaluation,
  the deadlock of a synchronous service call in a callback, launch file
  installation, parameter file sections, wildcards and the namespace form, the
  unconfigured state of a managed node, `package.xml` as the source of rosdep's
  dependencies, the slots of generated message classes, and the SessionStart
  and Stop hook contracts. Seven more were read on 2026-11-23: that packages
  of an overlay override those of the underlay, the `raw` parameter of
  `create_subscription`, the CycloneDDS 0.10 configuration reference, the
  Fast DDS rule for past samples, the QoS design of `rmw_zenoh_cpp`, the XML
  profile rules of `rmw_fastrtps`, and the wildcards of parameter files.

## 1.8.1 - 2026-11-12

Source bundle version 1.8.1. Three checks gave a wrong answer on inputs the test
suite did not contain; each was reproduced before it was changed. No new
capability. The hook-report contract stays at 1.5.0; `qos_audit.py` is 0.1.1.
Not run for this release: the Docker ROS jobs locally (CI runs them), any model
benchmark, and the `ask` confirmation prompt in a real client.

QoS audit (`scripts/qos_audit.py`):

- A Python profile modified after construction was judged from its constructor.
  `q = QoSProfile(reliability=RELIABLE)` followed by
  `q.reliability = BEST_EFFORT` was reported as `confirmed_compatible` with a
  RELIABLE subscription, and `--strict` exited 0. The same held when the object
  was changed through an alias, by a function it was passed to, by `setattr`,
  inside a branch, or as a module object changed by another function.
- A profile reached through a variable is now trusted only while the object
  cannot have changed. An attribute assignment, augmented assignment or
  deletion, an alias, a call it is passed to, a method call, or storing it makes
  the endpoint unresolved, with the reason stated. A module-level profile is
  checked across the whole module.
- A shared profile such as `qos_profile_sensor_data` is held to the same rule,
  under every name the module has for it: an import alias, `rclpy.qos.<name>`,
  a module alias, and `QoSPresetProfiles.<NAME>.value`, which is the same
  object. Reading an attribute and passing it as the QoS of `create_publisher`
  or `create_subscription` keep it trusted; `setattr`, a helper function, a
  method call, storing it, and handing it to `create_client`,
  `create_service` or a message filter make every endpoint of that module that
  uses it unresolved.
- rclpy publishers, subscriptions, clients and services keep the profile object
  they are given, and `qos_overriding_options` writes to it. An endpoint call
  with that option, or with `*args`/`**kwargs`, therefore counts as a change
  for every other user of the same profile, while that endpoint keeps its
  declared baseline. A module that assigns through, aliases or passes on some
  `.qos_profile` (`pub.qos_profile.reliability = ...`) leaves every profile
  reached through a name unresolved; a profile written in the call itself is
  not affected, and neither is reading `pub.qos_profile.depth`.
- Plain `name.reliability|durability|liveliness|depth = <literal>` statements of
  the same function body are applied when they certainly ran before the use.
  Order is the order of statements, not of line numbers, so
  `q.reliability = X; node.create_publisher(..., q)` on one line is read
  correctly, and a later statement does not reach back to an endpoint already
  created. A use inside a generator expression runs when the generator is
  consumed and is unresolved. The reported example is now
  `confirmed_incompatible`.
- A name imported more than once, such as the same alias for
  `qos_profile_services_default` in one function and `qos_profile_sensor_data`
  in another, stands for every profile it is bound to: a change made through it
  is recorded for each of them. Which import is in force at a given line is not
  worked out, so a module that reuses an alias this way may leave both profiles
  unresolved.
- Only the module being read is inspected: a change made in another module, or
  through `getattr`, `globals()` or a decorator, is not seen.

Generated packages (`scripts/create_package.py`):

- The Python node carried the comment
  `event_callbacks=QoSEventHandler(incompatible_qos_callback=...)`, which no
  rclpy release accepts. It is replaced by a marked example using
  `SubscriptionEventCallbacks(incompatible_qos=...)` and
  `PublisherEventCallbacks(incompatible_qos=...)`, imported from
  `rclpy.event_handler` with `rclpy.qos_event` as the Humble fallback. Checked
  against the rclpy sources: the classes live in `rclpy.qos_event` on Humble and
  in `rclpy.event_handler` from Jazzy on; `rclpy.qos_event` is a deprecated
  re-export on Jazzy and Kilted and is absent on Lyrical and Rolling.
- `tests/check_qos_event_callbacks.py` reads that example out of a generated
  package, removes the comment markers and executes it, so the check follows the
  generator instead of a copy. In the ROS containers it verifies the imports,
  the callback containers and the `event_callbacks` parameter on all five
  distributions without calling `rclpy.init()`, and creates a real subscription
  and publisher on Humble, Jazzy, Kilted and Lyrical. Rolling keeps its existing
  exclusion for node creation. A test that asserted the old class name now
  asserts the corrected example.

Hooks (`scripts/skill_validate_hook.py`):

- The destructive-command check refused text that was only data:
  `grep 'rm -rf / --no-preserve-root' README.md`,
  `printf "%s\n" "rm -rf / is dangerous"`, `echo 'mkfs.ext4 /dev/sda1'`. For a
  POSIX shell command, the literal arguments of `grep`/`egrep`/`fgrep`, `rg`,
  `echo` and `printf` are now treated as data when the command stands at the top
  level with nothing in front of it, writes to no file, and is followed in its
  pipeline only by plain filters. An argument containing a substitution or a
  variable is never data, because that part runs first; `printf -v`, `rg --pre`,
  and a path such as `./grep` do not qualify; and if the command contains a
  group, an `eval`, or anything the scanner cannot read, the pattern verdict
  stands.
- The same check let commands that would run pass: `bash -c 'rm -rf /'`,
  `sh -c "rm -rf /"`, `ssh host 'rm -rf /'`, `(rm -rf /)`, `x=$(rm -rf /)`,
  `rm -rf --no-preserve-root /`, `rm -rf -- /`, and `rm -rf /tmp/x /`. The
  pattern expected a separator, not a closing quote or parenthesis, after the
  path, and only short options before it. Each program the scanner finds would
  run is now checked as program plus arguments, wherever it sits.
- The output a literal `echo` or `printf` pipes into a shell, saves with `tee`,
  or redirects to a file is rendered and checked as a complete script, so
  `echo 'rm -rf /' | bash`, `echo 'rm -rf /' > wipe.sh` and
  `printf '%s' 'rm ' '-rf /' | sh` are refused, and
  `printf '%s' 'never run ' 'rm -rf /' >> NOTES.md` passes like
  `printf '%s\n' 'never run rm -rf / on the robot' >> NOTES.md`, by the same
  line-start rule as a here-document. Rendering covers literal text, `%%`,
  `%s` with `-`, width and precision, `%b`, format reuse, and the options of
  `echo`.
- bash, dash and zsh read the same `echo` or `printf` differently, and the hook
  does not know which of them runs the command. Each is rendered on its own,
  from rules measured with bash 5.2, dash 0.5.12 and zsh 5.9, and one
  destructive result is enough to refuse. `echo '\0162m -rf /' | sh` is `rm`
  in dash and zsh, `echo '\x72m -rf /' | sh` in zsh, and
  `echo 'echo \x22; \162m -rf "/"; \x22' | sh` only in dash, where `\x22`
  stays as it is and `\162` becomes `r`. The readings are not merged: resolving
  every escape turns `\x22` into a quote that hides that `rm`. Options differ
  as well (`-e` is text in dash, a lone `-` ends the options in zsh), and so do
  places: a zsh format string reads `\102`, a zsh `%b` argument does not.
  Where one shell's output cannot be rendered (`\u`, a NUL, a byte above
  0x7f), the pattern verdict of those arguments is kept.
- Rendered output is limited to 64 KiB, counted over every piece before it is
  built: literal text, `%%`, values, padding, and each pass of a reused format.
  A width or precision of more than five digits is not converted to a number.
  `printf '%99999999999999999999s' x > notes.txt; rm -rf /` raised an error
  inside the check, which the adapter reported as skipped, so the `rm` was let
  through; a width of two thousand million did not return within three
  minutes. Beyond the limit only the rendering is given up.
- If the structural analysis fails for any reason, the unrefined pattern
  verdict, the programs found to run, and the findings from output rendered up
  to that point are returned. A failure can no longer turn a refusal into a
  pass.
- The structural check now runs on every POSIX command instead of only those
  whose raw text names a destructive program, so `r''m -rf /`,
  `printf '%s%s' 'r' 'm -rf /' | sh` and `echo -e '\x72m -rf /' | sh` are
  refused. `$'...'` words are decoded, or treated as unknown when they contain
  an escape that is not modelled.
- Not interpreted, and recorded as such: `git -c alias.x='!...'` shell aliases,
  whatever a variable expands to, `printf` conversions other than `%s` and
  `%b`, output joined from several commands, shells other than bash, dash and
  zsh, and a script written now and run later. This is still a guard against
  obvious accidents, not a security boundary. PowerShell and `cmd` keep the
  pattern verdict unchanged.

Documentation:

- `docs/BENCHMARK_RUNBOOK.md` adds the steps that precede the paired experiment:
  a pilot pair with a prompt outside the suite, excluded from the results, and a
  record format for observing the `ask` prompt in a client. No session was run;
  the client-compatibility table is unchanged.
- Nine rclpy sources are registered: three for the generated example and six
  for what rclpy does with a profile object it is given. Two sections of the
  zsh manual are registered for its `echo` and `printf`; where zsh 5.9 differs
  from the manual, the measured behavior is used and the difference is stated.

Tests: 2,620 Python tests pass locally on Python 3.13 (2,185 in 1.8.0, all
retained). One existing assertion changed: the generated node must no longer
contain `QoSEventHandler`. Over a grid of 17,920 command shapes compared with
1.8.0, the 450 that changed from refused to allowed are all a bare
`grep`/`rg`/`echo`/`printf` with a literal argument and no shell, file, or
substitution after it; 384 changed from allowed to refused. The `printf` and
`echo` renderers are compared with the shells themselves on harmless inputs —
837 with bash, 819 with dash, 775 with zsh — and whatever a renderer returns
must equal what that shell writes; the comparison is skipped for a shell that
is not installed. For 15,961 `printf`/`echo` commands built from split,
hex-escaped, octal-escaped and quote-wrapped destructive text, the output part
alone was run in all three shells: no command whose real output is destructive
in any of them was allowed, and the 12 refused although their output is
harmless everywhere are `%b` arguments after `\c` piped into a shell, where the
pattern verdict is kept. For the QoS audit, every combination of five spellings
of a shared profile with ten ways to change it or pass it on is unresolved, and
so are six modules that import one alias for several profiles.

## 1.8.0 - 2026-11-10

Source bundle version 1.8.0. Two hook defects found by running the hooks on real
inputs, one new advisory check, and a source-review gate that no longer fails
unrelated pull requests. The hook-report contract moves to 1.5.0 because the
PreToolUse report gains fields. Not run for this release: the Docker ROS jobs
locally (CI runs them), any model benchmark, and the `ask` confirmation prompt
in a real client — its output is covered by adapter tests only.

Hooks:

- PreToolUse source advice now requires confirmed ROS context for the file being
  written: an unambiguous ROS import or include in the new text, a valid ROS
  package manifest (`<package>` declaring an `ament_*` build) in the file's
  directory or above it, or such an import in the first 64 KiB of the existing
  file. Before, every `.py`/`.cpp` write in any project was checked, so a web
  application's retry loop was told to use ROS timers. `from launch import ...`
  and names starting with `ament_` are not evidence, and a payload without a
  path needs the import in its text. The manual `--file` check is unchanged.
- Stop validates a launch-named file only where ROS context is confirmed for
  that file: a valid ROS package above it (read from disk, so a manifest
  committed earlier still counts), or a launch import or
  `generate_launch_description` in its text. A ROS package elsewhere in the
  repository does not put an unrelated `deploy.launch.py` in scope. This narrows
  the 1.7.1 statement that a `.launch.py` file "stays strict": it does inside a
  ROS package, with launch code in the file, and whenever the workspace is named
  with `SKILL_WORKSPACE`. `validate_launch_file_syntax()` itself is unchanged.
- Advice wording no longer overstates the defect.
  `spin_until_future_complete()` in a callback "can deadlock depending on
  executor and callback-group configuration"; a call from `main()` is not
  flagged as inherently wrong. `time.sleep()` is described as blocking the
  executor thread inside a callback. With `ROS_DISTRO` unset, the
  `ROS_LOCALHOST_ONLY` advice says the variable is the only option on Humble and
  earlier and asks to confirm the distribution instead of prescribing
  `ROS_AUTOMATIC_DISCOVERY_RANGE`.
- New: the PreToolUse validator reports `ros2` commands that can move hardware
  or change a motion gate — `ros2 topic pub` to velocity, trajectory, and
  controller command topics, navigation and manipulation goals, `ros2 control`
  state changes, stop-path and drive-enable services, limit and timeout
  parameters, teleoperation nodes. Findings are warnings with
  `category: actuation` and `confidence: high|low`; they never block. The same
  analysis runs for the hook and for manual `--command`.
- The analysis reads commands with a quote-aware scanner instead of the regex
  prefix used for destructive commands, so `grep "ros2 topic pub /cmd_vel"`, a
  commit message, and a single-quoted `$(...)` are data, while `"$(...)"`,
  `bash -lc '...'`, `ssh host '...'`, a here-document fed to a shell, and
  `$(...)` inside an unquoted here-document are commands. Syntax it does not
  interpret is listed in `checks_skipped` as `actuation: <reason>` rather than
  treated as clean. It is name-based, POSIX-shell only, ignores any command
  without the literal text `ros2`, and is not a safety function.
- For `docker`/`podman` `exec` and `run` (and compose), `kubectl exec ... --`,
  `xargs`, and `find -exec`, the executed program is located from the tool's own
  option table: `docker exec nav echo ros2 ...` is data,
  `docker run --read-only img ros2 topic pub ...` is a command, and an option
  outside the table is reported as unread instead of guessed at.
- A leading assignment with a dynamic value (`ROS_DOMAIN_ID=$ID ros2 ...`) does
  not hide the program. A command name that is itself a variable or
  substitution is unread, which covers `bash -c "$CMD"`, `ssh host "$CMD"`, and
  `tmux send-keys "$CMD"`. An `eval` with a dynamic part reports the finding
  from its literal text and is marked unread as well. The literal part of a
  `ros2` target is classified first; a target that is not literal and matches
  no pattern is unread.
- `ROS2_SKILL_ACTUATION` selects the delivery: `advise` (default) adds context
  for the model; `ask` makes the Claude adapter return
  `permissionDecision: "ask"` for high-confidence findings and whenever part of
  the command could not be read, also beside a low-confidence finding; `off`
  disables the analysis. The adapter decides from
  the report's structured `actuation` field and never returns `allow`. A
  destructive-command block still takes precedence. `ask` is experimental: see
  the table in `docs/CLIENT_COMPATIBILITY.md` for what the hooks reference
  documents and what has not yet been observed.
- Hook-report contract 1.5.0: PreToolUse reports add `actuation`
  (`status`, `confidence`, `reasons`); actuation issues add `category` and
  `confidence`. Existing fields are unchanged.

Validation and CI:

- `validate_skill.py --check-sources` reports every overdue source review, not
  only the first, and adds `sources_overdue` and `sources_due_soon` to its
  metrics. `--overdue warn` reports overdue reviews without failing; structural
  defects (a malformed or future review date, a window ending before it starts,
  a missing covered file, a non-HTTPS URL, a duplicate id) fail in both modes.
- The pull-request job uses `--overdue warn`, because a contributor cannot clear
  a review date. The weekly Source review stays strict, and a new `Release gate`
  workflow runs the strict check and the version-consistency tests on every push
  to `main`, on `v*` tags, and on demand, and keeps its result as an artifact. It
  publishes nothing. `docs/RELEASING.md` now requires that gate on the commit to
  be tagged. Without this, 26 reviews due on 2026-12-06 and 2026-12-09 would
  have failed every pull request from those dates on.
- Plugin validation in CI uses Claude Code 2.1.322 (was 2.1.241).

References and sources:

- `references/engineering-principles.md` records that the published Kilted
  end-of-life dates disagree — December 2026 in the ROS 2 release list, November
  2026 in REP 2000 — instead of stating one month. The table's review is brought
  forward to 2026-11-20 and both sources are registered with that date, so the
  Source review and the Release gate fail if it is missed. Only the EOL row was
  re-checked (2026-11-10); the rest of the table keeps its 2026-07-15 date.
  `docs/ROS_CI.md` distinguishes supported distributions from legacy regression
  targets past end of life.
- Source registry: 17 entries were reread against their sources on 2026-11-10
  and given new review dates — the fifteen message, REP, SROS2, rcl, and
  domain-ID entries with stated claims, the Gemini CLI listing source, and the
  Claude hooks reference, which now lists the specific claims this repository
  relies on. Nine documentation-wide entries (Agent Skills, Claude skills, Codex,
  Cursor, and Gemini skill pages, the Humble QoS page) were not reread and remain
  due on 2026-12-06.

Tests: 2,185 Python tests pass locally on Python 3.13 (1,833 before), with
`skill_validate_hook.py` at 97%, `skill_stop_hook.py` at 93%, `claude_hook.py`
at 98%, and `validate_skill.py` at 96% line coverage. Existing event-mode tests
that expected advice for a file without ROS context now supply that context and
keep their assertions; each has a twin asserting silence without it.

## 1.7.2 - 2026-10-19

Source bundle version 1.7.2. Documentation corrections for Isaac ROS 5.0
(2026-09-21), which moved to ROS 2 Lyrical and replaced NITROS with
`rosidl::Buffer`. No new tools; the hook-report contract stays at version 1.4.0.
Checked against the Isaac ROS 5.0 release notes and concept pages, the Lyrical
buffer-backend documentation, and the Lyrical rclcpp, rosidl, and CUDA backend
sources. No GPU runtime test was performed: CUDA IPC zero-copy, CPU fallback at
runtime, and performance remain unverified, and a runnable procedure based on the
upstream CUDA backend tests is recorded in the release pull request. Client
activation was measured in one client only (see the activation case below);
Codex, Cursor, and Gemini were not measured.

- NITROS guidance: `references/perception.md` and `references/simulation.md` no
  longer present NITROS as the current GPU path. They state that Isaac ROS 4.x and
  earlier use NITROS, that 5.0 removed the NITROS packages and keeps only
  `isaac_ros_nitros_bridge_ros2` as deprecated, and they replace "drop-in
  replacements" with the split between unchanged node interfaces and a
  source-level migration for code that calls NITROS APIs or types.
- `references/communication.md` §6 adds a `rosidl::Buffer` subsection: subscriber
  opt-in through `acceptable_buffer_backends`, CPU fallback (and which faults are
  not fallback), CUDA backend scope and volatile-only zero-copy, conversion
  package before direct CUDA backend use, the `"any"` value and CPU always being
  acceptable, the CUDA backend signatures and handle contract (the `cudaStream_t`
  argument, `get_ptr()`, events recorded when a handle is destroyed, promoted
  buffers) and which calls copy, a CPU fallback policy by case (a consumer that
  supports fallback processes CPU-backed frames, on the CPU or through a
  `from_input_buffer` host-to-device promotion counted as fallback; an explicitly
  GPU-only consumer may reject them but documents that limit), CPU-only transport
  choices, and a verification procedure that does not infer the transfer path from
  CUDA availability, `.cuda()`, or cross-process pointer values, uses Nsight
  Systems CUDA tracing for CUDA memory transfers and CPU-side profiling or
  explicit instrumentation for CPU-to-CPU copies, and reports content-check copies
  separately from the transport segment.
- `references/engineering-principles.md` Kilted → Lyrical note adds the
  `uint8[]` → `rosidl::Buffer<uint8_t>` change and Isaac ROS 5.0's Lyrical
  packages for Ubuntu 24.04 on Jetson. The `SKILL.md` router's communication row
  names GPU buffers.
- Isaac ROS package list: `references/perception.md` follows the 5.0 package
  list — `isaac_ros_cuvslam` for visual SLAM, `isaac_ros_rtdetr`,
  `isaac_ros_yolov8`, and `isaac_ros_detectnet` from the object detection
  repository. `isaac_ros_depth_segmentation` was removed from the list because
  the 5.0 package list does not include it.
- Add the `gpu-buffer-shorthand` activation case. The `SKILL.md` description is
  intentionally unchanged: the case measures whether vocabulary absent from the
  description still activates the skill, and the description is revised in a
  later release only if a real client run fails. In seven fresh Claude Code CLI
  2.1.302 sessions (`claude-sonnet-5-5`, project-scope install of source commit
  `bae6698`, other installed skills exposed, write tools and MCP disabled) the
  skill was selected in 3/3 `gpu-buffer-shorthand` runs, 0/3 `ros-mentioned-css`
  runs, and 1/1 explicit invocation, and each positive run then read
  `communication.md`. This is routing evidence for one client and one model, not
  a quality claim. A second probe (Claude Code CLI 2.1.303, same model,
  `--max-turns 30`, same tool restrictions) was run on three successive revisions
  of the reference content, the last identical to this release; each repeated 3/3,
  0/3, and 1/1 and produced a final text response in 7/7 runs. The three GPU
  answers per revision were graded against eight preregistered static-accuracy
  criteria, six of them critical. Before the CUDA backend signatures were added to
  §6, no answer passed every critical criterion: all three failed API correctness
  (missing `cudaStream_t` argument, handle accessors that do not exist) and all
  three dropped CPU-backed frames instead of handling the fallback. With the
  signatures, API correctness passed 3/3, but two answers still dropped CPU-backed
  frames, so 1/3 passed every critical criterion. With the CPU fallback policy
  added, 2/3 passed; the remaining answer counted CPU-backed frames without
  processing them. The API criterion covers C++ calls only; build files still had
  defects (one nonexistent package name, and the deprecated
  `ament_target_dependencies` in several answers). No answer was compiled or run,
  and the grader was not independent of the model family.
- Add a section-scoped factuality regression class and register the Isaac ROS 5.0
  and Lyrical buffer-backend sources, the Lyrical rclcpp, rosidl, and CUDA
  backend source files that define the named APIs, and the NVIDIA Nsight Systems
  User Guide, with review dates.

## 1.7.1 - 2026-10-14

Source bundle version 1.7.1. Corrections from field use on a Foxy robot fleet (September to October 2026):
false positives in both hooks, an installer that could delete a client
configuration directory, validators that misread inputs, and guidance that was
wrong or missing for Foxy. No new capability. This patch release keeps the hook-report contract at
version 1.4.0; it is independent of the source bundle version.

Hooks:

- Stop hook: a `*_launch.py` file is validated as a launch file only when it
  imports a launch package or binds `generate_launch_description`; pytest
  modules and process stubs that merely end in `_launch.py` are no longer
  reported as "Missing generate_launch_description". `launch_testing` modules
  (`generate_test_description`) are recognised. A `.launch.py` file stays
  strict, and a syntax error in launch code is still reported.
- Stop hook: `git status` runs with `--no-optional-locks`, so it no longer
  rewrites `.git/index` at every turn end and no longer makes a concurrent
  `git add`/`git commit` fail with `index.lock: File exists`.
- Stop hook: YAML files without a Nav2 marker are not parsed, files above 1 MiB
  are reported in `checks_skipped` instead of consuming the whole time budget,
  and a non-UTF-8 source or YAML file is a finding instead of a crash that
  dropped every other finding. Launch files are decoded as the launch loader
  does (PEP 263 coding line, strict UTF-8 otherwise).
- Stop hook: loop bodies and loop `else` clauses are no longer treated as
  certain module-scope bindings; a loop over an empty literal never binds.
- Adapter: an unchanged Stop advisory is shown once per session and again only
  when a finding or one of its files changes; any cache failure, including a
  symlinked cache directory or undecodable state, shows it as before. `ROS2_SKILL_DISABLE_HOOKS` (`Stop`, `PreToolUse`, `all`) turns an
  adapter off; a knowledge-only installation (`INSTALL_PROVENANCE.json`)
  never runs hooks even for a session that registered them before the
  reinstall. Hooks run Python with `-B` so no `__pycache__` appears in a
  provenance-tracked installation.
- PreToolUse: destructive-command words count only in command position
  (`sudo mkfs`, `ssh host 'rm -rf /'`, a here-doc script line), so `grep mkfs`,
  `man mkfs.ext4`, a commit message or a sentence in a document are no longer
  refused with the blocking exit code. Operator patterns (`> /dev/sda`, fork
  bomb, `Remove-Item -Recurse -Force <root>`) still match anywhere. Pattern
  flags moved from inline `(?i)` to a `flags` field.
- PreToolUse: Write/Edit content is checked only for source extensions, the
  same scope as `check_file()` and manual `--file`; Markdown, shell and
  parameter files that mention `time.sleep()` or `ROS_LOCALHOST_ONLY` are not
  nodes.
- PreToolUse: the `ROS_LOCALHOST_ONLY` warning is suppressed on Foxy, Galactic
  and Humble, where `ROS_AUTOMATIC_DISCOVERY_RANGE` does not exist and the
  advice would open discovery to the network; the message now says "since
  Iron".

Installers and validators:

- `install.sh --force` / `install.ps1 -Force` replace only a previous
  installation of this skill (`SKILL.md` naming it, `references/`, and a
  matching `INSTALL_PROVENANCE.json` when present: one JSON object whose
  `skill_name` is this skill and whose `schema_version` is exactly the
  integer 1, so `"1"`, `true`, `1.0` or a one-element array are refused on
  both platforms). Client configuration
  directories such as `~/.claude`, `~/.codex` or any `skills/` parent are
  refused even when empty; `--dry-run` applies the same judgement. The
  directory name itself is not restricted. `--link` explains that a linked
  checkout may register hooks on a client that scans it. `install_skill.py
  --verify` names the resolved directory when the target is a symlink.
  Bundled `scripts/*.py` are executable.
- `launch_validator.py`: duplicate node names in different branches of one
  `if` or in different `return` statements of one function are a warning, not
  an error; duplicates inside one return list stay an error. The entry point
  is resolved from module-scope bindings (re-exports and aliases count, nested
  defs do not, loops are conditional) and must be a synchronous callable: an
  entry point bound to `None`, a literal, a module or an `async def` is an
  error, the same verdict the Stop hook reaches. Sources are decoded like
  Python's import, independent of the locale. Directory scans skip `build/`,
  `install/`, `log/`, hidden directories, and `_launch.py` modules that are
  not launch code, judged from the syntax tree rather than from a mention in
  a comment (the raw text decides only when a file cannot be parsed).
- `rosbag2_qos_checker.py` accepts the bag directory, reads metadata as bytes
  so a non-UTF-8 locale cannot misread it, and reports invalid YAML or a
  malformed structure as an error with exit 1 instead of a traceback or a
  partial result; only an absent `topics_with_message_count` means no
  topics, while `null`, `""`, `{}`, `0` or `false` is an error. Both metadata
  layouts and an empty file still parse.
- `qos_audit.py` reports a scan that found no files (`empty_scan`, a warning
  on stderr) and fails it under `--strict`.
- `create_package.py --type python` (plain and `--lifecycle`): the generated
  `main()` owns SIGINT/SIGTERM. rclpy is initialised with
  `SignalHandlerOptions.NO` (plain `rclpy.init()` on Foxy), the handler only
  records the request, and the main thread leaves a `spin_once` loop and
  removes the node, shuts the executor down, destroys the node and the
  context once, in that order. rclpy's default handler shuts the context down
  from its signal thread while the main thread, woken by `KeyboardInterrupt`,
  is already destroying the node; that race crashed a generated node with
  SIGSEGV at shutdown on Humble (rclpy 3.3) in the generated-fleet CI gate.
  This is the pattern `references/nodes-executors.md` section 1 already
  recommends.
- `qos_checker.py` warns that a TRANSIENT_LOCAL publisher with a VOLATILE
  subscriber connects but delivers no history to a late joiner.
- Test suite: `tests/test_qos_property.py` skips without Hypothesis instead of
  aborting collection (CI asserts the import); the skill-name test checks the
  installer's output directory instead of the checkout's name.
- CI: the ROS 2 runtime container timeout rises from 360 to 600 seconds (outer
  Docker timeout 630 seconds, GitHub job 35 minutes) to accommodate runner load;
  per-stage timeouts and failure detection stay unchanged. A regression test
  checks the nested time budgets.
- Project presentation: add the README cover and logo under `docs/assets/`.

Guidance (`references/`), with the distribution each statement was verified on:

- `communication.md`: TRANSIENT_LOCAL publisher with VOLATILE subscriber
  connects but delivers no history; Foxy `ros2 topic echo` has no `--field`.
- `debugging.md`: `ros2 topic echo` defaults (Foxy `sensor_data` preset,
  Humble+ adaptive) and latched topics; interface pinning needs the running
  processes' DDS configuration and an A/B/A check; `pgrep -f` must not match
  its own shell.
- `runtime-provenance.md`: `pgrep -f '[c]ontroller_server'` plus `/proc`
  confirmation; `CYCLONEDDS_URI` and `FASTRTPS_DEFAULT_PROFILES_FILE` in the
  environment check; copying a symlinked tree with `cp -rL` only after every
  link resolves inside the tree by whole path components (a string prefix
  accepts a sibling such as `share-outside`).
- `lifecycle-components.md`: `component_container_isolated` is executor
  isolation in one process, not crash isolation, and does not exist on Foxy.
- `nodes-executors.md`: a Foxy SIGTERM example (handler records, cleanup after
  the spin); the service-call rule separates callback-group-bound response
  handling from done callbacks, which belong to no group and need their own
  locking; "never `call()`" is stated with its conditions; rclpy runs ready
  timers before waiting subscriptions after a long callback; rclpy cost scales
  with delivered samples; the log severity of a call site is fixed.
- `message-types.md` and `testing.md`: ROS_TIME is the wall clock without
  sim time; the age of a stamp is computed on the node's ROS clock, while
  time since receipt, timeouts and executor delay use the steady clock, and a
  stamp is never compared with `time.monotonic()`; wait helpers use
  `time.monotonic()`; four more test failure causes.
- `launch-system.md`: SIGTERM to `ros2 launch` cancels without a `Shutdown`
  event, so `OnShutdown` never runs (launch 0.10.10 and 1.0.14 source).
- `evidence-progression.md`, `system-bringup.md`, `navigation.md`: find the
  other check that reads the same quantity; confirm persistent journald before
  trusting a watchdog reboot; start LIO mapping from rest.

Known limits of this change: `install.ps1` is exercised by CI only (no local
PowerShell); Foxy-specific statements come from reading the Foxy sources and
from field runs, not from this repository's CI matrix (Humble and later).

## 1.7.0 - 2026-10-02

Source bundle version 1.7.0. Release publication follows
`docs/RELEASING.md`. Two new capabilities: a plugin ON/OFF benchmark capture and
blinded evaluation workflow, and installation provenance with local-drift
protection. No measured plugin ON/OFF model result is included in this release.

Plugin ON/OFF benchmark capture and blinded evaluation workflow:

- Add `docs/BENCHMARK_RUNBOOK.md`: pin the skill, harness, and suite revisions,
  isolate the two arms with `CLAUDE_CONFIG_DIR`, install the ON arm from a
  detached checkout through a local marketplace, run the preregistered suite in
  a frozen seeded order, grade blind, score per pair and per criterion, and
  state what the result does not establish. Plugin hook output is evidence that
  the plugin was available, not that `SKILL.md` was loaded; `skill_loaded` is a
  diagnostic, and the treatment is the whole plugin.
- Add `scripts/benchmark_capture.py` (`init`, `add-run`, `status`,
  `grade-sheet`, `score`): writes schema-2 `capture.json` manifests that pass
  `scripts/verify_eval_capture.py` unchanged, enforces the frozen run order and
  the recorded harness revision, binds `skill_revision` to a verified checkout,
  prevalidates both artifacts before writing either, and excludes failed or
  contaminated runs from the paired comparison. `grade-sheet` and `score` run
  the integrity verifier first and read answers only through hash-checked,
  bundle-contained paths; `grade-sheet` refuses to overwrite recorded grades
  without `--force`; `score` rejects a `key.json` that does not equal the
  assignments re-derived from the manifest and seed. `grades.json` is bound to
  the suite and the exact blinded answer set it graded by `grading_sha256`,
  which `score` recomputes and enforces; `grade-sheet` refuses symbolic-link
  output paths, `--force` replaces only its generated files and refuses
  non-regular ones before removing anything, and JSON files are written through
  unpredictable temporary names. `score` validates the structure of
  `grades.json` (every case, blinded id, and criterion present; values
  `pass`/`fail`/`abstain`/`null`) so a missing row cannot hide as an unknown.
- Preregister `critical_criteria` labels per case in `evals/benchmark_suite.json`
  and validate the optional `skill_revision_binding` manifest field.

Generator compatibility:

- `scripts/create_package.py --type hardware_interface` detects the ros2_control
  hardware component API when CMake configures the generated package, by
  compiling a probe rather than comparing versions. On Jazzy 4.x and newer it
  builds the framework-managed path: no `export_*_interfaces()` overrides,
  handles cached in `on_configure()`, non-blocking handle access in `read()` /
  `write()`, non-finite commands never taken as targets, and commands synced to
  the measured position on activation. On Humble 2.x it keeps the manual export
  path. ros2_control 6.12 (2026-10-07) removed the manual methods and the
  `double*` handle constructor, which broke the Rolling integration job because
  that image builds ros2_control from source; the container gates now assert the
  detected path per distro.

Installation provenance and local-drift protection:

- `scripts/install_skill.py` writes `INSTALL_PROVENANCE.json` into every
  installation: schema 1, SHA-256 per installed file, the source version, the
  source commit and whether the copied bytes differed from it (modified,
  untracked, and ignored files under installed paths; editor backups and caches
  are never copied), and the installer version. `--verify` compares an installation with
  its manifest and exits 0 only when clean; symbolic links and special files
  inside an installation are reported as drift and never opened, and caches
  generated by running tools are not drift.
- `--force` now refuses to replace an installation that differs from its
  manifest or has none, which includes every installation made before this
  release; `--force --discard-local-changes` replaces it anyway. The manifest is
  a snapshot for detecting accidental or local drift, not a signed attestation.
  The installer does not search for custom installation locations.
- `install.sh` and `install.ps1` refuse to replace a target that is a symbolic
  link or reparse point instead of deleting the link and creating a separate
  copy; re-run with the resolved path.

## 1.6.2 - 2026-09-30

Source bundle version 1.6.2. Release publication follows
`docs/RELEASING.md`. Field-learned guidance corrections generalized from robot
operation; no new tools, no site-specific values, and no measured model results.

- Separate availability policy from the motion permit in
  `references/evidence-progression.md`: a lost telemetry, dashboard, or management
  link is evidence about that link, is classified against the documented policy,
  and the permit-owning path is identified separately. `references/safety-estop.md`
  points at the permit owner when a link drops.
- Add deployment chronology to `references/runtime-provenance.md`: a commit, a
  build artifact, a deployment event, and the bytes installed now are four claims;
  an earlier report's hash is not evidence about the current installation, so
  re-read and re-hash the target after deploying (checklist row 11).
- Add a verification-ladder rule in `references/testing.md` that a harness,
  fixture, import, or collection failure means the behavior check did not run and
  is reported as unperformed, while a required message the system did not produce
  remains a behavior finding.
- Add shutdown-signal guidance and an example to `references/nodes-executors.md`:
  handlers record a request only, the spin ends at a control-flow boundary,
  cleanup runs once, `ExternalShutdownException` is a normal exit, and a sent
  cleanup command is not a physical stop. Note that the default context installs
  SIGINT/SIGTERM handlers on Humble and later and that Foxy predates
  `SignalHandlerOptions`.
- State in `references/debugging.md` that a bag still being written is not a
  finalized recording artifact because rosbag2 writes `metadata.yaml` on writer
  close; verify with `ros2 bag info` after a clean stop. Correct the MCAP default
  to Iron onward (Humble stays sqlite3) per `default_storage_id.cpp`.
- Add black-box controller evidence to `references/system-diagnostics.md`: obtain
  the vendor decision or fault log and align it with recorded ROS data by
  timestamp instead of inferring the cause from topics alone.
- Add counterfactual replay provenance to `references/artifact-lineage.md`: compare
  against what the executor actually received, state the replay start event, bound
  results by sensor coverage, and check the instrument with a positive control
  before concluding about robot behavior.
- Add string-level regression tests for each rule and register the rclpy and
  rosbag2 upstream sources with review dates.

## 1.6.1 - 2026-09-30

Source bundle version 1.6.1. Release publication follows
`docs/RELEASING.md`. Launch best-practice correction prompted by the
Discourse review of v1.5.0 and verified against ROS 2 documentation, the
`ros2/launch` implementation, and `ros2_control` behavior.

- Replace the absolute "always use Python launch files" rule in
  `references/launch-system.md` with declarative-first guidance: prefer XML or
  YAML for straightforward launch descriptions and use Python when the required
  behavior cannot be expressed through the frontends or needs lower-level launch
  APIs, as the ROS 2 migration guide states for typical use cases. Open with a
  format decision table and the same minimal launch in XML, YAML, and Python;
  state that launch stays focused on orchestration and that justified Python
  keeps a declarative, substitution-based description.
- Show dedicated boolean substitutions (`equals`, `and`, `or`, `not`, `any`,
  `all`) before `PythonExpression`, note that old or pinned installations may
  differ, and document `XMLLaunchDescriptionSource`,
  `YAMLLaunchDescriptionSource`, and `AnyLaunchDescriptionSource` for
  cross-format includes.
- State that `OnProcessExit` establishes termination ordering only and does not
  prove a controller loaded or activated. Gate the spawner chain on
  `returncode == 0` with `LogInfo` and `Shutdown(reason=...)` on failure, and
  limit that gate to processes with a failure contract. Show one spawner with
  several controllers, noting that it is not atomic and that
  `--activate-as-group` groups activation only.
- Describe `--show-args`, `--print`, and `ament_xmllint` as load/parse smoke,
  structural inspection, and XML markup checks; none verifies runtime
  behavior. `scripts/launch_validator.py` remains Python-only at 0.1.0 and no
  XML or YAML static validator is added.
- Rewrite the ROS 1 launch conversion in `references/migration-ros1.md` as
  ROS 1 XML to ROS 2 XML with a three-column conversion table that keeps the
  Python API as the justified alternative.
- Add string-level regression tests for the corrected guidance and register the
  upstream sources with review dates. The new XML, YAML, and Python examples
  were reviewed statically; parser smoke not run locally. CI does not execute
  the reference examples, and no skill on/off model comparison was run.

## 1.6.0 - 2026-09-28

Source bundle version 1.6.0. Release publication follows
`docs/RELEASING.md`.

- Add `scripts/qos_audit.py` (0.1.0), a static audit that pairs rclpy (AST) and
  rclcpp (lexical) publisher/subscription declarations by topic and canonical
  `pkg/msg/Type` across a package or workspace.
- Pair only identical absolute topics as confirmed; identical relative or private
  literals are potential; `/scan` and `scan` are never merged. A topic whose
  publisher and subscription types share nothing is a type conflict; extra types
  alongside a common one are a multi-type warning.
- Evaluate compatibility with Humble `rmw_dds_common` semantics as compatible,
  incompatible, or indeterminate. SYSTEM_DEFAULT/UNKNOWN policies and unspecified
  durations are preserved, never replaced with concrete values.
- Report dynamic topics, unparsed QoS arguments, C++ QoS variables, invalid rclpy
  profiles (KEEP_LAST without depth), and distro-sensitive policies such as
  BEST_AVAILABLE as unresolved. A type conflict is definite only when no
  unresolved-type or dynamic-topic endpoint could complete the type sets.
- Report a pair as indeterminate, keeping the declared result as a baseline, when an
  endpoint enables `qos_overriding_options` or passes C++ options the audit cannot
  track. Message types and QoS profiles resolve only through unconditional imports
  placed before use in the enclosing scope; the two-interface rclcpp free functions
  are parsed, and an ambiguous overload stays unresolved.
- List YAML `qos_overrides` as unapplied candidates. Skipped, non-UTF-8, or
  unparsable files and unreadable directories are reported as an incomplete scan.
  `--strict` also fails on potential, unresolved, indeterminate, or incomplete-scan
  results.
- Route multi-reference questions through section headings, and add a README map
  separating guidance, tools, client integration, and repository verification.

## 1.5.1 - 2026-09-16

Source bundle version 1.5.1. Release publication follows
`docs/RELEASING.md`.

- Require controls for self-built diagnostics before interpreting missing evidence;
  separate agreement with an implementation from independent physical truth and
  check false positives when broadening a detector.
- Record requirement-linked metrics for rejected as well as accepted gate changes,
  including preservation constraints and the limits of the observed dataset.
- Route offline ROS map/bag investigations to artifact-lineage guidance: distinguish
  backend execution, caller adoption, saved output, content equality, and historical
  ancestry; compare identities or multisets rather than only counts.
- Qualify subset/order optimizations with whole-pipeline semantics. A set-only flag
  alone proves neither subset dominance nor order independence; retain useful
  prefix attribution tests and an executable synthetic counterexample.
- Keep offline verification scoped to the actual claim, without a new readiness
  ladder. Record retractions when needed and correct dependent conclusions while
  preserving the original evidence and optional reporting format.
- Add four synthetic review scenarios and structural/counterexample regressions.
  These are evaluation inputs, not measured model improvements or a reproduction
  of a production recording. Existing CLI, hook-report, and CI contracts remain
  unchanged.

## 1.5.0 - 2026-09-10

- Correct SROS2 participant/enclave semantics, Enforce-only authorization
  checks, certificate lifetime and staged rotation; align image stride, depth,
  camera projection, Foxy quaternion, and Domain ID guidance with upstream.
- Replace unsourced SROS2 and VPN latency figures with target-path measurement
  criteria; require the threat model to permit disclosure before using `SIGN`.
- Preserve the previous SIGINT handler atomically during launch-supervisor
  teardown and cover a real signal arriving inside the restoration boundary.
- Separate orderly lifecycle finalization from the active-state SIGINT probe so
  Humble shutdown behavior cannot race lifecycle-node destruction in the fleet gate.
- Centralize verification levels in the testing reference and keep authorization
  details in evidence progression. Remove repository-connector incidents and the
  unrelated Git completion benchmark from the domain skill.
- Add simulation, real-time, SROS2, micro-ROS, and fleet routing scenarios; remove
  rubric hints from progression questions. These are evaluation inputs, not
  measured activation or model-quality results.
- Repair the security threat table and multiline QoS help example; accept quoted
  and unquoted ISO dates consistently in evaluation metadata.
- Ship a POSIX launch supervisor that preserves ready callbacks across SIGINT
  and records an interrupt before launch starts. Exercise real signals and real
  ROS CLI argument parsing; preserve the fleet shutdown deadline and child checks.
- Correct launch namespace resolution, permit-generation/reset guidance, SROS2
  rejection outcomes, and exception-safe lifecycle teardown guidance.

- Correct quaternion normalization and IMU covariance guidance against upstream
  definitions; execute the normalization example in regression tests.
- Label evaluation reports and history as lexical coverage with answer quality
  unassessed; matching captured answers require review instead of receiving a
  pass, including perfect matches and critical-criterion matches.
- Select Stop-hook candidates from Git before scanning, handle package subdirectory
  workspaces, and use one bounded scan when the Git change set is unavailable.
- Align detailed reporting guidance, source-review scope, release-version policy,
  and the README's evaluation inventory with the current contracts.

- Scope verification-level reporting to ROS behavior and hardware-readiness
  claims, and physical-test authorization tracking to physical tests. Keep
  prose-only reports proportional without weakening required checks or stop proof.

- Fail fleet verification on completed service errors, cancelled/empty/late
  replies, and exhausted readiness budgets; retry only unanswered read requests
  and retire their pending futures on all exit paths.
- Keep Claude invocation/tool-approval controls separate from Codex metadata;
  document model-upgrade comparisons without adding portable permission grants,
  forced model choices, or unconditional skill routing.

- Retire unanswered lifecycle state reads within the existing startup deadline
  and retry only the idempotent query; activation remains one-shot. Preserve
  lost-response and persistent-failure regression cases.

- Make environment discovery, reference reading, and local validation proportional
  to the task while retaining mandatory CI and physical-safety boundaries.
- Add task-scope cases to the paired capture suite, expand routing
  negatives, and document controlled model/skill-upgrade comparisons.
- Reject FIFOs and other non-regular capture inputs without blocking; bound reads
  and verify artifact hashes and text from one snapshot.
- Keep missing, partial, and damaged model captures separate from scored results;
  require valid ON/OFF pairs before reporting a parity delta. Confine evaluation
  inputs and history to their declared directories and reject malformed manifests.
- Scope parity history to the runner, suite, fixtures, version, and scoring rules;
  do not count absent data or repeated captures as new deprecation evidence.
  Add explicit capture-completeness gates and critical lexical criteria while
  retaining the requirement for independent semantic review.
- Bound physical-test approval by its attempt budget as well as its session and
  envelope. Recheck readiness before execution; a failed or ambiguous command is
  not an automatic retry, and reviewing a gate does not authorize bypassing it.
- Align controlled-motion verification levels and clarify independent measurements;
  fix the container CI example's shell and remove its stale ROS-prefix cache.

- Add evidence-driven progression rules for acceptance gates: review threshold
  provenance, measured quantity, uncertainty, error-budget relevance, and clearing
  conditions instead of treating existing code as automatic authority or tuning
  criteria merely to make a failed run pass.
- Separate user authorization, authorization validity, execution authority,
  supervised-test readiness, L0-L6 evidence, and operational readiness. Preserve
  unchanged, unexpired, unrevoked approvals without turning permission into proof
  or overriding client, product, site, or safety execution policy.
- Give L5 and L6 distinct execution preconditions, retain operator-only execution
  for high-risk physical fault injection, and repair stale numbered-principle links
  so detailed references point to the engineering-principles source of truth.
- Turn repeated blockers into concrete resolution plans with independent variables,
  required evidence, pass/fail criteria, and stop conditions; distinguish current
  healthy observations from latched historical failures and prevent stale-command
  replay during recovery.
- Add canonical progression behavior fixtures for gate-policy review, supervised
  test authorization, latched localization recovery, and sensor-metric separation.
  Public calibration examples are explicitly synthetic, and the structural runner
  remains clearly separated from real model-output judging.
- Correct perception and deployment reference guidance: qualify image transport
  and copy-avoidance claims, check timestamp/clock evidence before queue tuning,
  complete the health-monitor example, and distinguish real device
  acknowledgements from fixed shutdown sleeps.
- Stabilize generated-fleet readiness acceptance by retrying idempotent read
  services within bounds, requiring a brief stable-active window, and keeping
  sibling transition churn out of the transition-event-loss negative control.

## 1.4.0 - 2026-09-08

- Make generated lifecycle startup independent of transition-event delivery: query
  the named node's actual state, request activation once after configuration, and
  fail with its last observed state if startup cannot complete within the deadline.
  Apply the same behavior to single-node and multi-robot launch files. See the
  [startup regression](docs/LIFECYCLE_STARTUP.md).
- Exercise real fleet startup with transition-event callbacks deliberately
  discarded, while retaining service, parameter, sibling-isolation, and child-exit
  assertions. Keep the original runtime checks and time limits.
- Align skill, plugin, marketplace, eval configuration, and manual report versions
  at 1.4.0. Standalone tool-interface versions and newly scaffolded user package
  versions retain their separate version schemes.

- Repair Python fleet launch installation, required lifecycle namespaces, scoped
  startup transitions, and parameter-file matching after fleet remapping.
- Declare the generated C++ configuration parameter and delegate generated
  C++/Python lifecycle transitions to managed entities, preserving their failures.
- Reject nonfinite/out-of-range plain-node timer rates, unsafe package symlinks,
  and metadata newlines before they can produce invalid code or overwrite files.
- Detect a missing literal lifecycle namespace in the launch validator without
  guessing the contents of dynamic keyword arguments.
- Add live three-variant fleet checks, actual managed-publisher tests, and
  structured child start/exit evidence; a zero launcher exit alone is not a pass.

- Isolate the never-activated runtime control from later active inputs so queued
  pre-activation samples are not mistaken for inactive publication.

- Execute the documented lifecycle examples against real ROS: delegate C++
  publisher activation/deactivation to the base callbacks and unregister Python
  lifecycle publishers on cleanup, shutdown, and transition error recovery.
- Keep repeatable runtime regressions for actual filtered output and released
  publisher objects; a successful lifecycle state transition alone is not a pass.

- Fix generated C++ component target linkage and exercise component builds in
  the ROS distribution matrix, alongside Python lifecycle variants.
- Make generated lifecycle configuration repeatable, reject invalid timer rates,
  and release ordinary timers on deactivation, cleanup, shutdown, and errors.
- Add real generated-node lifecycle acceptance checks, including positive timer
  controls, repeated transitions, rejected rates, and recovery after rejection.
- Provide a transferable Humble runtime for local tests; isolate modern developer
  pytest dependencies from the distribution's ROS testing plugins.

- Preserve measured position targets on hardware-template deactivation instead
  of confusing a zero position command with stopping an actuator.

- Handle already-shut-down contexts and external shutdown in generated Python
  entry points; clean up after constructor or node-destruction failures too.
- Require generated smoke-test processes to exit cleanly after discovery instead
  of accepting an exception or forced termination during shutdown.

- Keep the ROS smoke observer and its executor on the same initialized context;
  verify cleanup after initialization, discovery, and shutdown failures.

- Resolve generated package manifest schemas through a pinned, hash-checked local
  XML catalog so network-isolated ROS tests retain real xmllint validation.
  Require positive and negative schema controls instead of disabling the linter.

- Reduce eagerly selected instructions while retaining detailed principles and all
  pitfall entries; preserve factual regressions and test every direct route.
- Add explicit selected-body byte/line limits and named BPE-tokenizer measurements
  that fail visibly when tokenizer data is unavailable or the budget is exceeded.
- Add capture schema 2 to retain missed activations, failed/timed-out attempts,
  absent responses, and actual empty outputs without inventing benchmark results.
- Enforce hook input limits in UTF-8 bytes and reject ambiguous JSON, invalid
  working-directory types, and non-Boolean Stop continuation flags.
- Bound unit-test execution and retain environment, JUnit, coverage, and timeout
  diagnostics; use concise parameter IDs for oversized-input regressions.

- Separate dependency-image builds from uncached ROS test execution; use isolated
  BuildKit and bounded, named runtime containers with retained diagnostics.
- Replace daemon-based smoke discovery with unique graph names and owned process
  groups; preserve all stable ROS gates and explicit Rolling runtime exclusions.
- Require local ROS runners to execute tests, not merely build an image, and add
  a CI summary gate that rejects failed, cancelled, skipped, or missing jobs.
- Preserve recoverable installation backups even when both replacement and
  rollback fail; serialize portable installers and report retained backups.
- Align portable Agent Skills metadata with the public specification.
- Add a standard Claude Code plugin manifest and hook location.
- Qualify unsupported ROS 2 generalizations in the core guidance.
- Replace the speculative README diagnosis with an evidence-first example.
- Add contribution, security, conduct, and roadmap documents.
- Make dependency vulnerability auditing a required CI gate.
- Clarify validator Python coverage and refresh roadmap items.
- Add a documented Claude hook protocol adapter with bounded execution,
  NotebookEdit handling, warning context, and non-blocking Stop notices.
- Add a read-only skill/package/source-date validator and Codex display metadata.
- Add staged knowledge-only installation for Codex, Claude Code, Cursor, and Gemini.
- Document current primary-source client rules and separate verified gates from
  uncollected authenticated activation and model-quality evidence.
- Preregister activation and paired quality cases; reject missing, reused, or
  tampered capture artifacts without inventing model results.
- Add regression tests, individual validator coverage gates, Python 3.13/3.14
  matrix targets, portable Windows smoke checks, and a controlled QoS experiment.
- Preserve existing ROS distro builds and explicitly retain Rolling runtime limits.
- Add isolated live Codex/Gemini discovery probes with pinned versions, negative
  controls, resolved installation paths, and retained CI evidence.

### Known limitations

- One local Cyclone DDS immediate-shutdown attempt timed out and was not
  reproduced in subsequent diagnostic trials. This is separate from the repaired
  startup path; its root cause remains unconfirmed. See [local evidence](docs/LOCAL_RUNTIME.md).
- Rolling's documented runtime exclusions remain in place; successful build jobs
  do not establish the excluded runtime behavior.
- Client discovery and isolated ROS software tests are not authenticated
  multi-client quality benchmarks or physical robot safety certification.

## 1.3.0

- Added runtime provenance and cross-layer system diagnosis references.
- Added explicit L0-L6 verification levels.
- Expanded end-to-end stop-path and field-diagnosis guidance.
- Updated the documented ROS 2 distribution matrix.

## 1.2.0

- Corrected Nav2 distribution naming and recovery-safety guidance.
- Added manual validation modes and factual regression tests.
- Reduced duplicated always-loaded eval metadata.

## 1.1.0

- Hardened path handling and clarified validation boundaries.
- Added dependency vulnerability awareness in CI.
