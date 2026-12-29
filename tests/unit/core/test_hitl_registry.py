"""
test_hitl_registry.py

Unit tests for the HITL Strategy Registry, focusing on factory instantiation
and strategy lookup to close coverage gaps in eval_runner/hitl/registry.py.
"""

import pytest

from eval_runner.hitl.registry import BaseHitlStrategy, HitlRegistry

pytestmark = pytest.mark.trust_root("empty")


class MockStrategy(BaseHitlStrategy):
    def handle_pause(self, scenario):
        return {"action": "resume"}


def test_hitl_registry_registration():
    """Verify strategy registration and lookup."""
    registry = HitlRegistry()
    registry.register("mock", MockStrategy)

    strategy = registry.get_strategy("mock")
    assert isinstance(strategy, MockStrategy)
    assert strategy.handle_pause({})["action"] == "resume"


def test_hitl_registry_default_is_explicit_and_unknown_names_fail_closed():
    from eval_runner.hitl.registry import DefaultHitlStrategy

    registry = HitlRegistry()
    assert isinstance(registry.get_strategy("default"), DefaultHitlStrategy)
    with pytest.raises(ValueError, match="Unknown HITL strategy"):
        registry.get_strategy("unknown_xyz")
    assert "unknown_xyz" not in registry.instances


def test_hitl_registry_singleton():
    """Verify the global singleton instance is accessible."""
    from eval_runner.hitl import registry as reg_module

    assert reg_module.global_hitl_registry is not None
