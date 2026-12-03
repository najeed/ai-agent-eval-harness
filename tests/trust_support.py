"""Synthetic key material and shared-root protection for test fixtures only."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa

BASELINE_IDENTITIES = (
    "system_id",
    "eval_kernel",
    "authoritative_evaluator",
    "test_signer",
    "eval_runner.runner.EvaluationKernel",
    "dev_publisher",
    "contract_test_signer",
    "fp_contract_signer",
    "schema_contract_signer",
    "test_evaluator",
    "test-identity",
    "chaos_verifier",
    "strict_mode_test_id",
    "pqc_test_signing_id",
    "pqc_disabled_fallback_id",
)
STATE_AUTHORITY_SECRET = b"test_state_authority_secret_key_32_bytes_long!!"


@dataclass(frozen=True)
class KeyMaterial:
    private_pem: bytes
    public_pem: bytes

    def private_key(self):
        # Return a fresh object so test doubles cannot retain mutable state.
        return serialization.load_pem_private_key(self.private_pem, password=None)


class TestKeyMaterial:
    """Lazy cache, owned by one pytest worker session; roles never alias keys."""

    __test__ = False

    def __init__(self):
        self._keys = {}

    def __call__(self, role: str, algorithm: str = "ed25519") -> KeyMaterial:
        cache_key = (role, algorithm)
        if cache_key not in self._keys:
            if algorithm == "ed25519":
                key = ed25519.Ed25519PrivateKey.generate()
            elif algorithm == "rsa2048":
                key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            elif algorithm == "p256":
                key = ec.generate_private_key(ec.SECP256R1())
            else:
                raise ValueError(f"Unknown test key algorithm: {algorithm}")
            self._keys[cache_key] = KeyMaterial(
                key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                ),
                key.public_key().public_bytes(
                    serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
                ),
            )
        return self._keys[cache_key]


def seed_trust_root(
    root,
    material,
    identities=BASELINE_IDENTITIES,
    *,
    fallback=True,
    state_secret=STATE_AUTHORITY_SECRET,
    public_only=False,
):
    root.mkdir(parents=True, exist_ok=True)
    for identity in identities:
        pair = material(identity)
        directory = root / identity
        directory.mkdir(parents=True, exist_ok=True)
        if not public_only:
            (directory / "private_key.pem").write_bytes(pair.private_pem)
        (directory / "public_key.pem").write_bytes(pair.public_pem)
    if fallback and not public_only and "system_id" in identities:
        (root / "system_id.pem").write_bytes(material("system_id").private_pem)
    if state_secret is not None and not public_only:
        (root / "state_authority.key").write_bytes(state_secret)
    return root


def snapshot(root):
    """Include empty directories, filenames, and file contents; never log secrets."""
    return {
        path.relative_to(root).as_posix(): None if path.is_dir() else path.read_bytes()
        for path in root.rglob("*")
    }


class SharedTrustGuard:
    """Reject audited Python writes and detect other changes after all teardowns."""

    def __init__(self):
        self.root = None
        self.violations = []
        self._protected = {}
        sys.addaudithook(self._audit)

    def _audit(self, event, args):
        if self.root is None and not self._protected:
            return
        if event == "open":
            if not args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
                return
            paths = args[:1]
        elif event in {"shutil.copyfile", "_winapi.CopyFile2"}:
            # Windows copy2 can return before a Python open/copyfile event.
            paths = args[1:2]
        elif event in {"os.rename", "os.link", "os.symlink"}:
            paths = args[:2]
        elif event in {"os.remove", "os.rmdir", "os.mkdir", "os.chmod", "os.utime", "os.truncate"}:
            paths = args[:1]
        else:
            return
        for path in paths:
            if not isinstance(path, (str, bytes, os.PathLike)):
                continue
            target = os.path.normcase(os.path.abspath(os.fsdecode(path)))
            roots = (*self._protected, self.root) if self.root else self._protected
            for root in roots:
                if target == root or target.startswith(root + os.sep):
                    self.violations.append(event)
                    raise AssertionError(
                        f"Shared test trust root is immutable ({event}); use private mode"
                    )

    def protect(self, root):
        """Keep the original baseline protected between tests and in higher scopes."""
        key = os.path.normcase(os.path.abspath(root))
        assert key not in self._protected, "Trust profile is already protected"
        self._protected[key] = snapshot(root)

    def release(self, root):
        # Unregister even on failure so pytest can clean up its session directory.
        key = os.path.normcase(os.path.abspath(root))
        expected = self._protected.pop(key)
        assert snapshot(root) == expected, "Shared test trust root changed"

    def start(self, root):
        assert self.root is None, "A shared trust check is already active"
        assert not self.violations, "A shared test trust root write was attempted during setup"
        key = os.path.normcase(os.path.abspath(root))
        current = snapshot(root)
        self.before = self._protected.get(key, current)
        assert current == self.before, "Shared test trust root changed before test setup"
        self.root = key

    def finish(self):
        root, self.root = self.root, None
        violations, self.violations = self.violations, []
        if root is not None:
            assert snapshot(Path(root)) == self.before, "Shared test trust root changed"
        assert not violations, "A shared test trust root write was attempted"


SHARED_TRUST_GUARD = SharedTrustGuard()
