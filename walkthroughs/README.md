# Aethelgard executable walkthroughs

Aethelgard's customer-service agent must resolve a disputed transaction. Prove that the correct account was credited, break the agent, inspect the evidence and enforce the release decision.

Businesses, accounts and the deterministic reference agent are fictional tutorial fixtures. Ledger operations, Runtime assertions, signatures, certification, approvals and exit codes execute for real. The core path requires no LLM or remote service. PQC runs locally through `cryptography`; CycleCore is an **optional third-party provider (3PP)**.

## Install and run

Use Python 3.12 or later. From the repository root:

```powershell
python -m venv .walkthrough-venv
.walkthrough-venv/Scripts/python.exe -m pip install .
.walkthrough-venv/Scripts/python.exe walkthroughs/run.py first --work-dir scratch/my-first-verified-agent
```

On Linux/macOS, use `.walkthrough-venv/bin/python`. Use the installed environment's Python for every command below. Helpers propagate that interpreter to subprocesses. These source-based guides are not installed package data; retain the checkout.

Choose a **new output directory** each time. Existing directories are refused. Synthetic ledger data, local development keys, approval stores, configuration and results stay there. Core subprocesses do not inherit repository `.env`, external credentials or Runtime configuration overrides. The reference program is trusted tutorial code, not a general sandbox for hostile local code.

## Learning journey

| Phase | Accomplishment | Guide |
| --- | --- | --- |
| 1 | Execute a credit, inspect state and verify evidence | [My first verified agent](01-first-verified-agent/README.md) |
| 2 | Reject a lying agent, execute mutations and test policy boundaries | [Break before deployment](02-break-before-deployment/README.md) |
| 3 | Observe bounded retries, exhaustion and durable approvals | [Complex business workflows](03-complex-business-workflows/README.md) |
| 4 | Certify evidence, reject tampering and gate a release | [Certify and release](04-certify-and-release/README.md) |

Run [local PQC verification](04-certify-and-release/post-quantum-verification/README.md) without credentials, or explicitly select optional CycleCore with its provider prerequisites. [Specialist tracks](specialist-tracks/README.md) cover independent agents, replay, adapters, packs, extraction, translation, actual judges and explicit label review. [Capabilities and migration](CAPABILITIES.md) lists exact interfaces and limitations.

No score is promised in advance. The runner checks observed Runtime decisions against the deliberately constructed exercise and reads actual ledger state. Unexpected results fail; command logs remain available for diagnosis.

## Folder disposition

The numbered folders are the core curriculum. Public guide directories use lowercase, hyphenated names. The four old phase directories and their withdrawn entry points have been removed; there is one supported syllabus.

| Path | Purpose |
| --- | --- |
| `01-first-verified-agent/` | **Keep**: phase 1. |
| `02-break-before-deployment/` | **Keep**: phase 2. |
| `03-complex-business-workflows/` | **Keep**: phase 3, including its optional multi-agent and replay guides. Specialist navigation links to those guides; they are not duplicated. |
| `04-certify-and-release/` | **Keep**: phase 4, including `post-quantum-verification/`. Local `cryptography` is the default PQC path; CycleCore is optional 3PP. |
| `specialist-tracks/` | **Keep**: optional integrations and calibration outside the core sequence. |
| `support/`, `tests/` and root Python helpers | **Keep**: shared implementation, test coverage and command entry points; these are not extra learning phases. |
| `specialist-tracks/trace-importer/` | **Keep**: the retained native recording importer, relocated from the removed legacy curriculum. |
| `__pycache__/` | Generated cache, not curriculum or source to retain. |

The manifest and smoke runner check this structure, documented commands and local links. Superseded demonstrations and stories remain in Git history. The current guides retain the Aethelgard business context; retired implementations are not shipped alongside them.

## Inspect the Console

If `ui/visual-console/dist/index.html` is absent, build the existing frontend:

```powershell
npm --prefix ui/visual-console ci
npm --prefix ui/visual-console run build
python walkthroughs/browse_console.py --work-dir scratch/my-first-verified-agent --ui-dist ui/visual-console/dist
```

The helper serves the real Console on loopback against this run store. Authenticate with the local development key in the displayed private file. Open **Runs & Reports**, select the run ID from `summary.json`, and inspect assertions, state evidence, trace and certificate. `/debugger` supports trace exploration. Python installation alone does not provide built UI assets. Browser inspection and learner duration are manual steps, not claimed automated results.

## Acceptance checks

```powershell
python walkthroughs/smoke.py --work-dir scratch/walkthrough-smoke
```

The [exercise manifest](manifest.json) drives actual core runs, positive and negative paths, agent-outage propagation, invalid-schema rejection, output-reuse refusal and local Markdown target checks. Child paths contain spaces. Fresh logs and `acceptance.json` go to your output directory. Failed checks return nonzero. Local PQC runs in the core suite. Optional CycleCore is reported separately and never counted as a passed live-provider test without execution.

The previous 24 simulated modules and their retirement shims have been removed. The honest trace importer is retained under `specialist-tracks/trace-importer/`. This narrower curriculum claims no blanket OS isolation, NIST compliance, universal judge threshold or commercial model ranking.
