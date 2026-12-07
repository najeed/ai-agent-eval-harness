"""Browse the real local Console against an isolated walkthrough workspace."""

import argparse
import secrets
import subprocess
import sys
from pathlib import Path

from run import environment


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--ui-dist", type=Path, required=True)
    parser.add_argument("--port", type=int, default=5000)
    args = parser.parse_args()
    work, ui = args.work_dir.resolve(), args.ui_dist.resolve()
    if not (work / "summary.json").is_file() or not (ui / "index.html").is_file():
        parser.error("An executed walkthrough workspace and built Console assets are required")
    key_file = work / "private" / "console-key.txt"
    if not key_file.exists():
        key_file.write_text(secrets.token_urlsafe(32), encoding="utf-8")
    env = environment(work)
    env["SERVICE_API_KEY"] = key_file.read_text(encoding="utf-8")
    env["WALKTHROUGH_UI_DIST"] = str(ui)
    print(
        f"Open http://127.0.0.1:{args.port}/; use the local key in {key_file}. "
        "No authorization bypass is enabled.",
        flush=True,
    )
    return subprocess.run(
        [sys.executable, str(Path(__file__).parent / "support" / "console.py"), str(args.port)],
        env=env,
        cwd=work,
    ).returncode


if __name__ == "__main__":
    raise SystemExit(main())
