"""Unit tests for eval_runner.mutations.mutation_registry branch and edge-case coverage."""

from __future__ import annotations

import pytest

from eval_runner.mutations.mutation_registry import (
    canonical_edit,
    check_proxy_target_reachability,
    compile_proxy_fault_plan,
    runtime_plan,
)


def test_canonical_edit_and_runtime_plan_validation():
    assert canonical_edit(123) is None
    with pytest.raises(ValueError, match="Unregistered runtime mutation: unknown_fault"):
        runtime_plan({"mutation_fault": "unknown_fault"})


def test_compile_proxy_fault_plan_all_tokens_and_edge_branches():
    assert compile_proxy_fault_plan(None) == {}  # type: ignore[arg-type]

    # Exercise campaign_mutation without mutator_id, meta.mutator_id, non-list nodes,
    # boolean token flags, and all token branches.
    tokens = [
        "duplicate",
        "replay",
        "latency_jitter",
        "enterprise_latency_jitter",
        "timeout_boundary",
        "malformed_payload",
        "tool_contract",
        "tool_response_corruption",
        "indirect_tool_injection",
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
    ]
    for tok in tokens:
        scen = {
            "metadata": {"campaign_mutation": {}, "mutator_id": tok},
            "workflow": {"nodes": "not-a-list"},
        }
        plan = compile_proxy_fault_plan(scen)
        assert plan["required_faults"]

    # Boolean token flag in mutations dict + mutations.fail_count
    plan_bool = compile_proxy_fault_plan(
        {
            "mutations": {"duplicate": True, "fail_count": 2},
            "tools": {
                "ignored": "not-a-mapping",
                "reader": {"state_changes": False},
                "writer": {"state_changes": True},
                "secondary_tool": {"side_effect": "secondary"},
            },
        }
    )
    assert plan_bool["duplicate_execution"] is True
    assert plan_bool["target_tools"] == ["writer", "secondary_tool"]
    assert plan_bool["fail_count"] == 2

    # Explicit target_tools skips tool derivation branch (504->527) and hits source mutation_fault
    plan_explicit_targets = compile_proxy_fault_plan(
        {"mutations": {"mutation_fault": "duplicate", "target_tools": ["explicit_t"]}}
    )
    assert plan_explicit_targets["target_tools"] == ["explicit_t"]

    # campaign_mutation.fail_count (line 540) + tool_failure selecting side_effect_tools
    plan_campaign = compile_proxy_fault_plan(
        {
            "metadata": {"campaign_mutation": {"mutator_id": "tool_failure", "fail_count": 3}},
            "tools": {
                "secondary_tool": {"secondary_side_effect": True},
            },
        }
    )
    assert plan_campaign["target_tools"] == ["secondary_tool"]
    assert plan_campaign["fail_count"] == 3


def test_check_proxy_target_reachability_edge_cases():
    assert check_proxy_target_reachability({}, ["a"]) == (True, None)
    assert check_proxy_target_reachability({"latency_jitter": True}, ["a"]) == (True, None)
    assert check_proxy_target_reachability({"target_tools": ["db_write"]}, ["db_write"]) == (
        True,
        None,
    )
    ok, msg = check_proxy_target_reachability({"target_tools": ["db_write"]}, ["read_only"])
    assert ok is False
    assert "unreachable_target_tool" in (msg or "")
