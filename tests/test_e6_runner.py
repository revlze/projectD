"""E6 matrix, HTTP recording, resume, artifact integrity and analysis integration."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from io import BytesIO
from pathlib import Path
from typing import ClassVar
from xml.etree import ElementTree

import pytest

from project_d.agents.llm_client import LLMConfig, OpenAICompatibleClient
from project_d.agents.providers import provider_config
from project_d.environment.model import Comm
from project_d.evaluation import e6_analysis
from project_d.evaluation.e6_metrics import estimate_api_cost
from project_d.experiments.e6_dataset import E6_ROOT, validate_e6
from project_d.experiments.matrix import (
    DATA_ROOT,
    E6_VARIANTS,
    EpisodeSpec,
    build_matrix,
    load_manifest,
    main,
    run_specs,
)
from project_d.experiments.replay_check import main as replay
from project_d.experiments.storage import RunStore
from test_baseline_contract import RecordingClient, response
from test_resume import _update_receipt


def test_frozen_e6_independence_and_counts(capsys) -> None:
    manifest = validate_e6(E6_ROOT)
    specs = build_matrix("E6", manifest)
    assert len(specs) == 280 and len({spec.profile for spec in specs}) == 10
    assert sum(spec.variant == Comm.PRIORITY for spec in specs) == 40
    assert {spec.repeat for spec in specs} == set(range(4))
    assert {item["seed"] for item in manifest["files"].values()} == {20261130}
    original = load_manifest(DATA_ROOT)
    for series in ("E2", "E3", "E5"):
        with pytest.raises(ValueError, match="frozen sample"):
            build_matrix(series, manifest)
        for variant in E6_VARIANTS[4:]:
            with pytest.raises(ValueError, match="exclusive"):
                EpisodeSpec(series, "test/test_s1_01.json", variant, 0)
    with pytest.raises(ValueError, match="frozen sample"):
        build_matrix("E6", original)
    assert main(["E6", "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["llm_episodes"] == 240
    assert main(["E6", "--priority-only", "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["episodes"] == 40
    assert main(["E6"]) == 2


def test_frozen_e6_rejects_modified_bytes(tmp_path: Path) -> None:
    from shutil import copytree

    sample = tmp_path / "e6"
    copytree(E6_ROOT, sample)
    profile = sample / "test/test_s0_01.json"
    profile.write_bytes(profile.read_bytes() + b" ")
    with pytest.raises(ValueError, match="frozen LF"):
        validate_e6(sample)


class FakeResponse(BytesIO):
    status = 200
    headers: ClassVar = {"x-request-id": "recording-response"}


@pytest.fixture
def recording_runtime(monkeypatch):
    usage = {
        "prompt_tokens": 123,
        "completion_tokens": 7,
        "prompt_tokens_details": {"cached_tokens": 12},
    }

    def mock_urlopen(request, timeout):
        assert request.full_url == "https://api.mistral.ai/v1/chat/completions"
        body = json.loads(request.data)
        assert body["model"] == "deepseek-v4-1-flash-1017"
        assert body["temperature"] == 0.3 and body["max_tokens"] == 2048
        assert body["reasoning_effort"] == "none" and body["random_seed"] in range(4)
        messages, tools = body["messages"], body["tools"]
        if tools[0]["function"]["name"] == "submit_portfolio":
            answer = response(
                "submit_portfolio",
                {
                    "items": []
                    if len(messages) > 2
                    else [{"agent_id": "A", "job_id": "missing", "option_id": "full"}]
                },
            )
        else:
            answer = RecordingClient().chat(messages, tools)
        return FakeResponse(
            json.dumps(
                {
                    "model": body["model"],
                    "id": "recording-id",
                    "usage": usage,
                    "choices": [{"message": answer.message, "finish_reason": "tool_calls"}],
                }
            ).encode("utf-8")
        )

    monkeypatch.setenv("MISTRAL_API_KEY", "fixture-key")
    monkeypatch.setattr("urllib.request.urlopen", mock_urlopen)
    llm = provider_config("mistral", LLMConfig(model="deepseek-v4-1-flash-1017"))
    settings = asdict(llm)
    del settings["seed"]
    return llm, {"llm": settings, "provider": "mistral"}


def test_parallel_e6_records_telemetry_replays_and_builds_analysis(
    tmp_path, recording_runtime, monkeypatch
) -> None:
    run = tmp_path / "run"
    llm, identity = recording_runtime
    profiles = load_manifest(DATA_ROOT)["files"]
    specs = [
        EpisodeSpec("E6", profile, variant, repeat)
        for profile in profiles
        if profile.startswith("dev/")
        for variant in E6_VARIANTS
        for repeat in range(4)
    ]

    def factory(seed):
        return OpenAICompatibleClient(replace(llm, seed=seed))

    kwargs = {"run_identity": identity, "workers": 3}
    rows = run_specs(specs, DATA_ROOT, run, factory, **kwargs)
    assert len(rows) == 280
    assert all(row["failure"] is None and not row["audit_issues"] for row in rows)
    manifest = json.loads((run / "run_manifest.json").read_bytes())
    store = RunStore(run, manifest)
    central = [row for row in rows if row["variant"] == Comm.CENTRAL_LLM]
    assert len(central) == 40
    assert all(row["planning_repairs"] == 1 and row["selected_jobs"] == 0 for row in central)
    assert all(row["planning_result"] == "planned" and row["http_attempts"] == 2 for row in central)
    assert all(row["llm_turns"] == 2 and row["cached_prompt_tokens"] == 24 for row in central)
    priority = [row for row in rows if row["variant"] == Comm.PRIORITY]
    assert all(row["llm_turns"] == row["estimated_api_cost_usd"] == 0 for row in priority)
    assert all(row["prompt_tokens"] == row["completion_tokens"] == 0 for row in priority)
    assert all(row["planning_wall_seconds"] >= 0 for row in priority)
    turn = store.load(central[0]["episode"]).turns[1]
    wire = factory(0).build_payload(turn.request["messages"], turn.request["tools"])
    payload_bytes = json.dumps(wire, ensure_ascii=False).encode("utf-8")
    assert hashlib.sha256(payload_bytes).hexdigest() == turn.http["payload_sha256"]
    assert turn.http["attempts"][0]["request_id"] == "recording-response"
    assert estimate_api_cost([turn]) == pytest.approx((111 * 0.30 + 12 * 0.007 + 7 * 1.20) / 1e6)
    assert replay([str(run)]) == 0

    def forbid_call(seed):
        pytest.fail(f"unexpected repeat call for seed {seed}")

    assert run_specs(specs, DATA_ROOT, run, forbid_call, **kwargs) == rows
    with pytest.raises(ValueError, match="complete 280-episode"):
        e6_analysis.verified_rows(run, E6_ROOT)
    monkeypatch.setattr(e6_analysis, "build_matrix", lambda *args: specs)
    monkeypatch.setattr(e6_analysis, "validate_e6", lambda *args: load_manifest(DATA_ROOT))
    flat = e6_analysis.verified_rows(run, DATA_ROOT)
    for row in flat:
        assert "tool_calls" not in row
        match row["variant"]:
            case Comm.CENTRAL_LLM:
                assert row["llm_calls"] == row["model_tool_calls"] == 2
                assert row["environment_actions"] == 4  # Each executor waits and finishes.
            case Comm.PRIORITY:
                assert row["llm_calls"] == row["model_tool_calls"] == 0
                assert row["environment_actions"] > 4
            case _:
                assert row["environment_actions"] == row["llm_calls"] > 0
    output = tmp_path / "analysis"
    e6_analysis.write_analysis(flat, output)
    methods = (output / "methods.csv").read_text().splitlines()
    assert len(methods) == 8
    assert {"mean_llm_calls", "mean_model_tool_calls", "mean_environment_actions"} <= set(
        methods[0].split(",")
    )
    for image in ("utility", "api_cost", "fairness", "agreements"):
        assert ElementTree.parse(output / f"{image}.svg").getroot().tag.endswith("svg")


@pytest.mark.parametrize("kind", ("turn", "summary", "unhashed"))
def test_resume_checks_centralized_artifacts_after_checksum_is_updated(
    tmp_path, recording_runtime, kind
):
    llm, identity = recording_runtime
    spec = EpisodeSpec("E6", "dev/dev_s2_01.json", "Central-LLM", 0)

    def factory(seed):
        return OpenAICompatibleClient(replace(llm, seed=seed))

    run_specs([spec], DATA_ROOT, tmp_path, factory, run_identity=identity)
    suffix = "llm.jsonl" if kind == "turn" else "summary.json"
    target = tmp_path / f"{spec.name}.{suffix}"
    if kind == "turn":
        lines = target.read_bytes().splitlines()
        row = json.loads(lines[0])
        row["tool_result"]["errors"] = ["forged error"]
        lines[0] = json.dumps(row).encode("utf-8")
        target.write_bytes(b"\n".join(lines) + b"\n")
    else:
        row = json.loads(target.read_bytes())
        row["U_safe"] = 9999
        target.write_text(json.dumps(row), encoding="utf-8")
    error = {
        "turn": "response differs",
        "summary": "summary differs",
        "unhashed": "modified",
    }[kind]
    if kind != "unhashed":
        _update_receipt(tmp_path, suffix, target, spec)
    with pytest.raises(ValueError, match=error):
        run_specs([spec], DATA_ROOT, tmp_path, factory, run_identity=identity)


def test_resume_retries_interrupted_centralized_plan(tmp_path, recording_runtime):
    from project_d.agents.llm_client import LLMTransportError

    llm, identity = recording_runtime
    spec = EpisodeSpec("E6", "dev/dev_s2_01.json", "Central-LLM", 0)

    class FailedClient:
        def chat(self, messages, tools):
            raise LLMTransportError("interrupted")

    rows = run_specs([spec], DATA_ROOT, tmp_path, lambda _: FailedClient(), run_identity=identity)
    assert rows[0]["failure_kind"] == "transport"
    assert not (tmp_path / f"{spec.name}.receipt.json").exists()
    rows = run_specs(
        [spec],
        DATA_ROOT,
        tmp_path,
        lambda seed: OpenAICompatibleClient(replace(llm, seed=seed)),
        run_identity=identity,
    )
    assert rows[0]["failure"] is None and rows[0]["planning_attempts"] == 2
    assert (tmp_path / f"{spec.name}.receipt.json").exists()
    assert (tmp_path / "attempts" / spec.name / "attempt_001" / f"{spec.name}.llm.jsonl").exists()
