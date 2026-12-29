from unittest.mock import MagicMock, patch

import pytest
import requests
from flask import Flask

from eval_runner import config
from eval_runner.console.routes import runs as rs_runs, scenarios as rs_scen, system as rs_sys

pytestmark = pytest.mark.trust_root("empty")


@pytest.fixture
def app():
    app = Flask(__name__)
    app.secret_key = "test-secret"
    # Essential registration for industrial coverage
    app.register_blueprint(rs_scen.scenario_bp)
    app.register_blueprint(rs_sys.system_bp)
    app.register_blueprint(rs_runs.run_bp)

    @app.before_request
    def mock_session():
        from flask import session

        session["user"] = {
            "permissions": [
                "scenarios:read",
                "scenarios:write",
                "eval:trigger",
                "docs:read",
                "runs:read",
                "demo:execute",
            ],
            "id": "root",
            "name": "Admin",
        }

    return app


@pytest.fixture
def client(app):
    return app.test_client()


def test_routes_scenarios_industrial_resilience(client, tmp_path, monkeypatch):
    """Verifies that scenario evaluation routes handle physical exists checks correctly."""
    import json

    base = tmp_path.resolve()
    monkeypatch.setattr(config, "PROJECT_ROOT", base)
    monkeypatch.setattr(rs_scen.ScenarioCatalog, "_instance", None)
    scen_dir = base / "scenarios"
    scen_dir.mkdir(parents=True, exist_ok=True)
    scen_payload = {
        "aes_version": 1.4,
        "id": "s1",
        "title": "g",
        "workflow": {
            "nodes": [
                {
                    "id": "n1",
                    "task_description": "Run",
                    "success_criteria": [{"metric": "accuracy", "threshold": 1.0}],
                }
            ],
            "edges": [],
        },
        "evaluation": {},
        "metadata": {"id": "s1", "name": "g", "compliance_level": "Standard"},
    }
    (scen_dir / "s1.json").write_text(json.dumps(scen_payload), encoding="utf-8")

    with patch.object(rs_scen, "get_catalog") as mock_get_cat:
        mock_cat = MagicMock()
        mock_get_cat.return_value = mock_cat
        mock_cat.get_absolute_path.return_value = scen_dir / "s1.json"

        with patch.object(
            rs_scen.loader,
            "load_scenario_file",
            return_value={
                "aes_version": 1.4,
                "id": "s1",
                "title": "g",
                "workflow": {
                    "nodes": [
                        {
                            "id": "n1",
                            "task_description": "Run",
                            "success_criteria": [{"metric": "accuracy", "threshold": 1.0}],
                        }
                    ],
                    "edges": [],
                },
                "evaluation": {},
                "metadata": {"id": "s1", "name": "g", "compliance_level": "Standard"},
            },
        ):
            with (
                patch(
                    "eval_runner.reference.inprocess_backend.InProcessExecutionBackend.submit",
                    return_value="run-resilience",
                ),
                patch(
                    "eval_runner.services.execution_readiness.evaluate_execution_checks",
                    return_value=[{"name": "Agent Endpoint", "status": "PASSED"}],
                ),
            ):
                resp = client.post(
                    "/v1/evaluate",
                    json={"path": "scenarios/s1.json"},
                )
                assert resp.status_code == 200, resp.get_json()


def test_routes_system_docs_resolution(client, tmp_path, monkeypatch):
    """Verifies that documentation resolution logic is robust to explicit path structures."""
    base = tmp_path.resolve()
    monkeypatch.setattr(config, "PROJECT_ROOT", base)
    (base / "docs-v1-deprecated-reference").mkdir()
    (base / "docs-v1-deprecated-reference" / "g.md").write_text("# Doc")

    assert client.get("/docs").status_code == 200
    assert client.get("/info").status_code == 200


def test_console_repro_routing_execution_boost():
    """Test the execution of repro_routing script by mocking requests, including GET paths."""
    import sys
    from unittest.mock import MagicMock, patch

    mock_resp = MagicMock()
    mock_resp.status_code = 200

    # Clean up sys.modules to ensure a fresh import runs the module body
    sys.modules.pop("eval_runner.console.repro_routing", None)

    # We dynamically append a GET endpoint during the POST call to mutate the loop
    def post_side_effect(*args, **kwargs):
        m = sys.modules.get("eval_runner.console.repro_routing")
        if m and hasattr(m, "endpoints"):
            # Prevent infinite recursion by checking if already appended
            if not any(e[1] == "GET" for e in m.endpoints):
                m.endpoints.append(("/api/ping", "GET"))
        return mock_resp

    with (
        patch("requests.post", side_effect=post_side_effect) as mock_post,
        patch("requests.get", return_value=mock_resp) as mock_get,
        patch("builtins.print") as mock_print,
    ):
        import eval_runner.console.repro_routing  # noqa: F401

        # Verify calls were made
        assert mock_post.call_count > 0
        assert mock_get.call_count > 0
        # Check print was called
        mock_print.assert_any_call("--- Routing Test ---")


def test_console_repro_routing_error_handling_boost():
    """Test error handling in repro_routing script when requests fail."""
    import sys
    from unittest.mock import patch

    # Clean up sys.modules to ensure a fresh import runs the module body
    sys.modules.pop("eval_runner.console.repro_routing", None)

    with (
        patch("requests.post", side_effect=requests.ConnectionError("Connection refused")),
        patch("requests.get", side_effect=requests.ConnectionError("Connection refused")),
        patch("builtins.print") as mock_print,
    ):
        import eval_runner.console.repro_routing  # noqa: F401

        # Verify print logs the exception error
        mock_print.assert_any_call("POST /api/v1/certify -> Error: Connection refused")
