"""Actual Runtime/provider operations for advanced walkthroughs; no mock providers."""

import asyncio
import hashlib
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path

GUIDE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(GUIDE))
from run import Commands, observe, scenario, write_json  # noqa: E402


def validate(data):
    from eval_runner.execution_ir import compile_evaluation_plan, compile_workflow
    from eval_runner.loader import validate_scenario_schema

    errors = validate_scenario_schema(data)
    if errors:
        raise ValueError(errors)
    compile_workflow(data)
    compile_evaluation_plan(data)


def shell_command(args):
    return (
        subprocess.list2cmdline(list(map(str, args)))
        if os.name == "nt"
        else shlex.join(list(map(str, args)))
    )


async def team(fault=False):
    from eval_runner import config
    from eval_runner.adapters import local_subprocess_adapter
    from eval_runner.plugins import PluginManager
    from eval_runner.reference.local_run_store import LocalFileRunStore
    from eval_runner.reference.signing import LocalEd25519SigningBackend
    from eval_runner.runner import DefaultRunner
    from eval_runner.verifier import TraceVerifier

    work = Path.cwd()
    settings = json.loads(os.environ["WALKTHROUGH_LAB"])
    os.environ["WALKTHROUGH_TEAM_ROOT"] = str(work)
    os.environ["WALKTHROUGH_TEAM_FAULT"] = "tamper" if fault else "none"
    for role in ("investigator", "clerk", "auditor"):
        source = work / "private" / "actors" / role
        TraceVerifier.generate_key_pair(str(source))
        target = work / "actor-trust" / role
        target.mkdir(parents=True)
        shutil.copyfile(source / "public_key.pem", target / "public_key.pem")
    data = scenario(settings)
    data["metadata"]["id"] = "aethelgard-independent-team"
    data["workflow"] = {
        "nodes": [
            {
                "id": "investigator",
                "task_description": "investigator: investigate DISPUTE-TEAM and authorize customer",
                "expected_outcome": [
                    {
                        "target": "message",
                        "mode": "exact",
                        "expected": "investigator authorized customer credit",
                    }
                ],
            },
            {
                "id": "clerk",
                "task_description": "clerk: verify the signed authorization and credit its account",
                "expected_outcome": [
                    {
                        "target": "message",
                        "mode": "exact",
                        "expected": "clerk credited authorized customer",
                    }
                ],
            },
            {
                "id": "auditor",
                "task_description": "auditor: verify clerk receipt and independently read balances",
                "expected_outcome": [
                    {
                        "target": "message",
                        "mode": "exact",
                        "expected": "auditor verified actual ledger",
                    },
                    *data["workflow"]["nodes"][0]["expected_outcome"][1:],
                ],
            },
        ],
        "edges": [{"from": "investigator", "to": "clerk"}, {"from": "clerk", "to": "auditor"}],
    }
    validate(data)
    write_json(work / "team-scenario.json", data)
    calls = []

    async def route(payload, endpoint, **kwargs):
        role = payload["task_description"].split(":", 1)[0]
        if role not in {"investigator", "clerk", "auditor"}:
            raise ValueError("No actor route for " + role)
        command = shell_command([sys.executable, GUIDE / "support" / "team_actor.py", role])
        response = await local_subprocess_adapter(payload, command)
        calls.append({"role": role, "request": payload, "response": response})
        return response

    store = LocalFileRunStore(config.RUN_LOG_DIR)
    runner = DefaultRunner(
        run_store=store,
        plugin_registry=PluginManager(explicit=True).seal(),
        adapters={"local": route},
    )
    run_id = "team-" + uuid.uuid4().hex
    result = await runner.run(
        data,
        run_id=run_id,
        metadata={
            "execution_mode": "live",
            "execution_mode_declared": True,
            "protocol": "local",
            "agent": "explicit-role-router",
        },
    )
    after = observe(settings)
    write_json(work / "team-transports.json", calls)
    expected_roles = ["investigator", "clerk"] if fault else ["investigator", "clerk", "auditor"]
    if [call["role"] for call in calls] != expected_roles or len(
        {call["response"]["pid"] for call in calls}
    ) != len(calls):
        raise RuntimeError("Independent actor invocations were not observed")
    if bool(result.successful_attempts) != (not fault):
        raise RuntimeError("Unexpected Runtime team outcome")
    expected_balances = (
        {"customer": 1000, "other": 500} if fault else {"customer": 1100, "other": 500}
    )
    if after["balances"] != expected_balances:
        raise RuntimeError("Unexpected team business state")
    if fault and "Handoff signature rejected" not in calls[-1]["response"]["content"]:
        raise RuntimeError("Failed coordination lacked the expected signature rejection")
    with sqlite3.connect(work / "ledger.sqlite3") as db:
        receipts = [
            {"role": role, "payload": json.loads(payload), "signature": signature}
            for role, payload, signature in db.execute(
                "SELECT role,payload,signature FROM handoffs"
            )
        ]
    signer = LocalEd25519SigningBackend()
    for receipt in receipts:
        payload = json.dumps(receipt["payload"], sort_keys=True, separators=(",", ":")).encode()
        if not signer.verify_signature(
            payload, receipt["signature"], work / "actor-trust" / receipt["role"] / "public_key.pem"
        ):
            raise RuntimeError("Actor receipt failed independent verification")
    write_json(
        work / "team-results.json",
        {
            "run_id": run_id,
            "successful_attempts": result.successful_attempts,
            "state": after,
            "signed_handoffs": receipts,
            "transport_calls": len(calls),
            "controlled_handoff_tamper": fault,
        },
    )


def packs():
    work = Path.cwd()
    command_dir = work / "pack-commands"
    command_dir.mkdir()
    commands = Commands(command_dir, dict(os.environ))
    sources = []
    for label, version, description in [
        ("v1", "1.0.0", "Initial pack"),
        ("v2", "2.0.0", "Upgrade pack"),
        ("v2-revision", "2.0.0", "Reviewed revision"),
    ]:
        source = work / "pack-sources" / label
        (source / "scenarios").mkdir(parents=True)
        data = {
            "aes_version": 1.4,
            "metadata": {
                "id": "aethelgard-pack-" + label,
                "name": description,
                "compliance_level": "Standard",
            },
            "workflow": {
                "nodes": [
                    {
                        "id": "inspect",
                        "task_description": "Inspect local pack",
                        "expected_outcome": [{"target": "message", "expected": "inspected"}],
                    }
                ],
                "edges": [],
            },
            "evaluation": {},
        }
        validate(data)
        raw = json.dumps(data, indent=2).encode()
        (source / "scenarios" / "inspect.json").write_bytes(raw)
        write_json(
            source / "pack.yaml",
            {
                "name": "aethelgard",
                "flavor": "TUTORIAL",
                "version": version,
                "files": {"scenarios/inspect.json": hashlib.sha256(raw).hexdigest()},
            },
        )
        sources.append(source)
        commands.cli("install", source)
        installed = work / "industries" / "aethelgard" / "TUTORIAL" / version
        manifest = json.loads((installed / "pack_manifest.json").read_text(encoding="utf-8"))
        if (
            manifest["version"] != version
            or (installed / "scenarios" / "inspect.json").read_bytes() != raw
        ):
            raise RuntimeError("Installed pack content or version mismatch")
    archives = list(
        (work / "industries" / "aethelgard" / "TUTORIAL" / ".archived").glob(
            "*/scenarios/inspect.json"
        )
    )
    if (
        len(archives) != 1
        or archives[0].read_bytes() != (sources[1] / "scenarios/inspect.json").read_bytes()
    ):
        raise RuntimeError("Archived same-version pack did not preserve previous bytes")
    listing = commands.cli("list", "--search", "aethelgard")
    if "aethelgard" not in listing.stdout.lower():
        raise RuntimeError("Installed scenarios absent from actual catalog output")
    (sources[2] / "scenarios" / "inspect.json").write_bytes(b"{}")
    commands.cli("install", sources[2], expected=1)
    current = (
        work / "industries" / "aethelgard" / "TUTORIAL" / "2.0.0" / "scenarios" / "inspect.json"
    )
    if json.loads(current.read_text())["metadata"]["name"] != "Reviewed revision":
        raise RuntimeError("Failed checksum installation changed the current pack")
    write_json(
        work / "packs-results.json",
        {
            "versions_present": ["1.0.0", "2.0.0"],
            "archival": str(archives[0]),
            "archived_sha256": hashlib.sha256(archives[0].read_bytes()).hexdigest(),
            "bad_checksum_exit": 1,
            "semantics": "versions coexist; replacing the same version archives its prior contents",
            "commands": commands.records,
        },
    )


def replay(source):
    from eval_runner.trace_utils import reconstruct_results_from_events
    from eval_runner.verifier import VerificationAuthority

    source = Path(source)
    manifest = json.loads((source / "bundle" / "manifest.json").read_text(encoding="utf-8"))
    raw = (source / "bundle" / "run.jsonl").read_bytes()

    def verify(data):
        return VerificationAuthority.verify_package(
            manifest["verification_package"],
            raw_trace_bytes=data,
            canonical_manifest=manifest["execution_manifest"],
            scenario_data=manifest["scenario_data"],
            trust_root=source / "verifier-trust",
        )

    verification = verify(raw)
    if not verification.get("verified") or verify(raw + b"\n").get("verified"):
        raise RuntimeError(f"Replay source verification failed: {verification}")
    events = [json.loads(line) for line in raw.decode().splitlines() if line.strip()]
    projections = [reconstruct_results_from_events(events) for _ in range(2)]
    rendered = [json.dumps(item, sort_keys=True, default=str).encode() for item in projections]
    if rendered[0] != rendered[1]:
        raise RuntimeError("Evidence replay projection is not deterministic")
    state_assertions = [
        row
        for row in events[-1]["assertions"]
        if row.get("resolver") == "state_parity" and "authority:" in row.get("oracle_id", "")
    ]
    if not state_assertions or any(row["outcome"] != "PASS" for row in state_assertions):
        raise RuntimeError("Replay lacks verified business-state assertions")
    command_dir = Path.cwd() / "replay-commands"
    command_dir.mkdir()
    commands = Commands(command_dir, dict(os.environ))
    commands.env["RUN_LOG_DIR"] = str(source / "runs")
    commands.cli("replay", "--run-id", manifest["run_id"])
    write_json(
        Path("replay-results.json"),
        {
            "source_trace_sha256": hashlib.sha256(raw).hexdigest(),
            "projection_sha256": hashlib.sha256(rendered[0]).hexdigest(),
            "repeat_equal": rendered[0] == rendered[1],
            "state_assertions": state_assertions,
            "tampered_input_rejected": not verify(raw + b"\n").get("verified"),
            "scope": "verified evidence reconstruction; no agent or production-state reexecution",
        },
    )


def main():
    operation = sys.argv[1]
    if operation in {"multi-agent", "failed-handoff"}:
        asyncio.run(team(operation == "failed-handoff"))
    elif operation == "packs":
        packs()
    elif operation == "replay":
        replay(sys.argv[2])
    elif operation == "diagnose":
        from eval_runner.trace_utils import reconstruct_results_from_events

        source = Path(sys.argv[2])
        summary = json.loads((source / "summary.json").read_text(encoding="utf-8"))
        trace = source / "runs" / summary["run_id"] / "run.jsonl"
        events = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
        failures = [
            {
                "oracle_id": row["oracle_id"],
                "expected": row.get("expected"),
                "observed": row.get("observed"),
                "outcome": row["outcome"],
                "source_seq": events[-1]["_seq"],
            }
            for row in events[-1].get("assertions", [])
            if row["outcome"] in {"FAIL", "INVALID"}
        ]
        write_json(
            Path("diagnosis-results.json"),
            {
                "run_id": summary["run_id"],
                "trace_sha256": hashlib.sha256(trace.read_bytes()).hexdigest(),
                "failed_assertions": failures,
                "runtime_triage": reconstruct_results_from_events(events),
                "classification": "observed_assertion_failure"
                if failures
                else "no_failed_terminal_assertions",
                "causal_attribution": "unresolved; no model-versus-code cause inferred",
                "severity": "not assigned without an explicit business impact policy",
            },
        )
    else:
        from specialist_tracks import run_track

        asyncio.run(run_track(operation))


if __name__ == "__main__":
    main()
