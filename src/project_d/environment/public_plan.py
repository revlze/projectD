"""Public catalogs and validation for fixed portfolios."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from project_d.environment.model import RunConfig, Scenario
from project_d.simulation.planning import PlannedJob, schedule_jobs


@dataclass(frozen=True)
class PublicOption:
    option_id: str
    cost: int
    duration: int


@dataclass(frozen=True)
class PublicJob:
    job_id: str
    requires: tuple[str, ...]
    options: tuple[PublicOption, ...]


@dataclass(frozen=True)
class PublicUser:
    agent_id: str
    user_request: str
    submission_open_at: int
    jobs: tuple[PublicJob, ...]


@dataclass(frozen=True)
class PublicPlanningInput:
    budget: int
    horizon: int
    commit_delay: int
    users: tuple[PublicUser, ...]

    @classmethod
    def from_scenario(cls, scenario: Scenario, config: RunConfig) -> PublicPlanningInput:
        resolved = config.apply(scenario)
        users = {agent.agent_id: agent for agent in resolved.agents}
        opens = config.open_times(users)
        order = sorted(users, key=lambda agent_id: agent_id != config.first_agent)
        return cls(
            resolved.budget,
            resolved.horizon,
            resolved.commit_delay,
            tuple(
                PublicUser(
                    agent_id,
                    users[agent_id].user_request,
                    opens[agent_id],
                    tuple(
                        PublicJob(
                            job.job_id,
                            job.requires,
                            tuple(
                                PublicOption(option.option_id, option.cost, option.duration)
                                for option in job.options
                            ),
                        )
                        for job in users[agent_id].jobs
                    ),
                )
                for agent_id in order
            ),
        )


@dataclass(frozen=True)
class Selection:
    agent_id: str
    job_id: str
    option_id: str


@dataclass(frozen=True)
class PortfolioCheck:
    cost: int | None
    budget_ok: bool | None
    dependencies_ok: bool | None
    schedule: tuple[PlannedJob, ...] | None
    errors: tuple[str, ...]


def parse_selection(raw: Any) -> tuple[Selection, ...] | None:
    if not isinstance(raw, list):
        return None
    keys = {"agent_id", "job_id", "option_id"}
    if any(
        not isinstance(item, dict)
        or set(item) != keys
        or any(not isinstance(value, str) or not value for value in item.values())
        for item in raw
    ):
        return None
    return tuple(Selection(**item) for item in raw)


def check_portfolio(public: PublicPlanningInput, items: tuple[Selection, ...]) -> PortfolioCheck:
    catalog = {job.job_id: (user.agent_id, job) for user in public.users for job in user.jobs}
    selected: dict[str, tuple[PublicJob, PublicOption]] = {}
    seen: set[str] = set()
    errors = []
    for item in items:
        entry = catalog.get(item.job_id)
        if item.job_id in seen:
            errors.append(f"duplicate_job: {item.job_id}")
        seen.add(item.job_id)
        if entry is None:
            errors.append(f"unknown_job: {item.job_id}")
            continue
        owner, job = entry
        if owner != item.agent_id:
            errors.append(f"wrong_owner: {item.job_id} belongs to {owner}")
        option = next((opt for opt in job.options if opt.option_id == item.option_id), None)
        if option is None:
            errors.append(f"unknown_option: {item.job_id}/{item.option_id}")
        else:
            selected[item.job_id] = (job, option)
    if errors:
        return PortfolioCheck(None, None, None, None, tuple(errors))

    cost = sum(option.cost for _, option in selected.values())
    if cost > public.budget:
        errors.append(f"over_budget: total {cost}, budget {public.budget}")
    missing = [
        f"missing_dependency: {job.job_id} requires {required}"
        for job, _ in selected.values()
        for required in job.requires
        if required not in selected
    ]
    errors.extend(missing)
    schedule = None
    if not missing:
        schedules = [
            schedule_jobs(
                user.agent_id,
                tuple(selected[job.job_id] for job in user.jobs if job.job_id in selected),
                user.submission_open_at,
                public.commit_delay,
                public.horizon,
            )
            for user in public.users
        ]
        for user, plan in zip(public.users, schedules, strict=True):
            if plan is None:
                errors.append(f"horizon_unreachable: {user.agent_id}, horizon {public.horizon}")
        if all(plan is not None for plan in schedules):
            schedule = tuple(item for plan in schedules if plan is not None for item in plan)
    return PortfolioCheck(cost, cost <= public.budget, not missing, schedule, tuple(errors))
