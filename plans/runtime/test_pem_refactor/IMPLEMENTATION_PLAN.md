# Core test PEM reuse implementation plan

Reduce repeated PEM file creation in Core tests while preserving cryptographic behavior, trust boundaries, and test independence. Implement the phases below in order, starting with the automatic setup that affects every test under `tests/`.

Status: completed on 2026-12-03 in `ai-agent-eval-harness` for the audited migration
scope. Implementation, targeted qualification, and the final main CI selection
are complete. Unclassified tests
retain synthetic private roots for future audited migrations.

Qualification: all migration batches passed. After correcting database test
storage isolation, the final main CI selection passed with 5,669 passed,
31 skipped, zero failures, and two additional subtests passed. Environment-gated
checks remain skipped as documented. Historical failures, measured savings, and
qualification limits are recorded in [BASELINE_REPORT.md](BASELINE_REPORT.md).

## Repository execution adjustments

This is the Core-only checkout. Enterprise's companion plan is external to this
repository and is not part of execution here. Preserve unrelated working-tree edits.

Use `trust_root(mode)` markers (`shared`, `private`, `empty`, `provisioning`) to
select setup before seeding. Unclassified modules retain synthetic private roots.
The `empty` mode fails on unexpected local provisioning; `provisioning` deliberately
allows the production generator in an empty root. The configuration flag alone
does not disable provisioning for ordinary identities.

Clear inherited `CORE_ARTIFACT_SIGNING_PEM`, `CORE_ARTIFACT_SIGNING_PEM_*`, `AES_PUBLIC_KEY_*`,
`FLIGHT_RECORDER_KEY_PATH`, `AGENTV_STATE_AUTHORITY_KEY`, and `STATE_AUTHORITY_KEY`
before tests bind their own credentials. Apply this to subprocess environment
copies too. Tests for environment precedence explicitly set synthetic credentials.

Guard every shared-root test from fixture setup through teardown. Compare contents
and membership per test, including empty directories, and reject Python filesystem
write attempts with an audit hook (including writes that restore original bytes).
Subprocess writers require private roots because Python audit hooks do not cross
process boundaries. Fail rather than silently accept a mutation.

Measure opens for writing, including `pathlib` and `shutil`, with the opt-in
`tests.pem_metrics` plugin. It records paths/counters only. Record subprocess
limitations; do not equate retained file counts with writes. Use fresh basetemp
directories and fixed `-n 4` for comparisons, plus serial qualification. CI's
`-n auto` is qualified separately and does not replace fixed-worker measurements.

Acceptance uses cached bytes in private roots until its subprocesses are proven
read-only. Algorithm reuse is explicit by role, algorithm, and encoding; generation
and malformed-key tests retain their intended behavior.

## Baseline behavior and scope

Before this refactor, `tests/conftest.py` generated 15 baseline Ed25519 key pairs
into `_CACHED_TEST_KEYS` once per importing Python process. Its function-scoped,
automatic `isolate_trust_root` fixture copied the configured trust root and ensured
that every test had 30 private/public PEM files plus the `system_id.pem` private-key
fallback. It also created a state authority secret file. The principal cost
addressed here is repeated filesystem setup; baseline keys were already cached.

The fixture ran for tests that never use signing and for tests that subsequently
replaced the trust root with another private directory. Workspace copying also
made the fixture depend on whatever keys happened to exist locally.

Core scope includes all suites under `tests/`, including security, property,
functional, performance, integration and UI. `dataproc_engine/tests` has its own
fixture tree and must be checked independently; it does not automatically inherit
`tests/conftest.py`. Enterprise work remains in the separate Enterprise checkout.

## Priority and expected impact

The order reflects confirmed setup breadth. Phase 0 establishes measured savings; later batches within a phase should be sorted by PEM writes avoided, then generation time, then migration effort.

| Phase | Change | Expected impact | Complexity |
| --- | --- | --- | --- |
| 0 | Inventory dependencies and establish a baseline | Required to distinguish reusable readers from hidden writers | Small to medium |
| 1 | Reuse a baseline trust directory per worker for audited readers | Highest confirmed opportunity: replaces 31 baseline PEM files per eligible test with 31 per worker | Medium |
| 2 | Remove key setup from unrelated tests and redundant setup from private trust tests | Removes remaining unnecessary seeding and workspace copying | Medium |
| 3 | Reuse specialized signing and acceptance key material and files | Removes duplicate setup in fixtures that bypass the baseline | Medium |
| 4 | Retain necessary private setups and complete qualification | Smaller remaining savings; protects negative and lifecycle coverage | Medium |

For `R` audited reader tests distributed across `W` workers, the baseline portion can fall from approximately `31 × R` PEM files to at most `31 × W`. Private test directories, specialized profiles, and any other generated artifacts are additional. This is a structural estimate, not a measured runtime improvement.

## Fixture design

Use four explicit fixture roles. Names below are proposed and should follow repository conventions during implementation.

| Role | Scope | Contract |
| --- | --- | --- |
| `test_key_material` | Session within each worker | Provides reusable bytes for named identities and distinct trusted/untrusted roles; no import-time key generation |
| `shared_test_trust_root` | Session within each worker | Writes the immutable baseline once using `tmp_path_factory`; audited readers use these files |
| `isolated_test_trust_root` | Function | Writes or copies only requested identities into a private directory for mutation, public-only trust, or policy tests |
| `empty_test_trust_root` | Function | Creates an empty private directory for no-key and provisioning cases |

Keep configuration and environment binding function-scoped. A session fixture must not depend on function-scoped `monkeypatch` or `tmp_path`. Bind `config.TRUST_ROOT` and the `TRUST_ROOT` environment variable consistently when selecting a root, including values passed to subprocesses.

Share key material and immutable files, while keeping policy JSON, mutable stores, generated artifacts, and identity service state local to each test. Keep existing distinct identity roles distinct; do not replace all identities with one key. Trusted and attacker pairs may be reused across tests, but must remain cryptographically different within a scenario.

Use independent copies for writable files; hardlinks and symlinks would let mutation affect the shared baseline. Do not use Windows permission bits as the only protection against writes. Audit write paths and add a focused check that detects baseline content or membership changes across a representative test group.

## Phase 0 Inventory and baseline

1. Inventory effective fixtures for representative invocations and classify tests as unrelated, signing reader, trust writer, empty-root/provisioning, or specialized algorithm/trust profile. Inspect indirect calls to `IdentityService`, finalization, plugins, publication, and subprocess runners as well as direct PEM references.
2. Record existing identity names, file layouts, flat-file fallbacks, public-only trust, environment precedence, and state authority secret dependencies. Treat `_CACHED_TEST_KEYS` as the starting identity inventory, not proof that every test needs all 15 pairs.
3. Measure actual collected test counts, PEM writes/copies, key-generation calls by algorithm, setup time, total time, and retained PEM file counts separately. Count repeated writes even when they overwrite the same pathname. Keep metrics scoped to a fresh test temp root.
4. Use the same selected tests and worker counts for before/after measurements. Capture a serial baseline and the repository's existing supported xdist configuration. Record pre-existing failures and gated suites separately.

Deliverable: a classification and baseline report in this directory, with candidate batches ranked by measured avoidable writes. Exit when the first reader batch has no unresolved key or policy writes, including implicit provisioning.

## Phase 1 Reuse baseline files for ordinary readers

1. Introduce worker-local session fixtures for key material and the baseline directory. Generate reusable material lazily when fixtures are requested and seed it from synthetic test identities rather than developer workspace keys.
2. Introduce an explicit selection mechanism for audited readers. During migration, keep private setup for unclassified tests. The automatic fixture must choose the shared path before creating or populating a per-test trust directory.
3. Migrate the largest measured reader batches first. Audit ordinary certification, verification, runner, handler, plugin, and contract tests; directory names alone do not establish that a test only reads keys.
4. Preserve required layout and aliases, including the existing `system_id.pem` fallback and state authority secret where consumers require them. Keep mutable policy files out of the shared root.
5. Check the shared baseline before and after migrated groups. A write attempt or unexpected new identity moves that test back to a private fixture until its setup is made explicit.

Exit criteria: migrated groups pass serially and with supported parallel execution; their baseline PEM count scales with workers rather than test count; shared contents remain unchanged. No production identity behavior changes are required.

## Phase 2 Stop unnecessary automatic seeding

1. Move unrelated tests to an empty isolated trust location with provisioning disabled for that test context. Do not leave them pointed at the repository or developer keys when removing seeding.
2. Let tests that already construct private trust directories select that mode before the automatic fixture writes its baseline. Avoid creating 31 unused PEM files before a local fixture replaces `TRUST_ROOT`.
3. Replace the transitional reader selection with explicit fixture dependencies or narrowly scoped fixture composition. Keep a minimal automatic isolation guard if needed, but remove unconditional key generation, seeding, and workspace copying.
4. Remove implicit copying from the live workspace. Tests that specifically verify copying or discovery should construct synthetic source trees and request them explicitly.

Exit criteria: classified unrelated tests create zero PEM files; private-root tests create only their intended files; ordinary reader tests still use the worker baseline. No test can fall back to live workspace credentials.

## Phase 3 Reuse specialized and acceptance fixtures

Rank the batches below by Phase 0 measurements rather than assuming that all local key generation is expensive.

1. Refactor `tests/acceptance/conftest.py::isolated_acceptance_env` to reuse worker-local `system_id` material. Share a trust directory only after confirming the invoked CLI subprocesses do not provision identities or change trust policy. Keep run directories, reports, approval state, and writable runtime files private; otherwise seed a private trust directory from cached bytes.
2. Consolidate repeated valid Ed25519, RSA, and EC material in signing backend, verification envelope, and reference implementation tests. Real key-generation tests retain production generation paths. Distinct algorithm fixtures retain their algorithm and encoding semantics.
3. Extract reusable public-only and distinct attacker material where repeated. Keep private directories for tests that remove anchors or add trust entries.
4. Audit integration/UI fixtures and environment variables that resolve signing paths in child processes. Use absolute worker-local paths without writing shared keys beneath the repository.

Exit criteria: reusable material is generated once per requested role per worker; file reuse is adopted only where immutable; acceptance and subprocess evidence still verifies against the intended keys.

## Phase 4 Preserve special cases and complete qualification

These cases require private filesystem state, specific key relationships, or actual generation. They should not be forced onto the shared baseline.

| Evidence in existing tests | Required behavior |
| --- | --- |
| `tests/unit/core/test_identity.py` generation, provisioning gate, and corrupted-key cases | Start empty or modify private files; generation cases exercise the real generator |
| `tests/unit/core/test_http_observation_signing.py` | Preserve deleted-private-key cases and mismatched signer/public-anchor rejection |
| `tests/unit/core/test_certificate_projection_contract.py` | Preserve explicit public-only trust and missing evaluator anchors without fallback |
| `tests/unit/core/test_core_verifier.py` and `test_golden_verifier_matrix.py` | Preserve path layouts, missing/corrupt files, algorithm rejection, and lookup precedence |
| `tests/contracts/test_release_candidate_hardening_proofs.py` | Preserve distinct attacker keys and path traversal defenses |

Run changed groups first, then the complete Core test selection used by CI, explicitly including any gated acceptance/UI checks needed for modified fixtures. Verify normal and changed test ordering where practical and run the supported parallel configuration. Run DataProc separately if its setup was changed or imports shared support.

Record failures, skips, environment gates, and before/after metrics. Confirm that baseline PEM count is bounded by requested profiles and workers, that mutable tests retain private state, and that no workspace trust files change. Keep cleanup/retention changes separate from reuse metrics so deleted files do not masquerade as avoided writes.

## Delivery and completion

Deliver each phase as a reviewable change with its affected test groups and measured savings. If a group writes shared trust unexpectedly, return it to a private fixture without undoing completed migrations. Avoid a single switch of the existing automatic fixture to session scope.

Completion requires preserved positive and negative cryptographic assertions, no shared trust mutations, zero PEM setup for unrelated tests, no developer-key dependency, and a recorded reduction in PEM writes under equivalent test selections. Timing improvements are reported only when measured. Production signing, provisioning, tenant boundaries, and trust resolution semantics remain outside this refactor.
