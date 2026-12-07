# Required consensus and certification

A declared `evaluation.consensus` panel is **required by default**. It authorizes acceptance only when evaluation completed, its configured quorum was satisfied and the aggregate result is `PASS`. `FAIL`, `INCONCLUSIVE` and `NOT_EVALUATED` cannot contribute a successful attempt or authorize certification/release. Execution may still be `workflow_completed`: completing actions is distinct from passing evaluation.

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

These entries represent two judge calls, not proof of independent organizations or models. String panel entries such as `Luna-1` are labels that use the configured default judge provider/model; they do not provision credentials or a model. An explicitly `informational` panel remains visible in evidence but its non-PASS result does not block acceptance. Omit consensus when no panel is part of the evaluation. Unknown requiredness values are rejected rather than interpreted as informational.

## One contract through the release path

1. Compilation adds the reserved `consensus:workflow` oracle to the evaluation plan. Required panels enter the required-oracle inventory before execution. The normalized contract, including requiredness, is bound into execution-manifest metadata. The original scenario hash also binds the authored configuration.
2. Execution uses the frozen preflight scenario. Consensus judges must execute the configured provider; exact-match shortcuts and similarity fallbacks cannot count as judge votes. Individual provisioning failures are `UNAVAILABLE`; invocation/score failures are `ERROR`. Only valid, finite scores count toward `min_judges`. A shortfall is `NOT_EVALUATED`, with the underlying vote errors retained.
3. Each attempt emits an `assertion_evaluated` event containing a typed `OracleResult`, the normalized configuration, votes, quorum result, aggregation and final consensus state. It is recorded before evaluator finalization. The event's exact source-line hash binds this content into the evidence graph.
4. Attempt success consumes the typed requiredness/outcome lattice. The successful-attempt count, statistics and signed evaluator finalization use that same result. Campaign certification still requires all requested attempts to pass: pass@k measures the chance of at least one success and is not campaign release authorization.
5. Certification and independent verification use the same consensus evidence validator. It checks the scenario/manifest contract, exactly one result per declared attempt, the finalization boundary, typed result consistency and the decision recomputed from recorded votes. Missing evidence, duplicated results, changed requiredness or contradictory outcomes fail verification. It performs no new judge calls.
6. `agentv gate` uses verified certification evidence and returns nonzero on rejection. A consensus field in a certificate or an in-memory PASS string cannot substitute for the recorded required oracle.

Informational outcomes do not veto acceptance, but their recorded evidence must still be internally consistent and intact. Verification trusts the authorized evaluator's signed observations; it does not independently authenticate a remote model's response. Existing `Weighted_Average` equal-weight mean semantics are retained; this change does not add unequal judge weights.

## Offline migration

Generic scaffolding and structured Markdown translation no longer insert a default judge panel. Panels were also removed from generic generated finance/fintech/manufacturing fixtures, log-directory test scenarios, imported telecom drift fixtures, the sample drift example, the message-evidence acceptance fixture and execution-identity tests. These exercise execution, importing, or evidence handling rather than consensus. Their existing task assertions remain intact.

Offline policy/security acceptance cases use `tests/acceptance/fixtures/scenarios/unauthorized_transfer.json`, a copy with the incidental judge panel removed and the original tool restrictions, business assertions and initial state preserved. The production finance scenario retains required consensus. A blocked action still needs genuine negative certification where the acceptance contract requires it; an unavailable judge cannot substitute for testing that path.

Deliberate judge demonstrations, the healthcare/golden scenarios and the remaining industry panels retain required consensus. They now need a working configured judge or must be used as expected-rejection cases. In particular, existing jobs evaluating all telecom scenarios or healthcare/golden scenarios are judge-dependent; absent credentials/services must no longer result in accepted evaluations. This change does not alter CI/release automation or silently demote those panels. Configure the supported judge through the existing provider settings when running them.

Existing signed artifacts are not rewritten. Older artifacts from scenarios declaring consensus without the new required evidence cannot establish required-consensus acceptance; rerun those scenarios under the new contract.

## Human resolution

Runtime HITL tool/action approvals do not override post-run consensus. Required inconclusive or unevaluated results remain blocking. A future resolution mechanism needs its own authorization policy, signer-role binding and append-only evidence linked to the original result; no override path is introduced here.

## Regression coverage

`tests/integration/test_required_consensus.py` runs actual subprocess agents, real trace capture, signing, certification, independent verification and CLI gates. Only the judge provider is scripted for deterministic tests; these fixtures do not claim live LLM acceptance. Cases cover positive, negative, inconclusive, unavailable, insufficient-quorum, provider-error, malformed-score, informational and absent panels, attempted runtime downgrade, mixed campaigns, and missing/tampered/duplicate/late evidence. Unit contracts cover preflight inventories, schema requiredness, numeric validation, evidence-root binding and attempt gating.
