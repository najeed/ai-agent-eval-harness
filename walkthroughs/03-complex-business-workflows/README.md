# Verify complex business workflows

Aethelgard reviews a high-value dispute before changing the ledger. Distinguish completed work, bounded waiting and authorized continuation.

```powershell
python walkthroughs/run.py loops --work-dir scratch/review-loop
python walkthroughs/run.py exhaustion --work-dir scratch/exhausted-review
python walkthroughs/run.py hitl-approve --work-dir scratch/approved-dispute
python walkthroughs/run.py hitl-reject --work-dir scratch/rejected-dispute
```

The loop fixture performs real review submissions. Pending and accepted are valid intermediate responses. A Runtime retry predicate reads the observed response: pending loops, accepted proceeds to credit. `max_visitations` bounds execution. Exhaustion keeps responding pending; it must stop after two observed visits, leave balances unchanged and fail the gate. `execution-order.mmd` comes from actual records; arrows represent observed event order, not a complete control-flow graph. These are multiple invocations of one deterministic program, not independently evaluated multi-agent identities.

Approval runs until Runtime creates a durable pending request and checkpoint. The first process exits without changing balances. A second process records a scripted decision. Approval resumes the same run through `DefaultRunner` with its owning provider; rejection uses `agentv hitl-resume`. Compare `approval-before.json`, `approval-after.json`, the trace and the single committed credit. The reviewer is a scripted tutorial actor, not an authenticated human.

The API resume path is intentional: the unscoped `hitl-resume` CLI rejected provider ownership during validation. This guide neither changes Runtime nor substitutes an ApprovalStore-only success claim. Persistence across child processes is exercised; host crashes, remote worker migration and authenticated role enforcement are not claimed.

The [native recording importer](<../Phase 4 - Production & Governance - Expert/trace_importer/README.md>) remains available. Its synthetic input becomes an authored draft. Import alone does not establish deterministic replay, independent state verification or certification.

Continue with [independent agents](multi_agent/README.md) and [verified deterministic evidence replay](replay/README.md).

Next, [certify and gate](../04-certify-and-release/README.md).
