"""Provider-native certification and trust-boundary contracts.

These tests deliberately seed evidence through ``RunStorageProvider`` only.
The local implementation is a reference provider; its internal filesystem is
never read or used as an alternate certification authority.
"""

from __future__ import annotations

import copy
import json

import pytest

from agentv_runtime.evidence_graph import build_evidence_graph_from_events
from agentv_runtime.finalization import EvaluatorFinalizationRecord
from agentv_runtime.manifest import ExecutionManifest, compute_scenario_hash
from eval_runner import config
from eval_runner.identity import IdentityService
from eval_runner.reference.local_run_store import LocalFileRunStore
from eval_runner.run_lifecycle import RunLifecycleState, get_run_lifecycle_state
from eval_runner.services.certification import (
    CertificationService,
    execute_industrial_certification,
    issue_certification,
)
from eval_runner.verifier import CertificationFailedError, TraceVerifier


@pytest.mark.parametrize("mode", ["hybrid", "simulated", "replay", "", None, "unknown"])
def test_execution_truth_policy_rejects_every_non_live_mode_at_issuance(provider, mode):
    from agentv_runtime.execution_truth import execution_truth_eligible

    assert execution_truth_eligible(mode) is False
    run_id = "truth-mode-" + str(mode or "missing")
    scenario = _seed_run(provider, run_id, mode=mode)
    with pytest.raises(ValueError, match="ProviderTruthLevelNotLive"):
        execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)


@pytest.mark.parametrize("provisional", [True, 1, "false", None])
def test_execution_truth_policy_requires_an_actual_false_provisional_designation(provisional):
    from agentv_runtime.execution_truth import execution_truth_eligible

    assert execution_truth_eligible("live", provisional) is False


@pytest.mark.parametrize("mode", ["hybrid", "simulated", "replay", "", None])
def test_detached_verifier_rejects_signed_non_live_or_undeclared_execution(provider, mode):
    from agentv_runtime.package import VerificationPackage
    from eval_runner.runtime_services import resolve_signing_backend
    from eval_runner.verifier import VerificationAuthority

    run_id = "detached-mode-" + str(mode or "missing")
    scenario = _seed_run(provider, run_id)
    certificate = execute_industrial_certification(
        run_id, run_store=provider, scenario_data=scenario
    )["manifest"]
    package = VerificationPackage.from_dict(certificate["verification_package"])
    package.execution_identity["execution_mode"] = mode
    signed = package.sign(resolve_signing_backend())
    assert signed.verify_signature(trust_root=config.TRUST_ROOT)
    result = VerificationAuthority.verify_package(
        signed,
        raw_trace_bytes=provider.get_trace_bytes(run_id),
        canonical_manifest=certificate["execution_manifest"],
        scenario_data=scenario,
    )
    assert result["certified"] is False
    assert result["authoritative"] is False
    assert any("UncertifiedExecutionMode" in failure for failure in result["failures"])


def test_message_certification_scope_does_not_claim_external_state():
    from eval_runner.certification_truth import certification_claim_scope, state_claim_failures

    scenario = {
        "workflow": {
            "nodes": [
                {"id": "message", "expected_outcome": [{"target": "message", "expected": "ok"}]}
            ]
        }
    }
    assert certification_claim_scope(scenario) == "message_only"
    assert state_claim_failures(scenario, []) == []


def test_valid_trace_prefix_cannot_certify_after_recorded_capture_failure(provider):
    run_id = "capture-failed-prefix"
    scenario = _seed_run(provider, run_id)
    provider.update_run_status(
        run_id, "CERTIFICATION_FAILED", details={"evidence_capture_failed": True}
    )
    with pytest.raises(ValueError, match="IncompleteEvidenceCapture"):
        execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)
    assert TraceVerifier.verify_run(run_id, run_store=provider)["verified"] is False


@pytest.mark.parametrize("target", ["state", "shim:database.rows"])
def test_authoritative_state_claims_cannot_use_sandbox_or_simulator_evidence(target):
    from eval_runner.certification_truth import state_claim_failures

    scenario = {
        "workflow": {
            "nodes": [{"id": "n", "expected_outcome": [{"target": target, "expected": True}]}]
        }
    }
    assert any(
        "NonAuthoritativeSandboxState" in failure for failure in state_claim_failures(scenario, [])
    )


@pytest.mark.parametrize(
    "defect",
    [
        None,
        "missing",
        "unauthenticated",
        "wrong_source",
        "digest",
        "actual",
        "outcome",
        "forged_receipt",
        "missing_connector_id",
        "missing_receipt",
        "receipt_source_mismatch",
        "receipt_unauthenticated",
        "receipt_exec_mismatch",
        "receipt_missing_timestamp",
        "receipt_causal_inversion",
        "receipt_phase_missing",
        "receipt_phase_swapped",
        "receipt_run_mismatch",
        "receipt_v1_downgrade",
        "receipt_v1_spoofed_v2_profile",
        "missing_authoritative_run_id",
        "receipt_naive_timestamp",
        "receipt_predates_run_window",
        "receipt_postdates_run_window",
        "receipt_window_missing_start",
        "receipt_window_missing_completed",
        "receipt_window_naive_start",
        "receipt_window_naive_completed",
        "receipt_window_inverted",
    ],
)
def test_independent_state_claim_verifier_recomputes_source_and_content_binding(defect):
    from eval_runner.certification_truth import state_claim_failures
    from eval_runner.state_authority import (
        bound_state_snapshot,
        create_authenticated_connector_receipt,
    )
    from eval_runner.utils import crypto

    run_id = "run-cert-boundary-001"
    assertion = {"target": "authority:orders", "property": "status", "expected": "approved"}
    scenario = {
        "metadata": {
            "agent": {"endpoint": "https://agent.example/api"},
            "state_authorities": {"orders": {"url": "https://authority.example/state"}},
        },
        "workflow": {"nodes": [{"id": "approve", "expected_outcome": [assertion]}]},
    }
    before, before_hash = bound_state_snapshot({"status": "pending"})
    after, after_hash = bound_state_snapshot({"status": "approved"})
    source_id = "sha3_256:" + crypto.checksum("https://authority.example/state")
    connector_id = f"connector:http:{source_id}"
    exec_inst_id = "approve:attempt:1"
    pre_receipt = create_authenticated_connector_receipt(
        connector_id=connector_id,
        source_id=source_id,
        is_authenticated=True,
        response_digest=before_hash,
        execution_id=exec_inst_id,
        phase="pre",
        run_id=run_id,
        timestamp="2026-11-11T10:00:00+00:00",
    )
    post_receipt = create_authenticated_connector_receipt(
        connector_id=connector_id,
        source_id=source_id,
        is_authenticated=True,
        response_digest=after_hash,
        execution_id=exec_inst_id,
        phase="post",
        run_id=run_id,
        timestamp="2026-11-11T10:00:01+00:00",
    )
    pre_identity = {
        "authenticated": True,
        "source_id": source_id,
        "transport": "https",
        "connector_id": connector_id,
        "connector_receipt": pre_receipt,
    }
    post_identity = {
        "authenticated": True,
        "source_id": source_id,
        "transport": "https",
        "connector_id": connector_id,
        "connector_receipt": post_receipt,
    }
    row = {
        "assertion": assertion,
        "source": "authority:orders",
        "pre_snapshot_hash": before_hash,
        "post_snapshot_hash": after_hash,
        "pre_observation": before,
        "post_observation": after,
        "pre_observation_identity": pre_identity,
        "post_observation_identity": post_identity,
        "actual_before": "pending",
        "actual_after": "approved",
        "passed": True,
    }
    if defect == "unauthenticated":
        row["post_observation_identity"]["authenticated"] = False
    elif defect == "wrong_source":
        row["post_observation_identity"]["source_id"] = "sha3_256:" + "0" * 64
    elif defect == "digest":
        row["post_observation"]["status"] = "tampered"
    elif defect == "actual":
        row["actual_after"] = "fabricated"
    elif defect == "outcome":
        row["passed"] = False
    elif defect == "forged_receipt":
        row["post_observation_identity"]["connector_receipt"] = dict(
            post_receipt,
            mac="0" * 64,
            signature="0" * 64,
            retrieval_token="forged_token_0000",
        )
    elif defect == "missing_connector_id":
        row["post_observation_identity"].pop("connector_id", None)
    elif defect == "missing_receipt":
        row["post_observation_identity"].pop("connector_receipt", None)
    elif defect == "receipt_source_mismatch":
        row["post_observation_identity"]["connector_receipt"] = (
            create_authenticated_connector_receipt(
                connector_id=connector_id,
                source_id="sha3_256:" + "f" * 64,
                is_authenticated=True,
                execution_id=exec_inst_id,
                phase="post",
                run_id=run_id,
            )
        )
    elif defect == "receipt_unauthenticated":
        row["post_observation_identity"]["connector_receipt"] = (
            create_authenticated_connector_receipt(
                connector_id=connector_id,
                source_id=source_id,
                is_authenticated=False,
                execution_id=exec_inst_id,
                phase="post",
                run_id=run_id,
            )
        )
    elif defect == "receipt_exec_mismatch":
        row["post_observation_identity"]["connector_receipt"] = (
            create_authenticated_connector_receipt(
                connector_id=connector_id,
                source_id=source_id,
                is_authenticated=True,
                response_digest=after_hash,
                execution_id="different:execution:id",
                phase="post",
                run_id=run_id,
            )
        )
    elif defect == "receipt_missing_timestamp":
        bad_receipt = dict(post_receipt)
        bad_receipt["timestamp"] = ""
        row["post_observation_identity"]["connector_receipt"] = bad_receipt
    elif defect == "receipt_causal_inversion":
        inverted_pre = create_authenticated_connector_receipt(
            connector_id=connector_id,
            source_id=source_id,
            is_authenticated=True,
            response_digest=before_hash,
            execution_id=exec_inst_id,
            phase="pre",
            run_id=run_id,
            timestamp="2026-11-11T12:00:00+00:00",
        )
        inverted_post = create_authenticated_connector_receipt(
            connector_id=connector_id,
            source_id=source_id,
            is_authenticated=True,
            response_digest=after_hash,
            execution_id=exec_inst_id,
            phase="post",
            run_id=run_id,
            timestamp="2026-11-11T11:00:00+00:00",
        )
        row["pre_observation_identity"]["connector_receipt"] = inverted_pre
        row["post_observation_identity"]["connector_receipt"] = inverted_post
    elif defect == "receipt_phase_missing":
        bad_receipt = dict(post_receipt)
        bad_receipt.pop("phase", None)
        row["post_observation_identity"]["connector_receipt"] = bad_receipt
    elif defect == "receipt_phase_swapped":
        swapped_receipt = create_authenticated_connector_receipt(
            connector_id=connector_id,
            source_id=source_id,
            is_authenticated=True,
            response_digest=after_hash,
            execution_id=exec_inst_id,
            phase="pre",
            run_id=run_id,
        )
        row["post_observation_identity"]["connector_receipt"] = swapped_receipt
    elif defect == "receipt_run_mismatch":
        cross_run_receipt = create_authenticated_connector_receipt(
            connector_id=connector_id,
            source_id=source_id,
            is_authenticated=True,
            response_digest=after_hash,
            execution_id=exec_inst_id,
            phase="post",
            run_id="different-run-999",
        )
        row["post_observation_identity"]["connector_receipt"] = cross_run_receipt
    elif defect == "receipt_v1_downgrade":
        v1_receipt = create_authenticated_connector_receipt(
            connector_id=connector_id,
            source_id=source_id,
            is_authenticated=True,
            response_digest=after_hash,
            execution_id=exec_inst_id,
            encoding_version="v1",
        )
        row["post_observation_identity"]["connector_receipt"] = v1_receipt
    elif defect == "receipt_v1_spoofed_v2_profile":
        v1_receipt = create_authenticated_connector_receipt(
            connector_id=connector_id,
            source_id=source_id,
            is_authenticated=True,
            response_digest=after_hash,
            execution_id=exec_inst_id,
            encoding_version="v1",
        )
        # Attacker adds v2 profile, phase, and run_id onto
        # authentic v1 receipt while keeping encoding_version='v1'
        spoofed = dict(
            v1_receipt,
            profile="agentv.connector-receipt.v2",
            phase="post",
            run_id=run_id,
        )
        row["post_observation_identity"]["connector_receipt"] = spoofed
    elif defect == "receipt_naive_timestamp":
        naive_receipt = create_authenticated_connector_receipt(
            connector_id=connector_id,
            source_id=source_id,
            is_authenticated=True,
            response_digest=after_hash,
            execution_id=exec_inst_id,
            phase="post",
            run_id=run_id,
            timestamp="2026-11-11T12:00:00",
        )
        row["post_observation_identity"]["connector_receipt"] = naive_receipt
    elif defect == "receipt_predates_run_window":
        old_receipt = create_authenticated_connector_receipt(
            connector_id=connector_id,
            source_id=source_id,
            is_authenticated=True,
            response_digest=after_hash,
            execution_id=exec_inst_id,
            phase="post",
            run_id=run_id,
            timestamp="2026-11-11T09:00:00+00:00",
        )
        row["post_observation_identity"]["connector_receipt"] = old_receipt
    elif defect == "receipt_postdates_run_window":
        future_receipt = create_authenticated_connector_receipt(
            connector_id=connector_id,
            source_id=source_id,
            is_authenticated=True,
            response_digest=after_hash,
            execution_id=exec_inst_id,
            phase="post",
            run_id=run_id,
            timestamp="2026-11-11T15:00:00+00:00",
        )
        row["post_observation_identity"]["connector_receipt"] = future_receipt
    events = (
        []
        if defect == "missing"
        else [
            {
                "event": "execution_graph_node",
                "run_id": run_id,
                "scenario_node_id": "approve",
                "execution_instance_id": "approve:attempt:1",
                "status": "completed",
                "transition_evidence": [row],
            }
        ]
    )
    if defect == "missing_authoritative_run_id":
        manifest = None
    elif defect in ("receipt_predates_run_window", "receipt_postdates_run_window"):
        manifest = {
            "run_id": run_id,
            "started_at": "2026-11-11T11:30:00+00:00",
            "completed_at": "2026-11-11T12:30:00+00:00",
        }
    elif defect == "receipt_window_missing_start":
        manifest = {
            "run_id": run_id,
            "completed_at": "2026-11-11T12:30:00+00:00",
        }
    elif defect == "receipt_window_missing_completed":
        manifest = {
            "run_id": run_id,
            "started_at": "2026-11-11T11:30:00+00:00",
        }
    elif defect == "receipt_window_naive_start":
        manifest = {
            "run_id": run_id,
            "started_at": "2026-11-11T11:30:00",
            "completed_at": "2026-11-11T12:30:00+00:00",
        }
    elif defect == "receipt_window_naive_completed":
        manifest = {
            "run_id": run_id,
            "started_at": "2026-11-11T11:30:00+00:00",
            "completed_at": "2026-11-11T12:30:00",
        }
    elif defect == "receipt_window_inverted":
        manifest = {
            "run_id": run_id,
            "started_at": "2026-11-11T13:30:00+00:00",
            "completed_at": "2026-11-11T12:30:00+00:00",
        }
    else:
        manifest = {"run_id": run_id}
    # Receipt/content validation is diagnostic; authority eligibility is tested separately.
    failures = state_claim_failures(
        scenario,
        events,
        execution_manifest=manifest,
        require_source_authorship=False,
        require_temporal_bounds=False,
    )
    assert bool(failures) is (defect is not None)
    if defect == "missing_authoritative_run_id":
        assert any("AuthoritativeRunIdentityRequired" in f for f in failures)


def test_certification_rollback_failure_preserves_signing_error(provider, monkeypatch, caplog):
    run_id = "rollback-observability"
    scenario = _seed_run(provider, run_id)
    signing_error = RuntimeError("signing unavailable")

    def fail_signing(*args, **kwargs):
        raise signing_error

    def fail_rollback(*args, **kwargs):
        raise OSError("rollback unavailable")

    monkeypatch.setattr(TraceVerifier, "sign_trace_bytes", fail_signing)
    monkeypatch.setattr("eval_runner.run_lifecycle.rollback_run_lifecycle_to_open", fail_rollback)
    with caplog.at_level("DEBUG", logger="eval_runner.services.certification"):
        with pytest.raises(RuntimeError, match="signing unavailable") as caught:
            execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)
    assert caught.value is signing_error
    diagnostic = next(
        r for r in caplog.records if getattr(r, "operation", None) == "rollback_certification"
    )
    assert diagnostic.run_id == run_id
    assert diagnostic.exc_info[0] is OSError
    assert get_run_lifecycle_state(run_id, run_store=provider) != RunLifecycleState.SEALED


@pytest.fixture
def provider(tmp_path, monkeypatch):
    """A local provider with explicitly provisioned certification identities."""
    root = tmp_path / "project"
    trust_root = root / ".aes" / "keys"
    trust_root.mkdir(parents=True)
    monkeypatch.setattr(config, "PROJECT_ROOT", root)
    monkeypatch.setattr(config, "TRUST_ROOT", trust_root)
    for identity in ("system_id", "eval_kernel"):
        IdentityService._provision_local_identity(identity)
    return LocalFileRunStore(tmp_path / "provider-runs")


def _sync_capture_receipt(provider: LocalFileRunStore, run_id: str) -> None:
    from eval_runner.utils import crypto

    raw = provider.get_trace_bytes(run_id) or b""
    lines = [json.loads(line) for line in raw.splitlines() if line.strip()]
    count = len(lines)
    terminal_seq = max(
        (e.get("_seq") for e in lines if isinstance(e.get("_seq"), int)),
        default=count,
    )
    provider.update_run_status(
        run_id,
        "OPEN",
        details={
            "evidence_capture": {
                "complete": True,
                "event_count": count,
                "terminal_seq": terminal_seq,
                "trace_hash": "sha3_256:" + crypto.checksum(raw),
            }
        },
    )


def _seed_run(
    provider: LocalFileRunStore,
    run_id: str,
    *,
    outcome: str = "pass",
    mode: str = "live",
    append_finalization: bool = True,
    corrupt_finalization: bool = False,
    terminal_seq: int | None = None,
    evidence_root_hash: str | None = None,
    required_oracles: list[str] | None = None,
    manifest_required_oracles: list[str] | None = None,
    finalization_required_oracles: list[str] | None = None,
    scenario_override: dict | None = None,
    agent_id: str | None = None,
    model: str | None = None,
    extra_events: list[dict] | None = None,
    execution_metadata: dict | None = None,
):
    """Publish a complete provider-owned evidence stream for one run."""
    req_oracles = required_oracles if required_oracles is not None else ["oracle-1"]
    scenario = (
        scenario_override
        if scenario_override is not None
        else {
            "id": f"scenario-{run_id}",
            "version": "1.0.0",
            "required_oracles": req_oracles,
        }
    )
    scenario_hash = compute_scenario_hash(scenario)
    manifest_oracles = (
        manifest_required_oracles if manifest_required_oracles is not None else req_oracles
    )
    finalization_oracles = (
        finalization_required_oracles if finalization_required_oracles is not None else req_oracles
    )
    execution_manifest = ExecutionManifest(
        manifest_id=f"manifest-{run_id}",
        scenario_id=scenario["id"],
        scenario_version=scenario["version"],
        scenario_hash=scenario_hash,
        # Bind identity before hashing/signing; typed manifests retain metadata,
        # while the provider/certificate projection also carries a top-level ID.
        metadata={
            "required_oracle_ids": manifest_oracles,
            "run_id": run_id,
            **(execution_metadata or {}),
        },
        runtime_config={"required_oracle_ids": manifest_oracles, "execution_mode": mode},
    )
    provider.create_run(run_id, scenario["id"])
    start_ev = {"event": "run_start", "_seq": 1, "execution_mode": mode}
    if agent_id:
        start_ev["agent_id"] = agent_id
    if model:
        start_ev["model"] = model
    events = [
        start_ev,
        {
            "event": "oracle_result",
            "resolver": "fixture",
            "_seq": 2,
            "oracle_id": "oracle-1",
            "assertion_id": "assertion-1",
            "passed": outcome == "pass",
            "outcome": outcome.upper(),
        },
        {
            "event": "session_decision",
            "_seq": 3,
            "decision": outcome.upper(),
            "score": 1.0 if outcome == "pass" else 0.0,
        },
    ]
    if extra_events:
        for ev in extra_events:
            ev_copy = dict(ev)
            ev_copy["_seq"] = len(events) + 1
            events.append(ev_copy)
    provider.append_events(run_id, events)
    exact_lines = provider.get_trace_bytes(run_id).decode("utf-8").splitlines()
    graph = build_evidence_graph_from_events(
        [(event, line) for event, line in zip(events, exact_lines, strict=True)],
        required_oracle_ids=manifest_oracles,
    )
    effective_root = (
        evidence_root_hash if evidence_root_hash is not None else graph["evidence_root_hash"]
    )
    effective_terminal_seq = terminal_seq if terminal_seq is not None else len(events)
    finalization = EvaluatorFinalizationRecord(
        finalization_id=f"finalization-{run_id}",
        run_id=run_id,
        scenario_id=scenario["id"],
        scenario_version=scenario["version"],
        scenario_hash=scenario_hash,
        execution_manifest_hash=execution_manifest.compute_manifest_hash(),
        evaluator_config_hash="sha3_256:evaluator-config",
        evaluator_identity="eval_kernel",
        required_oracle_ids=finalization_oracles,
        evidence_root_hash=effective_root,
        outcome=outcome,
        score=1.0 if outcome == "pass" else 0.0,
        terminal_seq=effective_terminal_seq,
        finalized_at="2026-10-24T00:00:00Z",
    ).sign()
    if corrupt_finalization:
        finalization = EvaluatorFinalizationRecord.from_dict(
            {**finalization.to_dict(), "score": 0.5}, require_authoritative=False
        )
    fin_seq = len(events) + 1
    if append_finalization:
        provider.append_events(
            run_id,
            [{"event": "evaluator_finalization", "_seq": fin_seq, "data": finalization.to_dict()}],
        )
    else:
        provider.append_events(
            run_id, [{"event": "run_end", "_seq": fin_seq, "data": {"status": "success"}}]
        )
    provider.save_run_manifest(
        run_id,
        {
            "run_id": run_id,
            "execution_manifest": {**execution_manifest.to_dict(), "run_id": run_id},
            "scenario_data": scenario,
        },
    )
    _sync_capture_receipt(provider, run_id)
    return scenario


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_endpoint", [None, "same_origin"])
@pytest.mark.parametrize("source_style", ["named", "direct_url"])
async def test_configured_http_state_cannot_authorize_source_authorship(
    provider, monkeypatch, aiohttp_client, agent_endpoint, source_style
):
    from types import SimpleNamespace

    from aiohttp import web

    from agentv_runtime.package import VerificationPackage
    from eval_runner.certification_truth import state_claim_failures
    from eval_runner.reference.signing import LocalEd25519SigningBackend
    from eval_runner.session_components.state_parity import SessionStateParityVerifier
    from eval_runner.verifier import VerificationAuthority

    requests = []

    async def state(request):
        requests.append(request.path)
        return web.json_response({"status": "pending" if len(requests) == 1 else "approved"})

    app = web.Application()
    app.router.add_get("/healthcare/state", state)
    client = await aiohttp_client(app)
    url = str(client.make_url("/healthcare/state"))
    monkeypatch.setenv(
        "AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST", str(client.make_url("/")).rstrip("/")
    )
    monkeypatch.delenv("AGENTV_STATE_AUTHORITY_KEY", raising=False)
    monkeypatch.delenv("STATE_AUTHORITY_KEY", raising=False)

    def forbidden_hmac():
        raise AssertionError("HTTP observation must not require another deployment secret")

    monkeypatch.setattr("eval_runner.state_authority.get_state_authority_trust_key", forbidden_hmac)
    run_id = "configured-http-certification"
    node = {
        "id": "review",
        "expected_outcome": [
            {
                "oracle_id": "oracle-1",
                "target": "authority:healthcare",
                "property": "status",
                "expected": "approved",
            }
        ],
    }
    scenario = {
        "id": "configured-http",
        "version": "1.0.0",
        "required_oracles": ["oracle-1"],
        "metadata": {"state_authorities": {"healthcare": {"url": url}}},
        "workflow": {"nodes": [node], "edges": []},
    }
    if source_style == "direct_url":
        node["expected_outcome"][0]["target"] = "authority:" + url
        scenario["metadata"].pop("state_authorities")
    if agent_endpoint:
        scenario["metadata"]["agent"] = {"endpoint": str(client.make_url("/agent"))}
    verifier = SessionStateParityVerifier(
        SimpleNamespace(
            scenario=scenario,
            execution_mode="live",
            run_id=run_id,
            current_execution_instance_id="review:1",
            signing_backend=LocalEd25519SigningBackend(),
        )
    )
    before = await verifier.capture_external_prestate(node, None, [])
    assert verifier.preexecution_failure(node, before) is None
    passed, evidence = await verifier.verify_state_parity(
        node, None, [], external_state_before=before
    )
    assert passed
    assert requests == ["/healthcare/state", "/healthcare/state"]
    for phase in ("pre", "post"):
        identity = evidence[0][f"{phase}_observation_identity"]
        assert identity["authenticated"] is False
        assert identity["transport"] == "http"
        assert identity["connector_receipt"]["algorithm"] == "ed25519"
    _seed_run(
        provider,
        run_id,
        scenario_override=scenario,
        extra_events=[
            {
                "event": "execution_graph_node",
                "run_id": run_id,
                "scenario_node_id": "review",
                "execution_instance_id": "review:1",
                "status": "completed",
                "transition_evidence": evidence,
            }
        ],
    )
    with pytest.raises(ValueError, match="IndependentSourceAuthorshipRequired"):
        execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)
    manifest = provider.get_manifest(run_id)
    assert not manifest or not manifest.get("verification_package")

    # Model an artifact issued under the previous harness-observation-only policy.
    # Detached verification must apply today's authority checks independently.
    with monkeypatch.context() as previous_policy:

        def previous_receipt_policy(*args, **kwargs):
            return state_claim_failures(
                *args,
                **dict(kwargs, require_source_authorship=False, require_temporal_bounds=False),
            )

        previous_policy.setattr(
            "eval_runner.services.certification.state_claim_failures", previous_receipt_policy
        )
        previous_policy.setattr(
            "eval_runner.verifier.state_claim_failures", previous_receipt_policy
        )
        certificate = execute_industrial_certification(
            run_id, run_store=provider, scenario_data=scenario
        )["manifest"]
    package = VerificationPackage.from_dict(certificate["verification_package"])
    for identity in ("system_id", "eval_kernel"):
        (config.TRUST_ROOT / identity / "private_key.pem").unlink()
    result = VerificationAuthority.verify_package(
        package,
        raw_trace_bytes=provider.get_trace_bytes(run_id),
        canonical_manifest=certificate["execution_manifest"],
        scenario_data=scenario,
    )
    assert result["certified"] is False
    assert any("IndependentSourceAuthorshipRequired" in f for f in result["failures"])


def test_certification_signs_provider_owned_exact_trace_bytes(provider):
    run_id = "provider-certification-pass"
    scenario = _seed_run(provider, run_id)

    result = execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)

    manifest = provider.get_manifest(run_id)
    assert result["certified"] is True
    assert get_run_lifecycle_state(run_id, run_store=provider) is RunLifecycleState.SEALED
    assert TraceVerifier.verify_trace(
        provider.get_trace_bytes(run_id), manifest, run_store=provider
    )


def test_run_verification_preserves_certificate_failure_details(provider, monkeypatch):
    run_id = "certificate-diagnostic-failure"
    scenario = _seed_run(provider, run_id)
    execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)
    certificate = copy.deepcopy(provider.get_manifest(run_id))
    # A presented certificate with altered signed metadata must still fail;
    # the caller must receive the signature verifier's reason, not just a boolean.
    certificate["policy_ref"] = "changed-after-signing"
    monkeypatch.setattr(provider, "get_manifest", lambda *args, **kwargs: certificate)
    result = TraceVerifier.verify_run(run_id, run_store=provider)
    assert result["file_integrity_valid"] is True
    assert result["is_valid"] is False
    assert result["cryptographically_valid"] is False
    assert result["failures"]
    assert any("signature" in reason.lower() for reason in result["failures"])
    assert result["failure_reason"] == "; ".join(result["failures"])


def test_authority_diagnostic_error_preserves_primary_reason_and_signature_validity(
    provider, monkeypatch
):
    from eval_runner.verifier import VerificationAuthority

    run_id = "independent-diagnostic-failures"
    scenario = _seed_run(provider, run_id)
    execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)

    def primary_failure(*args, **kwargs):
        raise RuntimeError("Primary verifier unavailable")

    def authority_failure(*args, **kwargs):
        raise RuntimeError("Authority diagnostic unavailable")

    monkeypatch.setattr(TraceVerifier, "verify_trace_bytes", primary_failure)
    monkeypatch.setattr(VerificationAuthority, "verify_certification_artifact", authority_failure)
    result = TraceVerifier.verify_run(run_id, run_store=provider)
    assert result["is_valid"] is False
    assert result["certificate_authoritative"] is False
    assert result["certificate_valid"] is False
    assert result["file_integrity_valid"] is True
    assert result["cryptographically_valid"] is True
    assert "Verification error: Primary verifier unavailable" in result["failure_reason"]
    assert "Authority verification error: Authority diagnostic unavailable" in result["failures"]


def test_failed_evaluation_is_attested_but_never_certified(provider):
    run_id = "provider-certification-fail"
    scenario = _seed_run(provider, run_id, outcome="fail")

    result = execute_industrial_certification(
        run_id,
        run_store=provider,
        scenario_data=scenario,
        status="pass",
        score=1.0,
    )

    assert result["status"] == "attested_failed"
    assert result["certified"] is False
    assert result["manifest"]["compliance"]["status"] == "fail"


def test_provisional_execution_fails_closed(provider):
    run_id = "provider-certification-provisional"
    scenario = _seed_run(provider, run_id, mode="simulated")

    with pytest.raises(ValueError, match="ProviderTruthLevelNotLive"):
        execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)

    assert get_run_lifecycle_state(run_id, run_store=provider) is RunLifecycleState.OPEN


def test_missing_finalization_fails_closed(provider):
    run_id = "provider-certification-no-finalization"
    scenario = _seed_run(provider, run_id, append_finalization=False)

    with pytest.raises(ValueError, match="mandatory authoritative EvaluatorFinalizationRecord"):
        execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)


def test_invalid_finalization_signature_fails_closed(provider):
    run_id = "provider-certification-bad-finalization"
    scenario = _seed_run(provider, run_id, corrupt_finalization=True)

    with pytest.raises(ValueError, match="mandatory authoritative EvaluatorFinalizationRecord"):
        execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)


def test_terminal_sequence_mismatch_fails_closed(provider):
    run_id = "provider-certification-terminal-seq"
    scenario = _seed_run(provider, run_id, terminal_seq=1)

    with pytest.raises(ValueError, match="TerminalSequenceMismatch"):
        execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)


def test_sealed_retry_is_read_only_and_returns_published_certificate(provider, monkeypatch):
    run_id = "provider-certification-idempotent"
    scenario = _seed_run(provider, run_id)
    first = execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)
    published = copy.deepcopy(provider.get_manifest(run_id))

    monkeypatch.setattr(
        TraceVerifier,
        "sign_trace_bytes",
        staticmethod(lambda *_args, **_kwargs: pytest.fail("sealed run was re-signed")),
    )
    retry = execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)

    assert first["package_hash"] == retry["package_hash"]
    assert provider.get_manifest(run_id) == published


def test_certification_never_uses_a_different_provider(provider, tmp_path):
    run_id = "provider-affinity"
    scenario = _seed_run(provider, run_id)
    other = LocalFileRunStore(tmp_path / "other-provider")
    other.create_run(run_id, scenario["id"])

    with pytest.raises(
        (ValueError, FileNotFoundError),
        match="ProviderOwnedEvidenceRequired|inconclusive|ExecutionManifestMissing",
    ):
        execute_industrial_certification(run_id, run_store=other, scenario_data=scenario)

    assert get_run_lifecycle_state(run_id, run_store=provider) is RunLifecycleState.OPEN


def test_provider_event_and_exact_byte_divergence_fails_closed(provider, monkeypatch):
    run_id = "provider-byte-divergence"
    scenario = _seed_run(provider, run_id)
    original = provider.get_events(run_id, limit=10_000_000)
    monkeypatch.setattr(
        provider,
        "get_events",
        lambda *_args, **_kwargs: [*original, {"event": "forged", "_seq": 999}],
    )

    with pytest.raises(ValueError, match="ProviderEventByteDivergence"):
        execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)


def test_certification_rejects_path_evidence(provider, tmp_path):
    run_id = "provider-path-evidence-rejected"
    scenario = _seed_run(provider, run_id)

    with pytest.raises(ValueError, match="TracePathCertificationUnsupported"):
        execute_industrial_certification(
            run_id,
            run_store=provider,
            scenario_data=scenario,
            trace_path=tmp_path / "run.jsonl",
        )


def test_provider_evidence_graph_retains_assertion_and_oracle_nodes():
    events = [
        {"event": "run_start", "run_id": "run-evidence"},
        {"event": "oracle_result", "run_id": "run-evidence", "oracle_id": "oracle-1"},
        {"event": "assertion_result", "run_id": "run-evidence", "assertion_id": "assertion-1"},
    ]
    graph = build_evidence_graph_from_events(
        [(event, json.dumps(event)) for event in events], required_oracle_ids=["oracle-1"]
    )
    assert graph["total_nodes"] >= 1
    assert graph["evidence_root_hash"].startswith("sha3_256:")


def test_parse_provider_trace_bytes_strict_behaviors():
    with pytest.raises(ValueError, match="MalformedTraceRecord:2"):
        CertificationService.parse_trace_bytes(b'{"event": "start"}\n{bad json}\n', "run-1")

    with pytest.raises(ValueError, match="InvalidTraceRecord:2"):
        CertificationService.parse_trace_bytes(b'{"event": "start"}\n"a string"\n', "run-1")

    foreign_bytes = (
        json.dumps({"event": "run_start", "run_id": "run-expected"})
        + "\n"
        + json.dumps({"event": "step", "run_id": "run-foreign"})
        + "\n"
    )
    with pytest.raises(ValueError, match="ForeignTraceRecord:2"):
        CertificationService.parse_trace_bytes(foreign_bytes.encode("utf-8"), "run-expected")

    valid_bytes = (
        "\n"
        + json.dumps({"event": "run_start", "run_id": "run-1"})
        + "\n"
        + json.dumps({"event": "step", "data": {"run_id": "run-1"}})
        + "\n"
    )
    events = CertificationService.parse_trace_bytes(valid_bytes.encode("utf-8"), "run-1")
    assert len(events) == 2


def test_extract_finalization_from_provider_events(provider, monkeypatch):
    IdentityService._provision_local_identity("eval_kernel")
    fin = EvaluatorFinalizationRecord(
        finalization_id="fin-test",
        run_id="run-test",
        scenario_id="scen-1",
        scenario_version="1.0.0",
        scenario_hash="sha3_256:dummy",
        execution_manifest_hash="sha3_256:dummy",
        evaluator_config_hash="sha3_256:dummy",
        evaluator_identity="eval_kernel",
        required_oracle_ids=["o1"],
        evidence_root_hash="sha3_256:dummy",
        outcome="pass",
        score=1.0,
        terminal_seq=1,
        finalized_at="2026-10-24T00:00:00Z",
    ).sign()

    untrusted_payload = {**fin.to_dict(), "evaluator_identity": "untrusted_actor"}
    with pytest.raises(ValueError, match="mandatory authoritative EvaluatorFinalizationRecord"):
        CertificationService._finalization(
            [{"event": "evaluator_finalization", "data": untrusted_payload}], "run-test"
        )

    orig_pub = IdentityService.get_public_key
    monkeypatch.setattr(
        IdentityService,
        "get_public_key",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("KMS connection refused")),
    )
    with pytest.raises(ValueError, match="mandatory authoritative EvaluatorFinalizationRecord"):
        CertificationService._finalization(
            [{"event": "evaluator_finalization", "data": fin.to_dict()}], "run-test"
        )
    monkeypatch.setattr(IdentityService, "get_public_key", orig_pub)

    corrupt_fin = copy.deepcopy(fin.to_dict())
    corrupt_fin["evaluator_signature"] = "00" * 64
    with pytest.raises(ValueError, match="mandatory authoritative EvaluatorFinalizationRecord"):
        CertificationService._finalization(
            [{"event": "evaluator_finalization", "data": corrupt_fin}], "run-test"
        )

    extracted = CertificationService._finalization(
        [{"event": "run_end", "finalization": fin.to_dict()}], "run-test"
    )
    assert extracted is not None
    assert extracted.finalization_id == "fin-test"
    extracted_data = CertificationService._finalization(
        [{"event": "run_end", "data": {"finalization": fin.to_dict()}}], "run-test"
    )
    assert extracted_data is not None
    assert extracted_data.finalization_id == "fin-test"


def test_provider_returns_exact_canonical_trace_bytes(provider):
    run_id = "provider-trace-bytes"
    provider.create_run(run_id, "scen-mat")
    events = [
        {"event": "run_start", "_seq": 1, "execution_mode": "live"},
        {"event": "run_end", "_seq": 2},
    ]
    provider.append_events(run_id, events)

    trace_bytes = provider.get_trace_bytes(run_id)
    assert trace_bytes is not None
    assert CertificationService.parse_trace_bytes(trace_bytes, run_id) == events


def test_parse_trace_bytes_behaviors():
    with pytest.raises(ValueError, match="MalformedProviderTraceBytes"):
        CertificationService.parse_trace_bytes(b"\xff\xfe\x00\x00", "run-1")

    with pytest.raises(ValueError, match="MalformedTraceRecord:1"):
        CertificationService.parse_trace_bytes(b"{not json}\n", "run-1")

    with pytest.raises(ValueError, match="InvalidTraceRecord:1"):
        CertificationService.parse_trace_bytes(b'"just a string"\n', "run-1")

    with pytest.raises(ValueError, match="ForeignTraceRecord:1"):
        CertificationService.parse_trace_bytes(
            json.dumps({"event": "step", "run_id": "other"}).encode("utf-8"),
            "run-1",
        )

    with pytest.raises(ValueError, match="IncompleteProviderStream: no trace events"):
        CertificationService.parse_trace_bytes(b"\n   \n", "run-1")

    valid_bytes = (
        b"\n" + json.dumps({"event": "run_start", "run_id": "run-1"}).encode("utf-8") + b"\n"
    )
    evs = CertificationService.parse_trace_bytes(valid_bytes, "run-1")
    assert len(evs) == 1


def test_execution_truth_and_finalization_internal_helpers(provider):
    with pytest.raises(ValueError, match="IncompleteProviderStream: missing run_start event"):
        CertificationService._execution_truth([{"event": "step"}])

    mode, prov = CertificationService._execution_truth(
        [{"event": "start", "execution_mode": "hybrid", "provisional": False}]
    )
    assert mode == "hybrid"
    assert prov is True

    IdentityService._provision_local_identity("eval_kernel")
    fin = EvaluatorFinalizationRecord(
        finalization_id="fin-hlp",
        run_id="run-hlp",
        scenario_id="scen-1",
        scenario_version="1.0.0",
        scenario_hash="sha3_256:dummy",
        execution_manifest_hash="sha3_256:dummy",
        evaluator_config_hash="sha3_256:dummy",
        evaluator_identity="eval_kernel",
        required_oracle_ids=["o1"],
        evidence_root_hash="sha3_256:dummy",
        outcome="pass",
        score=1.0,
        terminal_seq=1,
        finalized_at="2026-10-24T00:00:00Z",
    ).sign()

    events_end_sub = [
        {"event": "run_start"},
        {"event": "run_end", "finalization": fin.to_dict()},
    ]
    res_fin = CertificationService._finalization(events_end_sub, "run-hlp")
    assert res_fin.finalization_id == "fin-hlp"

    events_untrusted = [
        {"event": "run_start"},
        {
            "event": "evaluator_finalization",
            "data": {**fin.to_dict(), "evaluator_identity": "unknown"},
        },
    ]
    with pytest.raises(ValueError, match="mandatory authoritative EvaluatorFinalizationRecord"):
        CertificationService._finalization(events_untrusted, "run-hlp")

    with pytest.raises(ValueError, match="FinalizationRunIdMismatch"):
        CertificationService._finalization(events_end_sub, "mismatched-run-id")


def test_read_run_truth_level_behaviors(provider):
    assert CertificationService.read_run_truth_level("") == (None, False)
    assert CertificationService.read_run_truth_level("path/traversal") == (None, False)
    assert CertificationService.read_run_truth_level("..\\windows\\traversal") == (None, False)

    assert CertificationService.read_run_truth_level("nonexistent", run_store=provider) == (
        None,
        False,
    )

    provider.create_run("run-unknown", "scenario-truth")
    assert CertificationService.read_run_truth_level("run-unknown", run_store=provider) == (
        "unknown",
        True,
    )

    provider.create_run("run-simulated", "scenario-truth")
    provider.append_events(
        "run-simulated",
        [{"event": "run_start", "data": {"execution_mode": "simulated", "provisional": True}}],
    )
    assert CertificationService.read_run_truth_level("run-simulated", run_store=provider) == (
        "simulated",
        True,
    )

    provider.create_run("run-live", "scenario-truth")
    provider.append_events(
        "run-live",
        [{"event": "run_start", "data": {"execution_mode": "live", "provisional": False}}],
    )
    assert CertificationService.read_run_truth_level("run-live", run_store=provider) == (
        "live",
        False,
    )


@pytest.mark.trust_root("provisioning")
def test_extract_computed_run_outcome_behaviors():
    assert CertificationService.extract_computed_run_outcome() == ("inconclusive", 0.0)
    assert CertificationService.extract_computed_run_outcome(events=[]) == (
        "inconclusive",
        0.0,
    )

    ev_post_fin = [
        {"event": "evaluator_finalization", "data": {"status": "pass"}},
        {"event": "post_event"},
    ]
    assert CertificationService.extract_computed_run_outcome(events=ev_post_fin) == (
        "inconclusive",
        0.0,
    )

    ev_multi_fin = [
        {"event": "evaluator_finalization", "data": {"status": "pass"}},
        {"event": "evaluator_finalization", "data": {"status": "pass"}},
    ]
    assert CertificationService.extract_computed_run_outcome(events=ev_multi_fin) == (
        "inconclusive",
        0.0,
    )

    ev_bad_fin_payload = [{"event": "evaluator_finalization", "data": "not a mapping"}]
    assert CertificationService.extract_computed_run_outcome(events=ev_bad_fin_payload) == (
        "inconclusive",
        0.0,
    )

    IdentityService._provision_local_identity("eval_kernel")
    fin = EvaluatorFinalizationRecord(
        finalization_id="fin-outcome",
        run_id="run-outcome",
        scenario_id="scen-1",
        scenario_version="1.0.0",
        scenario_hash="sha3_256:dummy",
        execution_manifest_hash="sha3_256:dummy",
        evaluator_config_hash="sha3_256:dummy",
        evaluator_identity="eval_kernel",
        required_oracle_ids=["o1"],
        evidence_root_hash="sha3_256:dummy",
        outcome="pass",
        score=1.0,
        terminal_seq=1,
        finalized_at="2026-10-24T00:00:00Z",
    ).sign()

    ev_fin_conflicting = [
        {"event": "evaluator_finalization", "data": fin.to_dict()},
        {"event": "session_decision", "data": {"status": "fail"}},
    ]
    assert CertificationService.extract_computed_run_outcome(events=ev_fin_conflicting) == (
        "inconclusive",
        0.0,
    )

    ev_fin_ok = [{"event": "evaluator_finalization", "data": fin.to_dict()}]
    assert CertificationService.extract_computed_run_outcome(events=ev_fin_ok) == ("pass", 1.0)

    ev_eval_invalid = [{"event": "step", "status": "evaluation_invalid"}]
    assert CertificationService.extract_computed_run_outcome(events=ev_eval_invalid) == (
        "fail",
        0.0,
    )

    ev_multi_terminal = [
        {"event": "session_decision", "status": "pass"},
        {"event": "evaluation_result", "status": "pass"},
    ]
    assert CertificationService.extract_computed_run_outcome(events=ev_multi_terminal) == (
        "inconclusive",
        0.0,
    )

    ev_term_invalid = [{"event": "session_decision", "data": {"status": "evaluation_invalid"}}]
    assert CertificationService.extract_computed_run_outcome(events=ev_term_invalid) == (
        "fail",
        0.0,
    )

    ev_term_policy_breach = [
        {"event": "session_decision", "data": {"status": "policy_breach", "score": 0.2}}
    ]
    assert CertificationService.extract_computed_run_outcome(events=ev_term_policy_breach) == (
        "fail",
        0.2,
    )

    ev_term_pass = [{"event": "session_decision", "data": {"status": "pass", "score": 0.95}}]
    assert CertificationService.extract_computed_run_outcome(events=ev_term_pass) == ("pass", 0.95)

    ev_term_fail_default = [{"event": "session_decision", "data": {"status": "fail"}}]
    assert CertificationService.extract_computed_run_outcome(events=ev_term_fail_default) == (
        "fail",
        0.0,
    )

    ev_empty_outcome = [{"event": "step_executed"}]
    assert CertificationService.extract_computed_run_outcome(events=ev_empty_outcome) == (
        "inconclusive",
        0.0,
    )


def test_execute_industrial_certification_boundary_and_validation_errors(provider, monkeypatch):
    with pytest.raises(ValueError, match="Invalid or unsafe run_id"):
        execute_industrial_certification("")
    with pytest.raises(ValueError, match="Invalid or unsafe run_id"):
        execute_industrial_certification("bad/run/id")

    with pytest.raises(FileNotFoundError, match="Run vault not found"):
        execute_industrial_certification("nonexistent-vault-run", run_store=provider)

    run_id_inv = "run-invalid-state"
    scenario = _seed_run(provider, run_id_inv)
    vault_dir = provider._get_run_vault(run_id_inv)
    with monkeypatch.context() as patch:
        patch.setattr(
            provider, "get_run", lambda *a, **k: {"run_id": run_id_inv, "status": "INVALID_STATE"}
        )
        with pytest.raises(ValueError, match="InvalidLifecycleState"):
            execute_industrial_certification(run_id_inv, run_store=provider, scenario_data=scenario)

    run_id_no_bytes = "run-no-bytes"
    scenario_no_b = _seed_run(provider, run_id_no_bytes)
    (vault_dir.parent / run_id_no_bytes / "run.jsonl").unlink()
    with pytest.raises(ValueError, match="ProviderOwnedEvidenceRequired"):
        execute_industrial_certification(
            run_id_no_bytes, run_store=provider, scenario_data=scenario_no_b
        )

    run_id_scope = "run-scope-violation"
    scen_scope = _seed_run(provider, run_id_scope)
    monkeypatch.setattr(provider, "get_manifest", lambda *a, **k: {"run_id": "other-run-id"})
    with pytest.raises(ValueError, match="ProviderScopeViolation"):
        execute_industrial_certification(run_id_scope, run_store=provider, scenario_data=scen_scope)


def test_certification_convenience_wrappers(provider):
    run_id = "run-convenience-test"
    scenario = _seed_run(provider, run_id)
    res_top = issue_certification(run_id, run_store=provider, scenario_data=scenario)
    assert res_top["certified"] is True
    assert res_top["status"] == "certified"

    res_cls = CertificationService.issue_certification(
        run_id, run_store=provider, scenario_data=scenario
    )
    assert res_cls["certified"] is True


def test_certification_assertion_targets_and_prohibitions(provider):
    run_id_map = "run-shim-mapping"
    scen_map = _seed_run(
        provider,
        run_id_map,
        extra_events=[{"event": "assertion_evaluated", "assertion": {"target": "shim:mock_db"}}],
    )
    with pytest.raises(ValueError, match="SimulatedStateEvidenceProhibited"):
        execute_industrial_certification(run_id_map, run_store=provider, scenario_data=scen_map)

    run_id_str = "run-shim-str"
    scen_str = _seed_run(
        provider,
        run_id_str,
        extra_events=[{"event": "assertion_evaluated", "assertion": "shim:virtual_vfs"}],
    )
    with pytest.raises(ValueError, match="SimulatedStateEvidenceProhibited"):
        execute_industrial_certification(run_id_str, run_store=provider, scenario_data=scen_str)


def test_certification_evidence_graph_and_provenance_validation(provider, monkeypatch):
    run_id_mismatch = "run-ev-root-mismatch"
    scen_mismatch = _seed_run(
        provider, run_id_mismatch, evidence_root_hash="sha3_256:mismatched_root"
    )
    with pytest.raises(ValueError, match="EvidenceRootMismatch"):
        execute_industrial_certification(
            run_id_mismatch, run_store=provider, scenario_data=scen_mismatch
        )

    run_id_empty = "run-decision-only"
    scenario = {
        "id": f"scenario-{run_id_empty}",
        "version": "1.0.0",
        "required_oracles": [],
    }
    scenario_hash = compute_scenario_hash(scenario)
    execution_manifest = ExecutionManifest(
        manifest_id=f"manifest-{run_id_empty}",
        scenario_id=scenario["id"],
        scenario_version=scenario["version"],
        scenario_hash=scenario_hash,
        metadata={"required_oracle_ids": []},
        runtime_config={"required_oracle_ids": [], "execution_mode": "live"},
    )
    provider.create_run(run_id_empty, scenario["id"])
    provider.save_run_manifest(
        run_id_empty,
        {
            "run_id": run_id_empty,
            "execution_manifest": execution_manifest.to_dict(),
            "scenario_data": scenario,
        },
    )
    events = [
        {"event": "run_start", "_seq": 1, "execution_mode": "live"},
        {"event": "session_decision", "_seq": 2, "decision": "PASS", "score": 1.0},
    ]
    provider.append_events(run_id_empty, events)
    exact_lines = provider.get_trace_bytes(run_id_empty).decode("utf-8").splitlines()
    raw_pairs = [(ev, line) for ev, line in zip(events, exact_lines, strict=True)]
    computed_graph = build_evidence_graph_from_events(raw_pairs, required_oracle_ids=[])
    fin = EvaluatorFinalizationRecord(
        finalization_id=f"fin-{run_id_empty}",
        run_id=run_id_empty,
        scenario_id=scenario["id"],
        scenario_version=scenario["version"],
        scenario_hash=scenario_hash,
        execution_manifest_hash=execution_manifest.compute_manifest_hash(),
        evaluator_config_hash="sha3_256:cfg",
        evaluator_identity="eval_kernel",
        required_oracle_ids=[],
        evidence_root_hash=computed_graph["evidence_root_hash"],
        outcome="pass",
        score=1.0,
        terminal_seq=2,
        finalized_at="2026-10-24T00:00:00Z",
    ).sign()
    provider.append_events(
        run_id_empty,
        [{"event": "evaluator_finalization", "_seq": 3, "data": fin.to_dict()}],
    )
    _sync_capture_receipt(provider, run_id_empty)
    with pytest.raises(ValueError, match="DecisionOnlyTrace"):
        execute_industrial_certification(run_id_empty, run_store=provider, scenario_data=scenario)


def test_certification_scenario_resolution_and_validation(provider, monkeypatch):
    run_id = "run-scen-res"
    _seed_run(provider, run_id)

    with pytest.raises(ValueError, match="ScenarioIdMismatch"):
        execute_industrial_certification(
            run_id,
            run_store=provider,
            scenario_data={"id": "mismatched-scenario-id", "version": "1.0.0"},
        )

    run_id_no_scen = "run-no-scen-arg"
    _seed_run(provider, run_id_no_scen)
    res = execute_industrial_certification(run_id_no_scen, run_store=provider, scenario_data=None)
    assert res["certified"] is True

    run_id_unres = "run-unresolvable-scen"
    _seed_run(provider, run_id_unres)
    man = provider.get_manifest(run_id_unres)
    orig_get_manifest = provider.get_manifest
    monkeypatch.setattr(
        provider,
        "get_manifest",
        lambda rid, *a, **k: (
            {
                "run_id": run_id_unres,
                "execution_manifest": man["execution_manifest"],
            }
            if rid == run_id_unres
            else orig_get_manifest(rid, *a, **k)
        ),
    )
    monkeypatch.setattr("eval_runner.loader.load_scenario", lambda *a, **k: None)
    with pytest.raises(ValueError, match="lacks an execution-bound scenario snapshot"):
        execute_industrial_certification(run_id_unres, run_store=provider, scenario_data=None)

    run_id_bad_hash = "run-bad-scen-hash"
    bad_hash_scen = _seed_run(provider, run_id_bad_hash)
    bad_hash_scen = copy.deepcopy(bad_hash_scen)
    bad_hash_scen["description"] = "tampered scenario definition"
    with pytest.raises(ValueError, match="ScenarioHashMismatch"):
        execute_industrial_certification(
            run_id_bad_hash, run_store=provider, scenario_data=bad_hash_scen
        )


def test_certification_manifest_field_validation(provider, monkeypatch):
    run_id = "run-man-val"
    scenario = _seed_run(provider, run_id)
    man = provider.get_manifest(run_id)

    monkeypatch.setattr(
        provider, "get_manifest", lambda *a, **k: {"run_id": run_id, "scenario_data": scenario}
    )
    with pytest.raises(ValueError, match="ExecutionManifestMissing"):
        execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)

    monkeypatch.setattr(
        provider,
        "get_manifest",
        lambda *a, **k: {
            "run_id": run_id,
            "scenario_data": scenario,
            "execution_manifest": {"scope": 12345},
        },
    )
    with pytest.raises(ValueError, match="Invalid provider execution manifest"):
        execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)

    scen_id_man = copy.deepcopy(man)
    scen_id_man["execution_manifest"]["scenario_id"] = "different-scen"
    monkeypatch.setattr(provider, "get_manifest", lambda *a, **k: scen_id_man)
    with pytest.raises(ValueError, match="ManifestScenarioIdMismatch"):
        execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)

    scen_ver_man = copy.deepcopy(man)
    scen_ver_man["execution_manifest"]["scenario_version"] = "9.9.9"
    monkeypatch.setattr(provider, "get_manifest", lambda *a, **k: scen_ver_man)
    with pytest.raises(ValueError, match="ManifestScenarioVersionMismatch"):
        execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)

    scen_h_man = copy.deepcopy(man)
    scen_h_man["execution_manifest"]["scenario_hash"] = "sha3_256:different"
    monkeypatch.setattr(provider, "get_manifest", lambda *a, **k: scen_h_man)
    with pytest.raises(ValueError, match="ManifestScenarioHashMismatch"):
        execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)

    mode_man = copy.deepcopy(man)
    mode_man["execution_manifest"]["runtime_config"]["execution_mode"] = "hybrid"
    monkeypatch.setattr(provider, "get_manifest", lambda *a, **k: mode_man)
    with pytest.raises(ValueError, match="ManifestExecutionModeMismatch"):
        execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)

    cfg_h_man = copy.deepcopy(man)
    cfg_h_man["execution_manifest"]["runtime_config"]["evaluator_config_hash"] = "sha3_256:bad"
    monkeypatch.setattr(provider, "get_manifest", lambda *a, **k: cfg_h_man)
    with pytest.raises(ValueError, match="ManifestEvaluatorConfigHashMismatch"):
        execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)

    man_mismatch = copy.deepcopy(man)
    man_mismatch["execution_manifest"]["manifest_id"] = "manifest-altered-id"
    monkeypatch.setattr(provider, "get_manifest", lambda *a, **k: man_mismatch)
    with pytest.raises(ValueError, match="ManifestHashMismatch"):
        execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)


def test_certification_oracle_inventory_and_reconciliation(provider, monkeypatch):
    run_id = "run-oracle-inv"
    scenario = _seed_run(
        provider,
        run_id,
        manifest_required_oracles=["oracle-1"],
        finalization_required_oracles=["oracle-1", "oracle-extra"],
    )
    with pytest.raises(ValueError, match="ManifestRequiredOracleMismatch"):
        execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)

    run_id_req = "run-req-oracle-mismatch"
    scen_with_steps = {
        "id": f"scenario-{run_id_req}",
        "version": "1.0.0",
        "steps": [{"assertions": [{"oracle_id": "oracle-1"}, {"oracle_id": "oracle-extra"}]}],
    }
    scen_diff = _seed_run(
        provider,
        run_id_req,
        scenario_override=scen_with_steps,
        manifest_required_oracles=["oracle-1"],
        finalization_required_oracles=["oracle-1"],
    )
    with pytest.raises(ValueError, match="RequiredOracleInventoryMismatch"):
        execute_industrial_certification(run_id_req, run_store=provider, scenario_data=scen_diff)

    run_id_block = "run-blocking-mismatch"
    scen_block = _seed_run(
        provider,
        run_id_block,
        extra_events=[
            {
                "event": "assertion_evaluated",
                "assertion": "security_check",
                "passed": False,
            }
        ],
    )
    with pytest.raises(ValueError, match="BlockingAssertionOutcomeMismatch"):
        execute_industrial_certification(run_id_block, run_store=provider, scenario_data=scen_block)


def test_mixed_oracle_declarations_share_execution_and_certification_inventory(provider):
    from eval_runner.runner import compile_required_oracle_ids
    from eval_runner.verifier import VerificationAuthority

    scenario = {
        "id": "mixed-oracles",
        "version": "1.0.0",
        "required_oracles": ["oracle-1"],
        "required_oracle_ids": ["oracle-2"],
        "metadata": {"required_oracles": ["oracle-3"], "required_oracle_ids": ["oracle-4"]},
        "workflow": {
            "nodes": [
                {
                    "id": "n",
                    "success_criteria": [{"oracle_id": "oracle-5", "metric": "generic_accuracy"}],
                }
            ]
        },
    }
    inventory = [f"oracle-{number}" for number in range(1, 6)]
    assert compile_required_oracle_ids(scenario) == inventory
    _seed_run(
        provider,
        "mixed-run",
        scenario_override=scenario,
        required_oracles=inventory,
        extra_events=[
            {
                "event": "oracle_result",
                "resolver": "fixture",
                "oracle_id": oracle,
                "assertion_id": oracle,
                "passed": True,
                "outcome": "PASS",
            }
            for oracle in inventory[1:]
        ],
    )
    issued = execute_industrial_certification(
        "mixed-run", run_store=provider, scenario_data=scenario
    )
    assert issued["certified"] is True
    certificate = issued["manifest"]
    for manifest in (
        certificate["execution_manifest"],
        ExecutionManifest.from_dict(certificate["execution_manifest"]),
    ):
        result = VerificationAuthority.verify_certification_artifact(
            certificate["verification_package"],
            raw_trace_bytes=provider.get_trace_bytes("mixed-run"),
            canonical_manifest=manifest,
            scenario_data=scenario,
        )
        assert result["certified"], result["failures"]


@pytest.mark.parametrize("carrier", ["metadata", "node", "history"])
def test_unsupported_persisted_mutation_cannot_certify(provider, carrier):
    from eval_runner.verifier import VerificationAuthority

    scenario = {"id": "unsupported-fault", "version": "1.0.0", "required_oracles": ["oracle-1"]}
    if carrier == "metadata":
        scenario["metadata"] = {"simulated_race": True}
    elif carrier == "history":
        scenario["metadata"] = {"applied_mutations": [{"type": "duplicate_commit"}]}
    else:
        scenario["workflow"] = {"nodes": [{"id": "n", "concurrent_writers": 2}]}
    _seed_run(provider, "unsupported-run", scenario_override=scenario)
    with pytest.raises(ValueError, match="UnsupportedMutationDelivery"):
        execute_industrial_certification(
            "unsupported-run", run_store=provider, scenario_data=scenario
        )
    raw = provider.get_trace_bytes("unsupported-run")
    certificate = TraceVerifier.sign_trace_bytes(
        raw, run_id="unsupported-run", run_store=provider, execution_mode="live"
    )
    result = VerificationAuthority.verify_certification_artifact(
        certificate["verification_package"],
        raw_trace_bytes=raw,
        canonical_manifest=certificate["execution_manifest"],
        scenario_data=scenario,
    )
    assert result["certified"] is False
    assert any("UnsupportedMutationDelivery" in failure for failure in result["failures"])


def test_certification_commit_failure_and_sealed_state(provider, monkeypatch):
    run_id = "run-commit-fail"
    scenario = _seed_run(provider, run_id)
    orig_commit = provider.commit_certification
    monkeypatch.setattr(provider, "commit_certification", lambda *a, **k: False)
    with pytest.raises(
        RuntimeError, match="RunStorageProvider rejected atomic certification commit"
    ):
        execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)
    assert get_run_lifecycle_state(run_id, run_store=provider) is RunLifecycleState.OPEN
    monkeypatch.setattr(provider, "commit_certification", orig_commit)

    run_id_sealed = "run-sealed-invalid"
    scen_sealed = _seed_run(provider, run_id_sealed)
    execute_industrial_certification(run_id_sealed, run_store=provider, scenario_data=scen_sealed)
    monkeypatch.setattr(TraceVerifier, "verify_trace", lambda *a, **k: False)
    with pytest.raises(ValueError, match="SealedRunCertificateInvalid"):
        execute_industrial_certification(
            run_id_sealed, run_store=provider, scenario_data=scen_sealed
        )


def test_provider_trace_parser_fails_closed_on_malformed_bytes():
    with pytest.raises(ValueError, match="MalformedTraceRecord:1"):
        CertificationService.parse_trace_bytes(b"{not-json}\n", "run-parser-error")


def test_finalization_provider_event_edge_cases(provider, monkeypatch):
    IdentityService._provision_local_identity("eval_kernel")
    fin = EvaluatorFinalizationRecord(
        finalization_id="fin-edges",
        run_id="run-edges",
        scenario_id="scen-1",
        scenario_version="1.0.0",
        scenario_hash="sha3_256:dummy",
        execution_manifest_hash="sha3_256:dummy",
        evaluator_config_hash="sha3_256:dummy",
        evaluator_identity="eval_kernel",
        required_oracle_ids=["o1"],
        evidence_root_hash="sha3_256:dummy",
        outcome="pass",
        score=1.0,
        terminal_seq=1,
        finalized_at="2026-10-24T00:00:00Z",
    ).sign()

    fin_no_id = copy.deepcopy(fin.to_dict())
    fin_no_id["evaluator_identity"] = ""
    with pytest.raises(ValueError, match="mandatory authoritative EvaluatorFinalizationRecord"):
        CertificationService._finalization(
            [{"event": "run_end", "finalization": fin_no_id}], "run-edges"
        )

    orig_from_dict = EvaluatorFinalizationRecord.from_dict
    monkeypatch.setattr(
        EvaluatorFinalizationRecord,
        "from_dict",
        lambda *a, **k: (_ for _ in ()).throw(ValueError("GenericParseValueError")),
    )
    with pytest.raises(ValueError, match="mandatory authoritative EvaluatorFinalizationRecord"):
        CertificationService._finalization(
            [{"event": "evaluator_finalization", "data": fin.to_dict()}], "run-edges"
        )

    monkeypatch.setattr(
        EvaluatorFinalizationRecord,
        "from_dict",
        lambda *a, **k: (_ for _ in ()).throw(TypeError("UnexpectedExceptionType")),
    )
    with pytest.raises(ValueError, match="mandatory authoritative EvaluatorFinalizationRecord"):
        CertificationService._finalization(
            [{"event": "evaluator_finalization", "data": fin.to_dict()}], "run-edges"
        )
    monkeypatch.setattr(EvaluatorFinalizationRecord, "from_dict", orig_from_dict)


def test_provider_trace_bytes_do_not_depend_on_local_projection(provider):
    run_id = "mat-edges"
    provider.create_run(run_id, "scen-mat")
    events = [
        {"event": "run_start", "_seq": 1, "execution_mode": "live"},
        {"event": "run_end", "_seq": 2},
    ]
    provider.append_events(run_id, events)
    trace_bytes = provider.get_trace_bytes(run_id)
    assert trace_bytes is not None
    assert CertificationService.parse_trace_bytes(trace_bytes, run_id) == events


def test_finalization_helper_edge_cases(provider, monkeypatch):
    IdentityService._provision_local_identity("eval_kernel")
    fin = EvaluatorFinalizationRecord(
        finalization_id="fin-hlp-edges",
        run_id="run-hlp-edges",
        scenario_id="scen-1",
        scenario_version="1.0.0",
        scenario_hash="sha3_256:dummy",
        execution_manifest_hash="sha3_256:dummy",
        evaluator_config_hash="sha3_256:dummy",
        evaluator_identity="eval_kernel",
        required_oracle_ids=["o1"],
        evidence_root_hash="sha3_256:dummy",
        outcome="pass",
        score=1.0,
        terminal_seq=1,
        finalized_at="2026-10-24T00:00:00Z",
    ).sign()

    evs_top = [
        {"event": "run_start"},
        {"event": "run_end", "finalization": fin.to_dict()},
    ]
    res = CertificationService._finalization(evs_top, "run-hlp-edges")
    assert res.finalization_id == "fin-hlp-edges"

    fin_no_id = copy.deepcopy(fin.to_dict())
    fin_no_id["evaluator_identity"] = ""
    evs_no_id = [
        {"event": "run_start"},
        {"event": "evaluator_finalization", "data": fin_no_id},
    ]
    with pytest.raises(ValueError, match="mandatory authoritative EvaluatorFinalizationRecord"):
        CertificationService._finalization(evs_no_id, "run-hlp-edges")

    orig_pub = IdentityService.get_public_key
    monkeypatch.setattr(
        IdentityService,
        "get_public_key",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("KMS connection refused")),
    )
    with pytest.raises(ValueError, match="mandatory authoritative EvaluatorFinalizationRecord"):
        CertificationService._finalization(evs_top, "run-hlp-edges")
    monkeypatch.setattr(IdentityService, "get_public_key", orig_pub)

    orig_from_dict = EvaluatorFinalizationRecord.from_dict
    monkeypatch.setattr(
        EvaluatorFinalizationRecord,
        "from_dict",
        lambda *a, **k: (_ for _ in ()).throw(ValueError("FinalizationRunIdMismatch")),
    )
    with pytest.raises(ValueError, match="FinalizationRunIdMismatch"):
        CertificationService._finalization(evs_top, "run-hlp-edges")
    monkeypatch.setattr(EvaluatorFinalizationRecord, "from_dict", orig_from_dict)


def test_read_run_truth_level_edge_cases(provider):
    class ExplodingRunStore:
        def get_run(self, *a, **k):
            raise RuntimeError("Database error")

    assert CertificationService.read_run_truth_level(
        "run-db-err", run_store=ExplodingRunStore()
    ) == (None, False)


@pytest.mark.trust_root("provisioning")
def test_extract_computed_run_outcome_edge_cases():

    IdentityService._provision_local_identity("eval_kernel")
    fin = EvaluatorFinalizationRecord(
        finalization_id="fin-out-edges",
        run_id="run-out-edges",
        scenario_id="scen-1",
        scenario_version="1.0.0",
        scenario_hash="sha3_256:dummy",
        execution_manifest_hash="sha3_256:dummy",
        evaluator_config_hash="sha3_256:dummy",
        evaluator_identity="eval_kernel",
        required_oracle_ids=["o1"],
        evidence_root_hash="sha3_256:dummy",
        outcome="pass",
        score=1.0,
        terminal_seq=1,
        finalized_at="2026-10-24T00:00:00Z",
    ).sign()

    ev_multi = [
        {"event": "evaluator_finalization", "data": fin.to_dict()},
        {"event": "evaluator_finalization", "data": fin.to_dict()},
    ]
    assert CertificationService.extract_computed_run_outcome(events=ev_multi) == (
        "inconclusive",
        0.0,
    )

    ev_bad_payload = [{"event": "run_end", "finalization": 12345}]
    assert CertificationService.extract_computed_run_outcome(events=ev_bad_payload) == (
        "inconclusive",
        0.0,
    )

    ev_conflict = [
        {"event": "evaluator_finalization", "data": fin.to_dict()},
        {"event": "session_decision", "data": {"status": "fail"}},
    ]
    assert CertificationService.extract_computed_run_outcome(events=ev_conflict) == (
        "inconclusive",
        0.0,
    )

    ev_invalid_terminal = [{"event": "session_decision", "data": {"status": "evaluation_invalid"}}]
    assert CertificationService.extract_computed_run_outcome(events=ev_invalid_terminal) == (
        "fail",
        0.0,
    )


def test_execute_industrial_certification_requires_explicit_store_and_keeps_metadata(provider):
    run_id = "run-unspec-store"
    scenario = _seed_run(provider, run_id, agent_id="agent-unit-007", model="gemini-2.5-pro")

    with pytest.raises(ValueError, match="RunStorageProviderBindingRequired"):
        execute_industrial_certification(run_id, scenario_data=scenario)

    res = execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)
    assert res["certified"] is True
    assert res["manifest"]["metadata"]["agent_id"] == "agent-unit-007"
    assert res["manifest"]["metadata"]["model"] == "gemini-2.5-pro"


def test_execute_industrial_certification_direct_provenance_and_oracle_reconciliation(
    provider, monkeypatch
):
    run_id = "run-prov-violation"
    scenario = _seed_run(provider, run_id)
    events = provider.get_events(run_id)
    fin_rec = next(e["data"] for e in events if e.get("event") == "evaluator_finalization")
    ev_root = fin_rec["evidence_root_hash"]

    import agentv_runtime.evidence_graph

    orig_build = agentv_runtime.evidence_graph.build_evidence_graph_from_events
    monkeypatch.setattr(
        agentv_runtime.evidence_graph,
        "build_evidence_graph_from_events",
        lambda *a, **k: {
            "evidence_root_hash": ev_root,
            "is_complete_provenance": False,
            "total_nodes": 5,
        },
    )
    with pytest.raises(ValueError, match="DirectProvenanceViolation"):
        execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)
    monkeypatch.setattr(
        agentv_runtime.evidence_graph, "build_evidence_graph_from_events", orig_build
    )

    run_id_unknown_field = "run-unknown-manifest-field"
    scen_unknown = _seed_run(provider, run_id_unknown_field)
    man = provider.get_manifest(run_id_unknown_field)
    bad_manifest = copy.deepcopy(man)
    bad_manifest["execution_manifest"]["unrecognized_field_xyz"] = True
    monkeypatch.setattr(provider, "get_manifest", lambda *a, **k: bad_manifest)
    with pytest.raises(ValueError, match="ExecutionManifestUnknownFields"):
        execute_industrial_certification(
            run_id_unknown_field, run_store=provider, scenario_data=scen_unknown
        )


def test_execute_industrial_certification_scenario_resolution_sources(provider, monkeypatch):
    run_id_data = "run-scen-data-field"
    scenario = {
        "id": f"scenario-{run_id_data}",
        "version": "1.0.0",
        "required_oracles": ["oracle-1"],
    }
    scen_hash = compute_scenario_hash(scenario)
    execution_manifest = ExecutionManifest(
        manifest_id=f"manifest-{run_id_data}",
        scenario_id=scenario["id"],
        scenario_version=scenario["version"],
        scenario_hash=scen_hash,
        metadata={"required_oracle_ids": ["oracle-1"]},
        runtime_config={"required_oracle_ids": ["oracle-1"], "execution_mode": "live"},
    )
    provider.create_run(run_id_data, scenario["id"])
    provider.save_run_manifest(
        run_id_data,
        {
            "run_id": run_id_data,
            "execution_manifest": execution_manifest.to_dict(),
        },
    )
    events = [
        {
            "event": "run_start",
            "_seq": 1,
            "execution_mode": "live",
            "data": {"scenario_data": scenario},
        },
        {
            "event": "oracle_result",
            "resolver": "fixture",
            "_seq": 2,
            "oracle_id": "oracle-1",
            "passed": True,
            "outcome": "PASS",
        },
        {"event": "session_decision", "_seq": 3, "decision": "PASS", "score": 1.0},
    ]
    provider.append_events(run_id_data, events)
    exact_lines = provider.get_trace_bytes(run_id_data).decode("utf-8").splitlines()
    graph = build_evidence_graph_from_events(
        [(ev, line) for ev, line in zip(events, exact_lines, strict=True)],
        required_oracle_ids=["oracle-1"],
    )
    fin = EvaluatorFinalizationRecord(
        finalization_id=f"fin-{run_id_data}",
        run_id=run_id_data,
        scenario_id=scenario["id"],
        scenario_version=scenario["version"],
        scenario_hash=scen_hash,
        execution_manifest_hash=execution_manifest.compute_manifest_hash(),
        evaluator_config_hash="sha3_256:cfg",
        evaluator_identity="eval_kernel",
        required_oracle_ids=["oracle-1"],
        evidence_root_hash=graph["evidence_root_hash"],
        outcome="pass",
        score=1.0,
        terminal_seq=3,
        finalized_at="2026-10-24T00:00:00Z",
    ).sign()
    provider.append_events(
        run_id_data,
        [{"event": "evaluator_finalization", "_seq": 4, "data": fin.to_dict()}],
    )
    _sync_capture_receipt(provider, run_id_data)
    res = execute_industrial_certification(run_id_data, run_store=provider, scenario_data=None)
    assert res["certified"] is True

    run_id_loader = "run-scen-loader-list"
    scenario_loader = {
        "id": f"scenario-{run_id_loader}",
        "version": "1.0.0",
        "required_oracles": ["oracle-1"],
    }
    scen_hash_l = compute_scenario_hash(scenario_loader)
    exec_man_l = ExecutionManifest(
        manifest_id=f"manifest-{run_id_loader}",
        scenario_id=scenario_loader["id"],
        scenario_version=scenario_loader["version"],
        scenario_hash=scen_hash_l,
        metadata={"required_oracle_ids": ["oracle-1"]},
        runtime_config={"required_oracle_ids": ["oracle-1"], "execution_mode": "live"},
    )
    provider.create_run(run_id_loader, scenario_loader["id"])
    provider.save_run_manifest(
        run_id_loader,
        {
            "run_id": run_id_loader,
            "execution_manifest": exec_man_l.to_dict(),
        },
    )
    events_l = [
        {"event": "run_start", "_seq": 1, "execution_mode": "live"},
        {
            "event": "oracle_result",
            "resolver": "fixture",
            "_seq": 2,
            "oracle_id": "oracle-1",
            "passed": True,
            "outcome": "PASS",
        },
        {"event": "session_decision", "_seq": 3, "decision": "PASS", "score": 1.0},
    ]
    provider.append_events(run_id_loader, events_l)
    exact_lines_l = provider.get_trace_bytes(run_id_loader).decode("utf-8").splitlines()
    graph_l = build_evidence_graph_from_events(
        [(ev, line) for ev, line in zip(events_l, exact_lines_l, strict=True)],
        required_oracle_ids=["oracle-1"],
    )
    fin_l = EvaluatorFinalizationRecord(
        finalization_id=f"fin-{run_id_loader}",
        run_id=run_id_loader,
        scenario_id=scenario_loader["id"],
        scenario_version=scenario_loader["version"],
        scenario_hash=scen_hash_l,
        execution_manifest_hash=exec_man_l.compute_manifest_hash(),
        evaluator_config_hash="sha3_256:cfg",
        evaluator_identity="eval_kernel",
        required_oracle_ids=["oracle-1"],
        evidence_root_hash=graph_l["evidence_root_hash"],
        outcome="pass",
        score=1.0,
        terminal_seq=3,
        finalized_at="2026-10-24T00:00:00Z",
    ).sign()
    provider.append_events(
        run_id_loader,
        [{"event": "evaluator_finalization", "_seq": 4, "data": fin_l.to_dict()}],
    )
    _sync_capture_receipt(provider, run_id_loader)
    monkeypatch.setattr("eval_runner.loader.load_scenario", lambda *a, **k: [scenario_loader])
    with pytest.raises(ValueError, match="lacks an execution-bound scenario snapshot"):
        execute_industrial_certification(run_id_loader, run_store=provider, scenario_data=None)


def test_execute_industrial_certification_missing_required_oracles(provider):
    run_id = "run-missing-oracles"
    scenario = {
        "id": f"scenario-{run_id}",
        "version": "1.0.0",
        "required_oracles": ["oracle-1", "oracle-unexecuted"],
    }
    scen_hash = compute_scenario_hash(scenario)
    exec_man = ExecutionManifest(
        manifest_id=f"manifest-{run_id}",
        scenario_id=scenario["id"],
        scenario_version=scenario["version"],
        scenario_hash=scen_hash,
        metadata={"required_oracle_ids": ["oracle-1", "oracle-unexecuted"]},
        runtime_config={
            "required_oracle_ids": ["oracle-1", "oracle-unexecuted"],
            "execution_mode": "live",
        },
    )
    provider.create_run(run_id, scenario["id"])
    provider.save_run_manifest(
        run_id,
        {
            "run_id": run_id,
            "execution_manifest": exec_man.to_dict(),
            "scenario_data": scenario,
        },
    )
    events = [
        {"event": "run_start", "_seq": 1, "execution_mode": "live"},
        {
            "event": "oracle_result",
            "resolver": "fixture",
            "_seq": 2,
            "oracle_id": "oracle-1",
            "passed": True,
            "outcome": "PASS",
        },
        {"event": "session_decision", "_seq": 3, "decision": "PASS", "score": 1.0},
    ]
    provider.append_events(run_id, events)
    exact_lines = provider.get_trace_bytes(run_id).decode("utf-8").splitlines()
    graph = build_evidence_graph_from_events(
        [(ev, line) for ev, line in zip(events, exact_lines, strict=True)],
        required_oracle_ids=["oracle-1", "oracle-unexecuted"],
    )
    fin = EvaluatorFinalizationRecord(
        finalization_id=f"fin-{run_id}",
        run_id=run_id,
        scenario_id=scenario["id"],
        scenario_version=scenario["version"],
        scenario_hash=scen_hash,
        execution_manifest_hash=exec_man.compute_manifest_hash(),
        evaluator_config_hash="sha3_256:cfg",
        evaluator_identity="eval_kernel",
        required_oracle_ids=["oracle-1", "oracle-unexecuted"],
        evidence_root_hash=graph["evidence_root_hash"],
        outcome="pass",
        score=1.0,
        terminal_seq=3,
        finalized_at="2026-10-24T00:00:00Z",
    ).sign()
    provider.append_events(
        run_id,
        [{"event": "evaluator_finalization", "_seq": 4, "data": fin.to_dict()}],
    )
    _sync_capture_receipt(provider, run_id)
    with pytest.raises(ValueError, match="MissingRequiredOracles"):
        execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)


@pytest.mark.parametrize("summary_projection", [False, True])
def test_execute_industrial_certification_oracle_result_formats(provider, summary_projection):
    run_id = "run-oracle-formats"
    scenario = {
        "id": f"scenario-{run_id}",
        "version": "1.0.0",
        "required_oracles": ["o-res", "m-res", "a-res"],
    }
    scen_hash = compute_scenario_hash(scenario)
    exec_man = ExecutionManifest(
        manifest_id=f"manifest-{run_id}",
        scenario_id=scenario["id"],
        scenario_version=scenario["version"],
        scenario_hash=scen_hash,
        metadata={"required_oracle_ids": ["o-res", "m-res", "a-res"]},
        runtime_config={
            "required_oracle_ids": ["o-res", "m-res", "a-res"],
            "execution_mode": "live",
        },
    )
    provider.create_run(run_id, scenario["id"])
    provider.save_run_manifest(
        run_id,
        {
            "run_id": run_id,
            "execution_manifest": exec_man.to_dict(),
            "scenario_data": scenario,
        },
    )
    events = [
        {"event": "run_start", "_seq": 1, "execution_mode": "live"},
        {
            "event": "oracle_result",
            "resolver": "fixture",
            "_seq": 2,
            "oracle_id": "o-res",
            "passed": True,
            "outcome": "PASS",
            "data": {
                "oracle_results": [
                    {"oracle_id": "o-res", "passed": True, "outcome": "PASS", "resolver": "fixture"}
                ],
                "executed_oracle_results": [
                    {"metric": "m-res", "passed": True, "outcome": "PASS", "resolver": "fixture"},
                    {
                        "assertion": "a-res",
                        "passed": True,
                        "outcome": "PASS",
                        "resolver": "fixture",
                    },
                ],
            },
        },
        {
            "event": "oracle_result",
            "resolver": "fixture",
            "_seq": 3,
            "metric": "m-res",
            "passed": True,
            "outcome": "PASS",
        },
        {
            "event": "oracle_result",
            "resolver": "fixture",
            "_seq": 4,
            "assertion": "a-res",
            "passed": True,
            "outcome": "PASS",
        },
        {"event": "session_decision", "_seq": 5, "decision": "PASS", "score": 1.0},
    ]
    if not summary_projection:
        events[1].pop("data")
    provider.append_events(run_id, events)
    exact_lines = provider.get_trace_bytes(run_id).decode("utf-8").splitlines()
    graph = build_evidence_graph_from_events(
        [(ev, line) for ev, line in zip(events, exact_lines, strict=True)],
        required_oracle_ids=["o-res", "m-res", "a-res"],
    )
    fin = EvaluatorFinalizationRecord(
        finalization_id=f"fin-{run_id}",
        run_id=run_id,
        scenario_id=scenario["id"],
        scenario_version=scenario["version"],
        scenario_hash=scen_hash,
        execution_manifest_hash=exec_man.compute_manifest_hash(),
        evaluator_config_hash="sha3_256:cfg",
        evaluator_identity="eval_kernel",
        required_oracle_ids=["o-res", "m-res", "a-res"],
        evidence_root_hash=graph["evidence_root_hash"],
        outcome="pass",
        score=1.0,
        terminal_seq=5,
        finalized_at="2026-10-24T00:00:00Z",
    ).sign()
    provider.append_events(
        run_id,
        [{"event": "evaluator_finalization", "_seq": 6, "data": fin.to_dict()}],
    )
    _sync_capture_receipt(provider, run_id)
    if summary_projection:
        with pytest.raises(ValueError, match="UngroundedPackagedOracle"):
            execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)
        assert get_run_lifecycle_state(run_id, run_store=provider) == RunLifecycleState.OPEN
    else:
        res = execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)
        assert res["certified"] is True


def test_finalization_split_data_and_ev_mappings(provider):
    IdentityService._provision_local_identity("eval_kernel")
    fin = EvaluatorFinalizationRecord(
        finalization_id="fin-split",
        run_id="run-split",
        scenario_id="scen-1",
        scenario_version="1.0.0",
        scenario_hash="sha3_256:dummy",
        execution_manifest_hash="sha3_256:dummy",
        evaluator_config_hash="sha3_256:dummy",
        evaluator_identity="eval_kernel",
        required_oracle_ids=["o1"],
        evidence_root_hash="sha3_256:dummy",
        outcome="pass",
        score=1.0,
        terminal_seq=1,
        finalized_at="2026-10-24T00:00:00Z",
    ).sign()

    evs_split = [
        {"event": "run_start"},
        {"event": "run_end", "data": {"duration": 10}, "finalization": fin.to_dict()},
    ]
    res_split = CertificationService._finalization(evs_split, "run-split")
    assert res_split.finalization_id == "fin-split"

    evs_no_fin_in_end = [
        {"event": "run_start"},
        {"event": "run_end", "data": {"duration": 10}},
    ]
    with pytest.raises(
        ValueError, match="missing mandatory authoritative EvaluatorFinalizationRecord"
    ):
        CertificationService._finalization(evs_no_fin_in_end, "run-no-fin")

    with pytest.raises(
        ValueError, match="missing mandatory authoritative EvaluatorFinalizationRecord"
    ):
        CertificationService._finalization(evs_no_fin_in_end, "run-no-fin")


def test_extract_computed_run_outcome_terminal_and_run_end_variations(provider):
    IdentityService._provision_local_identity("eval_kernel")
    fin = EvaluatorFinalizationRecord(
        finalization_id="fin-run-end-var",
        run_id="run-var",
        scenario_id="scen-1",
        scenario_version="1.0.0",
        scenario_hash="sha3_256:dummy",
        execution_manifest_hash="sha3_256:dummy",
        evaluator_config_hash="sha3_256:dummy",
        evaluator_identity="eval_kernel",
        required_oracle_ids=["o1"],
        evidence_root_hash="sha3_256:dummy",
        outcome="pass",
        score=1.0,
        terminal_seq=1,
        finalized_at="2026-10-24T00:00:00Z",
    ).sign()

    ev_data = [{"event": "run_end", "data": {"finalization": fin.to_dict()}}]
    assert CertificationService.extract_computed_run_outcome(events=ev_data) == ("pass", 1.0)

    ev_top = [{"event": "run_end", "finalization": fin.to_dict()}]
    assert CertificationService.extract_computed_run_outcome(events=ev_top) == ("pass", 1.0)

    ev_conflict_preceding = [
        {"event": "session_decision", "data": {"status": "fail"}},
        {"event": "evaluator_finalization", "data": fin.to_dict()},
    ]
    assert CertificationService.extract_computed_run_outcome(events=ev_conflict_preceding) == (
        "inconclusive",
        0.0,
    )


def test_execute_industrial_certification_post_finalization_noise(provider):
    run_id = "run-post-fin-noise"
    scenario = _seed_run(provider, run_id)
    provider.append_events(run_id, [{"event": "run_end", "_seq": 5, "data": {"status": "noise"}}])
    _sync_capture_receipt(provider, run_id)
    with pytest.raises(ValueError, match="has inconclusive outcome"):
        execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)


def test_execute_industrial_certification_terminal_seq_zero(provider):
    run_id = "run-terminal-seq-zero"
    scenario = _seed_run(provider, run_id, terminal_seq=0)
    with pytest.raises(ValueError, match="TerminalSequenceMismatch"):
        execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)


def test_execute_industrial_certification_scenario_in_event_root(provider):
    run_id = "run-scen-ev-root"
    scenario = {
        "id": f"scenario-{run_id}",
        "version": "1.0.0",
        "required_oracles": ["oracle-1"],
    }
    scen_hash = compute_scenario_hash(scenario)
    exec_man = ExecutionManifest(
        manifest_id=f"manifest-{run_id}",
        scenario_id=scenario["id"],
        scenario_version=scenario["version"],
        scenario_hash=scen_hash,
        metadata={"required_oracle_ids": ["oracle-1"]},
        runtime_config={"required_oracle_ids": ["oracle-1"], "execution_mode": "live"},
    )
    provider.create_run(run_id, scenario["id"])
    provider.save_run_manifest(
        run_id,
        {
            "run_id": run_id,
            "execution_manifest": exec_man.to_dict(),
            "scenario_data": scenario,
        },
    )
    events = [
        {"event": "run_start", "_seq": 1, "execution_mode": "live", "scenario_data": scenario},
        {
            "event": "oracle_result",
            "resolver": "fixture",
            "_seq": 2,
            "oracle_id": "oracle-1",
            "passed": True,
            "outcome": "PASS",
        },
        {"event": "session_decision", "_seq": 3, "decision": "PASS", "score": 1.0},
    ]
    provider.append_events(run_id, events)
    exact_lines = provider.get_trace_bytes(run_id).decode("utf-8").splitlines()
    graph = build_evidence_graph_from_events(
        [(ev, raw_line) for ev, raw_line in zip(events, exact_lines, strict=True)],
        required_oracle_ids=["oracle-1"],
    )
    fin = EvaluatorFinalizationRecord(
        finalization_id=f"fin-{run_id}",
        run_id=run_id,
        scenario_id=scenario["id"],
        scenario_version=scenario["version"],
        scenario_hash=scen_hash,
        execution_manifest_hash=exec_man.compute_manifest_hash(),
        evaluator_config_hash="sha3_256:cfg",
        evaluator_identity="eval_kernel",
        required_oracle_ids=["oracle-1"],
        evidence_root_hash=graph["evidence_root_hash"],
        outcome="pass",
        score=1.0,
        terminal_seq=3,
        finalized_at="2026-10-24T00:00:00Z",
    ).sign()
    provider.append_events(
        run_id, [{"event": "evaluator_finalization", "_seq": 4, "data": fin.to_dict()}]
    )
    _sync_capture_receipt(provider, run_id)
    res = execute_industrial_certification(run_id, run_store=provider, scenario_data=None)
    assert res["certified"] is True


def test_execute_industrial_certification_loader_mapping_and_exception(provider, monkeypatch):
    run_id_map = "run-scen-loader-map"
    scenario = {
        "id": f"scenario-{run_id_map}",
        "version": "1.0.0",
        "required_oracles": ["oracle-1"],
    }
    scen_hash = compute_scenario_hash(scenario)
    exec_man = ExecutionManifest(
        manifest_id=f"manifest-{run_id_map}",
        scenario_id=scenario["id"],
        scenario_version=scenario["version"],
        scenario_hash=scen_hash,
        metadata={"required_oracle_ids": ["oracle-1"]},
        runtime_config={"required_oracle_ids": ["oracle-1"], "execution_mode": "live"},
    )
    provider.create_run(run_id_map, scenario["id"])
    provider.save_run_manifest(
        run_id_map, {"run_id": run_id_map, "execution_manifest": exec_man.to_dict()}
    )
    events = [
        {"event": "run_start", "_seq": 1, "execution_mode": "live"},
        {
            "event": "oracle_result",
            "resolver": "fixture",
            "_seq": 2,
            "oracle_id": "oracle-1",
            "passed": True,
            "outcome": "PASS",
        },
        {"event": "session_decision", "_seq": 3, "decision": "PASS", "score": 1.0},
    ]
    provider.append_events(run_id_map, events)
    exact_lines = provider.get_trace_bytes(run_id_map).decode("utf-8").splitlines()
    graph = build_evidence_graph_from_events(
        [(ev, raw_line) for ev, raw_line in zip(events, exact_lines, strict=True)],
        required_oracle_ids=["oracle-1"],
    )
    fin = EvaluatorFinalizationRecord(
        finalization_id=f"fin-{run_id_map}",
        run_id=run_id_map,
        scenario_id=scenario["id"],
        scenario_version=scenario["version"],
        scenario_hash=scen_hash,
        execution_manifest_hash=exec_man.compute_manifest_hash(),
        evaluator_config_hash="sha3_256:cfg",
        evaluator_identity="eval_kernel",
        required_oracle_ids=["oracle-1"],
        evidence_root_hash=graph["evidence_root_hash"],
        outcome="pass",
        score=1.0,
        terminal_seq=3,
        finalized_at="2026-10-24T00:00:00Z",
    ).sign()
    provider.append_events(
        run_id_map, [{"event": "evaluator_finalization", "_seq": 4, "data": fin.to_dict()}]
    )
    _sync_capture_receipt(provider, run_id_map)

    monkeypatch.setattr("eval_runner.loader.load_scenario", lambda *a, **k: scenario)
    with pytest.raises(ValueError, match="lacks an execution-bound scenario snapshot"):
        execute_industrial_certification(run_id_map, run_store=provider, scenario_data=None)

    run_id_list = "run-scen-loader-list"
    exec_man_list = ExecutionManifest(
        manifest_id=f"manifest-{run_id_list}",
        scenario_id=scenario["id"],
        scenario_version=scenario["version"],
        scenario_hash=scen_hash,
        metadata={"required_oracle_ids": ["oracle-1"]},
        runtime_config={"required_oracle_ids": ["oracle-1"], "execution_mode": "live"},
    )
    provider.create_run(run_id_list, scenario["id"])
    provider.save_run_manifest(
        run_id_list, {"run_id": run_id_list, "execution_manifest": exec_man_list.to_dict()}
    )
    events_list = [
        {"event": "run_start", "_seq": 1, "execution_mode": "live"},
        {
            "event": "oracle_result",
            "resolver": "fixture",
            "_seq": 2,
            "oracle_id": "oracle-1",
            "passed": True,
            "outcome": "PASS",
        },
        {"event": "session_decision", "_seq": 3, "decision": "PASS", "score": 1.0},
    ]
    provider.append_events(run_id_list, events_list)
    exact_lines_list = provider.get_trace_bytes(run_id_list).decode("utf-8").splitlines()
    graph_list = build_evidence_graph_from_events(
        [(ev, raw_line) for ev, raw_line in zip(events_list, exact_lines_list, strict=True)],
        required_oracle_ids=["oracle-1"],
    )
    fin_list = EvaluatorFinalizationRecord(
        finalization_id=f"fin-{run_id_list}",
        run_id=run_id_list,
        scenario_id=scenario["id"],
        scenario_version=scenario["version"],
        scenario_hash=scen_hash,
        execution_manifest_hash=exec_man_list.compute_manifest_hash(),
        evaluator_config_hash="sha3_256:cfg",
        evaluator_identity="eval_kernel",
        required_oracle_ids=["oracle-1"],
        evidence_root_hash=graph_list["evidence_root_hash"],
        outcome="pass",
        score=1.0,
        terminal_seq=3,
        finalized_at="2026-10-24T00:00:00Z",
    ).sign()
    provider.append_events(
        run_id_list, [{"event": "evaluator_finalization", "_seq": 4, "data": fin_list.to_dict()}]
    )
    _sync_capture_receipt(provider, run_id_list)
    monkeypatch.setattr("eval_runner.loader.load_scenario", lambda *a, **k: [scenario])
    with pytest.raises(ValueError, match="lacks an execution-bound scenario snapshot"):
        execute_industrial_certification(run_id_list, run_store=provider, scenario_data=None)

    run_id_fail = "run-scen-loader-fail"
    exec_man_fail = ExecutionManifest(
        manifest_id=f"manifest-{run_id_fail}",
        scenario_id=scenario["id"],
        scenario_version=scenario["version"],
        scenario_hash=scen_hash,
        metadata={"required_oracle_ids": ["oracle-1"]},
        runtime_config={"required_oracle_ids": ["oracle-1"], "execution_mode": "live"},
    )
    provider.create_run(run_id_fail, scenario["id"])
    provider.save_run_manifest(
        run_id_fail, {"run_id": run_id_fail, "execution_manifest": exec_man_fail.to_dict()}
    )
    events_fail = [
        {"event": "run_start", "_seq": 1, "execution_mode": "live"},
        {
            "event": "oracle_result",
            "resolver": "fixture",
            "_seq": 2,
            "oracle_id": "oracle-1",
            "passed": True,
            "outcome": "PASS",
        },
        {"event": "session_decision", "_seq": 3, "decision": "PASS", "score": 1.0},
    ]
    provider.append_events(run_id_fail, events_fail)
    exact_lines_fail = provider.get_trace_bytes(run_id_fail).decode("utf-8").splitlines()
    graph_fail = build_evidence_graph_from_events(
        [(ev, raw_line) for ev, raw_line in zip(events_fail, exact_lines_fail, strict=True)],
        required_oracle_ids=["oracle-1"],
    )
    fin_fail = EvaluatorFinalizationRecord(
        finalization_id=f"fin-{run_id_fail}",
        run_id=run_id_fail,
        scenario_id=scenario["id"],
        scenario_version=scenario["version"],
        scenario_hash=scen_hash,
        execution_manifest_hash=exec_man_fail.compute_manifest_hash(),
        evaluator_config_hash="sha3_256:cfg",
        evaluator_identity="eval_kernel",
        required_oracle_ids=["oracle-1"],
        evidence_root_hash=graph_fail["evidence_root_hash"],
        outcome="pass",
        score=1.0,
        terminal_seq=3,
        finalized_at="2026-10-24T00:00:00Z",
    ).sign()
    provider.append_events(
        run_id_fail, [{"event": "evaluator_finalization", "_seq": 4, "data": fin_fail.to_dict()}]
    )
    _sync_capture_receipt(provider, run_id_fail)

    monkeypatch.setattr(
        "eval_runner.loader.load_scenario",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("Loader failure")),
    )
    with pytest.raises(ValueError, match="lacks an execution-bound scenario snapshot"):
        execute_industrial_certification(run_id_fail, run_store=provider, scenario_data=None)


def test_execute_industrial_certification_extended_trace_and_oracle_edge_cases(provider):
    run_id = "run-trace-oracle-edges"
    scenario = {
        "id": "scenario-trace-oracle-edges",
        "version": "1.0.0",
        "required_oracles": ["oracle-1"],
    }
    scen_hash = compute_scenario_hash(scenario)
    exec_man = ExecutionManifest(
        manifest_id=f"manifest-{run_id}",
        scenario_id=scenario["id"],
        scenario_version=scenario["version"],
        scenario_hash=scen_hash,
        metadata={"required_oracle_ids": ["oracle-1"]},
        runtime_config={"required_oracle_ids": ["oracle-1"], "execution_mode": "live"},
    )
    provider.create_run(run_id, scenario["id"])
    provider.save_run_manifest(
        run_id,
        {
            "run_id": run_id,
            "execution_manifest": exec_man.to_dict(),
            "scenario_data": scenario,
        },
    )

    events = [
        {"event": "run_start", "_seq": 1, "execution_mode": "live"},
        {
            "event": "oracle_result",
            "resolver": "fixture",
            "_seq": 2,
            "oracle_id": "oracle-1",
            "passed": True,
            "outcome": "PASS",
        },
        {
            "event": "step",
            "_seq": 3,
            "data": {"oracle_results": [123, {}]},
        },
        {
            "event": "oracle_result",
            "resolver": "fixture",
            "_seq": 4,
            "data": {},
        },
        {"event": "session_decision", "_seq": 5, "decision": "PASS", "score": 1.0},
    ]
    provider.append_events(run_id, events)

    # Insert empty lines into trace file on disk to test whitespace line filtering
    trace_path = provider._resolve_trace_file(run_id)
    with open(trace_path, "a", encoding="utf-8") as f:
        f.write("\n   \n\n")

    exact_lines = [
        line_item
        for line_item in provider.get_trace_bytes(run_id).decode("utf-8").splitlines()
        if line_item.strip()
    ]
    graph = build_evidence_graph_from_events(
        [(ev, raw_line) for ev, raw_line in zip(events, exact_lines, strict=True)],
        required_oracle_ids=["oracle-1"],
    )
    fin = EvaluatorFinalizationRecord(
        finalization_id=f"fin-{run_id}",
        run_id=run_id,
        scenario_id=scenario["id"],
        scenario_version=scenario["version"],
        scenario_hash=scen_hash,
        execution_manifest_hash=exec_man.compute_manifest_hash(),
        evaluator_config_hash="sha3_256:cfg",
        evaluator_identity="eval_kernel",
        required_oracle_ids=["oracle-1"],
        evidence_root_hash=graph["evidence_root_hash"],
        outcome="pass",
        score=1.0,
        terminal_seq=5,
        finalized_at="2026-10-24T00:00:00Z",
    ).sign()

    provider.append_events(
        run_id, [{"event": "evaluator_finalization", "_seq": 6, "data": fin.to_dict()}]
    )
    _sync_capture_receipt(provider, run_id)

    with pytest.raises(CertificationFailedError, match="MalformedOracleResult"):
        execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)
    assert get_run_lifecycle_state(run_id, run_store=provider) == RunLifecycleState.OPEN


def test_execute_industrial_certification_sealed_state_exception_branch(provider, monkeypatch):
    run_id = "run-sealed-ex-branch"
    scenario = _seed_run(provider, run_id)
    orig_commit = provider.commit_certification

    def commit_then_raise(*a, **k):
        orig_commit(*a, **k)
        raise RuntimeError("Post-commit failure")

    monkeypatch.setattr(provider, "commit_certification", commit_then_raise)
    with pytest.raises(RuntimeError, match="Post-commit failure"):
        execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)
    assert get_run_lifecycle_state(run_id, run_store=provider) is RunLifecycleState.SEALED
    monkeypatch.setattr(provider, "commit_certification", orig_commit)


def test_certification_provider_contract_suite(provider, monkeypatch):
    """Provider contract suite for certification guarantees.

    Verifies:
    1. provider==verified==signed==package byte equality across boundaries.
    2. Sealed retry: idempotent return without re-certifying or mutating.
    3. No-unseal: appending events to a sealed run raises PermissionError (WORM retention).
    4. Pre-seal rollback: failure before commit rolls lifecycle state back to OPEN.
    """
    import hashlib

    # 1. Byte Equality & Authoritative Certification
    run_id = "contract-byte-equality-run"
    scenario = _seed_run(provider, run_id, outcome="pass", mode="live")

    provider_trace_bytes = provider.get_trace_bytes(run_id)
    assert provider_trace_bytes is not None
    assert len(provider_trace_bytes) > 0

    res = execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)
    assert res["certified"] is True
    manifest = res["manifest"]
    pkg = res["verification_package"]

    # Byte equality checks:
    expected_hash = hashlib.sha3_256(provider_trace_bytes).hexdigest()
    assert manifest["trace_hash"] == expected_hash
    assert pkg["trace_hash"] == expected_hash
    assert pkg["trace_seal"]["trace_digest"] == expected_hash

    assert (
        TraceVerifier.verify_trace(
            provider_trace_bytes,
            manifest,
            run_store=provider,
            scenario_data=scenario,
        )
        is True
    )

    from eval_runner.verifier import VerificationAuthority

    events = [
        json.loads(line)
        for line in provider_trace_bytes.decode("utf-8").splitlines()
        if line.strip()
    ]
    pkg_verif = VerificationAuthority.verify_package_artifacts(
        package=pkg,
        raw_trace_bytes=provider_trace_bytes,
        raw_trace_events=events,
        canonical_manifest=manifest.get("execution_manifest") or manifest,
        scenario_data=scenario,
    )
    assert pkg_verif["verified"] is True
    assert pkg_verif["failures"] == []

    # 2. Sealed Retry (Idempotence)
    assert get_run_lifecycle_state(run_id, run_store=provider) is RunLifecycleState.SEALED
    res_retry = execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)
    assert res_retry["certified"] is True
    assert res_retry["manifest"]["trace_hash"] == manifest["trace_hash"]
    assert res_retry["package_hash"] == res["package_hash"]

    # 3. No-Unseal: Appending events to a sealed run raises PermissionError
    with pytest.raises(PermissionError):
        provider.append_events(run_id, [{"event": "tamper_attempt", "_seq": 999}])

    # 4. Pre-Seal Rollback
    rollback_run_id = "contract-rollback-run"
    rb_scenario = _seed_run(provider, rollback_run_id, outcome="pass", mode="live")
    assert get_run_lifecycle_state(rollback_run_id, run_store=provider) is RunLifecycleState.OPEN

    def aborting_commit(*a, **k):
        raise RuntimeError("Simulated pre-commit error")

    monkeypatch.setattr(provider, "commit_certification", aborting_commit)
    with pytest.raises(RuntimeError, match="Simulated pre-commit error"):
        execute_industrial_certification(
            rollback_run_id, run_store=provider, scenario_data=rb_scenario
        )

    # Lifecycle state must be rolled back to OPEN
    assert get_run_lifecycle_state(rollback_run_id, run_store=provider) is RunLifecycleState.OPEN


@pytest.mark.parametrize(
    "defect", ["none", "root", "manifest", "finalization", "oracle", "scalar", "oracle_evidence"]
)
def test_authoritative_package_verification_uses_bytes_without_caller_events(provider, defect):
    from dataclasses import replace

    from agentv_runtime.package import VerificationPackage
    from eval_runner.verifier import VerificationAuthority

    run_id = f"run-byte-authority-{defect}"
    scenario = _seed_run(provider, run_id)
    issued = execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)
    manifest = issued["manifest"]
    raw = provider.get_trace_bytes(run_id)
    execution = manifest["execution_manifest"]
    pkg = VerificationPackage.from_dict(manifest["verification_package"])
    if defect == "root":
        pkg = replace(pkg, evidence_root_hash="sha3_256:" + "0" * 64)
    elif defect == "manifest":
        execution = None
    elif defect == "finalization":
        raw = b"\n".join(raw.splitlines()[:-1]) + b"\n"
        import hashlib

        pkg = replace(pkg, trace_hash=hashlib.sha3_256(raw).hexdigest())
    elif defect == "oracle":
        pkg = replace(pkg, required_oracle_ids=["unexecuted-oracle"])
    elif defect == "scalar":
        raw = b"[]\n"
    elif defect == "oracle_evidence":
        raw = raw.splitlines()[0] + b"\n" + raw.splitlines()[-1] + b"\n"
    # Re-sign tampered packages to prove checks extend beyond package signatures.
    pkg = replace(
        pkg,
        signature=pkg.sign(IdentityService.get_private_key("system_id")).signature,
    )
    result = VerificationAuthority.verify_package(
        pkg,
        raw_trace_bytes=raw,
        canonical_manifest=execution,
        scenario_data=scenario,
    )
    assert result["verified"] is (defect == "none"), result
    if defect == "oracle_evidence":
        assert any("UngroundedPackagedOracle" in failure for failure in result["failures"])


@pytest.mark.parametrize("signature", [None, "00" * 64])
def test_incomplete_or_invalid_package_signature_cannot_seal(provider, monkeypatch, signature):
    from unittest.mock import Mock

    from eval_runner.verifier import CertificationFailedError

    run_id = "run-reject-package-signature"
    scenario = _seed_run(provider, run_id)
    original_sign = IdentityService.get_private_key("system_id")

    class Backend:
        requires_private_key_material = False
        calls = 0

        def sign_payload(self, payload, key, **kwargs):
            self.calls += 1
            return original_sign.sign(payload).hex() if self.calls == 1 else signature

        def get_public_key(self, identity):
            return original_sign.public_key()

    commit = Mock(wraps=provider.commit_certification)
    monkeypatch.setattr(provider, "commit_certification", commit)
    with pytest.raises((CertificationFailedError, ValueError), match="Signature|Verification"):
        execute_industrial_certification(
            run_id,
            run_store=provider,
            scenario_data=scenario,
            signing_backend=Backend(),
        )
    commit.assert_not_called()
    assert get_run_lifecycle_state(run_id, run_store=provider) == RunLifecycleState.OPEN


def test_current_certificate_rejects_signature_without_execution_manifest(provider):
    from agentv_runtime.canonical import canonical_json_encode
    from eval_runner.verifier import verify_trace_certificate

    run_id = "run-no-signature-downgrade"
    scenario = _seed_run(provider, run_id)
    cert = execute_industrial_certification(
        run_id,
        run_store=provider,
        scenario_data=scenario,
    )["manifest"]
    payload = {
        k: v
        for k, v in cert.items()
        if k
        not in {
            "provenance_chain",
            "execution_manifest",
            "verification_package",
            "package_hash",
            "evaluation_hash",
            "verification_hash",
            "certificate_hash",
        }
    }
    forged = copy.deepcopy(cert)
    forged["provenance_chain"][0]["signature"] = (
        IdentityService.get_private_key("system_id").sign(canonical_json_encode(payload)).hex()
    )
    result = verify_trace_certificate(
        run_id,
        provider.get_trace_bytes(run_id),
        cert_data=forged,
        scenario_data=scenario,
        trace_only=False,
    )
    assert result["verified"] is False


@pytest.mark.parametrize("defect", ["none", "package", "manifest", "signature"])
def test_public_and_console_share_authoritative_verdict(provider, monkeypatch, defect):
    from flask import Flask

    from eval_runner.console.routes import runs, trust

    run_id = f"run-shared-verdict-{defect}"
    scenario = _seed_run(provider, run_id)
    cert = execute_industrial_certification(
        run_id,
        run_store=provider,
        scenario_data=scenario,
    )["manifest"]
    cert = copy.deepcopy(cert)
    if defect == "package":
        cert.pop("verification_package")
    elif defect == "manifest":
        cert.pop("execution_manifest")
    elif defect == "signature":
        cert["verification_package"]["signature"] = "00" * 64
    monkeypatch.setattr(provider, "get_manifest", lambda *a, **k: cert)
    monkeypatch.setattr(runs, "_active_run_store", lambda: provider)
    monkeypatch.setattr(
        runs,
        "_run_is_in_active_context",
        lambda _, context=None, run_store=None: context is None and run_store is provider,
    )
    monkeypatch.setattr(trust, "get_run_store", lambda: provider)
    monkeypatch.setattr(runs, "active_runtime_context", lambda: None)
    monkeypatch.setattr(trust, "active_runtime_context", lambda: None)
    app = Flask(__name__)
    with app.test_request_context():
        console = runs.verify_run.__wrapped__(run_id).get_json()
        public = trust.public_verify_run(run_id).get_json()
    for key in ("verified", "terminal_verdict", "verification_status", "is_valid"):
        assert console[key] == public[key]
    assert console["verified"] is (defect == "none"), console


def test_authoritative_negative_package_is_attested_and_never_certified(provider):
    from eval_runner.verifier import VerificationAuthority

    run_id = "run-negative-package-verdict"
    scenario = _seed_run(provider, run_id, outcome="fail")
    cert = execute_industrial_certification(
        run_id,
        run_store=provider,
        scenario_data=scenario,
    )["manifest"]
    result = VerificationAuthority.verify_package(
        cert["verification_package"],
        raw_trace_bytes=provider.get_trace_bytes(run_id),
        canonical_manifest=cert["execution_manifest"],
        scenario_data=scenario,
    )
    assert result["verified"] is True
    assert result["status"] == "ATTESTED_FAIL"
    assert result["certified"] is False


@pytest.mark.parametrize("include_manifest", [True, False])
def test_authoritative_evidence_http_requires_actual_execution_manifest(provider, include_manifest):
    import base64

    from flask import Flask

    from eval_runner.console.routes.evidence import verify_verification_package

    run_id = "run-http-package-authority"
    scenario = _seed_run(provider, run_id)
    cert = execute_industrial_certification(
        run_id,
        run_store=provider,
        scenario_data=scenario,
    )["manifest"]
    payload = {
        "package": cert["verification_package"],
        "raw_trace_bytes": base64.b64encode(provider.get_trace_bytes(run_id)).decode(),
        "scenario_data": scenario,
    }
    if include_manifest:
        payload["execution_manifest"] = cert["execution_manifest"]
    app = Flask(__name__)
    with app.test_request_context(json=payload):
        response, status = verify_verification_package.__wrapped__()
    result = response.get_json()
    assert status == (200 if include_manifest else 422)
    assert result["certified"] is include_manifest
    assert result["verified"] is include_manifest


@pytest.mark.parametrize(
    "diagnostic,include_manifest,expected", [(False, True, 0), (False, False, 1), (True, False, 0)]
)
@pytest.mark.asyncio
async def test_package_cli_uses_authority_or_explicit_diagnostics(
    provider, diagnostic, include_manifest, expected, capsys
):
    from types import SimpleNamespace

    from eval_runner.handlers.evaluation import handle_verify_package

    run_id = "run-cli-package-authority"
    scenario = _seed_run(provider, run_id)
    cert = execute_industrial_certification(
        run_id,
        run_store=provider,
        scenario_data=scenario,
    )["manifest"]
    package_file = config.PROJECT_ROOT / "package.json"
    trace_file = config.PROJECT_ROOT / "trace.jsonl"
    manifest_file = config.PROJECT_ROOT / "manifest.json"
    scenario_file = config.PROJECT_ROOT / "scenario.json"
    package_file.write_text(json.dumps(cert["verification_package"]), encoding="utf-8")
    trace_file.write_bytes(provider.get_trace_bytes(run_id))
    manifest_file.write_text(json.dumps(cert["execution_manifest"]), encoding="utf-8")
    scenario_file.write_text(json.dumps(scenario), encoding="utf-8")
    result = await handle_verify_package(
        SimpleNamespace(
            package_path=str(package_file),
            raw_trace_path=str(trace_file),
            execution_manifest_path=str(manifest_file) if include_manifest else None,
            scenario_path=str(scenario_file),
            public_key_pem=None,
            diagnostic=diagnostic,
        )
    )
    assert result == expected
    if diagnostic:
        assert "DIAGNOSTIC_VALID" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_ci_gate_rejects_a_valid_negative_attestation(provider, monkeypatch):
    from types import SimpleNamespace

    from eval_runner.handlers.evaluation import handle_gate

    monkeypatch.setattr("eval_runner.runtime_services.resolve_run_store", lambda: provider)
    monkeypatch.setattr(provider, "get_manifest", lambda _: {"run_id": "negative"})
    monkeypatch.setattr(
        TraceVerifier,
        "verify_run",
        lambda *a, **k: {
            "is_valid": True,
            "verified": False,
            "verification_status": "ATTESTED_FAIL",
        },
    )
    assert await handle_gate(SimpleNamespace(run_id="negative", hash=None)) == 1


# Superseded host-separation policy; retained at user request.
# Current signed HTTP certification tests cover same-host and undeclared-agent deployments.
# def test_authority_is_independent_fails_closed_without_agent_endpoint():
#     """authority_is_independent fails closed when agent endpoint is undeclared."""
#     from eval_runner.certification_truth import authority_is_independent
#
#     url = "https://authority.example/state"
#
#     # 1. No agent declared -> fails closed (False)
#     scenario_no_agent = {"metadata": {"state_authorities": {"auth": {"url": url}}}}
#     assert authority_is_independent(url, scenario_no_agent) is False
#
#     # 2. Agent declared with same origin -> rejected (False)
#     scenario_same_origin = {
#         "metadata": {
#             "agent": {"endpoint": "https://authority.example/agent"},
#             "state_authorities": {"auth": {"url": url}},
#         }
#     }
#     assert authority_is_independent(url, scenario_same_origin) is False
#
#     # 3. Agent declared with distinct origin -> accepted (True)
#     scenario_independent = {
#         "metadata": {
#             "agent": {"endpoint": "https://agent.example/agent"},
#             "state_authorities": {"auth": {"url": url}},
#         }
#     }
#     assert authority_is_independent(url, scenario_independent) is True
