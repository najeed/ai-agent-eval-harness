import json

import pytest

from eval_runner.plugins import (
    PluginManager,
    disable_external_plugin_discovery,
    disable_persistent_plugin_registry,
)

pytestmark = pytest.mark.trust_root("empty")


@pytest.fixture
def isolated_registry(tmp_path, monkeypatch):
    registry_file = tmp_path / "registry.json"
    from eval_runner import plugins

    monkeypatch.setattr(plugins, "PERSISTENT_PLUGINS_PATH", registry_file)
    return registry_file


def test_discovery_camelcase_heuristic(isolated_registry, tmp_path):
    """Verify discovery works via CamelCase heuristic when no inheritance is present."""
    plugin_file = tmp_path / "my_custom_plugin.py"
    plugin_file.write_text("class MyCustomPlugin: pass")

    manager = PluginManager()
    manager.register_persistent(str(plugin_file))

    with open(isolated_registry) as f:
        data = json.load(f)
        p = data["plugins"][0]
        assert p["module"] == "my_custom_plugin"
        assert p["class"] == "MyCustomPlugin"


def test_discovery_inheritance_match(isolated_registry, tmp_path):
    """Verify discovery works via inheritance even if name doesn't match stem."""
    plugin_file = tmp_path / "adapter.py"
    # Inheriting from ABC to satisfy the introspective check
    plugin_file.write_text("from abc import ABC\nclass SpecAdapter(ABC): pass")

    manager = PluginManager()
    manager.register_persistent(str(plugin_file))

    with open(isolated_registry) as f:
        data = json.load(f)
        p = data["plugins"][0]
        assert p["module"] == "adapter"
        assert p["class"] == "SpecAdapter"


def test_discovery_ambiguity_failure(isolated_registry, tmp_path):
    """Verify that multiple candidate classes trigger an error."""
    plugin_file = tmp_path / "multi_plugin.py"
    plugin_file.write_text("from abc import ABC\nclass P1(ABC): pass\nclass P2(ABC): pass")

    manager = PluginManager()
    with pytest.raises(ValueError, match="Ambiguous plugin file"):
        manager.register_persistent(str(plugin_file))


def test_path_aware_unregistration(isolated_registry, tmp_path):
    """Verify unregistration handles file paths by normalizing them to stems."""
    plugin_file = tmp_path / "to_remove.py"

    # Pre-populate registry with a path-based registration entry
    initial_data = {
        "plugins": [
            {
                "id": "to_remove",
                "name": "to_remove",
                "module": "to_remove",
                "class": "ToRemovePlugin",
                "enabled": True,
                "config": {},
            }
        ]
    }
    with open(isolated_registry, "w") as f:
        json.dump(initial_data, f)

    manager = PluginManager()
    # Unregister using the full file path
    manager.unregister_persistent(str(plugin_file))

    with open(isolated_registry) as f:
        data = json.load(f)
        assert len(data["plugins"]) == 0


def test_plugin_manager_external_plugins_env_switch(monkeypatch):
    """Verify AGENTV_DISABLE_EXTERNAL_PLUGINS suppresses external entry point loading."""
    from unittest.mock import call, patch

    pm = PluginManager()
    with patch("importlib.metadata.entry_points", return_value=[]) as mock_ep:
        # When disabled via env var
        monkeypatch.setenv("AGENTV_DISABLE_EXTERNAL_PLUGINS", "1")
        pm.load_plugins(force=True)
        assert call(group="agentv_runtime.plugins") not in mock_ep.mock_calls

        # When enabled (env var removed)
        mock_ep.reset_mock()
        monkeypatch.delenv("AGENTV_DISABLE_EXTERNAL_PLUGINS", raising=False)
        pm.load_plugins(force=True)
        assert call(group="agentv_runtime.plugins") in mock_ep.mock_calls


def test_external_plugin_discovery_can_be_suppressed_per_execution_flow(monkeypatch):
    """A self-contained run must not import external entry-point code."""
    from unittest.mock import call, patch

    pm = PluginManager()
    monkeypatch.delenv("AGENTV_DISABLE_EXTERNAL_PLUGINS", raising=False)
    with patch("importlib.metadata.entry_points", return_value=[]) as mock_ep:
        with disable_external_plugin_discovery():
            pm.load_plugins(force=True)
        assert call(group="agentv_runtime.plugins") not in mock_ep.mock_calls

        mock_ep.reset_mock()
        pm.load_plugins(force=True)
        assert call(group="agentv_runtime.plugins") in mock_ep.mock_calls


def test_persistent_plugin_registry_can_be_suppressed_per_execution_flow(
    isolated_registry,
):
    """A self-contained run must not import enabled local registry plugins."""
    isolated_registry.write_text(
        json.dumps(
            {
                "plugins": [
                    {
                        "id": "must_not_import",
                        "name": "must_not_import",
                        "module": "must_not_import",
                        "class": "MustNotImport",
                        "enabled": True,
                        "config": {},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    manager = PluginManager()

    with disable_persistent_plugin_registry():
        manager.load_plugins(force=True, load_external=False)

    assert not any(plugin.__class__.__name__ == "MustNotImport" for plugin in manager.plugins)
