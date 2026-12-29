"""Focused unit tests for eval_runner.console.routes.scenarios edge branches."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from flask import Flask, g
from werkzeug.exceptions import Forbidden

from agentv_runtime.scope import ScopeToken
from eval_runner import config
from eval_runner.console.routes import scenarios as rs_scen


@pytest.fixture
def app():
    application = Flask("test_scenarios_routes_coverage")
    application.register_blueprint(rs_scen.scenario_bp)
    return application


@pytest.fixture
def client(app):
    return app.test_client()


def test_execution_scope_for_request_uses_g_runtime_scope(app, monkeypatch):
    monkeypatch.setattr(rs_scen, "active_runtime_context", lambda: None)
    with app.test_request_context():
        g.runtime_scope = ScopeToken.from_tags({"tenant_id": "t-g", "workspace_id": "w-g"})
        scope = rs_scen._execution_scope_for_request({})
        assert scope["tenant_id"] == "t-g"
        assert scope["workspace_id"] == "w-g"


def test_validation_readiness_save_and_evaluate_reject_non_dict_and_bad_profile(
    client, tmp_path, monkeypatch
):
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    scen_dir = tmp_path / "scenarios"
    scen_dir.mkdir(parents=True, exist_ok=True)
    scen_file = scen_dir / "sc1.json"
    scen_file.write_text(
        json.dumps(
            {
                "aes_version": 1.4,
                "metadata": {"id": "sc1", "name": "S1", "compliance_level": "Standard"},
                "workflow": {
                    "nodes": [
                        {
                            "id": "n1",
                            "task_description": "Do",
                            "success_criteria": [{"metric": "accuracy", "threshold": 1.0}],
                        }
                    ],
                    "edges": [],
                },
                "evaluation": {},
            }
        ),
        encoding="utf-8",
    )

    assert client.post("/scenarios/validate", json=["not-a-dict"]).status_code == 400
    assert (
        client.post(
            "/scenarios/validate", json={"scenario": {"id": "sc1"}, "profile": "bad"}
        ).status_code
        == 400
    )

    with patch("eval_runner.catalog.ScenarioCatalog.get_absolute_path", return_value=scen_file):
        assert client.post("/scenarios/sc1/validate", json=["not-a-dict"]).status_code == 400
        assert client.post("/scenarios/sc1/validate", json={"profile": "bad"}).status_code == 400

    assert client.post("/scenarios/readiness", json=["not-a-dict"]).status_code == 400
    assert client.post("/scenarios", json=["not-a-dict"]).status_code == 400
    assert (
        client.post(
            "/scenarios",
            json={
                "aes_version": 1.4,
                "metadata": {"id": "only_meta", "name": "M", "compliance_level": "Standard"},
                "workflow": {
                    "nodes": [
                        {
                            "id": "n1",
                            "task_description": "Do",
                            "success_criteria": [{"metric": "accuracy", "threshold": 1.0}],
                        }
                    ],
                    "edges": [],
                },
                "evaluation": {},
            },
        ).status_code
        == 200
    )
    assert (
        client.post("/scenarios", json={"id": "bad_meta", "metadata": "not-a-dict"}).status_code
        == 400
    )
    assert client.post("/v1/evaluate", json=["not-a-dict"]).status_code == 400


def test_readiness_and_evaluate_surface_resolve_request_value_error(client, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    scen_dir = tmp_path / "scenarios"
    scen_dir.mkdir(parents=True, exist_ok=True)
    scen_file = scen_dir / "sc1.json"
    scen_data = {
        "aes_version": 1.4,
        "metadata": {"id": "sc1", "name": "S1", "compliance_level": "Standard"},
        "workflow": {"nodes": [{"id": "n1", "task_description": "Do"}], "edges": []},
        "evaluation": {},
    }
    scen_file.write_text(json.dumps(scen_data), encoding="utf-8")

    with patch.object(rs_scen, "resolve_execution_request", side_effect=ValueError("bad req")):
        res_ready = client.post(
            "/scenarios/readiness",
            json={"scenario_id": "sc1", "scenario_data": scen_data},
        )
        assert res_ready.status_code == 400
        res_eval = client.post("/v1/evaluate", json={"path": "scenarios/sc1.json"})
        assert res_eval.status_code == 400


def test_transition_outside_project_and_persist_error(client, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    outside = tmp_path.parent / "outside_sc.json"
    outside.write_text(
        json.dumps({"metadata": {"id": "outside", "status": "Draft"}}), encoding="utf-8"
    )

    with patch("eval_runner.catalog.ScenarioCatalog.get_absolute_path", return_value=outside):
        res_out = client.post("/scenarios/outside/transition", json={"status": "Validated"})
        assert res_out.status_code == 400

    scen_dir = tmp_path / "scenarios"
    scen_dir.mkdir(parents=True, exist_ok=True)
    inside = scen_dir / "in_sc.json"
    inside.write_text(
        json.dumps(
            {
                "id": "in_sc",
                "metadata": {
                    "id": "in_sc",
                    "name": "In",
                    "status": "Draft",
                },
                "workflow": {
                    "nodes": [
                        {
                            "id": "n1",
                            "task_description": "Do",
                            "success_criteria": [{"metric": "accuracy", "threshold": 1.0}],
                        }
                    ],
                    "edges": [],
                },
            }
        ),
        encoding="utf-8",
    )
    with (
        patch("eval_runner.catalog.ScenarioCatalog.get_absolute_path", return_value=inside),
        patch.object(rs_scen, "write_scenario", side_effect=OSError("disk readonly")),
    ):
        res_err = client.post("/scenarios/in_sc/transition", json={"target_status": "Validated"})
        assert res_err.status_code == 500, res_err.get_json()

    with (
        patch("eval_runner.catalog.ScenarioCatalog.get_absolute_path", return_value=inside),
        patch.object(
            rs_scen,
            "write_scenario",
            side_effect=rs_scen.ScenarioRevisionConflict("h1", "h2"),
        ),
    ):
        assert (
            client.post(
                "/scenarios/in_sc/transition", json={"target_status": "Validated"}
            ).status_code
            == 409
        )

    # Fallback glob lookup via industries/**/scenarios/{id}.json (1081) and 404 when missing (1085)
    ind_dir = tmp_path / "industries" / "finance" / "scenarios"
    ind_dir.mkdir(parents=True, exist_ok=True)
    ind_file = ind_dir / "ind_sc.json"
    ind_file.write_text(inside.read_text(encoding="utf-8"), encoding="utf-8")
    with patch("eval_runner.catalog.ScenarioCatalog.get_absolute_path", return_value=None):
        res_ind = client.post("/scenarios/ind_sc/transition", json={"target_status": "Validated"})
        assert res_ind.status_code == 200
        assert (
            client.post(
                "/scenarios/missing_sc/transition", json={"target_status": "Validated"}
            ).status_code
            == 404
        )


def test_approved_roots_env_and_resolve_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setenv("AGENTV_APPROVED_SCENARIO_ROOTS", f"{tmp_path / 'extra'}{os.pathsep} ")
    orig_resolve = Path.resolve

    def fail_extra_resolve(self, strict=False):
        if self.name == "extra":
            raise OSError("bad root")
        return orig_resolve(self, strict=strict)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "resolve", fail_extra_resolve)
        roots = rs_scen._approved_scenario_roots(rs_scen.ScenarioCatalog.get_instance())
        assert isinstance(roots, list)

    cat = rs_scen.ScenarioCatalog.get_instance()
    with (
        patch.object(cat, "get_absolute_path", return_value=tmp_path / "bad.json"),
        monkeypatch.context() as mp,
    ):

        def fail_target_resolve(self, strict=False):
            if self.name == "bad.json":
                raise RuntimeError("symlink loop")
            return orig_resolve(self, strict=strict)

        mp.setattr(Path, "resolve", fail_target_resolve)
        with pytest.raises(PermissionError, match="Invalid scenario path"):
            rs_scen._resolve_approved_scenario_path("bad.json", cat)

    # Directory inside approved root -> FileNotFoundError (line 1236)
    subdir = tmp_path / "scenarios" / "subdir"
    subdir.mkdir(parents=True, exist_ok=True)
    with patch.object(cat, "get_absolute_path", return_value=subdir):
        with pytest.raises(FileNotFoundError, match="Scenario not found"):
            rs_scen._resolve_approved_scenario_path("scenarios/subdir", cat)


def test_evaluate_composer_http_exception_and_submit_value_error(
    app, client, tmp_path, monkeypatch
):
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    scen_dir = tmp_path / "scenarios"
    scen_dir.mkdir(parents=True, exist_ok=True)
    scen_file = scen_dir / "sc1.json"
    scen_file.write_text(
        json.dumps(
            {
                "aes_version": 1.4,
                "metadata": {"id": "sc1", "name": "S1", "compliance_level": "Standard"},
                "workflow": {
                    "nodes": [
                        {
                            "id": "n1",
                            "task_description": "Do",
                            "success_criteria": [{"metric": "accuracy", "threshold": 1.0}],
                        }
                    ],
                    "edges": [],
                },
                "evaluation": {},
            }
        ),
        encoding="utf-8",
    )

    def forbidden_composer(**kwargs):
        raise Forbidden("denied")

    app.extensions["agentv_execution_composer"] = forbidden_composer
    with patch(
        "eval_runner.services.execution_readiness.evaluate_execution_checks",
        return_value=[{"name": "Agent Endpoint", "status": "PASSED"}],
    ):
        assert client.post("/v1/evaluate", json={"path": "scenarios/sc1.json"}).status_code == 403

    app.extensions.pop("agentv_execution_composer", None)
    with (
        patch(
            "eval_runner.execution_service.submit_evaluation", side_effect=ValueError("bad submit")
        ),
        patch(
            "eval_runner.services.execution_readiness.evaluate_execution_checks",
            return_value=[{"name": "Agent Endpoint", "status": "PASSED"}],
        ),
    ):
        assert client.post("/v1/evaluate", json={"path": "scenarios/sc1.json"}).status_code == 400
