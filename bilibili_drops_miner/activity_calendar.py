"""Calendar dates published by an activity with numbered event-day tabs."""

import re
from collections.abc import Iterable
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo


_DAY_LABEL = re.compile(
    r"DAY\s*([1-9][0-9]?)(?:\s*[-–—~～至]\s*(?:DAY\s*)?([1-9][0-9]?))?"
    r"\s*(?:观赛奖励|直播奖励|掉宝奖励|奖励)?", re.IGNORECASE,
)
_EVENT_PERIOD = re.compile(
    r"(?:活动|赛事)(?:时间|日期)\s*(?:为|是)?\s*[:：]?\s*"
    r"(?:(20[0-9]{2})年)?(\d{1,2})月(\d{1,2})日\s*[-–—~～至到]\s*"
    r"(?:(20[0-9]{2})年)?(?:(\d{1,2})月)?(\d{1,2})日"
)


def event_day_numbers(label: str) -> tuple[int, int] | None:
    match = _DAY_LABEL.fullmatch(label.strip())
    if not match:
        return None
    first = int(match[1])
    last = int(match[2] or first)
    return (first, last) if last >= first else None


def apply_calendar_windows(
    groups: list[dict[str, object]], texts: Iterable[str], page_title: str,
) -> None:
    """Use the published event year, including for archived and year-crossing pages."""
    title_years = set(re.findall(r"(?<!\d)(20[0-9]{2})(?!\d)", page_title))
    title_year = title_years.pop() if len(title_years) == 1 else None
    timezone = ZoneInfo("Asia/Shanghai")
    periods = set()
    for text in texts:
        for match in _EVENT_PERIOD.finditer(text):
            year1, month1, day1, year2, month2, day2 = match.groups()
            start_month = int(month1)
            end_month = int(month2 or month1)
            crosses_year = end_month < start_month
            if year1:
                start_year = int(year1)
            elif year2:
                start_year = int(year2) - crosses_year
            elif title_year:
                start_year = int(title_year)
            else:
                return
            end_year = int(year2 or start_year + crosses_year)
            try:
                first_day = datetime(start_year, start_month, int(day1), tzinfo=timezone)
                last_day = datetime(end_year, end_month, int(day2), tzinfo=timezone)
            except ValueError:
                return
            if last_day < first_day:
                return
            periods.add((first_day, last_day))
    if len(periods) != 1:
        return

    first_day, last_day = periods.pop()
    day_count = (last_day - first_day).days + 1
    windows = []
    covered: set[int] = set()
    for group in groups:
        span = event_day_numbers(str(group["label"]))
        if span is None:
            continue
        first, last = span
        days = range(first, last + 1)
        if last > day_count or not covered.isdisjoint(days):
            return
        covered.update(days)
        if not (group.get("start_at") or group.get("end_at")):
            windows.append((group, first, last))
    # A longer tournament may have rest days. A DAY number alone cannot locate those.
    if len(covered) != day_count:
        return
    for group, first, last in windows:
        group.update(
            start_at=(first_day + timedelta(days=first - 1)).isoformat(),
            end_at=(first_day + timedelta(days=last)).isoformat(),
            calendar_only=True,
        )
