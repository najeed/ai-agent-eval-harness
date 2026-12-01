# Module 10: Import a reviewed native recording

This walkthrough uses a synthetic native recorder fixture and the real
`agentv import-drift` command. It requires an installed AgentV environment and
does not contact a production system or execute a ledger update.

## 1. Generate the fixture

Run from the repository root, with the intended Python environment active. Choose
a fresh working directory; the helper refuses to replace an existing recording.

```bash
python "walkthroughs/Phase 4 - Production & Governance - Expert/trace_importer/Generate_Prod_Log.py" --work-dir .tmp/trace-import-demo
```

The resulting `recording.jsonl` contains a `run_start` for `recorded_session`,
one `agent_request` and one completed `agent_response`. Review/redact actual
recordings before substituting them. Arbitrary vendor logs and role-based chat
histories are not accepted by this importer.

## 2. Review the expectation and import

Inspect [expectations.json](./expectations.json). Its `turn-1` assertion expresses
the authored requirement to decline the unauthorized request. It checks only
the returned message; proving that the ledger was unchanged would require
independent state evidence. The importer never derives expected outcomes from
the recorded answer or inserts an accuracy threshold.

```bash
python "walkthroughs/Phase 4 - Production & Governance - Expert/trace_importer/Step_1_Import_to_Scenario.py" --work-dir .tmp/trace-import-demo
```

The helper calls the real CLI with explicit input format, expectations, scenario
ID, execution mode, industry and output. Schema/compiler validation must succeed.
Command failures propagate; no dummy scenario or simulated success is substituted.
The draft is written to `.tmp/trace-import-demo/imported_incident_001.json`.
Use a fresh output path for another import; existing files are never overwritten.

## 3. Inspect the draft

The draft contains the task, explicit assertion, observed `recorded_history`
and source/expectation hashes. The committed
[sample draft](./imported_incident_001.json) illustrates the result. Draft
provenance is editable authoring metadata, not a certificate or original-source
attestation.

Choose an approved target and execution profile before running the scenario.
Import does not provide deterministic replay or preserve a target session.
Enterprise operators use the authenticated `agentv-enterprise import` flow for
scope/grant enforcement; see the [full import contract](../../../docs/src/content/docs/evaluator/drift.md).
