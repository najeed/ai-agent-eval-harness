---
title: Extender API Reference
description: Authoritative reference for the AgentV Console REST API, runtime composition boundary, and public Python SDKs.
---

Launch the Flask Console API with `agentv console` (default `http://localhost:5000`).
Management routes use `/api` (plus `/v1/*` root shims); possession of a run ID grants no access to another scope. See [security](/auditor/security/) for the authentication boundary.

## Authentication and scope

`POST /api/auth/login` accepts `{"apiKey": "YOUR_KEY"}` and establishes a signed Flask session. Cookies are HttpOnly, SameSite=Lax, and Secure in production (`AGENTV_ENV=production`); failed logins are rate-limited (`10` failures per `60s` per IP). Use `Authorization: Bearer <token>` or `X-API-Key` / `X-AES-API-KEY` for headless access. Protected scenario/run reads require authentication; an anonymous Viewer label in the UI does not grant API permissions.

| Method & Route | Auth / Permission | Purpose |
| --- | --- | --- |
| `POST /api/auth/login` | Public (rate-limited) | Establish signed session cookie. |
| `POST /api/auth/logout` | Public | Clear active session. |
| `GET /api/auth/me` | Session / Header / Dev loopback | Return principal, `context`, `context_version`, and `authorized_contexts`. |
| `POST /api/auth/context` | Session | Switch `workspace_id` / `active_environment` within authorized contexts. |
| `POST /api/auth/handoff` | Authenticated + `EXTENSIONS_RUN` | Issue 900s HS256 JWT (`aud: "agentv-plugin"`) bound to `plugin_id`. |

## Scenario, target, and execution routes

| Method & Route | Permission | Request or behavior |
| --- | --- | --- |
| `GET /api/scenarios` | `SCENARIOS_READ` | Catalog search and filters (`q`, `industry`, `difficulty`, `sort`, `limit`, `page`, `tab`, `include_fixtures`). |
| `GET /api/scenarios/<id>` | `SCENARIOS_READ` | Fetch scenario JSON, `scenario_hash`, and `path`. |
| `POST /api/scenarios` | `SCENARIOS_WRITE` | AES scenario, or `{scenario, expected_revision_hash}`; conflicts return `409`. |
| `POST /api/scenarios/validate` | `SCENARIOS_READ` | Validate inline scenario body (`{valid, errors, node_errors, field_errors, warnings}`). |
| `POST /api/scenarios/<id>/validate` | `SCENARIOS_READ` | Validate saved scenario by ID. |
| `POST /api/scenarios/readiness` | `SCENARIOS_READ` | JSON scenario path/ID and execution configuration; returns readiness checks and `preflight_fingerprint`. |
| `POST /api/scenarios/<id>/transition` | `SCENARIOS_WRITE` | `{target_status, reason?, expected_revision_hash?}`. |
| `POST /api/scenarios/refresh` | `SCENARIOS_READ` | Refresh catalog index. |
| `GET, POST, DELETE /api/v1/agent-targets*` | `SCENARIOS_READ` / `WRITE` | Manage target profiles and test connectivity (`/test`, `/<id>/test`). |
| `POST /api/v1/evaluate` | `EVAL_TRIGGER` | `path`, execution configuration, and matching `preflight_fingerprint` where required. |
| `GET /api/runs` | `RUNS_READ` | Active scoped provider run listing. |
| `GET /api/v1/runs/stream-list` | `RUNS_READ` | SSE stream of run summaries. |
| `GET /api/v1/runs/<id>` | `RUNS_READ` | Provider-owned execution record, `evidence_nodes`, `can_certify`, and blocking reasons. |
| `GET /api/v1/runs/<id>/stream` | `RUNS_READ` | SSE with `Last-Event-ID` catch-up. |
| `GET /api/v1/runs/<id>/report.pdf` | `RUNS_READ` | Download generated PDF run report. |
| `GET /api/v1/runs/<id>/report-actions` | `RUNS_READ` | Resolve registered governed report actions. |
| `POST /api/v1/runs/<id>/cancel` | `RUNS_WRITE` | Cancel an authorized active run (`{reason?}`). |
| `POST /api/v1/runs/<id>/resume` | `HITL_RESOLVE` | Resume paused HITL run (`{approval_token, decision, reason?}`). |

The lifecycle transition body uses state values, not verb aliases:

```json
// POST /api/scenarios/<id>/transition (Request)
{"target_status": "Published", "reason": "Reviewed the validated release"}

// Response (200 OK)
{"status": "ok", "scenario_id": "scen-01", "lifecycle_status": "Published", "content_hash": "sha3_256:..."}
```

Legal transitions are `Draft`→`Validated`/`Deprecated`, `Validated`→`Ready`/`Draft`/`Deprecated`, `Ready`→`Published`/`Deprecated`, and `Published`→`Deprecated`. `Deprecated` is terminal. Publication, regression to `Draft`, and deprecation require a nonempty audit reason.

## Trust, evidence, and extension routes

| Method & Route | Permission | Behavior |
| --- | --- | --- |
| `POST /api/v1/certify` | `CERTIFY_WRITE` | Certify an eligible run using `AES_CERTIFICATION_IDENTITY`; rejects caller-supplied `scenario_data` with `400`. |
| `GET /api/v1/certificates/<id>` | `RUNS_READ` | Protected complete certificate view. |
| `GET /api/v1/certificates/<id>/public` | Public (if enabled) | Public projection, subject to actual certificate validity and `is_public` / `AGENTV_ENABLE_PUBLIC_CERTIFICATES`. |
| `GET /api/v1/verify/<id>` | Public | Public verification view (`GET /api/verify/<id>` alias). |
| `GET /api/v1/verify/<id>/manifest` | `RUNS_READ` | Raw execution manifest JSON. |
| `GET /api/v1/identity/<id>/public_key` | Public | Public key resolution (`{identity_id, public_key}`). |
| `GET, POST /api/v1/runs/<id>/verify` | `RUNS_READ` | Provider-native run verification. |
| `GET /api/v1/evidence/packages` | `RUNS_READ` | List available verification packages. |
| `GET /api/v1/evidence/packages/<id>` | `RUNS_READ` | Console export wrapper (`?download=true` returns an attachment). |
| `POST /api/v1/evidence/verify` | `RUNS_READ` | Authoritative package verification with server-owned trust (`200` / `422`). |
| `POST /api/v1/evidence/verify-diagnostic` | `RUNS_READ` | Explicit non-authoritative analysis (`200` / `422`). |
| `POST /api/v1/extensions/{sign,publish,unpublish,verify,repair,activate,rollback}` | `CERTIFY_WRITE` | Signed micro-frontend extension lifecycle. |
| `POST /api/v1/extensions/verify-publisher` | `RUNS_READ` | Verify an extension manifest publisher signature. |
| `GET /api/v1/extensions/active` | Public | List active verified extension releases. |

```json
// POST /api/v1/certify (Request)
{"run_id": "run-01", "policy_ref": "nist-ai-100-1", "ttl": 90}

// Response (200 OK)
{
  "status": "certified",
  "run_id": "run-01",
  "certificate_id": "cert-01",
  "verdict": "PASS",
  "algorithm": "Ed25519"
}
```

Certification accepts `run_id`, optional `policy_ref`, `ttl` in **days**, and optional `status`/`score` parameters (authoritative truth is derived from sealed evidence, and `scenario_data` is rejected). Execution completion does not automatically issue a certificate.

## Analysis, authoring, system, and demo routes

- **Analysis (`RUNS_READ`)**: `GET /api/leaderboard`, `POST /api/leaderboard/export-html`, `GET /api/failures/search?q=...`, `POST /api/triage/<run_id>`, `GET /api/compliance/<run_id>`, `GET /api/compliance/summary`, `POST /api/forensics/diff`.
- **Authoring**: `POST /api/v1/spec-to-eval`, `POST /api/v1/auto-translate`, `GET /api/v1/mutations`, `POST /api/v1/mutate` (`delivery_status: "NOT_EXECUTED"`, integer `seed` in `[0, 2**53)`). See [generation and delivery](/evaluator/mutation-generation/).
- **System & Diagnostics**: `GET /api/ping`, `GET /api/status`, `GET /api/nav`, `GET /api/system/ollama-status`, `GET /api/info`, `GET /api/v1/doctor`, `GET /api/v1/metrics`, `GET /api/v1/taxonomy`, `GET /api/v1/explain/<run_id>`, `GET /api/docs`, `GET /api/docs/<path:filename>`, `GET, POST /api/debugger/state`, `POST /api/cleanup-runs`.
- **Demo (`ENABLE_DEMO=true`)**: `POST /api/demo/reset`, `GET /api/demo/loan/context`, `POST /api/demo/agent`, `POST /api/demo/evaluate`, `POST /api/demo/execute`.
- **Root `/v1/*` Shims**: `GET /v1/doctor`, `/v1/taxonomy`, `/v1/metrics`, `/v1/certificates/<id>`, `/v1/certificates/<id>/public`, `/v1/verify/<id>`, `/v1/identity/<id>/public_key`.

## Python APIs & Runtime Composition

Core resolves storage, signing, approval, execution, and PQC providers through `eval_runner.runtime_services` (never via direct `eval_runner.reference` imports from domain modules):

```python
from agentv_runtime import (
    CanonicalScenarioIR,
    ReadinessState,
    ReadinessTier,
    ScenarioDefinition,
    StateComparison,
    extension_api_is_compatible,
)
from agentv_runtime.canonical import canonical_json_dumps, canonical_json_encode
from agentv_runtime.config import ConfigResolver
from agentv_runtime.contracts import MutationCoordinate, MutationDescriptor
from agentv_runtime.scope import EnterpriseTaggedScopePolicy, LocalOrSingleTenantScopePolicy
from eval_runner.engine import run_evaluation
from eval_runner.mutations.mutator import after_event, probability, repeat, sequence
from eval_runner.runtime_services import (
    resolve_approval_store,
    resolve_artifact_store,
    resolve_authorization_backend,
    resolve_catalog_store,
    resolve_checkpoint_store,
    resolve_execution_backend,
    resolve_leaderboard_store,
    resolve_local_pqc_client,
    resolve_plugin_registry,
    resolve_policy_evaluator,
    resolve_run_store,
    resolve_signing_backend,
)

resolved = ConfigResolver.resolve(overrides={"timeout_seconds": 180})
payload_bytes = canonical_json_encode({"b": 1, "a": 2})
run_store = resolve_run_store()
```

Additional exported `agentv_runtime` diagnostics and revision types include `ConfigDiagnosticError`, `ConfigKeyDiagnostic`, `ConfigResolutionError`, `ConfigSourceContributor`, `ConfigurationRevisionRecord`, `ConfigurationRevisionState`, `DetailedResolutionResult`, `InstanceObservation`, `ScenarioVersion`, and `__extension_contract_version__`.

Execution signature:

```python
async def run_evaluation(scenario, run_id=None, attempts=1, seed=None, metadata=None, max_turns=None, *, runner=None):
    ...
```
