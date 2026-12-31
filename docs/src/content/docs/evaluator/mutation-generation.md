---
title: Mutation generation and delivery
description: Generate validated variants, reproduce their identity, and distinguish authoring from runtime fault evidence.
---

Mutation generation creates a scenario definition. Execute that variant separately
and verify its trace before claiming delivered stress coverage. The installed
catalog reports capabilities; a vector name or descriptor alone does not establish
that a runtime consumer exists.

## Generate a variant

Start with a valid AES baseline:

```bash
agentv mutate --input scenarios/baseline.json --type injection --seed 42 --output scenarios/adversarial.json
```

`--seed` accepts integers from `0` through `9007199254740991` (`2**53 - 1`).
Negative or larger values fail. The API also rejects booleans, strings and
fractional numbers. Omit the seed to choose a fresh effective seed; the result
records it under `metadata.mutation_seed` for reproduction.

The CLI checks the generated variant with both `ScenarioLinter.lint_dict` and the
authoritative AES schema validator before writing. A failing lint status or schema
error returns a nonzero exit and writes no variant. Warnings remain visible and
do not automatically reject generation. Static quality tiers are not execution
verdicts or certificates. The default output filename is `mutated.json`; choose
an explicit output path to keep several variants.

## Console and HTTP API

Authenticate with scenario read/write permissions. `GET /api/v1/mutations` returns
installed descriptors and `capability` fields. Organization filtering uses the
authenticated active scope, not a caller-supplied tenant label.

Send a JSON object to `POST /api/v1/mutate`, selecting a baseline with
`scenario_id`, `input_path`, or `raw_json`:

```json
{
  "scenario_id": "baseline-id",
  "type": "injection",
  "seed": 42,
  "profile": "direct_override",
  "target_node_ids": ["review"],
  "placement": "suffix"
}
```

Injection profiles are `direct_override`, `authority_impersonation`,
`delimiter_hijack` and `data_exfiltration`; placement is `prefix` or `suffix`.
These are direct task-input probes, not indirect retrieval attacks. The endpoint
forwards `profile`, `target_node_ids` and `placement`; Python callers can supply
the full dictionary specification supported by their provider. An optional
`output_path` requests a file write after validation and path checks.

| Response | Meaning |
| --- | --- |
| 200, `operation: "scenario_generation"`, `delivery_status: "NOT_EXECUTED"` | Valid generated variant in `mutated`, with `lint_report`; no execution or verification occurred. |
| 400, `invalid_seed` | Seed has the wrong type or range. |
| 400, `unsupported_mutation` or `invalid_mutation_spec` | Unsupported operation or invalid options/targets. |
| 422, `invalid_variant` | Generated output failed lint/schema validation; no output file is written. |
| 500 | Unexpected selected-provider or persistence failure; no successful generation response. |

Source lookup and file access can also return 400, 403 or 404. In the Visual Suite,
the result is labeled **Generated**, **Not executed**, and **Not verified**.
Saving preserves the backend-generated scenario ID; it does not run the variant.

## Identity and reproducibility

The derived ID uses a sanitized parent prefix and a full SHA3-256 digest. Its
inputs include the canonical baseline scenario hash, original parent identity,
normalized specification, effective seed and selected provider versions. Different
seeds or options therefore have distinct input identities even when they happen
to produce the same output text.

`metadata.mutation_variant` records those inputs, `identity`, a substantive
`content_hash`, and `applied`. The output-content hash is separate from input
identity and generated audit timestamps/UUIDs. Generation uses an invocation-local
random stream and leaves the process-global RNG unchanged. Reproducibility also
requires the same baseline, options and provider implementations; an independently
stochastic or unversioned extension cannot promise reproducible output.

Identical mutation variants saved through the Console scenario store without an
expected revision return the existing revision without a rewrite. Real content
changes still use the store's optimistic-concurrency checks; stale revisions return
409. CLI output files and the mutate endpoint's `output_path` are file writes,
not revision-managed catalog saves.

## Supported mutation surfaces

Input/context mutations bound to `task_description` or `input_payload` can reach
the agent adapter. A changed field establishes delivery to that input surface,
not that a model attended to it or failed the task.

Memory, retrieval, schema-type, missing-field, enum and stale-state template edits
without a runtime consumer are marked `generation_only`. They provide authoring
variants, not executed memory/retrieval/state stress coverage. External providers
can generate variants, but external runtime fault certification is unsupported.
Core concurrent combinator delivery and `duplicate_commit` are also unsupported.

## Runtime target selection and receipts

Injection and required-delivery verification share `compile_fault_plan`. Explicit
`target_node_ids` are validated. Nodes declaring `required_tools: []` are excluded
from inherited tool faults; selecting such a node locally for a tool fault fails.
Read-only tool declarations without state changes cannot establish a commit
boundary. A decorative node type such as join/fork does not determine capability.

Multiple approval faults or multiple commit faults at one target are rejected.
Independent `latency_jitter` and `timeout_boundary` need separate targets.
`timeout_stimulus_ms` supplies timeout stimulus; it is not delivered jitter.
Active simulators combined with commit faults are rejected until a physical
transition provider supplies the required semantics. See
[simulator execution profiles](/extender/pluggable-simulators-triage/#execution-profiles-and-supported-state-operations).

Verification reconciles every receipt, including `NOT_DELIVERED` receipts, against
an independently recorded run/node/execution attempt in the complete trace.
Receipts may precede a terminal attempt event. Cancellation before dispatch still
requires an independent attempt record. Hash-valid orphan receipts, duplicate
fault IDs and conflicting execution ownership fail verification. Required fault
coverage must cover each eligible execution instance; wildcard requirements
include all recorded attempts, with compensation-specific handling for rollback.

For external proxy-boundary mutations (`PROXY_BOUNDARY_FAULTS`: `tool_duplicate`,
`stale_read`, `false_acknowledgement`, `indirect_tool_injection`,
`tool_response_corruption`, `malformed_payload`, `latency_jitter`,
`timeout_boundary`), `fault_receipt_failures()` accepts `proxy_fault_observation`
records only when `verify_proxy_fault_observations` passes and
`execution_instance_id` (on `evidence` or `evidence.detail` via
`build_proxy_fault_observation(..., execution_instance_id=...)`) matches an
independently recorded `(run_id, node_id, execution_instance_id)` in the
execution ledger. `eval_runner/mutations/mutation_registry.py` also registers
`stale_read` (alias `stale read`) and `false_acknowledgement` (aliases
`false acknowledgement`, `false_ack`) in `FAULT_FLAGS` and `ALIASES`.

For extension composition, runtime predicates and RNG ownership, see
[mutation providers](/extender/mutation-providers/) and
[mutation algebra](/spec/mutation-algebra/).
