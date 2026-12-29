"""
tests/unit/console/test_console_system_and_scenarios_routes.py
Behavioral test suite for System, Documentation, Diagnostic,
and Scenario endpoints in the Visual Console.
"""

import json
import os
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

from eval_runner import config
from eval_runner.console.routes.system import DebuggerStateStore, system_bp
from eval_runner.utils import rmtree_resilient


@pytest.fixture(scope="module")
def console_jail(request):
    worker_id = getattr(request.config, "workerinput", {}).get("workerid", "master")
    tmp_root = Path(tempfile.gettempdir()) / f"aes_console_sys_jail_routes_{worker_id}"
    root = tmp_root / "root"
    runs = root / "runs"
    docs = root / "docs-v1-deprecated-reference"

    if tmp_root.exists():
        rmtree_resilient(tmp_root)

    os.makedirs(runs, exist_ok=True)
    os.makedirs(docs / "guides", exist_ok=True)
    os.makedirs(docs / "api", exist_ok=True)
    os.makedirs(docs / "tutorials", exist_ok=True)
    yield {"root": root, "runs": runs, "docs": docs}

    if tmp_root.exists():
        rmtree_resilient(tmp_root)


@pytest.fixture
def client(console_jail, monkeypatch):
    from eval_runner.console.routes.scenarios import scenario_bp
    from eval_runner.reference.local_run_store import LocalFileRunStore

    app = Flask(__name__)
    app.secret_key = "test-secret"
    app.extensions["agentv_run_store"] = LocalFileRunStore(console_jail["runs"])
    app.register_blueprint(system_bp, url_prefix="/api")
    app.register_blueprint(scenario_bp, url_prefix="/api")

    monkeypatch.setattr(config, "PROJECT_ROOT", console_jail["root"])
    monkeypatch.setattr(config, "RUN_LOG_DIR", console_jail["runs"])
    monkeypatch.setenv("AGENTV_TEST_AUTH_BYPASS", "1")

    with patch("eval_runner.console.auth_manager.require_permission", lambda _: lambda f: f):
        yield app.test_client()


@pytest.fixture(autouse=True)
def clean_state():
    DebuggerStateStore.reset()


# ---------------------------------------------------------------------------
# 1. Debugger State Store Ingest and Formatting
# ---------------------------------------------------------------------------


def test_debugger_state_handle_event_non_dict_fallback():
    """Verify DebuggerStateStore extracts fields when event object is non-dict."""

    class MockEvent:
        def __init__(self):
            self.name = "mock_event"
            self.data = {"val": 123}
            self.timestamp = "time_stamp"

    DebuggerStateStore.handle_event(MockEvent())
    state = DebuggerStateStore.get_state()
    assert state["timeline"][0]["event"] == "mock_event"
    assert state["timeline"][0]["val"] == 123


def test_debugger_state_handle_event_status_attribute_fallback():
    """Verify DebuggerStateStore falls back to status when event name is absent."""
    e = {"status": "in_progress", "foo": "bar"}
    DebuggerStateStore.handle_event(e)
    state = DebuggerStateStore.get_state()
    assert state["timeline"][0]["event"] == "in_progress"


def test_debugger_state_root_cause_extraction():
    """Verify DebuggerStateStore extracts and isolates root cause event telemetry."""
    DebuggerStateStore.handle_event(
        {
            "event": "custom",
            "is_root_cause": True,
            "reason": "Failed health check",
            "confidence": 0.9,
        }
    )
    state = DebuggerStateStore.get_state()
    assert "root_cause" in state
    assert state["root_cause"]["reason"] == "Failed health check"
    assert state["root_cause"]["confidence"] == 0.9


def test_debugger_state_store_post_event_non_dict_data_handling():
    """Verify DebuggerStateStore.post_event safely ingests non-dict data payloads."""
    DebuggerStateStore.reset()
    DebuggerStateStore.post_event({"event": "test"})
    DebuggerStateStore.post_event({"event": "test", "data": "string_not_dict"})
    assert len(DebuggerStateStore._events) == 2


def test_debugger_state_external_tool_call_provenance():
    """Verify DebuggerStateStore tags external_reported provenance on EXTERNAL_TOOL_CALL."""
    from eval_runner.events import CoreEvents

    DebuggerStateStore.reset()
    DebuggerStateStore.handle_event(
        {
            "event": CoreEvents.EXTERNAL_TOOL_CALL,
            "data": {"name": "verify_external_coverage", "arguments": {"patient_id": "P-101"}},
        }
    )
    state = DebuggerStateStore.get_state()
    assert state["summary"]["last_tool"] == "verify_external_coverage"
    assert state["summary"]["last_tool_provenance"] == "external_reported"


def test_debugger_state_loan_narrative_formatting(client):
    """Verify loan narrative summary formatting for industrial demo runs."""
    from eval_runner.events import CoreEvents

    res = client.post(
        "/api/debugger/state",
        json={
            "event": CoreEvents.RUN_END,
            "data": {"status": "COMPLETED", "run_id": "run-loan-demo-001"},
        },
    )
    assert res.status_code == 200
    state = client.get("/api/debugger/state").get_json()
    msg = state["data"]["summary"]["message"]
    assert "Industrial Demo Narrative" not in msg


def test_debugger_state_demo_trace_hydration_bypass(client):
    client.application.config["DEBUG"] = True
    from eval_runner import config

    with patch.object(config, "ENABLE_DEMO", True):
        """Verify debugger state serves demo traces directly when present."""
        demo_events = [{"event": "run_start", "data": {}}]
        with patch("eval_runner.console.demo_traces.get_demo_trace", return_value=demo_events):
            res = client.get("/api/debugger/state?run_id=run-loan-demo-hydrate")
        assert res.status_code == 200
        body = res.get_json()
        assert "data" in body
        assert "timeline" in body["data"]


def test_debugger_state_nested_glob_and_empty_line_handling(client):
    """Verify trace parsing via provider get_events."""

    class FakeEventsStore:
        def get_events(self, run_id, offset=0, limit=10_000_000, context=None):
            return [{"event": "run_start", "data": {}}]

    with patch("eval_runner.console.routes.system.get_run_store", return_value=FakeEventsStore()):
        res = client.get("/api/debugger/state?run_id=glob_run_id")
        assert res.status_code == 200
        assert len(res.get_json()["data"]["timeline"]) == 1


def test_debugger_state_corrupt_trace_error_reporting(client, console_jail):
    """Verify 500 error reporting when historical trace contains invalid JSON."""
    run_id = "broken_trace_run"
    run_dir = console_jail["runs"] / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.jsonl").write_text("invalid json lines here{", encoding="utf-8")

    res = client.get(f"/api/debugger/state?run_id={run_id}")
    assert res.status_code == 500
    assert "Failed to parse trace file" in res.get_json()["error"]


def test_debugger_state_missing_trace_404(client):
    """Verify 404 response when requesting non-existent run ID trace."""
    res = client.get("/api/debugger/state?run_id=missing_run_id_for_debugger")
    assert res.status_code == 404
    assert "Provider trace not found" in res.get_json()["error"]


# ---------------------------------------------------------------------------
# 2. Navigation, Docs, and System Info Routes
# ---------------------------------------------------------------------------


def test_navigation_registry_delivery(client):
    """Verify /api/nav delivers configured navigation manifest."""
    with patch.dict(client.application.config, {"NAV_REGISTRY": ["item1", "item2"]}):
        res = client.get("/api/nav")
        assert res.status_code == 200
        assert res.get_json()["nav"] == ["item1", "item2"]


def test_nav_extension_inventory_paired_registration_deduplication(client):
    """Verify paired registrations merge into one canonical item with declared relationships."""
    paired_nav = [
        {
            "id": "audit-server-comp",
            "name": "Audit Component",
            "path": "/audit",
            "type": "component",
            "componentName": "AuditPluginView",
            "capabilityId": "compliance_audit",
            "extensionId": "com.enterprise.audit",
        },
        {
            "id": "audit-remote-ext",
            "name": "Audit Extension",
            "path": "/audit",
            "remoteEntry": "/extensions/audit/entry.mjs",
            "sriHash": "sha3-256-audit999",
            "capabilityId": "compliance_audit",
            "extensionId": "com.enterprise.audit",
            "publisher": "Enterprise Corp",
            "version": "1.4.0",
            "tier": "official",
        },
    ]
    with patch.dict(client.application.config, {"NAV_REGISTRY": paired_nav}):
        # Default /api/nav de-duplicates the extension capability
        res = client.get("/api/nav")
        assert res.status_code == 200
        data = res.get_json()
        assert len(data["nav"]) == 1
        canonical = data["nav"][0]
        assert canonical["capabilityId"] == "compliance_audit"
        assert canonical["extensionId"] == "com.enterprise.audit"
        assert canonical["registrationKind"] == "remote_extension"
        assert canonical["remoteEntry"] == "/extensions/audit/entry.mjs"
        assert canonical["componentName"] == "AuditPluginView"
        assert canonical["sriHash"] == "sha3-256-audit999"
        assert canonical["publisher"] == "Enterprise Corp"
        assert canonical["version"] == "1.4.0"
        assert canonical["trustTier"] == "official"
        assert "audit-server-comp" in canonical["relatedRegistrationIds"]
        assert "audit-remote-ext" in canonical["relatedRegistrationIds"]


def test_nav_extension_inventory_view_and_navigation_detail_deduplication(client):
    """Verify ?view=inventory returns only canonical extensions and collapses nav details."""
    multi_nav = [
        {"id": "dashboard", "title": "Dashboard", "path": "/", "type": "internal"},
        {
            "id": "ops-dashboard",
            "title": "Ops Dashboard",
            "path": "/ops",
            "remoteEntry": "/extensions/ops/entry.js",
            "capabilityId": "ops",
            "extensionId": "com.enterprise.ops",
            "version": "2.0.0",
        },
        {
            "id": "ops-settings",
            "title": "Ops Settings",
            "path": "/ops/settings",
            "remoteEntry": "/extensions/ops/entry.js",
            "capabilityId": "ops",
            "extensionId": "com.enterprise.ops",
            "version": "2.0.0",
        },
        {
            "id": "health-comp",
            "title": "Health Status",
            "path": "/health",
            "type": "component",
            "componentName": "HealthWidget",
            "capabilityId": "health",
        },
    ]
    with patch.dict(client.application.config, {"NAV_REGISTRY": multi_nav}):
        # Query view=inventory: filters out core nav and returns canonical extension inventory
        res = client.get("/api/nav?view=inventory")
        assert res.status_code == 200
        data = res.get_json()
        assert len(data["nav"]) == 2  # exactly 2 distinct capabilities (ops and health)

        by_cap = {item["capabilityId"]: item for item in data["nav"]}
        assert "ops" in by_cap
        assert "health" in by_cap

        ops = by_cap["ops"]
        assert ops["registrationKind"] == "remote_extension"
        assert ops["remoteEntry"] == "/extensions/ops/entry.js"
        assert "ops-dashboard" in ops["relatedRegistrationIds"]
        assert "ops-settings" in ops["relatedRegistrationIds"]

        health = by_cap["health"]
        assert health["registrationKind"] == "server_component"
        assert health["componentName"] == "HealthWidget"
        assert health.get("remoteEntry") is None
        assert "health-comp" in health["relatedRegistrationIds"]


def test_list_docs_categorization_and_hidden_file_filtering(client, console_jail):
    """Verify list_docs categorizes documentation and filters hidden directories."""
    docs_dir = console_jail["docs"]
    github_doc = docs_dir / ".github" / "workflows" / "ci.md"
    github_doc.parent.mkdir(parents=True, exist_ok=True)
    github_doc.write_text("ci", encoding="utf-8")

    api_doc = docs_dir / "api" / "ref.md"
    api_doc.write_text("ref", encoding="utf-8")

    tut_doc = docs_dir / "tutorials" / "learn.md"
    tut_doc.write_text("learn", encoding="utf-8")

    res = client.get("/api/docs")
    assert res.status_code == 200
    docs = res.get_json()["docs"]

    ids = [d["id"] for d in docs]
    assert "ci" not in ids

    cats = {d["id"]: d["category"] for d in docs}
    assert cats.get("ref") == "API Reference"
    assert cats.get("learn") == "Tutorial"


def test_list_docs_duplicate_stem_deduplication(client, console_jail):
    """Verify list_docs deduplicates document items sharing the same stem."""
    docs_dir = console_jail["docs"]
    doc1 = docs_dir / "dup.md"
    doc2 = docs_dir / "guides" / "dup.md"
    doc1.write_text("dup1", encoding="utf-8")
    doc2.write_text("dup2", encoding="utf-8")

    res = client.get("/api/docs")
    assert res.status_code == 200
    docs = res.get_json()["docs"]
    stems = [d["id"] for d in docs]
    assert stems.count("dup") == 1


def test_list_docs_missing_directory_graceful_empty_list(client):
    """Verify list_docs returns empty array when documentation root is missing."""
    with patch.object(config, "PROJECT_ROOT", Path("non_existent_folder_xyz")):
        res = client.get("/api/docs")
        assert res.status_code == 200
        assert res.get_json()["docs"] == []


def test_read_doc_extension_fallback(client, console_jail):
    """Verify read_doc automatically appends .md extension when omitted."""
    docs_dir = console_jail["docs"]
    doc = docs_dir / "my_guide.md"
    doc.write_text("my guide content", encoding="utf-8")

    res = client.get("/api/docs/my_guide")
    assert res.status_code == 200
    assert res.get_json()["content"] == "my guide content"


def test_read_doc_not_found(client):
    """Verify read_doc returns 404 when markdown file does not exist."""
    res = client.get("/api/docs/nonexistent_doc_file_path.md")
    assert res.status_code == 404
    assert res.get_json()["error"] == "Not Found"


def test_security_intercept_path_traversal_attempts(client):
    """Verify security interceptor blocks directory traversal attempts in routes."""
    res = client.get("/api/docs/..%2fetc/passwd")
    assert res.status_code == 403
    assert "Security: Unauthorized Path Traversal" in res.get_json()["error"]


def test_system_info_agent_provider_inference(client):
    """Verify /api/info accurately identifies configured LLM provider and endpoints."""
    from eval_runner.catalog import ScenarioCatalog

    catalog = ScenarioCatalog.get_instance()
    catalog.clear_instance()
    catalog = ScenarioCatalog.get_instance()
    catalog.scenarios = []

    try:
        with (
            patch("eval_runner.config.GOOGLE_API_KEY", None),
            patch("eval_runner.config.ANTHROPIC_API_KEY", None),
            patch("eval_runner.config.OPENAI_API_KEY", "key"),
            patch("eval_runner.config.AGENT_API_URLS", ["http://localhost:11434"]),
            patch("eval_runner.catalog.ScenarioCatalog.load_index") as mock_load_index,
            patch("eval_runner.plugins.manager.plugins", []),
        ):
            res = client.get("/api/info")
            assert res.status_code == 200
            mock_load_index.assert_called_once()
            assert res.get_json()["agent_endpoint"] == "GPT (OpenAI)"
    finally:
        catalog.scenarios = []


def test_system_ping(client):
    """Verify /api/ping responds with status pong."""
    res = client.get("/api/ping")
    assert res.status_code == 200
    assert res.get_json()["status"] == "pong"


# ---------------------------------------------------------------------------
# 3. Cleanup, Diagnostics, and Ollama Routes
# ---------------------------------------------------------------------------


def test_cleanup_runs_files_and_plugin_notification(client):
    """Verify cleanup_runs removes stale runs via provider and triggers plugin hooks."""

    class FakeCleanupStore:
        def __init__(self):
            self.deleted = []

        def list_runs(self, limit=10_000, context=None):
            return [{"run_id": "run_dir_1"}, {"run_id": "run_1"}]

        def delete_run(self, run_id, context=None):
            self.deleted.append(run_id)
            return True

    class CrashingCleanupPlugin:
        def on_cleanup_runs(self):
            raise ValueError("Plugin cleanup failed")

    from eval_runner.plugins import manager

    plugin = CrashingCleanupPlugin()
    manager.plugins.append(plugin)
    fake_store = FakeCleanupStore()

    try:
        with patch("eval_runner.console.routes.system.get_run_store", return_value=fake_store):
            res = client.post("/api/cleanup-runs")
            assert res.status_code == 200
            assert res.get_json()["count"] >= 2
            assert fake_store.deleted == ["run_dir_1", "run_1"]
    finally:
        manager.plugins.remove(plugin)


def test_cleanup_runs_missing_directory_returns_zero(client):
    """Verify cleanup_runs returns count 0 when no runs exist."""

    class EmptyStore:
        def list_runs(self, limit=10_000, context=None):
            return []

    with patch("eval_runner.console.routes.system.get_run_store", return_value=EmptyStore()):
        res = client.post("/api/cleanup-runs")
        assert res.status_code == 200
        assert res.get_json()["count"] == 0


def test_cleanup_runs_exception_returns_500(client):
    """Verify cleanup_runs returns 500 on store error."""
    with patch(
        "eval_runner.console.routes.system.get_run_store", side_effect=OSError("Disk locked")
    ):
        res = client.post("/api/cleanup-runs")
        assert res.status_code == 500
        assert "Disk locked" in res.get_json()["message"]


def test_doctor_audit_exception_handling(client):
    """Verify /api/v1/doctor returns 500 when diagnostics registry encounters fatal failure."""
    with patch(
        "eval_runner.console.routes.system.get_simulator_registry",
        side_effect=RuntimeError("Doctor audit failed"),
    ):
        res = client.get("/api/v1/doctor")
        assert res.status_code == 500
        assert "Doctor audit failed" in res.get_json()["error"]


def test_ollama_status_connectivity_matrix(client):
    """Verify ollama status check across valid server, unreachable server, and non-http protocol."""

    class FakeResponse:
        status = 200

        def read(self):
            return b'{"models": [{"name": "llama3:latest"}, {"name": "mistral"}]}'

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

    with patch("urllib.request.urlopen", return_value=FakeResponse()):
        res = client.get("/api/system/ollama-status")
    assert res.status_code == 200
    data = res.get_json()
    assert data["available"] is True
    assert data["models"] == ["llama3:latest", "mistral"]

    with patch("urllib.request.urlopen", side_effect=OSError("connection refused")):
        res2 = client.get("/api/system/ollama-status")
    assert res2.status_code == 200
    assert res2.get_json()["available"] is False

    with patch.object(config, "OLLAMA_BASE_URL", "grpc://localhost:9000", create=True):
        res3 = client.get("/api/system/ollama-status")
    assert res3.status_code == 200
    assert res3.get_json()["available"] is False


# ---------------------------------------------------------------------------
# 4. Auto-Translate and Scenario Mutation Routes
# ---------------------------------------------------------------------------


def test_auto_translate_success_flow(client):
    """Verify /api/v1/auto-translate converts specification markdown into scenario."""
    mock_scenario = {"id": "scenario-1", "title": "Mock Title"}

    async def mock_translate(*args, **kwargs):
        return mock_scenario

    with patch("eval_runner.auto_translate.translate_to_scenario", side_effect=mock_translate):
        res = client.post("/api/v1/auto-translate", json={"text": "raw specs", "model": "m1"})
        assert res.status_code == 200
        assert res.get_json() == mock_scenario


def test_auto_translate_missing_text_returns_400(client):
    """Verify /api/v1/auto-translate rejects requests lacking input text."""
    res = client.post("/api/v1/auto-translate", json={"model": "m1"})
    assert res.status_code == 400
    assert "Missing required field: text" in res.get_json()["error"]


def test_scenarios_evaluate_by_scenario_id(client, console_jail):
    """Verify /api/v1/evaluate resolves scenarios by ID from catalog index."""
    from eval_runner.catalog import ScenarioCatalog

    cat = ScenarioCatalog.get_instance()
    scen_dir = console_jail["root"] / "industries" / "generic" / "scenarios"
    scen_dir.mkdir(parents=True, exist_ok=True)
    scen_file = scen_dir / "scen_evaluate_id.json"
    scen_file.write_text('{"id": "scen_evaluate_id", "title": "Scen Title"}', encoding="utf-8")

    # Hermetic: restore singleton state so xdist workers are not polluted.
    prev_scenarios = cat.scenarios
    cat.scenarios = [
        {"id": "scen_evaluate_id", "path": "industries/generic/scenarios/scen_evaluate_id.json"}
    ]
    try:
        from eval_runner.reference.inprocess_backend import InProcessExecutionBackend

        backend = InProcessExecutionBackend.get_instance()
        with (
            patch(
                "eval_runner.loader.load_scenario_file",
                return_value={
                    "id": "scen_evaluate_id",
                    "workflow": {
                        "nodes": [
                            {
                                "id": "n1",
                                "task_description": "Run",
                                "expected_outcome": [
                                    {"target": "message", "expected": "ok", "mode": "regex"}
                                ],
                            }
                        ]
                    },
                },
            ),
            # The route submits through the InProcessExecutionBackend;
            # intercept at that boundary so no real dispatch can leak.
            patch.object(backend, "submit", return_value="queued") as mock_submit,
            patch(
                "eval_runner.services.execution_readiness.evaluate_execution_checks",
                return_value=[{"name": "Agent Endpoint", "status": "PASSED"}],
            ),
        ):
            res = client.post("/api/v1/evaluate", json={"path": "scen_evaluate_id"})
            assert res.status_code == 200
            assert res.get_json()["status"] == "started"
            assert mock_submit.called
    finally:
        cat.scenarios = prev_scenarios


def test_scenarios_mutate_by_scenario_id(client, console_jail, valid_aes_scenario):
    """Verify /api/v1/mutate resolves scenario by ID and performs mutation."""
    from eval_runner.catalog import ScenarioCatalog

    cat = ScenarioCatalog.get_instance()
    scen_dir = console_jail["root"] / "scenarios"
    scen_dir.mkdir(parents=True, exist_ok=True)
    scen_file = scen_dir / "scen_mutate_id.json"
    scen_file.write_text('{"id": "scen_mutate_id", "title": "Original"}', encoding="utf-8")

    prev_scenarios = cat.scenarios
    cat.scenarios = [{"id": "scen_mutate_id", "path": "scenarios/scen_mutate_id.json"}]
    try:
        with patch(
            "eval_runner.mutations.mutator.mutate_scenario",
            return_value=valid_aes_scenario,
        ):
            res = client.post(
                "/api/v1/mutate", json={"scenario_id": "scen_mutate_id", "type": "typo"}
            )
            assert res.status_code == 200
            assert res.get_json()["mutated"] == valid_aes_scenario
    finally:
        cat.scenarios = prev_scenarios


def test_scenarios_mutate_by_id_not_found(client):
    """Verify /api/v1/mutate returns 404 when scenario ID is not in catalog."""
    res = client.post("/api/v1/mutate", json={"scenario_id": "nonexistent_mutate_id"})
    assert res.status_code == 404
    assert "not found" in res.get_json()["error"]


def test_scenarios_list_available_mutations_route(client):
    """Verify GET /api/v1/mutations returns dynamic master catalog with metadata."""
    res = client.get("/api/v1/mutations")
    assert res.status_code == 200
    data = res.get_json()
    assert data["status"] == "success"
    assert data["total"] >= 30
    assert len(data["mutations"]) >= 30

    item = data["mutations"][0]
    assert "id" in item
    assert "label" in item
    assert "vector" in item
    assert "operation" in item
    assert "tier" in item
    assert "source" in item
    assert "description" in item
    assert "target_field" in item
    assert "regulatory_frameworks" in item
    assert item["deterministic"] is True

    # Test with org_id query parameter
    res_tenant = client.get("/api/v1/mutations?org_id=tenant_test_xyz")
    assert res_tenant.status_code == 200
    data_tenant = res_tenant.get_json()
    assert data_tenant["status"] == "success"
    assert len(data_tenant["mutations"]) >= 30

    # Test with g.current_org_id injected in request
    from flask import g

    with client.application.test_request_context("/api/v1/mutations"):
        g.current_org_id = "tenant_g_org"
        from eval_runner.console.routes.scenarios import list_available_mutations

        res_g = list_available_mutations()
        assert res_g.json["status"] == "success"
        assert len(res_g.json["mutations"]) >= 30


def test_scenarios_mutate_seed_and_invalid_type_handling(client, console_jail, valid_aes_scenario):
    """Verify /api/v1/mutate handles deterministic seed propagation and graceful fallback."""
    from eval_runner.catalog import ScenarioCatalog

    cat = ScenarioCatalog.get_instance()
    scen_dir = console_jail["root"] / "scenarios"
    scen_dir.mkdir(parents=True, exist_ok=True)
    scen_file = scen_dir / "scen_seed_test.json"
    scen_file.write_text(
        json.dumps(valid_aes_scenario),
        encoding="utf-8",
    )

    prev_scenarios = cat.scenarios
    cat.scenarios = [{"id": "scen_seed_test", "path": "scenarios/scen_seed_test.json"}]
    try:
        # Valid integer seed
        res = client.post(
            "/api/v1/mutate",
            json={"scenario_id": "scen_seed_test", "type": "typo", "seed": 999},
        )
        assert res.status_code == 200
        data = res.get_json()
        assert data["status"] == "success"
        assert data["mutated"]["metadata"]["mutation_seed"] == 999

        # Non-integer seeds fail instead of silently choosing another seed
        res_non_int = client.post(
            "/api/v1/mutate",
            json={"scenario_id": "scen_seed_test", "type": "typo", "seed": "not_an_int"},
        )
        assert res_non_int.status_code == 400
        assert res_non_int.get_json()["error"] == "invalid_seed"
    finally:
        cat.scenarios = prev_scenarios


# ---------------------------------------------------------------------------
# 5. Deep AES Schema & Semantic Invariant Validation Tests
# ---------------------------------------------------------------------------


def test_validate_scenario_structure_branches():
    from eval_runner.console.routes.scenarios import validate_scenario_structure

    # 1. Non-dict root
    valid, errs = validate_scenario_structure("not_a_dict")  # type: ignore
    assert not valid
    assert "must be a JSON object" in errs[0]

    # 2. Missing metadata.id
    valid, errs = validate_scenario_structure({"metadata": {}})
    assert not valid
    assert any("metadata.id" in e for e in errs)

    # 3. Empty or non-list nodes
    valid, errs = validate_scenario_structure(
        {"metadata": {"id": "test_s"}, "workflow": {"nodes": []}}
    )
    assert not valid
    assert any("at least one task node" in e for e in errs)

    # 4. Non-dict node, missing node id, duplicate node id
    valid, errs = validate_scenario_structure(
        {
            "metadata": {"id": "test_s"},
            "workflow": {
                "nodes": [
                    "not_a_dict",
                    {"prompt": "do task"},
                    {"id": "node1", "task_description": "task 1"},
                    {"id": "node1", "task_description": "task 1 dup"},
                    {"id": "node2"},  # Missing prompt
                    {"id": "node3", "prompt": "p3", "required_tools": "not_a_list"},
                ]
            },
        }
    )
    assert not valid
    assert any("Node at index 0 must be an object" in e for e in errs)
    assert any("missing required string 'id'" in e for e in errs)
    assert any("Duplicate node id 'node1'" in e for e in errs)
    assert any("missing 'task_description' or prompt" in e for e in errs)
    assert any("required_tools must be a list" in e for e in errs)

    # 5. Edge validation: non-dict edge, unknown source/target
    valid, errs = validate_scenario_structure(
        {
            "metadata": {"id": "test_s"},
            "workflow": {
                "nodes": [
                    {"id": "n1", "prompt": "p1"},
                    {"id": "n2", "prompt": "p2"},
                ],
                "edges": [
                    "not_a_dict",
                    {"source": "unknown_src", "target": "n2"},
                    {"source": "n1", "target": "unknown_tgt"},
                ],
            },
        }
    )
    assert not valid
    assert any("Edge at index 0 must be an object" in e for e in errs)
    assert any("unknown source node" in e for e in errs)
    assert any("unknown target node" in e for e in errs)

    # 6. Cycle detection (A -> B -> A)
    valid, errs = validate_scenario_structure(
        {
            "metadata": {"id": "cyclic_scenario"},
            "workflow": {
                "nodes": [
                    {"id": "nodeA", "prompt": "A"},
                    {"id": "nodeB", "prompt": "B"},
                ],
                "edges": [
                    {"source": "nodeA", "target": "nodeB"},
                    {"source": "nodeB", "target": "nodeA"},
                ],
            },
        }
    )
    assert not valid
    assert any("contains a cycle" in e for e in errs)

    # 7. Non-list evaluation.assertions
    valid, errs = validate_scenario_structure(
        {
            "metadata": {"id": "test_eval"},
            "workflow": {"nodes": [{"id": "n1", "prompt": "p1"}]},
            "evaluation": {"assertions": "not_a_list"},
        }
    )
    assert not valid
    assert any("evaluation.assertions' must be a list" in e for e in errs)

    # 8. Fully Valid Complex DAG
    valid, errs = validate_scenario_structure(
        {
            "metadata": {"id": "valid_dag"},
            "workflow": {
                "nodes": [
                    {
                        "id": "start",
                        "prompt": "Start task",
                        "required_tools": ["t1"],
                        "expected_outcome": [
                            {"target": "message", "expected": "ok", "mode": "regex"}
                        ],
                    },
                    {
                        "id": "branch1",
                        "task_description": "Branch 1",
                        "expected_outcome": [
                            {"target": "message", "expected": "ok", "mode": "regex"}
                        ],
                    },
                    {
                        "id": "branch2",
                        "prompt": "Branch 2",
                        "expected_outcome": [
                            {"target": "message", "expected": "ok", "mode": "regex"}
                        ],
                    },
                    {
                        "id": "end",
                        "task_description": "End task",
                        "expected_outcome": [
                            {"target": "message", "expected": "ok", "mode": "regex"}
                        ],
                    },
                ],
                "edges": [
                    {"source": "start", "target": "branch1"},
                    {"source": "start", "target": "branch2"},
                    {"source": "branch1", "target": "end"},
                    {"source": "branch2", "target": "end"},
                ],
            },
            "evaluation": {"assertions": [{"name": "assert_success", "type": "exact_match"}]},
        }
    )
    assert valid
    assert len(errs) == 0


def test_check_execution_readiness_branches(client, console_jail, monkeypatch):
    """Verify readiness probes with configured signer key and custom protocols."""
    from eval_runner import config

    # With configured persistent SIGNING_KEY
    monkeypatch.setattr(config, "SIGNING_KEY", "ed25519_sk_0123456789abcdef", raising=False)

    scen_data = {
        "metadata": {"id": "scen_ready_check", "status": "Ready"},
        "workflow": {
            "nodes": [
                {
                    "id": "n1",
                    "prompt": "task 1",
                    "expected_outcome": [{"target": "message", "expected": "ok", "mode": "regex"}],
                }
            ]
        },
    }
    scen_path = console_jail["root"] / "scenarios" / "scen_ready_check.json"
    scen_path.parent.mkdir(parents=True, exist_ok=True)
    scen_path.write_text(json.dumps(scen_data), encoding="utf-8")

    res = client.post(
        "/api/scenarios/readiness",
        json={
            "scenario_id": "scen_ready_check",
            "scenario_data": scen_data,
            "agent_config": {"protocol": "custom_agent_protocol", "endpoint": "http://custom:9999"},
        },
    )
    assert res.status_code == 200
    data = res.get_json()
    assert data["ready"] is True
    checks = {c["name"]: c for c in data["checks"]}

    # Verify persistent SIGNED sealer
    assert checks["Cryptographic Sealer"]["status"] == "PASSED"
    assert checks["Cryptographic Sealer"]["signer_type"] == "SIGNED"

    # Verify custom protocol warning: configured but not proven reachable
    # (preflight tiers: CONFIGURED < REACHABLE < EXECUTABLE < VERIFIABLE)
    agent_check = checks["Agent Endpoint"]
    assert agent_check["status"] == "WARNING"
    assert agent_check["tier"] == "CONFIGURED"
    assert "custom_agent_protocol" in agent_check["message"]


def test_check_execution_readiness_openapi_success(client, console_jail, monkeypatch):
    """Verify openapi protocol probes origin /health and passes readiness."""

    from eval_runner import config

    monkeypatch.setattr(config, "SIGNING_KEY", "ed25519_sk_0123456789abcdef", raising=False)

    scen_data = {
        "metadata": {"id": "scen_openapi_ready", "status": "Ready"},
        "workflow": {
            "nodes": [
                {
                    "id": "n1",
                    "prompt": "task 1",
                    "expected_outcome": [{"target": "message", "expected": "ok", "mode": "regex"}],
                }
            ]
        },
    }
    scen_path = console_jail["root"] / "scenarios" / "scen_openapi_ready.json"
    scen_path.parent.mkdir(parents=True, exist_ok=True)
    scen_path.write_text(json.dumps(scen_data), encoding="utf-8")

    class MockResp:
        def __init__(self, status=200):
            self.status = status

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    probed_urls = []

    def mock_urlopen(req, timeout=3):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        probed_urls.append(url)
        return MockResp(200)

    monkeypatch.setenv("AGENTV_AGENT_PROBE_ALLOWED_HOSTS", "tester")
    monkeypatch.setattr(
        "eval_runner.services.execution_readiness._open_readiness_probe", mock_urlopen
    )

    res = client.post(
        "/api/scenarios/readiness",
        json={
            "scenario_id": "scen_openapi_ready",
            "scenario_data": scen_data,
            "agent_config": {"protocol": "openapi", "endpoint": "http://tester:8000/execute_task"},
        },
    )
    assert res.status_code == 200
    data = res.get_json()
    assert data["ready"] is True
    assert "http://tester:8000/health" in probed_urls

    checks = {c["name"]: c for c in data["checks"]}
    agent_check = checks["Agent Endpoint"]
    assert agent_check["status"] == "PASSED"
    assert agent_check["tier"] == "HEALTHY"


def test_check_execution_readiness_openapi_negative_health_fails_closed(
    client, console_jail, monkeypatch
):
    """Verify negative health (HTTP 500/503) fails closed and blocks readiness."""
    import urllib.error
    import urllib.request

    scen_data = {
        "metadata": {"id": "scen_openapi_fail", "status": "Ready"},
        "workflow": {"nodes": [{"id": "n1", "prompt": "task 1"}]},
    }

    def mock_urlopen_fail(req, timeout=3):
        raise urllib.error.HTTPError(
            url="http://tester:8000/health",
            code=503,
            msg="Service Unavailable",
            hdrs={},
            fp=None,
        )

    monkeypatch.setenv("AGENTV_AGENT_PROBE_ALLOWED_HOSTS", "tester")
    monkeypatch.setattr(
        "eval_runner.services.execution_readiness._open_readiness_probe", mock_urlopen_fail
    )

    res = client.post(
        "/api/scenarios/readiness",
        json={
            "scenario_id": "scen_openapi_fail",
            "scenario_data": scen_data,
            "agent_config": {"protocol": "openapi", "endpoint": "http://tester:8000/execute_task"},
        },
    )
    assert res.status_code == 200
    data = res.get_json()
    assert data["ready"] is False
    assert data["readiness_state"] == "BLOCKED"

    checks = {c["name"]: c for c in data["checks"]}
    agent_check = checks["Agent Endpoint"]
    assert agent_check["status"] == "FAILED"
    assert "HTTP 503" in agent_check["message"]


def test_check_execution_readiness_declared_health_endpoint(client, console_jail, monkeypatch):
    """
    Verify explicit health_endpoint configuration takes precedence
    over default origin /health.
    """

    scen_data = {
        "metadata": {"id": "scen_declared_health", "status": "Ready"},
        "workflow": {"nodes": [{"id": "n1", "prompt": "task 1"}]},
    }

    class MockResp:
        def __init__(self, status=200):
            self.status = status

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    probed_urls = []

    def mock_urlopen(req, timeout=3):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        probed_urls.append(url)
        return MockResp(200)

    monkeypatch.setenv("AGENTV_AGENT_PROBE_ALLOWED_HOSTS", "tester")
    monkeypatch.setattr(
        "eval_runner.services.execution_readiness._open_readiness_probe", mock_urlopen
    )

    res = client.post(
        "/api/scenarios/readiness",
        json={
            "scenario_id": "scen_declared_health",
            "scenario_data": scen_data,
            "agent_config": {
                "protocol": "openapi",
                "endpoint": "http://tester:8000/execute_task",
                "health_endpoint": "/custom/probe",
            },
        },
    )
    assert res.status_code == 200
    assert "http://tester:8000/custom/probe" in probed_urls


def test_check_execution_readiness_fallback_to_endpoint_head_405(client, console_jail, monkeypatch):
    """
    Verify when /health returns 404, probing endpoint returns 405
    (HEAD on POST) passes as REACHABLE.
    """
    import urllib.error
    import urllib.request

    scen_data = {
        "metadata": {"id": "scen_fallback_405", "status": "Ready"},
        "workflow": {"nodes": [{"id": "n1", "prompt": "task 1"}]},
    }

    probed_urls = []

    def mock_urlopen_fallback(req, timeout=3):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        probed_urls.append(url)
        if "/health" in url:
            raise urllib.error.HTTPError(url=url, code=404, msg="Not Found", hdrs={}, fp=None)
        raise urllib.error.HTTPError(url=url, code=405, msg="Method Not Allowed", hdrs={}, fp=None)

    monkeypatch.setenv("AGENTV_AGENT_PROBE_ALLOWED_HOSTS", "tester")
    monkeypatch.setattr(
        "eval_runner.services.execution_readiness._open_readiness_probe", mock_urlopen_fallback
    )

    res = client.post(
        "/api/scenarios/readiness",
        json={
            "scenario_id": "scen_fallback_405",
            "scenario_data": scen_data,
            "agent_config": {
                "protocol": "openapi",
                "endpoint": "http://tester:8000/execute_task",
            },
        },
    )
    assert res.status_code == 200
    data = res.get_json()
    checks = {c["name"]: c for c in data["checks"]}
    agent_check = checks["Agent Endpoint"]
    assert agent_check["status"] == "PASSED"
    assert agent_check["tier"] == "REACHABLE"
    assert "http://tester:8000/execute_task" in probed_urls


def test_debugger_state_path_traversal_and_auth_hardening(client, console_jail, monkeypatch):
    """Test debugger_state endpoint path traversal rejection, auth headers, and file loading."""
    from eval_runner.session import SessionManager

    # Set auth bypass for functional route tests
    monkeypatch.setenv("AGENTV_TEST_AUTH_BYPASS", "1")

    # 1. Global path traversal filter (contains '..')
    res_traversal = client.get("/api/debugger/state?run_id=../../etc/passwd")
    assert res_traversal.status_code == 403
    assert "Unauthorized Path Traversal Attempt Detected" in res_traversal.get_json()["error"]

    # 2. Invalid run_id regex (contains non-alphanumeric chars without '..')
    res_bad_regex = client.get("/api/debugger/state?run_id=invalid*id#test")
    assert res_bad_regex.status_code == 400
    assert "Invalid run_id format" in res_bad_regex.get_json()["error"]

    # 3. Non-existent run_id
    res_not_found = client.get("/api/debugger/state?run_id=valid-id-not-found")
    assert res_not_found.status_code == 404

    # 3. Direct physical run.jsonl load
    valid_run_dir = console_jail["runs"] / "valid-test-run"
    valid_run_dir.mkdir(parents=True, exist_ok=True)
    trace_file = valid_run_dir / "run.jsonl"
    trace_file.write_text(json.dumps({"event": "run_start", "_seq": 1}) + "\n", encoding="utf-8")

    res_ok = client.get("/api/debugger/state?run_id=valid-test-run")
    assert res_ok.status_code == 200
    assert res_ok.get_json()["data"] is not None

    # 4. Fallback direct <run_id>.jsonl load
    flat_trace = console_jail["runs"] / "flat-test-run.jsonl"
    flat_trace.write_text(json.dumps({"event": "run_start", "_seq": 1}) + "\n", encoding="utf-8")

    res_flat = client.get("/api/debugger/state?run_id=flat-test-run")
    assert res_flat.status_code == 200
    assert res_flat.get_json()["data"] is not None

    # 5. Auth verification without bypass
    monkeypatch.delenv("AGENTV_TEST_AUTH_BYPASS", raising=False)
    res_unauth_get = client.get("/api/debugger/state")
    assert res_unauth_get.status_code == 401

    res_unauth_post = client.post("/api/debugger/state", json={"event": "debug"})
    assert res_unauth_post.status_code == 401

    # Authenticated via mock provider with permissions
    mock_provider = MagicMock()
    mock_provider.verify_token.return_value = {
        "id": "user1",
        "role": "System Admin",
        "permissions": ["debugger:event", "debugger:read"],
    }
    mock_provider.has_permission.return_value = True

    mock_provider.authenticate.return_value = {
        "id": "key_user",
        "role": "Service Principal",
        "permissions": ["debugger:event", "debugger:read"],
    }

    with patch("eval_runner.console.auth_manager.get_auth_provider", return_value=mock_provider):
        res_auth_get = client.get(
            "/api/debugger/state",
            headers={"Authorization": "Bearer valid-token"},
        )
        assert res_auth_get.status_code == 200

        res_auth_post = client.post(
            "/api/debugger/state",
            json={"event": "debug_ok"},
            headers={"Authorization": "Bearer valid-token"},
        )
        assert res_auth_post.status_code == 200

        # Also test API key authentication via X-AES-API-KEY header
        res_key_get = client.get(
            "/api/debugger/state",
            headers={"X-AES-API-KEY": "valid-api-key"},
        )
        assert res_key_get.status_code == 200

        res_key_post = client.post(
            "/api/debugger/state",
            json={"event": "debug_api_key_ok"},
            headers={"X-AES-API-KEY": "valid-api-key"},
        )
        assert res_key_post.status_code == 200

    # Authenticated user lacking permissions returns 403
    mock_noperm_provider = MagicMock()
    mock_noperm_provider.verify_token.return_value = {
        "id": "user_noperm",
        "role": "Viewer",
        "permissions": ["identity:read"],
    }
    mock_noperm_provider.has_permission.return_value = False

    with patch(
        "eval_runner.console.auth_manager.get_auth_provider", return_value=mock_noperm_provider
    ):
        res_noperm_get = client.get(
            "/api/debugger/state",
            headers={"Authorization": "Bearer valid-token"},
        )
        assert res_noperm_get.status_code == 403

        res_noperm_post = client.post(
            "/api/debugger/state",
            json={"event": "debug_noperm"},
            headers={"Authorization": "Bearer valid-token"},
        )
        assert res_noperm_post.status_code == 403

    # 6. SessionManager.fork() state propagation verification
    scenario = {"metadata": {"id": "fork_test"}, "workflow": {"nodes": [{"id": "n1"}]}}
    session = SessionManager("test-fork-run", scenario, log_root=console_jail["runs"])
    history = [{"role": "user", "content": "hello"}]
    sandbox_state = {"vars": {"counter": 42}}

    forked = session.fork(history=history, sandbox_state=sandbox_state)
    assert forked.scenario["_fork_depth"] == 1
    assert forked.metadata == session.metadata
    assert forked.turn_state_manager.history == history
    assert forked.resumption_checkpoint == sandbox_state
