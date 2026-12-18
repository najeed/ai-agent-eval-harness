"""Fail-closed consensus requiredness, scoring and evidence contract tests."""

import copy
import json
from pathlib import Path

import pytest
from jsonschema import ValidationError, validate

from agentv_runtime.evidence_graph import build_evidence_graph_from_events
from eval_runner.consensus import (
    CONSENSUS_ORACLE_ID,
    aggregate_consensus,
    consensus_evidence_failures,
    consensus_oracle,
    normalize_consensus,
)
from eval_runner.runner import DefaultRunner, compile_required_oracle_ids


def contract_case(requiredness="required", scores=(0.9, 0.9)):
    scenario = {
        "workflow": {
            "nodes": [
                {
                    "id": "n",
                    "task_description": "do task",
                    "expected_outcome": [{"target": "message", "expected": "done"}],
                }
            ]
        },
        "evaluation": {
            "consensus": {
                "strategy": "Majority_Vote",
                "min_judges": 2,
                "judge_panel": ["a", "b"],
                "requiredness": requiredness,
            }
        },
    }
    contract = normalize_consensus(scenario["evaluation"])
    votes = [
        {"judge": name, "status": "VOTED", "score": score}
        for name, score in zip(("a", "b"), scores, strict=True)
    ]
    result = {"configuration": contract, "votes": votes, **aggregate_consensus(contract, votes)}
    oracle = consensus_oracle(contract, result)
    event = {"event": "assertion_evaluated", "_seq": 2, "attempt_number": 1, **oracle}
    manifest = {"metadata": {"consensus": contract}, "runtime_config": {"attempts": 1}}
    return scenario, contract, result, oracle, event, manifest


def test_preflight_required_inventory_defaults_and_explicit_informational():
    data, _, _, _, _, _ = contract_case()
    data["evaluation"]["consensus"].pop("requiredness")
    assert CONSENSUS_ORACLE_ID in compile_required_oracle_ids(data)
    data["evaluation"]["consensus"]["requiredness"] = "informational"
    assert CONSENSUS_ORACLE_ID not in compile_required_oracle_ids(data)
    data["evaluation"].pop("consensus")
    assert CONSENSUS_ORACLE_ID not in compile_required_oracle_ids(data)


def test_frozen_runtime_context_normalizes_to_the_same_contract():
    from eval_runner.context import _freeze_dict

    data, contract, *_ = contract_case()
    assert normalize_consensus(_freeze_dict(data["evaluation"])) == contract


@pytest.mark.parametrize("requiredness", [None, "optional", "REQUIRED", "", False])
def test_unknown_requiredness_rejected_before_execution(requiredness):
    with pytest.raises(ValueError, match="requiredness"):
        normalize_consensus({"consensus": {"requiredness": requiredness}})


@pytest.mark.parametrize(
    "changes",
    [
        {"min_judges": True},
        {"min_judges": 0},
        {"min_judges": 3},
        {"judge_panel": []},
        {"ija_threshold": float("nan")},
        {"ija_threshold": 1.1},
    ],
)
def test_invalid_contract_rejected(changes):
    data, *_ = contract_case()
    data["evaluation"]["consensus"].update(changes)
    with pytest.raises(ValueError, match="ConsensusContractInvalid"):
        compile_required_oracle_ids(data)


@pytest.mark.parametrize(
    "mode", ["missing-result", "missing-oracle", "fail", "not-evaluated", "inconclusive"]
)
def test_attempt_success_requires_consistent_required_oracle(mode):
    _, contract, result, oracle, _, _ = contract_case()
    row = {
        "workflow_verdict": {"status": "workflow_completed", "consensus": result},
        "oracle_results": [oracle],
    }
    runner = object.__new__(DefaultRunner)
    assert runner._is_attempt_successful([row], consensus_contract=contract)
    if mode == "missing-result":
        row["workflow_verdict"].pop("consensus")
    elif mode == "missing-oracle":
        row["oracle_results"] = []
    else:
        result["status"] = mode.upper().replace("-", "_")
        oracle["outcome"] = result["status"]
    assert not runner._is_attempt_successful([row], consensus_contract=contract)


def test_informational_failure_stays_visible_and_does_not_block():
    data, contract, result, oracle, event, manifest = contract_case("informational", (0.1, 0.2))
    row = {
        "workflow_verdict": {"status": "workflow_completed", "consensus": result},
        "oracle_results": [oracle],
    }
    assert object.__new__(DefaultRunner)._is_attempt_successful([row], consensus_contract=contract)
    assert oracle["outcome"] == "FAIL"
    assert not consensus_evidence_failures(
        data, [event], execution_manifest=manifest, terminal_seq=2
    )


@pytest.mark.parametrize(
    "field", ["status", "evaluated", "quorum_satisfied", "votes", "configuration"]
)
def test_signed_vote_decision_is_recomputed_not_trusted(field):
    data, _, _, _, event, manifest = contract_case()
    observed = event["observed"]
    if field == "status":
        observed[field] = "FAIL"
    elif field in ("evaluated", "quorum_satisfied"):
        observed[field] = 1  # Truthiness cannot stand in for the boolean contract.
    elif field == "votes":
        observed[field][0]["score"] = 0.0
    else:
        observed[field] = dict(observed[field], requiredness="informational")
    assert consensus_evidence_failures(data, [event], execution_manifest=manifest)


def test_missing_duplicate_late_or_downgraded_result_rejected():
    data, _, _, _, event, manifest = contract_case()
    for events, execution, terminal in [
        ([], manifest, 2),
        ([event, event], manifest, 2),
        ([event], manifest, 1),
        ([event], {"metadata": {}, "runtime_config": {"attempts": 1}}, 2),
    ]:
        assert consensus_evidence_failures(
            data, events, execution_manifest=execution, terminal_seq=terminal
        )


def test_vote_bytes_are_bound_by_evidence_graph_root():
    _, _, _, _, event, _ = contract_case()
    before = build_evidence_graph_from_events([(event, json.dumps(event))])["evidence_root_hash"]
    changed = copy.deepcopy(event)
    changed["observed"]["votes"][0]["score"] = 0.0
    after = build_evidence_graph_from_events([(changed, json.dumps(changed))])["evidence_root_hash"]
    assert before != after


def test_schema_requiredness_contract_and_object_panels():
    path = Path(__file__).resolve().parents[3] / "spec/aes/definitions/evaluation.json"
    schema = json.loads(path.read_text(encoding="utf-8"))
    validate(
        {
            "consensus": {
                "strategy": "Majority_Vote",
                "min_judges": 1,
                "requiredness": "informational",
                "judge_panel": [{"provider": "ollama"}],
            }
        },
        schema,
    )
    with pytest.raises(ValidationError):
        validate(
            {
                "consensus": {
                    "strategy": "Majority_Vote",
                    "min_judges": 1,
                    "requiredness": "optional",
                }
            },
            schema,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("response", ["-0.7", "1.5", "nan", "Score: 0.8 extra", "no judgment"])
async def test_consensus_judge_never_turns_invalid_output_into_a_vote(monkeypatch, response):
    from eval_runner.metrics.accuracy import calculate_luna_judge_score

    class Judge:
        async def generate(self, *args, **kwargs):
            return response

    monkeypatch.setattr("eval_runner.llm_providers.LLMProviderFactory.create", lambda name: Judge())
    with pytest.raises(RuntimeError, match="Judge Execution Error"):
        await calculate_luna_judge_score(
            {"expected_outcome": "done", "require_provider": True}, "done", {}
        )


@pytest.mark.asyncio
async def test_required_judge_requests_numeric_schema_even_for_matching_text(monkeypatch):
    from unittest.mock import AsyncMock

    from eval_runner.metrics.accuracy import calculate_luna_judge_score

    judge = type("Judge", (), {"generate": AsyncMock(return_value="0.8")})()
    monkeypatch.setattr("eval_runner.llm_providers.LLMProviderFactory.create", lambda name: judge)
    assert (
        await calculate_luna_judge_score(
            {"expected_outcome": "done", "require_provider": True}, "done", {}
        )
        == 0.8
    )
    judge.generate.assert_awaited_once()
    assert judge.generate.await_args.kwargs["response_schema"] == {
        "type": "number",
        "minimum": 0,
        "maximum": 1,
    }
