"""
session.py

Manages the state and trajectory of an evaluation session.
Handles conversation history, tool results, and plugin interception.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import logging
import os
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path  # noqa: E402
from typing import Any  # noqa: E402

try:
    import psutil  # Forensic telemetry fallback
except ImportError:
    psutil = None

logger = logging.getLogger(__name__)

from agentv_runtime.evidence_graph import compute_evidence_graph_root  # noqa: E402

from . import config, events, metrics  # noqa: E402
from .context import TurnContext  # noqa: E402
from .engine import AgentAdapterRegistry  # noqa: E402
from .events import CoreEvents, Event, EventEmitter  # noqa: E402
from .execution_ir import (  # noqa: E402
    CompiledEvaluationPlan,
    ExecutionIdentity,
    ExecutionMode,
    NodeVerdict,
    OracleResult,
    PlanValidationError,
    WorkflowStatus,
    compile_workflow,
    derive_oracle_id,
)
from .forensics import ForensicCollector  # noqa: E402
from .run_lifecycle import (  # noqa: E402
    RunLifecycleState,
    RunSuspendedForApproval,
    transition_run_lifecycle,
)
from .session_components import (  # noqa: E402
    ApprovalBoundaryRejected,
    SessionApprovalManager,
    SessionCheckpointManager,
    SessionMetricsCalculator,
    SessionStateParityVerifier,
    ToolExecutionCoordinator,
    TurnStateManager,
)
from .tool_sandbox import ToolSandbox  # noqa: E402
from .utils import crypto  # noqa: E402
from .workflow_interpreter import WorkflowInterpreter  # noqa: E402

# Security Guardrails: Fork Bomb Prevention

MAX_FORK_DEPTH = config.MAX_FORK_DEPTH
MAX_FORK_BREADTH = config.MAX_FORK_BREADTH


@dataclass
class ExecutionInstanceContext:
    """
    Isolated per-execution-instance context.
    Owns conversation history, actions ledger, turns taken, isolated sandbox fork,
    and state snapshots so parallel branches never bleed state.
    """

    scenario_node_id: str
    execution_instance_id: str
    parent_execution_id: str | None
    attempt_number: int
    identity: ExecutionIdentity
    sandbox: Any
    history: list[dict[str, Any]] = field(default_factory=list)
    initial_history_len: int = 0
    actions: dict[str, Any] = field(default_factory=lambda: {"used_tools": []})
    turns_taken: int = 0
    state_before: dict[str, Any] | None = None
    state_after: dict[str, Any] | None = None
    metrics: list[dict[str, Any]] = field(default_factory=list)
    policy_decisions: list[dict[str, Any]] = field(default_factory=list)


class SessionManager:
    """
    Manages a single evaluation attempt's lifecycle.
    Updated for Session-Scoped Lifecycle (Inversion of Control).
    """

    def __init__(
        self,
        run_id: str,
        scenario: dict,
        metadata: dict | None = None,
        seed: int | None = None,
        workspace_root: Path | None = None,
        cancellation_event: Any | None = None,
        resumption_checkpoint: dict | None = None,
        resumption_token: str | None = None,
        resolved_config: Any | None = None,
        artifact_store: Any | None = None,
        checkpoint_store: Any | None = None,
        policy_evaluator: Any | None = None,
        signing_backend: Any | None = None,
        run_store: Any | None = None,
        scenario_contract: dict | None = None,
        *,
        approval_store: Any | None = None,
        plugin_registry: Any | None = None,
        execution: Any | None = None,
        plugin_state: dict | None = None,
        branch_id: str = "root",
        attempt_number: int = 1,
        resume_authorization: Any | None = None,
        cost_guardrail: Any | None = None,
    ):
        try:
            self._initialize(
                run_id=run_id,
                scenario=scenario,
                metadata=metadata,
                seed=seed,
                workspace_root=workspace_root,
                cancellation_event=cancellation_event,
                resumption_checkpoint=resumption_checkpoint,
                resumption_token=resumption_token,
                resolved_config=resolved_config,
                artifact_store=artifact_store,
                checkpoint_store=checkpoint_store,
                approval_store=approval_store,
                policy_evaluator=policy_evaluator,
                signing_backend=signing_backend,
                run_store=run_store,
                scenario_contract=scenario_contract,
                plugin_registry=plugin_registry,
                execution=execution,
                plugin_state=plugin_state,
                branch_id=branch_id,
                attempt_number=attempt_number,
                resume_authorization=resume_authorization,
                cost_guardrail=cost_guardrail,
            )
        except BaseException:
            manager = getattr(self, "plugin_manager", None)
            if execution is not None and manager is not None:
                manager.close()
            raise

    def _initialize(
        self,
        run_id: str,
        scenario: dict,
        metadata: dict | None = None,
        seed: int | None = None,
        workspace_root: Path | None = None,
        cancellation_event: Any | None = None,
        resumption_checkpoint: dict | None = None,
        resumption_token: str | None = None,
        resolved_config: Any | None = None,
        artifact_store: Any | None = None,
        checkpoint_store: Any | None = None,
        policy_evaluator: Any | None = None,
        signing_backend: Any | None = None,
        run_store: Any | None = None,
        scenario_contract: dict | None = None,
        *,
        approval_store: Any | None = None,
        plugin_registry: Any | None = None,
        execution: Any | None = None,
        plugin_state: dict | None = None,
        branch_id: str = "root",
        attempt_number: int = 1,
        resume_authorization: Any | None = None,
        cost_guardrail: Any | None = None,
    ):
        from .runtime_services import resolve_plugin_registry

        self.run_id = run_id
        self._source_proof_manifest = None
        import random

        self.rng = random.Random(seed)
        self.seed = seed
        self.branch_id = branch_id
        self.attempt_number = attempt_number
        self._fork_sequence = 0
        self._node_rngs = {}
        from contextvars import ContextVar

        self._node_rng_context = ContextVar("execution_node_rng", default=None)
        self._execution_instance_context = ContextVar("execution_instance", default=None)
        self.execution = execution
        import threading

        self.cancellation_event = (
            cancellation_event if cancellation_event is not None else threading.Event()
        )
        self.resolved_config = resolved_config
        if run_store is None:
            raise RuntimeError(
                "RunStorageProviderBindingRequired: SessionManager requires run_store"
            )
        if artifact_store is None:
            raise RuntimeError(
                "ArtifactStoreBindingRequired: SessionManager requires artifact_store"
            )
        self.artifact_store = artifact_store
        self.checkpoint_store = checkpoint_store
        self.approval_store = approval_store
        self._resume_authorization = resume_authorization
        self.policy_evaluator = policy_evaluator
        self.signing_backend = signing_backend
        self.run_store = run_store
        # Binding the process-global recorder is part of execution setup.  The
        # context must exist before that binding so normal runner construction
        # cannot read an uninitialized instance attribute.
        self.metadata = dict(metadata or {})
        self.metadata.pop("cost_guardrail", None)
        self._explicit_cost_guardrail = cost_guardrail
        from .flight_recorder import FlightRecorderPlugin

        if execution is None:
            FlightRecorderPlugin.bind_active_recorder(
                self.run_id,
                self.run_store,
                self.metadata.get("runtime_context"),
            )
        self.resumption_checkpoint = resumption_checkpoint
        if (
            not resumption_token
            and resumption_checkpoint
            and isinstance(resumption_checkpoint, dict)
        ):
            chk_state = resumption_checkpoint.get("session_state")
            chk_meta = resumption_checkpoint.get("metadata")
            state_tok = chk_state.get("approval_token") if isinstance(chk_state, dict) else None
            meta_tok = chk_meta.get("approval_token") if isinstance(chk_meta, dict) else None
            resumption_token = resumption_checkpoint.get("approval_token") or state_tok or meta_tok
        self.resumption_token = resumption_token
        self._completed_execution_results: dict[str, Any] = {}
        self._checkpoint_replay_results: dict[str, Any] = {}
        self._approved_gates: set[str] = set()
        # Preserve the immutable evaluation contract separately from the working
        # scenario.  The runner hashes this supplied contract into the
        # EvaluatorFinalizationRecord.  Runtime routing below intentionally adds
        # run-local details (run_id, resolved endpoint/protocol), which must not
        # leak into ``scenario_resolved.json`` or verification will be comparing
        # two different scenario domains.
        self._scenario_contract = copy.deepcopy(
            scenario_contract if scenario_contract is not None else scenario
        )

        # [Forensic Isolation] Ensure parallel runs don't mutate shared scenario state
        self.scenario = copy.deepcopy(scenario)
        # Authoritatively inject run_id for downstream forensic affinity (e.g., ToolSandbox)
        self.scenario["run_id"] = run_id

        # [AgentV v1.6.0] Authoritative Metadata Propagation (Ensured mutable)
        # Centralized identifier (resolved and normalized in Loader)
        self.identifier = scenario.get("id") or scenario.get("metadata", {}).get("name", "unknown")

        # [AgentV v1.6.0] Authoritative Metadata Discovery
        self.session_metadata = {
            "protocol": "http",
            "agent": None,
            "identifier": self.identifier,
            "seed": seed,
            "span_context": self.metadata.get("span_context"),
        }
        if metadata:
            self.session_metadata.update(metadata)

        self.max_turns = int(scenario.get("max_turns", config.EVAL_MAX_TURNS)) or 10
        self.fork_depth = scenario.get("_fork_depth", 0)
        # Dedicated runtime-only guardrail parameter (never read from caller metadata)
        self.session_metadata.pop("cost_guardrail", None)
        self.cost_guardrail = self._explicit_cost_guardrail
        if self.cost_guardrail is not None:
            self.session_metadata["cost_guardrail"] = self.cost_guardrail
            max_turns_cap = getattr(self.cost_guardrail, "max_turns", None)
            if max_turns_cap is not None:
                self.max_turns = min(self.max_turns, int(max_turns_cap))

        # [AgentV v2.0.0] Explicit execution truth mode:
        # simulated | record_replay | live | hybrid. Simulation must never
        # masquerade as live verification.
        mode_raw = (
            scenario.get("execution_mode")
            or self.metadata.get("execution_mode")
            or scenario.get("metadata", {}).get("execution_mode")
        )
        if "execution_mode_declared" in self.metadata:
            execution_mode_declared = bool(self.metadata["execution_mode_declared"])
        else:
            execution_mode_declared = bool(mode_raw)
        if not mode_raw:
            mode_raw = ExecutionMode.SIMULATED.value
            # Silent SIMULATED default is LOUD: operators get an
            # unmistakable warning and the certificate will be stamped
            # provisional=true (non-authoritative for audits).
            print(
                "      [WARNING] EXECUTION MODE NOT DECLARED - defaulting to "
                "'simulated'. This run can NEVER be cited as live/replay "
                "verification. Declare execution_mode explicitly."
            )
            logger.warning(
                "Run %s: execution_mode not declared; defaulting to simulated (provisional).",
                self.run_id,
            )
        try:
            self.execution_mode = ExecutionMode(str(mode_raw))
        except ValueError as err:
            # [A3] Fail-closed: an invalid execution_mode is a run-level
            # failure. The kernel never silently downgrades to SIMULATED.
            valid = [m.value for m in ExecutionMode]
            raise ValueError(
                f"Invalid execution_mode '{mode_raw}'. Valid modes: {valid}. "
                "Refusing to fall back to SIMULATED (fail-closed)."
            ) from err

        self.metadata["execution_mode"] = self.execution_mode.value
        self.metadata["execution_mode_declared"] = execution_mode_declared

        # [AgentV v2.0.0] First-class attempt identity
        import uuid as _uuid

        self.attempt_id: str = _uuid.uuid4().hex
        self.has_simulated_tools: bool = False

        # [AgentV v1.6.0] Identifier Tracking
        # Note: Purged global os.environ writes (AES_RUN_ID, AES_IDENTIFIER)
        # to ensure parallel evaluation safety. Identity is now strictly context-bound.

        # Session-Scoped Infrastructure
        self.event_bus = EventEmitter(
            run_id=run_id, async_mode=False if execution is not None else None
        )
        # [Telemetry Bridge] Propagate events to global subscribers
        self.event_bus.subscribe(
            lambda e: (execution.event_bus.emit if execution is not None else events.emit)(
                e.name,
                e.data,
                e.span_context,
                required_only=self.metadata.get("isolate_events", False),
            ),
            required=True,
        )

        # Plugin discovery and registry ownership are runtime concerns.  A
        # session consumes the canonical multi-load registry rather than
        # constructing a second manager with an independent scan/provenance
        # view, but isolates per-session plugins to avoid cross-run leakage.
        registry = plugin_registry if plugin_registry is not None else resolve_plugin_registry()
        self.plugin_manager = (
            registry.clone_for_session(seal=False)
            if plugin_registry is not None
            else registry.clone_for_session()
            if hasattr(registry, "clone_for_session")
            else registry
        )
        if plugin_registry is not None:
            self.plugin_manager.bind_execution(self)
        # Workspaces are transient execution scratch space.  Evidence never
        # uses this path: ForensicCollector persists exclusively through the
        # explicitly-bound ArtifactStore.
        self.workspace_root = (workspace_root or config.PROJECT_ROOT / "workspace").resolve()
        self.forensics = ForensicCollector(
            run_id,
            artifact_store=self.artifact_store,
            context=self.metadata.get("runtime_context"),
        )

        # The immutable original scenario is a derived artifact, not a run-vault
        # sidecar.  The ArtifactStore owns any local filesystem implementation.
        self.artifact_store.store_artifact(
            self.run_id,
            "scenario_original.json",
            json.dumps(
                self._scenario_contract if execution is not None else self.scenario, indent=2
            ),
            content_type="application/json",
            metadata={
                "kind": "scenario_original",
                "context": dict(self.metadata.get("runtime_context") or {}),
            },
        )

        # Decomposed Session Subsystems
        self.turn_state_manager = TurnStateManager(max_turns=self.max_turns)
        self.checkpoint_manager = SessionCheckpointManager(
            run_id=self.run_id, store=self.checkpoint_store
        )
        session_scope = None
        scope_ctx = (
            self.metadata.get("runtime_context")
            or self.metadata.get("context")
            or self.metadata.get("scope")
        )
        if isinstance(scope_ctx, Mapping):
            from agentv_runtime.scope import ScopeToken

            session_scope = ScopeToken.from_tags(scope_ctx)

        self.approval_manager = SessionApprovalManager(
            run_id=self.run_id,
            checkpoint_manager=self.checkpoint_manager,
            approval_store=self.approval_store,
            state_provider=self._execution_checkpoint_state,
            plugin_manager=self.plugin_manager,
            event_bus=self.event_bus,
            scope=session_scope,
            run_store=self.run_store,
        )
        self.tool_execution_coordinator = ToolExecutionCoordinator()
        self.metrics_calculator = SessionMetricsCalculator(session_manager=self)
        self.state_parity_verifier = SessionStateParityVerifier(session_manager=self)

        # Initialize plugins for this session
        self.plugin_manager.load_plugins()
        # Discovery can instantiate the recorder. Bind the final subscriber set
        # before any session event can reach mandatory persistence.
        from .flight_recorder import FlightRecorderPlugin

        if execution is None:
            FlightRecorderPlugin.bind_active_recorder(
                self.run_id, self.run_store, context=self.metadata.get("runtime_context")
            )

        # [Southbound Mutation Interception] Auto-activate RuntimeMutationPlugin
        # if scenario has mutations
        from .mutations.mutator_plugin import RuntimeMutationPlugin

        wf = self.scenario.get("workflow")
        if isinstance(wf, dict):
            wf_nodes = wf.get("nodes", [])
        elif isinstance(wf, list):
            wf_nodes = wf
        else:
            wf_nodes = []

        fail_policy = self.scenario.get("failure_policy")
        fail_policy_dict = fail_policy if isinstance(fail_policy, dict) else {}
        meta_dict = (
            self.scenario.get("metadata") if isinstance(self.scenario.get("metadata"), dict) else {}
        )

        has_mutations = bool(
            meta_dict.get("applied_mutations")
            or meta_dict.get("rollback_handler_corrupted")
            or fail_policy_dict.get("rollback_handler_corrupted")
            or any(
                isinstance(n, dict)
                and (
                    n.get("mutations")
                    or n.get("partial_commit_simulated")
                    or n.get("timeout_boundary_ms")
                    or n.get("cancel_at_boundary")
                    or n.get("raw_payload_corrupted")
                    or n.get("tool_contract_violation")
                    or n.get("approval_token")
                    or n.get("approval_stale")
                    or n.get("approval_mismatch")
                    or n.get("approval_replay")
                    or n.get("tool_response_corrupted")
                    or n.get("duplicate_execution")
                    or n.get("replay_previous_event")
                    or n.get("injected_latency_ms")
                    or n.get("approval_status") == "REVOKED"
                    or n.get("approval_race")
                    or n.get("approval_revocation")
                    or n.get("commit_after_cancel")
                    or n.get("stale_commit")
                )
                for n in wf_nodes
            )
        )
        from .mutations.mutation_registry import required_deliveries

        has_mutations = has_mutations or bool(required_deliveries(self.scenario))
        existing_mut = next(
            (p for p in self.plugin_manager.plugins if isinstance(p, RuntimeMutationPlugin)),
            None,
        )
        if has_mutations:
            if existing_mut is not None:
                self.mutation_plugin = existing_mut
                if not getattr(existing_mut, "scenario", None):
                    existing_mut.scenario = self.scenario
            else:
                if plugin_registry is not None:
                    self.plugin_manager.register_factory(
                        "runtime-mutations",
                        lambda: RuntimeMutationPlugin(self.scenario),
                        stateful=True,
                        fork_policy="copy",
                        configuration={
                            "scenario": ExecutionIdentity.scenario_version_hash(
                                self._scenario_contract
                            )
                        },
                    )
                    self.mutation_plugin = self.plugin_manager.materialize("runtime-mutations")
                else:
                    self.mutation_plugin = RuntimeMutationPlugin(self.scenario)
                    self.plugin_manager.plugins.append(self.mutation_plugin)
            self.mutation_plugin.is_mandatory = True

        if plugin_registry is not None:
            self.plugin_manager.seal()
        if resumption_checkpoint:
            self.restore_from_checkpoint(resumption_checkpoint, resumption_token=resumption_token)
        elif plugin_state is not None:
            self.plugin_manager.restore(plugin_state, for_fork=True)

        # 1b. Re-load ad-hoc external plugins from provenance map
        for class_name, prov in self.plugin_manager.provenance_map.items():
            if plugin_registry is None and prov.get("origin") == "EXTERNAL" and "path" in prov:
                try:
                    self.plugin_manager.load(prov["path"])
                except Exception as e:
                    logger.warning(
                        f"   [Session] Failed to re-load ad-hoc plugin {class_name}: {e}",
                        exc_info=True,
                    )

        # 2. Forensic Archiving: Preserve logic for non-repudiation
        # Industrial Rule: Only archive 'EXTERNAL' (ad-hoc) plugins to protect proprietary IP.
        # INTERNAL, MEMBER, and PROJECT plugins are tracked via cryptographic provenance (hashes).
        for class_name, prov in self.plugin_manager.provenance_map.items():
            if prov.get("origin") == "EXTERNAL":
                try:
                    self.forensics.archive_plugin(Path(prov["path"]))
                except Exception as e:
                    logger.warning(
                        f"   [Session] Failed to archive ad-hoc plugin {class_name}: {e}",
                        exc_info=True,
                    )

        # 3. Provenance Injection: Ensure all plugins are recorded in the session metadata
        self.metadata["plugin_provenance"] = self.plugin_manager.provenance_map

        # [AES v1.6.0] Dynamic Metric Discovery
        self.plugin_manager.trigger("on_discover_metrics", metrics.MetricRegistry)

        # Auto-subscribe plugins to the session bus (Bridge to legacy Hooks)
        def _bridge_event_internal(event: Event):
            # Approval hooks are triggered directly by SessionApprovalManager with typed contract
            if event.name in (CoreEvents.APPROVAL_CREATED, CoreEvents.APPROVAL_RESOLVED):
                return
            # Map events to legacy hook names
            hook_name = f"on_{event.name.lower()}"
            # Standard Unpacking: Pass event data and turns_taken as context proxy
            self.plugin_manager.trigger(hook_name, context=self, **event.data)

        self._bridge_ref = _bridge_event_internal
        self.event_bus.subscribe(self._bridge_ref, required=execution is not None)

        from .routing import RoutingRegistry

        # 🚀 [AES v1.6.0] Authoritative Routing Resolution
        # Sequence: CLI Override > Capability Discovery > Scenario Metadata > Global Default
        scenario_meta_agent = scenario.get("metadata", {}).get("agent", {})

        curr_agent = self.session_metadata.get("agent")
        curr_proto = self.session_metadata.get("protocol")

        # 1. State Stickiness Detection (CLI/Env Overrides)
        is_sticky_agent = curr_agent and curr_agent != config.AGENT_API_URL
        is_sticky_proto = curr_proto and curr_proto != "http"

        # 2. Level 1: Scenario Metadata (Portable Fallback)
        if isinstance(scenario_meta_agent, dict):
            if not is_sticky_proto and scenario_meta_agent.get("protocol"):
                self.session_metadata["protocol"] = scenario_meta_agent["protocol"]
            if not is_sticky_agent and scenario_meta_agent.get("endpoint"):
                self.session_metadata["agent"] = scenario_meta_agent["endpoint"]

        # 3. Level 2: Capability Discovery (Environment Governance Override)
        capabilities = scenario.get("capabilities") or scenario.get("metadata", {}).get(
            "capabilities", []
        )
        if capabilities:
            resolved = RoutingRegistry.resolve(capabilities)
            if resolved:
                # Dynamic Resolution precedence
                if not is_sticky_proto:
                    self.session_metadata["protocol"] = resolved.get("protocol")
                if not is_sticky_agent:
                    self.session_metadata["agent"] = resolved.get("endpoint")

                # [RFC-003]: Deep-Sync Registry Metadata (mapping_overrides, etc.)
                if resolved.get("metadata"):
                    self.session_metadata.update(resolved["metadata"])
                    logger.debug(
                        f"      [Routing] Metadata Deep-Sync: {list(resolved['metadata'].keys())}"
                    )

                self.event_bus.emit(
                    (
                        CoreEvents.ROUTING_RESOLVED
                        if hasattr(CoreEvents, "ROUTING_RESOLVED")
                        else "ROUTING_RESOLVED"
                    ),
                    {
                        "capabilities": capabilities,
                        "resolved_protocol": resolved.get("protocol"),
                        "resolved_endpoint": resolved.get("endpoint"),
                        "source": "capability_registry",
                    },
                )
                logger.info(f"      [Routing] Infrastructure resolved via: {capabilities}")

        # [Forensic Sync] Deep-sync resolved routing to scenario metadata for reporting parity
        proto_val = self.session_metadata.get("protocol", "http")
        if isinstance(proto_val, str):
            proto_val = proto_val.lower().strip()
        self.session_metadata["protocol"] = proto_val
        self.metadata["protocol"] = proto_val

        # Resolve default agent if still None
        if not self.session_metadata.get("agent"):
            if execution is not None:
                raise ValueError("Explicit composition requires an agent endpoint/command")
            proto = self.metadata["protocol"]
            if proto == "http":
                self.session_metadata["agent"] = config.AGENT_API_URL
            elif proto == "local":
                self.session_metadata["agent"] = os.getenv("AGENT_LOCAL_CMD")
            elif proto == "socket":
                self.session_metadata["agent"] = os.getenv("AGENT_SOCKET_ADDR")

        self.metadata["agent"] = self.session_metadata.get("agent")
        if "metadata" in self.scenario:
            self.scenario["metadata"]["protocol"] = self.metadata["protocol"]
            self.scenario["metadata"]["agent"] = self.metadata["agent"]

        # The runner writes scenario_resolved.json before RUN_START, together
        # with the execution manifest whose scenario_hash it carries.  A
        # session must never replace that frozen artifact: doing so permits
        # finalization and subsequent certification to bind different
        # scenario documents.  A pre-existing snapshot is accepted only when
        # it is cryptographically the same contract.
        scenario_snapshot_bytes = self.artifact_store.get_artifact(
            self.run_id, "scenario_resolved.json"
        )
        if scenario_snapshot_bytes is not None:
            try:
                stored_contract = json.loads(scenario_snapshot_bytes.decode("utf-8"))
                if not isinstance(stored_contract, dict):
                    raise ValueError("snapshot is not a JSON object")

                from agentv_runtime.manifest import compute_scenario_hash

                stored_hash = compute_scenario_hash(stored_contract)
                contract_hash = compute_scenario_hash(self._scenario_contract)
                if stored_hash != contract_hash:
                    raise RuntimeError(
                        "ScenarioSnapshotHashMismatch: existing scenario_resolved.json "
                        "does not match the session's immutable scenario contract."
                    )
            except RuntimeError:
                raise
            except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
                raise RuntimeError(
                    "ScenarioSnapshotInvalid: existing scenario_resolved.json cannot "
                    "be validated against the immutable scenario contract."
                ) from exc
        else:
            self.artifact_store.store_artifact(
                self.run_id,
                "scenario_resolved.json",
                json.dumps(self._scenario_contract, indent=2),
                content_type="application/json",
                metadata={"kind": "scenario_resolved"},
            )

        # 🚀 [Forensic Hardening] Protocol Trace capture
        self.protocol_sequence: list[str] = []

        def _trace_handshake(e: Event):
            # Authoritative Handshake Capture (Industrial Protocol AES v1.4)
            if e.name == CoreEvents.STEP_START:
                step = e.data.get("step")
                if step and (not self.protocol_sequence or self.protocol_sequence[-1] != step):
                    self.protocol_sequence.append(step)
            # Legacy Fallback for global event bus traces
            elif e.name == "MANUAL_INIT":
                self.protocol_sequence.append("init")

        self.event_bus.subscribe(_trace_handshake)

        # [Forensic Hardening] State Snapshot storage
        self.state_snapshots: list[str] = []
        self._current_turn = 0

        # [Forensic Hardening] Resource Telemetry storage
        self.resource_telemetry: list[dict[str, float]] = []
        if not psutil:
            logger.info(
                "      [Session] psutil not found; hardware resource telemetry is disabled."
            )
        else:
            # [Forensic Sidecar] Initialize CSV for industrial audit
            # Ensures O(1) header writing at session start.
            headers = ["timestamp", "cpu_percent", "rss_mb", "vms_mb", "disk_usage_percent"]
            self.forensics.init_telemetry(headers)

    @property
    def rng(self):
        active = getattr(self, "_node_rng_context", None)
        return (active.get() if active is not None else None) or self._rng

    @rng.setter
    def rng(self, value):
        self._rng = value

    @property
    def turn_number(self) -> int:
        if hasattr(self, "turn_state_manager") and self.turn_state_manager:
            return self.turn_state_manager.current_turn
        return getattr(self, "_current_turn", 0)

    @turn_number.setter
    def turn_number(self, val: int):
        if hasattr(self, "turn_state_manager") and self.turn_state_manager:
            self.turn_state_manager.current_turn = val
        self._current_turn = val

    def _execution_checkpoint_state(self) -> dict[str, Any]:
        return {
            **(
                {
                    "composition_state": {
                        "version": 1,
                        "plugins": self.plugin_manager.snapshot(),
                        "rng": self._rng.getstate(),
                        "node_rngs": {k: v.getstate() for k, v in self._node_rngs.items()},
                        "branch_id": self.branch_id,
                        "fork_sequence": self._fork_sequence,
                        "run_plugins": self.execution.registry.snapshot(),
                        "run_rng": self.execution.registry.execution_context.rng.getstate(),
                        "attempt_number": self.attempt_number,
                        "total_attempts": self.execution.total_attempts,
                        "prior_attempt_results": copy.deepcopy(
                            self.execution.prior_attempt_results
                        ),
                    }
                }
                if self.execution is not None
                else {}
            ),
            "evaluation_run_id": self.run_id,
            "attempt_id": self.attempt_id,
            "scenario_version_id": ExecutionIdentity.scenario_version_hash(self._scenario_contract),
            "scenario_data": copy.deepcopy(self.scenario),
            "turn": self.turn_number,
            "turn_state": self.turn_state_manager.snapshot(),
            "tool_state": self.tool_execution_coordinator.snapshot(),
            "completed_execution_results": copy.deepcopy(self._completed_execution_results),
            "forensics": self.forensics.checkpoint_state(),
            "metadata": dict(self.metadata),
            "config_hash": getattr(self.resolved_config, "config_hash", None)
            if self.resolved_config
            else None,
        }

    def save_checkpoint(
        self, checkpoint_id: str | None = None, metadata: dict[str, Any] | None = None
    ) -> str:
        """Explicitly checkpoints current session state via CheckpointStore interface."""
        state = self._execution_checkpoint_state()
        state["history"] = getattr(self.turn_state_manager, "history", [])
        return self.checkpoint_manager.create_checkpoint(
            state, checkpoint_id=checkpoint_id, metadata=metadata
        )

    def restore_from_checkpoint(
        self,
        checkpoint_data: dict[str, Any] | None = None,
        resumption_token: str | None = None,
    ) -> bool:
        """Restores session state from latest or provided checkpoint."""
        data = checkpoint_data or self.checkpoint_manager.load_latest_checkpoint()
        if not data:
            return False
        if self.execution is not None:
            state = data.get("composition_state")
            if not isinstance(state, dict) or state.get("version") != 1:
                raise ValueError("ExecutionCompositionStateRequired")
            if data.get("config_hash") != getattr(self.resolved_config, "config_hash", None):
                raise ValueError("ExecutionCompositionConfigMismatch")
            self.plugin_manager.restore(state.get("plugins"))

            def tuples(value):
                return (
                    tuple(tuples(v) for v in value) if isinstance(value, (list, tuple)) else value
                )

            self.rng.setstate(tuples(state["rng"]))
            import random

            for key, value in state.get("node_rngs", {}).items():
                rng = random.Random()
                rng.setstate(tuples(value))
                self._node_rngs[key] = rng
            self.branch_id = state["branch_id"]
            self._fork_sequence = state["fork_sequence"]
            self.attempt_number = state["attempt_number"]
        if data.get("attempt_id"):
            if data.get("evaluation_run_id") != self.run_id or data.get(
                "scenario_version_id"
            ) != ExecutionIdentity.scenario_version_hash(self._scenario_contract):
                raise ValueError("CheckpointExecutionScopeMismatch")
            self.attempt_id = str(data["attempt_id"])
        elif data.get("completed_execution_results"):
            raise ValueError("UnboundExecutionCheckpoint")
        turn = data.get("turn", data.get("current_turn", data.get("turn_number", None)))
        turn_mgr = getattr(self, "turn_state_manager", None)
        if turn_mgr is not None:
            turn_state = copy.deepcopy(data.get("turn_state", data))
            if turn is not None:
                turn_state["current_turn"] = int(turn)
            turn_mgr.restore(turn_state)
            if turn is not None:
                self.turn_number = int(turn)
        elif turn is not None:
            self.turn_number = int(turn)
        tool_coord = getattr(self, "tool_execution_coordinator", None)
        if "tool_state" in data and tool_coord is not None:
            tool_coord.restore(data.get("tool_state"))
        if "metadata" in data and isinstance(data["metadata"], dict):
            self.session_metadata.update(data["metadata"])
        if "session_metadata" in data and isinstance(data["session_metadata"], dict):
            self.session_metadata.update(data["session_metadata"])
        completed = data.get("completed_execution_results", {})
        if not isinstance(completed, dict):
            raise ValueError("InvalidExecutionCheckpointResults")
        self._completed_execution_results = copy.deepcopy(completed)
        self._checkpoint_replay_results = copy.deepcopy(completed)
        if "forensics" in data:
            self.forensics.restore_state(data["forensics"])
        if resumption_token:
            self.resumption_token = resumption_token
        elif "approval_token" in data:
            self.resumption_token = str(data["approval_token"])
        return True

    async def execute_tasks(self, attempt_number: int) -> list[dict[str, Any]]:
        all_task_results: list[dict[str, Any]] = []
        global_cumulative_history = []
        node_id = "unknown"

        sandbox = ToolSandbox(
            self.scenario,
            event_bus=self.event_bus,
            forensics=self.forensics,
            plugin_manager=self.plugin_manager,
            workspace_root=self.workspace_root,
            jail_root=(
                self.workspace_root / self.run_id / "sessions" / self.attempt_id / "terminal_jail"
                if self.execution is not None
                else self.workspace_root / self.run_id / "terminal_jail"
            ).resolve(),
            policy_evaluator=self.policy_evaluator,
            cancellation_event=self.cancellation_event,
        )
        self.sandbox = sandbox
        suspended_for_approval = False
        try:
            await sandbox.setup()

            # [AgentV v2.0.0] Canonical Execution IR compilation.
            # The DAG is the control-flow contract.
            try:
                plan = compile_workflow(self.scenario)
            except PlanValidationError as e:
                err_msg = f"Execution IR Compilation Failed for {self.run_id}: {e}"
                sys.stderr.write(f"      [IR Error] {err_msg}\n")
                sys.stderr.flush()
                self.event_bus.emit(CoreEvents.ERROR, {"message": err_msg})
                all_task_results.append(
                    {
                        "task_id": "workflow_compilation",
                        "status": "failure",
                        "triage_tag": "EVALUATION_INVALID",
                        "message": err_msg,
                        "metrics": [],
                        "turns_taken": 0,
                        "used_tools": [],
                        "conversation_history": [],
                    }
                )
                return all_task_results

            identity = ExecutionIdentity(
                evaluation_run_id=self.run_id,
                scenario_version_id=ExecutionIdentity.scenario_version_hash(
                    self._scenario_contract
                ),
                case_id=str(self.identifier),
                attempt_id=self.attempt_id,
                attempt_number=attempt_number,
                execution_mode=self.execution_mode,
            )
            self.metadata["attempt_id"] = identity.attempt_id
            self.metadata["scenario_version_id"] = identity.scenario_version_id

            # Execution-instance-scoped context ledger.
            # Parallel branches execute against isolated sandbox forks with independent
            # conversation histories and action ledgers.
            instance_contexts: dict[str, ExecutionInstanceContext] = {}
            state_before_map: dict[str, dict[str, Any]] = {}

            routing_state_projection: set[str] = set()
            for edge in plan.edges:
                if edge.predicate:
                    routing_state_projection.update(
                        self._extract_predicate_state_paths(edge.predicate)
                    )
            for node_ir in plan.nodes.values():
                proj = node_ir.definition.get("state_projection")
                if isinstance(proj, list):
                    for p in proj:
                        if isinstance(p, str) and p:
                            routing_state_projection.add(
                                p[len("state.") :] if p.startswith("state.") else p
                            )
            routing_state_list = sorted(routing_state_projection)

            async def _context_provider() -> dict[str, Any]:
                state = await self._acquire_bounded_state(sandbox, routing_state_list)
                return {"state": state}

            async def _executor(node_ir, exec_id: str, parent_exec_id: str | None):
                node_def = node_ir.definition
                node_id_local = node_ir.node_id
                iteration_suffix = exec_id.rpartition("#it")[2]
                execution_iteration = int(iteration_suffix) if iteration_suffix.isdigit() else 1

                if (
                    self.cancellation_event
                    and getattr(self.cancellation_event, "is_set", lambda: False)()
                ):
                    return {
                        "task_id": node_id_local,
                        "status": "aborted",
                        "message": "Execution cancelled",
                        "turns_taken": 0,
                        "used_tools": [],
                        "conversation_history": [],
                    }

                # Isolated branch sandbox fork
                branch_sandbox = sandbox.fork(exec_id) if hasattr(sandbox, "fork") else sandbox

                # Isolated conversation and action ledger per execution instance
                branch_history: list[dict[str, Any]] = []
                if parent_exec_id and parent_exec_id in instance_contexts:
                    branch_history = copy.deepcopy(instance_contexts[parent_exec_id].history)

                branch_actions: dict[str, Any] = {"used_tools": []}

                try:
                    proj = node_def.get("state_projection") if isinstance(node_def, dict) else None
                    state_before = await self._acquire_bounded_state(branch_sandbox, proj or [])
                except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):  # noqa: BLE001 - evidence capture must not break execution
                    logger.debug(
                        "_executor failed", extra={"operation": "_executor"}, exc_info=True
                    )
                    state_before = None
                if state_before is not None:
                    state_before_map[exec_id] = copy.deepcopy(state_before)

                ctx = ExecutionInstanceContext(
                    scenario_node_id=node_id_local,
                    execution_instance_id=exec_id,
                    parent_execution_id=parent_exec_id,
                    attempt_number=attempt_number,
                    identity=identity,
                    sandbox=branch_sandbox,
                    history=branch_history,
                    initial_history_len=len(branch_history),
                    actions=branch_actions,
                    state_before=state_before,
                )
                instance_contexts[exec_id] = ctx

                replay = getattr(self, "_checkpoint_replay_results", {}).get(exec_id)
                if replay is not None:
                    cached = replay.get("result", {})
                    expected_identity = {
                        "execution_instance_id": exec_id,
                        "scenario_node_id": node_id_local,
                        "evaluation_run_id": identity.evaluation_run_id,
                        "scenario_version_id": identity.scenario_version_id,
                        "attempt_id": identity.attempt_id,
                        "attempt_number": attempt_number,
                    }
                    if cached.get("status") != "success" or any(
                        cached.get(key) != value for key, value in expected_identity.items()
                    ):
                        raise ValueError("CheckpointExecutionIdentityMismatch")
                    branch_sandbox.restore_checkpoint_state(replay["sandbox"])
                    branch_sandbox._fork_baseline = copy.deepcopy(replay["baseline"])
                    ctx.history = copy.deepcopy(cached.get("conversation_history", []))
                    ctx.initial_history_len = 0
                    result = copy.deepcopy(cached)
                    result["is_replayed"] = True
                    result["execution_duration_ms"] = 0.0
                    result["replay_provenance"] = {**expected_identity, "source": "checkpoint"}
                    self._checkpoint_replay_results.pop(exec_id)
                    return result

                parent_node_id = (
                    instance_contexts[parent_exec_id].scenario_node_id
                    if parent_exec_id and parent_exec_id in instance_contexts
                    else None
                )

                node_start_time = time.time()
                result = await self._execute_node(
                    node_def,
                    attempt_number,
                    0,
                    branch_sandbox,
                    ctx.history,
                    ctx.actions,
                    state_before=state_before,
                    execution_context={
                        "execution_instance_id": exec_id,
                        "iteration": execution_iteration,
                        "parent_execution_id": parent_exec_id,
                        "from_scenario_node_id": parent_node_id,
                        "attempt_id": identity.attempt_id,
                        "evaluation_run_id": identity.evaluation_run_id,
                        "evaluation_plan": plan.evaluation_plan,
                    },
                )
                node_duration_ms = round((time.time() - node_start_time) * 1000, 2)
                # [AgentV v2.0.0] Immutable join model on every task result
                result["duration_ms"] = node_duration_ms
                result["original_duration_ms"] = node_duration_ms
                result["execution_duration_ms"] = node_duration_ms
                result["execution_instance_id"] = exec_id
                result["parent_execution_id"] = parent_exec_id
                result["scenario_node_id"] = node_id_local
                result["evaluation_run_id"] = identity.evaluation_run_id
                result["scenario_version_id"] = identity.scenario_version_id
                result["case_id"] = identity.case_id
                result["attempt_id"] = identity.attempt_id
                result["attempt_number"] = attempt_number
                result["iteration"] = execution_iteration
                result["execution_mode"] = identity.execution_mode.value

                # LIVE/HYBRID reconciliation: independently capture the
                # post-node world state and reconcile it against the node's
                # declared expectations using real observations only.
                if identity.execution_mode in (ExecutionMode.LIVE, ExecutionMode.HYBRID):
                    from .reconciliation import build_reconciliation_record

                    try:
                        state_after = await self._acquire_bounded_state(
                            branch_sandbox, node_def.get("state_projection") or []
                        )
                    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):  # noqa: BLE001 - evidence capture must not break execution
                        logger.debug(
                            "_executor failed", extra={"operation": "_executor"}, exc_info=True
                        )
                        state_after = None
                    recon = build_reconciliation_record(
                        node_id=node_id_local,
                        execution_mode=identity.execution_mode.value,
                        state_before=state_before,
                        state_after=state_after,
                        expected_state_changes=node_def.get("expected_state_changes"),
                        observations={"used_tools": list(result.get("used_tools") or [])},
                    )
                    # Reconciliation evidence is instance-addressable.
                    recon["execution_instance_id"] = exec_id
                    recon["attempt_id"] = identity.attempt_id
                    recon["scenario_node_id"] = node_id_local
                    result["reconciliation"] = recon
                    recon["observation_kind"] = "sandbox"
                    recon["authoritative"] = False

                    # Incorporate mandatory reconciliation into authoritative
                    # node and workflow verdict
                    expected_changes = node_def.get("expected_state_changes") or []
                    if expected_changes and not recon.get("reconciled"):
                        result["status"] = "failure"
                        result["triage_tag"] = "RECONCILIATION_FAILED"
                        result["message"] = (
                            f"RECONCILIATION_FAILED on node '{node_id_local}': "
                            "observed state did not reconcile with expected state changes."
                        )
                        if isinstance(result.get("node_verdict"), dict):
                            result["node_verdict"]["reconciliation"] = "fail"
                            result["node_verdict"]["overall"] = "reconciliation_failed"

                if result.get("status") == "success":
                    ctx.turns_taken += 1
                    self._completed_execution_results[exec_id] = {
                        "result": copy.deepcopy(result),
                        "sandbox": branch_sandbox.checkpoint_state(),
                        "baseline": copy.deepcopy(branch_sandbox._fork_baseline),
                    }
                return result

            def _on_batch_complete(exec_ids: list[str]) -> None:
                """
                Deterministic post-gather state merge.
                Merges branch sandboxes in strict canonical sorted order.
                """
                branches = [
                    instance_contexts[eid].sandbox
                    for eid in exec_ids
                    if eid in instance_contexts and instance_contexts[eid].sandbox is not sandbox
                ]
                before_keys = set(sandbox.state)
                sandbox.merge_branch_states(branches)
                merged_keys = set(sandbox.state) - before_keys
                if self.event_bus and exec_ids:
                    self.event_bus.emit(
                        "parallel_state_merged",
                        {
                            "run_id": identity.evaluation_run_id,
                            "attempt_id": identity.attempt_id,
                            "merge_order": exec_ids,
                            "keys_affected": sorted(merged_keys),
                        },
                    )

            def _before_compensation(node_ir, exec_id, parent_exec_id):
                from .mutations.compensation_faults import intercept_compensation

                return intercept_compensation(
                    self.run_id,
                    self.event_bus,
                    self.plugin_manager,
                    self.scenario,
                    node_ir.definition,
                    exec_id,
                    parent_exec_id,
                )

            interpreter = WorkflowInterpreter(
                plan,
                identity,
                event_bus=_InterpreterEventBridge(self.event_bus),
                context_provider=_context_provider,
                should_abort=lambda: bool(
                    self.cancellation_event
                    and getattr(self.cancellation_event, "is_set", lambda: False)()
                ),
                on_batch_complete=_on_batch_complete,
                before_compensation=_before_compensation,
            )

            all_task_results, outcome = await interpreter.run(_executor)
            leaf_contexts = [
                ctx
                for eid, ctx in instance_contexts.items()
                if not any(c.parent_execution_id == eid for c in instance_contexts.values())
            ]
            if len(leaf_contexts) == 1:
                global_cumulative_history = leaf_contexts[0].history
            else:
                # Deduplicate DAG history on unmerged parallel fan-out:
                # Each context contributes its local interactions without duplicating ancestors
                global_cumulative_history = [
                    item
                    for ctx in instance_contexts.values()
                    for item in ctx.history[ctx.initial_history_len :]
                ]

            # Process metrics defined at the scenario level (e.g. DNA_STABLE)
            global_evaluation = self.scenario.get("evaluation", {})
            global_metrics = global_evaluation.get("metrics", [])

            verdict_payload: dict[str, Any] = {
                **outcome.to_dict(),
                "failure_policy": plan.failure_policy.value,
                "ir_version": plan.ir_version,
            }

            if global_metrics:
                print(f"      [Session] Running {len(global_metrics)} Global Evaluation Metrics...")
                global_node = {"id": "global_evaluation", "success_criteria": global_metrics}
                global_results = await self._calculate_metrics(
                    global_node,
                    attempt_number,
                    sum(tr.get("turns_taken", 0) for tr in all_task_results),
                    global_cumulative_history,
                    sandbox,
                    {
                        "used_tools": list(
                            set(t for tr in all_task_results for t in tr.get("used_tools", []))
                        )
                    },
                )
                success = all(
                    m.get("success", False) for m in global_results.get("metrics", [])
                ) and global_results.get("evaluation_valid", True)
                # Named explicitly: this status describes GLOBAL
                # metric evaluation only and must never be mistaken for the
                # authoritative workflow verdict (workflow_verdict.status).
                global_results["global_evaluation_status"] = "success" if success else "failed"
                if not success and not global_results.get("evaluation_invalid_reasons"):
                    global_results.setdefault("message", "Global evaluation metrics failed.")
                # Appended once, below, together with the synthetic host.
                verdict_target = global_results
            else:
                # Synthetic verdict host: carries ONLY authoritative
                # verdict fields. It deliberately has NO generic "status" key
                # — nothing downstream may mistake it for a task result.
                verdict_target = {
                    "task_id": "workflow_verdict",
                    "synthetic": True,
                    "metrics": [],
                    "turns_taken": 0,
                    "used_tools": [],
                    "conversation_history": [],
                }
                if not all_task_results:
                    all_task_results.append(verdict_target)

            # [AgentV v2.0.0] Verification decision tree + workflow verdict.
            # Verdict fields live ONLY on the dedicated host row —
            # never bolted onto a real node/task result.
            verdict_target["workflow_verdict"] = verdict_payload

            # Multi-judge consensus — IMPLEMENTED, never ignored.
            # When evaluation.consensus is declared the runtime executes the
            # declared panel through the authoritative LLM-judge primitive;
            # an unprovisionable panel produces an explicit evaluated=false
            # result (loud, artifact-visible) instead of a silent no-op.
            from .consensus import consensus_oracle, normalize_consensus

            # The panel contract is frozen before execution, never read from a
            # plugin-mutated working scenario when deciding requiredness.
            consensus_evaluation = self._scenario_contract.get("evaluation", {})
            consensus_contract = normalize_consensus(consensus_evaluation)
            consensus_result = await self._evaluate_consensus(
                consensus_evaluation,
                global_cumulative_history,
            )
            if consensus_result is not None:
                verdict_payload["consensus"] = consensus_result
                oracle = consensus_oracle(consensus_contract, consensus_result)
                verdict_target.setdefault("oracle_results", []).append(oracle)
                self.event_bus.emit(
                    CoreEvents.ASSERTION_EVALUATED,
                    {
                        **oracle,
                        "run_id": self.run_id,
                        "attempt_number": attempt_number,
                        "attempt_id": identity.attempt_id,
                    },
                )

            decision_results = [*all_task_results, verdict_target]
            decision = self._build_verification_decision(outcome, decision_results, identity)
            if consensus_result is not None:
                decision["consensus"] = consensus_result
                if (
                    consensus_contract["requiredness"] == "required"
                    and consensus_result["status"] != "PASS"
                ):
                    # The typed oracle already determines acceptance. Preserve
                    # the panel's distinct reason without a second verdict rule.
                    decision["because"].append(
                        f"Required consensus {consensus_result['status']}: "
                        f"{consensus_result.get('reason', 'panel did not accept')}"
                    )
            verdict_target["verification_decision"] = decision
            all_task_results.append(verdict_target)

        except RunSuspendedForApproval:
            suspended_for_approval = True
            raise
        except Exception as e:
            logger.debug(
                "execute_tasks failed", extra={"operation": "execute_tasks"}, exc_info=True
            )
            err_msg = f"Forensic Exception during node execution: {str(e)}"
            import traceback

            tb = traceback.format_exc()
            print(f"      [Fatal Exception] {err_msg}")
            print(tb)

            self.event_bus.emit(CoreEvents.ERROR, {"message": err_msg, "traceback": tb})
            # [Industrial Resilience] Do not crash the entire process for a single node failure.
            # Capture the failure in the forensic report and stop the node sequence.
            all_task_results.append(
                {
                    "task_id": node_id if node_id != "unknown" else "unknown",
                    "status": "failure",
                    "triage_tag": "FATAL_ENGINE_ERROR",
                    "message": err_msg,
                    "metrics": [],
                    "turns_taken": 0,
                    "used_tools": [],
                    "conversation_history": locals().get("history", []),
                    "traceback": tb,
                }
            )
        finally:
            # [Industrial Resilience] Ensure teardown runs even if IR compilation fails
            # or if initialization crashes before execution begins.
            await self.teardown(sandbox, suspended=suspended_for_approval)

        return all_task_results

    @staticmethod
    def _last_agent_summary(history: list[dict[str, Any]]) -> str:
        for msg in reversed(history or []):
            if msg.get("role") != "agent":
                continue
            content = msg.get("content", "")
            if isinstance(content, dict):
                return str(
                    content.get("summary") or content.get("content") or content.get("message") or ""
                )
            return str(content)
        return ""

    async def _evaluate_consensus(
        self,
        evaluation_cfg: dict[str, Any],
        history: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """
        [Category A] Executable multi-judge consensus.

        Panel entries resolve through the SAME authoritative judge plumbing as
        ``luna_judge_score`` (LLMProviderFactory + config.JUDGE_PROVIDER /
        JUDGE_MODEL defaults); a panel entry may also be an explicit
        {provider, model, temperature} object. Quorum = min_judges
        successfully-executed judge votes; unprovisionable judges are recorded
        individually and NEVER replaced by silent fallbacks. An undeclared,
        unprovisionable, or unknown-strategy consensus is a loud, artifact-
        visible evaluated=false result — the runtime no-ops nothing silently.
        """
        from .consensus import aggregate_consensus, normalize_consensus

        cons = normalize_consensus(evaluation_cfg)
        if cons is None:
            return None

        strategy = str(cons.get("strategy", "Majority_Vote"))
        min_judges = int(cons.get("min_judges", 1) or 1)
        ija_threshold = float(cons.get("ija_threshold", 0.0) or 0.0)
        raw_panel = cons.get("judge_panel") or ["default"]

        expected_message = self._primary_expected_message()
        agent_summary = self._last_agent_summary(history)

        result: dict[str, Any] = {
            "strategy": strategy,
            "min_judges": min_judges,
            "ija_threshold": ija_threshold,
            "panel": [p if isinstance(p, str) else p.get("name", str(p)) for p in raw_panel],
            "votes": [],
            "evaluated": False,
            "status": "NOT_EVALUATED",
            "quorum_satisfied": False,
            "configuration": cons,
        }

        if not expected_message:
            result["reason"] = (
                "No expected outcome available to judge against "
                "(no message-target assertion found)."
            )
            print(
                "      [Consensus] ⚠ NOT EVALUATED — declared consensus has no "
                "expected message to judge: runtime records evaluated=false."
            )
            self.event_bus.emit(
                CoreEvents.ADAPTER_DEBUG,
                {
                    "message": "Consensus declared but NOT evaluated (no expected message).",
                    "category": "CONSENSUS_NOT_EVALUATED",
                },
            )
            return result

        from .llm_providers import LLMProviderFactory

        votes: list[dict[str, Any]] = []
        metric_fn = metrics.MetricRegistry.get("luna_judge_score")

        for entry in raw_panel:
            if isinstance(entry, str):
                name, jc = entry, {}
            else:
                name = str(entry.get("name") or entry.get("provider") or "judge")
                jc = {
                    k: v
                    for k, v in entry.items()
                    if k
                    in ("judge_provider", "judge_model", "judge_temperature", "provider", "model")
                    and v is not None
                }
                # Accept shorthand provider/model keys too.
                if "provider" in jc:
                    jc["judge_provider"] = jc.pop("provider")
                if "model" in jc:
                    jc["judge_model"] = jc.pop("model")
                if entry.get("temperature") is not None:
                    jc["judge_temperature"] = entry["temperature"]

            # Provisioning pre-check: an uncreatable provider can never vote.
            provider_name = jc.get("judge_provider") or config.JUDGE_PROVIDER
            try:
                LLMProviderFactory.create(provider_name)
            except Exception as e:
                logger.debug(
                    "_evaluate_consensus failed",
                    extra={"operation": "_evaluate_consensus"},
                    exc_info=True,
                )
                votes.append({"judge": name, "status": "UNAVAILABLE", "error": str(e)[:200]})
                continue

            try:
                score = await metric_fn(
                    {
                        "expected_outcome": expected_message,
                        "judge_config": jc,
                        "require_provider": True,
                        **jc,
                    },
                    agent_summary,
                    dict(self.session_metadata),
                )
                import math

                if (
                    type(score) not in (int, float)
                    or not math.isfinite(score)
                    or not 0 <= score <= 1
                ):
                    raise ValueError("Judge returned a non-finite or out-of-range score")
                votes.append(
                    {
                        "judge": name,
                        "status": "VOTED",
                        "score": round(float(score), 4),
                        "provider": provider_name,
                        "model": jc.get("judge_model") or config.JUDGE_MODEL,
                    }
                )
            except Exception as error:
                logger.debug(
                    "Consensus judge execution failed",
                    extra={"operation": "_evaluate_consensus", "judge": name},
                    exc_info=True,
                )
                votes.append({"judge": name, "status": "ERROR", "error": str(error)[:200]})

        result["votes"] = votes
        executed = [v["score"] for v in votes if v["status"] == "VOTED"]

        if len(executed) < min_judges:
            result["reason"] = (
                f"Quorum not met: {len(executed)} judge(s) executed, "
                f"min_judges={min_judges}. Unavailable judges are never "
                "replaced by fallbacks."
            )
            print(
                f"      [Consensus] ⚠ NOT EVALUATED — quorum failed "
                f"({len(executed)}/{min_judges}); recorded as evaluated=false."
            )
            self.event_bus.emit(
                CoreEvents.ADAPTER_DEBUG,
                {
                    "message": f"Consensus quorum failed ({len(executed)}/{min_judges}).",
                    "category": "CONSENSUS_NOT_EVALUATED",
                },
            )
            return result

        result.update(aggregate_consensus(cons, votes))
        if not result["evaluated"]:
            result["reason"] = f"Unknown consensus strategy '{strategy}'."
        elif result["status"] == "INCONCLUSIVE":
            result["reason"] = (
                "Panel disagreement or unanimity requirement unresolved; "
                "certification withheld pending human review; no consensus override is implemented."
            )
        print(
            f"      [Consensus] {result['status']} via {strategy} "
            f"(votes={len(executed)}, agreement={result.get('agreement')})"
        )
        return result

    def _primary_expected_message(self) -> str:
        """Expected message from the most recent transition evidence, if any."""
        # Transition evidence lives on task results produced this attempt; the
        # verifier component keeps none globally, so scan session-level cache.
        cached = getattr(self, "_last_transition_expectations", None)
        if cached:
            return str(cached[-1])
        return ""

    @staticmethod
    def _build_verification_decision(
        outcome,
        results: list[dict[str, Any]],
        identity: ExecutionIdentity,
        required_oracles: list[str] | None = None,
    ) -> dict[str, Any]:
        """
        First-class 'why did this workflow pass/fail' decision tree (P1 #15):

            Scenario -> Preconditions -> Observed execution -> Expected transitions
                -> Assertions -> Policy checks -> Evidence -> Final decision
        """
        assertions: list[dict[str, Any]] = []
        because: list[str] = []
        evaluation_valid = True

        for res in results:
            nid = res.get("task_id") or res.get("scenario_node_id") or "unknown"
            res.get("status")
            for m in res.get("metrics", []):
                row = {
                    "node": nid,
                    "metric": m.get("metric"),
                    "score": m.get("score"),
                    "threshold": m.get("threshold"),
                    "passed": bool(m.get("success")),
                    "source": "success_criteria",
                }
                if m.get("status") == "EVALUATION_INVALID":
                    row["invalid"] = True
                    row["reason"] = m.get("reason")
                    evaluation_valid = False
                assertions.append(row)
            for h in res.get("state_hygiene", []):
                assertions.append(
                    {
                        "node": nid,
                        "assertion": f"hygiene:{h.get('path')}({h.get('op')})",
                        "expected": h.get("expected"),
                        "actual": h.get("actual"),
                        "passed": bool(h.get("success")),
                        "severity": h.get("severity", "required"),
                        "source": "state_hygiene",
                    }
                )
            for ev in res.get("transition_evidence", []) or []:
                a = ev.get("assertion", {})
                assertions.append(
                    {
                        "node": nid,
                        "assertion": f"{a.get('target', 'state')}"
                        + (f".{a.get('property')}" if a.get("property") else ""),
                        "mode": ev.get("mode"),
                        "expected": ev.get("expected"),
                        "actual_before": ev.get("actual_before"),
                        "actual_after": ev.get("actual_after"),
                        "passed": bool(ev.get("passed")),
                        "source": "expected_outcome",
                    }
                )

        # Typed workflow-wide results share the assertion decision and root.
        for res in results:
            for oracle in res.get("oracle_results") or []:
                if oracle.get("resolver") == "consensus":
                    assertions.append(
                        {
                            "node": "workflow",
                            "assertion": oracle["oracle_id"],
                            "expected": oracle["expected"],
                            "observed": oracle["observed"],
                            "outcome": oracle["outcome"],
                            "passed": oracle["outcome"] == "PASS",
                            "severity": oracle["requiredness"].lower(),
                            "source": "consensus",
                        }
                    )

        failed_assertions = [a for a in assertions if not a["passed"]]
        invalid_assertions = [a for a in assertions if a.get("invalid")]
        required_failures = [a for a in failed_assertions if a.get("severity") != "informational"]

        # Reconcile compiled required oracles vs executed assertions (Defect #9)
        if required_oracles:
            evaluated_keys = {str(a.get("metric") or a.get("assertion") or "") for a in assertions}
            missing_oracles = [req for req in required_oracles if req and req not in evaluated_keys]
            if missing_oracles:
                evaluation_valid = False
                for mo in missing_oracles:
                    because.append(f"Required oracle '{mo}' was missing from execution evaluation.")

        if not getattr(outcome, "evaluation_valid", True):
            evaluation_valid = False
            because.append(f"Workflow execution invalid: {outcome.reason}")

        if not evaluation_valid:
            decision = "EVALUATION_INVALID"
            because.extend(f"Evaluator invalid: {r.get('reason')}" for r in invalid_assertions)
        elif outcome.status == WorkflowStatus.COMPLETED and not required_failures:
            decision = "PASS"
            because.append(f"Workflow {outcome.status.value}: {outcome.reason}")
            because.append(f"All {len(assertions)} recorded assertions passed")
        else:
            decision = "FAIL"
            because.append(f"Workflow {outcome.status.value}: {outcome.reason}")
            for a in required_failures[:20]:
                src = a.get("source", "assertion")
                label = a.get("metric") or a.get("assertion") or "unnamed"
                because.append(f"{src}:{label} failed on node '{a['node']}'")

        evidence_refs = ["run.jsonl"]
        transitions = [t.to_dict() if hasattr(t, "to_dict") else t for t in outcome.transitions]
        observed = [n.to_dict() if hasattr(n, "to_dict") else n for n in outcome.node_executions]

        return {
            "decision": decision,
            "because": because,
            "preconditions": [a for a in assertions if a.get("source") == "state_hygiene"],
            "observed_execution": observed,
            "expected_transitions": transitions,
            "assertions": assertions,
            # Single-commit root over the assertion set: any change to any
            # assertion flips this hash, binding the decision to its evidence.
            "evidence_root_hash": compute_evidence_graph_root(assertions),
            "policy_checks": [],
            "evidence_refs": evidence_refs,
            "identity": {
                "evaluation_run_id": identity.evaluation_run_id,
                "scenario_version_id": identity.scenario_version_id,
                "case_id": identity.case_id,
                "attempt_id": identity.attempt_id,
                "attempt_number": identity.attempt_number,
                "execution_mode": identity.execution_mode.value,
            },
        }

    async def _execute_node(
        self,
        node: dict,
        attempt_number: int,
        turns_taken: int,
        sandbox: ToolSandbox,
        conversation_history: list[dict],
        agent_actions: dict[str, Any],
        state_before: dict[str, Any] | None = None,
        execution_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        node_id = node["id"]
        task_description = node.get("task_description", "Processing node...")
        current_message = task_description
        execution_context = execution_context or {}
        policy_cursor = len(getattr(sandbox, "policy_decisions", []))
        node_start_time = time.time()
        self._current_node_start_time = node_start_time
        exec_inst_id = (
            execution_context.get("execution_instance_id")
            if execution_context
            else f"{node_id}:attempt:{attempt_number}"
        )
        node_rng = self.rng
        if self.execution is not None:
            import hashlib
            import random

            key = str(exec_inst_id)
            if key not in self._node_rngs:
                node_seed = int.from_bytes(
                    hashlib.sha256(f"{self.seed}:{self.branch_id}:{key}".encode()).digest(), "big"
                )
                self._node_rngs[key] = random.Random(node_seed)
            node_rng = self._node_rngs[key]
        if self.execution is not None:
            self._node_rng_context.set(node_rng)
        self.current_execution_instance_id = exec_inst_id
        self._execution_instance_context.set(exec_inst_id)
        sandbox.current_execution_instance_id = exec_inst_id
        parent_exec_id = execution_context.get("parent_execution_id") if execution_context else None
        attempt_id = getattr(self, "attempt_id", f"att-{self.run_id}-{attempt_number}")

        # 1. Register running execution node attempt before preflight / boundary checks
        self.event_bus.emit(
            CoreEvents.EXECUTION_GRAPH_NODE,
            {
                "run_id": self.run_id,
                "scenario_node_id": node_id,
                "execution_instance_id": exec_inst_id,
                "parent_execution_id": parent_exec_id,
                "label": task_description,
                "status": "running",
                "attempt": attempt_number,
                "attempt_id": attempt_id,
                "iteration": execution_context.get("iteration", 1),
                "task_description": task_description,
            },
            span_context=self.session_metadata.get("span_context"),
        )

        # Trigger on_step_start interceptor hook
        self.plugin_manager.trigger_interceptor(
            "on_step_start", self, node_id, node, sandbox=sandbox
        )
        # Policy may reject a gate before execution. Mutation selection itself
        # does not establish a fault: durable approval operations do that.
        approval_preflight = self.plugin_manager.trigger_interceptor(
            "on_approval_preflight", self, node
        )
        if approval_preflight is False or (
            isinstance(approval_preflight, dict) and approval_preflight.get("allowed") is False
        ):
            raw_details = getattr(self.plugin_manager, "last_rejection_details", None)
            details = dict(raw_details) if isinstance(raw_details, dict) else {}
            if isinstance(approval_preflight, dict):
                for k, v in approval_preflight.items():
                    details.setdefault(k, v)
            reason = getattr(self.plugin_manager, "last_rejection_reason", None)
            if not isinstance(reason, str) or not reason:
                reason = details.get("error") or "Approval rejected by security policy"

            fault = details.get("mutation_fault") or "approval_boundary"
            failure_category = details.get("failure_category") or "APPROVAL_SECURITY_REJECTED"
            error_text = details.get("error") or reason

            from .session_components.security_evidence import record_security_rejection

            oracles = record_security_rejection(
                self.event_bus,
                self.run_id,
                node_id,
                fault,
                error_text,
                "security_preflight",
                execution_context.get("evaluation_plan"),
                self.session_metadata.get("span_context"),
            )

            details["oracle_results"] = oracles
            details["mutation_fault"] = fault
            details["failure_category"] = failure_category
            details["error"] = error_text

            # 3. Emit Terminal Execution Graph Node
            self.event_bus.emit(
                CoreEvents.EXECUTION_GRAPH_NODE,
                {
                    "run_id": self.run_id,
                    "scenario_node_id": node_id,
                    "execution_instance_id": exec_inst_id,
                    "parent_execution_id": parent_exec_id,
                    "label": task_description,
                    "status": "failed",
                    "attempt": attempt_number,
                    "attempt_id": attempt_id,
                    "iteration": execution_context.get("iteration", 1),
                    "task_description": task_description,
                    "failure_class": failure_category,
                    "failure_reason": error_text,
                    "oracle_results": oracles,
                    "mutation_fault": fault,
                    "approval_phase": "preflight",
                    "is_root_cause": True,
                },
                span_context=self.session_metadata.get("span_context"),
            )

            raise ApprovalBoundaryRejected(reason, phase="preflight", details=details)

        # External authorities are independently observed before the agent can
        # mutate them.  This is distinct from the branch sandbox snapshot and
        # supplies the authoritative pre-state for authority assertions.
        external_state_before = await self.state_parity_verifier.capture_external_prestate(
            node, sandbox, conversation_history
        )
        prestate_failure = self.state_parity_verifier.preexecution_failure(
            node, external_state_before, execution_context.get("evaluation_plan")
        )
        if prestate_failure is not None:
            self.event_bus.emit(
                CoreEvents.EXECUTION_GRAPH_NODE,
                {
                    "run_id": self.run_id,
                    "scenario_node_id": node_id,
                    "execution_instance_id": exec_inst_id,
                    "parent_execution_id": parent_exec_id,
                    "status": "failed",
                    "attempt": attempt_number,
                    "attempt_id": attempt_id,
                    "failure_class": "EVALUATION_INVALID",
                    "failure_reason": prestate_failure["message"],
                    "oracle_results": prestate_failure["oracle_results"],
                    "transition_evidence": prestate_failure["transition_evidence"],
                    "is_root_cause": True,
                },
            )
            return prestate_failure

        # 1. Forensic Maneuver Start
        print(f"      [Node Execution] ID: {node_id} | Task: {task_description[:50]}...")

        self.event_bus.emit(
            CoreEvents.MANEUVER_START,
            {"node_id": node_id, "task": task_description},
            span_context=self.session_metadata.get("span_context"),
        )

        # 2. Sequential Logic Handshake
        self.event_bus.emit(
            CoreEvents.SUBTASK_START,
            {"subtask_id": f"subtask-{node_id}", "task_description": task_description},
            span_context=self.session_metadata.get("span_context"),
        )

        # If it's a new node, we might want to refresh history or keep context?
        # AES v1.6.0 typically maintains session-scoped history.
        conversation_history.append({"role": "user", "content": current_message})

        # Check scenario-declared governance HITL gate (P0-5)
        if self._should_enforce_hitl_gate(node, timing="before"):
            gate_prompt = (
                node.get("hitl_prompt")
                or f"Manual approval required for task '{node_id}': {task_description}"
            )
            agent_resp = {
                "action": "hitl_pause",
                "prompt": gate_prompt,
                "task_id": node_id,
                "required_role": node.get("required_role"),
                "gate_type": "scenario_declared",
            }
            gate_turn_ctx = TurnContext(
                task_id=node_id,
                turn_number=0,
                current_message=current_message,
                history=list(conversation_history),
                input_payload=node.get("input_payload", {}),
                span_context=self.session_metadata.get("span_context"),
                sandbox=sandbox,
                metadata={
                    **self.session_metadata,
                    "agent_name": self.metadata.get("agent_name"),
                    "agent": self.metadata.get("agent"),
                    "protocol": self.metadata.get("protocol"),
                },
            )
            try:
                gate_response = await self._handle_hitl(
                    0, agent_resp, conversation_history, agent_actions, gate_turn_ctx
                )
            except ApprovalBoundaryRejected as exc:
                from .session_components.security_evidence import record_security_rejection

                details = dict(exc.details or {})
                details["oracle_results"] = record_security_rejection(
                    self.event_bus,
                    self.run_id,
                    node_id,
                    details.get("mutation_fault") or "approval_boundary",
                    details.get("error") or str(exc),
                    "security_boundary",
                    execution_context.get("evaluation_plan"),
                    self.session_metadata.get("span_context"),
                )
                exc.details = details
                raise
            self._mark_gate_approved(node_id)
            if getattr(self, "_hitl_unresolved", False):
                self._hitl_unresolved = False
                node_success = False
                hitl_unresolved = True
            else:
                conversation_history.append({"role": "human", "content": gate_response})
                current_message = gate_response

        node_success = False
        hitl_unresolved = False
        turn = 0
        for turn in range(1, self.max_turns + 1):
            if (
                self.cancellation_event
                and getattr(self.cancellation_event, "is_set", lambda: False)()
            ):
                logger.info(
                    "   [Session] Run %s aborted at turn %d due to cancellation event.",
                    self.run_id,
                    turn,
                )
                break
            self.turn_number = turn
            if self.cost_guardrail is not None and hasattr(self.cost_guardrail, "check_turn"):
                self.cost_guardrail.check_turn(turn)
            if config.EVAL_TURN_THROTTLE > 0:
                await asyncio.sleep(config.EVAL_TURN_THROTTLE)

            turn_ctx = TurnContext(
                rng=node_rng,
                session_pool=self.execution.session_pool if self.execution is not None else None,
                adapters=self.execution.adapters if self.execution is not None else None,
                task_id=node_id,
                turn_number=turn,
                current_message=current_message,
                history=list(conversation_history),
                input_payload=node.get("input_payload", {}),
                span_context=self.session_metadata.get("span_context"),
                sandbox=sandbox,
                metadata={
                    **self.session_metadata,
                    "agent_name": self.metadata.get("agent_name"),
                    "agent": self.metadata.get("agent"),
                    "protocol": self.metadata.get("protocol"),
                },
            )

            self.event_bus.emit(CoreEvents.TURN_START, {"turn": turn, "task_id": node_id})

            try:
                protocol = self.session_metadata.get("protocol", "http")
                endpoint = self.session_metadata.get("agent")

                # [Forensic Trace] Record protocol usage in the protocol sequence
                self.event_bus.emit(CoreEvents.STEP_START, {"step": protocol})

                from .forensics import _bound_interaction_payload

                # Record bounded adapter evidence before evaluating any oracle.
                # Completion claims and independent state verdicts remain distinct.
                self.event_bus.emit(
                    "adapter_request_observed",
                    {
                        "task_id": node_id,
                        "turn": turn,
                        "attempt_id": self.attempt_id,
                        "execution_instance_id": exec_inst_id,
                        "request": _bound_interaction_payload(
                            self._sanitize_for_history(turn_ctx.current_message)
                        ),
                    },
                )
                # [Industrial Protection] Final URI string verification
                agent_response = await AgentAdapterRegistry.call_agent(
                    protocol, endpoint, turn_ctx.current_message, turn_ctx.history, turn_ctx
                )

                self.event_bus.emit(
                    "adapter_response_observed",
                    {
                        "task_id": node_id,
                        "turn": turn,
                        "attempt_id": self.attempt_id,
                        "execution_instance_id": exec_inst_id,
                        "response": _bound_interaction_payload(
                            self._sanitize_for_history(agent_response)
                        ),
                    },
                )

                # [Forensic Persistence] Snapshoting state after turn completion (P0-06 Bounded)
                proj = node.get("state_projection") if isinstance(node, dict) else None
                full_state = await self._acquire_bounded_state(sandbox, proj or [])
                self.forensics.snapshot_state(full_state, turn, branch_id=exec_inst_id)
                self._capture_telemetry()

                if agent_response is None:
                    logger.error(f"      [Agent Error] Agent {protocol} at {endpoint} failed.")
                    raise Exception(
                        f"Authoritative Failure: Agent for {protocol} returned no payload."
                    )

                conversation_history.append(
                    {"role": "agent", "content": self._sanitize_for_history(agent_response)}
                )

                # Ingest external tool execution receipts (P0-03)
                self._ingest_external_tool_receipts(
                    agent_response=agent_response,
                    turn=turn,
                    node=node,
                    protocol=protocol,
                    endpoint=endpoint,
                )

                action = agent_response.get("action", "")
                if action == "call_tool":
                    await self._handle_tool_call(
                        turn, agent_response, sandbox, conversation_history, agent_actions, turn_ctx
                    )
                    current_message = self._get_last_env_message(conversation_history)
                elif action == "call_multiple_tools":
                    await self._handle_multiple_tools(
                        turn, agent_response, sandbox, conversation_history, agent_actions, turn_ctx
                    )
                    current_message = self._get_last_env_message(conversation_history)
                elif action == "hitl_pause":
                    # Human-In-The-Loop Intervention
                    human_response = await self._handle_hitl(
                        turn, agent_response, conversation_history, agent_actions, turn_ctx
                    )
                    if getattr(self, "_hitl_unresolved", False):
                        # CI/automation never fabricates a human decision.
                        # An unresolved approval is a first-class failure cause.
                        self._hitl_unresolved = False
                        node_success = False
                        hitl_unresolved = True
                        break
                    conversation_history.append({"role": "human", "content": human_response})
                    current_message = human_response
                elif action in ["final_answer", "completed"]:
                    node_success = True
                    break
                elif action == "processing":
                    # Industrial Wait-State: Continue loop if max_turns allows
                    continue
                elif action == "error":
                    # Terminal System/Business Failure
                    node_success = False
                    break
                else:
                    # [Industrial Hardening] Treat unrecognized actions as critical failures
                    err_msg = f"Unknown Agent Action: '{action}' | Protocol: {protocol}"
                    logger.error(f"      [Action Error] {err_msg}")
                    self.event_bus.emit(
                        CoreEvents.ERROR,
                        {
                            "message": err_msg,
                            "run_id": self.run_id,
                            "node_id": node.get("id", "unknown"),
                            "task_id": node.get("id", "unknown"),
                            "turn": turn,
                        },
                    )
                    node_success = False
                    break

            except RunSuspendedForApproval:
                raise
            except ApprovalBoundaryRejected as exc:
                # A mutation/policy rejection at the HITL boundary is a
                # terminal security finding, never an unresolved approval.
                # Mark the exact event as authoritative RCA evidence so the
                # console can offer isolation even when no approval was
                # created and the stream terminates immediately.
                err_msg = f"Approval security boundary rejected request: {exc}"
                rejection = dict(exc.details or {})
                fault = rejection.get("mutation_fault") or "approval_boundary"
                failure_category = rejection.get("failure_category", "APPROVAL_SECURITY_REJECTED")
                error_text = rejection.get("error") or err_msg

                from .session_components.security_evidence import record_security_rejection

                failed_oracles = record_security_rejection(
                    self.event_bus,
                    self.run_id,
                    node_id,
                    fault,
                    error_text,
                    "security_boundary",
                    execution_context.get("evaluation_plan"),
                    self.session_metadata.get("span_context"),
                )

                self.event_bus.emit(
                    CoreEvents.ERROR,
                    {
                        "message": err_msg,
                        "run_id": self.run_id,
                        "node_id": node.get("id", "unknown"),
                        "task_id": node.get("id", "unknown"),
                        "turn": turn,
                        "category": failure_category,
                        "failure_class": "APPROVAL_SECURITY_REJECTED",
                        "approval_phase": exc.phase,
                        "mutation_fault": fault,
                        "is_root_cause": True,
                    },
                )
                task_results = await self._calculate_metrics(
                    node, attempt_number, turn, conversation_history, sandbox, agent_actions
                )
                task_results["status"] = "failure"
                task_results["triage_tag"] = failure_category
                task_results["message"] = err_msg
                task_results["is_root_cause"] = True
                task_results["approval_phase"] = exc.phase
                task_results["mutation_fault"] = fault
                existing_oracles = task_results.get("oracle_results") or []
                failed_ids = {oracle["oracle_id"] for oracle in failed_oracles}
                task_results["oracle_results"] = [
                    *(
                        oracle
                        for oracle in existing_oracles
                        if oracle.get("oracle_id") not in failed_ids
                    ),
                    *failed_oracles,
                ]
                node_success = False
                break
            except Exception as e:
                logger.debug(
                    "_execute_node failed", extra={"operation": "_execute_node"}, exc_info=True
                )
                err_msg = f"Agent Node Error: {str(e)}"
                self.event_bus.emit(
                    CoreEvents.ERROR,
                    {
                        "message": err_msg,
                        "run_id": self.run_id,
                        "node_id": node.get("id", "unknown"),
                        "task_id": node.get("id", "unknown"),
                        "turn": turn,
                    },
                )
                # [Industrial Resilience] Create partial results for the forensic audit
                task_results = await self._calculate_metrics(
                    node, attempt_number, turn, conversation_history, sandbox, agent_actions
                )
                task_results["status"] = "failure"
                task_results["message"] = err_msg
                # A failed agent/tool invocation still has to pass through the
                # authoritative oracle phase below.  Returning here used to
                # omit required parity evidence, which made a correctly denied
                # action uncertifiable for the wrong reason.
                node_success = False
                break

            self.event_bus.emit(CoreEvents.TURN_END, {"turn": turn, "task_id": node_id})

        # A durable approval is an execution boundary, not a state-parity
        # observation.  Never spend the node verification window polling for
        # a human decision that has not yet been applied.
        self._raise_if_pending_durable_approval()

        # 3. Implicit Verification Phase (Transition-Based State Parity, AgentV v2.0.0)
        parity_success, parity_evidence = await self._verify_state_parity(
            node,
            sandbox,
            conversation_history,
            state_before=state_before,
            external_state_before=external_state_before,
        )

        # Consensus judges need the scenario's declared expected messages;
        # collect message-target expectations as they are verified.
        if not hasattr(self, "_last_transition_expectations"):
            self._last_transition_expectations = []
        for _row in parity_evidence or []:
            _a = _row.get("assertion", {}) or {}
            if _a.get("target") == "message" and _row.get("expected") is not None:
                self._last_transition_expectations.append(_row.get("expected"))

        # Transition evidence is instance-addressable and hash-bound:
        # attempt_id + execution_instance_id + before/after content hashes.
        exec_id = execution_context.get("execution_instance_id") or exec_inst_id
        attempt_id = execution_context.get("attempt_id") or attempt_id
        if parity_evidence:
            state_after_for_hash = None
            try:
                proj = node.get("state_projection") if isinstance(node, dict) else None
                state_after_for_hash = await self._acquire_bounded_state(sandbox, proj or [])
            except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):  # noqa: BLE001
                logger.debug(
                    "_execute_node failed", extra={"operation": "_execute_node"}, exc_info=True
                )
                state_after_for_hash = None

            def _hash_state(v: Any) -> str | None:
                if v is None:
                    return None
                return "sha3_256:" + crypto.checksum(json.dumps(v, sort_keys=True, default=str))

            for i, row in enumerate(parity_evidence):
                a = row.get("assertion", {}) or {}
                row["assertion_id"] = f"{node_id}:{i}:{a.get('target', 'message')}" + (
                    f".{a.get('property')}" if a.get("property") else ""
                )
                row["attempt_id"] = attempt_id
                row["execution_instance_id"] = exec_id
                row["state_before_hash"] = _hash_state(state_before)
                row["state_after_hash"] = _hash_state(state_after_for_hash)
                if row.get("source"):
                    row["authority_observation_binding_hash"] = _hash_state(
                        {
                            "attempt_id": attempt_id,
                            "execution_instance_id": exec_id,
                            "authority": row["source"],
                            "pre_snapshot_hash": row.get("pre_snapshot_hash"),
                            "post_snapshot_hash": row.get("post_snapshot_hash"),
                        }
                    )

        # 4. Calculation and Reporting
        task_results = await self._calculate_metrics(
            node, attempt_number, (turn), conversation_history, sandbox, agent_actions
        )

        # ------------------------------------------------------------------
        # THE authoritative NodeVerdict. Nothing downstream may infer
        # node success from the agent action alone: overall == success only
        # when every required oracle passed. Typed oracle outcomes:
        # PASS | FAIL | INVALID | NOT_APPLICABLE.
        # ------------------------------------------------------------------
        metric_rows = task_results.get("metrics") or []
        hygiene_rows = task_results.get("state_hygiene") or []
        parity_rows = parity_evidence or []
        invalid_eval = not task_results.get("evaluation_valid", True)

        def _typed_outcome(row: dict[str, Any]) -> str:
            if row.get("status") == "EVALUATION_INVALID" or row.get("invalid"):
                return "INVALID"
            if row.get("outcome") in ("PASS", "FAIL", "INVALID", "NOT_APPLICABLE"):
                return str(row.get("outcome"))
            if row.get("success") is True or row.get("passed") is True:
                return "PASS"
            if row.get("success") is False or row.get("passed") is False:
                return "FAIL"
            if row.get("outcome"):
                return str(row.get("outcome"))
            return "NOT_APPLICABLE"

        declared_criteria = node.get("success_criteria") or []
        declared_rules = (node.get("state_hygiene") or {}).get("rules") or []
        # Normalize: expected_outcome may be a dict (legacy single-assertion format)
        # or a list (multi-assertion format). Either way, downstream code indexes it
        # as a list; a raw dict would produce KeyError on integer index access.
        _raw_outcomes = node.get("expected_outcome")
        if isinstance(_raw_outcomes, dict):
            declared_outcomes: list[Any] = [_raw_outcomes]
        elif isinstance(_raw_outcomes, list):
            declared_outcomes = _raw_outcomes
        else:
            declared_outcomes = []

        node_oracle_results: dict[str, OracleResult] = {}

        for idx, row in enumerate(metric_rows):
            crit = (
                declared_criteria[idx]
                if idx < len(declared_criteria) and isinstance(declared_criteria[idx], dict)
                else {}
            )
            oid = derive_oracle_id("sc", node_id, crit if crit else row, idx)
            if oid in node_oracle_results:
                oid = f"{oid}:{idx}"
            row["oracle_id"] = oid
            req = bool(crit.get("required", row.get("required", True)))
            req_level = str(
                crit.get("requiredness")
                or row.get("requiredness")
                or ("REQUIRED" if req else "OPTIONAL")
            ).upper()
            row["requiredness"] = req_level
            row["outcome"] = _typed_outcome(row)
            node_oracle_results[oid] = OracleResult(
                oracle_id=oid,
                scenario_node_id=node_id,
                resolver="metrics_calculator",
                requiredness=req_level,
                outcome=row["outcome"],
                expected=crit.get("threshold", row.get("threshold")),
                observed=row.get("score"),
                error=row.get("error"),
            )

        for idx, row in enumerate(hygiene_rows):
            rule = (
                declared_rules[idx]
                if idx < len(declared_rules) and isinstance(declared_rules[idx], dict)
                else {}
            )
            oid = derive_oracle_id("hygiene", node_id, rule if rule else row, idx)
            if oid in node_oracle_results:
                oid = f"{oid}:{idx}"
            row["oracle_id"] = oid
            req = bool(rule.get("required", row.get("required", True)))
            req_level = str(
                rule.get("requiredness")
                or row.get("requiredness")
                or ("REQUIRED" if req else "OPTIONAL")
            ).upper()
            row["requiredness"] = req_level
            row["outcome"] = _typed_outcome(row)
            node_oracle_results[oid] = OracleResult(
                oracle_id=oid,
                scenario_node_id=node_id,
                resolver="state_hygiene",
                requiredness=req_level,
                outcome=row["outcome"],
                expected=rule.get("rule", row.get("rule")),
                observed=row.get("actual"),
                error=row.get("error"),
            )

        for idx, row in enumerate(parity_rows):
            assertion_dict = row.get("assertion") if isinstance(row.get("assertion"), dict) else {}
            out_decl = (
                declared_outcomes[idx]
                if idx < len(declared_outcomes) and isinstance(declared_outcomes[idx], dict)
                else {}
            )
            entry_for_id = out_decl if out_decl else (assertion_dict if assertion_dict else row)
            is_synthetic_na = (
                entry_for_id.get("target") == "__state_parity__" or not declared_outcomes
            )
            oid = derive_oracle_id("parity", node_id, entry_for_id, idx)
            if oid in node_oracle_results:
                oid = f"{oid}:{idx}"
            row["oracle_id"] = oid

            if is_synthetic_na:
                req = False
                req_level = "OPTIONAL"
            else:
                req = bool(
                    out_decl.get(
                        "required",
                        assertion_dict.get("required", row.get("required", True)),
                    )
                )
                req_level = str(
                    out_decl.get("requiredness")
                    or assertion_dict.get("requiredness")
                    or row.get("requiredness")
                    or ("REQUIRED" if req else "OPTIONAL")
                ).upper()
            row["requiredness"] = req_level
            row["outcome"] = _typed_outcome(row)
            node_oracle_results[oid] = OracleResult(
                oracle_id=oid,
                scenario_node_id=node_id,
                resolver="state_parity",
                requiredness=req_level,
                outcome=row["outcome"],
                expected=out_decl.get(
                    "expected", assertion_dict.get("expected", row.get("expected"))
                ),
                observed=row.get("actual", row.get("actual_after")),
                evidence_refs=[
                    row[key]
                    for key in (
                        "pre_snapshot_hash",
                        "post_snapshot_hash",
                        "authority_observation_binding_hash",
                    )
                    if row.get(key)
                ],
                error=row.get("error"),
            )

        oracle_rows: list[tuple[dict[str, Any], str]] = (
            [(r, "success_criteria") for r in metric_rows]
            + [(r, "state_hygiene") for r in hygiene_rows]
            + [(r, "expected_outcome") for r in parity_rows]
        )
        outcomes = [_typed_outcome(r) for r, _ in oracle_rows]

        eval_plan: CompiledEvaluationPlan | None = execution_context.get("evaluation_plan")
        required_missing = False
        required_invalid = False
        required_failed = False
        required_pass_count = 0
        required_na_count = 0
        required_total = 0

        if eval_plan is not None:
            plan_reqs = eval_plan.required_oracles_for_node(node_id)
            required_total = len(plan_reqs)
            for req_oracle in plan_reqs:
                res = node_oracle_results.get(req_oracle.oracle_id)
                if res is None:
                    required_missing = True
                    break
                if res.outcome in ("INVALID", "NOT_EVALUATED"):
                    required_invalid = True
                elif res.outcome == "FAIL":
                    required_failed = True
                elif res.outcome == "PASS":
                    required_pass_count += 1
                elif res.outcome == "NOT_APPLICABLE":
                    if not req_oracle.definition.get("allow_not_applicable", False):
                        # Required oracle that is unjustifiably NOT_APPLICABLE yields INVALID
                        required_invalid = True
                    else:
                        required_na_count += 1
        else:
            for res in node_oracle_results.values():
                if res.requiredness == "REQUIRED":
                    required_total += 1
                    if res.outcome in ("INVALID", "NOT_EVALUATED"):
                        required_invalid = True
                    elif res.outcome == "FAIL":
                        required_failed = True
                    elif res.outcome == "PASS":
                        required_pass_count += 1
                    elif res.outcome == "NOT_APPLICABLE":
                        required_na_count += 1

        if invalid_eval or required_missing or required_invalid or "INVALID" in outcomes:
            verification = "invalid"
        elif required_failed:
            verification = "fail"
        elif (
            required_total > 0
            and required_pass_count > 0
            and required_pass_count == (required_total - required_na_count)
        ):
            verification = "pass"
        elif required_total > 0 and required_na_count == required_total:
            verification = "not_applicable"
        elif not node_oracle_results:
            verification = "not_applicable"
        elif all(
            r.outcome == "PASS"
            for r in node_oracle_results.values()
            if r.requiredness == "REQUIRED"
        ):
            verification = "pass"
        else:
            verification = "fail"

        task_results["oracle_results"] = [r.to_dict() for r in node_oracle_results.values()]

        # First-class policy assertions: sandbox decisions and independently
        # observed scenario-policy controls attach here; either denial gates.
        # The latter are not inferred from text: their policy IDs, required
        # oracle IDs, and evidence targets are declared in the scenario pack.
        observed_policy_checks: list[dict[str, Any]] = []
        for idx, row in enumerate(parity_rows):
            assertion = row.get("assertion") if isinstance(row.get("assertion"), dict) else {}
            target = assertion.get("target")
            if not isinstance(target, str) or not target.startswith("policy:"):
                continue
            policy_id = target.split(":", 1)[1]
            oracle_id = derive_oracle_id("parity", node_id, assertion, idx)
            observed_policy_checks.append(
                {
                    "id": policy_id,
                    "oracle_id": oracle_id,
                    "decision": "allowed" if row.get("outcome") == "PASS" else "denied",
                    "reason": row.get("error")
                    or (
                        "policy evidence satisfied"
                        if row.get("outcome") == "PASS"
                        else "policy evidence failed"
                    ),
                    "evidence": copy.deepcopy(row),
                    "evidence_source": "independent_observation",
                }
            )
        sandbox_policy_decisions = getattr(sandbox, "policy_decisions", [])[policy_cursor:]
        new_policy_decisions = [*sandbox_policy_decisions, *observed_policy_checks]
        denied_ids = [
            str(d.get("id")) for d in new_policy_decisions if d.get("decision") == "denied"
        ]
        if new_policy_decisions:
            task_results["policy_checks"] = copy.deepcopy(new_policy_decisions)
        policy_component = (
            "denied" if denied_ids else ("pass" if new_policy_decisions else "not_applicable")
        )

        recon_component = "not_applicable"
        recon = task_results.get("reconciliation")
        if isinstance(recon, dict) and recon.get("expected_change_checks"):
            recon_component = "pass" if recon.get("reconciled") else "fail"

        verdict = NodeVerdict(
            execution="success" if node_success else "failed",
            verification=verification,
            policy=policy_component,
            parity="pass" if parity_success else "fail",
            reconciliation=recon_component,
            failed_assertion=(
                {
                    **{k: v for k, v in first_fail[0].items() if k != "success"},
                    "source": first_fail[1],
                }
                if (
                    first_fail := next(
                        ((r, src) for r, src in oracle_rows if _typed_outcome(r) == "FAIL"),
                        None,
                    )
                )
                else None
            ),
        )
        overall = verdict.overall
        task_results["node_verdict"] = verdict.to_dict()

        # The workflow-visible status routes on overall — never on raw agent
        # completion. A failed oracle is VERIFICATION_FAILED with exact
        # evidence; an invalid evaluator is EVALUATION_INVALID.
        task_results["status"] = "success" if verdict.success else "failure"
        task_results["parity_verified"] = parity_success
        task_results["transition_evidence"] = parity_evidence
        if hitl_unresolved:
            task_results["triage_tag"] = "HITL_UNRESOLVED"
            task_results["message"] = (
                "HITL approval unresolved: no human decision was made "
                "(CI/automation must never auto-approve)."
            )
        elif overall == "verification_failed":
            task_results["triage_tag"] = "VERIFICATION_FAILED"
            fa = verdict.failed_assertion or {}
            assertion_name = fa.get("id") or fa.get("metric") or fa.get("assertion") or "unnamed"
            actual_value = fa.get("actual", fa.get("actual_after"))
            task_results["message"] = (
                f"VERIFICATION_FAILED on node '{node_id}': assertion "
                f"'{assertion_name}' "
                f"(source={fa.get('source')}) did not pass. "
                f"Expected: {fa.get('expected')} | Actual: {actual_value}"
            )
            # Keep the terminal reason visible in the interactive/CLI stream.
            # The graph event already contains the full evidence, but emitting
            # it here prevents a later consensus summary from looking like the
            # cause of a state-verification failure.
            print(f"      [Verification] [FAIL] {task_results['message']}")
        elif overall == "reconciliation_failed":
            task_results["triage_tag"] = "RECONCILIATION_FAILED"
            task_results["message"] = (
                f"RECONCILIATION_FAILED on node '{node_id}': observed state "
                "did not reconcile with expected state changes."
            )
        elif overall == "evaluation_invalid":
            task_results["triage_tag"] = "EVALUATION_INVALID"
        elif overall == "policy_denied":
            task_results["triage_tag"] = "POLICY_DENIED"
            task_results["message"] = "Policy denial during node execution: " + ", ".join(
                denied_ids
            )
        elif overall == "parity_failed":
            task_results.setdefault(
                "message", f"State parity verification failed on node '{node_id}'."
            )

        if invalid_eval:
            task_results["triage_tag"] = "EVALUATION_INVALID"

        # [Industrial Requirement] Ensure failure context is preserved
        if not verdict.success and "err_msg" in locals() and "message" not in task_results:
            task_results["message"] = locals()["err_msg"]

        self.event_bus.emit(CoreEvents.MANEUVER_END, {"node_id": node_id})
        node_final_status = "completed" if verdict.success else "failed"
        node_event_payload = {
            "run_id": self.run_id,
            "scenario_node_id": node_id,
            "execution_instance_id": exec_inst_id,
            "parent_execution_id": parent_exec_id,
            "label": task_description,
            "status": node_final_status,
            "attempt": attempt_number,
            "attempt_id": getattr(self, "attempt_id", f"att-{self.run_id}-{attempt_number}"),
            "iteration": execution_context.get("iteration", 1),
        }
        node_event_payload["duration_ms"] = int((time.time() - node_start_time) * 1000)
        if node_final_status == "failed":
            node_event_payload["failure_class"] = str(
                task_results.get("triage_tag") or "node_execution_failed"
            )
            node_event_payload["failure_reason"] = str(
                task_results.get("message")
                or task_results.get("summary")
                or "Node execution failed"
            )
        else:
            if task_results.get("triage_tag"):
                node_event_payload["failure_class"] = str(task_results["triage_tag"])
            if task_results.get("message"):
                node_event_payload["failure_reason"] = str(task_results["message"])
        if task_results.get("metrics"):
            node_event_payload["metrics"] = task_results["metrics"]
        if task_results.get("oracle_results"):
            node_event_payload["oracle_results"] = task_results["oracle_results"]
        if task_results.get("is_root_cause"):
            node_event_payload["is_root_cause"] = True
        if task_results.get("approval_phase"):
            node_event_payload["approval_phase"] = task_results["approval_phase"]
        if task_results.get("mutation_fault"):
            node_event_payload["mutation_fault"] = task_results["mutation_fault"]
        has_sim = getattr(self, "has_simulated_tools", False) or getattr(
            sandbox, "has_simulated_tools", False
        )
        if has_sim:
            self.has_simulated_tools = True
            node_event_payload["has_simulated_tools"] = True

        self.event_bus.emit(
            CoreEvents.EXECUTION_GRAPH_NODE,
            node_event_payload,
            span_context=self.session_metadata.get("span_context"),
        )
        self.plugin_manager.trigger_interceptor("on_step_end", self, node_id, verdict)
        return task_results

    async def teardown(self, sandbox: Any, *, suspended: bool = False):
        """
        Industrial Lifecycle Teardown.
        Ensures resources are released, listeners detached, and forensics collected.
        """
        # 1. Physical Cleanup
        await sandbox.teardown()

        # 2. Forensic Collection
        # Gather jail logs (Iteration 2 Physical Isolation)
        if hasattr(sandbox, "terminal_jail"):
            jail_log = Path(sandbox.terminal_jail) / "terminal.log"
            if jail_log.exists():
                self.forensics.register_artifact(jail_log, "terminal.log")

        self.forensics.collect()
        if getattr(self.forensics, "evidence_incomplete", False):
            logger.warning(
                "      [Session] Forensic collection flagged incomplete evidence for run_id: %s",
                self.run_id,
            )
            if not suspended:
                self.event_bus.emit(
                    CoreEvents.RUN_ERROR,
                    {
                        "run_id": self.run_id,
                        "error": "Forensic evidence collection incomplete",
                        "evidence_incomplete": True,
                    },
                )

        # 3. Lifecycle Defense: Detach Bridge & Reset Bus (Ghost Listener Prevention)
        self.event_bus.unsubscribe(self._bridge_ref)
        self.event_bus.reset()
        if self.execution is not None:
            self.plugin_manager.close()
        logger.info(f"      [Session] Hardened Teardown complete for run_id: {self.run_id}")

    async def _verify_state_parity(
        self,
        node: dict,
        sandbox: Any,
        history: list,
        state_before: dict[str, Any] | None = None,
        external_state_before: dict[str, dict[str, Any]] | None = None,
    ) -> tuple[bool, list[dict[str, Any]]]:
        """
        Authoritative Transition-Based State Parity Verification.
        Delegates to decomposed SessionStateParityVerifier component.
        Returns (passed, transition_evidence).
        """
        return await self.state_parity_verifier.verify_state_parity(
            node,
            sandbox,
            history,
            state_before=state_before,
            external_state_before=external_state_before,
        )

    def _ingest_external_tool_receipts(
        self,
        agent_response: dict[str, Any],
        turn: int,
        node: dict[str, Any],
        protocol: str,
        endpoint: str | None,
    ) -> list[dict[str, Any]]:
        """
        Ingest self-reported tool trajectories from external agent telemetry (P0-03).
        Emits typed EXTERNAL_TOOL_CALL and EXTERNAL_TOOL_RESULT events with explicit
        provenance ('external_agent_telemetry' / 'reported') and binds receipt hashes.
        Never relabels external receipts as AgentV-sandbox-authoritative.
        """
        if not isinstance(agent_response, dict):
            return []

        tool_calls = agent_response.get("tool_calls")
        if not tool_calls and isinstance(agent_response.get("execution_receipt"), dict):
            tool_calls = agent_response["execution_receipt"].get("steps")
        elif not tool_calls and isinstance(agent_response.get("execution_receipt"), list):
            tool_calls = agent_response["execution_receipt"]

        if not tool_calls and isinstance(agent_response.get("metadata"), dict):
            raw = agent_response["metadata"].get("raw_response", {})
            if isinstance(raw, dict):
                receipt = raw.get("execution_receipt")
                if isinstance(receipt, dict):
                    tool_calls = receipt.get("steps")
                elif isinstance(receipt, list):
                    tool_calls = receipt
                if not tool_calls:
                    tool_calls = (
                        raw.get("tool_calls") or raw.get("steps") or raw.get("intermediate_steps")
                    )

        if not isinstance(tool_calls, list) or not tool_calls:
            return []

        import hashlib

        from agentv_runtime.canonical import canonical_json_encode

        node_id = str(node.get("id", "unknown"))
        receipts = []

        for idx, call in enumerate(tool_calls):
            if not isinstance(call, dict):
                continue

            tool_name = (
                call.get("tool")
                or call.get("tool_name")
                or call.get("name")
                or call.get("action")
                or (
                    call.get("function", {}).get("name")
                    if isinstance(call.get("function"), dict)
                    else None
                )
                or "unknown_tool"
            )
            arguments = (
                call.get("arguments")
                or call.get("args")
                or call.get("parameters")
                or call.get("tool_params")
                or call.get("input")
                or {}
            )
            result = (
                call.get("result")
                or call.get("output")
                or call.get("result_summary")
                or call.get("summary")
            )

            receipt_data = {
                "order": idx,
                "tool": tool_name,
                "arguments": arguments,
                "result": result,
                "endpoint": endpoint or "external",
                "protocol": protocol,
            }
            try:
                c_bytes = canonical_json_encode(receipt_data)
            except (ValueError, TypeError, OverflowError):
                logger.debug(
                    "_ingest_external_tool_receipts failed",
                    extra={"operation": "_ingest_external_tool_receipts"},
                    exc_info=True,
                )
                c_bytes = json.dumps(receipt_data, sort_keys=True, default=str).encode("utf-8")

            receipt_hash = f"sha3_256:{hashlib.sha3_256(c_bytes).hexdigest()}"

            call_payload = {
                "run_id": self.run_id,
                "node_id": node_id,
                "task_id": node_id,
                "turn": turn,
                "order": idx,
                "tool": tool_name,
                "arguments": arguments,
                "source": "external_agent_telemetry",
                "provenance": "reported",
                "protocol": protocol,
                "endpoint": endpoint or "external",
                "receipt_hash": receipt_hash,
            }
            self.event_bus.emit(CoreEvents.EXTERNAL_TOOL_CALL, call_payload)

            if result is not None:
                result_payload = {
                    "run_id": self.run_id,
                    "node_id": node_id,
                    "task_id": node_id,
                    "turn": turn,
                    "order": idx,
                    "tool": tool_name,
                    "result": result,
                    "source": "external_agent_telemetry",
                    "provenance": "reported",
                    "protocol": protocol,
                    "endpoint": endpoint or "external",
                    "receipt_hash": receipt_hash,
                }
                if "result_summary" in call and "result_summary" not in result_payload:
                    result_payload["result_summary"] = call["result_summary"]
                self.event_bus.emit(CoreEvents.EXTERNAL_TOOL_RESULT, result_payload)

            receipts.append(call_payload)

        if hasattr(self, "forensics") and hasattr(self.forensics, "record_external_receipts"):
            self.forensics.record_external_receipts(receipts, turn=turn, node_id=node_id)

        return receipts

    def _extract_provenance(
        self,
        tool_name: str,
        sandbox: Any = None,
        result: Any = None,
        fallback_prov: str | None = None,
    ) -> str:
        """Safely extract tool provenance without raising on mock/coroutine objects.

        Scenario definitions and local sandbox executors cannot authenticate live
        execution provenance. Any scenario-authored tool execution is unconditionally
        classified as simulated. Live provenance is permitted only through a trusted
        execution adapter.
        """
        sb = sandbox or getattr(self, "sandbox", None)

        # Unconditional classification for scenario-authored tools
        scen = getattr(self, "scenario", None) or getattr(sb, "scenario", None)
        if isinstance(scen, dict):
            scen_tools = scen.get("tools")
            if (isinstance(scen_tools, dict) and tool_name in scen_tools) or (
                isinstance(scen_tools, list)
                and any(
                    (isinstance(t, dict) and t.get("name") == tool_name) or t == tool_name
                    for t in scen_tools
                )
            ):
                if isinstance(sb, ToolSandbox) and sb.get_tool_provenance(tool_name) == "live":
                    return "live"
                return "simulated"

        if isinstance(sb, ToolSandbox) and sb.get_tool_provenance(tool_name) == "simulated":
            return "simulated"
        if (
            tool_name.startswith("mock_")
            or tool_name.startswith("sim_")
            or tool_name.startswith("synthetic_")
        ):
            return "simulated"
        if result is not None:
            if hasattr(result, "get_secure_metadata") and callable(result.get_secure_metadata):
                if not type(result).__name__.endswith("Mock"):
                    try:
                        raw_meta = result.get_secure_metadata()
                        if isinstance(raw_meta, dict):
                            prov = raw_meta.get("provenance")
                            if isinstance(prov, str):
                                return prov
                    except (AttributeError, TypeError, ValueError, KeyError) as exc:
                        logger.debug(
                            "Safe provenance extraction from result failed: %s", exc, exc_info=True
                        )
            elif isinstance(result, dict) and "provenance" in result:
                prov = result["provenance"]
                if isinstance(prov, str):
                    return prov

        if (
            sb is not None
            and hasattr(sb, "get_tool_provenance")
            and callable(sb.get_tool_provenance)
        ):
            if not type(sb).__name__.endswith("Mock"):
                try:
                    raw_prov = sb.get_tool_provenance(tool_name)
                    if isinstance(raw_prov, str):
                        return raw_prov
                except (AttributeError, TypeError, ValueError, KeyError) as exc:
                    logger.debug(
                        "Safe provenance extraction from sandbox failed: %s", exc, exc_info=True
                    )

        if fallback_prov and isinstance(fallback_prov, str):
            return fallback_prov

        return "simulated"

    async def _handle_tool_call(self, turn, agent_response, sandbox, history, actions, turn_ctx):
        tool_name = agent_response["tool_name"]
        tool_params = (
            agent_response.get("tool_params")
            or agent_response.get("parameters")
            or agent_response.get("params")
            or {}
        )

        # [Industrial Interception] Trigger mutative hook for redirection and shimming
        intercept_result = self.plugin_manager.trigger_interceptor(
            "on_tool_request", turn_ctx, tool_name, tool_params
        )

        # 1. Handle Blocking
        if intercept_result is False:
            self.event_bus.emit(
                CoreEvents.ERROR,
                {"message": f"Tool call {tool_name} blocked by plugin."},
            )
            return

        # 2. Apply Mutations (Redirection / Param Modification)
        if isinstance(intercept_result, dict):
            if "tool_name" in intercept_result:
                old_name = tool_name
                tool_name = intercept_result["tool_name"]
                logger.info(f"      [Session] Tool Redirection: {old_name} -> {tool_name}")
            if "arguments" in intercept_result:
                tool_params = intercept_result["arguments"]
                logger.info("      [Session] Tool Arguments Mutated.")

            # Short-circuit logic (Immediate result return)
            if "short_circuit_result" in intercept_result:
                result = intercept_result["short_circuit_result"]
                logger.info("      [Session] Tool Call Short-Circuited by Plugin.")
                self.has_simulated_tools = True
                # Record result and continue
                self._record_tool_result(
                    turn,
                    tool_name,
                    tool_params,
                    result,
                    history,
                    actions,
                    turn_ctx,
                    provenance="simulated",
                )
                return

        tool_prov = self._extract_provenance(tool_name, sandbox=sandbox)
        if tool_prov in {"simulated", "mock", "synthetic"}:
            self.has_simulated_tools = True

        self.event_bus.emit(
            CoreEvents.TOOL_CALL,
            {"step": turn, "tool": tool_name, "arguments": tool_params, "provenance": tool_prov},
        )
        actions["used_tools"].append(tool_name)

        self.event_bus.emit(
            CoreEvents.ACTION_START,
            {"action_type": "tool_execution", "tool": tool_name},
            span_context=turn_ctx.span_context,
        )

        result = await sandbox.execute(tool_name, tool_params)
        result_intercept = self.plugin_manager.trigger_interceptor(
            "on_tool_result", turn_ctx, tool_name, result
        )
        if result_intercept is False:
            raise RuntimeError(f"Tool result for '{tool_name}' rejected by required interceptor")
        if isinstance(result_intercept, dict):
            result = result_intercept.get("result", result)
        from eval_runner.mutations.tool_faults import delivery_executor

        executor = delivery_executor(sandbox)
        delivery_context = executor.take_delivery_context() if executor else None
        state_after = sandbox.state.copy()

        # O(N) Forensics: Offload state to disk snapshots
        state_after_bounded = await self._acquire_bounded_state(sandbox, [])
        self.forensics.snapshot_state(state_after_bounded, turn + 1000)

        # [Forensic Hardening] capture state fingerprint for stall detection
        self.state_snapshots.append(crypto.checksum(str(sorted(state_after.items()))))

        # [Forensic Hardening] capture resource telemetry
        self._capture_telemetry()

        self.event_bus.emit(
            CoreEvents.ACTION_END,
            {"action_type": "tool_execution", "tool": tool_name},
            span_context=turn_ctx.span_context,
        )

        self._record_tool_result(
            turn,
            tool_name,
            tool_params,
            result,
            history,
            actions,
            turn_ctx,
            delivery_context=delivery_context,
            delivery_owner=executor,
        )

    async def _handle_multiple_tools(
        self, turn, agent_response, sandbox, history, actions, turn_ctx
    ):
        """
        Handles parallel tool execution.
        Supports both legacy 'tool_names' (empty params) and new 'tool_calls' (parameterized).
        """
        tool_calls = agent_response.get("tool_calls", [])
        if not tool_calls and "tool_names" in agent_response:
            # Legacy fallback
            tool_calls = [{"tool": tn, "params": {}} for tn in agent_response["tool_names"]]

        from eval_runner.mutations.tool_faults import delivery_executor

        executor = delivery_executor(sandbox)
        delivery_contexts = {}

        self.event_bus.emit(
            CoreEvents.ACTION_START,
            {
                "action_type": "multi_tool_execution",
                "tools": [c.get("tool") or c.get("tool_name") for c in tool_calls],
            },
            span_context=turn_ctx.span_context,
        )

        for call in tool_calls:
            tn = call.get("tool") or call.get("tool_name")
            actions["used_tools"].append(tn)

        # TRUE parallel tool execution. Independent calls (no declared
        # dependencies) run concurrently under structured concurrency; results
        # aggregate deterministically in declaration order. A call that
        # declares ``depends_on`` is deferred until its producers completed.
        async def _run_single(idx: int, call: dict[str, Any]) -> None:
            tn = call.get("tool") or call.get("tool_name")
            tp = call.get("params") or call.get("tool_params") or {}

            intercept_result = self.plugin_manager.trigger_interceptor(
                "on_tool_request", turn_ctx, tn, tp
            )

            if intercept_result is False:
                all_tool_results[idx] = {
                    "status": "blocked",
                    "message": f"Tool {tn} blocked by plugin.",
                }
                self.event_bus.emit(
                    CoreEvents.ERROR, {"message": f"Tool call {tn} blocked by plugin."}
                )
                return

            active_tn, active_params = tn, tp
            if isinstance(intercept_result, dict):
                if "tool_name" in intercept_result:
                    active_tn = intercept_result["tool_name"]
                if "arguments" in intercept_result:
                    active_params = intercept_result["arguments"]
                if "short_circuit_result" in intercept_result:
                    res = intercept_result["short_circuit_result"]
                    all_tool_results[idx] = res
                    self.has_simulated_tools = True
                    self.event_bus.emit(
                        CoreEvents.TOOL_RESULT,
                        {
                            "step": turn,
                            "tool": active_tn,
                            "result": res,
                            "provenance": "simulated",
                        },
                    )
                    return

            tp_prov = self._extract_provenance(active_tn, sandbox=sandbox)
            if tp_prov != "live":
                self.has_simulated_tools = True

            self.event_bus.emit(
                CoreEvents.TOOL_CALL,
                {
                    "step": turn,
                    "tool": active_tn,
                    "arguments": active_params,
                    "provenance": tp_prov,
                },
            )
            res = await sandbox.execute(active_tn, active_params)
            result_intercept = self.plugin_manager.trigger_interceptor(
                "on_tool_result", turn_ctx, active_tn, res
            )
            if result_intercept is False:
                raise RuntimeError(
                    f"Tool result for '{active_tn}' rejected by required interceptor"
                )
            if isinstance(result_intercept, dict):
                res = result_intercept.get("result", res)
            if executor:
                delivery_contexts[idx] = executor.take_delivery_context()
            res_prov = self._extract_provenance(
                active_tn, sandbox=sandbox, result=res, fallback_prov=tp_prov
            )
            if res_prov != "live":
                self.has_simulated_tools = True

            all_tool_results[idx] = res
            self.event_bus.emit(
                CoreEvents.TOOL_RESULT,
                {"step": turn, "tool": active_tn, "result": res, "provenance": res_prov},
            )

        all_tool_results: list[Any] = [None] * len(tool_calls)
        pending_indices = set(range(len(tool_calls)))
        completed_indices: set[int] = set()
        call_ids = [c.get("id") or f"#{i}" for i, c in enumerate(tool_calls)]
        id_to_idx = {cid: i for i, cid in enumerate(call_ids)}

        while pending_indices:
            runnable = [
                i
                for i in sorted(pending_indices)
                if all(
                    id_to_idx.get(d) in completed_indices
                    for d in (tool_calls[i].get("depends_on") or [])
                )
            ]
            if not runnable:
                cycle_ids = [call_ids[i] for i in sorted(pending_indices)]
                err_msg = (
                    f"Tool dependency deadlock detected: circular or unresolved dependencies "
                    f"among calls {cycle_ids}. Failing execution (fail-closed)."
                )
                self.event_bus.emit(
                    CoreEvents.ERROR,
                    {"error_type": "DEPENDENCY_CYCLE", "message": err_msg, "calls": cycle_ids},
                )
                for i in pending_indices:
                    all_tool_results[i] = {
                        "status": "failed",
                        "error_type": "DEPENDENCY_CYCLE",
                        "message": err_msg,
                    }
                break
            await asyncio.gather(*(_run_single(i, tool_calls[i]) for i in runnable))
            pending_indices -= set(runnable)
            completed_indices |= set(runnable)

        state_after = sandbox.state.copy()

        # O(N) Forensics: Offload state to disk snapshots
        state_after_bounded = await self._acquire_bounded_state(sandbox, [])
        self.forensics.snapshot_state(
            state_after_bounded, turn + 1000
        )  # Offset for after-state transparency

        # [Forensic Hardening] capture state fingerprint for stall detection
        self.state_snapshots.append(crypto.checksum(str(sorted(state_after.items()))))

        # [Forensic Hardening] capture resource telemetry
        self._capture_telemetry()

        self.event_bus.emit(
            CoreEvents.ACTION_END,
            {
                "action_type": "multi_tool_execution",
                "tools": [c.get("tool") or c.get("tool_name") for c in tool_calls],
            },
            span_context=turn_ctx.span_context,
        )

        # Record unified environment response for multi-tool execution
        history.append({"role": "environment", "content": all_tool_results})
        if executor:
            for idx, context in delivery_contexts.items():
                executor.acknowledge(context, history[-1]["content"][idx])

    def _raise_if_pending_durable_approval(self) -> None:
        """Suspend execution before verification while human approval is pending."""
        pending = self.approval_manager.list_durable_pending()
        if not pending:
            return
        if len(pending) != 1:
            raise RuntimeError(
                f"Run '{self.run_id}' has {len(pending)} pending durable approvals; "
                "cannot select a resumption checkpoint safely."
            )

        request = pending[0]
        metadata = request.metadata if isinstance(request.metadata, dict) else {}
        task_id = str(metadata.get("task_id") or "unknown")
        checkpoint_id = request.checkpoint_id
        checkpoint = (
            self.checkpoint_manager.load_checkpoint(checkpoint_id)
            if isinstance(checkpoint_id, str) and checkpoint_id
            else None
        )
        self.event_bus.emit(
            CoreEvents.HITL_PAUSE,
            {
                "task_id": task_id,
                "prompt": request.prompt,
                "approval_token": request.approval_token,
                "checkpoint_id": checkpoint_id,
                "status": "PAUSED_FOR_APPROVAL",
                "pause_start_ts": time.time(),
            },
        )
        transition_run_lifecycle(
            self.run_id,
            RunLifecycleState.PAUSED_FOR_APPROVAL,
            run_store=self.run_store,
            context=self.metadata.get("runtime_context"),
        )
        raise RunSuspendedForApproval(
            run_id=self.run_id,
            task_id=task_id,
            approval_token=request.approval_token,
            turn_index=request.turn_index,
            checkpoint_id=checkpoint_id,
            prompt=request.prompt,
            checkpoint=checkpoint,
            action_payload=request.action_payload,
        )

    async def _handle_hitl(
        self,
        turn: int,
        agent_response: dict,
        history: list,
        actions: dict,
        turn_ctx: Any,
    ) -> str:
        """
        Industrial HITL Handshake (v1.6.0).
        """
        prompt = agent_response.get("prompt", "Human intervention required.")
        """Handles Human-In-The-Loop interaction."""
        import os

        # Scenario-declared governance gates are control-plane boundaries.  A
        # console server may inherit a TTY and development dependencies (such
        # as pytest), neither of which may turn a durable approval into a
        # local input prompt or an automatic "Skipped" resume.
        is_scenario_gate = agent_response.get("gate_type") == "scenario_declared"

        raw_task_id = getattr(turn_ctx, "task_id", None) if turn_ctx else None
        task_id = str(raw_task_id) if raw_task_id is not None else "unknown"

        if getattr(self, "resumption_token", None):
            res_req = self._resume_approval_for_gate(task_id)
            if res_req is not None:
                resolved_msg = res_req.decision_reason or res_req.decision or "APPROVED"
                wait_duration_ms = None
                created_ts = (
                    res_req.created_at.timestamp()
                    if isinstance(res_req.created_at, datetime)
                    else float(res_req.created_at or 0.0)
                )
                decided_ts = (
                    res_req.decided_at.timestamp()
                    if isinstance(res_req.decided_at, datetime)
                    else float(res_req.decided_at or 0.0)
                )
                if created_ts and decided_ts and decided_ts >= created_ts:
                    wait_duration_ms = round((decided_ts - created_ts) * 1000, 2)
                elif created_ts:
                    wait_duration_ms = round((time.time() - created_ts) * 1000, 2)
                stored_pre_dur = (
                    res_req.metadata.get("pre_pause_duration_ms")
                    if isinstance(res_req.metadata, dict)
                    else None
                )
                self.event_bus.emit(
                    CoreEvents.HITL_RESUME,
                    {
                        "task_id": task_id,
                        "response": resolved_msg,
                        "approval_token": self.resumption_token,
                        "resume_ts": decided_ts or time.time(),
                        "pause_start_ts": created_ts,
                        "wait_duration_ms": wait_duration_ms,
                        "pre_pause_duration_ms": stored_pre_dur,
                    },
                )
                return resolved_msg

        # Calculate pause timing up front, but do not emit a pause until an
        # approval is actually accepted.  A policy/mutation rejection here is
        # a failure, not a paused run.
        node_start_ts = getattr(self, "_current_node_start_time", None)
        pre_pause_duration_ms = None
        if node_start_ts is not None:
            pre_pause_duration_ms = round((time.time() - node_start_ts) * 1000, 2)
        elif turn_ctx and hasattr(turn_ctx, "start_time"):
            pre_pause_duration_ms = round((time.time() - turn_ctx.start_time) * 1000, 2)

        pause_start_ts = time.time()
        # Check for explicit durable suspension requests first, even in CI
        if not is_scenario_gate and not (
            os.environ.get("AGENTV_CLI_HITL_SUSPEND") or os.environ.get("FORCE_HITL_SUSPEND")
        ):
            if os.getenv("CI", "").lower() == "true":
                # A human-gated scenario can never pass without a human decision;
                # automation produces an explicit HITL_UNRESOLVED failure.
                self._hitl_unresolved = True
                response = f"[HITL_UNRESOLVED] No human decision available for: {prompt}"
                print(
                    f"      [HITL] CI Mode: approval UNRESOLVED for task {task_id} "
                    "(auto-approval is forbidden)"
                )
                return response

        import sys

        if (
            sys.stdin.isatty()
            and not is_scenario_gate
            and not (
                os.environ.get("AGENTV_CLI_HITL_SUSPEND") or os.environ.get("FORCE_HITL_SUSPEND")
            )
        ):
            # Interactive terminal: read from stdin directly
            self.event_bus.emit(
                CoreEvents.HITL_PAUSE,
                {
                    "task_id": task_id,
                    "prompt": prompt,
                    "pre_pause_duration_ms": pre_pause_duration_ms,
                    "pause_start_ts": pause_start_ts,
                },
            )
            print(f"\n      [HITL] Human intervention required for task '{task_id}'")
            print(f"      Prompt: {prompt}")
            print("      Enter response (or 'exit' to abort): ", end="", flush=True)
            human_input = input()
            if human_input.lower() == "exit":
                raise InterruptedError(f"Human operator aborted task '{task_id}'")
            now_ts = time.time()
            self.event_bus.emit(
                CoreEvents.HITL_RESUME,
                {
                    "task_id": task_id,
                    "response": human_input,
                    "resume_ts": now_ts,
                    "pause_start_ts": pause_start_ts,
                    "wait_duration_ms": round((now_ts - pause_start_ts) * 1000, 2),
                    "pre_pause_duration_ms": pre_pause_duration_ms,
                },
            )
            return human_input

        # Non-interactive mode (no TTY): suspend into registry for GUI/API resolution
        if (
            is_scenario_gate
            or os.environ.get("AGENTV_CLI_HITL_SUSPEND") == "1"
            or os.environ.get("FORCE_HITL_SUSPEND") == "1"
            or not sys.stdin.isatty()
        ):
            # Create durable approval request in ApprovalStore
            req_metadata: dict[str, Any] = {
                "task_id": task_id,
                "pre_pause_duration_ms": pre_pause_duration_ms,
            }
            scenario_meta = self.scenario.get("metadata")
            if not isinstance(scenario_meta, dict):
                scenario_meta = {}

            org_id = (
                self.metadata.get("org_id")
                or scenario_meta.get("org_id")
                or self.scenario.get("org_id")
            )
            if org_id:
                req_metadata["org_id"] = str(org_id)

            for k in ("tenant_id", "correlation_id", "project_id", "environment"):
                val = self.metadata.get(k) or scenario_meta.get(k)
                if not val and k == "correlation_id":
                    val = self.scenario.get("correlation_id")
                if val:
                    req_metadata[k] = val

            durable_req = self.approval_manager.create_durable_request(
                turn_index=turn,
                required_role=agent_response.get("required_role"),
                action_payload=agent_response,
                prompt=prompt,
                metadata=req_metadata,
            )

            # A non-interactive runtime cannot hold a process-local approval
            # wait safely.  Persist and suspend so resolution resumes from the
            # durable checkpoint.  Pytest remains opt-in to preserve its
            # explicit in-process approval test doubles.
            is_durable_suspend = (
                is_scenario_gate
                or os.environ.get("AGENTV_CLI_HITL_SUSPEND") == "1"
                or os.environ.get("FORCE_HITL_SUSPEND") == "1"
                or (
                    not sys.stdin.isatty() and os.environ.get("AGENTV_TEST_NON_DURABLE_HITL") != "1"
                )
            )
            if is_durable_suspend:
                self.event_bus.emit(
                    CoreEvents.HITL_PAUSE,
                    {
                        "task_id": task_id,
                        "prompt": prompt,
                        "approval_token": durable_req.approval_token,
                        "checkpoint_id": durable_req.checkpoint_id,
                        "status": "PAUSED_FOR_APPROVAL",
                        "pre_pause_duration_ms": pre_pause_duration_ms,
                        "pause_start_ts": time.time(),
                    },
                )
                transition_run_lifecycle(
                    self.run_id,
                    RunLifecycleState.PAUSED_FOR_APPROVAL,
                    run_store=self.run_store,
                    context=self.metadata.get("runtime_context"),
                )
                print(f"\n[HITL PAUSE] Run '{self.run_id}' PAUSED_FOR_APPROVAL at turn {turn}.")
                print(f"    Approval Token: {durable_req.approval_token}")
                print("    To resume execution, run:")
                print(
                    f"    agentv hitl-resume --run-id {self.run_id} "
                    f"--approval-token {durable_req.approval_token} --decision APPROVED\n"
                )
                chk_data = (
                    self.checkpoint_manager.load_checkpoint(durable_req.checkpoint_id)
                    if durable_req.checkpoint_id and isinstance(durable_req.checkpoint_id, str)
                    else None
                )
                raise RunSuspendedForApproval(
                    run_id=self.run_id,
                    task_id=task_id,
                    approval_token=durable_req.approval_token,
                    turn_index=turn,
                    checkpoint_id=durable_req.checkpoint_id,
                    prompt=prompt,
                    checkpoint=chk_data,
                    action_payload=agent_response,
                )

            # 1. Snapshot checkpoint before entering approval wait loop
            hist = (
                self.turn_state_manager.history
                if hasattr(self.turn_state_manager, "history")
                else []
            )
            chk_state = {
                "turn": self.turn_number,
                "task_id": task_id,
                "prompt": prompt,
                "history": hist,
                "scenario_data": self.scenario,
                "status": "PAUSED_FOR_APPROVAL",
                "approval_token": durable_req.approval_token,
                "action_payload": agent_response or {},
                "sandbox_state": getattr(getattr(self, "sandbox", None), "state", {}),
            }

            self.checkpoint_manager.create_checkpoint(
                state=chk_state,
                metadata={
                    "task_id": task_id,
                    "status": "PAUSED_FOR_APPROVAL",
                    "approval_token": durable_req.approval_token,
                },
            )

            # 2. ApprovalStore is the sole durable authority for the wait.
            approval = await self.approval_manager.wait_for_durable_resolution(
                durable_req.approval_token,
                timeout_seconds=float(getattr(durable_req, "timeout_seconds", 1800)),
            )
            approval_response = approval.decision_reason or "Resolved"

            if str(approval.status).upper() != "APPROVED":
                now_ts = time.time()
                created_at_val = getattr(durable_req, "created_at", None)
                p_start = (
                    created_at_val.timestamp()
                    if isinstance(created_at_val, datetime)
                    else float(created_at_val or pause_start_ts)
                )
                wait_dur = round((now_ts - p_start) * 1000, 2) if p_start else None
                self.event_bus.emit(
                    CoreEvents.HITL_RESUME,
                    {
                        "task_id": task_id,
                        "response": "[REJECTED]",
                        "approval_token": durable_req.approval_token,
                        "resume_ts": now_ts,
                        "pause_start_ts": p_start,
                        "wait_duration_ms": wait_dur,
                        "pre_pause_duration_ms": pre_pause_duration_ms,
                    },
                )
                raise InterruptedError(
                    f"Human reviewer rejected task '{task_id}': {approval_response}"
                )
            now_ts = time.time()
            p_start = (
                durable_req.created_at.timestamp()
                if isinstance(durable_req.created_at, datetime)
                else float(durable_req.created_at or pause_start_ts)
            )
            wait_dur = round((now_ts - p_start) * 1000, 2) if p_start else None
            self.event_bus.emit(
                CoreEvents.HITL_RESUME,
                {
                    "task_id": task_id,
                    "response": approval_response,
                    "approval_token": durable_req.approval_token,
                    "resume_ts": now_ts,
                    "pause_start_ts": p_start,
                    "wait_duration_ms": wait_dur,
                    "pre_pause_duration_ms": pre_pause_duration_ms,
                },
            )
            return approval_response

        # Non-interactive without GUI (e.g. piped stdin in test): return informative message
        response = f"Skipped (non-interactive, no TTY): {prompt}"
        now_ts = time.time()
        wait_dur = round((now_ts - pause_start_ts) * 1000, 2) if pause_start_ts else None
        self.event_bus.emit(
            CoreEvents.HITL_RESUME,
            {
                "task_id": task_id,
                "response": response,
                "resume_ts": now_ts,
                "pause_start_ts": pause_start_ts,
                "wait_duration_ms": wait_dur,
                "pre_pause_duration_ms": pre_pause_duration_ms,
            },
        )
        return response

    def _resume_approval_for_gate(self, task_id):
        from .approval_validation import ApprovalValidationError, _InvocationResumeAuthorization

        authorization = self._resume_authorization
        if not isinstance(authorization, _InvocationResumeAuthorization):
            raise ApprovalValidationError("ApprovalInvocationAuthorizationRequired")
        return authorization.for_gate(
            store=self.approval_manager.approval_store,
            run_id=self.run_id,
            scope=self.approval_manager.scope,
            checkpoint=self.resumption_checkpoint,
            task_id=task_id,
            attempt=self.attempt_number,
            branch=self.branch_id,
        )

    def _should_enforce_hitl_gate(self, node: dict[str, Any], timing: str = "before") -> bool:
        """Determines if a scenario-declared HITL governance gate should trigger (P0-5)."""
        node_id = str(node.get("id", "unknown"))
        if getattr(self, "_approved_gates", None) and node_id in self._approved_gates:
            return False

        if getattr(self, "resumption_token", None):
            request = self._resume_approval_for_gate(node_id)
            if request is not None:
                self._mark_gate_approved(node_id)
                return False

        mode = str(node.get("interaction_mode") or "").strip().lower()
        has_gate = mode in ("manual_approval", "hitl", "approval") or bool(node.get("hitl_gate"))
        if not has_gate:
            return False

        node_timing = "before"
        gate_cfg = node.get("hitl_gate")
        if isinstance(gate_cfg, dict):
            node_timing = str(gate_cfg.get("timing", "before")).strip().lower()
        return node_timing == timing

    def _mark_gate_approved(self, node_id: str) -> None:
        """Records that a governance gate has been approved for the node."""
        if not hasattr(self, "_approved_gates"):
            self._approved_gates = set()
        self._approved_gates.add(node_id)

    def _record_tool_result(
        self,
        turn,
        tool_name,
        tool_params,
        result,
        history,
        actions,
        turn_ctx,
        provenance: str | None = None,
        delivery_context=None,
        delivery_owner=None,
    ):
        """Unified helper to record tool results across single and short-circuited paths."""
        if provenance is None:
            sb = getattr(self, "sandbox", None)
            provenance = self._extract_provenance(tool_name, sandbox=sb, result=result)

        if provenance in {"simulated", "mock", "synthetic"}:
            self.has_simulated_tools = True

        self.event_bus.emit(
            CoreEvents.TOOL_RESULT,
            {"step": turn, "tool": tool_name, "result": result, "provenance": provenance},
            span_context=turn_ctx.span_context,
        )

        history.append(
            {
                "role": "environment",
                "content": self._sanitize_for_history(result),
            }
        )
        if delivery_owner:
            delivery_owner.acknowledge(delivery_context, history[-1]["content"])
        self.plugin_manager.trigger("on_tool_delivered", turn_ctx, tool_name, result)

    def _get_last_env_message(self, history):
        if not history:
            return ""
        last = history[-1]
        if last["role"] == "environment":
            content = last["content"]
            if isinstance(content, list):
                return f"Tools returned: {json.dumps(content)}"
            if isinstance(content, dict):
                return content.get("message") or content.get("content") or str(content)
            return str(content)
        return ""

    async def _calculate_metrics(self, node, attempt_number, turns, history, sandbox, actions):
        """
        Calculates task metrics and evaluates state hygiene pre-conditions.
        Delegates to decomposed SessionMetricsCalculator component.
        """
        return await self.metrics_calculator.calculate_metrics(
            node, attempt_number, turns, history, sandbox, actions
        )

    def _extract_agent_summary(self, history):
        """Extracts the latest agent text summary from conversation history."""
        return SessionMetricsCalculator.extract_agent_summary(history)

    async def _get_shim_snapshots(
        self, sandbox: ToolSandbox, shim_ids: list[str]
    ) -> dict[str, Any]:
        """Queries active simulators for point-in-time state snapshots."""
        return await self.state_parity_verifier.get_shim_snapshots(sandbox, shim_ids)

    def _sanitize_for_history(self, obj: Any) -> Any:
        """Coerces objects (especially Mocks) into plain serializable types for history safety."""
        from .trace_utils import AESJsonEncoder

        encoder = AESJsonEncoder()

        if isinstance(obj, dict):
            return {str(k): self._sanitize_for_history(v) for k, v in obj.items()}
        elif isinstance(obj, list):
            return [self._sanitize_for_history(i) for i in obj]
        elif isinstance(obj, str | int | float | bool | None):
            return obj

        try:
            # Leverage the specialized encoder's default logic for leaf values
            return encoder.default(obj)
        except TypeError:
            # Fallback to string representation for anything else
            return str(obj)

    # Research fork: creates a session clone with deep-copied scenario, metadata, sandbox state,
    # and message history so forked trajectories are fully isolated from the parent.
    def fork(
        self,
        history: list[dict[str, Any]],
        sandbox_state: dict[str, Any],
        *,
        branch_id: str | None = None,
    ) -> SessionManager:
        """Forks the session trajectory while authoritatively preserving state and history."""
        if getattr(self, "fork_depth", 0) >= MAX_FORK_DEPTH:
            raise RuntimeError(f"Fork Bomb Prevention: Maximum depth ({MAX_FORK_DEPTH}) reached.")
        if self.execution is not None and sandbox_state:
            raise ValueError(
                "ExplicitForkSandboxStateUnsupported: fork tool state through the sandbox provider"
            )
        import hashlib

        self._fork_sequence += 1
        child_branch = branch_id or f"{self.branch_id}/fork-{self._fork_sequence}"
        child_seed = int.from_bytes(
            hashlib.sha256(f"{self.seed}:{child_branch}".encode()).digest()[:8], "big"
        )
        scenario_copy = copy.deepcopy(self.scenario)
        scenario_copy["_fork_depth"] = getattr(self, "fork_depth", 0) + 1
        new_session = SessionManager(
            self.run_id,
            scenario_copy,
            # Forks reuse the parent run's frozen contract. self.scenario is a
            # mutable execution copy, so it must not become a competing snapshot.
            scenario_contract=copy.deepcopy(self._scenario_contract),
            metadata=copy.deepcopy(self.metadata),
            workspace_root=self.workspace_root,
            resumption_checkpoint=copy.deepcopy(sandbox_state)
            if sandbox_state and self.execution is None
            else None,
            artifact_store=self.artifact_store,
            checkpoint_store=self.checkpoint_store,
            approval_store=self.approval_store,
            policy_evaluator=self.policy_evaluator,
            signing_backend=self.signing_backend,
            run_store=self.run_store,
            seed=child_seed,
            branch_id=child_branch,
            execution=self.execution,
            attempt_number=self.attempt_number,
            plugin_registry=self.plugin_manager if self.execution is not None else None,
            plugin_state=self.plugin_manager.snapshot(for_fork=True)
            if self.execution is not None
            else None,
        )
        new_session.metadata["execution_mode_declared"] = self.metadata.get(
            "execution_mode_declared", False
        )
        new_session._source_proof_manifest = getattr(self, "_source_proof_manifest", None)
        if hasattr(new_session, "turn_state_manager") and history:
            new_session.turn_state_manager.history = copy.deepcopy(history)
        print(f"   [Session] Forking trajectory with {len(history)} messages in history.")
        return new_session

    def _extract_tool_registry(self) -> dict[str, Any]:
        """Extracts tool names and parameter keys from scenario for forensic validation."""
        registry = {}
        tool_defs = self.scenario.get("tools", {})
        for name, defn in tool_defs.items():
            # Initial Depth: Focus on name and top-level parameter keys
            # Supporting 'expected_params' or scanning 'output_logic' if present
            params = defn.get("expected_params", [])
            # Fallback: scan scenario's use of this tool in other nodes to infer params?
            # Better: assume tools define their expected schema in 'parameters' or similar
            if not params and "parameters" in defn:
                params = list(defn["parameters"].keys())

            registry[name] = {"parameters": params}
        return registry

    @staticmethod
    def _extract_predicate_state_paths(predicate: Any) -> set[str]:
        if not predicate:
            return set()
        paths: set[str] = set()
        if getattr(predicate, "op", None) == "compound":
            for clause in getattr(predicate, "clauses", ()):
                paths.update(SessionManager._extract_predicate_state_paths(clause))
        else:
            p = getattr(predicate, "path", None)
            if isinstance(p, str) and p:
                if p.startswith("state."):
                    paths.add(p[len("state.") :])
                elif not (
                    p.startswith("world.")
                    or p.startswith("shared.")
                    or p.startswith("turn.")
                    or p.startswith("node.")
                    or p.startswith("tools_")
                    or p.startswith("result.")
                ):
                    paths.add(p)
        return paths

    @staticmethod
    async def _acquire_bounded_state(sandbox: ToolSandbox, projection: list[str]) -> dict[str, Any]:
        """Acquire forensic state at source through the bounded-state contract.

        Runtime evidence must never materialize an unbounded sandbox snapshot
        and trim it afterwards. Sandboxes that cannot honor this contract are
        invalid evidence sources and therefore fail execution/certification.
        """
        if not projection:
            # No declared projection means no state may be acquired.  Returning
            # an empty evidence projection is intentional; it is not a full
            # state fallback.
            return {}
        getter = getattr(sandbox, "get_bounded_state", None)
        if not callable(getter) or not inspect.iscoroutinefunction(getter):
            raise RuntimeError("BoundedStateAcquisitionUnavailable")
        state = await getter(projection)
        if not isinstance(state, dict):
            raise RuntimeError("BoundedStateAcquisitionInvalid")
        return state

    def _capture_telemetry(self):
        """Captures hardware resource metrics for forensic gradient analysis."""
        if not psutil:
            return

        try:
            process = psutil.Process(os.getpid())
            mem_info = process.memory_info()

            # Simplified Telemetry Packet (Enterprise-Ready)
            metrics = {
                "timestamp": time.time(),
                "cpu_percent": process.cpu_percent(),
                "rss_mb": mem_info.rss / (1024 * 1024),
                "vms_mb": mem_info.vms / (1024 * 1024),
                "disk_usage_percent": psutil.disk_usage(os.getcwd()).percent,
            }
            self.resource_telemetry.append(metrics)

            # [Forensic Sidecar] Export to CSV for industrial audit
            # Standard: Appends current turn telemetry to the pre-initialized CSV.
            self.forensics.record_telemetry(metrics)
        except Exception as e:
            logger.warning(f"   [Session] Telemetry capture failed: {e}", exc_info=True)


# Public Session alias
Session = SessionManager


class _InterpreterEventBridge:
    """Adapts WorkflowInterpreter emissions onto the session EventEmitter."""

    def __init__(self, bus: Any):
        self._bus = bus
        self.emission_failures: int = 0

    def emit(self, name: Any, data: dict[str, Any]) -> None:
        try:
            self._bus.emit(name, data)
        except Exception:  # noqa: BLE001 - telemetry must never crash active workflow
            self.emission_failures += 1
            logger.warning(
                "Interpreter audit event emission failed for '%s' (total failures: %d). "
                "Evidentiary completeness degraded.",
                name,
                self.emission_failures,
                exc_info=True,
            )
