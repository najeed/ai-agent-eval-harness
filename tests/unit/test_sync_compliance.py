"""
Unit tests for the automated dependency compliance synchronization tool.
"""

import pytest

from tools.ci.sync_compliance import (
    UnknownLicenseError,
    check_composite_extras_drift,
    check_or_sync_requirements,
    normalize_license,
    python_license,
    scan_npm_packages,
    scan_python_optional_packages,
    scan_python_packages,
    sync_compliance,
)

pytestmark = pytest.mark.trust_root("empty")


def test_normalize_license_known_types():
    assert normalize_license("MIT")[0] == "MIT"
    assert normalize_license("Apache 2.0")[0] == "Apache 2.0"
    assert normalize_license("BSD-3-Clause")[0] == "BSD-3-Clause"
    assert normalize_license("ISC")[0] == "ISC"


def test_scan_python_packages_pyproject(tmp_path):
    p = tmp_path / "pyproject.toml"
    p.write_text(
        """
[project]
dependencies = [
    "click==8.3.2",
    "pydantic>=2.13.0",
]
""",
        encoding="utf-8",
    )
    pkgs = scan_python_packages(p)
    assert len(pkgs) == 2
    names = [x["name"] for x in pkgs]
    assert "click" in names
    assert "pydantic" in names


def test_scan_python_optional_packages(tmp_path):
    p = tmp_path / "pyproject.toml"
    p.write_text(
        """
[project.optional-dependencies]
provider-gemini = [
    "google-genai==2.22.0",
]
framework-langchain = [
    "langchain==1.4.0",
]
all = [
    "google-genai==2.22.0",
    "langchain==1.4.0",
]
""",
        encoding="utf-8",
    )
    pkgs = scan_python_optional_packages(p)
    # Composite meta-extra 'all' must be filtered out, leaving unique items
    names = {x["name"] for x in pkgs}
    assert "google-genai" in names
    assert "langchain" in names
    assert len(pkgs) == 2


def test_check_or_sync_requirements_drift_and_mirror(tmp_path):
    p = tmp_path / "pyproject.toml"
    p.write_text(
        """
[project]
dependencies = [
    "aiohttp==3.14.3",
    "requests==2.34.2",
]
""",
        encoding="utf-8",
    )
    req = tmp_path / "requirements.txt"
    req.write_text("aiohttp==3.14.3\n", encoding="utf-8")

    # In check mode, drift is detected without modifying requirements.txt
    drift = check_or_sync_requirements(p, req, check_mode=True)
    assert drift is True
    assert req.read_text(encoding="utf-8").strip() == "aiohttp==3.14.3"

    # In write mode (check_mode=False), requirements.txt is regenerated and mirrored
    drift2 = check_or_sync_requirements(p, req, check_mode=False)
    assert drift2 is True
    updated_lines = req.read_text(encoding="utf-8")
    assert "aiohttp==3.14.3" in updated_lines
    assert "requests==2.34.2" in updated_lines

    # Subsequent check shows zero drift
    assert check_or_sync_requirements(p, req, check_mode=True) is False


def test_scan_npm_packages_json(tmp_path):
    p = tmp_path / "package.json"
    p.write_text(
        """
{
    "dependencies": {
        "react": "^19.2.8",
        "flatted": "^3.4.4"
    }
}
""",
        encoding="utf-8",
    )
    pkgs = scan_npm_packages(p)
    assert len(pkgs) == 2
    names = [x["name"] for x in pkgs]
    assert "react" in names
    assert "flatted" in names


def test_sync_compliance_check_mode():
    res = sync_compliance(check_mode=True)
    assert res == 0


SELF_REFERENCING_PYPROJECT = """
[project]
name = "agentv-runtime"
dependencies = [
    "click==8.3.2",
    "uvicorn[standard]>=0.55.0",
]

[project.optional-dependencies]
control-plane = ["agentv-control-plane"]
provider-gemini = ["google-genai==3.7.0"]
nlp = ["transformers==5.25.1"]
all = ["agentv-runtime[provider-gemini,nlp]"]
"""


def test_self_referencing_extras_are_not_inventoried(tmp_path):
    p = tmp_path / "pyproject.toml"
    p.write_text(SELF_REFERENCING_PYPROJECT, encoding="utf-8")
    optional = {x["name"]: x for x in scan_python_optional_packages(p)}
    assert set(optional) == {"google-genai", "transformers"}
    assert optional["transformers"]["version"] == "5.25.1"


def test_extras_never_leak_into_the_version(tmp_path):
    p = tmp_path / "pyproject.toml"
    p.write_text(SELF_REFERENCING_PYPROJECT.replace("uvicorn", "pydantic"), encoding="utf-8")
    core = {x["name"]: x["version"] for x in scan_python_packages(p)}
    assert core["pydantic"] == "0.55.0"


@pytest.mark.parametrize("name", ["agentv-control-plane", "AgentV_Control_Plane", "agentv-runtime"])
def test_first_party_distributions_are_excluded_from_core_scan(tmp_path, name):
    p = tmp_path / "pyproject.toml"
    p.write_text(
        f'[project]\nname = "other"\ndependencies = ["{name}", "click==8.3.2"]\n', encoding="utf-8"
    )
    assert [x["name"] for x in scan_python_packages(p)] == ["click"]


def test_unknown_python_package_fails_closed(tmp_path):
    p = tmp_path / "pyproject.toml"
    p.write_text(
        '[project]\nname = "x"\ndependencies = ["unreviewed-pkg==1.0"]\n', encoding="utf-8"
    )
    with pytest.raises(UnknownLicenseError, match="unreviewed-pkg"):
        scan_python_packages(p)
    p.write_text(
        '[project.optional-dependencies]\nextra = ["unreviewed-pkg==1.0"]\n', encoding="utf-8"
    )
    with pytest.raises(UnknownLicenseError, match="unreviewed-pkg"):
        scan_python_optional_packages(p)


def test_unknown_npm_package_fails_closed(tmp_path):
    p = tmp_path / "package.json"
    p.write_text('{"dependencies": {"unreviewed-pkg": "^1.0.0"}}', encoding="utf-8")
    with pytest.raises(UnknownLicenseError, match="unreviewed-pkg"):
        scan_npm_packages(p)


@pytest.mark.parametrize("raw", ["", "   ", "Proprietary-EULA"])
def test_unrecognized_license_declarations_fail_closed(raw):
    with pytest.raises(UnknownLicenseError):
        normalize_license(raw)


def test_license_lookup_is_case_and_separator_insensitive():
    assert python_license("flask")[0] == python_license("Flask")[0] == "BSD-3-Clause"
    assert python_license("certifi") == ("MPL-2.0", "MPL-2.0.txt")


def test_composite_extras_must_select_defined_extras(tmp_path, capsys):
    p = tmp_path / "pyproject.toml"
    p.write_text(SELF_REFERENCING_PYPROJECT, encoding="utf-8")
    assert check_composite_extras_drift(p) is False
    p.write_text(
        SELF_REFERENCING_PYPROJECT.replace("provider-gemini,nlp", "provider-gemini,typo"),
        encoding="utf-8",
    )
    assert check_composite_extras_drift(p) is True
    assert "undefined extra 'typo'" in capsys.readouterr().out
