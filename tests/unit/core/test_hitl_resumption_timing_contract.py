"""Resumed approval evidence preserves a nonnegative observed wait duration."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from eval_runner.events import CoreEvents
from eval_runner.session import SessionManager

pytestmark = pytest.mark.trust_root("empty")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("decided_at", "expected_ms"), [(0, 3000.0), (1002, 2000.0), (999, 3000.0)]
)
async def test_hitl_resumption_wait_uses_decision_time_only_when_available_and_ordered(
    tmp_path, decided_at, expected_ms
):
    from tests.approval_fixtures import authorize_session

    session = object.__new__(SessionManager)
    session.run_id = "timed-resume"
    session.approval_manager = SimpleNamespace(scope=None)
    session.event_bus = MagicMock()
    authorize_session(
        session,
        tmp_path,
        task="transfer",
        created_at=1000,
        decided_at=decided_at,
        decision_reason="reviewed",
    )
    with patch("eval_runner.session.time.time", return_value=1003):
        response = await session._handle_hitl(1, {}, [], {}, SimpleNamespace(task_id="transfer"))
    assert response == "reviewed"
    name, evidence = session.event_bus.emit.call_args.args
    assert name == CoreEvents.HITL_RESUME
    assert evidence["wait_duration_ms"] == expected_ms


@pytest.mark.asyncio
async def test_hitl_resumption_without_optional_decision_text_reports_approved(tmp_path):
    from tests.approval_fixtures import authorize_session

    session = object.__new__(SessionManager)
    session.run_id = "resume-without-decision-text"
    session.approval_manager = SimpleNamespace(scope=None)
    session.event_bus = MagicMock()
    binding = authorize_session(
        session, tmp_path, task="transfer", decision=None, decision_reason=None
    )
    response = await session._handle_hitl(1, {}, [], {}, SimpleNamespace(task_id="transfer"))
    assert response == "APPROVED"
    assert binding.approvals.get_request(binding.request.approval_token).metadata["consumption"]
    assert session.event_bus.emit.call_args.args[1]["response"] == "APPROVED"
