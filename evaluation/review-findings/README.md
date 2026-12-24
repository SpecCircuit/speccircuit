# Review-finding evaluation

`speccircuit-eval` turns recorded reviews into cases a person labels, replays them against
the same revisions, and scores the findings. It exists so a change to a lens, a prompt,
a profile, or a model can be judged by numbers rather than by re-reading one run.

```bash
# 1. Export a finished run of a pull request whose review you want to keep measuring.
uv run speccircuit-eval export --run <run-id> --name pr-101 --out evaluation/review-findings/cases

# 2. Write down what a careful human reviewer found, in pr-101.expected.json, and set
#    ground_truth_complete to true once nothing is missing:
#    {"schema_version": 1, "ground_truth_complete": true,
#     "expected_defects": [{"id": "E1", "description": "...", "anchor": "src/a.ts:40"}]}

# 3. Label every finding of every run in the case. For an accepted finding that proposed
#    an edit, also say whether that edit works as written: --fix correct or --fix wrong.
uv run speccircuit-eval label evaluation/review-findings/cases/pr-101.json 1a2b3c4d-2 accepted --matches E1 --fix wrong
uv run speccircuit-eval label evaluation/review-findings/cases/pr-101.json 1a2b3c4d-3 rejected --note "guarded upstream"

# 4. After changing the review, replay the case: the same revisions, response cache off,
#    nothing published or reconciled. The new run's findings arrive unreviewed; label them.
uv run speccircuit-eval replay evaluation/review-findings/cases/pr-101.json [--profile thorough]

# 5. Score one case or many.
uv run speccircuit-eval score evaluation/review-findings/cases/*.json [--json]
```

## What is measured

Runs are grouped into cohorts by the models and the profile (name and hash) they used,
so a replay under a new profile never blends into the old one's numbers.

| Metric | Definition |
|---|---|
| accepted precision | accepted ÷ (accepted + rejected); unlabelled findings are excluded, and `label_coverage` says how many were labelled |
| correct-fix rate | fixes judged `correct` ÷ (`correct` + `wrong`), over accepted findings that proposed an edit; `fix_coverage` says how many of those edits were judged |
| known-defect recall | expected defects an accepted finding `matches`, over cases whose `ground_truth_complete` is true; other cases add nothing to either side |
| duplicate rate | findings labelled `duplicate` ÷ all findings |
| complete-report rate | runs whose Code review had no gaps ÷ runs |
| cost per accepted finding | the cohort's recorded model cost ÷ its accepted findings |

Precision, the correct-fix rate, and the duplicate rate are also reported per finding
category, so recovering convention nits cannot hide a drop in correctness. Any metric
whose denominator is zero is `null`.

A fix is `correct` when the suggested change, applied as written, removes the defect and
passes the repository's own checks: its type check, its linters with their autofixes, its
formatter. A finding can name a real defect and still propose an edit that fails them, so
the fix verdict is separate from `accepted`, and is cleared when the label changes to
anything else. A case exported before fix verdicts existed does not record which findings
proposed an edit; such a finding counts toward the rate only once it is given a verdict.

## Keeping cases honest

- The expected-defect file sits next to the case and is never read by a replay.
- Split cases into a calibration set you tune against and a holdout you only score; a
  change judged on the cases it was tuned for proves nothing.
- A replay reads the pull request's discussion at replay time, so a description or
  comment edited since the export can change what the reviewer sees.
- Case files hold finding summaries and anchors, not source, but they still describe
  private code: keep them where review output is allowed to live.
