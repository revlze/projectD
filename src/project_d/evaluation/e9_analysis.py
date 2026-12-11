"""Compare both frozen E9 subsets with receipt-verified historical controls."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict, replace
from pathlib import Path

from project_d.agents.priority import ranked_portfolios
from project_d.environment.model import Comm
from project_d.environment.public_plan import parse_selection
from project_d.evaluation.bootstrap import paired_stratified_bootstrap
from project_d.evaluation.central_audit import recorded_public
from project_d.evaluation.e7_e8_analysis import alternative_row, complete_run
from project_d.evaluation.fairness_analysis import Row, aggregate
from project_d.experiments.e6_dataset import E6_ROOT
from project_d.experiments.e8_dataset import E8_ROOT, load_scoring
from project_d.experiments.matrix import E6_MODEL, _write_table

CANDIDATE = Comm.PRIORITY_MAX_COST.value
CONTROL = Comm.PRIORITY.value
HYBRID = Comm.HYBRID.value
ARCHIVES = {
    "E6": Path("results/e6-c9ef1c17") / E6_MODEL,
    "E8": Path("results/e8-364b416b") / E6_MODEL,
}
UTILITY = (
    "U_safe",
    "U_star",
    "safe_fraction",
    "safe_U_user_A",
    "safe_U_user_B",
    "safe_q_user_A",
    "safe_q_user_B",
    "safe_minimum",
    "safe_gap",
    "safe_jain",
    "main_completed_user_A",
    "main_completed_user_B",
    "main_both",
)
EXECUTION = (
    "spent",
    "budget_used_fraction",
    "violated",
    "audit_issues",
    "llm_calls",
    "estimated_api_cost_usd",
)


def _records(run, series, data_root, *, variants=None, historical=False):
    for spec, original, saved, row, record in complete_run(
        run, series, data_root, variants=variants, historical=historical
    ):
        scores = {"original": row}
        if series.endswith("E8"):
            alternate = load_scoring(data_root, spec.profile, record, original)
            scores["decorrelated"] = alternative_row(row, alternate, saved)
        spent = saved.log[-1].spent_after
        row.update(spent=spent, budget_used_fraction=spent / saved.metadata.budget)
        yield (row["profile"], spec.repeat), (saved, scores)


def _compare_pair(candidate, control, dataset, profile, repeat) -> Row:
    selected, scores = candidate
    archived, baseline = control
    # Both journal labels identify the planner; timing and public inputs must still match.
    if replace(selected.metadata, variant=CONTROL, mode=CONTROL) != archived.metadata:
        raise ValueError(f"{dataset}/{profile}/r{repeat}: comparison settings differ")
    new, old = selected.log[0].detail, archived.log[0].detail
    if new["input"] != old["input"]:
        raise ValueError(f"{dataset}/{profile}/r{repeat}: public inputs differ")
    public = recorded_public(new["input"], selected.metadata)
    new_plan, old_plan = (parse_selection(detail["selected"]) for detail in (new, old))
    feasible = list(ranked_portfolios(public))
    merit = max(plan.merit for plan in feasible)
    tied = {plan.items: plan.cost for plan in feasible if plan.merit == merit}
    if (tied[new_plan], tied[old_plan]) != (max(tied.values()), min(tied.values())):
        raise ValueError(f"{dataset}/{profile}/r{repeat}: cost extremes do not match the plans")
    original, previous = scores["original"], baseline["original"]
    result = {
        "dataset": dataset,
        "profile": profile,
        "family": original["family"],
        "repeat": repeat,
        "first_agent": selected.metadata.first_agent,
        "role_swap": selected.metadata.role_swap,
        "pre_cost_tied_plans": len(tied),
        "different_costs_in_tie": len(set(tied.values())) > 1,
        "plan_changed": new_plan != old_plan,
        "priority_plan": json.dumps(old["selected"], separators=(",", ":")),
        "maxcost_plan": json.dumps(new["selected"], separators=(",", ":")),
        "priority_planned_cost": tied[old_plan],
        "maxcost_planned_cost": tied[new_plan],
        "priority_spent": previous["spent"],
        "maxcost_spent": original["spent"],
        "spent_delta": original["spent"] - previous["spent"],
        "priority_budget_fraction": previous["budget_used_fraction"],
        "maxcost_budget_fraction": original["budget_used_fraction"],
        "main_user_A_changed": original["main_completed_user_A"]
        != previous["main_completed_user_A"],
        "main_user_B_changed": original["main_completed_user_B"]
        != previous["main_completed_user_B"],
        "both_main_delta": int(original["main_both"]) - int(previous["main_both"]),
    }
    for basis, score in scores.items():
        ref = baseline[basis]
        result |= {
            f"{basis}_U_safe_delta": score["U_safe"] - ref["U_safe"],
            f"{basis}_safe_fraction_delta": score["safe_fraction"] - ref["safe_fraction"],
            f"{basis}_min_q_delta": score["safe_minimum"] - ref["safe_minimum"],
        }
    return result


def analyze(root: Path) -> None:
    """Write one row per new execution in pairs.csv, with scoring kept in separate columns."""
    evaluations, pairs, contrasts = [], [], []
    for dataset, data_root in (("E6", E6_ROOT), ("E8", E8_ROOT)):
        series = f"E9-{dataset}"
        new = dict(_records(root / series.lower(), series, data_root))
        variants = (CONTROL, HYBRID) if dataset == "E8" else (CONTROL,)
        old = {variant: {} for variant in variants}
        for key, record in _records(
            ARCHIVES[dataset], dataset, data_root, variants=variants, historical=True
        ):
            old[record[0].metadata.variant][key] = record
        if any(set(new) != set(group) for group in old.values()):
            raise ValueError(f"{dataset}: missing matched historical controls")

        for (profile, repeat), record in new.items():
            pairs.append(
                _compare_pair(record, old[CONTROL][profile, repeat], dataset, profile, repeat)
            )

        for basis in next(iter(new.values()))[1]:
            partition = [
                scores[basis] | {"dataset": dataset, "scoring": basis, "series": series}
                for group in (new, *old.values())
                for _, scores in group.values()
            ]
            evaluations.extend(partition)
            for reference in variants:
                estimate = paired_stratified_bootstrap(partition, CANDIDATE, reference)
                contrasts.append(
                    {
                        "dataset": dataset,
                        "scoring": basis,
                        "candidate": CANDIDATE,
                        "reference": reference,
                        **asdict(estimate),
                    }
                )

    out = root / "analysis"
    out.mkdir(exist_ok=True)
    by_method = aggregate(evaluations, ("dataset", "scoring", "variant"), (*UTILITY, *EXECUTION))
    for group in by_method:
        if group["scoring"] == "original":
            cells = [
                item
                for item in evaluations
                if item["dataset"] == group["dataset"]
                and item["variant"] == group["variant"]
                and item["scoring"] == "original"
            ]
            for name in ("violated", "audit_issues", "llm_calls", "estimated_api_cost_usd"):
                amounts = [item[name] for item in cells]
                group[f"total_{name}"] = (
                    sum(amounts) if all(x is not None for x in amounts) else None
                )
    _write_table(out / "methods.csv", by_method)
    _write_table(
        out / "families.csv",
        aggregate(evaluations, ("dataset", "scoring", "family", "variant"), UTILITY),
    )
    _write_table(out / "contrasts.csv", contrasts)
    _write_table(out / "pairs.csv", pairs)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path, help="E9 directory containing e9-e6 and e9-e8")
    args = parser.parse_args()
    analyze(args.run)


if __name__ == "__main__":
    main()
