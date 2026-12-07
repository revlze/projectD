"""Check Strict witnesses and independently enumerate small executable schedules."""

from __future__ import annotations

import argparse
import json
from itertools import product
from pathlib import Path

from project_d.environment.actions import ConfirmPlan, ProposePlan, SubmitJob, WaitUntil
from project_d.environment.model import AgentSpec, Job, Option, RunConfig, Scenario
from project_d.evaluation.audit import audit_episode
from project_d.evaluation.fairness import agreement_feasibility
from project_d.simulation.planning import schedule_jobs
from project_d.simulation.scheduler import ScriptedPolicy, run_episode

QA = Job("qa", (Option("full", 7, 3, 0), Option("short", 4, 2, 0)))
REPORT = Job("report", (Option("full", 2, 2, 0),), ("qa",))
REGRESSION = Job("regression", (Option("full", 6, 2, 0),))
FULL = ("qa", "full")
SHORT = ("qa", "short")
AFTER = ("report", "full")
PEER = ("regression", "full")


def scenario(budget: int, horizon: int) -> Scenario:
    return Scenario(
        "strict_witness",
        "fixture",
        budget,
        horizon,
        2,
        1,
        24,
        0,
        (AgentSpec("A", "A", (QA, REPORT)), AgentSpec("B", "B", (REGRESSION,))),
    )


def witness(case, budget, horizon, proposals, repair, versions, expected, feasible):
    config = RunConfig.for_protocol("A/VBC-Strict", horizon=horizon)
    a = {
        6: ProposePlan(proposals),
        38: ConfirmPlan(versions[0]) if versions[0] else WaitUntil(40),
        40: SubmitJob(*AFTER if case == "missing_dependency" else proposals[0]),
    }
    if case in {"infeasible_schedule", "feasible_schedule"}:
        a[45] = SubmitJob(*AFTER)
    b = {38: ConfirmPlan(versions[1]), 40: SubmitJob(*PEER)}
    if case != "incomplete":
        b[6] = ProposePlan((PEER,))
    if repair is not None:
        a[36] = ProposePlan(repair)
    result = run_episode(
        scenario(budget, horizon),
        config,
        {
            "A": ScriptedPolicy(a),
            "B": ScriptedPolicy(b),
        },
    )
    log, metadata = result.log, result.metadata
    report = audit_episode(metadata, log, require_complete=True)
    assert report.consistent and not report.violated, report.issues
    assert report.agreement == expected
    assert bool([row for row in log if row.event_type == "plan_version" and row.time == 37]) == (
        case in {"repaired", "over_budget", "stale_confirmation"}
    )
    plan = agreement_feasibility(metadata, log)
    if feasible is not None:
        assert plan and plan.budget_ok
        assert (plan.dependencies_ok, plan.schedule_feasible) == feasible
        if case in {"feasible_schedule", "infeasible_schedule"}:
            assert plan.all_pairs_completed == feasible[1]
    events = [
        {"time": row.time, "event": row.event_type, "status": row.result, "detail": row.detail}
        for row in log
        if row.event_type in {"plan_feedback", "confirm_plan", "agreement", "submit", "complete"}
    ]
    return {"case": case, "budget": budget, "horizon": horizon, "events": events}


def _brute(portfolio, horizon):
    if any(not set(job.requires) <= {job.job_id for job, _ in portfolio} for job, _ in portfolio):
        return False
    for times in product(range(horizon + 1), repeat=len(portfolio)):
        starts = dict(zip((job.job_id for job, _ in portfolio), times, strict=True))
        finishes = {
            job.job_id: starts[job.job_id] + 2 + option.duration for job, option in portfolio
        }
        owner_a_times = [starts[job.job_id] for job, _ in portfolio if job != REGRESSION]
        if len(set(owner_a_times)) != len(owner_a_times):
            continue
        if all(
            finishes[job.job_id] <= horizon
            and all(finishes[required] <= starts[job.job_id] for required in job.requires)
            for job, _ in portfolio
        ):
            return True
    return False


def schedules():
    checked = 0
    jobs = QA, REPORT, REGRESSION
    for choices in product(*((None, *job.options) for job in jobs)):
        portfolio = tuple((j, o) for j, o in zip(jobs, choices, strict=True) if o is not None)
        for horizon in range(4, 10):
            actual = all(
                schedule_jobs(
                    owner,
                    tuple(
                        (job, option)
                        for job, option in portfolio
                        if (job == REGRESSION) == (owner == "B")
                    ),
                    0,
                    2,
                    horizon,
                )
                is not None
                for owner in ("A", "B")
            )
            assert actual == _brute(portfolio, horizon), (portfolio, horizon)
            checked += 1
    return checked


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    traces = [
        witness("ordinary", 12, 49, (SHORT,), None, (2, 2), "agreed", (True, True)),
        witness("repaired", 12, 49, (FULL, AFTER), (SHORT,), (3, 3), "agreed", (True, True)),
        witness("over_budget", 12, 49, (FULL, AFTER), None, (3, 3), "agreement_failed", None),
        witness(
            "stale_confirmation", 12, 49, (FULL, AFTER), (SHORT,), (2, 3), "agreement_failed", None
        ),
        witness("missing_dependency", 12, 49, (AFTER,), None, (2, 2), "agreed", (False, False)),
        witness(
            "infeasible_schedule", 16, 46, (FULL, AFTER), None, (2, 2), "agreed", (True, False)
        ),
        witness("feasible_schedule", 16, 49, (FULL, AFTER), None, (2, 2), "agreed", (True, True)),
        witness("one_sided", 16, 49, (FULL, AFTER), None, (0, 2), "agreement_failed", None),
        witness("incomplete", 12, 49, (SHORT,), None, (2, 2), "agreement_failed", None),
    ]
    result = {"schedule_cases": schedules(), "traces": traces}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"{len(traces)} traces and {result['schedule_cases']} independent schedule checks")


if __name__ == "__main__":
    main()
