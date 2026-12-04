from __future__ import annotations

import math
from typing import Any


def first_present_value(mapping: dict[str, Any], keys: tuple[str, ...]) -> Any:
    if not isinstance(mapping, dict):
        return None
    for key in keys:
        value = mapping.get(key)
        if value is not None and value != "":
            return value
    return None


def coerce_task_number(value: Any) -> int | float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(number):
        return 0
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str) and abs(number) >= 2**53:
        try:
            return int(value)
        except ValueError:
            pass
    return int(number) if number.is_integer() else number


def coerce_task_int(value: Any) -> int:
    return int(coerce_task_number(value))


def normalize_progress_candidates(values: Any) -> list[dict[str, Any]]:
    if isinstance(values, dict):
        return [values]
    if isinstance(values, list):
        return [item for item in values if isinstance(item, dict)]
    return []


def normalize_checkpoint_candidates(values: Any) -> list[dict[str, Any]]:
    if isinstance(values, list):
        return [item for item in values if isinstance(item, dict)]
    if not isinstance(values, dict):
        return []

    for key in ("check_points", "checkpoints", "items", "nodes"):
        nested = values.get(key)
        if isinstance(nested, list):
            return [item for item in nested if isinstance(item, dict)]
    return [values]


def extract_task_indicator_values(
    indicators: Any,
) -> tuple[int | float, int | float]:
    best = (0, 0)
    watch = (0, 0)
    for item in normalize_progress_candidates(indicators):
        kind = str(first_present_value(item, ("type", "indicator_type", "indicator_id")) or "").lower()
        current, limit = _progress_values(item)
        if kind in {"watch_time", "watch", "live_watch", "duration", "live_time"}:
            if limit >= watch[1]:
                watch = (current, limit)
        elif limit >= best[1]:
            best = (current, limit)
    return watch if watch[1] > 0 else best


def _progress_values(item: dict) -> tuple[int | float, int | float]:
    current = first_present_value(item, ("cur_value", "cur", "current", "progress"))
    limit = first_present_value(item, ("limit", "target", "total", "max", "max_value"))
    return coerce_task_number(current), coerce_task_number(limit)


def extract_checkpoint_progress_values(
    checkpoint: dict[str, Any],
) -> tuple[int | float, int | float]:
    for key in ("list", "indicators", "indicator"):
        cur_value, limit_value = extract_task_indicator_values(checkpoint.get(key))
        if limit_value > 0:
            return cur_value, limit_value

    return _progress_values(checkpoint)
