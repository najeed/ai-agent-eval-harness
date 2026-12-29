"""
handlers/evaluation.py

Core execution logic for evaluation commands.
"""

import json
import logging
import os
import traceback
from pathlib import Path

from .. import config, utils
from ..run_lifecycle import RunSuspendedForApproval
from ..services.run_access import is_safe_run_id as _is_safe_run_id, resolve_cli_context

logger = logging.getLogger(__name__)


def __getattr__(name: str):
    """Lazy-load submodules on demand for fast CLI startup and mock compatibility."""
    if name in {
        "engine",
        "loader",
        "playground",
        "plugins",
        "quickstart",
        "trace_recorder",
        "trace_utils",
        "verifier",
    }:
        import importlib

        mod = importlib.import_module(f"eval_runner.{name}")
        globals()[name] = mod
        return mod
    raise AttributeError(f"module '{__name__}' has no attribute '{name}'")


def _ensure_path_safe(path: str | Path, description: str = "Path"):
    """
    Industrial Path-Traversal Protection.
    Ensures that a path is within the PROJECT_ROOT jail.
    """
    if not utils.is_path_safe(path, config.PROJECT_ROOT):
        print(f"❌ Security Error: {description} is outside the project jail: {path}")
        return False
    return True


def _validate_explicit_arguments(args, runner):
    if runner is None:
        return
    if getattr(args, "plugins", None):
        raise ValueError("Explicit composition requires declared plugin factories")
    for name in ("run_log_dir", "per_run_logs", "master_log"):
        if getattr(args, name, None) is not None:
            raise ValueError(f"Explicit composition owns storage; unsupported CLI override: {name}")


def prepare_agent_env(args, *, explicit=False) -> dict:
    """Sets environment variables for agents and returns agent metadata."""
    protocol = getattr(args, "protocol", "http")
    agent = getattr(args, "agent", None)
    agent_name = getattr(args, "agent_name", None)

    if protocol == "local":
        cmd = getattr(args, "agent_cmd", None)
        if cmd and isinstance(cmd, str):
            if not explicit:
                os.environ["AGENT_LOCAL_CMD"] = cmd
            agent = cmd
    elif protocol == "socket":
        addr = getattr(args, "agent_socket", None)
        if addr and isinstance(addr, str):
            if not explicit:
                os.environ["AGENT_SOCKET_ADDR"] = addr
            agent = addr

    return {
        "protocol": protocol,
        "agent": agent,
        "agent_name": agent_name,
    }


def load_plugins_from_args(args):
    """Authoritative plugin injection (v1.3.0 Standard)."""
    from eval_runner.runtime_services import resolve_plugin_registry

    registry = resolve_plugin_registry()
    plugin_list = getattr(args, "plugin", []) or []
    # Environment priority fallback
    env_plugins = os.getenv("AES_PLUGINS", "").split(",")
    for p in plugin_list + [ep for ep in env_plugins if ep.strip()]:
        if p.strip():
            try:
                registry.load(p.strip())
            except Exception as e:
                logging.getLogger(__name__).debug(
                    "Failure in load_plugins_from_args", exc_info=True
                )
                print(f"   [CLI] Warning: Failed to load plugin {p}: {e}")


def _prepare_cli_execution(args, *, runner) -> tuple[int | None, dict]:
    """Apply shared CLI environment overrides, seed, plugins, and agent metadata."""
    run_log_dir = getattr(args, "run_log_dir", None)
    if runner is None and run_log_dir and isinstance(run_log_dir, str):
        os.environ["RUN_LOG_DIR"] = run_log_dir

    per_run_logs = getattr(args, "per_run_logs", None)
    if runner is None and per_run_logs is not None:
        os.environ["RUN_LOG_PER_RUN"] = "true" if per_run_logs else "false"

    master_log = getattr(args, "master_log", None)
    if runner is None and master_log is not None:
        os.environ["RUN_LOG_MASTER"] = "true" if master_log else "false"

    seed = getattr(args, "seed", None)
    if runner is None and seed is not None and isinstance(seed, int | str):
        print(f"[CLI] Random seed: {seed}")

    base_seed = seed if isinstance(seed, int) else None

    if runner is None:
        load_plugins_from_args(args)

    agent_metadata = prepare_agent_env(args, explicit=runner is not None)
    return base_seed, agent_metadata


def _validated_attempts_and_mode(args) -> tuple[int, str | None, dict]:
    attempts = getattr(args, "attempts", 1)
    if not isinstance(attempts, int) or isinstance(attempts, bool):
        attempts = 1
    if attempts <= 0:
        raise ValueError("--attempts must be positive")
    try:
        args_dict = vars(args)
    except TypeError:
        args_dict = {}
    clean_args = {k: v for k, v in args_dict.items() if not callable(v)}
    execution_mode = getattr(args, "execution_mode", None)
    return attempts, execution_mode, clean_args


def _summarize_cli_execution_outcome(results: object) -> dict[str, str]:
    """Describe the backend result independently of certificate issuance."""
    from agentv_runtime.results import EvaluationResult

    execution_status = "COMPLETED"
    evaluation_outcome = "UNKNOWN"
    if isinstance(results, EvaluationResult):
        outcome = str(results.metadata.get("outcome") or "").upper()
        if outcome:
            evaluation_outcome = outcome
        elif results.total_attempts:
            evaluation_outcome = (
                "PASS" if results.successful_attempts == results.total_attempts else "FAIL"
            )
    elif isinstance(results, dict):
        execution_status = str(results.get("status") or "UNKNOWN").upper()
        if execution_status == "PAUSED_FOR_APPROVAL":
            evaluation_outcome = "PENDING"
    return {
        "execution_status": execution_status,
        "evaluation_outcome": evaluation_outcome,
        "certification_verdict": "UNCERTIFIED",
    }


async def handle_evaluate(args, *, runner=None):
    """Execution logic for the 'evaluate' command."""
    base_seed, agent_metadata = _prepare_cli_execution(args, runner=runner)

    try:
        _validate_explicit_arguments(args, runner)
        from eval_runner.runtime_services import resolve_plugin_registry

        from .. import loader

        plugin_registry = (
            runner.plugin_registry if runner is not None else resolve_plugin_registry()
        )

        path_input = args.path
        scenarios = loader.load_dataset(
            path_input, format_type=args.format if args.format != "jsonl" else None
        )

    except Exception:
        logging.getLogger(__name__).debug("Failure in handle_evaluate", exc_info=True)
        print("❌ Error loading dataset:")
        traceback.print_exc()
        return 1

    if not scenarios:
        print(f"❌ Error: No scenarios found at path: {args.path}")
        return 1

    limit = getattr(args, "limit", None)
    if isinstance(limit, int) and not isinstance(limit, bool):
        if limit <= 0:
            print("[CLI] --limit must be positive.")
            return 1
        scenarios = scenarios[:limit]

    output = getattr(args, "output", None)
    output_path = Path(output) if isinstance(output, str) and output else None
    if output_path is not None and not _ensure_path_safe(output_path, "Results output"):
        return 1

    print(f"[CLI] Running {len(scenarios)} scenarios...")

    try:
        batch_results = []
        for i, scenario in enumerate(scenarios):
            attempts, execution_mode, clean_args = _validated_attempts_and_mode(args)
            # One runner owns all attempts, deterministic seeds and Pass@K evidence.
            explicit_id = getattr(args, "run_id", None)
            run_id = explicit_id if isinstance(explicit_id, str) else None
            if run_id and len(scenarios) > 1:
                run_id = f"{run_id}-{i + 1:04d}"
            print(f"[{i + 1}/{len(scenarios)}] Evaluating {attempts} attempt(s)")
            from eval_runner.execution_service import submit_cli_evaluation

            results = await submit_cli_evaluation(
                scenario=scenario,
                run_id=run_id,
                attempts=attempts,
                base_seed=base_seed,
                execution_mode=execution_mode,
                clean_args=clean_args,
                plugin_provenance=plugin_registry.provenance_map,
                agent_metadata=agent_metadata,
                runner=runner,
                context=resolve_cli_context(args),
            )
            outcome_summary = _summarize_cli_execution_outcome(results)
            batch_results.append(
                {
                    "scenario_id": scenario.get("metadata", {}).get("id") or scenario.get("id"),
                    "run_id": getattr(results, "run_id", None) or run_id,
                    **outcome_summary,
                    "results": (results[0] if attempts == 1 and len(results) else list(results))
                    if hasattr(results, "attempts_results")
                    else results,
                }
            )
            print(
                f"   [CLI] execution_status={outcome_summary['execution_status']} "
                f"evaluation_outcome={outcome_summary['evaluation_outcome']} "
                f"certification_verdict={outcome_summary['certification_verdict']} "
                "(use 'agentv gate' for release gating)"
            )
        if output_path is not None:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(
                json.dumps({"results": batch_results}, indent=2, default=str), encoding="utf-8"
            )
        return 0
    except Exception:
        logging.getLogger(__name__).debug("Failure in handle_evaluate", exc_info=True)
        print("❌ Error during evaluation execution:")
        traceback.print_exc()
        return 1
    finally:
        if runner is None:
            try:
                from ..adapters.common import SessionManager as AdapterSessionManager

                await AdapterSessionManager.close_all()
            except Exception as e:
                logging.getLogger(__name__).debug("Failure in handle_evaluate", exc_info=True)
                print(f"   [CLI] Warning: Failed to close adapter sessions: {e}")


async def handle_run(args, *, runtime_metadata=None, runner=None):
    """Loads a single scenario and executes the evaluation."""
    base_seed, agent_metadata = _prepare_cli_execution(args, runner=runner)

    try:
        _validate_explicit_arguments(args, runner)
        from eval_runner.runtime_services import resolve_plugin_registry

        from .. import loader

        plugin_registry = (
            runner.plugin_registry if runner is not None else resolve_plugin_registry()
        )

        scenario_path = getattr(args, "scenario", None)
        if not isinstance(scenario_path, (str, Path)) or not str(scenario_path):
            raise ValueError("Scenario path or catalog ID is required")
        if "://" not in str(scenario_path) and not _ensure_path_safe(scenario_path, "Scenario"):
            return 1
        loaded = loader.load_scenario(scenario_path)
        scenarios = loaded if isinstance(loaded, list) else [loaded]

        output_path = getattr(args, "output", None)
        if isinstance(output_path, (str, Path)) and output_path:
            if not _ensure_path_safe(output_path, "Output"):
                return 1
        else:
            output_path = None
        reports = []
        context = resolve_cli_context(
            args, bound_context=(runtime_metadata or {}).get("runtime_context") if runner else None
        )
        for index, scenario in enumerate(scenarios, start=1):
            run_id = getattr(args, "run_id", None)
            if run_id and len(scenarios) > 1:
                run_id = f"{run_id}-{index:04d}"
            attempts, execution_mode, clean_args = _validated_attempts_and_mode(args)
            from eval_runner.execution_service import submit_cli_evaluation

            run_results = await submit_cli_evaluation(
                scenario=scenario,
                run_id=run_id,
                attempts=attempts,
                base_seed=base_seed,
                execution_mode=execution_mode,
                clean_args=clean_args,
                plugin_provenance=plugin_registry.provenance_map,
                agent_metadata=agent_metadata,
                runtime_metadata=runtime_metadata,
                runner=runner,
                context=context,
            )
            outcome_summary = _summarize_cli_execution_outcome(run_results)
            reports.append(
                {
                    "run_id": getattr(run_results, "run_id", None)
                    or (run_results.get("run_id") if isinstance(run_results, dict) else run_id),
                    "scenario_id": (scenario.get("metadata") or {}).get("id") or scenario.get("id"),
                    **outcome_summary,
                }
            )
            if outcome_summary["execution_status"] == "PAUSED_FOR_APPROVAL":
                print(
                    f"[HITL PAUSE] Run '{run_results['run_id']}' PAUSED_FOR_APPROVAL. "
                    f"Approval token: {run_results['approval_token']}"
                )
                continue
            scenario_name = scenario.get("title", scenario.get("id", "Unknown Scenario"))
            print(
                f"\n   [CLI] Evaluation complete for {scenario_name} "
                f"(execution_status={outcome_summary['execution_status']} "
                f"evaluation_outcome={outcome_summary['evaluation_outcome']} "
                f"certification_verdict={outcome_summary['certification_verdict']}; "
                "use 'agentv gate' for release gating)"
            )

        if output_path is not None:
            output_file = Path(output_path)
            output_file.parent.mkdir(parents=True, exist_ok=True)
            output_file.write_text(json.dumps({"results": reports}, indent=2), encoding="utf-8")
        return 0

    except RunSuspendedForApproval as susp:
        print(f"\n[HITL PAUSE] Run '{susp.run_id}' PAUSED_FOR_APPROVAL.")
        print(f"    Approval Token: {susp.approval_token}")
        print("    To resume execution, run:")
        print(
            f"    agentv hitl-resume --run-id {susp.run_id} "
            f"--approval-token {susp.approval_token} --decision APPROVED\n"
        )
        return 0
    except Exception:
        logging.getLogger(__name__).debug("Failure in handle_run", exc_info=True)
        print("❌ Error during evaluation:")
        traceback.print_exc()
        return 1
    finally:
        if runner is None:
            try:
                from ..adapters.common import SessionManager as AdapterSessionManager

                await AdapterSessionManager.close_all()
            except Exception as e:
                logging.getLogger(__name__).debug("Failure in handle_run", exc_info=True)
                print(f"   [CLI] Warning: Failed to close adapter sessions: {e}")


async def handle_record(args):
    """Handler for 'record' command."""
    try:
        # Lazy Import: Defer 'trace_recorder' until live recording is executed
        from .. import trace_recorder

        prepare_agent_env(args)
        from eval_runner.runtime_services import resolve_run_store

        await trace_recorder.record_interaction(args.agent, run_store=resolve_run_store())
        return 0
    except Exception as e:
        logging.getLogger(__name__).debug("Failure in handle_record", exc_info=True)
        print(f"❌ [ERROR] Recording FAILED: {e}")
        return 1


async def handle_playground(args):
    """Handler for 'playground' command."""
    try:
        # Lazy Import: Defer 'playground' until interactive REPL is started
        from .. import playground

        prepare_agent_env(args)
        await playground.run_playground(args.agent)
        return 0
    except Exception as e:
        logging.getLogger(__name__).debug("Failure in handle_playground", exc_info=True)
        print(f"❌ [ERROR] Playground FAILED: {e}")
        return 1


async def handle_replay(args):
    """
    Handler for 'replay' command.
    Reconstructs the interaction history from a run trace.
    """

    try:
        # Lazy Import: Defer 'trace_utils' until replay is requested
        from ..runtime_services import resolve_run_store

        run_id = args.run_id

        if not run_id:
            print("❌ Error: Run ID is mandatory for replay.")
            return 1

        # Replay is provider-native. There is no vault/master-log recovery
        # path: an owner that cannot return events cannot be replayed.
        events = resolve_run_store().get_events(run_id, offset=0, limit=10_000_000)
        if not events:
            print(
                f"❌ [ERROR] Replay trace not found for Run ID '{run_id}'. "
                "RunStorageProvider returned no events."
            )
            return 1

        print(f"\n[Replay] Reconstructing from Run ID: {run_id}")

        # Reconstruct and display events
        for event in events:
            ev_type = event.get("event", "unknown")
            if ev_type == "run_start":
                print(f"--- Run Started: {event.get('run_id')} ({event.get('scenario')}) ---")
            elif ev_type == "prompt":
                print(f"[{event.get('role', 'user').upper()}]: {event.get('content', '')}")
            elif ev_type == "agent_response":
                print(f"Agent: {event.get('content', '')}")
            elif ev_type == "run_end":
                print(f"--- Run Finished: {event.get('status')} ---")

        return 0
    except Exception as e:
        logging.getLogger(__name__).debug("Failure in handle_replay", exc_info=True)
        print(f"❌ [ERROR] Replay FAILED: {e}")
        return 1


async def handle_verify(args):
    """
    Handles the cryptographic integrity check of a run trace.
    Standard Pillar 1 of the industrial Trust Protocol.
    """

    try:
        # --- [SSOT] Mandatory Run ID Resolution ---
        run_id = args.run_id  # Verified mandatory by CLI parser

        if not _is_safe_run_id(run_id):
            print(f"      [CRITICAL] FAILED: Invalid or unsafe run_id '{run_id}' for verification.")
            return 1

        from eval_runner.services.run_access import inspect_provider_run

        result, _ = inspect_provider_run(run_id, context=resolve_cli_context(args))
        is_valid = result.get("is_valid") is True

        if is_valid:
            verdict = result.get("verification_status", "VERIFIED")
            print(f"      [OK] INTEGRITY_VALID ({verdict}): Trace integrity matches manifest.")
            print("      This integrity check does not authorize deployment; use 'agentv gate'.")
            return 0
        else:
            print("      [CRITICAL] FAILED: Trace integrity compromised!")
            return 1
    except LookupError:
        print(f"      [CRITICAL] FAILED: Provider-owned trace for {run_id} is unavailable.")
        return 1
    except Exception as e:
        logging.getLogger(__name__).debug("Failure in handle_verify", exc_info=True)
        print(f"❌ [ERROR] Verification FAILED: {e}")
        return 1


async def handle_verify_package(args):
    """
    Handler for 'verify-package' command.
    Independently verifies an .agentv-package.json verification package.
    """
    pkg_path = Path(args.package_path).resolve()
    if not _ensure_path_safe(pkg_path, "Package file"):
        return 1
    if not pkg_path.exists():
        print(f"❌ Error: Verification package file not found: {pkg_path}")
        return 1

    try:
        with open(pkg_path, encoding="utf-8") as f:
            pkg_data = json.load(f)

        raw_trace_bytes = None
        raw_trace_path = getattr(args, "raw_trace_path", None)
        if isinstance(raw_trace_path, (str, Path)):
            trace_path = Path(raw_trace_path).resolve()
            if not _ensure_path_safe(trace_path, "Trace file"):
                return 1
            if not trace_path.exists():
                print(f"❌ Error: Raw trace file not found: {trace_path}")
                return 1
            raw_trace_bytes = trace_path.read_bytes()

        pub_key_pem = getattr(args, "public_key_pem", None)
        if isinstance(pub_key_pem, (str, Path)):
            pub_p = Path(pub_key_pem)
            if pub_p.exists():
                pub_key_pem = pub_p.read_text(encoding="utf-8")
        else:
            pub_key_pem = None

        diagnostic = getattr(args, "diagnostic", False) is True
        require_sig = not diagnostic
        if not diagnostic and pub_key_pem is not None:
            print(
                "❌ Security Error: AuthoritativeVerificationRequiresTrustedProviderInputs: "
                "caller-supplied public keys are diagnostic-only."
            )
            return 1
        if not diagnostic and raw_trace_bytes is None:
            print(
                "❌ UNVERIFIED: TraceBytesMissing: authoritative package verification "
                "requires raw trace bytes (--trace)."
            )
            return 1
        execution_manifest = None
        manifest_path = getattr(args, "execution_manifest_path", None)
        if isinstance(manifest_path, (str, Path)):
            manifest_file = Path(manifest_path).resolve()
            if not _ensure_path_safe(manifest_file, "Execution manifest"):
                return 1
            execution_manifest = json.loads(manifest_file.read_text(encoding="utf-8"))

        scenario_data = None
        scen_path = getattr(args, "scenario_path", None)
        if isinstance(scen_path, (str, Path)):
            scen_p = Path(scen_path).resolve()
            if _ensure_path_safe(scen_p, "Scenario file") and scen_p.exists():
                with open(scen_p, encoding="utf-8") as sf:
                    scenario_data = json.load(sf)

        if isinstance(pkg_data, dict) and pkg_data.get("format") == "agentv_verification_package":
            if execution_manifest is None:
                pkg_manifest = pkg_data.get("manifest") or {}
                execution_manifest = (
                    pkg_manifest.get("execution_manifest")
                    if isinstance(pkg_manifest, dict) and "execution_manifest" in pkg_manifest
                    else pkg_manifest
                )
            if scenario_data is None:
                scenario_data = pkg_data.get("scenario")

        require_scen = (
            True
            if not diagnostic
            else (getattr(args, "require_scenario", False) is True or scenario_data is not None)
        )

        from .. import verifier

        res = verifier.VerificationAuthority.verify_package(
            pkg_data,
            canonical_manifest=execution_manifest,
            scenario_data=scenario_data,
            raw_trace_bytes=raw_trace_bytes,
            public_key_pem=pub_key_pem,
            require_signature=require_sig,
            require_scenario_binding=require_scen,
        )

        if res.get("verified") and res.get("status") not in ("ATTESTED_FAIL", "FAIL", "UNVERIFIED"):
            status_desc = res.get("status", "VERIFIED")
            print(f"[OK] {status_desc}: Verification package '{pkg_path.name}' is valid.")
            print(f"    - Package ID: {res.get('package_id')}")
            print(f"    - Scenario ID: {res.get('scenario_id')}")
            print(f"    - Package Hash: {res.get('package_hash')}")
            print(f"    - Status: {res.get('status')}")
            return 0
        else:
            status_desc = res.get("status", "FAILED")
            print(
                f"❌ {status_desc}: Verification package '{pkg_path.name}' "
                "verification failed or attested negative outcome."
            )
            for failure in res.get("failures", []):
                print(f"    - Failure: {failure}")
            return 1
    except Exception as e:
        logging.getLogger(__name__).debug("Failure in handle_verify_package", exc_info=True)
        print(f"❌ Error during package verification: {e}")
        return 1


async def handle_gate(args):
    """
    CI/CD Hard Gate: Verifies a certificate and optionally matches a commit hash.
    Exits with 1 on verification failure.
    """

    # [Autonomous Discovery] Standard mandatory Run ID
    run_id = args.run_id
    if not _is_safe_run_id(run_id):
        print("[GATE] FAILURE: Valid Run ID is mandatory for gating.")
        return 1

    try:
        from eval_runner.services.certification import evaluate_release_gate
        from eval_runner.services.run_access import inspect_provider_run

        result, manifest = inspect_provider_run(run_id, context=resolve_cli_context(args))
        passed, reason = evaluate_release_gate(
            result,
            manifest,
            expected_git_hash=getattr(args, "hash", None),
        )
        if not passed:
            print(f"[GATE] FAILURE: {reason}")
            return 1

        print(f"[GATE] SUCCESS: {reason} (run_id='{run_id}')")
        return 0

    except LookupError:
        print(f"[GATE] FAILURE: Manifest not found for run: {run_id}")
        return 1
    except Exception as e:
        logging.getLogger(__name__).debug("Failure in handle_gate", exc_info=True)
        print(f"[GATE] FAILURE: Unexpected failure during gating: {e}")
        return 1


async def handle_quickstart(args):
    """Handler for 'quickstart' command."""
    # Lazy Import: Defer 'quickstart' until 60-second demo is run
    from .. import quickstart

    await quickstart.run_quickstart()


async def handle_certify(args):
    """
    Handler for 'certify' command.
    Generates a Verification Certificate (VC) and sidecar manifest for a trace.
    """

    # [Autonomous Discovery] Mandatory Run ID
    run_id = args.run_id
    if not _is_safe_run_id(run_id):
        print(f"❌ Error: Invalid or unsafe run_id '{run_id}' for certification.")
        return 1

    try:
        from eval_runner.runtime_services import resolve_run_store, resolve_signing_backend

        from ..services.certification import (
            execute_industrial_certification,
            resolve_certification_identity,
        )

        identity_id = resolve_certification_identity(
            args.identity if hasattr(args, "identity") and args.identity else None,
            allow_override=not config.is_production(),
        )
        status = args.status if hasattr(args, "status") and args.status else None
        score = float(args.score) if hasattr(args, "score") and args.score is not None else None
        policy_ref = args.policy_ref if hasattr(args, "policy_ref") else None
        ttl_days = int(args.ttl) if hasattr(args, "ttl") and args.ttl is not None else None
        behavioral_fingerprint_id = getattr(args, "fingerprint", None)

        cert_res = execute_industrial_certification(
            run_id=args.run_id,
            identity_id=identity_id,
            status=status,
            signing_backend=resolve_signing_backend(),
            score=score,
            policy_ref=policy_ref,
            ttl=ttl_days,
            scenario_data=None,
            behavioral_fingerprint_id=behavioral_fingerprint_id,
            run_store=resolve_run_store(),
            context=resolve_cli_context(args),
        )

        print("✅ Success: Verification Certificate generated.")
        print(f"    - Run ID: {args.run_id}")
        print(f"    - SHA3-256: {cert_res.get('manifest', {}).get('trace_hash')}")
        print(f"    - Status: {cert_res.get('status')}")
        print("    - Manifest: published by the authoritative run provider")

        return 0

    except Exception as e:
        logging.getLogger(__name__).debug("Failure in handle_certify", exc_info=True)
        print(f"❌ Error during certification: {e}")
        return 1


async def handle_hitl_resume(args):
    """
    Resumes an evaluation run paused for Human-In-The-Loop approval.
    Resolves the durable ApprovalRequest in the ApprovalStore, and if approved,
    restores session execution from the durable checkpoint.
    """
    run_id = getattr(args, "run_id", None)
    approval_token = getattr(args, "approval_token", None)
    decision = getattr(args, "decision", "APPROVED") or "APPROVED"
    reason = getattr(args, "reason", None)
    store_override = getattr(args, "store", None)

    if not _is_safe_run_id(run_id):
        print("❌ Error: Valid Run ID is mandatory for hitl-resume.")
        return 1
    if not approval_token:
        print("❌ Error: Approval token is mandatory for hitl-resume.")
        return 1

    normalized_decision = decision.upper().strip()
    if normalized_decision not in ("APPROVED", "REJECTED"):
        print(f"❌ Error: Invalid decision '{decision}'. Must be 'APPROVED' or 'REJECTED'.")
        return 1

    try:
        from eval_runner.console.auth_manager import Permission, authenticate_cli_principal
        from eval_runner.execution_service import HitlResolutionError, resolve_and_resume_hitl

        from ..runtime_services import (
            resolve_approval_store,
            resolve_execution_backend,
            resolve_plugin_registry,
            resolve_run_store,
        )

        principal, scope = authenticate_cli_principal(Permission.HITL_RESOLVE)
        reviewer = principal["id"]
        outcome = resolve_and_resume_hitl(
            run_id=run_id,
            approval_token=approval_token,
            decision=normalized_decision,
            verified_principal=principal,
            reason=reason,
            approval_store=resolve_approval_store(store_type=store_override),
            run_store=resolve_run_store(),
            backend=resolve_execution_backend(),
            plugin_manager=resolve_plugin_registry(),
            scope=scope,
            context=dict(scope.tags) or None,
            allow_already_resolved=True,
            background=False,
        )
        if outcome.get("already_resolved"):
            print(
                f"⚠️  Notice: Approval request '{approval_token}' "
                f"was already resolved as '{outcome.get('status')}' "
                f"by '{outcome.get('decided_by')}'."
            )
        if outcome.get("status") == "REJECTED":
            if not outcome.get("already_resolved"):
                print(f"🛑 Approval REJECTED for run '{run_id}'.")
                print(f"    - Approval Token: {approval_token}")
                print(f"    - Reviewer: {reviewer}")
                if reason:
                    print(f"    - Reason: {reason}")
                print("   Execution terminated cleanly.")
            return 0

        print(f"✅ Approval APPROVED for run '{run_id}'.")
        print(f"    - Approval Token: {approval_token}")
        print(f"    - Reviewer: {reviewer}")
        print(f"   Resuming evaluation execution for run '{run_id}'...")

        terminal_status = outcome.get("status", "")
        if terminal_status in {"FAILED", "ABORTED", "CANCELLED"}:
            print(f"\n   [CLI] Resumed evaluation finished {terminal_status} for run '{run_id}'.")
            return 1

        print(f"\n   [CLI] Resumed evaluation completed for run '{run_id}'.")
        return 0

    except HitlResolutionError as e:
        print(f"❌ Error: {e.message}")
        return 1
    except Exception as e:
        logging.getLogger(__name__).debug("Failure in handle_hitl_resume", exc_info=True)
        print(f"❌ Error during hitl-resume: {e}")
        return 1
