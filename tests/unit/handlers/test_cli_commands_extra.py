"""
test_cli_commands_extra.py

Unit tests for CLI handlers and complex branches (report, replay, run, evaluate, aes).
Refactored to eliminate "Mock Namespaces" and use real argparse objects.
"""

from unittest.mock import patch

import pytest

from eval_runner import cli


def parse_args(cmd_list):
    """Helper to get a real argparse Namespace for a command."""
    parser = cli.get_parser(is_help=True)
    return parser.parse_args(cmd_list)


# --- handle_report exceptions ---
@pytest.mark.asyncio
async def test_handle_report_exceptions(tmp_path, monkeypatch):
    from eval_runner.handlers.analysis import handle_report

    monkeypatch.chdir(tmp_path)

    # File not found
    args = parse_args(["report", "--run-id", "ghost"])
    with patch("eval_runner.config.RUN_LOG_DIR", tmp_path):
        res1 = await handle_report(args)
    assert res1 == 1

    # Read error
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    real_file = real_dir / "run.jsonl"
    real_file.write_text("{}", encoding="utf-8")

    args = parse_args(["report", "--run-id", "real"])
    with patch("eval_runner.config.RUN_LOG_DIR", tmp_path):
        with patch(
            "eval_runner.reference.local_run_store.LocalFileRunStore.get_events",
            side_effect=OSError("Read fail"),
        ):
            res2 = await handle_report(args)
            assert res2 == 1


# --- handle_replay exceptions ---
# --- handle_run extensions ---
# --- run_evaluate attempts and config ---
# --- aes validation missing ---
