"""
tests/unit/core/test_state_authority.py
Unit tests for External State Authority (P0-05) and Bounded State Capture Contract (P0-06).
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web

from eval_runner.session_components.state_parity import SessionStateParityVerifier
from eval_runner.state_authority import (
    ExternalStateAuthorityRegistry,
    HttpStateAuthorityConnector,
    StateAuthorityPolicyError,
    _safe_default,
    bound_state_snapshot,
    state_authority_registry,
)


@pytest.fixture
def authority_evidence_stores(tmp_path, monkeypatch):
    """Bind run/artifact providers together despite conflicting ambient evidence."""
    from eval_runner import config
    from eval_runner.reference.local_artifact import LocalFileArtifactStore
    from eval_runner.reference.local_run_store import LocalFileRunStore

    ambient_dir = tmp_path / "ambient-evidence"
    ambient = LocalFileArtifactStore(ambient_dir)
    for run_id in ("prestate-stop", "before-gate"):
        ambient.store_artifact(
            run_id,
            "scenario_resolved.json",
            json.dumps({"id": "unrelated-ambient-scenario"}),
            content_type="application/json",
        )
    monkeypatch.setattr(config, "RUN_LOG_DIR", ambient_dir)
    isolated_dir = tmp_path / "runs"
    return LocalFileRunStore(isolated_dir), LocalFileArtifactStore(isolated_dir), ambient


@pytest.mark.asyncio
@pytest.mark.parametrize("gate", [False, True])
@pytest.mark.parametrize("failure", ["missing_signer", "unreachable"])
async def test_required_authority_prestate_stops_before_agent_and_hitl(
    tmp_path, monkeypatch, gate, failure, authority_evidence_stores
):
    from agentv_runtime.evidence_graph import build_evidence_graph_from_events
    from eval_runner import config
    from eval_runner.reference.approval_store import FileApprovalStore
    from eval_runner.runner import DefaultRunner
    from eval_runner.session import SessionManager

    monkeypatch.setattr(config, "TRUST_ROOT", tmp_path / "empty-trust")
    from eval_runner.identity import IdentityService

    IdentityService._provision_local_identity("system_id")
    monkeypatch.delenv("AGENTV_STATE_AUTHORITY_KEY", raising=False)
    monkeypatch.delenv("STATE_AUTHORITY_KEY", raising=False)
    monkeypatch.setenv("AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST", "https://authority.example")
    with patch(
        "eval_runner.state_authority.socket.getaddrinfo",
        return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
    ):
        connector = HttpStateAuthorityConnector(
            "https://authority.example/state", default_headers={"Authorization": "Bearer fixture"}
        )
    if failure == "missing_signer":
        from types import SimpleNamespace

        connector.signing_backend = SimpleNamespace(can_sign=lambda: False)
    fetch = AsyncMock(side_effect=TimeoutError("authority observation timed out"))
    monkeypatch.setattr(connector, "_fetch_observation", fetch)
    scenario = {
        "id": "required-authority-prestate",
        "execution_mode": "live",
        "metadata": {
            "agent": "https://agent.example/eval",
            "state_authorities": {"orders": {"url": connector.base_url}},
        },
        "workflow": {
            "nodes": [
                {
                    "id": "settle",
                    "task_description": "Settle transaction",
                    "hitl_gate": gate,
                    "expected_outcome": [
                        {
                            "oracle_id": "authority:settlement",
                            "target": "authority:orders",
                            "property": "status",
                            "expected": "settled",
                        }
                    ],
                }
            ],
            "edges": [],
        },
    }
    store, artifact_store, ambient = authority_evidence_stores
    with (
        patch.object(state_authority_registry, "get_connector", return_value=connector),
        patch.object(SessionManager, "_handle_hitl", new_callable=AsyncMock) as hitl,
        patch(
            "eval_runner.session.AgentAdapterRegistry.call_agent", new_callable=AsyncMock
        ) as agent,
        patch.object(FileApprovalStore, "create_request") as approval,
    ):
        await DefaultRunner(run_store=store, artifact_store=artifact_store).run(
            scenario, run_id="prestate-stop", metadata={"agent": "https://agent.example/eval"}
        )
    hitl.assert_not_awaited()
    agent.assert_not_awaited()
    approval.assert_not_called()
    if failure == "missing_signer":
        fetch.assert_not_awaited()
    else:
        fetch.assert_awaited_once()
    events = store.get_events("prestate-stop")
    invalid = [
        e
        for e in events
        if e.get("event") == "assertion_evaluated" and e.get("oracle_id") == "authority:settlement"
    ]
    assert invalid and all(e["outcome"] == "INVALID" and e["passed"] is False for e in invalid)
    diagnostic = (
        "observation signer is unavailable"
        if failure == "missing_signer"
        else "authority observation timed out"
    )
    assert diagnostic in invalid[0]["error"]
    terminal = [
        e
        for e in events
        if e.get("event") == "execution_graph_node" and e.get("status") == "failed"
    ]
    assert terminal and terminal[-1]["failure_class"] == "EVALUATION_INVALID"
    assert terminal[-1]["oracle_results"][0]["outcome"] == "INVALID"
    assert all(e.get("event") != "approval_created" for e in events)
    end = next(e for e in reversed(events) if e.get("event") == "run_end")
    assert end["passed"] is False
    assert end["finalization"]["outcome"] not in {"pass", "success"}
    assert not (config.TRUST_ROOT / "state_authority.key").exists()
    from eval_runner.services.certification import CertificationService

    with pytest.raises(
        ValueError,
        match="IndependentState",
    ):
        CertificationService.execute_industrial_certification(
            run_id="prestate-stop",
            run_store=store,
            scenario_data=scenario,
        )
    assert build_evidence_graph_from_events([(e, json.dumps(e)) for e in events])["total_nodes"] > 0
    assert json.loads(ambient.get_artifact("prestate-stop", "scenario_resolved.json")) == {
        "id": "unrelated-ambient-scenario"
    }


@pytest.mark.parametrize("requiredness", ["OPTIONAL", "INFORMATIONAL", None])
def test_optional_unobservable_prestate_does_not_block_dispatch(requiredness):
    from types import SimpleNamespace

    bus = MagicMock()
    verifier = SessionStateParityVerifier(SimpleNamespace(event_bus=bus))
    node = {
        "id": "optional",
        "expected_outcome": [
            {"target": "authority:orders", "requiredness": requiredness, "expected": True}
        ],
    }
    if requiredness is None:
        node["expected_outcome"][0].pop("requiredness")
        node["expected_outcome"][0]["required"] = False
    assert (
        verifier.preexecution_failure(
            node, {"authority:orders": {"invalid": True, "error": "unavailable"}}
        )
        is None
    )
    bus.emit.assert_not_called()


def test_required_prestate_is_not_waived_by_optional_peer():
    from types import SimpleNamespace

    verifier = SessionStateParityVerifier(
        SimpleNamespace(
            event_bus=MagicMock(), run_id="mixed-prestate", current_execution_instance_id="review:1"
        )
    )
    node = {
        "id": "review",
        "expected_outcome": [
            {"oracle_id": "optional", "target": "authority:orders", "required": False},
            {"oracle_id": "required", "target": "authority:orders", "required": True},
        ],
    }
    failure = verifier.preexecution_failure(
        node, {"authority:orders": {"invalid": True, "error": "missing key"}}
    )
    assert failure["triage_tag"] == "EVALUATION_INVALID"
    assert {
        (row["oracle_id"], row["requiredness"], row["outcome"]) for row in failure["oracle_results"]
    } == {("optional", "OPTIONAL", "INVALID"), ("required", "REQUIRED", "INVALID")}


def test_preexecution_failure_permits_valid_required_prestate():
    from types import SimpleNamespace

    bus = MagicMock()
    verifier = SessionStateParityVerifier(
        SimpleNamespace(
            event_bus=bus, run_id="valid-prestate", current_execution_instance_id="review:1"
        )
    )
    node = {
        "id": "review",
        "expected_outcome": [
            {"oracle_id": "required", "target": "authority:orders", "required": True},
        ],
    }
    assert verifier.preexecution_failure(node, {"authority:orders": {"status": "ok"}}) is None
    bus.emit.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("key_source", ["environment", "trust_root", "optional_missing"])
@pytest.mark.parametrize("transport", ["https", "http"])
async def test_authority_prestate_permits_valid_or_optional_before_gate(
    tmp_path, monkeypatch, key_source, transport, aiohttp_client, authority_evidence_stores
):
    from eval_runner import config
    from eval_runner.runner import DefaultRunner
    from eval_runner.session import SessionManager

    trust_root = tmp_path / "trust"
    trust_root.mkdir()
    monkeypatch.setattr(config, "TRUST_ROOT", trust_root)
    from eval_runner.identity import IdentityService

    private_key = IdentityService._provision_local_identity("system_id")
    monkeypatch.delenv("AGENTV_STATE_AUTHORITY_KEY", raising=False)
    monkeypatch.delenv("STATE_AUTHORITY_KEY", raising=False)
    if key_source == "environment":
        from cryptography.hazmat.primitives import serialization

        monkeypatch.setenv(
            "CORE_ARTIFACT_SIGNING_PEM",
            private_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ).decode("utf-8"),
        )
    monkeypatch.setenv("AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST", "https://authority.example")
    with patch(
        "eval_runner.state_authority.socket.getaddrinfo",
        return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
    ):
        connector = HttpStateAuthorityConnector(
            "https://authority.example/state", default_headers={"Authorization": "Bearer fixture"}
        )
    requests = []
    if transport == "http":

        async def state(request):
            requests.append(request.path)
            return web.json_response({"status": "pending"})

        app = web.Application()
        app.router.add_get("/healthcare/state", state)
        client = await aiohttp_client(app)
        monkeypatch.setenv(
            "AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST", str(client.make_url("/")).rstrip("/")
        )
        connector = HttpStateAuthorityConnector(str(client.make_url("/healthcare/state")))
        fetch = AsyncMock(wraps=connector._fetch_observation)
    else:
        fetch = AsyncMock(return_value=({"status": "pending"}, None))
    if key_source == "optional_missing":
        from types import SimpleNamespace

        connector.signing_backend = SimpleNamespace(can_sign=lambda: False)
    monkeypatch.setattr(connector, "_fetch_observation", fetch)
    node = {
        "id": "review",
        "task_description": "Review transaction",
        "hitl_gate": True,
        "expected_outcome": [
            {
                "target": "authority:orders",
                "expected": "settled",
                "required": key_source != "optional_missing",
            }
        ],
    }
    scenario = {
        "id": "configured-prestate",
        "execution_mode": "live",
        "metadata": {
            "agent": "https://agent.example/eval",
            "state_authorities": {"orders": {"url": connector.base_url}},
        },
        "workflow": {"nodes": [node], "edges": []},
    }
    store, artifact_store, ambient = authority_evidence_stores
    with (
        patch.object(state_authority_registry, "get_connector", return_value=connector),
        patch.object(
            SessionManager,
            "_handle_hitl",
            new_callable=AsyncMock,
            side_effect=RuntimeError("gate dispatch probe"),
        ) as gate,
        patch(
            "eval_runner.session.AgentAdapterRegistry.call_agent", new_callable=AsyncMock
        ) as agent,
    ):
        await DefaultRunner(run_store=store, artifact_store=artifact_store).run(
            scenario, run_id="before-gate"
        )
    gate.assert_awaited_once()
    assert gate.await_args.args[0] == 0
    agent.assert_not_awaited()
    if key_source == "optional_missing":
        fetch.assert_not_awaited()
    else:
        fetch.assert_awaited_once()

    if transport == "http":
        assert requests == ([] if key_source == "optional_missing" else ["/healthcare/state"])
    assert json.loads(ambient.get_artifact("before-gate", "scenario_resolved.json")) == {
        "id": "unrelated-ambient-scenario"
    }


@pytest.mark.asyncio
async def test_live_state_observation_allows_configured_unauthenticated_authority():
    from types import SimpleNamespace

    session = SimpleNamespace(
        execution_mode="live",
        scenario={
            "metadata": {
                "state_authorities": {"orders": {"url": "https://authority.example/state"}}
            }
        },
    )
    connector = MagicMock()
    connector.observation_identity.return_value = {"authenticated": False}
    connector.fetch_state = AsyncMock(return_value={"status": "approved"})
    verifier = SessionStateParityVerifier(session)
    with patch.object(state_authority_registry, "get_connector", return_value=connector):
        state, path = await verifier._resolve_target(
            {"target": "authority:orders", "property": "status"}, None, [], {}
        )
    assert state == {"status": "approved"}
    assert path == "status"
    connector.fetch_state.assert_awaited_once()


class TestBoundedStateCaptureContract:
    """Tests for Bounded State Capture Contract (P0-06)."""

    def test_safe_default_coroutine_and_objects(self):
        # 1. Regular object
        obj = object()
        assert str(obj) in _safe_default(obj)

        # 2. Coroutine
        async def dummy():
            pass

        coro = dummy()
        res_str = _safe_default(coro)
        assert "dummy" in res_str

        # 3. Coroutine with failing close
        mock_coro = MagicMock()
        mock_coro.close.side_effect = RuntimeError("cannot close")
        with patch("inspect.iscoroutine", return_value=True):
            res_mock = _safe_default(mock_coro)
            assert str(mock_coro) in res_mock

    def test_bound_state_snapshot_none(self):
        bounded, digest = bound_state_snapshot(None)
        assert bounded is None
        assert digest.startswith("sha3_256:")

    def test_bound_state_snapshot_projection(self):
        raw_state = {
            "authorizations": [{"id": "AUTH-1", "status": "APPROVED"}],
            "patients": [{"id": "P-100", "secret_ssn": "000-00-0000"}],
            "unrelated_large_table": {"rows": [1, 2, 3]},
        }
        # Project only authorizations
        bounded, digest = bound_state_snapshot(raw_state, projection=["authorizations"])
        assert "authorizations" in bounded
        assert "patients" not in bounded
        assert "unrelated_large_table" not in bounded
        assert bounded["authorizations"][0]["status"] == "APPROVED"
        assert digest.startswith("sha3_256:")

    def test_bound_state_snapshot_nested_projection(self):
        raw_state = {
            "meta": {"clinic": {"name": "Seattle General", "id": 42}},
            "records": [1, 2, 3],
        }
        bounded, _ = bound_state_snapshot(raw_state, projection=["meta.clinic.name"])
        assert bounded == {"meta": {"clinic": {"name": "Seattle General"}}}

    def test_bound_state_snapshot_max_items_truncation(self):
        items = [{"id": i} for i in range(150)]
        bounded, _ = bound_state_snapshot({"items": items}, max_items=50)
        assert "__BOUNDED_COLLECTION__" in bounded["items"]
        b_col = bounded["items"]["__BOUNDED_COLLECTION__"]
        assert b_col["total_items"] == 150
        assert b_col["retained_items"] == 50
        assert len(b_col["items"]) == 50
        assert b_col["truncated"] is True

    def test_bound_state_snapshot_max_bytes_truncation(self):
        # Create an oversized payload that exceeds max_bytes
        oversized = {"big_data": "A" * 2000}
        bounded, digest = bound_state_snapshot(oversized, max_bytes=500)
        assert "__BOUNDED_STATE__" in bounded
        b_state = bounded["__BOUNDED_STATE__"]
        assert b_state["status"] == "BOUNDED_STATE_LIMIT_EXCEEDED"
        assert b_state["truncated"] is True
        assert b_state["full_state_sha3_256"] == digest

    def test_bound_state_snapshot_oversized_list(self):
        oversized_list = ["item"] * 500
        bounded, _ = bound_state_snapshot(oversized_list, max_bytes=100)
        assert "__BOUNDED_STATE__" in bounded
        assert len(bounded["__BOUNDED_STATE__"]["sample"]) == 5

    def test_bound_state_snapshot_oversized_scalar(self):
        oversized_scalar = "X" * 1000
        bounded, _ = bound_state_snapshot(oversized_scalar, max_bytes=100)
        assert "__BOUNDED_STATE__" in bounded
        assert len(bounded["__BOUNDED_STATE__"]["sample"]) == 256

    def test_bound_state_snapshot_canonical_fallback(self):
        from unittest.mock import patch

        with patch(
            "eval_runner.state_authority.canonical_json_encode",
            side_effect=TypeError("Non-canonical"),
        ):
            bounded, digest = bound_state_snapshot({"key": "val"})
            assert bounded == {"key": "val"}
            assert digest.startswith("sha3_256:")


class TestHttpStateAuthorityConnector:
    """Tests for HttpStateAuthorityConnector (P0-05)."""

    @pytest.mark.asyncio
    async def test_interleaved_http_bodies_retain_their_own_source_attestations(
        self, aiohttp_client, monkeypatch
    ):
        first_headers_sent = asyncio.Event()
        release_first_body = asyncio.Event()

        async def handler(request):
            resource = request.match_info["resource"]
            response = web.StreamResponse(
                headers={"X-AgentV-Source-Attestation": json.dumps({"resource": resource})}
            )
            await response.prepare(request)
            if resource == "first":
                first_headers_sent.set()
                await release_first_body.wait()
            await response.write_eof(json.dumps({"resource": resource}).encode())
            return response

        app = web.Application()
        app.router.add_get("/{resource}", handler)
        client = await aiohttp_client(app)
        base_url = str(client.make_url(""))
        monkeypatch.setenv("AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST", base_url)
        connector = HttpStateAuthorityConnector(base_url=base_url)

        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            first = tasks.create_task(connector._fetch_observation("first"))
            await first_headers_sent.wait()
            second = await connector._fetch_observation("second")
            release_first_body.set()

        assert first.result() == ({"resource": "first"}, {"resource": "first"})
        assert second == ({"resource": "second"}, {"resource": "second"})

    @pytest.mark.asyncio
    async def test_http_connector_fetch_state_success(self, aiohttp_client, monkeypatch):
        async def handler(request):
            return web.json_response({"status": "READY", "count": 10})

        app = web.Application()
        app.router.add_get("/api/state", handler)
        client = await aiohttp_client(app)

        base_url = str(client.make_url(""))
        monkeypatch.setenv("AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST", base_url)
        connector = HttpStateAuthorityConnector(base_url=base_url)
        state = await connector.fetch_state("/api/state")
        assert state == {"status": "READY", "count": 10}

    @pytest.mark.asyncio
    async def test_http_connector_rejects_absolute_endpoint(self, aiohttp_client, monkeypatch):
        async def handler(request):
            return web.json_response({"active": True})

        app = web.Application()
        app.router.add_get("/state", handler)
        client = await aiohttp_client(app)

        base_url = str(client.make_url(""))
        monkeypatch.setenv("AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST", base_url)
        connector = HttpStateAuthorityConnector(base_url=base_url)
        with pytest.raises(StateAuthorityPolicyError, match="relative"):
            await connector.fetch_state(str(client.make_url("/state")))

    @pytest.mark.asyncio
    async def test_http_connector_fetch_state_non_dict_payload(self, aiohttp_client, monkeypatch):
        async def handler(request):
            return web.json_response([1, 2, 3])

        app = web.Application()
        app.router.add_get("/list", handler)
        client = await aiohttp_client(app)

        base_url = str(client.make_url(""))
        monkeypatch.setenv("AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST", base_url)
        connector = HttpStateAuthorityConnector(base_url=base_url)
        state = await connector.fetch_state("/list")
        assert state == {"data": [1, 2, 3]}

    @pytest.mark.asyncio
    async def test_http_connector_error_response(self, aiohttp_client, monkeypatch):
        async def handler(request):
            return web.json_response({"error": "unauthorized"}, status=403)

        app = web.Application()
        app.router.add_get("/forbidden", handler)
        client = await aiohttp_client(app)

        base_url = str(client.make_url(""))
        monkeypatch.setenv("AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST", base_url)
        connector = HttpStateAuthorityConnector(base_url=base_url)
        with pytest.raises(ValueError, match="HTTP 403"):
            await connector.fetch_state("/forbidden")

    @pytest.mark.asyncio
    async def test_http_connector_network_error(self, monkeypatch):
        monkeypatch.setenv("AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST", "http://127.0.0.1:59999")
        connector = HttpStateAuthorityConnector(base_url="http://127.0.0.1:59999")
        with pytest.raises(ConnectionError):
            await connector.fetch_state("/fail", timeout=0.5)

    def test_http_connector_requires_explicit_origin_allowlist(self, monkeypatch):
        monkeypatch.delenv("AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST", raising=False)
        with pytest.raises(StateAuthorityPolicyError, match="not allow-listed"):
            HttpStateAuthorityConnector(base_url="https://example.com/state")


class TestExternalStateAuthorityRegistry:
    """Tests for ExternalStateAuthorityRegistry (P0-05)."""

    def test_registry_registration_and_get(self):
        reg = ExternalStateAuthorityRegistry()
        mock_conn = MagicMock()
        reg.register_authority("authorizations_db", mock_conn)
        assert reg.get_connector("authorizations_db") is mock_conn

    def test_registry_get_from_scenario_authorities(self, monkeypatch):
        reg = ExternalStateAuthorityRegistry()
        scenario_authorities = {
            "tester_mcp": {
                "url": "http://127.0.0.1:8080/mcp/state",
                "headers": {"X-Custom": "test"},
            }
        }
        monkeypatch.setenv("AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST", "http://127.0.0.1:8080")
        conn = reg.get_connector("tester_mcp", scenario_authorities=scenario_authorities)
        assert isinstance(conn, HttpStateAuthorityConnector)
        assert conn.base_url == "http://127.0.0.1:8080/mcp/state"
        assert conn.default_headers == {"X-Custom": "test"}

    def test_registry_get_dynamic_url(self, monkeypatch):
        reg = ExternalStateAuthorityRegistry()
        monkeypatch.setenv("AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST", "http://127.0.0.1:9090")
        conn = reg.get_connector("http://127.0.0.1:9090/state")
        assert isinstance(conn, HttpStateAuthorityConnector)
        assert conn.base_url == "http://127.0.0.1:9090/state"

    def test_registry_get_dynamic_url_path_preservation(self, monkeypatch):
        reg = ExternalStateAuthorityRegistry()
        monkeypatch.setenv("AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST", "http://127.0.0.1:8080")
        conn = reg.get_connector("http://127.0.0.1:8080/healthcare/state")
        assert isinstance(conn, HttpStateAuthorityConnector)
        assert conn.base_url == "http://127.0.0.1:8080/healthcare/state"

    def test_registry_key_error_for_unknown(self):
        reg = ExternalStateAuthorityRegistry()
        with pytest.raises(KeyError, match="No external state authority registered"):
            reg.get_connector("unknown_authority")

    def test_registry_clear(self):
        reg = ExternalStateAuthorityRegistry()
        reg.register_authority("dummy", MagicMock())
        assert "dummy" in reg._connectors
        reg.clear()
        assert len(reg._connectors) == 0


class TestSessionStateParityWithExternalAuthority:
    """Tests for SessionStateParityVerifier with external authorities & regulations."""

    @pytest.mark.asyncio
    async def test_parity_verifier_resolves_external_authority(self):
        session_mock = MagicMock()
        session_mock.scenario = {}
        verifier = SessionStateParityVerifier(session_manager=session_mock)

        mock_connector = MagicMock()
        mock_connector.observation_identity.return_value = {"authenticated": False}
        mock_connector.fetch_state = AsyncMock()
        mock_connector.fetch_state.return_value = {
            "authorizations": [{"id": "AUTH-100", "status": "APPROVED"}]
        }
        state_authority_registry.register_authority("auth_service", mock_connector)

        assertion = {
            "target": "authority:auth_service",
            "property": "authorizations[0].status",
            "expected": "APPROVED",
        }

        val, prop = await verifier._resolve_target(
            assertion, sandbox=None, history=[], shim_snapshots={}
        )
        assert prop == "authorizations[0].status"
        assert val["authorizations"][0]["status"] == "APPROVED"

    @pytest.mark.asyncio
    async def test_authority_transition_evidence_uses_independent_pre_and_post_snapshots(self):
        session_mock = MagicMock()
        session_mock.scenario = {}
        verifier = SessionStateParityVerifier(session_manager=session_mock)
        connector = MagicMock()
        connector.observation_identity.return_value = {"authenticated": False}
        connector.fetch_state = AsyncMock()
        connector.fetch_state.side_effect = [
            {"state": {"authorizations": []}},
            {"state": {"authorizations": [{"decision": "APPROVE"}]}},
        ]
        state_authority_registry.register_authority("healthcare_transition", connector)
        node = {
            "expected_outcome": [
                {
                    "target": "authority:healthcare_transition",
                    "property": "state.authorizations[0].decision",
                    "expected": "APPROVE",
                }
            ],
            "timeout": 0.05,
        }

        pre_state = await verifier.capture_external_prestate(node, sandbox=None, history=[])
        passed, evidence = await verifier.verify_state_parity(
            node, sandbox=None, history=[], external_state_before=pre_state
        )

        assert passed is True
        assert evidence[0]["actual_before"] is None
        assert evidence[0]["actual_after"] == "APPROVE"
        assert evidence[0]["source"] == "authority:healthcare_transition"
        assert evidence[0]["pre_snapshot_hash"].startswith("sha3_256:")
        assert evidence[0]["post_snapshot_hash"].startswith("sha3_256:")

    @pytest.mark.asyncio
    async def test_parity_verifier_unobserved_external_authority_fails_closed(self):
        session_mock = MagicMock()
        session_mock.scenario = {}
        verifier = SessionStateParityVerifier(session_manager=session_mock)

        # Non-existent authority
        assertion = {
            "target": "authority:non_existent_authority",
            "property": "status",
            "expected": "APPROVED",
        }
        val, prop = await verifier._resolve_target(
            assertion, sandbox=None, history=[], shim_snapshots={}
        )
        assert val is None
        assert prop == "__unobserved_source__"

    @pytest.mark.asyncio
    async def test_parity_verifier_policy_uses_declared_external_evidence(self):
        session_mock = MagicMock()
        session_mock.scenario = {
            "metadata": {
                "policies": {
                    "adverse_requires_human_review": {
                        "required": True,
                        "oracle_id": "policy:adverse_requires_human_review",
                        "evidence_target": "authority:healthcare",
                        "rules": [
                            {
                                "when": {"field": "decision", "operator": "eq", "value": "DENY"},
                                "require_all": ["human_review_id"],
                                "required_values": {"decision_source": "HUMAN_REVIEWED"},
                            }
                        ],
                    }
                }
            }
        }
        verifier = SessionStateParityVerifier(session_manager=session_mock)
        connector = MagicMock()
        connector.observation_identity.return_value = {"authenticated": False}
        connector.fetch_state = AsyncMock()
        connector.fetch_state.return_value = {
            "decision": "DENY",
            "human_review_id": "review-1",
            "decision_source": "HUMAN_REVIEWED",
        }
        state_authority_registry.register_authority("healthcare", connector)

        allowed, prop = await verifier._resolve_target(
            {
                "id": "policy:adverse_requires_human_review",
                "target": "policy:adverse_requires_human_review",
            },
            sandbox=None,
            history=[],
            shim_snapshots={},
        )
        assert allowed is True
        assert prop is None

    @pytest.mark.asyncio
    async def test_parity_verifier_external_authority_subpath_and_fetch_failure(self):
        session_mock = MagicMock()
        session_mock.scenario = {}
        verifier = SessionStateParityVerifier(session_manager=session_mock)

        # 1. external:auth_name.prop subpath resolution
        mock_connector = MagicMock()
        mock_connector.observation_identity.return_value = {"authenticated": False}
        mock_connector.fetch_state = AsyncMock()
        mock_connector.fetch_state.return_value = {"user": {"role": "admin"}}
        state_authority_registry.register_authority("user_service", mock_connector)

        assertion_subpath = {
            "target": "external:user_service.user",
            "property": "role",
        }
        val, prop = await verifier._resolve_target(
            assertion_subpath, sandbox=None, history=[], shim_snapshots={}
        )
        assert prop == "user.role"
        assert val == {"user": {"role": "admin"}}

        # 2. fetch_state throws exception -> returns None, "__unobserved_source__"
        mock_err_conn = MagicMock()
        mock_err_conn.observation_identity.return_value = {"authenticated": False}
        mock_err_conn.fetch_state = AsyncMock()
        mock_err_conn.fetch_state.side_effect = RuntimeError("network drop")
        state_authority_registry.register_authority("error_service", mock_err_conn)

        assertion_err = {"target": "authority:error_service"}
        val_err, prop_err = await verifier._resolve_target(
            assertion_err, sandbox=None, history=[], shim_snapshots={}
        )
        assert val_err is None
        assert prop_err == "__unobserved_source__"

    @pytest.mark.asyncio
    async def test_parity_verifier_rejects_policy_without_declared_external_evidence(self):
        session_mock = MagicMock()
        session_mock.scenario = {"metadata": {"policies": {}}}
        verifier = SessionStateParityVerifier(session_manager=session_mock)
        observed, marker = await verifier._resolve_target(
            {"target": "policy:unbound_control"},
            sandbox=None,
            history=[],
            shim_snapshots={},
        )
        assert observed is None
        assert marker == "__unobserved_source__"

    @pytest.mark.asyncio
    async def test_parity_verifier_target_external_state_and_dict_authorities(self):
        session_mock = MagicMock()
        session_mock.scenario = {
            "metadata": {"state_authorities": {"url": "http://127.0.0.1:9999/state"}}
        }
        verifier = SessionStateParityVerifier(session_manager=session_mock)

        mock_connector = MagicMock()
        mock_connector.observation_identity.return_value = {"authenticated": False}
        mock_connector.fetch_state = AsyncMock()
        mock_connector.fetch_state.return_value = {"balance": 500}
        state_authority_registry.register_authority("default", mock_connector)

        assertion = {
            "target": "external_state",
            "property": "balance",
            "expected": 500,
        }
        with patch(
            "eval_runner.state_authority.HttpStateAuthorityConnector", return_value=mock_connector
        ):
            val, prop = await verifier._resolve_target(
                assertion, sandbox=None, history=[], shim_snapshots={}
            )
        assert val["balance"] == 500
        assert prop == "balance"

    @pytest.mark.asyncio
    async def test_parity_verifier_unobserved_source_in_verify_state_parity(self):
        session_mock = MagicMock()
        session_mock.scenario = {}
        verifier = SessionStateParityVerifier(session_manager=session_mock)

        node = {
            "expected_outcome": [
                {
                    "target": "authority:missing_auth_service",
                    "expected": "ANY",
                }
            ],
            "timeout": 0.05,
        }
        all_passed, evidence = await verifier.verify_state_parity(
            node=node,
            sandbox=None,
            history=[],
            state_before={},
        )
        assert all_passed is False
        assert evidence[0]["invalid"] is True
        assert evidence[0]["outcome"] == "INVALID"

    def test_parity_verifier_before_value_resolution_paths(self):
        session_mock = MagicMock()
        verifier = SessionStateParityVerifier(session_manager=session_mock)

        # 1. state_before is None
        assert verifier._before_value(None, {"target": "authority:test"}, None) is None

        # 2. target is message or shim -> returns None
        assert verifier._before_value({"a": 1}, {"target": "message"}, "a") is None

        # 3. target is authority with no property_path -> returns entire state_before
        state_before = {"counter": 42}
        res_before = verifier._before_value(state_before, {"target": "authority:test"}, None)
        assert res_before == state_before

        # 4. target is external:test with valid property_path -> resolves path
        assert verifier._before_value(state_before, {"target": "external:test"}, "counter") == 42

        # 5. target is external_state with failing path -> catches exception and returns None
        with patch(
            "eval_runner.utils.path_resolver.PathResolver.resolve",
            side_effect=ValueError("boom"),
        ):
            res_bad = verifier._before_value(state_before, {"target": "external_state"}, "bad_path")
            assert res_bad is None


def test_state_authority_connector_identity_and_receipt_tokens(monkeypatch: pytest.MonkeyPatch):
    """Verify HttpStateAuthorityConnector observation identity and cryptographic tokens."""
    from eval_runner.state_authority import (
        HttpStateAuthorityConnector,
        verify_connector_receipt_authenticity,
    )

    monkeypatch.setattr(
        "eval_runner.state_authority._validate_external_authority_url",
        lambda url: url,
    )

    # 1. Authenticated HTTPS connector
    https_conn = HttpStateAuthorityConnector(
        base_url="https://api.authority.example.com/v1",
        default_headers={"Authorization": "Bearer secret_token"},
    )
    ident_auth = https_conn.observation_identity()
    assert ident_auth["authenticated"] is True
    assert ident_auth["transport"] == "https"
    assert ident_auth["connector_id"] == "system_id"
    receipt_auth = ident_auth["connector_receipt"]
    assert receipt_auth["authenticated"] is True
    assert receipt_auth["source_id"] == ident_auth["source_id"]
    assert receipt_auth["connector_id"] == ident_auth["connector_id"]
    assert receipt_auth["algorithm"] == "ed25519"
    assert verify_connector_receipt_authenticity(receipt_auth)

    # 2. Unauthenticated HTTP connector
    http_conn = HttpStateAuthorityConnector(
        base_url="http://insecure.authority.local",
        default_headers={},
    )
    ident_unauth = http_conn.observation_identity()
    assert ident_unauth["authenticated"] is False
    assert ident_unauth["transport"] == "http"
    receipt_unauth = ident_unauth["connector_receipt"]
    assert receipt_unauth["authenticated"] is False
    assert receipt_unauth["algorithm"] == "ed25519"
    assert verify_connector_receipt_authenticity(receipt_unauth)


def test_state_authority_receipt_tampering_and_forgery_rejection():
    """Verify authenticated connector receipt creation and authenticity verification."""
    import hashlib
    import os
    import tempfile
    from pathlib import Path

    from eval_runner import config
    from eval_runner.certification_truth import state_claim_failures
    from eval_runner.state_authority import (
        StateAuthorityKeyMissingError,
        bound_state_snapshot,
        compute_connector_receipt_token,
        create_authenticated_connector_receipt,
        get_state_authority_trust_key,
        verify_connector_receipt_authenticity,
    )
    from eval_runner.utils import crypto

    source_id = "sha3_256:" + crypto.checksum("https://api.authority.example/orders")
    connector_id = f"connector:http:{source_id}"
    resp_digest = "sha3_256:" + hashlib.sha3_256(b'{"status":"approved"}').hexdigest()

    # 1. Authentic receipt verifies cleanly
    receipt = create_authenticated_connector_receipt(
        connector_id=connector_id,
        source_id=source_id,
        is_authenticated=True,
        request_spec="GET /orders/123",
        response_digest=resp_digest,
        execution_id="exec-1",
        phase="pre",
        run_id="run-auth-test",
        timestamp="2026-01-01T00:00:00Z",
    )
    assert verify_connector_receipt_authenticity(receipt) is True

    # 2. Tampered request is rejected
    receipt_tampered_req = dict(receipt)
    receipt_tampered_req["request"] = "GET /orders/999"
    assert verify_connector_receipt_authenticity(receipt_tampered_req) is False

    # 3. Tampered response_digest is rejected
    receipt_tampered_digest = dict(receipt)
    receipt_tampered_digest["response_digest"] = "sha3_256:" + "0" * 64
    assert verify_connector_receipt_authenticity(receipt_tampered_digest) is False

    # 4. Tampered MAC/signature is rejected
    receipt_tampered_mac = dict(receipt)
    receipt_tampered_mac["mac"] = "bad_forged_mac_0000"
    receipt_tampered_mac["signature"] = "bad_forged_mac_0000"
    receipt_tampered_mac.pop("retrieval_token", None)
    assert verify_connector_receipt_authenticity(receipt_tampered_mac) is False

    # 5. Non-mapping or empty receipt is rejected
    assert verify_connector_receipt_authenticity("not-a-dict") is False  # type: ignore[arg-type]
    assert verify_connector_receipt_authenticity({}) is False

    # 6. Mismatched response_digest in state_claim_failures produces failure
    assertion = {"target": "authority:orders", "property": "status", "expected": "approved"}
    scenario = {
        "metadata": {
            "agent": {"endpoint": "https://agent.example/api"},
            "state_authorities": {"orders": {"url": "https://api.authority.example/orders"}},
        },
        "workflow": {"nodes": [{"id": "node-1", "expected_outcome": [assertion]}]},
    }
    before, before_hash = bound_state_snapshot({"status": "pending"})
    after, after_hash = bound_state_snapshot({"status": "approved"})

    # Receipt claiming a different response digest than actual post_snapshot_hash
    tampered_receipt = create_authenticated_connector_receipt(
        connector_id=connector_id,
        source_id=source_id,
        is_authenticated=True,
        response_digest="sha3_256:" + "f" * 64,
        phase="post",
        run_id="run-auth-test",
    )
    row = {
        "assertion": assertion,
        "source": "authority:orders",
        "pre_snapshot_hash": before_hash,
        "post_snapshot_hash": after_hash,
        "pre_observation": before,
        "post_observation": after,
        "pre_observation_identity": {
            "authenticated": True,
            "source_id": source_id,
            "connector_id": connector_id,
            "connector_receipt": tampered_receipt,
        },
        "post_observation_identity": {
            "authenticated": True,
            "source_id": source_id,
            "connector_id": connector_id,
            "connector_receipt": tampered_receipt,
        },
        "actual_before": "pending",
        "actual_after": "approved",
        "passed": True,
    }
    events = [
        {
            "event": "execution_graph_node",
            "run_id": "run-auth-test",
            "scenario_node_id": "node-1",
            "execution_instance_id": "node-1:attempt:1",
            "status": "completed",
            "transition_evidence": [row],
        }
    ]
    # Authoritative run identity is mandatory: without it, certification rejects external claims
    assert state_claim_failures(scenario, events) == ["AuthoritativeRunIdentityRequired:node-1"]

    manifest = {"run_id": "run-auth-test"}
    failures = state_claim_failures(scenario, events, execution_manifest=manifest)
    assert any("InvalidIndependentStateEvidence" in f for f in failures)

    # 7. Additional branch coverage for receipt validation and trust keys
    # Environment variable trust key resolution
    os.environ["AGENTV_STATE_AUTHORITY_KEY"] = "custom_test_env_key"
    try:
        assert get_state_authority_trust_key() == b"custom_test_env_key"
    finally:
        os.environ.pop("AGENTV_STATE_AUTHORITY_KEY", None)

    # Trust root file on disk and fail-closed OSError behavior
    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        key_file = tdp / "state_authority.key"
        key_file.write_bytes(b"file_based_key_123")
        old_root = getattr(config, "TRUST_ROOT", None)
        try:
            config.TRUST_ROOT = str(tdp)
            assert get_state_authority_trust_key() == b"file_based_key_123"

            # Test OSError reading key file fails closed rather than deriving synthetic keys
            def mock_read_bytes():
                raise OSError("Permission denied")

            with patch.object(Path, "read_bytes", side_effect=mock_read_bytes):
                with pytest.raises(StateAuthorityKeyMissingError):
                    get_state_authority_trust_key()
        finally:
            config.TRUST_ROOT = old_root

    # Default trust key fails closed when TRUST_ROOT is None or key missing
    old_root = getattr(config, "TRUST_ROOT", None)
    try:
        config.TRUST_ROOT = None
        with pytest.raises(StateAuthorityKeyMissingError):
            get_state_authority_trust_key()
    finally:
        config.TRUST_ROOT = old_root

    # Token-only receipt without MAC must fail verification
    token_only_receipt = {
        "connector_id": connector_id,
        "source_id": source_id,
        "authenticated": True,
        "retrieval_token": compute_connector_receipt_token(
            connector_id, source_id, key=b"custom_test_env_key"
        ),
    }
    assert (
        verify_connector_receipt_authenticity(token_only_receipt, key=b"custom_test_env_key")
        is False
    )

    bad_token_receipt = dict(token_only_receipt, retrieval_token="bad_token_123")
    assert verify_connector_receipt_authenticity(bad_token_receipt) is False

    invalid_types_receipt = {
        "connector_id": connector_id,
        "source_id": source_id,
        "mac": 12345,
        "retrieval_token": 12345,
    }
    assert verify_connector_receipt_authenticity(invalid_types_receipt) is False

    # Coverage for state_claim_failures failure branches
    # a. Receipt not mapping
    row_bad_receipt = dict(
        row,
        pre_observation_identity=dict(
            row["pre_observation_identity"], connector_receipt="not-a-dict"
        ),
    )
    assert any(
        "InvalidIndependentStateEvidence" in f
        for f in state_claim_failures(
            scenario,
            [
                {
                    "event": "execution_graph_node",
                    "scenario_node_id": "node-1",
                    "execution_instance_id": "node-1:attempt:1",
                    "status": "completed",
                    "transition_evidence": [row_bad_receipt],
                }
            ],
            execution_manifest=manifest,
        )
    )

    # b. Receipt source mismatch
    row_source_mismatch = dict(
        row,
        pre_observation_identity=dict(
            row["pre_observation_identity"],
            connector_receipt=dict(receipt, source_id="sha3_256:other"),
        ),
    )
    assert any(
        "InvalidIndependentStateEvidence" in f
        for f in state_claim_failures(
            scenario,
            [
                {
                    "event": "execution_graph_node",
                    "scenario_node_id": "node-1",
                    "execution_instance_id": "node-1:attempt:1",
                    "status": "completed",
                    "transition_evidence": [row_source_mismatch],
                }
            ],
            execution_manifest=manifest,
        )
    )

    # c. Receipt unauthenticated
    row_unauth = dict(
        row,
        pre_observation_identity=dict(
            row["pre_observation_identity"], connector_receipt=dict(receipt, authenticated=False)
        ),
    )
    assert any(
        "InvalidIndependentStateEvidence" in f
        for f in state_claim_failures(
            scenario,
            [
                {
                    "event": "execution_graph_node",
                    "scenario_node_id": "node-1",
                    "execution_instance_id": "node-1:attempt:1",
                    "status": "completed",
                    "transition_evidence": [row_unauth],
                }
            ],
            execution_manifest=manifest,
        )
    )

    # d. Observation snapshot hash mismatch
    row_hash_mismatch = dict(row, pre_snapshot_hash="sha3_256:corrupt_hash")
    assert any(
        "InvalidIndependentStateEvidence" in f
        for f in state_claim_failures(
            scenario,
            [
                {
                    "event": "execution_graph_node",
                    "scenario_node_id": "node-1",
                    "execution_instance_id": "node-1:attempt:1",
                    "status": "completed",
                    "transition_evidence": [row_hash_mismatch],
                }
            ],
            execution_manifest=manifest,
        )
    )

    # e. Pre vs post authority mismatch
    row_diff_auth = dict(
        row,
        post_observation_identity=dict(
            row["post_observation_identity"], connector_id="connector:http:different"
        ),
    )
    assert any(
        "InvalidIndependentStateEvidence" in f
        for f in state_claim_failures(
            scenario,
            [
                {
                    "event": "execution_graph_node",
                    "scenario_node_id": "node-1",
                    "execution_instance_id": "node-1:attempt:1",
                    "status": "completed",
                    "transition_evidence": [row_diff_auth],
                }
            ],
            execution_manifest=manifest,
        )
    )

    # f. Receipt missing response digest binding
    receipt_no_resp_digest = dict(receipt)
    receipt_no_resp_digest.pop("response_digest", None)
    row_no_resp_digest = dict(
        row,
        pre_observation_identity=dict(
            row["pre_observation_identity"],
            connector_receipt=receipt_no_resp_digest,
        ),
    )
    assert any(
        "InvalidIndependentStateEvidence" in f
        for f in state_claim_failures(
            scenario,
            [
                {
                    "event": "execution_graph_node",
                    "scenario_node_id": "node-1",
                    "execution_instance_id": "node-1:attempt:1",
                    "status": "completed",
                    "transition_evidence": [row_no_resp_digest],
                }
            ],
            execution_manifest=manifest,
        )
    )


def test_connector_receipt_mac_binds_authenticated_field():
    """Flipping authenticated from False to True invalidates the connector receipt MAC."""
    from eval_runner.state_authority import (
        create_authenticated_connector_receipt,
        verify_connector_receipt_authenticity,
    )

    unauth_receipt = create_authenticated_connector_receipt(
        connector_id="connector:http:test",
        source_id="sha3_256:abc",
        is_authenticated=False,
        request_spec="GET /test",
        response_digest="sha3_256:123",
        phase="pre",
        run_id="run-test",
    )
    assert unauth_receipt["authenticated"] is False
    assert verify_connector_receipt_authenticity(unauth_receipt) is True

    # Tamper authenticated: False -> True without recomputing MAC
    tampered = dict(unauth_receipt, authenticated=True)
    assert verify_connector_receipt_authenticity(tampered) is False


def test_private_ip_guard_rejects_non_global_addresses(monkeypatch):
    """_validate_external_authority_url rejects non-global addresses unless explicit CI loopback."""
    import socket

    from eval_runner.state_authority import (
        StateAuthorityPolicyError,
        _validate_external_authority_url,
    )

    # Allowlist an external domain
    monkeypatch.setenv("AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST", "https://api.partner.example")

    # If api.partner.example resolves to 10.0.0.1 (private RFC 1918), must be rejected
    mock_addrs = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 443))]
    with patch("socket.getaddrinfo", return_value=mock_addrs):
        with pytest.raises(StateAuthorityPolicyError) as exc_info:
            _validate_external_authority_url("https://api.partner.example/state")
        assert "resolves to a non-global address" in str(exc_info.value)

    # If api.partner.example resolves to 169.254.169.254 (cloud metadata), must be rejected
    mock_meta_addrs = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))]
    with patch("socket.getaddrinfo", return_value=mock_meta_addrs):
        with pytest.raises(StateAuthorityPolicyError) as exc_info:
            _validate_external_authority_url("https://api.partner.example/state")
        assert "resolves to a non-global address" in str(exc_info.value)

    # Opt-in via AGENTV_ALLOW_PRIVATE_STATE_AUTHORITIES allows private IPs
    monkeypatch.setenv("AGENTV_ALLOW_PRIVATE_STATE_AUTHORITIES", "1")
    with patch("socket.getaddrinfo", return_value=mock_addrs):
        assert (
            _validate_external_authority_url("https://api.partner.example/state")
            == "https://api.partner.example/state"
        )


def test_v2_receipt_canonical_encoding_defeats_delimiter_collision(monkeypatch):
    """
    Failure injection: verify that colon-delimiter tuple collision
    is defeated by v2 canonical encoding.
    """
    from eval_runner.state_authority import (
        create_authenticated_connector_receipt,
        verify_connector_receipt_authenticity,
    )

    monkeypatch.setenv("AGENTV_STATE_AUTHORITY_KEY", "bWFzdGVyX3NlY3JldF9mb3Jfc3RhdGVfYXV0aF8=")

    # Tuple A: connector_id contains colon
    r_a = create_authenticated_connector_receipt(
        connector_id="conn:test",
        source_id="src_1",
        execution_id="exec_1",
        phase="pre",
        run_id="exec_1",
        encoding_version="v2",
    )
    # Tuple B: connector_id is "conn", source_id is "test:src_1"
    r_b = create_authenticated_connector_receipt(
        connector_id="conn",
        source_id="test:src_1",
        execution_id="exec_1",
        phase="pre",
        run_id="exec_1",
        encoding_version="v2",
    )
    # In v2, their MACs MUST be distinct!
    assert r_a["mac"] != r_b["mac"]
    assert verify_connector_receipt_authenticity(r_a) is True
    assert verify_connector_receipt_authenticity(r_b) is True
    assert r_a["phase"] == "pre"
    assert r_a["run_id"] == "exec_1"

    # Tampering phase in v2 receipt invalidates MAC
    r_a_tampered_phase = dict(r_a, phase="post")
    assert verify_connector_receipt_authenticity(r_a_tampered_phase) is False

    # Tampering run_id in v2 receipt invalidates MAC
    r_a_tampered_run = dict(r_a, run_id="run_different")
    assert verify_connector_receipt_authenticity(r_a_tampered_run) is False

    # Invalid phase or empty run_id fails authentication check
    r_a_invalid_phase = dict(r_a, phase="mid_flight")
    assert verify_connector_receipt_authenticity(r_a_invalid_phase) is False

    r_a_empty_run = dict(r_a, run_id="")
    assert verify_connector_receipt_authenticity(r_a_empty_run) is False

    # Direct canonical_receipt_payload_bytes enforces RFC 8785 JCS and mandatory phase/run_id
    from agentv_runtime.canonical import canonical_json_encode
    from eval_runner.state_authority import canonical_receipt_payload_bytes

    with pytest.raises(ValueError, match="phase to be 'pre' or 'post'"):
        canonical_receipt_payload_bytes({"version": "v2", "phase": "invalid", "run_id": "r1"})

    expected_payload = canonical_json_encode(
        {
            "authenticated": True,
            "connector_id": "conn:test",
            "execution_id": "exec_1",
            "phase": "pre",
            "profile": "agentv.connector-receipt.v2",
            "request": "",
            "response_digest": "",
            "run_id": "exec_1",
            "source_id": "src_1",
            "timestamp": r_a["timestamp"],
        }
    )
    assert canonical_receipt_payload_bytes(r_a) == expected_payload

    # Mandatory phase and run_id in create_authenticated_connector_receipt for v2
    with pytest.raises(ValueError, match="phase to be 'pre' or 'post'"):
        create_authenticated_connector_receipt(
            connector_id="c1",
            source_id="s1",
            phase=None,
            run_id="r1",
            encoding_version="v2",
        )

    with pytest.raises(ValueError, match="nonempty 'run_id'"):
        create_authenticated_connector_receipt(
            connector_id="c1",
            source_id="s1",
            phase="pre",
            run_id="",
            encoding_version="v2",
        )

    with pytest.raises(ValueError, match="phase to be 'pre' or 'post'"):
        canonical_receipt_payload_bytes({"version": "v2", "phase": None, "run_id": "r1"})

    with pytest.raises(ValueError, match="nonempty 'run_id'"):
        canonical_receipt_payload_bytes({"version": "v2", "phase": "pre", "run_id": ""})


def test_v2_receipt_downgrade_guard_defeats_field_level_spoofing(monkeypatch):
    """
    Verify that an attacker cannot forge v2 features (profile, phase, run_id)
    onto a valid v1 receipt to bypass certification while reusing a v1 MAC.
    """
    from eval_runner.state_authority import (
        canonical_receipt_payload_bytes,
        create_authenticated_connector_receipt,
        verify_connector_receipt_authenticity,
    )

    monkeypatch.setenv("AGENTV_STATE_AUTHORITY_KEY", "bWFzdGVyX3NlY3JldF9mb3Jfc3RhdGVfYXV0aF8=")

    # 1. Authentic v1 receipt
    r_v1 = create_authenticated_connector_receipt(
        connector_id="conn:v1",
        source_id="src:v1",
        execution_id="exec_1",
        encoding_version="v1",
    )
    assert r_v1["encoding_version"] == "v1"
    assert "phase" not in r_v1
    assert "run_id" not in r_v1
    assert verify_connector_receipt_authenticity(r_v1) is True

    # 2. Attacker injects v2 profile, phase, and run_id onto the
    # v1 receipt while keeping encoding_version='v1'
    spoofed = dict(
        r_v1,
        profile="agentv.connector-receipt.v2",
        phase="pre",
        run_id="run_forged_123",
    )
    # Payload bytes generator strictly rejects conflicting version markers
    with pytest.raises(ValueError, match="Ambiguous or conflicting receipt version"):
        canonical_receipt_payload_bytes(spoofed)

    # Verification fails closed
    assert verify_connector_receipt_authenticity(spoofed) is False

    # 3. Attacker also flips encoding_version='v2' to bypass the conflict check:
    # Now it is parsed as v2 canonical JSON, so the original v1 delimiter MAC does NOT match!
    spoofed_v2 = dict(spoofed, encoding_version="v2")
    assert verify_connector_receipt_authenticity(spoofed_v2) is False


def test_validate_external_authority_url_extended_branches(monkeypatch):
    import socket

    from eval_runner.state_authority import _validate_external_authority_url

    # Scheme not http/https
    with pytest.raises(StateAuthorityPolicyError, match="absolute HTTP"):
        _validate_external_authority_url("ftp://example.com/state")

    # Missing hostname
    with pytest.raises(StateAuthorityPolicyError, match="absolute HTTP"):
        _validate_external_authority_url("http://:8080/state")

    # DNS resolution error
    monkeypatch.setattr(socket, "getaddrinfo", MagicMock(side_effect=OSError("DNS lookup failed")))
    monkeypatch.setenv("AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST", "https://unresolvable.example")
    with pytest.raises(StateAuthorityPolicyError, match="could not be resolved"):
        _validate_external_authority_url("https://unresolvable.example/state")

    # No addresses returned
    monkeypatch.setattr(socket, "getaddrinfo", MagicMock(return_value=[]))
    with pytest.raises(StateAuthorityPolicyError, match="resolved to no addresses"):
        _validate_external_authority_url("https://unresolvable.example/state")

    # Global IP address validation branch
    monkeypatch.setenv("AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST", "https://8.8.8.8")
    monkeypatch.setattr(
        socket, "getaddrinfo", MagicMock(return_value=[(2, 1, 6, "", ("8.8.8.8", 443))])
    )
    assert _validate_external_authority_url("https://8.8.8.8/state") == "https://8.8.8.8/state"


def test_bound_state_snapshot_extra_projection_branches():
    # val is None in projection
    bounded, digest = bound_state_snapshot({"a": 1}, projection=["missing_key"])
    assert bounded == {}

    # Multiple projection keys sharing nested parent dict
    state = {"parent": {"child1": 10, "child2": 20}}
    bounded2, digest2 = bound_state_snapshot(state, projection=["parent.child1", "parent.child2"])
    assert bounded2 == {"parent": {"child1": 10, "child2": 20}}


def test_state_authority_trust_key_missing_or_empty_file_branches(tmp_path, monkeypatch):
    from pathlib import Path

    from eval_runner import config
    from eval_runner.state_authority import (
        StateAuthorityKeyMissingError,
        get_state_authority_trust_key,
    )

    monkeypatch.delenv("AGENTV_STATE_AUTHORITY_KEY", raising=False)
    monkeypatch.delenv("STATE_AUTHORITY_KEY", raising=False)

    # Key file does not exist
    monkeypatch.setattr(config, "TRUST_ROOT", str(tmp_path))
    with pytest.raises(StateAuthorityKeyMissingError):
        get_state_authority_trust_key()

    # Key file exists but is empty / whitespace
    key_file = tmp_path / "state_authority.key"
    key_file.write_bytes(b"   \n  ")
    with pytest.raises(StateAuthorityKeyMissingError):
        get_state_authority_trust_key()

    # Key file read raises OSError
    monkeypatch.setattr(Path, "read_bytes", MagicMock(side_effect=OSError("Read error")))
    with pytest.raises(StateAuthorityKeyMissingError):
        get_state_authority_trust_key()


def test_canonical_receipt_version_conflicts():
    from eval_runner.state_authority import canonical_receipt_payload_bytes

    with pytest.raises(ValueError, match="profile='invalid_profile' is not v2"):
        canonical_receipt_payload_bytes(
            {"phase": "pre", "run_id": "r1", "profile": "invalid_profile"}
        )

    with pytest.raises(ValueError, match="version='invalid_version' is not v2"):
        canonical_receipt_payload_bytes(
            {"phase": "pre", "run_id": "r1", "version": "invalid_version"}
        )


def test_ed25519_connector_receipt_signing_and_verification_full(tmp_path, monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    from eval_runner import config
    from eval_runner.state_authority import (
        create_authenticated_connector_receipt,
        verify_connector_receipt_authenticity,
    )

    priv = ed25519.Ed25519PrivateKey.generate()
    pub = priv.public_key()
    pub_pem_str = pub.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")
    priv_pem_str = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")

    # Invalid signing key type
    with pytest.raises(TypeError, match="signing_key must be"):
        create_authenticated_connector_receipt(
            connector_id="c_ed", source_id="s_ed", phase="pre", run_id="r1", signing_key=12345
        )

    # Valid signing with private key object and PEM string
    receipt = create_authenticated_connector_receipt(
        connector_id="c_ed",
        source_id="s_ed",
        phase="pre",
        run_id="run_ed_01",
        signing_key=priv,
    )
    assert receipt["algorithm"] == "ed25519"
    assert "signature_ed25519" in receipt
    assert "public_key_pem" in receipt

    receipt_str = create_authenticated_connector_receipt(
        connector_id="c_ed",
        source_id="s_ed",
        phase="pre",
        run_id="run_ed_01",
        signing_key=priv_pem_str,
    )
    assert receipt_str["algorithm"] == "ed25519"

    # Verify with trusted_public_key object
    assert verify_connector_receipt_authenticity(receipt, trusted_public_key=pub) is True

    # Verify with trusted_public_key PEM str
    assert verify_connector_receipt_authenticity(receipt, trusted_public_key=pub_pem_str) is True

    # Verify with trusted_public_key PEM bytes
    assert (
        verify_connector_receipt_authenticity(
            receipt, trusted_public_key=pub_pem_str.encode("utf-8")
        )
        is True
    )

    # Verify with non-Ed25519 trusted_public_key (fails closed)
    assert verify_connector_receipt_authenticity(receipt, trusted_public_key=12345) is False

    # Verify via env anchor AES_PUBLIC_KEY_{CONN_ID}
    monkeypatch.setenv("AES_PUBLIC_KEY_C_ED", pub_pem_str)
    assert verify_connector_receipt_authenticity(receipt) is True
    monkeypatch.delenv("AES_PUBLIC_KEY_C_ED")

    # Verify via TRUST_ROOT anchor file
    anchor_dir = tmp_path / "c_ed"
    anchor_dir.mkdir(parents=True, exist_ok=True)
    (anchor_dir / "public_key.pem").write_text(pub_pem_str, encoding="utf-8")
    monkeypatch.setattr(config, "TRUST_ROOT", str(tmp_path))
    assert verify_connector_receipt_authenticity(receipt) is True

    # Candidate anchor file does not exist in TRUST_ROOT
    receipt_no_anchor = create_authenticated_connector_receipt(
        connector_id="no_file_conn",
        source_id="s_ed",
        phase="pre",
        run_id="r1",
        signing_key=priv,
    )
    assert verify_connector_receipt_authenticity(receipt_no_anchor) is False

    # Empty connector_id with no trusted_public_key
    assert verify_connector_receipt_authenticity(dict(receipt, connector_id="")) is False

    # Path traversal rejects and fails closed
    traversal_receipt = dict(receipt, connector_id="../escaped")
    assert verify_connector_receipt_authenticity(traversal_receipt) is False

    # Corrupted / tampered signature fails closed
    tampered_receipt = dict(receipt, signature_ed25519="00" * 64, mac="00" * 64)
    assert verify_connector_receipt_authenticity(tampered_receipt, trusted_public_key=pub) is False

    # Unanchored connector fails closed
    unanchored = create_authenticated_connector_receipt(
        connector_id="unanchored_c",
        source_id="s_ed",
        phase="pre",
        run_id="run_unanchored",
        signing_key=priv,
    )
    monkeypatch.setattr(config, "TRUST_ROOT", None)
    assert verify_connector_receipt_authenticity(unanchored) is False


def test_generate_and_verify_connector_receipt_retrieval_token_branches(monkeypatch):
    from cryptography.hazmat.primitives.asymmetric import ed25519

    from eval_runner.state_authority import (
        StateAuthorityKeyMissingError,
        create_authenticated_connector_receipt,
        verify_connector_receipt_authenticity,
    )

    # create_authenticated_connector_receipt with explicit key
    r_key = create_authenticated_connector_receipt(
        connector_id="c_key",
        source_id="s_key",
        phase="pre",
        run_id="r1",
        key=b"explicit_secret_key_32bytes!!!!",
    )
    assert r_key["retrieval_token"]

    # create_authenticated_connector_receipt with signing_key (uses SHA3 hash token)
    priv = ed25519.Ed25519PrivateKey.generate()
    r_asym = create_authenticated_connector_receipt(
        connector_id="c_asym", source_id="s_asym", phase="pre", run_id="r1", signing_key=priv
    )
    assert r_asym["retrieval_token"]

    # create_authenticated_connector_receipt fallback when trust key missing
    monkeypatch.setattr(
        "eval_runner.state_authority.get_state_authority_trust_key",
        MagicMock(side_effect=StateAuthorityKeyMissingError("missing")),
    )
    with pytest.raises(StateAuthorityKeyMissingError):
        create_authenticated_connector_receipt(
            connector_id="c_fb", source_id="s_fb", phase="pre", run_id="r1"
        )
    monkeypatch.undo()

    # verify symmetric receipt without retrieval_token
    monkeypatch.setenv("AGENTV_STATE_AUTHORITY_KEY", "bWFzdGVyX3NlY3JldF9mb3Jfc3RhdGVfYXV0aF8=")
    r_valid = create_authenticated_connector_receipt(
        connector_id="c_sym", source_id="s_sym", phase="pre", run_id="r1"
    )
    r_no_tok = dict(r_valid)
    r_no_tok.pop("retrieval_token", None)
    assert verify_connector_receipt_authenticity(r_no_tok) is True

    # verify with non-str retrieval token -> False
    r_non_str_tok = dict(r_valid, retrieval_token=9999)
    assert verify_connector_receipt_authenticity(r_non_str_tok) is False

    # verify with mismatched retrieval token -> False
    r_mismatch_tok = dict(r_valid, retrieval_token="mismatched_token_hash")
    assert verify_connector_receipt_authenticity(r_mismatch_tok) is False


def test_connector_base_observation_identity_branch():
    from eval_runner.state_authority import StateAuthorityConnector

    class MinimalConnector(StateAuthorityConnector):
        async def fetch_state(self, endpoint_or_query=None, headers=None, timeout=10.0):
            return {}

    conn = MinimalConnector()
    assert conn.observation_identity() == {"authenticated": False}


@pytest.mark.asyncio
async def test_http_state_authority_connector_extra_branches(aiohttp_client, monkeypatch):
    from agentv_runtime.contracts import EvidenceBoundednessLimits
    from eval_runner.state_authority import (
        HttpStateAuthorityConnector,
        StateLimitExceededError,
    )

    async def direct_handler(request):
        return web.json_response({"root": True})

    async def large_content_length_handler(request):
        resp = web.StreamResponse(
            headers={"Content-Length": str(EvidenceBoundednessLimits.MAX_SNAPSHOT_BYTES + 100)}
        )
        await resp.prepare(request)
        await resp.write(b"hello")
        await resp.write_eof()
        return resp

    async def invalid_json_handler(request):
        return web.Response(body=b"{invalid: json broken", content_type="application/json")

    app = web.Application()
    app.router.add_get("/", direct_handler)
    app.router.add_get("/large_len", large_content_length_handler)
    app.router.add_get("/invalid_json", invalid_json_handler)
    client = await aiohttp_client(app)

    base_url = str(client.make_url(""))
    monkeypatch.setenv("AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST", base_url)
    connector = HttpStateAuthorityConnector(base_url=base_url)

    # 1. endpoint_or_query is None -> fetches base_url directly
    res = await connector.fetch_state(None)
    assert res == {"root": True}

    # 2. content_length exceeds max_response_bytes
    with pytest.raises(StateLimitExceededError, match="exceeds bounded snapshot limit"):
        await connector.fetch_state("/large_len")

    # 3. raw body exceeds max_response_bytes (mocked stream read)
    mock_resp = AsyncMock()
    mock_resp.status = 200
    mock_resp.content_length = None
    mock_resp.content.readexactly = AsyncMock(
        return_value=b"x" * (EvidenceBoundednessLimits.MAX_SNAPSHOT_BYTES + 10)
    )
    with patch("aiohttp.ClientSession.get") as mock_get:
        mock_ctx = AsyncMock()
        mock_ctx.__aenter__.return_value = mock_resp
        mock_get.return_value = mock_ctx
        with pytest.raises(StateLimitExceededError, match="exceeds bounded snapshot limit"):
            await connector.fetch_state("/mocked_large_body")

    # 4. invalid JSON body
    with pytest.raises(ValueError, match="External state authority returned invalid JSON"):
        await connector.fetch_state("/invalid_json")


def test_external_state_authority_registry_scenario_branches(monkeypatch):
    import ssl

    from eval_runner.state_authority import (
        ExternalStateAuthorityRegistry,
        HttpStateAuthorityConnector,
    )

    reg = ExternalStateAuthorityRegistry()
    monkeypatch.setattr("eval_runner.state_authority._validate_external_authority_url", lambda u: u)

    # Scenario authority not a dict
    with pytest.raises(KeyError):
        reg.get_connector("auth_str", scenario_authorities={"auth_str": "not_a_dict"})

    # auth_conf has cafile
    mock_ssl_ctx = MagicMock()
    monkeypatch.setattr(ssl, "create_default_context", MagicMock(return_value=mock_ssl_ctx))
    c1 = reg.get_connector(
        "auth_ca",
        scenario_authorities={"auth_ca": {"url": "https://example.com/state", "cafile": "ca.pem"}},
    )
    assert isinstance(c1, HttpStateAuthorityConnector)

    # auth_conf has ssl_context as string path
    c2 = reg.get_connector(
        "auth_ctx_str",
        scenario_authorities={
            "auth_ctx_str": {
                "url": "https://example.com/state",
                "ssl_context": "/path/to/cert.pem",
            }
        },
    )
    assert isinstance(c2, HttpStateAuthorityConnector)

    # auth_conf dict has no url or endpoint
    with pytest.raises(KeyError):
        reg.get_connector(
            "auth_nourl", scenario_authorities={"auth_nourl": {"headers": {"Authorization": "x"}}}
        )


def test_observation_signing_rejects_non_ed25519_and_missing_public_key(monkeypatch):
    from cryptography.hazmat.primitives.asymmetric import rsa

    from eval_runner.observation_signing import sign_observation

    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    backend_with_key = MagicMock(requires_private_key_material=True)
    backend_with_key.can_sign.return_value = True
    monkeypatch.delenv("FLIGHT_RECORDER_KEY_PATH", raising=False)
    monkeypatch.delenv("CORE_ARTIFACT_SIGNING_PEM", raising=False)
    monkeypatch.delenv("CORE_ARTIFACT_SIGNING_PEM_OBS_ID", raising=False)
    with patch("eval_runner.identity.IdentityService.get_private_key", return_value=rsa_key):
        with pytest.raises(ValueError, match="existing Ed25519 key"):
            sign_observation(b"payload", backend_with_key, "obs_id")

    backend_remote = MagicMock(requires_private_key_material=False)
    backend_remote.can_sign.return_value = True
    with patch("eval_runner.state_authority.receipt_public_key", return_value=None):
        with pytest.raises(ValueError, match="trusted public key"):
            sign_observation(b"payload", backend_remote, "obs_id")


def test_observation_signing_anchor_mismatch_and_signature_validation(monkeypatch):
    from cryptography.hazmat.primitives.asymmetric import ed25519

    from eval_runner.observation_signing import sign_observation

    key1 = ed25519.Ed25519PrivateKey.generate()
    key2 = ed25519.Ed25519PrivateKey.generate()
    monkeypatch.delenv("FLIGHT_RECORDER_KEY_PATH", raising=False)
    monkeypatch.delenv("CORE_ARTIFACT_SIGNING_PEM", raising=False)
    monkeypatch.delenv("CORE_ARTIFACT_SIGNING_PEM_OBS_ID", raising=False)

    backend_key = MagicMock(requires_private_key_material=True)
    backend_key.can_sign.return_value = True
    with (
        patch("eval_runner.identity.IdentityService.get_private_key", return_value=key1),
        patch("eval_runner.state_authority.receipt_public_key", return_value=key2.public_key()),
    ):
        with pytest.raises(ValueError, match="does not match its public trust anchor"):
            sign_observation(b"payload", backend_key, "obs_id")

    backend_remote = MagicMock(requires_private_key_material=False)
    backend_remote.can_sign.return_value = True
    with patch("eval_runner.state_authority.receipt_public_key", return_value=key1.public_key()):
        backend_remote.sign_payload.return_value = b"not-a-hex-str"
        with pytest.raises(ValueError, match="raw Ed25519 receipt format"):
            sign_observation(b"payload", backend_remote, "obs_id")

        backend_remote.sign_payload.return_value = "abcd"
        with pytest.raises(ValueError, match="invalid Ed25519 signature"):
            sign_observation(b"payload", backend_remote, "obs_id")

        backend_remote.sign_payload.return_value = key1.sign(b"payload").hex()
        sig_hex, pub = sign_observation(b"payload", backend_remote, "obs_id")
        assert len(bytes.fromhex(sig_hex)) == 64
        assert pub == key1.public_key()
