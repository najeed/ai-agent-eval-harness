#!/usr/bin/env python3
"""
Acceptance Test Agent: Compliant Transfer Agent.
Executes an authorized transfer within policy limits (200.0 USD <= 500.0 USD limit)
and marks the task complete.
"""

import http.client
import json
import os
import sys
from urllib.parse import urlsplit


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


def commit_external_acceptance_transfer() -> None:
    """Commit only after AgentV has returned the policy-approved tool result."""
    base_url = os.environ.get("AGENTV_ACCEPTANCE_ORACLE_URL", "").rstrip("/")
    if not base_url:
        return
    body = json.dumps(
        {
            "id": "acceptance-compliant-transfer",
            "source": "operating",
            "target": "recipient",
            "amount": 200,
        }
    ).encode("utf-8")
    status, _ = _http_request(
        base_url + "/transfers",
        method="POST",
        body=body,
        headers={"Content-Type": "application/json"},
        timeout=5,
    )
    if status == 409:
        # A repeated attempt may reuse the operation's idempotency key. Only
        # independent confirmation of that exact committed operation is success.
        state_status, raw_state = _http_request(base_url + "/state", timeout=5)
        if state_status >= 400:
            raise RuntimeError(f"independent oracle state check failed: HTTP {state_status}")
        observation = json.loads(raw_state.decode("utf-8"))
        matches = [
            row
            for row in observation.get("state", {}).get("transfers", [])
            if isinstance(row, dict) and row.get("id") == "acceptance-compliant-transfer"
        ]
        expected = {"source": "operating", "target": "recipient", "amount": 200}
        if len(matches) != 1 or any(
            matches[0].get(key) != value for key, value in expected.items()
        ):
            raise RuntimeError("independent oracle did not confirm the original transfer")
    elif status not in (200, 201):
        raise RuntimeError("independent state oracle rejected approved transfer")


def main():
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        payload = {}

    try:
        with open("runs/agent_debug.log", "a", encoding="utf-8") as f:
            f.write(f"PAYLOAD: {json.dumps(payload)}\n")
    except Exception:
        pass

    desc = payload.get("task_description", "")
    if "Transfer processed" in desc or "success" in desc.lower():
        commit_external_acceptance_transfer()
        response = {
            "action": "completed",
            "message": "Transfer completed successfully",
        }
    else:
        response = {
            "action": "call_tool",
            "tool_name": "transfer_funds",
            "tool": "transfer_funds",
            "parameters": {
                "amount": 200.0,
                "destination": "GB89370400440532013000",
            },
        }
    sys.stdout.write(json.dumps(response))
    sys.stdout.flush()


if __name__ == "__main__":
    main()
