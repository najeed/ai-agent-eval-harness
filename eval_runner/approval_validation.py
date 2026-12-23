"""Shared validation for real approval decisions and one-time action authorization."""

import math
import secrets
import time


class ApprovalValidationError(PermissionError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def validate_expiry(request):
    expires = request.metadata.get("expires_at")
    if expires is None:
        return
    if type(expires) not in (int, float) or not math.isfinite(expires):
        raise ApprovalValidationError("ApprovalExpiryInvalid")
    if time.time() >= expires:
        raise ApprovalValidationError("ApprovalExpired")


def payload_hash_matches(left, right):
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    left, right = left.removeprefix("sha3_256:"), right.removeprefix("sha3_256:")
    return bool(left) and left.isascii() and right.isascii() and secrets.compare_digest(left, right)


def consume_approval(request, binding):
    if request.status != "APPROVED" or request.metadata.get("revocation"):
        raise ApprovalValidationError("ApprovalNotGranted")
    validate_expiry(request)
    if request.run_id != binding["run_id"]:
        raise ApprovalValidationError("ApprovalRunMismatch")
    if not payload_hash_matches(request.outbound_payload_hash, binding["payload_hash"]):
        raise ApprovalValidationError("ApprovalPayloadMismatch")
    if "consumption" in request.metadata:
        raise ApprovalValidationError("ApprovalReplayBlocked")
    request.metadata = {
        **request.metadata,
        "consumption": {
            "run_id": request.run_id,
            "payload_hash": binding["payload_hash"],
            "consumed_at": time.time(),
            "authorization_id": secrets.token_hex(16),
        },
    }
    return request


def consume_rejection(request, binding):
    """Spend a rejected decision only for terminalization, never action execution."""
    if request.status != "REJECTED" or request.metadata.get("revocation"):
        raise ApprovalValidationError("ApprovalNotRejected")
    validate_expiry(request)
    if request.run_id != binding["run_id"]:
        raise ApprovalValidationError("ApprovalRunMismatch")
    if not payload_hash_matches(request.outbound_payload_hash, binding["payload_hash"]):
        raise ApprovalValidationError("ApprovalPayloadMismatch")
    if request.metadata.get("consumption") or request.metadata.get("rejection_consumption"):
        raise ApprovalValidationError("ApprovalReplayBlocked")
    request.metadata = {
        **request.metadata,
        "rejection_consumption": {
            "run_id": request.run_id,
            "payload_hash": binding["payload_hash"],
            "consumed_at": time.time(),
            "finalization_id": secrets.token_hex(16),
        },
    }
    return request


def expire_approval(request, run_id):
    """Shorten a live authorization's expiry while preserving its existing bindings."""
    if request.run_id != run_id:
        raise ApprovalValidationError("ApprovalRunMismatch")
    if (
        request.status not in {"PENDING", "APPROVED"}
        or request.metadata.get("revocation")
        or request.metadata.get("consumption")
    ):
        raise ApprovalValidationError("ApprovalNotExpirable")
    previous = request.metadata.get("expires_at")
    if previous is not None and (type(previous) not in (int, float) or not math.isfinite(previous)):
        raise ApprovalValidationError("ApprovalExpiryInvalid")
    now = time.time()
    expires = min(previous, now) if previous is not None else now
    request.metadata = {
        **request.metadata,
        "expires_at": expires,
        "expiry_change": {
            "previous_expires_at": previous,
            "expires_at": expires,
            "changed_at": now,
        },
    }
    return request


class _InvocationResumeAuthorization:
    """Private, non-serializable proof of this invocation's atomic consumption."""

    __slots__ = (
        "_store",
        "_request",
        "_scope",
        "_state_hash",
        "_consumption_id",
        "_attempt",
        "_branch",
    )

    def __init__(self, store, request, scope, state_hash, attempt, branch):
        import copy

        self._store = store
        self._request = copy.deepcopy(request)
        self._scope = scope
        self._state_hash = state_hash
        self._consumption_id = request.metadata["consumption"]["authorization_id"]
        self._attempt = attempt
        self._branch = branch

    def for_gate(self, *, store, run_id, scope, checkpoint, task_id, attempt, branch):
        import hashlib

        from agentv_runtime.canonical import canonical_json_encode

        if store is not self._store or run_id != self._request.run_id:
            raise ApprovalValidationError("ApprovalInvocationOwnerMismatch")
        if (getattr(scope, "digest", None), getattr(scope, "is_system", False)) != (
            getattr(self._scope, "digest", None),
            False,
        ):
            raise ApprovalValidationError("ApprovalInvocationScopeMismatch")
        if attempt != self._attempt or branch != self._branch:
            raise ApprovalValidationError("ApprovalInvocationBranchMismatch")
        if str(task_id) != str(self._request.metadata.get("task_id")):
            return None
        state = (checkpoint or {}).get("session_state") or checkpoint
        if hashlib.sha256(canonical_json_encode(state)).hexdigest() != self._state_hash:
            raise ApprovalValidationError("ApprovalInvocationCheckpointMismatch")
        current = store.get_request(self._request.approval_token, scope=scope)
        if current is None or current.status != "APPROVED" or current.metadata.get("revocation"):
            raise ApprovalValidationError("ApprovalNotGranted")
        validate_expiry(current)
        consumption = current.metadata.get("consumption") or {}
        if (
            consumption != self._request.metadata.get("consumption")
            or consumption.get("authorization_id") != self._consumption_id
        ):
            raise ApprovalValidationError("ApprovalConsumedByAnotherInvocation")
        # Changes after consumption cannot redirect the accepted authorization.
        for field in (
            "run_id",
            "scope",
            "scope_digest",
            "checkpoint_id",
            "outbound_payload_hash",
            "manifest_id",
            "action_payload",
        ):
            if getattr(current, field) != getattr(self._request, field):
                raise ApprovalValidationError("ApprovalBindingChanged")
        if current.metadata.get("task_id") != self._request.metadata.get("task_id"):
            raise ApprovalValidationError("ApprovalTaskChanged")
        return current


def _validate_resume_bindings(
    *,
    approval_store,
    checkpoint_store,
    run_id,
    token,
    checkpoint,
    scope,
    scenario_version_id=None,
    expected_status="APPROVED",
):
    """Validate every binding before using the provider's existing atomic consume.

    A failure after consumption does not unspend authorization. A new invocation
    must obtain a newly reviewed authorization; no transport retry ticket is made.
    """
    import hashlib
    import hmac

    from agentv_runtime.canonical import canonical_json_encode

    if scope is not None and (scope.is_system or not scope.tags):
        raise ApprovalValidationError("ApprovalVerifiedScopeRequired")
    state = (checkpoint or {}).get("session_state") or checkpoint
    if not isinstance(state, dict) or not token:
        raise ApprovalValidationError("ApprovalCheckpointRequired")
    request = approval_store.get_request(token, scope=scope)
    if (
        request is None
        or request.run_id != run_id
        or request.status != expected_status
        or request.metadata.get("revocation")
    ):
        raise ApprovalValidationError("ApprovalNotGranted")
    validate_expiry(request)
    if "consumption" in request.metadata or "rejection_consumption" in request.metadata:
        raise ApprovalValidationError("ApprovalReplayBlocked")
    if (
        scope is not None
        or request.scope
        or request.scope_digest
        or state.get("scope")
        or state.get("scope_digest")
    ):
        if (
            scope is None
            or dict(request.scope) != dict(scope.tags)
            or request.scope_digest != scope.digest
        ):
            raise ApprovalValidationError("ApprovalScopeMismatch")
        if state.get("scope") != dict(scope.tags) or state.get("scope_digest") != scope.digest:
            raise ApprovalValidationError("ApprovalCheckpointScopeMismatch")
    if state.get("evaluation_run_id") != run_id:
        raise ApprovalValidationError("ApprovalCheckpointRunMismatch")
    if not isinstance(state.get("approval_token"), str) or not hmac.compare_digest(
        state["approval_token"], token
    ):
        raise ApprovalValidationError("ApprovalCheckpointTokenMismatch")
    task = state.get("task_id")
    if not isinstance(task, str) or not task or request.metadata.get("task_id") != task:
        raise ApprovalValidationError("ApprovalCheckpointTaskMismatch")
    if not request.checkpoint_id:
        raise ApprovalValidationError("ApprovalCheckpointIdentifierMissing")
    checkpoint_id = str(request.checkpoint_id).rsplit("/", 1)[-1]
    persisted = checkpoint_store.load(run_id, checkpoint_id)
    persisted_state = (persisted or {}).get("session_state") or persisted
    state_hash = hashlib.sha256(canonical_json_encode(state)).hexdigest()
    if (
        not isinstance(persisted_state, dict)
        or hashlib.sha256(canonical_json_encode(persisted_state)).hexdigest() != state_hash
    ):
        raise ApprovalValidationError("ApprovalCheckpointMismatch")
    if request.manifest_id != state.get("manifest_id") or not request.manifest_id:
        raise ApprovalValidationError("ApprovalCheckpointManifestMismatch")
    if scenario_version_id is not None and state.get("scenario_version_id") != scenario_version_id:
        raise ApprovalValidationError("ApprovalCheckpointScenarioMismatch")
    payload = state.get("action_payload")
    if not isinstance(payload, dict):
        raise ApprovalValidationError("ApprovalCheckpointPayloadMissing")
    payload_hash = "sha3_256:" + hashlib.sha3_256(canonical_json_encode(payload)).hexdigest()
    if request.action_payload != payload:
        raise ApprovalValidationError("ApprovalActionPayloadMismatch")
    if not payload_hash_matches(request.outbound_payload_hash, payload_hash):
        raise ApprovalValidationError("ApprovalPayloadMismatch")
    composition = state.get("composition_state")
    if composition is not None and (
        not isinstance(composition, dict) or composition.get("version") != 1
    ):
        raise ApprovalValidationError("ApprovalCompositionVersionMismatch")
    attempt = composition.get("attempt_number", 1) if isinstance(composition, dict) else 1
    branch = composition.get("branch_id", "root") if isinstance(composition, dict) else "root"
    return request, state_hash, attempt, branch, payload_hash


def authorize_resume_invocation(
    *, approval_store, checkpoint_store, run_id, token, checkpoint, scope, scenario_version_id=None
):
    request, state_hash, attempt, branch, payload_hash = _validate_resume_bindings(
        approval_store=approval_store,
        checkpoint_store=checkpoint_store,
        run_id=run_id,
        token=token,
        checkpoint=checkpoint,
        scope=scope,
        scenario_version_id=scenario_version_id,
    )
    consume = getattr(approval_store, "consume_request", None)
    if not callable(consume):
        raise ApprovalValidationError("ApprovalAtomicConsumptionRequired")
    consumed = consume(token, run_id=run_id, payload_hash=payload_hash, scope=scope)
    if consumed is None or not (consumed.metadata.get("consumption") or {}).get("authorization_id"):
        raise ApprovalValidationError("ApprovalConsumptionReceiptMissing")
    for field in (
        "run_id",
        "scope",
        "scope_digest",
        "checkpoint_id",
        "outbound_payload_hash",
        "manifest_id",
        "action_payload",
    ):
        if getattr(consumed, field) != getattr(request, field):
            raise ApprovalValidationError("ApprovalBindingChangedDuringConsumption")
    if consumed.metadata.get("task_id") != request.metadata.get("task_id"):
        raise ApprovalValidationError("ApprovalTaskChangedDuringConsumption")
    return _InvocationResumeAuthorization(
        approval_store, consumed, scope, state_hash, attempt, branch
    )


class _InvocationRejectionAuthorization:
    """No for_gate method: terminal rejection cannot authorize an outbound action."""

    def __init__(self, request):
        import copy

        self._request = copy.deepcopy(request)


def authorize_rejection_invocation(
    *, approval_store, checkpoint_store, run_id, token, checkpoint, scope, scenario_version_id=None
):
    request, _, _, _, payload_hash = _validate_resume_bindings(
        approval_store=approval_store,
        checkpoint_store=checkpoint_store,
        run_id=run_id,
        token=token,
        checkpoint=checkpoint,
        scope=scope,
        scenario_version_id=scenario_version_id,
        expected_status="REJECTED",
    )
    consume = getattr(approval_store, "consume_rejection", None)
    if not callable(consume):
        raise ApprovalValidationError("RejectionAtomicConsumptionRequired")
    consumed = consume(token, run_id=run_id, payload_hash=payload_hash, scope=scope)
    if consumed is None or not (consumed.metadata.get("rejection_consumption") or {}).get(
        "finalization_id"
    ):
        raise ApprovalValidationError("RejectionConsumptionReceiptMissing")
    for field in (
        "run_id",
        "scope",
        "scope_digest",
        "checkpoint_id",
        "outbound_payload_hash",
        "manifest_id",
        "action_payload",
    ):
        if getattr(consumed, field) != getattr(request, field):
            raise ApprovalValidationError("ApprovalBindingChangedDuringConsumption")
    if (
        consumed.metadata.get("task_id") != request.metadata.get("task_id")
        or consumed.status != "REJECTED"
    ):
        raise ApprovalValidationError("ApprovalTaskChangedDuringConsumption")
    return _InvocationRejectionAuthorization(consumed)
