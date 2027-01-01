# evals/outputs_baseline/

Paste captured model responses HERE — one file per eval name, with the
skill **NOT** loaded. Used as the baseline by `eval_runner.py --parity`
to compute the skill's value-add delta.

Procedure: same as `evals/outputs/` but in a session where this skill is
disabled. Do not link or hard-link these files to those in `evals/outputs/`: one
file cannot be both answers, and the parity test reports it as an error. Two
separate files with the same text are fine. The parity test compares the two to detect skill regression
(see `docs/EVAL_WORKFLOW.md`).
