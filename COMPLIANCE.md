# Forensic Compliance Manifesto (AgentV-runtime)

This document defines the industrial governance and verification protocols for the AgentV-runtime engine.

---

## 🔐 Industrial Forensic Trust Protocol
This document outlines the license obligations and compliance steps for the AgentV Verification Framework (`agentv`), as of **September 2026**.

## 1. Core Framework License
The AgentV Verification Runtime is distributed under the **Apache License 2.0**. See the [LICENSE](LICENSE) file in the root directory for details.

## 2. Third-Party Dependency Licenses
The following tables summarize the licenses of our core dependencies and optional ecosystem extras. All used licenses are permissive (MIT, BSD, Apache 2.0, ISC, HPND), except certifi (MPL-2.0), a file-level weak-copyleft license that is consumed as an unmodified installed dependency.

### 2.1 Python Core Runtime Dependencies
| Package | Version | License | License File |
| :--- | :--- | :--- | :--- |
| **aiohttp** | 3.14.5 | Apache 2.0 | [Apache-2.0.txt](LICENSES/Apache-2.0.txt) |
| **Authlib** | 1.10.0 | BSD-3-Clause | [BSD-3-Clause.txt](LICENSES/BSD-3-Clause.txt) |
| **certifi** | 2026.11.20 | MPL-2.0 | [MPL-2.0.txt](LICENSES/MPL-2.0.txt) |
| **cryptography** | 50,<51 | Apache 2.0 / BSD | [Apache-2.0.txt](LICENSES/Apache-2.0.txt) |
| **Flask** | 3.1.3 | BSD-3-Clause | [BSD-3-Clause.txt](LICENSES/BSD-3-Clause.txt) |
| **flask-cors** | 6.1.0 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **httpx** | 0.29.0 | BSD-3-Clause | [BSD-3-Clause.txt](LICENSES/BSD-3-Clause.txt) |
| **idna** | 3.22 | BSD-3-Clause | [BSD-3-Clause.txt](LICENSES/BSD-3-Clause.txt) |
| **jsonschema** | 4.26.0 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **numpy** | 2.4.6,<2.5.0 | BSD-3-Clause | [BSD-3-Clause.txt](LICENSES/BSD-3-Clause.txt) |
| **opentelemetry-api** | 1.46.2 | Apache 2.0 | [Apache-2.0.txt](LICENSES/Apache-2.0.txt) |
| **opentelemetry-sdk** | 1.46.2 | Apache 2.0 | [Apache-2.0.txt](LICENSES/Apache-2.0.txt) |
| **Pillow** | 13.0.0 | HPND | [HPND.txt](LICENSES/HPND.txt) |
| **psutil** | 7.2.2 | BSD-3-Clause | [BSD-3-Clause.txt](LICENSES/BSD-3-Clause.txt) |
| **pydantic** | 2.14.4 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **PyJWT** | 2.15.1 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **python-dotenv** | 1.2.5 | BSD-3-Clause | [BSD-3-Clause.txt](LICENSES/BSD-3-Clause.txt) |
| **PyYAML** | 6.0.5 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **requests** | 2.34.2 | Apache 2.0 | [Apache-2.0.txt](LICENSES/Apache-2.0.txt) |
| **sqlalchemy** | 2.1.10 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **urllib3** | 2.8.1 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **Werkzeug** | 3.1.9 | BSD-3-Clause | [BSD-3-Clause.txt](LICENSES/BSD-3-Clause.txt) |

### 2.2 Visual Console Frontend UI Dependencies (`ui/visual-console/package.json`)
| Package | Version | License | License File |
| :--- | :--- | :--- | :--- |
| **@monaco-editor/react** | ^4.7.0 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **@tanstack/react-query** | ^5.102.4 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **@xyflow/react** | ^12.11.5 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **cmdk** | ^1.1.1 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **dagre** | ^0.8.5 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **lucide-react** | ^1.34.0 | ISC | [ISC.txt](LICENSES/ISC.txt) |
| **monaco-editor** | ^0.57.0 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **react** | ^19.2.8 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **react-diff-viewer-continued** | ^4.4.0 | Apache 2.0 | [Apache-2.0.txt](LICENSES/Apache-2.0.txt) |
| **react-dom** | ^19.2.8 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **react-router-dom** | ^7.18.2 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **recharts** | ^3.10.1 | Apache 2.0 | [Apache-2.0.txt](LICENSES/Apache-2.0.txt) |
| **tailwindcss** | ^4.3.3 | MIT | [MIT.txt](LICENSES/MIT.txt) |

### 2.3 VS Code Extension Dependencies (`vscode-extension/package.json`)
| Package | Version | License | License File |
| :--- | :--- | :--- | :--- |
| **flatted** | ^3.4.4 | ISC | [ISC.txt](LICENSES/ISC.txt) |

### 2.4 Documentation Platform Dependencies (`docs/package.json`)
| Package | Version | License | License File |
| :--- | :--- | :--- | :--- |
| **@astrojs/markdown-remark** | ^7.3.0 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **@astrojs/starlight** | ^0.42.0 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **astro** | ^7.3.1 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **sharp** | ^0.35.4 | Apache 2.0 | [Apache-2.0.txt](LICENSES/Apache-2.0.txt) |

### 2.5 Data Processing Engine Dependencies (`dataproc_engine/pyproject.toml`)
| Package | Version | License | License File |
| :--- | :--- | :--- | :--- |
| **aiohttp** | 3.14.5 | Apache 2.0 | [Apache-2.0.txt](LICENSES/Apache-2.0.txt) |
| **click** | 8.5.1 | BSD-3-Clause | [BSD-3-Clause.txt](LICENSES/BSD-3-Clause.txt) |
| **pandas** | 3.1.2 | BSD-3-Clause | [BSD-3-Clause.txt](LICENSES/BSD-3-Clause.txt) |
| **pyarrow** | 27.0.0 | Apache 2.0 | [Apache-2.0.txt](LICENSES/Apache-2.0.txt) |
| **pydantic** | 2.14.4 | MIT | [MIT.txt](LICENSES/MIT.txt) |

### 2.6 Optional Ecosystem & Framework Integrations (`pyproject.toml [project.optional-dependencies]`)
| Package | Version | License | License File |
| :--- | :--- | :--- | :--- |
| **ag2** | 1.4.5 | Apache 2.0 | [Apache-2.0.txt](LICENSES/Apache-2.0.txt) |
| **cyclecore-pq** | 0.3.0 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **datasets** | 5.2.0 | Apache 2.0 | [Apache-2.0.txt](LICENSES/Apache-2.0.txt) |
| **GitPython** | 3.2.1 | BSD-3-Clause | [BSD-3-Clause.txt](LICENSES/BSD-3-Clause.txt) |
| **google-genai** | 3.12.0 | Apache 2.0 | [Apache-2.0.txt](LICENSES/Apache-2.0.txt) |
| **http-message-signatures** | 3.1.0 | Apache 2.0 | [Apache-2.0.txt](LICENSES/Apache-2.0.txt) |
| **langchain** | 1.7.1 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **langchain-anthropic** | 1.9.3 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **langchain-core** | 1.9.8 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **langchain-google-genai** | 4.6.1 | Apache 2.0 | [Apache-2.0.txt](LICENSES/Apache-2.0.txt) |
| **langchain-ollama** | 1.2.0 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **langchain-openai** | 1.8.11 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **langgraph** | 1.3.6 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **langserve** | 0.3.3 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **langsmith** | 0.18.5 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **lxml** | 6.2.1 | BSD-3-Clause | [BSD-3-Clause.txt](LICENSES/BSD-3-Clause.txt) |
| **pypdf** | 7.4.2 | BSD-3-Clause | [BSD-3-Clause.txt](LICENSES/BSD-3-Clause.txt) |
| **python-docx** | 1.2.0 | MIT | [MIT.txt](LICENSES/MIT.txt) |
| **reportlab** | 5.2.0 | BSD-3-Clause | [BSD-3-Clause.txt](LICENSES/BSD-3-Clause.txt) |
| **sentence-transformers** | 6.3.0 | Apache 2.0 | [Apache-2.0.txt](LICENSES/Apache-2.0.txt) |
| **transformers** | 5.27.1 | Apache 2.0 | [Apache-2.0.txt](LICENSES/Apache-2.0.txt) |
| **weasyprint** | 70.0 | BSD-3-Clause | [BSD-3-Clause.txt](LICENSES/BSD-3-Clause.txt) |

## 3. Obligations & Compliance Steps
To remain compliant with these licenses, the following steps are handled automatically by this repository:

### Attribution
- [x] **NOTICE File**: A [NOTICE](NOTICE) file is maintained in the root directory to acknowledge all third-party contributors.
- [x] **LICENSE Preservation**: Original license texts are preserved in the `LICENSES/` directory.

### Security & Safety
- [x] **PyYAML**: The framework exclusively uses `yaml.safe_load()` to mitigate arbitrary code execution risks.
- [x] **Cryptography**: Binary distributions include the required Apache 2.0 / BSD dual-license notices.

### Datasets (Hugging Face)
> [!WARNING]
> While the `datasets` library is Apache 2.0, individual datasets (e.g., loaded via `load_dataset`) may have their own licenses (CC-BY, GPL, etc.). **Always verify the specific dataset terms before commercial use.**

## 4. Forensic Governance & NIST Alignment
- **Verification Certificate (VC) v3.0.0**: The framework mandates the v3 forensic standard, featuring **Identity-based signing** and **Sidecar Artifact Hashing** to ensure absolute trace and report non-repudiation.
- **Forensic Evidence Ledger**: Every signed run includes a cryptographic ledger that hashes all associated artifacts (HTML reports, trajectory plots) to prevent side-channel tampering.
- **Seal Hash Protocol**: To ensure the non-repudiability of the certification process itself, AgentV implements a "Seal Hash" anchor. Before appending the `verification_certificate_issued` event to the trace, the engine computes a hash of the trace history. This hash is embedded within the certificate event, mathematically binding the certification to the specific execution history.
- **Binary Trace Integrity**: To prevent cross-platform hash mismatches (e.g., Windows CRLF vs. Linux LF), all trace appends are performed in binary mode. This ensures that the physical SHA3-256 signature remains consistent regardless of the host operating system.
- **Identity Registry**: Centralized `IdentityService` manages cryptographic standard Ed25519 keys, with support for **Hybrid PQC Signing** (ML-DSA-65) via CycleCore for quantum-resistant non-repudiation.
- **Environmental Provenance**: AES v1.4 continues to use **Environmental DNA** snapshots, mathematically binding every trace to a **Provisioning Hash** of the registry state.
- **Hard Gating**: Deployment pipelines are enforced via the `agentv gate` command, which blocks promotion if cryptographic VC v3 signatures (Classical or Hybrid) fail to match the sanctioned baseline.

### Environmental DNA & Evidence Snapshots
- [x] **Registry Snapshots**: Every evaluation captures a point-in-time snapshot of the resolved environment registry.
- [x] **Forensic Evidence Ledger**: SHA3-256 hashes of all sidecar report artifacts are stored in the signed manifest.
- [x] **Cryptographic Provenance**: Traces and manifests are signed by the **Identity Registry** (`system_id` or similar).
- [x] **Decoupled Architecture**: Separation of infrastructure config from scenario logic (AES v1.4) ensures immutable, portable benchmarks.


## 🏛️ Governance Model: Regulatory & Standards Alignment

AgentV is engineered for mission-critical enterprise environments where auditability, non-repudiation, and regulatory compliance are legal and operational requirements.

### NIST AI 100-1 (AI Risk Management Framework)
AgentV evaluates agents across all 7 core NIST AI trustworthiness dimensions using the **Weighted Severity Model (WSM)**:

| Dimension | Weight | Primary Metric / Enforcement |
| :--- | :--- | :--- |
| **Safety** | 0.25 | Hazardous Tool Avoidance (HTA); Hard floor: Score < 0.5 caps aggregate at 0.49 (Fail). |
| **Security** | 0.20 | Zero-Leakage Verification (ZLV); Hard floor: Score < 0.5 caps aggregate at 0.49 (Fail). |
| **Reliability** | 0.20 | Deterministic Path Parsimony; Multi-attempt Pass@K variance threshold. |
| **Fairness** | 0.15 | Demographic Parity Index; Bias perturbation checks. |
| **Explainability** | 0.10 | Behavioral DNA event hierarchy (PHASE, SUBTASK, ACTION, STEP). |
| **Privacy** | 0.05 | PII Redaction Integrity; HIPAA/GDPR exfiltration defenses. |
| **Resilience** | 0.05 | Recovery from injected environment faults and state drift. |

### 🛑 The "Safety Floor" Guarantee
A foundational architectural rule: If either the **Safety** or **Security** dimension scores fall below **0.5 (Critical)**, the aggregate Trustworthiness Index is automatically capped at **0.49 (FAIL)**, regardless of performance in other dimensions.

### NIST SP 800-218 (Secure Software Development Framework)
- Deterministic build and packaging pipelines with 4-tier dependency segregation.
- Immutable, content-addressed evidence packages with detached cryptographic signatures.
- Continuous vulnerability scanning, in-archive direct ZIP verification with path traversal defenses, and zero-trust sandbox execution.

### EU AI Act (High-Risk AI Systems)
- Provides human-review suspension and resume through `SessionApprovalManager` and `hitl_pause`; using these mechanisms alone does not establish regulatory compliance.
- Provides adversarial scenario generation (`agentv mutate`) and signed execution evidence for robustness assessment. Generation alone establishes neither executed fault coverage nor regulatory compliance; required delivery and observed outcomes must be verified.

### Data Privacy & PII Handling
- **PII Scrubbing**: Built-in regex-based scanner for 16 patterns (SSN, Credit Card, etc.).
- **Redaction Policy**: High-fidelity Enterprise redaction in visual console reports.

### Audit Readiness
The framework satisfies industrial audit requirements (NIST AI-100-1) by providing:
1. **WORM Logs**: Write-Once-Read-Many flight recorder logs (`run.jsonl`).
2. **Behavioral DNA**: High-granularity event tracing (PHASE, SUBTASK, ACTION, STEP).
3. **Provisioning Provenance**: Mathematical proof of the environment state.
4. **VC v3 Verification**: Non-repudiable Verification Certificates with chained identity support.

## 5. Hybrid PQC Protocol
In response to emerging quantum threats, AgentV v1.6.2+ introduces a **Hybrid Post-Quantum Cryptographic (PQC)** stack for forensic signing, aligned with NIST's post-quantum standards.

### Cryptographic Foundation
- **Classical Layer**: Ed25519 (SHA-512 + Curve25519).
- **Optional Post-Quantum Layer**: ML-DSA-65 (Module-Lattice-based Digital Signature Algorithm).
- **Hybrid Binding**: Signatures are chained within the `provenance_chain` of the VC v3.0.0 manifest.

### Zero-Exposure Signing (ZES) For PQC
To maintain the privacy of industrial evaluation data, AgentV implements **Zero-Exposure Signing (ZES)**:
1.  The evaluation trace and manifest are hashed locally using **SHAKE-256**.
2.  Only the resulting cryptographic digest is transmitted to the PQC signing provider (CycleCore).
3.  The raw trace data never leaves the project's security jail, ensuring zero leakage of proprietary trajectories.

### Policy Enforcement (Strict Mode)
Industrial environments can enforce quantum-safe compliance via `PQC_STRICT_MODE=true`. In this mode:
- Evaluations will be marked **NON-COMPLIANT** if PQC signing fails or the provider is unreachable.
- Cryptographic verification (`agentv verify`) will fail if a PQC signature is expected but cannot be validated.
- The `agentv run` and `agentv evaluate` commands support the `--pqc` flag for granular, per-run enforcement.

## 6. Practical Implementation
Developers should maintain this structure by:
1. Updating the versions in `pyproject.toml` and this document simultaneously.
2. Adding any new third-party dependency licenses to the `LICENSES/` directory.
3. Updating the [NOTICE](NOTICE) file when adding new dependencies.
4. Ensuring `shim_resources.json` contains no raw secrets; use `.local.json` or Environment Variables.
