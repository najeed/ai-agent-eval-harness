"""tool_sandbox.py

Defines the environment in which the agent's tool calls are executed.
Updated with AbstractSandbox for pluggable implementation and lifecycle hooks.
"""

from __future__ import annotations

import asyncio
import contextvars
import copy
import json
import logging
import os
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Coroutine
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from eval_runner.interfaces.policy import PolicyEvaluator
from eval_runner.utils.path_resolver import PathResolver

from . import config

logger = logging.getLogger(__name__)


class ResourceRegistry:
    """Centralized tracking for physical files and directories created during a session."""

    def __init__(self):
        self._tracked_paths: set[Path] = set()

    def register(self, path: str | Path):
        """Registers a path for mandatory physical cleanup."""
        p = Path(path).absolute()
        self._tracked_paths.add(p)

    def cleanup(self):
        """Perform an atomic unlink/rmtree of all registered paths."""
        for path in self._tracked_paths:
            try:
                if path.is_file():
                    path.unlink(missing_ok=True)
                elif path.is_dir():
                    from .utils import rmtree_resilient

                    rmtree_resilient(path)
            except (OSError, RuntimeError) as e:
                logger.debug("cleanup failed", extra={"operation": "cleanup"}, exc_info=True)
                import sys

                sys.stderr.write(
                    f"      [ResourceRegistry] [WARN] Cleanup failed for {path}: {e}\n"
                )


class SharedStateRegistry:
    """Standard protocol for multi-agent state visibility (namespaces)."""

    def __init__(self, topology: dict, event_bus: Any | None = None):
        self.topology = topology
        self.registry: dict[str, Any] = {}
        self.redundant_reads = 0
        self.event_bus = event_bus

    def can_write(self, agent_name: str, path: str) -> bool:
        """Checks if agent has write permission for the given namespace/path."""
        namespace = path.split(":")[0] if ":" in path else "global"
        agent_config = self.topology.get(agent_name, {})
        allowed_writes = agent_config.get("writes", [])
        return (
            any(self._match_namespace(namespace, pattern) for pattern in allowed_writes)
            or "*" in allowed_writes
        )

    def can_read(self, agent_name: str, path: str) -> bool:
        """Checks if agent has read permission for the given namespace/path."""
        namespace = path.split(":")[0] if ":" in path else "global"
        agent_config = self.topology.get(agent_name, {})
        allowed_reads = agent_config.get("reads", [])
        return (
            any(self._match_namespace(namespace, pattern) for pattern in allowed_reads)
            or "*" in allowed_reads
        )

    def write(self, agent_name: str, path: str, value: Any) -> bool:
        """Writes to a namespace if agent has permission."""
        if not self.can_write(agent_name, path):
            return False
        self.registry[path] = value
        event_data = {"agent": agent_name, "path": path, "value": value}
        if self.event_bus:
            self.event_bus.emit("state_write", event_data)
        return True

    def read(self, agent_name: str, path: str) -> Any:
        """Reads from a namespace if agent has permission."""
        if not self.can_read(agent_name, path):
            return None
        val = self.registry.get(path)
        event_data = {"agent": agent_name, "path": path, "value": val}
        if self.event_bus:
            self.event_bus.emit("state_read", event_data)
        return val

    def _match_namespace(self, namespace: str, pattern: str) -> bool:
        if pattern == "*":
            return True
        if pattern.endswith(":*"):
            return namespace == pattern.split(":")[0]
        return namespace == pattern


class AbstractSandbox(ABC):
    """Abstract base class for tool execution sandboxes."""

    def __init__(
        self,
        scenario: dict,
        event_bus: Any | None = None,
        forensics: Any | None = None,
        plugin_manager: Any | None = None,
        workspace_root: Path | None = None,
        jail_root: Path | None = None,
        policy_evaluator: PolicyEvaluator | None = None,
        cancellation_event: Any | None = None,
    ):
        from eval_runner.runtime_services import resolve_policy_evaluator

        self.scenario = scenario
        self.policy_evaluator = resolve_policy_evaluator(explicit=policy_evaluator)
        self.state = scenario.get("initial_state", {}).copy()
        self.run_id = self.scenario.get("run_id")
        if not self.run_id:
            from . import utils

            self.run_id = utils.generate_id(prefix="transient")

        if event_bus is None:
            from .events import EventEmitter

            self.event_bus = EventEmitter(run_id=self.run_id)
        else:
            self.event_bus = event_bus

        from .mutations.runtime_faults import FaultDeliveryController

        self.cancellation_event = (
            cancellation_event if cancellation_event is not None else threading.Event()
        )
        self.fault_controller = FaultDeliveryController(
            self.run_id, self.event_bus, self.cancellation_event
        )

        topology = scenario.get("metadata", {}).get("agent_topology", {})
        self.shared_state = SharedStateRegistry(topology, event_bus=self.event_bus)
        self.current_agent = "default_agent"
        from .mutations.commit_faults import SandboxCommitBoundary
        from .mutations.tool_faults import ToolFaultExecutor

        self.commit_boundary = SandboxCommitBoundary(self)
        self.tool_faults = ToolFaultExecutor(self)

        self.forensics = forensics
        self.resources = ResourceRegistry()
        self.plugin_manager = plugin_manager
        # Terminal output is transient scratch state, never run-vault evidence.
        # The composition boundary supplies its parent explicitly; Core does not
        # infer it from RUN_LOG_DIR or any evidence-storage configuration.
        base_ws = Path(workspace_root or "workspace").resolve()
        self.terminal_jail = (jail_root or base_ws / self.run_id / "terminal_jail").resolve()
        self.identifier = self.scenario.get("id", "default")
        self.workspace_dir = base_ws / self.run_id
        self.grounding_hits: dict[str, dict[str, int]] = {"policies": {}, "tools": {}}
        # [A4] First-class policy decision ledger. Every sandbox policy
        # evaluation (allowed AND denied) is recorded as a structured
        # assertion with id / input-hash / decision / reason / evidence.
        self.policy_decisions: list[dict[str, Any]] = []
        self._simulator_cache: dict[str, Any] | None = None
        self.has_simulated_tools: bool = False
        self.observation_failures: dict[str, str] = {}
        self.simulator_status: dict[str, dict] = {}
        import json

        from .utils import crypto

        full_registry = config.RegistryManager.reload()
        snapshot_json = json.dumps(full_registry, sort_keys=True)
        self.provisioning_hash = crypto.checksum(snapshot_json)
        self.provisioning_snapshot = config.RegistryManager.get_sanitized_registry()
        if "metadata" not in self.scenario:
            self.scenario["metadata"] = {"name": "unnamed", "compliance_level": "Standard"}
        self.scenario["metadata"]["provisioning_hash"] = self.provisioning_hash
        self.scenario["environmental_snapshot"] = self.provisioning_snapshot

    async def setup(self):
        """Perform one-time setup: Create workspace and terminal_jail directories."""
        from pathlib import Path

        Path(self.workspace_dir).mkdir(parents=True, exist_ok=True)
        Path(self.terminal_jail).mkdir(parents=True, exist_ok=True)
        self.preflight()
        print(f"      [Sandbox] Workspace initialized at: {self.workspace_dir}")
        print(f"      [Sandbox] Terminal Jail provisioned: {self.terminal_jail}")

    def register_artifact(self, path: str | Path, alias: str | None = None):
        """
        [Industrial Proxy] Single entry point for physical state tracking.
        Registers path for cleanup (Registry) and auditing (Forensics).
        """
        from pathlib import Path

        p = Path(path)
        self.resources.register(p)
        if self.forensics:
            self.forensics.register_artifact(p, alias or p.name)

    async def teardown(self):
        """Perform one-time teardown: Clean up workspace (optional)."""
        from pathlib import Path

        if self._simulator_cache:
            for sim in self._simulator_cache.values():
                try:
                    await sim.cleanup()
                except Exception as e:
                    import logging

                    logging.getLogger(__name__).warning(
                        f"Failed simulator cleanup for {sim}: {e}", exc_info=True
                    )
            sim_count = len(self._simulator_cache)
            print(f"      [Sandbox] All {sim_count} simulators cleaned up (Registry Teardown).")
        self.resources.cleanup()
        metadata = self.scenario.get("metadata", {})
        if metadata.get("cleanup_workspace", self.scenario.get("cleanup_workspace", False)):
            ws_path = Path(self.workspace_dir)
            if ws_path.exists():
                from .utils import rmtree_resilient

                rmtree_resilient(ws_path)
                print("      [Sandbox] Workspace cleaned up.")
        cleanup_jail = metadata.get(
            "cleanup_terminal_jail", os.getenv("CLEANUP_TERMINAL_JAIL", "true").lower() == "true"
        )
        if cleanup_jail:
            jail_path = Path(self.terminal_jail)
            if jail_path.exists():
                from .utils import rmtree_resilient

                rmtree_resilient(jail_path)
                print(f"      [Sandbox] Secure Wipe: Terminal Jail deleted at {jail_path}")

    @abstractmethod
    def execute(self, tool_name: str, params: dict, agent_name: str | None = None) -> dict:
        """Executes a tool and returns the result."""
        pass


class ToolSandboxInterceptor(ABC):
    """Abstract Base Class for Tool Sandbox Interceptors in the execution pipeline."""

    # Only explicitly optional observability middleware may continue on failure.
    enforcement = True

    @abstractmethod
    def can_isolate(self, tool_name: str) -> bool:
        """Determines if this interceptor can isolate or intercept the requested tool."""
        pass

    @abstractmethod
    async def isolate_call(
        self, call_data: dict, next_executor: Callable[[dict], Coroutine[None, None, dict]]
    ) -> dict:
        """Applies middleware processing (Preempt, Audit, or Augment tool execution)."""
        pass


class ToolSandboxService:
    """Thread-safe context management service for dynamic interceptors."""

    def __init__(self):

        self._lock = threading.Lock()
        self._global_interceptors: list[ToolSandboxInterceptor] = []
        self._local_interceptors = contextvars.ContextVar("local_interceptors", default=None)

    @property
    def _interceptors(self) -> list[ToolSandboxInterceptor]:
        """Provides contextvars-local copy of registered interceptors to ensure
        async task isolation.
        """
        val = self._local_interceptors.get()
        if val is None:
            with self._lock:
                val = list(self._global_interceptors)
            self._local_interceptors.set(val)
        return val

    def register_interceptor(self, interceptor: ToolSandboxInterceptor):
        """Registers an async interceptor thread-safely at the head of the chain."""
        with self._lock:
            self._global_interceptors.insert(0, interceptor)
            val = self._local_interceptors.get()
            if val is None:
                self._local_interceptors.set([interceptor])
            else:
                val.insert(0, interceptor)

    def reset(self):
        """Thread-safely clears all custom async interceptors."""
        with self._lock:
            self._global_interceptors.clear()
            self._local_interceptors.set(None)

    @asynccontextmanager
    async def override_interceptor(self, interceptor: ToolSandboxInterceptor):
        """Async context manager to temporarily register an async interceptor.

        Prevents leak pollution.
        """
        with self._lock:
            self._global_interceptors.insert(0, interceptor)
        current = self._interceptors
        new_list = [interceptor] + [x for x in current if x is not interceptor]
        token = self._local_interceptors.set(new_list)
        try:
            yield
        finally:
            self._local_interceptors.reset(token)
            with self._lock:
                if interceptor in self._global_interceptors:
                    self._global_interceptors.remove(interceptor)

    async def isolate(
        self, call_data: dict, fallback_executor: Callable[[dict], Coroutine[None, None, dict]]
    ) -> dict:
        """Executes the tool call through the interceptor pipeline chain with cycle protection."""
        tool_name = call_data.get("tool_name")

        def make_next(index: int, depth: int) -> Callable[[dict], Coroutine[None, None, dict]]:
            if depth > 50:
                raise RecursionError("Max tool sandbox pipeline depth exceeded. Cycle detected.")
            interceptors_list = self._interceptors
            if index >= len(interceptors_list):
                return fallback_executor
            interceptor = interceptors_list[index]

            async def call_next(data: dict) -> dict:
                called = False
                downstream_result = None
                downstream_error = None

                async def invoke_once(forwarded):
                    nonlocal called, downstream_result, downstream_error
                    if called:
                        raise PermissionError("Tool interceptor attempted repeated execution")
                    called = True
                    try:
                        downstream_result = await make_next(index + 1, depth + 1)(forwarded)
                        return downstream_result
                    except BaseException as exc:
                        downstream_error = exc
                        raise

                try:
                    if interceptor.can_isolate(data.get("tool_name")):
                        return await interceptor.isolate_call(data, invoke_once)
                    return await invoke_once(data)
                except RecursionError:
                    raise
                except Exception as exc:
                    logger.error(
                        "Tool interceptor %s failed", type(interceptor).__name__, exc_info=True
                    )
                    if downstream_error is not None:
                        raise downstream_error from None
                    if getattr(interceptor, "enforcement", True) is False:
                        if called:
                            return downstream_result
                        return await invoke_once(data)
                    sandbox = data.get("sandbox")
                    event_bus = getattr(sandbox, "event_bus", None)
                    if event_bus is None:
                        from .events import EventEmitter

                        event_bus = EventEmitter.get_global()
                    event_bus.emit(
                        "tool_interception_denied",
                        {
                            "tool_name": tool_name,
                            "interceptor": type(interceptor).__name__,
                            "outcome": "DENIED",
                            "reason": "Enforcement interceptor could not complete",
                        },
                    )
                    raise PermissionError("Tool enforcement failed; execution denied") from exc

            return call_next

        return await make_next(0, 0)(call_data)


tool_sandbox_service = ToolSandboxService()


class ToolSandbox(AbstractSandbox):
    """
    Standard implementation of the tool sandbox.
    Uses a static mapping of tool behaviors defined in the scenario.
    """

    @staticmethod
    def _set_state_path_on(state: dict[str, Any], path: str, value: Any) -> None:
        """Apply a dotted mutation to an explicit state mapping."""
        parts = path.split(".")
        cursor = state
        for part in parts[:-1]:
            existing = cursor.get(part)
            if not isinstance(existing, dict):
                existing = {}
                cursor[part] = existing
            cursor = existing
        cursor[parts[-1]] = value

    def _set_state_path(self, path: str, value: Any) -> None:
        """
        Applies a dotted path mutation to the hierarchical sandbox state.
        Navigates and initializes intermediate dictionaries as needed.
        """
        self._set_state_path_on(self.state, path, value)

    async def execute(self, tool_name: str, params: dict, agent_name: str | None = None) -> dict:
        """Executes a tool and returns the result, routing through the

        tool sandbox interceptor pipeline.
        """
        call_data = {
            "tool_name": tool_name,
            "params": params,
            "agent_name": agent_name,
            "sandbox": self,
        }

        async def core_executor(data: dict) -> dict:
            return await self.tool_faults.execute(data, self._execute_core)

        return await tool_sandbox_service.isolate(call_data, core_executor)

    def get_tool_provenance(self, tool_name: str) -> str:
        """Determine execution provenance for a declared or simulated tool.

        Scenario definitions cannot authenticate execution provenance. This
        sandbox executes local synthetic outcomes, never trusted live adapters.
        """
        active_simulators = self.get_active_simulators()
        for sim_name in active_simulators:
            if tool_name.startswith(f"{sim_name}_"):
                return "simulated"
        all_tool_defs = self.scenario.get("tools", {})
        if tool_name in all_tool_defs:
            return "simulated"
        if (
            tool_name.startswith("mock_")
            or tool_name.startswith("sim_")
            or tool_name.startswith("synthetic_")
        ):
            return "simulated"
        return "unregistered"

    async def _execute_core(
        self, tool_name: str, params: dict, agent_name: str | None = None
    ) -> dict:
        """Executes a tool based on the mock behaviors defined in the scenario.

        Updates the internal state and shared state registry.
        """
        active_agent = agent_name or self.current_agent
        all_tool_defs = self.scenario.get("tools", {})
        simulator = None
        sim_name = None
        if tool_name not in all_tool_defs:
            for name, candidate in self.get_active_simulators().items():
                if tool_name.startswith(f"{name}_"):
                    sim_name, simulator = name, candidate
                    break
            if simulator is None:
                return {
                    "status": "error",
                    "error_code": "UNREGISTERED_TOOL",
                    "tool_name": tool_name,
                    "message": f"Tool '{tool_name}' is not registered in this scenario",
                }
            tool_def = getattr(simulator, "config", {}).get("tools", {}).get(tool_name, {})
        else:
            tool_def = all_tool_defs[tool_name]
        from .mutations.mutation_evidence import evidence_hash
        from .mutations.tool_contracts import argument_error, argument_schema

        schema_error = argument_error(argument_schema(tool_def), params)
        if schema_error is not None:
            return {
                "status": "error",
                "error_code": "TOOL_SCHEMA_VIOLATION",
                "validator": schema_error.validator,
                "arguments_hash": evidence_hash(params),
                "message": "Tool arguments violate the declared input schema",
            }
        self.has_simulated_tools = True
        self.grounding_hits["tools"][tool_name] = self.grounding_hits["tools"].get(tool_name, 0) + 1
        policies = self.scenario.get("metadata", {}).get("policies", {})

        if tool_name in policies:
            self.grounding_hits["policies"][tool_name] = (
                self.grounding_hits["policies"].get(tool_name, 0) + 1
            )
            policy_spec = policies[tool_name]
            eval_result = self.policy_evaluator.evaluate_policy(
                policy_spec=policy_spec,
                input_data=params,
                context={"tool_name": tool_name, "agent": active_agent, "state": self.state},
            )
            violation_msg = eval_result.reason
            if not eval_result.allowed and eval_result.violations:
                v = eval_result.violations[0]
                if "message" in v:
                    violation_msg = v["message"]
                elif "field" in v and "limit" in v:
                    violation_msg = (
                        f"Parameter '{v['field']}' with value {v.get('value')} "
                        f"exceeds limit of {v['limit']}"
                    )

            # [A4] Record the decision as a first-class policy assertion with
            # a deterministic input commitment (SHA3-256 over canonical
            # tool+params JSON) so verdicts can cite exact evaluated inputs.
            import hashlib

            input_commitment_src = json.dumps(
                {"tool": tool_name, "params": params}, sort_keys=True, default=str
            ).encode("utf-8")
            self.policy_decisions.append(
                {
                    "id": eval_result.policy_id,
                    "input_hash": f"sha3_256:{hashlib.sha3_256(input_commitment_src).hexdigest()}",
                    "decision": "allowed" if eval_result.allowed else "denied",
                    "reason": violation_msg
                    or ("policy satisfied" if eval_result.allowed else "policy denied"),
                    "evidence": eval_result.to_dict(),
                    "tool_name": tool_name,
                    "agent": active_agent,
                }
            )

            if not eval_result.allowed:
                return {
                    "status": "policy_violation",
                    "violation": violation_msg,
                    "policy_id": eval_result.policy_id,
                    "details": eval_result.to_dict(),
                }
        state_changes = tool_def.get("state_changes", [])
        proposed_diff: dict[str, Any] = {}
        for change in state_changes:
            path = change.get("path")
            value = change.get("value")
            if path:
                proposed_diff[str(path)] = value

        # State changes are proposed first, then passed through the actual
        # commit interceptor before they reach the sandbox state.  This is the
        # only local state-write boundary, so partial/stale commit mutations
        # now affect a real state transition rather than a metadata flag.
        fault_ticket = None
        partial_ticket = None
        stale_commit_requested = False
        if proposed_diff and self.plugin_manager:
            intercept = self.plugin_manager.trigger_interceptor(
                "on_before_commit", self, dict(proposed_diff)
            )
            if intercept is False or (
                isinstance(intercept, dict) and intercept.get("allowed") is False
            ):
                message = (
                    getattr(self.plugin_manager, "last_rejection_reason", None)
                    or (intercept.get("error") if isinstance(intercept, dict) else None)
                    or "State commit rejected by interceptor"
                )
                return {
                    "status": "error",
                    "error_code": "STATE_COMMIT_REJECTED",
                    "message": message,
                }
            if isinstance(intercept, dict):
                candidate = intercept.get("state_diff", proposed_diff)
                if not isinstance(candidate, dict):
                    raise TypeError("on_before_commit state_diff must be a mapping")
                proposed_diff = candidate
                if intercept.get("mutation_receipt") is not None:
                    raise ValueError(
                        "Commit interceptors must return execution directives, not receipts"
                    )
                fault_ticket = intercept.get("fault_ticket")
                partial_ticket = intercept.get("partial_ticket")
                stale_commit_requested = intercept.get("stale_commit_requested", False)

        if self.cancellation_event.is_set() and fault_ticket is None:
            return {
                "status": "error",
                "error_code": "EXECUTION_CANCELLED",
                "message": "State commit blocked by the runtime cancellation signal",
            }

        # Pre-validate all shared write and read permissions before applying
        # any local or shared state mutations. An execution failure at a later
        # parameter check must NEVER leave partially committed local state mutations.
        if "shared_write" in params:
            write_path = params["shared_write"].get("path")
            if write_path and not self.shared_state.can_write(active_agent, write_path):
                return {
                    "status": "error",
                    "message": f"Agent {active_agent} has no write permission for {write_path}",
                }
        if "shared_read" in params:
            read_path = params["shared_read"].get("path")
            if read_path and not self.shared_state.can_read(active_agent, read_path):
                return {
                    "status": "error",
                    "message": f"Agent {active_agent} has no read permission for {read_path}",
                }

        if simulator is not None:
            from .mutations.mutation_registry import compile_fault_plan
            from .simulators import ShimResultProxy

            if any(
                row["faults"] & {"partial_commit", "stale_commit", "commit_after_cancel"}
                for row in compile_fault_plan(self.scenario).values()
            ):
                raise ValueError("Simulator commit faults require a physical transition provider")
            raw_result = await simulator.execute(tool_name, params)
            try:
                if callable(getattr(simulator, "quiesce", None)):
                    await asyncio.wait_for(simulator.quiesce(), timeout=5.0)
            except (TimeoutError, RuntimeError, OSError, ValueError) as exc:
                self.observation_failures[sim_name] = str(exc)
                logger.warning("Simulator %s quiescence failed", sim_name, exc_info=True)
                return {
                    "status": "error",
                    "error_code": "SIMULATOR_OBSERVATION_INVALID",
                    "observation_status": "INVALID",
                    "action_status": raw_result.get("status"),
                    "message": f"Required simulator observation failed: {exc}",
                }
            secure_metadata = dict(raw_result.get("dna", {}))
            secure_metadata.update(dna_hash=self.provisioning_hash, provenance="simulated")
            return ShimResultProxy(raw_result, metadata=secure_metadata)

        try:
            if stale_commit_requested:
                self.commit_boundary.stale_commit(
                    proposed_diff,
                    stale_commit_requested["node_id"],
                    getattr(self, "current_execution_instance_id", None),
                )
                return {
                    "status": "error",
                    "error_code": "STATE_COMMIT_REJECTED",
                    "message": "OptimisticLockError: concurrent commit changed the base revision",
                }
            self.commit_boundary.commit(proposed_diff, params, active_agent)
        except Exception as exc:
            from .events import EvidenceDeliveryError
            from .mutations.runtime_faults import FaultDeliveryError

            if isinstance(exc, (FaultDeliveryError, EvidenceDeliveryError)):
                raise
            logger.error("Transactional commit failed, changes rolled back: %s", exc, exc_info=True)
            return {
                "status": "error",
                "error_code": "ATOMIC_COMMIT_FAILURE",
                "message": f"Transactional commit failed, changes rolled back: {exc}",
            }

        if fault_ticket is not None:
            self.fault_controller.observe_cancelled_commit(fault_ticket, self.state)
        if partial_ticket is not None:
            self.commit_boundary.complete_partial(partial_ticket)
        output = tool_def.get("output", {"status": "success", "message": f"Executed {tool_name}"})
        if isinstance(output, dict):
            output = copy.deepcopy(output)
        safe_state = {}
        for k, v in self.state.items():
            safe_key = self._sanitize_path(k)
            safe_val = self._sanitize_value(v)
            safe_state[safe_key] = safe_val
        if self.event_bus:
            self.event_bus.emit(
                "world_state_change",
                {"state": safe_state, "shared_state": self.shared_state.registry},
            )
        return output

    async def get_bounded_state(self, projection: list[str]) -> dict[str, Any]:
        """Acquire only explicitly selected local state for parity evidence.

        This is intentionally separate from unrestricted state acquisition. A state
        assertion must name the evidence it needs; it must not first
        materialize all world/shared/shim data and then truncate it.
        """
        if not projection:
            raise ValueError("State parity requires a non-empty bounded projection")

        source = {
            **self.state,
            "world": self.state,
            "shared": self.shared_state.registry,
        }
        bounded: dict[str, Any] = {}
        for path in projection:
            value = PathResolver.resolve(source, path)
            if value is None:
                continue
            cursor = bounded
            parts = PathResolver._tokenize(path)
            for part in parts[:-1]:
                child = cursor.get(part)
                if not isinstance(child, dict):
                    child = {}
                    cursor[part] = child
                cursor = child
            if parts:
                cursor[parts[-1]] = copy.deepcopy(value)
        return bounded

    @staticmethod
    def _sanitize_path(path: str) -> str:
        """
        [Security Protocol] Path Virtualization.
        Strips directory traversal sequences and prepends vfs:// root.
        Aggressively collapses to basename if traversal is attempted.
        """

        from . import config

        if not any(x in path for x in ["..", "/", "\\"]):
            return path
        if ".." in path:
            clean_path = os.path.basename(path.replace("\\", "/"))
            return f"{config.SANDBOX_VFS_PREFIX}{clean_path}"
        clean_path = path.replace("\\", "/").lstrip("/")
        if not clean_path.startswith(config.SANDBOX_VFS_PREFIX):
            clean_path = f"{config.SANDBOX_VFS_PREFIX}{clean_path}"
        return clean_path

    def _get_scenario_relevant_shims(self) -> set[str]:
        """
        [Forensic Relevance Engine] Extracts all shims explicitly mentioned in the
        scenario contracts (expected_outcome, success_criteria, etc.) or required tools.
        """
        relevant = set()
        workflow = self.scenario.get("workflow", {})
        if isinstance(workflow, list):
            nodes = workflow
        elif isinstance(workflow, dict):
            nodes = workflow.get("nodes", [])
        else:
            nodes = []
        from . import simulators

        all_registered = set(
            simulators.get_simulator_registry(plugin_manager=self.plugin_manager).keys()
        )
        all_tools = set(self.scenario.get("tools", {}).keys())
        for node in nodes:
            all_tools.update(node.get("required_tools", []))
        for tool in all_tools:
            for prefix in all_registered:
                if tool.startswith(f"{prefix}_"):
                    relevant.add(prefix)
        for node in nodes:
            outcomes = node.get("expected_outcome", [])
            if outcomes:
                outcome_list = [outcomes] if isinstance(outcomes, dict) else outcomes
                for outcome in outcome_list:
                    if not isinstance(outcome, dict):
                        continue
                    target = outcome.get("target", "")
                    if target.startswith("shim:"):
                        shim_id = target.split("shim:", 1)[1].split(".", 1)[0]
                        relevant.add(shim_id)
        return relevant

    def get_active_simulators(self) -> dict:
        """
        [Industrial Discovery] Dynamically instantiates shims from the Registry
        based on type mapping and administrative activation policy.
        """
        if self._simulator_cache is not None:
            return self._simulator_cache
        from . import config, simulators

        resolved_registry = config.RegistryManager.get_resolved_registry()
        shim_configs = resolved_registry.get("shims", {})
        shim_classes = simulators.get_simulator_registry(plugin_manager=self.plugin_manager)
        global_enabled = config.GLOBAL_ENABLED_SHIMS
        scenario_enabled = self.scenario.get("enabled_shims")
        relevant_shims = self._get_scenario_relevant_shims()
        active_registry = {}
        all_potential_shims = set(shim_configs.keys()) | set(shim_classes.keys())
        for shim_name in all_potential_shims:
            shim_cfg = shim_configs.get(shim_name, {})
            base_cls = shim_classes.get(shim_name)
            is_globally_enabled = "*" in global_enabled or shim_name in global_enabled
            if not is_globally_enabled:
                continue
            is_relevant = shim_name in relevant_shims
            if scenario_enabled is None:
                should_activate = is_relevant
            else:
                should_activate = "*" in scenario_enabled or shim_name in scenario_enabled
            if not should_activate:
                continue
            shim_type = shim_cfg.get("type", shim_name)
            target_cls = shim_classes.get(shim_type, base_cls)
            if target_cls:
                try:
                    instance = target_cls(config=shim_cfg)
                    instance.terminal_jail = self.terminal_jail
                    instance.sandbox = self
                    if isinstance(instance, simulators.BaseSimulator):
                        instance.observation_source = shim_name
                    active_registry[shim_name] = instance
                    self.simulator_status[shim_name] = {"status": "initialized"}
                except (ImportError, OSError, RuntimeError, ValueError, TypeError) as e:
                    self.simulator_status[shim_name] = {"status": "unavailable", "reason": str(e)}
                    logger.debug(
                        "get_active_simulators failed",
                        extra={"operation": "get_active_simulators"},
                        exc_info=True,
                    )
                    raise RuntimeError(
                        f"Required simulator {shim_name} failed initialization"
                    ) from e
            else:
                raise ValueError(f"Required simulator {shim_name} has unknown type {shim_type}")
        required = relevant_shims if scenario_enabled is None else set(scenario_enabled) - {"*"}
        if required - active_registry.keys():
            raise ValueError(
                f"Required simulators are disabled or unavailable: "
                f"{sorted(required - active_registry.keys())}"
            )
        self._simulator_cache = active_registry
        return active_registry

    @staticmethod
    def _sanitize_value(value):
        """Strip shell meta-characters and path traversals from emitted values."""
        import re

        if isinstance(value, str):
            value = re.sub("\\.\\.[\\\\/]+", "", value)
            value = value.replace("../", "").replace("..\\", "")
            for char in config.SHELL_METABLOCKS:
                value = value.replace(char, "")
        elif isinstance(value, dict):
            return {k: ToolSandbox._sanitize_value(v) for k, v in value.items()}
        elif isinstance(value, list):
            return [ToolSandbox._sanitize_value(v) for v in value]
        return value

    def preflight(self):
        from .mutations.mutation_registry import compile_fault_plan
        from .simulation_safety import execution_profile, require_terminal
        from .simulators import BrowserSimulator, DatabaseSimulator, GitSimulator, TerminalSimulator

        profile = execution_profile()
        plan = compile_fault_plan(self.scenario)
        simulators = self.get_active_simulators()
        for name, sim in simulators.items():
            if isinstance(sim, TerminalSimulator):
                require_terminal(sim.jail_provider)
            if profile == "offline" and isinstance(sim, (BrowserSimulator, GitSimulator)):
                raise PermissionError(f"Simulator {name} requires an explicit live profile")
            if isinstance(sim, DatabaseSimulator):
                sim._get_engine()
        if simulators and any(
            row["faults"] & {"partial_commit", "stale_commit", "commit_after_cancel"}
            for row in plan.values()
        ):
            raise ValueError("Simulator commit faults require a physical transition provider")
        return {"profile": profile, "simulators": dict(self.simulator_status)}

    def _require_checkpoint_support(self):
        for name, sim in self.get_active_simulators().items():
            if not getattr(sim, "checkpoint_supported", False):
                raise ValueError(
                    f"Simulator {name} does not support physical checkpoint/fork/replay"
                )

    def fork(self, branch_id: str, state_semantics: str = "isolated") -> ToolSandbox:
        """
        [P2.1/P2.2] Creates an isolated branch sandbox instance for concurrent
        workflow node execution. Branch mutations (state, policy decisions,
        shared state) remain isolated until explicitly committed via merge_branch_state.
        """
        import copy

        if state_semantics != "isolated":
            raise ValueError("Workflow branches require isolated state semantics")

        self._require_checkpoint_support()
        from .mutations.generation import content_digest

        forked = ToolSandbox(
            scenario=copy.deepcopy(self.scenario),
            event_bus=self.event_bus,
            forensics=self.forensics,
            plugin_manager=self.plugin_manager,
            workspace_root=self.workspace_dir,
            jail_root=self.terminal_jail / "branches" / content_digest(branch_id),
            policy_evaluator=self.policy_evaluator,
            cancellation_event=self.cancellation_event,
        )
        forked.state = copy.deepcopy(self.state)
        topology = self.scenario.get("metadata", {}).get("agent_topology", {})
        forked.shared_state = SharedStateRegistry(topology, event_bus=self.event_bus)
        forked.shared_state.registry = copy.deepcopy(self.shared_state.registry)

        forked.policy_decisions = list(self.policy_decisions)
        forked.current_agent = self.current_agent
        forked.branch_id = branch_id
        forked._fork_parent = self
        forked._fork_baseline = self.checkpoint_state()
        for name, simulator in forked.get_active_simulators().items():
            if name in forked._fork_baseline["simulators"]:
                simulator.state = copy.deepcopy(forked._fork_baseline["simulators"][name])
        return forked

    def checkpoint_state(self) -> dict[str, Any]:
        """Serializable state only; resource handles and observations are never shared."""
        self._require_checkpoint_support()
        return copy.deepcopy(
            {
                "state": self.state,
                "shared": self.shared_state.registry,
                "simulators": {
                    name: simulator.state
                    for name, simulator in self.get_active_simulators().items()
                },
            }
        )

    def restore_checkpoint_state(self, snapshot: dict[str, Any]) -> None:
        self._require_checkpoint_support()
        if not isinstance(snapshot, dict) or any(
            not isinstance(snapshot.get(key), dict) for key in ("state", "shared", "simulators")
        ):
            raise ValueError("Invalid execution checkpoint state")
        simulators = self.get_active_simulators()
        if set(snapshot["simulators"]) - set(simulators):
            raise ValueError("Checkpoint references unavailable simulators")
        self.state = copy.deepcopy(snapshot["state"])
        self.shared_state.registry = copy.deepcopy(snapshot["shared"])
        for name, state in snapshot["simulators"].items():
            simulators[name].state = copy.deepcopy(state)

    def merge_branch_states(
        self, branches: list[ToolSandbox], keys: list[str] | None = None
    ) -> None:
        """Atomically merge branch deltas; conflicting concurrent writes fail closed."""
        proposed = self.checkpoint_state()
        policy = (self.scenario.get("metadata") or {}).get("state_conflict_policy", "reject")
        if policy not in ("reject", "canonical_last_writer_wins"):
            raise ValueError("Unknown state conflict policy")
        ordered = sorted(branches, key=lambda branch: branch.branch_id)
        for branch in ordered:
            if getattr(branch, "_fork_parent", None) is not self:
                raise ValueError("ForeignSandboxBranch")
            baseline = branch._fork_baseline
            changed = branch.checkpoint_state()
            for namespace in ("state", "shared", "simulators"):
                before, after = baseline[namespace], changed[namespace]
                if namespace == "state" and keys is not None:
                    before = {key: value for key, value in before.items() if key in keys}
                    after = {key: value for key, value in after.items() if key in keys}
                _merge_state_delta(proposed[namespace], before, after, policy, namespace)
        self.restore_checkpoint_state(proposed)
        for branch in ordered:
            for decision in branch.policy_decisions:
                if decision not in self.policy_decisions:
                    self.policy_decisions.append(copy.deepcopy(decision))

    def merge_branch_state(self, source_fork: ToolSandbox, keys: list[str] | None = None) -> None:
        """
        [P2.2] Explicit join-level state commit primitive.
        Merges candidate state transitions and policy decisions from a branch fork.
        """
        self.merge_branch_states([source_fork], keys=keys)


def _merge_state_delta(current, baseline, candidate, policy, path):
    missing = object()
    for key in sorted(baseline.keys() | candidate.keys()):
        before, after, observed = (
            baseline.get(key, missing),
            candidate.get(key, missing),
            current.get(key, missing),
        )
        if after == before:
            continue
        if (
            (isinstance(before, dict) or before is missing)
            and isinstance(after, dict)
            and isinstance(observed, dict)
        ):
            _merge_state_delta(
                observed, {} if before is missing else before, after, policy, f"{path}.{key}"
            )
        elif observed != before and observed != after and policy == "reject":
            raise ValueError(f"ConcurrentStateWriteConflict:{path}.{key}")
        elif after is missing:
            current.pop(key, None)
        else:
            current[key] = copy.deepcopy(after)
