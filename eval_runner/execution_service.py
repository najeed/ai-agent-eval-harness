"""Canonical execution request normalization and submission service shared by CLI and API."""

from __future__ import annotations

import os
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
    from eval_runner import config

    meta = data.get("metadata") or {}
    scen_meta = (scen_data.get("metadata") or {}) if isinstance(scen_data, dict) else {}
    declared_agent = scen_meta.get("agent")
    if not isinstance(declared_agent, dict):
        declared_agent = {}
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
        or declared_agent.get("protocol")
        or "http"
    )
    if resolved_protocol in ("custom_http", "http_rest"):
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
        or declared_agent.get("endpoint")
        or config.AGENT_API_URL,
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
    max_turns = next(
        source["max_turns"]
        for source in (raw_runtime_config, scen_runtime_cfg, data, {"max_turns": 10})
        if source.get("max_turns") is not None
    )
    runtime_config = {
        "max_turns": max_turns,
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
    attempts: int
    seed: int | None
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
    from eval_runner.engine import MAX_ENGINE_ATTEMPTS

    max_turns = runtime_config["max_turns"]
    if type(max_turns) is not int or max_turns < 1:
        raise ValueError("max_turns must be a positive integer")
    attempts = data.get("attempts", 1)
    if type(attempts) is not int or not 1 <= attempts <= MAX_ENGINE_ATTEMPTS:
        raise ValueError(f"attempts must be an integer between 1 and {MAX_ENGINE_ATTEMPTS}")
    runtime_config["attempts"] = attempts
    if exec_mode not in {"", "live", "hybrid", "simulated"}:
        raise ValueError("execution_mode must be live, hybrid, or simulated")

    if "seed" in data and data["seed"] is not None:
        seed = data["seed"]
    elif "seed" in runtime_config and runtime_config["seed"] is not None:
        seed = runtime_config["seed"]
    elif "seed" in scen_meta and scen_meta["seed"] is not None:
        seed = scen_meta["seed"]
    else:
        seed = None

    if seed is not None and type(seed) is not int:
        raise ValueError("seed must be an integer")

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
        attempts=attempts,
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
    from agentv_runtime.scope import ScopeToken
    from eval_runner.source_proof_policy import POLICY_FIELD, bind_source_proof_policies

    scope_dict = dict(scope)
    manifest_metadata = dict(trusted_metadata)
    manifest_metadata.pop(POLICY_FIELD, None)
    source_policies = bind_source_proof_policies(scenario_data, ScopeToken.from_tags(scope).digest)
    if source_policies:
        manifest_metadata[POLICY_FIELD] = source_policies
    manifest = ManifestBuilder.build(
        scenario_data=scenario_data,
        agent_config=resolved_req.agent_config,
        runtime_config=resolved_req.runtime_config,
        tenant_id=str(scope_dict.get("tenant_id") or "default"),
        workspace_id=str(scope_dict.get("workspace_id") or "default"),
        scope=scope_dict,
        created_by=created_by,
        metadata=manifest_metadata,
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
        "preflight_fingerprint": resolved_req.preflight_fingerprint,
        "runtime_context": scope_dict,
    }
    return manifest, execution_metadata


class ExecutionPreflightError(ValueError):
    """A missing or stale fingerprint for the normalized execution request."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.message = message


def validate_execution_preflight(
    request: ResolvedExecutionRequest, provided: str | None, *, bypass: bool = False
) -> None:
    from eval_runner import config

    if provided is not None:
        if provided != request.preflight_fingerprint:
            raise ExecutionPreflightError(
                "PreflightFingerprintMismatch", "Stale or mismatched preflight fingerprint"
            )
    elif not bypass and (
        config.is_production() or os.getenv("EVAL_REQUIRE_PREFLIGHT", "").lower() == "true"
    ):
        raise ExecutionPreflightError("PreflightRequired", "Missing preflight fingerprint")


def authorize_and_validate_preflight(
    request: ResolvedExecutionRequest,
    provided: str | None,
    *,
    bypass: bool = False,
    actor_can_bypass: bool = False,
    is_production: bool | None = None,
) -> None:
    """Enforce one centralized preflight and bypass authorization policy across CLI and REST."""
    from eval_runner import config

    prod = config.is_production() if is_production is None else bool(is_production)
    if bypass and prod and not actor_can_bypass:
        raise PermissionError(
            "Forbidden: force_launch is prohibited in production without "
            "system administration privileges."
        )
    validate_execution_preflight(request, provided, bypass=bypass)


def submit_evaluation(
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
    background: bool,
    provided_fingerprint: str | None = None,
    bypass_readiness: bool = False,
    bypass_principal: str | None = None,
) -> tuple[Any, Any]:
    """Validate, reserve and dispatch a scope-bound execution for either transport."""
    from eval_runner.loader import validate_scenario_structure
    from eval_runner.services.execution_readiness import evaluate_execution_checks
    from eval_runner.services.run_access import is_safe_run_id

    if not is_safe_run_id(run_id):
        raise ValueError("Valid Run ID is required")
    valid, errors = validate_scenario_structure(scenario_data, profile="full")
    if not valid:
        raise ValueError("Scenario failed executable validation: " + "; ".join(errors))
    authorize_and_validate_preflight(
        resolved_req,
        provided_fingerprint,
        bypass=bypass_readiness,
        actor_can_bypass=bool(bypass_principal),
        is_production=True,
    )

    scope_dict = dict(scope)
    runner = (submit_deps or {}).get("runner")
    checks = evaluate_execution_checks(
        resolved_req.agent_config,
        scenario_data,
        injected_adapters=getattr(runner, "adapters", None),
    )
    blocked = [
        check
        for check in checks
        if check["status"] == "FAILED" and (check.get("non_bypassable") or not bypass_readiness)
    ]
    if blocked:
        raise ExecutionPreflightError(
            "ExecutionReadinessBlocked", "; ".join(check["message"] for check in blocked)
        )
    trusted_metadata = {
        **trusted_metadata,
        "admission_readiness": {
            "checks": [{"name": check["name"], "status": check["status"]} for check in checks],
            "bypassed_by": bypass_principal if bypass_readiness else None,
        },
    }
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
            "owner_pid": os.getpid(),
        },
        context=scope_dict,
        idempotency_key=manifest.manifest_id,
    )
    try:
        run_store.transition_submission(run_id, "RESERVED", "DISPATCHED", context=scope_dict)
        result = backend.submit(
            run_id=run_id,
            scenario_data=scenario_data,
            background=background,
            run_store=run_store,
            context=scope_dict,
            **(submit_deps or {}),
            provider_submission=True,
            max_turns=resolved_req.max_turns,
            attempts=resolved_req.attempts,
            seed=resolved_req.seed,
            metadata=execution_metadata,
        )
    except Exception:
        submission = run_store.get_submission(run_id, context=scope_dict)
        if submission and submission["state"] in ("RESERVED", "DISPATCHED", "RUNNING"):
            run_store.transition_submission(
                run_id, submission["state"], "FAILED", context=scope_dict
            )
        raise
    return manifest, result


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
    context: dict[str, Any] | None = None,
) -> Any:
    """Adapt CLI invocation inputs to the shared provider submission."""
    import inspect
    import uuid

    from eval_runner.runtime_services import (
        compose_runner_execution_backend,
        resolve_execution_backend,
        resolve_run_store,
    )

    scen_dict = dict(scenario)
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
        "attempts": attempts,
        "max_turns": clean_args.get("max_turns"),
        **({"execution_mode": execution_mode} if execution_mode else {}),
        **({"seed": base_seed} if base_seed is not None else {}),
    }
    bound_scope = (runtime_metadata or {}).get("runtime_context") if runner is not None else None
    if bound_scope and context and dict(context) != dict(bound_scope):
        raise PermissionError("CLI scope does not match the composed execution scope")
    scope = dict(
        context
        or bound_scope
        or {"org_id": "", "tenant_id": "", "workspace_id": "", "active_environment": ""}
    )
    resolved_req = resolve_execution_request(
        req_payload, scen_dict, scope=scope, identifier=scen_id
    )
    bypass = bool(clean_args.get("force") or clean_args.get("force_launch"))
    bypass_principal = None
    if bypass:
        from eval_runner.console.auth_manager import Permission, authenticate_cli_principal

        principal, authorized_scope = authenticate_cli_principal(Permission.SYSTEM_CONFIG)
        if dict(authorized_scope.tags) != {key: value for key, value in scope.items() if value}:
            raise PermissionError("Bypass principal scope does not match execution scope")
        bypass_principal = principal["id"]
    manifest_metadata = {
        **safe_rt_meta,
        "args": safe_args,
        "plugin_provenance": safe_prov,
        **safe_agent_meta,
    }
    execution_id = run_id if run_id is not None else f"run-{uuid.uuid4().hex}"
    if runner is not None:
        run_store = resolve_run_store(explicit=runner.run_store)
        backend = runner.execution_backend or compose_runner_execution_backend(runner)
    else:
        run_store = resolve_run_store()
        backend = resolve_execution_backend()
    _, result = submit_evaluation(
        run_id=execution_id,
        scenario_data=scen_dict,
        identifier=scen_id,
        resolved_req=resolved_req,
        scope=scope,
        created_by="cli",
        trusted_metadata=manifest_metadata,
        run_store=run_store,
        backend=backend,
        submit_deps={"runner": runner} if runner is not None else None,
        background=False,
        provided_fingerprint=clean_args.get("preflight_fingerprint"),
        bypass_readiness=bypass,
        bypass_principal=bypass_principal,
    )
    return await result if inspect.isawaitable(result) else result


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
    verified_principal: dict[str, Any] | None,
    reason: str | None = None,
    approval_store: Any,
    run_store: Any,
    backend: Any,
    plugin_manager: Any,
    context: dict[str, Any] | None = None,
    scope: Any = None,
    allow_already_resolved: bool = False,
    background: bool = False,
) -> dict[str, Any]:
    """Canonical HITL approval resolution + backend resumption shared by CLI and REST."""
    from agentv_runtime.scope import ScopeToken
    from eval_runner.console.auth_manager import (
        Permission,
        is_human_reviewer,
        verified_principal_can,
    )
    from eval_runner.session_components.approval_manager import SessionApprovalManager

    normalized_decision = (decision or "").upper().strip()
    if normalized_decision not in {"APPROVED", "REJECTED"}:
        raise HitlResolutionError("decision must be APPROVED or REJECTED", 400)
    if not approval_token:
        raise HitlResolutionError("A durable approval token is required to resume a run", 400)
    principal = verified_principal or {}
    reviewer = principal.get("id") or principal.get("principal_id")
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise HitlResolutionError("An authenticated reviewer is required to resolve approvals", 401)

    resolved_scope = scope or (ScopeToken.from_tags(context) if context else None)
    if resolved_scope is not None and dict(resolved_scope.tags) != dict(context or {}):
        raise HitlResolutionError("Reviewer scope does not match the request", 403)
    if not is_human_reviewer(principal):
        raise HitlResolutionError("This approval requires an authenticated human reviewer", 403)
    if not verified_principal_can(principal, Permission.HITL_RESOLVE, resolved_scope):
        raise HitlResolutionError("Reviewer lacks permission to resolve approvals", 403)
    reviewer_roles = set(principal.get("roles") or ())
    if principal.get("role"):
        reviewer_roles.add(principal["role"])
    req = approval_store.get_request(approval_token, scope=resolved_scope)
    if not req:
        raise HitlResolutionError("Approval token was not found", 404)

    request_context = dict(req.scope or {})
    if dict(context or {}) != request_context:
        raise HitlResolutionError("Approval token was not found", 404)
    if req.run_id != run_id:
        raise HitlResolutionError("Approval token is not bound to this run", 409)
    run_context = context
    if run_context and run_store.get_run(run_id, context=run_context) is None:
        raise HitlResolutionError("Run is not available in the execution scope", 404)

    already_resolved = req.status in ("APPROVED", "REJECTED")
    if req.required_role and req.required_role not in reviewer_roles:
        raise HitlResolutionError(
            f"Reviewer role does not satisfy the approval requirement "
            f"(required: {req.required_role})",
            403,
        )
    if already_resolved and not allow_already_resolved:
        raise HitlResolutionError("Approval token has already been resolved", 409)
    if (req.metadata or {}).get("consumption"):
        raise HitlResolutionError("Consumed approval cannot authorize another execution", 409)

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
