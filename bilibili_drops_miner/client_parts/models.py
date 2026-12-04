from __future__ import annotations

from dataclasses import dataclass, field

from bilibili_drops_miner.client_parts.task_parsing import coerce_task_number


@dataclass(slots=True)
class DanmuServerConf:
    room_id: int
    token: str
    host: str
    wss_port: int


@dataclass(slots=True)
class LiveRoomInfo:
    room_id: int
    ruid: int
    parent_area_id: int
    area_id: int
    live_status: int


@dataclass(slots=True)
class LiveWatchTime:
    room_id: int
    ruid: int
    watch_time: int
    rusername: str = ""


@dataclass(slots=True)
class LiveTraceSession:
    room_id: int
    ruid: int
    parent_area_id: int
    area_id: int
    seq_id: int
    ets: int
    heartbeat_interval: int
    secret_key: str
    secret_rule: list[int]


class _TaskStatus:
    __slots__ = ()
    status: int
    cur_value: int | float
    limit_value: int | float

    @property
    def is_claimable(self) -> bool:
        """`totalv2` status 2 means the checkpoint is ready to claim."""
        return self.status == 2

    @property
    def is_claimed(self) -> bool:
        """`totalv2` uses 3 for claimed; keep 6 for older cached data."""
        return self.status in (3, 6)

    @property
    def is_completed(self) -> bool:
        limit = coerce_task_number(self.limit_value)
        if limit > 0:
            return coerce_task_number(self.cur_value) >= limit
        return self.is_claimable or self.is_claimed


@dataclass(slots=True)
class TaskCheckpointProgress(_TaskStatus):
    sid: str
    alias: str
    status: int
    cur_value: int | float
    limit_value: int | float
    award_name: str = ""
    award_count: int | float = 0


@dataclass(slots=True)
class TaskProgress(_TaskStatus):
    task_id: str
    task_name: str
    status: int
    cur_value: int | float
    limit_value: int | float
    check_points: list[TaskCheckpointProgress] = field(default_factory=list)
    task_type: int = 0
    statistic_type: int = 0
    period_type: int = 0
    award_type: int = 0
    can_edit: int = 0
    is_need_polling: int = 0


@dataclass(slots=True)
class MissionRewardInfo:
    task_id: str
    task_name: str
    status: int
    message: str
    act_id: str
    act_name: str
    reward_name: str

    @property
    def is_claimable(self) -> bool:
        return self.status == 0

    @property
    def is_claimed(self) -> bool:
        return self.status == 6


@dataclass(slots=True)
class MissionRewardClaimResult:
    task_id: str
    task_name: str
    reward_name: str
    status: int
    message: str
    success: bool
    skipped: bool
    code: int | str | None = None
