from bilibili_drops_miner.request_coordinator import (
    TASK_API_GROUP,
    AccountRequestCoordinator,
    looks_rate_limited,
)


def test_same_account_task_requests_are_serialized() -> None:
    coordinator = AccountRequestCoordinator()
    first = coordinator.try_begin("task-refresh", group=TASK_API_GROUP, now=10)

    assert first is not None
    assert coordinator.try_begin(
        "reward-claim",
        group=TASK_API_GROUP,
        now=10,
    ) is None

    coordinator.finish(first, now=10)
    assert coordinator.try_begin(
        "reward-claim",
        group=TASK_API_GROUP,
        now=10,
    ) is not None


def test_rate_limit_cooldown_is_account_group_scoped() -> None:
    coordinator = AccountRequestCoordinator()
    permit = coordinator.try_begin("reward-claim", group=TASK_API_GROUP, now=20)
    assert permit is not None

    coordinator.finish(permit, cooldown_seconds=30, now=20)

    assert coordinator.try_begin(
        "task-refresh",
        group=TASK_API_GROUP,
        now=49,
    ) is None
    assert coordinator.try_begin(
        "login-validation",
        group="auth-api",
        now=49,
    ) is not None
    assert coordinator.try_begin(
        "task-refresh",
        group=TASK_API_GROUP,
        now=50,
    ) is not None


def test_rate_limit_detection_accepts_chinese_and_english_messages() -> None:
    assert looks_rate_limited("查询领奖信息触发限频")
    assert looks_rate_limited("Too Many Requests")
    assert not looks_rate_limited("network timeout")
import threading



def test_identical_permit_values_from_another_account_cannot_release_a_group():
    first, second = AccountRequestCoordinator(), AccountRequestCoordinator()
    permit = first.try_begin("refresh", group="tasks")
    foreign = second.try_begin("refresh", group="tasks")
    assert permit == foreign
    first.finish(foreign)
    assert first.is_active("tasks")
    assert first.acquire("claim", group="tasks", timeout_seconds=0) is None
    first.finish(permit)
    assert first.acquire("claim", group="tasks", timeout_seconds=0)


def test_waiting_request_wakes_after_finish_and_observes_cooldown():
    coordinator = AccountRequestCoordinator()
    first = coordinator.try_begin("first", group="tasks")
    started = threading.Event()
    results = []

    def wait():
        started.set()
        results.append(coordinator.acquire("second", group="tasks", timeout_seconds=2))

    thread = threading.Thread(target=wait)
    thread.start()
    assert started.wait(1)
    coordinator.finish(first, cooldown_seconds=0.02)
    thread.join(3)
    assert not thread.is_alive()
    assert results[0].operation == "second"
    assert coordinator.cooldown_remaining("tasks") == 0
