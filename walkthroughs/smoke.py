"""Execute retained walkthroughs and negative paths without mocking Runtime providers."""

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from time import perf_counter
from urllib.parse import unquote

GUIDE = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, required=True)
    args = parser.parse_args()
    work = args.work_dir.resolve()
    work.mkdir(parents=True, exist_ok=False)
    manifest = json.loads((GUIDE / "manifest.json").read_text(encoding="utf-8"))
    originals = {
        path: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in [GUIDE.parent / "eval_config.json"]
        if path.exists()
    }
    results = []

    def execute(name, command, expected=0):
        start = perf_counter()
        result = subprocess.run(
            [sys.executable, *map(str, command)],
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=240,
        )
        (work / f"{name}.stdout.txt").write_text(result.stdout, encoding="utf-8")
        (work / f"{name}.stderr.txt").write_text(result.stderr, encoding="utf-8")
        results.append(
            {
                "id": name,
                "exit_code": result.returncode,
                "expected_exit": expected,
                "passed": result.returncode == expected,
                "elapsed_seconds": perf_counter() - start,
            }
        )
        print(
            f"{name}: {'PASS' if result.returncode == expected else 'FAIL'} "
            f"(exit {result.returncode})",
            flush=True,
        )

    for exercise in manifest["core_exercises"]:
        execute(
            exercise, [GUIDE / "run.py", exercise, "--work-dir", work / (exercise + " with spaces")]
        )
    execute(
        "agent-outage",
        [GUIDE / "run.py", "agent-outage", "--work-dir", work / "outage"],
        expected=1,
    )
    execute(
        "reuse-refused",
        [GUIDE / "run.py", "first", "--work-dir", work / "first with spaces"],
        expected=1,
    )
    execute(
        "optional-pqc-not-enabled",
        [
            GUIDE / "run.py",
            "pqc",
            "--pqc-provider",
            "cyclecore",
            "--work-dir",
            work / "disabled-pqc",
        ],
        expected=2,
    )
    importer = GUIDE / manifest["retained_importer"]
    execute("import-generate", [importer / "Generate_Prod_Log.py", "--work-dir", work / "import"])
    execute(
        "import-draft", [importer / "Step_1_Import_to_Scenario.py", "--work-dir", work / "import"]
    )
    from run import Commands, environment

    invalid_work = work / "invalid-scenario"
    invalid_work.mkdir()
    (invalid_work / "invalid.json").write_text("{}", encoding="utf-8")
    validation = Commands(invalid_work, environment(invalid_work)).run(
        [GUIDE / "support" / "worker.py", "validate", invalid_work / "invalid.json"], expected=1
    )
    results.append(
        {"id": "schema-invalid-rejected", "passed": "required property" in validation.stderr}
    )
    expected_roots = set(manifest["curriculum_roots"]) | {"support", "tests"}
    observed_roots = {
        path.name
        for path in GUIDE.iterdir()
        if path.is_dir() and not path.name.startswith((".", "__"))
    }
    structure_failures = [
        *[f"missing directory: {name}" for name in sorted(expected_roots - observed_roots)],
        *[f"unexpected directory: {name}" for name in sorted(observed_roots - expected_roots)],
    ]
    for root in manifest["curriculum_roots"]:
        for path in (GUIDE / root).rglob("*"):
            if (
                path.is_dir()
                and not path.name.startswith((".", "__"))
                and not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", path.name)
            ):
                structure_failures.append(
                    f"noncanonical guide directory: {path.relative_to(GUIDE)}"
                )
    results.append(
        {
            "id": "canonical-curriculum-structure",
            "passed": not structure_failures,
            "failures": structure_failures,
        }
    )
    bad_code_paths = []
    for path in GUIDE.rglob("*.md"):
        for match in re.finditer(
            r'(?:python|python\.exe)\s+(?:"([^"]+\.py)"|([^\s]+\.py))',
            path.read_text(encoding="utf-8"),
        ):
            target = match.group(1) or match.group(2)
            if target.startswith("walkthroughs/") and not (GUIDE.parent / target).is_file():
                bad_code_paths.append({"source": str(path.relative_to(GUIDE)), "path": target})
    results.append(
        {
            "id": "documented-python-entry-paths",
            "passed": not bad_code_paths,
            "failures": bad_code_paths,
        }
    )
    broken = []
    for path in GUIDE.rglob("*.md"):
        for match in re.finditer(
            r"\[[^\]]*\]\((<[^>]+>|[^)]+)\)", path.read_text(encoding="utf-8")
        ):
            target = unquote(match.group(1).strip("<>"))
            if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", target) or target.startswith("#"):
                continue
            if not (path.parent / target.split("#")[0]).exists():
                broken.append({"source": str(path.relative_to(GUIDE)), "target": target})
    results.append({"id": "local-markdown-targets", "passed": not broken, "broken": broken})
    results.append(
        {
            "id": "repository-config-unchanged",
            "passed": all(
                hashlib.sha256(path.read_bytes()).hexdigest() == digest
                for path, digest in originals.items()
            ),
        }
    )
    report = {
        "results": results,
        "optional_cyclecore": (
            "not executed; requires explicit third-party opt-in, credentials and a trusted key"
        ),
        "limits": [
            "not a clean dependency installation test",
            "no browser interaction or learner timing measured",
            "local link existence only; not external URLs or rendering",
        ],
    }
    (work / "acceptance.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return 0 if all(result["passed"] for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
