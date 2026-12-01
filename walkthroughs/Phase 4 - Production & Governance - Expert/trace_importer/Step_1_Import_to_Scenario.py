"""Import the walkthrough recording using the real Core CLI; failures propagate."""

import argparse
import json
import subprocess
import sys
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, required=True)
    args = parser.parse_args()
    work = args.work_dir.resolve()
    guide = Path(__file__).resolve().parent
    output = work / "imported_incident_001.json"
    subprocess.run(  # nosec B603
        [
            sys.executable,
            "-m",
            "eval_runner.cli",
            "import-drift",
            "--input",
            str(work / "recording.jsonl"),
            "--format",
            "jsonl",
            "--expectations",
            str(guide / "expectations.json"),
            "--scenario-id",
            "reviewed-incident-001",
            "--execution-mode",
            "live",
            "--industry",
            "finance",
            "--output",
            str(output),
        ],
        cwd=guide.parents[2],
        check=True,
    )
    draft = json.loads(output.read_bytes())
    print(f"Imported {len(draft['workflow']['nodes'])} reviewed task(s) into {output}")
    print("Draft created. No agent was executed and no ledger-state claim was verified.")


if __name__ == "__main__":
    main()
