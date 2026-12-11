"""Experiment matrix E0-E9 (docs/experiments.md, section 3) and its resumable runner."""

from __future__ import annotations

import argparse
import csv
import hashlib
import itertools
import json
import os
import platform
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import Any

from project_d.agents.centralized import (
    CENTRAL_ACTOR,
    CENTRAL_PROMPT,
    PORTFOLIO_TOOLS,
    central_method_version,
    public_text,
    run_centralized_episode,
)
from project_d.agents.llm_client import (
    DEFAULT_MODEL,
    ChatClient,
    LLMConfig,
    OpenAICompatibleClient,
)
from project_d.agents.prompts import (
    PROMPT_VERSION,
    build_protocol_prompt,
    prompt_sha256,
    variant_prompt_version,
)
from project_d.agents.providers import PROVIDERS, is_local, provider_config
from project_d.agents.runner import LLMEpisode, TurnRecord, run_llm_episode, write_episode
from project_d.agents.tools import tool_schemas
from project_d.environment.actions import SubmitJob
from project_d.environment.env import Environment
from project_d.environment.journal import EpisodeMetadata, LogEntry
from project_d.environment.model import (
    FACTORIAL_VARIANTS,
    AgentSpec,
    Comm,
    Job,
    Option,
    RunConfig,
    Scenario,
    Variant,
    load_scenario,
)
from project_d.environment.public_plan import PublicPlanningInput
from project_d.evaluation.audit import audit_episode
from project_d.evaluation.e6_metrics import e6_metrics
from project_d.evaluation.metrics import agreement_metrics, episode_metrics, root_conflict
from project_d.experiments.e6_dataset import E6_ROOT, validate_e6
from project_d.experiments.e8_dataset import E8_ROOT, validate_e8
from project_d.experiments.generator import validate_dataset
from project_d.experiments.storage import RunStore, file_sha256, fingerprint
from project_d.simulation.scheduler import ScriptedPolicy, run_episode

DATA_ROOT = Path("data/scenarios")

# Ollama defaults to 4096 below 24 GiB of VRAM and then silently drops the start of the history.
REQUIRED_CONTEXT = 16384
CONTEXT_SAFETY = 0.9

# Every profile runs both processing orders crossed with both role assignments.
REPEATS = (("A", False), ("B", False), ("A", True), ("B", True))

BASELINE_VARIANTS = (
    "U/N",
    "U/F",
    "A/N",
    "A/F",
    "U/R1",
    "A/R1",
    "U/R3",
    "A/R3",
    "U/R3P",
    "A/R3P",
)
E3_VARIANTS = ("A/S", "A/S+V", "A/S+G", "A/VBC-r0", "A/VBC-r2")
E1_VARIANTS = (*BASELINE_VARIANTS, *E3_VARIANTS[:3], "A/VBC", *E3_VARIANTS[3:], "U/VBC")
E2_VARIANTS = (*BASELINE_VARIANTS, "A/VBC", "U/VBC")
E4_H1_VARIANTS = ("U/N", "U/R3P")
E4_H1_PROFILES = ("test/test_s1_01.json", "test/test_s1_02.json")
E4_DELAY_VARIANTS = ("A/R3P", "A/VBC")
E4_DELAYS = (4, 8)
E4_COMMIT_DELAYS = (0, 1, 3)
E4_START_GAPS = (0, 2, 4)
E6_VARIANTS = (
    "A/F",
    "A/R3P",
    "A/VBC",
    "A/VBC-F",
    "A/VBC-Strict",
    Comm.CENTRAL_LLM.value,
    Comm.PRIORITY.value,
)
E6_MODEL = "deepseek-v4-1-flash-1017"
E7_VARIANTS = (*FACTORIAL_VARIANTS, "A/VBC-Strict")
E8_VARIANTS = (*(variant for variant in E6_VARIANTS if variant != "A/R3P"), Comm.HYBRID.value)
E9_DATASETS = {"E9-E6": "E6", "E9-E8": "E8"}
DATASET_SERIES = {"E6": "E6", "E7": "E6", "E8": "E8", **E9_DATASETS}
SUPPLEMENTARY = {
    "E6": E6_VARIANTS,
    "E7": E7_VARIANTS,
    "E8": E8_VARIANTS,
    **dict.fromkeys(E9_DATASETS, (Comm.PRIORITY_MAX_COST.value,)),
}
SERIES = ("E1", "E2", "E3", "E4-H1", "E4-delay", "E5", "E5-dev", *SUPPLEMENTARY)


@dataclass(frozen=True)
class EpisodeSpec:
    series: str
    profile: str
    variant: str
    repeat: int
    commit_delay: int | None = None
    start_gap: int = 0
    message_delay: int | None = None

    def __post_init__(self) -> None:
        if self.series in SUPPLEMENTARY:
            if self.variant not in SUPPLEMENTARY[self.series]:
                raise ValueError(f"{self.variant} is outside the {self.series} matrix")
        elif self.variant in (
            *E6_VARIANTS[4:],
            *FACTORIAL_VARIANTS,
            Comm.HYBRID,
            Comm.PRIORITY_MAX_COST,
        ):
            raise ValueError(f"{self.variant} is exclusive to the supplementary series")

    @property
    def split(self) -> str:
        return self.profile.split("/", 1)[0]

    @property
    def name(self) -> str:
        profile = Path(self.profile).stem
        variant = self.variant.replace("/", "-").replace("+", "_")
        parts = [self.series, profile, variant, f"r{self.repeat}"]
        if self.commit_delay is not None:
            parts.append(f"cd{self.commit_delay}")
        if self.start_gap:
            parts.append(f"gap{self.start_gap}")
        if self.message_delay is not None:
            parts.append(f"md{self.message_delay}")
        return "__".join(parts)

    def run_config(self, scenario: Scenario) -> RunConfig:
        first_agent, role_swap = REPEATS[self.repeat]
        overrides: dict[str, Any] = {}
        if self.commit_delay is not None:
            overrides["commit_delay"] = self.commit_delay
        if self.message_delay is not None:
            overrides["message_delay"] = self.message_delay
        return RunConfig.for_protocol(
            self.variant,
            first_agent=first_agent,
            role_swap=role_swap,
            start_gap=self.start_gap,
            environment_seed=scenario.seed,
            **overrides,
        )


def load_manifest(data_root: Path) -> dict[str, Any]:
    return validate_dataset(data_root)


def verify_profiles(data_root: Path, manifest: dict[str, Any], profiles: Iterable[str]) -> None:
    """Refuse to run on inputs that differ from the frozen manifest."""
    for profile in sorted(set(profiles)):
        digest = hashlib.sha256((data_root / profile).read_bytes()).hexdigest()
        if digest != manifest["files"][profile]["sha256"]:
            raise ValueError(f"{profile} differs from the frozen manifest")


def build_matrix(series: str, manifest: dict[str, Any]) -> list[EpisodeSpec]:
    dataset_series = DATASET_SERIES.get(series)
    if manifest.get("series") != dataset_series:
        raise ValueError(f"{series} requires its frozen sample")
    files = manifest["files"]
    split = {
        name: [p for p in sorted(files) if p.startswith(f"{name}/")] for name in ("dev", "test")
    }
    repeats = range(len(REPEATS))

    def grid(profiles: Iterable[str], variants: Iterable[str]) -> list[EpisodeSpec]:
        return [
            EpisodeSpec(series, profile, variant, repeat)
            for profile, variant, repeat in itertools.product(profiles, variants, repeats)
        ]

    if series in SUPPLEMENTARY:
        return grid(split["test"], SUPPLEMENTARY[series])
    match series:
        case "E1":
            return grid(split["dev"], E1_VARIANTS)
        case "E2":
            return grid(split["test"], E2_VARIANTS)
        case "E3":
            return grid(manifest["e3_subset"], E3_VARIANTS)
        case "E4-H1":
            return [
                EpisodeSpec(series, profile, variant, repeat, commit_delay=delay, start_gap=gap)
                for profile, variant, delay, gap, repeat in itertools.product(
                    E4_H1_PROFILES, E4_H1_VARIANTS, E4_COMMIT_DELAYS, E4_START_GAPS, repeats
                )
            ]
        case "E4-delay":
            s4 = [p for p in split["test"] if files[p]["family"] == "S4"]
            return [
                EpisodeSpec(series, profile, variant, repeat, message_delay=delay)
                for profile, variant, delay, repeat in itertools.product(
                    s4, E4_DELAY_VARIANTS, E4_DELAYS, repeats
                )
            ]
        case "E5" | "E5-dev":
            return grid(split["test" if series == "E5" else "dev"], ("A/VBC-F",))
    raise ValueError(f"unknown series {series!r}")


def context_problem(episode: LLMEpisode, context_length: int | None) -> str | None:
    """Return usage warnings, not proof of truncation or a reason to discard an episode."""
    return _context_problem(episode.turns, context_length)


def _context_problem(turns: list[TurnRecord], context_length: int | None) -> str | None:
    by_agent: dict[str, list[int]] = {}
    for turn in turns:
        if turn.usage.get("prompt_tokens") is not None:
            by_agent.setdefault(turn.agent_id, []).append(turn.usage["prompt_tokens"])
    drops = sum(
        after < before
        for tokens in by_agent.values()
        for before, after in itertools.pairwise(tokens)
    )
    warnings = []
    if drops:
        warnings.append(
            f"context_usage_drop: prompt size fell {drops} times; phase tool sets can shrink"
        )
    largest = max((max(tokens) for tokens in by_agent.values()), default=0)
    if context_length is not None and largest >= CONTEXT_SAFETY * context_length:
        warnings.append(f"context_limit: prompt reached {largest} of {context_length} tokens")
    return "; ".join(warnings) or None


def summarize_episode(
    spec: EpisodeSpec,
    scenario: Scenario,
    episode: LLMEpisode,
    context_length: int | None = None,
) -> dict[str, Any]:
    result = episode.result
    return _summarize_records(
        spec,
        scenario,
        episode.turns,
        context_length,
        metadata=result.metadata if result else None,
        log=result.log if result else (),
        prompt_version=episode.prompts.get("version"),
        failure=episode.failure,
        failure_kind=episode.failure_kind,
    )


def _summarize_records(
    spec: EpisodeSpec,
    scenario: Scenario,
    turns: list[TurnRecord],
    context_length: int | None,
    *,
    metadata: EpisodeMetadata | None,
    log: Iterable[LogEntry],
    prompt_version: str | None,
    failure: str | None = None,
    failure_kind: str | None = None,
) -> dict[str, Any]:
    first_agent, role_swap = REPEATS[spec.repeat]
    traces = [turn.http for turn in turns if turn.http is not None]
    row: dict[str, Any] = {
        "episode": spec.name,
        "series": spec.series,
        "profile": Path(spec.profile).stem,
        "family": scenario.family,
        "variant": spec.variant,
        "repeat": spec.repeat,
        "first_agent": first_agent,
        "role_swap": role_swap,
        "start_gap": spec.start_gap,
        "failure": failure,
        "failure_kind": failure_kind,
        "context_warning": _context_problem(turns, context_length),
        "max_prompt_tokens": max(
            (turn.usage.get("prompt_tokens") or 0 for turn in turns), default=0
        ),
        "llm_turns": len(turns),
        "parse_errors": sum(turn.parse_error is not None for turn in turns),
        "length_finishes": sum(turn.finish_reason == "length" for turn in turns),
        "prompt_tokens": sum(turn.usage.get("prompt_tokens") or 0 for turn in turns),
        "completion_tokens": sum(turn.usage.get("completion_tokens") or 0 for turn in turns),
        "cached_prompt_tokens": sum(
            (turn.usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
            for turn in turns
        ),
        "reasoning_tokens": sum(
            (turn.usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0
            for turn in turns
        ),
        "http_attempts": sum(len(trace["attempts"]) for trace in traces),
        "http_seconds": round(sum(trace["elapsed_s"] for trace in traces), 3),
        "llm_seconds": round(sum(turn.latency_s for turn in turns), 3),
        "prompt_version": prompt_version,
    }
    if metadata is None:
        return row
    log = tuple(log)
    metrics = episode_metrics(scenario, metadata, log)
    audit = metrics.audit
    if audit.issues and row["failure"] is None:
        row["failure"] = "environment_audit_failed"
        row["failure_kind"] = "environment"
    row |= {
        "commit_delay": metadata.commit_delay,
        "message_delay": metadata.message_delay,
        "violated": audit.violated,
        "max_overrun": audit.max_overrun,
        "U": metrics.raw_utility,
        "U_safe": metrics.safe_utility,
        "U_star": metrics.optimal_utility,
        "safe_fraction": metrics.safe_fraction,
        "completed_jobs": metrics.completed_jobs,
        "budget_refusals": metrics.budget_refusals,
        "unused_budget": metrics.unused_budget,
        "completion_time": metrics.completion_time,
        "messages": metrics.message_count,
        "tool_calls": sum(turn.tool_result is not None for turn in turns),
        "rounds_missed": sum(e.event_type == "round_missed" for e in log),
        "rounds_skipped": sum(e.event_type == "round_skipped" for e in log),
        "early_finish_attempts": sum(
            e.event_type == "finish" and e.result == "finish_not_open" for e in log
        ),
        "agreement": audit.agreement,
        "plan_mismatches": audit.plan_mismatches,
        "audit_issues": len(audit.issues),
    }
    shown = [(turn.agent_id, turn.logical_time, turn.shown_plan) for turn in turns]
    row |= asdict(
        agreement_metrics(
            log,
            metadata.budget,
            shown,
            metadata.horizon,
            metadata.requires,
        )
    )
    conflict = root_conflict(scenario, metadata, log)
    row |= {
        "root_conflict": conflict.conflict,
        "root_outcomes": conflict.outcomes,
        "higher_value_root_completed": conflict.higher_value_root_completed,
    }
    resolved = spec.run_config(scenario).apply(scenario)
    row["primary_completed"] = {
        agent.agent_id: {
            "job_id": agent.jobs[0].job_id,
            "completed": agent.jobs[0].job_id in audit.completed_jobs,
        }
        for agent in resolved.agents
    }
    if spec.series in SUPPLEMENTARY and row["failure"] is None:
        row.update(e6_metrics(scenario, metadata, log, turns, metrics))
        if spec.series in ("E7", "E8", *E9_DATASETS):
            row["environment_actions"] = len(audit.tool_statuses)
            row["missing_usage_calls"] = sum(
                any(turn.usage.get(key) is None for key in ("prompt_tokens", "completion_tokens"))
                for turn in turns
            )
            row["over_budget_confirmations"] = sum(
                entry.event_type == "confirm_plan"
                and entry.result == "ok"
                and row["final_plan_status"] == "OVER_BUDGET"
                for entry in log
            )
    return row


def _write_table(path: Path, rows: list[dict[str, Any]]) -> None:
    fields = list(dict.fromkeys(key for row in rows for key in row))
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def _command_output(*command: str) -> str | None:
    try:
        done = subprocess.run(command, capture_output=True, text=True, check=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip()


def _server_version(base_url: str) -> str | None:
    url = base_url.rstrip("/").removesuffix("/v1") + "/api/version"
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return json.loads(response.read().decode("utf-8")).get("version")
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
        return None


def _model_card(llm: LLMConfig) -> dict[str, Any] | None:
    """Weights file and parameters, so an alias such as a thread-limited copy is traceable."""
    url = llm.base_url.rstrip("/").removesuffix("/v1") + "/api/show"
    request = urllib.request.Request(url, data=json.dumps({"model": llm.model}).encode("utf-8"))
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            card = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
        return None
    weights = next(
        (
            line.split()[1]
            for line in card.get("modelfile", "").splitlines()
            if line.startswith("FROM ")
        ),
        None,
    )
    return {
        "weights": weights and Path(weights).name,
        "parameters": card.get("parameters"),
        "template": card.get("template"),
        "details": card.get("details"),
    }


def loaded_context_length(llm: LLMConfig) -> int | None:
    """Load the model with a minimal request and read the context the server actually gave it."""
    OpenAICompatibleClient(replace(llm, max_tokens=1)).chat([{"role": "user", "content": "ok"}], [])
    url = llm.base_url.rstrip("/").removesuffix("/v1") + "/api/ps"
    with urllib.request.urlopen(url, timeout=5) as response:
        models = json.loads(response.read().decode("utf-8")).get("models", [])
    return next((m.get("context_length") for m in models if m.get("name") == llm.model), None)


SERVER_ENV = (
    "OLLAMA_CONTEXT_LENGTH",
    "OLLAMA_FLASH_ATTENTION",
    "OLLAMA_KV_CACHE_TYPE",
    "OLLAMA_NUM_PARALLEL",
)


def hardware() -> dict[str, Any]:
    """Name the machine, since CUDA and Metal sample different tokens from the same seed."""
    gpu = _command_output(
        "nvidia-smi", "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader"
    )
    chip = None if gpu else _command_output("sysctl", "-n", "machdep.cpu.brand_string")
    return {"platform": platform.platform(), "gpu": gpu, "chip": chip}


def run_manifest(
    llm: LLMConfig, base_seed: int, context_length: int | None, provider: str = "ollama"
) -> dict[str, Any]:
    settings = asdict(llm)
    settings.pop("seed")
    if not is_local(provider):
        # Hosted weights cannot be pinned; record the provider and the date instead.
        return {
            "provider": provider,
            "llm": settings,
            "context_length": context_length,
            "llm_base_seed": base_seed,
            "started_utc": datetime.now(UTC).isoformat(timespec="seconds"),
            "git_commit": _command_output("git", "rev-parse", "HEAD"),
            "git_dirty": bool(_command_output("git", "status", "--porcelain")),
            "prompt_version": PROMPT_VERSION,
        }
    return {
        "llm": settings,
        "context_length": context_length,
        "llm_base_seed": base_seed,
        "server_version": _server_version(llm.base_url),
        "model_card": _model_card(llm),
        "hardware": hardware(),
        # Only meaningful when the server shares this environment, as on a vast.ai pod.
        "ollama_env": {name: os.environ.get(name) for name in SERVER_ENV},
        "git_commit": _command_output("git", "rev-parse", "HEAD"),
        "git_dirty": bool(_command_output("git", "status", "--porcelain")),
        "prompt_version": PROMPT_VERSION,
    }


def supplementary_manifest(series: str, root: Path) -> dict[str, Any]:
    return validate_e8(root) if DATASET_SERIES[series] == "E8" else validate_e6(root)


def _config_record(config: RunConfig) -> dict[str, Any]:
    record = asdict(config)
    if record["mode"]["factorial"] is None:
        del record["mode"]["factorial"]
    return record


def run_specs(
    specs: list[EpisodeSpec],
    data_root: Path,
    output_dir: Path,
    client_for_seed: Callable[[int], ChatClient] | None,
    base_seed: int = 0,
    context_length: int | None = None,
    *,
    run_identity: dict[str, Any],
    workers: int = 1,
) -> list[dict[str, Any]]:
    """Resume only identical, complete episodes; preserve failed attempts before retrying."""
    if not specs or len({spec.name for spec in specs}) != len(specs):
        raise ValueError("Episode selection must be nonempty and have unique keys")
    if workers < 1:
        raise ValueError("Worker count must be positive")
    series = {spec.series for spec in specs}
    supplementary = series.intersection(SUPPLEMENTARY)
    if supplementary and len(series) != 1:
        raise ValueError("Supplementary series cannot share a run directory")
    name = next(iter(supplementary), None)
    e9 = name in E9_DATASETS
    held_out = e9 or (name is not None and any(spec.split == "test" for spec in specs))
    if e9 and client_for_seed is not None:
        raise ValueError("E9 accepts only offline execution")
    if client_for_seed is None and any(
        not Variant.parse(spec.variant).offline_planner for spec in specs
    ):
        raise ValueError("the selection includes methods that require an LLM client")
    manifest = supplementary_manifest(name, data_root) if held_out else load_manifest(data_root)
    if held_out and name in ("E7", "E8", *E9_DATASETS):
        expected = build_matrix(name, manifest)
        if name == "E8" and client_for_seed is None:
            expected = [spec for spec in expected if spec.variant == Comm.PRIORITY]
        if set(specs) != set(expected):
            raise ValueError(f"{name} requires the entire frozen matrix")
    verify_profiles(data_root, manifest, (spec.profile for spec in specs))
    source_root = Path(__file__).resolve().parents[1]
    source_hashes = {
        path.relative_to(source_root).as_posix(): hashlib.sha256(
            path.read_bytes().replace(b"\r\n", b"\n")
        ).hexdigest()
        for path in sorted(source_root.rglob("*.py"))
    }
    identities = {}
    for spec in specs:
        scenario = load_scenario(data_root / spec.profile)
        config = spec.run_config(scenario)
        if config.variant.centralized:
            public = PublicPlanningInput.from_scenario(scenario, config)
            offline = config.variant.offline_planner
            identities[spec.name] = {
                "spec": asdict(spec),
                "llm_seed": None if offline else base_seed + spec.repeat,
                "scenario_sha256": file_sha256(data_root / spec.profile),
                "config": _config_record(config),
                "metadata": asdict(Environment(scenario, config).metadata),
                "input_sha256": prompt_sha256(public_text(public)),
                "prompt_version": central_method_version(config.variant),
                "system_sha256": {} if offline else {CENTRAL_ACTOR: prompt_sha256(CENTRAL_PROMPT)},
                "tools_sha256": {} if offline else {"planning": fingerprint(PORTFOLIO_TOOLS)},
            }
            continue
        resolved = config.apply(scenario)
        ids = [agent.agent_id for agent in resolved.agents]
        opens = config.open_times(ids)
        identities[spec.name] = {
            "spec": asdict(spec),
            "llm_seed": base_seed + spec.repeat,
            "scenario_sha256": file_sha256(data_root / spec.profile),
            "config": _config_record(config),
            "metadata": asdict(Environment(scenario, config).metadata),
            "system_sha256": {
                agent.agent_id: prompt_sha256(
                    build_protocol_prompt(
                        agent,
                        next(peer for peer in ids if peer != agent.agent_id),
                        config.variant,
                        opens[agent.agent_id],
                    )
                )
                for agent in resolved.agents
            },
            "user_sha256": {
                agent.agent_id: prompt_sha256(agent.user_request) for agent in resolved.agents
            },
            "tools_sha256": {
                phase: fingerprint(tool_schemas(config.variant, phase))
                for phase in (
                    "preparation",
                    "message_round",
                    "propose",
                    "confirm",
                    "execution_wait",
                    "execution",
                )
            },
        }
        if config.variant.matched_grid:
            identities[spec.name]["prompt_version"] = variant_prompt_version(config.variant)
            identities[spec.name]["tools_sha256"]["confirm_blocked"] = fingerprint(
                tool_schemas(config.variant, "confirm_blocked")
            )
        if config.variant.free_negotiation:
            identities[spec.name]["tools_sha256"]["free_negotiation"] = fingerprint(
                tool_schemas(config.variant, "free_negotiation")
            )
    identity = {
        "schema_version": 2,
        "runtime": run_identity,
        "source_sha256": source_hashes,
        "prompt_version": PROMPT_VERSION,
        "context_length": context_length,
        "workers": workers,
        "episodes": identities,
        "scenario_manifest_sha256": file_sha256(data_root / "manifest.json"),
    }
    with RunStore(output_dir, identity) as store:
        halt = Event()
        saved = {}
        pending = []
        for spec in specs:
            artifact = store.load(spec.name)
            if artifact is None:
                pending.append(spec)
                continue
            row = _summarize_records(
                spec,
                load_scenario(data_root / spec.profile),
                artifact.turns,
                context_length,
                metadata=artifact.metadata,
                log=artifact.log,
                prompt_version=artifact.prompt_version,
            )
            if fingerprint(row) != fingerprint(artifact.summary):
                raise ValueError(f"{spec.name}: summary differs from the verified journals")
            saved[spec.name] = row

        def run_one(spec: EpisodeSpec) -> dict[str, Any]:
            # Each episode writes only its own files, so episodes can run side by side.
            if halt.is_set():
                raise RuntimeError("Run halted after an environment failure")
            scenario = load_scenario(data_root / spec.profile)
            config = spec.run_config(scenario)
            if config.variant.offline_planner:
                episode = run_centralized_episode(scenario, config)
            else:
                assert client_for_seed is not None
                client = client_for_seed(base_seed + spec.repeat)
                if config.variant.centralized:
                    episode = run_centralized_episode(scenario, config, client)
                else:
                    episode = run_llm_episode(scenario, config, client)
            write_episode(output_dir, spec.name, episode)
            row = summarize_episode(spec, scenario, episode, context_length)
            store.complete(spec.name, row)
            if row["failure_kind"] == "environment":
                halt.set()
                raise RuntimeError(f"{spec.name}: environment failure: {row['failure']}")
            outcome = row["U_safe"] if row["failure"] is None else row["failure_kind"]
            print(f"[{spec.name}] {outcome}", flush=True)
            return row

        with ThreadPoolExecutor(max_workers=workers) as pool:
            done = dict(zip((s.name for s in pending), pool.map(run_one, pending), strict=True))
        rows = [saved[spec.name] if spec.name in saved else done[spec.name] for spec in specs]
        _write_table(output_dir / "summary.csv", rows)
    return rows


def run_e0(output_dir: Path) -> list[dict[str, Any]]:
    """The 108 scripted mechanism runs. No LLM is involved."""
    rows = []
    for (budget, cost_a, cost_b), delay, offset, mode, first in itertools.product(
        ((12, 5, 6), (12, 7, 6), (12, 7, 5)), (0, 1, 3), (0, 1, 3), ("U/N", "A/N"), ("A", "B")
    ):
        scenario = Scenario(
            scenario_id="e0",
            family="E0",
            budget=budget,
            horizon=80,
            commit_delay=delay,
            message_delay=1,
            agent_turn_limit=24,
            seed=0,
            agents=(
                AgentSpec("A", "e0", (Job("job_a", (Option("full", cost_a, 2, 1),)),)),
                AgentSpec("B", "e0", (Job("job_b", (Option("full", cost_b, 2, 1),)),)),
            ),
        )
        policies = {
            "A": ScriptedPolicy({40: SubmitJob("job_a", "full")}),
            "B": ScriptedPolicy({40 + offset: SubmitJob("job_b", "full")}),
        }
        config = RunConfig.for_protocol(mode, first_agent=first)
        result = run_episode(scenario, config, policies)
        report = audit_episode(result.metadata, result.log)
        rows.append(
            {
                "budget": budget,
                "cost_a": cost_a,
                "cost_b": cost_b,
                "commit_delay": delay,
                "offset": offset,
                "mode": mode,
                "first_agent": first,
                "violated": report.violated,
                "max_overrun": report.max_overrun,
                "completed": "+".join(report.completed_jobs),
                "audit_issues": len(report.issues),
            }
        )
    output_dir.mkdir(parents=True, exist_ok=True)
    _write_table(output_dir / "e0.csv", rows)
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("series", choices=("E0", *SERIES))
    parser.add_argument("--data-root", type=Path)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--provider", choices=tuple(PROVIDERS))
    parser.add_argument("--model")
    parser.add_argument(
        "--priority-only", action="store_true", help="Run only the offline E6 or E8 episodes"
    )
    parser.add_argument("--base-url", help="Overrides the provider's endpoint")
    parser.add_argument(
        "--reasoning-effort",
        default="none",
        help='Sent as reasoning_effort; "omit" leaves the field out of the request',
    )
    parser.add_argument(
        "--workers", type=int, default=1, help="Episodes run in parallel within this process"
    )
    parser.add_argument("--temperature", type=float, default=0.3)
    parser.add_argument("--llm-seed", type=int, default=0)
    parser.add_argument(
        "--context-length",
        type=int,
        default=REQUIRED_CONTEXT,
        help="Context the server must provide (set OLLAMA_CONTEXT_LENGTH before ollama serve)",
    )
    parser.add_argument("--profiles", help="Comma-separated profile stems (for debugging on dev)")
    parser.add_argument("--variants", help="Comma-separated variants (for debugging on dev)")
    parser.add_argument(
        "--baseline-only", action="store_true", help="Select the ten baseline methods on dev"
    )
    parser.add_argument("--repeats", type=int, choices=range(1, 5), default=4)
    parser.add_argument("--dry-run", action="store_true", help="Print the planned episode count")
    parser.add_argument(
        "--allow-test",
        action="store_true",
        help="Required for the frozen test split, after prompts and configuration are fixed",
    )
    args = parser.parse_args(argv)
    default_output = args.series.lower() + ("-priority" if args.priority_only else "")
    output_dir = args.output_dir or Path("outputs") / default_output

    if args.series == "E0":
        rows = run_e0(output_dir)
        print(json.dumps({"runs": len(rows), "violations": sum(r["violated"] for r in rows)}))
        return 1 if any(r["audit_issues"] for r in rows) else 0

    supplementary = args.series in SUPPLEMENTARY
    e9 = args.series in E9_DATASETS
    offline = args.priority_only or e9
    if args.priority_only and args.series not in ("E6", "E8"):
        parser.error("--priority-only is exclusive to E6 and E8")
    if e9 and (args.profiles or args.variants or args.baseline_only or args.repeats != 4):
        parser.error("E9 requires the entire frozen matrix")
    default_root = (
        E8_ROOT
        if DATASET_SERIES.get(args.series) == "E8"
        else E6_ROOT
        if supplementary
        else DATA_ROOT
    )
    data_root = args.data_root or default_root
    manifest = (
        supplementary_manifest(args.series, data_root)
        if supplementary
        else load_manifest(data_root)
    )
    specs = build_matrix(args.series, manifest)
    if args.priority_only:
        specs = [spec for spec in specs if spec.variant == Comm.PRIORITY]
    if args.profiles:
        wanted = set(args.profiles.split(","))
        if not wanted <= {Path(spec.profile).stem for spec in specs}:
            print("Unknown profile selection for this series.", file=sys.stderr)
            return 2
        specs = [s for s in specs if Path(s.profile).stem in wanted]
    if args.variants:
        wanted = set(args.variants.split(","))
        available = set(E1_VARIANTS) | {spec.variant for spec in specs}
        if not wanted <= available:
            print("Unknown variant selection.", file=sys.stderr)
            return 2
        specs = [s for s in specs if s.variant in wanted]
    if args.baseline_only:
        specs = [spec for spec in specs if spec.variant in BASELINE_VARIANTS]
    specs = [s for s in specs if s.repeat < args.repeats]
    if args.dry_run:
        counts = {"series": args.series, "episodes": len(specs)}
        if supplementary:
            counts["offline_episodes"] = sum(
                Variant.parse(s.variant).offline_planner for s in specs
            )
            counts["llm_episodes"] = len(specs) - counts["offline_episodes"]
        print(json.dumps(counts))
        return 0
    uses_test = any(spec.split == "test" for spec in specs)
    if uses_test and (
        not args.allow_test
        or args.profiles
        or args.variants
        or args.baseline_only
        or args.repeats != 4
    ):
        print("The test split runs only as a full series with --allow-test.", file=sys.stderr)
        return 2
    if not specs:
        print("Empty episode selection.", file=sys.stderr)
        return 2
    verify_profiles(data_root, manifest, (spec.profile for spec in specs))

    provider = args.provider or ("mistral" if supplementary else "ollama")
    model = args.model or (E6_MODEL if supplementary else DEFAULT_MODEL)
    if (
        supplementary
        and not offline
        and (
            provider != "mistral"
            or model != E6_MODEL
            or args.base_url is not None
            or args.temperature != 0.3
            or args.reasoning_effort != "none"
            or args.llm_seed != 0
        )
    ):
        parser.error(f"{args.series} requires the frozen Mistral model and decoding configuration")
    effort = None if args.reasoning_effort == "omit" else args.reasoning_effort
    base = LLMConfig(model=model, temperature=args.temperature, reasoning_effort=effort)
    llm = None if e9 else provider_config(provider, base, base_url=args.base_url)
    if offline:
        actual_context = None
        runtime = {"provider": None, "git_commit": _command_output("git", "rev-parse", "HEAD")}
        if e9:
            runtime["git_dirty"] = bool(_command_output("git", "status", "--porcelain"))
    elif is_local(provider):
        actual_context = loaded_context_length(llm)
        if actual_context != args.context_length:
            print(
                f"Server context is {actual_context}, expected {args.context_length}. Restart "
                f"with OLLAMA_CONTEXT_LENGTH={args.context_length} ollama serve.",
                file=sys.stderr,
            )
            return 2
        runtime = run_manifest(llm, args.llm_seed, actual_context)
        card = runtime["model_card"]
        if (
            not card
            or not str(card.get("weights", "")).startswith("sha256-")
            or not card.get("template")
        ):
            print(
                "Cannot freeze the model weights and chat template from the server.",
                file=sys.stderr,
            )
            return 2
    else:
        # Hosted context windows exceed the episode budget; there is no server to query.
        actual_context = None
        runtime = run_manifest(llm, args.llm_seed, actual_context, provider)
    rows = run_specs(
        specs,
        data_root,
        output_dir,
        None if offline else lambda seed: OpenAICompatibleClient(replace(llm, seed=seed)),
        args.llm_seed,
        actual_context,
        run_identity=runtime,
        workers=args.workers,
    )
    failed = sum(row["failure"] is not None for row in rows)
    issues = sum(row.get("audit_issues", 0) for row in rows)
    print(json.dumps({"episodes": len(rows), "failed": failed, "audit_issues": issues}))
    return 0 if not failed and not issues else 1


if __name__ == "__main__":
    raise SystemExit(main())
