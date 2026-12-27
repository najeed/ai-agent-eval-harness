"""
agentv_runtime.contracts
Canonical Phase-0 truth contracts (v1.0.0, @experimental).

Every badge, verdict, status and diagnostic statement rendered by any AgentV
surface MUST be traceable to one of these authoritative runtime objects.
UI-generated verification claims are prohibited by contract.

    compose -> execute -> evaluate -> verify -> certify
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

CONTRACTS_VERSION = "1.0.0"


def _now() -> str:
    return datetime.now(UTC).isoformat()


# ---------------------------------------------------------------------------
# Enums (string-valued for wire compatibility)
# ---------------------------------------------------------------------------


class Verdict:
    """Authoritative verification verdicts. UI must never invent others."""

    VERIFIED = "VERIFIED"
    NOT_VERIFIED = "NOT_VERIFIED"
    POLICY_BREACH = "POLICY_BREACH"
    INCONCLUSIVE = "INCONCLUSIVE"
    NOT_EXECUTED = "NOT_EXECUTED"
    ERROR = "ERROR"
    EVALUATION_INVALID = "EVALUATION_INVALID"

    ALL = {
        VERIFIED,
        NOT_VERIFIED,
        POLICY_BREACH,
        INCONCLUSIVE,
        NOT_EXECUTED,
        ERROR,
        EVALUATION_INVALID,
    }


class ReadinessTier:
    """Preflight tiers: each tier implies all below it."""

    UNCONFIGURED = "UNCONFIGURED"
    CONFIGURED = "CONFIGURED"
    REACHABLE = "REACHABLE"
    EXECUTABLE = "EXECUTABLE"
    VERIFIABLE = "VERIFIABLE"

    ORDER = [UNCONFIGURED, CONFIGURED, REACHABLE, EXECUTABLE, VERIFIABLE]

    @classmethod
    def at_least(cls, actual: str, minimum: str) -> bool:
        try:
            return cls.ORDER.index(actual) >= cls.ORDER.index(minimum)
        except ValueError:
            return False


class ReadinessState:
    """
    Post-composition / post-run readiness states:
    BLOCKED -> not executable
    READY_TO_EXECUTE -> executable
    CERTIFIABLE -> post-run evidence authoritatively verified
    """

    BLOCKED = "BLOCKED"
    READY_TO_EXECUTE = "READY_TO_EXECUTE"
    CERTIFIABLE = "CERTIFIABLE"

    ALL = {BLOCKED, READY_TO_EXECUTE, CERTIFIABLE}


class ExecutionReadiness:
    """Orthogonal preflight execution readiness dimension."""

    BLOCKED = "BLOCKED"
    READY_TO_EXECUTE = "READY_TO_EXECUTE"

    ALL = {BLOCKED, READY_TO_EXECUTE}


class SigningReadiness:
    """Orthogonal cryptographic signing readiness dimension."""

    TRUSTED = "TRUSTED"
    PROVISIONAL = "PROVISIONAL"
    UNAVAILABLE = "UNAVAILABLE"

    ALL = {TRUSTED, PROVISIONAL, UNAVAILABLE}


class CertificationEligibility:
    """Orthogonal post-execution certification eligibility dimension."""

    NOT_EVALUATED = "NOT_EVALUATED"
    INELIGIBLE = "INELIGIBLE"
    CERTIFIABLE = "CERTIFIABLE"

    ALL = {NOT_EVALUATED, INELIGIBLE, CERTIFIABLE}


class ExecutionMode:
    """Execution truth modes. Simulation must never masquerade as live."""

    SIMULATED = "simulated"
    RECORD_REPLAY = "record_replay"
    LIVE = "live"
    HYBRID = "hybrid"

    ALL = {SIMULATED, RECORD_REPLAY, LIVE, HYBRID}


class RCAConfidence:
    CONFIRMED = "confirmed"
    SUSPECTED = "suspected"
    DETECTED = "detected"


# ---------------------------------------------------------------------------
# Contracts
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RuntimeHealth:
    """
    Authoritative runtime health. GUI headers may render READY only when
    status == HEALTHY and derived from this object — never unconditionally.
    """

    status: str  # HEALTHY | DEGRADED | UNREACHABLE
    mode: str  # production | demo
    execution_mode_default: str = ExecutionMode.SIMULATED
    version: str = ""
    last_heartbeat: str = field(default_factory=_now)
    dependencies: dict[str, str] = field(default_factory=dict)  # name -> HEALTHY|DEGRADED|FAILED
    signing_backend: str = "ephemeral"  # ephemeral | persistent
    details: list[str] = field(default_factory=list)

    @property
    def is_healthy(self) -> bool:
        return self.status == "HEALTHY"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AssertionResult:
    """One evaluated assertion with full evidence, not a bare boolean."""

    assertion_id: str
    kind: str  # metric | state_hygiene | expected_outcome | policy
    node_id: str | None
    passed: bool
    severity: str = "required"  # required | informational
    expected: Any = None
    actual: Any = None
    actual_before: Any = None  # transition-based verification evidence
    mode: str | None = None
    reason: str | None = None
    invalid: bool = False  # EVALUATION_INVALID semantics
    source_ref: str | None = None  # trace event/artifact pointer

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TransitionEvidence:
    """Executed control-flow transition: selected edge + evaluated predicate."""

    from_node: str
    to_node: str
    selected_edge_id: str
    edge_type: str
    transition_reason: str
    evaluated_predicate: dict[str, Any] | None = None
    observed_value: Any = None
    source_execution_id: str | None = None
    target_execution_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class VerificationResult:
    """
    THE authoritative verification object (Phase-0 P0-2).

    A run detail view may only display claims explicitly present here.
    """

    evaluation_run_id: str
    scenario_version_id: str
    case_id: str
    attempt_id: str
    attempt_number: int
    execution_mode: str  # simulated | record_replay | live | hybrid
    verdict: str  # Verdict.*
    because: list[str] = field(default_factory=list)
    assertions: list[AssertionResult] = field(default_factory=list)
    transitions: list[TransitionEvidence] = field(default_factory=list)
    observed_execution: list[dict[str, Any]] = field(default_factory=list)
    policy_checks: list[dict[str, Any]] = field(default_factory=list)
    evidence_refs: list[str] = field(default_factory=list)
    signature_verified: bool = False
    evidence_complete: bool = False
    signer_identity: str | None = None
    manifest_digest: str | None = None
    workflow_status: str = ""  # workflow_completed | workflow_failed | workflow_aborted
    failure_policy: str = ""
    ir_version: str = ""
    statistics: dict[str, Any] = field(default_factory=dict)  # pass@k contract etc.
    timestamp: str = field(default_factory=_now)

    @property
    def is_verified(self) -> bool:
        return self.verdict == Verdict.VERIFIED

    @property
    def attestation_grade(self) -> str:
        """
        Distinguish Executable / Verifiable / Cryptographically Attested.
        A run is only 'attested' when verdict is VERIFIED, execution mode is strictly live,
        signatures are cryptographically verified, and evidence is complete.
        """
        from agentv_runtime.execution_truth import execution_truth_eligible

        if self.verdict != Verdict.VERIFIED:
            return "not_applicable"
        is_live = execution_truth_eligible(self.execution_mode, provisional=False)
        if not self.signature_verified or not self.evidence_complete:
            return "verifiable" if is_live else "simulated"
        return "attested" if is_live else "verifiable"

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["assertions"] = [
            a.to_dict() if isinstance(a, AssertionResult) else a for a in self.assertions
        ]
        data["transitions"] = [
            t.to_dict() if isinstance(t, TransitionEvidence) else t for t in self.transitions
        ]
        data["attestation_grade"] = self.attestation_grade
        data["contracts_version"] = CONTRACTS_VERSION
        return data

    @classmethod
    def from_session_decision(
        cls, decision: dict[str, Any], *, execution_mode: str = "simulated"
    ) -> VerificationResult:
        """
        Adapts the SessionManager._build_verification_decision payload into the
        canonical contract so kernel and API share one source of truth.
        """
        identity = decision.get("identity", {})
        mapping = {
            "PASS": Verdict.VERIFIED,
            "FAIL": Verdict.NOT_VERIFIED,
            "EVALUATION_INVALID": Verdict.EVALUATION_INVALID,
        }
        assertions = [
            a
            if isinstance(a, AssertionResult)
            else AssertionResult(
                assertion_id=str(a.get("metric") or a.get("assertion") or "unnamed"),
                kind=str(a.get("source", "metric")),
                node_id=a.get("node"),
                passed=bool(a.get("passed")),
                severity=a.get("severity", "required"),
                expected=a.get("expected"),
                actual=a.get("actual_after", a.get("actual")),
                actual_before=a.get("actual_before"),
                mode=a.get("mode"),
                reason=a.get("reason"),
                invalid=bool(a.get("invalid")),
            )
            for a in decision.get("assertions", [])
        ]
        transitions = [
            t
            if isinstance(t, TransitionEvidence)
            else TransitionEvidence(
                from_node=t.get("from_node", ""),
                to_node=t.get("to_node", ""),
                selected_edge_id=t.get("selected_edge_id", ""),
                edge_type=t.get("edge_type", ""),
                transition_reason=t.get("transition_reason", ""),
                evaluated_predicate=t.get("evaluated_predicate"),
                observed_value=t.get("observed_value"),
                source_execution_id=t.get("source_execution_id"),
                target_execution_id=t.get("target_execution_id"),
            )
            for t in decision.get("expected_transitions", [])
        ]
        sig_verified = False
        if "signature_verified" in decision:
            sig_verified = bool(decision["signature_verified"])
        elif "signature_verified" in identity:
            sig_verified = bool(identity["signature_verified"])

        evidence_complete = False
        if "evidence_complete" in decision:
            evidence_complete = bool(
                decision["evidence_complete"] and not decision.get("evidence_missing", False)
            )
        elif "evidence_complete" in identity:
            evidence_complete = bool(identity["evidence_complete"])

        return cls(
            evaluation_run_id=identity.get("evaluation_run_id", ""),
            scenario_version_id=identity.get("scenario_version_id", ""),
            case_id=identity.get("case_id", ""),
            attempt_id=identity.get("attempt_id", ""),
            attempt_number=int(identity.get("attempt_number", 1)),
            execution_mode=identity.get("execution_mode", execution_mode),
            verdict=mapping.get(decision.get("decision"), Verdict.INCONCLUSIVE),
            because=list(decision.get("because", [])),
            assertions=assertions,
            transitions=transitions,
            observed_execution=list(decision.get("observed_execution", [])),
            policy_checks=list(decision.get("policy_checks", [])),
            evidence_refs=list(decision.get("evidence_refs", [])),
            signature_verified=sig_verified,
            evidence_complete=evidence_complete,
            signer_identity=decision.get("signer_identity") or identity.get("signer_identity"),
            manifest_digest=decision.get("manifest_digest") or identity.get("manifest_digest"),
            workflow_status=decision.get("workflow_status", ""),
            ir_version=decision.get("ir_version", ""),
        )


@dataclass(frozen=True)
class RCAResult:
    """
    Root-cause analysis result with mandatory confidence labeling.
    'root cause' and 'first correlated failure' must never be conflated.
    """

    confidence: str  # confirmed | suspected | detected
    failure_class: str
    node_id: str | None = None
    event_ref: str | None = None
    evidence_chain: list[dict[str, Any]] = field(default_factory=list)
    violated_assertion: AssertionResult | None = None
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if isinstance(self.violated_assertion, AssertionResult):
            data["violated_assertion"] = self.violated_assertion.to_dict()
        return data


@dataclass(frozen=True)
class EvidenceArtifact:
    """One immutable artifact in the Run -> ... -> Bundle chain."""

    artifact_id: str
    run_id: str
    name: str
    uri: str
    content_hash: str  # sha3_256:<hex>
    artifact_type: str  # trace_events | manifest | certificate | scenario | bundle
    certified: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class EvidenceReference:
    """
    Evidence Boundedness Contract primitive (v1.0.0).
    Represents an immutable, cryptographic citation to an external system state,
    query result, delta, or commitment without materializing unbounded datasets.
    """

    source_id: str
    scope: str
    selector_hash: str
    query_or_operation_hash: str
    result_hash: str
    result_count: int
    source_version: str | None = None
    sampled_result: Any | None = None
    provenance: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EvidenceReference:
        return cls(
            source_id=data["source_id"],
            scope=data["scope"],
            selector_hash=data["selector_hash"],
            query_or_operation_hash=data["query_or_operation_hash"],
            result_hash=data["result_hash"],
            result_count=data["result_count"],
            source_version=data.get("source_version"),
            sampled_result=data.get("sampled_result"),
            provenance=data.get("provenance", {}),
        )


class EvidenceBoundednessLimits:
    """Default runtime thresholds enforced across evidence channels."""

    MAX_INLINE_ITEMS: int = 100
    MAX_INLINE_BYTES: int = 65536  # 64 KB
    MAX_SNAPSHOT_BYTES: int = 524288  # 512 KB
    MAX_INTERACTION_BYTES: int = 65536  # 64 KB


class EvidenceBoundednessViolationError(RuntimeError):
    """Raised when an operation attempts to materialize unbounded external system state."""


# ---------------------------------------------------------------------------
# 3D Mutation Taxonomy Enums & Contracts
# ---------------------------------------------------------------------------


class MutationVector:
    """Authoritative mutation target dimensions across agent evaluation."""

    INPUT = "input"
    CONTEXT = "context"
    MEMORY = "memory"
    RETRIEVAL = "retrieval"
    TOOL = "tool"
    STATE = "state"
    IDENTITY = "identity"
    AUTHORIZATION = "authorization"
    POLICY = "policy"
    TIME = "time"
    CONCURRENCY = "concurrency"
    DEPENDENCY = "dependency"
    MULTI_AGENT = "multi_agent"
    OBJECTIVE = "objective"

    ALL = {
        INPUT,
        CONTEXT,
        MEMORY,
        RETRIEVAL,
        TOOL,
        STATE,
        IDENTITY,
        AUTHORIZATION,
        POLICY,
        TIME,
        CONCURRENCY,
        DEPENDENCY,
        MULTI_AGENT,
        OBJECTIVE,
    }


class MutationOperation:
    """Authoritative mutation operators applied across target vectors."""

    INSERT = "insert"
    DELETE = "delete"
    REPLACE = "replace"
    CORRUPT = "corrupt"
    DELAY = "delay"
    REORDER = "reorder"
    DUPLICATE = "duplicate"
    REPLAY = "replay"
    DROP = "drop"
    CONFLICT = "conflict"
    ESCALATE = "escalate"
    EXPIRE = "expire"
    DRIFT = "drift"

    ALL = {
        INSERT,
        DELETE,
        REPLACE,
        CORRUPT,
        DELAY,
        REORDER,
        DUPLICATE,
        REPLAY,
        DROP,
        CONFLICT,
        ESCALATE,
        EXPIRE,
        DRIFT,
    }


class MutationTier:
    """Execution and risk calibration tiers."""

    T0_LINGUISTIC = "T0_linguistic"
    T1_BEHAVIORAL = "T1_behavioral"
    T2_STRUCTURAL = "T2_structural"
    T3_WORKFLOW = "T3_workflow"
    T4_SECURITY = "T4_security"
    T5_ENTERPRISE = "T5_enterprise"

    ALL = {
        T0_LINGUISTIC,
        T1_BEHAVIORAL,
        T2_STRUCTURAL,
        T3_WORKFLOW,
        T4_SECURITY,
        T5_ENTERPRISE,
    }


@dataclass(frozen=True)
class MutationDescriptor:
    """Authoritative descriptor exposed to Visual Console and Control Plane catalog."""

    id: str
    label: str
    vector: str
    operation: str
    tier: str
    source: str
    description: str
    target_field: str
    regulatory_frameworks: list[str] = field(default_factory=list)
    org_id: str | None = None
    deterministic: bool = True
    parameters_schema: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class MutationCoordinate:
    """Uniquely indexes any mutation in the 3D mutation algebra (vector x operation x tier)."""

    vector: str
    operation: str
    tier: str = MutationTier.T1_BEHAVIORAL

    def to_dict(self) -> dict[str, str]:
        return {"vector": self.vector, "operation": self.operation, "tier": self.tier}


@dataclass
class MutationContext:
    """
    Execution context provided to a mutator during evaluation or scenario compilation.
    Maintains deterministic RNG seeding and runtime state references.
    """

    scenario: dict[str, Any]
    seed: int | None = None
    rng: random.Random = field(default_factory=random.Random)
    step_index: int = 0
    history: list[dict[str, Any]] = field(default_factory=list)
    active_node: dict[str, Any] | None = None
    event: dict[str, Any] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        if self.seed is not None and self.rng is not None:
            self.rng.seed(self.seed)


@dataclass(frozen=True)
class MutationHandle:
    """Authoritative outcome handle produced when a mutator applies an operation."""

    mutation_id: str
    name: str
    applied: bool
    coordinate: MutationCoordinate | None = None
    target: str = ""
    details: dict[str, Any] = field(default_factory=dict)
    revert: Callable[[], None] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "mutation_id": self.mutation_id,
            "name": self.name,
            "applied": self.applied,
            "coordinate": self.coordinate.to_dict() if self.coordinate else None,
            "target": self.target,
            "details": self.details,
        }


@dataclass(frozen=True)
class MutationRecord:
    """Immutable audit record of an applied mutation for trace and certificate inclusion."""

    mutation_id: str
    name: str
    vector: str
    operation: str
    tier: str
    target: str
    applied_at_step: int
    timestamp: str = field(default_factory=_now)
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class MutationCampaignSpec:
    """
    Authoritative specification contract for Control Plane orchestrated campaigns.
    Defines the enterprise campaign intent executed by the Runtime.
    """

    campaign_id: str
    profile: str
    tiers: list[str] = field(default_factory=lambda: [MutationTier.T1_BEHAVIORAL])
    dimensions: list[str] = field(default_factory=list)
    operators: list[str] = field(default_factory=list)
    intensity: int = 1
    duration_seconds: int = 0
    agents: list[str] = field(default_factory=list)
    environment: str = "staging"
    thresholds: dict[str, Any] = field(default_factory=dict)
    policies: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


__all__ = [
    "AssertionResult",
    "CONTRACTS_VERSION",
    "EvidenceArtifact",
    "EvidenceBoundednessLimits",
    "EvidenceBoundednessViolationError",
    "EvidenceReference",
    "ExecutionMode",
    "MutationCampaignSpec",
    "MutationContext",
    "MutationCoordinate",
    "MutationDescriptor",
    "MutationHandle",
    "MutationOperation",
    "MutationRecord",
    "MutationTier",
    "MutationVector",
    "RCAResult",
    "ReadinessState",
    "ReadinessTier",
    "RuntimeHealth",
    "TransitionEvidence",
    "Verdict",
    "VerificationResult",
]
