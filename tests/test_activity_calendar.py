import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from bilibili_drops_miner.automatic_mining import select_scheduled_task_group
from bilibili_drops_miner.task_discovery import TaskDiscoveryService
from bilibili_drops_miner.utils import extract_bili_live_task_groups


def component(name, props=None, *children):
    return {"name": name, "props": props or {}, "slots": [{"children": list(children)}]}


def activity_page(period, labels=("DAY1-2", "DAY3", "DAY4", "DAY5"), *, title="2026赛事", hours=None):
    panels = []
    for label in labels:
        task = component("EraTasklistPc", {"tasklist": [{"taskId": label}]})
        details = [component("EvaText", {"content": hours[label]})] if hours and label in hours else []
        panels.append(component("EvaTabs.Panel", {
            "id": label, "tabItem": {"tabItemProps": {"textContent": {"content": label}}},
        }, task, *details))
    timer = component("EraTasklistPc", {"tasklist": [{"taskId": "timer", "taskName": "计时器", "periodType": 1}]})
    tabs = component("EvaTabs", {"activatedTabPanelId": labels[0]}, *panels)
    root = component("EvaPage", {}, component("EvaText", {"content": period}), timer, tabs)
    return (
        "<script>window.__BILIACT_PAGEINFO__=" + json.dumps({"title": title})
        + ";window.__BILIACT_EVAPAGEDATA__=" + json.dumps({"layerTree": [root]}) + ";</script>"
    )


def select(page, when):
    groups = TaskDiscoveryService.groups_from_data(extract_bili_live_task_groups(page))
    return select_scheduled_task_group(groups, now=datetime.fromisoformat(when))


@pytest.mark.parametrize(("when", "label", "phase"), [
    ("2026-12-01T23:59:59+08:00", "DAY1-2", "future"),
    ("2026-12-02T00:00:00+08:00", "DAY1-2", "calendar"),
    ("2026-12-04T00:59:59+09:00", "DAY1-2", "calendar"),
    ("2026-12-03T16:00:00+00:00", "DAY3", "calendar"),
    ("2026-12-04T17:40:00+08:00", "DAY3", "calendar"),
    ("2026-12-05T00:00:00+08:00", "DAY4", "calendar"),
    ("2026-12-06T23:59:59+08:00", "DAY5", "calendar"),
    ("2026-12-07T00:00:00+08:00", None, "expired"),
    ("2027-12-04T17:40:00+08:00", None, "expired"),
])
def test_calendar_uses_event_year_shanghai_midnight_and_inclusive_last_day(when, label, phase):
    selected = select(activity_page("本次活动时间为12月02日-12月06日 直播时间内"), when)
    assert selected.phase == phase
    assert (selected.group.label if selected.group else None) == label


def test_new_year_and_explicit_year_without_a_page_title():
    page = activity_page("活动时间：2026年12月30日至1月3日", title="")
    result = select(page, "2027-01-01T09:00:00+08:00")
    assert result.group.label == "DAY3"
    assert result.group.end_at == datetime(2027, 1, 2, tzinfo=ZoneInfo("Asia/Shanghai"))


def test_explicit_panel_hours_take_priority_over_an_overlapping_calendar_day():
    page = activity_page("活动时间：12月02日-12月06日", hours={
        "DAY3": "2026年12月3日 20:00-2026年12月4日 17:30",
    })
    selected = select(page, "2026-12-03T21:15:00+08:00")
    assert (selected.group.label, selected.phase) == ("DAY3", "current")


@pytest.mark.parametrize(("period", "title"), [
    ("本次活动时间为12月02日-12月06日", ""),
    ("奖励领取时间为12月02日-12月06日", "2026赛事"),
    ("活动时间为2月30日-3月4日", "2026赛事"),
    ("活动时间为12月02日-12月06日，活动时间为8月01日-8月05日", "2026赛事"),
])
def test_unknown_or_conflicting_calendar_does_not_silently_select_previous_day(period, title):
    selection = select(activity_page(period, title=title), "2026-12-04T17:40:00+08:00")
    assert selection.group is None and selection.phase == "none"


@pytest.mark.parametrize(("period", "labels"), [
    ("活动时间：12月2日至12月12日", ("DAY1-2", "DAY3", "DAY4", "DAY5")),
    ("活动时间：12月2日至12月6日", ("DAY1-3", "DAY3", "DAY4", "DAY5")),
    ("活动时间：12月2日至12月4日", ("DAY1-2", "DAY4")),
])
def test_rest_days_overlap_and_out_of_range_tabs_require_manual_choice(period, labels):
    assert select(activity_page(period, labels), "2026-12-04T12:00:00+08:00").phase == "none"


def test_flat_reference_format_uses_published_range_and_day_labels():
    state = {
        "EvaText": [{"content": "活动时间：2026年7月31日至8月1日"}],
        "EvaTabs": [{"activatedTabPanelId": "one"}],
        "EvaTabs.Panel": [
            {"id": key, "tabItem": {"tabItemProps": {"textContent": {"content": label}}}}
            for key, label in [("one", "DAY 1"), ("two", "DAY 2观赛奖励")]
        ],
        "EraTasklistPc": [
            {"tasklist": [{"taskId": "timer", "taskName": "计时器", "periodType": "1"}]},
            *[{"tasklist": [{"taskId": key}]} for key in ["one", "two"]],
        ],
    }
    page = '<script>window.__initialState=' + json.dumps(state) + ';</script>'
    selection = select(page, "2026-08-01T00:00:00+08:00")
    assert selection.phase == "calendar" and selection.group.task_ids == ("two",)
    assert selection.group.daily_timer_id == "timer"


def test_timer_is_available_even_with_undated_reward_tabs_and_never_becomes_a_reward():
    raw = extract_bili_live_task_groups(activity_page("", title=""))
    groups = TaskDiscoveryService.groups_from_data(raw)
    assert [g.label for g in groups] == ["DAY1-2", "DAY3", "DAY4", "DAY5"]
    assert all(g.daily_timer_id == "timer" and "timer" not in g.task_ids for g in groups)
