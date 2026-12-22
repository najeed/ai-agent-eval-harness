"""
linter.py

Automated quality scoring and linting for AES scenarios.
"""

import json
import logging
from pathlib import Path
from typing import Any

from .utils import crypto


class ScenarioLinter:
    """Analyzes scenarios for quality, validity, and duplicates."""

    def get_quality_tier(self, score: int) -> str:
        """Determines the quality tier based on the lint score."""
        if score >= 90:
            return "GOLD"
        elif score >= 70:
            return "SILVER"
        elif score >= 50:
            return "BRONZE"
        return "UNRANKED"

    def lint(self, target: str | Path | dict[str, Any]) -> dict[str, Any]:
        """Runs a suite of checks on a scenario file or in-memory dictionary."""
        if isinstance(target, dict):
            return self.lint_dict(target, name="scenario.json")

        p = Path(target)
        results = {
            "file": p.name,
            "status": "pass",
            "warnings": [],
            "errors": [],
            "score": 100,
            "tier": "GOLD",
        }

        if not p.exists():
            results["status"] = "fail"
            results["errors"].append("File not found")
            return results

        try:
            import yaml

            with open(p, encoding="utf-8") as f:
                if p.suffix in [".yaml", ".yml", ".aes"]:
                    data = yaml.safe_load(f)
                else:
                    data = json.load(f)
        except Exception as e:
            logging.getLogger(__name__).debug("Failure in ScenarioLinter.lint", exc_info=True)
            results["status"] = "fail"
            results["errors"].append(f"Invalid JSON: {str(e)}")
            results["score"] = 0
            results["tier"] = "UNRANKED"
            return results

        return self.lint_dict(data, name=p.name)

    def lint_dict(self, data: Any, name: str = "scenario.json") -> dict[str, Any]:
        """Runs a suite of checks on a scenario data structure."""
        results = {
            "file": name,
            "status": "pass",
            "warnings": [],
            "errors": [],
            "score": 100,
            "tier": "GOLD",
        }

        # 1. Registry/List Check
        if isinstance(data, list):
            if name == "index.json":
                results["status"] = "pass"
                results["tier"] = "REGISTRY"
                results["score"] = 100
                results["warnings"].append("Registry file ignored by standard scenario linting.")
                return results
            else:
                results["status"] = "fail"
                results["errors"].append("Scenario file must be a JSON object, found list")
                results["score"] = 0
                results["tier"] = "UNRANKED"
                return results

        if not isinstance(data, dict):
            results["status"] = "fail"
            results["errors"].append(
                f"Scenario file must be a JSON object, found {type(data).__name__}"
            )
            results["score"] = 0
            results["tier"] = "UNRANKED"
            return results

        aes_version = data.get("aes_version")
        results["aes_version"] = aes_version

        if aes_version not in [1.4]:
            results["errors"].append(f"Invalid aes_version: {aes_version} (Requires 1.4)")
            results["status"] = "fail"
            results["score"] -= 50

        # Mandatory Top-Level Fields (AES v1.4)
        mandatory_fields = ["aes_version", "metadata", "workflow"]
        for field in mandatory_fields:
            if field not in data or not data[field]:
                results["errors"].append(f"Missing mandatory field: '{field}'")
                results["status"] = "fail"
                results["score"] -= 20

        # Industry can be specified at root or inside metadata
        has_industry = bool(
            data.get("industry")
            or (isinstance(data.get("metadata"), dict) and data["metadata"].get("industry"))
        )
        if not has_industry:
            results["errors"].append("Missing mandatory field: 'industry'")
            results["status"] = "fail"
            results["score"] -= 20

        # Metadata Compliance (v1.3 requirement)
        metadata = data.get("metadata", {})
        if not isinstance(metadata, dict):
            results["errors"].append("Metadata must be a JSON object")
            results["status"] = "fail"
        else:
            if "id" not in metadata:
                results["errors"].append("Missing mandatory forensic identifier: 'metadata.id'")
                results["status"] = "fail"
                results["score"] -= 40
            if "attribution" not in metadata:
                results["warnings"].append("Missing recommended field: 'metadata.attribution'")
                results["score"] -= 10
            if "version" not in metadata:
                results["warnings"].append("Missing recommended field: 'metadata.version'")
                results["score"] -= 5

        # Recommend complexity in metadata (AES v1.4.0 standard)
        if "complexity" not in metadata and "complexity_level" not in data:
            results["warnings"].append(
                "Missing recommended field: 'metadata.complexity' (low/medium/high)"
            )
            results["score"] -= 5

        # 2. Workflow Validation (Nodes & Edges)
        if "workflow" not in data or not isinstance(data["workflow"], dict):
            results["errors"].append(
                "Missing or invalid 'workflow' block (Standard requires nodes/edges)"
            )
            results["status"] = "fail"
        else:
            wf = data["workflow"]
            if "nodes" not in wf or not isinstance(wf["nodes"], list):
                results["errors"].append("Workflow missing 'nodes' array")
                results["status"] = "fail"
            elif len(wf["nodes"]) == 0:
                results["warnings"].append("Workflow has 0 nodes")
                results["score"] -= 20
            else:
                node_ids = set()
                for i, node in enumerate(wf["nodes"]):
                    n_id = node.get("id")
                    if not n_id or "task_description" not in node:
                        results["errors"].append(f"Node {i} missing 'id' or 'task_description'")
                        results["status"] = "fail"
                    if n_id:
                        node_ids.add(n_id)

                    # 2b. Assertion Schema Check (AES v1.4.0 Compliance)
                    expected = node.get("expected_outcome")
                    if expected is not None:
                        if not isinstance(expected, list):
                            results["errors"].append(
                                f"Node '{n_id}' expected_outcome must be an array (AES v1.4.0)"
                            )
                            results["status"] = "fail"
                            results["score"] -= 30
                        elif len(expected) == 0:
                            results["warnings"].append(f"Node '{n_id}' has empty expected_outcome")
                            results["score"] -= 10

                # Edge Integrity
                edges = wf.get("edges", [])
                if not isinstance(edges, list):
                    results["errors"].append("Workflow 'edges' must be a list")
                else:
                    for i, edge in enumerate(edges):
                        if "from" not in edge or "to" not in edge:
                            results["errors"].append(f"Edge {i} missing 'from' or 'to'")
                        elif edge["from"] not in node_ids or edge["to"] not in node_ids:
                            results["errors"].append(
                                f"Edge {i} references invalid node: {edge['from']} -> {edge['to']}"
                            )
                            results["status"] = "fail"

        # 3. Complexity Calculation
        node_count = len(data.get("workflow", {}).get("nodes", []))
        results["complexity"] = {
            "node_count": node_count,
        }

        if results["errors"]:
            results["status"] = "fail"
        elif results["warnings"]:
            results["status"] = "warning"

        # 4. Final Scoring & Tier
        results["score"] = max(0, results["score"])
        results["tier"] = self.get_quality_tier(results["score"])

        return results

    def find_duplicates(self, root_dir: str) -> list[dict[str, Any]]:
        """Identifies scenarios with identical task signatures."""
        hashes = {}
        duplicates = []
        root = Path(root_dir)

        for p in root.glob("**/*.json"):
            try:
                with open(p, encoding="utf-8") as f:
                    data = json.load(f)

                # Create a signature based on workflow nodes
                workflow = data.get("workflow", {})
                sig_payload = workflow.get("nodes", [])

                tasks_str = json.dumps(sig_payload, sort_keys=True)
                signature = crypto.checksum(tasks_str)

                if signature in hashes:
                    duplicates.append({"original": hashes[signature], "duplicate": str(p)})
                else:
                    hashes[signature] = str(p)
            except (
                OSError,
                json.JSONDecodeError,
                UnicodeDecodeError,
                TypeError,
                ValueError,
                AttributeError,
            ):
                logging.getLogger(__name__).debug(
                    "Failure in ScenarioLinter.find_duplicates", exc_info=True
                )
                continue
        return duplicates


def run_lint(path: str) -> bool:
    """CLI handler for linting. Returns True iff all scanned files passed."""
    linter = ScenarioLinter()
    if Path(path).is_file():
        res = linter.lint(path)
        print(json.dumps(res, indent=2))
        return res.get("status") != "fail"
    else:
        # Directory linting
        total = 0
        fails = 0
        for p in Path(path).glob("**/*.json"):
            res = linter.lint(str(p))
            total += 1
            if res["status"] == "fail":
                fails += 1
                print(f"❌ {p.name}: {res['errors']}")
            else:
                status_icon = "✅" if res["status"] == "pass" else "⚠"
                print(f"{status_icon} {p.name}: Score {res['score']} [{res['tier']}]")
        print(f"\nLinting complete. {total} scanned, {fails} failed.")
        return fails == 0


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("Usage: python -m eval_runner.linter <file_or_dir>")
        sys.exit(1)
    run_lint(sys.argv[1])
