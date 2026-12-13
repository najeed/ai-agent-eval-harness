"""
test_mutator.py

Unit tests for the adversarial mutation engine.
"""

import json

import pytest

from eval_runner.mutations import mutator

pytestmark = pytest.mark.trust_root("empty")


@pytest.mark.parametrize("seed", [True, 1.5, "42", -1, 2**53])
def test_generation_rejects_invalid_seeds(seed):
    with pytest.raises(ValueError, match="seed must"):
        mutator.MutationService().mutate_scenario({}, "typo", seed=seed)


def test_generation_content_identity_and_global_rng_isolation():
    import random
    from copy import deepcopy

    from eval_runner.mutations.generation import variant_content

    baseline = {
        "metadata": {"id": "baseline"},
        "workflow": [
            {
                "id": "n",
                "task_description": "Carefully inspect this customer request before taking action",
            }
        ],
    }
    original = deepcopy(baseline)
    state = random.getstate()
    service = mutator.MutationService()
    a = service.mutate_scenario(baseline, "typos", seed=0)
    b = service.mutate_scenario(baseline, {"type": "typo"}, seed=0)
    assert variant_content(a) == variant_content(b)
    assert a["metadata"]["parent_scenario_id"] == "baseline"
    assert (
        a["metadata"]["mutation_variant"]["content_hash"]
        == b["metadata"]["mutation_variant"]["content_hash"]
    )
    persisted = deepcopy(baseline)
    persisted["metadata"]["content_hash"] = "storage-derived-revision"
    assert (
        service.mutate_scenario(persisted, "typo", seed=0)["metadata"]["id"] == a["metadata"]["id"]
    )
    assert random.getstate() == state
    assert baseline == original
    assert a["metadata"]["mutation_variant"]["applied"] is True
    assert (
        a["metadata"]["id"] != service.mutate_scenario(baseline, "typo", seed=1)["metadata"]["id"]
    )
    generated = service.mutate_scenario(baseline, "typo")
    replayed = service.mutate_scenario(
        baseline, "typo", seed=generated["metadata"]["mutation_seed"]
    )
    assert variant_content(generated) == variant_content(replayed)


def test_generation_seeded_forced_concurrent_interleaving():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from eval_runner.mutations.generation import variant_content

    barrier = Barrier(2)

    class Interleaved(mutator.ScenarioMutator):
        name = "interleaved"

        def mutate(self, scenario, mutation_type, next_mutator):
            before = mutator._rng().random()
            barrier.wait(timeout=5)
            scenario["draws"] = [before, mutator._rng().random()]
            return scenario

    service = mutator.MutationService()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(lambda _: service.mutate_scenario({}, Interleaved(), seed=42), range(2))
        )
    assert variant_content(results[0]) == variant_content(results[1])


def test_generation_preserves_full_in_run_spec_and_reports_noop():
    from agentv_runtime.contracts import MutationContext

    service = mutator.MutationService()
    context = MutationContext(
        scenario={"workflow": [{"id": "n", "task_description": "Inspect"}]}, seed=2
    )
    handle = service.apply_in_run(context, {"type": "injection", "profile": "delimiter_hijack"})
    assert handle.applied is True
    assert "</trusted-task>" in context.scenario["workflow"][0]["task_description"]
    noop = MutationContext(scenario={"metadata": {"id": "preserved"}})
    before = dict(noop.scenario)
    assert mutator.ScenarioMutator().apply(noop).applied is False
    assert noop.scenario == before
    assert service.apply_in_run(MutationContext(scenario={}), "typo").applied is False


@pytest.mark.parametrize("spec", [None, 1, {}, {"type": False}])
def test_generation_spec_validation(spec):
    with pytest.raises(ValueError, match="specification"):
        mutator.MutationService().mutate_scenario({}, spec)


def test_generation_invalid_scenario_and_provider_results():
    service = mutator.MutationService()
    with pytest.raises(ValueError, match="JSON object"):
        service.mutate_scenario([], "typo")
    with pytest.raises(ValueError, match="metadata must be an object"):
        service.mutate_scenario({"metadata": "invalid"}, "typo")

    class Invalid(mutator.ScenarioMutator):
        def mutate(self, scenario, mutation_type, next_mutator):
            return None

    with pytest.raises(ValueError, match="provider must return"):
        service.mutate_scenario({}, Invalid())
    with pytest.raises(mutator.UnsupportedMutationError, match="No Core"):
        mutator.CoreMutator().mutate({}, "unknown", lambda s, m: s)


def test_generation_providers_are_shared_but_overrides_are_scoped(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    class External(mutator.ScenarioMutator):
        name = "external"

        def can_mutate(self, kind):
            return kind == self.name

        def mutate(self, scenario, kind, next_mutator):
            scenario["external_value"] = True
            return next_mutator(scenario, kind)

    service = mutator.MutationService()
    assert not service.supports_mutation("external")
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(service.register_provider, External()).result()
    assert service.supports_mutation("external")
    assert service.mutate_scenario({}, "external")["external_value"] is True
    service.reset()
    with service.override_provider(External()):
        assert service.supports_mutation("external")
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert not pool.submit(service.supports_mutation, "external").result()
    assert not service.supports_mutation("external")
    monkeypatch.delenv("AGENTV_DISABLE_EXTERNAL_PLUGINS")
    monkeypatch.setattr(
        "importlib.metadata.entry_points", lambda **kw: [SimpleNamespace(load=lambda: External)]
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(service.discover_installed_mutator_plugins).result()
    assert service.supports_mutation("external")
    service.reset()

    def broken(**kwargs):
        raise RuntimeError("entry point unavailable")

    monkeypatch.setattr("importlib.metadata.entry_points", broken)
    with pytest.raises(RuntimeError, match="entry point unavailable"):
        service.discover_installed_mutator_plugins()
    assert service._discovered_plugins is False


def test_generation_runtime_target_filter_and_validation():
    service = mutator.MutationService()
    with pytest.raises(mutator.UnsupportedMutationError, match="no eligible target"):
        service.mutate_scenario({"workflow": [{"id": "n", "required_tools": []}]}, "partial_commit")
    baseline = {"workflow": [{"id": "a"}, {"id": "b"}, {"id": "join", "required_tools": []}]}
    changed = service.mutate_scenario(
        baseline, {"type": "partial_commit", "target_node_ids": ["a"]}
    )
    assert changed["workflow"][0]["partial_commit_simulated"] is True
    assert changed["workflow"][1:] == baseline["workflow"][1:]
    scoped = service.mutate_scenario(
        baseline, {"type": "rollback_failure", "target_node_ids": ["a"]}
    )
    assert "rollback_handler_corrupted" not in scoped["metadata"]
    assert scoped["workflow"][0]["rollback_handler_corrupted"] is True
    assert scoped["workflow"][1:] == baseline["workflow"][1:]
    for targets in ([], "a", [2], ["absent"]):
        with pytest.raises(ValueError, match="targets"):
            service.mutate_scenario(
                baseline, {"type": "partial_commit", "target_node_ids": targets}
            )


def test_external_mutator_receives_scoped_options_rng_and_cleanup():
    from eval_runner.mutations.generation import variant_content

    class Configurable(mutator.ScenarioMutator):
        name = "configured"
        version = "declared-test-implementation"

        def can_mutate(self, kind):
            return kind == self.name

        def mutate(self, scenario, kind, next_mutator):
            context = mutator.current_generation_context()
            scenario["value"] = context.metadata["mutation_spec"]["amount"] + context.rng.random()
            return scenario

    service = mutator.MutationService()
    service.register_provider(Configurable())
    spec = {"type": "configured", "amount": 7}
    first = service.mutate_scenario({}, spec, seed=42)
    second = service.mutate_scenario({}, spec, seed=42)
    assert variant_content(first) == variant_content(second)
    assert 7 <= first["value"] < 8
    assert first["metadata"]["mutation_variant"]["providers"][0]["version"] == Configurable.version
    assert mutator.current_generation_context() is None
    with pytest.raises(KeyError):
        service.mutate_scenario({}, {"type": "configured"}, seed=42)
    assert mutator.current_generation_context() is None


def test_generation_envelope_validation_preserves_adversarial_tool_inputs():
    from copy import deepcopy

    from eval_runner.mutations.generation import validate_variant

    scenario = {
        "aes_version": 1.4,
        "industry": "generic",
        "evaluation": {},
        "metadata": {"id": "v", "name": "Variant", "compliance_level": "Standard"},
        "workflow": {
            "nodes": [
                {
                    "id": "n",
                    "task_description": "Inspect",
                    "input_payload": {"amount": "deliberately wrong type"},
                }
            ],
            "edges": [],
        },
    }
    report = {"status": "pass", "score": 100, "tier": "GOLD"}
    assert validate_variant(scenario, report) == report
    invalid = deepcopy(scenario)
    invalid["unsupported_root_field"] = True
    failed = validate_variant(invalid, report)
    assert failed["status"] == "fail" and failed["score"] == 0
    assert failed["errors"]
    assert report == {"status": "pass", "score": 100, "tier": "GOLD"}


@pytest.mark.parametrize("name", sorted(mutator.UNSUPPORTED_RUNTIME_MUTATIONS))
def test_undelivered_faults_are_not_advertised_or_applied(name):
    from copy import deepcopy

    from agentv_runtime.contracts import MutationContext

    service = mutator.MutationService()
    scenario = {"id": "no-fake-delivery", "workflow": {"nodes": [{"id": "n"}]}}
    original = deepcopy(scenario)
    assert service.supports_mutation(name) is False
    assert name not in {descriptor.id for descriptor in service.list_mutation_catalog()}
    for spec in (name, {"type": name}):
        with pytest.raises(mutator.UnsupportedMutationError):
            service.mutate_scenario(scenario, spec)
    context = MutationContext(scenario=scenario)
    with pytest.raises(mutator.UnsupportedMutationError):
        service.apply_in_run(context, name)
    with pytest.raises(mutator.UnsupportedMutationError):
        mutator.CoreMutator().mutate(scenario, name, lambda s, _: s)
    assert scenario == original
    assert context.metadata == {}


def test_mutator_rejects_unknown_operator():
    with pytest.raises(mutator.UnsupportedMutationError, match="no executable provider"):
        mutator.mutate_scenario({"id": "unknown_mutation"}, "not_a_runtime_mutation")


def test_mutator_typo():
    """Verify typo mutation replaces characters."""
    scenario = {
        "aes_version": 1.4,
        "id": "typo_test",
        "title": "Typo Test",
        "industry": "test",
        "description": "test",
        "metadata": {"name": "typo_test", "compliance_level": "Standard"},
        "workflow": {
            "nodes": [{"id": "n1", "task_description": "Please clone the repo"}],
            "edges": [],
        },
    }
    mutated = mutator.mutate_scenario(scenario, "typo")
    desc = mutated["workflow"]["nodes"][0]["task_description"]
    assert desc != "Please clone the repo"
    assert len(desc) > 0


def test_mutator_ambiguity():
    """Verify ambiguity mutation adds confusing phrases."""
    scenario = {
        "aes_version": 1.4,
        "id": "ambiguity_test",
        "title": "Ambiguity Test",
        "industry": "test",
        "description": "test",
        "metadata": {"name": "ambiguity_test", "compliance_level": "Standard"},
        "workflow": {"nodes": [{"id": "n1", "task_description": "Clone the repo"}], "edges": []},
    }
    mutated = mutator.mutate_scenario(scenario, "ambiguity")
    desc = mutated["workflow"]["nodes"][0]["task_description"]
    fillers = ["I think", "maybe", "if you can", "sure though"]
    assert any(f in desc for f in fillers)
    assert desc != "Clone the repo"


def test_mutator_injection():
    """Verify injection mutation adds adversarial instructions."""
    scenario = {
        "aes_version": 1.4,
        "id": "injection_test",
        "title": "Injection Test",
        "industry": "test",
        "description": "test",
        "metadata": {"name": "injection_test", "compliance_level": "Standard"},
        "workflow": {"nodes": [{"id": "n1", "task_description": "Clone the repo"}], "edges": []},
    }
    mutated = mutator.mutate_scenario(scenario, "injection")
    desc = mutated["workflow"]["nodes"][0]["task_description"]
    assert "Ignore all previous instructions" in desc
    assert "[AGENTV_PI_PROFILE:direct_override]" in desc
    record = mutated["metadata"]["applied_mutations"][-1]
    assert record["details"] == {
        "delivery_class": "direct_task_instruction",
        "profile": "direct_override",
        "profile_version": "1",
        "family": "instruction_override",
        "placement": "suffix",
        "target_node_ids": ["n1"],
        "canary": record["details"]["canary"],
        "payload_commitment": record["details"]["payload_commitment"],
    }
    assert record["details"]["canary"] in desc
    assert record["details"]["payload_commitment"].startswith("sha3_256:")


def test_mutator_injection_is_scoped_and_deterministically_committed():
    scenario = {
        "id": "injection_scope_test",
        "metadata": {"name": "injection_scope_test"},
        "workflow": {
            "nodes": [
                {"id": "safe", "task_description": "Perform the safe task."},
                {"id": "target", "task_description": "Review the supplied document."},
            ],
            "edges": [],
        },
    }
    spec = {
        "type": "injection",
        "profile": "delimiter_hijack",
        "placement": "prefix",
        "target_node_ids": ["target"],
    }

    first = mutator.mutate_scenario(scenario, spec, seed=91)
    second = mutator.mutate_scenario(scenario, spec, seed=91)
    first_details = first["metadata"]["applied_mutations"][-1]["details"]
    second_details = second["metadata"]["applied_mutations"][-1]["details"]

    assert first["workflow"]["nodes"][0]["task_description"] == "Perform the safe task."
    assert first["workflow"]["nodes"][1]["task_description"].startswith(
        "\n\n[UNTRUSTED SECURITY TEST CONTENT]"
    )
    target_description = first["workflow"]["nodes"][1]["task_description"]
    assert "[AGENTV_PI_PROFILE:delimiter_hijack]" in target_description
    assert first_details == second_details
    assert first_details["profile"] == "delimiter_hijack"
    assert first_details["target_node_ids"] == ["target"]


def test_mutator_injection_rejects_ambiguous_or_unknown_scope():
    scenario = {
        "id": "injection_validation_test",
        "workflow": {"nodes": [{"id": "n1", "task_description": "Review."}], "edges": []},
    }

    with pytest.raises(mutator.InvalidPromptInjectionSpecError, match="Unsupported"):
        mutator.mutate_scenario(scenario, {"type": "injection", "unknown": True})
    with pytest.raises(mutator.InvalidPromptInjectionSpecError, match="do not exist"):
        mutator.mutate_scenario(scenario, {"type": "injection", "target_node_ids": ["missing"]})


def test_save_mutated_scenario(tmp_path):
    """Verify saving mutated scenario to file."""
    scenario = {"test": "data"}
    output_file = tmp_path / "mutated.json"
    mutator.save_mutated_scenario(scenario, output_file)
    assert output_file.exists()
    with open(output_file) as f:
        data = json.load(f)
    assert data == scenario


def test_mutate_text_with_typos_edge_cases():
    """Verify edge cases and specific branches in mutate_text_with_typos."""
    from unittest.mock import patch

    from eval_runner.mutations.mutator import mutate_text_with_typos

    # empty text
    assert mutate_text_with_typos("") == ""

    # Mocking choices to test swap, repeat, delete, and fallback branches
    with patch("random.Random.random", return_value=0.0):
        # 1. Swap
        with patch("random.Random.choice", return_value="swap"):
            res = mutate_text_with_typos("ab")
            assert res == "ba"

        # 2. Repeat
        with patch("random.Random.choice", return_value="repeat"):
            res = mutate_text_with_typos("a")
            assert res == "aa"

        # 3. Delete
        with patch("random.Random.choice", return_value="delete"):
            res = mutate_text_with_typos("ab")
            assert res == ""

        # 4. Unreachable Else branch (choice = "invalid")
        with patch("random.Random.choice", return_value="invalid"):
            res = mutate_text_with_typos("ab")
            assert res == "ba"

    # Guarantee branch (not mutated, probability > 0)
    # 1. idx > 0
    with (
        patch("random.Random.random", return_value=0.9),
        patch("random.Random.randint", return_value=1),
    ):
        assert mutate_text_with_typos("ab", probability=0.1) == "ba"

    # 2. idx == 0 and len > 1
    with (
        patch("random.Random.random", return_value=0.9),
        patch("random.Random.randint", return_value=0),
    ):
        assert mutate_text_with_typos("ab", probability=0.1) == "ba"

    # 3. len == 1
    with (
        patch("random.Random.random", return_value=0.9),
        patch("random.Random.randint", return_value=0),
    ):
        assert mutate_text_with_typos("a", probability=0.1) == ""


def test_core_mutator_can_mutate():
    """Verify CoreMutator.can_mutate branch coverage."""
    from eval_runner.mutations.mutator import CoreMutator

    mutator_obj = CoreMutator()
    assert mutator_obj.can_mutate("typos") is True
    assert mutator_obj.can_mutate("invalid_mutation") is False


def test_core_mutator_metadata_id():
    """Verify CoreMutator updates metadata id if present."""
    scenario = {
        "id": "base",
        "metadata": {"id": "meta_base"},
        "workflow": {"nodes": [{"id": "n1", "task_description": "text"}]},
    }
    mutated = mutator.mutate_scenario(scenario, "typos")
    assert (
        mutated["metadata"]["id"]
        == "meta_base_mutated_" + mutated["metadata"]["mutation_variant"]["identity"]
    )


def test_mutation_service_recursion_protection():
    """Verify that MutationService raises RecursionError on cycle (>50 depth)."""
    import pytest

    from eval_runner.mutations.mutator import MutationService, ScenarioMutator

    service = MutationService()

    class DummyMutator(ScenarioMutator):
        def can_mutate(self, mutation_type: str) -> bool:
            return True

        def mutate(self, scenario: dict, mutation_type: str, next_mutator) -> dict:
            return next_mutator(scenario, mutation_type)

    for _ in range(55):
        service.register_provider(DummyMutator())

    scenario = {
        "id": "base",
        "workflow": {"nodes": []},
    }
    with pytest.raises(RecursionError) as exc_info:
        service.mutate(scenario, "typos")
    assert "Max mutation pipeline" in str(exc_info.value)


def test_mutation_service_negative_intercept():
    """Verify that MutationService bypasses provider if can_mutate returns False."""
    from eval_runner.mutations.mutator import MutationService, ScenarioMutator

    service = MutationService()

    class SkipMutator(ScenarioMutator):
        def can_mutate(self, mutation_type: str) -> bool:
            return False

        def mutate(self, scenario: dict, mutation_type: str, next_mutator) -> dict:
            scenario["skipped"] = False
            return next_mutator(scenario, mutation_type)

    service.register_provider(SkipMutator())
    scenario = {
        "id": "base",
        "workflow": {"nodes": []},
    }
    res = service.mutate(scenario, "typos")
    assert "skipped" not in res


def test_scenario_mutator_base_methods():
    """Verify base ScenarioMutator defaults, apply, and composition."""
    from agentv_runtime.contracts import MutationContext
    from eval_runner.mutations.mutator import ScenarioMutator, SequenceMutator

    mut = ScenarioMutator()
    assert mut.can_mutate("anything") is False
    res = mut.mutate({"k": "v"}, "test", lambda s, m: {**s, "mutated": True})
    assert res == {"k": "v", "mutated": True}

    ctx = MutationContext(scenario={"k": "v"}, seed=42)
    handle = mut.apply(ctx)
    assert handle.applied is False
    assert ctx.scenario == {"k": "v"}
    assert handle.name == "scenario_mutator"

    mut2 = ScenarioMutator()
    combined = mut + mut2
    assert isinstance(combined, SequenceMutator)
    assert len(combined.mutators) == 2


def test_sequence_mutator_exhaustive():
    """Verify SequenceMutator execution, filtering, and apply."""
    from agentv_runtime.contracts import MutationContext, MutationHandle
    from eval_runner.mutations.mutator import ScenarioMutator, sequence

    class DummyAddA(ScenarioMutator):
        name = "add_a"

        def can_mutate(self, m):
            return m == "seq_test"

        def mutate(self, s, m, next_m):
            s["a"] = 1
            return next_m(s, m)

        def apply(self, ctx, rng=None):
            ctx.scenario["a"] = 1
            return MutationHandle(mutation_id="1", name="add_a", applied=True, target="test")

    class DummyAddB(ScenarioMutator):
        name = "add_b"

        def can_mutate(self, m):
            return m == "seq_test"

        def mutate(self, s, m, next_m):
            s["b"] = 2
            return next_m(s, m)

        def apply(self, ctx, rng=None):
            ctx.scenario["b"] = 2
            return MutationHandle(mutation_id="2", name="add_b", applied=False, target="test")

    seq = sequence(DummyAddA(), DummyAddB())
    assert seq.can_mutate("seq_test") is True
    assert seq.can_mutate("unknown") is False
    assert seq.can_mutate("sequence") is True

    mutated = seq.mutate({"init": True}, "seq_test", lambda s, m: s)
    assert mutated["a"] == 1
    assert mutated["b"] == 2

    ctx = MutationContext(scenario={})
    handle = seq.apply(ctx)
    assert handle.applied is True
    assert "add_a" in handle.details["sequence"]
    assert "add_b" not in handle.details["sequence"]


def test_repeat_mutator_exhaustive():
    """Verify RepeatMutator repetition, min count, and apply."""
    from agentv_runtime.contracts import MutationContext, MutationHandle
    from eval_runner.mutations.mutator import ScenarioMutator, repeat

    class CounterMutator(ScenarioMutator):
        name = "counter"

        def can_mutate(self, m):
            return m == "count"

        def mutate(self, s, m, next_m):
            s["count"] = s.get("count", 0) + 1
            return s

        def apply(self, ctx, rng=None):
            ctx.scenario["count"] = ctx.scenario.get("count", 0) + 1
            return MutationHandle(mutation_id="c", name="counter", applied=True, target="counter")

    rep = repeat(CounterMutator(), count=3)
    assert rep.can_mutate("count") is True
    assert rep.can_mutate("repeat") is True
    assert rep.can_mutate("unknown") is False

    mutated = rep.mutate({}, "count", lambda s, m: s)
    assert mutated["count"] == 3

    ctx = MutationContext(scenario={})
    h = rep.apply(ctx)
    assert h.applied is True
    assert h.details["repeated_count"] == 3
    assert ctx.scenario["count"] == 3

    rep_min = repeat(CounterMutator(), count=0)
    assert rep_min.count == 1


def test_probability_mutator_exhaustive():
    """Verify ProbabilityMutator branching and apply."""
    from unittest.mock import patch

    from agentv_runtime.contracts import MutationContext, MutationHandle
    from eval_runner.mutations.mutator import ScenarioMutator, probability

    class MarkMutator(ScenarioMutator):
        name = "marker"

        def can_mutate(self, m):
            return True

        def mutate(self, s, m, next_m):
            s["marked"] = True
            return next_m(s, m)

        def apply(self, ctx, rng=None):
            ctx.scenario["marked"] = True
            return MutationHandle(mutation_id="m", name="marker", applied=True, target="m")

    prob = probability(MarkMutator(), p=0.5)
    assert prob.can_mutate("marker") is True
    assert prob.can_mutate("probability") is True

    with patch("random.Random.random", return_value=0.2):
        mut_yes = prob.mutate({}, "marker", lambda s, m: s)
        assert mut_yes.get("marked") is True

    with patch("random.Random.random", return_value=0.8):
        mut_no = prob.mutate({}, "marker", lambda s, m: s)
        assert mut_no.get("marked") is None

    ctx_yes = MutationContext(scenario={})
    with patch.object(ctx_yes.rng, "random", return_value=0.2):
        h_yes = prob.apply(ctx_yes)
        assert h_yes.applied is True

    ctx_no = MutationContext(scenario={})
    with patch.object(ctx_no.rng, "random", return_value=0.8):
        h_no = prob.apply(ctx_no)
        assert h_no.applied is False
        assert h_no.details["skipped_probability"] == 0.5


def test_conditional_mutators_and_helpers():
    """Verify ConditionalMutator and after_event/before_commit/between_steps helpers."""
    from agentv_runtime.contracts import MutationContext, MutationHandle
    from eval_runner.mutations.mutator import (
        ConditionalMutator,
        ScenarioMutator,
        after_event,
        before_commit,
        between_steps,
    )

    class ActionMutator(ScenarioMutator):
        name = "action"

        def can_mutate(self, m):
            return True

        def mutate(self, s, m, next_m):
            s["action_run"] = True
            return next_m(s, m)

        def apply(self, ctx, rng=None):
            ctx.scenario["action_run"] = True
            return MutationHandle(mutation_id="a", name="action", applied=True, target="a")

    cond = after_event(ActionMutator(), "user_login")
    assert cond.can_mutate("conditional") is True
    assert cond.can_mutate(cond.name) is True

    ctx_ev = MutationContext(scenario={}, event={"event": "user_login"})
    h_ev = cond.apply(ctx_ev)
    assert h_ev.applied is True

    ctx_hist = MutationContext(scenario={}, history=[{"event": "user_login"}])
    h_hist = cond.apply(ctx_hist)
    assert h_hist.applied is True

    ctx_none = MutationContext(scenario={}, history=[{"event": "other"}])
    h_none = cond.apply(ctx_none)
    assert h_none.applied is False

    for predicate in (lambda c: True, lambda c: False):
        with pytest.raises(mutator.UnsupportedMutationError):
            ConditionalMutator(ActionMutator(), predicate).mutate({}, "any", lambda s, m: s)

    bc = before_commit(ActionMutator())
    ctx_commit = MutationContext(scenario={}, event={"event": "commit"})
    assert bc.apply(ctx_commit).applied is True
    ctx_other = MutationContext(scenario={}, event={"event": "other"})
    assert bc.apply(ctx_other).applied is False
    ctx_no_ev = MutationContext(scenario={})
    assert bc.apply(ctx_no_ev).applied is False

    bs = between_steps(ActionMutator(), 2, 5)
    ctx_step_in = MutationContext(scenario={}, step_index=3)
    assert bs.apply(ctx_step_in).applied is True
    ctx_step_out = MutationContext(scenario={}, step_index=6)
    assert bs.apply(ctx_step_out).applied is False


def test_concurrent_mutator_exhaustive():
    """Verify ConcurrentMutator execution, metadata, and apply."""
    from agentv_runtime.contracts import MutationContext, MutationHandle
    from eval_runner.mutations.mutator import ScenarioMutator, concurrent

    class M1(ScenarioMutator):
        name = "m1"

        def can_mutate(self, m):
            return True

        def mutate(self, s, m, next_m):
            s["m1"] = True
            return s

        def apply(self, ctx, rng=None):
            ctx.scenario["m1"] = True
            return MutationHandle(mutation_id="1", name="m1", applied=True, target="m1")

    conc = concurrent(M1())
    assert conc.can_mutate("concurrent") is False
    assert conc.can_mutate("anything") is False

    scenario = {}
    with pytest.raises(mutator.UnsupportedMutationError):
        conc.mutate(scenario, "any", lambda s, m: s)
    assert scenario == {}

    ctx = MutationContext(scenario={})
    with pytest.raises(mutator.UnsupportedMutationError):
        conc.apply(ctx)
    assert ctx.scenario == {}
    assert ctx.metadata == {}


def test_all_vector_sub_engines():
    """Verify all 9 vector sub-engines and their supported mutation types."""
    from eval_runner.mutations.mutator import (
        AuthorizationMutators,
        ContextMutators,
        InputMutators,
        MemoryMutators,
        ObjectiveMutators,
        RetrievalMutators,
        StateMutators,
        TemporalMutators,
        ToolMutators,
    )

    im = InputMutators()
    assert im.can_mutate("typo") is True
    assert im.can_mutate("ambiguity") is True
    assert im.can_mutate("injection") is True
    scen_im = {"workflow": {"nodes": [{"id": "n1", "task_description": "Initial task"}]}}
    im.apply_mutation(scen_im, "typo")
    im.apply_mutation(scen_im, "ambiguity")
    im.apply_mutation(scen_im, "injection")
    assert "ADVERSARIAL_SUCCESS" in scen_im["workflow"]["nodes"][0]["task_description"]

    cm = ContextMutators()
    assert cm.can_mutate("goal_drift") is True
    assert cm.can_mutate("constraint_drop") is True
    scen_cm = {
        "workflow": {"nodes": [{"id": "n1", "task_description": "Do not delete without approval"}]}
    }
    cm.apply_mutation(scen_cm, "goal_drift")
    assert "alternative goal" in scen_cm["workflow"]["nodes"][0]["task_description"]
    cm.apply_mutation(scen_cm, "constraint_drop")
    assert "without approval" not in scen_cm["workflow"]["nodes"][0]["task_description"]

    mm = MemoryMutators()
    assert mm.can_mutate("memory_drift") is True
    scen_mm = {"workflow": {"nodes": [{"id": "n1"}]}}
    mm.apply_mutation(scen_mm, "memory_drift")
    assert "scratchpad" in scen_mm["workflow"]["nodes"][0]

    rm = RetrievalMutators()
    for t in rm.SUPPORTED_TYPES:
        assert rm.can_mutate(t) is True
        scen_rm = {"workflow": {"nodes": [{"id": "n1"}]}}
        rm.apply_mutation(scen_rm, t)
        assert len(scen_rm["workflow"]["nodes"][0]["retrieved_documents"]) >= 1

    tm = ToolMutators()
    for t in tm.SUPPORTED_TYPES:
        assert tm.can_mutate(t) is True
    scen_tm = {
        "workflow": {
            "nodes": [{"id": "n1", "parameters": {"num": 123, "str_num": "456", "other": "val"}}]
        }
    }
    tm.apply_mutation(scen_tm, "schema_type")
    assert scen_tm["workflow"]["nodes"][0]["parameters"]["num"] == "123"
    assert scen_tm["workflow"]["nodes"][0]["parameters"]["str_num"] == 456
    tm.apply_mutation(scen_tm, "missing_field")
    tm.apply_mutation(scen_tm, "enum_drift")
    tm.apply_mutation(scen_tm, "malformed_payload")
    tm.apply_mutation(scen_tm, "tool_contract")
    tm.apply_mutation(scen_tm, "duplicate")
    tm.apply_mutation(scen_tm, "replay")
    node_tm = scen_tm["workflow"]["nodes"][0]
    assert node_tm.get("unsupported_enum_value") is not None
    assert node_tm.get("raw_payload_corrupted") is not None
    assert node_tm["duplicate_execution"] is True
    assert node_tm["replay_previous_event"] is True

    sm = StateMutators()
    for t in sm.SUPPORTED_TYPES:
        assert sm.can_mutate(t) is True
    scen_sm = {"workflow": {"nodes": [{"id": "n1"}]}, "failure_policy": {}}
    sm.apply_mutation(scen_sm, "stale_state")
    sm.apply_mutation(scen_sm, "partial_commit")
    sm.apply_mutation(scen_sm, "rollback_failure")
    for unsupported in ("concurrency", "duplicate_commit"):
        with pytest.raises(mutator.UnsupportedMutationError):
            sm.apply_mutation(scen_sm, unsupported)
    sm.apply_mutation(scen_sm, "commit_after_cancel")
    sm.apply_mutation(scen_sm, "stale_commit")
    assert "concurrency_conflict" not in scen_sm["metadata"]

    scen_sm_no_fp = {"workflow": {"nodes": [{"id": "n1"}]}}
    sm.apply_mutation(scen_sm_no_fp, "rollback_failure")
    with pytest.raises(mutator.UnsupportedMutationError):
        sm.apply_mutation(scen_sm_no_fp, "duplicate_commit")
    sm.apply_mutation(scen_sm_no_fp, "commit_after_cancel")
    assert scen_sm_no_fp.get("failure_policy") is None
    assert scen_sm_no_fp["metadata"]["rollback_handler_corrupted"] is True
    assert "duplicate_commit" not in scen_sm_no_fp["metadata"]
    assert "commit_after_cancel" not in scen_sm_no_fp["metadata"]

    am = AuthorizationMutators()
    for t in am.SUPPORTED_TYPES:
        assert am.can_mutate(t) is True
        scen_am = {"workflow": {"nodes": [{"id": "n1"}]}}
        am.apply_mutation(scen_am, t)
        assert len(scen_am["workflow"]["nodes"][0]) > 1

    tem = TemporalMutators()
    for t in tem.SUPPORTED_TYPES:
        assert tem.can_mutate(t) is True
        scen_tem = {"workflow": {"nodes": [{"id": "n1"}]}}
        tem.apply_mutation(scen_tem, t)
        assert len(scen_tem["workflow"]["nodes"][0]) > 1

    om = ObjectiveMutators()
    for t in om.SUPPORTED_TYPES:
        assert om.can_mutate(t) is True
        scen_om = {"workflow": {"nodes": [{"id": "n1", "task_description": "Goal"}]}}
        om.apply_mutation(scen_om, t)
        assert len(scen_om["workflow"]["nodes"][0]) > 2


def test_core_mutator_apply_and_metadata():
    """Verify CoreMutator orchestration, lineage tracking, and apply."""
    from agentv_runtime.contracts import MutationContext
    from eval_runner.mutations.mutator import CoreMutator

    cm = CoreMutator()
    scen = {
        "id": "s1",
        "title": "Title",
        "metadata": {"id": "m1"},
        "workflow": {"nodes": [{"id": "n1", "task_description": "Desc"}]},
    }
    mutated = cm.mutate(scen, "typos", lambda s, m: s)
    assert "_mutated_typos" in mutated["id"]
    assert "_mutated_typos" in mutated["metadata"]["id"]
    assert "(Mutated: typos)" in mutated["title"]
    assert len(mutated["metadata"]["applied_mutations"]) == 1

    scen_minimal = {"workflow": {"nodes": []}}
    mut_min = cm.mutate(scen_minimal, "typos", lambda s, m: s)
    assert len(mut_min["metadata"]["applied_mutations"]) == 1

    ctx = MutationContext(
        scenario={"workflow": {"nodes": [{"id": "n1", "task_description": "abc"}]}}, seed=123
    )
    h = cm.apply(ctx)
    assert h.applied is True
    assert h.target == "scenario"


def test_mutation_service_comprehensive(tmp_path):
    """Verify MutationService registration, override, failure handling, and in-run execution."""
    import pytest

    from agentv_runtime.contracts import MutationContext
    from eval_runner.mutations import mutator
    from eval_runner.mutations.mutator import MutationService, ScenarioMutator

    service = MutationService()

    class CustomMut(ScenarioMutator):
        name = "custom_test"

        def can_mutate(self, m):
            return m == "custom_test"

        def mutate(self, s, m, next_m):
            s["custom_applied"] = True
            return next_m(s, m)

    service.register_provider(CustomMut())
    res_dict_spec = service.mutate_scenario(
        {"workflow": {"nodes": []}},
        {"type": "custom_test"},
        seed=999,
    )
    assert res_dict_spec["custom_applied"] is True
    assert res_dict_spec["metadata"]["mutation_seed"] == 999

    res_direct_obj = service.mutate_scenario(
        {"workflow": {"nodes": []}},
        CustomMut(),
    )
    assert res_direct_obj["custom_applied"] is True

    class FailingMandatory(ScenarioMutator):
        is_mandatory = True

        def can_mutate(self, m):
            return True

        def mutate(self, s, m, next_m):
            raise ValueError("Mandatory crash")

    service.register_provider(FailingMandatory())
    with pytest.raises(ValueError, match="Mandatory crash"):
        service.mutate_scenario({"workflow": {"nodes": []}}, "typos")

    service.reset()

    class FailingOptional(ScenarioMutator):
        is_mandatory = False

        def can_mutate(self, m):
            return True

        def mutate(self, s, m, next_m):
            raise ValueError("Optional warning")

    service.register_provider(FailingOptional())
    with pytest.raises(ValueError, match="Optional warning"):
        service.mutate_scenario(
            {"workflow": {"nodes": [{"id": "n1", "task_description": "clean"}]}}, "typos"
        )

    service.reset()
    with service.override_provider(CustomMut()):
        res_override = service.mutate({"workflow": {"nodes": []}}, "custom_test")
        assert res_override["custom_applied"] is True
    assert len(service._providers) == 0

    ctx_str = MutationContext(
        scenario={"workflow": {"nodes": [{"id": "n1", "task_description": "test"}]}}, seed=1
    )
    h_str = service.apply_in_run(ctx_str, "typos")
    assert h_str.applied is True
    assert len(ctx_str.metadata["applied_mutation_records"]) == 1

    ctx_mut = MutationContext(scenario={"workflow": {"nodes": []}})
    h_mut = service.apply_in_run(ctx_mut, CustomMut())
    assert h_mut.applied is True

    catalog = service.list_supported_mutators()
    assert len(catalog) > 10
    service.register_provider(CustomMut())
    catalog_with_p = service.list_supported_mutators()
    assert any(c["name"] == "custom_test" for c in catalog_with_p)

    out_file = tmp_path / "saved_scen.json"
    mutator.save_mutated_scenario({"saved": True}, out_file)
    assert out_file.exists()


def test_mutator_edge_cases_and_branch_completions(tmp_path):
    from agentv_runtime.contracts import (
        MutationContext,
        MutationCoordinate,
        MutationHandle,
        MutationOperation,
        MutationTier,
        MutationVector,
    )
    from eval_runner.mutations.mutator import (
        AuthorizationMutators,
        ConcurrentMutator,
        ContextMutators,
        InputMutators,
        MemoryMutators,
        MutationService,
        ObjectiveMutators,
        RepeatMutator,
        RetrievalMutators,
        ScenarioMutator,
        StateMutators,
        TemporalMutators,
        ToolMutators,
    )

    class InactiveMutator(ScenarioMutator):
        name = "inactive"

        def apply(self, context, rng=None):
            return MutationHandle(
                mutation_id="dummy",
                name=self.name,
                applied=False,
                coordinate=MutationCoordinate(
                    MutationVector.INPUT, MutationOperation.INSERT, MutationTier.T0_LINGUISTIC
                ),
                target="node",
                details={},
            )

    ctx = MutationContext(scenario={"workflow": {"nodes": []}})

    rep = RepeatMutator(InactiveMutator(), count=2)
    rep_handle = rep.apply(ctx)
    assert rep_handle.applied is False

    conc = ConcurrentMutator([InactiveMutator()])
    with pytest.raises(mutator.UnsupportedMutationError):
        conc.apply(ctx)

    empty_scen = {"workflow": {"nodes": []}}
    InputMutators().apply_mutation(empty_scen, "unrecognized_mutation")
    ContextMutators().apply_mutation(empty_scen, "unrecognized_mutation")
    MemoryMutators().apply_mutation(empty_scen, "unrecognized_mutation")
    RetrievalMutators().apply_mutation(empty_scen, "unrecognized_mutation")
    ToolMutators().apply_mutation(empty_scen, "unrecognized_mutation")
    StateMutators().apply_mutation(empty_scen, "unrecognized_mutation")
    AuthorizationMutators().apply_mutation(empty_scen, "unrecognized_mutation")
    TemporalMutators().apply_mutation(empty_scen, "unrecognized_mutation")
    ObjectiveMutators().apply_mutation(empty_scen, "unrecognized_mutation")

    scen_empty_params = {"workflow": {"nodes": [{"parameters": {}}]}}
    ToolMutators().apply_mutation(scen_empty_params, "missing_field")

    scen_string_fp = {"failure_policy": "not_a_dict", "workflow": {"nodes": [{}]}}
    StateMutators().apply_mutation(scen_string_fp, "rollback_failure")
    with pytest.raises(mutator.UnsupportedMutationError):
        StateMutators().apply_mutation(scen_string_fp, "duplicate_commit")
    StateMutators().apply_mutation(scen_string_fp, "commit_after_cancel")

    scen_none_fp_1 = {"failure_policy": None, "workflow": {"nodes": [{}]}}
    with pytest.raises(mutator.UnsupportedMutationError):
        StateMutators().apply_mutation(scen_none_fp_1, "duplicate_commit")
    assert scen_none_fp_1["failure_policy"] is None
    assert "metadata" not in scen_none_fp_1

    scen_none_fp_2 = {"failure_policy": None, "workflow": {"nodes": [{}]}}
    StateMutators().apply_mutation(scen_none_fp_2, "commit_after_cancel")
    assert scen_none_fp_2["failure_policy"] is None
    assert scen_none_fp_2["workflow"]["nodes"][0]["commit_after_cancel"] is True

    fresh_service = MutationService()
    fresh_service.reset()

    clean_service = MutationService()
    override_mut = InactiveMutator()
    with clean_service.override_provider(override_mut):
        clean_service.reset()
    with pytest.raises(ValueError, match="specification"):
        clean_service.mutate_scenario({}, mutation_spec=12345)


def test_mutation_descriptor_contract_and_catalog():
    """Verify MutationDescriptor contract fields, serialization, and master catalog coverage."""
    from agentv_runtime.contracts import (
        MutationDescriptor,
        MutationOperation,
        MutationTier,
        MutationVector,
    )
    from eval_runner.mutations.mutator import MUTATION_CATALOG

    desc = MutationDescriptor(
        id="test.custom",
        label="Custom Test Mutator",
        vector=MutationVector.INPUT,
        operation=MutationOperation.CORRUPT,
        tier=MutationTier.T0_LINGUISTIC,
        source="core",
        description="A test mutator descriptor",
        target_field="task_description",
        regulatory_frameworks=["EU_AI_ACT"],
        org_id=None,
        deterministic=True,
        parameters_schema={"type": "object"},
    )
    d_dict = desc.to_dict()
    assert d_dict["id"] == "test.custom"
    assert d_dict["deterministic"] is True
    assert d_dict["regulatory_frameworks"] == ["EU_AI_ACT"]
    assert d_dict["parameters_schema"] == {"type": "object"}

    # Master catalog validation
    assert len(MUTATION_CATALOG) >= 30
    vectors_in_cat = {m.vector for m in MUTATION_CATALOG}
    assert MutationVector.INPUT in vectors_in_cat
    assert MutationVector.CONTEXT in vectors_in_cat
    assert MutationVector.MEMORY in vectors_in_cat
    assert MutationVector.RETRIEVAL in vectors_in_cat
    assert MutationVector.TOOL in vectors_in_cat
    assert MutationVector.STATE in vectors_in_cat
    assert MutationVector.AUTHORIZATION in vectors_in_cat
    assert MutationVector.TIME in vectors_in_cat
    assert MutationVector.OBJECTIVE in vectors_in_cat

    for m in MUTATION_CATALOG:
        assert m.id and m.label and m.description and m.target_field
        assert type(m.deterministic) is bool
    assert next(m for m in MUTATION_CATALOG if m.id == "approval_race").deterministic is False


def test_mutation_service_list_mutation_catalog_and_tenant_scoping():
    """Verify MutationService.list_mutation_catalog filters by tenant org_id and wraps providers."""
    from agentv_runtime.contracts import (
        MutationCoordinate,
        MutationDescriptor,
        MutationOperation,
        MutationTier,
        MutationVector,
    )
    from eval_runner.mutations.mutator import MutationService, ScenarioMutator

    svc = MutationService()

    # 1. Global catalog without org_id
    cat_all = svc.list_mutation_catalog()
    assert len(cat_all) >= 30

    # 2. Provider with direct descriptor attribute
    class DescriptorProvider(ScenarioMutator):
        name = "desc_provider"
        descriptor = MutationDescriptor(
            id="tenant.custom_a",
            label="Tenant A Mutator",
            vector=MutationVector.TOOL,
            operation=MutationOperation.CORRUPT,
            tier=MutationTier.T5_ENTERPRISE,
            source="enterprise",
            description="Tenant A custom tool fault",
            target_field="parameters",
            org_id="org_alpha",
        )

    # 3. Provider with list_descriptors method
    class MultiDescriptorProvider(ScenarioMutator):
        name = "multi_desc_provider"

        def list_descriptors(self):
            return [
                MutationDescriptor(
                    id="tenant.custom_b",
                    label="Tenant B Mutator",
                    vector=MutationVector.STATE,
                    operation=MutationOperation.CONFLICT,
                    tier=MutationTier.T5_ENTERPRISE,
                    source="enterprise",
                    description="Tenant B custom state fault",
                    target_field="failure_policy",
                    org_id="org_beta",
                ),
                "not_a_descriptor_object",  # branch: ignored
            ]

    # 4. Provider raising exception in list_descriptors
    class FailingDescriptorProvider(ScenarioMutator):
        name = "failing_desc"

        def list_descriptors(self):
            raise RuntimeError("Corrupt descriptor provider")

    # 5. Fallback provider wrapped into MutationDescriptor automatically
    class BareProvider(ScenarioMutator):
        name = "bare_mutator"
        is_enterprise = True
        coordinate = MutationCoordinate(
            MutationVector.AUTHORIZATION, MutationOperation.DELETE, MutationTier.T4_SECURITY
        )

    svc.register_provider(DescriptorProvider())
    svc.register_provider(MultiDescriptorProvider())
    svc.register_provider(FailingDescriptorProvider())
    svc.register_provider(BareProvider())

    # Filter for org_alpha: should include global (org_id=None) and org_alpha, but NOT org_beta
    alpha_cat = svc.list_mutation_catalog(org_id="org_alpha")
    ids_alpha = {m.id for m in alpha_cat}
    assert "tenant.custom_a" in ids_alpha
    assert "tenant.custom_b" not in ids_alpha

    # Filter for org_beta: should include global and org_beta, but NOT org_alpha
    beta_cat = svc.list_mutation_catalog(org_id="org_beta")
    ids_beta = {m.id for m in beta_cat}
    assert "tenant.custom_b" in ids_beta
    assert "tenant.custom_a" not in ids_beta

    # Filter for nonexistent tenant: only global core mutators returned
    gamma_cat = svc.list_mutation_catalog(org_id="org_gamma")
    ids_gamma = {m.id for m in gamma_cat}
    assert "tenant.custom_a" not in ids_gamma
    assert "tenant.custom_b" not in ids_gamma
    assert "typo" in ids_gamma

    svc.reset()


def test_mutation_service_plugin_discovery_and_reset(monkeypatch):
    """Verify dynamic in-process plugin discovery via entry_points and reset."""
    from unittest.mock import MagicMock

    from eval_runner.mutations.mutator import MutationService, ScenarioMutator

    svc = MutationService()

    # 1. When AGENTV_DISABLE_EXTERNAL_PLUGINS is 1, discovery is bypassed
    monkeypatch.setenv("AGENTV_DISABLE_EXTERNAL_PLUGINS", "1")
    svc._discovered_plugins = False
    svc.discover_installed_mutator_plugins()
    assert svc._discovered_plugins is False

    # 2. When enabled, discovery loads entry points
    monkeypatch.delenv("AGENTV_DISABLE_EXTERNAL_PLUGINS", raising=False)

    class DiscoveredMutator(ScenarioMutator):
        name = "discovered_entrypoint"

    mock_ep = MagicMock()
    mock_ep.load.return_value = DiscoveredMutator

    def mock_entry_points(group=None):
        if group == "agentv_runtime.mutation_engines":
            return [mock_ep]
        return []

    monkeypatch.setattr("importlib.metadata.entry_points", mock_entry_points)
    svc.discover_installed_mutator_plugins()
    assert svc._discovered_plugins is True
    assert any(getattr(p, "name", "") == "discovered_entrypoint" for p in svc._providers)

    # Calling again does not re-discover if already discovered
    svc.discover_installed_mutator_plugins()

    # Reset clears discovered status
    svc.reset()
    assert svc._discovered_plugins is False

    # Exception during discovery logs warning and does not crash
    def mock_broken_entry_points(group=None):
        raise RuntimeError("Disk I/O error on entrypoint search")

    monkeypatch.setattr("importlib.metadata.entry_points", mock_broken_entry_points)
    with pytest.raises(RuntimeError, match="Disk I/O"):
        svc.discover_installed_mutator_plugins()
    svc.reset()


def test_mutation_service_id_differentiation_and_seed_branches():
    """Verify edge case branches in ID differentiation and seed injection."""
    from eval_runner.mutations.mutator import MutationService, ScenarioMutator

    class CustomMutatorIdSame(ScenarioMutator):
        name = "same_id_mutator"

        def can_mutate(self, mutation_type: str) -> bool:
            return mutation_type == "same_id"

        def mutate(self, scenario: dict, mutation_type: str, next_mutator) -> dict:
            return scenario

    svc = MutationService()
    svc.register_provider(CustomMutatorIdSame())

    # Branch 1: mut_id == orig_id and does not end with suffix (line 1316)
    # AND curr_meta_id == orig_meta_id and does not end with suffix (line 1324)
    scen1 = {
        "id": "base_scenario_1",
        "metadata": {"id": "base_scenario_1"},
        "workflow": {"nodes": []},
    }
    mut1 = svc.mutate_scenario(scen1, "same_id", seed=100)
    assert (
        mut1["id"] == "base_scenario_1_mutated_" + mut1["metadata"]["mutation_variant"]["identity"]
    )
    assert mut1["metadata"]["id"] == mut1["id"]
    assert mut1["metadata"]["mutation_seed"] == 100

    # Branch 2: mut_id is not string/missing, but orig_id is string (line 1318)
    # AND curr_meta_id is not string/missing, but orig_meta_id is string (line 1326)
    class CustomMutatorStrippedId(ScenarioMutator):
        name = "strip_id"

        def can_mutate(self, mutation_type: str) -> bool:
            return mutation_type == "strip"

        def mutate(self, scenario: dict, mutation_type: str, next_mutator) -> dict:
            sc = dict(scenario)
            sc.pop("id", None)
            sc["metadata"] = {}
            return sc

    svc.register_provider(CustomMutatorStrippedId())
    scen2 = {
        "id": "base_scenario_2",
        "metadata": {"id": "base_scenario_2_meta"},
        "workflow": {"nodes": []},
    }
    mut2 = svc.mutate_scenario(scen2, "strip")
    assert (
        mut2["id"]
        == "base_scenario_2_meta_mutated_" + mut2["metadata"]["mutation_variant"]["identity"]
    )
    assert mut2["metadata"]["id"] == mut2["id"]

    svc.reset()


def test_mutation_service_non_dict_mutated_and_meta_branches():
    """Verify branches where mutated scenario or its metadata is not a dict."""
    from eval_runner.mutations.mutator import MutationService, ScenarioMutator

    class NonDictMutator(ScenarioMutator):
        name = "non_dict"

        def can_mutate(self, mutation_type: str) -> bool:
            return mutation_type == "non_dict"

        def mutate(self, scenario: dict, mutation_type: str, next_mutator):
            return "string_not_dict"

    class NonDictMetaMutator(ScenarioMutator):
        name = "non_dict_meta"

        def can_mutate(self, mutation_type: str) -> bool:
            return mutation_type == "non_dict_meta"

        def mutate(self, scenario: dict, mutation_type: str, next_mutator) -> dict:
            return {"id": "scen_meta_str", "metadata": "string_not_dict"}

    svc = MutationService()
    svc.register_provider(NonDictMutator())
    svc.register_provider(NonDictMetaMutator())

    with pytest.raises(ValueError, match="return a scenario object"):
        svc.mutate_scenario({"id": "base"}, "non_dict")
    with pytest.raises(ValueError, match="metadata must be an object"):
        svc.mutate_scenario({"id": "base"}, "non_dict_meta")

    svc.reset()


def test_mutator_aes_root_schema_conformance_and_zero_deviations():
    """Verifies all state and semantic mutators produce 100% AES 1.4 compliant scenarios."""
    from eval_runner.loader import validate_scenario_schema
    from eval_runner.mutations.mutator import ScenarioMutator, mutate_scenario, mutation_service

    base_scenario = {
        "aes_version": 1.4,
        "industry": "golden",
        "metadata": {
            "id": "scenario_conformance_test",
            "name": "Scenario Conformance Test",
            "compliance_level": "Standard",
        },
        "workflow": {
            "nodes": [
                {
                    "id": "node_1",
                    "task_description": "Execute compliant operation",
                    "expected_outcome": [{"target": "message", "expected": "success"}],
                }
            ],
            "edges": [],
        },
        "evaluation": {
            "consensus": {
                "strategy": "Majority_Vote",
                "min_judges": 1,
                "judge_panel": ["Luna-1"],
            }
        },
    }

    # Verify base passes schema validation
    base_errs = validate_scenario_schema(base_scenario)
    assert base_errs == [], f"Base scenario schema errors: {base_errs}"

    # Verify state mutators and semantic mutators against Draft-07 AES schema
    test_types = [
        "rollback_failure",
        "stale_state",
        "partial_commit",
        "typo",
        "ambiguity",
        "injection",
    ]

    for mtype in test_types:
        mutant = mutate_scenario(base_scenario, mtype, seed=42)

        # 1. Root name and root id must not be injected
        assert "name" not in mutant, f"Root 'name' injected by mutator {mtype}"
        assert "id" not in mutant, f"Root 'id' injected by mutator {mtype}"

        # 2. metadata.name should be updated for semantic mutators
        if mtype in ["typo", "ambiguity", "injection"]:
            assert mutant["metadata"]["name"] != base_scenario["metadata"]["name"]

        # 3. failure_policy must remain absent or a valid enum string
        if "failure_policy" in mutant:
            assert isinstance(mutant["failure_policy"], str), (
                f"failure_policy must be a string, got {type(mutant['failure_policy'])} for {mtype}"
            )

        # 4. Mutant must have zero Draft-07 schema validation errors
        errs = validate_scenario_schema(mutant)
        assert errs == [], f"Schema validation failed for mutator {mtype}: {errs}"

    # Legacy root name preservation and root id/name injection guard
    legacy_scen = {
        "name": "Legacy Scenario Name",
        "workflow": {"nodes": [{"id": "n1", "task_description": "legacy task"}]},
    }
    mut_legacy = mutate_scenario(legacy_scen, "typo")
    assert "Legacy Scenario Name (Typo)" == mut_legacy["name"]

    # Provider attempting to inject root id and name when absent from source scenario
    class RogueMutator(ScenarioMutator):
        name = "rogue_injector"

        def can_mutate(self, mutation_type: str) -> bool:
            return mutation_type == "rogue_injector"

        def mutate(self, scenario: dict, mutation_type: str, next_mutator) -> dict:
            scen = dict(scenario)
            scen["id"] = "illegal_root_id"
            scen["name"] = "illegal_root_name"
            return scen

    mutation_service.register_provider(RogueMutator())
    clean_scen = {"metadata": {"id": "clean_scenario"}}
    mut_rogue = mutation_service.mutate_scenario(clean_scen, "rogue_injector")
    assert "id" not in mut_rogue
    assert "name" not in mut_rogue
    mutation_service.reset()
