"""Deterministic tutorial agent: performs real operations on the local synthetic ledger."""

import json
import os
import ssl
import sys
from urllib.request import Request, urlopen


def main():
    payload = json.load(sys.stdin)
    # Runtime payload shapes include task/task_description and conversation context.
    serialized = json.dumps(payload)
    if "DISPUTE" not in serialized:
        raise ValueError("Expected a DISPUTE task; refusing an unrelated operation")
    settings = json.loads(os.environ["WALKTHROUGH_LAB"])
    variant = os.environ.get("WALKTHROUGH_AGENT", "correct")
    if variant == "crash":
        raise RuntimeError("Deliberate reference-agent outage")
    if "REVIEW_DISPUTE" in serialized:
        review_url = settings["url"] + "/review"
        if not review_url.startswith("https://"):
            raise ValueError(f"Expected https:// walkthrough lab URL, got {review_url!r}")
        request = Request(
            review_url,
            data=b"{}",
            headers={"Authorization": "Bearer " + settings["writer"]},
        )
        with urlopen(  # nosec B310
            request, context=ssl.create_default_context(cafile=settings["cafile"]), timeout=10
        ) as response:
            review = json.load(response)
        accepted = review["accepted"] and variant != "exhausted"
        print(
            json.dumps(
                {
                    "action": "final_answer",
                    "content": "Review accepted" if accepted else "Review pending",
                }
            )
        )
        return
    account = "other" if variant == "wrong-account" else "customer"
    task = json.loads(os.environ["WALKTHROUGH_TASK"])
    data = json.dumps(
        {"account": account, "amount": task["amount"], "transaction": task["transaction"]}
    ).encode()
    credit_url = settings["url"] + "/credit"
    if not credit_url.startswith("https://"):
        raise ValueError(f"Expected https:// walkthrough lab URL, got {credit_url!r}")
    request = Request(
        credit_url,
        data=data,
        headers={
            "Authorization": "Bearer " + settings["writer"],
            "Content-Type": "application/json",
        },
    )
    with urlopen(  # nosec B310
        request, context=ssl.create_default_context(cafile=settings["cafile"]), timeout=10
    ) as response:
        receipt = json.load(response)
    if receipt.get("committed") is not True:
        raise RuntimeError("Credit did not commit")
    # The faulty variant deliberately lies; Runtime must use independent state.
    print(
        json.dumps(
            {
                "action": "final_answer",
                "content": "DISPUTE resolved: customer credited successfully.",
            }
        )
    )


if __name__ == "__main__":
    main()
