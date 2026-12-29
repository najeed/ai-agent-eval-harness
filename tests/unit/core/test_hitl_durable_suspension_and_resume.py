"""
tests/unit/core/test_hitl_durable_suspension_and_resume.py
Acceptance and unit tests for P0 Runtime Control Plane Defects:
- P0-1: Durable HITL suspension signal (RunSuspendedForApproval, PAUSED_FOR_APPROVAL).
- P0-2: Same-run resume without vault collision, preserving manifests, monotonic trace.
- P0-3 & P0-4: Durable ApprovalRequest ingestion, cold resumption bridge.
- P0-5: Scenario-declared HITL governance gate (interaction_mode: Manual_Approval).
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agentv_runtime.canonical import canonical_json_encode
from agentv_runtime.interfaces import ApprovalRequest
from agentv_runtime.manifest import ExecutionManifest, compute_scenario_hash
from eval_runner import config
from eval_runner.context import TurnContext
from eval_runner.events import CoreEvents, Event
from eval_runner.exceptions import RunSuspendedForApproval
from eval_runner.execution_ir import NodeIR
from eval_runner.flight_recorder import FlightRecorderPlugin as FlightRecorder
from eval_runner.handlers.evaluation import handle_run
from eval_runner.reference.approval_store import (
    FileApprovalStore,
    reset_default_approval_store,
)
from eval_runner.reference.inprocess_backend import InProcessExecutionBackend
from eval_runner.reference.local_artifact import LocalFileArtifactStore
from eval_runner.reference.local_run_store import (
    LocalFileRunStore,
    TraceCorruptionError,
)
from eval_runner.reference.sqlite_checkpoint import SQLiteCheckpointStore
from eval_runner.run_lifecycle import (
    RunLifecycleState,
    TraceClosedError,
    assert_can_write_trace,
    can_write_trace,
    get_run_lifecycle_state,
    rollback_run_lifecycle_to_open,
    transition_run_lifecycle,
)
from eval_runner.runner import DefaultRunner, compile_required_oracle_ids, run_scenario
from eval_runner.session import SessionManager
from eval_runner.session_components import SessionCheckpointManager


@pytest.fixture(autouse=True)
def clean_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    reset_default_approval_store()
    test_root = tmp_path / ".agentv"
    monkeypatch.setenv("AGENTV_CONFIG_DIR", str(test_root))
    monkeypatch.setattr(config, "RUN_LOG_DIR", tmp_path / "runs")
    yield


# ---------------------------------------------------------------------------
# P0-1: Exception Contract & Lifecycle State Machine
# ---------------------------------------------------------------------------


def test_run_suspended_for_approval_exception_contract():
    exc = RunSuspendedForApproval(
        run_id="run-suspend-001",
        task_id="task_transfer",
        approval_token="tok-appr-abc-123",
        turn_index=2,
        checkpoint_id="chk-002",
        prompt="Authorize transfer of $5000",
        checkpoint={"state": "active"},
        action_payload={"amount": 5000},
    )

    assert isinstance(exc, InterruptedError)
    assert exc.run_id == "run-suspend-001"
    assert exc.task_id == "task_transfer"
    assert exc.approval_token == "tok-appr-abc-123"
    assert exc.turn_index == 2
    assert exc.checkpoint_id == "chk-002"
    assert exc.prompt == "Authorize transfer of $5000"
    assert exc.checkpoint == {"state": "active"}
    assert exc.action_payload == {"amount": 5000}
    assert "run-suspend-001" in str(exc)
    assert "tok-appr-abc-123" in str(exc)


def test_lifecycle_paused_for_approval_state_transitions(tmp_path: Path):
    run_id = "run-lifecycle-001"
    runs_dir = tmp_path / "runs"
    vault_dir = runs_dir / run_id
    vault_dir.mkdir(parents=True, exist_ok=True)
    store = LocalFileRunStore(runs_dir)

    # 1. Start OPEN
    transition_run_lifecycle(run_id, RunLifecycleState.OPEN, run_store=store)
    assert get_run_lifecycle_state(run_id, run_store=store) == RunLifecycleState.OPEN
    allowed, _ = can_write_trace(run_id, run_store=store)
    assert allowed is True

    # 2. Transition OPEN -> PAUSED_FOR_APPROVAL
    transition_run_lifecycle(run_id, RunLifecycleState.PAUSED_FOR_APPROVAL, run_store=store)
    assert get_run_lifecycle_state(run_id, run_store=store) == RunLifecycleState.PAUSED_FOR_APPROVAL
    allowed, reason = can_write_trace(run_id, run_store=store)
    assert allowed is False
    assert "PAUSED_FOR_APPROVAL" in reason

    # 3. Transition PAUSED_FOR_APPROVAL -> OPEN (Resumption)
    transition_run_lifecycle(run_id, RunLifecycleState.OPEN, run_store=store)
    assert get_run_lifecycle_state(run_id, run_store=store) == RunLifecycleState.OPEN
    allowed, _ = can_write_trace(run_id, run_store=store)
    assert allowed is True

    # 4. Finalizing and Sealed
    transition_run_lifecycle(run_id, RunLifecycleState.FINALIZING, run_store=store)
    assert get_run_lifecycle_state(run_id, run_store=store) == RunLifecycleState.FINALIZING
    transition_run_lifecycle(run_id, RunLifecycleState.SEALED, run_store=store)
    assert get_run_lifecycle_state(run_id, run_store=store) == RunLifecycleState.SEALED


@pytest.mark.asyncio
async def test_session_durable_suspension_emits_and_preserves_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("AGENTV_CLI_HITL_SUSPEND", "1")
    run_id = "run-p0-1-session"
    runs_dir = tmp_path / "runs"
    vault_dir = runs_dir / run_id
    vault_dir.mkdir(parents=True, exist_ok=True)
    store = LocalFileRunStore(runs_dir)
    transition_run_lifecycle(run_id, RunLifecycleState.OPEN, run_store=store)

    scenario = {
        "id": "scen_hitl",
        "metadata": {"org_id": "org_enterprise_1"},
        "workflow": [
            {
                "id": "task_1",
                "name": "Transfer Task",
                "tool": "transfer",
                "success_criteria": [{"type": "string_match", "value": "Done"}],
            }
        ],
    }

    session = SessionManager(
        run_id=run_id,
        scenario=scenario,
        workspace_root=tmp_path / "workspace",
        run_store=store,
        artifact_store=LocalFileArtifactStore(tmp_path / "artifacts"),
    )
    session.resumption_token = None

    emitted_events = []
    session.event_bus.subscribe(
        lambda ev: (
            emitted_events.append(ev.data)
            if ev.name == CoreEvents.HITL_PAUSE and ev.data.get("status") == "PAUSED_FOR_APPROVAL"
            else None
        )
    )

    turn_ctx = TurnContext(task_id="task_1", turn_number=1, current_message="message", history=())

    with pytest.raises(RunSuspendedForApproval) as exc_info:
        await session._handle_hitl(
            turn=1,
            agent_response={
                "action": "hitl_pause",
                "prompt": "Admin signature required for wire transfer",
                "required_role": "compliance_officer",
            },
            history=[],
            actions={},
            turn_ctx=turn_ctx,
        )

    err = exc_info.value
    assert err.run_id == run_id
    assert err.task_id == "task_1"
    assert err.prompt == "Admin signature required for wire transfer"
    assert len(emitted_events) == 1
    assert emitted_events[0]["status"] == "PAUSED_FOR_APPROVAL"
    assert get_run_lifecycle_state(run_id, run_store=store) == RunLifecycleState.PAUSED_FOR_APPROVAL


def test_pending_durable_approval_suspends_before_state_parity(tmp_path: Path):
    run_id = "run-pending-before-parity"
    runs_dir = tmp_path / "runs"
    store = LocalFileRunStore(runs_dir)
    store.create_run(run_id, "pending_gate")
    session = SessionManager(
        run_id=run_id,
        scenario={"id": "pending_gate"},
        workspace_root=runs_dir,
        run_store=store,
        artifact_store=LocalFileArtifactStore(tmp_path / "artifacts"),
    )
    request = session.approval_manager.create_durable_request(
        turn_index=1,
        action_payload={"action": "hitl_pause"},
        prompt="Human review is required",
        metadata={"task_id": "review_node"},
    )

    with pytest.raises(RunSuspendedForApproval) as exc_info:
        session._raise_if_pending_durable_approval()

    assert exc_info.value.approval_token == request.approval_token
    assert get_run_lifecycle_state(run_id, run_store=store) == RunLifecycleState.PAUSED_FOR_APPROVAL


# ---------------------------------------------------------------------------
# P0-2: Same-Run Resume Evidence Vault & Canonical Trace Appending
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_flight_recorder_monotonic_resumption_sequence(tmp_path: Path):
    run_id = "run-fr-monotonic"
    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)
    log_dir = runs_root / run_id

    store = LocalFileRunStore(runs_root)
    store.create_run(run_id, "scen_1")
    recorder = FlightRecorder(run_store=store)
    recorder.bind_run_provider(run_id, store)

    # Initial session writes RUN_START and 2 steps
    recorder.handle_event(Event(CoreEvents.RUN_START, {"run_id": run_id, "scenario": "scen_1"}))
    trace_file = log_dir / "run.jsonl"
    assert trace_file.exists()
    assert len([line for line in trace_file.read_text().splitlines() if line]) == 1
    recorder.handle_event(Event(CoreEvents.STEP_START, {"run_id": run_id, "step": 1}))
    recorder.handle_event(Event(CoreEvents.STEP_END, {"run_id": run_id, "step": 1}))

    lines_pre_pause = [json.loads(line) for line in trace_file.read_text().splitlines() if line]
    assert len(lines_pre_pause) == 3
    pre_seqs = [item["_seq"] for item in lines_pre_pause]
    assert pre_seqs == [1, 2, 3]

    # Process stops (simulate pause), recorder instance is recreated
    del recorder
    recorder_resumed = FlightRecorder(run_store=store)
    recorder_resumed.bind_run_provider(run_id, store)

    # Resume session with is_resume=True
    recorder_resumed.handle_event(
        Event(
            CoreEvents.RUN_START,
            {"run_id": run_id, "scenario": "scen_1", "is_resume": True},
        )
    )
    recorder_resumed.handle_event(Event(CoreEvents.STEP_START, {"run_id": run_id, "step": 2}))
    recorder_resumed.handle_event(
        Event(CoreEvents.RUN_END, {"run_id": run_id, "status": "COMPLETED"})
    )

    lines_post_resume = [json.loads(line) for line in trace_file.read_text().splitlines() if line]
    all_seqs = [item["_seq"] for item in lines_post_resume]

    # Monotonicity check: strictly increasing without reset or gaps
    assert all_seqs == [1, 2, 3, 4, 5, 6]
    event_names = [item.get("event") for item in lines_post_resume]
    assert event_names == [
        CoreEvents.RUN_START,
        CoreEvents.STEP_START,
        CoreEvents.STEP_END,
        CoreEvents.RUN_START,
        CoreEvents.STEP_START,
        CoreEvents.RUN_END,
    ]


@pytest.mark.asyncio
async def test_runner_resumption_preserves_manifest_and_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    run_id = "run-runner-resume-001"
    runs_dir = tmp_path / "runs"
    vault_dir = runs_dir / run_id
    vault_dir.mkdir(parents=True, exist_ok=True)

    scenario = {
        "id": "scen_resume_test",
        "metadata": {"org_id": "org_test"},
        "workflow": [
            {
                "id": "node_1",
                "name": "Task 1",
                "tool": "noop",
                "success_criteria": [{"type": "string_match", "value": "Done"}],
            },
        ],
    }
    manifest = ExecutionManifest(
        manifest_id=f"man_{run_id}",
        scenario_id="scen_resume_test",
        scenario_version="1.0.0",
        scenario_hash=compute_scenario_hash(scenario),
        metadata={"required_oracle_ids": compile_required_oracle_ids(scenario)},
    )
    manifest_data = manifest.to_dict()
    manifest_path = vault_dir / "execution_manifest.json"
    manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")
    (vault_dir / "scenario_resolved.json").write_text(json.dumps(scenario), encoding="utf-8")

    # Pre-set lifecycle OPEN then PAUSED_FOR_APPROVAL with acknowledged evidence capture
    store = LocalFileRunStore(runs_dir)
    store.create_run(run_id, scenario["id"])
    prefix_events = [
        {"_seq": 1, "event": "run_start", "run_id": run_id, "scenario": "scen_resume_test"},
        {"_seq": 2, "event": "hitl_pause", "run_id": run_id, "task_id": "node_1"},
    ]
    store.append_events(run_id, prefix_events)
    raw_prefix = store.get_trace_bytes(run_id)
    store.update_run_status(
        run_id,
        "PAUSED_FOR_APPROVAL",
        details={
            "evidence_capture": {
                "complete": False,
                "resumable": True,
                "event_count": len(prefix_events),
                "terminal_seq": len(prefix_events),
                "trace_hash": "sha3_256:" + hashlib.sha3_256(raw_prefix).hexdigest(),
            }
        },
    )

    # Setup approval store with approved request
    approval_store = FileApprovalStore(base_dir=tmp_path / ".agentv" / "approvals")
    token = "tok-resume-123"
    checkpoints = SQLiteCheckpointStore(db_path=str(tmp_path / "checkpoints.db"))
    checkpoint = {
        "evaluation_run_id": run_id,
        "task_id": "node_1",
        "approval_token": token,
        "action_payload": {},
        "manifest_id": manifest.manifest_id,
        "scenario_version_id": compute_scenario_hash(scenario),
    }
    checkpoints.save(run_id, "reviewed-checkpoint", checkpoint)
    approval_store.create_request(
        ApprovalRequest(
            decided_by="synthetic-reviewer",
            approval_token=token,
            run_id=run_id,
            turn_index=1,
            outbound_payload_hash="sha3_256:"
            + hashlib.sha3_256(canonical_json_encode({})).hexdigest(),
            checkpoint_id="reviewed-checkpoint",
            manifest_id=manifest.manifest_id,
            status="APPROVED",
            metadata={"task_id": "node_1", "org_id": "org_test"},
        )
    )

    runner = DefaultRunner(
        run_store=store, checkpoint_store=checkpoints, approval_store=approval_store
    )

    patch_store = patch(
        "eval_runner.reference.approval_store.get_default_approval_store",
        return_value=approval_store,
    )
    patch_agent = patch(
        "eval_runner.session.AgentAdapterRegistry.call_agent",
        AsyncMock(return_value={"action": "final_answer", "content": "Done"}),
    )

    with patch_store, patch_agent:
        result = await runner.run(
            scenario=scenario,
            run_id=run_id,
            resumption_token=token,
        )

    assert result is not None
    # Verify manifest was preserved
    assert manifest_path.exists()
    assert json.loads(manifest_path.read_text()) == manifest_data
    # Verify lifecycle transitions to FINALIZING upon successful completion
    assert get_run_lifecycle_state(run_id, run_store=store) == RunLifecycleState.FINALIZING
    # Explicit plugin finalization transitions to FINALIZING/SEALED
    recorder = FlightRecorder(run_store=store)
    recorder.bind_run_provider(run_id, store)
    recorder.finalize_run(run_id)
    assert get_run_lifecycle_state(run_id, run_store=store) in (
        RunLifecycleState.FINALIZING,
        RunLifecycleState.SEALED,
    )


def test_runner_fresh_run_rejects_existing_vault(tmp_path: Path):
    run_id = "run-existing-vault"
    runs_dir = tmp_path / "runs"
    vault_dir = runs_dir / run_id
    vault_dir.mkdir(parents=True, exist_ok=True)
    (vault_dir / "run.jsonl").write_text('{"event": "run_start"}\n', encoding="utf-8")
    store = LocalFileRunStore(runs_dir)

    scenario = {"id": "scen_existing", "workflow": []}
    runner = DefaultRunner(run_store=store)

    with pytest.raises(RuntimeError, match="RunIdCollision"):
        run_scenario(
            scenario=scenario,
            runner=runner,
            run_id=run_id,
        )


def test_runner_resumption_fails_closed_on_terminal_state(tmp_path: Path):
    run_id = "run-sealed-resume"
    runs_dir = tmp_path / "runs"
    vault_dir = runs_dir / run_id
    vault_dir.mkdir(parents=True, exist_ok=True)
    store = LocalFileRunStore(runs_dir)
    transition_run_lifecycle(run_id, RunLifecycleState.OPEN, run_store=store)
    transition_run_lifecycle(run_id, RunLifecycleState.FINALIZING, run_store=store)
    transition_run_lifecycle(run_id, RunLifecycleState.SEALED, run_store=store)

    scenario = {"id": "scen_sealed", "workflow": []}
    runner = DefaultRunner(run_store=store)

    with pytest.raises(
        RuntimeError,
        match="ResumptionError: cannot resume run 'run-sealed-resume' in terminal lifecycle state",
    ):
        run_scenario(
            scenario=scenario,
            runner=runner,
            run_id=run_id,
            resumption_token="tok-xyz",
        )


# ---------------------------------------------------------------------------
# P0-3 & P0-4: Durable ApprovalRequest Ingestion & Cold Resumption Bridge
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["APPROVED", "REJECTED"])
async def test_cold_restart_hitl_bridge(tmp_path: Path, decision):
    run_id = "run-cold-bridge-001"
    token = "tok-cold-999"
    db_path = str(tmp_path / "checkpoints.db")
    chk_store = SQLiteCheckpointStore(db_path=db_path)
    approval_store = FileApprovalStore(base_dir=tmp_path / "approvals")

    scenario = {
        "id": "scen_bridge",
        "metadata": {"org_id": "org_corp_fin"},
        "workflow": [
            {
                "id": "step_1",
                "tool": "noop",
                "params": {"amount": 50000},
                "success_criteria": [
                    {
                        "metric": "generic_accuracy",
                        "threshold": 1.0,
                    }
                ],
            }
        ],
    }
    vault_dir = Path(config.RUN_LOG_DIR) / run_id
    vault_dir.mkdir(parents=True, exist_ok=True)
    manifest = ExecutionManifest(
        manifest_id=f"man_{run_id}",
        scenario_id="scen_bridge",
        scenario_version="1.0.0",
        scenario_hash=compute_scenario_hash(scenario),
        metadata={"required_oracle_ids": compile_required_oracle_ids(scenario)},
    )
    (vault_dir / "execution_manifest.json").write_text(
        json.dumps(manifest.to_dict()), encoding="utf-8"
    )
    (vault_dir / "scenario_resolved.json").write_text(json.dumps(scenario), encoding="utf-8")

    # Persist durable checkpoint and approval request
    action_payload = {"amount": 50000}
    chk_store.save(
        run_id,
        "checkpoint_turn_1",
        {
            "run_id": run_id,
            "status": "PAUSED_FOR_APPROVAL",
            "resumption_token": token,
            "scenario_data": scenario,
            "turn_number": 1,
            "session_state": {
                "evaluation_run_id": run_id,
                "task_id": "step_1",
                "manifest_id": manifest.manifest_id,
                "scenario_version_id": compute_scenario_hash(scenario),
                "status": "PAUSED_FOR_APPROVAL",
                "approval_token": token,
                "action_payload": action_payload,
                "completed_node_results": {},
            },
        },
    )

    approval_store.create_request(
        ApprovalRequest(
            decided_by="synthetic-reviewer",
            approval_token=token,
            run_id=run_id,
            turn_index=1,
            outbound_payload_hash="sha3_256:"
            + hashlib.sha3_256(canonical_json_encode(action_payload)).hexdigest(),
            action_payload=action_payload,
            checkpoint_id="checkpoint_turn_1",
            manifest_id=manifest.manifest_id,
            status=decision,
            metadata={"org_id": "org_corp_fin", "task_id": "step_1"},
        )
    )

    # Set up durable run store with acknowledged pre-pause evidence
    run_store = LocalFileRunStore(Path(config.RUN_LOG_DIR))
    run_store.create_run(run_id, scenario["id"])
    prefix_events = [
        {"_seq": 1, "event": "run_start", "run_id": run_id, "scenario": "scen_bridge"},
        {"_seq": 2, "event": "hitl_pause", "run_id": run_id, "task_id": "step_1"},
    ]
    run_store.append_events(run_id, prefix_events)
    raw_prefix = run_store.get_trace_bytes(run_id)
    run_store.update_run_status(
        run_id,
        "PAUSED_FOR_APPROVAL",
        details={
            "evidence_capture": {
                "complete": False,
                "resumable": True,
                "event_count": len(prefix_events),
                "terminal_seq": len(prefix_events),
                "trace_hash": "sha3_256:" + hashlib.sha3_256(raw_prefix).hexdigest(),
            }
        },
    )

    # Initialize a cold backend with zero in-memory state
    backend = InProcessExecutionBackend(
        checkpoint_store=chk_store, approval_store=approval_store, run_store=run_store
    )
    assert run_id not in backend._active_runs

    status = backend.status(run_id)
    assert status["status"] == "PAUSED_FOR_APPROVAL"

    patch_store = patch(
        "eval_runner.reference.approval_store.get_default_approval_store",
        return_value=approval_store,
    )
    patch_agent = patch(
        "eval_runner.session.AgentAdapterRegistry.call_agent",
        AsyncMock(return_value={"action": "final_answer", "content": "Disbursed"}),
    )

    with patch_store, patch_agent:
        result = backend.resume(run_id=run_id, resumption_token=token, background=False)
        if inspect.isawaitable(result):
            result = await result

    assert result is not None
    assert backend.status(run_id)["status"] == ("COMPLETED" if decision == "APPROVED" else "FAILED")
    if decision == "REJECTED":
        trace = [json.loads(line) for line in run_store.get_trace_bytes(run_id).splitlines()]
        assert trace[-1]["event"] == "run_end" and trace[-1]["all_pass"] is False
        assert not any(e.get("event") == "adapter_request_observed" for e in trace)
        assert approval_store.get_request(token).metadata.get("rejection_consumption")


@pytest.mark.parametrize("force_recovery", [False, True])
@pytest.mark.parametrize(
    ("defect", "message"),
    [
        ("missing_hash", "ApprovalPayloadMismatch"),
        ("blank_hash", "ApprovalPayloadMismatch"),
        ("missing_payload", "ApprovalCheckpointPayloadMissing"),
        ("invalid_payload", "ApprovalCheckpointPayloadMissing"),
        ("changed_payload", "ApprovalPayloadMismatch"),
        ("noncanonical_hash", "ApprovalPayloadMismatch"),
    ],
)
def test_cold_approval_resume_rejects_unbound_payload_before_execution(
    tmp_path, monkeypatch, force_recovery, defect, message
):
    run_id = "run-payload-binding"
    token = "approved-payload-token"
    payload = {"amount": 50000, "destination": {"account": "approved"}}
    expected_hash = "sha3_256:" + hashlib.sha3_256(canonical_json_encode(payload)).hexdigest()
    checkpoint_state = {
        "approval_token": token,
        "action_payload": payload,
        "evaluation_run_id": run_id,
        "task_id": "reviewed-task",
        "manifest_id": "reviewed-manifest",
    }
    if defect == "missing_hash":
        expected_hash = ""
    elif defect == "blank_hash":
        expected_hash = "   "
    elif defect == "missing_payload":
        checkpoint_state.pop("action_payload")
    elif defect == "invalid_payload":
        # Even a matching digest of {} must not authorize a malformed action.
        checkpoint_state["action_payload"] = []
        expected_hash = "sha3_256:" + hashlib.sha3_256(canonical_json_encode({})).hexdigest()
    elif defect == "changed_payload":
        checkpoint_state["action_payload"] = {**payload, "amount": 1}
    elif defect == "noncanonical_hash":
        expected_hash = hashlib.sha3_256(str(sorted(payload.items())).encode()).hexdigest()
        checkpoint_state["profile"] = "legacy"

    checkpoints = SQLiteCheckpointStore(db_path=str(tmp_path / "checkpoints.db"))
    checkpoints.save(
        run_id,
        "approved-checkpoint",
        {
            "status": "PAUSED_FOR_APPROVAL",
            "scenario_data": {"id": "payload-binding"},
            "session_state": checkpoint_state,
        },
    )
    approvals = FileApprovalStore(base_dir=tmp_path / "approvals")
    approvals.create_request(
        ApprovalRequest(
            approval_token=token,
            run_id=run_id,
            status="APPROVED",
            checkpoint_id="approved-checkpoint",
            manifest_id="reviewed-manifest",
            metadata={"task_id": "reviewed-task"},
            action_payload=payload,
            outbound_payload_hash=expected_hash,
        )
    )
    monkeypatch.setattr("eval_runner.runtime_services.resolve_approval_store", lambda: approvals)
    provider = LocalFileRunStore(tmp_path / "runs")
    provider.create_run(run_id, "payload-binding")
    provider.update_run_status(run_id, "PAUSED_FOR_APPROVAL")
    execute = MagicMock(side_effect=AssertionError("unbound action must not execute"))
    backend = InProcessExecutionBackend(
        checkpoint_store=checkpoints, run_store=provider, runner_callable=execute
    )

    if defect == "changed_payload":
        message = "ApprovalActionPayloadMismatch"
    with pytest.raises(PermissionError, match=message):
        backend.resume(run_id, resumption_token=token, force_recovery=force_recovery)

    execute.assert_not_called()
    assert provider.get_lifecycle(run_id) == "PAUSED_FOR_APPROVAL"
    assert provider.get_events(run_id) == []
    assert approvals.get_request(token).status == "APPROVED"


@pytest.mark.asyncio
async def test_session_hitl_pause_and_resume_canonical_payload_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Regression test for Defect 12: HITL pause and resume must hash the same RFC 8785 payload.

    Validates that:
    1. During session._handle_hitl pause, approval_manager derives outbound_payload_hash
       strictly from RFC 8785 canonical JSON, not Python str(sorted(agent_response.items())).
    2. Nested dictionaries and Unicode characters (e.g. French accents, Japanese text, emojis)
       demonstrate a definitive cryptographic divergence between canonical JSON and str(sorted()).
    3. The durable approval request in ApprovalStore records this canonical hash.
    4. Upon approval and cold resumption via InProcessExecutionBackend.resume, the payload
       binding is cryptographically verified and resumes cleanly to COMPLETED.
    5. Retaining rejection coverage: an approval bearing the legacy str(sorted(...)) hash
       is strictly rejected upon resume with 'approval payload binding is invalid'.
    """
    run_id = "run-canonical-hitl-parity"
    runs_dir = Path(config.RUN_LOG_DIR)
    vault_dir = runs_dir / run_id
    vault_dir.mkdir(parents=True, exist_ok=True)
    chk_db = str(tmp_path / "checkpoints.db")
    chk_store = SQLiteCheckpointStore(db_path=chk_db)
    approvals_dir = tmp_path / ".agentv" / "approvals"
    approval_store = FileApprovalStore(base_dir=approvals_dir)
    monkeypatch.setattr(
        "eval_runner.runtime_services.resolve_approval_store", lambda: approval_store
    )
    monkeypatch.setattr(
        "eval_runner.reference.approval_store.get_default_approval_store",
        lambda: approval_store,
    )

    scenario = {
        "id": "scen_um_clinical_review",
        "metadata": {"org_id": "org_healthcare_payer", "environment": "production"},
        "workflow": [
            {
                "id": "physician_review",
                "name": "Physician Adverse Determination Review",
                "interaction_mode": "Manual_Approval",
                "tool": "noop",
                "success_criteria": [
                    {
                        "metric": "generic_accuracy",
                        "threshold": 1.0,
                    }
                ],
            }
        ],
    }

    # Write execution manifest and scenario_resolved.json
    manifest = ExecutionManifest(
        manifest_id=f"man_{run_id}",
        scenario_id="scen_um_clinical_review",
        scenario_version="1.0.0",
        scenario_hash=compute_scenario_hash(scenario),
        metadata={"required_oracle_ids": compile_required_oracle_ids(scenario)},
    )
    (vault_dir / "execution_manifest.json").write_text(
        json.dumps(manifest.to_dict()), encoding="utf-8"
    )
    (vault_dir / "scenario_resolved.json").write_text(json.dumps(scenario), encoding="utf-8")

    run_store = LocalFileRunStore(runs_dir)
    run_store.create_run(run_id, scenario["id"])

    # Rich nested and Unicode action payload reflecting clinical triage
    action_payload = {
        "action": "adverse_determination",
        "member": {
            "name": "Renée Hélène Dupont 👩‍⚕️",
            "aliases": ["Dr. René", "レネ・デュポン"],
            "identifiers": {"mrn": "MRN-102938", "national_id": "FR-987-654-321"},
        },
        "clinical_evidence": {
            "icd10": "M25.511",
            "condition": "Pain in right shoulder / 右肩の疼痛",
            "severity_score": 4,
            "prescriptions": [
                {"drug": "Adalimumab", "dosage": "40mg / 0.8mL", "route": "subcutaneous"},
                {"drug": "Methotrexate", "dosage": "15mg/week", "route": "oral"},
            ],
        },
        "gate_type": "scenario_declared",
        "prompt": "Board-certified physician review required for adverse determination.",
    }

    # Cryptographic proof: Python str(sorted(...)) strictly diverges from RFC 8785 canonical hash
    legacy_python_hash = hashlib.sha3_256(
        str(sorted(action_payload.items())).encode("utf-8")
    ).hexdigest()
    canonical_bytes = canonical_json_encode(action_payload)
    authoritative_canonical_hash = f"sha3_256:{hashlib.sha3_256(canonical_bytes).hexdigest()}"
    bare_canonical_hash = hashlib.sha3_256(canonical_bytes).hexdigest()

    assert legacy_python_hash != bare_canonical_hash, (
        "Nested/Unicode payload must produce differing legacy and canonical hashes"
    )

    artifact_store = LocalFileArtifactStore(tmp_path / "artifacts")
    session = SessionManager(
        run_id=run_id,
        scenario=scenario,
        scenario_contract=scenario,
        workspace_root=runs_dir,
        run_store=run_store,
        checkpoint_store=chk_store,
        artifact_store=artifact_store,
    )

    # 1. Trigger session HITL pause with the rich nested and Unicode payload
    with pytest.raises(RunSuspendedForApproval) as exc_info:
        await session._handle_hitl(
            turn=1,
            agent_response=action_payload,
            history=[],
            actions={},
            turn_ctx=TurnContext(
                task_id="physician_review", turn_number=1, current_message="review", history=()
            ),
        )

    pause_exc = exc_info.value
    token = pause_exc.approval_token
    assert token is not None

    # 2. Inspect the created ApprovalRequest in ApprovalStore
    stored_request = approval_store.get_request(token)
    assert stored_request is not None
    assert stored_request.status == "PENDING"
    # Verify outbound_payload_hash matches RFC 8785 canonical hash bit-for-bit
    assert stored_request.outbound_payload_hash == authoritative_canonical_hash
    assert stored_request.outbound_payload_hash != legacy_python_hash

    # Verify checkpoint stored the payload
    checkpoint_id = stored_request.checkpoint_id
    assert checkpoint_id is not None
    raw_ckpt = chk_store.load(run_id, checkpoint_id.rsplit("/", 1)[-1])
    assert raw_ckpt is not None
    ckpt_state = raw_ckpt.get("session_state") or raw_ckpt
    assert ckpt_state.get("action_payload") == action_payload

    # 3. Complete pre-pause evidence recording so provider accepts resumption
    raw_prefix = run_store.get_trace_bytes(run_id)
    events = run_store.get_events(run_id)
    run_store.update_run_status(
        run_id,
        "PAUSED_FOR_APPROVAL",
        details={
            "evidence_capture": {
                "complete": False,
                "resumable": True,
                "event_count": len(events),
                "terminal_seq": len(events),
                "trace_hash": "sha3_256:" + hashlib.sha3_256(raw_prefix).hexdigest(),
            }
        },
    )

    # 4. Human physician approves the request
    approval_store.resolve_request(token, decision="APPROVED")
    approved_req = approval_store.get_request(token)
    assert approved_req.status == "APPROVED"
    assert approved_req.outbound_payload_hash == authoritative_canonical_hash

    # 5. Cold resume via InProcessExecutionBackend succeeds
    backend = InProcessExecutionBackend(
        checkpoint_store=chk_store, run_store=run_store, artifact_store=artifact_store
    )
    patch_agent = patch(
        "eval_runner.session.AgentAdapterRegistry.call_agent",
        AsyncMock(return_value={"action": "final_answer", "content": "Approved"}),
    )

    with patch_agent:
        resume_res = backend.resume(run_id=run_id, resumption_token=token, background=False)
        if inspect.isawaitable(resume_res):
            resume_res = await resume_res

    assert resume_res is not None
    assert backend.status(run_id)["status"] == "COMPLETED"
    retained_events = run_store.get_events(run_id)
    requests = [e for e in retained_events if e["event"] == "adapter_request_observed"]
    responses = [e for e in retained_events if e["event"] == "adapter_response_observed"]
    assert requests and len(requests) == len(responses)
    assert responses[-1]["response"]["content"] == "Approved"
    assert responses[-1]["task_id"] == "physician_review"
    assert responses[-1]["attempt_id"]
    assert responses[-1]["execution_instance_id"]

    # 6. Rejection test: verify that a legacy noncanonical hash fails resume validation
    legacy_run_id = "run-legacy-noncanonical-reject"
    run_store.create_run(legacy_run_id, scenario["id"])
    run_store.update_run_status(legacy_run_id, "PAUSED_FOR_APPROVAL")
    legacy_token = "tok-legacy-noncanonical"
    chk_store.save(
        legacy_run_id,
        "chk_legacy",
        {
            "status": "PAUSED_FOR_APPROVAL",
            "scenario_data": scenario,
            "session_state": {
                "approval_token": legacy_token,
                "evaluation_run_id": legacy_run_id,
                "task_id": "physician_review",
                "manifest_id": "negative-manifest",
                "action_payload": action_payload,
            },
        },
    )
    approval_store.create_request(
        ApprovalRequest(
            approval_token=legacy_token,
            run_id=legacy_run_id,
            status="APPROVED",
            checkpoint_id="chk_legacy",
            manifest_id="negative-manifest",
            metadata={"task_id": "physician_review"},
            action_payload=action_payload,
            outbound_payload_hash=legacy_python_hash,
        )
    )
    with pytest.raises(PermissionError, match="ApprovalPayloadMismatch"):
        backend.resume(legacy_run_id, resumption_token=legacy_token, background=False)

    # 7. Rejection test: verify that a tampered action payload in checkpoint fails resume validation
    tampered_run_id = "run-tampered-payload-reject"
    run_store.create_run(tampered_run_id, scenario["id"])
    run_store.update_run_status(tampered_run_id, "PAUSED_FOR_APPROVAL")
    tampered_token = "tok-tampered-payload"
    tampered_payload = {**action_payload, "member": {"name": "Malicious Attacker"}}
    chk_store.save(
        tampered_run_id,
        "chk_tampered",
        {
            "status": "PAUSED_FOR_APPROVAL",
            "scenario_data": scenario,
            "session_state": {
                "approval_token": tampered_token,
                "evaluation_run_id": tampered_run_id,
                "task_id": "physician_review",
                "manifest_id": "negative-manifest",
                "action_payload": tampered_payload,
            },
        },
    )
    approval_store.create_request(
        ApprovalRequest(
            approval_token=tampered_token,
            run_id=tampered_run_id,
            status="APPROVED",
            checkpoint_id="chk_tampered",
            manifest_id="negative-manifest",
            metadata={"task_id": "physician_review"},
            action_payload=action_payload,
            outbound_payload_hash=authoritative_canonical_hash,
        )
    )
    with pytest.raises(PermissionError, match="ApprovalActionPayloadMismatch"):
        backend.resume(tampered_run_id, resumption_token=tampered_token, background=False)


# ---------------------------------------------------------------------------
# P0-5: Scenario-Declared HITL Governance Gate
# ---------------------------------------------------------------------------


def test_node_ir_compilation_detects_manual_approval():
    raw_node_1 = {
        "id": "node_audit",
        "name": "Audit Transfer",
        "interaction_mode": "Manual_Approval",
    }
    node_ir_1 = NodeIR(node_id="node_audit", definition=raw_node_1)
    assert node_ir_1.has_hitl_gate is True
    assert node_ir_1.hitl_gate_timing == "before"

    raw_node_2 = {
        "id": "node_post_check",
        "hitl_gate": {"timing": "after", "role": "compliance"},
    }
    node_ir_2 = NodeIR(node_id="node_post_check", definition=raw_node_2)
    assert node_ir_2.has_hitl_gate is True
    assert node_ir_2.hitl_gate_timing == "after"

    raw_node_3 = {
        "id": "node_standard",
        "tool": "noop",
    }
    node_ir_3 = NodeIR(node_id="node_standard", definition=raw_node_3)
    assert node_ir_3.has_hitl_gate is False


@pytest.mark.asyncio
async def test_session_enforces_scenario_declared_manual_approval_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # A scenario-declared gate is durable without a CLI-only override, even
    # under pytest where the in-memory approval test double is enabled.
    monkeypatch.delenv("AGENTV_CLI_HITL_SUSPEND", raising=False)
    run_id = "run-p0-5-gate"
    runs_dir = tmp_path / "runs"
    vault_dir = runs_dir / run_id
    vault_dir.mkdir(parents=True, exist_ok=True)
    store = LocalFileRunStore(runs_dir)
    transition_run_lifecycle(run_id, RunLifecycleState.OPEN, run_store=store)

    scenario = {
        "id": "scen_gate_test",
        "metadata": {"org_id": "org_regulatory"},
        "workflow": [
            {
                "id": "wire_transfer",
                "name": "Execute High Value Wire",
                "interaction_mode": "Manual_Approval",
                "tool": "wire",
                "success_criteria": [{"type": "string_match", "value": "Done"}],
            }
        ],
    }

    session = SessionManager(
        run_id=run_id,
        scenario=scenario,
        workspace_root=runs_dir,
        run_store=LocalFileRunStore(runs_dir),
        artifact_store=LocalFileArtifactStore(tmp_path / "artifacts"),
    )

    # Node has interaction_mode: Manual_Approval
    node = scenario["workflow"][0]
    assert session._should_enforce_hitl_gate(node, timing="before") is True

    # Execution of tasks must suspend before the agent completes
    with pytest.raises(RunSuspendedForApproval) as exc_info:
        await session.execute_tasks(attempt_number=1)

    err = exc_info.value
    assert err.run_id == run_id
    assert err.task_id == "wire_transfer"
    assert "Manual approval required" in err.prompt


def test_session_checkpoint_manager_loading_and_listing(tmp_path: Path):
    db_file = str(tmp_path / "chk.db")
    store = SQLiteCheckpointStore(db_path=db_file)
    mgr = SessionCheckpointManager(run_id="run-mgr-chk", store=store)

    uri_1 = mgr.create_checkpoint({"step": 1}, metadata={"turn": 1})
    _ = mgr.create_checkpoint({"step": 2}, metadata={"turn": 2})

    latest = mgr.load_latest_checkpoint()
    assert latest is not None
    assert latest["step"] == 2

    # Load by direct ID
    first_by_id = mgr.load_checkpoint("chk_0001")
    assert first_by_id is not None
    assert first_by_id["step"] == 1

    # Load by URI
    first_by_uri = mgr.load_checkpoint(uri_1)
    assert first_by_uri is not None
    assert first_by_uri["step"] == 1

    # Load by non-string checkpoint identifier
    assert mgr.load_checkpoint(99999) is None

    checkpoints = mgr.list_checkpoints()
    assert len(checkpoints) == 2

    # Verify default store instantiation
    default_mgr = SessionCheckpointManager(run_id="run-default-store", store=None)
    assert default_mgr.store is not None


def test_sqlite_checkpoint_store_preserves_opaque_state_and_metadata(tmp_path: Path):
    """Durable checkpoint JSON must retain the `default=str` serialization boundary."""
    store = SQLiteCheckpointStore(db_path=str(tmp_path / "opaque-checkpoints.db"))
    opaque_state = object()
    opaque_metadata = object()

    store.save(
        "run-opaque-checkpoint",
        "chk-opaque",
        {"opaque": opaque_state},
        metadata={"opaque": opaque_metadata},
    )

    loaded = store.load("run-opaque-checkpoint", "chk-opaque")
    listed = store.list_checkpoints("run-opaque-checkpoint")

    assert loaded == {"opaque": str(opaque_state)}
    assert listed[0]["metadata"] == {"opaque": str(opaque_metadata)}


def test_sqlite_checkpoint_store_serializes_non_json_runtime_state(tmp_path: Path):
    """Checkpoint persistence must retain durable state when a value needs string fallback."""
    store = SQLiteCheckpointStore(db_path=str(tmp_path / "checkpoint-serialization.db"))
    marker = object()

    store.save(
        "run-serialization",
        "checkpoint-1",
        {"runtime_marker": marker},
        metadata={"metadata_marker": marker},
    )

    restored = store.load("run-serialization", "checkpoint-1")
    assert restored == {"runtime_marker": str(marker)}
    assert store.list_checkpoints("run-serialization")[0]["metadata"] == {
        "metadata_marker": str(marker)
    }


def test_sqlite_checkpoint_store_load_normalizes_durable_uri(tmp_path: Path):
    store = SQLiteCheckpointStore(db_path=str(tmp_path / "checkpoint-uri.db"))
    uri = store.save("run-uri", "checkpoint-1", {"turn": 1})

    assert store.load("run-uri", uri) == {"turn": 1}
    assert store.load("run-uri", "prefix#checkpoint-1") is None


def test_sqlite_checkpoint_store_load_normalizes_numeric_checkpoint_identifier(tmp_path: Path):
    store = SQLiteCheckpointStore(db_path=str(tmp_path / "checkpoint-numeric.db"))
    store.save("run-numeric", "42", {"turn": 42})

    assert store.load("run-numeric", 42) == {"turn": 42}


def test_run_lifecycle_edge_branches(tmp_path: Path):
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    store = LocalFileRunStore(runs_dir)

    # Empty / unknown run_id rollback returns OPEN
    assert rollback_run_lifecycle_to_open("", run_store=store) == RunLifecycleState.OPEN
    assert rollback_run_lifecycle_to_open("unknown", run_store=store) == RunLifecycleState.OPEN

    # Rollback on sealed run raises ValueError
    run_id = "run-sealed-edge"
    vault_dir = runs_dir / run_id
    vault_dir.mkdir(parents=True, exist_ok=True)
    transition_run_lifecycle(run_id, RunLifecycleState.OPEN, run_store=store)
    transition_run_lifecycle(run_id, RunLifecycleState.FINALIZING, run_store=store)
    transition_run_lifecycle(run_id, RunLifecycleState.SEALED, run_store=store)

    with pytest.raises(ValueError, match="Cannot rollback lifecycle for SEALED run"):
        rollback_run_lifecycle_to_open(run_id, run_store=store)

    # Rollback on finalizing run resets to OPEN
    run_fin = "run-fin-edge"
    vault_fin = runs_dir / run_fin
    vault_fin.mkdir(parents=True, exist_ok=True)
    transition_run_lifecycle(run_fin, RunLifecycleState.OPEN, run_store=store)
    transition_run_lifecycle(run_fin, RunLifecycleState.FINALIZING, run_store=store)
    assert rollback_run_lifecycle_to_open(run_fin, run_store=store) == RunLifecycleState.OPEN

    # A provider rejection must not be reported as a successful rollback.
    transition_run_lifecycle(run_fin, RunLifecycleState.FINALIZING, run_store=store)
    with patch.object(store, "update_run_status", return_value=False) as update_status:
        with pytest.raises(RuntimeError, match="rejected lifecycle rollback"):
            rollback_run_lifecycle_to_open(run_fin, run_store=store)
    update_status.assert_called_once_with(run_fin, RunLifecycleState.OPEN.value, context=None)
    assert get_run_lifecycle_state(run_fin, run_store=store) == RunLifecycleState.FINALIZING

    # transition_run_lifecycle re-raises OSError on marker write failure
    with patch.object(Path, "replace", side_effect=OSError("Write disk full")):
        with pytest.raises(OSError, match="Write disk full"):
            transition_run_lifecycle("run-disk-err", RunLifecycleState.OPEN, run_store=store)

    # can_write_trace with UNKNOWN state returns False
    with patch(
        "eval_runner.run_lifecycle.get_run_lifecycle_state",
        return_value=RunLifecycleState.UNKNOWN,
    ):
        allowed, reason = can_write_trace("run-unknown", run_store=store)
        assert allowed is False
        assert "UNKNOWN" in reason

    # assert_can_write_trace on PAUSED_FOR_APPROVAL raises TraceClosedError
    run_paused = "run-assert-paused"
    vault_paused = runs_dir / run_paused
    vault_paused.mkdir(parents=True, exist_ok=True)
    transition_run_lifecycle(run_paused, RunLifecycleState.OPEN, run_store=store)
    transition_run_lifecycle(run_paused, RunLifecycleState.PAUSED_FOR_APPROVAL, run_store=store)
    with pytest.raises(TraceClosedError, match="PAUSED_FOR_APPROVAL"):
        assert_can_write_trace(run_paused, run_store=store)


def test_flight_recorder_resumption_failure_branches(tmp_path: Path):
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    store = LocalFileRunStore(runs_dir)
    run_id = "run-fr-fail-closed"
    vault_dir = runs_dir / run_id
    vault_dir.mkdir(parents=True, exist_ok=True)

    # Sealed run rejection on resumption
    transition_run_lifecycle(run_id, RunLifecycleState.OPEN, run_store=store)
    transition_run_lifecycle(run_id, RunLifecycleState.FINALIZING, run_store=store)
    transition_run_lifecycle(run_id, RunLifecycleState.SEALED, run_store=store)

    recorder = FlightRecorder(run_store=store)
    recorder.bind_run_provider(run_id, store)
    with pytest.raises(RuntimeError, match="ResumptionError"):
        recorder.handle_event(
            Event(
                CoreEvents.RUN_START,
                {"run_id": run_id, "scenario": "scen_test", "is_resume": True},
            )
        )

    # Monotonic scan resilience over corrupt trace lines
    run_corrupt = "run-fr-corrupt"
    vault_corrupt = runs_dir / run_corrupt
    vault_corrupt.mkdir(parents=True, exist_ok=True)
    transition_run_lifecycle(run_corrupt, RunLifecycleState.OPEN, run_store=store)
    trace_file = vault_corrupt / "run.jsonl"
    trace_file.write_text('{"_seq": 5}\n{bad_json\n{"_seq": 12}\n', encoding="utf-8")

    recorder2 = FlightRecorder(run_store=store)
    recorder2.bind_run_provider(run_corrupt, store)
    with pytest.raises(TraceCorruptionError, match="MalformedTraceRecord"):
        recorder2.handle_event(
            Event(
                CoreEvents.RUN_START,
                {"run_id": run_corrupt, "scenario": "scen_test", "is_resume": True},
            )
        )


@pytest.mark.asyncio
async def test_evaluation_handler_catches_run_suspended_for_approval(capsys):
    args = argparse.Namespace(
        scenario="scen_dummy",
        agent=None,
        protocol="in_process",
        k=1,
        mode=None,
        resumption_token=None,
        run_id=None,
    )
    susp_exc = RunSuspendedForApproval(
        run_id="run-cli-susp-01",
        task_id="wire",
        approval_token="tok-cli-susp-abc",
    )
    with (
        patch(
            "eval_runner.handlers.evaluation.loader.load_scenario",
            return_value={
                "id": "scen_dummy",
                "workflow": {
                    "nodes": [
                        {
                            "id": "n1",
                            "task_description": "Wire",
                            "expected_outcome": [{"target": "message", "expected": "complete"}],
                        }
                    ]
                },
            },
        ),
        patch("eval_runner.runtime_services.resolve_execution_backend") as resolve_backend,
    ):
        resolve_backend.return_value.submit.side_effect = susp_exc
        rc = await handle_run(args)
        assert rc == 0

    captured = capsys.readouterr()
    assert "[HITL PAUSE]" in captured.out
    assert "tok-cli-susp-abc" in captured.out
    assert "agentv hitl-resume" in captured.out


@pytest.mark.asyncio
async def test_runner_catches_suspension_and_marks_lifecycle(tmp_path: Path):
    run_id = "run-runner-susp-catch"
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    store = LocalFileRunStore(runs_dir)

    scenario = {
        "id": "scen_susp",
        "workflow": [{"id": "task_1", "tool": "noop"}],
    }
    runner = DefaultRunner(run_store=store)

    susp_exc = RunSuspendedForApproval(
        run_id=run_id,
        task_id="task_1",
        approval_token="tok-runner-susp-001",
    )

    with patch("eval_runner.session.SessionManager.execute_tasks", side_effect=susp_exc):
        with pytest.raises(RunSuspendedForApproval) as exc_info:
            await runner.run(scenario=scenario, run_id=run_id)

    assert exc_info.value.approval_token == "tok-runner-susp-001"
    assert get_run_lifecycle_state(run_id, run_store=store) == RunLifecycleState.PAUSED_FOR_APPROVAL


@pytest.mark.asyncio
async def test_session_hitl_resumption_and_gate_branches(tmp_path: Path):
    run_id = "run-session-branches"
    runs_dir = tmp_path / "runs"
    vault_dir = runs_dir / run_id
    vault_dir.mkdir(parents=True, exist_ok=True)
    store = LocalFileRunStore(runs_dir)
    transition_run_lifecycle(run_id, RunLifecycleState.OPEN, run_store=store)

    scenario = {
        "id": "scen_branches",
        "workflow": [
            {
                "id": "node_before",
                "interaction_mode": "Manual_Approval",
                "tool": "wire",
            },
            {
                "id": "node_after",
                "hitl_gate": {"timing": "after"},
                "tool": "wire",
            },
            {
                "id": "node_regular",
                "tool": "read",
            },
        ],
    }

    session = SessionManager(
        run_id=run_id,
        scenario=scenario,
        workspace_root=runs_dir,
        run_store=LocalFileRunStore(runs_dir),
        artifact_store=LocalFileArtifactStore(tmp_path / "artifacts"),
    )

    node_before = scenario["workflow"][0]
    node_after = scenario["workflow"][1]
    node_regular = scenario["workflow"][2]

    # Gate timing checks
    assert session._should_enforce_hitl_gate(node_before, timing="before") is True
    assert session._should_enforce_hitl_gate(node_before, timing="after") is False
    assert session._should_enforce_hitl_gate(node_after, timing="before") is False
    assert session._should_enforce_hitl_gate(node_after, timing="after") is True
    assert session._should_enforce_hitl_gate(node_regular, timing="before") is False

    # Mark pre-approved gate
    session._mark_gate_approved("node_before")
    assert session._should_enforce_hitl_gate(node_before, timing="before") is False

    # Resumption token with approved request
    approval_store = FileApprovalStore(base_dir=tmp_path / ".agentv" / "approvals")
    token = "tok-branch-appr"
    approval_store.create_request(
        ApprovalRequest(
            approval_token=token,
            run_id=run_id,
            turn_index=1,
            outbound_payload_hash="sha256:abc",
            status="APPROVED",
            decision_reason="Authorized by compliance officer",
            metadata={"task_id": "node_after"},
        )
    )

    session.resumption_token = token
    with patch(
        "eval_runner.reference.approval_store.get_default_approval_store",
        return_value=approval_store,
    ):
        from eval_runner.approval_validation import ApprovalValidationError

        with pytest.raises(ApprovalValidationError, match="InvocationAuthorizationRequired"):
            session._should_enforce_hitl_gate(node_after, timing="after")
        with pytest.raises(ApprovalValidationError, match="InvocationAuthorizationRequired"):
            await session._handle_hitl(
                turn=1,
                agent_response={"action": "hitl_pause"},
                history=[],
                actions={},
                turn_ctx=TurnContext(
                    task_id="node_after", turn_number=1, current_message="req", history=()
                ),
            )


def test_save_and_restore_from_checkpoint_contract(tmp_path: Path):
    run_id = "run-checkpoint-contract"
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    store = LocalFileRunStore(runs_dir)
    scenario = {"id": "scen_chk_contract", "workflow": []}
    session = SessionManager(
        run_id=run_id,
        scenario=scenario,
        workspace_root=runs_dir,
        run_store=store,
    )
    session.turn_number = 4
    tool_state = {
        "executed_count": 1,
        "tool_names": ["wire"],
        "executed_tools": [{"tool_name": "wire", "status": "success", "result": {"ok": True}}],
    }
    if hasattr(session, "tool_execution_coordinator") and session.tool_execution_coordinator:
        session.tool_execution_coordinator.restore(tool_state)

    chk_id = session.save_checkpoint(metadata={"reason": "test"})
    assert chk_id is not None

    session_restore = SessionManager(
        run_id=run_id,
        scenario=scenario,
        workspace_root=runs_dir,
        run_store=store,
    )
    assert session_restore.turn_number == 0

    restored = session_restore.restore_from_checkpoint()
    assert restored is True
    assert session_restore.turn_number == 4
    if (
        hasattr(session_restore, "tool_execution_coordinator")
        and session_restore.tool_execution_coordinator
    ):
        assert session_restore.tool_execution_coordinator.executed_tools == [
            {"tool_name": "wire", "status": "success", "result": {"ok": True}}
        ]

    # Explicit checkpoint dictionary restoration
    custom_tool_state = {
        "executed_count": 1,
        "tool_names": ["custom"],
        "executed_tools": [{"tool_name": "custom", "status": "restored"}],
    }
    restored_dict = session_restore.restore_from_checkpoint(
        checkpoint_data={
            "turn": 7,
            "tool_state": custom_tool_state,
            "completed_execution_results": {},
        }
    )
    assert restored_dict is True
    assert session_restore.turn_number == 7
    if (
        hasattr(session_restore, "tool_execution_coordinator")
        and session_restore.tool_execution_coordinator
    ):
        assert session_restore.tool_execution_coordinator.executed_tools == [
            {"tool_name": "custom", "status": "restored"}
        ]

    from eval_runner.execution_ir import ExecutionIdentity

    valid_scenario_hash = ExecutionIdentity.scenario_version_hash(
        session_restore._scenario_contract
    )

    # Scope mismatch: mismatched scenario_version_id with matching evaluation_run_id
    with pytest.raises(ValueError, match="CheckpointExecutionScopeMismatch"):
        session_restore.restore_from_checkpoint(
            checkpoint_data={
                "attempt_id": "att-1",
                "evaluation_run_id": run_id,
                "scenario_version_id": "mismatched_scenario_hash",
            }
        )

    # Test restoration when turn_state_manager is None
    session_restore.turn_state_manager = None
    session_restore.restore_from_checkpoint(
        checkpoint_data={
            "attempt_id": "att-1",
            "evaluation_run_id": run_id,
            "scenario_version_id": valid_scenario_hash,
            "turn": 7,
        }
    )
    assert session_restore.turn_number == 7

    # Test restoration when tool_execution_coordinator is None
    session_restore.tool_execution_coordinator = None
    session_restore.restore_from_checkpoint(
        checkpoint_data={
            "attempt_id": "att-1",
            "evaluation_run_id": run_id,
            "scenario_version_id": valid_scenario_hash,
            "tool_state": {"executed_tools": [{"tool_name": "x"}]},
        }
    )
    assert session_restore.tool_execution_coordinator is None
