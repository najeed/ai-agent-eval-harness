import json
import os
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# SUT
import eval_runner.handlers.environment as handlers
from eval_runner.utils import rmtree_resilient

pytestmark = pytest.mark.trust_root("empty")


@pytest.fixture
def args():
    return MagicMock()


@pytest.fixture
def tmp_dir():
    td = tempfile.mkdtemp()
    old_cwd = os.getcwd()
    os.chdir(td)
    yield td
    os.chdir(old_cwd)
    rmtree_resilient(td)


@pytest.fixture
def clean_args(tmp_dir):
    args = MagicMock()
    return args


class TestEnvironmentHandlers:
    @pytest.mark.asyncio
    async def test_handle_analyze(self, clean_args, tmp_dir):
        from unittest.mock import AsyncMock, patch

        mock_analyze = AsyncMock(return_value=[{"id": "s1"}])
        with patch("eval_runner.analyzer.analyze_repo", mock_analyze):
            clean_args.url = "http://repo"
            clean_args.ref = None
            clean_args.token_file = None
            clean_args.industry = "auto"
            clean_args.acquire = "tree"
            await handlers.handle_analyze(clean_args)
            mock_analyze.assert_called_with(
                "http://repo", ref=None, token_file=None, industry="auto", acquire="tree"
            )

    @pytest.mark.asyncio
    async def test_handle_init_standard(self, clean_args):
        with patch("eval_runner.scaffold.init_standard") as mock_init:
            clean_args.standard = "healthcare"
            await handlers.handle_init(clean_args)
            mock_init.assert_called_with("healthcare")

    @pytest.mark.asyncio
    async def test_handle_init_scaffold(self, clean_args):
        with patch("eval_runner.scaffold.scaffold_benchmark") as mock_scaffold:
            clean_args.standard = None
            clean_args.dir = "my-bench"
            clean_args.industry = "telecom"
            clean_args.protocol = "http"
            await handlers.handle_init(clean_args)
            mock_scaffold.assert_called_with("my-bench", industry="telecom", protocol="http")

    @pytest.mark.asyncio
    async def test_handle_install(self, clean_args):
        with patch("eval_runner.catalog.install_pack") as mock_install:
            clean_args.pack = "fin-pack"
            await handlers.handle_install(clean_args)
            mock_install.assert_called_with("fin-pack")

    @pytest.mark.asyncio
    async def test_handle_registry_sync(self, clean_args):
        with patch("eval_runner.registry_sync.ensure_schema_sync") as mock_sync:
            await handlers.handle_registry_sync(clean_args)
            mock_sync.assert_called_with(force=True)

    @pytest.mark.asyncio
    async def test_handle_plugin_list(self, clean_args):
        with patch("eval_runner.plugins.manager.load_plugins") as mock_load:
            with patch(
                "eval_runner.plugins.manager.plugins",
                [MagicMock(__class__=MagicMock(__name__="TestPlugin"))],
            ):
                await handlers.handle_plugin_list(clean_args)
                mock_load.assert_called()

    @pytest.mark.asyncio
    async def test_handle_plugin_register_success(
        self, clean_args, tmp_dir, isolate_plugin_registry
    ):
        plugin_file = Path(tmp_dir) / "my_plugin.py"
        plugin_file.write_text("from abc import ABC\nclass MyPlugin(ABC): pass")
        clean_args.path = str(plugin_file)
        await handlers.handle_plugin_register(clean_args)

        # The global fixture 'isolate_plugin_registry' is used here automatically
        registry_path = isolate_plugin_registry
        assert registry_path.exists()
        with open(registry_path) as f:
            data = json.load(f)
            # Check that at least one plugin has the matching module
            assert any(p["module"] == "my_plugin" for p in data["plugins"])

    @pytest.mark.asyncio
    async def test_handle_plugin_unregister(self, clean_args, tmp_dir, isolate_plugin_registry):
        registry_path = isolate_plugin_registry
        registry_path.parent.mkdir(parents=True, exist_ok=True)

        with open(registry_path, "w") as f:
            json.dump(
                {
                    "plugins": [
                        {
                            "id": "p",
                            "name": "p",
                            "module": "p",
                            "class": "P",
                            "enabled": True,
                            "config": {},
                        }
                    ]
                },
                f,
            )

        clean_args.name = "p"
        await handlers.handle_plugin_unregister(clean_args)

        with open(isolate_plugin_registry) as f:
            data = json.load(f)
            assert not any(p["module"] == "p" for p in data["plugins"])

    @pytest.mark.asyncio
    async def test_handle_doctor(self, clean_args):
        """Verify doctor handler awaits the internal run_doctor."""
        with patch("eval_runner.doctor.run_doctor", new_callable=AsyncMock) as mock_doctor:
            await handlers.handle_doctor(clean_args)
            mock_doctor.assert_awaited()

    def test_detect_framework_heuristics(self, tmp_dir):
        Path("langgraph.json").write_text("{}")
        assert handlers.detect_framework() == "LangGraph"
        os.remove("langgraph.json")

        Path("crew.py").write_text("")
        assert handlers.detect_framework() == "CrewAI"
        os.remove("crew.py")

        Path("requirements.txt").write_text("some-pkg\nlanggraph==1.0")
        assert handlers.detect_framework() == "LangGraph"

        Path("requirements.txt").write_text("requests")
        assert handlers.detect_framework() == "Custom"

    def test_list_industries(self):
        industries = handlers.list_industries()
        assert "finance" in industries
        assert len(industries) >= 8

    @pytest.mark.asyncio
    async def test_handle_registry_add(self, clean_args):
        with patch("eval_runner.registry_sync.add_standard_to_registry") as mock_add:
            clean_args.id = "s1"
            clean_args.industry = "healthcare"
            await handlers.handle_registry_add(clean_args)
            mock_add.assert_called()

    @pytest.mark.asyncio
    async def test_handle_registry_search(self, clean_args):
        with patch(
            "eval_runner.handlers.scenarios.handle_catalog_search", new_callable=AsyncMock
        ) as mock_search:
            await handlers.handle_registry_search(clean_args)
            mock_search.assert_awaited_with(clean_args)

    @pytest.mark.asyncio
    async def test_handle_ci_generate(self, clean_args):
        with patch("eval_runner.scaffold.generate_github_action") as mock_gen:
            await handlers.handle_ci_generate(clean_args)
            mock_gen.assert_called()

    @pytest.mark.asyncio
    async def test_handle_cleanup_runs(self, clean_args):
        with (
            patch("eval_runner.cleaner.cleanup_traces") as mock_clean,
            patch("eval_runner.runtime_services.resolve_run_store") as mock_store,
        ):
            clean_args.days = 7
            clean_args.force = False
            await handlers.handle_cleanup_runs(clean_args)
            mock_clean.assert_called_with(run_store=mock_store.return_value, days=7, force=False)

    @pytest.mark.asyncio
    async def test_handle_export(self, clean_args):
        with patch("eval_runner.exporter.HFExporter.export") as mock_export:
            clean_args.input = "in"
            clean_args.output = "out"
            await handlers.handle_export(clean_args)
            mock_export.assert_called_with("in", "out")

    @pytest.mark.asyncio
    async def test_handle_failures_search(self, clean_args):
        with (
            patch("eval_runner.failure_corpus.search") as mock_search,
            patch("eval_runner.runtime_services.resolve_run_store") as mock_store,
        ):
            clean_args.query = "q"
            await handlers.handle_failures_search(clean_args)
            mock_search.assert_called_with("q", run_store=mock_store.return_value)

    @pytest.mark.asyncio
    async def test_handle_auto_translate(self, tmp_dir):
        from unittest.mock import AsyncMock, patch

        mock_trans = AsyncMock()
        mock_save = MagicMock()
        mock_ext = MagicMock(return_value="txt")

        args = MagicMock()
        args.input = "in.pdf"
        args.industry = "finance"
        args.model = "m1"
        args.output = "out.json"

        with patch("eval_runner.auto_translate.extract_text", mock_ext):
            with patch("eval_runner.auto_translate.translate_to_scenario", mock_trans):
                with patch("eval_runner.auto_translate.save_scenario", mock_save):
                    mock_trans.return_value = {"scen": 1}
                    await handlers.handle_auto_translate(args)
                    mock_ext.assert_called_with("in.pdf")
                    mock_trans.assert_called_with("txt", industry="finance", model="m1")

    @pytest.mark.asyncio
    async def test_handle_plugin_register_errors(self, clean_args, tmp_dir):
        clean_args.path = "missing_p.py"
        # Test non-existent path
        with patch("builtins.print") as mock_print:
            await handlers.handle_plugin_register(clean_args)
            # The error message comes from plugins.py normalization logic
            # which we should check but here we just ensure it doesn't crash
            mock_print.assert_called()

        registry_path = Path(tmp_dir) / ".aes" / "config" / "plugins" / "registry.json"
        registry_path.parent.mkdir(parents=True, exist_ok=True)

        p_path = Path(tmp_dir).resolve() / "p.py"
        p_path.touch()
        with open(registry_path, "w") as f:
            json.dump(
                {
                    "plugins": [
                        {
                            "id": "p",
                            "name": "p",
                            "module": "p",
                            "class": "P",
                            "enabled": True,
                            "config": {},
                        }
                    ]
                },
                f,
            )

        clean_args.path = str(p_path)
        with patch("builtins.print") as mock_print:
            await handlers.handle_plugin_register(clean_args)
            mock_print.assert_called()

    @pytest.mark.asyncio
    async def test_handle_plugin_unregister_missing(self, clean_args, tmp_dir):
        registry_path = Path(tmp_dir) / ".aes" / "config" / "plugins" / "registry.json"
        registry_path.parent.mkdir(parents=True, exist_ok=True)

        clean_args.name = "any"
        with patch("eval_runner.plugins.PERSISTENT_PLUGINS_PATH", registry_path):
            with patch("builtins.print") as mock_print:
                await handlers.handle_plugin_unregister(clean_args)
                # Success message is printed for the CLI feedback
                mock_print.assert_called()

            with open(registry_path, "w") as f:
                json.dump({"plugins": []}, f)

            clean_args.name = "missing"
            with patch("builtins.print") as mock_print:
                await handlers.handle_plugin_unregister(clean_args)
                # Check that some feedback was given
                mock_print.assert_called()

    def test_list_industries_exception(self):
        with patch("eval_runner.registry_sync.load_registry", side_effect=Exception("Failed")):
            industries = handlers.list_industries()
            # Falls back to standard list
            assert "finance" in industries
            assert "generic" in industries

    def test_detect_framework_heuristic_more(self, tmp_dir):
        # AG2 by conversable_agent.py
        Path("conversable_agent.py").write_text("")
        assert handlers.detect_framework() == "AG2"
        os.remove("conversable_agent.py")

        # requirements.txt variants
        req = Path("requirements.txt")
        req.write_text("crewai==1.0")
        assert handlers.detect_framework() == "CrewAI"

        req.write_text("ag2==0.2")
        assert handlers.detect_framework() == "AG2"

        req.write_text("langchain==0.1")
        assert handlers.detect_framework() == "LangChain"
        os.remove("requirements.txt")

        # requirements.txt read failure
        with patch("pathlib.Path.read_text", side_effect=Exception("Read error")):
            req.touch()
            assert handlers.detect_framework() == "Custom"
            os.remove("requirements.txt")

        # libs/langchain
        Path("libs/langchain").mkdir(parents=True, exist_ok=True)
        assert handlers.detect_framework() == "LangChain"
        Path("libs/langchain").rmdir()
        Path("libs").rmdir()

    @pytest.mark.asyncio
    async def test_handlers_exception_branches(self, clean_args):
        # 1. handle_analyze
        with patch("eval_runner.analyzer.analyze_repo", side_effect=Exception("Error")):
            clean_args.url = "http://repo"
            assert await handlers.handle_analyze(clean_args) == 1

        # 2. handle_auto_translate
        with patch("eval_runner.auto_translate.extract_text", side_effect=Exception("Error")):
            clean_args.input = "in"
            assert await handlers.handle_auto_translate(clean_args) == 1

        # 3. handle_init
        with patch("eval_runner.scaffold.scaffold_benchmark", side_effect=Exception("Error")):
            clean_args.standard = None
            clean_args.dir = "dir"
            clean_args.industry = "ind"
            clean_args.protocol = "proto"
            assert await handlers.handle_init(clean_args) == 1

        # 4. handle_install
        with patch("eval_runner.catalog.install_pack", side_effect=Exception("Error")):
            clean_args.pack = "pack"
            assert await handlers.handle_install(clean_args) == 1

        # 5. handle_registry_sync
        with patch("eval_runner.registry_sync.ensure_schema_sync", side_effect=Exception("Error")):
            assert await handlers.handle_registry_sync(clean_args) == 1

        # 6. handle_registry_add
        with patch(
            "eval_runner.registry_sync.add_standard_to_registry", side_effect=Exception("Error")
        ):
            clean_args.id = "id"
            clean_args.industry = "ind"
            assert await handlers.handle_registry_add(clean_args) == 1

        # 7. handle_registry_search
        with patch(
            "eval_runner.handlers.scenarios.handle_catalog_search", side_effect=Exception("Error")
        ):
            assert await handlers.handle_registry_search(clean_args) == 1

        # 8. handle_plugin_list
        with patch("eval_runner.plugins.manager.load_plugins", side_effect=Exception("Error")):
            assert await handlers.handle_plugin_list(clean_args) == 1

        # 9. handle_plugin_register
        with patch(
            "eval_runner.plugins.manager.register_persistent", side_effect=Exception("Error")
        ):
            clean_args.path = "path"
            assert await handlers.handle_plugin_register(clean_args) == 1

        # 10. handle_plugin_unregister
        with patch(
            "eval_runner.plugins.manager.unregister_persistent", side_effect=Exception("Error")
        ):
            clean_args.name = "name"
            assert await handlers.handle_plugin_unregister(clean_args) == 1

        # 11. handle_doctor
        with patch("eval_runner.doctor.run_doctor", side_effect=Exception("Error")):
            assert await handlers.handle_doctor(clean_args) == 1

        # 12. handle_ci_generate
        with patch("eval_runner.scaffold.generate_github_action", side_effect=Exception("Error")):
            assert await handlers.handle_ci_generate(clean_args) == 1

        # 13. handle_cleanup_runs
        with patch("eval_runner.cleaner.cleanup_traces", side_effect=Exception("Error")):
            clean_args.days = 1
            clean_args.force = True
            assert await handlers.handle_cleanup_runs(clean_args) == 1

        # 14. handle_export
        with patch("eval_runner.exporter.HFExporter.export", side_effect=Exception("Error")):
            clean_args.input = "in"
            clean_args.output = "out"
            assert await handlers.handle_export(clean_args) == 1

        # 15. handle_failures_search
        with patch("eval_runner.failure_corpus.search", side_effect=Exception("Error")):
            clean_args.query = "q"
            assert await handlers.handle_failures_search(clean_args) == 1

    def test_list_industries_fallback(self):
        """Verify industry list fallback on registry load failure."""
        with patch("eval_runner.registry_sync.load_registry", side_effect=Exception("Load error")):
            industries = handlers.list_industries()
            assert "finance" in industries
            assert "generic" in industries

    def test_detect_framework_req_failure(self, tmp_path, monkeypatch):
        """Verify framework detection resilience on requirements.txt read error."""
        monkeypatch.chdir(tmp_path)
        (tmp_path / "requirements.txt").write_text("some content", encoding="utf-8")

        with patch("pathlib.Path.read_text", side_effect=PermissionError("Locked")):
            res = handlers.detect_framework()
            assert res == "Custom"
