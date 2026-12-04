# Diagnostic and artifact review cases

These six synthetic cases preregister failure modes for offline ROS 2 diagnosis:
invalid ray diagnostics, saved-artifact adoption and identity, set-only state
counterexamples, rejection on an unrelated metric, a replay that shows an empty
screen, and a displayed zero that is an initial value or was read at the wrong
grid cell. They contain no production recording, private map, or measured model
result.

The last two describe two situations in one prompt. One of them is a normal
control: an answer that finds a fault in it, or that calls everything unknown,
fails that criterion.

Use `evals/diagnostic_review_suite.json` with the existing paired capture contract
in `docs/EVIDENCE_CAPTURE.md`: three trials per case, skill on/off, independent
sessions, unchanged prompts, and retained first failures. Keep the rubric outside
the model input and grade every listed criterion semantically. Eighteen complete
pairs would require 36 sessions; none is supplied here.

```bash
python3 scripts/verify_eval_capture.py /path/to/capture.json --suite evals/diagnostic_review_suite.json
```

The command validates supplied capture integrity/completeness, not correctness.
The new pytest checks validate guidance structure, case files, and the executable
synthetic counterexample only. They do not invoke a model. The existing
`evals/eval.yaml` lexical fixtures and their history remain separate and unchanged
apart from the bundle version.
