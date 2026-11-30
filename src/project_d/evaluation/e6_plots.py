"""SVG figures for E6, sharing the style of the original test analysis."""

from __future__ import annotations

from pathlib import Path
from statistics import fmean
from typing import Any

from project_d.evaluation.plots import AGREEMENT_COLORS, MUTED, Svg

PALETTE = ("#257de0", "#f47230", "#107b68", "#895499")
STRUCTURED = ("A/VBC", "A/VBC-F", "A/VBC-Strict")


def _bars(path: Path, title: str, subtitle: str, labels, series, maximum: float = 1.0) -> None:
    svg = Svg(900, 362, title)
    left, right, top, bottom = 65, 880, 86, 319
    svg.text(16, 25, title, 16, weight="bold")
    svg.text(16, 44, subtitle, 11, color=MUTED)
    for index in range(5):
        fraction = index / 4
        y = bottom - fraction * (bottom - top)
        svg.line(left, y, right, y)
        svg.text(left - 8, y + 4, f"{fraction * maximum:.2f}", 10, "end", MUTED)
    step = (right - left) / len(labels)
    x = left
    for index, (label, values) in enumerate(series):
        color = PALETTE[index]
        svg.rect(x, 58, 11, 11, color, stroke="none")
        svg.text(x + 15, 68, label, 11)
        x += 32 + 6.5 * len(label)
        width = min(24, step / (len(series) + 2))
        for group, value in enumerate(values):
            midpoint = left + step * (group + 0.5)
            bar_x = midpoint + (index - len(series) / 2) * (width + 2)
            if value is not None:
                y = bottom - value * (bottom - top) / maximum
                svg.bar(bar_x, bottom, y, width, color)
    for group, label in enumerate(labels):
        svg.text(left + step * (group + 0.5), 337, label, 11, "middle")
    svg.save(path)


def _cost(path: Path, methods: list[dict[str, Any]]) -> None:
    svg = Svg(870, 354, "Safe utility versus estimated API cost")
    svg.text(16, 24, "Safe utility versus estimated API cost", 16, weight="bold")
    svg.text(16, 44, "Mean episode cost in USD and mean U_safe/U*", 11, color=MUTED)
    left, right, top, bottom = 60, 610, 78, 308
    costs = [row["mean_estimated_api_cost_usd"] for row in methods]
    x_max = max((value for value in costs if value is not None), default=0) or 0.001
    colors = (*PALETTE, *AGREEMENT_COLORS)
    for index in range(5):
        fraction = index / 4
        x = left + fraction * (right - left)
        y = bottom - fraction * (bottom - top)
        svg.line(left, y, right, y)
        svg.line(x, top, x, bottom)
        svg.text(left - 8, y + 4, f"{fraction:.2f}", 10, "end", MUTED)
        svg.text(x, bottom + 20, f"${x_max * fraction:.4f}", 10, "middle", MUTED)
    for index, (row, cost) in enumerate(zip(methods, costs, strict=True)):
        y = top + index * 23
        color = colors[index]
        svg.circle(645, y - 3, 5, color)
        svg.text(658, y, row["variant"] + (" (usage missing)" if cost is None else ""), 11)
        if cost is not None:
            svg.circle(
                left + (right - left) * cost / x_max,
                bottom - (bottom - top) * row["mean_safe_fraction"],
                5,
                color,
            )
    svg.save(path)


def plot_e6(rows: list[dict[str, Any]], methods: list[dict[str, Any]], output: Path) -> None:
    labels = [row["variant"] for row in methods]
    _bars(
        output / "utility.svg",
        "Utility by method",
        "Mean fractions of the profile optimum",
        labels,
        [
            ("U/U*", [row["mean_raw_fraction"] for row in methods]),
            ("U_safe/U*", [row["mean_safe_fraction"] for row in methods]),
        ],
        max(1.0, *(row["mean_raw_fraction"] for row in methods)),
    )
    _cost(output / "api_cost.svg", methods)

    def mean_for(method: str, metric: str) -> float | None:
        values = [
            row[metric] for row in rows if row["variant"] == method and row[metric] is not None
        ]
        return fmean(values) if values else None

    _bars(
        output / "fairness.svg",
        "Individual satisfaction and fairness",
        "Mean safe ratios by original user role, with the episode minimum and Jain index",
        labels,
        [
            (title, [mean_for(method, metric) for method in labels])
            for title, metric in (
                ("User A", "safe_q_user_A"),
                ("User B", "safe_q_user_B"),
                ("Minimum", "safe_minimum"),
                ("Jain when defined", "safe_jain"),
            )
        ],
    )
    _bars(
        output / "agreements.svg",
        "Budget feasibility and repairs",
        "Episode shares, except successful repairs among opened repairs",
        STRUCTURED,
        [
            (title, [mean_for(method, metric) for method in STRUCTURED])
            for title, metric in (
                ("v1 over budget", "v1_over_budget"),
                ("Confirmed within budget", "budget_feasible_agreement"),
                ("Repair opened", "repair_opened"),
                ("Repair fixed budget", "repair_budget_fixed"),
            )
        ],
    )
