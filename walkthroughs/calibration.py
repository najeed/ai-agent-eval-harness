"""Explicit trace-bound label review and held-out calibration; no invented human labels."""

import argparse
import hashlib
import io
import json
import math
import sys
from contextlib import redirect_stdout
from datetime import UTC, datetime
from pathlib import Path


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def save(path, value):
    with Path(path).open("x", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2)
        stream.write("\n")


def verify_sources(samples):
    ids, runs = set(), set()
    for sample in samples:
        if sample["id"] in ids or sample["run_id"] in runs:
            raise ValueError("Duplicate case or source run: selection/validation must be disjoint")
        ids.add(sample["id"])
        runs.add(sample["run_id"])
        for name in ("trace", "source_trace"):
            if digest(sample[name]) != sample[name + "_sha256"]:
                raise ValueError("Source changed since evaluation: " + sample[name])
        if sample["split"] not in {"selection", "validation"}:
            raise ValueError("Each example must have an explicit dataset split")
        if type(sample["score"]) not in (int, float) or not 0 <= sample["score"] <= 1:
            raise ValueError("Invalid observed judge score")
        evaluations = [
            json.loads(line)
            for line in Path(sample["trace"]).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        if (
            len(evaluations) != 1
            or evaluations[0].get("task_id") != sample["id"]
            or evaluations[0].get("value") != sample["score"]
        ):
            raise ValueError("Dataset score is not bound to the actual judge evaluation")


def metrics(rows, threshold):
    tp = sum(row["score"] >= threshold and row["label"] == 1 for row in rows)
    fp = sum(row["score"] >= threshold and row["label"] == 0 for row in rows)
    fn = sum(row["score"] < threshold and row["label"] == 1 for row in rows)
    return {
        "samples": len(rows),
        "threshold": threshold,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "f1": 2 * tp / (2 * tp + fp + fn) if 2 * tp + fp + fn else 0.0,
        "mae": sum(abs(row["score"] - row["label"]) for row in rows) / len(rows),
    }


def ranks(values):
    ordered = sorted(set(values))
    return (
        [
            sum(index + 1 for index, item in enumerate(sorted(values)) if item == value)
            / values.count(value)
            for value in values
        ]
        if ordered
        else []
    )


def spearman(rows):
    x, y = ranks([row["score"] for row in rows]), ranks([row["label"] for row in rows])
    mx, my = sum(x) / len(x), sum(y) / len(y)
    denominator = math.sqrt(sum((v - mx) ** 2 for v in x) * sum((v - my) ** 2 for v in y))
    return (
        sum((a - mx) * (b - my) for a, b in zip(x, y, strict=True)) / denominator
        if denominator
        else None
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    prepare = sub.add_parser("prepare")
    prepare.add_argument("--source", type=Path, required=True, help="Actual judges-results.json")
    prepare.add_argument("--output", type=Path, required=True)
    review = sub.add_parser("review")
    review.add_argument("--input", type=Path, required=True)
    review.add_argument(
        "--decisions",
        type=Path,
        required=True,
        help="JSON mapping each case to label (0/1) and nonempty reason",
    )
    review.add_argument("--reviewer", required=True)
    review.add_argument("--review-kind", choices=["human", "automation-test"], default="human")
    review.add_argument("--output", type=Path, required=True)
    evaluate = sub.add_parser("evaluate")
    evaluate.add_argument("--input", type=Path, required=True)
    evaluate.add_argument("--output", type=Path, required=True)
    evaluate.add_argument("--allow-test-review", action="store_true")
    args = parser.parse_args()
    if args.command == "prepare":
        source = json.loads(args.source.read_text(encoding="utf-8"))
        samples = source["llm_evaluations"]
        verify_sources(samples)
        save(
            args.output,
            {
                "status": "unreviewed",
                "source": str(args.source.resolve()),
                "source_sha256": digest(args.source),
                "samples": [{**sample, "label": None, "review_reason": None} for sample in samples],
            },
        )
        print("Review each expected/observed pair and source trace; no label has been approved")
        return 0
    data = json.loads(args.input.read_text(encoding="utf-8"))
    verify_sources(data["samples"])
    if digest(data["source"]) != data["source_sha256"]:
        raise ValueError("Judge result source changed")
    original = json.loads(Path(data["source"]).read_text(encoding="utf-8"))["llm_evaluations"]
    if len(original) != len(data["samples"]) or any(
        any(sample.get(key) != value for key, value in source.items())
        for sample, source in zip(data["samples"], original, strict=True)
    ):
        raise ValueError("Evaluation fields and dataset splits are immutable during label review")
    if args.command == "review":
        if data["status"] != "unreviewed" or not args.reviewer.strip():
            raise ValueError("Review requires an unreviewed draft and an identified reviewer")
        decisions = json.loads(args.decisions.read_text(encoding="utf-8"))
        if set(decisions) != {sample["id"] for sample in data["samples"]}:
            raise ValueError("Every case needs an explicit decision; no inferred/default labels")
        for sample in data["samples"]:
            decision = decisions[sample["id"]]
            if (
                type(decision.get("label")) is not int
                or decision["label"] not in (0, 1)
                or not str(decision.get("reason", "")).strip()
            ):
                raise ValueError("Each decision needs binary label and review reason")
            sample.update(label=decision["label"], review_reason=decision["reason"])
        data.update(
            status="reviewed",
            review={
                "reviewer": args.reviewer,
                "kind": args.review_kind,
                "recorded_at": datetime.now(UTC).isoformat(),
                "draft_sha256": digest(args.input),
                "decisions_sha256": digest(args.decisions),
                "identity_boundary": (
                    "self-identified reviewer metadata; not authenticated identity attestation"
                ),
            },
        )
        save(args.output, data)
        return 0
    if data["status"] != "reviewed" or not data.get("review"):
        raise ValueError("Calibration requires explicit completed label review")
    if data["review"]["kind"] != "human" and not args.allow_test_review:
        raise ValueError("Automation-test labels are not human-reviewed calibration")
    selection = [row for row in data["samples"] if row["split"] == "selection"]
    validation = [row for row in data["samples"] if row["split"] == "validation"]
    if (
        not selection
        or not validation
        or any(
            type(row["label"]) is not int or row["label"] not in (0, 1) for row in data["samples"]
        )
    ):
        raise ValueError("Both datasets and explicit binary labels are required")
    candidates = sorted({0.0, 0.5, 1.0, *[row["score"] for row in selection]})
    threshold = max(candidates, key=lambda value: (metrics(selection, value)["f1"], value))
    # Execute the existing Runtime calibration API as well as independently report
    # held-out metrics. Its console labels are not treated as a statistical contract.
    from eval_runner.calibrator import run_calibration_events

    runtime_output = io.StringIO()
    with redirect_stdout(runtime_output):
        run_calibration_events(
            [
                {
                    "event": "evaluation",
                    "task_id": row["id"],
                    "value": row["score"],
                    "metadata": {"human": False},
                }
                for row in selection
            ]
            + [
                {
                    "event": "evaluation",
                    "task_id": row["id"],
                    "value": row["label"],
                    "metadata": {"human": True},
                }
                for row in selection
            ]
        )
    save(
        args.output,
        {
            "scope": data["review"]["kind"],
            "reviewed_dataset_sha256": digest(args.input),
            "selection": metrics(selection, threshold),
            "validation": metrics(validation, threshold),
            "validation_fixed_0_5": metrics(validation, 0.5),
            "validation_spearman_rho": spearman(validation),
            "threshold_chosen_using": "selection only; held-out cases never fitted",
            "runtime_calibration_console": runtime_output.getvalue(),
            "runtime_console_caveat": (
                "Runtime's Rho label computes Pearson; Baseline F1 prints optimized F1. "
                "Structured metrics above use explicit definitions."
            ),
            "limitation": "Small tutorial dataset; no universal thresholds or deployment advice",
        },
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
