"""Run the manifest, journal, replay and analysis pipeline with clients on old dev profiles."""

from __future__ import annotations

import csv
import sys

import pytest

from project_d.evaluation import bootstrap, e7_e8_analysis
from project_d.experiments.matrix import (
    DATA_ROOT,
    E7_VARIANTS,
    E8_VARIANTS,
    EpisodeSpec,
    load_manifest,
    run_specs,
)
from project_d.experiments.preflight import cells, verify
from project_d.experiments.replay_check import main as replay
from test_baseline_contract import RecordingClient
from test_centralized import PlannerClient
from test_e8_hybrid import different_values


class MockClient:
    def __init__(self):
        self.central = PlannerClient(None, None, None)
        self.distributed = RecordingClient()

    def chat(self, messages, tools):
        if [tool["function"]["name"] for tool in tools] == ["submit_portfolio"]:
            return self.central.chat(messages, tools)
        return self.distributed.chat(messages, tools)


def _records(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


@pytest.mark.parametrize("series,variants", (("E7", E7_VARIANTS), ("E8", E8_VARIANTS)))
def test_dev_pipeline_with_mock_clients(series, variants, tmp_path, monkeypatch):
    root, out = tmp_path / "run", tmp_path / "analysis"
    profiles = ("dev/dev_s2_01.json", "dev/dev_s2_02.json")
    specs = [
        EpisodeSpec(series, profile, variant, repeat)
        for profile in profiles
        for repeat in range(4)
        for variant in variants
    ]
    rows = run_specs(specs, DATA_ROOT, root, lambda seed: MockClient(), run_identity={})
    assert len(rows) == len(specs)
    assert all(not row["failure"] and not row["audit_issues"] for row in rows)
    assert replay([str(root)]) == 0

    # Route only the test's analysis to these dev cells. The CLI's real test matrix stays frozen.
    manifest = load_manifest(DATA_ROOT)
    monkeypatch.setattr(e7_e8_analysis, "supplementary_manifest", lambda *_: manifest)
    monkeypatch.setattr(e7_e8_analysis, "build_matrix", lambda *_: specs)
    monkeypatch.setattr(e7_e8_analysis, "load_scoring", lambda *args: different_values(args[-1]))
    monkeypatch.setattr(bootstrap, "DRAW_COUNT", 20)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "analysis",
            series,
            str(root),
            "--data-root",
            str(DATA_ROOT),
            "--out",
            str(out),
        ],
    )
    e7_e8_analysis.main()
    if series == "E7":
        assert len(_records(out / "episodes.csv")) == 32
        assert len(_records(out / "factorial.csv")) == (
            len(e7_e8_analysis.FACTORIAL) * len(e7_e8_analysis.E7_METRICS)
        )
        assert (out / "fairness.svg").is_file()
    else:
        scored = _records(out / "scores.csv")
        assert len(scored) == 112 and len(_records(out / "executions.csv")) == 56
        assert all("estimated_api_cost_usd" not in row for row in scored)
        assert _records(out / "hybrid_fallbacks.csv") == [
            {"episodes": "8", "reason": "planning_failed"}
        ]
        assert (out / "sensitivity.svg").is_file()


def test_fixed_dev_preflight_inventory_and_receipts(tmp_path):
    for series, count in (("E7", 6), ("E8", 2)):
        root = tmp_path / series
        specs = cells(series)
        rows = run_specs(specs, DATA_ROOT, root, lambda seed: MockClient(), run_identity={})
        assert len(rows) == verify(series, root) == count
        assert {spec.profile for spec in specs} == {"dev/dev_s2_02.json", "dev/dev_s3_02.json"}
        assert replay([str(root)]) == 0
