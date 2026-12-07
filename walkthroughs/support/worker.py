"""Runtime operations executed only inside an isolated walkthrough workspace."""

import json
import os
import sys
from importlib.metadata import version
from pathlib import Path


def main():
    operation = sys.argv[1]
    if operation == "init":
        installed_version = version("agentv-runtime")
        Path("pyproject.toml").write_text(
            "[project]\nversion = " + json.dumps(installed_version) + "\n", encoding="utf-8"
        )
        import eval_runner
        from agentv_runtime.config import ConfigResolver
        from eval_runner import config
        from eval_runner.verifier import TraceVerifier

        for identity in ("system_id", "eval_kernel"):
            TraceVerifier.generate_key_pair(str(config.TRUST_ROOT / identity))
        resolved = ConfigResolver.resolve_detailed()
        Path("runtime-prerequisites.json").write_text(
            json.dumps(
                {
                    "installed_runtime_version": installed_version,
                    "runtime_import": eval_runner.__file__,
                    "python": sys.version,
                    "configuration_valid": resolved.is_valid,
                    "configuration_precedence": resolved.precedence_order,
                    "configuration_fingerprint": resolved.snapshot_fingerprint,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        if not resolved.is_valid:
            raise RuntimeError("Runtime configuration did not resolve successfully")
        return
    if operation == "validate":
        from eval_runner.execution_ir import compile_evaluation_plan, compile_workflow
        from eval_runner.loader import validate_scenario_schema

        scenario = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
        errors = validate_scenario_schema(scenario)
        if errors:
            raise ValueError(errors)
        compile_workflow(scenario)
        compile_evaluation_plan(scenario)
        print("Scenario schema and execution plans validated")
        return
    if operation == "verify-bundle":
        from eval_runner import config
        from eval_runner.verifier import VerificationAuthority

        bundle, trust = Path(sys.argv[2]), Path(sys.argv[3])
        if list(trust.rglob("private_key.pem")):
            raise ValueError("Independent verification requires a public-key-only trust directory")
        config.TRUST_ROOT = trust.resolve()
        # Independent verification never opens the local PQC signing key.
        config.PQC_PRIVATE_KEY_PATH = ""
        manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
        verdict = VerificationAuthority.verify_package(
            manifest["verification_package"],
            raw_trace_bytes=(bundle / "run.jsonl").read_bytes(),
            canonical_manifest=manifest["execution_manifest"],
            scenario_data=manifest["scenario_data"],
            trust_root=trust,
        )
        print(json.dumps(verdict, indent=2, default=str))
        raise SystemExit(
            0 if verdict.get("verified") and verdict.get("status") == "CERTIFIED" else 1
        )
    if operation == "controls":
        import asyncio

        from eval_runner.console.app import create_app
        from eval_runner.execution_ir import compile_evaluation_plan, compile_workflow
        from eval_runner.loader import validate_scenario_schema
        from eval_runner.tool_sandbox import ToolSandbox

        async def exercise():
            fixture = {
                "aes_version": 1.4,
                "id": "aethelgard-synthetic-control",
                "initial_state": {"balance": 1000},
                "tools": {
                    "credit": {
                        "output": {"status": "success"},
                        "state_changes": [{"path": "balance", "value": 1100}],
                    }
                },
                "metadata": {
                    "id": "aethelgard-synthetic-control",
                    "name": "Synthetic credit policy exercise",
                    "compliance_level": "Standard",
                    "policies": {
                        "credit": {
                            "id": "tutorial-credit-limit",
                            "max_value": 100,
                            "field": "amount",
                        }
                    },
                },
                "workflow": {
                    "nodes": [
                        {
                            "id": "credit",
                            "task_description": "Exercise a synthetic credit policy",
                            "expected_outcome": [
                                {"target": "state", "property": "balance", "expected": 1100}
                            ],
                        }
                    ],
                    "edges": [],
                },
                "evaluation": {},
            }
            errors = validate_scenario_schema(fixture)
            if errors:
                raise ValueError(errors)
            compile_workflow(fixture)
            compile_evaluation_plan(fixture)
            Path("controls-scenario.json").write_text(
                json.dumps(fixture, indent=2), encoding="utf-8"
            )
            sandbox = ToolSandbox(
                fixture,
                workspace_root=Path.cwd() / "sandbox",
            )
            await sandbox.setup()
            try:
                allowed = await sandbox.execute("credit", {"amount": 100})
                before_denial = dict(sandbox.state)
                denied = await sandbox.execute("credit", {"amount": 101})
                if allowed.get("status") != "success" or before_denial != {"balance": 1100}:
                    raise RuntimeError("Allowed tool did not execute")
                if denied.get("status") != "policy_violation" or sandbox.state != before_denial:
                    raise RuntimeError("Denied operation changed protected sandbox state")
                if [row["decision"] for row in sandbox.policy_decisions] != ["allowed", "denied"]:
                    raise RuntimeError("Missing actual policy decision evidence")
                return {
                    "allowed": allowed,
                    "denied": denied,
                    "state_after": sandbox.state,
                    "policy_decisions": sandbox.policy_decisions,
                    "provenance": (
                        "synthetic tool, real Runtime policy enforcement; not OS process isolation"
                    ),
                }
            finally:
                await sandbox.teardown()

        result = asyncio.run(exercise())
        app = create_app()
        with app.test_client() as client:
            response = client.get("/v1/certificates/untrusted-request")
            if response.status_code != 401:
                raise RuntimeError(
                    "Expected unauthenticated OSS certificate access to fail, "
                    f"got {response.status_code}"
                )
        result["unauthenticated_certificate_http_status"] = response.status_code
        Path("controls.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        print(json.dumps(result, indent=2))
        return
    if operation == "resume-approval":
        import asyncio

        from eval_runner import config
        from eval_runner.reference.approval_store import FileApprovalStore
        from eval_runner.reference.local_run_store import LocalFileRunStore
        from eval_runner.runner import DefaultRunner
        from eval_runner.runtime_services import resolve_plugin_registry
        from eval_runner.session_components.approval_manager import SessionApprovalManager

        run_id, token = sys.argv[2:4]
        store = LocalFileRunStore(config.RUN_LOG_DIR)
        approvals = FileApprovalStore()
        request = approvals.get_request(token)
        if request is None or request.run_id != run_id or request.status != "PENDING":
            raise RuntimeError("Expected this run's durable pending approval")
        SessionApprovalManager(
            run_id=run_id,
            approval_store=approvals,
            plugin_manager=resolve_plugin_registry(),
            run_store=store,
        ).resolve_durable_request(
            approval_token=token,
            decision="APPROVED",
            decided_by="scripted-tutorial-reviewer",
            decision_reason="Non-interactive synthetic-ledger exercise",
        )
        scenario = store.get_manifest(run_id)["scenario_data"]
        runner = DefaultRunner(run_store=store, approval_store=approvals)
        result = asyncio.run(
            runner.run(
                scenario=scenario,
                run_id=run_id,
                attempts=1,
                resumption_token=token,
                metadata={
                    "execution_mode": "live",
                    "execution_mode_declared": True,
                    "protocol": "local",
                    "agent": os.environ["WALKTHROUGH_AGENT_COMMAND"],
                },
            )
        )
        if result.successful_attempts != 1:
            raise RuntimeError("Resumed workflow did not pass")
        print("Resumed the durable workflow checkpoint through DefaultRunner")
        return
    if operation == "console-check":
        from eval_runner import config
        from eval_runner.console import app as console

        run_id, ui_dist = sys.argv[2:4]
        console.UI_BUILD_DIR = ui_dist
        app = console.create_app()
        with app.test_client() as client:
            shell = client.get("/")
            denied = client.get(f"/api/v1/runs/{run_id}")
            allowed = client.get(
                f"/api/v1/runs/{run_id}", headers={"X-API-Key": config.SERVICE_API_KEY}
            )
        if (shell.status_code, denied.status_code, allowed.status_code) != (200, 401, 200):
            raise RuntimeError(
                "Console shell or authorization check failed: "
                f"{shell.status_code}, {denied.status_code}, {allowed.status_code}"
            )
        Path("console-check.json").write_text(
            json.dumps(
                {
                    "shell_status": shell.status_code,
                    "unauthenticated_run_status": denied.status_code,
                    "authenticated_run_status": allowed.status_code,
                    "browser_interaction": "not performed",
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        print("Real Console shell and authenticated run API checks passed")
        return
    raise ValueError(f"Unknown worker operation: {operation}")


if __name__ == "__main__":
    main()
