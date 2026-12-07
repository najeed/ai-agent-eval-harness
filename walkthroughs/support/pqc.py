"""Exercise an explicitly selected local or optional CycleCore Runtime PQC provider."""

import argparse
import base64
import hashlib
import importlib.metadata
import json
import os
import platform
import statistics
import sys
from pathlib import Path
from time import perf_counter_ns


def measured(function, *args, **kwargs):
    start = perf_counter_ns()
    value = function(*args, **kwargs)
    return value, (perf_counter_ns() - start) / 1_000_000


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--payload", type=Path, required=True)
    parser.add_argument("--provider", choices=("local", "cyclecore"), default="local")
    parser.add_argument(
        "--trusted-public-key",
        type=Path,
        required=True,
        help="Previously pinned public key; never copied from this response",
    )
    parser.add_argument(
        "--enable-third-party",
        action="store_true",
        help="Allow digest transmission to the configured CycleCore service",
    )
    parser.add_argument("--samples", type=int, default=5)
    parser.add_argument("--historical-payload", type=Path)
    parser.add_argument("--historical-proof", type=Path)
    parser.add_argument("--historical-public-key", type=Path)
    args = parser.parse_args()
    if args.provider == "cyclecore" and not args.enable_third_party:
        parser.error(
            "CycleCore is an optional third-party provider (3PP); "
            "explicit --enable-third-party is required"
        )
    if args.provider == "cyclecore" and not os.environ.get("CYCLECORE_API_KEY"):
        parser.error("CYCLECORE_API_KEY is required; no PQC execution was performed")
    if not 1 <= args.samples <= 100:
        parser.error("--samples must be between 1 and 100")
    historical = (args.historical_payload, args.historical_proof, args.historical_public_key)
    if any(historical) and not all(historical):
        parser.error("Historical verification requires all three historical artifact/key paths")
    trusted_key = args.trusted_public_key.read_text(encoding="utf-8").strip()
    if not trusted_key:
        parser.error("The externally trusted PQC public key is empty")
    from cryptography.hazmat.backends import default_backend
    from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey
    from pqc_profile import (
        PQCPolicyError,
        detached,
        key_id,
        public_bytes,
        verify_detached,
        verify_hybrid,
        verify_native_certificate,
    )

    from eval_runner import config, forensics
    from eval_runner.identity import IdentityService
    from eval_runner.reference.signing import LocalEd25519SigningBackend, PQCSigningBackend
    from eval_runner.verifier import TraceVerifier

    config.PQC_ENABLED = True
    config.PQC_STRICT_MODE = True
    config.PQC_PROVIDER = args.provider
    payload = args.payload.read_bytes()
    trusted_raw = public_bytes(trusted_key)
    provider_public_key = base64.b64encode(trusted_raw).decode()
    backend = PQCSigningBackend()
    client = IdentityService.get_pqc_client()
    if client is None or not backend.can_sign():
        raise RuntimeError("Selected PQC provider cannot sign; no substitute signature")
    try:
        signature, signing_ms = measured(backend.sign_payload, payload)
        if not isinstance(signature, str) or not signature:
            raise RuntimeError("Provider returned no signature")
        signature_bytes = base64.b64decode(signature, validate=True)
        digest = forensics.compute_shake256_digest(payload)
        # The integration's verify_digest does not forward an explicit public key.
        # Use the real SDK verification API for the separately pinned key check.
        verification, verification_ms = measured(
            client.verify, digest, signature_bytes, public_key=provider_public_key
        )
        if verification.valid is not True:
            raise RuntimeError(
                "Selected provider signature failed against the independently trusted key"
            )
        changed = payload + b"\nTAMPERED"
        rejection = client.verify(
            forensics.compute_shake256_digest(changed),
            signature_bytes,
            public_key=provider_public_key,
        )
        if rejection.valid is not False:
            raise RuntimeError("Selected provider accepted modified payload bytes")
        if backend.verify_signature(payload, signature) is not True:
            raise RuntimeError("Runtime PQC backend did not verify its own provider signature")
        if backend.verify_signature(changed, signature) is not False:
            raise RuntimeError("Runtime PQC backend accepted a modified payload")
        trust = {key_id(trusted_raw): trusted_raw}
        proof = detached(payload, signature, trusted_raw)
        Path("pqc-signature.txt").write_text(signature, encoding="utf-8")
        Path("pqc-proof.json").write_text(json.dumps(proof, indent=2), encoding="utf-8")
        # Exact algorithm validation is local and independent of the SDK/server label.
        local_verification = verify_detached(payload, proof, trust)
        native_manifest = json.loads(payload)
        native_verification = verify_native_certificate(native_manifest, trusted_raw)
        downgraded = dict(
            native_manifest,
            provenance_chain=[
                entry
                for entry in native_manifest["provenance_chain"]
                if entry.get("algorithm") != "ML-DSA-65"
            ],
        )
        try:
            verify_native_certificate(downgraded, trusted_raw)
        except PQCPolicyError:
            pass
        else:
            raise RuntimeError("Native certificate profile accepted a removed PQC signature")
        hybrid = verify_hybrid(args.payload.parent, Path.cwd() / "verifier-trust", proof, trust)
        try:
            verify_hybrid(args.payload.parent, Path.cwd() / "verifier-trust", None, trust)
        except PQCPolicyError as error:
            if "Downgrade rejected" not in str(error):
                raise
        else:
            raise RuntimeError("PQC-required verification accepted classical-only evidence")
        attacker = MLDSA65PrivateKey.generate().public_key().public_bytes_raw()
        substituted = dict(proof, key_id=key_id(attacker))
        try:
            verify_detached(payload, substituted, {key_id(attacker): attacker})
        except PQCPolicyError:
            pass
        else:
            raise RuntimeError("Independent verifier accepted a substituted key")
        history = {
            "status": "not_requested",
            "scope": "trust-anchor rotation, never account-wide provider key mutation",
        }
        if all(historical):
            old_payload = args.historical_payload.read_bytes()
            old_proof = json.loads(args.historical_proof.read_text(encoding="utf-8"))
            old_key = public_bytes(args.historical_public_key.read_text(encoding="utf-8"))
            if old_key == trusted_raw:
                raise ValueError("Historical rotation requires a distinct authorized old key")
            historical_registry = {**trust, key_id(old_key): old_key}
            verify_detached(old_payload, old_proof, historical_registry)
            verify_detached(payload, proof, historical_registry)
            try:
                verify_detached(old_payload, old_proof, trust)
            except PQCPolicyError:
                pass
            else:
                raise RuntimeError("Retired historical anchor remained authorized")
            history = {
                "status": "verified",
                "historical_key_id": key_id(old_key),
                "current_key_id": key_id(trusted_raw),
                "old_evidence_verified_with_authorized_history": True,
                "removed_old_anchor_rejected": True,
            }

        classical_dir = Path.cwd() / "private" / "comparison"
        TraceVerifier.generate_key_pair(str(classical_dir))
        classical = LocalEd25519SigningBackend()
        classical_sig, classical_sign_ms = measured(
            classical.sign_payload, payload, classical_dir / "private_key.pem"
        )
        valid, classical_verify_ms = measured(
            classical.verify_signature, payload, classical_sig, classical_dir / "public_key.pem"
        )
        if (
            valid is not True
            or classical.verify_signature(changed, classical_sig, classical_dir / "public_key.pem")
            is not False
        ):
            raise RuntimeError("Classical comparison failed")
        timings = {
            "provider_sign_ms": [],
            "provider_verify_ms": [],
            "independent_verify_ms": [],
            "ed25519_sign_ms": [],
            "ed25519_verify_ms": [],
        }
        for _ in range(args.samples):
            observed_sig, elapsed = measured(backend.sign_payload, payload)
            timings["provider_sign_ms"].append(elapsed)
            observed_proof = detached(payload, observed_sig, trusted_raw)
            observed_bytes = base64.b64decode(observed_sig, validate=True)
            valid_remote, elapsed = measured(
                client.verify, digest, observed_bytes, public_key=provider_public_key
            )
            if valid_remote.valid is not True:
                raise RuntimeError("Provider verification failed during performance measurement")
            timings["provider_verify_ms"].append(elapsed)
            _, elapsed = measured(verify_detached, payload, observed_proof, trust)
            timings["independent_verify_ms"].append(elapsed)
            sig, elapsed = measured(
                classical.sign_payload, payload, classical_dir / "private_key.pem"
            )
            timings["ed25519_sign_ms"].append(elapsed)
            valid_classical, elapsed = measured(
                classical.verify_signature, payload, sig, classical_dir / "public_key.pem"
            )
            if valid_classical is not True:
                raise RuntimeError("Classical measured verification failed")
            timings["ed25519_verify_ms"].append(elapsed)
        aggregate = {
            name: {
                "samples_ms": values,
                "median_ms": statistics.median(values),
                "min_ms": min(values),
                "max_ms": max(values),
            }
            for name, values in timings.items()
        }
        report = {
            "provider": args.provider,
            "optional_third_party": args.provider == "cyclecore",
            "provider_package_version": importlib.metadata.version(
                "cyclecore-pq" if args.provider == "cyclecore" else "cryptography"
            ),
            "independent_crypto_backend": default_backend().openssl_version_text(),
            "provider_source_sha256": hashlib.sha256(
                Path(sys.modules[type(client).__module__].__file__).read_bytes()
            ).hexdigest(),
            "payload_sha256": hashlib.sha256(payload).hexdigest(),
            "trusted_public_key_sha256": hashlib.sha256(trusted_key.encode()).hexdigest(),
            "runtime_algorithm_label": "ML-DSA-65",
            "sdk_sign_description": client.sign.__doc__,
            "algorithm_validation": local_verification,
            "hybrid_verification": hybrid,
            "native_certificate_independent_verification": native_verification,
            "downgrade_rejected": True,
            "substituted_key_rejected": True,
            "historical_rotation": history,
            "independent_key_verification": True,
            "tampering_rejected": True,
            "pqc": {
                "sign_ms": signing_ms,
                "verify_ms": verification_ms,
                "signature_bytes": len(signature_bytes),
            },
            "ed25519": {
                "sign_ms": classical_sign_ms,
                "verify_ms": classical_verify_ms,
                "signature_bytes": len(bytes.fromhex(classical_sig)),
            },
            "measurement": {
                "samples": args.samples,
                "warmup": 1,
                "platform": platform.platform(),
                "python": sys.version,
                "scope": (
                    "provider round-trip latency included"
                    if args.provider == "cyclecore"
                    else "local software signing and verification; no service calls"
                ),
                "latencies": aggregate,
            },
            "not_demonstrated": [
                "native Runtime PQC-only CLI enforcement (external profile used instead)",
                "account-wide provider key rotation (never silently changes remote keys)",
                "FIPS module certification",
            ],
        }
        if args.provider == "cyclecore":
            Path("cyclecore-proof.json").write_text(json.dumps(proof, indent=2), encoding="utf-8")
        Path("pqc-signature.txt").write_text(signature, encoding="utf-8")
        Path("pqc-results.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(json.dumps(report, indent=2))
    finally:
        client.close()


if __name__ == "__main__":
    main()
