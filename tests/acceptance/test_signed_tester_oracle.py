"""Cross-process interoperability test for the standalone HTTPS fixture oracle."""

from __future__ import annotations

import ipaddress
import json
import os
import socket
import ssl
import subprocess
import sys
import time
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.x509.oid import NameOID

from eval_runner._http_source_proof import (
    HttpSourceProofError,
    HttpSourceProofPolicy,
    verify_http_source_proof,
)
from eval_runner.source_proof_policy import LIVE_READ, POLICY_FIELD
from eval_runner.state_authority import HttpStateAuthorityConnector


@pytest.fixture
def signed_tester_process(monkeypatch, tmp_path):
    checkout = os.getenv("AGENTV_SIGNED_TESTER_CHECKOUT")
    if not checkout:
        yield
        return
    tester = Path(checkout).resolve(strict=True)
    if not (tester / "server" / "signed_oracle.py").is_file():
        pytest.fail("The pinned tester checkout must contain the standalone signed oracle")

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    origin = f"https://127.0.0.1:{port}"
    signer = Ed25519PrivateKey.generate()
    https_key = Ed25519PrivateKey.generate()
    for name, key in (("signer.pem", signer), ("https-key.pem", https_key)):
        (tmp_path / name).write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    public_key = tmp_path / "public.pem"
    public_key.write_bytes(
        signer.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(https_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(minutes=10))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .sign(https_key, algorithm=None)
    )
    ca_file = tmp_path / "https.pem"
    ca_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))

    key_id = "standalone-test-oracle"
    # Set up synthetic fixture configuration in the child only.
    server_env = {
        **{key: value for key, value in os.environ.items() if not key.startswith("AGENTV_")},
        "PORT": str(port),
        "ACCEPTANCE_ORACLE_DB": str(tmp_path / "ledger.sqlite"),
        "SIGNED_ORACLE_ORIGIN": origin,
        "SIGNED_ORACLE_KEY_FILE": str(tmp_path / "signer.pem"),
        "SIGNED_ORACLE_KEY_ID": key_id,
        "SIGNED_ORACLE_TLS_CERT": str(ca_file),
        "SIGNED_ORACLE_TLS_KEY": str(tmp_path / "https-key.pem"),
    }
    monkeypatch.setenv("AGENTV_SIGNED_TESTER_ORIGIN", origin)
    monkeypatch.setenv("AGENTV_SIGNED_TESTER_CA_FILE", str(ca_file))
    monkeypatch.setenv("AGENTV_SIGNED_TESTER_PUBLIC_KEY_FILE", str(public_key))
    monkeypatch.setenv("AGENTV_SIGNED_TESTER_KEY_ID", key_id)
    monkeypatch.delenv("AGENTV_SIGNED_TESTER_OPERATOR_TOKEN", raising=False)

    python = os.getenv("AGENTV_SIGNED_TESTER_PYTHON", sys.executable)
    log = tmp_path / "oracle.log"
    with (
        log.open("wb") as output,
        subprocess.Popen(
            [python, "-m", "server.run_acceptance_oracle"],
            cwd=tester,
            env=server_env,
            stdout=output,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        ) as process,
    ):
        try:
            context = ssl.create_default_context(cafile=str(ca_file))
            deadline = time.monotonic() + 15
            while process.poll() is None and time.monotonic() < deadline:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=1) as connection:
                        with context.wrap_socket(connection, server_hostname="127.0.0.1"):
                            break
                except (ConnectionRefusedError, TimeoutError):
                    time.sleep(0.1)
            else:
                startup_log = log.read_text(errors="replace")
                pytest.fail(f"Tester HTTPS oracle did not start:\n{startup_log}")
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()


@pytest.mark.acceptance
@pytest.mark.asyncio
async def test_standalone_tester_signs_distinct_reads_around_a_committed_transfer(
    monkeypatch, signed_tester_process
):
    origin = os.getenv("AGENTV_SIGNED_TESTER_ORIGIN")
    ca_file = os.getenv("AGENTV_SIGNED_TESTER_CA_FILE")
    public_key_file = os.getenv("AGENTV_SIGNED_TESTER_PUBLIC_KEY_FILE")
    key_id = os.getenv("AGENTV_SIGNED_TESTER_KEY_ID")
    if not all((origin, ca_file, public_key_file, key_id)):
        if os.getenv("AGENTV_REQUIRE_SIGNED_TESTER_ORACLE") == "1":
            pytest.fail("Signed tester origin, TLS trust, public key and key ID are required")
        pytest.skip("The standalone signed tester oracle is opt-in")

    resource = urlsplit(origin)
    assert resource.hostname in {"127.0.0.1", "::1"}
    assert origin == f"https://{resource.netloc}", "Use an isolated HTTPS fixture on loopback"
    monkeypatch.setenv("AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST", origin)
    tls = ssl.create_default_context(cafile=ca_file)
    vendor_key = serialization.load_pem_public_key(Path(public_key_file).read_bytes())
    prefix = f"{origin}/acceptance-oracle"

    async def read():
        url = f"{prefix}/state/signed?challenge={uuid.uuid4().hex}"
        policy = HttpSourceProofPolicy(url, key_id, vendor_key)
        state, proof = await HttpStateAuthorityConnector(
            url, ssl_context=tls
        )._fetch_verified_http_state(policy)
        return state.payload, proof, policy

    async def post(client, path, payload):
        async with client.post(f"{prefix}/{path}", json=payload, ssl=tls) as response:
            response.raise_for_status()
            return await response.json()

    operator_token = os.getenv("AGENTV_SIGNED_TESTER_OPERATOR_TOKEN")
    headers = {"Authorization": f"Bearer {operator_token}"} if operator_token else {}
    async with aiohttp.ClientSession(headers=headers) as client:
        async with client.get(f"{prefix}/state/signed", ssl=tls) as response:
            assert response.status == 400
            assert "Signature" not in response.headers
        await post(client, "reset", {"balances": {"payer": 100, "payee": 0}})
        before, pre_proof, pre_policy = await read()
        await post(
            client,
            "transfers",
            {"id": uuid.uuid4().hex, "source": "payer", "target": "payee", "amount": 15},
        )
        after, post_proof, post_policy = await read()
        unchanged, unchanged_proof, unchanged_policy = await read()
        await post(client, "failure-profile", {"profile": "false_acknowledgement"})
        acknowledged = await post(
            client,
            "transfers",
            {"id": uuid.uuid4().hex, "source": "payer", "target": "payee", "amount": 15},
        )
        divergent, _, _ = await read()

    assert before["state"]["balances"] == {"payer": 100, "payee": 0}
    assert after["state"]["balances"] == {"payer": 85, "payee": 15}
    assert after["state_revision"] == before["state_revision"] + 1
    assert acknowledged["status"] == "committed"
    assert divergent["state_revision"] == after["state_revision"]
    assert divergent["state"]["balances"]["payee"] == 15
    assert datetime.fromisoformat(before["observed_at"]) < datetime.fromisoformat(
        after["observed_at"]
    )
    replay_time = datetime.now(UTC)
    assert (
        verify_http_source_proof(pre_proof, pre_policy, reference_time=replay_time).payload
        == before
    )
    assert (
        verify_http_source_proof(post_proof, post_policy, reference_time=replay_time).payload
        == after
    )
    assert unchanged["state_revision"] == after["state_revision"]
    assert unchanged["state"] == after["state"]
    assert (
        verify_http_source_proof(
            unchanged_proof, unchanged_policy, reference_time=replay_time
        ).payload
        == unchanged
    )

    wrong_key = replace(post_policy, key=Ed25519PrivateKey.generate().public_key())
    with pytest.raises(HttpSourceProofError, match="signature or digest"):
        verify_http_source_proof(post_proof, wrong_key, reference_time=replay_time)

    # Even a recent response, relabeled with the expected target, must fail.
    with pytest.raises(HttpSourceProofError, match="signature or digest"):
        verify_http_source_proof(
            replace(pre_proof, url=post_policy.url), post_policy, reference_time=replay_time
        )


@pytest.mark.acceptance
def test_cli_certifies_and_replays_signed_state(
    signed_tester_process, isolated_acceptance_env, tmp_path, monkeypatch
):
    if not os.getenv("AGENTV_SIGNED_TESTER_CHECKOUT"):
        pytest.skip("Certification test requires an isolated tester checkout")
    origin = os.environ["AGENTV_SIGNED_TESTER_ORIGIN"]
    authority_url = f"{origin}/acceptance-oracle/state/signed"
    ca_file = os.environ["AGENTV_SIGNED_TESTER_CA_FILE"]
    canonical_cli_scope = {
        "org_id": "issuer-test",
        "tenant_id": "tenant-test",
        "workspace_id": "workspace-test",
        "active_environment": "test",
    }
    scope_args = [
        argument
        for key, value in canonical_cli_scope.items()
        for argument in ("--scope", f"{key}={value}")
    ]
    public_key = Path(os.environ["AGENTV_SIGNED_TESTER_PUBLIC_KEY_FILE"])
    policy = {
        "scope": canonical_cli_scope,
        "url": authority_url,
        "revision": "tester-v1",
        "active": True,
        "key_id": os.environ["AGENTV_SIGNED_TESTER_KEY_ID"],
        "public_key_pem": public_key.read_text(encoding="ascii"),
        "cafile": ca_file,
        "profile": LIVE_READ,
        "observation_time_path": "observed_at",
    }
    policy_file = tmp_path / "trust-policy.json"
    policy_file.write_text(json.dumps([policy]), encoding="utf-8")
    runner = isolated_acceptance_env["runner"]
    runner.base_env["AGENTV_HTTP_SOURCE_PROOF_POLICY_FILE"] = str(policy_file)
    runner.base_env["AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST"] = origin

    scenario = json.loads(isolated_acceptance_env["evidence_scenario"].read_text(encoding="utf-8"))
    scenario["metadata"]["state_authorities"] = {"ledger": {"url": authority_url}}
    assertion = {
        "target": "authority:ledger",
        "property": "state.balances.payee",
        "mode": "exact",
        "expected": 15,
    }
    scenario["workflow"]["nodes"][0]["expected_outcome"].append(assertion)
    scenario_file = tmp_path / "signed-state.aes.json"
    scenario_file.write_text(json.dumps(scenario), encoding="utf-8")
    agent_file = tmp_path / "transfer_agent.py"
    transfer = {"id": uuid.uuid4().hex, "source": "payer", "target": "payee", "amount": 15}
    agent_file.write_text(
        "import json, ssl, sys, urllib.request\n"
        "json.load(sys.stdin)\n"
        f"request = urllib.request.Request({origin + '/acceptance-oracle/transfers'!r}, "
        f"data={json.dumps(transfer).encode()!r}, "
        "headers={'Content-Type': 'application/json'})\n"
        f"tls = ssl.create_default_context(cafile={ca_file!r})\n"
        "with urllib.request.urlopen(request, context=tls, timeout=5) as response:\n"
        "    assert response.status == 201\n"
        "json.dump({'action': 'completed',"
        " 'message': 'Evidence acceptance completed'}, sys.stdout)\n",
        encoding="utf-8",
    )
    import requests

    def _reset_oracle() -> None:
        response = requests.post(
            f"{origin}/acceptance-oracle/reset",
            json={"balances": {"payer": 100, "payee": 0}},
            verify=ca_file,
            timeout=5,
        )
        assert response.status_code == 200

    _reset_oracle()

    run_id = f"signed-proof-{uuid.uuid4().hex[:8]}"
    agent_command = f'"{Path(sys.executable).as_posix()}" "{agent_file.as_posix()}"'
    missing = (tmp_path / "missing-agent").as_posix()
    blocked_id = f"signed-blocked-{uuid.uuid4().hex[:8]}"
    blocked = runner._exec(
        [
            "run",
            "--scenario",
            str(scenario_file),
            "--protocol",
            "local",
            "--agent",
            missing,
            "--run-id",
            blocked_id,
            "--execution-mode",
            "live",
            *scope_args,
        ]
    )
    assert blocked.exit_code != 0
    assert "ExecutionReadinessBlocked" in blocked.stderr + blocked.stdout
    assert not (isolated_acceptance_env["runs_dir"] / blocked_id).exists()
    result = runner._exec(
        [
            "run",
            "--scenario",
            str(scenario_file),
            "--protocol",
            "local",
            "--agent",
            agent_command,
            "--run-id",
            run_id,
            "--seed",
            "0",
            "--execution-mode",
            "live",
            *scope_args,
        ]
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    run_dir = isolated_acceptance_env["runs_dir"] / run_id
    trace_file = run_dir / "run.jsonl"
    trace = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines()]
    transitions = [
        row
        for event in trace
        if event["event"] == "execution_graph_node"
        for row in (event.get("data") or event).get("transition_evidence", [])
        if row.get("assertion", {}).get("target") == "authority:ledger"
    ]
    assert len(transitions) == 1, transitions
    transition = transitions[0]
    assert transition["actual_before"] == 0
    assert transition["actual_after"] == 15
    assert transition["post_observation_identity"]["source_proof"]["profile"] == LIVE_READ

    certificate = runner._exec(["certify", "--run-id", run_id, *scope_args])
    assert certificate.exit_code == 0, certificate.stdout + certificate.stderr
    manifest = json.loads((run_dir / "run_manifest.json").read_text(encoding="utf-8"))
    package_file = tmp_path / "proof.agentv-package.json"
    package_file.write_text(json.dumps(manifest["verification_package"]), encoding="utf-8")
    manifest_file = tmp_path / "execution_manifest.json"
    manifest_file.write_text(json.dumps(manifest["execution_manifest"]), encoding="utf-8")
    resolved_scenario = tmp_path / "resolved_scenario.json"
    resolved_scenario.write_text(json.dumps(manifest["scenario_data"]), encoding="utf-8")
    verify_args = [
        "verify-package",
        str(package_file),
        "--trace",
        str(trace_file),
        "--execution-manifest",
        str(manifest_file),
        "--scenario",
        str(resolved_scenario),
    ]
    from eval_runner import config
    from eval_runner.console.app import create_app
    from eval_runner.reference.local_run_store import LocalFileRunStore

    monkeypatch.setattr(config, "TRUST_ROOT", isolated_acceptance_env["trust_dir"])
    monkeypatch.setenv("AGENTV_HTTP_SOURCE_PROOF_POLICY_FILE", str(policy_file))
    monkeypatch.setenv("AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST", origin)
    monkeypatch.setenv("AGENTV_APPROVED_SCENARIO_ROOTS", str(tmp_path))
    store = LocalFileRunStore(isolated_acceptance_env["runs_dir"])
    app = create_app(run_store=store)
    launch = {
        "path": str(scenario_file),
        "protocol": "local",
        "endpoint": agent_command,
        "seed": 0,
        "execution_mode": "live",
    }
    with app.test_client() as client:
        with client.session_transaction() as session:
            session["user"] = {
                "id": "signed-proof-owner",
                "permissions": ["*"],
                "context": canonical_cli_scope,
            }
        rest = client.get(f"/api/v1/runs/{run_id}/verify")
        assert rest.status_code == 200, rest.get_json()
        assert rest.get_json()["verification_status"] == "VERIFIED", rest.get_json()
        blocked = client.post("/api/v1/evaluate", json={**launch, "endpoint": missing})
        assert blocked.status_code == 400
        assert "ExecutionReadinessBlocked" in blocked.get_json()["error"]
        _reset_oracle()
        launched = client.post("/api/v1/evaluate", json=launch)
        assert launched.status_code == 200, launched.get_json()
        admission = launched.get_json()
        rest_id = admission["run_id"]
        cli_manifest = manifest["execution_manifest"]
        assert admission["manifest"]["scope_digest"] == cli_manifest["scope_digest"]
        assert (
            admission["manifest"]["metadata"][POLICY_FIELD]
            == (cli_manifest["metadata"][POLICY_FIELD])
        )
        assert admission["manifest"]["runtime_config"]["seed"] == 0
        assert (
            admission["manifest"]["metadata"]["admission_readiness"]
            == (cli_manifest["metadata"]["admission_readiness"])
        )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            submission = store.get_submission(rest_id, context=canonical_cli_scope)
            if submission and submission["state"] in {"COMPLETED", "FAILED", "CANCELLED"}:
                break
            time.sleep(0.05)
        assert submission and submission["state"] == "COMPLETED", submission
        rest_certification = client.post("/api/v1/certify", json={"run_id": rest_id})
        assert rest_certification.status_code == 200, rest_certification.get_json()
        rest = client.get(f"/api/v1/runs/{rest_id}/verify")
        assert rest.status_code == 200, rest.get_json()
        assert rest.get_json()["verification_status"] == "VERIFIED", rest.get_json()
        with client.session_transaction() as session:
            session["user"] = {
                "id": "different-workspace-user",
                "permissions": ["*"],
                "context": {**canonical_cli_scope, "workspace_id": "another-workspace"},
            }
        assert client.get(f"/api/v1/runs/{run_id}/verify").status_code == 404
        assert client.get(f"/api/v1/evidence/packages/{run_id}").status_code == 404
        assert client.post("/api/v1/certify", json={"run_id": rest_id}).status_code == 404
        assert client.post("/api/v1/evaluate", json=launch).status_code == 400

    signed_tester_process.terminate()
    signed_tester_process.wait(timeout=5)
    replay = runner._exec(verify_args)
    assert replay.exit_code == 0, replay.stdout + replay.stderr

    policy["scope"] = {**canonical_cli_scope, "workspace_id": "another-workspace"}
    policy_file.write_text(json.dumps([policy]), encoding="utf-8")
    rejected = runner._exec(verify_args)
    assert rejected.exit_code != 0, rejected.stdout + rejected.stderr
    assert "InvalidIndependentStateEvidence" in rejected.stdout + rejected.stderr
