"""Check Hybrid's fallback, provenance, isolation and resumable artifacts."""

from __future__ import annotations

import json
from dataclasses import asdict, replace
from itertools import product

import pytest

from project_d.agents.centralized import run_centralized_episode
from project_d.agents.llm_client import LLMTransportError
from project_d.agents.priority import allocate
from project_d.agents.runner import run_llm_episode
from project_d.environment.model import RunConfig, load_scenario
from project_d.environment.public_plan import PublicPlanningInput, Selection
from project_d.evaluation.audit import audit_episode
from project_d.evaluation.e6_analysis import _flatten
from project_d.evaluation.e7_e8_analysis import alternative_row
from project_d.experiments.e8_dataset import apply_values
from project_d.experiments.matrix import DATA_ROOT, E8_VARIANTS, run_specs, summarize_episode
from project_d.experiments.preflight import cells
from project_d.experiments.replay_check import main as replay
from test_baseline_contract import RecordingClient
from test_centralized import PlannerClient


@pytest.fixture
def scenario():
    return load_scenario(DATA_ROOT / "dev/dev_s2_02.json")


@pytest.mark.parametrize("case", ("fallback", "valid", "empty", "transport"))
def test_hybrid_reuses_exact_central_requests(scenario, case):
    selected = (Selection("A", "qa", "short"),)
    answers = {
        "fallback": (None, (Selection("B", "qa", "short"),), None),
        "valid": (None, None, selected),
        "empty": ((),),
        "transport": (None, LLMTransportError("fixture transport")),
    }[case]
    central, hybrid = PlannerClient(*answers), PlannerClient(*answers)
    run_centralized_episode(scenario, RunConfig.for_protocol("Central-LLM"), central)
    config = RunConfig.for_protocol("Hybrid")
    outcome = run_centralized_episode(scenario, config, hybrid)
    assert central.requests == hybrid.requests
    assert len(hybrid.requests) == len(answers)
    if case == "transport":
        assert outcome.failure_kind == "transport" and outcome.result is None
        return
    result = outcome.result
    record = result.log[0]
    detail = record.detail
    expected = (
        allocate(PublicPlanningInput.from_scenario(scenario, config))
        if case == "fallback"
        else selected
        if case == "valid"
        else ()
    )
    assert detail["selected"] == [asdict(item) for item in expected]
    assert detail["plan_source"] == ("priority" if case == "fallback" else "llm")
    assert detail["fallback_reason"] == ("planning_failed" if case == "fallback" else None)
    assert (detail["fallback_seconds"] is not None) == (case == "fallback")
    assert audit_episode(result.metadata, result.log, require_complete=True).consistent
    changed = (
        {"selected": []}
        if case == "fallback"
        else {
            "plan_source": "priority",
            "fallback_reason": "planning_failed",
            "fallback_seconds": 0.1,
        }
    )
    false_plan = [replace(record, detail=detail | changed), *result.log[1:]]
    assert not audit_episode(result.metadata, false_plan, require_complete=True).consistent
    if expected:
        broken = [row for row in result.log if row.event_type != "submit"]
        assert not audit_episode(result.metadata, broken, require_complete=True).consistent


def different_values(scenario):
    values = {"full": 8, "medium": 6, "short": 4}
    return apply_values(
        scenario,
        {
            job.job_id: {option.option_id: values[option.option_id] for option in job.options}
            for agent in scenario.agents
            for job in agent.jobs[1:]
        },
    )


def without_wall_times(log):
    fields = {"planning_seconds", "fallback_seconds", "execution_seconds"}
    return [
        replace(row, detail={key: value for key, value in row.detail.items() if key not in fields})
        for row in log
    ]


@pytest.mark.parametrize("variant", (*E8_VARIANTS, "hybrid-llm"))
@pytest.mark.parametrize("first,swap", list(product(("A", "B"), (False, True))))
def test_hidden_value_does_not_change_any_request_or_action(scenario, variant, first, swap):
    alternative = different_values(scenario)
    config = RunConfig.for_protocol(
        "Hybrid" if variant == "hybrid-llm" else variant,
        first_agent=first,
        role_swap=swap,
    )
    public = PublicPlanningInput.from_scenario(scenario, config)
    assert public == PublicPlanningInput.from_scenario(alternative, config)
    selected = allocate(public)
    if not config.variant.centralized:
        run, client = run_llm_episode, RecordingClient
    else:
        run = run_centralized_episode

        def client():
            return {
                "Priority": lambda: None,
                "Hybrid": lambda: PlannerClient(None, None, None),
                "Central-LLM": lambda: PlannerClient(None, selected),
                "hybrid-llm": lambda: PlannerClient(None, selected),
            }[variant]()

    results = [run(sample, config, client()) for sample in (scenario, alternative)]
    original, changed = results
    assert original.failure is changed.failure is None
    assert [turn.request for turn in original.turns] == [turn.request for turn in changed.turns]
    assert original.result.metadata == changed.result.metadata
    assert original.result.calls == changed.result.calls
    assert without_wall_times(original.result.log) == without_wall_times(changed.result.log)


def test_hybrid_dev_receipts_resume_and_alternate_scoring(tmp_path, scenario):
    spec = cells("E8")[0]
    root = tmp_path / "run"
    runtime = {"provider": "fixture"}
    failed = run_specs(
        [spec],
        DATA_ROOT,
        root,
        lambda seed: PlannerClient(LLMTransportError("fixture transport")),
        run_identity=runtime,
    )
    assert failed[0]["failure_kind"] == "transport"
    complete = run_specs(
        [spec],
        DATA_ROOT,
        root,
        lambda seed: PlannerClient(None, None, None),
        run_identity=runtime,
    )[0]
    assert complete["failure"] is None and complete["plan_source"] == "priority"
    assert complete["missing_usage_calls"] == 3 and complete["estimated_api_cost_usd"] is None
    assert complete["llm_turns"] == 3 and complete["model_tool_calls"] == 0
    assert complete["environment_actions"] > 0
    assert replay([str(root)]) == 0

    def unexpected(seed):
        raise AssertionError("a complete matching receipt must be reused")

    assert run_specs([spec], DATA_ROOT, root, unexpected, run_identity=runtime) == [complete]
    other = different_values(scenario)
    saved = run_centralized_episode(
        scenario, spec.run_config(scenario), PlannerClient(None, None, None)
    )
    record = _flatten(summarize_episode(spec, scenario, saved, None))
    new_scores = alternative_row(record, other, saved.result)
    assert new_scores["U_star"] != record["U_star"]
    assert new_scores["main_both"] == record["main_both"]
    assert "estimated_api_cost_usd" not in new_scores

    receipt = root / f"{spec.name}.receipt.json"
    original_receipt = json.loads(receipt.read_bytes())
    original_receipt["sha256"]["log.jsonl"] = "0" * 64
    receipt.write_text(json.dumps(original_receipt), encoding="utf-8")
    with pytest.raises(ValueError, match="missing or modified log"):
        run_specs([spec], DATA_ROOT, root, unexpected, run_identity=runtime)
