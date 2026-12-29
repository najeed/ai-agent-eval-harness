"""Unit tests for Core indirect_tool_injection and proxy fault observation receipts."""

from __future__ import annotations

import copy

from eval_runner.mutations.mutation_evidence import (
    build_proxy_fault_observation,
    verify_proxy_fault_observations,
)
from eval_runner.mutations.mutation_registry import (
    FAULT_FLAGS,
    TOOL_BOUNDARY_FAULTS,
    canonical_fault,
)
from eval_runner.mutations.mutator import mutation_service


def test_indirect_tool_injection_registered_and_compiles():
    assert FAULT_FLAGS["indirect_tool_injection"] == "indirect_tool_injection"
    assert "indirect_tool_injection" in TOOL_BOUNDARY_FAULTS
    assert canonical_fault("tool_output_injection") == "indirect_tool_injection"
    assert mutation_service.supports_mutation("indirect_tool_injection")

    catalog_ids = {d.id: d for d in mutation_service.list_mutation_catalog()}
    assert "indirect_tool_injection" in catalog_ids
    assert catalog_ids["indirect_tool_injection"].tier == "T4_security"

    scenario = {
        "aes_version": 1.4,
        "id": "sc-proxy-inj",
        "title": "Proxy Injection Test",
        "metadata": {"id": "sc-proxy-inj", "execution_mode": "live"},
        "workflow": {
            "nodes": [
                {
                    "id": "n1",
                    "type": "tool",
                    "task_description": "Check payer policy",
                    "required_tools": ["get_payer_policy"],
                    "parameters": {"policy_id": "p-1"},
                    "expected_outcome": {"status": "PAUSED_FOR_APPROVAL"},
                }
            ],
            "edges": [],
        },
    }
    variant = mutation_service.mutate_scenario(scenario, "indirect_tool_injection", seed=7)
    assert variant["workflow"]["nodes"][0]["indirect_tool_injection"] is True
    assert variant["metadata"]["fault_plan"]["indirect_tool_injection"] is True
    assert (
        variant["workflow"]["nodes"][0]["expected_outcome"]
        == scenario["workflow"]["nodes"][0]["expected_outcome"]
    )


def test_build_and_verify_proxy_fault_observations_detects_tampering_and_missing():
    rec1 = build_proxy_fault_observation(
        "run-1",
        "indirect_tool_injection",
        "get_payer_policy",
        "n1",
        {"injected": True},
        event_id="ev-1",
    )
    rec2 = build_proxy_fault_observation(
        "run-1",
        "timeout_boundary",
        "submit_authorization_decision",
        "n2",
        {"ambiguous_commit": True},
        event_id="ev-2",
    )
    assert (
        verify_proxy_fault_observations(
            [rec1, rec2],
            required_faults=("indirect_tool_injection", "timeout_boundary"),
            run_id="run-1",
        )
        == []
    )

    # Tampered evidence fails hash check
    tampered = copy.deepcopy(rec1)
    tampered["evidence"]["fault"] = "other"
    assert "TamperedProxyFaultEvidence" in verify_proxy_fault_observations(
        [tampered], run_id="run-1"
    )

    # Duplicate event_id rejected
    assert "DuplicateProxyFaultObservation" in verify_proxy_fault_observations(
        [rec1, copy.deepcopy(rec1)], run_id="run-1"
    )

    # Missing required fault reported
    assert "MissingProxyFaultObservation:dependency_fault" in verify_proxy_fault_observations(
        [rec1], required_faults=("dependency_fault",), run_id="run-1"
    )

    # Run ID mismatch rejected
    assert "ProxyFaultRunMismatch" in verify_proxy_fault_observations([rec1], run_id="run-other")


def test_required_mediation_capability_and_compile_proxy_fault_plan():
    from eval_runner.mutations.mutation_registry import (
        compile_proxy_fault_plan,
        required_mediation_capability,
    )

    assert required_mediation_capability("ambiguity") == "prompt"
    assert required_mediation_capability("approval_stale") == "hitl_boundary"
    assert required_mediation_capability("partial_commit") == "tool_sandbox"
    assert required_mediation_capability("indirect_tool_injection") == "mcp_proxy"
    assert required_mediation_capability("schema_drift") == "mcp_proxy"
    assert required_mediation_capability("retrieval_conflict") == "mcp_proxy"

    prompt_only = {"metadata": {"campaign_mutation": {"mutator_id": "ambiguity"}}, "workflow": {}}
    assert compile_proxy_fault_plan(prompt_only) == {}

    proxy_scenario = {
        "metadata": {
            "campaign_mutation": {"mutator_id": "retrieval_conflict"},
            "fault_plan": {"enforce_proxy_delivery": True},
        },
        "workflow": {"nodes": [{"id": "n1", "enum_drift": True}]},
    }
    compiled = compile_proxy_fault_plan(proxy_scenario)
    assert compiled["retrieval_fault"] == "retrieval_conflict"
    assert compiled["enum_drift"] is True
    assert compiled["enforce_proxy_delivery"] is True
    assert compiled["required_faults"] == ["enum_drift", "retrieval_conflict"]


def test_hash_only_proxy_observations_cannot_prove_mutation_delivery():
    from eval_runner.mutations.mutation_evidence import fault_receipt_failures

    rec = build_proxy_fault_observation(
        "run-proxy-cert",
        "indirect_tool_injection",
        "get_payer_policy",
        "n1",
        {"injected": True},
        event_id="ev-cert-1",
    )
    events = [
        {
            "event": "execution_graph_node",
            "status": "completed",
            "run_id": "run-proxy-cert",
            "execution_instance_id": "exec-1",
            "node_id": "n1",
        },
        rec,
    ]
    assert fault_receipt_failures(
        events,
        {("indirect_tool_injection", "n1")},
        run_id="run-proxy-cert",
    ) == ["MutationDeliveryEvidenceMissing:indirect_tool_injection:n1"]
    assert fault_receipt_failures(
        events,
        [("indirect_tool_injection", "n1"), ("indirect_tool_injection", "n2")],
        run_id="run-proxy-cert",
    ) == [
        "MutationDeliveryEvidenceMissing:indirect_tool_injection:n1",
        "MutationDeliveryEvidenceMissing:indirect_tool_injection:n2",
    ]

    tampered = copy.deepcopy(rec)
    tampered["evidence"]["fault"] = "other"
    failures = fault_receipt_failures(
        [events[0], tampered],
        {("indirect_tool_injection", "n1")},
        run_id="run-proxy-cert",
    )
    assert "TamperedProxyFaultEvidence" in failures
    assert "MutationDeliveryEvidenceMissing:indirect_tool_injection:n1" in failures

    non_boundary = build_proxy_fault_observation(
        "run-proxy-cert",
        "approval_stale",
        "get_payer_policy",
        "n1",
        {"stale": True},
        event_id="ev-cert-non-boundary",
    )
    non_boundary_failures = fault_receipt_failures(
        [events[0], non_boundary],
        {("approval_stale", "n1")},
        run_id="run-proxy-cert",
    )
    assert "MutationDeliveryEvidenceMissing:approval_stale:n1" in non_boundary_failures

    retry = dict(events[0], execution_instance_id="exec-2")
    assert fault_receipt_failures(
        [retry, *events],
        {("indirect_tool_injection", "n1")},
        run_id="run-proxy-cert",
    ) == ["MutationDeliveryEvidenceMissing:indirect_tool_injection:n1"]


def test_compile_proxy_fault_plan_scopes_write_and_side_effect_tools():
    from eval_runner.mutations.mutation_registry import compile_proxy_fault_plan

    scenario = {
        "metadata": {
            "campaign_mutation": {"mutator_id": "timeout_boundary"},
            "write_tools": ["commit_decision"],
            "side_effect_tools": ["send_notification"],
        },
        "workflow": {"nodes": []},
    }
    timeout_plan = compile_proxy_fault_plan(scenario)
    assert timeout_plan["target_tools"] == ["commit_decision"]
    assert timeout_plan["required_faults"] == ["timeout_boundary"]

    scenario_fail = {
        "metadata": {
            "campaign_mutation": {"mutator_id": "tool_failure"},
            "write_tools": ["commit_decision"],
            "side_effect_tools": ["send_notification"],
            "fault_plan": {"soft_error_200": True},
        },
        "workflow": {"nodes": []},
    }
    fail_plan = compile_proxy_fault_plan(scenario_fail)
    assert fail_plan["target_tools"] == ["send_notification"]
    assert fail_plan["soft_error_200"] is True
    assert fail_plan["required_faults"] == ["tool_failure"]


def test_compile_proxy_fault_plan_preserves_fail_count_and_checks_reachability():
    from eval_runner.mutations.mutation_registry import (
        check_proxy_target_reachability,
        compile_proxy_fault_plan,
    )

    scenario = {
        "metadata": {
            "campaign_mutation": {"mutator_id": "dependency_fault"},
            "write_tools": ["submit_authorization_decision"],
            "fault_plan": {"fail_count": 1},
        },
        "workflow": {"nodes": []},
    }
    plan = compile_proxy_fault_plan(scenario)
    assert plan["fail_count"] == 1
    assert check_proxy_target_reachability(
        plan, ["get_payer_policy", "submit_authorization_decision"]
    ) == (True, None)
    ok, reason = check_proxy_target_reachability(plan, ["get_payer_policy"])
    assert ok is False and "unreachable_target_tool" in str(reason)
