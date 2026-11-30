"""Analyze a complete E6 run from its verified artifacts."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from statistics import fmean

from project_d.environment.model import Comm, load_scenario
from project_d.evaluation.bootstrap import paired_stratified_bootstrap
from project_d.evaluation.e6_plots import plot_e6
from project_d.evaluation.fairness_analysis import (
    Row,
    aggregate,
    fairness_tables,
    flatten_fairness,
    flatten_feasibility,
)
from project_d.experiments.e6_dataset import E6_ROOT, validate_e6
from project_d.experiments.matrix import E6_VARIANTS, _summarize_records, _write_table, build_matrix
from project_d.experiments.storage import RunStore, file_sha256, fingerprint

CONTRASTS = (
    ("A/VBC-Strict", "A/VBC"),
    ("A/VBC-Strict", "A/VBC-F"),
    ("A/VBC-Strict", "A/F"),
    (Comm.CENTRAL_LLM.value, "A/F"),
    (Comm.CENTRAL_LLM.value, "A/VBC"),
    *((Comm.PRIORITY.value, reference) for reference in E6_VARIANTS if reference != Comm.PRIORITY),
)
PAIRED_METRICS = (
    "safe_fraction",
    "safe_mean",
    "safe_minimum",
    "safe_gap",
    "main_both",
    "estimated_api_cost_usd",
)
OPERATIONS = (
    "raw_fraction",
    "safe_fraction",
    "U",
    "U_safe",
    "U_star",
    "violated",
    "completed_jobs",
    "unused_budget",
    "completion_time",
    "budget_refusals",
    "llm_calls",
    "model_tool_calls",
    "environment_actions",
    "http_attempts",
    "http_seconds",
    "prompt_tokens",
    "cached_prompt_tokens",
    "completion_tokens",
    "reasoning_tokens",
    "turns_without_cache_usage",
    "estimated_api_cost_usd",
    "preparation_llm_seconds",
    "execution_llm_seconds",
    "planning_wall_seconds",
    "execution_wall_seconds",
    "no_agreement",
    "fallback",
    "plan_released",
    "v1_over_budget",
    "v2_over_budget",
    "repair_opened",
    "repair_budget_fixed",
    "final_within_budget",
    "budget_feasible_agreement",
    "agreed_budget_ok",
    "agreed_dependencies_ok",
    "agreed_schedule_feasible",
    "agreed_all_pairs_completed",
    "planning_success",
    "planning_attempts",
    "planning_repairs",
    "selected_jobs",
)
CENTRAL_ERRORS = (
    "invalid_tool_call",
    "over_budget",
    "missing_dependency",
    "horizon_unreachable",
    "wrong_owner",
    "unknown_job",
    "unknown_option",
    "duplicate_job",
)


def _flatten(row: Row) -> Row:
    repair = row["v3_status"] is not None
    status = row["planning_result"]
    return {
        **{
            key: value
            for key, value in row.items()
            if key not in {"llm_turns", "tool_calls"} and not isinstance(value, dict)
        },
        "llm_calls": row["llm_turns"],
        **flatten_fairness(row["fairness"], row["role_swap"], row["first_agent"]),
        **flatten_feasibility(row["agreement_feasibility"]),
        "no_agreement": row["agreement"] == "agreement_failed" if row["agreement"] else None,
        "v1_over_budget": row["v1_status"] == "OVER_BUDGET" if row["v1_status"] else None,
        "v2_over_budget": row["v2_status"] == "OVER_BUDGET" if row["v2_status"] else None,
        "final_within_budget": (
            row["final_plan_status"] == "WITHIN_BUDGET" if row["final_plan_status"] else None
        ),
        "budget_feasible_agreement": (
            bool(row["agreement_feasibility"] and row["agreement_feasibility"]["budget_ok"])
            if row["agreement"]
            else None
        ),
        "repair_opened": repair if row["variant"] == "A/VBC-Strict" else None,
        "repair_budget_fixed": row["v3_status"] == "WITHIN_BUDGET" if repair else None,
        "planning_success": status == "planned" if status else None,
    }


def verified_rows(root: Path, data_root: Path = E6_ROOT) -> list[Row]:
    identity = json.loads((root / "run_manifest.json").read_bytes())
    specs = build_matrix("E6", validate_e6(data_root))
    if set(identity["episodes"]) != {spec.name for spec in specs}:
        raise ValueError("analysis requires the complete 280-episode E6 matrix")
    if identity["scenario_manifest_sha256"] != file_sha256(data_root / "manifest.json"):
        raise ValueError("run scenario manifest differs from the frozen E6 dataset")
    store = RunStore(root, identity)
    rows = []
    for spec in specs:
        path = data_root / spec.profile
        expected = identity["episodes"][spec.name]
        if expected["spec"] != asdict(spec) or expected["scenario_sha256"] != file_sha256(path):
            raise ValueError(f"{spec.name}: manifest does not describe the frozen profile and cell")
        saved = store.load(spec.name, archive_incomplete=False)
        if saved is None:
            raise ValueError(f"{spec.name}: missing successful receipt")
        row = _summarize_records(
            spec,
            load_scenario(path),
            saved.turns,
            identity["context_length"],
            metadata=saved.metadata,
            log=saved.log,
            prompt_version=saved.prompt_version,
        )
        if row["failure"] is not None or fingerprint(saved.summary) != fingerprint(row):
            raise ValueError(f"{spec.name}: summary is inconsistent with its journals")
        # RunStore's complete journal audit requires one recorded action per decision.
        environment_actions = sum(entry.event_type == "decision" for entry in saved.log)
        rows.append(_flatten(row) | {"environment_actions": environment_actions})
    return rows


def _paired(rows: list[Row]) -> tuple[list[Row], list[Row]]:
    lookup = {(row["variant"], row["profile"], row["repeat"]): row for row in rows}
    keys = sorted({(row["profile"], row["repeat"]) for row in rows})
    effects, profiles = [], []
    for candidate, reference in CONTRASTS:
        for metric in PAIRED_METRICS:
            cohort = [
                row | {metric: float(row[metric])}
                for row in rows
                if row["variant"] in (candidate, reference) and row[metric] is not None
            ]
            if len(cohort) != 2 * len(keys):
                continue
            comparison = {"candidate": candidate, "reference": reference, "metric": metric}
            bootstrap = asdict(paired_stratified_bootstrap(cohort, candidate, reference, metric))
            effects.append(comparison | bootstrap)
            for profile in sorted({profile for profile, _ in keys}):
                differences = [
                    float(lookup[candidate, name, repeat][metric])
                    - float(lookup[reference, name, repeat][metric])
                    for name, repeat in keys
                    if profile == name
                ]
                profiles.append(
                    {
                        **comparison,
                        "profile": profile,
                        "family": lookup[candidate, profile, 0]["family"],
                        "differences_by_repeat": json.dumps(differences),
                        "mean_difference": fmean(differences),
                    }
                )
    return effects, profiles


def write_analysis(rows: list[Row], output: Path) -> None:
    fairness_tables(rows, output, ("series", "variant"))
    methods = aggregate(rows, ("variant",), OPERATIONS)
    for method in methods:
        cohort = [row for row in rows if row["variant"] == method["variant"]]
        costs = [row["estimated_api_cost_usd"] for row in cohort]
        method["total_estimated_api_cost_usd"] = (
            sum(costs) if all(cost is not None for cost in costs) else None
        )
    _write_table(output / "methods.csv", methods)
    _write_table(output / "families.csv", aggregate(rows, ("variant", "family"), OPERATIONS))
    _write_table(
        output / "first_agent.csv", aggregate(rows, ("variant", "first_agent"), OPERATIONS)
    )
    failures = Counter(
        error
        for row in rows
        if row["variant"] == Comm.CENTRAL_LLM
        for error in row["planning_errors"]
    )
    _write_table(
        output / "central_errors.csv",
        [
            {"error": error, "count": failures[error]}
            for error in sorted(failures.keys() | set(CENTRAL_ERRORS))
        ],
    )
    effects, profiles = _paired(rows)
    _write_table(output / "paired.csv", effects)
    _write_table(output / "paired_profiles.csv", profiles)
    plot_e6(rows, methods, output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--data-root", type=Path, default=E6_ROOT)
    args = parser.parse_args()
    if args.out.resolve().is_relative_to(args.run.resolve()):
        parser.error("--out must be outside the immutable run directory")
    rows = verified_rows(args.run, args.data_root)
    write_analysis(rows, args.out)
    print(json.dumps({"episodes": len(rows), "output": str(args.out)}))


if __name__ == "__main__":
    main()
