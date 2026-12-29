"""Public projections for generic run evidence, independent of persistence models.

External receipt hashes bind normalized, exact JSON values before event-bus
redaction. Public redacted fields cannot in general reproduce that digest.
Projection validates structural facts; it does not authenticate their producer.
"""

from __future__ import annotations

import hashlib
import math
from datetime import datetime
from typing import Any

from agentv_runtime.canonical import canonical_json_encode

MISSING = object()


class RunEventProjectionError(ValueError):
    """Required run evidence cannot be projected without inventing facts."""


def _text(value: Any, name: str, *, empty: bool = False) -> str:
    if not isinstance(value, str) or (not empty and not value.strip()):
        raise RunEventProjectionError(f"RunEventProjection: {name} must be a string")
    return value


def _number(value: Any, name: str, *, nullable: bool = False) -> float | None:
    if value is None and nullable:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise RunEventProjectionError(f"RunEventProjection: {name} must be finite")
    return float(value)


def _counter(value: Any, name: str, minimum: int) -> int:
    if type(value) is not int or value < minimum:
        raise RunEventProjectionError(f"RunEventProjection: {name} must be >= {minimum}")
    return value


def first_present(data: dict, names: tuple[str, ...], default: Any = MISSING) -> Any:
    """Extract supported adapter fields by presence, never by value truthiness."""
    for name in names:
        if name in data:
            return data[name]
    return default


def external_tool_payloads(
    *,
    run_id,
    node_id,
    attempt_id,
    execution_instance_id,
    turn,
    order,
    tool,
    arguments,
    protocol,
    endpoint,
    result=MISSING,
    result_summary=MISSING,
) -> tuple[dict, dict | None]:
    identity = {
        key: _text(value, key)
        for key, value in {
            "run_id": run_id,
            "node_id": node_id,
            "attempt_id": attempt_id,
            "execution_instance_id": execution_instance_id,
            "tool": tool,
            "protocol": protocol,
            "endpoint": endpoint,
        }.items()
    }
    identity.update(
        task_id=identity["node_id"],
        turn=_counter(turn, "turn", 1),
        order=_counter(order, "order", 0),
        source="external_agent_telemetry",
        provenance="reported",
    )
    receipt = {
        "order": order,
        "tool": tool,
        "arguments": arguments,
        "endpoint": endpoint,
        "protocol": protocol,
    }
    if result is not MISSING:
        receipt["result"] = result
    if result_summary is not MISSING:
        receipt["result_summary"] = result_summary
    try:
        encoded = canonical_json_encode(receipt)
    except (TypeError, ValueError, OverflowError) as exc:
        raise RunEventProjectionError("External receipt is not canonical JSON") from exc
    identity["receipt_hash"] = "sha3_256:" + hashlib.sha3_256(encoded).hexdigest()
    call = {**identity, "arguments": arguments}
    returned = None if result is MISSING else {**identity, "result": result}
    if returned is not None and result_summary is not MISSING:
        returned["result_summary"] = result_summary
    return call, returned


def public_approval_payload(request, *, resolved: bool = False) -> dict:
    """Project an approval fact without storage metadata, payloads or credentials."""
    status = _text(request.status, "status")
    if status not in ({"APPROVED", "REJECTED"} if resolved else {"PENDING"}):
        raise RunEventProjectionError("Approval event has an invalid lifecycle status")
    scope = request.scope
    if not isinstance(scope, dict) or any(
        not isinstance(key, str) or not isinstance(value, str) for key, value in scope.items()
    ):
        raise RunEventProjectionError("Approval scope must be a string mapping")
    metadata = request.metadata if isinstance(request.metadata, dict) else {}
    created = request.created_at
    if not isinstance(created, datetime):
        raise RunEventProjectionError("Approval creation time is unavailable")
    payload = {
        "run_id": _text(request.run_id, "run_id"),
        "approval_token": _text(request.approval_token, "approval_token"),
        "turn_index": _counter(request.turn_index, "turn_index", 0),
        "status": status,
        "scope": dict(scope),
        "scope_digest": _text(request.scope_digest, "scope_digest", empty=True),
        "outbound_payload_hash": _text(request.outbound_payload_hash, "outbound_payload_hash"),
        "prompt": _text(request.prompt, "prompt", empty=True),
        "created_at": created.isoformat(),
        "task_id": metadata.get("task_id"),
        "pause_start_ts": _number(metadata.get("pause_start_ts"), "pause_start_ts", nullable=True),
    }
    for key in ("required_role", "checkpoint_id", "manifest_id", "rule_id"):
        value = getattr(request, key, None)
        payload[key] = None if value is None else _text(value, key, empty=True)
    if payload["task_id"] is not None:
        _text(payload["task_id"], "task_id")
    if resolved:
        # These are authenticated record references, not caller credentials.
        payload.update(
            decision=status,
            decided_by=_text(request.decided_by, "decided_by"),
            decision_reason=request.decision_reason,
            decision_ts=_timestamp(request.decided_at),
        )
        if payload["decision_reason"] is not None:
            _text(payload["decision_reason"], "decision_reason", empty=True)
    return payload


def _timestamp(value: Any) -> float | None:
    if isinstance(value, datetime):
        value = value.timestamp()
    return _number(value, "timestamp", nullable=True)


def hitl_pause_payload(
    *,
    run_id,
    task_id,
    prompt,
    pause_start_ts,
    pre_pause_duration_ms=None,
    approval_token=None,
    checkpoint_id=None,
) -> dict:
    pause = _number(pause_start_ts, "pause_start_ts", nullable=True)
    payload = {
        "run_id": _text(run_id, "run_id"),
        "task_id": _text(task_id, "task_id"),
        "prompt": _text(prompt, "prompt", empty=True),
        "status": "PAUSED_FOR_APPROVAL",
        "pause_start_ts": pause,
        "pre_pause_duration_ms": _number(
            pre_pause_duration_ms, "pre_pause_duration_ms", nullable=True
        ),
        "timing_unavailable_reason": None if pause is not None else "pause_start_unavailable",
    }
    if payload["pre_pause_duration_ms"] is not None and payload["pre_pause_duration_ms"] < 0:
        raise RunEventProjectionError("Pre-pause duration cannot be negative")
    for key, value in (("approval_token", approval_token), ("checkpoint_id", checkpoint_id)):
        if value is not None and not (key == "checkpoint_id" and value == ""):
            payload[key] = _text(value, key)
    return payload


def hitl_resume_payload(
    *,
    run_id,
    task_id,
    response,
    pause_start_ts,
    resume_ts,
    decision_ts=None,
    pre_pause_duration_ms=None,
    approval_token=None,
) -> dict:
    pause = _number(pause_start_ts, "pause_start_ts", nullable=True)
    resumed = _number(resume_ts, "resume_ts")
    decision = _timestamp(decision_ts)
    reason = None
    if pause is None:
        reason = "pause_start_unavailable"
    elif resumed < pause or (decision is not None and (decision < pause or decision > resumed)):
        reason = "clock_ordering_unavailable"
    payload = {
        "run_id": _text(run_id, "run_id"),
        "task_id": _text(task_id, "task_id"),
        "response": _text(response, "response", empty=True),
        "status": "RESUMED",
        "pause_start_ts": pause,
        "resume_ts": resumed,
        "decision_ts": decision,
        "wait_duration_ms": None if reason else round((resumed - pause) * 1000, 2),
        "pre_pause_duration_ms": _number(
            pre_pause_duration_ms, "pre_pause_duration_ms", nullable=True
        ),
        "timing_unavailable_reason": reason,
    }
    if payload["pre_pause_duration_ms"] is not None and payload["pre_pause_duration_ms"] < 0:
        raise RunEventProjectionError("Pre-pause duration cannot be negative")
    if approval_token is not None:
        payload["approval_token"] = _text(approval_token, "approval_token")
    return payload


def external_human_input_payload(*, adapter, agent_id, message) -> dict:
    return {
        "adapter": _text(adapter, "adapter"),
        "agent_id": _text(agent_id, "agent_id"),
        "message": _text(message, "message", empty=True),
        "source": "external_agent_telemetry",
        "provenance": "reported",
    }
