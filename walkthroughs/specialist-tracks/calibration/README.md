# Real judges and explicit label review

This track uses actual core-run evidence, real local Ollama evaluations and an explicit review boundary. No fixture label becomes a human judgment automatically.

First complete the [core smoke suite](../../README.md#acceptance-checks). Start your installed Ollama service and select a model shown by `ollama list`; this guide does not download or hardcode a model version.

```powershell
python walkthroughs/specialists.py judges --source-work scratch/walkthrough-smoke --judge-model YOUR_INSTALLED_MODEL --work-dir scratch/judges
python walkthroughs/calibration.py prepare --source scratch/judges/judges-results.json --output scratch/pending-label-review.json
```

Use `--ollama-host` when your local service uses another loopback address. The helper evaluates four distinct actual run IDs, separating selection and validation cases. It saves genuine judge-evaluation JSONL, source trace hashes, prompts, observed ledger values and raw scores. It refuses Runtime's Jaccard fallback as a completed LLM evaluation. Small samples demonstrate the workflow, not statistical judge quality.

Native `Majority_Vote` and `Absolute_Unanimity` workflows also execute two actual calls each to the configured local model. The raw `EvaluationResult`, its content hash, votes and decision are saved. These are repeated calls to one model, not independent model providers. The current trace does not persist all vote detail, so the guide identifies the actual API result as its source rather than inventing trace events.

A separate policy panel executes `BasicFieldPolicyEvaluator` twice on the actual wrong-account run: one judge sees response failures, the other sees wrong-account credits. Inspect the resulting real disagreement. All declared business policies are required; an agreement metric alone is not proof of business success. These deterministic policy judges are explicitly distinct from the LLM. Runtime's `Weighted_Average` currently computes an unweighted mean; configured unequal-weight behavior is not represented as supported.

## Review the labels

Open each expected/observed pair and its source trace. Create a decisions JSON object mapping every case ID (`first`, `wrong-account`, `loops`, `exhaustion`) to an explicit integer `label` of 0 or 1 and a nonempty `reason`. Do not copy judge scores into labels or approve labels solely because Runtime produced a verdict. Check the authored business requirement and evidence yourself.

```powershell
python walkthroughs/calibration.py review --input scratch/pending-label-review.json --decisions scratch/my-reviewed-decisions.json --reviewer YOUR_REVIEWER_ID --output scratch/reviewed-labels.json
python walkthroughs/calibration.py evaluate --input scratch/reviewed-labels.json --output scratch/calibration-results.json
```

An unreviewed dataset fails. Review cannot change observed scores, source bytes or the predetermined split. Selection and validation cannot reuse a run ID. The reviewer ID is self-identified annotation metadata, not authenticated human-identity attestation. Automation tests must use `--review-kind automation-test`; evaluating them requires the explicit `--allow-test-review` flag and never produces a human-reviewed scope.

Threshold fitting uses only selection cases. Held-out F1, MAE, fixed-threshold comparison and tie-aware Spearman correlation are reported separately. There is no universal recommended threshold. The existing Runtime calibration API also executes; its console currently mislabels Pearson as Rho and prints optimized F1 as baseline F1. The structured report explains those limitations and uses explicit metric definitions.

## Native enforcement boundary

Required native consensus now blocks attempt acceptance and certification unless evaluated, quorate and PASS. The earlier audit artifacts retain the observed defect; new executions must report `native_gating_discrepancy=false`. The [product contract](../../../docs/consensus-gating.md) documents preflight requiredness, signed trace evidence, independent verification and explicit informational panels. Unequal-weight behavior remains outside this change; no human override is introduced.
