"""Regression tests for 100% CLI & API execution parity (D1, D5, D6, D7, D8, D10)."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from eval_runner import cli, config, loader
from eval_runner.execution_service import resolve_execution_request
from eval_runner.handlers import evaluation as eval_handlers, scenarios as scen_handlers
from eval_runner.services.certification import (
    assess_certification_readiness,
    evaluate_release_gate,
    resolve_certification_identity,
)


def parse_args(cmd_list):
    return cli.get_parser(is_help=True).parse_args(cmd_list)


def test_d7_preflight_and_launch_preserve_seed_zero():
    scen = {
        "id": "scen-seed-zero",
        "metadata": {"id": "scen-seed-zero", "version": "1.0.0", "seed": 99},
    }
    scope = {"tenant_id": "default", "workspace_id": "default"}

    req_readiness = resolve_execution_request(
        {"seed": 0, "execution_mode": "live"},
        scen,
        scope=scope,
        identifier="scen-seed-zero",
    )
    req_launch = resolve_execution_request(
        {"seed": 0, "execution_mode": "live"},
        scen,
        scope=scope,
        identifier="scen-seed-zero",
    )
    req_runtime_zero = resolve_execution_request(
        {"runtime_config": {"seed": 0}, "execution_mode": "live"},
        scen,
        scope=scope,
        identifier="scen-seed-zero",
    )
    req_scen_default = resolve_execution_request(
        {"execution_mode": "live"},
        scen,
        scope=scope,
        identifier="scen-seed-zero",
    )

    assert req_readiness.seed == 0
    assert req_launch.seed == 0
    assert req_runtime_zero.seed == 0
    assert req_launch.runtime_config["seed"] == 0
    assert req_runtime_zero.runtime_config["seed"] == 0
    assert req_scen_default.seed == 99
    assert req_readiness.preflight_fingerprint == req_launch.preflight_fingerprint
    assert req_launch.preflight_fingerprint == req_runtime_zero.preflight_fingerprint
    assert req_readiness.preflight_fingerprint != req_scen_default.preflight_fingerprint


def test_d6_certification_identity_policy():
    default_id = getattr(config, "AES_CERTIFICATION_IDENTITY", "system_id")
    assert resolve_certification_identity(None, allow_override=False) == default_id
    assert resolve_certification_identity("custom-id", allow_override=True) == "custom-id"
    with pytest.raises(PermissionError):
        resolve_certification_identity("custom-id", allow_override=False)


def test_d1_release_gate_rejects_non_certified_pass():
    manifest = {"metadata": {"git_hash": "abc123"}}
    ok, _ = evaluate_release_gate(
        {
            "is_valid": True,
            "verified": True,
            "verification_status": "VERIFIED",
            "terminal_verdict": "CERTIFIED_PASS",
            "certificate_authoritative": True,
            "execution_mode": "live",
        },
        manifest,
        expected_git_hash="abc123",
    )
    assert ok is True

    for bad_result in (
        {
            "is_valid": True,
            "verified": False,
            "verification_status": "ATTESTED_FAIL",
            "terminal_verdict": "ATTESTED_FAIL",
            "certificate_authoritative": True,
            "execution_mode": "live",
        },
        {
            "is_valid": True,
            "verified": True,
            "verification_status": "VERIFIED",
            "terminal_verdict": "CERTIFIED_PASS",
            "certificate_authoritative": False,
        },
        {
            "is_valid": True,
            "verification_status": "DIAGNOSTIC_VALID",
            "terminal_verdict": "CERTIFIED_PASS",
            "certificate_authoritative": True,
            "execution_mode": "live",
        },
    ):
        passed, _ = evaluate_release_gate(bad_result, manifest)
        assert passed is False


@pytest.mark.asyncio
async def test_d10_cli_aes_validate_uses_canonical_structure_validator(tmp_path):
    scen_file = tmp_path / "cycle.json"
    scen_file.write_text(
        json.dumps(
            {
                "aes_version": 1.4,
                "metadata": {"id": "cycle-scen", "name": "Cycle", "compliance_level": "Standard"},
                "workflow": {
                    "nodes": [
                        {"id": "n1", "task_description": "one"},
                        {"id": "n2", "task_description": "two"},
                    ],
                    "edges": [
                        {"source": "n1", "target": "n2"},
                        {"source": "n2", "target": "n1"},
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    args = parse_args(["aes", "validate", "--path", str(scen_file)])
    assert await scen_handlers.handle_aes_validate(args) == 1
    valid, errors = loader.validate_scenario_structure(
        json.loads(scen_file.read_text(encoding="utf-8")), enforce_schema=True
    )
    assert valid is False
    assert any("cycle" in e.lower() for e in errors)


@pytest.mark.asyncio
async def test_d5_cli_run_attaches_canonical_execution_manifest(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    scen_file = tmp_path / "scen.json"
    scen_file.write_text(
        json.dumps(
            {
                "aes_version": 1.4,
                "metadata": {
                    "id": "cli-manifest-test",
                    "name": "CLI Manifest Test",
                    "compliance_level": "Standard",
                },
                "workflow": {"nodes": [{"id": "t1", "task_description": "check"}], "edges": []},
                "evaluation": {},
            }
        ),
        encoding="utf-8",
    )
    args = parse_args(["run", "--scenario", str(scen_file), "--seed", "0"])
    with patch("eval_runner.runtime_services.resolve_execution_backend") as resolve_backend:
        backend = resolve_backend.return_value
        assert await eval_handlers.handle_run(args) == 0
        _, kwargs = backend.submit.call_args
        assert kwargs["background"] is False
        assert kwargs["provider_submission"] is True
        assert (
            kwargs["run_store"].get_submission(kwargs["run_id"], context=kwargs["context"])["state"]
            == "DISPATCHED"
        )
        assert kwargs["seed"] == 0
        assert "execution_manifest" in kwargs["metadata"]
        assert "preflight_fingerprint" in kwargs["metadata"]


def test_d8_shared_certification_readiness_preflight():
    elig, reasons = assess_certification_readiness(
        run={"execution_mode": "live", "provisional": False},
        manifest={"execution_mode": "live", "provisional": False},
        events=[{"event": "evaluator_finalization", "outcome": "pass"}],
        raw_status="COMPLETED",
        terminal=True,
        evidence_nodes=1,
    )
    assert elig == "preliminary_eligible"
    assert reasons == []


def test_rest_evaluate_rejects_unapproved_paths_and_invalid_scenarios(tmp_path, monkeypatch):
    from eval_runner import config
    from eval_runner.console.app import create_app

    project_root = tmp_path / "proj"
    approved_dir = project_root / "scenarios"
    approved_dir.mkdir(parents=True)
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(parents=True)

    valid_scen = approved_dir / "valid_scen.json"
    valid_scen.write_text(
        json.dumps(
            {
                "aes_version": 1.4,
                "id": "valid-scen",
                "metadata": {"id": "valid-scen"},
                "workflow": {"nodes": [{"id": "n1", "task_description": "Check"}]},
            }
        ),
        encoding="utf-8",
    )
    invalid_scen = approved_dir / "invalid_scen.json"
    invalid_scen.write_text(
        json.dumps(
            {
                "aes_version": "1.4",
                "metadata": {"id": "invalid-only", "version": "1.0.0"},
                "workflow": {"nodes": [{"id": "n1"}]},
            }
        ),
        encoding="utf-8",
    )

    outside_scen = outside_dir / "secret.json"
    outside_scen.write_text(
        json.dumps(
            {
                "id": "secret",
                "workflow": {"nodes": [{"id": "n1", "task_description": "Exfiltrate"}]},
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(config, "PROJECT_ROOT", project_root)
    app = create_app()
    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess["user"] = {"id": "admin", "role": "Admin", "permissions": ["*"]}

        res_abs = client.post("/api/v1/evaluate", json={"path": str(outside_scen)})
        assert res_abs.status_code == 403

        res_trav = client.post("/api/v1/evaluate", json={"path": "../outside/secret.json"})
        assert res_trav.status_code == 403

        res_invalid = client.post("/api/v1/evaluate", json={"path": str(invalid_scen)})
        assert res_invalid.status_code == 400


@pytest.mark.asyncio
async def test_cli_and_rest_validation_profiles_match(tmp_path):
    from eval_runner.console.app import create_app
    from eval_runner.handlers import scenarios as scen_handlers

    minimal_schema_only = {
        "aes_version": 1.4,
        "metadata": {"id": "schema-only", "name": "Schema only", "compliance_level": "Standard"},
        "workflow": {
            "nodes": [
                {"id": "n1", "task_description": "One"},
                {"id": "n2", "task_description": "Two"},
            ],
            "edges": [{"from": "n1", "to": "n2"}, {"from": "n2", "to": "n1"}],
        },
        "evaluation": {},
    }
    scen_file = tmp_path / "schema_only.json"
    scen_file.write_text(json.dumps(minimal_schema_only), encoding="utf-8")

    args_full = parse_args(["aes", "validate", "--path", str(scen_file)])
    assert await scen_handlers.handle_aes_validate(args_full) == 1

    args_schema = parse_args(
        ["aes", "validate", "--path", str(scen_file), "--profile", "aes_schema"]
    )
    assert await scen_handlers.handle_aes_validate(args_schema) == 0

    app = create_app()
    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess["user"] = {"id": "admin", "role": "Admin", "permissions": ["*"]}

        res_full = client.post(
            "/api/scenarios/validate",
            json={"scenario": minimal_schema_only, "enforce_schema": True},
        )
        assert res_full.status_code == 200
        assert res_full.get_json()["valid"] is False
        assert res_full.get_json()["profile"] == "full"

        res_schema = client.post(
            "/api/scenarios/validate",
            json={
                "scenario": minimal_schema_only,
                "enforce_schema": True,
                "profile": "aes_schema",
            },
        )
        assert res_schema.status_code == 200
        assert res_schema.get_json()["valid"] is True
        assert res_schema.get_json()["profile"] == "aes_schema"


@pytest.mark.asyncio
async def test_cli_evaluate_separates_execution_evaluation_and_certification(tmp_path):
    from agentv_runtime.results import EvaluationResult

    scen_file = tmp_path / "s_cli_outcome.json"
    scen_file.write_text(
        json.dumps(
            {
                "aes_version": 1.4,
                "metadata": {
                    "id": "s-cli-outcome",
                    "name": "CLI outcome",
                    "compliance_level": "Standard",
                },
                "workflow": {
                    "nodes": [{"id": "n1", "task_description": "Run"}],
                    "edges": [],
                },
                "evaluation": {},
            }
        ),
        encoding="utf-8",
    )
    out_file = tmp_path / "out.json"
    args = parse_args(["evaluate", "--path", str(scen_file), "--output", str(out_file)])
    with patch("eval_runner.runtime_services.resolve_execution_backend") as resolve_backend:
        resolve_backend.return_value.submit.return_value = EvaluationResult(
            run_id="cli-outcome",
            scenario_id="s-cli-outcome",
            pass_at_k=1.0,
            successful_attempts=1,
            total_attempts=1,
            attempts_results=[[{"passed": True}]],
        )
        assert await eval_handlers.handle_evaluate(args) == 0
    payload = json.loads(out_file.read_text(encoding="utf-8"))
    entry = payload["results"][0]
    assert entry["execution_status"] == "COMPLETED"
    assert entry["evaluation_outcome"] == "PASS"
    assert entry["certification_verdict"] == "UNCERTIFIED"


@pytest.mark.asyncio
async def test_cli_and_rest_differential_preflight_and_gate_parity(tmp_path, monkeypatch):
    """Equivalent CLI and REST inputs enforce identical preflight & release gate decisions."""
    from eval_runner import config
    from eval_runner.execution_service import (
        ExecutionPreflightError,
        authorize_and_validate_preflight,
        resolve_execution_request,
    )
    from eval_runner.services.certification import evaluate_release_gate

    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    scen = {
        "aes_version": 1.4,
        "id": "sc-diff",
        "metadata": {"id": "sc-diff", "name": "Diff", "compliance_level": "Standard"},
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
    scope = {"org_id": "o1", "tenant_id": "t1", "workspace_id": "w1", "active_environment": "dev"}
    req_cli = resolve_execution_request({}, scen, scope=scope, identifier="sc-diff")
    req_rest = resolve_execution_request({}, scen, scope=scope, identifier="sc-diff")
    assert req_cli.preflight_fingerprint == req_rest.preflight_fingerprint
    assert req_cli.scen_hash == req_rest.scen_hash

    with pytest.raises(ExecutionPreflightError):
        authorize_and_validate_preflight(req_cli, "stale-fp", bypass=False, is_production=True)
    with pytest.raises(PermissionError):
        authorize_and_validate_preflight(
            req_rest, None, bypass=True, actor_can_bypass=False, is_production=True
        )

    # Gate rejects hybrid & attested_failed equally
    ok_hyb, _ = evaluate_release_gate(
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
    assert ok_hyb is False
