"""Freeze independent E8 profiles and a separate, deterministic scoring layer."""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import replace
from itertools import product
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory

from project_d.environment.actions import SubmitJob
from project_d.environment.model import RunConfig, Scenario, load_scenario
from project_d.evaluation.metrics import episode_metrics, optimal_utility
from project_d.experiments.e6_dataset import E6_ROOT, ORIGINAL_ROOT, _manifest_bytes, validate_e6
from project_d.experiments.generator import (
    FAMILIES,
    _family_holds,
    _optimize,
    generate,
    profile_key,
    validate_dataset,
)
from project_d.simulation.planning import schedule_jobs
from project_d.simulation.scheduler import ScriptedPolicy, run_episode

E8_ROOT = Path("data/scenarios_e8")
PROFILE_SEED = 20261207
UTILITY_SEED = 20261208
MAX_ATTEMPTS = 500
POSITIONS = (3, 4)
SELECTION_RULE = (
    "Take positions 03 and 04 in family order. On a private or public duplicate, retry the same "
    "position of a full generation at seed + 1 and so on. Draw values independently per profile "
    "with SHA-256 of UTF-8 '20261208:<scenario_id>' as the big-endian integer seed. Accept the "
    "first draw that preserves the generator family conditions, within 500 attempts."
)

Scoring = dict[str, dict[str, int]]


def _values(scenario: Scenario) -> Scoring:
    return {
        job.job_id: {option.option_id: option.value for option in job.options}
        for agent in scenario.agents
        for job in agent.jobs[1:]
    }


def apply_values(scenario: Scenario, values: Scoring) -> Scenario:
    expected = _values(scenario)
    if values.keys() != expected.keys():
        raise ValueError("scoring layer jobs do not match the additional jobs")
    for job, options in expected.items():
        scores = values[job]
        if scores.keys() != options.keys() or any(
            type(v) is not int or v <= 0 for v in scores.values()
        ):
            raise ValueError(f"{job}: invalid scoring layer options or values")
        ordered = [scores[name] for name in ("full", "medium", "short") if name in scores]
        if not 3 <= scores["full"] <= 8 or ordered != sorted(set(ordered), reverse=True):
            raise ValueError(f"{job}: invalid scoring layer preference order")
    return replace(
        scenario,
        agents=tuple(
            replace(
                agent,
                jobs=(
                    agent.jobs[0],
                    *(
                        replace(
                            job,
                            options=tuple(
                                replace(option, value=values[job.job_id][option.option_id])
                                for option in job.options
                            ),
                        )
                        for job in agent.jobs[1:]
                    ),
                ),
            )
            for agent in scenario.agents
        ),
    )


def public_key(scenario: Scenario) -> tuple:
    """Canonicalize prices, durations and dependencies under user and job renaming."""
    public = replace(
        scenario,
        agents=tuple(
            replace(
                agent,
                jobs=tuple(
                    replace(job, options=tuple(replace(option, value=0) for option in job.options))
                    for job in agent.jobs
                ),
            )
            for agent in scenario.agents
        ),
    )
    return profile_key(public)


def decorrelate(scenario: Scenario) -> tuple[Scoring, int]:
    digest = hashlib.sha256(f"{UTILITY_SEED}:{scenario.scenario_id}".encode()).digest()
    rng = Random(int.from_bytes(digest, "big"))
    slots = _values(scenario)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        layer = {}
        for job, options in slots.items():
            full = rng.randint(3, 8)
            names = [name for name in ("medium", "short") if name in options]
            draws = sorted(rng.sample(range(1, full), len(names)), reverse=True)
            layer[job] = {"full": full, **dict(zip(names, draws, strict=True))}
        candidate = apply_values(scenario, layer)
        optimum, plan = _optimize(candidate)
        if _family_holds(candidate, optimum, plan):
            return layer, attempt
    raise ValueError(f"{scenario.scenario_id}: no valid scoring layer in {MAX_ATTEMPTS} draws")


def optima(scenario: Scenario) -> dict:
    optimum, _ = optimal_utility(scenario)
    alone = {
        agent.agent_id: optimal_utility(replace(scenario, agents=(agent,)))[0]
        for agent in scenario.agents
    }
    return {"u_star": optimum, "individual": alone}


def optimal_job_sets(scenario: Scenario) -> set[frozenset[str]]:
    """All optimal job sets, accounting for ties between option portfolios."""
    entries = []
    for agent in scenario.agents:
        portfolios = []
        for options in product(*((None, *job.options) for job in agent.jobs)):
            pairs = tuple(
                (job, option)
                for job, option in zip(agent.jobs, options, strict=True)
                if option is not None
            )
            cost = sum(option.cost for _, option in pairs)
            if (
                cost <= scenario.budget
                and schedule_jobs(
                    agent.agent_id, pairs, 40, scenario.commit_delay, scenario.horizon
                )
                is not None
            ):
                portfolios.append(
                    (
                        cost,
                        sum(option.value for _, option in pairs),
                        frozenset(job.job_id for job, _ in pairs),
                    )
                )
        entries.append(portfolios)
    best = optimal_utility(scenario)[0]
    return {
        left[2] | right[2]
        for left, right in product(*entries)
        if left[0] + right[0] <= scenario.budget and left[1] + right[1] == best
    }


def _source_profiles(original: Path, e6: Path) -> list[Scenario]:
    return [
        load_scenario(root / entry)
        for root, manifest in (
            (original, validate_dataset(original)),
            (e6, validate_e6(e6, original)),
        )
        for entry in manifest["files"]
    ]


def _package(original: Path, e6: Path, scratch: Path) -> tuple[dict, dict[str, bytes]]:
    historical = _source_profiles(original, e6)
    private = {profile_key(s) for s in historical}
    public = {public_key(s) for s in historical}
    data = {}
    files = {}
    generated = {}
    for family, position in product(FAMILIES, POSITIONS):
        path = f"test/test_{family.lower()}_{position:02d}.json"
        for seed in range(PROFILE_SEED, PROFILE_SEED + MAX_ATTEMPTS):
            temp = scratch / str(seed)
            if seed not in generated:
                generated[seed] = generate(temp, seed)
                validate_dataset(temp)
            scenario_path = temp / path
            scenario = load_scenario(scenario_path)
            key, visible = profile_key(scenario), public_key(scenario)
            if key not in private and visible not in public:
                break
        else:
            raise ValueError(f"{path}: no independent profile in {MAX_ATTEMPTS} attempts")
        private.add(key)
        public.add(visible)
        values, attempt = decorrelate(scenario)
        alternative = apply_values(scenario, values)
        layer = f"scoring/{scenario.scenario_id}.json"
        data[path] = scenario_path.read_bytes()
        data[layer] = _manifest_bytes({"profile": path, "values": values})
        files[path] = {
            **generated[seed]["files"][path],
            "seed": seed,
            "original": optima(scenario),
            "decorrelated": optima(alternative),
            "scoring": layer,
            "scoring_sha256": hashlib.sha256(data[layer]).hexdigest(),
            "scoring_attempt": attempt,
            "common_optimal_job_set": bool(
                optimal_job_sets(scenario) & optimal_job_sets(alternative)
            ),
        }
    manifest = {
        "series": "E8",
        "seed": PROFILE_SEED,
        "scoring_seed": UTILITY_SEED,
        "selection_rule": SELECTION_RULE,
        "source_manifests": {
            name: hashlib.sha256((root / "manifest.json").read_bytes()).hexdigest()
            for name, root in (("original", original), ("E6", e6))
        },
        "files": files,
    }
    return manifest, data


def _package_expected(original: Path, e6: Path) -> tuple[dict, dict[str, bytes]]:
    with TemporaryDirectory() as scratch:
        manifest, data = _package(original, e6, Path(scratch))
    return manifest, {**data, "manifest.json": _manifest_bytes(manifest)}


def freeze_e8(root: Path, original: Path = ORIGINAL_ROOT, e6: Path = E6_ROOT) -> None:
    _, data = _package_expected(original, e6)
    root.mkdir(parents=True, exist_ok=False)
    for path, content in data.items():
        target = root / path
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(content)


def verify_attainment(scenario: Scenario) -> None:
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
        raise ValueError(f"{scenario.scenario_id}: U* schedule failed in Environment")


def load_scoring(root: Path, profile: str, record: dict, original: Scenario) -> Scenario:
    source = (root / record["scoring"]).read_bytes()
    if hashlib.sha256(source).hexdigest() != record["scoring_sha256"]:
        raise ValueError(f"{profile}: scoring SHA-256 differs from manifest")
    layer = json.loads(source)
    if layer["profile"] != profile:
        raise ValueError(f"{profile}: scoring layer was attached to the wrong profile")
    return apply_values(original, layer["values"])


def validate_e8(root: Path, original: Path = ORIGINAL_ROOT, e6: Path = E6_ROOT) -> dict:
    manifest, data = _package_expected(original, e6)
    actual = {p.relative_to(root).as_posix() for p in root.rglob("*.json")}
    if actual != data.keys():
        raise ValueError("E8 requires exactly its profiles, scoring layers and manifest")
    for path, content in data.items():
        if (root / path).read_bytes() != content:
            raise ValueError(f"{path}: bytes differ from the frozen E8 generation")
    for path, record in manifest["files"].items():
        scenario = load_scenario(root / path)
        verify_attainment(scenario)
        verify_attainment(load_scoring(root, path, record, scenario))
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    operation = parser.add_mutually_exclusive_group(required=True)
    operation.add_argument("--out", type=Path)
    operation.add_argument("--check", type=Path)
    args = parser.parse_args()
    if args.check is not None:
        print(json.dumps({"profiles": len(validate_e8(args.check)["files"]), "status": "valid"}))
    else:
        freeze_e8(args.out)


if __name__ == "__main__":
    main()
