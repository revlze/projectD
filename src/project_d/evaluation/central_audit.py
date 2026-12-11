"""Check the binding between a centralized portfolio, the catalog and actual submissions."""

from __future__ import annotations

import math
from typing import Any

from project_d.agents.centralized import MAX_ATTEMPTS
from project_d.agents.priority import allocate
from project_d.environment.journal import EpisodeMetadata, LogEntry
from project_d.environment.model import Comm, Variant
from project_d.environment.public_plan import (
    PublicJob,
    PublicOption,
    PublicPlanningInput,
    PublicUser,
    check_portfolio,
    parse_selection,
)


def recorded_public(raw: dict[str, Any], metadata: EpisodeMetadata) -> PublicPlanningInput:
    if set(raw) != {"budget", "horizon", "commit_delay", "users"} or (
        raw["budget"],
        raw["horizon"],
        raw["commit_delay"],
    ) != (metadata.budget, metadata.horizon, metadata.commit_delay):
        raise ValueError("centralized input timing or budget differs from metadata")
    users = []
    catalog = {}
    requirements = {}
    for user in raw["users"]:
        if set(user) != {"agent_id", "user_request", "submission_open_at", "jobs"}:
            raise ValueError("unexpected planning input user fields")
        owner = user["agent_id"]
        if not isinstance(user["user_request"], str) or (
            user["submission_open_at"] != metadata.submission_open_at[owner]
        ):
            raise ValueError("invalid planning input request or opening time")
        jobs = []
        for job in user["jobs"]:
            if set(job) != {"job_id", "requires", "options"} or job["job_id"] in catalog:
                raise ValueError("unexpected or repeated planning input job")
            options = tuple(PublicOption(**option) for option in job["options"])
            by_option = {option.option_id: option for option in options}
            if len(by_option) != len(options):
                raise ValueError("repeated planning input option")
            catalog[job["job_id"]] = {
                "owner": owner,
                "options": {
                    option.option_id: {"cost": option.cost, "duration": option.duration}
                    for option in options
                },
            }
            if job["requires"]:
                requirements[job["job_id"]] = job["requires"]
            jobs.append(PublicJob(job["job_id"], tuple(job["requires"]), options))
        users.append(
            PublicUser(owner, user["user_request"], user["submission_open_at"], tuple(jobs))
        )
    expected_order = sorted(metadata.submission_open_at, key=lambda a: a != metadata.first_agent)
    if (
        [user.agent_id for user in users] != expected_order
        or catalog != metadata.catalog
        or requirements != metadata.requires
    ):
        raise ValueError("planning input catalog or order differs from metadata")
    return PublicPlanningInput(
        metadata.budget, metadata.horizon, metadata.commit_delay, tuple(users)
    )


def _valid_seconds(seconds: Any) -> bool:
    return type(seconds) in (float, int) and math.isfinite(seconds) and seconds >= 0


def audit_central_plan(
    metadata: EpisodeMetadata, log: tuple[LogEntry, ...], variant: Variant
) -> list[str]:
    rows = [entry for entry in log if entry.event_type == "central_planning"]
    if len(rows) != 1 or rows[0] != log[0] or rows[0].time != 0:
        return ["expected exactly one centralized planning record before execution"]
    row = rows[0]
    detail = row.detail
    hybrid = variant.comm is Comm.HYBRID
    fields = {"input", "attempts", "selected", "planning_seconds"}
    if hybrid:
        fields |= {"plan_source", "fallback_reason", "fallback_seconds"}
    if (
        row.result not in {"planned", "planning_failed"}
        or set(detail) != fields
        or not _valid_seconds(detail["planning_seconds"])
        or any(
            field is not None
            for field in (row.agent_id, row.job_id, row.option_id, row.cost, row.request_id)
        )
    ):
        return ["invalid centralized planning record"]
    try:
        public = recorded_public(detail["input"], metadata)
        failed = row.result == "planning_failed"
        selected = parse_selection(detail["selected"])
        if (failed and detail["selected"] is not None) or (not failed and selected is None):
            return ["planning status differs from the selected portfolio"]
        fallback = hybrid and detail["plan_source"] == "priority"
        if hybrid and (
            failed
            or detail["plan_source"] not in ("priority", "llm")
            or detail["fallback_reason"] != ("planning_failed" if fallback else None)
            or (
                not _valid_seconds(detail["fallback_seconds"])
                if fallback
                else detail["fallback_seconds"] is not None
            )
        ):
            return ["incorrect Hybrid fallback evidence"]
        attempts = detail["attempts"]
        if not isinstance(attempts, list):
            return ["invalid planning attempt inventory"]
        if variant.offline_planner:
            expected = allocate(public, prefer_expensive=variant.comm is Comm.PRIORITY_MAX_COST)
            if attempts or failed or selected != expected:
                return ["priority allocation differs from its deterministic portfolio"]
        else:
            exhausted = failed or fallback
            if not 1 <= len(attempts) <= MAX_ATTEMPTS or (
                exhausted and len(attempts) != MAX_ATTEMPTS
            ):
                return ["incorrect centralized planning attempt count"]
            for index, attempt in enumerate(attempts):
                if set(attempt) != {"items", "errors", "parse_error"}:
                    return ["invalid centralized planning attempt"]
                items = parse_selection(attempt["items"])
                if items is None:
                    if (
                        attempt["items"] is not None
                        or not isinstance(attempt["parse_error"], str)
                        or attempt["errors"] != [attempt["parse_error"]]
                    ):
                        return ["invalid centralized planning parse failure"]
                elif attempt["parse_error"] is not None or attempt["errors"] != list(
                    check_portfolio(public, items).errors
                ):
                    return ["centralized planning errors differ from catalog validation"]
                if not attempt["errors"] and (exhausted or index != len(attempts) - 1):
                    return ["centralized planning continued after an acceptable portfolio"]
            if fallback and selected != allocate(public):
                return ["Hybrid fallback differs from its deterministic Priority portfolio"]
            if not exhausted and (
                attempts[-1]["errors"] or attempts[-1]["items"] != detail["selected"]
            ):
                return ["selected portfolio differs from the accepted attempt"]
        check = check_portfolio(public, selected or ())
        if check.errors or check.schedule is None:
            return ["selected centralized portfolio is infeasible"]
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
        return [f"invalid centralized planning evidence: {exc}"]

    expected = {(job.agent_id, job.job_id, job.option_id, job.submit_at) for job in check.schedule}
    submits = [event for event in log if event.event_type in ("submit", "submit_replayed")]
    actual = {(event.agent_id, event.job_id, event.option_id, event.time) for event in submits}
    if (
        len(submits) != len(expected)
        or actual != expected
        or any(event.result != "accepted" for event in submits)
    ):
        return ["centralized execution differs from the selected portfolio and schedule"]
    if log[-1].event_type != "episode_end" or not _valid_seconds(
        log[-1].detail.get("execution_seconds")
    ):
        return ["missing centralized execution timing"]
    return []
