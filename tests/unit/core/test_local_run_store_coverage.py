"""Unit tests for eval_runner.reference.local_run_store edge and branch coverage."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from eval_runner.reference import local_run_store as lrs
from eval_runner.reference.local_run_store import LocalFileRunStore


def test_process_is_alive_and_verify_health_edge_cases(tmp_path, monkeypatch):
    assert lrs._process_is_alive(0) is False

    # POSIX branch of _process_is_alive
    with monkeypatch.context() as mp:
        mp.setattr(lrs.os, "name", "posix")
        mp.setattr(lrs.os, "kill", lambda pid, sig: None)
        assert lrs._process_is_alive(1234) is True
        mp.setattr(lrs.os, "kill", lambda pid, sig: (_ for _ in ()).throw(OSError("no such pid")))
        assert lrs._process_is_alive(1234) is False

    # GetExitCodeProcess failure on Windows returns True (line 169)
    if lrs.os.name == "nt":
        import ctypes as _ct

        fake_k32 = MagicMock()
        fake_k32.OpenProcess.return_value = 123
        fake_k32.GetExitCodeProcess.return_value = 0
        with monkeypatch.context() as mp:
            mp.setattr(_ct, "WinDLL", lambda *a, **kw: fake_k32)
            assert lrs._process_is_alive(1234) is True

    # health_check valid dir, missing parent, and file errors (197, 201-209)
    file_as_dir = tmp_path / "not_a_dir"
    file_as_dir.write_text("x", encoding="utf-8")
    store_dir = LocalFileRunStore(tmp_path / "valid_dir")
    store_dir.health_check()
    assert LocalFileRunStore().base_dir is not None  # line 197
    with monkeypatch.context() as mp:
        mp.setattr(store_dir, "_custom_log_dir", tmp_path / "no_parent" / "no_child")
        store_dir.health_check()
        mp.setattr(store_dir, "_custom_log_dir", file_as_dir)
        with pytest.raises(NotADirectoryError):
            store_dir.health_check()
        mp.setattr(store_dir, "_custom_log_dir", file_as_dir / "child")
        with pytest.raises(NotADirectoryError):
            store_dir.health_check()

    # _LocalMutationLock POSIX flock path (lines 74, 93)
    with monkeypatch.context() as mp:
        mp.setattr(lrs.os, "name", "posix")
        mp.setattr(
            lrs,
            "fcntl",
            type(
                "Fcntl", (), {"LOCK_EX": 2, "LOCK_UN": 8, "flock": staticmethod(lambda *a: None)}
            )(),
            raising=False,
        )
        with lrs._LocalMutationLock.acquire(tmp_path / "posix_lock"):
            pass


def test_durable_io_sync_lease_json_and_lifecycle_marker_edges(tmp_path, monkeypatch):
    store = LocalFileRunStore(tmp_path)
    assert store._lease_expired({"expires_at": "bad"}) is True

    # _sync_directory OSError on open & fsync
    with monkeypatch.context() as mp:
        mp.setattr(lrs.os, "open", lambda *a, **kw: (_ for _ in ()).throw(OSError("cant open")))
        store._sync_directory(tmp_path)

    with monkeypatch.context() as mp:
        mp.setattr(lrs.os, "open", lambda *a, **kw: 10)
        mp.setattr(lrs.os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("cant fsync")))
        mp.setattr(lrs.os, "close", lambda fd: None)
        store._sync_directory(tmp_path)

    # _write_bytes_durable PermissionError retries exhausted and post-success unlink OSError
    target = tmp_path / "d.bin"
    with monkeypatch.context() as mp:
        mp.setattr(lrs.time, "sleep", lambda *a: None)
        mp.setattr(
            lrs.Path,
            "replace",
            lambda self, dst: (_ for _ in ()).throw(PermissionError("locked")),
        )
        with pytest.raises(PermissionError):
            store._write_bytes_durable(target, b"abc")

    orig_unlink = Path.unlink

    def fail_tmp_unlink(self, missing_ok=False):
        if self.suffix == ".tmp":
            raise OSError("cleanup fail")
        return orig_unlink(self, missing_ok=missing_ok)

    with monkeypatch.context() as mp:
        mp.setattr(lrs.Path, "unlink", fail_tmp_unlink)
        with pytest.raises(OSError, match="cleanup fail"):
            store._write_bytes_durable(target, b"abc")

    # _write_bytes_durable where replace fails (write_succeeded=False) and unlink also fails
    with monkeypatch.context() as mp:
        mp.setattr(lrs.time, "sleep", lambda *a: None)
        mp.setattr(
            lrs.Path,
            "replace",
            lambda self, dst: (_ for _ in ()).throw(PermissionError("locked")),
        )
        mp.setattr(lrs.Path, "unlink", fail_tmp_unlink)
        with pytest.raises(PermissionError, match="locked"):
            store._write_bytes_durable(target, b"abc")

    # _read_json retries on PermissionError / JSONDecodeError
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{bad", encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr(lrs.time, "sleep", lambda *a: None)
        assert store._read_json(bad_json) is None

    # _read_lifecycle_status variants
    vault = tmp_path / "v_marker"
    vault.mkdir()
    marker = vault / ".run_lifecycle"
    assert store._read_lifecycle_status(vault) == ""
    marker.write_text("   ", encoding="utf-8")
    assert store._read_lifecycle_status(vault) == ""
    marker.write_text("open", encoding="utf-8")
    assert store._read_lifecycle_status(vault) == "OPEN"
    marker.write_text(json.dumps({"state": "sealed"}), encoding="utf-8")
    assert store._read_lifecycle_status(vault) == "SEALED"
    marker.write_text(json.dumps(["list"]), encoding="utf-8")
    assert store._read_lifecycle_status(vault) == ""


def test_submission_transitions_get_run_and_fragments(tmp_path, monkeypatch):
    store = LocalFileRunStore(tmp_path)
    ctx = {"tenant_id": "t1"}

    with pytest.raises(KeyError):
        store.transition_submission("missing", "OPEN", "RUNNING", context=ctx)

    store.reserve_submission(
        "r-sub", "s1", agent_id="a1", metadata={}, context=ctx, idempotency_key="idem-1"
    )
    with pytest.raises(RuntimeError, match="SubmissionTransitionConflict"):
        store.transition_submission("r-sub", "COMPLETED", "RUNNING", context=ctx)

    # get_run with corrupt manifest and various .run_lifecycle marker defects
    vault = tmp_path / "r-sub"
    (vault / "run_manifest.json").write_text("{corrupt", encoding="utf-8")
    marker = vault / ".run_lifecycle"
    marker.mkdir()
    assert store.get_run("r-sub")["corrupted"] is True
    marker.rmdir()

    marker.write_text("   ", encoding="utf-8")
    assert store.get_run("r-sub")["status"] == "INVALID"
    marker.write_text("123", encoding="utf-8")
    assert store.get_run("r-sub")["status"] == "INVALID"
    marker.write_text("COMPLETED", encoding="utf-8")
    assert store.get_run("r-sub")["status"] == "COMPLETED"
    marker.unlink()

    # Trace fallback for scenario/timestamp + _fragment_path lookup
    frag = tmp_path / "frag_run.jsonl"
    frag.write_text(
        json.dumps(
            {
                "event": "run_start",
                "run_id": "frag_run",
                "scenario": "frag_scen",
                "_ts_iso": "2026-01-01T00:00:00Z",
                "context": {"tenant_id": "t1"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert store.get_run("frag_run", context={"tenant_id": "other"}) is None
    assert store.get_run("frag_run", context=ctx)["_fragment_path"] == "frag_run.jsonl"

    # Corrupt / empty fragment skipped
    (tmp_path / "empty.jsonl").write_text("", encoding="utf-8")
    (tmp_path / "bad_frag.jsonl").write_text("{bad\n", encoding="utf-8")
    assert store.get_run("nonexistent_frag") is None

    # get_lifecycle edge cases
    assert store.get_lifecycle("r-sub", context={"tenant_id": "other"}) is None
    assert store.get_lifecycle("../bad") is None
    assert store.get_lifecycle("nonexistent_vault") is None
    assert store.get_lifecycle("r-sub") is not None


def test_events_trace_artifacts_ledger_manifest_and_commit_edges(tmp_path, monkeypatch):
    store = LocalFileRunStore(tmp_path)
    ctx = {"tenant_id": "t1"}
    store.create_run("r-art", "s1", context=ctx)
    vault = tmp_path / "r-art"
    (vault / "run.jsonl").write_text('{"event":"run_start"}\n', encoding="utf-8")
    art = vault / "evidence.txt"
    art.write_bytes(b"proof-bytes")
    digest = hashlib.sha3_256(b"proof-bytes").hexdigest()

    assert store.get_trace_bytes("r-art", context={"tenant_id": "other"}) is None
    assert store.get_trace_bytes("missing_run") is None
    assert store.get_artifact_bytes("r-art", "../escape.txt") is None
    assert store.get_artifact_bytes("../bad", "evidence.txt") is None
    assert store.verify_evidence_ledger("r-art", "not-a-mapping") is False  # type: ignore[arg-type]
    assert store.verify_evidence_ledger("r-art", {"missing.txt": digest}) is False
    assert store.verify_evidence_ledger("r-art", {"evidence.txt": "0" * 64}) is False
    assert store.verify_evidence_ledger("r-art", {"evidence.txt": f"sha3_256:{digest}"}) is True

    # save_run_manifest context auto-create and unauthorized context rejection
    store.save_run_manifest("r-new-ctx", {"scenario_id": "s-ctx"}, context=ctx)
    with pytest.raises(PermissionError, match="not available in the execution scope"):
        store.save_run_manifest(
            "r-new-ctx", {"scenario_id": "s-ctx"}, context={"tenant_id": "other"}
        )

    # commit_certification rejects mismatched run_id in manifest or record
    assert (
        store.acquire_certification_lease(
            "r-art", owner_id="o1", fencing_token="tok-1", timeout_seconds=30.0, context=ctx
        )
        is True
    )
    with pytest.raises(ValueError, match="CertificationCommitRejected"):
        store.commit_certification(
            "r-art",
            {"run_id": "wrong-run"},
            owner_id="o1",
            fencing_token="tok-1",
            context=ctx,
        )

    rec_path = vault / "run_record.json"
    rec = json.loads(rec_path.read_text(encoding="utf-8"))
    rec["run_id"] = "corrupt-id"
    rec_path.write_text(json.dumps(rec), encoding="utf-8")
    with pytest.raises(ValueError, match="CertificationCommitRejected"):
        store.commit_certification(
            "r-art",
            {"run_id": "r-art"},
            owner_id="o1",
            fencing_token="tok-1",
            context=ctx,
        )


def test_additional_local_run_store_edge_paths(tmp_path, monkeypatch):
    store = LocalFileRunStore(tmp_path)
    ctx = {"tenant_id": "t1"}

    # create_run scope conflict, reserve_submission validation/idempotency/collision
    store.create_run("r-dup", "s1", context=ctx)
    with pytest.raises(PermissionError, match="not available in the execution scope"):
        store.create_run("r-dup", "s1", context={"tenant_id": "other"})

    with pytest.raises(ValueError, match="Scoped submission reservation"):
        store.reserve_submission(
            "r-sub2", "s1", agent_id="a1", metadata={}, context={}, idempotency_key=""
        )

    first = store.reserve_submission(
        "r-sub2", "s1", agent_id="a1", metadata={}, context=ctx, idempotency_key="k1"
    )
    assert (
        store.reserve_submission(
            "r-sub2", "s1", agent_id="a1", metadata={}, context=ctx, idempotency_key="k1"
        )
        == first
    )
    with pytest.raises(FileExistsError, match="RunIdCollision"):
        store.reserve_submission(
            "r-sub2", "s2", agent_id="a1", metadata={}, context=ctx, idempotency_key="k1"
        )

    # is_certification_leased valid & unlink OSError
    assert (
        store.acquire_certification_lease(
            "r-dup", owner_id="o1", fencing_token="t1", timeout_seconds=60.0, context=ctx
        )
        is True
    )
    assert store.is_certification_leased("r-dup") is True
    (tmp_path / "r-dup" / ".certification.lease").write_text(
        json.dumps({"expires_at": 1}), encoding="utf-8"
    )
    with monkeypatch.context() as mp:
        mp.setattr(store, "_unlink_durable", lambda p: (_ for _ in ()).throw(OSError("busy")))
        assert store.is_certification_leased("r-dup") is False

    # _read_json PermissionError exhaustion
    p = tmp_path / "perm.json"
    p.write_text("{}", encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr(lrs.time, "sleep", lambda *a: None)
        mp.setattr(
            lrs.Path, "read_text", lambda *a, **kw: (_ for _ in ()).throw(PermissionError("locked"))
        )
        assert store._read_json(p) is None

    # get_manifest non-dict JSON and scenario_original.json fallback + fragment trace
    store.create_run("r-man", "s1", context=ctx)
    v_man = tmp_path / "r-man"
    (v_man / "run_manifest.json").write_text("[]", encoding="utf-8")
    assert store.get_manifest("r-man") is None
    (v_man / "run_manifest.json").unlink()
    (v_man / "scenario_original.json").write_text(json.dumps({"id": "orig"}), encoding="utf-8")
    assert store.get_manifest("r-man")["scenario_data"]["id"] == "orig"

    frag_trace = tmp_path / "r-frag-only.jsonl"
    frag_trace.write_text('{"event":"run_start"}\n', encoding="utf-8")
    assert store._resolve_trace_file("r-frag-only") == frag_trace

    # _read_event_strict non-dict JSON & append_events([])
    with pytest.raises(lrs.TraceCorruptionError, match="expected object"):
        store._read_event_strict("[]", 1)
    assert store.append_events("r-man", []) == 0

    # _recover_pending_certification pkg run_id mismatch & sealed divergent manifest
    v_rec = tmp_path / "r-rec"
    v_rec.mkdir()
    j_path = store._commit_journal_path(v_rec)
    bad_man = {"run_id": "r-rec", "verification_package": {"run_id": "wrong"}}
    j_path.write_text(
        json.dumps(
            {
                "run_id": "r-rec",
                "manifest": bad_man,
                "sealed_record": {"run_id": "r-rec", "lifecycle": "SEALED", "status": "SEALED"},
                "manifest_digest": lrs._canonical_digest(bad_man),
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="CertificationRecoveryJournalCorrupt"):
        store._recover_pending_certification(v_rec)

    good_man = {"run_id": "r-rec"}
    j_path.write_text(
        json.dumps(
            {
                "run_id": "r-rec",
                "manifest": good_man,
                "sealed_record": {"run_id": "r-rec", "lifecycle": "SEALED", "status": "SEALED"},
                "manifest_digest": lrs._canonical_digest(good_man),
            }
        ),
        encoding="utf-8",
    )
    (v_rec / ".sealed").write_text("sealed\n", encoding="utf-8")
    (v_rec / "run_manifest.json").write_text(
        json.dumps({"run_id": "r-rec", "other": 1}), encoding="utf-8"
    )
    with pytest.raises(lrs.RunManifestImmutableError):
        store._recover_pending_certification(v_rec)

    # Extra get_run, get_events, get_trace_bytes, get_artifact_bytes, append_events,
    # commit_certification edges
    store.create_run("r-cr", "s-cr", context=ctx)
    v_cr = tmp_path / "r-cr"
    (v_cr / "run_manifest.json").write_text(
        json.dumps({"execution_manifest": {"metadata": {"config_revision": "rev_9"}}}),
        encoding="utf-8",
    )
    (v_cr / "execution_manifest.json").write_text(
        json.dumps({"manifest_id": "m1", "metadata": {"config_revision": "r1"}}),
        encoding="utf-8",
    )
    assert store.get_run("r-cr")["manifest"]["config_revision"] == "rev_9"
    (v_cr / "run_manifest.json").unlink()
    man_exec = store.get_manifest("r-cr")
    assert man_exec["execution_manifest"]["manifest_id"] == "m1"
    assert man_exec["config_revision"] == "r1"

    # lifecycle_marker read_text OSError -> INVALID corrupted
    (v_cr / ".run_lifecycle").write_text("OPEN", encoding="utf-8")
    orig_read_text = Path.read_text

    def fail_marker_read(self, *a, **kw):
        if self.name == ".run_lifecycle":
            raise OSError("unreadable")
        return orig_read_text(self, *a, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(lrs.Path, "read_text", fail_marker_read)
        assert store.get_run("r-cr")["corrupted"] is True
    (v_cr / ".run_lifecycle").unlink()

    # Trace fallback in get_run with blank line & corrupt event, and UnicodeDecodeError
    (v_cr / "run_record.json").write_text(json.dumps({"run_id": "r-cr"}), encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr(store, "get_run", lambda *a, **kw: None)
        assert store.get_lifecycle("r-cr") is None
    assert store.get_lifecycle("r-cr") is None
    (v_cr / "run.jsonl").write_bytes(b"\xff\xfe\n")
    assert store.get_run("r-cr")["run_id"] == "r-cr"
    (v_cr / "run.jsonl").write_text("\n{bad\n", encoding="utf-8")
    assert store.get_run("r-cr")["run_id"] == "r-cr"
    (v_cr / "run.jsonl").write_text(
        json.dumps({"scenario": "from_trace", "timestamp": "2026-01-01T00:00:00Z"}) + "\n",
        encoding="utf-8",
    )
    assert store.get_run("r-cr")["scenario"] == "from_trace"

    # Vault without run_record.json and UnicodeDecodeError on run.jsonl -> get_run returns None
    v_norec = tmp_path / "r-norec"
    v_norec.mkdir()
    (v_norec / "run.jsonl").write_bytes(b"\xff\xfe\n")
    assert store.get_run("r-norec") is None

    # Candidate fragment scan (non-matching run.jsonl & other.jsonl)
    (tmp_path / "run.jsonl").write_text('{"run_id":"x"}\n', encoding="utf-8")
    (tmp_path / "other_frag.jsonl").write_text('{"run_id":"other"}\n', encoding="utf-8")
    assert store.get_run("run") is None
    assert store.get_run("missing_frag_id") is None

    # get_events, get_trace_bytes, get_artifact_bytes OSError paths & context mismatch
    assert store.get_artifact_bytes("r-cr", "x.txt", context={"tenant_id": "other"}) is None
    (v_cr / "art.bin").write_bytes(b"123")
    with monkeypatch.context() as mp:
        mp.setattr(lrs.Path, "open", lambda *a, **kw: (_ for _ in ()).throw(OSError("io")))
        assert store.get_events("r-cr") == []
    with monkeypatch.context() as mp:
        mp.setattr(lrs.Path, "read_bytes", lambda *a, **kw: (_ for _ in ()).throw(OSError("io")))
        assert store.get_trace_bytes("r-cr") is None
        assert store.get_artifact_bytes("r-cr", "art.bin") is None

    # append_events auto-creates run_record.json and rejects wrong context (line 1314)
    assert store.append_events("r-autocreate", [{"event": "run_start"}], context=ctx) == 1
    with pytest.raises(PermissionError, match="not available in the execution scope"):
        store.append_events("r-autocreate", [{"event": "e2"}], context={"tenant_id": "other"})

    # commit_certification defaults run_id when omitted (1545) and rejects .evidence_capture_failed
    store.create_run("r-noid", "s1", context=ctx)
    assert (
        store.acquire_certification_lease(
            "r-noid", owner_id="o1", fencing_token="t1", timeout_seconds=30.0, context=ctx
        )
        is True
    )
    assert (
        store.commit_certification("r-noid", {}, owner_id="o1", fencing_token="t1", context=ctx)
        is True
    )

    store.create_run("r-capfail", "s1", context=ctx)
    (tmp_path / "r-capfail" / ".evidence_capture_failed").write_text("1", encoding="utf-8")
    assert (
        store.acquire_certification_lease(
            "r-capfail", owner_id="o1", fencing_token="t1", timeout_seconds=30.0, context=ctx
        )
        is True
    )
    assert (
        store.commit_certification(
            "r-capfail", {"run_id": "r-capfail"}, owner_id="o1", fencing_token="t1", context=ctx
        )
        is False
    )
