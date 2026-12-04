from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from concurrent.futures import Future
from datetime import date, datetime
from zoneinfo import ZoneInfo

from bilibili_drops_miner.automatic_mining import claimable_reward_task_ids, read_event_rewards, unique_claim_results
from bilibili_drops_miner.client import BilibiliClient, LiveWatchTime
from bilibili_drops_miner.domain import DiscoveredTaskGroup, TaskSnapshot, completed_units, reward_nodes
from bilibili_drops_miner.gui_parts.task_presenter import (
    format_live_watch_time_progress,
    format_reward_claim_results,
)
from bilibili_drops_miner.request_coordinator import (
    TASK_API_GROUP,
    AccountRequestCoordinator,
    looks_rate_limited,
)


class TaskController:
    def __init__(
        self,
        *,
        get_cookie: Callable[[], str],
        get_room_ids: Callable[[], list[int]],
        get_task_ids: Callable[[], list[str]],
        show_warning: Callable[[str, str], None],
        set_task_progress_text: Callable[[str], None],
        set_task_snapshot: Callable[[TaskSnapshot], None] | None,
        set_live_watch_time_text: Callable[[str], None],
        complete_task_refresh: Callable[[str, bool], None],
        post_ui_task: Callable[..., None],
        runtime_is_running: Callable[[], bool] | None = None,
        request_runtime_refresh: Callable[[], bool] | None = None,
        claim_runtime_rewards: Callable[[], Future | None] | None = None,
        request_coordinator: AccountRequestCoordinator | None = None,
        get_generation: Callable[[], int] | None = None,
        get_event_groups: Callable[[], tuple[DiscoveredTaskGroup, ...]] | None = None,
        confirmed_event_rewards: Callable[[tuple[DiscoveredTaskGroup, ...], date], frozenset[str]] | None = None,
    ) -> None:
        self._get_cookie = get_cookie
        self._get_room_ids = get_room_ids
        self._get_task_ids = get_task_ids
        self._get_event_groups = get_event_groups or (lambda: ())
        self._confirmed_event_rewards = confirmed_event_rewards or (lambda _groups, _day: frozenset())
        self._get_generation = get_generation or (lambda: 0)
        self._show_warning = show_warning
        self._set_task_progress_text = set_task_progress_text
        self._set_task_snapshot = set_task_snapshot or (lambda _snapshot: None)
        self._set_live_watch_time_text = set_live_watch_time_text
        self._complete_task_refresh = complete_task_refresh
        self._post_ui_task = post_ui_task
        self._runtime_is_running = runtime_is_running or (lambda: False)
        self._request_runtime_refresh = request_runtime_refresh or (lambda: False)
        self._claim_runtime_rewards = claim_runtime_rewards or (lambda: None)
        self._request_coordinator = (
            request_coordinator or AccountRequestCoordinator()
        )
        self._task_refresh_lock = threading.Lock()
        self._task_refresh_inflight = False
        self._task_refresh_queued = False
        self._reward_claim_lock = threading.Lock()
        self._reward_claim_inflight = False
        self._watch_time_lock = threading.Lock()
        self._watch_time_inflight = False
        self._watch_time_generation = 0
        self._watch_time_baselines: dict[int, int] = {}
        self._watch_time_ruids: dict[int, int] = {}
        self._latest_task_progresses = []
        self._claimed_completion_ids: set[str] = set()
        self._progress_signature = None

    def reset_live_watch_time(self) -> None:
        with self._watch_time_lock:
            self._watch_time_generation += 1
            self._watch_time_inflight = False
            self._watch_time_baselines.clear()
            self._watch_time_ruids.clear()

    def stop_live_watch_time(self) -> None:
        with self._watch_time_lock:
            self._watch_time_generation += 1
            self._watch_time_inflight = False

    def refresh_live_watch_time(self) -> None:
        cookie = self._get_cookie().strip()
        if not cookie:
            self._set_live_watch_time_text("本次预估观看时长: 等待 Cookie")
            return

        room_ids = self._get_room_ids()
        if not room_ids:
            self._set_live_watch_time_text("本次预估观看时长: 未设置房间")
            return

        with self._watch_time_lock:
            if self._watch_time_inflight:
                return
            self._watch_time_inflight = True
            generation = self._watch_time_generation
            known_ruids = dict(self._watch_time_ruids)

        def _do() -> None:
            result_text = ""
            try:

                async def _query() -> tuple[list[LiveWatchTime], list[str]]:
                    client = BilibiliClient(cookie)
                    try:
                        watch_times: list[LiveWatchTime] = []
                        errors: list[str] = []
                        for room_id in room_ids:
                            try:
                                watch_time = await client.get_live_watch_time(
                                    room_id,
                                    ruid=known_ruids.get(room_id),
                                )
                                watch_times.append(watch_time)
                            except Exception as exc:
                                errors.append(f"房间 {room_id}: {exc}")
                        return watch_times, errors
                    finally:
                        await client.close()

                watch_times, errors = asyncio.run(_query())
                if not watch_times and errors:
                    raise ValueError("; ".join(errors))

                with self._watch_time_lock:
                    if generation != self._watch_time_generation:
                        return
                    for item in watch_times:
                        self._watch_time_ruids[item.room_id] = item.ruid
                        self._watch_time_baselines.setdefault(
                            item.room_id,
                            item.watch_time,
                        )
                    baselines = dict(self._watch_time_baselines)

                result_text = format_live_watch_time_progress(watch_times, baselines)
                if errors:
                    logging.getLogger(__name__).warning(
                        "刷新实时观看时长部分失败: %s",
                        "; ".join(errors),
                    )
                    result_text += f"（部分失败 {len(errors)} 个房间）"
            except Exception as exc:
                logging.getLogger(__name__).warning("刷新实时观看时长失败: %s", exc)
                result_text = f"本次预估观看时长: 刷新失败: {exc}"
            finally:
                should_update = False
                with self._watch_time_lock:
                    if generation == self._watch_time_generation:
                        self._watch_time_inflight = False
                        should_update = True
                if should_update and result_text:
                    self._post_ui_task(self._set_live_watch_time_text, result_text)

        threading.Thread(
            target=_do,
            daemon=True,
            name="gui-live-watch-time-refresh",
        ).start()

    def refresh(self, *, manual: bool = True) -> None:
        cookie = self._get_cookie().strip()
        if not cookie:
            if manual:
                self._show_warning("提示", "请先填写 Cookie")
            return
        task_ids = self._get_task_ids()
        event_groups = self._get_event_groups()
        if not task_ids:
            self._set_task_progress_text("无任务数据（未填写任务 ID）")
            return

        if self._runtime_is_running() and self._request_runtime_refresh():
            logging.getLogger(__name__).info("已请求后台立即刷新任务进度")
            return

        signature = self._selection_signature(cookie, task_ids)
        with self._task_refresh_lock:
            if self._task_refresh_inflight:
                self._task_refresh_queued = True
                logging.getLogger(__name__).info("任务刷新正在进行，已排队下一次刷新")
                return
            self._task_refresh_inflight = True

        logging.getLogger(__name__).info("正在刷新任务进度")

        def _do() -> None:
            result_text = ""
            permit = self._request_coordinator.try_begin(
                "task-refresh",
                group=TASK_API_GROUP,
            )
            try:
                if permit is None:
                    result_text = "账号任务请求正在执行或冷却中，稍后自动刷新"
                    return

                async def _query():
                    client = BilibiliClient(cookie)
                    try:
                        if event_groups:
                            progresses, _ = await read_event_rewards(
                                client, event_groups, confirmed_ids=self._confirmed_event_rewards(event_groups, signature[-1]),
                            )
                            return progresses
                        return await client.get_task_progress(task_ids)
                    finally:
                        await client.close()

                progresses = asyncio.run(asyncio.wait_for(_query(), timeout=45))
                self._post_ui_task(self._publish_progress, signature, progresses)
            except Exception as exc:
                logging.getLogger(__name__).warning("刷新任务失败: %s", exc)
                result_text = f"刷新任务失败: {exc}"
            finally:
                if permit is not None:
                    self._request_coordinator.finish(
                        permit,
                        cooldown_seconds=(30.0 if looks_rate_limited(result_text) else 0.0),
                    )
                rerun = False
                with self._task_refresh_lock:
                    self._task_refresh_inflight = False
                    if self._task_refresh_queued:
                        rerun = True
                        self._task_refresh_queued = False

                def complete() -> None:
                    current = self._selection_matches(signature)
                    self._complete_task_refresh(result_text if current else "", rerun)

                self._post_ui_task(complete)

        threading.Thread(target=_do, daemon=True, name="gui-task-refresh").start()

    def claim_rewards(self) -> None:
        cookie = self._get_cookie().strip()
        if not cookie:
            self._show_warning("提示", "请先填写 Cookie")
            return
        task_ids = self._get_task_ids()
        event_groups = self._get_event_groups()
        if not task_ids:
            self._show_warning("提示", "请先填写或自动获取任务 ID")
            return

        signature = self._selection_signature(cookie, task_ids)
        with self._reward_claim_lock:
            if self._reward_claim_inflight:
                logging.getLogger(__name__).info("已有领奖任务进行中，请稍候")
                return
            self._reward_claim_inflight = True

        logging.getLogger(__name__).info("正在领取全部可领取奖励")

        def _do() -> None:
            result_text = ""
            refresh_after = False
            permit = None
            try:
                runtime_future = (
                    self._claim_runtime_rewards()
                    if self._runtime_is_running()
                    else None
                )
                if runtime_future is not None:
                    results = runtime_future.result(timeout=120)
                    result_text = format_reward_claim_results(results)
                    refresh_after = True
                    return
                permit = self._request_coordinator.try_begin(
                    "reward-claim",
                    group=TASK_API_GROUP,
                )
                if permit is None:
                    result_text = "账号任务请求正在执行或冷却中，请稍后重试"
                    return

                async def _claim():
                    client = BilibiliClient(cookie)
                    try:
                        if event_groups:
                            progresses, _ = await read_event_rewards(
                                client, event_groups, confirmed_ids=self._confirmed_event_rewards(event_groups, signature[-1]),
                            )
                        else:
                            progresses = await client.get_task_progress(task_ids)
                        if not self._selection_matches(signature):
                            return [], []
                        if event_groups:
                            claim_ids = claimable_reward_task_ids(TaskSnapshot(progresses=tuple(progresses)))
                        else:
                            claim_ids = [unit.claim_task_id for unit in completed_units(progresses)
                                         if unit.claim_task_id and unit.progress.is_claimable]
                        if not claim_ids:
                            return progresses, []
                        if event_groups:
                            results = await client.receive_all_mission_rewards(
                                claim_ids, can_claim=lambda: self._selection_matches(signature),
                            )
                        else:
                            results = await client.receive_all_mission_rewards(claim_ids)
                        return progresses, results
                    finally:
                        await client.close()

                progresses, results = asyncio.run(_claim())
                if not self._selection_matches(signature):
                    return

                def remember_claims() -> None:
                    if self._selection_matches(signature):
                        self._remember_progress(signature, progresses)
                        self._record_claim_results(results)
                        if event_groups:
                            self._set_task_snapshot(TaskSnapshot(progresses=tuple(progresses)))

                self._post_ui_task(remember_claims)
                result_text = format_reward_claim_results(results)
                refresh_after = True
            except Exception as exc:
                logging.getLogger(__name__).warning("领取奖励失败: %s", exc)
                result_text = f"领取奖励失败: {exc}"
            finally:
                if permit is not None:
                    self._request_coordinator.finish(
                        permit,
                        cooldown_seconds=(30.0 if looks_rate_limited(result_text) else 0.0),
                    )
                with self._reward_claim_lock:
                    self._reward_claim_inflight = False
                if result_text:
                    logging.getLogger(__name__).info("领取奖励结果:\n%s", result_text)

                def finish() -> None:
                    if not self._selection_matches(signature):
                        return
                    if refresh_after:
                        self.refresh(manual=False)
                    else:
                        self._set_task_progress_text(result_text)

                self._post_ui_task(finish)

        threading.Thread(target=_do, daemon=True, name="gui-reward-claim").start()

    def _selection_signature(self, cookie, task_ids):
        today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
        return cookie, frozenset(task_ids), self._get_generation(), today

    def _selection_matches(self, signature) -> bool:
        return signature == self._selection_signature(
            self._get_cookie().strip(), self._get_task_ids()
        )

    def _remember_progress(self, signature, progresses) -> None:
        if signature != self._progress_signature:
            self._claimed_completion_ids.clear()
            self._progress_signature = signature
        self._latest_task_progresses = list(progresses)
        for unit in reward_nodes(self._latest_task_progresses):
            if unit.progress.is_claimed:
                self._claimed_completion_ids.add(unit.marker_id)
            if unit.marker_id in self._claimed_completion_ids:
                unit.progress.status = 3

    def _publish_progress(self, signature, progresses) -> None:
        if self._selection_matches(signature):
            self._remember_progress(signature, progresses)
            self._set_task_snapshot(TaskSnapshot(progresses=tuple(progresses)))

    def _record_claim_results(self, results) -> None:
        received = unique_claim_results(results)
        for unit in reward_nodes(self._latest_task_progresses):
            result = received.get(unit.claim_task_id)
            if result is not None and result.success:
                self._claimed_completion_ids.add(unit.marker_id)
                unit.progress.status = 3
