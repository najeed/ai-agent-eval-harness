---
title: Trace event signature canonicalization
description: Verify retained event signatures without confusing them with certification packages.
---

# Trace event signature canonicalization

Signed Flight Recorder events declare `_sig_canonicalization: "rfc8785"`.
The signature covers the RFC 8785 encoding of the complete event after removing
only `_sig`. The canonicalization marker is itself covered by the signature.
The signing backend still determines the algorithm and trusted public key.

Canonicalization must happen before signing, using the same invariant JSON
representation used by persistence. In particular, JSON round trips may represent
`1.0` as `1` and `-0.0` as `0`. Signing Python's ordinary JSON spelling before a
canonical store serializes it can produce an embedded signature that cannot be
verified from the retained event. See [RFC 8785](https://www.rfc-editor.org/info/rfc8785/).

For a marked event, remove `_sig`, encode the remaining mapping with
`agentv_runtime.canonical.canonical_json_encode`, and pass those bytes, the
signature, and the trusted public key to the selected signing backend's verifier.
Reject unknown canonicalization markers. Do not try several encodings until one
happens to verify.

Historical events without this marker used `json.dumps(event, sort_keys=True)`
UTF-8 bytes, excluding `_sig`. That legacy representation can be unverifiable
after numeric normalization. Keep such evidence unchanged and report the failure;
do not reconstruct, overwrite or re-sign historical events as if they were new
execution evidence. An enclosing signed trace seal or certification package is a
separate commitment and must be checked independently.


## Adapter observations

Runtime emits `adapter_request_observed` immediately before the adapter call and
`adapter_response_observed` when it returns. These signed trace events retain
`task_id`, `turn`, `attempt_id` and `execution_instance_id`, with a bounded
`request` or `response`. Oversized values retain the existing bounded-evidence
commitment rather than an unbounded payload. These event names are separate from
plugin lifecycle hooks such as `on_agent_response`; raw trace metadata does not
change those hooks' argument contracts.

An observation proves what Runtime supplied to or received from the adapter.
It does not by itself prove a business action completed. In particular, an
adapter may synthesize a successful status from an HTTP response. Any claim of
silent state divergence must distinguish transport status from an actual agent
completion claim and link that claim to independently observed state through the
execution identity. Payload bounding is not credential redaction; artifact
access policy must suit the retained application data.
