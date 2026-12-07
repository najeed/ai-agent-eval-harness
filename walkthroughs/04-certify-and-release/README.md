# Certify and gate the release

Aethelgard releases the agent after verifying business assertions and evidence.

```powershell
python walkthroughs/run.py certify --work-dir scratch/release-evidence
```

This executes a fresh credit and actual Runtime `certify`, `verify` and `gate` commands. Certification consumes computed finalization and required oracles; the tutorial supplies no score/status overrides. The result certifies this evaluation under authored acceptance criteria, not regulatory approval, enterprise deployment authorization or registry submission.

`bundle/manifest.json` and `bundle/run.jsonl` are checked by `VerificationAuthority.verify_package` in another process against the pre-pinned public-key-only `verifier-trust/`. It checks trace, manifest, scenario and signature bindings. Embedded keys do not become new trust anchors. Producer and verifier use the same Runtime implementation: this demonstrates separate-process verification, not an independently implemented verifier.

Labelled copies test rejection. Changed trace bytes must fail with a hash mismatch; substituted trust keys must fail signatures. An altered provider-store copy must make actual `gate` exit 1. Original sealed evidence remains available. `command-*.json` and logs record commands and statuses.

A release process can invoke `agentv gate --run-id <your-run-id>` using the same isolated provider/trust configuration. Rejection returns nonzero. The outer demonstration asserts that expected failure without erasing the gate's recorded exit. The default gate checks certification/integrity; it does not enforce the withdrawn example Rho YAML policy.

Continue with [credential-free local PQC](post_quantum_verification/README.md), with CycleCore available as an explicitly selected optional provider.
