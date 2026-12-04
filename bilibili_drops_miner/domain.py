from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from time import time

from bilibili_drops_miner.client_parts.models import TaskCheckpointProgress, TaskProgress


class ApplicationState(str, Enum):
    IDLE = "idle"
    DISCOVERING = "discovering"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    ERROR = "error"


class DiscoveryStatus(str, Enum):
    SUCCESS = "success"
    AMBIGUOUS = "ambiguous"
    OFFLINE = "offline"
    NO_BROWSER = "no_browser"
    NO_TASKS = "no_tasks"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class AccountIdentity:
    label: str
    credential_id: str = ""
    uid: int | None = None


@dataclass(frozen=True, slots=True)
class RoomConfiguration:
    room_ids: tuple[int, ...]
    sessions_per_room: int


@dataclass(frozen=True, slots=True)
class DiscoveredTaskGroup:
    label: str
    task_ids: tuple[str, ...]
    active: bool = False
    start_at: datetime | None = None
    end_at: datetime | None = None
    calendar_only: bool = False
    daily_timer_id: str = ""


@dataclass(frozen=True, slots=True)
class TaskDiscoveryResult:
    room_id: int
    status: DiscoveryStatus
    groups: tuple[DiscoveredTaskGroup, ...] = field(default_factory=tuple)
    selected_group: DiscoveredTaskGroup | None = None
    browser: str = ""
    message: str = ""

    @property
    def succeeded(self) -> bool:
        return self.status in {DiscoveryStatus.SUCCESS, DiscoveryStatus.AMBIGUOUS}


@dataclass(frozen=True, slots=True)
class RuntimeHealth:
    state: ApplicationState = ApplicationState.IDLE
    active_sessions: int = 0
    target_sessions: int = 0
    reconnect_count: int = 0
    last_heartbeat_at: float | None = None
    last_error: str = ""
    concurrency_mode: str = ""
    concurrency_phase: str = ""
    concurrency_detail: str = ""


@dataclass(frozen=True, slots=True)
class TaskSnapshot:
    progresses: tuple[TaskProgress, ...] = field(default_factory=tuple)
    refreshed_at: float = field(default_factory=time)
    error: str = ""

    def reward_units(self) -> Iterator[TaskCheckpointProgress | TaskProgress]:
        for task in self.progresses:
            yield from task.check_points or (task,)

    @property
    def completed_count(self) -> int:
        return sum(unit.is_completed for unit in self.reward_units())


@dataclass(frozen=True, slots=True)
class CompletionUnit:
    marker_id: str
    claim_task_id: str
    task: TaskProgress
    progress: TaskCheckpointProgress | TaskProgress


def reward_nodes(progresses: Iterable[TaskProgress]) -> Iterator[CompletionUnit]:
    """Resolve identifiers across the whole response, including incomplete siblings."""
    entries = []
    seen = set()
    duplicates = set()
    for task in progresses:
        for index, progress in enumerate(task.check_points or (task,), 1):
            if isinstance(progress, TaskCheckpointProgress):
                sid = progress.sid.strip()
                marker = f"checkpoint:{sid}" if sid else f"unnamed:{index}"
                claim_id = sid or (task.task_id if len(task.check_points) == 1 else "")
            else:
                marker, claim_id = "task", task.task_id
            if claim_id in seen:
                duplicates.add(claim_id)
            seen.add(claim_id)
            entries.append((task, progress, index, marker, claim_id))

    for task, progress, index, marker, claim_id in entries:
        if claim_id and claim_id in duplicates:
            marker, claim_id = f"duplicate:{index}", ""
        yield CompletionUnit(f"{task.task_id}:{marker}", claim_id, task, progress)


def completed_units(progresses: Iterable[TaskProgress]) -> Iterator[CompletionUnit]:
    return (unit for unit in reward_nodes(progresses) if unit.progress.is_completed)
