"""Local ML-DSA-65 provider for the Runtime's digest signing interface.

Keys must be provisioned explicitly. Verification uses only the configured external
public key; neither certificates nor signing responses supply trust anchors.
This software provider makes no hardware isolation or FIPS validation claim.
"""

import base64
from pathlib import Path
from types import SimpleNamespace

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import mldsa


class LocalPQCClient:
    def __init__(self, *, public_key_path, private_key_path=None):
        if not public_key_path:
            raise ValueError("Local PQC requires PQC_PUBLIC_KEY_PATH")
        self.public_key = serialization.load_pem_public_key(Path(public_key_path).read_bytes())
        if not isinstance(self.public_key, mldsa.MLDSA65PublicKey):
            raise ValueError("Local PQC requires an ML-DSA-65 public key")
        self.private_key_path = Path(private_key_path) if private_key_path else None

    def can_sign(self):
        return self.private_key_path is not None and self.private_key_path.is_file()

    def sign_digest(self, digest: bytes, identity_id=None):
        if not self.can_sign():
            raise ValueError("Local PQC signing requires PQC_PRIVATE_KEY_PATH")
        key = serialization.load_pem_private_key(self.private_key_path.read_bytes(), password=None)
        if not isinstance(key, mldsa.MLDSA65PrivateKey):
            raise ValueError("Local PQC requires an ML-DSA-65 private key")
        if key.public_key().public_bytes_raw() != self.public_key.public_bytes_raw():
            raise ValueError("Local PQC private key does not match the pinned public key")
        return base64.b64encode(key.sign(digest)).decode("ascii")

    def verify_digest(self, signature, digest: bytes, identity_id=None):
        try:
            raw = (
                base64.b64decode(signature, validate=True)
                if isinstance(signature, str)
                else signature
            )
            self.public_key.verify(raw, digest)
            return True
        except (InvalidSignature, ValueError, TypeError):
            return False

    def sign(self, digest: bytes):
        return SimpleNamespace(signature=self.sign_digest(digest))

    def verify(self, digest: bytes, signature: bytes, *, public_key=None):
        # Preserve the SDK-shaped API for common provider acceptance exercises.
        # An explicit key can only confirm the configured anchor, never replace it.
        if public_key is not None:
            supplied = base64.b64decode(public_key, validate=True)
            if supplied != self.public_key.public_bytes_raw():
                return SimpleNamespace(valid=False)
        return SimpleNamespace(valid=self.verify_digest(signature, digest))

    def close(self):
        pass
