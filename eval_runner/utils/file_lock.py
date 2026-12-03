"""OS-backed, directory-keyed serialization for atomic reference providers."""

import math
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

_GATES_LOCK = threading.Lock()
_GATES = {}
_OWNERS = threading.local()


@contextmanager
def directory_write_lock(directory, name=".provider-write.lock", *, timeout=None):
    """One acquisition deadline covers both the thread gate and OS lock.

    Local filesystem calls cannot be preempted in a stalled kernel. Nested ownership
    on this thread reuses its descriptor; the outermost context alone unlocks it.
    """
    if timeout is not None and (timeout < 0 or not math.isfinite(timeout)):
        raise ValueError("Lock timeout must be finite and nonnegative")
    deadline = None if timeout is None else time.monotonic() + timeout
    directory = Path(directory).resolve()
    if Path(name).name != name or name in {"", ".", ".."}:
        raise ValueError("Lock name must be one filename")
    key = os.path.normcase(str(directory / name))
    owned = getattr(_OWNERS, "keys", None)
    if owned is None:
        owned = _OWNERS.keys = set()
    if key in owned:
        yield
        return

    def remaining():
        return None if deadline is None else max(0.0, deadline - time.monotonic())

    # Registry access itself also consumes the same deadline.
    budget = remaining()
    registered = _GATES_LOCK.acquire() if budget is None else _GATES_LOCK.acquire(timeout=budget)
    if not registered:
        raise TimeoutError("Directory lock registry acquisition deadline exceeded")
    try:
        entry = _GATES.setdefault(key, [threading.Lock(), 0])
        entry[1] += 1
        gate = entry[0]
    finally:
        _GATES_LOCK.release()
    acquired = False
    descriptor = None
    locked = False
    try:
        budget = remaining()
        acquired = gate.acquire() if budget is None else gate.acquire(timeout=budget)
        if not acquired:
            raise TimeoutError("Directory thread lock acquisition deadline exceeded")
        directory.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(directory / name, os.O_CREAT | os.O_RDWR, 0o600)
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("Directory OS lock acquisition deadline exceeded")
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError as exc:
                import errno

                if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise
                budget = remaining()
                if budget == 0:
                    raise TimeoutError("Directory OS lock acquisition deadline exceeded") from exc
                time.sleep(min(0.01, budget) if budget is not None else 0.01)
        owned.add(key)
        try:
            yield
        finally:
            owned.remove(key)
    finally:
        try:
            if locked:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            if descriptor is not None:
                os.close(descriptor)
            if acquired:
                gate.release()
            with _GATES_LOCK:
                entry[1] -= 1
                if not entry[1]:
                    del _GATES[key]
