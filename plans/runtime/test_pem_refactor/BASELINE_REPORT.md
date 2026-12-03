# Core PEM reuse execution evidence

Repository: `ai-agent-eval-harness`. Date: 2026-12-03 (Asia/Calcutta).

## Changes implemented

- Lazy worker-session material cache preserves independent identity/attacker roles
  and Ed25519, RSA-2048, and P-256 algorithms. Automatic trust setup no longer
  generates keys during collection.
- Shared baseline directory is requested by audited readers only. Every reader
  is guarded from setup through all function-fixture teardowns. The original
  baseline remains protected between tests and through dependent higher-scope
  fixture teardown. Content and
  directory membership are checked; Python write attempts, including native
  Windows `CopyFile2`, fail even when the caller catches the immediate exception.
- Empty-root modes remove key setup from audited unrelated modules. Unexpected
  ordinary-identity provisioning raises pytest's fail-fast exception; setting
  `ALLOW_SYSTEM_IDENTITY_PROVISIONING=False` alone would not enforce this.
- Explicit private-profile fixtures select empty isolation before local seeding.
  Public-only profiles omit private files and the flat private-key fallback.
- Acceptance and imported finalization fixtures cache material while retaining
  private writable roots. Envelope signers preserve distinct keys even when two
  signers in one test use the same identity string. Remote signer state remains
  function-scoped.
- Unclassified tests retain synthetic private baseline roots. Workspace copying
  is removed from normal fixture execution. Inherited inline keys, public-key
  overrides, explicit signer paths, and state-authority secrets are cleared;
  tests can explicitly bind synthetic values afterward. PQC client state resets
  per test.

## Measurement method

`MEASUREMENT_SELECTION.txt` fixes the 148-test comparison selection. The optional
`tests.pem_metrics` plugin counts PEM opens for writing plus file-copy operations
and generation calls by algorithm. It suppresses double counting when a copy
also emits an open event. Windows `shutil.copy2` uses `_winapi.CopyFile2`, which
must be counted independently of `open` and `shutil.copyfile` events.

`original_trust_fixture.py` is the original HEAD automatic fixture extracted
before modification, without pytest registration. The `--pem-baseline-fixture`
option restores only that fixture for an A/B run: selected tests and specialized
fixtures remain identical between the compared runs. It is measurement support,
never part of normal test execution. Its original workspace-copy behavior is
deliberately retained for that baseline.

Earlier exploratory measurements omitted native Windows copies. Their write
counts are invalid and excluded from the comparison. Exploratory runs still
provide pass/fail evidence.

Raw per-worker reports and fresh test directories are ignored locally under
`measurements/` and `temp-*/`. No key contents are recorded in reports. Successful
write/copy paths are counted in normal runs; failed opens/copies also emit audit
events, so the metric describes attempted write operations if failures occur.
Child process I/O and native extensions other than the audited Windows copy API
are outside these process-local counts. CLI/acceptance measurements must not be
interpreted as complete child-process write inventories.

## Fixed four-worker comparison

| Measure | Original automatic trust setup | Refactored setup |
| --- | ---: | ---: |
| Tests | 148 passed | 148 passed |
| PEM writes including copies | 5,270 | 214 |
| PEM copies | 5,032 | 0 |
| Worker baseline files | Per test, plus copied workspace extras | 31 per participating worker |

Reduction: **5,056 writes/copies (95.9%)** under the same selected tests and four
workers. The original workspace contributed more than the minimum 31 PEMs, which
explains why measured savings exceed the plan's baseline-only structural estimate.
The refactored count includes private finalization profiles and explicit files
used to test path-based signing. No cleanup is included in these savings.

Both runs passed. Recorded wall times are affected by other concurrent test runs
and filesystem load; no controlled runtime improvement is claimed. Session-wide
generation counts include controller startup for the original fixture snapshot;
they must not be confused with worker-only counts.

## Reproduction

From the repository root, using the active environment:

```powershell
python -m pytest @plans/runtime/test_pem_refactor/MEASUREMENT_SELECTION.txt -n 4 -q -p tests.pem_metrics --pem-baseline-fixture=plans/runtime/test_pem_refactor/original_trust_fixture.py --pem-metrics=plans/runtime/test_pem_refactor/measurements/before --basetemp=plans/runtime/test_pem_refactor/temp-before
python -m pytest @plans/runtime/test_pem_refactor/MEASUREMENT_SELECTION.txt -n 4 -q -p tests.pem_metrics --pem-metrics=plans/runtime/test_pem_refactor/measurements/after --basetemp=plans/runtime/test_pem_refactor/temp-after
```

Use fresh, distinct basetemp locations for each run. Repeat without `-n 4` for
serial comparison. Ruff validation uses `ruff format .` and `ruff check .`.

## Qualification status

- Initial serial selection before refactoring: 148 passed.
- Serial selection after refactoring: 148 passed, 121 PEM writes/copies.
- Fixed four-worker comparison: 148 passed before and after.
- Focused fixtures, identity lifecycle, configuration and input-policy checks:
  65 passed. Final trust-fixture regression selection: 13 passed, including
  native Windows copy protection and independent private profiles.
- Reversed module order with `-n auto` and `PYTEST_XDIST_AUTO_NUM_WORKERS=4`:
  148 passed.
- Repository Ruff: all checks passed; the latest format run left 938 files unchanged.
- Original Core/contracts/golden baseline: 3,566 passed, two failed. Failures:
  `test_core_simulators.py::test_database_simulator_delete_untracked_and_multiple_rows`
  (read-only SQLite audit database), and
  `test_file_lock.py::test_whole_acquisition_deadline_and_unrelated_scope_progress[True]`
  (ten-second event timeout). Both occurred before the fixture refactor.
- Acceptance/UI/extension-host selection: 74 passed, six skipped. All skips require
  the independent external acceptance oracle, which was not configured.
- Security: 39 passed.
- Additional migration batch: 1,845 passed. This includes 1,617 additional
  empty-root cases, 136 additional reader cases, and 92 private verifier cases.
- Final shared-root guard and all audited reader modules: 214 passed, including
  changes between tests and writes through a pre-existing handle.
- Full scenario/property/performance selection: 5,048 passed, zero PEM writes,
  zero automatic PEM setup, and zero key-generation calls. Latency benchmarking
  was disabled for this fixture qualification; no latency SLA claim is made.
- Earlier main CI selection: 5,663 passed, 31 skipped, three failed; two additional
  subtests passed. The SQLite failure matches the original baseline. The other
  two failures were subprocess deadlines (worker-pool evaluation: 30 seconds;
  independent scenario-update processes: 20 seconds).
- Focused reproduction of both deadline cases with the original automatic trust
  fixture: two passed. A four-worker rerun with the refactored fixtures: both
  deadline cases passed; the known SQLite case failed again.
- HTTP observation/private-root binding plus final fixture regressions: 37 passed.
  Public-only default profile check: one passed, with private keys, flat private
  fallback, and symmetric state-authority secrets omitted.
- Final adapter/handler/console migration batch: 1,313 passed. The same 1,313
  recorded cases created 40,703 baseline PEMs during the earlier main run and
  zero PEMs after selecting empty roots. All four workers reported zero PEM
  setup. Ten in-memory RSA generation calls remained, preserving those tests'
  actual algorithm behavior.
- Final ordinary Ruff commands with the repaired cache junction: 938 files left
  unchanged by `ruff format .`; `ruff check .` passed.

The earlier main qualification started before the later marker batches. Those batches
and the final shared-root guard were validated in their own subsequent runs;
the main run's raw write total is not a final-tree optimization measurement.
That earlier run was not green because of the recorded SQLite error and deadline
failures. The final run after the storage fix and all marker migrations is
recorded below. Environment-gated checks remain distinct from passing tests.

`INVENTORY.json` records the original 3,568-test module inventory. Its original
write-open counters exclude native copies and are explicitly labeled lower
bounds. `MEASUREMENTS.json` contains the valid fixed-selection write comparison.
`RETAINED_COUNTS.json` records file counts separately: the original broad run
retained 127,198 PEMs, versus 5,270 and 214 in the focused four-worker A/B trees,
and 121 in the focused refactored serial tree. Completed temporary trees were
removed only after these counts were recorded. Deletions do not contribute to
avoided-write savings.

The additional batch results are in `FINAL_BATCH_RESULTS.json`, with its exact
selection in `FINAL_BATCH_SELECTION.txt`. The second batch's total 478 PEM writes
include necessary private verifier files and 93 baseline PEMs in three workers
that requested the shared profile. Audited shared profiles recorded zero writes.
The final guard regression run deliberately writes private test profiles; its
private-root counters must not be interpreted as mutations of the shared root.

DataProc has an independent conftest tree and imports none of the new support.
Its fixture setup was inspected and left unchanged.

## Ruff cache junction repair

The existing `.ruff_cache` junction targeted
`V:\workspaces\ai-agent-eval-harness\ruff_cache`, whose directory was missing.
The target directory was recreated and the junction restored to that exact path.
Ordinary cached Ruff commands were then verified successfully.

## Follow-up: SQLite test storage isolation

The reproducible SQLite failure came from a database test with no assigned
`terminal_jail`, which selected shared `.tmp/state.db`. Two database cases now
assign their pytest `tmp_path` as the jail. The reconstruction case additionally
checks the expected Alice/Bob rows and the retained untracked-delete audit event.
Production database permissions and simulator behavior were unchanged.

Focused database qualification: seven passed, 40 deselected. Ruff formatting and
lint checks passed for the modified test module.

## Final main CI qualification

The fresh main CI selection after the database fix and all completed migrations
passed: **5,669 passed, 31 skipped, zero failures, and two subtests passed**.
The run used four workers, `OTEL_SDK_DISABLED=true`, and the external Dev Drive
temporary-storage profile documented in `tasks/lessons.md`. Its observed wall
time was 36 minutes 54 seconds. Storage and concurrent load differed from earlier
runs, so this duration is not a measured causal speedup from PEM reuse alone.

The selection covers `tests/` with the existing CI exclusions for security, UI,
extension-host contracts, and the conditional scenario corpus. Security and
acceptance/UI/extension-host checks, and the full schema/property/performance
selection, passed separately as recorded above. The 31 skips include unavailable
external oracle/provider credentials, opt-in certification/packaging gates, and
the missing optional CrewAI dependency; these checks are not reported as passed.

## Remaining migration policy

The default for new or unclassified tests remains private. Moving a module to
`trust_root("shared")` requires auditing provisioning, policy writes, subprocesses,
and teardown behavior. `trust_root("empty")` is appropriate for tests that do not
need baseline credentials; real lifecycle tests use `trust_root("provisioning")`.
Tests requesting the explicit trust-root fixtures select the corresponding mode
before setup; private profile factories write only the requested identities.

This execution does not claim that every unclassified test is unrelated or that
every private-root migration is complete. Retain safe isolation rather than
moving unknown writers onto shared files. Follow-up batches should use the
recorded inventory and measured avoidable writes to justify each migration.
