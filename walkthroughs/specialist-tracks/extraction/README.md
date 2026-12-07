# Extract, validate and load a simulator

```powershell
python walkthroughs/specialists.py extraction --work-dir scratch/extracted-crm
```

A labelled CC0 fictional Aethelgard source document passes through the actual Dataproc file extraction pipeline using its deterministic heuristic strategy. Simulation fallback is disabled. The helper records the source digest, provider provenance and resulting JSONL digest, validates fields/types and explicitly converts JSONL records to a JSON array.

It then maps the validated records into an actual `CRMSimulator`, executes a lead update and asserts the observed state change. A record missing the required entity name must fail validation. Inspect `source.txt`, `dataset/`, `validated-records.json` and `extraction-results.json`.

The source is an authored fictional input, not USDA/FCC data or independently authenticated industrial ground truth. The pipeline invocation and simulator operation are real. The mapping code is explicit integration, not a claim that every shim implements an `input_uri` loader. To substitute a live source, preserve its license/retrieval provenance and independently verify that its extraction path does not fall back to synthetic records.
