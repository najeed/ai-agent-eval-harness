import json
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from eval_runner import config
from eval_runner.handlers import evaluation, scenarios
from eval_runner.reference.local_run_store import LocalFileRunStore

pytestmark = pytest.mark.trust_root("empty")


@pytest.fixture
def mock_env_config(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(config, "RUN_LOG_DIR", tmp_path / "runs")
    monkeypatch.setattr(config, "REPORTS_DIR", tmp_path / "reports")
    (tmp_path / "runs").mkdir()
    (tmp_path / "reports" / "certificates").mkdir(parents=True)
    return tmp_path


@pytest.mark.asyncio
async def test_ensure_path_safe_failure(mock_env_config, capsys):
    # evaluation.py 31-33
    assert evaluation._ensure_path_safe("/outside/project") is False
    assert "Security Error" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_replay_uses_provider_events_without_vault_or_master_log(mock_env_config, capsys):
    provider = MagicMock()
    provider.get_events.return_value = [
        {"event": "run_start", "run_id": "run1", "scenario": "scenario-1"},
        {"event": "run_end", "status": "COMPLETED"},
    ]
    with patch("eval_runner.runtime_services.resolve_run_store", return_value=provider):
        assert await evaluation.handle_replay(MagicMock(run_id="run1")) == 0
    provider.get_events.assert_called_once_with("run1", offset=0, limit=10_000_000)
    assert "Reconstructing from Run ID: run1" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_prepare_agent_env_branches():
    # evaluation.py 73-80
    args = MagicMock(protocol="local", agent_cmd="my_cmd")
    evaluation.prepare_agent_env(args)
    assert os.environ.get("AGENT_LOCAL_CMD") == "my_cmd"

    args = MagicMock(protocol="socket", agent_socket="localhost:1234")
    evaluation.prepare_agent_env(args)
    assert os.environ.get("AGENT_SOCKET_ADDR") == "localhost:1234"


@pytest.mark.asyncio
async def test_load_plugins_error_handling(capsys):
    # evaluation.py 98-101
    with patch("eval_runner.plugins.manager.load", side_effect=Exception("Plugin Crash")):
        evaluation.load_plugins_from_args(MagicMock(plugin=["bad_plugin"]))
    assert "Warning: Failed to load plugin" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_handle_evaluate_full_flow(mock_env_config):
    # evaluation.py 107-172
    args = MagicMock(
        path="scenarios.json",
        run_log_dir=str(mock_env_config / "custom_logs"),
        per_run_logs=True,
        master_log=True,
        seed=0,
        format="json",
        plugin=[],
        protocol="http",
        agent="http://agent",
        execution_mode="live",
        attempts=2,
        run_id="test_run",
        output=None,
    )
    scenarios_list = [
        {
            "id": "s1",
            "title": "S1",
            "workflow": {"nodes": [{"id": "n1", "task_description": "Run"}]},
        },
        {
            "id": "s2",
            "workflow": {"nodes": [{"id": "n1", "task_description": "Run"}]},
        },
    ]
    with (
        patch("eval_runner.loader.load_dataset", return_value=scenarios_list),
        patch("eval_runner.runtime_services.resolve_execution_backend") as resolve_backend,
    ):
        backend = resolve_backend.return_value
        backend.submit.return_value = []
        assert await evaluation.handle_evaluate(args) == 0
        assert backend.submit.call_count == 2
        for call in backend.submit.call_args_list:
            assert call.kwargs["attempts"] == 2


@pytest.mark.asyncio
async def test_handle_run_full_flow(mock_env_config):
    # evaluation.py 179-234
    args = MagicMock(
        scenario="s1.json",
        run_log_dir=None,
        per_run_logs=None,
        master_log=None,
        seed=None,
        plugin=[],
        protocol="http",
        agent="http://agent",
        execution_mode="live",
        attempts=1,
        run_id="run1",
    )
    with (
        patch(
            "eval_runner.loader.load_scenario",
            return_value={
                "id": "s1",
                "workflow": {"nodes": [{"id": "n1", "task_description": "Run"}]},
            },
        ),
        patch("eval_runner.runtime_services.resolve_execution_backend") as resolve_backend,
    ):
        backend = resolve_backend.return_value
        backend.submit.return_value = []
        assert await evaluation.handle_run(args) == 0
        backend.submit.assert_called_once()


@pytest.mark.asyncio
async def test_handle_replay_stdout_formatting(mock_env_config, capsys):
    # evaluation.py 264-311
    run_id = "run_r"
    events = [
        {"event": "run_start", "run_id": run_id, "scenario": "sc1"},
        {"event": "prompt", "role": "user", "content": "hello"},
        {"event": "agent_response", "content": "hi"},
        {"event": "run_end", "status": "success"},
    ]
    args = MagicMock(run_id=run_id)
    provider = MagicMock()
    provider.get_events.return_value = events
    with patch("eval_runner.runtime_services.resolve_run_store", return_value=provider):
        assert await evaluation.handle_replay(args) == 0
    out = capsys.readouterr().out
    assert "Run Started" in out
    assert "[USER]: hello" in out
    assert "Agent: hi" in out


@pytest.mark.asyncio
async def test_handle_verify_custom_provider_success(mock_env_config, capsys):
    # evaluation.py 317-360
    run_id = "run_v"
    args = MagicMock(run_id=run_id)
    provider = LocalFileRunStore(mock_env_config / "provider-runs")
    provider.create_run(run_id, "scenario")
    provider.save_run_manifest(run_id, {"run_id": run_id})
    provider.append_events(run_id, [{"event": "run_start"}])
    with (
        patch("eval_runner.runtime_services.resolve_run_store", return_value=provider),
        patch(
            "eval_runner.verifier.TraceVerifier.verify_run",
            return_value={
                "is_valid": True,
                "verified": True,
                "verification_status": "VERIFIED",
                "terminal_verdict": "CERTIFIED_PASS",
                "certificate_authoritative": True,
                "execution_mode": "live",
            },
        ),
    ):
        assert await evaluation.handle_verify(args) == 0


@pytest.mark.asyncio
async def test_handle_gate_with_hash_success(mock_env_config):
    # evaluation.py 369-439
    run_id = "run_g"
    args = MagicMock(run_id=run_id, hash="abc", verify_ledger=True)
    provider = LocalFileRunStore(mock_env_config / "provider-runs")
    provider.create_run(run_id, "scenario")
    provider.save_run_manifest(run_id, {"metadata": {"git_hash": "abc"}})
    provider.append_events(run_id, [{"event": "run_start"}])
    with (
        patch("eval_runner.runtime_services.resolve_run_store", return_value=provider),
        patch(
            "eval_runner.verifier.TraceVerifier.verify_run",
            return_value={
                "is_valid": True,
                "verified": True,
                "verification_status": "VERIFIED",
                "terminal_verdict": "CERTIFIED_PASS",
                "certificate_authoritative": True,
                "execution_mode": "live",
            },
        ),
    ):
        assert await evaluation.handle_gate(args) == 0


@pytest.mark.asyncio
async def test_handle_certify_with_metrics_summary(mock_env_config):
    run_id = "run_c"
    run_dir = mock_env_config / "runs" / run_id
    run_dir.mkdir()
    (run_dir / "run.jsonl").write_text(
        '{"event": "run_start"}\n'
        '{"event": "summary_metrics", "metrics": {"success_rate": 1.0}}\n'
        '{"event": "run_end", "outcome": "pass"}\n'
    )

    args = MagicMock(run_id=run_id, identity="sys", status="pass", score=1.0, ttl=30)
    with patch("eval_runner.services.certification.execute_industrial_certification") as mock_cert:
        mock_cert.return_value = {
            "status": "certified",
            "compliance_status": "pass",
            "certified": True,
            "certificate_issued": True,
            "run_id": run_id,
            "manifest": {
                "run_id": run_id,
                "trace_hash": "123",
                "vc_version": "3.0.0",
                "governance_ttl": 30,
            },
        }
        assert await evaluation.handle_certify(args) == 0


@pytest.mark.asyncio
async def test_aes_validate_success(tmp_path, capsys):
    # scenarios.py 49-107
    scenario_file = tmp_path / "test.aes.yaml"
    scenario_file.write_text("aes_version: 1.4")
    args = MagicMock(path=str(scenario_file), export=None)

    with (
        patch("eval_runner.loader.validate_scenario_schema", return_value=[]),
        patch(
            "eval_runner.handlers.scenarios.yaml.safe_load",
            return_value={
                "aes_version": 1.4,
                "metadata": {"name": "test", "id": "test_v", "compliance_level": "Standard"},
                "workflow": {
                    "nodes": [{"id": "n1", "task_description": "Run"}],
                    "edges": [],
                },
                "evaluation": {"consensus": {"strategy": "Majority_Vote", "min_judges": 1}},
            },
        ),
    ):
        assert await scenarios.handle_aes_validate(args) == 0
        assert "Valid (AES v1.4)" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_inspect_success(capsys):
    args = MagicMock(scenario_path="s1.json")
    with patch(
        "eval_runner.loader.load_scenario",
        return_value={"metadata": {"id": "s1"}, "industry": "fin", "description": "desc"},
    ):
        assert await scenarios.handle_inspect(args) == 0
        assert "SCENARIO INSPECTOR" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_lint_success():
    args = MagicMock(target=".")
    with patch("eval_runner.linter.run_lint") as mock_lint:
        assert await scenarios.handle_lint(args) == 0
        mock_lint.assert_called_once()


@pytest.mark.asyncio
async def test_list_and_catalog_search(capsys):
    with patch("eval_runner.catalog.ScenarioCatalog") as mock_cat_cls:
        mock_cat = mock_cat_cls.return_value
        mock_cat.search.return_value = [{"id": "res1", "title": "Title 1"}]

        args = MagicMock(refresh=True, search="query")
        with patch("eval_runner.catalog.list_scenarios"):
            assert await scenarios.handle_list(args) == 0

        args_search = MagicMock(query="q")
        assert await scenarios.handle_catalog_search(args_search) == 0
        assert "res1: Title 1" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_mutate_success(tmp_path):
    input_file = tmp_path / "input.json"
    input_file.write_text(json.dumps({"id": "orig"}))
    output_file = tmp_path / "mutated.json"
    args = MagicMock(input=str(input_file), type="typos", output=str(output_file))

    with (
        patch(
            "eval_runner.mutations.mutator.mutate_scenario",
            return_value={
                "aes_version": 1.4,
                "industry": "generic",
                "evaluation": {},
                "metadata": {"id": "v", "name": "Variant", "compliance_level": "Standard"},
                "workflow": {
                    "nodes": [{"id": "n1", "task_description": "Run"}],
                    "edges": [],
                },
            },
        ),
        patch(
            "eval_runner.linter.ScenarioLinter.lint_dict",
            return_value={"status": "pass", "tier": "GOLD", "score": 100},
        ),
        patch("eval_runner.mutations.mutator.save_mutated_scenario") as mock_save,
    ):
        assert await scenarios.handle_mutate(args) == 0
        mock_save.assert_called_once()


@pytest.mark.asyncio
async def test_spec_to_eval_success(tmp_path):
    input_file = tmp_path / "spec.md"
    input_file.write_text("# Spec")
    output_file = tmp_path / "scenario.json"
    args = MagicMock(input=str(input_file), output=str(output_file))

    with (
        patch(
            "eval_runner.spec_parser.parse_markdown_to_scenario", new_callable=AsyncMock
        ) as mock_p,
        patch("eval_runner.spec_parser.save_scenario_json") as mock_s,
    ):
        mock_p.return_value = {"id": "spec"}
        assert await scenarios.handle_spec_to_eval(args) == 0
        mock_s.assert_called_once()


@pytest.mark.asyncio
async def test_import_drift_success(tmp_path):
    args = MagicMock(
        input="trace.jsonl",
        format="jsonl",
        expectations="exp.json",
        scenario_id="s1",
        execution_mode="live",
        industry="fin",
        output=str(tmp_path / "draft.json"),
    )
    with patch(
        "eval_runner.drift_importer.import_trace_as_scenario",
        return_value={"operation": "import", "state": "draft"},
    ) as mock_i:
        assert await scenarios.handle_import_drift(args) == 0
        mock_i.assert_called_once()


@pytest.mark.asyncio
async def test_catalog_refresh_success():
    args = MagicMock()
    with patch("eval_runner.catalog.ScenarioCatalog") as mock_cat_cls:
        assert await scenarios.handle_catalog_refresh(args) == 0
        mock_cat_cls.get_instance.return_value.build_index.assert_called_once()
