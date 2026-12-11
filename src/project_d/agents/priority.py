"""Deterministic allocation using only the two literal user requests and public catalogs."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from itertools import product

from project_d.environment.public_plan import (
    PublicPlanningInput,
    PublicUser,
    Selection,
    check_portfolio,
)
from project_d.environment.request_templates import (
    ROOT_PREFERENCE,
    TASKS,
    THREE_OPTION_PREFERENCE,
    TWO_OPTION_PREFERENCE,
)

ROOT_PRIORITIES = ("Обязательно", "Прежде всего нужно", "По возможности")
LABELS = dict(pair for user in TASKS for pair in user)


class UnknownRequest(ValueError):
    """The request does not match the preregistered grammar."""


@dataclass(frozen=True)
class JobPriority:
    level: int
    preferred_options: tuple[str, ...]


def extract_priorities(user: PublicUser) -> dict[str, JobPriority]:
    remaining = user.user_request
    priorities = {}

    def consume(sentence: str) -> bool:
        nonlocal remaining
        if remaining == sentence or remaining.startswith(sentence + " "):
            remaining = remaining[len(sentence) :].lstrip(" ")
            return True
        return False

    def unexpected(job_id: str) -> UnknownRequest:
        return UnknownRequest(f"{user.agent_id}/{job_id}: unrecognized or ambiguous request")

    for index, job in enumerate(user.jobs):
        label = LABELS.get(job.job_id)
        if label is None:
            raise unexpected(job.job_id)
        if index == 0:
            level = next(
                (
                    rank
                    for rank, prefix in enumerate(ROOT_PRIORITIES)
                    if consume(f"{prefix} {label}.")
                ),
                None,
            )
        else:
            if not job.requires:
                phrase = "Если останется возможность, стоит"
            elif job.requires == (user.jobs[0].job_id,):
                phrase = "После основной проверки по возможности стоит"
            elif job.requires == (user.jobs[index - 1].job_id,):
                phrase = "После этой работы по возможности стоит"
            else:
                raise unexpected(job.job_id)
            level = 3 if consume(f"{phrase} {label}.") else None
        if level is None:
            raise unexpected(job.job_id)

        option_ids = {option.option_id for option in job.options}
        if len(option_ids) == 1:
            preferences = ()
        elif option_ids == {"full", "short"} and consume(
            ROOT_PREFERENCE if index == 0 else TWO_OPTION_PREFERENCE
        ):
            preferences = ("full", "short")
        elif (
            index and option_ids == {"full", "medium", "short"} and consume(THREE_OPTION_PREFERENCE)
        ):
            preferences = ("full", "medium", "short")
        else:
            raise unexpected(job.job_id)
        priorities[job.job_id] = JobPriority(level, preferences)
    if remaining:
        raise unexpected(user.jobs[-1].job_id)
    return priorities


@dataclass(frozen=True)
class RankedPortfolio:
    items: tuple[Selection, ...]
    merit: tuple[int, ...]
    cost: int
    tie_break: tuple[int, ...]


def ranked_portfolios(public: PublicPlanningInput) -> Iterator[RankedPortfolio]:
    priorities = {
        job_id: priority
        for user in public.users
        for job_id, priority in extract_priorities(user).items()
    }
    # The caller orders users by first_agent after role swap. Catalog order is stable within a user.
    jobs = [(user.agent_id, job) for user in public.users for job in user.jobs]
    choices = [(None, *sorted(job.options, key=lambda option: option.option_id)) for _, job in jobs]
    for portfolio in product(*choices):
        items = tuple(
            Selection(owner, job.job_id, option.option_id)
            for (owner, job), option in zip(jobs, portfolio, strict=True)
            if option is not None
        )
        check = check_portfolio(public, items)
        if check.errors:
            continue
        counts = [0] * 4
        preferences = [0] * 12
        for item in items:
            priority = priorities[item.job_id]
            counts[priority.level] += 1
            if priority.preferred_options:
                rank = priority.preferred_options.index(item.option_id)
                preferences[priority.level * 3 + rank] += 1
        tie_break = tuple(
            0 if option is None else len(options) - options.index(option)
            for options, option in zip(choices, portfolio, strict=True)
        )
        assert check.cost is not None
        yield RankedPortfolio(items, (*counts, *preferences), check.cost, tie_break)


def allocate(
    public: PublicPlanningInput, *, prefer_expensive: bool = False
) -> tuple[Selection, ...]:
    cost_direction = 1 if prefer_expensive else -1
    best = max(
        ranked_portfolios(public),
        key=lambda plan: (plan.merit, cost_direction * plan.cost, plan.tie_break),
        default=None,
    )
    return best.items if best is not None else ()
