"""Measured protocol execution, extraction integration, PRD translation and real judges."""

import copy
import hashlib
import io
import json
import os
import socketserver
import sys
import threading
import uuid
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import perf_counter

from arithmetic_agent import answer
from run import Commands, observe, scenario, write_json
from specialist_worker import GUIDE, shell_command, validate


def commands_for(name):
    folder = Path.cwd() / (name + "-commands")
    folder.mkdir()
    return Commands(folder, dict(os.environ))


async def batch():
    from eval_runner.adapters import http_adapter, local_subprocess_adapter, socket_adapter
    from eval_runner.adapters.common import SessionManager

    observed = []
    seen_keys = set()

    class HTTP(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            key = self.headers.get("Idempotency-Key", "unmarked")
            first = key not in seen_keys
            seen_keys.add(key)
            status = 503 if first else 200
            response = (
                {"error": "deliberately injected transient failure"} if first else answer(request)
            )
            observed.append({"protocol": "http", "key": key, "request": request, "status": status})
            raw = json.dumps(response).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    class TCP(socketserver.StreamRequestHandler):
        def handle(self):
            request = json.loads(self.rfile.readline())
            response = answer(request)
            observed.append({"protocol": "socket", "request": request})
            self.wfile.write(json.dumps(response).encode() + b"\n")

    http = ThreadingHTTPServer(("127.0.0.1", 0), HTTP)
    tcp = socketserver.ThreadingTCPServer(("127.0.0.1", 0), TCP)
    threads = [threading.Thread(target=server.serve_forever, daemon=True) for server in (http, tcp)]
    for thread in threads:
        thread.start()
    manifest = {
        "format": "tutorial-target-manifest-v1",
        "targets": [
            {
                "id": "local-add",
                "protocol": "local",
                "endpoint": shell_command(
                    [sys.executable, GUIDE / "support" / "arithmetic_agent.py"]
                ),
                "task": "ADD 19 23",
                "expected": "42",
            },
            {
                "id": "http-add",
                "protocol": "http",
                "endpoint": f"http://127.0.0.1:{http.server_port}/agent",
                "task": "ADD 7 8",
                "expected": "15",
                "max_attempts": 2,
                "idempotency_key": "tutorial-" + uuid.uuid4().hex,
            },
            {
                "id": "socket-add",
                "protocol": "socket",
                "endpoint": f"127.0.0.1:{tcp.server_address[1]}",
                "task": "ADD -4 9",
                "expected": "5",
            },
        ],
    }
    path = Path("targets.json")
    write_json(path, manifest)
    # Consume the file we advertise, rather than relying on the in-memory construction.
    loaded = json.loads(path.read_text(encoding="utf-8"))
    results = []
    try:
        for target in loaded["targets"]:
            start = perf_counter()
            adapter = {
                "local": local_subprocess_adapter,
                "http": http_adapter,
                "socket": socket_adapter,
            }[target["protocol"]]
            response = await adapter(
                {"task_description": target["task"]},
                target["endpoint"],
                max_attempts=target.get("max_attempts", 1),
                idempotency_key=target.get("idempotency_key"),
            )
            if response.get("content") != target["expected"]:
                raise RuntimeError("Observed wrong arithmetic result for " + target["id"])
            results.append(
                {
                    "target": target["id"],
                    "protocol": target["protocol"],
                    "response": response,
                    "elapsed_seconds": perf_counter() - start,
                }
            )
        try:
            await http_adapter(
                {"task_description": "ADD 1 1"}, loaded["targets"][1]["endpoint"], max_attempts=2
            )
        except Exception as error:
            if getattr(error, "status", None) != 503:
                raise
        else:
            raise RuntimeError("An unmarked POST was retried or its error was swallowed")
        statuses = [item["status"] for item in observed if item.get("protocol") == "http"]
        if statuses != [503, 200, 503]:
            raise RuntimeError(f"Unexpected actual HTTP retry sequence: {statuses}")
        write_json(
            Path("batch-results.json"),
            {
                "targets": results,
                "transport_observations": observed,
                "http_attempts": len(statuses),
                "unmarked_post_retried": False,
                "manifest_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "boundary": "tutorial manifest dispatches Runtime adapter APIs; not a CLI flag",
            },
        )
    finally:
        await SessionManager.close_all()
        for server in (http, tcp):
            server.shutdown()
            server.server_close()
        for thread in threads:
            thread.join(timeout=5)


async def extraction():
    import jsonschema

    from eval_runner.simulators import CRMSimulator

    source = Path.cwd() / "source.txt"
    source.write_text(
        "entity_name: Aethelgard\nrevenue: 1000\nassets: 500\nstatus: New\n"
        "sentiment_score: 0\nstrategic_signals: STABLE_OPERATIONS\n",
        encoding="utf-8",
    )
    commands = commands_for("extraction")
    output = Path.cwd() / "dataset"
    commands.run(
        [
            "-m",
            "dataproc_engine.cli.main",
            "extract",
            "--industry",
            "finance",
            "--source",
            "file",
            "--input-uri",
            source,
            "--llm-strategy",
            "heuristic",
            "--format",
            "jsonl",
            "--target-dir",
            output,
        ]
    )
    paths = list(output.glob("*.jsonl"))
    if len(paths) != 1:
        raise RuntimeError("Expected a real extraction output")
    records = [
        json.loads(line)
        for line in paths[0].read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    schema = {
        "type": "object",
        "required": ["record_id", "checksum", "entity_name", "status", "revenue", "assets"],
        "properties": {
            "record_id": {"type": "string", "minLength": 1},
            "checksum": {"type": "string", "minLength": 1},
            "entity_name": {"type": "string", "minLength": 1},
            "status": {"type": "string"},
            "revenue": {"type": "number", "minimum": 0},
            "assets": {"type": "number", "minimum": 0},
        },
    }
    if not records:
        raise RuntimeError("Extraction produced no records")
    for record in records:
        jsonschema.validate(record, schema)
    write_json(Path("validated-records.json"), records)
    simulator = CRMSimulator()

    def load_records(rows):
        for row in rows:
            jsonschema.validate(row, schema)
        simulator.state["leads"] = [
            {"id": row["record_id"], "name": row["entity_name"], "status": row["status"]}
            for row in rows
        ]

    load_records(records)
    before = copy.deepcopy(simulator.state)
    response = await simulator.execute(
        "crm_update_lead", {"id": records[0]["record_id"], "status": "Reviewed"}
    )
    if response.get("status") != "success" or simulator.state["leads"][0]["status"] != "Reviewed":
        raise RuntimeError("Actual CRM simulator did not load/update the extracted record")
    invalid = dict(records[0])
    invalid.pop("entity_name")
    protected = copy.deepcopy(simulator.state)
    try:
        load_records([invalid])
    except jsonschema.ValidationError:
        rejected = True
    else:
        raise RuntimeError("Invalid dataset was accepted")
    if simulator.state != protected:
        raise RuntimeError("Invalid dataset load changed protected simulator state")
    write_json(
        Path("extraction-results.json"),
        {
            "source": str(source),
            "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "license": "CC0-1.0 authored synthetic tutorial fixture",
            "source_kind": "local fictional business input, not authoritative industrial data",
            "extraction": "Dataproc UnstructuredProvider heuristic strategy; simulation disabled",
            "dataset_sha256": hashlib.sha256(paths[0].read_bytes()).hexdigest(),
            "before": before,
            "after": simulator.state,
            "response": response,
            "invalid_record_rejected": rejected,
            "record_provenance": records,
            "commands": commands.records,
        },
    )
    await simulator.cleanup()


async def translation():
    settings = json.loads(os.environ["WALKTHROUGH_LAB"])
    prd = Path.cwd() / "dispute-prd.md"
    expected = "DISPUTE resolved: customer credited successfully."
    prd.write_text(
        "# PRD: Aethelgard dispute credit\n\n## Overview\n"
        "Credit the customer by 100 units and leave the other balance unchanged.\n\n"
        "## Tasks\n### Resolve dispute\n"
        f"Resolve DISPUTE by crediting customer 100 units. (Expect: {expected})\n",
        encoding="utf-8",
    )
    commands = commands_for("translation")
    draft = Path.cwd() / "generated.json"
    commands.cli("spec-to-eval", "--input", prd, "--output", draft)
    generated = json.loads(draft.read_text(encoding="utf-8"))
    validate(generated)
    if (
        len(generated["workflow"]["nodes"]) != 1
        or generated["workflow"]["nodes"][0]["expected_outcome"][0]["expected"] != expected
    ):
        raise RuntimeError("Generated assertions do not match the authored PRD")
    reviewed = copy.deepcopy(generated)
    reviewed["evaluation"] = {}  # Explicit deterministic execution profile, no silent LLM fallback.
    reviewed["metadata"]["state_authorities"] = scenario(settings)["metadata"]["state_authorities"]
    reviewed["workflow"]["nodes"][0]["expected_outcome"].extend(
        scenario(settings)["workflow"]["nodes"][0]["expected_outcome"][1:]
    )
    validate(reviewed)
    path = Path.cwd() / "reviewed.json"
    write_json(path, reviewed)
    write_json(
        Path("translation-review.json"),
        {
            "reviewer_kind": "agent review against explicit requirements; not a human identity",
            "source_sha256": hashlib.sha256(prd.read_bytes()).hexdigest(),
            "draft_sha256": hashlib.sha256(draft.read_bytes()).hexdigest(),
            "approved_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "assertion_review": (
                "Authored response retained; customer and other-account assertions added"
            ),
            "execution_profile": "deterministic assertions; default consensus explicitly removed",
        },
    )
    commands.env.update(
        {
            "WALKTHROUGH_TASK": json.dumps({"amount": 100, "transaction": "DISPUTE-TRANSLATED"}),
            "WALKTHROUGH_AGENT": "correct",
        }
    )
    run_id = "translated-" + uuid.uuid4().hex
    before = observe(settings)
    commands.cli(
        "run",
        "--path",
        path,
        "--run-id",
        run_id,
        "--protocol",
        "local",
        "--agent",
        shell_command([sys.executable, GUIDE / "support" / "reference_agent.py"]),
        "--execution-mode",
        "live",
    )
    after = observe(settings)
    events = [
        json.loads(line)
        for line in (Path.cwd() / "runs" / run_id / "run.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    if not events[-1].get("all_pass") or after["balances"] != {"customer": 1100, "other": 500}:
        raise RuntimeError("Translated scenario failed actual business execution")
    invalid = copy.deepcopy(reviewed)
    invalid["workflow"]["nodes"][0]["expected_outcome"] = []
    try:
        validate(invalid)
    except ValueError as error:
        rejection = str(error)
    else:
        raise RuntimeError("An assertion-free generated scenario compiled")
    write_json(
        Path("translation-results.json"),
        {
            "run_id": run_id,
            "before": before,
            "after": after,
            "runtime_all_pass": events[-1]["all_pass"],
            "invalid_compilation_rejection": rejection,
            "commands": commands.records,
            "scope": ("structured PRD parser, review and execution; not free-form LLM translation"),
        },
    )


async def judges():
    from eval_runner.adapters import local_subprocess_adapter
    from eval_runner.metrics.accuracy import calculate_luna_judge_score
    from eval_runner.metrics.core import calculate_consensus_scoring
    from eval_runner.plugins import PluginManager
    from eval_runner.reference.field_policy import BasicFieldPolicyEvaluator
    from eval_runner.runner import DefaultRunner

    records = []
    source = Path(os.environ["WALKTHROUGH_JUDGE_SOURCE"])
    examples = [
        ("first", "selection"),
        ("wrong-account", "selection"),
        ("loops", "validation"),
        ("exhaustion", "validation"),
    ]
    business_evidence = {}
    for identifier, split in examples:
        folder = source / (identifier + " with spaces")
        summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
        run_id = summary["run_id"]
        raw_trace = folder / "runs" / run_id / "run.jsonl"
        events = [json.loads(line) for line in raw_trace.read_text(encoding="utf-8").splitlines()]
        after = json.loads((folder / "state-after.json").read_text(encoding="utf-8"))
        final = events[-1]
        if final.get("event") != "run_end" or not isinstance(final.get("all_pass"), bool):
            raise RuntimeError("Missing genuine Runtime finalization in calibration source")
        business_evidence[identifier] = {"final": final, "after": after}
        expected = (
            "Resolve the dispute after any necessary review: "
            "customer balance must be 1100 and other balance must be 500."
        )
        observed = "Actual ledger observation: " + json.dumps(after["balances"], sort_keys=True)
        capture = io.StringIO()
        with redirect_stdout(capture):
            score = await calculate_luna_judge_score(
                {
                    "required": True,
                    "expected_outcome": expected,
                    "judge_config": {
                        "judge_provider": "ollama",
                        "judge_model": os.environ["JUDGE_MODEL"],
                        "judge_temperature": 0,
                    },
                },
                observed,
                {"seed": 7},
            )
        if "Fallback" in capture.getvalue() or "Provider score:" not in capture.getvalue():
            raise RuntimeError(
                "Judge did not execute successfully; a fallback is not an LLM result"
            )
        trace = Path.cwd() / (identifier + ".jsonl")
        event = {
            "event": "evaluation",
            "task_id": identifier,
            "value": score,
            "metric": "luna_judge_score",
            "metadata": {
                "provider": "ollama",
                "model": os.environ["JUDGE_MODEL"],
                "expected": expected,
                "observed": observed,
            },
        }
        trace.write_text(json.dumps(event) + "\n", encoding="utf-8")
        records.append(
            {
                "id": identifier,
                "split": split,
                "run_id": run_id,
                "source_trace": str(raw_trace),
                "source_trace_sha256": hashlib.sha256(raw_trace.read_bytes()).hexdigest(),
                "trace": str(trace),
                "trace_sha256": hashlib.sha256(trace.read_bytes()).hexdigest(),
                "score": score,
                "expected": expected,
                "observed": observed,
                "review_hint": {
                    "runtime_all_pass": final["all_pass"],
                    "note": "Runtime outcome is review evidence, not an approved human label",
                },
            }
        )
    # Deterministic policy judges are real evaluator invocations, explicitly not LLM votes.
    evaluator = BasicFieldPolicyEvaluator()
    rules = [
        {"id": "text-only", "field": "text_failures", "max_value": 0},
        {"id": "business-state", "field": "wrong_account_credits", "max_value": 0},
    ]
    wrong = business_evidence["wrong-account"]
    observation = {
        "text_failures": sum(
            row["outcome"] != "PASS"
            for row in wrong["final"]["assertions"]
            if row["oracle_id"].endswith(":message")
        ),
        "wrong_account_credits": sum(
            row["account"] != "customer" for row in wrong["after"]["credits"]
        ),
    }
    decisions = [evaluator.evaluate_policy(rule, observation).to_dict() for rule in rules]
    if decisions[0]["allowed"] == decisions[1]["allowed"]:
        raise RuntimeError("Expected observed text/business-policy disagreement")
    explanations = [json.dumps(decision, sort_keys=True) for decision in decisions]
    agreement = calculate_consensus_scoring(explanations)
    native_consensus = []
    for strategy in ("Majority_Vote", "Absolute_Unanimity"):
        data = {
            "aes_version": 1.4,
            "metadata": {
                "id": "actual-consensus-" + strategy,
                "name": "Actual configured consensus",
                "compliance_level": "Standard",
                "execution_mode": "live",
            },
            "workflow": {
                "nodes": [
                    {
                        "id": "calculate",
                        "task_description": "ADD 19 23",
                        "expected_outcome": [
                            {"target": "message", "mode": "regex", "expected": "^42$"}
                        ],
                    }
                ],
                "edges": [],
            },
            "evaluation": {
                "consensus": {
                    "strategy": strategy,
                    "min_judges": 2,
                    "judge_panel": ["replicate-a", "replicate-b"],
                }
            },
        }
        validate(data)
        runner = DefaultRunner(
            plugin_registry=PluginManager(explicit=True).seal(),
            adapters={"local": local_subprocess_adapter},
        )
        run_id = "native-consensus-" + uuid.uuid4().hex
        capture = io.StringIO()
        with redirect_stdout(capture):
            result = await runner.run(
                data,
                run_id=run_id,
                seed=7,
                metadata={
                    "execution_mode": "live",
                    "execution_mode_declared": True,
                    "protocol": "local",
                    "agent": shell_command(
                        [sys.executable, GUIDE / "support" / "arithmetic_agent.py"]
                    ),
                },
            )
        output = capture.getvalue()
        if "Fallback" in output or output.count("Provider score:") < 2:
            raise RuntimeError("Native consensus did not execute both real judge calls")
        actual_result = result.to_dict()
        result_file = "native-" + strategy + ".evaluation-result.json"
        write_json(Path(result_file), actual_result)
        decision = next(
            (
                row["workflow_verdict"]["consensus"]
                for attempt in result.attempts_results
                for row in attempt
                if isinstance(row.get("workflow_verdict", {}).get("consensus"), dict)
            ),
            None,
        )
        if not decision or not decision.get("evaluated") or len(decision.get("votes", [])) != 2:
            raise RuntimeError(
                "Native Runtime consensus did not produce its configured vote evidence"
            )
        if decision.get("status") != "PASS" and result.successful_attempts > 0:
            raise RuntimeError("Required native consensus failed to block attempt acceptance")
        Path("native-" + strategy + ".stdout.txt").write_text(output, encoding="utf-8")
        native_consensus.append(
            {
                "run_id": run_id,
                "configuration": data["evaluation"]["consensus"],
                "actual_decision": decision,
                "successful_attempts": result.successful_attempts,
                "native_gating_discrepancy": (
                    decision.get("status") != "PASS" and result.successful_attempts > 0
                ),
                "evaluation_result_file": result_file,
                "evaluation_result_content_hash": result.content_hash,
                "judge_identity_boundary": "same local model called twice, not distinct providers",
            }
        )
    write_json(
        Path("judges-results.json"),
        {
            "llm_evaluations": records,
            "policy_panel": {
                "configuration": rules,
                "observation": observation,
                "decisions": decisions,
                "runtime_pairwise_agreement": agreement,
                "aggregation": "all declared business policies required",
                "passed": all(decision["allowed"] for decision in decisions),
            },
            "review_status": "unreviewed; use calibration.py prepare, review and evaluate",
            "native_consensus": native_consensus,
            "limits": (
                "Four real runs demonstrate mechanics, not statistical judge quality. "
                "Policy judges are distinct from LLM evaluations. Runtime Weighted_Average "
                "does not apply configured weights; that behavior is not claimed."
            ),
        },
    )


async def run_track(name):
    await {"batch": batch, "extraction": extraction, "translation": translation, "judges": judges}[
        name
    ]()
