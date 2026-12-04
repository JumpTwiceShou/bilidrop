"""Compare two source trees with the same offline activity and Qt workloads."""

import argparse
import json
import os
from pathlib import Path
from statistics import median
import sys
from timeit import repeat
from unittest.mock import patch


def measure(label, operation, *, calls):
    operation()
    times = repeat(operation, repeat=7, number=calls)
    print(f"{label}: {median(times) * 1000 / calls:.4f} ms")


def activity_page(count, *, minified):
    nodes = [{"taskId": f"watch-{i}"} for i in range(count)]
    state = {
        "layerTree": [
            {"name": "EraTasklistPc", "props": {"tasklist": nodes, "enabled": True}}
        ]
    }
    body = json.dumps(state, separators=(",", ":"))
    if minified:
        for key in ("layerTree", "name", "props", "tasklist", "enabled", "taskId"):
            body = body.replace(f'"{key}":', f"{key}:")
        body = body.replace("enabled:true", "enabled:!0")
    return f"<script>window.__BILIACT_EVAPAGEDATA__={body};</script>"


def discovery():
    import httpx
    from bilibili_drops_miner.task_discovery import TaskDiscoveryService

    real_client = httpx.Client
    for size in (8, 128):
        expected = tuple(f"watch-{i}" for i in range(size))
        for minified in (False, True):
            page = activity_page(size, minified=minified)
            transport = httpx.MockTransport(lambda _: httpx.Response(200, text=page))
            service = TaskDiscoveryService(
                browser_provider=lambda _: (), room_status_fetcher=lambda *_: 1
            )

            def discover():
                result = service.discover(123, force_refresh=True)
                assert (
                    result.browser == "direct"
                    and result.selected_group.task_ids == expected
                )

            with patch.object(
                httpx, "Client", lambda **kw: real_client(transport=transport, **kw)
            ):
                label = "minified JS" if minified else "JSON"
                measure(f"direct discovery, {label}, {size} tasks", discover, calls=5)


def gui():
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6.QtWidgets import QApplication
    from bilibili_drops_miner.client_parts.models import (
        TaskCheckpointProgress,
        TaskProgress,
    )
    from bilibili_drops_miner.credential_store import MemoryCredentialStore
    from bilibili_drops_miner.domain import (
        ApplicationState,
        RuntimeHealth,
        TaskSnapshot,
    )
    from bilibili_drops_miner.gui_parts import main_window
    from bilibili_drops_miner.gui_parts.cookie_profiles import CookieProfileState

    app = QApplication.instance() or QApplication([])
    with (
        patch.object(main_window, "JsonCredentialStore", MemoryCredentialStore),
        patch.object(
            main_window,
            "load_cookie_profile_state",
            return_value=CookieProfileState([]),
        ),
        patch.object(main_window.MinerGUI, "_setup_system_tray", lambda self: None),
    ):
        window = main_window.MinerGUI()
    session_id = window._active_session.session_id
    states = [
        RuntimeHealth(
            state=ApplicationState.RUNNING, active_sessions=i, target_sessions=32
        )
        for i in range(1, 33)
    ]

    def deliver_batch():
        for state in states:
            window._apply_session_runtime_health(session_id, state)
        assert window._active_session.runtime_health == states[-1]
        assert "32 / 目标 32" in window.runtime_detail_label.text()

    for size in (8, 128):
        points = [TaskCheckpointProgress(str(i), str(i), 1, 1, 2) for i in range(size)]
        window._apply_task_snapshot(
            TaskSnapshot(progresses=(TaskProgress("outer", "test", 1, 1, 2, points),))
        )
        measure(
            f"Qt slot, 32 health updates, {size} reward rows", deliver_batch, calls=5
        )
    window._ui_alive = False
    window.close()
    app.quit()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source", type=Path, default=Path(__file__).resolve().parents[1]
    )
    options = parser.parse_args()
    sys.path.insert(0, str(options.source.resolve()))
    discovery()
    gui()
