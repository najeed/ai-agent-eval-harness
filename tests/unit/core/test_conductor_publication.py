import json
import runpy
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from eval_runner.publication_suite.conductor import Conductor, run_worker
from eval_runner.reference.local_run_store import LocalFileRunStore


@pytest.fixture
def mock_args(tmp_path):
    args = MagicMock()
    args.path = str(tmp_path / "scenarios")
    args.agent_name = "test-agent"
    args.protocol = "http"
    args.agent = "http://localhost"
    args.runs = 2
    args.parallel = 1
    args.pilot = False
    args.seed = 42

    (tmp_path / "scenarios").mkdir(exist_ok=True)
    return args


def test_conductor_init(mock_args):
    conductor = Conductor(mock_args)
    assert conductor.args == mock_args
    assert conductor.base_dir.exists()
    assert "batch_" in conductor.base_dir.name


def test_conductor_get_scenario_subset(mock_args, tmp_path):
    scenario_dir = Path(mock_args.path)
    for i in range(15):
        (scenario_dir / f"scen_{i}.json").write_text("{}")

    conductor = Conductor(mock_args)

    # Standard mode
    scenarios = conductor._get_scenario_subset()
    assert len(scenarios) == 15

    # Pilot mode
    mock_args.pilot = True
    scenarios = conductor._get_scenario_subset()
    assert len(scenarios) == 15


def test_conductor_run_serial(mock_args, tmp_path):
    mock_args.pilot = True  # Forces serial
    scenario_dir = Path(mock_args.path)
    (scenario_dir / "scen_1.json").write_text("{}")

    conductor = Conductor(mock_args)

    with patch("eval_runner.publication_suite.conductor.run_worker") as mock_worker:
        mock_worker.return_value = {"success": True, "run_id": "run_0"}
        manifest_path = conductor.run()
        assert manifest_path.exists()
        with open(manifest_path) as f:
            manifest = json.load(f)
            assert manifest["agent_name"] == "test-agent"
            assert len(manifest["runs"]) == 5  # 5 runs per scenario in pilot mode


def test_conductor_run_parallel(mock_args, tmp_path):
    mock_args.pilot = False
    mock_args.parallel = 2
    scenario_dir = Path(mock_args.path)
    (scenario_dir / "scen_1.json").write_text("{}")

    conductor = Conductor(mock_args)

    # Mock Pool
    mock_pool_instance = MagicMock()
    mock_pool_instance.imap_unordered.return_value = [{"success": True, "run_id": "run_0"}]
    mock_pool_instance.__enter__.return_value = mock_pool_instance

    with patch("multiprocessing.Pool", return_value=mock_pool_instance):
        manifest_path = conductor.run()
        assert manifest_path.exists()


def test_run_worker_success(tmp_path):
    output_dir = tmp_path / "results"
    output_dir.mkdir()
    scenario_path = tmp_path / "scen.json"
    scenario_path.write_text("{}")

    task = (scenario_path, "agent", "http", "url", 42, output_dir, "run_0")

    # Mock subprocess.run to publish one provider-owned run.
    def mock_run(cmd, env, capture_output, text, **kwargs):
        log_dir = Path(env["RUN_LOG_DIR"])
        store = LocalFileRunStore(log_dir)
        store.create_run("provider-run", "scenario")
        store.append_events("provider-run", [{"event": "test"}])
        return MagicMock(returncode=0)

    with patch("subprocess.run", side_effect=mock_run):
        result = run_worker(task)
        assert result["success"] is True
        assert result["run_id"] == "provider-run"
        assert Path(result["provider_log_dir"]).exists()
        store = LocalFileRunStore(result["provider_log_dir"])
        assert store.get_events(result["run_id"]) == [{"event": "test"}]


def test_run_worker_no_log(tmp_path):
    output_dir = tmp_path / "results"
    output_dir.mkdir()
    scenario_path = tmp_path / "scen.json"
    scenario_path.write_text("{}")

    task = (scenario_path, "agent", "http", "url", 42, output_dir, "run_0")

    with patch("subprocess.run", return_value=MagicMock(returncode=0)):
        result = run_worker(task)
        assert result["success"] is False
        assert "No log file generated" in result["error"]


def test_run_worker_exception(tmp_path):
    task = (Path("scen.json"), "agent", "http", "url", 42, tmp_path, "run_0")
    with patch("subprocess.run", side_effect=Exception("Crash")):
        result = run_worker(task)
        assert result["success"] is False
        assert "Crash" in result["error"]


def test_run_worker_passes_sys_executable_run_id_and_seed(tmp_path):
    output_dir = tmp_path / "results"
    output_dir.mkdir()
    scenario_path = tmp_path / "scen.json"
    scenario_path.write_text("{}")

    captured_cmd = []

    def mock_run(cmd, env, capture_output, text, **kwargs):
        captured_cmd.extend(cmd)
        log_dir = Path(env["RUN_LOG_DIR"])
        store = LocalFileRunStore(log_dir)
        store.create_run("run_007", "scenario")
        return MagicMock(returncode=0)

    task = (scenario_path, "agent", "http", "http://127.0.0.1:5001", 1337, output_dir, "run_007")
    with patch("subprocess.run", side_effect=mock_run):
        result = run_worker(task)

    assert result["success"] is True
    assert captured_cmd[0] == sys.executable
    assert "--run-id" in captured_cmd
    assert captured_cmd[captured_cmd.index("--run-id") + 1] == "run_007"
    assert "--seed" in captured_cmd
    assert captured_cmd[captured_cmd.index("--seed") + 1] == "1337"


def test_conductor_main_invokes_run_once(tmp_path, monkeypatch):
    import eval_runner.publication_suite.conductor as conductor_mod

    scenario_dir = tmp_path / "scenarios"
    scenario_dir.mkdir()
    (scenario_dir / "scen_1.json").write_text("{}")
    out_dir = tmp_path / "out"
    pool_entries = []

    class FakePool:
        def __init__(self, processes=1):
            pass

        def __enter__(self):
            pool_entries.append(1)
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def imap_unordered(self, fn, tasks):
            return [{"success": True, "run_id": "run_000"} for _ in tasks]

    monkeypatch.setattr("multiprocessing.Pool", FakePool)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            conductor_mod.__file__,
            "--path",
            str(scenario_dir),
            "--output-dir",
            str(out_dir),
            "--batch-id",
            "batch-q32",
            "--runs",
            "1",
            "--parallel",
            "1",
        ],
    )
    runpy.run_path(conductor_mod.__file__, run_name="__main__")
    assert len(pool_entries) == 1
