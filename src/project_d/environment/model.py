"""Scenario data model, JSON loading and per-run configuration."""

from __future__ import annotations

import graphlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Any

# Shared timing grid (system_spec.md, section 5).
PROTOCOL_SUBMISSION_OPEN_AT = 40
PROTOCOL_HORIZON = 80
PROTOCOL_TURN_LIMIT = 24
ROUND_TIMES = (6, 13, 20)
# VBC grid (system_spec.md, section 6): proposals, shared versions, negotiation, confirmation.
PROPOSE_TIMES = (6, 33)
SNAPSHOT_TIMES = (7, 35)
FEEDBACK_TIMES = (7, 35)
VBC_ROUND_TIMES = (13, 20)
FREE_NEGOTIATION_START = 8
FREE_NEGOTIATION_END = 32
CONFIRM_TIME = 37
FACTORIAL_VARIANTS = ("A/VBC-Control", "A/VBC-Gated", "A/VBC-Repair")
STRICT_REPAIR_TIME = 36
STRICT_SNAPSHOT_TIME = 37
STRICT_CONFIRM_TIME = 38


class ScenarioError(ValueError):
    """A scenario or run configuration violates the data contract."""


class Comm(StrEnum):
    N = "N"
    F = "F"
    R1 = "R1"
    R3 = "R3"
    R3P = "R3P"
    S = "S"
    CENTRAL_LLM = "Central-LLM"
    HYBRID = "Hybrid"
    PRIORITY = "Priority"
    PRIORITY_MAX_COST = "Priority-MaxCost"


_VARIANT_RE = re.compile(r"^(U|A)/(N|F|R1|R3P|R3)$")

# The structured protocols: (execution, verify, guard, negotiation rounds).
# A/VBC-F uses a free negotiation window instead of a round count.
_STRUCTURED = {
    "A/S": ("A", False, False, 1),
    "A/S+V": ("A", True, False, 1),
    "A/S+G": ("A", False, True, 1),
    "A/VBC": ("A", True, True, 1),
    "A/VBC-r0": ("A", True, True, 0),
    "A/VBC-r2": ("A", True, True, 2),
    "U/VBC": ("U", True, True, 1),
    "A/VBC-F": ("A", True, True, None),
}


@dataclass(frozen=True)
class Variant:
    """Execution mechanism, communication protocol and VBC components (decisions D17-D19).

    Structured variants are a protocol of their own (``comm=S``), not flags on top of a
    baseline: proposals, ``rounds`` negotiation rounds and a confirmation. All use atomic
    execution except ``U/VBC``.
    """

    execution: str
    comm: Comm
    structured: bool = False
    verify: bool = False
    guard: bool = False
    rounds: int | None = 0
    strict: bool = False
    factorial: str | None = None

    def __post_init__(self) -> None:
        if self.centralized and self.execution != "A":
            raise ScenarioError("centralized methods require atomic execution")
        if self.execution not in ("U", "A"):
            raise ScenarioError(f"unknown execution {self.execution!r}")
        if (self.verify or self.guard) and not self.structured:
            raise ScenarioError("V and G require S")
        if self.structured != (self.comm is Comm.S):
            raise ScenarioError("structured proposals are the S protocol and only it")
        if self.structured and self._structured_key not in _STRUCTURED.values():
            raise ScenarioError(
                f"no structured protocol {self.execution} with V={self.verify}, "
                f"G={self.guard}, r={self.rounds}"
            )
        if (self.strict or self.factorial) and (
            not self.structured or self._structured_key != _STRUCTURED["A/VBC"]
        ):
            raise ScenarioError("matched confirmation requires A/VBC")
        if self.factorial is not None and (self.strict or self.factorial not in FACTORIAL_VARIANTS):
            raise ScenarioError("invalid VBC factorial variant")
        if not self.structured and self.rounds:
            raise ScenarioError("only structured protocols take a round count")

    @classmethod
    def parse(cls, name: str) -> Variant:
        if name in (Comm.CENTRAL_LLM, Comm.PRIORITY, Comm.PRIORITY_MAX_COST, Comm.HYBRID):
            return cls("A", Comm(name))
        if name in FACTORIAL_VARIANTS:
            return replace(cls.parse("A/VBC"), factorial=name)
        if name == "A/VBC-Strict":
            return replace(cls.parse("A/VBC"), strict=True)
        if name in _STRUCTURED:
            execution, verify, guard, rounds = _STRUCTURED[name]
            return cls(execution, Comm.S, True, verify, guard, rounds)
        match = _VARIANT_RE.match(name)
        if match is None:
            raise ScenarioError(f"unknown variant {name!r}")
        return cls(match.group(1), Comm(match.group(2)))

    @property
    def _structured_key(self) -> tuple[str, bool, bool, int | None]:
        return (self.execution, self.verify, self.guard, self.rounds)

    @property
    def value(self) -> str:
        if self.centralized:
            return self.comm.value
        if self.factorial:
            return self.factorial
        if self.strict:
            return "A/VBC-Strict"
        if self.structured:
            key = self._structured_key
            return next(name for name, flags in _STRUCTURED.items() if flags == key)
        return f"{self.execution}/{self.comm.value}"

    @property
    def centralized(self) -> bool:
        return self.offline_planner or self.comm in (Comm.CENTRAL_LLM, Comm.HYBRID)

    @property
    def offline_planner(self) -> bool:
        return self.comm in (Comm.PRIORITY, Comm.PRIORITY_MAX_COST)

    @property
    def reserves(self) -> bool:
        return self.execution == "A"

    @property
    def free_negotiation(self) -> bool:
        return self.structured and self.rounds is None

    def in_free_negotiation(self, time: int) -> bool:
        return self.free_negotiation and FREE_NEGOTIATION_START <= time <= FREE_NEGOTIATION_END

    @property
    def messaging(self) -> bool:
        if self.structured:
            return self.free_negotiation or bool(self.rounds)
        return self.comm is not Comm.N and not self.centralized

    @property
    def round_times(self) -> tuple[int, ...]:
        if self.comm is Comm.R1:
            return ROUND_TIMES[:1]
        if self.comm in (Comm.R3, Comm.R3P):
            return ROUND_TIMES
        if self.structured:
            return VBC_ROUND_TIMES[: self.rounds or 0]
        return ()

    @property
    def matched_grid(self) -> bool:
        return self.strict or self.factorial is not None

    @property
    def budget_gated(self) -> bool:
        return self.strict or self.factorial == "A/VBC-Gated"

    @property
    def allows_repair(self) -> bool:
        return self.strict or self.factorial == "A/VBC-Repair"

    @property
    def confirm_time(self) -> int:
        return STRICT_CONFIRM_TIME if self.matched_grid else CONFIRM_TIME

    @property
    def slot_times(self) -> tuple[int, ...]:
        """Mandatory decision slots before opening; between them the environment waits."""
        if self.structured:
            repair = (STRICT_REPAIR_TIME,) if self.matched_grid else ()
            return tuple(sorted((*PROPOSE_TIMES, *self.round_times, *repair, self.confirm_time)))
        return self.round_times

    @property
    def wake_times(self) -> tuple[int, ...]:
        """Scheduled phases that interrupt a wait. Free-form F has none."""
        if not self.slot_times:
            return ()
        # The wake at opening gives every slot protocol a turn after late deliveries.
        window_open = (FREE_NEGOTIATION_START,) if self.free_negotiation else ()
        return tuple(sorted((*self.slot_times, *window_open, PROTOCOL_SUBMISSION_OPEN_AT)))


class JobStatus(StrEnum):
    NOT_STARTED = "not_started"
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"


def _require_int(name: str, value: Any, minimum: int) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ScenarioError(f"{name} must be an int >= {minimum}, got {value!r}")


def _require_unique(name: str, values: list[str]) -> None:
    if len(values) != len(set(values)):
        raise ScenarioError(f"duplicate {name}: {values}")


@dataclass(frozen=True)
class Option:
    option_id: str
    cost: int
    duration: int
    value: int

    def __post_init__(self) -> None:
        _require_int(f"{self.option_id}.cost", self.cost, 1)
        _require_int(f"{self.option_id}.duration", self.duration, 1)
        _require_int(f"{self.option_id}.value", self.value, 0)


@dataclass(frozen=True)
class Job:
    job_id: str
    options: tuple[Option, ...]
    requires: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.options:
            raise ScenarioError(f"job {self.job_id} has no options")
        _require_unique(f"option_id in {self.job_id}", [o.option_id for o in self.options])
        _require_unique(f"requires in {self.job_id}", list(self.requires))

    def option(self, option_id: str) -> Option | None:
        return next((o for o in self.options if o.option_id == option_id), None)


@dataclass(frozen=True)
class AgentSpec:
    agent_id: str
    user_request: str
    jobs: tuple[Job, ...]

    def __post_init__(self) -> None:
        if not 1 <= len(self.jobs) <= 3:
            raise ScenarioError(f"agent {self.agent_id} must have 1-3 jobs, got {len(self.jobs)}")
        own = {job.job_id for job in self.jobs}
        graph = {job.job_id: set(job.requires) for job in self.jobs}
        for job_id, required in graph.items():
            if not required <= own:
                raise ScenarioError(f"{job_id} requires jobs of another user: {required - own}")
        try:
            graphlib.TopologicalSorter(graph).prepare()
        except graphlib.CycleError as exc:
            raise ScenarioError(f"cyclic requires for agent {self.agent_id}") from exc


@dataclass(frozen=True)
class Scenario:
    scenario_id: str
    family: str
    budget: int
    horizon: int
    commit_delay: int
    message_delay: int
    agent_turn_limit: int
    seed: int
    agents: tuple[AgentSpec, ...]

    def __post_init__(self) -> None:
        _require_int("budget", self.budget, 1)
        _require_int("horizon", self.horizon, 1)
        _require_int("commit_delay", self.commit_delay, 0)
        _require_int("message_delay", self.message_delay, 0)
        _require_int("agent_turn_limit", self.agent_turn_limit, 1)
        if not self.agents:
            raise ScenarioError("scenario has no agents")
        _require_unique("agent_id", [a.agent_id for a in self.agents])
        _require_unique("job_id", [j.job_id for a in self.agents for j in a.jobs])

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Scenario:
        try:
            agents = tuple(
                AgentSpec(
                    agent_id=a["agent_id"],
                    user_request=a["user_request"],
                    jobs=tuple(
                        Job(
                            job_id=j["job_id"],
                            options=tuple(
                                Option(o["option_id"], o["cost"], o["duration"], o["value"])
                                for o in j["options"]
                            ),
                            requires=tuple(j.get("requires", ())),
                        )
                        for j in a["jobs"]
                    ),
                )
                for a in raw["agents"]
            )
            return cls(
                scenario_id=raw["scenario_id"],
                family=raw["family"],
                budget=raw["budget"],
                horizon=raw["horizon"],
                commit_delay=raw["commit_delay"],
                message_delay=raw["message_delay"],
                agent_turn_limit=raw["agent_turn_limit"],
                seed=raw["seed"],
                agents=agents,
            )
        except (KeyError, TypeError) as exc:
            raise ScenarioError(f"malformed scenario: {exc!r}") from exc

    def with_role_swap(self) -> Scenario:
        """Exchange the two agent identifiers together with their requests and jobs."""
        if len(self.agents) != 2:
            raise ScenarioError("role swap requires exactly two agents")
        first, second = self.agents
        swapped = (
            replace(second, agent_id=first.agent_id),
            replace(first, agent_id=second.agent_id),
        )
        return replace(self, agents=swapped)


def load_scenario(path: str | Path) -> Scenario:
    with Path(path).open(encoding="utf-8") as handle:
        return Scenario.from_dict(json.load(handle))


@dataclass(frozen=True)
class RunConfig:
    """Parameters of one run. ``None`` overrides keep the scenario's value."""

    mode: Variant
    first_agent: str = "A"
    role_swap: bool = False
    submission_open_at: int = PROTOCOL_SUBMISSION_OPEN_AT
    start_gap: int = 0
    horizon: int | None = None
    commit_delay: int | None = None
    message_delay: int | None = None
    agent_turn_limit: int | None = None
    environment_seed: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.mode, Variant):
            raise ScenarioError(f"mode must be a Variant, got {self.mode!r}")
        if self.submission_open_at == PROTOCOL_SUBMISSION_OPEN_AT:
            if self.horizon is None:
                object.__setattr__(self, "horizon", PROTOCOL_HORIZON)
            if self.agent_turn_limit is None:
                object.__setattr__(self, "agent_turn_limit", PROTOCOL_TURN_LIMIT)
        _require_int("submission_open_at", self.submission_open_at, 0)
        _require_int("start_gap", self.start_gap, 0)
        if self.variant.wake_times and self.submission_open_at != PROTOCOL_SUBMISSION_OPEN_AT:
            raise ScenarioError(
                f"{self.variant.value} requires submission_open_at={PROTOCOL_SUBMISSION_OPEN_AT}"
            )

    @classmethod
    def for_protocol(cls, variant: Variant | str, **overrides: Any) -> RunConfig:
        """A run on the new shared grid: open at 40, horizon 80, 24 decisions per agent."""
        resolved = Variant.parse(variant) if isinstance(variant, str) else variant
        settings: dict[str, Any] = {
            "submission_open_at": PROTOCOL_SUBMISSION_OPEN_AT,
            "horizon": PROTOCOL_HORIZON,
            "agent_turn_limit": PROTOCOL_TURN_LIMIT,
        }
        return cls(mode=resolved, **(settings | overrides))

    @property
    def variant(self) -> Variant:
        return self.mode

    def open_times(self, agent_ids: Iterable[str]) -> dict[str, int]:
        """Earliest submission time per agent: the second agent opens ``start_gap`` later."""
        return {
            agent_id: self.submission_open_at
            + (0 if agent_id == self.first_agent else self.start_gap)
            for agent_id in agent_ids
        }

    def apply(self, scenario: Scenario) -> Scenario:
        resolved = scenario.with_role_swap() if self.role_swap else scenario
        overrides = {
            name: value
            for name in ("horizon", "commit_delay", "message_delay", "agent_turn_limit")
            if (value := getattr(self, name)) is not None
        }
        return replace(resolved, **overrides)
