"""
Test suite for scenario loading and validation functionality.
"""

import json
import tempfile
from pathlib import Path

import pytest

from eval_runner import loader

pytestmark = pytest.mark.trust_root("empty")


def test_executable_validation_reports_ambiguous_sequential_fanout():
    scenario = {
        "metadata": {"id": "fanout"},
        "workflow": {
            "nodes": [
                {
                    "id": name,
                    "task_description": "Run task",
                    "expected_outcome": [{"target": "message", "expected": "complete"}],
                }
                for name in ("start", "left", "right")
            ],
            "edges": [
                {"source": "start", "target": "left", "type": "sequential"},
                {"source": "start", "target": "right", "type": "sequential"},
            ],
        },
    }
    valid, errors = loader.validate_scenario_structure(scenario)
    assert not valid
    assert any("multiple sequential edges" in error for error in errors)


def test_load_valid_scenario(tmp_path, monkeypatch):
    """Test loading a valid scenario file with proper v1.4 JSON structure."""
    scenario_content = {
        "aes_version": 1.4,
        "description": "A test scenario.",
        "use_case": "Testing",
        "metadata": {
            "name": "test_scenario",
            "id": "test_scenario",
            "compliance_level": "Standard",
        },
        "workflow": {
            "nodes": [
                {
                    "id": "t1",
                    "task_description": "Test task.",
                    "expected_outcome": [
                        {
                            "target": "message",
                            "expected": "Task completes successfully.",
                            "mode": "exact",
                        }
                    ],
                    "required_tools": [],
                    "success_criteria": [],
                }
            ],
            "edges": [],
        },
        "evaluation": {"metrics": []},
    }
    scenario_file = tmp_path / "scenario.json"
    scenario_file.write_text(json.dumps(scenario_content))
    from eval_runner.catalog import ScenarioCatalog

    def unexpected_discovery():
        pytest.fail("An explicit scenario file must not initialize the catalog")

    monkeypatch.setattr(ScenarioCatalog, "get_instance", unexpected_discovery)
    scenario = loader.load_scenario(scenario_file)
    assert scenario["id"] == "test_scenario"


def test_load_invalid_scenario(tmp_path):
    """Test error handling when loading a scenario file with invalid JSON."""
    scenario_file = tmp_path / "bad.json"
    scenario_file.write_text("{not: valid json}")
    with pytest.raises(Exception):  # noqa: B017
        loader.load_scenario(scenario_file)


def test_load_nonexistent_scenario(tmp_path):
    """Test error handling when attempting to load a non-existent scenario file."""
    scenario_file = tmp_path / "nonexistent.json"
    with pytest.raises(FileNotFoundError, match="ensure the catalog is indexed"):
        loader.load_scenario(scenario_file)


def test_load_csv_dataset():
    """Test loading a CSV dataset file."""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False, newline="") as f:
        f.write("name,value\n")
        f.write("alpha,1\n")
        f.write("beta,2\n")
        f.flush()
        temp_path = Path(f.name)

    data = loader.load_dataset(temp_path)
    assert len(data) == 2
    assert data[0]["name"] == "alpha"
    assert data[1]["value"] == "2"
    temp_path.unlink(missing_ok=True)


def test_load_jsonl_dataset():
    """Test loading a JSONL dataset file."""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
        f.write('{"id": 1, "text": "hello"}\n')
        f.write('{"id": 2, "text": "world"}\n')
        f.flush()
        temp_path = Path(f.name)

    data = loader.load_dataset(temp_path)
    assert len(data) == 2
    assert data[0]["id"] == 1
    assert data[1]["text"] == "world"
    temp_path.unlink(missing_ok=True)


def test_load_dataset_file_not_found():
    """Test that loading a non-existent dataset raises FileNotFoundError."""
    with pytest.raises(FileNotFoundError, match="ensure the catalog is indexed"):
        loader.load_dataset(Path("nonexistent/dataset.csv"))


def test_load_dataset_unsupported_format():
    """Test that an unsupported format returns an empty list."""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
        f.write("this is not a dataset\n")
        f.flush()
        temp_path = Path(f.name)

    data = loader.load_dataset(temp_path)
    assert data == []
    temp_path.unlink(missing_ok=True)


def test_load_dataset_single_json(tmp_path):
    """Test loading a single JSON scenario via load_dataset."""
    scenario_file = tmp_path / "test.json"
    scenario_data = {
        "aes_version": 1.4,
        "description": "Test description",
        "industry": "test",
        "metadata": {"name": "Test", "id": "test-123", "compliance_level": "Standard"},
        "workflow": {"nodes": [], "edges": []},
        "evaluation": {"metrics": []},
    }
    scenario_file.write_text(json.dumps(scenario_data))
    results = loader.load_dataset(scenario_file)
    assert len(results) == 1
    assert results[0]["id"] == "test-123"


def test_load_dataset_directory(tmp_path):
    """Test loading multiple scenarios from a directory."""
    (tmp_path / "s1.json").write_text(
        json.dumps(
            {
                "aes_version": 1.4,
                "industry": "i1",
                "description": "d1",
                "metadata": {"name": "S1", "id": "s1", "compliance_level": "Standard"},
                "workflow": {"nodes": [], "edges": []},
                "evaluation": {"metrics": []},
            }
        )
    )
    (tmp_path / "s2.json").write_text(
        json.dumps(
            {
                "aes_version": 1.4,
                "industry": "i2",
                "description": "d2",
                "metadata": {"name": "S2", "id": "s2", "compliance_level": "Standard"},
                "workflow": {"nodes": [], "edges": []},
                "evaluation": {"metrics": []},
            }
        )
    )
    (tmp_path / "other.txt").write_text("not a json")

    results = loader.load_dataset(tmp_path)
    assert len(results) == 2
    ids = [r["id"] for r in results]
    assert "s1" in ids
    assert "s2" in ids


def test_load_scenario_hoists_root_fields_and_keeps_absolute_dataset(tmp_path):
    scen_file = tmp_path / "hoist.json"
    scen_file.write_text(
        json.dumps(
            {
                "aes_version": 1.4,
                "id": "hoisted-id",
                "title": "Hoisted Title",
                "name": "Hoisted Name",
                "industry": "finance",
                "description": "desc",
                "metadata": {"compliance_level": "Standard"},
                "workflow": {"nodes": [], "edges": []},
                "evaluation": {"metrics": []},
            }
        ),
        encoding="utf-8",
    )
    from jsonschema import ValidationError

    loaded = loader.load_scenario(scen_file)
    assert loaded["metadata"]["id"] == "hoisted-id"
    assert loaded["metadata"]["name"] == "Hoisted Name"

    title_only = tmp_path / "title_only.json"
    title_only.write_text(
        json.dumps(
            {
                "aes_version": 1.4,
                "title": "Title Only",
                "metadata": {"id": "t-only", "compliance_level": "Standard"},
                "workflow": {"nodes": [], "edges": []},
                "evaluation": {"metrics": []},
            }
        ),
        encoding="utf-8",
    )
    loaded_title = loader.load_scenario(title_only)
    assert loaded_title["metadata"]["name"] == "Title Only"

    keep_file = tmp_path / "keep.json"
    keep_file.write_text(
        json.dumps(
            {
                "aes_version": 1.4,
                "id": "root-id",
                "title": "Root Title",
                "name": "Root Name",
                "metadata": {"id": "keep-id", "name": "Keep Name", "compliance_level": "Standard"},
                "workflow": {"nodes": [], "edges": []},
                "evaluation": {"metrics": []},
            }
        ),
        encoding="utf-8",
    )
    kept = loader.load_scenario(keep_file)
    assert kept["metadata"]["id"] == "keep-id"
    assert kept["metadata"]["name"] == "Keep Name"

    abs_ds = tmp_path / "abs_ds.json"
    abs_ds.write_text(
        json.dumps(
            {
                "aes_version": 1.4,
                "dataset": {"path": "/abs/data.json"},
                "metadata": {"compliance_level": "Standard", "name": "Abs"},
                "workflow": {"nodes": [], "edges": []},
                "evaluation": {"metrics": []},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValidationError):
        loader.load_scenario(abs_ds)

    bad_meta = tmp_path / "bad_meta.json"
    bad_meta.write_text(
        json.dumps(
            {
                "aes_version": 1.4,
                "metadata": "not-a-dict",
                "workflow": {"nodes": [], "edges": []},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValidationError):
        loader.load_scenario(bad_meta)
