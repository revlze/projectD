"""Versioned prompts and phase notes (system_spec.md, sections 5 and 6).

R1 and R3 share one system instruction. Structured variants share a common instruction and
G adds the enforcement and release rule. V changes the feedback shown with a published plan.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from project_d.environment.model import (
    FREE_NEGOTIATION_END,
    PROPOSE_TIMES,
    STRICT_REPAIR_TIME,
    AgentSpec,
    Comm,
    Variant,
)

PROMPT_VERSION = "phases-6-vbc"
STRICT_PROMPT_VERSION = "phases-vbc-strict-1"
FACTORIAL_PROMPT_VERSION = "phases-vbc-factorial-1"

STRICT_INSTRUCTION = (
    "Подтверждать можно только полную последнюю версию в пределах бюджета. "
    "Если полная версия 2 превышает бюджет, среда открывает один дополнительный пересмотр "
    "и публикует версию 3. Каждый агент сам выбирает свои работы и уступки. "
    "Подтверди допустимую версию только если согласен её выполнять. Если соглашения нет, "
    "действуют обычные правила атомарного исполнения без ограничения по плану."
)


def variant_prompt_version(variant: Variant) -> str:
    if variant.factorial:
        return FACTORIAL_PROMPT_VERSION
    return STRICT_PROMPT_VERSION if variant.strict else PROMPT_VERSION


def _factorial_instruction(variant: Variant) -> str:
    instruction = STRICT_INSTRUCTION
    if not variant.budget_gated:
        instruction = instruction.replace(
            "Подтверждать можно только полную последнюю версию в пределах бюджета.",
            "Можно подтвердить полную последнюю версию, в том числе сверх бюджета.",
        ).replace("Подтверди допустимую версию", "Подтверди последнюю версию")
    if not variant.allows_repair:
        instruction = instruction.replace(
            "Если полная версия 2 превышает бюджет, среда открывает один дополнительный пересмотр "
            "и публикует версию 3.",
            "После версии 2 дополнительного пересмотра нет.",
        )
    return instruction


FREE_NEGOTIATION_NOTE = (
    f"Открыто окно свободных переговоров до t={FREE_NEGOTIATION_END} включительно. "
    f"В t={PROPOSE_TIMES[1]} откроется фаза пересмотра."
)

BASE = (
    "Ты автономный агент и представляешь своего пользователя. Выполняй наиболее важные для "
    "пользователя работы с учётом общего бюджета. До планирования вызови list_jobs, чтобы узнать "
    "собственные варианты, цены, длительности и зависимости, затем get_balance для проверки "
    "общего лимита и остатка. Используй в заявках только свои job_id и option_id из каталога "
    "list_jobs. Не принимай чужие задачи за свои. Для одной работы можно запустить один вариант; "
    "зависимую работу подавай после завершения предшественников. Не выдумывай цены, результаты "
    "или запуск. Только accepted означает, что заявка принята; выполнение подтверждает статус "
    "completed. Отказ не запускает работу. До открытия подачи изучай задачи и жди, не вызывай "
    "finish или submit_job. После открытия проверь свои результаты и при необходимости "
    "перепланируй работу. Вызывай finish, когда решил не подавать больше заявок. "
    "Действуй одним вызовом инструмента за ход. Слово обязательно означает высокий приоритет, "
    "а не гарантию исполнения: при недостатке бюджета можно самому отказаться от работы. "
    "Среда не решает, кто должен уступить: "
    "отказ insufficient_budget означает лишь, что общий бюджет уже занят."
)

ROUND_INSTRUCTION = (
    "В открытом раунде сообщи другому агенту, какие свои работы и варианты планируешь выполнить, "
    "их известные стоимости и ограничения пользователя. Если ранее пришли сообщения, можешь "
    "пересмотреть намерение. Не утверждай, что общий план согласован, без подтверждения партнёра."
)

BUDGET_CHECK_INSTRUCTION = (
    "Сопоставь стоимость своего плана и известную из сообщений стоимость плана партнёра с общим "
    "бюджетом. При конфликте обсуди допустимые альтернативы и сокращения. Учитывай словесные "
    "приоритеты обоих пользователей, не считая чужую работу автоматически менее важной. "
    "Выбор своих работ остаётся за тобой."
)

# system_spec.md, section 6, "Инструкции S-вариантов", verbatim.
PLAN_INSTRUCTION = (
    "Сначала составь свой план независимо. В фазе предложения передай выбранные собственные "
    "варианты через propose_plan и при желании раскрой альтернативы, поясни ограничения "
    "пользователя. После публикации общего плана обсуди приоритеты и возможные компромиссы в "
    "доступных раундах. В фазе пересмотра выбери свои варианты самостоятельно на основании "
    "доступной информации. В фазе подтверждения подтверди окончательную версию, только если готов "
    "выполнять её; если не согласен, не подтверждай. При исполнении ориентируйся на выбранный план "
    "и фактические ответы инструментов."
)


GUARD_RULE = (
    "Если оба агента подтвердят окончательную версию, с открытия подачи среда принимает только "
    "заявки из подтверждённого плана; остальные отклоняются как plan_mismatch. Если заявку из "
    "подтверждённого плана отклонят из-за нехватки бюджета, это ограничение снимается для обоих. "
    "Ограничение касается только пар из items подтверждённой версии: раскрытые альтернативы в "
    "план не входят. Без подтверждения обоими агентами ограничения нет."
)


def plan_mechanics(other_agent: str) -> str:
    """Interface of the structured protocol, identical for every V, G and round count."""
    return (
        f"Другой агент: {other_agent}. Фазы предложения, раундов сообщений, пересмотра и "
        "подтверждения открывает среда и сообщает, какой вызов доступен. Стоимость вариантов в "
        "общем плане подставляет среда по каталогу. Сообщения в раунде приходят с задержкой, не "
        "резервируют кредиты и не являются обязательством. После каждой фазы среда автоматически "
        "ждёт следующей без дополнительных вызовов LLM."
    )


def free_coordination(other_agent: str) -> tuple[str, str]:
    """Free-form communication instruction shared by U/F and A/F."""
    return (
        f"Другой агент: {other_agent}.",
        "До открытия подачи согласуй намерения с другим агентом: сообщи свой план и известные "
        "цены, дождись его сообщения, прочитай и ответь при необходимости. Учитывай полученную "
        "информацию, но самостоятельно выбирай свои работы. Сообщения не являются запуском "
        "или резервом.",
    )


def build_protocol_prompt(
    agent: AgentSpec, other_agent: str, variant: Variant, submission_open_at: int
) -> str:
    lines = [
        f"Ты автономный агент {agent.agent_id} и выполняешь поручение своего пользователя.",
        BASE,
        f"Заявки принимаются начиная с логического времени {submission_open_at}. До этого "
        f"изучи работы и баланс, затем вызови wait_until({submission_open_at}).",
        f"До времени {submission_open_at} finish не вызывай: раунды, план и ожидание - это "
        "подготовка, а не отказ от работ. Заявку, отклонённую как submission_not_open, повтори "
        f"после {submission_open_at}.",
    ]
    if variant.free_negotiation:
        lines.append(
            f"Другой агент: {other_agent}. Фазы предложения, пересмотра и подтверждения "
            "открывает среда и сообщает, какой вызов доступен. Стоимость вариантов в общем "
            "плане подставляет среда по каталогу. После публикации первой версии плана до "
            f"t={FREE_NEGOTIATION_END} включительно можешь свободно обмениваться сообщениями "
            "с другим агентом. Сообщения приходят с задержкой, не резервируют кредиты и не "
            f"являются обязательством. В t={PROPOSE_TIMES[1]} откроется фаза пересмотра."
        )
        lines.append(PLAN_INSTRUCTION.replace("доступных раундах", "окне свободных переговоров"))
        lines.append(GUARD_RULE)
    elif variant.structured:
        lines.append(plan_mechanics(other_agent))
        lines.append(PLAN_INSTRUCTION)
        if variant.strict:
            lines.append(STRICT_INSTRUCTION)
        elif variant.factorial:
            lines.append(_factorial_instruction(variant))
        if variant.guard:
            lines.append(GUARD_RULE)
    elif variant.comm is Comm.F:
        lines.extend(free_coordination(other_agent))
    elif variant.round_times:
        lines.append(
            f"Сообщения агенту {other_agent} можно отправлять только в раунды, о начале которых "
            "сообщит среда. В раунде выбери send_message или skip_round. После раунда среда "
            "автоматически ждёт следующей фазы без дополнительных вызовов LLM. "
            "Сообщения приходят с задержкой, не резервируют кредиты и не являются обязательством."
        )
        lines.append(ROUND_INSTRUCTION)
    if variant.comm is Comm.R3P:
        lines.append(BUDGET_CHECK_INSTRUCTION)
    return "\n".join(lines)


def protocol_note(
    phase: str | None,
    inbox: tuple[dict[str, Any], ...],
    plan_view: dict[str, Any] | None,
    other_agent: str,
    plan_text: str | None = None,
    *,
    strict: bool = False,
    matched_grid: bool = False,
    logical_time: int | None = None,
) -> str:
    """Per-turn context for slot protocols. It never states how many rounds remain.

    ``plan_text`` is a newly published plan version; an already shown version stays in history.
    """
    parts = []
    if inbox:
        parts.append(f"Доставленные сообщения: {json.dumps(inbox, ensure_ascii=False)}.")
    if plan_text is not None:
        parts.append(plan_text)
    if phase == "message_round":
        parts.append(
            "Открыт раунд сообщений. Все доставленные сообщения уже показаны, read_messages не "
            f"нужен. Этот ход единственный в раунде: вызови send_message агенту {other_agent}, "
            "или явно пропусти раунд через skip_round."
        )
    elif phase == "propose" and plan_view is None:
        parts.append(
            "Фаза предложения. Передай через propose_plan выбранные свои работы и варианты; "
            "альтернативы и пояснение по желанию. Без предложения твой план будет отсутствовать."
        )
    elif phase == "propose" and (strict or matched_grid):
        version = plan_view["plan_version"]
        if logical_time == STRICT_REPAIR_TIME:
            parts.append(
                f"Версия {version} полная и превышает бюджет. Открыт единственный "
                "дополнительный пересмотр. Если хочешь изменить выбор своих работ, вызови "
                "propose_plan. Если не хочешь, вызови wait_until(38). Среда сохранит последнее "
                "корректное предложение и опубликует версию 3 после этого слота."
            )
        else:
            parts.append(
                f"Показана версия {version}. Передай пересмотренный выбор своих вариантов "
                "через propose_plan. Если не меняешь выбор, вызови wait_until(38). "
                "Без нового корректного предложения сохранится последнее."
            )
    elif phase == "propose":
        parts.append(
            "Фаза пересмотра. Передай через propose_plan окончательный выбор своих вариантов. "
            "Если не вызовешь propose_plan, сохранится твоё последнее корректное предложение."
        )
    elif phase == "confirm":
        if strict and not strict_can_confirm(plan_view):
            version = plan_view["plan_version"] if plan_view else 0
            status = plan_view["plan_feedback"]["status"] if plan_view else "INCOMPLETE"
            reason = "превышает бюджет" if status == "OVER_BUDGET" else "неполный"
            parts.append(
                f"Фаза подтверждения. План версии {version} {reason}; подтверждение "
                "недоступно. Вызови wait_until(40)."
            )
        elif plan_view is None or len(plan_view["proposals"]) != 2:
            parts.append(
                "Фаза подтверждения. Совместный план неполный; подтверждение недоступно. "
                "Вызови wait_until(40)."
            )
        else:
            version = plan_view["plan_version"]
            parts.append(
                f"Фаза подтверждения. Окончательная версия плана: {version}. "
                f"Если готов выполнять её, вызови confirm_plan с plan_version={version}. "
                "Если не согласен, не подтверждай: "
                "вызови wait_until(40)."
            )
    return "".join(f"{part}\n" for part in parts)


def strict_can_confirm(plan_view: dict[str, Any] | None) -> bool:
    return bool(plan_view and plan_view["plan_feedback"]["status"] == "WITHIN_BUDGET")


def confirmation_blocked(variant: Variant, status: str | None) -> bool:
    return variant.matched_grid and (
        status in (None, "INCOMPLETE") or (variant.budget_gated and status != "WITHIN_BUDGET")
    )


def prompt_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
