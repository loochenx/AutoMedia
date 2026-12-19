"""运行日志的内存环形缓冲。

`/api/v1/logs` 读的就是这里，没有对应的表，进程重启一律清空。
"""

import collections
import logging
from itertools import count
from uuid import uuid4
from datetime import datetime

from app.security import redact_sensitive


class LogBufferHandler(logging.Handler):
    def __init__(self, maxlen: int = 300):
        super().__init__()
        self.generation = uuid4().hex
        self._sequence = count(1)
        self.buffer: collections.deque[dict] = collections.deque(maxlen=maxlen)

    def emit(self, record: logging.LogRecord) -> None:
        sequence = next(self._sequence)
        self.buffer.append({
            "eventId": f"lg1_{self.generation}_{sequence}",
            "_sequence": sequence,
            "timestamp": datetime.now().astimezone().isoformat(),
            "level": record.levelname,
            "category": record.name,
            "message": redact_sensitive(self.format(record)),
        })

    def resize(self, maxlen: int) -> None:
        """改容量，已有内容尽量留着。

        `deque` 的 maxlen 是只读的，只能换一个新的。从旧队列构造新队列时，
        容量调小的那一次会从左边（最旧的）开始丢，正是想要的顺序。
        """
        self.acquire()
        try:
            if maxlen <= 0 or maxlen == self.buffer.maxlen:
                return
            self.buffer = collections.deque(self.buffer, maxlen=maxlen)
        finally:
            self.release()

    def newest_first(self) -> list[dict]:
        self.acquire()
        try:
            return list(reversed(self.buffer))
        finally:
            self.release()


log_buffer_handler = LogBufferHandler(maxlen=2000)
