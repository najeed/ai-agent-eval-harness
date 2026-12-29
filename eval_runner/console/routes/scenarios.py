import asyncio
import copy
import json
import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from flask import Blueprint, current_app, g, jsonify, request
from werkzeug.exceptions import HTTPException

import eval_runner
from agentv_runtime.manifest import compute_preflight_fingerprint  # noqa: F401
from eval_runner import config, engine, loader, spec_parser, taxonomy  # noqa: F401
from eval_runner.catalog import ScenarioCatalog
from eval_runner.console.scenario_store import (
    ScenarioRevisionConflict,
    scenario_save_path,
    write_scenario,
)
from eval_runner.execution_service import (
    ExecutionPreflightError,
    resolve_execution_configs,
    resolve_execution_request,
)
from eval_runner.loader import VALID_VALIDATION_PROFILES, validate_scenario_structure
from eval_runner.mutations.mutation_registry import capability as mutation_capability
from eval_runner.services.execution_readiness import (  # noqa: F401
    UnsafeProbeDestination,
    _assert_safe_probe_destination,
    _NoRedirect,
    _open_readiness_probe,
    evaluate_execution_checks,
)

from ..auth_manager import Permission, active_runtime_context, require_permission
from ..providers import get_run_store

logger = logging.getLogger(__name__)


def _execution_scope_for_request(data: dict[str, Any]) -> dict[str, str] | None:
    """Get verified scope; retain the explicit test-auth seam only for tests."""
    context = active_runtime_context()
    if context is not None and context:
        return context
    scope = getattr(g, "runtime_scope", None)
    if scope is not None and scope.tags:
        return scope.tags
    # Backward-compatible unscoped service principals are authenticated but
    # cannot select a tenant from a request. Persist empty provenance rather
    # than inventing a Core-owned tenant/workspace name.
    if getattr(g, "verified_principal", None) is not None:
        return {
            "org_id": "",
            "tenant_id": "",
            "workspace_id": "",
            "active_environment": "",
        }
    if os.getenv("AGENTV_TEST_AUTH_BYPASS") == "1":
        return {
            "org_id": str(data.get("org_id", "default")),
            "tenant_id": str(data.get("tenant_id", "default")),
            "workspace_id": str(data.get("workspace_id", "default")),
            "active_environment": str(data.get("active_environment", "test")),
        }
    return None


# Server-authoritative lifecycle state machine adjacency matrix.
# Keys are current states; values are the set of legally reachable next states.
LEGAL_TRANSITIONS: dict[str, set[str]] = {
    "Draft": {"Validated", "Deprecated"},
    "Validated": {"Ready", "Draft", "Deprecated"},
    "Ready": {"Published", "Deprecated"},
    "Deprecated": set(),  # Terminal — no transitions out
    "Published": {"Deprecated"},
}

# States from which a mandatory non-empty reason is required
TRANSITION_REQUIRES_REASON: set[tuple[str, str]] = {
    ("Ready", "Deprecated"),
    ("Validated", "Deprecated"),
    ("Draft", "Deprecated"),
    ("Published", "Deprecated"),
    ("Validated", "Draft"),  # Regression requires an explanation
    ("Ready", "Published"),  # Formal publication requires a release justification
}

scenario_bp = Blueprint("scenarios", __name__)


def get_catalog():
    return ScenarioCatalog.get_instance()


@scenario_bp.route("/scenarios", methods=["GET"])
@require_permission(Permission.SCENARIOS_READ)
def list_scenarios():
    """Returns a faceted list of all scenarios."""
    query = request.args.get("q")
    industry = request.args.get("industry")
    difficulty = request.args.get("difficulty")
    sort_by = request.args.get("sort", "mtime")
    limit = int(request.args.get("limit", 10000))
    page = int(request.args.get("page", 1))
    offset = (page - 1) * limit

    # Fixture filtering heuristics
    raw_include_fixtures = request.args.get("include_fixtures")
    raw_is_fixture = request.args.get("is_fixture")
    tab = request.args.get("tab")

    is_fixture = None
    if raw_is_fixture is not None:
        is_fixture = raw_is_fixture.lower() in ("true", "1", "yes")
    elif tab in ("fixtures", "synthetic", "test"):
        is_fixture = True
    elif tab in ("canonical", "production", "benchmarks"):
        is_fixture = False
    elif raw_include_fixtures is not None and raw_include_fixtures.lower() in ("false", "0", "no"):
        is_fixture = False

    catalog = get_catalog()
    if not catalog.scenarios:
        catalog.load_index()

    search_kwargs = {
        "query": query,
        "industry": industry,
        "difficulty": difficulty,
        "sort_by": sort_by,
        "limit": limit,
        "offset": offset,
    }
    if is_fixture is not None:
        search_kwargs["is_fixture"] = is_fixture

    try:
        results = catalog.search(**search_kwargs)
    except TypeError:
        search_kwargs.pop("sort_by", None)
        try:
            results = catalog.search(**search_kwargs)
        except TypeError:
            search_kwargs.pop("is_fixture", None)
            results = catalog.search(**search_kwargs)

    return jsonify(
        {
            "scenarios": results,
            "total_count": len(catalog.scenarios),
            "all_industries": catalog.get_all_industries(),
            "page": page,
            "limit": limit,
        }
    )


@scenario_bp.route("/scenarios/<scenario_id>", methods=["GET"])
@require_permission(Permission.SCENARIOS_READ)
def get_canonical_scenario(scenario_id: str):
    """
    Returns the complete, authoritative canonical AES scenario document from disk.
    Guarantees no semantic stripping or dummy workflow synthesis.
    """
    from agentv_runtime.manifest import compute_scenario_hash
    from eval_runner import config

    catalog = get_catalog()
    abs_path = catalog.get_absolute_path(scenario_id)

    if not abs_path or not abs_path.exists():
        # Fallback direct search in industries or scenarios folder
        matches = list(
            config.PROJECT_ROOT.glob(f"industries/**/scenarios/{scenario_id}.json")
        ) + list(config.PROJECT_ROOT.glob(f"scenarios/**/{scenario_id}.json"))
        if matches:
            abs_path = matches[0]

    if not abs_path or not abs_path.exists():
        return jsonify({"error": f"Scenario '{scenario_id}' not found in canonical catalog."}), 404

    try:
        with open(abs_path, encoding="utf-8") as f:
            data = json.load(f)
        scen_hash = compute_scenario_hash(data)
        meta = data.setdefault("metadata", {})
        meta.setdefault("version", "1.0.0")
        meta.setdefault("status", "Published" if "industries" in str(abs_path) else "Draft")
        try:
            rel_path = str(
                abs_path.resolve().relative_to(Path(config.PROJECT_ROOT).resolve())
            ).replace("\\", "/")
        except ValueError:
            try:
                rel_path = str(abs_path.relative_to(config.PROJECT_ROOT)).replace("\\", "/")
            except ValueError:
                logger.debug(
                    "get_canonical_scenario failed",
                    extra={"operation": "get_canonical_scenario"},
                    exc_info=True,
                )
                rel_path = str(abs_path).replace("\\", "/")

        return jsonify(
            {
                "scenario": data,
                "scenario_hash": scen_hash,
                "path": rel_path,
            }
        )
    except Exception as e:
        logger.error(f"Failed to read scenario file {abs_path}: {e}", exc_info=True)
        return jsonify({"error": f"Failed to read canonical scenario: {e}"}), 500


@scenario_bp.route("/scenarios/validate", methods=["POST"])
@require_permission(Permission.SCENARIOS_READ)
def validate_scenario_body():
    """
    Canonical body-only AES validation endpoint.
    Accepts any scenario JSON payload (no path param required) and returns
    structured errors and warnings suitable for inline composer display.
    """
    body = request.json or {}
    if not isinstance(body, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    raw_data = body.get("scenario") or body
    if not raw_data or not isinstance(raw_data, dict):
        return jsonify(
            {"valid": False, "errors": ["Request body must be a JSON scenario object"]}
        ), 400

    enforce_schema = bool(body.get("enforce_schema", True))
    profile = str(body.get("profile") or "full").strip()
    if profile not in VALID_VALIDATION_PROFILES:
        return jsonify(
            {
                "valid": False,
                "errors": [
                    f"Unsupported validation profile '{profile}'. "
                    f"Expected one of: {', '.join(VALID_VALIDATION_PROFILES)}"
                ],
            }
        ), 400
    valid, errors = validate_scenario_structure(
        raw_data, enforce_schema=enforce_schema, profile=profile
    )

    # Produce per-node error map for inline canvas annotation
    node_errors: dict[str, list[str]] = {}
    field_errors: list[dict[str, str]] = []
    for err in errors:
        # Try to associate with a node id if the message references one
        if "Node '" in err:
            try:
                nid = err.split("Node '")[1].split("'")[0]
                node_errors.setdefault(nid, []).append(err)
            except IndexError:
                field_errors.append({"field": "workflow", "message": err})
        else:
            field_errors.append({"field": "general", "message": err})

    return jsonify(
        {
            "valid": valid,
            "profile": profile,
            "errors": errors,
            "node_errors": node_errors,
            "field_errors": field_errors,
            "warnings": [],
            "status": "Validated" if valid else "Invalid",
        }
    )


@scenario_bp.route("/scenarios/<scenario_id>/validate", methods=["POST"])
@require_permission(Permission.SCENARIOS_READ)
def validate_scenario_schema(scenario_id):
    """
    Validates canonical scenario schema adherence and returns errors/warnings.
    """
    from eval_runner import config

    catalog = get_catalog()
    abs_path = catalog.get_absolute_path(scenario_id)
    if not abs_path or not abs_path.exists():
        ind_matches = list(config.PROJECT_ROOT.glob(f"industries/**/scenarios/{scenario_id}.json"))
        scen_matches = list(config.PROJECT_ROOT.glob(f"scenarios/**/{scenario_id}.json"))
        matches = ind_matches + scen_matches
        if matches:
            abs_path = matches[0]

    body = request.json or {}
    if not isinstance(body, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    raw_data = body.get("scenario")

    if not raw_data and abs_path and abs_path.exists():
        with open(abs_path, encoding="utf-8") as f:
            raw_data = json.load(f)

    if not raw_data:
        return jsonify({"valid": False, "errors": ["Scenario document missing or empty"]}), 400

    enforce_schema = bool(body.get("enforce_schema", True))
    profile = str(body.get("profile") or "full").strip()
    if profile not in VALID_VALIDATION_PROFILES:
        return jsonify(
            {
                "valid": False,
                "errors": [
                    f"Unsupported validation profile '{profile}'. "
                    f"Expected one of: {', '.join(VALID_VALIDATION_PROFILES)}"
                ],
            }
        ), 400
    valid, errors = validate_scenario_structure(
        raw_data, enforce_schema=enforce_schema, profile=profile
    )
    warnings: list[str] = []

    return jsonify(
        {
            "valid": valid,
            "profile": profile,
            "errors": errors,
            "warnings": warnings,
            "status": "Validated" if valid else "Invalid",
        }
    )


@scenario_bp.route("/scenarios/readiness", methods=["POST"])
@require_permission(Permission.SCENARIOS_READ)
def check_execution_readiness():
    """
    Validates true Execution Readiness across scenario, agent endpoint,
    tools, policies, environment, credentials, simulator dependencies, and signing configuration.
    """
    data = request.json or {}
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    scope = _execution_scope_for_request(data)
    if scope is None:
        return jsonify({"error": "Not found"}), 404
    scen_id = data.get("scenario_id") or data.get("path")
    logger.info("   [Preflight] Checking execution readiness for scenario='%s'", scen_id)

    checks: list[dict[str, Any]] = []

    # 1. Scenario Resolution & Validation
    from jsonschema import ValidationError

    scen_data = data.get("scenario_data")
    if not scen_data and isinstance(scen_id, str) and scen_id:
        try:
            from eval_runner.loader import load_scenario_file

            abs_path = _resolve_approved_scenario_path(scen_id, get_catalog())
            scen_data = load_scenario_file(abs_path)
        except (OSError, ValueError, ValidationError):
            logger.debug("Scenario preflight loading failed", exc_info=True)

    valid = False
    if not scen_data:
        checks.append(
            {
                "name": "Scenario Specification",
                "status": "FAILED",
                "tier": "CONFIGURED",
                "message": f"Scenario '{scen_id}' could not be resolved from disk or payload.",
            }
        )
    else:
        valid, issues = validate_scenario_structure(scen_data)
        if valid:
            checks.append(
                {
                    "name": "Scenario Specification",
                    "status": "PASSED",
                    "tier": "EXECUTABLE",
                    "message": "Scenario schema and DAG structure valid.",
                }
            )
        else:
            checks.append(
                {
                    "name": "Scenario Specification",
                    "status": "FAILED",
                    "tier": "CONFIGURED",
                    "message": f"Scenario has structural issues: {'; '.join(issues[:3])}",
                }
            )

    agent_config, _ = resolve_execution_configs(data, scen_data)
    operational_checks = evaluate_execution_checks(agent_config, scen_data if valid else None)
    checks.extend(operational_checks)

    # 4. Signing Backend & Vault
    from eval_runner.signing_readiness import check_signing_readiness

    signing_state = check_signing_readiness()
    if signing_state.is_verifiable:
        checks.append(
            {
                "name": "Cryptographic Sealer",
                "status": "PASSED",
                "tier": "VERIFIABLE",
                "signer_type": "SIGNED",
                "message": (
                    f"Configured persistent Ed25519 signer active ({signing_state.key_identifier})."
                ),
            }
        )
    elif signing_state.signer_type == "FAILED":
        checks.append(
            {
                "name": "Cryptographic Sealer",
                "status": "FAILED",
                "tier": "CONFIGURED",
                "signer_type": "FAILED",
                "message": signing_state.error_message
                or "Cryptographic signer health probe failed.",
            }
        )
    else:
        checks.append(
            {
                "name": "Cryptographic Sealer",
                "status": "WARNING",
                "tier": "PROVISIONAL",
                "signer_type": "NULL",
                "message": (
                    signing_state.error_message
                    or "No persistent signing key configured. Running with ephemeral/null signer. "
                    "Generated certificates will be PROVISIONAL."
                ),
            }
        )

    # Overall tier rollup
    tier_order = ["CONFIGURED", "REACHABLE", "HEALTHY", "EXECUTABLE", "VERIFIABLE"]
    overall_tier = "VERIFIABLE"
    for c in checks:
        t = c.get("tier", "CONFIGURED")
        if t in tier_order and tier_order.index(t) < tier_order.index(overall_tier):
            overall_tier = t

    from agentv_runtime.contracts import ReadinessState

    has_warnings = any(c.get("status") == "WARNING" for c in checks)

    # Core execution prerequisites: scenario and simulators must be valid,
    # and agent endpoint must be reachable
    scenario_ok = any(
        c.get("name") == "Scenario Specification" and c.get("status") == "PASSED" for c in checks
    )
    from agentv_runtime.contracts import (
        CertificationEligibility,
        ExecutionReadiness,
        SigningReadiness,
    )

    can_execute = scenario_ok and all(check["status"] != "FAILED" for check in operational_checks)
    has_trusted_signer = signing_state.is_verifiable
    post_run_evidence_complete = False
    run_id = data.get("run_id")
    if isinstance(run_id, str) and run_id:
        from eval_runner.services.run_summary import RunSummaryService

        post_run_evidence_complete = (
            RunSummaryService.get_authoritative_verdict(
                run_id,
                run_store=get_run_store(),
                context=active_runtime_context(),
            )
            == "VERIFIED"
        )

    execution_readiness = (
        ExecutionReadiness.READY_TO_EXECUTE if can_execute else ExecutionReadiness.BLOCKED
    )
    signing_mode = str(getattr(signing_state, "mode", "") or "").lower()
    if has_trusted_signer:
        signing_readiness = SigningReadiness.TRUSTED
    elif signing_mode in ("unavailable", "failed", "disabled"):
        signing_readiness = SigningReadiness.UNAVAILABLE
    else:
        signing_readiness = SigningReadiness.PROVISIONAL

    if not (isinstance(run_id, str) and run_id):
        certification_eligibility = CertificationEligibility.NOT_EVALUATED
    elif post_run_evidence_complete and has_trusted_signer:
        certification_eligibility = CertificationEligibility.CERTIFIABLE
    else:
        certification_eligibility = CertificationEligibility.INELIGIBLE

    if not can_execute:
        readiness_state = ReadinessState.BLOCKED
        ready = False
        is_executable = False
        is_verifiable = False
        overall_status = "FAILED"
    elif certification_eligibility == CertificationEligibility.CERTIFIABLE and not has_warnings:
        readiness_state = ReadinessState.CERTIFIABLE
        ready = True
        is_executable = True
        is_verifiable = True
        overall_status = "CERTIFIABLE"
    else:
        readiness_state = ReadinessState.READY_TO_EXECUTE
        ready = True
        is_executable = True
        is_verifiable = bool(has_trusted_signer and post_run_evidence_complete)
        overall_status = "CONFIGURED" if has_warnings else "READY"

    signing_type = "ed25519" if signing_state.is_verifiable else "ephemeral"
    try:
        resolved_req = resolve_execution_request(
            data,
            scen_data,
            scope=scope,
            identifier=str(scen_id or ""),
            compute_pfp_fn=compute_preflight_fingerprint,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc), "message": str(exc)}), 400

    manifest = {
        "scenario_id": resolved_req.scenario_id,
        "scenario_version": resolved_req.scenario_version,
        "scenario_hash": resolved_req.scen_hash,
        "readiness_state": readiness_state,
        "execution_readiness": execution_readiness,
        "signing_readiness": signing_readiness,
        "certification_eligibility": certification_eligibility,
        "readiness_tier": overall_tier,
        "is_executable": is_executable,
        "is_verifiable": is_verifiable,
        "execution_mode": resolved_req.exec_mode,
        "agent_config": resolved_req.agent_config,
        "runtime_config": resolved_req.runtime_config,
        "signing_backend": signing_type,
        "preflight_fingerprint": resolved_req.preflight_fingerprint,
        "checks": checks,
    }

    logger.info(
        "   [Preflight] Readiness complete for '%s': "
        "state=%s, tier=%s, executable=%s, verifiable=%s",
        scen_id,
        readiness_state,
        overall_tier,
        is_executable,
        is_verifiable,
    )

    return jsonify(
        {
            "ready": ready,
            "readiness_state": readiness_state,
            "state": readiness_state,
            "execution_readiness": execution_readiness,
            "signing_readiness": signing_readiness,
            "certification_eligibility": certification_eligibility,
            "is_executable": is_executable,
            "is_verifiable": is_verifiable,
            "execution_mode": resolved_req.exec_mode,
            "scenario_id": scen_id,
            "scenario_hash": resolved_req.scen_hash,
            "overall_status": overall_status,
            "readiness_tier": overall_tier,
            "preflight_fingerprint": resolved_req.preflight_fingerprint,
            "manifest": manifest,
            "checks": checks,
        }
    )


@scenario_bp.route("/scenarios", methods=["POST"])
@require_permission(Permission.SCENARIOS_WRITE)
def save_scenario():
    """
    Saves or creates a scenario definition.
    Enforces AES 1.4 schema validation, server-authoritative Draft default on create,
    and optimistic concurrency control via expected_revision_hash.
    """

    from eval_runner import config

    body = request.json or {}
    expected_rev = None
    if isinstance(body, dict) and "scenario" in body and isinstance(body["scenario"], dict):
        data = body["scenario"]
        expected_rev = body.get("expected_revision_hash")
    else:
        data = body

    if isinstance(data, dict):
        popped_rev = data.pop("expected_revision_hash", None)
        expected_rev = expected_rev or popped_rev
        if isinstance(data.get("metadata"), dict):
            popped_meta_rev = data["metadata"].pop("expected_revision_hash", None)
            expected_rev = expected_rev or popped_meta_rev
    else:
        return jsonify({"error": "Invalid payload: expected scenario JSON object"}), 400

    meta = data.setdefault("metadata", {})
    if not isinstance(meta, dict):
        return jsonify({"error": "Invalid scenario metadata"}), 400
    # Hoist and remove root-level name and title to conform to AES 1.4 root schema
    if "name" in data:
        root_name = data.pop("name")
        if root_name and not meta.get("name"):
            meta["name"] = str(root_name)
    if "title" in data:
        root_title = data.pop("title")
        if root_title and not meta.get("name"):
            meta["name"] = str(root_title)

    scen_id = meta.get("id") or data.get("id")
    if scen_id and "id" in data:
        data["id"] = scen_id
    industry = data.get("industry", meta.get("industry", "generic"))

    if not isinstance(scen_id, str) or not re.fullmatch(r"[a-zA-Z0-9_\-]+", scen_id):
        return jsonify({"error": "Invalid or missing scenario ID"}), 400

    scen_id = re.sub(r"[^a-zA-Z0-9_\-]", "_", scen_id)
    meta["id"] = scen_id
    meta.setdefault("version", data.get("version", "1.0.0"))

    try:
        save_path = scenario_save_path(config.PROJECT_ROOT, industry, scen_id)
    except (ValueError, OSError) as exc:
        return jsonify({"error": str(exc)}), 400

    valid, issues = validate_scenario_structure(data)

    # Server-authoritative lifecycle status enforcement:
    # Save must NEVER mutate lifecycle status directly on existing scenarios.
    # Creation defaults to Draft unless valid structure is provided with Validated/Ready;
    # editing existing files preserves the current on-disk status.
    # All status transitions must go exclusively through /api/scenarios/<id>/transition.
    if valid:
        meta["validated_at"] = datetime.now(UTC).isoformat()
        meta["validated_by"] = request.headers.get("X-User-Id", "system")

    try:
        scen_hash = write_scenario(save_path, data, expected_rev)
    except ScenarioRevisionConflict as exc:
        return jsonify(
            {
                "error": str(exc),
                "current_hash": exc.current_hash,
                "expected_hash": exc.expected_hash,
            }
        ), 409
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as e:
        logger.error(f"Failed to save scenario {scen_id}: {e}", exc_info=True)
        return jsonify({"error": f"Failed to save scenario: {str(e)}"}), 500

    try:
        ScenarioCatalog.get_instance().build_index()
    except Exception as idx_err:
        logger.warning(f"ScenarioCatalog build_index notice: {idx_err}", exc_info=True)

    try:
        rel_path = save_path.resolve().relative_to(Path(config.PROJECT_ROOT).resolve()).as_posix()
    except ValueError:
        try:
            rel_path = save_path.relative_to(config.PROJECT_ROOT).as_posix()
        except ValueError:
            rel_path = str(save_path).replace("\\", "/")

    return jsonify(
        {
            "status": "success",
            "id": scen_id,
            "scenario_id": scen_id,
            "path": rel_path,
            "scenario_hash": scen_hash,
            "version": meta["version"],
            "lifecycle_status": meta["status"],
            "scenario": data,
        }
    )


@scenario_bp.route("/scenarios/<scenario_id>/transition", methods=["POST"])
@require_permission(Permission.SCENARIOS_WRITE)
def transition_scenario_lifecycle(scenario_id):
    """
    Server-authoritative state machine transition:
    Draft -> Validated -> Ready -> Deprecated
    """

    from agentv_runtime.manifest import compute_scenario_hash
    from eval_runner import config

    data = request.json or {}
    target_status = data.get("target_status")
    allowed_statuses = set(LEGAL_TRANSITIONS.keys())
    if target_status not in allowed_statuses:
        return (
            jsonify(
                {"error": f"Invalid target_status. Must be one of: {sorted(allowed_statuses)}"}
            ),
            400,
        )

    catalog = ScenarioCatalog.get_instance()
    abs_path = catalog.get_absolute_path(scenario_id)
    if not abs_path or not abs_path.exists():
        matches = list(
            config.PROJECT_ROOT.glob(f"industries/**/scenarios/{scenario_id}.json")
        ) + list(config.PROJECT_ROOT.glob(f"scenarios/**/{scenario_id}.json"))
        if matches:
            abs_path = matches[0]

    if not abs_path or not abs_path.exists():
        return jsonify({"error": f"Scenario {scenario_id} not found"}), 404

    abs_path = Path(abs_path).resolve()
    if not abs_path.is_relative_to(Path(config.PROJECT_ROOT).resolve()):
        return jsonify({"error": "Scenario path is outside the project"}), 400
    try:
        with open(abs_path, encoding="utf-8") as f:
            scen_data = json.load(f)
        previous_revision = compute_scenario_hash(scen_data)
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as e:
        logger.debug(
            "transition_scenario_lifecycle failed",
            extra={"operation": "transition_scenario_lifecycle"},
            exc_info=True,
        )
        return jsonify({"error": f"Failed to load scenario: {e}"}), 500

    meta = scen_data.setdefault("metadata", {})
    should_enforce_schema = target_status in ("Validated", "Ready") and "aes_version" in scen_data
    valid, issues = validate_scenario_structure(scen_data, enforce_schema=should_enforce_schema)

    if target_status in ("Validated", "Ready") and not valid:
        return jsonify(
            {
                "error": f"Cannot transition to {target_status}: Scenario validation failed.",
                "issues": issues,
            }
        ), 400

    previous_status = meta.get("status", "Draft")

    # Enforce legal transition adjacency matrix
    legal_next = LEGAL_TRANSITIONS.get(previous_status, set())
    if target_status not in legal_next:
        return jsonify(
            {
                "error": (
                    f"Illegal lifecycle transition: '{previous_status}' → '{target_status}'. "
                    f"Legal next states from '{previous_status}': "
                    f"{sorted(legal_next) if legal_next else ['(none — terminal state)']}"
                ),
                "current_status": previous_status,
                "requested_status": target_status,
                "legal_transitions": sorted(legal_next),
            }
        ), 400

    # Require explicit reason for sensitive regressions and deprecations
    reason = data.get("reason", "").strip()
    if (previous_status, target_status) in TRANSITION_REQUIRES_REASON and not reason:
        return jsonify(
            {
                "error": (
                    f"Transition '{previous_status}' → '{target_status}' requires "
                    "a non-empty 'reason' field for audit traceability."
                )
            }
        ), 400

    import uuid as _uuid

    meta["status"] = target_status
    meta["transition_history"] = meta.get("transition_history") or []
    meta["transition_history"].append(
        {
            "revision_id": str(_uuid.uuid4()),
            "from": previous_status,
            "to": target_status,
            "timestamp": datetime.now(UTC).isoformat(),
            "actor": request.headers.get("X-User-Id", "system"),
            "reason": reason or "Lifecycle transition requested",
        }
    )
    try:
        write_scenario(
            abs_path,
            scen_data,
            data.get("expected_revision_hash") or previous_revision,
            preserve_status=False,
        )
    except ScenarioRevisionConflict as exc:
        return jsonify({"error": str(exc), "current_hash": exc.current_hash}), 409
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as e:
        logger.debug(
            "transition_scenario_lifecycle failed",
            extra={"operation": "transition_scenario_lifecycle"},
            exc_info=True,
        )
        return jsonify({"error": f"Failed to persist scenario transition: {e}"}), 500

    catalog.build_index()
    return jsonify(
        {
            "status": "success",
            "scenario_id": scenario_id,
            "lifecycle_status": target_status,
            "content_hash": meta["content_hash"],
        }
    )


@scenario_bp.route("/scenarios/refresh", methods=["POST"])
@require_permission(Permission.SCENARIOS_READ)
def refresh_index():
    """Triggers catalog re-indexing."""
    try:
        ScenarioCatalog.get_instance().build_index()
        return jsonify(
            {"status": "success", "scenario_count": len(ScenarioCatalog.get_instance().scenarios)}
        )
    except Exception as e:
        logger.error(f"Catalog refresh failed: {e}", exc_info=True)
        return jsonify({"error": str(e)}), 500


def _approved_scenario_roots(catalog: ScenarioCatalog) -> list[Path]:
    """Return resolved directory roots approved for REST scenario execution."""
    candidates = [
        config.PROJECT_ROOT / "scenarios",
        config.PROJECT_ROOT / "industries",
        catalog.root_dir / "scenarios",
        catalog.root_dir / "industries",
    ]
    extra = os.environ.get("AGENTV_APPROVED_SCENARIO_ROOTS", "")
    for entry in extra.split(os.pathsep):
        cleaned = entry.strip()
        if cleaned:
            candidates.append(Path(cleaned))
    roots: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        try:
            resolved = candidate.resolve(strict=False)
        except (OSError, RuntimeError):
            logger.warning("Unable to resolve configured scenario root", exc_info=True)
            continue
        if resolved not in seen:
            seen.add(resolved)
            roots.append(resolved)
    return roots


def _resolve_approved_scenario_path(raw_path: str, catalog: ScenarioCatalog) -> Path:
    """Resolve only regular files within server-approved scenario roots."""
    roots = _approved_scenario_roots(catalog)
    try:
        target = catalog.get_absolute_path(raw_path) or (config.PROJECT_ROOT / raw_path)
        resolved = target.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise PermissionError("Invalid scenario path") from exc
    if not any(resolved.is_relative_to(root) for root in roots):
        if Path(raw_path).name == raw_path and not target.exists():
            raise FileNotFoundError(f"Scenario not found: {raw_path}")
        raise PermissionError("Scenario path is outside approved scenario roots")
    if not resolved.is_file():
        raise FileNotFoundError(f"Scenario not found: {raw_path}")
    return resolved


@scenario_bp.route("/v1/evaluate", methods=["POST"])
@require_permission(Permission.EVAL_TRIGGER)
def evaluate_scenario():
    """
    Triggers an evaluation run bound to an immutable ExecutionManifest.
    """

    from eval_runner.runtime_services import resolve_execution_backend

    data = request.json or {}
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400
    scope = _execution_scope_for_request(data)
    if scope is None:
        # Do not permit caller-selected manifest provenance for an unscoped
        # principal, and do not reveal whether a requested scenario exists.
        return jsonify({"error": "Not found"}), 404
    raw_path = data.get("path")
    if not raw_path or not isinstance(raw_path, str):
        return jsonify({"error": "Missing scenario path"}), 400

    from jsonschema import ValidationError

    try:
        path = str(_resolve_approved_scenario_path(raw_path, ScenarioCatalog.get_instance()))
        scen = eval_runner.loader.load_scenario_file(path)
    except FileNotFoundError as exc:
        return jsonify({"error": str(exc), "message": str(exc)}), 404
    except PermissionError as exc:
        return jsonify({"error": str(exc), "message": str(exc)}), 403
    except (ValueError, ValidationError) as exc:
        return jsonify({"error": "Invalid scenario", "message": str(exc)}), 400

    identifier = Path(path).stem
    # [P0-12] Collision-proof run IDs: UUIDv7 suffix (time-ordered, unique).
    import uuid as _uuid

    _u7 = getattr(_uuid, "uuid7", None)
    unique_suffix = _u7().hex if callable(_u7) else _uuid.uuid4().hex
    run_id = f"run-{identifier}-{unique_suffix}"

    # [N1 Server-Side Readiness Enforcement]
    meta = data.get("metadata") or {}
    force_launch = bool(data.get("force_launch") or meta.get("force_launch"))
    provided_fingerprint = (
        data.get("preflight_fingerprint")
        or meta.get("preflight_fingerprint")
        or meta.get("fingerprint")
    )

    principal = getattr(g, "verified_principal", None)
    bypass_principal = None
    if force_launch:
        from eval_runner.console.auth_manager import (
            active_runtime_scope,
            verified_principal_can,
        )

        identity = principal and (principal.get("id") or principal.get("principal_id"))
        if not identity or not verified_principal_can(
            principal, Permission.SYSTEM_CONFIG, active_runtime_scope()
        ):
            return jsonify({"error": "Bypassing operational readiness requires authorization"}), 403
        bypass_principal = identity

    try:
        resolved_req = resolve_execution_request(
            data,
            scen,
            scope=scope,
            identifier=identifier,
            compute_pfp_fn=compute_preflight_fingerprint,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc), "message": str(exc)}), 400
    run_store = get_run_store()
    composed = {}
    if "agentv_execution_composer" in current_app.extensions:
        try:
            composer = current_app.extensions["agentv_execution_composer"]
            if not callable(composer):
                raise ValueError("Invalid execution composer")
            composed = composer(scope=dict(scope), run_store=run_store)
            if not isinstance(composed, dict):
                raise ValueError("Invalid execution composition")
            for key, methods in {
                "runner": ("run",),
                "approval_store": ("get_request",),
                "checkpoint_store": ("save", "load"),
                "artifact_store": ("store_artifact", "get_artifact"),
            }.items():
                if any(
                    not callable(getattr(composed.get(key), method, None)) for method in methods
                ):
                    raise ValueError("Incomplete execution composition")
            composed_meta = copy.deepcopy(composed.get("metadata"))
            if (
                not isinstance(composed_meta, dict)
                or not isinstance(composed_meta.get("actor"), dict)
                or not composed_meta["actor"]
                or not isinstance(composed_meta.get("provider_fingerprint"), str)
                or not composed_meta["provider_fingerprint"]
                or (
                    "runtime_context" in composed_meta and composed_meta["runtime_context"] != scope
                )
            ):
                raise ValueError("Missing trusted execution binding")
            composed = dict(composed, metadata=composed_meta)
        except HTTPException:
            raise
        except Exception:
            logger.error("Application execution composition failed", exc_info=True)
            return jsonify({"error": "Application execution composition unavailable"}), 503
    from eval_runner.execution_service import submit_evaluation

    composed_meta = dict(composed.get("metadata") or {})
    trusted_metadata = {
        **(data.get("metadata") if isinstance(data.get("metadata"), dict) else {}),
        **composed_meta,
        "runtime_context": dict(scope),
    }
    backend = resolve_execution_backend()
    # The accepted-run projection and the executing runner must use the same
    # authoritative provider.  Leaving this injection out permits the backend
    # to resolve a different/default store after dispatch, splitting a single
    # run between the Control Plane lifecycle record and local trace files.
    submit_deps = {
        key: composed[key]
        for key in ("runner", "approval_store", "checkpoint_store", "artifact_store")
        if composed.get(key) is not None
    }
    try:
        manifest, _ = submit_evaluation(
            run_id=run_id,
            scenario_data=scen,
            identifier=identifier,
            resolved_req=resolved_req,
            scope=scope,
            created_by=str(getattr(g, "verified_principal", {}).get("id", "system")),
            trusted_metadata=trusted_metadata,
            run_store=run_store,
            backend=backend,
            submit_deps=submit_deps,
            background=True,
            provided_fingerprint=provided_fingerprint,
            bypass_readiness=force_launch,
            bypass_principal=bypass_principal,
        )
    except PermissionError as exc:
        return jsonify({"error": str(exc)}), 403
    except ExecutionPreflightError as exc:
        return jsonify(
            {
                "error": str(exc),
                "message": exc.message,
                "expected_fingerprint": resolved_req.preflight_fingerprint,
                "provided_fingerprint": provided_fingerprint,
            }
        ), 400
    except ValueError as exc:
        return jsonify({"error": str(exc), "message": str(exc)}), 400

    return jsonify(
        {
            "status": "started",
            "run_id": run_id,
            "manifest_id": manifest.manifest_id,
            # [Chain binding] The immutable revision identity of what was
            # launched — surfaced so the UI can display it immediately.
            "scenario_hash": manifest.scenario_hash,
            "scenario_version_id": manifest.scenario_version,
            "manifest": manifest.to_dict(),
            "message": f"Evaluation of {path} initiated with manifest {manifest.manifest_id}.",
        }
    )


@scenario_bp.route("/v1/taxonomy", methods=["GET"])
@require_permission(Permission.SCENARIOS_READ)
def get_taxonomy():
    """Roadmap: Display the official AEH failure taxonomy."""
    return jsonify({"categories": eval_runner.taxonomy.CATEGORIES})


@scenario_bp.route("/v1/mutations", methods=["GET"])
@require_permission(Permission.SCENARIOS_READ)
def list_available_mutations():
    """Returns the unified mutation catalog (Core + Enterprise + Tenant), tenant-filtered."""
    import eval_runner.mutations.mutator

    context = active_runtime_context()
    # Query parameters are presentation inputs, never mutation catalog scope.
    org_id = context.get("org_id") if context is not None else None
    catalog = eval_runner.mutations.mutator.mutation_service.list_mutation_catalog(org_id=org_id)
    return jsonify(
        {
            "status": "success",
            "mutations": [
                {
                    **m.to_dict(),
                    "capability": mutation_capability(m.id),
                    "description": (
                        "Generation-only template edit; no bound execution coverage. "
                        + m.description
                        if mutation_capability(m.id).get("generation_only")
                        else m.description
                    ),
                }
                for m in catalog
            ],
            "total": len(catalog),
        }
    )


@scenario_bp.route("/v1/mutate", methods=["POST"])
@require_permission(Permission.SCENARIOS_WRITE)
def mutate_scenario():
    """Roadmap: Programmatic mutation with raw content or file support."""
    from eval_runner import config, utils

    data = request.json or {}
    if not isinstance(data, dict):
        return jsonify({"status": "error", "message": "Expected a JSON object"}), 400
    mutation_type = data.get("type", "typo")
    mutation_spec: str | dict[str, Any] = {"type": mutation_type}
    for option in ("profile", "target_node_ids", "placement"):
        if option in data:
            mutation_spec[option] = data[option]
    seed = data.get("seed")
    from eval_runner.mutations.generation import validate_seed

    try:
        validate_seed(seed)
    except ValueError as exc:
        return jsonify({"status": "error", "error": "invalid_seed", "message": str(exc)}), 400

    output_path = data.get("output_path")
    if output_path and not utils.is_path_safe(output_path, config.PROJECT_ROOT):
        return jsonify({"error": "Access denied: output_path outside project root"}), 403

    # Support raw content, scenario ID, or input path
    raw_content = data.get("raw_json")
    scenario_id = data.get("scenario_id")
    if raw_content:
        scenario = raw_content
    elif scenario_id:
        catalog = ScenarioCatalog.get_instance()
        abs_path = catalog.get_absolute_path(scenario_id)
        if not abs_path or not abs_path.exists():
            return jsonify({"error": f"Scenario {scenario_id} not found"}), 404
        with open(abs_path, encoding="utf-8") as f:
            scenario = json.load(f)
    else:
        input_path = data.get("input_path")
        if not input_path:
            return jsonify({"error": "Missing input_path, scenario_id or raw_json"}), 400

        # Path Traversal Guard
        if not utils.is_path_safe(input_path, config.PROJECT_ROOT):
            return jsonify({"error": "Access denied: input_path outside project root"}), 403

        if not Path(input_path).exists():
            return jsonify({"error": f"input_path not found: {input_path}"}), 400

        with open(input_path, encoding="utf-8") as f:
            scenario = json.load(f)

    try:
        import eval_runner.mutations.mutator
        from eval_runner.mutations.generation import generate_and_validate_variant

        mutated, lint_report = generate_and_validate_variant(
            scenario,
            mutation_spec,
            seed=seed,
            name=f"{scenario_id or 'scenario'}_mutated_{mutation_type}.json",
            mutator_mod=eval_runner.mutations.mutator,
        )
        if lint_report["status"] == "fail":
            return jsonify(
                {
                    "status": "error",
                    "error": "invalid_variant",
                    "message": "Generated scenario failed validation",
                    "lint_report": lint_report,
                    "operation": "scenario_generation",
                    "delivery_status": "NOT_EXECUTED",
                }
            ), 422

        # Optionally save to output path
        if output_path:
            eval_runner.mutations.mutator.save_mutated_scenario(mutated, Path(output_path))

        # This endpoint generates a mutated scenario definition; it does not
        # execute or verify fault delivery.  Keep the legacy success status for
        # existing clients while making that boundary explicit to the console.
        return jsonify(
            {
                "status": "success",
                "operation": "scenario_generation",
                "delivery_status": "NOT_EXECUTED",
                "mutated": mutated,
                "lint_report": lint_report,
            }
        )
    except (
        eval_runner.mutations.mutator.UnsupportedMutationError,
        eval_runner.mutations.mutator.InvalidPromptInjectionSpecError,
    ) as e:
        return jsonify({"status": "error", "error": "unsupported_mutation", "message": str(e)}), 400
    except ValueError as exc:
        return jsonify(
            {"status": "error", "error": "invalid_mutation_spec", "message": str(exc)}
        ), 400
    except (OSError, RuntimeError, TypeError, KeyError, AttributeError) as e:
        logger.debug(
            "mutate_scenario failed", extra={"operation": "mutate_scenario"}, exc_info=True
        )
        return jsonify({"status": "error", "message": str(e)}), 500


@scenario_bp.route("/v1/spec-to-eval", methods=["POST"])
@require_permission(Permission.SCENARIOS_WRITE)
def spec_to_eval():
    """Roadmap: Markdown PRD/Spec to AES JSON conversion."""
    from eval_runner import config

    data = request.json or {}
    try:
        scenario = asyncio.run(
            eval_runner.spec_parser.convert_spec_to_scenario(
                markdown_text=data.get("markdown"),
                input_path=data.get("input_path"),
                output_path=data.get("output_path"),
                allowed_root=config.PROJECT_ROOT,
            )
        )
        return jsonify({"status": "success", "scenario": scenario})
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    except (ValueError, FileNotFoundError) as e:
        return jsonify({"error": str(e)}), 400
    except (OSError, RuntimeError, TypeError, KeyError, AttributeError) as e:
        logger.debug("spec_to_eval failed", extra={"operation": "spec_to_eval"}, exc_info=True)
        return jsonify({"status": "error", "message": str(e)}), 500


@scenario_bp.route("/v1/auto-translate", methods=["POST"])
@require_permission(Permission.SCENARIOS_WRITE)
def auto_translate_spec():
    """
    Exposes auto-translation capability via the backend.
    Calls auto_translate.translate_to_scenario.
    Avoids client-side CORS issues and keeps the prompt template on the server.
    """
    from eval_runner.auto_translate import translate_to_scenario

    data = request.get_json() or {}
    text = data.get("text", "")
    model = data.get("model")
    industry = data.get("industry")

    if not text:
        return jsonify({"error": "Missing required field: text"}), 400

    try:
        scenario = asyncio.run(translate_to_scenario(text, model=model, industry=industry))
        return jsonify(scenario)
    except Exception as e:
        logger.error(f"Auto-translation failed: {e}", exc_info=True)
        return jsonify({"error": str(e), "message": "Failed to auto-translate specification."}), 500
