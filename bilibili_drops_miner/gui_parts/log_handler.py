from __future__ import annotations

import logging
from collections import deque


class BufferedLogHandler(logging.Handler):
    def __init__(self, max_records: int) -> None:
        super().__init__()
        self._lines: deque[str] = deque(maxlen=max_records)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._lines.append(self.format(record))
        except Exception:
            self.handleError(record)

    def drain(self) -> deque[str]:
        # Handler.handle() uses this same lock around emit(). Swap buffers
        # before the GUI joins or displays them so producers never wait on Qt.
        with self.lock:
            lines = self._lines
            self._lines = deque(maxlen=lines.maxlen)
        return lines

