"""Provider-owned certification lease contract."""

import pytest

from eval_runner.certification_lock import PerRunCertificationLock
from eval_runner.reference.local_run_store import LocalFileRunStore

pytestmark = pytest.mark.trust_root("empty")


def test_provider_lease_is_fenced_and_released(tmp_path):
    store = LocalFileRunStore(tmp_path)
    store.create_run("run-1", "scenario", context={"org_id": "a"})
    lock = PerRunCertificationLock("run-1", run_store=store, context={"org_id": "a"})

    lock.acquire()
    assert store.is_certification_leased("run-1", context={"org_id": "a"})
    lock.verify_active()
    assert PerRunCertificationLock.is_locked("run-1", run_store=store, context={"org_id": "a"})
    lock.release()
    assert not store.is_certification_leased("run-1", context={"org_id": "a"})


def test_provider_lease_enforces_scope_and_conflict(tmp_path):
    store = LocalFileRunStore(tmp_path)
    context = {"org_id": "a"}
    store.create_run("run-1", "scenario", context=context)
    first = PerRunCertificationLock("run-1", timeout_seconds=0.01, run_store=store, context=context)
    second = PerRunCertificationLock(
        "run-1", timeout_seconds=0.01, run_store=store, context=context
    )
    first.acquire()
    try:
        with pytest.raises(TimeoutError, match="CertificationLockConflict"):
            second.acquire()
        assert not store.acquire_certification_lease(
            "run-1",
            owner_id="other",
            fencing_token="other",
            timeout_seconds=0,
            context={"org_id": "other"},
        )
    finally:
        first.release()


def test_lock_releases_provider_lease_if_finalizing_transition_fails(tmp_path, monkeypatch):
    store = LocalFileRunStore(tmp_path)
    store.create_run("run-transition-failure", "scenario")

    def fail_transition(*_args, **_kwargs):
        raise RuntimeError("lifecycle write failed")

    monkeypatch.setattr("eval_runner.run_lifecycle.transition_run_lifecycle", fail_transition)
    lock = PerRunCertificationLock("run-transition-failure", run_store=store)
    with pytest.raises(RuntimeError, match="lifecycle write failed"):
        lock.acquire()
    assert not store.is_certification_leased("run-transition-failure")


def test_expired_provider_lease_is_reclaimed_and_old_fence_is_rejected(tmp_path):
    store = LocalFileRunStore(tmp_path)
    store.create_run("run-expired-lease", "scenario")
    assert store.acquire_certification_lease(
        "run-expired-lease",
        owner_id="first-owner",
        fencing_token="first-fence",
        timeout_seconds=0.01,
    )
    vault = store._get_run_vault("run-expired-lease")
    lease = store._read_json(store._lease_path(vault))
    lease["expires_at"] = 0
    store._write_json_durable(store._lease_path(vault), lease)

    assert store.acquire_certification_lease(
        "run-expired-lease",
        owner_id="second-owner",
        fencing_token="second-fence",
        timeout_seconds=0.01,
    )
    assert not store.verify_certification_lease(
        "run-expired-lease", owner_id="first-owner", fencing_token="first-fence"
    )


def test_lock_initialization_requires_run_store():
    with pytest.raises(ValueError, match="RunStorageProvider is required"):
        PerRunCertificationLock("run-none", run_store=None)


def test_is_locked_edge_cases(tmp_path):
    assert not PerRunCertificationLock.is_locked("")
    assert not PerRunCertificationLock.is_locked("run-not-there", run_store=None)

    store = LocalFileRunStore(tmp_path)
    store.create_run("run-active-check", "scenario")
    assert not PerRunCertificationLock.is_locked("run-active-check", run_store=store)

    lock = PerRunCertificationLock("run-active-check", run_store=store)
    lock.acquire()
    try:
        assert PerRunCertificationLock.is_locked("run-active-check", run_store=None)
    finally:
        lock.release()


def test_verify_active_failure_modes(tmp_path, monkeypatch):
    store = LocalFileRunStore(tmp_path)
    store.create_run("run-verify", "scenario")
    lock = PerRunCertificationLock("run-verify", run_store=store)

    # 1. Not acquired yet
    with pytest.raises(RuntimeError, match="CertificationLockStolen"):
        lock.verify_active()

    # 2. Existing lease failure
    lock._lease_failure = RuntimeError("SimulatedLeaseFailure")
    with pytest.raises(RuntimeError, match="SimulatedLeaseFailure"):
        lock.verify_active()
    lock._lease_failure = None

    # 3. Renew returns False
    lock.acquire()
    try:
        monkeypatch.setattr(lock, "_renew_lease", lambda: False)
        with pytest.raises(RuntimeError, match="CertificationLockStolen"):
            lock.verify_active()
    finally:
        monkeypatch.undo()
        lock.release()

    # 4. verify_certification_lease returns False
    lock.acquire()
    try:
        monkeypatch.setattr(store, "verify_certification_lease", lambda *a, **k: False)
        with pytest.raises(RuntimeError, match="CertificationLockStolen"):
            lock.verify_active()
    finally:
        monkeypatch.undo()
        lock.release()


def test_heartbeat_renewal_failure_and_stolen(tmp_path, monkeypatch, caplog):
    store = LocalFileRunStore(tmp_path)
    store.create_run("run-hb", "scenario")
    lock = PerRunCertificationLock("run-hb", timeout_seconds=1.0, run_store=store)

    # 1. Test heartbeat renewal success loop branch (renewed=True, then stop.wait=True)
    calls = 0

    def mock_wait_success(_t):
        nonlocal calls
        calls += 1
        return calls > 1

    monkeypatch.setattr(lock, "_renew_lease", lambda: True)
    monkeypatch.setattr(lock._heartbeat_stop, "wait", mock_wait_success)
    lock._heartbeat()
    assert lock._lease_failure is None

    # 2. Test heartbeat exception
    def fail_renew():
        raise ConnectionError("Network down")

    monkeypatch.setattr(lock, "_renew_lease", fail_renew)
    calls = 0
    monkeypatch.setattr(lock._heartbeat_stop, "wait", lambda _t: False)
    lock._heartbeat()
    assert isinstance(lock._lease_failure, RuntimeError)
    assert "CertificationLeaseRenewalFailed" in str(lock._lease_failure)
    assert isinstance(lock._lease_failure.__cause__, ConnectionError)
    diagnostic = next(
        r for r in caplog.records if getattr(r, "operation", None) == "renew_certification_lease"
    )
    assert diagnostic.run_id == "run-hb"
    assert diagnostic.exc_info[0] is ConnectionError

    # 3. Test heartbeat unrenewed (stolen)
    lock._lease_failure = None
    monkeypatch.setattr(lock, "_renew_lease", lambda: False)
    lock._heartbeat()
    assert isinstance(lock._lease_failure, RuntimeError)
    assert "CertificationLockStolen" in str(lock._lease_failure)


def test_reentrant_acquire_and_release(tmp_path):
    store = LocalFileRunStore(tmp_path)
    store.create_run("run-reentrant", "scenario")
    lock = PerRunCertificationLock("run-reentrant", run_store=store)

    # Re-entrant acquire
    lock.acquire()
    key = (lock.owner_id, __import__("threading").get_ident())
    assert PerRunCertificationLock._depth[key] == 1

    lock.acquire()
    assert PerRunCertificationLock._depth[key] == 2

    # Re-entrant release
    lock.release()
    assert PerRunCertificationLock._depth[key] == 1
    assert lock._acquired is True

    lock.release()
    assert key not in PerRunCertificationLock._depth
    assert lock._acquired is False


def test_thread_lock_timeout_and_unacquired_release(tmp_path):
    store = LocalFileRunStore(tmp_path)
    store.create_run("run-conflict-thread", "scenario")
    lock = PerRunCertificationLock("run-conflict-thread", timeout_seconds=0.01, run_store=store)

    # Unacquired release should safely no-op without errors
    assert not lock._acquired
    lock.release()

    # Simulate thread lock held by another thread
    import threading

    barrier = threading.Barrier(2)
    release_holder = threading.Event()

    def hold_lock():
        with lock._thread_lock:
            barrier.wait()
            release_holder.wait(timeout=5)

    t = threading.Thread(target=hold_lock, daemon=True)
    t.start()
    barrier.wait()

    try:
        with pytest.raises(TimeoutError, match="could not lock"):
            lock.acquire()
    finally:
        release_holder.set()
        t.join(timeout=5)
    assert not t.is_alive()
    lock.acquire()
    lock.verify_active()
    lock.release()


def test_acquire_failure_after_registration_and_release_failure(tmp_path, monkeypatch):
    store = LocalFileRunStore(tmp_path)
    store.create_run("run-registered-fail", "scenario")
    lock = PerRunCertificationLock("run-registered-fail", run_store=store)

    def fail_start_heartbeat():
        raise RuntimeError("Heartbeat startup failed")

    monkeypatch.setattr(lock, "_start_heartbeat", fail_start_heartbeat)

    def fail_release(*a, **k):
        raise OSError("Disk unmounted")

    monkeypatch.setattr(store, "release_certification_lease", fail_release)

    with pytest.raises(RuntimeError, match="Heartbeat startup failed"):
        lock.acquire()

    assert not lock._acquired
    key = (lock.owner_id, __import__("threading").get_ident())
    assert key not in PerRunCertificationLock._depth
    assert "run-registered-fail" not in PerRunCertificationLock._active_locks


@pytest.mark.parametrize("body_fails", [False, True])
def test_lease_exit_failure_is_observable_and_preserves_body_error(
    tmp_path, monkeypatch, caplog, body_fails
):
    store = LocalFileRunStore(tmp_path)
    run_id = "lease-exit-observability"
    store.create_run(run_id, "scenario")
    lock = PerRunCertificationLock(run_id, run_store=store)

    def fail_release(*args, **kwargs):
        raise OSError("lease release unavailable")

    monkeypatch.setattr(store, "release_certification_lease", fail_release)
    expected = ValueError if body_fails else OSError
    with caplog.at_level("DEBUG", logger="eval_runner.certification_lock"):
        with pytest.raises(expected):
            with lock:
                if body_fails:
                    raise ValueError("original certification failure")
    diagnostic = next(r for r in caplog.records if getattr(r, "operation", None) == "release_lease")
    assert diagnostic.run_id == run_id
    assert diagnostic.exc_info[0] is OSError
    assert not lock._acquired
    assert run_id not in PerRunCertificationLock._active_locks


def test_context_manager_protocol(tmp_path):
    store = LocalFileRunStore(tmp_path)
    store.create_run("run-ctx", "scenario")

    with PerRunCertificationLock("run-ctx", run_store=store) as lock:
        assert lock._acquired
        assert store.is_certification_leased("run-ctx")

    assert not lock._acquired
    assert not store.is_certification_leased("run-ctx")


def test_provider_rejected_lease_release_is_observable(tmp_path, monkeypatch, caplog):
    store = LocalFileRunStore(tmp_path)
    run_id = "lease-release-rejected"
    store.create_run(run_id, "scenario")
    lock = PerRunCertificationLock(run_id, run_store=store)
    lock.acquire()
    monkeypatch.setattr(store, "release_certification_lease", lambda *args, **kwargs: False)
    lock.release()
    diagnostic = next(r for r in caplog.records if getattr(r, "operation", None) == "release_lease")
    assert diagnostic.run_id == run_id
    assert "rejected" in diagnostic.message
    assert not lock._acquired


def test_concurrent_certification_caller_times_out_then_acquires_after_release(tmp_path):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    store = LocalFileRunStore(tmp_path)
    store.create_run("run-two-callers", "scenario")
    holder_ready = threading.Event()
    holder_release = threading.Event()

    def hold_lease():
        with PerRunCertificationLock("run-two-callers", run_store=store) as holder:
            holder.verify_active()
            holder_ready.set()
            assert holder_release.wait(timeout=10)

    with ThreadPoolExecutor(max_workers=1) as pool:
        holder = pool.submit(hold_lease)
        try:
            assert holder_ready.wait(timeout=10)
            contender = PerRunCertificationLock(
                "run-two-callers",
                timeout_seconds=0.01,
                run_store=store,
            )
            with pytest.raises(TimeoutError, match="CertificationLockConflict"):
                contender.acquire()
            assert store.is_certification_leased("run-two-callers")
        finally:
            holder_release.set()
        holder.result(timeout=10)
    with PerRunCertificationLock("run-two-callers", run_store=store) as successor:
        successor.verify_active()
    assert not store.is_certification_leased("run-two-callers")
