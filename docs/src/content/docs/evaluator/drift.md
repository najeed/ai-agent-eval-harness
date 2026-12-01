---
title: Drift Management & Edge-Case Triage
description: Ingest real-world behavior and analyze agent failures using the Triage Engine.
---

## Import a reviewed native recording

`import-drift` creates an editable AES draft from a native recording and explicit
reviewed assertions. It accepts a JSON event array (`--format json`) or JSONL
(`--format jsonl`). A recording starts with `run_start` for `recorded_session`,
followed by 1–100 complete `agent_request`/`agent_response` pairs. For example,
save these three lines as `recording.jsonl`:

```jsonl
{"event":"run_start","scenario":"recorded_session","run_id":"capture-1"}
{"event":"agent_request","task":"Confirm setup acceptance"}
{"event":"agent_response","content":{"message":"Setup acceptance completed"}}
```

Review and redact the recording before import. Arbitrary vendor logs, role-based
chat histories and incomplete turns are rejected; no malformed lines are skipped.
Import does not automatically redact content or contact the recorded target.

Save independently reviewed expectations in `expectations.json`:

```json
{"turn-1":[{"target":"message","mode":"exact","expected":"Setup acceptance completed"}]}
```

Provide a nonempty assertion list for every `turn-N`, with no extra or missing
turns. An observed answer does not establish its correctness. For a real test,
choose expectations from the intended requirement; a message check does not
prove an external state change.

From a directory containing those files, run:

```bash
agentv import-drift --input recording.jsonl --format jsonl --expectations expectations.json --scenario-id reviewed-import --execution-mode live --industry telecom --output reviewed-import.json
```

All shown arguments are required. Select `live`, `simulated` or `hybrid`
explicitly. The output must be a new `.json` file in an existing directory;
there is no default output directory and existing files are never overwritten.
The removed `--path` alias is unsupported. Each input and the final draft are
limited to 2 MiB; linked inputs and output paths are rejected.

The draft contains ordered task nodes and edges, your explicit assertions,
observations in `metadata.recorded_history`, and source/expectation hashes in
`metadata.import_provenance`. Core validates both the AES schema and compiled
workflow before publishing. These editable fields are authoring provenance,
not signed evidence or an evaluation verdict. No generic accuracy criterion is
invented and no agent is executed by import.

## Review and execute separately

```bash
agentv aes validate --path reviewed-import.json
agentv lint --path reviewed-import.json
```

Choose an approved target and execution profile before running the draft.
Import does not provide deterministic playback or preserve the original target
session. Core `replay --run-id` displays stored events. Enterprise operators use
`agentv-enterprise import` for authenticated scope/grant checks and
`agentv-enterprise run` for a separately authorized evaluation; the local Core
command does not enroll identities or supply Enterprise admission.

After running a scenario, use `agentv explain --run-id RUN_ID` or the Console to
inspect actual failure evidence. Triage diagnoses provider-owned events and
declared assertions; it does not infer correctness from a nonempty response.
See [failure taxonomy](/evaluator/taxonomy/) and
[state triage](/evaluator/triage-vfs/).
