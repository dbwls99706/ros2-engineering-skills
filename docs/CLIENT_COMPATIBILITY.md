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

Python 3.10+ and PyYAML are required by this installer. Clone the repository and test for
PyYAML. If the last command prints an error, see [Python environments](#python-environments):

```bash
git clone https://github.com/dbwls99706/ros2-engineering-skills.git
cd ros2-engineering-skills
python3 -c "import yaml"
```

Run the next commands in this clone, and only when you trust its contents. They use Codex as
the example. For another client, replace `codex` with `cursor`, `gemini`, or `claude`.

To see where the skill would go and whether its files are complete, without writing anything there:

```bash
python3 scripts/install_skill.py --client codex --dry-run
```

To install it in your home directory:

```bash
python3 scripts/install_skill.py --client codex
```

To check the installed files:

```bash
python3 scripts/install_skill.py --verify --client codex
```

### Windows

Use `py -3` instead of `python3`, or `python` in an active virtual environment.
[Python environments](#python-environments) has the commands for PowerShell and what the hooks
of the Claude Code plugin need. Without Git Bash, a hook that fails can also
[block tool calls](#when-a-hook-fails).

### Project installs

The installer works on one directory at a time:

- Without `--project` or `--target`: the personal installation in your home directory.
- With `--project /path/to/project`: the installation in that project.
- With `--target`: the directory you name. It is the complete final skill directory, not
  its parent. To install there, its name must be `ros2-engineering-skills`, and it must be
  separate from the source checkout: not the checkout, inside it, or above it.

`--project` and `--target` cannot be combined. Use the same option and path again to verify:

```bash
python3 scripts/install_skill.py --verify --client codex --project /path/to/project
```

and to update:

```bash
python3 scripts/install_skill.py --client codex --project /path/to/project --force
```

Without the option, the command uses your personal installation. `--verify` can then report
`clean` although the project copy is old or changed, and `--force` updates or creates the
personal copy and leaves the project copy as it is. `target` in the output names the
directory that was used.

### Replacing an installation

Existing targets need `--force`; replacement is staged and checked before the old
skill moves: the staged copy must pass the portable validator, import every bundled
script, and start each command-line tool with `--help`. Nested symlinks and replacing
arbitrary non-skill directories are deliberately refused.

`--dry-run` makes the same checks of the source and the target, and runs the validator on a copy in
the temporary directory of the system, which it deletes again. An error in the metadata or a file
that `SKILL.md` names and the installation would not have therefore ends it with exit 1, as it ends
an installation. It does not start the scripts, take the installer lock, or test whether the target
can be written, so a successful dry run does not show that the installation will succeed.

Each installation carries `INSTALL_PROVENANCE.json` (schema 1): the source
version, what Git reported about the source, the installer version, and a SHA-256
digest per installed file.

The Git fields are hints, not proof of origin:

- `source_commit` is the `HEAD` of the Git repository that the source directory lies in. For an
  unpacked archive or a vendored copy inside another repository, that is a commit of the other
  repository. Outside Git, both fields are `null`.
- `source_dirty` is `true` when Git reports a change in the files that the installer copies.
  Modified, deleted, renamed, untracked, and ignored files count, so a regenerated
  `evals/history/*.jsonl` marks the source dirty and is installed. It is `null` when Git named the
  commit but not the changes. `false` does not prove that the installed files equal that commit: a
  file marked `skip-worktree` or `assume-unchanged` is missed, and so is a difference that Git's own
  conversion makes, such as line endings with `core.autocrlf`.
- `--verify` compares the installation with its own manifest and with nothing else. `clean`
  confirms neither field, nor that the files are an official release.

One rule decides what is generated rather than part of the skill: editor backups and the output of
running tools or tests (`__pycache__`, `*.pyc`, `.pytest_cache`, `.coverage`,
`.mypy_cache`, `.hypothesis`, `htmlcov`, `coverage.xml`, `.DS_Store`, `*.swp`,
`*.swo`, `*~`) are never copied, recorded, counted as a dirty source, or
reported as drift, whether they sit in the source or appear in the installation.
Symbolic links are the exception. The installer refuses a source that has one anywhere in the
files and directories it installs, also under an excluded name or inside `__pycache__`. In an
installation, a link is drift under any name, `notes~` and `test.swp` included, unless it lies
inside an excluded directory such as `__pycache__`, which is not searched.

What `install_skill.py --force` does with an installation depends on what `--verify` finds
there:

- **Skill files that were changed, added, or deleted, and symbolic links,** are drift.
  `--force` stops; `--force --discard-local-changes` replaces the directory, and the changes are
  lost.
- **Editor backups and generated files** from the list above are not drift. The
  installation is `clean`, and a completed replacement removes them.

Move notes, backups, and evaluation history that you want to keep out of the skill directory
first. Git ignores `evals/history/*.jsonl`, but the installer does not: a file that is added or
changed there after the installation is drift. Since `eval_runner.py` 1.3.0, `--parity` writes no
history into a copy that has an install record. To go on with a history from an earlier version,
move its files out and name their new directory with `--history-dir`.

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
not clean, which includes every installation made before the manifest existed.

`--discard-local-changes` overrides only this check. The other safeguards still apply, and the
installer refuses to replace:

- a directory without `SKILL.md`, which is no longer recognized as a skill installation;
- a target that is itself a symbolic link (a link inside the installation is only drift);
- a target that holds a `.git` entry (see below);
- a directory whose manifest is a valid record of another skill.

See [Recovery](#recovery) for a directory that cannot be replaced.

The manifest is a snapshot for detecting accidental or local drift, not a
signed attestation: it cannot show that nobody tampered with an installation on
purpose, because the manifest and the files can be edited together. The installer does not search for custom installation
locations; name a non-default directory with `--target`.

The legacy `install.sh` and `install.ps1` remain full-checkout copy/link tools. They write
no provenance manifest and refuse to replace a target that is a symbolic link or reparse point,
so a link shared by several clients is never replaced by a copy; re-run with the resolved path as
the target instead, unless the link leads to a checkout, which `git pull` updates. Their
`--force` (`-Force`) replaces an installation also when it holds local changes, and then keeps
the previous one; see [local changes](#local-changes-and-the-legacy-installers). It only replaces
a directory that is a previous installation of this skill: `SKILL.md` naming `ros2-engineering-skills`, a
`references/` directory, and, when an `INSTALL_PROVENANCE.json` is present, a manifest that
passes the same identity rule (`schema_version` the integer 1, `skill_name` exactly
`ros2-engineering-skills`) that `install_skill.py --verify` applies first; `--verify`
additionally requires every schema-1 field and a well-formed file table. A symlinked or
non-file manifest is refused. `install.ps1` also refuses a manifest with an empty key, or
with keys that differ only in letter case, in any nested object (the file table included),
because PowerShell's `ConvertFrom-Json` cannot read one; `install.sh` checks those keys only
at the top level and accepts it. `--verify` accepts such keys in a field it does not check,
judges the keys of the file table as paths (an empty one is invalid) and refuses an object,
whatever its keys, where it expects a string or a digest. Client configuration directories
(`~/.claude`, `~/.codex`, any `skills/` parent) are refused even when empty, and `--dry-run`
applies the same judgement. The directory name itself is not restricted, so an older install
under a custom name can still be updated in place. The exception is one in a lower layer of
a container's overlayfs, such as an installation the image came with: that directory cannot
be renamed, so `install.ps1` and `install_skill.py` end with an error and leave it as it
was. Remove it first, or update it with `install.sh`, whose `mv` copies it. Like
`install_skill.py`, both build the new copy or link next to the target, check it, and
replace the previous installation only after that passes, so a failed run keeps it; a copy
is also checked by importing every bundled script and starting each command-line tool with
`--help`. Both run that check with `python3`, the interpreter the hooks run; when it is
older than Python 3.10, which is not supported, both warn that the hooks skip some or all of
their checks with it and install without the check. `install.sh` does not run without
`python3`; `install.ps1` then warns that the hooks need it and checks the copy with `python`
3.10 or later if it finds one, or installs without the check. All three installers take the
same `.ros2-engineering-skills.install-lock` directory in the target's parent; a lock left
behind by an interrupted run is reported with its path and has to be removed by hand.
`--verify` never follows a symlinked target; its report names the resolved directory to
verify instead.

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
which such a directory is mounted, where deleting the installation deletes the
files of that directory (`install.sh` and `install.ps1` take them for added files
and keep the installation, unless `--discard-local-changes` is given); and a network share of the same Windows computer
(`\\localhost\...`).

#### Local changes and the legacy installers

`install.sh --force` and `install.ps1 -Force` end with exit code 0 also when the installation they
replaced held local changes, so scripts that update with them go on working. What happens to the
previous installation is decided after the new one is in place:

- **Every file in it is accounted for:** it is deleted. The installers write what they copied to
  `LEGACY_INSTALL.json` in the copy (since 1.14.0). A file counts as accounted for when it is still as
  recorded there, or in the `INSTALL_PROVENANCE.json` of a copy from `install_skill.py`, or when the new
  copy has the same file.
- **A file, link, or special file was changed or added,** editor backups and swap files (`*~`,
  `*.swp`, `*.swo`) included: the whole previous installation is kept, and a warning names its path and
  the first of these files.
- **It cannot be told:** it is kept too. This is so when a file cannot be read, when no Python 3.10 or
  later runs, and once for each copy that 1.13.1 or earlier made, because it has no record.

`--discard-local-changes` (`-DiscardLocalChanges`), only together with `--force`, deletes it in each case.
`--dry-run` prints what would happen in its `previous=` line and changes nothing. Caches and coverage
output from the list above are not looked at, nor are empty directories and file permissions; a file
that you deleted leaves nothing to keep.

The backup is a directory `.ros2-engineering-skills-backup-*` above the `skills/` directory of the
target, such as in `~/.claude`, so that clients do not find a second copy of the skill. It is moved
there only by renaming. When that is not possible, for example because `skills/` is a mounted volume or
the directory above it is not writable, it stays next to the target as `.skill-backup-*/previous`, and
a second warning says so. Take over what you need, then delete the backup: no installer does that.

A copy from `install_skill.py` has no hooks, but a legacy copy is the whole checkout with
`.claude-plugin/` and `hooks/`. Both installers warn when they replace the first by the second. A copy
that is put into a `.claude/skills` directory gets the note that a client may register its hooks, as a
link does.

A `--link` install points the client at the whole checkout, including
`.claude-plugin/plugin.json` and `hooks/hooks.json`. A client that scans the
link's parent for plugins may therefore register the SessionStart, PreToolUse and
Stop hooks;
one field report observed this with a Claude Code 2.1.x build after a link was
created under `~/.claude/skills`, with the plugin data directory appearing under
`~/.claude/plugins/data/`. That observation is not reproduced by this
repository's CI (its plugin job loads the checkout with `--plugin-dir` and starts no
session), so treat hook registration through a link as possible, not
guaranteed. To check a host: create the link in an environment without an
existing plugin data directory, start a new session, run one `Bash` tool call
and end the turn, then look for `ROS 2 validation:` output and a new plugin
data directory. Sessions started before a link or manifest change keep the hook
configuration they read at start-up; restart them. Use
`scripts/install_skill.py` for a hook-free knowledge-only copy.

### Recovery

Portable installs are serialized with a sibling `.ros2-engineering-skills.install-lock`
directory. After an interrupted process, remove that lock only after confirming no
installer is still running. If replacement and rollback both fail, the error identifies
a `.skill-backup-*/previous` directory containing the old installation; it is
deliberately not automatically deleted. The same holds for a run of `install.sh` or
`install.ps1` that is interrupted before it has decided about the previous installation:
the message names where it is. A process that was killed says nothing, and neither does
PowerShell when it is terminated; look for such a directory, and for
`.ros2-engineering-skills-backup-*` next to the `skills` directory, before you remove
the lock. A `backup_retained` field on a successful result means old-backup cleanup
failed, not that installation failed.

If an installation is too damaged to replace, for example without its `SKILL.md`, look at
what is in the directory and back up what you need. Then move it out of the installation
path and install a fresh copy. For a Git checkout, use `git pull` instead.

## Python environments

Up to three Python interpreters can be involved, and each needs its own PyYAML:

| What runs | Which Python it uses | Without PyYAML |
|---|---|---|
| Installer | The `python3` of your terminal, or of the virtual environment that is active there | An installation or update stops |
| Command-line tools | The same | The workspace check skips parameter files and says so |
| Claude Code plugin hooks | The `python3` on the `PATH` that Claude Code was started with | Parameter files, Nav2 YAML files, and some service requests are not checked, and the report says so |
| Validators that your agent runs, in any client | The `python3` that the agent's shell finds | The workspace check skips parameter files and says so |

The installer's `--verify` and `--dry-run` work without PyYAML. The dry run then cannot read the
metadata of the skill: it reports `"metadata_checked": false` and leaves out the validator.
[Replacing an installation](#replacing-an-installation) says what no dry run checks.
`rosbag2_qos_checker.py` and `validate_skill.py` stop with an error and exit with 1.

The service requests are the ones whose content decides whether a call can move hardware:
`SetParameters`, `SetParametersAtomically`, `ChangeState`, and
`ReloadControllerLibraries`.

When the check has to read such a request and PyYAML is missing, it reports the request as not
evaluated, whether it is harmless or not. `advise` then adds a note, `ask` asks you, and `off`
stays silent. The manual check lists it in `checks_skipped` and never asks. What is decided
without the request stays the same: a service name or type that is enough for a finding, such as
`/robot/enable`, the exempt turtlesim names such as `/turtle1/...`, and a call without a request.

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
Ubuntu 24.04. Do not override that protection with `--break-system-packages`. On Ubuntu,
`python3 -m venv` needs the `python3-venv` package. These commands work in any directory
and need no clone:

```bash
python3 -m venv ~/.venvs/ros2-engineering-skills
source ~/.venvs/ros2-engineering-skills/bin/activate
python3 -m pip install 'PyYAML>=6,<7'
python3 -c "import yaml"
```

Run the installer and the tools while the environment is active. In a clone of this repository,
`python3 -m pip install -r requirements.txt` installs the same. Do not run that in another
project, because it would install what that project lists.

**Virtual environment and the plugin.** The hooks see that environment only when
Claude Code is started from a terminal in which it is active. Started anywhere else,
for example from a desktop launcher, they run another `python3`, and PyYAML in the
environment does not help. Install PyYAML for the Python that the hooks use, or start
Claude Code inside the environment.

**Windows.** For the installer and the tools, create an environment in PowerShell and use
`python` while it is active:

```powershell
py -3 -m venv $HOME\.venvs\ros2-engineering-skills
& $HOME\.venvs\ros2-engineering-skills\Scripts\Activate.ps1
python -m pip install 'PyYAML>=6,<7'
```

The plugin hooks call `python3`. A Windows environment may have no `python3.exe`, so activating
one may not change which Python the hooks run. Test that Python with
`python3 -c "import yaml"` in the shell that runs the hooks, and install PyYAML for it if this
fails. The hooks are not tested on Windows.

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
Codex discovers project skills along the path from the working directory to the
repository root. Host policies and trust settings can still disable discovery.

Cursor's personal skills stay on the local machine unless its skill sync for
cloud agents is turned on, and that sync covers `~/.cursor/skills` only, not
`~/.agents/skills`. A skill installed on a laptop is not proof that a remote
agent sees it. Install or commit the project-scoped bundle in the actual execution
environment, and capture the selected path and revision there.

### Several copies with the same name

Install one copy for each scope where possible. Clients treat duplicates differently:

- **Gemini CLI** uses one copy. A workspace skill comes before a personal one, and in the
  same scope `.agents/skills` comes before `.gemini/skills`. So an old copy for Codex in
  `~/.agents/skills` hides a newer one in `~/.gemini/skills`. Workspace skills load only in
  a trusted folder. When the shared copy is enough, do not install with `--client gemini`.
- **Codex** does not merge skills with the same name; both can appear in its selector.
- **Cursor** does not document which copy it uses.

`/skills list` in Gemini CLI shows the name and the description, not the path. To see which
copy is used, run this in a terminal, in your ROS 2 workspace:

```bash
gemini skills list
```

`Location` is the path of the selected `SKILL.md`. Note the directory that holds this file. To
see its version, go back to [your clone](../README.md#set-up-a-clone) of this repository and pass
that directory, not the file, to the installer. The quotes are needed when the path has spaces:

```bash
python3 scripts/install_skill.py --verify --target "/path/to/ros2-engineering-skills"
```

`source_version` names the version, and `source_commit` can name a
[Git commit](#replacing-an-installation). A copy without a manifest, such as one that was copied
by hand, is `unverified`. `clean` only means that the files in this directory match their own
manifest. It does not mean that the copy is the latest version, or that a client uses it.

## Claude Code plugin

Install the plugin:

```bash
claude plugin marketplace add dbwls99706/ros2-engineering-skills
claude plugin install ros2-engineering@ros2-engineering-skills
```

Inside Claude Code, the same commands are
`/plugin marketplace add dbwls99706/ros2-engineering-skills` and
`/plugin install ros2-engineering@ros2-engineering-skills`.

Update an installed plugin with both commands. Without the first one, Claude Code 2.1.358
compared the plugin with its old copy of the marketplace and called it up to date:

```bash
claude plugin marketplace update ros2-engineering-skills
claude plugin update ros2-engineering@ros2-engineering-skills
```

Without `--scope`, `claude plugin update` picks one installation: the first that it finds for the
current directory in the order local, project, user, managed.

The update compares version numbers, not files. Claude Code keeps a copy of the plugin for each
version, so a change on the default branch that kept the version number does not reach an
installed plugin: Claude Code 2.1.358 called it up to date after both commands, and installing
again changed nothing. To get such a change, reinstall the plugin.

First find out which installations you have. `claude plugin list --json` shows a `scope` for each
one, and a `projectPath` where the scope is `project` or `local`:

- `user`: for you, in every project. `install` and `uninstall` use this scope when you name none.
- `project`: for everyone who works in that repository, through its `.claude/settings.json`.
- `local`: for you, in that repository only.
- `managed`: installed by your organization. You cannot reinstall it yourself.

Removing the last installation also deletes the options, secrets, and data directory that Claude
Code saved for the plugin, if there are any. `uninstall --keep-data` keeps the data directory and
nothing else. This plugin declares no options and writes nothing to that directory; the records
of its hooks are in `$XDG_CACHE_HOME/ros2-engineering-skills/` (`~/.cache` by default).

Then update the marketplace and reinstall. For an installation in the `user` scope:

```bash
claude plugin marketplace update ros2-engineering-skills
claude plugin uninstall ros2-engineering@ros2-engineering-skills --scope user
claude plugin install ros2-engineering@ros2-engineering-skills --scope user
```

For `project` or `local`, run the commands in the directory of that project and replace `user` with
that scope in both. The first command has no scope. The scopes share one copy of each version, so
with several installations, reinstalling one of them was enough in Claude Code 2.1.358. Start a new
session afterwards.

For maintainers: check the plugin files in the root of a trusted checkout. This does not show that
a marketplace cache is current.

```bash
claude plugin validate . --strict
claude --plugin-dir . plugin details ros2-engineering@inline
```

CI pins the tested client version;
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
simply ends the turn. To run the checks by hand, use both `scripts/workspace_checks.py`
and `scripts/launch_validator.py`. A finding that was already there, in a package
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

### Hook settings

The hooks read these variables from the environment in which Claude Code was started. A
running session does not see a later change.

- `ROS2_SKILL_ACTUATION`: `advise` (default), `ask`, or `off`. Any other value means
  `advise`. See [Actuation commands](#actuation-commands).
- `ROS2_SKILL_WORKSPACE`: `advise` shows workspace findings to you only and never continues a
  turn. `off` turns the workspace check off.
- `ROS2_SKILL_DISABLE_HOOKS`: `SessionStart`, `PreToolUse`, `Stop`, or `all`. Separate several
  names with commas. An unknown name is ignored without a message.

Turning off only `SessionStart` leaves the check at Stop on. Without the record from the start, it
cannot tell old findings from new ones and hands each of them to the agent once. The same happens
in a resumed, compacted, or forked session that has no record; one that has a record keeps it.
When you resume a session with another exclusion or ignore marker, or after an update of the
plugin, the findings it did not see at the start are not called new. They are shown to you, and
only those in packages that the session changed are handed to the agent. To
see the findings without handing them to the agent, use `ROS2_SKILL_WORKSPACE=advise`. To end the
checks at Stop, turn off `Stop`; `all` turns off every hook of this plugin.

In Bash, `export` is needed, because a plain `NAME=value` line does not reach a program that
is started later. `export` lasts for that terminal; `unset ROS2_SKILL_ACTUATION` restores
the default. To set a value for one session only:

```bash
ROS2_SKILL_ACTUATION=ask claude
```

In PowerShell, set the variable and start Claude Code from the same window:

```powershell
$env:ROS2_SKILL_ACTUATION = "ask"
```

To restore the default:

```powershell
Remove-Item Env:ROS2_SKILL_ACTUATION
```

## Codex metadata and permission boundary

`agents/openai.yaml` supplies a display name, short description, explicit default
prompt, and `policy.allow_implicit_invocation: true`. This advertises the skill;
it does not grant shell, network, hardware, or write access. Explicit invocation
and automatic selection must be evaluated separately. This repository does not
ship a Codex hook adapter: use the portable validators manually. The workspace check of the
Claude Code plugin combines the cross-file checks of `scripts/workspace_checks.py` with the
errors of `scripts/launch_validator.py`, so run both. Do not rename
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

CI checks the plugin files with `claude plugin validate` of a pinned Claude Code, and that
this version finds the plugin, its skill, and its hooks when it loads the checkout with
`--plugin-dir`. It also tests the Python adapter and the portable installation layout. It
does not install or update the plugin from a marketplace, and it starts no authenticated
session. End-to-end model runs for all clients are a separate evidence requirement; see
[EVIDENCE_CAPTURE.md](EVIDENCE_CAPTURE.md). No cross-client model benchmark is claimed
merely because these package and protocol tests pass.

## Actuation commands

Set `ROS2_SKILL_ACTUATION` in the client environment to choose how a `ros2`
command that can move hardware is surfaced by the plugin hook: `advise`
(default), `ask`, or `off`. The [manual check](TOOLS.md#skill_validate_hookpy) honors `off` too,
but only the plugin asks. The detection rules and their limits are in the
[skill contract](SKILL_CONTRACT.md#commands-that-can-move-hardware). `ask` does not cover every
command that can move hardware: `ros2 launch`, for example, passes without a question.

`ask` is an experimental option. What the Claude Code hooks reference states
(reviewed 2026-12-30) and what has been observed are different things:

| Situation | Documented behavior | Observed in a real client |
|---|---|---|
| Interactive session | `"ask"` prompts the user to confirm; the reason is shown in the prompt | Not yet recorded |
| `-p` run with nobody to answer | The call is denied and the model reads the reason | Not yet recorded |
| `bypassPermissions` / `dontAsk` | Not stated in the reviewed sections | Not yet recorded |
| Another hook returns `deny` | `deny` > `defer` > `ask` > `allow` | Not yet recorded |
| Destructive command in the same call | This hook exits 2, which blocks | Adapter test only |
| Command, or part of one, the analysis cannot read | This hook asks instead of passing, also beside a low-confidence finding | Adapter test only |
| Hook fails or times out | The tool call proceeds, but on Windows without Git Bash [it can be blocked](#when-a-hook-fails) | Not yet recorded |

Since 1.13.0, `ask` also asks where these commands used to pass, because they
are reported as not evaluated: a `ros2` command in the arguments of a program
outside the hook's tables, a service request that cannot be read
(`SetParameters`, `SetParametersAtomically` or `ChangeState`, whatever the
service is called, except turtlesim names such as `/turtle1/...`),
a service call whose name has an action verb that cannot be judged from its name and type (such as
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

### When a hook fails

For a tool call, these cases differ:

- The adapter runs but cannot check something. It exits with 0 and says `Skipped:`. The call
  goes on, except that `ask` mode asks you when a command that may move hardware could not be read.
- The adapter finds a destructive command. It exits with 2, and the call is blocked.
- The hook itself fails: `python3` is missing, the process ends with another status, or it times
  out. By default the call goes on. `onFailure: "block"` (Claude Code 2.1.295 or later) would
  change that; this plugin does not set `onFailure`.

On Windows without Git Bash, the last case can block the call although `onFailure` is not set. This
applies to a hook whose `command` is one string without `args`, as in this plugin; it then runs in
PowerShell. With Git for Windows installed, the default applies. This is what the
[hooks reference](https://code.claude.com/docs/en/hooks#failed-hooks-on-windows-without-git-bash)
says; it was not tried on Windows.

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
- [Claude plugin commands](https://code.claude.com/docs/en/plugins/cli-reference)
- [Claude hooks reference](https://code.claude.com/docs/en/hooks)
- [Claude Code tools reference](https://code.claude.com/docs/en/tools-reference)
- [OpenAI skill authoring and Codex installation](https://learn.chatgpt.com/docs/build-skills)
- [Cursor skills](https://docs.grok.com/build/agents-window/skills) (`cursor.com/docs/skills` redirects here)
- [Gemini CLI skills](https://geminicli.com/docs/cli/skills/)
