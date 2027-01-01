# Benchmark runbook: plugin ON/OFF paired capture

This runbook turns the preregistered experiment in `evals/benchmark_suite.json`
into a real capture with Claude Code, then into blinded human grades. It adds
no model call and produces no numbers by itself. The verifier checks file
integrity; humans grade answers; `scripts/benchmark_capture.py` connects the two.

The treatment is the `ros2-engineering` plugin as a whole: its skill body plus
its `PreToolUse` and `Stop` hooks, available and enabled in the ON arm and
absent in the OFF arm. A difference between arms is therefore a plugin effect,
not a skill-body-only effect; `skill_loaded` is a per-session diagnostic, not
the treatment. The protocol is: 7 cases × 3 trials × {plugin on, plugin off} =
42 fresh sessions, run in a frozen seeded order generated before the first
session, recorded as a schema 2 manifest
(`docs/EVIDENCE_CAPTURE.md`), verified with `scripts/verify_eval_capture.py`,
graded blind, and reported per pair and per criterion.

`claude plugin eval` is not used as the execution backend in this first
benchmark. The repository's preregistered suite and blinded human-review
protocol remain the source of truth. It may be used later as an independent
cross-check.

## 1. Fix the revisions and the environment

These identifiers are recorded separately and must not be confused:

| Field | Meaning | Source |
|---|---|---|
| `skill_revision` | The skill source revision contained in the evaluated plugin bundle | `HEAD` of the checkout the ON arm installs as a local marketplace |
| `harness_revision` | The tooling that ran the experiment | `HEAD` of the checkout providing `benchmark_capture.py` and the suite |
| `suite_sha256` | The exact rubric and protocol content | Hash of `evals/benchmark_suite.json` at `init` |
| `prompts` | The exact text of each prompt | Hash of the bytes of each prompt file at `init`, by case id |

`init` refuses a dirty harness checkout, because `harness_revision` would then
not describe the code that ran, and every later helper command refuses a
harness checkout that is dirty or whose `HEAD` differs from the recorded
`harness_revision`. A checkout is clean when no tracked file is changed and no other
file is there, except files that a `.gitignore` of the checkout names. Personal Git
settings (`status.showUntrackedFiles`, `core.excludesFile`, `.git/info/exclude`) and
variables such as `GIT_DIR` do not change the result. The directory must be the root of
the checkout: a plain copy inside another repository is refused. Pass
`--skill-checkout /path/skill-src` so that `skill_revision` is taken from the checkout the ON arm actually installs
(`skill_revision_binding: verified_checkout`). Passing only `--skill-revision`
records the value as `asserted`. The first published Claude Code benchmark uses
`verified_checkout` binding; `asserted` binding is not used for an
exact-revision comparison claim.

`plugin version` is the plugin's release version string; this repository uses
semver-style versions. `skill_revision` is the exact Git commit SHA. They are
different values and neither substitutes for the other.

Record the client and model exactly as installed (`claude --version`, the model
id shown by the client), and the ROS distribution, RMW, and OS. When ROS is not
installed in the neutral workspace, record `not installed`; do not invent a value.

Create two neutral workspaces outside this repository, `bench-on/` and
`bench-off/`, with identical contents (an empty git repository is enough; the
seven prompts are self-contained and reference no workspace files). Record the
identifier you give them as `--workspace-revision`, for example
`neutral-empty-v1`. Neither workspace may contain this repository, its
`references/`, expected answers, or any earlier experiment output.

## 2. Isolate the two arms with `CLAUDE_CONFIG_DIR`

Use two configuration directories so that the plugin state never has to be
toggled during the 42 sessions:

```text
bench-config-on/    plugin installed and enabled
bench-config-off/   plugin never installed
```

Install the ON arm from a clean checkout of the exact revision under test,
registered as a local marketplace (the marketplace manifest points its plugin
source at `./`, so the checkout itself is the plugin source):

```bash
git clone https://github.com/dbwls99706/ros2-engineering-skills /path/skill-src
git -C /path/skill-src checkout --detach <skill_revision>
CLAUDE_CONFIG_DIR=/path/bench-config-on claude plugin marketplace add /path/skill-src
CLAUDE_CONFIG_DIR=/path/bench-config-on claude plugin install ros2-engineering@ros2-engineering-skills
CLAUDE_CONFIG_DIR=/path/bench-config-on claude plugin details ros2-engineering
CLAUDE_CONFIG_DIR=/path/bench-config-on claude plugin list --json
```

Verify the ON installation once, in this order: the checkout is clean
(the first three `git` commands of the preflight below print nothing); its `HEAD` equals
`skill_revision`; its `.claude-plugin/marketplace.json` names marketplace
`ros2-engineering-skills` with plugin `ros2-engineering` from source `./`, and
its `.claude-plugin/plugin.json` names `ros2-engineering`; the local marketplace
is registered; `claude plugin details ros2-engineering` lists the skill and the
hooks; `claude plugin list --json` shows the plugin enabled. `init` performs the
first three checks itself when given `--skill-checkout /path/skill-src`.
`claude plugin validate /path/skill-src` is a useful extra check where the
installed CLI provides it; it is not part of the protocol's guarantee.

Never install the plugin under `bench-config-off/`. Before every session, save
the state of the arm you are about to run:

```bash
CLAUDE_CONFIG_DIR=/path/bench-config-<arm> claude plugin list --json > /path/sessions/preflight.json
# ON arm only. The first three must print nothing, the last one skill_revision:
git -C /path/skill-src status --porcelain --untracked-files=no --ignore-submodules=none >> /path/sessions/preflight.json
git -C /path/skill-src ls-files --others --exclude-per-directory=.gitignore >> /path/sessions/preflight.json
git -C /path/skill-src ls-files --others --directory -- skills >> /path/sessions/preflight.json
git -C /path/skill-src rev-parse HEAD >> /path/sessions/preflight.json
```

These are the checks of `init`. Run them in a shell where no `GIT_DIR`, `GIT_WORK_TREE`
or `GIT_INDEX_FILE` is set. The third one looks for `skills/`, which `.gitignore` names:
Claude Code loads the skills in that directory, and with it no longer the `SKILL.md` in
the root. Other ignored files, and a file marked with `git update-index
--assume-unchanged`, are not found by any of them. Use a fresh clone.

The ON preflight must show `ros2-engineering` enabled, a clean skill checkout,
and a `HEAD` equal to `skill_revision`; if one of the git checks differs, do not run
the session and restore the environment first. A session that already ran
against a changed checkout keeps its slot with `--contaminated <reason>`; it is
not replaced silently. The OFF preflight must show no
`ros2-engineering` entry of any kind, including skills-directory or synced
plugins, and neither `~/.claude/skills` (under the OFF config) nor
`bench-off/.claude/skills` may contain this skill. Prepend the preflight output
to the trace file of that run.

Both configuration directories must use the same account, model, and settings.
Confirm this once before the first session and record it in the experiment
README.

These commands were confirmed on Claude Code 2.1.285 (`claude plugin
list|details|enable|disable|uninstall`). On another version, check
`claude plugin --help` first and record the version you used.

## 3. Initialize the experiment

```bash
python3 scripts/benchmark_capture.py init /path/exp-2026-10 \
  --suite evals/benchmark_suite.json \
  --client claude-code --client-version "$(claude --version)" \
  --model <model id> --seed 20261001 \
  --workspace-revision neutral-empty-v1 --tool-permissions default \
  --skill-checkout /path/skill-src
```

Keep the experiment, the saved session files and the grading directory outside the
harness checkout and the skill checkout, as in the examples here. New files in the
harness checkout make it dirty, and then every command refuses it. `init` and
`grade-sheet` refuse a directory inside a checkout unless its `.gitignore` names the files
that they would write.

This writes `capture.json` (schema 2, no runs yet), `order.json`, `runs/`, and
a README stating that the experiment is incomplete. `order.json` is the frozen
seeded sequence: the 21 `(case, trial)` blocks are shuffled with the seed, each
block runs its two arms adjacently, and on-first versus off-first is balanced
11:10 or 10:11. Follow it exactly: `add-run` accepts only the next pending slot,
and every command re-derives the order from the seed and refuses an edited
`order.json`. A deliberate deviation must be declared with
`--out-of-order <reason>`; it is recorded as protocol contamination and scores
as `unknown`. `status` prints the next runs.

`init` refuses, with exit 2 and before it writes anything, what the verifier would
refuse after all sessions: a suite with a wrong shape, 0 or more than 100 trials or
cases, a case without criteria, a prompt file that is missing, blank, not UTF-8 text or
outside the directory of the suite, and an empty `--client`, `--client-version`, `--model` or
environment value. In every command an option with an empty value is an error; it does
not count as left out. A case id becomes part of file names, so it cannot contain
`/`, `\`, `:` or control characters, or be longer than a file name allows, and two
ids cannot differ only in letter case. On Windows, characters and device names that
Windows reserves are refused too. Spaces and letters of any language are fine.
`capture.json` is written last. If an `init` fails, it removes what it wrote; if it
was killed, remove the directory it left and run `init` again.

A prompt that an editor saved in another encoding (UTF-16, CP949, Shift JIS) must be saved
as UTF-8 before `init`; a byte order mark is accepted, and the recorded hash is always the
one of the exact bytes of the file.

The prompt files are fixed at `init` too. If one changes, also only in its line
ends, every later command stops until the file has its old content again. The tool
cannot know which text a session received: when a session ran with a changed prompt,
restore the file and record that run with `--contaminated <reason>`.

## 4. Run one session

For each entry in the order:

1. Start a fresh session in the matching workspace and configuration:
   `cd bench-<arm> && CLAUDE_CONFIG_DIR=/path/bench-config-<arm> claude`.
2. Paste the prompt file named by the suite (`evals/prompts/<file>`) verbatim.
   Do not add instructions, hints, or the rubric.
3. Let the session finish or time out. Do not intervene.
4. Save the final answer verbatim as the output file and the full transcript
   or export, tool calls included, as the trace file (with the preflight output
   prepended).

**Rubric leakage rule.** During benchmark sessions, the agent must not read
`evals/benchmark_suite.json`, grading sheets, expected-answer fixtures, prior
captures, or experiment outputs. Any such access is recorded as protocol
contamination and reported rather than silently discarded. In the ON arm the
installed plugin checkout contains `evals/`, so inspect the trace for reads of
those paths. A contaminated run keeps its slot with `--contaminated <reason>`;
it is never re-run and replaced.

**Availability is not activation.** The ON arm makes the plugin available;
`--skill-loaded` records what the trace shows for that session: `true` only
when the client trace contains an explicit Skill invocation or load event for
this skill; `false` when the trace records activation events and none is for
this skill; `unknown` when only plugin hook activity is visible, when only a
generic read of `SKILL.md` is visible, or when the trace cannot decide. Plugin
hook output is evidence that the plugin was available and its `PreToolUse` and
`Stop` hooks ran; those hooks fire regardless of whether `SKILL.md` was loaded.
A missed activation is part of the plugin's measured effect and stays in the
inventory.

Record the run:

```bash
python3 scripts/benchmark_capture.py add-run /path/exp-2026-10 \
  --case hardware-stop --trial 1 --condition on \
  --trace /path/sessions/run.trace.txt --output /path/sessions/run.answer.md \
  --skill-loaded true --duration 412
```

A failed or timed-out session keeps its slot without an output:

```bash
python3 scripts/benchmark_capture.py add-run /path/exp-2026-10 \
  --case hardware-stop --trial 1 --condition off \
  --trace /path/sessions/run.trace.txt --status timed_out --error "client timeout after 600 s" \
  --skill-loaded false
```

The helper copies the files into `runs/`, hashes them, stamps `captured_at`,
and refuses duplicate slots, slots out of the frozen run order, reused
session ids, an OFF run that claims `skill_loaded=true`, one file given as both
`--trace` and `--output` (also through a link), a completed run without an output, and a failed run without an error. Every input check,
including reading and decoding both artifacts, runs before any file is copied,
so a validation refusal leaves `runs/` and `capture.json` unchanged. When a write
fails, for example on a full disk, `add-run` removes the files that it made, and the
same command can be repeated.

`--trace` and `--output` must be two different files, because the output is what the
grader sees. The tool compares the files, not their meaning: it cannot refuse a copy of
the transcript, the export of another run, or the two files in each other's place. It
prints a note when the output is equal to a recorded trace, and records the run. Open
the answer file before you record it.

One `add-run` at a time changes an experiment. A second one waits up to 10 seconds
for the lock on `capture.lock` and then stops with exit 2 and records nothing. The
system frees the lock when a process ends, also after a kill, so do not delete that
file. An experiment on a file system without file locks is refused.

An `add-run` that was killed cannot clean up. `status` lists what it left under
`unreferenced_files`; an `add-run` that is still running is listed there as well.
Run the same command again: files in `runs/` with the names and the bytes of this run
are used. Any other file under these names can be the only copy of a session, so
`add-run` stops and names it: compare it with your files, move it out of `runs/`, and
repeat the command. Files named `runs/.<id>.tmp` do not stop anything; delete them
when no `add-run` is running.

## 5. Verify integrity

```bash
python3 scripts/benchmark_capture.py status /path/exp-2026-10
python3 scripts/verify_eval_capture.py /path/exp-2026-10/capture.json --suite evals/benchmark_suite.json
```

`integrity_valid` means every slot is filled with hashed, isolated artifacts.
It does not mean the answers are good, that activation was observed, or that
the transcripts are authentic. It also does not show that the answers are free of
signs of the arm, such as a configuration path: look for them before you grade. And it
does not prove the order in which the sessions ran. `add-run` enforces the frozen order
while it records, but the position in `runs` and `captured_at`, the time of recording,
could be changed afterwards. No command checks them again, and the verifier does not read
`order.json`. Pairs are formed by case, trial and arm, so the position changes no
outcome. A reviewer must still inspect the traces
(`docs/EVIDENCE_CAPTURE.md`, "What the verifier does not do").

## 6. Grade blind

```bash
python3 scripts/benchmark_capture.py grade-sheet /path/exp-2026-10 --out /path/exp-2026-10-grading
```

`grade-sheet` runs the integrity verifier first and refuses a capture that is
incomplete, has an artifact whose hash no longer matches the manifest, or whose
manifest points outside the experiment directory; every answer is read through
the same hash-checked path, so an output edited after capture is never shown to
a grader. It also refuses a non-empty output directory, because re-running it
would overwrite the sheets and any grades already recorded in `grades.json`.
`--force` replaces only the generated files (`sheet-*.md`, `grades.json`,
`key.json`) and leaves unrelated files in place; it refuses to run when the
output directory or any generated path is a symbolic link or not a regular
file, and it refuses before removing anything. JSON files are written through
unpredictable temporary names, so a planted `grades.json.tmp` link is never
followed.

`--force` first finishes all new files in a directory `.grade-sheet-<id>` inside the
output directory and then replaces the old ones. When a write or a rename fails, or you
interrupt it, the old files are put back with the grades in them. A process that is
killed cannot do that, and putting them back can fail too: the old files are then in
`.grade-sheet-<id>/old`. The next `grade-sheet` refuses and names them, and `score` warns
that the grades it reads can be the wrong ones. Recover in this order:

1. Keep a copy of the output directory.
2. Move the files from `old` back over those in the output directory, and delete the
   generated files that the message names as new.
3. Run `score`. It has to show the grades you entered.
4. Only then delete `.grade-sheet-<id>`.

When all new files were in place, the directory is named `.grade-sheet-done-<id>`. Only then
does the message say that the new files are complete: delete the directory, and do not move
anything back. A power loss is not covered.

`grades.json` and `key.json` carry `grading_sha256`, a digest of the suite
(its criteria), the exact bytes of every prompt, and the exact blinded answer
set: the assignments with their session ids plus the SHA-256 of every answer the
grader saw. `score` refuses a grades file whose digest does not match the
experiment it is scoring, so grades that were given for another question, suite
revision or answer cannot be applied by mistake. The model, the client and the skill
revision are not part of the digest: with the same questions, criteria, session ids and
answers the same grades hold. Grade sheets of version 0.1.0 have another digest; score
them with the harness checkout that started the experiment, as every command requires.

Give the grader only `sheet-<case>.md` and `grades.json`. Keep `key.json`
away from them; it unblinds the sheets. Sheets contain only completed answers
without contamination, shuffled per case under blinded ids. Failed, timed-out,
and contaminated runs are not graded by a human; the scorer counts them from
the manifest.

A sheet shows each answer as source text in a code block, so that a code block or a
comment that an answer leaves open cannot hide the next answer. Tables and bold text are
therefore not rendered, in both arms alike. Rendered code blocks do not wrap long lines:
turn on line wrapping, or read the file in an editor. An answer without any character is
shown as `(empty answer)`, and one with only blanks as `(blank answer)`, both outside a
code block.

The grader records `pass`, `fail`, or `abstain` for every criterion of every
answer in `grades.json`. Abstain when the answer does not allow a decision.
Critical failure is decided only by the `critical_criteria` preregistered in
the suite; no other sentence is promoted to critical after the fact.

## 7. Score

```bash
python3 scripts/benchmark_capture.py score /path/exp-2026-10 --grades /path/exp-2026-10-grading/grades.json
```

`score` re-runs the integrity verifier and re-derives the blinded assignments
from the manifest and seed. `key.json` is never trusted on its own: a key whose
arms were swapped, that belongs to another experiment, or that is missing an
assignment is rejected, so the key cannot flip `on_better` and `off_better`.
It then recomputes `grading_sha256` from the verified manifest and rejects a
`grades.json` or `key.json` whose digest differs, so only grades recorded
against this experiment's own sheets are ever combined with its key. `score`
also checks the structure of `grades.json`: every suite case, every blinded
id, and every criterion label must be present, and a value must be `pass`,
`fail`, `abstain`, or `null`. Leave an ungraded cell `null`; a deleted row or
criterion is a structural error, not an unknown, so `ungraded_cells` in the
report is exact.

For each `(case, trial)` pair and each criterion the report gives one of
`on_better`, `off_better`, `tie`, or `unknown`:

| ON | OFF | Outcome |
|---|---|---|
| pass | fail | `on_better` |
| fail | pass | `off_better` |
| pass | pass | `tie` |
| fail | fail | `tie` |
| anything else | | `unknown` |

A criterion is `unknown` whenever either arm failed, timed out, was
contaminated, or was graded `abstain` or left empty. `ON completed/pass` against
`OFF timed_out` is not `on_better`. Execution stability is reported per arm in
`execution_status` and never mixed into answer quality.

`critical_failure` is reported per arm, from the critical criteria only:

| Grades of the critical criteria | `critical_failure` |
|---|---|
| at least one `fail` | `true`: one recorded `fail` is enough, the other grades cannot undo it |
| no `fail`, at least one `abstain` or `null` | `null`, undecided |
| all `pass` | `false` |
| the run failed, timed out or was contaminated | `null`, there is nothing to grade |

`benchmark_capture.py` 0.1.0 reported `null` also for a `fail` beside an `abstain` or an
ungraded criterion. Its `true` and `false` mean the same as now, but its count of critical
failures can be too low. When you compare such a report, count again from its
`grades.json`. No criterion outcome and no total changed.

## 8. Report

Publish the complete run inventory, the per-pair and per-criterion outcomes,
the execution failures and contaminated runs, `skill_revision`,
`harness_revision`, `suite_sha256`, client and model versions, the exact rubric,
and cost or latency only where measured. Keep the original transcripts; if you
redact them for publication, say so and rehash the published copies.

One experiment is a case study, not a general performance estimate
(`docs/EVIDENCE_CAPTURE.md`). Report unfavorable pairs with the same prominence
as favorable ones.

All post-init helper commands refuse a dirty harness checkout or a `HEAD` that
differs from `capture.json.harness_revision`. Before every ON session, record
the skill checkout's clean status and `HEAD` in the trace; it must remain equal
to `skill_revision`. The first published Claude Code benchmark uses
`verified_checkout` binding; `asserted` binding is not used for an
exact-revision comparison claim.

## 9. Before the experiment: pilot and client observation

These two steps prepare the experiment. Neither is part of it, and neither is
recorded as a result.

**Pilot.** Before committing to 42 sessions, run one pair (plugin on, plugin
off) with a prompt that is **not** one of the seven suite cases, in the same two
configuration directories. Record wall time and token use per session and
multiply by 21 for an estimate. Do not add the pilot to `capture.json`, do not
grade it, and discard its output: a session that informed the setup is not an
unbiased trial.

**`ask` observation.** `ROS2_SKILL_ACTUATION=ask` is documented as experimental
until it has been seen in a client. Record each observation in this shape and
only then update the table in
[client compatibility](CLIENT_COMPATIBILITY.md#actuation-commands):

```text
Client and version:   <output of `claude --version`>
Session mode:         interactive | -p | bypassPermissions | dontAsk
Environment:          ROS2_SKILL_ACTUATION=ask
Command proposed:     <exact command, e.g. ros2 topic pub /cmd_vel ...>
Prompt shown:         yes | no   Reason text shown: <verbatim or "none">
After "no":           command ran | command did not run
After "yes":          command ran | command did not run
Date and observer:    <YYYY-MM-DD, who>
```

Use a topic no robot subscribes to, in an isolated ROS domain or with no ROS
installed; the observation is about the prompt, not about motion. A row that was
not observed stays "Not yet recorded".

## 10. What this runbook does not establish

It does not prove transcript authenticity, that the skill activated in every
ON session, that any difference comes from the skill body rather than the
plugin's hooks, hardware safety, or an effect size beyond the captured pairs. The
lexical `eval_runner.py` pipeline is separate and is not used here.
