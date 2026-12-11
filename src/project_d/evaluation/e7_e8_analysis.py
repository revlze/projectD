"""Verified factorial, score-sensitivity and retrospective Hybrid analyses."""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import asdict
from pathlib import Path
from statistics import correlation, fmean, variance

from project_d.environment.model import load_scenario
from project_d.evaluation.bootstrap import paired_stratified_bootstrap
from project_d.evaluation.e6_analysis import OPERATIONS, _flatten, verified_rows
from project_d.evaluation.e6_plots import _bars, _cost
from project_d.evaluation.fairness import fairness_metrics
from project_d.evaluation.fairness_analysis import Row, aggregate, flatten_fairness
from project_d.evaluation.metrics import episode_metrics
from project_d.experiments.e6_dataset import E6_ROOT
from project_d.experiments.e8_dataset import E8_ROOT, load_scoring, validate_e8
from project_d.experiments.matrix import (
    E7_VARIANTS,
    E8_VARIANTS,
    _summarize_records,
    _write_table,
    build_matrix,
    supplementary_manifest,
)
from project_d.experiments.storage import RunStore, file_sha256, fingerprint, write_json

C, G, R, S = E7_VARIANTS
FACTORIAL = {
    "gate_without_repair": {G: 1, C: -1},
    "gate_with_repair": {S: 1, R: -1},
    "repair_without_gate": {R: 1, C: -1},
    "repair_with_gate": {S: 1, G: -1},
    "mean_gate": {G: 0.5, C: -0.5, S: 0.5, R: -0.5},
    "mean_repair": {R: 0.5, C: -0.5, S: 0.5, G: -0.5},
    "interaction": {S: 1, G: -1, R: -1, C: 1},
}
PAIRS = (
    ("Hybrid", "Central-LLM"),
    ("Hybrid", "Priority"),
    ("Hybrid", "A/F"),
    ("Priority", "A/F"),
    ("A/VBC-F", "A/VBC"),
    ("A/VBC-Strict", "A/VBC"),
)
SCORES = (
    "U",
    "U_safe",
    "U_star",
    "safe_fraction",
    "alone_star_A",
    "alone_star_B",
    "raw_U_A",
    "raw_U_B",
    "safe_U_A",
    "safe_U_B",
    "safe_q_A",
    "safe_q_B",
    "safe_q_user_A",
    "safe_q_user_B",
    "safe_q_first",
    "safe_q_second",
    "safe_mean",
    "safe_minimum",
    "safe_gap",
    "safe_jain",
    "main_both",
    "main_either",
    "main_completed_A",
    "main_completed_B",
)
OUTCOMES = (
    "safe_fraction",
    "safe_q_user_A",
    "safe_q_user_B",
    "safe_mean",
    "safe_minimum",
    "safe_gap",
    "safe_jain",
    "main_both",
)
E7_METRICS = (
    *OUTCOMES,
    "agreed",
    "budget_feasible_agreement",
    "over_budget_confirmations",
    "repair_opened_any",
    "repair_fixed_any",
    "completed_agreement",
    "fallback",
    "plan_released",
    "budget_refusals",
    "estimated_api_cost_usd",
    "llm_calls",
    "model_tool_calls",
    "environment_actions",
    "prompt_tokens",
    "completion_tokens",
    "cached_prompt_tokens",
)
E8_OPERATION_METRICS = (
    "violated",
    "completed_jobs",
    "budget_refusals",
    "llm_calls",
    "model_tool_calls",
    "environment_actions",
    "http_attempts",
    "prompt_tokens",
    "completion_tokens",
    "cached_prompt_tokens",
    "missing_usage_calls",
    "estimated_api_cost_usd",
    "planning_attempts",
    "planning_wall_seconds",
    "fallback_wall_seconds",
    "execution_wall_seconds",
    "llm_plan_accepted",
    "used_priority_fallback",
)


def complete_run(
    root: Path,
    series: str,
    data_root: Path,
    *,
    variants: tuple[str, ...] | None = None,
    historical: bool = False,
):
    frozen = supplementary_manifest(series, data_root)
    identity = json.loads((root / "run_manifest.json").read_bytes())
    specs = build_matrix(series, frozen)
    if set(identity["episodes"]) != {spec.name for spec in specs}:
        raise ValueError(f"{series} analysis requires the complete frozen matrix")
    if identity["scenario_manifest_sha256"] != file_sha256(data_root / "manifest.json"):
        raise ValueError("the run did not use this frozen dataset and scoring manifest")
    store = RunStore(root, identity)
    for spec in specs:
        if variants is not None and spec.variant not in variants:
            continue
        path = data_root / spec.profile
        expected = identity["episodes"][spec.name]
        if expected["spec"] != asdict(spec) or expected["scenario_sha256"] != file_sha256(path):
            raise ValueError(f"{spec.name}: manifest does not describe the frozen cell")
        saved = store.load(spec.name, archive_incomplete=False, historical=historical)
        if saved is None:
            raise ValueError(f"{spec.name}: missing successful receipt")
        scenario = load_scenario(path)
        row = _summarize_records(
            spec,
            scenario,
            saved.turns,
            identity["context_length"],
            metadata=saved.metadata,
            log=saved.log,
            prompt_version=saved.prompt_version,
        )
        if row["failure"] is not None or fingerprint(saved.summary) != fingerprint(row):
            raise ValueError(f"{spec.name}: summary is inconsistent with its journals")
        yield spec, scenario, saved, _flatten(row), frozen["files"][spec.profile]


def _contrast(
    rows: Iterable[Row], metric: str, weights: dict[str, float], label: str
) -> tuple[Row, list[Row]]:
    """One linear contrast per paired repeat, with a profile-level bootstrap against zero."""
    details = []
    cells: dict[tuple[str, int], dict[str, Row]] = defaultdict(dict)
    for row in rows:
        if row["variant"] not in weights:
            continue
        key = (row["profile"], row["repeat"])
        if row["variant"] in cells[key]:
            raise ValueError(f"{label}: duplicate paired cell")
        cells[key][row["variant"]] = row
    if not cells or any(set(cell) != set(weights) for cell in cells.values()):
        raise ValueError(f"{label}: incomplete contrast")
    usable = {profile for profile, _ in cells}
    for (profile, _), cell in cells.items():
        if any(cell[variant].get(metric) is None for variant in weights):
            usable.discard(profile)
    if not usable:
        return {"contrast": label, "metric": metric, "profiles": 0}, []
    comparison = []
    for (profile, repeat), cell in sorted(cells.items()):
        if profile not in usable:
            continue
        anchor = next(iter(cell.values()))
        difference = sum(float(cell[v][metric]) * w for v, w in weights.items())
        key = {
            "profile": profile,
            "repeat": repeat,
            "family": anchor["family"],
            "series": anchor["series"],
        }
        comparison.extend(
            (
                key | {"variant": "contrast", "value": difference},
                key | {"variant": "zero", "value": 0},
            )
        )
        details.append(key | {"difference": difference, "contrast": label, "metric": metric})
    evidence = asdict(paired_stratified_bootstrap(comparison, "contrast", "zero", "value"))
    return {"contrast": label, "metric": metric, "profiles": len(usable), **evidence}, details


def _contrasts(
    rows: list[Row],
    metrics: Iterable[str],
    definitions: dict[str, dict[str, float]],
    out: Path,
    stem: str,
) -> None:
    estimates, repeats = [], []
    for label, weights in definitions.items():
        for metric in metrics:
            result, evidence = _contrast(rows, metric, weights, label)
            estimates.append(result)
            repeats.extend(evidence)
    _write_table(out / f"{stem}.csv", estimates)
    _write_table(out / f"{stem}_repeats.csv", repeats)


def _cost_totals(groups: list[Row], episodes: list[Row]) -> None:
    for group in groups:
        costs = [
            row["estimated_api_cost_usd"] for row in episodes if row["variant"] == group["variant"]
        ]
        group["total_estimated_api_cost_usd"] = (
            sum(costs) if all(c is not None for c in costs) else None
        )


def write_e7(rows: list[Row], out: Path) -> None:
    for row in rows:
        row["repair_opened"] = row["v3_status"] is not None
        row.update(
            agreed=row["agreement"] == "agreed",
            repair_opened_any=row["v3_status"] is not None,
            repair_fixed_any=row["v3_status"] == "WITHIN_BUDGET",
            completed_agreement=bool(row["agreed_all_pairs_completed"]),
            plan_released=bool(row["plan_released"]),
        )
    metrics = tuple(dict.fromkeys((*OPERATIONS, *E7_METRICS, *SCORES, "missing_usage_calls")))
    totals = aggregate(rows, ("variant",), metrics)
    _cost_totals(totals, rows)
    for group in totals:
        matching = [row for row in rows if row["variant"] == group["variant"]]
        for field in (
            "agreed",
            "budget_feasible_agreement",
            "over_budget_confirmations",
            "repair_opened_any",
            "repair_fixed_any",
            "completed_agreement",
            "fallback",
            "plan_released",
            "budget_refusals",
        ):
            group[f"count_{field}"] = sum(row[field] for row in matching)
        group["budget_feasible_given_agreement"] = (
            group["count_budget_feasible_agreement"] / group["count_agreed"]
            if group["count_agreed"]
            else None
        )
        group["repair_fixed_given_opened"] = (
            group["count_repair_fixed_any"] / group["count_repair_opened_any"]
            if group["count_repair_opened_any"]
            else None
        )
    _write_table(out / "episodes.csv", rows)
    _write_table(out / "methods.csv", totals)
    _write_table(out / "families.csv", aggregate(rows, ("variant", "family"), metrics))
    _contrasts(rows, E7_METRICS, FACTORIAL, out, "factorial")
    indexed = {row["variant"]: row for row in totals}
    _bars(
        out / "factorial.svg",
        "E7 factorial ablation",
        "Means over matched profiles",
        E7_VARIANTS,
        [
            (title, [indexed[v][f"mean_{field}"] for v in E7_VARIANTS])
            for title, field in (
                ("Safe utility / optimum", "safe_fraction"),
                ("Budget-feasible agreement", "budget_feasible_agreement"),
                ("Completed agreement", "completed_agreement"),
            )
        ],
    )

    _bars(
        out / "fairness.svg",
        "E7 individual satisfaction and fairness",
        "Original user roles and episode-level measures",
        E7_VARIANTS,
        [
            (label, [indexed[v][f"mean_{key}"] for v in E7_VARIANTS])
            for label, key in (
                ("User A", "safe_q_user_A"),
                ("User B", "safe_q_user_B"),
                ("Minimum", "safe_minimum"),
                ("Jain", "safe_jain"),
            )
        ],
    )
    _cost(out / "api_cost.svg", totals)


def alternative_row(row: Row, scenario, saved) -> Row:
    metrics = episode_metrics(scenario, saved.metadata, saved.log)
    if not metrics.audit.consistent:
        raise ValueError("alternative scoring changed audit consistency")
    fair = asdict(fairness_metrics(scenario, saved.metadata, saved.log, metrics.audit))
    return (
        {key: row[key] for key in ("episode", "series", "profile", "family", "variant", "repeat")}
        | flatten_fairness(fair, saved.metadata.role_swap, saved.metadata.first_agent)
        | {
            "U": metrics.raw_utility,
            "U_safe": metrics.safe_utility,
            "U_star": metrics.optimal_utility,
            "safe_fraction": metrics.safe_fraction,
        }
    )


def _choice_differences(executions: list[Row]) -> list[Row]:
    lookup = {(row["profile"], row["repeat"], row["variant"]): row for row in executions}
    keys = sorted({(row["profile"], row["repeat"]) for row in executions})
    result = []
    for candidate, reference in PAIRS:
        for profile, repeat in keys:
            left, right = (lookup[profile, repeat, variant] for variant in (candidate, reference))
            main_diff = left["main_job_ids"] != right["main_job_ids"]
            extra_diff = len(left["additional_pairs"] ^ right["additional_pairs"])
            if main_diff or extra_diff >= 2:
                result.append(
                    {
                        "candidate": left["episode"],
                        "reference": right["episode"],
                        "profile": profile,
                        "repeat": repeat,
                        "main_jobs_differ": main_diff,
                        "additional_pair_symmetric_difference": extra_diff,
                    }
                )
    return result


def write_e8(rows: list[Row], scores: list[Row], out: Path) -> None:
    score_lookup = {(row["episode"], row["scoring"]): row for row in scores}
    operations = aggregate(rows, ("variant",), E8_OPERATION_METRICS)
    _cost_totals(operations, rows)
    hybrids = [row for row in rows if row["variant"] == "Hybrid"]
    for row in operations:
        if row["variant"] == "Hybrid":
            row["llm_plans"] = sum(item["llm_plan_accepted"] for item in hybrids)
            row["priority_fallbacks"] = sum(item["used_priority_fallback"] for item in hybrids)
    _write_table(out / "execution_methods.csv", operations)
    reasons = Counter(row["fallback_reason"] for row in hybrids if row["used_priority_fallback"])
    _write_table(
        out / "hybrid_fallbacks.csv",
        [{"reason": "planning_failed", "episodes": reasons["planning_failed"]}],
    )
    execution_fields = (
        "episode",
        "series",
        "profile",
        "family",
        "variant",
        "repeat",
        "first_agent",
        "role_swap",
        "plan_source",
        "fallback_reason",
        "planning_result",
        "planning_repairs",
        "selected_jobs",
        *E8_OPERATION_METRICS,
    )
    executions = [{key: row.get(key) for key in execution_fields} for row in rows]
    _write_table(out / "executions.csv", executions)
    _write_table(out / "scores.csv", scores)
    _write_table(out / "choice_differences.csv", _choice_differences(rows))
    by_score = aggregate(scores, ("scoring", "variant"), SCORES)
    _write_table(out / "score_methods.csv", by_score)
    _write_table(
        out / "score_families.csv", aggregate(scores, ("scoring", "variant", "family"), SCORES)
    )
    hybrid_details = [
        score | {"plan_source": row["plan_source"], "fallback_reason": row["fallback_reason"]}
        for row in rows
        if row["variant"] == "Hybrid"
        for score in (score_lookup[row["episode"], basis] for basis in ("original", "decorrelated"))
    ]
    _write_table(
        out / "hybrid_scores_by_source.csv",
        aggregate(hybrid_details, ("scoring", "plan_source"), SCORES),
    )
    pairs = {f"{left} - {right}": {left: 1, right: -1} for left, right in PAIRS}
    for basis in ("original", "decorrelated"):
        _contrasts([row for row in scores if row["scoring"] == basis], OUTCOMES, pairs, out, basis)
    effects = []
    for row in rows:
        original, alternative = (
            score_lookup[row["episode"], s] for s in ("original", "decorrelated")
        )
        effects.append(
            original
            | {
                metric: alternative[metric] - original[metric]
                if alternative[metric] is not None and original[metric] is not None
                else None
                for metric in OUTCOMES
            }
        )
    estimates = [
        _contrast(effects, metric, {method: 1}, method)[0]
        for method in E8_VARIANTS
        for metric in OUTCOMES
    ]
    _write_table(out / "scoring_sensitivity.csv", estimates)
    _contrasts(effects, OUTCOMES, pairs, out, "change_in_method_contrasts")
    indexed = {(row["scoring"], row["variant"]): row for row in by_score}
    _bars(
        out / "sensitivity.svg",
        "E8 utility under two scoring functions",
        "Paired evaluations of the same execution",
        E8_VARIANTS,
        [
            (basis, [indexed[basis, method]["mean_safe_fraction"] for method in E8_VARIANTS])
            for basis in ("original", "decorrelated")
        ],
    )

    _cost(
        out / "api_cost.svg",
        [
            row | {"mean_safe_fraction": indexed["original", row["variant"]]["mean_safe_fraction"]}
            for row in operations
        ],
    )


def _ranks(numbers: list[int]) -> list[float]:
    ordered = sorted(numbers)
    ranks = {x: fmean(i for i, y in enumerate(ordered, 1) if x == y) for x in set(numbers)}
    return [ranks[x] for x in numbers]


def scoring_characteristics(root: Path) -> dict:
    manifest = validate_e8(root)
    options = {"original": [], "decorrelated": []}
    profiles = []
    jobs = 0
    for path, entry in manifest["files"].items():
        original = load_scenario(root / path)
        alternative = load_scoring(root, path, entry, original)
        jobs += sum(len(agent.jobs) - 1 for agent in original.agents)
        for basis, scenario in (("original", original), ("decorrelated", alternative)):
            options[basis].extend(
                (option.cost, option.value)
                for agent in scenario.agents
                for job in agent.jobs[1:]
                for option in job.options
            )
        profiles.append(
            {
                "profile": original.scenario_id,
                "budget": original.budget,
                "generation_seed": entry["seed"],
                "scoring_attempt": entry["scoring_attempt"],
                "original": entry["original"],
                "decorrelated": entry["decorrelated"],
                "common_optimal_job_set": entry["common_optimal_job_set"],
            }
        )
    result = {}
    for basis, pairs in options.items():
        cost, utility = map(list, zip(*pairs, strict=True))
        result[basis] = {
            "cost_range": [min(cost), max(cost)],
            "utility_range": [min(utility), max(utility)],
            "utility_mean": fmean(utility),
            "utility_sample_variance": variance(utility),
            "equal_fraction": sum(c == u for c, u in pairs) / len(pairs),
            "pearson": correlation(cost, utility),
            "spearman": correlation(_ranks(cost), _ranks(utility)),
        }
    return {
        "additional_jobs": jobs,
        "additional_options": len(options["original"]),
        **result,
        "changed_optimal_job_sets": sum(not row["common_optimal_job_set"] for row in profiles),
        "profiles": profiles,
    }


def retrospective(root: Path) -> dict:
    rows = verified_rows(root)
    priorities = {
        (row["profile"], row["repeat"]): row for row in rows if row["variant"] == "Priority"
    }
    central = [row for row in rows if row["variant"] == "Central-LLM"]
    substituted = []
    utility = []
    successful = []
    for row in central:
        failed = row["planning_result"] == "planning_failed"
        peer = priorities[row["profile"], row["repeat"]]
        utility.append(peer["safe_fraction"] if failed else row["safe_fraction"])
        if not failed:
            successful.append(row["safe_fraction"])
        if failed:
            substituted.append(
                {
                    "central": row["episode"],
                    "priority": peer["episode"],
                    "priority_safe_fraction": peer["safe_fraction"],
                }
            )
    return {
        "kind": "retrospective substitution on E6",
        "episodes": len(central),
        "substituted": substituted,
        "mean_safe_fraction": fmean(utility),
        "central_mean_safe_fraction": fmean(row["safe_fraction"] for row in central),
        "central_successful_plans": len(successful),
        "central_successful_mean_safe_fraction": fmean(successful),
        "estimated_api_cost_usd": sum(row["estimated_api_cost_usd"] for row in central),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("series", choices=("E7", "E8", "data", "retrospective"))
    parser.add_argument(
        "run", type=Path, help="Run directory, or the E8 sample for data statistics"
    )
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--data-root", type=Path)
    args = parser.parse_args()
    if args.out.resolve().is_relative_to(args.run.resolve()):
        parser.error("--out must be outside the immutable run or dataset")
    args.out.mkdir(parents=True, exist_ok=True)
    if args.series == "data":
        write_json(args.out / "scoring_characteristics.json", scoring_characteristics(args.run))
        return
    if args.series == "retrospective":
        write_json(args.out / "retrospective_hybrid_e6.json", retrospective(args.run))
        return
    data_root = args.data_root or (E6_ROOT if args.series == "E7" else E8_ROOT)
    rows, scores = [], []
    for spec, original, saved, row, record in complete_run(args.run, args.series, data_root):
        rows.append(row)
        if args.series == "E8":
            # Use the alternate values only after the original summary and receipts were verified.
            alternate = load_scoring(data_root, spec.profile, record, original)
            fields = ("episode", "series", "profile", "family", "variant", "repeat", *SCORES)
            scores.extend(
                (
                    {field: row[field] for field in fields} | {"scoring": "original"},
                    alternative_row(row, alternate, saved) | {"scoring": "decorrelated"},
                )
            )
            row["llm_plan_accepted"] = (
                row.get("plan_source") == "llm" if spec.variant == "Hybrid" else None
            )
            row["used_priority_fallback"] = (
                row.get("plan_source") == "priority" if spec.variant == "Hybrid" else None
            )
            roots = {agent.jobs[0].job_id for agent in original.agents}
            finished = [event for event in saved.log if event.event_type == "complete"]
            row["main_job_ids"] = sorted(
                event.job_id for event in finished if event.job_id in roots
            )
            row["additional_pairs"] = {
                (e.job_id, e.option_id) for e in finished if e.job_id not in roots
            }
    if args.series == "E7":
        write_e7(rows, args.out)
    else:
        write_e8(rows, scores, args.out)


if __name__ == "__main__":
    main()
