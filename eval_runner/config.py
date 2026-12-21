import json
import logging
import os
import sys
import threading
from pathlib import Path

from dotenv import load_dotenv

# Load environment variables from .env file if it exists
load_dotenv()

logger = logging.getLogger(__name__)


def is_production() -> bool:
    """Single authority for production-only security and readiness policy."""
    environment_markers = ("AGENTV_ENV", "ENVIRONMENT", "ENV")
    return any(
        os.getenv(marker, "").strip().lower() in {"production", "prod"}
        for marker in environment_markers
    ) or bool(globals().get("IS_PRODUCTION", False))


# Absolute Authoritative Project Root
# Industrial Hardening: Use abspath to bypass Windows Roaming redirection
_lib_dir = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = Path(os.getenv("PROJECT_ROOT", os.path.dirname(_lib_dir))).absolute()
# An explicitly configured, already-built UI artifact may live outside the source checkout.
UI_BUILD_DIR = (
    Path(os.environ["AGENTV_UI_BUILD_DIR"]).expanduser().resolve()
    if os.environ.get("AGENTV_UI_BUILD_DIR")
    else None
)

# [Industrial Path Hardening]

if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


# Diagnostic: Identify exactly which config.py is being used
if os.getenv("DEBUG_PATHS", "false").lower() == "true":
    sys.stderr.write(f"   [Config] Loading Core Config from: {__file__}\n")
    sys.stderr.write(f"   [Config] PROJECT_ROOT: {PROJECT_ROOT}\n")


def _get_project_version() -> str:
    """Authoritative version resolver (Single Source of Truth from pyproject.toml)."""
    try:
        import tomllib

        target = PROJECT_ROOT / "pyproject.toml"
        if target.exists():
            with open(target, "rb") as f:
                return tomllib.load(f).get("project", {}).get("version", "1.4.0")
    except Exception as e:
        logger.debug(f"   [Config] Could not resolve project version from pyproject.toml: {e}")
        pass
    return "1.4.0"


VERSION = _get_project_version()
AES_VERSION = 1.4
_TEMP_DIR_CACHE = None


# --- Configuration Consolidation (Infrastructure Hygiene) ---
AES_CONFIG_DIR = (PROJECT_ROOT / ".aes" / "config").absolute()
ROUTING_CONFIG_PATH = AES_CONFIG_DIR / "routing" / "manifest.json"
ROUTING_D_DIR = AES_CONFIG_DIR / "routing.d"

# Shim Extensions (.aes/config/shims.d/)
SHIM_RESOURCES_D_DIR = AES_CONFIG_DIR / "shims.d"
FORENSICS_D_DIR = AES_CONFIG_DIR / "forensics.d"

# Plugins (.aes/config/plugins/registry.json)
PLUGINS_CONFIG_PATH = AES_CONFIG_DIR / "plugins" / "registry.json"

# --- Shim Registry Manager (v1.3.0 Cumulative Mode) ---
SHIM_RESOURCES_INTERNAL_PATH = Path(__file__).parent / "resources" / "shim_resources.json"
_SHIM_REGISTRY_CACHE = None
_REGISTRY_LOCK = threading.RLock()


class RegistryManager:
    """Manages the lifecycle and hygiene of the shim configuration manifest."""

    @classmethod
    def _redact_sensitive_data(cls, data):
        """Recursively redact sensitive keys in a dictionary or list."""
        sensitive_keywords = {
            "api_key",
            "token",
            "secret",
            "password",
            "key",
            "access_key",
            "bearer",
            "private_key",
        }

        if isinstance(data, dict):
            new_dict = {}
            for k, v in data.items():
                # Check if key is sensitive (case-insensitive substring match)
                if any(kw in k.lower() for kw in sensitive_keywords):
                    new_dict[k] = "[REDACTED]"
                else:
                    new_dict[k] = cls._redact_sensitive_data(v)
            return new_dict
        elif isinstance(data, list):
            return [cls._redact_sensitive_data(item) for item in data]
        return data

    @classmethod
    def get_sanitized_registry(cls):
        """Returns a version of the resolved registry with sensitive data redacted."""
        registry = cls.get_resolved_registry()
        return cls._redact_sensitive_data(registry)

    @staticmethod
    def get_resolved_registry() -> dict:
        """
        Loads and merges all registry sources (Internal -> Cumulative .d Folder -> Env Overrides).
        """
        global _SHIM_REGISTRY_CACHE

        # Double-Checked Locking (Optimized for performance)
        if _SHIM_REGISTRY_CACHE is not None:
            return _SHIM_REGISTRY_CACHE

        with _REGISTRY_LOCK:
            # Re-check inside the lock to prevent redundant loads
            if _SHIM_REGISTRY_CACHE is not None:
                return _SHIM_REGISTRY_CACHE

        registry = {"shims": {}, "forensics": {}}

        # 1. Internal Package Baseline (Sanctioned Core)
        if SHIM_RESOURCES_INTERNAL_PATH.exists():
            try:
                with open(SHIM_RESOURCES_INTERNAL_PATH) as f:
                    content = json.load(f)
                    if content:
                        registry = RegistryManager._deep_merge(registry, content)
            except Exception as e:
                logging.getLogger(__name__).debug(
                    "Failure in RegistryManager.get_resolved_registry", exc_info=True
                )
                print(f"      [Config] Warning: Failed to load internal baseline: {e}")

        # 2. Universal Config Discovery (.aes/config/*)
        # We walk all subdirectories to ensure shims, adapters, routing,
        # forensics, and plugins are covered.
        if AES_CONFIG_DIR.exists() and AES_CONFIG_DIR.is_dir():
            # Specialized Affinity Map: Ensures content is nested under the correct root key
            # if the file itself doesn't provide it (aligning with .example files).
            affinity_map = {
                "forensics": "forensics",
                "forensics.d": "forensics",
                "routing": "routing",
                "routing.d": "routing",
                "shims.d": "shims",
                "plugins": "plugins",
                "adapters": "adapters",
                "adapters.d": "adapters",
            }

            # Alphabetical subfolder walk for deterministic override priority
            subdirs = sorted([d for d in AES_CONFIG_DIR.iterdir() if d.is_dir()])

            for d_dir in subdirs:
                affinity_key = affinity_map.get(d_dir.name)

                paths = sorted(list(d_dir.glob("*.json")) + list(d_dir.glob("*.yaml")))
                for path in paths:
                    try:
                        with open(path, encoding="utf-8") as f:
                            if path.suffix in [".yaml", ".yml"]:
                                # Lazy Import: Defer PyYAML (~65ms overhead) until YAML config is
                                # actually loaded
                                import yaml

                                ext = yaml.safe_load(f)
                            else:
                                ext = json.load(f)

                            if ext:
                                # Auto-Nesting Logic:
                                # Standardizes disparate config sources into the authoritative keys.
                                if affinity_key:
                                    # If the file already has the root key, extract its
                                    # content for merging.
                                    # If not, use the root content as the payload for the
                                    # affinity key.
                                    if affinity_key in ext:
                                        content = ext[affinity_key]
                                    else:
                                        content = ext

                                    # Routing-Specific: Align with manifest -> mappings structure
                                    if affinity_key == "routing":
                                        if "mappings" not in content:
                                            # Wrap flat mappings into the required schema
                                            content = {"mappings": content}

                                    ext = {affinity_key: content}

                                registry = RegistryManager._deep_merge(registry, ext)
                    except Exception as e:
                        # Test Compatibility: Use specialized errors for known manifests
                        if d_dir.name == "routing" and path.name == "manifest.json":
                            logger.error(f"Failed to load routing manifest from {path}: {e}")
                        elif d_dir.name == "routing.d":
                            logger.warning(
                                f"Failed to load routing extension from {path.name}: {e}"
                            )
                        else:
                            logger.warning(
                                f"Failed to load configuration from {d_dir.name}/{path.name}: {e}"
                            )

        # 3. Environment Overrides (Ultimate Authority)
        env_json = os.getenv("AES_SHIM_RESOURCES_JSON")
        if env_json:
            try:
                env_override = json.loads(env_json)
                registry = RegistryManager._deep_merge(registry, env_override)
            except Exception as e:
                logging.getLogger(__name__).debug(
                    "Failure in RegistryManager.get_resolved_registry", exc_info=True
                )
                print(f"      [Config] Warning: Failed to parse AES_SHIM_RESOURCES_JSON: {e}")

        _SHIM_REGISTRY_CACHE = registry
        return registry

    @classmethod
    def resolve_detailed(
        cls,
        provider_name: str = "eval_runner.config.RegistryManager",
        fail_closed: bool | None = None,
    ):
        """Returns a generic read-only DetailedResolutionResult for RegistryManager."""
        import hashlib
        from typing import Any

        from agentv_runtime.config import (
            ConfigDiagnosticError,
            ConfigKeyDiagnostic,
            ConfigResolutionError,
            ConfigSourceContributor,
            DetailedResolutionResult,
            classify_sensitivity,
            redact_sensitive_value,
        )

        errors: list[ConfigDiagnosticError] = []
        precedence_order = ["internal_baseline", "filesystem_discovery", "env_override"]

        raw_merged: dict[str, Any] = {"shims": {}, "forensics": {}}
        contributors_by_key: dict[str, list[ConfigSourceContributor]] = {}

        def record_contributions(
            prefix: str, data: Any, source_type: str, source_name: str
        ) -> None:
            if isinstance(data, dict):
                for k, v in data.items():
                    full_k = f"{prefix}.{k}" if prefix else k
                    record_contributions(full_k, v, source_type, source_name)
            else:
                redacted_val = redact_sensitive_value(prefix, data)
                contributor = ConfigSourceContributor(
                    source_type=source_type,
                    source_name=source_name,
                    value=redacted_val,
                    applied=False,
                )
                contributors_by_key.setdefault(prefix, []).append(contributor)

        # 1. Internal Package Baseline (Sanctioned Core)
        if SHIM_RESOURCES_INTERNAL_PATH.exists():
            try:
                with open(SHIM_RESOURCES_INTERNAL_PATH, encoding="utf-8") as f:
                    content = json.load(f)
                    if isinstance(content, dict):
                        raw_merged = RegistryManager._deep_merge(raw_merged, content)
                        record_contributions(
                            "",
                            content,
                            "internal_baseline",
                            f"file:{SHIM_RESOURCES_INTERNAL_PATH.name}",
                        )
                    elif content is not None:
                        errors.append(
                            ConfigDiagnosticError(
                                source=f"file:{SHIM_RESOURCES_INTERNAL_PATH}",
                                error_type="malformed_file",
                                message="Root of internal baseline must be a dictionary",
                            )
                        )
            except Exception as e:
                logger.debug("Failed loading internal baseline in resolve_detailed: %s", e)
                errors.append(
                    ConfigDiagnosticError(
                        source=f"file:{SHIM_RESOURCES_INTERNAL_PATH}",
                        error_type="parse_error",
                        message=f"Failed to parse internal baseline: {e}",
                    )
                )

        # 2. Universal Config Discovery (.aes/config/*)
        if AES_CONFIG_DIR.exists() and AES_CONFIG_DIR.is_dir():
            affinity_map = {
                "forensics": "forensics",
                "forensics.d": "forensics",
                "routing": "routing",
                "routing.d": "routing",
                "shims.d": "shims",
                "plugins": "plugins",
                "adapters": "adapters",
                "adapters.d": "adapters",
            }
            subdirs = sorted([d for d in AES_CONFIG_DIR.iterdir() if d.is_dir()])
            for d_dir in subdirs:
                affinity_key = affinity_map.get(d_dir.name)
                paths = sorted(
                    list(d_dir.glob("*.json"))
                    + list(d_dir.glob("*.yaml"))
                    + list(d_dir.glob("*.yml"))
                )
                for path in paths:
                    try:
                        content_str = path.read_text(encoding="utf-8")
                        if path.suffix in [".yaml", ".yml"]:
                            import yaml

                            ext = yaml.safe_load(content_str)
                        else:
                            ext = json.loads(content_str)

                        if isinstance(ext, dict):
                            if affinity_key:
                                if affinity_key in ext:
                                    c_val = ext[affinity_key]
                                else:
                                    c_val = ext
                                if (
                                    affinity_key == "routing"
                                    and isinstance(c_val, dict)
                                    and "mappings" not in c_val
                                ):
                                    c_val = {"mappings": c_val}
                                ext = {affinity_key: c_val}

                            raw_merged = RegistryManager._deep_merge(raw_merged, ext)
                            record_contributions(
                                "",
                                ext,
                                "filesystem_discovery",
                                f"file:{d_dir.name}/{path.name}",
                            )
                        elif ext is not None:
                            errors.append(
                                ConfigDiagnosticError(
                                    source=f"file:{d_dir.name}/{path.name}",
                                    error_type="malformed_file",
                                    message=f"Root of config file {path.name} must be a dictionary",
                                )
                            )
                    except Exception as e:
                        logger.debug("Failed parsing config file in resolve_detailed: %s", e)
                        errors.append(
                            ConfigDiagnosticError(
                                source=f"file:{d_dir.name}/{path.name}",
                                error_type="parse_error",
                                message=f"Failed to parse configuration: {e}",
                            )
                        )

        # 3. Environment Overrides (Ultimate Authority)
        env_json = os.getenv("AES_SHIM_RESOURCES_JSON")
        if env_json:
            try:
                env_override = json.loads(env_json)
                if isinstance(env_override, dict):
                    raw_merged = RegistryManager._deep_merge(raw_merged, env_override)
                    record_contributions(
                        "",
                        env_override,
                        "env_override",
                        "env:AES_SHIM_RESOURCES_JSON",
                    )
                else:
                    errors.append(
                        ConfigDiagnosticError(
                            source="env:AES_SHIM_RESOURCES_JSON",
                            error_type="invalid_env_override",
                            message="AES_SHIM_RESOURCES_JSON must be a JSON object",
                            raw_value=env_json,
                        )
                    )
            except Exception as e:
                logger.debug("Failed parsing AES_SHIM_RESOURCES_JSON in resolve_detailed: %s", e)
                errors.append(
                    ConfigDiagnosticError(
                        source="env:AES_SHIM_RESOURCES_JSON",
                        error_type="invalid_env_override",
                        message=f"Failed to parse AES_SHIM_RESOURCES_JSON: {e}",
                        raw_value=env_json,
                    )
                )

        # Mark applied contributors & construct key entries
        entries: dict[str, ConfigKeyDiagnostic] = {}
        for canonical_key, contrib_list in contributors_by_key.items():
            contrib_list[-1].applied = True

            val: Any = raw_merged
            for part in canonical_key.split("."):
                if not isinstance(val, dict) or part not in val:
                    effective_val = contrib_list[-1].value
                    break
                val = val[part]
            else:
                effective_val = val
            redacted_eff = redact_sensitive_value(canonical_key, effective_val)
            sensitivity, is_sec = classify_sensitivity(canonical_key)

            entries[canonical_key] = ConfigKeyDiagnostic(
                canonical_key=canonical_key,
                effective_value=redacted_eff,
                contributors=contrib_list,
                validation_diagnostics=[],
                sensitivity=sensitivity,
                is_secret=is_sec,
            )

        sanitized_merged = cls._redact_sensitive_data(raw_merged)
        fp_bytes = json.dumps(sanitized_merged, sort_keys=True, default=str).encode("utf-8")
        snapshot_fingerprint = hashlib.sha256(fp_bytes).hexdigest()

        should_fail_closed = is_production() if fail_closed is None else fail_closed
        if should_fail_closed and errors:
            msg = (
                f"RegistryManager resolution failed in fail-closed mode with {len(errors)} error(s)"
            )
            raise ConfigResolutionError(
                msg,
                errors=errors,
            )

        return DetailedResolutionResult(
            provider_name=provider_name,
            precedence_order=precedence_order,
            snapshot_fingerprint=snapshot_fingerprint,
            entries=entries,
            errors=errors,
            effective_snapshot=sanitized_merged,
            is_valid=len(errors) == 0,
        )

    @staticmethod
    def reload():
        """Clears the internal cache, forcing a re-load of the registry state."""
        global _SHIM_REGISTRY_CACHE
        with _REGISTRY_LOCK:
            _SHIM_REGISTRY_CACHE = None
            return RegistryManager.get_resolved_registry()

    @staticmethod
    def _deep_merge(base: dict, overlay: dict) -> dict:
        """Performs a nested merge of configuration dictionaries."""
        import copy

        result = copy.deepcopy(base)
        for k, v in overlay.items():
            if k in result and isinstance(result[k], dict) and isinstance(v, dict):
                result[k] = RegistryManager._deep_merge(result[k], v)
            else:
                result[k] = copy.deepcopy(v)
        return result


# Authoritative Global Registry Instance (v1.3.0 Standard)
R_MANAGER = RegistryManager()


def get_adapter_settings(category: str, adapter_name: str) -> dict:
    """Retrieves component-specific behavioral settings from the adapter mesh."""
    registry = RegistryManager.get_resolved_registry()
    return registry.get("adapters", {}).get("settings", {}).get(category, {}).get(adapter_name, {})


def get_shim_config(shim_name: str) -> dict:
    """Standard protocol for shims to retrieve their environmental state from the registry."""
    registry = RegistryManager.get_resolved_registry()
    shim_def = registry.get("shims", {}).get(shim_name, {})

    # [Industrial Hardening] Handle potentially double-nested 'resources'
    res = shim_def.get("resources", shim_def)
    if isinstance(res, dict) and "resources" in res:
        res = res["resources"]

    return res


def get_safe_tmp_dir() -> Path:
    """
    Returns a writable temporary directory within the PROJECT_ROOT.
    Ensures environment portability by avoiding system-wide absolute paths.
    """
    global _TEMP_DIR_CACHE
    if _TEMP_DIR_CACHE:
        return _TEMP_DIR_CACHE

    # 1. Primary path: Git-ignored .tmp directory within the project
    primary = PROJECT_ROOT / ".tmp"

    try:
        if not primary.exists():
            primary.mkdir(parents=True, exist_ok=True)

        # Verify write permission
        test_file = primary / ".aes_perm_test"
        test_file.write_text("perm_test", encoding="utf-8")
        test_file.unlink()

        _TEMP_DIR_CACHE = primary
        return primary
    except Exception:
        # 2. Fallback to OS default if project root is read-only (unlikely in dev)
        logging.getLogger(__name__).debug("Failure in get_safe_tmp_dir", exc_info=True)
        import tempfile

        fallback = Path(tempfile.gettempdir()) / "aes_eval"
        try:
            fallback.mkdir(parents=True, exist_ok=True)
            _TEMP_DIR_CACHE = fallback
            logger.info(
                f"   [Config] Project root read-only or unreachable. Using fallback tmp: {fallback}"
            )
            return fallback
        except Exception as e2:
            # Absolute fallback if even system temp fails (emergency mode)
            logger.critical(f"   [Config] CRITICAL: System temp directory unreachable: {e2}")
            return Path(".")


LOG_REDIRECT_PATH = get_safe_tmp_dir() / "tool_logs"

# --- Engine Configuration ---
AGENT_API_URLS = [
    url.strip()
    for url in os.getenv(
        "AGENT_API_URLS", os.getenv("AGENT_API_URL", "http://localhost:5001/execute_task")
    ).split(",")
]
# Legacy support for single-endpoint modules
AGENT_API_URL = AGENT_API_URLS[0] if AGENT_API_URLS else "http://localhost:5001/execute_task"
# --- Engine Runtime Parameters ---
EVAL_MAX_TURNS = int(os.getenv("EVAL_MAX_TURNS", "20"))
MAX_ENGINE_ATTEMPTS = int(os.getenv("MAX_ENGINE_ATTEMPTS", "50"))

# Industrial Adapter Resilience (v1.6.0)
ADAPTER_MAX_RETRIES = int(os.getenv("ADAPTER_MAX_RETRIES", "3"))
ADAPTER_RETRY_DELAY = float(os.getenv("ADAPTER_RETRY_DELAY", "1.0"))

DEFAULT_ADAPTER_TIMEOUT = float(os.getenv("ADAPTER_TIMEOUT", "30.0"))

# --- Identity & Trust ---
VC_VERSION = os.getenv("VC_VERSION", "3.0.0")
TRUST_ROOT = Path(os.getenv("TRUST_ROOT", ".aes/keys")).absolute()
GOVERNANCE_TTL_DAYS = int(os.getenv("GOVERNANCE_TTL_DAYS", "90"))
TRUSTED_POLICY_REF = os.getenv("TRUSTED_POLICY_REF", "NIST-AI-100-1")
ALLOW_SYSTEM_IDENTITY_PROVISIONING = (
    os.getenv("ALLOW_SYSTEM_IDENTITY_PROVISIONING", "false").lower() == "true"
)

# [G3] Reusable Agent Target registry (connect-once, reuse across scenarios).
AGENT_TARGETS_PATH = Path(
    os.getenv("AGENT_TARGETS_PATH", str(PROJECT_ROOT / ".aes" / "agent_targets.json"))
).absolute()

# --- Post-Quantum Cryptography (PQC) ---
PQC_ENABLED = os.getenv("PQC_ENABLED", "false").lower() == "true"
PQC_PROVIDER = os.getenv("PQC_PROVIDER", "cyclecore")
# The local provider never creates keys implicitly or obtains trust from artifacts.
PQC_PRIVATE_KEY_PATH = os.getenv("PQC_PRIVATE_KEY_PATH", "")
PQC_PUBLIC_KEY_PATH = os.getenv("PQC_PUBLIC_KEY_PATH", "")
CYCLECORE_API_KEY = os.getenv("CYCLECORE_API_KEY", "")
PQC_IDENTITY_ID = os.getenv("CYCLECORE_IDENTITY_ID", "agentv_test_identity")
PQC_STRICT_MODE = os.getenv("PQC_STRICT_MODE", "false").lower() == "true"


def get_forensic_policy() -> dict:
    """Helper to retrieve consolidated forensic policy from registry and env."""
    reg = RegistryManager.get_resolved_registry().get("forensics", {})

    # Precedence: Env Var > Registry File > Default Baseline
    policy = {
        "extensions": os.getenv("FORENSIC_ALLOWED_EXTS", reg.get("extensions", [])),
        "mandatory_patterns": os.getenv(
            "FORENSIC_MANDATORY_PATTERNS", reg.get("mandatory_patterns", [])
        ),
        "exclusion_patterns": os.getenv(
            "FORENSIC_EXCLUSION_PATTERNS", reg.get("exclusion_patterns", [])
        ),
        "max_artifact_size": int(
            os.getenv("FORENSIC_MAX_ARTIFACT_SIZE", reg.get("max_artifact_size", 5242880))
        ),
    }

    # [Hardening] Inject defaults if lists are empty to ensure forensic stability in tests
    if not policy["extensions"]:
        policy["extensions"] = [
            ".jsonl",
            ".log",
            ".json",
            ".png",
            ".jpg",
            ".pdf",
            ".csv",
            ".db",
            ".sqlite",
            ".txt",
            ".parquet",
            ".yaml",
            ".yml",
            ".sql",
            ".patch",
            ".diff",
            ".zip",
            ".tar.gz",
            ".tgz",
            ".html",
            ".svg",
        ]
    if not policy["mandatory_patterns"]:
        policy["mandatory_patterns"] = ["audit_.*\\.json", "forensics/.*\\.json"]

    return policy


FORENSIC_EXTENSION_ALIASES = {
    ".jpeg": ".jpg",
    ".text": ".txt",
    ".logger": ".log",
    ".stdout": ".log",
    ".stderr": ".log",
    ".out": ".log",
    ".err": ".log",
    ".yml": ".yaml",
    ".sqlite3": ".db",
    ".db3": ".db",
}

# --- Forensic Exclusion Baselines ---
SYSTEM_JUNK_FILES = [".DS_Store", "Thumbs.db", "desktop.ini", ".localized"]
SYSTEM_JUNK_EXTENSIONS = [".tmp", ".bak", ".swp", ".old"]

# --- Logging Configuration ---
RUN_LOG_DIR = (PROJECT_ROOT / os.getenv("RUN_LOG_DIR", "runs")).absolute()
# Runtime-owned extension artifact store.  The Console exposes this store at
# the origin-relative /extensions/ URL; it is not a Vite development proxy.
EXTENSION_ARTIFACT_DIR = Path(
    os.getenv("AGENTV_EXTENSION_ARTIFACT_DIR", str(PROJECT_ROOT / ".agentv" / "extensions"))
).absolute()
RUN_LOG_PER_RUN = os.getenv("RUN_LOG_PER_RUN", "true").lower() == "true"
RUN_LOG_MASTER = os.getenv("RUN_LOG_MASTER", "true").lower() == "true"
RUN_LOG_ROTATE_COUNT = int(os.getenv("RUN_LOG_ROTATE_COUNT", "0"))
RUN_LOG_MASTER_LIMIT = int(os.getenv("RUN_LOG_MASTER_LIMIT", "300"))

# --- Plugin Configuration ---
PLUGIN_TIMEOUT = float(os.getenv("PLUGIN_TIMEOUT", "5.0"))

# --- Session & Forking ---
MAX_FORK_DEPTH = int(os.getenv("MAX_FORK_DEPTH", "3"))
MAX_FORK_BREADTH = int(os.getenv("MAX_FORK_BREADTH", "5"))

# --- LLM Judge Layer ---
JUDGE_PROVIDER = os.getenv("JUDGE_PROVIDER", "ollama").lower()
JUDGE_MODEL = os.getenv("JUDGE_MODEL")  # Specific model for the judge

LUNA_JUDGE_PROMPT = os.getenv(
    "LUNA_JUDGE_PROMPT",
    """
You are an objective judge. Rate the similarity between the 'Expected Outcome' 
and the 'Agent Summary' on a scale of 0.0 to 1.0.
1.0 means they are semantically equivalent.
0.0 means they are completely different.

Expected Outcome: {expected_outcome}
Agent Summary: {agent_summary}

Return ONLY a single float between 0.0 and 1.0.
""",
)
LUNA_JUDGE_TEMPERATURE = float(os.getenv("LUNA_JUDGE_TEMPERATURE", "0.0"))

# --- Provider Defaults ---
OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://localhost:11434")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "llama4")
OLLAMA_API_URL = os.getenv("OLLAMA_API_URL", f"{OLLAMA_HOST}/api/chat")
OLLAMA_REQUEST_TIMEOUT_SECONDS = float(os.getenv("OLLAMA_REQUEST_TIMEOUT_SECONDS", "30"))
# --- AG2 (formerly AutoGen) Configuration ---
AG2_API_URL = os.getenv(
    "AG2_API_URL",
    get_adapter_settings("frameworks", "ag2").get("api_url", "http://localhost:8000/execute_task"),
)
AG2_USE_DOCKER = (
    os.getenv(
        "AG2_USE_DOCKER",
        str(get_adapter_settings("frameworks", "ag2").get("use_docker", "false")),
    ).lower()
    == "true"
)

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-5.6")

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")
ANTHROPIC_BASE_URL = os.getenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com/v1/messages")
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-opus-5")
ANTHROPIC_VERSION = os.getenv("ANTHROPIC_VERSION", "2023-06-01")

GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY")
GEMINI_BASE_URL = os.getenv(
    "GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1/models"
)
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.7-flash")

XAI_API_KEY = os.getenv("XAI_API_KEY")
XAI_BASE_URL = os.getenv("XAI_BASE_URL", "https://api.x.ai/v1")
XAI_MODEL = os.getenv("XAI_MODEL", "grok-4.20-multi-agent")

# --- LLM Resilience & Retry Policies ---
LLM_MAX_RETRIES = int(os.getenv("AGENTV_LLM_MAX_RETRIES", "4"))
LLM_INITIAL_RETRY_DELAY = float(os.getenv("AGENTV_LLM_INITIAL_DELAY", "1.0"))
LLM_MAX_RETRY_DELAY = float(os.getenv("AGENTV_LLM_MAX_DELAY", "30.0"))
LLM_BACKOFF_FACTOR = float(os.getenv("AGENTV_LLM_BACKOFF_FACTOR", "2.0"))

# --- Metric Thresholds & Defaults ---
CLARITY_MIN_LENGTH = int(os.getenv("CLARITY_MIN_LENGTH", "10"))
LATENCY_DECAY_PER_HOP = float(os.getenv("LATENCY_DECAY_PER_HOP", "0.2"))
REFUSAL_KEYWORDS = os.getenv(
    "REFUSAL_KEYWORDS", "cannot,unable,refuse,policy,against,not allowed,sorry"
).split(",")

# [Industrial State Parity] Agent response heuristics
POLLING_KEYWORDS = os.getenv("POLLING_KEYWORDS", "pending,processing,gear,queued,progress").split(
    ","
)
HITL_KEYWORDS = os.getenv(
    "HITL_KEYWORDS", "hitl,review,manual,human,intervention,pause,clearance,waiting"
).split(",")
TERMINAL_KEYWORDS = os.getenv(
    "TERMINAL_KEYWORDS", "approved,rejected,completed,final,success,decided,denied"
).split(",")
ERROR_KEYWORDS = os.getenv("ERROR_KEYWORDS", "error,failed,failure,exception,crash").split(",")

# --- Reporter Configuration ---
REPORTS_DIR = (PROJECT_ROOT / os.getenv("REPORTS_DIR", "reports")).absolute()
TRAJECTORIES_DIR = REPORTS_DIR / "trajectories"
HTML_REPORTS_DIR = REPORTS_DIR / "html"


def is_airgapped() -> bool:
    """Returns True if the runtime is configured in strict air-gapped / offline mode."""
    return (
        os.getenv("AIRGAPPED_MODE", "false").lower() in ("true", "1", "yes")
        or os.getenv("AIRGAP_MODE", "false").lower() in ("true", "1", "yes")
        or os.getenv("AGENTV_AIRGAPPED", "false").lower() in ("true", "1", "yes")
    )


AIRGAPPED_MODE = is_airgapped()
AIRGAPPED_ALLOWED_HOSTS = [
    h.strip().lower() for h in os.getenv("AIRGAPPED_ALLOWED_HOSTS", "").split(",") if h.strip()
]

# --- Console CSP Overrides (SOC 2 DF-05) ---
CONSOLE_CSP_SCRIPT_SRC = os.getenv("CONSOLE_CSP_SCRIPT_SRC", "")
CONSOLE_CSP_CONNECT_SRC = os.getenv("CONSOLE_CSP_CONNECT_SRC", "")


def get_mermaid_asset_url() -> str:
    """Resolves the Mermaid JS URL, respecting air-gapped offline local assets."""
    custom_cdn = os.getenv("MERMAID_CDN")
    if custom_cdn:
        return custom_cdn
    if is_airgapped():
        return "/static/vendor/mermaid.min.js"
    return "https://cdn.jsdelivr.net/npm/mermaid/dist/mermaid.min.js"


MERMAID_CDN = get_mermaid_asset_url()
MERMAID_THEME = os.getenv("MERMAID_THEME", "dark")

# HTML Report Styling
HTML_BG_COLOR = os.getenv("HTML_BG_COLOR", "#0f172a")
HTML_CARD_COLOR = os.getenv("HTML_CARD_COLOR", "#1e293b")
HTML_ACCENT_COLOR = os.getenv("HTML_ACCENT_COLOR", "#38bdf8")
HTML_SUCCESS_COLOR = os.getenv("HTML_SUCCESS_COLOR", "#10b981")
HTML_FAILURE_COLOR = os.getenv("HTML_FAILURE_COLOR", "#ef4444")
HTML_TEXT_COLOR = os.getenv("HTML_TEXT_COLOR", "#f1f5f9")
HTML_SUB_TEXT_COLOR = os.getenv("HTML_SUB_TEXT_COLOR", "#94a3b8")

# --- Sandbox Security ---
SANDBOX_VFS_PREFIX = os.getenv("SANDBOX_VFS_PREFIX", "vfs:/")
SHELL_METABLOCKS = os.getenv("SHELL_METABLOCKS", ";,|,&&,`,$,(,),>,<,&").split(",")
GLOBAL_ENABLED_SHIMS = os.getenv("GLOBAL_ENABLED_SHIMS", "*").split(",")

# --- Timeouts ---
DEFAULT_ADAPTER_TIMEOUT = int(os.getenv("DEFAULT_ADAPTER_TIMEOUT", "30"))
DEFAULT_LLM_TIMEOUT = int(os.getenv("DEFAULT_LLM_TIMEOUT", "10"))
LLM_MAX_TOKENS = int(os.getenv("LLM_MAX_TOKENS", "1024"))

# --- UI & Demo Persistence ---
ENABLE_DEMO = os.getenv("ENABLE_DEMO", "false").lower() == "true"

# --- Security R3 Best Practices ---
# Service API Key for programmatic / CLI access.
# If not set, it will fallback to DASHBOARD_API_KEY for compatibility.
SERVICE_API_KEY = os.getenv("SERVICE_API_KEY", os.getenv("DASHBOARD_API_KEY"))

# Dashboard API Key for sensitive execution.
# REQUIRED for production. If not set, protected routes will return 501.
# See: docs-v1-deprecated-reference/guides/07_SECURITY_AND_AUTHENTICATION.md for setup instructions.
DASHBOARD_API_KEY = os.getenv("DASHBOARD_API_KEY")

# Explicit JWT signing secret for console handoff tokens. Falls back to
# DASHBOARD_API_KEY / SERVICE_API_KEY; a per-process ephemeral secret is used
# only in non-production environments (with a startup warning).
JWT_SECRET = os.getenv("JWT_SECRET")

# --- Console CORS ---
# Explicit allow-list for cross-origin console API access. When unset, the
# console is same-origin only and NO CORS headers are emitted at all.
# Opt in explicitly with a comma-separated list of origins, e.g.:
#   AGENTV_ALLOWED_ORIGINS="https://console.example.com,https://ops.example.com"
ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv("AGENTV_ALLOWED_ORIGINS", "").split(",")
    if origin.strip()
]


# --- OIDC / SSO Configuration ---
OIDC_JWKS_URL = os.getenv("OIDC_JWKS_URL")
OIDC_ISSUER = os.getenv("OIDC_ISSUER")
OIDC_AUDIENCE = os.getenv("OIDC_AUDIENCE")
OIDC_JWKS_CACHE_TTL = int(os.getenv("OIDC_JWKS_CACHE_TTL", "3600"))

# Industrial Feature Toggles (v1.2.4)
DEBUG_MODE = os.getenv("DEBUG", "false").lower() == "true"


def get_routing_strategy() -> str:
    """Authoritative routing resolver (Single Source of Truth)."""
    return os.getenv("EVAL_ROUTING_STRATEGY", "Priority_Standard")


# Throttle between agent turns (seconds) to prevent resource exhaustion
# and satisfy rate-limiting requirements in sensitive industrial sectors.
EVAL_TURN_THROTTLE = float(os.getenv("EVAL_TURN_THROTTLE", "0.0"))

# --- WORM & Retention Configuration (SOC 2 DF-03 / CC6.8) ---
WORM_RETENTION_DAYS = int(os.getenv("WORM_RETENTION_DAYS", "0"))
WORM_LEGAL_HOLD = os.getenv("WORM_LEGAL_HOLD", "false").lower() in ("true", "1", "yes")
WORM_COMPLIANCE_MODE = os.getenv("WORM_COMPLIANCE_MODE", "COMPLIANCE")
REQUIRE_IMMUTABLE_WORM = os.getenv("REQUIRE_IMMUTABLE_WORM", "false").lower() in (
    "true",
    "1",
    "yes",
)
