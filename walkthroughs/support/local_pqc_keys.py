"""Explicit provisioning of disposable local tutorial keys before execution."""

import os
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey


def provision(work):
    work = Path(work)
    private = work / "private" / "pqc" / "private_key.pem"
    public = work / "verifier-trust" / "pqc" / "public_key.pem"
    key = MLDSA65PrivateKey.generate()
    private.parent.mkdir(parents=True, exist_ok=True)
    public.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation and restrictive POSIX mode; Windows inherits directory ACLs.
    with os.fdopen(os.open(private, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
        stream.write(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    with public.open("xb") as stream:
        stream.write(
            key.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
        )
    return private, public
