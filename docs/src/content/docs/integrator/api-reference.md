---
title: Integrator API Reference
description: Authoritative REST protocol and request/response reference for the AgentV Console API (v2.0.0).
---

The Console API is mounted under `/api` (with `/v1/*` root shims for select discovery and verification routes). Authenticate with a verified Flask session cookie or headless credentials (`Authorization: Bearer <token>`, `X-API-Key: <key>`, or `X-AES-API-KEY: <key>`). Protected reads require authentication and resource permissions.

## Active scope

Principal entitlements are provider-owned. `AuthPrincipal` can carry `context_version`, `context`, and `authorized_contexts`; the active `ScopePolicy` (`LocalOrSingleTenantScopePolicy` or `EnterpriseTaggedScopePolicy`) resolves a `ScopeToken`. Scope tags and their digest bind run and approval ownership. Client body or query tenant labels cannot authorize a different scope.

## Authentication & Session Lifecycle

| Method & Route | Auth | Summary |
| --- | --- | --- |
| `POST /api/auth/login` | Public (rate-limited 10/60s) | Authenticate with `{"apiKey": "..."}` (`apiKey`, `api_key`, or `key`) and set an HttpOnly session cookie. |
| `POST /api/auth/logout` | Public | Clear the active Console session. |
| `GET /api/auth/me` | Session / Header / Dev loopback | Return the current principal, `context`, `context_version`, and `authorized_contexts`. |
| `POST /api/auth/context` | Session | Switch active `workspace_id` and `active_environment` within `authorized_contexts`. |
| `POST /api/auth/handoff` | Authenticated + `EXTENSIONS_RUN` | Issue a 900s HS256 JWT (`aud: "agentv-plugin"`) bound to `plugin_id` (`GET` also allowed outside production). |

## Agent Targets (`/api/v1/agent-targets`)

Manage saved target agent profiles (`protocol`, `endpoint`, `model`, `max_turns`, `timeout_seconds`). Secret fields are rejected at save time.

| Method & Route | Permission | Summary |
| --- | --- | --- |
| `GET /api/v1/agent-targets` | `SCENARIOS_READ` | List configured agent target profiles (`{schema_version, targets}`). |
| `GET /api/v1/agent-targets/<target_id>` | `SCENARIOS_READ` | Fetch a single target profile. |
| `POST /api/v1/agent-targets` | `SCENARIOS_WRITE` | Create or update a target profile (returns `201`). |
| `DELETE /api/v1/agent-targets/<target_id>` | `SCENARIOS_WRITE` | Delete a target profile (`{status: "deleted", id}`). |
| `POST /api/v1/agent-targets/test` | `SCENARIOS_READ` | Probe an unsaved target payload (`{reachable, tier, latency_ms, message}`). |
| `POST /api/v1/agent-targets/<target_id>/test` | `SCENARIOS_READ` | Probe a saved target profile by ID. |

```json
// POST /api/v1/agent-targets (Request)
{
  "name": "Local Sample Agent",
  "protocol": "http",
  "endpoint": "http://127.0.0.1:5001/execute_task",
  "max_turns": 10,
  "timeout_seconds": 30
}

// POST /api/v1/agent-targets/test (Response 200 OK)
{
  "reachable": true,
  "tier": "live",
  "latency_ms": 12.4,
  "message": "Agent endpoint responded."
}
```

## Scenarios, Authoring & Mutations

| Method & Route | Permission | Summary |
| --- | --- | --- |
| `GET /api/scenarios` | `SCENARIOS_READ` | Search/filter scenarios (`q`, `industry`, `difficulty`, `sort`, `limit`, `page`, `include_fixtures`, `is_fixture`, `tab`). |
| `GET /api/scenarios/<scenario_id>` | `SCENARIOS_READ` | Fetch canonical scenario, `scenario_hash`, and `path`. |
| `POST /api/scenarios` | `SCENARIOS_WRITE` | Save scenario (`{scenario, expected_revision_hash}` or raw AES dict); returns `409` on revision conflict. |
| `POST /api/scenarios/validate` | `SCENARIOS_READ` | Validate an AES scenario payload (`valid`, `errors`, `node_errors`, `field_errors`, `warnings`). |
| `POST /api/scenarios/<scenario_id>/validate` | `SCENARIOS_READ` | Validate a saved scenario (or inline body override) by ID. |
| `POST /api/scenarios/readiness` | `SCENARIOS_READ` | Run preflight readiness checks and return `preflight_fingerprint`. |
| `POST /api/scenarios/<scenario_id>/transition` | `SCENARIOS_WRITE` | Transition `Draft` → `Validated` → `Ready` → `Published` → `Deprecated`. |
| `POST /api/scenarios/refresh` | `SCENARIOS_READ` | Rebuild/refresh the scenario catalog index. |
| `POST /api/v1/spec-to-eval` | `SCENARIOS_WRITE` | Convert Markdown PRD (`markdown` or `input_path`) into an AES scenario. |
| `POST /api/v1/auto-translate` | `SCENARIOS_WRITE` | Translate natural-language text (`{text, model?}`) into a scenario JSON. |
| `GET /api/v1/mutations` | `SCENARIOS_READ` | List registered mutation descriptors (tenant-scoped via active auth context). |
| `POST /api/v1/mutate` | `SCENARIOS_WRITE` | Generate a mutated scenario variant (`delivery_status: "NOT_EXECUTED"`) with lint report. |

```json
// POST /api/scenarios/readiness (Request)
{
  "scenario_id": "healthcare_refill_complex",
  "agent_config": {
    "protocol": "http",
    "endpoint": "http://127.0.0.1:5001/execute_task"
  }
}

// POST /api/scenarios/readiness (Response 200 OK)
{
  "ready": true,
  "is_executable": true,
  "is_verifiable": false,
  "readiness_state": "READY_TO_EXECUTE",
  "execution_readiness": "READY_TO_EXECUTE",
  "signing_readiness": "TRUSTED",
  "certification_eligibility": "NOT_EVALUATED",
  "preflight_fingerprint": "sha3_256:9f2c...",
  "checks": []
}
```

`POST /api/v1/mutate` accepts `type`, optional integer `seed` in `[0, 2**53)`, and one of `scenario_id`, `input_path`, or `raw_json` (plus vector options). Invalid seeds/options return `400`; schema or lint failures return `422` (`invalid_variant`). Preserve the returned backend ID when saving; see [generation and delivery](/evaluator/mutation-generation/).

## Evaluation, Runs & Streaming

`POST /api/v1/evaluate` (`EVAL_TRIGGER`) launches an evaluation using the same configuration and `preflight_fingerprint` returned by `POST /api/scenarios/readiness` (enforced in production and when `EVAL_REQUIRE_PREFLIGHT=true`).

Submission also runs transport-independent preflight readiness (`evaluate_execution_checks()` in `eval_runner/services/execution_readiness.py`), raising `ExecutionPreflightError("ExecutionReadinessBlocked", ...)` when checks fail. Checks marked `"non_bypassable": true` (SSRF-blocked probe destinations, non-HTTP schemes, invalid `enabled_shims` types, or simulators disabled by `GLOBAL_ENABLED_SHIMS`) cannot be overridden even with `bypass_readiness=True` and an authorized `bypass_principal`. Private-network readiness probes require explicit hostname allowlisting via `AGENTV_AGENT_PROBE_ALLOWED_HOSTS`, and `admission_readiness` (`checks` summary and `bypassed_by`) is recorded in trusted execution metadata.

| Method & Route | Permission | Summary |
| --- | --- | --- |
| `POST /api/v1/evaluate` | `EVAL_TRIGGER` | Submit evaluation (`path`, `agent_config`, `runtime_config`, `preflight_fingerprint`, `execution_mode`, `seed`). |
| `GET /api/runs` | `RUNS_READ` | List scoped runs (`?q=` filter). |
| `GET /api/v1/runs/stream-list` | `RUNS_READ` | SSE stream of scoped run summaries. |
| `GET /api/v1/runs/<path:run_id>` | `RUNS_READ` | Fetch run status, `evidence_nodes`, `can_certify`, `certification_eligibility`, and `has_certificate`. |
| `GET /api/v1/runs/<path:run_id>/stream` | `RUNS_READ` | SSE event stream with `Last-Event-ID` catch-up replay. |
| `POST /api/v1/runs/<path:run_id>/cancel` | `RUNS_WRITE` | Cancel an active run (`{reason?}` → `status: "ABORTED"`). |
| `POST /api/v1/runs/<path:run_id>/resume` | `HITL_RESOLVE` | Resume a paused HITL run (`{approval_token, decision, reason?}`). |
| `GET /api/v1/runs/<path:run_id>/report.pdf` | `RUNS_READ` | Download generated PDF run report. |
| `GET /api/v1/runs/<path:run_id>/report-actions` | `RUNS_READ` | Discover available governed report actions (`{mode, label, download_url, profiles}`). |

```json
// POST /api/v1/evaluate (Request)
{
  "path": "scenarios/healthcare_refill_complex.aes.json",
  "execution_mode": "live",
  "preflight_fingerprint": "sha3_256:9f2c...",
  "agent_config": {
    "protocol": "http",
    "endpoint": "http://127.0.0.1:5001/execute_task"
  }
}

// POST /api/v1/evaluate (Response 200 OK)
{
  "status": "submitted",
  "run_id": "run-healthcare_refill_complex-a1b2c3d4",
  "manifest_id": "man-01",
  "scenario_hash": "sha3_256:4d1e...",
  "scenario_version_id": "sv-01"
}
```

## Export, Verification & Trust

| Method & Route | Permission | Summary |
| --- | --- | --- |
| `GET /api/v1/evidence/packages` | `RUNS_READ` | List available verification packages (`{packages: [...]}`). |
| `GET /api/v1/evidence/packages/<run_id>` | `RUNS_READ` | Export verification package JSON (`?download=true` for attachment). |
| `POST /api/v1/evidence/verify` | `RUNS_READ` | Authoritative verification of `package`, base64 `raw_trace_bytes`, `execution_manifest`, and `scenario_data` (`200` / `422`). |
| `POST /api/v1/evidence/verify-diagnostic` | `RUNS_READ` | Non-authoritative diagnostic verification (accepts `raw_trace_events` / `public_key_pem`). |
| `GET, POST /api/v1/runs/<path:run_id>/verify` | `RUNS_READ` | Authoritative provider-backed verification for a stored run. |
| `POST /api/v1/runs/<path:run_id>/gate` | `RUNS_READ` | Read-only release check shared with `agentv gate`; optional `{hash}` checks the signed commit identifier. |
| `POST /api/v1/certify` | `CERTIFY_WRITE` | Issue a signed verification certificate (`{run_id, policy_ref?, ttl?}`). |
| `GET /api/v1/certificates/<run_id>` | `RUNS_READ` | Retrieve the complete certificate manifest. |
| `GET /api/v1/certificates/<run_id>/public` | Public (if enabled) | Retrieve public certificate projection (gated by `is_public` or `AGENTV_ENABLE_PUBLIC_CERTIFICATES`). |
| `GET /api/v1/verify/<path:run_id>` | Public | Public verification projection (`GET /api/verify/<path:run_id>` alias also supported). |
| `GET /api/v1/verify/<path:run_id>/manifest` | `RUNS_READ` | Retrieve the raw execution manifest for a run. |
| `GET /api/v1/identity/<identity_id>/public_key` | Public | Resolve PEM public key for a trust-root identity. |

Stored-run `verify` reports integrity separately from release authorization. A
valid `ATTESTED_FAIL` remains an integrity-valid response. Use the shared `gate`
check to require `CERTIFIED_PASS`, literal valid/verified/authoritative flags,
status `VERIFIED`, and mode `live` or `hybrid`. Gate responses contain `approved`
and `reason`: approval is `200`, policy rejection is `409`, an inaccessible run
is `404`, and an unsafe identifier or non-object JSON body is `400`. Both reads
use the verified active context and check run ownership before loading evidence.

```json
// POST /api/v1/evidence/verify (Request)
{
  "package": { "...": "signed .agentv-package.json payload" },
  "raw_trace_bytes": "eyJldmVudCI6ICJydW5fc3RhcnQifQo=",
  "execution_manifest": { "manifest_id": "man-01", "run_id": "run-01" },
  "scenario_data": { "aes_version": 1.4, "metadata": { "id": "scen-01" } }
}

// GET /api/v1/runs/<run_id>/verify (Response 200 OK)
{
  "verification_status": "VERIFIED",
  "verdict": "VERIFIED",
  "provisional": false,
  "is_valid": true,
  "cryptographically_valid": true,
  "file_integrity_valid": true,
  "certificate_valid": true,
  "certificate_authoritative": true,
  "has_certificate": true,
  "algorithm": "Ed25519",
  "signer_identity": "system_id"
}
```

## Analysis, System, Extensions & Root Shims

- **Analysis (`RUNS_READ`)**: `GET /api/leaderboard`, `POST /api/leaderboard/export-html`, `GET /api/failures/search?q=...&page=1&limit=20`, `POST /api/triage/<run_id>`, `GET /api/compliance/<run_id>`, `GET /api/compliance/summary?range=...`, `POST /api/forensics/diff` (`{old: [...], new: [...]}`).
- **System & Diagnostics**: `GET /api/ping` (public), `GET /api/status` (public), `GET /api/nav` (public), `GET /api/system/ollama-status` (public), `GET /api/info` (`SCENARIOS_READ`), `GET /api/v1/doctor` (`SCENARIOS_READ`), `GET /api/v1/metrics` (`SCENARIOS_READ`), `GET /api/v1/taxonomy` (`SCENARIOS_READ`), `GET /api/v1/explain/<run_id>` (`RUNS_READ`), `GET /api/docs` & `GET /api/docs/<path:filename>` (`DOCS_READ`), `GET/POST /api/debugger/state` (`DEBUG_READ`/`DEBUG_EVENT`), `POST /api/cleanup-runs` (`DEMO_EXECUTE`).
- **Signed Extensions**: `POST /api/v1/extensions/{sign,publish,unpublish,verify,repair,activate,rollback}` (`CERTIFY_WRITE`), `POST /api/v1/extensions/verify-publisher` (`RUNS_READ`), `GET /api/v1/extensions/active` (public).
- **Demo (`ENABLE_DEMO=true` only)**: `POST /api/demo/reset`, `POST /api/demo/agent`, `POST /api/demo/evaluate`, `POST /api/demo/execute` (`DEMO_EXECUTE`), `GET /api/demo/loan/context` (`DOCS_READ`).
- **Root `/v1/*` Shims**: `GET /v1/doctor`, `/v1/taxonomy`, `/v1/metrics`, `/v1/certificates/<run_id>`, `/v1/certificates/<run_id>/public`, `/v1/verify/<run_id>`, `/v1/identity/<identity_id>/public_key`.

See the [Extender API](/extender/api-reference/) for Python composition helpers (`eval_runner.runtime_services`, `agentv_runtime`) and [cryptographic verification](/auditor/verification/) for verification workflows.
