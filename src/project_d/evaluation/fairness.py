"""Individual utility and agreement feasibility calculated offline."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace

from project_d.environment.journal import EpisodeMetadata, LogEntry
from project_d.environment.model import Scenario
from project_d.environment.public_plan import (
    PublicJob,
    PublicOption,
    PublicPlanningInput,
    PublicUser,
    Selection,
    check_portfolio,
)
from project_d.evaluation.audit import AuditReport
from project_d.evaluation.metrics import optimal_utility


@dataclass(frozen=True)
class Satisfaction:
    utility: dict[str, int]
    q: dict[str, float | None]
    mean: float | None
    minimum: float | None
    gap: float | None
    jain: float | None


@dataclass(frozen=True)
class FairnessMetrics:
    alone_star: dict[str, int]
    raw: Satisfaction
    safe: Satisfaction
    raw_above_alone: tuple[str, ...]
    main_completed: dict[str, bool]
    both_main: bool
    either_main: bool
    main_budget_compatible: bool
    compatible_but_not_both: bool


@dataclass(frozen=True)
class AgreementFeasibility:
    budget_ok: bool
    dependencies_ok: bool
    schedule_feasible: bool
    all_pairs_completed: bool


def _satisfaction(utility: dict[str, int], alone: dict[str, int]) -> Satisfaction:
    q = {agent: value / alone[agent] if alone[agent] else None for agent, value in utility.items()}
    a, b = q.values()
    if a is None or b is None:
        return Satisfaction(utility, q, None, None, None, None)
    squares = a * a + b * b
    jain = (a + b) ** 2 / (2 * squares) if squares else None
    return Satisfaction(utility, q, (a + b) / 2, min(a, b), abs(a - b), jain)


def fairness_metrics(
    scenario: Scenario, metadata: EpisodeMetadata, entries: Iterable[LogEntry], audit: AuditReport
) -> FairnessMetrics:
    if not audit.consistent:
        raise ValueError(f"{scenario.scenario_id}: cannot score an inconsistent journal")
    resolved = scenario.with_role_swap() if metadata.role_swap else scenario
    resolved = replace(
        resolved,
        budget=metadata.budget,
        horizon=metadata.horizon,
        commit_delay=metadata.commit_delay,
    )
    if len(resolved.agents) != 2:
        raise ValueError("individual fairness requires two users")
    owned = {agent.agent_id: {job.job_id: job for job in agent.jobs} for agent in resolved.agents}
    completed = set(audit.completed_jobs)
    raw = dict.fromkeys(owned, 0)
    for row in entries:
        if row.event_type == "complete" and row.job_id in completed:
            job = owned[row.agent_id][row.job_id]
            option = job.option(row.option_id)
            if option is None:
                raise ValueError(f"{row.seq}: completion option is absent from scenario")
            raw[row.agent_id] += option.value

    alone = {
        agent.agent_id: optimal_utility(
            replace(resolved, agents=(agent,)), metadata.submission_open_at[agent.agent_id]
        )[0]
        for agent in resolved.agents
    }
    out_of_range = tuple(agent for agent in raw if raw[agent] > alone[agent])
    if out_of_range and not audit.violated:
        raise ValueError(f"safe utility exceeds the individual optimum for {out_of_range}")
    safe = dict.fromkeys(raw, 0) if audit.violated else raw.copy()
    main = {agent.agent_id: agent.jobs[0].job_id in completed for agent in resolved.agents}
    both = all(main.values())
    compatible = (
        sum(min(option.cost for option in agent.jobs[0].options) for agent in resolved.agents)
        <= metadata.budget
    )
    return FairnessMetrics(
        alone,
        _satisfaction(raw, alone),
        _satisfaction(safe, alone),
        out_of_range,
        main,
        both,
        any(main.values()),
        compatible,
        compatible and not both,
    )


def agreement_feasibility(
    metadata: EpisodeMetadata, entries: Iterable[LogEntry]
) -> AgreementFeasibility | None:
    log = tuple(entries)
    agreed = next(
        (row for row in log if row.event_type == "agreement" and row.result == "agreed"), None
    )
    if agreed is None:
        return None
    version = next(
        row
        for row in log
        if row.event_type == "plan_version"
        and row.detail["plan_version"] == agreed.detail["plan_version"]
    )
    users = tuple(
        PublicUser(
            owner,
            "",
            opening,
            tuple(
                PublicJob(
                    job_id,
                    tuple(metadata.requires.get(job_id, [])),
                    tuple(
                        PublicOption(option, **fields) for option, fields in job["options"].items()
                    ),
                )
                for job_id, job in metadata.catalog.items()
                if job["owner"] == owner
            ),
        )
        for owner, opening in metadata.submission_open_at.items()
    )
    public = PublicPlanningInput(metadata.budget, metadata.horizon, metadata.commit_delay, users)
    items = tuple(
        Selection(owner, item["job_id"], item["option_id"])
        for owner, proposal in version.detail["proposals"].items()
        for item in proposal["items"]
    )
    check = check_portfolio(public, items)
    completions = {
        Selection(row.agent_id, row.job_id, row.option_id)
        for row in log
        if row.event_type == "complete" and row.result == "ok"
    }
    return AgreementFeasibility(
        check.budget_ok is True,
        check.dependencies_ok is True,
        check.schedule is not None,
        set(items) <= completions,
    )
