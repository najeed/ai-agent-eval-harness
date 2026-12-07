"""Explicit external verification policy: real Runtime evidence plus independent ML-DSA.

This walkthrough composition is not a native Runtime PQC-required CLI flag.
It never trusts a public key supplied by the signed artifact.
"""

import base64
import hashlib
import json
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import mldsa


class PQCPolicyError(ValueError):
    pass


def public_bytes(text):
    if text.lstrip().startswith("-----BEGIN"):
        key = serialization.load_pem_public_key(text.encode())
        if not isinstance(key, mldsa.MLDSA65PublicKey):
            raise PQCPolicyError("Trusted key is not ML-DSA-65")
        return key.public_bytes_raw()
    return base64.b64decode(text.strip(), validate=True)


def key_id(raw_public_key):
    return "sha256:" + hashlib.sha256(raw_public_key).hexdigest()


def detached(payload, signature, trusted_public_key):
    return {
        "format": "aethelgard-pqc-proof-v1",
        "payload_sha256": hashlib.sha256(payload).hexdigest(),
        "key_id": key_id(trusted_public_key),
        "signature": signature,
    }


def verify_detached(payload, proof, trusted_keys):
    if not isinstance(proof, dict):
        raise PQCPolicyError("Downgrade rejected: a PQC proof is required")
    if (
        set(proof) != {"format", "payload_sha256", "key_id", "signature"}
        or proof["format"] != "aethelgard-pqc-proof-v1"
    ):
        raise PQCPolicyError("Malformed detached PQC proof")
    trusted = trusted_keys.get(proof["key_id"])
    if trusted is None or key_id(trusted) != proof["key_id"]:
        raise PQCPolicyError("Untrusted or retired PQC key")
    if hashlib.sha256(payload).hexdigest() != proof["payload_sha256"]:
        raise PQCPolicyError("PQC payload binding mismatch")
    signature = base64.b64decode(proof["signature"], validate=True)
    key = mldsa.MLDSA65PublicKey.from_public_bytes(trusted)
    # Runtime PQCSigningBackend signs this exact SHAKE-256 digest, not the raw file.
    digest = hashlib.shake_256(payload).digest(32)
    try:
        key.verify(signature, digest)
    except (InvalidSignature, ValueError) as error:
        raise PQCPolicyError("Independent ML-DSA-65 verification failed") from error
    return {
        "verified": True,
        "algorithm": "ML-DSA-65",
        "key_id": proof["key_id"],
        "provider_claims_used_as_proof": False,
    }


def verify_native_certificate(manifest, trusted_public_key):
    """Check the actual native certificate's PQC signature with an external pinned key."""
    from agentv_runtime.signatures import certificate_payload_bytes

    entries = [
        entry
        for entry in manifest.get("provenance_chain", [])
        if entry.get("algorithm") == "ML-DSA-65"
    ]
    if len(entries) != 1:
        raise PQCPolicyError(
            "Downgrade rejected: exactly one native certificate PQC signature required"
        )
    payload = certificate_payload_bytes(manifest)
    proof = detached(payload, entries[0]["signature"], trusted_public_key)
    return verify_detached(payload, proof, {key_id(trusted_public_key): trusted_public_key})


def verify_hybrid(bundle, classical_trust, proof, pqc_trust):
    from eval_runner import config
    from eval_runner.verifier import VerificationAuthority

    bundle = Path(bundle)
    raw_manifest = (bundle / "manifest.json").read_bytes()
    manifest = json.loads(raw_manifest)
    config.TRUST_ROOT = Path(classical_trust).resolve()
    classical = VerificationAuthority.verify_package(
        manifest["verification_package"],
        raw_trace_bytes=(bundle / "run.jsonl").read_bytes(),
        canonical_manifest=manifest["execution_manifest"],
        scenario_data=manifest["scenario_data"],
        trust_root=config.TRUST_ROOT,
    )
    if not classical.get("verified") or classical.get("status") != "CERTIFIED":
        raise PQCPolicyError("Classical Runtime evidence verification failed")
    pqc = verify_detached(raw_manifest, proof, pqc_trust)
    return {
        "verified": True,
        "classical": classical,
        "pqc": pqc,
        "policy": "walkthrough external verifier composition, not a native Runtime policy flag",
    }
