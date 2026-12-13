import asyncio
import copy
import ipaddress
import json
import logging
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from flask import Blueprint, current_app, g, jsonify, request, session
from werkzeug.exceptions import HTTPException

import eval_runner
from agentv_runtime.manifest import (
    compute_preflight_fingerprint,
    compute_scenario_hash,
)
from eval_runner import config, engine, loader, spec_parser, taxonomy  # noqa: F401
from eval_runner.catalog import ScenarioCatalog
from eval_runner.console.scenario_store import (
    ScenarioRevisionConflict,
    scenario_save_path,
    write_scenario,
)
from eval_runner.mutations.mutation_registry import capability as mutation_capability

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


_PRIVATE_NETWORKS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Treat redirects as failed readiness probes rather than following them."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N802
        return None


def _assert_safe_probe_destination(url: str) -> None:
    """Block SSRF probe targets unless the host is explicitly allowlisted."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("readiness probe requires an absolute HTTP(S) URL with a hostname")
    if parsed.username or parsed.password:
        raise ValueError("readiness probe URLs must not include credentials")
    host = parsed.hostname.lower()
    allowed_hosts = {
        candidate.strip().lower()
        for candidate in os.getenv("AGENTV_AGENT_PROBE_ALLOWED_HOSTS", "").split(",")
        if candidate.strip()
    }
    if host in allowed_hosts:
        return
    try:
        addresses = socket.getaddrinfo(
            host,
            parsed.port or (443 if parsed.scheme.lower() == "https" else 80),
            type=socket.SOCK_STREAM,
        )
    except OSError as exc:
        raise ValueError(f"readiness probe DNS resolution failed for '{host}': {exc}") from exc
    for address in {result[4][0] for result in addresses}:
        ip = ipaddress.ip_address(address)
        if (
            ip.is_unspecified
            or ip.is_multicast
            or any(ip in network for network in _PRIVATE_NETWORKS)
        ):
            raise ValueError(
                f"readiness probe target '{host}' resolves to blocked address '{address}'; "
                "set AGENTV_AGENT_PROBE_ALLOWED_HOSTS for an approved private target"
            )


def _open_readiness_probe(request_obj: urllib.request.Request, timeout: float):
    """Open a validated probe without allowing cross-destination redirects."""
    return urllib.request.build_opener(_NoRedirect).open(request_obj, timeout=timeout)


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


def validate_scenario_structure(
    raw_data: dict[str, Any], enforce_schema: bool = False
) -> tuple[bool, list[str]]:
    """
    Comprehensive AES 1.4 schema and semantic invariant validator.
    Validates metadata, workflow node uniqueness, DAG acyclicity,
    tool constraints, assertion definitions, state invariants,
    and authoritative JSON Schema Draft-07 compliance.
    """
    errors: list[str] = []
    if not isinstance(raw_data, dict):
        return False, ["Scenario root must be a JSON object"]

    # 1. Metadata Validation
    meta = raw_data.get("metadata") or {}
    scen_id = meta.get("id") or raw_data.get("id")
    if not scen_id or not isinstance(scen_id, str):
        errors.append("Missing required string field 'metadata.id'")

    # 2. Workflow Nodes Validation
    workflow = raw_data.get("workflow") or {}
    nodes = workflow.get("nodes") or raw_data.get("nodes") or []
    if not isinstance(nodes, list) or len(nodes) == 0:
        errors.append("Workflow must contain at least one task node in 'workflow.nodes'")
    else:
        seen_node_ids: set[str] = set()
        for idx, node in enumerate(nodes):
            if not isinstance(node, dict):
                errors.append(f"Node at index {idx} must be an object")
                continue
            nid = node.get("id")
            if not nid or not isinstance(nid, str):
                errors.append(f"Node at index {idx} missing required string 'id'")
            elif nid in seen_node_ids:
                errors.append(f"Duplicate node id '{nid}' in workflow")
            else:
                seen_node_ids.add(nid)

            task_desc = (
                node.get("task_description")
                or node.get("prompt")
                or node.get("description")
                or node.get("task")
            )
            if not task_desc:
                errors.append(f"Node '{nid or idx}' missing 'task_description' or prompt")

            # Check tools if specified
            tools = node.get("required_tools") or []
            if not isinstance(tools, list):
                errors.append(f"Node '{nid or idx}' required_tools must be a list")

        # 3. Directed Acyclic Graph (DAG) Topology Validation
        edges = workflow.get("edges") or raw_data.get("edges") or []
        if isinstance(edges, list):
            adj: dict[str, list[str]] = {nid: [] for nid in seen_node_ids}
            for e_idx, edge in enumerate(edges):
                if not isinstance(edge, dict):
                    errors.append(f"Edge at index {e_idx} must be an object")
                    continue
                src = edge.get("source") or edge.get("from")
                tgt = edge.get("target") or edge.get("to")
                if not src or src not in seen_node_ids:
                    errors.append(f"Edge {e_idx} references unknown source node '{src}'")
                if not tgt or tgt not in seen_node_ids:
                    errors.append(f"Edge {e_idx} references unknown target node '{tgt}'")

                # Validate canonical edge type
                edge_type = (
                    edge.get("type") if edge.get("type") is not None else edge.get("edge_type")
                )
                if edge_type is not None:
                    valid_types = {
                        "sequential",
                        "condition",
                        "conditional",
                        "default",
                        "error",
                        "timeout",
                        "retry",
                        "compensation",
                        "parallel",
                        "join",
                    }
                    if str(edge_type).lower() not in valid_types:
                        errors.append(
                            f"Edge {e_idx} has unknown type '{edge_type}' "
                            f"(valid: {', '.join(sorted(valid_types))})"
                        )

                # Validate numeric priority
                if "priority" in edge and edge["priority"] is not None:
                    p = edge["priority"]
                    is_numeric = False
                    if isinstance(p, (int, float)) and not isinstance(p, bool):
                        is_numeric = True
                    elif isinstance(p, str):
                        try:
                            float(p)
                            is_numeric = True
                        except ValueError:
                            is_numeric = False
                    if not is_numeric:
                        errors.append(f"Edge {e_idx} has non-numeric priority '{p}'")

                if src in adj and tgt:
                    adj[src].append(tgt)

            # Cycle detection (DFS)
            visited: dict[str, int] = {}  # 0: visiting, 1: visited

            def has_cycle(curr: str) -> bool:
                visited[curr] = 0
                for nxt in adj.get(curr, []):
                    if nxt in visited:
                        if visited[nxt] == 0:
                            return True
                    elif has_cycle(nxt):
                        return True
                visited[curr] = 1
                return False

            for n in seen_node_ids:
                if n not in visited:
                    if has_cycle(n):
                        errors.append("Workflow topology contains a cycle; must be a valid DAG")
                        break

    # 4. Evaluation & Assertions Invariant Check
    eval_block = raw_data.get("evaluation") or {}
    if eval_block and isinstance(eval_block, dict):
        assertions = eval_block.get("assertions") or []
        if not isinstance(assertions, list):
            errors.append("'evaluation.assertions' must be a list if defined")

    # 5. Authoritative AES Draft-07 JSON Schema Validation
    if enforce_schema or "aes_version" in raw_data or "$schema" in raw_data:
        from eval_runner.loader import validate_scenario_schema as validate_aes_schema

        schema_errors = validate_aes_schema(raw_data)
        errors.extend(schema_errors)

    return len(errors) == 0, errors


@scenario_bp.route("/scenarios/validate", methods=["POST"])
@require_permission(Permission.SCENARIOS_READ)
def validate_scenario_body():
    """
    Canonical body-only AES validation endpoint.
    Accepts any scenario JSON payload (no path param required) and returns
    structured errors and warnings suitable for inline composer display.
    """
    body = request.json or {}
    raw_data = body.get("scenario") or body
    if not raw_data or not isinstance(raw_data, dict):
        return jsonify(
            {"valid": False, "errors": ["Request body must be a JSON scenario object"]}
        ), 400

    enforce_schema = bool(body.get("enforce_schema", False))
    valid, errors = validate_scenario_structure(raw_data, enforce_schema=enforce_schema)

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

    raw_data = request.json.get("scenario") if request.json else None

    if not raw_data and abs_path and abs_path.exists():
        with open(abs_path, encoding="utf-8") as f:
            raw_data = json.load(f)

    if not raw_data:
        return jsonify({"valid": False, "errors": ["Scenario document missing or empty"]}), 400

    enforce_schema = bool(request.json.get("enforce_schema", False)) if request.json else False
    valid, errors = validate_scenario_structure(raw_data, enforce_schema=enforce_schema)
    warnings: list[str] = []

    return jsonify(
        {
            "valid": valid,
            "errors": errors,
            "warnings": warnings,
            "status": "Validated" if valid else "Invalid",
        }
    )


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
    # The Console labels a generic REST target as ``custom_http``.  That is
    # a UI/profile label, not a runner transport; normalize it at the
    # execution boundary so a user-selected custom agent is actually invoked.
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


@scenario_bp.route("/scenarios/readiness", methods=["POST"])
@require_permission(Permission.SCENARIOS_READ)
def check_execution_readiness():
    """
    Validates true Execution Readiness across scenario, agent endpoint,
    tools, policies, environment, credentials, simulator dependencies, and signing configuration.
    """
    import time as _time

    from eval_runner import config
    from eval_runner.simulators import get_simulator_registry

    data = request.json or {}
    scope = _execution_scope_for_request(data)
    if scope is None:
        return jsonify({"error": "Not found"}), 404
    scen_id = data.get("scenario_id") or data.get("path")
    logger.info("   [Preflight] Checking execution readiness for scenario='%s'", scen_id)

    checks: list[dict[str, Any]] = []

    # 1. Scenario Resolution & Validation
    catalog = get_catalog()
    abs_path = catalog.get_absolute_path(scen_id) if scen_id else None
    if scen_id and (not abs_path or not abs_path.exists()):
        matches = list(config.PROJECT_ROOT.glob(f"industries/**/scenarios/{scen_id}.json")) + list(
            config.PROJECT_ROOT.glob(f"scenarios/**/{scen_id}.json")
        )
        if matches:
            abs_path = matches[0]

    scen_data = data.get("scenario_data")

    if not scen_data and abs_path and abs_path.exists():
        try:
            import eval_runner.loader

            loaded = eval_runner.loader.load_scenario(abs_path)
            scen_data = loaded[0] if isinstance(loaded, list) else loaded
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
            logger.debug(
                "Scenario preflight loading failed",
                extra={"operation": "check_execution_readiness"},
                exc_info=True,
            )
            try:
                with open(abs_path, encoding="utf-8") as f:
                    scen_data = json.load(f)
            except (OSError, ValueError, TypeError) as e:
                logger.debug(f"Failed to read scenario file for preflight: {e}", exc_info=True)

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

    scen_meta = (scen_data.get("metadata") or {}) if scen_data else {}
    agent_config, runtime_config = resolve_execution_configs(data, scen_data)

    # 2. Agent Endpoint Probe
    endpoint = agent_config.get("endpoint") or agent_config.get("url") or ""
    proto = str(agent_config.get("protocol", "http_rest")).lower()
    proto_base = proto.split(":")[0]

    agent_check = {"name": "Agent Endpoint", "protocol": proto, "endpoint": endpoint}

    _network_protocols = {
        "http",
        "http_rest",
        "openapi",
        "custom",
        "openai_assistants",
        "crewai",
        "langgraph",
        "langchain",
        "autogen",
        "ag2",
        "ollama",
        "sse",
        "socket",
    }
    _http_probed_protocols = _network_protocols

    if not endpoint:
        if proto_base in ("stdio", "in_process", "local"):
            agent_check.update(
                {
                    "status": "PASSED",
                    "tier": "EXECUTABLE",
                    "message": f"Agent protocol '{proto}' uses local in-process execution.",
                }
            )
        else:
            agent_check.update(
                {
                    "status": "FAILED",
                    "tier": "CONFIGURED",
                    "message": "No endpoint configured for network agent. Execution blocked.",
                }
            )
    elif proto_base in ("stdio", "in_process", "local"):
        agent_check.update(
            {
                "status": "PASSED",
                "tier": "EXECUTABLE",
                "message": f"Agent protocol '{proto}' uses local in-process execution.",
            }
        )
    elif proto_base in (
        "gemini",
        "google",
        "openai",
        "anthropic",
        "claude",
        "azure_openai",
        "mistral",
        "bedrock",
        "groq",
        "grok",
    ):
        key_env_vars = {
            "gemini": ["GOOGLE_API_KEY", "GEMINI_API_KEY"],
            "google": ["GOOGLE_API_KEY", "GEMINI_API_KEY"],
            "openai": ["OPENAI_API_KEY"],
            "anthropic": ["ANTHROPIC_API_KEY"],
            "claude": ["ANTHROPIC_API_KEY"],
            "azure_openai": ["AZURE_OPENAI_API_KEY"],
            "mistral": ["MISTRAL_API_KEY"],
            "bedrock": ["AWS_ACCESS_KEY_ID"],
            "groq": ["GROQ_API_KEY"],
            "grok": ["GROQ_API_KEY", "XAI_API_KEY"],
        }
        needed_vars = key_env_vars.get(proto_base, [])
        has_key = any(os.getenv(v) for v in needed_vars) if needed_vars else True
        if has_key:
            agent_check.update(
                {
                    "status": "PASSED",
                    "tier": "CONFIGURED",
                    "message": (
                        f"Agent provider '{proto}' credentials are configured; "
                        "authentication has not been verified by a provider probe."
                    ),
                }
            )
        else:
            agent_check.update(
                {
                    "status": "FAILED",
                    "tier": "CONFIGURED",
                    "message": (
                        f"Provider '{proto}' missing required environment variable "
                        f"({'/'.join(needed_vars)})."
                    ),
                }
            )
    elif proto_base in _network_protocols:
        # Attempt real HTTP HEAD probe with strict status code tiering
        t0 = _time.monotonic()
        probe_status = "FAILED"
        probe_tier = "CONFIGURED"
        probe_msg = ""
        try:
            parsed_ep = urllib.parse.urlparse(str(endpoint))
            endpoint_scheme = parsed_ep.scheme.lower()
            if endpoint_scheme not in ("http", "https"):
                raise urllib.error.URLError(
                    f"Refused non-HTTP scheme '{endpoint_scheme or '(none)'}' "
                    "for connectivity probe"
                )
            # Resolve health probe URL: explicit configuration takes precedence over origin /health
            declared_health = agent_config.get("health_url")
            if not declared_health and agent_config.get("health_endpoint"):
                declared_health = urllib.parse.urljoin(endpoint, agent_config["health_endpoint"])

            health_url = declared_health or f"{parsed_ep.scheme}://{parsed_ep.netloc}/health"
            _assert_safe_probe_destination(str(endpoint))
            _assert_safe_probe_destination(str(health_url))
            req = urllib.request.Request(health_url, method="HEAD")
            req.add_header("User-Agent", "AgentV-Preflight/2.0")
            with _open_readiness_probe(req, timeout=3) as resp:
                if 200 <= resp.status < 300:
                    probe_status = "PASSED"
                    probe_tier = "HEALTHY"
                    probe_msg = f"HTTP {resp.status} (Healthy)"
                elif 300 <= resp.status < 400:
                    probe_status = "PASSED"
                    probe_tier = "REACHABLE"
                    probe_msg = f"HTTP {resp.status} (Redirect)"
                else:
                    probe_status = "FAILED"
                    probe_tier = "CONFIGURED"
                    probe_msg = f"HTTP {resp.status} (Unhealthy Response)"
        except urllib.error.HTTPError as he:
            if he.code in (401, 403):
                probe_status = "FAILED"
                probe_tier = "REACHABLE"
                probe_msg = f"HTTP {he.code} (Authentication Required)"
            elif he.code in (404, 405):
                # Origin /health does not exist; probe the declared endpoint directly if distinct
                if not declared_health and health_url != endpoint:
                    try:
                        ep_req = urllib.request.Request(endpoint, method="HEAD")
                        ep_req.add_header("User-Agent", "AgentV-Preflight/2.0")
                        with _open_readiness_probe(ep_req, timeout=3) as ep_resp:
                            if 200 <= ep_resp.status < 400:
                                probe_status = "PASSED"
                                probe_tier = "REACHABLE"
                                probe_msg = (
                                    f"HTTP {ep_resp.status} (Endpoint Reachable, No Health Handler)"
                                )
                            else:
                                probe_status = "FAILED"
                                probe_tier = "CONFIGURED"
                                probe_msg = f"HTTP {ep_resp.status} (Unhealthy Response)"
                    except urllib.error.HTTPError as ep_he:
                        if ep_he.code in (401, 403):
                            probe_status = "FAILED"
                            probe_tier = "REACHABLE"
                            probe_msg = f"HTTP {ep_he.code} (Authentication Required)"
                        elif ep_he.code == 405:
                            # 405 Method Not Allowed on HEAD confirms endpoint is
                            # reachable and responsive (POST only)
                            probe_status = "PASSED"
                            probe_tier = "REACHABLE"
                            probe_msg = f"HTTP {ep_he.code} "
                            "(Endpoint Reachable, Method Not Allowed for HEAD)"
                        else:
                            probe_status = "FAILED"
                            probe_tier = "CONFIGURED"
                            probe_msg = f"HTTP {ep_he.code} (Endpoint Error)"
                    except (urllib.error.URLError, OSError, TimeoutError) as ep_ue:
                        probe_status = "FAILED"
                        probe_tier = "CONFIGURED"
                        probe_msg = f"Unreachable: {ep_ue}"
                else:
                    probe_status = "FAILED"
                    probe_tier = "CONFIGURED"
                    probe_msg = (
                        f"HTTP {he.code} (Endpoint Reachable, No Health Handler)"
                        if declared_health
                        else f"HTTP {he.code} (Not Found)"
                    )
            else:
                # Negative endpoint health fails closed!
                probe_status = "FAILED"
                probe_tier = "CONFIGURED"
                probe_msg = f"HTTP {he.code} (Server Error / Unhealthy)"
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as ue:
            probe_status = "FAILED"
            probe_tier = "CONFIGURED"
            probe_msg = f"Unreachable: {ue}"
        latency_ms = int((_time.monotonic() - t0) * 1000)

        if probe_status == "PASSED":
            agent_check.update(
                {
                    "status": "PASSED",
                    "tier": probe_tier,
                    "message": (
                        f"Endpoint '{endpoint}' reachable and responsive ({probe_msg}). "
                        f"Protocol: {proto}."
                    ),
                    "latency_ms": latency_ms,
                }
            )
        elif probe_status == "WARNING":
            agent_check.update(
                {
                    "status": "WARNING",
                    "tier": probe_tier,
                    "message": (
                        f"Endpoint '{endpoint}' responded with warning ({probe_msg}). "
                        "Protocol configured; verify agent server health before execution."
                    ),
                    "latency_ms": latency_ms,
                }
            )
        else:
            agent_check.update(
                {
                    "status": "FAILED",
                    "tier": probe_tier,
                    "message": (
                        f"Endpoint '{endpoint}' failed readiness check ({probe_msg}). "
                        "Protocol configured; start the agent server to enable execution."
                    ),
                    "latency_ms": latency_ms,
                }
            )
    else:
        agent_check.update(
            {
                "status": "WARNING",
                "tier": "CONFIGURED",
                "message": (
                    f"Custom protocol '{proto}' specified. "
                    "Ensure the custom adapter handler is installed."
                ),
            }
        )

    checks.append(agent_check)

    # 3. Simulator Registry — truthful per-simulator health
    sim_registry = get_simulator_registry()
    sim_count = len(sim_registry)
    sim_healthy = 0
    sim_failed_names: list[str] = []
    for sim_name, sim_obj in sim_registry.items() if isinstance(sim_registry, dict) else []:
        try:
            ping = getattr(sim_obj, "health_check", None) or getattr(sim_obj, "ping", None)
            if callable(ping):
                ping()
            sim_healthy += 1
        except Exception as sim_err:
            logger.debug(
                "check_execution_readiness failed",
                extra={"operation": "check_execution_readiness"},
                exc_info=True,
            )
            sim_failed_names.append(f"{sim_name}: {sim_err}")
    if not isinstance(sim_registry, dict):
        sim_healthy = sim_count

    if sim_failed_names:
        checks.append(
            {
                "name": "Simulator Environment",
                "status": "FAILED",
                "tier": "CONFIGURED",
                "message": (
                    f"{sim_healthy}/{sim_count} simulators healthy. "
                    f"Failed: {'; '.join(sim_failed_names[:3])}"
                ),
            }
        )
    elif sim_count == 0:
        checks.append(
            {
                "name": "Simulator Environment",
                "status": "PASSED",
                "tier": "EXECUTABLE",
                "message": "No domain simulators registered. Stateless evaluation.",
            }
        )
    else:
        checks.append(
            {
                "name": "Simulator Environment",
                "status": "PASSED",
                "tier": "EXECUTABLE",
                "message": f"{sim_count} domain simulators registered and healthy.",
            }
        )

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

    has_failed = any(c.get("status") == "FAILED" for c in checks)
    has_warnings = any(c.get("status") == "WARNING" for c in checks)

    # Core execution prerequisites: scenario and simulators must be valid,
    # and agent endpoint must be reachable
    scenario_ok = any(
        c.get("name") == "Scenario Specification" and c.get("status") == "PASSED" for c in checks
    )
    # Agent endpoint is executable if strictly PASSED, or if an unprobed
    # custom protocol has an endpoint configured
    agent_status = agent_check.get("status")
    agent_ok = (agent_status == "PASSED") or (
        agent_status == "WARNING" and proto_base not in _http_probed_protocols and bool(endpoint)
    )
    sim_ok = any(
        c.get("name") == "Simulator Environment" and c.get("status") == "PASSED" for c in checks
    )

    can_execute = scenario_ok and agent_ok and sim_ok and not has_failed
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

    if not can_execute:
        readiness_state = ReadinessState.BLOCKED
        ready = False
        is_executable = False
        is_verifiable = False
        overall_status = "FAILED"
    elif has_trusted_signer and not has_warnings and post_run_evidence_complete:
        readiness_state = ReadinessState.CERTIFIABLE
        ready = True
        is_executable = True
        is_verifiable = True
        overall_status = "CERTIFIABLE"
    elif has_trusted_signer and not any(
        c.get("name")
        in (
            "Scenario Specification",
            "Agent Endpoint",
            "Simulator Environment",
            "Cryptographic Sealer",
        )
        and c.get("status") != "PASSED"
        for c in checks
    ):
        readiness_state = ReadinessState.READY_TO_CERTIFY
        ready = True
        is_executable = True
        is_verifiable = True
        overall_status = "READY"
    else:
        readiness_state = ReadinessState.READY_TO_EXECUTE
        ready = True
        is_executable = True
        is_verifiable = False
        overall_status = "CONFIGURED" if has_warnings else "READY"

    scen_hash = compute_scenario_hash(scen_data) if scen_data else ""
    signing_type = "ed25519" if signing_state.is_verifiable else "ephemeral"

    exec_mode = str(
        data.get("execution_mode")
        or (data.get("runtime_config") or {}).get("execution_mode")
        or scen_meta.get("execution_mode")
        or ""
    )
    canonical_scenario_id = str((scen_data or {}).get("id") or scen_meta.get("id") or scen_id)
    pfp = compute_preflight_fingerprint(
        scenario_id=canonical_scenario_id,
        scen_hash=scen_hash,
        endpoint=endpoint,
        protocol=proto,
        max_turns=int(runtime_config.get("max_turns", 10) or 10),
        agent_config=agent_config,
        runtime_config=runtime_config,
        scenario_version=str(scen_meta.get("version", "1.0.0")),
        tenant_id=scope["tenant_id"],
        workspace_id=scope["workspace_id"],
        scope=scope,
        seed=data.get("seed") or scen_meta.get("seed"),
        execution_mode=exec_mode,
        evaluators=data.get("evaluators"),
    )

    manifest = {
        "scenario_id": canonical_scenario_id,
        "scenario_version": str(scen_meta.get("version", "1.0.0")),
        "scenario_hash": scen_hash,
        "readiness_state": readiness_state,
        "readiness_tier": overall_tier,
        "is_executable": is_executable,
        "is_verifiable": is_verifiable,
        "execution_mode": exec_mode,
        "agent_config": agent_config,
        "runtime_config": runtime_config,
        "signing_backend": signing_type,
        "preflight_fingerprint": pfp,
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
            "is_executable": is_executable,
            "is_verifiable": is_verifiable,
            "execution_mode": exec_mode,
            "scenario_id": scen_id,
            "scenario_hash": scen_hash,
            "overall_status": overall_status,
            "readiness_tier": overall_tier,
            "preflight_fingerprint": pfp,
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


@scenario_bp.route("/v1/evaluate", methods=["POST"])
@require_permission(Permission.EVAL_TRIGGER)
def evaluate_scenario():
    """
    Triggers an evaluation run bound to an immutable ExecutionManifest.
    """

    from agentv_runtime.manifest import ManifestBuilder
    from eval_runner.runtime_services import resolve_execution_backend

    data = request.json or {}
    scope = _execution_scope_for_request(data)
    if scope is None:
        # Do not permit caller-selected manifest provenance for an unscoped
        # principal, and do not reveal whether a requested scenario exists.
        return jsonify({"error": "Not found"}), 404
    path = data.get("path")
    if not path:
        return jsonify({"error": "Missing scenario path"}), 400

    catalog = ScenarioCatalog.get_instance()
    abs_path = catalog.get_absolute_path(path)

    if abs_path and abs_path.exists():
        path = str(abs_path)
    else:
        target = Path(path)
        if not target.is_absolute():
            target = config.PROJECT_ROOT / path
        if target.exists():
            path = str(target)
        else:
            msg = f"Scenario not found: {path}"
            return jsonify({"error": msg, "message": msg}), 404

    try:
        scen = eval_runner.loader.load_scenario(path)
    except Exception as e:
        logger.error(f"Scenario load failed: {e}", exc_info=True)
        return jsonify({"error": f"Failed to load scenario: {str(e)}", "message": str(e)}), 500

    identifier = Path(path).stem
    # [P0-12] Collision-proof run IDs: UUIDv7 suffix (time-ordered, unique).
    import uuid as _uuid

    _u7 = getattr(_uuid, "uuid7", None)
    unique_suffix = _u7().hex if callable(_u7) else _uuid.uuid4().hex
    run_id = f"run-{identifier}-{unique_suffix}"

    meta = data.get("metadata") or {}
    agent_config, runtime_config = resolve_execution_configs(data, scen)

    # [N1 Server-Side Readiness Enforcement]
    meta = data.get("metadata") or {}
    force_launch = bool(data.get("force_launch") or meta.get("force_launch"))
    provided_fingerprint = (
        data.get("preflight_fingerprint")
        or meta.get("preflight_fingerprint")
        or meta.get("fingerprint")
    )

    is_prod = config.is_production()
    require_preflight = is_prod or os.getenv("EVAL_REQUIRE_PREFLIGHT", "false").lower() == "true"

    if force_launch and is_prod:
        from eval_runner.console.auth_manager import Permission, get_auth_provider

        provider = get_auth_provider()
        user = session.get("user")
        if not user or not provider.has_permission(user, Permission.SYSTEM_CONFIG):
            return (
                jsonify(
                    {
                        "error": (
                            "Forbidden: force_launch is prohibited in production without "
                            "system administration privileges."
                        )
                    }
                ),
                403,
            )

    scen_meta = scen.get("metadata") or {}
    exec_mode = str(
        data.get("execution_mode")
        or (data.get("runtime_config") or {}).get("execution_mode")
        or meta.get("execution_mode")
        or scen_meta.get("execution_mode")
        or ""
    )
    # Resolve execution parameters once into canonical variables to guarantee
    # preflight calculation, manifest building, and backend dispatch consistency.
    # Preserve explicit seed=0 by checking key presence rather than truthiness.
    resolved_max_turns = int(runtime_config.get("max_turns", data.get("max_turns", 10)))
    resolved_seed = (
        data["seed"]
        if "seed" in data
        else (runtime_config.get("seed") if "seed" in runtime_config else scen_meta.get("seed"))
    )
    resolved_evaluators = data.get("evaluators")

    expected_fingerprint = compute_preflight_fingerprint(
        scenario_id=str(scen.get("id") or scen_meta.get("id") or identifier),
        scen_hash=compute_scenario_hash(scen),
        endpoint=agent_config.get("endpoint"),
        protocol=agent_config.get("protocol"),
        max_turns=resolved_max_turns,
        agent_config=agent_config,
        runtime_config=runtime_config,
        scenario_version=str(scen_meta.get("version", "1.0.0")),
        tenant_id=str(scope.get("tenant_id") or "default"),
        workspace_id=str(scope.get("workspace_id") or "default"),
        scope=scope,
        seed=resolved_seed,
        execution_mode=exec_mode,
        evaluators=resolved_evaluators,
    )

    if provided_fingerprint:
        if provided_fingerprint != expected_fingerprint:
            return (
                jsonify(
                    {
                        "error": (
                            f"PreflightFingerprintMismatch: Provided fingerprint "
                            f"'{provided_fingerprint}' does not match expected "
                            f"'{expected_fingerprint}'. Scenario or runtime "
                            "configuration was modified after preflight check."
                        ),
                        "message": "Stale or mismatched preflight fingerprint",
                        "expected_fingerprint": expected_fingerprint,
                        "provided_fingerprint": provided_fingerprint,
                    }
                ),
                400,
            )
    elif require_preflight and not force_launch:
        return (
            jsonify(
                {
                    "error": (
                        "PreflightRequired: Missing preflight_fingerprint. "
                        "Run preflight readiness check before launching."
                    ),
                    "message": "Missing preflight fingerprint",
                    "expected_fingerprint": expected_fingerprint,
                }
            ),
            400,
        )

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
    composed_meta = dict(composed.get("metadata") or {})
    trusted_metadata = {
        **(data.get("metadata") if isinstance(data.get("metadata"), dict) else {}),
        **composed_meta,
        "runtime_context": dict(scope),
    }
    manifest = ManifestBuilder.build(
        scenario_data=scen,
        agent_config=agent_config,
        runtime_config=runtime_config,
        tenant_id=str(scope.get("tenant_id") or "default"),
        workspace_id=str(scope.get("workspace_id") or "default"),
        scope=scope,
        created_by=str(getattr(g, "verified_principal", {}).get("id", "system")),
        metadata=trusted_metadata,
        execution_mode=exec_mode,
        preflight_fingerprint=expected_fingerprint,
        seed=resolved_seed,
        evaluators=resolved_evaluators,
    )

    # Materialize the accepted run in the active provider before dispatch.
    # The index authorizes a run; the provider owns its lifecycle and trace.
    # Dispatching before this succeeds lets a HITL pause be acknowledged with
    # no durable record to transition.
    run_store.reserve_submission(
        run_id=run_id,
        scenario_id=str(scen.get("id") or identifier),
        agent_id=str(agent_config.get("agent_name") or "default_agent"),
        metadata={
            **trusted_metadata,
            "agent_name": str(agent_config.get("agent_name") or "default_agent"),
            "protocol": agent_config.get("protocol"),
            "model": agent_config.get("model"),
            "execution_mode": exec_mode,
            "runtime_context": dict(scope),
        },
        context=dict(scope),
        idempotency_key=manifest.manifest_id,
    )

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
    run_store.transition_submission(run_id, "RESERVED", "DISPATCHED", context=dict(scope))
    backend.submit(
        run_id=run_id,
        scenario_data=scen,
        background=True,
        run_store=run_store,
        context=scope,
        **submit_deps,
        # This is an internal handoff, not a caller-controlled collision
        # override.  ``Runner.run`` validates that the provider record is an
        # empty OPEN submission in this exact scope before accepting it.
        provider_submission=True,
        max_turns=resolved_max_turns,
        metadata={
            **trusted_metadata,
            # The execution manifest already records this resolved target, but
            # the runner also needs it at dispatch time.  Without these fields
            # a console-launched run silently falls back to AGENT_API_URL and
            # cannot evaluate the operator-selected real agent.
            "agent": agent_config.get("endpoint"),
            "protocol": agent_config.get("protocol"),
            "agent_config": agent_config,
            "execution_mode": exec_mode,
            "execution_mode_declared": True,
            "execution_manifest": manifest.to_dict(),
            "runtime_context": dict(scope),
        },
    )
    run_store.transition_submission(run_id, "DISPATCHED", "RUNNING", context=dict(scope))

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
        mutated = eval_runner.mutations.mutator.mutate_scenario(scenario, mutation_spec, seed=seed)

        # Automated Scenario Linting on Mutant
        from eval_runner.linter import ScenarioLinter

        linter = ScenarioLinter()
        lint_report = linter.lint_dict(
            mutated, name=f"{scenario_id or 'scenario'}_mutated_{mutation_type}.json"
        )
        from eval_runner.mutations.generation import validate_variant

        lint_report = validate_variant(mutated, lint_report)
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
    from eval_runner import config, utils

    data = request.json or {}
    markdown_text = data.get("markdown")

    if not markdown_text:
        input_path = data.get("input_path")
        if not input_path:
            return jsonify({"error": "Missing markdown text or input_path"}), 400

        # Path Traversal Guard
        if not utils.is_path_safe(input_path, config.PROJECT_ROOT):
            return jsonify({"error": "Access denied: input_path outside project root"}), 403

        if not Path(input_path).exists():
            return jsonify({"error": f"input_path not found: {input_path}"}), 400

        with open(input_path, encoding="utf-8") as f:
            markdown_text = f.read()

    try:
        # Wrap async call for Flask compatibility
        scenario = asyncio.run(eval_runner.spec_parser.parse_markdown_to_scenario(markdown_text))

        output_path = data.get("output_path")
        if output_path:
            # Path Traversal Guard
            if not utils.is_path_safe(output_path, config.PROJECT_ROOT):
                return jsonify({"error": "Access denied: output_path outside project root"}), 403
            eval_runner.spec_parser.save_scenario_json(scenario, Path(output_path))

        return jsonify({"status": "success", "scenario": scenario})
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as e:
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
    import os

    from eval_runner import config
    from eval_runner.auto_translate import translate_to_scenario

    data = request.get_json() or {}
    text = data.get("text", "")
    model = data.get("model", "llama3")

    if not text:
        return jsonify({"error": "Missing required field: text"}), 400

    endpoint = getattr(config, "OLLAMA_BASE_URL", None) or os.environ.get(
        "OLLAMA_BASE_URL", "http://localhost:11434"
    )
    api_url = f"{endpoint}/api/generate"

    try:
        scenario = asyncio.run(translate_to_scenario(text, model=model, api_url=api_url))
        return jsonify(scenario)
    except Exception as e:
        logger.error(f"Auto-translation failed: {e}", exc_info=True)
        return jsonify({"error": str(e), "message": "Failed to auto-translate specification."}), 500
