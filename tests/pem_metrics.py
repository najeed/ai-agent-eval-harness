"""Opt-in write/read inventory: pytest -p tests.pem_metrics --pem-metrics=DIR.

Uses audit events so pathlib, builtin open, and shutil copies are counted alike.
Only paths and counters are recorded; key contents never enter the report.
Subprocess I/O is outside this process's audit hook and must be measured separately.
"""

import importlib.util
import json
import os
import shutil
import sys
import time
from collections import Counter
from contextvars import ContextVar
from functools import wraps
from pathlib import Path

import pytest

_current = None
_records = []
_started = 0
_copying = ContextVar("pem_metrics_copying", default=False)
_instrumentation = pytest.MonkeyPatch()
_generation_counts = Counter()
_baseline = None


def pytest_addoption(parser):
    parser.addoption("--pem-metrics", help="Directory for per-worker PEM audit JSON")
    parser.addoption(
        "--pem-baseline-fixture", help="Original trust fixture snapshot for A/B measurement"
    )


def _audit(event, args):
    if _current is None:
        return
    if event in {"shutil.copyfile", "_winapi.CopyFile2"}:
        if os.fsdecode(args[1]).endswith(".pem"):
            _current["pem_writes"] += 1
            _current["pem_copies"] += 1
        root = _current.get("root")
        if root:
            for index, kind in ((0, "root_reads"), (1, "root_writes")):
                path = os.fsdecode(args[index]).replace("\\", "/")
                if path.startswith(root + "/"):
                    _current[kind] += 1
        return
    if event != "open" or not isinstance(args[0], (str, bytes)):
        return
    path = os.fsdecode(args[0]).replace("\\", "/")
    if not path.endswith((".pem", "state_authority.key", "signature_policy.json")):
        return
    mode, flags = args[1:3]
    writing = bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
    if path.endswith(".pem") and writing and not _copying.get():
        _current["pem_writes"] += 1
    root = _current.get("root")
    if root and path.startswith(root + "/"):
        _current["root_writes" if writing else "root_reads"] += 1


def pytest_configure(config):
    global _started, _baseline
    if not config.getoption("--pem-metrics"):
        return
    _started = time.perf_counter()
    sys.addaudithook(_audit)
    copyfile = shutil.copyfile

    @wraps(copyfile)
    def counted_copy(*args, **kwargs):
        token = _copying.set(True)
        try:
            return copyfile(*args, **kwargs)
        finally:
            _copying.reset(token)

    _instrumentation.setattr(shutil, "copyfile", counted_copy)
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa

    def count_generation(function, algorithm):
        @wraps(function)
        def generate(*args, **kwargs):
            _generation_counts[algorithm] += 1
            return function(*args, **kwargs)

        return generate

    _instrumentation.setattr(
        ed25519.Ed25519PrivateKey,
        "generate",
        staticmethod(count_generation(ed25519.Ed25519PrivateKey.generate, "ed25519")),
    )
    for module, algorithm in ((rsa, "rsa"), (ec, "ec")):
        _instrumentation.setattr(
            module, "generate_private_key", count_generation(module.generate_private_key, algorithm)
        )
    source = config.getoption("--pem-baseline-fixture")
    if source:
        spec = importlib.util.spec_from_file_location("pem_baseline", source)
        _baseline = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(_baseline)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item, nextitem):
    global _current
    if not item.config.getoption("--pem-metrics"):
        yield
        return
    _current = dict(nodeid=item.nodeid, pem_writes=0, pem_copies=0, root_reads=0, root_writes=0)
    started = time.perf_counter()
    yield
    _current["seconds"] = time.perf_counter() - started
    _records.append(_current)
    _current = None


@pytest.hookimpl(hookwrapper=True)
def pytest_fixture_setup(fixturedef, request):
    original = fixturedef.func
    writes_before = _current["pem_writes"] if _current is not None else 0
    if _baseline is not None and fixturedef.argname == "isolate_trust_root":

        def original_trust_fixture(request, monkeypatch):
            return _baseline.isolate_trust_root(request.getfixturevalue("tmp_path"), monkeypatch)

        fixturedef.func = original_trust_fixture
    try:
        outcome = yield
    finally:
        fixturedef.func = original
    if _current is not None and fixturedef.argname == "isolate_trust_root" and not outcome.excinfo:
        _current["automatic_setup_pem_writes"] = _current["pem_writes"] - writes_before
        root = outcome.get_result()
        if root is not None:
            _current["root"] = str(root).replace("\\", "/")


def pytest_runtest_logreport(report):
    if _current is not None:
        _current[report.when] = report.outcome
        _current[report.when + "_seconds"] = report.duration


def pytest_sessionfinish(session, exitstatus):
    destination = session.config.getoption("--pem-metrics")
    if not destination:
        return
    worker = os.getenv("PYTEST_XDIST_WORKER", "master")
    directory = Path(destination)
    directory.mkdir(parents=True, exist_ok=True)
    totals = Counter()
    for record in _records:
        for key in (
            "pem_writes",
            "pem_copies",
            "root_reads",
            "root_writes",
            "automatic_setup_pem_writes",
            "setup_seconds",
            "call_seconds",
            "teardown_seconds",
        ):
            totals[key] += record.get(key, 0)
    (directory / f"{worker}.json").write_text(
        json.dumps(
            dict(
                totals=totals,
                seconds=time.perf_counter() - _started,
                exitstatus=int(exitstatus),
                generation_calls=_generation_counts,
                tests=_records,
            ),
            indent=2,
        ),
        encoding="utf-8",
    )


def pytest_unconfigure(config):
    _instrumentation.undo()
