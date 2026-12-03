"""Regressions for fixture isolation, distinct roles, and shared-file protection."""

import os
import shutil
from pathlib import Path

import pytest

from eval_runner import config
from eval_runner.identity import IdentityService
from tests.trust_support import SHARED_TRUST_GUARD, seed_trust_root, snapshot

pytestmark = pytest.mark.trust_root("empty")


def test_empty_mode_has_no_credentials_and_blocks_ordinary_provisioning(isolate_trust_root):
    assert config.TRUST_ROOT == Path(os.environ["TRUST_ROOT"]) == isolate_trust_root
    assert list(isolate_trust_root.iterdir()) == []
    assert not any(
        name.startswith(("CORE_ARTIFACT_SIGNING_PEM", "AES_PUBLIC_KEY_")) for name in os.environ
    )
    assert not {
        "FLIGHT_RECORDER_KEY_PATH",
        "AGENTV_STATE_AUTHORITY_KEY",
        "STATE_AUTHORITY_KEY",
    }.intersection(os.environ)
    with pytest.raises(pytest.fail.Exception, match="Unexpected provisioning"):
        IdentityService.get_private_key("ordinary-non-certification-identity")


def test_cached_roles_remain_distinct_and_algorithms_are_preserved(test_key_material):
    trusted = test_key_material("fixture-trusted")
    assert trusted is test_key_material("fixture-trusted")
    attacker = test_key_material("fixture-attacker")
    assert trusted.public_pem != attacker.public_pem
    assert trusted.public_pem != test_key_material("fixture-trusted", "rsa2048").public_pem
    assert test_key_material("fixture-trusted", "p256").private_key().curve.name == "secp256r1"


def test_private_mutation_does_not_change_cached_material(tmp_path, test_key_material):
    first = seed_trust_root(tmp_path / "first", test_key_material, ("fixture-trusted",))
    second = seed_trust_root(tmp_path / "second", test_key_material, ("fixture-trusted",))
    before = snapshot(second)
    (first / "fixture-trusted" / "public_key.pem").write_bytes(b"corrupt")
    assert snapshot(second) == before


def test_public_only_profile_contains_no_private_fallback(isolated_test_trust_root):
    root = isolated_test_trust_root(("system_id",), public_only=True)
    assert sorted(
        path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()
    ) == ["system_id/public_key.pem"]


def test_requested_private_profiles_do_not_accumulate_trust(isolated_test_trust_root):
    first = isolated_test_trust_root(("trusted",))
    second = isolated_test_trust_root(("attacker",), state_secret=None)
    assert first != second
    assert not (second / "trusted").exists()
    assert config.TRUST_ROOT == Path(os.environ["TRUST_ROOT"]) == second


def test_session_profile_is_protected_between_reader_tests(tmp_path, test_key_material):
    root = seed_trust_root(tmp_path / "protected", test_key_material, ("guard-signer",))
    key = root / "guard-signer" / "private_key.pem"
    SHARED_TRUST_GUARD.protect(root)
    try:
        with pytest.raises(AssertionError, match="immutable"):
            key.write_bytes(key.read_bytes())
        with pytest.raises(AssertionError, match="write was attempted"):
            SHARED_TRUST_GUARD.finish()
    finally:
        SHARED_TRUST_GUARD.release(root)


def test_reader_setup_rejects_poisoned_original_baseline(tmp_path, test_key_material):
    root = seed_trust_root(tmp_path / "poisoned", test_key_material, ("guard-signer",))
    key = root / "guard-signer" / "private_key.pem"
    # Model a native writer or a handle opened before the profile was protected.
    with key.open("r+b") as handle:
        SHARED_TRUST_GUARD.protect(root)
        try:
            handle.write(b"corrupt")
            handle.flush()
            with pytest.raises(AssertionError, match="changed before test setup"):
                SHARED_TRUST_GUARD.start(root)
        finally:
            with pytest.raises(AssertionError, match="trust root changed"):
                SHARED_TRUST_GUARD.release(root)


@pytest.mark.parametrize("operation", ["overwrite", "unlink", "rename", "mkdir", "chmod", "copy2"])
def test_shared_guard_rejects_even_caught_write_attempts(tmp_path, operation, test_key_material):
    root = seed_trust_root(tmp_path / "guarded", test_key_material, ("guard-signer",))
    key = root / "guard-signer" / "private_key.pem"
    before = snapshot(root)
    SHARED_TRUST_GUARD.start(root)
    try:
        with pytest.raises(AssertionError, match="immutable"):
            if operation == "overwrite":
                key.write_bytes(key.read_bytes())
            elif operation == "unlink":
                key.unlink()
            elif operation == "rename":
                key.rename(root / "renamed.pem")
            elif operation == "mkdir":
                (root / "unexpected").mkdir()
            elif operation == "chmod":
                key.chmod(0o600)
            else:
                shutil.copy2(root / "guard-signer" / "public_key.pem", key)
    finally:
        with pytest.raises(AssertionError, match="write was attempted"):
            SHARED_TRUST_GUARD.finish()
    assert snapshot(root) == before


@pytest.mark.trust_root("shared")
def test_shared_mode_binds_the_baseline(isolate_trust_root, shared_test_trust_root):
    assert isolate_trust_root == shared_test_trust_root == config.TRUST_ROOT
    assert len(list(shared_test_trust_root.rglob("*.pem"))) == 31
    assert IdentityService.get_private_key("system_id") is not None
    assert IdentityService.get_public_key("eval_kernel") is not None


@pytest.mark.trust_root("provisioning")
def test_provisioning_mode_preserves_real_generation(isolate_trust_root):
    IdentityService.get_private_key("new-test-identity")
    assert len(list(isolate_trust_root.rglob("*.pem"))) == 2
