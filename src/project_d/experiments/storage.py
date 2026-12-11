"""Immutable run identity and checked, atomic episode completion records."""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import platform
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from project_d.agents.centralized import (
    CENTRAL_ACTOR,
    attempt_outcome,
    inspect_attempt,
    next_planning_messages,
    planning_messages,
    public_text,
)
from project_d.agents.plan_text import render_plan
from project_d.agents.prompts import confirmation_blocked, prompt_sha256
from project_d.agents.runner import TurnRecord
from project_d.environment.journal import EpisodeMetadata, LogEntry
from project_d.environment.model import PROPOSE_TIMES, STRICT_REPAIR_TIME, Variant
from project_d.evaluation.audit import audit_episode
from project_d.evaluation.central_audit import recorded_public


def fingerprint(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def write_json(path: Path, value: Any) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    temporary.replace(path)


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verified_historical_bytes(path: Path, expected_digest: str) -> bytes:
    """Recover original LF bytes from a Git checkout only when they match the receipt."""
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != expected_digest:
        data = data.replace(b"\r\n", b"\n")
        if hashlib.sha256(data).hexdigest() != expected_digest:
            raise ValueError(f"{path}: content differs from original receipt")
    return data


# When a run was first started is a record, not configuration: a resumed run keeps it.
VOLATILE_RUNTIME_KEYS = ("started_utc",)


def _comparable(identity: dict[str, Any]) -> dict[str, Any]:
    runtime = identity.get("runtime")
    if not isinstance(runtime, dict):
        return identity
    stable = {key: value for key, value in runtime.items() if key not in VOLATILE_RUNTIME_KEYS}
    return {**identity, "runtime": stable}


@dataclass(frozen=True)
class SavedEpisode:
    metadata: EpisodeMetadata
    log: list[LogEntry]
    turns: list[TurnRecord]
    prompt_version: str
    summary: dict[str, Any]


def _calls(message: dict[str, Any]) -> list[tuple[str, str]]:
    # Match the distributed runner's wire-safe assistant history, including rejected responses.
    raw = message.get("tool_calls")
    calls = []
    for call in raw if isinstance(raw, list) else ():
        function = call.get("function") if isinstance(call, dict) else None
        function = function if isinstance(function, dict) else {}
        arguments = function.get("arguments")
        calls.append(
            (
                str(function.get("name", "invalid")),
                arguments if isinstance(arguments, str) else json.dumps(arguments or {}),
            )
        )
    return calls


def _expected_removed(turn: TurnRecord) -> list[dict[str, str]] | None:
    """Alternatives an accepted proposal must drop, rebuilt from the model's own call."""
    calls = _calls(turn.message)
    if turn.tool_result["status"] != "ok" or not calls or calls[0][0] != "propose_plan":
        return None
    arguments = json.loads(calls[0][1])
    chosen = {(item["job_id"], item["option_id"]) for item in arguments.get("items", [])}
    removed = [
        {"job_id": item["job_id"], "option_id": item["option_id"]}
        for item in arguments.get("disclosed_alternatives") or []
        if (item["job_id"], item["option_id"]) in chosen
    ]
    return removed or None


def _check_shown_results(name: str, turns: list[TurnRecord]) -> None:
    """The next request of each agent must show exactly the recorded reply and tool result."""
    by_agent: dict[str, list[TurnRecord]] = {}
    for turn in turns:
        by_agent.setdefault(turn.agent_id, []).append(turn)
    for agent_turns in by_agent.values():
        agent_turns.sort(key=lambda turn: turn.logical_time)
        for turn in agent_turns:
            try:
                expected_removed = _expected_removed(turn)
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                raise ValueError(f"{name}: unreadable proposal call") from exc
            if turn.tool_result["data"].get("removed_alternatives") != expected_removed:
                raise ValueError(f"{name}: removed alternatives differ from the proposal call")
        for previous, current in itertools.pairwise(agent_turns):
            before = previous.request["messages"]
            after = current.request["messages"]
            if after[: len(before)] != before or len(after) < len(before) + 3:
                raise ValueError(f"{name}: request history is not a continuation")
            reply, *shown, _observation = after[len(before) :]
            result = previous.tool_result
            payload = {
                "status": result["status"],
                "logical_time": result["logical_time"],
                "submission_open_at": result["submission_open_at"],
                **result["data"],
            }
            if (
                reply.get("role") != "assistant"
                or (reply.get("content") or "") != (previous.message.get("content") or "")
                or _calls(reply) != _calls(previous.message)
            ):
                raise ValueError(f"{name}: request history differs from the recorded reply")
            for message in shown:
                try:
                    content = json.loads(message["content"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError(f"{name}: unreadable tool result in history") from exc
                # A parse error replaces "error" in the rendered result; otherwise it is exact.
                ignored = {"error"} if previous.parse_error else set()
                if (
                    message.get("role") not in ("tool", "user")
                    or not isinstance(content, dict)
                    or {k: v for k, v in content.items() if k not in ignored}
                    != {k: v for k, v in payload.items() if k not in ignored}
                ):
                    raise ValueError(f"{name}: shown tool result differs from the record")


def _check_planner_records(
    name: str,
    expected: dict[str, Any],
    metadata: EpisodeMetadata,
    log: list[LogEntry],
    turns: list[TurnRecord],
    variant: Variant,
) -> None:
    record = log[0].detail
    public = recorded_public(record["input"], metadata)
    if prompt_sha256(public_text(public)) != expected["input_sha256"]:
        raise ValueError(f"{name}: public planning input differs from manifest")
    if variant.offline_planner:
        if turns:
            raise ValueError(f"{name}: offline allocator has LLM records")
        return
    if len(turns) != len(record["attempts"]):
        raise ValueError(f"{name}: LLM and journal planning attempt counts differ")
    messages = planning_messages(public)
    for index, (turn, stored) in enumerate(zip(turns, record["attempts"], strict=True)):
        request = turn.request
        if (
            turn.agent_id != CENTRAL_ACTOR
            or turn.logical_time != index
            or turn.transport_error is not None
            or request.get("messages") != messages
            or fingerprint(request.get("tools")) != expected["tools_sha256"]["planning"]
            or prompt_sha256(messages[0]["content"]) != expected["system_sha256"][CENTRAL_ACTOR]
            or prompt_sha256(json.dumps(request, ensure_ascii=False, sort_keys=True))
            != turn.request_sha256
        ):
            raise ValueError(f"{name}: LLM planning request or history differs from the manifest")
        attempt = inspect_attempt(public, turn.message)
        if (
            json.loads(json.dumps(asdict(attempt))) != stored
            or turn.tool_result != attempt_outcome(attempt)
            or turn.parse_error != attempt.parse_error
            or turn.parsed_action != repr(attempt.items)
            or turn.shown_plan is not None
            or turn.dropped_tool_calls != 0
        ):
            raise ValueError(f"{name}: LLM planning response differs from the journal")
        messages.extend(next_planning_messages(turn.message, attempt, index))


def _check_strict_plan_views(name: str, log: list[LogEntry], turns: list[TurnRecord]) -> None:
    versions = {
        row.detail["plan_version"]: row.detail for row in log if row.event_type == "plan_version"
    }
    feedback = [row for row in log if row.event_type == "plan_feedback"]
    last_seen: dict[str, int] = {}
    agents = {turn.agent_id for turn in turns}
    for turn in sorted(turns, key=lambda turn: turn.logical_time):
        published = [row for row in feedback if row.time <= turn.logical_time]
        row = published[-1] if published else None
        shown = None
        if row is not None and last_seen.get(turn.agent_id) != row.detail["plan_version"]:
            version = row.detail["plan_version"]
            last_seen[turn.agent_id] = version
            text = render_plan(
                versions[version] | {"plan_feedback": row.detail},
                turn.agent_id,
                next(iter(agents - {turn.agent_id})),
            )
            if text not in turn.request["messages"][-1]["content"]:
                raise ValueError(f"{name}: strict plan text differs from the audited snapshot")
            status = row.detail["status"]
            shown = {
                "plan_version": version,
                "status": status,
                "feedback_shown": True,
                "overage": row.detail["overage"] if status != "INCOMPLETE" else None,
                "text_sha256": prompt_sha256(text),
            }
        if turn.shown_plan != shown:
            raise ValueError(f"{name}: strict plan view differs from the audited snapshot")


class RunStore:
    def __init__(self, root: Path, identity: dict[str, Any]) -> None:
        self.root = root
        self.identity = identity
        self.lock = root / ".run.lock"

    def __enter__(self) -> RunStore:
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            with self.lock.open("x", encoding="utf-8") as handle:
                json.dump({"pid": os.getpid(), "host": platform.node()}, handle)
        except FileExistsError as exc:
            raise ValueError(
                f"Run directory is locked; inspect {self.lock} before retrying"
            ) from exc
        try:
            path = self.root / "run_manifest.json"
            if path.exists():
                if _comparable(json.loads(path.read_bytes())) != _comparable(self.identity):
                    raise ValueError("Run configuration differs from the saved manifest")
            else:
                if any(item != self.lock for item in self.root.iterdir()):
                    raise ValueError(
                        "Output directory contains artifacts without a matching manifest"
                    )
                write_json(path, self.identity)
        except BaseException:
            self.lock.unlink()
            raise
        return self

    def __exit__(self, *_: Any) -> None:
        self.lock.unlink()

    def load(
        self, name: str, *, archive_incomplete: bool = True, historical: bool = False
    ) -> SavedEpisode | None:
        if historical and archive_incomplete:
            raise ValueError("historical verification is read-only")
        summary_path = self.root / f"{name}.summary.json"
        receipt_path = self.root / f"{name}.receipt.json"
        if not receipt_path.exists():
            if (
                summary_path.exists()
                and json.loads(summary_path.read_bytes()).get("failure_kind") == "environment"
            ):
                raise ValueError(f"{name}: unresolved environment failure")
            # Interrupted between the summary and its receipt: the attempt is not trusted.
            if archive_incomplete:
                self._archive_attempt(name)
            return None
        receipt = json.loads(receipt_path.read_bytes())
        expected = self.identity["episodes"][name]
        if receipt.get("identity_sha256") != fingerprint(expected):
            raise ValueError(f"{name}: episode configuration differs from the manifest")
        suffixes = ("log.jsonl", "llm.jsonl", "prompts.json", "summary.json")
        if set(receipt.get("sha256", {})) != set(suffixes):
            raise ValueError(f"{name}: incomplete artifact inventory")
        artifacts = {}
        for suffix in suffixes:
            path = self.root / f"{name}.{suffix}"
            if not path.exists():
                raise ValueError(f"{name}: missing or modified {suffix}")
            digest = receipt["sha256"][suffix]
            data = verified_historical_bytes(path, digest) if historical else path.read_bytes()
            if not historical and hashlib.sha256(data).hexdigest() != digest:
                raise ValueError(f"{name}: missing or modified {suffix}")
            artifacts[suffix] = data
        summary = json.loads(artifacts["summary.json"])
        raw = [json.loads(line) for line in artifacts["log.jsonl"].splitlines()]
        if not raw or raw[0].get("metadata") != expected["metadata"]:
            raise ValueError(f"{name}: journal metadata differs from the intended episode")
        metadata = EpisodeMetadata(**raw[0]["metadata"])
        log = [LogEntry(**entry) for entry in raw[1:]]
        report = audit_episode(metadata, log, require_complete=True)
        if not report.consistent:
            raise ValueError(f"{name}: journal audit failed: {report.issues}")
        prompts = json.loads(artifacts["prompts.json"])
        if prompts != {
            "version": expected.get("prompt_version", self.identity["prompt_version"]),
            "system_sha256": expected["system_sha256"],
        }:
            raise ValueError(f"{name}: prompts artifact differs from the manifest")
        turns = [TurnRecord(**json.loads(line)) for line in artifacts["llm.jsonl"].splitlines()]
        variant = Variant.parse(metadata.variant)
        if variant.centralized:
            _check_planner_records(name, expected, metadata, log, turns, variant)
            return SavedEpisode(metadata, log, turns, prompts["version"], summary)
        keys = {(turn.agent_id, turn.logical_time) for turn in turns}
        if len(keys) != len(turns) or keys != report.tool_statuses.keys():
            raise ValueError(f"{name}: LLM and environment decisions differ by agent or time")
        feedback = [event for event in log if event.event_type == "plan_feedback"]
        opens_at = min(metadata.submission_open_at.values())
        for turn in turns:
            request = turn.request
            # Request hashes use the same canonical text as LLMPolicy's exact snapshot.
            digest = hashlib.sha256(
                json.dumps(request, ensure_ascii=False, sort_keys=True).encode("utf-8")
            ).hexdigest()
            if (
                not request
                or digest != turn.request_sha256
                or not isinstance(turn.tool_result, dict)
                or not isinstance(turn.tool_result.get("data", {}), dict)
                or turn.tool_result.get("logical_time") != turn.logical_time
                or turn.tool_result.get("status")
                != report.tool_statuses[turn.agent_id, turn.logical_time]
                or (turn.tool_result.get("data") or {}).get("removed_alternatives")
                != report.removed_alternatives.get((turn.agent_id, turn.logical_time))
                or turn.transport_error is not None
            ):
                raise ValueError(f"{name}: incomplete request or tool outcome")
            system, user = request["messages"][:2]
            if (
                hashlib.sha256(system["content"].encode("utf-8")).hexdigest()
                != expected["system_sha256"][turn.agent_id]
                or hashlib.sha256(user["content"].encode("utf-8")).hexdigest()
                != expected["user_sha256"][turn.agent_id]
            ):
                raise ValueError(f"{name}: request prompts differ from the manifest")
            time = turn.logical_time
            if time in variant.round_times:
                phase = "message_round"
            elif variant.structured and (
                time in PROPOSE_TIMES or (variant.allows_repair and time == STRICT_REPAIR_TIME)
            ):
                phase = "propose"
            elif variant.structured and time == variant.confirm_time:
                phase = "confirm"
            elif variant.in_free_negotiation(time):
                phase = "free_negotiation"
            elif time < opens_at:
                phase = "preparation"
            elif time < metadata.submission_open_at[turn.agent_id]:
                phase = "execution_wait"
            else:
                phase = "execution"
            prefix = (
                f"logical_time={turn.logical_time}; "
                f"submission_open_at={metadata.submission_open_at[turn.agent_id]}; "
                f"phase={phase}; "
            )
            if not request["messages"][-1]["content"].startswith(prefix):
                raise ValueError(f"{name}: request observation differs from the decision")
            tool_phase = phase
            if phase == "confirm" and confirmation_blocked(
                variant, feedback[-1].detail["status"] if feedback else None
            ):
                tool_phase = "confirm_blocked"
            if fingerprint(request["tools"]) != expected["tools_sha256"][tool_phase]:
                raise ValueError(f"{name}: request tools differ from the manifest")
        _check_shown_results(name, turns)
        if variant.matched_grid:
            _check_strict_plan_views(name, log, turns)
        return SavedEpisode(metadata, log, turns, prompts["version"], summary)

    def complete(self, name: str, summary: dict[str, Any]) -> None:
        write_json(self.root / f"{name}.summary.json", summary)
        if summary["failure"] is not None:
            return
        suffixes = ("log.jsonl", "llm.jsonl", "prompts.json", "summary.json")
        write_json(
            self.root / f"{name}.receipt.json",
            {
                "identity_sha256": fingerprint(self.identity["episodes"][name]),
                "sha256": {
                    suffix: file_sha256(self.root / f"{name}.{suffix}") for suffix in suffixes
                },
            },
        )
        try:
            self.load(name)
        except (ValueError, KeyError, TypeError, AttributeError):
            (self.root / f"{name}.receipt.json").unlink()
            raise

    def _archive_attempt(self, name: str) -> None:
        files = [
            self.root / f"{name}.{suffix}"
            for suffix in ("log.jsonl", "llm.jsonl", "prompts.json", "summary.json", "receipt.json")
        ]
        files = [path for path in files if path.exists()]
        if not files:
            return
        parent = self.root / "attempts" / name
        index = 1
        while (parent / f"attempt_{index:03d}").exists():
            index += 1
        destination = parent / f"attempt_{index:03d}"
        destination.mkdir(parents=True)
        for path in files:
            path.rename(destination / path.name)
