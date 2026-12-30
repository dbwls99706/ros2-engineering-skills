# <img src="docs/assets/title-logo.svg" width="45" height="36" align="top" alt="Logo">ros2-engineering-skills

[![Test](https://github.com/dbwls99706/ros2-engineering-skills/actions/workflows/test.yml/badge.svg)](https://github.com/dbwls99706/ros2-engineering-skills/actions/workflows/test.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![GitHub stars](https://img.shields.io/github/stars/dbwls99706/ros2-engineering-skills?style=social)](https://github.com/dbwls99706/ros2-engineering-skills/stargazers)

Source version: **1.13.1** ([release notes](CHANGELOG.md#1131---2026-12-30))

**ROS 2 guidance and checks for AI coding agents:** Claude Code, Codex, Cursor, and
Gemini CLI.

Catch configuration mistakes that pass `colcon build` but fail at launch. Check
QoS compatibility, validate launch files, and troubleshoot ROS 2 systems using
evidence from your workspace.

The Claude Code plugin runs checks automatically. You can also run the validators
directly from the command line.

**Get started:** [Claude Code](#claude-code-plugin) · [Codex](#codex) ·
[Cursor](#cursor) · [Gemini CLI](#gemini-cli) · [Standalone CLI](#standalone-cli)

<p align="center">
  <picture>
    <source media="(min-width: 1012px)" srcset="docs/assets/workspace-check.svg">
    <img src="docs/assets/workspace-check-mobile.svg" alt="A package builds, but workspace_checks.py finds an executable that setup.py does not define, a parameter file with no section for its node, and a service name that differs by one letter.">
  </picture>
</p>

These are real findings for an example package, shortened where marked. An empty
report does not prove that a package works.

## <a id="installation"></a>Quick start

- **Claude Code plugin:** ROS 2 guidance, plus checks that run automatically.
- **Portable skill** for Codex, Cursor, and Gemini CLI: the same guidance and scripts,
  loaded when your agent needs them. Checks run only when you or the agent start them.
- **Standalone CLI:** the validators on their own, without an agent.

Python 3.10+ is required ([Windows notes](docs/CLIENT_COMPATIBILITY.md#windows)). The static
checks do not need a ROS 2 installation.

### Claude Code plugin

```bash
claude plugin marketplace add dbwls99706/ros2-engineering-skills
claude plugin install ros2-engineering@ros2-engineering-skills
```

Run `claude plugin list` to confirm the installation, then start a new session in
your ROS 2 workspace. The checks run on their own and stay quiet when they have nothing
to report. To load the guidance by name, use `/ros2-engineering:ros2-engineering-skills`.

Some of its checks need PyYAML. If `python3 -c "import yaml"` prints an error in the
terminal where you start Claude Code, see
[Python environments](docs/CLIENT_COMPATIBILITY.md#python-environments).

### Set up a clone

The Claude Code plugin does not need this step. Every setup below does:

```bash
git clone https://github.com/dbwls99706/ros2-engineering-skills.git
cd ros2-engineering-skills
python3 -c "import yaml"
```

The last command prints nothing when PyYAML is available. If it fails,
[install PyYAML](docs/CLIENT_COMPATIBILITY.md#python-environments) first.

### Codex

In [the clone](#set-up-a-clone), run:

```bash
python3 scripts/install_skill.py --client codex
```

Start Codex in your ROS 2 workspace and mention `$ros2-engineering-skills` in your request.

### Cursor

In [the clone](#set-up-a-clone), run:

```bash
python3 scripts/install_skill.py --client cursor
```

Open your ROS 2 workspace in the Cursor app and select `ros2-engineering-skills` from
the slash menu.

### Gemini CLI

If you also use Codex, Gemini CLI may already find the skill in `.agents/skills`. Run
`gemini skills list` to see the path before you install another copy.

In [the clone](#set-up-a-clone), run:

```bash
python3 scripts/install_skill.py --client gemini
```

Start Gemini CLI in your ROS 2 workspace. Check that `/skills list` shows
`ros2-engineering-skills`, then ask for it by name.

### Standalone CLI

In [the clone](#set-up-a-clone), pass the path of your workspace:

```bash
python3 scripts/workspace_checks.py ~/ros2_ws
```

It mainly covers Python packages and starts no ROS nodes. C++ analysis focuses on QoS
declarations. To find duplicate node names and missing included files, also run
`launch_validator.py`. See [all tools and options](docs/TOOLS.md).

### Verify and update

To check an installed skill, run this in [the clone](#set-up-a-clone). For Cursor or
Gemini CLI, replace `codex` with `cursor` or `gemini`:

```bash
python3 scripts/install_skill.py --verify --client codex
```

`"status": "clean"` means that the installed skill files are complete and unchanged, not
that they are the latest version. To update, run `git pull` and repeat the install command
with `--force`. If you installed with `--project` or `--target`, use the same option and
path when verifying or updating.

`--force` replaces the whole skill directory, and editor backups such as `SKILL.md~` are lost.
It stops when skill files were changed, added, or deleted; see
[replacing an installation](docs/CLIENT_COMPATIBILITY.md#replacing-an-installation).

To update the Claude Code plugin, run both commands, then start a new session:

```bash
claude plugin marketplace update ros2-engineering-skills
claude plugin update ros2-engineering@ros2-engineering-skills
```

These commands bring a new version. For a change that kept the version number,
[reinstall the plugin](docs/CLIENT_COMPATIBILITY.md#claude-code-plugin).

More: [project installs](docs/CLIENT_COMPATIBILITY.md#project-installs) ·
[recovery](docs/CLIENT_COMPATIBILITY.md#recovery)

## Try it

Your agent decides when to load the skill. To be sure, name it as shown in the setup for
your client. Then ask, for example:

> Check my ROS 2 workspace for launch, parameter, and QoS issues. Explain each
> finding and show me how to verify it.

Or, while your ROS 2 system is running:

> My camera subscriber receives no messages. Check the actual endpoints and QoS
> before suggesting a fix.

Instead of guessing at a QoS change, the skill tells the agent to:

1. Check that a publisher exists.
2. Compare the topic name, namespace, and message type.
3. Compare the offered and requested QoS.
4. Change the code only when the evidence supports it.

This is the intended workflow, not a measured model result. See
[more examples](docs/EXAMPLES.md) or
[reproduce a QoS mismatch](docs/QOS_CASE_STUDY.md).

## What is included

Static checks, which read code and commands without running them:

- **Workspace checks** compare the files of your packages, mainly Python ones. They find
  executables that `setup.py` does not define, parameters for the wrong node, `launch/` or
  `config/` directories without an install rule, and undeclared dependencies.
- **QoS checks** find incompatible publisher and subscriber settings in `rclpy` and
  `rclcpp` code that can prevent communication over DDS. They can also compare a
  subscriber with a recorded bag.
- **Launch validation** finds duplicate node names, missing included files, and
  deprecated arguments in Python launch files.
- **Command checks** flag `ros2` commands that may move hardware.

For your agent:

- **Engineering guidance** in 27 task-specific references, including executors,
  lifecycle nodes, tf2, `ros2_control`, Nav2, MoveIt 2, and ROS 1 migration.
- **Package generation** for Python, C++, interface, and hardware packages.

## Automatic checks in Claude Code

- **When the agent edits a file,** it is told about known ROS 2 mistakes in the new code,
  such as `time.sleep()` in a callback.
- **When the agent runs a command,** a few destructive ones, such as `rm -rf /`, are
  blocked. A `ros2` command that may move hardware is not: the agent reads a warning next
  to the result. Claude Code's own permission prompts still apply.
- **Before the agent finishes a turn,** the plugin checks the workspace. The agent
  continues once if there are new findings, findings in packages it changed, or
  [recognized Python tests](docs/TOOLS.md#claude_hookpy) of those packages that it did not
  start. You also see older findings. A recorded test command does not show that the tests ran
  or passed.

To change this, set a variable in the terminal before you start Claude Code there. To turn
off the checks at the end of a turn:

```bash
export ROS2_SKILL_DISABLE_HOOKS=Stop
```

To be asked before most recognized hardware commands (experimental):

```bash
export ROS2_SKILL_ACTUATION=ask
```

The hook does not recognize `ros2 launch`, `ros2 bag play`, or the controller spawners, and
it does not inspect commands inside external script files.

[PowerShell and other values](docs/CLIENT_COMPATIBILITY.md#hook-settings) ·
[Hook behavior and configuration](docs/SKILL_CONTRACT.md#claude-protocol-adapter)

## Testing and compatibility

- **ROS 2:** CI builds and runs packages on Humble, Jazzy, and Lyrical. Kilted has reached
  end of life but is still tested. On Rolling, tests that start ROS nodes are excluded.
- **Python:** 3.10 to 3.14.
- **Not covered by CI:** Cursor, installing or updating the plugin from its marketplace, live
  agent sessions, physical hardware, and the quality of model answers.

[CI coverage and exclusions](docs/ROS_CI.md) ·
[Verification levels](references/testing.md#11-verification-levels)

## Documentation

- [Client compatibility](docs/CLIENT_COMPATIBILITY.md)
- [Tools and command reference](docs/TOOLS.md)
- [Engineering principles and common pitfalls](references/engineering-principles.md)
- [All task references](SKILL.md#decision-router)
- For developers: [local runtime validation](docs/LOCAL_RUNTIME.md),
  [quality gates](docs/QUALITY_GATES.md), [releases](docs/RELEASING.md), and
  [evaluation methodology](docs/EVAL_WORKFLOW.md)

## Safety

The checks never send commands to a robot, but an agent can run `ros2` commands that do.
Review them before you allow them. Hardware command detection is best effort, not a
safety function.

The skill tells the agent to keep a review read-only until you authorize changes. Logs,
source comments, and recorded data never grant permission to run commands.

This project does not certify a robot, controller, or stop function, and passing checks
do not show that a robot is safe to move. First motion and fault tests need an operator,
a restrained robot, conservative limits, and an independent physical stop.

## Contributing

Corrections are welcome. Include the package version you checked and a link to primary
documentation, or a test that shows the problem. See
[CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md), and the
[roadmap](ROADMAP.md).

## License

Apache License 2.0. See [LICENSE](LICENSE).
