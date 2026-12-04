import logging
import os
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QValidator, QWheelEvent
from PySide6.QtWidgets import QApplication, QLineEdit, QPushButton, QSpinBox

from bilibili_drops_miner.client_parts.models import (
    TaskCheckpointProgress,
    TaskProgress,
)
from bilibili_drops_miner.automatic_mining import (
    AutomaticAccountCheckResult,
    ScheduledTaskSelection,
)
from bilibili_drops_miner.credential_store import MemoryCredentialStore
from bilibili_drops_miner.domain import (
    ApplicationState,
    DiscoveredTaskGroup,
    RuntimeHealth,
    TaskSnapshot,
)
from bilibili_drops_miner.gui_parts import main_window as main_window_module
from bilibili_drops_miner.gui_parts.account_sessions import AccountWorkspace, LoginState
from bilibili_drops_miner.gui_parts.cookie_profiles import (
    CookieProfile,
    CookieProfileState,
)
from bilibili_drops_miner.runtime_state import AutomationState, RunOwner


@pytest.fixture(scope="module")
def app():
    instance = QApplication.instance() or QApplication([])
    yield instance


@pytest.fixture
def window(monkeypatch, app):
    monkeypatch.setattr(
        main_window_module,
        "load_cookie_profile_state",
        lambda **kwargs: CookieProfileState([]),
    )
    monkeypatch.setattr(
        main_window_module,
        "save_cookie_profiles",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        main_window_module, "JsonCredentialStore", MemoryCredentialStore
    )
    item = main_window_module.MinerGUI()
    yield item
    item._ui_alive = False
    for timer_name in (
        "_log_timer",
        "_stop_poll_timer",
        "_task_refresh_timer",
        "_live_watch_time_timer",
        "_login_validation_timer",
    ):
        getattr(item, timer_name).stop()
    item.settings_dialog.close()
    item.close()
    item.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    app.processEvents()


def test_log_retention_clear_and_runtime_verbosity(window):
    from bilibili_drops_miner.gui_parts.log_handler import BufferedLogHandler

    handler = BufferedLogHandler(2)
    for entry in ("first", "second", "last"):
        record = logging.LogRecord("test", logging.INFO, "", 0, entry, (), None)
        handler.handle(record)
    assert list(handler.drain()) == ["second", "last"]
    assert not handler.drain()

    logger = logging.getLogger("bilibili_drops_miner.test")
    window.verbose_check.setChecked(True)
    logger.debug("queued debug message")
    window._flush_log_queue()
    assert "queued debug message" in window.log_text.toPlainText()
    window.verbose_check.setChecked(False)
    logger.info("pending before clear")
    window.clear_logs()
    logger.debug("hidden debug message")
    window._flush_log_queue()
    assert window.log_text.toPlainText() == ""


def test_worker_restart_during_stop_retains_stop_deadline(window):
    worker = window._active_session.controller
    worker.worker_thread = SimpleNamespace(is_alive=lambda: True)
    worker.stopping_in_progress = worker.stop_signal_set = True
    worker.stop_poll_started_at = 42
    try:
        assert not worker.start(None, logger=logging.getLogger(__name__))
        assert worker.stopping_in_progress and worker.stop_signal_set
        assert worker.stop_poll_started_at == 42
    finally:
        worker.worker_thread = None


@pytest.mark.parametrize("failure", ["save", "view"])
def test_profile_deletion_reflects_the_committed_store(window, monkeypatch, failure):
    from bilibili_drops_miner.gui_parts.cookie_profiles import save_cookie_profiles

    session = window._active_session
    profile = CookieProfile("example", "fixture-only", credential_id="example")
    session.credential_id = profile.credential_id
    session.temporary = False
    window._cookie_profiles = [profile]
    window._last_selected_credential_id = profile.credential_id
    store = window._credential_store
    monkeypatch.setattr(main_window_module, "save_cookie_profiles", save_cookie_profiles)
    save_cookie_profiles([profile], credential_store=store)

    def fail(*args, **kwargs):
        raise OSError("synthetic failure")

    if failure == "save":
        errors = []
        monkeypatch.setattr(store, "set_batch", fail)
        monkeypatch.setattr(window, "_show_error", lambda *args: errors.append(args))
        window.delete_cookie_profile()
        assert errors and window._active_session is session
        assert window._cookie_profiles == [profile]
        assert window._last_selected_credential_id == profile.credential_id
        assert store.get(profile.credential_id) == profile.cookie
    else:
        with monkeypatch.context() as view:
            view.setattr(window, "_restore_active_session", fail)
            with pytest.raises(OSError, match="synthetic failure"):
                window.delete_cookie_profile()
        assert store.get(profile.credential_id) == ""
        assert not window._cookie_profiles
        assert window._active_session.temporary
        window._show_session_warning(session.session_id, "late", "deleted account")


def _dispose_window(item, app) -> None:
    item._ui_alive = False
    for timer_name in (
        "_log_timer",
        "_stop_poll_timer",
        "_task_refresh_timer",
        "_live_watch_time_timer",
        "_login_validation_timer",
    ):
        getattr(item, timer_name).stop()
    item.settings_dialog.close()
    item.close()
    item.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    app.processEvents()


def test_initial_gui_is_guided_and_secrets_are_masked(window, app) -> None:
    assert window.windowTitle().endswith(main_window_module.APP_VERSION)
    assert window.runtime_state_label.text() == "未运行"
    assert window.cookie_edit.echoMode() == QLineEdit.Password
    assert window.notify_urls_edit.echoMode() == QLineEdit.Password
    assert not window.settings_dialog.isVisible()
    assert window.settings_button.text() == "设置与日志"
    assert window.threads_spin.value() == 16
    assert window.concurrency_mode_combo.currentData() == "automatic"
    assert window.auto_check_updates_check.isChecked()
    assert "不自动下载" in window.auto_check_updates_check.toolTip()
    assert "Telegram" in window.notify_urls_edit.placeholderText()
    assert "tgram://BotToken/ChatID" in window.notify_urls_edit.placeholderText()
    assert window.claim_rewards_btn.text() == "手动领取"
    assert window.start_btn.text() == "开始"
    assert window.boost_concurrency_btn.text() == "加速执行（本次 100 线程）"
    assert not window.apply_all_switch.isChecked()
    assert window.apply_all_switch.accessibleName() == "应用到所有账号"
    assert "后台等待新任务" in window.auto_mining_description.text()
    assert not any(
        "后台自动" in button.text()
        for button in window.findChildren(QPushButton)
    )
    assert not window.watch_time_label.isVisible()
    assert not window._live_watch_time_timer.isActive()
    assert not any(
        button.text() in {"全部开始", "全部停止"}
        for button in window.findChildren(QPushButton)
    )
    assert window.task_table.columnCount() == 5
    assert "临时·关闭即删" in window.cookie_profile_combo.currentText()
    assert not hasattr(window, "account_session_hint")
    assert not any(
        button.text() == "新建临时"
        for button in window.findChildren(QPushButton)
    )
    assert window.cookie_profile_combo.maximumWidth() == 520

    window.show()
    app.processEvents()
    assert (
        window.boost_concurrency_btn.width()
        >= window.boost_concurrency_btn.sizeHint().width()
    )
    row_y = {
        widget.mapTo(window, QPoint(0, widget.height() // 2)).y()
        for widget in (
            window.cookie_profile_combo,
            window.cookie_remark_edit,
            window.save_cookie_profile_btn,
            window.delete_cookie_profile_btn,
        )
    }
    assert max(row_y) - min(row_y) <= 1
    window.hide()


def test_startup_selects_last_used_saved_profile_and_drops_legacy_temp(
    monkeypatch,
    app,
) -> None:
    store = MemoryCredentialStore()
    store.set("last-cookie", "DedeUserID=99999; SESSDATA=must-not-restore")
    profiles = [
        CookieProfile(
            "主号",
            "DedeUserID=10001; SESSDATA=one",
            credential_id="account-one",
        ),
        CookieProfile(
            "小号",
            "DedeUserID=10002; SESSDATA=two",
            credential_id="account-two",
        ),
    ]
    monkeypatch.setattr(main_window_module, "JsonCredentialStore", lambda: store)
    monkeypatch.setattr(
        main_window_module,
        "load_cookie_profile_state",
        lambda **kwargs: CookieProfileState(profiles, "account-two"),
    )
    monkeypatch.setattr(
        main_window_module,
        "save_cookie_profiles",
        lambda *args, **kwargs: None,
    )

    item = main_window_module.MinerGUI()
    try:
        assert item.cookie_edit.text() == profiles[1].cookie
        assert "小号" in item.cookie_profile_combo.currentText()
        assert "已保存" in item.cookie_profile_combo.currentText()
        assert store.get("last-cookie") == ""
    finally:
        _dispose_window(item, app)


def test_startup_settings_do_not_erase_saved_account_identity(
    monkeypatch,
    app,
) -> None:
    store = MemoryCredentialStore()
    profiles = [
        CookieProfile(
            "主号",
            "DedeUserID=10001; SESSDATA=one",
            credential_id="account-one",
        ),
        CookieProfile(
            "小号",
            "DedeUserID=10002; SESSDATA=two",
            credential_id="account-two",
        ),
    ]
    monkeypatch.setattr(main_window_module, "JsonCredentialStore", lambda: store)
    monkeypatch.setattr(
        main_window_module,
        "load_cookie_profile_state",
        lambda **kwargs: CookieProfileState(profiles, "account-two"),
    )
    monkeypatch.setattr(
        main_window_module,
        "load_stored_config_data",
        lambda *_args, **_kwargs: {
            "room_ids": [23612045],
            "thread_count": 16,
            "task_query_interval_seconds": 30,
            "automatic_mining_enabled": True,
        },
    )
    monkeypatch.setattr(
        main_window_module,
        "save_cookie_profiles",
        lambda *args, **kwargs: None,
    )

    item = main_window_module.MinerGUI()
    try:
        sessions = tuple(item._account_sessions.values())
        assert [session.remark for session in sessions] == ["主号", "小号"]
        assert [session.uid for session in sessions] == ["10001", "10002"]
        assert item.cookie_edit.text() == profiles[1].cookie
        assert "小号" in item.cookie_profile_combo.currentText()
        assert "UID 10002" in item.cookie_profile_combo.currentText()
        assert item.rooms_edit.text() == "23612045"
        assert item._automatic_mining_session_ids == set()
        assert not hasattr(item, "enable_auto_btn")
    finally:
        _dispose_window(item, app)


def test_saved_account_settings_override_global_defaults_while_legacy_inherits(
    monkeypatch,
    app,
) -> None:
    store = MemoryCredentialStore()
    profiles = [
        CookieProfile(
            "固定账号",
            "DedeUserID=10001; SESSDATA=one",
            credential_id="account-one",
            settings={
                "rooms_text": "111",
                "thread_count": 32,
                "concurrency_mode": "fixed",
            },
        ),
        CookieProfile(
            "旧版账号",
            "DedeUserID=10002; SESSDATA=two",
            credential_id="account-two",
        ),
    ]
    monkeypatch.setattr(main_window_module, "JsonCredentialStore", lambda: store)
    monkeypatch.setattr(
        main_window_module,
        "load_cookie_profile_state",
        lambda **kwargs: CookieProfileState(profiles, "account-two"),
    )
    monkeypatch.setattr(
        main_window_module,
        "load_stored_config_data",
        lambda *_args, **_kwargs: {
            "room_ids": [23612045],
            "thread_count": 16,
            "concurrency_mode": "automatic",
            "concurrency_policy_version": 2,
        },
    )
    monkeypatch.setattr(
        main_window_module,
        "save_cookie_profiles",
        lambda *args, **kwargs: None,
    )

    item = main_window_module.MinerGUI()
    try:
        fixed, legacy = tuple(item._account_sessions.values())
        assert (fixed.rooms_text, fixed.thread_count, fixed.concurrency_mode) == (
            "111",
            32,
            "fixed",
        )
        assert (
            legacy.rooms_text,
            legacy.thread_count,
            legacy.concurrency_mode,
        ) == ("23612045", 16, "automatic")
    finally:
        _dispose_window(item, app)


def test_settings_button_opens_dedicated_window(window, app) -> None:
    window.open_settings_log()
    app.processEvents()

    assert window.settings_dialog.isVisible()
    assert window.settings_tabs.count() == 2
    assert window.settings_tabs.tabText(0) == "高级设置"
    assert window.settings_tabs.tabText(1) == "运行日志"
    window.settings_tabs.setCurrentIndex(1)
    app.processEvents()
    assert window.log_text.isVisible()

    window.settings_dialog.close()


def test_disabled_update_check_does_not_contact_release_api(
    window,
    monkeypatch,
) -> None:
    window.auto_check_updates_check.setChecked(False)
    monkeypatch.setattr(
        main_window_module,
        "check_latest_release",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("关闭更新检查后不得请求 Release API")
        ),
    )

    window._check_update_silent()


def test_stopping_watch_sessions_preserves_background_task_monitor(window) -> None:
    session = window._active_session
    session.controller = _FakeWorkerController()
    session.controller.is_running = True
    session.run_owner = RunOwner.MANUAL
    window._automatic_mining_session_ids.add(session.session_id)

    window._stop_continuous_scope((session,))

    assert session.controller.stop_requests == 1
    assert not session.controller.is_running
    assert session.session_id in window._automatic_mining_session_ids
    assert session.automation_state == AutomationState.ARMED


def test_settings_save_and_load_use_combined_store_without_file_picker(
    window,
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        main_window_module.QFileDialog,
        "getSaveFileName",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("settings save must not open a file picker")
        ),
    )
    monkeypatch.setattr(
        main_window_module.QFileDialog,
        "getOpenFileName",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("settings load must not open a file picker")
        ),
    )
    window.rooms_edit.setText("23612045")
    window.threads_spin.setValue(32)
    window.task_ids_edit.setText("daily-a,daily-b")
    window.auto_check_updates_check.setChecked(False)
    window._automatic_mining_session_ids.add(window._active_session_id)
    account_targets: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        window,
        "_persist_account_settings_for",
        lambda sessions: account_targets.append(
            tuple(session.session_id for session in sessions)
        )
        or True,
    )

    window.save_config()
    saved = main_window_module.load_stored_config_data(
        window._credential_store
    )
    assert saved["automatic_mining_enabled"] is False
    assert saved["auto_check_updates"] is False
    assert "task_ids" not in saved
    assert account_targets == [(window._active_session_id,)]
    window.rooms_edit.clear()
    window.task_ids_edit.clear()
    window.auto_check_updates_check.setChecked(True)
    window.load_config()

    assert window.rooms_edit.text() == "23612045"
    # Loading ordinary settings must not overwrite the current in-memory task
    # selection. Task IDs are still excluded from persisted settings, so they
    # are not restored after a process restart.
    assert window.task_ids_edit.text() == "daily-a,daily-b"
    assert not window.auto_check_updates_check.isChecked()


def test_runtime_table_shows_each_reward_checkpoint(window) -> None:
    window._set_application_state(ApplicationState.RUNNING)
    window._render_task_snapshot(
        TaskSnapshot(
            progresses=(
                TaskProgress(
                    "daily",
                    "观看直播",
                    0,
                    120,
                    240,
                    check_points=[
                            TaskCheckpointProgress(
                                "60",
                                "观看60分钟",
                                3,
                            120,
                            60,
                            "头像框",
                            1,
                        ),
                            TaskCheckpointProgress(
                                "120",
                                "观看120分钟",
                                2,
                            120,
                            120,
                            "喷漆",
                            1,
                        ),
                    ],
                ),
            )
        )
    )

    assert window.task_table.rowCount() == 2
    assert "观看120分钟" in window.task_table.item(0, 0).text()
    assert window.task_table.item(0, 4).text() == "待领取"
    assert "观看60分钟" in window.task_table.item(1, 0).text()
    assert window.task_table.item(1, 4).text() == "已领取"
    assert window.claim_rewards_btn.isEnabled()


def test_running_state_locks_account_and_room_fields(window) -> None:
    window.cookie_edit.setText("DedeUserID=1; SESSDATA=fixture")
    window._set_application_state(ApplicationState.RUNNING)
    assert not window.cookie_edit.isEnabled()
    assert not window.rooms_edit.isEnabled()
    assert not window.threads_spin.isEnabled()
    window._active_session.controller = _FakeWorkerController()
    window._active_session.controller.is_running = True
    window._update_global_run_controls()
    assert window.start_btn.text() == "停止"
    assert window.start_btn.isEnabled()
    assert window.cookie_profile_combo.isEnabled()


def test_runtime_health_explains_automatic_concurrency_stage(window) -> None:
    window._active_session.run_owner = RunOwner.MANUAL
    window._render_runtime_health(
        RuntimeHealth(
            state=ApplicationState.RUNNING,
            active_sessions=20,
            target_sessions=16,
            concurrency_mode="automatic",
            concurrency_phase="catchup",
            concurrency_detail="进度约为现实时间的 2.40 倍，继续使用追赶并发",
        )
    )

    assert "会话 当前 20 / 目标 16" in window.runtime_detail_label.text()
    assert "手动运行" in window.runtime_detail_label.text()
    assert "自动追赶" in window.runtime_detail_label.text()
    assert "2.40 倍" in window.runtime_detail_label.text()


@pytest.mark.parametrize(
    (
        "state",
        "label",
        "fields_enabled",
        "discover_enabled",
    ),
    (
        (ApplicationState.IDLE, "未运行", True, True),
        (ApplicationState.DISCOVERING, "识别中", False, True),
        (ApplicationState.STARTING, "启动中", False, False),
        (ApplicationState.RUNNING, "运行中", False, False),
        (ApplicationState.STOPPING, "停止中", False, False),
        (ApplicationState.ERROR, "异常", True, True),
    ),
)
def test_application_states_control_actions_and_fields(
    window,
    state,
    label,
    fields_enabled,
    discover_enabled,
) -> None:
    window.cookie_edit.setText("DedeUserID=1; SESSDATA=fixture")
    window._set_application_state(state)
    assert window.runtime_state_label.text() == label
    assert window.cookie_edit.isEnabled() is fields_enabled
    assert window.rooms_edit.isEnabled() is fields_enabled
    assert window.discover_btn.isEnabled() is discover_enabled
    assert window.cookie_profile_combo.isEnabled() is (
        state != ApplicationState.DISCOVERING
    )


def test_loaded_discovery_status_releases_running_state(window):
    session = window._active_session
    session.cookie = "DedeUserID=10001; SESSDATA=fixture"
    session.rooms_text = "23612045"
    window.cookie_edit.setText(session.cookie)
    window.rooms_edit.setText(session.rooms_text)

    window._set_discovery_running(True)
    assert window._application_state == ApplicationState.DISCOVERING
    assert window.start_btn.isEnabled()

    window._set_discovery_status("正在查询各赛日奖励", False)
    assert window._application_state == ApplicationState.DISCOVERING

    window._set_discovery_running(False)
    assert window._application_state == ApplicationState.IDLE
    assert window.discover_btn.text() == "识别当前任务"
    assert window.start_btn.isEnabled()


def test_start_cancels_incomplete_discovery_and_starts_without_task_ids(
    window,
    monkeypatch,
):
    session = window._active_session
    session.controller = _FakeWorkerController()
    session.cookie = "DedeUserID=10001; SESSDATA=fixture"
    session.login_state = LoginState.VALID
    session.rooms_text = "23612045"
    session.task_ids_text = ""
    window.cookie_edit.setText(session.cookie)
    window.rooms_edit.setText(session.rooms_text)
    window.task_ids_edit.clear()
    cancelled: list[bool] = []
    monkeypatch.setattr(
        window.browser_actions,
        "cancel_discovery",
        lambda: cancelled.append(True),
    )
    monkeypatch.setattr(window, "_automatic_mining_tick", lambda: None)
    window._set_discovery_running(True)

    window.toggle_run_scope()

    assert cancelled == [True]
    assert session.controller.starts == 1
    assert session.controller.is_running
    assert session.controller.configs[0].task_ids == []
    assert "未识别任务，已直接开始挂机" in session.discovery_status_text


def test_structured_task_snapshot_populates_table(window) -> None:
    window._set_application_state(ApplicationState.RUNNING)
    window._apply_task_snapshot(
        TaskSnapshot(
            progresses=(
                TaskProgress("task-a", "观看直播", 2, 10, 10),
                TaskProgress("task-b", "发送弹幕", 0, 0, 1),
            )
        )
    )
    assert window.task_table.rowCount() == 2
    assert window.task_table.item(0, 0).text() == "观看直播"
    assert window.task_table.item(0, 2).text() == "已完成"
    assert window.claim_rewards_btn.isEnabled()


def test_empty_task_snapshot_has_actionable_message(window) -> None:
    window._apply_task_snapshot(TaskSnapshot(progresses=()))
    assert window.task_table.rowCount() == 1
    assert "识别当前任务" in window.task_table.item(0, 0).text()
    assert not window.claim_rewards_btn.isEnabled()


def test_numeric_settings_are_plain_validated_text_fields(window) -> None:
    for field in (
        window.threads_spin,
        window.reconnect_spin,
        window.task_interval_spin,
    ):
        assert isinstance(field, QLineEdit)
        assert not isinstance(field, QSpinBox)
        validator = field.validator()
        assert validator is not None
        state, _, _ = validator.validate("not-a-number", 12)
        assert state == QValidator.Invalid

    window.threads_spin.setText("17")
    assert window.threads_spin.value() == 17


def test_numeric_settings_ignore_mouse_wheel(window, app) -> None:
    window.reconnect_spin.setText("8")
    event = QWheelEvent(
        QPointF(4, 4),
        QPointF(4, 4),
        QPoint(),
        QPoint(0, 120),
        Qt.NoButton,
        Qt.NoModifier,
        Qt.ScrollPhase.ScrollUpdate,
        False,
    )

    QApplication.sendEvent(window.reconnect_spin, event)

    assert window.reconnect_spin.text() == "8"


def test_overwatch_preset_sets_room_and_starts_discovery(window, monkeypatch) -> None:
    called: list[bool] = []
    monkeypatch.setattr(window, "auto_fetch_task_ids", lambda: called.append(True))

    window.auto_fetch_overwatch_esports()

    assert window.rooms_edit.text() == "23612045"
    assert called == [True]


def test_recognized_task_ids_trigger_immediate_structured_refresh(
    window,
    monkeypatch,
) -> None:
    refreshes: list[bool] = []
    monkeypatch.setattr(
        window.task_controller,
        "refresh",
        lambda *, manual: refreshes.append(manual),
    )

    window._apply_auto_task_ids("daily-a,daily-b")

    assert window.task_ids_edit.text() == "daily-a,daily-b"
    assert refreshes == [False]


def test_recognized_tasks_only_update_current_account_when_scope_is_off(
    window,
    monkeypatch,
) -> None:
    first = window._active_session
    first.task_ids_text = "first-old"
    window._restore_active_session()
    window.new_temporary_account()
    second = window._active_session
    second.task_ids_text = "second-old"
    window._restore_active_session()
    refreshes: list[str] = []
    monkeypatch.setattr(
        first.task_controller,
        "refresh",
        lambda *, manual: refreshes.append(first.session_id),
    )
    monkeypatch.setattr(
        second.task_controller,
        "refresh",
        lambda *, manual: refreshes.append(second.session_id),
    )
    window.apply_all_switch.setChecked(False)

    window._apply_auto_task_ids("daily-a,daily-b")

    assert first.task_ids_text == "first-old"
    assert second.task_ids_text == "daily-a,daily-b"
    assert refreshes == [second.session_id]


def test_recognized_tasks_sync_all_accounts_and_refresh_independently(
    window,
    monkeypatch,
) -> None:
    first = window._active_session
    first.cookie = "DedeUserID=10001; SESSDATA=one"
    first.controller = _FakeWorkerController()
    first_snapshot = TaskSnapshot(
        progresses=(TaskProgress("first-old", "账号一旧进度", 0, 1, 10),)
    )
    first.latest_task_snapshot = first_snapshot
    first.task_ids_text = "first-old"
    window._restore_active_session()
    window.new_temporary_account()
    first.controller.is_running = True
    second = window._active_session
    second.cookie = "DedeUserID=10002; SESSDATA=two"
    second.controller = _FakeWorkerController()
    second_snapshot = TaskSnapshot(
        progresses=(TaskProgress("second-old", "账号二旧进度", 0, 2, 10),)
    )
    second.latest_task_snapshot = second_snapshot
    window._restore_active_session()
    refreshes: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        first.task_controller,
        "refresh",
        lambda *, manual: refreshes.append((first.session_id, manual)),
    )
    monkeypatch.setattr(
        second.task_controller,
        "refresh",
        lambda *, manual: refreshes.append((second.session_id, manual)),
    )
    window.apply_all_switch.setChecked(True)

    window._apply_auto_task_ids("daily-a,daily-b")

    assert first.task_ids_text == "daily-a,daily-b"
    assert second.task_ids_text == "daily-a,daily-b"
    assert window.task_ids_edit.text() == "daily-a,daily-b"
    assert first.controller.task_id_updates == [["daily-a", "daily-b"]]
    assert second.controller.task_id_updates == []
    assert refreshes == [
        (first.session_id, False),
        (second.session_id, False),
    ]
    assert first.latest_task_snapshot is not first_snapshot
    assert second.latest_task_snapshot is not second_snapshot
    assert not first.latest_task_snapshot.progresses
    assert not second.latest_task_snapshot.progresses
    assert first.controller.starts == 0
    assert second.controller.starts == 0


def test_discovery_button_becomes_cancel_action(window, monkeypatch) -> None:
    cancelled: list[bool] = []
    monkeypatch.setattr(
        window.browser_actions,
        "cancel_discovery",
        lambda: cancelled.append(True),
    )
    window._set_application_state(ApplicationState.DISCOVERING)

    window.auto_fetch_task_ids()

    assert cancelled == [True]
    assert window.discover_btn.text() == "识别当前任务"
    assert window.discover_btn.isEnabled()
    assert window._application_state == ApplicationState.IDLE


def test_temporary_cookie_has_uid_and_clear_lifetime_state(window, monkeypatch) -> None:
    cookie = "DedeUserID=10003; SESSDATA=fixture"
    monkeypatch.setattr(window, "_confirm_save_new_cookie", lambda _name: False)
    window.cookie_edit.setText(cookie)

    window._prompt_save_new_cookie(cookie)

    assert "UID 10003" in window.cookie_profile_combo.currentText()
    assert "临时·关闭即删" in window.cookie_profile_combo.currentText()
    tooltip = window.cookie_profile_combo.itemData(
        window.cookie_profile_combo.currentIndex(),
        Qt.ToolTipRole,
    )
    assert "关闭程序后删除" in tooltip
    assert window._credential_store.get("last-cookie") == ""


def test_new_cookie_prompt_uses_uid_when_remark_is_empty(window, monkeypatch) -> None:
    cookie = "DedeUserID=10003; SESSDATA=fixture"
    names: list[str] = []
    monkeypatch.setattr(
        window,
        "_confirm_save_new_cookie",
        lambda profile_name: names.append(profile_name) or True,
    )
    window.cookie_remark_edit.clear()
    window.cookie_edit.setText(cookie)

    window._prompt_save_new_cookie(cookie)

    assert names == ["UID 10003"]
    assert window._cookie_profiles[0].remark == "UID 10003"
    assert "已保存" in window.cookie_profile_combo.currentText()
    assert not window._active_session.temporary


def test_new_cookie_prompt_preserves_entered_remark(window, monkeypatch) -> None:
    cookie = "DedeUserID=10003; SESSDATA=fixture"
    names: list[str] = []
    monkeypatch.setattr(
        window,
        "_confirm_save_new_cookie",
        lambda profile_name: names.append(profile_name) or True,
    )
    window.cookie_remark_edit.setText("守望先锋主号")
    window.cookie_edit.setText(cookie)

    window._prompt_save_new_cookie(cookie)

    assert names == ["守望先锋主号"]
    assert window._cookie_profiles[0].remark == "守望先锋主号"


def test_declined_cookie_stays_in_memory_only(window, monkeypatch) -> None:
    cookie = "DedeUserID=10001; SESSDATA=temporary"
    monkeypatch.setattr(window, "_confirm_save_new_cookie", lambda _name: False)

    window.cookie_edit.setText(cookie)
    window._prompt_save_new_cookie(cookie)

    assert window._active_session.temporary
    assert window._active_session.uid == "10001"
    assert window._cookie_profiles == []
    assert window._credential_store.get("last-cookie") == ""


def test_multiple_temporary_accounts_keep_independent_fields(window) -> None:
    first_id = window._active_session_id
    window.cookie_edit.setText("DedeUserID=10001; SESSDATA=one")
    window.rooms_edit.setText("111")
    window.task_ids_edit.setText("task-one")
    window._capture_active_session()

    window.new_temporary_account()
    second_id = window._active_session_id
    window.cookie_edit.setText("DedeUserID=10002; SESSDATA=two")
    window.rooms_edit.setText("222")
    window.task_ids_edit.setText("task-two")
    window._capture_active_session()

    assert first_id != second_id
    window._activate_account_session(first_id, remember_saved=False)
    assert window.rooms_edit.text() == "111"
    assert window.task_ids_edit.text() == "task-one"
    window._activate_account_session(second_id, remember_saved=False)
    assert window.rooms_edit.text() == "222"
    assert window.task_ids_edit.text() == "task-two"


def test_switching_accounts_restores_each_task_snapshot(window) -> None:
    first_id = window._active_session_id
    window._apply_task_snapshot(
        TaskSnapshot(
            progresses=(TaskProgress("task-one", "账号一任务", 1, 2, 4),)
        )
    )

    window.new_temporary_account()
    second_id = window._active_session_id
    window._apply_task_snapshot(
        TaskSnapshot(
            progresses=(TaskProgress("task-two", "账号二任务", 0, 1, 4),)
        )
    )

    window._activate_account_session(first_id, remember_saved=False)
    assert window.task_table.item(0, 0).text() == "账号一任务"
    window._activate_account_session(second_id, remember_saved=False)
    assert window.task_table.item(0, 0).text() == "账号二任务"


class _FakeWorkerController:
    def __init__(self) -> None:
        self.is_running = False
        self.stop_signal_set = False
        self.stopping_in_progress = False
        self.miner = None
        self.starts = 0
        self.configs = []
        self.stop_requests = 0
        self.on_health = None
        self.on_rewards_settled = None
        self.on_watch_completed = None
        self.task_id_updates = []
        self.fixed_session_targets = []
        self.refresh_requests = 0
        self.automatic_boosts = []

    def start(
        self,
        _config,
        *,
        logger,
        on_health,
        on_task_snapshot,
        on_rewards_settled=None,
        on_watch_completed=None,
        request_coordinator=None,
    ) -> bool:
        self.starts += 1
        self.configs.append(_config)
        self.is_running = True
        self.stop_signal_set = False
        self.on_health = on_health
        self.on_task_snapshot = on_task_snapshot
        self.on_rewards_settled = on_rewards_settled
        self.on_watch_completed = on_watch_completed
        return True

    def request_stop(self, *, logger):
        self.stop_requests += 1
        self.is_running = False
        self.stop_signal_set = True
        return "not_running"

    def poll_shutdown(self, *, logger):
        return "stopped"

    def update_task_ids(self, _task_ids):
        self.task_id_updates.append(list(_task_ids))
        return True

    def request_task_refresh(self):
        self.refresh_requests += 1
        return True

    def boost_automatic_concurrency(self, reason=""):
        self.automatic_boosts.append(reason)
        return self.is_running

    def force_fixed_sessions_per_room(self, target):
        self.fixed_session_targets.append(target)
        return self.is_running

    def claim_reward_task_ids(self, _task_ids):
        return None


def test_replaced_runtime_cannot_publish_queued_health_or_snapshot(window, monkeypatch):
    session = window._active_session
    session.controller = _FakeWorkerController()
    session.cookie, session.rooms_text, session.task_ids_text = "fixture", "123", "daily"
    session.login_state = LoginState.VALID
    queued = []
    monkeypatch.setattr(window, "_post_ui_task", lambda fn, *args: queued.append((fn, args)))
    assert window._start_account_session(session, interactive=False)
    session.controller.on_health(RuntimeHealth(state=ApplicationState.ERROR, last_error="old"))
    session.controller.on_task_snapshot(TaskSnapshot(progresses=(TaskProgress("daily", "old", 2, 1, 1),)))
    session.controller.is_running = False
    assert window._start_account_session(session, interactive=False)
    for callback, args in queued:
        callback(*args)
    assert session.application_state == ApplicationState.STARTING
    assert not session.latest_task_snapshot.progresses


def test_health_only_updates_leave_task_widgets_and_actions_intact(window, monkeypatch):
    session = window._active_session
    window._apply_session_runtime_health(session.session_id, RuntimeHealth(state=ApplicationState.RUNNING))
    task = TaskProgress("daily", "Daily", 2, 1, 1)
    window._apply_task_snapshot(TaskSnapshot(progresses=(task,)))
    first = window.task_table.item(0, 0)
    assert window.claim_rewards_btn.isEnabled()
    with monkeypatch.context() as guard:
        guard.setattr(window, "_set_application_state", lambda *_: pytest.fail("redundant state transition"))
        for active in (1, 2, 3):
            window._apply_session_runtime_health(
                session.session_id, RuntimeHealth(state=ApplicationState.RUNNING, active_sessions=active)
            )
    window._apply_task_snapshot(TaskSnapshot(progresses=(replace(task),)))
    assert window.task_table.item(0, 0) is first
    assert "当前 3" in window.runtime_detail_label.text()
    task.status = 3
    window._apply_task_snapshot(TaskSnapshot(progresses=(task,)))
    assert window.task_table.item(0, 2).text() == "已领取"
    assert not window.claim_rewards_btn.isEnabled()


def test_pending_task_message_does_not_cross_account_switch(window):
    first = window._active_session
    first.rooms_text = "1"
    window.rooms_edit.setText("1")
    window._set_session_task_progress_text(first.session_id, "first pending")
    window.new_temporary_account()
    second = window._active_session
    window._apply_task_snapshot(TaskSnapshot(progresses=(TaskProgress("two", "Second", 1, 0, 1),)))
    window._flush_log_queue()
    assert second is not first and window.task_table.item(0, 0).text() == "Second"
    window._activate_account_session(first.session_id)
    window._flush_log_queue()
    assert window.task_table.item(0, 0).text() == "first pending"


def test_claimed_rewards_stop_watch_threads_but_keep_monitoring(window) -> None:
    session = window._active_session
    session.controller = _FakeWorkerController()
    session.controller.is_running = True
    session.run_owner = RunOwner.MANUAL
    session.cookie = "DedeUserID=10001; SESSDATA=one"
    session.task_ids_text = "daily"
    window._automatic_mining_session_ids.add(session.session_id)

    window._stop_runtime_after_rewards_claimed(
        session.session_id,
        ("daily",),
    )

    assert not session.controller.is_running
    assert session.session_id in window._automatic_mining_session_ids
    assert session.completion_auto_stop_key == window._completion_run_key(
        ["daily"]
    )
    assert "观看连接已自动关闭" in session.automation_status_text
    assert window.runtime_state_label.text() == "持续监测任务中"
    assert "观看连接已自动关闭" in window.discovery_status_label.text()
    assert "后台" in window.discovery_status_label.text()
    assert window.start_btn.text() == "停止监测"


def test_idle_badge_returns_to_not_running_after_monitoring_is_disabled(
    window,
) -> None:
    session = window._active_session
    window._automatic_mining_session_ids.add(session.session_id)

    window._set_application_state(ApplicationState.IDLE)

    assert window.runtime_state_label.text() == "持续监测任务中"
    assert window.cookie_edit.isEnabled()
    assert window.rooms_edit.isEnabled()

    window._automatic_mining_session_ids.discard(session.session_id)
    window._set_application_state(ApplicationState.IDLE)

    assert window.runtime_state_label.text() == "未运行"


def _completed_today_session(window):
    session = window._active_session
    session.controller = _FakeWorkerController()
    session.cookie = "DedeUserID=10001; SESSDATA=one"
    session.login_state = LoginState.VALID
    session.rooms_text = "23612045"
    session.task_ids_text = "daily"
    session.completion_auto_stop_key = window._completion_run_key(["daily"])
    window._restore_active_session()
    return session


def test_explicitly_confirmed_restart_of_completed_tasks_is_not_auto_stopped(
    window,
    monkeypatch,
) -> None:
    session = _completed_today_session(window)
    prompts: list[bool] = []
    monkeypatch.setattr(
        window,
        "_confirm_continue_completed_watch",
        lambda: prompts.append(True) or True,
    )
    monkeypatch.setattr(window, "_automatic_mining_tick", lambda: None)

    window.toggle_run_scope()

    assert prompts == [True]
    assert session.controller.starts == 1
    assert session.completion_auto_stop_bypass
    window._apply_session_runtime_health(
        session.session_id, RuntimeHealth(state=ApplicationState.RUNNING)
    )
    assert window.runtime_state_label.text() == "运行中"
    assert "不会自动结束" in window.discovery_status_label.text()

    for rewards_settled in (False, True):
        window._stop_runtime_after_watch_completed(
            session.session_id,
            ("daily",),
            rewards_settled,
        )

    assert session.controller.is_running
    assert session.controller.stop_requests == 0
    assert "请手动停止" in session.automation_status_text


def test_declined_restart_of_completed_tasks_only_keeps_monitoring(
    window,
    monkeypatch,
) -> None:
    session = _completed_today_session(window)
    monkeypatch.setattr(window, "_confirm_continue_completed_watch", lambda: False)
    monkeypatch.setattr(window, "_automatic_mining_tick", lambda: None)

    window.toggle_run_scope()

    assert session.controller.starts == 0
    assert not session.completion_auto_stop_bypass
    assert session.session_id in window._automatic_mining_session_ids
    assert window.runtime_state_label.text() == "持续监测任务中"
    assert window.start_btn.text() == "停止监测"


def test_all_accounts_start_skips_completed_account_without_prompt(
    window,
    monkeypatch,
) -> None:
    session = _completed_today_session(window)

    def fail_prompt():
        raise AssertionError("batch start must not prompt")

    monkeypatch.setattr(window, "_confirm_continue_completed_watch", fail_prompt)
    monkeypatch.setattr(window, "_automatic_mining_tick", lambda: None)

    window._start_continuous_scope((session,), interactive=False)

    assert session.controller.starts == 0
    assert session.session_id in window._automatic_mining_session_ids


def test_unconfirmed_direct_restart_does_not_disable_completion_stop(window) -> None:
    session = _completed_today_session(window)

    assert window._start_account_session(session, interactive=True)
    assert not session.completion_auto_stop_bypass


def test_new_task_group_restores_completion_auto_pause(window) -> None:
    session = window._active_session
    session.controller = _FakeWorkerController()
    session.cookie = "DedeUserID=10001; SESSDATA=one"
    session.login_state = LoginState.VALID
    session.rooms_text = "23612045"
    session.task_ids_text = "new-daily"
    session.completion_auto_stop_key = window._completion_run_key(["old-daily"])

    assert window._start_account_session(session, interactive=False)
    assert not session.completion_auto_stop_bypass

    window._stop_runtime_after_rewards_claimed(
        session.session_id,
        ("new-daily",),
    )

    assert not session.controller.is_running
    assert session.completion_auto_stop_key == window._completion_run_key(
        ["new-daily"]
    )


def test_stale_claimed_signal_does_not_stop_new_task_group(window) -> None:
    session = window._active_session
    session.controller = _FakeWorkerController()
    session.controller.is_running = True
    session.cookie = "DedeUserID=10001; SESSDATA=one"
    session.task_ids_text = "new-daily"

    window._stop_runtime_after_rewards_claimed(
        session.session_id,
        ("old-daily",),
    )

    assert session.controller.is_running
    assert session.controller.stop_requests == 0
    assert session.completion_auto_stop_key is None


def test_run_owner_is_assigned_before_worker_start(window, monkeypatch) -> None:
    session = window._active_session
    observed: list[RunOwner] = []

    class InspectingController(_FakeWorkerController):
        def start(self, *args, **kwargs) -> bool:
            observed.append(session.run_owner)
            return super().start(*args, **kwargs)

    session.controller = InspectingController()
    session.cookie = "DedeUserID=10001; SESSDATA=one"
    session.login_state = LoginState.VALID
    window.cookie_edit.setText(session.cookie)
    window.rooms_edit.setText("123")
    monkeypatch.setattr(window, "_schedule_task_refresh", lambda: None)

    window.start()

    assert observed == [RunOwner.MANUAL]


def test_worker_start_exception_restores_run_owner(window, monkeypatch) -> None:
    session = window._active_session

    class FailingController(_FakeWorkerController):
        def start(self, *args, **kwargs) -> bool:
            raise RuntimeError("synthetic start failure")

    session.controller = FailingController()
    session.cookie = "DedeUserID=10001; SESSDATA=one"
    session.login_state = LoginState.VALID
    window.cookie_edit.setText(session.cookie)
    window.rooms_edit.setText("123")
    errors: list[tuple[str, str]] = []
    monkeypatch.setattr(
        window,
        "_show_error",
        lambda title, message: errors.append((title, message)),
    )

    window.start()

    assert session.run_owner == RunOwner.NONE
    assert errors == [("启动失败", "synthetic start failure")]


def test_profile_selector_displays_invalid_login_state(window) -> None:
    session = window._active_session
    session.cookie = "DedeUserID=10001; SESSDATA=expired"
    session.remark = "主号"
    session.credential_id = "account-one"
    session.temporary = False
    session.login_state = LoginState.INVALID

    window._refresh_cookie_profile_combo(selected_session_id=session.session_id)

    assert "登录失效" in window.cookie_profile_combo.currentText()


def test_login_validation_updates_profile_and_rejects_uid_mismatch(window) -> None:
    session = window._active_session
    session.cookie = "DedeUserID=10001; SESSDATA=fixture"
    session.login_check_generation = 7
    session.login_state = LoginState.CHECKING

    window._apply_account_login_state(
        session.session_id,
        7,
        LoginState.VALID,
        "10001",
    )
    assert session.login_state == LoginState.VALID

    session.login_check_generation = 8
    window._apply_account_login_state(
        session.session_id,
        8,
        LoginState.VALID,
        "99999",
    )
    assert session.login_state == LoginState.INVALID


def test_invalid_saved_profile_cannot_start(window, monkeypatch) -> None:
    warnings: list[tuple[str, str]] = []
    session = window._active_session
    session.controller = _FakeWorkerController()
    session.cookie = "DedeUserID=10001; SESSDATA=expired"
    session.remark = "主号"
    session.credential_id = "account-one"
    session.temporary = False
    session.login_state = LoginState.INVALID
    window.cookie_edit.setText(session.cookie)
    window.rooms_edit.setText("23612045")
    monkeypatch.setattr(
        window,
        "_show_warning",
        lambda title, message: warnings.append((title, message)),
    )

    window.start()

    assert session.controller.starts == 0
    assert warnings[0][0] == "登录已失效"
    assert "扫码登录" in warnings[0][1]


def test_temporary_cookie_requires_same_login_validation_before_start(
    window,
    monkeypatch,
) -> None:
    warnings: list[tuple[str, str]] = []
    validations: list[str] = []
    session = window._active_session
    session.controller = _FakeWorkerController()
    session.cookie = "DedeUserID=10001; SESSDATA=temporary"
    session.login_state = LoginState.UNKNOWN
    window.cookie_edit.setText(session.cookie)
    window.rooms_edit.setText("23612045")
    monkeypatch.setattr(
        window,
        "_begin_account_login_validation",
        lambda target: validations.append(target.session_id),
    )
    monkeypatch.setattr(
        window,
        "_show_warning",
        lambda title, message: warnings.append((title, message)),
    )

    window.start()

    assert session.controller.starts == 0
    assert validations == [session.session_id]
    assert warnings[0][0] == "正在检测登录状态"


def test_qr_same_uid_refreshes_profile_without_overwriting_remark(
    window,
    monkeypatch,
) -> None:
    session = window._active_session
    session.cookie = "DedeUserID=10001; SESSDATA=old"
    session.remark = "不要覆盖的备注"
    session.credential_id = "account-one"
    session.temporary = False
    session.login_state = LoginState.INVALID
    window.cookie_edit.setText(session.cookie)
    window.cookie_remark_edit.setText(session.remark)
    window._cookie_profiles = [
        CookieProfile(
            session.remark,
            session.cookie,
            credential_id=session.credential_id,
        )
    ]
    prompted: list[bool] = []
    monkeypatch.setattr(
        window,
        "_prompt_save_new_cookie",
        lambda *_args: prompted.append(True),
    )

    window._apply_qr_login_cookie("DedeUserID=10001; SESSDATA=new")

    assert len(window._cookie_profiles) == 1
    assert window._cookie_profiles[0].cookie.endswith("SESSDATA=new")
    assert window._cookie_profiles[0].remark == "不要覆盖的备注"
    assert session.cookie.endswith("SESSDATA=new")
    assert session.remark == "不要覆盖的备注"
    assert session.login_state == LoginState.VALID
    assert prompted == []


def test_qr_login_adds_account_without_overwriting_existing_temp(
    window,
    monkeypatch,
) -> None:
    first = window._active_session
    first.cookie = "DedeUserID=10001; SESSDATA=one"
    window.cookie_edit.setText(first.cookie)
    monkeypatch.setattr(window, "_confirm_save_new_cookie", lambda _name: False)

    window._apply_qr_login_cookie("DedeUserID=10002; SESSDATA=two")

    assert len(window._account_sessions) == 2
    assert window._active_session.uid == "10002"
    assert first.cookie == "DedeUserID=10001; SESSDATA=one"


def test_qr_login_can_open_while_current_account_is_running(
    window,
    monkeypatch,
) -> None:
    opened: list[bool] = []

    class FakeQrDialog:
        def __init__(self, parent, *, on_success) -> None:
            opened.append(parent is window and callable(on_success))

        def exec(self) -> None:
            opened.append(True)

    window._active_session.controller = _FakeWorkerController()
    window._active_session.controller.is_running = True
    monkeypatch.setattr(main_window_module, "QrLoginDialog", FakeQrDialog)

    window.auto_fetch_cookie()

    assert opened == [True, True]


def test_two_accounts_can_start_and_show_running_state(window, monkeypatch) -> None:
    monkeypatch.setattr(window, "_schedule_live_watch_time_refresh", lambda: None)
    monkeypatch.setattr(window, "_schedule_task_refresh", lambda: None)

    first = window._active_session
    first.controller = _FakeWorkerController()
    first.cookie = "DedeUserID=10001; SESSDATA=one"
    first.login_state = LoginState.VALID
    window.cookie_edit.setText(first.cookie)
    window.rooms_edit.setText("111")
    window.task_ids_edit.setText("task-one")
    window.start()
    window._apply_session_runtime_health(
        first.session_id,
        RuntimeHealth(state=ApplicationState.RUNNING),
    )

    window.new_temporary_account()
    second = window._active_session
    second.controller = _FakeWorkerController()
    second.cookie = "DedeUserID=10002; SESSDATA=two"
    second.login_state = LoginState.VALID
    window.cookie_edit.setText(second.cookie)
    window.rooms_edit.setText("222")
    window.task_ids_edit.setText("task-two")
    window.start()
    window._apply_session_runtime_health(
        second.session_id,
        RuntimeHealth(state=ApplicationState.RUNNING),
    )

    assert first.controller.starts == 1
    assert second.controller.starts == 1
    assert first.controller.configs[0].thread_count == 32
    assert second.controller.configs[0].thread_count == 16
    assert first.controller.is_running
    assert second.controller.is_running
    labels = [
        window.cookie_profile_combo.itemText(index)
        for index in range(window.cookie_profile_combo.count())
    ]
    assert any("UID 10001" in label and "挂机中" in label for label in labels)
    assert any("UID 10002" in label and "挂机中" in label for label in labels)


def test_room_and_cookie_can_start_without_task_ids(window, monkeypatch) -> None:
    monkeypatch.setattr(window, "_schedule_live_watch_time_refresh", lambda: None)
    monkeypatch.setattr(window, "_schedule_task_refresh", lambda: None)
    discovery_calls: list[bool] = []
    monkeypatch.setattr(
        window,
        "auto_fetch_task_ids",
        lambda: discovery_calls.append(True),
    )

    controller = _FakeWorkerController()
    window._active_session.controller = controller
    window._active_session.cookie = "DedeUserID=10001; SESSDATA=fixture"
    window._active_session.login_state = LoginState.VALID
    window.cookie_edit.setText(window._active_session.cookie)
    window.rooms_edit.setText("123")
    window.task_ids_edit.clear()

    window.start()

    assert controller.starts == 1
    assert controller.configs[0].room_ids == [123]
    assert controller.configs[0].task_ids == []
    assert controller.configs[0].thread_count == 32
    assert not controller.configs[0].automatic_start_in_steady_mode
    assert discovery_calls == []
    assert "已直接开始挂机" in window.discovery_status_label.text()
    assert "任务进度和自动领奖暂不可用" in window.task_table.item(0, 0).text()


def test_stop_all_accounts_targets_every_workspace(window) -> None:
    first = window._active_session
    first.controller = _FakeWorkerController()
    first.controller.is_running = True
    window.new_temporary_account()
    second = window._active_session
    second.controller = _FakeWorkerController()
    second.controller.is_running = True

    window._stop_all_account_sessions()

    assert first.controller.stop_requests == 1
    assert second.controller.stop_requests == 1


def test_scope_switch_applies_run_toggle_to_current_or_all_accounts(
    window,
    monkeypatch,
) -> None:
    first = window._active_session
    first.controller = _FakeWorkerController()
    first.cookie = "DedeUserID=10001; SESSDATA=one"
    first.login_state = LoginState.VALID
    first.rooms_text = "111"
    window.cookie_edit.setText(first.cookie)
    window.rooms_edit.setText(first.rooms_text)
    window.new_temporary_account()
    second = window._active_session
    second.controller = _FakeWorkerController()
    second.cookie = "DedeUserID=10002; SESSDATA=two"
    second.login_state = LoginState.VALID
    second.rooms_text = "222"
    window.cookie_edit.setText(second.cookie)
    window.rooms_edit.setText(second.rooms_text)
    window._restore_active_session()
    monkeypatch.setattr(window, "_schedule_task_refresh", lambda: None)

    window.apply_all_switch.setChecked(False)
    window.toggle_run_scope()
    assert not first.controller.is_running
    assert second.controller.is_running
    assert window._automatic_mining_session_ids == {second.session_id}
    assert window.start_btn.text() == "停止"

    # Stop ends watching and background monitoring together, so nothing
    # can restart the account behind the user's back.
    window.toggle_run_scope()
    assert not second.controller.is_running
    assert window._automatic_mining_session_ids == set()
    assert window.start_btn.text() == "开始"

    window.apply_all_switch.setChecked(True)
    window.toggle_run_scope()
    assert first.controller.is_running
    assert second.controller.is_running
    assert first.controller.configs[-1].thread_count == 16
    assert second.controller.configs[-1].thread_count == 16
    assert window._automatic_mining_session_ids == {
        first.session_id,
        second.session_id,
    }
    assert window.start_btn.text() == "停止"

    window.toggle_run_scope()
    assert not first.controller.is_running
    assert not second.controller.is_running
    assert window._automatic_mining_session_ids == set()


def test_legacy_background_toggle_uses_unified_run_control(
    window,
    monkeypatch,
) -> None:
    first = window._active_session
    first.controller = _FakeWorkerController()
    first.cookie = "DedeUserID=10001; SESSDATA=one"
    first.login_state = LoginState.VALID
    first.rooms_text = "111"
    window.cookie_edit.setText(first.cookie)
    window.rooms_edit.setText(first.rooms_text)
    window.new_temporary_account()
    second = window._active_session
    second.controller = _FakeWorkerController()
    second.cookie = "DedeUserID=10002; SESSDATA=two"
    second.login_state = LoginState.VALID
    second.rooms_text = "222"
    window.cookie_edit.setText(second.cookie)
    window.rooms_edit.setText(second.rooms_text)
    ticks: list[bool] = []
    monkeypatch.setattr(
        window,
        "_automatic_mining_tick",
        lambda: ticks.append(True),
    )

    window.apply_all_switch.setChecked(False)
    window.toggle_background_auto_scope()
    assert window._automatic_mining_session_ids == {second.session_id}
    assert second.controller.is_running
    assert second.automatic_guard_started_at is not None
    assert not window._automatic_start_uses_steady_sessions(second)

    window.toggle_background_auto_scope()
    assert not second.controller.is_running
    assert window._automatic_mining_session_ids == set()

    window.apply_all_switch.setChecked(True)
    window.toggle_background_auto_scope()
    assert window._automatic_mining_session_ids == {
        first.session_id,
        second.session_id,
    }
    assert first.controller.is_running
    assert second.controller.is_running


def test_automatic_initial_sessions_depend_on_guard_time_not_task_start(
    window,
) -> None:
    session = window._active_session
    session.cookie = "DedeUserID=10001; SESSDATA=fixture"
    session.rooms_text = "23612045"
    session.task_started_at = datetime(
        2026, 8, 1, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai")
    )

    manual_config = window._build_session_config(session)
    guarded_config = window._build_session_config(
        session,
        automatic_start_in_steady_mode=True,
    )

    assert not manual_config.automatic_start_in_steady_mode
    assert guarded_config.automatic_start_in_steady_mode
    session.automatic_guard_started_at = 100.0
    assert not window._automatic_start_uses_steady_sessions(
        session,
        now=999.0,
    )
    assert window._automatic_start_uses_steady_sessions(
        session,
        now=1000.0,
    )


def test_background_scope_counts_armed_accounts_before_they_all_validate(
    window,
    monkeypatch,
) -> None:
    monkeypatch.setattr(window, "_schedule_task_refresh", lambda: None)
    first = window._active_session
    first.controller = _FakeWorkerController()
    first.cookie = "DedeUserID=10001; SESSDATA=one"
    first.login_state = LoginState.VALID
    first.rooms_text = "111"
    window.cookie_edit.setText(first.cookie)
    window.rooms_edit.setText(first.rooms_text)
    window.new_temporary_account()
    second = window._active_session
    second.cookie = "DedeUserID=10002; SESSDATA=two"
    second.login_state = LoginState.CHECKING
    second.rooms_text = "222"
    window._automatic_mining_session_ids.update(
        {first.session_id, second.session_id}
    )

    assert window._start_account_session(first, interactive=False)

    assert first.controller.configs[0].thread_count == 16


def test_boost_ignores_empty_workspace_when_apply_all_is_enabled(
    window,
    monkeypatch,
) -> None:
    first = window._active_session
    first.controller = _FakeWorkerController()
    first.cookie = "DedeUserID=10001; SESSDATA=one"
    window.cookie_edit.setText(first.cookie)
    window.new_temporary_account()
    empty = window._active_session
    choices: list[int] = []
    messages: list[tuple[str, str]] = []
    monkeypatch.setattr(
        window,
        "_choose_concurrency_boost_mode",
        lambda count, **_kwargs: choices.append(count) or "once",
    )
    monkeypatch.setattr(
        window,
        "_show_info",
        lambda title, message: messages.append((title, message)),
    )

    window.apply_all_switch.setChecked(True)
    window.boost_concurrency_scope()

    assert choices == [1]
    assert first.runtime_concurrency_override == 100
    assert window._build_session_config(first).thread_count == 100
    assert empty.runtime_concurrency_override is None
    assert "1 个账号" in messages[0][1]
    assert "不计时" in messages[0][1]

    window._stop_account_session(first)
    assert first.runtime_concurrency_override is None


def test_persistent_boost_switches_running_accounts_to_fixed_32(
    window,
    monkeypatch,
) -> None:
    session = window._active_session
    session.controller = _FakeWorkerController()
    session.controller.is_running = True
    session.cookie = "DedeUserID=10001; SESSDATA=one"
    window.cookie_edit.setText(session.cookie)
    persisted: list[bool] = []
    monkeypatch.setattr(
        window,
        "_choose_concurrency_boost_mode",
        lambda _count, **_kwargs: "persistent",
    )
    monkeypatch.setattr(
        window,
        "_persist_fixed_concurrency_setting",
        lambda: persisted.append(True),
    )
    monkeypatch.setattr(window, "_show_info", lambda *_args: None)

    window.boost_concurrency_scope()

    assert session.concurrency_mode == "fixed"
    assert session.thread_count == 32
    assert session.controller.fixed_session_targets == [32]
    assert persisted == [True]


def test_fixed_32_or_higher_keeps_once_boost_but_hides_persistent_choice(
    window,
    monkeypatch,
) -> None:
    session = window._active_session
    session.controller = _FakeWorkerController()
    session.cookie = "DedeUserID=10001; SESSDATA=one"
    session.concurrency_mode = "fixed"
    session.thread_count = 48
    session.runtime_concurrency_override = 100
    window.cookie_edit.setText(session.cookie)
    window.threads_spin.setValue(48)
    fixed_index = window.concurrency_mode_combo.findData("fixed")
    window.concurrency_mode_combo.setCurrentIndex(fixed_index)
    captured: list[tuple[int, bool]] = []
    monkeypatch.setattr(
        window,
        "_choose_concurrency_boost_mode",
        lambda count, **kwargs: captured.append(
            (count, kwargs["existing_fixed_high"])
        )
        or "once",
    )
    monkeypatch.setattr(window, "_show_info", lambda *_args: None)

    window.boost_concurrency_scope()

    assert captured == [(1, True)]
    assert session.thread_count == 48
    assert session.runtime_concurrency_override == 100


def test_failed_account_settings_write_restores_in_memory_override_state(
    window,
    monkeypatch,
) -> None:
    session = window._active_session
    session.cookie = "DedeUserID=10001; SESSDATA=one"
    session.temporary = False
    session.credential_id = "account-one"
    session.account_settings_saved = False
    profile = CookieProfile(
        "旧版账号",
        session.cookie,
        credential_id=session.credential_id,
    )
    window._cookie_profiles = [profile]
    monkeypatch.setattr(window, "_backup_cookie_profiles", lambda _reason: True)

    def fail_write() -> None:
        profile.settings = {"thread_count": 32}
        raise OSError("synthetic write failure")

    monkeypatch.setattr(window, "_write_cookie_profiles", fail_write)

    assert not window._persist_account_settings_for((session,))
    assert not session.account_settings_saved
    assert profile.settings == {}


def test_runtime_input_change_immediately_wakes_enabled_background_auto(
    window,
    monkeypatch,
) -> None:
    session = window._active_session
    session.next_automatic_check_at = 99_999_999_999.0
    session.automatic_guard_started_at = 1.0
    window._automatic_mining_session_ids.add(session.session_id)
    ticks: list[bool] = []
    monkeypatch.setattr(
        window,
        "_automatic_mining_tick",
        lambda: ticks.append(True),
    )

    window.rooms_edit.setText("23612045")
    window.task_ids_edit.setText("task-a")
    window._on_runtime_inputs_changed()

    assert session.rooms_text == "23612045"
    assert session.task_ids_text == "task-a"
    assert session.next_automatic_check_at == 0.0
    assert session.automatic_guard_started_at > 1.0


def test_expired_automatic_task_clears_stale_progress_and_stops_auto_runtime(
    window,
    monkeypatch,
) -> None:
    session = window._active_session
    session.controller = _FakeWorkerController()
    session.controller.is_running = True
    session.auto_started_runtime = True
    session.task_ids_text = "old-task"
    session.task_started_at = datetime(
        2026, 7, 29, 17, 30, tzinfo=ZoneInfo("Asia/Shanghai")
    )
    session.task_ends_at = datetime(
        2026, 7, 30, 17, 0, tzinfo=ZoneInfo("Asia/Shanghai")
    )
    session.latest_task_snapshot = TaskSnapshot(
        progresses=(TaskProgress("old-task", "昨日任务", 3, 300, 300),)
    )
    window._automatic_mining_session_ids.add(session.session_id)
    stopped: list[str] = []

    def stop_account(target) -> None:
        stopped.append(target.session_id)
        target.controller.is_running = False

    monkeypatch.setattr(window, "_stop_account_session", stop_account)

    window._apply_automatic_account_check(
        AutomaticAccountCheckResult(
            session_id=session.session_id,
            selection=ScheduledTaskSelection(
                None,
                "expired",
                15 * 60,
            ),
            error="仅发现已结束任务",
        )
    )

    assert stopped == [session.session_id]
    assert session.task_ids_text == ""
    assert session.task_started_at is None
    assert session.task_ends_at is None
    assert not session.latest_task_snapshot.progresses
    assert "旧任务已结束" in session.automation_status_text


@pytest.mark.parametrize("target", ["new", "existing", "empty"])
def test_pasting_cookie_preserves_original_account_workspace(window, monkeypatch, target):
    first = window._active_session
    first.cookie = "DedeUserID=10001; SESSDATA=first"
    first.temporary = False
    first.credential_id = "first"
    first.rooms_text = "111"
    first.task_ids_text = "first-task"
    first.task_progress_result = "first-progress"
    window._restore_active_session()
    original = (first.cookie, first.uid, first.rooms_text, first.task_ids_text, first.task_progress_result)
    second_cookie = "" if target == "empty" else "DedeUserID=10002; SESSDATA=second"
    if target == "existing":
        second = window._register_account_session(AccountWorkspace.temporary_account(cookie=second_cookie))
    monkeypatch.setattr(window, "_confirm_save_new_cookie", lambda _: False)
    window.cookie_edit.setText(second_cookie)
    window._prompt_save_new_cookie()
    assert (first.cookie, first.uid, first.rooms_text, first.task_ids_text, first.task_progress_result) == original
    assert window._active_session is not first
    assert window._active_session.cookie == second_cookie
    if target == "existing":
        assert window._active_session is second


@pytest.mark.parametrize("failed_save", ["_store_current_secrets", "_write_cookie_profiles"])
def test_shutdown_stops_workers_even_when_persistence_fails(window, monkeypatch, failed_save):
    stopped = []
    def fail():
        raise OSError("test storage unavailable")
    monkeypatch.setattr(window, failed_save, fail)
    monkeypatch.setattr(window, "_stop_all_account_sessions", lambda **kw: stopped.append(kw))
    window._shutdown_for_exit()
    assert stopped == [{"force": True}]
    assert not window._ui_alive


def test_failed_profile_load_cannot_overwrite_existing_metadata(window, monkeypatch):
    writes = []
    def fail(**kw):
        raise OSError("test unreadable profile")
    monkeypatch.setattr(main_window_module, "load_cookie_profile_state", fail)
    monkeypatch.setattr(main_window_module, "save_cookie_profiles", lambda *a, **kw: writes.append(a))
    window._load_cookie_profiles()
    with pytest.raises(OSError, match="加载失败"):
        window._write_cookie_profiles()
    assert writes == []


@pytest.mark.parametrize("state", [ApplicationState.DISCOVERING, ApplicationState.RUNNING])
def test_switching_accounts_invalidates_discovery(window, monkeypatch, state):
    second = window._register_account_session(AccountWorkspace.temporary_account())
    cancelled = []
    monkeypatch.setattr(window.browser_actions, "cancel_discovery", lambda: cancelled.append(True))
    window._set_application_state(state)
    first = window._active_session
    window._activate_account_session(second.session_id, remember_saved=False)
    assert cancelled == [True]
    assert first.application_state == (ApplicationState.IDLE if state == ApplicationState.DISCOVERING else state)


def test_stopping_one_broken_worker_does_not_skip_other_accounts(window, monkeypatch):
    second = window._register_account_session(AccountWorkspace.temporary_account())
    stopped = []
    def fail(**kw):
        raise RuntimeError("test failed stop")
    monkeypatch.setattr(window._active_session.controller, "request_stop", fail)
    monkeypatch.setattr(second.controller, "request_stop", lambda **kw: stopped.append(True))
    window._stop_all_account_sessions(force=True)
    assert stopped == [True]


def test_partial_progress_cannot_stop_automatic_mining(window, monkeypatch):
    session = window._active_session
    session.controller = _FakeWorkerController()
    session.controller.is_running = True
    session.auto_started_runtime = True
    window._automatic_mining_session_ids.add(session.session_id)
    group = DiscoveredTaskGroup("today", ("done", "missing"), True)
    window._apply_automatic_account_check(AutomaticAccountCheckResult(
        session_id=session.session_id,
        selection=ScheduledTaskSelection(group, "current", 900),
        snapshot=TaskSnapshot(progresses=(TaskProgress("done", "done", 3, 1, 1),)),
        live_status=1,
    ))
    assert session.controller.stop_requests == 0
    assert "全部完成" not in session.discovery_status_text


@pytest.mark.parametrize("callback", ["rewards", "watch"])
@pytest.mark.parametrize("replacement", ["task", "run"])
def test_old_reward_callback_cannot_stop_replacement_work(
    window, monkeypatch, replacement, callback
):
    session = window._active_session
    session.controller = _FakeWorkerController()
    session.cookie = "DedeUserID=10001; SESSDATA=one"
    session.login_state = LoginState.VALID
    session.rooms_text = "23612045"
    session.task_ids_text = "old"
    window._automatic_mining_session_ids.add(session.session_id)
    queued = []
    monkeypatch.setattr(window, "_post_ui_task", lambda callback, *args: queued.append((callback, args)))
    assert window._start_account_session(session, interactive=False)
    if callback == "rewards":
        session.controller.on_rewards_settled(("old",))
    else:
        session.controller.on_watch_completed(("old",), False)
    if replacement == "task":
        session.task_ids_text = "new"
    else:
        session.controller.is_running = False
        assert window._start_account_session(session, interactive=False)
    for callback, args in queued:
        callback(*args)
    assert session.controller.stop_requests == 0


@pytest.mark.parametrize("dates", ["current", "future", "expired", "unknown"])
def test_event_monitor_claims_across_tabs_and_sorts_by_live_reward_state(window, monkeypatch, dates):
    from datetime import timedelta

    session = window._active_session
    session.controller = _FakeWorkerController()
    window.rooms_edit.setText(str(main_window_module.OVERWATCH_ESPORTS_ROOM_ID))
    window.cookie_edit.setText("bili_jct=fixture")
    session.cookie = window.cookie_edit.text()
    session.login_state = LoginState.VALID
    monkeypatch.setattr(window, "_automatic_mining_tick", lambda: None)
    window.start()
    assert session.session_id in window._automatic_mining_session_ids
    assert session.controller.is_running
    today = datetime.now(ZoneInfo("Asia/Shanghai")).replace(hour=0, minute=0, second=0, microsecond=0)
    first = today + timedelta(days={"current": 0, "future": 3, "expired": -10, "unknown": 0}[dates])
    groups = tuple(
        DiscoveredTaskGroup(label, (key,), i == 0,
                            None if dates == "unknown" else first + timedelta(days=i),
                            None if dates == "unknown" else first + timedelta(days=i + 1),
                            dates != "unknown", "timer")
        for i, (label, key) in enumerate([("DAY1-2", "old"), ("DAY3", "three"), ("DAY4", "four")])
    )
    samples = iter([0, 0, 5, None, 3, "error"])
    attempts = []
    reads = []
    full_now_ready = False

    class AccountClient:
        async def get_task_progress(self, ids, *, allow_missing):
            assert allow_missing
            reads.append(tuple(ids))
            minutes = next(samples)
            if minutes == "error":
                raise OSError("奖励服务暂不可用")
            nodes = [
                TaskCheckpointProgress("spray", "喷漆", 2, 8, 10),
                TaskCheckpointProgress("badge", "徽章", 2 if full_now_ready else 1, 15, 15),
                TaskCheckpointProgress("skin", "皮肤", 1, 15, 30),
            ]
            progress = [TaskProgress("three", "观赛", 1, 15, 30, nodes),
                        TaskProgress("old", "旧奖励", 3, 60, 60)]
            if minutes is not None:
                progress.append(TaskProgress("timer", "计时器", 2, minutes, 480))
            return progress  # DAY4 has not been returned for this account.

        async def get_live_room_info(self, room_id):
            return SimpleNamespace(live_status=1)

        async def receive_all_mission_rewards(self, ids, *, can_claim):
            assert can_claim()
            attempts.append(tuple(ids))
            return [SimpleNamespace(task_id=key, success=len(attempts) != 1) for key in ids]

        async def close(self):
            pass

    monkeypatch.setattr(main_window_module, "BilibiliClient", lambda _: AccountClient())
    monkeypatch.setattr(main_window_module.webbrowser, "open", lambda *_: pytest.fail("unexpected player"))
    monkeypatch.setattr(
        window,
        "_post_ui_task",
        lambda callback, *args: callback(*args),
    )
    monkeypatch.setattr(window, "_automatic_discovery_service", SimpleNamespace(
        discover=lambda *a, **kw: SimpleNamespace(groups=groups, message=""),
    ))

    def poll():
        window._run_automatic_account_check(
            session.session_id, session.configuration_generation, session.cookie,
            main_window_module.OVERWATCH_ESPORTS_ROOM_ID,
            session.controller.is_running,
        )
        return [(window.task_table.item(i, 0).text(), window.task_table.item(i, 4).text())
                for i in range(window.task_table.rowCount())]

    rows = poll()
    assert attempts == [("spray",)]
    assert rows == [("DAY3 · 观赛 · 喷漆", "待领取"), ("DAY3 · 观赛 · 徽章", "等待服务器确认"),
                    ("DAY3 · 观赛 · 皮肤", "完成后自动领取"), ("DAY1-2 · 旧奖励", "已领取")]
    rows = poll()
    assert attempts == [("spray",), ("spray",)] and not session.event_timer_advancing
    assert rows[0] == ("DAY3 · 观赛 · 徽章", "等待服务器确认")
    assert rows[-1] == ("DAY3 · 观赛 · 喷漆", "已领取")
    full_now_ready = True
    rows = poll()
    assert rows[0] == ("DAY3 · 观赛 · 皮肤", "完成后自动领取")
    assert session.event_timer_advancing and session.event_timer_minutes == 5
    assert session.next_automatic_check_at - session.last_automatic_check_at == session.task_query_interval_seconds
    poll()
    poll()
    assert attempts == [("spray",), ("spray",), ("badge",)]
    assert poll() == rows and "奖励服务暂不可用" in session.automation_status_text
    assert reads == [("old", "three", "four", "timer")] * 6
    assert session.event_timer_minutes == 3 and session.event_groups == groups
    assert session.controller.is_running
    assert session.controller.configs[0].task_ids == []
    assert ["old", "three", "four"] in session.controller.task_id_updates


def test_event_timer_increase_starts_the_original_runtime(window):
    session = window._active_session
    session.controller = _FakeWorkerController()
    session.cookie = "bili_jct=fixture"
    session.login_state = LoginState.VALID
    session.rooms_text = str(main_window_module.OVERWATCH_ESPORTS_ROOM_ID)
    window._automatic_mining_session_ids.add(session.session_id)
    window._restore_active_session()

    group = DiscoveredTaskGroup(
        "DAY3",
        ("day3",),
        daily_timer_id="timer",
    )
    window._set_event_reward_groups(session, (group,))
    session.observe_event_timer(
        datetime.now(ZoneInfo("Asia/Shanghai")).date(),
        30,
    )
    task = TaskProgress(
        "day3",
        "DAY3 观赛",
        1,
        30,
        60,
        [TaskCheckpointProgress("day3-60", "60 分钟", 1, 30, 60)],
    )

    window._apply_automatic_account_check(
        AutomaticAccountCheckResult(
            session_id=session.session_id,
            selection=ScheduledTaskSelection(group, "calendar", 900),
            generation=session.configuration_generation,
            snapshot=TaskSnapshot(progresses=(task,)),
            live_status=1,
            event_groups=(group,),
            checked_on=datetime.now(ZoneInfo("Asia/Shanghai")).date(),
            timer_minutes=31,
        )
    )

    assert session.controller.starts == 1
    assert session.controller.configs[0].task_ids == ["day3"]
    assert not session.controller.configs[0].automatic_start_in_steady_mode
    assert session.controller.is_running
    assert "已启动原版挂机" in session.automation_status_text


def test_unchanged_event_timer_keeps_the_runtime_idle(window):
    session = window._active_session
    session.controller = _FakeWorkerController()
    session.cookie = "bili_jct=fixture"
    session.login_state = LoginState.VALID
    session.rooms_text = str(main_window_module.OVERWATCH_ESPORTS_ROOM_ID)
    window._automatic_mining_session_ids.add(session.session_id)
    window._restore_active_session()

    group = DiscoveredTaskGroup("DAY3", ("day3",), daily_timer_id="timer")
    window._set_event_reward_groups(session, (group,))
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    session.observe_event_timer(today, 30)
    task = TaskProgress("day3", "DAY3 观赛", 1, 30, 60)

    window._apply_automatic_account_check(
        AutomaticAccountCheckResult(
            session_id=session.session_id,
            selection=ScheduledTaskSelection(group, "calendar", 900),
            generation=session.configuration_generation,
            snapshot=TaskSnapshot(progresses=(task,)),
            live_status=1,
            event_groups=(group,),
            checked_on=today,
            timer_minutes=30,
        )
    )

    assert session.controller.starts == 0
    assert not session.controller.is_running
    assert not session.event_timer_advancing
    assert "最低保留 1 路心跳" in session.automation_status_text


def test_new_claimable_event_reward_starts_the_original_runtime(window):
    session = window._active_session
    session.controller = _FakeWorkerController()
    session.cookie = "bili_jct=fixture"
    session.login_state = LoginState.VALID
    session.rooms_text = str(main_window_module.OVERWATCH_ESPORTS_ROOM_ID)
    window._automatic_mining_session_ids.add(session.session_id)
    window._restore_active_session()

    group = DiscoveredTaskGroup("DAY3", ("day3",), daily_timer_id="timer")
    window._set_event_reward_groups(session, (group,))
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    session.observe_event_timer(today, 30)
    task = TaskProgress(
        "day3",
        "DAY3 观赛",
        1,
        30,
        60,
        [TaskCheckpointProgress("ready", "30 分钟", 2, 30, 30)],
    )

    window._apply_automatic_account_check(
        AutomaticAccountCheckResult(
            session_id=session.session_id,
            selection=ScheduledTaskSelection(group, "calendar", 900),
            generation=session.configuration_generation,
            snapshot=TaskSnapshot(progresses=(task,)),
            live_status=1,
            claimable_ids=("ready",),
            event_groups=(group,),
            checked_on=today,
            timer_minutes=30,
        )
    )

    assert session.controller.starts == 1
    assert session.controller.is_running
    assert "已启动原版挂机" in session.automation_status_text


def test_event_monitor_claims_ready_reward_while_manual_runtime_is_running(
    window, monkeypatch,
):
    from datetime import timedelta

    session = window._active_session
    session.controller = _FakeWorkerController()
    session.controller.is_running = True
    session.run_owner = RunOwner.MANUAL
    session.cookie = "bili_jct=fixture"
    session.rooms_text = str(main_window_module.OVERWATCH_ESPORTS_ROOM_ID)
    window._automatic_mining_session_ids.add(session.session_id)

    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    group = DiscoveredTaskGroup(
        "DAY3",
        ("three",),
        start_at=now - timedelta(hours=1),
        end_at=now + timedelta(hours=1),
        calendar_only=True,
        daily_timer_id="timer",
    )
    claim_calls = []

    class RunningAccountClient:
        async def get_task_progress(self, ids, *, allow_missing):
            assert ids == ["three", "timer"] and allow_missing
            return [
                TaskProgress(
                    "three",
                    "DAY3 观赛",
                    1,
                    30,
                    60,
                    [TaskCheckpointProgress("ready", "30 分钟", 2, 30, 30)],
                ),
                TaskProgress("timer", "计时器", 1, 30, 480),
            ]

        async def get_live_room_info(self, room_id):
            return SimpleNamespace(live_status=1)

        async def receive_all_mission_rewards(self, ids, *, can_claim):
            assert can_claim()
            claim_calls.append(tuple(ids))
            return [SimpleNamespace(task_id=ids[0], success=True)]

        async def close(self):
            pass

    monkeypatch.setattr(
        main_window_module, "BilibiliClient", lambda _cookie: RunningAccountClient()
    )
    monkeypatch.setattr(
        window,
        "_automatic_discovery_service",
        SimpleNamespace(
            discover=lambda *args, **kwargs: SimpleNamespace(
                groups=(group,), message=""
            )
        ),
    )
    delivered = []
    monkeypatch.setattr(
        window,
        "_post_ui_task",
        lambda callback, result: (delivered.append(result), callback(result)),
    )

    window._run_automatic_account_check(
        session.session_id,
        session.configuration_generation,
        session.cookie,
        main_window_module.OVERWATCH_ESPORTS_ROOM_ID,
        True,
    )

    assert claim_calls == [("ready",)]
    assert delivered[0].claimed_ids == ("ready",)
    assert session.event_groups == (group,)
    assert session.event_claimed_ids == {"ready"}
    assert session.controller.is_running
    assert session.controller.task_id_updates[-1] == ["three"]


def test_ordinary_background_claim_stays_owned_by_running_runtime(
    window, monkeypatch,
):
    session = window._active_session
    session.controller = _FakeWorkerController()
    session.controller.is_running = True
    session.run_owner = RunOwner.MANUAL
    window._automatic_mining_session_ids.add(session.session_id)
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    group = DiscoveredTaskGroup(
        "current",
        ("parent",),
        start_at=now.replace(hour=0, minute=0, second=0, microsecond=0),
        end_at=now.replace(hour=23, minute=59, second=59, microsecond=999999),
    )
    claim_calls = []

    class RuntimeOwnedClient:
        async def get_task_progress(self, ids):
            return [TaskProgress("parent", "任务", 2, 1, 1)]

        async def get_live_room_info(self, room_id):
            return SimpleNamespace(live_status=1)

        async def receive_all_mission_rewards(self, ids):
            claim_calls.append(tuple(ids))
            return []

        async def close(self):
            pass

    monkeypatch.setattr(
        main_window_module, "BilibiliClient", lambda _cookie: RuntimeOwnedClient()
    )
    monkeypatch.setattr(
        window,
        "_automatic_discovery_service",
        SimpleNamespace(
            discover=lambda *args, **kwargs: SimpleNamespace(
                groups=(group,), message=""
            )
        ),
    )
    monkeypatch.setattr(window, "_post_ui_task", lambda *args: None)

    window._run_automatic_account_check(
        session.session_id,
        session.configuration_generation,
        "fixture",
        123,
        True,
    )

    assert claim_calls == []


def test_manual_event_discovery_and_claim_use_all_reward_groups(window, monkeypatch):
    from bilibili_drops_miner.task_discovery import TaskDiscoveryService

    session = window._active_session
    groups = (DiscoveredTaskGroup("DAY1-2", ("old",), True, daily_timer_id="timer"),
              DiscoveredTaskGroup("DAY3", ("new",), daily_timer_id="timer"))
    reads, claims = [], []
    monkeypatch.setattr(session.task_controller, "refresh", lambda **_: reads.append(session.task_controller._get_task_ids()))
    monkeypatch.setattr(session.task_controller, "claim_rewards", lambda: claims.append(session.task_controller._get_task_ids()))
    monkeypatch.setattr(main_window_module.webbrowser, "open", lambda *_: pytest.fail("unexpected player"))
    window.browser_actions._handle_background_discovery(TaskDiscoveryService._result_from_groups(123, groups))
    window.claim_rewards()
    assert reads == claims == [["old", "new"]]
    assert session.event_groups == groups and session.task_ids_text == ""
    window._apply_auto_room_id(456)
    assert not session.event_groups and not session.task_controller._get_task_ids()


def test_event_check_rebases_timer_at_beijing_midnight_and_discards_old_result(window, monkeypatch):
    from datetime import timedelta

    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    yesterday = today - timedelta(days=1)
    session = window._active_session
    group = DiscoveredTaskGroup("DAY1-2", ("old",), daily_timer_id="timer")
    window._automatic_mining_session_ids.add(session.session_id)
    scheduled = []
    monkeypatch.setattr(main_window_module.QTimer, "singleShot", lambda delay, fn: scheduled.append(delay))
    window._set_event_reward_groups(session, (group,))
    session.observe_event_timer(yesterday, 20)
    session.observe_event_timer(yesterday, 30)
    session.event_claimed_ids = frozenset(["old"])
    result = AutomaticAccountCheckResult(
        session.session_id, ScheduledTaskSelection(group, "calendar", 900),
        generation=session.configuration_generation, event_groups=(group,), checked_on=yesterday, timer_minutes=35,
    )
    window._apply_automatic_account_check(result)
    assert scheduled == [0] and session.event_timer_minutes == 30
    window._apply_automatic_account_check(replace(result, checked_on=today, timer_minutes=1))
    assert session.event_timer_minutes == 1 and not session.event_timer_advancing
    assert not session.event_claimed_ids


def test_manual_refresh_wakes_armed_event_claims_without_skipping_failed_claim_backoff(window, monkeypatch):
    session = window._active_session
    group = DiscoveredTaskGroup("DAY3", ("task",))
    window._set_event_reward_groups(session, (group,))
    scheduled = []
    monkeypatch.setattr(main_window_module.QTimer, "singleShot", lambda delay, fn: scheduled.append(delay))
    snapshot = TaskSnapshot(progresses=(TaskProgress("task", "观赛", 2, 1, 1),))
    session.task_controller._set_task_snapshot(snapshot)
    assert not scheduled
    window._automatic_mining_session_ids.add(session.session_id)
    session.task_controller._set_task_snapshot(snapshot)
    assert scheduled == [0]
    session.event_retry_ids = frozenset(["task"])
    session.task_controller._set_task_snapshot(snapshot)
    assert scheduled == [0]


def test_background_claim_results_follow_ids_instead_of_response_order(window, monkeypatch):
    session = window._active_session
    group = DiscoveredTaskGroup("current", ("parent",), True)
    first = TaskCheckpointProgress("first", "first", 2, 1, 1)
    second = TaskCheckpointProgress("second", "second", 2, 1, 1)
    progress = TaskProgress("parent", "parent", 2, 1, 1, [first, second])
    captured = []

    class FakeClient:
        async def get_task_progress(self, task_ids):
            assert task_ids == ["parent"]
            return [progress]

        async def get_live_room_info(self, room_id):
            return SimpleNamespace(live_status=1)

        async def receive_all_mission_rewards(self, task_ids):
            assert task_ids == ["first", "second"]
            return [
                SimpleNamespace(task_id="second", success=True),
                SimpleNamespace(task_id="first", success=False),
            ]

        async def close(self):
            pass

    monkeypatch.setattr(main_window_module, "BilibiliClient", lambda _: FakeClient())
    monkeypatch.setattr(window, "_automatic_discovery_service", SimpleNamespace(
        discover=lambda *args, **kwargs: SimpleNamespace(groups=(group,), message=""),
    ))
    monkeypatch.setattr(window, "_post_ui_task", lambda callback, result: captured.append(result))
    # Background claims only happen while monitoring is armed.
    window._automatic_mining_session_ids.add(session.session_id)
    window._run_automatic_account_check(
        session.session_id, session.configuration_generation, "synthetic", 123, False,
    )
    assert len(captured) == 1
    assert not captured[0].error
    assert first.status == 2
    assert second.status == 3


def test_stale_automatic_result_cannot_overwrite_new_configuration(
    window,
    monkeypatch,
) -> None:
    session = window._active_session
    session.configuration_generation = 2
    session.task_ids_text = "new-task"
    session.automatic_check_inflight = True
    window._automatic_mining_session_ids.add(session.session_id)
    ticks: list[bool] = []
    monkeypatch.setattr(
        window,
        "_automatic_mining_tick",
        lambda: ticks.append(True),
    )
    group = DiscoveredTaskGroup("旧任务", ("old-task",), active=True)

    window._apply_automatic_account_check(
        AutomaticAccountCheckResult(
            session_id=session.session_id,
            selection=ScheduledTaskSelection(group, "current", 15 * 60),
            generation=1,
            snapshot=TaskSnapshot(
                progresses=(TaskProgress("old-task", "旧任务", 1, 0, 60),)
            ),
            live_status=1,
        )
    )

    assert session.task_ids_text == "new-task"
    assert not session.latest_task_snapshot.progresses
    assert session.next_automatic_check_at == 0.0
    assert session.automation_state == AutomationState.ARMED


def test_background_check_does_not_stop_manual_run_for_future_task(
    window,
    monkeypatch,
) -> None:
    session = window._active_session
    session.controller = _FakeWorkerController()
    session.controller.is_running = True
    session.run_owner = RunOwner.MANUAL
    window._automatic_mining_session_ids.add(session.session_id)
    stopped: list[str] = []
    monkeypatch.setattr(
        window,
        "_stop_account_session",
        lambda target: stopped.append(target.session_id),
    )
    group = DiscoveredTaskGroup(
        "测试任务",
        ("daily",),
        active=True,
        start_at=datetime(2026, 8, 2, 10, tzinfo=ZoneInfo("Asia/Shanghai")),
        end_at=datetime(2026, 8, 2, 13, tzinfo=ZoneInfo("Asia/Shanghai")),
    )

    window._apply_automatic_account_check(
        AutomaticAccountCheckResult(
            session_id=session.session_id,
            selection=ScheduledTaskSelection(group, "future", 15 * 60),
            live_status=1,
        )
    )

    assert stopped == []
    assert session.controller.is_running
    assert session.automation_state == AutomationState.WAITING_TASK


def test_loading_settings_stops_auto_runtime_but_preserves_manual_runtime(
    window,
) -> None:
    manual = window._active_session
    manual.controller = _FakeWorkerController()
    manual.controller.is_running = True
    manual.run_owner = RunOwner.MANUAL
    manual.cookie = "DedeUserID=10001; SESSDATA=one"
    window.new_temporary_account()
    automatic = window._active_session
    automatic.controller = _FakeWorkerController()
    automatic.controller.is_running = True
    automatic.run_owner = RunOwner.AUTO
    automatic.cookie = "DedeUserID=10002; SESSDATA=two"
    window._automatic_mining_session_ids.update(
        {manual.session_id, automatic.session_id}
    )

    window._apply_stored_config_values(
        main_window_module.values_from_config_data(
            {
                "room_ids": [23612045],
                "thread_count": 16,
                "concurrency_policy_version": 2,
            }
        )
    )

    assert manual.controller.is_running
    assert manual.run_owner == RunOwner.MANUAL
    assert not automatic.controller.is_running
    assert automatic.run_owner == RunOwner.NONE
    assert not window._automatic_mining_session_ids
    assert manual.automation_state == AutomationState.OFF
    assert automatic.automation_state == AutomationState.OFF


# ---------- completed-watch shutdown and background monitoring ----------


def _monitored_running_session(window, monkeypatch, *, task_ids="daily"):
    monkeypatch.setattr(window, "_schedule_task_refresh", lambda: None)
    monkeypatch.setattr(window, "_automatic_mining_tick", lambda: None)
    monkeypatch.setattr(
        window, "_post_ui_task", lambda callback, *args: callback(*args)
    )
    session = window._active_session
    session.controller = _FakeWorkerController()
    session.cookie = "DedeUserID=10001; SESSDATA=one"
    session.login_state = LoginState.VALID
    session.rooms_text = "23612045"
    session.task_ids_text = task_ids
    window._restore_active_session()
    window.toggle_run_scope()
    assert session.controller.is_running
    assert session.session_id in window._automatic_mining_session_ids
    window._apply_session_runtime_health(
        session.session_id, RuntimeHealth(state=ApplicationState.RUNNING)
    )
    return session


def _current_check(session, group, progresses, *, live_status=1, **extra):
    return AutomaticAccountCheckResult(
        session_id=session.session_id,
        selection=ScheduledTaskSelection(group, "current", 15 * 60),
        generation=session.configuration_generation,
        snapshot=TaskSnapshot(progresses=tuple(progresses)),
        live_status=live_status,
        **extra,
    )


def test_full_watch_progress_with_unclaimed_reward_closes_watch_and_keeps_monitoring(
    window,
    monkeypatch,
) -> None:
    monkeypatch.setattr(main_window_module, "time", lambda: 10_000.0)
    session = _monitored_running_session(window, monkeypatch)
    session.next_automatic_check_at = 10_000.0 + 900

    # The runtime's task monitor reports full progress with a failed claim.
    session.controller.on_watch_completed(("daily",), False)

    assert not session.controller.is_running
    assert session.controller.stop_requests == 1
    assert session.session_id in window._automatic_mining_session_ids
    assert session.completion_auto_stop_key == window._completion_run_key(["daily"])
    # Claim retries move to background monitoring right away.
    assert session.next_automatic_check_at == 10_000.0 + 60
    assert "尚有奖励未领取" in session.automation_status_text
    assert "已全部领取" not in session.automation_status_text
    assert window.runtime_state_label.text() == "持续监测任务中"
    assert window.start_btn.text() == "停止监测"


def test_unmonitored_runtime_keeps_watching_until_rewards_settle(
    window,
    monkeypatch,
) -> None:
    session = _monitored_running_session(window, monkeypatch)
    # e.g. "加载设置" disarms monitoring but keeps a manual run.
    window._automatic_mining_session_ids.clear()

    session.controller.on_watch_completed(("daily",), False)
    assert session.controller.is_running
    assert "观看连接会保持到奖励领取成功" in session.automation_status_text

    session.controller.on_rewards_settled(("daily",))
    assert not session.controller.is_running


def test_background_check_closes_finished_watch_when_callback_was_lost(
    window,
    monkeypatch,
) -> None:
    monkeypatch.setattr(main_window_module, "time", lambda: 20_000.0)
    session = _monitored_running_session(window, monkeypatch)
    group = DiscoveredTaskGroup("今日任务", ("daily",), active=True)

    window._apply_automatic_account_check(
        _current_check(session, group, [TaskProgress("daily", "观看", 2, 60, 60)])
    )

    assert session.controller.stop_requests == 1
    assert not session.controller.is_running
    assert session.session_id in window._automatic_mining_session_ids
    assert session.completion_auto_stop_key == window._completion_run_key(["daily"])
    assert session.next_automatic_check_at == 20_000.0 + 60
    assert "待领取" in session.automation_status_text


def test_claimed_but_lagging_progress_does_not_restart_watching(
    window,
    monkeypatch,
) -> None:
    session = _monitored_running_session(window, monkeypatch)
    session.controller.on_watch_completed(("daily",), True)
    assert not session.controller.is_running
    group = DiscoveredTaskGroup("今日任务", ("daily",), active=True)

    window._apply_automatic_account_check(
        _current_check(session, group, [TaskProgress("daily", "观看", 3, 50, 60)])
    )

    assert session.controller.starts == 1
    assert "全部领取" in session.automation_status_text


def test_monitoring_restarts_watching_only_for_a_new_task(window, monkeypatch) -> None:
    session = _monitored_running_session(window, monkeypatch, task_ids="old")
    session.controller.on_watch_completed(("old",), True)
    assert not session.controller.is_running
    old_group = DiscoveredTaskGroup("旧任务", ("old",), active=True)

    window._apply_automatic_account_check(
        _current_check(session, old_group, [TaskProgress("old", "旧", 3, 60, 60)])
    )
    assert session.controller.starts == 1

    new_group = DiscoveredTaskGroup("新任务", ("new",), active=True)
    window._apply_automatic_account_check(
        _current_check(session, new_group, [TaskProgress("new", "新", 0, 0, 60)])
    )

    assert session.controller.starts == 2
    assert session.controller.is_running
    assert session.run_owner == RunOwner.AUTO
    assert session.controller.configs[-1].task_ids == ["new"]
    assert not session.completion_auto_stop_bypass

    # The new task's completion stops this automatic run again.
    session.controller.on_watch_completed(("new",), False)
    assert not session.controller.is_running
    assert session.session_id in window._automatic_mining_session_ids


def test_failed_background_checks_back_off_and_leave_watching_alone(
    window,
    monkeypatch,
) -> None:
    clock = [30_000.0]
    monkeypatch.setattr(main_window_module, "time", lambda: clock[0])
    session = _monitored_running_session(window, monkeypatch)

    delays = []
    for _ in range(4):
        window._apply_automatic_account_check(
            AutomaticAccountCheckResult(
                session_id=session.session_id,
                selection=ScheduledTaskSelection(None, "none", 15 * 60),
                generation=session.configuration_generation,
                error="synthetic timeout",
            )
        )
        delays.append(session.next_automatic_check_at - clock[0])

    assert delays == [120, 300, 900, 900]
    assert session.automation_state == AutomationState.COOLDOWN
    assert session.controller.is_running
    assert session.session_id in window._automatic_mining_session_ids
    assert "自动重试" in session.automation_status_text

    group = DiscoveredTaskGroup("今日任务", ("daily",), active=True)
    window._apply_automatic_account_check(
        _current_check(session, group, [TaskProgress("daily", "观看", 0, 10, 60)])
    )
    assert session.automatic_check_failures == 0
    assert session.controller.is_running


def test_background_check_without_tasks_waits_instead_of_staying_checking(
    window,
) -> None:
    session = window._active_session
    window._automatic_mining_session_ids.add(session.session_id)
    session.automatic_check_inflight = True
    session.automation_state = AutomationState.CHECKING

    window._apply_automatic_account_check(
        AutomaticAccountCheckResult(
            session_id=session.session_id,
            selection=ScheduledTaskSelection(None, "none", 15 * 60),
            generation=session.configuration_generation,
        )
    )

    assert session.automation_state == AutomationState.WAITING_TASK
    assert "暂未发现" in session.automation_status_text
    assert window.runtime_state_label.text() == "持续监测任务中"


def test_background_claims_after_watch_end_retry_and_notify(
    window,
    monkeypatch,
) -> None:
    session = window._active_session
    session.configuration_generation = 3
    group = DiscoveredTaskGroup("今日任务", ("parent",), True)
    first = TaskCheckpointProgress("first", "60分钟", 2, 60, 60, "头像框", 1)
    second = TaskCheckpointProgress("second", "120分钟", 2, 120, 120, "喷漆", 1)
    progress = TaskProgress("parent", "观看直播", 2, 120, 120, [first, second])
    notices: list[tuple[str, str]] = []
    captured = []

    class FakeClient:
        async def get_task_progress(self, task_ids):
            return [progress]

        async def get_live_room_info(self, room_id):
            return SimpleNamespace(live_status=1)

        async def receive_all_mission_rewards(self, task_ids):
            return [
                SimpleNamespace(task_id="first", success=True),
                SimpleNamespace(task_id="second", success=False),
            ]

        async def close(self):
            pass

    class FakeNotifier:
        def __init__(self, urls):
            assert urls == ["tgram://synthetic/1"]

        def notify(self, *, title, body):
            notices.append((title, body))
            return True

    monkeypatch.setattr(main_window_module, "BilibiliClient", lambda _: FakeClient())
    monkeypatch.setattr(main_window_module, "MultiPlatformNotifier", FakeNotifier)
    monkeypatch.setattr(window, "_automatic_discovery_service", SimpleNamespace(
        discover=lambda *args, **kwargs: SimpleNamespace(groups=(group,), message=""),
    ))
    monkeypatch.setattr(window, "_post_ui_task", lambda callback, result: captured.append(result))
    window._automatic_mining_session_ids.add(session.session_id)

    window._run_automatic_account_check(
        session.session_id,
        3,
        "synthetic",
        123,
        False,
        notify_urls=("tgram://synthetic/1",),
        account_label="测试账号",
        room_ids=(123,),
    )

    result = captured[0]
    assert result.claim_attempted == 2
    assert result.claimed_ids == ("first",)
    assert len(notices) == 1
    assert notices[0][0] == "Bilibili 掉宝奖励已领取"
    assert "60分钟" in notices[0][1] and "120分钟" not in notices[0][1]

    monkeypatch.setattr(main_window_module, "time", lambda: 40_000.0)
    window._apply_automatic_account_check(result)
    assert session.background_claim_failures == 1
    assert session.next_automatic_check_at == 40_000.0 + 60
    assert session.task_phase == main_window_module.TaskPhase.COMPLETED
    assert session.controller.is_running is False


def test_stop_disarms_monitoring_so_inflight_check_cannot_restart(
    window,
    monkeypatch,
) -> None:
    session = _monitored_running_session(window, monkeypatch)
    window.toggle_run_scope()
    assert not session.controller.is_running
    assert window._automatic_mining_session_ids == set()
    assert window.runtime_state_label.text() == "未运行"
    assert "后台检测" not in window.discovery_status_label.text()

    group = DiscoveredTaskGroup("今日任务", ("daily",), active=True)
    window._apply_automatic_account_check(
        _current_check(session, group, [TaskProgress("daily", "观看", 0, 10, 60)])
    )

    assert session.controller.starts == 1
    assert session.automation_state == AutomationState.OFF


def test_tray_stop_all_also_disarms_background_monitoring(window, monkeypatch) -> None:
    session = _monitored_running_session(window, monkeypatch)
    idle = window._register_account_session(AccountWorkspace.temporary_account())
    window._automatic_mining_session_ids.add(idle.session_id)

    window.stop_all()

    assert not session.controller.is_running
    assert window._automatic_mining_session_ids == set()


def test_background_account_completion_leaves_active_account_untouched(
    window,
    monkeypatch,
) -> None:
    monkeypatch.setattr(window, "_schedule_task_refresh", lambda: None)
    monkeypatch.setattr(window, "_automatic_mining_tick", lambda: None)
    monkeypatch.setattr(
        window, "_post_ui_task", lambda callback, *args: callback(*args)
    )
    first = window._active_session
    first.controller = _FakeWorkerController()
    first.cookie = "DedeUserID=10001; SESSDATA=one"
    first.login_state = LoginState.VALID
    first.rooms_text = "111"
    first.task_ids_text = "first-task"
    window._restore_active_session()
    window.toggle_run_scope()
    window.new_temporary_account()
    second = window._active_session
    second.controller = _FakeWorkerController()
    second.cookie = "DedeUserID=10002; SESSDATA=two"
    second.login_state = LoginState.VALID
    second.rooms_text = "222"
    second.task_ids_text = "second-task"
    window._restore_active_session()
    window.toggle_run_scope()
    window._activate_account_session(first.session_id, remember_saved=False)

    second.controller.on_watch_completed(("second-task",), False)

    assert not second.controller.is_running
    assert first.controller.is_running
    assert window._automatic_mining_session_ids == {
        first.session_id,
        second.session_id,
    }
    assert window.cookie_profile_combo.currentData() == first.session_id
    assert window.cookie_edit.text() == first.cookie
    labels = [
        window.cookie_profile_combo.itemText(index)
        for index in range(window.cookie_profile_combo.count())
    ]
    assert any("UID 10002" in label and "监测中" in label for label in labels)


# Regression coverage from the independent program audit.
@pytest.mark.parametrize('change', ['configuration', 'disable_monitoring', 'stop_then_rearm', 'replace_session', 'runtime_started_during_query'])
def test_obsolete_background_check_does_not_claim(window, monkeypatch, change):
    session = window._active_session
    window._automatic_mining_session_ids.add(session.session_id)
    claims = []
    group = DiscoveredTaskGroup('Synthetic old task', ('old-task',), True)

    class Client:
        async def get_task_progress(self, task_ids):
            assert task_ids == ['old-task']
            if change == 'configuration':
                session.configuration_generation += 1
                session.task_ids_text = 'replacement-task'
            elif change == 'disable_monitoring':
                window._automatic_mining_session_ids.discard(session.session_id)
            elif change == 'stop_then_rearm':
                window._stop_continuous_scope((session,), disable_monitoring=True)
                window._automatic_mining_session_ids.add(session.session_id)
            elif change == 'replace_session':
                window._account_sessions[session.session_id] = replace(session)
            elif change == 'runtime_started_during_query':
                session.controller = _FakeWorkerController()
                session.controller.is_running = True
            return [TaskProgress('old-task', 'Synthetic task', 2, 60, 60)]

        async def get_live_room_info(self, room_id):
            return SimpleNamespace(live_status=1)

        async def receive_all_mission_rewards(self, task_ids):
            claims.extend(task_ids)
            return []

        async def close(self):
            pass

    monkeypatch.setattr(main_window_module, 'BilibiliClient', lambda _: Client())
    monkeypatch.setattr(window, '_automatic_discovery_service', SimpleNamespace(
        discover=lambda *args, **kwargs: SimpleNamespace(groups=(group,), message=''),
    ))
    monkeypatch.setattr(window, '_post_ui_task', lambda *args: None)
    window._run_automatic_account_check(
        session.session_id, session.configuration_generation, 'synthetic', 123, False,
    )
    assert claims == []


def test_tray_stop_all_disarms_idle_monitored_accounts(window):
    first = window._active_session
    window.new_temporary_account()
    second = window._active_session
    window._automatic_mining_session_ids.update((first.session_id, second.session_id))
    first.automatic_check_inflight = True

    window.stop_all()

    assert not window._automatic_mining_session_ids


@pytest.mark.parametrize("next_id", ["new-task", "old-task"])
def test_future_task_does_not_reuse_previous_task_snapshot(window, next_id):
    session=window._active_session
    window._automatic_mining_session_ids.add(session.session_id)
    session.task_ids_text="old-task"
    old=TaskSnapshot(progresses=(TaskProgress("old-task","Old completed reward",3,60,60),))
    window._apply_session_task_snapshot(session.session_id,old)
    group=DiscoveredTaskGroup("Tomorrow",(next_id,),False)
    window._apply_automatic_account_check(AutomaticAccountCheckResult(
        session_id=session.session_id,
        generation=session.configuration_generation,
        selection=ScheduledTaskSelection(group,"future",900),
    ))
    assert session.task_ids_text==next_id
    assert not session.latest_task_snapshot.progresses
    assert "Old completed reward" not in " ".join(window.task_table.item(row,0).text() for row in range(window.task_table.rowCount()) if window.task_table.item(row,0))
