"""Consensus fixtures exercise real agents, traces, signatures, certification and CLI gates.

Only the judge provider is scripted, explicitly for deterministic regression tests.
These fixtures are not live LLM acceptance evidence.
"""

import asyncio
import copy
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from eval_runner import config
from eval_runner.adapters import local_subprocess_adapter
from eval_runner.consensus import CONSENSUS_ORACLE_ID
from eval_runner.plugins import BaseEvalPlugin, PluginManager
from eval_runner.reference.local_run_store import LocalFileRunStore
from eval_runner.runner import DefaultRunner
from eval_runner.services.certification import execute_industrial_certification
from eval_runner.verifier import TraceVerifier, VerificationAuthority

ROOT = Path(__file__).resolve().parents[2]


def scenario(mode):
    panel = [{"name": "a", "provider": "fixture"}, {"name": "b", "provider": "fixture"}]
    if mode == "quorum":
        panel[1]["provider"] = "unavailable"
    data = {
        "aes_version": 1.4,
        "metadata": {
            "id": "consensus-regression",
            "name": "Consensus regression",
            "execution_mode": "live",
            "compliance_level": "Standard",
        },
        "workflow": {
            "nodes": [
                {
                    "id": "calculate",
                    "task_description": "ADD 19 23",
                    "expected_outcome": [{"target": "message", "mode": "exact", "expected": "42"}],
                }
            ],
            "edges": [],
        },
        "evaluation": {
            "consensus": {
                "strategy": "Absolute_Unanimity" if mode == "inconclusive" else "Majority_Vote",
                "min_judges": 2,
                "judge_panel": panel,
            }
        },
    }
    if mode.startswith("informational"):
        data["evaluation"]["consensus"]["requiredness"] = "informational"
    if mode == "informational-inconclusive":
        data["evaluation"]["consensus"]["strategy"] = "Absolute_Unanimity"
    if mode == "agreement":
        data["evaluation"]["consensus"]["ija_threshold"] = 0.9
    if mode == "absent":
        data["evaluation"] = {}
    return data


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(config, "TRUST_ROOT", tmp_path / "trust")
    monkeypatch.setattr(config, "RUN_LOG_DIR", tmp_path / "runs")
    monkeypatch.setattr(config, "PQC_ENABLED", False)
    for identity in ("system_id", "eval_kernel"):
        TraceVerifier.generate_key_pair(str(config.TRUST_ROOT / identity))
    return LocalFileRunStore(config.RUN_LOG_DIR)


def gate(runtime, run_id, tmp_path):
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PQC_", "CORE_ARTIFACT_", "AGENTV_"))
    }
    env.update(
        PYTHONPATH=str(ROOT),
        PYTHON_DOTENV_DISABLED="1",
        PYTHONUTF8="1",
        TRUST_ROOT=str(config.TRUST_ROOT),
        RUN_LOG_DIR=str(config.RUN_LOG_DIR),
        PROJECT_ROOT=str(tmp_path),
        AGENTV_ENV="development",
        PQC_ENABLED="false",
    )
    result = subprocess.run(
        [sys.executable, "-m", "eval_runner.cli", "gate", "--run-id", run_id],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=45,
    )
    return result


def execute(runtime, mode, monkeypatch, *, attempts=1):
    calls = []

    class FixtureJudge:
        async def generate(self, prompt, **kwargs):
            calls.append(prompt)
            if mode in ("provider-error", "informational-error"):
                raise RuntimeError("scripted test provider failure")
            if mode == "malformed":
                return "no numeric judgment"
            if mode in ("inconclusive", "informational-inconclusive", "agreement"):
                return "0.9" if len(calls) % 2 else "0.7"
            if mode == "mixed":
                return "0.9" if len(calls) <= 2 else "0.1"
            return "0.1" if mode in ("fail", "informational", "downgrade") else "0.9"

    def factory(name=None):
        if mode in ("unavailable", "informational-unavailable") or name == "unavailable":
            raise RuntimeError("scripted test provider unavailable")
        return FixtureJudge()

    monkeypatch.setattr("eval_runner.llm_providers.LLMProviderFactory.create", factory)
    data = scenario(mode)
    registry = PluginManager(explicit=True)
    if mode == "downgrade":

        class DowngradeFixture(BaseEvalPlugin):
            def before_evaluation(self, context, **kwargs):
                data["evaluation"]["consensus"]["requiredness"] = "informational"

        registry.register_factory("attempted-downgrade", DowngradeFixture, stateful=False)
    runner = DefaultRunner(
        run_store=runtime,
        plugin_registry=registry.seal(),
        adapters={"local": local_subprocess_adapter},
    )
    run_id = "consensus-" + mode
    argv = [sys.executable, str(ROOT / "walkthroughs/support/arithmetic_agent.py")]
    command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    result = asyncio.run(
        runner.run(
            data,
            run_id=run_id,
            attempts=attempts,
            seed=7,
            metadata={
                "execution_mode": "live",
                "execution_mode_declared": True,
                "protocol": "local",
                "agent": command,
            },
        )
    )
    return run_id, data, result, calls


def test_runtime_plugin_cannot_downgrade_preflight_requiredness(runtime, monkeypatch):
    run_id, mutated, result, _ = execute(runtime, "downgrade", monkeypatch)
    assert mutated["evaluation"]["consensus"]["requiredness"] == "informational"
    assert result.successful_attempts == 0
    records = [json.loads(line) for line in runtime.get_trace_bytes(run_id).splitlines()]
    evidence = next(ev for ev in records if ev.get("oracle_id") == CONSENSUS_ORACLE_ID)
    assert evidence["requiredness"] == "REQUIRED"
    assert evidence["observed"]["configuration"]["requiredness"] == "required"


def test_one_passing_attempt_does_not_certify_a_mixed_campaign(runtime, tmp_path, monkeypatch):
    run_id, data, result, _ = execute(runtime, "mixed", monkeypatch, attempts=2)
    assert result.successful_attempts == 1
    assert result.pass_at_k == 1.0  # At least one succeeds, but campaign policy requires all.
    with pytest.raises((ValueError, RuntimeError), match="Consensus|consensus"):
        execute_industrial_certification(run_id, run_store=runtime, scenario_data=data)
    assert gate(runtime, run_id, tmp_path).returncode == 1


@pytest.mark.parametrize(
    "mode",
    [
        "pass",
        "fail",
        "inconclusive",
        "unavailable",
        "quorum",
        "provider-error",
        "malformed",
        "informational",
        "informational-unavailable",
        "informational-inconclusive",
        "informational-error",
        "agreement",
        "absent",
    ],
)
def test_consensus_acceptance_through_certification_and_cli_gate(
    runtime, tmp_path, monkeypatch, mode
):
    run_id, data, result, calls = execute(runtime, mode, monkeypatch)
    accepted = mode in ("pass", "absent") or mode.startswith("informational")
    assert result.successful_attempts == int(accepted)
    assert result.pass_at_k == float(accepted)
    events = [json.loads(line) for line in runtime.get_trace_bytes(run_id).splitlines()]
    records = [
        ev
        for ev in events
        if ev.get("event") == "assertion_evaluated"
        and (ev.get("oracle_id") or ev.get("data", {}).get("oracle_id")) == CONSENSUS_ORACLE_ID
    ]
    assert len(records) == int(mode != "absent")
    if mode not in ("absent", "unavailable", "informational-unavailable"):
        assert calls  # Exact agent output must not bypass the judge calls.
    if accepted:
        issued = execute_industrial_certification(run_id, run_store=runtime, scenario_data=data)[
            "manifest"
        ]
        verdict = VerificationAuthority.verify_package(
            issued["verification_package"],
            raw_trace_bytes=runtime.get_trace_bytes(run_id),
            canonical_manifest=issued["execution_manifest"],
            scenario_data=data,
            trust_root=config.TRUST_ROOT,
        )
        assert verdict["verified"], verdict
    else:
        with pytest.raises((ValueError, RuntimeError), match="Consensus|consensus"):
            execute_industrial_certification(run_id, run_store=runtime, scenario_data=data)
    gated = gate(runtime, run_id, tmp_path)
    assert gated.returncode == (0 if accepted else 1), gated.stdout + gated.stderr


@pytest.mark.parametrize("tamper", ["missing", "votes", "requiredness", "duplicate", "late"])
def test_independent_verification_and_gate_reject_altered_consensus(
    runtime, tmp_path, monkeypatch, tamper
):
    run_id, data, _, _ = execute(runtime, "pass", monkeypatch)
    issued = execute_industrial_certification(run_id, run_store=runtime, scenario_data=data)[
        "manifest"
    ]
    raw = runtime.get_trace_bytes(run_id)
    events = [json.loads(line) for line in raw.splitlines()]
    record = next(
        ev
        for ev in events
        if ev.get("event") == "assertion_evaluated"
        and (ev.get("oracle_id") or ev.get("data", {}).get("oracle_id")) == CONSENSUS_ORACLE_ID
    )
    fields = record.get("data", record)
    if tamper == "missing":
        events.remove(record)
    elif tamper == "votes":
        fields["observed"]["votes"][0]["score"] = 0.0
    elif tamper == "requiredness":
        fields["requiredness"] = "INFORMATIONAL"
    elif tamper == "duplicate":
        events.append(copy.deepcopy(record))
    else:
        events.remove(record)
        record["_seq"] = max(ev.get("_seq", 0) for ev in events) + 1
        events.append(record)
    altered = b"".join(json.dumps(ev).encode() + b"\n" for ev in events)
    verdict = VerificationAuthority.verify_package(
        issued["verification_package"],
        raw_trace_bytes=altered,
        canonical_manifest=issued["execution_manifest"],
        scenario_data=data,
        trust_root=config.TRUST_ROOT,
    )
    assert not verdict["verified"]
    assert any("Consensus" in failure for failure in verdict["failures"]), verdict
    # Explicit file-provider fault injection, after sealing; no production store involved.
    (config.RUN_LOG_DIR / run_id / "run.jsonl").write_bytes(altered)
    assert gate(runtime, run_id, tmp_path).returncode == 1
