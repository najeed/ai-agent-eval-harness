"""Consensus contract and evidence validation shared by execution and verification."""

import copy
import math
from collections.abc import Mapping

CONSENSUS_ORACLE_ID = "consensus:workflow"


def normalize_consensus(evaluation):
    if not isinstance(evaluation, Mapping) or "consensus" not in evaluation:
        return None
    raw = evaluation["consensus"]
    if not isinstance(raw, Mapping) or not raw:
        raise ValueError("ConsensusContractInvalid: consensus must be a nonempty object")
    result = copy.deepcopy(dict(raw))
    requiredness = result.get("requiredness", "required")
    if requiredness not in ("required", "informational"):
        raise ValueError("ConsensusContractInvalid: requiredness must be required or informational")
    result["requiredness"] = requiredness
    result.setdefault("strategy", "Majority_Vote")
    result.setdefault("min_judges", 1)
    result.setdefault("ija_threshold", evaluation.get("ija_threshold", 0.0))
    panel = result.setdefault("judge_panel", ["default"])
    if not isinstance(panel, (list, tuple)) or not panel:
        raise ValueError("ConsensusContractInvalid: judge_panel must be nonempty")
    # Runtime contexts freeze JSON arrays/maps; normalize those internal forms
    # back to the same JSON contract used by independent artifact verification.
    panel = [dict(entry) if isinstance(entry, Mapping) else entry for entry in panel]
    result["judge_panel"] = panel
    for entry in panel:
        if not (isinstance(entry, str) and entry.strip()) and not (
            isinstance(entry, dict) and entry and all(isinstance(k, str) for k in entry)
        ):
            raise ValueError("ConsensusContractInvalid: malformed judge panel entry")
    minimum = result["min_judges"]
    if type(minimum) is not int or not 1 <= minimum <= len(panel):
        raise ValueError("ConsensusContractInvalid: min_judges must be within the panel size")
    threshold = result["ija_threshold"]
    if (
        type(threshold) not in (float, int)
        or not math.isfinite(threshold)
        or not 0 <= threshold <= 1
    ):
        raise ValueError("ConsensusContractInvalid: ija_threshold must be finite and within [0, 1]")
    return result


def panel_name(entry):
    return (
        entry
        if isinstance(entry, str)
        else str(entry.get("name") or entry.get("provider") or "judge")
    )


def aggregate_consensus(contract, votes):
    """Recompute the existing strategy semantics; never trust a claimed PASS."""
    scores = []
    if not isinstance(votes, list):
        raise ValueError("ConsensusEvidenceInvalid: votes must be a list")
    if votes and len(votes) != len(contract["judge_panel"]):
        raise ValueError("ConsensusEvidenceInvalid: panel/vote inventory mismatch")
    for index, vote in enumerate(votes):
        if not isinstance(vote, dict) or vote.get("judge") != panel_name(
            contract["judge_panel"][index]
        ):
            raise ValueError("ConsensusEvidenceInvalid: judge identity/order mismatch")
        if vote.get("status") == "VOTED":
            score = vote.get("score")
            if type(score) not in (int, float) or not math.isfinite(score) or not 0 <= score <= 1:
                raise ValueError("ConsensusEvidenceInvalid: invalid judge score")
            scores.append(score)
        elif vote.get("status") not in ("UNAVAILABLE", "ERROR"):
            raise ValueError("ConsensusEvidenceInvalid: invalid vote state")
    result = {"evaluated": False, "status": "NOT_EVALUATED", "quorum_satisfied": False}
    if len(scores) < contract["min_judges"]:
        return result
    result.update(evaluated=True, quorum_satisfied=True)
    strategy = contract["strategy"]
    pass_votes = sum(score >= 0.5 for score in scores)
    if strategy == "Majority_Vote":
        verdict = "PASS" if pass_votes > len(scores) - pass_votes else "FAIL"
        result["tally"] = {"pass": pass_votes, "fail": len(scores) - pass_votes}
    elif strategy == "Absolute_Unanimity":
        buckets = sorted({round(score, 2) for score in scores})
        verdict = "PASS" if len(buckets) == 1 and pass_votes == len(scores) else "INCONCLUSIVE"
        result["tally"] = {"buckets": buckets}
    elif strategy == "Weighted_Average":
        # Existing equal-weight semantics retained; unequal weights are not implemented.
        result["mean_score"] = round(sum(scores) / len(scores), 4)
        verdict = "PASS" if result["mean_score"] >= 0.5 else "FAIL"
    else:
        return dict(result, evaluated=False, status="NOT_EVALUATED")
    agreement = round(1.0 - (max(scores) - min(scores)), 4)
    return dict(
        result,
        verdict=verdict,
        agreement=agreement,
        status="INCONCLUSIVE" if agreement < contract["ija_threshold"] else verdict,
    )


def consensus_oracle(contract, result):
    from .execution_ir import OracleResult

    computed = aggregate_consensus(contract, result.get("votes"))
    for key, value in computed.items():
        if result.get(key) != value or (
            isinstance(value, bool) and type(result.get(key)) is not bool
        ):
            raise ValueError(f"ConsensusEvidenceInvalid: contradictory {key}")
    if result.get("configuration") != contract:
        raise ValueError("ConsensusEvidenceInvalid: configuration differs from preflight contract")
    return OracleResult(
        oracle_id=CONSENSUS_ORACLE_ID,
        scenario_node_id="workflow",
        resolver="consensus",
        requiredness=contract["requiredness"].upper(),
        outcome=computed["status"],
        expected=contract,
        observed=result,
        error=result.get("reason"),
    ).to_dict()


def consensus_evidence_failures(scenario, events, *, execution_manifest=None, terminal_seq=None):
    """Validate typed consensus evidence against preflight configuration, without a judge call."""
    try:
        contract = normalize_consensus((scenario or {}).get("evaluation", {}))
        execution = execution_manifest or {}
        metadata = execution.get("metadata") or {}
        if metadata.get("consensus") != contract:
            raise ValueError("ConsensusContractMismatch: execution manifest differs from scenario")
        records = []
        for event in events or []:
            data = dict(event.get("data") or {}) if isinstance(event.get("data"), dict) else {}
            data.update({k: v for k, v in event.items() if k != "data"})
            if (
                event.get("event") == "assertion_evaluated"
                and data.get("oracle_id") == CONSENSUS_ORACLE_ID
            ):
                if terminal_seq is not None and (
                    type(event.get("_seq")) is not int or event["_seq"] > terminal_seq
                ):
                    raise ValueError(
                        "ConsensusEvidenceInvalid: result outside finalization boundary"
                    )
                records.append(data)
        if contract is None:
            if records:
                raise ValueError("ConsensusContractMismatch: undeclared consensus evidence")
            return []
        attempts = (execution.get("runtime_config") or {}).get("attempts", 1)
        if type(attempts) is not int or attempts < 1:
            raise ValueError("ConsensusEvidenceInvalid: invalid attempt inventory")
        if any(type(r.get("attempt_number")) is not int for r in records):
            raise ValueError("ConsensusEvidenceInvalid: attempt_number must be an integer")
        if len(records) != attempts or sorted(r.get("attempt_number", 0) for r in records) != list(
            range(1, attempts + 1)
        ):
            raise ValueError(
                "ConsensusEvidenceMissing: exactly one result per declared attempt required"
            )
        for record in records:
            oracle = consensus_oracle(contract, record.get("observed") or {})
            for key, value in oracle.items():
                if record.get(key) != value:
                    raise ValueError(f"ConsensusEvidenceInvalid: contradictory oracle {key}")
            if contract["requiredness"] == "required" and oracle["outcome"] != "PASS":
                raise ValueError(
                    f"RequiredConsensusNotAccepted: {oracle['outcome']}: {oracle['error']}"
                )
        return []
    except (ValueError, TypeError, AttributeError, KeyError) as error:
        return [f"ConsensusVerificationFailed: {error}"]
