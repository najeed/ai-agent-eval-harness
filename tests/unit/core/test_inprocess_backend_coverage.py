"""Unit tests for eval_runner.reference.inprocess_backend edge and branch coverage."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agentv_runtime.interfaces import ApprovalRequest
from eval_runner import runner
from eval_runner.reference.approval_store import FileApprovalStore
from eval_runner.reference.inprocess_backend import InProcessExecutionBackend
from eval_runner.run_lifecycle import RunSuspendedForApproval


class _InMemoryCheckpointStore:
    def __init__(self, initial=None):
        self._data = dict(initial or {})

    def load(self, run_id: str):
        return self._data.get(run_id)

    def save(self, run_id: str, checkpoint_id: str, payload: dict):
        self._data[run_id] = payload


def test_resolve_terminal_status_and_update_durable_status_branches():
    backend = InProcessExecutionBackend(checkpoint_store=_InMemoryCheckpointStore())
    assert (
        backend._terminal_status(SimpleNamespace(metadata={"outcome": "pass"}), False)
        == "COMPLETED"
    )
    assert (
        backend._terminal_status(SimpleNamespace(metadata={"outcome": "fail"}), False) == "FAILED"
    )
    assert (
        backend._terminal_status(SimpleNamespace(metadata={"outcome": "other"}), False)
        == "COMPLETED"
    )
    assert backend._terminal_status({"status": "FAILED"}, False) == "FAILED"
    assert backend._terminal_status({"status": "OK", "passed": False}, False) == "FAILED"
    assert backend._terminal_status({"status": "OK", "passed": True}, False) == "COMPLETED"
    assert (
        backend._terminal_status(SimpleNamespace(successful_attempts=1, total_attempts=2), False)
        == "FAILED"
    )

    # Provider missing update_run_status -> early return
    backend._run_providers["r-nop"] = (object(), None)
    backend._update_durable_status("r-nop", "COMPLETED")

    # Provider rejects status update (False) and raises Exception
    reject_store = MagicMock()
    reject_store.update_run_status.return_value = False
    backend._run_providers["r-rej"] = (reject_store, None)
    backend._update_durable_status("r-rej", "COMPLETED")

    err_store = MagicMock()
    err_store.update_run_status.side_effect = RuntimeError("db error")
    backend._run_providers["r-err"] = (err_store, None)
    backend._update_durable_status("r-err", "COMPLETED")


def test_submit_dependency_overrides_affinity_scope_and_error_branches(monkeypatch):
    chk = _InMemoryCheckpointStore()
    store1 = MagicMock()
    store1.get_submission.return_value = {"state": "RUNNING", "context": None}
    store1.transition_submission.side_effect = lambda run_id, expected, target, **kw: {
        "state": target
    }
    store1.get_manifest.return_value = {}
    store2 = MagicMock()

    backend = InProcessExecutionBackend(checkpoint_store=chk, run_store=store1)

    async def ok_runner(*args, **kwargs):
        return SimpleNamespace(
            successful_attempts=1, total_attempts=1, metadata={"outcome": "pass"}
        )

    monkeypatch.setattr(runner, "run_scenario_async", ok_runner)

    # Pass checkpoint_store override on first submit and bind context
    res = backend.submit(
        "r-bind",
        {"id": "s1"},
        background=False,
        checkpoint_store=chk,
        context={"tenant_id": "t1"},
    )
    assert res.successful_attempts == 1

    # Different run_store for bound run -> RunStorageProviderAffinityViolation
    with pytest.raises(RuntimeError, match="RunStorageProviderAffinityViolation"):
        backend.submit("r-bind", {"id": "s1"}, background=False, run_store=store2)

    # Different context for bound run -> PermissionError
    with pytest.raises(PermissionError, match="Execution scope"):
        backend.submit(
            "r-bind",
            {"id": "s1"},
            background=False,
            run_store=store1,
            context={"tenant_id": "other"},
        )

    # CancelledError when submission is None -> branch 377->381
    async def cancel_runner(*args, **kwargs):
        raise asyncio.CancelledError()

    store1.get_submission.return_value = None
    monkeypatch.setattr(runner, "run_scenario_async", cancel_runner)
    with pytest.raises(asyncio.CancelledError):
        backend.submit("r-cancel", {"id": "s1"}, background=False)

    # RunSuspendedForApproval when transition_submission raises -> logged cleanly
    async def susp_runner(*args, **kwargs):
        raise RunSuspendedForApproval(
            run_id="r-susp-err",
            task_id="t1",
            approval_token="tok1",
            checkpoint_id="chk1",
        )

    store1.get_submission.return_value = {"state": "RUNNING", "context": None}
    store1.transition_submission.side_effect = RuntimeError("transition failed")
    monkeypatch.setattr(runner, "run_scenario_async", susp_runner)
    susp_res = backend.submit("r-susp-err", {"id": "s1"}, background=False)
    assert susp_res["status"] == "PAUSED_FOR_APPROVAL"

    # Execution failure when run_store has no save_run_manifest (441->447)
    async def fail_runner(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(runner, "run_scenario_async", fail_runner)
    no_save_store = SimpleNamespace(
        get_submission=lambda *a, **kw: None,
        get_manifest=lambda *a, **kw: {},
        update_run_status=lambda *a, **kw: True,
    )
    with pytest.raises(RuntimeError, match="boom"):
        backend.submit("r-fail-nosave", {"id": "s1"}, background=False, run_store=no_save_store)

    # Execution failure when save_run_manifest raises -> logged cleanly and re-raised
    store1.save_run_manifest.side_effect = RuntimeError("manifest write fail")
    with pytest.raises(RuntimeError, match="boom"):
        backend.submit("r-fail-save", {"id": "s1"}, background=False)

    # cancel() when transition_submission raises -> logged cleanly and returns True
    backend._cancellation_events["r-cancel-err"] = MagicMock()
    backend._active_runs["r-cancel-err"] = {"status": "RUNNING"}
    backend._run_providers["r-cancel-err"] = (store1, None)
    assert backend.cancel("r-cancel-err", reason="stop") is True


def test_resume_provider_binding_state_guards_and_approval_errors(tmp_path, monkeypatch):
    chk = _InMemoryCheckpointStore(
        {
            "r-paused": {"status": "PAUSED", "scenario_data": {"id": "s1"}},
            "r-gate": {
                "status": "PAUSED_FOR_APPROVAL",
                "scenario_data": {"id": "s1"},
                "session_state": {
                    "approval_token": "tok-1",
                    "status": "PAUSED_FOR_APPROVAL",
                    "metadata": {"execution_mode": "live"},
                },
            },
        }
    )
    store1 = MagicMock()
    store1.get_run.return_value = None
    store1.get_lifecycle.return_value = "PAUSED"
    store1.get_manifest.return_value = {}
    store2 = MagicMock()

    backend = InProcessExecutionBackend(checkpoint_store=chk, run_store=store1)
    backend._run_providers["r-bound"] = (store1, {"tenant_id": "t1"})

    # Provider / context mismatches
    with pytest.raises(PermissionError, match="Run storage provider"):
        backend.resume("r-bound", run_store=store2)
    with pytest.raises(PermissionError, match="Execution scope"):
        backend.resume("r-bound", context={"tenant_id": "other"})
    with pytest.raises(PermissionError, match="not available in the execution scope"):
        backend.resume("r-bound", context={"tenant_id": "t1"})

    # Provider get_lifecycle raises -> RuntimeError
    store1.get_lifecycle.side_effect = RuntimeError("lifecycle down")
    with pytest.raises(RuntimeError, match="authoritative provider lifecycle query failed"):
        backend.resume("r-paused")
    store1.get_lifecycle.side_effect = None

    # Invalid in-memory state
    backend._active_runs["r-bad-mem"] = {"status": "GARBAGE"}
    store1.get_lifecycle.return_value = "PAUSED"
    with pytest.raises(RuntimeError, match="invalid state 'GARBAGE'"):
        backend.resume("r-bad-mem")

    # Approval-gated without get_lifecycle capability
    no_lc_store = SimpleNamespace(get_manifest=lambda *a, **kw: {})
    with pytest.raises(RuntimeError, match="provider lifecycle capability required"):
        backend.resume("r-gate", resumption_token="tok-1", run_store=no_lc_store)

    # Invalid provider lifecycle state (not in valid/terminal/approval/paused)
    store1.get_lifecycle.return_value = "CORRUPT_STATE"
    with pytest.raises(RuntimeError, match="invalid state 'CORRUPT_STATE'"):
        backend.resume("r-paused")

    # requires_approval with missing checkpoint
    backend._active_runs["r-nochk"] = {"status": "PAUSED_FOR_APPROVAL"}
    store1.get_lifecycle.return_value = "PAUSED_FOR_APPROVAL"
    with pytest.raises(PermissionError, match="ApprovalCheckpointRequired"):
        backend.resume("r-nochk", resumption_token="tok-x")

    # ApprovalDecisionMismatch + _runner_callable blocked on approval-gated resume
    approval_store = FileApprovalStore(base_dir=tmp_path / "approvals")
    approval_store.create_request(
        ApprovalRequest(
            approval_token="tok-1",
            run_id="r-gate",
            turn_index=1,
            outbound_payload_hash="sha3_256:" + "0" * 64,
            status="APPROVED",
            scope={"tenant_id": "t1"},
        )
    )
    backend_app = InProcessExecutionBackend(
        checkpoint_store=chk, approval_store=approval_store, run_store=store1
    )
    backend_app._run_providers["r-gate"] = (store1, {"tenant_id": "t1"})
    store1.get_run.return_value = {"run_id": "r-gate"}

    # Missing resumption_token when approval-gated (676)
    with pytest.raises(PermissionError, match="requires a token"):
        backend_app.resume("r-gate", context={"tenant_id": "t1"})

    # ApprovalDecisionMismatch (697)
    with pytest.raises(PermissionError, match="ApprovalDecisionMismatch"):
        backend_app.resume(
            "r-gate",
            resumption_token="tok-1",
            context={"tenant_id": "t1"},
            metadata={"resumption_decision": "REJECTED"},
        )

    # _runner_callable blocked on approval-gated resume (line 700)
    backend_callable = InProcessExecutionBackend(
        runner=lambda *a, **kw: None,
        checkpoint_store=chk,
        approval_store=approval_store,
        run_store=store1,
    )
    backend_callable._runner_callable = True
    with monkeypatch.context() as mp:
        mp.setattr("eval_runner.approval_validation._validate_resume_bindings", lambda **kw: None)
        with pytest.raises(PermissionError, match="validating Runtime runner"):
            backend_callable.resume(
                "r-gate",
                resumption_token="tok-1",
                context={"tenant_id": "t1"},
            )


def test_resume_recovery_active_fallback_and_provider_none(tmp_path, monkeypatch):
    chk = _InMemoryCheckpointStore({"r-mode": {"status": "PAUSED", "scenario_data": {"id": "s1"}}})
    store1 = MagicMock()
    store1.get_lifecycle.return_value = "FAILED"
    store1.get_run.return_value = {"run_id": "r-mode"}
    store1.get_manifest.return_value = {
        "execution_manifest": {"runtime_config": {"execution_mode": "live"}}
    }
    store1.update_run_status.return_value = False

    # Provider unavailable on approval-gated resume (613->633) & missing scenario_data (759)
    approval_store = FileApprovalStore(base_dir=tmp_path / "approvals_none")
    chk_empty = _InMemoryCheckpointStore(
        {
            "r-gate": {
                "status": "PAUSED_FOR_APPROVAL",
                "session_state": {"approval_token": "tok-1"},
            },
            "r-noscen": {"status": "PAUSED"},
        }
    )
    backend_no_store = InProcessExecutionBackend(
        checkpoint_store=chk_empty, approval_store=approval_store, run_store=None
    )
    with pytest.raises(PermissionError):
        backend_no_store.resume("r-gate", resumption_token="tok-1")

    backend_noscen = InProcessExecutionBackend(checkpoint_store=chk_empty, run_store=store1)
    store1.get_lifecycle.return_value = "PAUSED"
    # force_recovery=True + PAUSED lifecycle + approval_token in checkpoint +
    # resumption_token=None -> PermissionError
    with pytest.raises(PermissionError, match="requires a token"):
        backend_noscen.resume("r-gate", force_recovery=True, resumption_token=None)
    with pytest.raises(RuntimeError, match="checkpoint does not contain required scenario state"):
        backend_noscen.resume("r-noscen")

    # Provider unavailable on non-approval resume
    backend_no_store2 = InProcessExecutionBackend(checkpoint_store=chk, run_store=None)
    with pytest.raises(RuntimeError, match="Provider ownership is unavailable"):
        backend_no_store2.resume("r-mode")

    # Provider-owned recovery without approval is rejected; unowned recovery checks provider
    backend = InProcessExecutionBackend(checkpoint_store=chk, run_store=store1)
    store1.get_submission.return_value = {"state": "PAUSED", "context": None}
    with pytest.raises(PermissionError, match="durable authorization boundary"):
        backend.resume("r-mode", force_recovery=True)
    store1.get_submission.return_value = None
    with pytest.raises(RuntimeError, match="RunStorageProvider rejected recovery"):
        backend.resume("r-mode", force_recovery=True)

    # No checkpoint + active run returns active_run entry
    backend._active_runs["r-active-only"] = {"status": "PAUSED", "scenario_data": {"id": "s"}}
    store1.get_lifecycle.return_value = "PAUSED"
    res_active = backend.resume("r-active-only")
    assert res_active["status"] == "RUNNING"

    # Resume with execution_mode in runtime_config + context propagation on fresh run_id
    chk._data["r-mode-ctx"] = {"status": "PAUSED", "scenario_data": {"id": "s1"}}
    store1.update_run_status.return_value = True
    monkeypatch.setattr(backend, "submit", lambda **kw: kw)
    res_submit = backend.resume(
        "r-mode-ctx",
        force_recovery=True,
        context={"tenant_id": "t1"},
    )
    assert res_submit["metadata"]["execution_mode"] == "live"
    assert res_submit["context"] == {"tenant_id": "t1"}
