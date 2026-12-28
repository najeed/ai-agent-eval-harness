"""
Industrial Mutation Testing Sentinel & Scorecard Generator.
Executes real AST-based code mutations against explicit critical Runtime
surfaces: verification, execution isolation, lifecycle, HITL durability,
trace persistence, outbound payloads, checkpoints, and canonical evidence.

Mutation strategy: SURGICAL LINE SUBSTITUTION.
Rather than using ast.unparse() (which rewrites the entire file, losing comments,
blank lines, and f-string formatting), this sentinel applies mutations by direct
targeted string replacement at the exact (lineno, col_offset) AST position.
This preserves all non-mutated lines byte-for-byte, preventing spurious test
failures from file-hash mismatches in TraceVerifier-based tests.

Calculates exact mutation score:
Mutation Score = Killed / (Killed + Survived)

Incompetent mutants (annotation-only BitOr with no runtime effect under
`from __future__ import annotations`) are excluded from the denominator.

Outputs complete metrics:
  - Killed / Survived / Timeout / Indeterminate / Skipped / Incompetent
  - Mutation Score (%)
  - Baseline vs Delta

Generates diligence artifact 'reports/mutation_scorecard.md' and fails CI unless every
competent mutant is deterministically killed.
"""

from __future__ import annotations

import ast
import base64
import bisect
import concurrent.futures
import difflib
import hashlib
import json
import os
import queue
import random
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).parent.parent.parent
# Local validation can keep all generated evidence in a dedicated temporary directory.
REPORT_DIR = Path(os.environ.get("AGENTV_MUTATION_OUTPUT_DIR", str(BASE_DIR / "reports")))
REPORT_PATH = REPORT_DIR / "mutation_scorecard.md"
BASELINE_CACHE_PATH = REPORT_DIR / "mutation_baseline_cache.json"
BASELINE_CACHE_VERSION = 2
KILLER_CACHE_PATH = REPORT_DIR / "mutation_killer_cache.json"
KILLER_CACHE_VERSION = 1
MUTANT_MATRIX_PATH = Path(
    os.environ.get(
        "AGENTV_MUTANT_MATRIX_PATH",
        str(BASE_DIR / "tests" / "acceptance" / "manifests" / "mutant_killer_matrix.json"),
    )
)
MUTANT_MATRIX_PROFILE = "agentv.mutation.mutant-to-test-matrix.v1"
MUTANT_MATRIX_VERSION = 1

# Strips heavy, slow third-party plugins that add 3-5s of startup latency per mutant
FAST_PYTEST_FLAGS = [
    "-q",
    "--no-header",
    "-p",
    "no:cacheprovider",
    "-p",
    "no:plugin_gateway",
    "-p",
    "no:cov",
    "-p",
    "no:benchmark",
    "-p",
    "no:logfire",
    "-p",
    "no:langsmith",
    "-p",
    "no:playwright",
    "-p",
    "no:Faker",
    "-p",
    "no:xdist",
    "-o",
    "addopts=",
]


# Per-module test corpora.
#
# Unit contracts provide focused failures; the credential-free positive acceptance
# chain independently checks cryptographic wire formats across producer/consumer seams.
EVIDENCE_CHAIN_POSITIVE = (
    "tests/acceptance/test_release_evidence_chain_matrix.py"
    "::test_release_evidence_chain_matrix[complete_chain]"
)
EVIDENCE_CHAIN_UNSEALED = (
    "tests/acceptance/test_release_evidence_chain_matrix.py"
    "::test_release_evidence_chain_matrix[unsealed_run]"
)


@dataclass(frozen=True)
class CriticalMutationTarget:
    """An explicit Runtime trust boundary and its authoritative fast corpus."""

    path: Path
    tests: tuple[str, ...]
    scopes: frozenset[str]
    required_operator_families: frozenset[str] = frozenset()
    eligible_operator_families: frozenset[str] = frozenset()
    excluded_mutations: frozenset[tuple[str, int, str, str]] = frozenset()
    scope_test_names: Mapping[str, tuple[str, ...]] | None = None
    exclusion_reasons: Mapping[tuple[str, int, str, str], str] | None = None


@dataclass
class ModuleTiming:
    """Measured per-module cost and acceleration evidence for one sentinel run."""

    baseline_seconds: float
    mutant_seconds: float = 0.0
    full_corpus_fallbacks: int = 0
    cache_hits: int = 0
    timeout_retries: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def record_cache_hit(self) -> None:
        with self._lock:
            self.cache_hits += 1

    def record_full_corpus_fallback(self) -> None:
        with self._lock:
            self.full_corpus_fallbacks += 1

    def record_timeout_retry(self) -> None:
        with self._lock:
            self.timeout_retries += 1


# Mutation testing is deliberately risk-driven. This is not a general code
# coverage list: each entry is an execution, evidence, or lifecycle boundary.
CRITICAL_MUTATION_TARGETS: tuple[CriticalMutationTarget, ...] = (
    CriticalMutationTarget(
        BASE_DIR / "eval_runner" / "verifier.py",
        (
            "tests/unit/core/test_verifier_coverage_booster.py",
            "tests/unit/core/test_consensus_verification_contract.py",
            "tests/unit/core/test_provisional_authority_verdict_contract.py",
            "tests/unit/core/test_provisional_package_verdict_contract.py",
            "tests/unit/core/test_execution_mode_binding_contract.py",
            "tests/unit/core/test_legacy_certificate_profile_contract.py",
            "tests/unit/core/test_provider_native_verifier.py",
            "tests/unit/core/test_verification_boundary_contracts.py",
            "tests/unit/core/test_signing_finalization_contract.py",
            "tests/unit/core/test_digest_signature_contract.py",
            "tests/unit/core/test_oracle_carrier_reference_contract.py",
            "tests/unit/core/test_signing_carrier_hash_contract.py",
            "tests/unit/core/test_certificate_projection_contract.py",
            "tests/unit/core/test_actual_artifact_hash_contract.py",
            "tests/unit/core/test_signing_retention_contract.py",
            "tests/unit/core/test_signing_outcome_contract.py",
            "tests/unit/core/test_signing_snapshot_contract.py",
            "tests/unit/core/test_signing_terminal_binding_contract.py",
            "tests/unit/core/test_diagnostic_manifest_binding_contract.py",
            "tests/unit/core/test_multi_attempt_evidence_contract.py",
            "tests/unit/core/test_terminal_finalization_summary_contract.py",
            "tests/unit/core/test_certification_service_and_trust_boundary.py",
            "tests/unit/core/test_hardened_audit_verification.py",
            "tests/unit/core/test_golden_verifier_matrix.py",
        ),
        frozenset(
            {
                "sign_trace_bytes",
                "verify_trace",
                "verify_trace_async",
                "verify_run",
                "verify_trace_bytes",
                "verify_certification_artifact",
                "verify_trace_certificate",
                "verify_package",
                "verify_package_artifacts",
                "verify_package_signature_only",
            }
        ),
        scope_test_names={
            "sign_trace_bytes": (
                "test_signer_binds_normalized_consensus_contract",
                "test_signing_requires_explicit_run_and_provider",
                "test_signing_recovers_finalization_from_trace_without_metadata_hint",
                "test_byte_signer_rejects_bytes_not_owned_by_the_scoped_provider",
                "test_byte_signer_hashes_the_exact_provider_bytes",
                "test_signing_retention_provider_capability",
                "test_signing_outcome_tracks_execution_and_oracles",
                "test_signing_preserves_explicit_snapshot_or_resolves_provider_fallback",
                "test_invalid_provider_snapshot_fallback_cannot_authorize",
                "test_detached_package_cannot_drop_issuer_provisional_restriction",
                "test_signing_rejects_root_that_omits_terminal_evidence",
                "test_explicit_oracle_carrier_reference_requires_recorded_source",
                "test_sign_trace_bytes_filtered_finalization_evidence_root_adopted",
                "test_sign_trace_bytes_filtered_run_end_finalization_evidence_root_adopted",
                "test_sign_trace_bytes_extracts_finalization_hash_from_run_end",
                "test_sign_trace_bytes_certificate_hash_binds_evidence_root_hash",
                "test_sign_trace_bytes_metadata_execution_manifest_hash_binds_to_package",
                "test_sign_trace_bytes_non_dict_event_raises_malformed",
                "test_sign_trace_bytes_binds_execution_mode_to_package_execution_identity",
                "test_sign_trace_bytes_scenario_hash_and_manifest_hash_edge_cases",
                "test_sign_trace_bytes_finalization_hash_from_top_level_and_cert_payload_execution_mode",
                "test_sign_trace_bytes_private_key_without_private_bytes_raises",
                "test_sign_trace_bytes_evidence_capture_metadata_precedence_and_guards",
                "test_certification_finalization_carrier_contract",
            ),
            "verify_trace_bytes": (
                "test_byte_verification_requires_explicit_run_and_provider",
                "test_verify_trace_bytes_none_run_id_or_run_store",
                "test_verify_trace_bytes_ledger_requires_provider_contract",
                "test_verify_trace_bytes_ledger_file_hash_exception",
                "test_verify_trace_bytes_package_and_manifest_present_returns_true",
                "test_verify_trace_bytes_mutant_branches",
            ),
            "verify_trace": (
                "test_trace_verification_rejects_malformed_inputs_before_provider_access",
                "test_verify_trace_requires_provider_owned_bytes",
            ),
            "verify_trace_async": ("test_verifier_signer_and_utilities_full_coverage",),
            "verify_run": (
                "test_live_signed_certificate_honors_explicit_provisional_designation",
                "test_verify_run_reads_only_the_supplied_provider",
                "test_verify_run_does_not_recover_missing_provider_artifacts_from_disk",
                "test_partial_provider_artifacts_are_not_reported_as_absent_or_verified",
                "test_verify_run_anomalies_and_exceptions",
                "test_verify_run_provisional_live_must_fail_authoritative",
                "test_verify_run_manifest_run_id_mismatch_fails",
                "test_verify_run_uncertified_and_verified_matrix_booster",
            ),
            "verify_trace_certificate": (
                "test_certificate_integrity_accepts_declared_scenario_hash_locations",
                "test_terminal_summary_preserves_pre_finalization_evidence",
                "test_verify_trace_certificate_filtered_evidence_graph_recovery",
                "test_verify_trace_certificate_matrix",
                "test_verify_trace_certificate_pqc_exception",
                "test_verify_trace_certificate_unsupported_algorithm_without_profile_rejected",
                "test_verify_trace_certificate_mutant_branches",
                "test_verify_trace_cert_missing_scenario_data_fails_verification",
            ),
            "verify_package_artifacts": (
                "test_legacy_manifest_projection_does_not_override_declared_binding",
                "test_verify_package_artifacts_manifest_types_and_errors",
                "test_verify_package_and_artifacts_cross_binding_matrix",
                "test_verifier_remaining_branches_matrix",
                "test_verify_package_artifacts_oracle_reconciliation_and_divergence",
                "test_verify_package_artifacts_required_oracle_non_pass_fail_and_verif_hash",
                "test_verify_package_artifacts_candidate_manifest_without_compliance_ignored",
                "test_verify_package_artifacts_multiple_candidates_without_hash_does_not_diverge",
                "test_verify_package_artifacts_coverage_booster",
                "test_live_signed_certificate_honors_explicit_provisional_designation",
            ),
            "verify_package": (
                "test_legacy_signed_package_profile_is_explicitly_non_authoritative",
                "test_legacy_manifest_projection_does_not_override_declared_binding",
                "test_terminal_summary_preserves_pre_finalization_evidence",
                "test_verify_package_manifest_and_scenario_branches",
                "test_verify_package_and_artifacts_cross_binding_matrix",
                "test_verification_authority_comprehensive_failure_branches",
                "test_verify_package_trace_parsing_failure_and_split_chain_and_attested_fail",
                "test_verify_package_certificate_hash_binds_evidence_root_hash",
                "test_verify_package_coverage_booster",
                "test_trace_seal_trust_envelope_tamper_detected",
            ),
            "verify_certification_artifact": (
                "test_detached_consensus_verification_rejects_contradictory_evidence",
                "test_legacy_signed_package_profile_is_explicitly_non_authoritative",
                "test_signed_execution_mode_claim_must_match_actual_manifest",
                "test_detached_package_cannot_drop_issuer_provisional_restriction",
                "test_certification_finalization_carrier_contract",
                "test_authoritative_package_verification_uses_bytes_without_caller_events",
                "test_verify_certification_artifact_terminal_sequence_and_carrier_missing",
                "test_verify_certification_artifact_missing_evaluator_finalization_reported",
                "test_verify_certification_artifact_invalid_evaluator_suppresses_missing_finalization",
                "test_verify_certification_artifact_run_end_carrier_alone_succeeds",
                "test_verify_certification_artifact_coverage_booster",
                "test_detached_verifier_rejects_signed_non_live_or_undeclared_execution",
                "test_detached_verifier_rejects_simulated_tool_provenance_in_live_run",
                "test_authoritative_negative_package_is_attested_and_never_certified",
            ),
            "verify_package_signature_only": (
                "test_verify_package_signature_only_complete_branches",
            ),
        },
        excluded_mutations=frozenset(
            {
                ("sign_trace_bytes", 652, "and", "or"),
                ("sign_trace_bytes", 652, "evidence_root_hash", "__mutation_missing_commitment__"),
                ("sign_trace_bytes", 675, "evidence_root_hash", "__mutation_missing_commitment__"),
                ("sign_trace_bytes", 678, "evidence_root_hash", "__mutation_missing_commitment__"),
                ("verify_trace_certificate", 1956, "and", "or"),
                ("verify_trace_certificate", 1964, "and", "or"),
                ("verify_package_artifacts", 2550, "and", "or"),
                ("verify_package", 3113, "and", "or"),
                ("sign_trace_bytes", 908, "or", "and"),
            }
        ),
        exclusion_reasons={
            ("sign_trace_bytes", 908, "or", "and"): (
                "Provably equivalent redundant guard: CoreTraceSigner.sign already "
                "validates that private_key is not None and has private_bytes for this identity "
                "before package signing begins. An invalid key aborts there; for any valid "
                "key reaching package signing both operands evaluate to False, so 'or' and 'and' "
                "produce identical behavior."
            ),
            ("sign_trace_bytes", 652, "evidence_root_hash", "__mutation_missing_commitment__"): (
                "Equivalent extra-filter trigger: a missing lookup only runs the pure "
                "fallback when the declared root already matches. The fallback adopts "
                "only that same declared root, leaving the actual root comparison intact."
            ),
            ("sign_trace_bytes", 675, "evidence_root_hash", "__mutation_missing_commitment__"): (
                "Equivalent extra-filter fallback assignment: pre-finalization events "
                "match graph computation; carrier exclusion leaves terminal comparison intact."
            ),
            ("sign_trace_bytes", 678, "evidence_root_hash", "__mutation_missing_commitment__"): (
                "Non-binding diagnostic lookup used only to format an already-raised "
                "EvidenceRootMismatchError. The root comparison, signed commitments, "
                "and successful verification paths are unchanged."
            ),
            ("sign_trace_bytes", 652, "and", "or"): (
                "Equivalent for supported JSON evidence: extra graph filtering changes the "
                "stored root only when the filtered root equals the declared root; an "
                "already-matching root is unchanged, and an absent hint cannot match a hash."
            ),
            ("verify_trace_certificate", 1956, "and", "or"): (
                "Equivalent for supported JSON evidence: filtering is an extra fallback; "
                "its result is adopted only if it matches the expected root already verified."
            ),
            ("verify_trace_certificate", 1964, "and", "or"): (
                "Equivalent for supported JSON evidence: the extra fallback only replaces "
                "the graph when its root equals the expected, already-matched root."
            ),
            ("verify_package_artifacts", 2550, "and", "or"): (
                "Equivalent for graph-builder outputs (dict or None): both branches yield "
                "the same nodes; an empty dict has no nodes and defaults to []."
            ),
            ("verify_package", 3113, "and", "or"): (
                "Equivalent redundant-parse guard: replacing and with or only recomputes the "
                "canonical evidence graph when roots already match (adopting the identical root), "
                "leaving EvidenceRootMismatch and package validity completely unchanged."
            ),
        },
    ),
    CriticalMutationTarget(
        BASE_DIR / "eval_runner" / "tool_sandbox.py",
        (
            "tests/unit/core/test_sandbox_policy_commit_contract.py",
            "tests/unit/core/test_tool_sandbox.py",
            "tests/unit/core/test_core_sandbox.py",
            "tests/unit/core/test_tool_sandbox_coverage_extra.py",
            "tests/unit/core/test_tool_sandbox_pipeline.py",
        ),
        frozenset({"execute", "_execute_core", "get_bounded_state", "_sanitize_path", "fork"}),
        scope_test_names={
            "fork": (
                "test_simulator_physical_checkpoint_rejection_and_branch_owned_resources",
                "test_branch_join_atomically_rejects_conflicts_and_preserves_disjoint_deltas",
                "test_branch_join_merges_stateful_simulator_deltas_without_sharing_instances",
            ),
            "execute": (
                "test_sandbox_execute_missing_branches",
                "test_tool_sandbox_execution_quiesce_and_policy_branches",
            ),
            "_execute_core": (
                "test_simulator_common_enforcement_precedes_side_effects",
                "test_simulator_quiescence_failure_invalidates_required_observation",
                "test_simulator_transition_rejection_and_database_preflight",
                "test_policy_denial_without_detailed_violations_still_blocks_the_write",
                "test_policy_input_commitment_supports_yaml_date_values",
                "test_commit_interceptor_decision_controls_the_observed_state",
                "test_malformed_intercepted_diff_is_rejected_before_any_state_write",
                "test_write_veto_does_not_prevent_a_read_only_tool",
                "test_sandbox_known_tool",
                "test_sandbox_unknown_tool",
                "test_sandbox_state_mutation",
                "test_sandbox_execute_missing_branches",
                "test_sandbox_state_changes_and_shared_state_edge_cases",
                "test_sandbox_shared_state_success",
                "test_tool_sandbox_execution_quiesce_and_policy_branches",
                "test_tool_sandbox_atomic_commit_pre_validates_shared_permissions",
            ),
            "get_bounded_state": ("test_sandbox_get_bounded_state_projection",),
            "_sanitize_path": ("test_sanitize_path",),
        },
    ),
    CriticalMutationTarget(
        BASE_DIR / "eval_runner" / "flight_recorder.py",
        (
            "tests/unit/core/test_recorder_provider_binding_contract.py",
            "tests/unit/core/test_flight_recorder_matrix.py",
            "tests/unit/core/test_flight_recorder_extra.py",
            "tests/unit/core/test_flight_recorder_engine.py",
            "tests/unit/test_flight_recorder_refresh.py",
        ),
        frozenset(
            {
                "bind_run_provider",
                "_provider_for_run",
                "is_certification_mode",
                "handle_event",
                "finalize_run",
                "freeze_run",
                "close_execution_writes",
            }
        ),
        scope_test_names={
            "is_certification_mode": ("test_handle_event_unowned_and_signing_failures",),
            "bind_run_provider": ("test_bind_and_release_run_provider_edge_cases",),
            "handle_event": (
                "test_handle_event_unowned_and_signing_failures",
                "test_handle_event_run_id_collisions_and_resumption_errors",
                "test_recorder_rejects_lifecycle_closed_by_provider",
                "test_handle_event_failure_marks_custom_bound_provider_not_default",
            ),
            "finalize_run": (
                "test_finalize_transitions_bound_provider",
                "test_finalizing_unknown_identity_never_publishes_a_trace_seal",
                "test_diagnostic_trace_closure_never_publishes_a_certificate_seal",
                "test_recorder_signer_configuration_cannot_publish_a_premature_seal",
                "test_finalize_run_edge_cases_and_seals",
            ),
            "_provider_for_run": (
                "test_recorder_requires_explicit_run_binding_despite_an_ambient_provider",
            ),
            "freeze_run": (
                "test_freezing_an_unassigned_identity_preserves_its_public_recorder_state",
                "test_freeze_run_and_utility_hooks",
            ),
            "close_execution_writes": (
                "test_close_execution_writes_does_not_change_provider_lifecycle",
                "test_freeze_run_and_utility_hooks",
            ),
        },
    ),
    CriticalMutationTarget(
        BASE_DIR / "eval_runner" / "run_lifecycle.py",
        (
            "tests/unit/core/test_placeholder_run_probe_contract.py",
            "tests/unit/core/test_hitl_durable_suspension_and_resume.py",
            "tests/unit/core/test_trace_integrity_and_lifecycle_gates.py",
            "tests/unit/core/test_hitl_suspension_to_certification_lifecycle.py",
            "tests/unit/core/test_lifecycle_provider_status_contract.py",
        ),
        frozenset(
            {
                "get_run_lifecycle_state",
                "transition_run_lifecycle",
                "can_write_trace",
                "assert_can_write_trace",
                "rollback_run_lifecycle_to_open",
            }
        ),
        scope_test_names={
            scope: (
                "test_run_lifecycle_edge_branches",
                "test_run_lifecycle_comprehensive_coverage",
            )
            for scope in (
                "get_run_lifecycle_state",
                "transition_run_lifecycle",
                "can_write_trace",
                "assert_can_write_trace",
                "rollback_run_lifecycle_to_open",
            )
        },
    ),
    CriticalMutationTarget(
        BASE_DIR / "eval_runner" / "session.py",
        (
            "tests/unit/core/test_hitl_checkpoint_handle_contract.py",
            "tests/unit/core/test_consensus_session_contract.py",
            "tests/unit/core/test_session_mutation_boundaries.py",
            "tests/unit/core/test_consensus_semantics.py",
            "tests/unit/core/test_consensus_contract.py",
            "tests/unit/core/test_core_session.py",
            "tests/unit/core/test_hitl_resumption_timing_contract.py",
            "tests/unit/core/test_hitl_durable_suspension_and_resume.py",
        ),
        frozenset(
            {
                "execute_tasks",
                "_evaluate_consensus",
                "_build_verification_decision",
                "save_checkpoint",
                "restore_from_checkpoint",
                "_verify_state_parity",
                "_raise_if_pending_durable_approval",
                "_handle_hitl",
            }
        ),
        scope_test_names={
            "execute_tasks": (
                "test_global_metric_diagnostics_preserve_specific_failures",
                "test_global_judge_uses_the_final_leaf_history_after_compaction",
                "test_session_consensus_is_typed_persisted_and_gated",
                "test_session_execute_tasks_success",
            ),
            "_evaluate_consensus": (
                "test_consensus_panel_cannot_forward_unknown_or_null_judge_controls",
                "test_majority_pass",
                "test_majority_fail",
                "test_quorum_fail_is_loud_not_fallback",
                "test_ija_inconclusive_overrides_pass",
                "test_absolute_unanimity_buckets",
                "test_session_evaluate_consensus_comprehensive",
            ),
            "_build_verification_decision": (
                "test_verification_decision_root_binds_consensus_observations",
                "test_session_build_verification_decision_branches",
                "test_session_consensus_is_typed_persisted_and_gated",
            ),
            "_handle_hitl": (
                "test_durable_approval_suspends_with_optional_checkpoint_handle",
                "test_handle_hitl_token_and_ambient_decision_do_not_authorize_resume",
                "test_handle_hitl_ci_mode_and_env_suspension_guards",
                "test_handle_hitl_non_durable_test_mode_and_tty_guards",
                "test_handle_hitl_tty_interactive_and_env_guards",
                "test_handle_hitl_correlation_id_inheritance",
                "test_hitl_resumption_wait_uses_decision_time_only_when_available_and_ordered",
                "test_session_hitl_resumption_and_gate_branches",
            ),
            "restore_from_checkpoint": ("test_save_and_restore_from_checkpoint_contract",),
            "save_checkpoint": ("test_save_and_restore_from_checkpoint_contract",),
            "_verify_state_parity": ("test_verify_state_parity_delegation",),
            "_raise_if_pending_durable_approval": (
                "test_raise_if_pending_durable_approval_empty_checkpoint_id",
                "test_pending_durable_approval_suspends_before_state_parity",
            ),
        },
    ),
    CriticalMutationTarget(
        BASE_DIR / "eval_runner" / "engine.py",
        (
            "tests/unit/core/test_agent_wire_payload_contract.py",
            "tests/unit/core/test_core_engine.py",
            "tests/unit/adapters/test_engine_adapters.py",
        ),
        frozenset({"render_outbound_payload", "call_agent"}),
        scope_test_names={
            "render_outbound_payload": (
                "test_empty_payload_template_still_transmits_the_requested_task",
                "test_python_adapter_input_date_has_a_reproducible_wire_commitment",
                "test_openapi_legacy_non_object_input_preserves_the_requested_task",
                "test_render_outbound_payload_interpolation_and_hash_binding",
                "test_render_outbound_payload_non_dict_template",
                "test_render_outbound_payload_openapi_non_dict_input",
                "test_render_outbound_payload_non_json_serializable_fallback",
            ),
            "call_agent": (
                "test_agent_adapter_registry_dispatch_metadata_edge_cases",
                "test_call_agent_metadata_none_initialization",
                "test_call_agent_without_active_span_success_and_failure",
                "test_call_agent_preserves_existing_metadata",
            ),
        },
    ),
    CriticalMutationTarget(
        BASE_DIR / "eval_runner" / "reference" / "sqlite_checkpoint.py",
        ("tests/unit/core/test_hitl_durable_suspension_and_resume.py",),
        frozenset({"save", "load"}),
        frozenset({"serialization"}),
        frozenset({"serialization", "guard", "comparison", "boolean"}),
        scope_test_names={
            "save": (
                "test_sqlite_checkpoint_store_preserves_opaque_state_and_metadata",
                "test_sqlite_checkpoint_store_serializes_non_json_runtime_state",
            ),
            "load": (
                "test_sqlite_checkpoint_store_load_normalizes_durable_uri",
                "test_sqlite_checkpoint_store_load_normalizes_numeric_checkpoint_identifier",
            ),
        },
    ),
    CriticalMutationTarget(
        BASE_DIR / "agentv_runtime" / "package.py",
        ("tests/unit/core/test_verification_envelope.py",),
        frozenset(
            {
                "compute_content_hash",
                "canonical_payload_dict",
                "compute_package_hash",
                "sign",
                "verify_signature",
            }
        ),
        scope_test_names={
            "compute_content_hash": ("test_package_canonical_payload_and_hash",),
            "canonical_payload_dict": ("test_package_canonical_payload_and_hash",),
            "compute_package_hash": ("test_package_canonical_payload_and_hash",),
            "sign": (
                "test_package_signing_and_detached_verification",
                "test_signer_declared_key_id_is_bound_into_the_signed_package",
            ),
            "verify_signature": (
                "test_package_signing_and_detached_verification",
                "test_package_verify_signature_without_signature_returns_false",
            ),
        },
    ),
    CriticalMutationTarget(
        BASE_DIR / "agentv_runtime" / "canonical.py",
        ("tests/unit/core/test_rfc8785_canonicalization.py",),
        frozenset(
            {
                "_serialize_number",
                "canonical_json_dumps",
                "canonical_json_encode",
                "compute_reference_hash",
            }
        ),
        scope_test_names={
            "_serialize_number": (
                "test_rfc8785_number_serialization",
                "test_rfc8785_non_finite_numbers_fail",
                "test_rfc8785_ieee754_safe_integer_boundaries",
            ),
            "canonical_json_dumps": (
                "test_rfc8785_structures",
                "test_rfc8785_official_spec_vectors",
            ),
            "canonical_json_encode": (
                "test_rfc8785_utf16_code_unit_property_ordering",
                "test_rfc8785_structures",
            ),
            "compute_reference_hash": ("test_rfc8785_compute_reference_hash",),
        },
    ),
    CriticalMutationTarget(
        BASE_DIR / "agentv_runtime" / "manifest.py",
        (
            "tests/unit/test_execution_manifest.py",
            "tests/unit/core/test_resumption_manifest_integrity.py",
        ),
        frozenset(
            {
                "_to_json_compatible",
                "_canonical_json_bytes",
                "compute_scenario_hash",
                "compute_preflight_fingerprint",
                "compute_content_hash",
                "compute_manifest_hash",
                "from_dict",
                "build",
            }
        ),
        frozenset({"commitment"}),
        scope_test_names={
            "compute_scenario_hash": ("test_compute_scenario_hash_deterministic",),
            "compute_preflight_fingerprint": (
                "test_compute_preflight_fingerprint_with_max_turns_precedence",
            ),
            "compute_content_hash": ("test_manifest_builder_and_immutability",),
            "compute_manifest_hash": ("test_manifest_builder_and_immutability",),
            "from_dict": ("test_execution_manifest_rejects_unknown_physical_fields",),
            "build": (
                "test_manifest_builder_and_immutability",
                "test_manifest_builder_execution_mode_resolution_hierarchy",
            ),
            "_to_json_compatible": ("test_manifest_builder_and_immutability",),
            "_canonical_json_bytes": ("test_manifest_builder_and_immutability",),
        },
    ),
    CriticalMutationTarget(
        BASE_DIR / "agentv_runtime" / "evidence_graph.py",
        ("tests/unit/core/test_evidence_graph.py",),
        frozenset(
            {
                "_strict_result_value",
                "index_events_by_seq",
                "link_assertion",
                "build_evidence_graph",
                "build_evidence_graph_from_events",
                "compute_evidence_graph_root",
            }
        ),
        frozenset({"commitment"}),
        frozenset({"commitment", "guard", "comparison", "boolean"}),
        scope_test_names={
            "_strict_result_value": ("test_strict_result_value_rejects_invalid_types",),
            "index_events_by_seq": ("test_index_events_by_seq_duplicate_raises",),
            "link_assertion": (
                "test_graph_links_assertion_via_carrier_seq",
                "test_unresolved_assertions_never_invent_provenance",
                "test_incomplete_evidence_references_and_artifacts_remain_unresolved",
                "test_link_assertion_preserves_direct_and_fallback_provenance_semantics",
                "test_artifact_reference_wins_when_declared",
                "test_link_assertion_all_outcome_states",
            ),
            "build_evidence_graph": (
                "test_build_evidence_graph_sequential_executions_and_missing_required",
                "test_evidence_completeness_ignores_informational_and_rejects_invalid_results",
                "test_empty_evidence_graph_has_complete_vacuous_provenance",
                "test_required_direct_trace_result_is_complete",
                "test_artifact_evidence_counts_as_complete_provenance",
            ),
            "build_evidence_graph_from_events": (
                "test_build_evidence_graph_from_events_with_tuples_and_carrier_upgrade",
                "test_build_evidence_graph_from_events_dict_stream_and_execution_graph_node_metrics",
                "test_build_evidence_graph_ignores_unknown_events_and_keeps_first_unsequenced_assertion",
            ),
            "compute_evidence_graph_root": (
                "test_evidence_root_commitment_semantics",
                "test_compute_evidence_graph_root_mapping_and_dicts",
            ),
        },
    ),
    CriticalMutationTarget(
        BASE_DIR / "agentv_runtime" / "finalization.py",
        (
            "tests/unit/core/test_signed_finalization_object_contract.py",
            "tests/unit/core/test_finalization_record.py",
            "tests/unit/core/test_finalization_alias_contract.py",
        ),
        frozenset(
            {
                "parse_untrusted",
                "verify_authoritative",
                "from_dict",
                "canonical_payload_bytes",
                "compute_finalization_hash",
                "sign",
                "verify_signature",
            }
        ),
        frozenset({"commitment"}),
        scope_test_names={
            "parse_untrusted": (
                "test_finalization_record_valid_from_dict",
                "test_finalization_record_mandatory_str_fields_validation",
                "test_finalization_record_manifest_hash_validation",
                "test_finalization_record_required_oracles_validation",
                "test_finalization_record_terminal_seq_validation",
                "test_finalization_record_outcome_validation",
                "test_finalization_record_score_validation",
                "test_finalization_record_finalization_hash_validation",
                "test_finalization_record_hash_mismatch_raises",
                "test_finalization_record_signature_validation",
                "test_finalization_record_from_dict_non_authoritative",
                "test_finalization_aliases_preserve_authoritative_binding",
                "test_unknown_field_is_rejected_for_either_signature_alias",
                "test_conflicting_signature_aliases_are_ambiguous",
                "test_conflicting_manifest_aliases_are_ambiguous",
                "test_agreeing_manifest_aliases_are_accepted",
                "test_diagnostic_decode_preserves_hash_and_signature_for_explicit_anchored_verification",
                "test_signing_returns_complete_object_with_recomputed_hash",
            ),
            "verify_authoritative": ("test_finalization_record_valid_from_dict",),
            "from_dict": (
                "test_finalization_record_valid_from_dict",
                "test_finalization_record_from_dict_non_authoritative",
            ),
            "canonical_payload_bytes": ("test_finalization_record_valid_from_dict",),
            "compute_finalization_hash": (
                "test_finalization_record_finalization_hash_validation",
                "test_finalization_record_hash_mismatch_raises",
            ),
            "sign": (
                "test_finalization_record_signing_with_identity_service",
                "test_signing_returns_complete_object_with_recomputed_hash",
            ),
            "verify_signature": ("test_finalization_record_verify_signature_formats_and_errors",),
        },
    ),
    CriticalMutationTarget(
        BASE_DIR / "eval_runner" / "reference" / "approval_store.py",
        (
            "tests/unit/core/test_approval_store.py",
            "tests/unit/core/test_scope_bound_approval_persistence.py",
            "tests/unit/core/test_approval_events_and_hooks.py",
            "tests/unit/core/test_runtime_mutation_plugin.py",
        ),
        frozenset(
            {
                "create_request",
                "get_request",
                "get_request_by_run_id",
                "resolve_request",
                "_transition_request",
                "revoke_request",
                "consume_request",
                "expire_request",
                "_update_authorization",
                "list_pending",
                "delete_request",
            }
        ),
        frozenset({"approval_gate"}),
        frozenset({"approval_gate", "boolean", "comparison", "guard"}),
        scope_test_names={
            "create_request": ("test_lifecycle",),
            "get_request": (
                "test_lifecycle",
                "test_fallback_scan_when_token_file_missing_and_corruptions",
                "test_get_request_skips_orphan_token_files_during_fallback",
                "test_expiry_guard_is_shared_by_decision_and_action_consumption",
                "test_sqlite_approval_store_degraded_and_stream_branches",
            ),
            "get_request_by_run_id": (
                "test_lifecycle",
                "test_file_approval_store_extra_branches",
                "test_sqlite_approval_store_degraded_and_stream_branches",
            ),
            "resolve_request": (
                "test_resolve_errors",
                "test_rejected_request_uses_rejected_default_audit_reason",
                "test_approved_request_uses_approved_default_audit_reason",
                "test_hitl_resume_already_resolved",
                "test_cross_scope_isolation_read_and_resolve",
                "test_system_scope_can_resolve_legacy_unscoped_request",
                "test_file_approval_store_extra_branches",
                "test_sqlite_approval_store_degraded_and_stream_branches",
                "test_expiry_guard_is_shared_by_decision_and_action_consumption",
            ),
            "_transition_request": (
                "test_expiry_and_decision_serialize_across_provider_instances",
                "test_real_approval_faults_persist_transitions_and_bound_receipts",
                "test_revoked_approval_cannot_resume_execution",
                "test_approval_decision_race_serializes_independent_provider_instances",
                "test_resolve_errors",
                "test_rejected_request_uses_rejected_default_audit_reason",
                "test_approved_request_uses_approved_default_audit_reason",
                "test_cross_scope_isolation_read_and_resolve",
                "test_system_scope_can_resolve_legacy_unscoped_request",
            ),
            "revoke_request": (
                "test_real_approval_faults_persist_transitions_and_bound_receipts",
                "test_revoked_approval_cannot_resume_execution",
            ),
            "consume_request": (
                "test_real_approval_faults_persist_transitions_and_bound_receipts",
                "test_atomic_approval_consumption_across_provider_instances",
            ),
            "expire_request": ("test_durable_expiry_preserves_bindings_and_cannot_be_republished",),
            "_update_authorization": (
                "test_durable_expiry_preserves_bindings_and_cannot_be_republished",
                "test_durable_expiry_rejects_invalid_authorization_without_writes",
                "test_expiry_and_decision_serialize_across_provider_instances",
                "test_atomic_approval_consumption_across_provider_instances",
            ),
            "list_pending": (
                "test_lifecycle",
                "test_file_approval_store_extra_branches",
                "test_sqlite_approval_store_degraded_and_stream_branches",
            ),
            "delete_request": (
                "test_delete_request_reports_and_removes_both_durable_records",
                "test_delete_request_reports_token_deletion_when_run_record_is_missing",
                "test_delete_request_unlink_exceptions",
                "test_sqlite_approval_store_degraded_and_stream_branches",
            ),
        },
    ),
)

# The new signing protocol is an independent trust boundary, exercised without KMS.
CRITICAL_MUTATION_TARGETS += (
    CriticalMutationTarget(
        BASE_DIR / "agentv_runtime" / "signatures.py",
        (
            "tests/unit/core/test_digest_signature_contract.py",
            "tests/unit/core/test_signing_acceptance_matrix.py",
            "tests/unit/core/test_signing_input_policy_contract.py",
        ),
        frozenset(
            {
                "certificate_payload_bytes",
                "unsigned_envelope",
                "verify_artifact_signature",
                "resolve_policy",
                "validate_signing_response",
                "authorize",
                "sign_payload",
            }
        ),
        scope_test_names={
            "certificate_payload_bytes": (
                "test_exact_certificate_projection_excludes_only_frozen_fields",
            ),
            "unsigned_envelope": (
                "test_every_envelope_binding_is_enforced_even_with_a_genuine_signature",
                "test_envelope_fields_match_unsigned_envelope",
                "test_unsigned_envelope_requires_bytes_and_identity",
            ),
            "verify_artifact_signature": (
                "test_malformed_or_ambiguous_responses_do_not_downgrade",
                "test_external_trust_policy_restricts_valid_signatures",
                "test_raw_legacy_hex_signature_is_rejected",
                "test_envelope_shape_is_strict_for_json_inputs",
                "test_nonzero_base64_padding_bits_are_rejected_even_for_valid_signature_bytes",
            ),
            "authorize": (
                "test_external_trust_policy_restricts_valid_signatures",
                "test_every_envelope_binding_is_enforced_even_with_a_genuine_signature",
            ),
            "sign_payload": (
                "test_large_payload_is_an_envelope_signature_with_independent_offline_verification",
                "test_bad_structured_response_cannot_publish_or_seal",
                "test_remote_outage_and_wrong_key_fail_without_local_fallback",
                "test_raw_backend_hex_whitespace_is_not_silently_normalized",
                "test_invalid_or_oversized_signer_identity_never_reaches_remote",
            ),
            "validate_signing_response": (
                "test_validate_signing_response_structured_envelope",
                "test_raw_signing_response_cannot_use_permissive_hex_whitespace",
                "test_validate_signing_response_valid_raw_hex",
            ),
            "resolve_policy": (
                "test_external_resolver_cannot_change_the_expected_identity",
                "test_external_resolver_policy_must_match_the_selected_public_anchor",
                "test_resolve_policy_with_none_public_key",
            ),
        },
        excluded_mutations=frozenset({("verify_artifact_signature", 254, "or", "and")}),
        exclusion_reasons={
            ("verify_artifact_signature", 254, "or", "and"): (
                "Equivalent for JSON envelope values: the subsequent exact field-type and "
                "canonical-byte equality checks still reject missing/extra fields. Non-object "
                "JSON values fail those checks or the fail-closed exception boundary; no "
                "additional envelope can verify. JSON shape regressions cover these cases."
            ),
        },
    ),
)

# Select only the relevant guard contracts in each fresh target control.
FAULT_GUARD_CORPORA: dict[str, tuple[str, ...]] = {
    "tool_faults.py": (
        "tests/unit/core/test_ci_mutation_boundary_contracts.py::test_prepared_tool_ticket_requires_each_ownership_binding",
    ),
    "approval_faults.py": (
        "tests/unit/core/test_ci_mutation_boundary_contracts.py::test_expired_approval_must_be_durably_observed_under_the_same_run",
        "tests/unit/core/test_ci_mutation_boundary_contracts.py::test_replay_requires_a_nonempty_string_authorization_identity",
        "tests/unit/core/test_ci_mutation_boundary_contracts.py::test_replay_consumption_requires_each_independent_binding",
    ),
    "approval_validation.py": (
        "tests/unit/core/test_fault_delivery_guard_contracts.py::test_payload_hash_requires_two_string_values",
        "tests/unit/core/test_fault_delivery_guard_contracts.py::test_payload_hash_string_comparison_controls",
    ),
    "mutation_evidence.py": (
        "tests/unit/core/test_proxy_fault_evidence.py::test_fault_receipt_failures_accepts_verified_proxy_observations",
    ),
    "mutation_rules.py": (
        "tests/unit/core/test_ci_mutation_boundary_contracts.py::test_partial_commit_requires_exact_keys_and_strict_boolean_existence",
        "tests/unit/core/test_fault_delivery_guard_contracts.py::test_response_chain_rejects_non_string_or_empty_hash_even_when_consumer_matches",
        "tests/unit/core/test_fault_delivery_guard_contracts.py::test_response_chain_accepts_bound_string_and_rejects_changed_consumer",
        "tests/unit/core/test_fault_delivery_guard_contracts.py::test_response_transformation_requires_complete_bound_provenance",
        "tests/unit/core/test_fault_delivery_guard_contracts.py::test_valid_rollback_receipt_rejects_one_unrelated_malformed_observation",
    ),
    "mutation_registry.py": (
        "tests/unit/core/test_fault_delivery_guard_contracts.py::test_deadline_stimulus_does_not_erase_independent_fault_requirements",
    ),
    "tool_contracts.py": (
        "tests/unit/core/test_fault_delivery_guard_contracts.py::test_unrelated_schema_violation_is_not_injected_contract_delivery",
    ),
    "security_evidence.py": (
        "tests/unit/core/test_fault_delivery_guard_contracts.py::test_security_denial_evidence_records_rejected_not_approved_for_every_oracle",
    ),
}

# Extracted boundaries retain sentinel coverage rather than disappearing when
# guards move out of the sandbox or approval provider modules.
CRITICAL_MUTATION_TARGETS += tuple(
    CriticalMutationTarget(
        (
            BASE_DIR / "eval_runner" / filename
            if filename == "approval_validation.py"
            else BASE_DIR / "eval_runner" / "mutations" / filename
        ),
        (
            (
                "tests/unit/core/test_approval_store.py::test_approval_consumption_validates_every_authorization_binding",
                "tests/unit/core/test_approval_store.py::test_expiry_guard_is_shared_by_decision_and_action_consumption",
                "tests/unit/core/test_approval_store.py::test_approval_expiry_rejects_exact_deadline",
                "tests/unit/core/test_approval_store.py::test_durable_expiry_preserves_bindings_and_cannot_be_republished",
                "tests/unit/core/test_approval_store.py::test_durable_expiry_rejects_invalid_authorization_without_writes",
                "tests/unit/core/test_runtime_mutation_plugin.py::test_atomic_approval_consumption_across_provider_instances",
                *FAULT_GUARD_CORPORA[filename],
            )
            if filename == "approval_validation.py"
            else (
                "tests/unit/core/test_runtime_mutation_plugin.py",
                *(
                    ("tests/unit/core/test_approval_store.py",)
                    if filename == "approval_faults.py"
                    else ()
                ),
                *FAULT_GUARD_CORPORA.get(filename, ()),
            )
        ),
        frozenset(scopes),
        scope_test_names=scope_tests,
    )
    for filename, scopes, scope_tests in (
        (
            "approval_validation.py",
            ("validate_expiry", "consume_approval", "expire_approval", "payload_hash_matches"),
            {
                "expire_approval": (
                    "test_durable_expiry_preserves_bindings_and_cannot_be_republished",
                    "test_durable_expiry_rejects_invalid_authorization_without_writes",
                ),
                "payload_hash_matches": (
                    "test_payload_hash_requires_two_string_values",
                    "test_payload_hash_string_comparison_controls",
                    "test_approval_consumption_validates_every_authorization_binding",
                ),
                "validate_expiry": (
                    "test_approval_expiry_rejects_exact_deadline",
                    "test_expiry_guard_is_shared_by_decision_and_action_consumption",
                ),
                "consume_approval": (
                    "test_approval_consumption_validates_every_authorization_binding",
                    "test_atomic_approval_consumption_across_provider_instances",
                ),
            },
        ),
        (
            "commit_faults.py",
            ("commit", "prepare_partial", "complete_partial", "stale_commit"),
            {
                "commit": ("test_commit_boundary_shared_access_and_atomic_rollback",),
                "prepare_partial": (
                    "test_partial_commit_delivery_requires_committed_and_omitted_writes",
                    "test_state_partial_commit_interception",
                ),
                "complete_partial": (
                    "test_partial_commit_observation_rejects_wrong_or_fully_committed_values",
                    "test_partial_commit_mutates_actual_sandbox_state",
                ),
                "stale_commit": (
                    "test_stale_commit_uses_actual_revision_conflict",
                    "test_state_stale_commit_interception",
                ),
            },
        ),
        (
            "tool_faults.py",
            ("execute", "prepare_arguments", "prepare_corruption", "acknowledge"),
            {
                "prepare_arguments": (
                    "test_tool_contract_requires_observed_schema_rejection_and_consumer_receipt",
                    "test_preexisting_contract_violation_cannot_be_reported_as_injected",
                ),
                "execute": (
                    "test_prepared_tool_ticket_requires_each_ownership_binding",
                    "test_tool_fault_executor_rejects_independent_jitter_with_timeout",
                    "test_tool_execute_deadline_validation_and_premature_cancellation",
                    "test_tool_execute_latency_unjittered_when_timeout_set",
                    "test_tool_timeout_boundary_interception",
                    "test_composed_execution_faults_have_independent_receipts",
                    "test_operation_timeout_error_is_not_runtime_deadline_delivery",
                ),
                "prepare_corruption": (
                    "test_prepare_corruption_mismatched_node_raises",
                    "test_tool_response_corruption_is_applied_after_execution",
                ),
                "acknowledge": (
                    "test_faults_reach_real_session_consumer_with_bound_proofs",
                    "test_tool_contract_violation_interception",
                ),
            },
        ),
        (
            "runtime_faults.py",
            (
                "_identity",
                "_observe",
                "_receipt",
                "cancel_at_tool_boundary",
                "prepare_cancelled_commit",
                "observe_cancelled_commit",
                "approval_fault",
                "_execute_approval_fault",
            ),
            {
                "_identity": (
                    "test_runtime_fault_identity_empty_run_id_raises",
                    "test_composed_execution_faults_have_independent_receipts",
                ),
                "_observe": ("test_composed_execution_faults_have_independent_receipts",),
                "_receipt": (
                    "test_runtime_fault_receipt_invalid_delivery_raises",
                    "test_composed_execution_faults_have_independent_receipts",
                ),
                "cancel_at_tool_boundary": ("test_tool_cancel_race_interception",),
                "prepare_cancelled_commit": (
                    "test_boundary_mutations_compile_requests_without_fabricating_results",
                ),
                "observe_cancelled_commit": (
                    "test_cancelled_commit_requires_every_canonical_write",
                    "test_runtime_fault_observe_cancelled_commit_diff_mismatch_raises",
                    "test_boundary_mutations_compile_requests_without_fabricating_results",
                ),
                "approval_fault": (
                    "test_runtime_approval_fault_cleanup_on_approved",
                    "test_real_approval_faults_persist_transitions_and_bound_receipts",
                    "test_approval_interceptions_and_manager_integration",
                ),
                "_execute_approval_fault": (
                    "test_runtime_execute_approval_fault_matrix",
                    "test_approval_revocation_requires_rejected_status_and_metadata",
                    "test_real_approval_faults_persist_transitions_and_bound_receipts",
                    "test_revoked_approval_cannot_resume_execution",
                ),
            },
        ),
        (
            "approval_faults.py",
            ("deliver_authorization_fault",),
            {
                "deliver_authorization_fault": (
                    "test_expired_approval_must_be_durably_observed_under_the_same_run",
                    "test_replay_requires_a_nonempty_string_authorization_identity",
                    "test_replay_consumption_requires_each_independent_binding",
                    "test_deliver_authorization_fault_guards_and_stale_pre_approved",
                    "test_deliver_authorization_fault_cross_run_ownership_mismatch",
                    "test_real_approval_faults_persist_transitions_and_bound_receipts",
                    "test_authorization_faults_exercise_existing_granted_requests",
                )
            },
        ),
        (
            "mutation_evidence.py",
            ("fault_receipt_failures", "_valid_fault_observations"),
            {
                "fault_receipt_failures": (
                    "test_receipts_require_independent_attempt_in_complete_trace",
                    "test_targeted_rollback_fault_does_not_require_injection_into_other_compensations",
                    "test_malformed_receipt_fields_return_verification_failures",
                    "test_fault_receipt_failures_graph_node_parsing",
                    "test_fault_receipt_failures_observation_schema_mutations",
                    "test_fault_receipt_failures_ref_not_mapping",
                    "test_fault_receipt_failures_preflight_rejection_matrix",
                    "test_fault_delivery_validation_rejects_unbound_or_forged_evidence",
                    "test_fault_delivery_requires_successful_mandatory_evidence_acknowledgement",
                    "test_fault_receipt_failures_accepts_verified_proxy_observations",
                ),
                "_valid_fault_observations": (
                    "test_malformed_nested_authorization_evidence_returns_failures",
                    "test_valid_fault_observations_approval_and_race_matrix",
                    "test_valid_fault_observations_rejects_mixed_non_mapping",
                    "test_fault_delivery_validation_rejects_unbound_or_forged_evidence",
                ),
            },
        ),
        (
            "mutation_rules.py",
            ("valid_extended_observations", "_valid_response_chain"),
            {
                "_valid_response_chain": (
                    "test_response_transformation_requires_complete_bound_provenance",
                    "test_response_chain_rejects_non_string_or_empty_hash_even_when_consumer_matches",
                    "test_response_chain_accepts_bound_string_and_rejects_changed_consumer",
                    "test_replay_composes_with_bound_response_corruption",
                    "test_duplicate_execution_composes_with_verified_response_corruption",
                    "test_faults_reach_real_session_consumer_with_bound_proofs",
                ),
                "valid_extended_observations": (
                    "test_partial_commit_requires_exact_keys_and_strict_boolean_existence",
                    "test_valid_rollback_receipt_rejects_one_unrelated_malformed_observation",
                    "test_malformed_nested_authorization_evidence_returns_failures",
                    "test_replay_composes_with_bound_response_corruption",
                    "test_valid_extended_observations_approval_and_tool_rules",
                    "test_valid_extended_observations_rejects_mixed_non_mapping",
                    "test_unknown_or_unbound_delivery_is_rejected_for_every_mutation",
                    "test_each_execution_instance_requires_its_own_fault_observation",
                ),
            },
        ),
        (
            "mutation_registry.py",
            (
                "compile_fault_plan",
                "selected_faults",
                "required_deliveries",
                "runtime_plan",
                "capability",
                "canonical_fault",
                "canonical_edit",
            ),
            {
                "compile_fault_plan": (
                    "test_mutation_compiler_rejects_incompatible_boundaries_and_preserves_targets",
                    "test_boundary_mutations_compile_requests_without_fabricating_results",
                ),
                "required_deliveries": (
                    "test_deadline_stimulus_does_not_erase_independent_fault_requirements",
                ),
                "capability": (
                    "test_catalog_capabilities_distinguish_scenario_edits_from_execution_proofs",
                ),
                "canonical_edit": ("test_all_core_aliases_have_explicit_capabilities",),
                "canonical_fault": ("test_all_core_aliases_have_explicit_capabilities",),
                "selected_faults": (
                    "test_runtime_and_certification_compile_the_same_approval_fault",
                    "test_empty_malformed_payload_requires_a_bound_delivery_receipt",
                ),
                "runtime_plan": (
                    "test_boundary_mutations_compile_requests_without_fabricating_results",
                ),
            },
        ),
        (
            "tool_contracts.py",
            ("argument_schema", "argument_error", "contract_violation"),
            {
                "contract_violation": (
                    "test_unrelated_schema_violation_is_not_injected_contract_delivery",
                ),
                "argument_schema": (
                    "test_tool_contract_requires_observed_schema_rejection_and_consumer_receipt",
                ),
                "argument_error": (
                    "test_preexisting_contract_violation_cannot_be_reported_as_injected",
                    "test_tool_contract_requires_observed_schema_rejection_and_consumer_receipt",
                ),
            },
        ),
    )
)

CRITICAL_MUTATION_TARGETS += (
    CriticalMutationTarget(
        BASE_DIR / "eval_runner" / "session_components" / "security_evidence.py",
        (
            "tests/unit/core/test_security_preflight_evidence.py",
            "tests/unit/core/test_security_preflight_failure_evidence.py",
            *FAULT_GUARD_CORPORA["security_evidence.py"],
        ),
        frozenset({"record_security_rejection", "security_rejection_oracles"}),
        scope_test_names={
            scope: ("test_security_denial_evidence_records_rejected_not_approved_for_every_oracle",)
            for scope in ("record_security_rejection", "security_rejection_oracles")
        },
    ),
    CriticalMutationTarget(
        BASE_DIR / "eval_runner" / "session_components" / "state_parity.py",
        (
            "tests/unit/core/test_state_authority.py",
            "tests/unit/core/test_parity_hardened.py",
            "tests/unit/core/test_ci_mutation_boundary_contracts.py::test_shim_snapshot_failures_are_invalid_observations",
            "tests/unit/core/test_ci_mutation_boundary_contracts.py::test_mixed_authority_projections_capture_the_complete_required_prestate",
            "tests/unit/core/test_ci_mutation_boundary_contracts.py::test_invalid_authority_identity_is_typed_unobservable_evidence",
            "tests/unit/core/test_ci_mutation_boundary_contracts.py::test_async_authority_identity_is_closed_and_rejected_before_fetch",
            "tests/unit/core/test_ci_mutation_boundary_contracts.py::test_message_observation_ignores_later_user_and_system_entries",
            "tests/unit/core/test_ci_mutation_boundary_contracts.py::test_state_acquisition_requires_a_coroutine_getter",
            "tests/unit/core/test_ci_mutation_boundary_contracts.py::test_state_acquisition_rejects_missing_projection_before_dispatch",
            "tests/unit/core/test_ci_mutation_boundary_contracts.py::test_bounded_state_acquisition_preserves_valid_dictionary_result",
            "tests/unit/core/test_ci_mutation_boundary_contracts.py::test_prestate_observes_each_authority_once_and_skips_non_authorities",
            "tests/unit/core/test_ci_mutation_boundary_contracts.py::test_policy_evidence_target_is_a_nonempty_string_before_dispatch",
            "tests/unit/core/test_ci_mutation_boundary_contracts.py::test_explicit_agent_message_does_not_invoke_summary_fallback",
            "tests/unit/core/test_ci_mutation_boundary_contracts.py::test_prestate_receipt_requires_digest_and_phase_independently",
            "tests/unit/core/test_ci_mutation_boundary_contracts.py::test_resolve_target_source_proof_url_precedence",
        ),
        frozenset(
            {
                "capture_external_prestate",
                "preexecution_failure",
                "_resolve_target",
                "get_shim_snapshots",
            }
        ),
        scope_test_names={
            "get_shim_snapshots": (
                "test_shim_snapshot_failures_are_invalid_observations",
                "test_verify_state_parity_parallel",
                "test_state_parity_verifier_shim_snapshots_edge_cases",
            ),
            "capture_external_prestate": (
                "test_prestate_observes_each_authority_once_and_skips_non_authorities",
                "test_prestate_receipt_requires_digest_and_phase_independently",
                "test_mixed_authority_projections_capture_the_complete_required_prestate",
                "test_invalid_authority_identity_is_typed_unobservable_evidence",
                "test_async_authority_identity_is_closed_and_rejected_before_fetch",
                "test_state_parity_verifier_external_evidence_target_and_prestate",
                "test_required_authority_prestate_stops_before_agent_and_hitl",
            ),
            "preexecution_failure": (
                "test_preexecution_failure_permits_valid_required_prestate",
                "test_optional_unobservable_prestate_does_not_block_dispatch",
                "test_required_prestate_is_not_waived_by_optional_peer",
            ),
            "_resolve_target": (
                "test_policy_evidence_target_is_a_nonempty_string_before_dispatch",
                "test_explicit_agent_message_does_not_invoke_summary_fallback",
                "test_invalid_authority_identity_is_typed_unobservable_evidence",
                "test_message_observation_ignores_later_user_and_system_entries",
                "test_state_acquisition_requires_a_coroutine_getter",
                "test_state_acquisition_rejects_missing_projection_before_dispatch",
                "test_bounded_state_acquisition_preserves_valid_dictionary_result",
                "test_state_parity_verifier_external_evidence_target_and_prestate",
                "test_state_parity_verifier_policy_spec_resolution_branches",
                "test_live_state_observation_allows_configured_unauthenticated_authority",
                "test_resolve_target_source_proof_url_precedence",
            ),
        },
    ),
    CriticalMutationTarget(
        BASE_DIR / "eval_runner" / "observation_signing.py",
        ("tests/unit/core/test_http_observation_signing.py",),
        frozenset({"sign_observation"}),
        scope_test_names={
            "sign_observation": (
                "test_http_receipts_reuse_system_signer_without_hmac",
                "test_http_observer_never_falls_back_from_selected_backend",
                "test_local_signer_rejects_mismatched_system_anchor",
            )
        },
    ),
)

TARGET_MODULES = [target.path for target in CRITICAL_MUTATION_TARGETS]
MODULE_TEST_MAP: dict[Path, tuple[str, ...]] = {
    target.path: target.tests for target in CRITICAL_MUTATION_TARGETS
}
MODULE_SCOPE_MAP: dict[Path, frozenset[str]] = {
    target.path: target.scopes for target in CRITICAL_MUTATION_TARGETS
}
MODULE_REQUIRED_OPERATOR_FAMILIES: dict[Path, frozenset[str]] = {
    target.path: target.required_operator_families for target in CRITICAL_MUTATION_TARGETS
}
MODULE_ELIGIBLE_OPERATOR_FAMILIES: dict[Path, frozenset[str]] = {
    target.path: target.eligible_operator_families for target in CRITICAL_MUTATION_TARGETS
}
MODULE_EXCLUDED_MUTATIONS: dict[Path, frozenset[tuple[str, int, str, str]]] = {
    target.path: target.excluded_mutations for target in CRITICAL_MUTATION_TARGETS
}
MODULE_SCOPE_TEST_MAP: dict[Path, Mapping[str, tuple[str, ...]]] = {
    target.path: target.scope_test_names or {} for target in CRITICAL_MUTATION_TARGETS
}

# Fallback corpus used for baseline verification and any module not in the map
BASELINE_TESTS = [
    "tests/unit/core/test_golden_verifier_matrix.py",
    "tests/security/test_sandbox_adversarial_bypass.py",
    "tests/chaos/test_chaos_resilience.py",
]

# Mutant subprocess timeout, derived from measured wall-clock subprocess times.
#
# IMPORTANT: `subprocess.run(timeout=...)` measures wall-clock time including
# Python startup + import overhead — NOT pytest's self-reported test duration.
# This codebase has ~4s of startup overhead before any test executes.
#
# Timeout = max(wall-clock) * 2.0 = 15.0 * 2.0 = 30.0s (provides 2x headroom).
# Any value below ~10s fires before tests execute → meaningless 100% from timeouts.
MUTANT_TIMEOUT_SECONDS = 30.0
PYTEST_USAGE_ERROR = 4
PYTEST_NO_TESTS_COLLECTED = 5


# ---------------------------------------------------------------------------
# Operator token mappings — the textual representation of each mutation.
# These are used for surgical string substitution at the exact source position.
# ---------------------------------------------------------------------------

# Comparison operator text replacements: (original_text, mutated_text)
_COMPARE_MUTATIONS: dict[type, tuple[str, str]] = {
    ast.Eq: ("==", "!="),
    ast.NotEq: ("!=", "=="),
    ast.Lt: ("<", ">="),
    ast.GtE: (">=", "<"),
    ast.Is: ("is", "is not"),
    ast.IsNot: ("is not", "is"),
    ast.In: ("in", "not in"),
    ast.NotIn: ("not in", "in"),
}

# Guard mutations exercise fail-open mistakes that simple equality mutations
# miss: bypassing a negated precondition, weakening conjunctions, and changing
# universal evidence requirements into existential ones.
_BOOLOP_MUTATIONS: dict[type, tuple[str, str]] = {
    ast.And: ("and", "or"),
    ast.Or: ("or", "and"),
}

_QUANTIFIER_MUTATIONS = {"all": "any", "any": "all"}

# Lifecycle values are Runtime authorization boundaries.  Replacing either
# side models the class of defect that permits trace writes while approval is
# pending, or falsely suspends an active run.
_LIFECYCLE_STATE_MUTATIONS = {
    "PAUSED_FOR_APPROVAL": "RUNNING",
    "RUNNING": "PAUSED_FOR_APPROVAL",
}

_APPROVAL_STATE_MUTATIONS = {
    "PENDING": "APPROVED",
    "APPROVED": "PENDING",
    "REJECTED": "APPROVED",
}

# Replacing a commitment key simulates omitting the binding from emitted
# evidence without generating syntactically invalid dictionary literals.
_COMMITMENT_FIELD_MUTATIONS = {
    "profile",
    "payload_digest",
    "payload_projection",
    "signing_algorithm",
    "signing_semantics",
    "public_key_fingerprint",
    "signature_encoding",
    "key_id",
    "certificate_profile",
    "execution_mode",
    "provisional",
    "signature",
    "trace_digest",
    "manifest_hash",
    "scenario_digest",
    "scenario_hash",
    "execution_manifest_hash",
    "evidence_root_hash",
    "finalization_hash",
    "evaluator_signature",
}
_MUTATED_COMMITMENT_FIELD = "__mutation_missing_commitment__"

HIGH_IMPACT_OPERATOR_FAMILIES = frozenset(
    {"approval_gate", "commitment", "guard", "lifecycle", "quantifier", "serialization"}
)

# BinOp operator text replacements
_BINOP_MUTATIONS: dict[type, tuple[str, str]] = {
    ast.Add: ("+", "-"),
    ast.Sub: ("-", "+"),
    ast.BitAnd: ("&", "|"),
    ast.BitOr: ("|", "&"),
}

# Boolean constant replacements
_BOOL_MUTATIONS: dict[bool, tuple[str, str]] = {
    True: ("True", "False"),
    False: ("False", "True"),
}


def _annotation_line_numbers(tree: ast.AST) -> set[int]:
    """
    Return line numbers that belong solely to type annotation context or TYPE_CHECKING blocks.

    Under `from __future__ import annotations`, annotations are not evaluated
    at runtime. Code inside `if TYPE_CHECKING:` is also skipped at runtime.
    Mutations in these positions produce no observable behavior change and are
    classified as INCOMPETENT (excluded from denominator).
    """
    annotation_lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            all_args = (
                node.args.args
                + node.args.posonlyargs
                + node.args.kwonlyargs
                + ([node.args.vararg] if node.args.vararg else [])
                + ([node.args.kwarg] if node.args.kwarg else [])
            )
            for arg in all_args:
                if arg.annotation:
                    for n in ast.walk(arg.annotation):
                        if hasattr(n, "lineno"):
                            annotation_lines.add(n.lineno)
            if node.returns:
                for n in ast.walk(node.returns):
                    if hasattr(n, "lineno"):
                        annotation_lines.add(n.lineno)
        elif isinstance(node, ast.AnnAssign):
            for n in ast.walk(node.annotation):
                if hasattr(n, "lineno"):
                    annotation_lines.add(n.lineno)
        elif isinstance(node, ast.If):
            test_name = ""
            if isinstance(node.test, ast.Name):
                test_name = node.test.id
            elif isinstance(node.test, ast.Attribute):
                test_name = node.test.attr
            if test_name == "TYPE_CHECKING":
                for body_item in node.body:
                    for n in ast.walk(body_item):
                        if hasattr(n, "lineno"):
                            annotation_lines.add(n.lineno)
    return annotation_lines


class MutationPoint:
    """
    Describes a single mutation: where it is, what it changes, whether it
    is in an annotation-only (incompetent) position, and its enclosing AST scope.
    """

    __slots__ = (
        "index",
        "lineno",
        "col_offset",
        "original",
        "mutated",
        "description",
        "is_incompetent",
        "scope",
        "scope_key",
        "target",
    )

    def __init__(
        self,
        index: int,
        lineno: int,
        col_offset: int,
        original: str,
        mutated: str,
        description: str,
        is_incompetent: bool,
        scope: str = "",
        scope_key: str | None = None,
        target: Any = None,
    ):
        self.index = index
        self.lineno = lineno
        self.col_offset = col_offset
        self.original = original
        self.mutated = mutated
        self.description = f"[{index}] line {lineno}: {description}"
        self.is_incompetent = is_incompetent
        self.scope = scope
        self.scope_key = scope_key if scope_key is not None else scope
        self.target = target


class _MutationProgress:
    """Compact, xdist-style progress output owned by the coordinating thread."""

    _TOKENS = {
        "killed": (".", "\033[32m"),
        "survived": ("F", "\033[31m"),
        "timeout": ("T", "\033[33m"),
        "indeterminate": ("?", "\033[35m"),
        "incompetent": ("i", "\033[36m"),
    }
    _RESET = "\033[0m"

    def __init__(self, total: int, workers: int, stream: Any | None = None):
        self.total = total
        self.workers = workers
        self.completed = 0
        self.stream = stream if stream is not None else sys.stdout
        self.color = bool(getattr(self.stream, "isatty", lambda: False)()) and not os.getenv(
            "NO_COLOR"
        )

    def start(self) -> None:
        print(
            f"      Progress: 0/{self.total} queued (workers={self.workers}) ",
            end="",
            file=self.stream,
            flush=True,
        )

    def report(self, status: str, description: str | None = None) -> None:
        token, color = self._TOKENS.get(status, ("!", "\033[31m"))
        self.completed += 1
        rendered = f"{color}{token}{self._RESET}" if self.color else token
        print(rendered, end="", file=self.stream, flush=True)
        if description and status in {"survived", "timeout", "indeterminate"}:
            print(
                f"\n      [{status.upper()}] {description}\n      Progress: ",
                end="",
                file=self.stream,
                flush=True,
            )
        if self.completed % 40 == 0 and self.completed < self.total:
            print(
                f" {self.completed}/{self.total}\n      Progress: ",
                end="",
                file=self.stream,
                flush=True,
            )

    def close(self) -> None:
        print(f" {self.completed}/{self.total}", file=self.stream, flush=True)

    def heartbeat(self, active_workers: int) -> None:
        """Make long-running mutant subprocesses visibly alive between completions."""
        print(
            f" {self.completed}/{self.total}\n"
            f"      [RUNNING] {self.completed}/{self.total} complete; "
            f"{active_workers} mutant worker(s) active\n"
            "      Progress: ",
            end="",
            file=self.stream,
            flush=True,
        )


class _MutationVisitor(ast.NodeVisitor):
    """AST visitor that discovers mutation points and tracks enclosing method/class scope."""

    def __init__(self, annotation_lines: set[int], source: str):
        self.annotation_lines = annotation_lines
        self.source = source
        self.source_lines = source.splitlines(keepends=True)
        self.line_offsets: list[int] = []
        offset = 0
        for line in self.source_lines:
            self.line_offsets.append(offset)
            offset += len(line)
        self.points: list[MutationPoint] = []
        self.scope_stack: list[str] = []
        self.guard_depth = 0
        self.display_label_positions: set[tuple[int, int]] = set()
        self.idx = 0

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.scope_stack.append(node.name)
        self.generic_visit(node)
        self.scope_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.scope_stack.append(node.name)
        self.generic_visit(node)
        self.scope_stack.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.scope_stack.append(node.name)
        self.generic_visit(node)
        self.scope_stack.pop()

    def _current_scope(self) -> str:
        return self.scope_stack[-1] if self.scope_stack else "module"

    def _absolute_position(self, lineno: int, col_offset: int) -> int:
        # CPython AST columns are UTF-8 byte offsets, while string slices use
        # Unicode code points. Convert before using the source-text index.
        line = self.source_lines[lineno - 1]
        char_offset = len(line.encode("utf-8")[:col_offset].decode("utf-8"))
        return self.line_offsets[lineno - 1] + char_offset

    def _line_col(self, offset: int) -> tuple[int, int]:
        line_index = bisect.bisect_right(self.line_offsets, offset) - 1
        return line_index + 1, offset - self.line_offsets[line_index]

    def _between(self, left: ast.AST, right: ast.AST, token: str) -> tuple[int, int] | None:
        """Locate an operator only in the AST gap between its two operands."""
        if not all(
            hasattr(node, "end_lineno") and hasattr(node, "lineno") for node in (left, right)
        ):
            return None
        start = self._absolute_position(left.end_lineno, left.end_col_offset)
        end = self._absolute_position(right.lineno, right.col_offset)
        gap = self.source[start:end]
        if token.isalnum() or " " in token:
            match = re.search(r"\b" + re.escape(token) + r"\b", gap)
            position = match.start() if match else -1
        else:
            position = gap.find(token)
        return self._line_col(start + position) if position >= 0 else None

    def _before(self, node: ast.AST, following: ast.AST, token: str) -> tuple[int, int] | None:
        """Locate a prefix operator between an AST node start and its operand."""
        start = self._absolute_position(node.lineno, node.col_offset)
        end = self._absolute_position(following.lineno, following.col_offset)
        position = self.source[start:end].find(token)
        return self._line_col(start + position) if position >= 0 else None

    def _visit_guard(self, node: ast.AST) -> None:
        """Visit an authorization/control-flow predicate as a guard context."""
        self.guard_depth += 1
        self.visit(node)
        self.guard_depth -= 1

    def visit_If(self, node: ast.If) -> None:
        self._visit_guard(node.test)
        for statement in node.body:
            self.visit(statement)
        for statement in node.orelse:
            self.visit(statement)

    def visit_While(self, node: ast.While) -> None:
        self._visit_guard(node.test)
        for statement in node.body:
            self.visit(statement)
        for statement in node.orelse:
            self.visit(statement)

    def visit_Assert(self, node: ast.Assert) -> None:
        self._visit_guard(node.test)
        if node.msg:
            self.visit(node.msg)

    def visit_IfExp(self, node: ast.IfExp) -> None:
        self._visit_guard(node.test)
        self.visit(node.body)
        self.visit(node.orelse)

    def visit_comprehension(self, node: ast.comprehension) -> None:
        self.visit(node.target)
        self.visit(node.iter)
        for condition in node.ifs:
            self._visit_guard(condition)

    def visit_Compare(self, node: ast.Compare) -> None:
        lineno = getattr(node, "lineno", None)
        in_annotation = lineno is not None and lineno in self.annotation_lines
        scope = self._current_scope()

        for op_index, op in enumerate(node.ops):
            op_type = type(op)
            if op_type in {ast.In, ast.NotIn} and not self.guard_depth:
                continue
            if op_type in _COMPARE_MUTATIONS:
                orig, mut = _COMPARE_MUTATIONS[op_type]
                left = node.left if op_index == 0 else node.comparators[op_index - 1]
                location = self._between(left, node.comparators[op_index], orig)
                if location is None:
                    continue
                op_lineno, op_col = location
                desc = f"{op_type.__name__} ({orig}) -> ({mut})"
                self.points.append(
                    MutationPoint(
                        self.idx, op_lineno, op_col, orig, mut, desc, in_annotation, scope
                    )
                )
                self.idx += 1
        self.generic_visit(node)

    def visit_BinOp(self, node: ast.BinOp) -> None:
        lineno = getattr(node, "lineno", None)
        in_annotation = lineno is not None and lineno in self.annotation_lines
        scope = self._current_scope()

        op_type = type(node.op)
        if op_type in _BINOP_MUTATIONS:
            orig, mut = _BINOP_MUTATIONS[op_type]
            location = self._between(node.left, node.right, orig)
            if location is None:
                self.generic_visit(node)
                return
            op_lineno, op_col = location
            desc = f"{orig} -> {mut}"
            self.points.append(
                MutationPoint(self.idx, op_lineno, op_col, orig, mut, desc, in_annotation, scope)
            )
            self.idx += 1
        self.generic_visit(node)

    def visit_BoolOp(self, node: ast.BoolOp) -> None:
        if not self.guard_depth:
            self.generic_visit(node)
            return

        lineno = getattr(node, "lineno", None)
        in_annotation = lineno is not None and lineno in self.annotation_lines
        scope = self._current_scope()
        op_type = type(node.op)

        if op_type in _BOOLOP_MUTATIONS:
            orig, mut = _BOOLOP_MUTATIONS[op_type]
            for value_index in range(len(node.values) - 1):
                location = self._between(
                    node.values[value_index], node.values[value_index + 1], orig
                )
                if location is None:
                    continue
                op_lineno, op_col = location
                self.points.append(
                    MutationPoint(
                        self.idx,
                        op_lineno,
                        op_col,
                        orig,
                        mut,
                        f"guard {orig} -> {mut}",
                        in_annotation,
                        scope,
                    )
                )
                self.idx += 1
        self.generic_visit(node)

    def visit_UnaryOp(self, node: ast.UnaryOp) -> None:
        if not self.guard_depth or not isinstance(node.op, ast.Not):
            self.generic_visit(node)
            return

        lineno = getattr(node, "lineno", None)
        in_annotation = lineno is not None and lineno in self.annotation_lines
        location = self._before(node, node.operand, "not")
        if location is None:
            self.generic_visit(node)
            return
        op_lineno, op_col = location
        self.points.append(
            MutationPoint(
                self.idx,
                op_lineno,
                op_col,
                "not",
                "",
                "guard not -> removed",
                in_annotation,
                self._current_scope(),
            )
        )
        self.idx += 1
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if (
            self.guard_depth
            and isinstance(node.func, ast.Name)
            and node.func.id in _QUANTIFIER_MUTATIONS
        ):
            lineno, col = self._line_col(
                self._absolute_position(node.func.lineno, node.func.col_offset)
            )
            in_annotation = lineno is not None and lineno in self.annotation_lines
            original = node.func.id
            self.points.append(
                MutationPoint(
                    self.idx,
                    lineno,
                    col,
                    original,
                    _QUANTIFIER_MUTATIONS[original],
                    f"quantifier {original} -> {_QUANTIFIER_MUTATIONS[original]}",
                    in_annotation,
                    self._current_scope(),
                )
            )
            self.idx += 1
        if (
            isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "json"
            and node.func.attr == "dumps"
        ):
            for keyword in node.keywords:
                if (
                    keyword.arg == "default"
                    and isinstance(keyword.value, ast.Name)
                    and keyword.value.id == "str"
                ):
                    lineno, col = self._line_col(
                        self._absolute_position(keyword.value.lineno, keyword.value.col_offset)
                    )
                    self.points.append(
                        MutationPoint(
                            self.idx,
                            lineno,
                            col,
                            "str",
                            "None",
                            "serialization default str -> None",
                            lineno in self.annotation_lines,
                            self._current_scope(),
                        )
                    )
                    self.idx += 1
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr in _LIFECYCLE_STATE_MUTATIONS:
            attr_end = self._absolute_position(node.end_lineno, node.end_col_offset)
            lineno, col = self._line_col(attr_end - len(node.attr))
            in_annotation = lineno is not None and lineno in self.annotation_lines
            self.points.append(
                MutationPoint(
                    self.idx,
                    lineno,
                    col,
                    node.attr,
                    _LIFECYCLE_STATE_MUTATIONS[node.attr],
                    f"lifecycle {node.attr} -> {_LIFECYCLE_STATE_MUTATIONS[node.attr]}",
                    in_annotation,
                    self._current_scope(),
                )
            )
            self.idx += 1
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if (node.lineno, node.col_offset) in self.display_label_positions:
            return
        lineno, col = self._line_col(self._absolute_position(node.lineno, node.col_offset))
        in_annotation = lineno is not None and lineno in self.annotation_lines
        scope = self._current_scope()

        if isinstance(node.value, bool):
            val = node.value
            orig, mut = _BOOL_MUTATIONS[val]
            desc = f"{orig} -> {mut}"
            self.points.append(
                MutationPoint(self.idx, lineno, col, orig, mut, desc, in_annotation, scope)
            )
            self.idx += 1
        elif isinstance(node.value, str) and node.value in _APPROVAL_STATE_MUTATIONS:
            self.points.append(
                MutationPoint(
                    self.idx,
                    lineno,
                    col,
                    node.value,
                    _APPROVAL_STATE_MUTATIONS[node.value],
                    f"approval state {node.value} -> {_APPROVAL_STATE_MUTATIONS[node.value]}",
                    in_annotation,
                    scope,
                )
            )
            self.idx += 1
        elif isinstance(node.value, str) and node.value in _COMMITMENT_FIELD_MUTATIONS:
            self.points.append(
                MutationPoint(
                    self.idx,
                    lineno,
                    col,
                    node.value,
                    _MUTATED_COMMITMENT_FIELD,
                    f"commitment field {node.value} -> omitted",
                    in_annotation,
                    scope,
                )
            )
            self.idx += 1
        self.generic_visit(node)


def discover_mutation_points(source: str, annotation_lines: set[int]) -> list[MutationPoint]:
    """
    Walk the AST and enumerate every mutatable node as a MutationPoint.
    Uses col_offset from the AST to locate the exact operator in the source line.
    Captures enclosing function/class scope for targeted test dispatch.
    """
    tree = ast.parse(source)
    visitor = _MutationVisitor(annotation_lines, source)
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}

    def error_only_label(use: ast.Name) -> bool:
        current = parents.get(use)
        while isinstance(current, (ast.FormattedValue, ast.JoinedStr)):
            current = parents.get(current)
        return bool(
            isinstance(current, ast.Call)
            and isinstance(current.func, ast.Name)
            and current.func.id in {"ValueError", "TypeError"}
            and isinstance(parents.get(current), ast.Raise)
        )

    def owner(node: ast.AST) -> ast.AST:
        while node in parents:
            node = parents[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                return node
        return tree

    error_label_scopes: set[ast.AST] = set()
    for loop in ast.walk(tree):
        if (
            isinstance(loop, ast.For)
            and isinstance(loop.iter, ast.Name)
            and loop.iter.id == "mandatory_str_fields"
            and isinstance(loop.target, ast.Tuple)
            and len(loop.target.elts) == 2
            and isinstance(loop.target.elts[1], ast.Name)
        ):
            name = loop.target.elts[1].id
            uses = [
                node
                for node in ast.walk(tree)
                if isinstance(node, ast.Name)
                and isinstance(node.ctx, ast.Load)
                and node.id == name
                and owner(node) is owner(loop)
            ]
            if uses and all(error_only_label(use) for use in uses):
                error_label_scopes.add(owner(loop))
    # The second item in this validation specification is an error label,
    # not a data key or a cryptographic commitment.
    for assignment in ast.walk(tree):
        if (
            isinstance(assignment, ast.Assign)
            and owner(assignment) in error_label_scopes
            and any(
                isinstance(target, ast.Name) and target.id == "mandatory_str_fields"
                for target in assignment.targets
            )
            and isinstance(assignment.value, (ast.List, ast.Tuple))
        ):
            for entry in assignment.value.elts:
                if isinstance(entry, ast.Tuple) and len(entry.elts) == 2:
                    label = entry.elts[1]
                    if isinstance(label, ast.Constant) and isinstance(label.value, str):
                        visitor.display_label_positions.add((label.lineno, label.col_offset))
    visitor.visit(tree)
    return visitor.points


def mutation_operator_family(point: MutationPoint) -> str:
    """Classify a mutant for manifest-level assurance requirements."""
    if point.original in _LIFECYCLE_STATE_MUTATIONS:
        return "lifecycle"
    if point.original in _APPROVAL_STATE_MUTATIONS:
        return "approval_gate"
    if point.original in _COMMITMENT_FIELD_MUTATIONS:
        return "commitment"
    if point.description.endswith("serialization default str -> None"):
        return "serialization"
    if point.original in {"not", "and", "or", "in", "not in"}:
        return "guard"
    if point.original in _QUANTIFIER_MUTATIONS:
        return "quantifier"
    if point.original in {"True", "False"}:
        return "boolean"
    if point.original in {"+", "-", "&", "|"}:
        return "arithmetic"
    return "comparison"


def discover_defined_scopes(tree: ast.AST) -> set[str]:
    """Return declared function scopes, including scopes with no mutable operator."""
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }


def _apply_surgical_mutation(source_lines: list[str], mp: MutationPoint) -> str | None:
    """
    Apply a single mutation by targeted string replacement on the exact source line.

    The original token is searched starting from col_offset on the target line.
    If the token is not found (e.g., due to multi-line AST reordering), returns
    None and the mutant is classified as INCOMPETENT.

    This preserves ALL other lines byte-for-byte, avoiding hash-corruption in
    TraceVerifier-based tests and source-pattern guards.
    """
    if mp.lineno is None or mp.lineno > len(source_lines):
        return None

    line = source_lines[mp.lineno - 1]  # 1-indexed

    # Search from col_offset forward for the original token
    search_start = mp.col_offset
    if mp.original.isalnum() or all(c.isalnum() or c == " " for c in mp.original):
        import re

        pattern = re.compile(r"\b" + re.escape(mp.original) + r"\b")
        match = pattern.search(line, search_start)
        pos = match.start() if match else -1
    else:
        pos = line.find(mp.original, search_start)

    if pos == -1:
        return None  # Token not found on expected line → incompetent

    mutated_line = line[:pos] + mp.mutated + line[pos + len(mp.original) :]
    result_lines = source_lines[: mp.lineno - 1] + [mutated_line] + source_lines[mp.lineno :]
    return "".join(result_lines)


def count_mutation_points(source: str, annotation_lines: set[int]) -> int:
    """Counts total mutatable nodes."""
    return len(discover_mutation_points(source, annotation_lines))


def _tests_for_module(target: Path) -> list[str]:
    """Return the relevant test paths for a given target module filename."""
    return list(MODULE_TEST_MAP.get(target, tuple(BASELINE_TESTS)))


def _mutation_cache_key(
    module_name: str, tests: list[str], scope: str
) -> tuple[str, tuple[str, ...], str]:
    """Return a cache key that cannot leak killers between target corpora."""
    return module_name, tuple(tests), scope


def _collected_no_tests(returncode: int) -> bool:
    """Identify pytest's explicit no-tests-collected outcome (code 5 empty or code 4 not found)."""
    return returncode in (PYTEST_NO_TESTS_COLLECTED, PYTEST_USAGE_ERROR)


def _test_source_path(selector: str) -> Path:
    return BASE_DIR / selector.split("::", 1)[0]


@lru_cache(maxsize=128)
def _test_definition_names(source: str) -> tuple[str, ...]:
    """Reuse immutable AST metadata only when the exact source bytes match."""
    tree = ast.parse(source)
    names: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
            "test_"
        ):
            names.append(node.name)
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(
                    item, (ast.FunctionDef, ast.AsyncFunctionDef)
                ) and item.name.startswith("test_"):
                    names.append(item.name)
                    names.append(f"{node.name}::{item.name}")
    return tuple(names)


def _map_test_names_to_files(tests: list[str]) -> dict[str, str]:
    """Map each declared test function name to its defining test file."""
    name_to_file: dict[str, str] = {}
    # Preserve the original last-file precedence for duplicate test names,
    # while reading each file only once even with interleaved node selectors.
    unique_paths = dict.fromkeys(selector.split("::", 1)[0] for selector in reversed(tests))
    for test_path in reversed(unique_paths):
        file_path = test_path.split("::", 1)[0].replace("\\", "/")
        try:
            names = _test_definition_names(_test_source_path(test_path).read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeDecodeError) as err:
            raise RuntimeError(
                f"Cannot inspect configured mutation test {test_path}: {err}"
            ) from err
        for name in names:
            name_to_file[name] = file_path
    return name_to_file


def _declared_test_names(tests: list[str]) -> set[str]:
    """Return test function names without starting pytest just to probe ``-k``."""
    return set(_map_test_names_to_files(tests).keys())


def _scoped_test_files(
    target: Path,
    scope: str,
    test_name_to_file: dict[str, str],
    fallback_tests: list[str],
) -> list[str]:
    """Return the minimal set of test files that contain tests for the given scope."""
    explicit_names = MODULE_SCOPE_TEST_MAP.get(target, {}).get(scope, ())
    if explicit_names:
        files = {test_name_to_file[name] for name in explicit_names if name in test_name_to_file}
        if files:
            return sorted(list(files))
    normalized_scope = scope.casefold()
    matching_files = {
        file_path
        for name, file_path in test_name_to_file.items()
        if normalized_scope in name.casefold()
    }
    if matching_files:
        return sorted(list(matching_files))
    return list(fallback_tests)


def _scope_selector_available(scope: str, declared_test_names: set[str]) -> bool:
    """Whether a conventional ``-k <source scope>`` selector can collect a test."""
    normalized_scope = scope.casefold()
    return any(normalized_scope in test_name.casefold() for test_name in declared_test_names)


def _scope_test_selector(target: Path, scope: str, declared_test_names: set[str]) -> str | None:
    """Return a vetted explicit selector, or a viable conventional scope selector."""
    explicit_names = MODULE_SCOPE_TEST_MAP.get(target, {}).get(scope, ())
    if explicit_names:
        missing_names = set(explicit_names) - declared_test_names
        if missing_names:
            raise RuntimeError(
                f"Configured mutation selector for {target.name}:{scope} references missing tests: "
                f"{sorted(missing_names)}"
            )
        return " or ".join(explicit_names)
    if _scope_selector_available(scope, declared_test_names):
        return scope
    return None


def _partition_scope_primers(
    points: list[MutationPoint],
) -> tuple[list[MutationPoint], list[MutationPoint]]:
    """Reserve the first deterministic mutant from each source scope as a cache primer."""
    primers: list[MutationPoint] = []
    remainder: list[MutationPoint] = []
    primed_scopes: set[Any] = set()
    for point in points:
        scope_key = getattr(point, "scope_key", getattr(point, "scope", ""))
        if scope_key not in primed_scopes:
            primers.append(point)
            primed_scopes.add(scope_key)
        else:
            remainder.append(point)
    return primers, remainder


def _evaluate_primed_scopes(
    points: list[MutationPoint],
    evaluate: Callable,
    workers: int,
    on_result: Callable,
    on_idle: Callable,
) -> list:
    """Prime independent scopes concurrently; release siblings after their primer."""
    primers, remainder = _partition_scope_primers(points)
    siblings: dict[Any, list[MutationPoint]] = {}
    for point in remainder:
        scope_key = getattr(point, "scope_key", getattr(point, "scope", ""))
        siblings.setdefault(scope_key, []).append(point)
    results = []
    released: set[Any] = set()
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        pending = {pool.submit(evaluate, point): point for point in primers}
        while pending:
            completed, _ = concurrent.futures.wait(
                pending, timeout=10.0, return_when=concurrent.futures.FIRST_COMPLETED
            )
            if not completed:
                on_idle(min(max(1, workers), len(pending)))
                continue
            for future in completed:
                point = pending.pop(future)
                result = future.result()
                results.append(result)
                on_result(result)
                scope_key = getattr(point, "scope_key", getattr(point, "scope", ""))
                if scope_key not in released:
                    released.add(scope_key)
                    for sibling in siblings.get(scope_key, []):
                        pending[pool.submit(evaluate, sibling)] = sibling
    return results


def _sha3_file(path: Path) -> str:
    """Return the SHA3-256 content digest used to invalidate baseline cache entries."""
    return hashlib.sha3_256(path.read_bytes()).hexdigest()


def _baseline_cache_key(tests: tuple[str, ...], targets: tuple[Path, ...]) -> str:
    """Bind a reusable baseline to its exact executable test context."""
    import pytest

    context_files = (
        BASE_DIR / "pyproject.toml",
        BASE_DIR / "tests" / "conftest.py",
        Path(__file__).resolve(),
    )
    environment = {
        name: value
        for name, value in os.environ.items()
        if name == "CI" or name.startswith(("AGENTV_", "PYTEST_", "COVERAGE_"))
    }
    payload = {
        "cache_version": BASELINE_CACHE_VERSION,
        "python_version": sys.version,
        "pytest_version": pytest.__version__,
        "pytest_flags": FAST_PYTEST_FLAGS,
        "tests": [(path, _sha3_file(_test_source_path(path))) for path in tests],
        "targets": [
            (path.relative_to(BASE_DIR).as_posix(), _sha3_file(path))
            for path in sorted(targets, key=lambda item: item.as_posix())
        ],
        "context_files": [
            (path.relative_to(BASE_DIR).as_posix(), _sha3_file(path))
            for path in context_files
            if path.exists()
        ],
        "environment": environment,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha3_256(encoded).hexdigest()


def _load_baseline_cache() -> dict[str, dict[str, Any]]:
    """Load only well-formed cache entries; malformed cache data is never trusted."""
    if not BASELINE_CACHE_PATH.exists():
        return {}
    try:
        payload = json.loads(BASELINE_CACHE_PATH.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as err:
        sys.stderr.write(f"  [Warn] Ignoring unreadable baseline cache: {err}\n")
        return {}
    if not isinstance(payload, dict) or payload.get("version") != BASELINE_CACHE_VERSION:
        return {}
    entries = payload.get("entries")
    if not isinstance(entries, dict):
        return {}
    return {
        key: entry
        for key, entry in entries.items()
        if isinstance(key, str)
        and isinstance(entry, dict)
        and isinstance(entry.get("duration_seconds"), (int, float))
        and entry["duration_seconds"] > 0
    }


def _write_baseline_cache(entries: Mapping[str, Mapping[str, Any]]) -> None:
    """Persist successful baseline timings as an ignored reports artifact."""
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    payload = {"version": BASELINE_CACHE_VERSION, "entries": entries}
    try:
        BASELINE_CACHE_PATH.write_text(
            json.dumps(payload, sort_keys=True, indent=2), encoding="utf-8"
        )
    except OSError as err:
        sys.stderr.write(f"  [Warn] Could not write baseline cache: {err}\n")


def _load_killer_cache() -> dict[tuple[str, tuple[str, ...], str], str]:
    """Load persistent killer test mapping across runs."""
    if not KILLER_CACHE_PATH.exists():
        return {}
    try:
        payload = json.loads(KILLER_CACHE_PATH.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as err:
        sys.stderr.write(f"  [Warn] Ignoring unreadable killer cache: {err}\n")
        return {}
    if not isinstance(payload, dict) or payload.get("version") != KILLER_CACHE_VERSION:
        return {}
    entries = payload.get("entries")
    if not isinstance(entries, dict):
        return {}
    cache: dict[tuple[str, tuple[str, ...], str], str] = {}
    for raw_key, test_name in entries.items():
        if not isinstance(test_name, str):
            continue
        try:
            parts = raw_key.split("::", 2)
            if len(parts) == 3:
                mod, tests_str, sc = parts
                tests_tuple = tuple(tests_str.split("|")) if tests_str else ()
                cache[(mod, tests_tuple, sc)] = test_name
        except Exception:
            continue
    return cache


def _write_killer_cache(cache: Mapping[tuple[str, tuple[str, ...], str], str]) -> None:
    """Persist successful killer test mappings as an ignored reports artifact."""
    if not cache:
        return
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    entries = {
        f"{mod}::{'|'.join(tests)}::{sc}": test_name
        for (mod, tests, sc), test_name in cache.items()
    }
    payload = {"version": KILLER_CACHE_VERSION, "entries": entries}
    try:
        KILLER_CACHE_PATH.write_text(
            json.dumps(payload, sort_keys=True, indent=2), encoding="utf-8"
        )
    except OSError as err:
        sys.stderr.write(f"  [Warn] Could not write killer cache: {err}\n")


class MutantKillerMatrix:
    """
    Automated Mutant-to-Test Preserved Matrix loaded into script memory once at run execution.
    Provides O(1) single-killer test lookups for each exact mutant, with scope-level fallback.
    Automatically self-heals by recording newly observed kills and evicting stale test mappings.
    """

    def __init__(self, path: Path | None = None):
        self.path = path or MUTANT_MATRIX_PATH
        self.mutants: dict[str, dict[str, str]] = {}
        self.scopes: dict[str, dict[str, str]] = {}
        self.lock = threading.Lock()
        self._dirty = False

    @classmethod
    def load(cls, path: Path | None = None) -> MutantKillerMatrix:
        matrix = cls(path)
        if not matrix.path.exists():
            return matrix
        try:
            payload = json.loads(matrix.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as err:
            sys.stderr.write(f"  [Warn] Ignoring unreadable mutant killer matrix: {err}\n")
            return matrix
        if not isinstance(payload, dict) or payload.get("version") != MUTANT_MATRIX_VERSION:
            return matrix

        raw_mutants = payload.get("mutants", {})
        if isinstance(raw_mutants, dict):
            for k, v in raw_mutants.items():
                if isinstance(k, str) and isinstance(v, dict) and "test_name" in v:
                    matrix.mutants[k] = v

        raw_scopes = payload.get("scopes", {})
        if isinstance(raw_scopes, dict):
            for k, v in raw_scopes.items():
                if isinstance(k, str) and isinstance(v, dict) and "test_name" in v:
                    matrix.scopes[k] = v

        return matrix

    def seed_from_targets(self, targets: tuple[CriticalMutationTarget, ...]) -> None:
        """Seed scope-level killer defaults from declared target configuration if missing."""
        with self.lock:
            for target_config in targets:
                try:
                    rel_mod = str(target_config.path.relative_to(BASE_DIR).as_posix())
                except ValueError:
                    rel_mod = target_config.path.name
                test_map = _map_test_names_to_files(list(target_config.tests))
                for scope, test_names in (target_config.scope_test_names or {}).items():
                    scope_key = f"{rel_mod}::{scope}"
                    if scope_key not in self.scopes and test_names:
                        first_test = test_names[0]
                        test_file = test_map.get(first_test, "")
                        if test_file:
                            self.scopes[scope_key] = {
                                "test_file": test_file,
                                "test_name": first_test,
                                "nodeid": f"{test_file}::{first_test}",
                            }
                            self._dirty = True

    def get_killer(
        self,
        module_rel_path: str,
        scope: str,
        lineno: int,
        original: str,
        mutated: str,
    ) -> tuple[str | None, str | None]:
        """
        Returns (test_file, test_name) if known in matrix, or (None, None).
        Checks exact mutant first, then falls back to scope-level killer.
        """
        with self.lock:
            # 1. Exact mutant match
            mutant_key = f"{module_rel_path}::{scope}::{lineno}::{original}->{mutated}"
            entry = self.mutants.get(mutant_key)
            if entry:
                return entry.get("test_file"), entry.get("test_name")

            # 2. Scope-level match
            scope_key = f"{module_rel_path}::{scope}"
            scope_entry = self.scopes.get(scope_key)
            if scope_entry:
                return scope_entry.get("test_file"), scope_entry.get("test_name")

            return None, None

    def get_killer_nodeid(
        self,
        module_rel_path: str,
        scope: str,
        lineno: int,
        original: str,
        mutated: str,
    ) -> tuple[str | None, str | None, str | None]:
        """
        Returns (test_file, test_name, nodeid) if known in matrix, or (None, None, None).
        Checks exact mutant first, then falls back to scope-level killer.
        """
        with self.lock:
            # 1. Exact mutant match
            mutant_key = f"{module_rel_path}::{scope}::{lineno}::{original}->{mutated}"
            entry = self.mutants.get(mutant_key)
            if entry:
                test_file = entry.get("test_file")
                test_name = entry.get("test_name")
                nodeid = entry.get("nodeid") or (
                    f"{test_file}::{test_name}" if test_file and test_name else None
                )
                return test_file, test_name, nodeid

            # 2. Scope-level match
            scope_key = f"{module_rel_path}::{scope}"
            scope_entry = self.scopes.get(scope_key)
            if scope_entry:
                test_file = scope_entry.get("test_file")
                test_name = scope_entry.get("test_name")
                nodeid = scope_entry.get("nodeid") or (
                    f"{test_file}::{test_name}" if test_file and test_name else None
                )
                return test_file, test_name, nodeid

            return None, None, None

    def record_kill(
        self,
        module_rel_path: str,
        scope: str,
        lineno: int,
        original: str,
        mutated: str,
        test_file: str,
        test_name: str,
        nodeid: str = "",
    ) -> None:
        """Record an observed kill into the in-memory matrix."""
        mutant_key = f"{module_rel_path}::{scope}::{lineno}::{original}->{mutated}"
        scope_key = f"{module_rel_path}::{scope}"
        record = {
            "test_file": test_file,
            "test_name": test_name,
            "nodeid": nodeid or f"{test_file}::{test_name}",
        }
        with self.lock:
            self.mutants[mutant_key] = record
            if scope_key not in self.scopes:
                self.scopes[scope_key] = record
            self._dirty = True

    def evict(
        self,
        module_rel_path: str,
        scope: str,
        lineno: int,
        original: str,
        mutated: str,
    ) -> None:
        """Evict a stale killer test mapping (e.g. renamed or moved test)."""
        mutant_key = f"{module_rel_path}::{scope}::{lineno}::{original}->{mutated}"
        scope_key = f"{module_rel_path}::{scope}"
        with self.lock:
            if mutant_key in self.mutants:
                del self.mutants[mutant_key]
                self._dirty = True
            if scope_key in self.scopes:
                del self.scopes[scope_key]
                self._dirty = True

    def save(self) -> None:
        """Atomically persist the in-memory matrix to disk."""
        with self.lock:
            if not self._dirty and self.path.exists():
                return
            payload = {
                "profile": MUTANT_MATRIX_PROFILE,
                "version": MUTANT_MATRIX_VERSION,
                "total_mutants": len(self.mutants),
                "total_scopes": len(self.scopes),
                "mutants": self.mutants,
                "scopes": self.scopes,
            }
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                temp_path = self.path.with_suffix(".tmp")
                temp_path.write_text(
                    json.dumps(payload, sort_keys=True, indent=2), encoding="utf-8"
                )
                temp_path.replace(self.path)
                self._dirty = False
            except OSError as err:
                sys.stderr.write(f"  [Warn] Failed to write mutant killer matrix: {err}\n")


def format_sentinel_duration(duration_seconds: float) -> str:
    """Render precise elapsed seconds alongside a pytest-style wall-clock duration."""
    whole_seconds = max(0, int(duration_seconds))
    hours, remainder = divmod(whole_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{duration_seconds:.2f}s ({hours}:{minutes:02d}:{seconds:02d})"


def _make_loader_code(mutant_source: str, orig_file: Path, module_name: str, args_str: str) -> str:
    """Build a subprocess loader that receives the mutant only through stdin."""
    encoded_source = base64.b64encode(mutant_source.encode("utf-8")).decode("ascii")

    return f"""
import base64, sys, importlib, importlib.abc, importlib.util, json, tempfile
sys.path.insert(0, r"{BASE_DIR}")
source = base64.b64decode({encoded_source!r}).decode("utf-8")
code = compile(source, r"{orig_file}", "exec")
class MutantModule(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "{module_name}":
            return importlib.util.spec_from_file_location(fullname, r"{orig_file}", loader=self)

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        exec(code, module.__dict__)

# Install before importing the package. Its normal initialization and all
# transitive imports must see the same mutant, including re-exported symbols.
sys.meta_path.insert(0, MutantModule())
importlib.import_module("{module_name}")
import pytest
class FailureEvidence:
    def __init__(self):
        self.failures = []
    def pytest_runtest_logreport(self, report):
        if report.failed:
            self.failures.append(dict(nodeid=report.nodeid, when=report.when))
evidence = FailureEvidence()
# CLI arguments override inherited PYTEST_ADDOPTS. Every subprocess owns its
# base directory; parallel pytest sessions must never clean each other's files.
with tempfile.TemporaryDirectory(prefix="agentv-mutant-") as base_temp:
    exit_code = pytest.main(
        {args_str} + ["--rootdir", r"{BASE_DIR}", "--basetemp", base_temp + "/pytest"],
        plugins=[evidence],
    )
print("AGENTV_MUTATION_FAILURES=" + json.dumps(evidence.failures))
sys.exit(exit_code)
"""


def _rebind_class_cell(attribute: Any, owner: type) -> None:
    """Preserve zero-argument super() when transplanting methods onto a live class."""
    from types import FunctionType

    if isinstance(attribute, (staticmethod, classmethod)):
        attribute = attribute.__func__
    elif isinstance(attribute, property):
        for function in (attribute.fget, attribute.fset, attribute.fdel):
            _rebind_class_cell(function, owner)
        return
    if not isinstance(attribute, FunctionType) or attribute.__closure__ is None:
        return
    for name, cell in zip(attribute.__code__.co_freevars, attribute.__closure__, strict=True):
        if name == "__class__":
            cell.cell_contents = owner


def apply_mutant_to_module(
    target_mod: Any,
    source: str,
    orig_file: Path | str,
) -> Callable[[], None]:
    """
    Applies surgical mutant code directly into an existing in-memory module dict,
    and returns a clean zero-overhead restoration callable.

    Preserves existing class/function references and identity addresses so callers
    and imported test suites see the mutated behavior immediately.
    """
    mod_snapshot = dict(target_mod.__dict__)
    code = compile(source, str(orig_file), "exec")
    exec(code, target_mod.__dict__)  # nosec B102

    # In-place update methods on existing class objects so any module holding
    # an imported reference (e.g. from parent packages or consumers) sees mutations
    patched_classes: list[tuple[type, dict[str, Any]]] = []
    for name, new_val in list(target_mod.__dict__.items()):
        old_val = mod_snapshot.get(name)
        if isinstance(old_val, type) and isinstance(new_val, type) and old_val is not new_val:
            old_attrs = dict(old_val.__dict__)
            for attr_name, attr_val in new_val.__dict__.items():
                if attr_name not in ("__dict__", "__weakref__"):
                    try:
                        _rebind_class_cell(attr_val, old_val)
                        setattr(old_val, attr_name, attr_val)
                    except (AttributeError, TypeError):
                        pass
            target_mod.__dict__[name] = old_val
            patched_classes.append((old_val, old_attrs))

    def restore() -> None:
        for old_cls, orig_attrs in patched_classes:
            current_cls_keys = set(old_cls.__dict__.keys())
            for k in current_cls_keys:
                if k not in orig_attrs and k not in ("__dict__", "__weakref__"):
                    try:
                        delattr(old_cls, k)
                    except (AttributeError, TypeError):
                        pass
            for k, v in orig_attrs.items():
                if k not in ("__dict__", "__weakref__"):
                    try:
                        setattr(old_cls, k, v)
                    except (AttributeError, TypeError):
                        pass
        current_keys = set(target_mod.__dict__.keys())
        for k in current_keys:
            if k not in mod_snapshot:
                del target_mod.__dict__[k]
        target_mod.__dict__.update(mod_snapshot)

    return restore


def purge_test_modules() -> None:
    """
    Purge test modules from sys.modules so that subsequent test executions
    re-import test files fresh and bind directly to the mutated module state.
    """
    for k in list(sys.modules.keys()):
        if (
            k.startswith("tests.")
            or k.startswith("test_")
            or k == "tests"
            or ".test_" in k
            or "_test_" in k
        ):
            sys.modules.pop(k, None)
            continue
        mod = sys.modules.get(k)
        if mod is not None:
            f = getattr(mod, "__file__", "") or ""
            f_norm = f.replace("\\", "/").split("/")
            if "tests" in f_norm:
                sys.modules.pop(k, None)


def run_worker_daemon() -> None:
    """
    Persistent in-process evaluation worker daemon.
    Listens on stdin for JSON-encoded mutant evaluation requests, executes
    test selections in-memory via surgical module patching and pytest.main,
    and outputs line-delimited JSON results on stdout.
    """
    import importlib
    import io
    import tempfile
    from contextlib import redirect_stderr, redirect_stdout

    import pytest

    # Pre-compile / warm up core imports
    # Notify coordinator that worker is ready
    sys.stdout.write(json.dumps({"event": "ready", "pid": os.getpid()}) + "\n")
    sys.stdout.flush()

    with tempfile.TemporaryDirectory(prefix="agentv-worker-") as base_temp:
        while True:
            line = sys.stdin.readline()
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                cmd_data = json.loads(line)
            except Exception as parse_err:
                sys.stdout.write(
                    json.dumps({"event": "error", "error": f"JSON decode error: {parse_err}"})
                    + "\n"
                )
                sys.stdout.flush()
                continue

            cmd = cmd_data.get("cmd")
            if cmd == "ping":
                sys.stdout.write(json.dumps({"event": "pong"}) + "\n")
                sys.stdout.flush()
                continue
            elif cmd == "shutdown":
                sys.stdout.write(json.dumps({"event": "shutdown_ack"}) + "\n")
                sys.stdout.flush()
                break
            elif cmd == "evaluate":
                req_id = cmd_data.get("id")
                target_file_str = cmd_data.get("target_file", "")
                module_name = cmd_data.get("module_name", "")
                source = cmd_data.get("source", "")
                selection = cmd_data.get("selection", [])

                target_file = Path(target_file_str)

                # Purge previously imported test modules before evaluation
                purge_test_modules()

                try:
                    if module_name not in sys.modules:
                        importlib.import_module(module_name)
                    target_mod = sys.modules[module_name]
                except Exception as imp_err:
                    err_out = (
                        f"Import error for {module_name}: {imp_err}\nAGENTV_MUTATION_FAILURES=[]\n"
                    )
                    sys.stdout.write(
                        json.dumps(
                            {
                                "event": "result",
                                "id": req_id,
                                "returncode": 2,
                                "failures": [],
                                "stdout": err_out,
                                "stderr": str(imp_err),
                            }
                        )
                        + "\n"
                    )
                    sys.stdout.flush()
                    continue

                class FailureEvidence:
                    def __init__(self):
                        self.failures = []

                    def pytest_runtest_logreport(self, report):
                        if report.failed:
                            self.failures.append(dict(nodeid=report.nodeid, when=report.when))

                evidence = FailureEvidence()
                restore: Callable[[], None] | None = None
                captured_out = io.StringIO()
                captured_err = io.StringIO()
                exit_code = 1
                try:
                    restore = apply_mutant_to_module(target_mod, source, target_file)
                    pytest_args = list(selection) + [
                        "--rootdir",
                        str(BASE_DIR),
                        "--basetemp",
                        os.path.join(base_temp, "pytest"),
                    ]
                    with redirect_stdout(captured_out), redirect_stderr(captured_err):
                        exit_code = pytest.main(pytest_args, plugins=[evidence])
                except Exception as eval_err:
                    captured_err.write(f"Worker evaluation error: {eval_err}\n")
                    exit_code = 2
                finally:
                    if restore is not None:
                        try:
                            restore()
                        except Exception as rest_err:
                            captured_err.write(f"Worker restore error: {rest_err}\n")
                    # Purge test modules again after restore
                    purge_test_modules()

                out_str = captured_out.getvalue()
                out_str += f"\nAGENTV_MUTATION_FAILURES={json.dumps(evidence.failures)}\n"

                resp = {
                    "event": "result",
                    "id": req_id,
                    "returncode": int(exit_code),
                    "failures": evidence.failures,
                    "stdout": out_str,
                    "stderr": captured_err.getvalue(),
                }
                sys.stdout.write(json.dumps(resp) + "\n")
                sys.stdout.flush()
            else:
                sys.stdout.write(
                    json.dumps({"event": "error", "error": f"Unknown cmd: {cmd}"}) + "\n"
                )
                sys.stdout.flush()


class MutantWorkerClient:
    """
    Coordinator-side client managing one persistent worker daemon process.
    Uses stdin/stdout JSON streaming with timeout and death detection.
    """

    def __init__(self, worker_id: int, env: dict[str, str]):
        self.worker_id = worker_id
        runner_path = Path(__file__).resolve()
        self.proc = subprocess.Popen(
            [sys.executable, "-u", str(runner_path), "--worker-daemon"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            cwd=BASE_DIR,
            env=env,
        )
        self._stdout_queue: queue.Queue[str | None] = queue.Queue()
        self._reader_thread = threading.Thread(
            target=self._read_stdout, daemon=True, name=f"worker-{worker_id}-reader"
        )
        self._reader_thread.start()
        # Synchronize startup
        ready_line = self._readline(timeout=30.0)
        if not ready_line or '"ready"' not in ready_line:
            self.kill()
            raise RuntimeError(
                f"Worker daemon {worker_id} failed to initialize. Output: {ready_line}"
            )

    def _read_stdout(self) -> None:
        try:
            if self.proc.stdout is not None:
                for line in iter(self.proc.stdout.readline, ""):
                    self._stdout_queue.put(line)
        except Exception:
            pass
        finally:
            self._stdout_queue.put(None)

    def _readline(self, timeout: float) -> str | None:
        try:
            return self._stdout_queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def evaluate(
        self,
        target_file: Path,
        module_name: str,
        source: str,
        selection: list[str],
        timeout_seconds: float,
    ) -> subprocess.CompletedProcess[str]:
        if self.proc.poll() is not None:
            raise RuntimeError(
                f"Worker daemon {self.worker_id} has terminated (exit code {self.proc.returncode})"
            )

        req = {
            "cmd": "evaluate",
            "target_file": str(target_file),
            "module_name": module_name,
            "source": source,
            "selection": selection,
        }
        try:
            assert self.proc.stdin is not None
            self.proc.stdin.write(json.dumps(req) + "\n")
            self.proc.stdin.flush()
        except OSError as exc:
            raise RuntimeError(
                f"Failed to communicate with worker daemon {self.worker_id}: {exc}"
            ) from exc

        line = self._readline(timeout=timeout_seconds)
        if line is None:
            self.kill()
            raise subprocess.TimeoutExpired(cmd=selection, timeout=timeout_seconds)

        try:
            data = json.loads(line)
        except Exception as exc:
            raise RuntimeError(f"Worker daemon {self.worker_id} sent invalid JSON: {line}") from exc

        if data.get("event") != "result":
            raise RuntimeError(f"Worker daemon {self.worker_id} returned unexpected event: {data}")

        return subprocess.CompletedProcess(
            args=selection,
            returncode=data.get("returncode", 1),
            stdout=data.get("stdout", ""),
            stderr=data.get("stderr", ""),
        )

    def kill(self) -> None:
        try:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait(timeout=2.0)
        except Exception:
            pass
        finally:
            for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass


class MutantWorkerPool:
    """
    Coordinates a pool of persistent worker daemons, distributing in-memory
    mutant evaluations and rejuvenating failed or timed-out workers automatically.
    """

    def __init__(self, size: int, env: dict[str, str] | None = None):
        self.size = max(1, size)
        self.env = env or os.environ.copy()
        self.env["PYTHONPATH"] = f"{BASE_DIR}{os.pathsep}{self.env.get('PYTHONPATH', '')}"
        self._workers: queue.Queue[MutantWorkerClient] = queue.Queue()
        self._all_workers: list[MutantWorkerClient] = []
        self._lock = threading.Lock()
        self._closed = False
        self._worker_counter = 0

    def start(self) -> None:
        with self._lock:
            for _ in range(self.size):
                worker = self._spawn_worker()
                self._workers.put(worker)

    def _spawn_worker(self) -> MutantWorkerClient:
        self._worker_counter += 1
        worker = MutantWorkerClient(self._worker_counter, self.env)
        self._all_workers.append(worker)
        return worker

    def evaluate(
        self,
        target_file: Path,
        module_name: str,
        source: str,
        selection: list[str],
        timeout_seconds: float = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        if self._closed:
            raise RuntimeError("MutantWorkerPool is closed")

        try:
            worker = self._workers.get(timeout=timeout_seconds)
        except queue.Empty:
            raise subprocess.TimeoutExpired(cmd=selection, timeout=timeout_seconds) from None

        try:
            res = worker.evaluate(target_file, module_name, source, selection, timeout_seconds)
            self._workers.put(worker)
            return res
        except subprocess.TimeoutExpired:
            with self._lock:
                if not self._closed:
                    new_worker = self._spawn_worker()
                    self._workers.put(new_worker)
            raise
        except Exception:
            worker.kill()
            with self._lock:
                if not self._closed:
                    new_worker = self._spawn_worker()
                    self._workers.put(new_worker)
            raise

    def close(self) -> None:
        with self._lock:
            self._closed = True
            for w in self._all_workers:
                try:
                    w.kill()
                except Exception:
                    pass
            self._all_workers.clear()

    def __enter__(self) -> MutantWorkerPool:
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()


def evaluate_mutant(
    target_file: Path,
    mutant_source: str,
    tests: list[str],
    timeout_seconds: float = 30.0,
    original_bytes: bytes | None = None,
    scope: str = "",
    scope_test_selector: str | None = None,
    scoped_test_files: list[str] | None = None,
    test_name_to_file: dict[str, str] | None = None,
    killer_cache: dict[tuple[str, tuple[str, ...], str], str] | None = None,
    cache_lock: threading.Lock | None = None,
    module_timing: ModuleTiming | None = None,
    passed_controls: set[tuple[str, ...]] | None = None,
    diagnostics: list[dict[str, Any]] | None = None,
    matrix: MutantKillerMatrix | None = None,
    mp: MutationPoint | None = None,
    worker_pool: MutantWorkerPool | None = None,
) -> str:
    """
    Evaluates mutant using dynamic in-memory injection without mutating target_file on disk.
    Applies 3-phase cascading acceleration:
      1. Preserved Matrix / cached killer-test execution (stops in ~1 test if recorded)
      2. Targeted source-scope test execution (-k selector -x), when viable
      3. Fallback full module corpus execution (-x)
    Returns status: 'killed', 'survived', 'timeout', 'indeterminate', or
    'incompetent'. A timeout is retried serially by the module coordinator.
    """
    # 1. In-process AST syntax pre-check before touching disk or spawning subprocess
    try:
        compile(mutant_source, str(target_file), "exec")
    except (SyntaxError, ValueError, TypeError) as syntax_err:
        sys.stderr.write(f"      [Mutant] Incompetent AST syntax: {syntax_err}\n")
        return "incompetent"

    rel_path = target_file.resolve().relative_to(BASE_DIR)
    module_name = ".".join(rel_path.with_suffix("").parts)
    target_resolved = target_file.resolve()

    env = os.environ.copy()
    env["PYTHONPATH"] = f"{BASE_DIR}{os.pathsep}{env.get('PYTHONPATH', '')}"

    cache_key = _mutation_cache_key(module_name, tests, scope)

    def run_selection(source: str, selection: list[str], *, control: bool = False):
        if worker_pool is not None:
            result = worker_pool.evaluate(
                target_file=target_file,
                module_name=module_name,
                source=source,
                selection=selection,
                timeout_seconds=timeout_seconds,
            )
        else:
            loader = _make_loader_code(source, target_resolved, module_name, repr(selection))
            result = subprocess.run(
                [sys.executable, "-"],
                cwd=BASE_DIR,
                capture_output=True,
                input=loader,
                text=True,
                timeout=timeout_seconds,
                env=env,
            )
        if diagnostics is not None:
            diagnostics.append(
                {
                    "control": control,
                    "selection": selection,
                    "returncode": result.returncode,
                    "stdout": result.stdout,
                    "stderr": getattr(result, "stderr", ""),
                }
            )
        return result

    def confirm_kill(result, selection: list[str]) -> str:
        marker = "AGENTV_MUTATION_FAILURES="
        reports = [
            line[len(marker) :] for line in result.stdout.splitlines() if line.startswith(marker)
        ]
        try:
            failures = json.loads(reports[-1]) if reports else []
        except json.JSONDecodeError:
            return "indeterminate"
        if (
            not isinstance(failures, list)
            or not failures
            or any(not isinstance(row, dict) or row.get("when") != "call" for row in failures)
        ):
            # pytest exit 1 also covers setup/teardown failures. Those are not
            # evidence that a test detected the injected behavioral change.
            return "indeterminate"
        key = tuple(selection)
        if cache_lock:
            with cache_lock:
                controlled = passed_controls is not None and key in passed_controls
        else:
            controlled = passed_controls is not None and key in passed_controls
        if not controlled:
            original = (
                original_bytes.decode("utf-8")
                if original_bytes is not None
                else target_file.read_text(encoding="utf-8")
            )
            if run_selection(original, selection, control=True).returncode != 0:
                return "indeterminate"
            if passed_controls is not None:
                if cache_lock:
                    with cache_lock:
                        passed_controls.add(key)
                else:
                    passed_controls.add(key)
        elif diagnostics is not None:
            diagnostics.append({"control": True, "selection": selection, "reused": True})
        _extract_and_cache_killer(result.stdout, failures)
        return "killed"

    def _extract_and_cache_killer(
        output: str, failures: list[dict[str, Any]] | None = None
    ) -> None:
        extracted_file = None
        extracted_name = None
        extracted_nodeid = None
        if failures:
            for f in failures:
                nid = f.get("nodeid")
                if nid and "::" in nid:
                    extracted_nodeid = str(nid).strip().replace("\\", "/")
                    parts = extracted_nodeid.split("::")
                    extracted_file = parts[0]
                    extracted_name = parts[-1].split("[")[0]
                    break
        if not extracted_nodeid:
            m = re.search(r"FAILED\s+([^:\s]+)::([A-Za-z0-9_]+)", output)
            if m:
                extracted_file = m.group(1).strip().replace("\\", "/")
                extracted_name = m.group(2).strip()
                extracted_nodeid = f"{extracted_file}::{extracted_name}"
            else:
                m2 = re.search(r"FAILED\s+[^:]+::([A-Za-z0-9_]+)", output)
                if m2:
                    extracted_name = m2.group(1)
                    extracted_file = (
                        test_name_to_file.get(extracted_name, "") if test_name_to_file else ""
                    )
                    if extracted_file:
                        extracted_nodeid = f"{extracted_file}::{extracted_name}"

        if extracted_name:
            if extracted_file and test_name_to_file is not None:
                test_name_to_file[extracted_name] = extracted_file
            if matrix is not None and mp is not None and extracted_file:
                matrix.record_kill(
                    str(rel_path.as_posix()),
                    mp.scope,
                    mp.lineno,
                    mp.original,
                    mp.mutated,
                    extracted_file,
                    extracted_name,
                    extracted_nodeid or f"{extracted_file}::{extracted_name}",
                )
            if killer_cache is not None and scope and scope != "module":
                if cache_lock:
                    with cache_lock:
                        killer_cache[cache_key] = extracted_name
                else:
                    killer_cache[cache_key] = extracted_name

    try:
        # Phase 1: Try cached killer test from in-memory
        # Preserved Matrix first (fast-fail on 1 test)
        cached_killer_file = None
        cached_killer_name = None
        cached_nodeid = None
        if matrix is not None and mp is not None:
            cached_killer_file, cached_killer_name, cached_nodeid = matrix.get_killer_nodeid(
                str(rel_path.as_posix()), mp.scope, mp.lineno, mp.original, mp.mutated
            )
        if not cached_killer_name and killer_cache and scope:
            if cache_lock:
                with cache_lock:
                    cached_killer_name = killer_cache.get(cache_key)
            else:
                cached_killer_name = killer_cache.get(cache_key)

        if cached_nodeid or cached_killer_name:
            if module_timing is not None:
                module_timing.record_cache_hit()
            killer_file = cached_killer_file or (
                test_name_to_file.get(cached_killer_name) if test_name_to_file else None
            )
            target_nodeid = cached_nodeid or (
                f"{killer_file}::{cached_killer_name}"
                if killer_file and cached_killer_name
                else None
            )
            if target_nodeid:
                selection = [target_nodeid] + FAST_PYTEST_FLAGS + ["-x"]
            else:
                phase1_tests = [killer_file] if killer_file else (scoped_test_files or tests)
                fast_flags = FAST_PYTEST_FLAGS + ["-k", cached_killer_name, "-x"]
                selection = phase1_tests + fast_flags
            res = run_selection(mutant_source, selection)
            if _collected_no_tests(res.returncode):
                # Cached selectors can become stale as tests are renamed or
                # moved. They are an optimization, never kill evidence.
                if matrix is not None and mp is not None:
                    matrix.evict(
                        str(rel_path.as_posix()), mp.scope, mp.lineno, mp.original, mp.mutated
                    )
                if killer_cache is not None:
                    if cache_lock:
                        with cache_lock:
                            killer_cache.pop(cache_key, None)
                    else:
                        killer_cache.pop(cache_key, None)
            elif res.returncode == 1:
                return confirm_kill(res, selection)
            elif res.returncode != 0:
                return "indeterminate"

        # Phase 2: Scoped test filter.  The selector is vetted from the test
        # AST once per scope; never spawn an empty ``-k resolve_request`` probe.
        if scope_test_selector:
            phase2_tests = scoped_test_files if scoped_test_files else tests
            scoped_flags = FAST_PYTEST_FLAGS + ["-k", scope_test_selector, "-x"]
            selection = phase2_tests + scoped_flags
            res = run_selection(mutant_source, selection)
            if res.returncode == 1:
                return confirm_kill(res, selection)
            if res.returncode != 0 and not _collected_no_tests(res.returncode):
                return "indeterminate"

        # Phase 3: The complete configured corpus must pass before declaring
        # survival. Scoped files are only a fast path for finding a kill.
        if module_timing is not None:
            module_timing.record_full_corpus_fallback()
        fallback_tests = tests
        full_flags = FAST_PYTEST_FLAGS + ["-x"]
        selection = fallback_tests + full_flags
        res = run_selection(mutant_source, selection)
        if _collected_no_tests(res.returncode):
            sys.stderr.write(
                "      [Mutant] Full corpus collected no tests; mutation result is indeterminate.\n"
            )
            return "indeterminate"
        if res.returncode == 1:
            return confirm_kill(res, selection)
        if res.returncode != 0:
            return "indeterminate"
        return "survived"
    except subprocess.TimeoutExpired:
        return "timeout"
    except (SyntaxError, UnicodeDecodeError, OSError, ValueError) as err:
        sys.stderr.write(f"      [Mutant] Incompetent AST substitution: {err}\n")
        return "incompetent"


def verify_sentinel_preconditions(
    active_targets: list[Path] | None = None,
    *,
    workers: int = 1,
    no_cache: bool = False,
) -> tuple[dict[str, float], dict[Path, float]]:
    """
    Self-validating precondition checks executed before any mutation testing begins.

    Prevents silent failure modes:
      1. Missing test files referenced in MODULE_TEST_MAP or BASELINE_TESTS.
      2. Missing target module files.
      3. Failing un-mutated baseline tests or empty test collections.
      4. Dynamically scales per-module timeout to guarantee >= 2.0x headroom on any host.
    """
    import compileall
    import time

    targets_to_check = active_targets if active_targets is not None else list(TARGET_MODULES)
    print("\n1. Running Self-Validating Sentinel Precondition Checks...")
    print("   [Bytecode Warmup] Pre-compiling bytecode across target modules and tests...")
    warmup_files = {BASE_DIR / "tests" / "conftest.py", *targets_to_check}
    for target in targets_to_check:
        warmup_files.update(_test_source_path(selector) for selector in _tests_for_module(target))
    # Transitive imports compile normally. Avoid traversing every repository
    # test and runtime module just to prepare a selected target's control.
    for path in sorted(warmup_files):
        compileall.compile_file(str(path), quiet=1, force=False)

    # Check target modules existence
    for target in targets_to_check:
        if not target.exists():
            rel = target.relative_to(BASE_DIR)
            print(f"  [FAIL] Target module missing: {rel}")
            sys.exit(1)
        try:
            tree = ast.parse(target.read_text(encoding="utf-8"))
            available_scopes = discover_defined_scopes(tree)
        except (OSError, SyntaxError, UnicodeDecodeError) as exc:
            print(f"  [FAIL] Cannot inspect critical mutation target {target}: {exc}")
            sys.exit(1)
        missing_scopes = MODULE_SCOPE_MAP[target] - available_scopes
        if missing_scopes:
            print(
                f"  [FAIL] Critical mutation scopes missing from {target.name}: "
                f"{sorted(missing_scopes)}"
            )
            sys.exit(1)
        selected_points = [
            point
            for point in discover_mutation_points(
                target.read_text(encoding="utf-8"), _annotation_line_numbers(tree)
            )
            if point.scope in MODULE_SCOPE_MAP[target]
        ]
        configuration = next(item for item in CRITICAL_MUTATION_TARGETS if item.path == target)
        excluded = MODULE_EXCLUDED_MUTATIONS[target]
        reasons = configuration.exclusion_reasons or {}
        available_points = {
            (point.scope, point.lineno, point.original, point.mutated) for point in selected_points
        }
        if set(reasons) != excluded or excluded - available_points or not all(reasons.values()):
            print(f"  [FAIL] Unreviewed or stale mutation exclusions for {target.name}")
            sys.exit(1)
        if excluded:
            print(f"   [Reviewed exclusions] {target.name}: {len(excluded)} explicit exclusions")
        selected_points = [
            point
            for point in selected_points
            if (point.scope, point.lineno, point.original, point.mutated) not in excluded
        ]
        present_families = {mutation_operator_family(point) for point in selected_points}
        missing_families = MODULE_REQUIRED_OPERATOR_FAMILIES[target] - present_families
        if missing_families:
            print(
                f"  [FAIL] Critical mutation families missing from {target.name}: "
                f"{sorted(missing_families)}"
            )
            sys.exit(1)

    # Check test file existence
    all_test_paths = set(BASELINE_TESTS) if active_targets is None else set()
    for target in targets_to_check:
        all_test_paths.update(MODULE_TEST_MAP.get(target, ()))

    for test_path in all_test_paths:
        full_path = _test_source_path(test_path)
        if not full_path.exists():
            print(f"  [FAIL] Configured test file missing: {test_path}")
            sys.exit(1)

    # Explicit source-scope mappings are executable configuration, not best
    # effort hints.  Fail before mutation fan-out if a renamed test would turn
    # a critical boundary back into an expensive and less precise fallback.
    for target in targets_to_check:
        scope_map = MODULE_SCOPE_TEST_MAP.get(target, {})
        declared_names = _declared_test_names(_tests_for_module(target))
        for scope, test_names in scope_map.items():
            unknown_names = set(test_names) - declared_names
            if unknown_names:
                print(
                    f"  [FAIL] Critical selector mapping for {target.name}:{scope} "
                    f"references missing tests: {sorted(unknown_names)}"
                )
                sys.exit(1)

    # Prove each unmodified target through the same loader used for mutants.
    # A native import baseline cannot detect loader-induced collection failures.
    # Concurrency is bounded by workers to saturate host CPUs without thrashing.
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{BASE_DIR}{os.pathsep}{env.get('PYTHONPATH', '')}"
    module_timeouts: dict[str, float] = {}
    baseline_durations: dict[Path, float] = {}
    baseline_cache = _load_baseline_cache()
    corpus_groups = [(tuple(_tests_for_module(target)), [target]) for target in targets_to_check]

    def _execute_baseline_control(
        group: tuple[tuple[str, ...], list[Path]],
    ) -> tuple[tuple[str, ...], list[Path], float, subprocess.CompletedProcess]:
        tests, targets = group
        args_str = repr(list(tests) + FAST_PYTEST_FLAGS)
        target = targets[0]
        module_name = ".".join(target.relative_to(BASE_DIR).with_suffix("").parts)
        py_code = _make_loader_code(
            target.read_text(encoding="utf-8"), target, module_name, args_str
        )
        cmd = [sys.executable, "-"]
        t0 = time.monotonic()
        res = subprocess.run(
            cmd, input=py_code, cwd=BASE_DIR, capture_output=True, text=True, env=env
        )
        elapsed = time.monotonic() - t0
        return tests, targets, elapsed, res

    baseline_workers = max(1, min(workers, len(corpus_groups)))
    if baseline_workers > 1:
        print(
            f"   [Concurrent Baselines] Validating {len(corpus_groups)} corpus groups "
            f"with {baseline_workers} concurrent workers..."
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=baseline_workers) as pool:
        futures = [pool.submit(_execute_baseline_control, group) for group in corpus_groups]
        for fut in concurrent.futures.as_completed(futures):
            tests, targets, elapsed, res = fut.result()
            if res.returncode != 0:
                names = ", ".join(target.name for target in targets)
                print(f"  [FAIL] Baseline test suite for '{names}' failed or collected no tests!")
                print(f"         Command output:\n{res.stdout}\n{res.stderr}")
                sys.exit(1)

            cache_key = _baseline_cache_key(tests, tuple(targets))
            baseline_cache[cache_key] = {
                "duration_seconds": elapsed,
                "tests": list(tests),
                "targets": [target.relative_to(BASE_DIR).as_posix() for target in targets],
            }
            status = "verified"

            print(
                f"   [Baseline {status}] corpus={', '.join(tests)} "
                f"targets={', '.join(target.name for target in targets)}"
            )
            for target in targets:
                module_name = target.name
                dynamic_timeout = max(MUTANT_TIMEOUT_SECONDS, min(300.0, elapsed * 3.0))
                module_timeouts[module_name] = dynamic_timeout
                baseline_durations[target] = elapsed
                headroom = dynamic_timeout / elapsed if elapsed > 0 else 999.0
                print(
                    f"   • Module '{module_name}' baseline: {elapsed:.2f}s "
                    f"(Timeout: {dynamic_timeout:.1f}s, Headroom: {headroom:.2f}x)"
                )

    _write_baseline_cache(baseline_cache)
    print("  [OK] Precondition checks PASSED cleanly.\n")
    return module_timeouts, baseline_durations


class _TargetEvaluationContext:
    """Pre-computed evaluation state and sampled points for a single target module."""

    def __init__(
        self,
        target: Path,
        args: Any,
        module_timeouts: dict[str, float],
        baseline_seconds: float,
        shared_killer_cache: dict[tuple[str, tuple[str, ...], str], str] | None = None,
        cache_lock: threading.Lock | None = None,
        shared_passed_controls: set[tuple[str, ...]] | None = None,
    ):
        self.target = target
        self.rel_path = target.relative_to(BASE_DIR)
        self.module_name = target.name
        self.tests = _tests_for_module(target)
        self.test_name_to_file = _map_test_names_to_files(self.tests)
        self.declared_test_names = set(self.test_name_to_file.keys())
        self.timeout_sec = module_timeouts.get(self.module_name, MUTANT_TIMEOUT_SECONDS)

        self.original_bytes = target.read_bytes()
        self.original_source = target.read_text(encoding="utf-8")
        self.source_lines = [line + "\n" for line in self.original_source.splitlines()]

        try:
            tree = ast.parse(self.original_source)
        except (SyntaxError, ValueError, TypeError) as exc:
            print(f"  [FAIL] Failed to parse AST for {self.rel_path}: {exc}")
            sys.exit(1)

        annotation_lines = _annotation_line_numbers(tree)
        all_points = discover_mutation_points(self.original_source, annotation_lines)
        selected_scopes = MODULE_SCOPE_MAP.get(target, frozenset())
        required_families = MODULE_REQUIRED_OPERATOR_FAMILIES.get(target, frozenset())
        eligible_families = (
            MODULE_ELIGIBLE_OPERATOR_FAMILIES[target]
            or required_families
            or HIGH_IMPACT_OPERATOR_FAMILIES
        )
        scoped_points = [
            point
            for point in all_points
            if point.scope in selected_scopes
            and mutation_operator_family(point) in eligible_families
            and (point.scope, point.lineno, point.original, point.mutated)
            not in MODULE_EXCLUDED_MUTATIONS[target]
        ]
        num_points = len(scoped_points)
        competent_points = [p for p in scoped_points if not p.is_incompetent]
        num_competent = len(competent_points)

        is_full = getattr(args, "full", False)
        seed = getattr(args, "seed", None)
        if is_full:
            sampled = scoped_points
            print(
                f"   • Module: {self.rel_path} ({num_points} critical-surface mutation points, "
                "evaluating ALL 100%)"
            )
        else:
            max_mutants = min(num_competent, 15)
            rng = random.Random(seed) if seed is not None else random.Random()
            sampled = (
                rng.sample(competent_points, max_mutants)
                if num_competent > max_mutants
                else list(competent_points)
            )
            sampled.sort(key=lambda p: (p.lineno, p.col_offset))
            seed_info = f" [seed={seed}]" if seed is not None else ""
            print(
                f"   • Module: {self.rel_path} ({num_points} total, "
                f"{num_competent} runtime-effective, "
                f"randomly sampled {len(sampled)}{seed_info})"
            )

        for p in sampled:
            p.target = target
            p.scope_key = f"{self.module_name}:{p.scope}"

        self.sampled = sampled
        self.timing = ModuleTiming(baseline_seconds=baseline_seconds)
        self.passed_controls: set[tuple[str, ...]] = (
            shared_passed_controls if shared_passed_controls is not None else set()
        )


def _evaluate_contexts(
    contexts: list[_TargetEvaluationContext],
    args: Any,
    shared_killer_cache: dict[tuple[str, tuple[str, ...], str], str] | None = None,
    cache_lock: threading.Lock | None = None,
    matrix: MutantKillerMatrix | None = None,
    worker_pool: MutantWorkerPool | None = None,
) -> list[tuple[int, int, int, int, int, list[dict], ModuleTiming]]:
    """
    Evaluates mutants across one or more target contexts concurrently using a global
    work-stealing mutant pool so workers never stall between modules.
    """
    if not contexts:
        return []

    target_map = {ctx.target: ctx for ctx in contexts}
    all_sampled = [p for ctx in contexts for p in ctx.sampled]
    num_workers = max(1, getattr(args, "workers", 1))
    progress = _MutationProgress(len(all_sampled), num_workers)

    target_start_times: dict[Path, float] = {ctx.target: time.monotonic() for ctx in contexts}
    target_end_times: dict[Path, float] = {ctx.target: time.monotonic() for ctx in contexts}

    def _eval_one(mp: MutationPoint) -> tuple[str, str, MutationPoint]:
        target = getattr(mp, "target", None)
        ctx = target_map.get(target, contexts[0])
        if mp.is_incompetent:
            return "incompetent", f"{mp.description}  (annotation-only, no runtime effect)", mp

        mutant_source = _apply_surgical_mutation(ctx.source_lines, mp)
        if mutant_source is None:
            desc = (
                f"{mp.description}  "
                f"(token not locatable at col {mp.col_offset} on line {mp.lineno})"
            )
            return "incompetent", desc, mp

        scoped_files = _scoped_test_files(ctx.target, mp.scope, ctx.test_name_to_file, ctx.tests)
        diagnostics: list[dict[str, Any]] = []
        status = evaluate_mutant(
            ctx.target,
            mutant_source,
            ctx.tests,
            timeout_seconds=ctx.timeout_sec,
            original_bytes=ctx.original_bytes,
            scope=mp.scope,
            scope_test_selector=_scope_test_selector(ctx.target, mp.scope, ctx.declared_test_names),
            scoped_test_files=scoped_files,
            test_name_to_file=ctx.test_name_to_file,
            killer_cache=shared_killer_cache,
            cache_lock=cache_lock,
            module_timing=ctx.timing,
            passed_controls=ctx.passed_controls,
            diagnostics=diagnostics,
            matrix=matrix,
            mp=mp,
            worker_pool=worker_pool,
        )
        target_end_times[ctx.target] = time.monotonic()
        diagnostic_dir = REPORT_DIR / "mutation_diagnostics"
        diagnostic_dir.mkdir(parents=True, exist_ok=True)
        source_hash = hashlib.sha3_256(mutant_source.encode("utf-8")).hexdigest()
        (diagnostic_dir / f"{ctx.target.stem}-{source_hash}.json").write_text(
            json.dumps(
                {
                    "module": ctx.rel_path.as_posix(),
                    "mutation": mp.description,
                    "source_hash": source_hash,
                    "original_source_hash": hashlib.sha3_256(ctx.original_bytes).hexdigest(),
                    "status": status,
                    "python": sys.version,
                    "platform": sys.platform,
                    "phases": diagnostics,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        return status, mp.description, mp

    progress.start()
    evaluations = _evaluate_primed_scopes(
        all_sampled,
        _eval_one,
        num_workers,
        lambda result: progress.report(result[0], f"{result[2].scope}: {result[1]}"),
        progress.heartbeat,
    )
    progress.close()

    # Timeout retries run only after every parallel worker has completed so
    # the retry is serial and free of mutant-level resource contention.
    final_evaluations: list[tuple[str, str, MutationPoint]] = []
    for status, desc, mp in evaluations:
        if status == "timeout":
            t = getattr(mp, "target", None)
            ctx = target_map.get(t, contexts[0])
            print(f"      [RETRY SERIAL]   [{ctx.rel_path.as_posix()}] {desc}", flush=True)
            ctx.timing.record_timeout_retry()
            status, desc, mp = _eval_one(mp)
        final_evaluations.append((status, desc, mp))

    # Partition evaluations back into their per-target contexts
    results_by_target: dict[Path, list[tuple[str, str, MutationPoint]]] = {
        ctx.target: [] for ctx in contexts
    }
    for item in final_evaluations:
        t = getattr(item[2], "target", None)
        target_key = t if t in results_by_target else contexts[0].target
        results_by_target[target_key].append(item)

    module_results: list[tuple[int, int, int, int, int, list[dict], ModuleTiming]] = []
    for ctx in contexts:
        k = 0
        s = 0
        t = 0
        ind = 0
        inc = 0
        records: list[dict] = []
        for status, desc, mp in results_by_target[ctx.target]:
            if status == "killed":
                k += 1
                icon = "[KILLED]"
            elif status == "timeout":
                t += 1
                icon = "[TIMEOUT]"
            elif status == "survived":
                s += 1
                icon = "[SURVIVED]"
            elif status == "indeterminate":
                ind += 1
                icon = "[INDETERMINATE]"
            else:
                inc += 1
                icon = "[INCOMPETENT]"

            records.append(
                {"module": str(ctx.rel_path), "mutation": mp.description, "status": status}
            )
            print(f"      {icon:15s} [{ctx.rel_path.as_posix()}] {desc}", flush=True)

        ctx.timing.mutant_seconds = max(
            0.01, target_end_times[ctx.target] - target_start_times[ctx.target]
        )
        print(
            f"   [Module complete] {ctx.rel_path.as_posix()}: "
            f"execution={format_sentinel_duration(ctx.timing.mutant_seconds)}, "
            f"baseline={format_sentinel_duration(ctx.timing.baseline_seconds)}",
            flush=True,
        )
        module_results.append((k, s, t, ind, inc, records, ctx.timing))

    return module_results


def _evaluate_target_module(
    target: Path,
    args: Any,
    module_timeouts: dict[str, float],
    baseline_seconds: float,
    shared_killer_cache: dict[tuple[str, tuple[str, ...], str], str] | None = None,
    cache_lock: threading.Lock | None = None,
    matrix: MutantKillerMatrix | None = None,
    worker_pool: MutantWorkerPool | None = None,
) -> tuple[int, int, int, int, int, list[dict], ModuleTiming]:
    """
    Evaluates mutants for a single target module using mutant-level concurrency.
    Returns: (killed, survived, timeout, indeterminate, incompetent, mutant_records, timing)
    """
    ctx = _TargetEvaluationContext(
        target, args, module_timeouts, baseline_seconds, shared_killer_cache, cache_lock
    )
    return _evaluate_contexts(
        [ctx], args, shared_killer_cache, cache_lock, matrix=matrix, worker_pool=worker_pool
    )[0]


def assert_sources_unchanged(sources: Mapping[Path, bytes]) -> None:
    """Report edits and invalidate only consequential changes to validation inputs."""
    changed = []
    for path, expected in sources.items():
        try:
            current = path.read_bytes()
        except OSError as error:
            print(f"  [Input changed] {path}: cannot read file: {error}", flush=True)
            changed.append(str(path))
            continue
        if current == expected:
            continue
        before = expected.decode("utf-8-sig", errors="replace")
        after = current.decode("utf-8-sig", errors="replace")
        reason = "validation behavior changed"
        consequential = True
        if path.resolve() == Path(__file__).resolve():
            consequential = False
            reason = "runner already loaded in memory; disk edit does not replace running code"
        elif before.replace("\r\n", "\n") == after.replace("\r\n", "\n"):
            consequential = False
            reason = "encoding marker or line endings only"
        elif path.suffix == ".py":
            try:
                consequential = ast.dump(ast.parse(before)) != ast.dump(ast.parse(after))
                if not consequential:
                    reason = "Python syntax tree unchanged (formatting/comments only)"
            except (SyntaxError, ValueError):
                reason = "Python input no longer parses or cannot be compared"
        elif path.suffix == ".toml":
            import tomllib

            try:
                consequential = tomllib.loads(before) != tomllib.loads(after)
                if not consequential:
                    reason = "TOML configuration values unchanged"
            except tomllib.TOMLDecodeError:
                reason = "TOML input no longer parses or cannot be compared"
        print(f"  [Input changed] {path}: {reason}", flush=True)
        diff = "".join(
            difflib.unified_diff(
                before.splitlines(keepends=True),
                after.splitlines(keepends=True),
                fromfile=f"{path} (run start)",
                tofile=f"{path} (current)",
            )
        )
        if diff:
            print(diff, flush=True)
        if consequential:
            changed.append(str(path))
    if changed:
        raise RuntimeError(
            "MutationSourceChanged: validation inputs changed; workspace edits preserved: "
            + ", ".join(changed)
        )


def snapshot_validation_inputs(active_targets: list[Path]) -> dict[Path, bytes]:
    """Track only the selected targets, their test files, and shared configuration."""
    inputs = set(active_targets)
    inputs.update(
        _test_source_path(selector)
        for target in active_targets
        for selector in _tests_for_module(target)
    )
    inputs.update(
        {Path(__file__).resolve(), BASE_DIR / "pyproject.toml", BASE_DIR / "tests" / "conftest.py"}
    )
    return {path: path.read_bytes() for path in inputs if path.is_file()}


def run_mutation_sentinel() -> None:
    """Executes full or sampled mutation scoring lifecycle across critical verification modules."""
    import argparse

    started_at = time.monotonic()

    parser = argparse.ArgumentParser(description="Industrial Mutation Testing Sentinel")
    parser.add_argument(
        "--full",
        action="store_true",
        help="Evaluate 100%% of discovered mutation points (Nightly/Release CI mode).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Optional RNG seed for reproducible random sampling in non-full mode.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="Number of concurrent mutant evaluations within each module (default: 1).",
    )
    parser.add_argument(
        "--target",
        type=str,
        default=None,
        help="Optional module name or path substring to filter targets (e.g. evidence_graph.py).",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Do not load or persist the mutant killer cache.",
    )
    parser.add_argument(
        "--matrix-file",
        type=str,
        default=None,
        help="Path to external preserved mutant-to-test matrix JSON file.",
    )
    parser.add_argument(
        "--no-matrix",
        action="store_true",
        help="Do not load or update the external mutant-to-test preserved matrix.",
    )
    parser.add_argument(
        "--strict-control",
        action="store_true",
        help="Force running control execution for every mutant kill even if proven in baseline.",
    )
    parser.add_argument(
        "--no-daemon",
        action="store_true",
        help="Disable worker daemon pool and execute each mutant in a fresh subprocess.",
    )
    args = parser.parse_args()

    seed_suffix = f", seed={args.seed}" if args.seed is not None else ""
    worker_suffix = f", workers={args.workers}" if args.workers > 1 else ""
    mode_label = (
        "FULL POPULATION"
        if args.full
        else f"RANDOMLY SAMPLED (max 15/module{seed_suffix}{worker_suffix})"
    )

    print("=" * 80)
    print(f"=== INDUSTRIAL MUTATION TESTING SENTINEL & ASSURANCE PIPELINE ({mode_label}) ===")
    # Keep validation and its shared reports isolated from concurrent runners.
    lock_file = BASE_DIR / ".mutation_testing.lock"
    import os

    if lock_file.exists():
        try:
            old_pid = int(lock_file.read_text(encoding="utf-8").strip())
            # Check if process is still running
            import ctypes

            kernel32 = getattr(ctypes, "windll", None)
            is_running = False
            if os.name == "nt" and kernel32:
                # Windows check
                PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
                handle = kernel32.kernel32.OpenProcess(
                    PROCESS_QUERY_LIMITED_INFORMATION, False, old_pid
                )
                if handle:
                    kernel32.kernel32.CloseHandle(handle)
                    is_running = True
            elif os.name != "nt":
                try:
                    os.kill(old_pid, 0)
                    is_running = True
                except OSError:
                    is_running = False
            if is_running:
                print(
                    f"  [FAIL] Another mutation testing runner is actively running (PID {old_pid})!"
                )
                sys.exit(1)
        except (ValueError, OSError) as read_err:
            sys.stderr.write(f"  [Warn] Failed to inspect existing lock file: {read_err}\n")
        try:
            lock_file.unlink(missing_ok=True)
        except OSError as unlink_err:
            sys.stderr.write(f"  [Warn] Failed to unlink lock file: {unlink_err}\n")

    try:
        lock_file.write_text(str(os.getpid()), encoding="utf-8")
    except OSError as lock_err:
        sys.stderr.write(f"  [Warn] Could not write lock file: {lock_err}\n")

    import atexit
    import signal

    def cleanup_runner_lock():
        try:
            if lock_file.exists() and lock_file.read_text(encoding="utf-8").strip() == str(
                os.getpid()
            ):
                lock_file.unlink()
        except OSError as lock_err:
            sys.stderr.write(f"  [Warn] Failed to remove lock file on exit: {lock_err}\n")

    def signal_handler(signum, frame):
        cleanup_runner_lock()
        if "worker_pool" in locals() and worker_pool is not None:
            try:
                worker_pool.close()
            except Exception:
                pass
        os._exit(128 + signum if isinstance(signum, int) else 1)

    atexit.register(cleanup_runner_lock)
    for sig in (
        getattr(signal, "SIGINT", None),
        getattr(signal, "SIGTERM", None),
        getattr(signal, "SIGBREAK", None),
    ):
        if sig is not None:
            try:
                signal.signal(sig, signal_handler)
            except (ValueError, OSError) as sig_err:
                sys.stderr.write(
                    f"  [Warn] Could not register signal handler for {sig}: {sig_err}\n"
                )

    if args.target:
        target_filters = [f.strip().lower() for f in args.target.split(",") if f.strip()]
        active_targets = [
            t
            for t in TARGET_MODULES
            if any(f in t.name.lower() or f in str(t).lower() for f in target_filters)
        ]
        if not active_targets:
            print(f"  [FAIL] No target modules matched filter: {args.target}")
            sys.exit(1)
    else:
        active_targets = list(TARGET_MODULES)

    pristine_sources = snapshot_validation_inputs(active_targets)

    # 1. Self-Validating Precondition Verification
    module_timeouts, baseline_durations = verify_sentinel_preconditions(
        active_targets, workers=args.workers, no_cache=getattr(args, "no_cache", False)
    )

    # 2. Mutation Discovery & Testing
    total_killed = 0
    total_survived = 0
    total_timeout = 0
    total_indeterminate = 0
    total_skipped = 0
    total_incompetent = 0
    mutant_records: list[dict] = []
    module_timings: list[tuple[Path, ModuleTiming]] = []

    shared_killer_cache: dict[tuple[str, tuple[str, ...], str], str] = (
        {} if getattr(args, "no_cache", False) else _load_killer_cache()
    )
    cache_lock = threading.Lock()
    if shared_killer_cache:
        print(
            f"   [Killer Cache] Loaded {len(shared_killer_cache)} "
            "pre-computed killer test mappings."
        )

    matrix_file_path = Path(args.matrix_file) if args.matrix_file else MUTANT_MATRIX_PATH
    if args.no_matrix:
        matrix = None
    else:
        matrix = MutantKillerMatrix.load(matrix_file_path)
        matrix.seed_from_targets(CRITICAL_MUTATION_TARGETS)
        print(
            f"   [Preserved Matrix] Loaded external matrix: {matrix_file_path.name} "
            f"({len(matrix.mutants)} exact mutant mappings, {len(matrix.scopes)} scope targets)"
        )

    try:
        shared_passed_controls: set[tuple[str, ...]] = set()
        if matrix is not None and not getattr(args, "strict_control", False):
            for target in active_targets:
                if target in baseline_durations:
                    rel_str = str(target.relative_to(BASE_DIR).as_posix())
                    target_nodeids: set[str] = set()
                    for mkey, mentry in matrix.mutants.items():
                        if mkey.startswith(rel_str + "::"):
                            nid = mentry.get("nodeid") or (
                                f"{mentry.get('test_file')}::{mentry.get('test_name')}"
                                if mentry.get("test_file") and mentry.get("test_name")
                                else None
                            )
                            if nid:
                                target_nodeids.add(nid)
                    for skey, sentry in matrix.scopes.items():
                        if skey.startswith(rel_str + "::"):
                            nid = sentry.get("nodeid") or (
                                f"{sentry.get('test_file')}::{sentry.get('test_name')}"
                                if sentry.get("test_file") and sentry.get("test_name")
                                else None
                            )
                            if nid:
                                target_nodeids.add(nid)
                    for nid in target_nodeids:
                        shared_passed_controls.add(tuple([nid] + FAST_PYTEST_FLAGS + ["-x"]))
                        parts = nid.split("::")
                        if len(parts) >= 2:
                            shared_passed_controls.add(
                                tuple([parts[0]] + FAST_PYTEST_FLAGS + ["-k", parts[-1], "-x"])
                            )
            if shared_passed_controls:
                print(
                    f"   [Control Deduplication] Pre-seeded {len(shared_passed_controls)} "
                    "baseline-verified killer controls."
                )

        print(f"2. Mutating Verification Modules & Scoring Test Suite ({mode_label})...")
        use_pool = not getattr(args, "no_daemon", False)
        worker_pool: MutantWorkerPool | None = None
        if use_pool:
            pool_size = max(1, getattr(args, "workers", 1))
            print(
                f"   [Worker Pool] Initializing {pool_size} persistent evaluation worker daemons..."
            )
            worker_pool = MutantWorkerPool(size=pool_size)
            worker_pool.start()
            print(f"   [Worker Pool] {pool_size} worker daemons warm and ready.")

        contexts = [
            _TargetEvaluationContext(
                target,
                args,
                module_timeouts,
                baseline_durations[target],
                shared_killer_cache,
                cache_lock,
                shared_passed_controls=shared_passed_controls,
            )
            for target in active_targets
        ]
        results = _evaluate_contexts(
            contexts,
            args,
            shared_killer_cache,
            cache_lock,
            matrix=matrix,
            worker_pool=worker_pool,
        )
        for target, (k, s, t, ind, inc, recs, timing) in zip(active_targets, results, strict=False):
            total_killed += k
            total_survived += s
            total_timeout += t
            total_indeterminate += ind
            total_incompetent += inc
            mutant_records.extend(recs)
            module_timings.append((target, timing))
    finally:
        if "worker_pool" in locals() and worker_pool is not None:
            worker_pool.close()
        try:
            assert_sources_unchanged(pristine_sources)
        finally:
            if matrix is not None:
                matrix.save()
            if not getattr(args, "no_cache", False):
                with cache_lock:
                    _write_killer_cache(shared_killer_cache)
            cleanup_runner_lock()

    # 3. Calculate Refined Mutation Metrics
    # Denominator excludes incompetent mutants (annotation-only, no runtime effect).
    total_valid_mutants = total_killed + total_survived + total_timeout + total_indeterminate
    definitive_denom = total_killed + total_survived

    kill_rate_pct = (total_killed / definitive_denom * 100.0) if definitive_denom > 0 else 0.0
    timeout_rate_pct = (total_timeout / total_valid_mutants * 100.0) if total_valid_mutants else 0.0
    duration_seconds = time.monotonic() - started_at
    duration_display = format_sentinel_duration(duration_seconds)

    print("\n" + "=" * 80)
    print(f"=== MUTATION TESTING FINAL SCORECARD ({mode_label}) ===")
    print("=" * 80)
    print(f"  • Execution Mode:           {mode_label}")
    print(f"  • Sentinel Duration:        {duration_display}")
    print(f"  • Total Mutants Evaluated:  {total_valid_mutants + total_skipped}")
    print(f"  • Killed:                   {total_killed}")
    print(f"  • Timeout:                  {total_timeout}")
    print(f"  • Indeterminate:            {total_indeterminate}")
    print(f"  • Survived:                 {total_survived}")
    print(f"  • Incompetent (Annotation): {total_incompetent}")
    print(f"  • Mutation Kill Rate:       {kill_rate_pct:.2f}% (Killed / Evaluated)")
    print(f"  • Timeout Rate:             {timeout_rate_pct:.2f}% (Timeout / Evaluated)")
    print(f"  • Definitive Kill Rate:     {kill_rate_pct:.2f}% (Target: 100.00%)")
    print("=" * 80)

    print("  Per-module timing:")
    for target, timing in module_timings:
        print(
            f"    - {target.relative_to(BASE_DIR).as_posix()}: "
            f"baseline={format_sentinel_duration(timing.baseline_seconds)}, "
            f"mutants={format_sentinel_duration(timing.mutant_seconds)}, "
            f"full-fallbacks={timing.full_corpus_fallbacks}, "
            f"cache-hits={timing.cache_hits}, retries={timing.timeout_retries}"
        )

    # 4. Generate Diligence Artifact
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    target_modules_report = "\n".join(
        f"{idx}. `{target.relative_to(BASE_DIR).as_posix()}`"
        for idx, target in enumerate(TARGET_MODULES, 1)
    )
    report_md = f"""# Mutation Testing Diligence Scorecard

Enterprise verification assurance scorecard generated by surgical AST mutation analysis.

## Summary Metrics

| Metric | Value |
| :--- | :--- |
| **Execution Mode** | **{mode_label}** |
| **Sentinel Duration** | **{duration_display}** |
| **Definitive Kill Rate** | **{kill_rate_pct:.2f}%** |
| **Timeout Rate** | **{timeout_rate_pct:.2f}%** |
| **Minimum Required Target** | **100.00%** |
| **Evaluation Baseline** | **PASSED (Green)** |
| **Killed Mutants** | **{total_killed}** |
| **Timeout Mutants** | **{total_timeout}** |
| **Indeterminate Mutants** | **{total_indeterminate}** |
| **Survived Mutants** | **{total_survived}** |
| **Incompetent Mutants** | **{total_incompetent}** |
| **Total Mutants Evaluated** | **{total_valid_mutants}** |

## Scoring Methodology

- **Mutation Strategy**: Surgical line substitution — targeted token replacement at AST
  coordinates; non-mutated lines preserved 100% byte-for-byte.
- **Metric Definitions**:
  - `Definitive Kill Rate = Killed / (Killed + Survived)`
  - `Timeout Rate = Timeout / (Killed + Survived + Timeout + Indeterminate)`
  - A timeout is retried serially and remains non-passing if unresolved.
  - A no-tests-collected result is indeterminate; it is never kill evidence.
  - Collection and pytest infrastructure errors are indeterminate, not kills.
  - Each unmodified target must pass through the same injection loader first.

## Target Modules Evaluated

{target_modules_report}

## Per-Module Timing

| Module | Baseline | Mutant Evaluation | Full Fallbacks | Cache Hits | Retries |
| :--- | ---: | ---: | ---: | ---: | ---: |
"""
    for target, timing in module_timings:
        report_md += (
            f"| `{target.relative_to(BASE_DIR).as_posix()}` | "
            f"{format_sentinel_duration(timing.baseline_seconds)} | "
            f"{format_sentinel_duration(timing.mutant_seconds)} | "
            f"{timing.full_corpus_fallbacks} | {timing.cache_hits} | {timing.timeout_retries} |\n"
        )

    report_md += "\n## Reviewed equivalent and non-binding exclusions\n\n"
    report_md += "| Module | Excluded mutation | Reason |\n| :--- | :--- | :--- |\n"
    for configuration in CRITICAL_MUTATION_TARGETS:
        if configuration.path not in active_targets:
            continue
        for point, reason in (configuration.exclusion_reasons or {}).items():
            scope, line, original, replacement = point
            report_md += (
                f"| `{configuration.path.relative_to(BASE_DIR).as_posix()}` | "
                f"`{scope}:{line} {original} -> {replacement}` | {reason} |\n"
            )

    report_md += """

## Detailed Mutation Log

| Module | Mutation Description | Status |
| :--- | :--- | :--- |
"""
    for rec in mutant_records:
        if rec["status"] == "incompetent":
            status_str = "INCOMPETENT (annotation-only or not locatable)"
        elif rec["status"] == "killed":
            status_str = "PASSED (Killed)"
        elif rec["status"] == "timeout":
            status_str = "FAILED (Unresolved timeout)"
        elif rec["status"] == "indeterminate":
            status_str = "FAILED (Indeterminate)"
        else:
            status_str = "FAILED (Survived)"
        report_md += f"| `{rec['module']}` | `{rec['mutation']}` | {status_str} |\n"

    REPORT_PATH.write_text(report_md, encoding="utf-8")
    try:
        rel_report = REPORT_PATH.relative_to(BASE_DIR)
    except ValueError:
        rel_report = REPORT_PATH
    print(f"\n[Diligence Artifact] Generated mutation scorecard report at: {rel_report}")

    # 5. Enforce a deterministic 100% mutation gate. A timeout or indeterminate
    # result is not evidence that a test detected the mutant.
    if total_survived or total_timeout or total_indeterminate or kill_rate_pct < 100.0:
        print(
            f"\n[FAIL] Mutation gate failed: kill_rate={kill_rate_pct:.2f}%, "
            f"survived={total_survived}, timeout={total_timeout}, "
            f"indeterminate={total_indeterminate}."
        )
        sys.exit(1)
    else:
        print(f"\n[OK] Definitive kill rate {kill_rate_pct:.2f}% meets the 100.00% gate.")


if __name__ == "__main__":
    if "--worker-daemon" in sys.argv:
        run_worker_daemon()
    else:
        run_mutation_sentinel()
