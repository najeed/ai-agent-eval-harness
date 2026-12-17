"""Run the architecture hook without inheriting a destructive pytest basetemp."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path


def main() -> int:
    environment = os.environ.copy()
    # Shell-wide pytest arguments may name another running suite's basetemp.
    # Pytest recursively deletes that directory when its fixtures initialize.
    environment.pop("PYTEST_ADDOPTS", None)
    with tempfile.TemporaryDirectory(prefix="agentv-architecture-") as directory:
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "tests/unit/test_architectural_purity.py",
                "-k",
                "test_no_silent_exception_blocks",
                "-q",
                "--no-cov",
                "--basetemp",
                str(Path(directory) / "pytest"),
            ],
            cwd=Path(__file__).resolve().parents[2],
            env=environment,
            check=False,
        ).returncode


if __name__ == "__main__":
    raise SystemExit(main())
