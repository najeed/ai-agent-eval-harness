"""
agentv_runtime.interfaces
Authoritative Public Extension Families and Architecture Contracts (v2.0.0).

Neutral contract layer defining extension families and storage interfaces
for AgentV OS Runtime and Control Plane seams.
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from collections.abc import Generator, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from agentv_runtime.config import ConfigurationRevisionRecord
    from agentv_runtime.contracts import MutationDescriptor


class ConfigurationStoreError(RuntimeError):
    """A selected configuration store failed; another store must never be tried."""


class ConfigurationStoreCorrupt(ConfigurationStoreError):
    """Evidence or immutable bindings are inconsistent."""


class ConfigurationStoreConflict(ConfigurationStoreError):
    """The scoped snapshot was superseded; the mutation did not commit."""


class ConfigurationStoreUnavailable(ConfigurationStoreError):
    """Storage failed before publication; the mutation did not commit."""


class ConfigurationStoreUncertain(ConfigurationStoreError):
    """Publication may have committed; reconcile this identity before retrying."""

    def __init__(self, commit_id: str):
        self.commit_id = commit_id
        super().__init__(f"Configuration commit {commit_id} requires authoritative readback")


@dataclass(frozen=True)
class ConfigurationCommitReceipt:
    commit_id: str
    generation: int
    mutation_digest: str


@runtime_checkable
class ConfigurationRevisionTransaction(Protocol):
    """One coherent scoped snapshot, invalid after context exit.

    Implementations serialize writers or CAS the generation. Returned records are
    detached. accept allocates an immutable sequence and replaces the desired head;
    save cannot replace immutable desired bindings. activate only permits the head.
    This port persists policy decisions; the lifecycle service owns convergence.
    """

    @property
    def generation(self) -> int: ...
    @property
    def head_id(self) -> str | None: ...
    @property
    def active_id(self) -> str | None: ...
    def get(self, revision_id: str) -> ConfigurationRevisionRecord | None: ...
    def list(self) -> list[ConfigurationRevisionRecord]: ...
    def accept(self, record: ConfigurationRevisionRecord) -> None: ...
    def save(self, record: ConfigurationRevisionRecord) -> None: ...
    def activate(self, revision_id: str) -> None: ...


@runtime_checkable
class ConfigurationRevisionStore(Protocol):
    """Borrowed storage, with atomic records/head/active/receipt publication.

    Commit IDs identify one mutation, never an instruction to replay a transition.
    An injected failure or missing record must not select a filesystem fallback.
    Scope must contain the exact four verified tags. Reads use transaction snapshots.
    """

    def transaction(
        self, scope: Mapping[str, str], *, commit_id: str | None = None
    ) -> AbstractContextManager[ConfigurationRevisionTransaction]: ...

    def read_commit(
        self, scope: Mapping[str, str], commit_id: str
    ) -> ConfigurationCommitReceipt | None: ...


# ==============================================================================
# 1. ExecutionBackend Contract
# ==============================================================================


class ExecutionBackend(ABC):
    """
    Neutral abstraction for evaluation run execution.
    OSS Reference: InProcessExecutionBackend
    Control Plane / Enterprise: TemporalExecutionBackend / KubernetesExecutionBackend
    """

    @abstractmethod
    def submit(self, run_id: str, scenario_data: dict[str, Any], **kwargs: Any) -> Any:
        """Submits an evaluation run for execution."""
        raise NotImplementedError

    @abstractmethod
    def status(self, run_id: str) -> dict[str, Any]:
        """Returns the current execution status and metadata for a run."""
        raise NotImplementedError

    @abstractmethod
    def cancel(self, run_id: str, reason: str | None = None) -> bool:
        """Cancels an in-progress evaluation run."""
        raise NotImplementedError

    @abstractmethod
    def resume(self, run_id: str, resumption_token: str | None = None, **kwargs: Any) -> Any:
        """Resumes a paused or checkpointed evaluation run."""
        raise NotImplementedError


# ==============================================================================
# 2. CheckpointStore Contract
# ==============================================================================


class CheckpointStore(ABC):
    """
    Abstraction for persisting and loading evaluation session checkpoints.
    OSS Reference: SQLiteCheckpointStore / LocalFileCheckpointStore
    Control Plane / Enterprise: PostgresCheckpointStore / DynamoDBCheckpointStore
    """

    @abstractmethod
    def save(
        self,
        run_id: str,
        checkpoint_id: str,
        state: dict[str, Any],
        metadata: dict[str, Any] | None = None,
    ) -> str:
        """Persists a session state checkpoint. Returns the checkpoint ID or URI."""
        raise NotImplementedError

    @abstractmethod
    def load(self, run_id: str, checkpoint_id: str | None = None) -> dict[str, Any] | None:
        """Loads the latest or specific session checkpoint state for a run."""
        raise NotImplementedError

    @abstractmethod
    def delete(self, run_id: str, checkpoint_id: str | None = None) -> bool:
        """Deletes checkpoints for a given run."""
        raise NotImplementedError

    @abstractmethod
    def list_checkpoints(self, run_id: str) -> list[dict[str, Any]]:
        """Lists metadata for all checkpoints recorded for a run."""
        raise NotImplementedError


# ==============================================================================
# 3. SigningBackend Contract
# ==============================================================================


class SigningBackend(ABC):
    """
    Abstraction for cryptographic signing and signature verification of evaluation traces.
    OSS Reference: LocalEd25519SigningBackend
    Control Plane / Enterprise: KMSSigningBackend / VaultSigningBackend
    """

    # KMS/HSM providers normally accept an opaque logical identity ID.  Local
    # reference providers set this when they require exportable PEM/DER key
    # material instead.  Core branches only on this contract capability, never
    # on a concrete provider type.
    requires_private_key_material: bool = False

    def can_sign(self) -> bool:
        """Indicates whether this signing backend is configured and capable of signing payloads."""
        return True

    @abstractmethod
    def sign_payload(
        self, payload: bytes, key_identifier: str | Path | Any = None, **kwargs: Any
    ) -> str | dict[str, Any]:
        """
        Signs payload bytes. Artifact callers pass the versioned artifact ``purpose``
        keyword and require a complete ``agentv.signature.digest-envelope.v1``
        response from agentv_runtime.signatures. Raw Ed25519 hex is only a low-level
        primitive for DigestEnvelopeSigningBackend, never an artifact signature.
        Unversioned signature/sig metadata wrappers are not artifact signing contracts.
        DigestEnvelopeSigningBackend adapts an explicitly selected RAW signer; the
        RAW provider signs canonical envelope bytes, never an unlabeled payload digest.
        Remote errors must propagate without choosing a different signing authority.
        """
        raise NotImplementedError

    @abstractmethod
    def verify_signature(
        self,
        payload: bytes,
        signature: str | dict[str, Any],
        public_key_identifier: str | Path | Any = None,
        **kwargs: Any,
    ) -> bool:
        """Verifies that the signature matches the payload under the public key."""
        raise NotImplementedError


# ==============================================================================
# 4. ArtifactStore Contract
# ==============================================================================


class ArtifactStore(ABC):
    """
    Abstraction for persisting and retrieving evaluation artifacts, trajectories, and blobs.
    OSS Reference: LocalFileArtifactStore
    Control Plane / Enterprise: S3ArtifactStore / GCSArtifactStore / AzureBlobArtifactStore
    """

    is_remote: bool = False

    @abstractmethod
    def store_artifact(
        self,
        run_id: str,
        artifact_name: str,
        content: bytes | str,
        content_type: str | None = None,
        metadata: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> str:
        """Stores an artifact and returns its persistent URI / path."""
        raise NotImplementedError

    @abstractmethod
    def get_artifact(self, run_id: str, artifact_name: str) -> bytes | None:
        """Retrieves raw artifact content by run ID and name."""
        raise NotImplementedError

    @abstractmethod
    def exists(self, run_id: str, artifact_name: str) -> bool:
        """Checks if a given artifact exists for a run."""
        raise NotImplementedError

    @abstractmethod
    def list_artifacts(self, run_id: str) -> list[dict[str, Any]]:
        """Lists all artifacts associated with a run."""
        raise NotImplementedError

    @abstractmethod
    def seal(self, run_id: str, metadata: dict[str, Any] | None = None) -> None:
        """Seals the artifact vault for a run, transitioning it to immutable READ_ONLY state."""
        raise NotImplementedError

    @abstractmethod
    def is_sealed(self, run_id: str) -> bool:
        """Returns True if the run artifact vault has been sealed against further mutations."""
        raise NotImplementedError

    def supports_transactional_seal(self) -> bool:
        """Whether this store can participate in certification's atomic seal commit.

        Stores which only expose a one-way ``seal`` operation must return False:
        certification refuses them rather than risking a partially committed
        certificate when a second durable authority fails.
        """
        return False


# ==============================================================================
# 5. PolicyEvaluator & PolicyEvaluationResult Contract
# ==============================================================================


class PolicyEvaluationResult:
    """Standard result structure for a policy evaluation decision."""

    def __init__(
        self,
        allowed: bool,
        policy_id: str,
        reason: str | None = None,
        violations: list[dict[str, Any]] | None = None,
        metadata: dict[str, Any] | None = None,
    ):
        self.allowed = allowed
        self.policy_id = policy_id
        self.reason = reason or ("Policy passed" if allowed else "Policy violated")
        self.violations = violations or []
        self.metadata = metadata or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "policy_id": self.policy_id,
            "reason": self.reason,
            "violations": self.violations,
            "metadata": self.metadata,
        }


class PolicyEvaluator(ABC):
    """
    Abstraction for policy rule evaluation and runtime sandbox constraint gating.
    OSS Reference: BasicFieldPolicyEvaluator
    Control Plane / Enterprise: OPAPolicyEvaluator / CedarPolicyEvaluator
    """

    @abstractmethod
    def evaluate_policy(
        self,
        policy_spec: dict[str, Any] | str,
        input_data: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> PolicyEvaluationResult:
        """Evaluates input data against a policy specification."""
        raise NotImplementedError

    @abstractmethod
    def validate_policy(self, policy_spec: dict[str, Any]) -> bool:
        """Validates that a policy specification schema is syntactically correct and supported."""
        raise NotImplementedError


# ==============================================================================
# 6. AuthorizationBackend & AuthPrincipal Contract
# ==============================================================================


class AuthPrincipal:
    """Represents an authenticated principal (user, service account, api token)."""

    def __init__(
        self,
        principal_id: str,
        roles: list[str] | None = None,
        permissions: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        context_version: str | None = None,
        context: dict[str, str] | None = None,
        authorized_contexts: list[dict[str, Any]] | None = None,
    ):
        self.principal_id = principal_id
        self.roles = roles or []
        self.permissions = permissions or []
        self.metadata = metadata or {}
        # Context is provider-owned entitlement data.  It is intentionally a
        # contract field rather than a Console-specific role or tenant map.
        self.context_version = context_version
        self.context = context
        self.authorized_contexts = authorized_contexts

    def to_dict(self) -> dict[str, Any]:
        return {
            "principal_id": self.principal_id,
            "roles": self.roles,
            "permissions": self.permissions,
            "metadata": self.metadata,
            "context_version": self.context_version,
            "context": self.context,
            "authorized_contexts": self.authorized_contexts,
        }


class AuthorizationBackend(ABC):
    """
    Abstraction for access control, token validation, and permission checks.
    OSS Reference: SimpleAPIKeyAuthBackend
    Control Plane / Enterprise: OIDC_SCIM_AuthBackend
    """

    @abstractmethod
    def validate_token(self, token: str) -> AuthPrincipal | None:
        """Validates an incoming bearer/API token and returns the principal if valid."""
        raise NotImplementedError

    @abstractmethod
    def check_permission(self, principal: AuthPrincipal, resource: str, action: str = "") -> bool:
        """Checks if the principal is authorized to perform action on resource."""
        raise NotImplementedError

    def get_service_credential(self) -> str | None:
        """
        Returns a configured machine/service credential for server-to-server operations.
        Returns None if not configured or not supported.
        """
        return None


# ==============================================================================
# 7. CatalogStore Contract
# ==============================================================================


class CatalogStore(ABC):
    """
    Abstraction for scenario discovery, catalog management, and scenario resolution.
    OSS Reference: LocalFileCatalogStore
    Control Plane / Enterprise: RemoteCatalogStore / PostgresCatalogStore
    """

    @abstractmethod
    def list_scenarios(self, category: str | None = None) -> list[dict[str, Any]]:
        """Lists available scenario metadata in the catalog."""
        raise NotImplementedError

    @abstractmethod
    def get_scenario(self, scenario_id: str) -> dict[str, Any] | None:
        """Retrieves parsed scenario definition by identifier."""
        raise NotImplementedError

    @abstractmethod
    def save_scenario(self, scenario_id: str, scenario_data: dict[str, Any]) -> str:
        """Persists or updates a scenario in the catalog."""
        raise NotImplementedError

    @abstractmethod
    def delete_scenario(self, scenario_id: str) -> bool:
        """Removes a scenario from the catalog."""
        raise NotImplementedError


# ==============================================================================
# 8. RunStore Contract
# ==============================================================================


class RunStorageProvider(ABC):
    """
    Authoritative CRUDS and trace-streaming abstraction for evaluation runs.
    OSS Reference: LocalFileRunStore
    Control Plane / Enterprise: PostgresRunStore / ClickHouseRunStore
    """

    @abstractmethod
    def create_run(
        self,
        run_id: str,
        scenario_id: str,
        agent_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        status: str = "OPEN",
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Creates the authoritative run record."""
        raise NotImplementedError

    @abstractmethod
    def reserve_submission(
        self,
        run_id: str,
        scenario_id: str,
        agent_id: str | None,
        metadata: dict[str, Any],
        context: dict[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Atomically reserves a scoped submission before dispatch."""
        raise NotImplementedError

    @abstractmethod
    def get_submission(
        self, run_id: str, context: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """Returns the scoped admission record for a submitted run."""
        raise NotImplementedError

    @abstractmethod
    def transition_submission(
        self,
        run_id: str,
        expected_state: str | tuple[str, ...],
        state: str,
        context: dict[str, Any],
    ) -> dict[str, Any]:
        """Compare-and-swap a submission lifecycle transition."""
        raise NotImplementedError

    @abstractmethod
    def get_run(self, run_id: str, context: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Retrieves a run summary by ID."""
        raise NotImplementedError

    @abstractmethod
    def get_manifest(
        self, run_id: str, context: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """Retrieves the published manifest."""
        raise NotImplementedError

    @abstractmethod
    def get_events(
        self, run_id: str, offset: int = 0, limit: int = 1000, context: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        """Retrieves persisted trace events."""
        raise NotImplementedError

    @abstractmethod
    def get_trace_bytes(self, run_id: str, context: dict[str, Any] | None = None) -> bytes | None:
        """Returns the provider's authoritative serialization of a run trace.

        Returned bytes must be the exact canonical serialization committed and
        signed for the run.  This deliberately has no event-object fallback:
        reconstructing JSONL after the fact can change evidence bytes.
        """
        raise NotImplementedError

    @abstractmethod
    def update_run_status(
        self,
        run_id: str,
        status: str,
        details: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
    ) -> bool:
        """Updates the lifecycle status."""
        raise NotImplementedError

    @abstractmethod
    def append_events(
        self, run_id: str, events: list[dict[str, Any]], context: dict[str, Any] | None = None
    ) -> int:
        """Appends a batch of trace events.

        Providers must reject writes while a run is ``FINALIZING`` or
        ``SEALED``.  Certification acquires its fenced lease before reading
        provider evidence, so accepting a write in either state would permit
        an unsigned mutation after the certification snapshot.
        """
        raise NotImplementedError

    @abstractmethod
    def save_run_manifest(
        self, run_id: str, manifest: dict[str, Any], context: dict[str, Any] | None = None
    ) -> str:
        """Publishes the final immutable manifest."""
        raise NotImplementedError

    @abstractmethod
    def delete_run(self, run_id: str, context: dict[str, Any] | None = None) -> bool:
        """Deletes a run and its metadata."""
        raise NotImplementedError

    @abstractmethod
    def list_runs(
        self, limit: int = 100, offset: int = 0, context: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        """Lists runs with pagination."""
        raise NotImplementedError

    @abstractmethod
    def search_runs(
        self,
        query: str = "",
        filters: dict[str, Any] | None = None,
        limit: int = 100,
        offset: int = 0,
        context: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Searches runs within the caller context."""
        raise NotImplementedError

    @abstractmethod
    def stream_events(
        self, run_id: str, from_seq: int = 0, context: dict[str, Any] | None = None
    ) -> Generator[dict[str, Any], None, None]:
        """Streams events starting at a sequence index."""
        raise NotImplementedError

    def get_lifecycle(self, run_id: str, context: dict[str, Any] | None = None) -> str | None:
        """Query the authoritative lifecycle state for an evaluation run.

        Returns the persistent lifecycle string or None if run does not exist.
        """
        run = self.get_run(run_id, context=context)
        if run and isinstance(run, dict):
            return run.get("lifecycle") or run.get("status")
        return None

    # Certification leases are intentionally provider-owned.  They are
    # concrete opt-in methods (rather than ABC additions) so an older provider
    # fails closed at certification time with a precise compatibility error.
    def acquire_certification_lease(
        self,
        run_id: str,
        *,
        owner_id: str,
        fencing_token: str,
        timeout_seconds: float,
        context: dict[str, Any] | None = None,
    ) -> bool:
        raise NotImplementedError("Provider does not implement certification leases")

    def verify_certification_lease(
        self,
        run_id: str,
        *,
        owner_id: str,
        fencing_token: str,
        context: dict[str, Any] | None = None,
    ) -> bool:
        raise NotImplementedError("Provider does not implement certification leases")

    def renew_certification_lease(
        self,
        run_id: str,
        *,
        owner_id: str,
        fencing_token: str,
        timeout_seconds: float,
        context: dict[str, Any] | None = None,
    ) -> bool:
        """Extend a fenced certification lease before it expires."""
        raise NotImplementedError("Provider does not implement renewable certification leases")

    def release_certification_lease(
        self,
        run_id: str,
        *,
        owner_id: str,
        fencing_token: str,
        context: dict[str, Any] | None = None,
    ) -> bool:
        raise NotImplementedError("Provider does not implement certification leases")

    def is_certification_leased(
        self, run_id: str, *, context: dict[str, Any] | None = None
    ) -> bool:
        raise NotImplementedError("Provider does not implement certification leases")

    def commit_certification(
        self,
        run_id: str,
        manifest: dict[str, Any],
        *,
        owner_id: str,
        fencing_token: str,
        context: dict[str, Any] | None = None,
    ) -> bool:
        """Atomically publish a signed manifest and irreversibly seal a run.

        The provider must reject calls not protected by the supplied active
        certification lease.  This is deliberately an opt-in compatibility
        gate: a provider that has not implemented an atomic certification
        transaction must fail closed rather than emulate one with independent
        ``save_run_manifest`` and ``update_run_status`` calls.  Lease
        acquisition must fence trace and manifest mutation before Core reads
        evidence; the committed manifest must therefore bind the exact frozen
        trace bytes read under that lease.
        """
        raise NotImplementedError("Provider does not implement atomic certification commits")

    def health_check(self) -> None:
        """Verify backing run-store reachability without reading tenant data.

        Providers that enforce tenant scope on ``list_runs`` must override this
        with a scope-free connectivity probe (for example ``SELECT 1``).
        Raises an exception if the backing store is unreachable or unusable.
        """
        self.list_runs(limit=1)


RunStore = RunStorageProvider


# ==============================================================================
# 9. LeaderboardStore Contract
# ==============================================================================


class LeaderboardStore(ABC):
    """
    Abstraction for leaderboard statistical aggregation, model rankings, and benchmark comparisons.
    OSS Reference: LocalLeaderboardStore
    Control Plane / Enterprise: DistributedLeaderboardStore
    """

    @abstractmethod
    def get_leaderboard(self, filters: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Computes and returns aggregated leaderboard rows."""
        raise NotImplementedError

    @abstractmethod
    def record_run_summary(
        self, run_id_or_summary: str | dict[str, Any], summary: dict[str, Any] | None = None
    ) -> None:
        """Records or updates a run summary in the leaderboard index."""
        raise NotImplementedError


# ==============================================================================
# 10. MutationEngine Contract
# ==============================================================================


class MutationEngine(ABC):
    """
    Abstraction for adversarial scenario mutation and dynamic in-run perturbation engines.
    OSS Reference: eval_runner.mutations.mutator.MutationService
    """

    @abstractmethod
    def mutate_scenario(
        self,
        scenario_data: dict[str, Any],
        mutation_spec: str | dict[str, Any],
        seed: int | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Applies a mutation to a scenario definition, producing a mutated variant."""
        raise NotImplementedError

    @abstractmethod
    def apply_in_run(
        self,
        context: Any,
        mutation_spec: str | dict[str, Any] | Any,
        **kwargs: Any,
    ) -> Any:
        """Applies dynamic in-memory mutation to an active execution context."""
        raise NotImplementedError

    @abstractmethod
    def list_supported_mutators(self) -> list[dict[str, Any]]:
        """Returns catalog of registered mutators, coordinates, and supported tiers."""
        raise NotImplementedError

    @abstractmethod
    def list_mutation_catalog(self, org_id: str | None = None) -> list[MutationDescriptor]:
        """Returns catalog of typed MutationDescriptors filtered by tenant org_id."""
        raise NotImplementedError


# ==============================================================================
# 10. BoundedStateProvider Contract
# ==============================================================================


class BoundedStateProvider(ABC):
    """
    Evidence Boundedness Contract interface for stateful enterprise providers.
    Mandates query-driven, bounded access; strictly prohibits unbounded dumps.
    """

    @abstractmethod
    def query_bounded_reference(
        self,
        scope: str,
        selector: dict[str, Any] | str,
        max_items: int | None = None,
        max_bytes: int | None = None,
        **kwargs: Any,
    ) -> Any:
        """Evaluates a bounded selector/query and returns an EvidenceReference."""
        raise NotImplementedError

    @abstractmethod
    def commit_state_transition(
        self,
        scope: str,
        operation: str,
        delta: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        """Captures a bounded state transition/mutation as an EvidenceReference."""
        raise NotImplementedError

    def get_all_state(self) -> Any:
        """
        Unrestricted full-state materialization is strictly prohibited under
        the Evidence Boundedness Contract.
        """
        from agentv_runtime.contracts import EvidenceBoundednessViolationError

        raise EvidenceBoundednessViolationError(
            f"Unbounded state materialization prohibited on '{self.__class__.__name__}'. "
            "External enterprise state must be selectively addressed via query_bounded_reference "
            "or commit_state_transition."
        )


# ==============================================================================
# 13. ApprovalStore & ApprovalRequest Contract (HITL Queue & Ledger)
# ==============================================================================


class ApprovalStoreError(RuntimeError, OSError):
    """Base exception for approval store degradation and persistence failures."""


class ApprovalStorageDegradedError(ApprovalStoreError):
    """Raised when approval storage cannot be read or is corrupt (never return empty queue)."""


class MandatoryScopeMissingError(PermissionError):
    """Raised when durable pause creation is attempted without verified scope
    under mandatory scope policy.
    """


class ScopeMismatchError(PermissionError):
    """Raised when an operation is attempted across an isolation scope boundary."""


@dataclass(frozen=True)
class ApprovalEvent:
    """Immutable event emitted when an approval request is created, updated, or resolved."""

    event_type: str
    request: ApprovalRequest
    timestamp: float = field(default_factory=time.time)


class ApprovalRequest:
    """
    Durable record for Human-In-The-Loop approval requests in neutral runtime.
    Captures cryptographic bindings to the outbound action, session state, and tenant scope.
    """

    def __init__(
        self,
        approval_token: str,
        run_id: str,
        turn_index: int = 0,
        outbound_payload_hash: str = "",
        required_role: str | None = None,
        reviewer_credentials: dict[str, Any] | None = None,
        status: str = "PENDING",
        rule_id: str | None = None,
        checkpoint_id: str | None = None,
        action_payload: dict[str, Any] | None = None,
        prompt: str | None = None,
        created_at: datetime | str | float | None = None,
        decision: str | None = None,
        decision_reason: str | None = None,
        decided_by: str | None = None,
        decided_at: float | None = None,
        metadata: dict[str, Any] | None = None,
        scope: Mapping[str, str] | None = None,
        scope_digest: str = "",
        manifest_id: str | None = None,
        idempotency_key: str | None = None,
    ):
        self.approval_token = approval_token
        self.run_id = run_id
        self.turn_index = turn_index
        self.outbound_payload_hash = outbound_payload_hash
        self.required_role = required_role
        self.reviewer_credentials = dict(reviewer_credentials or {})
        self.status = status
        self.rule_id = rule_id
        self.checkpoint_id = checkpoint_id
        self.action_payload = dict(action_payload or {})
        self.prompt = prompt or f"Approval required for run '{run_id}' turn {turn_index}"

        # Normalize created_at to UTC datetime
        if isinstance(created_at, datetime):
            self.created_at = created_at if created_at.tzinfo else created_at.replace(tzinfo=UTC)
        elif isinstance(created_at, (int, float)):
            self.created_at = datetime.fromtimestamp(created_at, tz=UTC)
        elif isinstance(created_at, str) and created_at:
            try:
                dt = datetime.fromisoformat(created_at)
                self.created_at = dt if dt.tzinfo else dt.replace(tzinfo=UTC)
            except ValueError:
                self.created_at = datetime.now(UTC)
        else:
            self.created_at = datetime.now(UTC)

        self.decision = decision
        self.decision_reason = decision_reason
        self.decided_by = decided_by
        self.decided_at = decided_at
        self.metadata = dict(metadata or {})

        # Scope binding
        self.scope: dict[str, str] = {
            str(k): str(v) for k, v in (scope or {}).items() if v is not None
        }
        if scope_digest:
            self.scope_digest = str(scope_digest)
        elif self.scope:
            from agentv_runtime.scope import ScopeToken

            self.scope_digest = ScopeToken.from_tags(self.scope).digest
        else:
            self.scope_digest = ""

        self.manifest_id = manifest_id

        # Idempotency key
        if idempotency_key:
            self.idempotency_key = str(idempotency_key)
        else:
            import hashlib

            seed = f"{self.run_id}:{self.turn_index}:{self.approval_token}:{self.scope_digest}"
            self.idempotency_key = f"idem_{hashlib.sha3_256(seed.encode('utf-8')).hexdigest()[:24]}"

    @property
    def is_legacy_unscoped(self) -> bool:
        """Classify approvals without verified scope as UNSCOPED_LEGACY."""
        return not bool(self.scope_digest and self.scope)

    @property
    def scope_status(self) -> str:
        return "UNSCOPED_LEGACY" if self.is_legacy_unscoped else "SCOPED"

    def to_dict(self) -> dict[str, Any]:
        return {
            "approval_token": self.approval_token,
            "run_id": self.run_id,
            "turn_index": self.turn_index,
            "outbound_payload_hash": self.outbound_payload_hash,
            "required_role": self.required_role,
            "reviewer_credentials": self.reviewer_credentials,
            "status": self.status,
            "rule_id": self.rule_id,
            "checkpoint_id": self.checkpoint_id,
            "action_payload": self.action_payload,
            "prompt": self.prompt,
            "created_at": self.created_at.isoformat(),
            "created_at_ts": self.created_at.timestamp(),
            "decision": self.decision,
            "decision_reason": self.decision_reason,
            "decided_by": self.decided_by,
            "decided_at": self.decided_at,
            "metadata": self.metadata,
            "scope": self.scope,
            "scope_digest": self.scope_digest,
            "manifest_id": self.manifest_id,
            "idempotency_key": self.idempotency_key,
            "scope_status": self.scope_status,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ApprovalRequest:
        raw_created = data.get("created_at") or data.get("created_at_ts")
        return cls(
            approval_token=str(data.get("approval_token", "")),
            run_id=str(data.get("run_id", "")),
            turn_index=int(data.get("turn_index", 0)),
            outbound_payload_hash=str(data.get("outbound_payload_hash", "")),
            required_role=data.get("required_role"),
            reviewer_credentials=data.get("reviewer_credentials"),
            status=str(data.get("status", "PENDING")),
            rule_id=data.get("rule_id"),
            checkpoint_id=data.get("checkpoint_id"),
            action_payload=data.get("action_payload"),
            prompt=data.get("prompt"),
            created_at=raw_created,
            decision=data.get("decision"),
            decision_reason=data.get("decision_reason"),
            decided_by=data.get("decided_by"),
            decided_at=data.get("decided_at"),
            metadata=data.get("metadata"),
            scope=data.get("scope"),
            scope_digest=str(data.get("scope_digest", "")),
            manifest_id=data.get("manifest_id"),
            idempotency_key=data.get("idempotency_key"),
        )


@runtime_checkable
class ApprovalLedger(Protocol):
    """Authoritative Core approval ledger protocol with scope-filtered reads and streaming."""

    def get(self, approval_token: str) -> ApprovalRequest | None:
        """Retrieves an approval request by its unique approval token."""
        ...  # pragma: no cover

    def list_pending(self, scope: ScopeToken) -> Iterable[ApprovalRequest]:
        """Lists pending approval requests belonging to the verified scope."""
        ...  # pragma: no cover

    def stream_pending(self, scope: ScopeToken) -> Iterator[ApprovalEvent]:
        """Streams pending approval events belonging to the verified scope."""
        ...  # pragma: no cover


class ApprovalStore(ApprovalLedger, ABC):
    """
    Abstract storage interface for durable human-in-the-loop approval queues.
    Enables neutral, decoupling from external workflow orchestrators (Temporal/Step Functions).
    OSS Reference: FileApprovalStore (local JSON) / SQLiteApprovalStore
    Control Plane / Enterprise: PostgresApprovalStore / WebhookApprovalStore
    """

    @abstractmethod
    def create_request(self, request: ApprovalRequest) -> ApprovalRequest:
        """Persists a new pending approval request record atomically."""
        raise NotImplementedError

    @abstractmethod
    def get_request(
        self, approval_token: str, scope: ScopeToken | None = None
    ) -> ApprovalRequest | None:
        """Retrieves an approval request by its unique approval token, optionally scope-checked."""
        raise NotImplementedError

    def get(self, approval_token: str) -> ApprovalRequest | None:
        """Conforms to the ApprovalLedger protocol."""
        return self.get_request(approval_token)

    @abstractmethod
    def get_request_by_run_id(
        self, run_id: str, scope: ScopeToken | None = None
    ) -> ApprovalRequest | None:
        """Retrieves the latest approval request associated with a run ID."""
        raise NotImplementedError

    @abstractmethod
    def resolve_request(
        self,
        approval_token: str,
        decision: str,
        decided_by: str | None = None,
        decision_reason: str | None = None,
        scope: ScopeToken | None = None,
    ) -> ApprovalRequest:
        """Resolves an approval request (APPROVED / REJECTED) with optional scope authorization."""
        raise NotImplementedError

    @abstractmethod
    def list_pending(
        self, run_id: str | None = None, scope: ScopeToken | None = None
    ) -> list[ApprovalRequest]:
        """Lists active PENDING approval requests filtered by run_id and/or ScopeToken."""
        raise NotImplementedError

    def stream_pending(self, scope: ScopeToken) -> Iterator[ApprovalEvent]:
        """Yields pending approval events matching the scope."""
        for req in self.list_pending(scope=scope):
            yield ApprovalEvent(event_type="PENDING", request=req)

    @abstractmethod
    def delete_request(self, approval_token: str, scope: ScopeToken | None = None) -> bool:
        """Deletes an approval request record."""
        raise NotImplementedError


# ==============================================================================
# 14. ScopePolicy & ScopeToken Contract (Tenant & Boundary Isolation)
# ==============================================================================

from agentv_runtime.scope import ScopePolicy, ScopeToken  # noqa: E402

__all__ = [
    "ApprovalEvent",
    "ApprovalLedger",
    "ApprovalRequest",
    "ApprovalStorageDegradedError",
    "ApprovalStore",
    "ApprovalStoreError",
    "ArtifactStore",
    "AuthPrincipal",
    "AuthorizationBackend",
    "BoundedStateProvider",
    "CatalogStore",
    "CheckpointStore",
    "ConfigurationCommitReceipt",
    "ConfigurationRevisionStore",
    "ConfigurationRevisionTransaction",
    "ConfigurationStoreError",
    "ConfigurationStoreConflict",
    "ConfigurationStoreCorrupt",
    "ConfigurationStoreUnavailable",
    "ConfigurationStoreUncertain",
    "ExecutionBackend",
    "LeaderboardStore",
    "MandatoryScopeMissingError",
    "MutationEngine",
    "PolicyEvaluationResult",
    "PolicyEvaluator",
    "RunStorageProvider",
    "RunStore",
    "ScopeMismatchError",
    "ScopePolicy",
    "ScopeToken",
    "SigningBackend",
]
