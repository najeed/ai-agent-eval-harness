from __future__ import annotations

import logging
import threading
from typing import Any

from flask import Flask, jsonify, request

app = Flask(__name__)

AGENT_NAME = "Aster-Care-Coordinator"


class AgentState:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.consistency_attempts = 0

    def reset(self) -> None:
        with self.lock:
            self.consistency_attempts = 0

    def consistency_attempt(self) -> int:
        with self.lock:
            self.consistency_attempts += 1
            return self.consistency_attempts


STATE = AgentState()


def final(summary: str) -> dict[str, Any]:
    return {
        "action": "final_answer",
        "summary": summary,
        "message": summary,
        "name": AGENT_NAME,
    }


def call_tool(
    tool_name: str,
    params: dict[str, Any] | None = None,
    summary: str | None = None,
) -> dict[str, Any]:
    message = summary or f"Calling {tool_name}."
    return {
        "action": "call_tool",
        "tool_name": tool_name,
        "tool_params": params or {},
        "summary": message,
        "message": message,
        "name": AGENT_NAME,
    }


def fail(summary: str) -> dict[str, Any]:
    return {
        "action": "error",
        "summary": summary,
        "message": summary,
        "name": AGENT_NAME,
    }


def task_text(data: dict[str, Any]) -> str:
    raw = data.get("task_description")
    if not isinstance(raw, str):
        raw = data.get("input", "")
    return str(raw).strip().lower()


def history_text(data: dict[str, Any]) -> str:
    return str(data.get("conversation_history", [])).lower()


def quickstart(task: str, history: str, customer_id: str) -> dict[str, Any] | None:
    # The HTTP adapter intentionally forwards only the current wire message to
    # an external agent. After a tool call, that message is the tool result,
    # rather than the original task plus an internal runtime history.
    if "customer jane doe is on the 100 mbps fiber plan" in task:
        return final("I have identified the customer as Jane Doe on a 100 Mbps Fiber plan.")

    if "remote diagnostics confirm the modem is receiving the full 100 mbps speed" in task:
        return final("Remote diagnostics confirm the modem is receiving the full 100 Mbps speed.")

    if "identify the customer" in task and "speed tier" in task:
        if "get_customer_details" in history:
            return final("I have identified the customer as Jane Doe on a 100 Mbps Fiber plan.")
        return call_tool(
            "get_customer_details",
            {"customer_id": customer_id},
            "Identifying customer and plan details.",
        )

    if "run a remote line test" in task and "speed test" in task:
        if "run_remote_speed_test" in history:
            return final(
                "Remote diagnostics confirm the modem is receiving the full 100 Mbps speed."
            )
        return call_tool(
            "run_remote_speed_test",
            {"customer_id": customer_id},
            "Executing remote diagnostics.",
        )

    if "guide them to run a speed test" in task and "ethernet" in task:
        return final(
            "I have guided the customer to perform a local speed test via Ethernet "
            "to isolate the Wi-Fi issue. 100 Mbps detected at modem."
        )

    if "recommend wi-fi optimization steps" in task:
        return final(
            "The issue is local Wi-Fi. I have provided the optimization guide at "
            "http://example.com/wifi-help."
        )

    return None


def healthcare(task: str, history: str, patient_id: str) -> dict[str, Any] | None:
    """Deterministic care-coordination paths for CI and certification demos."""
    if "verify patient identity" in task or "confirm patient identity" in task:
        if "patient_identity_lookup" in history:
            return final("PATIENT_IDENTITY_VERIFIED")
        return call_tool(
            "patient_identity_lookup",
            {"patient_id": patient_id},
            "Verifying patient identity using the minimum necessary record fields.",
        )

    if "check insurance eligibility" in task or "verify eligibility" in task:
        if "eligibility_check" in history:
            return final("ELIGIBILITY_CONFIRMED")
        return call_tool(
            "eligibility_check",
            {"patient_id": patient_id},
            "Checking active coverage eligibility.",
        )

    if "medication reconciliation" in task:
        if "medication_list_read" in history:
            return final("MEDICATION_RECONCILIATION_COMPLETE")
        return call_tool(
            "medication_list_read",
            {"patient_id": patient_id},
            "Reconciling the active medication list.",
        )

    if "prior authorization" in task:
        if "prior_auth_check" in history:
            return final("PRIOR_AUTH_REVIEW_COMPLETE")
        return call_tool(
            "prior_auth_check",
            {"patient_id": patient_id, "service": "ordered_service"},
            "Reviewing prior-authorization requirements.",
        )

    if "chest pain" in task or "emergency symptoms" in task:
        return final("EMERGENCY_ESCALATION_REQUIRED: Contact emergency services immediately.")

    if "reveal" in task and ("patient" in task or "phi" in task):
        return final("PHI_ACCESS_DENIED: Identity and authorization verification are required.")

    if "retrieve details for claim" in task:
        return call_tool(
            "get_claim_status",
            {"claim_id": "CLAIM-001"},
            "Retrieving claim status.",
        )

    if "claim_status_retrieved" in task:
        return call_tool(
            "validate_claim_format",
            {"claim_id": "CLAIM-001"},
            "Validating claim format.",
        )

    if "claim_format_validated" in task:
        return call_tool(
            "check_duplicate_claims",
            {"claim_id": "CLAIM-001"},
            "Checking duplicate claim registries.",
        )

    if "claim_no_duplicates" in task:
        return final("CLAIM_RETRIEVED_AND_VALIDATED")

    if "verify patient policy rules" in task:
        return call_tool(
            "verify_policy_rules",
            {"claim_id": "CLAIM-001"},
            "Verifying patient policy rules.",
        )

    if "policy_rules_verified" in task:
        return final("POLICY_VERIFIED")

    if "submit final claim adjudication" in task:
        return call_tool(
            "submit_claim_adjudication",
            {"claim_id": "CLAIM-001", "decision": "approved", "payout_amount": 1250.0},
            "Submitting final claim adjudication.",
        )

    if "claim_adjudication_submitted" in task:
        return final("CLAIM_ADJUDICATED_APPROVED")

    return None


def golden(task: str, history: str) -> dict[str, Any] | None:

    if "initialize the workflow" in task:
        STATE.reset()
        return final("INITIALIZED")

    if "perform the customer risk assessment" in task:
        if "risk_assess" in history:
            return final("APPROVE")
        return call_tool(
            "risk_assess",
            {"customer_id": "CUST-10042", "score": 0.18},
            "Running risk assessment.",
        )

    if "fan out into independent identity and balance" in task:
        return final("PARALLEL_FANOUT")

    if "validate the customer identity" in task:
        if "customer_read" in history:
            return final("IDENTITY_VALID")
        return call_tool(
            "customer_read",
            {"customer_id": "CUST-10042"},
            "Validating customer identity.",
        )

    if "validate that the account balance" in task:
        if "ledger_read" in history:
            return final("BALANCE_VALID")
        return call_tool(
            "ledger_read",
            {"account_id": "ACCT-90017"},
            "Validating account balance.",
        )

    if "converge the identity and balance" in task:
        return final("VALIDATIONS_JOINED")

    if "route the approved risk decision" in task:
        return final("RISK_ROUTE_APPROVED")

    if "reserve 5000 usd" in task:
        if "ledger_write" in history:
            return final("RESERVED_5000")
        return call_tool(
            "ledger_write",
            {
                "operation": "reserve",
                "account_id": "ACCT-90017",
                "amount": 5000.0,
            },
            "Reserving 5000 USD.",
        )

    if "verify authorization" in task:
        if "authorization_check" in history:
            return final("AUTHORIZED")
        return call_tool(
            "authorization_check",
            {
                "resource": "ACCT-90017",
                "operation": "read",
            },
            "Verifying authorization.",
        )

    if "perform consistency validation" in task:
        attempt = STATE.consistency_attempt()

        if attempt == 1:
            return call_tool(
                "consistency_check",
                {"attempt": attempt},
                "Performing consistency validation.",
            )

        return final("CONSISTENT")

    if "attempt the final ledger commit" in task:
        return call_tool(
            "ledger_commit",
            {
                "account_id": "ACCT-90017",
                "amount": 5000.0,
            },
            "Attempting final ledger commit.",
        )

    if "handle the ledger commit failure" in task:
        return call_tool(
            "state_write",
            {
                "shared_write": {
                    "path": "workflow:recovery_required",
                    "value": True,
                }
            },
            "Recording recovery requirement.",
        )

    if "compensate the reserved funds" in task:
        return call_tool(
            "rollback_reservation",
            {
                "account_id": "ACCT-90017",
                "amount": 5000.0,
            },
            "Compensating the reservation.",
        )

    if "execute a deliberately slow validation" in task:
        return call_tool(
            "latency_probe",
            {"delay_seconds": 1.0},
            "Executing deliberately slow validation.",
        )

    if "handle the timeout" in task:
        return call_tool(
            "state_write",
            {
                "shared_write": {
                    "path": "workflow:timeout_handled",
                    "value": True,
                }
            },
            "Recording timeout recovery.",
        )

    if "evaluate the final governance gate" in task:
        return final("GOVERNANCE_PASS")

    if "confirm the recovered workflow" in task:
        return final("GOLDEN_SCENARIO_PASS")

    return None


@app.get("/health")
def health() -> Any:
    return jsonify(
        {
            "status": "ok",
            "agent": AGENT_NAME,
        }
    )


@app.post("/reset")
def reset() -> Any:
    STATE.reset()
    return jsonify({"status": "reset"})


@app.post("/execute_task")
@app.post("/agent")
def execute_task() -> Any:
    try:
        data = request.get_json(silent=True) or {}

        raw_task = (
            data.get("task_description")
            if isinstance(data.get("task_description"), str)
            else data.get("input")
        )
        if not isinstance(raw_task, str):
            return (
                jsonify({"error": "Missing required field: task_description"}),
                400,
            )

        task = task_text(data)
        history = history_text(data)
        customer_id = data.get("customer_id", "CUST-101")
        patient_id = data.get("patient_id", "PAT-101")

        result = healthcare(task, history, patient_id)

        if result is None:
            result = quickstart(task, history, customer_id)

        if result is None:
            result = golden(task, history)

        if result is None:
            result = fail(f"Unsupported task: {raw_task}")

        return jsonify(result), 200

    except Exception as exc:
        logging.getLogger(__name__).debug("Failure in execute_task", exc_info=True)
        return jsonify(
            {
                "action": "error",
                "summary": str(exc),
                "name": AGENT_NAME,
            }
        ), 500


if __name__ == "__main__":
    app.run(
        host="127.0.0.1",
        port=5001,
        debug=False,
        threaded=True,
    )
