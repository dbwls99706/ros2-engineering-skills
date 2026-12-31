# Releasing the skill bundle

Read the source bundle version from `SKILL.md` metadata and verify all surfaces
below. A source version or changelog heading is not proof that a Git tag or GitHub
Release has already been published. `X.Y.Z` below means that verified version.

## Version surfaces

Update these together for a bundle release: `SKILL.md` metadata,
`.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json`, `evals/eval.yaml`,
the README source version, and the first versioned release heading in
`CHANGELOG.md`. `TestVersionConsistency` checks those surfaces.

The JSON `version` emitted by `skill_validate_hook.py`, `skill_stop_hook.py`
and `skill_workspace_hook.py` describes the hook-report contract and is
intentionally independent of bundle semver. Bump it only when that report
contract changes: it is `CONTRACT_VERSION` in `scripts/hook_contract.py`, with
the same value as the fallback in each hook. `bundle_version` in the same
reports is read from `SKILL.md` at run time and needs no edit. Standalone utility
`--version` values likewise describe their own interfaces, and each is bumped in the
change that alters that interface: minor for a new refusal, error or JSON field,
patch otherwise. Generated user packages start at 0.1.0. Third-party versions must never be changed as part of a bundle bump.

## Finalize one release change

1. Finalize the changelog date and pending status in the release change, and
   check that `Changed` lists every intended policy change and that the summary
   names, for the ROS container gates, the distributions executed, skipped and
   excluded; then verify the exact release-branch head. Require successful Test and Client
   discovery workflows [on that SHA](#which-commit-a-run-tested); earlier runs are not
   substitutes. If a release claim depends on model behavior, capture each named scenario in the actual
   client/model, run judge mode with `--require-complete`, and manually review each
   critical criterion. Keep traces and first failures. Lexical PASS, hash integrity,
   and client discovery are not semantic quality or physical safety evidence.
2. Merge only after review. For a squash merge, use a one-line release title such as
   `chore: release vX.Y.Z` and avoid carrying intermediate commit bodies or footers
   into the mainline history.
3. Resolve the new commit on `main` and check its workflows before creating tag
   `vX.Y.Z` on that exact commit. Require successful Test, Client discovery, and
   Release gate runs on that SHA. The Release gate runs on every push to `main`,
   so its result exists before the tag does; the run a tag push starts afterwards
   is only a record. If a source review is overdue the gate fails: reread the
   source and update the registry in a new change instead of tagging. Use the corresponding changelog section as the
   release notes, including known limitations. Publishing is a separate action.
4. Start later work from updated `main`, not from an already-squashed release branch.

Before a release, compare the distribution table's `NEXT_REVIEW` in
`references/engineering-principles.md` with the nearest end-of-life date it lists.
When a distribution is about to leave support, bring the review forward and give
the sources for that row the same `review_after` in `docs/sources.json`, so the
Source review and the Release gate fail if the review is missed.

Keep historical verification records tied to their original commit IDs. Squash
merging creates a new mainline commit; do not relabel prior runs as having tested
that new SHA. Nothing in the validators automatically tags, merges, or publishes.

## Which commit a run tested

A push starts both Test and Client discovery only on `main`, `master`, `fix/**`, `feat/**`, and
`ci/**`. On `chore/**`, `docs/**`, `test/**`, and `refactor/**` it starts only Test, and on
`release/**` neither. Use a branch that starts both, or start the missing workflow by hand
(`workflow_dispatch`) on the release branch.

A run for a pull request is no substitute. It checks out a temporary merge commit, although the
Actions API lists the branch head as its `head_sha`. Compare the release SHA with the
`git rev-parse HEAD` that the run recorded in its artifacts:

- Test: `test-environment.txt` in each `unit-evidence-<version>-<shard>`
- Client discovery: `revision.txt` in `client-discovery`
- Release gate: `release-gate-revision.txt` in `release-gate`

Sources: [GitHub squash and merge](https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/incorporating-changes-from-a-pull-request/about-pull-request-merges)
and [the commit of a `pull_request` run](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#pull_request).
