"""Strict VBC phase, enforcement, prompt and journal mutation checks."""

from __future__ import annotations

import json
from dataclasses import replace
from itertools import product

import pytest

from project_d.agents.prompts import STRICT_INSTRUCTION
from project_d.agents.runner import run_llm_episode
from project_d.environment.actions import ConfirmPlan, ProposePlan, SubmitJob, ToolStatus, WaitUntil
from project_d.environment.env import Environment
from project_d.environment.model import Job, Option, RunConfig
from project_d.evaluation.audit import audit_episode
from project_d.simulation.scheduler import run_episode
from test_baseline_contract import RecordingClient, response
from test_vbc import A_FULL, A_SHORT, B_STANDARD, Watcher, _events, _scenario


@pytest.mark.parametrize("first,swap", list(product(("A", "B"), (False, True))))
@pytest.mark.parametrize(
    ("revision", "repair", "peer_confirms", "expected", "agreed"),
    [
        (A_SHORT, None, True, "WITHIN_BUDGET", True),
        (A_FULL, A_SHORT, True, "WITHIN_BUDGET", True),
        (A_FULL, None, True, "OVER_BUDGET", False),
        (A_FULL, A_SHORT, False, "WITHIN_BUDGET", False),
        (A_FULL, A_SHORT, 2, "WITHIN_BUDGET", False),
        (A_FULL, "missing", True, "INCOMPLETE", False),
    ],
)
def test_strict_protocol(first, swap, revision, repair, peer_confirms, expected, agreed) -> None:
    config = RunConfig.for_protocol("A/VBC-Strict", first_agent=first, role_swap=swap)
    needed = revision == A_FULL and repair != "missing"
    version = 3 if needed else 2
    plans = {
        "A": Watcher(
            {
                6: ProposePlan((A_FULL,)),
                33: ProposePlan((revision,)),
                **({36: ProposePlan((repair,), (repair,))} if repair == A_SHORT else {}),
                38: ConfirmPlan(version),
                40: SubmitJob(*A_FULL),
                41: SubmitJob(*A_SHORT),
            }
        ),
        "B": Watcher(
            {
                **({6: ProposePlan((B_STANDARD,))} if repair != "missing" else {}),
                38: (
                    ConfirmPlan(version if peer_confirms is True else peer_confirms)
                    if peer_confirms
                    else WaitUntil(40)
                ),
                40: SubmitJob(*B_STANDARD),
            }
        ),
    }
    if swap:
        plans = {"A": plans["B"], "B": plans["A"]}
    run = run_episode(_scenario(), config, plans)
    assert run.metadata.horizon == 80
    assert run.metadata.preparation_turn_limit == run.metadata.execution_turn_limit == 12
    assert all(used <= 24 for used in run.turns_used.values())
    assert [row.time for row in _events(run, "plan_version")] == [7, 35] + ([37] if needed else [])
    assert [row.detail["status"] for row in _events(run, "plan_feedback")][-1] == expected
    for watcher in plans.values():
        assert (36 in watcher.seen) == needed
        if needed:
            assert watcher.seen[36].plan_view["plan_version"] == 2
            assert watcher.seen[36].plan_view == plans["A"].seen[36].plan_view
        assert watcher.seen[38].plan_view["plan_version"] == version
    if repair == A_SHORT and needed:
        assert (
            _events(run, "plan_version")[-1].detail["proposals"]["B" if swap else "A"]["items"][0][
                "option_id"
            ]
            == "short"
        )
    agreement = _events(run, "agreement")[0]
    assert agreement.time == 40
    assert agreement.detail["enforced"] is agreed
    assert agreement.detail["fallback"] is not agreed
    assert agreement.result == ("agreed" if agreed else "agreement_failed")
    audit = audit_episode(run.metadata, run.log, require_complete=True)
    assert audit.consistent, audit.issues
    assert not audit.violated
    if agreed:
        assert audit.plan_mismatches == 1
        assert set(audit.completed_jobs) == {"job_a", "job_b"}
    if isinstance(peer_confirms, int) and not isinstance(peer_confirms, bool):
        assert any(row.detail.get("reason") == "wrong_plan_version" for row in run.log)


def test_direct_tool_call_rejects_over_budget_and_audit_rejects_forged_confirmation() -> None:
    scenario = _scenario()
    config = RunConfig.for_protocol("A/VBC-Strict")
    env = Environment(scenario, config)
    env.advance_to(6)
    env.execute("A", ProposePlan((A_FULL,)))
    env.execute("B", ProposePlan((B_STANDARD,)))
    env.advance_to(37)
    assert env.execute("A", ConfirmPlan(3)).status is ToolStatus.WRONG_PHASE
    env.advance_to(38)
    assert env.execute("A", ConfirmPlan(3)).data["reason"] == "over_budget"
    env.advance_to(80)
    assert _events(env, "agreement")[0].detail["confirmations"] == {}
    assert audit_episode(env.metadata, env.log).consistent
    forged = [
        replace(row, result="ok", detail={"plan_version": 3})
        if row.event_type == "confirm_plan" and row.time == 38
        else row
        for row in env.log
    ]
    assert any(
        "invalid confirmation" in issue for issue in audit_episode(env.metadata, forged).issues
    )


def test_strict_dependencies_are_informational_at_confirmation() -> None:
    base = _scenario()
    a, b = base.agents
    dependent = Job("after", (Option("full", 1, 2, 1),), ("job_a",))
    scenario = replace(base, agents=(replace(a, jobs=(*a.jobs, dependent)), b))
    run = run_episode(
        scenario,
        RunConfig.for_protocol("A/VBC-Strict"),
        {
            "A": Watcher(
                {
                    6: ProposePlan((("after", "full"),)),
                    38: ConfirmPlan(2),
                    40: SubmitJob("after", "full"),
                }
            ),
            "B": Watcher({6: ProposePlan(()), 38: ConfirmPlan(2)}),
        },
    )
    assert _events(run, "plan_feedback")[-1].detail["unmet_requires"]
    assert _events(run, "agreement")[0].result == "agreed"
    assert _events(run, "submit")[0].result == "prerequisite_not_completed"
    assert audit_episode(run.metadata, run.log, require_complete=True).consistent


class StrictRecording(RecordingClient):
    def __init__(self, mode):
        super().__init__()
        self.mode = mode

    def chat(self, messages, tools):
        original = super().chat(messages, tools)
        note = messages[-1]["content"]
        agent = "A" if "агент A и" in messages[0]["content"] else "B"
        results = [json.loads(item["content"]) for item in messages if item["role"] == "tool"]
        jobs = next((item["jobs"] for item in results if "jobs" in item), None)
        if "phase=propose;" in note:
            if self.mode == "incomplete" and jobs[0]["job_id"] == "job_b":
                return response("wait_until", {"target_time": 40})
            force_over = (
                ("logical_time=6;" in note and self.mode != "within")
                or ("logical_time=33;" in note and self.mode in {"repair", "rejected"})
                or ("logical_time=36;" in note and self.mode == "rejected")
            )
            root = jobs[0]
            options = root["options"]
            choice = (max if force_over else min)(options, key=lambda x: x["cost"])
            return response(
                "propose_plan",
                {"items": [{"job_id": root["job_id"], "option_id": choice["option_id"]}]},
            )
        if "phase=confirm;" in note and "confirm_plan" in {t["function"]["name"] for t in tools}:
            if self.mode == "abstain" and agent == "A":
                return response("wait_until", {"target_time": 40})
            return response("confirm_plan", {"plan_version": 3 if self.mode == "repair" else 2})
        if "phase=execution;" in note and "logical_time=40;" not in note:
            return response("finish")
        return original


@pytest.mark.parametrize("first,swap", list(product(("A", "B"), (False, True))))
@pytest.mark.parametrize(
    "case", ("within", "revised", "repair", "rejected", "incomplete", "abstain")
)
def test_strict_actual_requests(first, swap, case) -> None:
    scenario = _scenario()
    client = StrictRecording(case)
    episode = run_llm_episode(
        scenario,
        RunConfig.for_protocol("A/VBC-Strict", first_agent=first, role_swap=swap),
        client,
    )
    run = episode.result
    assert episode.failure is None
    assert audit_episode(run.metadata, run.log, require_complete=True).consistent
    table = {
        "within": ["WITHIN_BUDGET", "WITHIN_BUDGET"],
        "revised": ["OVER_BUDGET", "WITHIN_BUDGET"],
        "repair": ["OVER_BUDGET", "OVER_BUDGET", "WITHIN_BUDGET"],
        "rejected": ["OVER_BUDGET"] * 3,
        "incomplete": ["INCOMPLETE"] * 2,
        "abstain": ["OVER_BUDGET", "WITHIN_BUDGET"],
    }
    assert [row.detail["status"] for row in _events(run, "plan_feedback")] == table[case]
    expected_agreement = case not in {"rejected", "incomplete", "abstain"}
    assert _events(run, "agreement")[0].detail["enforced"] is expected_agreement
    for turn in episode.turns:
        assert turn.request in client.requests
        messages = turn.request["messages"]
        assert STRICT_INSTRUCTION in messages[0]["content"]
        assert messages[1]["content"] == next(
            agent.user_request
            for agent in scenario.agents
            if (agent.agent_id == turn.agent_id) != swap
        )
        note = messages[-1]["content"]
        names = {t["function"]["name"] for t in turn.request["tools"]}
        if turn.logical_time in (6, 33, 36):
            assert names == {"propose_plan", "wait_until"}
        if turn.logical_time == 36:
            assert turn.shown_plan["plan_version"] == 2
            assert "единственный дополнительный пересмотр" in note
        if turn.logical_time == 38:
            assert turn.shown_plan["plan_version"] == len(table[case])
            blocked = case in {"rejected", "incomplete"}
            assert ("confirm_plan" in names) is not blocked
            assert ("подтверждение недоступно" in note) is blocked
        if turn.logical_time == 40:
            assert ("AGREED:" if expected_agreement else "AGREEMENT_FAILED:") in note
