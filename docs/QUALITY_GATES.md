# Quality and release gates

A passing gate has a bounded meaning. Do not collapse this table into a single
score or interpret an untested cell as a pass.

| Gate | Evidence | Does not prove |
|---|---|---|
| Format and packaging | `validate_skill.py`, metadata/link/version tests | Actual client activation |
| Portable installation | Staging, replacement, rollback, per-client path tests | Remote client discovery or hooks |
| Claude plugin discovery | Pinned CLI strict validation and component listing | Model-selected invocation or task quality |
| Hook protocol | Envelope, stderr/exit, advisory, timeout, notebook tests | Sandbox security or physical safety |
| Utility behavior | Full unit suite and module coverage floors | All unseen workspaces work |
| Evaluation fixtures | Declared prompts and semantic criteria exist | Any model was called |
| Captures | Complete pairs, hashes, session isolation metadata | Authenticity or semantic correctness |
| ROS builds | Existing distro container builds and generated-package tests | Field behavior or every reference snippet |
| QoS case study | Controlled DDS delivery before/after mismatch repair | General skill effectiveness or hardware behavior |
| Source freshness | Reviewed source registry; overdue dates fail the weekly Source review and the Release gate, and are reported on pull requests | Automatic verification of linked web contents |

CI runs lint and type checks, Markdown lint, the unit tests on Python 3.10 to 3.14, the
installer and file replacement tests on Windows, the checks of the preregistered suites, and the container
suites on five ROS 2 distributions ([ROS CI](ROS_CI.md)). None of these jobs proves
actuator safety, timing guarantees, or field behavior.

## Before creating a release

Run all existing tests as well as new contract tests; do not weaken or remove
regression tests to make a badge green. Keep total script coverage at least 90%
and enforce individual floors on the hook validators and new tooling. Dependency
auditing must fail visibly on findings. Keep the five existing ROS distribution
jobs; Rolling exclusions must remain explicit until their underlying runtime is
actually repaired and exercised. A distribution past its upstream end of life
stays as a legacy regression target, not a supported one; see
[ROS CI](ROS_CI.md#supported-and-legacy-distributions).

Run `python3 scripts/validate_skill.py --check-sources` in its default strict
mode (the pull-request job's `--overdue warn` is not a release check), inspect the
actual client versions in CI, and check a fresh installed copy outside the repository. Record
its discovery and explicit invocation in each supported client before advertising
end-to-end support. When authentic captures are available, validate the full
preregistered paired suite and review semantic outcomes, including failures.

Choose a version only after deciding the release scope. Update the bundle surfaces
listed in [RELEASING.md](RELEASING.md) together; hook reports and standalone tools
retain their independent interface versions. Tag the reviewed commit; never tag a moving branch name
without resolving its commit. Creating a branch or passing CI is not a release.
No workflow in this repository should automatically publish a release or change
the user's source tree as a side effect of a validator run.

## Outstanding evidence requirements

Authenticated multi-client trigger/quality captures, independent technical review
of safety-sensitive guidance, and physical-hardware measurements remain distinct
requirements. They cannot be replaced by synthetic fixtures, README examples, a
successful installer, or a promised future test. Review the selected skill body's
context cost with the actual client tokenizer before claiming a token budget.
