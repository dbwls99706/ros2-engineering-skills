# Changelog

All notable changes are documented here.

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
