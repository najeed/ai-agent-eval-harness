import os
from unittest.mock import ANY, AsyncMock, patch

import pytest

from eval_runner.context import EvaluationContext
from eval_runner.exporter import HFExporter
from eval_runner.reporting_plugin import ReportingPlugin
from eval_runner.session import SessionManager

pytestmark = pytest.mark.trust_root("empty")


@pytest.mark.asyncio
async def test_hitl_interactive_input():
    """Verifies that SessionManager correctly handles HITL interactive input."""
    scenario = {
        "aes_version": 1.4,
        "id": "test_hitl",
        "workflow": {
            "nodes": [
                {
                    "id": "task1",
                    "task_description": "Do something",
                    "success_criteria": [{"metric": "task_completion", "threshold": 1.0}],
                }
            ],
            "edges": [],
        },
    }

    # Mock agent response with hitl_pause
    with patch(
        "eval_runner.engine.AgentAdapterRegistry.call_agent", new_callable=AsyncMock
    ) as mock_call:
        mock_call.return_value = {
            "action": "hitl_pause",
            "prompt": "Custom HITL Prompt",
        }

        # Mock input()
        with (
            patch("builtins.input", return_value="Approved by test") as mock_input,
            patch("sys.stdin.isatty", return_value=True),
            patch.dict(os.environ, {"CI": ""}),
        ):  # Ensure not in CI mode
            session = SessionManager("test-run", scenario)
            session.max_turns = 1

            results = await session.execute_tasks(1)

            # Verify input was called
            mock_input.assert_called()

            # Verify history contains human response
            history = results[0]["conversation_history"]
            human_msg = next(m for m in history if m["role"] == "human")
            assert human_msg["content"] == "Approved by test"


@pytest.mark.asyncio
async def test_hitl_ci_auto_resume():
    """[P0-9] CI must NEVER auto-approve a human gate: the run resolves to an
    explicit HITL_UNRESOLVED failure and no synthetic 'human' turn is ever
    fabricated into the conversation history."""
    scenario = {
        "aes_version": 1.4,
        "id": "test_hitl_ci",
        "workflow": {
            "nodes": [
                {
                    "id": "task1",
                    "task_description": "test",
                    "state_hygiene": {"rules": [{"path": "__unset_probe__", "op": "not_exists"}]},
                }
            ],
            "edges": [],
        },
    }

    with (
        patch(
            "eval_runner.engine.AgentAdapterRegistry.call_agent", new_callable=AsyncMock
        ) as mock_call,
        patch.dict(os.environ, {"CI": "true"}),
    ):
        mock_call.return_value = {"action": "hitl_pause"}
        session = SessionManager("test-run-ci", scenario)
        session.max_turns = 1
        # Mocking sys.stdin.isatty to False since it's CI
        with patch("sys.stdin.isatty", return_value=False):
            results = await session.execute_tasks(1)

        node_result = next(r for r in results if r.get("scenario_node_id") == "task1")
        assert node_result["status"] == "failure"
        assert node_result["triage_tag"] == "HITL_UNRESOLVED"

        # No fabricated human turn may appear in the conversation history.
        history = node_result["conversation_history"]
        assert not any(m.get("role") == "human" for m in history)


def test_exporter_hf_push(tmp_path, monkeypatch):
    """Verifies HFExporter.push_to_hf calls the SDK correctly (mocked)."""
    # Setup working directory and real temporary file
    monkeypatch.chdir(tmp_path)
    dummy_file = tmp_path / "dummy.json"
    dummy_file.write_text("{}", encoding="utf-8")

    with patch("huggingface_hub.HfApi") as MockApi:
        mock_api_instance = MockApi.return_value

        HFExporter.push_to_hf("dummy.json", "user/repo")

        # Verify specific calls (dataset and README)
        mock_api_instance.upload_file.assert_any_call(
            path_or_fileobj="dummy.json",
            path_in_repo="dummy.json",
            repo_id="user/repo",
            repo_type="dataset",
        )
        mock_api_instance.upload_file.assert_any_call(
            path_or_fileobj=ANY,
            path_in_repo="README.md",
            repo_id="user/repo",
            repo_type="dataset",
        )


@pytest.mark.asyncio
async def test_reporting_plugin_notifications():
    """Verifies ReportingPlugin dispatches notifications via aiohttp."""
    plugin = ReportingPlugin()
    context = EvaluationContext(
        identifier="test_notif",
        scenario_data={},
        metadata={"webhook_url": "http://fake-webhook"},
    )
    results = [[{"metrics": [{"success": True}]}]]  # K-attempt results are list of lists

    with patch("aiohttp.ClientSession.post") as mock_post:
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_post.return_value.__aenter__.return_value = mock_response

        await plugin.dispatch_notifications(context, results)

        mock_post.assert_called()
        args, kwargs = mock_post.call_args
        assert args[0] == "http://fake-webhook"
        assert "Success Rate*: 1/1" in kwargs["json"]["text"]


@pytest.mark.asyncio
async def test_adapter_guards():
    """Verifies that adapters handle missing frameworks gracefully."""
    from eval_runner.adapters.crewai import CrewAIAdapterPlugin
    from eval_runner.adapters.langgraph import LangGraphAdapterPlugin

    lg_plugin = LangGraphAdapterPlugin()
    crew_plugin = CrewAIAdapterPlugin()

    # Force import error for these tests by manipulating sys.modules
    # Note: We must also patch the adapter modules to trigger the ImportError in the execute method
    with patch.dict(
        "sys.modules",
        {
            "langgraph": None,
            "crewai": None,
        },
    ):
        lg_res = await lg_plugin.execute_langgraph_node({"node_id": "test"})
        assert lg_res["status"] == "error"
        assert "not installed" in lg_res["message"]

        crew_res = await crew_plugin.execute_crewai_task({"task_id": "test"})
        assert crew_res["status"] == "error"
    assert "unavailable" in crew_res["message"]
