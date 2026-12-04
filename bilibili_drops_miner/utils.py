from __future__ import annotations

import json
import re
from collections.abc import Iterable
from datetime import datetime
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import pyjson5

from bilibili_drops_miner.activity_calendar import apply_calendar_windows, event_day_numbers

COOKIE_PATTERN = re.compile(r"\s*([^=;\s]+)\s*=\s*([^;]*)")
LIVE_ROOM_URL = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:https?://)?live\.bilibili\.com/(?:blanc/)?([0-9]+)(?![\w-])",
    re.IGNORECASE,
)
ACTIVITY_WINDOW_PATTERN = re.compile(
    r"(\d{4})年(\d{1,2})月(\d{1,2})日\s*"
    r"(\d{1,2})[：:](\d{2})\s*[-—~～至]+\s*"
    r"(\d{4})年(\d{1,2})月(\d{1,2})日\s*"
    r"(\d{1,2})[：:](\d{2})"
)


def extract_room_id_from_live_url(text: str) -> int | None:
    for match in LIVE_ROOM_URL.finditer(text or ""):
        try:
            room_id = int(match[1])
        except ValueError:
            continue
        if room_id > 0:
            return room_id
    return None


def parse_room_ids(raw: str) -> list[int]:
    room_ids: list[int] = []
    for token in raw.replace("\n", ",").split(","):
        cleaned = token.strip()
        if not cleaned:
            continue
        match = LIVE_ROOM_URL.search(cleaned)
        if match:
            cleaned = match.group(1)
        if not cleaned.isdigit():
            raise ValueError(f"房间号格式错误: {cleaned}")
        room_id = int(cleaned)
        if room_id <= 0:
            raise ValueError(f"房间号必须大于 0: {cleaned}")
        room_ids.append(room_id)
    return list(dict.fromkeys(room_ids))


def parse_task_ids(raw: str) -> list[str]:
    # 1. 尝试从粘贴的 URL/参数中提取 task_ids 的值
    #    匹配开头、? 或 & 之后的 task_ids=...（直到下一个 & 或结束）
    match = re.search(r"(?:^|[?&])task_ids=([^&#]*)", raw)
    if match:
        raw = unquote(match.group(1))  # 只保留并解码逗号分隔的 ID 列表部分
    # 2. 原有逻辑：统一分隔符并逐项清洗
    task_ids: list[str] = []
    for token in raw.replace("\n", ",").split(","):
        cleaned = token.strip()
        if not cleaned:
            continue
        # 3. 二次防护：如果 token 还包含 &，截断取前半部分
        if '&' in cleaned:
            cleaned = cleaned.split('&', 1)[0].strip()
        if cleaned:
            task_ids.append(cleaned)
    return list(dict.fromkeys(task_ids))


def parse_notification_urls(raw: str) -> list[str]:
    """Parse the GUI/CLI notification list without applying task-id semantics."""
    tokens = (token.strip() for token in raw.replace("\n", ",").split(","))
    return list(dict.fromkeys(filter(None, tokens)))


_JSON_DECODER = json.JSONDecoder()
_SCRIPT_OPEN = re.compile(r"<script\b[^>]*>", re.IGNORECASE)
_SCRIPT_END = re.compile(r"</script\b", re.IGNORECASE)
_JS_COMMENT = r"//[^\r\n\u2028\u2029]*|/\*[\s\S]*?\*/"
_JS_QUOTED = r''''[^'\\]*(?:\\[\s\S][^'\\]*)*'|"[^"\\]*(?:\\[\s\S][^"\\]*)*"'''
_JS_TEMPLATE = r"`[^`\\]*(?:\\[\s\S][^`\\]*)*`"
_JS_IGNORED = f"{_JS_QUOTED}|{_JS_COMMENT}|{_JS_TEMPLATE}"
_JS_TRIVIA = re.compile(rf"(?:\s+|{_JS_COMMENT})*")
_JS_TOKENS = re.compile(_JS_IGNORED + r"|(?<![\w$\\])(?P<literal>![01]|undefined)(?![\w$\\])")
_JS_VALUES = {"!0": "true", "!1": "false", "undefined": "null"}


def _normalize_javascript_literals(source: str) -> str:
    def replace(match: re.Match) -> str:
        literal = match["literal"]
        if literal is None:
            return match[0]
        if literal == "undefined":
            # An unquoted property named undefined is a valid JSON5 key.
            next_token = _JS_TRIVIA.match(source, match.end()).end()
            if source.startswith(":", next_token):
                return literal
        return _JS_VALUES[literal]

    return _JS_TOKENS.sub(replace, source)


def _script_bounds(raw: str):
    opening = _SCRIPT_OPEN.search(raw)
    if opening is None:  # The browser can also return bare inline JavaScript.
        yield 0, len(raw)
    while opening is not None:
        end = _SCRIPT_END.search(raw, opening.end())
        yield opening.end(), end.start() if end else len(raw)
        opening = _SCRIPT_OPEN.search(raw, end.end()) if end else None


def _extract_json_object_for_variable(raw: str, variable: str) -> dict:
    if variable not in raw:
        raise ValueError(f"未找到对象赋值: {variable}")
    tokens = re.compile(
        rf"{_JS_IGNORED}|(?P<assignment>(?<![\w$.]){re.escape(variable)}{_JS_TRIVIA.pattern}=(?![=>]))"
    )
    for begin, end in _script_bounds(raw):
        if raw.find(variable, begin, end) < 0:
            continue
        for token in tokens.finditer(raw, begin, end):
            if not token.lastgroup:
                continue
            start = _JS_TRIVIA.match(raw, token.end(), end).end()
            while start < end and raw[start] == "(":
                start = _JS_TRIVIA.match(raw, start + 1, end).end()
            if start >= end or raw[start] != "{":
                continue
            try:
                value, consumed = _JSON_DECODER.raw_decode(raw, start)
                if consumed <= end:
                    return value
            except (ValueError, RecursionError):
                pass

            source = raw[start:end]
            if "!" in source or "undefined" in source:
                source = _normalize_javascript_literals(source)
            try:
                return pyjson5.decode(source, some=True, maxdepth=256)
            except (pyjson5.Json5DecoderException, RecursionError):
                continue
    raise ValueError(f"未找到可解析的对象赋值: {variable}")


def _task_group_position(position_boxes: list, index: int) -> tuple[float, float] | None:
    if not 0 <= index < len(position_boxes):
        return None
    position_box = position_boxes[index]
    if not isinstance(position_box, dict):
        return None
    left = position_box.get("left")
    top = position_box.get("top")
    if not isinstance(left, (int, float)) or not isinstance(top, (int, float)):
        return None
    return float(left), float(top)


def _is_same_panel_column(
    prev_position: tuple[float, float] | None,
    cur_position: tuple[float, float] | None,
) -> bool:
    if prev_position is None or cur_position is None:
        return False

    prev_left, prev_top = prev_position
    cur_left, cur_top = cur_position
    return abs(prev_top - cur_top) <= 10 and abs(prev_left - cur_left) >= 200


def _partition_task_group_indexes(
    task_groups: list,
    panels: list,
    position_boxes: list,
) -> list[list[int]]:
    if not panels:
        return []
    if len(task_groups) <= len(panels):
        return [[index] for index in range(len(task_groups))]

    blocks: list[list[int]] = []
    for index in range(len(task_groups)):
        prev_position = _task_group_position(position_boxes, index - 1)
        cur_position = _task_group_position(position_boxes, index)
        if blocks and _is_same_panel_column(prev_position, cur_position):
            blocks[-1].append(index)
            continue
        blocks.append([index])

    if len(blocks) == len(panels):
        return blocks

    # 页面状态缺少明确的父子关系时，保底按顺序分配：
    # 前面的标签页各取一组，最后一个标签页合并剩余任务列表，避免漏掉多列任务。
    partitioned = [[index] for index in range(min(len(panels) - 1, len(task_groups)))]
    remaining_start = len(partitioned)
    if remaining_start < len(task_groups):
        partitioned.append(list(range(remaining_start, len(task_groups))))
    return partitioned


def _extract_task_ids_from_task_group(
    task_group: dict, seen: set[str], *, skip_timer: bool = False,
) -> list[str]:
    task_ids: list[str] = []
    tasks = task_group.get("tasklist")
    if not isinstance(tasks, list):
        return task_ids
    for task in tasks:
        if not isinstance(task, dict):
            continue
        if skip_timer and task.get("taskName") == "计时器":
            continue
        task_id = str(task.get("taskId") or "").strip()
        if not task_id or task_id in seen:
            continue
        seen.add(task_id)
        task_ids.append(task_id)
    return task_ids


def _daily_timer_id(task_groups: Iterable[dict]) -> str:
    ids = {
        str(task["taskId"]).strip()
        for group in task_groups
        if isinstance(group.get("tasklist"), list)
        for task in group["tasklist"]
        if isinstance(task, dict) and task.get("taskId") and task.get("taskName") == "计时器"
        and (str(task.get("periodType")) == "1" or "每日" in str(task.get("taskDes") or ""))
    }
    return ids.pop() if len(ids) == 1 else ""


def _component_props(component: dict) -> dict:
    props = component.get("props")
    return props if isinstance(props, dict) else {}


def _component_children(component: dict) -> list[dict]:
    children: list[dict] = []
    slots = component.get("slots")
    if not isinstance(slots, list):
        return children
    for slot in slots:
        if not isinstance(slot, dict):
            continue
        slot_children = slot.get("children")
        if not isinstance(slot_children, list):
            continue
        children.extend(
            child for child in slot_children if isinstance(child, dict)
        )
    return children


def _walk_components(value, *, stop_at_tabs: bool = False) -> Iterable[dict]:
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, list):
            pending.extend(reversed(item))
        elif isinstance(item, dict):
            name = item.get("name")
            if stop_at_tabs and name == "EvaTabs":
                continue
            if isinstance(name, str):
                yield item
            pending.extend(reversed(_component_children(item)))


def _normalize_activity_text(value: str) -> str:
    text = value.strip()
    candidates = [text]
    for source_encoding in ("latin1", "cp949"):
        try:
            candidates.append(text.encode(source_encoding).decode("gb18030"))
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue

    def score(candidate: str) -> tuple[int, int]:
        cjk_count = sum("\u4e00" <= char <= "\u9fff" for char in candidate)
        replacement_count = candidate.count("\ufffd")
        return cjk_count, -replacement_count

    return max(candidates, key=score)


def _panel_label(props: dict, fallback: str) -> str:
    tab_item = props.get("tabItem")
    if isinstance(tab_item, dict):
        for key in ("tabItemProps", "activatedTabItemProps"):
            item = tab_item.get(key)
            text = item.get("textContent") if isinstance(item, dict) else None
            if isinstance(text, dict) and (label := str(text.get("content") or "").strip()):
                return _normalize_activity_text(label)
    return fallback


def _task_ids_from_components(components: Iterable[dict], *, skip_timer: bool = False) -> list[str]:
    task_ids: list[str] = []
    seen: set[str] = set()
    for component in components:
        if component.get("name") != "EraTasklistPc":
            continue
        task_ids.extend(
            _extract_task_ids_from_task_group(_component_props(component), seen, skip_timer=skip_timer)
        )
    return task_ids


def parse_activity_time_window(
    text: str,
) -> tuple[datetime, datetime] | None:
    match = ACTIVITY_WINDOW_PATTERN.search(str(text or ""))
    if match is None:
        return None
    values = [int(value) for value in match.groups()]
    timezone = ZoneInfo("Asia/Shanghai")
    try:
        start_at = datetime(*values[:5], tzinfo=timezone)
        end_at = datetime(*values[5:], tzinfo=timezone)
    except ValueError:
        return None
    if end_at <= start_at:
        return None
    return start_at, end_at


def _component_texts(props: dict) -> Iterable[str]:
    for key in ("content", "text", "textContent"):
        text = props.get(key)
        if isinstance(text, dict):
            text = text.get("content")
        if isinstance(text, str):
            yield text


def _panel_time_window(components: Iterable[dict]) -> tuple[datetime, datetime] | None:
    for component in components:
        for text in _component_texts(_component_props(component)):
            if window := parse_activity_time_window(text):
                return window
    return None


def _date_event_tabs(groups: list[dict[str, object]], text_props: Iterable[dict], page_html: str) -> None:
    if not any(
        not group.get("start_at") and event_day_numbers(str(group["label"]))
        for group in groups
    ):
        return
    texts = [text for props in text_props for text in _component_texts(props)]
    if not texts:
        return
    try:
        info = _extract_json_object_for_variable(page_html, "window.__BILIACT_PAGEINFO__")
    except ValueError:
        info = {}
    apply_calendar_windows(groups, texts, str(info.get("title") or ""))


def _extract_nested_eva_task_groups(state: dict, page_html: str) -> list[dict[str, object]]:
    roots = state.get("layerTree")
    if not isinstance(roots, list):
        roots = [state]

    groups: list[dict[str, object]] = []
    consumed_task_components: set[int] = set()
    all_components = list(_walk_components(roots))
    for tabs in (item for item in all_components if item.get("name") == "EvaTabs"):
        active_panel_id = str(
            _component_props(tabs).get("activatedTabPanelId") or ""
        )
        panels = [
            item
            for item in _component_children(tabs)
            if item.get("name") == "EvaTabs.Panel"
        ]
        for index, panel in enumerate(panels, start=1):
            components = list(_walk_components(panel, stop_at_tabs=True))
            task_components = [
                item
                for item in components
                if item.get("name") == "EraTasklistPc"
            ]
            label = _panel_label(_component_props(panel), f"任务组 {index}")
            task_ids = _task_ids_from_components(task_components, skip_timer=bool(event_day_numbers(label)))
            consumed_task_components.update(id(item) for item in task_components)
            if not task_ids:
                continue
            panel_id = str(_component_props(panel).get("id") or "")
            group: dict[str, object] = {
                "label": label,
                "task_ids": task_ids,
                "active": bool(panel_id and panel_id == active_panel_id),
            }
            time_window = _panel_time_window(components)
            if time_window is not None:
                group["start_at"] = time_window[0].isoformat()
                group["end_at"] = time_window[1].isoformat()
            groups.append(group)

    _date_event_tabs(groups, (
        _component_props(item) for item in _walk_components(roots, stop_at_tabs=True)
        if item.get("name") == "EvaText"
    ), page_html)
    orphan_components = [
        item
        for item in all_components
        if item.get("name") == "EraTasklistPc"
        and id(item) not in consumed_task_components
    ]
    day_groups = [group for group in groups if event_day_numbers(str(group["label"]))]
    if day_groups:
        timer = _daily_timer_id(_component_props(item) for item in all_components if item.get("name") == "EraTasklistPc")
        if timer and not any(timer in group["task_ids"] for group in groups):
            for group in day_groups:
                group["daily_timer_id"] = timer
    orphan_task_ids = _task_ids_from_components(orphan_components, skip_timer=bool(day_groups))
    if orphan_task_ids:
        groups.append(
            {
                "label": "当前任务",
                "task_ids": orphan_task_ids,
                "active": not groups,
            }
        )
    return groups


def extract_bili_live_task_groups(page_html: str) -> list[dict[str, object]]:
    try:
        eva_state = _extract_json_object_for_variable(
            page_html,
            "window.__BILIACT_EVAPAGEDATA__",
        )
        groups = _extract_nested_eva_task_groups(eva_state, page_html)
        if groups:
            return groups
    except ValueError:
        pass

    try:
        state = _extract_json_object_for_variable(
            page_html,
            "window.__initialState",
        )
    except ValueError:
        return []

    task_groups = state.get("EraTasklistPc") or []
    position_boxes = state.get("EvaPositionBox") or []
    panels = state.get("EvaTabs.Panel") or []
    tabs = state.get("EvaTabs") or []
    if not isinstance(task_groups, list) or not isinstance(panels, list):
        return []
    if not isinstance(position_boxes, list):
        position_boxes = []

    active_panel_id = ""
    if isinstance(tabs, list) and tabs and isinstance(tabs[0], dict):
        active_panel_id = str(tabs[0].get("activatedTabPanelId") or "")

    groups: list[dict[str, object]] = []
    has_day_tabs = any(isinstance(panel, dict) and event_day_numbers(_panel_label(panel, "")) for panel in panels)
    timer = ""
    if has_day_tabs:
        timer = _daily_timer_id(item for item in task_groups if isinstance(item, dict))
        # A standalone timer occupies a layout slot, but belongs to no reward tab.
        included = [
            i for i, item in enumerate(task_groups)
            if not (isinstance(item, dict) and isinstance(item.get("tasklist"), list) and item["tasklist"] and all(
                isinstance(task, dict) and task.get("taskName") == "计时器" for task in item["tasklist"]
            ))
        ]
        task_groups = [task_groups[i] for i in included]
        position_boxes = [position_boxes[i] if i < len(position_boxes) else None for i in included]
    task_group_indexes_by_panel = _partition_task_group_indexes(
        task_groups,
        panels,
        position_boxes,
    )
    for index, panel in enumerate(panels):
        if not isinstance(panel, dict) or index >= len(task_group_indexes_by_panel):
            continue

        label = _panel_label(panel, f"任务组 {index + 1}")
        panel_id = str(panel.get("id") or "")

        task_ids: list[str] = []
        seen: set[str] = set()
        for task_group_index in task_group_indexes_by_panel[index]:
            if task_group_index >= len(task_groups):
                continue
            task_group = task_groups[task_group_index]
            if not isinstance(task_group, dict):
                continue
            task_ids.extend(_extract_task_ids_from_task_group(task_group, seen, skip_timer=has_day_tabs))

        if not task_ids:
            continue

        groups.append(
            {
                "label": label,
                "task_ids": task_ids,
                "active": bool(panel_id and panel_id == active_panel_id),
            }
        )

    text_props = state.get("EvaText")
    if timer and not any(timer in group["task_ids"] for group in groups):
        for group in groups:
            if event_day_numbers(str(group["label"])):
                group["daily_timer_id"] = timer
    if isinstance(text_props, list):
        _date_event_tabs(groups, (item for item in text_props if isinstance(item, dict)), page_html)
    return groups


def parse_cookie(cookie_text: str) -> dict[str, str]:
    return dict(COOKIE_PATTERN.findall(cookie_text))


def get_cookie_value(cookie_text: str, key: str) -> str:
    return parse_cookie(cookie_text).get(key, "")


def join_cookie(cookie_map: dict[str, str]) -> str:
    return "; ".join(f"{key}={value}" for key, value in cookie_map.items())
