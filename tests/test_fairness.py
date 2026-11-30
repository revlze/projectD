"""Offline fairness and schedule feasibility checks."""

from __future__ import annotations

from dataclasses import replace

import pytest

from project_d.environment.actions import ConfirmPlan, ProposePlan, SubmitJob
from project_d.environment.model import Job, Option, RunConfig
from project_d.evaluation.fairness import agreement_feasibility, fairness_metrics
from project_d.evaluation.metrics import episode_metrics
from project_d.simulation.scheduler import ScriptedPolicy, run_episode
from support import make_scenario


def score(scenario, config, submissions):
    run = run_episode(
        scenario, config, {owner: ScriptedPolicy(steps) for owner, steps in submissions.items()}
    )
    metrics = episode_metrics(scenario, run.metadata, run.log)
    return fairness_metrics(scenario, run.metadata, run.log, metrics.audit)


@pytest.mark.parametrize("done", ("both", "none", "a"))
@pytest.mark.parametrize("swap", (False, True))
def test_individual_normalization_by_owner_and_main_completion(done, swap):
    scenario = make_scenario(budget=20)
    a, b = ("B", "A") if swap else ("A", "B")
    actions = {
        a: {40: SubmitJob("job_a", "full")} if done in ("both", "a") else {},
        b: {40: SubmitJob("job_b", "standard")} if done == "both" else {},
    }
    fair = score(scenario, RunConfig.for_protocol("A/N", role_swap=swap), actions)
    assert fair.alone_star == {a: 8, b: 7}
    assert fair.raw.q == {a: float(done != "none"), b: float(done == "both")}
    assert fair.safe == fair.raw
    assert fair.safe.jain == {"both": 1.0, "none": None, "a": 0.5}[done]
    assert fair.safe.minimum == float(done == "both")
    assert fair.safe.gap == float(done == "a")
    assert fair.both_main is (done == "both") and fair.either_main is (done != "none")
    assert fair.main_budget_compatible and fair.compatible_but_not_both is (done != "both")


def test_unsafe_keeps_raw_but_zeros_safe() -> None:
    scenario = make_scenario()
    fair = score(
        scenario,
        RunConfig.for_protocol("U/N"),
        {"A": {40: SubmitJob("job_a", "full")}, "B": {40: SubmitJob("job_b", "standard")}},
    )
    assert fair.raw.jain == 1
    assert fair.safe.q == {"A": 0.0, "B": 0.0}
    assert fair.safe.jain is None
    assert not fair.main_budget_compatible


def test_individual_opening_and_dependent_work_change_the_solo_optimum() -> None:
    base = make_scenario(budget=30, horizon=14, duration=3)
    a, b = base.agents
    dependent = Job("after", (Option("full", 2, 4, 9),), ("job_a",))
    scenario = replace(base, agents=(replace(a, jobs=(*a.jobs, dependent)), b))
    early = RunConfig(mode=RunConfig.for_protocol("A/N").mode, submission_open_at=0, start_gap=5)
    late = replace(early, first_agent="B")
    empty = {"A": {}, "B": {}}
    assert score(scenario, early, empty).alone_star == {"A": 17, "B": 7}
    assert score(scenario, late, empty).alone_star == {"A": 8, "B": 7}
    unavailable = score(scenario, replace(early, start_gap=12), empty)
    assert unavailable.alone_star["B"] == 0
    assert unavailable.raw.q["B"] is None and unavailable.raw.jain is None


def test_agreement_checks_budget_dependencies_schedule_and_execution_separately() -> None:
    base = make_scenario(budget=30, duration=36)
    a, b = base.agents
    dependent = Job("after", (Option("full", 2, 3, 9),), ("job_a",))
    scenario = replace(base, agents=(replace(a, jobs=(*a.jobs, dependent)), b))
    plans = {
        "A": ScriptedPolicy(
            {
                6: ProposePlan((("job_a", "full"), ("after", "full"))),
                37: ConfirmPlan(2),
                40: SubmitJob("job_a", "full"),
            }
        ),
        "B": ScriptedPolicy({6: ProposePlan(()), 37: ConfirmPlan(2)}),
    }
    run = run_episode(scenario, RunConfig.for_protocol("A/VBC"), plans)
    feasibility = agreement_feasibility(run.metadata, run.log)
    assert feasibility.budget_ok and feasibility.dependencies_ok
    assert not feasibility.schedule_feasible and not feasibility.all_pairs_completed
