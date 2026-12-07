"""Deterministic signed consensus fixtures for verifier mutation killers.

Events are authored unit fixtures, not claims of a live judge/agent execution.
Providers, signatures, finalization and independent verification are genuine.
"""

import copy

import pytest

from agentv_runtime.manifest import ExecutionManifest
from eval_runner import config
from eval_runner.consensus import (
    CONSENSUS_ORACLE_ID,
    aggregate_consensus,
    consensus_oracle,
    normalize_consensus,
)
from eval_runner.services.certification import execute_industrial_certification
from eval_runner.verifier import TraceVerifier, VerificationAuthority
from tests.unit.core.test_certification_service_and_trust_boundary import _seed_run
from tests.unit.core.test_signing_finalization_contract import (
    finalization_source as finalization_source,
)


def seed(source, requiredness="required", *, defect=None):
    provider, _ = source
    scenario = {
        "id": "consensus-unit",
        "version": "1.0.0",
        "required_oracles": ["oracle-1"],
        "evaluation": {
            "consensus": {
                "strategy": "Majority_Vote",
                "min_judges": 1,
                "judge_panel": ["fixture"],
                "requiredness": requiredness,
            }
        },
    }
    contract = normalize_consensus(scenario["evaluation"])
    votes = [{"judge": "fixture", "status": "VOTED", "score": 0.9}]
    result = {"configuration": contract, "votes": votes, **aggregate_consensus(contract, votes)}
    oracle = consensus_oracle(contract, result)
    event = {"event": "assertion_evaluated", "attempt_number": 1, **oracle}
    if defect == "downgraded":
        event["requiredness"] = "INFORMATIONAL"
    elif defect == "votes":
        event["observed"]["votes"][0]["score"] = 0.0
    required = ["oracle-1"] + ([CONSENSUS_ORACLE_ID] if requiredness == "required" else [])
    run_id = "consensus-unit-" + str(defect or "valid")
    _seed_run(
        provider,
        run_id,
        scenario_override=scenario,
        required_oracles=required,
        execution_metadata={"consensus": contract},
        extra_events=[] if defect == "missing" else [event],
    )
    return provider, run_id, scenario, contract


@pytest.mark.parametrize("requiredness", ["required", "informational"])
@pytest.mark.parametrize("supplied", ["absent", "matching", "different"])
def test_signer_binds_normalized_consensus_contract(finalization_source, requiredness, supplied):
    provider, run_id, scenario, contract = seed(finalization_source, requiredness)
    manifest = provider.get_manifest(run_id)["execution_manifest"]
    args = (
        {}
        if supplied == "absent"
        else {
            "consensus": contract if supplied == "matching" else {"requiredness": "informational"}
        }
    )
    original = copy.deepcopy(scenario)
    if supplied == "different":
        with pytest.raises(ValueError, match="ConsensusContractMismatch"):
            TraceVerifier.sign_trace_bytes(
                provider.get_trace_bytes(run_id),
                run_id=run_id,
                run_store=provider,
                scenario_data=scenario,
                execution_manifest=manifest,
                **args,
            )
        return
    signed = TraceVerifier.sign_trace_bytes(
        provider.get_trace_bytes(run_id),
        run_id=run_id,
        run_store=provider,
        scenario_data=scenario,
        execution_manifest=manifest,
        **args,
    )
    assert signed["consensus"] == contract
    assert scenario == original
    assert signed["execution_manifest"] == manifest


@pytest.mark.parametrize("typed", [False, True])
def test_detached_consensus_verification_rejects_contradictory_evidence(finalization_source, typed):
    provider, run_id, scenario, _ = seed(finalization_source)
    signed = execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)[
        "manifest"
    ]
    manifest = signed["execution_manifest"]
    if typed:
        manifest = ExecutionManifest.from_dict(manifest)
    raw = provider.get_trace_bytes(run_id)
    verdict = VerificationAuthority.verify_package(
        signed["verification_package"],
        raw_trace_bytes=raw,
        canonical_manifest=manifest,
        scenario_data=scenario,
        trust_root=config.TRUST_ROOT,
    )
    assert verdict["verified"], verdict
    changed = copy.deepcopy(scenario)
    changed["evaluation"]["consensus"]["requiredness"] = "informational"
    verdict = VerificationAuthority.verify_package(
        signed["verification_package"],
        raw_trace_bytes=raw,
        canonical_manifest=manifest,
        scenario_data=changed,
        trust_root=config.TRUST_ROOT,
    )
    assert not verdict["verified"]
    assert any("ConsensusContractMismatch" in failure for failure in verdict["failures"]), verdict


@pytest.mark.parametrize("defect", ["missing", "downgraded", "votes"])
def test_certification_rejects_recorded_consensus_contract_violation(finalization_source, defect):
    provider, run_id, scenario, _ = seed(finalization_source, defect=defect)
    with pytest.raises(ValueError, match="Consensus|MissingRequiredOracles"):
        execute_industrial_certification(run_id, run_store=provider, scenario_data=scenario)
