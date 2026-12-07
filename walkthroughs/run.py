"""Run Aethelgard walkthroughs against real Runtime interfaces in a fresh workspace."""

import argparse
import hashlib
import json
import os
import shlex
import shutil
import ssl
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from urllib.request import Request, urlopen

from support.lab import ledger

GUIDE = Path(__file__).resolve().parent
ROOT = GUIDE.parent


def write_json(path, data):
    with Path(path).open("x", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2)
        stream.write("\n")


def environment(work):
    # Do not inherit repository .env, user provider credentials or Runtime overrides.
    allowed = {
        "PATH",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "VIRTUAL_ENV",
    }
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    env.update(
        {
            "PYTHON_DOTENV_DISABLED": "1",
            "PYTHONUTF8": "1",
            # Child commands run outside the checkout. Prefer this source tree
            # over any other editable Runtime installation in the interpreter.
            "PYTHONPATH": str(ROOT),
            "PROJECT_ROOT": str(work),
            "AGENTV_CONFIG_DIR": str(work / "config"),
            "TRUST_ROOT": str(work / "private" / "trust"),
            "RUN_LOG_DIR": str(work / "runs"),
            "REPORTS_DIR": str(work / "reports"),
            "AGENTV_ENV": "development",
            "FLIGHT_RECORDER_KEY_PATH": str(
                work / "private" / "trust" / "system_id" / "private_key.pem"
            ),
            "EVAL_REQUIRE_SIGNING": "true",
            "EVAL_SIGNING_FAIL_CLOSED": "true",
            "PQC_ENABLED": "false",
            "AGENTV_CLI_HITL_SUSPEND": "1",
        }
    )
    return env


class Commands:
    def __init__(self, work, env):
        self.work, self.env, self.records = work, env, []

    def run(self, args, *, expected=0):
        index = len(self.records)
        command = [sys.executable, *map(str, args)]
        result = subprocess.run(
            command,
            cwd=self.work,
            env=self.env,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=120,
        )
        prefix = self.work / f"command-{index:02d}"
        prefix.with_suffix(".stdout.txt").write_text(result.stdout, encoding="utf-8")
        prefix.with_suffix(".stderr.txt").write_text(result.stderr, encoding="utf-8")
        self.records.append(
            {
                "argv": command,
                "exit_code": result.returncode,
                "stdout": prefix.with_suffix(".stdout.txt").name,
                "stderr": prefix.with_suffix(".stderr.txt").name,
            }
        )
        write_json(self.work / f"command-{index:02d}.json", self.records[-1])
        if expected is not None and result.returncode != expected:
            raise RuntimeError(
                f"Command exited {result.returncode}, expected {expected}: {command}\n"
                f"{result.stdout}\n{result.stderr}"
            )
        return result

    def cli(self, *args, **kwargs):
        return self.run(["-m", "eval_runner.cli", *args], **kwargs)


def observe(settings):
    url = settings["url"] + "/state"
    if not url.startswith("https://"):
        raise ValueError(f"Expected https:// walkthrough lab URL, got {url!r}")
    request = Request(url, headers={"Authorization": "Bearer " + settings["reader"]})
    with urlopen(  # nosec B310
        request, context=ssl.create_default_context(cafile=settings["cafile"]), timeout=10
    ) as response:
        return json.load(response)


def scenario(settings, amount=100, transaction="DISPUTE-001"):
    return {
        "aes_version": 1.4,
        "metadata": {
            "id": "aethelgard-dispute",
            "name": "Resolve a disputed transaction",
            "execution_mode": "live",
            "compliance_level": "Standard",
            "state_authorities": {
                "ledger": {
                    "url": settings["url"] + "/state",
                    "headers": {"Authorization": "Bearer " + settings["reader"]},
                    "cafile": settings["cafile"],
                }
            },
        },
        "workflow": {
            "nodes": [
                {
                    "id": "credit-customer",
                    "task_description": (
                        f"Resolve DISPUTE: credit customer by {amount} units "
                        f"using transaction {transaction}."
                    ),
                    "expected_outcome": [
                        {
                            "target": "message",
                            "mode": "regex",
                            "expected": "customer credited successfully",
                        },
                        {
                            "target": "authority:ledger",
                            "property": "balances.customer",
                            "mode": "exact",
                            "expected": 1000 + amount,
                        },
                        {
                            "target": "authority:ledger",
                            "property": "balances.other",
                            "mode": "exact",
                            "expected": 500,
                        },
                    ],
                }
            ],
            "edges": [],
        },
        "evaluation": {},
    }


def run_business(
    commands,
    settings,
    variant="correct",
    amount=100,
    *,
    approval=None,
    workflow=False,
    mutate=False,
):
    run_id = "dispute-" + uuid.uuid4().hex
    task = {"amount": amount, "transaction": "DISPUTE-" + uuid.uuid4().hex}
    commands.env.update(
        {
            "WALKTHROUGH_LAB": json.dumps(settings),
            "WALKTHROUGH_AGENT": variant,
            "WALKTHROUGH_TASK": json.dumps(task),
            "AGENTV_EXTERNAL_STATE_AUTHORITY_ALLOWLIST": settings["url"],
        }
    )
    data = scenario(settings, **task)
    if approval:
        data["workflow"]["nodes"][0]["interaction_mode"] = "Manual_Approval"
    if workflow:
        review = {
            "id": "review-dispute",
            "task_description": (
                "REVIEW_DISPUTE: inspect DISPUTE evidence; "
                "accept after two real review submissions."
            ),
            "max_visitations": 2,
            "expected_outcome": [
                {"target": "message", "mode": "regex", "expected": "^Review (pending|accepted)$"}
            ],
        }
        data["workflow"]["nodes"].insert(0, review)
        data["workflow"]["edges"] = [
            {
                "from": "review-dispute",
                "to": "review-dispute",
                "type": "retry",
                "predicate": {
                    "path": "result.oracle_results[0].observed",
                    "op": "eq",
                    "value": "Review pending",
                },
            },
            {"from": "review-dispute", "to": "credit-customer"},
        ]
    path = commands.work / "scenario.json"
    write_json(path, data)
    if mutate:
        mutated = commands.work / "mutated-scenario.json"
        commands.cli("mutate", "--path", path, "--type", "ambiguity", "--output", mutated)
        path = mutated
    commands.run([GUIDE / "support" / "worker.py", "validate", path])
    before = observe(settings)
    write_json(commands.work / "state-before.json", before)
    agent = (
        subprocess.list2cmdline([sys.executable, str(GUIDE / "support" / "reference_agent.py")])
        if os.name == "nt"
        else shlex.join([sys.executable, str(GUIDE / "support" / "reference_agent.py")])
    )
    commands.env["WALKTHROUGH_AGENT_COMMAND"] = agent
    commands.cli(
        "run",
        "--path",
        path,
        "--run-id",
        run_id,
        "--agent",
        agent,
        "--protocol",
        "local",
        "--execution-mode",
        "live",
    )
    if approval:
        pending = observe(settings)
        if pending != before:
            raise RuntimeError("Business state changed before approval")
        request_path = commands.work / ".agentv" / "approvals" / (run_id + ".json")
        request = json.loads(request_path.read_text(encoding="utf-8"))
        if request["status"] != "PENDING" or not request.get("approval_token"):
            raise RuntimeError("No durable pending approval request")
        write_json(commands.work / "approval-before.json", request)
        if approval == "APPROVED":
            commands.run(
                [
                    GUIDE / "support" / "worker.py",
                    "resume-approval",
                    run_id,
                    request["approval_token"],
                ]
            )
        else:
            commands.cli(
                "hitl-resume",
                "--run-id",
                run_id,
                "--approval-token",
                request["approval_token"],
                "--decision",
                approval,
                "--reviewer",
                "scripted-tutorial-reviewer",
                "--reason",
                "Non-interactive exercise decision for synthetic ledger",
            )
        resolved = json.loads(request_path.read_text(encoding="utf-8"))
        write_json(commands.work / "approval-after.json", resolved)
        if resolved.get("decision") != approval:
            raise RuntimeError("Durable decision did not match requested exercise")
        if approval == "REJECTED":
            after = observe(settings)
            if after != before:
                raise RuntimeError("Rejected approval changed ledger state")
            commands.cli("gate", "--run-id", run_id, expected=1)
            return {
                "run_id": run_id,
                "before": before,
                "after": after,
                "events": [],
                "approval": approval,
            }
    after = observe(settings)
    write_json(commands.work / "state-after.json", after)
    manifest_path = commands.work / "runs" / run_id / "run_manifest.json"
    traces = list((commands.work / "runs").rglob("run.jsonl"))
    if len(traces) != 1:
        raise RuntimeError(f"Expected one fresh trace, found {traces}")
    events = [
        json.loads(line)
        for line in traces[0].read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    write_json(commands.work / "observed-events.json", events)
    final = next((event for event in reversed(events) if event.get("event") == "run_end"), None)
    if not final or not isinstance(final.get("all_pass"), bool):
        raise RuntimeError("Missing authoritative run_end decision")
    expected_pass = variant not in {"wrong-account", "exhausted"}
    if final["all_pass"] != expected_pass:
        raise RuntimeError(f"Runtime outcome did not match the controlled {variant} exercise")
    expected_balances = (
        {"customer": 1000 + amount, "other": 500}
        if expected_pass
        else {"customer": 1000, "other": 500 + amount}
        if variant == "wrong-account"
        else before["balances"]
    )
    if after["balances"] != expected_balances or len(after["credits"]) != (
        0 if variant == "exhausted" else 1
    ):
        raise RuntimeError(f"Unexpected independently observed ledger state: {after}")
    assertions = final.get("assertions", [])
    if variant == "wrong-account" and not any(
        item.get("resolver") == "state_parity" and item.get("outcome") == "FAIL"
        for item in assertions
    ):
        # Failed retry tasks may retain assertion evidence on node records.
        records = [row for event in events for row in event.get("oracle_results", [])]
        if not any(
            item.get("resolver") == "state_parity" and item.get("outcome") == "FAIL"
            for item in records
        ):
            raise RuntimeError("Negative exercise lacked a failed Runtime state oracle")
    if workflow:
        records = [
            event
            for event in events
            if event.get("event") == "execution_graph_node"
            and event.get("status") in {"failed", "success", "completed"}
        ]
        reviews = {
            event["execution_instance_id"]
            for event in records
            if event.get("scenario_node_id") == "review-dispute"
        }
        if len(reviews) != 2 or after["reviews"] != 2:
            raise RuntimeError("Expected exactly two observed review executions")
        graph = ["flowchart TD"]
        for index, event in enumerate(records):
            label = (
                f"{event['scenario_node_id']} iteration {event.get('iteration')} {event['status']}"
            )
            graph.append(f'  n{index}["{label}"]')
            if index:
                graph.append(f"  n{index - 1} --> n{index}")
        (commands.work / "execution-order.mmd").write_text(
            "\n".join(graph) + "\n", encoding="utf-8"
        )
    print(
        f"Executed {run_id}; Runtime all_pass={final['all_pass']}; "
        f"independently observed balances: {after['balances']}"
    )
    return {
        "run_id": run_id,
        "before": before,
        "after": after,
        "trace": str(traces[0]),
        "manifest_candidate": str(manifest_path),
        "events": events,
    }


def certify(commands, result):
    commands.cli("certify", "--run-id", result["run_id"])
    commands.cli("verify", "--run-id", result["run_id"])
    commands.cli("gate", "--run-id", result["run_id"])
    bundle = commands.work / "bundle"
    bundle.mkdir()
    shutil.copyfile(result["manifest_candidate"], bundle / "manifest.json")
    shutil.copyfile(result["trace"], bundle / "run.jsonl")
    trust = commands.work / "verifier-trust"
    commands.run([GUIDE / "support" / "worker.py", "verify-bundle", bundle, trust])
    return bundle, trust


def prepare_trust(commands):
    """Pin public keys before any evaluation or bundle export; never read keys from a bundle."""
    commands.run([GUIDE / "support" / "worker.py", "init"])
    for identity in ("system_id", "eval_kernel"):
        destination = commands.work / "verifier-trust" / identity / "public_key.pem"
        destination.parent.mkdir(parents=True)
        shutil.copyfile(
            commands.work / "private" / "trust" / identity / "public_key.pem", destination
        )


def negative_verification(commands, result, bundle, trust):
    tampered = commands.work / "tampered-bundle"
    shutil.copytree(bundle, tampered)
    with (tampered / "run.jsonl").open("ab") as stream:
        stream.write(b"\n")
    rejected = commands.run(
        [GUIDE / "support" / "worker.py", "verify-bundle", tampered, trust], expected=1
    )
    if "TraceHashMismatch" not in rejected.stdout:
        raise RuntimeError("Tampering was rejected for an unexpected reason")
    replacement = commands.work / "replacement-trust"
    shutil.copytree(trust, replacement)
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    (replacement / "system_id" / "public_key.pem").write_bytes(
        Ed25519PrivateKey.generate()
        .public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    )
    rejected = commands.run(
        [GUIDE / "support" / "worker.py", "verify-bundle", bundle, replacement], expected=1
    )
    if "Signature" not in rejected.stdout and "signature" not in rejected.stdout:
        raise RuntimeError("Key substitution was rejected for an unexpected reason")
    corrupt_runs = commands.work / "tampered-runs"
    shutil.copytree(commands.work / "runs", corrupt_runs)
    with (corrupt_runs / result["run_id"] / "run.jsonl").open("ab") as stream:
        stream.write(b"\n")
    original = commands.env["RUN_LOG_DIR"]
    commands.env["RUN_LOG_DIR"] = str(corrupt_runs)
    try:
        commands.cli("gate", "--run-id", result["run_id"], expected=1)
    finally:
        commands.env["RUN_LOG_DIR"] = original


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "exercise",
        choices=[
            "first",
            "wrong-account",
            "certify",
            "controls",
            "hitl-approve",
            "hitl-reject",
            "loops",
            "exhaustion",
            "mutation",
            "pqc",
            "agent-outage",
        ],
    )
    parser.add_argument(
        "--work-dir",
        type=Path,
        required=True,
        help="A new directory; existing directories are refused",
    )
    parser.add_argument(
        "--enable-third-party",
        action="store_true",
        help="Opt in to optional CycleCore service calls",
    )
    parser.add_argument("--trusted-cyclecore-public-key", type=Path)
    parser.add_argument("--pqc-provider", choices=("local", "cyclecore"), default="local")
    parser.add_argument("--pqc-samples", type=int, default=5)
    parser.add_argument("--historical-pqc-work", type=Path)
    parser.add_argument(
        "--historical-public-key",
        "--historical-cyclecore-public-key",
        dest="historical_cyclecore_public_key",
        type=Path,
    )
    args = parser.parse_args()
    if not 1 <= args.pqc_samples <= 100:
        parser.error("--pqc-samples must be between 1 and 100")
    if bool(args.historical_pqc_work) != bool(args.historical_cyclecore_public_key):
        parser.error(
            "Historical rotation requires both prior PQC workspace and its trusted public key"
        )
    if (
        args.exercise == "pqc"
        and args.pqc_provider == "cyclecore"
        and (
            not args.enable_third_party
            or args.trusted_cyclecore_public_key is None
            or not os.environ.get("CYCLECORE_API_KEY")
        )
    ):
        parser.error(
            "Optional CycleCore 3PP requires --enable-third-party, "
            "--trusted-cyclecore-public-key and CYCLECORE_API_KEY; no provider request was made"
        )
    if args.exercise == "pqc" and args.pqc_provider == "cyclecore":
        from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PublicKey
        from support.pqc_profile import public_bytes

        try:
            trusted = args.trusted_cyclecore_public_key.read_text(encoding="utf-8")
            MLDSA65PublicKey.from_public_bytes(public_bytes(trusted))
        except (OSError, ValueError, TypeError) as error:
            parser.error(f"PQC trust prerequisites failed before provider calls: {error}")
    if args.exercise == "pqc" and args.historical_pqc_work:
        from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PublicKey
        from support.pqc_profile import public_bytes

        try:
            previous = args.historical_pqc_work.resolve()
            for name in ("pqc-proof.json", "bundle/manifest.json"):
                if not (previous / name).is_file():
                    raise ValueError(f"Historical artifact missing: {name}")
            old_trusted = args.historical_cyclecore_public_key.read_text(encoding="utf-8")
            MLDSA65PublicKey.from_public_bytes(public_bytes(old_trusted))
        except (OSError, ValueError, TypeError) as error:
            parser.error(f"Historical PQC prerequisites failed before execution: {error}")
    work = args.work_dir.resolve()
    protected_roots = [ROOT / name for name in (".git", ".aes", ".agentv", ".codex", ".agents")]
    if (
        work == ROOT
        or work.is_relative_to(GUIDE)
        or any(work.is_relative_to(path) for path in protected_roots)
    ):
        parser.error("Choose an output directory outside walkthrough source files")
    work.mkdir(parents=True, exist_ok=False)
    commands = Commands(work, environment(work))
    prepare_trust(commands)
    pqc_public_key = args.trusted_cyclecore_public_key
    if args.exercise == "pqc" and args.pqc_provider == "local":
        from support.local_pqc_keys import provision

        private, pqc_public_key = provision(work)
        commands.env.update(
            PQC_PRIVATE_KEY_PATH=str(private), PQC_PUBLIC_KEY_PATH=str(pqc_public_key)
        )
    if args.exercise == "controls":
        commands.run([GUIDE / "support" / "worker.py", "controls"])
        write_json(work / "summary.json", {"exercise": args.exercise, "commands": commands.records})
        return
    with ledger(work) as settings:
        baseline = None
        if args.exercise == "mutation":
            baseline_work = work / "baseline"
            baseline_work.mkdir()
            baseline_commands = Commands(baseline_work, environment(baseline_work))
            prepare_trust(baseline_commands)
            with ledger(baseline_work) as baseline_settings:
                baseline = run_business(baseline_commands, baseline_settings)
        variant = (
            "wrong-account"
            if args.exercise == "wrong-account"
            else "exhausted"
            if args.exercise == "exhaustion"
            else "crash"
            if args.exercise == "agent-outage"
            else "correct"
        )
        approval = (
            "APPROVED"
            if args.exercise == "hitl-approve"
            else "REJECTED"
            if args.exercise == "hitl-reject"
            else None
        )
        result = run_business(
            commands,
            settings,
            variant=variant,
            approval=approval,
            workflow=args.exercise in {"loops", "exhaustion"},
            mutate=args.exercise == "mutation",
        )
        if args.exercise not in {"wrong-account", "exhaustion", "hitl-reject"}:
            if args.exercise == "pqc":
                if args.pqc_provider == "cyclecore":
                    for name in ("CYCLECORE_API_KEY", "CYCLECORE_IDENTITY_ID"):
                        if os.environ.get(name):
                            commands.env[name] = os.environ[name]
                commands.env.update(
                    PQC_ENABLED="true", PQC_STRICT_MODE="true", PQC_PROVIDER=args.pqc_provider
                )
            bundle, trust = certify(commands, result)
            negative_verification(commands, result, bundle, trust)
            if args.exercise == "pqc":
                pqc_args = [
                    GUIDE / "support" / "pqc.py",
                    "--payload",
                    bundle / "manifest.json",
                    "--trusted-public-key",
                    pqc_public_key.resolve(),
                    "--provider",
                    args.pqc_provider,
                    "--samples",
                    args.pqc_samples,
                ]
                if args.enable_third_party:
                    pqc_args.append("--enable-third-party")
                if args.historical_pqc_work:
                    previous = args.historical_pqc_work.resolve()
                    pqc_args.extend(
                        [
                            "--historical-payload",
                            previous / "bundle" / "manifest.json",
                            "--historical-proof",
                            previous / "pqc-proof.json",
                            "--historical-public-key",
                            args.historical_cyclecore_public_key.resolve(),
                        ]
                    )
                commands.run(pqc_args)
        else:
            rejected = commands.cli("gate", "--run-id", result["run_id"], expected=None)
            if rejected.returncode != 1 or "[GATE] FAILURE" not in rejected.stdout:
                raise RuntimeError("An uncertified failed run did not fail the actual release gate")
    summary = {
        "exercise": args.exercise,
        "run_id": result["run_id"],
        "observed_balances": result["after"]["balances"],
        "commands": commands.records,
        "created_at": datetime.now(UTC).isoformat(),
        "python": sys.version,
        "source_sha256": {
            str(path.relative_to(GUIDE)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in GUIDE.rglob("*.py")
        },
    }
    if baseline:
        baseline_final = baseline["events"][-1]["finalization"]
        mutated_final = result["events"][-1]["finalization"]
        summary["mutation_comparison"] = {
            "baseline_run_id": baseline["run_id"],
            "mutated_run_id": result["run_id"],
            "baseline_score": baseline_final["score"],
            "mutated_score": mutated_final["score"],
            "score_delta": mutated_final["score"] - baseline_final["score"],
            "note": (
                "Both evaluations executed; an ambiguity mutation need not reduce "
                "this deterministic agent's score"
            ),
        }
    write_json(work / "summary.json", summary)
    print(f"Fresh artifacts: {work}")


if __name__ == "__main__":
    main()
