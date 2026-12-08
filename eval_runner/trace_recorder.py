import asyncio
import hashlib
import json
import logging
import re
from collections.abc import AsyncIterable, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import aiohttp

from agentv_runtime.canonical import canonical_json_encode
from eval_runner.sanitizer import sanitize_credentials

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RecordingTurn:
    run_id: str
    sequence: int
    status: str
    content: dict | None = None


@dataclass(frozen=True)
class RecordingWriteBatch:
    turn: RecordingTurn
    events: tuple[dict, ...]

    def digest(self) -> str:
        return hashlib.sha256(
            canonical_json_encode(
                {
                    "run_id": self.turn.run_id,
                    "sequence": self.turn.sequence,
                    "events": list(self.events),
                }
            )
        ).hexdigest()


@dataclass(frozen=True)
class RecordingWriteAck:
    run_id: str
    sequence: int
    event_count: int
    batch_digest: str
    outcome: Literal["committed", "not_committed", "uncertain"]
    receipt_id: str | None = None


class RecordingPersistenceError(RuntimeError):
    def __init__(self, outcome):
        self.outcome = outcome
        super().__init__(f"Recording turn persistence is {outcome}")


async def _persist_turn(writer, batch):
    identity = batch.turn.run_id, batch.turn.sequence, len(batch.events), batch.digest()

    async def write():
        try:
            ack = await writer(batch)
        except Exception as failure:
            raise RecordingPersistenceError("uncertain") from failure
        if (
            not isinstance(ack, RecordingWriteAck)
            or type(ack.sequence) is not int
            or type(ack.event_count) is not int
            or (ack.run_id, ack.sequence, ack.event_count, ack.batch_digest) != identity
        ):
            raise RecordingPersistenceError("uncertain")
        if ack.outcome == "not_committed" and ack.receipt_id is None:
            raise RecordingPersistenceError("not_committed")
        if (
            ack.outcome != "committed"
            or not isinstance(ack.receipt_id, str)
            or not ack.receipt_id.strip()
        ):
            raise RecordingPersistenceError("uncertain")

    operation = asyncio.create_task(write())
    try:
        await asyncio.shield(operation)
    except asyncio.CancelledError as cancelled:
        # The caller owns the writer's deadline and uncertainty recording.
        # Keep observing the same operation, including after repeated cancellation.
        while not operation.done():
            try:
                await asyncio.shield(operation)
            except asyncio.CancelledError:
                continue
            except BaseException as exc:
                logger.debug(
                    "Recording persistence failed while awaiting cancellation (%s)",
                    type(exc).__name__,
                )
                break
        try:
            operation.result()
        except BaseException as failure:
            raise BaseExceptionGroup(
                "Recording cancelled during persistence", [cancelled, failure]
            ) from None
        raise cancelled


@asynccontextmanager
async def _recording_session():
    failure = None
    try:
        async with aiohttp.ClientSession() as session:
            try:
                yield session
            except BaseException as exc:
                failure = exc
                raise
    except BaseException as cleanup:
        if failure is not None and failure is not cleanup:
            raise BaseExceptionGroup(
                "Recording and transport cleanup failed", [failure, cleanup]
            ) from None
        raise


_URL = re.compile(r"(?i)https?://[^\s<>\"']+")


def _sanitize_response(value):
    def safe_url(match):
        try:
            url = urlsplit(match.group())
            if url.username is not None or url.password is not None or url.query or url.fragment:
                return "[REDACTED_URL]"
        except ValueError:
            return "[REDACTED_URL]"
        return match.group()

    def redact(value):
        if isinstance(value, dict):
            return {_URL.sub(safe_url, key): redact(item) for key, item in value.items()}
        if isinstance(value, list):
            return [redact(item) for item in value]
        if not isinstance(value, str):
            return value

        text = _URL.sub(safe_url, value)
        if len(text) > 20 and any(word in text.lower() for word in ("key", "secret", "token")):
            return f"{text[:4]}...[MASKED]"
        return text

    return redact(sanitize_credentials(value))


class _ResponseTooLarge(ValueError):
    pass


async def _read_response(response, max_bytes):
    if max_bytes is None:
        return await response.json()
    if response.content_type != "application/json" and not response.content_type.endswith("+json"):
        raise ValueError("Recording response is not JSON")
    payload = bytearray()
    async for chunk in response.content.iter_chunked(16384):
        if len(payload) + len(chunk) > max_bytes:
            raise _ResponseTooLarge
        payload.extend(chunk)
    return json.loads(payload)


async def _terminal_tasks():
    while True:
        task = input("Task > ").strip()
        if not task or task.lower() in {"exit", "quit"}:
            return
        yield task


async def record_interaction(
    agent_url: str,
    *,
    run_store=None,
    context: dict | None = None,
    metadata: dict | None = None,
    run_id: str | None = None,
    task_source: AsyncIterable[str] | None = None,
    mirror_local_trace: bool | None = None,
    on_turn: Callable[[RecordingTurn], Awaitable[None]] | None = None,
    max_response_bytes: int | None = None,
    allow_redirects: bool = True,
    turn_writer: Callable[[RecordingWriteBatch], Awaitable[RecordingWriteAck]] | None = None,
):
    """Record tasks from the terminal or an application-owned asynchronous source.

    An injected source requires an explicit run store and ends on exhaustion.
    Unscoped terminal recordings mirror to local JSONL by default. Scoped and
    injected recordings use the selected store unless a mirror is explicitly requested.
    Turn callbacks receive provisional, masked observations. The store confirms
    persistence after the source finishes. With an explicit writer, each batch
    is confirmed before feedback, and source exhaustion closes only the prefix.
    """
    from eval_runner.run_lifecycle import assert_can_write_trace
    from eval_runner.utils.safe_path import SafeRunPathResolver

    if task_source is not None and run_store is None:
        raise ValueError("An injected task source requires an explicit run store")
    if task_source is not None and not isinstance(task_source, AsyncIterable):
        raise ValueError("An injected task source must be asynchronous")
    if on_turn is not None and not callable(on_turn):
        raise ValueError("Recording feedback must be callable")
    if turn_writer is not None:
        if run_store is None or not callable(turn_writer):
            raise ValueError(
                "A recording writer requires an explicit run store and callable writer"
            )
        if mirror_local_trace is True:
            raise ValueError("A recording writer cannot use the local trace mirror")
        mirror_local_trace = False
    if max_response_bytes is not None and (
        type(max_response_bytes) is not int or max_response_bytes < 1
    ):
        raise ValueError("A positive recording response limit is required")
    if type(allow_redirects) is not bool:
        raise ValueError("Recording redirect policy must be boolean")
    if mirror_local_trace is None:
        mirror_local_trace = task_source is None and context is None
    terminal_output = on_turn is None and turn_writer is None

    run_id = run_id or datetime.now().strftime("%Y%m%d_%H%M%S")
    SafeRunPathResolver.validate_identifier(run_id)
    if run_id == "unknown":
        raise ValueError("Recording requires a concrete run identifier")
    if mirror_local_trace and ":" in run_id:
        raise ValueError("Recording mirror requires a file-safe run identifier")

    if terminal_output:
        print("\n[Trace Recorder] AgentV - Trace Recorder")
        print(f"Target Agent: {_sanitize_response(agent_url)}\n")
        if task_source is None:
            print("Type 'exit' or 'quit' to stop recording.\n")

    if run_store is None:
        from eval_runner.runtime_services import compose_local_run_store

        run_store = compose_local_run_store(Path("runs"))

    extra = {"metadata": metadata} if metadata is not None else {}
    run_store.create_run(run_id, scenario_id="recorded_session", context=context, **extra)

    def verify_write_access():
        # The legacy lifecycle helper treats a missing row as open. Selected
        # recordings require a visible run and an explicit lifecycle state.
        if task_source is not None or context is not None or turn_writer is not None:
            record = run_store.get_run(run_id, context=context)
            if not isinstance(record, Mapping) or not (
                record.get("lifecycle") or record.get("status")
            ):
                raise PermissionError("Recording run is unavailable in the selected scope")
        assert_can_write_trace(run_id, run_store=run_store, context=context)

    verify_write_access()
    events = []

    # 1. Emit run_start
    start_event = {
        "event": "run_start",
        "timestamp": datetime.now().isoformat(),
        "run_id": run_id,
        "scenario": "recorded_session",
    }
    events.append(start_event)

    def finalize():
        if turn_writer is not None:
            return
        verify_write_access()
        written = run_store.append_events(run_id, events, context=context)
        if type(written) is not int or written != len(events):
            raise RuntimeError("Run store did not confirm the complete recording")

        if mirror_local_trace:
            try:
                from .trace_utils import AESJsonEncoder

                legacy_file = SafeRunPathResolver.resolve_artifact_path(
                    Path("runs"), f"run-{run_id}.jsonl", allow_subdirs=False
                )
                legacy_file.parent.mkdir(parents=True, exist_ok=True)
                with open(legacy_file, "w", encoding="utf-8") as outfile:
                    for event in events:
                        outfile.write(json.dumps(event, cls=AESJsonEncoder) + "\n")
            except OSError as exc:
                logging.getLogger(__name__).warning(
                    "Could not mirror trace to legacy path: %s", exc
                )

    sequence = 0
    try:
        async with _recording_session() as session:
            tasks = _terminal_tasks() if task_source is None else task_source
            async for task in tasks:
                if not isinstance(task, str) or not task.strip():
                    raise ValueError("Recording tasks must contain non-empty text")
                if task_source is not None or turn_writer is not None:
                    verify_write_access()
                sequence += 1

                # Record request
                req_event = {
                    "event": "agent_request",
                    "timestamp": datetime.now().isoformat(),
                    "task": task,
                }
                events.append(req_event)

                if terminal_output:
                    print("  Thinking...")

                status = "transport_error"
                content = None
                interrupted = None
                try:
                    async with session.post(
                        agent_url,
                        json={"task_description": task},
                        timeout=10,
                        allow_redirects=allow_redirects,
                    ) as response:
                        if response.status == 200:
                            data = await _read_response(response, max_response_bytes)
                            if not isinstance(data, dict):
                                raise ValueError("Recording response must be a JSON object")
                            json.dumps(data, allow_nan=False)
                            data = _sanitize_response(data)
                            if terminal_output:
                                print(f"  Agent: {data.get('summary', 'No summary provided')}")

                            # Record response
                            res_event = {
                                "event": "agent_response",
                                "timestamp": datetime.now().isoformat(),
                                "content": data,
                            }
                            events.append(res_event)
                            status = "received"
                            if on_turn is not None or turn_writer is not None:
                                content = deepcopy(data)
                        else:
                            status = (
                                "redirect_refused"
                                if not allow_redirects and 300 <= response.status < 400
                                else "agent_http_error"
                            )
                except _ResponseTooLarge:
                    status = "response_too_large"
                except TimeoutError:
                    status = "agent_timeout"
                except (ValueError, aiohttp.ContentTypeError, RecursionError):
                    status = "invalid_response"
                except asyncio.CancelledError as exc:
                    interrupted = exc
                    status = "interrupted"
                except Exception as exc:
                    logger.warning(
                        "Recording turn %s transport error (%s)",
                        sequence,
                        type(exc).__name__,
                    )
                    status = "transport_error"
                turn = RecordingTurn(run_id, sequence, status, content)
                if turn_writer is not None:
                    verify_write_access()
                    await _persist_turn(
                        turn_writer,
                        RecordingWriteBatch(deepcopy(turn), tuple(deepcopy(events))),
                    )
                    events.clear()
                    if interrupted is not None:
                        raise interrupted
                if on_turn is not None:
                    await on_turn(turn)
                elif terminal_output and status != "received":
                    print(f"  Recording turn did not receive a usable reply ({status}).")
                if interrupted is not None:
                    raise interrupted
    except BaseException as original:
        try:
            finalize()
        except BaseException as persistence:
            if on_turn is not None:
                raise BaseExceptionGroup(
                    "Recording and final persistence failed", [original, persistence]
                ) from None
            raise
        raise
    else:
        finalize()

    if terminal_output:
        print(f"\nRecording saved for run: {run_id}")


if __name__ == "__main__":
    # For testing, we can use a default URL or pass one via CLI
    import sys

    url = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:5001/execute_task"
    from eval_runner.runtime_services import resolve_run_store

    # This executable is a composition boundary; the recorder itself accepts
    # only explicit ownership and never resolves a provider.
    asyncio.run(record_interaction(url, run_store=resolve_run_store()))
