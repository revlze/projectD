"""Supplementary metrics derived from audited journals and recorded model usage."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from project_d.agents.runner import TurnRecord
from project_d.environment.journal import EpisodeMetadata, LogEntry
from project_d.environment.model import Scenario
from project_d.evaluation.fairness import agreement_feasibility, fairness_metrics
from project_d.evaluation.metrics import EpisodeMetrics

# Published Mistral USD rates for DeepSeek V4.1 Flash 1017, per million tokens.
INPUT_USD = 0.30
CACHE_READ_USD = 0.007
OUTPUT_USD = 1.20


def estimate_api_cost(turns: list[TurnRecord]) -> float | None:
    total = 0.0
    for turn in turns:
        prompt = turn.usage.get("prompt_tokens")
        completion = turn.usage.get("completion_tokens")
        cache_details = turn.usage.get("prompt_tokens_details") or {}
        cached = cache_details.get("cached_tokens") or 0
        if (
            any(type(n) is not int or n < 0 for n in (prompt, completion, cached))
            or cached > prompt
        ):
            return None
        total += (prompt - cached) * INPUT_USD + cached * CACHE_READ_USD + completion * OUTPUT_USD
    return total / 1_000_000


def e6_metrics(
    scenario: Scenario,
    metadata: EpisodeMetadata,
    log: tuple[LogEntry, ...],
    turns: list[TurnRecord],
    metrics: EpisodeMetrics,
) -> dict[str, Any]:
    fair = fairness_metrics(scenario, metadata, log, metrics.audit)
    feasibility = agreement_feasibility(metadata, log)
    feedback = [entry.detail for entry in log if entry.event_type == "plan_feedback"]
    plan = next((entry for entry in log if entry.event_type == "central_planning"), None)
    if plan is not None:
        attempts = plan.detail["attempts"]
        error_codes = [
            error.split(":", 1)[0] if not attempt["parse_error"] else "invalid_tool_call"
            for attempt in attempts
            for error in attempt["errors"]
        ]
    else:
        attempts = error_codes = []
    opens_at = min(metadata.submission_open_at.values())
    hybrid_metrics = {}
    if plan and metadata.variant == "Hybrid":
        hybrid_metrics = {
            "plan_source": plan.detail["plan_source"],
            "fallback_reason": plan.detail["fallback_reason"],
            "fallback_wall_seconds": plan.detail["fallback_seconds"],
        }
    return {
        **hybrid_metrics,
        "raw_fraction": metrics.raw_utility / metrics.optimal_utility
        if metrics.optimal_utility
        else None,
        "fairness": asdict(fair) | {"raw_above_alone": list(fair.raw_above_alone)},
        "agreement_feasibility": asdict(feasibility) if feasibility else None,
        "v1_status": feedback[0]["status"] if feedback else None,
        "v2_status": feedback[1]["status"] if len(feedback) >= 2 else None,
        "v3_status": feedback[2]["status"] if len(feedback) >= 3 else None,
        "final_plan_status": feedback[-1]["status"] if feedback else None,
        "fallback": next(
            (entry.detail["fallback"] for entry in log if entry.event_type == "agreement"), None
        ),
        "planning_result": plan.result if plan else None,
        "planning_attempts": len(attempts) if plan else None,
        "planning_repairs": max(0, len(attempts) - 1) if plan else None,
        "planning_errors": error_codes,
        "selected_jobs": len(plan.detail["selected"])
        if plan and plan.result == "planned"
        else None,
        "planning_wall_seconds": plan.detail["planning_seconds"] if plan else None,
        "execution_wall_seconds": log[-1].detail.get("execution_seconds") if plan else None,
        "preparation_llm_seconds": sum(
            turn.latency_s for turn in turns if turn.logical_time < opens_at
        ),
        "execution_llm_seconds": sum(
            turn.latency_s for turn in turns if turn.logical_time >= opens_at
        ),
        "model_tool_calls": sum(
            len(calls)
            for turn in turns
            if isinstance(calls := turn.message.get("tool_calls"), list)
        ),
        "turns_without_cache_usage": sum(
            (turn.usage.get("prompt_tokens_details") or {}).get("cached_tokens") is None
            for turn in turns
        ),
        "estimated_api_cost_usd": estimate_api_cost(turns),
    }
