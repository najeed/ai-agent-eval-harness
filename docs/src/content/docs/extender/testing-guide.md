---
title: Test Architecture & Best Practices
description: Guide for testing the AgentV harness and its extensions.
---

AgentV uses a comprehensive testing strategy to ensure the reliability and correctness of the evaluation core. This guide is for developers extending the harness, writing new adapters/plugins, or contributing to the core.

---

## 🏗️ Test Directory Structure

The repository organizes tests strictly by scope and target module to avoid sprawling:

```text
tests/
├── conftest.py                 # Global test configuration and cleanup hooks
├── acceptance/                 # Industrial end-to-end acceptance testing corpus & release gates
│   ├── schemas/                # JSON Schema for acceptance cases
│   ├── manifests/              # Acceptance test matrices and suites
│   ├── corpus/                 # Industry acceptance scenarios and cases
│   └── support/                # Acceptance runner, oracle, trace/artifact readers, report generator
├── contracts/                  # Public contract stability and SemVer invariants
├── golden/                     # Immutable regression verification corpus
├── unit/                       # Component-level isolated tests
│   ├── core/                   # Sandbox, loader, and engine unit tests
│   └── console/                # API and system route verification
├── integration/                # Multi-component evaluation loop workflows
├── functional/                 # Specific capability and boundary tests
├── security/                   # Jailbreaks, path traversals, and PBAC policies
├── adapters/                   # LLM/framework adapter verification
├── property/                   # Hypothesis property-based fuzzing and invariant testing
└── contracts/                  # Public contract invariants and wiring tests
```

---

## 🧪 Test Categories

### 0. Acceptance Testing Layer & Release Gate (`tests/acceptance/`, `tools/ci/acceptance_gate.py`)
*   **Focus**: End-to-end verification of complete system capabilities against schema-validated acceptance cases, validating CLI invocations, trace generation, evidence ledgers, and security constraints.
*   **Decoupled Architecture**:
    *   `schemas/acceptance_case.schema.json`: Strict JSON Schema defining valid acceptance cases.
    *   `result.py`: Zero-framework contract types (`AcceptanceResult`, `AssertionOutcome`, `AcceptanceReport`).
    *   `manifests/release.yaml`: Definitive suite matrix mapping acceptance IDs (e.g., `AT-COR-001`, `AT-SEC-001`, `AT-EVI-001`, `AT-CLI-001`) to scenario targets.
    *   `support/acceptance_runner.py`: Subprocess execution harness with configurable timeout (`AGENTV_ACCEPTANCE_TIMEOUT`, default 180s) to withstand heavy parallel loads.
*   **Execution Commands**:
    ```bash
    # Run acceptance test suites via pytest:
    pytest -m acceptance -v

    # Run the zero-tolerance CI/CD release gate:
    python tools/ci/acceptance_gate.py --manifest tests/acceptance/manifests/release.yaml --report-dir reports/acceptance/latest --json
    ```

### 1. Contract Tests (`tests/contracts/`)
*   **Focus**: Public contract invariants that must not break without a SemVer MAJOR version bump.
*   **Coverage**:
    *   `test_aes_schema_contract.py`: AES v1.4 scenario schema and required metadata fields.
    *   `test_config_hash_contract.py`: Deterministic SHA3-256 `config_hash` computation and precedence hierarchy.
    *   `test_execution_lifecycle_contract.py`: `ExecutionBackend` 4-method lifecycle (`submit`, `status`, `cancel`, `resume`).
    *   `test_plugin_discovery_contract.py`: `BaseEvalPlugin` 7 lifecycle hooks and `agentv_runtime` namespace stability.
    *   `test_verification_contract.py`: VC v3.0.0 schema, NIST 7-dimension WSM weights, and safety floor enforcement.
*   **Command**: `pytest tests/contracts/ -v`

### 2. Golden Verification Corpus (`tests/golden/`)
*   **Focus**: Immutable regression test suites validating closed defects and zero-regression behavioral baselines.
*   **Command**: `pytest tests/golden/ -v`

### 3. Unit Tests (`tests/unit/`)
*   **Focus**: Isolation of individual components (e.g., metric calculations, signal normalization, taxonomy classification).
*   **Speed**: Fast execution (< 100ms per test).
*   **Isolation**: Do not perform external network calls. Use mocks/fixtures.

### 4. Integration Tests (`tests/integration/`)
*   **Focus**: Multi-component workflows (e.g., full evaluation loops, dynamic provider discovery, database pipelines).
*   **Dependencies**: Rely on mocked HTTP services, temporary files, and local shim environments.

### 5. AST Mutation Testing Sentinel (`tools/ci/run_mutation_tests.py`)
*   **Focus**: Verifies test suite efficacy by mutating abstract syntax trees in core verification modules (`verifier.py`, `tool_sandbox.py`, `signatures.py`, `evidence_graph.py`, etc.).
*   **Threshold**: Enforces a strict **100.00% definitive mutation kill rate** across all evaluated critical runtime modules.
*   **Command**: `python tools/ci/run_mutation_tests.py --full`

For mutation/simulator changes, measure all new and changed production lines and
branches, including new modules and changed UI branches. A passing test count or
repository-wide percentage does not establish changed-code coverage. Record the
baseline, exact selection, source identity and missing lines/arcs. Browser
coverage must map the executed bundle back to changed source, and package changes
must be checked from an installed wheel.

The release wheel fixture builds from a copied source tree with an installed
backend, no package index access, no interactive prompts and quiet backend output.
Its build subprocess does not inherit coverage-startup settings or `PYTHONPATH`;
parent test coverage and installed-wheel ownership checks remain active. The
900-second build limit is unchanged, and pip diagnostics persist in `build.log`
under the fixture's temporary `wheel_build` directory. Extra-dependency download
and resolver checks are separate and can require index access.

Use real bounded SQLite resources for state, authorization, timeout and tampering
checks. Exercise adapter-visible mutations through the actual adapter dispatch;
use mocks for malformed inputs or deliberate provider errors. Check middleware
failure before/after execution, repeated downstream calls, invalid observations,
required-provider failures, target applicability and receipt identity. Default
profile tests must show forbidden operations are denied before side effects.

To qualify the configured critical mutation/fault scopes:

```bash
python tools/ci/run_mutation_tests.py --full --target tool_sandbox.py,tool_faults.py,mutation_evidence.py,mutation_registry.py --workers 3
```

The sentinel serializes invocations with `.mutation_testing.lock`. Keep source and
selected test corpora fixed while it runs. A full-population result covers the
configured target scopes, not every statement in the repository.

#### Optional Windows Dev Drive profile (machine-specific example)

When running test suites across multiple concurrent workers (e.g. `pytest -n auto` or `run_mutation_tests.py`), filesystem filter driver contention (`fltmgr.sys`), OneDrive sync activity, and synchronous antivirus scanning (`MsMpEng.exe`) can introduce latency. Windows 11 **Dev Drive** (ReFS) with Defender Performance Mode accelerates I/O-intensive workloads by converting synchronous antivirus hooks into asynchronous background scans.

##### 1. Zero-Code Workspace Directory Junctions
On a machine with a provisioned `V:` Dev Drive, optional junctions can move ephemeral directories to that drive. These are example paths, not required repository topology:
* `.tmp -> V:\workspaces\ai-agent-eval-harness\tmp`
* `.pytest-tmp -> V:\workspaces\ai-agent-eval-harness\pytest-tmp`
* `.pytest_cache -> V:\workspaces\ai-agent-eval-harness\pytest_cache`
* `.ruff_cache -> V:\workspaces\ai-agent-eval-harness\ruff_cache`
* `.hypothesis -> V:\workspaces\ai-agent-eval-harness\hypothesis`

##### 2. Standard Session Initialization Profile
Use this optional profile only after provisioning its directories on your own machine. A `V:` drive and these environment overrides are not prerequisites. For an ordinary checkout, use your active virtual environment and `python -m pytest tests/unit/`. Keep temporary helper scripts in gitignored `scratch/`.

```powershell
# === AgentV Runtime Virtual Environment & ReFS Dev Drive (V:) Initialization ===
.\.venv\Scripts\Activate.ps1

$env:AGENTV_DISABLE_EXTERNAL_PLUGINS  = "1"
$env:PYTHONPYCACHEPREFIX              = "V:\pycache"
$env:PIP_CACHE_DIR                    = "V:\pip_cache"
$env:TEMP                             = "V:\pytest_temp"
$env:TMP                              = "V:\pytest_temp"
$env:COVERAGE_FILE                    = "V:\coverage\runtime\.coverage"
$env:AGENTV_TEST_MEMORY_FORENSICS_DIR = "V:\workspaces\ai-agent-eval-harness\tmp\memory-forensics"
$env:AGENTV_MUTATION_OUTPUT_DIR       = "V:\temp\mutation_reports"
# Do not inherit a fixed basetemp into hooks or another concurrent pytest process.
$env:PYTEST_ADDOPTS                   = ""
```

##### 3. Workload Execution Commands
Execute standard test suites under the Dev Drive acceleration profile. Generate a fresh `--basetemp` for each invocation: pytest deletes that directory on startup. Reusing one across concurrent runs can delete active trust roots and partially installed virtual environments. The architecture pre-commit hook owns its own temporary directory.

```powershell
# Core Runtime Suite (Unit, Contract, Security & Integration)
$pytestBase = "V:/pytest_temp/runtime-$([guid]::NewGuid().ToString('N'))"
.\.venv\Scripts\pytest.exe tests/ `
    --basetemp=$pytestBase `
    --ignore-glob='dataproc_engine/tests/*' `
    --ignore=tests/functional/test_scenario_compliance.py `
    -n auto `
    --cov=eval_runner `
    --cov-branch `
    --cov-report=term-missing:skip-covered

# DataProc Engine Suite
$env:COVERAGE_FILE  = "V:\coverage\dataproc\.coverage"
$pytestBase = "V:/pytest_temp/dataproc-$([guid]::NewGuid().ToString('N'))"
.\.venv\Scripts\pytest.exe dataproc_engine/tests/ --basetemp=$pytestBase -n auto --cov=dataproc_engine --cov-branch

# Acceptance Suite & Release Gate
$pytestBase = "V:/pytest_temp/acceptance-$([guid]::NewGuid().ToString('N'))"
.\.venv\Scripts\pytest.exe --basetemp=$pytestBase -m acceptance -v
.\.venv\Scripts\python.exe tools/ci/acceptance_gate.py --manifest tests/acceptance/manifests/release.yaml

# AST Mutation Testing Sentinel
.\.venv\Scripts\python.exe tools/ci/run_mutation_tests.py --full --workers 6
```

### 6. Compliance Tests (`test_doctor.py`)
*   **Focus**: Active environment verification, virtual file system verification, and AES schema validity.
*   **Usage**: Triggered by running `agentv doctor`.

---

## 🛠️ Writing Tests: Patterns & Practices

### Arrange-Act-Assert (AAA)
Always structure your tests with clear setup, execution, and verification phases:

```python
def test_metric_calculation():
    # Arrange
    metric = AccuracyMetric(threshold=0.8)
    data = {"result": "pass"}

    # Act
    score = metric.calculate(data)

    # Assert
    assert score >= 0.8
```

### Mocking Guidelines
*   Use **`pytest` fixtures** for shared resources (scenarios, sample agents, configuration objects).
*   Mock external APIs (Anthropic, OpenAI, Grok, etc.) unless performing E2E provider testing.
*   Mock specialized third-party dependencies dynamically to test fallback paths.

---

## 🚀 Advanced Architectural Testing Patterns

To maintain robust and deterministic execution across different operating systems and environments, adhere to these advanced patterns:

### 1. Loop Hygiene (Python 3.12+)
Integration tests that run async event loops can pollute the global loop state. Always explicitly close and reset the `asyncio` event loop policy between test executions to prevent stale forensic collector references and memory leaks:

```python
import asyncio
import pytest


@pytest.fixture(autouse=True)
def clean_event_loop():
    yield
    # Force reset loop policy
    asyncio.set_event_loop_policy(None)
```

### 2. Registry Reset Hardening
Global registries (such as `AgentAdapterRegistry`) must be fully cleared between test contexts to prevent side-effects during monkeypatching:

```python
def test_custom_adapter_discovery(monkeypatch):
    # Ensure clean start state
    AgentAdapterRegistry.reset()
    assert not AgentAdapterRegistry._discovered
    
    # Act / patch registry state...
```

### 3. Windows Forensic Isolation
In Windows environments, pending file handles from loggers, databases, or subprocesses can prevent the deletion of temporary test directories. Force a garbage collection cycle during teardown to physically purge stale file handles:

```python
# conftest.py
import gc
import shutil


@pytest.fixture
def temp_run_dir(tmp_path):
    yield tmp_path
    # Teardown: force collection of file handles before directory deletion
    gc.collect()
    shutil.rmtree(tmp_path, ignore_errors=True)
```

### 4. Deterministic Seeding Protocol
For multi-attempt or stochastic evaluations, implement a deterministic seeding formula:
$$\text{Final Seed} = \text{Base Seed} + \text{Run Index}$$
This reproduces seed inputs. Remote model behavior, scheduling and external state can still differ; seed offsets do not prove independence between trials.

### 5. Metric Context Hydration
When implementing seed-aware metrics, propagate the current run's seed via `session_metadata` so that the `LLM Judge` or stochastic validation components can access it.

---

## 🔒 Security & Sandbox Isolation

### Terminology Synchronization
Avoid using Docker-specific terms unless referencing a Docker-specific backend. Standardize on **"Sandbox"**, **"Jails"**, or **"VFS"** (Virtual File System) to describe tool execution bounds. This keeps documentation aligned with pluggable backend implementations.

### PQC Client Import Mocking
When testing fallback paths for missing third-party dependencies (like `cyclecore-pq` or `rapidfuzz`), standard module deletion via `sys.modules.pop` is insufficient if the dependency was globally imported. Mock `builtins.__import__` to simulate import errors cleanly:

```python
import builtins
from unittest.mock import patch


def test_fallback_when_dependency_missing():
    orig_import = builtins.__import__

    def mock_import(name, *args, **kwargs):
        if name == "cyclecore_pq" or name.startswith("cyclecore_pq."):
            raise ImportError("Dependency not installed")
        return orig_import(name, *args, **kwargs)

    with patch("builtins.__import__", side_effect=mock_import):
        # Trigger code path relying on cyclecore-pq fallback
        ...
```

---

## 🧹 Linter & Testing Constraints (Ruff/B017/F401)

To pass automated quality gates, all test files must strictly comply with the following:

### 1. Explicit Exception Scoping (Ruff B017)
Never assert generic exceptions. Always target specific exceptions to prevent swallowing unexpected bugs:

```python
# ❌ INCOMPLIANT
with pytest.raises(Exception):
    parse_pem_key(corrupt_data)

#  COMPLIANT
with pytest.raises(ValueError):
    parse_pem_key(corrupt_data)
```

### 2. Unused Import Pruning (Ruff F401)
When refactoring or deleting tests, prune any associated imports (e.g. `MagicMock`, `patch`, `mock_open`) that are no longer used in the rest of the file.

### 3. Unique Test Registry Namespaces
Pytest registry warnings can arise if test names overlap across different modules. Ensure all test function names are distinct by including module-specific or behavioral suffixes (e.g., `test_correlator_file_discovery_load_exception` vs `test_finance_edgar_fetch_failure`).
