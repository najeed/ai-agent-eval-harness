# Independent agents and signed handoffs

Aethelgard separates investigation, payment execution and audit. Run both cases:

```powershell
python walkthroughs/specialists.py multi-agent --work-dir scratch/team
python walkthroughs/specialists.py failed-handoff --work-dir scratch/tampered-team
```

The real `DefaultRunner` uses explicit adapter composition. Its router selects three separate subprocesses: investigator, clerk and auditor. Each has a separately generated signing identity and a recorded PID. The investigator signs the authorization; the clerk verifies it against a pre-pinned investigator public key before changing SQLite state; the auditor verifies the clerk receipt and independently reads balances. These deterministic programs are functional reference agents, not LLMs or staged logs.

Inspect `team-transports.json`, `team-results.json`, `team-scenario.json` and the provider-owned run trace. The positive case must observe three distinct processes, valid signed handoffs and the correct balances. The negative case modifies the authorized account after signing: the clerk must reject the signature, Runtime must fail the workflow, the auditor must not run and balances must remain unchanged.

These are actual process, signature and state boundaries. The fixture does not claim OS isolation between actors, production identities or Enterprise PBAC; the shared local database is an explicit laboratory trust assumption.

Return to [complex workflows](../README.md).
