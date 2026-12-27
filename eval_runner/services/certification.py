"""Provider-native certification transaction.

Certification consumes only evidence returned by the execution owner's
``RunStorageProvider``.  It intentionally has no run-directory, trace-path,
temporary-vault, or resolver fallback API.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from typing import Any

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm

from agentv_runtime.execution_truth import execution_truth_eligible
from agentv_runtime.finalization import EvaluatorFinalizationRecord
from eval_runner import config
from eval_runner.certification_lock import PerRunCertificationLock
from eval_runner.certification_truth import (
    capture_receipt_failures,
    certification_claim_scope,
    state_claim_failures,
)
from eval_runner.verifier import TraceVerifier

logger = logging.getLogger(__name__)


class CertificationService:
    """Issue an immutable certificate from scoped, provider-owned evidence."""

    @staticmethod
    def parse_trace_bytes(trace_bytes: bytes, run_id: str) -> list[dict[str, Any]]:
        """Validate the exact signed serialization without recreating it."""
        try:
            lines = bytes(trace_bytes).decode("utf-8").splitlines()
        except UnicodeDecodeError as exc:
            raise ValueError("MalformedProviderTraceBytes") from exc
        events: list[dict[str, Any]] = []
        for number, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"MalformedTraceRecord:{number}") from exc
            if not isinstance(event, dict):
                raise ValueError(f"InvalidTraceRecord:{number}: expected object")
            data = event.get("data") if isinstance(event.get("data"), dict) else {}
            event_run_id = event.get("run_id") or data.get("run_id")
            if event_run_id and str(event_run_id) != run_id:
                raise ValueError(f"ForeignTraceRecord:{number}: run_id mismatch")
            events.append(event)
        if not events:
            raise ValueError("IncompleteProviderStream: no trace events")
        return events

    @staticmethod
    def _execution_truth(events: list[dict[str, Any]]) -> tuple[str, bool]:
        starts = [event for event in events if event.get("event") in {"run_start", "start"}]
        if not starts:
            raise ValueError("IncompleteProviderStream: missing run_start event")
        mode = "unknown"
        eligible = True
        for start in starts:
            data = start.get("data") if isinstance(start.get("data"), dict) else {}
            contexts = [start, data, start.get("metadata"), data.get("metadata")]
            contexts = [context for context in contexts if isinstance(context, Mapping)]
            modes = [
                context["execution_mode"] for context in contexts if "execution_mode" in context
            ]
            provisional = any(
                context.get("provisional", False) is not False for context in contexts
            )
            mode = str(modes[0]).lower() if modes else "unknown"
            eligible = (
                eligible
                and bool(modes)
                and all(execution_truth_eligible(value, provisional) for value in modes)
            )

        # Inspect trace events for simulated tool execution provenance
        for ev in events:
            ev_name = ev.get("event")
            ev_data = ev.get("data") if isinstance(ev.get("data"), Mapping) else ev
            if ev_data.get("has_simulated_tools") is True or ev.get("has_simulated_tools") is True:
                eligible = False
                mode = "simulated"
                break
            if ev_name in {"tool_call", "tool_result"}:
                prov = ev_data.get("provenance") or ev.get("provenance")
                if prov in {"simulated", "mock", "synthetic"}:
                    eligible = False
                    mode = "simulated"
                    break
        return mode, not eligible

    @staticmethod
    def _finalization(events: list[dict[str, Any]], run_id: str) -> EvaluatorFinalizationRecord:
        carriers = [
            event
            for event in events
            if event.get("event") == "evaluator_finalization"
            or event.get("event") in {"run_end", "end"}
            and isinstance(
                event.get("finalization")
                or (event.get("data") if isinstance(event.get("data"), dict) else {}).get(
                    "finalization"
                ),
                Mapping,
            )
        ]
        if len(carriers) > 1:
            raise ValueError(
                "DuplicateEvaluatorFinalization: exactly one authoritative finalization is required"
            )
        for event in reversed(events):
            event_name = event.get("event")
            event_data = event.get("data") if isinstance(event.get("data"), dict) else event
            payload: Any | None = None
            if event_name == "evaluator_finalization":
                if isinstance(event.get("data"), Mapping):
                    payload = event["data"]
                elif isinstance(event, Mapping):
                    payload = {
                        k: v
                        for k, v in event.items()
                        if k not in {"event", "_seq", "_ts", "timestamp"}
                    }
                else:
                    payload = event_data
            elif event_name in {"run_end", "end"}:
                if isinstance(event_data.get("finalization"), Mapping):
                    payload = event_data["finalization"]
                elif isinstance(event.get("finalization"), Mapping):
                    payload = event["finalization"]
            if not isinstance(payload, Mapping):
                continue
            evaluator_id = payload.get("evaluator_identity")
            if evaluator_id:
                pub = None
                try:
                    from eval_runner.identity import IdentityService

                    pub = IdentityService.get_public_key(evaluator_id, auto_provision=False)
                except (
                    ValueError,
                    TypeError,
                    KeyError,
                    AttributeError,
                    OSError,
                    RuntimeError,
                    InvalidSignature,
                    UnsupportedAlgorithm,
                ):
                    logger.debug(
                        "_finalization failed",
                        extra={"operation": "_finalization", "run_id": run_id},
                        exc_info=True,
                    )
                    pub = None
                if pub is None:
                    continue
            try:
                finalization = EvaluatorFinalizationRecord.from_dict(
                    payload, require_authoritative=True, trust_root=config.TRUST_ROOT
                )
            except (
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                OSError,
                RuntimeError,
                InvalidSignature,
                UnsupportedAlgorithm,
            ) as e:
                logger.debug(
                    "_finalization failed",
                    extra={"operation": "_finalization", "run_id": run_id},
                    exc_info=True,
                )
                if isinstance(e, ValueError) and "FinalizationRunIdMismatch" in str(e):
                    raise
                continue
            if finalization.run_id != run_id:
                raise ValueError("FinalizationRunIdMismatch")
            return finalization
        raise ValueError(
            "inconclusive outcome: missing mandatory authoritative EvaluatorFinalizationRecord"
        )

    @staticmethod
    def read_run_truth_level(
        run_id: str,
        *,
        run_store: Any | None = None,
        context: Mapping[str, Any] | None = None,
    ) -> tuple[str | None, bool]:
        """Read execution truth from the owning provider's exact trace bytes."""
        if not run_id or not isinstance(run_id, str) or any(x in run_id for x in ("..", "/", "\\")):
            return None, False
        if run_store is None:
            return None, False
        try:
            run = run_store.get_run(run_id, context=context)
            trace_bytes = run_store.get_trace_bytes(run_id, context=context)
        except (
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            OSError,
            RuntimeError,
            InvalidSignature,
            UnsupportedAlgorithm,
        ):
            logger.debug(
                "read_run_truth_level failed",
                extra={"operation": "read_run_truth_level", "run_id": run_id},
                exc_info=True,
            )
            return None, False
        if run is None:
            return None, False
        if trace_bytes is None:
            return "unknown", True
        try:
            events = CertificationService.parse_trace_bytes(bytes(trace_bytes), run_id)
        except ValueError:
            logger.debug(
                "read_run_truth_level failed",
                extra={"operation": "read_run_truth_level", "run_id": run_id},
                exc_info=True,
            )
            return "unknown", True

        try:
            return CertificationService._execution_truth(events)
        except ValueError:
            logger.debug("Execution truth is missing from provider events", exc_info=True)
            return "unknown", True

    @staticmethod
    def extract_computed_run_outcome(
        *, events: list[dict[str, Any]] | None = None
    ) -> tuple[str, float]:
        """Extract the computed outcome from provider-returned events."""

        events = events or []

        finalization_events: list[dict[str, Any]] = []
        terminal_events: list[dict[str, Any]] = []
        has_post_finalization_events = False

        for idx, ev in enumerate(events):
            ev_name = ev.get("event")
            data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
            has_fin = ev_name == "evaluator_finalization" or (
                ev_name in {"run_end", "end"}
                and (
                    isinstance(data.get("finalization"), Mapping)
                    or isinstance(ev.get("finalization"), Mapping)
                )
            )
            if has_fin:
                finalization_events.append(ev)
                if idx < len(events) - 1:
                    has_post_finalization_events = True
            elif ev_name in (
                "session_decision",
                "evaluation_result",
                "evaluation_verdict",
            ) or (
                ev_name in {"run_end", "end"}
                and bool(
                    data.get("status")
                    or data.get("decision")
                    or ev.get("status")
                    or ev.get("decision")
                )
            ):
                terminal_events.append(ev)

        if len(finalization_events) > 1 or has_post_finalization_events:
            return ("inconclusive", 0.0)

        if finalization_events:
            ev = finalization_events[0]
            ev_name = ev.get("event")
            data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
            if ev_name == "evaluator_finalization":
                if isinstance(ev.get("data"), Mapping):
                    payload = ev["data"]
                elif isinstance(ev, Mapping):
                    payload = {
                        k: v
                        for k, v in ev.items()
                        if k not in {"event", "_seq", "_ts", "timestamp"}
                    }
                else:
                    payload = data or ev
            else:
                payload = data.get("finalization") or ev.get("finalization")
            try:
                fin_rec = EvaluatorFinalizationRecord.from_dict(
                    payload, require_authoritative=True, trust_root=config.TRUST_ROOT
                )
            except (
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                OSError,
                RuntimeError,
                InvalidSignature,
                UnsupportedAlgorithm,
            ):
                logger.debug(
                    "extract_computed_run_outcome failed",
                    extra={"operation": "extract_computed_run_outcome"},
                    exc_info=True,
                )
                return ("inconclusive", 0.0)

            for term_ev in terminal_events:
                t_data = term_ev.get("data") if isinstance(term_ev.get("data"), dict) else term_ev
                t_status = str(t_data.get("status") or t_data.get("decision") or "").lower()
                if t_status and t_status != fin_rec.outcome.lower():
                    return ("inconclusive", 0.0)

            return (fin_rec.outcome.lower(), float(fin_rec.score))

        # When no valid authoritative finalization is present:
        for ev in events:
            d = ev.get("data") if isinstance(ev.get("data"), dict) else ev
            if (
                str(d.get("status") or d.get("decision") or "").lower() == "evaluation_invalid"
                or str(ev.get("status") or ev.get("decision") or "").lower() == "evaluation_invalid"
            ):
                return ("fail", 0.0)

        if len(terminal_events) > 1:
            return ("inconclusive", 0.0)

        if len(terminal_events) == 1:
            term_ev = terminal_events[0]
            t_data = term_ev.get("data") if isinstance(term_ev.get("data"), dict) else term_ev
            raw_status = str(t_data.get("status") or t_data.get("decision") or "").lower()
            verdict = str(t_data.get("verdict") or "").lower()
            if verdict == "fail" or raw_status in {
                "policy_breach",
                "denied",
                "rejected",
            }:
                return ("fail", float(t_data.get("score") or 0.0))
            if raw_status in ("pass", "fail"):
                score = float(
                    t_data.get("score")
                    if t_data.get("score") is not None
                    else (1.0 if raw_status == "pass" else 0.0)
                )
                return (raw_status, score)

        return ("inconclusive", 0.0)

    @classmethod
    def execute_industrial_certification(
        cls,
        run_id: str,
        identity_id: str = "system_id",
        status: str | None = None,
        score: float | None = None,
        policy_ref: str | None = None,
        ttl: int | None = None,
        behavioral_fingerprint_id: str | None = None,
        scenario_data: Mapping[str, Any] | None = None,
        artifact_store: Any | None = None,
        signing_backend: Any | None = None,
        run_store: Any = None,
        context: Mapping[str, Any] | None = None,
        _certification_lock: PerRunCertificationLock | None = None,
        requester: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Atomically sign and seal provider-owned run evidence."""
        del artifact_store, status, score
        from eval_runner.services.run_access import is_safe_run_id

        if not is_safe_run_id(run_id):
            raise ValueError(f"Invalid or unsafe run_id: {run_id}")

        if run_store is None:
            raise ValueError(
                "RunStorageProviderBindingRequired: certification requires "
                "the execution owner's provider."
            )

        from eval_runner.run_lifecycle import (
            RunLifecycleState,
            get_run_lifecycle_state,
        )

        scoped_context = dict(context) if context is not None else None
        # Existence/scope validation is not evidence capture.  It prevents a
        # provider lease from being created for a non-existent run while all
        # trace, event, and manifest reads remain inside the fenced lease.
        run = run_store.get_run(run_id, context=scoped_context)
        if run is None:
            raise FileNotFoundError(f"Run vault not found for {run_id}")
        if (
            run.get("status") == "CERTIFICATION_FAILED"
            or (run.get("status_details") or {}).get("evidence_capture_failed") is True
        ):
            raise ValueError("IncompleteEvidenceCapture: provider reports failed trace persistence")
        lifecycle = get_run_lifecycle_state(run_id, run_store=run_store, context=scoped_context)
        if lifecycle == RunLifecycleState.SEALED:
            # A sealed run is immutable.  Its idempotent retry may read the
            # certificate directly, but an unsealed run must take the lease
            # before it reads any evidence that it will validate or sign.
            provider_manifest = run_store.get_manifest(run_id, context=scoped_context) or {}
            trace_bytes = run_store.get_trace_bytes(run_id, context=scoped_context)
            if not provider_manifest or not TraceVerifier.verify_trace(
                bytes(trace_bytes) if trace_bytes is not None else b"",
                provider_manifest,
                run_store=run_store,
                context=scoped_context,
            ):
                raise ValueError("SealedRunCertificateInvalid")
            compliance = provider_manifest.get("compliance") or {}
            is_pass = str(compliance.get("status", "")).lower() == "pass"
            certified = bool(
                is_pass
                and execution_truth_eligible(
                    provider_manifest.get("execution_mode"),
                    bool(provider_manifest.get("provisional")),
                )
            )
            return {
                "status": "certified" if certified else "attested_failed",
                "compliance_status": str(compliance.get("status", "")),
                "evaluation_outcome": "pass" if is_pass else "fail",
                "artifact_issued": True,
                "integrity_verified": True,
                "certified_pass": certified,
                "certified": certified,
                "certificate_issued": certified,
                "run_id": run_id,
                "score": float(compliance.get("score") or 0.0),
                "manifest": provider_manifest,
                "package_hash": provider_manifest.get("package_hash"),
                "verification_package": provider_manifest.get("verification_package"),
            }
        if lifecycle == RunLifecycleState.PAUSED_FOR_APPROVAL:
            raise ValueError(
                f"CertificationProhibitedPendingApproval: Run '{run_id}' is in "
                f"PAUSED_FOR_APPROVAL state and cannot be certified until approval is resolved."
            )
        if lifecycle in {RunLifecycleState.INVALID, RunLifecycleState.UNKNOWN}:
            raise ValueError(f"InvalidLifecycleState: {lifecycle.value}")

        # Freeze the provider-owned evidence before reading it.  Acquiring the
        # lease transitions the run to FINALIZING; compliant providers reject
        # trace/manifest writes in that state and fence competing certifiers.
        # The recursive call keeps the same lease through validation, signing,
        # and commit without exposing a second, pre-lock snapshot.
        if _certification_lock is None:
            try:
                with PerRunCertificationLock(
                    run_id, run_store=run_store, context=scoped_context
                ) as certification_lock:
                    return cls.execute_industrial_certification(
                        run_id,
                        identity_id=identity_id,
                        policy_ref=policy_ref,
                        ttl=ttl,
                        behavioral_fingerprint_id=behavioral_fingerprint_id,
                        scenario_data=scenario_data,
                        signing_backend=signing_backend,
                        run_store=run_store,
                        context=scoped_context,
                        _certification_lock=certification_lock,
                        requester=requester,
                    )
            except Exception:
                # Validation occurs under the lease too.  Restore an
                # unsealed run if it failed before the atomic commit.
                logger.warning(
                    "execute_industrial_certification failed",
                    extra={
                        "operation": "execute_industrial_certification",
                        "run_id": run_id,
                        "identity_id": identity_id,
                    },
                    exc_info=True,
                )
                cls._rollback_failed_certification(run_id, run_store, scoped_context)
                raise

        lock = _certification_lock
        lock.verify_active()
        (
            trace_bytes,
            finalization,
            mode,
            effective_scenario,
            execution_manifest_dict,
            metadata,
        ) = cls._validate_provider_evidence(
            run_id,
            run_store=run_store,
            scoped_context=scoped_context,
            scenario_data=scenario_data,
            requester=requester,
        )

        try:
            manifest = TraceVerifier.sign_trace_bytes(
                bytes(trace_bytes),
                run_id=run_id,
                run_store=run_store,
                context=scoped_context,
                identity_id=identity_id,
                compliance_status="pass" if finalization.outcome.lower() == "pass" else "fail",
                compliance_score=float(finalization.score),
                policy_ref=policy_ref,
                ttl_days=ttl or config.GOVERNANCE_TTL_DAYS,
                metadata=metadata,
                behavioral_fingerprint_id=behavioral_fingerprint_id,
                execution_mode=mode,
                provisional=False,
                scenario_data=effective_scenario,
                execution_manifest=execution_manifest_dict,
                signing_backend=signing_backend,
                evidence_root_hash=finalization.evidence_root_hash,
            )
            # Verify the complete signed artifact before the provider's irreversible commit.
            from eval_runner.verifier import verify_trace_certificate

            if not verify_trace_certificate(
                run_id,
                bytes(trace_bytes),
                cert_data=manifest,
                scenario_data=effective_scenario,
                trace_only=False,
            ).get("verified"):
                raise ValueError("CertificateSelfVerificationFailed: invalid certificate signature")
            from eval_runner.verifier import VerificationAuthority

            checked = VerificationAuthority.verify_certification_artifact(
                manifest["verification_package"],
                raw_trace_bytes=bytes(trace_bytes),
                canonical_manifest=execution_manifest_dict,
                scenario_data=effective_scenario,
            )
            if not checked.get("verified"):
                raise ValueError(f"CertificateSelfVerificationFailed: {checked.get('failures')}")
            lock.verify_active()
            committed = run_store.commit_certification(
                run_id,
                manifest,
                owner_id=lock.owner_id,
                fencing_token=lock.fencing_token,
                context=scoped_context,
            )
            if not committed:
                raise RuntimeError("RunStorageProvider rejected atomic certification commit")
        except Exception:
            logger.warning(
                "execute_industrial_certification failed",
                extra={
                    "operation": "execute_industrial_certification",
                    "run_id": run_id,
                    "identity_id": identity_id,
                },
                exc_info=True,
            )
            cls._rollback_failed_certification(run_id, run_store, scoped_context)
            raise

        from eval_runner.flight_recorder import FlightRecorderPlugin

        FlightRecorderPlugin.release_active_recorder(run_id, run_store)
        is_pass = finalization.outcome.lower() == "pass"
        return {
            "status": "certified" if is_pass else "attested_failed",
            "compliance_status": "pass" if is_pass else "fail",
            "evaluation_outcome": "pass" if is_pass else "fail",
            "artifact_issued": True,
            "integrity_verified": True,
            "certified_pass": is_pass,
            "certified": is_pass,
            "certificate_issued": is_pass,
            "run_id": run_id,
            "score": float(finalization.score),
            "manifest": manifest,
            "package_hash": manifest.get("package_hash"),
            "verification_package": manifest.get("verification_package"),
        }

    @classmethod
    def verify_certification_readiness(cls, run_id, *, run_store, context=None) -> None:
        """Read and validate provider evidence without signing, writing or sealing it."""
        from eval_runner.run_lifecycle import RunLifecycleState, get_run_lifecycle_state

        lifecycle = get_run_lifecycle_state(run_id, run_store=run_store, context=context)
        if lifecycle not in {RunLifecycleState.OPEN, RunLifecycleState.FINALIZING}:
            raise ValueError("Run lifecycle does not allow certification")
        _, finalization, _, _, _, _ = cls._validate_provider_evidence(
            run_id, run_store=run_store, scoped_context=context
        )
        if finalization.outcome.lower() != "pass":
            raise ValueError("The verified evaluation outcome is not a pass")

    @classmethod
    def _validate_provider_evidence(
        cls,
        run_id: str,
        *,
        run_store: Any,
        scoped_context: dict[str, Any] | None,
        scenario_data: Mapping[str, Any] | None = None,
        requester: Mapping[str, str] | None = None,
    ) -> tuple[Any, EvaluatorFinalizationRecord, str, Mapping[str, Any], dict, dict]:
        run = run_store.get_run(run_id, context=scoped_context)
        if run is None:
            raise FileNotFoundError(f"Run vault not found for {run_id}")
        provider_manifest = run_store.get_manifest(run_id, context=scoped_context) or {}
        trace_bytes = run_store.get_trace_bytes(run_id, context=scoped_context)
        provider_events = run_store.get_events(
            run_id, offset=0, limit=10_000_000, context=scoped_context
        )

        if trace_bytes is None:
            raise ValueError(
                "ProviderOwnedEvidenceRequired: run, events, and exact trace bytes are required."
            )

        events = cls.parse_trace_bytes(bytes(trace_bytes), run_id)
        if provider_events is not None and events != provider_events:
            raise ValueError("ProviderEventByteDivergence: events do not match exact trace bytes.")
        capture_receipt = (run.get("status_details") or {}).get("evidence_capture")
        capture_failures = capture_receipt_failures(capture_receipt, bytes(trace_bytes), events)
        if capture_failures:
            raise ValueError("; ".join(capture_failures))

        if run.get("run_id") not in (None, run_id) or provider_manifest.get("run_id") not in (
            None,
            run_id,
        ):
            raise ValueError("ProviderScopeViolation: provider returned another run's evidence.")

        mode, provisional = cls._execution_truth(events)
        if provisional:
            raise ValueError(
                f"ProviderTruthLevelNotLive: run '{run_id}' is provisional (mode={mode!r}); "
                "authoritative certification requires live evidence."
            )

        for ev in events:
            assertion = ev.get("assertion") or (ev.get("data") or {}).get("assertion")
            target = None
            if isinstance(assertion, Mapping):
                target = assertion.get("target")
            elif isinstance(assertion, str):
                target = assertion
            if target and str(target).startswith("shim:"):
                raise ValueError(
                    "SimulatedStateEvidenceProhibited: live certification cannot "
                    "contain simulated state evidence"
                )

        finalization = cls._finalization(events, run_id)

        computed_status, computed_score = cls.extract_computed_run_outcome(events=events)
        if computed_status == "inconclusive":
            raise ValueError(
                f"Run {run_id} has inconclusive outcome: missing terminal evaluation events; "
                "multiple distinct terminal decisions; or event appended after finalization."
            )

        # Validate terminal_seq
        fin_event_idx = next(
            (
                i
                for i, ev in enumerate(events)
                if (
                    ev.get("event") == "evaluator_finalization"
                    and (
                        ev.get("finalization_hash") == finalization.finalization_hash
                        or (
                            isinstance(ev.get("data"), Mapping)
                            and ev["data"].get("finalization_hash")
                            == finalization.finalization_hash
                        )
                    )
                )
                or (
                    ev.get("event") in {"run_end", "end"}
                    and (
                        (
                            isinstance(ev.get("data"), Mapping)
                            and isinstance(ev["data"].get("finalization"), Mapping)
                            and ev["data"]["finalization"].get("finalization_hash")
                            == finalization.finalization_hash
                        )
                        or (
                            isinstance(ev.get("finalization"), Mapping)
                            and ev["finalization"].get("finalization_hash")
                            == finalization.finalization_hash
                        )
                    )
                )
            )
        )
        prior_seqs = [
            e.get("_seq") for e in events[:fin_event_idx] if isinstance(e.get("_seq"), int)
        ]
        expected_terminal_seq = prior_seqs[-1] if prior_seqs else 0
        if finalization.terminal_seq != expected_terminal_seq:
            raise ValueError(
                "TerminalSequenceMismatch: finalization "
                f"terminal_seq={finalization.terminal_seq} trace={expected_terminal_seq}"
            )

        # Evidence graph validation
        from agentv_runtime.evidence_graph import (
            build_evidence_graph_from_events,
            verify_trace_evidence_references,
        )

        raw_events: list[tuple[dict[str, Any], str]] = []

        for line in bytes(trace_bytes).decode("utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            ev_name = rec.get("event")
            rec_data = rec.get("data") if isinstance(rec.get("data"), dict) else {}
            if not (
                ev_name == "evaluator_finalization"
                or (
                    ev_name in ("run_end", "verification_decision", "session_decision")
                    and isinstance(rec.get("finalization") or rec_data.get("finalization"), dict)
                )
            ):
                raw_events.append((rec, line))

        ref_failures = verify_trace_evidence_references(events)
        if ref_failures:
            raise ValueError(ref_failures[0])

        ev_graph = build_evidence_graph_from_events(
            raw_events, required_oracle_ids=finalization.required_oracle_ids
        )
        if ev_graph.get("evidence_root_hash") != finalization.evidence_root_hash:
            raise ValueError(
                f"EvidenceRootMismatch: declared={finalization.evidence_root_hash} "
                f"computed={ev_graph.get('evidence_root_hash')}"
            )
        if not ev_graph.get("is_complete_provenance", True):
            raise ValueError(
                "DirectProvenanceViolation: Evidence graph contains unresolved "
                "or carrier fallback provenance."
            )
        if ev_graph.get("total_nodes", 0) == 0:
            raise ValueError(
                "DecisionOnlyTrace: trace contains zero assertion or evidence nodes; "
                "hand-authored or empty traces cannot be certified."
            )

        # Scenario resolution & validation
        effective_scenario = provider_manifest.get("scenario_data")
        if effective_scenario is None:
            for ev in events:
                if ev.get("event") in ("run_start", "start"):
                    data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
                    if isinstance(data.get("scenario_data"), Mapping):
                        effective_scenario = data["scenario_data"]
                        break
                    if isinstance(ev.get("scenario_data"), Mapping):
                        effective_scenario = ev["scenario_data"]
                        break
        if not isinstance(effective_scenario, Mapping) or not effective_scenario:
            raise ValueError(
                f"Run {run_id} lacks an execution-bound scenario snapshot "
                f"for '{finalization.scenario_id}'."
            )

        from agentv_runtime.manifest import ExecutionManifest, compute_scenario_hash

        snapshot_id = effective_scenario.get("id") or (
            effective_scenario.get("metadata") or {}
        ).get("id")
        if snapshot_id != finalization.scenario_id:
            raise ValueError("ScenarioIdMismatch: execution snapshot differs from finalization")
        canonical_scen_hash = compute_scenario_hash(dict(effective_scenario))
        if scenario_data is not None:
            supplied_id = scenario_data.get("id") or (scenario_data.get("metadata") or {}).get("id")
            if supplied_id and supplied_id != snapshot_id:
                raise ValueError("ScenarioIdMismatch: supplied scenario differs from the snapshot")
            if compute_scenario_hash(dict(scenario_data)) != canonical_scen_hash:
                raise ValueError(
                    "ScenarioHashMismatch: supplied scenario differs from the snapshot"
                )
        if finalization.scenario_hash != canonical_scen_hash:
            raise ValueError(
                f"ScenarioHashMismatch: trace claimed scenario_hash '{finalization.scenario_hash}' "
                f"does not match actual computed scenario hash '{canonical_scen_hash}'"
            )

        # ExecutionManifest resolution & validation
        execution_manifest_dict = provider_manifest.get("execution_manifest")
        if isinstance(execution_manifest_dict, Mapping):
            execution_manifest_dict = dict(execution_manifest_dict)
            if "run_id" not in execution_manifest_dict:
                execution_manifest_dict["run_id"] = provider_manifest.get("run_id") or run_id

        if not isinstance(execution_manifest_dict, Mapping) or not execution_manifest_dict:
            raise ValueError(
                f"ExecutionManifestMissing: Run {run_id} missing "
                "authoritative execution manifest binding."
            )

        try:
            execution = ExecutionManifest.from_dict(dict(execution_manifest_dict))
            actual_manifest_hash = execution.compute_manifest_hash()
        except ValueError:
            logger.debug(
                "Execution manifest validation failed", extra={"run_id": run_id}, exc_info=True
            )
            raise
        except (TypeError, KeyError, AttributeError) as e:
            logger.debug(
                "Execution manifest parsing failed", extra={"run_id": run_id}, exc_info=True
            )
            raise ValueError("Invalid provider execution manifest") from e

        if (
            execution.scenario_id
            and finalization.scenario_id
            and execution.scenario_id != finalization.scenario_id
        ):
            raise ValueError(
                f"ManifestScenarioIdMismatch: manifest={execution.scenario_id} "
                f"finalization={finalization.scenario_id}"
            )
        if (
            execution.scenario_version
            and finalization.scenario_version
            and execution.scenario_version != finalization.scenario_version
        ):
            raise ValueError(
                f"ManifestScenarioVersionMismatch: manifest={execution.scenario_version} "
                f"finalization={finalization.scenario_version}"
            )
        if (
            execution.scenario_hash
            and finalization.scenario_hash
            and execution.scenario_hash != finalization.scenario_hash
        ):
            raise ValueError(
                f"ManifestScenarioHashMismatch: manifest={execution.scenario_hash} "
                f"finalization={finalization.scenario_hash}"
            )

        manifest_runtime_cfg = (
            execution_manifest_dict.get("runtime_config")
            or getattr(execution, "runtime_config", {})
            or {}
        )
        manifest_exec_mode = (
            manifest_runtime_cfg.get("execution_mode")
            if isinstance(manifest_runtime_cfg, Mapping)
            else None
        )
        if manifest_exec_mode and manifest_exec_mode != mode:
            raise ValueError(
                f"ManifestExecutionModeMismatch: manifest={manifest_exec_mode} run={mode}"
            )

        manifest_eval_cfg_hash = (
            manifest_runtime_cfg.get("evaluator_config_hash")
            if isinstance(manifest_runtime_cfg, Mapping)
            else None
        )
        if manifest_eval_cfg_hash and manifest_eval_cfg_hash != finalization.evaluator_config_hash:
            raise ValueError(
                f"ManifestEvaluatorConfigHashMismatch: manifest={manifest_eval_cfg_hash} "
                f"finalization={finalization.evaluator_config_hash}"
            )

        if actual_manifest_hash != finalization.execution_manifest_hash:
            raise ValueError(
                f"ManifestHashMismatch: finalization record manifest_hash "
                f"'{finalization.execution_manifest_hash}' does not "
                f"match actual execution manifest hash '{actual_manifest_hash}'"
            )

        # Required oracle inventory checks
        manifest_reqs = set(
            execution_manifest_dict.get("metadata", {}).get("required_oracle_ids")
            or getattr(execution, "required_oracle_ids", [])
            or []
        )
        fin_reqs = set(finalization.required_oracle_ids)
        from eval_runner.runner import compile_required_oracle_ids

        scen_reqs = set(compile_required_oracle_ids(effective_scenario))

        if manifest_reqs != fin_reqs:
            raise ValueError(
                "ManifestRequiredOracleMismatch: execution manifest "
                "and finalization inventories differ: "
                f"manifest={sorted(manifest_reqs)}, finalization={sorted(fin_reqs)}"
            )
        if scen_reqs != fin_reqs or scen_reqs != manifest_reqs:
            raise ValueError(
                "RequiredOracleInventoryMismatch: scenario, execution manifest, "
                "and finalization inventories differ"
            )

        from eval_runner.consensus import consensus_evidence_failures

        consensus_failures = consensus_evidence_failures(
            effective_scenario,
            events,
            execution_manifest=execution_manifest_dict,
            terminal_seq=finalization.terminal_seq,
        )
        if consensus_failures:
            raise ValueError("; ".join(consensus_failures))

        executed_oracle_ids: set[str] = set()
        for ev in events:
            data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
            for key in ("oracle_results", "executed_oracle_results"):
                results = data.get(key) or ev.get(key)
                if isinstance(results, list):
                    for res in results:
                        if isinstance(res, dict):
                            o_id = res.get("oracle_id") or res.get("metric") or res.get("assertion")
                            if o_id:
                                executed_oracle_ids.add(str(o_id))
            if ev.get("event") in (
                "oracle_result",
                "executed_oracle_result",
                "assertion_evaluated",
                "metric_evaluated",
            ):
                o_id = (
                    data.get("oracle_id")
                    or data.get("metric")
                    or data.get("assertion")
                    or ev.get("oracle_id")
                    or ev.get("metric")
                    or ev.get("assertion")
                )
                if o_id:
                    executed_oracle_ids.add(str(o_id))

        missing_oracles = sorted(fin_reqs - executed_oracle_ids)
        if missing_oracles and str(finalization.outcome).lower() in ("pass", "success"):
            raise ValueError(
                f"MissingRequiredOracles: required oracles {missing_oracles} were not executed"
            )

        # Reconcile positive finalization against individual assertion failures
        if str(finalization.outcome).lower() in ("pass", "success"):
            for ev in events:
                if ev.get("event") in (
                    "assertion_evaluated",
                    "metric_evaluated",
                    "oracle_result",
                    "executed_oracle_result",
                ):
                    data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
                    if str(data.get("requiredness") or ev.get("requiredness") or "").upper() in (
                        "INFORMATIONAL",
                        "OPTIONAL",
                    ):
                        continue
                    is_failed = (
                        ev.get("passed") is False
                        or ev.get("success") is False
                        or str(ev.get("outcome", "")).upper() in ("FAIL", "FAILED")
                        or str(ev.get("status", "")).upper() in ("FAIL", "FAILED")
                        or data.get("passed") is False
                        or data.get("success") is False
                        or str(data.get("outcome", "")).upper() in ("FAIL", "FAILED")
                        or str(data.get("status", "")).upper() in ("FAIL", "FAILED")
                    )
                    if is_failed:
                        assertion_name = (
                            ev.get("assertion")
                            or ev.get("oracle_id")
                            or ev.get("metric")
                            or data.get("assertion")
                            or data.get("oracle_id")
                            or data.get("metric")
                            or "unknown"
                        )
                        raise ValueError(
                            f"BlockingAssertionOutcomeMismatch: assertion '{assertion_name}' "
                            f"failed but finalization declared positive outcome "
                            f"'{finalization.outcome}'"
                        )

        metadata = {
            "evidence_capture": dict(capture_receipt),
            "certification_claim_scope": certification_claim_scope(effective_scenario),
            "scenario_id": finalization.scenario_id,
            "scenario_version": finalization.scenario_version,
            "scenario_hash": finalization.scenario_hash,
            "execution_manifest_hash": finalization.execution_manifest_hash,
            "evaluator_config_hash": finalization.evaluator_config_hash,
            "evaluator_finalization_id": finalization.finalization_id,
            "evaluator_finalization_hash": finalization.finalization_hash,
            "evaluator_identity": finalization.evaluator_identity,
            "required_oracle_ids": list(finalization.required_oracle_ids),
        }
        if requester is not None:
            metadata["certification_requester"] = dict(requester)
        state_failures = state_claim_failures(
            effective_scenario,
            events,
            execution_manifest=execution_manifest_dict,
            run_id=run_id,
            require_temporal_bounds=True,
            require_source_authorship=True,
        )
        if state_failures:
            raise ValueError("; ".join(state_failures))
        for ev in events:
            if ev.get("event") in ("run_start", "start"):
                agent_id = ev.get("agent_id") or (ev.get("data") or {}).get("agent_id")
                if agent_id:
                    metadata["agent_id"] = agent_id
                model = ev.get("model") or (ev.get("data") or {}).get("model")
                if model:
                    metadata["model"] = model

        return (
            trace_bytes,
            finalization,
            mode,
            effective_scenario,
            execution_manifest_dict,
            metadata,
        )

    @staticmethod
    def _rollback_failed_certification(run_id: str, run_store: Any, context: Any) -> None:
        """Report cleanup failures without replacing the original certification error."""
        from eval_runner.run_lifecycle import (
            RunLifecycleState,
            get_run_lifecycle_state,
            rollback_run_lifecycle_to_open,
        )

        try:
            state = get_run_lifecycle_state(run_id, run_store=run_store, context=context)
            if state != RunLifecycleState.SEALED:
                rollback_run_lifecycle_to_open(run_id, run_store=run_store, context=context)
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
            logger.warning(
                "Certification rollback failed",
                extra={"operation": "rollback_certification", "run_id": run_id},
                exc_info=True,
            )

    @classmethod
    def issue_certification(cls, run_id: str, **kwargs: Any) -> dict[str, Any]:
        return cls.execute_industrial_certification(run_id=run_id, **kwargs)


def execute_industrial_certification(run_id: str, **kwargs: Any) -> dict[str, Any]:
    """Provider-native convenience entry point."""
    if "trace_path" in kwargs:  # provider-boundary: reject legacy input
        raise ValueError(
            "TracePathCertificationUnsupported: certification requires the "
            "execution owner's provider bytes."
        )
    return CertificationService.execute_industrial_certification(run_id, **kwargs)


def issue_certification(run_id: str, **kwargs: Any) -> dict[str, Any]:
    """Provider-native convenience entry point."""
    return CertificationService.issue_certification(run_id, **kwargs)


def resolve_certification_identity(
    requested_identity: str | None = None,
    *,
    allow_override: bool = False,
) -> str:
    """Resolve certification signer identity under one policy for CLI and REST."""
    default_identity = getattr(config, "AES_CERTIFICATION_IDENTITY", "system_id")
    if not requested_identity:
        return default_identity
    if not allow_override and requested_identity != default_identity:
        raise PermissionError(
            f"Certification identity override '{requested_identity}' is not permitted by policy."
        )
    return str(requested_identity)


def evaluate_release_gate(
    result: Mapping[str, Any],
    manifest: Mapping[str, Any] | None,
    *,
    expected_git_hash: str | None = None,
) -> tuple[bool, str]:
    """Fail-closed CI/CD release gate requiring authoritative CERTIFIED_PASS."""
    if not manifest:
        return False, "Manifest not found for run."
    if result.get("is_valid") is not True or result.get("verified") is not True:
        return False, "Industrial Trust Verification failed (Integrity, Ledger, or Signature)."
    if result.get("terminal_verdict") != "CERTIFIED_PASS":
        return (
            False,
            f"Terminal verdict '{result.get('terminal_verdict')}' is not CERTIFIED_PASS.",
        )
    if result.get("certificate_authoritative") is not True:
        return False, "Certificate is not authoritative (provisional or diagnostic only)."
    if result.get("verification_status") != "VERIFIED":
        return False, "Verification status is not VERIFIED."
    if not execution_truth_eligible(
        result.get("execution_mode"), bool(result.get("provisional", False))
    ):
        return False, "Release requires a non-provisional live execution mode."
    if expected_git_hash:
        actual_hash = (manifest.get("metadata") or {}).get("git_hash")
        if actual_hash != expected_git_hash:
            return (
                False,
                f"Commit mismatch! Expected {expected_git_hash}, found {actual_hash}",
            )
    return True, "Provider-owned verification manifest is valid, authoritative, and CERTIFIED_PASS."


def assess_certification_readiness(
    run: Mapping[str, Any],
    manifest: Mapping[str, Any],
    events: list[dict[str, Any]],
    raw_status: str,
    terminal: bool,
    evidence_nodes: int,
    *,
    authoritative_verified: bool = False,
) -> tuple[str, list[str]]:
    """
    Shared read-only certification preflight validator (D8 / P0-3).

    Returns (eligibility, blocking_reasons) where eligibility is one of:
    - 'certifiable': authoritative read-only verification passed (CERTIFIABLE)
    - 'preliminary_eligible': preliminary structural preflight checks passed
      (PRELIMINARY_ELIGIBLE; not authoritatively verified)
    - 'ineligible': run is ineligible, accompanied by concrete blocking reasons
    - 'pending': run execution is in-progress
    """
    from agentv_runtime.execution_truth import execution_truth_eligible

    blocking_reasons: list[str] = []

    if raw_status in {"OPEN", "RUNNING"} and not terminal:
        return "pending", ["Run execution is currently active and has not terminated."]

    if bool(
        manifest.get("verification_package")
        or manifest.get("vc_version")
        or manifest.get("certificate")
    ):
        blocking_reasons.append("Run already has an issued verification certificate.")

    if not events:
        blocking_reasons.append("No trace events recorded for this run.")

    if evidence_nodes <= 0:
        blocking_reasons.append("Evidence graph contains 0 nodes.")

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
    if authoritative_verified:
        return "certifiable", []
    return "preliminary_eligible", []


__all__ = [
    "CertificationService",
    "assess_certification_readiness",
    "evaluate_release_gate",
    "execute_industrial_certification",
    "issue_certification",
    "resolve_certification_identity",
]
