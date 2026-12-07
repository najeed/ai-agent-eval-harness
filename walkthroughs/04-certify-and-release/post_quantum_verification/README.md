# The Quantum-Resistant Vault

Aethelgard needs long-lived evidence. Run this exercise locally with `cryptography` ML-DSA-65, without credentials or a remote service. CycleCore remains an explicitly selected **optional third-party provider (3PP)**. Both providers use the same Runtime `IdentityService.get_pqc_client()` and `PQCSigningBackend` digest-signing mechanism.

[FIPS 204](https://csrc.nist.gov/pubs/fips/204/final) standardizes ML-DSA; [IR 8547](https://csrc.nist.gov/pubs/ir/8547/final) describes migration. Neither certifies this software or establishes a practical break of Ed25519.

## Run locally

Use the installation described in the [main syllabus](../../README.md). The Runtime dependency already includes `cryptography`; no CycleCore extra is needed.

```powershell
python walkthroughs/run.py pqc --work-dir scratch/quantum-vault --pqc-samples 5
```

`--pqc-provider local` is the default. Before execution, the walkthrough generates a genuine ML-DSA-65 key in the fresh workspace and pins its public key separately from the resulting evidence. The key files are:

- `private/pqc/private_key.pem`: disposable tutorial signing key, stored as unencrypted PKCS8 PEM.
- `verifier-trust/pqc/public_key.pem`: the pre-pinned public trust anchor.

Local keys live in the synthetic workspace. POSIX private-key creation requests mode 0600; Windows inherits directory ACLs. Operational deployments must provision and protect their own signing key; tutorial provisioning is not a managed key service or hardware isolation demonstration.

The exercise runs the business workflow, enables native PQC signing for certification and invokes actual Runtime `certify`, `verify` and `gate`. It produces an Ed25519/ML-DSA-65 hybrid certificate and a detached proof binding the exported manifest. A separate process verifies the bundle with public trust only, with the local private-key configuration cleared. An independent ML-DSA verifier checks both the actual certificate projection and the detached proof.

The existing Runtime protocol signs a 32-byte SHAKE-256 digest as an ML-DSA message. This is not a claim to implement the separate standardized HashML-DSA prehash interface.

Inspect `pqc-results.json`, `pqc-proof.json`, `pqc-signature.txt`, the `bundle/` directory and `command-*.json`/logs. Timings and signature sizes come from actual operations. The report identifies the selected provider; local results never stand in for CycleCore acceptance.

## Select the optional CycleCore provider

```powershell
python -m pip install ".[pqc]"
python walkthroughs/run.py pqc --pqc-provider cyclecore --work-dir scratch/quantum-vault-cyclecore --enable-third-party --trusted-cyclecore-public-key path/to/trusted-public-key.txt --pqc-samples 5
```

Configure `CYCLECORE_API_KEY` locally through your secret process. Independently authenticate the provider public key and save it as base64 raw bytes or ML-DSA public-key PEM. The helper refuses missing opt-in, credentials or a trusted key before contacting the provider. It never substitutes a local signer after a CycleCore failure.

The existing `IdentityService` CycleCore adapter signs through the real SDK. Explicit-public-key SDK verification and independent local ML-DSA verification check actual bytes. Only digests are sent for signing; verification also sends signature/key material. The default service is `https://pq-api.cyclecore.ai`.

The SDK and [provider page](https://cyclecore.ai/pq/) describe Dilithium3 while Runtime labels ML-DSA-65. Names do not establish interoperability: incompatible bytes fail independent verification. Live CycleCore acceptance remains dependent on credentials, authenticated keys and actual provider signatures. Local tests establish no CycleCore conformance result.

## Tampering, substitution and downgrade

The exercise changes signed payloads, substitutes a separately generated ML-DSA key and removes the certificate's PQC signature. The actual verifiers must reject each change. The external hybrid profile requires both verified Runtime evidence and an independently verified PQC proof; classical-only evidence fails.

This required-PQC profile is an explicit external verifier composition, not a native Runtime PQC-required CLI flag. Neither provider makes a FIPS-validated-operation claim.

## Historical trust anchors

A second local execution provisions a different key. Verify old and new evidence against their authorized anchors and prove the old proof fails after removing its anchor:

```powershell
python walkthroughs/run.py pqc --work-dir scratch/quantum-vault-rotated --historical-pqc-work scratch/quantum-vault --historical-public-key scratch/quantum-vault/verifier-trust/pqc/public_key.pem
```

This demonstrates trust-anchor history, not a full key-management or revocation service. Without historical inputs, the report marks this exercise unrequested.

For CycleCore, rotate through the provider's controlled process using a dedicated test account, independently authenticate the new key, then pass the same historical arguments alongside the explicit CycleCore options. The helper never silently invokes account-wide provider rotation. `--historical-cyclecore-public-key` remains an alias for `--historical-public-key`.

## Runtime configuration outside the walkthrough

Select the local provider through the same environment configuration used for CycleCore:

```powershell
$env:PQC_ENABLED = 'true'
$env:PQC_STRICT_MODE = 'true'
$env:PQC_PROVIDER = 'local'
$env:PQC_PRIVATE_KEY_PATH = 'C:\protected\signer\private_key.pem'
$env:PQC_PUBLIC_KEY_PATH = 'C:\trusted\signer\public_key.pem'
```

Provision matching ML-DSA-65 PKCS8 private/SPKI public PEM files yourself. The Runtime never generates or replaces these keys implicitly. Verification-only processes omit `PQC_PRIVATE_KEY_PATH` and use the independently trusted public key. Local private keys must match that anchor before signing. One configured key serves this provider instance; this does not introduce a per-identity key registry. Restart processes after replacing key material at an unchanged path.

Selecting `PQC_PROVIDER=cyclecore` retains the existing optional SDK integration. The Runtime's historical default provider remains CycleCore for compatibility; the walkthrough explicitly selects local by default.

## Measured comparison

After one warmup, each sample performs actual selected-provider signing/verification, independent local ML-DSA verification and Ed25519 signing/verification. Reports include raw latency samples, median/min/max, signature sizes, platform and package version. Local signing includes key-file loading; CycleCore timing includes network round trips. These observations are not universal performance or procurement conclusions.
