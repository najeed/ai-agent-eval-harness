#!/usr/bin/env python3
"""
Industrial Compliance & License Synchronization Tool
Scans dependencies across eval_runner (root pyproject.toml), dataproc_engine,
ui/visual-console, vscode-extension, and docs. Automatically updates COMPLIANCE.md,
NOTICE, requirements.txt, and validates/populates required files in LICENSES/.

Usage:
    python tools/ci/sync_compliance.py         # Updates files if needed
    python tools/ci/sync_compliance.py --check # CI verification mode (non-zero if drift)
"""

import argparse
import json
import re
import sys
from pathlib import Path

try:
    import tomllib
except ImportError:
    import tomli as tomllib  # type: ignore

REPO_ROOT = Path(__file__).resolve().parent.parent.parent

LICENSES_DIR = REPO_ROOT / "LICENSES"
COMPLIANCE_FILE = REPO_ROOT / "COMPLIANCE.md"
NOTICE_FILE = REPO_ROOT / "NOTICE"
REQUIREMENTS_FILE = REPO_ROOT / "requirements.txt"
PYPROJECT_FILE = REPO_ROOT / "pyproject.toml"
DATAPROC_DIR = REPO_ROOT / "dataproc_engine"
DATAPROC_PYPROJECT = DATAPROC_DIR / "pyproject.toml"
DATAPROC_REQUIREMENTS = DATAPROC_DIR / "requirements.txt"

# First-party distributions are never third-party dependencies. The runtime and
# the control plane reference each other through self-referencing extras, so they
# must be excluded wherever requirements are scanned for license inventory.
FIRST_PARTY_DISTRIBUTIONS = frozenset({"agentv-runtime", "agentv-control-plane"})

# Composite extras only aggregate other extras of the same distribution.
COMPOSITE_EXTRAS = frozenset({"all", "ci", "frameworks", "langchain-all", "control-plane"})

_REQUIREMENT_PATTERN = re.compile(
    r"^([a-zA-Z0-9_\-\.]+)\s*(?:\[([^\]]*)\])?\s*(?:==|>=|<=|~=|>|<)?(.*)$"
)


class UnknownLicenseError(RuntimeError):
    """A scanned dependency has no reviewed license entry."""


def canonical_name(name: str) -> str:
    """PEP 503 normalization, so Flask/flask and my_pkg/my-pkg compare equal."""
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_requirement(requirement: str) -> tuple[str, str, tuple[str, ...]] | None:
    """Split a requirement into (name, version-or-'latest', extras).

    Extras (`name[extra]`) are returned separately and never leak into the version.
    """
    match = _REQUIREMENT_PATTERN.match(requirement.split(";")[0].strip())
    if not match:
        return None
    extras = tuple(e.strip() for e in (match.group(2) or "").split(",") if e.strip())
    return match.group(1).strip(), match.group(3).strip() or "latest", extras


def first_party_names(source_file: Path) -> frozenset[str]:
    """First-party distribution names, including the scanned project's own name."""
    names = set(FIRST_PARTY_DISTRIBUTIONS)
    try:
        own = tomllib.loads(source_file.read_text(encoding="utf-8")).get("project", {})
    except (tomllib.TOMLDecodeError, OSError, UnicodeDecodeError):
        own = {}
    if own.get("name"):
        names.add(canonical_name(own["name"]))
    return frozenset(names)


# Standard known license mappings & files
KNOWN_LICENSE_FILES: dict[str, str] = {
    "MIT": "MIT.txt",
    "Apache 2.0": "Apache-2.0.txt",
    "Apache-2.0": "Apache-2.0.txt",
    "BSD": "BSD-3-Clause.txt",
    "BSD-3-Clause": "BSD-3-Clause.txt",
    "BSD-2-Clause": "BSD-2-Clause.txt",
    "ISC": "ISC.txt",
    "HPND": "HPND.txt",
    "Apache 2.0 / BSD": "Apache-2.0.txt",
    "Apache 2.0 / BSD-3-Clause": "Apache-2.0.txt",
    "MPL-2.0": "MPL-2.0.txt",
}

# Fallback known licenses for Python packages when metadata is generic
PYTHON_LICENSE_MAP: dict[str, tuple[str, str]] = {
    "aiohttp": ("Apache 2.0", "Apache-2.0.txt"),
    "Flask": ("BSD-3-Clause", "BSD-3-Clause.txt"),
    "flask-cors": ("MIT", "MIT.txt"),
    "Werkzeug": ("BSD-3-Clause", "BSD-3-Clause.txt"),
    "requests": ("Apache 2.0", "Apache-2.0.txt"),
    "jsonschema": ("MIT", "MIT.txt"),
    "PyYAML": ("MIT", "MIT.txt"),
    "sentence-transformers": ("Apache 2.0", "Apache-2.0.txt"),
    "numpy": ("BSD-3-Clause", "BSD-3-Clause.txt"),
    "sqlalchemy": ("MIT", "MIT.txt"),
    "datasets": ("Apache 2.0", "Apache-2.0.txt"),
    "PyJWT": ("MIT", "MIT.txt"),
    "http-message-signatures": ("Apache 2.0", "Apache-2.0.txt"),
    "cryptography": ("Apache 2.0 / BSD", "Apache-2.0.txt"),
    "opentelemetry-api": ("Apache 2.0", "Apache-2.0.txt"),
    "opentelemetry-sdk": ("Apache 2.0", "Apache-2.0.txt"),
    "google-genai": ("Apache 2.0", "Apache-2.0.txt"),
    "pypdf": ("BSD-3-Clause", "BSD-3-Clause.txt"),
    "python-docx": ("MIT", "MIT.txt"),
    "python-dotenv": ("BSD-3-Clause", "BSD-3-Clause.txt"),
    "psutil": ("BSD-3-Clause", "BSD-3-Clause.txt"),
    "pandas": ("BSD-3-Clause", "BSD-3-Clause.txt"),
    "click": ("BSD-3-Clause", "BSD-3-Clause.txt"),
    "pydantic": ("MIT", "MIT.txt"),
    "pyarrow": ("Apache 2.0", "Apache-2.0.txt"),
    "httpx": ("BSD-3-Clause", "BSD-3-Clause.txt"),
    "GitPython": ("BSD-3-Clause", "BSD-3-Clause.txt"),
    "urllib3": ("MIT", "MIT.txt"),
    "Authlib": ("BSD-3-Clause", "BSD-3-Clause.txt"),
    "langchain": ("MIT", "MIT.txt"),
    "langchain-core": ("MIT", "MIT.txt"),
    "langchain-openai": ("MIT", "MIT.txt"),
    "langchain-anthropic": ("MIT", "MIT.txt"),
    "langchain-google-genai": ("Apache 2.0", "Apache-2.0.txt"),
    "langchain-ollama": ("MIT", "MIT.txt"),
    "langgraph": ("MIT", "MIT.txt"),
    "langserve": ("MIT", "MIT.txt"),
    "ag2": ("Apache 2.0", "Apache-2.0.txt"),
    "crewai": ("MIT", "MIT.txt"),
    "dulwich": ("Apache 2.0", "Apache-2.0.txt"),
    "langsmith": ("MIT", "MIT.txt"),
    "lxml": ("BSD-3-Clause", "BSD-3-Clause.txt"),
    "Pillow": ("HPND", "HPND.txt"),
    "cyclecore-pq": ("MIT", "MIT.txt"),
    "idna": ("BSD-3-Clause", "BSD-3-Clause.txt"),
    "weasyprint": ("BSD-3-Clause", "BSD-3-Clause.txt"),
    "reportlab": ("BSD-3-Clause", "BSD-3-Clause.txt"),
    "certifi": ("MPL-2.0", "MPL-2.0.txt"),
    "transformers": ("Apache 2.0", "Apache-2.0.txt"),
}

# Fallback known licenses for NPM packages
NPM_LICENSE_MAP: dict[str, tuple[str, str]] = {
    "@astrojs/markdown-remark": ("MIT", "MIT.txt"),
    "@monaco-editor/react": ("MIT", "MIT.txt"),
    "@tanstack/react-query": ("MIT", "MIT.txt"),
    "@xyflow/react": ("MIT", "MIT.txt"),
    "cmdk": ("MIT", "MIT.txt"),
    "dagre": ("MIT", "MIT.txt"),
    "lucide-react": ("ISC", "ISC.txt"),
    "react": ("MIT", "MIT.txt"),
    "react-diff-viewer-continued": ("Apache 2.0", "Apache-2.0.txt"),
    "react-dom": ("MIT", "MIT.txt"),
    "react-router-dom": ("MIT", "MIT.txt"),
    "recharts": ("Apache 2.0", "Apache-2.0.txt"),
    "tailwindcss": ("MIT", "MIT.txt"),
    "flatted": ("ISC", "ISC.txt"),
    "@astrojs/starlight": ("MIT", "MIT.txt"),
    "astro": ("MIT", "MIT.txt"),
    "sharp": ("Apache 2.0", "Apache-2.0.txt"),
    "monaco-editor": ("MIT", "MIT.txt"),
}

_PYTHON_LICENSES = {canonical_name(name): entry for name, entry in PYTHON_LICENSE_MAP.items()}


def python_license(name: str) -> tuple[str, str]:
    """Reviewed license for a Python distribution; never guessed."""
    try:
        return _PYTHON_LICENSES[canonical_name(name)]
    except KeyError:
        raise UnknownLicenseError(
            f"Python package '{name}' has no reviewed license in PYTHON_LICENSE_MAP"
        ) from None


def npm_license(name: str) -> tuple[str, str]:
    """Reviewed license for an npm package; never guessed."""
    try:
        return NPM_LICENSE_MAP[name]
    except KeyError:
        raise UnknownLicenseError(
            f"npm package '{name}' has no reviewed license in NPM_LICENSE_MAP"
        ) from None


def normalize_license(raw: str) -> tuple[str, str]:
    """Resolves license label and corresponding license file."""
    clean = (raw or "").strip()
    if not clean:
        raise UnknownLicenseError("Empty license declaration")
    if clean in KNOWN_LICENSE_FILES:
        return (clean, KNOWN_LICENSE_FILES[clean])
    if "Apache" in clean:
        return ("Apache 2.0", "Apache-2.0.txt")
    if "BSD" in clean:
        return ("BSD-3-Clause", "BSD-3-Clause.txt")
    if "MIT" in clean:
        return ("MIT", "MIT.txt")
    if "ISC" in clean:
        return ("ISC", "ISC.txt")
    raise UnknownLicenseError(f"Unrecognized license declaration: {clean!r}")


def scan_python_packages(
    source_file: Path,
) -> list[dict[str, str]]:
    """Extracts package dependencies from requirements.txt or pyproject.toml."""
    packages: list[dict[str, str]] = []
    if not source_file.exists():
        return packages

    text = source_file.read_text(encoding="utf-8")
    names: list[tuple[str, str]] = []
    first_party = first_party_names(source_file)

    def collect(requirement: str) -> None:
        parsed = parse_requirement(requirement)
        if parsed and canonical_name(parsed[0]) not in first_party:
            names.append((parsed[0], parsed[1]))

    if source_file.name == "requirements.txt":
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            collect(line)
    elif source_file.name == "pyproject.toml":
        try:
            data = tomllib.loads(text)
            for dep in data.get("project", {}).get("dependencies", []):
                collect(dep)
        except (tomllib.TOMLDecodeError, OSError, KeyError, TypeError, ValueError) as exc:
            sys.stderr.write(f"  [WARN] TOML parse fallback for {source_file.name}: {exc}\n")
            # Fallback regex parsing
            in_deps = False
            for line in text.splitlines():
                line = line.strip()
                if line.startswith("dependencies = ["):
                    in_deps = True
                    continue
                if in_deps:
                    if line.startswith("]"):
                        in_deps = False
                        continue
                    clean_line = line.strip("\",' ").strip()
                    if clean_line:
                        collect(clean_line)

    # Resolve metadata & licenses
    seen = set()
    for name, ver in names:
        if canonical_name(name) in seen:
            continue
        seen.add(canonical_name(name))

        # Never resolve an unconstrained requirement from installed metadata:
        # that makes generated compliance artifacts platform-dependent. The
        # license is likewise a pure function of the reviewed map, never a guess.
        lic_name, lic_file = python_license(name)

        packages.append(
            {
                "name": name,
                "version": ver,
                "license": lic_name,
                "license_file": lic_file,
            }
        )
    return packages


def scan_python_optional_packages(
    source_file: Path,
) -> list[dict[str, str]]:
    """Extracts optional/extras dependencies from pyproject.toml."""
    packages: list[dict[str, str]] = []
    if not source_file.exists():
        return packages

    text = source_file.read_text(encoding="utf-8")
    names: list[tuple[str, str]] = []
    first_party = first_party_names(source_file)

    try:
        data = tomllib.loads(text)
        opt_deps = data.get("project", {}).get("optional-dependencies", {})
        # Composite meta-extras only re-select other extras; real third-party
        # requirements are inventoried from the standalone extras. Self-references
        # (`agentv-runtime[...]`) carry no third-party requirement of their own.
        for group, items in opt_deps.items():
            if group in COMPOSITE_EXTRAS:
                continue
            for item in items:
                parsed = parse_requirement(item)
                if parsed and canonical_name(parsed[0]) not in first_party:
                    names.append((parsed[0], parsed[1]))

        # Also harvest literal third-party pins defined only within composite groups
        existing_names = {canonical_name(n) for n, _ in names}
        for group in sorted(COMPOSITE_EXTRAS):
            for item in opt_deps.get(group, []):
                parsed = parse_requirement(item)
                if not parsed or canonical_name(parsed[0]) in first_party:
                    continue
                if canonical_name(parsed[0]) not in existing_names:
                    names.append((parsed[0], parsed[1]))
                    existing_names.add(canonical_name(parsed[0]))
    except (tomllib.TOMLDecodeError, OSError, KeyError, TypeError, ValueError) as exc:
        sys.stderr.write(
            f"  [WARN] Failed to parse optional dependencies from {source_file.name}: {exc}\n"
        )

    seen = set()
    for name, ver in names:
        if canonical_name(name) in seen:
            continue
        seen.add(canonical_name(name))

        lic_name, lic_file = python_license(name)

        packages.append(
            {
                "name": name,
                "version": ver,
                "license": lic_name,
                "license_file": lic_file,
            }
        )
    return packages


def check_or_sync_requirements(
    pyproject_path: Path,
    requirements_path: Path,
    check_mode: bool = False,
    component_name: str = "AgentV",
) -> bool:
    """
    Validates or mirrors requirements.txt against [project.dependencies] in pyproject.toml.
    Returns True if drift was detected.
    """
    if not pyproject_path.exists():
        return False
    try:
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        pyproject_deps = data.get("project", {}).get("dependencies", [])
    except (
        tomllib.TOMLDecodeError,
        OSError,
        UnicodeDecodeError,
        KeyError,
        TypeError,
        ValueError,
    ) as exc:
        sys.stderr.write(f"  [WARN] Failed to read dependencies from {pyproject_path}: {exc}\n")
        return False

    existing_deps: list[str] = []
    if requirements_path.exists():
        for line in requirements_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                existing_deps.append(line)

    has_drift = sorted(pyproject_deps) != sorted(existing_deps)
    rel_req = (
        requirements_path.relative_to(REPO_ROOT)
        if requirements_path.is_relative_to(REPO_ROOT)
        else Path(requirements_path.name)
    )
    rel_pyproj = (
        pyproject_path.relative_to(REPO_ROOT)
        if pyproject_path.is_relative_to(REPO_ROOT)
        else Path(pyproject_path.name)
    )
    if has_drift:
        print(f"  [DRIFT] {rel_req} out of sync with {rel_pyproj} [project.dependencies].")
        if not check_mode:
            truth_label = "(Single Source of Truth)"
            header = (
                f"# {rel_req.as_posix()}\n"
                f"# Core runtime dependencies for {component_name}.\n"
                f"# Mirrors [project.dependencies] in {rel_pyproj.as_posix()} {truth_label}.\n"
                f"# Install with: pip install -r {rel_req.as_posix()}\n\n"
            )
            content = header + "\n".join(pyproject_deps) + "\n"
            requirements_path.write_text(content, encoding="utf-8")
            print(f"  [UPDATED] {rel_req} has been refreshed from {rel_pyproj}.")
    return has_drift


def check_composite_extras_drift(pyproject_path: Path) -> bool:
    """
    Asserts zero version drift between standalone component extras and composed meta-extras.
    Returns True if any composite extra contains a mismatched version constraint.
    """
    if not pyproject_path.exists():
        return False
    try:
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        opt_deps: dict[str, list[str]] = data.get("project", {}).get("optional-dependencies", {})
    except (
        tomllib.TOMLDecodeError,
        OSError,
        UnicodeDecodeError,
        KeyError,
        TypeError,
        ValueError,
    ) as exc:
        sys.stderr.write(
            f"  [WARN] Failed to read optional-dependencies from {pyproject_path}: {exc}\n"
        )
        return False

    composite_groups = {"all", "frameworks", "langchain-all"}
    standalone_specs: dict[str, str] = {}

    # 1. Harvest canonical standalone versions
    for group, items in opt_deps.items():
        if group in composite_groups:
            continue
        for item in items:
            clean = item.split(";")[0].strip()
            match = re.match(r"^([a-zA-Z0-9_\-\.]+)(.*)$", clean)
            if match:
                pkg = match.group(1).strip().lower()
                spec = match.group(2).strip()
                standalone_specs[pkg] = spec

    # 2. Verify all composite extras match canonical versions exactly
    has_drift = False
    first_party = first_party_names(pyproject_path)
    for group in sorted(composite_groups):
        items = opt_deps.get(group, [])
        for item in items:
            parsed = parse_requirement(item)
            if parsed and canonical_name(parsed[0]) in first_party:
                # A self-referencing composite may only select extras that exist.
                for extra in parsed[2]:
                    if extra not in opt_deps:
                        print(
                            f"  [DRIFT] Composite extra '[{group}]' selects undefined "
                            f"extra '{extra}'."
                        )
                        has_drift = True
                continue
            clean = item.split(";")[0].strip()
            match = re.match(r"^([a-zA-Z0-9_\-\.]+)(.*)$", clean)
            if match:
                pkg = match.group(1).strip().lower()
                spec = match.group(2).strip()
                if pkg in standalone_specs and standalone_specs[pkg] != spec:
                    print(
                        f"  [DRIFT] Package '{pkg}' in composite extra '[{group}]' ({spec}) "
                        f"drifts from standalone definition ({standalone_specs[pkg]})."
                    )
                    has_drift = True

    return has_drift


def scan_npm_packages(package_json_path: Path) -> list[dict[str, str]]:
    """Extracts runtime dependencies from a package.json file."""
    packages: list[dict[str, str]] = []
    if not package_json_path.exists():
        return packages

    data = json.loads(package_json_path.read_text(encoding="utf-8"))
    deps: dict[str, str] = data.get("dependencies", {})

    for name, ver in deps.items():
        lic_name, lic_file = npm_license(name)

        packages.append(
            {
                "name": name,
                "version": ver,
                "license": lic_name,
                "license_file": lic_file,
            }
        )
    return packages


def generate_markdown_table(packages: list[dict[str, str]]) -> str:
    """Generates markdown table for package dependencies sorted alphabetically."""
    lines = [
        "| Package | Version | License | License File |",
        "| :--- | :--- | :--- | :--- |",
    ]
    sorted_pkgs = sorted(packages, key=lambda p: p["name"].lower())
    for pkg in sorted_pkgs:
        name = pkg["name"]
        ver = pkg["version"]
        lic = pkg["license"]
        l_file = pkg["license_file"]
        lines.append(f"| **{name}** | {ver} | {lic} | [{l_file}](LICENSES/{l_file}) |")
    return "\n".join(lines)


def build_compliance_section(all_pkgs: dict[str, list[dict[str, str]]]) -> str:
    """Builds Section 2 for COMPLIANCE.md."""
    parts = [
        "## 2. Third-Party Dependency Licenses",
        (
            "The following tables summarize the licenses of our core dependencies "
            "and optional ecosystem extras. "
            "All used licenses are permissive (MIT, BSD, Apache 2.0, ISC, HPND), "
            "except certifi (MPL-2.0), a file-level weak-copyleft license that is "
            "consumed as an unmodified installed dependency.\n"
        ),
        "### 2.1 Python Core Runtime Dependencies",
        generate_markdown_table(all_pkgs["python_core"]),
        "\n### 2.2 Visual Console Frontend UI Dependencies (`ui/visual-console/package.json`)",
        generate_markdown_table(all_pkgs["ui_console"]),
        "\n### 2.3 VS Code Extension Dependencies (`vscode-extension/package.json`)",
        generate_markdown_table(all_pkgs["vscode_ext"]),
        "\n### 2.4 Documentation Platform Dependencies (`docs/package.json`)",
        generate_markdown_table(all_pkgs["docs"]),
        "\n### 2.5 Data Processing Engine Dependencies (`dataproc_engine/pyproject.toml`)",
        generate_markdown_table(all_pkgs["dataproc"]),
    ]
    if all_pkgs.get("optional_extras"):
        parts.extend(
            [
                (
                    "\n### 2.6 Optional Ecosystem & Framework Integrations "
                    "(`pyproject.toml [project.optional-dependencies]`)"
                ),
                generate_markdown_table(all_pkgs["optional_extras"]),
            ]
        )
    return "\n".join(parts)


def build_notice_file(all_pkgs: dict[str, list[dict[str, str]]]) -> str:
    """Builds the complete NOTICE file content with libraries sorted alphabetically."""
    lines = [
        "AgentV-runtime",
        "Copyright 2025-2026 Najeed Khan",
        "",
        "This product includes software developed by the following third-party projects:",
        "",
    ]
    seen: dict[str, str] = {}
    # NOTICE strictly lists core distributed dependencies
    core_categories = ["python_core", "dataproc", "ui_console", "vscode_ext", "docs"]
    for cat in core_categories:
        for pkg in all_pkgs.get(cat, []):
            name = pkg["name"]
            lic = pkg["license"]
            if name not in seen:
                seen[name] = lic

    for name in sorted(seen.keys(), key=lambda s: s.lower()):
        lines.append(f"- {name} ({seen[name]})")

    lines.extend(
        [
            "",
            "For more information, see the LICENSES/ directory and COMPLIANCE.md.",
            "",
        ]
    )
    return "\n".join(lines)


def sync_compliance(check_mode: bool = False) -> int:
    """Main synchronization logic."""
    try:
        return _sync_compliance(check_mode)
    except UnknownLicenseError as exc:
        sys.stderr.write(
            f"\n[ERROR] {exc}. Review its license, then add it to PYTHON_LICENSE_MAP / "
            "NPM_LICENSE_MAP (and LICENSES/ if the license is new).\n"
        )
        return 2


def _sync_compliance(check_mode: bool) -> int:
    print("=== Scanning Dependencies Across AI Agent Eval Harness Ecosystem ===")

    # 0. Check / sync requirements.txt and composite extras against pyproject.toml
    req_drift = check_or_sync_requirements(
        PYPROJECT_FILE, REQUIREMENTS_FILE, check_mode=check_mode, component_name="AgentV"
    )
    dataproc_req_drift = check_or_sync_requirements(
        DATAPROC_PYPROJECT,
        DATAPROC_REQUIREMENTS,
        check_mode=check_mode,
        component_name="DataProc Engine",
    )
    extras_drift = check_composite_extras_drift(PYPROJECT_FILE)

    # 1. Scan all packages from authoritative sources
    python_core = scan_python_packages(PYPROJECT_FILE)
    optional_extras = scan_python_optional_packages(PYPROJECT_FILE)
    dataproc = scan_python_packages(REPO_ROOT / "dataproc_engine" / "pyproject.toml")
    ui_console = scan_npm_packages(REPO_ROOT / "ui" / "visual-console" / "package.json")
    vscode_ext = scan_npm_packages(REPO_ROOT / "vscode-extension" / "package.json")
    docs_pkgs = scan_npm_packages(REPO_ROOT / "docs" / "package.json")

    all_pkgs = {
        "python_core": python_core,
        "optional_extras": optional_extras,
        "dataproc": dataproc,
        "ui_console": ui_console,
        "vscode_ext": vscode_ext,
        "docs": docs_pkgs,
    }

    total_scanned = sum(len(v) for v in all_pkgs.values())
    print(f"  • Scanned {total_scanned} total component dependencies:")
    print(f"    - Python Core: {len(python_core)}")
    print(f"    - Python Optional Extras: {len(optional_extras)}")
    print(f"    - DataProc Engine: {len(dataproc)}")
    print(f"    - Visual Console: {len(ui_console)}")
    print(f"    - VS Code Extension: {len(vscode_ext)}")
    print(f"    - Documentation Platform: {len(docs_pkgs)}")

    # 2. Verify all referenced license files exist
    LICENSES_DIR.mkdir(parents=True, exist_ok=True)
    for category in all_pkgs.values():
        for pkg in category:
            lic_file = LICENSES_DIR / pkg["license_file"]
            if not lic_file.exists():
                print(f"  [WARN] Missing license file: {lic_file.name}, creating stub/default...")
                if "Apache" in pkg["license_file"]:
                    lic_file.write_text("Apache License 2.0\n", encoding="utf-8")
                elif "MIT" in pkg["license_file"]:
                    lic_file.write_text("MIT License\n", encoding="utf-8")
                elif "ISC" in pkg["license_file"]:
                    lic_file.write_text("ISC License\n", encoding="utf-8")
                elif "BSD" in pkg["license_file"]:
                    lic_file.write_text("BSD License\n", encoding="utf-8")

    # 3. Compute new COMPLIANCE.md content
    new_sec2 = build_compliance_section(all_pkgs)
    compliance_content = (
        COMPLIANCE_FILE.read_text(encoding="utf-8") if COMPLIANCE_FILE.exists() else ""
    )

    sec2_pattern = re.compile(
        r"## 2\. Third-Party Dependency Licenses.*?(?=## 3\. Obligations & Compliance Steps)",
        re.DOTALL,
    )
    if sec2_pattern.search(compliance_content):
        updated_compliance = sec2_pattern.sub(new_sec2 + "\n\n", compliance_content)
    else:
        updated_compliance = compliance_content + "\n\n" + new_sec2 + "\n"

    # 4. Compute new NOTICE content
    updated_notice = build_notice_file(all_pkgs)

    # 5. Check for drift
    has_drift = req_drift or dataproc_req_drift or extras_drift
    if (
        compliance_content.replace("\r\n", "\n").strip()
        != updated_compliance.replace("\r\n", "\n").strip()
    ):
        has_drift = True
        print("  [DRIFT] COMPLIANCE.md requires update.")
    if (
        not NOTICE_FILE.exists()
        or NOTICE_FILE.read_text(encoding="utf-8").replace("\r\n", "\n").strip()
        != updated_notice.replace("\r\n", "\n").strip()
    ):
        has_drift = True
        print("  [DRIFT] NOTICE requires update.")

    if has_drift:
        if check_mode:
            print(
                "\n[FAIL] Compliance files or requirements.txt out of date! "
                "Run 'python tools/ci/sync_compliance.py'"
            )
            return 1

        # Automatically write updates to disk
        COMPLIANCE_FILE.write_text(updated_compliance, encoding="utf-8")
        NOTICE_FILE.write_text(updated_notice, encoding="utf-8")
        print(
            "\n[UPDATED] Compliance files and/or requirements.txt were out of date "
            "and have been synchronized."
        )
        print(
            "          Stage updated files ('git add requirements.txt COMPLIANCE.md NOTICE') "
            "and re-commit."
        )
        return 1

    print("\n[OK] All compliance files are up to date.")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Sync third-party dependency compliance files.")
    parser.add_argument(
        "--check", action="store_true", help="Check for drift without modifying files."
    )
    args = parser.parse_args()
    sys.exit(sync_compliance(check_mode=args.check))
