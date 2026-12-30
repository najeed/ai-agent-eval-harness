"""Unit tests for 2-layer model-neutral provider attribution."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from eval_runner import config as runner_config
from eval_runner.runner import DefaultRunner


def test_explicit_adapter_and_scenario_metadata_declarations(monkeypatch):
    monkeypatch.setattr(runner_config.RegistryManager, "get_resolved_registry", lambda: {})

    assert DefaultRunner._resolve_model_provider_attribution(
        "custom-corp-model:v9", {"model_provider": "vllm"}
    ) == ("vllm", "declared", True)

    assert DefaultRunner._resolve_model_provider_attribution(
        "gemma4:e2b", {}, scenario_meta={"model_provider": "ollama"}
    ) == ("ollama", "declared", True)

    assert DefaultRunner._resolve_model_provider_attribution(
        "lfm2.5:8b", {}, scenario_meta={"agent": {"provider": "ollama"}}
    ) == ("ollama", "declared", True)


def test_aes_config_adapters_mesh_lookup(monkeypatch):
    monkeypatch.setattr(
        runner_config.RegistryManager,
        "get_resolved_registry",
        lambda: {
            "adapters": {
                "settings": {
                    "providers": {
                        "model_provider_map": {
                            "ollama": ["gemma", "lfm"],
                            "acme-70b": "vllm",
                        }
                    }
                }
            }
        },
    )

    assert DefaultRunner._resolve_model_provider_attribution("gemma4:e2b", {}) == (
        "ollama",
        "configured",
        True,
    )
    assert DefaultRunner._resolve_model_provider_attribution("acme-70b-chat", {}) == (
        "vllm",
        "configured",
        True,
    )

    # resolved_config.adapters takes precedence if populated directly.
    mesh_cfg = SimpleNamespace(
        adapters={"settings": {"providers": {"model_provider_map": {"gemma": "google"}}}}
    )
    assert DefaultRunner._resolve_model_provider_attribution(
        "gemma4:e2b", {}, resolved_config=mesh_cfg
    ) == ("google", "configured", True)


def test_real_adapters_d_drop_in_resolves_gemma4():
    runner_config.RegistryManager.reload()
    assert DefaultRunner._resolve_model_provider_attribution("gemma4:e2b", {}) == (
        "ollama",
        "configured",
        True,
    )


def test_real_adapters_d_boundary_precedence_and_normalization():
    runner_config.RegistryManager.reload()

    # Short-prefix non-collisions
    for non_match in ("dolphin:latest", "v1-o1", "o10-custom", "philosophy-7b"):
        assert DefaultRunner._resolve_model_provider_attribution(non_match, {}) == (
            "unknown",
            "unknown",
            False,
        )

    # Short-prefix valid matches
    for model_id, expected_provider in (
        ("o1", "openai"),
        ("o1-mini", "openai"),
        ("o3", "openai"),
        ("o4-mini", "openai"),
        ("codex-mini", "openai"),
        ("phi:latest", "ollama"),
        ("phi3:mini", "ollama"),
        ("phi-4", "ollama"),
        ("glm-5.3", "ollama"),
        ("nemotron-3.5", "ollama"),
        ("mixtral:8x7b", "ollama"),
        ("granite3:8b", "ollama"),
    ):
        assert DefaultRunner._resolve_model_provider_attribution(model_id, {}) == (
            expected_provider,
            "configured",
            True,
        )

    # Explicit namespace precedence & longer-pattern precedence
    assert DefaultRunner._resolve_model_provider_attribution("ollama/claude-style-proxy", {}) == (
        "ollama",
        "configured",
        True,
    )
    assert DefaultRunner._resolve_model_provider_attribution("google/gemma-3-27b-it", {}) == (
        "google",
        "configured",
        True,
    )
    assert DefaultRunner._resolve_model_provider_attribution("openai/o4-mini", {}) == (
        "openai",
        "configured",
        True,
    )
    assert DefaultRunner._resolve_model_provider_attribution("gemma-api-v1", {}) == (
        "google",
        "configured",
        True,
    )

    # Normalization (strip + lowercase)
    assert DefaultRunner._resolve_model_provider_attribution("  Qwen3.5:4b  ", {}) == (
        "ollama",
        "configured",
        True,
    )
    assert DefaultRunner._resolve_model_provider_attribution("  OLLAMA/Gemma4:e2b ", {}) == (
        "ollama",
        "configured",
        True,
    )


def test_unmapped_models_fail_closed_with_no_hardcoded_list(monkeypatch):
    monkeypatch.setattr(runner_config.RegistryManager, "get_resolved_registry", lambda: {})

    # Even well-known model names must resolve to unknown when unmapped in .aes/config/adapters.d/.
    assert DefaultRunner._resolve_model_provider_attribution("gpt-4o", {}) == (
        "unknown",
        "unknown",
        False,
    )
    assert DefaultRunner._resolve_model_provider_attribution("unlisted-model-x", {}) == (
        "unknown",
        "unknown",
        False,
    )

    with pytest.raises(ValueError):
        DefaultRunner._parse_model_provider_map("not-a-mapping")
