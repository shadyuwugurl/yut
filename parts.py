"""Small parts of the V17 memory manager: the background worker and what it has queued, the static
step buffers, the view of a slot's recurrent state, and the repair of segment files at start-up."""

from __future__ import annotations

import logging
import math
import os
import queue
import threading
import time
from typing import Callable, Optional

import msgspec
import torch

logger = logging.getLogger(__name__)

# Seconds the exit waits for queued store writes.
FLUSH_TIMEOUT = 120.0


class _Background:
    """One worker thread running queued jobs in order (store writes keep their order)."""

    def __init__(self, enabled: bool, name: str, after: Optional[Callable[[], None]] = None):
        self.enabled = enabled
        self.after = after  # run after every job, on the worker thread
        self.jobs: queue.Queue = queue.Queue()
        self.last_error: Optional[BaseException] = None
        self.thread: Optional[threading.Thread] = None
        if enabled:
            self.thread = threading.Thread(target=self._run, name=name, daemon=True)
            self.thread.start()

    def _run_job(self, job: Callable[[], None]) -> None:
        try:
            job()
        except Exception as error:  # a failed write must not stop serving
            self.last_error = error
            logger.exception("V17 memory: background job failed")
        if self.after is not None:
            self.after()

    def _run(self) -> None:
        while True:
            job = self.jobs.get()
            try:
                if job is None:
                    return
                self._run_job(job)
            finally:
                self.jobs.task_done()

    def submit(self, job: Callable[[], None]) -> None:
        if self.enabled:
            self.jobs.put(job)
        else:
            self._run_job(job)

    def flush(self, timeout: Optional[float] = None) -> bool:
        if not self.enabled:
            return True
        if timeout is None:
            self.jobs.join()
            return True
        deadline = time.monotonic() + timeout
        while self.jobs.unfinished_tasks:
            if time.monotonic() > deadline:
                return False
            time.sleep(0.002)
        return True

    def close(self) -> None:
        if self.thread is not None and self.thread.is_alive():
            self.jobs.put(None)
            self.thread.join(timeout=FLUSH_TIMEOUT)


class _Queued(msgspec.Struct, eq=False):
    """Events handed to the background writer that are not in the store yet."""

    spans: list  # (episode, start, stored token ids) of each event
    done: threading.Event
    nbytes: int = 0  # what the queued records hold in RAM

    def holds_text_of(self, stored: list) -> bool:
        """Whether a prompt holds one of the events' text at the event's place."""
        return any(
            stored[start : start + len(tokens)] == tokens
            for _, start, tokens in self.spans
        )


class _StepBuffers:
    """Static tensors of the DECODE / TARGET_VERIFY merge, allocated once before graph capture.

    M memory layers, S slots (requests reading the memory at once), R rows of a step (a row
    without a slot reads none: row_on 0), N tokens per row and step, W observed tokens per slot
    between votes.
    """

    def __init__(
        self,
        *,
        layers,
        slots,
        rows,
        kv_heads,
        heads,
        head_dim,
        half,
        far_len,
        tokens,
        window,
        dtype,
        device,
    ):
        M, S, R, KV, H, d, L = layers, slots, rows, kv_heads, heads, head_dim, far_len
        f32 = dict(dtype=torch.float32, device=device)
        model = dict(dtype=dtype, device=device)
        # Per slot the far context: keys already rotated at their placed positions.
        self.far_k = torch.zeros(M, S, KV, L, d, **model)
        self.far_v = torch.zeros(M, S, KV, L, d, **model)
        self.far_bias = torch.full((M, S, KV, L), -math.inf, **f32)  # 0 valid
        self.far_len = torch.zeros(M, S, KV, dtype=torch.int32, device=device)  # far tokens
        # The rotation that moves a native-position query behind the remembered context.
        self.q_cos = torch.ones(M, S, KV, half, **f32)
        self.q_sin = torch.zeros(M, S, KV, half, **f32)
        self.slot_on = torch.zeros(S, **f32)  # 1: the slot has something to merge
        # Per row of a step: its slot and 1 when it reads it (a row without one points at slot 0).
        self.row_slot = torch.zeros(R, dtype=torch.long, device=device)
        self.row_on = torch.zeros(R, **f32)
        # What the latest step asked: queries as given to the backend, local log-sum-exp.
        self.rec_q = torch.zeros(M, R, tokens, H, d, **model)
        self.rec_lse = torch.zeros(M, R, tokens, H, **f32)
        # Accepted tokens' queries, log-sum-exp and ids since the slot's last vote.
        self.obs_q = torch.zeros(M, S, window, H, d, **model)
        self.obs_lse = torch.zeros(M, S, window, H, **f32)
        self.obs_ids = torch.zeros(S, window, dtype=torch.long, device=device)

    def nbytes(self) -> int:
        return sum(
            tensor.numel() * tensor.element_size() for tensor in vars(self).values()
        )


class _LiveState:
    """One slot's recurrent state behind the [batch, heads, key_dim, value_dim] tensor that HF's
    ``_reinstate`` updates in place: reads and writes of a row go to the engine."""

    dtype = torch.float32

    def __init__(self, engine, layer: int, pool_index: int, device):
        self._engine, self._layer, self._pool_index = engine, layer, pool_index
        self.device = device

    def __getitem__(self, row: int) -> torch.Tensor:
        return self._engine.state(self._layer, self._pool_index)

    def __setitem__(self, row: int, state: torch.Tensor) -> None:
        self._engine.set_state(self._layer, self._pool_index, state)


def _truncate_uncommitted_segments(store) -> None:
    """Cut every segment file back to its committed size.

    The store appends payload bytes at the end of the segment file but records the committed
    size as the payload's offset, so bytes left by a process that died between the append and
    the commit would shift every later payload.  Inside a write transaction no live writer owns
    bytes past the committed size.
    """
    cut = []
    with store._transaction() as db:
        for segment, size in db.execute("SELECT id, size FROM segments").fetchall():
            file = store._segment_file(segment)
            if file.exists() and file.stat().st_size > size:
                os.truncate(file, size)
                cut.append((int(segment), int(size)))
    if cut:
        logger.warning(
            "V17 memory: %s: truncated %d segment file(s) to their committed size "
            "(an earlier process stopped during a write): %s",
            store.path,
            len(cut),
            cut,
        )
