import pytest

from bilibili_drops_miner.utils import (
    extract_room_id_from_live_url,
    parse_notification_urls,
    parse_room_ids,
    parse_task_ids,
)


def test_room_ids_accept_urls_and_deduplicate() -> None:
    assert parse_room_ids(
        "23612045,https://live.bilibili.com/23612045,1017"
    ) == [23612045, 1017]


def test_room_url_parser_agrees_across_entry_points():
    pasted = "https://LIVE.BILIBILI.COM/blanc/1024?from=test"
    assert parse_room_ids(pasted) == [1024]
    assert extract_room_id_from_live_url(pasted) == 1024
    for invalid in ("https://notlive.bilibili.com/42", "https://live.bilibili.com/42px"):
        assert extract_room_id_from_live_url(invalid) is None
        with pytest.raises(ValueError):
            parse_room_ids(invalid)


def test_task_ids_decode_url_and_deduplicate() -> None:
    assert parse_task_ids(
        "https://api.bilibili.com/x/task/totalv2?task_ids=a%2Cb%2Ca&csrf=x"
    ) == ["a", "b"]


def test_empty_task_query_and_url_fragment_are_not_ids():
    assert parse_task_ids("https://example.test/page?task_ids=&x=1") == []
    assert parse_task_ids("?task_ids=one%2Ctwo#details") == ["one", "two"]


def test_notification_urls_have_dedicated_parser() -> None:
    assert parse_notification_urls("gotifys://host/token\ngotifys://host/token,schan://key") == [
        "gotifys://host/token",
        "schan://key",
    ]
