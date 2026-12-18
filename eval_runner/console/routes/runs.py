import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Mapping
from io import BytesIO
from pathlib import Path
from typing import Any

from flask import Blueprint, Response, current_app, g, jsonify, request, send_file
from werkzeug.exceptions import HTTPException

from agentv_runtime.discovery import get_registered_extension, set_extension
from agentv_runtime.manifest import resolve_artifact_scope
from eval_runner.explainer import explain_events
from eval_runner.metrics import MetricRegistry

from ..auth_manager import (
    Permission,
    active_runtime_context,
    active_runtime_scope,
    require_permission,
    require_sse_permission,
)
from ..providers import get_run_store

logger = logging.getLogger(__name__)

run_bp = Blueprint("runs", __name__)

_report_action_provider: Any = None


def register_report_action_provider(provider: Any) -> None:
    """Register an optional governed report-action provider for Console run views."""
    global _report_action_provider
    set_extension("report_action_provider", provider)
    _report_action_provider = provider


def resolve_run_report_actions(
    run_id: str, context: dict[str, str] | None = None
) -> dict[str, Any]:
    """
    Resolve the active report download actions for a run
    (basic fallback if no provider is registered).
    """
    provider = _report_action_provider
    if provider is None:
        provider = get_registered_extension("report_action_provider")
    if callable(provider):
        try:
            try:
                resolved = provider(run_id, context)
            except TypeError:
                resolved = provider(run_id)
            if isinstance(resolved, dict) and (
                resolved.get("download_url") or resolved.get("href")
            ):
                if "download_url" not in resolved and "href" in resolved:
                    resolved["download_url"] = resolved["href"]
                return resolved
        except Exception as exc:
            logger.debug("Report action provider failed for %s: %s", run_id, exc, exc_info=True)
    default_href = f"/api/v1/runs/{run_id}/report.pdf"
    return {
        "mode": "basic",
        "label": "Download Basic Run Report (PDF)",
        "download_url": default_href,
        "href": default_href,
        "default_profile": "basic",
        "profiles": [
            {
                "id": "basic",
                "label": "Basic Compliance Report (PDF)",
                "description": "Human-readable summary derived from this run's evidence.",
                "href": default_href,
            }
        ],
    }


@run_bp.route("/v1/metrics", methods=["GET"])
@require_permission(Permission.SCENARIOS_READ)
def list_metrics():
    """Roadmap: List registered evaluation metrics."""
    return jsonify({"metrics": MetricRegistry.list_metrics()})


def _run_is_in_active_context(
    run_id: str,
    context: dict[str, str] | None = None,
    run_store: Any = None,
) -> bool:
    """Hide a run when the authoritative provider denies the active scope."""
    if run_store is None:
        run_store = _active_run_store()
    if context is None:
        context = active_runtime_context()
    if context is not None:
        return run_store.get_run(run_id, context=context) is not None
    run = run_store.get_run(run_id)
    if run is None:
        return False
    run_context = run.get("context") or (run.get("metadata") or {}).get("runtime_context")
    if isinstance(run_context, dict) and any(
        run_context.get(k) for k in ("org_id", "tenant_id", "workspace_id")
    ):
        return False
    return True


def _finalization_from_events(events: list[dict[str, Any]] | None) -> dict[str, Any]:
    """Return the signed finalization payload from its canonical trace carrier."""
    for event in reversed(events or []):
        event_name = event.get("event")
        event_data = event.get("data") if isinstance(event.get("data"), dict) else event
        if event_name == "evaluator_finalization" and isinstance(event_data, dict):
            return event_data
        if event_name in {"run_end", "end"}:
            finalization = event_data.get("finalization")
            if isinstance(finalization, dict):
                return finalization
            finalization = event.get("finalization")
            if isinstance(finalization, dict):
                return finalization
    return {}


def _summary_from_provider(run: dict, events: list[dict[str, Any]] | None = None) -> dict:
    """Build a console summary exclusively from provider-owned metadata."""
    manifest = run.get("manifest") or {}
    execution_manifest = manifest.get("execution_manifest") or {}
    if not isinstance(execution_manifest, dict):
        execution_manifest = {}
    runtime_config = execution_manifest.get("runtime_config") or {}
    if not isinstance(runtime_config, dict):
        runtime_config = {}
    agent_config = execution_manifest.get("agent_config") or {}
    if not isinstance(agent_config, dict):
        agent_config = {}
    compliance = manifest.get("compliance") or {}
    package = manifest.get("verification_package") or {}
    finalization = _finalization_from_events(events)
    oracle_results = package.get("executed_oracle_results") or []
    failed_oracles = [
        result
        for result in oracle_results
        if isinstance(result, dict)
        and (result.get("passed") is False or str(result.get("outcome", "")).upper() == "FAIL")
    ]
    failure_reasons = [
        f"Oracle failed: {result.get('oracle_id', 'unknown')}" for result in failed_oracles
    ]
    execution_mode = (
        run.get("execution_mode")
        or manifest.get("execution_mode")
        or runtime_config.get("execution_mode")
        or execution_manifest.get("metadata", {}).get("execution_mode")
    )
    provisional = bool(run.get("provisional") or manifest.get("provisional"))
    # The execution manifest is the authoritative source when an older run
    # record predates its display metadata.  Unknown/simulated modes remain
    # conservative and provisional.
    if str(execution_mode or "unknown").lower() not in {"live", "hybrid"}:
        provisional = True
    scenario = next(
        (
            value
            for value in (
                run.get("scenario"),
                run.get("scenario_id"),
                manifest.get("scenario_id"),
                execution_manifest.get("scenario_id"),
            )
            if value and str(value).strip().lower() != "unknown"
        ),
        "unknown",
    )
    status = str(run.get("status") or manifest.get("status") or "OPEN").upper()
    score = run.get("score")
    if score is None:
        score = manifest.get("score", compliance.get("score"))
    if score is None:
        score = finalization.get("score")
    return {
        **run,
        "scenario": scenario,
        "timestamp": run.get("created_at") or run.get("timestamp"),
        "status": status,
        "lifecycle": run.get("lifecycle") or status,
        "verification_status": run.get("verification_status", "UNKNOWN"),
        "trace_integrity": run.get("trace_integrity", "PROVIDER_MANAGED"),
        "has_certificate": bool(
            (
                manifest.get("verification_package")
                or manifest.get("vc_version")
                or manifest.get("certificate")
            )
            and not run.get("corrupted")
            and not manifest.get("corrupted")
        ),
        "identifier": (
            run.get("identifier")
            or run.get("agent_id")
            or agent_config.get("agent_id")
            or agent_config.get("agent_name")
        ),
        "execution_mode": execution_mode,
        "provisional": provisional,
        "score": score,
        "score_reason": run.get("score_reason")
        or (failure_reasons[0] if failure_reasons else None),
        "score_category": run.get("score_category")
        or ("ORACLE_DEFECT" if failed_oracles else None),
        "failure_reasons": run.get("failure_reasons") or failure_reasons,
        "failed_oracles": run.get("failed_oracles") or failed_oracles,
        "target": (
            run.get("target")
            or agent_config.get("configured_model_id")
            or agent_config.get("model")
            or agent_config.get("agent_name")
            or agent_config.get("agent_id")
        ),
        "model": (
            run.get("model") or agent_config.get("configured_model_id") or agent_config.get("model")
        ),
        "agent": (
            run.get("agent") or agent_config.get("agent_name") or agent_config.get("agent_id")
        ),
    }


@run_bp.route("/v1/explain/<run_id>", methods=["GET"])
@require_permission(Permission.RUNS_READ)
def explain_run(run_id):
    """Roadmap: Forensic RCA as a service."""
    if not _run_is_in_active_context(run_id):
        return jsonify({"error": "Not found"}), 404
    events = _active_run_store().get_events(
        run_id, offset=0, limit=10_000_000, context=active_runtime_context()
    )
    if not events:
        return jsonify({"error": "Trace not found"}), 404

    try:
        analysis = explain_events(events)

        return jsonify(
            {
                "run_id": run_id,
                "status": "explained",
                "analysis": analysis,
                "sourced_from_master": False,
            }
        )
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as e:
        logger.debug("explain_run failed", extra={"operation": "explain_run"}, exc_info=True)
        return jsonify({"error": str(e)}), 500


def _active_run_store():
    """Return the provider injected by the console app factory."""
    return get_run_store()


@run_bp.route("/runs", methods=["GET"])
@require_permission(Permission.RUNS_READ)
def list_runs():
    """Returns a list of recent run traces (Consolidated).

    Every row carries a server-authoritative ``verification_status``
    computed by comparing the certificate/manifest trace_hash against the
    CURRENT trace bytes (SHA3-256). Presence of a certificate alone is never
    treated as proof; unverifiable runs report UNKNOWN.
    """
    query = request.args.get("q", "")
    store = _active_run_store()
    context = active_runtime_context()
    runs = store.search_runs(query=query, limit=200, context=context)
    enriched = []
    from eval_runner.services.run_summary import RunSummaryService

    for run in runs[:200]:
        rid = run.get("run_id") or ""
        if not _run_is_in_active_context(rid, context=context, run_store=store):
            continue
        try:
            manifest = store.get_manifest(rid, context=context) or run.get("manifest") or {}
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
            logger.debug("list_runs failed", extra={"operation": "list_runs"}, exc_info=True)
            manifest = run.get("manifest") or {}
        summary = _summary_from_provider({**run, "manifest": manifest})
        if summary["has_certificate"]:
            summary["verification_status"] = RunSummaryService.get_authoritative_verdict(
                rid,
                run_store=store,
                context=context,
            )
        enriched.append(summary)
    return jsonify({"runs": enriched})


@run_bp.route("/v1/runs/stream-list", methods=["GET"])
@require_sse_permission(Permission.RUNS_READ)
def stream_runs_list():
    """Streams the run list incrementally in chunks every 1 second (SSE)."""
    request_context = active_runtime_context()
    store = _active_run_store()

    def generate():
        runs = store.list_runs(limit=200, context=request_context)
        from eval_runner.services.run_summary import RunSummaryService

        chunk_size = 10  # Yield 10 runs at a time
        for i in range(0, len(runs), chunk_size):
            chunk = runs[i : i + chunk_size]
            resolved_chunk = []
            for run in chunk:
                run_id = run["run_id"]
                if request_context is not None and not _run_is_in_active_context(
                    run_id, request_context, run_store=store
                ):
                    continue
                manifest = (
                    store.get_manifest(run_id, context=request_context) or run.get("manifest") or {}
                )
                summary = _summary_from_provider({**run, "manifest": manifest})
                if summary["has_certificate"]:
                    summary["verification_status"] = RunSummaryService.get_authoritative_verdict(
                        run_id,
                        run_store=store,
                        context=request_context,
                    )
                resolved_chunk.append(
                    {
                        "run_id": run_id,
                        "scenario": summary.get("scenario", run.get("scenario")),
                        "timestamp": summary.get("timestamp", run.get("timestamp")),
                        "start_time": summary.get("timestamp", run.get("timestamp")),
                        "identifier": summary.get("identifier")
                        or run.get("identifier")
                        or summary.get("timestamp"),
                        "status": summary["status"],
                        "lifecycle": summary["lifecycle"],
                        "verification_status": summary["verification_status"],
                        "trace_integrity": summary["trace_integrity"],
                        "execution_mode": summary["execution_mode"],
                        "provisional": summary["provisional"],
                        "duration_seconds": summary.get("duration_seconds"),
                        "score": summary.get("score"),
                    }
                )
            yield f"data: {json.dumps(resolved_chunk)}\n\n"
            time.sleep(1.0)

    return Response(generate(), mimetype="text/event-stream")


@run_bp.route("/v1/runs/<path:run_id>/report.pdf", methods=["GET"])
@require_permission(Permission.RUNS_READ)
def download_run_report_pdf(run_id: str):
    store = _active_run_store()
    context = active_runtime_context()
    if not _run_is_in_active_context(run_id, context=context, run_store=store):
        return jsonify({"error": "Not found"}), 404
    """Generate a human-readable PDF report from provider-owned run data."""
    run = store.get_run(run_id, context=context)
    if run is None:
        return jsonify({"error": "Run not found"}), 404
    manifest_data = store.get_manifest(run_id, context=context) or run.get("manifest") or {}
    summary = _summary_from_provider({**run, "manifest": manifest_data})

    from eval_runner.console.pdf_service import generate_run_pdf
    from eval_runner.verifier import TraceVerifier

    execution_manifest: dict[str, Any] = {}
    candidate = manifest_data.get("execution_manifest")
    if isinstance(candidate, dict):
        execution_manifest = candidate

    verif_res = TraceVerifier.verify_run(run_id, run_store=store, context=context)
    verif_status = str(verif_res.get("verification_status") or "").upper()
    is_passed = verif_status == "VERIFIED" and bool(verif_res.get("verified"))

    events = store.get_events(run_id, offset=0, limit=10_000, context=context) or []
    analysis = {}
    if events and not is_passed:
        try:
            analysis = explain_events(events)
        except Exception as e:
            logger.debug("Failed explaining events for run report %s: %s", run_id, e, exc_info=True)

    report_data = {
        **summary,
        "run_id": run_id,
        "scenario": (
            execution_manifest.get("scenario_id")
            or summary.get("scenario")
            or summary.get("scenario_id")
            or run_id
        ),
        "passed": is_passed,
        "has_certificate": bool(verif_res.get("has_certificate", summary.get("has_certificate"))),
        "is_certified": is_passed,
        "verification_status": verif_status,
        "cryptographically_valid": bool(verif_res.get("cryptographically_valid")),
        "file_integrity_valid": bool(verif_res.get("file_integrity_valid")),
        "certificate_valid": bool(verif_res.get("certificate_valid")),
        "is_authoritative": verif_res.get("certificate_authoritative") is True,
        "claim_scope": verif_res.get("claim_scope"),
        "evidence_reference": (
            (manifest_data.get("verification_package") or {}).get("evidence_root_hash")
            if verif_res.get("certificate_authoritative") is True
            else None
        ),
        "algorithm": verif_res.get("algorithm") or summary.get("algorithm"),
        "analysis": analysis,
        "events": events,
        **resolve_artifact_scope(manifest_data),
    }

    # The report is a derived presentation artifact.  It must never be written
    # into an evidence vault, particularly after the certification seal.
    with tempfile.TemporaryDirectory(prefix="agentv-run-report-") as temp_dir:
        report_path = Path(temp_dir) / "report.pdf"
        if not generate_run_pdf(report_data, report_path) or not report_path.exists():
            logger.error("Could not generate PDF report for run %s", run_id)
            return jsonify({"error": "PDF report generation failed"}), 503

        report_bytes = report_path.read_bytes()

    if not report_bytes.startswith(b"%PDF-"):
        logger.error("PDF generator produced a non-PDF artifact for run %s", run_id)
        return jsonify({"error": "No PDF rendering engine is available"}), 503

    return send_file(
        BytesIO(report_bytes),
        mimetype="application/pdf",
        as_attachment=True,
        download_name=f"{run_id}-compliance-report.pdf",
    )


@run_bp.route("/v1/runs/<path:run_id>/report-actions", methods=["GET"])
@require_permission(Permission.RUNS_READ)
def get_run_report_actions(run_id: str):
    """Return the active report download action(s) and available profiles for a run."""
    context = active_runtime_context()
    store = _active_run_store()
    if (
        context is not None
        and store.get_run(run_id, context=None) is not None
        and not _run_is_in_active_context(run_id, context=context, run_store=store)
    ):
        return jsonify({"error": "Not found"}), 404
    return jsonify(resolve_run_report_actions(run_id, context=context))


def _assess_run_certification_readiness(
    run: dict[str, Any],
    manifest: dict[str, Any],
    events: list[dict[str, Any]],
    raw_status: str,
    terminal: bool,
    evidence_nodes: int,
) -> tuple[str, list[str]]:
    """
    Evaluates server-derived certification readiness.
    Returns (eligibility, blocking_reasons) where eligibility is one of:
    - 'eligible': all criteria for certification are satisfied
    - 'ineligible': run is ineligible, accompanied by concrete blocking reasons
    - 'pending': run execution is in-progress
    """
    from agentv_runtime.execution_truth import execution_truth_eligible

    blocking_reasons: list[str] = []

    # 1. Active / in-progress run lifecycle
    if raw_status in {"OPEN", "RUNNING"} and not terminal:
        return "pending", ["Run execution is currently active and has not terminated."]

    # 2. Already certified
    if bool(
        manifest.get("verification_package")
        or manifest.get("vc_version")
        or manifest.get("certificate")
    ):
        blocking_reasons.append("Run already has an issued verification certificate.")

    # 3. Events present
    if not events:
        blocking_reasons.append("No trace events recorded for this run.")

    # 4. Evidence graph nodes
    if evidence_nodes <= 0:
        blocking_reasons.append("Evidence graph contains 0 nodes.")

    # 5. Execution mode truth requirement
    mode = (
        manifest.get("execution_mode")
        or run.get("execution_mode")
        or (run.get("metadata") or {}).get("execution_mode")
        or (run.get("context") or {}).get("execution_mode")
    )
    provisional = manifest.get("provisional")
    if provisional is None:
        provisional = run.get("provisional")
    if provisional is None:
        provisional = (run.get("metadata") or {}).get("provisional")

    if not mode or provisional is None:
        for ev in events:
            ev_data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
            if not mode:
                mode = ev.get("execution_mode") or ev_data.get("execution_mode")
            if provisional is None:
                provisional = ev.get("provisional") or ev_data.get("provisional")
            if mode and provisional is not None:
                break

    clean_mode = str(mode or "unknown").strip().lower()
    is_provisional = (
        bool(provisional) if provisional is not None else (clean_mode in {"simulated", "unknown"})
    )
    if not execution_truth_eligible(clean_mode, is_provisional):
        blocking_reasons.append(
            f"Execution mode '{clean_mode}' (provisional={is_provisional}) "
            "is not eligible for authoritative certification."
        )

    # 6. Simulated tool execution events
    has_simulated = False
    for ev in events:
        ev_name = ev.get("event")
        ev_data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        if ev.get("has_simulated_tools") is True or ev_data.get("has_simulated_tools") is True:
            has_simulated = True
            break
        if ev_name in {"tool_call", "tool_result"}:
            prov = ev.get("provenance") or ev_data.get("provenance")
            if prov in {"simulated", "mock", "synthetic"}:
                has_simulated = True
                break
    if has_simulated:
        blocking_reasons.append("Trace contains simulated tool execution events.")

    # 7. Evaluator Finalization Record
    has_finalization = False
    finalization_outcome = None
    for ev in reversed(events):
        ev_name = ev.get("event")
        ev_data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        fin_payload = (
            ev.get("finalization")
            or ev_data.get("finalization")
            or (ev_data if (isinstance(ev_data, dict) and "outcome" in ev_data) else None)
            or (ev if "outcome" in ev else None)
            or (ev_data if ev_name == "evaluator_finalization" else None)
            or (ev if ev_name == "evaluator_finalization" else None)
        )
        if isinstance(fin_payload, dict) and (
            ev_name in {"evaluator_finalization", "run_end", "end"} or "outcome" in fin_payload
        ):
            has_finalization = True
            finalization_outcome = str(
                fin_payload.get("outcome") or fin_payload.get("status") or ""
            ).lower()
            break
    if not has_finalization:
        blocking_reasons.append("Missing authoritative evaluator finalization record.")
    elif finalization_outcome not in {"pass", "passed", "certified", "certified_pass"}:
        blocking_reasons.append(
            f"Finalization outcome '{finalization_outcome}' is not an authoritative pass."
        )

    # 8. Cryptographic Integrity / Tamper Checks (P1-01)
    if run.get("trace_integrity") in {"CORRUPTED", "TAMPERED", "INVALID"}:
        blocking_reasons.append(
            "Trace integrity verification failed (tampered or corrupted trace)."
        )
    if run.get("verification_status") in {"FAILED_VERIFICATION", "INVALID"}:
        blocking_reasons.append("Run evidence failed cryptographic verification.")
    if manifest.get("corrupted") is True or run.get("corrupted") is True:
        blocking_reasons.append("Run manifest or trace is corrupted.")

    if blocking_reasons:
        return "ineligible", blocking_reasons
    return "eligible", []


@run_bp.route("/v1/runs/<path:run_id>", methods=["GET"])
@require_permission(Permission.RUNS_READ)
def get_run_status(run_id):
    """Industrial Polling Primitive."""
    context = active_runtime_context()
    store = _active_run_store()
    if context is not None and not _run_is_in_active_context(
        run_id, context=context, run_store=store
    ):
        return jsonify({"error": "Not found"}), 404
    run = store.get_run(run_id, context=context)
    if run is not None:
        events = store.get_events(run_id, offset=0, limit=10_000_000, context=context)
        manifest = store.get_manifest(run_id, context=context) or run.get("manifest") or {}
        summary = _summary_from_provider({**run, "manifest": manifest}, events=events)
        # Detail inspection is an explicit verification read.  Use the
        # provider-native verifier instead of treating a stored certificate as
        # proof; list views remain conservative until inspected.
        from eval_runner.services.run_summary import RunSummaryService

        summary["verification_status"] = RunSummaryService.get_authoritative_verdict(
            run_id, run_store=store, context=context
        )
        event_count = len(events)
        terminal_events = {
            "run_end",
            "session_decision",
            "evaluation_result",
            "verification_certificate_issued",
            "trace_sealed",
        }
        terminal = any(event.get("event") in terminal_events for event in events)
        raw_status = str(run.get("status") or manifest.get("status") or "OPEN").upper()
        # A provisional index is only an accepted-work authorization record.
        # Once it has neither provider events nor a live in-process writer,
        # reporting its launch-time RUNNING value is false.  Match the stream
        # contract's terminal ``trace_unavailable`` determination instead.
        mtime_val = None
        try:
            mtime_val = float(run.get("updated_at") or run.get("created_at") or 0)
        except (ValueError, TypeError):
            mtime_val = None
        if (
            bool(run.get("provisional"))
            and not events
            and not is_run_alive(run_id)
            and raw_status in {"OPEN", "RUNNING"}
        ):
            status = "STALLED"
        elif (
            not terminal
            and mtime_val
            and (time.time() - mtime_val > 300)
            and not is_run_alive(run_id)
        ):
            status = "STALLED"
        elif terminal and raw_status in {"OPEN", "RUNNING"}:
            status = "COMPLETED"
        elif raw_status == "OPEN" and events:
            status = "RUNNING"
        else:
            status = raw_status
        scenario = manifest.get("scenario_data") or run.get("scenario_data")
        evidence_nodes = 0
        try:
            from agentv_runtime.evidence_graph import build_evidence_graph_from_events

            ev_graph = build_evidence_graph_from_events(events)
            evidence_nodes = ev_graph.get("total_nodes", 0)
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
            logger.debug(
                "get_run_status failed", extra={"operation": "get_run_status"}, exc_info=True
            )
            evidence_nodes = 0
        eligibility, blocking_reasons = _assess_run_certification_readiness(
            run=run,
            manifest=manifest,
            events=events,
            raw_status=raw_status,
            terminal=terminal,
            evidence_nodes=evidence_nodes,
        )
        return jsonify(
            {
                "run_id": run_id,
                "status": status,
                "size": event_count,
                "evidence_nodes": evidence_nodes,
                "certification_eligibility": eligibility,
                "certification_blocking_reasons": blocking_reasons,
                "can_certify": eligibility == "eligible",
                "mtime": run.get("updated_at") or run.get("created_at"),
                "has_certificate": bool(
                    (
                        manifest.get("verification_package")
                        or manifest.get("vc_version")
                        or manifest.get("certificate")
                    )
                    and not run.get("corrupted")
                    and not manifest.get("corrupted")
                ),
                "sourced_from_master": False,
                "scenario": scenario,
                "execution_mode": summary.get("execution_mode") or manifest.get("execution_mode"),
                "provisional": bool(summary.get("provisional", manifest.get("provisional", False))),
                "verification_status": summary.get("verification_status", "PROVIDER_MANAGED"),
                "verdict": summary.get("verification_status", "PROVIDER_MANAGED"),
                "target": summary.get("target") or run.get("target"),
                "model": summary.get("model") or run.get("model"),
                "agent": summary.get("agent") or run.get("agent"),
                "duration_seconds": summary.get("duration_seconds"),
                "score": (
                    summary["score"]
                    if summary.get("score") is not None
                    else (manifest.get("compliance") or {}).get("score")
                ),
                "score_reason": summary.get("score_reason"),
                "report_actions": resolve_run_report_actions(run_id, context=context),
                "score_category": summary.get("score_category"),
                "failure_reasons": summary.get("failure_reasons", []),
                "failed_oracles": summary.get("failed_oracles", []),
                "timestamp": summary.get("timestamp") or run.get("created_at"),
                "start_time": summary.get("timestamp") or run.get("created_at"),
                "identifier": summary.get("identifier") or run.get("run_id"),
            }
        )

    return jsonify({"error": "Run not found"}), 404


@run_bp.route("/v1/runs/<path:run_id>/cancel", methods=["POST"])
@require_permission(Permission.RUNS_WRITE)
def cancel_run(run_id):
    store = _active_run_store()
    context = active_runtime_context()
    if not _run_is_in_active_context(run_id, context=context, run_store=store):
        return jsonify({"error": "Not found"}), 404
    """Cancels an active execution run via ExecutionBackend."""
    from eval_runner.runtime_services import resolve_execution_backend

    data = request.json or {}
    reason = data.get("reason", "Cancelled via Console API")
    backend = resolve_execution_backend()
    success = backend.cancel(run_id, reason=reason)
    if not success:
        return (
            jsonify(
                {
                    "error": f"Run '{run_id}' is not active or could not be cancelled",
                    "run_id": run_id,
                }
            ),
            404,
        )
    return jsonify({"status": "ABORTED", "run_id": run_id, "reason": reason})


@run_bp.route("/v1/runs/<path:run_id>/resume", methods=["POST"])
@require_permission(Permission.HITL_RESOLVE)
def resume_run(run_id):
    """Resumes a paused or checkpointed evaluation run via ExecutionBackend."""
    store = _active_run_store()
    context = active_runtime_context()
    if not _run_is_in_active_context(run_id, context=context, run_store=store):
        return jsonify({"error": "Not found"}), 404

    if "agentv_resume_dispatcher" in current_app.extensions:
        try:
            dispatcher = current_app.extensions["agentv_resume_dispatcher"]
            if not callable(dispatcher):
                raise ValueError("Invalid resume dispatcher")
            data = request.get_json()
            if not isinstance(data, dict):
                return jsonify({"error": "A decision JSON object is required"}), 400
            result = dispatcher(run_id=run_id, context=dict(context), data=data)
            response = current_app.make_response(result)
            payload = response.get_json(silent=True)
            if not isinstance(payload, dict) or response.status_code not in {
                200,
                202,
                400,
                401,
                403,
                404,
                409,
                422,
                503,
            }:
                raise ValueError("Invalid resume dispatcher response")
            if response.status_code in {200, 202} and (
                not isinstance(payload.get("operation_id"), str)
                or not payload["operation_id"]
                or not isinstance(payload.get("state"), str)
                or not payload["state"]
            ):
                raise ValueError("Resume dispatcher omitted its durable receipt")
            return response
        except HTTPException:
            raise
        except Exception:
            logger.error("Application resume dispatch failed", exc_info=True)
            return jsonify({"error": "Application resume dispatch unavailable"}), 503

    from eval_runner.runtime_services import resolve_approval_store, resolve_execution_backend
    from eval_runner.session_components.approval_manager import SessionApprovalManager

    data = request.json or {}
    resumption_token = data.get("resumption_token") or data.get("approval_token")
    decision = (data.get("decision") or "APPROVED").upper()
    reason = data.get("reason")

    principal = getattr(g, "verified_principal", None)
    if principal is not None:
        reviewer = (
            principal.get("name")
            or principal.get("id")
            or principal.get("principal_id")
            or "authenticated_user"
        )
        roles = principal.get("roles") or []
        if isinstance(roles, str):
            roles = [roles]
        reviewer_roles = set(roles)
        if "role" in principal:
            reviewer_roles.add(str(principal["role"]))
    elif os.getenv("AGENTV_TEST_AUTH_BYPASS") == "1":
        reviewer = data.get("reviewer") or "test_reviewer"
        reviewer_role = data.get("reviewer_role")
        reviewer_roles = {reviewer_role} if reviewer_role else {"admin", "reviewer"}
    else:
        return jsonify(
            {"error": "Unauthorized: An authenticated principal is required to resolve approvals"}
        ), 401

    if decision not in {"APPROVED", "REJECTED"}:
        return jsonify({"error": "decision must be APPROVED or REJECTED"}), 400
    if not resumption_token:
        return jsonify({"error": "A durable approval token is required to resume a run"}), 400

    store = resolve_approval_store()
    req = store.get_request(resumption_token)
    if not req:
        return jsonify({"error": "Approval token was not found"}), 404
    if req.run_id != run_id:
        return jsonify({"error": "Approval token is not bound to this run"}), 409
    if req.status != "PENDING":
        return jsonify({"error": "Approval token has already been resolved"}), 409
    if req.required_role and req.required_role not in reviewer_roles:
        err_msg = (
            f"Reviewer role does not satisfy the approval requirement "
            f"(required: {req.required_role})"
        )
        return jsonify({"error": err_msg}), 403

    try:
        # Keep all durable approval resolutions on the runtime's generic
        # approval boundary.  This ensures the same interceptor checks apply
        # to Console, CLI, and in-session resumption paths.
        from agentv_runtime.scope import ScopeToken
        from eval_runner.runtime_services import resolve_plugin_registry

        run_context = active_runtime_context()
        run_store = _active_run_store()
        scope = active_runtime_scope() or (
            ScopeToken.from_tags(run_context) if run_context else None
        )
        SessionApprovalManager(
            run_id=run_id,
            approval_store=store,
            plugin_manager=resolve_plugin_registry(),
            scope=scope,
            run_store=run_store,
        ).resolve_durable_request(
            approval_token=resumption_token,
            decision=decision,
            decided_by=reviewer,
            decision_reason=reason,
        )
    except PermissionError as exc:
        return jsonify({"error": str(exc)}), 403
    except (KeyError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 409
    if decision == "REJECTED":
        return jsonify(
            {
                "status": "REJECTED",
                "run_id": run_id,
                "approval_token": resumption_token,
                "reason": reason or "Rejected via review gate",
            }
        )

    backend = resolve_execution_backend()
    try:
        resumed = backend.resume(
            run_id,
            resumption_token=resumption_token,
            background=True,
            run_store=run_store,
            context=run_context,
        )
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as exc:
        logger.debug("resume_run failed", extra={"operation": "resume_run"}, exc_info=True)
        msg = str(exc).lower()
        if "unavailable" in msg or "missing" in msg or "not found" in msg or "checkpoint" in msg:
            resumed = None
        else:
            raise
    if resumed is None:
        return (
            jsonify(
                {
                    "error": f"No checkpoint found to resume run '{run_id}'",
                    "run_id": run_id,
                }
            ),
            404,
        )
    return jsonify({"status": "RUNNING", "run_id": run_id, "result": resumed})


def _sanitize_certificate_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    """Sanitize sensitive credentials (headers, tokens, keys) from returned certificate manifest."""
    from eval_runner.sanitizer import sanitize_credentials

    sanitized = json.loads(json.dumps(manifest))
    return sanitize_credentials(sanitized)


PUBLIC_CERTIFICATE_FIELDS = frozenset(
    {
        "run_id",
        "vc_version",
        "status",
        "verification_status",
        "terminal_verdict",
        "certificate_authoritative",
        "is_authoritative",
        "evidence_valid",
        "certificate_valid",
        "cryptographically_valid",
        "file_integrity_valid",
        "evaluation_passed",
        "claim_scope",
        "outcome",
        "issued_at",
        "expires_at",
        "compliance_level",
        "execution_mode",
        "provisional",
        "evidence_root_hash",
        "scenario_hash",
        "manifest_hash",
        "signature",
        "identity",
        "signer_identity",
        "public_key",
        "digest",
        "algorithm",
        "provenance_chain",
    }
)


def project_public_certificate(manifest: dict[str, Any]) -> dict[str, Any]:
    """Extract public certificate projection without exposing private scenario data or evidence."""
    sanitized = _sanitize_certificate_manifest(manifest)
    return {k: v for k, v in sanitized.items() if k in PUBLIC_CERTIFICATE_FIELDS}


def _verified_certificate_payload(
    run_id: str,
    manifest: dict[str, Any],
    store: Any,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    sanitized = _sanitize_certificate_manifest(manifest)
    from eval_runner.verifier import TraceVerifier

    try:
        verif = TraceVerifier.verify_run(run_id, run_store=store, context=context)
    except (ValueError, TypeError, KeyError, AttributeError, OSError, RuntimeError) as exc:
        logger.debug(
            "TraceVerifier.verify_run failed during certificate fetch: %s",
            exc,
            exc_info=True,
        )
        verif = None

    if verif is not None:

        def _get_val(obj, key, default=None):
            if isinstance(obj, Mapping):
                return obj.get(key, default)
            return getattr(obj, key, default)

        evidence_valid = bool(_get_val(verif, "is_valid", False))
        file_integrity_valid = bool(_get_val(verif, "file_integrity_valid", False))
        cryptographically_valid = bool(_get_val(verif, "cryptographically_valid", False))
        certificate_valid = bool(_get_val(verif, "certificate_valid", False))
        eval_passed = bool(_get_val(verif, "evaluation_passed", False))
        is_auth = bool(
            _get_val(verif, "certificate_authoritative", _get_val(verif, "is_authoritative", False))
        )
        raw_status = (
            _get_val(verif, "verification_status")
            or _get_val(verif, "verdict")
            or _get_val(verif, "status")
        )
        status_str = (
            getattr(raw_status, "value", str(raw_status))
            if raw_status is not None
            else "UNVERIFIED"
        )
        term_verdict = str(_get_val(verif, "terminal_verdict") or status_str).upper()
        raw_claim_scope = _get_val(verif, "claim_scope")
        claim_scope = (
            dict(raw_claim_scope)
            if isinstance(raw_claim_scope, Mapping)
            else (raw_claim_scope if isinstance(raw_claim_scope, str) else {})
        )

        sanitized["evidence_valid"] = evidence_valid
        sanitized["file_integrity_valid"] = file_integrity_valid
        sanitized["cryptographically_valid"] = cryptographically_valid
        sanitized["certificate_valid"] = certificate_valid
        sanitized["evaluation_passed"] = eval_passed
        sanitized["certificate_authoritative"] = is_auth
        sanitized["is_authoritative"] = is_auth
        sanitized["claim_scope"] = claim_scope
        sanitized["terminal_verdict"] = term_verdict

        if is_auth and (term_verdict == "ATTESTED_FAIL" or status_str == "ATTESTED_FAIL"):
            sanitized["verification_status"] = "ATTESTED_FAIL"
            sanitized["status"] = "ATTESTED_FAIL"
        elif (
            is_auth
            and certificate_valid
            and (
                term_verdict in ("CERTIFIED_PASS", "VERIFIED")
                or status_str in ("CERTIFIED_PASS", "VERIFIED")
            )
        ):
            sanitized["verification_status"] = (
                "CERTIFIED_PASS" if term_verdict == "CERTIFIED_PASS" else "VERIFIED"
            )
            sanitized["status"] = sanitized["verification_status"]
        else:
            sanitized["verification_status"] = "UNVERIFIED"
            if "status" in sanitized:
                sanitized["status"] = "UNVERIFIED"
    else:
        sanitized["evidence_valid"] = False
        sanitized["file_integrity_valid"] = False
        sanitized["cryptographically_valid"] = False
        sanitized["certificate_valid"] = False
        sanitized["evaluation_passed"] = False
        sanitized["certificate_authoritative"] = False
        sanitized["is_authoritative"] = False
        sanitized["claim_scope"] = {}
        sanitized["terminal_verdict"] = "UNVERIFIED"
        sanitized["verification_status"] = "UNVERIFIED"
        if "status" in sanitized:
            sanitized["status"] = "UNVERIFIED"
    return sanitized


@run_bp.route("/v1/certificates/<run_id>", methods=["GET"])
@require_permission(Permission.RUNS_READ)
def get_verification_certificate(run_id):
    store = _active_run_store()
    context = active_runtime_context()
    if not _run_is_in_active_context(run_id, context=context, run_store=store):
        return jsonify({"error": "Not found"}), 404
    run = store.get_run(run_id, context=context)
    if run is None:
        return jsonify({"error": "Certificate not found"}), 404
    if run.get("corrupted"):
        return jsonify({"error": "Corrupt manifest found"}), 500
    try:
        manifest = store.get_manifest(run_id, context=context)
    except ValueError as e:
        if "corrupt" in str(e).lower():
            return jsonify({"error": "Corrupt manifest found"}), 500
        raise
    if not manifest:
        return jsonify({"error": "Certificate not found"}), 404
    return jsonify(_verified_certificate_payload(run_id, manifest, store, context=context))


@run_bp.route("/v1/certificates/<run_id>/public", methods=["GET"])
def get_public_certificate(run_id):
    """Public certificate projection returning cryptographic proof without private evidence."""
    store = _active_run_store()
    run = store.get_run(run_id)
    if run is None:
        return jsonify({"error": "Certificate not found"}), 404
    if run.get("corrupted"):
        return jsonify({"error": "Corrupt manifest found"}), 500
    try:
        manifest = store.get_manifest(run_id)
    except ValueError as e:
        if "corrupt" in str(e).lower():
            return jsonify({"error": "Corrupt manifest found"}), 500
        raise
    if not manifest:
        return jsonify({"error": "Certificate not found"}), 404

    # Secure by default (P1-04): Certificates are private unless explicitly marked public
    # or the deployment explicitly enables global public certificate publication.
    is_private = (
        manifest.get("is_private") is True or (run.get("metadata") or {}).get("is_private") is True
    )
    is_explicitly_public = (
        manifest.get("is_public") is True
        or manifest.get("published") is True
        or (run.get("metadata") or {}).get("is_public") is True
    )
    global_public_enabled = os.getenv("AGENTV_ENABLE_PUBLIC_CERTIFICATES", "false").lower() in (
        "1",
        "true",
    )

    if is_private or not (is_explicitly_public or global_public_enabled):
        return (
            jsonify(
                {
                    "error": "Certificate is private; publication is not enabled",
                    "is_public": False,
                }
            ),
            403,
        )

    verified_payload = _verified_certificate_payload(run_id, manifest, store, context=None)
    return jsonify(project_public_certificate(verified_payload))


def is_run_alive(run_id: str) -> bool:
    """Helper to detect if the runner is active in the process space."""
    return any(t.name == f"eval-{run_id}" for t in threading.enumerate())


TERMINAL_TRACE_EVENTS = {
    "run_end",
    "run_completed",
    "trace_sealed",
    "verification_certificate_issued",
    "certification_failed",
}


@run_bp.route("/v1/runs/<path:run_id>/stream", methods=["GET"])
@require_sse_permission(Permission.RUNS_READ)
def stream_run_logs(run_id):
    """SSE streaming endpoint for live run traces with Last-Event-ID replay support."""
    req_context = active_runtime_context()
    provider = _active_run_store()
    if req_context is not None and not _run_is_in_active_context(
        run_id, req_context, run_store=provider
    ):
        return jsonify({"error": "Not found"}), 404
    run_record = provider.get_run(run_id, context=req_context)
    last_id_str = (
        request.headers.get("Last-Event-ID")
        or request.args.get("last_event_id")
        or request.args.get("since")
    )
    try:
        last_event_id = int(last_id_str) if last_id_str is not None else 0
    except (ValueError, TypeError):
        last_event_id = 0

    def provider_events():
        next_offset = last_event_id
        for _ in range(300):  # Five-minute bounded connection; clients may reconnect.
            emitted = False
            for index, event in enumerate(
                provider.stream_events(run_id, from_seq=next_offset, context=req_context),
                start=next_offset + 1,
            ):
                # SSE replay cursors are transport positions, never forensic
                # ``_seq`` values.  A trace may legitimately have non-contiguous
                # evidence sequence numbers; using those as Last-Event-ID
                # silently skips replay frames and fabricates client-side gaps.
                event_id = index
                next_offset = event_id
                emitted = True
                yield f"id: {event_id}\ndata: {json.dumps(event)}\n\n"
                if event.get("event") in TERMINAL_TRACE_EVENTS:
                    return
            record = provider.get_run(run_id, context=req_context) or {}
            if str(record.get("status", "")).upper() == "PAUSED_FOR_APPROVAL":
                # HITL suspension is a durable, non-terminal lifecycle state.
                # It is nevertheless terminal for this *live execution stream*:
                # no worker remains to write events until a reviewer resumes it.
                # Emit an explicit control frame so EventSource does not treat
                # the normal close as a transient transport failure and retry.
                yield ('data: {"event":"paused_for_approval","status":"PAUSED_FOR_APPROVAL"}\n\n')
                return
            terminal_states = {
                "SEALED",
                "FAILED",
                "CANCELLED",
                "COMPLETED",
                "PASSED",
                "PASS",
                "FAIL",
            }
            if str(record.get("status", "")).upper() in terminal_states:
                return
            if not emitted and not is_run_alive(run_id):
                return
            if not emitted:
                yield ": heartbeat\n\n"
            time.sleep(1.0)

    if run_record is not None:
        return Response(
            provider_events(),
            mimetype="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    def stream_not_found():
        payload = json.dumps(
            {
                "event": "not_found",
                "message": "Execution log file not found. Waiting for trace data.",
            }
        )
        yield f"data: {payload}\n\n"

    return Response(stream_not_found(), mimetype="text/event-stream")


@run_bp.route("/v1/runs/<path:run_id>/verify", methods=["GET", "POST"])
@require_permission(Permission.RUNS_READ)
def verify_run(run_id):
    """Server-Authoritative Cryptographic Verification Endpoint."""
    store = _active_run_store()
    context = active_runtime_context()
    if not _run_is_in_active_context(run_id, context=context, run_store=store):
        return jsonify({"error": "Not found"}), 404
    from eval_runner.verifier import TraceVerifier

    manifest = store.get_manifest(run_id, context=context)
    trace_bytes = store.get_trace_bytes(run_id, context=context)
    if not manifest or trace_bytes is None:
        return jsonify({"verification_status": "NOT_FOUND"}), 404
    result = TraceVerifier.verify_run(run_id, run_store=store, context=context)
    verified = result["is_valid"]
    verification_status = result["verification_status"]
    provenance = manifest.get("provenance_chain") or manifest.get("signatures") or []
    if not isinstance(provenance, list):
        provenance = []
    signer = provenance[-1] if provenance and isinstance(provenance[-1], dict) else {}
    has_certificate = bool(
        manifest.get("vc_version")
        or manifest.get("verification_package")
        or manifest.get("certificate")
        or provenance
    )
    return jsonify(
        {
            **result,
            "verification_status": verification_status,
            "verdict": verification_status,
            "provisional": verification_status == "VERIFIED_PROVISIONAL",
            # [P1-4] Preserve the verifier's independently computed dimensions.
            # Never overwrite cryptographically_valid with is_valid.
            "is_valid": verified,
            "cryptographically_valid": result.get("cryptographically_valid", verified),
            "file_integrity_valid": result.get("file_integrity_valid", verified),
            "certificate_valid": bool(result.get("certificate_valid", False)),
            "certificate_authoritative": result.get("certificate_authoritative", False),
            "has_certificate": has_certificate,
            "algorithm": signer.get("algorithm") or result.get("algorithm"),
            "signer_identity": signer.get("identity")
            or signer.get("key_id")
            or result.get("signer_identity"),
            **(
                {
                    "failure_reason": result.get("failure_reason")
                    or "Trace or certificate verification failed."
                }
                if not verified
                else {}
            ),
        }
    )
