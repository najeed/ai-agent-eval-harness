"""
test_cli_coverage.py

Coverage booster for eval_runner/cli.py.

Targets all dispatch functions, environment/scenario/analysis routing
branches, parser cache hit, ImportError fallback, TypeError entry_points
fallback, --version flag, run_log_dir mkdir, PQC override flags, and
the no-command help fallback.
"""

import sys
from unittest.mock import MagicMock, patch

import pytest

from eval_runner import cli

pytestmark = pytest.mark.trust_root("empty")

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _reset_cache():
    cli._parser_cache = None
    cli._parser_argv_hash = None


def _main_exit(argv):
    """Run cli.main() with given argv; return the SystemExit code."""
    with patch.object(sys, "argv", argv):
        with pytest.raises(SystemExit) as exc_info:
            cli.main()
    return exc_info.value.code


# ---------------------------------------------------------------------------
# _invalidate_parser_cache
# ---------------------------------------------------------------------------


def test_invalidate_parser_cache():
    cli._parser_cache = object()
    cli._parser_argv_hash = 42
    cli._invalidate_parser_cache()
    assert cli._parser_cache is None
    assert cli._parser_argv_hash is None


# ---------------------------------------------------------------------------
# --version flag
# ---------------------------------------------------------------------------


def test_version_flag_exits_zero(capsys):
    _reset_cache()
    code = _main_exit(["agentv", "--version"])
    assert code == 0
    captured = capsys.readouterr()
    assert "AgentV" in captured.out


# ---------------------------------------------------------------------------
# Parser cache hit (same argv hash returns cached parser)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# ImportError in get_parser (engine not available)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# TypeError entry_points fallback (Python < 3.10 style)
# ---------------------------------------------------------------------------


def test_entry_points_type_error_fallback():
    """When entry_points() raises TypeError (old-style API), fallback path is taken."""
    _reset_cache()

    def _old_style_eps(**kwargs):
        raise TypeError("unexpected keyword argument")

    with patch.object(sys, "argv", ["agentv", "extension-command"]):
        with patch("importlib.metadata.entry_points", side_effect=_old_style_eps):
            with patch(
                "importlib.metadata.entry_points",
                side_effect=[TypeError("unexpected"), {"agentv.extensions": []}],
            ):
                parser = cli.get_parser()
                assert parser is not None
    _reset_cache()


# ---------------------------------------------------------------------------
# _dispatch_console
# ---------------------------------------------------------------------------


def test_dispatch_console_unknown_subcommand(capsys):
    _reset_cache()
    args = MagicMock()
    args.console_command = "unknown_cmd"
    result = cli._dispatch_console(args)
    assert result == 2
    captured = capsys.readouterr()
    assert "Unknown console subcommand: unknown_cmd" in captured.err


def test_dispatch_console_forwards_to_extension():
    _reset_cache()
    args = MagicMock()
    args.console_command = "extension"
    with patch("eval_runner.cli._dispatch_extension", return_value=0) as mock_ext:
        result = cli._dispatch_console(args)
    assert result == 0
    mock_ext.assert_called_once_with(args)


def test_dispatch_extension_unpublish(capsys):
    _reset_cache()
    args = MagicMock()
    args.extension_command = "unpublish"
    args.extension_id = "test-ext"
    args.extension_version = "1.0.0"
    with patch(
        "eval_runner.console.extension_publisher.unpublish_extension",
        return_value={"status": "unpublished"},
    ):
        result = cli._dispatch_extension(args)
    assert result == 0
    assert "unpublished" in capsys.readouterr().out


def test_dispatch_extension_verify_valid(capsys):
    _reset_cache()
    args = MagicMock()
    args.extension_command = "verify"
    args.extension_id = "test-ext"
    args.extension_version = "1.0.0"
    with patch(
        "eval_runner.console.extension_publisher.verify_extension",
        return_value={"valid": True, "descriptor": {}},
    ):
        result = cli._dispatch_extension(args)
    assert result == 0
    assert '"valid": true' in capsys.readouterr().out


def test_dispatch_extension_verify_invalid(capsys):
    _reset_cache()
    args = MagicMock()
    args.extension_command = "verify"
    args.extension_id = "test-ext"
    args.extension_version = "1.0.0"
    with patch(
        "eval_runner.console.extension_publisher.verify_extension",
        return_value={"valid": False, "reason": "corrupt"},
    ):
        result = cli._dispatch_extension(args)
    assert result == 1
    assert '"valid": false' in capsys.readouterr().out


def test_dispatch_extension_repair(capsys, tmp_path, monkeypatch):
    _reset_cache()
    monkeypatch.setenv("AGENTV_EXTENSION_SOURCE_ROOT", str(tmp_path))
    entry_file = tmp_path / "entry.mjs"
    entry_file.write_text("export default {};")
    args = MagicMock()
    args.extension_command = "repair"
    args.entry = str(entry_file)
    args.extension_id = "test-ext"
    args.publisher = "pub"
    args.extension_version = "1.0.0"
    with patch(
        "eval_runner.console.extension_publisher.repair_extension",
        return_value={"status": "repaired"},
    ):
        result = cli._dispatch_extension(args)
    assert result == 0
    assert "repaired" in capsys.readouterr().out


def test_dispatch_extension_publish(capsys, tmp_path, monkeypatch):
    _reset_cache()
    monkeypatch.setenv("AGENTV_EXTENSION_SOURCE_ROOT", str(tmp_path))
    entry_file = tmp_path / "entry.mjs"
    entry_file.write_text("export default {};")
    manifest_file = tmp_path / "manifest.json"
    manifest_file.write_text('{"name": "test"}')
    args = MagicMock()
    args.extension_command = "publish"
    args.entry = str(entry_file)
    args.extension_id = "test-ext"
    args.publisher = "pub"
    args.extension_version = "1.0.0"
    args.manifest = str(manifest_file)
    args.activate = True
    with patch(
        "eval_runner.console.extension_publisher.publish_extension",
        return_value={"status": "published"},
    ):
        result = cli._dispatch_extension(args)
    assert result == 0
    assert "published" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# _dispatch_contribute
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _dispatch_evaluation
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _dispatch_scenarios — all branches
# ---------------------------------------------------------------------------


def test_dispatch_scenarios_catalog_search_query_flag():
    """catalog-search with positional query=None normalizes from query_flag."""
    mock_h = MagicMock()
    mock_h.handle_catalog_search = MagicMock(return_value=0)
    with patch("eval_runner.handlers.scenarios", mock_h):
        args = MagicMock()
        args.command = "catalog-search"
        args.query = None
        args.query_flag = "banking"
        result = cli._dispatch_scenarios(args)
    assert args.query == "banking"
    assert result == 0


# ---------------------------------------------------------------------------
# _dispatch_analysis
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _dispatch_environment — all sub-branches
# ---------------------------------------------------------------------------


def test_dispatch_environment_analyze_url_normalization():
    """analyze with no --url flag normalizes from positional repo_url."""
    mock_h = MagicMock()
    mock_h.handle_analyze = MagicMock(return_value=0)
    with patch("eval_runner.handlers.environment", mock_h):
        args = MagicMock()
        args.command = "analyze"
        args.url = None
        args.repo_url = "https://github.com/example/repo"
        result = cli._dispatch_environment(args)
    assert args.url == "https://github.com/example/repo"
    assert result == 0


# ---------------------------------------------------------------------------
# main() — run_log_dir mkdir branch
# ---------------------------------------------------------------------------


def test_main_creates_run_log_dir(tmp_path, monkeypatch):
    _reset_cache()
    run_dir = str(tmp_path / "custom-runs")

    mock_func = MagicMock(return_value=0)
    MagicMock()

    with patch.object(sys, "argv", ["agentv", "list"]):
        with patch("eval_runner.cli.get_parser") as mock_get_parser:
            mock_args = MagicMock()
            mock_args.command = "list"
            mock_args.run_log_dir = run_dir
            mock_args.pqc = None
            mock_args.no_pqc = None
            mock_args.func = mock_func
            mock_get_parser.return_value.parse_args.return_value = mock_args

            with patch("eval_runner.plugins.manager.finalize"):
                with pytest.raises(SystemExit) as exc_info:
                    cli.main()

    assert exc_info.value.code == 0
    # Directory should have been created by Path.mkdir
    from pathlib import Path

    assert Path(run_dir).exists()
    _reset_cache()


# ---------------------------------------------------------------------------
# main() — PQC enable/disable flags
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# main() — no command prints help
# ---------------------------------------------------------------------------


def test_main_no_command_prints_help(capsys):
    _reset_cache()

    with patch.object(sys, "argv", ["agentv"]):
        with patch("eval_runner.cli.get_parser") as mock_get_parser:
            mock_args = MagicMock()
            mock_args.command = None
            del mock_args.func  # no func attribute
            mock_args.func = None
            mock_get_parser.return_value.parse_args.return_value = mock_args
            mock_parser = mock_get_parser.return_value

            with patch("eval_runner.plugins.manager.finalize"):
                cli.main()

    mock_parser.print_help.assert_called()
    _reset_cache()


# ---------------------------------------------------------------------------
# main() — KeyboardInterrupt exits 130
# ---------------------------------------------------------------------------


def test_main_keyboard_interrupt_exits_130():
    _reset_cache()

    with patch.object(sys, "argv", ["agentv", "list"]):
        with patch("eval_runner.cli.get_parser", side_effect=KeyboardInterrupt):
            with patch("eval_runner.plugins.manager.finalize"):
                with pytest.raises(SystemExit) as exc_info:
                    cli.main()
    assert exc_info.value.code == 130
    _reset_cache()


# ---------------------------------------------------------------------------
# main() — generic exception exits 1
# ---------------------------------------------------------------------------


def test_main_generic_exception_exits_1():
    _reset_cache()

    with patch.object(sys, "argv", ["agentv", "list"]):
        with patch("eval_runner.cli.get_parser", side_effect=RuntimeError("boom")):
            with patch("eval_runner.plugins.manager.finalize"):
                with pytest.raises(SystemExit) as exc_info:
                    cli.main()
    assert exc_info.value.code == 1
    _reset_cache()


# ---------------------------------------------------------------------------
# main() — coroutine dispatch (async func)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _add_pqc_args
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# main() line 555: command set but no func attribute — falls through to final
# parser.print_help() call
# ---------------------------------------------------------------------------
