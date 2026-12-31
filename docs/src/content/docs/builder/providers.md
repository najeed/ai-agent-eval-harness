---
title: LLM & Ecosystem Providers
description: Configuration for Anthropic, Gemini, Grok, Ollama, OpenAI, and other ecosystem adapters.
---

AgentV uses **Ecosystem Adapters** to transparently map evaluation tasks to specific LLM providers. All provider configurations are managed via environment variables to ensure secure, zero-touch deployment.

## ⚙️ Environment Configuration

Set the following variables in your `.env` file or CI/CD secrets to enable provider connectivity.

| Provider | .env Variable | Direct Transport Architecture |
| :--- | :--- | :--- |
| **Anthropic** | `ANTHROPIC_API_KEY`, `CLAUDE_API_URL` | Direct `aiohttp` REST (`/v1/messages`) |
| **Google** | `GEMINI_API_KEY`, `GOOGLE_API_KEY` | Official `google-genai` SDK (`pip install -e ".[provider-gemini]"`) |
| **OpenAI** | `OPENAI_API_KEY`, `OPENAI_BASE_URL` | Direct `aiohttp` REST (`/v1/chat/completions`) |
| **xAI (Grok)** | `GROK_API_KEY`, `GROK_API_URL` | Direct `aiohttp` REST (`/v1/chat/completions`) |
| **Ollama** | `OLLAMA_API_URL` | Direct `aiohttp` REST (`http://localhost:11434/api/chat`) |

:::note
**Zero-SDK Transports**: AgentV communicates directly with Anthropic, OpenAI, Grok, and Ollama via high-performance, asynchronous `aiohttp` HTTP endpoints without heavy third-party vendor SDK dependencies. Only Google Gemini requires `google-genai`, installed via the `provider-gemini` extra. Orchestration frameworks (such as AG2 / AutoGen, CrewAI, and LangGraph) are multi-agent frameworks documented in the [Framework Integration Guide](/builder/frameworks/).
:::

---

## 🔌 Supported Model Adapters

The harness uses custom URI schemes to route tasks to specific providers.

- **`gemini://`**: Uses the official Google GenAI SDK (Default: `gemini-3.7-flash`, `gemini-3.1-pro`).
- **`claude://`**: Direct REST integration with Anthropic Claude models (e.g., `claude-opus-5`, `claude-3.7-sonnet`).
- **`openai://`**: Standard OpenAI v1 REST protocol support (e.g., `gpt-5.6`, `o3`).
- **`grok://`**: Native xAI Grok API integration.
- **`ollama://`**: For local model execution (e.g., `deepseek-r1:70b`, `llama-3.3`).

### Usage in Scenarios

Use this metadata fragment inside a valid AES scenario:

```json
{"agent": {"protocol": "openai", "endpoint": "openai://gpt-5.6"}}
```

It belongs in `metadata`, not at the root. Root `agent_url` and `temperature`
are not valid AES fields. Select `--protocol openai` explicitly when overriding
the target from the CLI. Provider-specific model/temperature settings and judge
configuration are separate from the AES root schema.

## 🛡️ Centralized LLM Resilience Wrapper

All provider invocations are routed through the centralized resilience harness (`eval_runner.llm_resilience`), which wraps provider requests with typed domain error classification and full-jitter exponential backoff:

### Typed Domain Exceptions
- **`LLMRateLimitError`**: Upstream rate limit or concurrency saturation (HTTP 429).
- **`LLMQuotaExceededError`**: Upstream project quota exhaustion (e.g., `RESOURCE_EXHAUSTED`).
- **`LLMAuthenticationError`**: Missing, invalid, or expired API keys (HTTP 401/403).
- **`LLMTransientError`**: Network disruptions, upstream gateway timeouts, or server errors (HTTP 500/502/503/504).
- **`LLMInvalidRequestError`**: Malformed payload, context window overflow, or unsupported parameters (HTTP 400).
- **`LLMModelNotFoundError`**: Unknown model name or unavailable deployment (HTTP 404).

### Full-Jitter Exponential Backoff
Hard quota exhaustion, authentication and invalid-request failures abort without retry. When transient or rate-limit errors occur, the resilience harness applies Decorrelated Full Jitter:
$$\text{delay} = \text{random}(0, \min(\text{max\_delay}, \text{initial\_delay} \times 2^{\text{attempt}}))$$

### Configuration Limits
The resilience runner respects the following environment configuration parameters in `eval_runner/config.py`:

| Parameter | Environment Variable | Default | Purpose |
| :--- | :--- | :--- | :--- |
| `DEFAULT_ADAPTER_TIMEOUT` | `DEFAULT_ADAPTER_TIMEOUT` | `30s` | Adapter timeout; provider-specific timeouts can differ. |
| `LLM_MAX_RETRIES` | `AGENTV_LLM_MAX_RETRIES` | `4` | Retry budget for transient/rate-limit errors. |
| `LLM_INITIAL_RETRY_DELAY`| `AGENTV_LLM_INITIAL_DELAY`| `1.0s` | Base exponential backoff delay. |
| `LLM_MAX_RETRY_DELAY` | `AGENTV_LLM_MAX_DELAY` | `30.0s` | Maximum ceiling for backoff delays. |

---

## ⚖️ The Judge Layer (`Luna-Judge`)

The `luna_judge_score` metric can be configured to use any registered provider as the evaluation judge.

### `judge_config` Schema
| Field | Default | Description |
| :--- | :--- | :--- |
| `judge_provider` | `ollama` | The model provider (e.g., `openai`, `gemini`, `ollama`). |
| `judge_model` | unset (`JUDGE_MODEL`) | Specific model ID. |
| `judge_rubric` | `generic` | The named rubric to use for scoring. |

### Scoring shortcuts and required judges

`luna_judge_score` returns 1 when expected_outcome is absent or the answer exactly
matches it. `required: true` rethrows provider initialization failure, but errors
during generation/parsing can still reach fallback scoring. It does not guarantee
that every result came from an LLM. Record the actual scoring path for calibration.

### Built-in Rubrics
- **`clinical_safety`**: Healthcare-specific HIPAA and safety audit.
- **`fiduciary_accuracy`**: Financial advice and numerical correctness.
- **`policy_adherence`**: Legal boundary enforcement.
- **`generic`**: Standard semantic similarity.

---

## 🧭 Model Provider Attribution (Model-Neutral Configuration)

Certification runs require an authoritative `model_provider` identity and fail closed when it resolves to `"unknown"`. AgentV resolves `model_provider` in **two layers** without hardcoding any model names in Core or modifying `adapters.schema.json`:

1. **Per-run explicit declaration** (`"declared", True`): `adapter_meta["provider" | "model_provider"]`, `scenario["metadata"]["model_provider" | "provider"]`, or `scenario["metadata"]["agent"]["model_provider" | "provider"]`. Similarly, declared adapter versions (`adapter_meta.get("adapter_version") or scenario_meta.get("adapter_version")`) are recorded with `source="declared"`.
2. **`.aes/config/adapters.d/` Config Mesh drop-in** (`"configured", True`): `adapters.settings.providers.model_provider_map` in `.aes/config/adapters.d/*.json` (merged automatically into the authoritative `adapters` policy without editing `policy.json`).

If neither layer resolves the model ID, certification fails closed (`CERTIFICATION_FAILED`), emitting `missing_provenance`, `model_provider_reason`, and remediation instructions (`unmapped model '<id>'; declare metadata.model_provider or add settings.providers.model_provider_map in .aes/config/adapters.d/`).

### `.aes/config/adapters.d/10_model_providers.json` Example

```json
{
  "adapters": {
    "settings": {
      "providers": {
        "model_provider_map": {
          "ollama": ["ollama/", "gemma", "lfm", "qwen", "llama"],
          "openai": ["openai/", "gpt-", "o1", "o3", "o4"],
          "vllm": ["acme-70b"]
        },
        "local_inference_defaults": {
          "default_num_ctx": 8192,
          "default_max_tokens": 512,
          "default_keep_alive": "30m",
          "unload_on_complete": true,
          "disable_thinking_families": ["qwen3.5", "qwen3", "deepseek"]
        }
      }
    }
  }
}
```

`model_provider_map` accepts either `{provider: [patterns...]}` or `{pattern: provider}` and evaluates patterns using two-stage anchored matching (`eval_runner/runner.py:_match_model_provider_pattern`) rather than arbitrary substring matching:
1. **Explicit namespace prefixes** ending in `/` (e.g., `ollama/`, `openai/`) are checked first via `startswith`, with `ollama/` taking highest precedence and remaining namespace prefixes sorted longest-first.
2. **Family prefixes** (not ending in `/`) are matched longest-first from the start of the normalized model ID (`^`) with delimiter boundaries: patterns ending in `-`, `_`, `:`, `.`, or space use `startswith`; patterns ending in a digit (such as `o1`, `o3`, `o4`) match `^<pattern>(?:[-_:.]|$)`; all other family patterns match `^<pattern>(?:[-_:.\d]|$)`.

Optional `adapters.settings.providers.local_inference_defaults` lets operators configure default local context window (`default_num_ctx`), output token budget (`default_max_tokens`), model residency (`default_keep_alive`, `unload_on_complete`), and `disable_thinking_families` cleanly in `.aes/config/adapters.d/`.
