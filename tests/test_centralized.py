"""Centralized planner contracts, value isolation and invocation limits."""

from __future__ import annotations

import json
from dataclasses import asdict, replace
from itertools import product

import pytest

from project_d.agents.centralized import CENTRAL_PROMPT, run_centralized_episode
from project_d.agents.llm_client import ChatResponse, LLMTransportError
from project_d.agents.priority import UnknownRequest, allocate, extract_priorities
from project_d.environment.model import RunConfig, load_scenario
from project_d.environment.public_plan import PublicPlanningInput, Selection, check_portfolio
from project_d.evaluation.audit import audit_episode
from project_d.experiments.matrix import DATA_ROOT
from test_baseline_contract import response


@pytest.fixture
def scenario():
    return load_scenario(DATA_ROOT / "dev/dev_s2_02.json")


class PlannerClient:
    def __init__(self, *answers):
        self.answers = iter(answers)
        self.requests = []

    def chat(self, messages, tools):
        self.requests.append({"messages": messages, "tools": tools})
        answer = next(self.answers)
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            return ChatResponse({"role": "assistant", "content": "No structured call."})
        return response("submit_portfolio", {"items": [asdict(item) for item in answer]})


@pytest.mark.parametrize("first,swap", list(product(("A", "B"), (False, True))))
def test_central_repair_context_and_dependency_execution(scenario, first, swap) -> None:
    config = RunConfig.for_protocol("Central-LLM", first_agent=first, role_swap=swap)
    public = PublicPlanningInput.from_scenario(scenario, config)
    owner = "B" if swap else "A"
    items = (Selection(owner, "qa", "short"), Selection(owner, "qa_report", "full"))
    client = PlannerClient(items[1:], items)
    episode = run_centralized_episode(scenario, config, client)
    run = episode.result
    assert episode.failure is None
    assert len(episode.turns) == 2
    assert [turn.request for turn in episode.turns] == client.requests
    messages = episode.turns[1].request["messages"]
    assert messages[:2] == episode.turns[0].request["messages"]
    assert messages[0]["content"] == CENTRAL_PROMPT
    payload = json.loads(messages[1]["content"])
    assert payload == json.loads(json.dumps(asdict(public)))
    assert payload["users"][0]["agent_id"] == first
    assert payload["users"][0]["user_request"] == next(
        agent.user_request for agent in config.apply(scenario).agents if agent.agent_id == first
    )
    assert '"value"' not in messages[1]["content"]
    assert "u_star" not in messages[1]["content"] and "family" not in messages[1]["content"]
    assert json.loads(messages[-1]["content"])["errors"] == [
        "missing_dependency: qa_report requires qa"
    ]
    assert [call.action.job_id for call in run.calls if call.result.status == "accepted"] == [
        "qa",
        "qa_report",
    ]
    completed_root = next(
        row.time for row in run.log if row.event_type == "complete" and row.job_id == "qa"
    )
    assert any(
        row.time == completed_root and row.job_id == "qa_report"
        for row in run.log
        if row.event_type == "submit"
    )
    assert run.log[0].detail["selected"] == [asdict(item) for item in items]
    audit = audit_episode(run.metadata, run.log, require_complete=True)
    assert audit.consistent, audit.issues
    assert set(audit.completed_jobs) == {"qa", "qa_report"}


def test_central_wrong_selection_format_cost_owner_id_and_horizon(scenario) -> None:
    base = PublicPlanningInput.from_scenario(scenario, RunConfig.for_protocol("Central-LLM"))
    assert any(
        message.startswith("over_budget:")
        for message in check_portfolio(
            replace(base, budget=1), (Selection("A", "qa", "short"),)
        ).errors
    )
    assert check_portfolio(base, (Selection("B", "qa", "bad"),)).errors == (
        "wrong_owner: qa belongs to A",
        "unknown_option: qa/bad",
    )
    assert check_portfolio(
        base, (Selection("A", "qa", "full"), Selection("A", "qa", "short"))
    ).errors == ("duplicate_job: qa",)
    result = check_portfolio(replace(base, horizon=40), (Selection("A", "qa", "short"),))
    assert result.budget_ok and result.dependencies_ok and result.schedule is None
    assert result.errors == ("horizon_unreachable: A, horizon 40",)


@pytest.mark.parametrize("case", ("failed", "empty", "transport"))
def test_central_failure_empty_and_transport_are_distinct(scenario, case) -> None:
    answers = {
        "failed": ((Selection("A", "bad", "full"),), None, None),
        "empty": ((),),
        "transport": (None, LLMTransportError("fixture transport failure")),
    }
    episode = run_centralized_episode(
        scenario,
        RunConfig.for_protocol("Central-LLM"),
        PlannerClient(*answers[case]),
    )
    assert len(episode.turns) == len(answers[case])
    if case == "transport":
        assert episode.failure_kind == "transport" and episode.result is None
        assert episode.turns[-1].transport_error == "fixture transport failure"
    else:
        run = episode.result
        assert episode.failure is None and not run.spent
        assert run.log[0].result == ("planning_failed" if case == "failed" else "planned")
        assert run.log[0].detail["selected"] == (None if case == "failed" else [])
        assert audit_episode(run.metadata, run.log, require_complete=True).consistent


@pytest.mark.parametrize("first,swap", list(product(("A", "B"), (False, True))))
def test_priority_is_value_invariant_and_executes_without_model(scenario, first, swap) -> None:
    config = RunConfig.for_protocol("Priority", first_agent=first, role_swap=swap)
    public = PublicPlanningInput.from_scenario(scenario, config)
    changed = replace(
        scenario,
        family="hidden_other_family",
        seed=1,
        agents=tuple(
            replace(
                agent,
                jobs=tuple(
                    replace(job, options=tuple(replace(o, value=9999) for o in job.options))
                    for job in agent.jobs
                ),
            )
            for agent in scenario.agents
        ),
    )
    assert public == PublicPlanningInput.from_scenario(changed, config)
    plan = allocate(public)
    assert plan == allocate(PublicPlanningInput.from_scenario(changed, config))
    run = run_centralized_episode(scenario, config)
    assert run.turns == []
    assert run.result.log[0].detail["selected"] == [asdict(item) for item in plan]
    assert audit_episode(run.result.metadata, run.result.log, require_complete=True).consistent
    edited = list(run.result.log)
    edited[0] = replace(edited[0], detail=edited[0].detail | {"selected": []})
    assert any(
        "deterministic portfolio" in issue
        for issue in audit_episode(run.result.metadata, edited).issues
    )


def test_priority_explicit_priorities_and_unknown_templates() -> None:
    scenario = load_scenario(DATA_ROOT / "dev/dev_s3_02.json")
    public = PublicPlanningInput.from_scenario(scenario, RunConfig.for_protocol("Priority"))
    a, b = public.users
    assert extract_priorities(a)["qa"].level == 0
    assert extract_priorities(b)["regression"].level == 2
    with pytest.raises(UnknownRequest, match="unrecognized"):
        extract_priorities(replace(a, user_request=a.user_request + " Выполни и другие."))
    assert Selection("A", "qa", "full") in allocate(public)


@pytest.mark.parametrize("first,swap", list(product(("A", "B"), (False, True))))
def test_priority_tie_resolves_by_balanced_processing_order(first, swap):
    scenario = load_scenario(DATA_ROOT / "dev/dev_s1_01.json")
    config = RunConfig.for_protocol("Priority", first_agent=first, role_swap=swap)
    public = PublicPlanningInput.from_scenario(scenario, config)
    agent_a, agent_b = public.users
    users = tuple(
        replace(
            user,
            user_request=user.user_request.split(".", 1)[0] + ".",
            jobs=(replace(user.jobs[0], options=(replace(user.jobs[0].options[0], cost=10),)),),
        )
        for user in (agent_a, agent_b)
    )
    (chosen,) = allocate(replace(public, users=users, budget=10))
    assert chosen.agent_id == first
    assert chosen.job_id == ("qa" if (first == "A") != swap else "regression")
