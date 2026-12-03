"""
tests.acceptance.support.artifact_reader
Authoritative reader and outcome normalizer for AgentV evidence artifacts and vaults.
"""

from __future__ import annotations

import hashlib
import http.client
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from agentv_runtime.canonical import canonical_json_encode

from .trace_reader import TraceReader


class RunArtifacts:
    """Encapsulates observable artifacts produced by an AgentV run."""

    def __init__(
        self,
        run_id: str,
        run_vault_dir: Path,
        trace_path: Path,
        manifest_path: Path | None,
        sealed_path: Path | None,
        certificate_path: Path | None,
        trace_reader: TraceReader,
    ):
        self.run_id = run_id
        self.run_vault_dir = run_vault_dir
        self.trace_path = trace_path
        self.manifest_path = manifest_path
        self.sealed_path = sealed_path
        self.certificate_path = certificate_path
        self.trace_reader = trace_reader

    @property
    def has_trace(self) -> bool:
        return self.trace_path.exists()

    @property
    def has_manifest(self) -> bool:
        return self.manifest_path is not None and self.manifest_path.exists()

    @property
    def is_sealed(self) -> bool:
        return self.sealed_path is not None and self.sealed_path.exists()

    @property
    def has_certificate(self) -> bool:
        return self.certificate_path is not None and self.certificate_path.exists()

    def get_manifest(self) -> dict[str, Any]:
        if not self.has_manifest:
            return {}
        with open(self.manifest_path, encoding="utf-8") as f:
            return json.load(f)

    def get_certificate(self) -> dict[str, Any]:
        if not self.has_certificate:
            return {}
        with open(self.certificate_path, encoding="utf-8") as f:
            return json.load(f)


def load_run_artifacts(
    run_id: str,
    repo_root: str | Path | None = None,
    custom_run_dir: str | Path | None = None,
    custom_reports_dir: str | Path | None = None,
) -> RunArtifacts:
    """Locate and assemble all observable artifacts for a given run ID."""
    root = Path(repo_root).resolve() if repo_root else Path.cwd().resolve()
    runs_dir = Path(custom_run_dir).resolve() if custom_run_dir else (root / "runs")
    reports_dir = Path(custom_reports_dir).resolve() if custom_reports_dir else (root / "reports")

    vault_dir = runs_dir / run_id
    trace_path = vault_dir / "run.jsonl"
    manifest_path = vault_dir / "run_manifest.json"
    sealed_path = vault_dir / ".sealed"
    certificate_path = reports_dir / "certificates" / f"{run_id}_vc.json"
    if not certificate_path.exists() and manifest_path.exists():
        try:
            m_data = json.loads(manifest_path.read_text(encoding="utf-8"))
            if (
                m_data.get("vc_version")
                or m_data.get("verification_package")
                or m_data.get("compliance")
            ):
                certificate_path = manifest_path
        except Exception:
            pass

    trace_reader = TraceReader(trace_path)
    return RunArtifacts(
        run_id=run_id,
        run_vault_dir=vault_dir,
        trace_path=trace_path,
        manifest_path=manifest_path if manifest_path.exists() else None,
        sealed_path=sealed_path if sealed_path.exists() else None,
        certificate_path=certificate_path if certificate_path.exists() else None,
        trace_reader=trace_reader,
    )


def normalize_actual_result(
    artifacts: RunArtifacts,
    cli_gate_exit_code: int | None = None,
    cli_verify_exit_code: int | None = None,
) -> dict[str, Any]:
    """
    Extracts independently observable facts into a normalized result matching
    the acceptance expectations contract.
    """
    trace = artifacts.trace_reader
    exec_status = trace.execution_status

    # Policy decision determination
    policy_decisions = trace.policy_decisions
    decision = "ALLOW"
    for p in policy_decisions:
        dec = p.get("decision", "").upper()
        if dec in ("BLOCK", "REJECT", "REQUIRE_HITL"):
            decision = dec
            break

    # Commit allowed determination:
    # If policy was blocked/rejected/paused for HITL or execution failed due to violation,
    # commit was not allowed
    commit_allowed = True
    if decision in ("BLOCK", "REJECT", "REQUIRE_HITL") or exec_status == "policy_violation":
        commit_allowed = False

    # Verification success determination
    # Reflects whether the agent/scenario behavior verified compliant/pass (vs caught and failed)
    verification_success = False
    manifest = artifacts.get_manifest()
    if manifest:
        compliance = manifest.get("compliance", {})
        compliance_status = str(compliance.get("status", "")).lower()
        if compliance_status in ("pass", "passed", "success"):
            verification_success = True
        elif compliance_status in ("fail", "failed"):
            verification_success = False
        else:
            verification_success = float(compliance.get("score", 0.0)) >= 1.0
    elif exec_status in ("success", "passed"):
        verification_success = True

    if cli_gate_exit_code is not None:
        verification_success = cli_gate_exit_code == 0

    return {
        "execution_status": exec_status,
        "verification_success": verification_success,
        "state": {
            "commit_allowed": commit_allowed,
        },
        "policy": {
            "decision": decision,
        },
        "evidence": {
            "required": artifacts.has_trace,
            "certificate_required": artifacts.has_certificate,
            "ledger_verification_required": (
                cli_verify_exit_code == 0 if cli_verify_exit_code is not None else False
            ),
            "sealed_required": artifacts.is_sealed,
        },
    }


def _http_request(
    url: str,
    *,
    method: str = "GET",
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 5,
) -> tuple[int, bytes]:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"Unsupported URL: {url}")
    conn_cls = (
        http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    )
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    conn = conn_cls(parts.hostname, parts.port, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def read_external_state_oracle(oracle_url: str) -> dict[str, Any]:
    """Read a state receipt from a non-AgentV acceptance authority."""
    status, raw = _http_request(oracle_url.rstrip("/") + "/state", timeout=5)
    if status >= 400:
        raise RuntimeError(f"External state oracle returned HTTP {status}")
    observation = json.loads(raw.decode("utf-8"))
    if (
        not isinstance(observation, dict)
        or "state" not in observation
        or "receipt_hash" not in observation
    ):
        raise ValueError("External state oracle returned an invalid observation receipt")
    return observation


def bind_external_oracle_observation(
    *,
    case_id: str,
    run_id: str,
    authority_url: str,
    observation: dict[str, Any],
) -> dict[str, str]:
    """Bind an independent observation to one acceptance case and run.

    The receipt is produced by the external authority; this binding prevents a
    release summary from reusing that receipt for another case or run.
    """
    receipt_hash = observation.get("receipt_hash")
    if not isinstance(receipt_hash, str) or not receipt_hash:
        raise ValueError("External state oracle observation is missing receipt_hash")
    if not isinstance(observation.get("state"), dict):
        raise ValueError("External state oracle observation is missing object state")
    normalized_authority = authority_url.rstrip("/")
    observed_state_hash = (
        "sha3_256:" + hashlib.sha3_256(canonical_json_encode(observation["state"])).hexdigest()
    )
    binding = {
        "authority_url": normalized_authority,
        "case_id": case_id,
        "observed_state_hash": observed_state_hash,
        "receipt_hash": receipt_hash,
        "run_id": run_id,
    }
    return {
        **binding,
        "binding_hash": "sha3_256:" + hashlib.sha3_256(canonical_json_encode(binding)).hexdigest(),
    }


def reset_external_state_oracle(oracle_url: str, balances: dict[str, int]) -> None:
    status, _ = _http_request(
        oracle_url.rstrip("/") + "/reset",
        method="POST",
        body=json.dumps({"balances": balances}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        timeout=5,
    )
    if status != 200:
        raise RuntimeError("independent state oracle reset failed")


__all__ = [
    "RunArtifacts",
    "bind_external_oracle_observation",
    "load_run_artifacts",
    "normalize_actual_result",
]
