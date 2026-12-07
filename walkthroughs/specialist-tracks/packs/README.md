# Isolated pack installation and archival

```powershell
python walkthroughs/specialists.py packs --work-dir scratch/pack-lifecycle
```

The helper authors small valid local scenario packs with SHA-256 file manifests, invokes actual `agentv install`, inspects installed versions and bytes, and queries the real catalog. No fictitious remote registry or bare industry-name download is involved.

Runtime installs distinct versions side by side. The exercise first installs two versions, then replaces the second version with a reviewed revision. Runtime archives the previous contents of that same version. The helper compares the archive's bytes and digest with the prior source, not merely the existence of an archive directory.

A final checksum-mismatched source must return nonzero and leave the installed pack unchanged. Inspect `packs-results.json`, `pack-sources/`, isolated `industries/` and command logs. Version coexistence and same-version archival are separate observed behaviors; this does not claim automatic deletion/archival of every older version during an upgrade.
