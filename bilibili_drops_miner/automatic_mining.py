from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime

from bilibili_drops_miner.activity_calendar import event_day_numbers
from bilibili_drops_miner.client_parts.models import MissionRewardClaimResult, TaskProgress
from bilibili_drops_miner.domain import DiscoveredTaskGroup, TaskSnapshot, reward_nodes


@dataclass(frozen=True, slots=True)
class ScheduledTaskSelection:
    group: DiscoveredTaskGroup | None
    phase: str
    next_check_seconds: int


@dataclass(frozen=True, slots=True)
class AutomaticAccountCheckResult:
    session_id: str
    selection: ScheduledTaskSelection
    generation: int = 0
    snapshot: TaskSnapshot = field(default_factory=TaskSnapshot)
    # -1: produced by a caller that did not capture a monitoring period.
    monitoring_generation: int = -1
    live_status: int | None = None
    error: str = ""
    # Reward claims made by this background check.  The shared account
    # request coordinator serializes them with the watch runtime.
    claim_attempted: int = 0
    claimed_ids: tuple[str, ...] = ()
    claimable_ids: tuple[str, ...] = ()
    event_groups: tuple[DiscoveredTaskGroup, ...] = ()
    checked_on: date | None = None
    timer_minutes: int | float | None = None


def event_reward_groups(groups: Iterable[DiscoveredTaskGroup]) -> tuple[DiscoveredTaskGroup, ...]:
    return tuple(group for group in groups if group.task_ids and event_day_numbers(group.label))


def event_task_labels(groups: Iterable[DiscoveredTaskGroup]) -> dict[str, str]:
    labels: dict[str, list[str]] = {}
    for group in groups:
        for task_id in group.task_ids:
            days = labels.setdefault(task_id, [])
            if group.label not in days:
                days.append(group.label)
    return {task_id: " / ".join(days) for task_id, days in labels.items()}


def event_reward_task_ids(groups: Iterable[DiscoveredTaskGroup]) -> tuple[str, ...]:
    return tuple(event_task_labels(groups))


async def read_event_rewards(
    client, groups: tuple[DiscoveredTaskGroup, ...], *, include_timer: bool = False,
    confirmed_ids: frozenset[str] = frozenset(),
) -> tuple[list[TaskProgress], int | float | None]:
    labels = event_task_labels(groups)
    timer_ids = {group.daily_timer_id for group in groups if group.daily_timer_id}
    timer_id = timer_ids.pop() if include_timer and len(timer_ids) == 1 else ""
    requested = list(labels)
    if timer_id and timer_id not in labels:
        requested.append(timer_id)
    progresses = await client.get_task_progress(requested, allow_missing=True)
    by_id = {task.task_id: task for task in progresses}
    timer = by_id.get(timer_id) if timer_id not in labels else None
    minutes = None
    if timer and timer.limit_value > 0 and 0 <= timer.cur_value <= timer.limit_value:
        minutes = timer.cur_value
    rewards = [by_id[task_id] for task_id in labels if task_id in by_id]
    if confirmed_ids:
        for node in reward_nodes(rewards):
            if node.claim_task_id in confirmed_ids:
                node.progress.status = 3
    return rewards, minutes


def select_scheduled_task_group(
    groups: tuple[DiscoveredTaskGroup, ...],
    *,
    now: datetime,
) -> ScheduledTaskSelection:
    scheduled = [
        group
        for group in groups
        if group.start_at is not None and group.end_at is not None
    ]
    current = min(
        (group for group in scheduled if group.start_at <= now < group.end_at),
        key=lambda group: group.calendar_only,
        default=None,
    )
    if current is not None:
        seconds = max(1, int((current.end_at - now).total_seconds()))
        phase = "calendar" if current.calendar_only else "current"
        return ScheduledTaskSelection(current, phase, min(15 * 60, seconds))

    unscheduled = tuple(
        group for group in groups if group.start_at is None or group.end_at is None
    )
    # An editor's selected DAY tab is only a default for the manual picker.
    if any(group.calendar_only or event_day_numbers(group.label) for group in unscheduled):
        return ScheduledTaskSelection(None, "none", 15 * 60)
    future = min(
        (group for group in scheduled if group.start_at > now),
        key=lambda group: (group.start_at, group.calendar_only),
        default=None,
    )
    if future:
        seconds_to_start = max(
            1,
            int((future.start_at - now).total_seconds()),
        )
        return ScheduledTaskSelection(
            future,
            "future",
            min(60 * 60, seconds_to_start),
        )

    # When every dated group has ended, the page's visual "active" flag may
    # still point at yesterday.  Never let that stale tab drive heartbeats,
    # progress, claims, or adaptive concurrency.
    if scheduled and not unscheduled:
        return ScheduledTaskSelection(None, "expired", 15 * 60)

    active = [group for group in unscheduled if group.active]
    if len(active) == 1:
        return ScheduledTaskSelection(active[0], "current", 15 * 60)
    if len(unscheduled) == 1:
        return ScheduledTaskSelection(unscheduled[0], "current", 15 * 60)
    return ScheduledTaskSelection(None, "none", 15 * 60)


def _has_expected_task_coverage(
    snapshot: TaskSnapshot,
    expected_task_ids: Iterable[str] | None,
) -> bool:
    if snapshot.error or not snapshot.progresses:
        return False
    if expected_task_ids is not None:
        expected = {
            task_id.strip() for task_id in expected_task_ids if task_id.strip()
        }
        returned = [task.task_id for task in snapshot.progresses]
        if len(returned) != len(expected) or set(returned) != expected:
            return False
    return True


def all_tasks_completed(
    snapshot: TaskSnapshot,
    *,
    expected_task_ids: Iterable[str] | None = None,
) -> bool:
    return _has_expected_task_coverage(snapshot, expected_task_ids) and all(
        unit.is_completed for unit in snapshot.reward_units()
    )


def all_watch_progress_finished(
    snapshot: TaskSnapshot,
    *,
    expected_task_ids: Iterable[str] | None = None,
) -> bool:
    """Return whether watching can no longer advance any reward node.

    A node counts once its numeric progress is full or the platform already
    reports it claimed (claimed status stays authoritative when the numeric
    progress lags).  Reward claim state is deliberately not required: claims
    are retried by background monitoring after the watch connections close.
    """

    return _has_expected_task_coverage(snapshot, expected_task_ids) and all(
        unit.is_completed or unit.is_claimed for unit in snapshot.reward_units()
    )


def all_task_rewards_claimed(
    snapshot: TaskSnapshot,
    *,
    expected_task_ids: Iterable[str] | None = None,
) -> bool:
    return _has_expected_task_coverage(snapshot, expected_task_ids) and all(
        unit.is_claimed for unit in snapshot.reward_units()
    )


def claimable_reward_task_ids(snapshot: TaskSnapshot) -> list[str]:
    return [
        unit.claim_task_id for unit in reward_nodes(snapshot.progresses)
        if unit.claim_task_id and unit.progress.is_claimable
    ]


def unique_claim_results(
    results: Iterable[MissionRewardClaimResult],
) -> dict[str, MissionRewardClaimResult | None]:
    indexed = {}
    for item in results:
        key = str(getattr(item, "task_id", "") or "").strip()
        if key:
            indexed[key] = None if key in indexed else item
    return indexed


def confirm_claimed_rewards(
    snapshot: TaskSnapshot, requested: list[str], results: Iterable[MissionRewardClaimResult]
) -> list[str]:
    """Apply only successes identifying exactly one response and one reward node."""
    nodes = {unit.claim_task_id: unit.progress for unit in reward_nodes(snapshot.progresses)}
    received = unique_claim_results(results)
    confirmed = []
    for key in dict.fromkeys(requested):
        unit = nodes.get(key)
        result = received.get(key)
        if key and unit is not None and result is not None and result.success:
            unit.status = 3
            confirmed.append(key)
    return confirmed
