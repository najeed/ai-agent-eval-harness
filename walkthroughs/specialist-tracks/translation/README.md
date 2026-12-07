# Translate requirements, review assertions and execute

```powershell
python walkthroughs/specialists.py translation --work-dir scratch/translated-dispute
```

A structured dispute PRD passes through the real `agentv spec-to-eval` parser. The generated draft is schema-validated and compiled. The helper reviews its task count and exact response assertion against the explicitly authored requirement, adds independent ledger assertions and records hashes of the PRD, generated draft and approved execution profile.

The generated default LLM consensus is explicitly removed for this deterministic profile. This is a recorded review edit, not a silent fallback. The resulting scenario executes against the functional reference agent and actual local ledger. Its Runtime verdict and independently observed balances must agree.

An assertion-free copy must fail compilation. Inspect `generated.json`, `reviewed.json`, `translation-review.json`, `translation-results.json` and the run trace. Review metadata identifies an agent review, not an authenticated human. This demonstrates supported structured PRD translation, not free-form LLM extraction or arbitrary generated assertions being automatically trustworthy.
