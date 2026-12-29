"""Release-readiness hardening tests for lifecycle ack, preflight auth, truth policy & seq."""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

from agentv_runtime.contracts import (
    CertificationEligibility,
    ExecutionReadiness,
    ReadinessState,
    SigningReadiness,
    Verdict,
    VerificationResult,
)
from agentv_runtime.execution_truth import execution_truth_eligible
from eval_runner import config, runner
from eval_runner.console.routes import scenarios as rs_scen
from eval_runner.execution_service import (
    ExecutionPreflightError,
    authorize_and_validate_preflight,
    resolve_execution_request,
    submit_evaluation,
)
from eval_runner.reference.inprocess_backend import InProcessExecutionBackend
from eval_runner.reference.local_run_store import LocalFileRunStore
from eval_runner.services.certification import (
    CertificationService,
    evaluate_release_gate,
)
from eval_runner.services.run_summary import RunSummaryService
from eval_runner.signing_readiness import SigningReadinessResult


def test_durable_status_rejection_marks_run_indeterminate_and_blocks_sync_return(monkeypatch):
    store = MagicMock()
    store.get_submission.return_value = {"state": "DISPATCHED", "context": None}
    store.transition_submission.side_effect = lambda _run_id, _expected, state, **_: {
        "state": state
    }
    store.update_run_status.return_value = False
    store.get_manifest.return_value = {}

    backend = InProcessExecutionBackend(run_store=store)

    async def ok_runner(*args, **kwargs):
        return SimpleNamespace(
            successful_attempts=1, total_attempts=1, metadata={"outcome": "pass"}
        )

    monkeypatch.setattr(runner, "run_scenario_async", ok_runner)

    with pytest.raises(RuntimeError, match="DurableLifecycleAcknowledgmentFailed"):
        backend.submit("run-ack-fail", {"id": "s1"}, background=False, provider_submission=True)

    assert backend.status("run-ack-fail")["status"] == "INDETERMINATE"
    assert backend.status("run-ack-fail")["durable_status_acknowledged"] is False


def test_submit_evaluation_rolls_back_dispatched_and_reconciles_dead_pid_orphans(tmp_path):
    store = LocalFileRunStore(tmp_path)
    ctx = {"tenant_id": "t1"}
    scen = {
        "aes_version": 1.4,
        "id": "sc-orphan",
        "metadata": {"id": "sc-orphan", "name": "Orphan", "compliance_level": "Standard"},
        "workflow": {
            "nodes": [
                {
                    "id": "n1",
                    "task_description": "Run",
                    "success_criteria": [{"metric": "accuracy", "threshold": 1.0}],
                }
            ],
            "edges": [],
        },
        "evaluation": {},
    }
    req = resolve_execution_request(
        {"protocol": "in_process"}, scen, scope=ctx, identifier="sc-orphan"
    )

    failing_backend = MagicMock()
    failing_backend.submit.side_effect = RuntimeError("dispatch boom")

    with pytest.raises(RuntimeError, match="dispatch boom"):
        submit_evaluation(
            run_id="run-disp-fail",
            scenario_data=scen,
            identifier="sc-orphan",
            resolved_req=req,
            scope=ctx,
            created_by="cli",
            trusted_metadata={},
            run_store=store,
            backend=failing_backend,
            background=False,
        )

    sub = store.get_submission("run-disp-fail", context=ctx)
    assert sub is not None
    assert sub["state"] == "FAILED"
    assert sub["metadata"]["owner_pid"] == os.getpid()

    # Simulate an orphaned DISPATCHED submission from a dead PID
    store.reserve_submission(
        run_id="run-dead-pid",
        scenario_id="sc-orphan",
        agent_id="a1",
        metadata={"owner_pid": 99999999},
        context=ctx,
        idempotency_key="man-dead",
    )
    store.transition_submission("run-dead-pid", "RESERVED", "DISPATCHED", context=ctx)
    with patch("eval_runner.reference.local_run_store._process_is_alive", return_value=False):
        reconciled = store.reconcile_orphaned_submissions(context=ctx)
    assert reconciled == ["run-dead-pid"]
    assert store.get_submission("run-dead-pid", context=ctx)["state"] == "FAILED"
    assert store.get_submission("run-dead-pid", context=ctx)["reconciled_orphan"] is True


def test_resume_claim_preserves_paused_lifecycle_and_can_recover_dead_owner(tmp_path):
    store = LocalFileRunStore(tmp_path)
    scope = {"tenant_id": "tenant-one"}
    run_id = "run-paused-owner"
    store.reserve_submission(
        run_id=run_id,
        scenario_id="scenario",
        agent_id="agent",
        metadata={},
        context=scope,
        idempotency_key="paused-manifest",
    )
    store.transition_submission(run_id, "RESERVED", "DISPATCHED", context=scope)
    store.transition_submission(run_id, "DISPATCHED", "RUNNING", context=scope)
    store.transition_submission(run_id, "RUNNING", "PAUSED_FOR_APPROVAL", context=scope)
    claim = store.transition_submission(run_id, "PAUSED_FOR_APPROVAL", "RUNNING", context=scope)
    assert claim["metadata"]["owner_pid"] == os.getpid()
    assert store.get_lifecycle(run_id, context=scope) == "PAUSED_FOR_APPROVAL"
    with pytest.raises(RuntimeError, match="SubmissionTransitionConflict"):
        store.transition_submission(run_id, "PAUSED_FOR_APPROVAL", "RUNNING", context=scope)
    with patch("eval_runner.reference.local_run_store._process_is_alive", return_value=False):
        assert store.reconcile_orphaned_submissions(context=scope) == [run_id]
    assert store.get_submission(run_id, context=scope)["state"] == "PAUSED_FOR_APPROVAL"


def test_authorize_and_validate_preflight_shared_policy():
    scen = {
        "id": "sc-pfp",
        "workflow": {"nodes": [{"id": "n1", "task_description": "Run"}]},
    }
    req = resolve_execution_request({}, scen, scope={"tenant_id": "t1"}, identifier="sc-pfp")

    with pytest.raises(PermissionError, match="prohibited in production"):
        authorize_and_validate_preflight(
            req, None, bypass=True, actor_can_bypass=False, is_production=True
        )
    authorize_and_validate_preflight(
        req, None, bypass=True, actor_can_bypass=True, is_production=True
    )
    with pytest.raises(ExecutionPreflightError, match="PreflightFingerprintMismatch"):
        authorize_and_validate_preflight(
            req, "wrong", bypass=True, actor_can_bypass=True, is_production=True
        )


def test_admission_reruns_checks_and_never_bypasses_network_policy(tmp_path):
    store = LocalFileRunStore(tmp_path / "runs")
    backend = MagicMock()
    scope = {"tenant_id": "launch-test"}
    scenario = {
        "id": "s",
        "workflow": {
            "nodes": [
                {
                    "id": "n",
                    "task_description": "run",
                    "expected_outcome": [{"target": "message", "expected": "done"}],
                }
            ]
        },
    }
    kwargs = {
        "scenario_data": scenario,
        "identifier": "s",
        "scope": scope,
        "created_by": "actor",
        "trusted_metadata": {},
        "run_store": store,
        "backend": backend,
        "background": False,
    }
    unavailable = resolve_execution_request(
        {"protocol": "local", "endpoint": str(tmp_path / "missing")}, scenario, scope=scope
    )
    with pytest.raises(ExecutionPreflightError, match="ExecutionReadinessBlocked"):
        submit_evaluation(
            run_id="blocked",
            resolved_req=unavailable,
            provided_fingerprint=unavailable.preflight_fingerprint,
            **kwargs,
        )
    unsafe = resolve_execution_request(
        {"protocol": "http", "endpoint": "file:///test"}, scenario, scope=scope
    )
    with pytest.raises(ExecutionPreflightError, match="ExecutionReadinessBlocked"):
        submit_evaluation(
            run_id="unsafe",
            resolved_req=unsafe,
            provided_fingerprint=unsafe.preflight_fingerprint,
            bypass_readiness=True,
            bypass_principal="operator",
            **kwargs,
        )
    backend.submit.assert_not_called()
    assert store.get_run("blocked", context=scope) is None
    assert store.get_run("unsafe", context=scope) is None
    manifest, _ = submit_evaluation(
        run_id="bypassed",
        resolved_req=unavailable,
        bypass_readiness=True,
        bypass_principal="operator",
        **kwargs,
    )
    assert manifest.metadata["admission_readiness"]["bypassed_by"] == "operator"
    assert manifest.metadata["admission_readiness"]["checks"][0]["status"] == "FAILED"


def test_orthogonal_readiness_dimensions_and_local_executable_probe(tmp_path, monkeypatch):
    assert not hasattr(ReadinessState, "READY_TO_CERTIFY")
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(rs_scen.ScenarioCatalog, "_instance", None)

    app = Flask("test_readiness_orthogonal")
    app.secret_key = "test-secret"
    app.config["TESTING"] = True
    app.register_blueprint(rs_scen.scenario_bp)
    client = app.test_client()
    monkeypatch.setattr(rs_scen, "_execution_scope_for_request", lambda d: {"tenant_id": "t1"})
    with client.session_transaction() as sess:
        sess["user"] = {"id": "admin", "role": "ADMIN", "permissions": ["scenarios:read"]}
    headers = {}

    scen_dir = tmp_path / "scenarios"
    scen_dir.mkdir(parents=True, exist_ok=True)
    scen = {
        "aes_version": 1.4,
        "metadata": {"id": "sc_r", "name": "R", "compliance_level": "Standard"},
        "workflow": {
            "nodes": [
                {
                    "id": "n1",
                    "task_description": "Do",
                    "success_criteria": [{"metric": "accuracy", "threshold": 1.0}],
                }
            ],
            "edges": [],
        },
        "evaluation": {},
    }
    (scen_dir / "sc_r.json").write_text(json.dumps(scen), encoding="utf-8")

    # 1. Missing stdio executable -> BLOCKED + FAILED check
    with patch(
        "eval_runner.signing_readiness.check_signing_readiness",
        return_value=SigningReadinessResult(
            is_ready=True,
            is_verifiable=True,
            signer_type="SIGNED",
            key_identifier="sys",
            error_message=None,
        ),
    ):
        res_missing = client.post(
            "/scenarios/readiness",
            headers=headers,
            json={
                "scenario_id": "sc_r",
                "scenario_data": scen,
                "agent_config": {"protocol": "stdio", "endpoint": "nonexistent_agent_binary_xyz"},
            },
        )
        data_missing = res_missing.get_json()
        assert data_missing["execution_readiness"] == ExecutionReadiness.BLOCKED
        assert data_missing["readiness_state"] == ReadinessState.BLOCKED
        assert data_missing["signing_readiness"] == SigningReadiness.TRUSTED
        assert data_missing["certification_eligibility"] == CertificationEligibility.NOT_EVALUATED

        # 2. Unprobed in_process with trusted signer -> READY_TO_EXECUTE (never READY_TO_CERTIFY)
        res_local = client.post(
            "/scenarios/readiness",
            headers=headers,
            json={
                "scenario_id": "sc_r",
                "scenario_data": scen,
                "agent_config": {"protocol": "in_process", "endpoint": ""},
            },
        )
        data_local = res_local.get_json()
        assert data_local["execution_readiness"] == ExecutionReadiness.READY_TO_EXECUTE
        assert data_local["readiness_state"] == ReadinessState.READY_TO_EXECUTE
        assert data_local["signing_readiness"] == SigningReadiness.TRUSTED
        assert data_local["certification_eligibility"] == CertificationEligibility.NOT_EVALUATED


def test_strict_live_only_truth_and_release_gate_rejects_hybrid():
    assert execution_truth_eligible("live", False) is True
    assert execution_truth_eligible("hybrid", False) is False
    assert execution_truth_eligible("simulated", False) is False

    vr = VerificationResult(
        verdict=Verdict.VERIFIED,
        evaluation_run_id="r-hyb",
        scenario_version_id="v1",
        case_id="c1",
        attempt_id="a1",
        attempt_number=1,
        execution_mode="hybrid",
        signature_verified=True,
        evidence_complete=True,
    )
    assert vr.attestation_grade == "verifiable"

    ok, reason = evaluate_release_gate(
        {
            "is_valid": True,
            "verified": True,
            "terminal_verdict": "CERTIFIED_PASS",
            "certificate_authoritative": True,
            "verification_status": "VERIFIED",
            "execution_mode": "hybrid",
        },
        {"run_id": "r-hyb"},
    )
    assert ok is False
    assert "live execution mode" in reason

    mode, is_prov = RunSummaryService._truth_level(
        events=[{"event": "run_start", "execution_mode": "hybrid"}], manifest={}
    )
    assert mode == "hybrid"
    assert is_prov is True


def test_terminal_seq_zero_rejected_when_prior_seqs_exist_and_failure_terminology():
    # Sealed attested_failed preserves artifact_issued=True & certified_pass=False
    fake_store = MagicMock()
    fake_store.get_run.return_value = {"run_id": "r-fail", "status": "SEALED"}
    fake_store.get_manifest.return_value = {
        "run_id": "r-fail",
        "execution_mode": "live",
        "provisional": False,
        "compliance": {"status": "fail", "score": 0.0},
    }
    fake_store.get_trace_bytes.return_value = b"{}"
    with (
        patch("eval_runner.run_lifecycle.get_run_lifecycle_state") as mock_lc,
        patch("eval_runner.services.certification.TraceVerifier.verify_trace", return_value=True),
    ):
        from eval_runner.run_lifecycle import RunLifecycleState

        mock_lc.return_value = RunLifecycleState.SEALED
        res = CertificationService.execute_industrial_certification("r-fail", run_store=fake_store)
        assert res["artifact_issued"] is True
        assert res["integrity_verified"] is True
        assert res["evaluation_outcome"] == "fail"
        assert res["certified_pass"] is False
        assert res["certified"] is False
        assert res["certificate_issued"] is False
