"""Check the factorial interventions in actual requests and environment journals."""

from __future__ import annotations

import re
from itertools import product

import pytest

from project_d.agents.runner import run_llm_episode
from project_d.environment.actions import ConfirmPlan, ProposePlan, ToolStatus
from project_d.environment.env import Environment
from project_d.environment.model import RunConfig
from project_d.evaluation.audit import audit_episode
from project_d.experiments.matrix import E7_VARIANTS
from test_baseline_contract import response
from test_vbc import A_FULL, B_STANDARD, _events, _scenario
from test_vbc_strict import StrictRecording


class FactorialClient(StrictRecording):
    def chat(self, messages, tools):
        answer = super().chat(messages, tools)
        note = messages[-1]["content"]
        if "phase=confirm;" in note and "confirm_plan" in {t["function"]["name"] for t in tools}:
            actor_a = "агент A и" in messages[0]["content"]
            if self.mode == "abstain" and actor_a:
                return response("wait_until", {"target_time": 40})
            version = (
                3
                if any("logical_time=36;" in m["content"] for m in messages if m["role"] == "user")
                else 2
            )
            return response("confirm_plan", {"plan_version": version})
        return answer


def episode_for(variant, case, first="A", swap=False):
    return run_llm_episode(
        _scenario(),
        RunConfig.for_protocol(variant, first_agent=first, role_swap=swap),
        FactorialClient(case),
    )


@pytest.mark.parametrize("first,swap", list(product(("A", "B"), (False, True))))
@pytest.mark.parametrize("case", ("within", "repair", "rejected", "incomplete", "abstain"))
def test_requests_and_phase_contract(case, first, swap):
    runs = {variant: episode_for(variant, case, first, swap) for variant in E7_VARIANTS}
    early_slots = None
    for variant, episode in runs.items():
        result = episode.result
        assert episode.failure is None
        audit = audit_episode(result.metadata, result.log, require_complete=True)
        assert audit.consistent and not audit.violated, audit.issues
        repaired = variant.endswith(("Repair", "Strict")) and case in {"repair", "rejected"}
        gate = variant.endswith(("Gated", "Strict"))
        allowed = case != "incomplete" and (
            not gate or case in {"within", "abstain"} or (repaired and case == "repair")
        )
        assert [row.time for row in _events(result, "plan_version")] == [7, 35] + (
            [37] if repaired else []
        )
        assert _events(result, "agreement")[0].time == 40
        assert _events(result, "agreement")[0].detail["enforced"] == (allowed and case != "abstain")
        assert result.metadata.preparation_turn_limit == result.metadata.execution_turn_limit == 12
        before = [
            (turn.agent_id, turn.logical_time) for turn in episode.turns if turn.logical_time < 36
        ]
        assert early_slots is None or before == early_slots
        early_slots = before
        for turn in episode.turns:
            messages, tools = turn.request["messages"], turn.request["tools"]
            note = messages[-1]["content"]
            assert int(re.search(r"logical_time=(\d+)", note)[1]) == turn.logical_time
            names = {tool["function"]["name"] for tool in tools}
            if turn.logical_time in {6, 33, 36}:
                assert names == {"propose_plan", "wait_until"}
            if turn.logical_time == 38:
                assert turn.shown_plan["plan_version"] == (3 if repaired else 2)
                assert ("confirm_plan" in names) == allowed
                assert ("подтверждение недоступно" in note) != allowed
            if turn.logical_time == 40:
                assert ("AGREED:" in note) == (allowed and case != "abstain")


@pytest.mark.parametrize("variant", E7_VARIANTS)
def test_direct_confirmation_checks_latest_and_budget(variant):
    env = Environment(_scenario(), RunConfig.for_protocol(variant))
    env.advance_to(6)
    env.execute("A", ProposePlan((A_FULL,)))
    env.execute("B", ProposePlan((B_STANDARD,)))
    env.advance_to(38)
    version = 3 if variant.endswith(("Repair", "Strict")) else 2
    assert env.execute("A", ConfirmPlan(version - 1)).status is ToolStatus.INVALID_PLAN
    result = env.execute("B", ConfirmPlan(version))
    assert (result.data.get("reason") == "over_budget") == variant.endswith(("Gated", "Strict"))
    env.advance_to(40)
    assert _events(env, "agreement")[0].detail["fallback"]
