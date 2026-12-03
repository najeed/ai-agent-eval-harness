"""Reference providers serialize scopes without a global acquisition bottleneck."""

import multiprocessing
import threading
import time

import pytest

from eval_runner.utils.file_lock import directory_write_lock

pytestmark = pytest.mark.trust_root("empty")


def _hold_process(directory, ready, release):
    with directory_write_lock(directory, timeout=5):
        ready.set()
        assert release.wait(10)


@pytest.mark.parametrize("process", [False, True])
def test_whole_acquisition_deadline_and_unrelated_scope_progress(tmp_path, process):
    context = multiprocessing.get_context("spawn") if process else threading
    ready, release = context.Event(), context.Event()
    directory = tmp_path / "contended"
    worker = (
        context.Process(target=_hold_process, args=(directory, ready, release))
        if process
        else threading.Thread(target=_hold_process, args=(directory, ready, release))
    )
    worker.start()
    try:
        assert ready.wait(10)
        before = time.monotonic()
        with pytest.raises(TimeoutError):
            with directory_write_lock(directory, timeout=0.15):
                pytest.fail("Foreign lock owner was ignored")
        assert time.monotonic() - before < 2
        with directory_write_lock(tmp_path / "independent", timeout=0.2):
            pass
    finally:
        release.set()
        worker.join(10)
        if process and worker.is_alive():
            worker.terminate()
            worker.join(5)
    assert not worker.is_alive()
    if process:
        assert worker.exitcode == 0
    with directory_write_lock(directory, timeout=0.5):
        pass


def test_nested_ownership_and_exception_cleanup(tmp_path):
    with directory_write_lock(tmp_path, timeout=0.5):
        with directory_write_lock(tmp_path, timeout=0.1):
            pass
        observed = []

        def contender():
            try:
                with directory_write_lock(tmp_path, timeout=0.1):
                    observed.append("unlocked-too-early")
            except TimeoutError:
                observed.append("still-owned")

        thread = threading.Thread(target=contender)
        thread.start()
        thread.join(2)
        assert observed == ["still-owned"]
    with pytest.raises(ValueError, match="controlled"):
        with directory_write_lock(tmp_path, timeout=0.5):
            raise ValueError("controlled")
    with directory_write_lock(tmp_path, timeout=0.5):
        pass


@pytest.mark.parametrize("timeout", [-1, float("nan"), float("inf")])
def test_invalid_deadlines_are_rejected(tmp_path, timeout):
    with pytest.raises(ValueError):
        with directory_write_lock(tmp_path, timeout=timeout):
            pytest.fail("Invalid lock deadline accepted")
