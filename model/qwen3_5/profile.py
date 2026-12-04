"""Opt-in timing of the memory manager's eager sections (SGLANG_V17_PROFILE=1).

Each section is timed with the device synchronised on both sides, so the figures are the sections'
own cost and the server runs slower while profiling. A summary is logged every REPORT_EVERY forwards.
"""

from __future__ import annotations

import collections
import contextlib
import logging
import os
import time

import torch

logger = logging.getLogger(__name__)

REPORT_EVERY = 200


class Profile:
    def __init__(self, device) -> None:
        self.enabled = os.environ.get("SGLANG_V17_PROFILE", "0").lower() in (
            "1",
            "true",
            "on",
        )
        self._cuda = torch.device(device).type == "cuda"
        self._totals: dict[str, float] = collections.defaultdict(float)
        self._counts: collections.Counter = collections.Counter()
        self._forwards = 0
        self._since = time.perf_counter()
        # device memory a forward allocated above what was allocated when it began, by kind
        self._base = 0
        self._peaks: dict[str, int] = {}

    def _now(self) -> float:
        if self._cuda:
            torch.cuda.synchronize()
        return time.perf_counter()

    @contextlib.contextmanager
    def section(self, name: str):
        if not self.enabled:
            yield
            return
        start = self._now()
        try:
            yield
        finally:
            self._totals[name] += self._now() - start
            self._counts[name] += 1

    def mark(self) -> float:
        return self._now() if self.enabled else 0.0

    def since(self, name: str, mark: float) -> None:
        """A section that starts in one hook and ends in another."""
        if self.enabled:
            self._totals[name] += self._now() - mark
            self._counts[name] += 1

    def count(self, name: str, amount: int = 1) -> None:
        if self.enabled:
            self._counts[name] += amount

    def timed(self, name: str, function):
        """`function` with every call timed as the section `name`."""

        def call(*args, **kwargs):
            with self.section(name):
                return function(*args, **kwargs)

        return call

    def forward_begin(self) -> None:
        if self.enabled and self._cuda:
            torch.cuda.reset_peak_memory_stats()
            self._base = torch.cuda.memory_allocated()

    def forward_done(self, kind: str = "forward") -> None:
        if not self.enabled:
            return
        if self._cuda:
            extra = torch.cuda.max_memory_allocated() - self._base
            self._peaks[kind] = max(self._peaks.get(kind, 0), extra)
        self._forwards += 1
        if self._forwards < REPORT_EVERY:
            return
        elapsed = time.perf_counter() - self._since
        parts = ", ".join(
            f"{name} {1000 * total / max(1, self._counts[name]):.2f} ms x {self._counts[name]}"
            f" ({100 * total / elapsed:.0f}%)"
            for name, total in sorted(self._totals.items(), key=lambda item: -item[1])
        )
        others = ", ".join(
            f"{name} {count}"
            for name, count in sorted(self._counts.items())
            if name not in self._totals
        )
        peaks = ", ".join(
            f"{kind} {peak / 2**30:.2f} GiB" for kind, peak in sorted(self._peaks.items())
        )
        logger.info(
            "V17 profile: %d forwards in %.2f s (%.1f ms each); %s; %s; peak device memory "
            "above a forward's start: %s",
            self._forwards,
            elapsed,
            1000 * elapsed / self._forwards,
            parts,
            others,
            peaks or "not measured",
        )
        self._totals.clear()
        self._counts.clear()
        self._peaks.clear()
        self._forwards = 0
        self._since = time.perf_counter()
