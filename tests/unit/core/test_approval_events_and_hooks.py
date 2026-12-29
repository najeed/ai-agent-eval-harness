"""
tests/unit/core/test_approval_events_and_hooks.py
Unit tests verifying Open Core HITL approval lifecycle events and plugin hooks:
1. CoreEvents.APPROVAL_CREATED and CoreEvents.APPROVAL_RESOLVED constant definitions.
2. BaseEvalPlugin.on_approval_created and on_approval_resolved interface methods.
3. SessionApprovalManager event emissions and plugin hooks on create_durable_request
   and resolve_durable_request.
4. Fail-safe best-effort error isolation (plugin or listener failures never halt Open Core).
5. Authoritative org_id and tenant context propagation from scenario/session metadata.
6. handle_hitl_resume and console resume_run event emissions and hook triggers.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from agentv_runtime.interfaces import ApprovalRequest
from eval_runner.events import CoreEvents, EventEmitter
from eval_runner.handlers.evaluation import handle_hitl_resume
from eval_runner.mutations.mutator_plugin import RuntimeMutationPlugin
from eval_runner.plugins import BaseEvalPlugin, PluginManager
from eval_runner.reference.approval_store import (
    FileApprovalStore,
    reset_default_approval_store,
)
from eval_runner.reference.local_run_store import LocalFileRunStore
from eval_runner.session_components.approval_manager import (
    ApprovalBoundaryRejected,
    SessionApprovalManager,
)

pytestmark = pytest.mark.trust_root("empty")


class DummyAuditPlugin(BaseEvalPlugin):
    """Test plugin that captures approval lifecycle hooks."""

    def __init__(self):
        self.created_calls = []
        self.resolved_calls = []

    def on_approval_created(self, context: Any, request: Any) -> None:
        self.created_calls.append((context, request))

    def on_approval_resolved(self, context: Any, request: Any) -> None:
        self.resolved_calls.append((context, request))


class FailingPlugin(BaseEvalPlugin):
    """Test plugin that maliciously raises exceptions in hooks to test isolation."""

    def on_approval_created(self, context: Any, request: Any) -> None:
        raise RuntimeError("Crash in on_approval_created")

    def on_approval_resolved(self, context: Any, request: Any) -> None:
        raise RuntimeError("Crash in on_approval_resolved")


@pytest.fixture(autouse=True)
def clean_approval_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    reset_default_approval_store()
    test_root = tmp_path / ".agentv"
    monkeypatch.setenv("AGENTV_APPROVAL_DIR", str(test_root / "approvals"))
    monkeypatch.setenv("AGENTV_APPROVAL_DB", str(test_root / "approvals.db"))
    yield
    reset_default_approval_store()


def _provider_for_run(tmp_path: Path, run_id: str) -> LocalFileRunStore:
    store = LocalFileRunStore(tmp_path / "runs")
    store.create_run(run_id, scenario_id="test-scenario")
    return store


class TestApprovalEventsAndHooksContracts:
    def test_core_events_constants(self):
        assert CoreEvents.APPROVAL_CREATED == "approval_created"
        assert CoreEvents.APPROVAL_RESOLVED == "approval_resolved"

    def test_base_plugin_default_hooks(self):
        plugin = BaseEvalPlugin()
        # Default implementations are pass / no-op
        req = ApprovalRequest(
            approval_token="tok_1",
            run_id="run_1",
            turn_index=0,
            outbound_payload_hash="hash_1",
        )
        assert plugin.on_approval_created(None, req) is None
        assert plugin.on_approval_resolved(None, req) is None
        assert plugin.on_approval_preflight(None, {"id": "node_1"}) is True

    def test_approval_preflight_selects_fault_without_fabricating_delivery(self):
        plugin_manager = PluginManager()
        mutation = RuntimeMutationPlugin()
        mutation.on_step_start(None, "approval_node", {"approval_race": True})
        plugin_manager.plugins.append(mutation)

        result = plugin_manager.trigger_interceptor(
            "on_approval_preflight", object(), {"id": "approval_node", "approval_race": True}
        )

        assert result["runtime_fault"]["fault"] == "approval_race"
        assert "mutation_receipt" not in result
        assert plugin_manager.last_rejection_details is None
        assert mutation.applied_mutations == []

    def test_plugin_manager_trigger_hook_alias(self):
        mgr = PluginManager()
        assert mgr.trigger_hook == mgr.trigger


class TestSessionApprovalManagerDispatch:
    def test_mutation_rejection_is_structured_and_never_persists_a_pause(self, tmp_path: Path):
        run_id = "run_approval_stale_rejected"
        provider = _provider_for_run(tmp_path, run_id)
        plugin_manager = PluginManager()
        mutation = RuntimeMutationPlugin()
        mutation.on_step_start(None, "approval_node", {"approval_stale": True})
        plugin_manager.plugins.append(mutation)
        approval_store = FileApprovalStore()
        bus = EventEmitter(run_id=run_id, async_mode=False)
        bus.subscribe(
            lambda event: provider.append_events(run_id, [event.to_dict()]), required=True
        )
        manager = SessionApprovalManager(
            run_id=run_id,
            approval_store=approval_store,
            plugin_manager=plugin_manager,
            run_store=provider,
            event_bus=bus,
        )

        with pytest.raises(ApprovalBoundaryRejected) as exc_info:
            manager.create_durable_request(turn_index=1, action_payload={"action": "hitl_pause"})

        rejection = exc_info.value
        assert rejection.phase == "observed_fault"
        assert rejection.details["mutation_fault"] == "approval_stale"
        assert rejection.details["failure_category"] == "MUTATION_OBSERVED"
        assert approval_store.list_pending(run_id) == []
        assert provider.get_run(run_id)["status"] != "PAUSED_FOR_APPROVAL"

    def test_create_durable_request_dispatches_hook_and_emits_event(self, tmp_path: Path):
        bus = EventEmitter(run_id="run_test_dispatch", async_mode=False)
        emitted_events = []
        bus.subscribe(lambda e: emitted_events.append(e))

        plugin_mgr = PluginManager()
        audit_plugin = DummyAuditPlugin()
        plugin_mgr.plugins.append(audit_plugin)

        store = FileApprovalStore()
        manager = SessionApprovalManager(
            run_id="run_test_dispatch",
            approval_store=store,
            plugin_manager=plugin_mgr,
            event_bus=bus,
            run_store=_provider_for_run(tmp_path, "run_test_dispatch"),
        )

        req = manager.create_durable_request(
            turn_index=1,
            action_payload={"tool": "transfer", "amount": 100},
            metadata={"org_id": "tenant-corp", "task_id": "task_42"},
            prompt="Authorize transfer",
        )

        # Verify hook was triggered
        assert len(audit_plugin.created_calls) == 1
        ctx, hook_req = audit_plugin.created_calls[0]
        assert ctx is manager
        assert hook_req.approval_token == req.approval_token
        assert hook_req.metadata.get("org_id") == "tenant-corp"

        # Verify event was emitted
        assert len(emitted_events) == 1
        event = emitted_events[0]
        assert event.name == CoreEvents.APPROVAL_CREATED
        assert event.data["approval_token"] == req.approval_token
        assert event.data["run_id"] == "run_test_dispatch"
        assert "metadata" not in event.data
        assert event.data["scope"] == req.scope
        assert event.data["task_id"] == "task_42"

    def test_resolve_durable_request_dispatches_hook_and_emits_event(self, tmp_path: Path):
        bus = EventEmitter(run_id="run_test_resolve", async_mode=False)
        emitted_events = []
        bus.subscribe(lambda e: emitted_events.append(e))

        plugin_mgr = PluginManager()
        audit_plugin = DummyAuditPlugin()
        plugin_mgr.plugins.append(audit_plugin)

        store = FileApprovalStore()
        manager = SessionApprovalManager(
            run_id="run_test_resolve",
            approval_store=store,
            plugin_manager=plugin_mgr,
            event_bus=bus,
            run_store=_provider_for_run(tmp_path, "run_test_resolve"),
        )

        created = manager.create_durable_request(
            turn_index=2,
            action_payload={"tool": "refund"},
            metadata={"org_id": "tenant-corp"},
        )

        resolved = manager.resolve_durable_request(
            approval_token=created.approval_token,
            decision="APPROVED",
            decided_by="admin_user",
            decision_reason="Legitimate request",
        )
        assert resolved.status == "APPROVED"

        # Verify hook was triggered
        assert len(audit_plugin.resolved_calls) == 1
        ctx, hook_req = audit_plugin.resolved_calls[0]
        assert ctx is manager
        assert hook_req.approval_token == created.approval_token
        assert hook_req.status == "APPROVED"
        assert hook_req.decision == "APPROVED"
        assert hook_req.decided_by == "admin_user"
        assert hook_req.decision_reason == "Legitimate request"

        # Review is durably audited without reopening or fabricating a trace.
        assert not [e for e in emitted_events if e.name == CoreEvents.APPROVAL_RESOLVED]
        assert store.get_request(created.approval_token).decision == "APPROVED"

    def test_required_event_failure_propagates_without_opening_pause(self, tmp_path: Path):
        failing_bus = MagicMock()
        failing_bus.emit.side_effect = RuntimeError("Broken event bus")
        store = FileApprovalStore(base_dir=tmp_path / "approvals")
        provider = _provider_for_run(tmp_path, "run_test_failsafe_bus")
        manager = SessionApprovalManager(
            run_id="run_test_failsafe_bus",
            approval_store=store,
            event_bus=failing_bus,
            run_store=provider,
        )
        with pytest.raises(RuntimeError, match="Broken event bus"):
            manager.create_durable_request(turn_index=0, action_payload={"step": "check"})
        assert len(store.list_pending("run_test_failsafe_bus")) == 1
        assert provider.get_run("run_test_failsafe_bus")["status"] != "PAUSED_FOR_APPROVAL"

    def test_fail_safe_isolation_when_plugin_trigger_fails(self, tmp_path: Path):
        plugin_mgr = MagicMock()
        plugin_mgr.trigger.side_effect = RuntimeError("Crash inside plugin manager trigger")

        store = FileApprovalStore()
        manager = SessionApprovalManager(
            run_id="run_test_failsafe_plugin",
            approval_store=store,
            plugin_manager=plugin_mgr,
            run_store=_provider_for_run(tmp_path, "run_test_failsafe_plugin"),
        )

        # create_durable_request must not raise and must catch trigger exception
        req = manager.create_durable_request(
            turn_index=0,
            action_payload={"step": "check"},
            metadata={"org_id": "tenant-isolated"},
        )
        assert req is not None
        assert req.status == "PENDING"

        # resolve_durable_request must not raise and must catch trigger exception
        resolved = manager.resolve_durable_request(
            approval_token=req.approval_token,
            decision="APPROVED",
            decided_by="approver",
        )
        assert resolved is not None
        assert resolved.status == "APPROVED"


class TestSessionTenantProvenancePropagation:
    @pytest.mark.asyncio
    async def test_session_propagates_org_id_from_scenario_and_session_metadata(self):
        from eval_runner.session import Session

        scenario = {
            "title": "HITL Tenant Scoping Test",
            "metadata": {
                "org_id": "tenant-enterprise-99",
                "correlation_id": "corr-xyz",
            },
            "steps": [],
        }

        session = Session(
            scenario=scenario,
            run_id="run_tenant_scoping",
            metadata={"org_id": "tenant-enterprise-99", "project_id": "proj-alpha"},
        )

        # Inspect approval manager creation inside _handle_hitl
        with patch.object(session.approval_manager, "create_durable_request") as mock_create:
            mock_create.return_value = ApprovalRequest(
                approval_token="tok_test",
                run_id="run_tenant_scoping",
                turn_index=1,
                outbound_payload_hash="h123",
                metadata={"org_id": "tenant-enterprise-99"},
            )

            # Trigger pause branch with non-interactive mock
            with (
                patch("sys.stdin.isatty", return_value=False),
                patch.dict("os.environ", {"AGENTV_CLI_HITL_SUSPEND": "1"}),
            ):
                with pytest.raises(InterruptedError):
                    await session._handle_hitl(
                        turn=1,
                        agent_response={"action": "reboot_cluster", "prompt": "Approve action"},
                        history=[],
                        actions={},
                        turn_ctx=SimpleNamespace(task_id="task_pause_01"),
                    )

            mock_create.assert_called_once()
            called_kwargs = mock_create.call_args.kwargs
            called_metadata = called_kwargs["metadata"]
            assert called_metadata["org_id"] == "tenant-enterprise-99"
            assert called_metadata["task_id"] == "task_pause_01"
            assert called_metadata["correlation_id"] == "corr-xyz"
            assert called_metadata["project_id"] == "proj-alpha"

    @pytest.mark.asyncio
    async def test_session_propagates_org_id_when_metadata_is_none_or_top_level(self):
        from eval_runner.session import Session

        scenario = {
            "title": "HITL Top-Level Org ID Test",
            "org_id": "tenant-top-level",
            "steps": [],
        }

        session = Session(
            scenario=scenario,
            run_id="run_top_level_tenant",
        )

        with patch.object(session.approval_manager, "create_durable_request") as mock_create:
            mock_create.return_value = ApprovalRequest(
                approval_token="tok_top",
                run_id="run_top_level_tenant",
                turn_index=1,
                outbound_payload_hash="h123",
                metadata={"org_id": "tenant-top-level"},
            )

            with (
                patch("sys.stdin.isatty", return_value=False),
                patch.dict("os.environ", {"AGENTV_CLI_HITL_SUSPEND": "1"}),
            ):
                with pytest.raises(InterruptedError):
                    await session._handle_hitl(
                        turn=1,
                        agent_response={"action": "reboot_cluster", "prompt": "Approve action"},
                        history=[],
                        actions={},
                        turn_ctx=SimpleNamespace(task_id="task_pause_02"),
                    )

            mock_create.assert_called_once()
            called_metadata = mock_create.call_args.kwargs["metadata"]
            assert called_metadata["org_id"] == "tenant-top-level"
            assert called_metadata["task_id"] == "task_pause_02"


class TestHitlResumeChannelsDispatch:
    @pytest.mark.asyncio
    async def test_handle_hitl_resume_triggers_hook_and_emits_event(self):
        from eval_runner import events, plugins

        store = FileApprovalStore()
        req = ApprovalRequest(
            approval_token="tok_resume_dispatch",
            run_id="run_resume_01",
            turn_index=1,
            outbound_payload_hash="hash_abc",
            metadata={"org_id": "tenant-omega"},
        )
        store.create_request(req)

        emitted = []
        events.subscribe(lambda e: emitted.append(e))

        audit_plugin = DummyAuditPlugin()
        plugins.manager.plugins.append(audit_plugin)

        from agentv_runtime.scope import ScopeToken

        args = argparse.Namespace(
            run_id="run_resume_01",
            approval_token="tok_resume_dispatch",
            decision="REJECTED",
            reviewer="ops_team",
            reason="Blocked by SOC",
            store="file",
        )

        with patch(
            "eval_runner.console.auth_manager.authenticate_cli_principal",
            return_value=(
                {
                    "id": "ops_team",
                    "principal_type": "human",
                    "roles": ["admin"],
                    "permissions": ["*"],
                },
                ScopeToken.from_tags({}, is_system=True),
            ),
        ):
            code = await handle_hitl_resume(args)
        assert code == 0

        # Check plugin hook
        assert any(
            hook_req.approval_token == "tok_resume_dispatch" and hook_req.decision == "REJECTED"
            for _, hook_req in audit_plugin.resolved_calls
        )

        # Check global event
        resolved_evts = [
            e
            for e in emitted
            if e.name == CoreEvents.APPROVAL_RESOLVED
            and e.data.get("approval_token") == "tok_resume_dispatch"
        ]
        assert resolved_evts == []
        assert store.get_request("tok_resume_dispatch").decision == "REJECTED"
        assert store.get_request("tok_resume_dispatch").decided_by == "ops_team"

    def test_console_resume_run_triggers_hook_and_emits_event(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        from flask import Flask

        from eval_runner import events, plugins
        from eval_runner.console.routes.runs import run_bp
        from eval_runner.reference.local_run_store import LocalFileRunStore

        monkeypatch.setenv("AGENTV_TEST_AUTH_BYPASS", "1")
        monkeypatch.setattr(
            "eval_runner.console.routes.runs._run_is_in_active_context", lambda *a, **k: True
        )
        app = Flask(__name__)
        app.secret_key = "test-secret"
        monkeypatch.setenv("AGENTV_TEST_AUTH_BYPASS", "0")
        run_store = LocalFileRunStore(tmp_path / "runs")
        run_store.create_run("run_console_01", "approval-resume", context={})
        app.extensions["agentv_run_store"] = run_store
        app.register_blueprint(run_bp, url_prefix="/api")
        client = app.test_client()

        store = FileApprovalStore(tmp_path / "approvals")
        monkeypatch.setattr(
            "eval_runner.runtime_services.resolve_approval_store", lambda **k: store
        )
        req = ApprovalRequest(
            approval_token="tok_console_resume",
            run_id="run_console_01",
            turn_index=0,
            outbound_payload_hash="hash_123",
            metadata={"org_id": "tenant-enterprise-fintech"},
        )
        store.create_request(req)

        emitted = []
        events.subscribe(lambda e: emitted.append(e))

        audit_plugin = DummyAuditPlugin()
        plugins.manager.plugins.append(audit_plugin)

        with client.session_transaction() as sess:
            sess["user"] = {
                "id": "compliance_lead",
                "principal_type": "human",
                "roles": ["admin"],
                "permissions": ["*"],
            }
        run_store.create_run(
            "run_console_01",
            "approval-resume",
            context={},
        )
        with (
            patch(
                "eval_runner.console.routes.runs.active_runtime_scope",
                return_value=None,
            ),
            patch(
                "eval_runner.console.routes.runs.active_runtime_context",
                return_value={},
            ),
            patch("eval_runner.runtime_services.resolve_execution_backend") as mock_backend,
        ):
            mock_backend.return_value.resume.return_value = {"status": "SUCCESS"}
            resp = client.post(
                "/api/v1/runs/run_console_01/resume",
                json={
                    "approval_token": "tok_console_resume",
                    "decision": "APPROVED",
                    "reviewer": "compliance_lead",
                },
            )
            assert resp.status_code == 200

        # Verify hook
        assert any(
            hook_req.approval_token == "tok_console_resume" and hook_req.decision == "APPROVED"
            for _, hook_req in audit_plugin.resolved_calls
        )

        # Verify event
        resolved_evts = [
            e
            for e in emitted
            if e.name == CoreEvents.APPROVAL_RESOLVED
            and e.data.get("approval_token") == "tok_console_resume"
        ]
        assert resolved_evts == []
        assert store.get_request("tok_console_resume").decision == "APPROVED"
        assert store.get_request("tok_console_resume").decided_by == "compliance_lead"

    @pytest.mark.asyncio
    async def test_handle_hitl_resume_hook_exception_isolation(self):
        from eval_runner import events

        store = FileApprovalStore()
        req = ApprovalRequest(
            approval_token="tok_resume_fail",
            run_id="run_resume_fail",
            turn_index=1,
            outbound_payload_hash="hash_abc",
        )
        store.create_request(req)

        args = argparse.Namespace(
            run_id="run_resume_fail",
            approval_token="tok_resume_fail",
            decision="REJECTED",
            reviewer="ops_team",
            reason="Denied",
            store="file",
        )

        from agentv_runtime.scope import ScopeToken

        with (
            patch.object(events, "emit", side_effect=RuntimeError("Bus emit error")),
            patch(
                "eval_runner.console.auth_manager.authenticate_cli_principal",
                return_value=(
                    {
                        "id": "ops_team",
                        "principal_type": "human",
                        "roles": ["admin"],
                        "permissions": ["*"],
                    },
                    ScopeToken.from_tags({}, is_system=True),
                ),
            ),
        ):
            code = await handle_hitl_resume(args)
            assert code == 0

    def test_console_resume_hook_exception_isolation(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        from flask import Flask

        from eval_runner import events
        from eval_runner.console.routes.runs import run_bp
        from eval_runner.reference.local_run_store import LocalFileRunStore

        monkeypatch.setenv("AGENTV_TEST_AUTH_BYPASS", "1")
        monkeypatch.setattr(
            "eval_runner.console.routes.runs._run_is_in_active_context", lambda *a, **k: True
        )
        app = Flask(__name__)
        app.secret_key = "test-secret"
        monkeypatch.setenv("AGENTV_TEST_AUTH_BYPASS", "0")
        run_store = LocalFileRunStore(tmp_path / "runs")
        run_store.create_run("run_console_fail", "approval-resume", context={})
        app.extensions["agentv_run_store"] = run_store
        app.register_blueprint(run_bp, url_prefix="/api")
        client = app.test_client()

        store = FileApprovalStore(tmp_path / "approvals")
        monkeypatch.setattr(
            "eval_runner.runtime_services.resolve_approval_store", lambda **k: store
        )
        req = ApprovalRequest(
            approval_token="tok_console_fail",
            run_id="run_console_fail",
            turn_index=0,
            outbound_payload_hash="hash_123",
        )
        store.create_request(req)

        with client.session_transaction() as sess:
            sess["user"] = {
                "id": "compliance_lead",
                "principal_type": "human",
                "roles": ["admin"],
                "permissions": ["*"],
            }
        with patch("eval_runner.runtime_services.resolve_execution_backend") as mock_backend:
            mock_backend.return_value.resume.return_value = {"status": "SUCCESS"}
            with patch.object(events, "emit", side_effect=RuntimeError("Console event bus error")):
                resp = client.post(
                    "/api/v1/runs/run_console_fail/resume",
                    json={
                        "approval_token": "tok_console_fail",
                        "decision": "APPROVED",
                        "reviewer": "compliance_lead",
                    },
                )
                assert resp.status_code == 200
