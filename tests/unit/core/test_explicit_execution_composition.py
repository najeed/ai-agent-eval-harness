"""Real handler/engine/runner/session composition, using controlled agent transports."""

import asyncio
import json
import os
import random
from argparse import Namespace
from contextvars import ContextVar

import pytest

from eval_runner.handlers.evaluation import handle_run
from eval_runner.plugins import BaseEvalPlugin, PluginManager
from eval_runner.reference.local_artifact import LocalFileArtifactStore
from eval_runner.reference.local_run_store import LocalFileRunStore
from eval_runner.runner import DefaultRunner

_active_session = ContextVar("test_active_session", default=None)


def scenario(path):
    data = {
        "aes_version": 1.4,
        "metadata": {
            "id": "composition",
            "name": "composition",
            "compliance_level": "Standard",
            "execution_mode": "live",
        },
        "evaluation": {},
        "workflow": {
            "nodes": [
                {
                    "id": "reply",
                    "task_description": "Reply ok",
                    "expected_outcome": [
                        {
                            "target": "message",
                            "expected": "ok",
                            "mode": "regex",
                            "oracle_id": "reply-ok",
                        }
                    ],
                }
            ],
            "edges": [],
        },
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    return data


def arguments(path, name, seed=7):
    return Namespace(
        scenario=str(path),
        agent=f"http://{name}.invalid/agent",
        protocol="http",
        run_id=name,
        attempts=2,
        seed=seed,
        max_turns=1,
        execution_mode="live",
        run_log_dir=None,
        per_run_logs=None,
        master_log=None,
        plugins=[],
    )


class Counter(BaseEvalPlugin):
    def __init__(self):
        self.count = 0
        self.closed = False
        self.run_choices = []

    def bind_execution(self, context):
        self.context = context

    def before_evaluation(self, context):
        self.run_choices.append(context.rng.getrandbits(32))

    def on_resume(self, context):
        self.run_choices.append(context.rng.getrandbits(32))

    def on_turn_start(self, context, **kwargs):
        self.count += 1
        _active_session.set(self.context)

    def export_state(self):
        return {"version": 1, "count": self.count, "run_choices": self.run_choices}

    def restore_state(self, state):
        assert state["version"] == 1
        self.count = state["count"]
        self.run_choices = list(state["run_choices"])

    def cleanup(self):
        assert not self.closed
        self.closed = True


def registry(instances):
    def factory():
        instance = Counter()
        instances.append(instance)
        return instance

    manager = PluginManager(explicit=True)
    manager.register_factory(
        "counter", factory, stateful=True, fork_policy="copy", configuration={"version": 1}
    )
    return manager.seal()


def runner(root, adapter, instances, *, required_context=None):
    class BoundStore(LocalFileRunStore):
        def append_events(self, run_id, events, context=None):
            if required_context is not None:
                assert context == required_context, "recorder lost provider context"
            return super().append_events(run_id, events, context=context)

    store = BoundStore(root / "runs")
    artifacts = LocalFileArtifactStore(root / "artifacts")
    return DefaultRunner(
        run_store=store,
        artifact_store=artifacts,
        plugin_registry=registry(instances),
        adapters={"http": adapter},
    ), store


@pytest.mark.asyncio
@pytest.mark.parametrize("same_run_id", [False, True])
async def test_overlapping_handler_paths_keep_stores_plugins_endpoints_and_randomness(
    tmp_path, same_run_id, monkeypatch
):
    if same_run_id:
        monkeypatch.setenv("ASYNC_EVENTS", "true")
    path = tmp_path / "scenario.json"
    scenario(path)
    overlap = asyncio.Barrier(2)
    choices = {"alpha": [], "beta": []}
    instances = {"alpha": [], "beta": []}

    def transport(name, barrier):
        async def invoke(payload, endpoint, *, turn_ctx, **kwargs):
            assert endpoint == f"http://{name}.invalid/agent"
            assert turn_ctx.metadata["runtime_context"] == {"scope_id": name}
            choices[name].append(turn_ctx.rng.getrandbits(32))
            if barrier:
                await asyncio.wait_for(barrier.wait(), 10)
            return {"action": "final_answer", "summary": "ok", "message": "ok", "marker": name}

        return invoke

    runners = {
        name: runner(
            tmp_path / name,
            transport(name, overlap),
            instances[name],
            required_context={"scope_id": name},
        )
        for name in choices
    }
    seeds = {"alpha": 71, "beta": 112}
    before_rng, before_env = random.getstate(), dict(os.environ)

    def invocation(name):
        args = arguments(path, name, seeds[name])
        if same_run_id:
            args.run_id = "shared-logical-id"
        return args

    statuses = await asyncio.gather(
        *(
            handle_run(
                invocation(name),
                runtime_metadata={"runtime_context": {"scope_id": name}},
                runner=runners[name][0],
            )
            for name in choices
        )
    )
    assert statuses == [0, 0]
    assert random.getstate() == before_rng
    assert dict(os.environ) == before_env
    for name, (_, store) in runners.items():
        logical_id = "shared-logical-id" if same_run_id else name
        records = store.get_events(logical_id, offset=0, limit=100000)
        assert records
        assert {r["run_id"] for r in records} == {logical_id}
        assert [r["_seq"] for r in records] == list(range(1, len(records) + 1))
        assert records[-1]["event"] in {"run_end", "evaluator_finalization"}
        assert store.get_run("beta" if name == "alpha" else "alpha") is None
        assert all(p.closed for p in instances[name])
        overlapping = list(choices[name])
        choices[name].clear()
        baseline, _ = runner(
            tmp_path / (name + "-baseline"),
            transport(name, None),
            [],
            required_context={"scope_id": name},
        )
        assert (
            await handle_run(
                invocation(name),
                runtime_metadata={"runtime_context": {"scope_id": name}},
                runner=baseline,
            )
            == 0
        )
        assert choices[name] == overlapping


def test_explicit_registry_never_discovers_ambient_plugins_and_restores_declared_state():
    instances = []
    template = registry(instances)
    first = template.instantiate()
    first._managed["counter"].count = 9
    snapshot = first.snapshot(for_fork=True)
    second = first.clone_for_session()
    assert second.plugins[0] is not first.plugins[0]
    second.restore(json.loads(json.dumps(snapshot)))
    assert second.plugins[0].count == 9
    first.plugins[0].count = 11
    assert second.plugins[0].count == 9
    first.load_plugins(force=True)
    assert len(first.plugins) == 1
    first.close()
    second.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("borrowed", [False, True])
@pytest.mark.parametrize("failure", [False, True])
async def test_native_http_cancellation_closes_only_owned_resources(tmp_path, borrowed, failure):
    from aiohttp import web

    from eval_runner.adapters import http_adapter
    from eval_runner.adapters.common import AdapterSessionPool

    entered = {name: asyncio.Event() for name in ("cancel", "survive")}
    release = asyncio.Event()
    fail_release = asyncio.Event()

    async def respond(request):
        entered[request.match_info["name"]].set()
        if failure and request.match_info["name"] == "cancel":
            await fail_release.wait()
            return web.json_response({"error": "controlled failure"}, status=400)
        await release.wait()
        return web.json_response({"action": "final_answer", "summary": "ok", "message": "ok"})

    app = web.Application()
    app.router.add_post("/{name}", respond)
    server = web.AppRunner(app)
    await server.setup()
    site = web.TCPSite(server, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    path = tmp_path / "scenario.json"
    scenario(path)
    pools, instances, stores, tasks = {}, {}, {}, {}
    shared = AdapterSessionPool() if borrowed else None

    async def transport(payload, endpoint, *, turn_ctx, **kwargs):
        name = endpoint.rsplit("/", 1)[1]
        pools[name] = turn_ctx.session_pool
        return await http_adapter(payload, endpoint, session_pool=turn_ctx.session_pool)

    try:
        for name in entered:
            instances[name] = []
            executing, stores[name] = runner(tmp_path / name, transport, instances[name])
            executing.session_pool = shared
            args = arguments(path, name)
            args.agent = f"http://127.0.0.1:{port}/{name}"
            args.attempts = 1
            tasks[name] = asyncio.create_task(handle_run(args, runner=executing))
        await asyncio.wait_for(asyncio.gather(*(e.wait() for e in entered.values())), 15)
        if failure:
            fail_release.set()
            await asyncio.wait_for(tasks["cancel"], 15)
        else:
            tasks["cancel"].cancel()
            with pytest.raises(asyncio.CancelledError):
                await tasks["cancel"]
        assert pools["survive"].session is not None
        assert not pools["survive"].session.closed
        if not borrowed:
            assert pools["cancel"].session is None
        release.set()
        assert await asyncio.wait_for(tasks["survive"], 15) == 0
        for name, store in stores.items():
            records = store.get_events(name, limit=100000)
            assert records and {r["run_id"] for r in records} == {name}
            assert [r["_seq"] for r in records] == list(range(1, len(records) + 1))
            assert all(p.closed for p in instances[name])
        if borrowed:
            assert shared.session is not None and not shared.session.closed
        else:
            assert pools["survive"].session is None
    finally:
        release.set()
        fail_release.set()
        for task in tasks.values():
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
        if shared is not None:
            await shared.close()
        await server.cleanup()


@pytest.mark.asyncio
async def test_transport_failure_preserves_terminal_evidence_and_cleans_plugins(tmp_path):
    async def broken(*args, **kwargs):
        raise RuntimeError("controlled transport failure")

    path = tmp_path / "scenario.json"
    scenario(path)
    instances = []
    executing, store = runner(tmp_path, broken, instances)
    assert await handle_run(arguments(path, "failed"), runner=executing) == 0
    assert any(
        "controlled transport failure" in str(e) for e in store.get_events("failed", limit=100000)
    )
    events = store.get_events("failed", limit=100000)
    assert events[-1]["event"] in {"run_end", "evaluator_finalization"}
    assert all(p.closed for p in instances)


def test_rejects_shared_plugin_factories_and_undeclared_fork_state():
    instance = Counter()
    template = PluginManager(explicit=True)
    template.register_factory("shared", lambda: instance, stateful=True, fork_policy="reject")
    first = template.instantiate()
    with pytest.raises(RuntimeError, match="ReusedMutableInstance"):
        template.instantiate()
    with pytest.raises(RuntimeError, match="ForkUnsupported"):
        first.snapshot(for_fork=True)
    with pytest.raises(RuntimeError, match="DisallowsAdHocDiscovery"):
        first.load("does-not-exist.py")
    first.close()
    first.close()


@pytest.mark.asyncio
async def test_checkpoint_resume_reconstructs_plugins_rng_and_attempts_in_fresh_process(tmp_path):
    import subprocess
    import sys

    from eval_runner.reference.sqlite_checkpoint import SQLiteCheckpointStore
    from eval_runner.run_lifecycle import (
        RunLifecycleState,
        RunSuspendedForApproval,
        transition_run_lifecycle,
    )

    path = tmp_path / "scenario.json"
    scenario(path)
    instances, draws = [], []
    checkpoint_path = tmp_path / "checkpoint.json"

    async def suspend(payload, endpoint, *, turn_ctx, **kwargs):
        draws.append(turn_ctx.rng.getrandbits(32))
        session = next(
            p.context for p in reversed(instances) if hasattr(p.context, "plugin_manager")
        )
        request = session.approval_manager.create_durable_request(
            turn_index=0, action_payload={"operation": "reviewed"}, metadata={"task_id": "reply"}
        )
        state = executing.checkpoint_store.load("resumable", request.checkpoint_id)
        checkpoint_path.write_text(json.dumps(state), encoding="utf-8")
        transition_run_lifecycle(
            "resumable", RunLifecycleState.PAUSED_FOR_APPROVAL, run_store=store
        )
        raise RunSuspendedForApproval(
            "resumable", "reply", request.approval_token, checkpoint=state
        )

    executing, store = runner(tmp_path, suspend, instances)
    executing.checkpoint_store = SQLiteCheckpointStore(db_path=str(tmp_path / "checkpoints.db"))
    from eval_runner.reference.approval_store import SQLiteApprovalStore

    executing.approval_store = SQLiteApprovalStore(db_path=tmp_path / "approvals.db")
    args = arguments(path, "resumable", 73)
    assert await handle_run(args, runner=executing) == 0
    prefix = store.get_events("resumable", limit=100000)
    assert prefix and all(p.closed for p in instances)
    state = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    executing.approval_store.resolve_request(
        state["approval_token"], "APPROVED", decided_by="reviewer"
    )
    assert state["composition_state"]["plugins"]["plugins"]["counter"]["state"]["count"] == 1

    # Reject incompatible state before reopening the durable prefix or appending events.
    invalid = json.loads(json.dumps(state))
    invalid["composition_state"]["version"] = 999
    with pytest.raises(ValueError, match="CompositionAttemptMismatch"):
        await executing.run(
            json.loads(path.read_text(encoding="utf-8")),
            attempts=2,
            run_id="resumable",
            seed=73,
            metadata={"agent": args.agent, "protocol": "http", "execution_mode": "live"},
            resumption_checkpoint=invalid,
        )
    assert store.get_events("resumable", limit=100000) == prefix

    script = """
import asyncio, importlib, json, sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd() / 'tests/unit/core'))
m = importlib.import_module('test_explicit_execution_composition')
root = Path(sys.argv[1])
instances, draws = [], []
async def invoke(payload, endpoint, *, turn_ctx, **kwargs):
    draws.append(turn_ctx.rng.getrandbits(32))
    return {'action': 'final_answer', 'summary': 'ok', 'message': 'ok'}
executing, store = m.runner(root, invoke, instances)
from eval_runner.reference.approval_store import SQLiteApprovalStore
from eval_runner.reference.sqlite_checkpoint import SQLiteCheckpointStore
executing.approval_store = SQLiteApprovalStore(db_path=root / 'approvals.db')
executing.checkpoint_store = SQLiteCheckpointStore(db_path=str(root / 'checkpoints.db'))
state = json.loads((root / 'checkpoint.json').read_text(encoding='utf-8'))
scenario = json.loads((root / 'scenario.json').read_text(encoding='utf-8'))
result = asyncio.run(executing.run(scenario, attempts=2, run_id='resumable', seed=73,
    metadata=state['metadata'], resumption_checkpoint=state))
(root / 'resumed.json').write_text(json.dumps({
    'draws': draws, 'counts': [p.count for p in instances],
    'closed': [p.closed for p in instances],
    'run_choices': [p.run_choices for p in instances], 'result': str(result)}), encoding='utf-8')
"""
    # Blocking subprocess work runs off the event loop used by the test.
    completed = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", script, str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    resumed = json.loads((tmp_path / "resumed.json").read_text(encoding="utf-8"))

    def tuples(value):
        return tuple(tuples(v) for v in value) if isinstance(value, list) else value

    persisted_rng = random.Random()
    persisted_rng.setstate(tuples(next(iter(state["composition_state"]["node_rngs"].values()))))
    assert resumed["draws"][0] == persisted_rng.getrandbits(32)
    expected_run_rng = random.Random(73)
    assert resumed["run_choices"][0] == [
        expected_run_rng.getrandbits(32),
        expected_run_rng.getrandbits(32),
    ]
    assert all(resumed["closed"])
    assert 2 in resumed["counts"]  # restored count=1, next turn increments it
    records = store.get_events("resumable", limit=100000)
    assert records[: len(prefix)] == prefix
    assert [r["_seq"] for r in records] == list(range(1, len(records) + 1))
    assert records[-1]["event"] in {"run_end", "evaluator_finalization"}


@pytest.mark.asyncio
async def test_concurrent_dag_branches_and_declared_fork_state(tmp_path):
    path = tmp_path / "scenario.json"
    data = scenario(path)
    sibling = json.loads(json.dumps(data["workflow"]["nodes"][0]))
    sibling["id"] = "sibling"
    sibling["expected_outcome"][0]["oracle_id"] = "sibling-ok"
    data["workflow"]["nodes"].append(sibling)
    data["workflow"]["entry_nodes"] = ["reply", "sibling"]
    path.write_text(json.dumps(data), encoding="utf-8")
    instances, draws = [], {}
    fork_overlap = True

    async def invoke(payload, endpoint, *, turn_ctx, **kwargs):
        session = _active_session.get()
        before = turn_ctx.rng.getrandbits(32)
        await asyncio.sleep(0)
        after = turn_ctx.rng.getrandbits(32)
        key = f"{session.branch_id}:{turn_ctx.task_id}"
        draws.setdefault(key, []).append((before, after))
        if session.branch_id != "root":
            return {"action": "final_answer", "message": "ok"}
        parent = session.plugin_manager._managed["counter"]
        first = session.fork([], {}, branch_id=f"{turn_ctx.task_id}/declared-a")
        second = session.fork([], {}, branch_id=f"{turn_ctx.task_id}/declared-b")
        try:
            assert first.plugin_manager._managed["counter"] is not parent
            assert first.plugin_manager._managed["counter"].count == parent.count
            first.plugin_manager._managed["counter"].count += 20
            assert second.plugin_manager._managed["counter"].count == parent.count
            assert first.rng.getstate() != second.rng.getstate()
            with pytest.raises(ValueError, match="SandboxStateUnsupported"):
                session.fork([], {"foreign": "snapshot"})
            if fork_overlap:
                results = await asyncio.gather(
                    first.execute_tasks(session.attempt_number),
                    second.execute_tasks(session.attempt_number),
                )
                assert all(
                    r.get("status") not in {"failure", "failed"}
                    for branch in results
                    for r in branch
                )
            else:
                await first.execute_tasks(session.attempt_number)
                await second.execute_tasks(session.attempt_number)
        finally:
            first.plugin_manager.close()
            second.plugin_manager.close()
        return {"action": "final_answer", "message": "ok"}

    executing, _ = runner(tmp_path / "overlap", invoke, instances)
    assert await handle_run(arguments(path, "branches", 63), runner=executing) == 0
    overlapping = dict(draws)
    draws.clear()
    fork_overlap = False
    baseline, _ = runner(tmp_path / "baseline", invoke, instances)
    assert await handle_run(arguments(path, "branches", 63), runner=baseline) == 0
    assert draws == overlapping
    assert draws["root:reply"] != draws["root:sibling"]
    assert len(draws) == 10
    assert all(p.closed for p in instances)


@pytest.mark.asyncio
async def test_explicit_handler_rejects_ambient_cli_overrides_before_writes(tmp_path):
    path = tmp_path / "scenario.json"
    scenario(path)

    async def unused(*args, **kwargs):
        raise AssertionError("must not execute")

    executing, store = runner(tmp_path, unused, [])
    args = arguments(path, "unsupported")
    args.plugins = ["ambient.py"]
    assert await handle_run(args, runner=executing) == 1
    args.plugins = []
    args.run_log_dir = str(tmp_path / "foreign")
    assert await handle_run(args, runner=executing) == 1
    assert store.get_run("unsupported") is None


def test_partial_factory_construction_cleans_created_instances():
    instances = []
    template = registry(instances)
    template._sealed = False

    def unavailable():
        raise RuntimeError("factory unavailable")

    template.register_factory("unavailable", unavailable, stateful=False)
    with pytest.raises(RuntimeError, match="factory unavailable"):
        template.instantiate()
    assert len(instances) == 1 and instances[0].closed


@pytest.mark.asyncio
async def test_required_recorder_failure_preserves_prefix_and_other_store(tmp_path):
    path = tmp_path / "scenario.json"
    scenario(path)
    failed = asyncio.Event()

    class FailingStore(LocalFileRunStore):
        def append_events(self, run_id, events, context=None):
            if any(event.get("event") == "turn_start" for event in events):
                failed.set()
                raise OSError("controlled recorder failure")
            return super().append_events(run_id, events, context=context)

    async def invoke(payload, endpoint, **kwargs):
        await asyncio.wait_for(failed.wait(), 10)
        return {"action": "final_answer", "message": "ok"}

    bad_instances, good_instances = [], []
    bad, _ = runner(tmp_path / "bad", invoke, bad_instances)
    bad.run_store = FailingStore(tmp_path / "bad" / "runs")
    good, good_store = runner(tmp_path / "good", invoke, good_instances)
    statuses = await asyncio.gather(
        handle_run(arguments(path, "bad"), runner=bad),
        handle_run(arguments(path, "good"), runner=good),
    )
    assert statuses == [1, 0]
    prefix = bad.run_store.get_events("bad", limit=100000)
    assert prefix and {e["run_id"] for e in prefix} == {"bad"}
    assert not any(e["event"] == "evaluator_finalization" for e in prefix)
    assert good_store.get_run("bad") is None
    assert good_store.get_events("good", limit=100000)[-1]["event"] in {
        "run_end",
        "evaluator_finalization",
    }
    assert all(p.closed for p in bad_instances + good_instances)


@pytest.mark.asyncio
async def test_cleanup_failure_remains_observable_to_handler(tmp_path):
    path = tmp_path / "scenario.json"
    scenario(path)

    class CannotClose(Counter):
        def cleanup(self):
            super().cleanup()
            raise OSError("controlled cleanup failure")

    manager = PluginManager(explicit=True)
    manager.register_factory("cannot-close", CannotClose, stateful=True, fork_policy="copy")

    async def invoke(*args, **kwargs):
        return {"action": "final_answer", "message": "ok"}

    executing, _ = runner(tmp_path, invoke, [])
    executing.plugin_registry = manager.seal()
    assert await handle_run(arguments(path, "cannot-close"), runner=executing) == 1


def test_explicit_plugins_cannot_mutate_the_global_metric_registry():
    class DynamicMetrics(Counter):
        def on_discover_metrics(self, registry):
            raise AssertionError("global registration must not execute")

    template = PluginManager(explicit=True)
    template.register_factory("dynamic", DynamicMetrics, stateful=True, fork_policy="copy")
    active = template.seal().instantiate()
    try:
        with pytest.raises(RuntimeError, match="ExplicitMetricDiscoveryUnsupported"):
            active.trigger("on_discover_metrics", object())
    finally:
        active.close()
