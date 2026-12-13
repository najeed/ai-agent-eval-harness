---
title: Explicit execution composition
description: Bind providers, plugins, transports and durable state to an execution.
---

Use an explicit runner when embedding AgentV in a service that runs evaluations
concurrently. The canonical path remains `handle_run` -> `run_evaluation` ->
`DefaultRunner` -> `SessionManager`; composition does not introduce another evaluator.
The standalone CLI retains its reference composition when no runner is supplied.

```python
from eval_runner.handlers.evaluation import handle_run
from eval_runner.plugins import PluginManager
from eval_runner.runner import DefaultRunner

plugins = PluginManager(explicit=True)
plugins.register_factory(
    "policy", PolicyPlugin, stateful=True, fork_policy="copy",
    configuration={"policy_revision": "reviewed-revision"},
)
plugins.seal()
runner = DefaultRunner(
    run_store=run_store, artifact_store=artifact_store,
    checkpoint_store=checkpoint_store, approval_store=approval_store, plugin_registry=plugins,
    adapters={"http": approved_http_adapter},
)
status = await handle_run(args, runtime_metadata=runtime_metadata, runner=runner)
```

`PolicyPlugin` is an application implementation. Factories must construct a new
instance on each invocation. Explicit registries reject direct instance registration
and ad-hoc file loading, and skip entry-point, persistent-registry and TTL discovery.
The adapter mapping is copied and frozen when the runner is constructed.
Explicit sessions reject dynamic `on_discover_metrics` overrides, which would
mutate the process-global metric registry. Configure stable metrics at host startup;
a scoped dynamic metric registry would need a separate contract. Agent
commands, socket addresses and runtime context flow through arguments and invocation
context; the explicit handler does not rewrite process environment or seed global
`random`. Store destinations come from the runner. Explicit handlers reject ad-hoc `--plugins`
and CLI log-directory/per-run/master-log overrides; configure those destinations
on the selected stores.

## Plugin ownership

| Boundary | Ownership and hooks |
| --- | --- |
| Runner template | Sealed factory declarations and non-secret configuration; no active mutable plugin instances. |
| Run invocation | Fresh registry instances; `before_evaluation` and run-level metric hooks, or `on_resume` after restoring durable run state. Closed when the invocation ends, suspends, fails or is cancelled. |
| Attempt/session | Fresh plugin instances for each attempt, bound through optional `bind_execution(session)`; session hooks and interceptors use these instances. No shallow instance copy. |
| Fork | Fresh instances and transient bindings. `copy` restores declared JSON state; `fresh` starts without parent state; `reject` refuses the fork. |
| Resume | Reconstruct factories from trusted configuration; verify implementation/configuration identities and restore declared state from the checkpoint. Never reuse an old connection, span, token or session object. |

Declare `stateful=True` only with `export_state()` and `restore_state(state)` codecs.
State must round-trip through JSON without NaN or transient objects. Stateless plugins
still get fresh instances and may own transient resources. A reused factory instance,
missing codec, mismatched registry/configuration or unsupported fork fails explicitly.
Optional `cleanup()` runs once for each managed instance; cleanup failures are visible.
The runner preserves the existing hook call sites; this repair does not activate
legacy file-based reporting hooks or unowned notification tasks.
Synchronous explicit hooks execute inline, propagate failures, and must not block on
network I/O or mutate process-global execution state. Application factories are trusted
composition code, not a sandbox for arbitrary plugins.

## Events, transport and randomness

Each explicit invocation owns an event emitter and recorder bound to its selected
stores. Required persistence failures propagate; successful and suspended streams use
the existing durable capture receipts. Foreign ambient recorder listeners do not
select stores for this event stream. The local telemetry bridge uses the host's
configured tracer provider; configure the shared exporter once during application
startup. Per-run cleanup does not shut down the host provider.

With no `session_pool`, the runner creates and closes its own native adapter pool.
An injected pool is borrowed and must be closed by its host after all users finish.
Adapters must accept the provided `session_pool` (directly or through `**kwargs`) to
participate in this lifecycle. Cancelling one invocation does not close another
invocation's pool or a borrowed pool.

Each attempt and each execution-node branch has an independent `random.Random`
stream. Adapter consumers receive `turn_ctx.rng`; plugin consumers use the bound
session's `rng`. Explicit forks derive streams from the seed and branch identity.
Use stable explicit branch IDs when branch scheduling could vary. Global RNG calls
inside application plugins or third-party SDKs remain the application's responsibility.

## Checkpoint and fork operations

The existing JSON checkpoint includes `composition_state` version 1: run/session
plugin identities and state, attempt cursor and completed attempt results, RNG states,
branch identity and fork counter. Existing run, attempt, scenario and config bindings
remain authoritative. Resume with the reconstructed runner and the provider-loaded
checkpoint through the existing `runner.run(..., resumption_checkpoint=checkpoint)`
boundary. Resume does not repeat `before_evaluation`; use `on_resume` for transient
reinitialization. Run-level plugin RNG state is restored alongside node streams.
Legacy checkpoints without explicit composition state are rejected
on this path; there is no state-inference compatibility layer.

`session.fork(history, {}, branch_id="candidate-a")` constructs isolated plugin state
and a fresh random stream within the same run. Each explicit session uses its own
attempt-specific scratch jail, so child teardown cannot remove its parent jail. Tool/sandbox snapshots must be forked
through their sandbox provider. Built-in physical database/Git/browser/terminal
simulators reject checkpoint, fork and replay; JSON composition state does not
restore physical resources. Supported dictionary simulator branches own distinct
resource directories. Nonempty raw `sandbox_state` is rejected by explicit
session forks rather than treated as a durable session checkpoint. The caller owns
unused child-session cleanup; executed sessions clean up through normal teardown.

The controlled acceptance suite is
`tests/unit/core/test_explicit_execution_composition.py`. It exercises the real
handler, engine, runner and session with distinct stores; isolated seed baselines;
native HTTP cancellation/failure with owned and borrowed pools; declared fork state;
and a fresh-process JSON checkpoint resume. It does not establish deployed tenant
isolation, production HA or external-provider acceptance.


## Approval ownership and resume

Inject the public `ApprovalStore` together with `CheckpointStore`. The runner captures
both for each invocation; dependency updates apply to later invocations. Sessions,
attempts and forks keep the captured providers. The convenience `run_scenario` helper
forwards them whether it creates a runner or updates a supplied runner. Borrowed
stores remain open after completion, failure and cancellation. Reconstruct providers
from trusted application configuration in a new process; never serialize live stores,
connections, credentials or telemetry tokens into checkpoints.

The runner owns approval-gated resume. Before reopening the run or executing work it
validates the run, verified scope, exact persisted checkpoint, approval token, task,
manifest, scenario and canonical action-payload bindings, decision, expiry, revocation
and prior consumption. It then uses the selected provider's existing atomic
`consume_request` method once. Missing/error results never select another provider.
Scoped reads and consumption receive the verified `ScopeToken` explicitly.

Both session gate checks require the private authorization from that invocation.
A raw token or an `APPROVED` status cannot authorize a gate. The authorization matches
its own successful consumption; another invocation, attempt, fork or action cannot
reuse it. The in-process backend delegates consumption and ordinary lifecycle reopening
to the same runner boundary. Review decisions are immediately durable in the approval
ledger and policy hooks; canonical `approval_resolved` trace evidence is emitted by
the authorized resumed runner, rather than manufacturing or opening a trace during review.

A new resume request after consumption is a replay and fails. A later failure never
clears consumption. A crash after consumption requires a newly reviewed authorization
and explicit recovery; automatic replay is intentionally unavailable. Applications may
replay their own durable transport receipt without invoking Runtime again.

`tests/unit/core/test_approval_composition.py` verifies real selected stores with
identical token names and conflicting decisions, an ambient approved decoy, binding
rejection before consumption, concurrent single consumption, captured providers across
overlapping attempts/forks and dependency updates, and cancellation ownership. The
explicit-composition suite resumes a native approved checkpoint in a fresh process.
These are controlled Runtime checks, not deployed infrastructure qualification.
