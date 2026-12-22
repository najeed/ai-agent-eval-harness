import asyncio
import logging
import os
import sys
from pathlib import Path

import aiohttp

from . import config


async def check_agent_reachable(url: str):
    """Checks if the agent endpoint is reachable."""
    try:
        # In Python 3.14, aiohttp might be sensitive to the loop state.
        # We explicitly pass the running loop.
        loop = asyncio.get_running_loop()
        async with aiohttp.ClientSession(loop=loop) as session:
            async with session.post(
                url,
                json={"task_description": "health_check"},
                timeout=aiohttp.ClientTimeout(total=2),
            ) as response:
                return response.status == 200 or response.status == 400
    except Exception:
        logging.getLogger(__name__).debug("Failure in check_agent_reachable", exc_info=True)
        return False


def check_security_health():
    """Performs an audit of the security posture (PBAC)."""
    print("  --- Security Audit (PBAC/Industrial) ---")

    # 1. API Key Checks
    dash_key = os.getenv("DASHBOARD_API_KEY")
    service_key = os.getenv("SERVICE_API_KEY")

    if not dash_key:
        print("  ❌ DASHBOARD_API_KEY is not set. Console will be inaccessible.")
    elif len(dash_key) < 16:
        print(
            f"  ⚠ DASHBOARD_API_KEY is weak ({len(dash_key)} chars). Recommend 32+ for production."
        )
    else:
        print(f"  ✔ DASHBOARD_API_KEY is configured (Length: {len(dash_key)})")

    if not service_key:
        if dash_key:
            print("  ℹ SERVICE_API_KEY is defaulting to DASHBOARD_API_KEY.")
        else:
            print("  ❌ SERVICE_API_KEY is not set. Programmatic REST API will be inaccessible.")
    else:
        print(f"  ✔ SERVICE_API_KEY is configured (Length: {len(service_key)})")

    # 2. Auth Provider Integrity
    try:
        from .console.auth_manager import Permission, get_auth_provider

        provider = get_auth_provider()
        print(f"  ✔ Auth Provider active: {provider.__class__.__name__}")

        # Test PBAC Node manifest
        if Permission.SCENARIOS_READ == "scenarios:read":
            print("  ✔ PBAC Permission Nodes are healthy")
        else:
            print("  ❌ PBAC Permission Nodes are misconfigured")
    except Exception as e:
        logging.getLogger(__name__).debug("Failure in check_security_health", exc_info=True)
        print(f"  ❌ Auth Provider Error: {str(e)}")

    # 3. Session Security (Secret Key)
    # We check if a secret key can be derived (used in app.py)
    if dash_key:
        try:
            from .utils import crypto

            derived = crypto.checksum(dash_key)
            if derived:
                print("  ✔ Session SECRET_KEY derivation is functional")
        except Exception:
            logging.getLogger(__name__).debug("Failure in check_security_health", exc_info=True)
            print("  ❌ Session Crypto Error")
    else:
        print("  ⚠ Session Security cannot be verified without an API Key")


def check_signing_audit_posture():
    """Performs an audit of cryptographic trace signing and governance posture."""
    print("  --- Cryptographic Signing & Audit Posture ---")

    signing_key_path = os.getenv("FLIGHT_RECORDER_KEY_PATH")
    signing_key_pem = os.getenv("CORE_ARTIFACT_SIGNING_PEM") or os.getenv(
        "CORE_ARTIFACT_SIGNING_PEM_SYSTEM_ID"
    )
    require_signing = os.getenv("EVAL_REQUIRE_SIGNING", "").lower() in ("true", "1", "yes")
    audit_level = int(os.getenv("AUDIT_LEVEL", "0") or 0)
    pqc_enabled = getattr(config, "PQC_ENABLED", False)
    pqc_strict = getattr(config, "PQC_STRICT_MODE", False)

    # 1. Key Configuration Check
    configured_key = signing_key_path or signing_key_pem
    if configured_key:
        key_desc = (
            f"Path: {signing_key_path}"
            if signing_key_path
            else f"Inline PEM ({len(signing_key_pem)} chars)"
        )
        print(f"  ✔ Cryptographic Signing Key configured ({key_desc})")
    else:
        if require_signing or audit_level >= 2:
            print(
                "  ❌ Fail-Closed Mandate Active: EVAL_REQUIRE_SIGNING=true or "
                "AUDIT_LEVEL>=2, but no signing key is configured!"
            )
        else:
            print(
                "  ⚠ Cryptographic signing is not configured — evaluation traces are unsigned. "
                "Set FLIGHT_RECORDER_KEY_PATH to enable."
            )

    # 2. Enforcement Posture
    if require_signing or audit_level >= 2:
        print(f"  ✔ Enforcement Posture: STRICT / FAIL-CLOSED (Audit Level: {audit_level})")
    else:
        print(f"  ℹ Enforcement Posture: STANDARD / PERMISSIVE (Audit Level: {audit_level})")

    # 3. Post-Quantum Cryptography (PQC)
    if pqc_enabled:
        strict_str = " (STRICT MODE)" if pqc_strict else ""
        print(f"  ✔ Hybrid PQC Signing active: ML-DSA-65 / FIPS 204{strict_str}")
    else:
        print("  ℹ Post-Quantum Cryptography (PQC) is disabled. Set PQC_ENABLED=true to enable.")


def show_registry_report():
    """Displays a detailed report of the resolved shim registry."""
    print("  --- Industrial Registry Audit (v1.3.0) ---")
    try:
        registry = config.RegistryManager.get_resolved_registry()
        shims = registry.get("shims", {})
        if not shims:
            print("  ⚠ Registry is empty (No shims defined).")
            return

        for name, definition in shims.items():
            resources = definition.get("resources", {})
            res_keys = ", ".join(resources.keys()) if resources else "None"
            print(f"  ✔ Shim '{name}': [{res_keys}]")

        # Display sanitized source locations (Security Hardening: No absolute paths)
        print("\n  Registry Sources:")
        print(f"    ✔ [Internal] {config.SHIM_RESOURCES_INTERNAL_PATH.name}")

        if config.SHIM_RESOURCES_D_DIR.exists():
            try:
                rel_d = config.SHIM_RESOURCES_D_DIR.relative_to(config.PROJECT_ROOT)
                print(f"    ✔ [Extensions] ./{rel_d}/")
            except ValueError:
                print(f"    ✔ [Extensions] {config.SHIM_RESOURCES_D_DIR.name}/")

    except Exception as e:
        logging.getLogger(__name__).debug("Failure in show_registry_report", exc_info=True)
        print(f"  ❌ Registry Diagnostic Error: {e}")


def collect_runtime_health(
    *,
    run_store: object | None = None,
    run_store_factory: object | None = None,
    ui_build_dir: str | Path | None = None,
    plugin_errors: list[dict[str, str]] | None = None,
) -> dict[str, object]:
    """
    Authoritative RuntimeHealth probe shared by CLI `doctor` and Console
    `/status` & `/v1/doctor`.
    """
    from datetime import UTC, datetime

    from agentv_runtime.interfaces import RunStore

    from .runtime_services import resolve_run_store
    from .signing_readiness import check_signing_readiness

    version = config._get_project_version()
    mode = "demo" if getattr(config, "ENABLE_DEMO", False) else "production"

    dependencies: dict[str, str] = {}
    details: list[str] = []

    signing_state = check_signing_readiness()
    signing_backend = "persistent" if signing_state.is_verifiable else "ephemeral"
    if signing_state.is_verifiable:
        dependencies["signing"] = "HEALTHY"
    elif signing_state.signer_type == "FAILED":
        dependencies["signing"] = "FAILED"
        if signing_state.error_message:
            details.append(signing_state.error_message)
    else:
        dependencies["signing"] = "DEGRADED"
        if signing_state.error_message:
            details.append(signing_state.error_message)

    try:
        if run_store is not None:
            store = run_store
        elif callable(run_store_factory):
            store = run_store_factory()
        else:
            store = resolve_run_store()
        if isinstance(store, RunStore) or callable(getattr(type(store), "health_check", None)):
            store.health_check()
        else:
            store.list_runs(limit=1)
        dependencies["run_vault"] = "HEALTHY"
        dependencies["run_store"] = "HEALTHY"
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as exc:
        logging.getLogger(__name__).debug("collect_runtime_health run_store failed", exc_info=True)
        dependencies["run_vault"] = "FAILED"
        dependencies["run_store"] = "FAILED"
        details.append(f"Run store unavailable: {exc}")

    try:
        scenarios_root = Path(config.PROJECT_ROOT) / "scenarios"
        scenarios_root.mkdir(exist_ok=True)
        dependencies["scenario_catalog"] = "HEALTHY"
    except OSError as exc:
        logging.getLogger(__name__).debug(
            "collect_runtime_health scenario_catalog failed", exc_info=True
        )
        dependencies["scenario_catalog"] = "FAILED"
        details.append(f"Scenario catalog unavailable: {exc}")

    gui_dist = (
        Path(ui_build_dir)
        if ui_build_dir
        else Path(config.PROJECT_ROOT) / "ui" / "visual-console" / "dist"
    )
    gui_ok = gui_dist.is_dir() and (gui_dist / "index.html").exists()
    if gui_ok:
        dependencies["gui_console"] = "HEALTHY"
    elif config.is_production():
        dependencies["gui_console"] = "FAILED"
        details.append(
            f"Production environment requires built visual-console artifact at {gui_dist}."
        )

    errors = list(plugin_errors or [])
    if errors:
        dependencies["plugins"] = "FAILED"
        for p_err in errors:
            details.append(
                f"Plugin registration failed for {p_err.get('plugin', 'unknown')}: "
                f"{p_err.get('error', '')}"
            )
    else:
        dependencies["plugins"] = "HEALTHY"

    failed = [k for k, v in dependencies.items() if v == "FAILED"]
    degraded = [k for k, v in dependencies.items() if v == "DEGRADED"]
    if failed:
        status = "UNREACHABLE"
    elif degraded:
        status = "DEGRADED"
    else:
        status = "HEALTHY"

    return {
        "status": status,
        "mode": mode,
        "version": version,
        "last_heartbeat": datetime.now(UTC).isoformat(),
        "dependencies": dependencies,
        "signing_backend": signing_backend,
        "details": details,
    }


async def run_doctor(show_registry: bool = False):
    """Environment validation logic."""
    print("\n[Doctor] AgentV - Environment Doctor\n")

    # 1. Python Version
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if sys.version_info < (3, 12):  # noqa: UP036
        print(f"  ❌ Python version {py_ver} is too old. Requires 3.12+")
    else:
        print(f"  ✔ Python version OK ({py_ver})")

    # 2. Dependencies
    deps = ["aiohttp", "flask", "jsonschema", "yaml"]
    missing = []
    for dep in deps:
        try:
            __import__(dep if dep != "yaml" else "yaml")
            print(f"  ✔ Dependency '{dep}' installed")
        except ImportError:
            missing.append(dep)
            print(f"  ❌ Dependency '{dep}' missing")

    # 3. Security Audit (New v1.2.4 Section)
    check_security_health()

    # 3.1 Cryptographic Signing & Audit Posture
    check_signing_audit_posture()

    # 3.2 Authoritative RuntimeHealth Probes (shared with /status and /v1/doctor)
    try:
        health = collect_runtime_health()
        print(f"  --- Runtime Health ({health['status']}) ---")
        for dep_name, dep_state in dict(health["dependencies"]).items():
            icon = "✔" if dep_state == "HEALTHY" else ("⚠" if dep_state == "DEGRADED" else "❌")
            print(f"  {icon} {dep_name}: {dep_state}")
        for detail in list(health["details"]):
            print(f"     ℹ {detail}")
    except Exception as exc:
        logging.getLogger(__name__).debug(
            "collect_runtime_health failed in run_doctor", exc_info=True
        )
        logging.getLogger(__name__).debug(
            "collect_runtime_health failed in run_doctor", exc_info=True
        )
        print(f"  ⚠ Runtime Health unavailable: {exc}")
        health = None

    # 3.5 Registry Audit (New v1.3.1 Section)
    if show_registry:
        show_registry_report()

    # 4. Directories
    dirs = ["industries", "scenarios", "runs", "reports"]
    for d in dirs:
        p = Path(d)
        if p.exists():
            print(f"  ✔ Directory '{d}/' exists")
        else:
            print(f"  ⚠ Directory '{d}/' not found (will be auto-created if needed)")

    # 5. Agent Connectivity
    agent_url = os.getenv("AGENT_API_URL", "http://localhost:5001/execute_task")
    is_reachable = await check_agent_reachable(agent_url)
    if is_reachable:
        print(f"  ✔ Agent endpoint reachable ({agent_url})")
    else:
        print(f"  ❌ Agent endpoint unreachable ({agent_url})")
        print("     Tip: Start the sample agent with 'python sample_agent/agent_app.py'")

    # 6. AES Schema
    schema_path = Path(__file__).parent.parent / "spec" / "aes" / "aes.schema.json"
    if schema_path.exists():
        print("  ✔ AES schema found")
    else:
        print(f"  ❌ AES schema missing at {schema_path}")

    print("\n" + "=" * 40 + "\n")
    return health
