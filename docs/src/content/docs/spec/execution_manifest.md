---
title: "Execution Manifest & Canonical Execution Graph Specification"
description: "Authoritative specification for the ExecutionManifest contract, Canonical Execution Graph schema, and server-authoritative lifecycle state machine."
---

The **ExecutionManifest** (`agentv_runtime.manifest.ExecutionManifest`) and **Canonical Execution Graph** (`runs.schema.json`) define the single source of truth for evaluation runs and observed execution topologies in AgentV.

```mermaid
graph TD
    AES["📄 Scenario (AES v1.4 DAG)"]
    AgentCfg["🤖 Agent Target Config"]
    Tenant["🏢 Tenant & Workspace Context"]

    Builder["ManifestBuilder.build()"]
    Manifest["🔒 ExecutionManifest (SHA3-256)"]
    
    Exec["SessionManager Execution Loop"]
    GraphNodes["execution_graph_node Events"]
    GraphEdges["execution_graph_edge Events"]
    Cert["Verification Certificate (VC v3)"]

    AES --> Builder
    AgentCfg --> Builder
    Tenant --> Builder
    Builder --> Manifest
    Manifest --> Exec
    Exec --> GraphNodes
    Exec --> GraphEdges
    Exec --> Cert
```

---

## 1. ExecutionManifest Contract Schema

The manifest is defined in [`agentv_runtime.manifest`](https://github.com/najeed/ai-agent-eval-harness/blob/b9e91fa0d20d4426d92527bd3672ac1139f3e7da/agentv_runtime/manifest.py) as an immutable dataclass (`@dataclass(frozen=True)`):

```python
@dataclass(frozen=True)
class ExecutionManifest:
    manifest_id: str
    scenario_id: str
    scenario_version: str
    scenario_hash: str
    tenant_id: str = 'default'
    workspace_id: str = 'default'
    scope_digest: str = ''
    scope: dict[str, str] = field(default_factory=dict)
    agent_config: dict[str, Any] = field(default_factory=dict)
    runtime_config: dict[str, Any] = field(default_factory=dict)
    environment: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    created_by: str = 'system'
    metadata: dict[str, Any] = field(default_factory=dict)
    schema_version: str = '2.0.0'
    producer_identity: str = 'agentv.manifest_builder'
    producer_version: str = '2.0.0'
    parent_artifact_refs: list[str] = field(default_factory=list)
```

### Deterministic Integrity Hashing & Binding Formulas

AgentV computes all cryptographic hashes over canonical UTF-8 bytes using pure **RFC 8785 JSON Canonicalization Scheme (JCS)** (`agentv_runtime.canonical.canonical_json_dumps`):

$$\text{Scenario Hash} = \text{SHA3-256}\left(\text{RFC8785\_JCS}\left(\text{ScenarioPayload}\right)\right)$$

$$\text{Manifest Hash} = \text{SHA3-256}\left(\text{RFC8785\_JCS}\left(\text{ExecutionManifest}\right)\right)$$

During verification (`TraceVerifier.verify_trace_certificate` or `verify_package_artifacts`), the verifier recomputes $\text{Scenario Hash}$ directly from the executed scenario payload using `compute_scenario_hash()` and asserts exact equality against the manifest. If the scenario has drifted or was modified post-execution, the verification immediately fails with `UNVERIFIED`.

`ExecutionManifest.metadata` also carries server-bound trust and readiness commitments:
- `http_source_proof_policies`: Mapping of authority URLs to bound `ScopedSourceProofPolicy.digest` values committed at manifest creation via `bind_source_proof_policies()`.
- `admission_readiness`: Summary of `evaluate_execution_checks()` preflight readiness checks (`checks` and optional `bypassed_by`) recorded at submission time.

### Atomic Two-Phase Lifecycle Commit

To ensure non-repudiation, the execution manifest participates in an atomic four-stage transaction lifecycle:
1. **Prepare (`_persist`)**: Manifest, raw trace, and evidence ledger are written into an isolated staging location.
2. **Verify (`_verify`)**: In-memory cryptographic verification confirms trace seal integrity, evidence root hashes, and required oracle verdicts.
3. **Promote (`_promote`)**: Verified artifacts are promoted atomically to the authoritative public vault.
4. **Seal (`_seal`)**: Irreversible detached signature is applied. Any failure during stages 1–3 triggers an automatic rollback (`_rollback`), ensuring no corrupt or unverified manifests are ever published.

### Provider-Native Certification State

The run provider owns both the execution manifest and the certification
publication. Verification reads `get_manifest(run_id)` and the exact bytes from
`get_trace_bytes(run_id)` in the same immutable scope; it does not infer a
certificate from an on-disk manifest name or a report location.

Before `commit_certification(...)` succeeds, the provider reports an
uncertified run truthfully:
```json
{
  "verification_status": "UNVERIFIED",
  "has_certificate": false,
  "failure_reason": "Certification not issued"
}
```
This provider contract guarantees that pre-certification execution metadata is
never mistaken for an issued cryptographic certificate.

### Resumption Manifest & Contract Snapshot Preservation

When an evaluation run is suspended for human approval (`PAUSED_FOR_APPROVAL`) and subsequently resumed via `agentv hitl-resume`:
1. **Authoritative Manifest Restoration**: `DefaultRunner.run(is_resume=True)` reloads the existing `ExecutionManifest` through the run provider rather than generating a new one. It re-establishes the exact canonical `exec_manifest_hash`, `scen_hash`, and authoritative `execution_mode`.
2. **Contract Snapshot Guarding**: `SessionManager` preserves the provider-owned scenario contract snapshot and does not overwrite it with intermediate working-copy state mutations during resumption.
3. **Monotonic Event Continuation**: `FlightRecorder` restores the highest monotonic event sequence number from provider events, appending resumed execution events without overwriting historical evidence.

---

## 2. Canonical Execution Graph Data Model (`runs.schema.json`)

The execution graph formalizes observed execution topologies, multi-attempt retries, and branching workflows:

### Canonical Identity Model:
- **`scenario_node_id`** *(string, primary key)*: The immutable node ID from the Scenario DAG (e.g., `step_1_credit_pull`).
- **`execution_instance_id`** *(string)*: Per-attempt instance identifier formatted as `{scenario_node_id}:attempt:{attempt_number}`.
- **`parent_execution_id`** *(string, optional)*: Lineage pointer tracking retries or parent subtask dependencies.

### Event Schema 1: `execution_graph_node`
Emitted as each graph step transitions:
```json
{
  "event": "execution_graph_node",
  "scenario_node_id": "step_1_credit_pull",
  "execution_instance_id": "step_1_credit_pull:attempt:1",
  "node_type": "sequential",
  "status": "success",
  "duration_ms": 420.5,
  "attempt": 1,
  "max_attempts": 3,
  "failure_category": null,
  "metadata": {
    "tool_calls_count": 1,
    "tokens_consumed": 280
  },
  "timestamp": "2026-08-26T01:00:00.000Z"
}
```

### Event Schema 2: `execution_graph_edge`
Emitted to declare topological transitions between steps:
```json
{
  "event": "execution_graph_edge",
  "from_scenario_node_id": "step_1_credit_pull",
  "to_scenario_node_id": "step_2_risk_decision",
  "edge_type": "conditional",
  "condition_expression": "step_1_credit_pull.status == 'success'",
  "traversed": true,
  "metadata": {},
  "timestamp": "2026-08-26T01:00:00.500Z"
}
```

---

## 3. Two-Tier Status Architecture & Execution Readiness

### Execution & Governed States
| Layer | Attribute | Possible States | Meaning |
| :--- | :--- | :--- | :--- |
| **Tier 1 (Technical)** | `execution_status` | `QUEUED`, `RUNNING`, `PAUSED_FOR_APPROVAL`, `EXECUTION_COMPLETED`, `EXECUTION_FAILED`, `STALLED` | Technical execution lifecycle of the runner and sandbox. |
| **Tier 2 (Governed)** | `verification_decision` | `VERIFIED`, `NOT_VERIFIED`, `POLICY_BREACH`, `UNVERIFIED` | Mathematical & cryptographic policy adjudication outcome. |

### Orthogonal Readiness Dimensions & `ReadinessState`
Before initiating execution or issuing a cryptographic certificate, readiness is reported across three orthogonal dimensions:

- **`execution_readiness`**: `BLOCKED` | `READY_TO_EXECUTE`
- **`signing_readiness`**: `TRUSTED` | `PROVISIONAL` | `UNAVAILABLE`
- **`certification_eligibility`**: `NOT_EVALUATED` | `INELIGIBLE` | `CERTIFIABLE`

`ReadinessState` maps to:
1. **`BLOCKED`**: The agent endpoint is unreachable/missing, unauthenticated, or the scenario graph is structurally malformed. Execution fails closed.
2. **`READY_TO_EXECUTE`**: Target configuration, environment shims, and scenario DAG are verified; ready for execution.
3. **`CERTIFIABLE`**: Post-run evidence, required oracles, and hash bindings have been authoritatively verified with a trusted signer, permitting irreversible detached signature application.

ScopeToken commits normalized provider-owned scope tags in `scope_digest`.
AuthPrincipal entitlements and ScopePolicy resolve that scope before launch;
caller-selected tenant labels cannot confer ownership. Manifest IDs are generated
as `man_<16 hex characters>` from the launch inputs and timestamp.
