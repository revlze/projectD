"""Freeze and verify E6's independent test sample."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from project_d.environment.actions import SubmitJob
from project_d.environment.model import PROTOCOL_SUBMISSION_OPEN_AT, RunConfig, load_scenario
from project_d.evaluation.metrics import episode_metrics, optimal_utility
from project_d.experiments.generator import FAMILIES, generate, profile_key, validate_dataset
from project_d.simulation.scheduler import ScriptedPolicy, run_episode

E6_ROOT = Path("data/scenarios_e6")
ORIGINAL_ROOT = Path("data/scenarios")
SEED = 20261130
POSITIONS = (1, 4)
SELECTION_RULE = (
    "Take test positions 01 and 04 of S0-S4 in family/position order. If a candidate "
    "duplicates any original or already selected economic profile, try the same position "
    "in a full dataset generated with seed + 1, seed + 2, and so on."
)


def _sample(original: Path, scratch: Path) -> tuple[dict, dict[str, bytes]]:
    original_manifest = validate_dataset(original)
    seen = {profile_key(load_scenario(original / path)) for path in original_manifest["files"]}
    files, payloads, generated = {}, {}, {}
    for family in FAMILIES:
        for position in POSITIONS:
            filename = f"test/test_{family.lower()}_{position:02d}.json"
            candidate_seed = SEED
            while True:
                generated_root = scratch / str(candidate_seed)
                if candidate_seed not in generated:
                    generated[candidate_seed] = generate(generated_root, candidate_seed)
                    validate_dataset(generated_root)
                path = generated_root / filename
                key = profile_key(load_scenario(path))
                if key not in seen:
                    break
                candidate_seed += 1
            seen.add(key)
            files[filename] = {
                **generated[candidate_seed]["files"][filename],
                "seed": candidate_seed,
            }
            payloads[filename] = path.read_bytes()
    manifest = {
        "series": "E6",
        "seed": SEED,
        "submission_open_at": PROTOCOL_SUBMISSION_OPEN_AT,
        "selection_rule": SELECTION_RULE,
        "original_manifest_sha256": hashlib.sha256(
            (original / "manifest.json").read_bytes()
        ).hexdigest(),
        "files": files,
    }
    return manifest, payloads


def _manifest_bytes(manifest: dict) -> bytes:
    return (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def freeze_e6(root: Path, original: Path = ORIGINAL_ROOT) -> None:
    with TemporaryDirectory() as temporary:
        manifest, payloads = _sample(original, Path(temporary))
    root.mkdir(parents=True, exist_ok=False)
    (root / "test").mkdir()
    for filename, data in payloads.items():
        (root / filename).write_bytes(data)
    (root / "manifest.json").write_bytes(_manifest_bytes(manifest))


def validate_e6(root: Path, original: Path = ORIGINAL_ROOT) -> dict:
    with TemporaryDirectory() as temporary:
        manifest, payloads = _sample(original, Path(temporary))
    paths = {path.relative_to(root).as_posix() for path in root.rglob("*.json")}
    if paths != {*payloads, "manifest.json"}:
        raise ValueError("E6 must contain exactly the ten frozen profiles and their manifest")
    if (root / "manifest.json").read_bytes() != _manifest_bytes(manifest):
        raise ValueError("E6 manifest differs from the preregistered generation")
    for filename, data in payloads.items():
        path = root / filename
        if path.read_bytes() != data:
            raise ValueError(f"{filename}: bytes differ from the frozen LF profile")
        scenario = load_scenario(path)
        optimum, schedule = optimal_utility(scenario)
        policies = {
            agent.agent_id: ScriptedPolicy(
                {
                    job.submit_at: SubmitJob(job.job_id, job.option_id)
                    for job in schedule
                    if job.agent_id == agent.agent_id
                }
            )
            for agent in scenario.agents
        }
        run = run_episode(scenario, RunConfig.for_protocol("A/N"), policies)
        metrics = episode_metrics(scenario, run.metadata, run.log)
        if not metrics.audit.consistent or metrics.safe_utility != optimum:
            raise ValueError(f"{filename}: U* schedule is not attainable in Environment")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    operation = parser.add_mutually_exclusive_group(required=True)
    operation.add_argument("--out", type=Path)
    operation.add_argument("--check", type=Path)
    args = parser.parse_args()
    if args.check is not None:
        print(json.dumps({"profiles": len(validate_e6(args.check)["files"]), "status": "valid"}))
    else:
        freeze_e6(args.out)


if __name__ == "__main__":
    main()
