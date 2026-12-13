"""
handlers/scenarios.py

Logic for scenario-related commands (AES, lint, inspect, etc.)
"""

import json
import logging
import os
from pathlib import Path

from jsonschema.validators import validator_for
from referencing import Registry, Resource


def __getattr__(name: str):
    """PEP 562: Lazy-load submodules on demand for fast CLI startup and mock compatibility."""
    if name == "yaml":
        import yaml

        globals()["yaml"] = yaml
        return yaml
    if name in {
        "catalog",
        "drift_importer",
        "linter",
        "loader",
        "scaffold",
        "spec_parser",
    }:
        import importlib

        mod = importlib.import_module(f"eval_runner.{name}")
        globals()[name] = mod
        return mod
    raise AttributeError(f"module '{__name__}' has no attribute '{name}'")


def classify_scenario(scenario: dict) -> dict:
    """
    Industrially classifies a scenario based on its title and description.
    Uses semantic similarity mapping to industries for metadata enrichment.
    """
    # [Industrial Optimization] Check for explicit industry metadata first
    metadata = scenario.get("metadata", {})
    explicit_industry = metadata.get("industry")
    if explicit_industry:
        # Map common synonyms to standard taxonomy
        mapping = {
            "finance": "fintech",
            "healthcare": "medical",
            "legal": "legal",
            "retail": "retail",
            "technology": "technology",
        }
        return {
            "industry": mapping.get(explicit_industry.lower(), explicit_industry),
            "confidence": 1.0,
        }

    try:
        # Lazy loading of ML components for industrial performance
        from sentence_transformers import SentenceTransformer, util

        model = SentenceTransformer("all-MiniLM-L6-v2")

        # Industry labels and their embeddings (Industrial Taxonomy)
        industries = ["finance", "healthcare", "legal", "retail", "technology"]
        industry_embeddings = model.encode(industries)

        text = f"{scenario.get('title', '')} {scenario.get('description', '')}"
        text_embedding = model.encode(text)

        # Calculate cosine similarity (Industrial standard for semantic mapping)
        cos_sim = util.cos_sim(text_embedding, industry_embeddings)[0]
        top_idx = cos_sim.argmax()

        return {
            "industry": industries[top_idx],
            "confidence": float(cos_sim[top_idx]),
        }
    except Exception:
        # Fallback to generic if ML components are missing or fail
        logging.getLogger(__name__).debug("Failure in classify_scenario", exc_info=True)
        return {"industry": "generic", "confidence": 0.0}


async def handle_aes_validate(args):
    """Handler for 'aes validate' command."""
    try:
        schema_path = Path(__file__).parent.parent.parent / "spec" / "aes" / "aes.schema.json"
        with open(schema_path) as f:
            schema = json.load(f)

        # Industrial Migration: Use referencing.Registry instead of deprecated RefResolver
        def _get_definitions():
            defs = {}
            defs_dir = schema_path.parent / "definitions"
            if defs_dir.exists():
                for fpath in defs_dir.glob("*.json"):
                    with open(fpath) as f_def:
                        defs[f"definitions/{fpath.name}"] = json.load(f_def)
            return defs

        definitions = _get_definitions()
        registry = Registry()
        for ref_path, def_schema in definitions.items():
            registry = registry.with_resource(
                uri=ref_path, resource=Resource.from_contents(def_schema)
            )

        path = Path(args.path)
        if path.is_file():
            files = [path]
        else:
            files = list(path.glob("*.aes.yaml")) + list(path.glob("*.json"))

        if not files:
            print(f"❌ Error: No AES scenarios found at path: {args.path}")
            return 1

        success_count = 0
        for f_path in files:
            try:
                with open(f_path) as f:
                    if f_path.suffix == ".yaml" or f_path.suffix == ".aes.yaml":
                        import yaml

                        data = yaml.safe_load(f)
                    else:
                        data = json.load(f)

                validator_cls = validator_for(schema)
                validator = validator_cls(schema, registry=registry)
                validator.validate(data)
                ver = data.get("aes_version", "unknown")
                print(f"✔ {f_path.name}: Valid (AES v{ver})")
                success_count += 1

                # Industrial Export Logic (v1.2.3)
                if getattr(args, "export", None):
                    import yaml

                    export_path = Path(args.export)
                    export_path.parent.mkdir(parents=True, exist_ok=True)
                    with open(export_path, "w", encoding="utf-8") as yf:
                        yaml.safe_dump(data, yf, sort_keys=False, indent=2)
                    print(f"⚙ Exported stabilized AES.YAML to: {export_path}")
            except Exception as e:
                logging.getLogger(__name__).debug("Failure in handle_aes_validate", exc_info=True)
                print(f"✘ {f_path.name}: Invalid - {str(e)}")

        return 0 if success_count == len(files) else 1
    except Exception as e:
        logging.getLogger(__name__).debug("Failure in handle_aes_validate", exc_info=True)
        print(f"❌ [ERROR] AES Validation FAILED: {e}")
        return 1


async def handle_inspect(args):
    """Handler for 'inspect' command."""
    try:
        # Lazy Import: Defer 'loader' so inspection doesn't pull in heavy benchmark harnesses
        from .. import loader

        path_input = getattr(args, "scenario_path", None) or getattr(args, "path", "")
        scenario = loader.load_scenario(path_input)
        print("\n" + "=" * 60)
        print(f"{'SCENARIO INSPECTOR':^60}")
        print("=" * 60)
        metadata = scenario.get("metadata", {})
        print(f"ID:          {metadata.get('id', 'unknown')}")
        print(f"Name:        {metadata.get('name', 'Untitled')}")
        print(f"Industry:    {scenario.get('industry')}")
        print(f"Workflow:    {len(scenario.get('workflow', {}).get('nodes', []))} nodes")
        print("-" * 60)
        print(f"Description: {scenario.get('description')}")
        print("=" * 60)
        return 0
    except Exception as e:
        logging.getLogger(__name__).debug("Failure in handle_inspect", exc_info=True)
        print(f"❌ [ERROR] Failed to inspect scenario: {e}")
        return 1


async def handle_lint(args):
    """Handler for 'lint' command."""
    try:
        # Lazy Import: Defer 'linter' to avoid loading AST analysis components during CLI startup
        from .. import linter

        linter.run_lint(args.target)
        return 0
    except Exception as e:
        logging.getLogger(__name__).debug("Failure in handle_lint", exc_info=True)
        print(f"❌ [ERROR] Linting FAILED: {e}")
        return 1


async def handle_list(args):
    """Handler for 'list' command."""
    try:
        # Lazy Import: Defer 'catalog' to avoid eager disk scanning of scenario repositories
        from .. import catalog

        cat = catalog.ScenarioCatalog()
        if getattr(args, "refresh", False):
            cat.build_index()
        else:
            cat.load_index()
        catalog.list_scenarios(query=getattr(args, "search", None))
        return 0
    except Exception as e:
        logging.getLogger(__name__).debug("Failure in handle_list", exc_info=True)
        print(f"❌ [ERROR] Failed to list scenarios: {e}")
        return 1


async def handle_catalog_search(args):
    """Handler for 'catalog-search' command."""
    try:
        # Lazy Import: Defer 'catalog' until search is requested
        from .. import catalog

        cat = catalog.ScenarioCatalog()
        results = cat.search(args.query)
        for r in results:
            print(f" - {r.get('id', 'unknown')}: {r.get('title', 'Untitled')}")
        return 0
    except Exception as e:
        logging.getLogger(__name__).debug("Failure in handle_catalog_search", exc_info=True)
        print(f"❌ [ERROR] Catalog search FAILED: {e}")
        return 1


async def handle_mutate(args):
    """Handler for 'mutate' command."""
    try:
        # Lazy Import: Defer 'mutator' to prevent loading transformation heuristics at startup
        from ..mutations import mutator

        if not os.path.exists(args.input):
            print(f"❌ Error: Mutation input file not found: {args.input}")
            return 1
        with open(args.input, encoding="utf-8") as f:
            scenario = json.load(f)
        mutated = mutator.mutate_scenario(scenario, args.type, seed=getattr(args, "seed", None))

        # Automated Scenario Linting on Mutant
        from .. import linter

        scenario_linter = linter.ScenarioLinter()
        lint_res = scenario_linter.lint_dict(mutated, name=Path(args.input).name)
        from ..mutations.generation import validate_variant

        lint_res = validate_variant(mutated, lint_res)
        if lint_res["status"] == "pass":
            status_icon = "✅"
        elif lint_res["status"] == "warning":
            status_icon = "⚠️"
        else:
            status_icon = "❌"
        print(f"[{lint_res['tier']}] Lint Score: {lint_res['score']}/100 {status_icon}")
        for err in lint_res.get("errors", []):
            print(f"  ❌ Error: {err}")
        for warn in lint_res.get("warnings", []):
            print(f"  ⚠️ Warning: {warn}")

        if lint_res["status"] == "fail":
            return 1
        output_path = Path(args.output or "mutated.json")
        mutator.save_mutated_scenario(mutated, output_path)
        print(f"✅ Mutation complete! Variant saved to: {output_path}")
        return 0
    except Exception as e:
        logging.getLogger(__name__).debug("Failure in handle_mutate", exc_info=True)
        print(f"❌ [ERROR] Mutation FAILED: {e}")
        return 1


async def handle_spec_to_eval(args):
    """Handler for 'spec-to-eval' command."""
    try:
        # Lazy Import: Defer 'spec_parser' to avoid loading LLM providers and PRD compilers
        from .. import spec_parser

        if not os.path.exists(args.input):
            print(f"❌ Error: Spec input file not found: {args.input}")
            return 1
        with open(args.input, encoding="utf-8") as f:
            markdown_text = f.read()
        scenario = await spec_parser.parse_markdown_to_scenario(markdown_text)
        output_path = Path(args.output or "scenario.json")
        spec_parser.save_scenario_json(scenario, output_path)
        print(f"✅ Conversion complete! Scenario saved to: {output_path}")
        return 0
    except Exception as e:
        logging.getLogger(__name__).debug("Failure in handle_spec_to_eval", exc_info=True)
        print(f"❌ [ERROR] Conversion FAILED: {e}")
        return 1


async def handle_import_drift(args):
    """Handler for 'import-drift' command."""
    try:
        # Lazy Import: Defer 'drift_importer' until drift conversion is executed
        from .. import drift_importer

        result = drift_importer.import_trace_as_scenario(
            Path(args.input),
            format=args.format,
            expectations_path=Path(args.expectations),
            scenario_id=args.scenario_id,
            execution_mode=args.execution_mode,
            industry=args.industry,
            output_path=Path(args.output),
        )
        print(json.dumps(result))
        return 0
    except Exception:
        logging.getLogger(__name__).debug("Failure in handle_import_drift", exc_info=True)
        print("Drift import failed; check trace format, reviewed assertions and fresh output path")
        return 1


async def handle_scenario_generate(args):
    """Handler for 'scenario generate' command."""
    try:
        # Lazy Import: Defer 'scaffold' until interactive generator wizard is invoked
        from .. import scaffold

        scaffold.generate_interactive()
        return 0
    except Exception as e:
        logging.getLogger(__name__).debug("Failure in handle_scenario_generate", exc_info=True)
        print(f"❌ [ERROR] Scenario generation FAILED: {e}")
        return 1


async def handle_catalog_refresh(args):
    """Handler for 'catalog-refresh' command."""
    try:
        # Lazy Import: Defer 'catalog' until refresh is invoked
        from .. import catalog

        cat = catalog.ScenarioCatalog()
        cat.build_index()
        print("✅ Catalog index refreshed.")
        return 0
    except Exception as e:
        logging.getLogger(__name__).debug("Failure in handle_catalog_refresh", exc_info=True)
        print(f"❌ [ERROR] Catalog refresh FAILED: {e}")
        return 1
