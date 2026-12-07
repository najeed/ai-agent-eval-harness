import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

from agentv_runtime.evidence_graph import build_evidence_graph_from_events
from agentv_runtime.finalization import EvaluatorFinalizationRecord
from agentv_runtime.manifest import compute_scenario_hash
from eval_runner import config

# SUT
from eval_runner.console.routes.trust import trust_bp
from eval_runner.utils import rmtree_resilient


def _make_finalization_event(
    run_id: str,
    scenario_id: str,
    events: list[str],
    outcome: str = "pass",
    score: float = 1.0,
    run_dir: Any = None,
) -> str:
    """Build a cryptographically-valid EvaluatorFinalizationRecord event."""
    from pathlib import Path

    from agentv_runtime.manifest import ExecutionManifest

    parsed = []
    for line in events:
        line = line.strip()
        if line:
            try:
                parsed.append((json.loads(line), line))
            except Exception:
                pass

    ev_graph = build_evidence_graph_from_events(parsed)
    evidence_root = ev_graph.get(
        "evidence_root_hash",
        f"sha3_256:{hashlib.sha3_256(b'empty').hexdigest()}",
    )

    scenario_data = {"id": scenario_id, "version": "1.0.0"}
    scen_hash = compute_scenario_hash(scenario_data)
    exec_manifest = ExecutionManifest(
        manifest_id=f"man_{run_id}",
        scenario_id=scenario_id,
        scenario_version="1.0.0",
        scenario_hash=scen_hash,
    )
    exec_manifest_hash = exec_manifest.compute_manifest_hash()
    if run_dir is not None:
        (Path(run_dir) / "execution_manifest.json").write_text(
            json.dumps(exec_manifest.to_dict()), encoding="utf-8"
        )

    last_seq = parsed[-1][0].get("_seq", len(parsed)) if parsed else 0
    rec = EvaluatorFinalizationRecord(
        finalization_id=f"fin_{run_id}",
        run_id=run_id,
        execution_manifest_hash=exec_manifest_hash,
        scenario_id=scenario_id,
        scenario_version="1.0.0",
        scenario_hash=scen_hash,
        evaluator_identity="test_evaluator",
        evaluator_config_hash="sha3_256:abc123",
        required_oracle_ids=[],
        evidence_root_hash=evidence_root,
        outcome=outcome,
        score=score,
        terminal_seq=last_seq,
    )
    rec = rec.sign()
    fin_dict = rec.to_dict()
    return json.dumps({"event": "evaluator_finalization", "data": fin_dict})


def _sync_capture_receipt(console_jail: dict[str, Any], run_id: str) -> None:
    from eval_runner.reference.local_run_store import LocalFileRunStore
    from eval_runner.utils import crypto

    store = LocalFileRunStore(console_jail["runs"])
    raw = store.get_trace_bytes(run_id) or b""
    lines = [json.loads(line) for line in raw.splitlines() if line.strip()]
    count = len(lines)
    terminal_seq = max(
        (e.get("_seq") for e in lines if isinstance(e.get("_seq"), int)),
        default=count,
    )
    store.update_run_status(
        run_id,
        "OPEN",
        details={
            "evidence_capture": {
                "complete": True,
                "event_count": count,
                "terminal_seq": terminal_seq,
                "trace_hash": "sha3_256:" + crypto.checksum(raw),
            }
        },
    )


@pytest.fixture(scope="module")
def console_jail(request):
    worker_id = getattr(request.config, "workerinput", {}).get("workerid", "master")
    tmp_root = Path(tempfile.gettempdir()) / f"aes_console_trust_jail_{worker_id}"
    root = tmp_root / "root"
    runs = root / "runs"

    if tmp_root.exists():
        rmtree_resilient(tmp_root)

    os.makedirs(runs, exist_ok=True)
    yield {"root": root, "runs": runs}

    if tmp_root.exists():
        rmtree_resilient(tmp_root)


@pytest.fixture
def client(console_jail, monkeypatch):
    from eval_runner.reference.local_run_store import LocalFileRunStore

    app = Flask(__name__)
    app.secret_key = "test-secret"
    monkeypatch.setenv("AGENTV_TEST_AUTH_BYPASS", "1")
    store = LocalFileRunStore(console_jail["runs"])
    app.extensions["agentv_run_store"] = store
    app.register_blueprint(trust_bp)

    monkeypatch.setattr(config, "PROJECT_ROOT", console_jail["root"])
    monkeypatch.setattr(config, "RUN_LOG_DIR", console_jail["runs"])
    trust_root = console_jail["root"] / ".aes" / "keys"
    trust_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "TRUST_ROOT", trust_root)

    with patch("eval_runner.console.auth_manager.require_permission", lambda _: lambda f: f):
        yield app.test_client()


def test_certify_run_missing_id(client):
    res = client.post("/api/v1/certify", json={})
    assert res.status_code == 400
    assert "run_id is required" in res.get_json()["error"]


def test_certify_run_404(client):
    res = client.post("/api/v1/certify", json={"run_id": "ghost_run"})
    assert res.status_code == 404
    assert "vault not found" in res.get_json()["error"]


def test_certify_run_rejects_incomplete_signer_output(client, console_jail):
    run_id = "test_run_1"
    run_dir = console_jail["runs"] / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    start_ev = json.dumps(
        {
            "_seq": 1,
            "event": "run_start",
            "scenario_id": "scen_1",
            "data": {"execution_mode": "live", "execution_mode_declared": True},
        }
    )
    assert_ev = json.dumps(
        {"_seq": 2, "event": "assertion_evaluated", "assertion": "check_1", "passed": True}
    )
    end_ev = json.dumps({"_seq": 3, "event": "run_end", "data": {"status": "pass", "score": 1.0}})
    core_events = [start_ev, assert_ev, end_ev]
    fin_ev = _make_finalization_event(run_id, "scen_1", core_events, run_dir=run_dir)
    fin_dict = json.loads(fin_ev)
    fin_dict["_seq"] = 4
    fin_ev_str = json.dumps(fin_dict)
    (run_dir / "run.jsonl").write_text(
        "\n".join(core_events + [fin_ev_str]) + "\n", encoding="utf-8"
    )
    _sync_capture_receipt(console_jail, run_id)

    with (
        patch("eval_runner.verifier.TraceVerifier.sign_trace_bytes") as mock_sign,
        patch(
            "eval_runner.loader.load_scenario", return_value={"id": "scen_1", "version": "1.0.0"}
        ),
    ):
        mock_sign.return_value = {
            "trace_hash": "fake_hash",
            "compliance": {"status": "pass", "score": 1.0},
            "execution_mode": "live",
            "provisional": False,
        }
        res = client.post(
            "/api/v1/certify",
            json={"run_id": run_id},
        )
        assert res.status_code == 400
        assert "CertificateSelfVerificationFailed" in res.get_json()["error"]
        assert not (run_dir / "run_manifest.json").exists()


def test_certify_run_rejects_caller_supplied_scenario_data(client, console_jail):
    run_id = "caller_scen_run"
    run_dir = console_jail["runs"] / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    res = client.post(
        "/api/v1/certify",
        json={"run_id": run_id, "scenario_data": {"id": "malicious_scenario", "version": "1.0.0"}},
    )
    assert res.status_code == 400
    assert "Caller-supplied scenario_data is rejected" in res.get_json()["error"]


def test_certify_run_inconclusive_missing_terminal_fails_closed(client, console_jail):
    run_id = "inconclusive_run"
    run_dir = console_jail["runs"] / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    start_ev = json.dumps(
        {
            "_seq": 1,
            "event": "run_start",
            "data": {"execution_mode": "live", "execution_mode_declared": True},
        }
    )
    end_ev = json.dumps(
        {"_seq": 2, "event": "run_end", "data": {"status": "inconclusive", "score": 0.0}}
    )
    (run_dir / "run.jsonl").write_text(f"{start_ev}\n{end_ev}\n", encoding="utf-8")
    _sync_capture_receipt(console_jail, run_id)

    res = client.post("/api/v1/certify", json={"run_id": run_id})
    assert res.status_code == 400
    assert "inconclusive" in res.get_json()["error"]


def test_certify_run_fail_closed_computed_fail(client, console_jail):
    run_id = "computed_fail_run"
    run_dir = console_jail["runs"] / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    start_ev = json.dumps(
        {
            "_seq": 1,
            "event": "run_start",
            "scenario_id": "scen_1",
            "data": {"execution_mode": "live", "execution_mode_declared": True},
        }
    )
    assert_ev = json.dumps(
        {"_seq": 2, "event": "assertion_evaluated", "assertion": "check_1", "passed": False}
    )
    end_ev = json.dumps({"_seq": 3, "event": "run_end", "data": {"status": "fail", "score": 0.0}})
    core_events = [start_ev, assert_ev, end_ev]
    fin_ev = _make_finalization_event(
        run_id, "scen_1", core_events, outcome="fail", score=0.0, run_dir=run_dir
    )
    fin_dict = json.loads(fin_ev)
    fin_dict["_seq"] = 4
    fin_ev_str = json.dumps(fin_dict)
    (run_dir / "run.jsonl").write_text(
        "\n".join(core_events + [fin_ev_str]) + "\n", encoding="utf-8"
    )
    _sync_capture_receipt(console_jail, run_id)

    with (
        patch("eval_runner.verifier.TraceVerifier.sign_trace_bytes") as mock_sign,
        patch(
            "eval_runner.loader.load_scenario", return_value={"id": "scen_1", "version": "1.0.0"}
        ),
    ):
        mock_sign.return_value = {
            "trace_hash": "fake_hash",
            "compliance": {"status": "fail", "score": 0.0},
            "execution_mode": "live",
            "provisional": False,
        }
        # Attempt to override computed fail with pass
        res = client.post(
            "/api/v1/certify",
            json={
                "run_id": run_id,
                "status": "pass",
            },
        )
        assert res.status_code == 400
        # Assert that sign_trace_bytes received fail
        assert mock_sign.call_args[1]["compliance_status"] == "fail"


def test_verify_run_public_404(client):
    res = client.get("/api/v1/verify/none")
    assert res.status_code == 404


def test_verify_run_public_unsealed_rejected(client, console_jail):
    """Verify that unsealed runs return 400 with unsealed error."""
    run_id = "verify_unsealed"
    run_dir = console_jail["runs"] / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.jsonl").write_text("trace", encoding="utf-8")
    manifest = {
        "compliance_status": "pass",
        "compliance_score": 1.0,
        "trace_hash": "h",
        "hash_algorithm": "sha3_256",
        "execution_mode": "live",
    }
    (run_dir / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    res = client.get(f"/api/v1/verify/{run_id}")
    assert res.status_code == 400
    data = res.get_json()
    assert data["verified"] is False
    assert "is not sealed" in data["error"]


def test_verify_run_public_compliant(client, console_jail):
    run_id = "verify_ok"
    run_dir = console_jail["runs"] / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.jsonl").write_text("trace", encoding="utf-8")
    (run_dir / ".sealed").touch()
    manifest = {
        "compliance_status": "pass",
        "compliance_score": 1.0,
        "trace_hash": "h",
        "hash_algorithm": "sha3_256",
        "execution_mode": "live",
    }
    (run_dir / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    with patch("eval_runner.verifier.TraceVerifier.verify_trace_bytes", return_value=True):
        res = client.get(f"/api/v1/verify/{run_id}")
        assert res.status_code == 200
        assert res.get_json()["verified"] is True
        assert res.get_json()["terminal_verdict"] == "CERTIFIED_PASS"


def test_verify_run_public_non_compliant_score(client, console_jail):
    run_id = "verify_fail"
    run_dir = console_jail["runs"] / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.jsonl").write_text("trace", encoding="utf-8")
    (run_dir / ".sealed").touch()
    manifest = {
        "compliance": {"status": "fail", "score": 0.5},
        "trace_hash": "h",
        "hash_algorithm": "sha3_256",
        "execution_mode": "live",
    }
    (run_dir / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    with patch("eval_runner.verifier.TraceVerifier.verify_trace_bytes", return_value=True):
        res = client.get(f"/api/v1/verify/{run_id}")
        assert res.status_code == 200
        data = res.get_json()
        assert data["verified"] is False
        assert data["policy_compliant"] is False
        assert data["compliance_score"] == 0.5
        assert data["cryptographically_valid"] is True
        assert data["terminal_verdict"] == "ATTESTED_FAIL"


@pytest.mark.parametrize(
    ("integrity", "passed", "claimed_status"),
    [(False, False, "pass"), (True, False, "pass"), (True, True, "fail")],
)
def test_trust_display_uses_shared_verdict_instead_of_manifest_claims(
    client, console_jail, integrity, passed, claimed_status
):
    run_id = f"shared-verdict-{integrity}-{passed}"
    run_dir = console_jail["runs"] / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.jsonl").write_text("trace", encoding="utf-8")
    (run_dir / ".sealed").touch()
    (run_dir / "run_manifest.json").write_text(
        json.dumps({"execution_mode": "live", "compliance_status": claimed_status}),
        encoding="utf-8",
    )
    terminal = "CERTIFIED_PASS" if passed else "ATTESTED_FAIL" if integrity else "UNVERIFIED"
    result = {
        "is_valid": integrity,
        "verified": passed,
        "terminal_verdict": terminal,
        "verification_status": "VERIFIED" if passed else terminal,
    }
    with patch("eval_runner.verifier.TraceVerifier.verify_run", return_value=result):
        response = client.get(f"/api/v1/verify/{run_id}")
    assert response.status_code == 200
    body = response.get_json()
    assert body["verified"] is passed
    assert body["evaluation_passed"] is passed
    assert body["policy_compliant"] is passed
    assert body["certificate_authoritative"] is integrity
    assert body["evaluation_verdict"] == (
        "pass" if passed else "fail" if integrity else "UNVERIFIED"
    )


def test_verify_run_exception(client, console_jail):
    """A filesystem-only vault is not evidence visible to the console."""
    run_id = "verify_error"
    run_dir = console_jail["runs"] / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.jsonl").write_text("trace", encoding="utf-8")
    (run_dir / ".sealed").touch()
    (run_dir / "run_manifest.json").write_text("bad data", encoding="utf-8")

    res = client.get(f"/api/v1/verify/{run_id}")
    assert res.status_code == 404
    assert "error" in res.get_json()


def test_get_identity_public_key_success(client):
    with patch(
        "eval_runner.console.routes.trust.identity.IdentityService.get_public_key"
    ) as mock_get:
        mock_key = MagicMock()
        mock_key.public_bytes.return_value = b"PEM_KEY"
        mock_get.return_value = mock_key

        res = client.get("/api/v1/identity/sys1/public_key")
        assert res.status_code == 200
        assert "PEM_KEY" in res.get_json()["public_key"]


def test_get_identity_public_key_404(client):
    with patch(
        "eval_runner.console.routes.trust.identity.IdentityService.get_public_key",
        side_effect=ValueError("not found"),
    ):
        res = client.get("/api/v1/identity/ghost/public_key")
        assert res.status_code == 404


def test_verify_run_cryptographic_proof(client, console_jail):
    run_id = "verify_crypto"
    run_dir = console_jail["runs"] / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.jsonl").write_text("trace", encoding="utf-8")
    (run_dir / ".sealed").touch()
    manifest = {
        "compliance": {"status": "pass", "score": 1.0},
        "trace_hash": "h",
        "hash_algorithm": "sha3_256",
        "execution_mode": "live",
        "provenance_chain": [{"signer": "sys1"}],
    }
    (run_dir / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    with patch("eval_runner.verifier.TraceVerifier.verify_trace_bytes", return_value=True):
        res = client.get(f"/api/v1/verify/{run_id}")
        assert res.status_code == 200
        assert res.get_json()["verified"] is True
        assert "ED25519" in res.get_json()["method"]


def test_certify_run_generic_exception(client, console_jail):
    run_id = "crash_run"
    run_dir = console_jail["runs"] / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    start_ev = json.dumps(
        {
            "_seq": 1,
            "event": "run_start",
            "scenario_id": "scen_1",
            "data": {"execution_mode": "live", "execution_mode_declared": True},
        }
    )
    assert_ev = json.dumps(
        {"_seq": 2, "event": "assertion_evaluated", "assertion": "check_1", "passed": True}
    )
    end_ev = json.dumps({"_seq": 3, "event": "run_end", "data": {"status": "pass", "score": 1.0}})
    core_events = [start_ev, assert_ev, end_ev]
    fin_ev = _make_finalization_event(run_id, "scen_1", core_events, run_dir=run_dir)
    fin_dict = json.loads(fin_ev)
    fin_dict["_seq"] = 4
    fin_ev_str = json.dumps(fin_dict)
    (run_dir / "run.jsonl").write_text(
        "\n".join(core_events + [fin_ev_str]) + "\n", encoding="utf-8"
    )
    _sync_capture_receipt(console_jail, run_id)

    with (
        patch(
            "eval_runner.verifier.TraceVerifier.sign_trace_bytes",
            side_effect=Exception("Critical Failure"),
        ),
        patch(
            "eval_runner.loader.load_scenario", return_value={"id": "scen_1", "version": "1.0.0"}
        ),
    ):
        res = client.post(
            "/api/v1/certify",
            json={"run_id": run_id},
        )
        assert res.status_code == 500
        assert "Critical Failure" in res.get_json()["error"]


def test_read_run_truth_level_branches(client, console_jail):
    # Truth level is derived from the provider manifest by the verification
    # route; there is no console-side trace scanner any more.
    res = client.get("/api/v1/verify/nonexistent_run")
    assert res.status_code == 404


def test_get_identity_public_key_none_and_private_key_none(client):
    from eval_runner.console.routes.trust import _private_key_pem_bytes

    # Public key returns None
    with patch(
        "eval_runner.console.routes.trust.identity.IdentityService.get_public_key",
        return_value=None,
    ):
        res = client.get("/api/v1/identity/sys_none/public_key")
        assert res.status_code == 404

    # Private key returns None
    with patch(
        "eval_runner.console.routes.trust.identity.IdentityService.get_private_key",
        return_value=None,
    ):
        with pytest.raises(ValueError, match="No signing identity available"):
            _private_key_pem_bytes("sys_none")


def test_extension_signing_and_verification_endpoints(client, monkeypatch):
    # Sign manifest invalid (non-dict)
    res_sign_invalid = client.post("/api/v1/extensions/sign", json={"manifest": "not-a-dict"})
    assert res_sign_invalid.status_code == 400

    # Sign manifest missing required field raising ExtensionContractError
    res_sign_missing = client.post(
        "/api/v1/extensions/sign", json={"manifest": {"extension_id": "only_id"}}
    )
    assert res_sign_missing.status_code == 400
    assert "Invalid manifest" in res_sign_missing.get_json()["error"]

    # _public_key_pem_bytes returns None
    from eval_runner.console.routes.trust import _public_key_pem_bytes

    with patch("eval_runner.identity.IdentityService.get_public_key", return_value=None):
        assert _public_key_pem_bytes("ghost_identity") is None

    # Sign manifest signing exception (500)
    valid_manifest = {
        "extension_id": "ext-1",
        "display_name": "Extension 1",
        "version": "1.0.0",
        "remote_entry": "http://127.0.0.1:8080/ext.js",
        "sri_hash": "sha3-256-dummy",
        "publisher": "dev_publisher",
        "capabilities": ["routes", "navigation"],
    }
    with patch(
        "eval_runner.console.routes.trust._private_key_pem_bytes",
        side_effect=OSError("Key unreadable"),
    ):
        res_sign_500 = client.post("/api/v1/extensions/sign", json={"manifest": valid_manifest})
        assert res_sign_500.status_code == 500

    # Successful signing
    res_sign = client.post("/api/v1/extensions/sign", json={"manifest": valid_manifest})
    assert res_sign.status_code == 200
    sig_data = res_sign.get_json()
    assert "signature" in sig_data

    # Verify publisher non-dict manifest
    res_ver_nodict = client.post(
        "/api/v1/extensions/verify-publisher", json={"manifest": "not-dict"}
    )
    assert res_ver_nodict.status_code == 400

    # Verify publisher contract violation
    res_ver_viol = client.post(
        "/api/v1/extensions/verify-publisher",
        json={"manifest": {"extension_id": "bad", "display_name": "Bad", "version": "not-semver"}},
    )
    assert res_ver_viol.status_code == 400
    assert res_ver_viol.get_json()["reason"] == "contract-violation"

    # Verify publisher missing signature
    res_ver_nosig = client.post(
        "/api/v1/extensions/verify-publisher",
        json={"manifest": {**valid_manifest, "signature": ""}},
    )
    assert res_ver_nosig.status_code == 200
    assert res_ver_nosig.get_json()["reason"] == "missing-signature"

    # Verify publisher missing publisher name
    res_ver_nopub = client.post(
        "/api/v1/extensions/verify-publisher",
        json={"manifest": {**valid_manifest, "publisher": "", "signature": sig_data["signature"]}},
    )
    assert res_ver_nopub.status_code == 200
    assert res_ver_nopub.get_json()["reason"] == "missing-publisher"

    # Verify publisher unknown publisher
    with patch("eval_runner.console.routes.trust._public_key_pem_bytes", return_value=None):
        res_ver_unknown = client.post(
            "/api/v1/extensions/verify-publisher",
            json={
                "manifest": {
                    **valid_manifest,
                    "publisher": "ghost_pub",
                    "signature": sig_data["signature"],
                },
            },
        )
        assert res_ver_unknown.status_code == 200
        assert res_ver_unknown.get_json()["reason"] == "unknown-publisher"

    # Verify publisher signature mismatch
    res_ver_bad_sig = client.post(
        "/api/v1/extensions/verify-publisher",
        json={
            "manifest": {**valid_manifest, "signature": "00" * 64},
        },
    )
    assert res_ver_bad_sig.status_code == 200
    assert res_ver_bad_sig.get_json()["tier"] == "invalid-signature"
    assert res_ver_bad_sig.get_json()["reason"] == "signature-mismatch"

    # Verify publisher community tier
    monkeypatch.setenv("AGENTV_OFFICIAL_PUBLISHERS", "other_corp")
    res_ver_comm = client.post(
        "/api/v1/extensions/verify-publisher",
        json={
            "manifest": {**valid_manifest, "signature": sig_data["signature"]},
        },
    )
    assert res_ver_comm.status_code == 200
    assert res_ver_comm.get_json()["tier"] == "community"
    assert res_ver_comm.get_json()["valid"] is True

    # Verify publisher official tier
    monkeypatch.setenv("AGENTV_OFFICIAL_PUBLISHERS", "dev_publisher,sec_corp")
    res_ver_official = client.post(
        "/api/v1/extensions/verify-publisher",
        json={
            "manifest": {**valid_manifest, "signature": sig_data["signature"]},
        },
    )
    assert res_ver_official.status_code == 200
    assert res_ver_official.get_json()["tier"] == "official"
    assert res_ver_official.get_json()["valid"] is True

    assert res_ver_official.status_code == 200
    assert res_ver_official.get_json()["tier"] == "official"
    assert res_ver_official.get_json()["valid"] is True


def test_verify_run_trace_parse_error_fallback(client, console_jail):
    """Lines 140-141: bad UTF-8 trace bytes still proceed (events_data stays empty)."""
    run_id = "verify_parse_err"
    run_dir = console_jail["runs"] / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    # Write invalid UTF-8 bytes
    (run_dir / "run.jsonl").write_bytes(b"\xff\xfe not utf-8")
    (run_dir / ".sealed").touch()
    manifest = {
        "compliance_status": "pass",
        "compliance_score": 1.0,
        "trace_hash": "h",
        "hash_algorithm": "sha3_256",
        "execution_mode": "live",
        "verification_package": {
            "scenario_id": "s1",
            "scenario_version": "1.0.0",
            "scenario_hash": "sha3_256:abc",
            "manifest_id": "m1",
            "manifest_hash": "sha3_256:def",
            "execution_identity": {},
            "trace_hash": "sha3_256:abc",
            "trace_seal": {},
            "evidence_root_hash": "sha3_256:ev",
            "required_oracle_ids": [],
            "executed_oracle_results": [],
            "decision": {"decision": "PASS", "verdict": "VERIFIED"},
            "signature": None,
            "signer_identity": "sys",
        },
    }
    (run_dir / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    with (
        patch("eval_runner.verifier.TraceVerifier.verify_trace_bytes", return_value=False),
        patch(
            "eval_runner.verifier.VerificationAuthority.verify_package_artifacts",
            return_value={"verified": False, "failures": ["TraceEventsMissing: ..."]},
        ),
    ):
        res = client.get(f"/api/v1/verify/{run_id}")
    # Should not crash; is_valid becomes False due to failed pkg artifacts
    assert res.status_code == 200
    assert res.get_json()["verified"] is False


def test_verify_run_exec_manifest_read_error_fallback(client, console_jail):
    """Lines 148-149: corrupt execution_manifest.json silently falls back to main manifest."""
    run_id = "verify_exec_manifest_err"
    run_dir = console_jail["runs"] / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    trace_event = json.dumps({"event": "start", "_seq": 1})
    (run_dir / "run.jsonl").write_text(trace_event + "\n", encoding="utf-8")
    (run_dir / ".sealed").touch()
    # Write corrupt execution_manifest.json (not valid JSON)
    (run_dir / "execution_manifest.json").write_bytes(b"\xff\xfe corrupt")
    manifest = {
        "compliance_status": "pass",
        "compliance_score": 1.0,
        "trace_hash": "h",
        "hash_algorithm": "sha3_256",
        "execution_mode": "live",
        "verification_package": {
            "scenario_id": "s1",
            "scenario_version": "1.0.0",
            "scenario_hash": "sha3_256:abc",
            "manifest_id": "m1",
            "manifest_hash": "sha3_256:def",
            "execution_identity": {},
            "trace_hash": "sha3_256:abc",
            "trace_seal": {},
            "evidence_root_hash": "sha3_256:ev",
            "required_oracle_ids": [],
            "executed_oracle_results": [],
            "decision": {"decision": "PASS", "verdict": "VERIFIED"},
            "signature": None,
            "signer_identity": "sys",
        },
    }
    (run_dir / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    with (
        patch("eval_runner.verifier.TraceVerifier.verify_trace_bytes", return_value=True),
        patch(
            "eval_runner.verifier.VerificationAuthority.verify_package_artifacts",
            return_value={"verified": True, "failures": []},
        ),
    ):
        res = client.get(f"/api/v1/verify/{run_id}")
    # Falls back to main manifest for canonical_m; verification should proceed
    assert res.status_code == 200


def test_verify_run_scenario_resolved_read_error_fallback(client, console_jail):
    """Lines 156-157: corrupt scenario_resolved.json silently falls back (scen_data=None)."""
    run_id = "verify_scen_resolved_err"
    run_dir = console_jail["runs"] / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    trace_event = json.dumps({"event": "start", "_seq": 1})
    (run_dir / "run.jsonl").write_text(trace_event + "\n", encoding="utf-8")
    (run_dir / ".sealed").touch()
    # Write corrupt scenario_resolved.json
    (run_dir / "scenario_resolved.json").write_bytes(b"\xff\xfe corrupt")
    manifest = {
        "compliance_status": "pass",
        "compliance_score": 1.0,
        "trace_hash": "h",
        "hash_algorithm": "sha3_256",
        "execution_mode": "live",
        "verification_package": {
            "scenario_id": "s1",
            "scenario_version": "1.0.0",
            "scenario_hash": "sha3_256:abc",
            "manifest_id": "m1",
            "manifest_hash": "sha3_256:def",
            "execution_identity": {},
            "trace_hash": "sha3_256:abc",
            "trace_seal": {},
            "evidence_root_hash": "sha3_256:ev",
            "required_oracle_ids": [],
            "executed_oracle_results": [],
            "decision": {"decision": "PASS", "verdict": "VERIFIED"},
            "signature": None,
            "signer_identity": "sys",
        },
    }
    (run_dir / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    with (
        patch("eval_runner.verifier.TraceVerifier.verify_trace_bytes", return_value=True),
        patch(
            "eval_runner.verifier.VerificationAuthority.verify_package_artifacts",
            return_value={"verified": True, "failures": []},
        ),
    ):
        res = client.get(f"/api/v1/verify/{run_id}")
    # scen_data falls back to None; no crash
    assert res.status_code == 200


def test_verify_run_pkg_artifacts_fail_marks_invalid(client, console_jail):
    """Lines 168-172: verify_package_artifacts returning verified=False sets is_valid=False."""
    run_id = "verify_pkg_fail"
    run_dir = console_jail["runs"] / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    trace_event = json.dumps({"event": "start", "_seq": 1})
    (run_dir / "run.jsonl").write_text(trace_event + "\n", encoding="utf-8")
    (run_dir / ".sealed").touch()
    manifest = {
        "compliance_status": "pass",
        "compliance_score": 1.0,
        "trace_hash": "h",
        "hash_algorithm": "sha3_256",
        "execution_mode": "live",
        "verification_package": {
            "scenario_id": "s1",
            "scenario_version": "1.0.0",
            "scenario_hash": "sha3_256:abc",
            "manifest_id": "m1",
            "manifest_hash": "sha3_256:def",
            "execution_identity": {},
            "trace_hash": "sha3_256:abc",
            "trace_seal": {},
            "evidence_root_hash": "sha3_256:ev",
            "required_oracle_ids": [],
            "executed_oracle_results": [],
            "decision": {"decision": "PASS", "verdict": "VERIFIED"},
            "signature": None,
            "signer_identity": "sys",
        },
    }
    (run_dir / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    with (
        patch("eval_runner.verifier.TraceVerifier.verify_trace_bytes", return_value=False),
        patch(
            "eval_runner.verifier.VerificationAuthority.verify_package_artifacts",
            return_value={
                "verified": False,
                "failures": ["EvidenceRootMismatch: package=X actual=Y"],
            },
        ),
    ):
        res = client.get(f"/api/v1/verify/{run_id}")
    # is_valid=False means verified=False and UNVERIFIED terminal verdict
    assert res.status_code == 200
    data = res.get_json()
    assert data["verified"] is False
    assert data["terminal_verdict"] in ("UNVERIFIED", "ATTESTED_FAIL", "PROVISIONAL")


def test_get_verified_run_manifest_invalid_run_id(client):
    """Lines 247-254: path traversal run_id blocked with 400."""
    res = client.get("/api/v1/verify/../etc/passwd/manifest")
    assert res.status_code == 400
    assert "Invalid or unsafe run_id" in res.get_json()["error"]


def test_get_verified_run_manifest_not_found(client):
    """Lines 256-258: non-existent manifest returns 404."""
    res = client.get("/api/v1/verify/ghost_run_no_manifest/manifest")
    assert res.status_code == 404
    assert "not found" in res.get_json()["error"]


def test_get_verified_run_manifest_success(client, console_jail):
    """Lines 260-263: existing manifest returns 200 with manifest contents."""
    run_id = "manifest_ok"
    run_dir = console_jail["runs"] / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest = {"compliance_status": "pass", "run_id": run_id}
    (run_dir / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    res = client.get(f"/api/v1/verify/{run_id}/manifest")
    assert res.status_code == 200
    assert res.get_json()["run_id"] == run_id


def test_get_verified_run_manifest_corrupt_file(client, console_jail):
    """Corrupt manifest JSON returns 500."""
    run_id = "manifest_corrupt"
    run_dir = console_jail["runs"] / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run_manifest.json").write_text("not json {{", encoding="utf-8")

    res = client.get(f"/api/v1/verify/{run_id}/manifest")
    assert res.status_code == 500
    assert "Failed to load manifest" in res.get_json()["error"]


def test_extract_computed_run_outcome_provider_events():
    from eval_runner.services.certification import CertificationService

    assert CertificationService.extract_computed_run_outcome(
        events=[{"event": "evaluation_result", "data": {"status": "PASS", "score": 1.0}}]
    ) == ("pass", 1.0)


def test_public_verify_run_unsafe_paths(client):
    res_dot = client.get("/api/v1/verify/..run")
    assert res_dot.status_code == 400
    assert "Invalid or unsafe run_id" in res_dot.get_json()["error"]


def test_public_verify_run_manifest_not_found(client, console_jail):
    run_id = "trace_only_no_cert"
    run_dir = console_jail["runs"] / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.jsonl").write_text("{}\n", encoding="utf-8")
    res = client.get(f"/api/v1/verify/{run_id}")
    assert res.status_code == 404


def test_public_verify_run_provisional_and_package_empty_line(client, console_jail):
    from eval_runner.run_lifecycle import RunLifecycleState

    run_id = "provisional_run"
    run_dir = console_jail["runs"] / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    # Include an empty line to exercise trimmed line check
    (run_dir / "run.jsonl").write_text('{"event": "start"}\n\n{"event": "end"}\n', encoding="utf-8")
    manifest = {
        "compliance_status": "pass",
        "run_id": run_id,
        "provisional": True,
        "execution_mode": "simulated",
        "verification_package": {"pkg": "data"},
    }
    (run_dir / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    with (
        patch("eval_runner.verifier.TraceVerifier.verify_trace_bytes", return_value=True),
        patch(
            "eval_runner.verifier.VerificationAuthority.verify_package_artifacts",
            return_value={"verified": True},
        ),
        patch(
            "eval_runner.run_lifecycle.get_run_lifecycle_state",
            return_value=RunLifecycleState.SEALED,
        ),
    ):
        res = client.get(f"/api/v1/verify/{run_id}")
        assert res.status_code == 200
        body = res.get_json()
        assert body["verified"] is False
        assert body["terminal_verdict"] == "UNVERIFIED"


@pytest.mark.trust_root("provisioning")
def test_private_key_pem_bytes_production_and_dev_branches():
    from cryptography.hazmat.primitives.asymmetric import ed25519

    from eval_runner.console.routes.trust import _private_key_pem_bytes

    real_key = ed25519.Ed25519PrivateKey.generate()

    with patch("eval_runner.config.is_production", return_value=True):
        # PermissionError in production
        with patch(
            "eval_runner.identity.IdentityService.get_private_key",
            side_effect=PermissionError("no priv"),
        ):
            with pytest.raises(
                ValueError, match="Automatic key provisioning is disabled in production"
            ):
                _private_key_pem_bytes("prod_identity")

        # None key returned in production
        with patch("eval_runner.identity.IdentityService.get_private_key", return_value=None):
            with pytest.raises(
                ValueError, match="Automatic key provisioning is disabled in production"
            ):
                _private_key_pem_bytes("prod_identity")

        # Real key returned in production
        with patch("eval_runner.identity.IdentityService.get_private_key", return_value=real_key):
            pem_prod = _private_key_pem_bytes("valid_prod_identity")
            assert pem_prod.startswith(b"-----BEGIN PRIVATE KEY-----")

    # None key returned in dev
    with patch("eval_runner.config.is_production", return_value=False):
        with patch("eval_runner.identity.IdentityService.get_private_key", return_value=None):
            with pytest.raises(ValueError, match="No signing identity available"):
                _private_key_pem_bytes("dev_identity")

    # Real key generated in dev
    with patch("eval_runner.config.is_production", return_value=False):
        dev_pem = _private_key_pem_bytes("valid_dev_identity")
        assert dev_pem.startswith(b"-----BEGIN PRIVATE KEY-----")


def test_verify_extension_publisher_identity_mismatch(client):
    manifest = {
        "extension_id": "com.acme.fleet",
        "display_name": "Fleet Analytics",
        "version": "1.2.3",
        "api_version": "1.0.0",
        "capabilities": ["routes", "navigation"],
        "required_permissions": [],
        "routes": [{"path": "/fleet", "label": "Fleet"}],
        "nav_group": "extensions",
        "remote_entry": "/static/extensions/fleet.js",
        "sri_hash": "sha3-256-QUJDREVGR0hJSktMTU5PUA==",
        "publisher": "acme_publisher",
        "host_apis": ["runtime.runs.list"],
        "signature": "1234abcd" * 8,
    }
    res = client.post(
        "/api/v1/extensions/verify-publisher",
        json={"manifest": manifest, "identity_id": "impostor_publisher"},
    )
    assert res.status_code == 400
    data = res.get_json()
    assert data["valid"] is False
    assert data["reason"] == "signer-identity-mismatch"


def test_extensions_publish_error_branches(client, console_jail):
    # Non-string entry
    res_non_str = client.post("/api/v1/extensions/publish", json={"entry": 12345})
    assert res_non_str.status_code == 400
    assert "entry must be a configured local ESM path" in res_non_str.get_json()["error"]

    # Entry outside source root
    res_outside = client.post(
        "/api/v1/extensions/publish",
        json={"entry": str(Path("C:/totally/outside/path/entry.js"))},
    )
    assert res_outside.status_code == 400
    assert "outside the configured extension source root" in res_outside.get_json()["error"]

    # ValueError from publish_extension
    valid_entry = console_jail["root"] / "entry.js"
    valid_entry.write_text("export default {};", encoding="utf-8")
    with patch(
        "eval_runner.console.extension_publisher.publish_extension",
        side_effect=ValueError("Publish reject test"),
    ):
        res_err = client.post(
            "/api/v1/extensions/publish",
            json={"entry": str(valid_entry)},
        )
        assert res_err.status_code == 400
        assert "Publish reject test" in res_err.get_json()["error"]


def test_extensions_unpublish_branches(client):
    # Non-string parameters
    res_bad = client.post("/api/v1/extensions/unpublish", json={"extension_id": 123})
    assert res_bad.status_code == 400
    assert "extension_id and extension_version are required" in res_bad.get_json()["error"]

    # Exception from unpublish_extension
    with patch(
        "eval_runner.console.extension_publisher.unpublish_extension",
        side_effect=ValueError("Cannot unpublish active"),
    ):
        res_err = client.post(
            "/api/v1/extensions/unpublish",
            json={"extension_id": "com.test", "extension_version": "1.0.0"},
        )
        assert res_err.status_code == 400
        assert "Cannot unpublish active" in res_err.get_json()["error"]

    # Success
    with patch(
        "eval_runner.console.extension_publisher.unpublish_extension",
        return_value={"unregistered": True},
    ):
        res_ok = client.post(
            "/api/v1/extensions/unpublish",
            json={"extension_id": "com.test", "extension_version": "1.0.0"},
        )
        assert res_ok.status_code == 200
        assert res_ok.get_json()["unregistered"] is True


def test_extensions_verify_branches(client):
    # Missing required parameters
    res_bad = client.post("/api/v1/extensions/verify", json={"extension_id": None})
    assert res_bad.status_code == 400
    assert "extension_id and extension_version are required" in res_bad.get_json()["error"]

    # Valid is False -> 409
    with patch(
        "eval_runner.console.extension_publisher.verify_extension",
        return_value={"valid": False, "reason": "corrupted"},
    ):
        res_conflict = client.post(
            "/api/v1/extensions/verify",
            json={"extension_id": "com.test", "extension_version": "1.0.0"},
        )
        assert res_conflict.status_code == 409
        assert res_conflict.get_json()["valid"] is False

    # Valid is True -> 200
    with patch(
        "eval_runner.console.extension_publisher.verify_extension",
        return_value={"valid": True, "reason": "intact"},
    ):
        res_ok = client.post(
            "/api/v1/extensions/verify",
            json={"extension_id": "com.test", "extension_version": "1.0.0"},
        )
        assert res_ok.status_code == 200
        assert res_ok.get_json()["valid"] is True


def test_extensions_repair_branches(client, console_jail):
    # Missing required parameters
    res_bad = client.post("/api/v1/extensions/repair", json={})
    assert res_bad.status_code == 400
    assert (
        "entry, extension_id, publisher, and extension_version are required"
        in res_bad.get_json()["error"]
    )

    # Entry outside source root
    res_outside = client.post(
        "/api/v1/extensions/repair",
        json={
            "entry": str(Path("C:/outside/entry.js")),
            "extension_id": "com.test",
            "publisher": "pub",
            "extension_version": "1.0.0",
        },
    )
    assert res_outside.status_code == 400
    assert "outside the configured extension source root" in res_outside.get_json()["error"]

    # Error from repair_extension
    valid_entry = console_jail["root"] / "repair_entry.js"
    valid_entry.write_text("export default {};", encoding="utf-8")
    with patch(
        "eval_runner.console.extension_publisher.repair_extension",
        side_effect=ValueError("Repair failed"),
    ):
        res_err = client.post(
            "/api/v1/extensions/repair",
            json={
                "entry": str(valid_entry),
                "extension_id": "com.test",
                "publisher": "pub",
                "extension_version": "1.0.0",
            },
        )
        assert res_err.status_code == 400
        assert "Repair failed" in res_err.get_json()["error"]

    # Success
    with patch(
        "eval_runner.console.extension_publisher.repair_extension",
        return_value={"repaired": True},
    ):
        res_ok = client.post(
            "/api/v1/extensions/repair",
            json={
                "entry": str(valid_entry),
                "extension_id": "com.test",
                "publisher": "pub",
                "extension_version": "1.0.0",
            },
        )
        assert res_ok.status_code == 200
        assert res_ok.get_json()["repaired"] is True


def test_extensions_activate_and_rollback_error_branches(client):
    # Activate missing parameters
    res_act_bad = client.post("/api/v1/extensions/activate", json={})
    assert res_act_bad.status_code == 400
    assert "extension_id and extension_version are required" in res_act_bad.get_json()["error"]

    # Activate exception
    with patch(
        "eval_runner.console.extension_publisher.activate_extension",
        side_effect=ValueError("Activation error"),
    ):
        res_act_err = client.post(
            "/api/v1/extensions/activate",
            json={"extension_id": "com.test", "extension_version": "1.0.0"},
        )
        assert res_act_err.status_code == 400
        assert "Activation error" in res_act_err.get_json()["error"]

    # Rollback missing parameters
    res_rb_bad = client.post("/api/v1/extensions/rollback", json={})
    assert res_rb_bad.status_code == 400
    assert "extension_id and extension_version are required" in res_rb_bad.get_json()["error"]

    # Rollback exception
    with patch(
        "eval_runner.console.extension_publisher.rollback_extension",
        side_effect=ValueError("Rollback error"),
    ):
        res_rb_err = client.post(
            "/api/v1/extensions/rollback",
            json={"extension_id": "com.test", "extension_version": "1.0.0"},
        )
        assert res_rb_err.status_code == 400
        assert "Rollback error" in res_rb_err.get_json()["error"]


def test_extensions_active_endpoint_branches(client):
    # Query with extension_id not found -> 404
    with patch("eval_runner.console.extension_publisher.get_active_release", return_value=None):
        res_nf = client.get("/api/v1/extensions/active?extension_id=ghost")
        assert res_nf.status_code == 404
        assert res_nf.get_json()["status"] == "not_found"

    # Query with extension_id found -> 200
    with patch(
        "eval_runner.console.extension_publisher.get_active_release",
        return_value={"version": "1.0.0", "active": True},
    ):
        res_found = client.get("/api/v1/extensions/active?extension_id=com.test")
        assert res_found.status_code == 200
        assert res_found.get_json()["version"] == "1.0.0"

    # Query without extension_id -> 200 list
    with patch("eval_runner.console.extension_publisher.list_active_releases", return_value=[]):
        res_list = client.get("/api/v1/extensions/active")
        assert res_list.status_code == 200
        assert res_list.get_json() == []
