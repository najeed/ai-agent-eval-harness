# Multi-protocol execution and measured retries

```powershell
python walkthroughs/specialists.py batch --work-dir scratch/protocol-batch
```

The helper writes and consumes `targets.json`, a documented tutorial manifest, then dispatches its entries through actual Runtime local, HTTP and socket adapters. Each endpoint computes an arithmetic answer from its request; none returns a canned success regardless of task. Results include measured latency, actual responses and transport observations.

The HTTP fixture returns a real 503 on the first request. An explicitly idempotent request is retried once and succeeds. An unmarked POST must fail without an automatic retry even when two attempts are requested. `batch-results.json` verifies the observed HTTP status sequence and all calculated answers.

This manifest belongs to the tutorial's adapter composition; it is not an undocumented `agentv evaluate` manifest flag. The exercise neither invents concurrent throughput figures nor assumes every transport supports the same retry semantics.
