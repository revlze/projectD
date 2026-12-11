"""Priority-MaxCost changes only the cost tie-break and preserves the offline contracts."""

from __future__ import annotations

import json
from dataclasses import replace
from itertools import product

import pytest

from project_d.agents.centralized import run_centralized_episode
from project_d.agents.priority import LABELS, UnknownRequest, allocate
from project_d.environment.model import RunConfig, load_scenario
from project_d.environment.public_plan import (
    PublicJob,
    PublicOption,
    PublicPlanningInput,
    PublicUser,
    Selection,
    check_portfolio,
)
from project_d.environment.request_templates import ROOT_PREFERENCE
from project_d.evaluation.audit import audit_episode
from project_d.evaluation.e7_e8_analysis import alternative_row, complete_run
from project_d.evaluation.e9_analysis import ARCHIVES, CANDIDATE, CONTROL, _compare_pair
from project_d.experiments.e6_dataset import E6_ROOT
from project_d.experiments.e8_dataset import E8_ROOT, load_scoring
from project_d.experiments.matrix import build_matrix, main, run_specs, supplementary_manifest
from project_d.experiments.replay_check import _replay


def _user(slot, job, full, *, short=None, priority="Обязательно", duration=1, extra=()):
    options = (PublicOption("full", full, duration),)
    request = f"{priority} {LABELS[job]}."
    if short is not None:
        options += (PublicOption("short", short, duration),)
        request += f" {ROOT_PREFERENCE}"
    if extra:
        request += f" После основной проверки по возможности стоит {LABELS[extra[0].job_id]}."
    return PublicUser(slot, request, 40, (PublicJob(job, (), options), *extra))


@pytest.mark.parametrize(
    ("budget", "other_priority", "a_cost", "b_cost", "expected"),
    (
        (10, "Обязательно", 4, 7, "B"),
        (6, "Обязательно", 4, 7, "A"),
        (10, "По возможности", 4, 7, "A"),
        (6, "Обязательно", 4, 4, "A"),
    ),
)
def test_maxcost_only_resolves_ties(budget, other_priority, a_cost, b_cost, expected):
    a = _user("A", "qa", a_cost)
    b = _user("B", "regression", b_cost, priority=other_priority)
    public = PublicPlanningInput(budget, 80, 2, (a, b))
    assert allocate(public) == (Selection("A", "qa", "full"),)
    (chosen,) = allocate(public, prefer_expensive=True)
    assert chosen.agent_id == expected
    assert not check_portfolio(public, (chosen,)).errors
    if a_cost == b_cost:
        reversed_public = replace(public, users=(b, a))
        assert allocate(reversed_public) == allocate(reversed_public, prefer_expensive=True)
        assert allocate(reversed_public)[0].agent_id == "B"


def test_maxcost_respects_variant_preferences():
    public = PublicPlanningInput(
        5, 80, 2, (_user("A", "qa", 3, short=1), _user("B", "regression", 6, short=5))
    )
    best = (Selection("A", "qa", "full"),)
    assert allocate(public) == allocate(public, prefer_expensive=True) == best


def test_maxcost_respects_dependencies_horizon_and_request_grammar():
    # The report fits alone, but its prerequisite has lower priority than B's feasible root.
    report = PublicJob("qa_report", ("qa",), (PublicOption("full", 4, 1),))
    a = _user("A", "qa", 3, priority="По возможности", extra=(report,))
    b = _user("B", "regression", 5)
    public = PublicPlanningInput(6, 80, 2, (a, b))
    assert allocate(public, prefer_expensive=True) == (Selection("B", "regression", "full"),)
    dependent = (Selection("A", "qa_report", "full"),)
    assert any("missing_dependency" in text for text in check_portfolio(public, dependent).errors)
    too_late = _user("B", "regression", 5, duration=39)
    short_slot = replace(public, users=(a, too_late))
    assert allocate(short_slot, prefer_expensive=True) == (Selection("A", "qa", "full"),)
    malformed = replace(public, users=(replace(a, user_request="Unknown"), b))
    with pytest.raises(UnknownRequest):
        allocate(malformed, prefer_expensive=True)


def _events(log):
    return [
        replace(
            event,
            detail={
                key: value
                for key, value in event.detail.items()
                if key not in {"planning_seconds", "execution_seconds"}
            },
        )
        for event in log
    ]


@pytest.mark.parametrize("first,swap", list(product(("A", "B"), (False, True))))
def test_maxcost_is_value_invariant_and_deterministic(first, swap):
    original = load_scenario(E8_ROOT / "test/test_s2_04.json")
    frozen = supplementary_manifest("E9-E8", E8_ROOT)
    profile = "test/test_s2_04.json"
    alternative = load_scoring(E8_ROOT, profile, frozen["files"][profile], original)
    config = RunConfig.for_protocol(CANDIDATE, first_agent=first, role_swap=swap)
    runs = [run_centralized_episode(sample, config) for sample in (original, original, alternative)]
    expected = runs[0].result
    for run in runs:
        assert run.turns == []
        assert run.result.metadata == expected.metadata
        assert run.result.calls == expected.calls
        assert _events(run.result.log) == _events(expected.log)
        assert audit_episode(run.result.metadata, run.result.log, require_complete=True).consistent
    edited = list(expected.log)
    edited[0] = replace(edited[0], detail=edited[0].detail | {"selected": []})
    assert not audit_episode(expected.metadata, edited, require_complete=True).consistent


@pytest.mark.parametrize("dataset,root", (("E6", E6_ROOT), ("E8", E8_ROOT)))
def test_historical_central_methods_replay_unchanged(dataset, root):
    variants = (
        ("Priority", "Central-LLM", "Hybrid") if dataset == "E8" else ("Priority", "Central-LLM")
    )
    archive = ARCHIVES[dataset]
    manifest = json.loads((archive / "run_manifest.json").read_bytes())
    for spec, _, _, _, _ in complete_run(
        archive, dataset, root, variants=variants, historical=True
    ):
        assert _replay(
            archive,
            spec.name,
            manifest["episodes"][spec.name],
            manifest["runtime"]["llm"],
            root,
            historical=True,
        ) == (None, None)


def test_e9_requires_full_frozen_offline_matrix(tmp_path):
    series = "E9-E8"
    specs = build_matrix(series, supplementary_manifest(series, E8_ROOT))
    assert len(specs) == 40
    with pytest.raises(ValueError, match="entire frozen matrix"):
        run_specs(specs[:-1], E8_ROOT, tmp_path, None, run_identity={})
    with pytest.raises(ValueError, match="only offline"):
        run_specs(specs, E8_ROOT, tmp_path, lambda _: None, run_identity={})
    with pytest.raises(SystemExit) as exc:
        main([series, "--dry-run", "--repeats", "1"])
    assert exc.value.code == 2


def test_alt_scoring_after_receipt_has_no_execution_side_effect(tmp_path):
    series = "E9-E8"
    specs = build_matrix(series, supplementary_manifest(series, E8_ROOT))
    rows = run_specs(specs, E8_ROOT, tmp_path, None, run_identity={"provider": None})
    assert all(
        r["llm_turns"] == r["estimated_api_cost_usd"] == r["audit_issues"] == 0 for r in rows
    )
    spec, original, saved, row, scoring = next(complete_run(tmp_path, series, E8_ROOT))
    journal = tmp_path / f"{spec.name}.log.jsonl"
    before = journal.read_bytes()
    alternate = load_scoring(E8_ROOT, spec.profile, scoring, original)
    new = alternative_row(row, alternate, saved)
    assert new["U_star"] != row["U_star"]
    assert new["main_both"] == row["main_both"]
    assert "llm_calls" not in new and "estimated_api_cost_usd" not in new
    assert journal.read_bytes() == before
    old_spec, _, old_saved, old_row, _ = next(
        complete_run(ARCHIVES["E8"], "E8", E8_ROOT, variants=(CONTROL,), historical=True)
    )
    assert (old_spec.profile, old_spec.repeat) == (spec.profile, spec.repeat)
    pair = _compare_pair(
        (saved, {"original": row}),
        (old_saved, {"original": old_row}),
        "E8",
        row["profile"],
        spec.repeat,
    )
    assert pair["maxcost_spent"] >= pair["priority_spent"]
    assert run_specs(specs, E8_ROOT, tmp_path, None, run_identity={"provider": None}) == rows
