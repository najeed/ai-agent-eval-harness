"""Scoped trust and portable evidence for RFC 9421 source proofs."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization

from agentv_runtime.canonical import canonical_json_encode
from agentv_runtime.contracts import EvidenceBoundednessLimits
from agentv_runtime.scope import ScopeToken
from eval_runner._http_source_proof import (
    MAX_PROOF_HEADER_LENGTH,
    MAX_PROOF_HEADERS,
    HttpSourceProof,
    HttpSourceProofError,
    HttpSourceProofPolicy,
    VerifiedHttpRepresentation,
    verify_http_source_proof,
)
from eval_runner.utils.path_resolver import PathResolver

LIVE_READ = "agentv.http-source-proof.rfc9421.live-read.v1"
SIGNED_REPRESENTATION = "agentv.http-source-proof.rfc9421.signed-representation.v1"
POLICY_FIELD = "http_source_proof_policies"
_HEX = re.compile(r"[0-9a-f]{32}")
_MAX_BODY = EvidenceBoundednessLimits.MAX_INLINE_BYTES


@dataclass(frozen=True)
class ScopedSourceProofPolicy:
    scope_digest: str
    revision: str
    url: str
    key_id: str
    public_key_pem: str
    cafile: str | None
    active: bool
    revoked: bool
    profile: str
    response_headers: tuple[str, ...] = ()
    observation_time_path: str | None = None

    def __post_init__(self) -> None:
        parsed = urlsplit(self.url)
        if (
            self.profile not in (LIVE_READ, SIGNED_REPRESENTATION)
            or not self.revision
            or self.url.endswith(("/", "?", "#"))
            or (
                self.profile == LIVE_READ
                and (
                    parsed.query
                    or not isinstance(self.observation_time_path, str)
                    or not self.observation_time_path
                )
            )
        ):
            raise HttpSourceProofError("Invalid operator-owned source proof policy")
        self.for_request(self.url)

    @property
    def digest(self) -> str:
        binding = [
            self.profile,
            self.scope_digest,
            self.revision,
            self.url,
            self.key_id,
            sorted(self.response_headers),
            self.observation_time_path,
        ]
        key = self.for_request(self.url).key.public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        return hashlib.sha256(canonical_json_encode([*binding, key.hex()])).hexdigest()

    def for_request(self, url: str) -> HttpSourceProofPolicy:
        key = serialization.load_pem_public_key(self.public_key_pem.encode("ascii"))
        return HttpSourceProofPolicy(url, self.key_id, key, self.response_headers)


def _configured_policy_entries() -> list[dict]:
    """Read the reference deployment's operator-owned trust registry."""
    file = os.environ.get("AGENTV_HTTP_SOURCE_PROOF_POLICY_FILE")
    if not file:
        return []
    try:
        policies = json.loads(Path(file).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HttpSourceProofError("Cannot read the trusted source proof registry") from exc
    if not isinstance(policies, list):
        raise HttpSourceProofError("Source proof policy file must contain a list")
    return policies


def _policy_for(
    entries: list[dict], scope_digest: str, url: str, digest: str | None = None
) -> ScopedSourceProofPolicy:
    matches = []
    for row in entries:
        if row["url"] != url or not scope_digest:
            continue
        if ScopeToken.from_tags(row["scope"]).digest != scope_digest:
            continue
        entry = ScopedSourceProofPolicy(
            scope_digest,
            row["revision"],
            url,
            row["key_id"],
            row["public_key_pem"],
            row.get("cafile"),
            row.get("active", False) is True,
            row.get("revoked", False) is True,
            row["profile"],
            tuple(row.get("response_headers", ())),
            row.get("observation_time_path"),
        )
        if (digest is None and entry.active) or (digest is not None and entry.digest == digest):
            matches.append(entry)
    if len(matches) != 1 or matches[0].revoked:
        raise HttpSourceProofError(
            "No unique authorized source proof policy for this scope and URL"
        )
    return matches[0]


def _declared_authority_urls(scenario: Mapping) -> set[str]:
    metadata = scenario.get("metadata") or {}
    authorities = metadata.get("state_authorities") or metadata.get("state_authority") or {}
    if not isinstance(authorities, Mapping):
        raise HttpSourceProofError("State authorities must be declared in an object")
    if "url" in authorities:
        authorities = {"default": authorities}
    urls = set()
    for declaration in authorities.values():
        if isinstance(declaration, Mapping):
            url = declaration.get("url") or declaration.get("endpoint")
            if isinstance(url, str):
                urls.add(url)
    workflow = scenario.get("workflow") or {}
    nodes = workflow.get("nodes", ()) if isinstance(workflow, Mapping) else workflow
    targets = [
        assertion.get("target")
        for node in nodes
        if isinstance(node, Mapping)
        for assertion in node.get("expected_outcome", ()) or ()
        if isinstance(assertion, Mapping)
    ]
    targets.extend(
        rule.get("evidence_target")
        for rule in (metadata.get("policies") or {}).values()
        if isinstance(rule, Mapping)
    )
    for target in targets:
        if isinstance(target, str) and target.startswith(
            ("authority:https://", "external:https://")
        ):
            urls.add(target.split(":", 1)[1])
    return urls


def bind_source_proof_policies(
    scenario: Mapping, scope_digest: str, *, admitted: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Select active trust at run creation and commit its digest to the manifest."""
    if admitted == {} or (
        admitted is None and not os.environ.get("AGENTV_HTTP_SOURCE_PROOF_POLICY_FILE")
    ):
        return {}
    urls = _declared_authority_urls(scenario)
    if not urls and not admitted:
        return {}
    entries = _configured_policy_entries()
    if admitted is not None:
        if not set(admitted).issubset(urls):
            raise HttpSourceProofError("Source proof policies differ from the admitted bindings")
        return {
            url: _policy_for(entries, scope_digest, url, digest).digest
            for url, digest in admitted.items()
        }
    configured_urls = {row["url"] for row in entries}
    return {
        url: _policy_for(entries, scope_digest, url).digest
        for url in sorted(urls & configured_urls)
    }


def manifest_source_proof_policy(manifest, url: str | None) -> ScopedSourceProofPolicy | None:
    """Resolve only the revision bound by the canonical execution manifest."""
    if not isinstance(manifest, Mapping) and hasattr(manifest, "to_dict"):
        manifest = manifest.to_dict()
    if not isinstance(manifest, Mapping) or url is None:
        return None
    bindings = (manifest.get("metadata") or {}).get(POLICY_FIELD) or {}
    if url not in bindings:
        return None
    scope = ScopeToken.from_tags(manifest.get("scope"))
    if not scope.digest or scope.digest != manifest.get("scope_digest"):
        raise HttpSourceProofError("Source proof policies differ from the admitted bindings")
    return _policy_for(_configured_policy_entries(), scope.digest, url, bindings[url])


def source_proof_url(
    policy: ScopedSourceProofPolicy, run_id: str, execution_id: str, phase: str, nonce: str | None
) -> str:
    if policy.profile == SIGNED_REPRESENTATION and nonce is None:
        return policy.url
    if (
        policy.profile != LIVE_READ
        or not run_id
        or not execution_id
        or phase not in ("pre", "post")
        or not isinstance(nonce, str)
        or not _HEX.fullmatch(nonce)
    ):
        raise HttpSourceProofError("Source proof requires a run, execution, phase and nonce")
    binding = [policy.profile, policy.digest, run_id, execution_id, phase, nonce]
    challenge = hashlib.sha256(canonical_json_encode(binding)).hexdigest()[:32]
    return f"{policy.url}?challenge={challenge}"


def encode_source_proof(
    proof: HttpSourceProof, policy: ScopedSourceProofPolicy, nonce: str | None
) -> dict:
    if len(proof.body) > _MAX_BODY:
        raise HttpSourceProofError("Signed response exceeds the inline evidence limit")
    return {
        "profile": policy.profile,
        **({"nonce": nonce} if nonce is not None else {}),
        "headers": [list(header) for header in proof.headers],
        "body": base64.b64encode(proof.body).decode("ascii"),
    }


@dataclass(frozen=True)
class VerifiedSourceObservation:
    profile: str
    policy_revision: str
    representation: VerifiedHttpRepresentation
    observed_at: datetime | None


def verify_bound_source_proof(
    evidence: Mapping,
    policy: ScopedSourceProofPolicy,
    receipt: Mapping,
) -> VerifiedSourceObservation:
    fields = {"profile", "body", "headers"}
    if policy.profile == LIVE_READ:
        fields.add("nonce")
    if set(evidence) != fields or evidence["profile"] != policy.profile:
        raise HttpSourceProofError("Source proof does not match the required policy profile")
    url = source_proof_url(
        policy, receipt["run_id"], receipt["execution_id"], receipt["phase"], evidence.get("nonce")
    )
    if receipt["request"] != url:
        raise HttpSourceProofError("Signed source request differs from its connector receipt")
    body = evidence["body"]
    headers = evidence["headers"]
    if (
        not isinstance(body, str)
        or len(body) > 4 * ((_MAX_BODY + 2) // 3)
        or not isinstance(headers, list)
        or not 4 <= len(headers) <= MAX_PROOF_HEADERS
        or any(
            not isinstance(header, list)
            or len(header) != 2
            or any(
                not isinstance(value, str) or len(value) > MAX_PROOF_HEADER_LENGTH
                for value in header
            )
            for header in headers
        )
    ):
        raise HttpSourceProofError("Source proof is malformed or exceeds its evidence bounds")
    decoded = base64.b64decode(body, validate=True)
    if len(decoded) > _MAX_BODY:
        raise HttpSourceProofError("Signed response exceeds the inline evidence limit")
    reference_time = datetime.fromisoformat(receipt["timestamp"])
    proof = HttpSourceProof(url, 200, tuple(tuple(header) for header in headers), decoded)
    representation = verify_http_source_proof(
        proof, policy.for_request(url), reference_time=reference_time
    )
    if policy.profile == SIGNED_REPRESENTATION:
        return VerifiedSourceObservation(policy.profile, policy.revision, representation, None)
    observed_value = PathResolver.resolve(representation.payload, policy.observation_time_path)
    if not isinstance(observed_value, str):
        raise HttpSourceProofError("Source proof is missing its authenticated observation time")
    observed_at = datetime.fromisoformat(observed_value)
    if observed_at.utcoffset() is None or not (
        reference_time - timedelta(seconds=30)
        <= observed_at
        <= reference_time + timedelta(seconds=5)
    ):
        raise HttpSourceProofError("Authenticated observation time is outside the live-read window")
    return VerifiedSourceObservation(
        policy.profile, policy.revision, representation, observed_at.astimezone(UTC)
    )
