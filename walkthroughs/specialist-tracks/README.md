# Specialist tracks

Complete the [core journey](../README.md), then run the track needed for your integration.

| Track | Executable guide |
| --- | --- |
| Independent agents and failed coordination | [Signed handoffs across distinct processes](../03-complex-business-workflows/multi_agent/README.md) |
| Verified deterministic evidence replay | [Replay with signature and state-assertion checks](../03-complex-business-workflows/replay/README.md) |
| Local/HTTP/socket adapters and retries | [Consumed multi-target manifest](batch/README.md) |
| Pack installation and archives | [Real local pack lifecycle](packs/README.md) |
| Extraction-to-simulator integration | [Dataproc source through CRM execution](extraction/README.md) |
| PRD translation through execution | [Parse, validate, review and run](translation/README.md) |
| Calibration and judges | [Actual local judge execution and explicit label review](calibration/README.md) |
| Failure diagnosis | [Evidence-backed findings and uncertainty](diagnosis/README.md) |
| Native recording import | [Retained importer](<../Phase 4 - Production & Governance - Expert/trace_importer/README.md>); authored draft, not execution evidence. |
| Optional CycleCore 3PP | [Independent PQC verification and external required-PQC profile](../04-certify-and-release/post_quantum_verification/README.md) |

Commercial rankings remain removed by design. No fabricated performance index or procurement recommendation is restored. Legacy entry points remain retirement shims; their replacements are the guides above.

## Local acceptance

```powershell
python walkthroughs/check_specialist_tracks.py --source-work scratch/walkthrough-smoke --judge-model YOUR_INSTALLED_MODEL --work-dir scratch/specialist-acceptance
```

This executes specialist tracks, real judges, refusal of unreviewed calibration and integrity tests. CycleCore live acceptance requires separate credentials and a trusted key and is not counted as passed by this local runner. No release-automation/CI configuration is installed.
