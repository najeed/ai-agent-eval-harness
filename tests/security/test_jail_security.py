from unittest.mock import MagicMock, patch

import pytest

from eval_runner import utils


def test_strict_jail_enforcement(tmp_path, monkeypatch):
    """Strict mode blocks external temp while preserving files inside the jail."""
    import tempfile

    # Separate roots make the boundary explicit even when the host's temp
    # directory is inside its checkout (as in workspace-restricted runners).
    project_root = tmp_path / "project"
    temp_dir = tmp_path / "system-temp"
    project_root.mkdir()
    temp_dir.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temp_dir))
    temp_file = temp_dir / "ah_security_test.txt"
    temp_file.write_text("shhh")

    monkeypatch.delenv("AEH_STRICT_JAIL", raising=False)
    assert utils.is_path_safe(temp_file, project_root) is True
    assert utils.is_path_safe(project_root / "inside.txt", project_root) is True

    monkeypatch.setenv("AEH_STRICT_JAIL", "1")
    assert utils.is_path_safe(temp_file, project_root) is False
    assert utils.is_path_safe(project_root / "inside.txt", project_root) is True


@pytest.mark.asyncio
async def test_handle_run_exit_code_on_error():
    """Verify BUG-01: handle_run must return code 1 on exception."""
    from eval_runner.handlers import evaluation

    args = MagicMock()
    args.scenario = "non_existent.json"

    with patch("eval_runner.handlers.evaluation.traceback.print_exc") as mock_trace:
        result = await evaluation.handle_run(args)
        assert result == 1
        mock_trace.assert_called_once()
