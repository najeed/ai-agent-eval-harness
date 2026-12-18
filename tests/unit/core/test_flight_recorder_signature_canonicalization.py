"""Event signatures must survive the actual provider's canonical JSON wire form."""

import json

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from agentv_runtime.canonical import canonical_json_encode
from eval_runner.events import CoreEvents, Event, EventEmitter
from eval_runner.flight_recorder import FlightRecorderPlugin
from eval_runner.reference.local_run_store import LocalFileRunStore
from eval_runner.reference.signing import LocalEd25519SigningBackend
from eval_runner.runtime_services import compose_local_artifact_store

pytestmark = pytest.mark.trust_root("empty")


@pytest.fixture(scope="module")
def signing_material(tmp_path_factory):
    private = Ed25519PrivateKey.generate()
    root = tmp_path_factory.mktemp("canonical-event-signing")
    key = root / "private.pem"
    key.write_bytes(
        private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    public = private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return key, public


@pytest.mark.parametrize("score", [1.0, -0.0, 1e-7, 0.9])
def test_event_signature_verifies_after_provider_roundtrip(
    tmp_path, monkeypatch, signing_material, score
):
    key, public = signing_material
    monkeypatch.setenv("FLIGHT_RECORDER_KEY_PATH", str(key))
    store = LocalFileRunStore(tmp_path / "provider")
    backend = LocalEd25519SigningBackend()
    recorder = FlightRecorderPlugin(
        run_store=store,
        artifact_store=compose_local_artifact_store(tmp_path / "artifacts"),
        signing_backend=backend,
        event_bus=EventEmitter(),
    )
    try:
        recorder.handle_event(Event(CoreEvents.RUN_START, {"run_id": "canonical-event"}))
        recorder.handle_event(
            Event(
                "numeric_result",
                {
                    "run_id": "canonical-event",
                    "score": score,
                    "nested": {"agreement": 1.0},
                    "label": "caf\u00e9",
                },
            )
        )
        stored = json.loads(store.get_trace_bytes("canonical-event").splitlines()[-1])
        signature = stored.pop("_sig")
        # The provider normalizes 1.0 to 1 and -0.0 to 0. Signing must use
        # the same invariant representation instead of Python's float spelling.
        payload = (
            canonical_json_encode(stored)
            if stored.get("_sig_canonicalization") == "rfc8785"
            else json.dumps(stored, sort_keys=True).encode("utf-8")
        )
        assert backend.verify_signature(payload, signature, public)
        assert stored["_sig_canonicalization"] == "rfc8785"
        tampered = {**stored, "score": 0.12345}
        assert not backend.verify_signature(canonical_json_encode(tampered), signature, public)
    finally:
        recorder.cleanup()
