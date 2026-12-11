"""Plan once for both users, then execute only the chosen portfolio."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import asdict, dataclass
from time import perf_counter
from typing import Any

from project_d.agents.llm_client import ChatClient, LLMTransportError
from project_d.agents.priority import allocate
from project_d.agents.prompts import prompt_sha256
from project_d.agents.runner import LLMEpisode, TurnRecord
from project_d.environment.actions import SubmitJob
from project_d.environment.model import Comm, RunConfig, Scenario, Variant
from project_d.environment.public_plan import (
    PublicPlanningInput,
    Selection,
    check_portfolio,
    parse_selection,
)
from project_d.simulation.scheduler import EpisodeInterrupted, ScriptedPolicy, run_episode

CENTRAL_PROMPT_VERSION = "central-llm-1"
PRIORITY_VERSION = "priority-1"
PRIORITY_MAX_COST_VERSION = "priority-maxcost-1"
CENTRAL_ACTOR = "planner"
MAX_ATTEMPTS = 3
CENTRAL_PROMPT = (
    "Распредели общий вычислительный бюджет между задачами двух пользователей. Учитывай "
    "приоритеты и предпочтения, явно указанные в обоих запросах. Не считай задачи одного "
    "пользователя автоматически важнее задач другого. Старайся выполнить наиболее важные "
    "работы обоих, при необходимости выбирая допустимые сокращённые варианты. Выбирай только "
    "пары работы и варианта из каталога её владельца, не более одного варианта на работу. "
    "Исполнитель подаёт не более одной заявки на пользователя за такт после открытия подачи. "
    "Принятая заявка сразу резервирует стоимость, а работа завершается через commit_delay "
    "плюс duration тактов. Зависимую работу можно подать после завершения предшественников. "
    "План должен уложиться в общий бюджет и завершиться к horizon. Передай план одним вызовом "
    "submit_portfolio. Пустой список допустим. Если план отклонён, пересмотри его с учётом "
    "причин отказа."
)
_SELECTION_FIELDS = {key: {"type": "string"} for key in ("agent_id", "job_id", "option_id")}
PORTFOLIO_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "submit_portfolio",
            "description": "Передать выбранные варианты для обоих пользователей одним списком.",
            "parameters": {
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": _SELECTION_FIELDS,
                            "required": list(_SELECTION_FIELDS),
                            "additionalProperties": False,
                        },
                    }
                },
                "required": ["items"],
                "additionalProperties": False,
            },
        },
    }
]


def public_text(public: PublicPlanningInput) -> str:
    return json.dumps(asdict(public), ensure_ascii=False)


@dataclass(frozen=True)
class PlanAttempt:
    items: tuple[Selection, ...] | None
    errors: tuple[str, ...]
    parse_error: str | None


def inspect_attempt(public: PublicPlanningInput, message: dict[str, Any]) -> PlanAttempt:
    calls = message.get("tool_calls")
    if not isinstance(calls, list) or len(calls) != 1:
        error = "expected exactly one submit_portfolio call"
    elif (
        not isinstance(calls[0], dict)
        or not isinstance(calls[0].get("function"), dict)
        or calls[0]["function"].get("name") != "submit_portfolio"
    ):
        error = "unknown planning tool"
    else:
        raw = calls[0]["function"].get("arguments")
        try:
            arguments = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            arguments = None
        if isinstance(arguments, dict) and set(arguments) == {"items"}:
            items = parse_selection(arguments["items"])
            if items is not None:
                return PlanAttempt(items, check_portfolio(public, items).errors, None)
        error = "invalid items: expected a list of agent_id, job_id and option_id"
    return PlanAttempt(None, (error,), error)


def attempt_outcome(attempt: PlanAttempt) -> dict[str, Any]:
    return {"status": "invalid_plan" if attempt.errors else "ok", "errors": list(attempt.errors)}


def next_planning_messages(
    message: dict[str, Any], attempt: PlanAttempt, index: int
) -> list[dict[str, Any]]:
    reply: dict[str, Any] = {"role": "assistant", "content": message.get("content") or ""}
    outcome = json.dumps(attempt_outcome(attempt), ensure_ascii=False)
    calls = message.get("tool_calls")
    if not isinstance(calls, list) or not calls:
        return [reply, {"role": "user", "content": outcome}]
    normalized = []
    feedback = []
    for position, call in enumerate(calls):
        call = call if isinstance(call, dict) else {}
        function = call.get("function")
        function = function if isinstance(function, dict) else {}
        arguments = function.get("arguments")
        call_id = f"call_{index}_{position}"
        normalized.append(
            {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": str(function.get("name") or "invalid"),
                    "arguments": arguments if isinstance(arguments, str) else json.dumps(arguments),
                },
            }
        )
        feedback.append({"role": "tool", "tool_call_id": call_id, "content": outcome})
    reply["tool_calls"] = normalized
    return [reply, *feedback]


def planning_messages(public: PublicPlanningInput) -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": CENTRAL_PROMPT},
        {"role": "user", "content": public_text(public)},
    ]


def _llm_plan(
    public: PublicPlanningInput, client: ChatClient, turns: list[TurnRecord]
) -> tuple[tuple[Selection, ...] | None, list[PlanAttempt]]:
    messages = planning_messages(public)
    attempts = []
    for index in range(MAX_ATTEMPTS):
        request = deepcopy({"messages": messages, "tools": PORTFOLIO_TOOLS})
        digest = prompt_sha256(json.dumps(request, ensure_ascii=False, sort_keys=True))
        try:
            response = client.chat(deepcopy(messages), deepcopy(PORTFOLIO_TOOLS))
        except LLMTransportError as exc:
            turns.append(
                TurnRecord(
                    CENTRAL_ACTOR,
                    index,
                    {},
                    None,
                    {},
                    0.0,
                    "",
                    None,
                    0,
                    request=request,
                    request_sha256=digest,
                    transport_error=str(exc),
                    http=asdict(exc.trace) if exc.trace is not None else None,
                )
            )
            raise
        message = deepcopy(response.message)
        attempt = inspect_attempt(public, message)
        attempts.append(attempt)
        turns.append(
            TurnRecord(
                CENTRAL_ACTOR,
                index,
                message,
                response.finish_reason,
                deepcopy(response.usage),
                response.latency_s,
                repr(attempt.items),
                attempt.parse_error,
                0,
                request=request,
                request_sha256=digest,
                tool_result=attempt_outcome(attempt),
                http=asdict(response.http) if response.http is not None else None,
            )
        )
        if not attempt.errors:
            return attempt.items, attempts
        messages.extend(next_planning_messages(message, attempt, index))
    return None, attempts


def central_method_version(variant: Variant) -> str:
    if variant.comm is Comm.PRIORITY_MAX_COST:
        return PRIORITY_MAX_COST_VERSION
    return PRIORITY_VERSION if variant.offline_planner else CENTRAL_PROMPT_VERSION


def run_centralized_episode(
    scenario: Scenario, config: RunConfig, client: ChatClient | None = None
) -> LLMEpisode:
    if not config.variant.centralized:
        raise ValueError("centralized runner requires a centralized variant")
    llm = not config.variant.offline_planner
    hybrid = config.variant.comm is Comm.HYBRID
    if llm != (client is not None):
        raise ValueError("centralized LLM planning requires a client and Priority runs offline")
    public = PublicPlanningInput.from_scenario(scenario, config)
    prompts = {
        "version": central_method_version(config.variant),
        "system_sha256": {CENTRAL_ACTOR: prompt_sha256(CENTRAL_PROMPT)} if llm else {},
    }
    turns: list[TurnRecord] = []
    attempts: list[PlanAttempt] = []
    started = perf_counter()
    try:
        if client is None:
            selected = allocate(
                public, prefer_expensive=config.variant.comm is Comm.PRIORITY_MAX_COST
            )
        else:
            selected, attempts = _llm_plan(public, client, turns)
    except LLMTransportError as exc:
        return LLMEpisode(None, turns, str(exc), prompts, "transport")
    planning_seconds = perf_counter() - started
    fallback_seconds = None
    if hybrid and selected is None:
        fallback_started = perf_counter()
        selected = allocate(public)
        fallback_seconds = perf_counter() - fallback_started

    status = "planning_failed" if selected is None else "planned"
    check = check_portfolio(public, selected or ())
    if check.errors or check.schedule is None:
        raise ValueError(f"invalid portfolio returned by planner: {check.errors}")
    policies = {
        user.agent_id: ScriptedPolicy(
            {
                job.submit_at: SubmitJob(job.job_id, job.option_id)
                for job in check.schedule
                if job.agent_id == user.agent_id
            }
        )
        for user in public.users
    }
    # Round-trip tuple containers to lists, as stored by journal JSON.
    record = json.loads(
        json.dumps(
            {
                "input": asdict(public),
                "attempts": [asdict(attempt) for attempt in attempts],
                "selected": None if selected is None else [asdict(item) for item in selected],
                "planning_seconds": planning_seconds,
            }
        )
    )
    if hybrid:
        record |= {
            "plan_source": "priority" if fallback_seconds is not None else "llm",
            "fallback_reason": "planning_failed" if fallback_seconds is not None else None,
            "fallback_seconds": fallback_seconds,
        }
    try:
        result = run_episode(scenario, config, policies, planning=(status, record))
    except EpisodeInterrupted as exc:
        return LLMEpisode(exc.result, turns, str(exc.cause), prompts, "environment")
    return LLMEpisode(result, turns, prompts=prompts)
