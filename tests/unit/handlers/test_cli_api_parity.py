"""Regression tests for 100% CLI & API execution parity (D1, D5, D6, D7, D8, D10)."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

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
    with patch("eval_runner.engine.run_evaluation", new_callable=AsyncMock) as mock_run:
        mock_run.return_value = []
        assert await eval_handlers.handle_run(args) == 0
        _, kwargs = mock_run.call_args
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
    assert elig == "eligible"
    assert reasons == []
