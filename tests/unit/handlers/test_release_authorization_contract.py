"""Integrity verification and release authorization have distinct exit semantics."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from eval_runner.handlers.evaluation import handle_gate, handle_verify
from eval_runner.services.certification import evaluate_release_gate


def passing_result():
    return {
        "is_valid": True,
        "verified": True,
        "terminal_verdict": "CERTIFIED_PASS",
        "certificate_authoritative": True,
        "verification_status": "VERIFIED",
        "execution_mode": "live",
    }


def test_verify_help_describes_integrity_only_exit_semantics(capsys, monkeypatch):
    from eval_runner import cli

    monkeypatch.setattr(cli, "_parser_cache", None)
    with pytest.raises(SystemExit) as stopped:
        cli.get_parser(is_help=True).parse_args(["verify", "--help"])
    assert stopped.value.code == 0
    output = capsys.readouterr().out
    assert "ATTESTED_FAIL" in output
    assert "agentv gate" in output


@pytest.mark.parametrize("field", list(passing_result()))
@pytest.mark.parametrize(
    "value", [None, False, 1, "true", "DIAGNOSTIC_VALID", "FAILED_VERIFICATION", "simulated"]
)
def test_release_gate_rejects_incomplete_or_non_authoritative_fields(field, value):
    result = passing_result()
    result[field] = value
    assert evaluate_release_gate(result, {"run_id": "release"})[0] is False
    del result[field]
    assert evaluate_release_gate(result, {"run_id": "release"})[0] is False


@pytest.mark.parametrize("mode", ["live", "hybrid"])
def test_release_gate_manifest_mode_and_commit_binding(mode):
    result = dict(passing_result(), execution_mode=mode)
    manifest = {"metadata": {"git_hash": "commit"}}
    if mode == "live":
        assert evaluate_release_gate(result, manifest)[0] is True
        assert evaluate_release_gate(result, manifest, expected_git_hash="commit")[0] is True
    else:
        assert evaluate_release_gate(result, manifest)[0] is False
        assert evaluate_release_gate(result, manifest, expected_git_hash="commit")[0] is False
    assert evaluate_release_gate(result, manifest, expected_git_hash="other")[0] is False
    assert evaluate_release_gate(result, {})[0] is False
    assert evaluate_release_gate(result, None)[0] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["VERIFIED", "ATTESTED_FAIL"])
async def test_verify_reports_integrity_without_authorizing_release(status, capsys):
    result = dict(passing_result(), verification_status=status)
    if status == "ATTESTED_FAIL":
        result.update(verified=False, terminal_verdict="ATTESTED_FAIL")
    store = MagicMock()
    args = SimpleNamespace(run_id="release", hash=None)
    with (
        patch("eval_runner.runtime_services.resolve_run_store", return_value=store),
        patch("eval_runner.verifier.TraceVerifier.verify_run", return_value=result),
    ):
        assert await handle_verify(args) == 0
        output = capsys.readouterr().out
        assert f"INTEGRITY_VALID ({status})" in output
        assert "does not authorize deployment" in output
        assert "agentv gate" in output
        assert await handle_gate(args) == (0 if status == "VERIFIED" else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("valid", [False, None, 1, "true"])
async def test_verify_requires_literal_integrity_boolean(valid):
    with (
        patch("eval_runner.runtime_services.resolve_run_store", return_value=MagicMock()),
        patch("eval_runner.verifier.TraceVerifier.verify_run", return_value={"is_valid": valid}),
    ):
        assert await handle_verify(SimpleNamespace(run_id="release")) == 1
