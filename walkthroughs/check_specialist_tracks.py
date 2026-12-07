"""Local specialist-tracks acceptance runner; does not modify or install release automation."""

import argparse
import json
import subprocess
import sys
from pathlib import Path

GUIDE = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument(
        "--source-work", type=Path, required=True, help="Completed core smoke directory"
    )
    parser.add_argument("--ollama-host", default="http://127.0.0.1:11434")
    parser.add_argument("--judge-model", required=True)
    args = parser.parse_args()
    work = args.work_dir.resolve()
    work.mkdir(parents=True, exist_ok=False)
    results = []

    def execute(identifier, command, expected=0):
        result = subprocess.run(
            [sys.executable, *map(str, command)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=240,
        )
        (work / (identifier + ".stdout.txt")).write_text(result.stdout, encoding="utf-8")
        (work / (identifier + ".stderr.txt")).write_text(result.stderr, encoding="utf-8")
        results.append(
            {
                "id": identifier,
                "exit_code": result.returncode,
                "passed": result.returncode == expected,
            }
        )
        print(f"{identifier}: {'PASS' if result.returncode == expected else 'FAIL'}", flush=True)

    manifest = json.loads((GUIDE / "manifest.json").read_text(encoding="utf-8"))
    for exercise in manifest["specialist_exercises"]:
        if exercise in {"replay", "diagnose", "judges"}:
            continue
        execute(
            exercise,
            [GUIDE / "specialists.py", exercise, "--work-dir", work / (exercise + " with spaces")],
        )
    execute(
        "replay",
        [
            GUIDE / "specialists.py",
            "replay",
            "--source-work",
            args.source_work / "first with spaces",
            "--work-dir",
            work / "replay",
        ],
    )
    execute(
        "diagnose",
        [
            GUIDE / "specialists.py",
            "diagnose",
            "--source-work",
            args.source_work / "wrong-account with spaces",
            "--work-dir",
            work / "diagnose",
        ],
    )
    execute(
        "diagnose-clean",
        [
            GUIDE / "specialists.py",
            "diagnose",
            "--source-work",
            args.source_work / "first with spaces",
            "--work-dir",
            work / "diagnose-clean",
        ],
    )
    judge_work = work / "judges"
    execute(
        "real-judges",
        [
            GUIDE / "specialists.py",
            "judges",
            "--source-work",
            args.source_work,
            "--ollama-host",
            args.ollama_host,
            "--judge-model",
            args.judge_model,
            "--work-dir",
            judge_work,
        ],
    )
    draft = work / "pending-label-review.json"
    if (judge_work / "judges-results.json").exists():
        execute(
            "prepare-review",
            [
                GUIDE / "calibration.py",
                "prepare",
                "--source",
                judge_work / "judges-results.json",
                "--output",
                draft,
            ],
        )
        execute(
            "unreviewed-calibration-refused",
            [
                GUIDE / "calibration.py",
                "evaluate",
                "--input",
                draft,
                "--output",
                work / "unreviewed-result.json",
            ],
            expected=1,
        )
    execute(
        "integrity-contracts",
        [
            "-m",
            "pytest",
            GUIDE / "tests/test_crypto_and_calibration_integrity.py",
            "-q",
            "--basetemp",
            work / "pytest",
        ],
    )
    report = {
        "results": results,
        "live_cyclecore": "credentialed 3PP validation required; not counted as a local pass",
        "human_calibration": (
            "review workflow implemented; pending explicit label review, not automatically approved"
        ),
        "release_automation": "excluded by user",
    }
    (work / "p1-acceptance.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return 0 if all(item["passed"] for item in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
