"""Selected-store, ordering, commit and real cross-process regression checks."""

import asyncio
import concurrent.futures
import json
import multiprocessing
import threading
from contextlib import contextmanager

import pytest

from agentv_runtime.config import (
    ConfigResolver,
    ConfigurationRevisionRecord,
    RuntimeWorkerConfigConsumer,
)
from agentv_runtime.interfaces import (
    ConfigurationStoreConflict,
    ConfigurationStoreCorrupt,
    ConfigurationStoreUnavailable,
    ConfigurationStoreUncertain,
)
from eval_runner.services.config_revision import (
    ConfigurationRevisionService,
    FileConfigurationRevisionStore,
    RuntimeObservationPersistenceError,
)

SCOPE = dict(org_id="org", tenant_id="tenant", workspace_id="workspace", active_environment="test")


def _observe(service, revision, instance="node", **kwargs):
    return service.record_instance_observation(
        SCOPE, revision.revision_id, instance, revision.desired_fingerprint, **kwargs
    )


def _process_observe(root, revision_id, instance):
    service = ConfigurationRevisionService(root)
    service.record_instance_observation(SCOPE, revision_id, instance, "concurrent")


def test_delayed_observation_cannot_reactivate_history_and_rollback_is_new(tmp_path):
    service = ConfigurationRevisionService(tmp_path)
    a = service.accept_revision(SCOPE, "A", target_instances=["node"])
    _observe(service, a)
    b = service.accept_revision(SCOPE, "B", target_instances=["node"])
    _observe(service, b)
    assert _observe(service, a).status == "OBSERVED"
    assert service.get_active_revision(SCOPE).revision_id == b.revision_id
    rollback = service.rollback(SCOPE, a.revision_id, expected_base_revision_id=b.revision_id)
    assert rollback.revision_id not in {a.revision_id, b.revision_id}
    assert service.get_active_revision(SCOPE).revision_id == b.revision_id
    _observe(service, rollback)
    assert service.get_active_revision(SCOPE).revision_id == rollback.revision_id


def test_newest_pending_supersedes_older_even_if_new_head_fails(tmp_path):
    service = ConfigurationRevisionService(tmp_path)
    a = service.accept_revision(SCOPE, "A", target_instances=["node"])
    b = service.accept_revision(SCOPE, "B", target_instances=["node"])
    _observe(service, a)
    assert service.get_active_revision(SCOPE) is None
    assert service.get_pending_or_active_revision(SCOPE).revision_id == b.revision_id
    _observe(service, b, reload_status="failed", failure_reason="controlled failure")
    assert service.get_pending_or_active_revision(SCOPE) is None
    assert service.get_revision(SCOPE, b.revision_id).status == "FAILED"


def test_selected_stores_are_independent_and_immutable_fields_cannot_change(tmp_path):
    stores = [FileConfigurationRevisionStore(tmp_path / name) for name in ("one", "two")]
    for store, fingerprint in zip(stores, ("one", "two"), strict=True):
        record = ConfigurationRevisionRecord("same-id", SCOPE, fingerprint)
        with store.transaction(SCOPE) as view:
            view.accept(record)
        with store.transaction(SCOPE) as view:
            assert view.get("same-id").desired_fingerprint == fingerprint
            foreign = view.get("same-id")
            foreign.metadata["changed"] = True
            with pytest.raises(ConfigurationStoreCorrupt):
                view.save(foreign)
        with pytest.raises(RuntimeError, match="closed"):
            view.get("same-id")
    with pytest.raises(ValueError):
        ConfigurationRevisionService(tmp_path, store=stores[0])


@pytest.mark.parametrize("org", ["parent/org", "org", "Org", "parent\\org"])
def test_scope_storage_key_preserves_exact_identity(tmp_path, org):
    store = FileConfigurationRevisionStore(tmp_path)
    service = ConfigurationRevisionService(store=store)
    scopes = [SCOPE | {"org_id": name} for name in ("parent/org", "org", "Org", "parent\\org")]
    assert len({store.scope_directory(scope) for scope in scopes}) == 4
    chosen = SCOPE | {"org_id": org}
    revision = service.accept_revision(chosen, "chosen")
    for scope in scopes:
        assert (service.get_revision(scope, revision.revision_id) is not None) == (scope == chosen)


@pytest.mark.parametrize("processes", [False, True])
def test_separate_services_merge_overlapping_observations(tmp_path, processes):
    service = ConfigurationRevisionService(tmp_path)
    instances = [f"node-{i}" for i in range(4)]
    revision = service.accept_revision(SCOPE, "concurrent", target_instances=instances)
    executor = (
        concurrent.futures.ProcessPoolExecutor(
            max_workers=2, mp_context=multiprocessing.get_context("spawn")
        )
        if processes
        else concurrent.futures.ThreadPoolExecutor()
    )
    with executor:
        tasks = [
            executor.submit(_process_observe, str(tmp_path), revision.revision_id, i)
            for i in instances
        ]
        for task in tasks:
            task.result(timeout=30)
    observed = ConfigurationRevisionService(tmp_path).get_active_revision(SCOPE)
    assert observed.revision_id == revision.revision_id
    assert set(observed.instances) == set(instances)


def test_atomic_failure_receipt_and_uncertain_readback_after_later_writer(tmp_path, monkeypatch):
    import eval_runner.services.config_revision as module

    service = ConfigurationRevisionService(tmp_path)
    revision = service.accept_revision(SCOPE, "A", target_instances=["node"])
    original = module.os.replace

    def fail_before_index(source, destination):
        if destination.name == "index.json":
            raise OSError("controlled interruption")
        original(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(module.os, "replace", fail_before_index)
        with pytest.raises(ConfigurationStoreUncertain):
            _observe(service, revision, commit_id="uncertain-before")
    assert service.store.read_commit(SCOPE, "uncertain-before") is None
    assert not service.get_revision(SCOPE, revision.revision_id).instances
    assert service.get_active_revision(SCOPE) is None

    def fail_after_index(source, destination):
        original(source, destination)
        if destination.name == "index.json":
            raise OSError("acknowledgement lost")

    with monkeypatch.context() as patch:
        patch.setattr(module.os, "replace", fail_after_index)
        with pytest.raises(ConfigurationStoreUncertain) as error:
            _observe(service, revision, commit_id="committed-but-uncertain")
    assert error.value.commit_id == "committed-but-uncertain"
    later = service.accept_revision(SCOPE, "B", target_instances=["node"])
    _observe(service, later)
    receipt = service.store.read_commit(SCOPE, "committed-but-uncertain")
    assert receipt.generation == 2
    assert len(receipt.mutation_digest) == 64
    assert service.get_active_revision(SCOPE).revision_id == later.revision_id
    with pytest.raises(ConfigurationStoreConflict):
        _observe(service, revision, commit_id=receipt.commit_id)


def test_observation_does_not_rewrite_desired_blobs(tmp_path):
    service = ConfigurationRevisionService(tmp_path)
    revisions = [
        service.accept_revision(SCOPE, str(i), target_instances=["node"]) for i in range(3)
    ]
    directory = service.store.scope_directory(SCOPE)
    index = json.loads((directory / "index.json").read_text())
    paths = [
        directory / "blobs" / (value["desired"] + ".json") for value in index["records"].values()
    ]
    before = {path: (path.stat().st_mtime_ns, path.read_bytes()) for path in paths}
    _observe(service, revisions[-1])
    assert before == {path: (path.stat().st_mtime_ns, path.read_bytes()) for path in paths}


def test_corrupt_pointer_fails_closed_instead_of_apparent_absence(tmp_path):
    service = ConfigurationRevisionService(tmp_path)
    service.accept_revision(SCOPE, "A")
    path = service.store.scope_directory(SCOPE) / "index.json"
    state = json.loads(path.read_text())
    state["active"] = "missing"
    path.write_text(json.dumps(state))
    with pytest.raises(ConfigurationStoreCorrupt):
        service.get_pending_or_active_revision(SCOPE)


def test_selected_store_errors_never_fall_back_to_ambient(tmp_path, monkeypatch):
    class Broken:
        @contextmanager
        def transaction(self, scope, *, commit_id=None):
            raise ConfigurationStoreUnavailable("selected provider unavailable")
            yield  # pragma: no cover

        def read_commit(self, scope, commit_id):
            return None

    ambient = tmp_path / "ambient"
    monkeypatch.setenv("AGENTV_CONFIG_DIR", str(ambient))
    service = ConfigurationRevisionService(store=Broken())
    with pytest.raises(ConfigurationStoreUnavailable):
        service.accept_revision(SCOPE, "not-written")
    assert not ambient.exists()


def test_runtime_reload_evidence_survives_failed_observation_commit(tmp_path, monkeypatch):
    service = ConfigurationRevisionService(tmp_path)
    fingerprint = ConfigResolver.resolve_detailed(fail_closed=False).snapshot_fingerprint
    revision = service.accept_revision(SCOPE, fingerprint, target_instances=["node"])
    consumer = RuntimeWorkerConfigConsumer(instance_id="node")
    observation = consumer.consume_and_reload(revision)
    assert observation.reload_status == "reloaded"
    assert consumer.active_revision_id == revision.revision_id

    def fail(*args, **kwargs):
        raise ConfigurationStoreUncertain(kwargs["commit_id"])

    monkeypatch.setattr(service, "record_instance_observation", fail)
    with pytest.raises(RuntimeObservationPersistenceError) as failure:
        service.get_deployment_adapter().report_worker_observation(
            SCOPE, revision.revision_id, observation
        )
    evidence = failure.value.recovery_evidence
    assert evidence["observation"]["consumed_fingerprint"] == fingerprint
    assert consumer.active_revision_id == revision.revision_id
    assert evidence["persistence_outcome"] == "uncertain"
    assert evidence["runtime_effect_reverted"] is False
    assert evidence["commit_id"] == failure.value.__cause__.commit_id
    assert service.get_active_revision(SCOPE) is None


def test_legacy_import_requires_exact_scope_and_explicit_order_preserves_source(tmp_path):
    source = tmp_path / "legacy"
    source.mkdir()
    record = ConfigurationRevisionRecord("rev_old", SCOPE, "A")
    path = source / "rev_old.json"
    path.write_text(json.dumps(record.to_dict()))
    original = path.read_bytes()
    store = FileConfigurationRevisionStore(tmp_path / "new")
    with pytest.raises(ConfigurationStoreCorrupt):
        store.import_legacy(source, SCOPE | {"org_id": "parent/org"}, revision_order=["rev_old"])
    with pytest.raises(ConfigurationStoreCorrupt):
        store.import_legacy(source, SCOPE, revision_order=[])
    store.import_legacy(source, SCOPE, revision_order=["rev_old"])
    assert (
        ConfigurationRevisionService(store=store).get_revision(SCOPE, "rev_old").desired_fingerprint
        == "A"
    )
    assert path.read_bytes() == original


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True])
async def test_cancelled_io_drains_owned_work_without_closing_borrowed_store(tmp_path, failure):
    from eval_runner.runner import _configuration_io

    service = ConfigurationRevisionService(tmp_path)
    revision = service.accept_revision(SCOPE, "A", target_instances=["node", "survivor"])
    entered, release = threading.Event(), threading.Event()

    def operation():
        entered.set()
        assert release.wait(5)
        if failure:
            raise ConfigurationStoreUnavailable("controlled storage failure")
        _observe(service, revision)

    cancelled = asyncio.create_task(_configuration_io(operation))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        cancelled.cancel()
        await asyncio.sleep(0)
        assert not cancelled.done(), "Cancellation abandoned an owned storage operation"
        survivor = await _configuration_io(lambda: _observe(service, revision, "survivor"))
        assert survivor.instances["survivor"].consumed_fingerprint == "A"
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError) as error:
        await cancelled
    if failure:
        assert isinstance(error.value.configuration_error, ConfigurationStoreUnavailable)
    else:
        assert set(service.get_active_revision(SCOPE).instances) == {"node", "survivor"}
    # Borrowed store remains usable after both failure and cancellation.
    assert service.get_revision(SCOPE, revision.revision_id) is not None


@pytest.mark.asyncio
async def test_real_handler_runner_consumes_each_selected_revision_store(tmp_path, monkeypatch):
    from agentv_runtime.config import ConfigResolver
    from eval_runner.handlers.evaluation import handle_run
    from tests.unit.core.test_explicit_execution_composition import arguments, runner, scenario

    monkeypatch.setenv("AGENTV_WORKER_INSTANCE_ID", "node")
    path = tmp_path / "scenario.json"
    scenario(path)
    fingerprint = ConfigResolver.resolve_detailed(fail_closed=False).snapshot_fingerprint
    gate = asyncio.Barrier(2)

    async def transport(*args, **kwargs):
        await asyncio.wait_for(gate.wait(), 10)
        return {"action": "final_answer", "message": "ok"}

    executions, stores, selected = [], [], []
    for name in ("first", "second"):
        service = ConfigurationRevisionService(tmp_path / name / "revisions")
        revision = service.accept_revision(SCOPE, fingerprint, target_instances=["node"])
        executing, evidence = runner(tmp_path / name, transport, [])
        executing.revision_service = service
        args = arguments(path, name)
        args.attempts = 1
        executions.append(
            handle_run(args, runtime_metadata={"runtime_context": SCOPE}, runner=executing)
        )
        selected.append((service, revision))
        stores.append(evidence)
    assert await asyncio.gather(*executions) == [0, 0]
    for index, (service, revision) in enumerate(selected):
        assert service.get_active_revision(SCOPE).revision_id == revision.revision_id
        assert service.get_revision(SCOPE, selected[1 - index][1].revision_id) is None
        name = ("first", "second")[index]
        events = stores[index].get_events(name, limit=100000)
        assert events and {event["run_id"] for event in events} == {name}
        assert [event["_seq"] for event in events] == list(range(1, len(events) + 1))


@pytest.mark.parametrize("after_replace", [False, True])
def test_interrupted_legacy_import_preserves_source_and_publishes_atomically(
    tmp_path, monkeypatch, after_replace
):
    import eval_runner.services.config_revision as module

    source = tmp_path / "legacy"
    source.mkdir()
    record = ConfigurationRevisionRecord("rev_old", SCOPE, "A")
    path = source / "rev_old.json"
    path.write_text(json.dumps(record.to_dict()), encoding="utf-8")
    original_source = path.read_bytes()
    store = FileConfigurationRevisionStore(tmp_path / "destination")
    replace = module.os.replace

    def interrupted(source_path, destination):
        if destination.name == "index.json":
            if after_replace:
                replace(source_path, destination)
            raise OSError("controlled import interruption")
        replace(source_path, destination)

    with monkeypatch.context() as patch:
        patch.setattr(module.os, "replace", interrupted)
        with pytest.raises(ConfigurationStoreUncertain) as error:
            store.import_legacy(source, SCOPE, revision_order=["rev_old"])
    assert path.read_bytes() == original_source
    if after_replace:
        assert store.read_commit(SCOPE, error.value.commit_id) is not None
        assert ConfigurationRevisionService(store=store).get_revision(SCOPE, "rev_old") is not None
        with pytest.raises(ConfigurationStoreConflict):
            store.import_legacy(source, SCOPE, revision_order=["rev_old"])
    else:
        assert store.read_commit(SCOPE, error.value.commit_id) is None
        assert ConfigurationRevisionService(store=store).get_revision(SCOPE, "rev_old") is None
        store.import_legacy(source, SCOPE, revision_order=["rev_old"])
        assert ConfigurationRevisionService(store=store).get_revision(SCOPE, "rev_old") is not None
