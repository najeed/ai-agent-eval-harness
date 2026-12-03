"""
tests/unit/test_execution_manifest.py
Unit tests for the authoritative ExecutionManifest contract (AgentV v2.0.0).
"""

from dataclasses import FrozenInstanceError

import pytest

from agentv_runtime.manifest import (
    ExecutionManifest,
    ManifestBuilder,
    compute_scenario_hash,
    resolve_artifact_scope,
)

pytestmark = pytest.mark.trust_root("empty")


def test_compute_scenario_hash_deterministic():
    scenario_a = {
        "metadata": {"id": "scen_loan_approval", "version": "1.2.0"},
        "workflow": {"nodes": [{"id": "node_1", "task": "verify_identity"}]},
        "industry": "fintech",
    }
    scenario_b = {
        "industry": "fintech",
        "workflow": {"nodes": [{"id": "node_1", "task": "verify_identity"}]},
        "metadata": {"version": "1.2.0", "id": "scen_loan_approval"},
    }

    hash_a = compute_scenario_hash(scenario_a)
    hash_b = compute_scenario_hash(scenario_b)

    assert hash_a.startswith("sha3_256:")
    assert hash_a == hash_b


def test_manifest_builder_and_immutability():
    scenario = {
        "metadata": {"id": "sec_eval_01", "version": "2.0.0"},
        "industry": "cybersecurity",
    }
    agent_config = {
        "agent_name": "agent_alpha",
        "protocol": "http_rest",
        "endpoint": "http://localhost:8000",
    }
    runtime_config = {
        "max_turns": 15,
        "signing_backend": "ed25519",
    }

    manifest = ManifestBuilder.build(
        scenario_data=scenario,
        agent_config=agent_config,
        runtime_config=runtime_config,
        created_by="user_auditor_01",
    )

    assert isinstance(manifest, ExecutionManifest)
    assert manifest.scenario_id == "sec_eval_01"
    assert manifest.scenario_version == "2.0.0"
    assert manifest.created_by == "user_auditor_01"
    assert manifest.agent_config["agent_name"] == "agent_alpha"
    assert manifest.manifest_id.startswith("man_")

    # Verify frozen immutability
    with pytest.raises(FrozenInstanceError):
        manifest.scenario_id = "mutated_id"  # type: ignore

    # Roundtrip serialization
    manifest_dict = manifest.to_dict()
    restored = ExecutionManifest.from_dict(manifest_dict)
    assert restored == manifest
    assert restored.compute_manifest_hash() == manifest.compute_manifest_hash()
    import dataclasses

    manifest_alt = dataclasses.replace(manifest, scenario_hash="sha3_256:different_hash")
    assert manifest.compute_manifest_hash() != manifest_alt.compute_manifest_hash()

    # Exact canonical commitment binding for ExecutionManifest.compute_manifest_hash
    fixed_manifest = ExecutionManifest(
        manifest_id="fixed_1",
        scenario_id="s1",
        scenario_version="1.0.0",
        scenario_hash="sha3_256:abc",
        created_at="2026-01-01T00:00:00Z",
    )
    assert (
        fixed_manifest.compute_manifest_hash()
        == "sha3_256:1dd5511fc74f09f3aa9c6846deaa98d50aa089b10c4cbdf9bc1c891a7f816e7f"
    )


def test_execution_manifest_rejects_unknown_physical_fields():
    manifest = ExecutionManifest(
        manifest_id="m-closed", scenario_id="s", scenario_version="1", scenario_hash="sha3_256:x"
    ).to_dict()
    manifest["unbound_execution_override"] = "unsafe"
    with pytest.raises(ValueError, match="ExecutionManifestUnknownFields"):
        ExecutionManifest.from_dict(manifest)


def test_resolve_artifact_scope_requires_complete_signed_execution_scope():
    manifest = {
        "tenant_id": "default",
        "workspace_id": "default",
        "execution_manifest": {
            "scope": {
                "org_id": "northstar-health",
                "tenant_id": "northstar-health",
                "workspace_id": "utilization-management",
                "active_environment": "Staging",
            }
        },
    }

    assert resolve_artifact_scope(manifest) == {
        "org_id": "northstar-health",
        "tenant_id": "northstar-health",
        "workspace_id": "utilization-management",
        "active_environment": "Staging",
    }
    assert resolve_artifact_scope({"tenant_id": "default"}) == {
        "org_id": "",
        "tenant_id": "",
        "workspace_id": "",
        "active_environment": "",
    }


def test_execution_manifest_rich_provenance_support():
    """
    Validates that ExecutionManifest reliably captures and preserves the full
    provenance specification across agent, model, tool, prompt, and environment.
    """
    manifest = ExecutionManifest(
        manifest_id="man_rich_prov_001",
        scenario_id="scen_healthcare_triage",
        scenario_version="2.1.0",
        scenario_hash="sha3_256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        agent_config={
            "agent_id": "triage_agent",
            "version": "1.4.2",
            "source_commit": "a1b2c3d4e5f6",
            "model_provider": "anthropic",
            "model": "claude-3-5-sonnet",
            "configured_model_id": "claude-3-5-sonnet",
            "framework": "langchain",
            "framework_version": "0.3.0",
            "adapter_version": "2.0.0",
            "tool_versions": {"patient_db": "1.2.0", "vital_signs": "2.0.1"},
            "prompt_revision": "sha3_256:prompt123",
            "config_revision": "sha3_256:config123",
        },
        runtime_config={
            "execution_mode": "live",
            "attempts": 1,
            "seed": 42,
            "runtime_version": "2.0.0",
            "scenario_hash": (
                "sha3_256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
            ),
            "policy_hash": "sha3_256:policy123",
            "oracle_hash": "sha3_256:oracle123",
        },
        environment={
            "platform": "linux",
            "python_version": "3.12.2",
            "hostname": "eval-runner-01",
            "runtime_version": "2.0.0",
            "environment_fingerprint": "sha3_256:envfp123",
        },
    )

    manifest_dict = manifest.to_dict()
    restored = ExecutionManifest.from_dict(manifest_dict)

    assert restored.agent_config["source_commit"] == "a1b2c3d4e5f6"
    assert restored.agent_config["model_provider"] == "anthropic"
    assert restored.agent_config["tool_versions"]["patient_db"] == "1.2.0"
    assert restored.runtime_config["policy_hash"] == "sha3_256:policy123"
    assert restored.environment["environment_fingerprint"] == "sha3_256:envfp123"
    assert restored.compute_manifest_hash() == manifest.compute_manifest_hash()


def test_compute_preflight_fingerprint_with_max_turns_precedence():
    from agentv_runtime.manifest import compute_preflight_fingerprint

    # When runtime_config already specifies max_turns, the max_turns argument
    # branch is evaluated without overwriting.
    fp = compute_preflight_fingerprint(
        scenario_id="scen_preflight_override",
        agent_config={"endpoint": "http://localhost:8000", "protocol": "http"},
        runtime_config={"max_turns": 5},
        max_turns=10,
    )
    assert len(fp) == 64
    assert fp == "2223047f5891c329da0966be1c94ff168a2cf09dcac47d247a786504acc0410d"

    fp_hermetic = compute_preflight_fingerprint(
        scenario_id="scen_preflight_override",
        agent_config={"endpoint": "http://localhost:8000", "protocol": "http"},
        runtime_config={"max_turns": 5},
        execution_mode="hermetic",
    )
    assert fp != fp_hermetic

    # Test scope_digest sensitivity
    fp_scoped = compute_preflight_fingerprint(
        scenario_id="scen_preflight_override",
        agent_config={"endpoint": "http://localhost:8000", "protocol": "http"},
        runtime_config={"max_turns": 5},
        scope_digest="sha3:scope_alpha",
    )
    assert fp_scoped != fp

    # Test organization and environment sensitivity
    fp_org = compute_preflight_fingerprint(
        scenario_id="scen_preflight_override",
        agent_config={"endpoint": "http://localhost:8000", "protocol": "http"},
        runtime_config={"max_turns": 5},
        scope={"organization_id": "org_123", "environment": "production"},
    )
    assert fp_org != fp
    assert fp_org != fp_scoped


def test_manifest_builder_execution_mode_resolution_hierarchy():
    from agentv_runtime.manifest import ManifestBuilder

    # Direct argument
    m1 = ManifestBuilder.build(
        scenario_data={"metadata": {"id": "s"}},
        execution_mode="direct_mode",
    )
    assert m1.runtime_config["execution_mode"] == "direct_mode"
    assert m1.metadata["execution_mode"] == "direct_mode"

    # meta_dict (metadata arg)
    m2 = ManifestBuilder.build(
        scenario_data={"metadata": {"id": "s"}},
        metadata={"execution_mode": "meta_mode"},
    )
    assert m2.runtime_config["execution_mode"] == "meta_mode"
    assert m2.metadata["execution_mode"] == "meta_mode"

    # runtime_config arg
    m3 = ManifestBuilder.build(
        scenario_data={"metadata": {"id": "s"}},
        runtime_config={"execution_mode": "runtime_mode"},
    )
    assert m3.runtime_config["execution_mode"] == "runtime_mode"
    assert m3.metadata["execution_mode"] == "runtime_mode"

    # scenario_data["metadata"]["execution_mode"]
    m4 = ManifestBuilder.build(
        scenario_data={"metadata": {"id": "s", "execution_mode": "scenario_meta_mode"}},
    )
    assert m4.runtime_config["execution_mode"] == "scenario_meta_mode"
    assert m4.metadata["execution_mode"] == "scenario_meta_mode"

    # scenario_data["execution_mode"]
    m5 = ManifestBuilder.build(
        scenario_data={"metadata": {"id": "s"}, "execution_mode": "scenario_top_mode"},
    )
    assert m5.runtime_config["execution_mode"] == "scenario_top_mode"
    assert m5.metadata["execution_mode"] == "scenario_top_mode"


def test_manifest_builder_preflight_projection_and_roundtrip():
    from agentv_runtime.manifest import (
        ExecutionManifest,
        ManifestBuilder,
        compute_preflight_fingerprint,
    )

    scen = {"metadata": {"id": "scen_d8_test", "version": "1.0.0"}}
    agent = {"endpoint": "https://api.example.com", "protocol": "http"}
    pfp = compute_preflight_fingerprint(
        scenario_id="scen_d8_test",
        endpoint="https://api.example.com",
        protocol="http",
        max_turns=10,
        seed=1337,
        evaluators=["eval_precision", "eval_recall"],
    )

    manifest = ManifestBuilder.build(
        scenario_data=scen,
        agent_config=agent,
        preflight_fingerprint=pfp,
        seed=1337,
        evaluators=["eval_precision", "eval_recall"],
    )

    assert manifest.preflight_fingerprint == pfp
    assert manifest.metadata["preflight_fingerprint"] == pfp
    assert manifest.runtime_config["seed"] == 1337
    assert manifest.runtime_config["evaluators"] == ["eval_precision", "eval_recall"]

    # Roundtrip serialization parity
    m_dict = manifest.to_dict()
    assert m_dict["metadata"]["preflight_fingerprint"] == pfp
    restored = ExecutionManifest.from_dict(m_dict)
    assert restored.preflight_fingerprint == pfp
    assert restored.runtime_config["seed"] == 1337
    assert restored.runtime_config["evaluators"] == ["eval_precision", "eval_recall"]


def test_preflight_fingerprint_evaluator_and_seed_drift_detection():
    from agentv_runtime.manifest import compute_preflight_fingerprint

    base_fp = compute_preflight_fingerprint(
        scenario_id="scen_drift",
        endpoint="https://api.example.com",
        protocol="http",
        max_turns=10,
        seed=42,
        evaluators=["eval_a", "eval_b"],
    )

    # Changed evaluator set produces distinct fingerprint
    changed_eval_fp = compute_preflight_fingerprint(
        scenario_id="scen_drift",
        endpoint="https://api.example.com",
        protocol="http",
        max_turns=10,
        seed=42,
        evaluators=["eval_a", "eval_c"],
    )
    assert changed_eval_fp != base_fp

    # Changed seed produces distinct fingerprint
    changed_seed_fp = compute_preflight_fingerprint(
        scenario_id="scen_drift",
        endpoint="https://api.example.com",
        protocol="http",
        max_turns=10,
        seed=0,
        evaluators=["eval_a", "eval_b"],
    )
    assert changed_seed_fp != base_fp

    # Zero seed vs None seed distinction
    none_seed_fp = compute_preflight_fingerprint(
        scenario_id="scen_drift",
        endpoint="https://api.example.com",
        protocol="http",
        max_turns=10,
        seed=None,
        evaluators=["eval_a", "eval_b"],
    )
    assert none_seed_fp != changed_seed_fp
