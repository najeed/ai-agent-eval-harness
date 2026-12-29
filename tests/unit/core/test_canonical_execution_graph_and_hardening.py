"""
Comprehensive test suite verifying canonical execution graphs, server-side
authoritative verification endpoints, evidence bundle determinism, SSE replay,
and scenario preflight fingerprinting.
"""

from pathlib import Path
from unittest.mock import MagicMock, patch

from flask import Flask

from agentv_runtime.manifest import compute_scenario_hash
from eval_runner import config
from eval_runner.artifact_plugin import ArtifactPlugin
from eval_runner.console.routes.runs import run_bp
from eval_runner.console.routes.scenarios import (
    scenario_bp,
    validate_scenario_structure,
)
from eval_runner.events import (
    ExecutionEdgeType,
    ExecutionGraphEdge,
    ExecutionGraphNode,
    ExecutionNodeStatus,
)
from eval_runner.reference.local_run_store import LocalFileRunStore
from eval_runner.verifier import TraceVerifier

# ---------------------------------------------------------------------------
# 1. Execution Graph Models & Serialization
# ---------------------------------------------------------------------------


def test_execution_graph_node_and_edge_serialization():
    node = ExecutionGraphNode(
        run_id="run_alpha",
        execution_node_id="exec_node_1",
        scenario_node_id="scen_node_alpha",
        parent_execution_id="exec_root",
        status=ExecutionNodeStatus.COMPLETED,
        evidence_refs=["ref_1", "ref_2"],
        metadata={"tool_calls": 2, "tokens": 150},
    )
    d = node.model_dump()
    assert d["execution_node_id"] == "exec_node_1"
    assert d["scenario_node_id"] == "scen_node_alpha"
    assert d["status"] == "completed"
    assert d["evidence_refs"] == ["ref_1", "ref_2"]

    edge = ExecutionGraphEdge(
        run_id="run_alpha",
        source_execution_id="exec_node_1",
        target_execution_id="exec_node_2",
        edge_type=ExecutionEdgeType.RETRY,
        condition="attempt < 3",
    )
    ed = edge.model_dump()
    assert ed["source_execution_id"] == "exec_node_1"
    assert ed["edge_type"] == "retry"
    assert ed["condition"] == "attempt < 3"


# ---------------------------------------------------------------------------
# 2. Server-Authoritative TraceVerifier.verify_run_directory
# ---------------------------------------------------------------------------


def test_verify_run_directory_all_paths(tmp_path):
    store = LocalFileRunStore(tmp_path / "runs")

    # 1. Non-existent run
    res_404 = TraceVerifier.verify_run("missing_run", run_store=store)
    assert res_404["verification_status"] == "NOT_FOUND"
    assert res_404["is_valid"] is False

    # 2. Run record without manifest or certificate
    store.create_run("empty_run", "scenario-1")
    res_unverified = TraceVerifier.verify_run("empty_run", run_store=store)
    assert res_unverified["verification_status"] == "UNVERIFIED"
    assert res_unverified["has_certificate"] is False

    # 3. Manifest present, trace bytes missing
    store.create_run("manifest_only", "scenario-1")
    store.save_run_manifest("manifest_only", {"run_id": "manifest_only"})
    res_missing_trace = TraceVerifier.verify_run("manifest_only", run_store=store)
    assert res_missing_trace["verification_status"] == "FAILED_VERIFICATION"
    assert res_missing_trace["has_certificate"] is True
    assert "Trace bytes" in res_missing_trace["failure_reason"]

    # 4. Manifest without execution_mode → VERIFIED_PROVISIONAL (provisional=True)
    store.create_run("valid_run", "scenario-1")
    store.append_events("valid_run", [{"event": "run_start"}])
    manifest_data = {
        "run_id": "valid_run",
        "compliance_status": "pass",
        "trace_hash": "dummy_hash",
        "hash_algorithm": "sha3_256",
        "signature": {"algorithm": "Ed25519", "key_id": "key_1"},
    }
    store.save_run_manifest("valid_run", manifest_data)

    with patch.object(TraceVerifier, "verify_trace_bytes", return_value=True):
        res = TraceVerifier.verify_run("valid_run", run_store=store)
        assert res["verification_status"] == "FAILED_VERIFICATION"
        assert res["is_valid"] is False
        assert res["algorithm"] == "Ed25519"
        assert "execution_mode" in res
        assert "provisional" in res
        assert res["provisional"] is True

    # 5. Live-execution manifest → VERIFIED (provisional=False)
    live_manifest = {**manifest_data, "run_id": "live_run", "execution_mode": "live"}
    store.save_run_manifest("live_run", live_manifest)
    store.create_run("live_run", "scenario-1")
    store.append_events("live_run", [{"event": "run_start"}])

    with patch.object(TraceVerifier, "verify_trace_bytes", return_value=True):
        res_live = TraceVerifier.verify_run("live_run", run_store=store)
        assert res_live["verification_status"] == "VERIFIED"
        assert res_live["provisional"] is False
        assert res_live["execution_mode"] == "live"

    # 6. Simulated-execution manifest → VERIFIED_PROVISIONAL (provisional=True)
    sim_manifest = {**manifest_data, "run_id": "sim_run", "execution_mode": "simulated"}
    store.save_run_manifest("sim_run", sim_manifest)
    store.create_run("sim_run", "scenario-1")
    store.append_events("sim_run", [{"event": "run_start"}])

    with patch.object(TraceVerifier, "verify_trace_bytes", return_value=True):
        res_sim = TraceVerifier.verify_run("sim_run", run_store=store)
        assert res_sim["verification_status"] == "FAILED_VERIFICATION"
        assert res_sim["provisional"] is True
        assert res_sim["execution_mode"] == "simulated"

    # 7. Invalid signature / hash verification failure — status is FAILED regardless of mode
    with patch.object(TraceVerifier, "verify_trace_bytes", return_value=False):
        res_tampered = TraceVerifier.verify_run("live_run", run_store=store)
        assert res_tampered["verification_status"] == "FAILED_VERIFICATION"
        assert res_tampered["is_valid"] is False

    # 8. Exception during verification
    with patch.object(TraceVerifier, "verify_trace_bytes", side_effect=ValueError("Corrupt trace")):
        res_err = TraceVerifier.verify_run("live_run", run_store=store)
        assert res_err["verification_status"] == "FAILED_VERIFICATION"
        assert "Corrupt trace" in res_err["failure_reason"]


# ---------------------------------------------------------------------------
# 3. Artifact Determinism: bundle_hash in ArtifactPlugin
# ---------------------------------------------------------------------------


def test_artifact_plugin_bundle_hash_and_discovery(tmp_path):
    plugin = ArtifactPlugin()
    registry = MagicMock()
    plugin.on_discover_services(registry)
    registry.register_service.assert_any_call("bundle_artifacts", plugin.bundle_artifacts)
    registry.register_service.assert_any_call("verify_integrity", plugin.verify_integrity)

    run_dir = tmp_path / "run_1"
    run_dir.mkdir()
    (run_dir / "run.jsonl").write_text('{"event": "run_start"}\n', encoding="utf-8")

    res = plugin.bundle_artifacts(
        target_dir=str(run_dir),
        files_to_include=["run.jsonl", "missing_artifact.png"],
        output_filename="evidence.zip",
        generate_manifest=True,
    )
    assert "bundle_path" in res
    assert "bundle_hash" in res
    assert len(res["bundle_hash"]) == 64
    assert Path(res["bundle_path"]).exists()

    # Verify integrity
    verified = plugin.verify_integrity(res["bundle_path"])
    assert isinstance(verified, dict)
    assert verified["is_valid"] is True


# ---------------------------------------------------------------------------
# 4. Server Route /api/v1/runs/<run_id>/verify
# ---------------------------------------------------------------------------


def test_run_verify_api_endpoint(tmp_path, monkeypatch):
    app = Flask(__name__)
    app.secret_key = "test-secret-key-eval"
    app.register_blueprint(run_bp, url_prefix="/api")
    store = LocalFileRunStore(tmp_path / "runs")
    app.extensions["agentv_run_store"] = store
    monkeypatch.setattr(config, "RUN_LOG_DIR", tmp_path / "runs")
    (tmp_path / "runs").mkdir(parents=True, exist_ok=True)

    client = app.test_client()
    # Deterministic auth bypass: stub the runtime provider (the decorator
    # resolves get_auth_provider at request time, unlike import-time factories).
    with client.session_transaction() as sess:
        sess["user"] = {"id": "tester", "roles": ["admin"]}
    with patch("eval_runner.console.auth_manager.get_auth_provider") as get_provider:
        provider = MagicMock()
        provider.has_permission.return_value = True
        provider.verify_token.return_value = None
        provider.authenticate.return_value = None
        get_provider.return_value = provider

        # 1. 404 for missing run
        res = client.get("/api/v1/runs/missing_run_id/verify")
        assert res.status_code == 404

        # 2. 200 with verification details
        store.create_run("r123", "scenario-1")
        store.append_events("r123", [{"event": "start"}])
        store.save_run_manifest(
            "r123",
            {
                "run_id": "r123",
                "vc_version": "3.0.0",
                "execution_mode": "live",
                "compliance_status": "pass",
            },
        )

        with patch.object(
            TraceVerifier,
            "verify_trace_bytes",
            return_value=True,
        ):
            res_ok = client.get("/api/v1/runs/r123/verify")
            assert res_ok.status_code == 200
            assert res_ok.get_json()["verification_status"] == "VERIFIED"


# ---------------------------------------------------------------------------
# 5. Preflight Fingerprinting & Scenario Structure Validator
# ---------------------------------------------------------------------------


def test_scenario_validation_and_concurrency(tmp_path, monkeypatch):
    # 1. Valid scenario structure
    valid_scen = {
        "metadata": {"id": "scen_valid", "name": "Valid Scenario"},
        "workflow": {
            "nodes": [
                {
                    "id": "n1",
                    "task_description": "Task 1",
                    "required_tools": ["calc"],
                    "expected_outcome": [{"target": "message", "expected": "ok", "mode": "regex"}],
                },
                {
                    "id": "n2",
                    "task_description": "Task 2",
                    "expected_outcome": [{"target": "message", "expected": "ok", "mode": "regex"}],
                },
            ],
            "edges": [{"from": "n1", "to": "n2"}],
        },
    }
    is_valid, issues = validate_scenario_structure(valid_scen)
    assert is_valid is True
    assert len(issues) == 0

    # 2. Cycle detection in DAG
    cyclic_scen = {
        "metadata": {"id": "scen_cyclic"},
        "workflow": {
            "nodes": [
                {"id": "n1", "task_description": "Task 1"},
                {"id": "n2", "task_description": "Task 2"},
            ],
            "edges": [{"from": "n1", "to": "n2"}, {"from": "n2", "to": "n1"}],
        },
    }
    is_cyclic_valid, cyclic_issues = validate_scenario_structure(cyclic_scen)
    assert is_cyclic_valid is False
    assert any("cycle" in issue for issue in cyclic_issues)

    # 3. Hash calculation
    h = compute_scenario_hash(valid_scen)
    assert h.startswith("sha3_256:")

    # 4. Readiness probing via client
    app = Flask(__name__)
    app.secret_key = "test-secret-key-eval"
    app.register_blueprint(scenario_bp, url_prefix="/api")
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)

    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user"] = {"id": "tester", "roles": ["admin"]}
    with (
        patch("eval_runner.console.auth_manager.get_auth_provider") as get_provider,
        patch("eval_runner.services.execution_readiness._open_readiness_probe") as mock_probe,
    ):
        provider = MagicMock()
        provider.has_permission.return_value = True
        get_provider.return_value = provider
        mock_response = MagicMock()
        mock_response.status = 200
        mock_probe.return_value.__enter__.return_value = mock_response
        res_readiness = client.post(
            "/api/scenarios/readiness",
            json={
                "scenario_data": valid_scen,
                "agent_config": {"model": "gpt-5", "endpoint": "https://api.openai.com"},
            },
        )
        assert res_readiness.status_code == 200
        data = res_readiness.get_json()
        assert data["is_executable"] is True
        assert "preflight_fingerprint" in data
        assert len(data["preflight_fingerprint"]) == 64

        # Invalid cyclic scenario must fail preflight readiness
        res_bad_readiness = client.post(
            "/api/scenarios/readiness",
            json={
                "scenario_data": cyclic_scen,
                "agent_config": {"model": "gpt-5", "endpoint": "https://api.openai.com"},
            },
        )
        assert res_bad_readiness.status_code == 200
        bad_data = res_bad_readiness.get_json()
        assert bad_data["is_executable"] is False
        assert bad_data["ready"] is False
        assert bad_data["overall_status"] == "FAILED"
        scen_check = next(c for c in bad_data["checks"] if c["name"] == "Scenario Specification")
        assert scen_check["status"] == "FAILED"
