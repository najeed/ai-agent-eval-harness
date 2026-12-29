"""Regression contract tests for Core Docker packaging and compose orchestration."""

from __future__ import annotations

import ipaddress
import tomllib
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
CONTAINER_BIND_HOST = str(ipaddress.IPv4Address(0))


def test_core_dockerfile_packaging_and_security_contracts() -> None:
    """Core Dockerfile must match pyproject script entrypoint and hardened build rules."""
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    scripts = pyproject["project"]["scripts"]
    assert "agentv" in scripts
    assert "eval-harness" not in scripts

    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM python:3.12-slim-trixie" in dockerfile
    assert "apt-get update && apt-get upgrade -y" in dockerfile
    assert "PROJECT_ROOT=/app" in dockerfile
    assert "AGENTV_UI_BUILD_DIR=/app/ui/visual-console/dist" in dockerfile
    assert "pip install --no-cache-dir --no-deps --no-build-isolation ." in dockerfile
    assert "pip install -e ." not in dockerfile
    assert "USER agentv" in dockerfile
    assert 'ENTRYPOINT ["agentv"]' in dockerfile
    assert "eval-harness" not in dockerfile


def test_sample_agent_dockerfile_hardening_contracts() -> None:
    """Sample agent Dockerfile must pin Trixie base, upgrade OS packages, and run non-root."""
    dockerfile = (REPO_ROOT / "sample_agent" / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM python:3.12-slim-trixie" in dockerfile
    assert "apt-get update && apt-get upgrade -y" in dockerfile
    assert "USER agentv" in dockerfile
    assert CONTAINER_BIND_HOST in dockerfile
    assert "5001" in dockerfile


def test_docker_compose_orchestration_and_ui_preservation() -> None:
    """Compose file must preserve UI build, fix console command, and gate on agent health."""
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    assert "version" not in compose

    services = compose["services"]
    for name, svc in services.items():
        volumes = svc.get("volumes", [])
        assert all(not str(vol).startswith(".:/app") for vol in volumes), (
            f"Service {name} must not bind-mount .:/app and shadow the built UI bundle"
        )

    assert services["console"]["command"] == [
        "console",
        "--port",
        "5000",
        "--host",
        CONTAINER_BIND_HOST,
    ]
    assert "healthcheck" in services["agent"]
    assert services["harness"]["depends_on"]["agent"]["condition"] == "service_healthy"
    assert services["console"]["depends_on"]["agent"]["condition"] == "service_healthy"


def test_dockerignore_excludes_secrets_and_local_artifacts() -> None:
    """Build context must exclude local secrets, keys, databases, and internal directories."""
    lines = {
        line.strip()
        for line in (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    required_exclusions = {
        ".env",
        ".env.*",
        "*.pem",
        "*.key",
        "*.db",
        "*.sqlite*",
        "dist/",
        "plans/",
        "tasks/",
    }
    missing = required_exclusions - lines
    assert not missing, f".dockerignore missing required exclusions: {sorted(missing)}"
