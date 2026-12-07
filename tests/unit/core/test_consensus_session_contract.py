"""Fast deterministic consensus session contracts for the mutation sentinel."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from eval_runner.consensus import CONSENSUS_ORACLE_ID
from eval_runner.runner import DefaultRunner
from tests.unit.core.test_core_session import _session_with_local_providers


@pytest.mark.asyncio
@pytest.mark.parametrize("requiredness", ["required", "informational"])
@pytest.mark.parametrize("scores", [(0.9, 0.9), (0.1, 0.2), (0.9, 0.1)])
async def test_session_consensus_is_typed_persisted_and_gated(
    tmp_path, monkeypatch, requiredness, scores
):
    data = {
        "id": "consensus-session",
        "workflow": {
            "nodes": [
                {
                    "id": "reply",
                    "task_description": "Reply done",
                    "expected_outcome": [{"target": "message", "expected": "done"}],
                }
            ],
            "edges": [],
        },
        "evaluation": {
            "consensus": {
                "strategy": "Majority_Vote",
                "judge_panel": ["a", "b"],
                "min_judges": 2,
                "requiredness": requiredness,
            }
        },
    }
    session = _session_with_local_providers(tmp_path, "consensus-session", data)
    session.event_bus = MagicMock()
    values = iter(scores)

    async def score(criterion, response, metadata):
        assert criterion["require_provider"] is True
        assert criterion["judge_config"] == {}
        return next(values)

    monkeypatch.setattr(
        "eval_runner.session.AgentAdapterRegistry.call_agent",
        AsyncMock(return_value={"action": "completed", "message": "done"}),
    )
    monkeypatch.setattr(
        "eval_runner.llm_providers.LLMProviderFactory.create", lambda name: object()
    )
    monkeypatch.setattr("eval_runner.metrics.MetricRegistry.get", lambda name: score)
    results = await session.execute_tasks(1)
    host = next(row for row in results if "workflow_verdict" in row)
    assert host["synthetic"] is True
    assert host["task_id"] == "workflow_verdict"
    assert "status" not in host
    oracle = next(row for row in host["oracle_results"] if row["oracle_id"] == CONSENSUS_ORACLE_ID)
    consensus = host["workflow_verdict"]["consensus"]
    assert oracle["requiredness"] == requiredness.upper()
    assert oracle["observed"] == consensus
    assert consensus["quorum_satisfied"] is True
    assert consensus["evaluated"] is True
    expected_pass = sum(value >= 0.5 for value in scores) > 1
    assert oracle["outcome"] == ("PASS" if expected_pass else "FAIL")
    assert host["verification_decision"]["decision"] == (
        "FAIL" if requiredness == "required" and not expected_pass else "PASS"
    )
    assert any(
        "Required consensus" in reason for reason in host["verification_decision"]["because"]
    ) == (requiredness == "required" and not expected_pass)
    persisted = [
        call.args[1]
        for call in session.event_bus.emit.call_args_list
        if call.args[0] == "assertion_evaluated"
        and call.args[1].get("oracle_id") == CONSENSUS_ORACLE_ID
    ]
    assert len(persisted) == 1
    assert persisted[0]["observed"] == consensus
    assert persisted[0]["attempt_number"] == 1
    assert persisted[0]["attempt_id"]
    assert persisted[0]["run_id"] == session.run_id
    decision_evidence = [
        item
        for item in host["verification_decision"]["assertions"]
        if item.get("source") == "consensus"
    ]
    assert len(decision_evidence) == 1
    assert decision_evidence[0]["observed"] == consensus
    assert decision_evidence[0]["outcome"] == oracle["outcome"]
    assert object.__new__(DefaultRunner)._is_attempt_successful(results) == (
        expected_pass or requiredness == "informational"
    )
