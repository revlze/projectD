"""Run eight fixed E7/E8 technical preflight cells on the original dev sample."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict, replace
from pathlib import Path

from project_d.agents.llm_client import LLMConfig, OpenAICompatibleClient
from project_d.agents.providers import provider_config
from project_d.experiments.matrix import (
    DATA_ROOT,
    E6_MODEL,
    FACTORIAL_VARIANTS,
    EpisodeSpec,
    load_manifest,
    run_manifest,
    run_specs,
    verify_profiles,
)
from project_d.experiments.storage import RunStore, file_sha256

DEV_PROFILES = ("dev/dev_s2_02.json", "dev/dev_s3_02.json")


def cells(series: str) -> list[EpisodeSpec]:
    variants = FACTORIAL_VARIANTS if series == "E7" else ("Hybrid",)
    return [
        EpisodeSpec(series, profile, variant, repeat)
        for repeat, profile in enumerate(DEV_PROFILES)
        for variant in variants
    ]


def verify(series: str, root: Path) -> int:
    specs = cells(series)
    manifest = load_manifest(DATA_ROOT)
    verify_profiles(DATA_ROOT, manifest, (spec.profile for spec in specs))
    identity = json.loads((root / "run_manifest.json").read_bytes())
    if identity["scenario_manifest_sha256"] != file_sha256(DATA_ROOT / "manifest.json"):
        raise ValueError(f"{series}: preflight must use the original dev sample")
    if set(identity["episodes"]) != {spec.name for spec in specs}:
        raise ValueError(f"{series}: preflight inventory does not match the fixed dev cells")
    store = RunStore(root, identity)
    for spec in specs:
        claimed = identity["episodes"][spec.name]
        if (
            claimed["spec"] != asdict(spec)
            or claimed["scenario_sha256"] != file_sha256(DATA_ROOT / spec.profile)
            or store.load(spec.name, archive_incomplete=False) is None
        ):
            raise ValueError(f"{spec.name}: missing or mismatched audited receipt")
    return len(specs)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--verify-only", action="store_true", help="Audit saved preflight receipts offline"
    )
    args = parser.parse_args()
    if args.verify_only:
        for series in ("E7", "E8"):
            print(
                json.dumps(
                    {"series": series, "verified": verify(series, args.out / series.lower())}
                )
            )
        return 0
    config = provider_config(
        "mistral", LLMConfig(model=E6_MODEL, temperature=0.3, reasoning_effort="none")
    )
    identity = run_manifest(config, 0, None, "mistral")
    for series in ("E7", "E8"):
        rows = run_specs(
            cells(series),
            DATA_ROOT,
            args.out / series.lower(),
            lambda seed: OpenAICompatibleClient(replace(config, seed=seed)),
            run_identity=identity,
        )
        failed = sum(row["failure"] is not None for row in rows)
        issues = sum(row.get("audit_issues", 0) for row in rows)
        print(
            json.dumps(
                {"series": series, "episodes": len(rows), "failed": failed, "audit_issues": issues}
            ),
            flush=True,
        )
        if failed or issues:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
