"""Verify the frozen sample and manifest-backed alternating evaluation."""

from __future__ import annotations

from dataclasses import replace

import pytest

from project_d.environment.model import load_scenario
from project_d.evaluation.e7_e8_analysis import FACTORIAL, _contrast, scoring_characteristics
from project_d.experiments.e6_dataset import E6_ROOT
from project_d.experiments.e8_dataset import E8_ROOT, load_scoring, public_key, validate_e8
from project_d.experiments.matrix import E7_VARIANTS, build_matrix, main, supplementary_manifest


def test_frozen_matrices_and_scoring():
    e7 = build_matrix("E7", supplementary_manifest("E7", E6_ROOT))
    manifest = validate_e8(E8_ROOT)
    e8 = build_matrix("E8", manifest)
    assert len(e7) == 160 and len(e8) == 280
    assert sum(spec.variant == "Priority" for spec in e8) == 40
    assert all(
        len({spec.repeat for spec in e8 if spec.profile == profile}) == 4
        for profile in manifest["files"]
    )
    stats = scoring_characteristics(E8_ROOT)
    assert (stats["additional_jobs"], stats["additional_options"]) == (25, 50)
    assert stats["original"]["equal_fraction"] == 1
    assert stats["decorrelated"]["equal_fraction"] == pytest.approx(0.24)
    assert stats["decorrelated"]["spearman"] == pytest.approx(0.84836765)
    profiles = set()
    for path, entry in manifest["files"].items():
        original = load_scenario(E8_ROOT / path)
        alternate = load_scoring(E8_ROOT, path, entry, original)
        key = public_key(original)
        assert public_key(replace(alternate, agents=alternate.agents[::-1])) == key
        profiles.add(key)
    assert len(profiles) == 10


@pytest.mark.parametrize("series", ("E7", "E8"))
def test_partial_real_test_is_forbidden(series):
    assert main([series, "--allow-test", "--repeats", "1"]) == 2


def test_factorial_contrast_uses_matched_repeats_and_ignores_undefined_profile():
    rows = [
        {
            "series": "E7",
            "profile": profile,
            "family": "S0",
            "repeat": repeat,
            "variant": method,
            "score": value + repeat + 2 * profile,
        }
        for profile in range(2)
        for repeat in range(4)
        for method, value in zip(E7_VARIANTS, (2, 4, 5, 9), strict=True)
    ]
    rows[-1]["score"] = None
    result, pairs = _contrast(rows, "score", FACTORIAL["interaction"], "interaction")
    assert result["profiles"] == 1
    assert [row["difference"] for row in pairs] == [2] * 4
    with pytest.raises(ValueError, match="incomplete contrast"):
        _contrast(rows[:-1], "score", FACTORIAL["interaction"], "interaction")
