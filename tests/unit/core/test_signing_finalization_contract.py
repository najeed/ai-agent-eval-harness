"""Signing binds the finalization carried by the provider's exact trace bytes."""

import pytest

from agentv_runtime.manifest import ExecutionManifest
from eval_runner import config
from eval_runner.reference.local_run_store import LocalFileRunStore
from eval_runner.services.certification import execute_industrial_certification
from eval_runner.verifier import TraceVerifier, VerificationAuthority
from tests.trust_support import seed_trust_root
from tests.unit.core.test_certification_service_and_trust_boundary import _seed_run


@pytest.fixture
def finalization_source(tmp_path, monkeypatch, test_key_material):
    root = tmp_path / "project"
    trust = root / ".aes" / "keys"
    trust.mkdir(parents=True)
    monkeypatch.setattr(config, "PROJECT_ROOT", root)
    monkeypatch.setattr(config, "TRUST_ROOT", trust)
    monkeypatch.setenv("TRUST_ROOT", str(trust))
    seed_trust_root(
        trust, test_key_material, ("system_id", "eval_kernel"), fallback=False, state_secret=None
    )
    provider = LocalFileRunStore(tmp_path / "provider")
    scenario = _seed_run(provider, "run-a")
    return provider, scenario


def test_signing_recovers_finalization_from_trace_without_metadata_hint(finalization_source):
    provider, scenario = finalization_source
    execution_manifest = provider.get_manifest("run-a")["execution_manifest"]
    finalization = provider.get_events("run-a", offset=0, limit=100)[-1]["data"]
    trace = provider.get_trace_bytes("run-a")

    certificate = TraceVerifier.sign_trace_bytes(
        trace,
        run_id="run-a",
        run_store=provider,
        scenario_data=scenario,
        execution_manifest=execution_manifest,
        metadata={"required_oracle_ids": ["oracle-1"]},
        evidence_root_hash=finalization["evidence_root_hash"],
        execution_mode="live",
        provisional=False,
        compliance_status="pass",
        compliance_score=1.0,
    )

    package = certificate["verification_package"]
    assert package["finalization_hash"] == finalization["finalization_hash"]
    result = VerificationAuthority.verify_certification_artifact(
        package,
        raw_trace_bytes=trace,
        canonical_manifest=execution_manifest,
        scenario_data=scenario,
    )
    assert result["verified"], result["failures"]


@pytest.mark.parametrize("typed_manifest", [False, True])
@pytest.mark.parametrize("identity", [None, "another-run"])
def test_detached_certification_rejects_missing_or_conflicting_manifest_identity(
    finalization_source, typed_manifest, identity
):
    provider, scenario = finalization_source
    trace = provider.get_trace_bytes("run-a")
    certificate = TraceVerifier.sign_trace_bytes(
        trace,
        run_id="run-a",
        run_store=provider,
        metadata={"required_oracle_ids": ["oracle-1"]},
        execution_mode="live",
    )
    manifest = certificate["execution_manifest"]
    # Remove both representations so neither can hide a missing identity.
    manifest.pop("run_id")
    manifest["metadata"].pop("run_id")
    if identity is not None:
        manifest["metadata"]["run_id"] = identity
    result = VerificationAuthority.verify_certification_artifact(
        certificate["verification_package"],
        raw_trace_bytes=trace,
        canonical_manifest=ExecutionManifest.from_dict(manifest) if typed_manifest else manifest,
        scenario_data=scenario,
    )
    assert result["certified"] is False
    assert result["authoritative"] is False
    assert any("RunIdentityMismatch" in failure for failure in result["failures"])


@pytest.mark.parametrize(
    ("carrier", "nested", "issuable"),
    [
        ("run_end", False, True),
        ("run_end", True, True),
        ("verification_decision", False, False),
        ("session_decision", True, False),
    ],
)
def test_certification_finalization_carrier_contract(
    finalization_source, tmp_path, carrier, nested, issuable
):
    source, scenario = finalization_source
    source_manifest = source.get_manifest("run-a")
    events = source.get_events("run-a", offset=0, limit=100)
    finalization = events[-1]["data"]
    test_events = list(events[:-1])
    final_event = {"event": carrier, "_seq": len(test_events) + 1}
    if nested:
        final_event["data"] = {"finalization": finalization}
    else:
        final_event["finalization"] = finalization
    test_events.append(final_event)
    if carrier != "run_end":
        test_events.append({"event": "run_end", "_seq": len(test_events) + 1})
    provider = LocalFileRunStore(tmp_path / "carrier-provider")
    provider.create_run("run-a", scenario["id"])
    provider.append_events("run-a", test_events)
    provider.save_run_manifest("run-a", source_manifest)
    from eval_runner.utils import crypto

    raw = provider.get_trace_bytes("run-a")
    count = len([line for line in raw.splitlines() if line.strip()])
    provider.update_run_status(
        "run-a",
        "OPEN",
        details={
            "evidence_capture": {
                "complete": True,
                "event_count": count,
                "terminal_seq": count,
                "trace_hash": "sha3_256:" + crypto.checksum(raw),
            }
        },
    )

    if not issuable:
        with pytest.raises(ValueError, match="missing mandatory authoritative"):
            execute_industrial_certification("run-a", run_store=provider, scenario_data=scenario)
        assert provider.get_run("run-a")["lifecycle"] != "SEALED"
        assert not TraceVerifier.verify_run("run-a", run_store=provider).get("verified")
        return

    issued = execute_industrial_certification("run-a", run_store=provider, scenario_data=scenario)

    assert issued["certified"] is True
    assert TraceVerifier.verify_run("run-a", run_store=provider)["verified"] is True
