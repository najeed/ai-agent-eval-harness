"""Acceptance boundary: harness-attested HTTP observations cannot authorize source authorship."""

from __future__ import annotations

import pytest

from eval_runner.runner import DefaultRunner
from eval_runner.services.certification import execute_industrial_certification
from eval_runner.verifier import TraceVerifier
from tests.acceptance.test_release_evidence_chain_matrix import real_chain as real_chain


@pytest.mark.acceptance
@pytest.mark.acceptance_release
@pytest.mark.asyncio
async def test_real_http_observations_cannot_authorize_source_authorship(real_chain):
    """Real external state success remains distinct from source-authored proof."""
    scenario, store, state = real_chain
    state["sign_authority"] = False
    run_id = "release-harness-observation-only"
    await DefaultRunner(run_store=store).run(
        scenario,
        run_id=run_id,
        metadata={"execution_mode": "live"},
        max_turns=1,
    )
    assert state["agent_calls"] >= 1
    assert state["reads"][0] == 100
    assert state["balance"] == 75
    assert len(state["reads"]) >= 2
    with pytest.raises(ValueError, match="IndependentSourceAuthorshipRequired"):
        execute_industrial_certification(run_id, run_store=store, scenario_data=scenario)
    assert not (store.get_manifest(run_id) or {}).get("verification_package")
    assert TraceVerifier.verify_run(run_id, run_store=store)["verified"] is False
