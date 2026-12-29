"""
plugins.py

Plugin management system for AgentV.
Handles dynamic discovery and loading of evaluation plugins.
Updated to respect Zero-Touch architecture and immutable core.
"""

from abc import ABC  # noqa: I001
import atexit
import concurrent.futures
from contextlib import contextmanager
from contextvars import ContextVar
import importlib.metadata
import importlib.util
import inspect
import json
import logging
import os
import time  # noqa: F401
from pathlib import Path
from typing import Any

from agentv_runtime.discovery import (
    discover_declared_plugin_instances,
    discover_extension_entry_points,
    set_extension,
)

from . import config

logger = logging.getLogger(__name__)

PLUGIN_TIMEOUT = config.PLUGIN_TIMEOUT

PERSISTENT_PLUGINS_PATH = config.PLUGINS_CONFIG_PATH
STRICT_PLUGINS = os.getenv("STRICT_PLUGINS", "false").lower() == "true"
_external_plugin_discovery_enabled: ContextVar[bool] = ContextVar(
    "external_plugin_discovery_enabled", default=True
)
_persistent_plugin_registry_enabled: ContextVar[bool] = ContextVar(
    "persistent_plugin_registry_enabled", default=True
)


@contextmanager
def disable_external_plugin_discovery():
    """Suppress external entry-point imports for the current async execution flow."""
    token = _external_plugin_discovery_enabled.set(False)
    try:
        yield
    finally:
        _external_plugin_discovery_enabled.reset(token)


@contextmanager
def disable_persistent_plugin_registry():
    """Suppress persisted optional plugins for the current execution flow.

    This is intentionally separate from entry-point discovery: a self-contained
    execution such as Quickstart must not import optional code configured in a
    developer's local registry, while the runtime's built-in plugins remain
    available.
    """
    token = _persistent_plugin_registry_enabled.set(False)
    try:
        yield
    finally:
        _persistent_plugin_registry_enabled.reset(token)


def _invoke_with_timeout(func, *args, **kwargs):
    """Executes a plugin hook with a security timeout using a non-blocking thread pool."""
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = executor.submit(func, *args, **kwargs)
    try:
        return future.result(timeout=PLUGIN_TIMEOUT)
    except concurrent.futures.TimeoutError:
        print(f"   [PluginManager] Timeout (>{PLUGIN_TIMEOUT}s) in hook execution.")
        executor.shutdown(wait=False, cancel_futures=True)
        raise
    finally:
        try:
            executor.shutdown(wait=False, cancel_futures=True)
        except Exception as e:
            logger.debug(f"[PluginManager] Executor shutdown cleanup: {e}")


class BaseEvalPlugin(ABC):  # noqa: B024
    """Base class for all evaluation plugins."""

    def before_evaluation(self, context: Any, span_context: dict[str, Any] | None = None):  # noqa: B027
        """Hook called before the evaluation scenario begins."""
        pass

    def after_evaluation(  # noqa: B027
        self, context: Any, results: list, span_context: dict[str, Any] | None = None
    ):
        """Hook called after the evaluation scenario completes."""
        pass

    def collect_proxy_fault_observations(self, context: Any) -> list[dict[str, Any]]:
        """Return signed proxy fault observation records to bind into the sealed trace."""
        return []

    def on_register_commands(self, registry: Any):  # noqa: B027
        """Hook to register custom CLI commands."""
        pass

    def on_discover_adapters(self, registry: Any):  # noqa: B027
        """Hook to register custom agent adapters."""
        pass

    def on_register_simulators(self, registry: dict):  # noqa: B027
        """Hook to register custom world simulators."""
        pass

    def on_discover_metrics(self, registry: Any):  # noqa: B027
        """Hook to register custom evaluation metrics."""
        pass

    def on_diagnose_failure(self, taxonomy: Any):  # noqa: B027
        """Hook to register custom forensic failure analyzers with the taxonomy engine."""
        pass

    def on_step_start(  # noqa: B027
        self,
        context: Any = None,
        node_id: str | None = None,
        node_data: dict[str, Any] | None = None,
        **kwargs: Any,
    ):
        """Hook called when a workflow DAG node or scenario step begins."""
        pass

    def on_step_end(  # noqa: B027
        self,
        context: Any = None,
        node_id: str | None = None,
        verdict: Any = None,
        **kwargs: Any,
    ):
        """Hook called when a workflow DAG node or scenario step completes."""
        pass

    def on_approval_preflight(  # noqa: B027
        self,
        context: Any,
        node_data: dict[str, Any] | None = None,
    ) -> dict[str, Any] | bool:
        """Hook called before a node can invoke an approval-capable agent.

        This is earlier than ``on_approval_request``.  It lets security
        mutations reject a declared HITL gate before an external agent is
        called and creates its own human-pause side effect.
        """
        return True

    def on_tool_request(  # noqa: B027
        self, context: Any, tool_name: str, arguments: dict[str, Any] | None = None
    ):
        """Hook called before tool execution to redirect, mutate, or short-circuit."""
        pass

    def on_before_commit(  # noqa: B027
        self, context: Any, state_diff: dict[str, Any] | None = None
    ) -> dict[str, Any] | bool:
        """Hook called before state update or transaction commit."""
        return True

    def on_rollback(  # noqa: B027
        self, context: Any, compensation_action: dict[str, Any] | None = None
    ) -> bool:
        """Hook called when executing a compensating rollback action."""
        return True

    def on_approval_request(  # noqa: B027
        self, context: Any, approval_data: dict[str, Any] | None = None
    ) -> dict[str, Any] | bool:
        """Hook called before evaluating a human-in-the-loop approval."""
        return True

    def on_approval_created(  # noqa: B027
        self, context: Any, request: Any
    ) -> None:
        """Hook called when a durable approval request is created and pending approval."""
        pass

    def on_approval_resolved(  # noqa: B027
        self, context: Any, request: Any
    ) -> None:
        """Hook called when a durable approval request is resolved (APPROVED/REJECTED)."""
        pass

    def on_artifact_created(  # noqa: B027
        self,
        run_id: str,
        artifact_name: str,
        artifact_path: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Hook called when an artifact is committed to the ArtifactStore (SOC 2 CC6.8)."""
        pass


class PluginManager:
    """
    Orchestrates plugin lifecycle.
    Updated to support instantiation for session-scoped isolation.
    """

    def __init__(self, *, explicit: bool = False):
        self.explicit = explicit
        self._sealed = False
        self._closed = False
        self._factories: dict[str, dict[str, Any]] = {}
        self._managed: dict[str, BaseEvalPlugin] = {}
        import threading
        import weakref

        self._issued = weakref.WeakValueDictionary()
        self._factory_lock = threading.Lock()
        self.plugins: list[BaseEvalPlugin] = []
        self._plugins = self.plugins  # Alias for diagnostic visibility
        self.provenance_map: dict[str, dict[str, Any]] = {}
        self._loaded = False
        self._last_load_time = 0

    def reset(self):
        """Resets the plugin manager state for tests."""
        self.plugins.clear()
        self._loaded = False

    def register_factory(
        self, name, factory, *, stateful: bool, fork_policy="fresh", configuration=None
    ):
        """Declare construction/state policy; never infer it from a mutable instance."""
        if not self.explicit or self._sealed:
            raise RuntimeError("PluginFactoryRegistrationRequiresUnsealedExplicitRegistry")
        if name in self._factories or fork_policy not in {"fresh", "copy", "reject"}:
            raise ValueError("Invalid or duplicate plugin factory policy")
        configuration = json.loads(json.dumps(configuration or {}, allow_nan=False, sort_keys=True))
        self._factories[name] = dict(
            factory=factory, stateful=stateful, fork_policy=fork_policy, configuration=configuration
        )
        return self

    def seal(self):
        self._sealed = True
        return self

    def materialize(self, name):
        if self._closed or name in self._managed:
            raise RuntimeError("PluginAlreadyMaterializedOrClosed")
        spec = self._factories[name]
        plugin = spec["factory"]()
        with self._factory_lock:
            if self._issued.get(id(plugin)) is plugin:
                raise RuntimeError("PluginFactoryReusedMutableInstance")
            self._issued[id(plugin)] = plugin
        self._managed[name] = plugin
        self.plugins.append(plugin)
        self._record_provenance(plugin, origin="CORE")
        return plugin

    def instantiate(self, *, seal=True):
        if not self.explicit:
            raise RuntimeError("ExplicitRegistryRequired")
        clone = PluginManager(explicit=True)
        clone._factories = dict(self._factories)
        clone._issued = self._issued
        clone._factory_lock = self._factory_lock
        for name in clone._factories:
            try:
                clone.materialize(name)
            except BaseException:
                clone.close()
                raise
        if seal:
            clone.seal()
        return clone

    def bind_execution(self, context):
        self.execution_context = context
        for plugin in self.plugins:
            bind = getattr(plugin, "bind_execution", None)
            if callable(bind):
                bind(context)

    def snapshot(self, *, for_fork=False, identity_only=False):
        import hashlib

        states = {}
        for name, spec in self._factories.items():
            plugin = self._managed.get(name)
            if plugin is None:
                raise RuntimeError("PluginFactoryNotInstantiated")
            if for_fork and not identity_only and spec["fork_policy"] == "reject":
                raise RuntimeError(f"PluginForkUnsupported: {name}")
            state = None
            if (
                not identity_only
                and spec["stateful"]
                and (not for_fork or spec["fork_policy"] == "copy")
            ):
                export = getattr(plugin, "export_state", None)
                if not callable(export):
                    raise RuntimeError(f"PluginStateCodecRequired: {name}")
                state = export()
            identity = {
                "implementation": f"{type(plugin).__module__}.{type(plugin).__qualname__}",
                "configuration": spec["configuration"],
                "stateful": spec["stateful"],
                "fork_policy": spec["fork_policy"],
                "provenance": self.provenance_map.get(type(plugin).__name__, {}).get("hash"),
            }
            states[name] = {
                "identity": hashlib.sha256(
                    json.dumps(identity, sort_keys=True).encode()
                ).hexdigest(),
                "state": state,
                "restore": bool(
                    spec["stateful"] and (not for_fork or spec["fork_policy"] == "copy")
                ),
            }
        return json.loads(json.dumps({"version": 1, "plugins": states}, allow_nan=False))

    def restore(self, snapshot, *, for_fork=False):
        if not isinstance(snapshot, dict) or snapshot.get("version") != 1:
            raise ValueError("PluginStateVersionMismatch")
        current = self.snapshot(identity_only=True, for_fork=for_fork)
        if set(snapshot.get("plugins", {})) != set(current["plugins"]):
            raise ValueError("PluginStateRegistryMismatch")
        for name, entry in snapshot["plugins"].items():
            if entry.get("identity") != current["plugins"][name]["identity"]:
                raise ValueError(f"PluginStateIdentityMismatch: {name}")
            if (
                type(entry.get("restore")) is not bool
                or entry["restore"] != current["plugins"][name]["restore"]
            ):
                raise ValueError(f"PluginStateRestorePolicyMismatch: {name}")
        # Validate the entire identity/policy set before invoking any state codec.
        for name, entry in snapshot["plugins"].items():
            if entry["restore"]:
                restore = getattr(self._managed[name], "restore_state", None)
                if not callable(restore):
                    raise RuntimeError(f"PluginStateCodecRequired: {name}")
                restore(entry["state"])

    def close(self):
        if self._closed:
            return
        self._closed = True
        errors = []
        for plugin in reversed(self.plugins):
            cleanup = getattr(plugin, "cleanup", None)
            if callable(cleanup):
                try:
                    cleanup()
                except Exception as exc:
                    logger.error(
                        "Plugin cleanup failed for %s", type(plugin).__name__, exc_info=True
                    )
                    errors.append(exc)
        if errors:
            raise RuntimeError("PluginCleanupFailed") from errors[0]

    def clone_for_session(self, *, seal=True) -> "PluginManager":
        """Create an isolated, session-scoped clone preserving discovered plugins."""
        if self.explicit:
            return self.instantiate(seal=seal)
        clone = PluginManager()
        clone.plugins = list(self.plugins)
        clone._plugins = clone.plugins
        clone.provenance_map = dict(self.provenance_map)
        clone._loaded = self._loaded
        clone._last_load_time = self._last_load_time
        return clone

    def load(self, path: str) -> dict[str, Any]:
        """
        Ad-hoc logic to load a single plugin from a path.
        Returns provenance metadata (path, hash) for forensic tracking.
        """
        if self.explicit:
            raise RuntimeError("ExplicitRegistryDisallowsAdHocDiscovery")
        path_obj = Path(path).resolve()
        if not path_obj.exists():
            raise FileNotFoundError(f"Plugin file not found: {path}")

        # 1. Forensic Hash Calculation
        from .forensics import compute_file_hash

        file_hash = compute_file_hash(path_obj)

        # 2. Dynamic Import
        module_name = path_obj.stem
        spec = importlib.util.spec_from_file_location(module_name, path_obj)
        if not spec or not spec.loader:
            raise ImportError(f"Could not load spec for plugin: {path}")

        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        # 3. Discovery & Instantiation
        found = False
        loaded_class = None
        for name_attr, obj in inspect.getmembers(module, inspect.isclass):
            # Ensure it's inside the module and inherits
            # (directly or indirectly) from BaseEvalPlugin
            # Note: module.__name__ is the canonical module name used during import
            if obj.__module__ == module.__name__ and any(
                base.__name__ == "BaseEvalPlugin" for base in obj.__mro__
            ):
                if not any(isinstance(p, obj) for p in self.plugins):
                    instance = obj()
                    self.plugins.append(instance)
                    found = True
                    loaded_class = name_attr
                    break
                else:
                    # Already loaded, find the existing one for metadata mapping
                    found = True
                    loaded_class = name_attr
                    break

        if not found:
            raise ValueError(f"No valid BaseEvalPlugin found in {path}")

        metadata = {
            "path": str(path_obj),
            "hash": file_hash,
            "class": loaded_class,
            "origin": "EXTERNAL",  # Ad-hoc injection
            "trusted": False,  # External plugins are untrusted by default
        }
        self.provenance_map[loaded_class] = metadata
        return metadata

    def register(self, plugin: BaseEvalPlugin, origin: str = "CORE"):
        """
        Authoritative Plugin Registration.
        Ensures the plugin is added to the active set and its provenance is recorded.
        """
        if self.explicit:
            raise RuntimeError("ExplicitRegistryRequiresDeclaredFactory")
        if not any(isinstance(p, plugin.__class__) for p in self.plugins):
            self.plugins.append(plugin)
            self._record_provenance(plugin, origin=origin)
            return True
        return False

    def _record_provenance(self, plugin_obj, origin="MEMBER"):
        """Internal helper to capture industrial provenance for any loaded plugin."""
        plugin_cls = plugin_obj.__class__
        class_name = plugin_cls.__name__

        if class_name in self.provenance_map:
            return

        try:
            source_file = inspect.getfile(plugin_cls)
            path_obj = Path(source_file).resolve()

            from .forensics import compute_file_hash

            file_hash = compute_file_hash(path_obj)

            self.provenance_map[class_name] = {
                "path": str(path_obj),
                "hash": file_hash,
                "class": class_name,
                "origin": origin,
                "trusted": origin in ["CORE", "MEMBER"],  # Default trust for internal/member
            }
        except (OSError, TypeError, ValueError):
            # Fallback for built-in or dynamically generated classes without physical files
            logger.debug("Failure in PluginManager._record_provenance", exc_info=True)
            self.provenance_map[class_name] = {
                "path": "builtin",
                "hash": "unknown",
                "class": class_name,
                "origin": "CORE",
                "trusted": True,
            }

    def load_plugins(self, force: bool = False, load_external: bool = True):
        """Discovers and loads plugins with an industrial 60s TTL debounce."""
        if self.explicit:
            return
        import time  # noqa: F811

        now = time.time()

        # Performance: Skip scan if loaded within 60s (unless forced)
        if self._loaded and not force:
            if now - self._last_load_time < 60:
                return

        self._last_load_time = now

        # 1. Discover external plugins via entry points (standard install)
        if (
            load_external
            and _external_plugin_discovery_enabled.get()
            and not os.getenv("AGENTV_DISABLE_EXTERNAL_PLUGINS")
        ):
            for entry_point in discover_extension_entry_points("plugins"):
                try:
                    plugin_cls = entry_point.load()
                    if not any(isinstance(p, plugin_cls) for p in self.plugins):
                        instance = plugin_cls()
                        self.plugins.append(instance)
                        self._record_provenance(instance, origin="MEMBER")
                except Exception as e:
                    # Forensic Transparency: Log all entry-point failures
                    logging.getLogger(__name__).debug(
                        "Failure in PluginManager.load_plugins", exc_info=True
                    )
                    print(
                        f"   [PluginManager] Warning: Entry-point load failure "
                        f"({entry_point.name}): {e}"
                    )

        # 2. Load manually registered persistent plugins (Industrial Dictionary Schema Only)
        if _persistent_plugin_registry_enabled.get() and PERSISTENT_PLUGINS_PATH.exists():
            try:
                from jsonschema.validators import validator_for

                from .loader import get_universal_registry

                with open(PERSISTENT_PLUGINS_PATH, encoding="utf-8") as f:
                    registry_data = json.load(f)

                universal_registry = get_universal_registry()
                # AUTHORITATIVELY resolve the plugins schema using the Logical Anchor
                # (Guardrails v3.4 Section 1.6 compliance)
                schema_uri = "https://agentvos.ai/spec/plugins/plugins.schema.json"
                try:
                    schema_resource = universal_registry.resolver().lookup(schema_uri).contents
                    validator_cls = validator_for(schema_resource)
                    validator = validator_cls(schema_resource, registry=universal_registry)
                    validator.validate(instance=registry_data)
                except Exception as ve:
                    # Registry Drift detected: This is a critical forensic warning
                    logging.getLogger(__name__).debug(
                        "Failure in PluginManager.load_plugins", exc_info=True
                    )
                    msg = (
                        f"   [PluginManager] CRITICAL: Registry Drift in {PERSISTENT_PLUGINS_PATH}"
                    )
                    print(f"{msg}: {ve}")
                    # In purity mode, we proceed but the warning is logged to the forensic trail

                declarations = registry_data.get("plugins", [])
                if not isinstance(declarations, list):
                    raise ValueError("Plugin registry field 'plugins' must be a list")
                for plugin_def in declarations:
                    try:
                        discovered = discover_declared_plugin_instances(
                            [plugin_def], BaseEvalPlugin
                        )
                        if not discovered:
                            continue
                        instance, plugin_def = discovered[0]
                        class_name = instance.__class__.__name__
                        if not any(isinstance(p, instance.__class__) for p in self.plugins):
                            self.plugins.append(instance)
                            # Forensic Provenance: Apply 'trusted' flag from registry
                            self._record_provenance(instance, origin="MEMBER")
                            self.provenance_map[class_name]["trusted"] = bool(
                                plugin_def.get("trusted", False)
                            )
                    except (Exception, SystemExit) as e:
                        logging.getLogger(__name__).debug(
                            "Failure in PluginManager.load_plugins", exc_info=True
                        )
                        msg = (
                            f"   [PluginManager] Failed to load plugin "
                            f"{plugin_def.get('module') if isinstance(plugin_def, dict) else '?'}: "
                            f"{e}"
                        )
                        if STRICT_PLUGINS:
                            raise ValueError(msg) from e
                        print(msg)
            except Exception as e:
                # Fail Fast: Registry corruption is a forensic blocker
                msg = f"CRITICAL: Failed to read forensic registry {PERSISTENT_PLUGINS_PATH}: {e}"
                raise ValueError(msg) from e

        # 3. Dynamic search in project-root 'plugins' directory
        from . import discovery

        root_plugins = discovery.discover_plugins_in_directory(
            config.PROJECT_ROOT / "plugins", BaseEvalPlugin, package_prefix="plugins"
        )
        for p in root_plugins:
            if not any(isinstance(existing, p.__class__) for existing in self.plugins):
                self.plugins.append(p)
                self._record_provenance(p, origin="PROJECT")

        # 4. Fallback for Internal Essential Plugins & Ecosystem Adapters
        # Discovery: Ensures core capabilities are loaded if entry-points are shadowed.
        internal_manifest = []

        # -- Core Essentials --
        try:
            from .coverage_plugin import CoveragePlugin

            internal_manifest.append(CoveragePlugin)
        except ImportError:
            # Debug log only for internal skips (expected in some envs)
            pass

        try:
            from .flight_recorder import FlightRecorderPlugin

            internal_manifest.append(FlightRecorderPlugin)
        except ImportError:
            pass

        try:
            from .reporting_plugin import ReportingPlugin

            internal_manifest.append(ReportingPlugin)
        except ImportError:
            pass

        try:
            from .artifact_plugin import ArtifactPlugin

            internal_manifest.append(ArtifactPlugin)
        except ImportError:
            pass

        try:
            from .publication_plugin import PublicationPlugin

            internal_manifest.append(PublicationPlugin)
        except ImportError:
            pass

        try:
            from .live_bridge_plugin import RemoteBridgePlugin

            internal_manifest.append(RemoteBridgePlugin)
        except ImportError:
            pass

        try:
            from .triage_plugin import TroubleshootingPlugin

            internal_manifest.append(TroubleshootingPlugin)
        except ImportError:
            pass

        try:
            from .mutations.mutator_plugin import RuntimeMutationPlugin

            internal_manifest.append(RuntimeMutationPlugin)
        except ImportError:
            pass

        # -- Ecosystem Adapters --
        try:
            from eval_runner.adapters.ag2 import AG2AdapterPlugin
            from eval_runner.adapters.claude import ClaudeAdapterPlugin
            from eval_runner.adapters.crewai import CrewAIAdapterPlugin
            from eval_runner.adapters.gemini import GeminiAdapterPlugin
            from eval_runner.adapters.grok import GrokAdapterPlugin
            from eval_runner.adapters.langchain import LangChainAdapterPlugin
            from eval_runner.adapters.langgraph import LangGraphAdapterPlugin
            from eval_runner.adapters.ollama import OllamaAdapterPlugin
            from eval_runner.adapters.openai import OpenAIAdapterPlugin

            internal_manifest.extend(
                [
                    OpenAIAdapterPlugin,
                    GeminiAdapterPlugin,
                    ClaudeAdapterPlugin,
                    OllamaAdapterPlugin,
                    GrokAdapterPlugin,
                    AG2AdapterPlugin,
                    CrewAIAdapterPlugin,
                    LangGraphAdapterPlugin,
                    LangChainAdapterPlugin,
                ]
            )
        except ImportError:
            pass

        # Robust Instantiation Loop (Zero-Touch Isolation)
        for PluginClass in internal_manifest:
            try:
                self.register(PluginClass(), origin="CORE")
            except Exception as e:
                # Log isolated failure without crashing the manager
                logging.getLogger(__name__).debug(
                    "Failure in PluginManager.load_plugins", exc_info=True
                )
                print(f"   [PluginManager] Isolated Failure loading {PluginClass.__name__}: {e}")

        self._loaded = True

    def trigger(self, hook_name: str, *args, **kwargs):
        """Triggers a plugin hook across all loaded plugins with timeout."""
        invoke = (lambda hook, *a, **kw: hook(*a, **kw)) if self.explicit else _invoke_with_timeout
        load_external = hook_name != "on_discover_adapters"
        self.load_plugins(load_external=load_external)
        for plugin in self.plugins:
            if hasattr(plugin, hook_name):
                try:
                    hook = getattr(plugin, hook_name)
                    # For metric discovery, we want to capture the provenance
                    if hook_name == "on_discover_metrics":
                        if self.explicit:
                            if (
                                type(plugin).on_discover_metrics
                                is not BaseEvalPlugin.on_discover_metrics
                            ):
                                raise RuntimeError(
                                    "ExplicitMetricDiscoveryUnsupported: "
                                    "configure stable metrics at host startup"
                                )
                            continue
                        # We pass a shim that injects the plugin's class name as the source

                        registry = args[0]
                        plugin_cls_name = plugin.__class__.__name__

                        class ScopedRegistry:
                            def __init__(self, reg, name):
                                self._reg = reg
                                self._name = name

                            def register(self, name: str, **kwargs):
                                return self._reg.register(name, source=self._name)

                            def __getattr__(self, name):
                                return getattr(self._reg, name)

                        invoke(hook, ScopedRegistry(registry, plugin_cls_name))
                    else:
                        invoke(hook, *args, **kwargs)
                except Exception as e:
                    if self.explicit:
                        raise
                    logging.getLogger(__name__).debug(
                        "Failure in PluginManager.trigger", exc_info=True
                    )
                    print(
                        f"   [PluginManager] Error in {hook_name} for {plugin.__class__.__name__}: {e}"  # noqa: E501
                    )

    # Alias to support both trigger() and trigger_hook()
    trigger_hook = trigger

    def finalize(self):
        """
        Explicitly triggers cleanup on all loaded plugins.
        Targeted at plugins that maintain file handles or state (e.g. FlightRecorder).
        """
        for plugin in self.plugins:
            # 1. Check for dedicated finalize_run (FlightRecorder pattern)
            if hasattr(plugin, "finalize_run"):
                try:
                    plugin.finalize_run()
                except Exception as e:
                    logging.getLogger(__name__).debug(
                        "Failure in PluginManager.finalize", exc_info=True
                    )
                    print(
                        f"   [PluginManager] Finalization Error ({plugin.__class__.__name__}): {e}"
                    )
            # 2. Check for general cleanup hook
            elif hasattr(plugin, "cleanup"):
                try:
                    plugin.cleanup()
                except Exception as e:
                    logging.getLogger(__name__).debug(
                        "Failure in PluginManager.finalize", exc_info=True
                    )
                    print(f"   [PluginManager] Cleanup Error ({plugin.__class__.__name__}): {e}")

    def trigger_interceptor(self, hook_name: str, *args, **kwargs) -> bool | dict:
        """
        Triggers an interceptor hook and returns consolidation of mutations or False if rejected.
        Supports binary (bool) and mutative (dict) return types.

        Mutative Return Schema:
        {
            "allowed": bool,
            "tool_name": str,
            "arguments": dict,
            "short_circuit_result": Any
        }
        """
        self.load_plugins()
        self.last_rejection_reason = None
        # Preserve the structured rejection for security boundaries.  Callers
        # must not have to reverse-engineer a root cause from display text.
        self.last_rejection_details = None
        mutations = {"allowed": True}
        has_mutation = False

        for plugin in self.plugins:
            if hasattr(plugin, hook_name):
                try:
                    hook = getattr(plugin, hook_name)
                    call_args = list(args)

                    if hook_name == "on_tool_request":
                        current_args = mutations.get("arguments", args[2] if len(args) > 2 else {})
                        current_tool = mutations.get(
                            "tool_name", args[1] if len(args) > 1 else None
                        )
                        if len(call_args) > 1:
                            call_args[1] = current_tool
                        if len(call_args) > 2:
                            call_args[2] = current_args
                    elif hook_name == "on_before_commit":
                        current_diff = mutations.get("state_diff", args[1] if len(args) > 1 else {})
                        if len(call_args) > 1:
                            call_args[1] = current_diff
                    elif hook_name == "on_tool_result":
                        current_result = mutations.get("result", args[2] if len(args) > 2 else None)
                        if len(call_args) > 2:
                            call_args[2] = current_result

                    result = hook(*call_args, **kwargs)

                    if result is False:
                        self.last_rejection_reason = "Blocked by plugin"
                        self.last_rejection_details = {"allowed": False}
                        return False

                    if isinstance(result, dict):
                        has_mutation = True
                        mutations.update(result)
                        if result.get("allowed") is False:
                            self.last_rejection_reason = result.get("error", "Blocked by plugin")
                            self.last_rejection_details = dict(result)
                            return False

                except Exception as e:
                    logging.getLogger(__name__).debug(
                        "Failure in PluginManager.trigger_interceptor", exc_info=True
                    )
                    required_hooks = set(getattr(plugin, "required_interceptor_hooks", ()))
                    if getattr(plugin, "is_mandatory", False) or hook_name in required_hooks:
                        raise RuntimeError(
                            f"Required interceptor {hook_name} failed for "
                            f"{plugin.__class__.__name__}: {e}"
                        ) from e
                    print(
                        f"   [PluginManager] Error in interceptor {hook_name} "
                        f"for {plugin.__class__.__name__}: {e}"
                    )

        return mutations if has_mutation else True

    def register_persistent(
        self,
        module_path: str,
        class_name: str | None = None,
        name: str | None = None,
        plugin_id: str | None = None,
    ):
        """Register a plugin persistently using the split module/class dictionary schema."""
        PERSISTENT_PLUGINS_PATH.parent.mkdir(parents=True, exist_ok=True)
        registry = {"plugins": []}
        if PERSISTENT_PLUGINS_PATH.exists():
            with open(PERSISTENT_PLUGINS_PATH, encoding="utf-8") as f:
                registry = json.load(f)

        # Forensic Normalization: Robust Discovery logic
        if not class_name:
            if module_path.endswith(".py") or os.path.isfile(module_path):
                # 1. It's a file. Normalize to stem and try to find the class.
                path_obj = Path(module_path)
                module_name = path_obj.stem

                # Heuristic 1: CamelCase candidate generation
                heuristic_base = "".join(x.capitalize() for x in module_name.split("_"))
                heuristic_candidates = {heuristic_base, f"{heuristic_base}Plugin"}

                # Heuristic 2: Introspection (Advanced Discovery)
                try:
                    spec = importlib.util.spec_from_file_location(module_name, module_path)
                    if spec and spec.loader:
                        module = importlib.util.module_from_spec(spec)
                        spec.loader.exec_module(module)

                        # Find all classes inheriting from BaseEvalPlugin
                        # (Avoiding circular import by comparing class name/base)
                        candidates = []
                        for name_attr, obj in inspect.getmembers(module, inspect.isclass):
                            if obj.__module__ != module.__name__:
                                continue
                            if any(
                                base.__name__ == "BaseEvalPlugin" or base.__name__ == "ABC"
                                for base in obj.__mro__
                            ):
                                candidates.append(name_attr)

                        if len(candidates) == 1:
                            class_name = candidates[0]
                        elif len(candidates) > 1:
                            # Intersection of candidates and heuristics
                            matches = heuristic_candidates.intersection(set(candidates))
                            if len(matches) == 1:
                                class_name = list(matches)[0]
                            else:
                                raise ValueError(
                                    f"Ambiguous plugin file: {len(candidates)} candidates found. "
                                    f"Please specify --class explicitly."
                                )

                        if not class_name:
                            class_name = heuristic_base
                except Exception as e:
                    logging.getLogger(__name__).debug(
                        "Failure in PluginManager.register_persistent", exc_info=True
                    )
                    if "Ambiguous" in str(e):
                        raise
                    # Fallback to the first heuristic if introspection is inconclusive
                    class_name = heuristic_base

                # Use the stem as the module path for registration to keep it portable
                module_path = module_name
            elif "." in module_path:
                # Assume legacy format module.Class
                module_path, class_name = module_path.rsplit(".", 1)

        if not class_name:
            raise ValueError(f"CRITICAL: Failed to resolve class_name for {module_path}")

        # Schema Alignment: Determine name and ID
        pid = plugin_id or class_name.lower()
        pname = name or pid

        # Collision check
        existing = [
            p
            for p in registry["plugins"]
            if p.get("module") == module_path and p.get("class") == class_name
        ]

        if not existing:
            registry["plugins"].append(
                {
                    "id": pid,
                    "name": pname,
                    "module": module_path,
                    "class": class_name,
                    "enabled": True,
                    "config": {},
                }
            )
            with open(PERSISTENT_PLUGINS_PATH, "w", encoding="utf-8") as f:
                json.dump(registry, f, indent=4)
            print(
                f"   [Plugins] Persistent registration saved: {pname} ({module_path}.{class_name})"
            )
        else:
            print(f"   [Plugins] Plugin already exists in registry: {module_path}.{class_name}")

    def unregister_persistent(self, module_path: str, class_name: str | None = None):
        """Unregister a plugin persistently by removing it from the dictionary-based registry."""
        if not PERSISTENT_PLUGINS_PATH.exists():
            return

        with open(PERSISTENT_PLUGINS_PATH, encoding="utf-8") as f:
            registry = json.load(f)

        initial_count = len(registry["plugins"])

        # Forensic Normalization: Consistent discovery for unregistration
        if not class_name:
            if module_path.endswith(".py") or os.path.isfile(module_path):
                module_path = Path(module_path).stem
            elif "." in module_path:
                module_path, class_name = module_path.rsplit(".", 1)

        if class_name:
            registry["plugins"] = [
                p
                for p in registry["plugins"]
                if not (p.get("module") == module_path and p.get("class") == class_name)
            ]
        else:
            # Fallback for name/id based removal if only one arg provided and no dots
            registry["plugins"] = [
                p
                for p in registry["plugins"]
                if p.get("module") != module_path
                and p.get("id") != module_path
                and p.get("name") != module_path
            ]

        if len(registry["plugins"]) < initial_count:
            with open(PERSISTENT_PLUGINS_PATH, "w", encoding="utf-8") as f:
                json.dump(registry, f, indent=4)
            print(
                f"   [Plugins] Persistent registration removed for: "
                f"{module_path}.{class_name or ''}"
            )
        else:
            print(f"   [Plugins] No plugin found matching: {module_path}.{class_name or ''}")


manager = PluginManager()
set_extension("plugins", manager)
atexit.register(manager.finalize)
