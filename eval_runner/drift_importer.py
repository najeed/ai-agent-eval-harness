"""Strict native-recording importer for AES v1.4 draft scenarios."""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from jsonschema import ValidationError

from agentv_runtime.canonical import canonical_json_encode

from .loader import get_scenario_validator

_SUPPORTED_FORMATS = {"json", "jsonl"}
_SUPPORTED_EXECUTION_MODES = {"live", "simulated", "hybrid"}
MAX_BYTES = 2 * 1024 * 1024
MAX_TURNS = 100


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key detected: {key!r}")
        obj[key] = value
    return obj


def _reject_non_finite_constant(token: str) -> Any:
    raise ValueError(f"Invalid non-finite JSON constant: {token!r}")


def _loads_strict_json(text: str) -> Any:
    def finite_float(value):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("Non-finite JSON number")
        return number

    try:
        return json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_non_finite_constant,
            parse_float=finite_float,
        )
    except json.JSONDecodeError as exc:
        raise ValueError(f"Malformed JSON payload: {exc}") from exc


def _read_regular_file_bytes(path: Path, label: str) -> bytes:
    path = path.absolute()
    if any(part.is_symlink() or part.is_junction() for part in (path, *path.parents)):
        raise ValueError(f"{label} must be an existing unlinked regular file")
    if not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError(f"{label} must be an existing unlinked regular file: {path}")
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError(f"{label} exceeds maximum size of {MAX_BYTES} bytes: {path}")
    return data


def local_file(path: Path | str) -> bytes:
    """Read a bounded, unlinked regular local file."""
    return _read_regular_file_bytes(Path(path), "Input file")


def strict_json(payload: bytes) -> Any:
    """Decode UTF-8 bytes and parse strict JSON (rejecting duplicate keys/non-finite numbers)."""
    if len(payload) > MAX_BYTES:
        raise ValueError("JSON input exceeds 2 MiB")
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"JSON payload must be valid UTF-8: {exc}") from exc
    return _loads_strict_json(text)


def recording_turns(
    events: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Validate non-empty recording event dicts and extract completed turns."""
    if (
        not isinstance(events, list)
        or not 3 <= len(events) <= 1 + 2 * MAX_TURNS
        or len(events) % 2 != 1
        or not all(isinstance(item, dict) for item in events)
    ):
        raise ValueError("Expected run_start and 1..100 completed recorder turns")
    start = events[0]
    if (
        start.get("event") != "run_start"
        or start.get("scenario") != "recorded_session"
        or not isinstance(start.get("run_id"), str)
        or not start["run_id"].strip()
        or any(event.get("run_id", start["run_id"]) != start["run_id"] for event in events)
    ):
        raise ValueError("Expected a consistent native recording identity")
    turns = []
    for index in range(1, len(events), 2):
        request, response = events[index : index + 2]
        if (
            request.get("event") != "agent_request"
            or not isinstance(request.get("task"), str)
            or not request["task"].strip()
            or response.get("event") != "agent_response"
            or not isinstance(response.get("content"), dict)
        ):
            raise ValueError("Expected ordered completed agent_request/agent_response pairs")
        turns.append(request)
    return events, turns


def parse_recording(payload: bytes, fmt: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse and strictly validate a native recording payload in JSON or JSONL format."""
    if len(payload) > MAX_BYTES:
        raise ValueError(f"Recording payload exceeds maximum size of {MAX_BYTES} bytes")
    if fmt not in _SUPPORTED_FORMATS:
        raise ValueError(
            f"Unsupported recording format {fmt!r}; expected one of {sorted(_SUPPORTED_FORMATS)}"
        )

    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"Recording payload must be valid UTF-8: {exc}") from exc

    if fmt == "json":
        parsed = _loads_strict_json(text)
        if not isinstance(parsed, list):
            raise ValueError("JSON recording must be a top-level array of event objects")
        events = parsed
    else:
        events = []
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            item = _loads_strict_json(stripped)
            if not isinstance(item, dict):
                raise ValueError("Each JSONL recording line must decode to a JSON object")
            events.append(item)

    return recording_turns(events)


def serialize_draft(draft: dict[str, Any]) -> bytes:
    """Serialize a draft scenario deterministically to UTF-8 JSON bytes."""
    payload = canonical_json_encode(draft) + b"\n"
    if len(payload) > MAX_BYTES:
        raise ValueError("Imported draft exceeds 2 MiB")
    return payload


def publish_draft(output_path: str | Path, content: bytes) -> Path:
    """Atomically write a draft artifact without overwriting an existing file."""
    path = Path(output_path).absolute()
    if path.suffix != ".json" or not path.parent.is_dir():
        raise ValueError("Output requires an existing parent and a new .json path")
    if any(part.is_symlink() or part.is_junction() for part in (path, *path.parents)):
        raise ValueError("Linked output paths are not approved")
    descriptor, name = tempfile.mkstemp(prefix=".agentv-import-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
    return path


def _validate_expectations_obj(data: Any, turn_count: int) -> dict[str, list[dict[str, Any]]]:
    if not isinstance(data, dict):
        raise ValueError("Expectations must be a JSON object mapping every turn-N key")

    expected_keys = {f"turn-{idx}" for idx in range(1, turn_count + 1)}
    if set(data.keys()) != expected_keys:
        raise ValueError("Expectations must provide assertions for every turn-N in the recording")

    validated: dict[str, list[dict[str, Any]]] = {}
    for key in sorted(expected_keys, key=lambda k: int(k.split("-", 1)[1])):
        assertions = data[key]
        if (
            not isinstance(assertions, list)
            or not assertions
            or not all(isinstance(item, dict) for item in assertions)
        ):
            raise ValueError(
                f"Expectations for {key} must be a non-empty list of assertion objects"
            )
        validated[key] = assertions
    return validated


def build_recording_scenario(
    events: list[dict[str, Any]],
    expectations_data: Any,
    *,
    scenario_id: str,
    execution_mode: str,
    industry: str = "general",
    description: str = "Imported strict native recording",
) -> dict[str, Any]:
    """Build and AES-validate a draft scenario from parsed recording events and expectations."""
    if execution_mode not in _SUPPORTED_EXECUTION_MODES:
        supported = sorted(_SUPPORTED_EXECUTION_MODES)
        raise ValueError(
            f"Unsupported execution_mode {execution_mode!r}; expected one of {supported}"
        )
    if not isinstance(scenario_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", scenario_id):
        raise ValueError("scenario_id must be a bounded identifier")

    _, turns = recording_turns(events)
    expectations = _validate_expectations_obj(expectations_data, len(turns))

    nodes = [
        {
            "id": f"turn-{idx}",
            "task_description": req["task"],
            "expected_outcome": expectations[f"turn-{idx}"],
        }
        for idx, req in enumerate(turns, start=1)
    ]
    edges = [{"from": f"turn-{idx}", "to": f"turn-{idx + 1}"} for idx in range(1, len(turns))]

    scenario = {
        "aes_version": 1.4,
        "industry": industry,
        "use_case": "production_replay",
        "description": description,
        "metadata": {
            "id": scenario_id,
            "name": f"Imported Drift: {scenario_id}",
            "compliance_level": "Standard",
            "execution_mode": execution_mode,
            "recorded_history": events,
        },
        "workflow": {
            "nodes": nodes,
            "edges": edges,
        },
        "evaluation": {},
    }
    try:
        get_scenario_validator().validate(scenario)
    except ValidationError as exc:
        raise ValueError(f"Generated scenario failed schema validation: {exc.message}") from exc
    from .execution_ir import compile_workflow
    from .metrics import MetricRegistry

    plan = compile_workflow(scenario)
    for oracle in plan.evaluation_plan.oracles.values():
        if oracle.resolver == "metrics_calculator":
            metric = oracle.definition.get("metric")
            if not metric or MetricRegistry.get(metric) is None:
                raise ValueError("Imported assertions reference an unavailable metric")
    return scenario


def import_trace_as_scenario(
    trace_path: Path,
    *,
    format: str,
    expectations_path: Path,
    scenario_id: str,
    execution_mode: str,
    industry: str,
    output_path: Path,
) -> dict[str, Any]:
    """Compile a strict native recording and turn expectations into a draft AES v1.4 scenario."""
    if output_path.is_symlink():
        raise ValueError(f"Output path must not be a symlink: {output_path}")
    if output_path.exists():
        raise FileExistsError(f"Refusing to overwrite existing output: {output_path}")

    trace_bytes = _read_regular_file_bytes(trace_path, "Trace file")
    exp_bytes = _read_regular_file_bytes(expectations_path, "Expectations file")

    events, turns = parse_recording(trace_bytes, format)
    scenario = build_recording_scenario(
        events,
        strict_json(exp_bytes),
        scenario_id=scenario_id,
        execution_mode=execution_mode,
        industry=industry,
        description=f"Imported strict native recording from {trace_path.name}",
    )
    import hashlib

    scenario["metadata"]["import_provenance"] = {
        "version": 1,
        "state": "draft",
        "source": {
            "kind": "external_recording",
            "sha256": hashlib.sha256(trace_bytes).hexdigest(),
            "expectations_sha256": hashlib.sha256(exp_bytes).hexdigest(),
        },
    }
    publish_draft(output_path, serialize_draft(scenario))

    return {
        "operation": "import",
        "state": "draft",
        "turns": len(turns),
        "scenario_id": scenario_id,
        "execution_mode": execution_mode,
        "industry": industry,
        "output_path": str(output_path),
    }
