"""Unit tests for eval_runner.services.config_revision edge and error-handling branches."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager

import pytest

from eval_runner.services import config_revision as cr

SCOPE = {
    "tenant_id": "t1",
    "workspace_id": "w1",
    "org_id": "o1",
    "active_environment": "dev",
}


def test_service_init_and_accept_validation_errors(tmp_path):
    store = cr.FileConfigurationRevisionStore(tmp_path)
    with pytest.raises(ValueError, match="Select store or storage_root"):
        cr.ConfigurationRevisionService(storage_root=tmp_path, store=store)
    with pytest.raises(TypeError, match="ConfigurationRevisionStore"):
        cr.ConfigurationRevisionService(store="invalid")  # type: ignore[arg-type]

    svc = cr.ConfigurationRevisionService(store=store)
    with pytest.raises(ValueError, match="Target instances"):
        svc.accept_revision(SCOPE, "fp-1", target_instances=[" bad "])
    with pytest.raises(ValueError, match="Target instances"):
        svc.accept_revision(SCOPE, "fp-1", target_instances=["a", "a"])


def test_read_and_list_revisions_corrupt_records():
    bad_record = cr.ConfigurationRevisionRecord(
        revision_id="rev-other",
        target_scope={**SCOPE, "tenant_id": "foreign"},
        desired_fingerprint="fp-1",
    )

    class BadView:
        def get(self, revision_id):
            return bad_record

        def list(self):
            return [bad_record]

    class MissingView:
        def get(self, revision_id):
            return None

    class BadStore:
        @contextmanager
        def transaction(self, scope, *, commit_id=None):
            yield BadView()

        def read_commit(self, scope, commit_id):
            return None

    with pytest.raises(cr.ConfigurationStoreCorrupt, match="Missing referenced"):
        cr.ConfigurationRevisionService._read(MissingView(), SCOPE, "rev-1", pointer=True)
    with pytest.raises(cr.ConfigurationStoreCorrupt, match="Invalid scoped configuration"):
        cr.ConfigurationRevisionService._read(BadView(), SCOPE, "rev-other")

    svc = cr.ConfigurationRevisionService(store=BadStore())  # type: ignore[arg-type]
    with pytest.raises(cr.ConfigurationStoreCorrupt, match="Invalid scoped configuration"):
        svc.list_revisions(SCOPE)


def test_revision_view_guards_and_activation_branches(tmp_path):
    store = cr.FileConfigurationRevisionStore(tmp_path)
    scope = cr.derive_verified_scope(SCOPE)
    with store.transaction(scope) as view:
        assert view.generation == 0
        rec = cr.ConfigurationRevisionRecord(
            revision_id="rev-1",
            target_scope=scope,
            desired_fingerprint="fp-1",
            status=cr.ConfigurationRevisionState.OBSERVED.value,
        )
        view.accept(rec)
        with pytest.raises(cr.ConfigurationStoreConflict, match="Revision already exists"):
            view.accept(rec)

        bad_scope = cr.ConfigurationRevisionRecord(
            revision_id="rev-2",
            target_scope={**scope, "tenant_id": "other"},
            desired_fingerprint="fp-2",
        )
        with pytest.raises(cr.ConfigurationStoreCorrupt, match="Invalid scoped revision binding"):
            view.accept(bad_scope)

        bad_status = cr.ConfigurationRevisionRecord(
            revision_id="rev-3",
            target_scope=scope,
            desired_fingerprint="fp-3",
            status="BOGUS",
        )
        with pytest.raises(cr.ConfigurationStoreCorrupt, match="Invalid revision status"):
            view.accept(bad_status)

        with pytest.raises(cr.ConfigurationStoreConflict, match="Only the desired head"):
            view.activate("not-head")

        rec2 = cr.ConfigurationRevisionRecord(
            revision_id="rev-4",
            target_scope=scope,
            desired_fingerprint="fp-4",
            status=cr.ConfigurationRevisionState.PROVIDER_ACCEPTED.value,
        )
        view.accept(rec2)
        with pytest.raises(cr.ConfigurationStoreCorrupt, match="Activation requires observed"):
            view.activate("rev-4")
        rec2.status = cr.ConfigurationRevisionState.OBSERVED.value
        view.save(rec2)
        view.activate("rev-4")
        # Re-activating the already-active head is an idempotent no-op
        view.dirty = False
        view.activate("rev-4")
        assert view.dirty is False

    with pytest.raises(RuntimeError, match="Configuration transaction is closed"):
        view.get("rev-4")


def test_file_store_blob_load_flush_publish_and_transaction_errors(tmp_path, monkeypatch):
    store = cr.FileConfigurationRevisionStore(tmp_path)
    scope = cr.derive_verified_scope(SCOPE)
    directory = store.scope_directory(scope)

    with pytest.raises(ValueError, match="Invalid blob digest"):
        store._blob(directory, "short")

    blob_dir = directory / "blobs"
    blob_dir.mkdir(parents=True, exist_ok=True)
    missing_digest = "a" * 64
    with pytest.raises(cr.ConfigurationStoreCorrupt, match="Missing referenced"):
        store._blob(directory, missing_digest)

    (blob_dir / f"{missing_digest}.json").write_bytes(b"corrupt")
    with pytest.raises(cr.ConfigurationStoreCorrupt, match="digest mismatch"):
        store._blob(directory, missing_digest)

    # Legacy unimported files in root/<tenant>/<workspace>/...
    legacy_dir = tmp_path.joinpath(*(scope[k] for k in cr.REQUIRED_SCOPE_KEYS))
    legacy_dir.mkdir(parents=True, exist_ok=True)
    (legacy_dir / "rev_1.json").write_text("{}", encoding="utf-8")
    with pytest.raises(cr.ConfigurationStoreCorrupt, match="Legacy evidence"):
        store._load(directory, scope, importing=False)
    (legacy_dir / "rev_1.json").unlink()

    # Corrupt index validation branches
    def write_idx(payload):
        (directory / "index.json").write_text(json.dumps(payload), encoding="utf-8")

    base = store._empty(scope)
    write_idx({**base, "format": 1})
    with pytest.raises(cr.ConfigurationStoreCorrupt):
        store._load(directory, scope)

    write_idx({**base, "generation": -1})
    with pytest.raises(cr.ConfigurationStoreCorrupt):
        store._load(directory, scope)
    (directory / "index.json").unlink()

    # Publish a real record to get valid blobs, then mutate index invariants
    svc = cr.ConfigurationRevisionService(store=store)
    rev1 = svc.accept_revision(SCOPE, "fp-1")
    idx_path = directory / "index.json"
    good_state = json.loads(idx_path.read_text(encoding="utf-8"))

    # Swap desired/mutable digests to trigger partition error
    swapped = json.loads(json.dumps(good_state))
    loc = swapped["records"][rev1.revision_id]
    loc["desired"], loc["mutable"] = loc["mutable"], loc["desired"]
    write_idx(swapped)
    with pytest.raises(cr.ConfigurationStoreCorrupt):
        store._load(directory, scope)

    # Bad sequence / duplicate / pointer / head ordering / commit evidence
    for mut in (
        {"sequences": {}},
        {"sequences": {rev1.revision_id: 0}},
        {"head": "missing"},
        {"commits": {"c1": {"generation": 999, "mutation_digest": "a" * 64}}},
    ):
        bad_state = {**good_state, **mut}
        write_idx(bad_state)
        with pytest.raises(cr.ConfigurationStoreCorrupt):
            store._load(directory, scope)

    # Duplicate sequence values with two records
    rev2 = None
    write_idx(good_state)
    rev2 = svc.accept_revision(SCOPE, "fp-2")
    two_state = json.loads(idx_path.read_text(encoding="utf-8"))
    write_idx({**two_state, "sequences": {rev1.revision_id: 1, rev2.revision_id: 1}})
    with pytest.raises(cr.ConfigurationStoreCorrupt):
        store._load(directory, scope)
    write_idx({**two_state, "head": rev1.revision_id})
    with pytest.raises(cr.ConfigurationStoreCorrupt):
        store._load(directory, scope)
    write_idx(two_state)

    # Invalid record binding (revision_id mismatch) and invalid status in mutable blob
    wrong_id_state = json.loads(json.dumps(two_state))
    wrong_id_state["records"] = {"wrong_id": two_state["records"][rev1.revision_id]}
    wrong_id_state["sequences"] = {"wrong_id": 1}
    wrong_id_state["head"] = "wrong_id"
    write_idx(wrong_id_state)
    with pytest.raises(cr.ConfigurationStoreCorrupt):
        store._load(directory, scope)

    orig_mut = json.loads(
        (blob_dir / f"{two_state['records'][rev1.revision_id]['mutable']}.json").read_text(
            encoding="utf-8"
        )
    )
    orig_mut["status"] = "BAD_STATUS"
    bad_blob_data = cr._encoded(orig_mut)
    bad_digest = hashlib.sha256(bad_blob_data).hexdigest()
    (blob_dir / f"{bad_digest}.json").write_bytes(bad_blob_data)
    bad_rec_state = json.loads(json.dumps(two_state))
    bad_rec_state["records"][rev1.revision_id]["mutable"] = bad_digest
    write_idx(bad_rec_state)
    with pytest.raises(cr.ConfigurationStoreCorrupt):
        store._load(directory, scope)
    write_idx(two_state)

    # Existing immutable blob mismatch on publish (tamper after _load inside transaction)
    des_digest = two_state["records"][rev1.revision_id]["desired"]
    with pytest.raises(cr.ConfigurationStoreCorrupt, match="Existing immutable blob"):
        with store.transaction(scope) as view:
            (blob_dir / f"{des_digest}.json").write_bytes(b"tampered")
            view.dirty = True

    # Restore valid store for _flush_directory, os.replace, and transaction tests
    store2 = cr.FileConfigurationRevisionStore(tmp_path / "s2")
    svc2 = cr.ConfigurationRevisionService(store=store2)
    with monkeypatch.context() as mp:
        mp.setattr(cr.os, "name", "posix")
        mp.setattr(cr.os, "open", lambda *a, **kw: 99)
        mp.setattr(cr.os, "fsync", lambda fd: None)
        mp.setattr(cr.os, "close", lambda fd: None)
        store2._flush_directory(tmp_path)
    svc2.accept_revision(SCOPE, "fp-posix")

    # _publish uncertain errors on os.replace (index.json) and unlink
    orig_replace = cr.os.replace

    def fail_index_replace(src, dst):
        if cr.Path(dst).name == "index.json":
            raise OSError("disk full")
        return orig_replace(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(cr.os, "replace", fail_index_replace)
        with pytest.raises(cr.ConfigurationStoreUncertain):
            svc2.accept_revision(SCOPE, "fp-replace-err")

    orig_unlink = cr.Path.unlink

    def fail_index_tmp_unlink(self, missing_ok=False):
        if self.name.startswith("index-") and self.suffix == ".tmp":
            raise OSError("unlink fail")
        return orig_unlink(self, missing_ok=missing_ok)

    with monkeypatch.context() as mp:
        mp.setattr(cr.Path, "unlink", fail_index_tmp_unlink)
        with pytest.raises(cr.ConfigurationStoreUncertain):
            svc2.accept_revision(SCOPE, "fp-unlink-err")

    # temporary.unlink fails BEFORE published=True -> raises OSError
    # (wrapped by transaction as Unavailable)
    with monkeypatch.context() as mp:
        mp.setattr(cr.os, "replace", fail_index_replace)
        mp.setattr(cr.Path, "unlink", fail_index_tmp_unlink)
        with pytest.raises(cr.ConfigurationStoreUnavailable):
            svc2.accept_revision(SCOPE, "fp-unlink-prepub")

    # Trigger transaction() failing in _load before view is assigned (847->exit)
    write_idx({**two_state, "format": 99})
    with pytest.raises(cr.ConfigurationStoreCorrupt):
        with store.transaction(scope):
            pass
    write_idx(two_state)

    # read_commit normal readback + OSError -> ConfigurationStoreUnavailable
    assert store2.read_commit(SCOPE, "nonexistent") is None
    with monkeypatch.context() as mp:
        mp.setattr(store2, "scope_directory", lambda s: (_ for _ in ()).throw(OSError("io")))
        with pytest.raises(cr.ConfigurationStoreUnavailable):
            store2.read_commit(SCOPE, "c1")


def test_transaction_body_ose_reraise_and_post_publish_uncertain(tmp_path, monkeypatch):
    store = cr.FileConfigurationRevisionStore(tmp_path)
    with pytest.raises(ValueError, match="Commit identity is required"):
        with store.transaction(SCOPE, commit_id=""):
            pass
    with pytest.raises(OSError, match="body boom"):
        with store.transaction(SCOPE):
            raise OSError("body boom")

    # Simulate OSError exiting directory_write_lock AFTER _publish succeeded
    @contextmanager
    def lock_raising_on_exit(directory, timeout=10.0):
        directory.mkdir(parents=True, exist_ok=True)
        yield
        raise OSError("lock release failed")

    monkeypatch.setattr(cr, "directory_write_lock", lock_raising_on_exit)
    with pytest.raises(cr.ConfigurationStoreUncertain, match="cid-1"):
        with store.transaction(SCOPE, commit_id="cid-1") as view:
            view.accept(
                cr.ConfigurationRevisionRecord(
                    revision_id="rev-x",
                    target_scope=cr.derive_verified_scope(SCOPE),
                    desired_fingerprint="fp-x",
                )
            )


def test_import_legacy_error_paths(tmp_path, monkeypatch):
    store = cr.FileConfigurationRevisionStore(tmp_path / "store")
    scope = cr.derive_verified_scope(SCOPE)
    src = tmp_path / "legacy_src"
    src.mkdir()

    # Empty source -> ConfigurationStoreCorrupt
    with pytest.raises(cr.ConfigurationStoreCorrupt):
        store.import_legacy(src, scope, revision_order=[])

    rec = cr.ConfigurationRevisionRecord(
        revision_id="rev_1",
        target_scope=scope,
        desired_fingerprint="fp-1",
        status=cr.ConfigurationRevisionState.OBSERVED.value,
    )
    (src / "rev_1.json").write_text(json.dumps(rec.to_dict()), encoding="utf-8")

    # Mismatched active pointer
    with pytest.raises(cr.ConfigurationStoreCorrupt):
        store.import_legacy(src, scope, revision_order=["rev_1"], active_revision_id="rev_1")

    # Active pointer fingerprint mismatch
    (src / ".active_revision.json").write_text(
        json.dumps({"active_revision_id": "rev_1", "desired_fingerprint": "wrong"}),
        encoding="utf-8",
    )
    with pytest.raises(cr.ConfigurationStoreCorrupt):
        store.import_legacy(src, scope, revision_order=["rev_1"], active_revision_id="rev_1")

    # Valid import succeeds
    (src / ".active_revision.json").write_text(
        json.dumps({"active_revision_id": "rev_1", "desired_fingerprint": "fp-1"}),
        encoding="utf-8",
    )
    store.import_legacy(src, scope, revision_order=["rev_1"], active_revision_id="rev_1")

    # Destination already exists -> ConfigurationStoreConflict
    with pytest.raises(cr.ConfigurationStoreConflict, match="Import destination exists"):
        store.import_legacy(src, scope, revision_order=["rev_1"], active_revision_id="rev_1")

    # OSError during import -> ConfigurationStoreUnavailable
    with monkeypatch.context() as mp:
        mp.setattr(
            cr,
            "directory_write_lock",
            lambda *a, **kw: (_ for _ in ()).throw(OSError("lock unavailable")),
        )
        with pytest.raises(cr.ConfigurationStoreUnavailable, match="Legacy import"):
            store.import_legacy(src, scope, revision_order=["rev_1"], active_revision_id="rev_1")
