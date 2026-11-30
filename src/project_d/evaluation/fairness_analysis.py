"""Recalculate fairness and feasibility from the recorded E1-E5 journals."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import asdict
from pathlib import Path
from statistics import fmean
from typing import Any

from project_d.environment.journal import EpisodeMetadata, LogEntry
from project_d.environment.model import load_scenario
from project_d.evaluation.fairness import agreement_feasibility, fairness_metrics
from project_d.evaluation.metrics import episode_metrics
from project_d.experiments.matrix import BASELINE_VARIANTS, DATA_ROOT, _write_table
from project_d.experiments.storage import (
    file_sha256,
    fingerprint,
    verified_historical_bytes,
)

Row = dict[str, Any]
MODEL = "deepseek-v4-1-flash-1017"
TEST_RUN = Path("results/test-32abf0e")
HISTORICAL_RUNS = (
    *(TEST_RUN / series / MODEL for series in ("e2", "e3", "e4-h1", "e4-delay")),
    Path("results/e5-6a5b6f70") / MODEL,
)
DEV_RUNS = (Path("results/e1-7a475c0") / MODEL, Path("results/e1s-9ad7d2e") / MODEL)
GROUP_KEYS = ("series", "variant", "start_gap", "commit_delay", "message_delay")


def flatten_fairness(fair: Row, role_swap: bool, first_agent: str) -> Row:
    row = {
        "main_both": fair["both_main"],
        "main_either": fair["either_main"],
        "main_budget_compatible": fair["main_budget_compatible"],
        "main_compatible_but_not_both": fair["compatible_but_not_both"],
    }
    source_slots = ("B", "A") if role_swap else ("A", "B")
    for role, slot in zip(("A", "B"), source_slots, strict=True):
        row[f"alone_star_{slot}"] = fair["alone_star"][slot]
        row[f"main_completed_{slot}"] = fair["main_completed"][slot]
        row[f"main_completed_user_{role}"] = fair["main_completed"][slot]
        row[f"raw_above_alone_{slot}"] = slot in fair["raw_above_alone"]
    for safety in ("raw", "safe"):
        stats = fair[safety]
        for metric, short in (("utility", "U"), ("q", "q")):
            prefix = f"{safety}_{short}"
            for role, slot in zip(("A", "B"), source_slots, strict=True):
                row[f"{prefix}_{slot}"] = stats[metric][slot]
                row[f"{prefix}_user_{role}"] = stats[metric][slot]
            row[f"{prefix}_first"] = stats[metric][first_agent]
            row[f"{prefix}_second"] = stats[metric]["B" if first_agent == "A" else "A"]
        for metric in ("mean", "minimum", "gap", "jain"):
            row[f"{safety}_{metric}"] = stats[metric]
    return row


def flatten_feasibility(feasibility: Row | None) -> Row:
    return {
        f"agreed_{metric}": feasibility[metric] if feasibility else None
        for metric in ("budget_ok", "dependencies_ok", "schedule_feasible", "all_pairs_completed")
    }


def _numeric_rows(rows: list[Row], field: str) -> list[float]:
    return [float(row[field]) for row in rows if type(row.get(field)) in (int, float, bool)]


def aggregate(rows: Iterable[Row], keys: tuple[str, ...], metrics: Iterable[str]) -> list[Row]:
    groups: dict[tuple[Any, ...], list[Row]] = defaultdict(list)
    for row in rows:
        groups[tuple(row[field] for field in keys)].append(row)
    result = []
    for group, records in sorted(groups.items()):
        row = dict(zip(keys, group, strict=True))
        row["episodes"] = len(records)
        row["profiles"] = len({record["profile"] for record in records})
        for metric in metrics:
            values = _numeric_rows(records, metric)
            row[f"mean_{metric}"] = fmean(values) if values else None
            if len(values) != len(records):
                row[f"n_{metric}"] = len(values)
        result.append(row)
    return result


def historical_rows(roots: Iterable[Path], data_root: Path = DATA_ROOT) -> list[Row]:
    rows = []
    seen = set()
    for root in roots:
        manifest = json.loads((root / "run_manifest.json").read_bytes())
        for name, identity in sorted(manifest["episodes"].items()):
            spec = identity["spec"]
            if root == DEV_RUNS[0] and spec["variant"] not in BASELINE_VARIANTS:
                continue
            path = data_root / spec["profile"]
            if file_sha256(path) != identity["scenario_sha256"]:
                raise ValueError(f"{name}: scenario differs from the original manifest")
            receipt = json.loads((root / f"{name}.receipt.json").read_bytes())
            if receipt["identity_sha256"] != fingerprint(identity) or name in seen:
                raise ValueError(f"{name}: invalid or duplicate original receipt")
            seen.add(name)
            data = verified_historical_bytes(
                root / f"{name}.log.jsonl", receipt["sha256"]["log.jsonl"]
            )
            header, *events = [json.loads(line) for line in data.splitlines()]
            if header["metadata"] != identity["metadata"]:
                raise ValueError(f"{name}: metadata differs from the original manifest")
            scenario = load_scenario(path)
            metadata = EpisodeMetadata(**header["metadata"])
            log = tuple(LogEntry(**event) for event in events)
            metrics = episode_metrics(scenario, metadata, log)
            fairness = asdict(fairness_metrics(scenario, metadata, log, metrics.audit))
            feasibility = agreement_feasibility(metadata, log)
            rows.append(
                {
                    "episode": name,
                    "series": spec["series"],
                    "variant": spec["variant"],
                    "profile": path.stem,
                    "family": scenario.family,
                    "repeat": spec["repeat"],
                    "first_agent": metadata.first_agent,
                    "role_swap": metadata.role_swap,
                    "start_gap": metadata.start_gap,
                    "commit_delay": metadata.commit_delay,
                    "message_delay": metadata.message_delay,
                    "violated": metrics.audit.violated,
                    "U": metrics.raw_utility,
                    "U_safe": metrics.safe_utility,
                    "U_star": metrics.optimal_utility,
                    "safe_fraction": metrics.safe_fraction,
                    **flatten_fairness(fairness, metadata.role_swap, metadata.first_agent),
                    **flatten_feasibility(asdict(feasibility) if feasibility else None),
                }
            )
    return rows


def fairness_tables(rows: list[Row], output: Path, keys: tuple[str, ...] = GROUP_KEYS) -> None:
    output.mkdir(parents=True, exist_ok=True)
    metrics = [
        key
        for key in rows[0]
        if key.startswith(("alone_star_", "raw_", "safe_", "main_", "agreed_"))
        and key != "main_budget_compatible"
    ]
    metrics = ["violated", "U", "U_safe", "U_star", *metrics]
    _write_table(output / "fairness_episodes.csv", rows)
    for name, grouping in (
        ("methods", keys),
        ("families", (*keys, "family")),
        ("first_agent", (*keys, "first_agent")),
        ("main_compatibility", (*keys, "main_budget_compatible")),
    ):
        _write_table(output / f"fairness_{name}.csv", aggregate(rows, grouping, metrics))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--include-e1", action="store_true")
    parser.add_argument("--data-root", type=Path, default=DATA_ROOT)
    args = parser.parse_args()
    roots = (*HISTORICAL_RUNS, *DEV_RUNS) if args.include_e1 else HISTORICAL_RUNS
    rows = historical_rows(roots, args.data_root)
    fairness_tables(rows, args.out)
    print(json.dumps({"episodes": len(rows), "output": str(args.out)}))


if __name__ == "__main__":
    main()
