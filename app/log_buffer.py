"""运行日志的内存环形缓冲。

`/api/v1/logs` 读的就是这里，没有对应的表——进程重启一律清空。它此前是
`app/main.py` 里的一个模块级单例；搬出来是为了让 `app/runtime.py` 在
`reload_config()` 里按新配置改容量，而 runtime 不能 import main（main 反过来
import runtime）。
"""

import collections
import logging
from datetime import datetime

from app.security import redact_sensitive


class LogBufferHandler(logging.Handler):
    def __init__(self, maxlen: int = 300):
        super().__init__()
        self.buffer: collections.deque[dict] = collections.deque(maxlen=maxlen)

    def emit(self, record: logging.LogRecord) -> None:
        self.buffer.append({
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
        if maxlen <= 0 or maxlen == self.buffer.maxlen:
            return
        self.buffer = collections.deque(self.buffer, maxlen=maxlen)


log_buffer_handler = LogBufferHandler(maxlen=2000)
