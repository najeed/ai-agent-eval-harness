"""
loader.py

This module provides utilities for loading scenario and dataset files for the AgentV.
It supports loading scenario JSON files with schema validation, and dataset loading for CSV/JSONL.
"""

from __future__ import annotations

import csv
import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from jsonschema import ValidationError

from . import config
from .trace_utils import load_events
from .utils import normalize_uri

# --- UNIVERSAL IMMUTABLE REGISTRY (Industrial Purity v1.4.0) ---
_REGISTRY_CACHE = None
_SCENARIO_SCHEMA = None
_LAST_PROJECT_ROOT = None
_SCENARIO_VALIDATOR = None


def get_internal_spec_root() -> Path:
    """authoritatve spec root relative to the source code baseline."""
    return Path(__file__).parent.parent / "spec"


def get_spec_root() -> Path:
    """Dynamically resolves the specification root based on the PROJECT_ROOT."""
    return config.PROJECT_ROOT / "spec"


def reset_universal_registry():
    """Industrial helper for test environments to clear cached registry state."""
    global _REGISTRY_CACHE, _SCENARIO_SCHEMA, _LAST_PROJECT_ROOT, _SCENARIO_VALIDATOR
    _REGISTRY_CACHE = None
    _SCENARIO_SCHEMA = None
    _LAST_PROJECT_ROOT = None
    _SCENARIO_VALIDATOR = None


def get_universal_registry():
    """
    Core industrial-grade registry for all forensic specifications.
    Pre-compiles internal baseline and project-specific overlays into an immutable collection.
    Complies with Guardrails v3.4 Section 1.6 (Environment Portability).
    """
    global _REGISTRY_CACHE, _LAST_PROJECT_ROOT

    # Industrial Multi-Tenancy Protection: Reset cache if project root changes
    current_root = config.PROJECT_ROOT.resolve()
    if _LAST_PROJECT_ROOT is not None and _LAST_PROJECT_ROOT != current_root:
        reset_universal_registry()

    if _REGISTRY_CACHE is not None:
        return _REGISTRY_CACHE

    from referencing import Registry, Resource
    from referencing.jsonschema import DRAFT7

    registry = Registry()

    # 1. Authoritative Internal Baseline (Code-Relative)
    internal_root = get_internal_spec_root()
    # 2. Dynamic Project Overlay (Environment-Relative)
    project_root = get_spec_root()

    roots_to_crawl = [internal_root]
    if project_root.exists() and project_root.resolve() != internal_root.resolve():
        roots_to_crawl.append(project_root)

    for root in roots_to_crawl:
        # Recursively index every JSON file (Root Schemas and Definitions) in the spec/ directory
        for json_path in root.glob("**/*.json"):
            try:
                with open(json_path, encoding="utf-8") as f:
                    json_data = json.load(f)

                # A. Physical URI (Legacy/Isolation support)
                file_uri = normalize_uri(json_path)

                # B. Logical URI (Guardrails v3.4 Section 1.6 - Identity Portability)
                rel_path = json_path.relative_to(root)
                logical_uri = f"https://agentvos.ai/spec/{rel_path.as_posix()}"

                # Anchor Logic: Authoritative Identity (Guardrails v3.4 Section 1.6)
                # We prioritize the Logical URI identity for absolute portability.
                if "$id" not in json_data:
                    json_data["$id"] = logical_uri

                # Ensure every resource has a specification (default to DRAFT7 for fragments)
                if "$schema" in json_data:
                    resource = Resource.from_contents(json_data)
                else:
                    resource = Resource.from_contents(json_data, default_specification=DRAFT7)

                # Double-Registration for total environment portability
                registry = registry.with_resource(file_uri, resource)
                registry = registry.with_resource(logical_uri, resource)

                # C. Finalize Anchor
                _LAST_PROJECT_ROOT = current_root

                # Optimization: Specifically index the parent for relative sibling resolution
                if json_path.name.endswith(".schema.json"):
                    base_uri = normalize_uri(json_path.parent) + "/"
                    registry = registry.with_resource(base_uri, resource)
            except Exception as e:
                # Critical Boot-Time Failure: Spec integrity is mandatory
                import sys

                sys.stderr.write(
                    f"   [Loader] CRITICAL: Failed to index resource {json_path}: {e}\n"
                )
                raise RuntimeError(
                    f"❌ [Loader] Specification Registry Corruption: {json_path} - {e}"
                ) from e

    _REGISTRY_CACHE = registry
    return _REGISTRY_CACHE


def _get_schema() -> dict:
    """Lazy-loads and caches the scenario JSON schema. Forensic: Logical resolution."""
    global _SCENARIO_SCHEMA
    if _SCENARIO_SCHEMA is None:
        # Prefer the internal baseline for platform logic
        schema_path = get_internal_spec_root() / "aes" / "aes.schema.json"
        with open(schema_path, encoding="utf-8") as f:
            _SCENARIO_SCHEMA = json.load(f)
    return _SCENARIO_SCHEMA


def get_scenario_validator():
    """Returns the cached authoritative Draft-07 validator for AES scenario specs."""
    global _SCENARIO_VALIDATOR
    if _SCENARIO_VALIDATOR is None:
        from jsonschema.validators import validator_for

        registry = get_universal_registry()
        schema = _get_schema()
        if "$id" not in schema:
            schema["$id"] = "https://agentvos.ai/spec/aes/aes.schema.json"

        resolver = registry.resolver(base_uri="https://agentvos.ai/spec/aes/aes.schema.json")
        _SCENARIO_VALIDATOR = validator_for(schema)(schema, _resolver=resolver)
    return _SCENARIO_VALIDATOR


def validate_scenario_schema(scenario_data: dict[str, Any]) -> list[str]:
    """
    Validates scenario_data against the authoritative AES Draft-07 schema
    (spec/aes/aes.schema.json). Returns a list of validation error message
    strings (empty list if valid). Complies with AES Forensic Integrity standards.
    """
    if not isinstance(scenario_data, dict):
        return ["Scenario root must be a JSON object"]

    # Create a shallow copy for validation so internal sanitization/popping
    # (e.g. hoisting legacy root name/title/id or ignoring ephemeral path)
    # does not mutate caller's dictionary.
    data_to_validate = dict(scenario_data)

    # Ephemeral runtime fields injected post-load are ignored during schema checking
    data_to_validate.pop("path", None)

    # AES 1.4 Root Schema Sanitization: hoist legacy root name/title/id into metadata
    if isinstance(data_to_validate.get("metadata"), dict):
        meta = dict(data_to_validate["metadata"])
        data_to_validate["metadata"] = meta
        for key in ("name", "title", "id"):
            if key in data_to_validate:
                val = data_to_validate.pop(key)
                if val and not meta.get(key):
                    meta[key] = str(val)

    validator = get_scenario_validator()
    return [err.message for err in validator.iter_errors(data_to_validate)]


VALID_VALIDATION_PROFILES = ("full", "aes_schema")


def validate_scenario_structure(
    raw_data: dict[str, Any], enforce_schema: bool = False, *, profile: str = "full"
) -> tuple[bool, list[str]]:
    """
    Canonical AES 1.4 schema and semantic invariant validator shared by CLI and Console API.
    Validates metadata, workflow node uniqueness, DAG acyclicity,
    edge types/priorities, evaluation invariants, and optional/forced JSON Schema Draft-07.
    """
    if profile not in VALID_VALIDATION_PROFILES:
        raise ValueError(
            f"Unsupported validation profile '{profile}'. "
            f"Expected one of: {', '.join(VALID_VALIDATION_PROFILES)}"
        )
    errors: list[str] = []
    if not isinstance(raw_data, dict):
        return False, ["Scenario root must be a JSON object"]

    if profile == "aes_schema":
        errors = validate_scenario_schema(raw_data)
        return not errors, errors

    meta = raw_data.get("metadata") or {}
    workflow = raw_data.get("workflow") or {}
    if not isinstance(meta, dict) or not isinstance(workflow, dict):
        return False, ["Scenario metadata and workflow must be objects"]
    scen_id = meta.get("id") or raw_data.get("id")
    if not isinstance(scen_id, str) or not scen_id:
        errors.append("Missing required string field 'metadata.id'")

    nodes = workflow.get("nodes") or raw_data.get("nodes") or []
    if not isinstance(nodes, list) or not nodes:
        errors.append("Workflow must contain at least one task node in 'workflow.nodes'")
    elif nodes:
        seen_node_ids: set[str] = set()
        for idx, node in enumerate(nodes):
            if not isinstance(node, dict):
                errors.append(f"Node at index {idx} must be an object")
                continue
            nid = node.get("id")
            if not nid or not isinstance(nid, str):
                errors.append(f"Node at index {idx} missing required string 'id'")
            elif nid in seen_node_ids:
                errors.append(f"Duplicate node id '{nid}' in workflow")
            else:
                seen_node_ids.add(nid)

            task_desc = (
                node.get("task_description")
                or node.get("prompt")
                or node.get("description")
                or node.get("task")
            )
            if not task_desc:
                errors.append(f"Node '{nid or idx}' missing 'task_description' or prompt")

            tools = node.get("required_tools") or []
            if not isinstance(tools, list):
                errors.append(f"Node '{nid or idx}' required_tools must be a list")

        edges = workflow.get("edges") or raw_data.get("edges") or []
        if isinstance(edges, list):
            adj: dict[str, list[str]] = {nid: [] for nid in seen_node_ids}
            valid_types = {
                "sequential",
                "condition",
                "conditional",
                "default",
                "error",
                "timeout",
                "retry",
                "compensation",
                "parallel",
                "join",
            }
            for e_idx, edge in enumerate(edges):
                if not isinstance(edge, dict):
                    errors.append(f"Edge at index {e_idx} must be an object")
                    continue
                src = edge.get("source") or edge.get("from")
                tgt = edge.get("target") or edge.get("to")
                if not isinstance(src, str) or src not in seen_node_ids:
                    errors.append(f"Edge {e_idx} references unknown source node '{src}'")
                if not isinstance(tgt, str) or tgt not in seen_node_ids:
                    errors.append(f"Edge {e_idx} references unknown target node '{tgt}'")

                edge_type = (
                    edge.get("type") if edge.get("type") is not None else edge.get("edge_type")
                )
                if edge_type is not None and str(edge_type).lower() not in valid_types:
                    errors.append(
                        f"Edge {e_idx} has unknown type '{edge_type}' "
                        f"(valid: {', '.join(sorted(valid_types))})"
                    )

                if "priority" in edge and edge["priority"] is not None:
                    p = edge["priority"]
                    is_numeric = False
                    if isinstance(p, (int, float)) and not isinstance(p, bool):
                        is_numeric = True
                    elif isinstance(p, str):
                        try:
                            float(p)
                            is_numeric = True
                        except ValueError:
                            is_numeric = False
                    if not is_numeric:
                        errors.append(f"Edge {e_idx} has non-numeric priority '{p}'")

                if isinstance(src, str) and src in adj and isinstance(tgt, str) and tgt:
                    adj[src].append(tgt)

            visited: dict[str, int] = {}

            def has_cycle(curr: str) -> bool:
                visited[curr] = 0
                for nxt in adj.get(curr, []):
                    if nxt in visited:
                        if visited[nxt] == 0:
                            return True
                    elif has_cycle(nxt):
                        return True
                visited[curr] = 1
                return False

            for n in seen_node_ids:
                if n not in visited and has_cycle(n):
                    errors.append("Workflow topology contains a cycle; must be a valid DAG")
                    break

    eval_block = raw_data.get("evaluation") or {}
    if eval_block and isinstance(eval_block, dict):
        assertions = eval_block.get("assertions") or []
        if not isinstance(assertions, list):
            errors.append("'evaluation.assertions' must be a list if defined")

    if enforce_schema or "aes_version" in raw_data or "$schema" in raw_data:
        errors.extend(validate_scenario_schema(raw_data))

    return len(errors) == 0, errors


class LoaderRegistry:
    """Registry for data loaders."""

    _loaders: dict[str, Callable] = {}

    @classmethod
    def register(cls, extension: str):
        """Decorator to register a loader for a specific file extension."""

        def decorator(func: Callable):
            cls._loaders[extension.lower()] = func
            return func

        return decorator

    @classmethod
    def get(cls, extension: str) -> Callable | None:
        """Retrieves a loader for a specific extension."""
        return cls._loaders.get(extension.lower())


@LoaderRegistry.register(".csv")
def load_csv(file_path: Path) -> list[dict]:
    dataset = []
    with open(file_path, encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            dataset.append(row)
    return dataset


@LoaderRegistry.register(".jsonl")
def load_jsonl(file_path: Path) -> list[dict]:
    try:
        return load_events(file_path)
    except Exception as e:
        logging.getLogger(__name__).debug("Failure in load_jsonl", exc_info=True)
        print(f"   [Loader] Error: Failed to load JSONL/JSON: {e}")
        return []


@LoaderRegistry.register(".yaml")
@LoaderRegistry.register(".yml")
@LoaderRegistry.register(".json")
def load_single_scenario(file_path: Path) -> list[dict]:
    """Loads and validates one JSON or YAML scenario."""
    return [load_scenario(str(file_path))]


def _normalize_identity(scenario_data: dict, file_path: Path) -> dict:
    """
    Authoritative Identifier Resolution (AES v1.4.0 Compliance).
    Unifies identity across metadata blocks, legacy keys, and physical storage.
    """
    metadata = scenario_data.get("metadata", {})

    # 1. Authoritative Resolution (AES v1.4.0 Compliance)
    # The schema check ensures metadata.id exists.
    # Standardize the URI for validation
    identifier = metadata.get("id")

    # 2. Top-level Engine ID (Required for evaluation context and reporting)
    scenario_data["id"] = identifier

    # 3. Synchronize Metadata for downstream plugin compatibility
    if "id" not in metadata:
        metadata["id"] = identifier
    scenario_data["metadata"] = metadata

    # 4. Pure Architecture: No legacy fallbacks or debt.

    return scenario_data


def load_scenario(
    path: str | Path,
) -> dict[str, Any] | list[dict[str, Any]]:
    """
    Loads scenarios from a JSON/YAML file or a Benchmark URI (e.g., gaia://2023).
    """
    path_str = str(path)

    # 1. Handle Benchmark URIs
    if "://" in path_str:
        scheme, uri = path_str.split("://", 1)
        from .benchmarks import BENCHMARK_REGISTRY

        if scheme in BENCHMARK_REGISTRY:
            benchmark_class = BENCHMARK_REGISTRY[scheme]
            return benchmark_class.load(uri)
        else:
            print(f"      [Loader] Warning: Unknown benchmark scheme '{scheme}'")
            return []

    # 2. Direct File Path Resolution (Fast Path)
    file_path = Path(path)
    if not file_path.is_file():
        # Scenario IDs need discovery; explicit files must not scan the catalog.
        from .catalog import ScenarioCatalog

        catalog = ScenarioCatalog.get_instance()
        abs_path = catalog.get_absolute_path(path_str)
        file_path = abs_path if abs_path else file_path

    if not file_path.exists():
        msg = (
            f"Scenario not found: '{path}'.\n"
            f"   - If this is a Scenario ID, ensure the catalog is indexed (run 'agentv list').\n"
            "   - If this is a file, verify the project-relative path "
            "(e.g., 'industries/fin/...')."
        )
        raise FileNotFoundError(msg)

    return load_scenario_file(file_path, source=path_str)


def load_scenario_file(path: str | Path, *, source: str | None = None) -> dict[str, Any]:
    """Load an explicit file without resolving a catalog identifier or benchmark URI."""
    file_path = Path(path)
    with open(file_path, encoding="utf-8-sig") as f:
        try:
            if file_path.suffix.lower() in {".yaml", ".yml"}:
                import yaml

                try:
                    scenario_data = yaml.safe_load(f)
                except yaml.YAMLError as exc:
                    raise ValueError(f"Invalid scenario YAML: {exc}") from exc
            else:
                scenario_data = json.loads(f.read())
        except json.JSONDecodeError as e:
            raise json.JSONDecodeError(  # noqa: B904
                f"Error decoding JSON from {file_path}: {e.msg}", e.doc, e.pos
            )

    if not isinstance(scenario_data, dict):
        raise ValueError(f"Scenario must be an object: {file_path}")

    # 3. Resolve Relative Dataset Paths (Path Decoupling)
    if "dataset" in scenario_data and isinstance(scenario_data["dataset"], dict):
        ds_path = scenario_data["dataset"].get("path")
        if ds_path and (ds_path.startswith("./") or ds_path.startswith("../")):
            # Resolve relative to the scenario file's directory
            absolute_ds_path = (file_path.parent / ds_path).resolve()
            scenario_data["dataset"]["path"] = str(absolute_ds_path)
            print(f"      [Loader] Resolved relative dataset path: {ds_path} -> {absolute_ds_path}")

    # Standard Workflow Check
    if "workflow" not in scenario_data:
        raise ValueError("Scenario missing required 'workflow' block (Unified Standard).")

    # Ensure 'workflow' is a dictionary
    if not isinstance(scenario_data["workflow"], dict):
        raise ValueError("Invalid 'workflow' block structure (must be a dictionary).")

    # --- V1.4+ COMPLIANCE ENFORCEMENT ---
    aes_version = scenario_data.get("aes_version")
    ver_str = str(aes_version)
    if (
        aes_version not in (1.4, 2.0)
        and not ver_str.startswith("1.4")
        and not ver_str.startswith("v1.4")
        and not ver_str.startswith("2.0")
    ):
        invalid_ver = aes_version or "missing"
        raise ValueError(
            f"Unsupported AES version: {invalid_ver}. "
            "This harness requires AES v1.4+ for Forensic Integrity compliance."
        )

    # AES 1.4 Root Schema Sanitization: hoist legacy/mutator root name/title/id into metadata
    if isinstance(scenario_data, dict) and isinstance(scenario_data.get("metadata"), dict):
        meta = scenario_data["metadata"]
        if "name" in scenario_data:
            val = scenario_data.pop("name")
            if val and not meta.get("name"):
                meta["name"] = str(val)
        if "title" in scenario_data:
            val = scenario_data.pop("title")
            if val and not meta.get("name"):
                meta["name"] = str(val)
        if "id" in scenario_data:
            val = scenario_data.pop("id")
            if val and not meta.get("id"):
                meta["id"] = str(val)

    # Handle validation with the Universal Immutable Registry (No-Debt Standard)
    try:
        from jsonschema import ValidationError

        validator = get_scenario_validator()
        validator.validate(instance=scenario_data)

    except ValidationError as e:
        print(f"   [Loader] Validation Error in {file_path}: {e.message}")
        raise

    # Inject path for traceability in repro scripts/reports
    scenario_data["path"] = source if source is not None else str(file_path)

    # --- FORENSIC IDENTITY HARDENING ---
    scenario_data = _normalize_identity(scenario_data, file_path)

    return scenario_data


def load_dataset(file_path: str | Path, format_type: str | None = None) -> list[dict]:
    """Loads a dataset file or scenario(s) using the registered loaders."""
    # Handle Benchmark URIs before Path normalization
    if isinstance(file_path, str) and "://" in file_path:
        scenarios = load_scenario(file_path)
        return scenarios if isinstance(scenarios, list) else [scenarios]

    # 1. Alias Resolution (AgentV v1.6.0)
    # Check if 'file_path' is an ID before path-ifying it
    if isinstance(file_path, str):
        from .catalog import ScenarioCatalog

        catalog = ScenarioCatalog.get_instance()
        abs_p = catalog.get_absolute_path(file_path)
        if abs_p:
            path_obj = abs_p
        else:
            path_obj = Path(file_path)
    else:
        path_obj = file_path

    if not path_obj.exists():
        msg = (
            f"Dataset or Path not found: '{file_path}'.\n"
            f"   - If this is a Scenario ID, ensure the catalog is indexed (run 'agentv list').\n"
            f"   - If this is a file, verify the project-relative path."
        )
        raise FileNotFoundError(msg)

    # Handle Directory
    if path_obj.is_dir():
        all_scenarios = []
        for p in sorted(path_obj.rglob("*")):
            if not p.is_file() or p.suffix.lower() not in {".json", ".yaml", ".yml"}:
                continue
            try:
                all_scenarios.extend(load_single_scenario(p))
            except ValidationError as e:
                print(f"      [Loader] Validation Error in {p}: {e.message}")
                continue
            except Exception as e:
                logging.getLogger(__name__).debug("Failure in load_dataset", exc_info=True)
                print(f"      [Loader] unexpected Error in {p}: {e}")
                continue
        return all_scenarios

    # Handle Single File
    extension = format_type if format_type else path_obj.suffix
    if extension and not extension.startswith("."):
        extension = f".{extension}"

    if not extension:
        print(f"   [Loader] Warning: Could not determine format for {path_obj}")
        return []

    loader_func = LoaderRegistry.get(extension)
    if loader_func is not None:
        return loader_func(path_obj)

    print(f"   [Loader] Warning: Unsupported format {extension} for {path_obj}")
    return []
