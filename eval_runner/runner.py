from __future__ import annotations

"""
runner.py

Orchestration logic for evaluation tasks.
Supports multi-attempt (pass@k) loops and plugin interception.
Returns first-class EvaluationResult contracts.
"""
import asyncio  # noqa: E402
import logging  # noqa: E402
import os  # noqa: E402
import time  # noqa: E402
import uuid  # noqa: E402
import warnings  # noqa: E402
from abc import ABC, abstractmethod  # noqa: E402
from collections.abc import Mapping  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any  # noqa: E402

from agentv_runtime.results import EvaluationResult  # noqa: E402
from eval_runner.run_event_payloads import (  # noqa: E402
    hitl_resume_payload,
    public_approval_payload,
)

from . import config, events  # noqa: E402
from .context import EvaluationContext  # noqa: E402
from .execution_ir import WorkflowStatus  # noqa: E402
from .reproducibility import (  # noqa: E402
    build_reproducibility_contract,
    fingerprint,
    metric_registry_fingerprint,
)
from .run_lifecycle import RunSuspendedForApproval  # noqa: E402
from .sanitizer import sanitize_credentials  # noqa: E402
from .statistics import compute_attempt_statistics  # noqa: E402

logger = logging.getLogger(__name__)


async def _configuration_io(operation):
    """Off-loop storage/reload work retains borrowed owners through cancellation."""
    task = asyncio.create_task(asyncio.to_thread(operation))
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            logger.debug("Configuration operation failed while draining", exc_info=True)
            break
    if cancelled:
        failure = asyncio.CancelledError()
        try:
            task.result()
        except Exception as exc:
            logger.debug("Cancelled configuration operation retained a failure", exc_info=True)
            failure.configuration_error = exc
        raise failure
    return task.result()


def new_run_id(scenario_id: str) -> str:
    """
    [P0-12] Globally-unique, time-ordered run ID: UUIDv7 suffix (UUID4
    fallback on pre-3.14 interpreters). The legacy integer-second truncation
    allowed concurrent same-scenario collisions that contaminated evidence
    vaults.
    """
    _u7 = getattr(uuid, "uuid7", None)
    unique_suffix = _u7().hex if callable(_u7) else uuid.uuid4().hex
    return f"run-{scenario_id}-{unique_suffix}"


def compile_required_oracle_ids(scenario: dict[str, Any], resolved_policy: Any = None) -> list[str]:
    """
    Compile required_oracle_ids BEFORE execution from the immutable
    scenario/evaluation contract and resolved evaluator policy.
    Guarantees that requirements are never derived from observed outputs.
    """
    req_oracles: list[str] = []

    # 1. Explicit declaration in scenario or metadata
    for declaration in (scenario, scenario.get("metadata") or {}):
        for key in ("required_oracles", "required_oracle_ids"):
            explicit = declaration.get(key)
            if isinstance(explicit, (list, set, tuple)):
                for item in explicit:
                    s_item = str(item).strip()
                    if s_item and s_item not in req_oracles:
                        req_oracles.append(s_item)

    # 1b. Required policy controls are ordinary required oracles.  A policy
    # declaration is certifiable only when it names the exact assertion that
    # will produce its evidence; descriptive labels are not controls.
    policies = (scenario.get("metadata") or {}).get("policies") or {}
    if isinstance(policies, dict):
        for policy_id, policy_spec in policies.items():
            if not isinstance(policy_spec, dict) or policy_spec.get("required") is not True:
                continue
            oracle_id = policy_spec.get("oracle_id")
            if not isinstance(oracle_id, str) or not oracle_id.strip():
                raise ValueError(
                    f"RequiredPolicyMissingOracleId: policy '{policy_id}' must declare oracle_id"
                )
            if oracle_id not in req_oracles:
                req_oracles.append(oracle_id)

    # 2. Compile from Workflow nodes / CompiledEvaluationPlan (fail closed on invalid plan)
    from eval_runner.execution_ir import compile_evaluation_plan

    plan = compile_evaluation_plan(scenario)
    for oid, compiled in plan.oracles.items():
        if getattr(compiled, "required", True):
            s_oid = str(oid).strip()
            if s_oid and s_oid not in req_oracles:
                req_oracles.append(s_oid)

    # 3. Top-level scenario success_criteria or expected_outcome
    for key in ("success_criteria", "expected_outcome", "oracles"):
        val_list = scenario.get(key)
        if isinstance(val_list, list):
            for item in val_list:
                if isinstance(item, dict):
                    oid = item.get("oracle_id") or item.get("id") or item.get("name")
                    is_req = item.get("required", True)
                    if oid and is_req and str(oid) not in req_oracles:
                        req_oracles.append(str(oid))
                elif isinstance(item, str) and item not in req_oracles:
                    req_oracles.append(item)

    return sorted(req_oracles)


class BaseRunner(ABC):
    """Abstract interface for evaluation runners."""

    @abstractmethod
    async def run(
        self,
        scenario: dict,
        attempts: int = 1,
        run_id: str | None = None,
        seed: int | None = None,
        metadata: dict | None = None,
        max_turns: int | None = None,
        provider_submission: bool = False,
    ) -> EvaluationResult:
        pass


class DefaultRunner(BaseRunner):
    """Standard implementation of the evaluation loop."""

    @staticmethod
    def _resolve_source_commit_attribution(adapter_meta: dict[str, Any]) -> tuple[str, str, bool]:
        commit = adapter_meta.get("source_commit") or os.environ.get("AGENT_SOURCE_COMMIT")
        if commit:
            return str(commit), "declared", False
        github_sha = os.environ.get("GITHUB_SHA")
        if github_sha and adapter_meta.get("source_repository"):
            return str(github_sha), "declared", False
        return "unknown", "unknown", False

    @staticmethod
    def _resolve_source_commit(adapter_meta: dict[str, Any]) -> str:
        val, _, _ = DefaultRunner._resolve_source_commit_attribution(adapter_meta)
        return val

    @staticmethod
    def _parse_model_provider_map(parsed: Any) -> list[tuple[str, str]]:
        if not isinstance(parsed, Mapping):
            raise ValueError("Model provider map must be a JSON object")
        entries: list[tuple[str, str]] = []
        for key, val in parsed.items():
            if isinstance(val, (list, tuple)):
                provider = str(key).strip()
                for pattern in val:
                    pat = str(pattern).strip().lower()
                    if pat and provider:
                        entries.append((pat, provider))
            elif isinstance(val, str) and val.strip():
                pat = str(key).strip().lower()
                if pat:
                    entries.append((pat, val.strip()))
        return entries

    @staticmethod
    def _load_configured_model_provider_map(
        adapters_cfg: Mapping[str, Any] | None = None,
    ) -> list[tuple[str, str]]:
        """Load model->provider mappings from adapters.settings.providers.model_provider_map."""
        if not isinstance(adapters_cfg, Mapping):
            from eval_runner.config import RegistryManager

            registry = RegistryManager.get_resolved_registry()
            mesh_adapters = registry.get("adapters") if isinstance(registry, Mapping) else None
            if isinstance(mesh_adapters, Mapping):
                adapters_cfg = mesh_adapters
        if not isinstance(adapters_cfg, Mapping):
            return []
        settings = adapters_cfg.get("settings")
        providers = settings.get("providers") if isinstance(settings, Mapping) else None
        mesh_map = providers.get("model_provider_map") if isinstance(providers, Mapping) else None
        if mesh_map is None:
            return []
        return DefaultRunner._parse_model_provider_map(mesh_map)

    @staticmethod
    def _match_model_provider_pattern(m_norm: str, entries: list[tuple[str, str]]) -> str | None:
        """Match normalized model ID against namespace prefixes first, then bounded families."""
        import re

        if not m_norm:
            return None
        ns_entries = [(pat, prov) for pat, prov in entries if pat.endswith("/")]
        ollama_ns = [pair for pair in ns_entries if pair[0] == "ollama/"]
        other_ns = sorted(
            (pair for pair in ns_entries if pair[0] != "ollama/"),
            key=lambda pair: len(pair[0]),
            reverse=True,
        )
        for pat, prov in ollama_ns + other_ns:
            if m_norm.startswith(pat):
                return prov

        family_entries = sorted(
            ((pat, prov) for pat, prov in entries if not pat.endswith("/")),
            key=lambda pair: len(pair[0]),
            reverse=True,
        )
        for pat, prov in family_entries:
            if pat[-1] in "-_:. ":
                if m_norm.startswith(pat):
                    return prov
            elif pat[-1].isdigit():
                if re.match(rf"^{re.escape(pat)}(?:[-_:.]|$)", m_norm):
                    return prov
            elif re.match(rf"^{re.escape(pat)}(?:[-_:.\d]|$)", m_norm):
                return prov
        return None

    @staticmethod
    def _resolve_model_provider_attribution(
        m: str,
        adapter_meta: dict[str, Any],
        scenario_meta: Mapping[str, Any] | None = None,
        resolved_config: Any | None = None,
    ) -> tuple[str, str, bool]:
        if adapter_meta.get("provider"):
            return str(adapter_meta["provider"]), "declared", True
        if adapter_meta.get("model_provider"):
            return str(adapter_meta["model_provider"]), "declared", True
        if isinstance(scenario_meta, Mapping):
            for key in ("model_provider", "provider"):
                if scenario_meta.get(key):
                    return str(scenario_meta[key]), "declared", True
            agent_cfg = scenario_meta.get("agent")
            if isinstance(agent_cfg, Mapping):
                for key in ("model_provider", "provider"):
                    if agent_cfg.get(key):
                        return str(agent_cfg[key]), "declared", True
        adapters_cfg = getattr(resolved_config, "adapters", None)
        m_norm = (m or "").strip().lower()
        matched = DefaultRunner._match_model_provider_pattern(
            m_norm, DefaultRunner._load_configured_model_provider_map(adapters_cfg)
        )
        if matched:
            return matched, "configured", True
        if adapter_meta.get("framework"):
            return str(adapter_meta["framework"]), "declared", False
        return "unknown", "unknown", False

    @staticmethod
    def _resolve_model_provider(m: str, adapter_meta: dict[str, Any]) -> str:
        val, _, _ = DefaultRunner._resolve_model_provider_attribution(m, adapter_meta)
        return val

    @staticmethod
    def _resolve_tool_versions_attribution(
        scenario: dict[str, Any], adapter_meta: dict[str, Any]
    ) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
        t_vers: dict[str, str] = {}
        t_prov: dict[str, dict[str, Any]] = {}
        scen_tools = scenario.get("tools") or []
        if isinstance(scen_tools, list):
            for i, t in enumerate(scen_tools):
                if isinstance(t, dict):
                    t_name = str(t.get("name") or f"tool_{i}")
                    if t.get("version"):
                        ver_str = str(t["version"])
                        t_vers[t_name] = ver_str
                        t_prov[t_name] = {"value": ver_str, "source": "declared", "verified": False}
                    else:
                        t_vers[t_name] = "unknown"
                        t_prov[t_name] = {
                            "value": "unknown",
                            "source": "unknown",
                            "verified": False,
                        }
                elif isinstance(t, str):
                    t_vers[t] = "unknown"
                    t_prov[t] = {"value": "unknown", "source": "unknown", "verified": False}
        if isinstance(adapter_meta.get("tools"), dict):
            for k, v in adapter_meta["tools"].items():
                v_str = str(v)
                t_vers[k] = v_str
                t_prov[k] = {"value": v_str, "source": "declared", "verified": False}
        return t_vers, t_prov

    @staticmethod
    def _resolve_tool_versions(
        scenario: dict[str, Any], adapter_meta: dict[str, Any]
    ) -> dict[str, str]:
        t_vers, _ = DefaultRunner._resolve_tool_versions_attribution(scenario, adapter_meta)
        return t_vers

    def __init__(
        self,
        run_store: Any | None = None,
        config_resolver: Any | None = None,
        artifact_store: Any | None = None,
        checkpoint_store: Any | None = None,
        policy_evaluator: Any | None = None,
        signing_backend: Any | None = None,
        execution_backend: Any | None = None,
        revision_service: Any | None = None,
        *,
        approval_store: Any | None = None,
        plugin_registry: Any | None = None,
        session_pool: Any | None = None,
        adapters: Mapping[str, Any] | None = None,
    ):
        """Sanity check for required directories and initialize storage / config wiring."""
        Path("scenarios").mkdir(exist_ok=True)
        Path("industries").mkdir(exist_ok=True)
        # Runtime state is project-owned, never process-CWD-owned. Console
        # launches may originate from the UI directory.
        (config.PROJECT_ROOT / ".aes").mkdir(exist_ok=True)

        import threading

        from eval_runner.config_resolver import ConfigResolver
        from eval_runner.runtime_services import resolve_artifact_store, resolve_run_store

        self._dependency_lock = threading.RLock()
        self.run_store = resolve_run_store(explicit=run_store)
        self.config_resolver = config_resolver or ConfigResolver
        self.resolved_config = self.config_resolver.resolve()
        self.artifact_store = resolve_artifact_store(explicit=artifact_store)
        self.checkpoint_store = checkpoint_store
        self.approval_store = approval_store
        self.policy_evaluator = policy_evaluator
        self.signing_backend = signing_backend
        self.execution_backend = execution_backend
        self.revision_service = revision_service
        if plugin_registry is not None and not getattr(plugin_registry, "explicit", False):
            raise ValueError("Explicit plugin composition requires an explicit factory registry")
        self.plugin_registry = plugin_registry
        self.session_pool = session_pool
        if plugin_registry is not None:
            from types import MappingProxyType

            from . import adapters as native

            self.adapters = MappingProxyType(
                dict(adapters)
                if adapters is not None
                else {
                    "http": native.http_adapter,
                    "sse": native.sse_http_adapter,
                    "local": native.local_subprocess_adapter,
                    "socket": native.socket_adapter,
                }
            )
        else:
            self.adapters = adapters

        # Wire dependency graph into execution_backend if supported
        if self.execution_backend and hasattr(self.execution_backend, "set_dependency_graph"):
            self.execution_backend.set_dependency_graph(
                runner=self,
                artifact_store=self.artifact_store,
                checkpoint_store=self.checkpoint_store,
                approval_store=self.approval_store,
                policy_evaluator=self.policy_evaluator,
                signing_backend=self.signing_backend,
                config_resolver=self.config_resolver,
                run_store=self.run_store,
            )

    def set_dependency_graph(
        self,
        artifact_store: Any | None = None,
        checkpoint_store: Any | None = None,
        policy_evaluator: Any | None = None,
        signing_backend: Any | None = None,
        config_resolver: Any | None = None,
        run_store: Any | None = None,
        resolved_config: Any | None = None,
        approval_store: Any | None = None,
    ) -> None:
        """Dynamically configures or updates the runner's extension dependency graph."""
        with self._dependency_lock:
            if artifact_store is not None:
                self.artifact_store = artifact_store
            if checkpoint_store is not None:
                self.checkpoint_store = checkpoint_store
            if approval_store is not None:
                self.approval_store = approval_store
            if policy_evaluator is not None:
                self.policy_evaluator = policy_evaluator
            if signing_backend is not None:
                self.signing_backend = signing_backend
            if config_resolver is not None:
                self.config_resolver = config_resolver
            if run_store is not None:
                self.run_store = run_store
            if resolved_config is not None:
                from agentv_runtime.config import ResolvedRuntimeConfig

                if isinstance(resolved_config, dict):
                    self.resolved_config = ResolvedRuntimeConfig(**resolved_config)
                elif isinstance(resolved_config, ResolvedRuntimeConfig):
                    self.resolved_config = resolved_config

    def _capture_invocation(self):
        import copy

        with self._dependency_lock:
            return copy.copy(self)

    async def run(
        self,
        scenario: dict,
        attempts: int = 1,
        run_id: str | None = None,
        seed: int | None = None,
        metadata: dict | None = None,
        max_turns: int | None = None,
        cancellation_event: Any | None = None,
        resumption_checkpoint: dict | None = None,
        resumption_token: str | None = None,
        provider_submission: bool = False,
        cost_guardrail: Any | None = None,
    ) -> EvaluationResult:
        from types import SimpleNamespace

        invocation = self._capture_invocation()
        invocation._resume_authorization = None
        call = dict(
            scenario=scenario,
            attempts=attempts,
            run_id=run_id,
            seed=seed,
            metadata=metadata,
            max_turns=max_turns,
            cancellation_event=cancellation_event,
            resumption_checkpoint=resumption_checkpoint,
            resumption_token=resumption_token,
            provider_submission=provider_submission,
            cost_guardrail=cost_guardrail,
        )
        if invocation.plugin_registry is None:
            return await invocation._run(**call)
        run_id = run_id or new_run_id(
            str(scenario.get("id") or (scenario.get("metadata") or {}).get("id") or "unknown")
        )
        call["run_id"] = run_id
        from .adapters.common import AdapterSessionPool
        from .flight_recorder import FlightRecorderPlugin

        registry = invocation.plugin_registry.instantiate()
        bus = events.EventEmitter(async_mode=False)
        pool = (
            invocation.session_pool if invocation.session_pool is not None else AdapterSessionPool()
        )
        recorder = None
        telemetry = None
        try:
            recorder = FlightRecorderPlugin(
                run_store=invocation.run_store,
                artifact_store=invocation.artifact_store,
                signing_backend=invocation.signing_backend,
                event_bus=bus,
            )
            from .otel_bridge import OTelTelemetryBridge

            telemetry = OTelTelemetryBridge(event_bus=bus, initialize_provider=False)
            execution = SimpleNamespace(
                registry=registry,
                recorder=recorder,
                event_bus=bus,
                session_pool=pool,
                adapters=invocation.adapters,
                prior_attempt_results=[],
                total_attempts=attempts,
            )
            # Per-run configuration reconciliation may replace the resolved snapshot;
            # it must not mutate another concurrent invocation of this runner.
            return await invocation._run(**call, composition=execution)
        except BaseException as exc:
            if run_id and bus.has_open_capture(run_id):
                context = (metadata or {}).get("runtime_context")
                status = (
                    "ABORTED"
                    if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt))
                    else "FAILED"
                )
                bus.emit(events.CoreEvents.ERROR, {"run_id": run_id, "error": type(exc).__name__})
                bus.emit(events.CoreEvents.RUN_END, {"run_id": run_id, "status": status})
                bus.finalize_capture(run_id, invocation.run_store, context=context)
                invocation.run_store.update_run_status(run_id, status, context=context)
            raise
        finally:
            try:
                registry.close()
            finally:
                try:
                    if telemetry is not None:
                        telemetry.cleanup()
                    if recorder is not None:
                        recorder.cleanup()
                finally:
                    if invocation.session_pool is None:
                        await pool.close()

    async def _run(
        self,
        scenario: dict,
        attempts: int = 1,
        run_id: str | None = None,
        seed: int | None = None,
        metadata: dict | None = None,
        max_turns: int | None = None,
        cancellation_event: Any | None = None,
        resumption_checkpoint: dict | None = None,
        resumption_token: str | None = None,
        provider_submission: bool = False,
        composition: Any = None,
        cost_guardrail: Any | None = None,
    ) -> EvaluationResult:
        import copy

        from .session import SessionManager

        if self.run_store is None:
            from eval_runner.runtime_services import resolve_run_store

            self.run_store = resolve_run_store()

        scenario_identifier = (
            scenario.get("id")
            or (scenario.get("metadata") or {}).get("id")
            or (scenario.get("metadata") or {}).get("name")
            or "unknown"
        )
        # Centralized Identifier Resolution
        effective_run_id = run_id or new_run_id(str(scenario_identifier))

        # Resolve OpenTelemetry parent context/span
        otel_ctx = None
        try:
            from opentelemetry import trace
            from opentelemetry.trace import propagation

            tracer = trace.get_tracer("agentv")
            parent_context = None
            if metadata and "traceparent" in metadata:
                parent_context = propagation.extract({"traceparent": metadata["traceparent"]})
            elif scenario.get("span_context"):
                parent_context = propagation.extract(scenario["span_context"])

            span = tracer.start_span(
                name=f"agentv.run.{scenario_identifier}",
                context=parent_context,
            )
            span.set_attribute("agentv.run_id", effective_run_id)
            span.set_attribute("agentv.scenario_id", str(scenario_identifier))
            span.set_attribute("agentv.attempts", attempts)

            otel_ctx = trace.set_span_in_context(span, parent_context)
        except Exception as e:
            logger.debug("run failed", extra={"operation": "run"}, exc_info=True)
            import sys

            sys.stderr.write(f"   [Telemetry] Warning: Failed to initialize OTel span: {e}\n")

        ctx = EvaluationContext(
            rng=__import__("random").Random(seed),
            identifier=str(scenario_identifier),
            scenario_data=copy.deepcopy(scenario),
            run_id=effective_run_id,
            seed=seed,
            metadata=dict(copy.deepcopy(metadata)) if metadata else {},
            span_context=scenario.get("span_context"),
            otel_context=otel_ctx,
        )

        # [AgentV v2.0.0] Explicit execution truth mode
        declared_mode = (
            scenario.get("execution_mode")
            or (metadata or {}).get("execution_mode")
            or scenario.get("metadata", {}).get("execution_mode")
        )
        execution_mode = str(declared_mode) if declared_mode else "simulated"
        execution_mode_declared = bool(declared_mode)
        if isinstance(ctx.metadata, Mapping):
            from .context import _freeze_dict

            new_meta = dict(ctx.metadata) if isinstance(ctx.metadata, Mapping) else {}
            new_meta["execution_mode"] = execution_mode
            new_meta["execution_mode_declared"] = execution_mode_declared
            object.__setattr__(ctx, "metadata", _freeze_dict(new_meta))

        # Plugins are multi-load runtime services.  Load the canonical
        # registry before binding the flight recorder so its listener exists
        # before the first event of a fresh or resumed run.
        from .runtime_services import resolve_plugin_registry

        plugin_registry = (
            composition.registry if composition is not None else resolve_plugin_registry()
        )
        event_bus = (
            composition.event_bus if composition is not None else events.EventEmitter.get_global()
        )
        emit = event_bus.emit if composition is not None else events.emit
        plugin_registry.load_plugins()

        from .flight_recorder import FlightRecorderPlugin

        runtime_context = (
            ctx.metadata.get("runtime_context") if isinstance(ctx.metadata, Mapping) else None
        )
        if not runtime_context and isinstance(ctx.metadata, Mapping):
            if all(
                bool(ctx.metadata.get(k))
                for k in ("org_id", "tenant_id", "workspace_id", "active_environment")
            ):
                runtime_context = ctx.metadata
        if not runtime_context:
            submission = self.run_store.get_submission(effective_run_id)
            if submission and isinstance(submission.get("context"), Mapping):
                runtime_context = submission["context"]

        if composition is None:
            FlightRecorderPlugin.bind_active_recorder(
                effective_run_id,
                self.run_store,
                dict(runtime_context) if isinstance(runtime_context, Mapping) else None,
            )
        else:
            composition.recorder.bind_run_provider(
                effective_run_id,
                self.run_store,
                dict(runtime_context) if isinstance(runtime_context, Mapping) else None,
            )

        repro_contract = build_reproducibility_contract(
            scenario,
            resolved_config=self.resolved_config,
            seed=seed,
            attempts=attempts,
            execution_mode=str(execution_mode),
            adapter_metadata=dict(ctx.metadata) if isinstance(ctx.metadata, Mapping) else {},
            evaluator_fingerprint=metric_registry_fingerprint(),
            plugin_provenance=dict(getattr(plugin_registry, "provenance_map", {}) or {}),
        )

        # Compile required oracles BEFORE execution from immutable scenario contract (P0-1 Fix)
        req_oracles = compile_required_oracle_ids(scenario, resolved_policy=self.policy_evaluator)

        # Build authoritative physical ExecutionManifest upfront from resolved execution plan
        import json
        import os
        import platform
        import sys

        from agentv_runtime.manifest import (
            ExecutionManifest,
            compute_preflight_fingerprint,
            compute_scenario_hash,
        )

        scen_hash = compute_scenario_hash(scenario)
        # Freeze the exact document whose identity is bound into the execution
        # manifest *before* emitting RUN_START.  Event subscribers/plugins may
        # enrich mutable scenario objects; persisting afterwards from that
        # object would split the vault snapshot from the signed run identity.
        scenario_snapshot = json.loads(json.dumps(scenario))
        if compute_scenario_hash(scenario_snapshot) != scen_hash:
            raise RuntimeError(
                "ScenarioSnapshotHashMismatch: unable to freeze the exact scenario "
                "document bound to this execution."
            )
        scen_ver = str(
            scenario.get("version") or (scenario.get("metadata") or {}).get("version") or "1.0.0"
        )
        adapter_meta = dict(ctx.metadata) if isinstance(ctx.metadata, Mapping) else {}
        scenario_meta = scenario.get("metadata", {}) if isinstance(scenario, dict) else {}
        endpoint = (
            adapter_meta.get("agent")
            or adapter_meta.get("endpoint")
            or (scenario.get("adapter") or {}).get("endpoint")
            or scenario.get("endpoint")
            or ""
        )
        protocol = (
            adapter_meta.get("protocol")
            or (scenario.get("adapter") or {}).get("protocol")
            or scenario.get("protocol")
            or ""
        )
        provider_model = (
            adapter_meta.get("model")
            or scenario_meta.get("model")
            or (scenario.get("agent") or {}).get("model")
            or ""
        )
        agent_id = (
            adapter_meta.get("agent_id")
            or (scenario.get("agent") or {}).get("id")
            or scenario.get("agent_id")
            or "default_agent"
        )
        raw_agent_ver = adapter_meta.get("agent_version") or (scenario.get("agent") or {}).get(
            "version"
        )
        agent_ver = str(raw_agent_ver) if raw_agent_ver else "unknown"
        agent_ver_src = "declared" if raw_agent_ver else "unknown"

        raw_fw = adapter_meta.get("framework") or scenario.get("framework")
        framework_name = str(raw_fw) if raw_fw else "unknown"
        framework_src = "declared" if raw_fw else "unknown"

        raw_fw_ver = adapter_meta.get("framework_version")
        framework_version = str(raw_fw_ver) if raw_fw_ver else "unknown"
        framework_ver_src = "declared" if raw_fw_ver else "unknown"

        raw_adapt_ver = adapter_meta.get("adapter_version") or scenario_meta.get("adapter_version")
        adapter_version = str(raw_adapt_ver) if raw_adapt_ver else "unknown"
        adapter_ver_src = "declared" if raw_adapt_ver else "unknown"

        # Rich Provenance Extraction
        import hashlib

        from agentv_runtime.canonical import canonical_json_encode
        from eval_runner import __version__ as runtime_pkg_version

        source_commit, source_commit_src, source_commit_ver = (
            self._resolve_source_commit_attribution(adapter_meta)
        )
        model_prov, model_prov_src, model_prov_ver = self._resolve_model_provider_attribution(
            str(provider_model),
            adapter_meta,
            scenario_meta=scenario_meta,
            resolved_config=self.resolved_config,
        )
        tool_versions, tool_prov = self._resolve_tool_versions_attribution(scenario, adapter_meta)

        prompt_data = (
            scenario.get("prompt")
            or scenario.get("instruction")
            or scenario.get("system_prompt")
            or ""
        )
        prompt_rev = f"sha3_256:{hashlib.sha3_256(canonical_json_encode(prompt_data)).hexdigest()}"
        cfg_obj = scenario.get("config") or scenario.get("agent_config") or {}
        config_rev = f"sha3_256:{hashlib.sha3_256(canonical_json_encode(cfg_obj)).hexdigest()}"
        policy_data = (
            (scenario.get("metadata") or {}).get("policies")
            or scenario.get("policy")
            or scenario.get("rules")
            or scenario.get("assertions")
            or []
        )
        policy_h = (
            str(scenario.get("policy_hash"))
            if scenario.get("policy_hash") is not None
            else f"sha3_256:{hashlib.sha3_256(canonical_json_encode(policy_data)).hexdigest()}"
        )
        oracle_h = f"sha3_256:{hashlib.sha3_256(canonical_json_encode(req_oracles)).hexdigest()}"
        env_raw = (
            f"{sys.platform}:{platform.python_version()}:{platform.node()}:{runtime_pkg_version}"
        )
        env_fp = f"sha3_256:{hashlib.sha3_256(env_raw.encode('utf-8')).hexdigest()}"

        from agentv_runtime.execution_truth import execution_truth_eligible

        is_certification = bool(
            execution_truth_eligible(execution_mode, provisional=False)
            and execution_mode_declared
            and not (metadata or {}).get("provisional")
            and not scenario.get("provisional")
            and not (metadata or {}).get("debug")
            and not scenario.get("debug")
        )

        if is_certification:
            missing_cert_fields = []
            if not scen_hash or scen_hash == "unknown":
                missing_cert_fields.append("scenario_hash")
            if not policy_h or policy_h == "unknown":
                missing_cert_fields.append("policy_hash")
            eval_cfg_hash = getattr(self.resolved_config, "config_hash", "")
            if not eval_cfg_hash or eval_cfg_hash in ("none", "unknown"):
                missing_cert_fields.append("evaluator_config_hash")
            if scenario.get("tools"):
                unresolved_tools = [k for k, v in tool_versions.items() if v == "unknown"]
                if unresolved_tools:
                    missing_cert_fields.append(f"tool_versions:{unresolved_tools}")

            has_adapter = bool(
                scenario.get("adapter")
                or adapter_meta.get("adapter")
                or protocol in ("openai", "gemini", "claude", "bedrock", "ollama")
                or provider_model
                or (metadata or {}).get("require_model_provenance")
                or scenario.get("require_model_provenance")
            )
            if has_adapter:
                if not provider_model or provider_model == "unknown":
                    missing_cert_fields.append("configured_model_id")
                if not model_prov or model_prov == "unknown":
                    missing_cert_fields.append("model_provider")
                if adapter_version == "unknown":
                    missing_cert_fields.append("adapter_version")

            if missing_cert_fields:
                missing_str = ", ".join(missing_cert_fields)
                model_provider_reason = (
                    f"unmapped model '{provider_model}'; declare metadata.model_provider or add "
                    "settings.providers.model_provider_map in .aes/config/adapters.d/"
                    if "model_provider" in missing_cert_fields
                    else None
                )
                fail_err = (
                    "Certification run failed closed: missing authoritative provenance for "
                    f"required identity fields: {missing_str}. "
                    "Unknown fields must not be defaulted."
                )
                if model_provider_reason:
                    fail_err = f"{fail_err} ({model_provider_reason})"
                logger.error(fail_err)
                cert_failed_payload: dict[str, Any] = {
                    "run_id": effective_run_id,
                    "status": "certification_failed",
                    "error": fail_err,
                    "missing_provenance": missing_cert_fields,
                }
                if model_provider_reason:
                    cert_failed_payload["model_provider_reason"] = model_provider_reason
                emit(
                    events.CoreEvents.CERTIFICATION_FAILED,
                    cert_failed_payload,
                    span_context=ctx.span_context,
                )
                emit(
                    events.CoreEvents.RUN_END,
                    {
                        "run_id": effective_run_id,
                        "status": "certification_failed",
                        "passed": False,
                        "score": 0.0,
                        "pass_at_k": 0.0,
                        "error": fail_err,
                        "finalization": None,
                        "metadata": {**dict(ctx.metadata), "uncertifiable": True},
                    },
                    span_context=ctx.span_context,
                )
                return EvaluationResult(
                    run_id=effective_run_id,
                    scenario_id=str(scenario.get("id", "unknown")),
                    pass_at_k=0.0,
                    successful_attempts=0,
                    total_attempts=attempts,
                    attempts_results=[],
                    metadata={
                        "error": fail_err,
                        "uncertifiable": True,
                        "missing_provenance": missing_cert_fields,
                    },
                )

        provenance_dict = {
            "agent_id": {"value": str(agent_id), "source": "declared", "verified": False},
            "agent_version": {"value": agent_ver, "source": agent_ver_src, "verified": False},
            "source_commit": {
                "value": source_commit,
                "source": source_commit_src,
                "verified": source_commit_ver,
            },
            "model_provider": {
                "value": model_prov,
                "source": model_prov_src,
                "verified": model_prov_ver,
            },
            "model": {
                "value": str(provider_model),
                "source": "declared" if provider_model else "unknown",
                "verified": False,
            },
            "configured_model_id": {
                "value": str(provider_model),
                "source": "declared" if provider_model else "unknown",
                "verified": False,
            },
            "endpoint": {
                "value": str(endpoint),
                "source": "declared" if endpoint else "unknown",
                "verified": False,
            },
            "protocol": {
                "value": str(protocol),
                "source": "declared" if protocol else "unknown",
                "verified": False,
            },
            "framework": {"value": framework_name, "source": framework_src, "verified": False},
            "framework_version": {
                "value": framework_version,
                "source": framework_ver_src,
                "verified": False,
            },
            "adapter_version": {
                "value": adapter_version,
                "source": adapter_ver_src,
                "verified": False,
            },
            "tool_versions": tool_prov,
            "prompt_revision": {"value": prompt_rev, "source": "observed", "verified": True},
            "config_revision": {"value": config_rev, "source": "observed", "verified": True},
            "scenario_hash": {"value": scen_hash, "source": "observed", "verified": True},
            "policy_hash": {"value": policy_h, "source": "observed", "verified": True},
            "oracle_hash": {"value": oracle_h, "source": "observed", "verified": True},
        }

        resolved_agent_config = {
            "agent_id": str(agent_id),
            "version": str(agent_ver),
            "source_commit": source_commit,
            "model_provider": model_prov,
            "model": str(provider_model),
            "configured_model_id": str(provider_model),
            "endpoint": str(endpoint),
            "protocol": str(protocol),
            "framework": framework_name,
            "framework_version": framework_version,
            "adapter_version": adapter_version,
            "tool_versions": tool_versions,
            "prompt_revision": prompt_rev,
            "config_revision": config_rev,
            "provenance": provenance_dict,
            **dict(scenario.get("agent_config") or {}),
            **dict(adapter_meta.get("agent_config") or {}),
        }

        canonical_preflight_fp = adapter_meta.get(
            "preflight_fingerprint"
        ) or compute_preflight_fingerprint(
            scenario_id=str(scenario_identifier),
            scen_hash=scen_hash,
            endpoint=str(endpoint),
            protocol=str(protocol),
            max_turns=max_turns or 10,
        )

        env_dict = {
            "platform": sys.platform,
            "python_version": platform.python_version(),
            "hostname": platform.node() or "localhost",
            "pid": os.getpid(),
            "runtime_version": str(runtime_pkg_version),
            "environment_fingerprint": env_fp,
        }

        resolved_runtime_config = {
            "execution_mode": str(execution_mode),
            "attempts": attempts,
            "seed": seed,
            "max_turns": max_turns,
            "runtime_version": str(runtime_pkg_version),
            "evaluator_config_hash": getattr(self.resolved_config, "config_hash", "") or "none",
            "scenario_hash": scen_hash,
            "policy_hash": policy_h,
            "oracle_hash": oracle_h,
            "reproducibility_fingerprint": fingerprint(repro_contract),
            **dict(adapter_meta.get("runtime_config") or {}),
        }

        manifest_metadata = {
            **(dict(ctx.metadata) if isinstance(ctx.metadata, Mapping) else {}),
            "preflight_fingerprint": canonical_preflight_fp,
            "plugin_provenance": dict(getattr(plugin_registry, "provenance_map", {}) or {}),
            "evaluator_fingerprint": metric_registry_fingerprint(),
            "required_oracle_ids": req_oracles,
            "scenario_hash": scen_hash,
            "policy_hash": policy_h,
            "oracle_hash": oracle_h,
            "environment_fingerprint": env_fp,
        }
        from .consensus import normalize_consensus

        consensus_contract = normalize_consensus(scenario_snapshot.get("evaluation", {}))
        if consensus_contract is not None:
            manifest_metadata["consensus"] = consensus_contract

        # Resolve server-side scope and adopt scoped runtime configuration revision
        observed_revision_record = None
        runtime_context = (
            ctx.metadata.get("runtime_context") if isinstance(ctx.metadata, Mapping) else None
        )
        if not runtime_context and isinstance(ctx.metadata, Mapping):
            if all(
                bool(ctx.metadata.get(k))
                for k in ("org_id", "tenant_id", "workspace_id", "active_environment")
            ):
                runtime_context = ctx.metadata
        if not runtime_context:
            submission = self.run_store.get_submission(effective_run_id)
            if submission and isinstance(submission.get("context"), Mapping):
                runtime_context = submission["context"]

        is_resume = (resumption_checkpoint is not None) or bool(resumption_token)
        if is_resume and resumption_checkpoint is None:
            from eval_runner.runtime_services import resolve_checkpoint_store

            context = dict(runtime_context) if isinstance(runtime_context, Mapping) else None
            owned = self.run_store.get_run(effective_run_id, context=context)
            bound = (owned or {}).get("context") or ((owned or {}).get("metadata") or {}).get(
                "runtime_context"
            )
            if bound and (context is None or dict(bound) != context):
                raise PermissionError("ApprovalVerifiedScopeRequired")
            self.checkpoint_store = (
                self.checkpoint_store
                if self.checkpoint_store is not None
                else resolve_checkpoint_store()
            )
            resumption_checkpoint = self.checkpoint_store.load(effective_run_id)
        if composition is not None and is_resume and not isinstance(resumption_checkpoint, dict):
            raise ValueError("ExecutionCompositionCheckpointRequired")

        pending_configuration_adoption = None
        captured_provider_manifest = None
        scope = None

        async def configuration_failure(rev_err, *, authorized=False):
            failure = RuntimeError(
                "ScopedConfigurationAdoptionFailed: unable to adopt and "
                "bind the active scoped configuration revision"
            )
            failure.recovery_evidence = getattr(rev_err, "recovery_evidence", None)
            failed_revision = getattr(rev_err, "configuration_revision", None)
            failed_manifest = {
                "run_id": effective_run_id,
                "status": "FAILED",
                "error": "ScopedConfigurationAdoptionFailed",
                "context": dict(scope) if scope is not None else None,
            }
            if failed_revision is not None:
                bind_revision_to_evidence(failed_manifest, failed_revision)
            if failure.recovery_evidence is not None:
                failed_manifest["configuration_reconciliation"] = failure.recovery_evidence
            try:
                if scope is not None and not is_resume:
                    await _configuration_io(
                        lambda: self.run_store.save_run_manifest(
                            effective_run_id,
                            failed_manifest,
                            context=scope,
                        )
                    )
                elif scope is not None and authorized:
                    evidence = failure.recovery_evidence or {
                        "scope": dict(scope),
                        "failure_type": type(rev_err).__name__,
                        "authorization_consumed": getattr(self, "_resume_authorization", None)
                        is not None,
                        "runtime_effect_reverted": False,
                    }
                    # Trace prefixes remain immutable while paused. Publish
                    # recovery through the provider's existing manifest mechanism,
                    # retaining every original execution/configuration binding.
                    recovery = copy.deepcopy(captured_provider_manifest)
                    recovery["configuration_reconciliation"] = evidence
                    recovery["status"] = "FAILED"
                    failure.recovery_locator = await _configuration_io(
                        lambda: self.run_store.save_run_manifest(
                            effective_run_id,
                            recovery,
                            context=scope,
                        )
                    )
            except Exception as evidence_error:
                logger.debug(
                    "Configuration recovery evidence could not be persisted", exc_info=True
                )
                failure.evidence_error = evidence_error
            raise failure from rev_err

        if isinstance(runtime_context, Mapping) and all(
            bool(runtime_context.get(k))
            for k in ("org_id", "tenant_id", "workspace_id", "active_environment")
        ):
            try:
                from agentv_runtime.config import (
                    ConfigResolver as AgentVConfigResolver,
                    ConfigurationRevisionRecord,
                    RuntimeWorkerConfigConsumer,
                    resolve_revision_configuration,
                )
                from eval_runner.services.config_revision import (
                    ConfigurationRevisionService,
                    bind_revision_to_evidence,
                    derive_verified_scope,
                )

                scope = derive_verified_scope(runtime_context)
                revision_service = self.revision_service
                if revision_service is None:
                    revision_service = ConfigurationRevisionService()
                adapter = revision_service.get_deployment_adapter()
                resolver_inst = (
                    self.config_resolver
                    if hasattr(self.config_resolver, "resolve_detailed")
                    else AgentVConfigResolver()
                )
                worker_instance_id = (
                    os.getenv("AGENTV_WORKER_INSTANCE_ID")
                    or getattr(self, "worker_instance_id", None)
                    or f"worker_{platform.node() or 'node'}_{os.getpid()}"
                )
                expected_effective_hash = None
                configuration_input = (
                    copy.deepcopy(cfg_obj) if isinstance(cfg_obj, dict) and cfg_obj else None
                )
                if is_resume:
                    captured_provider_manifest = copy.deepcopy(
                        self.run_store.get_manifest(effective_run_id, context=scope) or {}
                    )
                    original_manifest = captured_provider_manifest.get("execution_manifest")
                    original_scenario = captured_provider_manifest.get("scenario_data")
                    if not isinstance(original_manifest, dict) or not isinstance(
                        original_scenario, dict
                    ):
                        raise ValueError("ResumptionArtifactMissing")
                    binding = (original_manifest.get("metadata") or {}).get("config_revision")
                    summary_binding = captured_provider_manifest.get("config_revision")
                    if summary_binding is not None and (
                        not isinstance(summary_binding, dict)
                        or not isinstance(binding, dict)
                        or any(
                            summary_binding.get(key) != binding.get(key)
                            for key in (
                                "revision_id",
                                "desired_fingerprint",
                                "target_scope",
                            )
                        )
                    ):
                        raise ValueError("ResumptionConfigurationBindingMismatch")
                    target_rev = None
                    if binding is not None:
                        if (
                            not isinstance(binding, dict)
                            or binding.get("target_scope") != scope
                            or original_manifest.get("scope") != scope
                        ):
                            raise ValueError("ResumptionConfigurationScopeMismatch")
                        target_rev = await _configuration_io(
                            lambda: revision_service.get_revision(scope, binding.get("revision_id"))
                        )
                        if (
                            target_rev is None
                            or target_rev.target_scope != scope
                            or target_rev.revision_id != binding.get("revision_id")
                            or target_rev.desired_fingerprint != binding.get("desired_fingerprint")
                        ):
                            raise ValueError("ResumptionConfigurationBindingMismatch")
                        target_rev = ConfigurationRevisionRecord.from_dict(
                            copy.deepcopy(target_rev.to_dict())
                        )
                        configuration_input = (
                            copy.deepcopy(
                                original_scenario.get("config")
                                or original_scenario.get("agent_config")
                                or {}
                            )
                            or None
                        )
                        detailed, consumed_fingerprint = await _configuration_io(
                            lambda: resolve_revision_configuration(
                                target_rev,
                                resolver=resolver_inst,
                                config_dict=configuration_input,
                            )
                        )
                        if (
                            detailed.errors
                            or consumed_fingerprint != target_rev.desired_fingerprint
                            or detailed.effective_snapshot is None
                        ):
                            raise ValueError("ResumptionConfigurationResolutionFailed")
                        expected_effective_hash = detailed.snapshot_fingerprint
                        if resumption_checkpoint.get("config_hash") != expected_effective_hash:
                            raise ValueError("ExecutionCompositionConfigMismatch")
                        self.resolved_config = detailed.effective_snapshot
                        resolved_runtime_config["evaluator_config_hash"] = expected_effective_hash
                else:
                    target_rev = await _configuration_io(
                        lambda: adapter.get_pending_or_active_revision(
                            scope, instance_id=worker_instance_id
                        )
                    )

                if target_rev is not None:

                    def adopt_revision():
                        consumer = RuntimeWorkerConfigConsumer(
                            instance_id=worker_instance_id, resolver=resolver_inst
                        )
                        observation = consumer.consume_and_reload(
                            target_rev, config_dict=configuration_input
                        )
                        actual_hash = getattr(consumer.last_resolved_config, "config_hash", None)
                        reconciliation = None
                        if expected_effective_hash is not None and (
                            actual_hash != expected_effective_hash
                            or observation.consumed_fingerprint != target_rev.desired_fingerprint
                        ):
                            observation.reload_status = "failed"
                            observation.failure_reason = (
                                "Actual consumption differs from the authorized configuration"
                            )
                            reconciliation = {
                                "scope": dict(scope),
                                "revision_id": target_rev.revision_id,
                                "observation": observation.to_dict(),
                                "expected_effective_hash": expected_effective_hash,
                                "actual_effective_hash": actual_hash,
                                "authorization_consumed": getattr(
                                    self, "_resume_authorization", None
                                )
                                is not None,
                                "runtime_effect_reverted": False,
                            }
                        record = adapter.report_worker_observation(
                            scope, target_rev.revision_id, observation
                        )
                        if observation.reload_status == "failed" or observation.failure_reason:
                            failure = RuntimeError("Scoped configuration reload was not successful")
                            failure.configuration_revision = record
                            failure.recovery_evidence = reconciliation
                            raise failure
                        return record, consumer.last_resolved_config

                    if is_resume:
                        # Validated revision, inputs, resolver and expected hash
                        # stay captured until the existing authorization owner succeeds.
                        pending_configuration_adoption = adopt_revision
                    else:
                        observed_revision_record, consumed_config = await _configuration_io(
                            adopt_revision
                        )
                        if consumed_config is not None:
                            self.resolved_config = consumed_config
                            resolved_runtime_config["evaluator_config_hash"] = (
                                consumed_config.config_hash
                            )
                        bind_revision_to_evidence(manifest_metadata, observed_revision_record)
            except Exception as rev_err:
                logger.debug("Scoped configuration preparation/adoption failed", exc_info=True)
                await configuration_failure(rev_err)

        # Defense-in-depth: Ensure metadata values (including nested CLI args dicts)
        # do not retain dispatch callbacks or opaque runtime callables
        cleaned_manifest_metadata: dict[str, Any] = {}
        for mk, mv in manifest_metadata.items():
            if isinstance(mv, dict):
                cleaned_manifest_metadata[mk] = {k: v for k, v in mv.items() if not callable(v)}
            elif not callable(mv):
                cleaned_manifest_metadata[mk] = mv

        exec_manifest_scope: dict[str, str] = {}
        exec_manifest_scope_digest: str = ""
        if isinstance(runtime_context, Mapping):
            from agentv_runtime.scope import ScopeToken

            scope_tok = ScopeToken.from_tags(runtime_context)
            exec_manifest_scope = dict(scope_tok.tags)
            exec_manifest_scope_digest = scope_tok.digest

        # Bind the provider-owned run identity into the canonical commitment.
        # Typed manifests retain metadata when presentation fields are stripped.
        cleaned_manifest_metadata["run_id"] = effective_run_id
        from eval_runner.source_proof_policy import POLICY_FIELD, bind_source_proof_policies

        cleaned_manifest_metadata.pop(POLICY_FIELD, None)
        if not is_resume:
            admitted_manifest = adapter_meta.get("execution_manifest")
            admitted_policies = None
            if provider_submission:
                admitted_metadata = (
                    admitted_manifest.get("metadata") or {}
                    if isinstance(admitted_manifest, Mapping)
                    else {}
                )
                admitted_policies = admitted_metadata.get(POLICY_FIELD) or {}
                if "admission_readiness" in admitted_metadata:
                    cleaned_manifest_metadata["admission_readiness"] = admitted_metadata[
                        "admission_readiness"
                    ]
            source_policies = bind_source_proof_policies(
                scenario_snapshot, exec_manifest_scope_digest, admitted=admitted_policies
            )
            if source_policies:
                cleaned_manifest_metadata[POLICY_FIELD] = source_policies
        exec_manifest = ExecutionManifest(
            manifest_id=f"man_{effective_run_id}",
            scenario_id=str(scenario_identifier),
            scenario_version=scen_ver,
            scenario_hash=scen_hash,
            tenant_id=exec_manifest_scope.get("tenant_id", "default"),
            workspace_id=exec_manifest_scope.get("workspace_id", "default"),
            agent_config=resolved_agent_config,
            runtime_config=resolved_runtime_config,
            environment=env_dict,
            metadata=cleaned_manifest_metadata,
            scope=exec_manifest_scope,
            scope_digest=exec_manifest_scope_digest,
        )
        exec_manifest_hash = exec_manifest.compute_manifest_hash()

        start_attempt = 1
        all_attempt_results = []
        if composition is not None and is_resume:
            state = resumption_checkpoint.get("composition_state")
            if (
                not isinstance(state, dict)
                or state.get("version") != 1
                or state.get("total_attempts") != attempts
            ):
                raise ValueError("ExecutionCompositionAttemptMismatch")
            if resumption_checkpoint.get("evaluation_run_id") != effective_run_id:
                raise ValueError("CheckpointExecutionScopeMismatch")
            if resumption_checkpoint.get("config_hash") != getattr(
                self.resolved_config, "config_hash", None
            ):
                raise ValueError("ExecutionCompositionConfigMismatch")
            plugin_registry.restore(state.get("run_plugins"))

            def tuples(value):
                return (
                    tuple(tuples(v) for v in value) if isinstance(value, (list, tuple)) else value
                )

            ctx.rng.setstate(tuples(state["run_rng"]))
            start_attempt = state.get("attempt_number")
            all_attempt_results = copy.deepcopy(state.get("prior_attempt_results"))
            if (
                type(start_attempt) is not int
                or not 1 <= start_attempt <= attempts
                or not isinstance(all_attempt_results, list)
                or len(all_attempt_results) != start_attempt - 1
            ):
                raise ValueError("ExecutionCompositionAttemptMismatch")
        run_context = dict(runtime_context) if isinstance(runtime_context, Mapping) else None
        existing_run = self.run_store.get_run(effective_run_id, context=run_context)

        if existing_run is not None:
            from eval_runner.run_lifecycle import (
                RunLifecycleState,
                get_run_lifecycle_state,
                transition_run_lifecycle,
            )

            if not is_resume:
                if not provider_submission:
                    raise RuntimeError(
                        f"RunIdCollision: provider already owns run '{effective_run_id}'"
                    )
                lifecycle = get_run_lifecycle_state(
                    effective_run_id,
                    run_store=self.run_store,
                    context=run_context,
                )
                existing_manifest = (
                    self.run_store.get_manifest(effective_run_id, context=run_context) or {}
                )
                existing_events = self.run_store.get_events(
                    effective_run_id, offset=0, limit=1, context=run_context
                )
                existing_context = existing_run.get("context") or (
                    existing_run.get("metadata") or {}
                ).get("runtime_context")
                if (
                    lifecycle != RunLifecycleState.OPEN
                    or existing_events
                    or existing_manifest.get("execution_manifest")
                    or (
                        isinstance(existing_context, Mapping)
                        and isinstance(run_context, Mapping)
                        and any(existing_context.get(k) != v for k, v in run_context.items())
                    )
                ):
                    raise RuntimeError(
                        f"RunIdCollision: provider submission '{effective_run_id}' is not an empty "
                        "OPEN record in the active scope"
                    )
            if is_resume:
                lf_state = get_run_lifecycle_state(
                    effective_run_id,
                    run_store=self.run_store,
                    context=run_context,
                )
                if lf_state in (RunLifecycleState.FINALIZING, RunLifecycleState.SEALED):
                    raise RuntimeError(
                        f"ResumptionError: cannot resume run '{effective_run_id}' in terminal "
                        f"lifecycle state '{lf_state.value}'"
                    )

        elif is_resume:
            raise RuntimeError(
                "ResumptionArtifactMissing: provider has no immutable execution record for resume."
            )

        # On resumption, the authoritative manifest and scenario snapshot are
        # an inseparable immutable contract.  Reject before emitting new trace
        # events or executing work when either artifact is absent, malformed,
        # or inconsistent with the other.
        if is_resume:
            provider_manifest = (
                captured_provider_manifest
                if captured_provider_manifest is not None
                else self.run_store.get_manifest(effective_run_id, context=run_context) or {}
            )
            loaded_m_data = provider_manifest.get("execution_manifest")
            loaded_snapshot = provider_manifest.get("scenario_data")
            if not isinstance(loaded_m_data, dict) or not isinstance(loaded_snapshot, dict):
                raise RuntimeError(
                    "ResumptionArtifactMissing: provider execution_manifest and scenario_data "
                    "are required to resume a run."
                )
            try:
                exec_manifest = ExecutionManifest.from_dict(loaded_m_data)
                exec_manifest_hash = exec_manifest.compute_manifest_hash()
            except (TypeError, ValueError) as em_err:
                raise RuntimeError(
                    "ResumptionManifestInvalid: provider execution_manifest cannot be "
                    "verified for resume."
                ) from em_err

            try:
                scenario_snapshot = loaded_snapshot
                snapshot_hash = compute_scenario_hash(scenario_snapshot)
            except (TypeError, ValueError) as sf_err:
                raise RuntimeError(
                    "ResumptionSnapshotInvalid: provider scenario_data cannot be "
                    "verified for resume."
                ) from sf_err

            if snapshot_hash != exec_manifest.scenario_hash:
                raise RuntimeError(
                    "ResumptionScenarioHashMismatch: provider scenario_data does not match "
                    "the authoritative execution manifest."
                )

            snapshot_id = (
                scenario_snapshot.get("id")
                or (scenario_snapshot.get("metadata") or {}).get("id")
                or (scenario_snapshot.get("metadata") or {}).get("name")
                or "unknown"
            )
            snapshot_version = str(
                scenario_snapshot.get("version")
                or (scenario_snapshot.get("metadata") or {}).get("version")
                or "1.0.0"
            )
            if (
                str(snapshot_id) != exec_manifest.scenario_id
                or snapshot_version != exec_manifest.scenario_version
            ):
                raise RuntimeError(
                    "ResumptionScenarioIdentityMismatch: provider scenario_data does not "
                    "match the authoritative execution manifest."
                )

            resumed_req_oracles = compile_required_oracle_ids(
                scenario_snapshot, resolved_policy=self.policy_evaluator
            )
            manifest_req_oracles = sorted(
                set(
                    exec_manifest.metadata.get("required_oracle_ids")
                    or exec_manifest.runtime_config.get("required_oracle_ids")
                    or []
                )
            )
            if resumed_req_oracles != manifest_req_oracles:
                raise RuntimeError(
                    "ResumptionOracleInventoryMismatch: scenario snapshot and execution "
                    "manifest required-oracle inventories differ."
                )

            scenario = scenario_snapshot
            scenario_identifier = exec_manifest.scenario_id
            scen_ver = exec_manifest.scenario_version
            scen_hash = exec_manifest.scenario_hash
            req_oracles = resumed_req_oracles
            manifest_mode = exec_manifest.runtime_config.get(
                "execution_mode"
            ) or exec_manifest.metadata.get("execution_mode")
            if manifest_mode:
                execution_mode = manifest_mode
                execution_mode_declared = True
            from .context import _freeze_dict

            new_meta = dict(ctx.metadata) if isinstance(ctx.metadata, Mapping) else {}
            new_meta["execution_mode"] = execution_mode
            new_meta["execution_mode_declared"] = execution_mode_declared
            object.__setattr__(ctx, "identifier", str(scenario_identifier))
            object.__setattr__(ctx, "scenario_data", _freeze_dict(scenario_snapshot))
            object.__setattr__(ctx, "metadata", _freeze_dict(new_meta))

        self._rejection_authorization = None
        self._resume_authorization = None
        if is_resume:
            from agentv_runtime.scope import ScopeToken
            from eval_runner.approval_validation import (
                ApprovalValidationError,
                authorize_rejection_invocation,
                authorize_resume_invocation,
            )
            from eval_runner.runtime_services import (
                resolve_approval_store,
                resolve_checkpoint_store,
            )

            from .execution_ir import ExecutionIdentity

            checkpoint_state = (resumption_checkpoint or {}).get("session_state") or (
                resumption_checkpoint or {}
            )
            approval_required = (
                bool(checkpoint_state.get("approval_token"))
                or lf_state == RunLifecycleState.PAUSED_FOR_APPROVAL
            )
            if approval_required:
                bound_context = existing_run.get("context") or (
                    existing_run.get("metadata") or {}
                ).get("runtime_context")
                if bound_context and (run_context is None or dict(bound_context) != run_context):
                    raise ApprovalValidationError("ApprovalVerifiedScopeRequired")
                self.approval_store = (
                    self.approval_store
                    if self.approval_store is not None
                    else resolve_approval_store()
                )
                self.checkpoint_store = (
                    self.checkpoint_store
                    if self.checkpoint_store is not None
                    else resolve_checkpoint_store()
                )
                decision = (metadata or {}).get("resumption_decision", "APPROVED")
                if decision not in {"APPROVED", "REJECTED"}:
                    raise ApprovalValidationError("ApprovalDecisionInvalid")
                authorize_decision = (
                    authorize_rejection_invocation
                    if decision == "REJECTED"
                    else authorize_resume_invocation
                )
                authorization = authorize_decision(
                    approval_store=self.approval_store,
                    checkpoint_store=self.checkpoint_store,
                    run_id=effective_run_id,
                    token=resumption_token or checkpoint_state.get("approval_token"),
                    checkpoint=resumption_checkpoint,
                    scope=ScopeToken.from_tags(run_context) if run_context else None,
                    scenario_version_id=ExecutionIdentity.scenario_version_hash(scenario_snapshot),
                )
                if decision == "REJECTED":
                    self._rejection_authorization = authorization
                else:
                    self._resume_authorization = authorization
            if pending_configuration_adoption is not None:
                try:
                    observed_revision_record, consumed_config = await _configuration_io(
                        pending_configuration_adoption
                    )
                    if consumed_config is not None:
                        self.resolved_config = consumed_config
                except Exception as rev_err:
                    logger.debug("Authorized configuration consumption failed", exc_info=True)
                    await configuration_failure(rev_err, authorized=True)
            transition_run_lifecycle(
                effective_run_id,
                RunLifecycleState.OPEN,
                run_store=self.run_store,
                context=run_context,
            )

        # Establish provider ownership before emitting RUN_START.  The
        # recorder is allowed to append only to a provider-owned run; creating
        # it afterwards caused the reference provider to create an ``unknown``
        # placeholder record from the first event, masking the real scenario,
        # agent, and execution truth in console summaries.
        if not is_resume:
            self.run_store.create_run(
                run_id=effective_run_id,
                scenario_id=str(scenario_identifier),
                agent_id=str(agent_id),
                metadata=dict(ctx.metadata) if ctx.metadata else {},
                context=run_context,
            )
            initial_manifest: dict[str, Any] = {
                "execution_manifest": exec_manifest.to_dict(),
                "scenario_data": scenario_snapshot,
            }
            if exec_manifest.metadata and "config_revision" in exec_manifest.metadata:
                initial_manifest["config_revision"] = exec_manifest.metadata["config_revision"]
            self.run_store.save_run_manifest(
                effective_run_id,
                initial_manifest,
                context=run_context,
            )

        try:
            # FlightRecorderPlugin subscribes once per process. Bind this run's
            # injected provider before RUN_START so concurrent runs cannot
            # overwrite each other's storage affinity.
            from .flight_recorder import FlightRecorderPlugin

            if composition is None:
                FlightRecorderPlugin.bind_active_recorder(
                    effective_run_id,
                    self.run_store,
                    dict(runtime_context) if isinstance(runtime_context, Mapping) else None,
                )
            if is_resume:
                event_bus.resume_capture(
                    effective_run_id,
                    self.run_store,
                    context=dict(runtime_context) if isinstance(runtime_context, Mapping) else None,
                )
            if is_resume:
                authorization = self._resume_authorization or self._rejection_authorization
                if authorization is not None:
                    request = authorization._request
                    emit(
                        events.CoreEvents.APPROVAL_RESOLVED,
                        public_approval_payload(request, resolved=True),
                    )
                    emit(
                        events.CoreEvents.HITL_RESUME,
                        hitl_resume_payload(
                            run_id=effective_run_id,
                            task_id=request.metadata["task_id"],
                            approval_token=request.approval_token,
                            response="[REJECTED]"
                            if request.status == "REJECTED"
                            else (request.decision_reason or request.decision or "APPROVED"),
                            pause_start_ts=request.metadata.get("pause_start_ts"),
                            resume_ts=time.time(),
                            decision_ts=request.decided_at,
                            pre_pause_duration_ms=request.metadata.get("pre_pause_duration_ms"),
                        ),
                    )
            emit(
                events.CoreEvents.RUN_START,
                {
                    "run_id": effective_run_id,
                    "scenario": ctx.identifier,
                    "scenario_id": str(scenario_identifier),
                    "k_attempts": attempts,
                    "workflow": ctx.scenario_data.get("workflow"),
                    "scenario_data": (
                        sanitize_credentials(dict(ctx.scenario_data)) if ctx.scenario_data else {}
                    ),
                    "execution_mode": str(execution_mode),
                    # Whether the operator explicitly declared the mode;
                    # absent declaration → provisional certificates.
                    "execution_mode_declared": bool(
                        execution_mode_declared
                        or scenario.get("execution_mode")
                        or (metadata or {}).get("execution_mode")
                        or scenario.get("metadata", {}).get("execution_mode")
                    ),
                    "reproducibility_fingerprint": fingerprint(repro_contract),
                    "is_resume": is_resume,
                    "resumption_token": resumption_token,
                },
                span_context=ctx.span_context,
            )

            # The evaluator owns the authoritative execution manifest.  A
            # launcher/preflight may have written a provisional manifest into
            # the vault, but it can describe a different resolved scenario or
            # runtime configuration.  On a fresh run it must never survive as
            # the certification artifact: finalization is signed against this
            # evaluator-built manifest.  A resume is different—the initial
            # authoritative manifest is immutable and was reloaded above.
            if composition is not None:
                plugin_registry.bind_execution(ctx)
                if is_resume:
                    plugin_registry.trigger("on_resume", ctx)
                else:
                    plugin_registry.trigger("before_evaluation", ctx)
            else:
                plugin_registry.trigger("before_evaluation", ctx)

            # 🚀 STRATEGY: Mission-Level Telemetry
            emit(
                events.CoreEvents.STRATEGY_START,
                {"run_id": effective_run_id, "strategy": "pass_at_k", "k": attempts},
                span_context=ctx.span_context,
            )

            emit(
                events.CoreEvents.PHASE_START,
                {"run_id": effective_run_id, "phase": "pass_at_k_execution", "k": attempts},
                span_context=ctx.span_context,
            )
            for k in range(start_attempt, attempts + 1):
                if self._rejection_authorization is not None:
                    rejected = self._rejection_authorization._request
                    all_attempt_results.append(
                        [
                            {
                                "task_id": rejected.metadata["task_id"],
                                "status": "failure",
                                "passed": False,
                                "message": "Human rejection; no post-gate action was executed",
                                "oracle_results": [],
                                "metrics": [],
                                "turns_taken": 0,
                                "used_tools": [],
                            }
                        ]
                    )
                    break
                if cancellation_event and getattr(cancellation_event, "is_set", lambda: False)():
                    break

                current_seed = None
                # [Industrial Determinism] Final Seed = Base Seed + Run Index
                if ctx.seed is not None:
                    current_seed = ctx.seed + (k - 1)
                    import random

                    if composition is None:
                        random.seed(current_seed)
                    print(f"      [Runner] Seeding attempt {k} with {current_seed}")

                # A resumed run must execute the exact frozen scenario
                # contract, not a caller-supplied scenario that may have
                # changed while the run was awaiting approval.
                session_contract = scenario_snapshot
                scenario_copy = copy.deepcopy(session_contract)
                if max_turns:
                    scenario_copy["max_turns"] = max_turns

                if composition is not None:
                    composition.prior_attempt_results = copy.deepcopy(all_attempt_results)
                session = SessionManager(
                    effective_run_id,
                    scenario_copy,
                    # Bind the persisted scenario snapshot to the exact
                    # pre-execution contract hashed above. ``scenario_copy``
                    # carries runtime-only controls such as max_turns.
                    scenario_contract=session_contract,
                    metadata=ctx.metadata,
                    seed=current_seed,
                    cancellation_event=cancellation_event,
                    resumption_checkpoint=resumption_checkpoint if k == start_attempt else None,
                    resumption_token=resumption_token if k == start_attempt else None,
                    resolved_config=self.resolved_config,
                    artifact_store=self.artifact_store,
                    checkpoint_store=self.checkpoint_store,
                    approval_store=self.approval_store,
                    policy_evaluator=self.policy_evaluator,
                    signing_backend=self.signing_backend,
                    run_store=self.run_store,
                    plugin_registry=plugin_registry if composition is not None else None,
                    execution=composition,
                    attempt_number=k,
                    resume_authorization=getattr(self, "_resume_authorization", None)
                    if k == start_attempt
                    else None,
                    cost_guardrail=cost_guardrail,
                )
                session._source_proof_manifest = exec_manifest
                try:
                    attempt_results = await session.execute_tasks(k)
                except RunSuspendedForApproval as susp:
                    from eval_runner.run_lifecycle import (
                        RunLifecycleState,
                        transition_run_lifecycle,
                    )

                    logger.info(
                        "Evaluation run %s suspended for approval (token: %s)",
                        effective_run_id,
                        susp.approval_token,
                        exc_info=True,
                    )
                    event_bus.finalize_capture(
                        effective_run_id,
                        self.run_store,
                        context=dict(runtime_context)
                        if isinstance(runtime_context, Mapping)
                        else None,
                        complete=False,
                    )
                    raise
                finally:
                    if composition is not None:
                        session.plugin_manager.close()

                # [Forensic Sync] propagate resolved routing (e.g. Port 8000)
                from .context import _freeze_dict

                new_meta = dict(ctx.metadata) if isinstance(ctx.metadata, Mapping) else {}
                new_meta.update(session.metadata)
                object.__setattr__(ctx, "metadata", _freeze_dict(new_meta))

                all_attempt_results.append(attempt_results)

            emit(
                events.CoreEvents.PHASE_END,
                {"run_id": effective_run_id, "phase": "pass_at_k_execution"},
                span_context=ctx.span_context,
            )

            pass_at_k = 0.0
            attempt_statistics: dict[str, Any] = {}
            post_process_error = None
            try:
                # Cross-attempt aggregation
                if attempts > 1:
                    plugin_registry.trigger("on_metrics_calculated", ctx, all_attempt_results)

                # [AgentV v2.0.0] Standardized statistics over ACTUALLY EXECUTED
                # attempts (P0 #8). pass_at_k is the unbiased estimator; the raw
                # proportion, conjunctive/disjunctive semantics and confidence
                # are reported separately.
                stats = compute_attempt_statistics(
                    all_attempt_results,
                    lambda rows: self._is_attempt_successful(
                        rows, consensus_contract=consensus_contract
                    ),
                    requested_k=attempts,
                )
                attempt_statistics = stats
                pass_at_k = stats["pass_at_k"]
            except Exception as e:
                import traceback

                tb = traceback.format_exc()
                post_process_error = f"Evaluator post-processing / statistics failure: {e}"
                logger.error("Runner Post-Process Error: %s\n%s", e, tb, exc_info=True)
                emit(
                    events.CoreEvents.ERROR,
                    {
                        "run_id": effective_run_id,
                        "message": post_process_error,
                        "traceback": tb,
                    },
                )

            if post_process_error is not None:
                # [Item 3: P0 Fail-Closed Post-Processing]
                # Any failure in statistics or aggregator processing must transition to
                # EVALUATION_INVALID, certifiable=False, and forbid standard finalization.
                emit(
                    events.CoreEvents.EVALUATION_INVALID,
                    {
                        "run_id": effective_run_id,
                        "status": "evaluation_invalid",
                        "error": post_process_error,
                        "outcome": "EVALUATION_INVALID",
                    },
                    span_context=ctx.span_context,
                )
                emit(
                    events.CoreEvents.RUN_END,
                    {
                        "run_id": effective_run_id,
                        "status": "evaluation_invalid",
                        "passed": False,
                        "score": 0.0,
                        "pass_at_k": 0.0,
                        "evaluation_valid": False,
                        "outcome": "EVALUATION_INVALID",
                        "certifiable": False,
                        "error": post_process_error,
                        "finalization": None,
                        "metadata": {
                            **(dict(ctx.metadata) if isinstance(ctx.metadata, Mapping) else {}),
                            "evaluation_valid": False,
                            "outcome": "EVALUATION_INVALID",
                            "uncertifiable": True,
                            "certifiable": False,
                            "error": post_process_error,
                        },
                    },
                    span_context=ctx.span_context,
                )
                return EvaluationResult(
                    run_id=effective_run_id,
                    scenario_id=str(scenario.get("id", "unknown")),
                    pass_at_k=0.0,
                    successful_attempts=0,
                    total_attempts=attempts,
                    attempts_results=all_attempt_results,
                    metadata={
                        "error": post_process_error,
                        "evaluation_valid": False,
                        "outcome": "EVALUATION_INVALID",
                        "uncertifiable": True,
                        "certifiable": False,
                    },
                )

            successful_attempts_count = sum(
                1
                for res in all_attempt_results
                if self._is_attempt_successful(res, consensus_contract=consensus_contract)
            )

            # Collect observed assertions for evidence trace without mutating required_oracle_ids
            collected_assertions: list[dict[str, Any]] = []
            for attempt in all_attempt_results:
                task_rows = (
                    attempt
                    if isinstance(attempt, list)
                    else [attempt]
                    if isinstance(attempt, dict)
                    else []
                )
                for row in task_rows:
                    if not isinstance(row, dict):
                        continue
                    for or_res in row.get("oracle_results") or []:
                        if isinstance(or_res, dict):
                            collected_assertions.append(or_res)
                        elif isinstance(or_res, str):
                            collected_assertions.append({"oracle_id": or_res, "passed": True})
                    for m in row.get("metrics") or []:
                        if isinstance(m, dict):
                            if (
                                m.get("metric") == "consistency_score"
                                or m.get("oracle_id") == "consistency_score"
                            ):
                                continue
                            collected_assertions.append(m)
                        elif isinstance(m, str):
                            if m == "consistency_score":
                                continue
                            collected_assertions.append({"metric_id": m, "passed": True})

            # Authoritative canonical evidence graph root (Defect 2)
            from agentv_runtime.evidence_graph import build_evidence_graph_from_events
            from agentv_runtime.finalization import EvaluatorFinalizationRecord

            # This event is part of the pre-finalization trace and therefore
            # must be persisted before computing the root bound by finalization.
            emit(
                events.CoreEvents.STRATEGY_END,
                {
                    "run_id": effective_run_id,
                    "strategy": "pass_at_k",
                    "status": "success" if pass_at_k > 0 else "failure",
                },
                span_context=ctx.span_context,
            )

            from eval_runner.mutations.mutation_evidence import (
                evidence_hash as _proxy_evidence_hash,
                verify_proxy_fault_observations,
            )

            proxy_records = [
                record
                for plugin in getattr(plugin_registry, "plugins", ()) or ()
                if callable(collector := getattr(plugin, "collect_proxy_fault_observations", None))
                for record in collector(ctx) or ()
            ]
            if proxy_records and hasattr(self.run_store, "get_events"):
                try:
                    prior_events = self.run_store.get_events(
                        effective_run_id, offset=0, limit=10_000_000, context=run_context
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to load prior events for proxy fault binding on run %s: %s",
                        effective_run_id,
                        exc,
                        exc_info=True,
                    )
                    prior_events = ()
                node_executions: dict[str, set[str]] = {}
                for prior in prior_events or ():
                    if not isinstance(prior, dict) or prior.get("event") != "execution_graph_node":
                        continue
                    node_key = prior.get("scenario_node_id") or prior.get("node_id")
                    exec_id = prior.get("execution_instance_id")
                    if (
                        isinstance(node_key, str)
                        and node_key
                        and isinstance(exec_id, str)
                        and exec_id
                    ):
                        node_executions.setdefault(node_key, set()).add(exec_id)
                for record in proxy_records:
                    if not isinstance(record, dict):
                        continue
                    evidence = record.get("evidence")
                    if not isinstance(evidence, dict):
                        continue
                    detail = evidence.get("detail")
                    if isinstance(detail, dict) and not detail.get("execution_instance_id"):
                        exec_ids = node_executions.get(str(evidence.get("node_id") or ""))
                        if exec_ids and len(exec_ids) == 1:
                            detail["execution_instance_id"] = next(iter(exec_ids))
                            record["evidence_hash"] = _proxy_evidence_hash(evidence)
            proxy_failures = verify_proxy_fault_observations(proxy_records, run_id=effective_run_id)
            if proxy_failures:
                raise ValueError("; ".join(proxy_failures))
            for record in proxy_records:
                emit(
                    events.CoreEvents.PROXY_FAULT_OBSERVATION,
                    {
                        "run_id": effective_run_id,
                        "evidence": dict(record["evidence"]),
                        "evidence_hash": record["evidence_hash"],
                    },
                    span_context=ctx.span_context,
                )

            trace_events: list[tuple[dict[str, Any], str]] = []
            trace_read_error: str | None = None
            raw_bytes = None
            try:
                # 1. Prefer exact raw physical trace bytes from provider if available
                if hasattr(self.run_store, "get_trace_bytes"):
                    try:
                        raw_bytes = self.run_store.get_trace_bytes(
                            effective_run_id, context=run_context
                        )
                    except Exception as b_err:
                        logger.debug("Provider get_trace_bytes failed: %s", b_err, exc_info=True)

                if isinstance(raw_bytes, bytes) and raw_bytes:
                    for line_str in raw_bytes.decode("utf-8").splitlines():
                        if not line_str.strip():
                            continue
                        rec = json.loads(line_str)
                        if not isinstance(rec, dict):
                            raise ValueError("Physical trace record must be a JSON object")
                        trace_events.append((rec, line_str))
                elif not is_certification:
                    stored_events = self.run_store.get_events(
                        effective_run_id, offset=0, limit=10_000_000, context=run_context
                    )
                    from agentv_runtime.canonical import canonical_json_dumps

                    trace_events = [
                        (
                            event,
                            canonical_json_dumps(event),
                        )
                        for event in stored_events
                        if isinstance(event, dict)
                    ]

                if proxy_records:
                    persisted_proxy = {
                        (event.get("evidence") or {}).get("event_id"): event.get("evidence_hash")
                        for event, _ in trace_events
                        if event.get("event") == events.CoreEvents.PROXY_FAULT_OBSERVATION
                    }
                    if any(
                        persisted_proxy.get(record["evidence"]["event_id"])
                        != record["evidence_hash"]
                        for record in proxy_records
                    ):
                        raise ValueError(
                            "Provider did not persist collected proxy fault observations"
                        )
                if not trace_events:
                    trace_read_error = "RunStorageProvider returned no trace events."
            except Exception as read_err:
                trace_read_error = f"RunStorageProvider event retrieval failed: {read_err}"
                logger.debug(
                    "Failed reading provider trace for evidence graph root: %s",
                    read_err,
                    exc_info=True,
                )

            # [Item 2: P0 Physical Trace Exclusivity]
            physical_trace = (
                isinstance(raw_bytes, bytes) and bool(raw_bytes) and trace_read_error is None
            )
            if (is_certification or proxy_records) and not physical_trace:
                fail_msg = (
                    f"Authoritative physical trace unreadable or missing for certification: "
                    f"{trace_read_error or 'trace stream was empty'}. "
                    "Synthetic evidence reconstruction is prohibited in certification mode."
                )
                logger.error(fail_msg)
                emit(
                    events.CoreEvents.CERTIFICATION_FAILED,
                    {
                        "run_id": effective_run_id,
                        "status": "certification_failed",
                        "error": fail_msg,
                    },
                    span_context=ctx.span_context,
                )
                emit(
                    events.CoreEvents.RUN_END,
                    {
                        "run_id": effective_run_id,
                        "status": "certification_failed",
                        "passed": False,
                        "score": 0.0,
                        "pass_at_k": 0.0,
                        "error": fail_msg,
                        "finalization": None,
                        "metadata": {
                            **(dict(ctx.metadata) if isinstance(ctx.metadata, Mapping) else {}),
                            "uncertifiable": True,
                        },
                    },
                    span_context=ctx.span_context,
                )
                return EvaluationResult(
                    run_id=effective_run_id,
                    scenario_id=str(scenario.get("id", "unknown")),
                    pass_at_k=0.0,
                    successful_attempts=0,
                    total_attempts=attempts,
                    attempts_results=all_attempt_results,
                    metadata={
                        "error": fail_msg,
                        "uncertifiable": True,
                    },
                )

            if not physical_trace:
                # Diagnostic reconstruction is always provisional and uncertifiable.
                from .context import _freeze_dict

                meta_dict = dict(ctx.metadata) if isinstance(ctx.metadata, Mapping) else {}
                meta_dict["uncertifiable"] = True
                meta_dict["provisional"] = True
                object.__setattr__(ctx, "metadata", _freeze_dict(meta_dict))
            if not trace_events:
                for a in collected_assertions:
                    synthetic_event = {"event": "assertion_evaluated", **a}
                    from agentv_runtime.canonical import canonical_json_dumps

                    trace_events.append((synthetic_event, canonical_json_dumps(synthetic_event)))

            ev_graph = build_evidence_graph_from_events(
                trace_events, required_oracle_ids=req_oracles
            )
            evidence_root = ev_graph["evidence_root_hash"]
            trace_sequence_numbers = [
                event[0].get("_seq")
                for event in trace_events
                if isinstance(event[0].get("_seq"), int)
            ]
            terminal_trace_seq = max(trace_sequence_numbers, default=len(trace_events))

            # Authenticated EvaluatorFinalizationRecord bound to upfront manifest hash
            evaluator_id = getattr(self, "evaluator_identity", None) or "system_id"
            sign_err_msg = None
            eval_priv = None
            try:
                backend_can_sign = bool(
                    self.signing_backend
                    and getattr(self.signing_backend, "can_sign", lambda: True)()
                )
                if backend_can_sign:
                    eval_priv = self.signing_backend
                else:
                    from eval_runner.identity import IdentityService

                    # Local reference fallback only. External signing backends
                    # must not be forced to export a PEM private key.
                    eval_priv = IdentityService.get_private_key(
                        evaluator_id, auto_provision=not is_certification
                    )
                    if not eval_priv and evaluator_id != "eval_runner.runner.EvaluationKernel":
                        eval_priv = IdentityService.get_private_key(
                            "eval_runner.runner.EvaluationKernel",
                            auto_provision=not is_certification,
                        )
                        if eval_priv:
                            evaluator_id = "eval_runner.runner.EvaluationKernel"
                if not eval_priv:
                    sign_err_msg = (
                        f"Evaluator private key for '{evaluator_id}' not found in TRUST_ROOT or "
                        f"environment (auto-provisioning prohibited for certification: "
                        f"is_certification={is_certification})"
                    )
                    logger.error(sign_err_msg)
            except Exception as key_err:
                sign_err_msg = str(key_err)
                logger.error("Evaluator private key retrieval error: %s", key_err, exc_info=True)

            # Campaign acceptance policy:
            # 1. Reject incomplete campaigns (truncated by cancellation or early termination).
            # 2. Enforce explicit acceptance across required attempts:
            # all required attempts must pass.
            is_truncated = bool(
                attempt_statistics.get("truncated_by_cancellation")
                or len(all_attempt_results) < attempts
            )
            is_campaign_complete = not is_truncated and len(all_attempt_results) == attempts
            all_attempts_passed = bool(
                is_campaign_complete and attempt_statistics.get("all_pass", False)
            )

            # Separate statistical reliability from certification eligibility.
            finalization_outcome = "pass" if all_attempts_passed else "fail"
            finalization_score = (
                1.0
                if all_attempts_passed
                else (
                    float(successful_attempts_count) / float(len(all_attempt_results))
                    if all_attempt_results
                    else 0.0
                )
            )

            finalization_record = EvaluatorFinalizationRecord(
                finalization_id=f"fin_{effective_run_id}",
                run_id=effective_run_id,
                execution_manifest_hash=exec_manifest_hash,
                # Finalization binds the same immutable identity carried by
                # the execution manifest, never a mutable working scenario.
                scenario_id=exec_manifest.scenario_id,
                scenario_version=exec_manifest.scenario_version,
                scenario_hash=exec_manifest.scenario_hash,
                evaluator_identity=evaluator_id,
                evaluator_config_hash=getattr(self.resolved_config, "config_hash", "") or "none",
                required_oracle_ids=req_oracles,
                evidence_root_hash=evidence_root,
                outcome=finalization_outcome,
                score=finalization_score,
                # This is a trace boundary, not an attempt count.  It binds
                # finalization to the last event committed before finalization.
                terminal_seq=terminal_trace_seq,
            )
            try:
                if eval_priv:
                    finalization_record = finalization_record.sign(eval_priv)
                    sig = getattr(finalization_record, "evaluator_signature", None) or getattr(
                        finalization_record, "signature", None
                    )
                    if not sig:
                        sign_err_msg = "Signature missing after signing attempt"
            except Exception as sign_err:
                sign_err_msg = str(sign_err)
                logger.error("Evaluator signing error in runner: %s", sign_err, exc_info=True)

            if sign_err_msg:
                # Terminate authoritative evaluation finalization path immediately (P1 Fix)
                emit(
                    events.CoreEvents.CERTIFICATION_FAILED,
                    {
                        "run_id": effective_run_id,
                        "status": "certification_failed",
                        "error": (
                            f"Authoritative evaluator finalization signing failed: {sign_err_msg}"
                        ),
                    },
                    span_context=ctx.span_context,
                )
                emit(
                    events.CoreEvents.RUN_END,
                    {
                        "run_id": effective_run_id,
                        "status": "certification_failed",
                        "passed": False,
                        "score": 0.0,
                        "pass_at_k": 0.0,
                        "error": (
                            f"Authoritative evaluator finalization signing failed: {sign_err_msg}"
                        ),
                        "finalization": None,
                        "metadata": dict(ctx.metadata),
                    },
                    span_context=ctx.span_context,
                )
                if self.run_store:
                    try:
                        failed_manifest = {
                            "run_id": effective_run_id,
                            "scenario_id": str(scenario.get("id", "unknown")),
                            "status": "FAILED",
                            "error": (
                                "Authoritative evaluator finalization signing failed: "
                                f"{sign_err_msg}"
                            ),
                            "attempts": attempts,
                            "pass_at_k": 0.0,
                            "results": all_attempt_results,
                        }
                        runtime_context = (
                            ctx.metadata.get("runtime_context")
                            if isinstance(ctx.metadata, Mapping)
                            else None
                        )
                        if not runtime_context:
                            submission = self.run_store.get_submission(effective_run_id)
                            if submission and isinstance(submission.get("context"), Mapping):
                                runtime_context = submission["context"]
                        if isinstance(runtime_context, Mapping):
                            from agentv_runtime.scope import ScopeToken

                            token = ScopeToken.from_tags(runtime_context)
                            failed_manifest["context"] = token.tags
                            failed_manifest["scope_digest"] = token.digest
                        if observed_revision_record is not None:
                            from eval_runner.services.config_revision import (
                                bind_revision_to_evidence,
                            )

                            bind_revision_to_evidence(failed_manifest, observed_revision_record)
                        self.run_store.save_run_manifest(
                            effective_run_id, failed_manifest, context=runtime_context
                        )
                    except Exception as err:
                        logger.debug(
                            "Failed saving failed run manifest on signing error: %s",
                            err,
                            exc_info=True,
                        )
                return EvaluationResult(
                    run_id=effective_run_id,
                    scenario_id=str(scenario.get("id", "unknown")),
                    pass_at_k=0.0,
                    successful_attempts=0,
                    total_attempts=attempts,
                    attempts_results=all_attempt_results,
                    metadata={
                        "error": f"Evaluator signing failed: {sign_err_msg}",
                        "uncertifiable": True,
                    },
                )

            fin_dict = finalization_record.to_dict()

            emit(
                events.CoreEvents.RUN_END,
                {
                    "run_id": effective_run_id,
                    "status": "success" if finalization_outcome == "pass" else "failure",
                    "passed": bool(finalization_outcome == "pass"),
                    "score": finalization_score,
                    "pass_at_k": pass_at_k,
                    "attempt_success_rate": attempt_statistics.get("attempt_success_rate", 0.0),
                    "all_pass": attempt_statistics.get("all_pass", False),
                    "any_pass": attempt_statistics.get("any_pass", False),
                    "successful_attempts": successful_attempts_count,
                    "total_attempts": attempts,
                    "executed_attempts": len(all_attempt_results),
                    "campaign_complete": is_campaign_complete,
                    "acceptance_policy": "all_required_attempts_pass",
                    "metadata": dict(ctx.metadata),
                    "finalization": fin_dict,
                    "assertions": collected_assertions,
                },
                span_context=ctx.span_context,
            )

            event_bus.finalize_capture(
                effective_run_id,
                self.run_store,
                context=dict(runtime_context) if isinstance(runtime_context, Mapping) else None,
            )
            cfg_hash = getattr(self.resolved_config, "config_hash", "")

            # Save run manifest to RunStore
            if self.run_store:
                try:
                    manifest_data = {
                        "run_id": effective_run_id,
                        "scenario_id": str(scenario_identifier),
                        "attempts": attempts,
                        "pass_at_k": pass_at_k,
                        "attempt_statistics": attempt_statistics,
                        "execution_mode": str(execution_mode),
                        "reproducibility": repro_contract,
                        "results": all_attempt_results,
                        "config_hash": cfg_hash,
                        "execution_manifest": exec_manifest.to_dict(),
                        "scenario_data": scenario,
                    }
                    runtime_context = (
                        ctx.metadata.get("runtime_context")
                        if isinstance(ctx.metadata, Mapping)
                        else None
                    )
                    if not runtime_context:
                        submission = self.run_store.get_submission(effective_run_id)
                        if submission and isinstance(submission.get("context"), Mapping):
                            runtime_context = submission["context"]

                    if isinstance(runtime_context, Mapping):
                        from agentv_runtime.scope import ScopeToken

                        token = ScopeToken.from_tags(runtime_context)
                        manifest_data["context"] = token.tags
                        manifest_data["scope_digest"] = token.digest
                    if observed_revision_record is not None:
                        from eval_runner.services.config_revision import bind_revision_to_evidence

                        bind_revision_to_evidence(manifest_data, observed_revision_record)
                    self.run_store.save_run_manifest(
                        effective_run_id, manifest_data, context=runtime_context
                    )
                except Exception as e:
                    logger.debug(f"Failed to save manifest to RunStore: {e}", exc_info=True)

            result_metadata = dict(ctx.metadata) if isinstance(ctx.metadata, Mapping) else {}
            result_metadata["execution_mode"] = str(execution_mode)
            result_metadata["reproducibility"] = repro_contract
            result_metadata["reproducibility_fingerprint"] = fingerprint(repro_contract)
            result_metadata["campaign_complete"] = is_campaign_complete
            result_metadata["acceptance_policy"] = "all_required_attempts_pass"
            result_metadata["outcome"] = finalization_outcome

            return EvaluationResult(
                run_id=effective_run_id,
                scenario_id=str(scenario.get("id", "unknown")),
                pass_at_k=pass_at_k,
                successful_attempts=successful_attempts_count,
                total_attempts=attempts,
                attempts_results=all_attempt_results,
                metadata=result_metadata,
                config_hash=cfg_hash,
                statistics=attempt_statistics,
            )
        finally:
            if ctx.otel_context:
                try:
                    from opentelemetry import trace

                    span = trace.get_current_span(ctx.otel_context)
                    if span:
                        span.end()
                except Exception as e:
                    logger.debug("run failed", extra={"operation": "run"}, exc_info=True)
                    import sys

                    sys.stderr.write(f"   [Telemetry] Warning: Failed to clean up OTel span: {e}\n")

    def _is_attempt_successful(
        self, attempt_results: list[dict], *, consensus_contract=None
    ) -> bool:
        """
        [A5] Verdict-authoritative attempt success for pass@k.

        An attempt succeeds if and only if ALL of the following hold:
          1. The authoritative kernel verdict is workflow COMPLETED.
          2. Every evaluation is valid: no evaluation_valid=False row and no
             EVALUATION_INVALID triage tag anywhere in the attempt.
          3. No metric row carries an EVALUATION_INVALID status, and no
             non-informational oracle assertion failed.
          4. No sandbox policy decision was denied (A4 gating).
        """
        if not attempt_results:
            return False

        # 1. Authoritative workflow verdict must exist and be COMPLETED.
        verdict_rows = [
            r
            for r in attempt_results
            if isinstance(r, dict) and isinstance(r.get("workflow_verdict"), dict)
        ]
        if not verdict_rows:
            return False
        for vr in verdict_rows:
            status = str(vr["workflow_verdict"].get("status", "")).lower()
            if status != WorkflowStatus.COMPLETED.value.lower():
                return False
            from .consensus import CONSENSUS_ORACLE_ID, consensus_oracle

            result = vr["workflow_verdict"].get("consensus")
            contract = consensus_contract or (result or {}).get("configuration")
            if contract is not None:
                try:
                    expected = consensus_oracle(contract, result or {})
                except (ValueError, TypeError, KeyError, AttributeError):
                    return False
                actual = [
                    r
                    for r in vr.get("oracle_results", [])
                    if r.get("oracle_id") == CONSENSUS_ORACLE_ID
                ]
                if actual != [expected]:
                    return False

        for res in attempt_results:
            if not isinstance(res, dict):
                continue
            # 2. Evaluation validity is non-negotiable.
            if res.get("triage_tag") == "EVALUATION_INVALID":
                return False
            if res.get("evaluation_valid") is False:
                return False

            # First-class NodeVerdict gating across all typed evidence dimensions
            if "node_verdict" in res and isinstance(res["node_verdict"], dict):
                nv = res["node_verdict"]
                if nv.get("verification") in ("fail", "invalid"):
                    return False
                if nv.get("policy") == "denied":
                    return False
                if nv.get("parity") == "fail":
                    return False
                if nv.get("reconciliation") in ("fail", "invalid"):
                    return False
                if nv.get("overall") not in ("success", "not_applicable"):
                    return False

            # Mandatory State Reconciliation Gating: Missing observations
            # or mismatched state fail closed
            if "reconciliation" in res and isinstance(res["reconciliation"], dict):
                recon = res["reconciliation"]
                if recon.get("expected_change_checks") and not recon.get("reconciled"):
                    return False

            # Typed OracleResult requiredness lattice evaluation
            if "oracle_results" in res and isinstance(res["oracle_results"], list):
                for or_res in res["oracle_results"]:
                    req_level = str(or_res.get("requiredness", "REQUIRED")).upper()
                    outcome = str(or_res.get("outcome", "NOT_EVALUATED")).upper()
                    if req_level == "REQUIRED" and outcome != "PASS":
                        return False
                    # OPTIONAL and INFORMATIONAL oracles never gate attempt success

            # 3. Oracle rows: invalid or non-PASS assertions veto the attempt.
            for m in res.get("metrics") or []:
                if not isinstance(m, dict):
                    continue
                is_opt_or_info = m.get("severity") == "informational" or str(
                    m.get("requiredness", "")
                ).upper() in ("OPTIONAL", "INFORMATIONAL")
                if is_opt_or_info:
                    continue
                if m.get("invalid") or m.get("status") == "EVALUATION_INVALID":
                    return False
                outcome = str(m.get("outcome", "")).upper()
                if outcome:
                    if outcome != "PASS":
                        return False
                elif m.get("success") is not True:
                    return False
                if m.get("success") is False:
                    return False

            for h in res.get("state_hygiene") or []:
                if not isinstance(h, dict):
                    continue
                if h.get("invalid") or h.get("status") == "EVALUATION_INVALID":
                    return False
                if str(h.get("requiredness", "")).upper() in ("OPTIONAL", "INFORMATIONAL"):
                    continue
                outcome = str(h.get("outcome", "")).upper()
                if outcome:
                    if outcome != "PASS":
                        return False
                elif h.get("success") is not True:
                    return False
                if h.get("success") is False:
                    return False

            for p in res.get("state_parity") or []:
                if not isinstance(p, dict):
                    continue
                if p.get("invalid") or p.get("status") == "EVALUATION_INVALID":
                    return False
                if str(p.get("requiredness", "")).upper() in ("OPTIONAL", "INFORMATIONAL"):
                    continue
                outcome = str(p.get("outcome", "")).upper()
                if outcome:
                    if outcome != "PASS":
                        return False
                elif p.get("success") is not True:
                    return False
                if p.get("success") is False:
                    return False

            # 4. Policy denials are gating (first-class policy assertions).
            for pc in res.get("policy_checks") or []:
                if pc.get("decision") == "denied":
                    return False
        return True

    def calculate_pass_at_k(self, all_results: list[list[dict[str, Any]]], k: int) -> float:
        """
        Standard pass@k estimator over ACTUALLY EXECUTED attempts.
        Prefer `compute_attempt_statistics` for the full semantics contract.
        """
        from .statistics import pass_at_k_estimator

        n = len(all_results)
        successful = sum(1 for res in all_results if self._is_attempt_successful(res))
        return pass_at_k_estimator(n, successful, k)


async def run_scenario_async(
    scenario: dict,
    attempts: int = 1,
    run_id: str | None = None,
    seed: int | None = None,
    metadata: dict | None = None,
    max_turns: int | None = None,
    cancellation_event: Any | None = None,
    resumption_checkpoint: dict | None = None,
    resumption_token: str | None = None,
    provider_submission: bool = False,
    runner: BaseRunner | None = None,
    run_store: Any | None = None,
    config_resolver: Any | None = None,
    artifact_store: Any | None = None,
    checkpoint_store: Any | None = None,
    policy_evaluator: Any | None = None,
    signing_backend: Any | None = None,
    execution_backend: Any | None = None,
    approval_store: Any | None = None,
) -> EvaluationResult:
    """Run a scenario with the dependency graph selected by the execution backend."""
    if runner is None:
        runner = DefaultRunner(
            run_store=run_store,
            config_resolver=config_resolver,
            artifact_store=artifact_store,
            checkpoint_store=checkpoint_store,
            approval_store=approval_store,
            policy_evaluator=policy_evaluator,
            signing_backend=signing_backend,
            execution_backend=execution_backend,
        )
    elif hasattr(runner, "set_dependency_graph"):
        import copy

        runner = (
            runner._capture_invocation() if isinstance(runner, DefaultRunner) else copy.copy(runner)
        )
        runner.set_dependency_graph(
            run_store=run_store,
            config_resolver=config_resolver,
            artifact_store=artifact_store,
            checkpoint_store=checkpoint_store,
            approval_store=approval_store,
            policy_evaluator=policy_evaluator,
            signing_backend=signing_backend,
        )

    try:
        return await runner.run(
            scenario=scenario,
            attempts=attempts,
            run_id=run_id,
            seed=seed,
            metadata=metadata,
            max_turns=max_turns,
            cancellation_event=cancellation_event,
            resumption_checkpoint=resumption_checkpoint,
            resumption_token=resumption_token,
            provider_submission=provider_submission,
        )
    finally:
        from .adapters import close_adapter_sessions

        await close_adapter_sessions()


def run_scenario(*args: Any, **kwargs: Any) -> EvaluationResult:
    """Synchronous entry point using the same runner as asynchronous submissions."""
    no_current_loop = "There is no current event loop"
    try:
        with warnings.catch_warnings():
            # On Python 3.12 and 3.13 the default policy warns before lazily
            # creating a main-thread loop. Let asyncio.run own that lifecycle.
            warnings.filterwarnings(
                "error", message=f"^{no_current_loop}$", category=DeprecationWarning
            )
            loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = None
    except DeprecationWarning as warning:
        if str(warning) != no_current_loop:
            raise
        loop = None

    if loop is None:
        return asyncio.run(run_scenario_async(*args, **kwargs))

    if loop.is_running():
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor() as pool:
            return pool.submit(
                asyncio.run,
                run_scenario_async(*args, **kwargs),
            ).result()
    return loop.run_until_complete(run_scenario_async(*args, **kwargs))
