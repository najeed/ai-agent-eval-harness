"""Acceptance boundary: harness-attested HTTP observations cannot authorize source authorship."""

from __future__ import annotations

import pytest

from eval_runner._http_source_proof import HttpSourceProofError
from eval_runner.runner import DefaultRunner
from eval_runner.services.certification import execute_industrial_certification
from eval_runner.verifier import TraceVerifier
from tests.acceptance.test_release_evidence_chain_matrix import real_chain as real_chain


@pytest.mark.acceptance
@pytest.mark.acceptance_release
@pytest.mark.asyncio
async def test_real_http_observations_cannot_authorize_source_authorship(real_chain, monkeypatch):
    """Real external state success remains distinct from source-authored proof."""
    scenario, store, state = real_chain
    state["sign_authority"] = False
    with pytest.raises(HttpSourceProofError, match="No unique authorized source proof policy"):
        await DefaultRunner(run_store=store).run(
            scenario,
            run_id="release-source-proof-outside-scope",
            metadata={"execution_mode": "live"},
            max_turns=1,
        )
    assert state["agent_calls"] == 0
    assert state["reads"] == []

    # Exercise an explicitly harness-only authority. A configured signed
    # authority must fail closed before the workflow can make any observations.
    monkeypatch.delenv("AGENTV_HTTP_SOURCE_PROOF_POLICY_FILE", raising=False)
    scope = state["scope"]
    run_id = "release-harness-observation-only"
    await DefaultRunner(run_store=store).run(
        scenario,
        run_id=run_id,
        metadata={"execution_mode": "live", "runtime_context": scope},
        max_turns=1,
    )
    assert state["agent_calls"] >= 1
    assert state["reads"][0] == 100
    assert state["balance"] == 75
    assert len(state["reads"]) >= 2
    with pytest.raises(ValueError, match="IndependentSourceAuthorshipRequired"):
        execute_industrial_certification(
            run_id, run_store=store, scenario_data=scenario, context=scope
        )
    assert not (store.get_manifest(run_id, context=scope) or {}).get("verification_package")
    assert TraceVerifier.verify_run(run_id, run_store=store, context=scope)["verified"] is False
