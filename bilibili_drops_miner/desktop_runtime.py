from __future__ import annotations

import hashlib
import os
from pathlib import Path
from tempfile import gettempdir

from PySide6.QtCore import QLockFile, QObject, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket


def default_instance_name() -> str:
    identity = f"{os.environ.get('USERNAME', '')}:{os.path.expanduser('~')}"
    suffix = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]
    return f"bilidrop-desktop-{suffix}"


class SingleInstanceGuard(QObject):
    """Own one local IPC endpoint and ask the first process to show itself."""

    activation_requested = Signal()

    def __init__(self, name: str | None = None) -> None:
        super().__init__()
        self.name = name or default_instance_name()
        self.server = QLocalServer(self)
        self.server.newConnection.connect(self._accept_connections)

    def acquire(self, *, timeout_ms: int = 800) -> bool:
        # Serialize probing and stale-socket cleanup across simultaneous launches.
        key = hashlib.sha256(self.name.encode()).hexdigest()
        lock = QLockFile(str(Path(gettempdir()) / f"bilidrop-{key}.lock"))
        if not lock.tryLock(timeout_ms):
            if not self._notify_existing(timeout_ms=timeout_ms):
                raise OSError("无法取得程序启动锁或连接已运行的实例")
            return False
        try:
            if self._notify_existing(timeout_ms=timeout_ms):
                return False
            QLocalServer.removeServer(self.name)
            if not self.server.listen(self.name):
                raise OSError(f"无法创建本地实例服务：{self.server.errorString()}")
            return True
        finally:
            lock.unlock()

    def _notify_existing(self, *, timeout_ms: int) -> bool:
        socket = QLocalSocket()
        socket.connectToServer(self.name)
        if not socket.waitForConnected(timeout_ms):
            return False
        socket.write(b"activate")
        socket.flush()
        socket.waitForBytesWritten(timeout_ms)
        socket.disconnectFromServer()
        return True

    def _accept_connections(self) -> None:
        while self.server.hasPendingConnections():
            socket = self.server.nextPendingConnection()
            if socket is not None:
                socket.readAll()
                socket.disconnectFromServer()
                socket.deleteLater()
        self.activation_requested.emit()
