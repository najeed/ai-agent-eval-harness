"""Real scoped handler/session resume binds historical desired and effective settings."""

import copy
import hashlib
import json

import pytest

from agentv_runtime.config import ConfigResolver
from agentv_runtime.scope import ScopeToken
from eval_runner.handlers.evaluation import handle_run
from eval_runner.reference.approval_store import SQLiteApprovalStore
from eval_runner.reference.sqlite_checkpoint import SQLiteCheckpointStore
from eval_runner.run_lifecycle import (
    RunLifecycleState,
    RunSuspendedForApproval,
    transition_run_lifecycle,
)
from eval_runner.services.config_revision import ConfigurationRevisionService
from tests.unit.core.test_explicit_execution_composition import arguments, runner, scenario

TAGS = dict(org_id="org", tenant_id="tenant", workspace_id="workspace", active_environment="test")
SCOPE = ScopeToken.from_tags(TAGS)


def revision(service, enabled):
    document = {"enabled": enabled}
    fingerprint = hashlib.sha3_256(
        json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return service.accept_revision(
        TAGS,
        fingerprint,
        target_instances=["node"],
        metadata={"document_key": "managed", "document_payload": document},
    )


@pytest.fixture
async def paused(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTV_WORKER_INSTANCE_ID", "node")
    path = tmp_path / "scenario.json"
    raw = scenario(path)
    path.write_text(json.dumps(raw), encoding="utf-8")
    instances, checkpoint, phase = [], {}, {"paused": False, "resumed_calls": 0}
    service = ConfigurationRevisionService(tmp_path / "revisions")
    original_revision = revision(service, True)

    async def transport(*args, **kwargs):
        if not phase["paused"]:
            phase["paused"] = True
            session = next(
                item.context
                for item in reversed(instances)
                if hasattr(item.context, "approval_manager")
            )
            request = session.approval_manager.create_durable_request(
                turn_index=0,
                action_payload={"operation": "reviewed"},
                metadata={"task_id": "reply"},
            )
            state = executing.checkpoint_store.load("managed-resume", request.checkpoint_id)
            checkpoint.update(copy.deepcopy(state))
            transition_run_lifecycle(
                "managed-resume",
                RunLifecycleState.PAUSED_FOR_APPROVAL,
                run_store=store,
                context=TAGS,
            )
            raise RunSuspendedForApproval(
                "managed-resume", "reply", request.approval_token, checkpoint=state
            )
        phase["resumed_calls"] += 1
        return {"action": "final_answer", "message": "ok", "summary": "ok"}

    executing, store = runner(tmp_path, transport, instances)
    executing.revision_service = service
    executing.approval_store = SQLiteApprovalStore(db_path=tmp_path / "approvals.db")
    executing.checkpoint_store = SQLiteCheckpointStore(db_path=str(tmp_path / "checkpoints.db"))
    args = arguments(path, "managed-resume", 73)
    args.attempts = 1
    assert await handle_run(args, runtime_metadata={"runtime_context": TAGS}, runner=executing) == 0
    assert checkpoint.get("approval_token")
    original_manifest = copy.deepcopy(store.get_manifest(args.run_id, context=TAGS))
    newer = revision(service, False)
    service.record_instance_observation(TAGS, newer.revision_id, "node", newer.desired_fingerprint)
    return dict(
        executing=executing,
        store=store,
        checkpoint=checkpoint,
        raw=raw,
        service=service,
        original=original_revision,
        newer=newer,
        manifest=original_manifest,
        phase=phase,
    )


async def resume(paused, token=None):
    return await paused["executing"].run(
        paused["raw"],
        attempts=1,
        run_id="managed-resume",
        seed=73,
        metadata=paused["checkpoint"]["metadata"],
        resumption_checkpoint=copy.deepcopy(paused["checkpoint"]),
        resumption_token=token or paused["checkpoint"]["approval_token"],
    )


def approve(paused, status="APPROVED"):
    paused["executing"].approval_store.resolve_request(
        paused["checkpoint"]["approval_token"],
        status,
        decided_by="reviewer",
        scope=SCOPE,
    )


@pytest.mark.asyncio
async def test_resume_uses_original_binding_without_reactivating_it(paused):
    approve(paused)
    result = await resume(paused)
    assert result is not None
    assert paused["phase"]["resumed_calls"] == 1
    assert paused["service"].get_active_revision(TAGS).revision_id == paused["newer"].revision_id
    current = paused["store"].get_manifest("managed-resume", context=TAGS)
    assert current["execution_manifest"] == paused["manifest"]["execution_manifest"]
    binding = current["execution_manifest"]["metadata"]["config_revision"]
    assert binding["revision_id"] == paused["original"].revision_id
    request = paused["executing"].approval_store.get_request(
        paused["checkpoint"]["approval_token"],
        scope=SCOPE,
    )
    assert request.status == "APPROVED"
    assert request.metadata["consumption"]["run_id"] == "managed-resume"
    assert request.metadata["consumption"]["authorization_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("authorization", ["pending", "rejected", "foreign-token"])
async def test_invalid_authorization_has_zero_shared_configuration_mutations(paused, authorization):
    from eval_runner.approval_validation import ApprovalValidationError

    if authorization == "rejected":
        approve(paused, "REJECTED")
    elif authorization == "foreign-token":
        approve(paused)
    before = [record.to_dict() for record in paused["service"].list_revisions(TAGS)]
    with pytest.raises(ApprovalValidationError):
        await resume(paused, token="foreign-token" if authorization == "foreign-token" else None)
    assert [record.to_dict() for record in paused["service"].list_revisions(TAGS)] == before
    assert paused["service"].get_active_revision(TAGS).revision_id == paused["newer"].revision_id
    assert paused["phase"]["resumed_calls"] == 0


@pytest.mark.asyncio
async def test_missing_selected_revision_rejects_without_current_head_fallback(paused, tmp_path):
    approve(paused)
    paused["executing"].revision_service = ConfigurationRevisionService(tmp_path / "other-store")
    with pytest.raises(RuntimeError, match="ScopedConfigurationAdoptionFailed"):
        await resume(paused)
    assert (
        paused["executing"]
        .approval_store.get_request(paused["checkpoint"]["approval_token"], scope=SCOPE)
        .status
        == "APPROVED"
    )
    assert paused["phase"]["resumed_calls"] == 0


@pytest.mark.asyncio
async def test_post_consumption_drift_retains_consumption_and_durable_reconciliation(
    paused, monkeypatch
):
    from eval_runner import approval_validation

    approve(paused)
    state = {"authorized": False}

    class Resolver:
        resolve = ConfigResolver.resolve

        @staticmethod
        def resolve_detailed(**kwargs):
            detailed = ConfigResolver.resolve_detailed(**kwargs)
            if state["authorized"]:
                detailed.effective_snapshot.timeout_seconds += 1
                detailed.snapshot_fingerprint = detailed.effective_snapshot.config_hash
            return detailed

    owner = approval_validation.authorize_resume_invocation

    def authorize(**kwargs):
        proof = owner(**kwargs)
        state["authorized"] = True
        return proof

    paused["executing"].set_dependency_graph(config_resolver=Resolver())
    monkeypatch.setattr(approval_validation, "authorize_resume_invocation", authorize)
    with pytest.raises(RuntimeError, match="ScopedConfigurationAdoptionFailed") as failure:
        await resume(paused)
    assert failure.value.recovery_evidence["authorization_consumed"] is True
    assert (
        failure.value.recovery_evidence["expected_effective_hash"]
        != failure.value.recovery_evidence["actual_effective_hash"]
    )
    request = paused["executing"].approval_store.get_request(
        paused["checkpoint"]["approval_token"],
        scope=SCOPE,
    )
    assert request.status == "APPROVED"
    assert request.metadata["consumption"]["run_id"] == "managed-resume"
    assert request.metadata["consumption"]["authorization_id"]
    assert paused["phase"]["resumed_calls"] == 0
    assert paused["service"].get_active_revision(TAGS).revision_id == paused["newer"].revision_id
    from pathlib import Path

    assert not hasattr(failure.value, "evidence_error")
    recovery = json.loads(Path(failure.value.recovery_locator).read_text(encoding="utf-8"))
    assert recovery["configuration_reconciliation"] == failure.value.recovery_evidence
    assert recovery["execution_manifest"] == paused["manifest"]["execution_manifest"]
    assert (
        paused["store"].get_manifest("managed-resume", context=TAGS)["execution_manifest"]
        == paused["manifest"]["execution_manifest"]
    )
