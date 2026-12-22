"""Provider-native leaderboard aggregation."""

from typing import Any


class LeaderboardGenerator:
    """Aggregate provider-owned manifests and events into leaderboard rows."""

    @staticmethod
    def _collect_stats(
        run_store: Any,
        min_pass_rate: float = 0.0,
        context: dict[str, Any] | None = None,
        include_summary_fallback: bool = False,
    ) -> list[dict[str, Any]]:
        stats: list[dict[str, Any]] = []
        ctx_kwargs = {"context": context} if context is not None else {}
        for run in run_store.list_runs(limit=10_000, **ctx_kwargs):
            run_id = run.get("run_id")
            if not isinstance(run_id, str):
                continue
            if hasattr(run_store, "get_run") and run_store.get_run(run_id, **ctx_kwargs) is None:
                continue
            manifest = run_store.get_manifest(run_id, **ctx_kwargs) or {}
            events = run_store.get_events(run_id, offset=0, limit=10_000_000, **ctx_kwargs)
            metadata = (
                manifest.get("metadata") if isinstance(manifest.get("metadata"), dict) else {}
            )
            start = next((event for event in events if event.get("event") == "run_start"), {})
            start_metadata = (
                start.get("metadata") if isinstance(start.get("metadata"), dict) else {}
            )
            execution_manifest = (
                manifest.get("execution_manifest")
                if isinstance(manifest.get("execution_manifest"), dict)
                else {}
            )
            agent_config = (
                execution_manifest.get("agent_config")
                if isinstance(execution_manifest.get("agent_config"), dict)
                else {}
            )
            agent_name = (
                metadata.get("agent_name")
                or manifest.get("agent_name")
                or start_metadata.get("agent_name")
                or run.get("agent")
                or run.get("agent_id")
                or agent_config.get("agent_name")
                or agent_config.get("agent_id")
                or "unknown"
            )
            evaluations = [event for event in events if event.get("event") == "evaluation"]
            scores: dict[str, list[float]] = {}
            if evaluations:
                grouped: dict[str, list[bool]] = {}
                for event in evaluations:
                    task_id = str(event.get("task_id") or len(grouped))
                    grouped.setdefault(task_id, []).append(bool(event.get("success", False)))
                total = len(grouped)
                successful = sum(all(results) for results in grouped.values())
                pass_rate = successful / total * 100 if total else 0.0
                for event in evaluations:
                    metric, score = event.get("metric"), event.get("value", event.get("score"))
                    if metric and isinstance(score, (int, float)):
                        scores.setdefault(str(metric), []).append(float(score))
            else:
                if not include_summary_fallback:
                    continue
                finalization = next(
                    (
                        (event.get("data") or {}).get("finalization", {})
                        for event in reversed(events)
                        if event.get("event") in {"run_end", "end"}
                        and isinstance(event.get("data"), dict)
                    ),
                    {},
                )
                raw_score = run.get("score")
                if raw_score is None:
                    raw_score = manifest.get("score", finalization.get("score"))
                if raw_score is None:
                    continue
                try:
                    pass_rate = float(raw_score)
                except (TypeError, ValueError):
                    continue
                if pass_rate <= 1:
                    pass_rate *= 100
                outcome = str(run.get("result_status") or finalization.get("outcome") or "").upper()
                total = 1
                successful = 0 if outcome in {"FAIL", "FAILED", "ATTESTED_FAIL"} else 1

            if pass_rate < min_pass_rate:
                continue
            certified = bool(
                manifest.get("certification")
                or manifest.get("certificate")
                or (
                    include_summary_fallback
                    and (manifest.get("signature") or manifest.get("provenance_chain"))
                )
            )
            stats.append(
                {
                    "run_id": run_id,
                    "agent": agent_name,
                    "agent_display": f"🏅 {agent_name}" if certified else agent_name,
                    "pass_rate": round(pass_rate, 1),
                    "successful_tasks": successful,
                    "total_tasks": total,
                    "tasks": f"{successful}/{total}",
                    "certified": certified,
                    "metrics": {
                        metric: round(sum(values) / len(values), 3)
                        for metric, values in scores.items()
                    },
                    "evidence_source": "provider",
                }
            )
        return sorted(stats, key=lambda row: row["pass_rate"], reverse=True)

    @staticmethod
    def generate_data(
        run_store: Any,
        min_pass_rate: float = 0.0,
        context: dict[str, Any] | None = None,
        include_summary_fallback: bool = False,
    ) -> list[dict[str, Any]]:
        return LeaderboardGenerator._collect_stats(
            run_store,
            min_pass_rate=min_pass_rate,
            context=context,
            include_summary_fallback=include_summary_fallback,
        )

    @staticmethod
    def generate_markdown(run_store: Any, min_pass_rate: float = 50.0) -> str:
        stats = LeaderboardGenerator._collect_stats(run_store, min_pass_rate=min_pass_rate)
        if not stats:
            return (
                "# 🏆 Agent Evaluation Leaderboard\n\n> No qualifying provider-owned runs found.\n"
            )
        lines = [
            "# 🏆 Agent Evaluation Leaderboard",
            "",
            "| Rank | Agent | Pass Rate | Success/Total | Evidence |",
            "| :--- | :--- | :--- | :--- | :--- |",
        ]
        for index, row in enumerate(stats, 1):
            lines.append(
                f"| {index}. | **{row['agent_display']}** | {row['pass_rate']:.1f}% | "
                f"{row['tasks']} | provider |"
            )
        return "\n".join(lines) + "\n"


def run_leaderboard(run_store: Any, output_file: str = "LEADERBOARD.md") -> None:
    """Write a presentation artifact derived from provider-owned records."""
    content = LeaderboardGenerator.generate_markdown(run_store)
    with open(output_file, "w", encoding="utf-8") as output:
        output.write(content)
    print(f"[OK] Leaderboard generated: {output_file}")
