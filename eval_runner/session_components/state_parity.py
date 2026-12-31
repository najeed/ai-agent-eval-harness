"""
eval_runner.session_components.state_parity
Transition-based state verification across simulators, shims, and sandbox state.

Verification model (v2 contract):

    precondition -> observed action -> expected transition
        -> actual transition -> postcondition

Evidence records carry the actual before/after values and the assertion result,
not merely a final boolean.
"""

from __future__ import annotations

import asyncio
import contextvars
import copy
import inspect
import logging
import re
import secrets
import ssl
from datetime import UTC, datetime
from typing import Any

from agentv_runtime.scope import ScopeToken
from eval_runner.events import CoreEvents
from eval_runner.source_proof_policy import (
    LIVE_READ,
    encode_source_proof,
    manifest_source_proof_policy,
    source_proof_url,
    verify_bound_source_proof,
)
from eval_runner.state_authority import (
    HttpStateAuthorityConnector,
    bound_state_snapshot,
    state_authority_registry,
)
from eval_runner.utils.path_resolver import PathResolver

logger = logging.getLogger(__name__)

DEFAULT_NUMERICAL_TOLERANCE = 1e-9


def external_evidence_target(scenario, assertion):
    """Resolve the authority target used by an external or policy assertion."""
    target = assertion.get("target")
    if isinstance(target, str) and (
        target.startswith(("authority:", "external:"))
        or target in ("external_state", "state_authority")
    ):
        return target
    if not isinstance(target, str) or not target.startswith("policy:"):
        return None
    policies = (scenario.get("metadata") or {}).get("policies") or {}
    policy = policies.get(target[7:].strip()) or {}
    source = policy.get("evidence_target")
    return source if isinstance(source, str) and source else None


def external_prestate_projection(scenario, node, source):
    """Match the single prestate snapshot shared by all assertions for this target."""
    projections = [
        assertion.get("projection") or node.get("state_projection")
        for assertion in node.get("expected_outcome", []) or []
        if isinstance(assertion, dict) and external_evidence_target(scenario, assertion) == source
    ]
    if projections and all(isinstance(paths, list) and paths for paths in projections):
        return sorted({path for paths in projections for path in paths})
    return node.get("state_projection")


class SessionStateParityVerifier:
    """Verifies implicit and explicit state transition assertions with retry logic."""

    def __init__(self, session_manager: Any):
        self.session_manager = session_manager
        self._observation_identities = contextvars.ContextVar(
            "authority_observation_identities", default=None
        )
        self._policy_raw_observations: dict[str, Any] = {}
        self._observation_errors = contextvars.ContextVar(
            "authority_observation_errors", default=None
        )

    def _external_evidence_target(self, assertion: dict[str, Any]) -> str | None:
        """Return the declared authority target that must be observed for this assertion."""
        scenario = getattr(self.session_manager, "scenario", {}) or {}
        return external_evidence_target(scenario, assertion)

    async def capture_external_prestate(
        self, node: dict[str, Any], sandbox: Any, history: list[dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        """Capture required authority state before execution; never substitute sandbox state."""
        observations: dict[str, dict[str, Any]] = {}
        self._observation_errors.set({})
        for assertion in node.get("expected_outcome", []) or []:
            if not isinstance(assertion, dict):
                continue
            source = self._external_evidence_target(assertion)
            if not source or source in observations:
                continue
            projection = external_prestate_projection(
                getattr(self.session_manager, "scenario", {}) or {}, node, source
            )
            observed, property_path = await self._resolve_target(
                {
                    "target": source,
                    "property": assertion.get("property"),
                    "projection": projection,
                },
                sandbox,
                history,
                {},
                node=node,
                phase="pre",
            )
            if property_path in ("__unobserved_source__", "__unsupported__"):
                observations[source] = {
                    "invalid": True,
                    **(self._observation_errors.get() or {}).get(
                        source,
                        {
                            "error": f"Unobservable pre-execution authority target '{source}'",
                            "error_type": "UnobservableAuthority",
                        },
                    ),
                }
                continue
            _, snapshot_hash = bound_state_snapshot(observed)
            raw_ident = (self._observation_identities.get() or {}).get(source, {})
            ident = dict(raw_ident) if isinstance(raw_ident, dict) else {}
            receipt = ident.get("connector_receipt")
            if isinstance(receipt, dict) and (
                receipt.get("response_digest") != snapshot_hash or receipt.get("phase") != "pre"
            ):
                observations[source] = {
                    "invalid": True,
                    "error": "Authority receipt does not bind the captured pre-state and phase",
                    "error_type": "ObservationReceiptMismatch",
                }
                continue
            observations[source] = {
                "state": copy.deepcopy(observed),
                "property_path": property_path,
                "snapshot_hash": snapshot_hash,
                "observation_identity": ident,
            }
        return observations

    def preexecution_failure(self, node, observations, evaluation_plan=None):
        """Reject unavailable required evidence before any gated or agent activity."""
        from eval_runner.execution_ir import NodeVerdict, OracleResult, compile_evaluation_plan

        if evaluation_plan is None:
            evaluation_plan = compile_evaluation_plan({"workflow": {"nodes": [node], "edges": []}})
        rows = []
        oracles = []
        for oracle in evaluation_plan.node_oracles.get(node["id"], []):
            if oracle.source_type != "expected_outcome":
                continue
            source = self._external_evidence_target(oracle.definition)
            observation = observations.get(source) if source else None
            if not source or (observation and not observation.get("invalid")):
                continue
            error = (observation or {}).get(
                "error"
            ) or f"Unobservable pre-execution authority target '{source}'"
            oracles.append(
                OracleResult(
                    oracle_id=oracle.oracle_id,
                    scenario_node_id=node["id"],
                    resolver="state_parity.preexecution",
                    requiredness=oracle.requiredness,
                    outcome="INVALID",
                    expected=oracle.definition.get("expected"),
                    error=error,
                ).to_dict()
            )
            rows.append(
                {
                    "assertion": copy.deepcopy(oracle.definition),
                    "oracle_id": oracle.oracle_id,
                    "requiredness": oracle.requiredness,
                    "source": source,
                    "passed": False,
                    "invalid": True,
                    "outcome": "INVALID",
                    "expected": oracle.definition.get("expected"),
                    "actual_before": None,
                    "actual_after": None,
                    "error": error,
                    "error_type": (observation or {}).get("error_type", "UnobservableAuthority"),
                }
            )
        if not any(oracle["requiredness"] == "REQUIRED" for oracle in oracles):
            return None
        sm = self.session_manager
        for oracle in oracles:
            sm.event_bus.emit(
                CoreEvents.ASSERTION_EVALUATED,
                {
                    **oracle,
                    "run_id": sm.run_id,
                    "node_id": node["id"],
                    "execution_instance_id": sm.current_execution_instance_id,
                    "passed": False,
                },
            )
        return {
            "task_id": node["id"],
            "status": "failure",
            "triage_tag": "EVALUATION_INVALID",
            "message": "; ".join(
                oracle["error"] for oracle in oracles if oracle["requiredness"] == "REQUIRED"
            ),
            "turns_taken": 0,
            "used_tools": [],
            "conversation_history": [],
            "is_root_cause": True,
            "oracle_results": oracles,
            "transition_evidence": rows,
            "node_verdict": NodeVerdict(
                execution="failed",
                verification="invalid",
                policy="not_applicable",
                parity="not_applicable",
            ).to_dict(),
        }

    async def get_shim_snapshots(self, sandbox: Any, shim_ids: list[str]) -> dict[str, Any]:
        """Queries active simulators for point-in-time state snapshots."""
        shim_snapshots: dict[str, Any] = {}
        if not shim_ids:
            return shim_snapshots

        simulator_getter = getattr(sandbox, "get_active_simulators", None)
        if not callable(simulator_getter):
            logger.warning("[StateParity] Sandbox does not declare get_active_simulators")
            return shim_snapshots
        simulators = simulator_getter()
        if inspect.isawaitable(simulators):
            simulators = await simulators
        if not isinstance(simulators, dict):
            logger.warning("[StateParity] Sandbox returned an invalid simulator registry")
            return shim_snapshots

        from eval_runner.simulation_safety import observation_value

        async def acquire(sid, shim):
            try:
                snapshot = shim.get_snapshot()
                if inspect.isawaitable(snapshot):
                    snapshot = await snapshot
                return sid, observation_value(sid, snapshot)
            except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
                logger.warning("[StateParity] Snapshot %s is INVALID: %s", sid, exc, exc_info=True)
                return None

        pending = []
        for sid in shim_ids:
            shim = simulators.get(sid)
            if shim is None or sid in getattr(sandbox, "observation_failures", {}):
                logger.warning("[StateParity] Unobservable shim target: %s", sid)
                continue
            if not callable(getattr(shim, "get_snapshot", None)):
                logger.warning("[StateParity] Shim has no observation provider: %s", sid)
                continue
            pending.append(acquire(sid, shim))

        for result in await asyncio.gather(*pending):
            if result is not None:
                sid, snapshot = result
                shim_snapshots[sid] = snapshot

        return shim_snapshots

    @staticmethod
    def _tolerance_for(node: dict[str, Any], assertion: dict[str, Any]) -> float:
        raw = assertion.get("tolerance")
        if raw is None:
            raw = node.get("verification_tolerance")
        try:
            return float(raw) if raw is not None else DEFAULT_NUMERICAL_TOLERANCE
        except (TypeError, ValueError):
            return DEFAULT_NUMERICAL_TOLERANCE

    @staticmethod
    def _can_settle_asynchronously(assertion: dict[str, Any]) -> bool:
        """Return whether a failed assertion can change without another agent turn."""
        target = str(assertion.get("target", ""))
        return (
            target.startswith("shim:")
            or target.startswith("authority:")
            or target.startswith("external:")
            or target.startswith("policy:")
            or target in {"external_state", "state_authority"}
        )

    async def _resolve_signed_observation(
        self, target, policy, run_id, execution_id, phase, projection, property_path
    ):
        session = self.session_manager
        context = session.metadata.get("runtime_context")
        if policy.scope_digest != ScopeToken.from_tags(context).digest:
            raise PermissionError("Source proof policy differs from the provider-bound scope")
        nonce = secrets.token_hex(16) if policy.profile == LIVE_READ else None
        request_url = source_proof_url(policy, run_id, execution_id, phase, nonce)
        connector = HttpStateAuthorityConnector(
            policy.url,
            ssl_context=ssl.create_default_context(cafile=policy.cafile),
            signing_backend=session.signing_backend,
        )
        representation, proof = await connector._fetch_verified_http_state(
            policy.for_request(request_url), url=request_url
        )
        evidence = encode_source_proof(proof, policy, nonce)
        bounded, digest = bound_state_snapshot(representation.payload, projection=projection)
        identity = connector.observation_identity(
            response_digest=digest,
            execution_id=execution_id,
            timestamp=datetime.now(UTC).isoformat(),
            phase=phase,
            run_id=run_id,
            signed_request_url=request_url,
        )
        verify_bound_source_proof(evidence, policy, identity["connector_receipt"])
        identity["source_proof"] = evidence
        if policy.profile == LIVE_READ:
            identity["provenance_tier"] = "INDEPENDENTLY_AUTHORITATIVE"
        self._record_observation_identity(target, identity)
        return bounded, property_path

    def _record_observation_identity(self, target, identity):
        identities = dict(self._observation_identities.get() or {})
        identities[target] = identity
        self._observation_identities.set(identities)

    async def _resolve_target(
        self,
        assertion: dict[str, Any],
        sandbox: Any,
        history: list[dict[str, Any]],
        shim_snapshots: dict[str, Any],
        node: dict[str, Any] | None = None,
        phase: str = "post",
    ) -> tuple[Any, str | None]:
        target = assertion.get("target", "message")
        property_path = assertion.get("property")

        # P0-05: External State Authorities (HTTP / REST / MCP observation)
        if (
            str(target).startswith("authority:")
            or str(target).startswith("external:")
            or target in ("external_state", "state_authority")
        ):
            scenario = getattr(self.session_manager, "scenario", {}) or {}
            scenario_meta = scenario.get("metadata") or {}
            scenario_authorities = scenario_meta.get("state_authorities") or scenario_meta.get(
                "state_authority"
            )
            if isinstance(scenario_authorities, dict) and "url" in scenario_authorities:
                scenario_authorities = {"default": scenario_authorities}

            target_str = str(target)
            if target_str.startswith("authority:"):
                raw_auth = target_str.split(":", 1)[1]
            elif target_str.startswith("external:"):
                raw_auth = target_str.split(":", 1)[1]
            else:
                raw_auth = "default"

            # Check if property path was appended to target name (e.g. authority:auth_name.prop)
            if (
                "." in raw_auth
                and not raw_auth.startswith("http://")
                and not raw_auth.startswith("https://")
            ):
                auth_name, subpath = raw_auth.split(".", 1)
                property_path = f"{subpath}.{property_path}" if property_path else subpath
            else:
                auth_name = raw_auth

            try:
                declaration = (scenario_authorities or {}).get(auth_name) or {}
                url = (
                    declaration.get("url") or declaration.get("endpoint")
                    if isinstance(declaration, dict)
                    else None
                )
                if not url and auth_name.startswith("https://"):
                    url = auth_name
                run_id = getattr(self.session_manager, "run_id", None)
                execution_context = getattr(
                    self.session_manager, "_execution_instance_context", None
                )
                execution_id = (
                    execution_context.get()
                    if isinstance(execution_context, contextvars.ContextVar)
                    else None
                )
                projection = assertion.get("projection") or (
                    node.get("state_projection") if node else None
                )
                policy = manifest_source_proof_policy(
                    getattr(self.session_manager, "_source_proof_manifest", None), url
                )
                if policy is not None:
                    return await self._resolve_signed_observation(
                        target_str,
                        policy,
                        run_id,
                        execution_id,
                        phase,
                        projection,
                        property_path,
                    )

                connector = state_authority_registry.get_connector(
                    auth_name,
                    scenario_authorities=scenario_authorities,
                    signing_backend=getattr(self.session_manager, "signing_backend", None),
                )
                observation_identity = connector.observation_identity()
                if not isinstance(observation_identity, dict):
                    if inspect.iscoroutine(observation_identity):
                        observation_identity.close()
                    raise TypeError("State authority observation identity must be a dictionary")
                # REMINDER: Revisit administrator-configured observation trust during the
                # deferred security-contract review. Preserve local HTTP operation and require
                # an explicit migration plan before introducing stronger source requirements.
                # Disabled: certification policy previously blocked configured HTTP
                # sources before HITL. Administrator-selected sources may use HTTP
                # or share the agent host; signatures and source binding protect
                # recorded evidence without claiming independent source authorship.
                # live = getattr(self.session_manager, "execution_mode", None) == "live"
                # declared = (
                #     isinstance(scenario_authorities, dict) and auth_name in scenario_authorities
                # )
                # if live and declared:
                #     from eval_runner.certification_truth import authority_is_independent
                #     from eval_runner.utils import crypto
                #
                #     declaration = scenario_authorities[auth_name]
                #     url = (
                #         (declaration.get("url") or declaration.get("endpoint"))
                #         if isinstance(declaration, dict)
                #         else None
                #     )
                #     declared = isinstance(url, str) and observation_identity.get(
                #         "source_id"
                #     ) == "sha3_256:" + crypto.checksum(url.rstrip("/"))
                # if live and declared:
                #     exec_manifest = getattr(self.session_manager, "execution_manifest", None)
                #     declared = authority_is_independent(
                #         url, scenario, execution_manifest=exec_manifest
                #     )
                # if live and (
                #     not declared or observation_identity.get("authenticated") is not True
                # ):
                #     raise ValueError(
                #         "Independent authenticated authority is required for live state evidence"
                #     )
                if isinstance(connector, HttpStateAuthorityConnector):
                    raw_state, source_attestation = await connector._fetch_observation()
                else:
                    raw_state = await connector.fetch_state()

                # P0-06: Apply Bounded State Capture & Projection
                bounded_state, snapshot_hash = bound_state_snapshot(
                    raw_state, projection=projection
                )

                fallback_id = (
                    f"{node.get('id')}:attempt:1"
                    if isinstance(node, dict) and node.get("id")
                    else None
                )
                exec_id = (
                    execution_id
                    or getattr(self.session_manager, "current_execution_instance_id", None)
                    or fallback_id
                    or getattr(self.session_manager, "run_id", None)
                    or getattr(self.session_manager, "session_id", None)
                )
                if isinstance(connector, HttpStateAuthorityConnector):
                    observation_identity = connector.observation_identity(
                        response_digest=snapshot_hash,
                        execution_id=exec_id,
                        phase=phase,
                        run_id=run_id,
                        source_attestation=source_attestation,
                    )
                else:
                    try:
                        observation_identity = connector.observation_identity(
                            response_digest=snapshot_hash,
                            execution_id=exec_id,
                            phase=phase,
                            run_id=run_id,
                        )
                    except (TypeError, AttributeError):
                        try:
                            observation_identity = connector.observation_identity(
                                response_digest=snapshot_hash,
                                execution_id=exec_id,
                            )
                        except (TypeError, AttributeError):
                            observation_identity = connector.observation_identity()

                if not isinstance(observation_identity, dict):
                    if inspect.iscoroutine(observation_identity):
                        observation_identity.close()
                    raise TypeError("State authority observation identity must be a dictionary")

                self._record_observation_identity(target_str, observation_identity)
                return bounded_state, property_path
            except Exception as auth_err:
                errors = dict(self._observation_errors.get() or {})
                errors[target_str] = {"error": str(auth_err), "error_type": type(auth_err).__name__}
                self._observation_errors.set(errors)
                logger.warning(
                    f"[StateParity] External state authority '{auth_name}' observation failed: "
                    f"{auth_err}"
                )
                return None, "__unobserved_source__"

        # A policy assertion is evaluated against an explicitly declared,
        # independently observable evidence source.  Runtime never infers a
        # policy standard from a target name: control content belongs to a
        # scenario pack / Control Plane, not the execution engine.
        if isinstance(target, str) and target.startswith("policy:"):
            policy_id = target.split(":", 1)[1].strip()
            scenario = getattr(self.session_manager, "scenario", {}) or {}
            policies = (scenario.get("metadata") or {}).get("policies") or {}
            policy_spec = policies.get(policy_id) if isinstance(policies, dict) else None
            if not isinstance(policy_spec, dict):
                logger.warning("[StateParity] Unknown or non-executable policy '%s'", policy_id)
                return None, "__unobserved_source__"
            assertion_oracle_id = assertion.get("id") or assertion.get("oracle_id")
            if (
                policy_spec.get("required") is True
                and policy_spec.get("oracle_id") != assertion_oracle_id
            ):
                logger.warning(
                    "[StateParity] Required policy '%s' has a mismatched oracle ID", policy_id
                )
                return None, "__unobserved_source__"

            evidence_target = policy_spec.get("evidence_target")
            if not isinstance(evidence_target, str) or not evidence_target:
                logger.warning(
                    "[StateParity] Policy '%s' has no explicit observable evidence_target",
                    policy_id,
                )
                return None, "__unobserved_source__"

            evidence_assertion = {
                "target": evidence_target,
                "projection": policy_spec.get("projection"),
            }
            observed, observation_path = await self._resolve_target(
                evidence_assertion, sandbox, history, shim_snapshots, node=node, phase=phase
            )
            if observation_path in ("__unobserved_source__", "__unsupported__") or not isinstance(
                observed, dict
            ):
                logger.warning(
                    "[StateParity] Policy '%s' evidence source '%s' was not observable",
                    policy_id,
                    evidence_target,
                )
                return None, "__unobserved_source__"

            from eval_runner.runtime_services import resolve_policy_evaluator

            evaluator = resolve_policy_evaluator()
            self._policy_raw_observations[target] = observed
            eval_res = evaluator.evaluate_policy(policy_spec, observed)
            if property_path == "violations":
                return eval_res.violations, None
            if property_path == "reason":
                return eval_res.reason, None
            return eval_res.allowed, property_path

        if target.startswith("shim:"):
            raw_target = target.split(":", 1)[1]
            if "." in raw_target:
                shim_id, ext_path = raw_target.split(".", 1)
                actual_val = shim_snapshots.get(shim_id)
                property_path = f"{ext_path}.{property_path}" if property_path else ext_path
            else:
                shim_id = raw_target
                actual_val = shim_snapshots.get(shim_id)
            if actual_val is None:
                # Oracle resolution contract: a declared observation
                # source that does not exist is an INVALID observation, never
                # an observed value of None (which could vacuously match an
                # expected null and produce a false PASS).
                return None, "__unobserved_source__"
            return actual_val, property_path
        if target == "message":
            actual_val = ""
            explicit_message = False
            for item in reversed(history or []):
                if isinstance(item, dict) and item.get("role") in ("agent", "assistant"):
                    content = item.get("content")
                    if isinstance(content, dict):
                        explicit_message = "message" in content
                        actual_val = (
                            content["message"]
                            if explicit_message
                            else (content.get("content") or content.get("action") or str(content))
                        )
                    elif isinstance(content, str):
                        actual_val = content
                    break
            if (
                not explicit_message
                and not actual_val
                and hasattr(self.session_manager, "_extract_agent_summary")
            ):
                try:
                    actual_val = self.session_manager._extract_agent_summary(history)
                except Exception as exc:
                    logger.debug("Failed to extract agent summary: %s", exc)
            return actual_val, property_path
        if target == "state":
            proj = assertion.get("projection") or (node.get("state_projection") if node else None)
            if not proj and property_path:
                proj = [property_path]
            bounded_getter = getattr(sandbox, "get_bounded_state", None)
            if callable(bounded_getter) and inspect.iscoroutinefunction(bounded_getter):
                if not proj:
                    logger.warning("[StateParity] Unprojected state assertion rejected")
                    return None, "__unobserved_source__"
                raw_val = await bounded_getter(proj)
                if not isinstance(raw_val, dict):
                    # Older third-party sandboxes and loose test doubles can
                    # expose an unimplemented dynamic attribute. They do not
                    # satisfy the bounded-acquisition contract.
                    raw_val = None
            else:
                raw_val = None

            if raw_val is None:
                logger.warning(
                    "[StateParity] State assertion rejected: sandbox does not provide "
                    "a valid bounded-acquisition result"
                )
                return None, "__unobserved_source__"
            bounded_val, _ = bound_state_snapshot(raw_val, projection=proj)
            return bounded_val, property_path
        return None, "__unsupported__"

    @staticmethod
    def _match(actual_val: Any, expected: Any, mode: str, tolerance: float) -> bool:
        if mode == "exact":
            return actual_val == expected
        if mode == "regex" or (isinstance(expected, str) and expected.startswith("regex:")):
            pattern = str(expected)[6:] if str(expected).startswith("regex:") else str(expected)
            return bool(re.search(pattern, str(actual_val), re.IGNORECASE))
        if mode == "numerical_tolerance":
            try:
                return abs(float(actual_val) - float(expected)) <= abs(tolerance)
            except (ValueError, TypeError):
                return False
        if mode == "contains":
            if isinstance(expected, list):
                return any(str(e).lower() in str(actual_val).lower() for e in expected)
            return str(expected).lower() in str(actual_val).lower()
        return False

    async def verify_state_parity(
        self,
        node: dict[str, Any],
        sandbox: Any,
        history: list[dict[str, Any]],
        state_before: dict[str, Any] | None = None,
        external_state_before: dict[str, dict[str, Any]] | None = None,
    ) -> tuple[bool, list[dict[str, Any]]]:
        """
        Transition-based verification.

        Returns (all_passed, transition_evidence) where each evidence row records
        the assertion, expected value, before/after observed values and outcome.
        """
        assertions = node.get("expected_outcome", [])
        if not isinstance(assertions, list) or not assertions:
            # "No parity assertions" must be distinguishable from
            # "parity successfully verified": record an explicit
            # NOT_APPLICABLE outcome with its reason in the evidence trail.
            return True, [
                {
                    "assertion": {"target": "__state_parity__"},
                    "outcome": "NOT_APPLICABLE",
                    "passed": True,
                    "reason": (
                        "No expected_outcome assertions declared on this node; "
                        "no state transition verification was required."
                    ),
                }
            ]

        timeout = float(node.get("parity_timeout", node.get("timeout", 30)))
        interval = 2.0
        start_time = asyncio.get_event_loop().time()
        sm = self.session_manager

        logger.info(
            f"      [Session] Starting Implicit Verification Phase "
            f"({len(assertions)} assertions) | Timeout: {timeout}s"
        )

        shim_ids = list(
            {
                a.get("target").split(":", 1)[1].split(".", 1)[0]
                for a in assertions
                if str(a.get("target")).startswith("shim:")
            }
        )

        while True:
            shim_snapshots = await self.get_shim_snapshots(sandbox, shim_ids)
            all_passed = True
            has_terminal_failure = False
            failed_reason = None
            evidence_rows: list[dict[str, Any]] = []

            for assertion in assertions:
                expected = assertion.get("expected")
                mode = assertion.get("mode", "exact")
                tolerance = self._tolerance_for(node, assertion)

                authority_source = self._external_evidence_target(assertion)
                pre_observation = (external_state_before or {}).get(authority_source or "")
                if authority_source and (not pre_observation or pre_observation.get("invalid")):
                    all_passed = False
                    has_terminal_failure = True
                    failed_reason = (
                        f"Unobservable pre-execution authority target '{authority_source}'"
                    )
                    if pre_observation and pre_observation.get("error"):
                        failed_reason += f": {pre_observation['error']}"
                    evidence_rows.append(
                        {
                            "assertion": assertion,
                            "mode": mode,
                            "expected": expected,
                            "actual_before": None,
                            "actual_after": None,
                            "passed": False,
                            "invalid": True,
                            "outcome": "INVALID",
                            "error": failed_reason,
                            "source": authority_source,
                        }
                    )
                    break

                after_val, property_path = await self._resolve_target(
                    assertion, sandbox, history, shim_snapshots, node=node
                )
                if property_path == "__unsupported__":
                    all_passed = False
                    has_terminal_failure = True
                    failed_reason = f"Unsupported target: {assertion.get('target')}"
                    evidence_rows.append(
                        {
                            "assertion": assertion,
                            "mode": mode,
                            "expected": expected,
                            "actual_before": None,
                            "actual_after": None,
                            "passed": False,
                            "invalid": True,
                            "outcome": "INVALID",
                            "error": failed_reason,
                        }
                    )
                    break

                # A declared observation source that never produced a
                # snapshot is an INVALID oracle resolution, not an observed
                # value — fail closed immediately instead of comparing None.
                if property_path == "__unobserved_source__":
                    all_passed = False
                    has_terminal_failure = (
                        has_terminal_failure or not self._can_settle_asynchronously(assertion)
                    )
                    failed_reason = (
                        f"Unobservable oracle target '{assertion.get('target')}': "
                        "no active shim/simulator produced a snapshot. Missing "
                        "observation source = INVALID, never an observed value."
                    )
                    evidence_rows.append(
                        {
                            "assertion": assertion,
                            "mode": mode,
                            "expected": expected,
                            "actual_before": None,
                            "actual_after": None,
                            "passed": False,
                            "invalid": True,
                            "outcome": "INVALID",
                            "error": failed_reason,
                        }
                    )
                    break

                before_val = (
                    PathResolver.resolve(pre_observation["state"], property_path)
                    if authority_source and pre_observation and property_path
                    else (pre_observation or {}).get("state")
                    if authority_source and pre_observation
                    else self._before_value(state_before, assertion, property_path)
                )
                resolved_after = (
                    PathResolver.resolve(after_val, property_path)
                    if property_path and not str(property_path).startswith("__")
                    else after_val
                )
                match = self._match(resolved_after, expected, mode, tolerance)

                evidence_row = {
                    "assertion": assertion,
                    "mode": mode,
                    "expected": expected,
                    "actual_before": before_val,
                    "actual_after": resolved_after,
                    "tolerance": tolerance if mode == "numerical_tolerance" else None,
                    "passed": match,
                    "outcome": "PASS" if match else "FAIL",
                    "authoritative": False,
                    "observation_kind": "sandbox"
                    if assertion.get("target") == "state"
                    or str(assertion.get("target", "")).startswith("shim:")
                    else "message",
                }
                if authority_source and pre_observation:
                    post_obs = (
                        self._policy_raw_observations.get(assertion.get("target"), after_val)
                        if str(assertion.get("target", "")).startswith("policy:")
                        else after_val
                    )
                    _, post_snapshot_hash = bound_state_snapshot(post_obs)
                    evidence_row.update(
                        {
                            "source": authority_source,
                            "pre_snapshot_hash": pre_observation["snapshot_hash"],
                            "post_snapshot_hash": post_snapshot_hash,
                            "pre_observation": pre_observation["state"],
                            "post_observation": post_obs,
                            "policy_decision": (
                                resolved_after
                                if str(assertion.get("target", "")).startswith("policy:")
                                else None
                            ),
                            "pre_observation_identity": pre_observation.get(
                                "observation_identity", {}
                            ),
                            "post_observation_identity": (
                                self._observation_identities.get() or {}
                            ).get(authority_source, {}),
                            "observation_kind": "external_authority",
                            "authoritative": pre_observation.get("observation_identity", {}).get(
                                "authenticated"
                            )
                            is True
                            and (self._observation_identities.get() or {})
                            .get(authority_source, {})
                            .get("authenticated")
                            is True,
                        }
                    )
                evidence_rows.append(evidence_row)

                if not match:
                    all_passed = False
                    has_terminal_failure = (
                        has_terminal_failure or not self._can_settle_asynchronously(assertion)
                    )
                    failed_reason = (
                        f"{assertion.get('target', 'message')}.{property_path or ''} | "
                        f"Expected: {expected} | Actual: {resolved_after} "
                        f"(before: {before_val})"
                    )

            if all_passed:
                logger.info(f"      [Session] [Parity] All {len(assertions)} assertions PASSED.")
                return True, evidence_rows

            if has_terminal_failure or asyncio.get_event_loop().time() - start_time >= timeout:
                logger.info(
                    f"      [Session] [Parity-Audit] TIMEOUT reached. Last failure: {failed_reason}"
                )
                if hasattr(sm, "event_bus"):
                    from agentv_runtime.state_comparison import StateComparison

                    node_id = str(node.get("id") or node.get("node_id") or "unknown_node")
                    exec_instance_id = getattr(
                        sm, "current_execution_instance_id", None
                    ) or getattr(sm, "run_id", "unknown_instance")
                    first_failing = next((r for r in evidence_rows if not r.get("passed")), None)
                    assertion_id = (
                        (
                            (first_failing.get("assertion", {}) or {}).get("id")
                            or (first_failing.get("assertion", {}) or {}).get("target")
                            or (first_failing.get("assertion", {}) or {}).get("property")
                            or "parity_assertion"
                        )
                        if first_failing
                        else "parity_assertion"
                    )

                    st_comp = StateComparison(
                        scenario_node_id=node_id,
                        execution_instance_id=exec_instance_id,
                        assertion_id=str(assertion_id),
                        expected=[row.get("expected") for row in evidence_rows],
                        actual=[row.get("actual_after") for row in evidence_rows],
                        comparison_result="diverged",
                        evidence_ref="run.jsonl",
                        comparison={
                            "kind": "transition_verification",
                            "failed_assertion": failed_reason,
                        },
                        assertions=evidence_rows,
                        source="state_parity.transition_verification",
                        timestamp=datetime.now().isoformat(),
                    )
                    divergence_payload = {
                        "message": f"Parity FAILED after {timeout}s: {failed_reason}",
                        "category": "PARITY_STATE_DIVERGENCE",
                        "is_root_cause": True,
                        "scenario_node_id": node_id,
                        "execution_instance_id": exec_instance_id,
                        "assertion_id": str(assertion_id),
                        "state_comparison": st_comp.to_dict(),
                    }
                    sm.event_bus.emit(CoreEvents.PARITY_STATE_DIVERGENCE, divergence_payload)
                    sm.event_bus.emit(CoreEvents.ADAPTER_DEBUG, divergence_payload)
                return False, evidence_rows

            await asyncio.sleep(interval)

    @staticmethod
    def _before_value(
        state_before: dict[str, Any] | None,
        assertion: dict[str, Any],
        property_path: str | None,
    ) -> Any:
        """Resolves the precondition value of an assertion target when available."""
        if state_before is None:
            return None
        target = assertion.get("target", "message")
        if (
            target not in ("state", "external_state", "state_authority")
            and not str(target).startswith("authority:")
            and not str(target).startswith("external:")
        ):
            return None
        if not property_path:
            return state_before
        try:
            return PathResolver.resolve(state_before, property_path)
        except Exception as exc:  # noqa: BLE001 - evidence only
            logger.debug("Path resolution failed for before state: %s", exc)
            return None
