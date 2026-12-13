# Walkthrough capabilities and migration

The retained curriculum uses real installed Runtime entry points. This record scopes the demonstration; it does not certify the whole product or the eleven-item release contract.

| Capability | Interface and observable check |
| --- | --- |
| Scenario validation | `eval_runner.loader.validate_scenario_schema`, `compile_workflow`, `compile_evaluation_plan`; invalid inputs rejected before execution. |
| Local execution | `agentv run --protocol local --execution-mode live`; a real subprocess calls a loopback TLS synthetic ledger. |
| Business state parity | `SessionStateParityVerifier` with HTTPS `authority:ledger` assertions; independent pre/post ledger reads, authenticated read credential and explicit authority allowlist. |
| Identity and evidence | `TraceVerifier.generate_key_pair`, Runtime event/finalization signing, provider-owned run manifests. Local unencrypted keys are development-only. |
| Certification | Actual `agentv certify`; no caller score/status overrides or fictional registry. |
| Independent artifact process | `VerificationAuthority.verify_package` against separately pinned public-key-only trust; same Runtime implementation, not an independent verifier implementation. |
| Release enforcement | Actual `agentv verify` and `agentv gate`; passing exits 0, tampered/missing evidence exits 1. Not an arbitrary YAML metrics gate. |
| Tool restrictions | Actual `ToolSandbox` and `BasicFieldPolicyEvaluator`; declared synthetic tool permitted/denied with unchanged protected state on denial. No OS isolation claim. |
| OSS API authorization | Real Console certificate route returns 401 without authentication; no local PBAC database. |
| Durable approvals | Actual pending request/checkpoint and separate-process resolution/resume through provider-bound `DefaultRunner`; rejection through CLI. No real human identity assertion. |
| Conditional loops | Runtime retry predicate and max visitations; actual service review counter, exhaustion and event-derived diagram. No independent multi-agent identity claim. |
| Native import | Retained synthetic recording authoring flow invokes actual `import-drift`; no deterministic replay or state-verification claim. |
| Local PQC | Native `IdentityService` local provider and `PQCSigningBackend`, real ML-DSA-65 keys, pinned public trust and verification without the private key. No credentials or remote service required. |
| Optional PQC 3PP | Actual `PQCSigningBackend` and `IdentityService` CycleCore adapter; opt-in, installed extra, API key and externally trusted public key required. Provider/network-dependent and separately reported. |

Mutation variants are generated before the separate evaluation step. The CLI
rejects invalid variants before persistence and records an effective seed and
canonical identity; the walkthrough does not infer verified fault delivery from
changed text or a generated file. See [generation semantics](../docs/src/content/docs/evaluator/mutation-generation.md).

## Isolation and configuration

Every invocation uses a fresh working directory. Child `PYTHONPATH` pins this checkout; `PROJECT_ROOT`, `TRUST_ROOT`, `RUN_LOG_DIR`, `REPORTS_DIR` and `AGENTV_CONFIG_DIR` are set before Runtime import. `PYTHON_DOTENV_DISABLED=1` prevents repository dotenv loading. A small allowlist of operating-system environment variables is inherited. Credentials are supplied to the child only for an explicitly opted-in optional CycleCore exercise. Provider/default configuration is resolved by this Runtime checkout, not rewritten in repository-level `eval_config.json`.

The manifest, finalization and command logs bind execution to source and observed results. Scenario/configuration input hashes are recorded by Runtime; helper source hashes and interpreter are recorded by the guide. Local TLS, signing and API keys are synthetic lab credentials stored under the work directory. Keep its `private/` folder local. Loopback TLS observation is independent of the agent's success response, not a claim of a separately deployed production tester authority.

## Advanced and specialist interfaces

| Capability | Executed integration |
| --- | --- |
| Independent agents | Explicit `DefaultRunner` composition routes to three separate processes with independent signing identities; signed authorization and commit receipts are verified before handoff. Tampered handoffs fail without ledger changes. |
| Deterministic replay | `VerificationAuthority` verifies source evidence; `reconstruct_results_from_events` runs twice and its complete projections match; actual `agentv replay` reconstructs the recorded run. This is evidence replay, not model/production-state reexecution. |
| Multi-protocol batch | A consumed tutorial manifest dispatches actual local/HTTP/socket adapters. HTTP 503 retry succeeds only with explicit idempotency; unmarked POST failure is preserved. |
| Pack lifecycle | Real local `agentv install`, catalog queries, version/content inspection, same-version archival hash comparison and bad-checksum refusal. Distinct versions coexist. |
| Extraction | Actual Dataproc file/heuristic pipeline, strict output validation and JSONL conversion load an actual CRM simulator; an observed operation changes its loaded state. Source remains explicitly fictional. |
| Translation | Real structured `spec-to-eval`, schema/compiler validation, recorded assertion review and actual business execution. No free-form LLM translation claim. |
| Calibration and judges | Real local Ollama evaluations on distinct actual source runs; direct Runtime policy-judge disagreement; explicit trace-bound label review and held-out metrics. Unreviewed data cannot produce human-reviewed calibration. |
| Diagnosis | Actual Runtime trace reconstruction/triage plus failed oracle IDs, expected/observed values, source sequence and hash; causal attribution and severity stay unresolved without evidence/policy. |
| Optional CycleCore | Native Runtime signing plus separately pinned-key SDK and local ML-DSA checks; external required-PQC profile, tamper/substitution tests, optional historical-anchor verification and repeated timing samples. Live acceptance requires real credentials/artifacts. |

The unscoped `hitl-resume` CLI rejected provider ownership in testing. Approval still uses the actual provider-bound runner in another process. Conditional retry fixtures accept pending as an intermediate state; failed required assertions are not retroactively relabelled as passes.

The installed Runtime calibration console mislabels Pearson as Rho and optimized F1 as baseline F1. The walkthrough executes that API while reporting explicitly defined held-out metrics separately. Runtime `Weighted_Average` does not consume unequal judge weights; no such behavior is claimed. The earlier audit observed FAIL/INCONCLUSIVE consensus alongside positive successful-attempt counts. Native required consensus now uses the typed required-oracle path, persisted vote evidence and certification/verification enforcement. See the [consensus contract](../docs/consensus-gating.md). Historical audit artifacts retain the original discrepancy. These are recorded capability boundaries, not walkthrough-local simulations of missing Runtime features.

The [specialist guides](specialist-tracks/README.md) replace the retired demonstrations. The withdrawn legacy phase folders and entry points have been removed. The retained native recording importer lives in `specialist-tracks/trace-importer/`. Fabricated commercial benchmarking remains removed by design.

## Acceptance limits

The local P1 runner executes genuine specialist integrations and actual local judges, plus refusal of unreviewed calibration and crypto/review integrity tests. Its explicit automation-test review scope cannot masquerade as human-reviewed calibration. User-authored human labels remain a deliberate workflow input, as requested.

CycleCore's naming discrepancy is now checked with independent local cryptography against actual bytes rather than accepted as a label. The verifier/profile implementation and local cryptographic tests are present; live CycleCore conformance, CycleCore hybrid acceptance and provider historical evidence still require credentials and independently trusted keys. Missing credentials are never counted as passed provider tests.

Clean dependency installation, browser-driven inspection and learner timing remain outside these P1 implementation results. No release automation or CI configuration is added. See the [current syllabus](README.md) and [exercise manifest](manifest.json).

Local PQC uses the same native provider discovery/signing mechanism as CycleCore. The local walkthrough verifies actual hybrid certificates, detached proofs and optional historical anchors; it is not substituted for a CycleCore result. Local private PEM keys use filesystem protection, with no hardware isolation or FIPS validation claim.
