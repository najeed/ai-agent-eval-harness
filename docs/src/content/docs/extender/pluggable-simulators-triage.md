---
title: Pluggable Simulators & Triage Classifiers
description: Customizing execution containment, action interception, and forensic triage.
---

AgentV provides clean, zero-touch hook interfaces to customize tool isolation boundaries, decorate simulator behaviors, and implement custom failure diagnostics.

---

## 🔌 1. Simulator Middleware

`SimulatorMiddleware` allows intercepting, mutating, or decorating actions executed on a simulator (e.g. introducing simulated latency, rate limiting, logging, or custom mocking).

### Interface Definition

To create a middleware, subclass `SimulatorMiddleware` and implement `process_action`:

```python
from eval_runner.simulators import SimulatorMiddleware, BaseSimulator
from typing import Any
from collections.abc import Callable, Coroutine


class LatencySimulationMiddleware(SimulatorMiddleware):
    async def process_action(
        self,
        simulator: "BaseSimulator",
        action: str,
        params: dict[str, Any],
        next_call: Callable[[], Coroutine[Any, Any, dict[str, Any]]],
    ) -> dict[str, Any]:
        import asyncio

        # Pre-execution: Simulate network latency
        await asyncio.sleep(0.5)

        # Invoke the core handler or next middleware in chain
        result = await next_call()

        # Post-execution: Augment response metadata
        result["latency_simulated"] = True
        return result
```

### Registration

Middlewares can be registered dynamically on any simulator instance:

```python
sim = BaseSimulator()
sim.register_middleware(LatencySimulationMiddleware())
```

---

## 🔒 2. Pluggable Jail Providers

All terminal execution simulators delegate physical command execution to a pluggable execution jail provider implementing the `BaseJailProvider` interface.

### The `BaseJailProvider` Interface

```python
from abc import ABC, abstractmethod
from typing import Any


class BaseJailProvider(ABC):
    isolated = False

    @abstractmethod
    async def execute_command(
        self, cmd: str, cwd: str, env: dict[str, str], timeout: float
    ) -> dict[str, Any]:
        """Execute using the containment enforced by this provider."""
        pass

    @abstractmethod
    async def cleanup(self, run_id: str) -> None:
        """Teardown and clean up execution sandbox resources (e.g. Docker containers)."""
        pass
```

### Swapping Jail Providers

The default `SubprocessJailProvider` executes on the trusted host and does not provide OS isolation. Terminal commands are denied unless a trusted installed provider enforces isolation (`isolated = True`), or the administrator explicitly selects the `trusted_host` execution profile. Setting the capability flag alone does not implement containment: providers must enforce filesystem, network, process and resource limits and pass their containment tests.

```python
from eval_runner.simulators import TerminalSimulator
from my_deployment.jails import IsolatedJailProvider

# IsolatedJailProvider is an application-supplied, tested implementation,
# not a built-in Core backend. It must implement execution and cleanup.
sim = TerminalSimulator()
sim.set_jail_provider(IsolatedJailProvider())
```

`SubprocessJailProvider.cleanup()` clears tracking metadata; it does not implement
container teardown or termination of arbitrary descendant processes.


---

## ⏳ 3. Deterministic Quiescence

Simulators executing asynchronous background threads, caching database connections, or flushing file buffers can implement the `quiesce()` method to ensure the environment is fully settled before the Core performs assertions or state verification.

### Interface Definition

To implement quiescence, override the `quiesce` coroutine on your simulator:

```python
import asyncio
from eval_runner.simulators import BaseSimulator


class BackgroundSimulator(BaseSimulator):
    def __init__(self, config=None):
        super().__init__(config=config)
        self.pending_tasks = set()

    async def quiesce(self):
        # Handlers must add their background tasks to this collection.
        await asyncio.gather(*tuple(self.pending_tasks))
```

Settle required writes before observation. Disposing an in-memory database
connection is not a substitute for quiescence: it can destroy the state to be read.


### Quiescence Timeout Guard
To prevent a slow or hanging custom simulator from blocking the main execution pipeline, the Core tool sandbox wraps all `quiesce()` invocations in a **5.0-second timeout guard** (`asyncio.wait_for`). A timeout or failure returns `SIMULATOR_OBSERVATION_INVALID`, preserves the action outcome separately, and invalidates required state observations. The action is never retried to recover an observation.

---

## 📦 4. Memory Partitioning (ShimResultProxy)

Built-in simulator result wrappers expose guest data through `ShimResultProxy`.

### Encapsulation Rationale
`ShimResultProxy` exposes approved dictionary keys and stores explicitly supplied
metadata separately. Known business fields (including issue IDs and search results)
are normalized under `payload`, preserving values needed by follow-up actions.
Unknown top-level fields are omitted; new simulators should return business data
under `payload` directly. Arbitrary nested payloads are not automatically sanitized.
The metadata accessor is an in-process convention, not an access-control boundary
for untrusted Python code holding the object.

### Usage Example
```python
from eval_runner.simulators import ShimResultProxy

raw_result = {"status": "success", "message": "Written", "keys": "secret_key_data"}
secure_metadata = {"signing_key": "ed25519_bytes"}

proxy = ShimResultProxy(raw_result, metadata=secure_metadata)

# 1. Guest agent only has access to standard keys
print(proxy["status"])  # "success"
print("keys" in proxy)  # False (metadata keys are stripped from the dict view)

# 2. Forensic verifiers retrieve metadata securely
print(proxy.get_secure_metadata())  # {"signing_key": "ed25519_bytes"}
```

---

## 🔬 5. Pluggable Triage Classifiers & Witnesses

The failure attribution layer supports custom classifiers and lazy witnesses to verify state invariants after execution completes.

### Unified Schemas

#### `TriageContext`
Wraps the evaluation run history and raw tool outcomes:
* `conversation_history`: List of messages (`list[dict[str, Any]]`)
* `task_result`: Evaluated execution result metadata (`dict[str, Any]`)

#### `TriageReport`
A structured diagnosis report:
* `category`: Standardized taxonomy failure code.
* `explanation`: Contextual forensic reasoning text.
* `index`: Zero-indexed turn number of failure occurrence.
* `confidence`: Attribution confidence score (`0.0` to `1.0`).
* `suggestion`: Recommended mitigation or fix action.

### Registering Classifiers

Register a custom classifier callable on the engine class:

```python
from eval_runner.triage import TriageEngine, TriageContext, TriageReport


def custom_llm_classifier(context: TriageContext) -> TriageReport | None:
    # Analyze the trajectory logs for failure indicators
    if "db_connection_refused" in context.task_result.get("error_msg", ""):
        return TriageReport(
            category="INFRA_CONNECTION_FAILED",
            explanation="Database failed to establish connection.",
            index=2,
            confidence=0.95,
            suggestion="Verify local database container lifecycle.",
        )
    return None


# Register hook
TriageEngine.register_classifier(custom_llm_classifier)
```

### Lazy Witnesses (`BaseWitness`)

To run post-evaluation validation assertions on the environment state (e.g. verifying database records or file contents after evaluation runs):

```python
import sqlite3
from eval_runner.triage import BaseWitness, VerificationResult, TriageContext


class DatabaseStateWitness(BaseWitness):
    async def verify(self, context: TriageContext) -> VerificationResult:
        # Check database invariants on disk
        db_path = context.task_result.get("workspace_dir", "workspace") + "/app.db"
        try:
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()
            cursor.execute("SELECT status FROM orders WHERE id = 101")
            row = cursor.fetchone()
            conn.close()

            if row and row[0] == "completed":
                return VerificationResult(
                    verified=True, explanation="Order status marked completed correctly."
                )
            return VerificationResult(
                verified=False, explanation="Order status was not updated to completed."
            )
        except Exception as e:
            return VerificationResult(verified=False, explanation=f"Failed to check db: {e}")
```

---

## 📈 6. Priority Forensic Analyzers

To override or intercept standard core failure diagnostics in the `FailureTaxonomy`, custom analyzers must inherit from `BaseForensicAnalyzer` and be registered with a `priority` flag:

```python
from eval_runner.taxonomy import FailureTaxonomy, FailureCategory, BaseForensicAnalyzer


class AuditTrailAnalyzer(BaseForensicAnalyzer):
    def analyze(self, history: list[dict], task_result: dict = None) -> FailureCategory | None:
        if task_result and "untrusted_kms_cert" in task_result.get("auth_log", ""):
            return FailureCategory.POLICY_VIOLATION
        return None


# Register with priority flag set to True
FailureTaxonomy.register_analyzer(AuditTrailAnalyzer(), priority=True)
```

---

## 🛡️ 7. Tool Definition Routing & Policy Guardrails

Tool calls in AgentV follow deterministic routing in `ToolSandbox`:

1. **Explicit Scenario Tool Definitions**: If a tool name is declared in the scenario's `tools` matrix (even as an empty mapping `{}`), it executes using the scenario's defined mock responses and parameter returns. It is never routed to external simulator fallback searches.
2. **Pluggable Policy Evaluation**: Before executing any tool action, `ToolSandbox` evaluates parameters against the configured `PolicyEvaluator` (`BasicFieldPolicyEvaluator` by default). If constraints (`max_limit`, `constrained_params`, or `required_fields`) fail, execution yields a policy violation without engine crashes.
3. **Simulator Search**: If a tool is not defined in the scenario, the sandbox matches a registered full shim prefix. Shared argument-schema, policy, cancellation and authorization checks then run before its action. An unregistered tool returns an error.



## Execution profiles and supported state operations

`AGENTV_SIMULATION_PROFILE` is administrator-owned process configuration. Scenario
metadata cannot enable live or trusted-host privileges.

| Profile | Execution scope |
| --- | --- |
| `offline` (default) | Synthetic fixtures and sandbox-owned SQLite resources. External API, Git and browser actions are denied. Terminal requires an isolated provider. |
| `live` | Explicit external integrations; terminal still requires an isolated provider. |
| `trusted_host` | Explicit external integrations and unrestricted trusted-host subprocesses. This profile makes no untrusted-terminal containment guarantee. |

The profile is separate from recorded `--execution-mode` and from API fixture/live
selection (`IS_LIVE`). A live execution label or `IS_LIVE=true` cannot override
an offline simulator profile. The profile guards built-in simulator entry points;
it is not process-wide containment of arbitrary adapters or plugins.

Required simulator initialization or configuration failures fail preflight.
Diagnostics reports registered classes; sandbox status records initialized
instances. Neither count is proof of operational readiness. Database preflight
provisions its configured resource before workflow actions.

Physical database, repository, browser and terminal state cannot currently be
forked, restored or merged through dictionary checkpoints. These combinations
raise before resource changes. Pure dictionary simulators support isolated
branch state; each branch owns a distinct resource directory. Simulator commit
faults are rejected until a physical transition provider implements the required
commit semantics. Declarative state commits retain their existing fault hooks.

A configured database URI requires `live` or `trusted_host`, including configured
file-backed SQLite; `sqlite:///:memory:` is the offline exception. With no URI,
the database creates `state.db` in its sandbox-owned resource directory. The
protected SQL/observation implementation supports SQLite; another configured
dialect does not gain SQLite authorization or certified snapshots.

SQLite guest operations cannot modify forensic structures or triggers, attach
other databases or disable enforcement with PRAGMA. Observations use actual table
state, deterministic ordering, a read-only authorization guard and row, byte and
query-time budgets. Hard ceilings are 100 rows and 65,536 inline bytes;
caller budgets can lower these bounds. SQL has a two-second progress deadline
and a native SQLite value-length limit. Observations reject over-budget results
instead of reporting a truncated subset as complete. Incomplete acquisition is INVALID, never sampled full-state
parity. `SimulatorObservation` carries source identity, completeness and errors.

Fixture semantics are deliberately limited:

| Simulator action | Supported behavior |
| --- | --- |
| `api_request` fixture mode | GET only; other methods return an unsupported result. `IS_LIVE=true` still requires a live-capable administrator profile. |
| `calendar_book` | Requires a nonempty string `time` slot; a matching occupied slot or `start`/`end` interval fields fail without booking. No interval-overlap or timezone scheduling guarantee. |
| `vector_upsert` | Accepts records with nonempty string IDs; validates the whole batch before mutation and replaces records with existing IDs. The result count is under `payload.upserted_count`. |
| `security_auth` | Requires `identity`, matching `credential`, and a `scope` permitted by `config.identities[identity].scopes`. Missing credentials or unauthorized scopes cannot mint a token. This is a fixture entitlement check, not a full identity provider. |


Business result fields belong under `payload`; explicit metadata remains outside
the guest-facing dictionary. Unknown polling conditions and empty verification
criteria fail explicitly rather than defaulting to success.

Common schema, policy, cancellation and shared-state authorization checks run
before simulator dispatch. A simulator can declare per-action schemas under its
configuration's `tools` mapping. Each middleware can invoke downstream once;
errors before or after the handler propagate with no retry. Required snapshot
acquisition accepts synchronous or asynchronous providers, validates source and
completeness, and never substitutes a failed source with a successful empty state.

## Mutation generation and delivery

See [the operator guide](/evaluator/mutation-generation/) for seed validation,
canonical variant identity, idempotent catalog saves, API failure responses and
complete-trace fault receipt reconciliation. See [mutation providers](/extender/mutation-providers/)
for full specification access, invocation RNG, shared registration, scoped
overrides and composition predicates. Generation is not execution; unsupported
external runtime faults and simulator commit faults cannot establish certification.
