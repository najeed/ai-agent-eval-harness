"""Real scoped providers: selected-store resume and single-owner consumption."""

from __future__ import annotations

import copy
import hashlib
from concurrent.futures import ThreadPoolExecutor

import pytest

from agentv_runtime.canonical import canonical_json_encode
from agentv_runtime.interfaces import ApprovalRequest
from agentv_runtime.scope import ScopeToken
from eval_runner.approval_validation import ApprovalValidationError, authorize_resume_invocation
from eval_runner.reference.approval_store import SQLiteApprovalStore
from eval_runner.reference.sqlite_checkpoint import SQLiteCheckpointStore
from eval_runner.session import SessionManager

SCOPE = ScopeToken.from_tags(
    dict(org_id="org", tenant_id="tenant", workspace_id="workspace", active_environment="test")
)


def providers(root, *, decision="APPROVED", overrides=None):
    root.mkdir(parents=True, exist_ok=True)
    approvals = SQLiteApprovalStore(db_path=root / "approvals.db")
    checkpoints = SQLiteCheckpointStore(db_path=str(root / "checkpoints.db"))
    state = {
        "evaluation_run_id": "run",
        "task_id": "gate",
        "approval_token": "same-token",
        "manifest_id": "manifest",
        "scope": dict(SCOPE.tags),
        "scope_digest": SCOPE.digest,
        "action_payload": {"operation": "reviewed"},
        "scenario_version_id": "scenario-sha",
        "composition_state": {"version": 1, "attempt_number": 2, "branch_id": "root"},
    }
    checkpoints.save("run", "checkpoint", state)
    request = ApprovalRequest(
        approval_token="same-token",
        run_id="run",
        scope=SCOPE.tags,
        checkpoint_id="checkpoint",
        manifest_id="manifest",
        status=decision,
        outbound_payload_hash="sha3_256:"
        + hashlib.sha3_256(canonical_json_encode(state["action_payload"])).hexdigest(),
        action_payload=state["action_payload"],
        metadata={"task_id": "gate", **(overrides or {})},
    )
    approvals.create_request(request)
    return approvals, checkpoints, state


def authorize(approvals, checkpoints, state, **kwargs):
    return authorize_resume_invocation(
        approval_store=approvals,
        checkpoint_store=checkpoints,
        run_id="run",
        token="same-token",
        checkpoint=state,
        scope=SCOPE,
        scenario_version_id="scenario-sha",
        **kwargs,
    )


def test_selected_store_conflicting_decisions_and_ambient_decoy(tmp_path, monkeypatch):
    accepted, checkpoints, state = providers(tmp_path / "accepted")
    rejected, other_checkpoints, other_state = providers(tmp_path / "rejected", decision="REJECTED")
    decoy, _, _ = providers(tmp_path / "ambient")
    from agentv_runtime.discovery import reset_extensions, set_extension

    set_extension("approval_stores", decoy)
    try:
        with pytest.raises(ApprovalValidationError):
            authorize(rejected, other_checkpoints, other_state)
        proof = authorize(accepted, checkpoints, state)
        assert (
            proof.for_gate(
                store=accepted,
                run_id="run",
                scope=SCOPE,
                checkpoint=state,
                task_id="gate",
                attempt=2,
                branch="root",
            ).status
            == "APPROVED"
        )
        assert not decoy.get_request("same-token", scope=SCOPE).metadata.get("consumption")
        # Both session gate checks recognize their own successful consumption.
        session = object.__new__(SessionManager)
        session._resume_authorization = proof
        session.approval_manager = type(
            "Manager", (), {"approval_store": accepted, "scope": SCOPE}
        )()
        session.run_id = "run"
        session.resumption_token = "same-token"
        session.resumption_checkpoint = state
        session.attempt_number = 2
        session.branch_id = "root"
        session._approved_gates = set()
        assert session._resume_approval_for_gate("gate").status == "APPROVED"
        assert (
            session._should_enforce_hitl_gate({"id": "gate", "interaction_mode": "manual_approval"})
            is False
        )
        with pytest.raises(ApprovalValidationError, match="Replay"):
            authorize(accepted, checkpoints, state)
        with pytest.raises(ApprovalValidationError, match="Owner"):
            proof.for_gate(
                store=decoy,
                run_id="run",
                scope=SCOPE,
                checkpoint=state,
                task_id="gate",
                attempt=2,
                branch="root",
            )
        with pytest.raises(ApprovalValidationError, match="Branch"):
            proof.for_gate(
                store=accepted,
                run_id="run",
                scope=SCOPE,
                checkpoint=state,
                task_id="gate",
                attempt=2,
                branch="fork",
            )
    finally:
        reset_extensions("approval_stores")


@pytest.mark.parametrize(
    "field,value",
    [
        ("evaluation_run_id", "foreign"),
        ("scope_digest", "foreign"),
        ("task_id", "foreign"),
        ("approval_token", "foreign"),
        ("manifest_id", "foreign"),
        ("action_payload", {"operation": "foreign"}),
        ("scenario_version_id", "foreign"),
    ],
)
def test_incorrect_binding_fails_before_consumption(tmp_path, field, value):
    approvals, checkpoints, state = providers(tmp_path)
    wrong = copy.deepcopy(state)
    wrong[field] = value
    with pytest.raises(ApprovalValidationError):
        authorize(approvals, checkpoints, wrong)
    assert not approvals.get_request("same-token", scope=SCOPE).metadata.get("consumption")


@pytest.mark.parametrize(
    "metadata",
    [
        {"expires_at": 1},
        {"revocation": {"reason": "revoked"}},
        {"consumption": {"authorization_id": "another"}},
    ],
)
def test_expired_revoked_and_other_consumption_are_rejected(tmp_path, metadata):
    approvals, checkpoints, state = providers(tmp_path, overrides=metadata)
    with pytest.raises(ApprovalValidationError):
        authorize(approvals, checkpoints, state)


def test_concurrent_resume_consumes_at_most_once(tmp_path):
    approvals, checkpoints, state = providers(tmp_path)
    # Independent provider instances share the actual file transaction lock.
    other = SQLiteApprovalStore(db_path=tmp_path / "approvals.db")

    def attempt(store):
        try:
            return authorize(store, checkpoints, state)
        except ApprovalValidationError:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(attempt, [approvals, other]))
    assert sum(outcome is not None for outcome in outcomes) == 1
    receipt = approvals.get_request("same-token", scope=SCOPE).metadata["consumption"]
    assert receipt["authorization_id"]
    # An unrelated later failure never unspends the durable grant.
    with pytest.raises(ApprovalValidationError):
        authorize(approvals, checkpoints, state)


def test_selected_provider_missing_or_error_never_falls_back(tmp_path):
    _, checkpoints, state = providers(tmp_path)

    class Missing:
        def get_request(self, token, *, scope):
            assert scope == SCOPE
            return None

    with pytest.raises(ApprovalValidationError):
        authorize(Missing(), checkpoints, state)

    class Failed:
        def get_request(self, token, *, scope):
            raise OSError("selected provider unavailable")

    with pytest.raises(OSError):
        authorize(Failed(), checkpoints, state)


@pytest.mark.asyncio
async def test_real_overlapping_attempts_and_forks_keep_captured_providers_during_updates(tmp_path):
    import asyncio

    from eval_runner.handlers.evaluation import handle_run
    from tests.unit.core.test_explicit_execution_composition import arguments, runner, scenario

    path = tmp_path / "scenario.json"
    scenario(path)
    stores = {
        name: providers(tmp_path / name, decision=decision)
        for name, decision in (("alpha", "APPROVED"), ("beta", "REJECTED"))
    }
    barrier = asyncio.Barrier(2)
    instances = {"alpha": [], "beta": []}
    engines = {}
    calls = {"alpha": 0, "beta": 0}

    def transport(name):
        async def invoke(payload, endpoint, *, turn_ctx, **kwargs):
            calls[name] += 1
            session = next(
                plugin.context
                for plugin in reversed(instances[name])
                if hasattr(plugin.context, "plugin_manager")
            )
            approvals, checkpoints, _ = stores[name]
            assert session.approval_manager.approval_store is approvals
            assert session.checkpoint_manager.store is checkpoints
            child = session.fork([], {}, branch_id="inspection")
            try:
                assert child.approval_manager.approval_store is approvals
                assert child.checkpoint_manager.store is checkpoints
            finally:
                child.plugin_manager.close()
            foreign = stores["beta" if name == "alpha" else "alpha"]
            engines[name].set_dependency_graph(
                approval_store=foreign[0], checkpoint_store=foreign[1]
            )
            await asyncio.wait_for(barrier.wait(), 10)
            assert session.approval_manager.approval_store is approvals
            return {"action": "final_answer", "message": "ok"}

        return invoke

    for name in stores:
        engine, _ = runner(tmp_path / (name + "-execution"), transport(name), instances[name])
        engine.set_dependency_graph(
            approval_store=stores[name][0], checkpoint_store=stores[name][1]
        )
        engines[name] = engine
    assert await asyncio.gather(
        *(
            handle_run(
                arguments(path, name),
                runtime_metadata={"runtime_context": dict(SCOPE.tags)},
                runner=engines[name],
            )
            for name in stores
        )
    ) == [0, 0]
    assert calls == {"alpha": 2, "beta": 2}
    assert stores["alpha"][0].get_request("same-token", scope=SCOPE).status == "APPROVED"
    assert stores["beta"][0].get_request("same-token", scope=SCOPE).status == "REJECTED"


@pytest.mark.asyncio
async def test_cancelled_run_leaves_borrowed_approval_checkpoint_providers_usable(tmp_path):
    import asyncio

    from eval_runner.handlers.evaluation import handle_run
    from tests.unit.core.test_explicit_execution_composition import arguments, runner, scenario

    path = tmp_path / "scenario.json"
    scenario(path)
    entered = {name: asyncio.Event() for name in ("alpha", "beta")}
    release = asyncio.Event()
    providers_by_name = {name: providers(tmp_path / name) for name in entered}
    engines = {}
    instances = {name: [] for name in entered}

    def transport(name):
        async def invoke(payload, endpoint, *, turn_ctx, **kwargs):
            entered[name].set()
            if name == "alpha":
                await asyncio.Event().wait()
            await release.wait()
            assert (
                providers_by_name[name][0].get_request("same-token", scope=SCOPE).status
                == "APPROVED"
            )
            assert providers_by_name[name][1].load("run", "checkpoint") is not None
            return {"action": "final_answer", "message": "ok"}

        return invoke

    for name in entered:
        engines[name], _ = runner(
            tmp_path / (name + "-execution"), transport(name), instances[name]
        )
        engines[name].set_dependency_graph(
            approval_store=providers_by_name[name][0], checkpoint_store=providers_by_name[name][1]
        )
    tasks = {
        name: asyncio.create_task(
            handle_run(
                arguments(path, name),
                runtime_metadata={"runtime_context": dict(SCOPE.tags)},
                runner=engines[name],
            )
        )
        for name in entered
    }
    await asyncio.wait_for(
        asyncio.gather(*(event.wait() for event in entered.values())), timeout=60
    )
    tasks["alpha"].cancel()
    with pytest.raises(asyncio.CancelledError):
        await tasks["alpha"]
    release.set()
    assert await tasks["beta"] == 0
    for approvals, checkpoints, _ in providers_by_name.values():
        assert approvals.get_request("same-token", scope=SCOPE).status == "APPROVED"
        assert checkpoints.load("run", "checkpoint") is not None


def test_verified_scope_rejects_unscoped_approval_and_checkpoint_before_consumption(tmp_path):
    from unittest.mock import patch

    from tests.approval_fixtures import bound_resume

    binding = bound_resume(tmp_path, run_id="scoped-invocation")
    # Even a provider that returns an unscoped row must not grant a scoped run.
    with (
        patch.object(binding.approvals, "get_request", return_value=binding.request),
        patch.object(binding.approvals, "consume_request") as consume,
    ):
        with pytest.raises(ApprovalValidationError, match="ApprovalScopeMismatch"):
            authorize_resume_invocation(
                approval_store=binding.approvals,
                checkpoint_store=binding.checkpoints,
                run_id="scoped-invocation",
                token=binding.request.approval_token,
                checkpoint=binding.state,
                scope=SCOPE,
            )
        consume.assert_not_called()
    assert (
        "consumption" not in binding.approvals.get_request(binding.request.approval_token).metadata
    )


@pytest.mark.parametrize("defect", [None, "foreign-case", "foreign-scope", "expired"])
def test_rejected_decision_is_separate_one_time_terminal_authority(tmp_path, defect):
    from eval_runner.approval_validation import authorize_rejection_invocation

    approvals, checkpoints, state = providers(
        tmp_path, decision="REJECTED", overrides={"expires_at": 1} if defect == "expired" else None
    )
    check = copy.deepcopy(state)
    if defect == "foreign-case":
        check["task_id"] = "other"
    scope = (
        ScopeToken.from_tags({**dict(SCOPE.tags), "tenant_id": "other"})
        if defect == "foreign-scope"
        else SCOPE
    )

    def reject():
        return authorize_rejection_invocation(
            approval_store=approvals,
            checkpoint_store=checkpoints,
            run_id="run",
            token="same-token",
            checkpoint=check,
            scope=scope,
            scenario_version_id="scenario-sha",
        )

    if defect:
        with pytest.raises(ApprovalValidationError):
            reject()
        assert not approvals.get_request("same-token", scope=SCOPE).metadata.get(
            "rejection_consumption"
        )
    else:
        proof = reject()
        assert not hasattr(proof, "for_gate")
        assert proof._request.metadata["rejection_consumption"]["finalization_id"]
        assert "consumption" not in proof._request.metadata
        with pytest.raises(ApprovalValidationError):
            reject()
        with pytest.raises(ApprovalValidationError):
            authorize(approvals, checkpoints, state)
