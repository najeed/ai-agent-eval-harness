"""Persist complete approval/checkpoint bindings for Runtime resume tests."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace

from agentv_runtime.canonical import canonical_json_encode
from agentv_runtime.interfaces import ApprovalRequest
from eval_runner.approval_validation import authorize_resume_invocation
from eval_runner.reference.approval_store import FileApprovalStore
from eval_runner.reference.sqlite_checkpoint import SQLiteCheckpointStore


def bound_resume(
    root,
    *,
    run_id,
    token="approved-token",
    task="gate",
    manifest="manifest",
    scenario_hash=None,
    scope=None,
    payload=None,
    state=None,
    status="APPROVED",
    pause_start_ts=None,
    digest=None,
    **request_options,
):
    root.mkdir(parents=True, exist_ok=True)
    approvals = FileApprovalStore(base_dir=root / "approvals")
    checkpoints = SQLiteCheckpointStore(db_path=str(root / "checkpoints.db"))
    payload = {} if payload is None else payload
    checkpoint = {
        "evaluation_run_id": run_id,
        "approval_token": token,
        "task_id": task,
        "manifest_id": manifest,
        "action_payload": payload,
        "composition_state": {"version": 1, "attempt_number": 1, "branch_id": "root"},
        "pause_start_ts": pause_start_ts,
        **(state or {}),
    }
    if scope is not None:
        checkpoint.update(scope=dict(scope.tags), scope_digest=scope.digest)
    if scenario_hash is not None:
        checkpoint["scenario_version_id"] = scenario_hash
    checkpoints.save(run_id, "checkpoint", checkpoint)
    request_options.setdefault("decided_by", "synthetic-reviewer" if status != "PENDING" else None)
    request = ApprovalRequest(
        approval_token=token,
        run_id=run_id,
        checkpoint_id="checkpoint",
        manifest_id=manifest,
        status=status,
        scope=scope.tags if scope else None,
        outbound_payload_hash=digest
        or "sha3_256:" + hashlib.sha3_256(canonical_json_encode(payload)).hexdigest(),
        action_payload=payload,
        metadata={"task_id": task, "pause_start_ts": pause_start_ts},
        **request_options,
    )
    approvals.create_request(request)
    return SimpleNamespace(
        approvals=approvals, checkpoints=checkpoints, state=checkpoint, request=request, scope=scope
    )


def authorize_session(session, root, *, task, **request_options):
    binding = bound_resume(
        root,
        run_id=session.run_id,
        task=task,
        scope=session.approval_manager.scope,
        **request_options,
    )
    from eval_runner.session_components.approval_manager import SessionApprovalManager

    session.approval_manager = SessionApprovalManager(
        session.run_id,
        approval_store=binding.approvals,
        scope=binding.scope,
        run_store=getattr(session, "run_store", None),
    )
    session.resumption_token = binding.request.approval_token
    session.resumption_checkpoint = binding.state
    session.attempt_number = 1
    session.branch_id = "root"
    session._resume_authorization = authorize_resume_invocation(
        approval_store=binding.approvals,
        checkpoint_store=binding.checkpoints,
        run_id=session.run_id,
        token=session.resumption_token,
        checkpoint=binding.state,
        scope=binding.scope,
    )
    return binding
