import asyncio
from datetime import date

import pytest

from bilibili_drops_miner.automatic_mining import read_event_rewards
from bilibili_drops_miner.client import BilibiliClient
from bilibili_drops_miner.domain import DiscoveredTaskGroup
from bilibili_drops_miner.gui_parts.account_sessions import AccountWorkspace


@pytest.mark.parametrize("returned,allowed", [
    (["second"], True), ([], True), (["timer"], True),
    (["second", "second"], False), (["second", "foreign"], False),
])
def test_event_read_accepts_unpublished_days_but_rejects_ambiguous_responses(monkeypatch, returned, allowed):
    groups = (DiscoveredTaskGroup("DAY1", ("first",), daily_timer_id="timer"),
              DiscoveredTaskGroup("DAY2", ("second",), daily_timer_id="timer"))

    async def scenario():
        client = BilibiliClient("bili_jct=fixture")

        async def read(_url, params, **_):
            assert params["task_ids"] == "first,second,timer"
            return {"code": 0, "data": {"list": [
                {"task_id": key, "status": 2, "cur_value": 2, "limit": 20} for key in returned
            ]}}

        monkeypatch.setattr(client, "_signed_get_json", read)
        try:
            if allowed:
                rewards, minutes = await read_event_rewards(client, groups, include_timer=True)
                assert [item.task_id for item in rewards] == [key for key in returned if key != "timer"]
                assert minutes == (2 if "timer" in returned else None)
            else:
                with pytest.raises(ValueError, match="任务 ID"):
                    await read_event_rewards(client, groups, include_timer=True)
        finally:
            await client.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("info,still_armed,posts,confirmed", [
    ({"status": 0}, True, ["ready"], True),
    ({"status": "6"}, True, [], True),
    ({"status": 1}, True, [], False),
    ({}, True, [], False),
    ({"status": False}, True, [], False),
    ({"status": 0, "task_id": "another"}, True, [], False),
    ({"status": 0}, False, [], False),
])
def test_claim_requires_matching_server_eligibility_and_current_account(monkeypatch, info, still_armed, posts, confirmed):
    async def scenario():
        client = BilibiliClient("bili_jct=fixture")
        sent = []
        armed = True

        async def eligibility(_url, params, **_):
            nonlocal armed
            assert params["task_id"] == "ready"
            armed = still_armed
            return {"code": 0, "data": info}

        async def receive(_url, _params, body, **_):
            sent.append(body["task_id"])
            return {"code": 0}

        monkeypatch.setattr(client, "_signed_get_json", eligibility)
        monkeypatch.setattr(client, "_signed_post_form_json", receive)
        try:
            results = await client.receive_all_mission_rewards(["ready"], can_claim=lambda: armed)
            assert sent == posts
            assert any(item.success for item in results) == confirmed
        finally:
            await client.close()

    asyncio.run(scenario())


def test_event_receipts_and_timer_belong_to_the_same_account_room_and_day():
    session = AccountWorkspace.temporary_account()
    group = DiscoveredTaskGroup("DAY3", ("task",), daily_timer_id="timer")
    session.event_groups = (group,)
    today = date(2026, 12, 4)
    session.observe_event_timer(today, 30)
    session.event_claimed_ids = frozenset(["earned"])
    assert session.confirmed_event_rewards((group,), today) == {"earned"}
    assert not session.confirmed_event_rewards((), today)
    assert not session.confirmed_event_rewards((group,), date(2026, 12, 5))
    session.bump_configuration_generation()
    session.observe_event_timer(today, 35)
    assert not session.event_timer_advancing and not session.confirmed_event_rewards((group,), today)
