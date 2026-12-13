---
title: World Shimming
description: Guide to environment simulators for stateful, high-fidelity agent evaluation.
---

World shims implement stateful test environments. Register a simulator class,
then explicitly enable it in the scenario and allow it through the global gate.

## Implement the complete tool name

The sandbox routes a tool by its shim prefix and passes the entire tool name to
`BaseSimulator.execute`. That method looks up `handle_<complete_tool_name>`:

```python
from eval_runner.plugins import BaseEvalPlugin
from eval_runner.simulators import BaseSimulator


class IndustrialIoTSimulator(BaseSimulator):
    def handle_industrial_iot_read_sensor(self, params: dict) -> dict:
        self.state["sensor_active"] = True
        return {"status": "success", "payload": {"reading": 42}}


class MyShimPlugin(BaseEvalPlugin):
    def on_register_simulators(self, registry: dict):
        registry["industrial_iot"] = IndustrialIoTSimulator
```

The sandbox instantiates the registered class with `config=shim_cfg`. Dynamic
guest data belongs under `payload`: `ShimResultProxy` only exposes its allowed
guest keys (`status`, `message`, stdout/stderr, returncode, cwd and payload).
Known built-in business fields such as issue IDs, search matches and tokens are
normalized into `payload`; unknown top-level fields are not automatically exposed.
Private forensic metadata belongs in the separate metadata channel. This Python
wrapper is not a security boundary for arbitrary host code holding the object.

Add this root fragment to a valid AES scenario:

```json
{"enabled_shims": ["industrial_iot"]}
```

Call `industrial_iot_read_sensor` with `tool_name` / `tool_params`. The source
scenario remains the declarative contract; register the plugin through
`agentv_runtime.plugins` or the persistent plugin registry.

## Middleware and lifecycle

`SimulatorMiddleware.process_action(simulator, action, params, next_call)` wraps
dispatch. Register middleware with `sim.register_middleware(instance)`.
Every middleware may call `next_call()` at most once. Errors propagate before
or after the handler; no retry or fallback repeats an ambiguous state change.
API/terminal aliases and IoT dispatch enter the same middleware pipeline.
`quiesce()` settles asynchronous work before verification; the sandbox applies
a five-second timeout. Failure returns `SIMULATOR_OBSERVATION_INVALID`, preserves
`action_status` separately and invalidates the required observation. The action
is not retried. Cleanup releases resources according to the provider lifecycle.

The built-in registry includes 20 simulators, such as git, database, terminal,
browser, CRM, Stripe and IoT. Their actions and state behavior are defined in
`eval_runner.simulators`; do not infer live external execution from a shim name.

## Activation

`GLOBAL_ENABLED_SHIMS=*` permits all registered names through the global gate;
`GLOBAL_ENABLED_SHIMS=git,api` permits only those names. An absent scenario list
activates relevant shims; a present list restricts activation to its names or `*`.
See [discovery](/evaluator/discovery/) for the exact policy. Common argument-schema,
policy, cancellation and shared-state authorization checks precede simulator
dispatch. Per-action simulator schemas belong in `config["tools"]`.

The default administrator profile is `offline`. External effects and terminal
commands require the capabilities described in
[execution profiles](/extender/pluggable-simulators-triage/#execution-profiles-and-supported-state-operations).
Physical database/Git/browser/terminal providers reject checkpoint, fork and replay;
pure dictionary state can branch. Do not inherit `checkpoint_supported = True`
for an external resource without implementing its physical state contract.
