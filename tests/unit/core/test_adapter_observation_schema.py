"""Adapter observations are a typed trace contract, not arbitrary telemetry."""

import json
from pathlib import Path

import pytest
from jsonschema import Draft7Validator


@pytest.mark.parametrize(
    "kind,field,value",
    [
        ("adapter_request_observed", "request", "task input"),
        ("adapter_response_observed", "response", {"action": "completed"}),
    ],
)
def test_observation_schema_requires_execution_identity(kind, field, value):
    root = Path(__file__).resolve().parents[3]
    source = (root / "spec/runs/runs.schema.json").read_bytes()
    assert source == (root / "docs/public/spec/runs/runs.schema.json").read_bytes()
    validator = Draft7Validator(json.loads(source))
    event = {
        "event": kind,
        "timestamp": "2026-12-18T00:00:00Z",
        "_seq": 1,
        "task_id": "task",
        "attempt_id": "attempt",
        "execution_instance_id": "execution",
        "turn": 1,
        field: value,
    }
    validator.validate(event)
    for required in ("task_id", "attempt_id", "execution_instance_id", "turn", field):
        invalid = {key: item for key, item in event.items() if key != required}
        assert list(validator.iter_errors(invalid))
    assert list(validator.iter_errors({**event, "turn": 0}))
