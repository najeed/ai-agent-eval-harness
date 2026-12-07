"""Real local crypto and explicit synthetic calibration fixtures; no remote-provider mocks."""

import base64
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey

from walkthroughs.support.pqc_profile import (
    PQCPolicyError,
    detached,
    key_id,
    verify_detached,
    verify_native_certificate,
)

GUIDE = Path(__file__).resolve().parents[1]


def proof_for(key, payload):
    raw_key = key.public_key().public_bytes_raw()
    signature = key.sign(hashlib.shake_256(payload).digest(32))
    return detached(payload, base64.b64encode(signature).decode(), raw_key), raw_key


def test_real_mldsa_verification_tampering_substitution_and_downgrade():
    payload = b'{"fixture":"actual local ML-DSA test, not a CycleCore response"}'
    proof, public = proof_for(MLDSA65PrivateKey.generate(), payload)
    trust = {key_id(public): public}
    assert verify_detached(payload, proof, trust)["verified"] is True
    for changed_payload, changed_proof, changed_trust in [
        (payload + b"x", proof, trust),
        (payload, None, trust),
        (payload, proof, {}),
    ]:
        with pytest.raises(PQCPolicyError):
            verify_detached(changed_payload, changed_proof, changed_trust)
    attacker = MLDSA65PrivateKey.generate().public_key().public_bytes_raw()
    with pytest.raises(PQCPolicyError, match="Independent ML-DSA"):
        verify_detached(payload, dict(proof, key_id=key_id(attacker)), {key_id(attacker): attacker})


def test_authorized_historical_anchor_survives_rotation_but_removed_anchor_fails():
    old_proof, old_public = proof_for(MLDSA65PrivateKey.generate(), b"old evidence")
    new_proof, new_public = proof_for(MLDSA65PrivateKey.generate(), b"new evidence")
    history = {key_id(old_public): old_public, key_id(new_public): new_public}
    assert verify_detached(b"old evidence", old_proof, history)["verified"]
    assert verify_detached(b"new evidence", new_proof, history)["verified"]
    with pytest.raises(PQCPolicyError, match="Untrusted or retired"):
        verify_detached(b"old evidence", old_proof, {key_id(new_public): new_public})


def test_native_certificate_pqc_bytes_checked_and_removal_rejected():
    from agentv_runtime.signatures import certificate_payload_bytes

    key = MLDSA65PrivateKey.generate()
    manifest = {"run_id": "synthetic-native-signature-unit-test"}
    proof, public = proof_for(key, certificate_payload_bytes(manifest))
    manifest["provenance_chain"] = [{"algorithm": "ML-DSA-65", "signature": proof["signature"]}]
    assert verify_native_certificate(manifest, public)["verified"]
    with pytest.raises(PQCPolicyError, match="Downgrade rejected"):
        verify_native_certificate(dict(manifest, provenance_chain=[]), public)
    with pytest.raises(PQCPolicyError, match="Independent ML-DSA"):
        verify_native_certificate(dict(manifest, run_id="altered"), public)


def calibration_fixture(folder):
    samples = []
    for identifier, split, score in [
        ("a", "selection", 0.9),
        ("b", "selection", 0.1),
        ("c", "validation", 0.4),
        ("d", "validation", 0.6),
    ]:
        trace = folder / (identifier + ".jsonl")
        trace.write_text(
            json.dumps({"event": "evaluation", "task_id": identifier, "value": score}) + "\n",
            encoding="utf-8",
        )
        source = folder / (identifier + "-source.jsonl")
        source.write_text(
            json.dumps({"fixture": "synthetic unit-test source, not a Runtime result"}),
            encoding="utf-8",
        )
        samples.append(
            {
                "id": identifier,
                "split": split,
                "run_id": "fixture-" + identifier,
                "score": score,
                "trace": str(trace),
                "trace_sha256": hashlib.sha256(trace.read_bytes()).hexdigest(),
                "source_trace": str(source),
                "source_trace_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            }
        )
    output = folder / "judges.json"
    output.write_text(json.dumps({"llm_evaluations": samples, "fixture": True}), encoding="utf-8")
    return output


def invoke(*args, expected=0):
    env = {**os.environ, "PYTHON_DOTENV_DISABLED": "1", "PYTHONUTF8": "1"}
    timeout_s = float(os.getenv("AGENTV_ACCEPTANCE_TIMEOUT", "180.0"))
    result = subprocess.run(
        [sys.executable, str(GUIDE / "calibration.py"), *map(str, args)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=timeout_s,
    )
    assert result.returncode == expected, result.stdout + result.stderr
    return result


def prepare_review(folder):
    source = calibration_fixture(folder)
    draft = folder / "draft.json"
    invoke("prepare", "--source", source, "--output", draft)
    decisions = folder / "decisions.json"
    decisions.write_text(
        json.dumps(
            {
                identifier: {
                    "label": label,
                    "reason": "Explicit synthetic integrity-test annotation",
                }
                for identifier, label in [("a", 1), ("b", 0), ("c", 1), ("d", 0)]
            }
        ),
        encoding="utf-8",
    )
    reviewed = folder / "reviewed.json"
    invoke(
        "review",
        "--input",
        draft,
        "--decisions",
        decisions,
        "--reviewer",
        "automated-integrity-test",
        "--review-kind",
        "automation-test",
        "--output",
        reviewed,
    )
    return source, draft, reviewed


def test_unreviewed_and_automated_labels_cannot_masquerade_as_human_review(tmp_path):
    _, draft, reviewed = prepare_review(tmp_path)
    result = invoke(
        "evaluate", "--input", draft, "--output", tmp_path / "unreviewed-result.json", expected=1
    )
    assert "explicit completed label review" in result.stderr
    result = invoke(
        "evaluate", "--input", reviewed, "--output", tmp_path / "human-result.json", expected=1
    )
    assert "not human-reviewed" in result.stderr
    assert not (tmp_path / "human-result.json").exists()


def test_held_out_data_does_not_select_threshold(tmp_path):
    _, _, reviewed = prepare_review(tmp_path)
    output = tmp_path / "result.json"
    invoke("evaluate", "--input", reviewed, "--allow-test-review", "--output", output)
    result = json.loads(output.read_text(encoding="utf-8"))
    assert result["selection"]["threshold"] == 0.9
    assert result["selection"]["f1"] == 1
    assert result["validation"]["f1"] == 0
    assert result["scope"] == "automation-test"


@pytest.mark.parametrize("change", ["score", "split", "trace", "source_trace"])
def test_review_cannot_change_observed_evaluation_or_source_bytes(tmp_path, change):
    _, _, reviewed = prepare_review(tmp_path)
    data = json.loads(reviewed.read_text(encoding="utf-8"))
    if change in {"score", "split"}:
        data["samples"][0][change] = 0.5 if change == "score" else "validation"
        reviewed.write_text(json.dumps(data), encoding="utf-8")
    else:
        Path(data["samples"][0][change]).write_text("tampered")
    result = invoke(
        "evaluate",
        "--input",
        reviewed,
        "--allow-test-review",
        "--output",
        tmp_path / "bad.json",
        expected=1,
    )
    assert "changed" in result.stderr or "bound" in result.stderr or "immutable" in result.stderr
