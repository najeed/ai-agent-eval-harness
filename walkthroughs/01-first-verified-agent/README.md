# My first verified agent

Aethelgard owes its customer a credit of 100 fictional units. Execute the credit and verify the business outcome and evidence.

Follow the [installation instructions](../README.md), then run from the repository root:

```powershell
python walkthroughs/run.py first --work-dir scratch/first-agent
```

The helper provisions genuine Ed25519 development identities through `TraceVerifier.generate_key_pair`, pins public keys in `verifier-trust/` **before execution**, validates and compiles a scenario, and invokes `agentv run` using your current interpreter. The deterministic reference agent runs as a real subprocess. It credits the loopback TLS ledger service; Runtime separately observes balances before and after execution. This is a local laboratory, not a production system or general sandbox for untrusted code.

Inspect `state-before.json` and `state-after.json`. The customer starts at 1000 and the other account at 500. The customer must receive the specified credit and the other account must remain unchanged. These expected values are authored business requirements; observed values come from the ledger, not the agent's response.

Read `summary.json` for your actual run ID and command logs. Provider-owned `runs/<run-id>/run.jsonl` contains required assertion outcomes and evaluator finalization. The helper invokes actual `certify`, `verify` and `gate`, exports `bundle/`, and verifies it in another process using the pinned public-key-only trust directory. Tampered bytes and replacement keys must fail. No result comes from an illustrative output fixture.

Open the [Console](../README.md#inspect-the-console) against this work directory. Select your run ID, inspect state assertions and trace, and compare the certificate with the actual balances. GUI inspection and learner duration are manual observations, not pre-recorded results.

Next, [break the agent](../02-break-before-deployment/README.md).
