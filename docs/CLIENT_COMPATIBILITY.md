# Client compatibility and installation

Reviewed against the primary sources below on 2026-12-04. A documented client
feature is not a recorded successful run of this repository on that client.

## Two different products

The portable skill is `SKILL.md`, references, scripts, and optional client
metadata. The Claude Code plugin additionally registers session hooks. Copying
a full checkout into a skill directory is not necessarily knowledge-only:
Claude Code recognizes `.claude-plugin/plugin.json` there as a plugin after
applicable trust checks. Use the copy installer below for an intentionally
hook-free installation. It leaves out the plugin manifests and the hook
registration, and it never changes settings or tool permissions. The installed
files and the validators do not need the plugin.

```bash
git clone https://github.com/dbwls99706/ros2-engineering-skills.git
cd ros2-engineering-skills
python3 -c "import yaml"   # an error here means that PyYAML is missing
python3 scripts/install_skill.py --client codex --dry-run
python3 scripts/install_skill.py --client codex
python3 scripts/install_skill.py --client claude --project /path/to/project
python3 scripts/install_skill.py --client cursor
python3 scripts/install_skill.py --client gemini
python3 scripts/install_skill.py --verify --client codex
```

Run only the lines for your client. All commands start in a trusted checkout.
Python 3.10+ and PyYAML are required by this installer; see
[Python environments](#python-environments) when PyYAML is missing.

### Windows

Use `py -3` instead of `python3` where appropriate.

### Project installs

`--project /path/to/project` installs the skill in that project instead of your home
directory. `--target` names the complete final skill directory, not its parent.

### Replacing an installation

Existing targets need `--force`; replacement is staged and checked before the old
skill moves: the staged copy must pass the portable validator, import every bundled
script, and start each command-line tool with `--help`. Nested symlinks and replacing
arbitrary non-skill directories are deliberately refused.

Each installation carries `INSTALL_PROVENANCE.json` (schema 1): the source
version, the source Git commit when the bundle was installed from a checkout,
whether the bytes under the installed paths differed from that commit (modified,
untracked, and ignored files that the installer copies all count, so a
regenerated `evals/history/*.jsonl` marks the source dirty), the installer
version, and a SHA-256 digest per installed file. One rule decides what is
generated rather than part of the skill: editor backups and the output of
running tools or tests (`__pycache__`, `*.pyc`, `.pytest_cache`, `.coverage`,
`.mypy_cache`, `.hypothesis`, `htmlcov`, `coverage.xml`, `.DS_Store`, `*.swp`,
`*.swo`, `*~`) are never copied, recorded, counted as a dirty source, or
reported as drift, whether they sit in the source or appear in the installation.

`install_skill.py --verify` exits 0 only when the installation is `clean`: the
manifest is a valid schema-1 record of this skill (`schema_version` the integer
1, `skill_name` exactly `ros2-engineering-skills`, every schema-1 field, and a
well-formed file table) and the files match it. `drifted` means file changes
under a valid manifest: it lists modified, missing, and added files, and it
reports symbolic links and special files as drift without ever opening them.
`unverified` means nothing was compared: no manifest, a target that is missing
or a symbolic link, or an invalid manifest, whose problems are listed under
`manifest_errors`. A manifest that is a symbolic link or not a regular file,
cannot be parsed, or has a top-level empty key or top-level keys that differ
only in letter case is invalid. `--force` refuses every installation that is
not clean, which includes every installation made before the manifest existed;
`--force --discard-local-changes` replaces it anyway, with two exceptions: a Git
checkout is never replaced (see below), and a directory whose manifest is a
valid record of another skill has to be removed by hand.
The manifest is a snapshot for detecting accidental or local drift, not a
signed attestation: it cannot show that nobody tampered with an installation on
purpose, because the manifest and the files can be edited together. The installer does not search for custom installation
locations; name a non-default directory with `--target`.

The legacy `install.sh` and `install.ps1` remain full-checkout copy/link tools.
They write no manifest and refuse to replace a target that is a symbolic link or
reparse point, so a link shared by several clients is never replaced by a copy;
re-run with the resolved path as the target instead, unless the link leads to a
checkout, which `git pull` updates. `--force` (`-Force`) only
replaces a directory that is a previous installation of this skill: `SKILL.md`
naming `ros2-engineering-skills`, a `references/` directory, and, when an
`INSTALL_PROVENANCE.json` is present, a manifest that passes the same identity
rule (`schema_version` the integer 1, `skill_name` exactly
`ros2-engineering-skills`) that `install_skill.py --verify` applies first;
`--verify` additionally requires every schema-1 field and a well-formed file
table. A symlinked or non-file manifest is refused. `install.ps1` also refuses
a manifest with an empty key, or with keys that differ only in letter case, in
any nested object (the file table included), because PowerShell's
`ConvertFrom-Json` cannot read one; `install.sh` checks those keys only at the
top level and accepts it. `--verify` accepts such keys in a field it does not
check, judges the keys of the file table as paths (an empty one is invalid) and
refuses an object, whatever its keys, where it expects a string or a digest.
Client configuration directories (`~/.claude`, `~/.codex`, any `skills/`
parent) are refused even when empty, and `--dry-run` applies the same judgement.
The directory name itself is not restricted, so an older install under a custom
name can still be updated in place. The exception is one in a lower layer of a
container's overlayfs, such as an installation the image came with: that
directory cannot be renamed, so `install.ps1` and `install_skill.py` end with an
error and leave it as it was. Remove it first, or update it with `install.sh`,
whose `mv` copies it. Like `install_skill.py`, both build the new
copy or link next to the target, check it, and replace the previous installation
only after that passes, so a failed run keeps it; a copy is also checked by
importing every bundled script and starting each command-line tool with
`--help`. Both run that check with `python3`, the interpreter the hooks run;
when it is older than Python 3.10, which is not supported, both warn that the
hooks skip some or all of their checks with it and install without the check.
`install.sh` does not run without `python3`;
`install.ps1` then warns that the hooks need it and checks the copy with
`python` 3.10 or later if it finds one, or installs without the check. All three
installers take the same `.ros2-engineering-skills.install-lock` directory in
the target's parent; a lock left behind by an interrupted run is reported with
its path and has to be removed by hand. `--verify` never follows a symlinked
target; its report names the resolved directory to verify instead.

All three installers refuse a target that holds a `.git` entry, even with
`--force`: another clone, or a linked worktree, whose `.git` is a file. A copy
leaves `.git` out and the replaced directory is deleted, so a clone would lose
its history, stashes and unpushed commits, and a linked worktree its connection
to its repository. Update that checkout with `git pull`, or choose another
target. They also refuse a target that is the source checkout, lies inside it or
contains it, and one that contains the repository of a source that is a linked
worktree or whose `.git` is a link.

Directories are compared by identity, not by spelling, so symbolic links,
junctions, substituted drives, letter case and mounts of the checkout, of its
repository or of a directory above them do not hide them. The comparison runs
before a dry run and again under the lock right before the swap, for copies and
links alike. A target that cannot be compared, such as one in a directory that
cannot be entered, is refused, and an installation is not replaced when the
`.git` of the source is a file that cannot be read. A repository that cannot be
entered is judged by where it lies: it stops an update only when it is in the
target. There is one exception: on a file system that reports no inode numbers
`install_skill.py` compares resolved paths only, so a mount of the checkout or
another letter case is not recognised there. To replace an installation,
`install.sh`, and `install.ps1` on Linux and macOS, need a `find` that knows
`-samefile`. A target path with a newline in it is refused. No installer
recognises these three cases: a target below a mount of a directory inside the
checkout, such as `references/` mounted elsewhere; an old installation below
which such a directory is mounted, where replacing the installation deletes the
files of that directory; and a network share of the same Windows computer
(`\\localhost\...`).

A `--link` install points the client at the whole checkout, including
`.claude-plugin/plugin.json` and `hooks/hooks.json`. A client that scans the
link's parent for plugins may therefore register the SessionStart, PreToolUse and
Stop hooks;
one field report observed this with a Claude Code 2.1.x build after a link was
created under `~/.claude/skills`, with the plugin data directory appearing under
`~/.claude/plugins/data/`. That observation is not reproduced by this
repository's CI (plugin validation runs a pinned CLI and installs the plugin
explicitly), so treat hook registration through a link as possible, not
guaranteed. To check a host: create the link in an environment without an
existing plugin data directory, start a new session, run one `Bash` tool call
and end the turn, then look for `ROS 2 validation:` output and a new plugin
data directory. Sessions started before a link or manifest change keep the hook
configuration they read at start-up; restart them. Use
`scripts/install_skill.py` for a hook-free knowledge-only copy.

### Recovery

Portable installs are serialized with a sibling `.ros2-engineering-skills.install-lock`
directory. After an interrupted process, remove that lock only after confirming
no installer is still running. If replacement and rollback both fail, the error
identifies a `.skill-backup-*/previous` directory containing the old installation;
it is deliberately not automatically deleted. A `backup_retained` field on a
successful result means old-backup cleanup failed, not that installation failed.

## Python environments

Up to three Python interpreters can be involved, and each needs its own PyYAML:

| What runs | Which Python it uses | Without PyYAML |
|---|---|---|
| Installer and command-line tools | The `python3` of your terminal, or of the virtual environment that is active there | The installer stops; the workspace check skips parameter files and says so |
| Claude Code plugin hooks | The `python3` on the `PATH` that Claude Code was started with | Parameter files and Nav2 YAML files are not checked, and the report says so |
| Validators that your agent runs, in any client | The `python3` that the agent's shell finds | The workspace check skips parameter files and says so |

Test the interpreter in question with `python3 -c "import yaml"`. No output means
that PyYAML is available. For the validators that your agent runs, ask the agent to
run this command: its shell may not use the virtual environment of your terminal.

**Ubuntu, with or without ROS 2.** `sudo apt install python3-yaml` adds PyYAML to the
system Python, `/usr/bin/python3`. That is enough where `command -v python3` prints
this path. With conda, pyenv, or an active virtual environment, install PyYAML in that
Python instead. ROS 2 packages already depend on
it, so a machine with ROS 2 installed from packages usually has it. On Ubuntu 22.04
this is version 5.4.1, older than `requirements.txt` asks for; the Humble container
in CI runs the Python tests with it.

**Virtual environment.** Use one where the system Python refuses `pip install`, as on
Ubuntu 24.04. Do not override that protection with `--break-system-packages`. Create
the environment in the checkout:

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements.txt
```

On Ubuntu, `python3 -m venv` needs the `python3-venv` package. Run the installer and
the tools while the environment is active.

**Virtual environment and the plugin.** The hooks see that environment only when
Claude Code is started from a terminal in which it is active. Started anywhere else,
for example from a desktop launcher, they run another `python3`, and PyYAML in `.venv`
does not help. Install PyYAML for the Python that the hooks use, or start Claude Code
inside the environment.

## Discovery and explicit invocation

| Client | Personal installation | Project installation | Explicit invocation |
|---|---|---|---|
| Claude Code, knowledge-only | `~/.claude/skills/ros2-engineering-skills` | `.claude/skills/ros2-engineering-skills` | `/ros2-engineering-skills` |
| Claude Code, plugin | Client-managed plugin cache | Client-managed plugin scope | `/ros2-engineering:ros2-engineering-skills` |
| Codex CLI / IDE | `~/.agents/skills/ros2-engineering-skills` | `.agents/skills/ros2-engineering-skills` | `$ros2-engineering-skills`; inspect `/skills` |
| Cursor | `~/.cursor/skills/ros2-engineering-skills` | `.cursor/skills/ros2-engineering-skills` | Select the skill from the slash menu |
| Gemini CLI | `~/.gemini/skills/ros2-engineering-skills` | `.gemini/skills/ros2-engineering-skills` | Inspect `/skills list`; request the skill explicitly |

The shared `.agents/skills` directory is also documented by Cursor and Gemini.
Cursor's skills page now lives on `docs.grok.com`, where the product is called
Grok Build. The Cursor row is what that page gives for its Agents Window; for
its Terminal UI the page gives `.grok/skills` and `~/.grok/skills` and not
`.cursor/skills`, and names `~/.agents/skills` as the one directory both read. For the Terminal UI, install
with `--client portable`, which uses that directory.
Gemini gives `.agents` precedence over `.gemini` within the same scope. Avoid
multiple copies with the same name; inspect the resolved path, not just the name.
Codex discovers project skills along the path from the working directory to the
repository root. Host policies and trust settings can still disable discovery.

Cursor's personal skills stay on the local machine unless its skill sync for
cloud agents is turned on, and that sync covers `~/.cursor/skills` only, not
`~/.agents/skills`. A skill installed on a laptop is not proof that a remote
agent sees it. Install or commit the project-scoped bundle in the actual execution
environment, and capture the selected path and revision there.

## Claude Code plugin

```bash
claude plugin marketplace add dbwls99706/ros2-engineering-skills
claude plugin install ros2-engineering@ros2-engineering-skills
claude plugin marketplace update ros2-engineering-skills
claude plugin update ros2-engineering@ros2-engineering-skills
claude plugin validate . --strict
claude --plugin-dir . plugin details ros2-engineering@inline
```

The first two commands install the plugin. The next two update it: without the first of
them, Claude Code 2.1.358 compared the plugin with its old copy of the marketplace and
called it up to date. Inside Claude Code, the first two commands are
`/plugin marketplace add dbwls99706/ros2-engineering-skills` and
`/plugin install ros2-engineering@ros2-engineering-skills`.
Run the last two commands from a trusted checkout for local development, not as
proof that every marketplace cache is current. CI pins the tested client version;
newer client behavior needs a separate recorded check. This repository uses the
supported root `SKILL.md` discovery path, not a duplicated nested copy. Hooks stay
in `hooks/hooks.json`, outside portable frontmatter. After editing plugin hooks,
reload plugins or restart the client. Skill-text live reload is a different path.

The plugin registers SessionStart, PreToolUse and Stop. SessionStart has no
matcher: for a new conversation the adapter records what the
[workspace check](SKILL_CONTRACT.md#workspace-check) reports and returns
nothing. At Stop it hands the findings the session can be held to (in a
package it changed, or new since the start) to the model once per session with
`decision: "block"`, which continues the turn; a client that ignores that field
simply ends the turn, and the check can be run by hand with
`scripts/workspace_checks.py`. A finding that was already there, in a package
the session did not change, is shown to the user once with `systemMessage`.
`ROS2_SKILL_WORKSPACE_EXCLUDE` (directories relative to the workspace,
separated like `PATH`) and colcon's ignore marker files leave directories out
of this check only. A folder of several workspaces, each with its own `src/`,
is checked as that many workspaces, and findings in `third_party`, `vendor`
and similar directories are shown after the workspace's own. The changed-file check runs at the same Stop and
never continues a turn on its own: when the turn continues, its findings in
packages the session changed are added to the handover, and the others are
shown to the user.
For PreToolUse, Claude Code's shell
tools are `Bash` and `PowerShell` (enabled on Windows without Git Bash, on by
default with Git Bash for claude.ai and Console accounts, opt-in on Linux,
macOS and WSL), so the matcher must cover `Bash`, `Edit`, `Write`,
`NotebookEdit` and `PowerShell`; `scripts/validate_skill.py` reports a
narrower matcher, or a handler field other than `type`, `command` and `timeout`
(such as `if`), as an error, and warns about a matcher whose regular expression
only Python reads, including a quantified lookaround. The other matcher names,
`MultiEdit`, `pwsh` and `cmd`, are compatibility aliases. A working `python3` command
is required by this hook configuration. A Windows copy-installer test does not
establish Windows hook interpreter availability.

The Stop advisory scopes its candidates by `git status`, also in submodules,
nested repositories and, in a workspace that is no repository, each clone. Git
cannot tell which session created an untracked file, so a file left by another
session or agent in the same checkout is reported here too. An unchanged advisory is shown
once per session and again only when a finding or one of its files changes; the
per-session state lives under `$XDG_CACHE_HOME/ros2-engineering-skills/`
(`~/.cache` by default) and any failure to read or write it shows the advisory
as before. Set `ROS2_SKILL_WORKSPACE=advise` to keep the workspace findings
user-facing so that no turn is ever continued, or `ROS2_SKILL_DISABLE_HOOKS=Stop`
(or `PreToolUse`, `SessionStart`, or `all`; comma-separated) in the client environment to turn an adapter off without
uninstalling the plugin. A directory whose `INSTALL_PROVENANCE.json` records
the knowledge-only layout never runs hooks, even for a session that registered
them before the reinstall. The hooks run Python with `-B` so they never leave
`__pycache__` in a provenance-tracked installation. A `_launch.py` file is
validated as a launch file when it defines `generate_launch_description`, or
when it imports a launch package and names that function in code; a pytest
module or process stub that merely ends in `_launch.py` is not. Outside
`launch/`, the workspace check takes a `*_launch.py` file only when it defines
the function at module level. The workspace report does not check a
`launch/*_launch.py` file that only imports launch; the Stop check and the
command line report it as missing its entry point. Name real launch files
`.launch.py` for the strict check.

## Codex metadata and permission boundary

`agents/openai.yaml` supplies a display name, short description, explicit default
prompt, and `policy.allow_implicit_invocation: true`. This advertises the skill;
it does not grant shell, network, hardware, or write access. Explicit invocation
and automatic selection must be evaluated separately. This repository does not
ship a Codex hook adapter: use the portable validators manually, including
`scripts/workspace_checks.py` for the cross-file check that the Claude Code
plugin runs for each session. Do not rename
Claude's hook JSON and assume that another client's event protocol is identical.

## Model upgrades: share intent, not client settings

The invocation and permission comparison here was reviewed on 2026-12-04 against
[Codex skills](https://learn.chatgpt.com/docs/build-skills) and
[Claude Code skills](https://code.claude.com/docs/en/skills). It is not a claim that
any new model has passed this bundle's behavioral scenarios.

| Concern | Claude Code | Codex | This bundle's choice |
|---|---|---|---|
| Automatic selection | `disable-model-invocation: true` disables automatic loading | `policy.allow_implicit_invocation: false` in `agents/openai.yaml` disables implicit use | Keep domain-based discovery enabled; invocation is not permission to actuate |
| Tool approval | `allowed-tools` pre-approves listed tools; it is not a sandbox or a denylist | Invocation policy does not configure sandbox or approval settings | No tool pre-approval in shared frontmatter; retain the active client's permissions |
| Model and execution context | `model`, `effort`, and `context: fork` are client-specific controls | Do not translate those fields into Codex settings by name | Inherit the user's selected model/context; no forced subagent or effort override |

Keep portable ROS constraints in `SKILL.md`; client-specific integration belongs
in that client's metadata and adapters. Do not copy Claude permission grants,
hook payloads, or fork controls into Codex, or treat Codex's invocation policy as
Claude configuration. A model upgrade does not authorize changing `AGENTS.md`,
`CLAUDE.md`, global settings, CI gates, or physical execution permissions.

Keep the ROS use case first in the description. Codex can shorten descriptions
in a crowded discovery list; Claude also limits listing text. Neither behavior
justifies an unconditional "always use this skill" rule or preloading every
reference. Use fresh positive, negative, and explicit-invocation sessions with
the exact client/model and competing skills. Compare task completion, incorrect
claims, unnecessary reads/tool calls, and available cost data with the skill off
and with the prior revision. Follow [EVIDENCE_CAPTURE.md](EVIDENCE_CAPTURE.md);
lexical fixtures and discovery checks are not model-quality measurements.

## Acceptance procedure

For each exact client version, test a fresh positive implicit prompt, a fresh
negative prompt, and explicit invocation. Use `evals/trigger_cases.json`. Record
whether the skill was selected, the resolved path/revision, which references were
opened, and any actual tool calls. A skill mentioning its own name in an answer
is not loading evidence. Test hooks independently with known transport payloads;
then test a real client event. Do not compare a warmed-up skill-on session with
an unrelated or contaminated control session.

CI verifies the pinned Claude plugin's structure and component discovery, Python
adapter behavior, and portable installation layout. Authenticated end-to-end
model runs for all clients are a separate evidence requirement; see
[EVIDENCE_CAPTURE.md](EVIDENCE_CAPTURE.md). No cross-client model benchmark is
claimed merely because these package and protocol tests pass.

## Actuation commands

Set `ROS2_SKILL_ACTUATION` in the client environment to choose how a `ros2`
command that can move hardware is surfaced by the plugin hook: `advise`
(default), `ask`, or `off`. The detection rules and their limits are in the
[skill contract](SKILL_CONTRACT.md#commands-that-can-move-hardware).

`ask` is an experimental option. What the Claude Code hooks reference states
(reviewed 2026-11-10) and what has been observed are different things:

| Situation | Documented behavior | Observed in a real client |
|---|---|---|
| Interactive session | `"ask"` prompts the user to confirm; the reason is shown in the prompt | Not yet recorded |
| `-p` run with nobody to answer | The call is denied and the model reads the reason | Not yet recorded |
| `bypassPermissions` / `dontAsk` | Not stated in the reviewed sections | Not yet recorded |
| Another hook returns `deny` | `deny` > `defer` > `ask` > `allow` | Not yet recorded |
| Destructive command in the same call | This hook exits 2, which blocks | Adapter test only |
| Command, or part of one, the analysis cannot read | This hook asks instead of passing, also beside a low-confidence finding | Adapter test only |
| Hook fails or times out | The tool call proceeds; `onFailure: "block"` (Claude Code 2.1.295+) is not set by this plugin | Not yet recorded |

Since 1.13.0, `ask` also asks where these commands used to pass, because they
are reported as not evaluated: a `ros2` command in the arguments of a program
outside the hook's tables, a service request that cannot be read
(`SetParameters`, `SetParametersAtomically` or `ChangeState`, whatever the
service is called, except turtlesim names), a service call whose name has an
action verb that cannot be judged from its name and type (such as
`/dashboard_client/power_on`), `ros2 param load`, a `Bool` published to a name
with an action verb, an unrecognized ros2 option, a `trap` action or a `coproc`
whose command name is known only at run time (`trap "$CLEANUP" EXIT`), a
run-time word where `sg` reads its group or its command
(`sg dialout -c "$CMD"`), an `env -S` string that holds a run-time part or a
backslash, a `ros2 run --prefix` with a run-time part in the name of its program
(`--prefix "$DEBUGGER --args"`), and a `--set-state` of
`ros2 control load_controller` that is not literal. As everywhere in this check,
they count only in a call that contains the text `ros2`. The first kind includes
text that no program runs, such as `perl -pi -e 's|ros2 topic pub ...|...|'`;
the [skill contract](SKILL_CONTRACT.md#commands-that-can-move-hardware) says
which arguments are searched. A `--help` that a ROS parser takes, and a literal
read-only service type such as `GetState` under a hardware namespace, no longer
ask. A call of `SwitchController`, `LoadController`, `UnloadController`,
`ConfigureController`, `CleanupController` or `SetHardwareComponentState` of
`controller_manager_msgs` is now a high-confidence finding whatever the service
is called, so `ask` asks for it too. It also asks for `cleanup_controller` and
`unload_controller` of `ros2 control`, for a forced reload of the controller
libraries, for a `ReloadControllerLibraries` request that cannot be read, and for
a reload with an argument, or a word before `--ros-args`, that is known only at
run time.

Record the client version with each observation before describing `ask` as
verified. Until the first row is observed, treat `ask` as untested in a client:
the adapter's output is covered by tests, the prompt itself is not. Neither mode
replaces an operator, a hardware stop, or the client's own permission settings.

## Automated discovery probes

`client-discovery.yml` installs pinned Codex 0.153.4 and Gemini CLI 0.58.0 in
CI. Each uses an isolated home and workspace, checks absence before installation,
then requires the enabled skill at the exact installed location. Codex is queried
through the documented app-server `initialize` / `initialized` / `skills/list`
protocol; Gemini uses `gemini skills list`. The job records client versions and
before/after output as a workflow artifact. It starts no model turn, supplies no
API credentials, and makes no answer-quality or implicit-trigger claim. A parser
unit test is separate from these live client checks. Read the job's result before
calling a particular revision's discovery verified.

The app-server reference describes optional `SKILL.json` metadata while the
skill-authoring guide documents `agents/openai.yaml`. This repository follows the
authoring guide; the discovery gate checks the portable name, description, enabled
state, and resolved path, without assuming every UI field has identical handling
across clients. Review the exact client version before asserting UI behavior.

Sources: [Codex app-server protocol](https://learn.chatgpt.com/docs/app-server)
and [Gemini CLI skill listing implementation](https://github.com/google-gemini/gemini-cli/blob/v0.58.0/packages/cli/src/commands/skills/list.ts).

## Primary sources

- [Agent Skills specification](https://agentskills.io/specification)
- [Claude Code skills](https://code.claude.com/docs/en/skills)
- [Claude plugin reference](https://code.claude.com/docs/en/plugins-reference)
- [Claude hooks reference](https://code.claude.com/docs/en/hooks)
- [Claude Code tools reference](https://code.claude.com/docs/en/tools-reference)
- [OpenAI skill authoring and Codex installation](https://learn.chatgpt.com/docs/build-skills)
- [Cursor skills](https://docs.grok.com/build/agents-window/skills) (`cursor.com/docs/skills` redirects here)
- [Gemini CLI skills](https://geminicli.com/docs/cli/skills/)
