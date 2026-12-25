"""Row ids that two hubs can create at the same time without clashing.

SQLite would hand out max(id) + 1, so two hubs adding a room or a schedule at
once would both pick the same id. These are milliseconds since 1970 times 1024
plus a random part: unique across hubs in practice, still in time order (so
"newest first" lists keep working), larger than any id SQLite gave out before,
and below 2^53 so the web app reads them exactly (until the year 2248).
"""

from __future__ import annotations

import random
import threading
import time

_lock = threading.Lock()
_last = 0


def new_id() -> int:
    global _last
    with _lock:
        candidate = int(time.time() * 1000) * 1024 + random.randrange(1024)
        _last = candidate if candidate > _last else _last + 1
        return _last
