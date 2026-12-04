"""Host memory the memory's work frees goes back to the system.

Every stored event passes through buffers of 0.1 to 2 MB on the host (its keys and values, their
encoding, its bounds and summary). glibc raises its mmap threshold each time such a buffer is
freed, so later ones come from the heap, and what they free stays with the process: measured on
the Flash-Next shapes, 0.2 MB an event that no live object held (a server that wrote 13,700 events
in an hour grew by 4.9 GiB). Under WSL 2 the host lends the virtual machine that memory, so it
counts against Windows' commit until the machine fails.
"""

import ctypes
import ctypes.util
import logging
import threading
import time
from typing import Optional

logger = logging.getLogger(__name__)

# glibc mallopt parameters (malloc.h)
_M_TRIM_THRESHOLD = -1
_M_MMAP_THRESHOLD = -3
# Buffers from this size up are mapped and unmapped on their own. Fixed, so glibc does not raise it;
# an event's per-layer keys (128 KiB on the Flash-Next shapes) are at it.
MMAP_THRESHOLD = 128 << 10
# Free memory at the top of the heap beyond this is returned as soon as it is freed.
TRIM_THRESHOLD = 32 << 20
# Seconds between two passes over the heap that return its free pages.
TRIM_INTERVAL = 30.0


def _libc() -> Optional[ctypes.CDLL]:
    name = ctypes.util.find_library("c")
    if name is None:
        return None
    try:
        libc = ctypes.CDLL(name)
        libc.mallopt.argtypes, libc.malloc_trim.argtypes = [ctypes.c_int, ctypes.c_int], [ctypes.c_size_t]
        return libc
    except (OSError, AttributeError):  # not glibc
        return None


def anonymous_rss() -> int:
    """Bytes of the process's own memory (RssAnon: without shared memory and file pages)."""
    try:
        with open("/proc/self/status", encoding="ascii") as status:
            for line in status:
                if line.startswith("RssAnon:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        pass
    return 0


class HostMemory:
    """Keeps glibc from holding what the memory frees: fixed mmap and trim thresholds from the
    start, and the heap's free pages returned at most every TRIM_INTERVAL after background work."""

    def __init__(self):
        self._libc = _libc()
        self._lock = threading.Lock()
        self._trimmed_at = 0.0
        self.active = self._libc is not None
        if self.active:
            # 1 on success; a non-glibc libc with these symbols would return 0
            self.active = bool(self._libc.mallopt(_M_MMAP_THRESHOLD, MMAP_THRESHOLD)) and bool(
                self._libc.mallopt(_M_TRIM_THRESHOLD, TRIM_THRESHOLD)
            )

    def release(self, force: bool = False) -> None:
        """Return the heap's free pages to the system (malloc_trim), at most every TRIM_INTERVAL
        unless forced. Called from the background workers, not from a forward."""
        if not self.active:
            return
        now = time.monotonic()
        with self._lock:
            if not force and now - self._trimmed_at < TRIM_INTERVAL:
                return
            self._trimmed_at = now
        self._libc.malloc_trim(0)
