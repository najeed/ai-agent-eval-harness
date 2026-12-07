"""Run real advanced/specialist walkthroughs in an isolated, fresh directory."""

import argparse
import json
import sys
from pathlib import Path

from run import GUIDE, ROOT, Commands, environment, ledger, prepare_trust, write_json


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "exercise",
        choices=[
            "multi-agent",
            "failed-handoff",
            "batch",
            "packs",
            "extraction",
            "translation",
            "replay",
            "diagnose",
            "judges",
        ],
    )
    parser.add_argument("--work-dir", required=True, type=Path)
    parser.add_argument(
        "--source-work",
        type=Path,
        help="Previously executed certified workspace for evidence replay",
    )
    parser.add_argument("--ollama-host", default="http://127.0.0.1:11434")
    parser.add_argument(
        "--judge-model", help="An installed local Ollama model; no model is downloaded"
    )
    args = parser.parse_args()
    work = args.work_dir.resolve()
    if (
        work == ROOT
        or work.is_relative_to(GUIDE)
        or any(
            work.is_relative_to(ROOT / name)
            for name in (".git", ".aes", ".agentv", ".codex", ".agents")
        )
    ):
        parser.error("Choose an output directory outside source/configuration metadata")
    work.mkdir(parents=True, exist_ok=False)
    commands = Commands(work, environment(work))
    prepare_trust(commands)
    worker = GUIDE / "support" / "specialist_worker.py"
    if args.exercise in {"multi-agent", "failed-handoff", "translation"}:
        with ledger(work) as settings:
            commands.env["WALKTHROUGH_LAB"] = json.dumps(settings)
            commands.env["AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST"] = settings["url"]
            commands.run([worker, args.exercise])
    elif args.exercise in {"replay", "diagnose"}:
        if args.source_work is None:
            parser.error("--source-work is required for evidence analysis")
        commands.env["TRUST_ROOT"] = str(args.source_work.resolve() / "verifier-trust")
        commands.run([worker, args.exercise, args.source_work.resolve()])
    elif args.exercise == "judges":
        if not args.judge_model or args.source_work is None:
            parser.error(
                "--judge-model and --source-work (a completed core smoke workspace) are required"
            )
        commands.env.update(
            {
                "OLLAMA_HOST": args.ollama_host,
                "OLLAMA_MODEL": args.judge_model,
                "JUDGE_PROVIDER": "ollama",
                "JUDGE_MODEL": args.judge_model,
            }
        )
        commands.env["WALKTHROUGH_JUDGE_SOURCE"] = str(args.source_work.resolve())
        commands.run([worker, args.exercise])
    else:
        commands.run([worker, args.exercise])
    write_json(
        work / "specialist-summary.json",
        {
            "exercise": args.exercise,
            "commands": commands.records,
            "runtime": json.loads(
                (work / "runtime-prerequisites.json").read_text(encoding="utf-8")
            ),
        },
    )
    print(f"Observed {args.exercise} results: {work}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
