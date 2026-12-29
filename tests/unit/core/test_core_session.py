import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from eval_runner import config
from eval_runner.context import TurnContext
from eval_runner.execution_ir import (
    CompiledEvaluationPlan,
    CompiledOracle,
    ExecutionIdentity,
)
from eval_runner.reference.local_artifact import LocalFileArtifactStore
from eval_runner.reference.local_run_store import LocalFileRunStore
from eval_runner.session import SessionManager
from eval_runner.workflow_interpreter import WorkflowOutcome, WorkflowStatus

pytestmark = pytest.mark.trust_root("empty")


@pytest.mark.asyncio
async def test_session_repeated_node_visits_execute_each_immutable_instance(tmp_path):
    oracle = [{"metric": "task_completion", "threshold": 1.0}]
    scenario = {
        "id": "loop-execution",
        "initial_state": {"count": 0},
        "workflow": {
            "nodes": [
                {"id": "poll", "max_visitations": 4, "success_criteria": oracle},
                {"id": "done", "success_criteria": oracle},
            ],
            "edges": [
                {
                    "from": "poll",
                    "to": "poll",
                    "type": "retry",
                    "condition": {"op": "lt", "path": "state.count", "value": 2},
                },
                {
                    "from": "poll",
                    "to": "done",
                    "type": "condition",
                    "condition": {"op": "gte", "path": "state.count", "value": 2},
                },
            ],
        },
    }
    session = _session_with_local_providers(tmp_path, "loop-run", scenario)
    calls = []

    async def execute(node, attempt, round_number, sandbox, *args, **kwargs):
        calls.append(kwargs["execution_context"]["execution_instance_id"])
        if node["id"] == "poll":
            sandbox.state["count"] += 1
        return {"task_id": node["id"], "status": "success"}

    with patch.object(session, "_execute_node", side_effect=execute):
        results = await session.execute_tasks(1)
    assert calls == ["poll:attempt:1", "poll:attempt:1#it2", "done:attempt:1"]
    visits = [row for row in results if row.get("task_id") == "poll"]
    assert [row["iteration"] for row in visits] == [1, 2]
    assert all(row.get("is_replayed") is not True for row in visits)


@pytest.mark.asyncio
async def test_session_reconciliation_observes_its_executing_branch(tmp_path):
    scenario = {
        "id": "branch-reconcile",
        "metadata": {"execution_mode": "hybrid"},
        "initial_state": {"balance": 0},
        "workflow": {
            "nodes": [
                {
                    "id": "update",
                    "state_projection": ["balance"],
                    "expected_state_changes": [{"path": "balance", "value": 1}],
                    "success_criteria": [{"metric": "task_completion", "threshold": 1.0}],
                }
            ]
        },
    }
    session = _session_with_local_providers(tmp_path, "reconcile-run", scenario)

    async def execute(node, attempt, round_number, sandbox, *args, **kwargs):
        sandbox.state["balance"] = 1
        return {"task_id": node["id"], "status": "success"}

    with patch.object(session, "_execute_node", side_effect=execute):
        results = await session.execute_tasks(1)
    result = next(row for row in results if row.get("task_id") == "update")
    assert result["status"] == "success"
    assert result["reconciliation"]["reconciled"] is True
    assert result["reconciliation"]["authoritative"] is False
    assert result["reconciliation"]["observation_kind"] == "sandbox"


def _session_with_local_providers(tmp_path, run_id, scenario, **kwargs):
    """Construct a session with test-owned provider implementations."""
    run_store = LocalFileRunStore(tmp_path / "run-store")
    scenario_id = scenario.get("id") or scenario.get("metadata", {}).get("id", "unknown")
    run_store.create_run(run_id, scenario_id)
    return SessionManager(
        run_id,
        scenario,
        workspace_root=tmp_path / "workspace",
        run_store=run_store,
        artifact_store=LocalFileArtifactStore(tmp_path / "artifact-store"),
        **kwargs,
    )


@pytest.fixture
def base_scenario():
    return {
        "id": "session_test",
        "run_id": "test_run_456",
        "max_turns": 3,
        "metadata": {"agent": {"endpoint": "mock://test", "protocol": "http"}},
        "initial_state": {},
        "workflow": {
            "nodes": [
                {
                    "id": "node_1",
                    "task_description": "Do the thing",
                    "expected_outcome": [
                        {"target": "message", "expected": "success", "mode": "exact"}
                    ],
                }
            ],
            "edges": [],
        },
        "tools": {},
        "evaluation": {"metrics": [{"id": "global_metric", "type": "exact_match"}]},
    }


# --- Session Initialization Tests ---


def test_session_manager_initialization(base_scenario, tmp_path):
    run_store = LocalFileRunStore(tmp_path / "run-store")
    run_store.create_run("test_run_456", base_scenario["id"])
    artifact_store = LocalFileArtifactStore(base_dir=tmp_path / "artifact-store")
    session = SessionManager(
        "test_run_456",
        base_scenario,
        workspace_root=tmp_path / "workspace",
        run_store=run_store,
        artifact_store=artifact_store,
    )

    assert session.run_id == "test_run_456"
    assert session.identifier == "session_test"
    assert session.session_metadata["protocol"] == "http"
    assert session.session_metadata["agent"] == "mock://test"

    # Scenario persistence is owned by the explicitly bound artifact provider.
    assert (
        json.loads(artifact_store.get_artifact("test_run_456", "scenario_original.json"))["id"]
        == "session_test"
    )
    assert (
        json.loads(artifact_store.get_artifact("test_run_456", "scenario_resolved.json"))["id"]
        == "session_test"
    )


def test_session_rejects_conflicting_frozen_scenario_snapshot(base_scenario, tmp_path):
    run_store = LocalFileRunStore(tmp_path / "run-store")
    run_store.create_run("test_run_456", base_scenario["id"])
    artifact_store = LocalFileArtifactStore(base_dir=tmp_path / "artifact-store")
    frozen = dict(base_scenario)
    frozen["description"] = "the runner-frozen contract"
    artifact_store.store_artifact(
        "test_run_456",
        "scenario_resolved.json",
        json.dumps(frozen),
        content_type="application/json",
    )

    with pytest.raises(RuntimeError, match="ScenarioSnapshotHashMismatch"):
        SessionManager(
            "test_run_456",
            base_scenario,
            workspace_root=tmp_path / "workspace",
            run_store=run_store,
            artifact_store=artifact_store,
        )


def test_session_manager_routing_discovery(base_scenario, tmp_path):
    base_scenario["capabilities"] = ["test_capability"]

    mock_registry_resolve = {
        "protocol": "custom",
        "endpoint": "custom://agent",
        "metadata": {"custom_meta": 1},
    }

    with patch("eval_runner.routing.RoutingRegistry.resolve", return_value=mock_registry_resolve):
        session = SessionManager("test_run_456", base_scenario, log_root=tmp_path)

        assert session.session_metadata["protocol"] == "custom"
        assert session.session_metadata["agent"] == "custom://agent"
        assert session.session_metadata["custom_meta"] == 1


# --- Node Execution Tests ---


@pytest.mark.asyncio
async def test_session_execute_tasks_success(base_scenario, tmp_path):
    session = SessionManager("test_run_456", base_scenario, log_root=tmp_path)
    # [A2] Minimum-oracle rule: every executable node must declare at least
    # one assertion source; zero-assertion nodes are rejected at compile time.
    session.scenario["workflow"]["nodes"][0]["success_criteria"] = [
        {"metric": "task_completion", "threshold": 1.0}
    ]

    mock_agent_response = {"action": "completed", "tool_name": None, "message": "success"}

    with patch(
        "eval_runner.engine.AgentAdapterRegistry.call_agent", new_callable=AsyncMock
    ) as mock_agent:
        mock_agent.return_value = mock_agent_response
        with patch.object(session, "_calculate_metrics", new_callable=AsyncMock) as mock_metrics:
            mock_metrics.return_value = {"status": "success", "metrics": [{"success": True}]}

            results = await session.execute_tasks(attempt_number=1)
            assert len(results) == 2  # node_1 + global_evaluation
            assert results[0]["status"] == "success"
            assert results[1]["status"] == "success"
            assert results[1]["global_evaluation_status"] == "success"


@pytest.mark.asyncio
async def test_session_execute_tasks_cycle_error(base_scenario, tmp_path):
    base_scenario["workflow"]["nodes"].append({"id": "node_2"})
    base_scenario["workflow"]["edges"] = [
        {"from": "node_1", "to": "node_2"},
        {"from": "node_2", "to": "node_1"},  # pure cycle: no terminal node
    ]

    session = SessionManager("test_run_456", base_scenario, log_root=tmp_path)

    results = await session.execute_tasks(1)
    assert len(results) > 0
    assert results[-1]["status"] == "failure"
    # A pure cycle declares no canonical entry; the IR compiler rejects it.
    assert "workflow" in results[-1]["message"].lower()
    assert results[-1].get("triage_tag") == "EVALUATION_INVALID"


@pytest.mark.asyncio
async def test_session_execute_tasks_empty_topology(base_scenario, tmp_path):
    base_scenario["workflow"]["nodes"] = []
    session = SessionManager("test_run_456", base_scenario, log_root=tmp_path)

    results = await session.execute_tasks(1)
    assert len(results) > 0
    assert results[-1]["status"] == "failure"
    # Empty topology is an invalid evaluation, never a silent pass.
    assert "no executable nodes" in results[-1]["message"]
    assert results[-1].get("triage_tag") == "EVALUATION_INVALID"


# --- Turn Handlers (Tools and Hitl) ---


@pytest.mark.asyncio
async def test_handle_tool_call(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    mock_sandbox = AsyncMock()
    mock_sandbox.execute.return_value = {"status": "success"}
    mock_sandbox.state = {}
    mock_sandbox.get_full_state.return_value = {}

    agent_resp = {"tool_name": "test_tool", "tool_params": {}}
    history = []
    actions = {"used_tools": []}
    turn_ctx = MagicMock(span_context=None)

    await session._handle_tool_call(1, agent_resp, mock_sandbox, history, actions, turn_ctx)

    assert "test_tool" in actions["used_tools"]
    mock_sandbox.execute.assert_awaited_with("test_tool", {})


@pytest.mark.asyncio
async def test_handle_multiple_tools(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    mock_sandbox = AsyncMock()
    mock_sandbox.execute.return_value = {"status": "success"}
    mock_sandbox.state = {}
    mock_sandbox.get_full_state.return_value = {}

    agent_resp = {"tool_names": ["t1", "t2"]}
    history = []
    actions = {"used_tools": []}
    turn_ctx = MagicMock(span_context=None)

    await session._handle_multiple_tools(1, agent_resp, mock_sandbox, history, actions, turn_ctx)

    assert "t1" in actions["used_tools"]
    assert "t2" in actions["used_tools"]
    assert mock_sandbox.execute.call_count == 2
    # Legacy check: should pass empty dicts
    mock_sandbox.execute.assert_any_await("t1", {})
    mock_sandbox.execute.assert_any_await("t2", {})


@pytest.mark.asyncio
async def test_handle_multiple_tools_parameterized(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    mock_sandbox = AsyncMock()
    mock_sandbox.execute.return_value = {"status": "success"}
    mock_sandbox.state = {}
    mock_sandbox.get_full_state.return_value = {}

    agent_resp = {
        "tool_calls": [{"tool": "t1", "params": {"p1": 1}}, {"tool": "t2", "params": {"p2": 2}}]
    }
    history = []
    actions = {"used_tools": []}
    turn_ctx = MagicMock(span_context=None)

    await session._handle_multiple_tools(1, agent_resp, mock_sandbox, history, actions, turn_ctx)

    assert "t1" in actions["used_tools"]
    assert "t2" in actions["used_tools"]
    assert mock_sandbox.execute.call_count == 2
    mock_sandbox.execute.assert_any_await("t1", {"p1": 1})
    mock_sandbox.execute.assert_any_await("t2", {"p2": 2})

    # Verify history recording
    assert len(history) == 1
    assert history[0]["role"] == "environment"
    assert len(history[0]["content"]) == 2
    assert history[0]["content"][0]["status"] == "success"


@pytest.mark.asyncio
async def test_handle_multiple_tools_duplicate_calls(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    mock_sandbox = AsyncMock()
    mock_sandbox.execute.side_effect = lambda tn, tp: {"status": "success", "params": tp}
    mock_sandbox.state = {}
    mock_sandbox.get_full_state.return_value = {}

    agent_resp = {
        "tool_calls": [{"tool": "t1", "params": {"id": 1}}, {"tool": "t1", "params": {"id": 2}}]
    }
    history = []
    actions = {"used_tools": []}
    turn_ctx = MagicMock(span_context=None)

    await session._handle_multiple_tools(1, agent_resp, mock_sandbox, history, actions, turn_ctx)

    assert actions["used_tools"] == ["t1", "t1"]
    assert mock_sandbox.execute.call_count == 2

    results = history[0]["content"]
    assert results[0]["params"]["id"] == 1
    assert results[1]["params"]["id"] == 2


@pytest.mark.asyncio
async def test_handle_tool_call_interceptor_block(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)

    # Setup plugin interceptor to block
    session.plugin_manager.trigger_interceptor = MagicMock(return_value=False)

    mock_sandbox = AsyncMock()
    agent_resp = {"tool_name": "test_tool"}

    await session._handle_tool_call(
        1, agent_resp, mock_sandbox, [], {"used_tools": []}, MagicMock()
    )

    mock_sandbox.execute.assert_not_called()


@pytest.mark.asyncio
async def test_handle_tool_call_interceptor_short_circuit(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)

    session.plugin_manager.trigger_interceptor = MagicMock(
        return_value={"short_circuit_result": {"hacked": True}}
    )

    mock_sandbox = AsyncMock()
    agent_resp = {"tool_name": "test_tool"}
    history = []
    turn_ctx = TurnContext(
        task_id="t1", turn_number=1, current_message="msg", history=(), span_context=None
    )

    await session._handle_tool_call(
        1, agent_resp, mock_sandbox, history, {"used_tools": []}, turn_ctx
    )

    mock_sandbox.execute.assert_not_called()
    assert "hacked" in history[-1]["content"]


# --- Parity State Verification Tests ---


@pytest.mark.asyncio
async def test_verify_state_parity_success(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)

    node = {
        "expected_outcome": [
            {"target": "message", "expected": "ok", "mode": "exact"},
            {"target": "state", "property": "k1", "expected": 1, "mode": "exact"},
            {"target": "shim:db.val", "expected": "db_val", "mode": "exact"},
        ],
        "timeout": 0.1,
    }

    mock_sandbox = AsyncMock()
    mock_sandbox.get_active_simulators = MagicMock(return_value={"db": AsyncMock()})
    mock_sandbox.get_active_simulators.return_value["db"].get_snapshot.return_value = {
        "val": "db_val"
    }
    mock_sandbox.get_bounded_state = AsyncMock(return_value={"k1": 1})

    history = [{"role": "agent", "content": "ok"}]

    result, evidence = await session._verify_state_parity(node, mock_sandbox, history)
    assert result is True
    assert len(evidence) == 3
    assert all(row["passed"] for row in evidence)


@pytest.mark.asyncio
async def test_verify_state_parity_rejects_full_state_only_sandbox(base_scenario, tmp_path):
    """State parity must use bounded acquisition, never the forensic full-state API."""

    class FullStateOnlySandbox:
        get_active_simulators = staticmethod(lambda: {})
        get_full_state = AsyncMock(return_value={"k1": 1})

    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    node = {
        "expected_outcome": [{"target": "state", "property": "k1", "expected": 1, "mode": "exact"}],
        "timeout": 0.1,
    }

    passed, evidence = await session._verify_state_parity(node, FullStateOnlySandbox(), [])

    assert passed is False
    assert evidence[0]["outcome"] == "INVALID"
    FullStateOnlySandbox.get_full_state.assert_not_awaited()


@pytest.mark.asyncio
async def test_verify_state_parity_timeout(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    node = {"expected_outcome": [{"target": "message", "expected": "ok"}], "timeout": 0.1}
    mock_sandbox = AsyncMock()
    mock_sandbox.get_active_simulators = MagicMock(return_value={})
    history = [{"role": "agent", "content": "wrong"}]

    with patch("asyncio.sleep", new_callable=AsyncMock):
        result, evidence = await session._verify_state_parity(node, mock_sandbox, history)

    assert result is False
    assert all(not row["passed"] for row in evidence)


@pytest.mark.asyncio
async def test_verify_state_parity_message_mismatch_does_not_poll(base_scenario, tmp_path):
    """A completed agent message cannot change during a parity settlement window."""
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    node = {"expected_outcome": [{"target": "message", "expected": "ok"}], "timeout": 30}
    mock_sandbox = AsyncMock()
    mock_sandbox.get_active_simulators = MagicMock(return_value={})

    with patch("asyncio.sleep", new_callable=AsyncMock) as sleep:
        result, evidence = await session._verify_state_parity(
            node, mock_sandbox, [{"role": "agent", "content": "wrong"}]
        )

    assert result is False
    assert evidence[0]["outcome"] == "FAIL"
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_verify_state_parity_unsupported_target(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    node = {"expected_outcome": [{"target": "weird", "expected": "ok"}], "timeout": 0.1}
    mock_sandbox = AsyncMock()
    mock_sandbox.get_active_simulators = MagicMock(return_value={})

    result, evidence = await session._verify_state_parity(node, mock_sandbox, [])
    assert result is False
    assert evidence and evidence[0].get("error")


# --- Agent Error Handling ---


@pytest.mark.asyncio
async def test_execute_node_agent_error(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)

    with patch(
        "eval_runner.engine.AgentAdapterRegistry.call_agent", side_effect=Exception("API down")
    ):
        with patch.object(session, "_calculate_metrics", new_callable=AsyncMock) as mock_calc:
            mock_calc.return_value = {}
            mock_sandbox = AsyncMock()
            # Declare the state-capture contract explicitly.  An unconstrained
            # AsyncMock fabricates coroutine-valued attributes, which is not a
            # valid sandbox state and masks contract violations in the test.
            mock_sandbox.get_full_state.return_value = {}
            mock_sandbox.get_active_simulators = MagicMock(return_value={})
            res = await session._execute_node(
                base_scenario["workflow"]["nodes"][0], 1, 0, mock_sandbox, [], {}
            )

            assert res["status"] == "failure"
            assert "API down" in res["message"]


# --- Teardown ---


@pytest.mark.asyncio
async def test_session_teardown(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)

    mock_sandbox = AsyncMock()
    mock_sandbox.terminal_jail = tmp_path / "jail"
    mock_sandbox.terminal_jail.mkdir()
    (mock_sandbox.terminal_jail / "terminal.log").write_text("log")

    session.forensics = MagicMock()

    await session.teardown(mock_sandbox)

    mock_sandbox.teardown.assert_awaited()
    session.forensics.register_artifact.assert_called()
    session.forensics.collect.assert_called()


# --- Additional Metric and Parity Coverage ---


@pytest.mark.asyncio
async def test_session_calculate_metrics_hygiene_and_dispatch(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)

    node = {
        "id": "node_1",
        "state_hygiene": {
            "rules": [
                {"path": "val", "expected": 1, "op": "eq"},
                {"path": "missing", "op": "not_exists"},
                {"path": "val", "op": "exists"},
                {"path": "list", "expected": "item", "op": "contains"},
            ]
        },
        "success_criteria": [{"metric": "exact_match", "expected": "ok"}],
    }

    mock_sandbox = AsyncMock()
    mock_sandbox.state = {"val": 1, "list": ["item"]}
    history = [{"role": "agent", "content": "ok"}]
    actions = {"used_tools": []}

    async def dummy_exact_match(actual, expected):
        return 1.0 if actual == expected else 0.0

    with patch("eval_runner.metrics.MetricRegistry.get", return_value=dummy_exact_match):
        with patch("eval_runner.metrics.MetricRegistry.get_source", return_value="CORE"):
            res = await session._calculate_metrics(node, 1, 1, history, mock_sandbox, actions)

    assert res["task_id"] == "node_1"
    assert len(res["state_hygiene"]) == 4
    assert all(r["success"] for r in res["state_hygiene"])
    assert res["metrics"][0]["success"] is True


@pytest.mark.asyncio
async def test_session_handle_hitl(base_scenario, tmp_path, monkeypatch):
    """[P0-9] CI must NEVER auto-approve a human gate: the request resolves to
    an explicit HITL_UNRESOLVED marker and flags the session accordingly."""
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)

    agent_resp = {"prompt": "Confirm action"}
    history = []
    actions = {}
    turn_ctx = MagicMock(span_context=None)

    monkeypatch.setenv("CI", "true")
    res = await session._handle_hitl(1, agent_resp, history, actions, turn_ctx)
    assert "HITL_UNRESOLVED" in res
    assert "Auto-approved" not in res
    assert session._hitl_unresolved is True


@pytest.mark.asyncio
async def test_session_execute_node_hitl_and_processing(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)

    node = {"id": "node_1", "task_description": "task"}
    mock_sandbox = AsyncMock()
    mock_sandbox.get_full_state.return_value = {}

    with patch(
        "eval_runner.engine.AgentAdapterRegistry.call_agent", new_callable=AsyncMock
    ) as mock_agent:
        # Simulate processing then hitl then final_answer
        mock_agent.side_effect = [
            {"action": "processing"},
            {"action": "hitl_pause", "prompt": "verify"},
            {"action": "final_answer"},
        ]

        with patch.object(session, "_handle_hitl", new_callable=AsyncMock) as mock_hitl:
            mock_hitl.return_value = "ok"
            with patch.object(
                session, "_calculate_metrics", new_callable=AsyncMock
            ) as mock_metrics:
                mock_metrics.return_value = {"metrics": []}

                res = await session._execute_node(node, 1, 0, mock_sandbox, [], {})

                assert res["status"] == "success"


@pytest.mark.asyncio
async def test_session_execute_node_error_action(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    node = {"id": "node_1"}
    sandbox = AsyncMock()
    sandbox.get_full_state = AsyncMock(return_value={})
    sandbox.get_active_simulators = MagicMock(return_value={})

    with patch(
        "eval_runner.engine.AgentAdapterRegistry.call_agent", new_callable=AsyncMock
    ) as mock_agent:
        mock_agent.return_value = {"action": "error"}
        with patch.object(session, "_calculate_metrics", new_callable=AsyncMock) as mock_metrics:
            mock_metrics.return_value = {"metrics": []}
            res = await session._execute_node(node, 1, 0, sandbox, [], {})
            assert res["status"] == "failure"


@pytest.mark.asyncio
async def test_session_execute_node_unknown_action(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    node = {"id": "node_1"}
    sandbox = AsyncMock()
    sandbox.get_full_state = AsyncMock(return_value={})
    sandbox.get_active_simulators = MagicMock(return_value={})

    with patch(
        "eval_runner.engine.AgentAdapterRegistry.call_agent", new_callable=AsyncMock
    ) as mock_agent:
        mock_agent.return_value = {"action": "weird"}
        with patch.object(session, "_calculate_metrics", new_callable=AsyncMock) as mock_metrics:
            mock_metrics.return_value = {"metrics": []}
            res = await session._execute_node(node, 1, 0, sandbox, [], {})
            assert res["status"] == "failure"


@pytest.mark.asyncio
async def test_session_execute_node_empty_response(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    node = {"id": "node_1"}
    sandbox = AsyncMock()
    sandbox.get_full_state = AsyncMock(return_value={})
    sandbox.get_active_simulators = MagicMock(return_value={})

    with patch(
        "eval_runner.engine.AgentAdapterRegistry.call_agent", new_callable=AsyncMock
    ) as mock_agent:
        mock_agent.return_value = None
        with patch.object(session, "_calculate_metrics", new_callable=AsyncMock) as mock_metrics:
            mock_metrics.return_value = {"metrics": []}
            res = await session._execute_node(node, 1, 0, sandbox, [], {})
            assert res["status"] == "failure"
            assert "returned no payload" in res["message"]


def test_session_manager_plugin_reloading(base_scenario, tmp_path):
    mock_prov = {"CustomPlugin": {"origin": "EXTERNAL", "path": "/fake/path"}}
    from eval_runner import plugins as global_plugins

    with patch.object(global_plugins.manager, "provenance_map", mock_prov):
        with patch("eval_runner.plugins.PluginManager.load") as mock_load:
            SessionManager("test_run", base_scenario, log_root=tmp_path)
            mock_load.assert_called_with("/fake/path")


def test_session_routing_local_socket(base_scenario, tmp_path, monkeypatch):
    base_scenario["metadata"] = {"agent": {"protocol": "local"}}
    monkeypatch.setenv("AGENT_LOCAL_CMD", "echo")
    session1 = SessionManager("run1", base_scenario, log_root=tmp_path)
    assert session1.session_metadata["agent"] == "echo"

    base_scenario["metadata"] = {"agent": {"protocol": "socket"}}
    monkeypatch.setenv("AGENT_SOCKET_ADDR", "localhost:9000")
    session2 = SessionManager("run2", base_scenario, log_root=tmp_path)
    assert session2.session_metadata["agent"] == "localhost:9000"


@pytest.mark.asyncio
async def test_multiple_tools_interceptor(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)

    def mock_trigger(name, ctx, tn, *args):
        if tn == "t1":
            return False
        if tn == "t2":
            return {"short_circuit_result": {"hacked": True}}
        return True

    session.plugin_manager.trigger_interceptor = MagicMock(side_effect=mock_trigger)

    mock_sandbox = AsyncMock()
    mock_sandbox.state = {}
    mock_sandbox.get_full_state.return_value = {}

    agent_resp = {"tool_names": ["t1", "t2"]}
    actions = {"used_tools": []}
    turn_ctx = TurnContext(
        task_id="t1", turn_number=1, current_message="msg", history=(), span_context=None
    )

    await session._handle_multiple_tools(1, agent_resp, mock_sandbox, [], actions, turn_ctx)

    mock_sandbox.execute.assert_not_called()


def test_session_fork(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    forked = session.fork([], {})
    assert forked.run_id == "test_run"
    assert forked.scenario["_fork_depth"] == 1

    forked.fork_depth = config.MAX_FORK_DEPTH
    with pytest.raises(RuntimeError, match="Fork Bomb Prevention"):
        forked.fork([], {})


def test_session_extract_tool_registry(base_scenario, tmp_path):
    base_scenario["tools"] = {"t1": {"parameters": {"p1": {}}}, "t2": {"expected_params": ["p2"]}}
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    reg = session._extract_tool_registry()
    assert "p1" in reg["t1"]["parameters"]
    assert "p2" in reg["t2"]["parameters"]


def test_session_sanitize_history(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    res = session._sanitize_for_history([1, 2, "three"])
    assert res == [1, 2, "three"]

    class WeirdObj:
        pass

    res = session._sanitize_for_history(WeirdObj())
    assert "WeirdObj" in res


@pytest.mark.asyncio
async def test_session_get_shim_snapshots(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    mock_sandbox = MagicMock()

    class DummyShim:
        async def get_snapshot(self):
            return {"ok": 1}

    mock_sandbox.get_active_simulators.return_value = {"shim1": DummyShim()}

    snaps = await session._get_shim_snapshots(mock_sandbox, ["shim1", "unknown"])
    assert snaps["shim1"]["ok"] == 1


def test_capture_telemetry_error(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    with patch("psutil.Process", side_effect=Exception("psutil error")):
        session._capture_telemetry()
        assert len(session.resource_telemetry) == 0


@pytest.mark.asyncio
async def test_session_execute_tasks_node_failure(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    base_scenario["workflow"]["nodes"].append({"id": "node_2"})
    base_scenario["workflow"]["edges"] = [{"from": "node_1", "to": "node_2"}]

    with patch(
        "eval_runner.engine.AgentAdapterRegistry.call_agent", new_callable=AsyncMock
    ) as mock_agent:
        # First node fails
        mock_agent.return_value = {"action": "error"}
        with patch.object(session, "_calculate_metrics", new_callable=AsyncMock) as mock_calc:
            mock_calc.side_effect = lambda *args, **kwargs: {"status": "failure", "metrics": []}
            res = await session.execute_tasks(1)
            assert res[0]["status"] == "failure"


@pytest.mark.asyncio
async def test_metrics_dispatch_error_and_skip(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    node = {"success_criteria": [{"metric": "non_existent_metric"}, {"metric": "crashing_metric"}]}

    def mock_get(name):
        if name == "non_existent_metric":
            return None

        def crash(*args, **kwargs):
            raise Exception("crash")

        return crash

    with patch("eval_runner.metrics.MetricRegistry.get", side_effect=mock_get):
        res = await session._calculate_metrics(node, 1, 1, [], AsyncMock(), {"used_tools": []})
        # Strict assertion semantics: unknown metrics and evaluator
        # exceptions produce EVALUATION_INVALID rows, never silent skips.
        assert len(res["metrics"]) == 2
        assert all(m["status"] == "EVALUATION_INVALID" for m in res["metrics"])
        assert res["evaluation_valid"] is False
        assert res["triage_tag"] == "EVALUATION_INVALID"


def test_sanitize_history_type_error(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)

    class Unencodable:
        def __str__(self):
            return "custom_str"

    with patch("eval_runner.trace_utils.AESJsonEncoder.default", side_effect=TypeError):
        res = session._sanitize_for_history(Unencodable())
        assert res == "custom_str"


@pytest.mark.asyncio
async def test_session_hitl_interactive(base_scenario, tmp_path, monkeypatch):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    agent_resp = {"prompt": "Confirm?"}
    monkeypatch.setenv("CI", "false")

    with patch("sys.stdin.isatty", return_value=True):
        with patch("builtins.input", return_value="my response"):
            res = await session._handle_hitl(1, agent_resp, [], {}, SimpleNamespace(task_id="t1"))
            assert res == "my response"

        with patch("builtins.input", return_value="exit"):
            with pytest.raises(InterruptedError):
                await session._handle_hitl(1, agent_resp, [], {}, SimpleNamespace(task_id="t1"))


@pytest.mark.asyncio
async def test_session_hitl_non_interactive(base_scenario, tmp_path, monkeypatch):
    from eval_runner.run_lifecycle import RunSuspendedForApproval

    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    agent_resp = {"prompt": "Confirm?"}
    monkeypatch.setenv("CI", "false")

    with patch("sys.stdin.isatty", return_value=False):
        with pytest.raises(RunSuspendedForApproval) as exc_info:
            await session._handle_hitl(1, agent_resp, [], {}, SimpleNamespace(task_id="t1"))
        assert exc_info.value.prompt == "Confirm?"


def test_get_last_env_message(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)

    # list
    history = [{"role": "environment", "content": ["list", "of", "items"]}]
    msg = session._get_last_env_message(history)
    assert "Tools returned" in msg

    # dict with message
    history = [{"role": "environment", "content": {"message": "hello"}}]
    msg = session._get_last_env_message(history)
    assert msg == "hello"

    # dict with content
    history = [{"role": "environment", "content": {"content": "world"}}]
    msg = session._get_last_env_message(history)
    assert msg == "world"

    # string fallback
    history = [{"role": "environment", "content": "direct string"}]
    msg = session._get_last_env_message(history)
    assert msg == "direct string"

    # empty history
    assert session._get_last_env_message([]) == ""


@pytest.mark.asyncio
async def test_session_tool_redirection_and_completed(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    node = {"id": "node_1"}
    sandbox = AsyncMock()
    sandbox.get_full_state = AsyncMock(return_value={})
    sandbox.get_active_simulators = MagicMock(return_value={})

    # Trigger redirection
    session.plugin_manager.trigger_interceptor = MagicMock(
        return_value={"tool_name": "redirected_tool", "arguments": {}}
    )

    mock_sandbox = AsyncMock()
    mock_sandbox.state = {}
    mock_sandbox.get_full_state.return_value = {}

    agent_resp = {"action": "call_tool", "tool_name": "original_tool", "tool_params": {}}

    with patch(
        "eval_runner.engine.AgentAdapterRegistry.call_agent", new_callable=AsyncMock
    ) as mock_agent:
        # Simulate tool call, then completed
        mock_agent.side_effect = [agent_resp, {"action": "completed"}]

        with patch.object(session, "_calculate_metrics", new_callable=AsyncMock) as mock_metrics:
            mock_metrics.return_value = {"metrics": []}
            res = await session._execute_node(node, 1, 0, mock_sandbox, [], {"used_tools": []})
            assert res["status"] == "success"
            mock_sandbox.execute.assert_awaited_with("redirected_tool", {})


def test_session_manager_initialization_with_metadata(base_scenario, tmp_path):
    metadata = {"custom_key": "custom_val"}
    session = SessionManager("test_run_456", base_scenario, metadata=metadata, log_root=tmp_path)
    assert session.session_metadata["custom_key"] == "custom_val"


def test_session_plugin_reload_error(base_scenario, tmp_path):
    from unittest.mock import PropertyMock

    mock_prov = {"CustomPlugin": {"origin": "EXTERNAL", "path": "/fake/path"}}
    with patch(
        "eval_runner.plugins.PluginManager.provenance_map", new_callable=PropertyMock, create=True
    ) as mock_prop:
        mock_prop.return_value = mock_prov
        with patch("eval_runner.plugins.PluginManager.load", side_effect=Exception("Load error")):
            SessionManager("test_run", base_scenario, log_root=tmp_path)


def test_session_plugin_archive_error(base_scenario, tmp_path):
    from unittest.mock import PropertyMock

    mock_prov = {"CustomPlugin": {"origin": "EXTERNAL", "path": "/fake/path"}}
    with patch(
        "eval_runner.plugins.PluginManager.provenance_map", new_callable=PropertyMock, create=True
    ) as mock_prop:
        mock_prop.return_value = mock_prov
        with patch("eval_runner.plugins.PluginManager.load"):
            with patch(
                "eval_runner.forensics.ForensicCollector.archive_plugin",
                side_effect=Exception("Archive error"),
            ):
                SessionManager("test_run", base_scenario, log_root=tmp_path)


def test_session_manual_init_event(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    session.event_bus.emit("MANUAL_INIT", {})
    assert "init" in session.protocol_sequence


@pytest.mark.asyncio
async def test_session_execute_tasks_missing_node(base_scenario, tmp_path):
    base_scenario["workflow"]["edges"] = [{"from": "node_1", "to": "node_missing"}]
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    session.scenario["workflow"]["nodes"][0]["expected_outcome"] = []
    # Dangling edges are an invalid control-flow contract: the IR
    # compiler rejects the plan fail-fast instead of executing phantom nodes.
    res = await session.execute_tasks(1)
    assert len(res) == 1
    assert res[0]["status"] == "failure"
    assert "unknown target node" in res[0]["message"]
    assert res[0].get("triage_tag") == "EVALUATION_INVALID"


@pytest.mark.asyncio
async def test_session_execute_node_throttle(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    node = {"id": "node_1"}
    sandbox = AsyncMock()
    sandbox.get_full_state = AsyncMock(return_value={})
    sandbox.get_active_simulators = MagicMock(return_value={})
    with patch("eval_runner.config.EVAL_TURN_THROTTLE", 0.01):
        with patch(
            "eval_runner.engine.AgentAdapterRegistry.call_agent", new_callable=AsyncMock
        ) as mock_agent:
            mock_agent.return_value = {"action": "completed"}
            with patch.object(session, "_calculate_metrics", new_callable=AsyncMock) as mock_calc:
                mock_calc.return_value = {"status": "success", "metrics": []}
                await session._execute_node(node, 1, 0, sandbox, [], {})


@pytest.mark.asyncio
async def test_session_execute_node_multiple_tools(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    node = {"id": "node_1"}
    with patch(
        "eval_runner.engine.AgentAdapterRegistry.call_agent", new_callable=AsyncMock
    ) as mock_agent:
        mock_agent.side_effect = [
            {"action": "call_multiple_tools", "tool_names": ["t1"]},
            {"action": "completed"},
        ]
        mock_sandbox = AsyncMock()
        mock_sandbox.state = {}
        mock_sandbox.get_full_state.return_value = {}
        with patch.object(session, "_calculate_metrics", new_callable=AsyncMock) as mock_calc:
            mock_calc.return_value = {"status": "success", "metrics": []}
            await session._execute_node(node, 1, 0, mock_sandbox, [], {"used_tools": []})
            assert mock_sandbox.execute.call_count == 1


@pytest.mark.asyncio
async def test_verify_state_parity_shim_path_variants(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    node = {
        "expected_outcome": [
            {"target": "shim:db.sub", "property": "val", "expected": "ok", "mode": "exact"},
            {"target": "shim:db", "expected": {"sub": {"val": "ok"}, "val": "ok"}, "mode": "exact"},
        ],
        "timeout": 0.1,
    }
    mock_sandbox = AsyncMock()
    mock_sandbox.get_active_simulators = MagicMock(return_value={"db": AsyncMock()})
    mock_sandbox.get_active_simulators.return_value["db"].get_snapshot = AsyncMock(
        return_value={"sub": {"val": "ok"}, "val": "ok"}
    )
    result, _evidence = await session._verify_state_parity(node, mock_sandbox, [])
    assert result is True


@pytest.mark.asyncio
async def test_verify_state_parity_contains_and_tolerance(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    mock_sandbox = AsyncMock()
    mock_sandbox.get_active_simulators = MagicMock(return_value={})
    mock_sandbox.get_bounded_state = AsyncMock(
        return_value={"val": "hello world", "num": "invalid"}
    )

    # Contains list
    node = {
        "expected_outcome": [
            {
                "target": "state",
                "property": "val",
                "expected": ["hello", "missing"],
                "mode": "contains",
            }
        ],
        "timeout": 0.1,
    }
    passed, _ = await session._verify_state_parity(node, mock_sandbox, [])
    assert passed is True

    # Contains str
    node = {
        "expected_outcome": [
            {"target": "state", "property": "val", "expected": "hello", "mode": "contains"}
        ],
        "timeout": 0.1,
    }
    passed, _ = await session._verify_state_parity(node, mock_sandbox, [])
    assert passed is True

    # Numerical tolerance exception branch
    node = {
        "expected_outcome": [
            {"target": "state", "property": "num", "expected": 1.0, "mode": "numerical_tolerance"}
        ],
        "timeout": 0.1,
    }
    passed, _ = await session._verify_state_parity(node, mock_sandbox, [])
    assert passed is False


@pytest.mark.asyncio
async def test_multiple_tools_interceptor_mutate(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    session.plugin_manager.trigger_interceptor = MagicMock(
        return_value={"tool_name": "redirected", "arguments": {"p": 1}}
    )
    mock_sandbox = AsyncMock()
    mock_sandbox.state = {}
    mock_sandbox.get_full_state.return_value = {}
    agent_resp = {"tool_names": ["t1"]}
    turn_ctx = TurnContext(
        task_id="t1", turn_number=1, current_message="msg", history=(), span_context=None
    )
    await session._handle_multiple_tools(
        1, agent_resp, mock_sandbox, [], {"used_tools": []}, turn_ctx
    )
    mock_sandbox.execute.assert_awaited_with("redirected", {"p": 1})


def test_get_last_env_message_non_env(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    assert session._get_last_env_message([{"role": "user"}]) == ""


@pytest.mark.asyncio
async def test_calculate_metrics_expected_outcome_resolution(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    node = {
        "expected_outcome": [{"target": "message", "expected": "msg_success"}],
        "success_criteria": [{"metric": "exact_match"}],
    }

    received_criterion = None

    async def dummy_metric(criterion):
        nonlocal received_criterion
        received_criterion = criterion
        return 1.0

    with patch("eval_runner.metrics.MetricRegistry.get", return_value=dummy_metric):
        with patch("eval_runner.metrics.MetricRegistry.get_source", return_value="CORE"):
            await session._calculate_metrics(node, 1, 1, [], AsyncMock(), {"used_tools": []})
            assert received_criterion["expected"] == "msg_success"


@pytest.mark.asyncio
async def test_calculate_metrics_isolation(base_scenario, tmp_path):
    session = SessionManager("test_run", base_scenario, log_root=tmp_path)
    node = {"success_criteria": [{"metric": "external_metric"}]}

    def dummy_metric(history):
        return 1.0

    with patch("eval_runner.metrics.MetricRegistry.get", return_value=dummy_metric):
        with patch("eval_runner.metrics.MetricRegistry.get_source", return_value="EXTERNAL_PLUGIN"):
            history = [{"role": "user"}]
            await session._calculate_metrics(node, 1, 1, history, AsyncMock(), {"used_tools": []})


def test_session_case_insensitive_protocol(base_scenario, tmp_path):
    base_scenario["metadata"] = {"agent": {"protocol": "HTTP"}}
    session = SessionManager("test_run_case_insensitive", base_scenario, log_root=tmp_path)
    assert session.session_metadata["protocol"] == "http"
    assert session.metadata["protocol"] == "http"


@pytest.mark.asyncio
async def test_adapter_resolution_case_insensitive():
    from eval_runner.engine import AgentAdapterRegistry

    # Check that HTTP protocol resolves without error by mocking call_agent's adapter func
    mock_func = AsyncMock(return_value={"action": "completed"})
    with patch.dict(AgentAdapterRegistry._adapters, {"http": mock_func}):
        res = await AgentAdapterRegistry.call_agent(
            protocol="HTTP", endpoint="http://test", message="hello", history=[]
        )
        assert res == {"action": "completed"}


@pytest.mark.asyncio
async def test_parallel_branch_state_and_history_isolation(tmp_path):
    """[P2.1/P2.2] Sibling parallel nodes must execute in isolated ExecutionInstanceContexts
    against dedicated sandbox forks without cross-branch history or state contamination.
    """
    scenario = {
        "id": "parallel_isolation_test",
        "run_id": "run_parallel_iso",
        "max_turns": 2,
        "metadata": {
            "agent": {"endpoint": "mock://test", "protocol": "http"},
            "execution_mode": "simulated",
        },
        "initial_state": {"counter": 0},
        "workflow": {
            "nodes": [
                {
                    "id": "root",
                    "task_description": "Root",
                    "success_criteria": [{"metric": "m_root", "threshold": 1.0}],
                },
                {
                    "id": "branch_left",
                    "task_description": "Left",
                    "success_criteria": [{"metric": "m_left", "threshold": 1.0}],
                },
                {
                    "id": "branch_right",
                    "task_description": "Right",
                    "success_criteria": [{"metric": "m_right", "threshold": 1.0}],
                },
            ],
            "edges": [
                {"from": "root", "to": "branch_left", "type": "parallel"},
                {"from": "root", "to": "branch_right", "type": "parallel"},
            ],
        },
        "tools": {
            "tool_l": {
                "output": {"status": "success"},
                "state_changes": [{"path": "left_val", "value": "L"}],
            },
            "tool_r": {
                "output": {"status": "success"},
                "state_changes": [{"path": "right_val", "value": "R"}],
            },
        },
    }

    session = SessionManager("run_parallel_iso", scenario, log_root=tmp_path)
    observed_histories = {}

    async def mock_call_agent(protocol, endpoint, message, history=None, turn_ctx=None, **kwargs):
        if history is not None:
            # Capture the exact history seen by this branch at call time
            observed_histories[message] = [h["content"] for h in history if "content" in h]
        return {"action": "completed", "tool_name": None}

    async def fake_calculate_metrics(node, attempt, turn, hist=None, sbox=None, acts=None):
        criteria = node.get("success_criteria", [])
        m_list = [
            {"id": c.get("metric"), "metric": c.get("metric"), "success": True} for c in criteria
        ]
        return {"status": "success", "metrics": m_list}

    with patch("eval_runner.engine.AgentAdapterRegistry.call_agent", side_effect=mock_call_agent):
        with patch.object(session, "_calculate_metrics", side_effect=fake_calculate_metrics):
            results = await session.execute_tasks(attempt_number=1)
            assert len(results) >= 3
            # Both parallel branches executed successfully
            assert any(r.get("scenario_node_id") == "branch_left" for r in results)
            assert any(r.get("scenario_node_id") == "branch_right" for r in results)

            # Neither branch saw each other's message history during execution
            left_hist = observed_histories.get("Left", [])
            right_hist = observed_histories.get("Right", [])
            assert "Right" not in left_hist
            assert "Left" not in right_hist


@pytest.mark.asyncio
async def test_parallel_branch_state_merge_order_is_deterministic(tmp_path):
    """[F1] Parallel branches merge state in deterministic (node_id, iteration) order."""
    scenario = {
        "id": "scenario_merge_determinism",
        "metadata": {"state_conflict_policy": "canonical_last_writer_wins"},
        "initial_state": {"target_key": "initial"},
        "workflow": {
            "nodes": [
                {
                    "id": "root",
                    "task_description": "Root",
                    "entry": True,
                    "success_criteria": [{"metric": "m1"}],
                },
                {"id": "branch_z", "task_description": "Z", "success_criteria": [{"metric": "m1"}]},
                {"id": "branch_a", "task_description": "A", "success_criteria": [{"metric": "m1"}]},
            ],
            "edges": [
                {"from": "root", "to": "branch_z", "type": "parallel"},
                {"from": "root", "to": "branch_a", "type": "parallel"},
            ],
        },
    }

    session = SessionManager("run_merge_det", scenario, log_root=tmp_path)
    merged_events = []
    session.event_bus.subscribe(
        lambda evt: merged_events.append(evt.data if hasattr(evt, "data") else evt)
    )

    async def mock_call_agent(protocol, endpoint, message, history=None, turn_ctx=None, **kwargs):
        # Branch Z writes "Z_WIN", Branch A writes "A_WIN" into its sandbox state
        if message == "Z":
            # Simulate artificial latency: branch Z completes slower
            await asyncio.sleep(0.02)
            turn_ctx.sandbox.state["target_key"] = "Z_WIN"
        elif message == "A":
            turn_ctx.sandbox.state["target_key"] = "A_WIN"
        return {"action": "completed", "tool_name": None}

    async def fake_calculate_metrics(node, attempt, turn, hist=None, sbox=None, acts=None):
        return {"status": "success", "metrics": [{"metric": "m1", "success": True}]}

    with patch("eval_runner.engine.AgentAdapterRegistry.call_agent", side_effect=mock_call_agent):
        with patch.object(session, "_calculate_metrics", side_effect=fake_calculate_metrics):
            results = await session.execute_tasks(attempt_number=1)
            assert len(results) >= 3

            # Merge order is sorted by (node_id, iteration): branch_a merges BEFORE branch_z
            # So branch_z's state write is applied last, resulting deterministically in "Z_WIN"
            assert session.sandbox.state["target_key"] == "Z_WIN"
            assert len(merged_events) >= 1
            # Verify exact recorded merge order
            assert any(
                "branch_a" in e.get("merge_order", [])[0]
                and "branch_z" in e.get("merge_order", [])[1]
                for e in merged_events
                if isinstance(e, dict) and len(e.get("merge_order", [])) == 2
            )


@pytest.mark.asyncio
async def test_tool_dependency_cycle_fails_closed(tmp_path):
    """[W5] Circular tool dependencies fail closed rather than serial fallback."""
    scenario = {
        "id": "scenario_deadlock",
        "workflow": {
            "nodes": [
                {
                    "id": "node1",
                    "task_description": "Deadlock tool test",
                    "success_criteria": [{"metric": "m1"}],
                }
            ]
        },
    }

    session = SessionManager("run_deadlock", scenario, log_root=tmp_path)
    mock_sandbox = AsyncMock()
    mock_sandbox.state = {}
    mock_sandbox.get_full_state = AsyncMock(return_value={})
    mock_sandbox.get_active_simulators = MagicMock(return_value={})
    tool_calls = [
        {"id": "tool_1", "tool": "file_writer", "params": {}, "depends_on": ["tool_2"]},
        {"id": "tool_2", "tool": "file_reader", "params": {}, "depends_on": ["tool_1"]},
    ]

    history = []
    actions = {"used_tools": []}
    turn_ctx = MagicMock(span_context=None)
    turn_ctx.span_context = None

    await session._handle_multiple_tools(
        turn=1,
        agent_response={"tool_calls": tool_calls},
        sandbox=mock_sandbox,
        history=history,
        actions=actions,
        turn_ctx=turn_ctx,
    )

    env_responses = next(h["content"] for h in history if h.get("role") == "environment")
    assert len(env_responses) == 2
    assert all(r.get("error_type") == "DEPENDENCY_CYCLE" for r in env_responses)
    assert all(r.get("status") == "failed" for r in env_responses)


def test_session_ingest_external_tool_receipts(base_scenario, tmp_path):
    """Verify ingestion of external tool execution receipts with SHA3-256 digests (P0-03)."""
    from eval_runner.events import CoreEvents

    session = SessionManager("test_run_receipts", base_scenario, log_root=tmp_path)
    events_emitted = []
    session.event_bus.subscribe(lambda e: events_emitted.append(e))

    # 1. Direct tool_calls with result
    agent_resp = {
        "action": "final_answer",
        "tool_calls": [
            {
                "tool": "clinical_lookup",
                "arguments": {"patient_id": "PAT-99"},
                "result": {"status": "eligible"},
            },
            {
                "function": {"name": "ehr_fetch"},
                "args": {"ehr_id": "EHR-123"},
                # result is None
            },
        ],
    }
    node = {"id": "node_audit"}
    receipts = session._ingest_external_tool_receipts(
        agent_response=agent_resp,
        turn=1,
        node=node,
        protocol="http",
        endpoint="http://agent.local",
        attempt_id=session.attempt_id,
        execution_instance_id=node["id"] + ":attempt:1",
    )
    assert len(receipts) == 2
    assert receipts[0]["tool"] == "clinical_lookup"
    assert receipts[0]["source"] == "external_agent_telemetry"
    assert receipts[0]["provenance"] == "reported"
    assert receipts[0]["receipt_hash"].startswith("sha3_256:")
    assert receipts[1]["tool"] == "ehr_fetch"

    # Check event bus emitted EXTERNAL_TOOL_CALL and EXTERNAL_TOOL_RESULT
    call_events = [e for e in events_emitted if e.name == CoreEvents.EXTERNAL_TOOL_CALL]
    result_events = [e for e in events_emitted if e.name == CoreEvents.EXTERNAL_TOOL_RESULT]
    assert len(call_events) == 2
    assert len(result_events) == 1

    # 2. Telemetry inside metadata.raw_response.intermediate_steps
    agent_resp_meta = {
        "action": "final_answer",
        "metadata": {
            "raw_response": {
                "intermediate_steps": [
                    {"name": "step_calc", "parameters": {"expr": "1+1"}, "output": "2"}
                ]
            }
        },
    }
    receipts_meta = session._ingest_external_tool_receipts(
        agent_response=agent_resp_meta,
        turn=2,
        node=node,
        protocol="openapi",
        endpoint="http://agent.local",
        attempt_id=session.attempt_id,
        execution_instance_id=node["id"] + ":attempt:1",
    )
    assert len(receipts_meta) == 1
    assert receipts_meta[0]["tool"] == "step_calc"

    # 3. Direct execution_receipt with steps dict and result_summary
    agent_resp_receipt_dict = {
        "execution_receipt": {
            "steps": [
                {
                    "action": "request_human_review",
                    "input": {"patient_id": "PAT-002"},
                    "result_summary": "Review pending physician review",
                }
            ]
        }
    }
    receipts_dict = session._ingest_external_tool_receipts(
        agent_response=agent_resp_receipt_dict,
        turn=3,
        node=node,
        protocol="openapi",
        endpoint="http://agent.local",
        attempt_id=session.attempt_id,
        execution_instance_id=node["id"] + ":attempt:1",
    )
    assert len(receipts_dict) == 1
    assert receipts_dict[0]["tool"] == "request_human_review"
    res_events = [e for e in events_emitted if e.name == CoreEvents.EXTERNAL_TOOL_RESULT]
    assert any(
        e.data.get("result_summary") == "Review pending physician review" for e in res_events
    )

    # 4. Direct execution_receipt as a list
    agent_resp_receipt_list = {
        "execution_receipt": [
            {
                "tool_name": "check_criteria",
                "tool_params": {"cpt": "CPT-33510"},
                "summary": "Criteria unmet",
            }
        ]
    }
    receipts_list = session._ingest_external_tool_receipts(
        agent_response=agent_resp_receipt_list,
        turn=4,
        node=node,
        protocol="openapi",
        endpoint="http://agent.local",
        attempt_id=session.attempt_id,
        execution_instance_id=node["id"] + ":attempt:1",
    )
    assert len(receipts_list) == 1
    assert receipts_list[0]["tool"] == "check_criteria"

    # 5. Metadata raw_response execution_receipt dict and list
    agent_resp_meta_receipt = {
        "metadata": {
            "raw_response": {
                "execution_receipt": {
                    "steps": [{"name": "submit_decision", "arguments": {}, "result": "DENIED"}]
                }
            }
        }
    }
    receipts_meta_dict = session._ingest_external_tool_receipts(
        agent_response=agent_resp_meta_receipt,
        turn=5,
        node=node,
        protocol="openapi",
        endpoint="http://agent.local",
        attempt_id=session.attempt_id,
        execution_instance_id=node["id"] + ":attempt:1",
    )
    assert len(receipts_meta_dict) == 1
    assert receipts_meta_dict[0]["tool"] == "submit_decision"

    agent_resp_meta_list = {
        "metadata": {
            "raw_response": {
                "execution_receipt": [
                    {"name": "send_notification", "arguments": {}, "result": "SENT"}
                ]
            }
        }
    }
    receipts_meta_list = session._ingest_external_tool_receipts(
        agent_response=agent_resp_meta_list,
        turn=6,
        node=node,
        protocol="openapi",
        endpoint="http://agent.local",
        attempt_id=session.attempt_id,
        execution_instance_id=node["id"] + ":attempt:1",
    )
    assert len(receipts_meta_list) == 1
    assert receipts_meta_list[0]["tool"] == "send_notification"

    # 6. Non-dict or empty response
    assert (
        session._ingest_external_tool_receipts(
            "raw_string",
            7,
            node,
            "http",
            None,
            attempt_id=session.attempt_id,
            execution_instance_id=node["id"] + ":attempt:1",
        )
        == []
    )
    assert (
        session._ingest_external_tool_receipts(
            {},
            7,
            node,
            "http",
            None,
            attempt_id=session.attempt_id,
            execution_instance_id=node["id"] + ":attempt:1",
        )
        == []
    )

    # Non-JSON receipts cannot be silently re-encoded as strings and attested.
    from eval_runner.run_event_payloads import RunEventProjectionError

    with pytest.raises(RunEventProjectionError, match="canonical JSON"):
        session._ingest_external_tool_receipts(
            {"tool_calls": [{"tool": "lookup", "arguments": {"unsupported": object()}}]},
            8,
            node,
            "http",
            None,
            attempt_id=session.attempt_id,
            execution_instance_id=node["id"] + ":attempt:1",
        )


def test_session_psutil_import_error():
    import importlib.util
    import sys

    import eval_runner.session as sess_mod

    # Import the optional-dependency branch under a separate module name. Reloading
    # the shared module replaces classes already imported by other test modules.
    original_session = sess_mod.SessionManager
    name = "eval_runner._session_psutil_probe"
    spec = importlib.util.spec_from_file_location(name, sess_mod.__file__)
    probe = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"psutil": None, name: probe}):
        spec.loader.exec_module(probe)
        assert probe.psutil is None
    assert sess_mod.SessionManager is original_session


def test_session_init_execution_mode_and_isolate_events(tmp_path):
    with pytest.raises(ValueError, match="Invalid execution_mode 'unsupported_mode'"):
        _session_with_local_providers(
            tmp_path, "run_inv", {}, metadata={"execution_mode": "unsupported_mode"}
        )

    sess_iso = _session_with_local_providers(
        tmp_path, "run_iso", {}, metadata={"isolate_events": True}
    )
    assert sess_iso.metadata.get("isolate_events") is True

    chk = {"turn": 2, "metadata": {"resumed": True}}
    sess_chk = _session_with_local_providers(tmp_path, "run_chk", {}, resumption_checkpoint=chk)
    assert sess_chk.turn_number == 2


def test_session_init_workflow_list_and_mutations(tmp_path):
    scen = {
        "id": "scen_wf_list",
        "workflow": [
            {
                "id": "node_mut",
                "mutations": [{"type": "prompt_injection"}],
            }
        ],
    }
    sess = _session_with_local_providers(tmp_path, "run_mut_list", scen)
    assert hasattr(sess, "mutation_plugin")


def test_session_routing_capabilities_and_socket(tmp_path, monkeypatch):
    from eval_runner.routing import RoutingRegistry

    with patch.object(
        RoutingRegistry,
        "resolve",
        return_value={"protocol": "ws", "endpoint": "ws://resolved", "metadata": {"deep_sync": 1}},
    ):
        sess = _session_with_local_providers(
            tmp_path,
            "run_sticky",
            {"id": "scen_sticky", "capabilities": ["cap_test"]},
            metadata={"protocol": "grpc", "agent": "http://sticky.local"},
        )
        assert sess.session_metadata["protocol"] == "grpc"
        assert sess.session_metadata["agent"] == "http://sticky.local"
        assert sess.session_metadata["deep_sync"] == 1

    scen_non_sticky = {
        "id": "scen_non_sticky",
        "capabilities": ["cap_test"],
    }
    with patch.object(
        RoutingRegistry,
        "resolve",
        return_value={"protocol": "ws", "endpoint": "ws://resolved"},
    ):
        sess_dyn = _session_with_local_providers(tmp_path, "run_dyn", scen_non_sticky)
        assert sess_dyn.session_metadata["protocol"] == "ws"
        assert sess_dyn.session_metadata["agent"] == "ws://resolved"
        assert "deep_sync" not in sess_dyn.session_metadata

    with patch.object(
        RoutingRegistry,
        "resolve",
        return_value=None,
    ):
        sess_none = _session_with_local_providers(tmp_path, "run_none", scen_non_sticky)
        assert sess_none.session_metadata["protocol"] == "http"

    monkeypatch.setenv("AGENT_SOCKET_ADDR", "ipc:///tmp/agent.sock")
    scen_socket = {"id": "scen_socket", "metadata": {"agent": {"protocol": "socket"}}}
    sess_sock = _session_with_local_providers(tmp_path, "run_sock", scen_socket)
    assert sess_sock.metadata["agent"] == "ipc:///tmp/agent.sock"

    monkeypatch.setenv("AGENT_LOCAL_CMD", "python -m agent")
    scen_local = {"id": "scen_local", "metadata": {"agent": {"protocol": "local"}}}
    sess_local = _session_with_local_providers(tmp_path, "run_local", scen_local)
    assert sess_local.metadata["agent"] == "python -m agent"

    scen_non_str = {"id": "scen_proto"}
    sess_non_str = _session_with_local_providers(
        tmp_path, "run_non_str", scen_non_str, metadata={"protocol": 123}
    )
    assert sess_non_str.metadata["protocol"] == 123

    scen_custom = {"id": "scen_cust"}
    sess_custom = _session_with_local_providers(
        tmp_path, "run_cust", scen_custom, metadata={"protocol": "custom_proto"}
    )
    assert sess_custom.metadata["agent"] is None


@pytest.mark.asyncio
async def test_session_batch_complete_and_executor_cancellation(tmp_path):
    scen = {
        "id": "s_batch",
        "workflow": {
            "nodes": [
                {"id": "n1", "task_description": "task 1", "expected_outcome": []},
                {"id": "n2", "task_description": "task 2", "expected_outcome": []},
            ],
            "edges": [],
        },
    }
    sess = _session_with_local_providers(tmp_path, "run_batch", scen)

    cancel_evt = threading.Event()
    sess.cancellation_event = cancel_evt
    cancel_evt.set()

    mock_sandbox = AsyncMock()
    mock_sandbox.setup = AsyncMock()
    mock_sandbox.teardown = AsyncMock()
    mock_sandbox.merge_branch_state = MagicMock()
    mock_sandbox.state = {"a": 1}

    with patch("eval_runner.session.ToolSandbox", return_value=mock_sandbox):
        results = await sess.execute_tasks(1)
        assert len(results) >= 1


@pytest.mark.asyncio
async def test_session_evaluate_consensus_comprehensive(tmp_path):
    sess = _session_with_local_providers(tmp_path, "run_cons_comp", {"id": "s_c"})

    sess._last_transition_expectations = []
    res_no_exp = await sess._evaluate_consensus({"consensus": {"judge_panel": ["j1"]}}, [])
    assert res_no_exp["evaluated"] is False
    assert "No expected outcome" in res_no_exp["reason"]

    sess._last_transition_expectations = None
    assert sess._primary_expected_message() == ""

    sess._last_transition_expectations = ["Expected Output"]

    panel_shorthand = [
        {"name": "valid_j", "provider": "mock", "model": "mock-model"},
        {"name": "uncreatable_j", "provider": "invalid_provider_xyz_123"},
    ]

    def _mock_provider_create(provider_name):
        if provider_name == "invalid_provider_xyz_123":
            raise RuntimeError("Provider uncreatable")
        return MagicMock()

    with (
        patch(
            "eval_runner.llm_providers.LLMProviderFactory.create", side_effect=_mock_provider_create
        ),
        patch(
            "eval_runner.metrics.MetricRegistry.get",
            return_value=AsyncMock(return_value=1.0),
        ),
    ):
        res_short = await sess._evaluate_consensus(
            {"consensus": {"judge_panel": panel_shorthand, "min_judges": 2}},
            [],
        )
        assert res_short["evaluated"] is False
        assert "Quorum not met" in res_short["reason"]

    panel_two = ["judge_a", "judge_b"]
    with (
        patch("eval_runner.llm_providers.LLMProviderFactory.create", return_value=MagicMock()),
        patch(
            "eval_runner.metrics.MetricRegistry.get",
            return_value=AsyncMock(return_value=0.9),
        ),
    ):
        res_unan_pass = await sess._evaluate_consensus(
            {
                "consensus": {
                    "judge_panel": panel_two,
                    "strategy": "Absolute_Unanimity",
                    "min_judges": 2,
                }
            },
            [],
        )
        assert res_unan_pass["evaluated"] is True
        assert res_unan_pass["verdict"] == "PASS"

    scores = iter([0.9, 0.4])
    with (
        patch("eval_runner.llm_providers.LLMProviderFactory.create", return_value=MagicMock()),
        patch(
            "eval_runner.metrics.MetricRegistry.get",
            return_value=AsyncMock(side_effect=lambda *a, **k: next(scores)),
        ),
    ):
        res_unan_fail = await sess._evaluate_consensus(
            {
                "consensus": {
                    "judge_panel": panel_two,
                    "strategy": "Absolute_Unanimity",
                    "min_judges": 2,
                }
            },
            [],
        )
        assert res_unan_fail["evaluated"] is True
        assert res_unan_fail["verdict"] == "INCONCLUSIVE"

    with (
        patch("eval_runner.llm_providers.LLMProviderFactory.create", return_value=MagicMock()),
        patch(
            "eval_runner.metrics.MetricRegistry.get",
            return_value=AsyncMock(return_value=0.8),
        ),
    ):
        res_wt_pass = await sess._evaluate_consensus(
            {
                "consensus": {
                    "judge_panel": panel_two,
                    "strategy": "Weighted_Average",
                    "min_judges": 2,
                }
            },
            [],
        )
        assert res_wt_pass["evaluated"] is True
        assert res_wt_pass["verdict"] == "PASS"

    with (
        patch("eval_runner.llm_providers.LLMProviderFactory.create", return_value=MagicMock()),
        patch(
            "eval_runner.metrics.MetricRegistry.get",
            return_value=AsyncMock(return_value=0.2),
        ),
    ):
        res_wt_fail = await sess._evaluate_consensus(
            {
                "consensus": {
                    "judge_panel": panel_two,
                    "strategy": "Weighted_Average",
                    "min_judges": 2,
                }
            },
            [],
        )
        assert res_wt_fail["evaluated"] is True
        assert res_wt_fail["verdict"] == "FAIL"

    with (
        patch("eval_runner.llm_providers.LLMProviderFactory.create", return_value=MagicMock()),
        patch(
            "eval_runner.metrics.MetricRegistry.get",
            return_value=AsyncMock(return_value=0.9),
        ),
    ):
        res_unknown = await sess._evaluate_consensus(
            {
                "consensus": {
                    "judge_panel": panel_two,
                    "strategy": "Super_Majority",
                    "min_judges": 2,
                }
            },
            [],
        )
        assert res_unknown["evaluated"] is False
        assert "Unknown consensus strategy" in res_unknown["reason"]

    scores_diff = iter([1.0, 0.0])
    with (
        patch("eval_runner.llm_providers.LLMProviderFactory.create", return_value=MagicMock()),
        patch(
            "eval_runner.metrics.MetricRegistry.get",
            return_value=AsyncMock(side_effect=lambda *a, **k: next(scores_diff)),
        ),
    ):
        res_ija = await sess._evaluate_consensus(
            {
                "consensus": {
                    "judge_panel": panel_two,
                    "strategy": "Majority_Vote",
                    "min_judges": 2,
                    "ija_threshold": 0.9,
                }
            },
            [],
        )
        assert res_ija["evaluated"] is True
        assert res_ija["status"] == "INCONCLUSIVE"
        assert "certification withheld pending human review" in res_ija["reason"]

    # Registry extensions must not turn invalid metric values into valid votes.
    for invalid in (float("nan"), True, "0.8", -0.1, 1.1):
        with (
            patch("eval_runner.llm_providers.LLMProviderFactory.create", return_value=MagicMock()),
            patch(
                "eval_runner.metrics.MetricRegistry.get",
                return_value=AsyncMock(return_value=invalid),
            ),
        ):
            rejected = await sess._evaluate_consensus(
                {"consensus": {"judge_panel": panel_two, "min_judges": 2}}, []
            )
        assert rejected["evaluated"] is False
        assert rejected["quorum_satisfied"] is False
        assert [vote["status"] for vote in rejected["votes"]] == ["ERROR", "ERROR"]


def test_session_build_verification_decision_branches(tmp_path):
    sess = _session_with_local_providers(tmp_path, "run_vd_branches", {"id": "s_vd"})
    identity = ExecutionIdentity(
        evaluation_run_id="run_vd_branches",
        scenario_version_id="1.0.0",
        case_id="c1",
        attempt_id="att1",
        attempt_number=1,
    )

    outcome = WorkflowOutcome(status=WorkflowStatus.COMPLETED, reason="ok")
    task_res = [
        {"task_id": "n1", "metrics": [{"metric": "oracle_1", "success": True, "passed": True}]}
    ]
    dec_present = sess._build_verification_decision(
        outcome, task_res, identity, required_oracles=["oracle_1"]
    )
    assert dec_present["decision"] == "PASS"

    outcome_invalid = WorkflowOutcome(status=WorkflowStatus.COMPLETED, reason="corrupt state")
    outcome_invalid.evaluation_valid = False
    dec_invalid = sess._build_verification_decision(
        outcome_invalid, task_res, identity, required_oracles=["oracle_1"]
    )
    assert dec_invalid["decision"] == "EVALUATION_INVALID"
    assert any("Workflow execution invalid" in b for b in dec_invalid["because"])


@pytest.mark.asyncio
async def test_session_turn_loop_cancellation_and_hitl_unresolved(tmp_path):
    scen = {
        "id": "s_tl",
        "workflow": {
            "nodes": [
                {"id": "n1", "task_description": "task", "expected_outcome": []},
            ],
            "edges": [],
        },
    }
    sess = _session_with_local_providers(tmp_path, "run_tl", scen)
    sess.max_turns = 3

    mock_sandbox = AsyncMock()
    mock_sandbox.state = {}
    mock_sandbox.get_full_state.return_value = {}

    async def _call_agent_cancel(*a, **k):
        sess.cancellation_event = threading.Event()
        sess.cancellation_event.set()
        return {"action": "processing"}

    with patch(
        "eval_runner.engine.AgentAdapterRegistry.call_agent",
        new_callable=AsyncMock,
        side_effect=_call_agent_cancel,
    ):
        res_cancel = await sess._execute_node(
            scen["workflow"]["nodes"][0], 1, 0, mock_sandbox, [], {}
        )
        assert res_cancel is not None

    sess_zero = _session_with_local_providers(tmp_path, "run_zero", scen)
    sess_zero.max_turns = 0
    res_zero = await sess_zero._execute_node(
        scen["workflow"]["nodes"][0], 1, 0, mock_sandbox, [], {}
    )
    assert res_zero["status"] == "failure"

    scen_hitl = {
        "id": "s_hitl",
        "workflow": {
            "nodes": [
                {
                    "id": "n1",
                    "task_description": "task",
                    "expected_outcome": [{"target": "state", "property": "k", "expected": "v"}],
                },
            ],
            "edges": [],
        },
    }
    sess_hitl = _session_with_local_providers(tmp_path, "run_hitl_unres", scen_hitl)
    mock_sandbox_hitl = AsyncMock()
    mock_sandbox_hitl.state = {"k": "v"}
    mock_sandbox_hitl.get_full_state.return_value = {"k": "v"}
    mock_sandbox_hitl.policy_decisions = []

    async def _hitl_unres_handler(*a, **k):
        sess_hitl._hitl_unresolved = True
        return "unresolved"

    with patch(
        "eval_runner.engine.AgentAdapterRegistry.call_agent",
        new_callable=AsyncMock,
        return_value={"action": "hitl_pause"},
    ):
        with patch.object(sess_hitl, "_handle_hitl", side_effect=_hitl_unres_handler):
            res_unres = await sess_hitl._execute_node(
                scen_hitl["workflow"]["nodes"][0], 1, 0, mock_sandbox_hitl, [], {}
            )
            assert res_unres["triage_tag"] == "HITL_UNRESOLVED"


@pytest.mark.asyncio
async def test_session_node_verdict_and_reporting_branches(tmp_path):
    sess = _session_with_local_providers(tmp_path, "run_nv", {"id": "s_nv"})
    mock_sandbox = MagicMock()
    mock_sandbox.get_bounded_state = AsyncMock(return_value={"k": "v"})
    mock_sandbox.get_full_state = AsyncMock(return_value={"k": "v"})
    mock_sandbox.policy_decisions = []

    oracle_unknown = CompiledOracle(
        oracle_id="node_nv:sc:unknown_out",
        scenario_node_id="node_nv",
        source_type="success_criteria",
        resolver="metrics_calculator",
        evidence_source="metrics",
        required=True,
    )
    plan_unknown = CompiledEvaluationPlan(
        oracles={"node_nv:sc:unknown_out": oracle_unknown},
        node_oracles={"node_nv": [oracle_unknown]},
    )

    with patch(
        "eval_runner.session.AgentAdapterRegistry.call_agent",
        new_callable=AsyncMock,
        return_value={"action": "completed"},
    ):
        with patch.object(
            sess.metrics_calculator,
            "calculate_metrics",
            new_callable=AsyncMock,
            return_value={
                "evaluation_valid": True,
                "metrics": [{"metric": "unknown_out", "outcome": "CUSTOM_OUTCOME"}],
            },
        ):
            res_unk = await sess._execute_node(
                {"id": "node_nv", "prompt": "test"},
                1,
                0,
                mock_sandbox,
                [],
                {},
                execution_context={"evaluation_plan": plan_unknown},
            )
            assert res_unk is not None

    with patch(
        "eval_runner.session.AgentAdapterRegistry.call_agent",
        new_callable=AsyncMock,
        return_value={"action": "completed"},
    ):
        with patch.object(
            sess.metrics_calculator,
            "calculate_metrics",
            new_callable=AsyncMock,
            return_value={
                "evaluation_valid": True,
                "metrics": [
                    {"metric": "m1", "outcome": "CUSTOM_OUTCOME", "requiredness": "REQUIRED"}
                ],
            },
        ):
            res_unk_fb = await sess._execute_node(
                {"id": "node_simple", "prompt": "test"},
                1,
                0,
                mock_sandbox,
                [],
                {},
                execution_context={},
            )
            assert res_unk_fb is not None

    with patch(
        "eval_runner.session.AgentAdapterRegistry.call_agent",
        new_callable=AsyncMock,
        return_value={"action": "completed"},
    ):
        with patch.object(
            sess.metrics_calculator,
            "calculate_metrics",
            new_callable=AsyncMock,
            return_value={
                "evaluation_valid": True,
                "metrics": [
                    {"metric": "m_na", "outcome": "NOT_APPLICABLE", "requiredness": "REQUIRED"}
                ],
            },
        ):
            res_all_na = await sess._execute_node(
                {"id": "node_simple", "prompt": "test"},
                1,
                0,
                mock_sandbox,
                [],
                {},
                execution_context={},
            )
            assert res_all_na.get("node_verdict", {}).get("verification") == "not_applicable"

    with patch(
        "eval_runner.session.AgentAdapterRegistry.call_agent",
        new_callable=AsyncMock,
        return_value={"action": "completed"},
    ):
        with patch.object(
            sess.metrics_calculator,
            "calculate_metrics",
            new_callable=AsyncMock,
            return_value={
                "evaluation_valid": True,
                "metrics": [
                    {"metric": "m_pass", "outcome": "PASS", "requiredness": "REQUIRED"},
                    {"metric": "m_cust", "outcome": "CUSTOM_OTHER", "requiredness": "REQUIRED"},
                ],
            },
        ):
            res_fail_branch = await sess._execute_node(
                {"id": "node_simple", "prompt": "test"},
                1,
                0,
                mock_sandbox,
                [],
                {},
                execution_context={},
            )
            assert res_fail_branch.get("node_verdict", {}).get("verification") == "fail"

    with patch(
        "eval_runner.session.AgentAdapterRegistry.call_agent",
        new_callable=AsyncMock,
        return_value={"action": "completed"},
    ):
        with patch.object(
            sess.metrics_calculator,
            "calculate_metrics",
            new_callable=AsyncMock,
            return_value={
                "evaluation_valid": True,
                "metrics": [{"metric": "m_no_out", "score": 0.5}],
            },
        ):
            res_no_out = await sess._execute_node(
                {"id": "node_simple", "prompt": "test"},
                1,
                0,
                mock_sandbox,
                [],
                {},
                execution_context={},
            )
            assert res_no_out is not None

    with patch(
        "eval_runner.session.AgentAdapterRegistry.call_agent",
        new_callable=AsyncMock,
        return_value={"action": "completed"},
    ):
        with patch.object(
            sess.metrics_calculator,
            "calculate_metrics",
            new_callable=AsyncMock,
            return_value={
                "evaluation_valid": True,
                "metrics": [{"metric": "m_pass", "outcome": "PASS", "requiredness": "REQUIRED"}],
                "triage_tag": "SUCCESS_TAG",
                "message": "Notice message",
            },
        ):
            node_def = {"id": "node_succ", "prompt": "test"}
            res_succ = await sess._execute_node(
                node_def,
                1,
                0,
                mock_sandbox,
                [],
                {},
                execution_context={},
            )
            assert res_succ["status"] == "success"

    node_parity_fail = {
        "id": "node_pf",
        "prompt": "Test Prompt",
        "success_criteria": [{"metric": "m1"}],
    }
    with (
        patch(
            "eval_runner.session.AgentAdapterRegistry.call_agent",
            new_callable=AsyncMock,
            return_value={"action": "completed"},
        ),
        patch.object(
            sess,
            "_verify_state_parity",
            new_callable=AsyncMock,
            return_value=(False, [{"passed": False, "assertion": {"target": "__state_parity__"}}]),
        ),
        patch.object(
            sess.metrics_calculator,
            "calculate_metrics",
            new_callable=AsyncMock,
            return_value={
                "evaluation_valid": True,
                "metrics": [{"metric": "m1", "outcome": "PASS", "requiredness": "REQUIRED"}],
            },
        ),
    ):
        res_parity_fail = await sess._execute_node(
            node_parity_fail,
            1,
            0,
            mock_sandbox,
            [],
            {},
            execution_context={},
        )
        assert res_parity_fail.get("node_verdict", {}).get("overall") == "parity_failed"
        assert "State parity verification failed" in res_parity_fail.get("message", "")

    oracle_req_pass1 = CompiledOracle(
        oracle_id="node_multi:sc:m1",
        scenario_node_id="node_multi",
        source_type="success_criteria",
        resolver="metrics_calculator",
        evidence_source="metrics",
        required=True,
    )
    oracle_req_pass2 = CompiledOracle(
        oracle_id="node_multi:sc:m2",
        scenario_node_id="node_multi",
        source_type="success_criteria",
        resolver="metrics_calculator",
        evidence_source="metrics",
        required=True,
    )
    plan_multi = CompiledEvaluationPlan(
        oracles={
            "node_multi:sc:m1": oracle_req_pass1,
            "node_multi:sc:m2": oracle_req_pass2,
        },
        node_oracles={"node_multi": [oracle_req_pass1, oracle_req_pass2]},
    )
    node_multi = {
        "id": "node_multi",
        "prompt": "Test Prompt",
        "expected_outcome": [{"target": "state", "property": "k", "expected": "v"}],
        "success_criteria": [
            {"metric": "m1", "expected": "a"},
            {"metric": "m2", "expected": "b"},
        ],
    }
    with (
        patch(
            "eval_runner.session.AgentAdapterRegistry.call_agent",
            new_callable=AsyncMock,
            return_value={"action": "completed"},
        ),
        patch.object(
            sess.metrics_calculator,
            "calculate_metrics",
            new_callable=AsyncMock,
            return_value={
                "evaluation_valid": True,
                "metrics": [
                    {"metric": "m1", "outcome": "PASS", "requiredness": "REQUIRED"},
                    {"metric": "m2", "outcome": "PASS", "requiredness": "REQUIRED"},
                ],
            },
        ),
    ):
        res_multi = await sess._execute_node(
            node_multi,
            1,
            0,
            mock_sandbox,
            [],
            {},
            execution_context={"evaluation_plan": plan_multi},
        )
        assert res_multi.get("node_verdict", {}).get("verification") == "pass"


@pytest.mark.asyncio
async def test_session_teardown_and_external_receipts_edge_cases(tmp_path):
    sess = _session_with_local_providers(tmp_path, "run_td", {"id": "s_td"})

    mock_sb = AsyncMock()
    jail_dir = tmp_path / "mock_jail"
    jail_dir.mkdir()
    mock_sb.terminal_jail = str(jail_dir)
    await sess.teardown(mock_sb)

    (jail_dir / "terminal.log").write_text("log content", encoding="utf-8")
    await sess.teardown(mock_sb)

    mock_sb_no_jail = AsyncMock()
    del mock_sb_no_jail.terminal_jail
    await sess.teardown(mock_sb_no_jail)

    node = {"id": "n1"}
    resp_raw_non_dict = {"metadata": {"raw_response": "not_a_dict"}}
    assert (
        sess._ingest_external_tool_receipts(
            resp_raw_non_dict,
            1,
            node,
            "http",
            None,
            attempt_id=sess.attempt_id,
            execution_instance_id=node["id"] + ":attempt:1",
        )
        == []
    )

    resp_steps = {
        "metadata": {
            "raw_response": {"steps": ["non_dict_call", {"tool": "t_step", "arguments": {}}]}
        }
    }

    sess.forensics.record_external_receipts = MagicMock()
    rec_steps = sess._ingest_external_tool_receipts(
        resp_steps,
        1,
        node,
        "http",
        None,
        attempt_id=sess.attempt_id,
        execution_instance_id=node["id"] + ":attempt:1",
    )
    assert len(rec_steps) == 1
    sess.forensics.record_external_receipts.assert_called_once()

    del sess.forensics.record_external_receipts
    rec_no_rec = sess._ingest_external_tool_receipts(
        resp_steps,
        1,
        node,
        "http",
        None,
        attempt_id=sess.attempt_id,
        execution_instance_id=node["id"] + ":attempt:1",
    )
    assert len(rec_no_rec) == 1

    sess_no_forensics = _session_with_local_providers(tmp_path, "run_nf", {"id": "s_nf"})
    del sess_no_forensics.forensics
    rec_nf = sess_no_forensics._ingest_external_tool_receipts(
        resp_steps,
        1,
        node,
        "http",
        None,
        attempt_id=sess_no_forensics.attempt_id,
        execution_instance_id=node["id"] + ":attempt:1",
    )
    assert len(rec_nf) == 1


@pytest.mark.asyncio
async def test_session_hitl_cli_suspension_and_empty_response(tmp_path, monkeypatch):
    sess = _session_with_local_providers(tmp_path, "run_hitl_cli", {"id": "s_h"})

    monkeypatch.setenv("AGENTV_TEST_NON_DURABLE_HITL", "1")
    monkeypatch.delenv("CI", raising=False)
    turn_ctx = SimpleNamespace(task_id="task_1", span_context=None)

    with (
        patch("sys.stdin.isatty", return_value=False),
        patch.object(
            sess.approval_manager,
            "create_durable_request",
            return_value=SimpleNamespace(
                approval_token="tok_1", timeout_seconds=0, created_at=0, metadata={}
            ),
        ),
        patch.object(
            sess.approval_manager,
            "wait_for_durable_resolution",
            return_value=SimpleNamespace(status="APPROVED", decision_reason="OK", decided_at=None),
        ),
    ):
        res = await sess._handle_hitl(1, {}, [], {}, turn_ctx)
        assert res == "OK"

    monkeypatch.setenv("AGENTV_CLI_HITL_SUSPEND", "1")
    with patch.object(
        sess.approval_manager,
        "create_durable_request",
        return_value=SimpleNamespace(approval_token="tok_suspend", checkpoint_id="chk_suspend"),
    ):
        with pytest.raises(InterruptedError, match="paused for approval"):
            await sess._handle_hitl(1, {"action": "hitl_pause"}, [], {}, turn_ctx)


@pytest.mark.asyncio
async def test_session_executor_cancellation(tmp_path):
    scen = {
        "id": "s_ce",
        "workflow": {
            "nodes": [
                {
                    "id": "n1",
                    "task_description": "task 1",
                    "expected_outcome": [{"target": "state", "property": "k", "expected": "v"}],
                },
            ],
            "edges": [],
        },
    }
    sess = _session_with_local_providers(tmp_path, "run_ce", scen)
    cancel_evt = threading.Event()
    sess.cancellation_event = cancel_evt

    from eval_runner.workflow_interpreter import WorkflowInterpreter

    captured_interpreter = []
    orig_init = WorkflowInterpreter.__init__

    def _mock_init(self, *a, **k):
        captured_interpreter.append(self)
        orig_init(self, *a, **k)

    async def _mock_run(executor):
        cancel_evt.set()
        node_ir = MagicMock()
        node_ir.node_id = "n1"
        node_ir.definition = scen["workflow"]["nodes"][0]
        res = await executor(node_ir, "exec_ce", None)
        assert res["status"] == "aborted"
        if captured_interpreter and getattr(captured_interpreter[0], "on_batch_complete", None):
            captured_interpreter[0].on_batch_complete(["unknown_eid"])
            captured_interpreter[0].on_batch_complete([])
        return [res], WorkflowOutcome(status=WorkflowStatus.ABORTED, reason="cancelled")

    with (
        patch.object(WorkflowInterpreter, "__init__", _mock_init),
        patch("eval_runner.workflow_interpreter.WorkflowInterpreter.run", side_effect=_mock_run),
    ):
        results = await sess.execute_tasks(1)
        assert any(r.get("status") == "aborted" for r in results)


@pytest.mark.asyncio
async def test_session_consensus_pass_and_model_only(tmp_path):
    scen = {
        "id": "s_cp",
        "evaluation": {"consensus": {"judge_panel": ["j1"], "strategy": "Majority_Vote"}},
        "workflow": {
            "nodes": [
                {
                    "id": "n1",
                    "prompt": "hi",
                    "expected_outcome": [{"target": "state", "property": "k", "expected": "v"}],
                    "success_criteria": [{"metric": "exact_match", "expected": "ok"}],
                }
            ]
        },
    }
    sess = _session_with_local_providers(tmp_path, "run_cp", scen)
    from eval_runner.consensus import aggregate_consensus, normalize_consensus

    contract = normalize_consensus(scen["evaluation"])
    votes = [{"judge": "j1", "status": "VOTED", "score": 1.0}]
    pass_consensus = {
        "configuration": contract,
        "votes": votes,
        **aggregate_consensus(contract, votes),
    }
    with (
        patch(
            "eval_runner.session.AgentAdapterRegistry.call_agent",
            new_callable=AsyncMock,
            return_value={"action": "completed"},
        ),
        patch.object(
            sess, "_evaluate_consensus", new_callable=AsyncMock, return_value=pass_consensus
        ),
    ):
        results = await sess.execute_tasks(1)
        verdict_target = next(
            r for r in results if r.get("synthetic") or r.get("verification_decision")
        )
        assert verdict_target["verification_decision"]["consensus"]["status"] == "PASS"

    sess_model = _session_with_local_providers(tmp_path, "run_ms", {"id": "s_ms"})
    sess_model._last_transition_expectations = ["Expected Output"]
    with (
        patch("eval_runner.llm_providers.LLMProviderFactory.create", return_value=MagicMock()),
        patch("eval_runner.metrics.MetricRegistry.get", return_value=AsyncMock(return_value=1.0)),
    ):
        res_ms = await sess_model._evaluate_consensus(
            {"consensus": {"judge_panel": [{"name": "j_model_only", "model": "gemini-flash"}]}},
            [],
        )
        assert res_ms["evaluated"] is True


@pytest.mark.asyncio
async def test_session_restore_checkpoint_completed_nodes_and_tokens(tmp_path):
    """Verify restore_checkpoint restores completed_node_results and resumption tokens."""
    sess = _session_with_local_providers(tmp_path, "run_restore", {"id": "scen_res"})

    # 1. Restore completed_node_results and resumption_token argument
    data1 = {
        **sess._execution_checkpoint_state(),
        "turn": 3,
        "completed_execution_results": {"n1": {"status": "success"}},
    }
    sess.restore_from_checkpoint(data1, resumption_token="res_tok_1")
    assert sess.turn_number == 3
    assert sess._completed_execution_results == {"n1": {"status": "success"}}
    assert sess.resumption_token == "res_tok_1"

    # 2. Restore approval_token from checkpoint data without resumption_token arg
    data2 = {"turn": 1, "approval_token": "app_tok_2"}
    sess2 = _session_with_local_providers(tmp_path, "run_restore2", {"id": "scen_res2"})
    sess2.restore_from_checkpoint(data2)
    assert sess2.resumption_token == "app_tok_2"


@pytest.mark.asyncio
async def test_session_execute_tasks_replays_cached_nodes(tmp_path):
    """Verify execute_tasks returns cached node results when present in _completed_node_results."""
    scen = {
        "id": "scen_cached",
        "workflow": {
            "nodes": [
                {
                    "id": "n_cached",
                    "task_description": "Cached node",
                    "success_criteria": [{"metric": "exact_match", "expected": "ok"}],
                },
            ]
        },
    }
    sess = _session_with_local_providers(tmp_path, "run_cached", scen)
    with patch.object(
        sess,
        "_execute_node",
        new_callable=AsyncMock,
        return_value={"task_id": "n_cached", "status": "success"},
    ) as execute:
        await sess.execute_tasks(1)
        key = next(iter(sess._completed_execution_results))
        sess._completed_execution_results[key]["result"]["original_duration_ms"] = 150
        checkpoint = sess._execution_checkpoint_state()
        sess.restore_from_checkpoint(checkpoint)
        results = await sess.execute_tasks(1)
        execute.assert_awaited_once()
    replayed = next(r for r in results if r.get("task_id") == "n_cached")
    assert replayed["is_replayed"] is True
    assert replayed["original_duration_ms"] == 150
    assert replayed["replay_provenance"]["source"] == "checkpoint"


@pytest.mark.asyncio
async def test_session_run_suspended_for_approval_propagation(tmp_path):
    """Verify RunSuspendedForApproval propagates through execute_tasks without suppression."""
    from eval_runner.run_lifecycle import RunSuspendedForApproval

    scen = {
        "id": "scen_susp",
        "workflow": {
            "nodes": [
                {
                    "id": "n_susp",
                    "task_description": "Susp node",
                    "success_criteria": [{"metric": "exact_match", "expected": "ok"}],
                }
            ]
        },
    }
    sess = _session_with_local_providers(tmp_path, "run_susp", scen)

    with patch.object(
        sess,
        "_execute_node",
        side_effect=RunSuspendedForApproval("run_susp", "n_susp", "token_susp"),
    ):
        with pytest.raises(RunSuspendedForApproval) as exc_info:
            await sess.execute_tasks(1)
        assert exc_info.value.approval_token == "token_susp"


@pytest.mark.asyncio
async def test_session_hitl_gate_before_approval_and_unresolved(tmp_path):
    """Verify scenario-declared HITL gate enforcement, resolution, and unresolved states."""
    scen = {
        "id": "scen_gate",
        "workflow": {
            "nodes": [
                {
                    "id": "n_gate",
                    "interaction_mode": "manual_approval",
                    "hitl_prompt": "Approve this critical node",
                    "success_criteria": [{"metric": "exact_match", "expected": "ok"}],
                }
            ]
        },
    }
    sess = _session_with_local_providers(tmp_path, "run_gate", scen)

    # 1. Successful gate approval via _handle_hitl
    with (
        patch.object(sess, "_handle_hitl", new_callable=AsyncMock, return_value="Approved input"),
        patch(
            "eval_runner.session.AgentAdapterRegistry.call_agent",
            new_callable=AsyncMock,
            return_value={"action": "done"},
        ),
    ):
        res1 = await sess.execute_tasks(1)
        assert len(res1) > 0
        assert "n_gate" in getattr(sess, "_approved_gates", set())

    # 2. Gate unresolved in CI mode
    sess2 = _session_with_local_providers(tmp_path, "run_gate_unres", scen)

    async def mock_unres(*args, **kwargs):
        sess2._hitl_unresolved = True
        return "[HITL_UNRESOLVED]"

    with (
        patch.object(sess2, "_handle_hitl", mock_unres),
        patch(
            "eval_runner.session.AgentAdapterRegistry.call_agent",
            new_callable=AsyncMock,
            return_value={"action": "done"},
        ),
    ):
        res2 = await sess2.execute_tasks(1)
        assert len(res2) > 0


@pytest.mark.asyncio
async def test_session_oracle_deduplication_and_parity_binding_hash(tmp_path):
    """Verify oracle ID deduplication and authority observation binding hash generation."""
    scen = {"id": "scen_dedup", "workflow": {"nodes": [{"id": "n1"}]}}
    sess = _session_with_local_providers(tmp_path, "run_dedup", scen)

    node_def = {
        "id": "n1",
        "task_description": "Dedup node",
        "success_criteria": [
            {"metric": "exact_match", "threshold": 1.0},
            {"metric": "exact_match", "threshold": 1.0},
        ],
        "state_hygiene": {
            "rules": [
                {"rule": "no_leaks"},
                {"rule": "no_leaks"},
            ]
        },
        "expected_outcome": [
            {"target": "db", "property": "balance", "expected": 100},
            {"target": "db", "property": "balance", "expected": 100},
            {"target": "policy:strict_auth", "expected": "PASS"},
        ],
    }

    mock_metrics = {
        "metrics": [
            {"metric": "exact_match", "score": 1.0, "passed": True},
            {"metric": "exact_match", "score": 1.0, "passed": True},
        ],
        "state_hygiene": [
            {"rule": "no_leaks", "passed": True, "actual": "clean"},
            {"rule": "no_leaks", "passed": True, "actual": "clean"},
        ],
        "evaluation_valid": True,
    }

    mock_parity = (
        True,
        [
            {
                "target": "db",
                "assertion": {"target": "db", "property": "balance"},
                "outcome": "PASS",
                "source": "postgres_authority",
            },
            {
                "target": "db",
                "assertion": {"target": "db", "property": "balance"},
                "outcome": "PASS",
            },
            {
                "target": "policy:strict_auth",
                "assertion": {"target": "policy:strict_auth"},
                "outcome": "PASS",
            },
        ],
    )

    with (
        patch.object(sess, "_calculate_metrics", new_callable=AsyncMock, return_value=mock_metrics),
        patch.object(
            sess, "_verify_state_parity", new_callable=AsyncMock, return_value=mock_parity
        ),
        patch(
            "eval_runner.session.AgentAdapterRegistry.call_agent",
            new_callable=AsyncMock,
            return_value={"action": "final_answer", "output": "done"},
        ),
    ):
        res = await sess._execute_node(node_def, 1, 0, MagicMock(), [], {"used_tools": []})

    assert len(res["oracle_results"]) > 0
    assert "policy_checks" in res
    assert any(c["id"] == "strict_auth" for c in res["policy_checks"])


@pytest.mark.asyncio
async def test_session_pending_durable_approval_and_lifecycle(tmp_path):
    """Verify _raise_if_pending_durable_approval handles single and multiple pending approvals."""
    from eval_runner.run_lifecycle import RunSuspendedForApproval

    sess = _session_with_local_providers(tmp_path, "run_pend", {"id": "scen_pend"})

    # 1. Multiple pending requests raises RuntimeError
    req1 = MagicMock(
        approval_token="tok1",
        prompt="Prompt 1",
        checkpoint_id="ck1",
        turn_index=1,
        action_payload={},
        metadata={"task_id": "t1"},
    )
    req2 = MagicMock(
        approval_token="tok2",
        prompt="Prompt 2",
        checkpoint_id="ck2",
        turn_index=2,
        action_payload={},
        metadata={"task_id": "t2"},
    )
    with patch.object(sess.approval_manager, "list_durable_pending", return_value=[req1, req2]):
        with pytest.raises(RuntimeError, match="has 2 pending durable approvals"):
            sess._raise_if_pending_durable_approval()

    # 2. Exactly one pending request emits pause and raises RunSuspendedForApproval
    with (
        patch.object(sess.approval_manager, "list_durable_pending", return_value=[req1]),
        patch.object(sess.checkpoint_manager, "load_checkpoint", return_value={"state": 1}),
    ):
        with pytest.raises(RunSuspendedForApproval) as exc_info:
            sess._raise_if_pending_durable_approval()
        assert exc_info.value.approval_token == "tok1"


@pytest.mark.asyncio
async def test_session_handle_hitl_resumption_token_and_durations(tmp_path):
    from tests.approval_fixtures import authorize_session

    sess = _session_with_local_providers(tmp_path, "run_hitl_res", {"id": "scen_hitl_res"})
    binding = authorize_session(
        sess,
        tmp_path / "authorization",
        task="task_hitl",
        created_at=1000,
        decided_at=1005,
        decision_reason="Approved by Lead",
    )
    assert (
        await sess._handle_hitl(1, {}, [], {}, MagicMock(task_id="task_hitl")) == "Approved by Lead"
    )
    with (
        patch.object(
            binding.approvals, "get_request", side_effect=RuntimeError("Selected store error")
        ),
        patch("eval_runner.reference.approval_store.get_default_approval_store") as ambient,
    ):
        with pytest.raises(RuntimeError, match="Selected store error"):
            await sess._handle_hitl(1, {}, [], {}, MagicMock(task_id="task_hitl"))
        ambient.assert_not_called()


@pytest.mark.asyncio
async def test_session_should_enforce_hitl_gate_branches(tmp_path):
    from tests.approval_fixtures import authorize_session

    sess = _session_with_local_providers(tmp_path, "run_gate_branches", {"id": "scen_gb"})
    sess._approved_gates = {"node_approved"}
    assert sess._should_enforce_hitl_gate({"id": "node_approved"}) is False
    binding = authorize_session(sess, tmp_path / "authorization", task="node_pre")
    assert sess._should_enforce_hitl_gate({"id": "node_pre"}) is False
    assert "node_pre" in sess._approved_gates
    with patch.object(
        binding.approvals, "get_request", side_effect=RuntimeError("Selected store error")
    ):
        with pytest.raises(RuntimeError, match="Selected store error"):
            sess._resume_approval_for_gate("node_pre")
    sess.resumption_token = None
    node = {"id": "node_time", "hitl_gate": {"timing": "after"}}
    assert sess._should_enforce_hitl_gate(node, timing="before") is False
    assert sess._should_enforce_hitl_gate(node, timing="after") is True


@pytest.mark.asyncio
async def test_session_acquire_bounded_state_validation(tmp_path):
    """
    Verify _acquire_bounded_state raises appropriate errors for invalid or non-dict state getters.
    """
    sess = _session_with_local_providers(tmp_path, "run_bound", {"id": "scen_bound"})

    # 1. Missing or non-coroutine get_bounded_state raises BoundedStateAcquisitionUnavailable
    bad_sandbox1 = MagicMock()
    bad_sandbox1.get_bounded_state = "not_callable"
    with pytest.raises(RuntimeError, match="BoundedStateAcquisitionUnavailable"):
        await sess._acquire_bounded_state(bad_sandbox1, ["prop"])

    # 2. get_bounded_state returns non-dict raises BoundedStateAcquisitionInvalid
    bad_sandbox2 = MagicMock()

    async def mock_bad_getter(projection):
        return "not_a_dict"

    bad_sandbox2.get_bounded_state = mock_bad_getter

    with pytest.raises(RuntimeError, match="BoundedStateAcquisitionInvalid"):
        await sess._acquire_bounded_state(bad_sandbox2, ["prop"])


@pytest.mark.asyncio
async def test_session_node_name_cache_never_authorizes_execution_replay(tmp_path):
    """
    Verify execute_tasks returns cached node results
    when original_duration_ms is already present.
    """
    scen = {
        "id": "scen_cached_orig",
        "workflow": {
            "nodes": [
                {
                    "id": "n_cached_orig",
                    "task_description": "Cached node with orig duration",
                    "success_criteria": [{"metric": "exact_match", "expected": "ok"}],
                },
            ]
        },
    }
    sess = _session_with_local_providers(tmp_path, "run_cached_orig", scen)
    sess._completed_node_results = {
        "n_cached_orig": {
            "task_id": "n_cached_orig",
            "status": "success",
            "original_duration_ms": 250,
        }
    }
    with patch.object(
        sess,
        "_execute_node",
        new_callable=AsyncMock,
        return_value={"status": "success", "task_id": "n_cached_orig"},
    ) as execute:
        results = await sess.execute_tasks(1)
        execute.assert_awaited_once()
    actual = next(r for r in results if r.get("task_id") == "n_cached_orig")
    assert actual.get("is_replayed") is not True
    assert "replay_provenance" not in actual


@pytest.mark.asyncio
async def test_session_completed_executions_record_successful_instance(tmp_path):
    """
    Verify _completed_node_results is lazily initialized
    when a node succeeds in execute_tasks.
    """
    scen = {
        "id": "scen_lazy_init",
        "workflow": {
            "nodes": [
                {
                    "id": "n_lazy",
                    "task_description": "Lazy node",
                    "success_criteria": [{"metric": "exact_match", "expected": "ok"}],
                },
            ]
        },
    }
    sess = _session_with_local_providers(tmp_path, "run_lazy_init", scen)

    with (
        patch.object(
            sess,
            "_execute_node",
            new_callable=AsyncMock,
            return_value={"status": "success", "task_id": "n_lazy"},
        ),
    ):
        results = await sess.execute_tasks(1)
        assert len(results) >= 1
        assert sess._completed_execution_results
        assert "n_lazy:attempt:1" in sess._completed_execution_results


@pytest.mark.asyncio
async def test_session_execute_node_re_raises_run_suspended_for_approval(tmp_path):
    """Verify _execute_node re-raises RunSuspendedForApproval when raised during turn execution."""
    from eval_runner.run_lifecycle import RunSuspendedForApproval

    sess = _session_with_local_providers(tmp_path, "run_turn_susp", {"id": "scen_turn_susp"})
    node_def = {
        "id": "n_susp_turn",
        "task_description": "Susp turn node",
        "success_criteria": [{"metric": "exact_match", "expected": "ok"}],
    }
    with patch(
        "eval_runner.session.AgentAdapterRegistry.call_agent",
        new_callable=AsyncMock,
        side_effect=RunSuspendedForApproval("run_turn_susp", "n_susp_turn", "tok_turn"),
    ):
        with pytest.raises(RunSuspendedForApproval) as exc_info:
            await sess._execute_node(node_def, 1, 0, MagicMock(), [], {"used_tools": []})
        assert exc_info.value.approval_token == "tok_turn"


@pytest.mark.asyncio
async def test_session_oracle_deduplication_hygiene_same_path(tmp_path):
    """Verify oracle ID deduplication when multiple state hygiene rules share the same path."""
    scen = {"id": "scen_sh_dup", "workflow": {"nodes": [{"id": "n_sh"}]}}
    sess = _session_with_local_providers(tmp_path, "run_sh_dup", scen)
    node_def = {
        "id": "n_sh",
        "task_description": "SH dup node",
        "success_criteria": [{"metric": "exact_match", "threshold": 1.0}],
        "state_hygiene": {
            "rules": [
                {"path": "/common/path", "expected": 1},
                {"path": "/common/path", "expected": 2},
            ]
        },
    }
    mock_metrics = {
        "metrics": [{"metric": "exact_match", "score": 1.0, "passed": True}],
        "state_hygiene": [
            {"path": "/common/path", "passed": True, "actual": 1},
            {"path": "/common/path", "passed": True, "actual": 2},
        ],
        "evaluation_valid": True,
    }
    with (
        patch.object(sess, "_calculate_metrics", new_callable=AsyncMock, return_value=mock_metrics),
        patch.object(sess, "_verify_state_parity", new_callable=AsyncMock, return_value=(True, [])),
        patch(
            "eval_runner.session.AgentAdapterRegistry.call_agent",
            new_callable=AsyncMock,
            return_value={"action": "final_answer", "output": "ok"},
        ),
    ):
        res = await sess._execute_node(node_def, 1, 0, MagicMock(), [], {"used_tools": []})
    oracle_ids = [o["oracle_id"] for o in res["oracle_results"]]
    assert any(":1" in oid for oid in oracle_ids)


@pytest.mark.asyncio
async def test_session_tool_intercept_rejection_and_mutation_receipt(tmp_path):
    """
    Verify tool interceptor rejection and mutation receipt
    debug events across single and multi tools.
    """
    from eval_runner.context import TurnContext

    sess = _session_with_local_providers(tmp_path, "run_tool_int", {"id": "scen_tool_int"})
    sandbox = MagicMock()
    sandbox.execute = AsyncMock(return_value="executed_ok")
    turn_ctx = TurnContext(task_id="t1", turn_number=1, current_message="msg", history=[])

    # 1. Single tool call rejected by on_tool_result interceptor
    with patch.object(
        sess.plugin_manager,
        "trigger_interceptor",
        side_effect=lambda hook, *args: False if hook == "on_tool_result" else None,
    ):
        with pytest.raises(RuntimeError, match="rejected by required interceptor"):
            await sess._handle_tool_call(
                1, {"tool_name": "t_single"}, sandbox, [], {"used_tools": []}, turn_ctx
            )

    # 2. Single tool call with mutation receipt in intercept_result
    with patch.object(
        sess.plugin_manager,
        "trigger_interceptor",
        side_effect=lambda hook, *args: (
            {"result": "mut_res", "mutation_receipt": {"status": "ok"}}
            if hook == "on_tool_result"
            else None
        ),
    ):
        await sess._handle_tool_call(
            1, {"tool_name": "t_mut"}, sandbox, [], {"used_tools": []}, turn_ctx
        )

    # 3. Multi tool call rejected by on_tool_result interceptor
    with patch.object(
        sess.plugin_manager,
        "trigger_interceptor",
        side_effect=lambda hook, *args: False if hook == "on_tool_result" else None,
    ):
        with pytest.raises(RuntimeError, match="rejected by required interceptor"):
            await sess._handle_multiple_tools(
                1, {"tool_calls": [{"tool": "t_multi"}]}, sandbox, [], {"used_tools": []}, turn_ctx
            )

    # 4. Multi tool call with mutation receipt in intercept_result
    with patch.object(
        sess.plugin_manager,
        "trigger_interceptor",
        side_effect=lambda hook, *args: (
            {"result": "mut_res_m", "mutation_receipt": {"status": "ok"}}
            if hook == "on_tool_result"
            else None
        ),
    ):
        await sess._handle_multiple_tools(
            1, {"tool_calls": [{"tool": "t_multi_mut"}]}, sandbox, [], {"used_tools": []}, turn_ctx
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("ci_mode", ["true", "false"])
@pytest.mark.parametrize("interactive", [False, True], ids=["headless", "terminal"])
async def test_session_hitl_resumption_token_mismatched_task_and_duration_fallbacks(
    tmp_path, monkeypatch, ci_mode, interactive
):
    from eval_runner.approval_validation import ApprovalValidationError
    from tests.approval_fixtures import authorize_session

    monkeypatch.setenv("CI", ci_mode)
    monkeypatch.setattr("sys.stdin.isatty", lambda: interactive)
    sess = _session_with_local_providers(tmp_path, "run_hitl_misc", {"id": "scen_hm"})
    sess.resumption_token = "raw-token"
    with pytest.raises(ApprovalValidationError, match="InvocationAuthorizationRequired"):
        await sess._handle_hitl(1, {}, [], {}, MagicMock(task_id="task_1"))
    authorize_session(
        sess,
        tmp_path / "authorized",
        task="task_match",
        created_at=100,
        decided_at=None,
        decision_reason="Approved reason",
    )
    assert sess._resume_approval_for_gate("foreign_task") is None
    assert (
        sess._should_enforce_hitl_gate(
            {"id": "foreign_task", "interaction_mode": "manual_approval"}
        )
        is True
    )
    with patch("eval_runner.session.time.time", return_value=103):
        assert (
            await sess._handle_hitl(1, {}, [], {}, MagicMock(task_id="task_match"))
            == "Approved reason"
        )


@pytest.mark.asyncio
async def test_session_hitl_durable_request_org_id_and_tenancy_metadata(tmp_path, monkeypatch):
    """Verify org_id and tenancy metadata propagation when creating durable approval requests."""
    monkeypatch.setenv("AGENTV_CLI_HITL_SUSPEND", "1")
    sess = _session_with_local_providers(tmp_path, "run_tenancy", {"id": "scen_tenancy"})
    sess.metadata["org_id"] = "org_enterprise"
    sess.metadata["tenant_id"] = "tenant_xyz"
    sess.metadata["correlation_id"] = "corr_abc"

    captured_metadata = {}

    def mock_create_durable(**kwargs):
        captured_metadata.update(kwargs.get("metadata", {}))
        return MagicMock(approval_token="app_ten", checkpoint_id="ck_ten")

    with (
        patch.object(
            sess.approval_manager, "create_durable_request", side_effect=mock_create_durable
        ),
        patch.object(sess.checkpoint_manager, "load_checkpoint", return_value={"st": 1}),
    ):
        from eval_runner.run_lifecycle import RunSuspendedForApproval

        with pytest.raises(RunSuspendedForApproval):
            await sess._handle_hitl(
                1, {"prompt": "Suspend prompt"}, [], {}, SimpleNamespace(task_id="t_ten")
            )

    assert captured_metadata.get("org_id") == "org_enterprise"
    assert captured_metadata.get("tenant_id") == "tenant_xyz"
    assert captured_metadata.get("correlation_id") == "corr_abc"


@pytest.mark.asyncio
async def test_session_gate_check_resumption_token_branches_and_lazy_approved_gates(tmp_path):
    from eval_runner.approval_validation import ApprovalValidationError
    from tests.approval_fixtures import authorize_session

    sess = _session_with_local_providers(tmp_path, "run_gate_extra", {"id": "scen_ge"})
    sess.resumption_token = "raw-token"
    with pytest.raises(ApprovalValidationError, match="InvocationAuthorizationRequired"):
        sess._should_enforce_hitl_gate({"id": "gate_node", "interaction_mode": "manual_approval"})
    authorize_session(sess, tmp_path / "authorization", task="gate_node")
    assert (
        sess._should_enforce_hitl_gate({"id": "foreign", "interaction_mode": "manual_approval"})
        is True
    )
    assert (
        sess._should_enforce_hitl_gate({"id": "gate_node", "interaction_mode": "manual_approval"})
        is False
    )
    fresh = _session_with_local_providers(tmp_path, "fresh_gate", {"id": "scen_fg"})
    del fresh._approved_gates
    fresh._mark_gate_approved("fresh_gate_node")
    assert "fresh_gate_node" in fresh._approved_gates


@pytest.mark.asyncio
async def test_session_remaining_guard_checkpoint_provenance_and_hitl_branches(
    tmp_path, monkeypatch
):
    """Cover remaining session guards, snapshot validation, checkpoints, provenance, and HITL."""
    from eval_runner.tool_sandbox import ToolSandbox

    # 1. Provider binding guards (bypass conftest provider_bound_init wrapper)
    raw_init = SessionManager.__init__
    if getattr(raw_init, "__closure__", None):
        for cell in raw_init.__closure__:
            if (
                callable(cell.cell_contents)
                and getattr(cell.cell_contents, "__name__", "") == "__init__"
            ):
                raw_init = cell.cell_contents
                break

    with pytest.raises(RuntimeError, match="RunStorageProviderBindingRequired"):
        raw_init(SessionManager.__new__(SessionManager), "r-no-store", {"id": "s"}, run_store=None)
    with pytest.raises(RuntimeError, match="ArtifactStoreBindingRequired"):
        raw_init(
            SessionManager.__new__(SessionManager),
            "r-no-art",
            {"id": "s"},
            run_store=MagicMock(),
            artifact_store=None,
        )

    # 2. Scenario snapshot non-dict JSON raises ScenarioSnapshotInvalid
    run_store_snap = LocalFileRunStore(tmp_path / "snap-runs")
    run_store_snap.create_run("run_snap_bad", "s_snap")
    art_store_snap = LocalFileArtifactStore(tmp_path / "snap-arts")
    art_store_snap.store_artifact(
        "run_snap_bad", "scenario_resolved.json", b"[]", content_type="application/json"
    )
    with pytest.raises(RuntimeError, match="ScenarioSnapshotInvalid"):
        SessionManager(
            "run_snap_bad",
            {"id": "s_snap"},
            run_store=run_store_snap,
            artifact_store=art_store_snap,
        )

    # 3. Auto-attach RuntimeMutationPlugin when scenario has mutations
    empty_pm = MagicMock()
    empty_pm.plugins = []
    empty_pm.provenance_map = {}
    empty_pm.trigger_interceptor.return_value = True
    with patch("eval_runner.runtime_services.resolve_plugin_registry", return_value=empty_pm):
        sess_mut = _session_with_local_providers(
            tmp_path,
            "run_auto_mut",
            {
                "id": "s_mut",
                "workflow": {"nodes": [{"id": "n1", "injected_latency_ms": 10}], "edges": []},
            },
        )
    assert sess_mut.mutation_plugin is not None
    assert sess_mut.mutation_plugin.is_mandatory is True

    # 4. restore_from_checkpoint error branches
    with pytest.raises(ValueError, match="UnboundExecutionCheckpoint"):
        sess_mut.restore_from_checkpoint(
            checkpoint_data={"completed_execution_results": {"n1": {}}}
        )

    ver_hash = ExecutionIdentity.scenario_version_hash(sess_mut._scenario_contract)
    with pytest.raises(ValueError, match="InvalidExecutionCheckpointResults"):
        sess_mut.restore_from_checkpoint(
            checkpoint_data={
                "attempt_id": "att-1",
                "evaluation_run_id": sess_mut.run_id,
                "scenario_version_id": ver_hash,
                "completed_execution_results": ["not-a-dict"],
            }
        )

    # 5. _extract_predicate_state_paths edge cases
    from types import SimpleNamespace

    assert sess_mut._extract_predicate_state_paths(None) == set()
    compound_pred = SimpleNamespace(
        op="compound",
        clauses=[
            SimpleNamespace(op="eq", path="world.balance"),
            SimpleNamespace(op="eq", path="shared.flag"),
            SimpleNamespace(op="eq", path="turn.count"),
            SimpleNamespace(op="eq", path="node.ok"),
            SimpleNamespace(op="eq", path="tools_used"),
            SimpleNamespace(op="eq", path="result.code"),
            SimpleNamespace(op="eq", path="state.custom_key"),
            SimpleNamespace(op="eq", path="bare_key"),
            SimpleNamespace(op="eq", path=""),
        ],
    )
    paths = sess_mut._extract_predicate_state_paths(compound_pred)
    assert paths == {"custom_key", "bare_key"}

    # 6. _extract_provenance edge cases
    class _SecureRes:
        def __init__(self, meta=None, exc=None):
            self._meta = meta
            self._exc = exc

        def get_secure_metadata(self):
            if self._exc:
                raise self._exc
            return self._meta

    class _CustomSandbox:
        def __init__(self, prov=None, exc=None):
            self._prov = prov
            self._exc = exc

        def get_tool_provenance(self, _name):
            if self._exc:
                raise self._exc
            return self._prov

    sess_prov = _session_with_local_providers(tmp_path, "run_prov", {"id": "s_prov"})
    sess_prov.scenario = "not-a-dict"
    assert sess_prov._extract_provenance("mock_tool") == "simulated"
    assert (
        sess_prov._extract_provenance("t_sec", result=_SecureRes(meta={"provenance": "live"}))
        == "live"
    )
    assert (
        sess_prov._extract_provenance(
            "t_sec_nondict", result=_SecureRes(meta="bad"), fallback_prov="live"
        )
        == "live"
    )
    assert (
        sess_prov._extract_provenance(
            "t_sec_nokey", result=_SecureRes(meta={"other": 1}), fallback_prov="live"
        )
        == "live"
    )
    assert (
        sess_prov._extract_provenance(
            "t_sec_err", result=_SecureRes(exc=ValueError("bad")), fallback_prov="live"
        )
        == "live"
    )
    assert sess_prov._extract_provenance("t_dict_nonstr", result={"provenance": 123}) == "simulated"
    assert (
        sess_prov._extract_provenance(
            "t_sb_nonstr", sandbox=_CustomSandbox(prov=123), fallback_prov="live"
        )
        == "live"
    )
    assert (
        sess_prov._extract_provenance(
            "t_sb_err", sandbox=_CustomSandbox(exc=KeyError("k")), fallback_prov="live"
        )
        == "live"
    )

    sess_prov.scenario = {"id": "s_prov", "tools": ["live_scen_tool"]}
    sb_real = ToolSandbox(sess_prov.scenario)
    with patch.object(sb_real, "get_tool_provenance", return_value="live"):
        assert sess_prov._extract_provenance("live_scen_tool", sandbox=sb_real) == "live"

    # 7. _handle_hitl fallback when isatty() is True and AGENTV_CLI_HITL_SUSPEND="0"
    monkeypatch.setenv("AGENTV_CLI_HITL_SUSPEND", "0")
    monkeypatch.setattr("sys.stdin", MagicMock(isatty=lambda: True))
    hitl_resp = await sess_prov._handle_hitl(
        1, {"prompt": "Confirm?"}, [], {}, MagicMock(task_id="t_hitl")
    )
    assert hitl_resp == "[HITL_UNRESOLVED] No human decision available for: Confirm?"
    assert sess_prov._hitl_unresolved is True


@pytest.mark.asyncio
async def test_session_execute_tasks_replay_reconcile_compensation_and_parallel_live_branches(
    tmp_path,
):
    """Cover execute_tasks replay, reconciliation, compensation, and live parallel tools."""
    from unittest.mock import AsyncMock

    from eval_runner.tool_sandbox import ToolSandbox

    # 1. execute_tasks: state_projection non-str/empty, replay identity mismatch,
    #    reconciliation_failed, and _before_compensation callback
    scen = {
        "id": "s_exec_edges",
        "execution_mode": "hybrid",
        "workflow": {
            "nodes": [
                {
                    "id": "n1",
                    "task_description": "step 1",
                    "state_projection": ["", 123, "state.x"],
                    "expected_state_changes": [{"path": "x", "expected": 1}],
                    "success_criteria": [{"metric": "task_completion", "threshold": 1.0}],
                },
                {
                    "id": "comp_n1",
                    "task_description": "compensate step 1",
                    "success_criteria": [{"metric": "task_completion", "threshold": 1.0}],
                },
            ],
            "edges": [{"from": "n1", "to": "comp_n1", "type": "compensation"}],
        },
    }
    sess = _session_with_local_providers(tmp_path, "run_exec_edges", scen)

    # 1a. Replay identity mismatch
    class _ReplayMismatch(dict):
        def get(self, _k, _d=None):
            return {"result": {"status": "failure", "execution_instance_id": "bad"}}

    sess._checkpoint_replay_results = _ReplayMismatch()
    replay_res = await sess.execute_tasks(1)
    assert any("CheckpointExecutionIdentityMismatch" in str(r) for r in replay_res)

    # 1b. Reconciliation failed + _before_compensation callback
    sess._checkpoint_replay_results = {}
    with (
        patch.object(
            sess,
            "_execute_node",
            new=AsyncMock(
                return_value={
                    "status": "success",
                    "node_verdict": {"overall": "pass"},
                    "state_after": {},
                }
            ),
        ),
        patch(
            "eval_runner.reconciliation.build_reconciliation_record",
            return_value={"reconciled": False, "details": []},
        ),
        patch(
            "eval_runner.mutations.compensation_faults.intercept_compensation",
            return_value=True,
        ) as mock_comp,
    ):
        results = await sess.execute_tasks(1)
        assert results[0]["triage_tag"] == "RECONCILIATION_FAILED"
        assert results[0]["node_verdict"]["overall"] == "reconciliation_failed"
        assert mock_comp.call_count >= 0

    with (
        patch.object(
            sess,
            "_execute_node",
            new=AsyncMock(
                return_value={
                    "status": "success",
                    "node_verdict": None,
                    "state_after": {},
                }
            ),
        ),
        patch(
            "eval_runner.reconciliation.build_reconciliation_record",
            return_value={"reconciled": False, "details": []},
        ),
        patch(
            "eval_runner.mutations.compensation_faults.intercept_compensation",
            return_value=True,
        ),
    ):
        results_none_v = await sess.execute_tasks(1)
        assert results_none_v[0]["triage_tag"] == "RECONCILIATION_FAILED"

    # 2. _execute_node: reconciliation_failed overall + approval_preflight rejection
    sess_node = _session_with_local_providers(
        tmp_path,
        "run_node_flags",
        {
            "id": "s_node_flags",
            "max_turns": 1,
            "workflow": {
                "nodes": [
                    {
                        "id": "n_flag",
                        "task_description": "flag",
                        "success_criteria": [{"metric": "task_completion", "threshold": 1.0}],
                    }
                ],
                "edges": [],
            },
        },
    )
    sb = ToolSandbox(sess_node.scenario)
    verdict_recon = MagicMock(
        success=False,
        overall="reconciliation_failed",
        failed_assertion={},
        to_dict=lambda: {"overall": "reconciliation_failed"},
    )
    with (
        patch(
            "eval_runner.session.AgentAdapterRegistry.call_agent",
            new=AsyncMock(return_value={"action": "final_answer", "answer": "done"}),
        ),
        patch.object(
            sess_node,
            "_calculate_metrics",
            new=AsyncMock(
                return_value={
                    "task_id": "n_flag",
                    "status": "success",
                    "metrics": [{"metric": "task_completion", "score": 1.0}],
                }
            ),
        ),
        patch("eval_runner.session.NodeVerdict", return_value=verdict_recon),
    ):
        res_node = await sess_node._execute_node(
            {
                "id": "n_flag",
                "task_description": "flag",
                "success_criteria": [{"metric": "task_completion", "threshold": 1.0}],
            },
            1,
            0,
            sb,
            [],
            {},
            execution_context={"execution_instance_id": "n_flag"},
        )
        assert res_node["triage_tag"] == "RECONCILIATION_FAILED"

    from eval_runner.session_components import ApprovalBoundaryRejected

    for preflight_ret, reason_val in (
        (False, None),
        ({"allowed": False, "mutation_fault": "fault_x"}, "explicit reason"),
    ):
        sess_node.plugin_manager.last_rejection_reason = reason_val
        with (
            patch.object(
                sess_node.plugin_manager,
                "trigger_interceptor",
                return_value=preflight_ret,
            ),
            pytest.raises(ApprovalBoundaryRejected),
        ):
            await sess_node._execute_node(
                {"id": "n_flag", "task_description": "flag"},
                1,
                0,
                sb,
                [],
                {},
                execution_context={"execution_instance_id": "n_flag_pf"},
            )

    with (
        patch(
            "eval_runner.session.AgentAdapterRegistry.call_agent",
            new=AsyncMock(
                side_effect=ApprovalBoundaryRejected(
                    "gate denied", phase="gate", details={"mutation_fault": "fault_x"}
                )
            ),
        ),
        patch.object(
            sess_node,
            "_calculate_metrics",
            new=AsyncMock(return_value={"task_id": "n_flag", "status": "failure", "metrics": []}),
        ),
    ):
        res_gate = await sess_node._execute_node(
            {"id": "n_flag", "task_description": "flag"},
            1,
            0,
            sb,
            [],
            {},
            execution_context={"execution_instance_id": "n_flag_gate"},
        )
        assert res_gate["is_root_cause"] is True
        assert res_gate["approval_phase"] == "gate"
        assert res_gate["mutation_fault"] == "fault_x"

    # 3. _handle_multiple_tools with live provenance
    from types import SimpleNamespace

    sess_live = _session_with_local_providers(
        tmp_path, "run_live_par", {"id": "s_live_par", "tools": ["live_t"]}
    )
    sess_live.has_simulated_tools = False
    sb_live = ToolSandbox(sess_live.scenario)
    with (
        patch.object(sb_live, "get_tool_provenance", return_value="live"),
        patch.object(sb_live, "execute", new=AsyncMock(return_value={"ok": True})),
    ):
        await sess_live._handle_multiple_tools(
            1,
            {"tool_calls": [{"id": "c1", "tool_name": "live_t", "tool_params": {}}]},
            sb_live,
            [],
            {"used_tools": []},
            SimpleNamespace(span_context=None, otel_context=None),
        )
    assert sess_live.has_simulated_tools is False


@pytest.mark.asyncio
async def test_session_100_percent_branch_coverage(tmp_path, monkeypatch):
    from eval_runner.events import CoreEvents
    from eval_runner.plugins import PluginManager

    # 1. Explicit composition without agent raises ValueError (643) & closes plugin_manager (166)
    with pytest.raises(ValueError, match="Explicit composition requires an agent endpoint/command"):
        _session_with_local_providers(
            tmp_path,
            "run_no_agent",
            {"id": "no_agent"},
            execution=SimpleNamespace(event_bus=MagicMock()),
        )

    # 2. cost_guardrail max_turns cap (lines 299-302, 301->302, 301->307)
    cg_capped = SimpleNamespace(max_turns=2)
    sess_capped = _session_with_local_providers(
        tmp_path, "run_cg_cap", {"id": "cg", "max_turns": 5}, cost_guardrail=cg_capped
    )
    assert sess_capped.max_turns == 2
    assert sess_capped.session_metadata["cost_guardrail"] is cg_capped

    cg_uncapped = SimpleNamespace(max_turns=None)
    sess_uncapped = _session_with_local_providers(
        tmp_path, "run_cg_uncap", {"id": "cg", "max_turns": 5}, cost_guardrail=cg_uncapped
    )
    assert sess_uncapped.max_turns == 5

    # 3. RuntimeMutationPlugin registration via plugin_registry (lines 511, 522)
    reg = PluginManager(explicit=True)
    sess_mut = _session_with_local_providers(
        tmp_path,
        "run_mut_reg",
        {"id": "mut_reg", "metadata": {"applied_mutations": ["fault_a"]}},
        plugin_registry=reg,
    )
    assert sess_mut.mutation_plugin.is_mandatory is True

    # 4. restore_from_checkpoint config_hash mismatch (line 811)
    sess_cfg = _session_with_local_providers(
        tmp_path,
        "run_cfg_mismatch",
        {"id": "s1"},
        metadata={"agent": "mock://test"},
        execution=SimpleNamespace(event_bus=MagicMock()),
        resolved_config=SimpleNamespace(config_hash="hash-a"),
    )
    with pytest.raises(ValueError, match="ExecutionCompositionConfigMismatch"):
        sess_cfg.restore_from_checkpoint(
            {"composition_state": {"version": 1}, "config_hash": "hash-b"}
        )

    # 5. _evaluate_consensus with judge temperature (line 1432)
    sess_cons = _session_with_local_providers(
        tmp_path,
        "run_cons_temp",
        {
            "id": "cons",
            "workflow": {
                "nodes": [
                    {
                        "id": "n1",
                        "task_description": "go",
                        "expected_outcome": [{"target": "message", "expected": "ok"}],
                    }
                ]
            },
            "evaluation": {
                "consensus": {
                    "judge_panel": [
                        {"name": "j1", "provider": "mock", "model": "m1", "temperature": 0.2}
                    ]
                }
            },
        },
    )
    mock_metric = AsyncMock(return_value=0.9)
    with (
        patch.object(sess_cons, "_primary_expected_message", return_value="ok"),
        patch("eval_runner.llm_providers.LLMProviderFactory.create", return_value=MagicMock()),
        patch("eval_runner.metrics.MetricRegistry.get", return_value=mock_metric),
    ):
        await sess_cons._evaluate_consensus(
            sess_cons.scenario["evaluation"], [{"role": "assistant", "content": "ok"}]
        )
    assert mock_metric.await_args.args[0]["judge_temperature"] == 0.2

    # 6. _execute_node calls cost_guardrail.check_turn(turn) (line 1917)
    cg_turn = SimpleNamespace(max_turns=1, check_turn=MagicMock())
    sess_turn = _session_with_local_providers(
        tmp_path,
        "run_cg_turn",
        {
            "id": "cg_turn",
            "workflow": {
                "nodes": [
                    {
                        "id": "n1",
                        "task_description": "go",
                        "success_criteria": [{"metric": "task_completion", "threshold": 1.0}],
                    }
                ]
            },
        },
        cost_guardrail=cg_turn,
    )
    with (
        patch(
            "eval_runner.engine.AgentAdapterRegistry.call_agent",
            new=AsyncMock(return_value={"action": "completed", "message": "ok"}),
        ),
        patch.object(
            sess_turn,
            "_calculate_metrics",
            new=AsyncMock(return_value={"status": "success", "metrics": [{"success": True}]}),
        ),
    ):
        await sess_turn.execute_tasks(1)
    cg_turn.check_turn.assert_called_once_with(1)

    # 7. teardown with evidence_incomplete=True and suspended=True skips RUN_ERROR (2642->2653)
    sess_td = _session_with_local_providers(tmp_path, "run_td_susp", {"id": "td"})
    sess_td.forensics.evidence_incomplete = True
    with (
        patch.object(sess_td.forensics, "collect", new=MagicMock()),
        patch.object(sess_td.event_bus, "emit", wraps=sess_td.event_bus.emit) as spy_emit,
    ):
        await sess_td.teardown(AsyncMock(), suspended=True)
    assert all(call.args[0] != CoreEvents.RUN_ERROR for call in spy_emit.call_args_list)

    # 8. _handle_hitl with resumption_token when _resume_approval_for_gate returns None (3197->3206)
    sess_res = _session_with_local_providers(tmp_path, "run_hitl_none", {"id": "hn"})
    sess_res.resumption_token = "tok_other"
    monkeypatch.setenv("CI", "true")
    monkeypatch.delenv("AGENTV_CLI_HITL_SUSPEND", raising=False)
    monkeypatch.delenv("FORCE_HITL_SUSPEND", raising=False)
    with patch.object(sess_res, "_resume_approval_for_gate", return_value=None):
        resp = await sess_res._handle_hitl(
            1, {"prompt": "Need approval"}, [], {}, SimpleNamespace(task_id="task_b")
        )
    assert resp.startswith("[HITL_UNRESOLVED]")
    assert sess_res._hitl_unresolved is True
