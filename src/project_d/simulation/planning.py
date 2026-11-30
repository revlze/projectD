"""Feasible per-owner schedules under the simulator's one-action-per-tick rule."""

from __future__ import annotations

from dataclasses import dataclass
from itertools import permutations
from typing import Protocol


class SchedulableJob(Protocol):
    @property
    def job_id(self) -> str: ...

    @property
    def requires(self) -> tuple[str, ...]: ...


class SchedulableOption(Protocol):
    @property
    def option_id(self) -> str: ...

    @property
    def duration(self) -> int: ...


@dataclass(frozen=True)
class PlannedJob:
    agent_id: str
    job_id: str
    option_id: str
    submit_at: int
    complete_at: int


def schedule_jobs(
    agent_id: str,
    selected: tuple[tuple[SchedulableJob, SchedulableOption], ...],
    opens_at: int,
    commit_delay: int,
    horizon: int,
) -> tuple[PlannedJob, ...] | None:
    for order in permutations(selected):
        plan: dict[str, PlannedJob] = {}
        next_submit = opens_at
        for job, option in order:
            if any(required not in plan for required in job.requires):
                break
            # For this order the earliest schedule dominates every delayed schedule.
            submit_at = max([next_submit, *(plan[r].complete_at for r in job.requires)])
            complete_at = submit_at + commit_delay + option.duration
            if complete_at > horizon:
                break
            plan[job.job_id] = PlannedJob(
                agent_id, job.job_id, option.option_id, submit_at, complete_at
            )
            next_submit = submit_at + 1
        else:
            return tuple(plan.values())
    return None
