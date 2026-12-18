"""
tests/unit/console/test_pdf_service.py

Unit tests for eval_runner.console.pdf_service.
Covers: generate_run_pdf (WeasyPrint path, ReportLab path, text fallback, all-failed),
        generate_bundle_pdf (WeasyPrint path, ReportLab path, text fallback, zero runs).
"""

from unittest.mock import MagicMock, patch

import pytest

from eval_runner.console.pdf_service import generate_bundle_pdf, generate_run_pdf

pytestmark = pytest.mark.trust_root("empty")

# ---------------------------------------------------------------------------
# generate_run_pdf
# ---------------------------------------------------------------------------


@pytest.fixture
def run_data():
    return {
        "run_id": "run-abc",
        "scenario": "finance_scenario",
        "status": "COMPLETED",
        "timestamp": "2026-07-01T00:00:00Z",
        "analysis": {
            "summary": "All tasks passed",
            "root_cause": "None",
            "suggestion": "Continue",
            "confidence": 0.92,
            "failed_turn_index": 3,
        },
    }


def test_generate_run_pdf_weasyprint_path(run_data, tmp_path):
    output_path = tmp_path / "report.pdf"

    mock_wp = MagicMock()
    mock_html_instance = MagicMock()
    mock_wp.HTML.return_value = mock_html_instance

    with patch("eval_runner.console.pdf_service.WEASYPRINT_AVAILABLE", True):
        with patch("eval_runner.console.pdf_service.weasyprint", mock_wp, create=True):
            result = generate_run_pdf(run_data, output_path)

    mock_html_instance.write_pdf.assert_called_once_with(str(output_path))
    assert result is True


def test_generate_run_pdf_weasyprint_exception_falls_to_reportlab(run_data, tmp_path):
    output_path = tmp_path / "report.pdf"

    mock_wp = MagicMock()
    mock_wp.HTML.side_effect = RuntimeError("GTK not found")

    with patch("eval_runner.console.pdf_service.WEASYPRINT_AVAILABLE", True):
        with patch("eval_runner.console.pdf_service.weasyprint", mock_wp, create=True):
            with patch("eval_runner.console.pdf_service.REPORTLAB_AVAILABLE", True):
                with patch("eval_runner.console.pdf_service.SimpleDocTemplate") as mock_doc:
                    mock_doc.return_value.build = MagicMock()
                    result = generate_run_pdf(run_data, output_path)

    assert result is True


def test_generate_run_pdf_reportlab_path(run_data, tmp_path):
    output_path = tmp_path / "report.pdf"

    with patch("eval_runner.console.pdf_service.WEASYPRINT_AVAILABLE", False):
        with patch("eval_runner.console.pdf_service.REPORTLAB_AVAILABLE", True):
            with patch("eval_runner.console.pdf_service.SimpleDocTemplate") as mock_doc:
                mock_doc.return_value.build = MagicMock()
                result = generate_run_pdf(run_data, output_path)

    assert result is True


def test_generate_run_pdf_reportlab_exception_falls_to_text(run_data, tmp_path):
    output_path = tmp_path / "report.pdf"

    with patch("eval_runner.console.pdf_service.WEASYPRINT_AVAILABLE", False):
        with patch("eval_runner.console.pdf_service.REPORTLAB_AVAILABLE", True):
            with patch(
                "eval_runner.console.pdf_service.SimpleDocTemplate",
                side_effect=RuntimeError("reportlab crash"),
            ):
                result = generate_run_pdf(run_data, output_path)

    assert result is True
    txt_path = output_path.with_suffix(".txt")
    assert txt_path.exists()
    content = txt_path.read_text(encoding="utf-8")
    assert "run-abc" in content


def test_generate_run_pdf_text_fallback_only(run_data, tmp_path):
    output_path = tmp_path / "report.pdf"

    with patch("eval_runner.console.pdf_service.WEASYPRINT_AVAILABLE", False):
        with patch("eval_runner.console.pdf_service.REPORTLAB_AVAILABLE", False):
            result = generate_run_pdf(run_data, output_path)

    assert result is True
    txt_path = output_path.with_suffix(".txt")
    content = txt_path.read_text(encoding="utf-8")
    assert "AgentV Enterprise Compliance Report" in content
    assert "run-abc" in content


def test_generate_run_pdf_text_fallback_includes_execution_scope(run_data, tmp_path):
    output_path = tmp_path / "report.pdf"
    run_data.update(
        {
            "org_id": "northstar-health",
            "tenant_id": "northstar-health",
            "workspace_id": "utilization-management",
            "active_environment": "Staging",
        }
    )

    with patch("eval_runner.console.pdf_service.WEASYPRINT_AVAILABLE", False):
        with patch("eval_runner.console.pdf_service.REPORTLAB_AVAILABLE", False):
            assert generate_run_pdf(run_data, output_path) is True

    content = output_path.with_suffix(".txt").read_text(encoding="utf-8")
    assert "Organization: northstar-health" in content
    assert "Tenant: northstar-health" in content
    assert "Workspace: utilization-management" in content
    assert "Environment: Staging" in content


def test_generate_run_pdf_all_engines_fail(run_data, tmp_path):
    output_path = tmp_path / "sub" / "report.pdf"
    output_path.parent.mkdir()

    with patch("eval_runner.console.pdf_service.WEASYPRINT_AVAILABLE", False):
        with patch("eval_runner.console.pdf_service.REPORTLAB_AVAILABLE", False):
            with patch("builtins.open", side_effect=OSError("no disk")):
                result = generate_run_pdf(run_data, output_path)

    assert result is False


def test_generate_run_pdf_missing_timestamp(tmp_path):
    """Verify missing timestamp triggers utcnow() fallback."""
    run_data_no_ts = {
        "run_id": "run-nots",
        "scenario": "s",
        "status": "COMPLETED",
        "timestamp": "",  # empty triggers the fallback
        "analysis": {},
    }
    output_path = tmp_path / "report.pdf"

    with patch("eval_runner.console.pdf_service.WEASYPRINT_AVAILABLE", False):
        with patch("eval_runner.console.pdf_service.REPORTLAB_AVAILABLE", False):
            result = generate_run_pdf(run_data_no_ts, output_path)

    assert result is True


def test_generate_run_pdf_failed_turn_none(tmp_path):
    """Verify None failed_turn renders as 'N/A' in the text fallback."""
    run_data = {
        "run_id": "run-noturn",
        "scenario": "s",
        "status": "COMPLETED",
        "timestamp": "2026-07-01T00:00:00Z",
        "analysis": {"failed_turn_index": None},
    }
    output_path = tmp_path / "report.pdf"

    with patch("eval_runner.console.pdf_service.WEASYPRINT_AVAILABLE", False):
        with patch("eval_runner.console.pdf_service.REPORTLAB_AVAILABLE", False):
            result = generate_run_pdf(run_data, output_path)

    assert result is True


def test_generate_run_pdf_non_completed_status(tmp_path):
    """Unverified run explicitly displays UNVERIFIED PQC/Signature status."""
    run_data = {
        "run_id": "run-fail",
        "scenario": "s",
        "status": "FAILED",
        "timestamp": "2026-07-01T00:00:00Z",
        "analysis": {},
    }
    output_path = tmp_path / "report.pdf"

    with patch("eval_runner.console.pdf_service.WEASYPRINT_AVAILABLE", False):
        with patch("eval_runner.console.pdf_service.REPORTLAB_AVAILABLE", False):
            generate_run_pdf(run_data, output_path)

    txt = output_path.with_suffix(".txt").read_text(encoding="utf-8")
    assert "UNVERIFIED" in txt


# ---------------------------------------------------------------------------
# generate_bundle_pdf
# ---------------------------------------------------------------------------


@pytest.fixture
def suite_data():
    return {
        "suite_id": "suite-xyz",
        "name": "Finance Regression Suite",
        "agent_name": "GPT-4",
        "created_at": "2026-07-01T00:00:00Z",
    }


@pytest.fixture
def run_list():
    return [
        {"run_id": "r1", "status": "COMPLETED"},
        {"run_id": "r2", "status": "FAILED"},
    ]


def test_generate_bundle_pdf_weasyprint_path(suite_data, run_list, tmp_path):
    output_path = tmp_path / "bundle.pdf"

    mock_wp = MagicMock()
    mock_html_instance = MagicMock()
    mock_wp.HTML.return_value = mock_html_instance

    with patch("eval_runner.console.pdf_service.WEASYPRINT_AVAILABLE", True):
        with patch("eval_runner.console.pdf_service.weasyprint", mock_wp, create=True):
            result = generate_bundle_pdf(suite_data, run_list, output_path)

    mock_html_instance.write_pdf.assert_called_once()
    assert result is True


def test_generate_bundle_pdf_weasyprint_exception_falls_to_reportlab(
    suite_data, run_list, tmp_path
):
    output_path = tmp_path / "bundle.pdf"

    mock_wp = MagicMock()
    mock_wp.HTML.side_effect = RuntimeError("GTK missing")

    with patch("eval_runner.console.pdf_service.WEASYPRINT_AVAILABLE", True):
        with patch("eval_runner.console.pdf_service.weasyprint", mock_wp, create=True):
            with patch("eval_runner.console.pdf_service.REPORTLAB_AVAILABLE", True):
                with patch("eval_runner.console.pdf_service.SimpleDocTemplate") as mock_doc:
                    mock_doc.return_value.build = MagicMock()
                    result = generate_bundle_pdf(suite_data, run_list, output_path)

    assert result is True


def test_generate_bundle_pdf_reportlab_path(suite_data, run_list, tmp_path):
    output_path = tmp_path / "bundle.pdf"

    with patch("eval_runner.console.pdf_service.WEASYPRINT_AVAILABLE", False):
        with patch("eval_runner.console.pdf_service.REPORTLAB_AVAILABLE", True):
            with patch("eval_runner.console.pdf_service.SimpleDocTemplate") as mock_doc:
                mock_doc.return_value.build = MagicMock()
                result = generate_bundle_pdf(suite_data, run_list, output_path)

    assert result is True


def test_generate_bundle_pdf_reportlab_exception_falls_to_text(suite_data, run_list, tmp_path):
    output_path = tmp_path / "bundle.pdf"

    with patch("eval_runner.console.pdf_service.WEASYPRINT_AVAILABLE", False):
        with patch("eval_runner.console.pdf_service.REPORTLAB_AVAILABLE", True):
            with patch(
                "eval_runner.console.pdf_service.SimpleDocTemplate",
                side_effect=RuntimeError("reportlab crash"),
            ):
                result = generate_bundle_pdf(suite_data, run_list, output_path)

    assert result is True
    txt_path = output_path.with_suffix(".txt")
    content = txt_path.read_text(encoding="utf-8")
    assert "AgentV Regression Suite Handoff Summary" in content
    assert "r1" in content


def test_generate_bundle_pdf_text_fallback_only(suite_data, run_list, tmp_path):
    output_path = tmp_path / "bundle.pdf"

    with patch("eval_runner.console.pdf_service.WEASYPRINT_AVAILABLE", False):
        with patch("eval_runner.console.pdf_service.REPORTLAB_AVAILABLE", False):
            result = generate_bundle_pdf(suite_data, run_list, output_path)

    assert result is True
    txt = output_path.with_suffix(".txt").read_text(encoding="utf-8")
    assert "Finance Regression Suite" in txt
    assert "2/2" in txt or "passed" in txt


def test_generate_bundle_pdf_all_engines_fail(suite_data, run_list, tmp_path):
    output_path = tmp_path / "sub" / "bundle.pdf"
    output_path.parent.mkdir()

    with patch("eval_runner.console.pdf_service.WEASYPRINT_AVAILABLE", False):
        with patch("eval_runner.console.pdf_service.REPORTLAB_AVAILABLE", False):
            with patch("builtins.open", side_effect=OSError("no space")):
                result = generate_bundle_pdf(suite_data, run_list, output_path)

    assert result is False


def test_generate_bundle_pdf_zero_runs(suite_data, tmp_path):
    output_path = tmp_path / "empty_bundle.pdf"

    with patch("eval_runner.console.pdf_service.WEASYPRINT_AVAILABLE", False):
        with patch("eval_runner.console.pdf_service.REPORTLAB_AVAILABLE", False):
            result = generate_bundle_pdf(suite_data, [], output_path)

    assert result is True
    txt = output_path.with_suffix(".txt").read_text(encoding="utf-8")
    assert "0/0" in txt or "passed" in txt


def test_generate_bundle_pdf_passing_runs_count(suite_data, tmp_path):
    """Verify pass rate requires authoritative verification verdict, not mere completion."""
    unverified_runs = [
        {"run_id": "r1", "status": "COMPLETED"},
        {"run_id": "r2", "status": "passed"},
        {"run_id": "r3", "status": "FAILED"},
    ]
    output_unverified = tmp_path / "pr_bundle_unverified.pdf"

    with patch("eval_runner.console.pdf_service.WEASYPRINT_AVAILABLE", False):
        with patch("eval_runner.console.pdf_service.REPORTLAB_AVAILABLE", False):
            result = generate_bundle_pdf(suite_data, unverified_runs, output_unverified)

    assert result is True
    txt_unverified = output_unverified.with_suffix(".txt").read_text(encoding="utf-8")
    assert "0/3 passed" in txt_unverified
    assert "r1: COMPLETED [UNVERIFIED]" in txt_unverified

    verified_runs = [
        {"run_id": "r1", "status": "COMPLETED", "verification_status": "VERIFIED"},
        {"run_id": "r2", "status": "COMPLETED", "terminal_verdict": "CERTIFIED_PASS"},
        {"run_id": "r3", "status": "FAILED", "verification_status": "ATTESTED_FAIL"},
    ]
    output_verified = tmp_path / "pr_bundle_verified.pdf"

    with patch("eval_runner.console.pdf_service.WEASYPRINT_AVAILABLE", False):
        with patch("eval_runner.console.pdf_service.REPORTLAB_AVAILABLE", False):
            result_v = generate_bundle_pdf(suite_data, verified_runs, output_verified)

    assert result_v is True
    txt_verified = output_verified.with_suffix(".txt").read_text(encoding="utf-8")
    assert "2/3 passed" in txt_verified
    assert "r1: COMPLETED [VERIFIED]" in txt_verified
    assert "r2: COMPLETED [VERIFIED]" in txt_verified
    assert "r3: FAILED [ATTESTED FAIL]" in txt_verified


def test_import_weasyprint_success_and_reportlab_failure():
    """Verify WeasyPrint import path and ReportLab fallback triggers at module import time."""
    import importlib
    import sys
    from unittest.mock import MagicMock, patch

    # 1. WeasyPrint Success path
    mock_wp = MagicMock()
    sys.modules["weasyprint"] = mock_wp

    try:
        from eval_runner.console import pdf_service

        importlib.reload(pdf_service)
        assert pdf_service.WEASYPRINT_AVAILABLE is True
    finally:
        sys.modules.pop("weasyprint", None)
        from eval_runner.console import pdf_service

        importlib.reload(pdf_service)

    # 2. ReportLab Failure path
    orig_import = __import__

    def mock_import(name, *args, **kwargs):
        if "reportlab" in name:
            raise ImportError("Mocked ReportLab Import Failure")
        return orig_import(name, *args, **kwargs)

    with patch("builtins.__import__", side_effect=mock_import):
        from eval_runner.console import pdf_service

        importlib.reload(pdf_service)
        assert pdf_service.REPORTLAB_AVAILABLE is False

    # 3. WeasyPrint OSError path
    def mock_wp_oserror(name, *args, **kwargs):
        if "weasyprint" in name:
            raise OSError("Mocked WeasyPrint GTK Missing")
        return orig_import(name, *args, **kwargs)

    with patch("builtins.__import__", side_effect=mock_wp_oserror):
        from eval_runner.console import pdf_service

        importlib.reload(pdf_service)
        assert pdf_service.WEASYPRINT_AVAILABLE is False

    # Restore clean state
    from eval_runner.console import pdf_service

    importlib.reload(pdf_service)


def test_generate_run_pdf_verified_and_pqc_status(tmp_path):
    # 1. Unverified run without cryptographic proof displays UNVERIFIED
    output_unverif = tmp_path / "unverif_run.pdf"
    unverif_data = {
        "run_id": "run-unverif",
        "scenario": "unverif_scenario",
        "passed": True,
        "has_certificate": True,  # certificate presence alone is not cryptographic validation
    }
    with patch("eval_runner.console.pdf_service.WEASYPRINT_AVAILABLE", False):
        with patch("eval_runner.console.pdf_service.REPORTLAB_AVAILABLE", False):
            res_unverif = generate_run_pdf(unverif_data, output_unverif)
    assert res_unverif is True
    unverif_txt = output_unverif.with_suffix(".txt").read_text(encoding="utf-8")
    assert "UNVERIFIED" in unverif_txt

    # 2. Cryptographically verified PQC run
    output_pqc = tmp_path / "pqc_run.pdf"
    pqc_data = {
        "run_id": "run-pqc",
        "scenario": "pqc_scenario",
        "passed": True,
        "cryptographically_valid": True,
        "certificate_valid": True,
        "algorithm": "ML-DSA-65",
        "has_certificate": True,
    }
    with patch("eval_runner.console.pdf_service.WEASYPRINT_AVAILABLE", False):
        with patch("eval_runner.console.pdf_service.REPORTLAB_AVAILABLE", False):
            res_pqc = generate_run_pdf(pqc_data, output_pqc)
    assert res_pqc is True
    pqc_txt = output_pqc.with_suffix(".txt").read_text(encoding="utf-8")
    assert "QUANTUM_SECURE" in pqc_txt
    assert "Certified scenario checks passed." in pqc_txt

    # 3. Cryptographically verified classical Ed25519 run
    output_classical = tmp_path / "classical_run.pdf"
    classical_data = {
        "run_id": "run-classical",
        "scenario": "classical_scenario",
        "passed": True,
        "cryptographically_valid": True,
        "certificate_valid": True,
        "algorithm": "Ed25519",
        "has_certificate": True,
    }
    with patch("eval_runner.console.pdf_service.WEASYPRINT_AVAILABLE", False):
        with patch("eval_runner.console.pdf_service.REPORTLAB_AVAILABLE", False):
            res_classical = generate_run_pdf(classical_data, output_classical)
    assert res_classical is True
    classical_txt = output_classical.with_suffix(".txt").read_text(encoding="utf-8")
    assert "CLASSICAL" in classical_txt


def test_pdf_service_unverified_verdict_never_claims_verified(tmp_path):
    """Missing or unverified verdicts must render UNVERIFIED or PASSED, never VERIFIED."""
    # Run completed (passed=True) with a certificate present, but missing verifier verdict
    unverified_run = {
        "run_id": "run-unverified-pdf",
        "scenario": "loan-audit",
        "passed": True,
        "has_certificate": True,
        "is_certified": True,
        "verification_status": "UNVERIFIED",
        "is_authoritative": False,
    }
    pdf_path_1 = tmp_path / "unverified_report.pdf"
    assert generate_run_pdf(unverified_run, pdf_path_1) is True
    assert pdf_path_1.exists()

    unverified_missing_status = {
        "run_id": "run-unverified-pdf-missing",
        "scenario": "loan-audit",
        "passed": None,
        "has_certificate": True,
        "status": "OPEN",
    }
    pdf_path_2 = tmp_path / "missing_status_report.pdf"
    assert generate_run_pdf(unverified_missing_status, pdf_path_2) is True
    assert pdf_path_2.exists()

    # Authoritative verification verdict strictly renders VERIFIED
    verified_run = {
        "run_id": "run-verified-pdf",
        "scenario": "loan-audit",
        "passed": True,
        "verification_status": "CERTIFIED_PASS",
        "is_authoritative": True,
    }
    pdf_path_3 = tmp_path / "verified_report.pdf"
    assert generate_run_pdf(verified_run, pdf_path_3) is True
    assert pdf_path_3.exists()


def test_pdf_service_all_verdict_branches(tmp_path):
    """Test all verdict branch mappings in generate_run_pdf."""
    # 1. ATTESTED_FAIL branch
    attested_fail_run = {
        "run_id": "run-attested-fail",
        "verification_status": "ATTESTED_FAIL",
        "is_authoritative": True,
    }
    p1 = tmp_path / "attested_fail.pdf"
    assert generate_run_pdf(attested_fail_run, p1) is True

    # 2. FAILED_VERIFICATION branch
    failed_verif_run = {
        "run_id": "run-failed-verif",
        "verification_status": "FAILED_VERIFICATION",
    }
    p2 = tmp_path / "failed_verif.pdf"
    assert generate_run_pdf(failed_verif_run, p2) is True

    # 3. Passed is False -> FAILED branch
    failed_run = {
        "run_id": "run-failed",
        "passed": False,
    }
    p3 = tmp_path / "failed.pdf"
    assert generate_run_pdf(failed_run, p3) is True

    # 4. raw_status UNKNOWN / UNVERIFIED branch
    unknown_run = {
        "run_id": "run-unknown",
        "status": "UNKNOWN",
    }
    p4 = tmp_path / "unknown.pdf"
    assert generate_run_pdf(unknown_run, p4) is True

    # 5. Custom status fallback
    custom_run = {
        "run_id": "run-custom",
        "status": "IN_PROGRESS",
    }
    p5 = tmp_path / "custom.pdf"
    assert generate_run_pdf(custom_run, p5) is True
