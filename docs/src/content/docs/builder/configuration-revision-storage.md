---
title: Configuration revision storage
description: Compose transactional persistence without replacing Runtime configuration policy.
---

`ConfigurationRevisionService` owns acceptance, deployment acknowledgement, worker
observation and rollback. Applications select persistence with
`ConfigurationRevisionService(store=selected_store)`. The neutral protocols and typed
outcomes live in `agentv_runtime.interfaces`; Core has no database dependency.
Passing both `store` and `storage_root` is rejected. An injected provider failure or
missing record never selects another store. Applications own injected providers;
the service does not close them.

## Scoped transactions and activation

A transaction binds all four verified scope tags: `org_id`, `tenant_id`,
`workspace_id` and `active_environment`. Its records, acceptance ordering, desired
head and active pointer form one coherent snapshot. Writers must serialize or
compare the snapshot generation at commit. Returned records are detached; transaction
views cannot be reused after exit. Desired bindings are immutable after acceptance.

Each accepted revision becomes the desired head in committed sequence order. Only
that head can become active after the declared target cohort fully converges.
Historical observations remain durable without reactivating a superseded revision.
A failed head cannot cause an older pending revision to be selected. The active
pointer identifies the last successful promotion; inspect current observations to
assess fleet health. Rollback creates a new desired revision and requires fresh
observation; it never rewinds history. A supplied expected base checks the active
revision transactionally. Omitting it permits an unconditional new desired revision.

`get_pending_or_active_revision` considers the current eligible head for the worker,
otherwise the last active revision, from one snapshot. It does not scan historical
pending revisions. Resume instead reads the original revision binding from the
selected run store's authoritative execution manifest. It verifies the scope,
revision ID and desired fingerprint, then resolves the persisted inputs and checks
the effective configuration hash against the checkpoint. Missing or inconsistent
evidence fails closed without selecting the current head.

## Managed documents and authorized resume

A managed document's desired fingerprint identifies its payload. The effective
configuration hash identifies the final resolved runtime settings. They are separate
bindings: run overrides can change runtime settings while preserving the desired
document. The shared resolver combines both inputs and rejects replacement of the
managed policy, including changes introduced by mandates or later resolution.

Resume captures the validated revision and inputs before the existing approval
owner validates and atomically consumes authorization. Pure prevalidation does not
report observations or promote revisions. Invalid authorization therefore leaves
shared revision state unchanged. After authorization succeeds, consumption must
produce the same effective hash before execution proceeds. An observation of a
historical revision cannot promote it over a newer desired head.

A failure after authorization preserves consumption. The runner records
`configuration_reconciliation` in recovery manifest evidence while retaining the
original execution binding. Inspect the failure's `recovery_evidence` and
`recovery_locator`; a failed recovery write is reported separately. Do not retry
the consumed authorization or infer that configuration was reverted. Reconcile the
runtime effect and obtain a new explicitly authorized recovery action.

## Failures and runtime reconciliation

Missing scoped records return absence. Corrupt evidence, stale-write conflicts,
unavailable storage and uncertain commits have distinct typed outcomes. Broken
pointer targets are corruption, not absence. A commit receipt binds an opaque commit
identity to its generation and mutation digest. Use `store.read_commit(scope, id)`
to reconcile an uncertain publication, including when another writer has since
changed the active pointer. Receipt absence alone does not prove rollback while
the original outcome remains unresolved. Do not blindly retry the transition.

Runtime reloads are external effects. A failed observation write cannot revert a
worker that already reloaded. The deployment adapter raises
`RuntimeObservationPersistenceError` with `recovery_evidence`: scope, revision,
worker observation, commit identity and persistence outcome. Retain this evidence,
read back the selected store and obtain fresh worker evidence when needed. Only
claim durable adoption when observation and activation eligibility are proven.
Historical re-reporting cannot authorize reactivation. Runtime rollback requires
a separately requested new revision.

The runner performs configuration selection/reload/reporting off the event loop.
Cancellation waits for its owned operation to finish before releasing its owners;
borrowed stores remain open for surviving invocations. A configured provider must
bound its connection, lock and I/O waits. Cancelling an await does not forcibly stop
a thread or a stalled kernel call.

## Local filesystem reference adapter

Without an injected store, the service deliberately selects
`FileConfigurationRevisionStore` under `storage_root`, or the configured revisions
directory. Exact canonical scope hashes avoid basename, separator and case aliases.
Immutable desired and observation blobs are flushed before publishing one scoped
index atomically. An observation reuses historical desired blobs; it does not rewrite
their payloads. Unreachable blobs from interrupted publication are not committed
evidence. Commit receipts remain available for readback after subsequent writes.

Directory-keyed thread gates and stable OS lock files serialize separate service
instances and processes. One acquisition deadline covers both gates and OS locks.
Nested same-thread ownership releases the OS lock only at outermost exit. Unrelated
scopes do not share a global transaction lock. Local filesystem qualification does
not establish shared/NFS or production database HA guarantees. Kernel/filesystem I/O
cannot be forcibly preempted; resource owners must await outstanding work.

## Explicit legacy import

Old revision directories are not read as a fallback or migrated on startup. Use
`store.import_legacy(source, scope, revision_order=[...], active_revision_id=...)`
only after reviewing source ownership and ordering. Provide the complete ordered ID
list; timestamps do not authorize activation order. Every source record must bind
the exact verified scope. Confirm the existing active pointer and fingerprint.
Mixed scopes, colliding legacy ownership, malformed records, incomplete ordering
and unproven pointers fail closed. Import preserves source files and refuses an
existing destination. Do not guess ownership from a legacy directory basename.

Enterprise adapters additionally need shared transactional storage, four-tag RLS,
recoverable document/lifecycle publication and deployed qualification. The Core port
alone does not establish those guarantees.
