"""进程内临界区锁：赛务设置/布点核对与发证共用同一把锁，
保证“按生效时状态判定 + 落库”不被并发请求打断。"""

from __future__ import annotations

import threading

STATE_LOCK = threading.Lock()
