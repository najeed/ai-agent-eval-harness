import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from flask import Flask

from eval_runner import config
from eval_runner.console.routes.system import DebuggerStateStore, system_bp
from eval_runner.utils import rmtree_resilient


@pytest.fixture(scope="module")
def console_jail(request):
    worker_id = getattr(request.config, "workerinput", {}).get("workerid", "master")
    tmp_root = Path(tempfile.gettempdir()) / f"aes_console_sys_jail_extra_{worker_id}"
    root = tmp_root / "root"
    runs = root / "runs"
    docs = root / "docs-old"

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

    app = Flask(__name__)
    app.secret_key = "test-secret"
    app.register_blueprint(system_bp, url_prefix="/api")
    app.register_blueprint(scenario_bp, url_prefix="/api")

    monkeypatch.setattr(config, "PROJECT_ROOT", console_jail["root"])
    monkeypatch.setattr(config, "RUN_LOG_DIR", console_jail["runs"])

    with patch("eval_runner.console.auth_manager.require_permission", lambda _: lambda f: f):
        yield app.test_client()


@pytest.fixture(autouse=True)
def clean_state():
    DebuggerStateStore.reset()


# ---------------------------------------------------------------------------
# Missing-branch coverage additions for system.py
# ---------------------------------------------------------------------------


def test_system_route_cleanup_runs_plugin_without_method(client, console_jail):
    """Cover line 290->288 false branch: plugin with no on_cleanup_runs attribute."""
    from eval_runner.plugins import manager

    class NoCleanupPlugin:
        pass

    plugin = NoCleanupPlugin()
    manager.plugins.append(plugin)
    try:
        res = client.post("/api/cleanup-runs")
        assert res.status_code == 200
    finally:
        manager.plugins.remove(plugin)


def test_canonicalize_nav_registry_exhaustive_branches():
    from eval_runner.console.routes.system import canonicalize_nav_registry

    # Non-list input returns input directly
    assert canonicalize_nav_registry(None) is None
    assert canonicalize_nav_registry("invalid") == "invalid"

    # Non-dict items in inventory view vs normal view
    non_dict_items = ["string_nav_entry", 123]
    assert canonicalize_nav_registry(non_dict_items, inventory_view=True) == []
    assert canonicalize_nav_registry(non_dict_items, inventory_view=False) == non_dict_items

    # Non-extension items in inventory view vs core view
    core_items = [{"title": "Dashboard", "path": "/dashboard"}]
    assert canonicalize_nav_registry(core_items, inventory_view=True) == []
    res_core = canonicalize_nav_registry(core_items, inventory_view=False)
    assert len(res_core) == 1
    assert res_core[0]["title"] == "Dashboard"

    # Multiple remote versions for capability
    multi_version = [
        {
            "capabilityId": "cap-multi",
            "extensionId": "ext-1",
            "remoteEntry": "url-v1",
            "version": "1.0.0",
        },
        {
            "capabilityId": "cap-multi",
            "extensionId": "ext-1",
            "remoteEntry": "url-v2",
            "version": "2.0.0",
        },
    ]
    res_multi = canonicalize_nav_registry(multi_version, inventory_view=True)
    assert len(res_multi) == 2

    # Related registration IDs and de-duplication
    related_ids_items = [
        {
            "capabilityId": "cap-rel",
            "extensionId": "ext-rel",
            "remoteEntry": "url-rel",
            "id": "reg-1",
            "relatedRegistrationIds": ["reg-2", "reg-3", "reg-1"],
        }
    ]
    res_rel = canonicalize_nav_registry(related_ids_items, inventory_view=True)
    assert "reg-1" in res_rel[0]["relatedRegistrationIds"]
    assert "reg-2" in res_rel[0]["relatedRegistrationIds"]

    # Items without IDs or relatedRegistrationIds
    no_ids_items = [
        {"capabilityId": "cap-no-id", "extensionId": "ext-no-id", "remoteEntry": "url-no-id"}
    ]
    res_no_id = canonicalize_nav_registry(no_ids_items, inventory_view=True)
    assert "relatedRegistrationIds" not in res_no_id[0]

    # Item with neither title nor name
    no_title_name = [
        {
            "capabilityId": "cap-fallback",
            "extensionId": "ext-fallback",
            "remoteEntry": "url-fallback",
        }
    ]
    res_fallback = canonicalize_nav_registry(no_title_name, inventory_view=True)
    assert res_fallback[0]["title"] == "cap-fallback"

    # Item with both title and name
    both_title_name = [
        {
            "capabilityId": "cap-both",
            "extensionId": "ext-both",
            "remoteEntry": "url-both",
            "title": "Existing Title",
            "name": "Existing Name",
        }
    ]
    res_both = canonicalize_nav_registry(both_title_name, inventory_view=True)
    assert res_both[0]["title"] == "Existing Title"
    assert res_both[0]["name"] == "Existing Name"


def test_runtime_health_exhaustive_states(client):
    from types import SimpleNamespace

    from eval_runner.console.routes.system import _runtime_health

    app = client.application

    # Outside application context (handles RuntimeError at current_app)
    outside_ctx_health = _runtime_health()
    assert outside_ctx_health["status"] in ("HEALTHY", "DEGRADED", "UNREACHABLE")

    with app.app_context():
        # Signing state FAILED without error message
        mock_failed_signing = SimpleNamespace(
            is_verifiable=False,
            signer_type="FAILED",
            error_message=None,
        )
        with patch(
            "eval_runner.signing_readiness.check_signing_readiness",
            return_value=mock_failed_signing,
        ):
            health_failed = _runtime_health()
            assert health_failed["status"] == "UNREACHABLE"
            assert health_failed["dependencies"]["signing"] == "FAILED"

        # Signing state DEGRADED with error message
        mock_degraded_signing = SimpleNamespace(
            is_verifiable=False,
            signer_type="EPHEMERAL",
            error_message="Ephemeral signing key active",
        )
        with patch(
            "eval_runner.signing_readiness.check_signing_readiness",
            return_value=mock_degraded_signing,
        ):
            health_degraded = _runtime_health()
            assert health_degraded["status"] == "DEGRADED"
            assert health_degraded["dependencies"]["signing"] == "DEGRADED"
            assert any("Ephemeral signing key active" in d for d in health_degraded["details"])

        # Signing state DEGRADED without error message
        mock_deg_no_err = SimpleNamespace(
            is_verifiable=False,
            signer_type="EPHEMERAL",
            error_message=None,
        )
        with patch(
            "eval_runner.signing_readiness.check_signing_readiness", return_value=mock_deg_no_err
        ):
            health_deg_no_err = _runtime_health()
            assert health_deg_no_err["status"] == "DEGRADED"
            assert health_deg_no_err["dependencies"]["signing"] == "DEGRADED"

        # Plugin registration errors present in app config
        app.config["PLUGIN_REGISTRATION_ERRORS"] = [
            {"plugin": "faulty_extension", "error": "Import crashed"}
        ]
        try:
            health_plugins = _runtime_health()
            assert health_plugins["dependencies"]["plugins"] == "FAILED"
            assert any("faulty_extension" in d for d in health_plugins["details"])
        finally:
            app.config.pop("PLUGIN_REGISTRATION_ERRORS", None)


def test_system_debugger_state_auth_headers_and_path_safety(client, console_jail, monkeypatch):
    from unittest.mock import MagicMock

    # Auth bypass disabled to exercise header checks
    monkeypatch.setenv("AGENTV_TEST_AUTH_BYPASS", "0")

    # Client without session user
    with client.session_transaction() as sess:
        sess.pop("user", None)

    # Missing credentials returns 401
    res_unauth = client.get("/api/debugger/state")
    assert res_unauth.status_code == 401

    # Bearer token auth in Authorization header
    with patch("eval_runner.console.auth_manager.get_auth_provider") as mock_get_provider:
        mock_provider = MagicMock()
        mock_get_provider.return_value = mock_provider
        mock_provider.verify_token.return_value = {"id": "token-user", "permissions": ["*"]}
        mock_provider.has_permission.return_value = True

        res_bearer = client.get(
            "/api/debugger/state",
            headers={"Authorization": "Bearer valid-auth-token"},
        )
        assert res_bearer.status_code == 200
        mock_provider.verify_token.assert_called_with("valid-auth-token")

        # API Key in X-AES-API-KEY header
        mock_provider.authenticate.return_value = {"id": "key-user", "permissions": ["*"]}
        res_key = client.get(
            "/api/debugger/state",
            headers={"X-AES-API-KEY": "valid-aes-key"},
        )
        assert res_key.status_code == 200
        mock_provider.authenticate.assert_called_with("valid-aes-key")

    # Path traversal detection in trace loading
    with client.session_transaction() as sess:
        sess["user"] = {"id": "test-admin", "name": "Admin", "permissions": ["*"]}

    run_id = "traversal_run_test"
    run_dir = console_jail["runs"] / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.jsonl").write_text("{}\n", encoding="utf-8")

    with patch("eval_runner.utils.is_path_safe", return_value=False):
        res_traversal = client.get(f"/api/debugger/state?run_id={run_id}")
        assert res_traversal.status_code == 400
        assert "Path traversal detected" in res_traversal.get_json()["error"]


def test_system_ollama_status_error_and_status_branches(client):
    from unittest.mock import MagicMock

    # Ollama status non-200 response
    mock_resp_500 = MagicMock()
    mock_resp_500.status = 500
    mock_resp_500.__enter__.return_value = mock_resp_500
    with patch("urllib.request.urlopen", return_value=mock_resp_500):
        res_500 = client.get("/api/system/ollama-status")
        assert res_500.status_code == 200
        assert res_500.get_json()["available"] is False

    # Ollama status 200 with JSON decode exception
    mock_resp_bad_json = MagicMock()
    mock_resp_bad_json.status = 200
    mock_resp_bad_json.read.return_value = b"invalid json content"
    mock_resp_bad_json.__enter__.return_value = mock_resp_bad_json
    with patch("urllib.request.urlopen", return_value=mock_resp_bad_json):
        res_bad_json = client.get("/api/system/ollama-status")
        assert res_bad_json.status_code == 200
        assert res_bad_json.get_json()["available"] is True
        assert res_bad_json.get_json()["models"] == []


@pytest.mark.parametrize("demo_enabled,debug", [(False, False), (True, False), (False, True)])
def test_production_debugger_uses_provider_evidence(client, monkeypatch, demo_enabled, debug):
    from eval_runner.console.routes import system

    monkeypatch.setattr(config, "ENABLE_DEMO", demo_enabled)
    monkeypatch.setitem(client.application.config, "DEBUG", debug)
    provider_events = [{"event": "run_end", "data": {"status": "PROVIDER_RESULT"}}]
    with (
        patch.object(system, "get_run_store") as get_store,
        patch("eval_runner.console.demo_traces.get_demo_trace") as demo,
    ):
        get_store.return_value.get_events.return_value = provider_events
        response = client.get("/api/debugger/state?run_id=run-loan-demo-hydrate")
    assert response.status_code == 200
    assert response.get_json()["data"]["summary"]["message"] == (
        "Evaluation complete. Status: PROVIDER_RESULT"
    )
    demo.assert_not_called()
