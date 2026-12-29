import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from eval_runner import config, loader, verifier
from eval_runner.handlers import analysis, environment, evaluation, scenarios

pytestmark = pytest.mark.trust_root("empty")


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["pass", "warning", "fail"])
async def test_mutation_cli_validation_controls_persistence(tmp_path, verdict):
    from types import SimpleNamespace

    baseline = tmp_path / "baseline.json"
    baseline.write_text('{"workflow": []}', encoding="utf-8")
    output = tmp_path / "mutant.json"
    args = SimpleNamespace(input=str(baseline), output=str(output), type="typo", seed=0)
    lint = {"status": verdict, "tier": "TEST", "score": 50, "warnings": [], "errors": []}
    with (
        patch(
            "eval_runner.mutations.mutator.mutate_scenario",
            return_value={
                "aes_version": 1.4,
                "industry": "generic",
                "evaluation": {},
                "metadata": {"id": "v", "name": "Variant", "compliance_level": "Standard"},
                "workflow": {"nodes": [], "edges": []},
            },
        ) as generate,
        patch(
            "eval_runner.linter.ScenarioLinter.lint_dict",
            return_value=lint,
        ),
    ):
        result = await scenarios.handle_mutate(args)
    assert result == (1 if verdict == "fail" else 0)
    assert output.exists() == (verdict != "fail")
    assert generate.call_args.kwargs["seed"] == 0


@pytest.fixture
def mock_config(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "RUN_LOG_DIR", tmp_path)
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(config, "REPORTS_DIR", tmp_path / "reports")
    (tmp_path / "reports").mkdir(exist_ok=True)
    return tmp_path


class MockArgs:
    def __init__(self, tmp_path=None, **kwargs):
        # Industrial Hardening: All paths must be relative to tmp_path
        # to prevent workspace pollution
        self.tmp = tmp_path
        self.path = str(tmp_path / "s.json") if tmp_path else "s.json"
        self.format = "json"
        self.limit = None
        self.attempts = 1
        self.run_id = "r1"
        self.per_run_logs = False
        self.master_log = False
        self.seed = None
        self.run_log_dir = None
        self.protocol = "http"
        self.agent = "a"
        self.plugin = []
        self.hash = None
        self.verify_ledger = False
        self.identity = None
        self.status = "pass"
        self.score = 1.0
        self.ttl = 30
        self.output = str(tmp_path / "o") if tmp_path else "o"
        self.dir = str(tmp_path / "d") if tmp_path else "d"
        self.aes_command = "validate"
        self.scenario_path = None
        self.target = "t"
        self.search = None
        self.refresh = False
        self.query = "q"
        self.input = tmp_path / "i" if tmp_path else Path("i")
        self.type = "typo"
        self.industry = "finance"
        self.model = "m"
        self.url = "u"
        self.pack = "p"
        self.id = "id"
        self.name = "n"
        self.description = "d"
        self.days = 7
        self.force = False
        self.registry = False
        self.scenario_command = "inspect"
        self.agent_cmd = "ls"
        self.scenario = "s"
        self.__dict__.update(kwargs)


@pytest.mark.asyncio
async def test_evaluation_coverage_pure(mock_config):
    tmp_path = mock_config
    scen = tmp_path / "s.json"
    scen.write_text("{}")

    # 1. handle_evaluate (Success, Empty, Failure)
    args = MagicMock(path=str(scen), export=str(mock_config / "exported.yaml"))
    with (
        patch("jsonschema.validators.Draft7Validator.validate"),
        patch("eval_runner.loader.load_dataset", return_value=[{"id": "s1"}]),
        patch("eval_runner.execution_service.submit_cli_evaluation", new_callable=AsyncMock),
        patch("eval_runner.handlers.evaluation.prepare_agent_env"),
    ):
        assert await evaluation.handle_evaluate(args) == 0

    # ❌ [Silent Failure Hardening] Empty dataset must return 1
    with patch("eval_runner.loader.load_dataset", return_value=[]):
        assert await evaluation.handle_evaluate(args) == 1

    with patch("eval_runner.loader.load_dataset", side_effect=Exception):
        assert await evaluation.handle_evaluate(args) == 1

    # 2. handle_run (local/socket)
    args = MockArgs(tmp_path, scenario=str(scen), protocol="local", agent_cmd="ls")
    with (
        patch("eval_runner.loader.load_scenario", return_value={}),
        patch(
            "eval_runner.execution_service.submit_cli_evaluation",
            return_value={"status": "COMPLETED", "run_id": "r1"},
        ),
        patch("eval_runner.handlers.evaluation.prepare_agent_env"),
    ):
        assert await evaluation.handle_run(args) == 0
        args.protocol = "socket"
        args.agent_socket = "0"
        assert await evaluation.handle_run(args) == 0

    # 3. handle_replay (Vault vs Master)
    run_id = "r_rep"
    vault = tmp_path / run_id
    vault.mkdir()
    (vault / "run.jsonl").write_text(json.dumps({"event": "run_start", "run_id": run_id}) + "\n")
    assert await evaluation.handle_replay(MockArgs(tmp_path, run_id=run_id)) == 0
    vault_m1 = tmp_path / "m1"
    vault_m1.mkdir()
    (vault_m1 / "run.jsonl").write_text(json.dumps({"event": "run_start", "run_id": "m1"}) + "\n")
    assert await evaluation.handle_replay(MockArgs(tmp_path, run_id="m1")) == 0
    assert await evaluation.handle_replay(MockArgs(tmp_path, run_id="MISSING")) == 1


@pytest.mark.asyncio
async def test_trust_protocols_pure(mock_config):
    tmp_path = mock_config
    run_id = "v1"
    run_dir = tmp_path / run_id
    run_dir.mkdir()
    (run_dir / "run.jsonl").write_text(
        '{"event": "run_start"}\n'
        '{"event": "summary_metrics", "metrics": {"success_rate": 1.0}}\n'
        '{"event": "run_end", "outcome": "pass"}\n'
    )
    manifest = {
        "run_id": run_id,
        "trace_hash": "h",
        "hash_algorithm": "sha3_256",
        "vc_version": "3.0.0",
    }
    (run_dir / "run_manifest.json").write_text(json.dumps(manifest))

    # 1. Verify
    with patch(
        "eval_runner.verifier.TraceVerifier.verify_run",
        return_value={"is_valid": True, "verification_status": "VERIFIED"},
    ):
        assert await evaluation.handle_verify(MockArgs(tmp_path, run_id=run_id)) == 0

    # 2. Gate (Success, Integrity Fail)
    cert_dir = tmp_path / "reports" / "certificates"
    cert_dir.mkdir(parents=True)
    vc_path = cert_dir / f"{run_id}_vc.json"
    vc_path.write_text(json.dumps(manifest))
    with patch(
        "eval_runner.verifier.TraceVerifier.verify_run",
        return_value={
            "is_valid": True,
            "verified": True,
            "verification_status": "VERIFIED",
            "terminal_verdict": "CERTIFIED_PASS",
            "certificate_authoritative": True,
            "execution_mode": "live",
        },
    ):
        assert await evaluation.handle_gate(MockArgs(tmp_path, run_id=run_id, hash=None)) == 0
    with patch(
        "eval_runner.verifier.TraceVerifier.verify_run",
        return_value={"is_valid": False, "verification_status": "FAILED"},
    ):
        assert await evaluation.handle_gate(MockArgs(tmp_path, run_id=run_id, hash=None)) == 1

    # 3. Certify
    with patch(
        "eval_runner.services.certification.execute_industrial_certification",
        return_value={"status": "certified", "run_id": run_id},
    ):
        assert await evaluation.handle_certify(MockArgs(tmp_path, run_id=run_id)) == 0


@pytest.mark.asyncio
async def test_analysis_coverage_pure(mock_config):
    tmp_path = mock_config
    run_id = "a1"
    # 1. Report/Explain/Calibrate
    with (
        patch("eval_runner.reporter.generate_html_report"),
        patch(
            "eval_runner.handlers.analysis._events_for_run", return_value=[{"event": "run_start"}]
        ),
        patch("eval_runner.handlers.analysis.explain_run"),
        patch("eval_runner.calibrator.run_calibration_events", return_value=0),
    ):
        assert await analysis.handle_report(MockArgs(tmp_path, run_id=run_id)) == 0
        assert await analysis.handle_explain(MockArgs(tmp_path, run_id=run_id)) == 0
        assert await analysis.handle_calibrate(MockArgs(tmp_path, run_id=run_id)) == 0

    # 2. Leaderboard/Taxonomy/Metrics
    with patch("eval_runner.leaderboard_generator.run_leaderboard"):
        assert await analysis.handle_leaderboard(MockArgs(tmp_path)) == 0
        assert await analysis.handle_taxonomy(MockArgs(tmp_path)) == 0
        assert await analysis.handle_list_metrics(MockArgs(tmp_path)) == 0


@pytest.mark.asyncio
async def test_scenarios_coverage_pure(mock_config):
    tmp_path = mock_config
    scen = tmp_path / "s.json"
    scen_data = {
        "aes_version": 1.4,
        "industry": "generic",
        "metadata": {"id": "id1", "name": "n1", "compliance_level": "Standard"},
        "workflow": {
            "nodes": [
                {
                    "id": "n1",
                    "task_description": "Evaluate the fixture",
                    "expected_outcome": [{"target": "message", "expected": "ok", "mode": "regex"}],
                }
            ],
            "edges": [],
        },
        "evaluation": {"metrics": []},
    }
    scen.write_text(json.dumps(scen_data))

    # 1. AES Validate
    with patch("jsonschema.validators.Draft7Validator.validate"):
        assert await scenarios.handle_aes_validate(MockArgs(tmp_path, path=str(scen))) == 0
        assert await scenarios.handle_aes_validate(MockArgs(tmp_path, path="MISSING")) == 1

    # 2. Inspect/Lint/List
    with patch("eval_runner.loader.load_scenario", return_value={}):
        assert await scenarios.handle_inspect(MockArgs(tmp_path, path=str(scen))) == 0
        assert await scenarios.handle_lint(MockArgs(tmp_path, target=str(scen))) == 0
        assert await scenarios.handle_list(MockArgs(tmp_path)) == 0

    # 3. Mutate/Spec-to-Eval/Drift
    input_file = tmp_path / "i.json"
    input_file.write_text("{}")
    with (
        patch("eval_runner.mutations.mutator.mutate_scenario", return_value={}),
        patch("eval_runner.spec_parser.parse_markdown_to_scenario", return_value={}),
        patch("eval_runner.drift_importer.import_trace_as_scenario", return_value={}),
    ):
        assert await scenarios.handle_mutate(MockArgs(tmp_path, input=str(input_file))) == 1
        assert await scenarios.handle_spec_to_eval(MockArgs(tmp_path, input=str(input_file))) == 0
        assert (
            await scenarios.handle_import_drift(
                MockArgs(
                    tmp_path,
                    input=str(input_file),
                    expectations=str(tmp_path / "e.json"),
                    scenario_id="s1",
                    execution_mode="live",
                )
            )
            == 0
        )


@pytest.mark.asyncio
async def test_environment_coverage_pure(mock_config):
    tmp_path = mock_config

    # 1. Analyze/Translate/Init
    input_p = tmp_path / "i.json"
    input_p.write_text("{}")
    with (
        patch("eval_runner.analyzer.analyze_repo"),
        patch("eval_runner.auto_translate.translate_to_scenario", return_value={}),
    ):
        assert await environment.handle_analyze(MockArgs(tmp_path, url="u")) == 0
        assert await environment.handle_auto_translate(MockArgs(tmp_path, input=input_p)) == 0
        assert await environment.handle_init(MockArgs(tmp_path)) == 0

    # 2. Plugins/Doctor/Cleanup
    with (
        patch("eval_runner.plugins.manager.load_plugins"),
        patch("eval_runner.doctor.run_doctor"),
        patch("eval_runner.cleaner.cleanup_traces"),
    ):
        assert await environment.handle_plugin_list(MockArgs(tmp_path)) == 0
        assert await environment.handle_doctor(MockArgs(tmp_path)) == 0
        assert await environment.handle_cleanup_runs(MockArgs(tmp_path)) == 0


def test_silent_failure_hardening_core(mock_config):
    # 1. Loader registry corruption detection
    bad_json = mock_config / "bad.json"
    bad_json.write_text("{invalid")
    with pytest.raises(RuntimeError, match="Registry Corruption"):
        # We need to ensure get_universal_registry crawls this file
        with patch("eval_runner.loader.get_internal_spec_root", return_value=mock_config):
            loader.get_universal_registry()

    # 2. Verifier rejects non-provider inputs without filesystem recovery.
    assert verifier.TraceVerifier.verify_trace("non", "existent") is False
