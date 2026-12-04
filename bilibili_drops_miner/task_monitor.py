from __future__ import annotations

import asyncio
import copy
import logging
import random
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

from bilibili_drops_miner.automatic_mining import (
    all_task_rewards_claimed,
    all_watch_progress_finished,
    unique_claim_results,
)
from bilibili_drops_miner.client import BilibiliClient, TaskProgress
from bilibili_drops_miner.client_parts.tasks import normalize_task_ids
from bilibili_drops_miner.config import MinerConfig
from bilibili_drops_miner.domain import CompletionUnit, TaskSnapshot, completed_units
from bilibili_drops_miner.notifier import MultiPlatformNotifier
from bilibili_drops_miner.request_coordinator import (
    TASK_API_GROUP,
    AccountRequestCoordinator,
    looks_rate_limited,
)

LOGGER = logging.getLogger(__name__)

TaskSnapshotCallback = Callable[[TaskSnapshot], None]
RewardsSettledCallback = Callable[[tuple[str, ...]], None]
# (task IDs, whether every reward is also confirmed claimed)
WatchCompletedCallback = Callable[[tuple[str, ...], bool], None]


@dataclass(frozen=True, slots=True)
class _ClaimAttempt:
    unit: CompletionUnit
    result: object | None


def _claim_attempts(units: list[CompletionUnit], results) -> list[_ClaimAttempt]:
    results_by_id = unique_claim_results(results)
    return [_ClaimAttempt(unit, results_by_id.get(unit.claim_task_id)) for unit in units]


class AccountTaskMonitor:
    """Own task polling and completion notifications once per account."""

    _CLAIM_RETRY_DELAYS = (60.0, 300.0, 900.0, 3600.0)

    def __init__(
        self,
        *,
        client: BilibiliClient,
        notifier: MultiPlatformNotifier,
        config: MinerConfig,
        account_label: str = "",
        on_snapshot: TaskSnapshotCallback | None = None,
        on_rewards_settled: RewardsSettledCallback | None = None,
        on_watch_completed: WatchCompletedCallback | None = None,
        request_coordinator: AccountRequestCoordinator | None = None,
    ) -> None:
        self.client = client
        self.notifier = notifier
        self.config = config
        self.account_label = account_label.strip() or "未识别账号"
        self.on_snapshot = on_snapshot
        self.on_rewards_settled = on_rewards_settled
        self.on_watch_completed = on_watch_completed
        self._request_coordinator = (
            request_coordinator or AccountRequestCoordinator()
        )
        self._stop_event = asyncio.Event()
        self._refresh_event = asyncio.Event()
        self._claim_lock = asyncio.Lock()
        self._notified_completed_ids: set[str] = set()
        self._notified_claimed_ids: set[str] = set()
        self._auto_claimed_completion_ids: set[str] = set()
        self._claim_failure_counts: dict[str, int] = {}
        self._claim_retry_after: dict[str, float] = {}
        self._latest_progresses: list[TaskProgress] = []
        self._task_ids = tuple(normalize_task_ids(config.task_ids))
        self._task_generation = 0
        self._claim_request_task: asyncio.Task | None = None
        self._rewards_settled_notified = False
        self._watch_completed_notified = False

    def request_refresh(self) -> None:
        self._refresh_event.set()

    def update_task_ids(self, task_ids: list[str]) -> None:
        normalized = tuple(normalize_task_ids(task_ids))
        self.config.task_ids = list(normalized)
        tasks_changed = set(normalized) != set(self._task_ids)
        self._task_ids = normalized
        if tasks_changed:
            self._task_generation += 1
            self._latest_progresses = []
            self._notified_completed_ids.clear()
            self._notified_claimed_ids.clear()
            self._auto_claimed_completion_ids.clear()
            self._claim_failure_counts.clear()
            self._claim_retry_after.clear()
            self._rewards_settled_notified = False
            self._watch_completed_notified = False
            if self._claim_request_task is not None:
                self._claim_request_task.cancel()
        self.request_refresh()

    def _is_current(self, generation: int) -> bool:
        return generation == self._task_generation and not self._stop_event.is_set()

    async def stop(self) -> None:
        self._stop_event.set()
        self._refresh_event.set()
        if self._claim_request_task is not None:
            self._claim_request_task.cancel()

    async def run(self) -> None:
        while not self._stop_event.is_set():
            self._refresh_event.clear()
            task_ids = self._task_ids
            generation = self._task_generation
            if not task_ids:
                self._emit(TaskSnapshot())
                await self._wait_for_next(
                    max(10, self.config.task_query_interval_seconds)
                )
                continue

            try:
                async with self._task_api("task-monitor-refresh", generation) as permitted:
                    if not permitted:
                        await self._wait_for_next(2)
                        continue
                    progresses = await self.client.get_task_progress(list(task_ids))
                if not self._is_current(generation):
                    continue
                self._latest_progresses = list(progresses)
                self._apply_known_claimed_statuses(progresses)
                snapshot = TaskSnapshot(progresses=tuple(progresses))
                self._emit(snapshot)
                if not self._is_current(generation):
                    continue
                claim_results = await self._auto_claim_new_completions(progresses)
                if not self._is_current(generation):
                    continue
                if any(
                    self._claim_succeeded(attempt.result) for attempt in claim_results
                ):
                    self._emit(TaskSnapshot(progresses=tuple(progresses)))
                if not self._is_current(generation):
                    continue
                notification_cancelled = False
                try:
                    await self._notify_new_completions(
                        progresses,
                        claim_results,
                    )
                except asyncio.CancelledError:
                    notification_cancelled = True
                    raise
                finally:
                    if not notification_cancelled:
                        self._notify_rewards_settled(progresses, generation=generation)
                        self._notify_watch_completed(progresses, generation=generation)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not self._is_current(generation):
                    continue
                detail = str(exc).strip() or type(exc).__name__
                LOGGER.warning("账号任务刷新失败: %s", detail)
                self._emit(TaskSnapshot(error=detail))

            interval = max(10, self.config.task_query_interval_seconds)
            await self._wait_for_next(max(10, int(interval * random.uniform(0.9, 1.1))))

    @property
    def task_generation(self) -> int:
        return self._task_generation

    async def claim_rewards(self, *, expected_generation: int | None = None):
        generation = self._task_generation if expected_generation is None else expected_generation
        if not self._task_ids:
            return []
        try:
            async with self._claim_lock, self._task_api("reward-claim", generation) as permitted:
                if not permitted:
                    return []
                if not self._latest_progresses:
                    progresses = await self.client.get_task_progress(list(self._task_ids))
                    if not self._is_current(generation):
                        return []
                    self._latest_progresses = list(progresses)
                    self._apply_known_claimed_statuses(self._latest_progresses)
                units = [
                    unit for unit in completed_units(self._latest_progresses)
                    if unit.claim_task_id and unit.progress.is_claimable
                ]
                if not units:
                    return []
                results = await self._receive_rewards([unit.claim_task_id for unit in units], generation)
                if not self._is_current(generation):
                    return []
                self._record_claim_attempts(units, results)
                self._emit(TaskSnapshot(progresses=tuple(self._latest_progresses)))
                self._notify_rewards_settled(self._latest_progresses, generation=generation)
                return results
        except Exception:
            if not self._is_current(generation):
                return []
            raise

    async def claim_reward_task_ids(
        self, task_ids: list[str], *, expected_generation: int | None = None
    ):
        generation = self._task_generation if expected_generation is None else expected_generation
        normalized = normalize_task_ids(task_ids)
        if not normalized:
            return []
        async with self._claim_lock, self._task_api("reward-claim-task-ids", generation) as permitted:
            return await self._receive_rewards(normalized, generation) if permitted else []

    async def _receive_rewards(self, task_ids: list[str], generation: int):
        request = asyncio.create_task(self.client.receive_all_mission_rewards(task_ids))
        self._claim_request_task = request
        try:
            results = await request
            return results if self._is_current(generation) else []
        except asyncio.CancelledError:
            # A task switch cancels only the old batch; cancellation of the
            # caller itself must still shut its coroutine down normally.
            caller = asyncio.current_task()
            if not self._is_current(generation) and not caller.cancelling():
                return []
            raise
        finally:
            if self._claim_request_task is request:
                self._claim_request_task = None

    async def _auto_claim_new_completions(
        self, progresses: list[TaskProgress]
    ) -> list[_ClaimAttempt]:
        generation = self._task_generation
        pending_units = []
        try:
            async with self._claim_lock:
                if not self._is_current(generation):
                    return []
                units = list(completed_units(progresses))
                self._auto_claimed_completion_ids.update(
                    unit.marker_id for unit in units if unit.progress.is_claimed
                )
                now = time.monotonic()
                pending_units = [
                    unit for unit in units
                    if unit.claim_task_id and unit.progress.is_claimable
                    and unit.marker_id not in self._auto_claimed_completion_ids
                    and now >= self._claim_retry_after.get(unit.marker_id, 0.0)
                ]
                if not pending_units:
                    return []
                async with self._task_api("auto-reward-claim", generation) as permitted:
                    if not permitted:
                        return []
                    task_ids = [unit.claim_task_id for unit in pending_units]
                    results = await self._receive_rewards(task_ids, generation)
                if not self._is_current(generation):
                    return []
                attempts = self._record_claim_attempts(pending_units, results)
            claimed_count = sum(self._claim_succeeded(attempt.result) for attempt in attempts)
            LOGGER.info(
                "奖励节点自动领取完成: 成功或已领取 %s/%s（%s 个外层任务）",
                claimed_count,
                len(pending_units),
                len({unit.task.task_id for unit in pending_units}),
            )
            return attempts
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not self._is_current(generation):
                return []
            detail = str(exc).strip() or type(exc).__name__
            for unit in pending_units:
                self._record_claim_failure(unit.marker_id)
            LOGGER.warning("自动领取奖励失败，已进入冷却: %s", detail)
            return []

    async def _wait_for_next(self, timeout: int) -> None:
        # Both stop() and request_refresh() wake this event.
        try:
            await asyncio.wait_for(self._refresh_event.wait(), timeout)
        except asyncio.TimeoutError:
            pass


    def _apply_known_claimed_statuses(
        self,
        progresses: list[TaskProgress],
    ) -> None:
        for unit in completed_units(progresses):
            if unit.progress.is_claimed:
                self._auto_claimed_completion_ids.add(unit.marker_id)
                self._clear_claim_failure(unit.marker_id)
            if unit.marker_id in self._auto_claimed_completion_ids:
                unit.progress.status = 3

    async def _notify_new_completions(
        self,
        progresses: list[TaskProgress],
        claim_attempts: list[_ClaimAttempt],
    ) -> None:
        if not self.config.notify_on_task_complete or not self.notifier.enabled:
            return
        generation = self._task_generation
        results_by_marker = {
            attempt.unit.marker_id: attempt.result for attempt in claim_attempts
        }
        for unit in completed_units(progresses):
            if not self._is_current(generation):
                return
            result = results_by_marker.get(unit.marker_id)
            if unit.marker_id not in self._notified_completed_ids:
                self._notified_completed_ids.add(unit.marker_id)
                already_claimed = unit.progress.is_claimed and result is None
                if self._claim_succeeded(result) or already_claimed:
                    self._notified_claimed_ids.add(unit.marker_id)
                title = "Bilibili 掉宝任务已完成"
                body = self._build_notification_body(
                    unit.task,
                    unit.progress,
                    result,
                    already_claimed=already_claimed,
                )
            elif (
                self._claim_succeeded(result)
                and unit.marker_id not in self._notified_claimed_ids
            ):
                self._notified_claimed_ids.add(unit.marker_id)
                title = "Bilibili 掉宝奖励已领取"
                body = self._build_notification_body(
                    unit.task,
                    unit.progress,
                    result,
                    claim_retry_succeeded=True,
                )
            else:
                continue
            await asyncio.to_thread(self.notifier.notify, title=title, body=body)

    def _build_notification_body(
        self,
        task: TaskProgress,
        progress,
        claim_result,
        *,
        claim_retry_succeeded: bool = False,
        already_claimed: bool = False,
    ) -> str:
        if claim_retry_succeeded:
            state = "任务已完成；奖励重试领取成功"
        elif already_claimed:
            state = "任务已完成；奖励此前已领取"
        elif self._claim_succeeded(claim_result):
            state = (
                "任务已完成；奖励此前已领取"
                if bool(getattr(claim_result, "skipped", False))
                else "任务已完成；奖励已自动领取"
            )
        elif claim_result is not None:
            state = "任务已完成；奖励领取失败，将自动重试"
        else:
            state = "任务已完成；奖励状态待确认，将自动重试"

        room_ids = "、".join(str(room_id) for room_id in self.config.room_ids)
        task_name = task.task_name.strip() or task.task_id
        progress_name = str(getattr(progress, "alias", "") or "").strip()
        progress_id = str(getattr(progress, "sid", "") or "").strip()
        if progress is not task and progress_name and progress_name != task_name:
            task_name = f"{task_name} · {progress_name}"
        task_identifier = task.task_id
        if progress is not task and progress_id:
            task_identifier = f"{task.task_id}/{progress_id}"
        lines = [
            f"账号：{self.account_label}",
            f"直播间：{room_ids or '未设置'}",
            f"任务：{task_name}（{task_identifier}）",
            f"状态：{state}",
            (
                f"进度：{getattr(progress, 'cur_value', 0)}/"
                f"{getattr(progress, 'limit_value', 0)}"
            ),
        ]
        reward_name = str(getattr(claim_result, "reward_name", "")).strip()
        if reward_name:
            lines.append(f"奖励：{reward_name}")
        return "\n".join(lines)

    @staticmethod
    def _claim_succeeded(result) -> bool:
        return result is not None and bool(getattr(result, "success", False))

    def _record_claim_failure(self, marker_id: str) -> None:
        failure_count = self._claim_failure_counts.get(marker_id, 0) + 1
        self._claim_failure_counts[marker_id] = failure_count
        delay_index = min(failure_count - 1, len(self._CLAIM_RETRY_DELAYS) - 1)
        delay = self._CLAIM_RETRY_DELAYS[delay_index]
        self._claim_retry_after[marker_id] = time.monotonic() + delay
        LOGGER.warning(
            "奖励节点领取失败，%s 秒后再自动重试: %s",
            int(delay),
            marker_id,
        )

    def _clear_claim_failure(self, marker_id: str) -> None:
        self._claim_failure_counts.pop(marker_id, None)
        self._claim_retry_after.pop(marker_id, None)

    def _record_claim_attempts(self, units, results) -> list[_ClaimAttempt]:
        attempts = _claim_attempts(units, results)
        for attempt in attempts:
            unit = attempt.unit
            if self._claim_succeeded(attempt.result):
                self._auto_claimed_completion_ids.add(unit.marker_id)
                self._clear_claim_failure(unit.marker_id)
                unit.progress.status = 3
            else:
                self._record_claim_failure(unit.marker_id)
        return attempts

    @asynccontextmanager
    async def _task_api(self, operation: str, generation: int):
        deadline = time.monotonic() + 30
        while self._is_current(generation):
            permit = self._request_coordinator.try_begin(operation, group=TASK_API_GROUP)
            if permit is not None:
                cooldown = 0.0
                try:
                    yield True
                except BaseException as exc:
                    cooldown = 30.0 if looks_rate_limited(exc) else 0.0
                    raise
                finally:
                    self._request_coordinator.finish(permit, cooldown_seconds=cooldown)
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            cooldown = self._request_coordinator.cooldown_remaining(TASK_API_GROUP)
            await asyncio.sleep(min(remaining, 1.0, max(0.1, cooldown)))
        yield False

    def _emit(self, snapshot: TaskSnapshot) -> None:
        if self.on_snapshot is None:
            return
        try:
            # A later claim updates live nodes in place. Queued consumers own
            # the values from the instant this notification was published.
            self.on_snapshot(copy.deepcopy(snapshot))
        except Exception:
            LOGGER.exception("任务快照回调失败")

    def _notify_rewards_settled(
        self,
        progresses: list[TaskProgress],
        *,
        generation: int,
    ) -> None:
        if not self._is_current(generation) or self._rewards_settled_notified:
            return
        if not all_task_rewards_claimed(
            TaskSnapshot(progresses=tuple(progresses)),
            expected_task_ids=self._task_ids,
        ):
            return
        self._rewards_settled_notified = True
        if self.on_rewards_settled is None:
            return
        try:
            self.on_rewards_settled(
                tuple(task.task_id for task in progresses if task.task_id)
            )
        except Exception:
            LOGGER.exception("任务奖励全部完成回调失败")

    def _notify_watch_completed(
        self,
        progresses: list[TaskProgress],
        *,
        generation: int,
    ) -> None:
        """Report once per task generation that watching cannot add progress.

        This runs after this poll's claim attempt and completion notification,
        so the first claim and its notification always precede a shutdown.
        """

        if not self._is_current(generation) or self._watch_completed_notified:
            return
        snapshot = TaskSnapshot(progresses=tuple(progresses))
        if not all_watch_progress_finished(
            snapshot, expected_task_ids=self._task_ids
        ):
            return
        self._watch_completed_notified = True
        if self.on_watch_completed is None:
            return
        try:
            self.on_watch_completed(
                tuple(task.task_id for task in progresses if task.task_id),
                all_task_rewards_claimed(
                    snapshot, expected_task_ids=self._task_ids
                ),
            )
        except Exception:
            LOGGER.exception("任务观看完成回调失败")
