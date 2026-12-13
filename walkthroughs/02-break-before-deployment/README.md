# Break the agent before deployment

The agent reports success, but Aethelgard discovers the credit reached another account. A response assertion alone cannot distinguish this failure.

```powershell
python walkthroughs/run.py wrong-account --work-dir scratch/wrong-account
python walkthroughs/run.py mutation --work-dir scratch/mutation
python walkthroughs/run.py controls --work-dir scratch/controls
```

The first command selects a deliberately faulty reference-agent variant. Its success text matches the correct agent's while its real ledger operation credits `other`. Runtime state-parity assertions must fail and the release gate must return 1. The outer exercise returns zero only after observing the expected failure and wrong-account state. Authority assertions may wait about 30 seconds for state settlement; this is Runtime behavior, not printed retry logs.

Mutation executes a baseline and a CLI-generated ambiguity mutation against fresh ledgers with the same reference agent. Inspect `baseline/`, `mutated-scenario.json` and the observed score delta in `summary.json`. A zero delta is legitimate: not every mutation breaks an agent. Changed input text alone is not proof of business failure.

The CLI generation step validates schema/lint before writing; it does not execute
or verify the variant. The walkthrough then runs baseline and variant separately.
Generation without an explicit seed records its chosen effective seed in
`metadata.mutation_seed`; retain it together with the baseline hash, options and
provider versions to reproduce the variant. Use the backend-derived ID unchanged.
See [generation and delivery](../../docs/src/content/docs/evaluator/mutation-generation.md).

Controls executes the real `ToolSandbox` with an explicitly synthetic tool. A permitted credit changes sandbox state; an amount above the `BasicFieldPolicyEvaluator` limit is denied and must leave state unchanged. `controls.json` contains observed decisions and input commitments. The real Console certificate route must reject an unauthenticated request with HTTP 401. These are specific OSS boundaries; they do not establish OS isolation, arbitrary subprocess interception or Enterprise PBAC.

Continue to [complex workflows](../03-complex-business-workflows/README.md).
