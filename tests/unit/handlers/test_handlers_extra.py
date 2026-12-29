from unittest.mock import MagicMock, patch

import pytest

from eval_runner import config
from eval_runner.handlers import scenarios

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
                    "nodes": [
                        {
                            "id": "n1",
                            "task_description": "Run",
                            "expected_outcome": [
                                {"target": "message", "expected": "ok", "mode": "regex"}
                            ],
                        }
                    ],
                    "edges": [],
                },
                "evaluation": {"consensus": {"strategy": "Majority_Vote", "min_judges": 1}},
            },
        ),
    ):
        assert await scenarios.handle_aes_validate(args) == 0
        assert "Valid (AES v1.4)" in capsys.readouterr().out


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
async def test_catalog_refresh_success():
    args = MagicMock()
    with patch("eval_runner.catalog.ScenarioCatalog") as mock_cat_cls:
        assert await scenarios.handle_catalog_refresh(args) == 0
        mock_cat_cls.get_instance.return_value.build_index.assert_called_once()
