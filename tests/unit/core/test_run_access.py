"""Shared CLI/REST run access and tenant/workspace isolation contracts."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

from agentv_runtime.scope import EnterpriseTaggedScopePolicy, LocalOrSingleTenantScopePolicy
from eval_runner.reference.local_run_store import LocalFileRunStore
from eval_runner.services import run_access

OWNER = {
    "org_id": "org-a",
    "tenant_id": "tenant-a",
    "workspace_id": "ws-a",
    "active_environment": "test",
}


def valid_result():
    return {
        "is_valid": True,
        "verified": True,
        "certificate_authoritative": True,
        "terminal_verdict": "CERTIFIED_PASS",
        "verification_status": "VERIFIED",
        "execution_mode": "live",
    }


@pytest.mark.parametrize("identifier", [None, 1, "", " ", "../run", "a/b", "a\\b", "a..b"])
def test_run_access_rejects_unsafe_ids_before_provider_reads(identifier):
    store = MagicMock()
    assert run_access.is_safe_run_id(identifier) is False
    with pytest.raises(ValueError, match="Valid Run ID"):
        run_access.inspect_provider_run(identifier, run_store=store)
    store.get_run.assert_not_called()


@pytest.mark.parametrize(
    "entries", [[None], ["tenant"], ["=tenant"], ["tenant="], ["tenant=a", "tenant=b"]]
)
def test_cli_scope_rejects_malformed_or_duplicate_tags(entries):
    with pytest.raises(ValueError, match="Scope"):
        run_access.resolve_cli_context(SimpleNamespace(scope=entries))


def test_cli_scope_obeys_configured_policy_and_required_context(monkeypatch):
    monkeypatch.setattr(
        run_access, "get_active_scope_policy", lambda: LocalOrSingleTenantScopePolicy()
    )
    assert run_access.resolve_cli_context(SimpleNamespace()) is None
    assert run_access.resolve_cli_context(
        SimpleNamespace(scope=[" tenant_id = t ", "workspace_id=w"])
    ) == {"tenant_id": "t", "workspace_id": "w"}
    monkeypatch.setattr(
        run_access, "get_active_scope_policy", lambda: LocalOrSingleTenantScopePolicy(OWNER)
    )
    assert run_access.resolve_cli_context(SimpleNamespace()) == OWNER
    monkeypatch.setattr(
        run_access, "get_active_scope_policy", lambda: EnterpriseTaggedScopePolicy()
    )
    with pytest.raises(PermissionError, match="scope"):
        run_access.resolve_cli_context(SimpleNamespace())
    assert (
        run_access.resolve_cli_context(
            SimpleNamespace(scope=[f"{k}={v}" for k, v in OWNER.items()])
        )
        == OWNER
    )
    mandatory = MagicMock()
    mandatory.resolve_scope.return_value.tags = {}
    mandatory.is_scope_mandatory.return_value = True
    monkeypatch.setattr(run_access, "get_active_scope_policy", lambda: mandatory)
    with pytest.raises(PermissionError, match="scope"):
        run_access.resolve_cli_context(SimpleNamespace())


@pytest.mark.parametrize(
    "command,arguments",
    [
        ("verify", ["--run-id", "owned"]),
        ("gate", ["--run-id", "owned"]),
        ("certify", ["--run-id", "owned"]),
        ("run", ["--scenario", "scenario.json"]),
        ("evaluate", ["--path", "scenarios"]),
    ],
)
def test_cli_parser_exposes_policy_validated_scope_for_run_commands(
    command, arguments, monkeypatch
):
    from eval_runner import cli

    monkeypatch.setattr(cli, "_parser_cache", None)
    monkeypatch.setattr(
        run_access, "get_active_scope_policy", lambda: EnterpriseTaggedScopePolicy()
    )
    scope_args = [value for key, value in OWNER.items() for value in ("--scope", f"{key}={value}")]
    args = cli.get_parser(is_help=True).parse_args([command, *arguments, *scope_args])
    assert run_access.resolve_cli_context(args) == OWNER


@pytest.mark.parametrize("missing", ["record", "manifest", "trace"])
def test_run_access_requires_owned_record_manifest_and_trace(missing):
    store = MagicMock()
    store.get_run.return_value = None if missing == "record" else {"run_id": "owned"}
    store.get_manifest.return_value = None if missing == "manifest" else {"run_id": "owned"}
    store.get_trace_bytes.return_value = None if missing == "trace" else b"{}\n"
    with pytest.raises(LookupError):
        run_access.inspect_provider_run("owned", run_store=store, context=OWNER)
    if missing == "record":
        store.get_manifest.assert_not_called()
        store.get_trace_bytes.assert_not_called()


@pytest.fixture
def scoped_run_store(tmp_path):
    store = LocalFileRunStore(tmp_path / "runs")
    store.create_run("owned", "scenario", context=OWNER)
    store.append_events("owned", [{"event": "run_end"}], context=OWNER)
    store.save_run_manifest(
        "owned",
        {"run_id": "owned", "context": OWNER, "metadata": {"git_hash": "commit"}},
        context=OWNER,
    )
    return store


@pytest.mark.parametrize("field", ["org_id", "tenant_id", "workspace_id", "active_environment"])
def test_run_access_denies_other_scope_before_artifact_reads(scoped_run_store, field):
    other = dict(OWNER, **{field: "other"})
    with (
        patch.object(scoped_run_store, "get_manifest") as manifest_reader,
        patch.object(scoped_run_store, "get_trace_bytes") as trace_reader,
        patch("eval_runner.verifier.TraceVerifier.verify_run") as verifier,
    ):
        with pytest.raises(LookupError, match="Run not found"):
            run_access.inspect_provider_run("owned", run_store=scoped_run_store, context=other)
    manifest_reader.assert_not_called()
    trace_reader.assert_not_called()
    verifier.assert_not_called()


@pytest.mark.asyncio
async def test_cli_api_certification_pass_same_context_to_shared_service(
    scoped_run_store, monkeypatch
):
    from eval_runner.console.routes import trust
    from eval_runner.handlers.evaluation import handle_certify

    monkeypatch.setattr(
        run_access, "get_active_scope_policy", lambda: EnterpriseTaggedScopePolicy()
    )
    args = SimpleNamespace(
        run_id="owned",
        identity=None,
        status=None,
        score=None,
        policy_ref=None,
        ttl=None,
        fingerprint=None,
        scope=[f"{k}={v}" for k, v in OWNER.items()],
    )
    result = {"manifest": {"trace_hash": "sha3_256:fixture"}, "status": "certified"}
    with (
        patch("eval_runner.runtime_services.resolve_run_store", return_value=scoped_run_store),
        patch.object(trust, "get_run_store", return_value=scoped_run_store),
        patch.object(trust, "active_runtime_context", return_value=OWNER),
        patch(
            "eval_runner.services.certification.CertificationService.execute_industrial_certification",
            return_value=result,
        ) as issuer,
    ):
        assert await handle_certify(args) == 0
        with Flask(__name__).test_request_context(
            json={"run_id": "owned", "context": {"tenant_id": "forged"}}
        ):
            assert trust.certify_run.__wrapped__().get_json() == result
    assert issuer.call_count == 2
    assert all(call.kwargs["context"] == OWNER for call in issuer.call_args_list)
    assert len({call.kwargs["identity_id"] for call in issuer.call_args_list}) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("integrity,passed", [(True, True), (True, False), (False, False)])
async def test_cli_api_verification_and_gate_share_scope_and_policy(
    scoped_run_store, integrity, passed, monkeypatch
):
    from eval_runner.console.routes import runs
    from eval_runner.handlers.evaluation import handle_gate, handle_verify

    result = valid_result()
    if not passed:
        result.update(
            verified=False, terminal_verdict="ATTESTED_FAIL", verification_status="ATTESTED_FAIL"
        )
    result["is_valid"] = integrity
    result["provisional"] = not passed
    app = Flask(__name__)
    args = SimpleNamespace(
        run_id="owned", hash="commit", scope=[f"{k}={v}" for k, v in OWNER.items()]
    )
    monkeypatch.setattr(
        run_access, "get_active_scope_policy", lambda: EnterpriseTaggedScopePolicy()
    )
    with (
        patch("eval_runner.runtime_services.resolve_run_store", return_value=scoped_run_store),
        patch.object(runs, "_active_run_store", return_value=scoped_run_store),
        patch.object(runs, "active_runtime_context", return_value=OWNER),
        patch("eval_runner.verifier.TraceVerifier.verify_run", return_value=result) as verifier,
    ):
        assert await handle_verify(args) == (0 if integrity else 1)
        assert await handle_gate(args) == (0 if passed else 1)
        with app.test_request_context(json={"tenant_id": "forged", "hash": "commit"}):
            response = runs.verify_run.__wrapped__("owned")
            assert response.get_json()["is_valid"] is integrity
            assert response.get_json()["provisional"] is result["provisional"]
            gate_response, status = runs.gate_run.__wrapped__("owned")
            assert gate_response.get_json()["approved"] is passed
            assert status == (200 if passed else 409)
    assert verifier.call_count == 4
    assert all(call.kwargs["context"] == OWNER for call in verifier.call_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["tenant_id", "workspace_id"])
async def test_cli_api_scope_denial_and_unsafe_id_transport_status(
    scoped_run_store, field, monkeypatch
):
    from eval_runner.console.routes import runs
    from eval_runner.handlers.evaluation import handle_gate, handle_verify

    other = dict(OWNER, **{field: "other"})
    monkeypatch.setattr(
        run_access, "get_active_scope_policy", lambda: EnterpriseTaggedScopePolicy()
    )
    app = Flask(__name__)
    args = SimpleNamespace(run_id="owned", hash=None, scope=[f"{k}={v}" for k, v in other.items()])
    with (
        patch("eval_runner.runtime_services.resolve_run_store", return_value=scoped_run_store),
        patch.object(runs, "_active_run_store", return_value=scoped_run_store),
        patch.object(runs, "active_runtime_context", return_value=other),
        patch("eval_runner.verifier.TraceVerifier.verify_run") as verifier,
    ):
        assert await handle_verify(args) == 1
        assert await handle_gate(args) == 1
        with app.test_request_context(json={}):
            assert runs.verify_run.__wrapped__("owned")[1] == 404
            assert runs.gate_run.__wrapped__("owned")[1] == 404
            assert runs.verify_run.__wrapped__("../owned")[1] == 400
            assert runs.gate_run.__wrapped__("../owned")[1] == 400
    verifier.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("context", [None, OWNER])
async def test_cli_submission_binds_same_scope_to_manifest_and_execution_metadata(
    context, tmp_path, monkeypatch
):
    from eval_runner import config
    from eval_runner.execution_service import submit_cli_evaluation

    monkeypatch.setattr(config, "RUN_LOG_DIR", tmp_path / "runs")
    with (
        patch("eval_runner.runtime_services.resolve_execution_backend") as resolve_backend,
        patch(
            "eval_runner.services.execution_readiness.evaluate_execution_checks",
            return_value=[{"name": "Agent Endpoint", "status": "PASSED"}],
        ),
    ):
        backend = resolve_backend.return_value
        backend.submit.return_value = "submitted"
        result = await submit_cli_evaluation(
            scenario={
                "id": "scoped-scenario",
                "metadata": {"version": "1.0.0"},
                "workflow": {
                    "nodes": [
                        {
                            "id": "n1",
                            "task_description": "Check",
                            "expected_outcome": [
                                {"target": "message", "expected": "ok", "mode": "regex"}
                            ],
                        }
                    ]
                },
            },
            run_id="owned",
            attempts=1,
            base_seed=0,
            execution_mode="live",
            clean_args={},
            plugin_provenance={},
            agent_metadata={"protocol": "http", "agent": "https://agent.example"},
            context=context,
        )
    assert result == "submitted"
    expected = (
        context
        if context is not None
        else {"org_id": "", "tenant_id": "", "workspace_id": "", "active_environment": ""}
    )
    metadata = backend.submit.call_args.kwargs["metadata"]
    manifest = metadata["execution_manifest"]
    assert metadata["runtime_context"] == expected
    assert manifest["scope"] == expected
    assert manifest["tenant_id"] == (expected["tenant_id"] or "default")
    assert manifest["workspace_id"] == (expected["workspace_id"] or "default")


@pytest.mark.parametrize(
    "request_body,approved", [(None, True), ({"hash": "commit"}, True), ({"hash": "other"}, False)]
)
def test_rest_gate_commit_check_and_optional_body(scoped_run_store, request_body, approved):
    from eval_runner.console.routes import runs

    with (
        patch.object(runs, "_active_run_store", return_value=scoped_run_store),
        patch.object(runs, "active_runtime_context", return_value=OWNER),
        patch("eval_runner.verifier.TraceVerifier.verify_run", return_value=valid_result()),
        Flask(__name__).test_request_context(method="POST", json=request_body),
    ):
        response, status = runs.gate_run.__wrapped__("owned")
    assert response.get_json()["approved"] is approved
    assert status == (200 if approved else 409)


@pytest.mark.parametrize("request_body", [[], True, "commit"])
def test_rest_gate_rejects_non_object_json(scoped_run_store, request_body):
    from eval_runner.console.routes import runs

    with (
        patch.object(runs, "_active_run_store", return_value=scoped_run_store),
        patch.object(runs, "active_runtime_context", return_value=OWNER),
        patch("eval_runner.verifier.TraceVerifier.verify_run", return_value=valid_result()),
        Flask(__name__).test_request_context(method="POST", json=request_body),
    ):
        response, status = runs.gate_run.__wrapped__("owned")
    assert status == 400
    assert "JSON object" in response.get_json()["error"]
