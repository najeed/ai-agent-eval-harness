"""
tests/unit/core/test_runner_coverage_booster.py

Comprehensive branch and statement coverage for edge cases in eval_runner/runner.py:
- Scoped configuration adoption lifecycle and error handling
- Provider submission validation and collision boundaries
- Resumption artifact validation, identity matching, and oracle inventory checks
- Signing backend resolution and signing failure manifest handling
- Evaluator verdict lattice branches in attempt success determination
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agentv_runtime.manifest import ExecutionManifest, compute_scenario_hash
from eval_runner.certification_lock import PerRunCertificationLock
from eval_runner.run_lifecycle import RunLifecycleState
from eval_runner.runner import DefaultRunner


@pytest.fixture(autouse=True)
def clean_certification_locks():
    with PerRunCertificationLock._meta_lock:
        PerRunCertificationLock._active_locks.clear()
        PerRunCertificationLock._depth.clear()
        PerRunCertificationLock._thread_locks.clear()
    with patch("eval_runner.events.EventEmitter.finalize_capture"):
        yield
    with PerRunCertificationLock._meta_lock:
        PerRunCertificationLock._active_locks.clear()
        PerRunCertificationLock._depth.clear()
        PerRunCertificationLock._thread_locks.clear()


# ---------------------------------------------------------------------------
# Attempt Success Determination Lattice Branches
# ---------------------------------------------------------------------------


def test_is_attempt_successful_node_verdict_reconciliation_fail():
    runner = DefaultRunner()
    res = [
        {"workflow_verdict": {"status": "workflow_completed"}},
        {
            "status": "COMPLETED",
            "node_verdict": {
                "policy": "allow",
                "parity": "pass",
                "reconciliation": "fail",
                "overall": "success",
            },
        },
    ]
    assert runner._is_attempt_successful(res) is False


def test_is_attempt_successful_node_verdict_reconciliation_invalid():
    runner = DefaultRunner()
    res = [
        {"workflow_verdict": {"status": "workflow_completed"}},
        {
            "status": "COMPLETED",
            "node_verdict": {
                "policy": "allow",
                "parity": "pass",
                "reconciliation": "invalid",
                "overall": "success",
            },
        },
    ]
    assert runner._is_attempt_successful(res) is False


def test_is_attempt_successful_state_reconciliation_mismatch():
    runner = DefaultRunner()
    res = [
        {"workflow_verdict": {"status": "workflow_completed"}},
        {
            "status": "COMPLETED",
            "reconciliation": {
                "expected_change_checks": True,
                "reconciled": False,
            },
        },
    ]
    assert runner._is_attempt_successful(res) is False


def test_is_attempt_successful_metrics_edge_branches():
    runner = DefaultRunner()

    # Non-dict item in metrics is skipped safely
    res_non_dict = [
        {"workflow_verdict": {"status": "workflow_completed"}},
        {
            "status": "COMPLETED",
            "metrics": ["invalid_metric_string", {"outcome": "PASS", "success": True}],
        },
    ]
    assert runner._is_attempt_successful(res_non_dict) is True

    # Evaluation invalid status
    res_eval_invalid = [
        {"workflow_verdict": {"status": "workflow_completed"}},
        {
            "status": "COMPLETED",
            "metrics": [{"status": "EVALUATION_INVALID", "requiredness": "REQUIRED"}],
        },
    ]
    assert runner._is_attempt_successful(res_eval_invalid) is False

    # Metric marked as invalid
    res_invalid_flag = [
        {"workflow_verdict": {"status": "workflow_completed"}},
        {
            "status": "COMPLETED",
            "metrics": [{"invalid": True, "requiredness": "REQUIRED"}],
        },
    ]
    assert runner._is_attempt_successful(res_invalid_flag) is False

    # Outcome is PASS but explicit success flag is False
    res_pass_with_success_false = [
        {"workflow_verdict": {"status": "workflow_completed"}},
        {
            "status": "COMPLETED",
            "metrics": [{"outcome": "PASS", "success": False}],
        },
    ]
    assert runner._is_attempt_successful(res_pass_with_success_false) is False


def test_is_attempt_successful_state_hygiene_edge_branches():
    runner = DefaultRunner()

    # Non-dict item in state hygiene is skipped safely
    res_non_dict = [
        {"workflow_verdict": {"status": "workflow_completed"}},
        {
            "status": "COMPLETED",
            "state_hygiene": ["skipped_raw_value", {"outcome": "PASS", "success": True}],
        },
    ]
    assert runner._is_attempt_successful(res_non_dict) is True

    # Hygiene outcome is PASS but explicit success flag is False
    res_pass_with_success_false = [
        {"workflow_verdict": {"status": "workflow_completed"}},
        {
            "status": "COMPLETED",
            "state_hygiene": [{"outcome": "PASS", "success": False}],
        },
    ]
    assert runner._is_attempt_successful(res_pass_with_success_false) is False


def test_is_attempt_successful_state_parity_edge_branches():
    runner = DefaultRunner()

    # Non-dict item in state parity is skipped safely
    res_non_dict = [
        {"workflow_verdict": {"status": "workflow_completed"}},
        {
            "status": "COMPLETED",
            "state_parity": [None, {"outcome": "PASS", "success": True}],
        },
    ]
    assert runner._is_attempt_successful(res_non_dict) is True

    # Parity outcome is PASS but explicit success flag is False
    res_pass_with_success_false = [
        {"workflow_verdict": {"status": "workflow_completed"}},
        {
            "status": "COMPLETED",
            "state_parity": [{"outcome": "PASS", "success": False}],
        },
    ]
    assert runner._is_attempt_successful(res_pass_with_success_false) is False


# ---------------------------------------------------------------------------
# Resumption Preflight and Validation Gates
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resumption_missing_artifacts_in_provider_manifest(tmp_path):
    runner = DefaultRunner()
    run_id = "run-resumption-missing-artifacts"
    scenario = {"id": "scen-test", "version": "1.0.0"}

    mock_run_store = MagicMock()
    mock_run_store.get_run.return_value = {"run_id": run_id, "status": "OPEN"}
    # Provider manifest missing execution_manifest and scenario_data
    mock_run_store.get_manifest.return_value = {"metadata": {}}

    runner.run_store = mock_run_store
    with patch(
        "eval_runner.run_lifecycle.get_run_lifecycle_state",
        return_value=RunLifecycleState.OPEN,
    ):
        with pytest.raises(RuntimeError, match="ResumptionArtifactMissing"):
            await runner.run(scenario, run_id=run_id, resumption_token="res_tok")


@pytest.mark.asyncio
async def test_resumption_invalid_execution_manifest_structure(tmp_path):
    runner = DefaultRunner()
    run_id = "run-resumption-invalid-manifest"
    scenario = {"id": "scen-test", "version": "1.0.0"}

    mock_run_store = MagicMock()
    mock_run_store.get_run.return_value = {"run_id": run_id, "status": "OPEN"}
    # Malformed execution_manifest dictionary that fails schema conversion
    mock_run_store.get_manifest.return_value = {
        "execution_manifest": {"invalid_manifest_key": True},
        "scenario_data": scenario,
    }

    runner.run_store = mock_run_store
    with patch(
        "eval_runner.run_lifecycle.get_run_lifecycle_state",
        return_value=RunLifecycleState.OPEN,
    ):
        with pytest.raises(RuntimeError, match="ResumptionManifestInvalid"):
            await runner.run(scenario, run_id=run_id, resumption_token="res_tok")


@pytest.mark.asyncio
async def test_resumption_identity_mismatch(tmp_path):
    runner = DefaultRunner()
    run_id = "run-resumption-identity-mismatch"
    authoritative_scenario = {"id": "scen-authoritative", "version": "1.0.0"}
    scen_hash = compute_scenario_hash(authoritative_scenario)

    manifest = ExecutionManifest(
        manifest_id=f"man_{run_id}",
        scenario_id="scen-authoritative",
        scenario_version="1.0.0",
        scenario_hash=scen_hash,
    )

    tampered_id_scenario = {"id": "scen-mismatched", "version": "1.0.0"}
    with patch("agentv_runtime.manifest.compute_scenario_hash", return_value=scen_hash):
        mock_run_store = MagicMock()
        mock_run_store.get_run.return_value = {"run_id": run_id, "status": "OPEN"}
        mock_run_store.get_manifest.return_value = {
            "execution_manifest": manifest.to_dict(),
            "scenario_data": tampered_id_scenario,
        }

        runner.run_store = mock_run_store
        with patch(
            "eval_runner.run_lifecycle.get_run_lifecycle_state",
            return_value=RunLifecycleState.OPEN,
        ):
            with pytest.raises(RuntimeError, match="ResumptionScenarioIdentityMismatch"):
                await runner.run(authoritative_scenario, run_id=run_id, resumption_token="res_tok")


@pytest.mark.asyncio
async def test_resumption_oracle_inventory_mismatch(tmp_path):
    runner = DefaultRunner()
    run_id = "run-resumption-oracle-mismatch"
    scenario = {"id": "scen-test", "version": "1.0.0"}
    scen_hash = compute_scenario_hash(scenario)

    manifest = ExecutionManifest(
        manifest_id=f"man_{run_id}",
        scenario_id="scen-test",
        scenario_version="1.0.0",
        scenario_hash=scen_hash,
        metadata={"required_oracle_ids": ["oracle_a", "oracle_b"]},
    )

    mock_run_store = MagicMock()
    mock_run_store.get_run.return_value = {"run_id": run_id, "status": "OPEN"}
    mock_run_store.get_manifest.return_value = {
        "execution_manifest": manifest.to_dict(),
        "scenario_data": scenario,
    }

    runner.run_store = mock_run_store
    with (
        patch(
            "eval_runner.run_lifecycle.get_run_lifecycle_state",
            return_value=RunLifecycleState.OPEN,
        ),
        patch("eval_runner.runner.compile_required_oracle_ids", return_value=["oracle_a"]),
    ):
        with pytest.raises(RuntimeError, match="ResumptionOracleInventoryMismatch"):
            await runner.run(scenario, run_id=run_id, resumption_token="res_tok")


# ---------------------------------------------------------------------------
# Scoped Configuration Adoption and Provider Submission Fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scoped_configuration_adoption_success(tmp_path):
    runner = DefaultRunner()
    run_id = "run-scoped-config-success"
    scenario = {"id": "scen-scoped", "version": "1.0.0"}

    scoped_context = {
        "org_id": "org_1",
        "tenant_id": "tenant_1",
        "workspace_id": "ws_1",
        "active_environment": "production",
    }

    mock_target_rev = MagicMock(revision_id="rev_100")
    mock_adapter = MagicMock()
    mock_adapter.get_pending_or_active_revision.return_value = mock_target_rev
    mock_adapter.report_worker_observation.return_value = MagicMock(revision_id="rev_100")

    mock_rev_service = MagicMock()
    mock_rev_service.get_deployment_adapter.return_value = mock_adapter

    mock_consumer = MagicMock()
    mock_consumer.last_resolved_config = MagicMock(config_hash="sha3_256:abc123hash")
    from agentv_runtime.config import InstanceObservation

    mock_consumer.consume_and_reload.return_value = InstanceObservation(
        instance_id="worker",
        consumed_fingerprint="observed",
        reload_status="reloaded",
        observed_at="2026-12-02T00:00:00Z",
    )

    mock_run_store = MagicMock()
    mock_run_store.get_run.return_value = None
    runner.run_store = mock_run_store
    runner.revision_service = mock_rev_service

    with (
        patch("agentv_runtime.config.RuntimeWorkerConfigConsumer", return_value=mock_consumer),
        patch("eval_runner.session.SessionManager") as mock_session_cls,
    ):
        mock_sess = MagicMock()
        mock_sess.metadata = {}
        mock_sess.execute_tasks = AsyncMock(
            return_value=[
                {"workflow_verdict": {"status": "workflow_completed"}, "status": "COMPLETED"}
            ]
        )
        mock_session_cls.return_value = mock_sess

        res = await runner.run(
            scenario,
            run_id=run_id,
            metadata={"runtime_context": scoped_context},
            attempts=1,
        )
        assert res.pass_at_k == 1.0
        mock_adapter.report_worker_observation.assert_called_once()


@pytest.mark.asyncio
async def test_scoped_configuration_adoption_failure(tmp_path):
    runner = DefaultRunner()
    run_id = "run-scoped-config-fail"
    scenario = {"id": "scen-scoped", "version": "1.0.0"}

    scoped_context = {
        "org_id": "org_1",
        "tenant_id": "tenant_1",
        "workspace_id": "ws_1",
        "active_environment": "production",
    }

    mock_rev_service = MagicMock()
    mock_rev_service.get_deployment_adapter.side_effect = RuntimeError("Adapter network partition")
    runner.revision_service = mock_rev_service

    with pytest.raises(RuntimeError, match="ScopedConfigurationAdoptionFailed"):
        await runner.run(
            scenario,
            run_id=run_id,
            metadata={"runtime_context": scoped_context},
            attempts=1,
        )


@pytest.mark.asyncio
async def test_runtime_context_loaded_from_provider_submission(tmp_path):
    runner = DefaultRunner()
    run_id = "run-submission-context-fallback"
    scenario = {"id": "scen-idx", "version": "1.0.0"}

    submission_context = {
        "org_id": "org_idx",
        "tenant_id": "tenant_idx",
        "workspace_id": "ws_idx",
        "active_environment": "staging",
    }

    mock_run_store = MagicMock()
    mock_run_store.get_run.return_value = None
    runner.run_store = mock_run_store

    with (
        patch.object(
            mock_run_store,
            "get_submission",
            return_value={"context": submission_context},
        ),
        patch("eval_runner.services.config_revision.ConfigurationRevisionService") as mock_rev_cls,
        patch("eval_runner.session.SessionManager") as mock_session_cls,
    ):
        mock_adapter = MagicMock()
        mock_adapter.get_pending_or_active_revision.return_value = None
        mock_rev_cls.return_value.get_deployment_adapter.return_value = mock_adapter

        mock_sess = MagicMock()
        mock_sess.metadata = {}
        mock_sess.execute_tasks = AsyncMock(
            return_value=[
                {"workflow_verdict": {"status": "workflow_completed"}, "status": "COMPLETED"}
            ]
        )
        mock_session_cls.return_value = mock_sess

        res = await runner.run(
            scenario,
            run_id=run_id,
            metadata=None,
            attempts=1,
        )
        assert res.pass_at_k == 1.0
        mock_adapter.get_pending_or_active_revision.assert_called_once()


# ---------------------------------------------------------------------------
# Provider Submission Validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_provider_submission_not_open_collision():
    runner = DefaultRunner()
    run_id = "run-prov-sub-closed"
    scenario = {"id": "scen-test", "version": "1.0.0"}

    mock_run_store = MagicMock()
    mock_run_store.get_run.return_value = {"run_id": run_id, "status": "FINALIZING"}
    runner.run_store = mock_run_store

    with patch(
        "eval_runner.run_lifecycle.get_run_lifecycle_state",
        return_value=RunLifecycleState.FINALIZING,
    ):
        with pytest.raises(RuntimeError, match="RunIdCollision.*is not an empty OPEN record"):
            await runner.run(
                scenario,
                run_id=run_id,
                provider_submission=True,
            )


@pytest.mark.asyncio
async def test_provider_submission_context_mismatch_collision():
    runner = DefaultRunner()
    run_id = "run-prov-sub-ctx-mismatch"
    scenario = {"id": "scen-test", "version": "1.0.0"}

    mock_run_store = MagicMock()
    mock_run_store.get_run.return_value = {
        "run_id": run_id,
        "status": "OPEN",
        "context": {"tenant": "tenant_alpha"},
    }
    mock_run_store.get_events.return_value = []
    mock_run_store.get_manifest.return_value = {}
    runner.run_store = mock_run_store

    with patch(
        "eval_runner.run_lifecycle.get_run_lifecycle_state",
        return_value=RunLifecycleState.OPEN,
    ):
        with pytest.raises(RuntimeError, match="RunIdCollision.*is not an empty OPEN record"):
            await runner.run(
                scenario,
                run_id=run_id,
                provider_submission=True,
                metadata={"runtime_context": {"tenant": "tenant_beta"}},
            )


@pytest.mark.asyncio
async def test_provider_submission_valid_open_record():
    runner = DefaultRunner()
    run_id = "run-prov-sub-valid"
    scenario = {"id": "scen-test", "version": "1.0.0"}

    mock_run_store = MagicMock()
    mock_run_store.get_run.return_value = {
        "run_id": run_id,
        "status": "OPEN",
        "context": {"tenant": "tenant_alpha"},
    }
    mock_run_store.get_events.return_value = []
    mock_run_store.get_manifest.return_value = {}
    runner.run_store = mock_run_store

    with (
        patch(
            "eval_runner.run_lifecycle.get_run_lifecycle_state",
            return_value=RunLifecycleState.OPEN,
        ),
        patch("eval_runner.session.SessionManager") as mock_session_cls,
    ):
        mock_sess = MagicMock()
        mock_sess.metadata = {}
        mock_sess.execute_tasks = AsyncMock(
            return_value=[
                {"workflow_verdict": {"status": "workflow_completed"}, "status": "COMPLETED"}
            ]
        )
        mock_session_cls.return_value = mock_sess

        res = await runner.run(
            scenario,
            run_id=run_id,
            provider_submission=True,
            metadata={"runtime_context": {"tenant": "tenant_alpha"}},
            attempts=1,
        )
        assert res.pass_at_k == 1.0


# ---------------------------------------------------------------------------
# Signing Backend and Signing Failure Branches
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_signing_backend_can_sign():
    runner = DefaultRunner()
    run_id = "run-signing-backend-can-sign"
    scenario = {"id": "scen-test", "version": "1.0.0"}

    from eval_runner.reference.signing import LocalEd25519SigningBackend

    real_signing = LocalEd25519SigningBackend()
    mock_signing = MagicMock(spec=LocalEd25519SigningBackend)
    mock_signing.can_sign.return_value = True
    mock_signing.sign_payload.side_effect = real_signing.sign_payload
    mock_signing.verify_signature.side_effect = real_signing.verify_signature
    runner.signing_backend = mock_signing

    mock_run_store = MagicMock()
    mock_run_store.get_run.return_value = None
    runner.run_store = mock_run_store

    with (
        patch("eval_runner.session.SessionManager") as mock_session_cls,
        patch("eval_runner.services.certification.execute_industrial_certification") as mock_cert,
    ):
        mock_sess = MagicMock()
        mock_sess.metadata = {}
        mock_sess.execute_tasks = AsyncMock(
            return_value=[
                {"workflow_verdict": {"status": "workflow_completed"}, "status": "COMPLETED"}
            ]
        )
        mock_session_cls.return_value = mock_sess

        mock_cert.return_value = {
            "status": "certified",
            "signature": "sig123",
            "manifest": {},
        }

        res = await runner.run(
            scenario,
            run_id=run_id,
            attempts=1,
        )
        assert res.pass_at_k == 1.0


@pytest.mark.asyncio
async def test_signing_error_persists_scoped_failed_manifest():
    runner = DefaultRunner()
    run_id = "run-signing-error-scoped"
    scenario = {"id": "scen-test", "version": "1.0.0"}

    scoped_context = {
        "org_id": "org_scope",
        "tenant_id": "tenant_scope",
        "workspace_id": "ws_scope",
        "active_environment": "production",
    }

    mock_target_rev = MagicMock(revision_id="rev_100")
    mock_adapter = MagicMock()
    mock_adapter.get_pending_or_active_revision.return_value = mock_target_rev
    mock_adapter.report_worker_observation.return_value = MagicMock(revision_id="rev_100")

    mock_rev_service = MagicMock()
    mock_rev_service.get_deployment_adapter.return_value = mock_adapter
    runner.revision_service = mock_rev_service

    mock_consumer = MagicMock()
    mock_consumer.last_resolved_config = MagicMock(config_hash="sha3_256:abc123hash")
    from agentv_runtime.config import InstanceObservation

    mock_consumer.consume_and_reload.return_value = InstanceObservation(
        instance_id="worker",
        consumed_fingerprint="observed",
        reload_status="reloaded",
        observed_at="2026-12-02T00:00:00Z",
    )

    mock_run_store = MagicMock()
    mock_run_store.get_run.return_value = None
    mock_run_store.save_run_manifest.side_effect = [
        None,
        RuntimeError("Disk full writing failed manifest"),
    ]
    runner.run_store = mock_run_store

    with (
        patch("agentv_runtime.config.RuntimeWorkerConfigConsumer", return_value=mock_consumer),
        patch.object(
            mock_run_store,
            "get_submission",
            return_value={"context": scoped_context},
        ),
        patch("eval_runner.session.SessionManager") as mock_session_cls,
        patch(
            "eval_runner.identity.IdentityService.get_private_key",
            side_effect=ValueError("Key unavailable"),
        ),
    ):
        mock_sess = MagicMock()
        mock_sess.metadata = {}
        mock_sess.execute_tasks = AsyncMock(
            return_value=[
                {"workflow_verdict": {"status": "workflow_completed"}, "status": "COMPLETED"}
            ]
        )
        mock_session_cls.return_value = mock_sess

        res = await runner.run(
            scenario,
            run_id=run_id,
            attempts=1,
            metadata={"execution_mode": "certification"},
        )
        assert res.pass_at_k == 0.0
        assert "Evaluator signing failed" in res.metadata.get("error", "")
        assert mock_run_store.save_run_manifest.call_count == 2


@pytest.mark.asyncio
async def test_signing_error_with_declared_runtime_context():
    runner = DefaultRunner()
    run_id = "run-signing-error-declared-ctx"
    scenario = {"id": "scen-test", "version": "1.0.0"}

    scoped_context = {
        "org_id": "org_decl",
        "tenant_id": "tenant_decl",
        "workspace_id": "ws_decl",
        "active_environment": "production",
    }

    mock_run_store = MagicMock()
    mock_run_store.get_run.return_value = None
    runner.run_store = mock_run_store

    with (
        patch("eval_runner.session.SessionManager") as mock_session_cls,
        patch(
            "eval_runner.identity.IdentityService.get_private_key",
            side_effect=ValueError("Key unavailable"),
        ),
    ):
        mock_sess = MagicMock()
        mock_sess.metadata = {}
        mock_sess.execute_tasks = AsyncMock(
            return_value=[
                {"workflow_verdict": {"status": "workflow_completed"}, "status": "COMPLETED"}
            ]
        )
        mock_session_cls.return_value = mock_sess

        res = await runner.run(
            scenario,
            run_id=run_id,
            attempts=1,
            metadata={"runtime_context": scoped_context, "execution_mode": "certification"},
        )
        assert res.pass_at_k == 0.0
        assert "Evaluator signing failed" in res.metadata.get("error", "")


@pytest.mark.asyncio
async def test_resumption_no_immutable_execution_record_in_provider():
    runner = DefaultRunner()
    run_id = "run-resumption-no-record"
    scenario = {"id": "scen-test", "version": "1.0.0"}
    mock_run_store = MagicMock()
    mock_run_store.get_run.return_value = None
    runner.run_store = mock_run_store
    with pytest.raises(
        RuntimeError,
        match="ResumptionArtifactMissing: provider has no immutable execution record for resume",
    ):
        await runner.run(scenario, run_id=run_id, resumption_token="res_tok")


@pytest.mark.asyncio
async def test_resumption_snapshot_invalid():
    runner = DefaultRunner()
    run_id = "run-resumption-snap-invalid"
    scenario = {"id": "scen-test", "version": "1.0.0"}
    mock_run_store = MagicMock()
    mock_run_store.get_run.return_value = {"run_id": run_id, "status": "OPEN"}
    manifest = ExecutionManifest(
        manifest_id=f"man_{run_id}",
        scenario_id="scen-test",
        scenario_version="1.0.0",
        scenario_hash="sha3_256:abc",
    )
    mock_run_store.get_manifest.return_value = {
        "execution_manifest": manifest.to_dict(),
        "scenario_data": scenario,
    }
    runner.run_store = mock_run_store
    with (
        patch(
            "eval_runner.run_lifecycle.get_run_lifecycle_state",
            return_value=RunLifecycleState.OPEN,
        ),
        patch(
            "agentv_runtime.manifest.compute_scenario_hash",
            side_effect=["sha3_256:abc", "sha3_256:abc", ValueError("Invalid scenario format")],
        ),
    ):
        with pytest.raises(RuntimeError, match="ResumptionSnapshotInvalid"):
            await runner.run(scenario, run_id=run_id, resumption_token="res_tok")


def test_is_attempt_successful_empty_outcome_with_success_true():
    runner = DefaultRunner()
    # Metrics empty outcome
    res_metric = [
        {"workflow_verdict": {"status": "workflow_completed"}},
        {"status": "COMPLETED", "metrics": [{"outcome": "", "success": True}]},
    ]
    assert runner._is_attempt_successful(res_metric) is True

    # State hygiene empty outcome
    res_hygiene = [
        {"workflow_verdict": {"status": "workflow_completed"}},
        {"status": "COMPLETED", "state_hygiene": [{"outcome": "", "success": True}]},
    ]
    assert runner._is_attempt_successful(res_hygiene) is True

    # State parity empty outcome
    res_parity = [
        {"workflow_verdict": {"status": "workflow_completed"}},
        {"status": "COMPLETED", "state_parity": [{"outcome": "", "success": True}]},
    ]
    assert runner._is_attempt_successful(res_parity) is True


@pytest.mark.asyncio
async def test_runner_run_with_falsy_run_store():
    falsy_store = MagicMock()
    falsy_store.__bool__.return_value = False
    falsy_store.get_run.return_value = None
    runner = DefaultRunner(run_store=falsy_store)
    scenario = {"id": "scen-falsy-store", "version": "1.0.0"}

    with patch("eval_runner.session.SessionManager") as mock_session_cls:
        mock_sess = MagicMock()
        mock_sess.metadata = {}
        mock_sess.execute_tasks = AsyncMock(
            return_value=[
                {"workflow_verdict": {"status": "workflow_completed"}, "status": "COMPLETED"}
            ]
        )
        mock_session_cls.return_value = mock_sess

        res = await runner.run(scenario, run_id="run-falsy-store", attempts=1)
        assert res.pass_at_k == 1.0


@pytest.mark.asyncio
async def test_runner_100_percent_branch_coverage(tmp_path):
    import random
    from types import SimpleNamespace

    from eval_runner.approval_validation import ApprovalValidationError
    from eval_runner.plugins import PluginManager

    # 1. Explicit plugin_registry validation (line 277)
    with pytest.raises(
        ValueError, match="Explicit plugin composition requires an explicit factory registry"
    ):
        DefaultRunner(plugin_registry=object())

    # 2. FlightRecorderPlugin failure before telemetry init (439->441, 441->444)
    reg_explicit = PluginManager(explicit=True)
    runner_rec_err = DefaultRunner(plugin_registry=reg_explicit)
    with patch(
        "eval_runner.flight_recorder.FlightRecorderPlugin",
        side_effect=RuntimeError("recorder boom"),
    ):
        with pytest.raises(RuntimeError, match="recorder boom"):
            await runner_rec_err.run({"id": "s-rec"}, run_id="run-rec-err", attempts=1)

    # 3. Flat scope keys in metadata (lines 559, 923) + bind_source_proof_policies (line 1218)
    flat_scope = {
        "org_id": "o",
        "tenant_id": "t",
        "workspace_id": "w",
        "active_environment": "prod",
    }
    mock_adapter = MagicMock()
    mock_adapter.get_pending_or_active_revision.return_value = None
    mock_rev = MagicMock()
    mock_rev.get_pending_or_active_revision.return_value = None
    mock_rev.get_deployment_adapter.return_value = mock_adapter
    mock_store = MagicMock()
    mock_store.get_run.return_value = None
    mock_store.get_submission.return_value = None
    mock_store.get_events.return_value = [{"type": "run_start"}]
    del mock_store.get_trace_bytes  # covers 1882->1890 (no get_trace_bytes attribute)

    runner_flat = DefaultRunner(run_store=mock_store)
    runner_flat.revision_service = mock_rev
    with (
        patch(
            "eval_runner.source_proof_policy.bind_source_proof_policies",
            return_value={"https://auth.example/s": "0" * 64},
        ),
        patch("eval_runner.session.SessionManager") as mock_sess_cls,
    ):
        mock_sess = MagicMock()
        mock_sess.metadata = {}
        mock_sess.execute_tasks = AsyncMock(
            return_value=[
                {"workflow_verdict": {"status": "workflow_completed"}, "status": "COMPLETED"}
            ]
        )
        mock_sess_cls.return_value = mock_sess
        res_flat = await runner_flat.run(
            {"id": "s-flat"},
            run_id="run-flat",
            attempts=1,
            metadata=dict(flat_scope),
        )
        assert res_flat.pass_at_k == 1.0

    # 4. Resume scope mismatch when run_store has bound context (line 939)
    mock_store_scope = MagicMock()
    mock_store_scope.get_run.return_value = {
        "run_id": "run-scope-miss",
        "context": {"org_id": "o1"},
    }
    mock_store_scope.get_submission.return_value = None
    runner_scope_miss = DefaultRunner(run_store=mock_store_scope)
    with pytest.raises(PermissionError, match="ApprovalVerifiedScopeRequired"):
        await runner_scope_miss.run(
            {"id": "s-scope"}, run_id="run-scope-miss", resumption_token="tok"
        )

    # 5. Explicit composition resume without checkpoint dict (line 947)
    mock_cp = MagicMock()
    mock_cp.load.return_value = None
    mock_store_cp = MagicMock()
    mock_store_cp.get_run.return_value = {"run_id": "run-no-cp"}
    mock_store_cp.get_submission.return_value = None
    runner_no_cp = DefaultRunner(
        plugin_registry=PluginManager(explicit=True),
        checkpoint_store=mock_cp,
        run_store=mock_store_cp,
    )
    with pytest.raises(ValueError, match="ExecutionCompositionCheckpointRequired"):
        await runner_no_cp.run({"id": "s-cp"}, run_id="run-no-cp", resumption_token="tok")

    # 6. configuration_failure evidence save error (lines 1000-1004)
    mock_rev_fail = MagicMock()
    mock_rev_fail.get_deployment_adapter.side_effect = RuntimeError("adapter down")
    mock_store_fail = MagicMock()
    mock_store_fail.get_run.return_value = None
    mock_store_fail.get_submission.return_value = None
    mock_store_fail.save_run_manifest.side_effect = OSError("disk full")
    runner_cfg_fail = DefaultRunner(run_store=mock_store_fail)
    runner_cfg_fail.revision_service = mock_rev_fail
    with pytest.raises(RuntimeError, match="ScopedConfigurationAdoptionFailed") as exc_ev:
        await runner_cfg_fail.run(
            {"id": "s-cfg-err"},
            run_id="run-cfg-err",
            metadata={"runtime_context": dict(flat_scope)},
        )
    assert isinstance(exc_ev.value.evidence_error, OSError)

    # 7. Scoped resume config validation branches (1052, 1067, 1069->1122, 1075, 1109, 1112)
    scen_res = {"id": "s-res", "version": "1.0.0"}
    scen_hash = compute_scenario_hash(scen_res)

    def _base_manifest(meta_extra=None):
        return ExecutionManifest(
            manifest_id="man_run-res",
            scenario_id="s-res",
            scenario_version="1.0.0",
            scenario_hash=scen_hash,
            scope=dict(flat_scope),
            metadata=meta_extra or {},
        ).to_dict()

    # 7a. ResumptionArtifactMissing (line 1052)
    store_r1 = MagicMock()
    store_r1.get_run.return_value = {
        "run_id": "run-r1",
        "status": "OPEN",
        "context": dict(flat_scope),
    }
    store_r1.get_manifest.return_value = {}
    runner_r1 = DefaultRunner(run_store=store_r1)
    runner_r1.revision_service = MagicMock()
    with pytest.raises(RuntimeError, match="ScopedConfigurationAdoptionFailed") as e_r1:
        await runner_r1.run(
            scen_res,
            run_id="run-r1",
            metadata={"runtime_context": dict(flat_scope)},
            resumption_checkpoint={},
        )
    assert isinstance(e_r1.value.__cause__, ValueError)
    assert "ResumptionArtifactMissing" in str(e_r1.value.__cause__)

    # 7b. ResumptionConfigurationBindingMismatch (line 1067)
    store_r2 = MagicMock()
    store_r2.get_run.return_value = {
        "run_id": "run-r2",
        "status": "OPEN",
        "context": dict(flat_scope),
    }
    store_r2.get_manifest.return_value = {
        "execution_manifest": _base_manifest(
            {
                "config_revision": {
                    "revision_id": "r1",
                    "desired_fingerprint": "f1",
                    "target_scope": dict(flat_scope),
                }
            }
        ),
        "scenario_data": scen_res,
        "config_revision": {
            "revision_id": "r2",
            "desired_fingerprint": "f1",
            "target_scope": dict(flat_scope),
        },
    }
    runner_r2 = DefaultRunner(run_store=store_r2)
    runner_r2.revision_service = MagicMock()
    with pytest.raises(RuntimeError, match="ScopedConfigurationAdoptionFailed") as e_r2:
        await runner_r2.run(
            scen_res,
            run_id="run-r2",
            metadata={"runtime_context": dict(flat_scope)},
            resumption_checkpoint={},
        )
    assert "ResumptionConfigurationBindingMismatch" in str(e_r2.value.__cause__)

    # 7c. ResumptionConfigurationScopeMismatch (line 1075)
    store_r3 = MagicMock()
    store_r3.get_run.return_value = {
        "run_id": "run-r3",
        "status": "OPEN",
        "context": dict(flat_scope),
    }
    store_r3.get_manifest.return_value = {
        "execution_manifest": _base_manifest(
            {
                "config_revision": {
                    "revision_id": "r1",
                    "desired_fingerprint": "f1",
                    "target_scope": {"org_id": "other"},
                }
            }
        ),
        "scenario_data": scen_res,
    }
    runner_r3 = DefaultRunner(run_store=store_r3)
    runner_r3.revision_service = MagicMock()
    with pytest.raises(RuntimeError, match="ScopedConfigurationAdoptionFailed") as e_r3:
        await runner_r3.run(
            scen_res,
            run_id="run-r3",
            metadata={"runtime_context": dict(flat_scope)},
            resumption_checkpoint={},
        )
    assert "ResumptionConfigurationScopeMismatch" in str(e_r3.value.__cause__)

    # 7d. binding is None (1069->1122)
    store_r4 = MagicMock()
    store_r4.get_run.return_value = {
        "run_id": "run-r4",
        "status": "OPEN",
        "context": dict(flat_scope),
    }
    store_r4.get_manifest.return_value = {
        "execution_manifest": _base_manifest({}),
        "scenario_data": scen_res,
    }
    runner_r4 = DefaultRunner(run_store=store_r4)
    runner_r4.revision_service = MagicMock()
    with (
        patch("eval_runner.events.EventEmitter.resume_capture"),
        patch(
            "eval_runner.run_lifecycle.get_run_lifecycle_state", return_value=RunLifecycleState.OPEN
        ),
        patch("eval_runner.session.SessionManager") as mock_sess_cls,
    ):
        mock_sess = MagicMock()
        mock_sess.metadata = {}
        mock_sess.execute_tasks = AsyncMock(
            return_value=[
                {"workflow_verdict": {"status": "workflow_completed"}, "status": "COMPLETED"}
            ]
        )
        mock_sess_cls.return_value = mock_sess
        res_r4 = await runner_r4.run(
            scen_res,
            run_id="run-r4",
            metadata={"runtime_context": dict(flat_scope)},
            resumption_checkpoint={},
        )
        assert res_r4.pass_at_k == 1.0

    # 7e. ResumptionConfigurationResolutionFailed (1109), ExecutionCompositionConfigMismatch (1112),
    #     and pending_configuration_adoption with consumed_config=None (1490->1495)
    rev_record = SimpleNamespace(
        revision_id="rev_1",
        desired_fingerprint="fp_1",
        target_scope=dict(flat_scope),
        applied_fingerprint=None,
        observed_fingerprint="fp_1",
        status="applied",
        provider_acknowledged=True,
        instances={},
        diagnostics=[],
        is_rollback=False,
        reconciliation=None,
        configuration_payload={},
        to_dict=lambda: {
            "revision_id": "rev_1",
            "desired_fingerprint": "fp_1",
            "target_scope": dict(flat_scope),
        },
    )
    rev_svc_res = MagicMock()
    rev_svc_res.get_revision.return_value = rev_record
    store_r5 = MagicMock()
    store_r5.get_run.return_value = {
        "run_id": "run-r5",
        "status": "OPEN",
        "context": dict(flat_scope),
    }
    store_r5.get_manifest.return_value = {
        "execution_manifest": _base_manifest(
            {
                "config_revision": {
                    "revision_id": "rev_1",
                    "desired_fingerprint": "fp_1",
                    "target_scope": dict(flat_scope),
                }
            }
        ),
        "scenario_data": scen_res,
    }
    runner_r5 = DefaultRunner(run_store=store_r5)
    runner_r5.revision_service = rev_svc_res
    with patch(
        "agentv_runtime.config.resolve_revision_configuration",
        return_value=(
            SimpleNamespace(errors=["bad"], effective_snapshot=None, snapshot_fingerprint="h"),
            "fp_1",
        ),
    ):
        with pytest.raises(RuntimeError, match="ScopedConfigurationAdoptionFailed") as e_r5:
            await runner_r5.run(
                scen_res,
                run_id="run-r5",
                metadata={"runtime_context": dict(flat_scope)},
                resumption_checkpoint={},
            )
        assert "ResumptionConfigurationResolutionFailed" in str(e_r5.value.__cause__)

    with patch(
        "agentv_runtime.config.resolve_revision_configuration",
        return_value=(
            SimpleNamespace(
                errors=[], effective_snapshot=MagicMock(), snapshot_fingerprint="sha3_256:expected"
            ),
            "fp_1",
        ),
    ):
        with pytest.raises(RuntimeError, match="ScopedConfigurationAdoptionFailed") as e_r6:
            await runner_r5.run(
                scen_res,
                run_id="run-r5",
                metadata={"runtime_context": dict(flat_scope)},
                resumption_checkpoint={"config_hash": "sha3_256:wrong"},
            )
        assert "ExecutionCompositionConfigMismatch" in str(e_r6.value.__cause__)

    # 1490->1495: pending_configuration_adoption with snapshot_fingerprint=None
    mock_consumer = MagicMock()
    mock_consumer.last_resolved_config = None
    mock_consumer.apply_revision.return_value = SimpleNamespace(
        reload_status="applied", failure_reason=None
    )
    with (
        patch("eval_runner.events.EventEmitter.resume_capture"),
        patch(
            "agentv_runtime.config.resolve_revision_configuration",
            return_value=(
                SimpleNamespace(errors=[], effective_snapshot={}, snapshot_fingerprint=None),
                "fp_1",
            ),
        ),
        patch(
            "eval_runner.services.config_revision.RuntimeWorkerConfigConsumer",
            return_value=mock_consumer,
        ),
        patch(
            "eval_runner.run_lifecycle.get_run_lifecycle_state",
            return_value=RunLifecycleState.OPEN,
        ),
        patch("eval_runner.session.SessionManager") as mock_sess_cls,
    ):
        mock_sess = MagicMock()
        mock_sess.metadata = {}
        mock_sess.execute_tasks = AsyncMock(
            return_value=[
                {"workflow_verdict": {"status": "workflow_completed"}, "status": "COMPLETED"}
            ]
        )
        mock_sess_cls.return_value = mock_sess
        res_r7 = await runner_r5.run(
            scen_res,
            run_id="run-r5",
            metadata={"runtime_context": dict(flat_scope)},
            resumption_checkpoint={"config_hash": None},
        )
        assert res_r7.pass_at_k == 1.0

    # 8. Non-resume scoped adoption with consumed_config=None (1171->1176)
    mock_rev_nr = MagicMock()
    mock_rev_nr.get_pending_or_active_revision.return_value = rev_record
    mock_rev_nr.get_deployment_adapter.return_value = SimpleNamespace(
        metadata={},
        adapter_id="adp_1",
        get_pending_or_active_revision=lambda *a, **kw: rev_record,
        report_worker_observation=lambda *a, **kw: rev_record,
    )
    store_nr = MagicMock()
    store_nr.get_run.return_value = None
    store_nr.get_submission.return_value = None
    store_nr.get_events.return_value = [{"type": "run_start"}]
    runner_nr = DefaultRunner(run_store=store_nr)
    runner_nr.revision_service = mock_rev_nr
    with (
        patch(
            "agentv_runtime.config.resolve_revision_configuration",
            return_value=(
                SimpleNamespace(errors=[], effective_snapshot={}, snapshot_fingerprint=None),
                "fp_1",
            ),
        ),
        patch(
            "eval_runner.services.config_revision.RuntimeWorkerConfigConsumer",
            return_value=mock_consumer,
        ),
        patch("eval_runner.session.SessionManager") as mock_sess_cls,
    ):
        mock_sess = MagicMock()
        mock_sess.metadata = {}
        mock_sess.execute_tasks = AsyncMock(
            return_value=[
                {"workflow_verdict": {"status": "workflow_completed"}, "status": "COMPLETED"}
            ]
        )
        mock_sess_cls.return_value = mock_sess
        res_nr = await runner_nr.run(
            scen_res,
            run_id="run-nr-none",
            metadata={"runtime_context": dict(flat_scope)},
        )
        assert res_nr.pass_at_k == 1.0

    # 9. Explicit composition unscoped resume checks (1246, 1250, 1267)
    store_comp = MagicMock()
    store_comp.get_run.return_value = {"run_id": "run-1", "status": "OPEN"}
    runner_comp = DefaultRunner(plugin_registry=PluginManager(explicit=True), run_store=store_comp)
    with patch(
        "eval_runner.run_lifecycle.get_run_lifecycle_state", return_value=RunLifecycleState.OPEN
    ):
        with pytest.raises(ValueError, match="CheckpointExecutionScopeMismatch"):
            await runner_comp.run(
                scen_res,
                run_id="run-1",
                resumption_checkpoint={
                    "composition_state": {"version": 1, "total_attempts": 1},
                    "evaluation_run_id": "run-other",
                },
            )
        with pytest.raises(ValueError, match="ExecutionCompositionConfigMismatch"):
            await runner_comp.run(
                scen_res,
                run_id="run-1",
                resumption_checkpoint={
                    "composition_state": {"version": 1, "total_attempts": 1},
                    "evaluation_run_id": "run-1",
                    "config_hash": "sha3_256:mismatch",
                },
            )
        cfg_hash = runner_comp.resolved_config.config_hash
        with pytest.raises(ValueError, match="ExecutionCompositionAttemptMismatch"):
            await runner_comp.run(
                scen_res,
                run_id="run-1",
                attempts=2,
                resumption_checkpoint={
                    "composition_state": {
                        "version": 1,
                        "total_attempts": 2,
                        "run_plugins": runner_comp.plugin_registry.snapshot(),
                        "run_rng": random.Random(0).getstate(),
                        "attempt_number": 2,
                        "prior_attempt_results": [],
                    },
                    "evaluation_run_id": "run-1",
                    "config_hash": cfg_hash,
                },
            )

    # 10. Approval-required resume checks (1453, 1466)
    store_app = MagicMock()
    store_app.get_run.return_value = {
        "run_id": "run-app",
        "status": "PAUSED_FOR_APPROVAL",
        "context": {"org_id": "o1"},
    }
    store_app.get_submission.return_value = None
    store_app.get_manifest.return_value = {
        "execution_manifest": _base_manifest({}),
        "scenario_data": scen_res,
    }
    runner_app = DefaultRunner(run_store=store_app)
    with patch(
        "eval_runner.run_lifecycle.get_run_lifecycle_state",
        return_value=RunLifecycleState.PAUSED_FOR_APPROVAL,
    ):
        with pytest.raises(ApprovalValidationError, match="ApprovalVerifiedScopeRequired"):
            await runner_app.run(
                scen_res,
                run_id="run-app",
                resumption_checkpoint={"approval_token": "tok"},
            )
        store_app.get_run.return_value = {"run_id": "run-app", "status": "PAUSED_FOR_APPROVAL"}
        with pytest.raises(ApprovalValidationError, match="ApprovalDecisionInvalid"):
            await runner_app.run(
                scen_res,
                run_id="run-app",
                metadata={"resumption_decision": "INVALID"},
                resumption_checkpoint={"approval_token": "tok"},
            )


def test_run_scenario_event_loop_fallback_branches():
    from eval_runner.runner import run_scenario

    sentinel = object()
    with (
        patch("eval_runner.runner.asyncio.get_event_loop", side_effect=RuntimeError("no loop")),
        patch("eval_runner.runner.run_scenario_async", new=AsyncMock(return_value=sentinel)),
    ):
        assert run_scenario({"id": "s-sync"}) is sentinel

    with (
        patch(
            "eval_runner.runner.asyncio.get_event_loop",
            side_effect=DeprecationWarning("There is no current event loop"),
        ),
        patch("eval_runner.runner.run_scenario_async", new=AsyncMock(return_value=sentinel)),
    ):
        assert run_scenario({"id": "s-sync-dep"}) is sentinel

    with patch(
        "eval_runner.runner.asyncio.get_event_loop",
        side_effect=DeprecationWarning("other warning"),
    ):
        with pytest.raises(DeprecationWarning, match="other warning"):
            run_scenario({"id": "s-sync-other"})
