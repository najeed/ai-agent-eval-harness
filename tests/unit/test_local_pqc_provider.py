"""Real local provider tests through the same Runtime entry points as CycleCore."""

import base64

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, mldsa

from eval_runner import config
from eval_runner.identity import IdentityService
from eval_runner.reference.local_pqc import LocalPQCClient
from eval_runner.reference.signing import PQCSigningBackend


def keys(directory):
    directory.mkdir()
    key = mldsa.MLDSA65PrivateKey.generate()
    private, public = directory / "private.pem", directory / "public.pem"
    private.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    public.write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )
    return private, public


@pytest.fixture
def local(tmp_path, monkeypatch):
    private, public = keys(tmp_path / "signer")
    monkeypatch.setattr(config, "PQC_ENABLED", True)
    monkeypatch.setattr(config, "PQC_STRICT_MODE", True)
    monkeypatch.setattr(config, "PQC_PROVIDER", "local")
    monkeypatch.setattr(config, "PQC_PRIVATE_KEY_PATH", str(private))
    monkeypatch.setattr(config, "PQC_PUBLIC_KEY_PATH", str(public))
    monkeypatch.setattr(config, "CYCLECORE_API_KEY", "")
    monkeypatch.setattr(IdentityService, "_pqc_client", None)
    monkeypatch.setattr(IdentityService, "_pqc_client_config", None)
    return private, public


def test_native_backend_real_signatures_and_tamper_rejection(local):
    backend = PQCSigningBackend()
    assert backend.can_sign()
    signature = backend.sign_payload(b"actual evidence")
    assert len(base64.b64decode(signature)) == 3309
    assert backend.verify_signature(b"actual evidence", signature)
    assert not backend.verify_signature(b"changed evidence", signature)
    assert not backend.verify_signature(b"actual evidence", "not-base64")


def test_public_only_verification_survives_private_key_removal(local, monkeypatch):
    backend = PQCSigningBackend()
    signature = backend.sign_payload(b"history")
    local[0].unlink()
    monkeypatch.setattr(config, "PQC_PRIVATE_KEY_PATH", "")
    assert not backend.can_sign()
    assert backend.verify_signature(b"history", signature)
    with pytest.raises(ValueError, match="PRIVATE_KEY"):
        backend.sign_payload(b"new evidence")


def test_explicit_trust_rejects_substitution_and_rotation_reloads(local, tmp_path, monkeypatch):
    backend = PQCSigningBackend()
    signature = backend.sign_payload(b"evidence")
    old = IdentityService.get_pqc_client()
    private, public = keys(tmp_path / "replacement")
    new = LocalPQCClient(public_key_path=public, private_key_path=private)
    replacement = base64.b64encode(new.public_key.public_bytes_raw()).decode()
    assert not old.verify(b"digest", b"signature", public_key=replacement).valid
    monkeypatch.setattr(config, "PQC_PRIVATE_KEY_PATH", str(private))
    monkeypatch.setattr(config, "PQC_PUBLIC_KEY_PATH", str(public))
    assert IdentityService.get_pqc_client() is not old
    assert not backend.verify_signature(b"evidence", signature)
    assert backend.verify_signature(b"new", backend.sign_payload(b"new"))


def test_mismatched_signing_key_fails(local, tmp_path, monkeypatch):
    private, _ = keys(tmp_path / "other")
    monkeypatch.setattr(config, "PQC_PRIVATE_KEY_PATH", str(private))
    with pytest.raises(ValueError, match="does not match"):
        PQCSigningBackend().sign_payload(b"evidence")


def test_missing_public_key_does_not_generate_or_fallback(local, monkeypatch):
    monkeypatch.setattr(config, "PQC_PUBLIC_KEY_PATH", "")
    with pytest.raises(ValueError, match="PUBLIC_KEY"):
        IdentityService.get_pqc_client()


def test_wrong_algorithm_is_rejected(local):
    local[1].write_bytes(
        ed25519.Ed25519PrivateKey.generate()
        .public_key()
        .public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )
    with pytest.raises(ValueError, match="ML-DSA-65"):
        IdentityService.get_pqc_client()


def test_disabled_provider_never_initializes(local, monkeypatch):
    monkeypatch.setattr(config, "PQC_ENABLED", False)
    assert IdentityService.get_pqc_client() is None
    assert not PQCSigningBackend().can_sign()
