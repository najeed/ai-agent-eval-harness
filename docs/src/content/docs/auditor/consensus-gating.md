---
title: Required Consensus & Certification
description: How declared evaluation.consensus panels gate attempt acceptance, signed evidence, certification, and release checks.
---

A declared `evaluation.consensus` panel is **required by default**. It authorizes acceptance only when evaluation completed, its configured quorum was satisfied, and the aggregate result is `PASS`. `FAIL`, `INCONCLUSIVE`, and `NOT_EVALUATED` cannot contribute a successful attempt or authorize certification/release. Execution may still be `workflow_completed`: completing actions is distinct from passing evaluation.

```json
{
  "evaluation": {
    "consensus": {
      "requiredness": "required",
      "strategy": "Majority_Vote",
      "min_judges": 2,
      "judge_panel": [
        {"name": "review-a", "provider": "ollama", "model": "your-installed-model"},
        {"name": "review-b", "provider": "ollama", "model": "your-installed-model"}
      ]
    }
  }
}
```

String panel entries such as `Luna-1` are labels that use the configured default judge provider/model; they do not provision credentials or a model. An explicitly `informational` panel remains visible in evidence without blocking acceptance. Omit consensus when no panel is part of the evaluation. Unknown requiredness values are rejected rather than treated as informational.

## End-to-End Release Contract

1. **Upfront compilation**: Compilation adds `consensus:workflow` to the evaluation plan, enters required panels into the required-oracle inventory, and binds the normalized contract (including `requiredness`) into execution-manifest metadata.
2. **Preflight-frozen execution**: Consensus judges execute the configured provider; exact-match shortcuts and similarity fallbacks cannot count as judge votes. Only valid, finite scores count toward `min_judges` (shortfalls yield `NOT_EVALUATED` with underlying vote errors retained).
3. **Signed trace evidence**: Each attempt emits an `assertion_evaluated` event with a typed `OracleResult`, normalized config, votes, quorum result, aggregation, and final consensus state prior to evaluator finalization, bound into the evidence graph.
4. **Attempt & campaign gating**: `_is_attempt_successful()` consumes the typed requiredness/outcome lattice; `successful_attempts` and finalization follow that outcome. Campaign certification requires all requested attempts to pass.
5. **Independent verification & gate**: Certification and independent verification validate the manifest contract, per-attempt result count, finalization boundary, and vote-recomputed decision. Missing, duplicated, downgraded, or contradictory evidence fails verification, and `agentv gate` returns nonzero on rejection.

## Human Resolution Boundary

Runtime HITL tool/action approvals do not override post-run consensus. Required `INCONCLUSIVE` or `NOT_EVALUATED` results remain blocking until a dedicated, policy-bound post-run resolution mechanism exists.

See also [Cryptographic Verification](/auditor/verification/) and [Security Boundaries](/auditor/security/).
