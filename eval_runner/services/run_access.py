"""Scoped provider reads shared by run verification transports."""

from agentv_runtime.scope import get_active_scope_policy


def is_safe_run_id(run_id):
    from eval_runner.utils.safe_path import SafeRunPathResolver

    try:
        SafeRunPathResolver.validate_run_id(run_id)
    except (PermissionError, ValueError):
        return False
    return True


def resolve_cli_context(args, *, bound_context=None):
    """Resolve explicit CLI scope through the configured authorization policy."""
    tags = {}
    try:
        raw_scope = vars(args).get("scope")
    except TypeError:
        raw_scope = getattr(args, "scope", None)
    for entry in raw_scope or []:
        if not isinstance(entry, str) or "=" not in entry:
            raise ValueError("Scope entries must be KEY=VALUE strings")
        key, value = (part.strip() for part in entry.split("=", 1))
        if not key or not value or key in tags:
            raise ValueError("Scope keys and values must be nonempty and keys unique")
        tags[key] = value
    if bound_context:
        if tags and tags != bound_context:
            raise PermissionError("CLI scope does not match the composed execution scope")
        tags = dict(bound_context)
    policy = get_active_scope_policy()
    token = policy.resolve_scope({"type": "cli", "context": tags})
    if token is None or (policy.is_scope_mandatory() and not token.tags):
        raise PermissionError("A valid execution scope is required by the authorization policy")
    return dict(token.tags) or None


def inspect_provider_run(run_id, *, run_store=None, context=None):
    """Verify an owned run without reading another scope's trace or certificate."""
    if not is_safe_run_id(run_id):
        raise ValueError("Valid Run ID is required")
    from eval_runner.runtime_services import resolve_run_store

    store = resolve_run_store(explicit=run_store)
    if store.get_run(run_id, context=context) is None:
        raise LookupError("Run not found")
    manifest = store.get_manifest(run_id, context=context)
    trace = store.get_trace_bytes(run_id, context=context)
    if not manifest or trace is None:
        raise LookupError("Trace or certificate not found")
    from eval_runner.verifier import TraceVerifier

    return TraceVerifier.verify_run(run_id, run_store=store, context=context), manifest
