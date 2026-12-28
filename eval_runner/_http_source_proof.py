"""Internal RFC 9421 profile for verifying a signed HTTPS JSON read."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import Message
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from multidict import CIMultiDict

from agentv_runtime.contracts import EvidenceBoundednessLimits

_MAX_AGE = timedelta(minutes=5)
_CLOCK_SKEW = timedelta(seconds=5)
_COVERAGE = ('"@method";req', '"@target-uri";req', "@status", "content-type", "content-digest")
_PROOF_HEADERS = frozenset({"content-type", "content-digest", "signature", "signature-input"})
MAX_PROOF_HEADERS = 32
MAX_PROOF_HEADER_LENGTH = 4096
_PRIVATE_HEADERS = frozenset(
    {"authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key", "api-key"}
)


class HttpSourceProofError(ValueError):
    """The signed read fails the proof profile or its trusted policy."""


@dataclass(frozen=True)
class HttpSourceProofPolicy:
    """Trust inputs resolved by the caller outside the source response."""

    url: str
    key_id: str
    key: Ed25519PublicKey
    response_headers: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        url = urlsplit(self.url)
        if url.scheme != "https" or not url.hostname or url.username is not None or url.fragment:
            raise HttpSourceProofError("A trusted HTTPS resource URL is required")
        if not self.key_id or not isinstance(self.key, Ed25519PublicKey):
            raise HttpSourceProofError("A trusted Ed25519 key binding is required")
        extras = set(self.response_headers)
        if (
            len(extras) != len(self.response_headers)
            or len(extras) + len(_PROOF_HEADERS) > MAX_PROOF_HEADERS
            or any(not name or name != name.lower() or not name.isascii() for name in extras)
            or extras & (_PROOF_HEADERS | _PRIVATE_HEADERS)
        ):
            raise HttpSourceProofError("A bounded set of public response headers is required")

    @property
    def proof_headers(self) -> frozenset[str]:
        return _PROOF_HEADERS.union(self.response_headers)


@dataclass(frozen=True)
class HttpSourceProof:
    """The original response inputs needed for offline verification."""

    url: str
    status: int
    headers: tuple[tuple[str, str], ...]
    body: bytes


@dataclass(frozen=True)
class VerifiedHttpRepresentation:
    """Facts authenticated by an RFC 9421 response signature."""

    url: str
    key_id: str
    payload: dict[str, Any]
    covered_components: frozenset[str]


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise HttpSourceProofError("Duplicate JSON field in authenticated source response")
    return obj


def _reject_json_constant(value: str) -> None:
    raise HttpSourceProofError(f"Invalid JSON value in authenticated source response: {value}")


def verify_http_source_proof(
    proof: HttpSourceProof,
    policy: HttpSourceProofPolicy,
    *,
    reference_time: datetime,
) -> VerifiedHttpRepresentation:
    """Verify a read as of a trusted time and return only the authenticated JSON object.

    Reference time comes from the verifier or a trusted historical observation.
    This profile authenticates a representation and does not prove a state transition.
    """
    if reference_time.utcoffset() is None:
        raise HttpSourceProofError("A timezone-aware verification time is required")
    if proof.url != policy.url or proof.status != 200:
        raise HttpSourceProofError(
            "Signed response does not match the approved resource and status"
        )
    if not proof.body or len(proof.body) > EvidenceBoundednessLimits.MAX_SNAPSHOT_BYTES:
        raise HttpSourceProofError("Signed response body falls outside the evidence bounds")
    names = [name.lower() for name, _ in proof.headers]
    if (
        len(names) != len(set(names))
        or not policy.proof_headers.issubset(names)
        or len(names) > MAX_PROOF_HEADERS
        or set(names) & _PRIVATE_HEADERS
        or any(
            not name or len(name) > MAX_PROOF_HEADER_LENGTH or len(value) > MAX_PROOF_HEADER_LENGTH
            for name, value in proof.headers
        )
    ):
        raise HttpSourceProofError("The proof must contain bounded, unambiguous public headers")
    headers = CIMultiDict(proof.headers)
    media_type = Message()
    media_type["Content-Type"] = headers["Content-Type"]
    if (
        media_type.get_content_type() != "application/json"
        or media_type.get_content_charset("utf-8") != "utf-8"
    ):
        raise HttpSourceProofError("The proof must cover an application/json response")

    try:
        from http_message_signatures import (
            HTTPMessageSignaturesException,
            HTTPMessageVerifier,
            InvalidSignature,
            MappingKeyResolver,
            algorithms,
        )
    except ImportError as exc:
        raise HttpSourceProofError(
            "Install the http-source-proofs extra to verify this proof"
        ) from exc

    class _ReferenceTimeVerifier(HTTPMessageVerifier):
        def validate_created_and_expires(self, sig_input, max_age=None) -> None:
            created = sig_input.params.get("created")
            expires = sig_input.params.get("expires")
            if type(created) is not int or (expires is not None and type(expires) is not int):
                raise InvalidSignature("Invalid source proof timestamps")
            start = datetime.fromtimestamp(created, UTC)
            if not reference_time - _MAX_AGE <= start <= reference_time + _CLOCK_SKEW:
                raise InvalidSignature("Source signature timestamp is outside the approved window")
            if expires is not None:
                end = datetime.fromtimestamp(expires, UTC)
                if end < start or end < reference_time:
                    raise InvalidSignature("Source signature has expired")

    verifier = _ReferenceTimeVerifier(
        signature_algorithm=algorithms.ED25519,
        key_resolver=MappingKeyResolver(public_keys={policy.key_id: policy.key}, private_keys={}),
    )
    message = SimpleNamespace(
        headers=headers,
        status_code=proof.status,
        request=SimpleNamespace(method="GET", url=proof.url, headers=CIMultiDict()),
    )
    try:
        (verified,) = verifier.verify(
            message, require_components=(*_COVERAGE, *policy.response_headers), body=proof.body
        )
    except (HTTPMessageSignaturesException, ValueError, OverflowError, OSError) as exc:
        raise HttpSourceProofError(
            f"Source response signature or digest did not verify: {exc}"
        ) from exc

    try:
        state = json.loads(
            proof.body.decode("utf-8"),
            object_pairs_hook=_unique_json_object,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise HttpSourceProofError("Authenticated source response is invalid JSON") from exc
    if not isinstance(state, dict):
        raise HttpSourceProofError("Authenticated source response must be a JSON object")
    return VerifiedHttpRepresentation(
        proof.url, policy.key_id, state, frozenset(verified.covered_components)
    )
