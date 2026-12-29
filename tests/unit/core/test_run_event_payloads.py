"""Canonical producer contracts: signed output, structural safety and actual timing."""

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from jsonschema import Draft7Validator, FormatChecker

from agentv_runtime.canonical import canonical_json_encode
from agentv_runtime.interfaces import ApprovalRequest
from eval_runner.events import CoreEvents, EventEmitter, EvidenceDeliveryError
from eval_runner.flight_recorder import FlightRecorderPlugin
from eval_runner.reference.approval_store import FileApprovalStore
from eval_runner.reference.local_run_store import LocalFileRunStore
from eval_runner.reference.signing import LocalEd25519SigningBackend
from eval_runner.run_event_payloads import (
    MISSING,
    RunEventProjectionError,
    external_human_input_payload,
    external_tool_payloads,
    hitl_pause_payload,
    hitl_resume_payload,
    public_approval_payload,
)
from eval_runner.session import SessionManager
from eval_runner.session_components.approval_manager import SessionApprovalManager

pytestmark = pytest.mark.trust_root("empty")


def approval(*, resolved=False):
    return ApprovalRequest(
        approval_token="request-one",
        run_id="run",
        turn_index=1,
        outbound_payload_hash="sha3_256:" + hashlib.sha3_256(b"{}").hexdigest(),
        status="APPROVED" if resolved else "PENDING",
        created_at=datetime.fromtimestamp(1000, UTC),
        decided_by="authenticated-reviewer" if resolved else None,
        decided_at=1020 if resolved else None,
        decision="APPROVED" if resolved else None,
        metadata={"task_id": "gate", "pause_start_ts": 1010, "private_storage_only": "private"},
        reviewer_credentials={"token": "not-public"},
        action_payload={"private_action": "private"},
        scope={"project": "synthetic"},
    )


@pytest.fixture
def validator():
    root = Path(__file__).resolve().parents[3]
    data = (root / "spec/runs/runs.schema.json").read_bytes()
    assert data == (root / "docs/public/spec/runs/runs.schema.json").read_bytes()
    return Draft7Validator(json.loads(data), format_checker=FormatChecker())


def tool_pair(**overrides):
    return external_tool_payloads(
        **{
            "run_id": "run",
            "node_id": "task",
            "attempt_id": "attempt-one",
            "execution_instance_id": "task:attempt:1",
            "turn": 1,
            "order": 0,
            "tool": "lookup",
            "arguments": {},
            "result": None,
            "protocol": "openapi",
            "endpoint": "https://agent.example",
            **overrides,
        }
    )


@pytest.mark.parametrize("value", [False, 0, "", [], {}, None])
def test_session_ingestion_preserves_supplied_json_values(value):
    session = object.__new__(SessionManager)
    session.run_id, session.attempt_id = "run", "actual-attempt"
    session.current_execution_instance_id = "other-branch:attempt:1"
    execution_id = "task:attempt:1#it2"
    session.event_bus = EventEmitter(run_id="run", async_mode=False)
    recorded = []
    session.event_bus.subscribe(recorded.append)
    session._ingest_external_tool_receipts(
        {
            "tool_calls": [
                {
                    "tool": "lookup",
                    "arguments": value,
                    "args": "must-not-win",
                    "result": value,
                    "output": "must-not-win",
                }
            ]
        },
        turn=1,
        node={"id": "task"},
        protocol="openapi",
        endpoint="https://agent.example",
        attempt_id=session.attempt_id,
        execution_instance_id=execution_id,
    )
    assert len(recorded) == 2
    assert recorded[0].data["arguments"] == value
    assert type(recorded[0].data["arguments"]) is type(value)
    assert recorded[1].data["result"] == value
    assert type(recorded[1].data["result"]) is type(value)
    assert all(event.data["attempt_id"] == "actual-attempt" for event in recorded)
    assert all(event.data["execution_instance_id"] == "task:attempt:1#it2" for event in recorded)


def test_absent_result_and_null_have_distinct_receipts():
    absent_call, absent_result = tool_pair(result=MISSING)
    null_call, null_result = tool_pair(result=None)
    assert absent_result is None
    assert null_result["result"] is None
    assert absent_call["receipt_hash"] != null_call["receipt_hash"]


@pytest.mark.parametrize("field", ["run_id", "node_id", "attempt_id", "execution_instance_id"])
def test_projection_never_invents_execution_identity(field):
    with pytest.raises(RunEventProjectionError):
        tool_pair(**{field: None})


@pytest.mark.parametrize("resolved", [False, True])
def test_approval_projection_excludes_persistence_internals(resolved):
    payload = public_approval_payload(approval(resolved=resolved), resolved=resolved)
    assert not {"reviewer_credentials", "metadata", "action_payload"} & payload.keys()
    assert "not-public" not in json.dumps(payload)
    assert payload["task_id"] == "gate" and payload["pause_start_ts"] == 1010
    assert payload["status"] == ("APPROVED" if resolved else "PENDING")


def test_decision_and_actual_resume_are_distinct():
    payload = hitl_resume_payload(
        run_id="run",
        task_id="gate",
        response="approved",
        pause_start_ts=1010,
        decision_ts=1020,
        resume_ts=1050,
    )
    assert payload["decision_ts"] == 1020
    assert payload["resume_ts"] == 1050
    assert payload["wait_duration_ms"] == 40000


@pytest.mark.parametrize(
    "pause,decision,resume,reason",
    [
        (None, 1020, 1050, "pause_start_unavailable"),
        (1060, 1020, 1050, "clock_ordering_unavailable"),
        (1010, 1060, 1050, "clock_ordering_unavailable"),
    ],
)
def test_unavailable_or_contradictory_timing_is_not_fabricated(pause, decision, resume, reason):
    payload = hitl_resume_payload(
        run_id="run",
        task_id="gate",
        response="reviewed",
        pause_start_ts=pause,
        decision_ts=decision,
        resume_ts=resume,
    )
    assert payload["wait_duration_ms"] is None
    assert payload["timing_unavailable_reason"] == reason


def test_native_signed_recorder_outputs_match_closed_contracts(
    tmp_path, monkeypatch, test_key_material, validator
):
    material = test_key_material("event-contract")
    private = tmp_path / "signer.pem"
    private.write_bytes(material.private_pem)
    monkeypatch.setenv("FLIGHT_RECORDER_KEY_PATH", str(private))
    store = LocalFileRunStore(tmp_path / "runs")
    bus = EventEmitter(run_id="run", async_mode=False)
    recorder = FlightRecorderPlugin(
        signing_backend=LocalEd25519SigningBackend(), run_store=store, event_bus=bus
    )
    bus.emit(CoreEvents.RUN_START, {"run_id": "run", "scenario": "generic-contract"})
    call, result = tool_pair(arguments={"token": "Bearer synthetic-sensitive-value"})
    payloads = [
        (CoreEvents.EXTERNAL_TOOL_CALL, call),
        (CoreEvents.EXTERNAL_TOOL_RESULT, result),
        (CoreEvents.APPROVAL_CREATED, public_approval_payload(approval())),
        (
            CoreEvents.APPROVAL_RESOLVED,
            public_approval_payload(approval(resolved=True), resolved=True),
        ),
        (
            CoreEvents.HITL_PAUSE,
            hitl_pause_payload(run_id="run", task_id="gate", prompt="Review", pause_start_ts=1010),
        ),
        (
            CoreEvents.HITL_RESUME,
            hitl_resume_payload(
                run_id="run",
                task_id="gate",
                response="Reviewed",
                pause_start_ts=1010,
                decision_ts=1020,
                resume_ts=1050,
            ),
        ),
        (
            CoreEvents.EXTERNAL_HUMAN_INPUT_REQUESTED,
            external_human_input_payload(
                adapter="framework", agent_id="agent", message="Review requested"
            ),
        ),
    ]
    for name, payload in payloads:
        bus.emit(name, payload)
    events = store.get_events("run")
    assert len(events) == 8
    public = load_pem_public_key(material.public_pem)
    for event in events[1:]:
        validator.validate(event)
        public.verify(
            bytes.fromhex(event["_sig"]),
            canonical_json_encode({k: v for k, v in event.items() if k != "_sig"}),
        )
        assert list(
            validator.iter_errors({**event, "reviewer_credentials": {"token": "forbidden"}})
        )
        assert list(validator.iter_errors({**event, "event": "unregistered_event"}))
    assert events[1]["receipt_hash"] == call["receipt_hash"]
    assert events[1]["arguments"] != call["arguments"]
    assert events[1]["provenance"] == "reported"
    recorder.close_execution_writes("run")


@pytest.mark.parametrize("failure", ["projection", "recorder"])
def test_required_approval_evidence_failure_propagates(tmp_path, monkeypatch, failure):
    run_id = "approval-boundary"
    store = LocalFileRunStore(tmp_path / "runs")
    store.create_run(run_id, "generic")
    bus = EventEmitter(run_id=run_id, async_mode=False)
    approvals = FileApprovalStore(base_dir=tmp_path / "approvals")
    manager = SessionApprovalManager(
        run_id, approval_store=approvals, run_store=store, event_bus=bus
    )
    if failure == "projection":

        def reject_projection(_request):
            raise RunEventProjectionError("Cannot project required evidence")

        monkeypatch.setattr(
            "eval_runner.session_components.approval_manager.public_approval_payload",
            reject_projection,
        )
        expected = RunEventProjectionError
    else:

        def reject_record(_event):
            raise OSError("Required provider rejected evidence")

        bus.subscribe(reject_record, required=True)
        expected = EvidenceDeliveryError
    with pytest.raises(expected):
        manager.create_durable_request(turn_index=1, metadata={"task_id": "gate"})
    assert approvals.list_pending(run_id)
    assert store.get_run(run_id)["status"] != "PAUSED_FOR_APPROVAL"


@pytest.mark.asyncio
async def test_actual_ag2_human_request_is_reported_without_evaluator_pause(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from eval_runner.adapters.ag2 import AG2AdapterPlugin

    request_type = type("HumanInputRequest", (), {})
    request = request_type()
    request.content = "Review requested by framework"
    reply = SimpleNamespace(history=SimpleNamespace(get_events=AsyncMock(return_value=[request])))
    observed = []
    monkeypatch.setattr(
        "eval_runner.adapters.ag2.emit", lambda name, data, **kwargs: observed.append((name, data))
    )
    summary = await AG2AdapterPlugin()._collect_reply_events(
        reply,
        start_index=0,
        agent_id="remote-agent",
        span_context=None,
    )
    assert summary["hitl_requests"] == 1
    assert observed[0][0] == CoreEvents.EXTERNAL_HUMAN_INPUT_REQUESTED
    assert observed[0][1]["provenance"] == "reported"
    assert not any(name == CoreEvents.HITL_PAUSE for name, _data in observed)


def test_approval_schema_rejects_contradictory_decision(validator):
    payload = public_approval_payload(approval(resolved=True), resolved=True)
    event = {
        **payload,
        "event": "approval_resolved",
        "timestamp": "2026-12-29T00:00:00Z",
        "_seq": 1,
    }
    validator.validate(event)
    assert list(validator.iter_errors({**event, "decision": "REJECTED"}))
