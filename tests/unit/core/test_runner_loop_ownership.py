"""Exercise the real synchronous runner boundary in a warning-sensitive process."""

import asyncio
import gc
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


def test_run_scenario_loop_ownership():
    child = subprocess.run(
        [
            sys.executable,
            "-W",
            "error::ResourceWarning",
            "-c",
            "import runpy, sys; runpy.run_path(sys.argv[1], run_name='__main__')",
            str(Path(__file__).resolve()),
        ],
        cwd=Path(__file__).resolve().parents[3],
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert child.returncode == 0, child.stdout + child.stderr


def _exercise_owned_loop(failure=None):
    from eval_runner.runner import run_scenario

    seen = []
    teardown = []
    error = RuntimeError(failure)
    marker = object()

    async def pending():
        try:
            await asyncio.Future()
        finally:
            teardown.append("task")

    async def values():
        try:
            yield marker
        finally:
            teardown.append("generator")

    generator = values()
    sockets = []
    tasks = []
    executor_threads = []

    async def run(**_):
        loop = asyncio.get_running_loop()
        seen.append(loop)
        sockets.extend(
            sock for attr in ("_ssock", "_csock") if (sock := getattr(loop, attr, None)) is not None
        )
        assert await anext(generator) is marker
        tasks.append(asyncio.create_task(pending()))
        executor_threads.append(await loop.run_in_executor(None, threading.current_thread))
        if failure == "execution":
            raise error
        return marker

    async def cleanup():
        loop = asyncio.get_running_loop()
        assert loop is seen[0] and not loop.is_closed()
        teardown.append("adapter")
        if failure == "cleanup":
            raise error

    with patch("eval_runner.adapters.close_adapter_sessions", cleanup):
        try:
            result = run_scenario({}, runner=SimpleNamespace(run=run))
        except RuntimeError as exc:
            assert failure is not None and exc is error
        else:
            assert failure is None and result is marker

    (owned,) = seen
    assert owned.is_closed()
    if sys.platform == "win32":
        assert len(sockets) == 2
    assert all(sock.fileno() == -1 for sock in sockets)
    assert teardown[0] == "adapter"
    assert sorted(teardown[1:]) == ["generator", "task"]
    assert tasks[0].cancelled()
    assert not asyncio.all_tasks(owned)
    assert executor_threads and all(not thread.is_alive() for thread in executor_threads)
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        pass
    else:
        raise AssertionError("Owned loop left registered on its thread")
    return owned


def _exercise_borrowed_and_running_loops():
    from eval_runner.runner import run_scenario

    execution = []

    async def run(**_):
        loop = asyncio.get_running_loop()
        execution.append((loop, threading.get_ident()))
        return loop

    async def cleanup():
        assert (asyncio.get_running_loop(), threading.get_ident()) == execution[-1]

    async def run_inside_loop():
        caller = asyncio.get_running_loop()
        thread_id = threading.get_ident()
        worker = run_scenario({}, runner=SimpleNamespace(run=run))
        assert execution[-1][1] != thread_id
        assert worker is not caller and worker.is_closed()
        await asyncio.sleep(0)
        assert asyncio.get_running_loop() is caller and not caller.is_closed()

    with patch("eval_runner.adapters.close_adapter_sessions", cleanup):
        borrowed = asyncio.new_event_loop()
        asyncio.set_event_loop(borrowed)
        try:
            assert run_scenario({}, runner=SimpleNamespace(run=run)) is borrowed
            assert asyncio.get_event_loop() is borrowed and not borrowed.is_closed()
            borrowed.run_until_complete(run_inside_loop())
            assert asyncio.get_event_loop() is borrowed and not borrowed.is_closed()
        finally:
            asyncio.set_event_loop(None)
            borrowed.close()


def _exercise_loop_ownership():
    # Python 3.12 and 3.13 otherwise create a default loop on the first
    # main-thread lookup. That loop also belongs to this invocation.
    from eval_runner.runner import run_scenario

    assert callable(run_scenario)
    if sys.version_info < (3, 14):
        asyncio.set_event_loop_policy(asyncio.DefaultEventLoopPolicy())
    _exercise_owned_loop()

    def fresh_thread():
        loops = [_exercise_owned_loop(failure) for failure in (None, "execution", "cleanup")]
        assert len(set(loops)) == len(loops)

    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(fresh_thread).result(timeout=30)
    _exercise_borrowed_and_running_loops()


if __name__ == "__main__":
    unraisable = []
    sys.unraisablehook = lambda error: unraisable.append(str(error.exc_value))
    _exercise_loop_ownership()
    gc.collect()
    assert not unraisable, unraisable
