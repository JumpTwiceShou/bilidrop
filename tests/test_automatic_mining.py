from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from bilibili_drops_miner.automatic_mining import (
    all_task_rewards_claimed,
    all_tasks_completed,
    claimable_reward_task_ids,
    confirm_claimed_rewards,
    select_scheduled_task_group,
)
from bilibili_drops_miner.client_parts.models import (
    TaskCheckpointProgress,
    TaskProgress,
)
from bilibili_drops_miner.domain import (
    DiscoveredTaskGroup,
    TaskSnapshot,
)


SHANGHAI = ZoneInfo("Asia/Shanghai")


def _group(
    label: str,
    start: tuple[int, int, int, int, int],
    end: tuple[int, int, int, int, int],
) -> DiscoveredTaskGroup:
    return DiscoveredTaskGroup(
        label,
        (label,),
        start_at=datetime(*start, tzinfo=SHANGHAI),
        end_at=datetime(*end, tzinfo=SHANGHAI),
    )


def test_claim_confirmation_requires_unique_requested_node_and_response():
    points = [
        TaskCheckpointProgress(key, key, status, current, 1)
        for key, status, current in [
            ("ok", 2, 1), ("duplicate", 2, 1), ("duplicate", 1, 0),
            ("repeated", 2, 1), ("failed", 2, 1), ("unrequested", 2, 1),
        ]
    ]
    snapshot = TaskSnapshot(progresses=(TaskProgress("task", "task", 2, 1, 1, points),))
    assert claimable_reward_task_ids(snapshot) == ["ok", "repeated", "failed", "unrequested"]
    results = [
        SimpleNamespace(task_id=key, success=key != "failed")
        for key in ("unknown", "duplicate", "repeated", "failed", "ok", "unrequested", "repeated")
    ]
    assert confirm_claimed_rewards(
        snapshot, ["ok", "ok", "duplicate", "repeated", "failed"], results
    ) == ["ok"]
    assert [point.status for point in points] == [3, 2, 1, 2, 2, 2]


def test_current_day_wins_over_future_groups() -> None:
    day1 = _group(
        "day1",
        (2026, 7, 29, 17, 30),
        (2026, 7, 30, 17, 0),
    )
    day2 = _group(
        "day2",
        (2026, 7, 30, 17, 30),
        (2026, 7, 31, 17, 0),
    )

    selected = select_scheduled_task_group(
        (day1, day2),
        now=datetime(2026, 7, 29, 21, 0, tzinfo=SHANGHAI),
    )

    assert selected.group == day1
    assert selected.phase == "current"
    assert selected.next_check_seconds == 15 * 60


def test_future_group_polls_hourly_but_wakes_at_start() -> None:
    future = _group(
        "day2",
        (2026, 7, 30, 17, 30),
        (2026, 7, 31, 17, 0),
    )
    far = select_scheduled_task_group(
        (future,),
        now=datetime(2026, 7, 30, 12, 0, tzinfo=SHANGHAI),
    )
    near = select_scheduled_task_group(
        (future,),
        now=datetime(2026, 7, 30, 17, 25, tzinfo=SHANGHAI),
    )

    assert far.next_check_seconds == 60 * 60
    assert near.next_check_seconds == 5 * 60


def test_expired_active_group_never_drives_automatic_mining() -> None:
    expired = DiscoveredTaskGroup(
        "yesterday",
        ("old-task",),
        active=True,
        start_at=datetime(2026, 7, 29, 17, 30, tzinfo=SHANGHAI),
        end_at=datetime(2026, 7, 30, 17, 0, tzinfo=SHANGHAI),
    )

    selected = select_scheduled_task_group(
        (expired,),
        now=datetime(2026, 7, 30, 17, 15, tzinfo=SHANGHAI),
    )

    assert selected.group is None
    assert selected.phase == "expired"


def test_all_reward_nodes_must_be_complete_before_stopping_heartbeats() -> None:
    task = TaskProgress(
        "daily",
        "观看直播",
        1,
        181,
        300,
        check_points=[
            TaskCheckpointProgress("60", "60分钟", 3, 181, 60),
            TaskCheckpointProgress("120", "120分钟", 3, 181, 120),
            TaskCheckpointProgress("180", "180分钟", 2, 181, 180),
            TaskCheckpointProgress("240", "240分钟", 1, 181, 240),
        ],
    )
    assert not all_tasks_completed(TaskSnapshot(progresses=(task,)))

    task.cur_value = 240
    task.check_points[-1].cur_value = 240
    task.check_points[-1].status = 2
    assert all_tasks_completed(TaskSnapshot(progresses=(task,)))
    assert claimable_reward_task_ids(TaskSnapshot(progresses=(task,))) == [
        "180",
        "240",
    ]
    assert not all_task_rewards_claimed(TaskSnapshot(progresses=(task,)))

    for point in task.check_points:
        point.status = 3
    assert all_task_rewards_claimed(TaskSnapshot(progresses=(task,)))


@pytest.mark.parametrize("claimed_status", [3, 6])
@pytest.mark.parametrize("checkpoint", [False, True])
def test_claimed_reward_status_remains_authoritative_when_numeric_progress_lags(
    claimed_status, checkpoint
) -> None:
    task = TaskProgress("daily", "task", claimed_status, 1, 60)
    if checkpoint:
        task.check_points = [
            TaskCheckpointProgress("node", "reward", claimed_status, 1, 60)
        ]
    snapshot = TaskSnapshot(progresses=(task,))
    assert not all_tasks_completed(snapshot)
    assert all_task_rewards_claimed(snapshot)
    assert all_task_rewards_claimed(snapshot, expected_task_ids=("daily",))


def test_watch_progress_finishes_without_requiring_claims() -> None:
    from bilibili_drops_miner.automatic_mining import all_watch_progress_finished

    task = TaskProgress(
        "daily",
        "观看直播",
        1,
        240,
        240,
        check_points=[
            TaskCheckpointProgress("60", "60分钟", 3, 240, 60),
            TaskCheckpointProgress("240", "240分钟", 2, 240, 240),
        ],
    )
    snapshot = TaskSnapshot(progresses=(task,))
    assert all_watch_progress_finished(snapshot, expected_task_ids=("daily",))
    assert not all_task_rewards_claimed(snapshot)
    assert not all_watch_progress_finished(snapshot, expected_task_ids=("other",))

    # Claimed status counts as finished even when numeric progress lags.
    lagging = TaskProgress("lag", "task", 3, 10, 60)
    assert all_watch_progress_finished(TaskSnapshot(progresses=(lagging,)))

    task.check_points[-1].cur_value = 200
    task.check_points[-1].status = 1
    assert not all_watch_progress_finished(snapshot)
