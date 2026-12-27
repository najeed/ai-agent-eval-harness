"""
Test suite for JSON schema validation of scenario files.
Refactored for true pytest-xdist parallelization across 5,000+ scenarios,
strict exception hygiene (Ruff B017 compliance), multi-version schema dispatch,
and disk inventory sentinel assertions.
"""

import json
import os
from pathlib import Path

import pytest
from jsonschema import ValidationError, validate
from referencing import Registry, Resource

pytestmark = pytest.mark.trust_root("empty")

BASE_DIR = Path(__file__).parent.parent.parent
SCHEMA_1_4_PATH = BASE_DIR / "spec" / "aes" / "aes.schema.json"
SCENARIOS_ROOT = BASE_DIR / "industries"


def _get_scenario_relative_paths() -> list[str]:
    """Discovers all scenario relative paths under industries/ for pytest parametrization."""
    paths = []
    if not SCENARIOS_ROOT.exists():
        return paths

    for root, _, files in os.walk(SCENARIOS_ROOT):
        # Skip archive directories, temporary artifacts, and test staging directories
        if ".archived" in root or "stage_test" in root or ".tmp" in root:
            continue
        for file in files:
            if (
                file.endswith(".json")
                and file != "pack_manifest.json"
                and not file.startswith("mock_")
            ):
                abs_path = Path(root) / file
                rel_path = str(abs_path.relative_to(BASE_DIR)).replace("\\", "/")
                paths.append(rel_path)
    return sorted(paths)


ALL_SCENARIO_PATHS = _get_scenario_relative_paths()


@pytest.fixture(scope="module")
def schema_registry_and_specs():
    """
    Module-scoped fixture loading schema specifications and definition registries
    for multi-version schema dispatch.
    """
    with open(SCHEMA_1_4_PATH, encoding="utf-8") as f:
        schema_1_4 = json.load(f)

    defs_dir = SCHEMA_1_4_PATH.parent / "definitions"
    registry = Registry()
    if defs_dir.exists():
        for fpath in defs_dir.glob("*.json"):
            with open(fpath, encoding="utf-8") as f_def:
                def_schema = json.load(f_def)
                registry = registry.with_resource(
                    uri=f"definitions/{fpath.name}",
                    resource=Resource.from_contents(def_schema),
                )

    # Multi-version schema dispatch mapping (AES version -> Schema object)
    schemas = {
        1.4: schema_1_4,
        "1.4": schema_1_4,
    }
    return schemas, registry


def test_scenario_inventory_matches_disk():
    """
    Sentinel Test: Verifies scenario corpus count matches disk expectation (>5,000 files).
    Ensures xdist worker distribution operates on a complete, un-truncated scenario corpus.
    """
    total_count = len(ALL_SCENARIO_PATHS)
    assert total_count > 5000, (
        f"Corpus inventory failure: Expected >5000 scenarios on disk under industries/, "
        f"but discovered only {total_count}!"
    )


@pytest.mark.parametrize("rel_path", ALL_SCENARIO_PATHS)
def test_scenario_compliance(rel_path: str, schema_registry_and_specs):
    """
    Parametrized Test: Validates an individual scenario JSON file against its AES schema version.
    Distributed across workers by pytest-xdist for full parallelization.
    Strict Exception Hygiene: Catches only json.JSONDecodeError and ValidationError.
    Unexpected validator/code defects crash loudly without silent suppression.
    """
    schemas, registry = schema_registry_and_specs
    abs_path = BASE_DIR / rel_path

    assert abs_path.exists(), f"Scenario file not found on disk: {rel_path}"
    content = abs_path.read_text(encoding="utf-8").strip()
    assert content, f"Scenario file is empty: {rel_path}"

    # 1. JSON Parsing (Explicit Exception Hygiene)
    try:
        scenario = json.loads(content)
    except json.JSONDecodeError as exc:
        pytest.fail(f"Scenario JSONDecodeError in {rel_path}: {exc}")

    assert isinstance(scenario, dict), f"Scenario root in {rel_path} is not a JSON object"

    # 2. Multi-Version Schema Dispatch
    aes_version = scenario.get("aes_version", 1.4)
    target_schema = schemas.get(aes_version, schemas[1.4])

    # 3. Schema Validation (Explicit Exception Hygiene)
    try:
        validate(instance=scenario, schema=target_schema, registry=registry)
    except ValidationError as exc:
        pytest.fail(f"Scenario ValidationError in {rel_path} (AES v{aes_version}): {exc.message}")


def test_golden_runtime_scenario_compliance(schema_registry_and_specs):
    """
    Validates that scenarios/golden/golden_runtime_1_4.json is strictly schema-compliant
    with the AES v1.4.0 root schema and its reference definitions.
    """
    schemas, registry = schema_registry_and_specs
    golden_path = BASE_DIR / "scenarios" / "golden" / "golden_runtime_1_4.json"
    assert golden_path.exists(), f"Golden scenario not found: {golden_path}"

    content = golden_path.read_text(encoding="utf-8").strip()
    scenario = json.loads(content)
    validate(instance=scenario, schema=schemas[1.4], registry=registry)


def test_schema_rejects_root_level_policies(schema_registry_and_specs):
    """Negative Test: Placing 'policies' at the root level must fail schema validation."""
    schemas, registry = schema_registry_and_specs
    golden_path = BASE_DIR / "scenarios" / "golden" / "golden_runtime_1_4.json"
    scenario = json.loads(golden_path.read_text(encoding="utf-8"))

    # Intentionally corrupt scenario by moving policies to root
    scenario["policies"] = scenario["metadata"].pop("policies", {})

    with pytest.raises(ValidationError) as exc_info:
        validate(instance=scenario, schema=schemas[1.4], registry=registry)
    assert "additionalProperties" in str(exc_info.value.message) or "policies" in str(
        exc_info.value.message
    )


def test_schema_rejects_root_level_agent_topology(schema_registry_and_specs):
    """Negative Test: Placing 'agent_topology' at the root level must fail schema validation."""
    schemas, registry = schema_registry_and_specs
    golden_path = BASE_DIR / "scenarios" / "golden" / "golden_runtime_1_4.json"
    scenario = json.loads(golden_path.read_text(encoding="utf-8"))

    # Intentionally corrupt scenario by moving agent_topology to root
    scenario["agent_topology"] = scenario["metadata"].pop("agent_topology", {})

    with pytest.raises(ValidationError) as exc_info:
        validate(instance=scenario, schema=schemas[1.4], registry=registry)
    assert "additionalProperties" in str(exc_info.value.message) or "agent_topology" in str(
        exc_info.value.message
    )


def test_schema_rejects_arbitrary_undeclared_root_keys(schema_registry_and_specs):
    """Negative Test: Undeclared arbitrary root keys must fail schema validation."""
    schemas, registry = schema_registry_and_specs
    golden_path = BASE_DIR / "scenarios" / "golden" / "golden_runtime_1_4.json"
    scenario = json.loads(golden_path.read_text(encoding="utf-8"))

    scenario["unrecognized_bogus_key"] = {"data": 123}

    with pytest.raises(ValidationError):
        validate(instance=scenario, schema=schemas[1.4], registry=registry)


def test_schema_rejects_missing_required_blocks(schema_registry_and_specs):
    """Negative Test: Omitting required top-level blocks must fail schema validation."""
    schemas, registry = schema_registry_and_specs
    golden_path = BASE_DIR / "scenarios" / "golden" / "golden_runtime_1_4.json"

    for req_field in ["metadata", "workflow", "evaluation", "aes_version"]:
        scenario = json.loads(golden_path.read_text(encoding="utf-8"))
        del scenario[req_field]
        with pytest.raises(ValidationError):
            validate(instance=scenario, schema=schemas[1.4], registry=registry)


def test_scenarios_directory_compliance():
    """Verify every scenario file under scenarios/ passes AES 1.4 schema and structure checks."""
    from eval_runner import loader

    scenarios_dir = BASE_DIR / "scenarios"
    checked = 0
    for ext in ("*.json", "*.yaml", "*.yml"):
        for path in sorted(scenarios_dir.rglob(ext)):
            rel = str(path.relative_to(BASE_DIR)).replace("\\", "/")
            if path.name == "index.json" or ".archived" in rel or ".tmp" in rel:
                continue
            items = loader.load_dataset(str(path))
            assert items, f"Empty scenario dataset: {rel}"
            for item in items:
                ok, errors = loader.validate_scenario_structure(
                    item, enforce_schema=True, profile="full"
                )
                assert ok, f"{rel} failed AES 1.4 validation: {errors}"
            checked += 1
    assert checked > 0
