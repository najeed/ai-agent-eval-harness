"""Release-only proof that the wheel contains and imports every adapter package."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest


@pytest.fixture(scope="module")
def _built_wheel(tmp_path_factory) -> Path:
    """Build the distributable wheel once outside the checkout for release packaging tests."""
    if os.getenv("AGENTV_RELEASE_PACKAGING", "").strip().lower() not in {
        "1",
        "true",
        "yes",
        "on",
    }:
        pytest.skip("AGENTV_RELEASE_PACKAGING=1 enables artifact validation")

    build_root = tmp_path_factory.mktemp("wheel_build")
    project = Path(__file__).resolve().parents[2]
    source = build_root / "source"
    source.mkdir()
    for name in ("pyproject.toml", "README.md", "LICENSE"):
        if (project / name).is_file():
            shutil.copy2(project / name, source / name)
    for name in ("eval_runner", "agentv_runtime", "dataproc_engine", "industries", "spec"):
        shutil.copytree(
            project / name,
            source / name,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".agentv", "jails"),
        )
    wheels = build_root / "wheels"
    # Building package files must not inherit the parent's pytest/coverage
    # instrumentation or resolve anything from an index. Runtime imports are
    # verified separately below, against the installed wheel.
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("COV_CORE_")
        and key not in {"COVERAGE_PROCESS_START", "COVERAGE_PROCESS_CONFIG", "PYTHONPATH"}
    }
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "--disable-pip-version-check",
            "--no-input",
            "--log",
            str(build_root / "build.log"),
            "wheel",
            "--no-index",
            "--no-deps",
            "--no-build-isolation",
            "--config-settings=quiet=true",
            "--wheel-dir",
            str(wheels),
            str(source),
        ],
        check=True,
        timeout=900,
        capture_output=True,
        cwd=source,
        env=environment,
    )
    return next(wheels.glob("agentv_runtime-*.whl"))


@pytest.mark.release_packaging
def test_mutation_package_installs_and_imports_from_wheel(tmp_path: Path, _built_wheel: Path):
    """Keep all build output outside the checkout and prove wheel-owned module imports."""
    if os.getenv("AGENTV_RELEASE_PACKAGING", "").strip() != "1":
        pytest.skip("AGENTV_RELEASE_PACKAGING=1 enables artifact validation")
    environment = tmp_path / "installed"
    subprocess.run([sys.executable, "-m", "venv", str(environment)], check=True, timeout=180)
    python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    subprocess.run(
        [str(python), "-m", "pip", "install", "--no-deps", str(_built_wheel)],
        check=True,
        timeout=120,
        capture_output=True,
    )
    # Reuse already validated third-party dependencies, after the clean venv's
    # own site-packages; every first-party module must come from the wheel.
    discovery = "\n".join(
        [
            "import sys, importlib, pkgutil, pathlib",
            "sys.path.append(sys.argv[1])",
            "import eval_runner.mutations as mutations",
            "root = pathlib.Path(sys.prefix).resolve()",
            "modules = list(pkgutil.walk_packages(mutations.__path__, mutations.__name__ + '.'))",
            "assert len(modules) >= 10",
            "for item in modules:",
            "    module = importlib.import_module(item.name)",
            "    location = pathlib.Path(module.__file__).resolve()",
            "    assert location.is_relative_to(root), str(location)",
            "for name in ('eval_runner.simulation_safety', 'eval_runner.database_observation'):",
            "    module = importlib.import_module(name)",
            "    assert pathlib.Path(module.__file__).resolve().is_relative_to(root)",
            "assert importlib.util.find_spec('eval_runner.mutator') is None",
            "from eval_runner.loader import get_internal_spec_root, get_scenario_validator",
            "assert get_internal_spec_root().resolve().is_relative_to(root)",
            "assert (get_internal_spec_root() / 'aes/aes.schema.json').is_file()",
            "assert get_scenario_validator().schema['title'] == 'AES Root Schema (v1.4.0)'",
            "print(len(modules), 'wheel-owned mutation modules imported')",
        ]
    )
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    completed = subprocess.run(
        [str(python), "-c", discovery, sysconfig.get_paths()["purelib"]],
        cwd=environment,
        env=env,
        check=True,
        timeout=90,
        capture_output=True,
        text=True,
    )
    assert "wheel-owned mutation modules imported" in completed.stdout


@pytest.mark.release_packaging
def test_wheel_installs_and_discovers_all_adapter_modules(
    tmp_path: Path, _built_wheel: Path
) -> None:
    """Install the built wheel into a clean venv and import every adapter module."""
    venv_dir = tmp_path / "venv"
    subprocess.run(
        [sys.executable, "-m", "venv", str(venv_dir)],
        check=True,
        timeout=180,
    )

    venv_python = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    subprocess.run(
        [str(venv_python), "-m", "pip", "install", "--no-deps", str(_built_wheel)],
        check=True,
        timeout=120,
    )

    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    discovery = "\n".join(
        [
            "import sys, importlib, pkgutil",
            "sys.path.append(sys.argv[1])",
            "import eval_runner.adapters as adapters",
            "modules = pkgutil.walk_packages(adapters.__path__, adapters.__name__ + '.')",
            "modules = sorted(module.name for module in modules)",
            "assert modules, 'wheel contains no adapter modules'",
            "for module in modules: importlib.import_module(module)",
            "print('\\n'.join(modules))",
        ]
    )
    completed = subprocess.run(
        [str(venv_python), "-c", discovery, sysconfig.get_paths()["purelib"]],
        cwd=venv_dir,
        env=environment,
        check=True,
        text=True,
        capture_output=True,
        timeout=120,
    )

    assert "eval_runner.adapters.openapi" in completed.stdout
    assert "eval_runner.adapters.openai" in completed.stdout


@pytest.mark.release_packaging
def test_wheel_separates_dataset_and_embedding_extras(_built_wheel):
    from email.parser import Parser
    from zipfile import ZipFile

    from packaging.requirements import Requirement

    with ZipFile(_built_wheel) as archive:
        metadata_path = next(
            name for name in archive.namelist() if name.endswith(".dist-info/METADATA")
        )
        metadata = Parser().parsestr(archive.read(metadata_path).decode())
    assert {"datasets", "embeddings", "nlp"} <= set(metadata.get_all("Provides-Extra"))
    assert "framework-crewai" not in metadata.get_all("Provides-Extra")
    requirements = [Requirement(value) for value in metadata.get_all("Requires-Dist")]

    def selected(extra):
        return {
            requirement.name.lower().replace("_", "-")
            for requirement in requirements
            if requirement.marker is None or requirement.marker.evaluate({"extra": extra})
        }

    assert "datasets" in selected("datasets")
    assert not {"sentence-transformers", "transformers", "torch"} & selected("datasets")
    assert {"sentence-transformers", "transformers"} <= selected("embeddings")
    assert "datasets" not in selected("embeddings")
    union = [
        requirement
        for requirement in requirements
        if requirement.name == "agentv-runtime"
        and requirement.marker is not None
        and requirement.marker.evaluate({"extra": "nlp"})
    ]
    assert len(union) == 1 and union[0].extras == {"datasets", "embeddings"}


@pytest.mark.release_packaging
@pytest.mark.parametrize("extra", ["datasets", "embeddings", "nlp"])
def test_capability_extra_clean_offline_install(tmp_path, _built_wheel, extra):
    import hashlib

    from packaging.utils import parse_wheel_filename

    wheelhouse = tmp_path / "wheelhouse"
    wheelhouse.mkdir()
    environment = {**os.environ, "PYTHON_DOTENV_DISABLED": "1", "HF_HUB_OFFLINE": "1"}
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "download",
            "--only-binary=:all:",
            "--dest",
            str(wheelhouse),
            f"{_built_wheel}[{extra}]",
        ],
        check=True,
        capture_output=True,
        timeout=900,
        env=environment,
    )
    lock = tmp_path / "requirements.lock"
    lock.write_text(
        "".join(
            f"{parse_wheel_filename(path.name)[0]}=={parse_wheel_filename(path.name)[1]} "
            f"--hash=sha256:{hashlib.sha256(path.read_bytes()).hexdigest()}\n"
            for path in sorted(wheelhouse.glob("*.whl"))
        )
    )
    installed = tmp_path / "clean"
    subprocess.run([sys.executable, "-m", "venv", str(installed)], check=True, timeout=180)
    python = installed / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    subprocess.run(
        [
            str(python),
            "-I",
            "-m",
            "pip",
            "install",
            "--no-index",
            "--only-binary=:all:",
            "--require-hashes",
            "--find-links",
            str(wheelhouse),
            "-r",
            str(lock),
        ],
        check=True,
        capture_output=True,
        timeout=900,
        cwd=tmp_path,
        env=environment,
    )
    subprocess.run(
        [str(python), "-I", "-m", "pip", "check"],
        check=True,
        capture_output=True,
        cwd=tmp_path,
        env=environment,
        timeout=120,
    )
    code = (
        "extra = "
        + repr(extra)
        + "\n"
        + """
import importlib.metadata, json, pathlib, sys
names = {d.metadata['Name'].lower().replace('_', '-') for d in importlib.metadata.distributions()}
prefix = pathlib.Path(sys.prefix).resolve()
if extra in {'datasets', 'nlp'}:
    from datasets import Dataset, load_dataset
    import eval_runner.benchmarks._dataset as ingestion
    assert 'datasets' in names
    assert pathlib.Path(ingestion.__file__).resolve().is_relative_to(prefix)
    fixture = pathlib.Path('rows.json')
    fixture.write_text(json.dumps([{'question': 'fixture', 'answer': 'ok'}]))
    assert ingestion._read_rows(str(fixture)) == [{'question': 'fixture', 'answer': 'ok'}]
    assert Dataset.from_dict({'answer': ['ok']})[0]['answer'] == 'ok'
    assert load_dataset('json', data_files=str(fixture), split='train',
        cache_dir='dataset-cache')[0]['answer'] == 'ok'
else:
    assert 'datasets' not in names
if extra in {'embeddings', 'nlp'}:
    from sentence_transformers import SentenceTransformer, models
    import eval_runner.handlers.scenarios as classification
    assert {'sentence-transformers', 'transformers', 'torch'} <= names
    assert pathlib.Path(classification.__file__).resolve().is_relative_to(prefix)
    # A deterministic local model exercises the installed semantic call path.
    # It does not qualify the production pretrained model or its asset custody.
    industries = ['finance', 'healthcare', 'legal', 'retail', 'technology']
    SentenceTransformer(modules=[models.BoW(industries)]).save('all-MiniLM-L6-v2')
    result = classification.classify_scenario({'title': 'finance'})
    assert result['industry'] == 'finance' and result['confidence'] > 0.99, result
else:
    assert not names.intersection({'sentence-transformers', 'transformers', 'torch'})
"""
    )
    subprocess.run(
        [str(python), "-I", "-c", code],
        check=True,
        capture_output=True,
        cwd=tmp_path,
        env=environment,
        timeout=180,
    )


@pytest.mark.release_packaging
@pytest.mark.parametrize("python_version,abi", [("3.12", "cp312"), ("3.14", "cp314")])
def test_current_crewai_candidate_is_explicitly_unqualified(_built_wheel, python_version, abi):
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "--isolated",
            "install",
            "--dry-run",
            "--ignore-installed",
            "--only-binary=:all:",
            "--python-version",
            python_version,
            "--platform",
            "win_amd64",
            "--implementation",
            "cp",
            "--abi",
            abi,
            "--index-url",
            "https://pypi.org/simple",
            str(_built_wheel),
            "crewai==1.15.52",
        ],
        capture_output=True,
        text=True,
        timeout=300,
    )
    message = result.stdout + result.stderr
    assert result.returncode != 0, message
    assert "crewai" in message.lower(), message
    if python_version == "3.12":
        assert "conflict" in message.lower() and ("httpx" in message or "pydantic" in message), (
            message
        )
    else:
        assert "Requires-Python" in message and "3.14" in message, message
