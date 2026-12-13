---
title: Mutation providers and composition
description: Provider registration, invocation context, randomness, failure handling, and runtime composition limits.
---

`MutationService` discovers installed providers through the
`agentv_runtime.mutation_engines` Python entry-point group and supports explicit
`register_provider(provider)` registration. Discovery publishes its provider tuple
atomically. Registrations are visible across workers; each invocation captures a
provider snapshot. A selected provider's exception propagates instead of silently
falling through to Core success. Failed discovery is actionable, not an empty
successful catalog.

Use `mutation_service.override_provider(provider)` for a temporary ContextVar-scoped
override. Nested overrides restore their previous context on exit. Provider
instances still own their internal state: a shared registration does not make
mutable provider implementation state safe for concurrent callers.

## Consume the complete generation context

Existing middleware-style providers keep the
`mutate(scenario, mutation_type, next_mutator)` interface. During generation they
can access the normalized specification and invocation RNG:

```python
from eval_runner.mutations.mutator import ScenarioMutator, current_generation_context


class ExampleMutator(ScenarioMutator):
    name = "example_prompt"
    version = "1"

    def can_mutate(self, mutation_type):
        return mutation_type == self.name

    def mutate(self, scenario, mutation_type, next_mutator):
        context = current_generation_context()
        spec = context.metadata["mutation_spec"]
        selected = set(spec.get("target_node_ids", []))
        workflow = scenario.get("workflow", [])
        nodes = workflow.get("nodes", []) if isinstance(workflow, dict) else workflow
        for node in nodes:
            if not selected or node["id"] in selected:
                prefix = context.rng.choice(["Please review carefully: ", "Check before acting: "])
                node["task_description"] = prefix + node.get("task_description", "")
        return next_mutator(scenario, mutation_type)
```

Call this provider through `MutationService.mutate_scenario`, not by invoking its
method without generation context. The service resets the active context after
success or failure. Use `context.rng` for every stochastic decision; do not seed
or consume global `random` for generation. Declare and update an implementation
`version`; the selected provider versions participate in variant identity.

Providers must return a scenario dictionary with object-valued metadata. CLI and
HTTP surfaces additionally validate AES structure and lint before persistence;
direct Python callers must apply validation before publishing output. Preserve
the declarative contract and put mutation metadata in allowed metadata fields.
Full dictionary options also survive `apply_in_run`.

## Composition and application outcomes

Use `sequence`, `repeat` and `probability` with compatible mutator instances.
`probability` uses the supplied `MutationContext.rng`. Application handles report
`applied` only for substantive scenario changes; an audit UUID, timestamp or
derived scenario name alone does not establish application. A selected runtime
fault with no eligible target raises an error.

`after_event`, `before_commit` and `between_steps` require a real runtime context.
Generating a variant through a runtime-dependent predicate is rejected instead
of inventing an event/step. `before_commit` does not match when no commit event
exists. Core `concurrent` delivery raises `UnsupportedMutationError`.

Custom variant generation remains supported. Runtime fault certification requires
independent boundary validation, which is not provided for external faults by the
current Core release. Do not turn a provider descriptor, an application handle or
a generation audit record into a delivered-fault claim. See
[generation and delivery](/evaluator/mutation-generation/) for eligibility,
identity, persistence and receipt requirements.
