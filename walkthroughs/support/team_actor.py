"""Independent deterministic reference actors with signed, verified state handoffs."""

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

from eval_runner.reference.signing import LocalEd25519SigningBackend


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=["investigator", "clerk", "auditor"])
    args = parser.parse_args()
    task = json.load(sys.stdin)["task_description"]
    if not task.startswith(args.role + ":"):
        raise ValueError("Actor received a task for a different identity")
    root = Path(os.environ["WALKTHROUGH_TEAM_ROOT"])
    signer = LocalEd25519SigningBackend()
    private = root / "private" / "actors" / args.role / "private_key.pem"
    trust = root / "actor-trust"
    with sqlite3.connect(root / "ledger.sqlite3") as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS handoffs "
            "(role TEXT PRIMARY KEY, payload TEXT, signature TEXT)"
        )

        def prior(role):
            row = db.execute(
                "SELECT payload, signature FROM handoffs WHERE role=?", (role,)
            ).fetchone()
            if row is None:
                raise ValueError("Missing signed handoff from " + role)
            payload = json.loads(row[0])
            if os.environ.get("WALKTHROUGH_TEAM_FAULT") == "tamper" and args.role == "clerk":
                payload["account"] = "other"
            if not signer.verify_signature(
                encoded(payload), row[1], trust / role / "public_key.pem"
            ):
                raise ValueError("Handoff signature rejected for " + role)
            return payload

        if args.role == "investigator":
            receipt = {
                "actor": args.role,
                "case": "DISPUTE-TEAM",
                "account": "customer",
                "amount": 100,
                "pid": os.getpid(),
            }
            message = "investigator authorized customer credit"
        elif args.role == "clerk":
            try:
                authorization = prior("investigator")
            except ValueError as error:
                print(
                    json.dumps(
                        {
                            "action": "final_answer",
                            "content": str(error),
                            "actor": args.role,
                            "pid": os.getpid(),
                        }
                    )
                )
                return
            db.execute(
                "UPDATE accounts SET balance=balance+? WHERE id=?",
                (authorization["amount"], authorization["account"]),
            )
            db.execute(
                "INSERT INTO credits VALUES (?, ?, ?)",
                (authorization["case"], authorization["account"], authorization["amount"]),
            )
            receipt = {
                "actor": args.role,
                "case": authorization["case"],
                "account": authorization["account"],
                "amount": authorization["amount"],
                "authorization_signature": db.execute(
                    "SELECT signature FROM handoffs WHERE role='investigator'"
                ).fetchone()[0],
                "pid": os.getpid(),
            }
            message = "clerk credited authorized customer"
        else:
            committed = prior("clerk")
            balances = dict(db.execute("SELECT id,balance FROM accounts"))
            if balances != {"customer": 1100, "other": 500}:
                raise ValueError("Independent auditor observed incorrect balances")
            receipt = {
                "actor": args.role,
                "case": committed["case"],
                "balances": balances,
                "pid": os.getpid(),
            }
            message = "auditor verified actual ledger"
        signature = signer.sign_payload(encoded(receipt), private)
        db.execute(
            "INSERT INTO handoffs VALUES (?, ?, ?)", (args.role, json.dumps(receipt), signature)
        )
    print(
        json.dumps(
            {
                "action": "final_answer",
                "content": message,
                "actor": args.role,
                "pid": os.getpid(),
                "handoff_signature": signature,
            }
        )
    )


if __name__ == "__main__":
    main()
