"""Functional arithmetic reference agent shared by the protocol exercise."""

import json
import re
import sys


def answer(payload):
    match = re.fullmatch(r"ADD (-?\d+) (-?\d+)", payload.get("task_description", ""))
    if not match:
        raise ValueError("Expected ADD followed by two integers")
    return {"action": "final_answer", "content": str(int(match[1]) + int(match[2]))}


if __name__ == "__main__":
    print(json.dumps(answer(json.load(sys.stdin))))
