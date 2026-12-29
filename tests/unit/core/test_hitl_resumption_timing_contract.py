"""Resumed approval evidence preserves a nonnegative observed wait duration."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from eval_runner.session import SessionManager

pytestmark = pytest.mark.trust_root("empty")


@pytest.mark.parametrize(
    ("decided_at", "expected_ms"), [(None, 3000.0), (1002, 3000.0), (999, None)]
)
def test_hitl_resumption_wait_uses_persisted_pause_and_actual_resume(decided_at, expected_ms):
    from eval_runner.run_event_payloads import hitl_resume_payload

    evidence = hitl_resume_payload(
        run_id="timed-resume",
        task_id="gate",
        response="reviewed",
        pause_start_ts=1000,
        resume_ts=1003,
        decision_ts=decided_at,
    )
    assert evidence["wait_duration_ms"] == expected_ms
    assert evidence["resume_ts"] == 1003
    assert evidence["decision_ts"] == decided_at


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
    session.event_bus.emit.assert_not_called()  # The runner is the sole durable resume emitter.
