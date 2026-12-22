from unittest.mock import patch

import pytest

from agentv_runtime.canonical import canonical_json_dumps
from agentv_runtime.evidence_graph import build_evidence_graph_from_events
from eval_runner.events import emit
from eval_runner.execution_ir import WorkflowStatus
from eval_runner.reference.local_run_store import LocalFileRunStore
from eval_runner.runner import DefaultRunner
from eval_runner.services.certification import CertificationService


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "context",
    [
        None,
        {
            "org_id": "org-a",
            "tenant_id": "tenant-a",
            "workspace_id": "ws-a",
            "active_environment": "test",
        },
    ],
)
async def test_runner_canonical_serialization_and_exact_physical_bytes_evidence_root(
    tmp_path, monkeypatch, context
):
    """
    [Request 9 P0] EvaluationKernel derivation of evidence root hash must:
    1. Prefer exact raw physical trace bytes from get_trace_bytes when available.
    2. Reject missing physical bytes before certification finalization.
    3. Ensure evidence root hash matches verifier and certifier computation.
    4. Certify cleanly via execute_industrial_certification without EvidenceRootMismatch.
    """
    monkeypatch.setenv("AES_CERTIFICATION_MODE", "1")
    store = LocalFileRunStore(tmp_path / "runs")
    runner = DefaultRunner(run_store=store)

    run_id = "test-req9-canonical-root"

    scenario = {
        "id": "scen-req9",
        "metadata": {"execution_mode": "live"},
        "workflow": {
            "nodes": [
                {
                    "id": "node_1",
                    "task_description": "task 1",
                    "expected_outcome": [
                        {"type": "typed_value", "value": "approved", "target": "message"}
                    ],
                }
            ]
        },
    }

    async def mock_execute(max_tasks, **kwargs):
        # Emit assertion event with multiple intentionally unsorted keys
        emit(
            "assertion_evaluated",
            {
                "run_id": run_id,
                "target": "message",
                "oracle_id": "node_1:parity:message",
                "resolver": "fixture.message_parity",
                "scenario_node_id": "node_1",
                "outcome": "PASS",
                "zebra": "last",
                "alpha": "first",
                "mode": "exact",
                "expected": "approved",
                "actual": "approved",
                "passed": True,
            },
        )
        return [
            {
                "workflow_verdict": {"status": WorkflowStatus.COMPLETED.value},
                "oracle_results": [
                    {
                        "oracle_id": "node_1:parity:message",
                        "resolver": "fixture.message_parity",
                        "outcome": "PASS",
                        "passed": True,
                        "scenario_node_id": "node_1",
                    }
                ],
            }
        ]

    # 1. Run evaluation with exact physical bytes
    with patch(
        "eval_runner.session.SessionManager.execute_tasks",
        side_effect=mock_execute,
    ):
        res = await runner.run(
            scenario,
            run_id=run_id,
            metadata={"execution_mode": "live", "uncertifiable": False, "runtime_context": context},
        )
        assert res is not None

        # Verify certification service certifies without EvidenceRootMismatch
        cert_res = CertificationService.execute_industrial_certification(
            run_id,
            run_store=store,
            scenario_data=scenario,
            context=context,
        )
        assert cert_res is not None
        assert cert_res.get("manifest") is not None
        assert cert_res["manifest"].get("evidence_root_hash") is not None
        from eval_runner.services.run_access import inspect_provider_run

        verified, _ = inspect_provider_run(run_id, run_store=store, context=context)
        assert verified["verified"] is True
        if context is not None:
            with pytest.raises(LookupError):
                inspect_provider_run(
                    run_id, run_store=store, context=dict(context, tenant_id="other")
                )

    # 2. Parsed event dictionaries cannot substitute for physical bytes.
    run_id_fallback = "test-req9-canonical-fallback"

    async def mock_execute_fallback(max_tasks, **kwargs):
        emit(
            "assertion_evaluated",
            {
                "run_id": run_id_fallback,
                "target": "message",
                "oracle_id": "node_1:parity:message",
                "resolver": "fixture.message_parity",
                "scenario_node_id": "node_1",
                "outcome": "PASS",
                "zebra": "last",
                "alpha": "first",
                "mode": "exact",
                "expected": "approved",
                "actual": "approved",
                "passed": True,
            },
        )
        return [{"workflow_verdict": {"status": WorkflowStatus.COMPLETED.value}}]

    orig_get_trace_bytes = store.get_trace_bytes
    trace_calls = []

    def mock_get_trace_bytes(r_id, **kwargs):
        trace_calls.append(r_id)
        if len(trace_calls) == 1:
            # The runner must fail closed before signing any finalization.
            return None
        return orig_get_trace_bytes(r_id, **kwargs)

    with patch.object(store, "get_trace_bytes", side_effect=mock_get_trace_bytes):
        with patch(
            "eval_runner.session.SessionManager.execute_tasks",
            side_effect=mock_execute_fallback,
        ):
            res2 = await runner.run(
                scenario,
                run_id=run_id_fallback,
                metadata={
                    "execution_mode": "live",
                    "uncertifiable": False,
                    "runtime_context": context,
                },
            )
            assert res2 is not None

            assert res2.metadata["uncertifiable"] is True
            events_fallback = store.get_events(
                run_id_fallback, offset=0, limit=10_000_000, context=context
            )
            fin = next(
                e for e in events_fallback if e.get("finalization") or e.get("event") == "run_end"
            )
            fin_record = fin.get("finalization") or fin.get("data", {}).get("finalization")
            assert fin_record is None
            assert any(e.get("event") == "certification_failed" for e in events_fallback)


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [None, b"", "{}", b" \n", b"not-json", b"[]\n", b"\xff"])
async def test_runner_certification_never_reconstructs_missing_or_invalid_bytes(
    tmp_path, monkeypatch, raw
):
    monkeypatch.setenv("AES_CERTIFICATION_MODE", "1")
    store = LocalFileRunStore(tmp_path / "runs")
    runner = DefaultRunner(run_store=store)
    scenario = {"id": "physical-only", "workflow": {"nodes": []}}
    with (
        patch("eval_runner.session.SessionManager.execute_tasks", return_value=[]),
        patch.object(store, "get_trace_bytes", return_value=raw),
        patch.object(store, "get_events", side_effect=AssertionError("No event reconstruction")),
    ):
        result = await runner.run(
            scenario, run_id="physical-only", metadata={"execution_mode": "live"}
        )
    assert result.metadata["uncertifiable"] is True
    events = store.get_events("physical-only", offset=0, limit=10_000)
    assert any(e.get("event") == "certification_failed" for e in events)
    assert not any(
        e.get("finalization") or (e.get("data") or {}).get("finalization") for e in events
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw,stored", [(None, True), (None, False), (b"not-json", False), ("{}", True), (b"", True)]
)
async def test_runner_diagnostic_reconstruction_is_always_provisional(tmp_path, raw, stored):
    store = LocalFileRunStore(tmp_path / "runs")
    runner = DefaultRunner(run_store=store)
    scenario = {"id": "diagnostic-trace", "workflow": {"nodes": []}}
    assertion = {"oracle_id": "diagnostic-only", "passed": True}
    rows = [{"event": "assertion_evaluated", **assertion}] if stored else []
    original_get_trace_bytes = store.get_trace_bytes
    reads = []

    def unavailable_during_finalization(*args, **kwargs):
        reads.append(True)
        if len(reads) == 1:
            return raw
        # Capture accounting still requires the actual bytes persisted by the
        # recorder; the temporary finalization read failure must not bypass it.
        return original_get_trace_bytes(*args, **kwargs)

    with (
        patch(
            "eval_runner.session.SessionManager.execute_tasks",
            return_value=[
                {
                    "workflow_verdict": {"status": "COMPLETED"},
                    "oracle_results": [assertion],
                }
            ],
        ),
        patch.object(store, "get_trace_bytes", side_effect=unavailable_during_finalization),
        patch.object(store, "get_events", return_value=rows) as event_reader,
    ):
        result = await runner.run(
            scenario,
            run_id="diagnostic-trace",
            metadata={"execution_mode": "simulated"},
        )
    assert result.metadata["uncertifiable"] is True
    assert result.metadata["provisional"] is True
    assert event_reader.called is (not isinstance(raw, bytes) or not raw)
    expected_rows = rows or [{"event": "assertion_evaluated", **assertion}]
    expected_graph = build_evidence_graph_from_events(
        [(row, canonical_json_dumps(row)) for row in expected_rows],
        required_oracle_ids=set(),
    )
    recorded = store.get_events("diagnostic-trace", offset=0, limit=10_000)
    finalization = next(e["finalization"] for e in recorded if e.get("finalization"))
    assert finalization["evidence_root_hash"] == expected_graph["evidence_root_hash"]


@pytest.mark.asyncio
async def test_runner_never_drops_scope_after_provider_type_error(tmp_path):
    store = LocalFileRunStore(tmp_path / "runs")
    runner = DefaultRunner(run_store=store)
    context = {"tenant_id": "tenant-a", "workspace_id": "ws-a"}
    with (
        patch("eval_runner.session.SessionManager.execute_tasks", return_value=[]),
        patch.object(store, "get_trace_bytes", side_effect=TypeError("Provider failure")) as reader,
    ):
        result = await runner.run(
            {"id": "scoped-read", "workflow": {"nodes": []}},
            run_id="scoped-read",
            metadata={"execution_mode": "live", "runtime_context": context},
        )
    assert result.metadata["uncertifiable"] is True
    reader.assert_called_once_with("scoped-read", context=context)
