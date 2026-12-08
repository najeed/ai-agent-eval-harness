"""
Consolidated Trace & Flight Recorder Test Suite for AgentV Evaluation Harness.
Verifies trace recording, flight recorder plugins (vault rotation, fallback),
trace utilities (JSON/JSONL), and result reconstruction.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from eval_runner import trace_recorder, trace_utils
from eval_runner.events import CoreEvents, Event
from eval_runner.flight_recorder import FlightRecorderPlugin as FlightRecorder

pytestmark = pytest.mark.trust_root("empty")

# --- 1. Trace Recorder & Masking ---


@pytest.mark.asyncio
async def test_record_interaction_masking(tmp_path, monkeypatch):
    """Test sensitive data masking in recorded traces."""
    inputs = ["mask_me", "exit"]
    monkeypatch.setattr("builtins.input", lambda _: inputs.pop(0))
    monkeypatch.setattr("eval_runner.trace_recorder.Path", lambda *args: tmp_path)

    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_resp.json = AsyncMock(return_value={"token": "secret_12345678901234567890"})  # > 20 chars

    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=mock_resp)
    with patch("aiohttp.ClientSession.post", return_value=ctx):
        await trace_recorder.record_interaction("http://fake")

    log_file = list(tmp_path.glob("run-*.jsonl"))[0]
    assert '"token": "[REDACTED]"' in log_file.read_text()


@pytest.mark.asyncio
async def test_record_interaction_uses_async_tasks_and_selected_store(tmp_path, monkeypatch):
    from eval_runner.reference.local_run_store import LocalFileRunStore

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("unexpected terminal input"))
    store = LocalFileRunStore(tmp_path / "selected")
    scope = {
        "org_id": "org",
        "tenant_id": "tenant",
        "workspace_id": "workspace",
        "active_environment": "test",
    }

    async def tasks():
        yield "exit"
        yield "next task"

    response = MagicMock(status=200)
    response.json = AsyncMock(return_value={"summary": "Recorded"})
    exchange = MagicMock()
    exchange.__aenter__ = AsyncMock(return_value=response)
    with patch("aiohttp.ClientSession.post", return_value=exchange) as post:
        await trace_recorder.record_interaction(
            "http://fake",
            run_id="selected-run",
            run_store=store,
            context=scope,
            metadata={"source": "test"},
            task_source=tasks(),
        )

    events = store.get_events("selected-run", context=scope)
    assert [event["event"] for event in events] == [
        "run_start",
        "agent_request",
        "agent_response",
        "agent_request",
        "agent_response",
    ]
    assert [call.kwargs["json"]["task_description"] for call in post.call_args_list] == [
        "exit",
        "next task",
    ]
    assert store.get_run("selected-run", context=scope)["metadata"]["source"] == "test"
    assert not (tmp_path / "runs").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("run_id", "error"),
    [("unknown", ValueError), ("outside/trace", PermissionError), ("trace:stream", ValueError)],
)
async def test_record_interaction_rejects_unsafe_ids_before_provider_writes(run_id, error):
    store = MagicMock()
    with pytest.raises(error):
        await trace_recorder.record_interaction(
            "http://fake", run_id=run_id, run_store=store, mirror_local_trace=True
        )
    store.create_run.assert_not_called()


@pytest.mark.asyncio
async def test_record_interaction_rejects_injected_tasks_without_provider(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def tasks():
        pytest.fail("tasks must not be read without an explicit store")
        yield "task"

    with pytest.raises(ValueError, match="explicit run store"):
        await trace_recorder.record_interaction("http://fake", task_source=tasks())
    assert not (tmp_path / "runs").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [None, {}, {"status": "SEALED"}])
async def test_record_interaction_rejects_missing_or_closed_run_before_transport(
    state, tmp_path, monkeypatch
):
    from eval_runner.run_lifecycle import TraceClosedError

    monkeypatch.chdir(tmp_path)
    store = MagicMock()
    store.get_run.return_value = state

    async def tasks():
        pytest.fail("tasks must not be read for an unavailable run")
        yield "task"

    with (
        patch("aiohttp.ClientSession") as transport,
        pytest.raises((PermissionError, TraceClosedError)),
    ):
        await trace_recorder.record_interaction(
            "http://fake", run_store=store, task_source=tasks(), mirror_local_trace=False
        )
    transport.assert_not_called()
    store.append_events.assert_not_called()
    assert not (tmp_path / "runs").exists()


@pytest.mark.asyncio
async def test_record_interaction_never_mirrors_unconfirmed_provider_write(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    store = MagicMock()
    store.get_run.return_value = {"status": "OPEN"}
    store.append_events.return_value = 0

    async def tasks():
        for task in ():
            yield task

    with pytest.raises(RuntimeError, match="did not confirm"):
        await trace_recorder.record_interaction(
            "http://fake", run_store=store, task_source=tasks(), mirror_local_trace=True
        )
    store.append_events.assert_called_once()
    assert not (tmp_path / "runs").exists()


@pytest.mark.asyncio
async def test_record_interaction_rechecks_certification_lease_on_cancellation(
    tmp_path, monkeypatch
):
    from eval_runner.run_lifecycle import TraceClosedError

    monkeypatch.chdir(tmp_path)
    store = MagicMock()
    store.get_run.return_value = {"status": "OPEN"}
    store.is_certification_leased.side_effect = [False, True]
    reading = asyncio.Event()

    async def tasks():
        reading.set()
        await asyncio.Event().wait()
        yield "task"

    recording = asyncio.create_task(
        trace_recorder.record_interaction(
            "http://fake", run_store=store, task_source=tasks(), mirror_local_trace=False
        )
    )
    await asyncio.wait_for(reading.wait(), timeout=5)
    recording.cancel()
    with pytest.raises(TraceClosedError, match="locked for certification"):
        await recording
    store.append_events.assert_not_called()
    assert not (tmp_path / "runs").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "limit", "expected"),
    [(200, 256, "received"), (200, 8, "response_too_large"), (302, 128, "redirect_refused")],
)
async def test_recording_feedback_is_bounded_masked_and_provisional(status, limit, expected):
    store = MagicMock()
    store.get_run.return_value = {"status": "OPEN"}
    store.append_events.side_effect = lambda _run_id, events, **_: len(events)
    seen = []

    async def chunks(_size):
        yield (
            b'{"api_key":"abc123","url":"https://name:pass@example.test/",'
            b'"parts":["https://example.test/?opaque=abc","https://example.test/#opaque"]}'
        )

    response = MagicMock(status=status, content_type="application/json")
    response.content.iter_chunked.side_effect = chunks
    exchange = MagicMock()
    exchange.__aenter__ = AsyncMock(return_value=response)

    async def tasks():
        yield "one"
        assert len(seen) == 1

    async def on_turn(turn):
        store.append_events.assert_not_called()
        assert (turn.run_id, turn.sequence) == ("recording", 1)
        seen.append(turn.status)
        if turn.content is not None:
            assert turn.content == {
                "api_key": "[REDACTED]",
                "url": "[REDACTED_URL]",
                "parts": ["[REDACTED_URL]", "[REDACTED_URL]"],
            }
            turn.content["api_key"] = "callback mutation"

    with patch("aiohttp.ClientSession.post", return_value=exchange) as post:
        await trace_recorder.record_interaction(
            "http://fake",
            run_id="recording",
            run_store=store,
            task_source=tasks(),
            on_turn=on_turn,
            max_response_bytes=limit,
            allow_redirects=False,
        )
    assert seen == [expected]
    assert post.call_args.kwargs["allow_redirects"] is False
    events = store.append_events.call_args.args[1]
    if expected == "received":
        assert events[-1]["content"] == {
            "api_key": "[REDACTED]",
            "url": "[REDACTED_URL]",
            "parts": ["[REDACTED_URL]", "[REDACTED_URL]"],
        }
    else:
        assert events[-1]["event"] == "agent_request"


@pytest.mark.asyncio
async def test_recording_callback_failure_propagates_after_final_append():
    store = MagicMock()
    store.get_run.return_value = {"status": "OPEN"}
    store.append_events.side_effect = lambda _run_id, events, **_: len(events)

    async def tasks():
        yield "one"
        pytest.fail("recorder continued after feedback failed")

    feedback = AsyncMock(side_effect=RuntimeError("feedback unavailable"))
    with (
        patch("aiohttp.ClientSession.post", side_effect=TimeoutError),
        pytest.raises(RuntimeError, match="feedback unavailable"),
    ):
        await trace_recorder.record_interaction(
            "http://fake", run_store=store, task_source=tasks(), on_turn=feedback
        )
    assert feedback.await_args.args[0].status == "agent_timeout"
    store.append_events.assert_called_once()


@pytest.mark.asyncio
async def test_recording_preserves_callback_and_persistence_failures():
    store = MagicMock()
    store.get_run.return_value = {"status": "OPEN"}
    store.append_events.side_effect = OSError("store unavailable")
    callback = AsyncMock(side_effect=RuntimeError("callback unavailable"))

    async def tasks():
        yield "one"
        pytest.fail("recorder requested another task")

    with (
        patch("aiohttp.ClientSession.post", side_effect=TimeoutError),
        pytest.raises(ExceptionGroup) as captured,
    ):
        await trace_recorder.record_interaction(
            "http://fake", run_store=store, task_source=tasks(), on_turn=callback
        )
    assert [str(exc) for exc in captured.value.exceptions] == [
        "callback unavailable",
        "store unavailable",
    ]


@pytest.mark.asyncio
async def test_recording_cancellation_during_callback_finalizes_without_fetching_another_task():
    store = MagicMock()
    store.get_run.return_value = {"status": "OPEN"}
    store.append_events.side_effect = lambda _run_id, events, **_: len(events)
    arrived = asyncio.Event()

    async def tasks():
        yield "one"
        pytest.fail("recorder requested another task")

    async def feedback(turn):
        assert turn.status == "agent_timeout"
        arrived.set()
        await asyncio.Event().wait()

    with patch("aiohttp.ClientSession.post", side_effect=TimeoutError):
        recording = asyncio.create_task(
            trace_recorder.record_interaction(
                "http://fake", run_store=store, task_source=tasks(), on_turn=feedback
            )
        )
        await asyncio.wait_for(arrived.wait(), timeout=5)
        recording.cancel()
        with pytest.raises(asyncio.CancelledError):
            await recording
    store.append_events.assert_called_once()


@pytest.mark.asyncio
async def test_recording_reports_unreadable_reply_without_following_redirect(aiohttp_server):
    import gzip

    from aiohttp import web

    called = []

    async def target(request):
        task = (await request.json())["task_description"]
        called.append(task)
        if task == "redirect":
            raise web.HTTPTemporaryRedirect("/second")
        if task == "compressed":
            response = web.StreamResponse(
                headers={
                    "Content-Type": "application/json",
                    "Content-Encoding": "gzip",
                }
            )
            response.enable_chunked_encoding()
            await response.prepare(request)
            compressed = gzip.compress(b'{"message":"' + b"x" * 512 + b'"}')
            assert len(compressed) < 128
            await response.write(compressed[:12])
            await response.write(compressed[12:])
            await response.write_eof()
            return response
        return web.Response(text="{", content_type="application/json")

    async def second(_request):
        called.append("second destination")
        return web.json_response({})

    app = web.Application()
    app.router.add_post("/target", target)
    app.router.add_post("/second", second)
    server = await aiohttp_server(app)
    store = MagicMock()
    store.get_run.return_value = {"status": "OPEN"}
    store.append_events.side_effect = lambda _run_id, events, **_: len(events)
    feedback = AsyncMock()

    async def tasks():
        yield "redirect"
        assert feedback.await_count == 1
        yield "effect"
        assert feedback.await_count == 2
        yield "compressed"
        assert feedback.await_count == 3

    await trace_recorder.record_interaction(
        str(server.make_url("/target")),
        run_store=store,
        task_source=tasks(),
        on_turn=feedback,
        run_id="ordered",
        max_response_bytes=128,
        allow_redirects=False,
    )
    assert called == ["redirect", "effect", "compressed"]
    assert [
        (call.args[0].run_id, call.args[0].sequence, call.args[0].status)
        for call in feedback.await_args_list
    ] == [
        ("ordered", 1, "redirect_refused"),
        ("ordered", 2, "invalid_response"),
        ("ordered", 3, "response_too_large"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{"allow_redirects": 1}, {"max_response_bytes": 0}])
async def test_recording_validates_transport_limits_before_store_or_network(options):
    store = MagicMock()
    with patch("aiohttp.ClientSession") as transport, pytest.raises(ValueError):
        await trace_recorder.record_interaction("http://fake", run_store=store, **options)
    store.create_run.assert_not_called()
    transport.assert_not_called()


def _write_ack(batch, *, outcome="committed", receipt_id="durable-receipt"):
    return trace_recorder.RecordingWriteAck(
        batch.turn.run_id,
        batch.turn.sequence,
        len(batch.events),
        batch.digest(),
        outcome,
        receipt_id,
    )


@pytest.mark.asyncio
async def test_recording_writer_acknowledges_exact_new_events_before_feedback(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    store = MagicMock()
    store.get_run.return_value = {"status": "OPEN"}
    order = []

    async def tasks():
        yield "first"
        assert order == [("write", 1), ("feedback", 1)]
        yield "second"
        assert order == [("write", 1), ("feedback", 1), ("write", 2), ("feedback", 2)]

    async def writer(batch):
        sequence = batch.turn.sequence
        order.append(("write", sequence))
        assert [event["event"] for event in batch.events] == (
            ["run_start", "agent_request", "agent_response"]
            if sequence == 1
            else ["agent_request", "agent_response"]
        )
        assert batch.events[-2]["task"] == ("first" if sequence == 1 else "second")
        assert batch.events[-1]["content"] == {"api_key": "[REDACTED]"}
        ack = _write_ack(batch)
        batch.events[-1]["content"]["api_key"] = "mutation"
        return ack

    async def feedback(turn):
        assert turn.content == {"api_key": "[REDACTED]"}
        order.append(("feedback", turn.sequence))

    response = MagicMock(status=200)
    response.json = AsyncMock(return_value={"api_key": "abc123"})
    exchange = MagicMock()
    exchange.__aenter__ = AsyncMock(return_value=response)
    with patch("aiohttp.ClientSession.post", return_value=exchange):
        await trace_recorder.record_interaction(
            "http://fake",
            run_store=store,
            task_source=tasks(),
            on_turn=feedback,
            turn_writer=writer,
        )
    store.append_events.assert_not_called()
    assert not (tmp_path / "runs").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["missing", "wrong_digest", "wrong_count", "missing_receipt", "uncertain", "not_committed"],
)
async def test_unconfirmed_writer_ack_stops_and_never_replays(case):
    from dataclasses import replace

    store = MagicMock()
    store.get_run.return_value = {"status": "OPEN"}
    feedback = AsyncMock()

    async def tasks():
        yield "first"
        pytest.fail("an unconfirmed write requested another task")

    async def writer(batch):
        ack = _write_ack(batch)
        return {
            "missing": None,
            "wrong_digest": replace(ack, batch_digest="wrong"),
            "wrong_count": replace(ack, event_count=0),
            "missing_receipt": replace(ack, receipt_id=None),
            "uncertain": replace(ack, outcome="uncertain", receipt_id=None),
            "not_committed": replace(ack, outcome="not_committed", receipt_id=None),
        }[case]

    with (
        patch("aiohttp.ClientSession.post", side_effect=TimeoutError) as post,
        pytest.raises(trace_recorder.RecordingPersistenceError) as error,
    ):
        await trace_recorder.record_interaction(
            "http://fake",
            run_store=store,
            task_source=tasks(),
            on_turn=feedback,
            turn_writer=writer,
        )
    assert error.value.outcome == ("not_committed" if case == "not_committed" else "uncertain")
    feedback.assert_not_called()
    store.append_events.assert_not_called()
    post.assert_called_once()


@pytest.mark.asyncio
async def test_cancelled_writer_is_observed_without_feedback_or_exit_replay():
    store = MagicMock()
    store.get_run.return_value = {"status": "OPEN"}
    writing = asyncio.Event()
    finish = asyncio.Event()
    acknowledged = asyncio.Event()
    feedback = AsyncMock()

    async def tasks():
        yield "first"
        pytest.fail("cancelled recording requested another task")

    async def writer(batch):
        writing.set()
        await finish.wait()
        acknowledged.set()
        return _write_ack(batch)

    with patch("aiohttp.ClientSession.post", side_effect=TimeoutError):
        recording = asyncio.create_task(
            trace_recorder.record_interaction(
                "http://fake",
                run_store=store,
                task_source=tasks(),
                on_turn=feedback,
                turn_writer=writer,
            )
        )
        await asyncio.wait_for(writing.wait(), timeout=5)
        recording.cancel()
        await asyncio.sleep(0)
        assert not recording.done()
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await recording
    assert acknowledged.is_set()
    store.append_events.assert_not_called()
    feedback.assert_not_called()


@pytest.mark.asyncio
async def test_writer_commit_survives_feedback_failure_without_exit_replay():
    store = MagicMock()
    store.get_run.return_value = {"status": "OPEN"}
    committed = []

    async def writer(batch):
        committed.append(batch.events)
        return _write_ack(batch)

    async def tasks():
        yield "first"
        pytest.fail("failed feedback requested another task")

    with (
        patch("aiohttp.ClientSession.post", side_effect=TimeoutError),
        pytest.raises(RuntimeError, match="feedback failed"),
    ):
        await trace_recorder.record_interaction(
            "http://fake",
            run_store=store,
            task_source=tasks(),
            turn_writer=writer,
            on_turn=AsyncMock(side_effect=RuntimeError("feedback failed")),
        )
    assert len(committed) == 1
    assert [event["event"] for event in committed[0]] == ["run_start", "agent_request"]
    store.append_events.assert_not_called()


@pytest.mark.asyncio
async def test_writer_mode_rejects_mirror_and_leaves_empty_trace_unsaved():
    store = MagicMock()
    store.get_run.return_value = {"status": "OPEN"}
    writer = AsyncMock()

    async def no_tasks():
        for task in ():
            yield task

    with pytest.raises(ValueError, match="mirror"):
        await trace_recorder.record_interaction(
            "http://fake",
            run_store=store,
            task_source=no_tasks(),
            turn_writer=writer,
            mirror_local_trace=True,
        )
    store.create_run.assert_not_called()
    await trace_recorder.record_interaction(
        "http://fake", run_store=store, task_source=no_tasks(), turn_writer=writer
    )
    writer.assert_not_called()
    store.append_events.assert_not_called()


@pytest.mark.asyncio
async def test_writer_rechecks_certification_before_dispatching_next_turn():
    from eval_runner.run_lifecycle import TraceClosedError

    store = MagicMock()
    store.get_run.return_value = {"status": "OPEN"}
    batches = []

    async def tasks():
        yield "first"
        store.get_run.return_value = {"status": "SEALED"}
        yield "second"

    async def writer(batch):
        batches.append(batch)
        return _write_ack(batch)

    with (
        patch("aiohttp.ClientSession.post", side_effect=TimeoutError) as post,
        pytest.raises(TraceClosedError),
    ):
        await trace_recorder.record_interaction(
            "http://fake", run_store=store, task_source=tasks(), turn_writer=writer
        )
    post.assert_called_once()
    assert len(batches) == 1
    store.append_events.assert_not_called()


@pytest.mark.asyncio
async def test_writer_and_transport_cleanup_failures_are_both_visible():
    store = MagicMock()
    store.get_run.return_value = {"status": "OPEN"}
    session = MagicMock()
    session.post.side_effect = TimeoutError
    transport = MagicMock()
    transport.__aenter__ = AsyncMock(return_value=session)
    transport.__aexit__ = AsyncMock(side_effect=OSError("cleanup failed"))
    writer = AsyncMock(side_effect=TimeoutError("commit reply lost"))

    async def tasks():
        yield "first"
        pytest.fail("a failed write requested another task")

    with (
        patch("aiohttp.ClientSession", return_value=transport),
        pytest.raises(ExceptionGroup) as error,
    ):
        await trace_recorder.record_interaction(
            "http://fake", run_store=store, task_source=tasks(), turn_writer=writer
        )
    persistence, cleanup = error.value.exceptions
    assert isinstance(persistence, trace_recorder.RecordingPersistenceError)
    assert persistence.outcome == "uncertain" and isinstance(persistence.__cause__, TimeoutError)
    assert str(cleanup) == "cleanup failed"
    store.append_events.assert_not_called()


# --- 2. Flight Recorder (Vault & Rotation) ---


def test_flight_recorder_lifecycle(tmp_path, monkeypatch):
    monkeypatch.setattr("eval_runner.config.RUN_LOG_DIR", tmp_path)
    from eval_runner.reference.local_run_store import LocalFileRunStore

    store = LocalFileRunStore(tmp_path)
    fr = FlightRecorder(run_store=store)

    # 1. Start Run
    fr.handle_event(Event(name=CoreEvents.RUN_START, data={"run_id": "r1"}))
    events = store.get_events("r1")
    assert len(events) == 1
    assert events[0]["event"] == "run_start"

    # 2. Finalize
    fr.finalize_run("r1")


def test_flight_recorder_error_handling(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("eval_runner.config.RUN_LOG_DIR", tmp_path)
    from eval_runner.reference.local_run_store import LocalFileRunStore

    store = LocalFileRunStore(tmp_path)
    fr = FlightRecorder(run_store=store)

    with patch.object(
        store,
        "append_events",
        side_effect=OSError("Access Denied"),
    ):
        with pytest.raises(RuntimeError, match="TracePersistenceError"):
            fr.handle_event(Event(name=CoreEvents.RUN_START, data={"run_id": "r1"}))

    assert "File I/O Error" in capsys.readouterr().err


# --- 3. Trace Utilities & Fallback ---


def test_load_events_and_reconstruct():
    events = [
        {"task_id": "T1", "event": "evaluation", "metric": "s", "value": 1.0, "success": True},
        {"task_id": "T1", "event": "agent_response", "content": "hi"},
    ]
    results = trace_utils.reconstruct_results_from_events(events)
    assert len(results) == 1
    assert results[0]["metrics"][0]["score"] == 1.0


# === Ported edge-case coverage ===


def test_aes_json_encoder_types(tmp_path):
    """Test AESJsonEncoder with Path, datetime, date, Mock, and fallback types."""
    import datetime

    from eval_runner.trace_utils import AESJsonEncoder

    encoder = AESJsonEncoder()

    # Path
    p = tmp_path / "test"
    assert encoder.default(p) == str(p)

    # datetime
    dt = datetime.datetime(2026, 4, 15, 12, 0, tzinfo=datetime.UTC)
    assert encoder.default(dt) == dt.isoformat()

    # date
    d = datetime.date(2026, 4, 15)
    assert encoder.default(d) == d.isoformat()

    # MagicMock
    mock_obj = MagicMock(_mock_name="test_mock")
    assert "Mock" in encoder.default(mock_obj)

    # Fallback to str
    class Unserializable:
        def __str__(self):
            return "unserializable_obj"

    assert encoder.default(Unserializable()) == "unserializable_obj"


def test_load_events_file_not_found():
    """Verify FileNotFoundError is raised for missing files."""
    from eval_runner.trace_utils import load_events

    with pytest.raises(FileNotFoundError):
        load_events("non_existent_file.jsonl")


def test_load_events_formats(tmp_path):
    """Test load_events with JSONL, JSON array, single object, and malformed inputs."""
    from eval_runner.trace_utils import load_events

    # Standard JSONL
    f1 = tmp_path / "f1.jsonl"
    f1.write_text('{"event": "start"}\n{"event": "stop"}')
    assert len(load_events(f1)) == 2

    # JSON array
    f2 = tmp_path / "f2.json"
    f2.write_text('[{"event": "start"}, {"event": "stop"}]')
    assert len(load_events(f2)) == 2

    # Single JSON object
    f3 = tmp_path / "f3.json"
    f3.write_text('{"event": "start"}')
    assert len(load_events(f3)) == 1

    # JSONL with blank lines
    f3_blank = tmp_path / "f3_blank.jsonl"
    f3_blank.write_text('{"event": "start"}\n\n   \n{"event": "stop"}\n\n')
    assert len(load_events(f3_blank)) == 2

    # Array starting with [ but json.loads returns non-list
    f_non_list = tmp_path / "f_non_list.json"
    f_non_list.write_text("[custom_data]")
    with patch("eval_runner.trace_utils.json.loads", return_value={"event": "single_obj"}):
        res_non_list = load_events(f_non_list)
        assert res_non_list == [{"event": "single_obj"}]

    # Starts with [ but not valid JSON array -> JSONDecodeError caught, falls back to JSONL
    f_invalid_bracket = tmp_path / "f_invalid_bracket.jsonl"
    f_invalid_bracket.write_text('[invalid json array\n{"event": "recovered_line"}')
    assert load_events(f_invalid_bracket) == [{"event": "recovered_line"}]

    # Empty file
    f4 = tmp_path / "f4.json"
    f4.write_text("   ")
    assert load_events(f4) == []

    # Malformed lines (valid lines retained)
    f5 = tmp_path / "f5.jsonl"
    f5.write_text('{"event": "start"}\n{invalid_json}\n{"event": "end"}')
    events = load_events(f5)
    assert len(events) == 2

    # Corrupt JSON-like but no valid events
    f6 = tmp_path / "f6.json"
    f6.write_text("invalid data\nmore junk")
    with pytest.raises(ValueError, match="No valid JSON events"):
        load_events(f6)


def test_reconstruct_results_non_dict_events_and_hitl_pause():
    from eval_runner.trace_utils import reconstruct_results_from_events

    events = [
        "not-a-dict",  # line 104
        None,
        42,
        {"task_id": "T1", "event": "prompt", "content": "hello"},
        {"task_id": "T1", "event": "execution_graph_node", "status": "running"},
        {"task_id": "T1", "event": "execution_graph_node", "status": ""},
        {"task_id": "T1", "event": "hitl_pause", "status": "PAUSED_FOR_APPROVAL"},
        {"task_id": "T2", "event": "hitl_pause", "status": "SOMETHING_ELSE"},
        {"task_id": "T3", "event": "unhandled_event_type"},
    ]
    results = reconstruct_results_from_events(events)
    assert len(results) == 3
    r1 = next(r for r in results if r["task_id"] == "T1")
    assert r1["status"] == "paused_for_approval"
    assert r1["triage_tag"] == "PAUSED_FOR_APPROVAL"


def test_reconstruct_results_full(tmp_path):
    """Test reconstruction with evaluation, agent, and tool events."""
    from eval_runner.trace_utils import reconstruct_results_from_events

    events = [
        {"task_id": "T1", "event": "evaluation", "metric": "safety", "value": 0.9, "success": True},
        {"task_id": "T1", "event": "agent_response", "content": "I am an agent"},
        {"task_id": "T1", "event": "tool_result", "tool": "search", "status": "success"},
    ]
    results = reconstruct_results_from_events(events)
    assert len(results) == 1
    res = results[0]
    assert res["task_id"] == "T1"
    assert res["metrics"][0]["score"] == 0.9
    assert res["conversation_history"][0]["role"] == "agent"
    assert res["conversation_history"][1]["role"] == "user"


def test_reconstruct_results_uses_graph_node_id_and_ignores_run_events():
    """Diagnostics must retain the failed compiled node, never invent ``unknown``."""
    from eval_runner.trace_utils import reconstruct_results_from_events

    results = reconstruct_results_from_events(
        [
            {"event": "run_start", "run_id": "r1"},
            {
                "event": "execution_graph_node",
                "scenario_node_id": "reset_authority",
                "status": "completed",
                "_seq": 2,
            },
            {
                "event": "execution_graph_node",
                "scenario_node_id": "verify_provider_notification",
                "status": "failed",
                "failure_class": "VERIFICATION_FAILED",
                "failure_reason": "Provider notification was not delivered",
                "_seq": 3,
            },
        ]
    )

    assert [result["task_id"] for result in results] == [
        "reset_authority",
        "verify_provider_notification",
    ]
    failed = results[1]
    assert failed["status"] == "failed"
    assert failed["triage_tag"] == "VERIFICATION_FAILED"
    assert (
        failed["conversation_history"][0]["failure_reason"]
        == "Provider notification was not delivered"
    )


@pytest.mark.asyncio
async def test_record_interaction_error_path(tmp_path, monkeypatch):
    """Test that HTTP 500 errors are logged but not recorded as responses."""

    from eval_runner.trace_recorder import record_interaction

    inputs = ["task1", "exit"]
    monkeypatch.setattr("builtins.input", lambda _: inputs.pop(0))
    monkeypatch.setattr("eval_runner.trace_recorder.Path", lambda *args, **kwargs: tmp_path)

    mock_resp = MagicMock()
    mock_resp.status = 500
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=mock_resp)
    ctx.__aexit__ = AsyncMock()

    with patch("aiohttp.ClientSession.post", return_value=ctx):
        await record_interaction("http://fake-agent")

    files = list(tmp_path.glob("run-*.jsonl"))
    assert len(files) == 1
    lines = files[0].read_text(encoding="utf-8").strip().splitlines()
    # Should have: run_start + agent_request (no response on 500)
    assert len(lines) == 2


def test_trace_recorder_main_block(monkeypatch):
    """Test the __main__ block of trace_recorder."""
    import runpy
    import sys

    mock_run = MagicMock()
    monkeypatch.setattr("asyncio.run", mock_run)

    with (
        patch.object(sys, "argv", ["trace_recorder.py", "http://custom-url"]),
        monkeypatch.context() as isolated,
    ):
        isolated.delitem(sys.modules, "eval_runner.trace_recorder", raising=False)
        runpy.run_module("eval_runner.trace_recorder", run_name="__main__")
    assert sys.modules.get("eval_runner.trace_recorder") is trace_recorder

    mock_run.assert_called_once()
    coro = mock_run.call_args[0][0]
    coro.close()


@pytest.mark.asyncio
async def test_record_interaction_list_masking(tmp_path, monkeypatch):
    """Test that list values are recursively masked in trace_recorder."""
    from eval_runner.trace_recorder import record_interaction

    inputs = ["mask_me", "exit"]
    monkeypatch.setattr("builtins.input", lambda _: inputs.pop(0))
    monkeypatch.setattr("eval_runner.trace_recorder.Path", lambda *args, **kwargs: tmp_path)

    # Return a list payload containing a secret token
    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_resp.json = AsyncMock(
        return_value={
            "summary": "done",
            "items": [{"api_secret_very_long_key": "secret_longerthan20chars_shouldbmasked"}],
        }
    )
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=mock_resp)
    ctx.__aexit__ = AsyncMock()

    with patch("aiohttp.ClientSession.post", return_value=ctx):
        await record_interaction("http://fake-agent")

    log_file = list(tmp_path.glob("run-*.jsonl"))[0]
    content = log_file.read_text()
    assert "[MASKED]" in content


@pytest.mark.asyncio
async def test_record_interaction_connection_exception(tmp_path, monkeypatch):
    """Test that connection exceptions are caught and printed."""
    from eval_runner.trace_recorder import record_interaction

    inputs = ["crash_task", "exit"]
    monkeypatch.setattr("builtins.input", lambda _: inputs.pop(0))
    monkeypatch.setattr("eval_runner.trace_recorder.Path", lambda *args, **kwargs: tmp_path)

    with patch("aiohttp.ClientSession.post", side_effect=Exception("Connection Refused")):
        await record_interaction("http://fake-agent")

    files = list(tmp_path.glob("run-*.jsonl"))
    assert len(files) == 1
    content = files[0].read_text(encoding="utf-8").strip().splitlines()
    # run_start + agent_request only (exception prevents response)
    assert len(content) == 2


@pytest.mark.asyncio
async def test_record_interaction_legacy_mirror_os_error(tmp_path, monkeypatch, caplog):
    """Test that OSError during legacy file mirroring is gracefully logged."""
    import logging

    from eval_runner.trace_recorder import record_interaction

    inputs = ["exit"]
    monkeypatch.setattr("builtins.input", lambda _: inputs.pop(0))
    monkeypatch.setattr("eval_runner.trace_recorder.Path", lambda *args, **kwargs: tmp_path)

    orig_open = open

    def fake_open(file, *args, **kwargs):
        if "run-" in str(file):
            raise OSError("Permission denied")
        return orig_open(file, *args, **kwargs)

    monkeypatch.setattr("builtins.open", fake_open)

    with caplog.at_level(logging.WARNING):
        await record_interaction("http://fake-agent")

    assert "Could not mirror trace to legacy path" in caplog.text
