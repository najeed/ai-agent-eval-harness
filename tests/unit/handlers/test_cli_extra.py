import eval_runner

"""
test_cli_extra.py

Unit tests for CLI handlers and specialized commands.
Refactored to eliminate "Mock Namespaces" and use real argparse objects 
for high-fidelity verification.
"""

from unittest.mock import AsyncMock, MagicMock, patch  # noqa: E402

import pytest  # noqa: E402

from eval_runner import cli  # noqa: E402

pytestmark = pytest.mark.trust_root("empty")


def parse_args(cmd_list):
    """Helper to get a real argparse Namespace for a command."""
    parser = cli.get_parser(is_help=True)
    return parser.parse_args(cmd_list)


# --- handle_aes_validate ---
# --- handle_replay ---
# --- run_scenario ---
# --- run_evaluate ---
@pytest.mark.asyncio
async def test_run_evaluate_success(tmp_path, monkeypatch):
    """Test 'evaluate' handler with real parser and multiple attempts."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "t1.json").write_text("{}", encoding="utf-8")
    log_dir = tmp_path / "logs"

    args = parse_args(
        ["evaluate", "--path", str(tmp_path), "--run-log-dir", str(log_dir), "--attempts", "2"]
    )

    with (
        patch("eval_runner.loader.load_scenario", return_value={"id": "t1", "title": "T1"}),
        patch(
            "eval_runner.execution_service.submit_cli_evaluation", new_callable=AsyncMock
        ) as mock_eval,
        patch("eval_runner.metrics.calculate_consensus_scoring", return_value=1.0),
        patch("builtins.open", MagicMock()),
    ):
        mock_eval.return_value = [
            {
                "metrics": [{"success": True}],
                "conversation_history": [{"role": "agent", "content": "done"}],
            }
        ]

        result = await eval_runner.handlers.evaluation.handle_evaluate(args)
        assert result == 0


# --- handle_auto_translate ---
# --- handle_calibrate ---
