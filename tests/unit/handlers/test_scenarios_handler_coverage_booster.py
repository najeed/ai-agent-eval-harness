from unittest.mock import MagicMock, patch

import pytest

from eval_runner.handlers import scenarios

pytestmark = pytest.mark.trust_root("empty")


def test_classify_scenario_explicit():
    """Exercises explicit industry mapping."""
    scenario = {"metadata": {"industry": "Finance"}}
    res = scenarios.classify_scenario(scenario)
    assert res["industry"] == "fintech"
    assert res["confidence"] == 1.0


def test_classify_scenario_ml_fallback():
    """Exercises ML classification and fallback."""
    scenario = {"title": "Loan Application", "description": "Processing a bank loan"}

    # Mocking SentenceTransformer to trigger ML path or fallback
    with patch("sentence_transformers.SentenceTransformer") as mock_st:
        # Successful ML path
        mock_model = MagicMock()
        mock_model.encode.side_effect = [
            MagicMock(),
            MagicMock(),
        ]  # industry_embeddings, text_embedding
        mock_st.return_value = mock_model
        with patch("sentence_transformers.util.cos_sim", return_value=[MagicMock()]):
            res = scenarios.classify_scenario(scenario)
            assert "industry" in res

    # Exception fallback
    with patch("sentence_transformers.SentenceTransformer", side_effect=Exception("No ML")):
        res = scenarios.classify_scenario(scenario)
        assert res["industry"] == "generic"


@pytest.mark.asyncio
async def test_handle_aes_validate_export(tmp_path):
    """Exercises export logic and loop failure."""
    export_file = tmp_path / "exported.yaml"
    args = MagicMock(path=str(tmp_path), export=str(export_file), profile="full")

    # Create two dummy executable scenario files
    s1 = tmp_path / "s1.aes.yaml"
    s1.write_text(
        "aes_version: 1.4\n"
        "metadata: {id: s1, name: S1, compliance_level: Standard}\n"
        "workflow:\n"
        "  nodes:\n"
        "    - {id: n1, task_description: Run, success_criteria: "
        "[{metric: accuracy, threshold: 1.0}]}\n"
        "  edges: []\n"
        "evaluation: {}\n",
        encoding="utf-8",
    )
    s2 = tmp_path / "s2.json"
    s2.write_text(
        '{"aes_version": 1.4, "metadata": {"id": "s2", "name": "S2", '
        '"compliance_level": "Standard"}, '
        '"workflow": {"nodes": [{"id": "n1", "task_description": "Run", '
        '"success_criteria": [{"metric": "accuracy", "threshold": 1.0}]}], "edges": []}, '
        '"evaluation": {}}',
        encoding="utf-8",
    )

    with patch(
        "eval_runner.loader.validate_scenario_schema",
        side_effect=[[], ["Invalid Scenario"]],
    ):
        await scenarios.handle_aes_validate(args)
        assert export_file.exists()


@pytest.mark.asyncio
async def test_handle_aes_validate_exception():
    """Exercises exception in handle_aes_validate."""
    with patch("pathlib.Path.parent", side_effect=Exception("Fail")):
        assert await scenarios.handle_aes_validate(MagicMock()) == 1


@pytest.mark.asyncio
async def test_handle_scenario_generate_coverage():
    """Exercises handle_scenario_generate."""
    # 1. Success case
    with patch("eval_runner.scaffold.generate_interactive", return_value=None):
        assert await scenarios.handle_scenario_generate(MagicMock()) == 0

    # 2. Failure case
    with patch("eval_runner.scaffold.generate_interactive", side_effect=Exception("Fail")):
        assert await scenarios.handle_scenario_generate(MagicMock()) == 1


@pytest.mark.asyncio
async def test_handler_exceptions_remaining():
    """Exercises exceptions in remaining handlers."""
    # handle_inspect
    with patch("eval_runner.loader.load_scenario", side_effect=Exception("Fail")):
        assert await scenarios.handle_inspect(MagicMock()) == 1

    # handle_lint
    with patch("eval_runner.linter.run_lint", side_effect=Exception("Fail")):
        assert await scenarios.handle_lint(MagicMock()) == 1

    # handle_list
    with patch("eval_runner.catalog.ScenarioCatalog.load_index", side_effect=Exception("Fail")):
        assert await scenarios.handle_list(MagicMock(refresh=False)) == 1

    # handle_catalog_search
    with patch("eval_runner.catalog.ScenarioCatalog", side_effect=Exception("Fail")):
        assert await scenarios.handle_catalog_search(MagicMock()) == 1

    # handle_mutate
    with patch("os.path.exists", side_effect=Exception("Fail")):
        assert await scenarios.handle_mutate(MagicMock()) == 1

    # handle_spec_to_eval
    with patch("os.path.exists", side_effect=Exception("Fail")):
        assert await scenarios.handle_spec_to_eval(MagicMock()) == 1

    # handle_catalog_refresh
    with patch("eval_runner.catalog.ScenarioCatalog.get_instance", side_effect=Exception("Fail")):
        assert await scenarios.handle_catalog_refresh(MagicMock()) == 1
