"""Canonical generation inputs and content identities, separate from audit metadata."""

import copy
import hashlib

from agentv_runtime.canonical import canonical_json_encode


def validate_seed(seed):
    if seed is not None and (type(seed) is not int or not 0 <= seed < 2**53):
        raise ValueError("seed must be an integer between 0 and 2**53 - 1")
    return seed


def substantive_content(scenario):
    content = copy.deepcopy(scenario)
    for key in ("id", "name", "title"):
        content.pop(key, None)
    metadata = content.get("metadata", {})
    for key in (
        "id",
        "name",
        "content_hash",
        "status",
        "applied_mutations",
        "mutation_seed",
        "mutation_variant",
        "parent_scenario_id",
        "attribution",
    ):
        metadata.pop(key, None)
    if not metadata:
        content.pop("metadata", None)
    return content


def content_digest(value):
    return hashlib.sha3_256(canonical_json_encode(value)).hexdigest()


def variant_content(scenario):
    """Include all persisted semantic fields, excluding only generated audit fields."""
    value = copy.deepcopy(scenario)
    metadata = value.get("metadata", {})
    for key in ("content_hash", "status", "validated_at", "validated_by"):
        metadata.pop(key, None)
    for row in metadata.get("applied_mutations", []):
        for key in ("timestamp", "mutation_id"):
            row.pop(key, None)
    return value


def validate_variant(scenario, lint_report):
    """Enforce the existing AES envelope without rejecting hostile tool inputs."""
    from eval_runner.loader import validate_scenario_schema

    report = copy.deepcopy(lint_report)
    errors = validate_scenario_schema(scenario)
    if errors:
        report.setdefault("errors", []).extend(errors)
        report.update(status="fail", score=0, tier="UNRANKED")
    return report


def generate_and_validate_variant(
    scenario,
    mutation_spec,
    *,
    seed=None,
    name="scenario.json",
    mutator_mod=None,
    linter_inst=None,
):
    """Canonical mutation generation + AES schema/lint validation shared by CLI and API."""
    validate_seed(seed)
    if mutator_mod is None:
        from eval_runner.mutations import mutator as mutator_mod
    if linter_inst is None:
        from eval_runner.linter import ScenarioLinter

        linter_inst = ScenarioLinter()

    mutated = mutator_mod.mutate_scenario(scenario, mutation_spec, seed=seed)
    lint_report = linter_inst.lint_dict(mutated, name=name)
    lint_report = validate_variant(mutated, lint_report)
    return mutated, lint_report
