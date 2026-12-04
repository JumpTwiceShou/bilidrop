import pytest

from bilibili_drops_miner.client_parts.tasks import parse_task_progress_payload
from bilibili_drops_miner.gui_parts.task_presenter import progress_percent


@pytest.mark.parametrize("invalid", [None, "NaN", float("inf"), "-Infinity", 10**400])
def test_unusable_numbers_cannot_complete_a_task_or_break_rendering(invalid):
    row, = parse_task_progress_payload({
        "code": 0, "data": [{"task_id": "a", "status": invalid, "cur_value": invalid, "limit": 5}]
    })
    assert row.status == row.cur_value == 0
    assert not row.is_completed
    assert progress_percent(invalid, 5) == 0
    assert progress_percent(1e300, 1e-300) == 100


@pytest.mark.parametrize("encode", [int, str])
def test_large_adjacent_integer_counters_remain_distinct(encode):
    task, = parse_task_progress_payload({"code": 0, "data": [{
        "task_id": "daily", "cur_value": encode(2**53), "limit": encode(2**53 + 1),
    }]})
    assert task.limit_value - task.cur_value == 1
    assert not task.is_completed
    assert progress_percent(2**60, 2**60 + 1) == 99


def test_indicator_zero_and_explicit_zero_reward_count_are_authoritative():
    row, = parse_task_progress_payload({"code": 0, "data": {"list": {
        "task_id": "one", "cur_value": 100, "limit": 100,
        "indicators": [{"type": "watch", "current": 0, "limit": 100}],
        "check_points": [{"sid": "node", "count": 0, "award": {"count": 3}}],
    }}})
    assert row.cur_value == row.check_points[0].award_count == 0
    assert not row.is_completed


def test_progress_parser_keeps_every_task_and_nested_reward_node() -> None:
    payload = {
        "code": 0,
        "data": {
            "list": [
                {
                    "task_id": "daily",
                    "task_name": "观看直播",
                    "cur_value": 120,
                    "limit": 240,
                    "check_points": [
                        {
                            "ztasksid": "node-60",
                            "task_desc": "观看60分钟",
                            "status": 6,
                            "cur_value": 120,
                            "limit": 60,
                            "award": {"name": "头像框", "count": 1},
                        },
                        {
                            "ztasksid": "node-120",
                            "task_desc": "观看120分钟",
                            "status": 3,
                            "cur_value": 120,
                            "limit": 120,
                            "reward_info": {"award_name": "喷漆", "num": 2},
                        },
                    ],
                },
                {
                    "task_id": "share",
                    "task_name": "分享直播间",
                    "cur_value": 0,
                    "limit": 1,
                },
            ]
        },
    }

    progresses = parse_task_progress_payload(payload)

    assert [task.task_id for task in progresses] == ["daily", "share"]
    assert [point.sid for point in progresses[0].check_points] == [
        "node-60",
        "node-120",
    ]
    assert progresses[0].check_points[0].award_name == "头像框"
    assert progresses[0].check_points[1].award_count == 2
