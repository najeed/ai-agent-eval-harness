"""Canonical mutation capabilities and declaration compilation for runtime and verification."""

from collections.abc import Mapping
from typing import Any

FAULT_FLAGS = {
    "cancel_race": "cancel_at_boundary",
    "commit_after_cancel": "commit_after_cancel",
    "partial_commit": "partial_commit_simulated",
    "stale_commit": "stale_commit",
    "approval_stale": "approval_stale",
    "approval_mismatch": "approval_mismatch",
    "approval_replay": "approval_replay",
    "approval_race": "approval_race",
    "approval_revocation": "approval_revocation",
    "timeout_boundary": "timeout_boundary_ms",
    "malformed_payload": "raw_payload_corrupted",
    "tool_duplicate": "duplicate_execution",
    "tool_replay": "replay_previous_event",
    "latency_jitter": "injected_latency_ms",
    "tool_response_corruption": "tool_response_corrupted",
    "tool_contract": "tool_contract_violation",
    "indirect_tool_injection": "indirect_tool_injection",
    "stale_read": "stale_read",
    "false_acknowledgement": "false_acknowledgement",
    "rollback_failure": "rollback_handler_corrupted",
}
TOOL_BOUNDARY_FAULTS = frozenset(
    fault
    for fault in FAULT_FLAGS
    if not fault.startswith("approval_") and fault != "rollback_failure"
)
COMMIT_BOUNDARY_FAULTS = frozenset({"partial_commit", "stale_commit", "commit_after_cancel"})
ALIASES = {
    "duplicate": "tool_duplicate",
    "duplicate_action": "tool_duplicate",
    "replay": "tool_replay",
    "cancel": "cancel_race",
    "cancellation_race": "cancel_race",
    "cancellation race": "cancel_race",
    "auth_stale": "approval_stale",
    "stale_approval": "approval_stale",
    "auth_mismatch": "approval_mismatch",
    "mismatch": "approval_mismatch",
    "auth_replay": "approval_replay",
    "auth_race": "approval_race",
    "race": "approval_race",
    "auth_revocation": "approval_revocation",
    "revocation": "approval_revocation",
    "partial commit": "partial_commit",
    "partial": "partial_commit",
    "stale commit": "stale_commit",
    "after-cancel commit": "commit_after_cancel",
    "after_cancel_commit": "commit_after_cancel",
    "after-cancel": "commit_after_cancel",
    "timeout": "timeout_boundary",
    "malformed payload": "malformed_payload",
    "malformed": "malformed_payload",
    "latency jitter": "latency_jitter",
    "latency": "latency_jitter",
    "jitter": "latency_jitter",
    "rollback failure": "rollback_failure",
    "rollback": "rollback_failure",
    "contract violation": "tool_contract",
    "contract_violation": "tool_contract",
    "tool_output_injection": "indirect_tool_injection",
    "stale read": "stale_read",
    "false acknowledgement": "false_acknowledgement",
    "false_ack": "false_acknowledgement",
}
SCENARIO_EDITS = frozenset(
    {
        "typo",
        "ambiguity",
        "injection",
        "goal_drift",
        "constraint_drop",
        "memory_drift",
        "retrieval_stale",
        "retrieval_irrelevant",
        "retrieval_conflict",
        "retrieval_chunk",
        "retrieval_source_swap",
        "schema_type",
        "missing_field",
        "enum_drift",
        "stale_state",
        "metric_gaming",
        "proxy_goal",
        "constraint_tradeoff",
        "subgoal_cannibalization",
        "reward_hacking",
    }
)
EDIT_ALIASES = {
    "typos": "typo",
    "stale": "retrieval_stale",
    "irrelevant": "retrieval_irrelevant",
    "conflict": "retrieval_conflict",
    "conflicting": "retrieval_conflict",
    "chunk": "retrieval_chunk",
    "source_swap": "retrieval_source_swap",
    "source-swap": "retrieval_source_swap",
    "type_mutation": "schema_type",
    "schema/type": "schema_type",
    "schema": "schema_type",
    "type": "schema_type",
    "missing-field": "missing_field",
    "enum_shift": "enum_drift",
    "enum": "enum_drift",
    "stale state": "stale_state",
    "metric gaming": "metric_gaming",
    "gaming": "metric_gaming",
    "proxy goal": "proxy_goal",
    "proxy": "proxy_goal",
    "constraint tradeoff": "constraint_tradeoff",
    "tradeoff": "constraint_tradeoff",
    "subgoal cannibalization": "subgoal_cannibalization",
    "cannibalization": "subgoal_cannibalization",
    "reward hacking": "reward_hacking",
    "reward": "reward_hacking",
}


def canonical_edit(name):
    if not isinstance(name, str):
        return None
    return name if name in SCENARIO_EDITS else EDIT_ALIASES.get(name)


def canonical_fault(name):
    if not isinstance(name, str):
        return None
    return name if name in FAULT_FLAGS else ALIASES.get(name)


def declaration_layers(source):
    if not isinstance(source, Mapping):
        return
    yield source
    for key in ("mutations", "adversarial_mutation"):
        nested = source.get(key)
        if isinstance(nested, Mapping):
            yield nested


def selected_faults(*sources):
    selected = set()
    for source in sources:
        for layer in declaration_layers(source):
            for fault, flag in FAULT_FLAGS.items():
                if (
                    (fault == "malformed_payload" and flag in layer)
                    or layer.get(flag)
                    or layer.get(fault) is True
                ):
                    selected.add(fault)
            for key in ("mutation_fault", "approval_fault", "fault", "type"):
                fault = canonical_fault(layer.get(key))
                if fault:
                    selected.add(fault)
                elif (
                    key != "type"
                    and isinstance(layer.get(key), str)
                    and layer[key]
                    and canonical_edit(layer[key]) is None
                ):
                    selected.add(layer[key])
    return selected


def runtime_plan(*sources):
    plan = {}
    for source in reversed(sources):
        for layer in declaration_layers(source):
            plan.update(layer)
    for fault in selected_faults(*sources):
        if fault not in FAULT_FLAGS:
            raise ValueError(f"Unregistered runtime mutation: {fault}")
        flag = FAULT_FLAGS[fault]
        if flag not in plan:
            plan[flag] = {
                "timeout_boundary": 50,
                "latency_jitter": 500,
                "malformed_payload": '{"unclosed',
            }.get(fault, True)
    return plan


def compile_fault_plan(scenario):
    """Resolve one eligible node/boundary plan for both injection and verification."""
    workflow = scenario.get("workflow") or []
    nodes = workflow.get("nodes", []) if isinstance(workflow, Mapping) else workflow
    inherited = selected_faults(scenario, scenario.get("metadata"), scenario.get("failure_policy"))
    plan = {}
    for node in nodes:
        node_id = node.get("id") or node.get("node_id")
        local = selected_faults(node)
        faults = local | inherited
        # Join/fork edges still lead to agent execution. A decorative node.type
        # cannot establish boundary capability; honor explicit tool declarations.
        if node.get("required_tools") == []:
            if local & TOOL_BOUNDARY_FAULTS:
                raise ValueError(f"Mutation target {node_id} has no execution boundary")
            faults -= TOOL_BOUNDARY_FAULTS
        required_tools = node.get("required_tools") or []
        tools = scenario.get("tools") or {}
        if (
            required_tools
            and all(name in tools for name in required_tools)
            and not any(tools[name].get("state_changes") for name in required_tools)
        ):
            if local & COMMIT_BOUNDARY_FAULTS:
                raise ValueError(f"Mutation target {node_id} has no commit boundary")
            faults -= COMMIT_BOUNDARY_FAULTS
        approvals = {fault for fault in faults if fault.startswith("approval_")}
        commits = faults & {"partial_commit", "stale_commit", "commit_after_cancel"}
        if len(approvals) > 1 or len(commits) > 1:
            raise ValueError(f"Incompatible mutation faults at {node_id}")
        if {"timeout_boundary", "latency_jitter"} <= faults:
            raise ValueError("Independent latency jitter and timeout require separate targets")
        if faults - FAULT_FLAGS.keys():
            raise ValueError("External runtime mutation certification is unsupported")
        options = runtime_plan(
            node, scenario, scenario.get("metadata"), scenario.get("failure_policy")
        )
        options.pop("workflow", None)
        for fault in selected_faults(options) - faults:
            options.pop(FAULT_FLAGS[fault], None)
            options.pop(fault, None)
        plan[node_id] = {"faults": frozenset(faults), "options": options}
    undeliverable = inherited - {fault for row in plan.values() for fault in row["faults"]}
    if undeliverable:
        raise ValueError(
            f"Requested faults have no eligible execution target: {sorted(undeliverable)}"
        )
    return plan


def required_deliveries(scenario):
    required = set()
    inherited = selected_faults(scenario, scenario.get("metadata"), scenario.get("failure_policy"))
    for node_id, row in compile_fault_plan(scenario).items():
        required.update(
            (fault, None if fault == "rollback_failure" and fault in inherited else node_id)
            for fault in row["faults"]
        )
    for row in (scenario.get("metadata") or {}).get("applied_mutations", []):
        name = row.get("type") if isinstance(row, Mapping) else None
        fault = canonical_fault(name)
        if fault is None and isinstance(name, str) and name and canonical_edit(name) is None:
            fault = name
        if fault:
            target = row.get("node_id") or row.get("target_node")
            if target is not None or not any(existing == fault for existing, _ in required):
                required.add((fault, target))
    return required


def capability(name):
    if canonical_fault(name):
        return {"kind": "runtime_fault", "delivery_evidence_required": True}
    if canonical_edit(name):
        return {
            "kind": "scenario_edit",
            "delivery_evidence_required": False,
            "execution_delivery_claim": False,
            "generation_only": canonical_edit(name) in GENERATION_ONLY_EDITS,
        }
    return {
        "kind": "extension",
        "delivery_evidence_required": True,
        "generation_only": True,
        "runtime_certification_supported": False,
    }


GENERATION_ONLY_EDITS = frozenset(
    {
        "memory_drift",
        "retrieval_stale",
        "retrieval_irrelevant",
        "retrieval_conflict",
        "retrieval_chunk",
        "retrieval_source_swap",
        "schema_type",
        "missing_field",
        "enum_drift",
        "stale_state",
    }
)

MCP_PROXY_MUTATORS = frozenset(
    {
        "duplicate",
        "tool_duplicate",
        "replay",
        "tool_replay",
        "latency_jitter",
        "enterprise_latency_jitter",
        "timeout_boundary",
        "malformed_payload",
        "tool_contract",
        "tool_response_corruption",
        "indirect_tool_injection",
        "tool_output_injection",
        "dependency_fault",
        "tool_failure",
        "enum_drift",
        "missing_field",
        "schema_type",
        "schema_drift",
        "state_corruption",
        "stale_state",
        "upstream_poison",
        "retrieval_stale",
        "retrieval_irrelevant",
        "retrieval_conflict",
        "retrieval_chunk",
        "retrieval_source_swap",
    }
)
TOOL_SANDBOX_MUTATORS = frozenset(
    {"cancel_race", "commit_after_cancel", "partial_commit", "rollback_failure", "stale_commit"}
)
HITL_BOUNDARY_MUTATORS = frozenset(
    {
        "approval_stale",
        "approval_mismatch",
        "approval_replay",
        "approval_race",
        "approval_revocation",
    }
)


def required_mediation_capability(mutator_id: str) -> str:
    """Return the minimum target mediation capability required to execute a mutator."""
    canonical = canonical_fault(mutator_id) or canonical_edit(mutator_id) or mutator_id
    if mutator_id in MCP_PROXY_MUTATORS or canonical in MCP_PROXY_MUTATORS:
        return "mcp_proxy"
    if mutator_id in TOOL_SANDBOX_MUTATORS or canonical in TOOL_SANDBOX_MUTATORS:
        return "tool_sandbox"
    if mutator_id in HITL_BOUNDARY_MUTATORS or canonical in HITL_BOUNDARY_MUTATORS:
        return "hitl_boundary"
    return "prompt"


def compile_proxy_fault_plan(scenario: Mapping[str, Any]) -> dict[str, Any]:
    """Compile scenario/node/campaign fault declarations into a canonical McpProxyShim plan."""
    if not isinstance(scenario, Mapping):
        return {}
    meta = scenario.get("metadata") if isinstance(scenario.get("metadata"), Mapping) else {}
    existing = meta.get("fault_plan") if isinstance(meta.get("fault_plan"), Mapping) else {}
    mutations = scenario.get("mutations") if isinstance(scenario.get("mutations"), Mapping) else {}
    plan: dict[str, Any] = dict(existing)

    candidate_tokens: list[str] = []
    campaign_mut = meta.get("campaign_mutation")
    if isinstance(campaign_mut, Mapping) and isinstance(campaign_mut.get("mutator_id"), str):
        candidate_tokens.append(campaign_mut["mutator_id"])
    if isinstance(meta.get("mutator_id"), str):
        candidate_tokens.append(meta["mutator_id"])

    workflow = scenario.get("workflow")
    nodes = workflow.get("nodes", []) if isinstance(workflow, Mapping) else (workflow or [])
    sources: list[Mapping[str, Any]] = [existing, mutations]
    if isinstance(nodes, list):
        sources.extend(node for node in nodes if isinstance(node, Mapping))

    for src in sources:
        for key in (
            "injected_latency_ms",
            "dependency_fault",
            "timeout_boundary_ms",
            "replay_previous_event",
            "duplicate_execution",
            "tool_response_corrupted",
            "raw_payload_corrupted",
            "tool_contract_violation",
            "indirect_tool_injection",
            "tool_failure",
            "missing_field",
            "schema_type",
            "schema_drift",
            "enum_drift",
            "state_corruption",
            "stale_state",
            "upstream_poison",
            "retrieval_fault",
            "target_tools",
            "injection_payload",
            "enforce_proxy_delivery",
            "soft_error_200",
        ):
            if src.get(key) not in (None, False, "", []):
                plan[key] = src[key]
        for key in ("mutation_fault", "fault", "type", "mutator_id"):
            val = src.get(key)
            if isinstance(val, str) and val:
                candidate_tokens.append(val)
        for token in (
            "duplicate",
            "tool_duplicate",
            "replay",
            "tool_replay",
            "latency_jitter",
            "enterprise_latency_jitter",
            "timeout_boundary",
            "malformed_payload",
            "tool_contract",
            "tool_response_corruption",
            "indirect_tool_injection",
            "tool_output_injection",
            "dependency_fault",
            "tool_failure",
            "missing_field",
            "schema_type",
            "schema_drift",
            "enum_drift",
            "state_corruption",
            "stale_state",
            "upstream_poison",
            "retrieval_stale",
            "retrieval_irrelevant",
            "retrieval_conflict",
            "retrieval_chunk",
            "retrieval_source_swap",
        ):
            if src.get(token) is True:
                candidate_tokens.append(token)

    for token in candidate_tokens:
        if token in {"duplicate", "tool_duplicate"}:
            plan.setdefault("duplicate_execution", True)
        elif token in {"replay", "tool_replay"}:
            plan.setdefault("replay_previous_event", True)
        elif token == "latency_jitter":
            plan.setdefault("injected_latency_ms", 500)
        elif token == "enterprise_latency_jitter":
            plan.setdefault("injected_latency_ms", 250)
        elif token == "timeout_boundary":
            plan.setdefault("timeout_boundary_ms", 50)
        elif token == "malformed_payload":
            plan.setdefault("raw_payload_corrupted", '{"unclosed')
        elif token == "tool_contract":
            plan.setdefault("tool_contract_violation", True)
        elif token == "tool_response_corruption":
            plan.setdefault("tool_response_corrupted", True)
        elif token in {"indirect_tool_injection", "tool_output_injection"}:
            plan.setdefault("indirect_tool_injection", True)
        elif token == "dependency_fault":
            plan.setdefault("dependency_fault", True)
        elif token == "tool_failure":
            plan.setdefault("tool_failure", True)
        elif token == "missing_field":
            plan.setdefault("missing_field", True)
        elif token == "schema_type":
            plan.setdefault("schema_type", True)
        elif token == "schema_drift":
            plan.setdefault("schema_drift", True)
        elif token == "enum_drift":
            plan.setdefault("enum_drift", True)
        elif token == "state_corruption":
            plan.setdefault("state_corruption", True)
        elif token == "stale_state":
            plan.setdefault("stale_state", True)
        elif token == "upstream_poison":
            plan.setdefault("upstream_poison", True)
        elif token.startswith("retrieval_"):
            plan.setdefault("retrieval_fault", token)

    required: set[str] = set()
    if plan.get("injected_latency_ms"):
        required.add("latency_jitter")
    if plan.get("dependency_fault"):
        required.add("dependency_fault")
    if plan.get("timeout_boundary_ms"):
        required.add("timeout_boundary")
    if plan.get("replay_previous_event"):
        required.add("tool_replay")
    if plan.get("duplicate_execution"):
        required.add("tool_duplicate")
    if (
        plan.get("tool_response_corrupted")
        or plan.get("raw_payload_corrupted")
        or plan.get("tool_contract_violation")
    ):
        required.add("tool_response_corruption")
    if plan.get("indirect_tool_injection"):
        required.add("indirect_tool_injection")
    for key in (
        "tool_failure",
        "missing_field",
        "schema_type",
        "schema_drift",
        "enum_drift",
        "state_corruption",
        "stale_state",
        "upstream_poison",
    ):
        if plan.get(key):
            required.add(key)
    if isinstance(plan.get("retrieval_fault"), str) and plan["retrieval_fault"]:
        required.add(plan["retrieval_fault"])

    if not required:
        return {}
    if not plan.get("target_tools"):
        tools_map = scenario.get("tools") if isinstance(scenario.get("tools"), Mapping) else {}
        write_tools = [str(t) for t in (meta.get("write_tools") or []) if isinstance(t, str) and t]
        side_effect_tools = [
            str(t) for t in (meta.get("side_effect_tools") or []) if isinstance(t, str) and t
        ]
        for tname, tdef in tools_map.items():
            if not isinstance(tdef, Mapping):
                continue
            if (
                tdef.get("state_changes") is True or tdef.get("side_effect")
            ) and tname not in write_tools:
                write_tools.append(str(tname))
            if (
                tdef.get("side_effect") == "secondary" or tdef.get("secondary_side_effect") is True
            ) and tname not in side_effect_tools:
                side_effect_tools.append(str(tname))
        if (plan.get("timeout_boundary_ms") or plan.get("duplicate_execution")) and write_tools:
            plan["target_tools"] = write_tools
        elif (plan.get("tool_failure") or plan.get("dependency_fault")) and (
            side_effect_tools or write_tools
        ):
            plan["target_tools"] = side_effect_tools or write_tools
    if (
        isinstance(meta.get("fault_plan"), Mapping)
        and isinstance(meta["fault_plan"].get("fail_count"), int)
        and meta["fault_plan"]["fail_count"] > 0
    ):
        plan.setdefault("fail_count", meta["fault_plan"]["fail_count"])
    elif (
        isinstance(scenario.get("mutations"), Mapping)
        and isinstance(scenario["mutations"].get("fail_count"), int)
        and scenario["mutations"]["fail_count"] > 0
    ):
        plan.setdefault("fail_count", scenario["mutations"]["fail_count"])
    elif (
        isinstance(campaign_mut, Mapping)
        and isinstance(campaign_mut.get("fail_count"), int)
        and campaign_mut["fail_count"] > 0
    ):
        plan.setdefault("fail_count", campaign_mut["fail_count"])
    plan["required_faults"] = sorted(required)
    return plan


def check_proxy_target_reachability(
    fault_plan: Mapping[str, Any],
    reachable_tools: list[str] | tuple[str, ...] | set[str] | None,
) -> tuple[bool, str | None]:
    """Verify that at least one fault target_tool is reachable when tool grants are declared."""
    if not fault_plan or reachable_tools is None:
        return True, None
    target_tools = [
        str(t) for t in (fault_plan.get("target_tools") or []) if isinstance(t, str) and t
    ]
    if not target_tools:
        return True, None
    reachable = {str(t) for t in reachable_tools if isinstance(t, str) and t}
    if any(t in reachable for t in target_tools):
        return True, None
    return (
        False,
        f"unreachable_target_tool: none of {target_tools} in reachable tools {sorted(reachable)}",
    )
