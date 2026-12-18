"""Forensic lineage must survive native resume without overwriting WORM bytes."""

import hashlib

import pytest

from eval_runner.forensics import ForensicCollector


class ImmutableArtifacts:
    def __init__(self):
        self.values = {}

    def store_artifact(self, run_id, name, content, *, append=False, **kwargs):
        key = (run_id, name)
        raw = content.encode() if isinstance(content, str) else content
        if key in self.values and not append:
            raise PermissionError("Immutable artifact already exists")
        self.values[key] = self.values.get(key, b"") + raw if append else raw
        return name

    def get_artifact(self, run_id, name):
        return self.values.get((run_id, name))


def test_checkpoint_restores_forensic_lineage_without_replacing_retained_bytes():
    store = ImmutableArtifacts()
    first = ForensicCollector("run", artifact_store=store)
    first.init_telemetry(["timestamp", "cpu"])
    first.record_telemetry({"timestamp": 1, "cpu": 2})
    first.snapshot_state({}, 1, branch_id="node-a:attempt:1")
    first.snapshot_state({}, 1, branch_id="node-b:attempt:1")
    checkpoint = first.checkpoint_state()
    # Pause teardown may legitimately append telemetry after the checkpoint.
    first.record_telemetry({"timestamp": 2, "cpu": 3})
    retained = dict(store.values)

    resumed = ForensicCollector("run", artifact_store=store)
    resumed.restore_state(checkpoint)
    resumed.init_telemetry(["timestamp", "cpu"])
    assert store.values == retained
    resumed.snapshot_state({}, 1, branch_id="node-c:attempt:1")
    resumed.record_telemetry({"timestamp": 3, "cpu": 4})
    ledger = resumed.collect()
    assert len(ledger) == 4
    assert not resumed.evidence_incomplete
    for (run_id, name), raw in retained.items():
        if name.endswith("telemetry.csv"):
            assert store.get_artifact(run_id, name).startswith(raw)
        else:
            assert store.get_artifact(run_id, name) == raw
    for alias, digest in ledger.items():
        assert (
            digest == hashlib.sha3_256(store.get_artifact("run", "forensics/" + alias)).hexdigest()
        )


def test_forensic_resume_rejects_changed_retained_evidence():
    store = ImmutableArtifacts()
    first = ForensicCollector("run", artifact_store=store)
    first.snapshot_state({"balance": 100}, 1)
    checkpoint = first.checkpoint_state()
    store.values[("run", "forensics/state_turn_001_full.json")] = b"tampered"
    resumed = ForensicCollector("run", artifact_store=store)
    with pytest.raises(ValueError, match="artifact changed"):
        resumed.restore_state(checkpoint)


def test_telemetry_header_mismatch_marks_capture_incomplete():
    store = ImmutableArtifacts()
    first = ForensicCollector("run", artifact_store=store)
    first.init_telemetry(["timestamp", "cpu"])
    retained = dict(store.values)
    resumed = ForensicCollector("run", artifact_store=store)
    resumed.init_telemetry(["different", "schema"])
    assert resumed.evidence_incomplete
    assert store.values == retained
