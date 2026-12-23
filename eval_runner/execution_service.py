"""Canonical execution request normalization and submission service shared by CLI and API."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from agentv_runtime.manifest import compute_preflight_fingerprint, compute_scenario_hash


def resolve_execution_configs(
    data: dict[str, Any],
    scen_data: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """
    Authoritatively resolve execution configuration across payload and scenario defaults.
    Single source of truth ensuring identical resolution for readiness probes
    and execution launches.
    """
    meta = data.get("metadata") or {}
    scen_meta = (scen_data.get("metadata") or {}) if isinstance(scen_data, dict) else {}
    scen_agent_cfg = (scen_data.get("agent_config") or {}) if isinstance(scen_data, dict) else {}
    scen_rt = scen_data.get("runtime_config") if isinstance(scen_data, dict) else None
    scen_runtime_cfg = scen_rt or {}

    raw_agent_config = data.get("agent_config") or {}
    resolved_protocol = (
        raw_agent_config.get("protocol")
        or scen_agent_cfg.get("protocol")
        or data.get("protocol")
        or meta.get("protocol")
        or scen_meta.get("protocol")
        or "http_rest"
    )
    if resolved_protocol == "custom_http":
        resolved_protocol = "http"

    agent_config = {
        "agent_name": raw_agent_config.get("agent_name")
        or scen_agent_cfg.get("agent_name")
        or data.get("agent_name")
        or meta.get("agent_name")
        or scen_meta.get("agent_name")
        or "default_agent",
        "protocol": resolved_protocol,
        "endpoint": raw_agent_config.get("endpoint")
        or raw_agent_config.get("url")
        or scen_agent_cfg.get("endpoint")
        or scen_agent_cfg.get("url")
        or data.get("endpoint")
        or meta.get("agent_url")
        or meta.get("endpoint")
        or scen_meta.get("endpoint")
        or "http://localhost:8000",
        "model": raw_agent_config.get("model")
        or scen_agent_cfg.get("model")
        or data.get("model")
        or meta.get("model")
        or scen_meta.get("model")
        or "gpt-4o",
        **{
            k: v
            for k, v in {**scen_agent_cfg, **raw_agent_config}.items()
            if k not in ("agent_name", "protocol", "endpoint", "url", "model")
        },
    }

    raw_runtime_config = data.get("runtime_config") or {}
    runtime_config = {
        "max_turns": raw_runtime_config.get("max_turns")
        or scen_runtime_cfg.get("max_turns")
        or data.get("max_turns")
        or 10,
        "signing_backend": raw_runtime_config.get("signing_backend")
        or scen_runtime_cfg.get("signing_backend")
        or "ed25519",
        "policy_evaluator": raw_runtime_config.get("policy_evaluator")
        or scen_runtime_cfg.get("policy_evaluator")
        or "standard",
        **{
            k: v
            for k, v in {**scen_runtime_cfg, **raw_runtime_config}.items()
            if k not in ("max_turns", "signing_backend", "policy_evaluator")
        },
    }
    return agent_config, runtime_config


@dataclass(frozen=True)
class ResolvedExecutionRequest:
    """Canonical normalized execution request shared by preflight and launch."""

    scenario_id: str
    scenario_version: str
    scen_hash: str
    agent_config: dict[str, Any]
    runtime_config: dict[str, Any]
    exec_mode: str
    max_turns: int
    seed: Any
    evaluators: Any
    preflight_fingerprint: str


def resolve_execution_request(
    data: dict[str, Any],
    scen_data: dict[str, Any] | None = None,
    *,
    scope: dict[str, Any] | None = None,
    identifier: str = "",
    compute_pfp_fn: Any = None,
) -> ResolvedExecutionRequest:
    """Normalize execution parameters once so preflight and launch always agree (incl. seed=0)."""
    agent_config, runtime_config = resolve_execution_configs(data, scen_data)
    meta = data.get("metadata") or {}
    scen_meta = (scen_data.get("metadata") or {}) if isinstance(scen_data, dict) else {}
    scen_hash = compute_scenario_hash(scen_data) if scen_data else ""
    scenario_id = str((scen_data or {}).get("id") or scen_meta.get("id") or identifier)
    scenario_version = str(scen_meta.get("version", "1.0.0"))
    exec_mode = str(
        data.get("execution_mode")
        or (data.get("runtime_config") or {}).get("execution_mode")
        or meta.get("execution_mode")
        or scen_meta.get("execution_mode")
        or ""
    )
    raw_max_turns = runtime_config.get("max_turns")
    if raw_max_turns is None:
        raw_max_turns = data.get("max_turns")
    max_turns = int(10 if raw_max_turns is None else raw_max_turns)

    if "seed" in data and data["seed"] is not None:
        seed = data["seed"]
    elif "seed" in runtime_config and runtime_config["seed"] is not None:
        seed = runtime_config["seed"]
    elif "seed" in scen_meta and scen_meta["seed"] is not None:
        seed = scen_meta["seed"]
    else:
        seed = None

    # Fingerprints bind the effective value, independent of its input location.
    runtime_config.pop("seed", None)
    if seed is not None:
        runtime_config["seed"] = seed

    evaluators = data.get("evaluators")
    scope_dict = dict(scope or {})
    tenant_id = str(scope_dict.get("tenant_id") or "default")
    workspace_id = str(scope_dict.get("workspace_id") or "default")

    pfp_fn = compute_pfp_fn if callable(compute_pfp_fn) else compute_preflight_fingerprint
    pfp = pfp_fn(
        scenario_id=scenario_id,
        scen_hash=scen_hash,
        endpoint=agent_config.get("endpoint"),
        protocol=agent_config.get("protocol"),
        max_turns=max_turns,
        agent_config=agent_config,
        runtime_config=runtime_config,
        scenario_version=scenario_version,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        scope=scope_dict,
        seed=seed,
        execution_mode=exec_mode,
        evaluators=evaluators,
    )
    return ResolvedExecutionRequest(
        scenario_id=scenario_id,
        scenario_version=scenario_version,
        scen_hash=scen_hash,
        agent_config=agent_config,
        runtime_config=runtime_config,
        exec_mode=exec_mode,
        max_turns=max_turns,
        seed=seed,
        evaluators=evaluators,
        preflight_fingerprint=pfp,
    )


def build_submission_plan(
    *,
    scenario_data: dict[str, Any],
    resolved_req: ResolvedExecutionRequest,
    scope: dict[str, Any],
    created_by: str,
    trusted_metadata: dict[str, Any],
) -> tuple[Any, dict[str, Any]]:
    """Build the canonical ExecutionManifest and dispatch metadata shared by CLI and REST."""
    from agentv_runtime.manifest import ManifestBuilder

    scope_dict = dict(scope)
    manifest = ManifestBuilder.build(
        scenario_data=scenario_data,
        agent_config=resolved_req.agent_config,
        runtime_config=resolved_req.runtime_config,
        tenant_id=str(scope_dict.get("tenant_id") or "default"),
        workspace_id=str(scope_dict.get("workspace_id") or "default"),
        scope=scope_dict,
        created_by=created_by,
        metadata=trusted_metadata,
        execution_mode=resolved_req.exec_mode,
        preflight_fingerprint=resolved_req.preflight_fingerprint,
        seed=resolved_req.seed,
        evaluators=resolved_req.evaluators,
    )
    execution_metadata = {
        **trusted_metadata,
        "agent": resolved_req.agent_config.get("endpoint"),
        "protocol": resolved_req.agent_config.get("protocol"),
        "agent_config": resolved_req.agent_config,
        "execution_mode": resolved_req.exec_mode,
        "execution_mode_declared": True,
        "execution_manifest": manifest.to_dict(),
        "runtime_context": scope_dict,
    }
    return manifest, execution_metadata


def submit_console_evaluation(
    *,
    run_id: str,
    scenario_data: dict[str, Any],
    identifier: str,
    resolved_req: ResolvedExecutionRequest,
    scope: dict[str, Any],
    created_by: str,
    trusted_metadata: dict[str, Any],
    run_store: Any,
    backend: Any,
    submit_deps: dict[str, Any] | None = None,
) -> Any:
    """Canonical REST/Console submission through ManifestBuilder + RunStore + ExecutionBackend."""
    scope_dict = dict(scope)
    manifest, execution_metadata = build_submission_plan(
        scenario_data=scenario_data,
        resolved_req=resolved_req,
        scope=scope_dict,
        created_by=created_by,
        trusted_metadata=trusted_metadata,
    )
    agent_name = str(resolved_req.agent_config.get("agent_name") or "default_agent")
    run_store.reserve_submission(
        run_id=run_id,
        scenario_id=str(scenario_data.get("id") or identifier),
        agent_id=agent_name,
        metadata={
            **trusted_metadata,
            "agent_name": agent_name,
            "protocol": resolved_req.agent_config.get("protocol"),
            "model": resolved_req.agent_config.get("model"),
            "execution_mode": resolved_req.exec_mode,
            "runtime_context": scope_dict,
        },
        context=scope_dict,
        idempotency_key=manifest.manifest_id,
    )
    run_store.transition_submission(run_id, "RESERVED", "DISPATCHED", context=scope_dict)
    backend.submit(
        run_id=run_id,
        scenario_data=scenario_data,
        background=True,
        run_store=run_store,
        context=scope,
        **(submit_deps or {}),
        provider_submission=True,
        max_turns=resolved_req.max_turns,
        metadata=execution_metadata,
    )
    run_store.transition_submission(run_id, "DISPATCHED", "RUNNING", context=scope_dict)
    return manifest


async def submit_cli_evaluation(
    *,
    scenario: dict[str, Any],
    run_id: str | None,
    attempts: int,
    base_seed: int | None,
    execution_mode: str | None,
    clean_args: dict[str, Any],
    plugin_provenance: dict[str, Any],
    agent_metadata: dict[str, Any],
    runtime_metadata: dict[str, Any] | None = None,
    runner: Any = None,
    engine_run_fn: Any,
    context: dict[str, Any] | None = None,
) -> Any:
    """Canonical CLI submission normalizing request & manifest before invoking the engine."""
    if not isinstance(scenario, Mapping):
        return await engine_run_fn(
            scenario,
            **({"runner": runner} if runner is not None else {}),
            run_id=run_id,
            attempts=attempts,
            seed=base_seed,
            metadata={
                **(runtime_metadata or {}),
                "args": clean_args,
                "plugin_provenance": plugin_provenance,
                **agent_metadata,
            },
        )
    scen_dict = dict(scenario)
    if execution_mode in ("live", "hybrid", "simulated"):
        scen_dict["execution_mode"] = execution_mode

    scen_id = str(
        scen_dict.get("id") or (scen_dict.get("metadata") or {}).get("id") or "cli-scenario"
    )

    def _manifest_safe(value: Any) -> Any:
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        if isinstance(value, list):
            return [_manifest_safe(item) for item in value if not callable(item)]
        if isinstance(value, dict):
            return {
                str(k): _manifest_safe(v)
                for k, v in value.items()
                if not callable(v)
                and (v is None or isinstance(v, (str, int, float, bool, list, dict)))
            }
        return str(value) if not callable(value) else None

    safe_agent_meta = _manifest_safe(agent_metadata) or {}
    safe_args = _manifest_safe(clean_args) or {}
    safe_prov = _manifest_safe(plugin_provenance) or {}
    safe_rt_meta = _manifest_safe(runtime_metadata or {}) or {}

    req_payload: dict[str, Any] = {
        "protocol": safe_agent_meta.get("protocol"),
        "agent_name": safe_agent_meta.get("agent_name"),
        "endpoint": safe_agent_meta.get("agent"),
        **({"execution_mode": execution_mode} if execution_mode else {}),
        **({"seed": base_seed} if base_seed is not None else {}),
    }
    rt_ctx = (runtime_metadata or {}).get("runtime_context")
    scope: dict[str, Any] = (
        dict(context)
        if context is not None
        else (
            dict(rt_ctx)
            if isinstance(rt_ctx, dict)
            else {"tenant_id": "default", "workspace_id": "default"}
        )
    )
    resolved_req = resolve_execution_request(
        req_payload, scen_dict, scope=scope, identifier=scen_id
    )
    manifest_metadata = {
        **safe_rt_meta,
        "args": safe_args,
        "plugin_provenance": safe_prov,
        **safe_agent_meta,
    }
    manifest, _ = build_submission_plan(
        scenario_data=scen_dict,
        resolved_req=resolved_req,
        scope=scope,
        created_by="cli",
        trusted_metadata=manifest_metadata,
    )
    cli_metadata = {
        **(runtime_metadata or {}),
        "args": clean_args,
        "plugin_provenance": plugin_provenance,
        **agent_metadata,
        "execution_manifest": manifest.to_dict(),
        "preflight_fingerprint": resolved_req.preflight_fingerprint,
        "runtime_context": scope,
    }
    return await engine_run_fn(
        scen_dict,
        **({"runner": runner} if runner is not None else {}),
        run_id=run_id,
        attempts=attempts,
        seed=base_seed,
        metadata=cli_metadata,
    )


class HitlResolutionError(Exception):
    """Typed HITL resolution/resumption failure shared by CLI and REST adapters."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def resolve_and_resume_hitl(
    *,
    run_id: str,
    approval_token: str,
    decision: str,
    reviewer: str,
    reason: str | None = None,
    approval_store: Any,
    run_store: Any,
    backend: Any,
    plugin_manager: Any,
    context: dict[str, Any] | None = None,
    scope: Any = None,
    reviewer_roles: set[str] | None = None,
    allow_already_resolved: bool = False,
    background: bool = False,
) -> dict[str, Any]:
    """Canonical HITL approval resolution + backend resumption shared by CLI and REST."""
    from agentv_runtime.scope import ScopeToken
    from eval_runner.session_components.approval_manager import SessionApprovalManager

    normalized_decision = (decision or "").upper().strip()
    if normalized_decision not in {"APPROVED", "REJECTED"}:
        raise HitlResolutionError("decision must be APPROVED or REJECTED", 400)
    if not approval_token:
        raise HitlResolutionError("A durable approval token is required to resume a run", 400)

    req = approval_store.get_request(approval_token)
    if not req:
        raise HitlResolutionError("Approval token was not found", 404)
    if req.run_id != run_id:
        raise HitlResolutionError("Approval token is not bound to this run", 409)

    run_context = context if context is not None else (dict(req.scope) or None)
    if run_context and context is None and run_store.get_run(run_id) is not None:
        if run_store.get_run(run_id, context=run_context) is None:
            raise HitlResolutionError(
                "Run is not available from the approval request's provider scope.", 404
            )

    already_resolved = req.status in ("APPROVED", "REJECTED")
    if already_resolved and not allow_already_resolved:
        raise HitlResolutionError("Approval token has already been resolved", 409)
    if (
        not already_resolved
        and reviewer_roles is not None
        and req.required_role
        and req.required_role not in reviewer_roles
    ):
        raise HitlResolutionError(
            f"Reviewer role does not satisfy the approval requirement "
            f"(required: {req.required_role})",
            403,
        )

    if already_resolved and req.status == "REJECTED":
        normalized_decision = "REJECTED"
        prior = run_store.get_run(run_id, context=run_context or None) or {}
        if str(prior.get("status", "")).upper() in {"FAILED", "ABORTED", "CANCELLED", "SEALED"}:
            return {
                "status": "REJECTED",
                "run_id": run_id,
                "approval_token": approval_token,
                "already_resolved": True,
                "decided_by": req.decided_by,
            }
    if already_resolved and req.status != normalized_decision:
        raise HitlResolutionError("Decision conflicts with the durable approval outcome", 409)

    resolved_scope = scope or (ScopeToken.from_tags(run_context) if run_context else None)
    if not already_resolved:
        try:
            SessionApprovalManager(
                run_id=run_id,
                approval_store=approval_store,
                plugin_manager=plugin_manager,
                scope=resolved_scope,
                run_store=run_store,
            ).resolve_durable_request(
                approval_token=approval_token,
                decision=normalized_decision,
                decided_by=reviewer,
                decision_reason=reason,
            )
        except PermissionError as exc:
            raise HitlResolutionError(str(exc), 403) from exc
        except (KeyError, ValueError) as exc:
            raise HitlResolutionError(str(exc), 409) from exc

    if background:
        bg_kwargs: dict[str, Any] = {
            "resumption_token": approval_token,
            "background": True,
            "run_store": run_store,
            "context": run_context,
        }
        if normalized_decision == "REJECTED":
            bg_kwargs["metadata"] = {"resumption_decision": "REJECTED"}
        try:
            resumed = backend.resume(run_id, **bg_kwargs)
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as exc:
            if normalized_decision == "REJECTED":
                resumed = None
            else:
                msg = str(exc).lower()
                if (
                    "unavailable" in msg
                    or "missing" in msg
                    or "not found" in msg
                    or "checkpoint" in msg
                ):
                    resumed = None
                else:
                    raise
        if normalized_decision == "REJECTED":
            return {
                "status": "REJECTED",
                "run_id": run_id,
                "approval_token": approval_token,
                "already_resolved": already_resolved,
                "decided_by": req.decided_by,
                "result": resumed,
            }
        if resumed is None:
            return {"status": "NOT_FOUND", "run_id": run_id, "result": None}
        return {
            "status": "RUNNING",
            "run_id": run_id,
            "approval_token": approval_token,
            "already_resolved": already_resolved,
            "decided_by": req.decided_by,
            "result": resumed,
        }

    resume_kwargs: dict[str, Any] = {
        "run_id": run_id,
        "resumption_token": approval_token,
        "background": False,
    }
    if normalized_decision == "REJECTED":
        resume_kwargs["metadata"] = {"resumption_decision": "REJECTED"}
    if run_context:
        resume_kwargs["run_store"] = run_store
        resume_kwargs["context"] = run_context
    if normalized_decision == "REJECTED":
        try:
            resumed = backend.resume(**resume_kwargs)
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
            return {
                "status": "REJECTED",
                "run_id": run_id,
                "approval_token": approval_token,
                "already_resolved": already_resolved,
                "decided_by": req.decided_by,
                "result": None,
            }
    else:
        resumed = backend.resume(**resume_kwargs)
    completed_run = run_store.get_run(run_id, context=run_context or None) or {}
    terminal_status = str(completed_run.get("status") or "").upper()
    return {
        "status": "REJECTED"
        if normalized_decision == "REJECTED"
        and terminal_status in {"FAILED", "ABORTED", "CANCELLED", "SEALED"}
        else terminal_status or "COMPLETED",
        "runtime_status": terminal_status,
        "run_id": run_id,
        "approval_token": approval_token,
        "already_resolved": already_resolved,
        "decided_by": req.decided_by,
        "result": resumed,
    }
