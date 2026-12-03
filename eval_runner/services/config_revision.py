"""
eval_runner.services.config_revision
Authoritative Server-Side Configuration Revision Consumption and Observation Provider (v2.0.0).

Provides generic, server-side configuration-revision lifecycle governance:
  1. Accepts immutable desired fingerprints and derives target scope strictly from server context.
  2. Tracks separate, durable states:
     PROVIDER_ACCEPTED, DEPLOYED, OBSERVED, PARTIALLY_APPLIED, FAILED.
  3. Records per-instance Runtime observation (consumed fingerprint, reload outcome, diagnostics).
  4. Enforces fail-closed cross-scope access control without leaking target existence.
  5. Implements auditable rollback by creating new desired revisions (append-only history).
  6. Binds observed configuration state and reload diagnostics to execution and audit evidence.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import uuid
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agentv_runtime.config import (
    ConfigDiagnosticError,
    ConfigurationRevisionRecord,
    ConfigurationRevisionState,
    InstanceObservation,
    RuntimeWorkerConfigConsumer,
)
from agentv_runtime.interfaces import (
    ConfigurationCommitReceipt,
    ConfigurationRevisionStore,
    ConfigurationStoreConflict,
    ConfigurationStoreCorrupt,
    ConfigurationStoreUnavailable,
    ConfigurationStoreUncertain,
)
from eval_runner import config
from eval_runner.utils.file_lock import directory_write_lock

logger = logging.getLogger(__name__)

# Required scope keys for strict server-side context binding
REQUIRED_SCOPE_KEYS = ("org_id", "tenant_id", "workspace_id", "active_environment")


class ScopeAccessDeniedError(PermissionError):
    """Raised when cross-scope read/write access is attempted."""


class StaleRevisionError(ValueError):
    """Raised when an update/rollback references an outdated base revision."""


def derive_verified_scope(context: Mapping[str, Any]) -> dict[str, str]:
    """
    Extracts and strictly verifies the scope tuple from server-side context.
    Prevents browser or untrusted callers from injecting arbitrary tenant/org parameters.
    """
    scope: dict[str, str] = {}
    missing: list[str] = []

    for key in REQUIRED_SCOPE_KEYS:
        val = context.get(key)
        if not val or not isinstance(val, str) or not val.strip():
            missing.append(key)
        else:
            scope[key] = val.strip()

    if missing:
        raise ValueError(
            f"Missing required server-side scope parameters: {', '.join(missing)}. "
            "Scope must be authoritatively established by server context."
        )

    return scope


class ConfigurationRevisionService:
    """
    Authoritative server-side service for configuration revision consumption,
    rollout tracking, and Runtime observation.
    """

    def __init__(
        self,
        storage_root: Path | str | None = None,
        *,
        store: ConfigurationRevisionStore | None = None,
    ) -> None:
        if store is not None and storage_root is not None:
            raise ValueError("Select store or storage_root, never both")
        if store is not None and not isinstance(store, ConfigurationRevisionStore):
            raise TypeError("Selected store does not implement ConfigurationRevisionStore")
        base = Path(os.getenv("AGENTV_CONFIG_DIR") or (config.PROJECT_ROOT / ".aes"))
        root = Path(storage_root) if storage_root is not None else base / "revisions"
        self.store = store if store is not None else FileConfigurationRevisionStore(root)

    @staticmethod
    def _read(view, scope, revision_id, *, pointer=False):
        record = view.get(revision_id)
        if record is None:
            if pointer:
                raise ConfigurationStoreCorrupt("Missing referenced configuration revision")
            return None
        if record.target_scope != scope or record.revision_id != revision_id:
            raise ConfigurationStoreCorrupt("Invalid scoped configuration evidence")
        return record

    def accept_revision(
        self,
        context: Mapping[str, Any],
        desired_fingerprint: str,
        expected_base_revision_id: str | None = None,
        target_instances: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ConfigurationRevisionRecord:
        """
        Accepts a desired configuration revision for the verified server-side scope.
        Validates desired_fingerprint, checks optimistic concurrency, and enters PROVIDER_ACCEPTED.
        """
        scope = derive_verified_scope(context)

        if (
            not desired_fingerprint
            or not isinstance(desired_fingerprint, str)
            or not desired_fingerprint.strip()
        ):
            raise ValueError("desired_fingerprint must be a non-empty string identifier.")

        clean_fingerprint = desired_fingerprint.strip()
        if target_instances is not None and (
            not isinstance(target_instances, list)
            or any(
                not isinstance(item, str) or not item.strip() or item != item.strip()
                for item in target_instances
            )
            or len(target_instances) != len(set(target_instances))
        ):
            raise ValueError("Target instances require distinct nonempty identifiers")

        with self.store.transaction(scope) as view:
            active_rec = (
                self._read(view, scope, view.active_id, pointer=True) if view.active_id else None
            )
            active_id = active_rec.revision_id if active_rec else None

            # Concurrency check against expected base revision
            if expected_base_revision_id is not None:
                if active_id != expected_base_revision_id:
                    raise StaleRevisionError(
                        f"Expected base revision '{expected_base_revision_id}' does not match "
                        f"current active revision '{active_id}' for scope."
                    )

            revision_id = f"rev_{uuid.uuid4().hex[:12]}"
            now_iso = datetime.now(UTC).isoformat()

            record = ConfigurationRevisionRecord(
                revision_id=revision_id,
                target_scope=dict(scope),
                desired_fingerprint=clean_fingerprint,
                status=ConfigurationRevisionState.PROVIDER_ACCEPTED.value,
                provider_acknowledged=False,
                expected_base_revision_id=expected_base_revision_id,
                previous_revision_id=active_id,
                target_instances=list(target_instances or []),
                instances={},
                diagnostics=[],
                created_at=now_iso,
                updated_at=now_iso,
                is_rollback=False,
                metadata=dict(metadata or {}),
            )

            view.accept(record)
            logger.info("Configuration revision %s accepted for scope %s", revision_id, scope)
            return record

    def acknowledge_deployment(
        self,
        context: Mapping[str, Any],
        revision_id: str,
        provider_acknowledged: bool = True,
    ) -> ConfigurationRevisionRecord:
        """
        Records deployment provider acknowledgement.
        Transitions state from PROVIDER_ACCEPTED to DEPLOYED.
        """
        scope = derive_verified_scope(context)

        with self.store.transaction(scope) as view:
            record = self._read(view, scope, revision_id)
            if not record:
                raise ScopeAccessDeniedError(f"Revision '{revision_id}' not found in active scope.")

            record.provider_acknowledged = bool(provider_acknowledged)
            record.updated_at = datetime.now(UTC).isoformat()

            if (
                record.provider_acknowledged
                and record.status == ConfigurationRevisionState.PROVIDER_ACCEPTED.value
            ):
                record.status = ConfigurationRevisionState.DEPLOYED.value

            view.save(record)
            return record

    def record_instance_observation(
        self,
        context: Mapping[str, Any],
        revision_id: str,
        instance_id: str,
        consumed_fingerprint: str,
        reload_status: str = "reloaded",
        failure_reason: str | None = None,
        diagnostics: list[ConfigDiagnosticError] | None = None,
        *,
        commit_id: str | None = None,
    ) -> ConfigurationRevisionRecord:
        """
        Records per-instance observation of a consumed revision.
        Aggregates observations across targeted instances into authoritative status:
          - OBSERVED: All target instances consumed desired fingerprint successfully.
          - PARTIALLY_APPLIED: Multi-instance mismatch, in-progress reload, or partial failure.
          - FAILED: All reporting instances failed reload or critical error.
        """
        scope = derive_verified_scope(context)

        if not isinstance(instance_id, str) or not instance_id.strip():
            raise ValueError("instance_id must be a non-empty string.")

        with self.store.transaction(scope, commit_id=commit_id) as view:
            record = self._read(view, scope, revision_id)
            if not record:
                raise ScopeAccessDeniedError(f"Revision '{revision_id}' not found in active scope.")

            now_iso = datetime.now(UTC).isoformat()
            obs = InstanceObservation(
                instance_id=instance_id.strip(),
                consumed_fingerprint=str(consumed_fingerprint or "").strip(),
                reload_status=reload_status,
                observed_at=now_iso,
                failure_reason=failure_reason,
                diagnostics=list(diagnostics or []),
            )
            record.instances[obs.instance_id] = obs
            record.updated_at = now_iso

            # Authoritative State Aggregation
            all_targets = set(record.target_instances)
            successful_targets: set[str] = set()
            failed_targets: set[str] = set()

            for t_id in all_targets or set(record.instances.keys()):
                inst_obs = record.instances.get(t_id)
                if not inst_obs:
                    continue
                if (
                    inst_obs.consumed_fingerprint == record.desired_fingerprint
                    and inst_obs.reload_status in ("reloaded", "restarted")
                    and not inst_obs.failure_reason
                ):
                    successful_targets.add(t_id)
                elif (
                    inst_obs.reload_status == "failed"
                    or inst_obs.failure_reason
                    or (inst_obs.consumed_fingerprint != record.desired_fingerprint)
                ):
                    failed_targets.add(t_id)

            # Strict convergence predicate: fleet-wide OBSERVED requires an explicitly
            # declared target cohort and 100% convergence across all targets.
            # An undeclared cohort can only report partial coverage (PARTIALLY_APPLIED).
            if all_targets and len(successful_targets) == len(all_targets):
                record.status = ConfigurationRevisionState.OBSERVED.value
                # Update active revision pointer on full verified observation
                # Persist convergence before atomically promoting only the desired head.
            elif failed_targets:
                if successful_targets:
                    record.status = ConfigurationRevisionState.PARTIALLY_APPLIED.value
                else:
                    record.status = ConfigurationRevisionState.FAILED.value
            elif successful_targets:
                record.status = ConfigurationRevisionState.PARTIALLY_APPLIED.value
            else:
                if record.provider_acknowledged:
                    record.status = ConfigurationRevisionState.DEPLOYED.value

            view.save(record)
            if (
                record.status == ConfigurationRevisionState.OBSERVED.value
                and view.head_id == revision_id
            ):
                view.activate(revision_id)
            return record

    def rollback(
        self,
        context: Mapping[str, Any],
        target_revision_id: str,
        expected_base_revision_id: str | None = None,
    ) -> ConfigurationRevisionRecord:
        """
        Rolls back configuration by creating a NEW auditable revision referencing
        the previous target's desired fingerprint.
        Never alters or overwrites historical records.
        """
        scope = derive_verified_scope(context)

        with self.store.transaction(scope) as view:
            target_record = self._read(view, scope, target_revision_id)
            if not target_record:
                raise ScopeAccessDeniedError(
                    f"Target revision '{target_revision_id}' not found in active scope."
                )

            active_rec = (
                self._read(view, scope, view.active_id, pointer=True) if view.active_id else None
            )
            active_id = active_rec.revision_id if active_rec else None

            if expected_base_revision_id is not None:
                if active_id != expected_base_revision_id:
                    raise StaleRevisionError(
                        f"Expected base revision '{expected_base_revision_id}' does not match "
                        f"current active revision '{active_id}' for rollback."
                    )

            now_iso = datetime.now(UTC).isoformat()
            new_id = f"rev_rb_{uuid.uuid4().hex[:10]}"

            rollback_record = ConfigurationRevisionRecord(
                revision_id=new_id,
                target_scope=dict(scope),
                desired_fingerprint=target_record.desired_fingerprint,
                status=ConfigurationRevisionState.PROVIDER_ACCEPTED.value,
                provider_acknowledged=False,
                expected_base_revision_id=expected_base_revision_id,
                previous_revision_id=active_id,
                target_instances=list(target_record.target_instances),
                instances={},
                diagnostics=[],
                created_at=now_iso,
                updated_at=now_iso,
                is_rollback=True,
                metadata={
                    "rollback_source_revision_id": target_revision_id,
                    "target_fingerprint": target_record.desired_fingerprint,
                },
            )

            view.accept(rollback_record)
            logger.info(
                "Rollback revision %s created for scope %s pointing to fingerprint %s",
                new_id,
                scope,
                target_record.desired_fingerprint,
            )
            return rollback_record

    def get_revision(
        self,
        context: Mapping[str, Any],
        revision_id: str,
    ) -> ConfigurationRevisionRecord | None:
        """
        Retrieves a revision record for the verified scope.
        Fails closed with None if non-existent or cross-scope (prevents existence leakage).
        """
        try:
            scope = derive_verified_scope(context)
        except ValueError:
            return None

        with self.store.transaction(scope) as view:
            return self._read(view, scope, revision_id)

    def get_active_revision(
        self,
        context: Mapping[str, Any],
    ) -> ConfigurationRevisionRecord | None:
        """Retrieves the currently active (verified OBSERVED) revision for the scope."""
        try:
            scope = derive_verified_scope(context)
        except ValueError:
            return None

        with self.store.transaction(scope) as view:
            return self._read(view, scope, view.active_id, pointer=True) if view.active_id else None

    def get_pending_or_active_revision(
        self,
        context: Mapping[str, Any],
        instance_id: str | None = None,
    ) -> ConfigurationRevisionRecord | None:
        """
        Retrieves the latest revision requiring observation by this worker instance,
        or falls back to the active revision for the verified scope.
        """
        try:
            scope = derive_verified_scope(context)
        except ValueError:
            return None

        with self.store.transaction(scope) as view:
            head = self._read(view, scope, view.head_id, pointer=True) if view.head_id else None
            if (
                head
                and head.status in {"PROVIDER_ACCEPTED", "DEPLOYED", "PARTIALLY_APPLIED"}
                and (
                    not instance_id
                    or not head.target_instances
                    or instance_id in head.target_instances
                )
            ):
                return head
            return self._read(view, scope, view.active_id, pointer=True) if view.active_id else None

    def list_revisions(
        self,
        context: Mapping[str, Any],
    ) -> list[ConfigurationRevisionRecord]:
        """Lists all revisions within the caller's verified scope, sorted newest first."""
        try:
            scope = derive_verified_scope(context)
        except ValueError:
            return []

        with self.store.transaction(scope) as view:
            records = view.list()
            if any(record.target_scope != scope for record in records):
                raise ConfigurationStoreCorrupt("Invalid scoped configuration evidence")
            return records

    def get_deployment_adapter(self) -> RuntimeDeploymentProviderAdapter:
        """Returns a deployment provider adapter wired to this revision service."""
        return RuntimeDeploymentProviderAdapter(self)


def bind_revision_to_evidence(
    manifest_or_evidence: dict[str, Any],
    revision: ConfigurationRevisionRecord,
) -> dict[str, Any]:
    """
    Binds observed configuration revision metadata, fingerprints, and instance reload status
    to an ExecutionManifest or EvidencePackage dict for audit defensibility.
    """
    manifest_or_evidence["config_revision"] = {
        "revision_id": revision.revision_id,
        "desired_fingerprint": revision.desired_fingerprint,
        "status": revision.status,
        "provider_acknowledged": revision.provider_acknowledged,
        "target_scope": dict(revision.target_scope),
        "instances": {k: v.to_dict() for k, v in revision.instances.items()},
        "diagnostics": [
            d.to_dict() if hasattr(d, "to_dict") else dict(d) for d in revision.diagnostics
        ],
        "is_rollback": revision.is_rollback,
    }
    return manifest_or_evidence


class RuntimeDeploymentProviderAdapter:
    """
    Generic deployment provider adapter for coordinating configuration revision
    rollouts across Runtime worker instances and tracking observation lifecycle.
    """

    def __init__(self, service: ConfigurationRevisionService | None = None) -> None:
        self.service = service or ConfigurationRevisionService()

    def deploy_and_observe(
        self,
        context: Mapping[str, Any],
        revision_id: str,
        workers: list[RuntimeWorkerConfigConsumer],
        config_payload: dict[str, Any] | None = None,
        mandates: dict[str, Any] | None = None,
    ) -> ConfigurationRevisionRecord:
        """
        Coordinates full deployment and observation:
          1. Submits deployment acknowledgement to provider (transitions to DEPLOYED).
          2. Dispatches desired revision to workers for reload.
          3. Collects and records per-instance observations into ConfigurationRevisionService.
          4. Returns authoritative aggregated record (OBSERVED, PARTIALLY_APPLIED, or FAILED).
        """
        # 1. Acknowledge deployment
        record = self.service.acknowledge_deployment(
            context, revision_id, provider_acknowledged=True
        )

        # 2. Dispatch to workers and record observation
        for worker in workers:
            obs = worker.consume_and_reload(
                record,
                config_dict=config_payload,
                mandates=mandates,
            )
            record = self.report_worker_observation(context, revision_id, obs)

        return record

    def report_worker_observation(
        self,
        context: Mapping[str, Any],
        revision_id: str,
        observation: InstanceObservation,
    ) -> ConfigurationRevisionRecord:
        """
        Directly registers an externally reported Runtime worker observation into the service.
        """
        commit_id = uuid.uuid4().hex
        try:
            return self.service.record_instance_observation(
                context=context,
                revision_id=revision_id,
                instance_id=observation.instance_id,
                consumed_fingerprint=observation.consumed_fingerprint,
                reload_status=observation.reload_status,
                failure_reason=observation.failure_reason,
                diagnostics=observation.diagnostics,
                commit_id=commit_id,
            )
        except Exception as exc:
            evidence = {
                "scope": derive_verified_scope(context),
                "revision_id": revision_id,
                "observation": observation.to_dict(),
                "commit_id": commit_id,
                "persistence_outcome": "uncertain"
                if isinstance(exc, ConfigurationStoreUncertain)
                else "unproven",
                "runtime_effect_reverted": False,
            }
            raise RuntimeObservationPersistenceError(evidence) from exc

    def get_pending_or_active_revision(
        self,
        context: Mapping[str, Any],
        instance_id: str | None = None,
    ) -> ConfigurationRevisionRecord | None:
        """
        Retrieves the latest revision requiring observation by this worker instance,
        or falls back to the active revision for the verified scope.
        """
        return self.service.get_pending_or_active_revision(context, instance_id=instance_id)


_MUTABLE = {"status", "provider_acknowledged", "instances", "diagnostics", "updated_at"}


def _encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def _digest(value):
    return hashlib.sha256(_encoded(value)).hexdigest()


def _desired(value):
    return {key: item for key, item in value.items() if key not in _MUTABLE}


class _RevisionView:
    """Detached scoped transaction; ownership ends on context exit."""

    def __init__(self, scope, state, records):
        self.scope = scope
        self.state = copy.deepcopy(state)
        self.records = copy.deepcopy(records)
        self.dirty = False
        self.open = True

    def _check(self):
        if not self.open:
            raise RuntimeError("Configuration transaction is closed")

    @property
    def generation(self):
        self._check()
        return self.state["generation"]

    @property
    def head_id(self):
        self._check()
        return self.state["head"]

    @property
    def active_id(self):
        self._check()
        return self.state["active"]

    def get(self, revision_id):
        self._check()
        value = self.records.get(revision_id)
        return ConfigurationRevisionRecord.from_dict(copy.deepcopy(value)) if value else None

    def list(self):
        self._check()
        return [
            self.get(key)
            for key in sorted(self.records, key=self.state["sequences"].get, reverse=True)
        ]

    def _validate(self, record):
        if (
            record.target_scope != self.scope
            or not record.revision_id
            or not record.desired_fingerprint
        ):
            raise ConfigurationStoreCorrupt("Invalid scoped revision binding")
        if record.status not in {item.value for item in ConfigurationRevisionState}:
            raise ConfigurationStoreCorrupt("Invalid revision status")

    def accept(self, record):
        self._check()
        self._validate(record)
        if record.revision_id in self.records:
            raise ConfigurationStoreConflict("Revision already exists")
        self.state["sequences"][record.revision_id] = (
            max(self.state["sequences"].values(), default=0) + 1
        )
        self.state["head"] = record.revision_id
        self.records[record.revision_id] = copy.deepcopy(record.to_dict())
        self.dirty = True

    def save(self, record):
        self._check()
        self._validate(record)
        before = self.records.get(record.revision_id)
        if before is None or _desired(before) != _desired(record.to_dict()):
            raise ConfigurationStoreCorrupt("Immutable desired binding changed")
        self.records[record.revision_id] = copy.deepcopy(record.to_dict())
        self.dirty = True

    def activate(self, revision_id):
        self._check()
        if revision_id != self.head_id:
            raise ConfigurationStoreConflict("Only the desired head may activate")
        if self.records[revision_id]["status"] != "OBSERVED":
            raise ConfigurationStoreCorrupt("Activation requires observed convergence")
        if self.state["active"] != revision_id:
            self.state["active"] = revision_id
            self.dirty = True


class FileConfigurationRevisionStore:
    """Local reference storage: immutable blobs plus one atomically published index.

    Network filesystems are unqualified. Lock acquisition is bounded; stalled kernel
    I/O cannot be forcibly cancelled. The operation owner must await completion.
    """

    def __init__(self, storage_root, *, lock_timeout=10.0):
        self.root = Path(storage_root)
        self.lock_timeout = lock_timeout

    def scope_directory(self, scope):
        return self.root / "v2" / _digest(derive_verified_scope(scope))

    @staticmethod
    def _empty(scope):
        return {
            "format": 2,
            "scope": scope,
            "generation": 0,
            "head": None,
            "active": None,
            "sequences": {},
            "records": {},
            "commits": {},
        }

    @staticmethod
    def _blob(directory, digest):
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(c not in "0123456789abcdef" for c in digest)
        ):
            raise ValueError("Invalid blob digest")
        try:
            data = (directory / "blobs" / (digest + ".json")).read_bytes()
        except FileNotFoundError as exc:
            raise ConfigurationStoreCorrupt("Missing referenced configuration blob") from exc
        if hashlib.sha256(data).hexdigest() != digest:
            raise ConfigurationStoreCorrupt("Configuration blob digest mismatch")
        return json.loads(data)

    def _load(self, directory, scope, *, importing=False):
        path = directory / "index.json"
        if not path.exists():
            legacy = self.root.joinpath(*(Path(scope[key]).name for key in REQUIRED_SCOPE_KEYS))
            if not importing and legacy.exists() and any(legacy.glob("*.json")):
                raise ConfigurationStoreCorrupt("Legacy evidence requires explicit import")
            return self._empty(scope), {}
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            if state["format"] != 2 or state["scope"] != scope:
                raise ValueError("Invalid scope/index format")
            if type(state["generation"]) is not int or state["generation"] < 0:
                raise ValueError("Invalid generation")
            records = {}
            for revision_id, locator in state["records"].items():
                desired = self._blob(directory, locator["desired"])
                mutable = self._blob(directory, locator["mutable"])
                if set(desired) & _MUTABLE or set(mutable) - _MUTABLE:
                    raise ValueError("Invalid desired/observation partition")
                value = desired | mutable
                record = ConfigurationRevisionRecord.from_dict(value)
                if (
                    record.to_dict() != value
                    or record.revision_id != revision_id
                    or record.target_scope != scope
                ):
                    raise ValueError("Invalid record binding")
                if record.status not in {item.value for item in ConfigurationRevisionState}:
                    raise ValueError("Invalid status")
                records[revision_id] = value
            sequences = state["sequences"]
            if set(sequences) != set(records) or any(
                type(n) is not int or n < 1 for n in sequences.values()
            ):
                raise ValueError("Invalid acceptance sequences")
            if len(set(sequences.values())) != len(sequences):
                raise ValueError("Duplicate acceptance sequences")
            for pointer in (state["head"], state["active"]):
                if pointer is not None and pointer not in records:
                    raise ValueError("Broken pointer target")
            if state["head"] != (max(sequences, key=sequences.get) if sequences else None):
                raise ValueError("Head ordering inconsistent")
            for commit_id, receipt in state["commits"].items():
                if (
                    not commit_id
                    or type(receipt["generation"]) is not int
                    or not 0 < receipt["generation"] <= state["generation"]
                    or len(receipt["mutation_digest"]) != 64
                ):
                    raise ValueError("Invalid commit evidence")
            return state, records
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise ConfigurationStoreCorrupt("Invalid configuration evidence") from exc

    @staticmethod
    def _flush_directory(directory):
        if os.name != "nt":
            descriptor = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)

    def _publish(self, directory, view, commit_id):
        state = copy.deepcopy(view.state)
        blob_directory = directory / "blobs"
        blob_directory.mkdir(exist_ok=True)
        for revision_id, value in view.records.items():
            locator = {}
            parts = (
                ("desired", _desired(value)),
                ("mutable", {k: v for k, v in value.items() if k in _MUTABLE}),
            )
            for name, part in parts:
                data = _encoded(part)
                digest = hashlib.sha256(data).hexdigest()
                path = blob_directory / (digest + ".json")
                if path.exists():
                    if path.read_bytes() != data:
                        raise ConfigurationStoreCorrupt("Existing immutable blob is corrupt")
                else:
                    temporary_blob = blob_directory / (uuid.uuid4().hex + ".tmp")
                    try:
                        with temporary_blob.open("xb") as stream:
                            stream.write(data)
                            stream.flush()
                            os.fsync(stream.fileno())
                        os.replace(temporary_blob, path)
                    finally:
                        temporary_blob.unlink(missing_ok=True)
                locator[name] = digest
            state["records"][revision_id] = locator
        self._flush_directory(blob_directory)
        state["generation"] += 1
        digest = _digest({key: value for key, value in state.items() if key != "commits"})
        state["commits"][commit_id] = {"generation": state["generation"], "mutation_digest": digest}
        temporary = directory / ("index-" + uuid.uuid4().hex + ".tmp")
        published = False
        try:
            with temporary.open("xb") as stream:
                stream.write(_encoded(state))
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.replace(temporary, directory / "index.json")
                published = True
                self._flush_directory(directory)
            except OSError as exc:
                raise ConfigurationStoreUncertain(commit_id) from exc
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as exc:
                if published:
                    raise ConfigurationStoreUncertain(commit_id) from exc
                raise

    @contextmanager
    def transaction(self, scope, *, commit_id=None):
        scope = derive_verified_scope(scope)
        commit_id = commit_id if commit_id is not None else uuid.uuid4().hex
        if not isinstance(commit_id, str) or not commit_id:
            raise ValueError("Commit identity is required")
        view = None
        body_failed = False
        published = False
        try:
            directory = self.scope_directory(scope)
            with directory_write_lock(directory, timeout=self.lock_timeout):
                state, records = self._load(directory, scope)
                if commit_id in state["commits"]:
                    raise ConfigurationStoreConflict("Commit already published; use readback")
                view = _RevisionView(scope, state, records)
                try:
                    yield view
                except BaseException:
                    body_failed = True
                    raise
                if view.dirty:
                    self._publish(directory, view, commit_id)
                    published = True
        except (OSError, TimeoutError) as exc:
            if body_failed:
                raise
            if published:
                raise ConfigurationStoreUncertain(commit_id) from exc
            raise ConfigurationStoreUnavailable(
                "Configuration storage unavailable before publication"
            ) from exc
        finally:
            if view is not None:
                view.open = False

    def read_commit(self, scope, commit_id):
        scope = derive_verified_scope(scope)
        try:
            directory = self.scope_directory(scope)
            with directory_write_lock(directory, timeout=self.lock_timeout):
                state, _ = self._load(directory, scope)
                value = state["commits"].get(commit_id)
                return ConfigurationCommitReceipt(commit_id, **value) if value else None
        except (OSError, TimeoutError) as exc:
            raise ConfigurationStoreUnavailable("Configuration readback unavailable") from exc

    def import_legacy(self, source, scope, *, revision_order, active_revision_id=None):
        """Require operator-reviewed ordering and exact source ownership; preserve source."""
        scope = derive_verified_scope(scope)
        source = Path(source)
        try:
            records = {}
            for path in source.glob("rev_*.json"):
                raw = json.loads(path.read_text(encoding="utf-8"))
                record = ConfigurationRevisionRecord.from_dict(raw)
                if (
                    record.to_dict() != raw
                    or record.target_scope != scope
                    or path.name != record.revision_id + ".json"
                    or record.revision_id in records
                ):
                    raise ValueError("Ambiguous legacy ownership")
                records[record.revision_id] = record
            if (
                not records
                or len(revision_order) != len(set(revision_order))
                or set(revision_order) != set(records)
            ):
                raise ValueError("Explicit complete revision order required")
            pointer = source / ".active_revision.json"
            old_pointer = (
                json.loads(pointer.read_text(encoding="utf-8")) if pointer.exists() else {}
            )
            if old_pointer.get("active_revision_id") != active_revision_id:
                raise ValueError("Exact active pointer confirmation required")
            if active_revision_id is not None:
                active = records[active_revision_id]
                if (
                    active.status != "OBSERVED"
                    or old_pointer.get("desired_fingerprint") != active.desired_fingerprint
                ):
                    raise ValueError("Unproven legacy active binding")
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ConfigurationStoreCorrupt(
                "Legacy import requires unambiguous reviewed evidence"
            ) from exc
        directory = self.scope_directory(scope)
        try:
            with directory_write_lock(directory, timeout=self.lock_timeout):
                if (directory / "index.json").exists():
                    raise ConfigurationStoreConflict("Import destination exists")
                view = _RevisionView(scope, self._empty(scope), {})
                try:
                    for revision_id in revision_order:
                        view.accept(records[revision_id])
                    view.state["active"] = active_revision_id
                    self._publish(directory, view, uuid.uuid4().hex)
                finally:
                    view.open = False
        except (OSError, TimeoutError) as exc:
            raise ConfigurationStoreUnavailable("Legacy import did not publish") from exc


class RuntimeObservationPersistenceError(RuntimeError):
    """Runtime configuration may have changed; durable observation is unproven."""

    def __init__(self, evidence):
        self.recovery_evidence = evidence
        super().__init__("Worker configuration effect requires observation reconciliation")
