---
title: Feature Inventory
description: Comprehensive overview of AgentV capabilities, tools, and technical features.
---

This inventory provides a comprehensive overview of the capabilities, tools, and technical features of the Zero-Touch AgentV platform.

## 1. Zero-Touch Core (Evaluation Engine)

The foundation of the harness, designed for framework-agnostic execution and high-fidelity measurement.
- **Two-Tier Plugin Architecture**: 17 native abstract `BaseEvalPlugin` hooks (`before_evaluation`, `after_evaluation`, `on_step_start`, `on_step_end`, `on_tool_request`, `on_before_commit`, `on_rollback`, `on_approval_request`, `on_approval_created`, `on_approval_resolved`, etc.) paired with automated dynamic event bus bridging (`on_<event_name.lower>()`).
- **Durable Approval Store & HITL Suspension**: Abstract `ApprovalStore` interface (`FileApprovalStore`, `SQLiteApprovalStore`) enabling runtime state suspension (`PAUSED_FOR_APPROVAL`), checkpoint preservation, and CLI/REST resumption (`hitl-resume`) with monotonic sequence continuation.
- **Dynamic Adapter Discovery**: Automatically recognizes and registers agent protocols (`http`, `sse`, `local`, `openai`, `gemini`, `claude`, `grok`, `ollama`) via the `AgentAdapterRegistry` with lazy dynamic imports.
- **Modern Streaming Support (SSE)**: Built-in support for `text/event-stream` agents, with automated chunk accumulation and JSON normalization.
- **Flight Recorder (`run.jsonl`)**: Captures every state transition, tool call, and agent response in a deterministic, append-only log with intrinsically fail-closed persistence in certification mode.
- **Centralized LLM Resilience & Error Classifier**: Domain-specific error classification (`LLMRateLimitError`, `LLMQuotaExceededError`, `LLMTransientError`) and full-jitter exponential backoff retry harness (`execute_with_resilience`).
- **Dedicated Acceptance Testing Layer**: Comprehensive schema-driven acceptance suite (`tests/acceptance/`) paired with the zero-tolerance CI release gate (`tools/ci/acceptance_gate.py`).
- **State-aware sandbox**: Declarative state transitions and isolated dictionary branches. Physical simulator resources reject checkpoint/fork/replay; dictionary rollback does not restore databases, repositories, browsers or host processes.
- **Asymmetric Trust Protocol (ED25519 & Hybrid PQC)**: Integrated cryptographic verification for detached envelopes, pure RFC 8785 JSON Canonicalization Scheme (JCS), and mandatory external trust roots.
- **NIST AI-100-1 Trustworthiness Alignment**: Standardized scoring based on the Weighted Severity Model (WSM) across 7 critical AI dimensions, aligned with **NIST AI RMF principles**.

## 2. Security & Compliance (Hardened)

Enterprise-grade protection and regulatory audit tools.
- **Three-Pillar Authentication Architecture**: Persistent zero-config bootstrap key onboarding (`.aes/keys/bootstrap.key`), authenticated access to protected scenario/run reads, sliding-window IP rate limiting (10 attempts/min on `/api/auth/login`), secure session cookie flags (`HttpOnly`, `SameSite=Lax`), and production fail-fast enforcement.
- **Simulator execution profiles**: Offline by default; external effects require administrator opt-in. Terminal calls require an isolated provider or explicit trusted-host execution. The built-in subprocess provider does not contain untrusted commands. See [profiles](/extender/pluggable-simulators-triage/#execution-profiles-and-supported-state-operations).
- **Shell Metacharacter Filtering**: Multi-layered defense against command injection in tool parameters.
- **Credential Stripping**: Automated logic to strip sensitive keys from metadata before trace signing.
- **In-Archive Direct ZIP Verification**: Verifies internal bundle byte streams directly without disk extraction, enforcing strict path traversal guards (`..`, absolute paths, drive prefixes).
- **Tamper-evident audit logs**: Cryptographically sealed event streaming. OSS local storage is logically sealed; physical WORM retention requires an external ArtifactStore.
- **Enterprise Identity & PBAC**: Extender-ready provider pattern with support for SSO and granular permission nodes.

## 3. Semantic Bridge & Drift Management

Closing the loop between production behavior and evaluation rigor.
- **Import Drift**: CLI utility to convert production JSONL traces into editable AES scaffolds; add meaningful assertions before using them as regression cases.
- **AES (Agent Eval Specification)**: A portable, YAML/JSON-based benchmark format for sharing and versioning complex agentic tasks.
- **Adversarial Mutation Engine**: Uses a 14-value formal MutationVector vocabulary, including `time` (not `temporal`); installed executable providers determine available vectors, catalog size and delivery capabilities. Generates variants with strict Draft-07 schema compliance (preserving `failure_policy` string enum and safe `metadata.name` updates), and authoritative schema/lint checks before CLI/API persistence. Generation-only template edits do not prove runtime stress delivery. Invocation-local seeds and provider versions determine canonical variant identity; see [mutation generation](/evaluator/mutation-generation/).
- **Algebraic Mutation Combinators**: Compose complex mutation pipelines using functional primitives (`sequence`, `repeat`, `probability`, `after_event`, `before_commit`, `between_steps`). Core `concurrent` delivery is reserved and raises UnsupportedMutationError; inspect catalog capability metadata before execution.

## 4. Ecosystem & Framework Adapters

First-class, zero-touch support for leading AI agent frameworks and LLM transports.
- **4-Tier Packaging Architecture**: Clean separation between core runtime (`agentv`), direct provider SDKs (`provider-gemini`), framework substrates (`framework-langchain`, `framework-langgraph`, `framework-ag2`, `framework-crewai`), and LangChain provider integrations (`langchain-*`).
- **Lazy Adapter Imports**: Adapter modules dynamic load framework dependencies at execution time, ensuring zero startup penalty or top-level import conflicts.
- **Direct Zero-SDK REST Transports**: Native high-throughput `aiohttp` HTTP transports for OpenAI, Anthropic, Grok, and Ollama endpoints without external client dependencies.
- **Google GenAI Direct SDK**: Official support for Gemini 2.5 and Gemini 3.7 Flash via the `google-genai` SDK and `gemini://` URI handler.
- **LangGraph 1.2.24 & AG2 / AutoGen**: Seamless integration for chain-of-thought, state-graph, and multi-agent systems.
- **OpenTelemetry 1.45.2**: High-fidelity observability baseline for all internal signals and events.
- **Ollama**: Local-first evaluation for private or air-gapped environments.

## 5. Research & Performance Metrics

Scientific-grade measurement of agent capabilities.
- **Robust Semantic Judging (Luna-Judge)**: Industrial LLM-as-Judge layer with automated regex-based score extraction, reasoning-aware parsing, and fallback Jaccard similarity heuristics.
- **Scientific Pass Rate Metrics (Pass@k)**: Provides high-fidelity success measurement across multiple evaluation attempts.
- **Pass-Rate Regression Trend Analysis** (`trend`): OLS linear regression over a trailing window of sequential runs to detect performance degradation over time. Integrates with CI via `--exit-on-regression`.
- **Grounding Coverage**: Heatmaps visualizing tool and knowledge-base utilization within scenarios.
- **Cost/Latency Analytics**: P95 latency monitoring and precise token-based costing.

## 6. Visual Suite & Standalone Reporting

Professional-grade dashboards and debugging tools.
- **Standalone HTML Reports**: Single-file, CSS-embedded reports designed for sharing via email or Slack without external dependencies.
- **HuggingFace Mirroring**: One-click dataset export (`--push-hf`) for community benchmark sharing.
- **Failure Taxonomy**: Automated classification of failures into a stratified, NIST-aligned failure hierarchy.
- **Interactive Trajectory Map**: Visual timeline in the Visual Debugger visualizing agent decision paths.

## 7. Developer Experience (`agentv`)

Diagnostics and maintenance utilities for the engineer.
- **Quickstart Workflow**: 60-second end-to-end evaluation flow including agent execution and authoritative verification report generation.
- **Interactive Contributor Wizard**: CLI (`contribute`) for building and submitting scenarios.
- **Harness Doctor**: Self-diagnostic tool to verify environment health and dependency status.
- **Scenario Scaffold**: Markdown-to-AES conversion (`spec-to-eval`) using local LLMs.
- **Trace Replay**: Step-by-step terminal playback of previous runs.
