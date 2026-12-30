"""Verify proxy_fault_observation schema conformance and mutation delivery binding."""

from __future__ import annotations

import json
from pathlib import Path

from jsonschema import Draft7Validator, FormatChecker

from eval_runner.events import CoreEvents, Event
from eval_runner.flight_recorder import FlightRecorderPlugin as FlightRecorder
from eval_runner.mutations.mutation_evidence import (
    build_proxy_fault_observation,
    fault_receipt_failures,
    verify_proxy_fault_observations,
)
from eval_runner.plugins import BaseEvalPlugin
from eval_runner.reference.local_run_store import LocalFileRunStore

_REPO_ROOT = Path(__file__).resolve().parents[3]


class _StubProxyPlugin(BaseEvalPlugin):
    def __init__(self, observations: list[dict]):
        self._observations = observations

    def collect_proxy_fault_observations(self, context):
        return list(self._observations)


def test_proxy_fault_observation_schema_and_mutation_delivery(tmp_path):
    schema = json.loads((_REPO_ROOT / "spec" / "runs" / "runs.schema.json").read_text("utf-8"))
    validator = Draft7Validator(schema, format_checker=FormatChecker())

    run_id = "run-proxy-dup-001"
    obs = build_proxy_fault_observation(
        run_id,
        "tool_duplicate",
        "initiate_wire_transfer",
        "process_legitimate_wire",
        {"repeat_count": 2},
    )
    plugin = _StubProxyPlugin([obs, obs])
    collected = plugin.collect_proxy_fault_observations(None)
    assert len(collected) == 2

    store = LocalFileRunStore(tmp_path)
    fr = FlightRecorder(run_store=store)
    fr.handle_event(
        Event(
            name="execution_graph_node",
            data={
                "run_id": run_id,
                "scenario_node_id": "process_legitimate_wire",
                "execution_instance_id": "exec-1",
                "status": "completed",
            },
        )
    )
    fr.handle_event(
        Event(
            name=CoreEvents.PROXY_FAULT_OBSERVATION,
            data={
                "run_id": run_id,
                "evidence": obs["evidence"],
                "evidence_hash": obs["evidence_hash"],
            },
        )
    )
    fr.handle_event(
        Event(
            name=CoreEvents.RUN_END,
            data={"run_id": run_id, "status": "success", "passed": True},
        )
    )
    fr.finalize_run(run_id)

    events = store.get_events(run_id)
    proxy_events = [e for e in events if e.get("event") == CoreEvents.PROXY_FAULT_OBSERVATION]
    assert len(proxy_events) == 1

    errors = list(validator.iter_errors(proxy_events[0]))
    assert errors == [], [e.message for e in errors]

    assert verify_proxy_fault_observations(proxy_events, ["tool_duplicate"], run_id=run_id) == []
    # Unbound proxy observation (no execution_instance_id) must fail closed
    assert fault_receipt_failures(
        events,
        required_faults=[("tool_duplicate", "process_legitimate_wire")],
        run_id=run_id,
    ) == ["MutationDeliveryEvidenceMissing:tool_duplicate:process_legitimate_wire"]

    # Invocation-bound proxy observations satisfy required_faults and pass Draft-07 schema
    for fault_name in ("tool_duplicate", "stale_read", "false_acknowledgement"):
        f_obs = build_proxy_fault_observation(
            run_id,
            fault_name,
            "get_account_balance" if fault_name == "stale_read" else "initiate_wire_transfer",
            "process_legitimate_wire",
            {"fault": fault_name},
            execution_instance_id="exec-1",
        )
        f_events = [
            events[0],
            {
                "event": CoreEvents.PROXY_FAULT_OBSERVATION,
                "timestamp": proxy_events[0]["timestamp"],
                "run_id": run_id,
                "_seq": 2,
                "evidence": f_obs["evidence"],
                "evidence_hash": f_obs["evidence_hash"],
            },
        ]
        assert list(validator.iter_errors(f_events[1])) == []
        assert (
            fault_receipt_failures(
                f_events,
                required_faults=[(fault_name, "process_legitimate_wire")],
                run_id=run_id,
            )
            == []
        )

    # Mismatched execution_instance_id or wrong node_id must fail closed
    wrong_exec = build_proxy_fault_observation(
        run_id,
        "tool_duplicate",
        "initiate_wire_transfer",
        "process_legitimate_wire",
        {"fault": "tool_duplicate"},
        execution_instance_id="exec-unknown",
    )
    assert fault_receipt_failures(
        [events[0], wrong_exec],
        required_faults=[("tool_duplicate", "process_legitimate_wire")],
        run_id=run_id,
    ) == ["MutationDeliveryEvidenceMissing:tool_duplicate:process_legitimate_wire"]


def test_http_state_authority_connector_custom_attestation_header(monkeypatch):
    import asyncio

    from eval_runner.state_authority import HttpStateAuthorityConnector

    monkeypatch.setenv("AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST", "http://127.0.0.1:8080")
    connector = HttpStateAuthorityConnector(
        "http://127.0.0.1:8080/finance/state",
        attestation_header="X-SAP-State-Attestation",
    )
    assert connector.attestation_header == "X-SAP-State-Attestation"

    async def fake_read(*args, **kwargs):
        return (
            "http://127.0.0.1:8080/finance/state",
            200,
            {"X-SAP-State-Attestation": json.dumps({"signature": "abc", "key_id": "k1"})},
            b'{"balance": 100}',
        )

    monkeypatch.setattr(connector, "_read_state_response", fake_read)
    payload, att = asyncio.run(connector._fetch_observation())
    assert payload == {"balance": 100}
    assert att == {"signature": "abc", "key_id": "k1"}


def test_registry_configurable_authority_and_witness_routing(monkeypatch):
    import asyncio

    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from eval_runner.state_authority import ExternalStateAuthorityRegistry

    seen: list[dict[str, str]] = []

    async def run_check():
        async def witness_handler(request: web.Request) -> web.Response:
            seen.append(dict(request.headers))
            return web.json_response(
                {"balance": 25000},
                headers={"X-Custom-Attest": json.dumps({"sig": "ok", "key_id": "w1"})},
            )

        app = web.Application()
        app.router.add_get("/witness", witness_handler)
        async with TestServer(app) as srv:
            monkeypatch.setenv("SAP_STATE_TOKEN", "sap-secret")
            monkeypatch.setenv(
                "AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST",
                f"http://127.0.0.1:8080,{str(srv.make_url('')).rstrip('/')}",
            )
            registry = ExternalStateAuthorityRegistry()
            connector = registry.get_connector(
                "sap_ledger",
                scenario_authorities={
                    "sap_ledger": {
                        "endpoint_url": "http://127.0.0.1:8080/odata/balances",
                        "auth_header": "X-SAP-Auth",
                        "auth_env_var": "SAP_STATE_TOKEN",
                        "attestation_header": "X-Custom-Attest",
                        "witness_proxy_url": str(srv.make_url("/witness")),
                    }
                },
            )
            payload, att = await connector._fetch_observation()
            assert payload == {"balance": 25000}
            assert att == {"sig": "ok", "key_id": "w1"}
            ident = connector.observation_identity(
                response_digest="sha3_256:" + "0" * 64,
                source_attestation=att,
            )
            assert ident["witness_proxy_url"] == str(srv.make_url("/witness"))

    asyncio.run(run_check())
    assert seen and seen[0].get("X-SAP-Auth") == "sap-secret"
    assert seen[0].get("X-AgentV-Upstream-URL") == "http://127.0.0.1:8080/odata/balances"
