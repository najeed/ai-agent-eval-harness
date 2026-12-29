"""Interoperability checks for Core's internal signed-read profile."""

import json
import ssl
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from multidict import CIMultiDict

from eval_runner._http_source_proof import (
    HttpSourceProof,
    HttpSourceProofError,
    HttpSourceProofPolicy,
    verify_http_source_proof,
)
from eval_runner.source_proof_policy import (
    LIVE_READ,
    SIGNED_REPRESENTATION,
    ScopedSourceProofPolicy,
    encode_source_proof,
    source_proof_url,
    verify_bound_source_proof,
)
from eval_runner.state_authority import HttpStateAuthorityConnector


@pytest.fixture
def signed_read():
    signing = pytest.importorskip("http_message_signatures")
    private_key = Ed25519PrivateKey.generate()
    policy = HttpSourceProofPolicy(
        "https://authority.example/state/a", "test-vendor", private_key.public_key()
    )
    signer = signing.HTTPMessageSigner(
        signature_algorithm=signing.algorithms.ED25519,
        key_resolver=signing.MappingKeyResolver(
            public_keys={policy.key_id: policy.key}, private_keys={policy.key_id: private_key}
        ),
    )

    def make_proof(at, *, body=b'{"revision":1}', cover_resource=True, url=None, date=False):
        url = url or policy.url
        message = SimpleNamespace(
            status_code=200,
            headers=CIMultiDict({"Content-Type": "application/json; charset=utf-8"}),
            request=SimpleNamespace(method="GET", url=url, headers=CIMultiDict()),
        )
        covered = ["@status", "content-type", '"@method";req']
        if cover_resource:
            covered.append('"@target-uri";req')
        if date:
            message.headers["Date"] = at.strftime("%a, %d %b %Y %H:%M:%S GMT")
            covered.append("date")
        signer.sign(
            message,
            key_id=policy.key_id,
            body=body,
            covered_component_ids=covered,
            created=at,
            expires=at + timedelta(minutes=5),
        )
        return HttpSourceProof(url, 200, tuple(message.headers.items()), body)

    return policy, make_proof


def test_http_source_read_proof_checks_historical_time_and_replay_is_idempotent(signed_read):
    policy, make_proof = signed_read
    at = datetime(2025, 3, 4, 5, 6, tzinfo=UTC)
    proof = make_proof(at)
    for _ in range(2):
        assert verify_http_source_proof(proof, policy, reference_time=at).payload == {"revision": 1}
    with pytest.raises(HttpSourceProofError, match="timestamp"):
        verify_http_source_proof(proof, policy, reference_time=at + timedelta(minutes=6))


def test_http_source_read_proof_rejects_wrong_content_key_resource_and_coverage(signed_read):
    policy, make_proof = signed_read
    at = datetime.now(UTC)
    proof = make_proof(at)
    wrong_resource = replace(policy, url="https://authority.example/state/b")
    cases = [
        (replace(proof, body=b'{"revision":2}'), policy),
        (proof, replace(policy, key_id="wrong-signer")),
        (proof, replace(policy, key=Ed25519PrivateKey.generate().public_key())),
        (replace(proof, url=wrong_resource.url), wrong_resource),
        (make_proof(at, cover_resource=False), policy),
    ]
    for candidate, trust in cases:
        with pytest.raises(HttpSourceProofError, match="signature or digest"):
            verify_http_source_proof(candidate, trust, reference_time=at)


def test_http_source_read_proof_rejects_authenticated_ambiguous_json(signed_read):
    policy, make_proof = signed_read
    at = datetime.now(UTC)
    proof = make_proof(at, body=b'{"revision":1,"revision":2}')
    with pytest.raises(HttpSourceProofError, match="Duplicate JSON field"):
        verify_http_source_proof(proof, policy, reference_time=at)


@pytest.mark.asyncio
async def test_http_source_pilot_capture_returns_verified_state_and_replay_inputs(
    signed_read, aiohttp_server, tmp_path, monkeypatch
):
    policy, make_proof = signed_read
    at = datetime.now(UTC)
    tls_key = Ed25519PrivateKey.generate()
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "AgentV test HTTPS server")])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(tls_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(at - timedelta(minutes=1))
        .not_valid_after(at + timedelta(minutes=10))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), False
        )
        .sign(tls_key, None)
    )
    cert_path, key_path = tmp_path / "certificate.pem", tmp_path / "tls-key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        tls_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    tls_server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls_server.load_cert_chain(cert_path, key_path)
    tls_client = ssl.create_default_context(cafile=str(cert_path))
    observations = []

    async def handle_read(request):
        assert request.headers["Accept-Encoding"] == "identity"
        proof = make_proof(at, url=str(request.url))
        observations.append(proof)
        headers = CIMultiDict(proof.headers)
        headers["Set-Cookie"] = "private-token=private-value"
        return web.Response(body=proof.body, headers=headers)

    app = web.Application()
    app.router.add_get("/state/a", handle_read)
    server = await aiohttp_server(app, ssl=tls_server)
    monkeypatch.setenv("AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST", str(server.make_url("")))
    policy = replace(policy, url=str(server.make_url("/state/a")))
    connector = HttpStateAuthorityConnector(policy.url, ssl_context=tls_client)
    state, captured_proof = await connector._fetch_verified_http_state(policy)

    assert state.payload == {"revision": 1}
    assert captured_proof == observations[0]
    await server.close()
    assert verify_http_source_proof(captured_proof, policy, reference_time=at) == state


def test_rfc9421_trace_profiles_and_policy_reject_downgrade(signed_read):
    from jsonschema import Draft7Validator

    policy, make_proof = signed_read
    at = datetime.now(UTC)
    trusted = ScopedSourceProofPolicy(
        scope_digest="scope",
        revision="v1",
        url=policy.url,
        key_id=policy.key_id,
        public_key_pem=policy.key.public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        ).decode("ascii"),
        cafile=None,
        active=True,
        revoked=False,
        profile=SIGNED_REPRESENTATION,
        response_headers=("date",),
    )
    receipt = {
        "run_id": "run-a",
        "execution_id": "step-a",
        "phase": "pre",
        "timestamp": at.isoformat(),
        "request": trusted.url,
    }
    representation = encode_source_proof(make_proof(at, date=True), trusted, None)
    verified = verify_bound_source_proof(representation, trusted, receipt)
    assert verified.representation.payload == {"revision": 1}
    assert verified.observed_at is None

    live = replace(trusted, profile=LIVE_READ, observation_time_path="record.read_at")
    assert live.digest != trusted.digest
    with pytest.raises(HttpSourceProofError, match="required policy profile"):
        verify_bound_source_proof(representation, live, receipt)
    nonce = "a" * 32
    url = source_proof_url(live, "run-a", "step-a", "pre", nonce)
    body = json.dumps({"record": {"read_at": at.isoformat()}}).encode()
    challenged = encode_source_proof(make_proof(at, url=url, body=body, date=True), live, nonce)
    assert (
        verify_bound_source_proof(challenged, live, {**receipt, "request": url}).observed_at == at
    )
    with pytest.raises(HttpSourceProofError, match="connector receipt"):
        verify_bound_source_proof(challenged, live, {**receipt, "request": url, "phase": "post"})

    schema_path = Path(__file__).resolve().parents[3] / "spec/runs/runs.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8-sig"))
    validator = Draft7Validator(schema, format_checker=Draft7Validator.FORMAT_CHECKER)
    event = {
        "event": "execution_graph_node",
        "timestamp": at.isoformat(),
        "_seq": 1,
        "scenario_node_id": "task-a",
        "execution_instance_id": "step-a",
        "transition_evidence": [
            {
                "pre_observation_identity": {"source_proof": representation},
                "post_observation_identity": {"source_proof": challenged},
            }
        ],
    }
    assert validator.is_valid(event)
    event["transition_evidence"][0]["pre_observation_identity"]["source_proof"] = {
        **representation,
        "nonce": nonce,
    }
    assert not validator.is_valid(event)
    event["transition_evidence"] = []
    assert validator.is_valid(event)


def test_http_source_proof_policy_and_verification_all_branches(signed_read, monkeypatch):
    import builtins

    from cryptography.hazmat.primitives.asymmetric import rsa

    from agentv_runtime.contracts import EvidenceBoundednessLimits
    from eval_runner._http_source_proof import MAX_PROOF_HEADER_LENGTH, MAX_PROOF_HEADERS

    policy, make_proof = signed_read
    at = datetime.now(UTC)

    # Policy validation branches
    with pytest.raises(HttpSourceProofError, match="trusted HTTPS resource URL"):
        HttpSourceProofPolicy("http://authority.example/state", "kid", policy.key)
    with pytest.raises(HttpSourceProofError, match="trusted HTTPS resource URL"):
        HttpSourceProofPolicy("https:///state", "kid", policy.key)
    with pytest.raises(HttpSourceProofError, match="trusted HTTPS resource URL"):
        HttpSourceProofPolicy("https://user@authority.example/state", "kid", policy.key)
    with pytest.raises(HttpSourceProofError, match="trusted HTTPS resource URL"):
        HttpSourceProofPolicy("https://authority.example/state#frag", "kid", policy.key)
    with pytest.raises(HttpSourceProofError, match="trusted Ed25519 key binding"):
        HttpSourceProofPolicy(policy.url, "", policy.key)
    rsa_pub = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key()
    with pytest.raises(HttpSourceProofError, match="trusted Ed25519 key binding"):
        HttpSourceProofPolicy(policy.url, "kid", rsa_pub)  # type: ignore[arg-type]
    with pytest.raises(HttpSourceProofError, match="bounded set of public response headers"):
        HttpSourceProofPolicy(policy.url, "kid", policy.key, response_headers=("date", "date"))
    with pytest.raises(HttpSourceProofError, match="bounded set of public response headers"):
        HttpSourceProofPolicy(
            policy.url,
            "kid",
            policy.key,
            response_headers=tuple(f"x-h-{i}" for i in range(MAX_PROOF_HEADERS)),
        )
    with pytest.raises(HttpSourceProofError, match="bounded set of public response headers"):
        HttpSourceProofPolicy(policy.url, "kid", policy.key, response_headers=("X-Upper",))
    with pytest.raises(HttpSourceProofError, match="bounded set of public response headers"):
        HttpSourceProofPolicy(policy.url, "kid", policy.key, response_headers=("authorization",))
    with pytest.raises(HttpSourceProofError, match="bounded set of public response headers"):
        HttpSourceProofPolicy(policy.url, "kid", policy.key, response_headers=("content-type",))

    # verify_http_source_proof validation branches
    valid = make_proof(at)
    with pytest.raises(HttpSourceProofError, match="timezone-aware"):
        verify_http_source_proof(valid, policy, reference_time=datetime(2025, 1, 1, 0, 0))
    with pytest.raises(HttpSourceProofError, match="approved resource and status"):
        verify_http_source_proof(replace(valid, status=204), policy, reference_time=at)
    with pytest.raises(HttpSourceProofError, match="evidence bounds"):
        verify_http_source_proof(replace(valid, body=b""), policy, reference_time=at)
    with pytest.raises(HttpSourceProofError, match="evidence bounds"):
        verify_http_source_proof(
            replace(valid, body=b"x" * (EvidenceBoundednessLimits.MAX_SNAPSHOT_BYTES + 1)),
            policy,
            reference_time=at,
        )
    # Header bounds / duplicate / private / charset / media type
    with pytest.raises(HttpSourceProofError, match="bounded, unambiguous public headers"):
        verify_http_source_proof(
            replace(valid, headers=(*valid.headers, ("Content-Type", "application/json"))),
            policy,
            reference_time=at,
        )
    with pytest.raises(HttpSourceProofError, match="bounded, unambiguous public headers"):
        verify_http_source_proof(
            replace(valid, headers=(*valid.headers, ("Set-Cookie", "a=b"))),
            policy,
            reference_time=at,
        )
    with pytest.raises(HttpSourceProofError, match="bounded, unambiguous public headers"):
        verify_http_source_proof(
            replace(
                valid, headers=(*valid.headers, ("x-big", "a" * (MAX_PROOF_HEADER_LENGTH + 1)))
            ),
            policy,
            reference_time=at,
        )
    bad_ct = replace(
        valid,
        headers=tuple(
            (k, "text/plain" if k.lower() == "content-type" else v) for k, v in valid.headers
        ),
    )
    with pytest.raises(HttpSourceProofError, match="application/json"):
        verify_http_source_proof(bad_ct, policy, reference_time=at)
    bad_cs = replace(
        valid,
        headers=tuple(
            (k, "application/json; charset=latin-1" if k.lower() == "content-type" else v)
            for k, v in valid.headers
        ),
    )
    with pytest.raises(HttpSourceProofError, match="application/json"):
        verify_http_source_proof(bad_cs, policy, reference_time=at)

    # ImportError branch via builtins.__import__
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "http_message_signatures":
            raise ImportError("missing extra")
        return real_import(name, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(builtins, "__import__", fake_import)
        with pytest.raises(HttpSourceProofError, match="http-source-proofs extra"):
            verify_http_source_proof(valid, policy, reference_time=at)

    # Timestamp & JSON validation branches via signed payloads
    signing = pytest.importorskip("http_message_signatures")
    priv = Ed25519PrivateKey.generate()
    p_custom = HttpSourceProofPolicy(policy.url, "kid-c", priv.public_key())
    signer = signing.HTTPMessageSigner(
        signature_algorithm=signing.algorithms.ED25519,
        key_resolver=signing.MappingKeyResolver(
            public_keys={"kid-c": priv.public_key()}, private_keys={"kid-c": priv}
        ),
    )

    def sign_raw(body: bytes, *, created=at, expires=at + timedelta(minutes=5)):
        msg = SimpleNamespace(
            status_code=200,
            headers=CIMultiDict({"Content-Type": "application/json"}),
            request=SimpleNamespace(method="GET", url=p_custom.url, headers=CIMultiDict()),
        )
        signer.sign(
            msg,
            key_id="kid-c",
            body=body,
            covered_component_ids=["@status", "content-type", '"@method";req', '"@target-uri";req'],
            created=created,
            expires=expires,
        )
        return HttpSourceProof(p_custom.url, 200, tuple(msg.headers.items()), body)

    # expires=None is valid when created is in window
    no_exp = sign_raw(b'{"ok":true}', expires=None)
    assert verify_http_source_proof(no_exp, p_custom, reference_time=at).payload == {"ok": True}

    # expires < reference_time
    expired = sign_raw(
        b'{"ok":true}', created=at - timedelta(seconds=10), expires=at - timedelta(seconds=1)
    )
    with pytest.raises(HttpSourceProofError, match="expired"):
        verify_http_source_proof(expired, p_custom, reference_time=at)

    # expires < created
    backwards = sign_raw(b'{"ok":true}', created=at, expires=at - timedelta(seconds=1))
    with pytest.raises(HttpSourceProofError, match="expired"):
        verify_http_source_proof(backwards, p_custom, reference_time=at)

    # non-int created (tamper Signature-Input to created="bad" -> fails signature/timestamp)
    # Invalid JSON, NaN constant, and non-object JSON
    with pytest.raises(HttpSourceProofError, match="invalid JSON"):
        verify_http_source_proof(sign_raw(b"{not-json"), p_custom, reference_time=at)
    with pytest.raises(HttpSourceProofError, match="Invalid JSON value"):
        verify_http_source_proof(sign_raw(b'{"x": NaN}'), p_custom, reference_time=at)
    with pytest.raises(HttpSourceProofError, match="must be a JSON object"):
        verify_http_source_proof(sign_raw(b"[1, 2]"), p_custom, reference_time=at)

    # Non-int created/expires check inside validate_created_and_expires
    from http_message_signatures import HTTPMessageVerifier

    orig_verify = HTTPMessageVerifier.verify

    def invoke_bad_created(self, msg, **kw):
        self.validate_created_and_expires(
            SimpleNamespace(params={"created": "bad", "expires": None})
        )
        return orig_verify(self, msg, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(HTTPMessageVerifier, "verify", invoke_bad_created)
        with pytest.raises(HttpSourceProofError, match="Invalid source proof timestamps"):
            verify_http_source_proof(no_exp, p_custom, reference_time=at)


def test_source_proof_policy_all_branches(signed_read, tmp_path, monkeypatch):
    from agentv_runtime.contracts import EvidenceBoundednessLimits
    from agentv_runtime.scope import ScopeToken
    from eval_runner.source_proof_policy import (
        POLICY_FIELD,
        bind_source_proof_policies,
        manifest_source_proof_policy,
    )

    policy, make_proof = signed_read
    at = datetime.now(UTC)
    pem = policy.key.public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode("ascii")
    scope = {"org_id": "o1", "tenant_id": "t1", "workspace_id": "w1", "active_environment": "prod"}
    scope_digest = ScopeToken.from_tags(scope).digest

    # ScopedSourceProofPolicy validation errors
    with pytest.raises(HttpSourceProofError, match="Invalid operator-owned source proof policy"):
        ScopedSourceProofPolicy(
            scope_digest, "r1", policy.url, "k1", pem, None, True, False, "bad-profile"
        )
    with pytest.raises(HttpSourceProofError, match="Invalid operator-owned source proof policy"):
        ScopedSourceProofPolicy(
            scope_digest, "", policy.url, "k1", pem, None, True, False, SIGNED_REPRESENTATION
        )
    with pytest.raises(HttpSourceProofError, match="Invalid operator-owned source proof policy"):
        ScopedSourceProofPolicy(
            scope_digest,
            "r1",
            policy.url + "?q=1",
            "k1",
            pem,
            None,
            True,
            False,
            LIVE_READ,
            observation_time_path="ts",
        )
    with pytest.raises(HttpSourceProofError, match="Invalid operator-owned source proof policy"):
        ScopedSourceProofPolicy(
            scope_digest, "r1", policy.url, "k1", pem, None, True, False, LIVE_READ
        )

    # _configured_policy_entries errors
    monkeypatch.delenv("AGENTV_HTTP_SOURCE_PROOF_POLICY_FILE", raising=False)
    assert bind_source_proof_policies({}, scope_digest) == {}
    assert bind_source_proof_policies({}, scope_digest, admitted={}) == {}

    missing_file = tmp_path / "missing.json"
    monkeypatch.setenv("AGENTV_HTTP_SOURCE_PROOF_POLICY_FILE", str(missing_file))
    scen_with_url = {
        "metadata": {"state_authority": {"url": policy.url}},
        "workflow": {"nodes": []},
    }
    with pytest.raises(HttpSourceProofError, match="Cannot read the trusted source proof registry"):
        bind_source_proof_policies(scen_with_url, scope_digest)

    non_list_file = tmp_path / "dict.json"
    non_list_file.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("AGENTV_HTTP_SOURCE_PROOF_POLICY_FILE", str(non_list_file))
    with pytest.raises(HttpSourceProofError, match="must contain a list"):
        bind_source_proof_policies(scen_with_url, scope_digest)

    # Valid registry file + _policy_for + _declared_authority_urls + bind_source_proof_policies
    reg_file = tmp_path / "policies.json"
    row_base = {
        "scope": scope,
        "revision": "rev-1",
        "url": policy.url,
        "key_id": policy.key_id,
        "public_key_pem": pem,
        "active": True,
        "revoked": False,
        "profile": LIVE_READ,
        "observation_time_path": "observed_at",
    }
    other_scope_row = {**row_base, "scope": {**scope, "tenant_id": "other"}}
    other_url_row = {**row_base, "url": "https://authority.example/other"}
    reg_file.write_text(json.dumps([other_scope_row, other_url_row, row_base]), encoding="utf-8")
    monkeypatch.setenv("AGENTV_HTTP_SOURCE_PROOF_POLICY_FILE", str(reg_file))

    # No URLs -> {}
    assert bind_source_proof_policies({"metadata": {}, "workflow": []}, scope_digest) == {}
    # Non-mapping state_authorities -> error
    with pytest.raises(HttpSourceProofError, match="must be declared in an object"):
        bind_source_proof_policies({"metadata": {"state_authorities": "bad"}}, scope_digest)

    # List-form workflow + expected_outcome + policies[*].evidence_target + endpoint fallback
    rich_scen = {
        "metadata": {
            "state_authorities": {"a1": {"endpoint": policy.url}},
            "policies": {"p1": {"evidence_target": "external:" + policy.url}},
        },
        "workflow": [
            {
                "id": "n1",
                "expected_outcome": [{"target": "authority:" + policy.url}],
            }
        ],
    }
    bound = bind_source_proof_policies(rich_scen, scope_digest)
    assert list(bound) == [policy.url]
    # Admitted match vs mismatch
    assert bind_source_proof_policies(rich_scen, scope_digest, admitted=bound) == bound
    with pytest.raises(HttpSourceProofError, match="differ from the admitted"):
        bind_source_proof_policies(
            rich_scen,
            scope_digest,
            admitted={"https://unknown.example/s": bound[policy.url]},
        )

    # Empty scope_digest or duplicate/revoked policy
    with pytest.raises(HttpSourceProofError, match="No unique authorized"):
        bind_source_proof_policies(scen_with_url, "")
    reg_file.write_text(json.dumps([{**row_base, "revoked": True}]), encoding="utf-8")
    with pytest.raises(HttpSourceProofError, match="No unique authorized"):
        bind_source_proof_policies(scen_with_url, scope_digest)
    reg_file.write_text(json.dumps([row_base]), encoding="utf-8")

    # Non-mapping / url-less declarations, non-dict assertions, and inactive policy rows
    inactive_row = {**row_base, "active": False}
    reg_file.write_text(json.dumps([inactive_row]), encoding="utf-8")
    with pytest.raises(HttpSourceProofError, match="No unique authorized"):
        bind_source_proof_policies(scen_with_url, scope_digest)
    reg_file.write_text(json.dumps([row_base]), encoding="utf-8")
    assert (
        bind_source_proof_policies(
            {
                "metadata": {"state_authorities": {"bad": "str", "no_url": {"k": 1}}},
                "workflow": {"nodes": [{"id": "n1", "expected_outcome": ["str", {"target": "x"}]}]},
            },
            scope_digest,
        )
        == {}
    )

    # manifest_source_proof_policy branches
    assert manifest_source_proof_policy("not-a-manifest", policy.url) is None
    assert manifest_source_proof_policy({}, None) is None
    assert manifest_source_proof_policy({"metadata": {}}, policy.url) is None

    class _ManifestObj:
        def to_dict(self):
            return {
                "scope": scope,
                "scope_digest": scope_digest,
                "metadata": {POLICY_FIELD: bound},
            }

    resolved = manifest_source_proof_policy(_ManifestObj(), policy.url)
    assert resolved is not None and resolved.revision == "rev-1"
    with monkeypatch.context() as mp:
        mp.delenv("AGENTV_HTTP_SOURCE_PROOF_POLICY_FILE", raising=False)
        with pytest.raises(HttpSourceProofError, match="No unique authorized"):
            manifest_source_proof_policy(_ManifestObj(), policy.url)
    with pytest.raises(HttpSourceProofError, match="differ from the admitted"):
        manifest_source_proof_policy(
            {
                "scope": scope,
                "scope_digest": "wrong-digest",
                "metadata": {POLICY_FIELD: bound},
            },
            policy.url,
        )

    # source_proof_url + encode_source_proof + verify_bound_source_proof edge branches
    live_pol = resolved
    with pytest.raises(HttpSourceProofError, match="requires a run, execution, phase and nonce"):
        source_proof_url(live_pol, "", "e1", "pre", "a" * 32)
    with pytest.raises(HttpSourceProofError, match="inline evidence limit"):
        encode_source_proof(
            HttpSourceProof(
                policy.url, 200, (), b"x" * (EvidenceBoundednessLimits.MAX_INLINE_BYTES + 1)
            ),
            live_pol,
            "a" * 32,
        )

    nonce = "b" * 32
    url = source_proof_url(live_pol, "run-1", "exec-1", "pre", nonce)
    receipt = {
        "run_id": "run-1",
        "execution_id": "exec-1",
        "phase": "pre",
        "timestamp": at.isoformat(),
        "request": url,
    }
    # Malformed body / headers
    with pytest.raises(HttpSourceProofError, match="malformed"):
        verify_bound_source_proof(
            {"profile": LIVE_READ, "nonce": nonce, "body": "a", "headers": []}, live_pol, receipt
        )
    # Decoded body > MAX_INLINE_BYTES
    import base64

    too_big_b64 = base64.b64encode(b"x" * (EvidenceBoundednessLimits.MAX_INLINE_BYTES + 1)).decode(
        "ascii"
    )
    # Exact boundary: decoded > _MAX_BODY while base64 string length fits
    if len(too_big_b64) <= 4 * ((EvidenceBoundednessLimits.MAX_INLINE_BYTES + 2) // 3):
        with pytest.raises(HttpSourceProofError, match="inline evidence limit"):
            verify_bound_source_proof(
                {
                    "profile": LIVE_READ,
                    "nonce": nonce,
                    "body": too_big_b64,
                    "headers": [["a", "b"]] * 4,
                },
                live_pol,
                receipt,
            )

    # Non-string observed_at, naive observed_at, out-of-window observed_at
    bad_obs_1 = encode_source_proof(
        make_proof(at, url=url, body=b'{"observed_at": 123}'), live_pol, nonce
    )
    with pytest.raises(HttpSourceProofError, match="missing its authenticated observation time"):
        verify_bound_source_proof(bad_obs_1, live_pol, receipt)

    bad_obs_2 = encode_source_proof(
        make_proof(at, url=url, body=b'{"observed_at": "2026-01-01T00:00:00"}'), live_pol, nonce
    )
    with pytest.raises(HttpSourceProofError, match="outside the live-read window"):
        verify_bound_source_proof(bad_obs_2, live_pol, receipt)

    stale_ts = (at - timedelta(seconds=45)).isoformat()
    bad_obs_3 = encode_source_proof(
        make_proof(at, url=url, body=json.dumps({"observed_at": stale_ts}).encode()),
        live_pol,
        nonce,
    )
    with pytest.raises(HttpSourceProofError, match="outside the live-read window"):
        verify_bound_source_proof(bad_obs_3, live_pol, receipt)


@pytest.mark.asyncio
async def test_connector_state_parity_and_certification_source_proof_paths(
    signed_read, aiohttp_server, tmp_path, monkeypatch
):
    from agentv_runtime.contracts import EvidenceBoundednessLimits
    from agentv_runtime.scope import ScopeToken
    from eval_runner.certification_truth import state_claim_failures
    from eval_runner.execution_service import build_submission_plan
    from eval_runner.reference.signing import LocalEd25519SigningBackend
    from eval_runner.session_components.state_parity import (
        SessionStateParityVerifier,
        external_evidence_target,
        external_prestate_projection,
    )
    from eval_runner.source_proof_policy import POLICY_FIELD
    from eval_runner.state_authority import StateLimitExceededError, bound_state_snapshot

    policy, make_proof = signed_read
    at = datetime.now(UTC)

    # 1. Connector SSL & HTTP failure guards
    monkeypatch.setenv("AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST", "https://127.0.0.1:8443")
    bad_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    bad_ssl.check_hostname = False
    bad_ssl.verify_mode = ssl.CERT_NONE
    local_pol = replace(policy, url="https://127.0.0.1:8443/state/a")
    conn_bad_url = HttpStateAuthorityConnector("https://127.0.0.1:8443/other", ssl_context=bad_ssl)
    with pytest.raises(HttpSourceProofError, match="does not match the approved resource"):
        await conn_bad_url._fetch_verified_http_state(local_pol)

    conn_bad_ssl = HttpStateAuthorityConnector(local_pol.url, ssl_context=bad_ssl)
    with pytest.raises(HttpSourceProofError, match="HTTPS certificate and hostname checks"):
        await conn_bad_ssl._fetch_verified_http_state(local_pol)

    # Live HTTPS server returning 204, gzip, and oversized responses
    tls_key = Ed25519PrivateKey.generate()
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "AgentV test HTTPS server")])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(tls_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(at - timedelta(minutes=1))
        .not_valid_after(at + timedelta(minutes=10))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), False
        )
        .sign(tls_key, None)
    )
    cert_path, key_path = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        tls_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    tls_server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls_server.load_cert_chain(cert_path, key_path)
    tls_client = ssl.create_default_context(cafile=str(cert_path))

    mode = {"kind": "ok", "offset_s": 0}

    async def handle(request):
        if mode["kind"] == "status_204":
            return web.Response(status=204)
        if mode["kind"] == "gzip":
            return web.Response(body=b"{}", headers={"Content-Encoding": "gzip"})
        if mode["kind"] == "oversize":
            return web.Response(
                body=b"x" * (EvidenceBoundednessLimits.MAX_SNAPSHOT_BYTES + 1),
                headers={"Content-Type": "application/json"},
            )
        if mode["kind"] == "att_list":
            return web.Response(
                body=b'{"balance": 100}',
                headers={
                    "Content-Type": "application/json",
                    "X-AgentV-Source-Attestation": "[1, 2]",
                },
            )
        if mode["kind"] == "att_bad":
            return web.Response(
                body=b'{"balance": 100}',
                headers={
                    "Content-Type": "application/json",
                    "X-AgentV-Source-Attestation": "{bad",
                },
            )
        obs_dt = datetime.now(UTC) + timedelta(seconds=mode["offset_s"])
        proof = make_proof(
            at,
            url=str(request.url),
            body=json.dumps({"observed_at": obs_dt.isoformat(), "balance": 100}).encode(),
        )
        return web.Response(body=proof.body, headers=CIMultiDict(proof.headers))

    app = web.Application()
    app.router.add_get("/state/a", handle)
    server = await aiohttp_server(app, ssl=tls_server)
    monkeypatch.setenv("AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST", str(server.make_url("")))
    base_url = str(server.make_url("/state/a"))
    live_pol = replace(policy, url=base_url)

    try:
        conn = HttpStateAuthorityConnector(base_url, ssl_context=tls_client)
        mode["kind"] = "status_204"
        with pytest.raises(HttpSourceProofError, match="HTTP 200"):
            await conn._fetch_verified_http_state(live_pol)
        mode["kind"] = "gzip"
        with pytest.raises(HttpSourceProofError, match="unencoded content"):
            await conn._fetch_verified_http_state(live_pol)
        mode["kind"] = "oversize"
        with pytest.raises(StateLimitExceededError, match="exceeds bounded snapshot limit"):
            await conn._fetch_verified_http_state(live_pol)

        # 2. SessionStateParityVerifier._resolve_signed_observation + certification_truth
        mode["kind"] = "ok"
        scope = {
            "org_id": "o1",
            "tenant_id": "t1",
            "workspace_id": "w1",
            "active_environment": "live",
        }
        scope_digest = ScopeToken.from_tags(scope).digest
        pem = policy.key.public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        ).decode("ascii")
        reg_file = tmp_path / "reg.json"
        reg_file.write_text(
            json.dumps(
                [
                    {
                        "scope": scope,
                        "revision": "v1",
                        "url": base_url,
                        "key_id": policy.key_id,
                        "public_key_pem": pem,
                        "cafile": str(cert_path),
                        "active": True,
                        "revoked": False,
                        "profile": LIVE_READ,
                        "observation_time_path": "observed_at",
                    }
                ]
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("AGENTV_HTTP_SOURCE_PROOF_POLICY_FILE", str(reg_file))

        scen = {
            "id": "sc-sp",
            "metadata": {
                "id": "sc-sp",
                "name": "sc-sp",
                "compliance_level": "Standard",
                "state_authorities": {"ledger": {"url": base_url}},
                "policies": {
                    "p_bal": {"evidence_target": f"authority:{base_url}", "projection": ["balance"]}
                },
            },
            "workflow": {
                "nodes": [
                    {
                        "id": "n1",
                        "task_description": "Check",
                        "expected_outcome": [
                            {
                                "id": "a1",
                                "target": "policy:p_bal",
                                "expected": True,
                                "op": "eq",
                                "projection": ["balance"],
                            }
                        ],
                    }
                ]
            },
        }
        assert external_evidence_target(scen, {"target": "policy:p_bal"}) == f"authority:{base_url}"
        assert external_evidence_target(scen, {"target": "message"}) is None
        assert external_prestate_projection(
            scen, scen["workflow"]["nodes"][0], f"authority:{base_url}"
        ) == ["balance"]

        # build_submission_plan strips caller-supplied POLICY_FIELD and binds operator policy
        from eval_runner.execution_service import resolve_execution_request

        req = resolve_execution_request({}, scen, scope=scope, identifier="sc-sp")
        manifest, _ = build_submission_plan(
            scenario_data=scen,
            resolved_req=req,
            scope=scope,
            created_by="tester",
            trusted_metadata={POLICY_FIELD: {"evil": "bad"}},
        )
        assert list(manifest.metadata[POLICY_FIELD]) == [base_url]

        from eval_runner import config
        from eval_runner.identity import IdentityService

        monkeypatch.setattr(config, "TRUST_ROOT", tmp_path / "keys")
        IdentityService._provision_local_identity("system_id")
        from contextvars import ContextVar

        exec_ctx = ContextVar("exec_inst_test", default="n1:attempt:1")
        signer = LocalEd25519SigningBackend()
        verifier = SessionStateParityVerifier(
            SimpleNamespace(
                run_id="run-sp",
                session_id="run-sp",
                current_execution_instance_id="n1:attempt:1",
                _execution_instance_context=exec_ctx,
                metadata={"runtime_context": scope},
                scenario=scen,
                signing_backend=signer,
                _source_proof_manifest=manifest,
            )
        )
        # Scope mismatch raises PermissionError
        bad_pol = ScopedSourceProofPolicy(
            ScopeToken.from_tags({**scope, "tenant_id": "wrong"}).digest,
            "v1",
            base_url,
            policy.key_id,
            pem,
            str(cert_path),
            True,
            False,
            SIGNED_REPRESENTATION,
        )
        with pytest.raises(PermissionError, match="provider-bound scope"):
            await verifier._resolve_signed_observation(
                f"authority:{base_url}", bad_pol, "run-sp", "n1:attempt:1", "pre", None, None
            )

        # Valid LIVE_READ capture pre & post
        pre_obs, _ = await verifier._resolve_target(
            {"target": f"authority:{base_url}", "projection": ["balance"]},
            None,
            [],
            {},
            node=scen["workflow"]["nodes"][0],
            phase="pre",
        )
        pre_ident = verifier._observation_identities.get()[f"authority:{base_url}"]
        assert pre_ident["provenance_tier"] == "INDEPENDENTLY_AUTHORITATIVE"

        post_obs, _ = await verifier._resolve_target(
            {"target": f"authority:{base_url}", "projection": ["balance"]},
            None,
            [],
            {},
            node=scen["workflow"]["nodes"][0],
            phase="post",
        )
        post_ident = verifier._observation_identities.get()[f"authority:{base_url}"]

        # certification_truth.state_claim_failures: valid pass
        _, pre_hash = bound_state_snapshot(pre_obs, projection=["balance"])
        _, post_hash = bound_state_snapshot(post_obs, projection=["balance"])
        ev = {
            "assertion": {
                "id": "a1",
                "target": "policy:p_bal",
                "expected": True,
                "op": "eq",
                "projection": ["balance"],
            },
            "source": f"authority:{base_url}",
            "pre_observation": pre_obs,
            "post_observation": post_obs,
            "pre_snapshot_hash": pre_hash,
            "post_snapshot_hash": post_hash,
            "pre_observation_identity": pre_ident,
            "post_observation_identity": post_ident,
            "actual_after": True,
            "passed": True,
        }

        def _make_events(row, *, run_id="run-sp"):
            return [
                {
                    "event": "execution_graph_node",
                    "run_id": run_id,
                    "scenario_node_id": "n1",
                    "execution_instance_id": "n1:attempt:1",
                    "status": "completed",
                    "transition_evidence": [row],
                }
            ]

        monkeypatch.setattr(
            "eval_runner.runtime_services.resolve_policy_evaluator",
            lambda: SimpleNamespace(
                evaluate_policy=lambda *a, **kw: SimpleNamespace(
                    allowed=True, policy_id="p_bal", to_dict=lambda: {"allowed": True}
                )
            ),
        )
        assert (
            state_claim_failures(
                scen,
                _make_events(ev),
                execution_manifest=manifest,
                run_id="run-sp",
                require_source_authorship=True,
                require_temporal_bounds=False,
            )
            == []
        )

        # Corrupt manifest policy triggers InvalidIndependentStateEvidence
        bad_manifest = {
            "scope": scope,
            "scope_digest": scope_digest,
            "metadata": {POLICY_FIELD: {base_url: "0" * 64}},
        }
        assert state_claim_failures(
            scen,
            _make_events(ev),
            execution_manifest=bad_manifest,
            run_id="run-sp",
            require_source_authorship=True,
            require_temporal_bounds=False,
        ) == [f"InvalidIndependentStateEvidence:n1:authority:{base_url}"]

        # Unbound source_proof when source_policy is None
        assert state_claim_failures(
            scen,
            _make_events(ev),
            execution_manifest=None,
            run_id="run-sp",
            require_source_authorship=True,
            require_temporal_bounds=False,
        ) == [
            f"IndependentSourceAuthorshipRequired:n1:{base_url}",
            f"InvalidIndependentStateEvidence:n1:attempt:1:authority:{base_url}",
        ]

        # Unauthenticated transport
        ev_unauth = {
            **ev,
            "pre_observation_identity": {**pre_ident, "authenticated": False},
        }
        assert state_claim_failures(
            scen,
            _make_events(ev_unauth),
            execution_manifest=manifest,
            run_id="run-sp",
            require_source_authorship=True,
            require_temporal_bounds=False,
        ) == [f"InvalidIndependentStateEvidence:n1:attempt:1:authority:{base_url}"]

        # authenticated_digest != resp_digest (projection mismatch)
        scen_other_proj = {
            **scen,
            "metadata": {
                **scen["metadata"],
                "policies": {
                    "p_bal": {"evidence_target": f"authority:{base_url}", "projection": ["other"]}
                },
            },
        }
        assert state_claim_failures(
            scen_other_proj,
            _make_events(ev),
            execution_manifest=manifest,
            run_id="run-sp",
            require_source_authorship=True,
            require_temporal_bounds=False,
        ) == [f"InvalidIndependentStateEvidence:n1:attempt:1:authority:{base_url}"]

        # signed_observation_dts["pre"] > signed_observation_dts["post"]
        mode["offset_s"] = 5
        pre_future_obs, _ = await verifier._resolve_target(
            {"target": f"authority:{base_url}", "projection": ["balance"]},
            None,
            [],
            {},
            node=scen["workflow"]["nodes"][0],
            phase="pre",
        )
        pre_future_ident = verifier._observation_identities.get()[f"authority:{base_url}"]
        mode["offset_s"] = 0
        post_past_obs, _ = await verifier._resolve_target(
            {"target": f"authority:{base_url}", "projection": ["balance"]},
            None,
            [],
            {},
            node=scen["workflow"]["nodes"][0],
            phase="post",
        )
        post_past_ident = verifier._observation_identities.get()[f"authority:{base_url}"]
        _, pre_f_hash = bound_state_snapshot(pre_future_obs, projection=["balance"])
        _, post_p_hash = bound_state_snapshot(post_past_obs, projection=["balance"])
        ev_inverted = {
            **ev,
            "pre_observation": pre_future_obs,
            "post_observation": post_past_obs,
            "pre_snapshot_hash": pre_f_hash,
            "post_snapshot_hash": post_p_hash,
            "pre_observation_identity": pre_future_ident,
            "post_observation_identity": post_past_ident,
        }
        assert state_claim_failures(
            scen,
            _make_events(ev_inverted),
            execution_manifest=manifest,
            run_id="run-sp",
            require_source_authorship=True,
            require_temporal_bounds=False,
        ) == [f"InvalidIndependentStateEvidence:n1:attempt:1:authority:{base_url}"]

        # Direct authority target (non-policy) + require_source_authorship=False (unauthenticated)
        scen_direct = {
            **scen,
            "workflow": {
                "nodes": [
                    {
                        "id": "n1",
                        "task_description": "Check",
                        "expected_outcome": [
                            {
                                "id": "a1",
                                "target": f"authority:{base_url}",
                                "expected": {"balance": 100},
                                "op": "eq",
                                "projection": ["balance"],
                            }
                        ],
                    }
                ]
            },
        }
        ev_direct = {
            **ev,
            "assertion": scen_direct["workflow"]["nodes"][0]["expected_outcome"][0],
            "actual_before": {"balance": 100},
            "actual_after": {"balance": 100},
        }
        assert (
            state_claim_failures(
                scen_direct,
                _make_events(ev_direct),
                execution_manifest=manifest,
                run_id="run-sp",
                require_source_authorship=True,
                require_temporal_bounds=False,
            )
            == []
        )
        assert state_claim_failures(
            scen,
            _make_events(ev_unauth),
            execution_manifest=manifest,
            run_id="run-sp",
            require_source_authorship=False,
            require_temporal_bounds=False,
        ) == [f"InvalidIndependentStateEvidence:n1:attempt:1:authority:{base_url}"]

        # SIGNED_REPRESENTATION rejected for live state claim
        reg_file.write_text(
            json.dumps(
                [
                    {
                        "scope": scope,
                        "revision": "v2",
                        "url": base_url,
                        "key_id": policy.key_id,
                        "public_key_pem": pem,
                        "cafile": str(cert_path),
                        "active": True,
                        "revoked": False,
                        "profile": SIGNED_REPRESENTATION,
                    }
                ]
            ),
            encoding="utf-8",
        )
        req2 = resolve_execution_request({}, scen, scope=scope, identifier="sc-sp")
        man2, _ = build_submission_plan(
            scenario_data=scen,
            resolved_req=req2,
            scope=scope,
            created_by="tester",
            trusted_metadata={},
        )
        v2 = SessionStateParityVerifier(
            SimpleNamespace(
                run_id="run-sp2",
                session_id="run-sp2",
                current_execution_instance_id="n1:attempt:1",
                _execution_instance_context=exec_ctx,
                metadata={"runtime_context": scope},
                scenario=scen,
                signing_backend=signer,
                _source_proof_manifest=man2,
            )
        )
        rep_obs, _ = await v2._resolve_target(
            {"target": f"authority:{base_url}", "projection": ["balance"]},
            None,
            [],
            {},
            node=scen["workflow"]["nodes"][0],
            phase="post",
        )
        rep_ident = v2._observation_identities.get()[f"authority:{base_url}"]
        assert "nonce" not in rep_ident["source_proof"]
        assert rep_ident.get("provenance_tier") != "INDEPENDENTLY_AUTHORITATIVE"
        _, rep_hash = bound_state_snapshot(rep_obs, projection=["balance"])
        ev_rep = {
            "assertion": ev["assertion"],
            "source": f"authority:{base_url}",
            "pre_observation": rep_obs,
            "post_observation": rep_obs,
            "pre_snapshot_hash": rep_hash,
            "post_snapshot_hash": rep_hash,
            "pre_observation_identity": rep_ident,
            "post_observation_identity": rep_ident,
            "actual_after": True,
            "passed": True,
        }
        assert state_claim_failures(
            scen,
            _make_events(ev_rep, run_id="run-sp2"),
            execution_manifest=man2,
            run_id="run-sp2",
            require_source_authorship=True,
            require_temporal_bounds=False,
        ) == [f"InvalidIndependentStateEvidence:n1:attempt:1:authority:{base_url}"]

        assert state_claim_failures(
            scen,
            _make_events(ev_rep, run_id="run-sp2"),
            execution_manifest=man2,
            run_id="run-sp2",
            require_source_authorship=False,
            require_temporal_bounds=False,
        ) == [f"InvalidIndependentStateEvidence:n1:attempt:1:authority:{base_url}"]

        # state_authority._fetch_observation attestation header edge cases
        mode["kind"] = "att_list"
        assert (await conn._fetch_observation()) == ({"balance": 100}, None)
        mode["kind"] = "att_bad"
        assert (await conn._fetch_observation()) == ({"balance": 100}, None)

        # state_parity custom non-HTTP connector observation_identity fallbacks
        from eval_runner.state_authority import state_authority_registry

        class _TwoArgConn:
            async def fetch_state(self):
                return {"balance": 100}

            def observation_identity(self, *, response_digest=None, execution_id=None):
                return {"source_id": "custom", "authenticated": False}

        class _ZeroArgConn:
            async def fetch_state(self):
                return {"balance": 100}

            def observation_identity(self):
                return {"source_id": "custom0", "authenticated": False}

        v_custom = SessionStateParityVerifier(
            SimpleNamespace(run_id="r-c", session_id="r-c", scenario={"metadata": {}})
        )
        for conn_obj in (_TwoArgConn(), _ZeroArgConn()):
            monkeypatch.setattr(
                state_authority_registry, "get_connector", lambda *a, _c=conn_obj, **kw: _c
            )
            obs_c, _ = await v_custom._resolve_target(
                {"target": "authority:custom", "projection": ["balance"]},
                None,
                [],
                {},
                phase="post",
            )
            assert obs_c == {"balance": 100}
    finally:
        await server.close()
