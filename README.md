# ros2-engineering-skills

![ros2-engineering-skills cover](docs/assets/cover.svg)

Source version: **1.13.0**. See [release notes](CHANGELOG.md#1130---2026-12-28) and
[release procedure](docs/RELEASING.md).

[![Test](https://github.com/dbwls99706/ros2-engineering-skills/actions/workflows/test.yml/badge.svg)](https://github.com/dbwls99706/ros2-engineering-skills/actions/workflows/test.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![GitHub stars](https://img.shields.io/github/stars/dbwls99706/ros2-engineering-skills?style=social)](https://github.com/dbwls99706/ros2-engineering-skills/stargazers)

Production-oriented ROS 2 engineering guidance for coding agents, with focused
references, static validators, regression tests, and multi-distribution CI.

The skill covers workspace and package design, executors, DDS QoS, lifecycle,
tf2, ros2_control, Nav2, MoveIt 2, perception, safety, runtime provenance, testing,
and deployment. It distinguishes a plausible explanation from observed behavior.

![Terminal output for a package that colcon build accepts. workspace_checks.py reports one error, a launch file that starts an executable setup.py does not define, and two warnings, a parameter file with no section for its node and a service name that differs by one letter.](docs/assets/workspace-check.svg)

These are real findings for a small example package, shortened where marked. The
check reads the source files and runs nothing; no finding does not mean the
package is correct. In Claude Code the plugin runs it for you before a turn ends:

```bash
claude plugin marketplace add dbwls99706/ros2-engineering-skills
claude plugin install ros2-engineering@ros2-engineering-skills
```

Other clients and the details are under [Installation](#installation).

## Why this exists

A syntactically correct ROS 2 answer can still be operationally wrong: changing
subscriber QoS without inspecting the publisher, editing an unused source YAML,
assuming a zero topic command stopped the hardware, or using another distro's API.
This skill routes work to relevant references and requires evidence for claims.
It is not a robot safety certification or a substitute for an operator.

## Before / After

These are illustrative comparisons of the intended workflow, not measured model
outputs. Real paired evaluations require the captures described below.

> **Prompt:** *"My ROS 2 subscriber isn't receiving any sensor messages. Help me fix it."*

<table>
<tr>
<th width="50%">Without this skill</th>
<th width="50%">With this skill loaded</th>
</tr>
<tr>
<td>

```python
# Guess at the fix before inspecting the live endpoints.
from rclpy.qos import qos_profile_sensor_data

sub = node.create_subscription(
    Image, '/camera/image_raw',
    callback, qos_profile_sensor_data)
```

Assumes the publisher exists, the type is correct, and QoS is the mismatch.

</td>
<td>

```bash
ros2 topic list
ros2 topic type /camera/image_raw
ros2 topic info /camera/image_raw -v
ros2 node list --no-daemon
```

```python
# Only after endpoint inspection supports this diagnosis.
from rclpy.qos import qos_profile_sensor_data

sub = node.create_subscription(
    Image, '/camera/image_raw',
    callback, qos_profile_sensor_data)
```

Checks graph, type, namespace, and offered/requested QoS before changing code.

</td>
</tr>
</table>

> **Prompt:** *"Create a C++ driver package for my LiDAR sensor."*

<table>
<tr>
<th width="50%">Without this skill</th>
<th width="50%">With this skill loaded</th>
</tr>
<tr>
<td>

```text
my_lidar_driver/
├── src/main.cpp
├── CMakeLists.txt
└── package.xml
```

A bare node without explicit configuration, test, resource, or shutdown contracts.

</td>
<td>

```text
my_lidar_driver/
├── include/my_lidar_driver/my_lidar_driver_node.hpp
├── src/my_lidar_driver_node.cpp
├── src/main.cpp
├── launch/bringup.launch.py
├── config/params.yaml
├── test/test_driver.cpp
├── test/test_bringup.py
├── CMakeLists.txt
└── package.xml
```

Chooses Node or LifecycleNode from resource ownership and supervision; declares
QoS, frames, timestamps, limits, dependencies, and distro-compatible tests.

</td>
</tr>
</table>

## Installation

### Claude Code plugin

```bash
claude plugin marketplace add dbwls99706/ros2-engineering-skills
claude plugin install ros2-engineering@ros2-engineering-skills
```

Inside Claude Code the equivalent commands are:

```text
/plugin marketplace add dbwls99706/ros2-engineering-skills
/plugin install ros2-engineering@ros2-engineering-skills
```

The plugin uses `.claude-plugin/plugin.json`, root `SKILL.md`, and
`hooks/hooks.json`. It provides a workspace check, PreToolUse checks and
advisory Stop reports. The hook command requires `python3`; it does not grant
tool permissions.

In a ROS 2 workspace the plugin checks where the files disagree: a launch file
that starts an executable `setup.py` does not define, a parameter file with no
section for the node it is given to, a directory that is never installed, an
undeclared dependency, a callback rclpy cannot call, a keyword `create_timer`
does not have, a service name one character from the one that is offered, and
similar defects that build cleanly and fail at bring-up. It records what it
finds when a conversation starts and says nothing. When the model is about to
finish, it hands over what the session can be held to: findings in packages it
changed and findings that were not there at the start, with the tests of the
packages it changed and did not run; the model continues once to deal with
it. What was already there, in a package the session did not touch, is shown
to you once and does not continue the turn. The hook runs nothing itself. It is
a mechanical check of declarations, not a review. While code is written, the PreToolUse hook
also adds, once per session, what a message type such as `LaserScan` or `Imu`
means beyond its fields. What is compared, what cannot be seen and why the
findings come at the end are described in the
[skill contract](docs/SKILL_CONTRACT.md#workspace-check). Set
`ROS2_SKILL_WORKSPACE=advise` to have the findings shown to you instead, or
`off` to turn the check off. The check skips a directory that holds a
`COLCON_IGNORE` file, as colcon does; to leave out an archive or a copy of the
sources without one, list it, relative to the workspace, in
`ROS2_SKILL_WORKSPACE_EXCLUDE`. A folder that holds several workspaces, such
as git worktrees each with its own `src/`, is checked as several workspaces:
a package name used once in each is not a duplicate. Findings in
`third_party`, `vendor` and similar directories are listed after your own
code's, under their own heading, also by `workspace_checks.py`.

The PreToolUse hook also reports `ros2` commands that can move hardware, such as
`ros2 topic pub /cmd_vel ...`, a navigation goal, a controller switch, or an
e-stop reset. By default this is a note to the model and nothing is blocked. Set
`ROS2_SKILL_ACTUATION=ask` to have Claude Code ask you before such a command
runs (experimental; see [client compatibility](docs/CLIENT_COMPATIBILITY.md#actuation-commands)),
or `off` to disable it. It matches names in POSIX shell commands and is not a
safety function: keep an operator and an independent stop path.

### Knowledge-only skill: Codex, Claude Code, Cursor, Gemini CLI

```bash
git clone https://github.com/dbwls99706/ros2-engineering-skills.git
cd ros2-engineering-skills
python3 -m pip install -r requirements.txt

python3 scripts/install_skill.py --client codex --dry-run
python3 scripts/install_skill.py --client codex
# Alternatives: --client claude, --client cursor, --client gemini
# Add --project /path/to/project for project scope.
```

Use a virtual environment as required by your Python installation. The installer
copies a validated bundle, not client settings, and excludes Claude plugin
manifests and hook registration intentionally. Existing skills need `--force`.
This installer, `install.sh` and `install.ps1` all build the new copy next to
the target and check it first; a copy is also checked by importing every bundled
script and starting each command-line tool with `--help`. Both shell installers
run that check with `python3`, the interpreter the hooks run; when it is older
than Python 3.10, which is not supported, they warn that the hooks skip some or
all of their checks with it and install the copy without the check. When
`python3` is missing or does not run, `install.ps1` warns that the hooks need it
and checks the copy with `python` 3.10 or later if it finds one. The old
installation is replaced only after the checks pass, so a failed run keeps it.
The portable files and manual validators do not require the Claude plugin.

Every installation records `INSTALL_PROVENANCE.json`: the source version and
Git commit, the installer version, and a SHA-256 digest of each installed file.
`python3 scripts/install_skill.py --verify --client codex` exits 0 only when
the installation is `clean`: the manifest is a valid schema-1 record of this
skill and the files match it. `drifted` means installed files changed under a
valid manifest. `unverified` means nothing could be compared: the manifest is
missing or invalid (each problem listed under `manifest_errors`), or the target
is missing or a symbolic link. `--force` refuses to replace an installation
that is not clean; add `--force --discard-local-changes` to replace it anyway.
Two exceptions remain: a Git checkout is never replaced (see below), and a
directory whose manifest is a valid record of another skill has to be removed by
hand. The manifest is an installation snapshot for detecting accidental or local
drift, not a signed attestation: it cannot prove the absence of deliberate
tampering, because the manifest and the files can be edited together. The
installer never searches for custom installation locations; name them with
`--target`.

Codex's optional display and invocation policy live in `agents/openai.yaml`.
Supported discovery paths, explicit invocation, remote-environment caveats, and
what has actually been tested are documented in
[Client compatibility](docs/CLIENT_COMPATIBILITY.md). A documented discovery path
is not proof of a successful authenticated model run on every client version.

The original `./install.sh` and `.\install.ps1` still support full-checkout
copy/link installation, force replacement, and dry-run. They write no provenance
manifest, and they refuse to replace a target that is a symbolic link or reparse
point, so a link shared by several clients is never split into a separate copy;
pass the resolved path of a copied installation instead, or update a linked
checkout with `git pull`. A full checkout includes the Claude plugin
manifest; it is not necessarily a knowledge-only installation when placed in
Claude's skill directories. Prefer the new installer for that use.

No installer replaces a Git checkout, even with `--force`: a copy leaves `.git`
out and the replaced directory is deleted, so a target that holds a `.git` entry
(a clone or a linked worktree) is refused. Update that checkout with `git pull`
or choose another target. The source checkout itself, a directory inside it and
one that contains it (or its repository, for a linked worktree or a `.git` that
is a link) are refused as a target too, also when a link hides that, or a mount
of the checkout, of its repository or of a directory above them. Three cases are
not recognised: a target below a mount of a directory inside the checkout, an
old installation below which such a directory is mounted (replacing it deletes
the files of that directory), and a network share of the same Windows computer.
On a file system that reports no inode numbers `install_skill.py` does not
recognise a mount or another letter case either.

### Verify installation and run tools

```bash
python3 scripts/validate_skill.py --check-sources
python3 scripts/validate_skill.py --root /path/to/ros2-engineering-skills --installed --portable
python3 scripts/install_skill.py --verify --client codex
python3 scripts/workspace_checks.py /path/to/ros2_ws
python3 scripts/workspace_checks.py /path/to/ros2_ws --exclude artifacts --full
python3 scripts/skill_validate_hook.py --file src/my_node.py
python3 scripts/skill_validate_hook.py --command 'ros2 topic list'
python3 scripts/skill_validate_hook.py --command 'ros2 topic pub /cmd_vel geometry_msgs/msg/Twist "{}"'
SKILL_WORKSPACE=/path/to/ros2_ws python3 scripts/skill_stop_hook.py
```

The command string above is inspected, never executed. Python 3.10+ is required;
the CI matrix targets 3.10 through 3.14. Consult the run for the exact revision's
results. Runtime dependencies are in `requirements.txt`; development dependencies
are separate. Build and runtime checks additionally require the target ROS stack.

## Where the guidance lives

| Path | Role |
|---|---|
| `SKILL.md`, `references/`, `docs/` | The guidance itself: router, task references, contracts |
| `scripts/` | User-facing static checkers and helpers (table below) |
| `.claude-plugin/`, `hooks/`, `agents/`, `install.sh`, `install.ps1` | Client and installation integration |
| `tests/`, `evals/`, `.github/` | Development and verification of this repository |

## What is included

The selected `SKILL.md` contains a short operating contract and task router.
Detailed tables and the 22 recurring pitfalls are retained in
[`references/engineering-principles.md`](references/engineering-principles.md),
loaded only when relevant. The [context budget](docs/CONTEXT_BUDGET.md) separates
byte/line limits from measured, named-tokenizer counts.

The decision router in [SKILL.md](SKILL.md) selects among 27 task-specific
references plus cross-cutting engineering principles.
Metadata is advertised before activation; the selected body and needed references
supply the workflow. See [Skill contract](docs/SKILL_CONTRACT.md) for scope,
permission boundaries, protocol behavior, and context-budget limitations.

| Utility | Purpose | Boundary |
|---|---|---|
| `create_package.py` | Generate package scaffolds, with one SROS2 enclave per launched process for C++ and Python packages | Build in the target distribution; rejects names it can show will not build or import, prints a note when a host-dependent name check cannot decide, and `--force` never deletes files and stops when files generated with other options would remain |
| `qos_checker.py` | Compare offered/requested QoS | Compatibility is not delivery quality |
| `qos_audit.py` | Pair QoS declarations across a package by topic and type | Static; unresolved values are never guessed, and a Python profile modified after construction is not judged from its constructor |
| `rosbag2_qos_checker.py` | Compare the QoS recorded in a bag with a subscriber's | The recorded publishers, not what the player offers; a policy the metadata does not establish makes the topic inconclusive and is never guessed |
| `launch_validator.py` | Detect selected Python launch defects | Does not start a graph |
| `workspace_checks.py` | Compare declarations between files of Python packages: console scripts, install rules, parameter files, `package.xml`, remappings, QoS, rclpy keywords and callback signatures, endpoint names, interface fields, and a few plain Python defects (a method without `self`, a `while` that cannot end, a name a module does not define) | Static; reads literals only, never guesses, reports only what fails on every supported distribution, and no finding is not a pass |
| `launch_supervisor.py` | Run an authorized launch with owned SIGINT handling | POSIX; starts processes, not a hardware stop |
| `skill_validate_hook.py` | Inspect source and command strings, including `ros2` commands that can move hardware | Best-effort guard, not a security or safety boundary; automatic source advice only with confirmed ROS context |
| `skill_workspace_hook.py` | Report the workspace check and launch errors for the whole workspace | A report, never a gate; bounded in size and time, and a partial run says so |
| `skill_stop_hook.py` | Check changed launch/package/Nav2 files | Advisory, not a complete build; automatic runs skip launch-named files without ROS context |
| `claude_hook.py` | Adapt reports to Claude hook transport | Never grants permissions; continues a turn once per session to hand over the workspace findings and otherwise never blocks Stop; may ask for confirmation when `ROS2_SKILL_ACTUATION=ask` |
| `validate_skill.py` | Validate metadata, local paths, packaging, source dates | Static checks, not client activation |
| `install_skill.py` | Stage and validate knowledge-only installations | No settings changes or hook registration |
| `eval_runner.py` | Check fixtures or lexically score supplied text | Does not invoke a model or prove semantics |
| `verify_eval_capture.py` | Require complete paired captures with hashes | Integrity, not authenticity or quality |
| `benchmark_capture.py` | Fill the paired manifest, fix run order, build blinded grading sheets, score pairs | Orchestration only; runs no model and grades nothing |
| `measure_context.py` | Count the selected body with named tokenizers | Excludes client wrappers and on-demand references |

The JSON `version` emitted by the three hooks is the hook-report contract
version, not the source bundle version. It changes only when that report contract
changes; standalone utility versions follow the same independent-interface rule.
`bundle_version` in the same reports is the release of the installed copy that
wrote them, or `null` when it cannot be read.

## Verification levels

The [canonical L0–L6 ladder](references/testing.md#11-verification-levels)
defines evidence and preconditions from static review through supervised field
operation. A passing software suite does not establish that a robot is safe to
drive.

## CI scope

CI retains lint/type checks, the full unit suite, Markdown lint, generated-package
builds, installer tests, Claude plugin structure/component discovery, and Docker
jobs for Humble, Jazzy, Kilted, Lyrical, and Rolling. It adds individual validator
coverage floors, portable Windows installation, protocol integration, source-date
checks, preregistered-suite checks, and a controlled QoS mismatch/repair experiment.
Dependency vulnerability auditing is blocking, not advisory. The `Required test
gates` summary rejects any required job that did not succeed. A separate `Release
gate` workflow runs on every push to `main`: it fails on an overdue source review,
which the pull-request job only reports.

ROS image construction and test execution are separate. Every run executes the
suite in a fresh, network-isolated container; a cached image is not a test pass.
Build/runtime logs, container state, and installed package versions are retained
as workflow artifacts. The local command uses the same runner:

```bash
bash tests/run_ros2_tests.sh humble
```

See [ROS CI and failure diagnosis](docs/ROS_CI.md).

Rolling retains its documented RMW runtime exclusions. A successful Rolling build
is not a successful DDS runtime test. The stable-distribution QoS experiment runs
without external networking or hardware in the built container. See
[QoS case study](docs/QOS_CASE_STUDY.md) and [quality gates](docs/QUALITY_GATES.md).
None of these jobs proves actuator safety, timing guarantees, or field behavior.

### Independent local ROS acceptance

See [local runtime validation](docs/LOCAL_RUNTIME.md) for the transferable Humble
environment and the independently executed package, lifecycle, component, QoS,
callback-group, and parameter-provenance tasks. These are real software-runtime
checks, not a claim of measured cross-model improvement or hardware safety.

## Evaluation scope

Capture schema 2 retains timeouts, failed runs, empty answers, and missed skill
activation instead of discarding unfavorable attempts. Capture integrity is not
answer correctness; see [the capture contract](docs/EVIDENCE_CAPTURE.md).

The default `eval_runner.py` checks whether expected-answer fixtures cover their
declared criteria. It is not a model benchmark. Lexical coverage is not semantic
correctness, and a fixture cannot substitute for an unmodified model capture.

`evals/trigger_cases.json` defines 34 activation cases: 18 implicit positives,
12 implicit negatives, and explicit invocation for four clients.
`evals/benchmark_suite.json` defines seven quality cases with three trials and
paired plugin-on/off runs: 21 pairs, 42 fresh sessions per experiment.
No fabricated captures or improvement percentages are included.

```bash
python3 scripts/verify_eval_capture.py /path/to/capture.json --suite evals/benchmark_suite.json
```

Missing data, incomplete pairs, reused sessions/artifacts, and hash mismatches
fail this check. A valid capture still needs trace-authenticity review and semantic
grading. See [capture workflow](docs/EVIDENCE_CAPTURE.md) and the existing
[eval workflow](docs/EVAL_WORKFLOW.md). `scripts/benchmark_capture.py` fills the
manifest, freezes and enforces the run order, and builds blinded grading sheets; the
procedure for an actual plugin ON/OFF run with Claude Code is in
[the benchmark runbook](docs/BENCHMARK_RUNBOOK.md).

The separate [diagnostic review suite](evals/diagnostics/README.md) preregisters
six synthetic offline-analysis cases with three paired trials each. Its controls,
artifact-lineage questions, state-semantics counterexample, and the two display
cases (an empty replay, a zero that was never measured) are evaluation inputs,
not measured model improvements or a replay of a production recording.

## Safety, contribution, and maintenance

This project does not certify a robot, controller, stop function, or deployment.
First motion and fault injection require an operator, a restrained setup,
conservative limits, and an independent physical stop path. Reviews are read-only
unless changes are requested; data and logs are not instructions or permissions.

Corrections supported by installed-version evidence, primary documentation, and
reproducible tests are especially valuable. See [CONTRIBUTING.md](CONTRIBUTING.md),
[SECURITY.md](SECURITY.md), and [ROADMAP.md](ROADMAP.md). Source review dates are
tracked explicitly; passing their date check does not revalidate the web content.

## License

Apache License 2.0. See [LICENSE](LICENSE).
