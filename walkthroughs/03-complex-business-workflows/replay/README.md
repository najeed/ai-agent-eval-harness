# Verified deterministic evidence replay

Replay a previously certified run from the [core smoke suite](../../README.md#acceptance-checks):

```powershell
python walkthroughs/specialists.py replay --source-work "scratch/walkthrough-smoke/first with spaces" --work-dir scratch/replayed-evidence
```

The helper independently verifies the source bundle using its separate public-key trust directory. Tampered bytes must fail before reconstruction. It then runs the actual `reconstruct_results_from_events` API twice, compares complete serialized projections and records their digest. It also invokes the real `agentv replay` command against the source run provider and includes the signed terminal business-state assertions.

`replay-results.json` binds the reconstructed results to the exact source trace hash. This is deterministic **evidence reconstruction** and state-assertion inspection. It does not reexecute an agent, restore a production system, guarantee deterministic model behavior or convert a native recording import into certified evidence. Keep that distinction when adapting the [trace importer](<../../Phase 4 - Production & Governance - Expert/trace_importer/README.md>).
