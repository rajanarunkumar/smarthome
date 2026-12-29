"""Where the hub spends CPU: a sampling profiler for Admin → What's using CPU?

How much each thread used comes from the system. What it was doing comes from its stack, looked at many times a
second and grouped by the hub code involved (or, for library threads, the library). Stacks alone can't say how busy a
thread is: one waiting inside compiled code (the event loop, zeroconf) looks the same as one that is running.
Plain Python only, no extra packages, and it runs in a worker thread so the hub keeps answering meanwhile.
"""

from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
from collections import Counter, defaultdict
from pathlib import Path

HUB_DIR = str(Path(__file__).resolve().parent)
IDLE_FUNCS = {"select", "poll", "kqueue", "control", "epoll", "wait", "acquire", "sleep", "_wait_for_tstate_lock",
              "recv", "recv_into", "recvfrom", "accept", "readinto", "read", "readline", "_worker", "get", "join",
              "wait_for", "_recv", "communicate"}


COMPILED = "the event loop or a library, outside the hub's own code"
MIN_CPU_PCT = 0.5


class _MacThreadInfo(ctypes.Structure):      # thread_basic_info, <mach/thread_info.h>
    _fields_ = [(n, ctypes.c_int32) for n in ("user_s", "user_us", "system_s", "system_us", "cpu_usage", "policy",
                                              "run_state", "flags", "suspend_count", "sleep_time")]


def thread_cpu(ident: int) -> float | None:
    """CPU seconds a thread has used so far, or None when the system won't say (it ended)."""
    try:
        if sys.platform != "darwin":
            return time.clock_gettime(time.pthread_getcpuclockid(ident))
        lib = ctypes.PyDLL(None)      # keeps the GIL, so the thread can't end during the question
        lib.pthread_mach_thread_np.argtypes, lib.pthread_mach_thread_np.restype = [ctypes.c_void_p], ctypes.c_uint32
        info, count = _MacThreadInfo(), ctypes.c_uint32(ctypes.sizeof(_MacThreadInfo) // 4)
        if lib.thread_info(ctypes.c_uint32(lib.pthread_mach_thread_np(ident)), 3, ctypes.byref(info), ctypes.byref(count)):
            return None
        return info.user_s + info.system_s + (info.user_us + info.system_us) / 1e6
    except (OSError, AttributeError, ValueError):
        return None


def _alive() -> set[int]:
    """Threads it's safe to ask about: asking for one that ended can crash, and Python doesn't track foreign ones."""
    return {t.ident for t in threading.enumerate() if t.ident and not isinstance(t, threading._DummyThread)}


def _where(frame) -> tuple[str, str]:
    """(hub code, library) for one stack: the innermost hub frame and the innermost library frame."""
    hub = lib = None
    f = frame
    while f is not None:
        path = f.f_code.co_filename
        if hub is None and path.startswith(HUB_DIR) and not path.endswith("profiler.py"):
            hub = f"{Path(path).stem}.{f.f_code.co_name}:{f.f_lineno}"
        if lib is None and "site-packages" in path:
            pkg = path.split("site-packages" + os.sep, 1)[1].split(os.sep, 1)[0]
            lib = f"{pkg} ({f.f_code.co_name})"
        f = f.f_back
    return hub or "", lib or ""


def _plain(frame) -> str:
    """file:function of the innermost named function (skipping <genexpr>, <listcomp> and the like)."""
    f = frame
    while f is not None and f.f_code.co_name.startswith("<"):
        f = f.f_back
    f = f or frame
    return f"{Path(f.f_code.co_filename).name}:{f.f_code.co_name}"


def _idle(frame) -> bool:
    return frame.f_code.co_name in IDLE_FUNCS


def sample(seconds: float = 15.0, interval: float = 0.01) -> dict:
    me = threading.get_ident()
    names = {t.ident: t.name for t in threading.enumerate()}
    total: Counter = Counter()
    busy: Counter = Counter()
    places: dict[int, Counter] = defaultdict(Counter)
    used0 = {i: thread_cpu(i) for i in _alive() if i != me}
    cpu0, t0 = sum(os.times()[:2]), time.monotonic()
    deadline = t0 + seconds
    while time.monotonic() < deadline:
        for ident, frame in sys._current_frames().items():
            if ident == me:
                continue
            total[ident] += 1
            if _idle(frame):
                continue
            busy[ident] += 1
            hub, lib = _where(frame)
            where = " · ".join(x for x in (hub, lib) if x) or _plain(frame)
            places[ident][COMPILED if where.startswith(("__main__.", "threading.py:_bootstrap")) else where] += 1
        time.sleep(interval)
    wall = time.monotonic() - t0
    cpu = sum(os.times()[:2]) - cpu0
    alive = _alive()
    names.update({t.ident: t.name for t in threading.enumerate()})
    threads = []
    for ident in total:
        b = busy[ident]
        now = thread_cpu(ident) if ident in alive else None
        used = None if now is None else round(100 * (now - (used0.get(ident) or 0.0)) / wall, 1)
        if not b or used is None or used < MIN_CPU_PCT:
            continue
        threads.append({"name": "event loop (main)" if ident == threading.main_thread().ident else names.get(ident, str(ident)),
                        "cpu_pct": used,
                        "top": [{"where": w, "pct": round(100 * c / b, 1)} for w, c in places[ident].most_common(8)]})
    threads.sort(key=lambda t: -t["cpu_pct"])
    return {"seconds": round(wall, 1), "cpu_pct": round(100 * cpu / wall, 1), "threads_seen": len(total),
            "threads": threads[:12]}
