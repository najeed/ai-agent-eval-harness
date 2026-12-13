"""Runtime-owned execution profiles and observation validity for world simulators."""

import os
from dataclasses import dataclass
from typing import Any


def execution_profile():
    profile = os.environ.get("AGENTV_SIMULATION_PROFILE", "offline")
    if profile not in {"offline", "live", "trusted_host"}:
        raise ValueError("Unknown AGENTV_SIMULATION_PROFILE")
    return profile


def require_live():
    if execution_profile() == "offline":
        raise PermissionError("External side effects require an explicit live execution profile")


def require_terminal(provider):
    if not provider.isolated and execution_profile() != "trusted_host":
        raise PermissionError("Terminal execution requires an isolated jail provider")


@dataclass(frozen=True)
class SimulatorObservation:
    source: str
    value: Any = None
    valid: bool = True
    complete: bool = True
    error: str | None = None

    def unwrap(self):
        if not self.valid or not self.complete or self.error is not None:
            raise ValueError(
                f"Invalid observation from {self.source}: {self.error or 'incomplete'}"
            )
        return self.value


def observation_value(source, value):
    if isinstance(value, SimulatorObservation):
        if value.source != source:
            raise ValueError("Observation source mismatch")
        return value.unwrap()
    if not isinstance(value, dict) or value.get("error") or value.get("complete") is False:
        raise ValueError(f"Invalid observation from {source}")
    return value
