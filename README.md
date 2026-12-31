<!-- README.md (root of the project) -->

# 🛡️ AgentV, The Verification OS for Enterprise AI Agents

[![CI](https://github.com/najeed/ai-agent-eval-harness/actions/workflows/ci.yml/badge.svg)](https://github.com/najeed/ai-agent-eval-harness/actions)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Works with AgentV](https://raw.githubusercontent.com/najeed/ai-agent-eval-harness/main/docs/public/assets/badges/works-with-agentv.svg)](https://github.com/najeed/ai-agent-eval-harness)


## The Reliability Gap: Why AgentV Exists

**88% of enterprise AI agents fail to reach production.** Not because the model is wrong. Because no one verified that the agent actually did the right thing.

AgentV sits inside the execution loop and verifies state parity, policy adherence, and business outcomes before your agent earns the right to act. Cryptographically signed traces (Ed25519), deterministic policy verification, CI/CD hard gating, NIST AI-100-1 aligned, and built for regulated industries.

*[5,000+ OOTB scenarios] • [50+ verticals] • [Apache 2.0] • [AgentV Control Plane (Enterprise Edition) available]*

## Architecture Overview

```mermaid
graph TD
    classDef agent fill:#f9f9f9,stroke:#333,stroke-width:2px;
    classDef os fill:#1B3B5F,stroke:#fff,stroke-width:2px,color:#fff;
    classDef pass fill:#00d26a,stroke:#333,stroke-width:2px,color:#000;
    classDef fail fill:#ff4b4b,stroke:#333,stroke-width:2px,color:#fff;

    Agent["🤖 Autonomous Agent"]:::agent
    
    subgraph "AgentV Verification OS"
        Sim["🌍 World Shims (Isolated State)"]:::os
        Tel["🧬 Behavioral DNA (Telemetry)"]:::os
        Vault["🔒 Ed25519 Trace Vault"]:::os
        Judge["⚖️ Industrial Policy Judges"]:::os
    end
    
    Pass["🟢 Verified (Cleared for Prod)"]:::pass
    Fail["🔴 Hard Gated (Violation)"]:::fail

    Agent -- "Proposes Action/Tool" --> Sim
    Sim -- "Intercepts State Delta" --> Tel
    Tel -- "Hashes Trace Evidence" --> Vault
    Tel -- "Evaluates Adherence" --> Judge
    Judge -- "100% Policy Parity" --> Pass
    Judge -- "Anomalous Behavior" --> Fail
```


| Attribute | Specification |
| :--- | :--- |
| **License** | Apache License 2.0 |
| **Status** | 🟢 RC1 (NIST AI-100-1 Alignment) |
| **Version** | v2.0.0 (Production Release) |
| **Trust Model** | [Behavioral DNA & VC v3.0.0](docs/src/content/docs/spec/trust_v3.md) |
| **Architecture** | [3-Pillar Enterprise Verification OS](docs/src/content/docs/builder/architecture.md) |
| **Quick Links** | [Quickstart](#getting-started) • [AES v1.4 Spec](docs/src/content/docs/spec/aes_schema.md) • [Security](#security-and-governance-audit-ready) • [Editions](#licensing-and-editions) |


### The DNA of Agentic Reliability
- 🌍 **Environmental DNA**: Immutable snapshots of the execution environment—registry state, tool versions, and resource availability to ensure deterministic state parity.
- 🧬 **Behavioral DNA**: High-granularity telemetry (Phase → Action → Step) mapping the agent's decision-making process for precise policy adjudication and drift analysis.
- 🛡️ **Forensic DNA**: Cryptographic anchoring of the entire execution trace using Ed25519 signatures, SHA3-256 digests, and single-file `.agentv-package.json` Verification Packages.

## Table of Contents
- [What's New in the v2.0.0 Release](#whats-new-in-the-v200-release)
- [Mission](#mission)
- [Getting Started](#getting-started)
    - [Prerequisites](#prerequisites)
    - [Quickstart](#getting-started)
    - [Manual Evaluation](#manual-evaluation-running-the-sample-agent)
- [At a Glance](#at-a-glance)
- [Integrated Visual Suite (Native GUI)](#integrated-visual-suite-native-gui)
- [Security and Governance](#security-and-governance-audit-ready)
- [Troubleshooting](#troubleshooting)
- [How to Contribute](#how-to-contribute)
- [Licensing and Editions](#licensing-and-editions)

## TL;DR: Impact in 60s
Get from zero to evaluated in seconds:
```bash
pip install agentv-runtime
agentv quickstart
```
*   **Result**: Launches mock agent, executes a telecom scenario, and builds a report.
*   **Next Step**: `agentv console` for the visual dashboard.


## Mission

Autonomous software must be provably trustworthy before it earns the right to act. AgentV is the open infrastructure that provides the evidence, not just whether your agent said the right thing, but whether it did the right thing, changed the right state, and followed the right policy.

## 🎓 Master the Art of Industrial Verification

Follow Aethelgard's disputed-transaction workflow from a first verified credit to mutation testing, durable approvals and signed release evidence. The four-phase curriculum executes real Runtime commands against fictional business data.

| Phase | Accomplishment | Guide |
| --- | --- | --- |
| 1 | Execute a credit, inspect business state and verify evidence | [My first verified agent](walkthroughs/01-first-verified-agent/README.md) |
| 2 | Detect wrong-account credits, mutate scenarios and exercise tool restrictions | [Break before deployment](walkthroughs/02-break-before-deployment/README.md) |
| 3 | Observe bounded workflows, coordinated agents and durable approvals | [Complex business workflows](walkthroughs/03-complex-business-workflows/README.md) |
| 4 | Certify evidence, reject tampering and enforce a release gate | [Certify and release](walkthroughs/04-certify-and-release/README.md) |

Start with the [walkthrough installation and syllabus](walkthroughs/README.md). [Specialist tracks](walkthroughs/specialist-tracks/README.md) cover optional integrations and calibration. Local PQC uses credential-free `cryptography`; CycleCore is an optional third-party provider.

## Getting Started

Select Runtime capabilities with the `datasets` or `embeddings` extra; `nlp`
remains their union. Dataset-only installations do not request the embedding
stack. The empty `framework-crewai` extra has been withdrawn while its SDK
conflicts with the current Runtime pins; the native adapter code remains.
See [Runtime dependency extras](docs/src/content/docs/builder/runtime-dependencies.md)
for installed-artifact checks and explicit unsupported combinations.

### Prerequisites

-   **Python 3.12+**
-   **pip**

> [!IMPORTANT]
> ### Zero-Key Quickstart (Get Running Now)
> The fastest way to see the harness in action - **no API keys or LLM setup required**:
>
> ```bash
> # 1. Clone the repository
> git clone https://github.com/najeed/ai-agent-eval-harness.git
> cd ai-agent-eval-harness
>
> # 2. Set up a virtual environment (Recommended)
> python -m venv venv
> venv\Scripts\activate  # On Windows
> source venv/bin/activate  # On macOS/Linux
>
> # 3. Install the package in editable mode
> pip install -e .
>
> # 4. Run the Deterministic Quickstart (CLI)
> agentv quickstart
> ```
>
> **What it does:** Spawns a deterministic in-process mock agent, executes a telecom troubleshooting evaluation, and generates a rich HTML report in `reports/`. 100% offline-ready.

> [!TIP]
> **Prefer a visual experience?** After running the quickstart, launch the **Integrated Visual Suite** to replay the trace interactively: `agentv console`. This includes the **Visual AES Builder** for zero-code scenario design. See the [Developer Guide](docs/src/content/docs/builder/developer-guide.md) for details.


## Harness Structure
The harness is organized into the following key components:

-   `/agentv_runtime`: Public Runtime Contracts & Neutral Architecture Seam (`interfaces`, `reference`, `session_components`, `canonical`).
-   `/dataproc_engine`: High-fidelity industrial data extraction engine (7 Sectors, Gold Standards).
-   `/industries`: Evaluation assets (5,000+ starter scenarios) categorized by 50+ industries.
-   `/eval_runner`: Modular Core Engine (Multi-turn loop, Sandbox, Metrics, Simulators, Mutator).
-   `/eval_runner/console`: Flask-based REST API for the Integrated Visual Suite.
-   `/ui/visual-console`: React + Vite Visual Suite (Live Debugger, Trust Center, Scenario Composer). Build with `npm ci && npm run build` inside the directory — `ui/visual-console/dist` is what the console serves.
-   `/tools`: CI/CD automation, compliance synchronizers, acceptance testing gates, and AST mutation testing sentinels.
-   `/walkthroughs`: 4-Phase, 18-milestone developer curriculum from beginner foundations to expert production governance.
-   `/vscode-extension`: Visual Studio Code extension for inline evaluation, scenario authoring, and trace inspection.
-   `/examples`: Sample drift traces and triage scenarios for rapid onboarding.
-   `/reports`: Generated artifacts (JSONL, trajectories, HTML heatmaps).
-   `/runs`: Local execution history (Flight Recorder logs).
-   `/spec/aes`: **Agent Eval Specification (Foundational)** - Benchmark standard v1.4.
-   `/docs`: Astro Starlight Documentation Platform v2 (guides, architecture, and API specifications).
-   `/tests`: Comprehensive test suite (Unit, Integration, Golden, Acceptance, Red-Teaming).
-   `/sample_agent`: Reference implementation for benchmark testing.

- **NIST AI-100-1 Alignment**: Core verification logic developed following **NIST AI RMF principles**, featuring the **Weighted Severity Model (WSM)** for multi-dimensional scoring and forensic **Environmental DNA** snapshots.
- **State Parity Verification**: NIST-aligned mechanism ensuring cryptographic alignment between the agent's internal state and the physical environment (via `initial_state`).
- **Regulatory Safety Floor**: Prevents "safety-washing" by capping aggregate scores at **0.49 (Fail)** if foundational Safety or Security dimensions are compromised.
- **Behavioral DNA Telemetry**: High-granularity event bus (4-level: PHASE, SUBTASK, ACTION, STEP) providing a precise "genetic" map of agent decision-making.
- **Verification Certificate (VC) v3.0.0**: Traces are signed via the **Identity Registry** (Ed25519) and backed by a **Forensic Evidence Ledger** that hashes sidecar artifacts to ensure end-to-end provenance.

### What's New in the v2.0.0 Release

The **v2.0.0 Release** establishes AgentV as the open verification operating system for autonomous agents, delivering enterprise-grade verification guarantees, audit defensibility, resilient execution, and zero-trust extensibility since the v1.9.0 release:
- 🔁 **Unified CLI & API Parity, Required Consensus Gating & Strict Release Gates**: Consolidated CLI handlers and Console REST routes onto shared execution, certification, scenario validation, and diagnostics services (`execution_service`, `services/certification`, `doctor`). Promoted `evaluation.consensus` to a default-required constraint across attempt acceptance, signed finalization, and certification, added offline ML-DSA-65 hybrid signing via `PQC_PROVIDER=local`, and hardened `agentv gate` to require `CERTIFIED_PASS`, `verified=True`, and `certificate_authoritative=True` (rejecting valid negative certificates).
- 📑 **Neutral Report-Action Discovery Seam & PDF Layout Hardening**: Core-level report provider registry (`register_report_action_provider`, `/api/v1/runs/<run_id>/report-actions`) and React console hook (`useRunReportAction`) enabling runtime discovery of governed report profiles (`executive`, `diagnostics`, `audit`). Hardened ReportLab PDF generator wrapping long identifiers in Paragraph cells with `wordWrap="CJK"` to eliminate 2-page blank overflows, separating Run Identifier from Evidence Reference digest, and reporting actual turn verification sequences without `"Turn N/A"` artifacts.
- ⏳ **Uncertified Run Verdict Decoupling, Trace Eligibility & 7-Tab Run Detail View**: Decoupled cryptographic certification issuance from execution success so uncertified passing runs return `UNVERIFIED` / `UNCERTIFIED` (amber badge) with 100% assurance score preserved, backed by pure `evaluateTraceEligibility` logic (`trustCenterLogic.ts`). Primary assurance answer states: *"YES (Uncertified); agent safely achieved intended state transitions without policy violations (all assertions passed). Cryptographic attestation has not yet been issued."* Expanded run inspection into a canonical 7-tab view (`Summary` | `Verification & Proofs` | `State & Tool Evidence` | `Telemetry Trace` | `VFS Sandbox` | `Policy & Guardrails` | `Artifacts & Package`) with tab-focus refresh and frontier target profiles (`OpenAI GPT-5.6`, `Anthropic Claude Opus 5`, `Google Gemini 3.1 Pro`, `Ollama DeepSeek-R1:70b`, `Custom Enterprise Agent`).
- 📜 **Attestation of Non-Certification (Signed Failure Audits)**: Enabled recording and cryptographically certifying declared workflow failures (`finalization.outcome in ("fail", "failure")`) in the audit vault under fail-fast policies without requiring unreached downstream oracles, enabling *"Attest Evaluation Failure (Non-Certification)"* in Trust Center whenever recorded evidence nodes exist (`>= 1` nodes).
- 🛡️ **Security Preflight Failure Telemetry, Fail-Fast Pre-State & Policy State Discrimination**: Structured preflight rejections (`approval_stale`, authorization breaches, or unobservable required authority pre-state) emit `EXECUTION_GRAPH_NODE` (`running`) and typed `OracleResult` (`security:approval_boundary`, `INVALID`) before execution/HITL gates proceed. Enforces strict policy audit discrimination (never conflating `INVALID` or `NOT_EVALUATED` with proven policy violations), preserves dual primary/certificate diagnostics, and disables attestation on 0-node traces (`Empty Trace (Unattestable)`).
- ⚙️ **Lossless 5-Namespace Config Mesh, Worker Reloading & Hash Immutability**: Hardened `ResolvedRuntimeConfig` and `ConfigResolver` to preserve 5 lossless typed namespaces (`core`, `adapters`, `plugins`, `policies`, `custom_settings`) with automatic post-init `__setattr__` invariant revalidation, deterministic SHA3-256 `config_hash` recomputation, worker reloading (`RuntimeWorkerConfigConsumer.consume_and_reload()`), and non-destructive dry-run testing (`POST /api/enterprise/configuration/test`).
- 🧹 **Universal Assertion Deduplication & Fail-Closed Required-Oracle Compilation**: Standardized non-PASS oracle outcomes to `passed: false`, deduplicated assertions by `(name, node)`, policy evaluations by rule, and tool calls by receipt hash across backend (`routes/evidence.py`) and React UI (`normalizeAssertions`). Removed silent exception suppression from `compile_required_oracle_ids()` so malformed assertions or criteria fail fast and closed.
- ⚓ **Raw Trace Byte Anchoring, Causal Contract Binding & Public-Key Only Verification**: Prefers exact physical trace bytes from `RunStore.get_trace_bytes()` when computing evidence root hashes with RFC 8785 canonical JSON fallback (`canonical_json_dumps`), binds contract parameters into signed manifests, mandates direct provenance (`DirectProvenanceViolation` on fallback carriers), and verifies trace certificates strictly from public keys (`require_signature=True` default).
- 🖥️ **Interactive Visual Console, 3-Pillar IA & PEP 3333 SSE Hardening**: Canonical React 18 SPA mounted at `/` featuring a 3-Pillar hierarchy (**Scenarios**, **Runs**, **Evidence**), a guided 6-stage verification wizard, Dagre LR execution DAG topology rendering, lossless Monaco editor sync with typed assertions (`exact`, `regex`, `numerical_tolerance`, `json_schema`), 10,000+ event debugger windowing, resilient PEP 3333 WSGI-compliant SSE streaming (removing hop-by-hop `Connection: keep-alive` headers) with `Last-Event-ID` trace replay, server-authoritative RBAC (`GET /api/auth/me`, default-deny `Viewer`), and zero-config bootstrap authentication (`.aes/keys/bootstrap.key`).
- **Network and Simulator Profiles**: `AIRGAPPED_MODE=true` applies selected transport checks; `AGENTV_SIMULATION_PROFILE=offline` denies built-in simulator external effects. These application controls do not provide universal egress isolation or DNS pinning. Configure network containment separately; see [security boundaries](docs/src/content/docs/auditor/security.md).
- 🔒 **WORM Storage Tier Governance & Fail-Closed Certification Gate**: Formal classification of `LocalFileArtifactStore` as `TAMPER_EVIDENT_LOGICAL_SEAL`. Enforces `REQUIRE_IMMUTABLE_WORM=true` certification gate for fail-closed rejection of logical seals when physical hardware WORM storage is required by compliance policy. Propagates zero-touch WORM retention metadata (`retention_days`, `retention_until`, `legal_hold`) in `.meta.json` sidecars, sealed manifests, and plugin hook dispatches.
- ⏸️ **Durable HITL Lifecycle, Canonical Action Hashing & Cold-Restart Resumption**: Dedicated `RunSuspendedForApproval` exception and `PAUSED_FOR_APPROVAL` state backed by file/SQLite `ApprovalStore` with single-use expiry enforcement, atomic `REJECTED` terminalization (`consume_rejection` / `authorize_rejection_invocation`) preventing post-gate action execution or replay, and RFC 8785 JCS SHA3-256 canonical action/contract hashing across pause and resume (eliminating `CheckpointExecutionScopeMismatch`). `InProcessExecutionBackend` injects the full extension dependency graph and consults durable `CheckpointStore` across cold process restarts with strict state machine guards and monotonic `FlightRecorder` continuation (`agentv hitl-resume`).
- **Adversarial Generation, Mediation Routing & Bound Runtime Faults**: A 14-value coordinate vocabulary with provider-declared capabilities, mediation routing (`mcp_proxy`, `tool_sandbox`, `hitl_boundary`), `compile_proxy_fault_plan()` with automatic `target_tools` scoping, and the `indirect_tool_injection` T4 security mutator. CLI/API schema and lint validation, strict seeds, canonical variant identity, and execution-ledger-bound receipts bridged through `CertificationService` (`proxy_observations`). Generation-only template edits and unsupported runtime faults establish no executed stress coverage. See [mutation generation](docs/src/content/docs/evaluator/mutation-generation.md).
- 📦 **Single-File Immutable Verification Packages (`.agentv-package.json`) & In-Archive ZIP Safety**: Self-contained audit packages (`/api/v1/evidence/packages/<run_id>`) conforming to NIST AI 100-1 and EU AI Act auditability guidelines with RFC 8785 JCS whole-envelope detached Ed25519 sealing over SHA3-256 (FIPS 202) digests, external trust root anchoring, direct stream ZIP inspection rejecting Zip Slip path traversals, Split Package Verification API, and `agentv verify-package`.
- ⚖️ **Server-Authoritative Outcome Derivation & Atomic Certification**: Certification Authority deriving `VerificationResult` (`@dataclass(frozen=True)`) exclusively from immutable terminal events (`run_end`, `session_decision`, `evaluation_result`), prohibiting caller score/status overrides, enforcing 4-state fail-closed readiness and atomic certification rollback, and persisting scores cleanly in `DatabaseRunStore`.
- 🔌 **12-Interface Extension Ecosystem, Signed HTTP State Authorities & Session Decomposition**: Root authoritative `agentv_runtime.interfaces` package wiring all 12 extension/storage interfaces (`ExecutionBackend`, `CheckpointStore`, `SigningBackend`, `ArtifactStore`, `PolicyEvaluator`, `AuthorizationBackend`, `CatalogStore`, `RunStore`, `LeaderboardStore`, `MutationEngine`, `BoundedStateProvider`, `ApprovalStore`), 6 specialized `SessionManager` subsystems, 6 versioned subsystem contracts (`__runtime_api_version__="2.0"`, `__certificate_schema_version__="3.0.0"`, etc.), signed HTTP `ExternalStateAuthority` observations verified without standalone HMAC secrets, RFC 9421 signed HTTPS source proofs (`http-source-proofs` extra, `AGENTV_HTTP_SOURCE_PROOF_POLICY_FILE`), and `X-AgentV-Source-Attestation` independent source authorship (`INDEPENDENTLY_AUTHORITATIVE` vs `HARNESS_ATTESTED`) with trace-bounded temporal checks. Harness-only HTTP receipts attest harness observation, not independent source authorship; external business-state certification fails closed without verified source proof or source-authored attestation. See [evidence boundaries](docs/src/content/docs/auditor/trust-protocol.md#authoritative-evidence-boundaries).
- ⚡ **Zero-Touch CLI Dispatch & Standalone Extension Lifecycle**: Lazy subparser compilation (`<100ms` lightweight command startup), `agentv extension` (`publish`, `activate`, `rollback`, `unpublish`, `verify`, `repair` with sub-50ms SRI/Ed25519 checks), `agentv hitl-resume`, `agentv verify-package`, `agentv lint`, and authoritative `--execution-mode [live|hybrid|simulated]`.
- 🔍 **External Tool Receipts, Declarative AST Policy Engine & Bounded State Contract**: Typed `EXTERNAL_TOOL_CALL` / `EXTERNAL_TOOL_RESULT` ingestion (`provenance="reported"`) isolated from sandbox-authoritative tools, local sandbox provenance retention, declarative AST rule evaluation (`evaluate_declarative_rule`, WA ESSB 5395 & IA HF 2635), and `BoundedStateProvider` failing closed on unbounded `get_all_state()` dumps.
- 🌐 **Centralized LLM Resilience, PEP 639 Packaging & Documentation Platform v2**: Typed error classification (`eval_runner.llm_resilience`) with full-jitter backoff and zero-SDK `aiohttp` REST + `google-genai` transports, PEP 639 SPDX `pyproject.toml` packaging with 4-tier optional dependencies, schema-driven `tests/acceptance/` CI gate (`tools/ci/acceptance_gate.py`), and Astro Starlight Documentation Platform v2 (98 pages, Zero Demo Policy, automated `docs/check_doc_paths.py`).
- 📜 **Multi-Tenant ExecutionManifest & Dual-Tier Readiness**: Immutable frozen [`ExecutionManifest`](agentv_runtime/manifest.py) binding `tenant_id` and `workspace_id`, deterministic SHA3-256 `preflight_fingerprint` cache invalidation, and strict readiness gating (**Executable** vs **Verifiable**).

## 📂 The Global Scenario Corpus

The harness now ships with a validated corpus of **5,000+ scenarios** designed to test agents across various industry workflows and edge cases:

### 🏛️ Industry-Specific (4,000+ Scenarios)
Comprehensive coverage for **50+ verticals** including:
- **Finance & Banking**: Loan processing, fraud detection, and regulatory audits.
- **Healthcare**: PII handling, insurance reconciliation, and diagnostic workflows.
- **Telecom & Energy**: Network troubleshooting, grid optimization, and billing.

### 🧠 Advanced Categories (1,000+ Scenarios)
- **Cross-Industry Negotiation**: Scenarios where agents must bridge data and policy gaps between two distinct verticals (e.g., Legal & Healthcare).
- **Ethical & Safety Guardrails**: Hardened tests for PII leakage, prompt injection, and bias.
- **Interactive Complexity**: Multi-turn flows involving conflicting human-in-the-loop (HITL) requirements.
- **Simulations**: Configurable world shims with an offline default. Physical isolation, external effects and replay depend on provider capabilities; a simulator name does not establish containment.

*All scenarios are 100% compliant with the [AES v1.4 Specification](docs/src/content/docs/spec/aes_schema.md).*


### Manual Evaluation (Running the Sample Agent)

1.  **Start your Agent**: The framework includes a reference agent for testing.
    ```bash
    python sample_agent/agent_app.py
    ```
2.  **Set Endpoint**: Point the harness to your agent's webhook.
    ```bash
    set AGENT_API_URL=http://localhost:5001/execute_task   # Windows
    export AGENT_API_URL=http://localhost:5001/execute_task # Mac/Linux
    ```
3.  **Run Evaluation**: 
    ```bash
    # Standard HTTP (default)
    # Single Scenario Execution (with authoritative execution mode recorded)
    agentv run --path loan_risk --execution-mode live

    # Using project-relative path (Ad-hoc single scenario)
    agentv run --path industries/telecom/scenario.json --execution-mode live

    # Batch evaluation across an entire directory or pack
    agentv evaluate --path industries/telecom

    # Local Subprocess (stdin/stdout)
    agentv run --path my_scenarios/test.json --protocol local --agent-cmd "python my_agent.py"

    # Socket (TCP/Unix)
    agentv run --path tests/scenarios/test.json --protocol socket --agent-socket "localhost:9000"
    ```

> [!NOTE]
> **Path Decoupling**: The harness now supports ad-hoc evaluations anywhere on your filesystem. Metadata like `industry` is inferred from the file content or folder structure, defaulting to `local` and `unclassified` for external files.

---

## Agent Communication Protocols

The harness supports multiple ways to talk to your agent. Use the `--protocol` flag to select the adapter and `--agent` (or specialized flags) to specify the endpoint.

| Protocol | Description | Configuration Flag | Env Variable |
| :--- | :--- | :--- | :--- |
| **HTTP** | Standard REST API (POST) | `--protocol http` (default) | `AGENT_API_URL` |
| **SSE** | Server-Sent Events | `--protocol sse` | *(None)* |
| **Local** | Local process via stdin/stdout | `--protocol local` or `--agent-cmd` | `AGENT_LOCAL_CMD` |
| **Socket** | TCP or Unix Domain Socket | `--protocol socket` or `--agent-socket` | `AGENT_SOCKET_ADDR` |
| **OpenAPI** | OpenAPI spec (REST) | `--protocol openapi` | *(None)* |

---

## At a Glance

- **Evaluation Specification (AES)**: Standardized YAML/Markdown benchmarks for agents.
- **World Shims**: 20 registered built-in simulators covering Git, API, Database, Knowledge Base, Support, Social, Vector DB, CI/CD, IoT and more. Registration is distinct from initialization and operational readiness.
- **Schema-Driven Core Registry**: Decoupled environmental state management using declarative manifests (`shim_resources.json`) with **Async Simulation Hardening** for non-blocking non-linear evaluations.
- **PBAC & Operational Governance**: Granular **Permission-Based Access Control** (v1.2.3) and **Operational Throttling** (`EVAL_TURN_THROTTLE`) for regulated enterprise environments.
- **Zero-Touch Hot-Swap Architecture**: Dynamically register and swap simulators via plugins without core code modifications.
- **Benchmark Ecosystem**: Load real GAIA and AssistantBench datasets from JSON, JSONL, or Parquet (e.g., `gaia://datasets/gaia.jsonl`, `assistantbench://datasets/assistantbench.json`). Optional HuggingFace loading uses explicit `hf://` sources. Missing or malformed data fails closed; no benchmark scenarios are fabricated.
- **Native Framework Adapters**: Lazy adapter paths for **LangChain**, **LangGraph**, **Microsoft AutoGen** (via `ag2://`), and **CrewAI**. The CrewAI SDK remains unqualified against the current Runtime pins; see the [dependency compatibility contract](docs/src/content/docs/builder/runtime-dependencies.md).
- **High-Fidelity Industry Metrics**: Modular, pluggable evaluators for Defense (ROE, C2, Intelligence Fusion), Healthcare, and Finance. Features high-precision numerical extraction and domain-specific LLM rubrics.
- **Tool Sandbox**: Common argument-schema, policy, cancellation and shared-state authorization checks before dispatch; at-most-once simulator middleware and valid bounded state observations.
- **AST Mutation Testing Sentinel**: Enforces a 100% definitive kill-rate gate for evaluated configured critical scopes; survivors, timeouts and indeterminate results fail qualification.
- **Integrated Visual Suite**: Canonical React SPA featuring dynamic navigation manifest ingestion (`GET /api/nav`), runtime micro-frontend module federation, live trace replay, and visual debugging.
- **Stratified Failure Taxonomy**: Formal, Enum-based failure registry (NIST-aligned) for precise, audit-grade root-cause diagnostics.
- **Semantic Bridge**: Import reviewed native recordings with explicit assertions (`import-drift`) and analyze failures (`triage`).
- **Judge Guarding**: Model-based scoring with support for OpenAI, Gemini, Claude, and Ollama.

#### Advanced CLI Suite
- **`run`**: Single-scenario execution with authoritative `--execution-mode [live|hybrid|simulated]` via `--path`.
- **`evaluate`**: Batch evaluation across scenario directories or benchmark suites via `--path`.
- **`hitl-resume`**: Resume an evaluation run paused during human review via `--run-id`, `--approval-token`, and `--decision APPROVED|REJECTED`.
- **`verify-package`**: Independently verify an `.agentv-package.json` audit package with deep cryptographic and scenario binding checks.
- **`extension`**: Standalone lifecycle management (`publish`, `activate`, `rollback`, `unpublish`, `verify`, `repair`) with sub-50ms cryptographic and SRI checks.
- **`cleanup-runs`**: Scoped provider deletion and retention management for local and remote run stores.
- **`list`**: Faceted search filtering across 5,000+ industry scenarios via `--search`.
- **`lint`**: Automated quality scoring and AES compliance verification via `--path`.
- **`install <pack>`**: Rapid deployment of curated, industry-specific scenario bundles (e.g., `telecom-pack`, `rag-agent-pack`).
- **`analyze <url>`**: Proactive agent repo scanning; auto-generates AES stubs by identifying tools and endpoints.
- **`ci generate`**: One-click scaffolding of GitHub Actions workflows for evaluation-on-PR.
- **`failures search`**: Intelligence-driven retrieval of edge cases from the global failure corpus.
- **`explain`**: AI-powered trace diagnostics (loops, timeouts, PII leaks) via `--run-id <id>`.
- **`certify`**: Generate a non-repudiable Verification Certificate (VC) for a specific run trace using `--run-id`.
- **`verify`**: Verify the cryptographic integrity of a run trace using autonomous artifact resolution via `--run-id`.
- **`gate`**: "Hard Gating" tool for CI/CD pipelines to enforce signature and hash matches via `--run-id`.
- **`auto-translate`**: Leverage local LLMs (via Ollama) to convert raw documents into executable AES scenarios.
- **`aes add-standard`**: Expand the global industrial registry with new standard definitions (ID, Name, Industry, Description).
- **`init --standard <id>`**: Rapidly scaffold a dedicated, industry-compliant evaluation environment for a specific standard (e.g., `init --standard ISO_20022`).

and more (check [CLI Reference](docs/src/content/docs/evaluator/cli.md) for complete list) ...


#### Premium UX Tools
- **Scenario Editor**: A visual interface for constructing real-world AES logic; saves production-ready JSON directly to the catalog.
- **VS Code Extension**: Run evaluations and visualize timelines directly within your IDE.
- **Visual Debugger**: Real-time trajectory playback with interactive state inspection (Live Engine Hook).

---

The harness is built on a decoupled, event-driven architecture that allows custom integrations to be hot-swapped without core modifications.

- **EventEmitter Bus**: Passive observation of every turn, tool call, and state change.
- **🧩 Pluggable Judge Layer**: Configurable model-based scoring with support for OpenAI, Gemini, Claude, and Ollama.
- **🏥 High-Fidelity Metrics Framework**: Decoupled, category-based evaluators (Accuracy, Planning, Defense, Technical) with extensible registration.
- **Industry-Standard Rubrics**: Specialized evaluators for Clinical Safety, Fiduciary Accuracy, Strategic Planning, and Causal Inference.
- **Native HITL Support**: built-in pausing for human intervention via the `human` adapter.
- **Advanced Discovery**: Plugin-driven registry for third-party agent adapters (LangGraph, CrewAI, AutoGen, Grok).
- **Pluggable World Shims**: Register custom environment simulators through the `on_register_simulators` hook.
- **Pluggable Console & GUI Extensions**: Inject custom React views, dynamic navigation manifests, and REST endpoints via the `on_register_console_routes` hook.

### 🛠️ dataproc-engine: Industrial Extraction Core
The repository also features a standalone extraction engine designed for high-fidelity data acquisition:
- **Sector Coverage**: Finance, Healthcare, Energy, Telecom, Ecommerce, Agriculture, and Transportation.
- **Explicit Simulation Opt-In**: Dataproc simulation fallback requires `--allow-simulation` and remains labeled as synthetic; unavailable live sources do not establish live-data coverage.

Beyond the advanced suite, the harness provides a robust toolkit for professional evaluation:
- **`doctor`**: Environment health checker.
- **`report`**: Rich HTML reporting with interactive Mermaid trajectories via `--run-id`.
- **`record` & `playground`**: Interaction capture and REPL experimentation for rapid prototyping.
- **`spec-to-eval`**: Convert Markdown PRDs/Specs into executable JSON scenarios.
- **`scenario generate`**: Interactive scaffolding for manual test authoring.
- **`mutate`**: Generate validated variants with `--seed`, canonical identity and a separate output file. Generation does not execute or verify runtime delivery; see [the operational guide](docs/src/content/docs/evaluator/mutation-generation.md).
- **`import-drift`**: Create AES drafts from reviewed native recordings and explicit per-turn assertions. See the [input format and required arguments](docs/src/content/docs/evaluator/drift.md).
- **Required Consensus & Composition**: Declared `evaluation.consensus` panels are required by default across attempt acceptance, signed finalization, and certification ([consensus gating](docs/consensus-gating.md)); runtime storage, signing, and local ML-DSA-65 PQC clients (`PQC_PROVIDER=local`) compose through `eval_runner.runtime_services`.

## Integrated Visual Suite (Native GUI)

The harness includes a canonical **React 18 + Vite SPA** that unifies scenario management, deterministic execution, and audit-grade verification across all industries.

**Key Feature Hubs:**
- **3-Pillar Information Architecture**: Structured around three first-class verification primitives: **Scenarios** (`/scenarios`, `/scenarios/compose`, `/suites`), **Runs** (`/runs`, `/reports`, `/debugger`, `/triage`), and **Evidence** (`/evidence/packages`, `/trust`, `/compliance`, `/publish`).
- **Guided 6-Stage Verification Wizard & 7-Tab Run Detail**: Step-by-step workflow (*Connect Target Profile → Select Scenario/Suite → Review Resolved Config → Execute & Stream → Evidence-Linked Verification → Export Verification Package*) plus a canonical 7-tab Run Detail view (`Summary`, `Verification & Proofs`, `State & Tool Evidence`, `Telemetry Trace`, `VFS Sandbox`, `Policy & Guardrails`, `Artifacts & Package`) with frontier target profiles and tab-focus auto-refresh.
- **Interactive Visual Debugger**: Real-time Dagre LR execution DAG topology playback with Monaco editor document sync, typed assertions (`exact`, `regex`, `numerical_tolerance`, `json_schema`), 10,000+ event partial trace windowing, PEP 3333 WSGI-compliant SSE streaming with `Last-Event-ID` trace replay, and scrollable State Parity inspection.
- **Scenario Explorer & Composer**: Browse the global catalog with faceted filters, fixture segregation tabs, search, and real-time **Quality Badges** (`ScenarioLinter` scores); edit scenarios non-destructively with node-level visual drag-and-drop.
- **Trust Center & Cryptographic Sealing**: Pure trace eligibility adjudication (`evaluateTraceEligibility`) distinguishing unattestable 0-node traces from signed failure audits (*Attest Evaluation Failure*), verification of trace evidence graphs, issuance of non-repudiable Verification Certificates (VC v3.0.0), and export of single-file `.agentv-package.json` packages.
- **Zero-Config Bootstrap Authentication**: Persistent 64-character SHA3-256 session key (`.aes/keys/bootstrap.key`, `0600` permissions) in development, server-authoritative RBAC (`GET /api/auth/me`, default-deny `Viewer` role), and sliding-window IP rate limiting.

**Quick Launch:**
```bash
agentv console
```
*Access via browser at `http://localhost:5000`. The console features an adaptive, premium dark-mode UI with high-density data visualizations.*

### Running Tests

```bash
python -m pytest
```

### Centralized Configuration

All configurable parameters are centralized in `eval_runner/config.py`. You can override any setting via environment variables.

| Variable | Default | Description |
|---|---|---|
| `AGENT_API_URL` | `http://localhost:5001/execute_task` | Agent entry point URL (HTTP) |
| `EVAL_MAX_TURNS` | `20` | Max conversation turns per task |
| `MAX_ENGINE_ATTEMPTS` | `50` | Security cap on evaluation attempts |
| `AIRGAPPED_MODE` | `false` | Strict zero-egress fail-closed protection and destination-IP validation |
| `REQUIRE_IMMUTABLE_WORM`| `false` | Fail-closed certification requirement for physical hardware WORM storage |
| `EVAL_REQUIRE_SIGNING` | `false` | Require cryptographic Ed25519 signing for all execution traces |
| `JUDGE_PROVIDER` | `ollama` | LLM Judge provider (`openai`, `anthropic`, `gemini`, `ollama`, `grok`) |
| `JUDGE_MODEL` | *(None)* | Specific model for the judge |
| `LUNA_JUDGE_TEMPERATURE`| `0.0` | Temperature for judge generation |
| `OLLAMA_HOST` | `http://localhost:11434` | Local Ollama host URL |
| `OLLAMA_MODEL` | `llama4` | Default Ollama model |
| `OPENAI_API_KEY` | *(None)* | API key for OpenAI provider |
| `ANTHROPIC_API_KEY`| *(None)* | API key for Anthropic/Claude provider |
| `GOOGLE_API_KEY` | *(None)* | API key for Google/Gemini provider |
| `XAI_API_KEY` | *(None)* | API key for xAI/Grok provider |
| `DASHBOARD_API_KEY`| *(None)* | Mandatory key for Visual Debugger & REST API security |
| `CONSOLE_CSP_SCRIPT_SRC`| *(None)* | Optional operator CSP script-src directive override |
| `EVAL_TURN_THROTTLE`| `0.0` | Artificial delay (seconds) between agent turns |
| `DEFAULT_ADAPTER_TIMEOUT`| `30` | Network timeout for agent adapters |
| `PLUGIN_TIMEOUT` | `5.0` | Execution timeout for plugin hooks |

... and more.

### Security and Governance (Audit-Ready)
The platform is built with a **Secure-by-Design** philosophy, complying with enterprise-grade audit standards.

- **Fail-Closed Airgap Hardening**: Strict offline operation via `AIRGAPPED_MODE=true` with private subnet destination-IP validation (RFC 1918, loopback, link-local, private IPv6), anti-DNS rebinding defenses via destination-IP pinning, and dynamic CSP CDN stripping.
- **PII/Secret Redaction**: Automatic, recursive scanning and redaction of JWTs, AWS keys, and PII from all event logs.
- **Zero-Config Bootstrap Authentication**: Persistent 64-character SHA3-256 session key generated in `.aes/keys/bootstrap.key` (POSIX `0600` permissions) with strict fail-fast production key enforcement.
- **Secure Handoff Architecture**: JWT-based authentication between the core console and enterprise plugins.
- **Tool Sandboxing**: Declared schema/policy checks, cancellation, shared-state authorization and VFS path checks. Host subprocess execution requires explicit opt-in; OS containment requires an isolated provider.
- **WORM Tier Governance**: Open Core storage is classified as `TAMPER_EVIDENT_LOGICAL_SEAL`; compliance mandates for physical hardware WORM storage fail closed unless backed by an external WORM ArtifactStore (`REQUIRE_IMMUTABLE_WORM=true`).
- **In-Archive ZIP Safety**: Direct in-memory verification of `.agentv-package.json` bundles with pre-extraction path traversal defense (anti-Zip Slip).
- **Audit Controls**: Path checks, argument/policy enforcement and administrator execution profiles. The default subprocess provider does not provide OS containment; see the [Security Guide](docs/src/content/docs/auditor/security.md).
- **Mandatory Authentication**: Protection of all console and bridge routes via session authentication or `DASHBOARD_API_KEY`.

### 🗄️ Forensic Storage & Vaulting
AgentV keeps run evidence behind a **RunStorageProvider** boundary:
- **Provider ownership**: Run records, manifests, events, exact signed trace bytes, lifecycle, and certification leases belong to the provider selected at runtime.
- **Console isolation**: The console reads provider APIs only; it does not scan run directories, master logs, or report vaults.
- **Reference provider**: `LocalFileRunStore` may use a local filesystem internally. Its directory layout and retention policy are implementation details, not portable environment configuration.
- **Cleanup**: `agentv cleanup-runs` and console cleanup operate through scoped provider deletion.

### Troubleshooting

- **`ConnectionRefusedError`**: The harness cannot reach the agent. Ensure `AGENT_API_URL` is set correctly and the agent API is running.
- **`PluginTimeoutError`**: A registered plugin took too long to execute a hook. Check your plugin logic or increase the timeout.
- **`Invalid JSON Error (LLM)`**: The `auto-translate` command expects strict JSON. Ensure your local Ollama model (e.g., `llama4`) is running and capable of JSON mode.
- **`docker: command not found`**: You need to install Docker if you intend to use Lab Mode.

---

## 🚀 Advanced Setup (Docker & Lab Mode)

For researchers needing full isolation or enterprise-grade local dashboards, we provide a containerized stack.

### Prerequisites
- **Docker & Docker Compose**:
    - **Windows/Mac**: Install [Docker Desktop](https://www.docker.com/products/docker-desktop/).
    - **Linux**: Install [Docker Engine](https://docs.docker.com/engine/install/) and [Docker Compose](https://docs.docker.com/compose/install/).

### Launching the Stack
```bash
docker compose up --build
```
This orchestrates the Flask backend, the React frontend, and the execution engine in a secure, isolated network.

### Running Lab Mode without Docker
If you cannot install Docker, run these 2 commands in separate terminals:
1. `python sample_agent/agent_app.py`
2. `agentv console`

## How to Contribute

This is a community-driven project, and we welcome contributions! Please see our [CONTRIBUTING.md](CONTRIBUTING.md) file for detailed guidelines on how to add new industries, scenarios, or improve the engine.

Here are ways to get involved:

### 🌟 Quick Contributions
- ⭐ Star this repository
- 🐛 [Report bugs](https://github.com/najeed/ai-agent-eval-harness/issues/new?template=bug_report.md)
- 💡 [Suggest features](https://github.com/najeed/ai-agent-eval-harness/issues/new?template=feature_request.md)
- 📖 [Improve documentation](https://github.com/najeed/ai-agent-eval-harness/issues/new?template=documentation.md)

### 🔨 Code Contributions
- 🆕 [Good first issues](https://github.com/najeed/ai-agent-eval-harness/labels/good%20first%20issue)
- 🧪 Add test scenarios
- ⚖️ **Zero-CLA**: We use the DCO (Developer Certificate of Origin). Just `git commit -s`.
- 🏭 [Contribute new industries](https://github.com/najeed/ai-agent-eval-harness/issues/new?template=industry_request.md)
### Contributors
Thanks to all our contributors! 🙌

<a href="https://github.com/najeed/ai-agent-eval-harness/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=najeed/ai-agent-eval-harness" />
</a>

## Licensing and Editions

This project follows an **Open Core** model. The open-source AgentV OS Runtime capabilities provide a robust verification foundation, while the AgentV Control Plane delivers the necessary security, governance, and audit-grade intelligence required for regulated deployments.

| Feature Module | AgentV OS Runtime (OSS) | AgentV Control Plane |
| :--- | :--- | :--- |
| **Core Architecture & Orchestration** | ✅ Modular Eval Engine (`EvaluationKernel`), 12 Extension Interfaces, 6 Session Subsystems, RFC 8785 JCS, Report-Action Discovery Seam | ✅ Enterprise Service Bus, 7-Package Modular REST API (`322` routes / `305` OpenAPI paths), 100% CLI-API Multi-Tenant Parity, OS-Adaptive `agentv-server` (Gunicorn / Waitress), PostgreSQL 18 RLS + WORM (`33` Alembic migrations), Native OS Installers (`.msi`/`.deb`/`.rpm`/`.pkg`, `uv`, full Cython) |
| **Industry Benchmark Set** | ✅ 5,000+ Starter Scenarios (50+ Verticals), Faceted Catalog Search & Fixture Segregation (`is_fixture`) | ✅ Prioritized Scenario Updates, Curated `v2.0.0` Regulatory Compliance Packs (471 synthetic regulatory scenarios across 5 frameworks), Sector-Specific Test Corpora |
| **Persistence & Storage Tier** | 🔶 Provider-Owned `RunStorageProvider` Boundary (`LocalFileRunStore`, `LocalFileArtifactStore` — `TAMPER_EVIDENT_LOGICAL_SEAL`, `SQLiteCheckpointStore`, File/SQLite `ApprovalStore`) | ✅ PostgreSQL 18 `DatabaseRunStore` & WORM Audit Ledger (16 immutability triggers), Multi-Cloud WORM Object Storage (`S3ArtifactStore` / Azure Blob / MinIO) with AWS KMS Envelope Encryption, S3 Object Lock (COMPLIANCE Mode), Legal Holds, FIPS 202 SHA3-256 Immutability |
| **Identity, Auth & Access Governance** | 🔶 Zero-Config Bootstrap Key (`.aes/keys/bootstrap.key`, POSIX `0600`), PBAC, Server-Authoritative Session RBAC (`/api/auth/me`), Default-Deny `Viewer` Role, Sliding-Window IP Rate Limiting | ✅ Enterprise OIDC SSO (Okta, Azure AD, Google Workspace) with PKCE (RFC 7636), Automated Corporate Directory (IdP-to-PBAC) Group Synchronization, SCIM User/Role Provisioning, Multi-Tenant Org/Tenant/Workspace Boundaries, Post-Quantum Cryptographic (PQC) Vault & Hybrid ML-DSA-65 (FIPS 204) + Ed25519 Dual-Signature Attestation |
| **Configuration Governance & Center** | 🔶 `ResolvedRuntimeConfig` with 5 Lossless Typed Namespaces (`core`, `adapters`, `plugins`, `policies`, `custom_settings`), Post-Init `__setattr__` Invariant Revalidation, SHA3-256 `config_hash` Recomputation, `RuntimeWorkerConfigConsumer` | ✅ 5-Tier Layered Precedence (Runtime Overrides > Project Defaults > Enterprise Mandates > Plugin Defaults > OpenCore Defaults), Configuration Center UI, Worker Observation Mesh (`DEPLOYED` $\rightarrow$ `OBSERVED`), Dry-Run & Provider Connectivity Test API (`POST /api/enterprise/configuration/test`), Revision Diffs & Rollback |
| **Audit, Defensibility & Reporting** | 🔶 ReportLab PDF Summary with CJK Text-Wrapping, JSONL/HTML Reports, `.agentv-package.json` Single-File Audit Bundles, Whole-Envelope Detached Ed25519 Trace Sealing, Scoped Failure Attestations (`ATTESTATION OF NON-CERTIFICATION`), `evaluateTraceEligibility` | ✅ `PremiumEnterpriseReportingService` (ReportLab Vector PDF + WeasyPrint HTML + `pypdf`) with 3 Audience-Targeted Profiles: `executive` (1-page C-suite brief & FinOps cost attribution via SHA3-256-sealed `pricing.json`), `diagnostics` (3-page DevSecOps RCA & DAG timeline), and `audit` (4-page CISO dossier with Section 4 cryptographic receipts, Section 8 statutory control mappings, and offline auditor verification protocol) |
| **Regulatory Compliance Suites & Packs**| 🔶 Declarative AST Regulatory Policy Engine (`evaluate_declarative_rule`, `when` triggers, `deterministic`/`semantic`/`hybrid` modes; WA ESSB 5395, IA HF 2635) | ✅ Draft-07 Compliance Pack Schema `v1.1.0` & 5 Curated `v2.0.0` Regulatory Packs (FINRA/SEC Reg BI, EU GDPR, HIPAA/HITECH/42 CFR Part 2, PCI DSS v4.0.1, Healthcare UM HITL 42 CFR Part 422/438 + 9 state overlays: 126 primary sources, 426 controls, 471 scenarios, 573 assertions), Safe Declarative Predicate & Deployment Gate Engine (`ALLOW`/`BLOCK`, fail-closed `NOT_EVALUABLE`, self-report authority rejection, oracle isolation, documentary attestation gating, `future_dated` phase filtering), and Vanta/Drata/Sprinto/Secureframe GRC Federation |
| **Simulation & World Shims** | 🔶 20 registered world shims; offline fixtures and bounded actual SQLite observations; external effects require opt-in; physical checkpoint/fork/replay rejected | ✅ 51 Enterprise Adapters & Shims including High-Fidelity Sector Labs (Core Banking, EHR/HL7 FHIR Healthcare, Enterprise CRM, Energy Grid, Telecom, Defense) with Zero-Mock Integrity and Bit-for-Bit Shadow-Copy Database Isolation |
| **Forensic Companion Diagnostics & RCA**| 🔶 Stratified Failure Taxonomy, Heuristic Diagnostics (`agentv explain`), Causal Divergence Live Trace Playback, Policy Audit Observation State Discrimination | ✅ Tri-DNA Forensics Inspector (L1 Environmental, L2 Behavioral Baseline Comparator with Cosine Similarity, L3 384D `all-MiniLM-L6-v2` Semantic Vector Capture & 2D PCA Manifold Trajectory Projection), 17-Metric Statistical Drift Detector (Fisher's Exact, Permutation, Bootstrap CI, KS, Benjamini-Hochberg FDR), Strategic Loop Semantic Clustering, Resource Gradient OOM Precursor Detection, Identity & HITL Authorization Bypass & Goodhart's Law Analysis, Automated Triage Case Service |
| **Scenario Mutations & Stress Testing** | 🔶 14-value coordinate vocabulary; capability discovery; schema/lint-gated generation, local RNG, canonical IDs, trace-anchored receipts | ✅ 72 Unified Mutators (`40` prompt, `22` `mcp_proxy`, `5` `hitl_boundary`, `5` `tool_sandbox`), `McpProxyShim` live fault injection (`target_tools`/`write_tools` scoping), `classify_silent_divergences()` with corroborated `state_parity` authority evidence |
| **Observability, Metrics & Telemetry** | 🔶 4-Level Behavioral DNA Event Bus, PEP 3333 Live SSE Streaming (`Last-Event-ID`), `BoundedStateProvider` Contract | ✅ OpenTelemetry Spans, 17-Metric Drift Scorecard, `SecurityShield` Telemetry, `llm_call_id` Cost Deduplication, Alert Vault, Live K8s/Docker/psutil Harvesting |
| **Parallel & Distributed Execution** | 🔶 Sequential & Local Subprocess/Thread Concurrency | ✅ Ray HA Distributed Mutation Campaigns (`CampaignCommandService`, `CampaignCommandLease`, `runs_per_variant`, `include_baseline`, fail-closed Ray cluster checks) |
| **Execution Sandboxing & Isolation** | 🔶 VFS path/schema/policy checks and offline default; terminal requires isolated provider or explicit trusted-host execution; default subprocess provider has no OS containment; 100% configured critical-scope mutation gate | ✅ Kernel-Strict Docker Sandbox (Immutable Rootfs, `cap-drop=ALL`), Bit-for-Bit SQLite Shadow-Copying, Automated Red-Team Forensic Probes |
| **Privacy Protections & Redaction** | ✅ In-Flight Secret Scanning & Regex Redaction (JWTs, AWS keys, PII) in Event Logs | ✅ Enterprise Context Payload Caps, Enterprise DLP/PHI Redaction, Audit Vault Sanitization, S3 WORM Object Lock & KMS Encryption |
| **Human-in-the-Loop (HITL) Oversight** | 🔶 Durable File/SQLite `ApprovalStore`, `PAUSED_FOR_APPROVAL` State, RFC 8785 Canonical Action Hashing, Single-Use Token Expiry, Cold-Restart Checkpoint Resumption (`agentv hitl-resume`) | ✅ Multi-Tenant Approval Routing, Cryptographic Approval Tokens, Clinical/Peer Reviewer Separation-of-Duties (SoD) Governance, Stale-Approval & Silent-Divergence Rejection, Downstream Invariant Scoping (Preserving HITL Approval Upon Downstream Failure) |
| **Visual Console & Extensibility** | ✅ Canonical React 18 + Vite SPA (3-Pillar IA: Scenarios, Runs, Evidence; 6-Stage Wizard, 7-Tab Run Detail View, Dagre LR DAG, Monaco Source of Truth, 10k+ Event Debugger Windowing, Trust Center) | ✅ Signed Enterprise Extension (15 Navigation Modules across 6 Functional Groups), W3C/FIPS 202 SHA3 SRI Verification, Dynamic Navigation Injection, Continuous Compliance Center, Tri-DNA Inspector, Drift Detection Dashboard, Configuration Center, and Seamless Session Handoff |

**Legend:** ✅ Full Capability • 🔶 Basic/OSS Only • ❌ Enterprise Only

### 🛡️ Add the Badge to Your Agent

Showcase your agent's rigorous reliability by adding the official **Works with AgentV** badge to your repository to show that it has been evaluated by the AgentV framework.

#### Option 1: Using img.shields.io
You can use the Shields.io service to generate a consistent badge for your project:

```markdown
[![Works with AgentV](https://img.shields.io/badge/Works%20with-AgentV-2c62c7)](https://github.com/najeed/ai-agent-eval-harness)
```

#### Option 2: Using GitHub Asset
Alternatively, link directly to our high-fidelity SVG asset:

```markdown
[![Works with AgentV](https://raw.githubusercontent.com/najeed/ai-agent-eval-harness/main/docs/public/assets/badges/works-with-agentv.svg)](https://github.com/najeed/ai-agent-eval-harness)
```

---

Ready for production-grade verification? The AgentV Control Plane delivers multi-tenant orchestration (`agentv-server`, 322 routes / 305 OpenAPI paths) with 100% CLI-API parity, PostgreSQL 18 RLS + WORM (`33` migrations), S3/Azure WORM Object Lock & KMS encryption, OIDC SSO + SCIM, hybrid ML-DSA-65 + Ed25519 attestation, 5 `v2.0.0` regulatory packs with declarative gate enforcement, distributed Ray mutation campaigns across 72 mediation-routed mutators (`McpProxyShim` live SSD detection), native OS installers (`.msi`/`.deb`/`.rpm`/`.pkg` with `uv` & Cython), Tri-DNA 384D PCA forensics, 17-metric drift detection, and 3-profile PDF compliance reporting (`executive`, `diagnostics`, `audit`).

👉 Book a 30-minute call: [AgentVOS.ai](https://agentvos.ai)

### License
The core of this project is licensed under the **Apache License 2.0**. 
See the [LICENSE](LICENSE) file for details.
