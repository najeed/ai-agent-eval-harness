---
title: Runtime dependency extras
description: Dataset and embedding extras, the nlp union, and native framework compatibility.
---

Choose optional dependencies independently from the Runtime's base installation.
An extra describes Python package requirements; it does not install models,
configure credentials or qualify an integration on every Python/platform pair.

| Extra | Dependencies and intended use |
| --- | --- |
| `datasets` | Hugging Face `datasets` for benchmark ingestion. Does not request the embedding stack. Local JSON/JSONL ingestion can work without this extra. |
| `embeddings` | `sentence-transformers` and `transformers` for semantic classification; their transitive dependencies can include Torch. Required model assets are separate. |
| `nlp` | Union of `datasets` and `embeddings`, retaining the existing install spelling. |
| `frameworks` | The declared LangChain, LangGraph, LangServe and AG2 extras. Qualify their exact interpreter/dependency closure; this group does not imply CrewAI support. |
| `http-source-proofs` | `http-message-signatures==3.1.0` for RFC 9421 signed HTTPS external state source proofs (`eval_runner/_http_source_proof.py`). |

For an approved locally built Runtime wheel, select the extra explicitly:

```bash
python -m pip install './dist/agentv_runtime-2.0.0-py3-none-any.whl[datasets]'
python -m pip install './dist/agentv_runtime-2.0.0-py3-none-any.whl[embeddings]'
python -m pip install './dist/agentv_runtime-2.0.0-py3-none-any.whl[nlp]'
```

Use the release's actual wheel and trusted dependency inventory. Offline
installation requires a full target-specific wheelhouse and hashes for all
transitive dependencies; a source-tree import or a top-level-only lock is not
an installed-artifact qualification. Run `pip check` and import tests from
outside the checkout with isolated Python startup. Do not let developer
site-packages conceal missing wheel contents or dependencies.

## Native CrewAI compatibility

The empty `framework-crewai` extra has been withdrawn from published metadata
and from `frameworks`. The lazy native adapter implementation remains intact.
Pip can warn and still succeed for an unknown extra; that is not SDK installation
or support evidence. Do not use `framework-crewai` as a working installation recipe.

The reviewed [CrewAI 1.15.52 metadata](https://pypi.org/pypi/crewai/1.15.52/json)
requires Python `<3.14`, HTTPX `~=0.28.1` and Pydantic `<2.13`. The current Runtime
pins HTTPX `0.29.0` and Pydantic `2.14.4`, so this candidate cannot be co-installed
under the current baseline even on Python 3.12. Python 3.14 also violates its
interpreter requirement. Do not relax Runtime pins or use `--no-deps` to claim
that the native integration has qualified.

A native CrewAI profile needs compatible resolution plus real installed
integration tests before its extra can be reintroduced. Existing adapter paths
are not removed by this packaging decision. A separately deployed CrewAI service
can expose a documented HTTP API and be evaluated through the HTTP/OpenAPI
adapter; that is a separate integration profile with its own qualification.

## Build and runtime evidence

The project lock records the Runtime project dependency graph. Runtime package
requirements and isolated build/backend requirements are different inputs;
record both for reproducible artifacts. A successful dataset-only installation
must contain `datasets` and exclude `sentence-transformers`, `transformers` and
`torch` unless another explicitly selected root requires them. Built wheel
metadata must preserve the `nlp` union. Model files and provider/service
acceptance remain separate from Python dependency closure.


Release artifact checks cover clean `datasets`, `embeddings` and `nlp`
installations. They run actual installed ingestion and classification call
paths outside the checkout. Classification uses a deterministic, locally saved
SentenceTransformer model fixture; it verifies package/API installation without
downloading pretrained assets. Production model selection, asset integrity and
semantic quality still need their own acceptance evidence.
