# Diagnose from failure evidence

```powershell
python walkthroughs/specialists.py diagnose --source-work "scratch/walkthrough-smoke/wrong-account with spaces" --work-dir scratch/diagnosis
```

`diagnosis-results.json` contains actual failed terminal assertions with oracle IDs, expected/observed values, trace sequence and source hash. Runtime's actual trace reconstruction and triage APIs also execute. A successful input run reports no failed terminal assertions rather than an unconditional breach.

The classification is limited to the observed assertion failure. Model-versus-code causation remains unresolved; no random taxonomy, arbitrary attribution cutoff or unconfigured severity is supplied. Additional controlled experiments and business impact policy are prerequisites for those stronger conclusions.
