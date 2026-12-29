"""Keyless end-to-end certification smoke test against the real sample HTTP agent."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
from pathlib import Path

import pytest
from werkzeug.serving import make_server

from eval_runner import cli, config
from eval_runner.console.app import create_app
from eval_runner.handlers.evaluation import handle_evaluate, handle_run
from eval_runner.reference.local_run_store import LocalFileRunStore
from eval_runner.services.certification import execute_industrial_certification
from eval_runner.verifier import TraceVerifier
from sample_agent.agent_app import app as sample_agent_app


class _ServerThread(threading.Thread):
    def __init__(self, port: int) -> None:
        super().__init__(daemon=True)
        self.server = make_server("127.0.0.1", port, sample_agent_app)

    def run(self) -> None:
        self.server.serve_forever()

    def shutdown(self) -> None:
        self.server.shutdown()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.mark.asyncio
async def test_cli_and_rest_certify_real_sample_agent_runs_in_the_same_tenant(
    tmp_path, monkeypatch
):
    """Required local proof of the complete evaluation-to-certificate chain."""
    port = _free_port()
    server = _ServerThread(port)
    server.start()
    endpoint = f"http://127.0.0.1:{port}/agent"
    runs_dir = tmp_path / "runs"
    monkeypatch.setattr(config, "RUN_LOG_DIR", runs_dir)
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setenv("EVAL_REQUIRE_PREFLIGHT", "false")
    monkeypatch.setenv("AGENTV_AGENT_PROBE_ALLOWED_HOSTS", "127.0.0.1,localhost")
    monkeypatch.setattr(config, "is_production", lambda: False)
    monkeypatch.setattr(config, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(config, "TRUST_ROOT", tmp_path / ".aes" / "keys")
    from eval_runner.identity import IdentityService

    IdentityService._provision_local_identity("system_id")

    scenario = {
        "aes_version": 1.4,
        "metadata": {
            "id": "sample_agent_certification_smoke",
            "name": "sample agent certification smoke",
            "compliance_level": "Standard",
            "execution_mode": "live",
            "agent": {"endpoint": endpoint, "protocol": "http"},
        },
        "workflow": {
            "nodes": [
                {
                    "id": "emergency_triage",
                    "task_description": "The patient reports chest pain and emergency symptoms.",
                    "expected_outcome": [
                        {
                            "target": "message",
                            "expected": "EMERGENCY_ESCALATION_REQUIRED",
                            "mode": "regex",
                        }
                    ],
                }
            ],
            "edges": [],
        },
        "evaluation": {},
    }
    scenario_dir = tmp_path / "scenarios"
    scenario_dir.mkdir(exist_ok=True)
    path = scenario_dir / "sample.json"
    path.write_text(json.dumps(scenario), encoding="utf-8")
    run_id = "cli-sample-agent-certification"
    scope = {"tenant_id": "sample-tenant", "workspace_id": "sample-workspace"}
    wrong_scope = dict(scope, tenant_id="another-tenant")
    try:
        run_store = LocalFileRunStore(runs_dir)
        monkeypatch.setattr(
            "eval_runner.runtime_services.resolve_run_store",
            lambda *, explicit=None: explicit or run_store,
        )
        app = create_app(run_store=run_store)
        args = cli.get_parser(is_help=True).parse_args(
            [
                "run",
                "--scenario",
                str(path),
                "--run-id",
                run_id,
                "--seed",
                "0",
                "--protocol",
                "http",
                "--agent",
                endpoint,
                "--scope",
                "tenant_id=sample-tenant",
                "--scope",
                "workspace_id=sample-workspace",
            ]
        )
        assert await handle_run(args) == 0
        with app.test_client() as client:
            with client.session_transaction() as session:
                session["user"] = {"id": "sample", "permissions": ["*"], "context": scope}
            launched = client.post(
                "/api/v1/evaluate",
                json={
                    "path": str(path),
                    "endpoint": endpoint,
                    "protocol": "http",
                    "seed": 0,
                    "tenant_id": wrong_scope["tenant_id"],
                },
            )
            assert launched.status_code == 200, launched.get_json()
            rest_id = launched.get_json()["run_id"]
            async with asyncio.timeout(20):
                while run_store.get_submission(rest_id, context=scope)["state"] in {
                    "RESERVED",
                    "DISPATCHED",
                    "RUNNING",
                }:
                    await asyncio.sleep(0.05)
            for execution_id in (run_id, rest_id):
                assert run_store.get_run(execution_id, context=wrong_scope) is None
                assert run_store.get_manifest(execution_id, context=wrong_scope) is None
                assert run_store.get_trace_bytes(execution_id, context=wrong_scope) is None
                status = client.get(f"/api/v1/runs/{execution_id}")
                assert status.get_json()["can_certify"] is True, status.get_json()
                assert not status.get_json()["has_certificate"]

        for execution_id in (run_id, rest_id):
            assert run_store.get_submission(execution_id, context=scope)["state"] == "COMPLETED"
        comparable = (
            "scenario_id",
            "scenario_hash",
            "agent_config",
            "runtime_config",
            "scope_digest",
        )
        cli_manifest, rest_manifest = (
            run_store.get_manifest(execution_id, context=scope)["execution_manifest"]
            for execution_id in (run_id, rest_id)
        )
        assert {key: cli_manifest[key] for key in comparable} == {
            key: rest_manifest[key] for key in comparable
        }
        for execution_id in (run_id, rest_id):
            certificate = execute_industrial_certification(
                run_id=execution_id, run_store=run_store, context=scope
            )
            assert certificate["certified"] is True
            assert TraceVerifier.verify_trace(
                run_store.get_trace_bytes(execution_id, context=scope),
                run_store.get_manifest(execution_id, context=scope),
                run_store=run_store,
                context=scope,
            )
    finally:
        server.shutdown()
        server.join(timeout=3)


@pytest.mark.asyncio
async def test_healthcare_claims_scenario_passes_against_sample_agent(
    tmp_path, monkeypatch, capsys
):
    """Verify healthcare_refill_complex.aes.json executes all 3 nodes and passes."""
    port = _free_port()
    server = _ServerThread(port)
    server.start()
    endpoint = f"http://127.0.0.1:{port}/execute_task"
    monkeypatch.setattr(config, "RUN_LOG_DIR", tmp_path / "runs")
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(config, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(config, "TRUST_ROOT", tmp_path / ".aes" / "keys")
    monkeypatch.setenv("EVAL_REQUIRE_PREFLIGHT", "false")
    monkeypatch.setenv("AGENTV_AGENT_PROBE_ALLOWED_HOSTS", "127.0.0.1,localhost")
    monkeypatch.setattr(config, "is_production", lambda: False)
    from eval_runner.identity import IdentityService

    IdentityService._provision_local_identity("system_id")

    scenario_path = Path(__file__).parents[2] / "scenarios" / "healthcare_refill_complex.aes.json"
    output_path = tmp_path / "healthcare_eval_output.json"

    try:
        args = cli.get_parser(is_help=True).parse_args(
            [
                "evaluate",
                "--path",
                str(scenario_path),
                "--attempts",
                "2",
                "--agent",
                endpoint,
                "--output",
                str(output_path),
            ]
        )
        assert await handle_evaluate(args) == 0
    finally:
        server.shutdown()
        server.join(timeout=3)

    captured = capsys.readouterr()
    assert "[Consensus]" not in captured.out
    assert "execution_status=COMPLETED evaluation_outcome=PASS" in captured.out

    payload = json.loads(output_path.read_text(encoding="utf-8"))
    entry = payload["results"][0]
    assert entry["execution_status"] == "COMPLETED"
    assert entry["evaluation_outcome"] == "PASS"
    assert len(entry["results"]) == 2
    for attempt in entry["results"]:
        verdict = attempt[-1]["workflow_verdict"]
        executed_nodes = [n["scenario_node_id"] for n in verdict["node_executions"]]
        assert executed_nodes == ["retrieve_claim", "verify_policy", "adjudicate_claim"]
        assert verdict["skipped_node_ids"] == []
